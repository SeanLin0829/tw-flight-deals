"""台北出發日韓便宜機票監控工具 - CLI 主程式入口。"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import logging
import sys
import threading
import webbrowser
from datetime import date, datetime, timedelta
from pathlib import Path

from src.analyzer import evaluate_offers
from src.calendar_utils import HolidayCalendar
from src.config_loader import AppConfig, load_config
from src.database import FlightDatabase
from src.fetcher import FlightOffer, GoogleFlightsFetcher
from src.notifier import send_daily_digest_email, send_deal_alert_email, send_test_email
from src.reporter import generate_reports


def _setup_logging(logs_dir: Path, verbose: bool = False) -> None:
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_file = logs_dir / f"scan_{datetime.now().strftime('%Y%m%d')}.log"
    level = logging.DEBUG if verbose else logging.INFO

    handlers: list[logging.Handler] = [
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(log_file, encoding="utf-8"),
    ]
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
    )


def _print_calendar_preview(config: AppConfig, calendar: HolidayCalendar, windows: list[tuple[date, date]]) -> None:
    today = date.today()
    win_start = today + timedelta(days=config.general.min_days_ahead)
    win_end = today + timedelta(days=config.general.max_days_ahead)
    long_weekends = calendar.find_tw_long_weekends(win_start, win_end)

    print(f"\n=== 未來三個月掃描區間：{win_start} ～ {win_end} ===")
    print(f"\n偵測到的台灣國定連假（共 {len(long_weekends)} 個）：")
    if not long_weekends:
        print("  （區間內無 3 天以上台灣連假）")
    for lw in long_weekends:
        print(f"  - {lw.name}：{lw.start_date} ～ {lw.end_date}（連休 {lw.length} 天）")

    print(f"\n將掃描的去回日期組合（共 {len(windows)} 組）：")
    for dep, ret in windows:
        info = calendar.classify_trip(dep, ret, "JP")
        jp_note = f" | 日本假日：{','.join(info.dest_holidays)}" if info.dest_holidays else ""
        print(
            f"  - {dep} ({dep.strftime('%a')}) ～ {ret} ({ret.strftime('%a')}) "
            f"[{info.total_days}天] | {info.trip_category_zh}: {info.holiday_label} "
            f"| 需請假 {info.pto_days} 天{jp_note}"
        )


def run_scan(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    _setup_logging(config.paths.logs_dir, verbose=args.verbose)
    logger = logging.getLogger("main")

    if args.test_email:
        send_test_email(config)
        print("測試信已寄出！請檢查您的收件匣。")
        return 0

    # 若指定 --days 或 --concurrency，臨時覆寫設定
    if args.days is not None or args.concurrency is not None:
        from dataclasses import replace

        if args.days is not None:
            config = replace(config, general=replace(config.general, max_days_ahead=int(args.days)))
        if args.concurrency is not None:
            config = replace(config, scanner=replace(config.scanner, concurrency=max(1, int(args.concurrency))))

    today = date.today()
    calendar = HolidayCalendar(
        config.holidays,
        years=[today.year, today.year + 1, today.year + 2],
    )
    windows = calendar.generate_search_windows(config, today=today)

    if args.max_windows is not None and args.max_windows > 0:
        windows = windows[: args.max_windows]

    if args.show_calendar:
        _print_calendar_preview(config, calendar, windows)
        return 0

    selected_destinations = config.destinations
    if args.cities:
        wanted = {c.upper() for c in args.cities}
        selected_destinations = [
            d
            for d in config.destinations
            if d.code.upper() in wanted or any(a.upper() in wanted for a in d.airports)
        ]
        if not selected_destinations:
            logger.error("找不到指定的城市代碼：%s", ", ".join(args.cities))
            return 1

    total_queries = sum(len(d.route_pairs) for d in selected_destinations) * len(windows)
    logger.info(
        "開始掃描日韓機票：%d 個城市、%d 組去回日期，共計 %d 次查詢...",
        len(selected_destinations),
        len(windows),
        total_queries,
    )

    started_at = datetime.now()
    tasks: list[tuple[str, str, str, str, str, date, date]] = []
    for dest_cfg in selected_destinations:
        for rp in dest_cfg.route_pairs:
            for dep, ret in windows:
                tasks.append(
                    (rp.origin, rp.dest, dest_cfg.code, dest_cfg.name, dest_cfg.country, dep, ret)
                )

    all_offers: list[FlightOffer] = []
    done = 0
    done_lock = threading.Lock()
    workers = max(1, config.scanner.concurrency)
    logger.info("啟用並行查詢數：%d", workers)

    def _run_one(task: tuple[str, str, str, str, str, date, date]) -> list[FlightOffer]:
        origin, dest, city_code, city_name, country, dep, ret = task
        local_fetcher = GoogleFlightsFetcher(config)
        # 避免啟動瞬間同時發出過多請求，微幅錯開
        local_fetcher._request_count = 1
        offers = local_fetcher.fetch_route(
            origin=origin,
            dest=dest,
            dest_city_code=city_code,
            dest_city_name=city_name,
            dest_country=country,
            depart_date=dep,
            return_date=ret,
        )
        nonlocal done
        with done_lock:
            done += 1
            if done % 20 == 0 or done == total_queries or done <= 5:
                logger.info(
                    "進度 [%d/%d] %s -> %s (%s) %s~%s：取得 %d 筆航空報價",
                    done,
                    total_queries,
                    origin,
                    dest,
                    city_name,
                    dep,
                    ret,
                    len(offers),
                )
        return offers

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [executor.submit(_run_one, t) for t in tasks]
        for fut in as_completed(futures):
            try:
                all_offers.extend(fut.result())
            except Exception as exc:  # noqa: BLE001
                logger.error("單筆任務執行發生未預期錯誤：%s", exc)

    db = FlightDatabase(config.paths.database)
    analysis = evaluate_offers(
        all_offers,
        config=config,
        calendar=calendar,
        db=db,
        record_to_db=not args.dry_run,
    )

    win_start = today + timedelta(days=config.general.min_days_ahead)
    win_end = today + timedelta(days=config.general.max_days_ahead)
    long_weekends = calendar.find_tw_long_weekends(win_start, win_end)

    html_path, csv_path = generate_reports(
        analysis,
        reports_dir=config.paths.reports_dir,
        long_weekends=long_weekends,
        config=config,
    )

    emails_sent = 0
    email_mode = "未寄信"
    if not args.no_email and not args.dry_run:
        if analysis.deals_to_notify:
            sent = send_deal_alert_email(
                config,
                analysis.deals_to_notify,
                history_days=analysis.history_days_accumulated,
                total_snapshots=analysis.total_snapshots_in_db,
                html_report_path=html_path,
            )
            if sent:
                emails_sent = 1
                email_mode = f"已寄出 Dusk 必搶快報（上限 Top {config.alerts.email_max_total_deals}）"
                for deal in analysis.deals_to_notify:
                    db.mark_notified(
                        deal_key=deal.deal_key,
                        price=deal.offer.price,
                        origin=deal.offer.origin,
                        dest=deal.offer.dest,
                        depart_date=deal.offer.depart_date.isoformat(),
                        return_date=deal.offer.return_date.isoformat(),
                        airline_name=deal.offer.airline_name,
                    )
        elif config.alerts.send_daily_digest_if_no_deals and analysis.evaluated_offers:
            sent = send_daily_digest_email(config, analysis, html_report_path=html_path)
            if sent:
                emails_sent = 1
                email_mode = "已寄出今日簡短日報（暫無新神票）"

    finished_at = datetime.now()
    if not args.dry_run:
        db.record_scan_run(
            started_at=started_at,
            finished_at=finished_at,
            queries_executed=done,
            offers_found=len(analysis.evaluated_offers),
            deals_triggered=len(analysis.all_deals),
            emails_sent=emails_sent,
        )

    # 終端機重點摘要
    print("\n" + "=" * 68)
    print(f"掃描完成！耗時：{(finished_at - started_at).seconds} 秒")
    print(
        f"取得報價：{len(analysis.evaluated_offers)} 筆 | 達標特價：{len(analysis.all_deals)} 筆 "
        f"| 必搶強訊號：{len(analysis.deals_to_notify)} 筆 | 寄信：{email_mode}"
    )
    print(
        f"私人歷史庫：累計 {analysis.history_days_accumulated} 天／"
        f"{analysis.total_snapshots_in_db:,} 筆歷史快照"
        f"（滿 {config.alerts.history_min_days} 天自動解鎖 90 天新低與 P5 偵測）"
    )
    print(f"互動式 HTML 報表：{html_path}")
    print(f"Excel CSV 報表 ：{csv_path}")

    if analysis.all_deals:
        print("\n【達標特價精選（依價格由低至高，最多顯示前 10 筆）】")
        for item in analysis.all_deals[:10]:
            print(
                f"  ★ TWD {item.offer.price:>6,} (門檻 {item.threshold_price:,}) | "
                f"{item.offer.origin}->{item.offer.dest} ({item.offer.dest_city_name}) | "
                f"{item.offer.airline_name} ({item.carrier_type_zh}) | "
                f"{item.offer.depart_date}~{item.offer.return_date} "
                f"[{item.calendar_info.holiday_label}, 請{item.calendar_info.pto_days}天]"
            )
    elif analysis.evaluated_offers:
        print("\n【目前尚未達標，本次最便宜前 5 筆供參考】")
        for item in analysis.evaluated_offers[:5]:
            print(
                f"  - TWD {item.offer.price:>6,} (門檻 {item.threshold_price:,}) | "
                f"{item.offer.origin}->{item.offer.dest} ({item.offer.dest_city_name}) | "
                f"{item.offer.airline_name} ({item.carrier_type_zh}) | "
                f"{item.offer.depart_date}~{item.offer.return_date} "
                f"[{item.calendar_info.holiday_label}, 請{item.calendar_info.pto_days}天]"
            )
    print("=" * 68 + "\n")

    if args.open_report:
        webbrowser.open(html_path.resolve().as_uri())

    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="台北（松山／桃園）出發日韓便宜機票監控工具",
    )
    parser.add_argument("--config", type=str, default=None, help="指定 config.yaml 路徑")
    parser.add_argument(
        "--cities",
        nargs="+",
        default=None,
        help="只掃描特定城市代碼（例如：--cities TYO KIX SEL）",
    )
    parser.add_argument("--days", type=int, default=None, help="覆寫往後查詢天數（預設使用 config.yaml 的 90 天）")
    parser.add_argument("--concurrency", type=int, default=None, help="覆寫並行查詢數（雲端環境建議設為 2 降低限流風險）")
    parser.add_argument("--max-windows", type=int, default=None, help="限制每條航線最多查詢幾組日期（測試用）")
    parser.add_argument("--no-email", action="store_true", help="只產出報表，不寄送 Email 通知")
    parser.add_argument("--dry-run", action="store_true", help="測試模式：不寫入資料庫也不寄信")
    parser.add_argument("--open-report", action="store_true", help="掃描結束後自動用瀏覽器開啟 HTML 報表")
    parser.add_argument("--show-calendar", action="store_true", help="僅預覽未來三個月偵測到的台灣連假與查詢日期清單")
    parser.add_argument("--test-email", action="store_true", help="寄送測試信以驗證 Gmail SMTP 設定")
    parser.add_argument("--verbose", action="store_true", help="輸出詳細除錯日誌")
    return parser


if __name__ == "__main__":
    raise SystemExit(run_scan(build_parser().parse_args()))
