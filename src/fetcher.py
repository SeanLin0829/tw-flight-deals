"""Google Flights 免費即時票價擷取引擎（含逾時控制、狀態分類、全域限流、熔斷器與雙時段保留）。"""

from __future__ import annotations

import base64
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
class ReturnFlightOption:
    """Google Flights 第二步查得之真實回程航班選項（僅對達標特價精選補抓）。"""

    id: str
    flight_no: str
    airline_name: str
    depart_time: str
    arrival_time: str
    next_day: bool
    duration_minutes: int
    price_delta: int
    is_base: bool = False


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
    outbound_segments: tuple[tuple[str, str, str, str, str], ...] = ()
    return_options: tuple[ReturnFlightOption, ...] = ()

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
        self._base_min = self._min_interval
        self._base_max = self._max_interval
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
            cap_min = max(self._base_min, self._min_interval, max_cap)
            cap_max = max(self._base_max, self._max_interval, max_cap + 1.0)
            new_min = min(cap_min, self._min_interval + extra_seconds)
            new_max = min(cap_max, self._max_interval + extra_seconds)
            if new_min == self._min_interval and new_max == self._max_interval:
                return
            self._min_interval = new_min
            self._max_interval = new_max
            logger.warning(
                "已啟動自適應降速，全域請求間隔調整為 %.2f ~ %.2f 秒",
                self._min_interval,
                self._max_interval,
            )

    def speed_up(self, step_seconds: float = 0.10) -> None:
        """穩定回調：連續成功達標後逐步將請求間隔恢復至基準值（不低於基準間隔）。"""
        if step_seconds <= 0:
            return
        with self._lock:
            new_min = max(self._base_min, self._min_interval - step_seconds)
            new_max = max(self._base_max, self._max_interval - step_seconds)
            if new_min == self._min_interval and new_max == self._max_interval:
                return
            self._min_interval = new_min
            self._max_interval = new_max
            logger.info(
                "連線狀態穩定，全域請求間隔逐步回調為 %.2f ~ %.2f 秒",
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
        soft_window_size: int = 25,
        soft_window_fail_ratio: float = 0.20,
        combined_cooldown_after: int = 3,
        cooldown_debounce_seconds: float = 120.0,
        recovery_successes: int = 50,
        cooldown_min_seconds: float = 20.0,
        cooldown_max_seconds: float = 35.0,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
        on_cooldown: Callable[[], None] | None = None,
        on_pause: Callable[[float], None] | None = None,
        on_recovery: Callable[[], None] | None = None,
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
        self._soft_window_size = max(1, soft_window_size)
        self._soft_window_fail_ratio = soft_window_fail_ratio
        self._combined_cooldown_after = max(1, combined_cooldown_after)
        self._cooldown_debounce = max(0.0, cooldown_debounce_seconds)
        self._recovery_successes = max(1, recovery_successes)
        self._cooldown_min = cooldown_min_seconds
        self._cooldown_max = cooldown_max_seconds
        self._sleep = sleep_fn
        self._monotonic = monotonic_fn
        self._on_cooldown = on_cooldown
        self._on_pause = on_pause
        self._on_recovery = on_recovery
        self._lock = threading.Lock()
        self._consecutive_blocks = 0
        self._total_blocks = 0
        self._consecutive_soft_errors = 0
        self._total_soft_errors = 0
        self._consecutive_any_failures = 0
        self._consecutive_successes = 0
        self._last_gentle_cooldown_at = -1e9
        self._total_outcomes = 0
        self._total_successes = 0
        self._recent_outcomes: deque[bool] = deque(
            maxlen=max(self._window_size, self._probe_size, self._soft_window_size)
        )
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
        trigger_recovery = False
        with self._lock:
            self._consecutive_blocks = 0
            self._consecutive_soft_errors = 0
            self._consecutive_any_failures = 0
            self._consecutive_successes += 1
            self._total_outcomes += 1
            self._total_successes += 1
            self._recent_outcomes.append(False)
            if self._consecutive_successes >= self._recovery_successes:
                self._consecutive_successes = 0
                trigger_recovery = True
        if trigger_recovery and self._on_recovery is not None:
            self._on_recovery()

    def record_empty(self) -> None:
        """合法頁面但 0 航班：不歸零連敗計數（防 Google 靜默假空查掩蓋連續失敗），亦不計入失敗。"""
        with self._lock:
            self._consecutive_successes = 0

    def _should_gentle_cooldown_locked(self) -> str | None:
        """在鎖內判斷是否達合併連敗或滑動軟限流視窗門檻（受防抖間隔保護）。"""
        now = self._monotonic()
        if now - self._last_gentle_cooldown_at < self._cooldown_debounce:
            return None
        if self._consecutive_any_failures >= self._combined_cooldown_after:
            self._last_gentle_cooldown_at = now
            return f"合併連續失敗 {self._consecutive_any_failures} 筆"
        if len(self._recent_outcomes) >= self._soft_window_size:
            recent = list(self._recent_outcomes)[-self._soft_window_size :]
            win_fails = sum(1 for failed in recent if failed)
            ratio = win_fails / self._soft_window_size
            if ratio >= self._soft_window_fail_ratio:
                self._last_gentle_cooldown_at = now
                return f"近期視窗失敗率 {win_fails}/{self._soft_window_size} ({ratio * 100:.0f}%)"
        return None

    def _apply_cooldown(self, pause_sec: float) -> None:
        if pause_sec <= 0:
            return
        if self._on_pause is not None:
            self._on_pause(pause_sec)
        if self._on_cooldown is not None:
            self._on_cooldown()
        self._sleep(pause_sec)

    def record_soft_throttle(self) -> str:
        """記錄一次 Google 後端 errorHasStatus（靜默軟限流）。

        - 先檢查冷啟動探針與滑動視窗失敗率，達標立刻回傳 'tripped' 秒棄髒 IP。
        - 偶發 1~(soft_cooldown_after-1) 次：若亦未達合併連敗/25筆軟視窗則回傳 'ok'。
        - 連續達 soft_cooldown_after 倍數或軟視窗超標：觸發真全域冷卻與降速，回傳 'cooldown'。
        """
        pause_sec = 0.0
        with self._lock:
            self._consecutive_soft_errors += 1
            self._total_soft_errors += 1
            self._consecutive_any_failures += 1
            self._consecutive_successes = 0
            self._total_outcomes += 1
            self._recent_outcomes.append(True)
            if self._tripped:
                return "tripped"
            if self._check_window_trip_locked():
                return "tripped"
            if self._consecutive_soft_errors >= self._soft_trip_threshold:
                self._trip_reason = f"連續 {self._consecutive_soft_errors} 筆查詢回傳 errorHasStatus"
                logger.error(
                    "連續 %d 筆查詢回傳 errorHasStatus（Google 靜默軟限流），觸發保護性熔斷中止剩餘查詢！",
                    self._consecutive_soft_errors,
                )
                self._tripped = True
                return "tripped"
            if self._consecutive_soft_errors % self._soft_cooldown_after == 0:
                self._last_gentle_cooldown_at = self._monotonic()
                pause_sec = random.uniform(self._cooldown_min, self._cooldown_max)
                logger.warning(
                    "連續 %d 筆查詢回傳 errorHasStatus（疑似靜默軟限流），自動全域冷卻 %.1f 秒並自適應降速...",
                    self._consecutive_soft_errors,
                    pause_sec,
                )
            else:
                reason = self._should_gentle_cooldown_locked()
                if reason:
                    pause_sec = random.uniform(15.0, 22.0)
                    logger.warning(
                        "偵測到 %s，自動全域溫和冷卻 %.1f 秒並微幅降速...",
                        reason,
                        pause_sec,
                    )
        if pause_sec > 0:
            self._apply_cooldown(pause_sec)
            return "cooldown"
        return "ok"

    def record_block(self) -> bool:
        """記錄一次封鎖/限流查詢；觸發真全域冷卻並通知降速，達上限或滑動視窗超標則熔斷回傳 True。"""
        pause_sec = 0.0
        with self._lock:
            self._consecutive_blocks += 1
            self._total_blocks += 1
            self._consecutive_any_failures += 1
            self._consecutive_successes = 0
            self._total_outcomes += 1
            self._recent_outcomes.append(True)
            if self._tripped:
                return True
            if self._check_window_trip_locked():
                return True
            if self._consecutive_blocks >= self._trip_threshold:
                self._trip_reason = f"連續 {self._consecutive_blocks} 筆查詢遭封鎖／限流"
                logger.error(
                    "連續 %d 筆查詢遭遇限流／封鎖，觸發熔斷器中止剩餘查詢！",
                    self._consecutive_blocks,
                )
                self._tripped = True
                return True
            if self._consecutive_blocks % self._cooldown_after == 0:
                self._last_gentle_cooldown_at = self._monotonic()
                pause_sec = random.uniform(self._cooldown_min, self._cooldown_max)
                logger.warning(
                    "連續 %d 筆查詢遭遇封鎖／限流，自動全域冷卻 %.1f 秒並自適應降速...",
                    self._consecutive_blocks,
                    pause_sec,
                )
            else:
                reason = self._should_gentle_cooldown_locked()
                if reason:
                    pause_sec = random.uniform(15.0, 22.0)
                    logger.warning(
                        "偵測到 %s，自動全域溫和冷卻 %.1f 秒並微幅降速...",
                        reason,
                        pause_sec,
                    )
        if pause_sec > 0:
            self._apply_cooldown(pause_sec)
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


def _parse_date_tuple(value: Any) -> str | None:
    """安全解析 Google Flights [year, month, day] 日期陣列為 ISO 字串。"""
    if not isinstance(value, (list, tuple)) or len(value) < 3:
        return None
    y, m, d = value[0], value[1], value[2]
    if any(isinstance(v, bool) or not isinstance(v, int) for v in (y, m, d)):
        return None
    try:
        return date(y, m, d).isoformat()
    except ValueError:
        return None


def _extract_seg_carrier_flight(seg: Any) -> tuple[str, str] | None:
    """從航段 seg[22] 安全抽取 (航空公司代碼, 班號)。"""
    if not isinstance(seg, list) or len(seg) <= 22 or not isinstance(seg[22], list) or len(seg[22]) < 2:
        return None
    carrier = str(seg[22][0] or "").strip().upper()
    raw_num = seg[22][1]
    fnum = "" if raw_num is None else str(raw_num).strip()
    if not carrier or not fnum:
        return None
    return carrier, fnum


def _extract_outbound_segments(
    segments: list[Any],
    fallback_origin: str,
    fallback_dest: str,
    fallback_date: date,
) -> tuple[tuple[str, str, str, str, str], ...]:
    """抽取第一步去程每個航段的 (origin, dep_date_iso, dest, carrier, flight_num) 以組裝第二步回程查詢。"""
    extracted: list[tuple[str, str, str, str, str]] = []
    for seg in segments:
        cf = _extract_seg_carrier_flight(seg)
        if cf is None:
            return ()
        s_orig = str((seg[3] if len(seg) > 3 else None) or fallback_origin).strip().upper()
        s_dest = str((seg[6] if len(seg) > 6 else None) or fallback_dest).strip().upper()
        if not s_orig or not s_dest:
            return ()
        s_date = _parse_date_tuple(seg[20] if len(seg) > 20 else None) or fallback_date.isoformat()
        extracted.append((s_orig, s_date, s_dest, cf[0], cf[1]))
    return tuple(extracted)


def _pb_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _pb_bytes(field_no: int, data: bytes) -> bytes:
    return _pb_varint((field_no << 3) | 2) + _pb_varint(len(data)) + data


def _pb_str(field_no: int, text: str) -> bytes:
    return _pb_bytes(field_no, text.encode("utf-8"))


class _RawTfsQuery:
    """帶自訂 SelectedFlight 的 Google Flights 第二步查詢包裝器。"""

    def __init__(self, tfs: str, *, language: str = "zh-TW", currency: str = "TWD") -> None:
        self.tfs = tfs
        self.language = language
        self.currency = currency

    def params(self) -> dict[str, str]:
        return {"tfs": self.tfs, "hl": self.language, "curr": self.currency}

    def url(self) -> str:
        return f"{_GOOGLE_FLIGHTS_URL}?tfs={self.tfs}&hl={self.language}&curr={self.currency}"


def build_return_flights_query(
    *,
    origin: str,
    dest: str,
    depart_date: date,
    return_date: date,
    outbound_segments: tuple[tuple[str, str, str, str, str], ...],
    adults: int = 1,
    seat: str = "economy",
    currency: str = "TWD",
    language: str = "zh-TW",
    max_stops: int | None = 0,
) -> _RawTfsQuery:
    """組裝鎖定去程班次後查詢回程清單的 Google Flights 第二步 ?tfs 查詢。"""
    base_q = create_query(
        flights=[
            FlightQuery(date=depart_date.isoformat(), from_airport=origin, to_airport=dest, max_stops=max_stops),
            FlightQuery(date=return_date.isoformat(), from_airport=dest, to_airport=origin, max_stops=max_stops),
        ],
        trip="round-trip",
        passengers=Passengers(adults=adults),
        seat=seat,  # type: ignore[arg-type]
        currency=currency,
        language=language,
        max_stops=max_stops,
    )
    info_pb = base_q.pb()
    fd0_bytes = info_pb.data[0].SerializeToString()
    for s_orig, s_date, s_dest, carrier, fnum in outbound_segments:
        # Google Flights FlightData.selected_flights (field 4): 1=origin, 2=date, 3=dest, 5=carrier, 6=flight_num
        sel = (
            _pb_str(1, s_orig)
            + _pb_str(2, s_date)
            + _pb_str(3, s_dest)
            + _pb_str(5, carrier)
            + _pb_str(6, fnum)
        )
        fd0_bytes += _pb_bytes(4, sel)
    fd1_bytes = info_pb.data[1].SerializeToString()
    info_pb.ClearField("data")
    rest_bytes = info_pb.SerializeToString()
    tfs_bytes = _pb_bytes(3, fd0_bytes) + _pb_bytes(3, fd1_bytes) + rest_bytes
    tfs_b64 = base64.urlsafe_b64encode(tfs_bytes).decode("ascii").rstrip("=")
    return _RawTfsQuery(tfs_b64, language=language, currency=currency)


def _return_slot_bucket(hhmm: str) -> str:
    try:
        hour = int(hhmm.split(":", 1)[0])
    except (ValueError, IndexError):
        return "other"
    if hour < 6 or hour >= 23:
        return "red_eye"
    if hour < 12:
        return "morning"
    if hour < 17:
        return "afternoon"
    return "late"


def _load_ds1_sections(
    html: str,
    *,
    context_label: str,
    raise_on_blocked: bool,
) -> tuple[list[Any], list[tuple[bool, list[Any]]]] | None:
    """解析 Google Flights HTML 內的 script.ds:1 並回傳 (payload, sections)；異常時依 raise_on_blocked 處理。"""
    if not html or not html.strip():
        if raise_on_blocked:
            raise BlockedPageError(f"回傳空 HTML ({context_label})")
        return None

    parser = LexborHTMLParser(html)
    script = parser.css_first(r"script.ds\:1")
    if script is None:
        reason = "Consent/Bot 驗證頁" if _looks_like_blocked_html(html) else "找不到航班資料腳本 script.ds:1"
        if raise_on_blocked:
            raise BlockedPageError(f"{reason} ({context_label})")
        logger.warning("Google Flights 回傳頁面異常：%s (%s)", reason, context_label)
        return None

    raw_text = script.text()
    try:
        payload, is_error_status = _extract_ds1_payload(raw_text)
    except json.JSONDecodeError as exc:
        if raise_on_blocked:
            raise BlockedPageError(f"解析 Google Flights JSON 失敗 ({context_label}): {exc}") from exc
        logger.warning("解析 Google Flights JSON 失敗 (%s): %s", context_label, exc)
        return None

    if is_error_status:
        if raise_on_blocked:
            raise TransientDataError(f"script.ds:1 含 errorHasStatus ({context_label})")
        return None

    if payload is None:
        if raise_on_blocked:
            raise BlockedPageError(f"script.ds:1 內容無效 ({context_label})")
        return None

    sections: list[tuple[bool, list[Any]]] = []
    if len(payload) > 2 and isinstance(payload[2], list) and payload[2] and isinstance(payload[2][0], list):
        sections.append((True, payload[2][0]))
    if len(payload) > 3 and isinstance(payload[3], list) and payload[3] and isinstance(payload[3][0], list):
        sections.append((False, payload[3][0]))
    return payload, sections


def _extract_segment_timing(
    segments: list[Any],
    fallback_origin: str,
    fallback_dest: str,
) -> tuple[str, str, str, str, int]:
    """抽取航段清單的起訖機場、出發/抵達時刻與總飛行分鐘數。"""
    first_seg = segments[0]
    last_seg = segments[-1]
    try:
        seg_origin = str(first_seg[3] or fallback_origin).upper()
        seg_dest = str(last_seg[6] or fallback_dest).upper()
        dep_time = _parse_time_tuple(first_seg[8] if len(first_seg) > 8 else None)
        arr_time = _parse_time_tuple(last_seg[10] if len(last_seg) > 10 else None)
        duration_min = sum(int(s[11] or 0) for s in segments if isinstance(s, list) and len(s) > 11)
        return seg_origin, seg_dest, dep_time, arr_time, duration_min
    except (IndexError, TypeError, ValueError):
        return fallback_origin, fallback_dest, "--:--", "--:--", 0


def parse_google_return_flights_html(
    html: str,
    *,
    base_price: int,
    currency: str = "TWD",
    max_stops: int | None = 0,
    max_options: int = 6,
    raise_on_blocked: bool = False,
) -> tuple[ReturnFlightOption, ...]:
    """解析 Google Flights 第二步回程頁面，精選兼顧時段與票價的真實回程航班選項。"""
    loaded = _load_ds1_sections(
        html,
        context_label="return_flights",
        raise_on_blocked=raise_on_blocked,
    )
    if loaded is None:
        return ()
    _, sections = loaded

    raw_candidates: list[dict[str, Any]] = []
    for _, entries in sections:
        for item in entries:
            if not isinstance(item, list) or not item:
                continue
            price = _extract_price(item)
            if price is None:
                continue
            if currency.upper() == "TWD" and price < _MIN_VALID_ROUNDTRIP_PRICE_TWD:
                continue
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

            _, _, dep_time, arr_time, duration_min = _extract_segment_timing(segments, "", "")
            if dep_time == "--:--" or arr_time == "--:--":
                continue

            first_seg = segments[0]
            last_seg = segments[-1]
            dep_iso = _parse_date_tuple(first_seg[20] if isinstance(first_seg, list) and len(first_seg) > 20 else None)
            arr_iso = _parse_date_tuple(last_seg[21] if isinstance(last_seg, list) and len(last_seg) > 21 else None)
            next_day = (arr_iso > dep_iso) if (dep_iso and arr_iso) else (arr_time < dep_time)

            raw_airline_str = ", ".join(str(a) for a in raw_airlines if a)
            airline_info = classify_airline(raw_airline_str)
            cf = _extract_seg_carrier_flight(first_seg)
            flight_no = f"{cf[0]}{cf[1]}" if cf else (airline_info.code or airline_info.display_name)
            raw_candidates.append(
                {
                    "flight_no": flight_no,
                    "airline_name": airline_info.display_name,
                    "depart_time": dep_time,
                    "arrival_time": arr_time,
                    "next_day": next_day,
                    "duration_minutes": duration_min,
                    "price": price,
                }
            )

    if not raw_candidates:
        return ()

    # 同班號/起降時刻去重，僅保留最低總價
    dedup: dict[tuple[str, str, str], dict[str, Any]] = {}
    for cand in raw_candidates:
        key = (cand["flight_no"], cand["depart_time"], cand["arrival_time"])
        prev = dedup.get(key)
        if prev is None or cand["price"] < prev["price"]:
            dedup[key] = cand

    limit = max(1, int(max_options))
    by_price = sorted(dedup.values(), key=lambda c: (c["price"], c["depart_time"]))

    # 各時段優先保留 1 筆最便宜代表，剩餘名額再依最便宜補滿，避免被單一時段佔光
    picked: list[dict[str, Any]] = []
    picked_keys: set[tuple[str, str, str]] = set()
    seen_buckets: set[str] = set()
    for cand in by_price:
        if len(picked) >= limit:
            break
        bucket = _return_slot_bucket(cand["depart_time"])
        if bucket not in seen_buckets:
            seen_buckets.add(bucket)
            picked.append(cand)
            picked_keys.add((cand["flight_no"], cand["depart_time"], cand["arrival_time"]))
    for cand in by_price:
        if len(picked) >= limit:
            break
        k = (cand["flight_no"], cand["depart_time"], cand["arrival_time"])
        if k not in picked_keys:
            picked.append(cand)
            picked_keys.add(k)

    picked.sort(key=lambda c: (c["depart_time"], c["price"]))
    ref_price = base_price if base_price > 0 else min(c["price"] for c in picked)
    base_target = min(picked, key=lambda c: (c["price"] - ref_price, c["depart_time"]))
    base_key = (base_target["flight_no"], base_target["depart_time"], base_target["arrival_time"])

    seen_ids: dict[str, int] = {}
    result: list[ReturnFlightOption] = []
    for cand in picked:
        base_id = f"{cand['flight_no']}_{cand['depart_time'].replace(':', '')}"
        cnt = seen_ids.get(base_id, 0) + 1
        seen_ids[base_id] = cnt
        opt_id = base_id if cnt == 1 else f"{base_id}_{cnt}"
        ck = (cand["flight_no"], cand["depart_time"], cand["arrival_time"])
        result.append(
            ReturnFlightOption(
                id=opt_id,
                flight_no=cand["flight_no"],
                airline_name=cand["airline_name"],
                depart_time=cand["depart_time"],
                arrival_time=cand["arrival_time"],
                next_day=bool(cand["next_day"]),
                duration_minutes=int(cand["duration_minutes"]),
                price_delta=int(cand["price"] - ref_price),
                is_base=(ck == base_key),
            )
        )
    return tuple(result)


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
    loaded = _load_ds1_sections(
        html,
        context_label=f"{origin}->{dest} {depart_date}",
        raise_on_blocked=raise_on_blocked,
    )
    if loaded is None:
        return []
    payload, sections = loaded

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

            seg_origin, seg_dest, dep_time, arr_time, duration_min = _extract_segment_timing(
                segments, origin, dest
            )

            # 去重前即排除紅眼班機，避免紅眼搶佔該航司最低價位置導致日間好班次被丟棄
            if exclude_redeye and is_redeye_departure(dep_time, redeye_start_hour, redeye_end_hour):
                continue

            raw_airline_str = ", ".join(str(a) for a in raw_airlines if a)
            airline_info: AirlineInfo = classify_airline(raw_airline_str)
            outbound_segs = _extract_outbound_segments(segments, seg_origin, seg_dest, depart_date)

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
                    outbound_segments=outbound_segs,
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
            on_cooldown=lambda: self._rate_limiter.slow_down(0.20, max_cap=1.60),
            on_pause=self._rate_limiter.pause_for,
            on_recovery=lambda: self._rate_limiter.speed_up(0.10),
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
                self._rate_limiter.wait()
                try:
                    warm_res = client.get(
                        _GOOGLE_FLIGHTS_WARMUP_URL,
                        params={"hl": "zh-TW", "curr": self.config.general.currency},
                        headers=_DEFAULT_HEADERS,
                    )
                except Exception as exc:  # noqa: BLE001
                    self._close_client_safely(client)
                    raise TransientFetchError(f"Warmup 連線錯誤：{exc}") from exc

                warm_status = getattr(warm_res, "status_code", 200)
                warm_url = str(getattr(warm_res, "url", "")).lower()
                if warm_status == 429:
                    self._close_client_safely(client)
                    raise RateLimitError("Warmup HTTP 429 Too Many Requests")
                if (
                    warm_status >= 400
                    or "/sgsync" in warm_url
                    or "consent.google.com" in warm_url
                    or "google.com/sorry" in warm_url
                ):
                    self._close_client_safely(client)
                    raise BlockedPageError(f"Warmup 遭攔截 (status={warm_status}, url={warm_url[:120]})")
            self._thread_local.client = client
            self._thread_local.client_epoch = current_epoch
        return client

    @staticmethod
    def _close_client_safely(client: Any) -> None:
        close_fn = getattr(client, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:  # noqa: BLE001
                pass

    def _reset_thread_client(self) -> None:
        client = getattr(self._thread_local, "client", None)
        if client is not None:
            self._close_client_safely(client)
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
        max_soft_retries = 2 if self._retry_transient_data else 0
        max_total_attempts = max_attempts + max_soft_retries
        hard_attempts = 0
        soft_retry_count = 0

        for _ in range(max_total_attempts):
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
                if offers:
                    self._circuit_breaker.record_success()
                    return FetchResult(offers=offers, status="ok")
                self._circuit_breaker.record_empty()
                return FetchResult(offers=[], status="empty")
            except TransientDataError as exc:
                # Google 後端 errorHasStatus：不刪除合法 Cookie（避免誘發 /sgsync 死循環）；
                # 雲端分片模式（retry_transient_data=False）零即時重試，本機模式保有獨立軟限流重試額度
                last_err = exc
                last_blocked = False
                last_transient_data = True
                soft_retry_count += 1
                logger.warning(
                    "Google 後端暫無資料 (%s->%s %s~%s) 第 %d 次：%s",
                    origin,
                    dest,
                    depart_date,
                    return_date,
                    soft_retry_count,
                    exc,
                )
                if (not self._retry_transient_data) or soft_retry_count > max_soft_retries:
                    break
                self._sleep(random.uniform(3.0, 5.5))
                continue
            except (RateLimitError, BlockedPageError) as exc:
                last_err = exc
                last_blocked = True
                last_transient_data = False
                hard_attempts += 1
                # 軟封鎖／/sgsync／空腳本頁立刻重置該執行緒的 HTTP Client，根除 session 污染
                self._reset_thread_client()
                logger.warning(
                    "查詢遭封鎖／限流 (%s->%s %s~%s) 第 %d/%d 次：%s",
                    origin,
                    dest,
                    depart_date,
                    return_date,
                    hard_attempts,
                    max_attempts,
                    exc,
                )
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                last_blocked = False
                last_transient_data = False
                hard_attempts += 1
                logger.warning(
                    "查詢失敗 (%s->%s %s~%s) 第 %d/%d 次：%s",
                    origin,
                    dest,
                    depart_date,
                    return_date,
                    hard_attempts,
                    max_attempts,
                    exc,
                )

            if hard_attempts >= max_attempts:
                break
            # 指數退避 + Full Jitter，避免並發重試同步撞牆
            backoff_cap = min(30.0, 2.5 * (2 ** (hard_attempts - 1)))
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

    def fetch_return_options(
        self,
        offer: FlightOffer,
        *,
        max_options: int = 6,
    ) -> tuple[ReturnFlightOption, ...]:
        """依鎖定的去程航段向 Google Flights 補抓第二步真實回程航班；失敗時軟降級回傳空 tuple。"""
        if not offer.outbound_segments or self._circuit_breaker.is_open:
            return ()

        max_stops = self.config.general.max_stops
        currency = offer.currency or self.config.general.currency
        q = build_return_flights_query(
            origin=offer.origin,
            dest=offer.dest,
            depart_date=offer.depart_date,
            return_date=offer.return_date,
            outbound_segments=offer.outbound_segments,
            adults=self.config.general.adults,
            seat=self.config.general.seat,
            currency=currency,
            language="zh-TW",
            max_stops=max_stops,
        )
        fetch_fn = self._custom_fetch_html or self._default_fetch_html
        for attempt in range(2):
            if self._circuit_breaker.is_open:
                return ()
            self._rate_limiter.wait()
            try:
                html = fetch_fn(q)
                options = parse_google_return_flights_html(
                    html,
                    base_price=offer.price,
                    currency=currency,
                    max_stops=max_stops,
                    max_options=max_options,
                    raise_on_blocked=True,
                )
                if options:
                    self._circuit_breaker.record_success()
                    return options
                if attempt == 0 and not self._circuit_breaker.is_open:
                    self._sleep(random.uniform(1.2, 2.2))
                    continue
                return ()
            except TransientDataError as exc:
                if attempt == 0 and not self._circuit_breaker.is_open:
                    self._sleep(random.uniform(1.2, 2.2))
                    continue
                if self._circuit_breaker.record_soft_throttle() == "cooldown":
                    self._invalidate_all_clients()
                logger.warning(
                    "回程選項補抓暫無資料，將自動回退同日期比價 (%s->%s %s %s)：%s",
                    offer.origin,
                    offer.dest,
                    offer.depart_date,
                    offer.airline_name,
                    exc,
                )
                return ()
            except (RateLimitError, BlockedPageError) as exc:
                self._reset_thread_client()
                self._circuit_breaker.record_block()
                logger.warning(
                    "回程選項補抓遭限流／封鎖 (%s->%s %s %s)：%s",
                    offer.origin,
                    offer.dest,
                    offer.depart_date,
                    offer.airline_name,
                    exc,
                )
                return ()
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "回程選項補抓失敗，將自動回退同日期比價 (%s->%s %s %s)：%s",
                    offer.origin,
                    offer.dest,
                    offer.depart_date,
                    offer.airline_name,
                    exc,
                )
                return ()
        return ()
