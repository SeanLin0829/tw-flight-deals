"""機票價格分析器：統一含行李實付價、傳航倒贏、S/A/B 評級、私人歷史新低／單日跳水與三層通知去噪漏斗。"""

from __future__ import annotations

import statistics
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

from src.calendar_utils import HolidayCalendar, TripCalendarInfo
from src.config_loader import AppConfig
from src.database import FlightDatabase, HistoricalStats
from src.fetcher import FlightOffer


@dataclass(frozen=True)
class EvaluatedOffer:
    offer: FlightOffer
    calendar_info: TripCalendarInfo
    threshold_price: int
    savings_vs_threshold: int     # threshold - price（正數表示低於門檻）
    is_below_threshold: bool
    avg_price_30d: float | None
    drop_vs_avg_pct: float | None  # 正數表示低於均價的百分比，例如 0.25 代表便宜 25%
    is_anomaly_drop: bool
    is_deal: bool                 # 是否符合特價資格（HTML 報表特價池）
    should_notify: bool           # 通過請假 ≤3 天 + 強訊號 + 去重後是否應觸發必搶快報
    notify_reason: str
    deal_key: str
    # --- v2 統一口徑欄位（HTML 報表與 Email 共用） ---
    effective_price: int = 0
    baggage_fee_added: int = 0
    market_ref_price: int = 0
    save_pct: int = 0
    fsc_inversion_diff: int = 0        # 傳航比同檔最便宜廉航（含行李）便宜多少元
    fsc_inversion_bare_diff: int = 0   # 傳航比同檔最便宜廉航（裸價）便宜多少元
    fsc_inversion_lcc_airline: str = ""
    tier: str = "none"                 # "S" | "A" | "B" | "none"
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

    @property
    def carrier_type_zh(self) -> str:
        return "廉價航空" if self.offer.carrier_type == "lcc" else "傳統航空"


@dataclass(frozen=True)
class AirlineSummaryRow:
    airline_name: str
    airline_code: str
    carrier_type: str
    carrier_type_zh: str
    dest_city_code: str
    dest_city_name: str
    min_price: int
    min_weekday_price: int | None
    min_weekend_price: int | None
    min_holiday_price: int | None
    best_offer: EvaluatedOffer
    sample_count: int


@dataclass
class AnalysisResult:
    evaluated_offers: list[EvaluatedOffer]
    all_deals: list[EvaluatedOffer]
    deals_to_notify: list[EvaluatedOffer]
    airline_summaries: list[AirlineSummaryRow]
    by_airline: dict[str, list[EvaluatedOffer]]
    history_days_accumulated: int = 0
    total_snapshots_in_db: int = 0


def evaluate_offers(
    offers: list[FlightOffer],
    *,
    config: AppConfig,
    calendar: HolidayCalendar,
    db: FlightDatabase,
    now: datetime | None = None,
    record_to_db: bool = True,
) -> AnalysisResult:
    """評估所有抓回來的機票報價，統一計算實付價、傳航倒贏、歷史神價與三層通知去噪漏斗。"""
    ref_now = now or datetime.now()
    baggage_fee = config.general.lcc_baggage_estimate_twd

    # 第一階段：預先分類假期、建立同檔期廉航最低價對照表與含行李中位數行情池
    prepared: list[tuple[FlightOffer, TripCalendarInfo, int, str]] = []
    bag_cat_buckets: dict[tuple[str, str], list[int]] = defaultdict(list)
    bag_city_buckets: dict[str, list[int]] = defaultdict(list)
    lcc_min_by_trip: dict[tuple[str, str, str], tuple[int, str]] = {}

    for offer in offers:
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
        prepared.append((offer, cal_info, threshold, deal_key))

        eff_p = offer.price + (baggage_fee if offer.carrier_type == "lcc" else 0)
        bag_cat_buckets[(offer.dest_city_name, cal_info.trip_category)].append(eff_p)
        bag_city_buckets[offer.dest_city_name].append(eff_p)

        if offer.carrier_type == "lcc":
            tkey = (
                offer.dest_city_code,
                offer.depart_date.isoformat(),
                offer.return_date.isoformat(),
            )
            prev = lcc_min_by_trip.get(tkey)
            if prev is None or offer.price < prev[0]:
                lcc_min_by_trip[tkey] = (offer.price, offer.airline_name)

    # 第二階段：批次預取既有歷史統計與每組 deal_key 前次票價（完全不受本次掃描污染）
    route_stats_cache: dict[tuple[str, str, str], HistoricalStats] = {}
    prev_prices_map = db.get_latest_deal_prices_map(
        deal_keys=(dk for _, _, _, dk in prepared),
        before=ref_now,
    )

    evaluated: list[EvaluatedOffer] = []
    pending_snapshots: list[tuple[str, str, str, str, str, str, str, str, str, str, str, int, str]] = []
    ts_iso = ref_now.isoformat(timespec="seconds")
    scan_date_iso = ref_now.date().isoformat()

    for offer, cal_info, threshold, deal_key in prepared:
        savings = threshold - offer.price
        is_below_threshold = offer.price <= threshold
        threshold_drop_ratio = savings / max(1, threshold)

        bag_added = baggage_fee if offer.carrier_type == "lcc" else 0
        eff_price = offer.price + bag_added

        # 含行李口徑之市場中位數行情價（與 Dusk HTML 報表完全一致）
        bag_pool = bag_cat_buckets[(offer.dest_city_name, cal_info.trip_category)]
        if len(bag_pool) < 3:
            bag_pool = bag_city_buckets[offer.dest_city_name]
        market_ref = int(round(statistics.median(bag_pool))) if bag_pool else eff_price
        save_pct = (
            int(round(((market_ref - eff_price) / market_ref) * 100))
            if market_ref > 0
            else 0
        )

        # 傳航倒贏廉航偵測
        inv_bare = 0
        inv_bag = 0
        inv_lcc_airline = ""
        if offer.carrier_type == "fsc":
            tkey = (
                offer.dest_city_code,
                offer.depart_date.isoformat(),
                offer.return_date.isoformat(),
            )
            lcc_hit = lcc_min_by_trip.get(tkey)
            if lcc_hit is not None:
                lcc_bare, inv_lcc_airline = lcc_hit
                inv_bare = max(0, lcc_bare - offer.price)
                inv_bag = max(0, (lcc_bare + baggage_fee) - offer.price)

        # 私人歷史票價查詢（快取同航線群組，避免重複 DB I/O）
        rkey = (offer.dest_city_code, offer.carrier_type, cal_info.trip_category)
        if rkey not in route_stats_cache:
            route_stats_cache[rkey] = db.get_route_stats(
                dest_city_code=offer.dest_city_code,
                carrier_type=offer.carrier_type,
                trip_category=cal_info.trip_category,
                days=30,
                window_days=config.alerts.history_window_days,
                percentile_q=config.alerts.history_percentile,
                now=ref_now,
            )
        stats = route_stats_cache[rkey]
        history_ready = stats.distinct_scan_days >= config.alerts.history_min_days

        drop_pct: float | None = None
        is_anomaly = False
        if stats.avg_price_30d and history_ready:
            drop_pct = (stats.avg_price_30d - offer.price) / stats.avg_price_30d
            if drop_pct >= config.alerts.anomaly_drop_ratio:
                is_anomaly = True

        # 90 天歷史新低 & P5 百分位（冷啟動達標後才啟用）
        is_hist_low = bool(
            history_ready
            and stats.min_price_90d is not None
            and offer.price <= stats.min_price_90d
        )
        is_p5 = bool(
            history_ready
            and stats.p5_price_90d is not None
            and offer.price <= stats.p5_price_90d
        )

        # 同班次單日跳水偵測（即使尚未滿 7 天，只要前次有抓到同一班次就立刻能抓跳水！）
        prev_price = prev_prices_map.get(deal_key)
        single_drop_twd = max(0, prev_price - offer.price) if prev_price is not None else 0
        single_drop_ratio = (single_drop_twd / prev_price) if (prev_price and prev_price > 0) else 0.0
        is_plunge = bool(
            prev_price is not None
            and single_drop_twd >= config.alerts.single_day_drop_min_twd
            and single_drop_ratio >= config.alerts.single_day_drop_ratio
        )

        # 靜態門檻作為「價格天花板」：無論單日跳水、歷史新低或傳航倒贏，都必須先低於價格天花板，
        # 避免原本天價（例如 $19,697 跌到 $16,151）誤觸必搶通知
        is_deal = is_below_threshold or (config.alerts.notify_on_anomaly and is_anomaly)

        # 統一 S / A / B 評級（與 Dusk HTML 報表對齊，且歷史新低／跳水／倒贏須同時在價格天花板內）
        if is_below_threshold and (
            save_pct >= 35
            or inv_bare > 0
            or (cal_info.trip_category == "holiday" and cal_info.pto_days <= 2 and (save_pct >= 28 or inv_bag >= 2000))
            or threshold_drop_ratio >= 0.25
            or is_hist_low
            or is_p5
            or is_plunge
        ):
            tier = "S"
        elif is_below_threshold and (save_pct >= 20 or inv_bag >= 1000 or save_pct >= 15):
            tier = "A"
        elif is_deal:
            tier = "B"
        else:
            tier = "none"

        # 建立亮點徽章清單（供 Email 與報表一致呈現）
        tags: list[str] = []
        if tier == "S":
            tags.append("S 級必搶")
        if is_below_threshold and inv_bare > 0:
            tags.append(f"傳航比廉航裸價省 ${inv_bare:,}")
        elif is_below_threshold and inv_bag > 0:
            tags.append(f"傳航比廉航省 ${inv_bag:,}")
        if is_below_threshold and is_hist_low:
            tags.append("破 90 天新低")
        elif is_below_threshold and is_p5:
            tags.append("歷史最低前 5%")
        if is_below_threshold and is_plunge:
            tags.append(f"單日跳水 -${single_drop_twd:,}")

        # 三層去噪漏斗：L1 請假 ≤ email_max_pto_days + L2 價格天花板 AND 強訊號
        is_strong_signal = bool(
            is_below_threshold
            and (
                tier == "S"
                or inv_bag > 0
                or is_hist_low
                or is_p5
                or is_plunge
            )
        )
        passes_pto = cal_info.pto_days <= config.alerts.email_max_pto_days

        if passes_pto and is_strong_signal:
            should_notify, notify_reason = db.should_notify(
                deal_key=deal_key,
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
            notify_reason = f"請假 {cal_info.pto_days} 天超過寄信上限 ({config.alerts.email_max_pto_days} 天)"
        elif not is_deal:
            should_notify = False
            notify_reason = "未達特價門檻"
        else:
            should_notify = False
            notify_reason = "一般特價（未達必搶強訊號）"

        if record_to_db:
            pending_snapshots.append(
                (
                    ts_iso,
                    scan_date_iso,
                    deal_key,
                    offer.origin.upper(),
                    offer.dest.upper(),
                    offer.dest_city_code.upper(),
                    offer.depart_date.isoformat(),
                    offer.return_date.isoformat(),
                    offer.airline_name,
                    offer.carrier_type,
                    cal_info.trip_category,
                    int(offer.price),
                    offer.currency.upper(),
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
                save_pct=save_pct,
                fsc_inversion_diff=inv_bag,
                fsc_inversion_bare_diff=inv_bare,
                fsc_inversion_lcc_airline=inv_lcc_airline,
                tier=tier,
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
            )
        )

    # 第三階段：整批評估完成後才一次寫入本次票價快照
    if pending_snapshots:
        db.record_snapshots_bulk(pending_snapshots)

    overview = db.get_history_overview()

    # 依實付價由低到高排序
    evaluated.sort(key=lambda e: (e.effective_price, e.offer.price, e.calendar_info.pto_days))
    all_deals = [e for e in evaluated if e.is_deal]
    deals_to_notify = [e for e in evaluated if e.should_notify]

    # 依「航空公司 × 目的地城市」建立最低價彙總表
    grouped_summary: dict[tuple[str, str], list[EvaluatedOffer]] = defaultdict(list)
    by_airline: dict[str, list[EvaluatedOffer]] = defaultdict(list)
    for item in evaluated:
        grouped_summary[(item.offer.airline_name, item.offer.dest_city_code)].append(item)
        by_airline[item.offer.airline_name].append(item)

    summaries: list[AirlineSummaryRow] = []
    for (_, _), items in grouped_summary.items():
        items_sorted = sorted(items, key=lambda x: x.offer.price)
        best = items_sorted[0]
        wd = [x.offer.price for x in items if x.calendar_info.trip_category == "weekday"]
        we = [x.offer.price for x in items if x.calendar_info.trip_category == "weekend"]
        hd = [x.offer.price for x in items if x.calendar_info.trip_category == "holiday"]
        summaries.append(
            AirlineSummaryRow(
                airline_name=best.offer.airline_name,
                airline_code=best.offer.airline_code,
                carrier_type=best.offer.carrier_type,
                carrier_type_zh=best.carrier_type_zh,
                dest_city_code=best.offer.dest_city_code,
                dest_city_name=best.offer.dest_city_name,
                min_price=best.offer.price,
                min_weekday_price=min(wd) if wd else None,
                min_weekend_price=min(we) if we else None,
                min_holiday_price=min(hd) if hd else None,
                best_offer=best,
                sample_count=len(items),
            )
        )

    summaries.sort(key=lambda s: (s.dest_city_name, s.carrier_type, s.min_price))

    return AnalysisResult(
        evaluated_offers=evaluated,
        all_deals=all_deals,
        deals_to_notify=deals_to_notify,
        airline_summaries=summaries,
        by_airline=dict(sorted(by_airline.items(), key=lambda kv: min(x.offer.price for x in kv[1]))),
        history_days_accumulated=overview.distinct_scan_days,
        total_snapshots_in_db=overview.total_snapshots,
    )
