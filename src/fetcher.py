"""Google Flights 免費即時票價擷取引擎（含逾時控制、狀態分類、全域限流、熔斷器與雙時段保留）。"""

from __future__ import annotations

import json
import logging
import math
import os
import random
import threading
import time
from collections import deque
from dataclasses import dataclass, replace
from datetime import date
from typing import Any, Callable

from fast_flights import FlightQuery, Passengers, create_query, fetch_flights_html
from selectolax.lexbor import LexborHTMLParser

from src.airline_catalog import AirlineInfo, classify_airline
from src.clock import departure_slot_group, is_redeye_departure
from src.config_loader import AppConfig

logger = logging.getLogger(__name__)

_GOOGLE_FLIGHTS_URL = "https://www.google.com/travel/flights/search"
_GOOGLE_FLIGHTS_WARMUP_URL = "https://www.google.com/travel/flights"
_DEFAULT_HEADERS = {
    "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
}
_PRIMP_CLIENT_CLS = fetch_flights_html.__globals__.get("Client")
# 經 primp 2.0.2 實測有效之主流瀏覽器指紋池（跨 Runner 與重置 Session 時輪替，降低單一指紋聚合風控）
_BROWSER_PROFILES: tuple[tuple[str, str], ...] = (
    ("chrome_145", "macos"),
    ("chrome_145", "windows"),
    ("chrome_144", "macos"),
    ("chrome_144", "windows"),
    ("safari_18.5", "macos"),
    ("edge_145", "windows"),
    ("firefox_140", "windows"),
)
# 台北來回日韓泰越兩地機場稅＋燃油附加費地板價防呆（過濾美金誤抓或 HTML 解析髒資料）
_MIN_VALID_ROUNDTRIP_PRICE_TWD = 2800
# 單一 HTTP/2 長連線累計請求達此上限即主動輪換 Session 與瀏覽器指紋，降低 Google excessive load 軟限流
_DEFAULT_SESSION_ROTATE_EVERY = 200


class FetchError(RuntimeError):
    """抓取 Google Flights 時發生之基礎例外。"""


class RateLimitError(FetchError):
    """HTTP 429 速率限制例外。"""


class TransientFetchError(FetchError):
    """暫時性網路逾時或 5xx 例外。"""


class BlockedPageError(FetchError):
    """回傳頁面為 Consent 牆、/sgsync、Bot 驗證或缺少航班腳本之封鎖例外。"""


class TransientDataError(FetchError):
    """Google Flights 回傳 script.ds:1 但標記 errorHasStatus: true（偶發無資料／後端逾時，非封鎖）。"""


def build_skyscanner_url(
    origin: str,
    dest: str,
    depart_date: date,
    return_date: date,
    *,
    adults: int = 1,
    direct_only: bool = True,
) -> str:
    """產生自動帶入機場、去回日期與直飛篩選的 Skyscanner 台灣站比價連結。"""
    dep_code = depart_date.strftime("%y%m%d")
    ret_code = return_date.strftime("%y%m%d")
    direct_flag = "true" if direct_only else "false"
    return (
        f"https://www.skyscanner.com.tw/transport/flights/"
        f"{origin.lower()}/{dest.lower()}/{dep_code}/{ret_code}/"
        f"?adults={adults}&adultsv2={adults}&cabinclass=economy&preferdirects={direct_flag}&rtn=1"
    )


def build_tripcom_url(
    origin: str,
    dest: str,
    depart_date: date,
    return_date: date,
    *,
    adults: int = 1,
    direct_only: bool = True,
    currency: str = "TWD",
) -> str:
    """產生自動帶入機場、去回日期與直飛篩選的 Trip.com 台灣站比價連結。"""
    nonstop = "on" if direct_only else "off"
    return (
        f"https://tw.trip.com/flights/showfarefirst"
        f"?dcity={origin.lower()}&acity={dest.lower()}"
        f"&ddate={depart_date.isoformat()}&rdate={return_date.isoformat()}"
        f"&triptype=rt&class=y&quantity={adults}&nonstoponly={nonstop}&curr={currency.upper()}"
    )


@dataclass(frozen=True)
class PriceInsights:
    """Google Flights 頁面內附之路線級大盤行情摘要（零額外請求、純記憶體傳遞、不寫入 SQLite）。"""

    price_level: int         # 1=偏低 (low), 2=一般 (typical), 3=偏高 (high)
    current_low: int         # 該次查詢全場最低裸價
    typical_price: int       # Google 估算該組日期平常裸價（缺失為 0）
    range_low: int           # Google 典型區間下緣（裸價）
    range_high: int          # Google 典型區間上緣（裸價）
    hist_62d_min: int = 0    # 該組日期近 62 天歷史最低裸價（無資料為 0）
    hist_62d_median: int = 0 # 該組日期近 62 天歷史中位裸價（無資料為 0）
    hist_62d_max: int = 0    # 該組日期近 62 天歷史最高裸價（無資料為 0）
    hist_62d_points: int = 0 # 歷史陣列有效點數


@dataclass(frozen=True)
class FlightOffer:
    origin: str
    dest: str
    dest_city_code: str
    dest_city_name: str
    dest_country: str
    depart_date: date
    return_date: date
    airline_code: str
    airline_name: str
    airline_raw: str
    carrier_type: str        # "fsc" | "lcc" | "unknown"
    price: int
    currency: str
    depart_time: str         # 去程起飛時間 HH:MM（缺失為 --:--）
    arrival_time: str        # 去程抵達時間 HH:MM（缺失為 --:--）
    duration_minutes: int    # 去程飛行時間（分鐘）
    stops: int
    is_best: bool            # 是否為 Google Flights「最佳航班」
    booking_url: str
    included_baggage_kg: int = 0
    baggage_multiplier: float | None = None
    price_insights: PriceInsights | None = None

    @property
    def skyscanner_url(self) -> str:
        return build_skyscanner_url(
            self.origin,
            self.dest,
            self.depart_date,
            self.return_date,
            direct_only=(self.stops == 0),
        )

    @property
    def tripcom_url(self) -> str:
        return build_tripcom_url(
            self.origin,
            self.dest,
            self.depart_date,
            self.return_date,
            direct_only=(self.stops == 0),
            currency=self.currency,
        )


@dataclass(frozen=True)
class FetchResult:
    """單次查詢結構化結果，供編排層追蹤成功率、封鎖數與告警。"""

    offers: list[FlightOffer]
    status: str  # "ok" | "empty" | "blocked" | "error" | "circuit_open"
    error_message: str = ""


class GlobalRateLimiter:
    """執行緒安全的全域節流器：確保多 worker 請求間隔受控，避免驚群撞牆。"""

    def __init__(
        self,
        min_interval: float,
        max_interval: float,
        *,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._min_interval = max(0.0, min_interval)
        self._max_interval = max(self._min_interval, max_interval)
        self._sleep = sleep_fn
        self._monotonic = monotonic_fn
        self._lock = threading.Lock()
        self._next_allowed = 0.0

    def wait(self) -> None:
        with self._lock:
            now = self._monotonic()
            wait_sec = max(0.0, self._next_allowed - now)
            interval = random.uniform(self._min_interval, self._max_interval)
            self._next_allowed = max(now, self._next_allowed) + interval
        if wait_sec > 0:
            self._sleep(wait_sec)

    def slow_down(self, extra_seconds: float = 0.5, max_cap: float = 2.5) -> None:
        """自適應降速：遭遇連環軟封鎖冷卻後自動調高請求間隔，避免持續觸發 Google 限流。"""
        with self._lock:
            self._min_interval = min(max_cap, self._min_interval + extra_seconds)
            self._max_interval = min(max_cap + 1.0, self._max_interval + extra_seconds)
            logger.warning(
                "已啟動自適應降速，全域請求間隔調整為 %.2f ~ %.2f 秒",
                self._min_interval,
                self._max_interval,
            )

    def pause_for(self, seconds: float) -> None:
        """真全域暫停：將共享的下一次允許時間推至至少 now + seconds，避免多執行緒同時觸發冷卻而無限疊加。"""
        if seconds <= 0:
            return
        with self._lock:
            now = self._monotonic()
            self._next_allowed = max(self._next_allowed, now + seconds)


class CircuitBreaker:
    """執行緒安全熔斷器：支援冷啟動探針、滑動視窗快速棄髒 IP 與傳統連續封鎖熔斷。"""

    def __init__(
        self,
        *,
        cooldown_after_blocks: int = 5,
        trip_threshold: int = 20,
        soft_cooldown_after: int = 5,
        soft_trip_threshold: int = 25,
        probe_size: int = 12,
        probe_fail_ratio: float = 0.60,
        probe_early_abort: bool = False,
        window_size: int = 20,
        window_fail_ratio: float = 0.65,
        verified_good_successes: int = 25,
        cooldown_min_seconds: float = 20.0,
        cooldown_max_seconds: float = 35.0,
        sleep_fn: Callable[[float], None] = time.sleep,
        on_cooldown: Callable[[], None] | None = None,
        on_pause: Callable[[float], None] | None = None,
    ) -> None:
        self._cooldown_after = max(1, cooldown_after_blocks)
        self._trip_threshold = max(self._cooldown_after + 1, trip_threshold)
        self._soft_cooldown_after = max(2, soft_cooldown_after)
        self._soft_trip_threshold = max(self._soft_cooldown_after + 1, soft_trip_threshold)
        self._probe_size = max(0, probe_size)
        self._probe_fail_ratio = probe_fail_ratio
        self._probe_early_abort = probe_early_abort
        self._window_size = max(1, window_size)
        self._window_fail_ratio = window_fail_ratio
        self._verified_good_successes = max(1, verified_good_successes)
        self._cooldown_min = cooldown_min_seconds
        self._cooldown_max = cooldown_max_seconds
        self._sleep = sleep_fn
        self._on_cooldown = on_cooldown
        self._on_pause = on_pause
        self._lock = threading.Lock()
        self._consecutive_blocks = 0
        self._total_blocks = 0
        self._consecutive_soft_errors = 0
        self._total_soft_errors = 0
        self._total_outcomes = 0
        self._total_successes = 0
        self._recent_outcomes: deque[bool] = deque(maxlen=max(self._window_size, self._probe_size))
        self._tripped = False
        self._trip_reason = ""

    @property
    def is_open(self) -> bool:
        with self._lock:
            return self._tripped

    @property
    def trip_reason(self) -> str:
        with self._lock:
            return self._trip_reason

    @property
    def total_blocks(self) -> int:
        with self._lock:
            return self._total_blocks

    @property
    def total_soft_errors(self) -> int:
        with self._lock:
            return self._total_soft_errors

    def _check_window_trip_locked(self) -> bool:
        """在鎖內檢核冷啟動探針（含確定必敗早停）與滑動視窗失敗率（對已驗證好 IP 放寬容忍度）。"""
        n = len(self._recent_outcomes)
        fails = sum(1 for failed in self._recent_outcomes if failed)
        if self._probe_size > 0 and self._total_outcomes <= self._probe_size:
            probe_fail_limit = math.ceil(self._probe_size * self._probe_fail_ratio)
            if self._probe_early_abort and fails >= probe_fail_limit:
                self._tripped = True
                self._trip_reason = (
                    f"冷啟動探針提前確認髒 IP ({fails}/{self._total_outcomes} 失敗，已達 {probe_fail_limit}/{self._probe_size} 門檻)"
                )
                logger.error("觸發冷啟動探針早停秒棄髒 IP：%s，中止剩餘查詢交由新 IP 補抓！", self._trip_reason)
                return True
            if self._total_outcomes == self._probe_size:
                ratio = fails / self._probe_size
                if ratio >= self._probe_fail_ratio:
                    self._tripped = True
                    self._trip_reason = f"冷啟動探針失敗率過高 ({fails}/{self._probe_size} = {ratio * 100:.0f}%)"
                    logger.error("觸發冷啟動探針秒棄髒 IP：%s，中止剩餘查詢交由新 IP 補抓！", self._trip_reason)
                    return True
        if n >= self._window_size:
            recent_window = list(self._recent_outcomes)[-self._window_size :]
            win_fails = sum(1 for failed in recent_window if failed)
            ratio = win_fails / self._window_size
            # 若此 IP 已穩定成功達標（證明非開局髒 IP），適度放寬容忍度避免因短暫波動誤殺好 IP
            effective_ratio = (
                min(0.80, self._window_fail_ratio + 0.10)
                if self._total_successes >= self._verified_good_successes
                else self._window_fail_ratio
            )
            if ratio >= effective_ratio:
                self._tripped = True
                self._trip_reason = (
                    f"滑動視窗失敗率過高 ({win_fails}/{self._window_size} = {ratio * 100:.0f}%)"
                )
                logger.error("觸發滑動視窗熔斷秒棄髒 IP：%s，中止剩餘查詢交由新 IP 補抓！", self._trip_reason)
                return True
        return False

    def record_success(self) -> None:
        with self._lock:
            self._consecutive_blocks = 0
            self._consecutive_soft_errors = 0
            self._total_outcomes += 1
            self._total_successes += 1
            self._recent_outcomes.append(False)

    def record_soft_throttle(self) -> str:
        """記錄一次 Google 後端 errorHasStatus（靜默軟限流）。

        - 先檢查冷啟動探針與滑動視窗失敗率，達標立刻回傳 'tripped' 秒棄髒 IP。
        - 偶發 1~(soft_cooldown_after-1) 次：回傳 'ok'，不降速、不計封鎖。
        - 連續達 soft_cooldown_after 倍數：觸發真全域冷卻與降速，回傳 'cooldown'。
        """
        pause_sec = 0.0
        with self._lock:
            self._consecutive_soft_errors += 1
            self._total_soft_errors += 1
            self._total_outcomes += 1
            self._recent_outcomes.append(True)
            if self._check_window_trip_locked():
                return "tripped"
            if self._consecutive_soft_errors >= self._soft_trip_threshold:
                if not self._tripped:
                    self._trip_reason = f"連續 {self._consecutive_soft_errors} 筆查詢回傳 errorHasStatus"
                    logger.error(
                        "連續 %d 筆查詢回傳 errorHasStatus（Google 靜默軟限流），觸發保護性熔斷中止剩餘查詢！",
                        self._consecutive_soft_errors,
                    )
                self._tripped = True
                return "tripped"
            if self._consecutive_soft_errors % self._soft_cooldown_after == 0:
                pause_sec = random.uniform(self._cooldown_min, self._cooldown_max)
                logger.warning(
                    "連續 %d 筆查詢回傳 errorHasStatus（疑似靜默軟限流），自動全域冷卻 %.1f 秒並自適應降速...",
                    self._consecutive_soft_errors,
                    pause_sec,
                )
        if pause_sec > 0:
            if self._on_pause is not None:
                self._on_pause(pause_sec)
            if self._on_cooldown is not None:
                self._on_cooldown()
            self._sleep(pause_sec)
            return "cooldown"
        return "ok"

    def record_block(self) -> bool:
        """記錄一次封鎖/限流查詢；觸發真全域冷卻並通知降速，達上限或滑動視窗超標則熔斷回傳 True。"""
        pause_sec = 0.0
        with self._lock:
            self._consecutive_blocks += 1
            self._total_blocks += 1
            self._total_outcomes += 1
            self._recent_outcomes.append(True)
            if self._check_window_trip_locked():
                return True
            if self._consecutive_blocks >= self._trip_threshold:
                if not self._tripped:
                    self._trip_reason = f"連續 {self._consecutive_blocks} 筆查詢遭封鎖／限流"
                    logger.error(
                        "連續 %d 筆查詢遭遇限流／封鎖，觸發熔斷器中止剩餘查詢！",
                        self._consecutive_blocks,
                    )
                self._tripped = True
                return True
            if self._consecutive_blocks % self._cooldown_after == 0:
                pause_sec = random.uniform(self._cooldown_min, self._cooldown_max)
                logger.warning(
                    "連續 %d 筆查詢遭遇封鎖／限流，自動全域冷卻 %.1f 秒並自適應降速...",
                    self._consecutive_blocks,
                    pause_sec,
                )
        if pause_sec > 0:
            if self._on_pause is not None:
                self._on_pause(pause_sec)
            if self._on_cooldown is not None:
                self._on_cooldown()
            self._sleep(pause_sec)
        return False


def _parse_time_tuple(value: list[int | None] | None) -> str:
    """解析 Google Flights [hour, minute] 時間 tuple。

    Google Protobuf-JSON 會把整數 0 壓縮為 null：
    - `[8]` 表示 `08:00`
    - `[None, 30]` 表示 `00:30`（修正 00:01~00:59 午夜紅眼穿透漏洞）
    - `None`、`[]`、`[None]`、`[None, None]` 則視為真正缺失回傳 `--:--`
    """
    if not value or not isinstance(value, (list, tuple)):
        return "--:--"
    raw_hour = value[0] if len(value) >= 1 else None
    raw_min = value[1] if len(value) >= 2 else None
    if raw_hour is None and raw_min is None:
        return "--:--"
    if raw_hour is None:
        if isinstance(raw_min, bool) or not isinstance(raw_min, int):
            return "--:--"
        hour = 0
        minute = raw_min
    else:
        if isinstance(raw_hour, bool) or not isinstance(raw_hour, int):
            return "--:--"
        hour = raw_hour
        if raw_min is None:
            minute = 0
        elif isinstance(raw_min, bool) or not isinstance(raw_min, int):
            return "--:--"
        else:
            minute = raw_min
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return "--:--"
    return f"{hour:02d}:{minute:02d}"


def _extract_price(item: list) -> int | None:
    """安全提取票價整數；若 Google Flights 該班次無票價則回傳 None。"""
    try:
        price_block = item[1]
        if not isinstance(price_block, list) or not price_block:
            return None
        first = price_block[0]
        if not isinstance(first, list) or len(first) < 2:
            return None
        val = first[1]
        if isinstance(val, (int, float)) and val > 0:
            return int(round(val))
    except (IndexError, TypeError, ValueError):
        return None
    return None


def _extract_ds1_payload(raw_text: str) -> tuple[list[Any] | None, bool]:
    """以 JSONDecoder.raw_decode(pos) 零複製擷取 data JSON 陣列，並區分 (payload, is_error_status)。"""
    marker_idx = raw_text.find("data:")
    if marker_idx == -1:
        return None, False
    pos = marker_idx + len("data:")
    text_len = len(raw_text)
    while pos < text_len and raw_text[pos].isspace():
        pos += 1
    if pos >= text_len:
        return None, False
    if raw_text.startswith("errorHasStatus", pos):
        return None, True
    decoder = json.JSONDecoder()
    payload, end_pos = decoder.raw_decode(raw_text, pos)
    if (
        raw_text.find("errorHasStatus: true", end_pos) != -1
        or raw_text.find("errorHasStatus:true", end_pos) != -1
    ):
        return None, True
    return (payload if isinstance(payload, list) else None), False


def _extract_nested_int_price(node: Any) -> int | None:
    """從 Google Flights Price Insights 的 [null, price] 結構安全提取正整數票價。"""
    if isinstance(node, list) and len(node) >= 2:
        val = node[1]
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
            return int(round(val))
    return None


def _extract_price_insights(
    payload: list[Any],
    *,
    min_offer_price: int | None = None,
    currency: str = "TWD",
) -> PriceInsights | None:
    """沙盒解析 script.ds:1 payload[5] 的 Google Price Insights 摘要。

    任何欄位缺失、陣列位移或數值量級不合皆靜默回傳 None，絕不影響抓票主流程。
    """
    try:
        if not isinstance(payload, list) or len(payload) <= 5:
            return None
        p5 = payload[5]
        if not isinstance(p5, list) or len(p5) < 6:
            return None

        level = p5[0]
        if not isinstance(level, int) or isinstance(level, bool) or level not in (1, 2, 3):
            return None

        current_low = _extract_nested_int_price(p5[1])
        typical_price = _extract_nested_int_price(p5[2]) or 0
        range_low = _extract_nested_int_price(p5[4])
        range_high = _extract_nested_int_price(p5[5])

        if current_low is None or range_low is None or range_high is None:
            return None
        if not (0 < range_low <= range_high):
            return None

        is_twd = currency.upper() == "TWD"
        if is_twd and (
            current_low < _MIN_VALID_ROUNDTRIP_PRICE_TWD
            or range_low < _MIN_VALID_ROUNDTRIP_PRICE_TWD
        ):
            return None

        # 量級合理性校驗：避免 Google 改版移位時把 CO2 排放量等數字誤認成票價
        if min_offer_price is not None and min_offer_price > 0:
            if not (0.25 * min_offer_price <= current_low <= 4.0 * min_offer_price):
                return None

        # 解析近 62 天逐日歷史最低價陣列，算完純量極值即丟棄原陣列（0 DB / HTML 膨脹）
        hist_prices: list[int] = []
        if len(p5) > 10 and isinstance(p5[10], list) and p5[10] and isinstance(p5[10][0], list):
            for pt in p5[10][0]:
                if not isinstance(pt, list) or len(pt) < 2:
                    continue
                ts_ms, p_val = pt[0], pt[1]
                if not isinstance(ts_ms, (int, float)) or isinstance(ts_ms, bool) or ts_ms < 1_500_000_000_000:
                    continue
                if not isinstance(p_val, (int, float)) or isinstance(p_val, bool) or p_val <= 0:
                    continue
                p_int = int(round(p_val))
                if is_twd and p_int < _MIN_VALID_ROUNDTRIP_PRICE_TWD:
                    continue
                hist_prices.append(p_int)

        if hist_prices:
            hist_sorted = sorted(hist_prices)
            hist_min = hist_sorted[0]
            hist_med = hist_sorted[len(hist_sorted) // 2]
            hist_max = hist_sorted[-1]
            hist_cnt = len(hist_sorted)
        else:
            hist_min = hist_med = hist_max = hist_cnt = 0

        return PriceInsights(
            price_level=level,
            current_low=current_low,
            typical_price=typical_price,
            range_low=range_low,
            range_high=range_high,
            hist_62d_min=hist_min,
            hist_62d_median=hist_med,
            hist_62d_max=hist_max,
            hist_62d_points=hist_cnt,
        )
    except Exception:  # noqa: BLE001
        return None


def _looks_like_blocked_html(html: str) -> bool:
    lower = html.lower()
    return any(
        sig in lower
        for sig in (
            "consent.google.com",
            "unusual traffic from your computer network",
            "google.com/sorry",
            "before you continue to google",
            "recaptcha",
        )
    )


def parse_google_flights_html(
    html: str,
    *,
    origin: str,
    dest: str,
    dest_city_code: str,
    dest_city_name: str,
    dest_country: str,
    depart_date: date,
    return_date: date,
    currency: str,
    booking_url: str,
    max_stops: int | None = 0,
    exclude_redeye: bool = False,
    redeye_start_hour: int = 0,
    redeye_end_hour: int = 6,
    raise_on_blocked: bool = False,
) -> list[FlightOffer]:
    """解析 Google Flights HTML，抓取最佳與其他航班，支援去重前濾除紅眼與雙時段保留。"""
    if not html or not html.strip():
        if raise_on_blocked:
            raise BlockedPageError(f"回傳空 HTML ({origin}->{dest} {depart_date})")
        return []

    parser = LexborHTMLParser(html)
    script = parser.css_first(r"script.ds\:1")
    if script is None:
        reason = "Consent/Bot 驗證頁" if _looks_like_blocked_html(html) else "找不到航班資料腳本 script.ds:1"
        if raise_on_blocked:
            raise BlockedPageError(f"{reason} ({origin}->{dest} {depart_date})")
        logger.warning("Google Flights 回傳頁面異常：%s (%s->%s %s)", reason, origin, dest, depart_date)
        return []

    raw_text = script.text()
    try:
        payload, is_error_status = _extract_ds1_payload(raw_text)
    except json.JSONDecodeError as exc:
        if raise_on_blocked:
            raise BlockedPageError(f"解析 Google Flights JSON 失敗 ({origin}->{dest}): {exc}") from exc
        logger.warning("解析 Google Flights JSON 失敗 (%s->%s): %s", origin, dest, exc)
        return []

    if is_error_status:
        if raise_on_blocked:
            raise TransientDataError(f"script.ds:1 含 errorHasStatus ({origin}->{dest} {depart_date})")
        return []

    if payload is None:
        if raise_on_blocked:
            raise BlockedPageError(f"script.ds:1 內容無效 ({origin}->{dest} {depart_date})")
        return []

    sections: list[tuple[bool, list]] = []
    if len(payload) > 2 and isinstance(payload[2], list) and payload[2] and isinstance(payload[2][0], list):
        sections.append((True, payload[2][0]))
    if len(payload) > 3 and isinstance(payload[3], list) and payload[3] and isinstance(payload[3][0], list):
        sections.append((False, payload[3][0]))

    offers: list[FlightOffer] = []
    raw_min_price: int | None = None
    for is_best, entries in sections:
        for item in entries:
            if not isinstance(item, list) or not item:
                continue
            price = _extract_price(item)
            if price is None:
                continue
            if currency.upper() == "TWD" and price < _MIN_VALID_ROUNDTRIP_PRICE_TWD:
                logger.warning(
                    "忽略低於稅金地板價之異常報價（< NT$%d）：%s->%s %s 報價 %d %s",
                    _MIN_VALID_ROUNDTRIP_PRICE_TWD,
                    origin,
                    dest,
                    depart_date,
                    price,
                    currency,
                )
                continue
            if raw_min_price is None or price < raw_min_price:
                raw_min_price = price

            try:
                flight_block = item[0]
                raw_airlines = flight_block[1] if isinstance(flight_block[1], list) else [str(flight_block[1])]
                segments = flight_block[2] if isinstance(flight_block[2], list) else []
            except (IndexError, TypeError):
                continue

            if not segments:
                continue

            stops = max(0, len(segments) - 1)
            if max_stops is not None and stops > max_stops:
                continue

            first_seg = segments[0]
            last_seg = segments[-1]
            try:
                seg_origin = str(first_seg[3] or origin).upper()
                seg_dest = str(last_seg[6] or dest).upper()
                dep_time = _parse_time_tuple(first_seg[8] if len(first_seg) > 8 else None)
                arr_time = _parse_time_tuple(last_seg[10] if len(last_seg) > 10 else None)
                duration_min = sum(int(s[11] or 0) for s in segments if isinstance(s, list) and len(s) > 11)
            except (IndexError, TypeError, ValueError):
                seg_origin = origin
                seg_dest = dest
                dep_time = "--:--"
                arr_time = "--:--"
                duration_min = 0

            # 去重前即排除紅眼班機，避免紅眼搶佔該航司最低價位置導致日間好班次被丟棄
            if exclude_redeye and is_redeye_departure(dep_time, redeye_start_hour, redeye_end_hour):
                continue

            raw_airline_str = ", ".join(str(a) for a in raw_airlines if a)
            airline_info: AirlineInfo = classify_airline(raw_airline_str)

            offers.append(
                FlightOffer(
                    origin=seg_origin,
                    dest=seg_dest,
                    dest_city_code=dest_city_code,
                    dest_city_name=dest_city_name,
                    dest_country=dest_country,
                    depart_date=depart_date,
                    return_date=return_date,
                    airline_code=airline_info.code,
                    airline_name=airline_info.display_name,
                    airline_raw=airline_info.raw_name,
                    carrier_type=airline_info.carrier_type,
                    price=price,
                    currency=currency,
                    depart_time=dep_time,
                    arrival_time=arr_time,
                    duration_minutes=duration_min,
                    stops=stops,
                    is_best=is_best,
                    booking_url=booking_url,
                    included_baggage_kg=airline_info.included_baggage_kg,
                    baggage_multiplier=airline_info.baggage_multiplier,
                )
            )

    insights = _extract_price_insights(
        payload,
        min_offer_price=raw_min_price,
        currency=currency,
    )

    # 同一組「航線+航空公司+時段群組（日間黃金班 vs 晚班）」各保留最便宜 1 班，
    # 避免晚去班機只便宜幾百元就吞掉同航司的早去黃金班次
    best_by_slot: dict[tuple[str, str, str, str], FlightOffer] = {}
    for offer in offers:
        slot_grp = departure_slot_group(offer.depart_time)
        key = (offer.origin, offer.dest, offer.airline_name, slot_grp)
        prev = best_by_slot.get(key)
        if prev is None or offer.price < prev.price or (offer.price == prev.price and offer.is_best and not prev.is_best):
            best_by_slot[key] = offer

    deduped = sorted(best_by_slot.values(), key=lambda x: x.price)
    if insights is not None:
        deduped = [replace(o, price_insights=insights) for o in deduped]
    return deduped


class GoogleFlightsFetcher:
    """具備逾時控制、狀態分類、全域節流、指數退避與熔斷器的 Google Flights 抓取器。"""

    def __init__(
        self,
        config: AppConfig,
        *,
        sleep_fn: Callable[[float], None] = time.sleep,
        rate_limiter: GlobalRateLimiter | None = None,
        circuit_breaker: CircuitBreaker | None = None,
        fetch_html_fn: Callable[[Any], str] | None = None,
        retry_transient_data: bool = True,
        warmup_session: bool = True,
        proxy_url: str | None = None,
        session_rotate_every: int = _DEFAULT_SESSION_ROTATE_EVERY,
    ) -> None:
        self.config = config
        self._sleep = sleep_fn
        self._rate_limiter = rate_limiter or GlobalRateLimiter(
            config.scanner.delay_min_seconds,
            config.scanner.delay_max_seconds,
            sleep_fn=sleep_fn,
        )
        self._circuit_breaker = circuit_breaker or CircuitBreaker(
            cooldown_after_blocks=config.scanner.cooldown_after_blocks,
            trip_threshold=config.scanner.circuit_breaker_threshold,
            probe_early_abort=(not retry_transient_data),
            sleep_fn=sleep_fn,
            on_cooldown=lambda: self._rate_limiter.slow_down(0.5),
            on_pause=self._rate_limiter.pause_for,
        )
        self._custom_fetch_html = fetch_html_fn
        self._retry_transient_data = retry_transient_data
        self._warmup_session = warmup_session
        env_proxy = os.getenv("FLIGHTS_PROXY", "").strip()
        self._proxy_url = (proxy_url if proxy_url is not None else env_proxy) or None
        self._thread_local = threading.local()
        self._epoch_lock = threading.Lock()
        self._client_epoch = 0
        self._session_rotate_every = max(0, int(session_rotate_every))
        self._requests_since_rotate = 0

    @property
    def circuit_breaker(self) -> CircuitBreaker:
        return self._circuit_breaker

    def _invalidate_all_clients(self) -> None:
        """遞增全域 Client epoch，讓所有 worker 執行緒於下次查詢自動重建乾淨 Session。"""
        with self._epoch_lock:
            self._client_epoch += 1
            self._requests_since_rotate = 0
        self._reset_thread_client()

    def _maybe_rotate_session(self) -> None:
        """每累計服務滿 N 筆請求後，於第 N+1 筆遞增 epoch，促使所有 worker 輪換乾淨 HTTP/2 Session。"""
        if self._session_rotate_every <= 0:
            return
        rotated = False
        with self._epoch_lock:
            if self._requests_since_rotate >= self._session_rotate_every:
                self._requests_since_rotate = 1
                self._client_epoch += 1
                rotated = True
            else:
                self._requests_since_rotate += 1
        if rotated:
            logger.info("已累計 %d 筆請求，主動輪換 HTTP/2 Session 與瀏覽器指紋。", self._session_rotate_every)

    def _get_thread_client(self) -> Any:
        # 保留合法 Cookie，僅於 403/429/封鎖、全域冷卻或累計達 session_rotate_every 筆時重建新指紋 Session
        with self._epoch_lock:
            current_epoch = self._client_epoch
        client = getattr(self._thread_local, "client", None)
        client_epoch = getattr(self._thread_local, "client_epoch", -1)
        if client is not None and client_epoch != current_epoch:
            self._reset_thread_client()
            client = None
        if client is None and _PRIMP_CLIENT_CLS is not None:
            last_profile = getattr(self._thread_local, "last_profile", None)
            candidates = [p for p in _BROWSER_PROFILES if p != last_profile] or list(_BROWSER_PROFILES)
            impersonate, impersonate_os = random.choice(candidates)
            self._thread_local.last_profile = (impersonate, impersonate_os)
            client_kwargs: dict[str, Any] = {
                "impersonate": impersonate,
                "impersonate_os": impersonate_os,
                "referer": True,
                "cookie_store": True,
                "timeout": self.config.scanner.request_timeout_seconds,
            }
            if self._proxy_url:
                client_kwargs["proxy"] = self._proxy_url
            try:
                client = _PRIMP_CLIENT_CLS(**client_kwargs)
            except Exception:  # noqa: BLE001
                client_kwargs.pop("impersonate", None)
                client_kwargs.pop("impersonate_os", None)
                client = _PRIMP_CLIENT_CLS(**client_kwargs)
            if self._warmup_session and self._custom_fetch_html is None:
                try:
                    client.get(
                        _GOOGLE_FLIGHTS_WARMUP_URL,
                        params={"hl": "zh-TW", "curr": self.config.general.currency},
                        headers=_DEFAULT_HEADERS,
                    )
                except Exception:  # noqa: BLE001
                    pass
            self._thread_local.client = client
            self._thread_local.client_epoch = current_epoch
        return client

    def _reset_thread_client(self) -> None:
        client = getattr(self._thread_local, "client", None)
        if client is not None:
            close_fn = getattr(client, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:  # noqa: BLE001
                    pass
            delattr(self._thread_local, "client")
        if hasattr(self._thread_local, "client_epoch"):
            delattr(self._thread_local, "client_epoch")

    def _default_fetch_html(self, query: Any) -> str:
        self._maybe_rotate_session()
        client = self._get_thread_client()
        if client is None:
            return fetch_flights_html(query)

        params = query.params() if hasattr(query, "params") else {"q": str(query)}
        try:
            res = client.get(_GOOGLE_FLIGHTS_URL, params=params, headers=_DEFAULT_HEADERS)
        except Exception as exc:  # noqa: BLE001
            self._reset_thread_client()
            raise TransientFetchError(f"HTTP 請求逾時或連線錯誤：{exc}") from exc

        status_code = getattr(res, "status_code", 200)
        if status_code == 429:
            self._reset_thread_client()
            raise RateLimitError("HTTP 429 Too Many Requests")
        if status_code == 403:
            self._reset_thread_client()
            raise BlockedPageError("HTTP 403 Forbidden")
        if status_code >= 500:
            raise TransientFetchError(f"HTTP {status_code} 伺服器錯誤")
        if status_code >= 400:
            raise BlockedPageError(f"HTTP {status_code} 異常回應")
        return res.text

    def fetch_route_result(
        self,
        *,
        origin: str,
        dest: str,
        dest_city_code: str,
        dest_city_name: str,
        dest_country: str,
        depart_date: date,
        return_date: date,
    ) -> FetchResult:
        """查詢單一航線與日期，回傳含狀態碼與錯誤細節的結構化 FetchResult。"""
        if self._circuit_breaker.is_open:
            return FetchResult(offers=[], status="circuit_open", error_message="熔斷器已開啟，略過查詢")

        max_stops = self.config.general.max_stops
        q = create_query(
            flights=[
                FlightQuery(
                    date=depart_date.isoformat(),
                    from_airport=origin,
                    to_airport=dest,
                    max_stops=max_stops,
                ),
                FlightQuery(
                    date=return_date.isoformat(),
                    from_airport=dest,
                    to_airport=origin,
                    max_stops=max_stops,
                ),
            ],
            trip="round-trip",
            passengers=Passengers(adults=self.config.general.adults),
            seat=self.config.general.seat,
            currency=self.config.general.currency,
            language="zh-TW",
            max_stops=max_stops,
        )
        booking_url = q.url()
        fetch_fn = self._custom_fetch_html or self._default_fetch_html

        last_err: Exception | None = None
        last_blocked = False
        last_transient_data = False
        max_attempts = self.config.scanner.max_retries + 1

        for attempt in range(max_attempts):
            if self._circuit_breaker.is_open:
                return FetchResult(offers=[], status="circuit_open", error_message="熔斷器已開啟，略過查詢")

            self._rate_limiter.wait()
            try:
                html = fetch_fn(q)
                offers = parse_google_flights_html(
                    html,
                    origin=origin,
                    dest=dest,
                    dest_city_code=dest_city_code,
                    dest_city_name=dest_city_name,
                    dest_country=dest_country,
                    depart_date=depart_date,
                    return_date=return_date,
                    currency=self.config.general.currency,
                    booking_url=booking_url,
                    max_stops=max_stops,
                    exclude_redeye=self.config.general.exclude_redeye,
                    redeye_start_hour=self.config.general.redeye_start_hour,
                    redeye_end_hour=self.config.general.redeye_end_hour,
                    raise_on_blocked=True,
                )
                self._circuit_breaker.record_success()
                return FetchResult(offers=offers, status="ok" if offers else "empty")
            except TransientDataError as exc:
                # Google 後端 errorHasStatus：不刪除合法 Cookie（避免誘發 /sgsync 死循環）；
                # 雲端分片模式（retry_transient_data=False）零即時重試，直接交給下一輪新 IP 補抓
                last_err = exc
                last_blocked = False
                last_transient_data = True
                logger.warning(
                    "Google 後端暫無資料 (%s->%s %s~%s) 第 %d 次：%s",
                    origin,
                    dest,
                    depart_date,
                    return_date,
                    attempt + 1,
                    exc,
                )
                if (not self._retry_transient_data) or attempt >= 1:
                    break
                self._sleep(random.uniform(0.8, 1.6))
                continue
            except (RateLimitError, BlockedPageError) as exc:
                last_err = exc
                last_blocked = True
                last_transient_data = False
                # 軟封鎖／/sgsync／空腳本頁立刻重置該執行緒的 HTTP Client，根除 session 污染
                self._reset_thread_client()
                logger.warning(
                    "查詢遭封鎖／限流 (%s->%s %s~%s) 第 %d/%d 次：%s",
                    origin,
                    dest,
                    depart_date,
                    return_date,
                    attempt + 1,
                    max_attempts,
                    exc,
                )
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                last_blocked = False
                last_transient_data = False
                logger.warning(
                    "查詢失敗 (%s->%s %s~%s) 第 %d/%d 次：%s",
                    origin,
                    dest,
                    depart_date,
                    return_date,
                    attempt + 1,
                    max_attempts,
                    exc,
                )

            if attempt < max_attempts - 1:
                # 指數退避 + Full Jitter，避免並發重試同步撞牆
                backoff_cap = min(30.0, 2.5 * (2**attempt))
                self._sleep(random.uniform(1.0, max(1.5, backoff_cap)))

        # 僅在整筆查詢重試皆失敗後才向熔斷器計數 1 次（避免單筆查詢重試 3 次就放大成 3 次封鎖）
        if last_blocked and self._circuit_breaker.record_block():
            return FetchResult(offers=[], status="circuit_open", error_message=str(last_err or ""))
        if last_transient_data:
            soft_action = self._circuit_breaker.record_soft_throttle()
            if soft_action == "tripped":
                return FetchResult(offers=[], status="circuit_open", error_message=str(last_err or ""))
            if soft_action == "cooldown":
                self._invalidate_all_clients()

        logger.error(
            "放棄查詢 (%s->%s %s~%s)，最後錯誤：%s",
            origin,
            dest,
            depart_date,
            return_date,
            last_err,
        )
        return FetchResult(
            offers=[],
            status="blocked" if last_blocked else "error",
            error_message=str(last_err or ""),
        )

    def fetch_route(
        self,
        *,
        origin: str,
        dest: str,
        dest_city_code: str,
        dest_city_name: str,
        dest_country: str,
        depart_date: date,
        return_date: date,
    ) -> list[FlightOffer]:
        """向下相容介面：僅回傳航班報價清單。"""
        return self.fetch_route_result(
            origin=origin,
            dest=dest,
            dest_city_code=dest_city_code,
            dest_city_name=dest_city_name,
            dest_country=dest_country,
            depart_date=depart_date,
            return_date=return_date,
        ).offers
