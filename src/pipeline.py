"""機票監控掃描編排層 (ScanPipeline)：負責任務規劃、並發抓取、健康度守衛、報表產出、精準通知標記與 DB 清理。"""

from __future__ import annotations

import logging
import random
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable

from src.analyzer import AnalysisResult, evaluate_offers
from src.calendar_utils import HolidayCalendar
from src.clock import now_taipei, today_taipei
from src.config_loader import AppConfig, DestinationConfig
from src.database import FlightDatabase, NotifiedRecord
from src.fetcher import FetchResult, FlightOffer, GoogleFlightsFetcher
from src.notifier import (
    send_daily_digest_email,
    send_deal_alert_email,
    send_error_alert_email,
)
from src.reporter import generate_reports

logger = logging.getLogger(__name__)


@dataclass
class ScanRunSummary:
    started_at: datetime
    finished_at: datetime
    queries_planned: int
    queries_executed: int
    queries_failed: int
    blocked_count: int
    circuit_tripped: bool
    status: str  # "ok" | "degraded" | "failed"
    exit_code: int
    analysis: AnalysisResult | None = None
    html_path: Path | None = None
    csv_path: Path | None = None
    emails_sent: int = 0
    email_mode: str = "未寄信"
    error_summary: str = ""
    pruned_snapshots: int = 0
    pruned_alerts: int = 0

    @property
    def duration_seconds(self) -> int:
        return max(0, int((self.finished_at - self.started_at).total_seconds()))


def build_scan_tasks(
    config: AppConfig,
    calendar: HolidayCalendar,
    destinations: list[DestinationConfig],
    *,
    today: date | None = None,
    max_windows: int | None = None,
    shuffle: bool = True,
) -> list[tuple[str, str, str, str, str, date, date]]:
    """依各城市個人化掃描矩陣建立查詢任務清單並隨機打散，降低單一航線高頻觸發限流風險。"""
    ref_today = today or today_taipei()
    tasks: list[tuple[str, str, str, str, str, date, date]] = []
    for dest_cfg in destinations:
        windows = calendar.generate_search_windows_for_destination(config, dest_cfg, today=ref_today)
        if max_windows is not None and max_windows > 0:
            windows = windows[:max_windows]
        for rp in dest_cfg.route_pairs:
            for dep, ret in windows:
                tasks.append(
                    (rp.origin, rp.dest, dest_cfg.code, dest_cfg.name, dest_cfg.country, dep, ret)
                )
    if shuffle and len(tasks) > 1:
        random.shuffle(tasks)
    return tasks


def run_scan_pipeline(
    config: AppConfig,
    *,
    selected_destinations: list[DestinationConfig] | None = None,
    max_windows: int | None = None,
    no_email: bool = False,
    dry_run: bool = False,
    today: date | None = None,
    fetcher: GoogleFlightsFetcher | None = None,
    db: FlightDatabase | None = None,
    shuffle_tasks: bool = True,
) -> ScanRunSummary:
    """執行完整掃描管線並回傳結構化執行摘要（可獨立進行端對端整合測試）。"""
    ref_today = today or today_taipei()
    calendar = HolidayCalendar(
        config.holidays,
        years=[ref_today.year, ref_today.year + 1, ref_today.year + 2],
    )
    destinations = selected_destinations if selected_destinations is not None else config.destinations
    tasks = build_scan_tasks(
        config,
        calendar,
        destinations,
        today=ref_today,
        max_windows=max_windows,
        shuffle=shuffle_tasks,
    )
    total_queries = len(tasks)
    logger.info(
        "開始掃描日韓機票：%d 個城市，共計 %d 次查詢（請假 ≤ %d 天，排除紅眼：%s）...",
        len(destinations),
        total_queries,
        config.general.max_pto_days,
        "是" if config.general.exclude_redeye else "否",
    )

    started_at = now_taipei()
    shared_fetcher = fetcher or GoogleFlightsFetcher(config)
    database = db or FlightDatabase(config.paths.database)

    all_offers: list[FlightOffer] = []
    seen_offer_keys: set[tuple[str, str, date, date, str, str]] = set()
    done = 0
    failed = 0
    blocked = 0
    error_samples: list[str] = []
    lock = threading.Lock()
    workers = max(1, config.scanner.concurrency)
    logger.info("啟用並行查詢數：%d", workers)

    def _run_one(task: tuple[str, str, str, str, str, date, date]) -> tuple[tuple, FetchResult]:
        origin, dest, city_code, city_name, country, dep, ret = task
        res = shared_fetcher.fetch_route_result(
            origin=origin,
            dest=dest,
            dest_city_code=city_code,
            dest_city_name=city_name,
            dest_country=country,
            depart_date=dep,
            return_date=ret,
        )
        return task, res

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [executor.submit(_run_one, t) for t in tasks]
        for fut in as_completed(futures):
            try:
                task, res = fut.result()
                origin, dest, _, city_name, _, dep, ret = task
                with lock:
                    done += 1
                    if res.status in ("blocked", "error", "circuit_open"):
                        failed += 1
                        if res.status in ("blocked", "circuit_open"):
                            blocked += 1
                        if res.error_message and len(error_samples) < 5:
                            error_samples.append(f"{origin}->{dest} {dep}: {res.error_message}")
                    for o in res.offers:
                        dedup_key = (o.origin, o.dest, o.depart_date, o.return_date, o.airline_name, o.depart_time)
                        if dedup_key not in seen_offer_keys:
                            seen_offer_keys.add(dedup_key)
                            all_offers.append(o)
                    if done % 25 == 0 or done == total_queries or done <= 3:
                        logger.info(
                            "進度 [%d/%d] %s -> %s (%s) %s~%s：狀態=%s，取得 %d 筆",
                            done,
                            total_queries,
                            origin,
                            dest,
                            city_name,
                            dep,
                            ret,
                            res.status,
                            len(res.offers),
                        )
            except Exception as exc:  # noqa: BLE001
                with lock:
                    done += 1
                    failed += 1
                    if len(error_samples) < 5:
                        error_samples.append(str(exc))
                logger.error("單筆任務執行發生未預期錯誤：%s", exc)

    failure_rate = (failed / total_queries) if total_queries > 0 else 0.0
    circuit_tripped = shared_fetcher.circuit_breaker.is_open
    if all_offers:
        insights_hits = sum(1 for o in all_offers if o.price_insights is not None)
        logger.info(
            "Google Price Insights 涵蓋：%d/%d 筆報價（%.1f%%）",
            insights_hits,
            len(all_offers),
            (insights_hits / len(all_offers)) * 100.0,
        )

    # 健康度守衛：全部抓取失敗或完全無報價且有錯誤時，保護舊 latest.html 不被覆蓋並發系統告警
    if total_queries > 0 and len(all_offers) == 0 and (failed > 0 or circuit_tripped):
        finished_at = now_taipei()
        err_summary = (
            f"本次 {total_queries} 次查詢全無有效報價（失敗 {failed} 次、封鎖 {blocked} 次、"
            f"熔斷={'是' if circuit_tripped else '否'}）。"
        )
        logger.error("掃描全面失敗，保留原有 reports/latest.html 不覆蓋：%s", err_summary)
        emails_sent = 0
        email_mode = "異常告警未寄出"
        if not no_email and not dry_run:
            try:
                if send_error_alert_email(
                    config,
                    title="機票抓取全面失敗（已保留舊報表）",
                    summary=err_summary,
                    details="\n".join(error_samples),
                ):
                    emails_sent = 1
                    email_mode = "已寄出系統異常告警信"
            except Exception as exc:  # noqa: BLE001
                logger.error("寄出系統異常告警信失敗：%s", exc)

        if not dry_run:
            database.record_scan_run(
                started_at=started_at,
                finished_at=finished_at,
                queries_executed=done,
                offers_found=0,
                deals_triggered=0,
                emails_sent=emails_sent,
                queries_failed=failed,
                blocked_count=blocked,
                status="failed",
                error_summary=err_summary,
            )
        return ScanRunSummary(
            started_at=started_at,
            finished_at=finished_at,
            queries_planned=total_queries,
            queries_executed=done,
            queries_failed=failed,
            blocked_count=blocked,
            circuit_tripped=circuit_tripped,
            status="failed",
            exit_code=2,
            emails_sent=emails_sent,
            email_mode=email_mode,
            error_summary=err_summary,
        )

    analysis = evaluate_offers(
        all_offers,
        config=config,
        calendar=calendar,
        db=database,
        now=now_taipei(),
        record_to_db=not dry_run,
    )

    win_start = ref_today + timedelta(days=config.general.min_days_ahead)
    win_end = ref_today + timedelta(days=config.general.max_days_ahead)
    long_weekends = calendar.find_tw_long_weekends(win_start, win_end)

    html_path, csv_path = generate_reports(
        analysis,
        reports_dir=config.paths.reports_dir,
        long_weekends=long_weekends,
        generated_at=now_taipei(),
        config=config,
    )

    emails_sent = 0
    email_mode = "未寄信"
    email_error = ""
    if not no_email and not dry_run:
        try:
            if analysis.deals_to_notify:
                sent_featured = send_deal_alert_email(
                    config,
                    analysis.deals_to_notify,
                    history_days=analysis.history_days_accumulated,
                    total_snapshots=analysis.total_snapshots_in_db,
                    html_report_path=html_path,
                )
                if sent_featured:
                    emails_sent = 1
                    email_mode = f"已寄出 Dusk 必搶快報（實寄 {len(sent_featured)} 筆）"
                    # 關鍵修復：只將「實際出現在 Email 內的 featured 卡片」標記為已通知！
                    database.mark_notified_bulk(
                        [
                            NotifiedRecord(
                                deal_key=deal.deal_key,
                                price=deal.offer.price,
                                origin=deal.offer.origin,
                                dest=deal.offer.dest,
                                depart_date=deal.offer.depart_date.isoformat(),
                                return_date=deal.offer.return_date.isoformat(),
                                airline_name=deal.offer.airline_name,
                            )
                            for deal in sent_featured
                        ]
                    )
            elif config.alerts.send_daily_digest_if_no_deals and analysis.evaluated_offers:
                sent = send_daily_digest_email(config, analysis, html_report_path=html_path)
                if sent:
                    emails_sent = 1
                    email_mode = "已寄出今日簡短日報（暫無新神票）"

            # 若失敗率偏高（部分降級），額外補寄告警通知
            if failure_rate >= config.alerts.failure_alert_rate_threshold:
                send_error_alert_email(
                    config,
                    title=f"抓取失敗率偏高（{failure_rate * 100:.0f}%）",
                    summary=f"共 {total_queries} 查詢中有 {failed} 次失敗（封鎖 {blocked} 次），仍取得 {len(all_offers)} 筆報價。",
                    details="\n".join(error_samples),
                )
        except Exception as exc:  # noqa: BLE001
            email_error = f"寄信失敗：{exc}"
            email_mode = f"寄信失敗（已保留報表與資料庫）"
            logger.error("Email 寄送階段發生例外（不中斷掃描落盤）：%s", exc)

    pruned_snaps, pruned_alerts = 0, 0
    finished_at = now_taipei()
    run_status = "degraded" if (failure_rate >= config.alerts.failure_alert_rate_threshold or email_error) else "ok"
    err_note = "; ".join(part for part in [email_error, "; ".join(error_samples[:2])] if part)

    if not dry_run:
        database.record_scan_run(
            started_at=started_at,
            finished_at=finished_at,
            queries_executed=done,
            offers_found=len(analysis.evaluated_offers),
            deals_triggered=len(analysis.all_deals),
            emails_sent=emails_sent,
            queries_failed=failed,
            blocked_count=blocked,
            status=run_status,
            error_summary=err_note,
        )
        pruned_snaps, pruned_alerts = database.prune_old_data(
            retention_days=config.paths.db_retention_days,
            today=ref_today,
        )

    return ScanRunSummary(
        started_at=started_at,
        finished_at=finished_at,
        queries_planned=total_queries,
        queries_executed=done,
        queries_failed=failed,
        blocked_count=blocked,
        circuit_tripped=circuit_tripped,
        status=run_status,
        exit_code=0,
        analysis=analysis,
        html_path=html_path,
        csv_path=csv_path,
        emails_sent=emails_sent,
        email_mode=email_mode,
        error_summary=err_note,
        pruned_snapshots=pruned_snaps,
        pruned_alerts=pruned_alerts,
    )
