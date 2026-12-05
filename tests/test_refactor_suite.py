"""重構回歸測試與端對端整合測試：涵蓋 P0/P1 Bug 修復、爬蟲熔斷、分池演算法、安全跳脫與雲端管線。"""

from __future__ import annotations

import json
import logging
import sqlite3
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
    assert _parse_time_tuple([None, 30]) == "--:--"
    assert _parse_time_tuple([25, 0]) == "--:--"
    assert is_redeye_departure("--:--") is False
    assert classify_departure_slot("--:--") == ("unknown", "", False)

    # 同一家航空同時有 02:25 紅眼 ($6,000)、09:00 早去 ($7,800)、18:30 晚去 ($7,200)
    payload = [None] * 8
    payload[2] = [[
        _make_gf_entry("樂桃航空", 6000, [2, 25]),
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
    assert 'id="mobile-sort"' in html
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
    assert calls["n"] == 2  # 最多輕量重試 1 次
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

