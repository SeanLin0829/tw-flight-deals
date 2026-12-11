"""機票價格分析器：FSC/LCC 分池行情、航司個別行李試算、傳航倒贏、48 小時跳水偵測與單一真實來源評級。"""

from __future__ import annotations

import bisect
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from src.airline_catalog import classify_airline
from src.calendar_utils import HolidayCalendar, TripCalendarInfo
from src.clock import is_evening_departure, is_redeye_departure, iso_taipei, now_taipei, parse_taipei_datetime
from src.config_loader import AppConfig
from src.database import (
    EMPTY_HISTORICAL_STATS,
    FlightDatabase,
    PriceSnapshotRow,
    evaluate_notification_eligibility,
)
from src.fetcher import FlightOffer, PriceInsights


@dataclass(frozen=True)
class EvaluatedOffer:
    offer: FlightOffer
    calendar_info: TripCalendarInfo
    threshold_price: int
    savings_vs_threshold: int     # threshold - price（正數表示低於門檻）
    is_below_threshold: bool
    avg_price_30d: float | None
    drop_vs_avg_pct: float | None
    is_anomaly_drop: bool
    is_deal: bool                 # 是否符合特價資格（含價格天花板把關）
    should_notify: bool           # 通過請假上限 + 強訊號 + 去重後是否應觸發必搶快報
    notify_reason: str
    deal_key: str
    # --- 統一口徑欄位（HTML 報表與 Email 共用單一真實來源） ---
    effective_price: int = 0
    baggage_fee_added: int = 0
    market_ref_price: int = 0
    bare_ref_price: int = 0
    save_pct: int = 0
    save_pct_bare: int = 0
    rank_bag: int = 50
    rank_bare: int = 50
    fsc_inversion_diff: int = 0        # 傳航比同檔最便宜廉航（含行李實付價）便宜多少元
    fsc_inversion_bare_diff: int = 0   # 傳航比同檔最便宜廉航（裸價）便宜多少元
    fsc_inversion_lcc_airline: str = ""
    tier: str = "none"                 # 含行李口徑評級："S" | "A" | "B" | "none"
    tier_bare: str = "none"            # 裸價口徑評級："S" | "A" | "B" | "none"
    distinct_scan_days: int = 0
    min_price_90d: int | None = None
    p5_price_90d: int | None = None
    prev_deal_price: int | None = None
    single_day_drop_twd: int = 0
    is_historical_low_90d: bool = False
    is_p5_90d: bool = False
    is_single_day_plunge: bool = False
    is_strong_signal: bool = False
    highlight_tags: tuple[str, ...] = ()
    # --- Google Flights Price Insights 單班驗證與防誤導摘要（純記憶體輔助，不取代主門檻） ---
    google_price_level: int = 0
    google_typical_price: int = 0
    google_range_low: int = 0
    google_hist_62d_min: int = 0
    is_google_fsc_breakthrough: bool = False
    is_google_62d_low: bool = False
    google_insight_note: str = ""

    @property
    def carrier_type_zh(self) -> str:
        if self.offer.carrier_type == "lcc":
            return "廉價航空"
        if self.offer.carrier_type == "fsc":
            return "傳統航空"
        return "未分類航空"


@dataclass
class AnalysisResult:
    evaluated_offers: list[EvaluatedOffer]
    all_deals: list[EvaluatedOffer]
    deals_to_notify: list[EvaluatedOffer]
    history_days_accumulated: int = 0
    total_snapshots_in_db: int = 0
    airline_summaries: list = field(default_factory=list)
    by_airline: dict[str, list[EvaluatedOffer]] = field(default_factory=dict)


def estimate_offer_baggage_fee(offer: FlightOffer, default_lcc_fee: int) -> int:
    """依航空公司特性計算額外托運行李費（真航空/Air Premia 免加計，混搭航空折半）。"""
    if offer.carrier_type != "lcc":
        return 0
    if offer.baggage_multiplier is not None:
        return int(round(default_lcc_fee * max(0.0, offer.baggage_multiplier)))
    info = classify_airline(offer.airline_raw or offer.airline_name)
    return info.estimate_baggage_addon(default_lcc_fee)


def _select_ref_pool(
    *,
    city_code: str,
    carrier_type: str,
    trip_category: str,
    type_cat_buckets: dict[tuple[str, str, str], list[int]],
    type_city_buckets: dict[tuple[str, str], list[int]],
    city_cat_buckets: dict[tuple[str, str], list[int]],
) -> list[int]:
    """優先使用同城市 × 同航空類型（FSC/LCC 分池）× 同假別池計算市場中位數，避免混池偏差。"""
    pool = type_cat_buckets.get((city_code, carrier_type, trip_category), [])
    if len(pool) >= 3:
        return pool
    pool = type_city_buckets.get((city_code, carrier_type), [])
    if len(pool) >= 2:
        return pool
    return city_cat_buckets.get((city_code, trip_category), [])


def _compute_percentile_rank(value: int, sorted_pool: list[int]) -> int:
    """使用二分搜尋計算報價在同類型價格池中的百分位（0=最低，100=最高）。"""
    if len(sorted_pool) <= 1:
        return 0
    le_count = bisect.bisect_right(sorted_pool, value)
    return int(round(((le_count - 1) / (len(sorted_pool) - 1)) * 100))


_GOOGLE_62D_HIGH_TAG = "近 62 天高檔"


def _evaluate_google_insight(
    *,
    offer: FlightOffer,
    is_below_threshold: bool,
    has_lcc_on_route: bool,
) -> tuple[int, int, int, int, bool, bool, str]:
    """嚴格依「單班裸價」檢核 Google Price Insights，防張冠李戴與同日貴票搭便車。

    回傳：(level, typical_price, range_low, hist_62d_min, is_fsc_breakthrough, is_62d_low, note)
    """
    ins: PriceInsights | None = offer.price_insights
    if ins is None or offer.carrier_type == "unknown":
        return 0, 0, 0, 0, False, False, ""

    # 1) 傳航打穿 Google 典型低價下緣：純傳航線代表破傳航底價；有廉航線更代表傳航打穿廉航典型下緣（完全單調安全）
    is_fsc_breakthrough = bool(
        offer.carrier_type == "fsc"
        and is_below_threshold
        and ins.range_low > 0
        and offer.price <= ins.range_low
    )

    # 2) 本班次自身裸價是否觸及近 62 天低點（允許 2% 匯率浮動）
    is_62d_low = bool(
        ins.hist_62d_min > 0 and offer.price <= int(round(ins.hist_62d_min * 1.02))
    )

    # 3) 防張冠李戴守衛：僅當「傳航打穿低價」、「該航線無廉航（如 TSA->HND）」或「本班裸價貼近全場最低／低於典型下緣」
    #    才允許掛載 Google 白話摘要，絕不將廉航基準亂貼到同日高價傳航旁
    near_route_low = ins.current_low > 0 and offer.price <= int(round(ins.current_low * 1.05))
    below_range_low = ins.range_low > 0 and offer.price <= ins.range_low
    scope_aligned = is_fsc_breakthrough or (not has_lcc_on_route) or near_route_low or below_range_low

    note = ""
    if scope_aligned:
        ref_suffix = (
            f"（平常不含行李 ${ins.typical_price:,}）"
            if ins.typical_price > 0
            else f"（區間下緣不含行李 ${ins.range_low:,}）"
        )
        if is_fsc_breakthrough:
            if has_lcc_on_route:
                note = f"傳航打穿 Google 典型低價（區間下緣不含行李 ${ins.range_low:,}）"
            elif is_62d_low:
                note = f"Google 偏低・近 62 天最低{ref_suffix}"
            else:
                note = f"Google 認證偏低{ref_suffix}"
        elif is_62d_low:
            prefix = "Google 偏低・近 62 天最低" if (ins.price_level == 1 or below_range_low) else "近 62 天最低"
            note = f"{prefix}{ref_suffix}"
        elif ins.price_level == 1 and below_range_low:
            note = f"Google 評為偏低{ref_suffix}"
        elif (
            ins.hist_62d_max > 0
            and ins.hist_62d_min > 0
            and ins.hist_62d_max > ins.hist_62d_min
            and offer.price >= int(round(ins.hist_62d_max * 0.97))
            and offer.price > int(round(ins.hist_62d_min * 1.10))
        ):
            # 反向防雷：即使略低於 Google 平均，若已逼近 62 天高點則誠實提醒
            note = f"{_GOOGLE_62D_HIGH_TAG}（低點曾見不含行李 ${ins.hist_62d_min:,}）"

    return (
        ins.price_level,
        ins.typical_price,
        ins.range_low,
        ins.hist_62d_min,
        is_fsc_breakthrough,
        is_62d_low,
        note,
    )


def _classify_tier(
    *,
    is_below_threshold: bool,
    is_deal: bool,
    save_pct: int,
    savings_vs_threshold: int,
    threshold_drop_ratio: float,
    inv_bare: int,
    inv_bag: int,
    trip_category: str,
    pto_days: int,
    is_hist_low: bool,
    is_p5: bool,
    is_plunge: bool,
    is_evening: bool = False,
    is_google_fsc_breakthrough: bool = False,
    is_google_62d_high: bool = False,
) -> str:
    """統一 S / A / B / none 評級規則（嚴格受 is_below_threshold 價格天花板約束，且過濾貼邊廉航、18:00 後晚去與近 62 天高檔搶佔 S 級）。"""
    # 避免農曆春節等天價連假拉高中位數，導致僅低於門檻 1~2 百元的普通票誤判為 S 級必搶
    has_meaningful_margin = savings_vs_threshold >= 800 or threshold_drop_ratio >= 0.10
    meets_s_criteria = is_below_threshold and (
        (save_pct >= 35 and has_meaningful_margin)
        or inv_bare > 0
        or is_google_fsc_breakthrough
        or (
            trip_category == "holiday"
            and pto_days <= 2
            and ((save_pct >= 28 and has_meaningful_margin) or inv_bag >= 2000)
        )
        or threshold_drop_ratio >= 0.25
        or is_hist_low
        or is_p5
        or is_plunge
    )
    if meets_s_criteria:
        # 18:00 後起飛的晚去班次或 Google 反向防雷「近 62 天高檔」均不得搶佔 S 級必搶（降為 A 級）
        return "A" if (is_evening or is_google_62d_high) else "S"
    if is_below_threshold and (save_pct >= 15 or inv_bag >= 1000):
        return "A"
    if is_deal:
        return "B"
    return "none"


def _build_highlight_tags(
    *,
    tier: str,
    is_below_threshold: bool,
    inv_bare: int,
    inv_bag: int,
    inv_lcc_airline: str,
    is_hist_low: bool,
    is_p5: bool,
    is_plunge: bool,
    single_drop_twd: int,
    is_google_fsc_breakthrough: bool = False,
    is_google_62d_low: bool = False,
) -> list[str]:
    tags: list[str] = []
    if tier == "S":
        tags.append("S 級必搶")
    if is_below_threshold and inv_bare > 0:
        target = f"{inv_lcc_airline}不含行李" if inv_lcc_airline else "廉航不含行李"
        tags.append(f"比{target}省 ${inv_bare:,}")
    elif is_below_threshold and inv_bag >= 1000:
        target = f"{inv_lcc_airline}含行李" if inv_lcc_airline else "廉航含行李"
        tags.append(f"比{target}省 ${inv_bag:,}")
    if is_google_fsc_breakthrough:
        tags.append("打穿 Google 典型低價")
    if is_below_threshold and is_hist_low:
        tags.append("破 90 天新低")
    elif is_below_threshold and is_p5:
        tags.append("歷史最低前 5%")
    elif is_below_threshold and is_google_62d_low:
        tags.append("Google 近 62 天最低")
    if is_below_threshold and is_plunge:
        tags.append(f"單日跳水 -${single_drop_twd:,}")
    return tags


def evaluate_offers(
    offers: list[FlightOffer],
    *,
    config: AppConfig,
    calendar: HolidayCalendar,
    db: FlightDatabase,
    now: datetime | None = None,
    record_to_db: bool = True,
) -> AnalysisResult:
    """評估所有抓回來的機票報價，統一計算分池實付價、傳航倒贏、歷史神價與三層通知去噪漏斗。"""
    ref_now = parse_taipei_datetime(iso_taipei(now or now_taipei()))
    baggage_fee_default = config.general.lcc_baggage_estimate_twd

    # 第一階段：過濾紅眼、分類假期、建立 FSC/LCC 分池行情與同檔期廉航最低價對照表
    prepared: list[tuple[FlightOffer, TripCalendarInfo, int, str, int, int]] = []
    bag_type_cat_buckets: dict[tuple[str, str, str], list[int]] = defaultdict(list)
    bag_type_city_buckets: dict[tuple[str, str], list[int]] = defaultdict(list)
    bag_city_cat_buckets: dict[tuple[str, str], list[int]] = defaultdict(list)
    bare_type_cat_buckets: dict[tuple[str, str, str], list[int]] = defaultdict(list)
    bare_type_city_buckets: dict[tuple[str, str], list[int]] = defaultdict(list)
    bare_city_cat_buckets: dict[tuple[str, str], list[int]] = defaultdict(list)
    # (dest_city_code, depart_iso, return_iso) -> (min_eff_price, min_bare_price, lcc_airline_name)
    lcc_min_eff_by_trip: dict[tuple[str, str, str], tuple[int, str]] = {}
    lcc_min_bare_by_trip: dict[tuple[str, str, str], tuple[int, str]] = {}
    # (origin, dest, depart_iso, return_iso) 該特定機場航線是否有廉航（供 Google Insights 防張冠李戴判斷）
    routes_with_lcc: set[tuple[str, str, str, str]] = set()

    for offer in offers:
        if config.general.exclude_redeye and is_redeye_departure(
            offer.depart_time,
            config.general.redeye_start_hour,
            config.general.redeye_end_hour,
        ):
            continue

        dest_cfg = config.get_destination_by_code(offer.dest_city_code)
        if dest_cfg is None:
            continue

        cal_info = calendar.classify_trip(
            offer.depart_date,
            offer.return_date,
            offer.dest_country,
        )
        threshold = dest_cfg.get_threshold(offer.carrier_type, cal_info.trip_category)
        deal_key = db.build_deal_key(
            offer.origin,
            offer.dest,
            offer.depart_date.isoformat(),
            offer.return_date.isoformat(),
            offer.airline_name,
        )
        bag_added = estimate_offer_baggage_fee(offer, baggage_fee_default)
        eff_p = offer.price + bag_added

        prepared.append((offer, cal_info, threshold, deal_key, bag_added, eff_p))

        if offer.carrier_type in ("lcc", "fsc"):
            city = offer.dest_city_code.upper()
            bag_type_cat_buckets[(city, offer.carrier_type, cal_info.trip_category)].append(eff_p)
            bag_type_city_buckets[(city, offer.carrier_type)].append(eff_p)
            bag_city_cat_buckets[(city, cal_info.trip_category)].append(eff_p)

            bare_type_cat_buckets[(city, offer.carrier_type, cal_info.trip_category)].append(offer.price)
            bare_type_city_buckets[(city, offer.carrier_type)].append(offer.price)
            bare_city_cat_buckets[(city, cal_info.trip_category)].append(offer.price)

        if offer.carrier_type == "lcc":
            routes_with_lcc.add(
                (
                    offer.origin.upper(),
                    offer.dest.upper(),
                    offer.depart_date.isoformat(),
                    offer.return_date.isoformat(),
                )
            )
            tkey = (
                offer.dest_city_code.upper(),
                offer.depart_date.isoformat(),
                offer.return_date.isoformat(),
            )
            prev_eff = lcc_min_eff_by_trip.get(tkey)
            if prev_eff is None or eff_p < prev_eff[0]:
                lcc_min_eff_by_trip[tkey] = (eff_p, offer.airline_name)
            prev_bare = lcc_min_bare_by_trip.get(tkey)
            if prev_bare is None or offer.price < prev_bare[0]:
                lcc_min_bare_by_trip[tkey] = (offer.price, offer.airline_name)

    # 預先排序各城市×類型價格池以計算百分位 rank，並預先快取各分池中位數避免主迴圈重複排序
    sorted_bag_type_city = {k: sorted(v) for k, v in bag_type_city_buckets.items()}
    sorted_bare_type_city = {k: sorted(v) for k, v in bare_type_city_buckets.items()}
    bag_median_cache: dict[tuple[str, str, str], int | None] = {}
    bare_median_cache: dict[tuple[str, str, str], int | None] = {}

    def _get_ref_median(
        cache: dict[tuple[str, str, str], int | None],
        *,
        city_code: str,
        carrier_type: str,
        trip_category: str,
        type_cat_buckets: dict[tuple[str, str, str], list[int]],
        type_city_buckets: dict[tuple[str, str], list[int]],
        city_cat_buckets: dict[tuple[str, str], list[int]],
        fallback_price: int,
    ) -> int:
        mkey = (city_code, carrier_type, trip_category)
        if mkey not in cache:
            pool = _select_ref_pool(
                city_code=city_code,
                carrier_type=carrier_type,
                trip_category=trip_category,
                type_cat_buckets=type_cat_buckets,
                type_city_buckets=type_city_buckets,
                city_cat_buckets=city_cat_buckets,
            )
            cache[mkey] = int(round(statistics.median(pool))) if pool else None
        cached_val = cache[mkey]
        return cached_val if cached_val is not None else fallback_price

    # 第二階段：單次 SQL 批次預載歷史統計索引、前次快照時間與通知去重表（真正零 N+1 查詢）
    history_index = db.load_route_history_index(
        days=30,
        window_days=config.alerts.history_window_days,
        percentile_q=config.alerts.history_percentile,
        now=ref_now,
    )
    all_deal_keys = [dk for _, _, _, dk, _, _ in prepared]
    prev_snaps_map = db.get_latest_deal_snapshots_map(
        deal_keys=all_deal_keys,
        before=ref_now,
    )
    alert_history_map = db.get_alert_history_map(all_deal_keys)

    evaluated: list[EvaluatedOffer] = []
    pending_snapshots: list[PriceSnapshotRow] = []
    ts_iso = iso_taipei(ref_now)
    scan_date_iso = ts_iso[:10]
    effective_max_pto = min(config.general.max_pto_days, config.alerts.email_max_pto_days)

    for offer, cal_info, threshold, deal_key, bag_added, eff_price in prepared:
        city = offer.dest_city_code.upper()
        is_unknown = offer.carrier_type == "unknown"

        savings = threshold - offer.price
        is_below_threshold = (not is_unknown) and (offer.price <= threshold)
        threshold_drop_ratio = savings / max(1, threshold)

        # FSC / LCC 分池行情價（O(1) 查表，消除東京 FSC 主導造成廉航虛胖成 S 級的偏差）
        market_ref = _get_ref_median(
            bag_median_cache,
            city_code=city,
            carrier_type=offer.carrier_type,
            trip_category=cal_info.trip_category,
            type_cat_buckets=bag_type_cat_buckets,
            type_city_buckets=bag_type_city_buckets,
            city_cat_buckets=bag_city_cat_buckets,
            fallback_price=eff_price,
        )
        bare_ref = _get_ref_median(
            bare_median_cache,
            city_code=city,
            carrier_type=offer.carrier_type,
            trip_category=cal_info.trip_category,
            type_cat_buckets=bare_type_cat_buckets,
            type_city_buckets=bare_type_city_buckets,
            city_cat_buckets=bare_city_cat_buckets,
            fallback_price=offer.price,
        )
        save_pct = int(round(((market_ref - eff_price) / market_ref) * 100)) if market_ref > 0 else 0
        save_pct_bare = int(round(((bare_ref - offer.price) / bare_ref) * 100)) if bare_ref > 0 else 0

        rank_bag = _compute_percentile_rank(eff_price, sorted_bag_type_city.get((city, offer.carrier_type), []))
        rank_bare = _compute_percentile_rank(offer.price, sorted_bare_type_city.get((city, offer.carrier_type), []))

        # 傳航倒贏廉航偵測（採實際廉航含行李實付價對比，unknown 禁止參與）
        inv_bare = 0
        inv_bag = 0
        inv_lcc_airline = ""
        if offer.carrier_type == "fsc":
            tkey = (city, offer.depart_date.isoformat(), offer.return_date.isoformat())
            lcc_eff_hit = lcc_min_eff_by_trip.get(tkey)
            lcc_bare_hit = lcc_min_bare_by_trip.get(tkey)
            if lcc_eff_hit is not None:
                lcc_eff, inv_lcc_airline = lcc_eff_hit
                inv_bag = max(0, lcc_eff - offer.price)
            if lcc_bare_hit is not None:
                lcc_bare, lcc_bare_name = lcc_bare_hit
                inv_bare = max(0, lcc_bare - offer.price)
                if inv_bare > 0:
                    inv_lcc_airline = lcc_bare_name

        # 私人歷史票價查詢（記憶體 bisect 同檔期 ±30 天比對，unknown 跳過查詢）
        if is_unknown:
            stats = EMPTY_HISTORICAL_STATS
        else:
            stats = history_index.get_stats(
                dest_city_code=city,
                carrier_type=offer.carrier_type,
                trip_category=cal_info.trip_category,
                target_depart_date=offer.depart_date,
                depart_window_days=30,
                min_seasonal_scan_days=config.alerts.history_min_days,
            )
        history_ready = (not is_unknown) and (stats.distinct_scan_days >= config.alerts.history_min_days)

        drop_pct: float | None = None
        is_anomaly = False
        if stats.avg_price_30d and history_ready:
            drop_pct = (stats.avg_price_30d - offer.price) / stats.avg_price_30d
            if drop_pct >= config.alerts.anomaly_drop_ratio:
                is_anomaly = True

        is_hist_low = bool(
            history_ready and stats.min_price_90d is not None and offer.price <= stats.min_price_90d
        )
        is_p5 = bool(
            history_ready and stats.p5_price_90d is not None and offer.price <= stats.p5_price_90d
        )

        # 同班次單日跳水偵測（僅在與前次掃描間隔 ≤ 48 小時內才認定為單日跳水）
        prev_snap = prev_snaps_map.get(deal_key)
        prev_price = prev_snap[0] if prev_snap is not None else None
        prev_scanned_at = prev_snap[1] if prev_snap is not None else None
        single_drop_twd = max(0, prev_price - offer.price) if prev_price is not None else 0
        single_drop_ratio = (single_drop_twd / prev_price) if (prev_price and prev_price > 0) else 0.0
        within_48h = bool(prev_scanned_at is not None and (ref_now - prev_scanned_at) <= timedelta(hours=48))
        is_plunge = bool(
            (not is_unknown)
            and prev_price is not None
            and within_48h
            and single_drop_twd >= config.alerts.single_day_drop_min_twd
            and single_drop_ratio >= config.alerts.single_day_drop_ratio
        )

        route_lcc_key = (
            offer.origin.upper(),
            offer.dest.upper(),
            offer.depart_date.isoformat(),
            offer.return_date.isoformat(),
        )
        (
            g_level,
            g_typical,
            g_range_low,
            g_62d_min,
            is_g_fsc_breakthrough,
            is_g_62d_low,
            g_note,
        ) = _evaluate_google_insight(
            offer=offer,
            is_below_threshold=is_below_threshold,
            has_lcc_on_route=(route_lcc_key in routes_with_lcc),
        )

        # 特價資格與雙口徑評級（含行李 tier 與裸價 tier_bare，均受價格天花板把關）
        anomaly_promoted = bool((not is_unknown) and config.alerts.notify_on_anomaly and is_anomaly)
        is_deal = is_below_threshold or anomaly_promoted

        is_evening = is_evening_departure(offer.depart_time)
        is_g_62d_high = _GOOGLE_62D_HIGH_TAG in g_note
        tier = _classify_tier(
            is_below_threshold=is_below_threshold,
            is_deal=is_deal,
            save_pct=save_pct,
            savings_vs_threshold=savings,
            threshold_drop_ratio=threshold_drop_ratio,
            inv_bare=inv_bare,
            inv_bag=inv_bag,
            trip_category=cal_info.trip_category,
            pto_days=cal_info.pto_days,
            is_hist_low=is_hist_low,
            is_p5=is_p5,
            is_plunge=is_plunge,
            is_evening=is_evening,
            is_google_fsc_breakthrough=is_g_fsc_breakthrough,
            is_google_62d_high=is_g_62d_high,
        )
        tier_bare = _classify_tier(
            is_below_threshold=is_below_threshold,
            is_deal=is_deal,
            save_pct=save_pct_bare,
            savings_vs_threshold=savings,
            threshold_drop_ratio=threshold_drop_ratio,
            inv_bare=inv_bare,
            inv_bag=0,
            trip_category=cal_info.trip_category,
            pto_days=cal_info.pto_days,
            is_hist_low=is_hist_low,
            is_p5=is_p5,
            is_plunge=is_plunge,
            is_evening=is_evening,
            is_google_fsc_breakthrough=is_g_fsc_breakthrough,
            is_google_62d_high=is_g_62d_high,
        )

        tags = _build_highlight_tags(
            tier=tier,
            is_below_threshold=is_below_threshold,
            inv_bare=inv_bare,
            inv_bag=inv_bag,
            inv_lcc_airline=inv_lcc_airline,
            is_hist_low=is_hist_low,
            is_p5=is_p5,
            is_plunge=is_plunge,
            single_drop_twd=single_drop_twd,
            is_google_fsc_breakthrough=is_g_fsc_breakthrough,
            is_google_62d_low=is_g_62d_low,
        )

        # 三層去噪漏斗：請假 ≤ 上限 + 強訊號（收緊傳航倒贏至 ≥ 1,000 或裸價倒贏；支援傳航打穿 Google 典型低價；近 62 天高檔不推必搶）
        is_strong_signal = bool(
            (not is_unknown)
            and (not is_g_62d_high)
            and (
                (
                    is_below_threshold
                    and (
                        tier == "S"
                        or inv_bare > 0
                        or inv_bag >= 1000
                        or is_g_fsc_breakthrough
                        or is_hist_low
                        or is_p5
                        or is_plunge
                    )
                )
                or anomaly_promoted
            )
        )
        passes_pto = cal_info.pto_days <= effective_max_pto

        if is_unknown:
            should_notify = False
            notify_reason = "未分類航空（不參與特價推播）"
        elif passes_pto and is_strong_signal:
            should_notify, notify_reason = evaluate_notification_eligibility(
                last_record=alert_history_map.get(deal_key),
                current_price=offer.price,
                cooldown_hours=config.alerts.dedup_cooldown_hours,
                price_drop_renotify_twd=config.alerts.price_drop_renotify_twd,
                renotify_on_cooldown_expiry=config.alerts.renotify_on_cooldown_expiry,
                now=ref_now,
            )
            if "再降價" in notify_reason:
                tags.insert(0, notify_reason)
        elif not passes_pto:
            should_notify = False
            notify_reason = f"請假 {cal_info.pto_days} 天超過寄信上限 ({effective_max_pto} 天)"
        elif not is_deal:
            should_notify = False
            notify_reason = "未達特價門檻"
        else:
            should_notify = False
            notify_reason = "一般特價（未達必搶強訊號）"

        if record_to_db:
            pending_snapshots.append(
                PriceSnapshotRow(
                    scanned_at=ts_iso,
                    scan_date=scan_date_iso,
                    deal_key=deal_key,
                    origin=offer.origin.upper(),
                    dest=offer.dest.upper(),
                    dest_city_code=city,
                    depart_date=offer.depart_date.isoformat(),
                    return_date=offer.return_date.isoformat(),
                    airline_name=offer.airline_name,
                    carrier_type=offer.carrier_type,
                    trip_category=cal_info.trip_category,
                    price=int(offer.price),
                    currency=offer.currency.upper(),
                    depart_time=offer.depart_time,
                    arrival_time=offer.arrival_time,
                    duration_minutes=offer.duration_minutes,
                )
            )

        evaluated.append(
            EvaluatedOffer(
                offer=offer,
                calendar_info=cal_info,
                threshold_price=threshold,
                savings_vs_threshold=savings,
                is_below_threshold=is_below_threshold,
                avg_price_30d=stats.avg_price_30d,
                drop_vs_avg_pct=drop_pct,
                is_anomaly_drop=is_anomaly,
                is_deal=is_deal,
                should_notify=should_notify,
                notify_reason=notify_reason,
                deal_key=deal_key,
                effective_price=eff_price,
                baggage_fee_added=bag_added,
                market_ref_price=market_ref,
                bare_ref_price=bare_ref,
                save_pct=save_pct,
                save_pct_bare=save_pct_bare,
                rank_bag=rank_bag,
                rank_bare=rank_bare,
                fsc_inversion_diff=inv_bag,
                fsc_inversion_bare_diff=inv_bare,
                fsc_inversion_lcc_airline=inv_lcc_airline,
                tier=tier,
                tier_bare=tier_bare,
                distinct_scan_days=stats.distinct_scan_days,
                min_price_90d=stats.min_price_90d,
                p5_price_90d=stats.p5_price_90d,
                prev_deal_price=prev_price,
                single_day_drop_twd=single_drop_twd,
                is_historical_low_90d=is_hist_low,
                is_p5_90d=is_p5,
                is_single_day_plunge=is_plunge,
                is_strong_signal=is_strong_signal,
                highlight_tags=tuple(tags),
                google_price_level=g_level,
                google_typical_price=g_typical,
                google_range_low=g_range_low,
                google_hist_62d_min=g_62d_min,
                is_google_fsc_breakthrough=is_g_fsc_breakthrough,
                is_google_62d_low=is_g_62d_low,
                google_insight_note=g_note,
            )
        )

    # 第三階段：整批評估完成後才一次寫入本次票價快照
    if pending_snapshots:
        db.record_snapshots_bulk(pending_snapshots)

    overview = db.get_history_overview()

    evaluated.sort(key=lambda e: (e.effective_price, e.offer.price, e.calendar_info.pto_days))
    all_deals = [e for e in evaluated if e.is_deal]
    deals_to_notify = [e for e in evaluated if e.should_notify]

    return AnalysisResult(
        evaluated_offers=evaluated,
        all_deals=all_deals,
        deals_to_notify=deals_to_notify,
        history_days_accumulated=overview.distinct_scan_days,
        total_snapshots_in_db=overview.total_snapshots,
    )
