"""台北出發日韓泰越便宜機票監控工具 - 精簡 CLI 主程式入口。"""

from __future__ import annotations

import argparse
from dataclasses import replace
import logging
from logging.handlers import TimedRotatingFileHandler
import sys
import webbrowser
from datetime import timedelta
from pathlib import Path

from src.calendar_utils import HolidayCalendar
from src.clock import today_taipei
from src.config_loader import AppConfig, load_config
from src.notifier import send_test_email
from src.pipeline import (
    load_tasks_file,
    prepare_backfill_plan,
    run_fetch_only,
    run_merge_pipeline,
    run_scan_pipeline,
)


def _setup_logging(logs_dir: Path, verbose: bool = False) -> None:
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_file = logs_dir / "scan.log"
    level = logging.DEBUG if verbose else logging.INFO

    file_handler = TimedRotatingFileHandler(
        log_file,
        when="midnight",
        interval=1,
        backupCount=14,
        encoding="utf-8",
    )
    handlers: list[logging.Handler] = [
        logging.StreamHandler(sys.stdout),
        file_handler,
    ]
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
        force=True,
    )


def _print_calendar_preview(config: AppConfig, calendar: HolidayCalendar, max_windows: int | None = None) -> None:
    today = today_taipei()
    win_start = today + timedelta(days=config.general.min_days_ahead)
    win_end = today + timedelta(days=config.general.max_days_ahead)
    long_weekends = calendar.find_tw_long_weekends(win_start, win_end)

    print(
        f"\n=== 未來 {config.general.max_days_ahead} 天掃描區間：{win_start} ～ {win_end} "
        f"（請假 ≤ {config.general.max_pto_days} 天｜排除紅眼：{'是' if config.general.exclude_redeye else '否'}）==="
    )
    print(f"\n偵測到的台灣國定連假（共 {len(long_weekends)} 個）：")
    if not long_weekends:
        print("  （區間內無 3 天以上台灣連假）")
    for lw in long_weekends:
        print(f"  - {lw.name}：{lw.start_date} ～ {lw.end_date}（連休 {lw.length} 天）")

    total_queries = 0
    for dest_cfg in config.destinations:
        default_windows = calendar.generate_search_windows_for_destination(config, dest_cfg, today=today)
        if max_windows is not None and max_windows > 0:
            default_windows = default_windows[:max_windows]
        q_cnt = 0
        route_parts: list[str] = []
        for rp in dest_cfg.route_pairs:
            if rp.scan_combos:
                rp_windows = calendar.generate_search_windows_for_destination(
                    config,
                    dest_cfg,
                    today=today,
                    scan_combos_override=rp.scan_combos,
                )
                if max_windows is not None and max_windows > 0:
                    rp_windows = rp_windows[:max_windows]
                route_parts.append(f"{rp.origin}->{rp.dest}({len(rp_windows)})")
            else:
                rp_windows = default_windows
                route_parts.append(f"{rp.origin}->{rp.dest}")
            q_cnt += len(rp_windows)
        total_queries += q_cnt
        routes_str = ", ".join(route_parts)
        print(f"\n【{dest_cfg.name} ({dest_cfg.code})】航線：{routes_str}｜預設 {len(default_windows)} 組日期（合計 {q_cnt} 次查詢）")
        for dep, ret in default_windows[:8]:
            info = calendar.classify_trip(dep, ret, dest_cfg.country)
            dest_note = f" | 當地假日：{','.join(info.dest_holidays)}" if info.dest_holidays else ""
            print(
                f"  - {dep} ({dep.strftime('%a')}) ～ {ret} ({ret.strftime('%a')}) "
                f"[{info.total_days}天] | {info.trip_category_zh}: {info.holiday_label} "
                f"| 需請假 {info.pto_days} 天{dest_note}"
            )
        if len(default_windows) > 8:
            print(f"  ... 其餘 {len(default_windows) - 8} 組日期略")
    print(f"\n>>> 全航線總計查詢數：{total_queries} 次\n")


def run_scan(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    _setup_logging(config.paths.logs_dir, verbose=args.verbose)
    logger = logging.getLogger("main")

    if args.test_email:
        send_test_email(config)
        print("測試信已寄出！請檢查您的收件匣。")
        return 0

    if args.days is not None or args.concurrency is not None or args.delay_min is not None or args.delay_max is not None:
        if args.days is not None:
            override_days = int(args.days)
            if override_days < config.general.min_days_ahead:
                logger.error(
                    "--days (%d) 不可小於 min_days_ahead (%d)",
                    override_days,
                    config.general.min_days_ahead,
                )
                return 1
            config = replace(config, general=replace(config.general, max_days_ahead=override_days))
        if args.concurrency is not None:
            config = replace(config, scanner=replace(config.scanner, concurrency=max(1, int(args.concurrency))))
        if args.delay_min is not None or args.delay_max is not None:
            dmin = float(args.delay_min) if args.delay_min is not None else config.scanner.delay_min_seconds
            dmax = float(args.delay_max) if args.delay_max is not None else config.scanner.delay_max_seconds
            if dmin < 0 or dmax < dmin:
                logger.error(
                    "無效的延遲區間：delay_min=%.3f, delay_max=%.3f",
                    dmin,
                    dmax,
                )
                return 1
            config = replace(
                config,
                scanner=replace(config.scanner, delay_min_seconds=dmin, delay_max_seconds=dmax),
            )

    today = today_taipei()
    calendar = HolidayCalendar(
        config.holidays,
        years=[today.year, today.year + 1, today.year + 2],
    )

    if args.show_calendar:
        _print_calendar_preview(config, calendar, max_windows=args.max_windows)
        return 0

    if args.prepare_backfill:
        shard_paths = [Path(p) for p in args.prepare_backfill]
        plan = prepare_backfill_plan(
            shard_paths,
            backfill_dir=Path(args.backfill_dir),
            min_fail_ratio=args.min_fail_ratio,
            max_backfill_shards=args.max_backfill_shards,
        )
        print(
            f"補抓規劃完成：總任務 {plan['total_planned']} | 失敗 {plan['failed_count']} "
            f"({plan['fail_rate'] * 100:.1f}%) | 啟動補抓={plan['should_backfill']} "
            f"| 補抓分片數={plan['shard_count']}"
        )
        return 0

    if args.from_shards:
        shard_paths = [Path(p) for p in args.from_shards]
        summary = run_merge_pipeline(
            config,
            shard_paths=shard_paths,
            no_email=args.no_email,
            dry_run=args.dry_run,
            today=today,
        )
    else:
        explicit_tasks = load_tasks_file(Path(args.tasks_file)) if args.tasks_file else None
        selected_destinations = config.destinations
        if explicit_tasks is None and args.cities:
            wanted = {c.upper() for c in args.cities}
            selected_destinations = [
                d
                for d in config.destinations
                if d.code.upper() in wanted or any(a.upper() in wanted for a in d.airports)
            ]
            if not selected_destinations:
                logger.error("找不到指定的城市代碼：%s", ", ".join(args.cities))
                return 1

        if args.dump_offers:
            batch = run_fetch_only(
                config,
                selected_destinations=selected_destinations,
                explicit_tasks=explicit_tasks,
                max_windows=args.max_windows,
                today=today,
                shard_index=args.shard_index,
                shard_total=args.shard_total,
                retry_transient_data=not args.no_transient_retry,
                dump_path=Path(args.dump_offers),
            )
            dur = max(0, int((batch.finished_at - batch.started_at).total_seconds()))
            print(
                f"分片抓取完成！耗時：{dur} 秒 | 查詢：{batch.queries_executed}/{batch.queries_planned}"
                f"（成功 {len(batch.succeeded_tasks)} / 失敗 {len(batch.failed_tasks)} / 封鎖 {batch.blocked_count}）"
                f"| 報價：{len(batch.offers)} 筆 -> {args.dump_offers}"
            )
            return 0

        summary = run_scan_pipeline(
            config,
            selected_destinations=selected_destinations,
            max_windows=args.max_windows,
            no_email=args.no_email,
            dry_run=args.dry_run,
            today=today,
        )

    # 終端機重點摘要
    ok_cnt = max(0, summary.queries_executed - summary.queries_failed - summary.queries_empty)
    skip_note = f"｜RMQ快取略過 {summary.queries_skipped_empty}" if summary.queries_skipped_empty > 0 else ""
    print("\n" + "=" * 68)
    print(
        f"掃描結束 [{summary.status.upper()}]！耗時：{summary.duration_seconds} 秒 "
        f"| 查詢：{summary.queries_executed}/{summary.queries_planned}"
        f"（有班 {ok_cnt} / 空班 {summary.queries_empty} / 失敗 {summary.queries_failed} / 封鎖 {summary.blocked_count}{skip_note}）"
    )
    if summary.analysis is None:
        print(f"異常摘要：{summary.error_summary}")
        print(f"通知狀態：{summary.email_mode}")
        print("=" * 68 + "\n")
        return summary.exit_code

    analysis = summary.analysis
    print(
        f"取得報價：{len(analysis.evaluated_offers)} 筆 | 達標特價：{len(analysis.all_deals)} 筆 "
        f"| 必搶強訊號：{len(analysis.deals_to_notify)} 筆 | 寄信：{summary.email_mode}"
    )
    print(
        f"私人歷史庫：累計 {analysis.history_days_accumulated} 天／"
        f"{analysis.total_snapshots_in_db:,} 筆歷史快照"
        f"（滿 {config.alerts.history_min_days} 天自動解鎖 90 天新低與 P5 偵測）"
    )
    if summary.html_path:
        print(f"互動式 HTML 報表：{summary.html_path}（{summary.html_path.stat().st_size / 1024:.1f} KB）")
    if summary.csv_path:
        print(f"Excel CSV 報表 ：{summary.csv_path}")

    if analysis.all_deals:
        print("\n【達標特價精選（依實付價由低至高，最多顯示前 10 筆）】")
        for item in analysis.all_deals[:10]:
            print(
                f"  ★ 實付 TWD {item.effective_price:>6,} (裸價 {item.offer.price:,} / 門檻 {item.threshold_price:,}) | "
                f"{item.offer.origin}->{item.offer.dest} ({item.offer.dest_city_name}) | "
                f"{item.offer.airline_name} ({item.carrier_type_zh}) | "
                f"{item.offer.depart_date}~{item.offer.return_date} "
                f"[{item.calendar_info.holiday_label}, 請{item.calendar_info.pto_days}天]"
            )
    elif analysis.evaluated_offers:
        print("\n【目前尚未達標，本次實付最低前 5 筆供參考】")
        for item in analysis.evaluated_offers[:5]:
            print(
                f"  - 實付 TWD {item.effective_price:>6,} (門檻 {item.threshold_price:,}) | "
                f"{item.offer.origin}->{item.offer.dest} ({item.offer.dest_city_name}) | "
                f"{item.offer.airline_name} ({item.carrier_type_zh}) | "
                f"{item.offer.depart_date}~{item.offer.return_date} "
                f"[{item.calendar_info.holiday_label}, 請{item.calendar_info.pto_days}天]"
            )
    print("=" * 68 + "\n")

    if args.open_report and summary.html_path:
        webbrowser.open(summary.html_path.resolve().as_uri())

    return summary.exit_code


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="台北（松山／桃園）與台中出發日韓泰越便宜機票監控工具",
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
    parser.add_argument("--delay-min", type=float, default=None, help="覆寫請求最小間隔秒數")
    parser.add_argument("--delay-max", type=float, default=None, help="覆寫請求最大間隔秒數")
    parser.add_argument("--max-windows", type=int, default=None, help="限制每城市最多查詢幾組日期（測試用）")
    parser.add_argument("--no-email", action="store_true", help="只產出報表，不寄送 Email 通知")
    parser.add_argument("--dry-run", action="store_true", help="測試模式：不寫入資料庫也不寄信")
    parser.add_argument(
        "--dump-offers",
        type=str,
        default=None,
        help="純抓取分片模式：將抓取結果存為 JSON（不寫庫、不寄信、不產報表）",
    )
    parser.add_argument("--shard-index", type=int, default=0, help="分片索引（0-based，搭配 --shard-total）")
    parser.add_argument("--shard-total", type=int, default=1, help="總分片數（>1 時按任務輪詢切分）")
    parser.add_argument("--tasks-file", type=str, default=None, help="從指定補抓任務 JSON 讀取要抓的清單")
    parser.add_argument(
        "--no-transient-retry",
        action="store_true",
        help="遇 errorHasStatus 不原地重試，直接記為失敗交給下一輪新 IP 補抓",
    )
    parser.add_argument(
        "--prepare-backfill",
        nargs="+",
        default=None,
        help="彙整第一輪分片 JSON，計算缺口並輸出補抓任務檔至 --backfill-dir",
    )
    parser.add_argument("--backfill-dir", type=str, default="backfill", help="補抓規劃輸出目錄")
    parser.add_argument(
        "--min-fail-ratio",
        type=float,
        default=0.03,
        help="啟動補抓之最低失敗率門檻（預設 0.03；第三輪救援可設為 0.15）",
    )
    parser.add_argument(
        "--max-backfill-shards",
        type=int,
        default=6,
        help="單輪補抓最多切分之分片數（預設 6）",
    )
    parser.add_argument(
        "--from-shards",
        nargs="+",
        default=None,
        help="合併模式：讀取多個分片 JSON 檔，統一評級、寫入 SQLite、產報表與寄信",
    )
    parser.add_argument("--open-report", action="store_true", help="掃描結束後自動用瀏覽器開啟 HTML 報表")
    parser.add_argument("--show-calendar", action="store_true", help="僅預覽未來三個月偵測到的台灣連假與分城查詢日期清單")
    parser.add_argument("--test-email", action="store_true", help="寄送測試信以驗證 Gmail SMTP 設定")
    parser.add_argument("--verbose", action="store_true", help="輸出詳細除錯日誌")
    return parser


if __name__ == "__main__":
    raise SystemExit(run_scan(build_parser().parse_args()))
