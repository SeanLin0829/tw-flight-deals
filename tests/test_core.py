"""核心模組單元測試：假日防呆、航空公司分類、HTML 解析容錯、私人歷史低價、三層去噪與 Dusk Email。"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path

from src.airline_catalog import classify_airline
from src.analyzer import evaluate_offers
from src.calendar_utils import HolidayCalendar, translate_dest_holiday
from src.config_loader import load_config
from src.database import FlightDatabase
from src.fetcher import FlightOffer, GoogleFlightsFetcher, PriceInsights, parse_google_flights_html
from src.notifier import (
    build_email_message,
    parse_recipients,
    render_daily_digest_email_html,
    render_deal_email_html,
    select_city_floors_for_digest,
    select_top_deals_for_email,
)
from src.reporter import CITY_PHOTOS, classify_departure_slot, generate_reports


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_airline_classification() -> None:
    eva = classify_airline("長榮航空")
    assert eva.code == "BR"
    assert eva.carrier_type == "fsc"

    starlux = classify_airline("STARLUX Airlines")
    assert starlux.code == "JX"
    assert starlux.carrier_type == "fsc"

    peach = classify_airline("樂桃航空")
    assert peach.code == "MM"
    assert peach.carrier_type == "lcc"

    tiger = classify_airline("Tigerair Taiwan")
    assert tiger.code == "IT"
    assert tiger.carrier_type == "lcc"

    thai_lion = classify_airline("泰國獅航")
    assert thai_lion.code == "SL"
    assert thai_lion.carrier_type == "lcc"

    tway_zh = classify_airline("泰赫航空")
    assert tway_zh.code == "TW"
    assert tway_zh.carrier_type == "lcc"

    mix = classify_airline("長榮航空, 台灣虎航")
    assert mix.carrier_type == "lcc"
    assert "長榮航空" in mix.display_name and "台灣虎航" in mix.display_name


def test_holiday_detection_pseudo_holiday_guard_and_windows() -> None:
    config = load_config(PROJECT_ROOT / "config.yaml")
    cal = HolidayCalendar(config.holidays, years=[2026, 2027])

    # 1) 2027 台灣連假偵測
    lws = cal.find_tw_long_weekends(date(2026, 12, 11), date(2027, 3, 4))
    lw_names = [lw.name for lw in lws]
    assert "元旦連假" in lw_names
    assert "農曆春節連假" in lw_names
    assert "228連假" in lw_names

    # 2) 真 228 連假：2027-02-26 (週五) ~ 2027-03-02 (週二) -> 請 2 休 5，歸類 holiday
    info_228 = cal.classify_trip(date(2027, 2, 26), date(2027, 3, 2), "JP")
    assert info_228.trip_category == "holiday"
    assert "228" in info_228.holiday_label
    assert info_228.pto_days == 2

    # 3) 偽連假防呆：2026-12-28 (週一) ~ 2027-01-01 (週五) 僅沾到元旦 1 天、需請 4 天假，不得套用連假高門檻
    info_pseudo = cal.classify_trip(date(2026, 12, 28), date(2027, 1, 1), "JP")
    assert info_pseudo.pto_days == 4
    assert info_pseudo.trip_category == "weekday"

    # 4) 純平日行程：2027-01-11 (週一) ~ 2027-01-15 (週五) -> 請 5 天，含日本成人節
    info_wd = cal.classify_trip(date(2027, 1, 11), date(2027, 1, 15), "JP")
    assert info_wd.trip_category == "weekday"
    assert info_wd.pto_days == 5
    assert len(info_wd.dest_holidays) >= 1

    # 5) 一般週末行程：2027-01-15 (週五) ~ 2027-01-19 (週二) -> 請 3 天
    info_we = cal.classify_trip(date(2027, 1, 15), date(2027, 1, 19), "KR")
    assert info_we.trip_category == "weekend"
    assert info_we.pto_days == 3

    # 6) 預設設定停掃純平日後，所有產出的掃描窗口請假天數皆應 ≤ 3 天
    assert config.scanner.weekday_sample_days == []
    windows = cal.generate_search_windows(config, today=date(2026, 12, 4))
    assert len(windows) > 0
    for dep, ret in windows:
        info = cal.classify_trip(dep, ret, "JP")
        assert info.pto_days <= 3


def test_parse_google_flights_html_handles_best_other_and_missing_price() -> None:
    def _make_entry(airline: str, orig: str, dest: str, price: int | None):
        seg = [None] * 22
        seg[3] = orig
        seg[4] = "Origin Airport"
        seg[5] = "Dest Airport"
        seg[6] = dest
        seg[8] = [9, 30]
        seg[10] = [13, 45]
        seg[11] = 195
        seg[17] = "A321"
        seg[20] = [2027, 1, 12]
        seg[21] = [2027, 1, 16]
        flight_block = [None] * 23
        flight_block[0] = "single"
        flight_block[1] = [airline]
        flight_block[2] = [seg]
        price_block = [[None, price]] if price is not None else [[]]
        return [flight_block, price_block]

    payload = [None] * 8
    payload[2] = [[_make_entry("樂桃航空", "TPE", "NRT", 7200)]]
    payload[3] = [[
        _make_entry("樂桃航空", "TPE", "NRT", 9800),
        _make_entry("星宇航空", "TPE", "NRT", 11800),
        _make_entry("易斯達航空", "TPE", "NRT", None),
    ]]
    html = f'<html><script class="ds:1">AF_initDataCallback({{key:"ds:1", data:{json.dumps(payload)}, sideChannel:{{}}}});</script></html>'

    offers = parse_google_flights_html(
        html,
        origin="TPE",
        dest="NRT",
        dest_city_code="TYO",
        dest_city_name="東京",
        dest_country="JP",
        depart_date=date(2027, 1, 12),
        return_date=date(2027, 1, 16),
        currency="TWD",
        booking_url="https://www.google.com/travel/flights",
        max_stops=0,
    )
    assert len(offers) == 2
    assert offers[0].airline_name == "樂桃航空"
    assert offers[0].price == 7200
    assert offers[0].is_best is True
    assert offers[1].airline_name == "星宇航空"
    assert offers[1].price == 11800


def test_threshold_s_tier_dedup_and_reporting(tmp_path: Path) -> None:
    config = load_config(PROJECT_ROOT / "config.yaml")
    cal = HolidayCalendar(config.holidays, years=[2026, 2027])
    db = FlightDatabase(tmp_path / "test.db")

    now = datetime(2026, 12, 4, 20, 0, 0)
    offers = [
        # 東京 228 連假 (請 2 休 5): 廉航門檻 12,500 -> 8,800 (低於門檻 29.6% => S 級必搶)
        FlightOffer(
            origin="TPE",
            dest="NRT",
            dest_city_code="TYO",
            dest_city_name="東京",
            dest_country="JP",
            depart_date=date(2027, 2, 26),
            return_date=date(2027, 3, 2),
            airline_code="MM",
            airline_name="樂桃航空",
            airline_raw="樂桃航空",
            carrier_type="lcc",
            price=8800,
            currency="TWD",
            depart_time="09:00",
            arrival_time="13:15",
            duration_minutes=195,
            stops=0,
            is_best=True,
            booking_url="https://www.google.com/travel/flights",
        ),
        # 東京 純平日 (請 5 天): 傳航門檻 12,000 -> 15,000 不應觸發
        FlightOffer(
            origin="TSA",
            dest="HND",
            dest_city_code="TYO",
            dest_city_name="東京",
            dest_country="JP",
            depart_date=date(2027, 1, 11),
            return_date=date(2027, 1, 15),
            airline_code="JX",
            airline_name="星宇航空",
            airline_raw="星宇航空",
            carrier_type="fsc",
            price=15000,
            currency="TWD",
            depart_time="10:00",
            arrival_time="14:00",
            duration_minutes=180,
            stops=0,
            is_best=False,
            booking_url="https://www.google.com/travel/flights",
        ),
    ]

    res1 = evaluate_offers(offers, config=config, calendar=cal, db=db, now=now)
    assert len(res1.all_deals) == 1
    assert len(res1.deals_to_notify) == 1
    deal = res1.deals_to_notify[0]
    assert deal.calendar_info.trip_category == "holiday"
    assert deal.tier == "S"
    assert deal.effective_price == 8800 + config.general.lcc_baggage_estimate_twd

    # 標記已通知後，即使過了 96 小時（預設不盲目重寄），同價仍應跳過
    db.mark_notified(
        deal_key=deal.deal_key,
        price=deal.offer.price,
        origin=deal.offer.origin,
        dest=deal.offer.dest,
        depart_date=deal.offer.depart_date.isoformat(),
        return_date=deal.offer.return_date.isoformat(),
        airline_name=deal.offer.airline_name,
        notified_at=now,
    )
    res2 = evaluate_offers(offers, config=config, calendar=cal, db=db, now=now + timedelta(hours=96))
    assert len(res2.all_deals) == 1
    assert len(res2.deals_to_notify) == 0

    # 若價格再降 600 元（>= 500 元門檻），立刻重新通知
    cheaper_offer = FlightOffer(**{**offers[0].__dict__, "price": 8200})
    res3 = evaluate_offers([cheaper_offer], config=config, calendar=cal, db=db, now=now + timedelta(hours=100))
    assert len(res3.deals_to_notify) == 1
    assert "再降價" in res3.deals_to_notify[0].notify_reason

    # 驗證報表與新版 Dusk Email HTML 產出無誤
    html_path, csv_path = generate_reports(
        res1,
        reports_dir=tmp_path / "reports",
        long_weekends=cal.find_tw_long_weekends(date(2026, 12, 11), date(2027, 3, 4)),
        config=config,
    )
    assert html_path.exists() and csv_path.exists()
    assert "樂桃航空" in html_path.read_text(encoding="utf-8")
    assert "樂桃航空" in csv_path.read_text(encoding="utf-8-sig")

    email_html = render_deal_email_html(
        res3.deals_to_notify,
        baggage_fee=config.general.lcc_baggage_estimate_twd,
        history_days=res3.history_days_accumulated,
        total_snapshots=res3.total_snapshots_in_db,
    )
    assert "再降價" in email_html
    assert "10,400" in email_html  # 8,200 + 2,200 行李實付價
    assert "#1B1D24" in email_html
    assert "發現" not in email_html


def test_private_history_cold_start_90d_low_and_single_day_plunge(tmp_path: Path) -> None:
    config = load_config(PROJECT_ROOT / "config.yaml")
    cal = HolidayCalendar(config.holidays, years=[2026, 2027])
    db = FlightDatabase(tmp_path / "hist.db")

    base_time = datetime(2026, 12, 1, 9, 0, 0)
    # 寫入前 6 天（未滿 7 天冷啟動門檻）的歷史快照：大阪週末傳航約 14,500~16,000
    for day_offset in range(6):
        ts = base_time + timedelta(days=day_offset)
        for p in (14500, 15200, 16000):
            db.record_snapshot(
                origin="TPE",
                dest="KIX",
                dest_city_code="KIX",
                depart_date="2027-01-15",
                return_date="2027-01-19",
                airline_name="長榮航空",
                carrier_type="fsc",
                trip_category="weekend",
                price=p,
                currency="TWD",
                scanned_at=ts,
            )

    offer_day6 = FlightOffer(
        origin="TPE",
        dest="KIX",
        dest_city_code="KIX",
        dest_city_name="大阪",
        dest_country="JP",
        depart_date=date(2027, 1, 15),
        return_date=date(2027, 1, 19),
        airline_code="BR",
        airline_name="長榮航空",
        airline_raw="長榮航空",
        carrier_type="fsc",
        price=13800,
        currency="TWD",
        depart_time="08:30",
        arrival_time="12:00",
        duration_minutes=150,
        stops=0,
        is_best=True,
        booking_url="https://www.google.com/travel/flights",
    )

    # 第 6 天已有 6 個不重複掃描日 -> 尚未達 7 天，不應觸發 90 天歷史新低
    res_cold = evaluate_offers(
        [offer_day6],
        config=config,
        calendar=cal,
        db=db,
        now=base_time + timedelta(days=6),
    )
    assert res_cold.evaluated_offers[0].distinct_scan_days == 6
    assert res_cold.evaluated_offers[0].is_historical_low_90d is False

    # 回歸測試：天價機票跳水（例如沖繩傳航連假門檻 12,500，從 19,697 跌到 16,151）仍高於價格天花板，絕對不可觸發特價或寄信
    db.record_snapshot(
        origin="TPE",
        dest="OKA",
        dest_city_code="OKA",
        depart_date="2026-12-25",
        return_date="2026-12-28",
        airline_name="長榮航空",
        carrier_type="fsc",
        trip_category="holiday",
        price=19697,
        currency="TWD",
        scanned_at=base_time + timedelta(days=7),
    )
    overpriced_plunge = FlightOffer(
        origin="TPE",
        dest="OKA",
        dest_city_code="OKA",
        dest_city_name="沖繩",
        dest_country="JP",
        depart_date=date(2026, 12, 25),
        return_date=date(2026, 12, 28),
        airline_code="BR",
        airline_name="長榮航空",
        airline_raw="長榮航空",
        carrier_type="fsc",
        price=16151,
        currency="TWD",
        depart_time="06:45",
        arrival_time="09:15",
        duration_minutes=90,
        stops=0,
        is_best=False,
        booking_url="https://www.google.com/travel/flights",
    )
    res_over = evaluate_offers(
        [overpriced_plunge],
        config=config,
        calendar=cal,
        db=db,
        now=base_time + timedelta(days=8),
    )
    assert res_over.evaluated_offers[0].is_deal is False
    assert res_over.evaluated_offers[0].tier == "none"
    assert res_over.evaluated_offers[0].should_notify is False

    # 第 7 天（此時 DB 已累計 7 個不重複掃描日）出現破 90 天新低且單日跳水 2,600 元（-18.8%，且低於門檻 13,500）
    offer_plunge = FlightOffer(**{**offer_day6.__dict__, "price": 11200})
    res_warm = evaluate_offers(
        [offer_plunge],
        config=config,
        calendar=cal,
        db=db,
        now=base_time + timedelta(days=7),
    )
    ev = res_warm.evaluated_offers[0]
    assert ev.distinct_scan_days == 7
    assert ev.is_historical_low_90d is True
    assert ev.is_single_day_plunge is True
    assert ev.single_day_drop_twd == 2600
    assert ev.tier == "S"
    assert ev.should_notify is True
    assert any("90 天新低" in t for t in ev.highlight_tags)


def test_dest_holiday_translation_and_time_slots() -> None:
    assert translate_dest_holiday("기독탄신일", "KR") == "韓國聖誕節"
    assert translate_dest_holiday("설날", "KR") == "韓國春節"
    assert translate_dest_holiday("추석", "KR") == "韓國秋夕(中秋)"
    assert translate_dest_holiday("元日", "JP") == "日本新年"
    assert translate_dest_holiday("成人の日", "JP") == "日本成人節"

    assert classify_departure_slot("02:50") == ("red_eye", "紅眼", True)
    assert classify_departure_slot("09:15") == ("morning", "早去", False)
    assert classify_departure_slot("14:30") == ("afternoon", "午去", False)
    assert classify_departure_slot("19:45") == ("evening", "晚去", False)


def test_email_top_deals_pto_cap_daily_digest_and_report_features(tmp_path: Path) -> None:
    config = load_config(PROJECT_ROOT / "config.yaml")
    cal = HolidayCalendar(config.holidays, years=[2026, 2027])
    db = FlightDatabase(tmp_path / "cap.db")

    # 建構 6 筆週末東京必搶（請 3 休 5）+ 3 筆週末沖繩必搶 + 2 筆純平日（請 5 天，必須被寄信攔截）
    offers: list[FlightOffer] = []
    for i in range(6):
        offers.append(
            FlightOffer(
                origin="TPE",
                dest="NRT",
                dest_city_code="TYO",
                dest_city_name="東京",
                dest_country="JP",
                depart_date=date(2027, 1, 15),
                return_date=date(2027, 1, 19),
                airline_code="MM",
                airline_name=f"樂桃航空-{i}",
                airline_raw="樂桃航空",
                carrier_type="lcc",
                price=5800 + i * 100,
                currency="TWD",
                depart_time="02:30" if i == 0 else "10:00",
                arrival_time="06:40",
                duration_minutes=190,
                stops=0,
                is_best=True,
                booking_url="https://www.google.com/travel/flights",
            )
        )
    for i in range(3):
        offers.append(
            FlightOffer(
                origin="TPE",
                dest="OKA",
                dest_city_code="OKA",
                dest_city_name="沖繩",
                dest_country="JP",
                depart_date=date(2027, 1, 15),
                return_date=date(2027, 1, 19),
                airline_code="IT",
                airline_name=f"台灣虎航-{i}",
                airline_raw="台灣虎航",
                carrier_type="lcc",
                price=4200 + i * 100,
                currency="TWD",
                depart_time="10:20",
                arrival_time="12:40",
                duration_minutes=80,
                stops=0,
                is_best=False,
                booking_url="https://www.google.com/travel/flights",
            )
        )
    # 純平日請 5 天（不應通過請假 ≤ 3 天寄信漏斗）
    offers.append(
        FlightOffer(
            origin="TPE",
            dest="OKA",
            dest_city_code="OKA",
            dest_city_name="沖繩",
            dest_country="JP",
            depart_date=date(2027, 1, 11),
            return_date=date(2027, 1, 15),
            airline_code="IT",
            airline_name="台灣虎航-平日",
            airline_raw="台灣虎航",
            carrier_type="lcc",
            price=3500,
            currency="TWD",
            depart_time="18:20",
            arrival_time="20:40",
            duration_minutes=80,
            stops=0,
            is_best=True,
            booking_url="https://www.google.com/travel/flights",
        )
    )

    res = evaluate_offers(offers, config=config, calendar=cal, db=db)
    # 確認請 5 天的純平日被攔截，不會進入 deals_to_notify
    assert all(d.calendar_info.pto_days <= 3 for d in res.deals_to_notify)

    # 測試每城 1 筆、總上限 5 筆
    featured = select_top_deals_for_email(res.deals_to_notify, max_total=5, max_per_city=1, max_pto_days=3)
    assert len(featured) == 2  # 東京 1 筆 + 沖繩 1 筆
    assert {d.offer.dest_city_code for d in featured} == {"TYO", "OKA"}

    html_mail = render_deal_email_html(featured, baggage_fee=2200, max_pto_days=3)
    assert "本日必搶精選 Top 2" in html_mail
    assert "reports/latest.html" in html_mail
    assert "請假 ≤ 3 天" in html_mail
    assert "skyscanner.com.tw/transport/flights/" in html_mail
    assert "tw.trip.com/flights/showfarefirst" in html_mail

    # 測試無新神票時的簡短日報
    floors = select_city_floors_for_digest(res.evaluated_offers, max_pto_days=3)
    assert len(floors) == 2
    digest_html = render_daily_digest_email_html(floors, baggage_fee=2200, max_pto_days=3, history_days=1, total_snapshots=10)
    assert "今日票價日報｜暫無新破盤神票" in digest_html
    assert "沖繩" in digest_html and "東京" in digest_html
    assert "skyscanner.com.tw/transport/flights/" in digest_html
    assert "tw.trip.com/flights/showfarefirst" in digest_html

    # 驗證 Dusk 互動報表關鍵元件與比價連結皆完整存在
    html_path, _ = generate_reports(
        res,
        reports_dir=tmp_path / "reports",
        long_weekends=cal.find_tw_long_weekends(date(2026, 12, 11), date(2027, 3, 4)),
        config=config,
    )
    content = html_path.read_text(encoding="utf-8")
    assert "btn-baggage" in content
    assert "btn-no-redeye" in content
    assert "btn-starred-only" in content
    assert "threshold-drawer" in content
    assert "chip-inv" in content
    assert "btn-group-dates" in content
    assert "hero-grid" in content
    assert "私人歷史庫已累積" in content
    assert "skyscanner_url" in content
    assert "tripcom_url" in content
    assert "skyscanner.com.tw/transport/flights/" in content
    assert "tw.trip.com/flights/showfarefirst" in content
    assert "gsap.min.js" in content
    assert "ScrollTrigger.min.js" in content
    assert "gsap.matchMedia()" in content
    assert "prefers-reduced-motion: reduce" in content
    assert "scroll-progress" in content
    assert "back-to-top" in content
    assert "flight-explorer" in content
    assert "scrollToWellOnMobile" in content

    # 驗證多位收件人解析與 MIME 附件組裝（mixed + alternative + base64 HTML 報表附件）
    assert parse_recipients("a@example.com, b@example.com; c@example.com, a@example.com") == [
        "a@example.com",
        "b@example.com",
        "c@example.com",
    ]
    msg = build_email_message(
        sender="a@example.com",
        recipient="b@example.com, c@example.com",
        subject="測試附檔",
        plain_body="plain",
        html_body="<p>body</p>",
        attachment_path=html_path,
        attachment_name="tw_flight_deals_test.html",
    )
    assert msg["To"] == "b@example.com, c@example.com"
    assert msg.get_content_type() == "multipart/mixed"
    parts = msg.get_payload()
    assert len(parts) == 2
    assert parts[0].get_content_type() == "multipart/alternative"
    assert parts[1].get_filename() == "tw_flight_deals_test.html"
    decoded = parts[1].get_payload(decode=True).decode("utf-8")
    assert "台北飛日韓泰越特價機票" in decoded


def test_th_vn_holidays_and_translation() -> None:
    cfg = load_config(PROJECT_ROOT / "config.yaml")
    cal = HolidayCalendar(cfg.holidays, years=[2026, 2027])

    assert translate_dest_holiday("Songkran Festival", "TH") == "泰國潑水節"
    assert translate_dest_holiday("Songkran Festival (in lieu)", "TH") == "泰國潑水節補假"
    assert translate_dest_holiday("Lunar New Year", "VN") == "越南春節初一"
    assert translate_dest_holiday("Hung Kings' Commemoration Day (observed)", "VN") == "越南雄王祭祖日補假"

    th_trip = cal.classify_trip(date(2027, 4, 12), date(2027, 4, 16), "TH")
    assert any("泰國潑水節" in h for h in th_trip.dest_holidays)

    vn_trip = cal.classify_trip(date(2027, 2, 5), date(2027, 2, 9), "VN")
    assert any("越南春節" in h for h in vn_trip.dest_holidays)


def test_th_vn_and_jta_airline_classification() -> None:
    assert classify_airline("JTA").carrier_type == "fsc"
    assert classify_airline("JTA").code == "JL"
    assert classify_airline("THAI").code == "TG"
    assert classify_airline("THAI").carrier_type == "fsc"
    assert classify_airline("泰國國際航空").code == "TG"
    assert classify_airline("泰國國際航空").carrier_type == "fsc"
    assert classify_airline("泰航").code == "TG"
    assert classify_airline("Thai Lion Air").code == "SL"
    assert classify_airline("Thai Lion Air").carrier_type == "lcc"
    assert classify_airline("Thai Vietjet Air").code == "VZ"
    assert classify_airline("Thai Vietjet Air").carrier_type == "lcc"
    assert classify_airline("Thai VietJetAir").code == "VZ"
    assert classify_airline("VietJet Air").code == "VJ"
    assert classify_airline("VietJet Air").carrier_type == "lcc"
    assert classify_airline("VietJetAir").code == "VJ"
    assert classify_airline("Bamboo Airways").carrier_type == "fsc"
    assert classify_airline("Bangkok Airways").carrier_type == "fsc"
    assert classify_airline("Vietravel Airlines").carrier_type == "lcc"
    assert classify_airline("華信航空").carrier_type == "fsc"
    assert classify_airline("立榮航空").carrier_type == "fsc"
    assert classify_airline("UNI Airways").code == "B7"
    assert classify_airline("UNI Airways").carrier_type == "fsc"


def test_fetcher_rotates_session_every_n_requests(monkeypatch) -> None:
    import src.fetcher as fetcher_mod

    cfg = load_config(PROJECT_ROOT / "config.yaml")
    default_fetcher = GoogleFlightsFetcher(cfg, warmup_session=False)
    assert default_fetcher._session_rotate_every == 200

    created: list[dict] = []

    class FakeResp:
        status_code = 200
        text = "<html></html>"

    class FakeClient:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.closed = False
            created.append({"client": self, "profile": (kwargs.get("impersonate"), kwargs.get("impersonate_os"))})

        def get(self, url, params=None, headers=None):
            return FakeResp()

        def close(self):
            self.closed = True

    class FakeQuery:
        def params(self):
            return {"q": "test"}

    monkeypatch.setattr(fetcher_mod, "_PRIMP_CLIENT_CLS", FakeClient)

    # 1) N=3：第 1~3 筆共重用 Client #1；第 4 筆才關閉舊 Client、重建 Client #2 並切換指紋
    fetcher = GoogleFlightsFetcher(cfg, warmup_session=False, session_rotate_every=3)
    for _ in range(3):
        fetcher._default_fetch_html(FakeQuery())
    assert len(created) == 1
    assert fetcher._client_epoch == 0
    assert not created[0]["client"].closed

    fetcher._default_fetch_html(FakeQuery())
    assert len(created) == 2
    assert fetcher._client_epoch == 1
    assert created[0]["client"].closed
    assert created[1]["profile"] != created[0]["profile"]

    # 2) _invalidate_all_clients() 會歸零計數，使重建後需再滿 3 筆才輪換
    fetcher._invalidate_all_clients()
    assert fetcher._requests_since_rotate == 0
    for _ in range(3):
        fetcher._default_fetch_html(FakeQuery())
    assert len(created) == 3  # 僅為 invalidate 後建的 Client #3，尚未再次觸發輪換

    # 3) 邊界 N=1：第 1 筆不應誤觸輪換，第 2 筆才輪換
    created.clear()
    f1 = GoogleFlightsFetcher(cfg, warmup_session=False, session_rotate_every=1)
    f1._default_fetch_html(FakeQuery())
    assert f1._client_epoch == 0 and len(created) == 1
    f1._default_fetch_html(FakeQuery())
    assert f1._client_epoch == 1 and len(created) == 2 and created[0]["client"].closed


def test_report_includes_th_vn_country_payload_and_photos(tmp_path: Path) -> None:
    cfg = load_config(PROJECT_ROOT / "config.yaml")
    for city in ("曼谷", "胡志明市", "河內"):
        assert city in CITY_PHOTOS and CITY_PHOTOS[city]["url"].startswith("https://")

    cal = HolidayCalendar(cfg.holidays, years=[2026, 2027])
    db = FlightDatabase(tmp_path / "test.db")
    offers = [
        FlightOffer(
            origin="TPE",
            dest="BKK",
            dest_city_code="BKK",
            dest_city_name="曼谷",
            dest_country="TH",
            depart_date=date(2027, 1, 14),
            return_date=date(2027, 1, 18),
            airline_code="JX",
            airline_name="星宇航空",
            airline_raw="STARLUX Airlines",
            carrier_type="fsc",
            price=8800,
            currency="TWD",
            depart_time="10:30",
            arrival_time="13:20",
            duration_minutes=230,
            stops=0,
            is_best=True,
            booking_url="https://www.google.com/travel/flights?tfs=mockbkk",
        ),
        FlightOffer(
            origin="TPE",
            dest="SGN",
            dest_city_code="SGN",
            dest_city_name="胡志明市",
            dest_country="VN",
            depart_date=date(2027, 1, 14),
            return_date=date(2027, 1, 18),
            airline_code="VJ",
            airline_name="越捷航空",
            airline_raw="VietJet Air",
            carrier_type="lcc",
            price=4200,
            currency="TWD",
            depart_time="09:15",
            arrival_time="11:45",
            duration_minutes=210,
            stops=0,
            is_best=True,
            booking_url="https://www.google.com/travel/flights?tfs=mocksgn",
            baggage_multiplier=1.0,
        ),
    ]
    analysis = evaluate_offers(offers, config=cfg, calendar=cal, db=db, record_to_db=False)
    html_path, _ = generate_reports(
        analysis,
        reports_dir=tmp_path / "reports",
        long_weekends=[],
        config=cfg,
        update_latest=False,
    )
    html = html_path.read_text(encoding="utf-8")
    assert 'id="country-tabs"' in html
    assert 'id="strip-prev"' in html
    assert 'id="strip-next"' in html

    marker = '<script id="flight-data" type="application/json">'
    start = html.index(marker) + len(marker)
    end = html.index("</script>", start)
    payload = json.loads(html[start:end])
    countries = {t[11] for t in payload["trips"]}
    assert countries == {"TH", "VN"}


def test_google_62d_high_demotes_s_tier_to_a(tmp_path: Path) -> None:
    cfg = load_config(PROJECT_ROOT / "config.yaml")
    cal = HolidayCalendar(cfg.holidays, years=[2026, 2027])
    db = FlightDatabase(tmp_path / "high_guard.db")

    # 兩筆皆為胡志明市傳航、元旦連假（門檻 11,500）、早班 07:45、裸價 8,200（低於門檻 28.7% -> 原本必拿 S 級）
    high_offer = FlightOffer(
        origin="TPE",
        dest="SGN",
        dest_city_code="SGN",
        dest_city_name="胡志明市",
        dest_country="VN",
        depart_date=date(2027, 1, 2),
        return_date=date(2027, 1, 5),
        airline_code="VN",
        airline_name="越南航空",
        airline_raw="Vietnam Airlines",
        carrier_type="fsc",
        price=8200,
        currency="TWD",
        depart_time="07:45",
        arrival_time="10:25",
        duration_minutes=220,
        stops=0,
        is_best=True,
        booking_url="https://www.google.com/travel/flights?tfs=mockhigh",
        price_insights=PriceInsights(
            price_level=2,
            current_low=8200,
            typical_price=8500,
            range_low=7200,
            range_high=9200,
            hist_62d_min=6500,
            hist_62d_median=7600,
            hist_62d_max=8300,
            hist_62d_points=60,
        ),
    )
    # 加上同檔期廉航裸價 8,000（含行李 10,200），讓傳航 8,200 同時滿足「傳航含行李倒贏 2,000」，
    # 驗證高檔護欄連帶擋掉 is_strong_signal / deals_to_notify 穿透
    lcc_offer = FlightOffer(
        origin="TPE",
        dest="SGN",
        dest_city_code="SGN",
        dest_city_name="胡志明市",
        dest_country="VN",
        depart_date=date(2027, 1, 2),
        return_date=date(2027, 1, 5),
        airline_code="VJ",
        airline_name="越捷航空",
        airline_raw="VietJet Air",
        carrier_type="lcc",
        price=8000,
        currency="TWD",
        depart_time="09:00",
        arrival_time="11:30",
        duration_minutes=210,
        stops=0,
        is_best=False,
        booking_url="https://www.google.com/travel/flights?tfs=mocklcc",
        baggage_multiplier=1.0,
    )
    normal_offer = FlightOffer(
        origin="TPE",
        dest="SGN",
        dest_city_code="SGN",
        dest_city_name="胡志明市",
        dest_country="VN",
        depart_date=date(2027, 1, 2),
        return_date=date(2027, 1, 5),
        airline_code="BR",
        airline_name="長榮航空",
        airline_raw="EVA Air",
        carrier_type="fsc",
        price=8200,
        currency="TWD",
        depart_time="08:00",
        arrival_time="10:40",
        duration_minutes=220,
        stops=0,
        is_best=True,
        booking_url="https://www.google.com/travel/flights?tfs=mocknorm",
        price_insights=PriceInsights(
            price_level=2,
            current_low=8000,
            typical_price=8800,
            range_low=7500,
            range_high=10500,
            hist_62d_min=7000,
            hist_62d_median=8600,
            hist_62d_max=10800,
            hist_62d_points=60,
        ),
    )

    result = evaluate_offers([high_offer, lcc_offer, normal_offer], config=cfg, calendar=cal, db=db, record_to_db=False)
    by_air = {e.offer.airline_name: e for e in result.evaluated_offers}

    vn = by_air["越南航空"]
    assert "近 62 天高檔" in vn.google_insight_note
    assert vn.fsc_inversion_diff == 2000
    assert vn.tier == "A"
    assert vn.tier_bare == "A"
    assert "S 級必搶" not in vn.highlight_tags
    assert vn.is_strong_signal is False
    assert vn.should_notify is False

    br = by_air["長榮航空"]
    assert "近 62 天高檔" not in br.google_insight_note
    assert br.tier == "S"
    assert br.tier_bare == "S"
    assert br.is_strong_signal is True
    assert br.should_notify is True
    assert [d.offer.airline_name for d in result.deals_to_notify] == ["長榮航空"]
