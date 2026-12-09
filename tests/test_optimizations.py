"""優化與安全強化回歸測試：批次歷史索引等價性、CSV 防注入、SMTP 遮罩、92KB 截斷同步、Pipeline 容錯與限流防疊加。"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from main import build_parser, run_scan
from src.analyzer import evaluate_offers
from src.calendar_utils import HolidayCalendar
from src.clock import TAIPEI_TZ
from src.config_loader import AppConfig
from src.database import FlightDatabase
from src.fetcher import (
    CircuitBreaker,
    FetchResult,
    GlobalRateLimiter,
    GoogleFlightsFetcher,
    PriceInsights,
)
from src.notifier import (
    _mask_emails,
    _sanitize_url,
    build_email_message,
    send_deal_alert_email,
)
from src.pipeline import (
    FetchBatchResult,
    dump_fetch_batch,
    load_and_merge_shards,
    prepare_backfill_plan,
    run_fetch_only,
)
from src.reporter import _sanitize_csv_cell, generate_reports
from tests.conftest import make_offer


def test_route_history_index_matches_get_route_stats_exactly(tmp_db: FlightDatabase) -> None:
    """驗證單次 SQL 預載 RouteHistoryIndex 與原 get_route_stats 計算結果完全等價。"""
    base_time = datetime(2027, 2, 1, 9, 0, 0, tzinfo=TAIPEI_TZ)
    for day_offset in range(8):
        ts = base_time + timedelta(days=day_offset)
        # 3 月旺季
        tmp_db.record_snapshot(
            origin="TPE",
            dest="NRT",
            dest_city_code="TYO",
            depart_date="2027-03-26",
            return_date="2027-03-30",
            airline_name="長榮航空",
            carrier_type="fsc",
            trip_category="weekend",
            price=18000 + day_offset * 100,
            currency="TWD",
            scanned_at=ts,
        )
        # 5 月淡季
        tmp_db.record_snapshot(
            origin="TPE",
            dest="NRT",
            dest_city_code="TYO",
            depart_date="2027-05-14",
            return_date="2027-05-18",
            airline_name="長榮航空",
            carrier_type="fsc",
            trip_category="weekend",
            price=12000 + day_offset * 50,
            currency="TWD",
            scanned_at=ts,
        )

    now = base_time + timedelta(days=10)
    idx = tmp_db.load_route_history_index(days=30, window_days=90, percentile_q=0.05, now=now)

    for dep in (date(2027, 3, 20), date(2027, 5, 20), date(2027, 8, 1)):
        expected = tmp_db.get_route_stats(
            dest_city_code="TYO",
            carrier_type="fsc",
            trip_category="weekend",
            days=30,
            window_days=90,
            percentile_q=0.05,
            now=now,
            target_depart_date=dep,
            depart_window_days=30,
            min_seasonal_scan_days=7,
        )
        actual = idx.get_stats(
            dest_city_code="TYO",
            carrier_type="fsc",
            trip_category="weekend",
            target_depart_date=dep,
            depart_window_days=30,
            min_seasonal_scan_days=7,
        )
        assert actual == expected


def test_latest_deal_snapshots_deterministic_lowest_price_on_same_timestamp(tmp_db: FlightDatabase) -> None:
    """同秒寫入同 deal_key 早/晚兩班時，前次快照查詢必須穩定取最低價避免假跳水。"""
    ts = datetime(2027, 1, 10, 9, 0, 0, tzinfo=TAIPEI_TZ)
    for price in (12500, 9800, 11200):
        tmp_db.record_snapshot(
            origin="TPE",
            dest="NRT",
            dest_city_code="TYO",
            depart_date="2027-02-10",
            return_date="2027-02-14",
            airline_name="樂桃航空",
            carrier_type="lcc",
            trip_category="weekend",
            price=price,
            currency="TWD",
            scanned_at=ts,
        )
    dk = tmp_db.build_deal_key("TPE", "NRT", "2027-02-10", "2027-02-14", "樂桃航空")
    snaps = tmp_db.get_latest_deal_snapshots_map(deal_keys=[dk], before=ts + timedelta(hours=12))
    assert snaps[dk][0] == 9800


def test_csv_formula_injection_sanitization_preserves_numbers(
    sample_config: AppConfig,
    tmp_db: FlightDatabase,
) -> None:
    """驗證 CSV Formula Injection 防護僅轉義危險字串開頭，不誤傷負數數值。"""
    assert _sanitize_csv_cell("=HYPERLINK(\"http://evil\")") == "'=HYPERLINK(\"http://evil\")"
    assert _sanitize_csv_cell("+cmd|' /C calc'!A0") == "'+cmd|' /C calc'!A0"
    assert _sanitize_csv_cell("@SUM(1+1)") == "'@SUM(1+1)"
    assert _sanitize_csv_cell(-1500) == -1500
    assert _sanitize_csv_cell("長榮航空") == "長榮航空"

    cal = HolidayCalendar(sample_config.holidays, years=[2026, 2027])
    evil_offer = make_offer(
        airline_name="=CMD|'/C calc'!A0",
        airline_raw="=CMD|'/C calc'!A0",
        carrier_type="lcc",
        price=6000,
    )
    res = evaluate_offers([evil_offer], config=sample_config, calendar=cal, db=tmp_db)
    _, csv_path = generate_reports(
        res,
        reports_dir=sample_config.paths.reports_dir,
        long_weekends=[],
        config=sample_config,
    )
    csv_text = csv_path.read_text(encoding="utf-8-sig")
    assert "'=CMD|'/C calc'!A0" in csv_text


def test_notifier_url_subject_sanitization_email_masking_and_truncation_sync(
    sample_config: AppConfig,
    tmp_db: FlightDatabase,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """驗證 URL/Subject 淨化、SMTP 錯誤日誌信箱遮罩、以及 92KB 截斷同步回傳張數。"""
    assert _sanitize_url("https://www.google.com/travel/flights") == "https://www.google.com/travel/flights"
    assert _sanitize_url("javascript:alert(1)") == "#"
    assert _sanitize_url("https://example.com\r\nBcc:evil@a.com") == "#"
    assert _sanitize_url("https://") == "#"

    msg = build_email_message(
        sender="bot@example.com",
        recipient="user@example.com",
        subject="特價\r\nBcc: attacker@evil.com",
        plain_body="hi",
        html_body="<p>hi</p>",
    )
    assert "\r" not in msg["Subject"] and "\n" not in msg["Subject"]

    masked = _mask_emails("SMTPRecipientsRefused: {'secret.user@gmail.com': (550, 'User unknown')}")
    assert "secret.user@gmail.com" not in masked
    assert "***@***" in masked

    # 測試 92KB 截斷時 send_deal_alert_email 回傳與實際渲染一致的張數
    cal = HolidayCalendar(sample_config.holidays, years=[2026, 2027])
    offers = [
        make_offer(airline_name="樂桃航空", price=5500, depart_time="08:30"),
        make_offer(
            dest="OKA",
            dest_city_code="OKA",
            dest_city_name="沖繩",
            airline_name="台灣虎航",
            airline_code="IT",
            price=4200,
            depart_time="09:00",
        ),
    ]
    res = evaluate_offers(offers, config=sample_config, calendar=cal, db=tmp_db)
    with (
        patch("src.notifier._MAX_EMAIL_HTML_BYTES", 100),  # 強制觸發截斷至剩 1 張卡
        patch("src.notifier.smtplib.SMTP_SSL") as mock_smtp,
    ):
        mock_server = mock_smtp.return_value.__enter__.return_value
        sent_featured = send_deal_alert_email(sample_config, res.deals_to_notify)
        assert mock_server.sendmail.called
        assert len(sent_featured) == 1

    # 測試 SMTP 失敗時不於日誌外洩收件人信箱
    with (
        caplog.at_level(logging.WARNING),
        patch("src.notifier.smtplib.SMTP_SSL", side_effect=RuntimeError("Refused secret@gmail.com")),
        pytest.raises(RuntimeError, match=r"\*\*\*@\*\*\*"),
    ):
        send_deal_alert_email(sample_config, res.deals_to_notify)
    all_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "secret@gmail.com" not in all_logs


def test_pipeline_records_failed_task_on_exception_and_keeps_cheaper_offer_on_merge(
    sample_config: AppConfig,
    tmp_path: Path,
) -> None:
    """驗證 run_fetch_only 例外分支會記錄 failed_tasks，且分片合併去重保留較低價與 PriceInsights。"""

    class ExplodingFetcher(GoogleFlightsFetcher):
        def fetch_route_result(self, **kwargs) -> FetchResult:
            raise RuntimeError("unexpected crash")

    batch = run_fetch_only(
        sample_config,
        selected_destinations=[sample_config.destinations[0]],
        max_windows=1,
        today=date(2026, 12, 6),
        fetcher=ExplodingFetcher(sample_config, sleep_fn=lambda _: None),
        shuffle_tasks=False,
    )
    assert batch.queries_failed == batch.queries_planned
    assert len(batch.failed_tasks) == batch.queries_planned

    # 分片合併去重：shard-a 較貴且無 insights，shard-b 較便宜且含 insights -> 必須保留 shard-b
    t0 = datetime(2026, 12, 6, 7, 10, 0, tzinfo=TAIPEI_TZ)
    expensive = make_offer(airline_name="長榮航空", airline_code="BR", carrier_type="fsc", price=12800)
    ins = PriceInsights(price_level=1, current_low=10200, typical_price=13500, range_low=10500, range_high=18000)
    cheaper = replace(expensive, price=10200, price_insights=ins)

    sa = tmp_path / "a.json"
    sb = tmp_path / "b.json"
    dump_fetch_batch(
        FetchBatchResult(t0, t0, 1, 1, 0, 0, False, [], [expensive]),
        sa,
    )
    dump_fetch_batch(
        FetchBatchResult(t0, t0, 1, 1, 0, 0, False, [], [cheaper]),
        sb,
    )
    merged = load_and_merge_shards([sa, sb])
    assert len(merged.offers) == 1
    assert merged.offers[0].price == 10200
    assert merged.offers[0].price_insights is not None


def test_rate_limiter_pause_for_does_not_stack_and_cli_days_validation(sample_config: AppConfig, tmp_path: Path) -> None:
    """驗證全域暫停不因多執行緒重疊呼叫而無限疊加，且 CLI --days < min_days_ahead 會明確報錯。"""
    limiter = GlobalRateLimiter(0.5, 1.0, sleep_fn=lambda _: None, monotonic_fn=lambda: 100.0)
    limiter.pause_for(25.0)
    limiter.pause_for(25.0)
    assert limiter._next_allowed == 125.0  # 維持 125.0，不會疊加成 150.0

    # 測試 probe_size > window_size 時探針仍能正確觸發
    cb = CircuitBreaker(probe_size=6, probe_fail_ratio=0.5, window_size=4, sleep_fn=lambda _: None)
    for is_fail in (True, False, True, False, True, True):
        if is_fail:
            cb.record_soft_throttle()
        else:
            cb.record_success()
    assert cb.is_open is True

    # CLI --days 邊界檢查
    cfg_file = Path(__file__).resolve().parent.parent / "config.yaml"
    args = build_parser().parse_args(["--config", str(cfg_file), "--days", "3", "--show-calendar"])
    assert run_scan(args) == 1


def test_cloud_early_probe_abort_and_verified_good_ip_protection(sample_config: AppConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    """驗證雲端早停探針可於第 8 筆提前秒棄髒 IP，且已驗證好 IP 不會因 65% 短暫波動被誤殺。"""
    # 1) probe_early_abort=True：probe_size=12, ratio=0.60 -> ceil(7.2)=8 筆失敗即提前秒棄
    cb_dirty = CircuitBreaker(
        probe_size=12,
        probe_fail_ratio=0.60,
        probe_early_abort=True,
        sleep_fn=lambda _: None,
    )
    tripped_at = None
    for i in range(1, 13):
        action = cb_dirty.record_soft_throttle()
        if action == "tripped":
            tripped_at = i
            break
    assert tripped_at == 8
    assert cb_dirty.is_open is True

    # 2) 已穩定成功 25 筆的好 IP：65% (13/20) 短暫波動不應誤殺，達 75% (15/20) 才熔斷
    cb_good = CircuitBreaker(
        probe_size=12,
        probe_fail_ratio=0.60,
        window_size=20,
        window_fail_ratio=0.65,
        verified_good_successes=25,
        soft_cooldown_after=50,
        soft_trip_threshold=50,
        sleep_fn=lambda _: None,
    )
    for _ in range(25):
        cb_good.record_success()
    # 接續 7 成功 + 13 失敗 (= 65%) -> 好 IP 應繼續存活
    for _ in range(7):
        cb_good.record_success()
    for _ in range(13):
        assert cb_good.record_soft_throttle() != "tripped"
    assert cb_good.is_open is False
    # 再多 2 筆失敗（視窗變為 15/20 = 75%）-> 觸發熔斷
    cb_good.record_soft_throttle()
    assert cb_good.record_soft_throttle() == "tripped"
    assert cb_good.is_open is True

    # 3) 驗證 retry_transient_data=False 自動開啟 probe_early_abort，並支援 FLIGHTS_PROXY 環境變數
    monkeypatch.setenv("FLIGHTS_PROXY", "http://user:pass@proxy.example.com:8080")
    cloud_fetcher = GoogleFlightsFetcher(sample_config, retry_transient_data=False, sleep_fn=lambda _: None)
    assert cloud_fetcher.circuit_breaker._probe_early_abort is True
    assert cloud_fetcher._proxy_url == "http://user:pass@proxy.example.com:8080"


def test_backfill_plan_supports_custom_max_shards_and_r3_threshold(tmp_path: Path) -> None:
    """驗證 Round-2 (6片/3%) 與 Round-3 (4片/15%) 條件式補抓規劃參數。"""
    t0 = datetime(2026, 12, 9, 6, 30, 0, tzinfo=TAIPEI_TZ)
    # 模擬 600 筆任務中 540 筆失敗 (90%) -> Round-2 應切出 6 片 (max_backfill_shards=6)
    failed_540 = [
        {
            "origin": "TPE",
            "dest": "NRT",
            "dest_city_code": "TYO",
            "dest_city_name": "東京",
            "dest_country": "JP",
            "depart_date": (date(2027, 1, 1) + timedelta(days=i % 90)).isoformat(),
            "return_date": (date(2027, 1, 5) + timedelta(days=i % 90 + (i // 90))).isoformat(),
        }
        for i in range(540)
    ]
    succ_60 = [f"TPE|OKA|2027-02-{(i % 28) + 1:02d}|2027-03-{(i // 28) + 1:02d}" for i in range(60)]
    r1 = tmp_path / "r1.json"
    dump_fetch_batch(
        FetchBatchResult(t0, t0, 600, 600, 540, 0, True, [], [], succeeded_tasks=succ_60, failed_tasks=failed_540),
        r1,
    )
    plan_r2 = prepare_backfill_plan([r1], tmp_path / "bf_r2", min_fail_ratio=0.03, max_backfill_shards=6)
    assert plan_r2["should_backfill"] is True
    assert plan_r2["shard_count"] == 6

    # 模擬 R1+R2 後只剩 10% 失敗 -> Round-3 (min_fail_ratio=0.15) 應跳過不啟動
    r2_partial = tmp_path / "r2.json"
    recovered = [
        f"{f['origin']}|{f['dest']}|{f['depart_date']}|{f['return_date']}" for f in failed_540[:480]
    ]
    dump_fetch_batch(
        FetchBatchResult(t0, t0, 480, 480, 0, 0, False, [], [], succeeded_tasks=recovered, failed_tasks=[]),
        r2_partial,
    )
    plan_r3_skip = prepare_backfill_plan([r1, r2_partial], tmp_path / "bf_r3", min_fail_ratio=0.15, max_backfill_shards=4)
    assert plan_r3_skip["should_backfill"] is False
    assert plan_r3_skip["failed_count"] == 60

