"""重構回歸測試與端對端整合測試：涵蓋 P0/P1 Bug 修復、爬蟲熔斷、分池演算法、安全跳脫與雲端管線。"""

from __future__ import annotations

import json
import logging
import re
import shutil
import sqlite3
import subprocess
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from src.airline_catalog import classify_airline
from src.analyzer import evaluate_offers
from src.calendar_utils import HolidayCalendar, _simplify_holiday_label
from src.clock import TAIPEI_TZ, is_redeye_departure
from src.config_loader import AppConfig, load_config
from src.database import FlightDatabase, NotifiedRecord
from src.fetcher import (
    BlockedPageError,
    CircuitBreaker,
    FetchResult,
    GlobalRateLimiter,
    GoogleFlightsFetcher,
    PriceInsights,
    _parse_time_tuple,
    parse_google_flights_html,
)
from src.notifier import render_deal_email_html, send_deal_alert_email, send_error_alert_email
from src.pipeline import run_scan_pipeline
from src.reporter import classify_departure_slot, generate_reports
from tests.conftest import make_offer

PROJECT_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# 1. 航空公司目錄與隱性行李成本回歸測試
# ---------------------------------------------------------------------------
def test_asiana_not_misclassified_as_ana_and_unknown_guard() -> None:
    asiana = classify_airline("Asiana Airlines")
    assert asiana.code == "OZ"
    assert asiana.display_name == "韓亞航空"
    assert asiana.carrier_type == "fsc"

    ana = classify_airline("ANA (All Nippon Airways)")
    assert ana.code == "NH"
    assert ana.display_name == "全日空"
    assert ana.carrier_type == "fsc"

    air_canada = classify_airline("Air Canada")
    assert air_canada.carrier_type == "unknown"
    assert air_canada.code == "UNK"

    jin = classify_airline("Jin Air")
    assert jin.code == "LJ"
    assert jin.carrier_type == "lcc"
    assert jin.estimate_baggage_addon(2200) == 0

    premia = classify_airline("Air Premia")
    assert premia.code == "YP"
    assert premia.estimate_baggage_addon(2200) == 0

    mixed = classify_airline("長榮航空, 台灣虎航")
    assert mixed.carrier_type == "lcc"
    assert mixed.estimate_baggage_addon(2200) == 1100


# ---------------------------------------------------------------------------
# 2. 日曆、2027 清明修正、2025 新制假日與分城掃描矩陣（韓國 3 天 2 夜 + PTO <= 3）
# ---------------------------------------------------------------------------
def test_2027_qingming_fixed_and_personalized_scan_matrix() -> None:
    prod_cfg = load_config(PROJECT_ROOT / "config.yaml")
    cal = HolidayCalendar(prod_cfg.holidays, years=[2026, 2027])

    # 2027 清明應為 4/3~4/6（4天），不應包含重複誤填的 4/2
    assert cal.get_tw_holiday_name(date(2027, 4, 2)) is None
    lws_apr = cal.find_tw_long_weekends(date(2027, 4, 1), date(2027, 4, 10))
    assert len(lws_apr) == 1
    assert lws_apr[0].start_date == date(2027, 4, 3)
    assert lws_apr[0].end_date == date(2027, 4, 6)
    assert lws_apr[0].length == 4

    # 2025 新制國定假日標籤簡化
    assert _simplify_holiday_label(["勞動節"]) == "勞動節連假"
    assert _simplify_holiday_label(["孔子誕辰紀念日"]) == "教師節連假"
    assert _simplify_holiday_label(["臺灣光復暨金門古寧頭大捷紀念日"]) == "光復節連假"
    assert _simplify_holiday_label(["民族掃墓節"]) == "清明兒童連假"

    # 東京已補齊 TPE -> HND
    tyo = prod_cfg.get_destination_by_code("TYO")
    assert tyo is not None
    assert any(rp.origin == "TPE" and rp.dest == "HND" for rp in tyo.route_pairs)

    # 韓國 (SEL/PUS) 必須涵蓋 3 天 2 夜（請 1 天）且全城市所有視窗皆強制 PTO <= 3
    sel = prod_cfg.get_destination_by_code("SEL")
    assert sel is not None
    sel_windows = cal.generate_search_windows_for_destination(prod_cfg, sel, today=date(2026, 12, 5))
    sel_durations = {(ret - dep).days + 1 for dep, ret in sel_windows}
    assert 3 in sel_durations  # 支援最短三天兩夜

    for dest_cfg in prod_cfg.destinations:
        wins = cal.generate_search_windows_for_destination(prod_cfg, dest_cfg, today=date(2026, 12, 5))
        assert len(wins) > 0
        for dep, ret in wins:
            assert cal.count_pto_days(dep, ret) <= 3


def test_config_validation_rejects_invalid_ranges(tmp_path: Path) -> None:
    bad_yaml = tmp_path / "bad.yaml"
    bad_yaml.write_text(
        """
general:
  min_days_ahead: 30
  max_days_ahead: 10
destinations:
  - code: OKA
    name: 沖繩
    country: JP
    thresholds:
      lcc: {weekday: 5000, weekend: 6500, holiday: 8500}
      fsc: {weekday: 8500, weekend: 10000, holiday: 12500}
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="無效的日期窗口"):
        load_config(bad_yaml)


# ---------------------------------------------------------------------------
# 3. 抓取層：缺失時間不誤判紅眼、去重前排除紅眼、雙時段保留、raw_decode 與熔斷重試
# ---------------------------------------------------------------------------
def _make_gf_entry(airline: str, price: int, dep_hm: list[int | None] | None, arr_hm: list[int] | None = None):
    seg = [None] * 22
    seg[3] = "TPE"
    seg[6] = "NRT"
    seg[8] = dep_hm
    seg[10] = arr_hm or [13, 30]
    seg[11] = 190
    flight_block = [None] * 23
    flight_block[1] = [airline]
    flight_block[2] = [seg]
    return [flight_block, [[None, price]]]


def test_missing_time_not_redeye_and_redeye_filtered_before_dedup() -> None:
    assert _parse_time_tuple(None) == "--:--"
    assert _parse_time_tuple([]) == "--:--"
    assert _parse_time_tuple([None, None]) == "--:--"
    assert _parse_time_tuple([None, 30]) == "00:30"
    assert is_redeye_departure("00:30") is True
    assert _parse_time_tuple([25, 0]) == "--:--"
    assert is_redeye_departure("--:--") is False
    assert classify_departure_slot("--:--") == ("unknown", "", False)

    # 同一家航空同時有 02:25 紅眼 ($6,000)、00:10 午夜紅眼 [None, 10] ($5,800)、09:00 早去 ($7,800)、18:30 晚去 ($7,200)
    payload = [None] * 8
    payload[2] = [[
        _make_gf_entry("樂桃航空", 6000, [2, 25]),
        _make_gf_entry("樂桃航空", 5800, [None, 10]),
        _make_gf_entry("樂桃航空", 7800, [9, 0]),
        _make_gf_entry("樂桃航空", 7200, [18, 30]),
        _make_gf_entry("星宇航空", 11500, None),  # 缺失時間不應被當成紅眼刪除
    ]]
    # sideChannel 內含額外逗號，驗證 raw_decode 不受影響
    html = (
        f'<html><script class="ds:1">AF_initDataCallback({{key:"ds:1", '
        f'data:{json.dumps(payload)}, sideChannel:{{a:1, b:2}}}});</script></html>'
    )
    offers = parse_google_flights_html(
        html,
        origin="TPE",
        dest="NRT",
        dest_city_code="TYO",
        dest_city_name="東京",
        dest_country="JP",
        depart_date=date(2027, 1, 15),
        return_date=date(2027, 1, 19),
        currency="TWD",
        booking_url="https://www.google.com/travel/flights?tfs=ABC",
        max_stops=0,
        exclude_redeye=True,
        raise_on_blocked=True,
    )
    # 紅眼 02:25 已被濾除；樂桃早去 09:00 與晚去 18:30 雙時段並存；星宇缺失時間保留為 --:--
    peach_times = {o.depart_time for o in offers if o.airline_name == "樂桃航空"}
    assert peach_times == {"09:00", "18:30"}
    starlux = [o for o in offers if o.airline_name == "星宇航空"]
    assert len(starlux) == 1 and starlux[0].depart_time == "--:--"


def test_fetcher_retries_on_blocked_page_and_trips_circuit_breaker(sample_config: AppConfig) -> None:
    payload = [None] * 8
    payload[2] = [[_make_gf_entry("長榮航空", 11800, [8, 50])]]
    valid_html = f'<html><script class="ds:1">AF_initDataCallback({{key:"ds:1", data:{json.dumps(payload)}, sideChannel:{{}}}});</script></html>'
    blocked_html = "<html><body>Before you continue to Google consent.google.com</body></html>"

    # 1) 遇到 Consent 牆應拋 BlockedPageError 並觸發重試，第二次成功
    calls = {"n": 0}

    def flaky_fetch(_q):
        calls["n"] += 1
        return blocked_html if calls["n"] == 1 else valid_html

    fetcher = GoogleFlightsFetcher(
        sample_config,
        sleep_fn=lambda _: None,
        rate_limiter=GlobalRateLimiter(0, 0, sleep_fn=lambda _: None),
        circuit_breaker=CircuitBreaker(cooldown_after_blocks=3, trip_threshold=5, sleep_fn=lambda _: None),
        fetch_html_fn=flaky_fetch,
    )
    res = fetcher.fetch_route_result(
        origin="TPE",
        dest="NRT",
        dest_city_code="TYO",
        dest_city_name="東京",
        dest_country="JP",
        depart_date=date(2027, 1, 15),
        return_date=date(2027, 1, 19),
    )
    assert calls["n"] == 2
    assert res.status == "ok" and len(res.offers) == 1

    # 2) 連續封鎖查詢（以整筆查詢為單位計數，不因重試放大 3 倍）：達 cooldown 時觸發自適應降速，達上限才熔斷
    limiter = GlobalRateLimiter(0.5, 1.0, sleep_fn=lambda _: None)
    cb = CircuitBreaker(
        cooldown_after_blocks=2,
        trip_threshold=3,
        sleep_fn=lambda _: None,
        on_cooldown=lambda: limiter.slow_down(0.5),
    )
    blocked_fetcher = GoogleFlightsFetcher(
        sample_config,
        sleep_fn=lambda _: None,
        rate_limiter=limiter,
        circuit_breaker=cb,
        fetch_html_fn=lambda _q: blocked_html,
    )
    r1 = blocked_fetcher.fetch_route_result(
        origin="TPE",
        dest="NRT",
        dest_city_code="TYO",
        dest_city_name="東京",
        dest_country="JP",
        depart_date=date(2027, 1, 15),
        return_date=date(2027, 1, 19),
    )
    assert r1.status == "blocked"
    assert cb.is_open is False  # 第 1 筆失敗即使重試 3 次也只記 1 次封鎖，不會誤熔斷

    r2 = blocked_fetcher.fetch_route_result(
        origin="TPE",
        dest="NRT",
        dest_city_code="TYO",
        dest_city_name="東京",
        dest_country="JP",
        depart_date=date(2027, 1, 16),
        return_date=date(2027, 1, 20),
    )
    assert r2.status == "blocked"
    assert cb.is_open is False
    assert limiter._min_interval >= 1.0  # 第 2 筆觸發冷卻並自適應降速

    r3 = blocked_fetcher.fetch_route_result(
        origin="TPE",
        dest="NRT",
        dest_city_code="TYO",
        dest_city_name="東京",
        dest_country="JP",
        depart_date=date(2027, 1, 17),
        return_date=date(2027, 1, 21),
    )
    assert cb.is_open is True
    assert r3.status == "circuit_open"


# ---------------------------------------------------------------------------
# 4. 演算法校準：FSC/LCC 分池中位數、真航空行李、嚴格倒贏門檻與 48 小時跳水
# ---------------------------------------------------------------------------
def test_split_median_buckets_jin_air_baggage_and_strict_inversion(
    sample_config: AppConfig,
    tmp_db: FlightDatabase,
) -> None:
    cal = HolidayCalendar(sample_config.holidays, years=[2026, 2027])
    now = datetime(2026, 12, 10, 9, 0, 0, tzinfo=TAIPEI_TZ)

    # 東京：大量高價 FSC ($17,000~$19,000) + 3 筆普通價 LCC ($8,800~$9,200)
    # 舊版混池會被 FSC 拉高中位數讓 $8,800 LCC 虛胖成 S 級；分池後應為一般特價 B 級
    offers = [
        make_offer(airline_name="長榮航空", airline_code="BR", carrier_type="fsc", price=17500),
        make_offer(airline_name="中華航空", airline_code="CI", carrier_type="fsc", price=18200),
        make_offer(airline_name="星宇航空", airline_code="JX", carrier_type="fsc", price=18800),
        make_offer(airline_name="日本航空", airline_code="JL", carrier_type="fsc", price=17900),
        make_offer(airline_name="全日空", airline_code="NH", carrier_type="fsc", price=19000),
        make_offer(airline_name="樂桃航空", airline_code="MM", carrier_type="lcc", price=8800),
        make_offer(airline_name="台灣虎航", airline_code="IT", carrier_type="lcc", price=9000),
        make_offer(airline_name="酷航", airline_code="TR", carrier_type="lcc", price=9200),
        # 真航空飛首爾：免費含 15kg 托運，baggage_fee_added 必須為 0
        make_offer(
            dest="ICN",
            dest_city_code="SEL",
            dest_city_name="首爾",
            dest_country="KR",
            airline_name="真航空",
            airline_raw="Jin Air",
            airline_code="LJ",
            carrier_type="lcc",
            price=6500,
        ),
        # 未分類航空：即使價格低於門檻也不可觸發特價或通知
        make_offer(
            airline_name="Mystery Air",
            airline_raw="Mystery Air",
            airline_code="UNK",
            carrier_type="unknown",
            price=4000,
        ),
    ]
    res = evaluate_offers(offers, config=sample_config, calendar=cal, db=tmp_db, now=now)
    peach = next(e for e in res.evaluated_offers if e.offer.airline_name == "樂桃航空")
    assert peach.market_ref_price == 9000 + 2200  # 只跟同類型 LCC 比，不受 FSC 污染
    assert peach.tier == "B"  # 不再虛胖成 S 級

    jin = next(e for e in res.evaluated_offers if e.offer.airline_name == "真航空")
    assert jin.baggage_fee_added == 0
    assert jin.effective_price == 6500

    mystery = next(e for e in res.evaluated_offers if e.offer.airline_name == "Mystery Air")
    assert mystery.is_deal is False
    assert mystery.should_notify is False

    # 測試 48 小時單日跳水限制：10 天前的高價不應被判定為「單日跳水」
    tmp_db.record_snapshot(
        origin="TPE",
        dest="OKA",
        dest_city_code="OKA",
        depart_date="2027-01-15",
        return_date="2027-01-19",
        airline_name="長榮航空",
        carrier_type="fsc",
        trip_category="weekend",
        price=12000,
        currency="TWD",
        scanned_at=now - timedelta(days=10),
    )
    stale_drop = make_offer(
        dest="OKA",
        dest_city_code="OKA",
        dest_city_name="沖繩",
        airline_name="長榮航空",
        airline_code="BR",
        carrier_type="fsc",
        price=9500,
    )
    res_drop = evaluate_offers([stale_drop], config=sample_config, calendar=cal, db=tmp_db, now=now)
    assert res_drop.evaluated_offers[0].is_single_day_plunge is False


# ---------------------------------------------------------------------------
# 5. SQLite 遷移、每日去重統計與保留清理
# ---------------------------------------------------------------------------
def test_database_migration_dedup_stats_and_prune(tmp_path: Path) -> None:
    db_file = tmp_path / "legacy.db"
    # 建立舊版 v0 schema 與冗餘索引
    conn = sqlite3.connect(db_file)
    conn.executescript(
        """
        CREATE TABLE price_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            scanned_at TEXT NOT NULL,
            origin TEXT NOT NULL,
            dest TEXT NOT NULL,
            dest_city_code TEXT NOT NULL,
            depart_date TEXT NOT NULL,
            return_date TEXT NOT NULL,
            airline_name TEXT NOT NULL,
            carrier_type TEXT NOT NULL,
            trip_category TEXT NOT NULL,
            price INTEGER NOT NULL,
            currency TEXT NOT NULL
        );
        CREATE INDEX idx_snapshots_route_airline ON price_snapshots (origin, dest);
        INSERT INTO price_snapshots (scanned_at, origin, dest, dest_city_code, depart_date, return_date, airline_name, carrier_type, trip_category, price, currency)
        VALUES ('2025-01-01T09:00:00', 'TPE', 'NRT', 'TYO', '2025-02-01', '2025-02-05', '樂桃航空', 'lcc', 'weekend', 8000, 'TWD');
        """
    )
    conn.commit()
    conn.close()

    db = FlightDatabase(db_file)
    # 驗證已升級至 v2 且刪除冗餘索引
    with db._session() as c:
        assert c.execute("PRAGMA user_version").fetchone()[0] == 2
        idx_names = {r["name"] for r in c.execute("PRAGMA index_list(price_snapshots)").fetchall()}
        assert "idx_snapshots_route_airline" not in idx_names

    # 測試過期清理
    db.mark_notified(
        deal_key="TPE|NRT|2025-02-01|2025-02-05|樂桃航空",
        price=8000,
        origin="TPE",
        dest="NRT",
        depart_date="2025-02-01",
        return_date="2025-02-05",
        airline_name="樂桃航空",
    )
    pruned_snaps, pruned_alerts = db.prune_old_data(retention_days=120, today=date(2026, 12, 5))
    assert pruned_snaps == 1
    assert pruned_alerts == 1


# ---------------------------------------------------------------------------
# 6. 報表安全 (XSS / URL)、90% 瘦身、手機排序與舊報表清理
# ---------------------------------------------------------------------------
def test_reporter_xss_sanitization_mobile_sort_and_pruning(
    sample_config: AppConfig,
    tmp_db: FlightDatabase,
) -> None:
    cal = HolidayCalendar(sample_config.holidays, years=[2026, 2027])
    xss_offer = make_offer(
        airline_name='惡意<script>alert(1)</script>航空',
        airline_raw='惡意<script>alert(1)</script>航空',
        carrier_type="lcc",
        price=6200,
        booking_url="javascript:alert(1)",
    )
    res = evaluate_offers([xss_offer], config=sample_config, calendar=cal, db=tmp_db)

    # 預先放 5 份舊報表驗證只保留 keep_count=3 份
    sample_config.paths.reports_dir.mkdir(parents=True, exist_ok=True)
    for i in range(5):
        (sample_config.paths.reports_dir / f"flight_report_20261201_00000{i}.html").write_text("old", encoding="utf-8")

    html_path, _ = generate_reports(
        res,
        reports_dir=sample_config.paths.reports_dir,
        long_weekends=[],
        config=sample_config,
    )
    html = html_path.read_text(encoding="utf-8")
    assert "<script>alert(1)</script>" not in html
    assert "javascript:alert(1)" not in html
    assert 'id="flight-data" type="application/json"' in html
    assert 'id="sort-select"' in html
    assert 'rel="noopener noreferrer"' in html
    assert len(list(sample_config.paths.reports_dir.glob("flight_report_*.html"))) == 3


# ---------------------------------------------------------------------------
# 7. 端對端管線：精準 mark_notified（只標記實寄 Top N）、日誌不外洩信箱與全敗保護
# ---------------------------------------------------------------------------
def test_pipeline_marks_only_actually_emailed_deals_and_masks_log(
    sample_config: AppConfig,
    tmp_db: FlightDatabase,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # 讓東京同時有 3 筆 S 級必搶（每城封頂 1 筆，所以 Email 只會寄出 1 筆，其餘 2 筆絕不可被標記為已通知！）
    fake_offers = [
        make_offer(airline_name="樂桃航空", price=5500, depart_time="08:30"),
        make_offer(airline_name="台灣虎航", price=5700, depart_time="09:15"),
        make_offer(airline_name="酷航", price=5900, depart_time="10:00"),
    ]

    class StubFetcher(GoogleFlightsFetcher):
        def fetch_route_result(self, **kwargs) -> FetchResult:
            return FetchResult(offers=fake_offers, status="ok")

    with (
        caplog.at_level(logging.INFO),
        patch("src.notifier.smtplib.SMTP_SSL") as mock_smtp,
    ):
        mock_server = mock_smtp.return_value.__enter__.return_value
        summary = run_scan_pipeline(
            sample_config,
            selected_destinations=[sample_config.destinations[0]],  # 僅東京
            max_windows=1,
            no_email=False,
            dry_run=False,
            today=date(2026, 12, 5),
            fetcher=StubFetcher(sample_config, sleep_fn=lambda _: None),
            db=tmp_db,
            shuffle_tasks=False,
        )
        assert mock_server.sendmail.called

    assert summary.exit_code == 0
    assert summary.emails_sent == 1
    assert "實寄 1 筆" in summary.email_mode

    # 關鍵斷言：alert_history 裡只能有 1 筆（實際寄出那張），而不是全部 3 筆！
    with tmp_db._session() as conn:
        notified_rows = conn.execute("SELECT deal_key FROM alert_history").fetchall()
    assert len(notified_rows) == 1

    # Public Repo 隱私斷言：log 不可出現個人收件人信箱
    all_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "user1@example.com" not in all_logs
    assert "user2@example.com" not in all_logs
    assert "收件人 2 位" in all_logs


def test_pipeline_total_failure_preserves_latest_report_and_alerts(
    sample_config: AppConfig,
    tmp_db: FlightDatabase,
) -> None:
    sample_config.paths.reports_dir.mkdir(parents=True, exist_ok=True)
    existing_latest = sample_config.paths.reports_dir / "latest.html"
    existing_latest.write_text("KEEP_OLD_GOOD_REPORT", encoding="utf-8")

    class FailingFetcher(GoogleFlightsFetcher):
        def fetch_route_result(self, **kwargs) -> FetchResult:
            return FetchResult(offers=[], status="blocked", error_message="HTTP 429")

    with patch("src.notifier.smtplib.SMTP_SSL") as mock_smtp:
        mock_server = mock_smtp.return_value.__enter__.return_value
        summary = run_scan_pipeline(
            sample_config,
            selected_destinations=[sample_config.destinations[0]],
            max_windows=1,
            no_email=False,
            dry_run=False,
            today=date(2026, 12, 5),
            fetcher=FailingFetcher(sample_config, sleep_fn=lambda _: None),
            db=tmp_db,
            shuffle_tasks=False,
        )
        assert mock_server.sendmail.called

    assert summary.status == "failed"
    assert summary.exit_code == 2
    assert existing_latest.read_text(encoding="utf-8") == "KEEP_OLD_GOOD_REPORT"
    assert "系統異常告警信" in summary.email_mode


def test_email_renders_online_dashboard_cta() -> None:
    offer = make_offer(airline_name="長榮航空", airline_code="BR", carrier_type="fsc", price=10500)
    from src.analyzer import EvaluatedOffer
    from src.calendar_utils import TripCalendarInfo

    ev = EvaluatedOffer(
        offer=offer,
        calendar_info=TripCalendarInfo(date(2027, 1, 15), date(2027, 1, 19), 5, "weekend", "週末", 3, [], []),
        threshold_price=14500,
        savings_vs_threshold=4000,
        is_below_threshold=True,
        avg_price_30d=None,
        drop_vs_avg_pct=None,
        is_anomaly_drop=False,
        is_deal=True,
        should_notify=True,
        notify_reason="新發現必搶",
        deal_key="TPE|NRT|2027-01-15|2027-01-19|長榮航空",
        effective_price=10500,
        tier="S",
    )
    html = render_deal_email_html(
        [ev],
        report_web_url="https://demo.github.io/tw-flight-deals/",
        exclude_redeye=True,
    )
    assert "開啟線上互動機票看板" in html
    assert "https://demo.github.io/tw-flight-deals/" in html
    assert "已排除紅眼" in html


def test_error_has_status_is_transient_and_does_not_trip_breaker(sample_config: AppConfig) -> None:
    err_html = '<html><script class="ds:1">AF_initDataCallback({key:"ds:1", data:errorHasStatus: true});</script></html>'
    calls = {"n": 0}

    def fetch_err(_q):
        calls["n"] += 1
        return err_html

    limiter = GlobalRateLimiter(0.5, 1.0, sleep_fn=lambda _: None)
    cb = CircuitBreaker(
        cooldown_after_blocks=1,
        trip_threshold=2,
        sleep_fn=lambda _: None,
        on_cooldown=lambda: limiter.slow_down(0.5),
    )
    fetcher = GoogleFlightsFetcher(
        sample_config,
        sleep_fn=lambda _: None,
        rate_limiter=limiter,
        circuit_breaker=cb,
        fetch_html_fn=fetch_err,
    )
    res = fetcher.fetch_route_result(
        origin="TPE",
        dest="FUK",
        dest_city_code="FUK",
        dest_city_name="福岡",
        dest_country="JP",
        depart_date=date(2027, 1, 28),
        return_date=date(2027, 2, 1),
    )
    assert calls["n"] == 3  # 本機模式最多輕量重試 2 次
    assert res.status == "error"
    assert cb.total_blocks == 0  # 不計入封鎖、不觸發熔斷與降速
    assert limiter._min_interval == 0.5


def test_marginal_holiday_lcc_not_inflated_to_s_tier(
    sample_config: AppConfig,
    tmp_db: FlightDatabase,
) -> None:
    cal = HolidayCalendar(sample_config.holidays, years=[2026, 2027])
    now = datetime(2026, 12, 6, 1, 0, 0, tzinfo=TAIPEI_TZ)

    # 模擬首爾連假（門檻 9,500）：多筆高價連假廉航把中位數拉到 16,000+，
    # 而酷航 9,314（僅低於門檻 186 元、加行李實付 11,514）不應被誤判為 S 級必搶或推播
    offers = [
        make_offer(
            dest="ICN",
            dest_city_code="SEL",
            dest_city_name="首爾",
            dest_country="KR",
            depart_date=date(2027, 1, 1),
            return_date=date(2027, 1, 3),
            airline_name="酷航",
            airline_code="TR",
            carrier_type="lcc",
            price=9314,
        ),
        make_offer(
            dest="ICN",
            dest_city_code="SEL",
            dest_city_name="首爾",
            dest_country="KR",
            depart_date=date(2027, 1, 1),
            return_date=date(2027, 1, 3),
            airline_name="台灣虎航",
            airline_code="IT",
            carrier_type="lcc",
            price=14500,
        ),
        make_offer(
            dest="ICN",
            dest_city_code="SEL",
            dest_city_name="首爾",
            dest_country="KR",
            depart_date=date(2027, 1, 1),
            return_date=date(2027, 1, 3),
            airline_name="濟州航空",
            airline_code="7C",
            carrier_type="lcc",
            price=15200,
        ),
        make_offer(
            dest="ICN",
            dest_city_code="SEL",
            dest_city_name="首爾",
            dest_country="KR",
            depart_date=date(2027, 1, 1),
            return_date=date(2027, 1, 3),
            airline_name="釜山航空",
            airline_code="BX",
            carrier_type="lcc",
            price=15800,
        ),
    ]
    res = evaluate_offers(offers, config=sample_config, calendar=cal, db=tmp_db, now=now)
    scoot = next(e for e in res.evaluated_offers if e.offer.airline_name == "酷航")
    assert scoot.is_deal is True
    assert scoot.tier != "S"
    assert scoot.should_notify is False


# ---------------------------------------------------------------------------
# 8. 跨季 ±30 天歷史隔離、晚去不搶 S 級與日間優先、稅金地板價防呆、180 天窗口
# ---------------------------------------------------------------------------
def test_seasonal_depart_date_window_prevents_cross_season_false_low(
    sample_config: AppConfig,
    tmp_db: FlightDatabase,
) -> None:
    cal = HolidayCalendar(sample_config.holidays, years=[2026, 2027])
    base_time = datetime(2027, 2, 1, 9, 0, 0, tzinfo=TAIPEI_TZ)

    # 連續 7 天同時寫入：
    # - 3 月底櫻花旺季週末東京傳航高價 ($18,500)
    # - 5 月中淡季週末東京傳航常態價 ($12,500)
    for day_offset in range(7):
        ts = base_time + timedelta(days=day_offset)
        tmp_db.record_snapshot(
            origin="TPE",
            dest="NRT",
            dest_city_code="TYO",
            depart_date="2027-03-26",
            return_date="2027-03-30",
            airline_name="長榮航空",
            carrier_type="fsc",
            trip_category="weekend",
            price=18500,
            currency="TWD",
            scanned_at=ts,
        )
        tmp_db.record_snapshot(
            origin="TPE",
            dest="NRT",
            dest_city_code="TYO",
            depart_date="2027-05-14",
            return_date="2027-05-18",
            airline_name="長榮航空",
            carrier_type="fsc",
            trip_category="weekend",
            price=12500,
            currency="TWD",
            scanned_at=ts,
        )

    # 評估 5/21 淡季票 $13,200：在 ±30 天窗口只應對比 5 月淡季 ($12,500)，不應被 3 月底旺季高價拉成假 P5／新低
    may_offer = make_offer(
        depart_date=date(2027, 5, 21),
        return_date=date(2027, 5, 25),
        airline_name="長榮航空",
        airline_code="BR",
        carrier_type="fsc",
        price=13200,
        depart_time="08:50",
    )
    res = evaluate_offers(
        [may_offer],
        config=sample_config,
        calendar=cal,
        db=tmp_db,
        now=base_time + timedelta(days=8),
    )
    ev = res.evaluated_offers[0]
    assert ev.min_price_90d == 12500
    assert ev.is_historical_low_90d is False
    assert ev.is_p5_90d is False

    # 反之 3/19 櫻花季週末票若跌到 $14,000（低於門檻 14,500 且低於 3 月底旺季歷史 $18,500），應正確命中旺季歷史新低
    mar_offer = make_offer(
        depart_date=date(2027, 3, 19),
        return_date=date(2027, 3, 23),
        airline_name="長榮航空",
        airline_code="BR",
        carrier_type="fsc",
        price=14000,
        depart_time="08:50",
    )
    res_mar = evaluate_offers(
        [mar_offer],
        config=sample_config,
        calendar=cal,
        db=tmp_db,
        now=base_time + timedelta(days=8),
    )
    assert res_mar.evaluated_offers[0].min_price_90d == 18500
    assert res_mar.evaluated_offers[0].is_historical_low_90d is True


def test_evening_flight_capped_from_s_tier_and_daytime_wins_email_slot(
    sample_config: AppConfig,
    tmp_db: FlightDatabase,
) -> None:
    from src.notifier import select_top_deals_for_email

    cal = HolidayCalendar(sample_config.holidays, years=[2026, 2027])
    now = datetime(2026, 12, 10, 9, 0, 0, tzinfo=TAIPEI_TZ)

    # 同一檔期：19:40 晚去廉航 ($6,200) 比 08:30 早去廉航 ($6,500) 便宜 300 元
    evening_offer = make_offer(
        airline_name="台灣虎航",
        airline_code="IT",
        carrier_type="lcc",
        price=6200,
        depart_time="19:40",
    )
    morning_offer = make_offer(
        airline_name="樂桃航空",
        airline_code="MM",
        carrier_type="lcc",
        price=6500,
        depart_time="08:30",
    )
    res = evaluate_offers(
        [evening_offer, morning_offer],
        config=sample_config,
        calendar=cal,
        db=tmp_db,
        now=now,
    )
    ev_eve = next(e for e in res.evaluated_offers if e.offer.airline_name == "台灣虎航")
    ev_morn = next(e for e in res.evaluated_offers if e.offer.airline_name == "樂桃航空")

    # 晚去不得搶佔 S 級（降為 A 級），早去為 S 級
    assert ev_eve.tier == "A"
    assert ev_morn.tier == "S"

    # 即使兩張都進候選池（如同時傳航倒贏或同為 A 級），每城選 1 張時日間早去必須勝出
    picked = select_top_deals_for_email([ev_eve, ev_morn], max_total=5, max_per_city=1, max_pto_days=3)
    assert len(picked) == 1
    assert picked[0].offer.airline_name == "樂桃航空"


def test_parse_google_flights_html_drops_below_tax_floor_twd() -> None:
    payload = [None] * 8
    payload[2] = [[
        _make_gf_entry("樂桃航空", 250, [9, 0]),    # 疑似美金誤抓或解析髒資料 (< NT$2,800)
        _make_gf_entry("台灣虎航", 2799, [9, 30]),  # 剛好低於地板價
        _make_gf_entry("星宇航空", 8800, [10, 0]),  # 正常含稅來回票價
    ]]
    html = f'<html><script class="ds:1">AF_initDataCallback({{key:"ds:1", data:{json.dumps(payload)}, sideChannel:{{}}}});</script></html>'
    offers = parse_google_flights_html(
        html,
        origin="TPE",
        dest="NRT",
        dest_city_code="TYO",
        dest_city_name="東京",
        dest_country="JP",
        depart_date=date(2027, 1, 15),
        return_date=date(2027, 1, 19),
        currency="TWD",
        booking_url="https://www.google.com/travel/flights",
        max_stops=0,
    )
    assert len(offers) == 1
    assert offers[0].airline_name == "星宇航空"
    assert offers[0].price == 8800


def test_prod_config_180_day_window_valid() -> None:
    prod_cfg = load_config(PROJECT_ROOT / "config.yaml")
    assert prod_cfg.general.max_days_ahead == 180
    cal = HolidayCalendar(prod_cfg.holidays, years=[2026, 2027])
    tyo = prod_cfg.get_destination_by_code("TYO")
    assert tyo is not None
    wins = cal.generate_search_windows_for_destination(prod_cfg, tyo, today=date(2026, 12, 6))
    assert max(dep for dep, _ in wins) > date(2026, 12, 6) + timedelta(days=150)
    assert all(cal.count_pto_days(dep, ret) <= 3 for dep, ret in wins)


# ---------------------------------------------------------------------------
# 9. Google Flights Price Insights：沙盒解析、防張冠李戴、傳航打穿核彈與高檔防雷
# ---------------------------------------------------------------------------
def test_price_insights_sandbox_parsing_and_graceful_degradation() -> None:
    # 1) 完整有效 payload[5]（含 62 天歷史陣列）應正確萃取純量並丟棄原陣列
    payload = [None] * 8
    payload[2] = [[_make_gf_entry("樂桃航空", 5514, [9, 0]), _make_gf_entry("中華航空", 10338, [10, 0])]]
    payload[5] = [
        1,
        [None, 5514],
        [None, 7152],
        [None, 1638],
        [None, 5600],
        [None, 11000],
        1,
        None,
        None,
        None,
        [[[1791302400000, 6899], [1791388800000, 5728], [1791475200000, 5514]]],
    ]
    html = f'<html><script class="ds:1">AF_initDataCallback({{key:"ds:1", data:{json.dumps(payload)}, sideChannel:{{}}}});</script></html>'
    offers = parse_google_flights_html(
        html,
        origin="TPE",
        dest="OKA",
        dest_city_code="OKA",
        dest_city_name="沖繩",
        dest_country="JP",
        depart_date=date(2027, 1, 15),
        return_date=date(2027, 1, 18),
        currency="TWD",
        booking_url="https://www.google.com/travel/flights",
        max_stops=0,
    )
    assert len(offers) == 2
    ins = offers[0].price_insights
    assert ins is not None
    assert ins.price_level == 1
    assert ins.current_low == 5514
    assert ins.typical_price == 7152
    assert ins.range_low == 5600 and ins.range_high == 11000
    assert ins.hist_62d_min == 5514 and ins.hist_62d_median == 5728 and ins.hist_62d_max == 6899
    assert ins.hist_62d_points == 3

    # 2) 模擬 Google 改版位移（例如把 CO2 克數 180 放進 p5[1]）：必須靜默降級回傳 None，絕不影響抓票主流程
    shifted = [None] * 8
    shifted[2] = [[_make_gf_entry("星宇航空", 11800, [9, 0])]]
    shifted[5] = [1, [None, 180], [None, 220], [None, 40], [None, 150], [None, 300]]
    html_bad = f'<html><script class="ds:1">AF_initDataCallback({{key:"ds:1", data:{json.dumps(shifted)}, sideChannel:{{}}}});</script></html>'
    offers_bad = parse_google_flights_html(
        html_bad,
        origin="TPE",
        dest="NRT",
        dest_city_code="TYO",
        dest_city_name="東京",
        dest_country="JP",
        depart_date=date(2027, 1, 15),
        return_date=date(2027, 1, 19),
        currency="TWD",
        booking_url="https://www.google.com/travel/flights",
        max_stops=0,
    )
    assert len(offers_bad) == 1
    assert offers_bad[0].price == 11800
    assert offers_bad[0].price_insights is None


def test_price_insights_scope_guard_fsc_breakthrough_and_high_warning(
    sample_config: AppConfig,
    tmp_db: FlightDatabase,
    tmp_path: Path,
) -> None:
    from dataclasses import replace as dc_replace
    from src.fetcher import PriceInsights

    cal = HolidayCalendar(sample_config.holidays, years=[2026, 2027])
    now = datetime(2026, 12, 6, 9, 0, 0, tzinfo=TAIPEI_TZ)

    # 情境 A（防張冠李戴）：沖繩廉航 $5,514 觸底，同趟傳航 $10,338 不應繼承 Google 廉航「偏低」摘要
    oka_ins = PriceInsights(
        price_level=1,
        current_low=5514,
        typical_price=7152,
        range_low=5600,
        range_high=11000,
        hist_62d_min=5514,
        hist_62d_median=5728,
        hist_62d_max=6899,
        hist_62d_points=62,
    )
    oka_lcc = dc_replace(
        make_offer(
            dest="OKA", dest_city_code="OKA", dest_city_name="沖繩",
            airline_name="樂桃航空", airline_code="MM", carrier_type="lcc", price=5514, depart_time="09:00",
        ),
        price_insights=oka_ins,
    )
    oka_fsc = dc_replace(
        make_offer(
            dest="OKA", dest_city_code="OKA", dest_city_name="沖繩",
            airline_name="中華航空", airline_code="CI", carrier_type="fsc", price=10338, depart_time="09:30",
        ),
        price_insights=oka_ins,
    )

    # 情境 B（傳航打穿核彈訊號）：東京長榮裸價 $10,200 打穿 Google 典型低價下緣 $10,500（且低於傳航門檻 14,500）
    nrt_ins = PriceInsights(
        price_level=1,
        current_low=9800,
        typical_price=13429,
        range_low=10500,
        range_high=20500,
        hist_62d_min=9172,
        hist_62d_median=10964,
        hist_62d_max=11751,
        hist_62d_points=62,
    )
    nrt_lcc = dc_replace(
        make_offer(airline_name="樂桃航空", airline_code="MM", carrier_type="lcc", price=9800, depart_time="09:00"),
        price_insights=nrt_ins,
    )
    nrt_fsc = dc_replace(
        make_offer(airline_name="長榮航空", airline_code="BR", carrier_type="fsc", price=10200, depart_time="08:50"),
        price_insights=nrt_ins,
    )

    # 情境 C（純傳航高檔反向防雷）：松山羽田（無廉航）$19,794 雖低於平常 $20,812 但已逼近 62 天高點 $19,894
    hnd_ins = PriceInsights(
        price_level=2,
        current_low=19794,
        typical_price=20812,
        range_low=16500,
        range_high=34500,
        hist_62d_min=15567,
        hist_62d_median=18539,
        hist_62d_max=19894,
        hist_62d_points=62,
    )
    hnd_fsc = dc_replace(
        make_offer(
            origin="TSA", dest="HND", dest_city_code="TYO", dest_city_name="東京",
            airline_name="全日空", airline_code="NH", carrier_type="fsc", price=19794, depart_time="13:30",
        ),
        price_insights=hnd_ins,
    )

    res = evaluate_offers([oka_lcc, oka_fsc, nrt_lcc, nrt_fsc, hnd_fsc], config=sample_config, calendar=cal, db=tmp_db, now=now)
    by_name = {(e.offer.dest, e.offer.airline_name): e for e in res.evaluated_offers}

    # 驗證 A：沖繩廉航獲得 Google 背書；同日沖繩華航絕不被亂貼廉航基準
    assert "Google 偏低" in by_name[("OKA", "樂桃航空")].google_insight_note
    assert "平常不含行李 $7,152" in by_name[("OKA", "樂桃航空")].google_insight_note
    assert by_name[("OKA", "中華航空")].google_insight_note == ""
    assert by_name[("OKA", "中華航空")].is_google_fsc_breakthrough is False

    # 驗證 B：東京長榮打穿 Google 典型低價下緣，升級 S 級並進 Email 與 HTML 看板
    eva = by_name[("NRT", "長榮航空")]
    assert eva.is_google_fsc_breakthrough is True
    assert eva.tier == "S"
    assert eva.should_notify is True
    assert "傳航打穿 Google 典型低價" in eva.google_insight_note

    # 驗證 C：松山羽田誠實標記高檔提醒
    ana = by_name[("HND", "全日空")]
    assert "近 62 天高檔" in ana.google_insight_note
    assert "15,567" in ana.google_insight_note

    # 驗證 Email 與 HTML 報表皆正確渲染 Google 白話摘要
    mail_html = render_deal_email_html([eva], baggage_fee=2200)
    assert "傳航打穿 Google 典型低價" in mail_html

    report_html_path, _ = generate_reports(res, reports_dir=tmp_path / "rep", long_weekends=[], config=sample_config)
    report_text = report_html_path.read_text(encoding="utf-8")
    assert "傳航打穿 Google 典型低價" in report_text
    assert "近 62 天高檔" in report_text


# ---------------------------------------------------------------------------
# 10. 連續 errorHasStatus 靜默軟限流冷卻降速、保護熔斷與雙分片合併管線
# ---------------------------------------------------------------------------
def test_consecutive_error_has_status_triggers_cooldown_slowdown_and_breaker(sample_config: AppConfig) -> None:
    err_html = '<html><script class="ds:1">AF_initDataCallback({key:"ds:1", data:errorHasStatus: true});</script></html>'
    limiter = GlobalRateLimiter(0.5, 1.0, sleep_fn=lambda _: None)
    cb = CircuitBreaker(
        cooldown_after_blocks=5,
        trip_threshold=20,
        soft_cooldown_after=3,
        soft_trip_threshold=5,
        sleep_fn=lambda _: None,
        on_cooldown=lambda: limiter.slow_down(0.5),
    )
    fetcher = GoogleFlightsFetcher(
        sample_config,
        sleep_fn=lambda _: None,
        rate_limiter=limiter,
        circuit_breaker=cb,
        fetch_html_fn=lambda _q: err_html,
    )

    reset_calls = {"n": 0}
    orig_reset = fetcher._reset_thread_client

    def tracked_reset() -> None:
        reset_calls["n"] += 1
        orig_reset()

    fetcher._reset_thread_client = tracked_reset  # type: ignore[method-assign]

    # 第 1~2 筆：偶發 errorHasStatus，保留既有 Cookie（不亂重置誘發 /sgsync）且不觸發降速
    for day in (10, 11):
        res = fetcher.fetch_route_result(
            origin="TPE", dest="NRT", dest_city_code="TYO", dest_city_name="東京", dest_country="JP",
            depart_date=date(2027, 1, day), return_date=date(2027, 1, day + 4),
        )
        assert res.status == "error"
    assert limiter._min_interval == 0.5
    assert reset_calls["n"] == 0  # 不應因 errorHasStatus 刪 Cookie 誘發 /sgsync 死循環

    # 第 3 筆（達 soft_cooldown_after=3）：觸發冷卻與自適應降速，但尚未熔斷
    res3 = fetcher.fetch_route_result(
        origin="TPE", dest="NRT", dest_city_code="TYO", dest_city_name="東京", dest_country="JP",
        depart_date=date(2027, 1, 12), return_date=date(2027, 1, 16),
    )
    assert res3.status == "error"
    assert limiter._min_interval >= 1.0
    assert cb.is_open is False

    # 第 4~5 筆（達 soft_trip_threshold=5）：觸發保護性熔斷，不再空打剩餘查詢
    fetcher.fetch_route_result(
        origin="TPE", dest="NRT", dest_city_code="TYO", dest_city_name="東京", dest_country="JP",
        depart_date=date(2027, 1, 13), return_date=date(2027, 1, 17),
    )
    res5 = fetcher.fetch_route_result(
        origin="TPE", dest="NRT", dest_city_code="TYO", dest_city_name="東京", dest_country="JP",
        depart_date=date(2027, 1, 14), return_date=date(2027, 1, 18),
    )
    assert cb.is_open is True
    assert res5.status == "circuit_open"


def test_shard_dump_and_merge_pipeline_preserves_insights_and_stats(
    sample_config: AppConfig,
    tmp_db: FlightDatabase,
    tmp_path: Path,
) -> None:
    from dataclasses import replace as dc_replace
    from src.fetcher import PriceInsights
    from src.pipeline import FetchBatchResult, dump_fetch_batch, run_merge_pipeline

    t0 = datetime(2026, 12, 6, 7, 10, 0, tzinfo=TAIPEI_TZ)
    t1 = datetime(2026, 12, 6, 7, 16, 0, tzinfo=TAIPEI_TZ)

    ins = PriceInsights(
        price_level=1,
        current_low=5514,
        typical_price=7152,
        range_low=5600,
        range_high=11000,
        hist_62d_min=5514,
        hist_62d_median=5728,
        hist_62d_max=6899,
        hist_62d_points=62,
    )
    offer_tyo = make_offer(airline_name="長榮航空", airline_code="BR", carrier_type="fsc", price=10200, depart_time="08:50")
    offer_oka = dc_replace(
        make_offer(
            dest="OKA", dest_city_code="OKA", dest_city_name="沖繩",
            airline_name="樂桃航空", airline_code="MM", carrier_type="lcc", price=5514, depart_time="09:00",
        ),
        price_insights=ins,
    )

    shard_a = tmp_path / "shard-a.json"
    shard_b = tmp_path / "shard-b.json"
    dump_fetch_batch(
        FetchBatchResult(
            started_at=t0,
            finished_at=t1,
            queries_planned=10,
            queries_executed=10,
            queries_failed=1,
            blocked_count=0,
            circuit_tripped=False,
            error_samples=["TPE->NRT: timeout"],
            offers=[offer_tyo],
        ),
        shard_a,
    )
    dump_fetch_batch(
        FetchBatchResult(
            started_at=t0 + timedelta(seconds=5),
            finished_at=t1 + timedelta(seconds=20),
            queries_planned=12,
            queries_executed=12,
            queries_failed=0,
            blocked_count=0,
            circuit_tripped=False,
            error_samples=[],
            offers=[offer_oka, offer_tyo],  # 刻意含重複筆，驗證合併去重
        ),
        shard_b,
    )

    summary = run_merge_pipeline(
        sample_config,
        shard_paths=[shard_a, shard_b],
        no_email=True,
        dry_run=False,
        today=date(2026, 12, 6),
        db=tmp_db,
    )
    assert summary.exit_code == 0
    assert summary.status == "ok"
    assert summary.queries_planned == 22
    assert summary.queries_executed == 22
    assert summary.queries_failed == 1
    assert summary.analysis is not None
    assert len(summary.analysis.evaluated_offers) == 2
    oka_ev = next(e for e in summary.analysis.evaluated_offers if e.offer.dest == "OKA")
    assert oka_ev.google_hist_62d_min == 5514
    assert "Google 偏低" in oka_ev.google_insight_note
    assert summary.html_path is not None and summary.html_path.exists()


# ---------------------------------------------------------------------------
# 11. 冷啟動探針秒棄髒 IP、Task 級 6 分片、條件式補抓歸約與 <80% 保護舊報表
# ---------------------------------------------------------------------------
def test_cold_start_probe_trips_even_with_intermittent_successes() -> None:
    paused: list[float] = []
    limiter = GlobalRateLimiter(0.5, 1.0, sleep_fn=lambda _: None, monotonic_fn=lambda: 100.0)
    orig_pause = limiter.pause_for

    def spy_pause(sec: float) -> None:
        paused.append(sec)
        orig_pause(sec)

    cb = CircuitBreaker(
        cooldown_after_blocks=5,
        trip_threshold=20,
        soft_cooldown_after=5,
        soft_trip_threshold=25,
        probe_size=12,
        probe_fail_ratio=0.60,
        window_size=20,
        window_fail_ratio=0.65,
        sleep_fn=lambda _: None,
        on_pause=spy_pause,
    )
    # 模擬壞 IP：前 12 筆裡偶爾夾雜 4 筆成功（連續計數不斷歸零），仍有 8/12 = 66.7% 失敗 -> 第 12 筆立刻熔斷！
    pattern = [True, True, False, True, True, False, True, True, False, True, False, True]
    for idx, is_fail in enumerate(pattern):
        if is_fail:
            action = cb.record_soft_throttle()
            if idx == len(pattern) - 1:
                assert action == "tripped"
            else:
                assert action != "tripped"
        else:
            cb.record_success()
    assert cb.is_open is True
    assert "冷啟動探針" in cb.trip_reason

    # 驗證 pause_for 真全域暫停確實推進 _next_allowed
    limiter.pause_for(25.0)
    assert limiter._next_allowed >= 125.0


def test_task_level_six_sharding_backfill_reduction_and_low_coverage_guard(
    sample_config: AppConfig,
    tmp_db: FlightDatabase,
    tmp_path: Path,
) -> None:
    from src.pipeline import (
        FetchBatchResult,
        build_scan_tasks,
        dump_fetch_batch,
        load_tasks_file,
        prepare_backfill_plan,
        run_merge_pipeline,
    )

    cal = HolidayCalendar(sample_config.holidays, years=[2026, 2027])
    all_tasks = build_scan_tasks(sample_config, cal, sample_config.destinations, today=date(2026, 12, 6), max_windows=3, shuffle=False)
    shards = [
        build_scan_tasks(
            sample_config, cal, sample_config.destinations,
            today=date(2026, 12, 6), max_windows=3, shuffle=False, shard_index=i, shard_total=6,
        )
        for i in range(6)
    ]
    flattened = [t for s in shards for t in s]
    assert len(flattened) == len(all_tasks)
    assert set(flattened) == set(all_tasks)

    # 模擬 Round 1 失敗 2/4 筆（50%），啟動 Backfill，Round 2 補回 2 筆 -> 歸約後覆蓋率 100%！
    t0 = datetime(2026, 12, 6, 7, 10, 0, tzinfo=TAIPEI_TZ)
    r1_shard = tmp_path / "r1.json"
    dump_fetch_batch(
        FetchBatchResult(
            started_at=t0,
            finished_at=t0 + timedelta(seconds=60),
            queries_planned=4,
            queries_executed=4,
            queries_failed=2,
            blocked_count=0,
            circuit_tripped=False,
            error_samples=["err1"],
            offers=[make_offer(airline_name="長榮航空", price=10500)],
            succeeded_tasks=["TPE|NRT|2027-01-15|2027-01-19", "TPE|NRT|2027-01-22|2027-01-26"],
            failed_tasks=[
                {
                    "origin": "TPE", "dest": "OKA", "dest_city_code": "OKA",
                    "dest_city_name": "沖繩", "dest_country": "JP",
                    "depart_date": "2027-01-15", "return_date": "2027-01-18",
                },
                {
                    "origin": "TPE", "dest": "OKA", "dest_city_code": "OKA",
                    "dest_city_name": "沖繩", "dest_country": "JP",
                    "depart_date": "2027-01-22", "return_date": "2027-01-25",
                },
            ],
        ),
        r1_shard,
    )
    bf_dir = tmp_path / "backfill"
    plan = prepare_backfill_plan([r1_shard], bf_dir)
    assert plan["should_backfill"] is True
    assert plan["failed_count"] == 2
    assert plan["shard_count"] == 1
    bf_tasks = load_tasks_file(bf_dir / "tasks-0.json")
    assert len(bf_tasks) == 2

    # Round 2 補回全部 2 筆
    r2_shard = tmp_path / "r2.json"
    dump_fetch_batch(
        FetchBatchResult(
            started_at=t0 + timedelta(seconds=70),
            finished_at=t0 + timedelta(seconds=90),
            queries_planned=2,
            queries_executed=2,
            queries_failed=0,
            blocked_count=0,
            circuit_tripped=False,
            error_samples=[],
            offers=[
                make_offer(
                    dest="OKA", dest_city_code="OKA", dest_city_name="沖繩",
                    airline_name="樂桃航空", carrier_type="lcc", price=5500,
                )
            ],
            succeeded_tasks=["TPE|OKA|2027-01-15|2027-01-18", "TPE|OKA|2027-01-22|2027-01-25"],
            failed_tasks=[],
        ),
        r2_shard,
    )
    summary_ok = run_merge_pipeline(
        sample_config, shard_paths=[r1_shard, r2_shard], no_email=True, dry_run=False, today=date(2026, 12, 6), db=tmp_db
    )
    assert summary_ok.queries_planned == 4
    assert summary_ok.queries_failed == 0
    assert summary_ok.status == "ok"
    assert (sample_config.paths.reports_dir / "latest.html").exists()
    latest_json_file = sample_config.paths.reports_dir / "latest.json"
    assert latest_json_file.exists()
    parsed_json = json.loads(latest_json_file.read_text(encoding="utf-8"))
    assert parsed_json["total_offers"] == len(parsed_json["offers"]) > 0

    # 覆蓋率 < 80% 保護測試：僅傳入 r1_shard（50% 覆蓋）不可覆蓋既有的 latest.html 與 latest.json
    latest_file = sample_config.paths.reports_dir / "latest.html"
    latest_file.write_text("KEEP_GOOD_LATEST", encoding="utf-8")
    latest_json_file.write_text('{"keep":"good"}', encoding="utf-8")
    summary_low = run_merge_pipeline(
        sample_config, shard_paths=[r1_shard], no_email=True, dry_run=False, today=date(2026, 12, 6), db=tmp_db
    )
    assert summary_low.status == "degraded"
    assert latest_file.read_text(encoding="utf-8") == "KEEP_GOOD_LATEST"
    assert latest_json_file.read_text(encoding="utf-8") == '{"keep":"good"}'


def test_reporter_clarify_copy_and_payload_metadata(
    sample_config: AppConfig,
    tmp_db: FlightDatabase,
) -> None:
    cal = HolidayCalendar(sample_config.holidays, years=[2026, 2027])
    offer = make_offer(airline_name="台灣虎航", carrier_type="lcc", price=5500, depart_time="19:15")
    res = evaluate_offers([offer], config=sample_config, calendar=cal, db=tmp_db)
    # 傳入 naive datetime 也須正規化為含 +08:00 偏移之精確至秒 ISO 字串
    gen_at = datetime(2026, 12, 11, 10, 30, 15, 123456)
    html_path, _ = generate_reports(
        res,
        reports_dir=sample_config.paths.reports_dir,
        long_weekends=[],
        generated_at=gen_at,
        config=sample_config,
        update_latest=False,
    )
    html = html_path.read_text(encoding="utf-8")
    assert "計價、行李估計與折數怎麼算？" in html
    assert "口徑" not in html
    assert "裸價" not in html
    assert 'id="btn-baggage"' in html
    assert 'id="btn-theme"' in html
    assert 'id="active-filters-bar"' in html
    assert 'id="stale-badge"' in html
    assert "各城市特價判定門檻（來回含稅不含行李價上限）" in html
    assert "(config.yaml)" not in html
    assert "未來六個月廉航與傳航最低票價走勢圖" in html
    assert "城市代表攝影圖源：" in html
    assert "City photographs:" not in html
    assert "展示用模擬資料" not in html
    assert "2026-12-11T10:30:15+08:00" in html


def test_reporter_harden_controls_a11y_and_empty_hero(
    sample_config: AppConfig,
    tmp_db: FlightDatabase,
) -> None:
    cal = HolidayCalendar(sample_config.holidays, years=[2026, 2027])
    offer = make_offer(airline_name="台灣虎航", carrier_type="lcc", price=5500, depart_time="19:15")
    res = evaluate_offers([offer], config=sample_config, calendar=cal, db=tmp_db)
    lws = cal.find_tw_long_weekends(date(2026, 12, 11), date(2027, 4, 1))

    html_with_lw, _ = generate_reports(
        res,
        reports_dir=sample_config.paths.reports_dir,
        long_weekends=lws,
        config=sample_config,
        update_latest=False,
    )
    html = html_with_lw.read_text(encoding="utf-8")
    # 動態說明節點
    assert 'id="hero-meta-redeye"' in html
    assert 'id="sort-select"' in html
    # 單選檢視範圍 Segmented Control
    assert 'class="seg-group"' in html
    assert 'id="view-deals"' in html
    assert 'id="view-inv"' in html
    assert 'id="view-all"' in html
    # 空狀態容器、表格清單與分頁
    assert 'id="index-list"' in html
    assert 'id="pager"' in html
    assert 'data-empty-action' in html
    # URL Hash 同步與分享鈕
    assert 'id="btn-share-link"' in html
    assert "buildHashString" in html
    assert "hashchange" in html
    # Skip Link、連假抽屜 ARIA、走勢圖節點 aria-label
    assert 'class="skip-link" href="#flight-explorer"' in html
    assert 'id="flight-explorer" tabindex="-1"' in html
    assert 'id="chip-hol" class="e-chip" type="button" aria-pressed="false" aria-expanded="false" aria-controls="holiday-drawer"' in html
    assert 'id="trend-svg" class="chart-svg" viewBox="0 0 980 240" role="group"' in html
    assert 'role="img" tabindex="0" aria-label=' in html
    # 焦點歸還、分頁捲頂、深淺色雙主題、快捷鍵與 Bottom Sheet
    assert "focusRestore" in html
    assert "scrollToExplorerTop" in html
    assert ':root[data-theme="light"]' in html
    assert "applyTheme" in html
    assert 'id="sheet-body"' in html
    assert "Noto+Sans+TC:wght@400;500;600;700" in html
    assert 'e.isComposing || e.keyCode === 229' in html
    assert 'e.key === "Escape"' in html

    # 無連假資料與 0 筆航班時，#chip-hol 不可指向不存在的 #holiday-drawer，且報表可正常產出
    empty_res = evaluate_offers([], config=sample_config, calendar=cal, db=tmp_db)
    html_no_lw, _ = generate_reports(
        empty_res,
        reports_dir=sample_config.paths.reports_dir,
        long_weekends=[],
        config=sample_config,
        update_latest=False,
    )
    html2 = html_no_lw.read_text(encoding="utf-8")
    assert 'id="holiday-drawer"' not in html2
    assert 'aria-controls="holiday-drawer"' not in html2
    assert '"offers":[]' in html2


def test_reporter_price_google_pill_and_dusk_book_button(
    sample_config: AppConfig,
    tmp_db: FlightDatabase,
) -> None:
    cal = HolidayCalendar(sample_config.holidays, years=[2026, 2027])
    ins_low = PriceInsights(
        price_level=1,
        current_low=5401,
        range_low=6200,
        range_high=8900,
        typical_price=6990,
        hist_62d_min=5401,
        hist_62d_max=9800,
    )
    offer = make_offer(
        airline_name="台灣虎航",
        carrier_type="lcc",
        price=5401,
        depart_time="14:45",
        price_insights=ins_low,
    )
    res = evaluate_offers([offer], config=sample_config, calendar=cal, db=tmp_db)
    html_path, _ = generate_reports(
        res,
        reports_dir=sample_config.paths.reports_dir,
        long_weekends=[],
        config=sample_config,
        update_latest=False,
    )
    html = html_path.read_text(encoding="utf-8")
    assert "--container: 1380px;" in html
    assert "function parseGoogleNote(" in html
    assert "function isEarlyLanding(" in html
    assert 'class="folio-rail"' in html
    assert 'class="folio-preview"' in html
    assert 'class="folio-returns"' in html
    assert 'class="seal-inv">傳航比廉航便宜</span>' in html
    assert "票價已含托運" in html
    assert "不含托運（加購約 +" in html
    assert "抵達</span>" in html
    assert "Google 偏低・近 62 天最低（平常不含行李 $6,990）" in html
    assert "打穿Google低價" not in html
    assert "口徑" not in html
    assert "裸價" not in html


def test_generate_reports_writes_readable_latest_json(
    sample_config: AppConfig,
    tmp_db: FlightDatabase,
) -> None:
    cal = HolidayCalendar(sample_config.holidays, years=[2026, 2027])
    ins_low = PriceInsights(
        price_level=1,
        current_low=5400,
        range_low=6200,
        range_high=8900,
        typical_price=6990,
        hist_62d_min=5400,
        hist_62d_max=9800,
    )
    good_offer = make_offer(
        airline_name="台灣虎航",
        carrier_type="lcc",
        price=5400,
        depart_time="14:45",
        booking_url="https://www.google.com/travel/flights?tfs=abc123&hl=zh-TW&curr=TWD",
        price_insights=ins_low,
    )
    bad_url_offer = make_offer(
        airline_name="樂桃航空",
        carrier_type="lcc",
        price=12000,
        depart_time="08:00",
        booking_url="javascript:alert(1)",
    )
    res = evaluate_offers([good_offer, bad_url_offer], config=sample_config, calendar=cal, db=tmp_db)
    reports_dir = sample_config.paths.reports_dir
    latest_json_path = reports_dir / "latest.json"

    # update_latest=False 不應產生或覆蓋 latest.json
    generate_reports(
        res,
        reports_dir=reports_dir,
        long_weekends=[],
        generated_at=datetime(2026, 12, 15, 10, 21, 0),
        config=sample_config,
        update_latest=False,
    )
    assert not latest_json_path.exists()

    # update_latest=True 產出扁平結構化 latest.json
    generate_reports(
        res,
        reports_dir=reports_dir,
        long_weekends=[],
        generated_at=datetime(2026, 12, 15, 10, 21, 0),
        config=sample_config,
        update_latest=True,
    )
    assert latest_json_path.exists()
    data = json.loads(latest_json_path.read_text(encoding="utf-8"))
    assert data["generated_at"] == "2026-12-15T10:21:00+08:00"
    assert data["currency"] == "TWD"
    assert data["total_offers"] == 2
    assert len(data["offers"]) == 2

    first, second = data["offers"]
    assert first["origin"] == "TPE"
    assert first["dest"] == "NRT"
    assert first["price"] == 5400
    assert first["baggage_fee"] == sample_config.general.lcc_baggage_estimate_twd
    assert first["effective_price"] == 5400 + sample_config.general.lcc_baggage_estimate_twd
    assert first["threshold_price"] > 0
    assert first["stops"] == 0
    assert first["booking_url"].startswith("https://www.google.com/travel/flights?tfs=")
    assert "google_62d_low" in first["signals"]
    assert first["google_insight"]
    assert "dest_holidays" not in first

    assert second["booking_url"] == "#"
    assert "signals" not in second
    assert "google_insight" not in second


def test_reporter_date_and_month_filter_controls(
    sample_config: AppConfig,
    tmp_db: FlightDatabase,
) -> None:
    cal = HolidayCalendar(sample_config.holidays, years=[2026, 2027])
    offers = [
        make_offer(
            airline_name="台灣虎航",
            carrier_type="lcc",
            price=5400,
            depart_date=date(2026, 12, 25),
            return_date=date(2026, 12, 29),
            depart_time="10:30",
        ),
        make_offer(
            airline_name="長榮航空",
            carrier_type="fsc",
            price=10500,
            depart_date=date(2027, 1, 15),
            return_date=date(2027, 1, 19),
            depart_time="09:15",
        ),
        make_offer(
            airline_name="中華航空",
            carrier_type="fsc",
            price=11000,
            depart_date=date(2027, 2, 20),
            return_date=date(2027, 2, 24),
            depart_time="14:00",
        ),
    ]
    res = evaluate_offers(offers, config=sample_config, calendar=cal, db=tmp_db)
    html_path, _ = generate_reports(
        res,
        reports_dir=sample_config.paths.reports_dir,
        long_weekends=[],
        config=sample_config,
        update_latest=False,
    )
    html = html_path.read_text(encoding="utf-8")
    assert 'id="date-filter-bar"' in html
    assert 'id="month-chips"' in html
    assert 'id="f-date-from"' in html
    assert 'id="f-date-to"' in html
    assert 'id="city-band-note"' in html
    assert 'id="chip-long-trip"' in html
    assert "出遊 ≥ 5 天" in html
    assert "longTripOnly" in html
    assert 'p.set("d5", "1")' in html
    assert "o.total_days < 5" in html
    assert "function matchesDateFilter(" in html
    assert "function getDatePool(" in html
    assert "function isValidIsoDate(" in html
    assert "function formatMonthPillLabel(" in html
    assert "function isMonthChipPressed(" in html
    assert "has-city-selection" in html
    assert 'p.set("m"' in html
    assert "function setSelectedMonths(" in html
    assert 'state.months.join(",")' in html
    assert 'p.getAll("m").join(",")' in html
    assert 'rawMonths.split(",")' in html
    assert "meta.validMonths.has(" in html
    assert "_monthSet.has(" in html
    assert "依出發月份快篩（可複選）" in html
    assert re.search(r"\bstate\.month\b", html) is None
    assert 'p.set("df"' in html
    assert 'p.set("dt"' in html
    assert "口徑" not in html
    assert "裸價" not in html

    # 若環境具 Node.js，實跑抽出函式驗證月份複選狀態、文案與 Hash 邊界行為
    node_bin = shutil.which("node")
    if node_bin:
        m_set = re.search(r"function setSelectedMonths\([\s\S]*?\n    \}", html)
        m_fmt = re.search(r"function formatDateScopeLabel\([\s\S]*?\n    \}", html)
        m_match = re.search(r"function matchesDateFilter\([\s\S]*?\n    \}", html)
        m_press = re.search(r"function isMonthChipPressed\([\s\S]*?\n    \}", html)
        assert m_set and m_fmt and m_match and m_press
        js_check = "\n".join([
            'const VALID_MONTHS = new Set(["2026-12", "2027-01", "2027-03", "2027-05"]);',
            'const state = { months: [], dateFrom: "", dateTo: "" };',
            'let _monthSet = new Set();',
            m_set.group(0),
            m_fmt.group(0),
            m_match.group(0),
            m_press.group(0),
            'const eq = (a, b, msg) => { if (JSON.stringify(a) !== JSON.stringify(b)) throw new Error(msg + ": " + JSON.stringify(a) + " !== " + JSON.stringify(b)); };',
            'setSelectedMonths(["2027-05", "2027-01", "bad", "2027-01", ""]);',
            'eq(state.months, ["2027-01", "2027-05"], "dedupe+sort+whitelist");',
            'eq(formatDateScopeLabel(), "2027/1月・5月", "same-year label");',
            'eq(isMonthChipPressed(""), false, "all chip unpressed");',
            'eq(isMonthChipPressed("2027-01"), true, "selected chip pressed");',
            'eq(matchesDateFilter({ depart_date: "2027-01-15", depart_month: "2027-01" }), true, "match Jan");',
            'eq(matchesDateFilter({ depart_date: "2027-03-15", depart_month: "2027-03" }), false, "exclude Mar");',
            'setSelectedMonths(["2027-01", "2026-12", "2027-03"]);',
            'eq(formatDateScopeLabel(), "2026/12月・2027/1月・3月", "cross-year label");',
            'setSelectedMonths([]);',
            'eq(formatDateScopeLabel(), "", "empty label");',
            'eq(isMonthChipPressed(""), true, "all chip pressed");',
            'const p1 = new URLSearchParams("m=2027-01%2C2027-03");',
            'setSelectedMonths(p1.getAll("m").join(",").split(",").map((s) => s.trim()));',
            'eq(state.months, ["2027-01", "2027-03"], "encoded comma hash");',
            'const p2 = new URLSearchParams("m=2027-01&m=2027-05");',
            'setSelectedMonths(p2.getAll("m").join(",").split(",").map((s) => s.trim()));',
            'eq(state.months, ["2027-01", "2027-05"], "repeated m param");',
        ])
        proc = subprocess.run([node_bin, "-e", js_check], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f"Node multi-select check failed: {proc.stderr}"

    empty_res = evaluate_offers([], config=sample_config, calendar=cal, db=tmp_db)
    empty_html_path, _ = generate_reports(
        empty_res,
        reports_dir=sample_config.paths.reports_dir,
        long_weekends=[],
        config=sample_config,
        update_latest=False,
    )
    empty_html = empty_html_path.read_text(encoding="utf-8")
    assert 'id="date-filter-bar"' in empty_html
    assert '"offers":[]' in empty_html


def test_reporter_template_a_obsidian_palette_and_mobile_motion_details(
    sample_config: AppConfig,
    tmp_db: FlightDatabase,
) -> None:
    cal = HolidayCalendar(sample_config.holidays, years=[2026, 2027])
    offer = make_offer(airline_name="台灣虎航", carrier_type="lcc", price=5400, depart_time="10:30")
    res = evaluate_offers([offer], config=sample_config, calendar=cal, db=tmp_db)
    html_path, _ = generate_reports(
        res,
        reports_dir=sample_config.paths.reports_dir,
        long_weekends=[],
        config=sample_config,
        update_latest=False,
    )
    html = html_path.read_text(encoding="utf-8")
    # 範本 A：曜石溫炭單層輕毛玻璃、陶土紅警示、S 級專屬金價、行動版去模糊高不透明補償與捲動鎖定
    assert "--color-paper: oklch(12.5% 0.005 260);" in html
    assert "--panel-blur: blur(10px) saturate(1.12);" in html
    assert "--color-amber-ink: oklch(79% 0.115 26);" in html
    assert ".index-row.is-tier-s .row-price-num" in html
    assert ':root:not([data-theme="light"])' in html
    assert "body.sheet-locked {" in html
    assert "scrollbar-gutter: stable;" in html
    assert "env(safe-area-inset-bottom, 0px)" in html
    # DOM 持久化與動效升級（無 rowGlideIn 波浪位移、保留輕量換批淡入、回程微高亮、IME 搜尋防抖）
    assert "rowGlideIn" not in html
    assert "listBatchFade" in html
    assert "function getOrCreateAccordionPanel(" in html
    assert "function ensureFolioScaffold(" in html
    assert "function shimmerOnce(" in html
    assert "compositionstart" in html
    # 效能（折疊子列延遲渲染）、三顆比價鈕單排與桌機右側活頁獨立捲動
    assert 'data-hydrated="1"' in html
    assert "grid-template-columns: minmax(0, 1.32fr) minmax(0, 1.02fr) minmax(0, 0.84fr);" in html
    assert "max-height: calc(100dvh - 36px);" in html
    assert ".folio-returns:has(.ret-list)" in html
    assert "row_key:" in html
    assert "--panel-surface:" in html
    assert "content-visibility: auto;" in html
    assert "scheduleHashSync" in html
    assert "sameDateMap" in html
    assert "口徑" not in html
    assert "裸價" not in html



