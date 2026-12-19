"""Google Flights 第二步真實回程航班解析、管線補抓與報表動態切換測試（全離線 Mock）。"""

from __future__ import annotations

import base64
import json
import re
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pytest

from src.analyzer import AnalysisResult, evaluate_offers
from src.calendar_utils import HolidayCalendar
from src.clock import TAIPEI_TZ
from src.config_loader import AppConfig
from src.database import FlightDatabase
from src.fetcher import (
    BlockedPageError,
    FlightOffer,
    GoogleFlightsFetcher,
    ReturnFlightOption,
    build_return_flights_query,
    parse_google_flights_html,
    parse_google_return_flights_html,
)
from src.pipeline import (
    FetchBatchResult,
    _deserialize_offer,
    _serialize_offer,
    enrich_analysis_return_options,
    finalize_scan_pipeline,
)
from src.reporter import generate_reports
from tests.conftest import make_offer


def _make_seg(
    origin: str,
    dest: str,
    dep_hm: list[int | None],
    arr_hm: list[int | None],
    duration: int,
    dep_ymd: list[int],
    arr_ymd: list[int],
    carrier: str | None = None,
    flight_num: str | None = None,
    airline_raw: str = "日本航空",
) -> list[Any]:
    seg: list[Any] = [None] * 23
    seg[3] = origin
    seg[6] = dest
    seg[8] = dep_hm
    seg[10] = arr_hm
    seg[11] = duration
    seg[20] = dep_ymd
    seg[21] = arr_ymd
    seg[22] = [carrier, flight_num, None, airline_raw] if (carrier is not None or flight_num is not None) else None
    return seg


def _make_flight_entry(
    *,
    airline_raw: str,
    carrier: str | None,
    price: int,
    segments: list[list[Any]],
) -> list[Any]:
    return [
        [carrier or "", [airline_raw], segments],
        [[None, price], "FAKE_TOKEN"],
    ]


def _wrap_ds1_html(best_entries: list[Any], other_entries: list[Any] | None = None) -> str:
    payload: list[Any] = [None, None, [best_entries] if best_entries else None, [other_entries] if other_entries else None]
    data_json = json.dumps(payload, ensure_ascii=False)
    return (
        '<html><body><script class="ds:1">'
        f"AF_initDataCallback({{key: 'ds:1', hash: '2', data:{data_json}, sideChannel: {{}}}});"
        "</script></body></html>"
    )


def test_step1_extracts_outbound_segments_including_alphanumeric_carrier() -> None:
    seg_7c = _make_seg("TPE", "ICN", [10, 40], [14, 5], 145, [2027, 2, 27], [2027, 2, 27], "7C", "2602", "濟州航空")
    seg_missing = _make_seg("TPE", "ICN", [13, 15], [16, 40], 145, [2027, 2, 27], [2027, 2, 27], None, None, "大韓航空")
    html = _wrap_ds1_html(
        [
            _make_flight_entry(airline_raw="濟州航空", carrier="7C", price=5200, segments=[seg_7c]),
            _make_flight_entry(airline_raw="大韓航空", carrier="KE", price=7900, segments=[seg_missing]),
        ]
    )

    offers = parse_google_flights_html(
        html,
        origin="TPE",
        dest="ICN",
        dest_city_code="SEL",
        dest_city_name="首爾",
        dest_country="KR",
        depart_date=date(2027, 2, 27),
        return_date=date(2027, 3, 2),
        currency="TWD",
        booking_url="https://www.google.com/travel/flights?tfs=TEST",
    )
    by_air = {o.airline_name: o for o in offers}
    assert by_air["濟州航空"].outbound_segments == (("TPE", "2027-02-27", "ICN", "7C", "2602"),)
    assert by_air["大韓航空"].outbound_segments == ()


def test_build_return_flights_query_produces_valid_tfs_with_selected_leg() -> None:
    q = build_return_flights_query(
        origin="TPE",
        dest="KIX",
        depart_date=date(2027, 1, 8),
        return_date=date(2027, 1, 12),
        outbound_segments=(("TPE", "2027-01-08", "KIX", "JL", "814"),),
    )
    params = q.params()
    assert params["hl"] == "zh-TW"
    assert params["curr"] == "TWD"
    assert "tfs=" in q.url()

    padded = params["tfs"] + "=" * (-len(params["tfs"]) % 4)
    raw_pb = base64.urlsafe_b64decode(padded)
    assert b"2027-01-08" in raw_pb
    assert b"JL" in raw_pb
    assert b"814" in raw_pb


def test_parse_return_html_diverse_slots_next_day_delta_and_dedup() -> None:
    # 各時段共 7 筆＋1 筆重複較貴＋1 筆低於地板價＋1 筆轉機應被濾除
    best = [
        _make_flight_entry(
            airline_raw="捷星日本航空",
            carrier="GK",
            price=8100,
            segments=[_make_seg("KIX", "TPE", [7, 15], [9, 45], 210, [2027, 1, 12], [2027, 1, 12], "GK", "51", "捷星日本航空")],
        ),
        _make_flight_entry(
            airline_raw="捷星日本航空",
            carrier="GK",
            price=8900,  # 與上方 GK51 07:15 重複但較貴，應被去重
            segments=[_make_seg("KIX", "TPE", [7, 15], [9, 45], 210, [2027, 1, 12], [2027, 1, 12], "GK", "51", "捷星日本航空")],
        ),
        _make_flight_entry(
            airline_raw="樂桃航空",
            carrier="MM",
            price=7700,  # 比 base_price=7757 便宜 57（負差額），應成為基準選項
            segments=[_make_seg("KIX", "TPE", [12, 0], [14, 15], 195, [2027, 1, 12], [2027, 1, 12], "MM", "23", "樂桃航空")],
        ),
    ]
    other = [
        _make_flight_entry(
            airline_raw="捷星日本航空",
            carrier="GK",
            price=8500,
            segments=[_make_seg("KIX", "TPE", [17, 40], [20, 5], 205, [2027, 1, 12], [2027, 1, 12], "GK", "55", "捷星日本航空")],
        ),
        _make_flight_entry(
            airline_raw="捷星日本航空",
            carrier="GK",
            price=8300,  # 跨日紅眼 +1
            segments=[_make_seg("KIX", "TPE", [23, 10], [1, 30], 200, [2027, 1, 12], [2027, 1, 13], "GK", "57", "捷星日本航空")],
        ),
        _make_flight_entry(
            airline_raw="日本航空",
            carrier="JL",
            price=9500,
            segments=[_make_seg("KIX", "TPE", [9, 10], [11, 30], 200, [2027, 1, 12], [2027, 1, 12], "JL", "815", "日本航空")],
        ),
        _make_flight_entry(
            airline_raw="異常低價",
            carrier="XX",
            price=1200,  # < 2800 地板價，應過濾
            segments=[_make_seg("KIX", "TPE", [15, 0], [17, 15], 195, [2027, 1, 12], [2027, 1, 12], "XX", "99", "異常低價")],
        ),
        _make_flight_entry(
            airline_raw="轉機航空",
            carrier="CX",
            price=7000,  # 2 段轉機，max_stops=0 應過濾
            segments=[
                _make_seg("KIX", "HKG", [10, 0], [13, 0], 240, [2027, 1, 12], [2027, 1, 12], "CX", "503", "國泰航空"),
                _make_seg("HKG", "TPE", [14, 30], [16, 20], 110, [2027, 1, 12], [2027, 1, 12], "CX", "466", "國泰航空"),
            ],
        ),
    ]
    html = _wrap_ds1_html(best, other)
    opts = parse_google_return_flights_html(html, base_price=7757, currency="TWD", max_stops=0, max_options=4)

    assert len(opts) == 4
    # 必須依 depart_time 排序，且涵蓋早/午/晚/深夜四個 bucket
    assert [o.depart_time for o in opts] == ["07:15", "12:00", "17:40", "23:10"]
    assert [o.flight_no for o in opts] == ["GK51", "MM23", "GK55", "GK57"]
    assert opts[1].price_delta == -57
    assert opts[1].is_base is True
    assert sum(1 for o in opts if o.is_base) == 1
    assert opts[3].next_day is True
    assert opts[0].next_day is False


def test_parse_return_html_blocked_and_transient_and_id_dedup() -> None:
    blocked_html = "<html><body>Before you continue to Google / sorry</body></html>"
    assert parse_google_return_flights_html(blocked_html, base_price=8000, raise_on_blocked=False) == ()
    with pytest.raises(BlockedPageError):
        parse_google_return_flights_html(blocked_html, base_price=8000, raise_on_blocked=True)

    # errorHasStatus 應區分為 TransientDataError（非封鎖），且 raise_on_blocked=False 回傳 ()
    from src.fetcher import TransientDataError

    err_html = '<html><body><script class="ds:1">AF_initDataCallback({key:"ds:1",data:errorHasStatus});</script></body></html>'
    assert parse_google_return_flights_html(err_html, base_price=8000, raise_on_blocked=False) == ()
    with pytest.raises(TransientDataError):
        parse_google_return_flights_html(err_html, base_price=8000, raise_on_blocked=True)

    # 同班號同起飛時間（不同抵達時間）應產生唯一 id（_2 後綴）
    same_dep = _wrap_ds1_html(
        [
            _make_flight_entry(
                airline_raw="樂桃航空",
                carrier="MM",
                price=8000,
                segments=[_make_seg("KIX", "TPE", [14, 0], [16, 15], 195, [2027, 1, 12], [2027, 1, 12], "MM", "27", "樂桃航空")],
            ),
            _make_flight_entry(
                airline_raw="樂桃航空",
                carrier="MM",
                price=8200,
                segments=[_make_seg("KIX", "TPE", [14, 0], [16, 25], 205, [2027, 1, 12], [2027, 1, 12], "MM", "27", "樂桃航空")],
            ),
        ]
    )
    opts = parse_google_return_flights_html(same_dep, base_price=8000)
    assert [o.id for o in opts] == ["MM27_1400", "MM27_1400_2"]


def test_enrich_and_finalize_skip_when_circuit_open_or_elapsed_zero_or_low_coverage(
    sample_config: AppConfig, tmp_db: FlightDatabase
) -> None:
    cal = HolidayCalendar(sample_config.holidays, years=[2027])
    deal_offer = make_offer(
        price=7000,
        outbound_segments=(("TPE", "2027-01-15", "NRT", "MM", "620"),),
    )
    analysis = evaluate_offers([deal_offer], config=sample_config, calendar=cal, db=tmp_db, record_to_db=False)
    calls = 0

    def _never_called(_q: Any) -> str:
        nonlocal calls
        calls += 1
        return ""

    fetcher = GoogleFlightsFetcher(sample_config, fetch_html_fn=_never_called, warmup_session=False)
    # max_elapsed_seconds <= 0 應提前早退且零查詢
    assert enrich_analysis_return_options(analysis, sample_config, fetcher=fetcher, max_elapsed_seconds=0.0) is analysis
    assert calls == 0

    # circuit_breaker 已熔斷應提前早退且零查詢
    fetcher.circuit_breaker._tripped = True  # noqa: SLF001
    assert enrich_analysis_return_options(analysis, sample_config, fetcher=fetcher) is analysis
    assert calls == 0

    # 覆蓋率 < 80%（update_latest_report=False）時 finalize_scan_pipeline 應略過回程補抓
    now = datetime(2027, 1, 1, 10, 0, tzinfo=TAIPEI_TZ)
    low_cov_batch = FetchBatchResult(
        started_at=now,
        finished_at=now,
        queries_planned=10,
        queries_executed=10,
        queries_failed=5,
        blocked_count=0,
        circuit_tripped=False,
        error_samples=[],
        offers=[deal_offer],
    )
    fresh_fetcher = GoogleFlightsFetcher(sample_config, fetch_html_fn=_never_called, warmup_session=False)
    finalize_scan_pipeline(
        sample_config, low_cov_batch, no_email=True, dry_run=False, today=date(2027, 1, 1), db=tmp_db, fetcher=fresh_fetcher
    )
    assert calls == 0


def test_fetcher_fetch_return_options_soft_degrades_and_skips_missing_segments(sample_config: AppConfig) -> None:
    calls = 0

    def _fake_fetch(_query: Any) -> str:
        nonlocal calls
        calls += 1
        return "<html><body>Before you continue to Google / sorry</body></html>"

    fetcher = GoogleFlightsFetcher(sample_config, fetch_html_fn=_fake_fetch, warmup_session=False)
    no_seg_offer = make_offer()
    assert fetcher.fetch_return_options(no_seg_offer) == ()
    assert calls == 0

    with_seg_offer = make_offer(outbound_segments=(("TPE", "2027-01-15", "NRT", "MM", "620"),))
    assert fetcher.fetch_return_options(with_seg_offer) == ()
    assert calls == 1
    assert fetcher.circuit_breaker._consecutive_blocks == 1  # noqa: SLF001


def test_pipeline_serialization_backward_compatible_and_roundtrip() -> None:
    ro = ReturnFlightOption(
        id="MM623_1340",
        flight_no="MM623",
        airline_name="樂桃航空",
        depart_time="13:40",
        arrival_time="16:25",
        next_day=False,
        duration_minutes=225,
        price_delta=350,
        is_base=False,
    )
    offer = make_offer(
        outbound_segments=(("TPE", "2027-01-15", "NRT", "MM", "620"),),
        return_options=(ro,),
    )
    raw = _serialize_offer(offer)
    restored = _deserialize_offer(raw)
    assert restored.outbound_segments == offer.outbound_segments
    assert restored.return_options == offer.return_options

    # 舊版分片缺少新欄位時仍可向下相容反序列化
    raw.pop("outbound_segments", None)
    raw.pop("return_options", None)
    legacy_restored = _deserialize_offer(raw)
    assert legacy_restored.outbound_segments == ()
    assert legacy_restored.return_options == ()


def test_enrich_analysis_return_options_city_balanced_capped_and_deal_only(
    sample_config: AppConfig, tmp_db: FlightDatabase
) -> None:
    cal = HolidayCalendar(sample_config.holidays, years=[2027])
    offers = [
        # 東京達標 LCC（7000 < 7500）
        make_offer(
            origin="TPE", dest="NRT", dest_city_code="TYO", dest_city_name="東京",
            depart_date=date(2027, 1, 14), return_date=date(2027, 1, 18),
            airline_name="樂桃航空", price=7000,
            outbound_segments=(("TPE", "2027-01-14", "NRT", "MM", "620"),),
        ),
        # 東京達標 2（同城另一天）
        make_offer(
            origin="TPE", dest="NRT", dest_city_code="TYO", dest_city_name="東京",
            depart_date=date(2027, 1, 21), return_date=date(2027, 1, 25),
            airline_name="台灣虎航", airline_code="IT", price=7200,
            outbound_segments=(("TPE", "2027-01-21", "NRT", "IT", "200"),),
        ),
        # 首爾達標 LCC（5000 < 5500）
        make_offer(
            origin="TPE", dest="ICN", dest_city_code="SEL", dest_city_name="首爾", dest_country="KR",
            depart_date=date(2027, 1, 14), return_date=date(2027, 1, 18),
            airline_name="濟州航空", airline_code="7C", price=5000,
            outbound_segments=(("TPE", "2027-01-14", "ICN", "7C", "2602"),),
        ),
        # 沖繩非達標（19000 >> 門檻），不該浪費額度補抓
        make_offer(
            origin="TPE", dest="OKA", dest_city_code="OKA", dest_city_name="沖繩",
            depart_date=date(2027, 1, 14), return_date=date(2027, 1, 18),
            airline_name="樂桃航空", price=19000,
            outbound_segments=(("TPE", "2027-01-14", "OKA", "MM", "922"),),
        ),
    ]
    analysis = evaluate_offers(offers, config=sample_config, calendar=cal, db=tmp_db, record_to_db=False)
    fetched_cities: list[str] = []

    def _fake_fetch(_q: Any) -> str:
        tfs = _q.params()["tfs"]
        raw = base64.urlsafe_b64decode(tfs + "=" * (-len(tfs) % 4))
        dest_tag = "ICN" if b"ICN" in raw else ("NRT" if b"NRT" in raw else "OKA")
        fetched_cities.append(dest_tag)
        return _wrap_ds1_html(
            [
                _make_flight_entry(
                    airline_raw="回程航空",
                    carrier="MM",
                    price=7000 if dest_tag == "NRT" else 5000,
                    segments=[_make_seg(dest_tag, "TPE", [14, 10], [16, 40], 210, [2027, 1, 18], [2027, 1, 18], "MM", "623", "樂桃航空")],
                )
            ]
        )

    fetcher = GoogleFlightsFetcher(sample_config, fetch_html_fn=_fake_fetch, warmup_session=False)
    enriched = enrich_analysis_return_options(analysis, sample_config, fetcher=fetcher, max_fetches=2)

    # max_fetches=2 時必須優先各配額 1 筆給首爾與東京，而非都給同一城或非達標沖繩
    assert sorted(fetched_cities) == ["ICN", "NRT"]
    assert "OKA" not in fetched_cities
    oka_ev = [ev for ev in enriched.evaluated_offers if ev.offer.dest == "OKA"][0]
    assert oka_ev.offer.return_options == ()


def test_finalize_pipeline_skips_enrichment_on_dry_run_and_runs_when_live(
    sample_config: AppConfig, tmp_db: FlightDatabase
) -> None:
    deal_offer = make_offer(
        price=7000,
        outbound_segments=(("TPE", "2027-01-15", "NRT", "MM", "620"),),
    )
    now = datetime(2027, 1, 1, 10, 0, tzinfo=TAIPEI_TZ)
    batch = FetchBatchResult(
        started_at=now,
        finished_at=now,
        queries_planned=1,
        queries_executed=1,
        queries_failed=0,
        blocked_count=0,
        circuit_tripped=False,
        error_samples=[],
        offers=[deal_offer],
    )
    calls = 0

    def _fake_fetch(_q: Any) -> str:
        nonlocal calls
        calls += 1
        return _wrap_ds1_html(
            [
                _make_flight_entry(
                    airline_raw="樂桃航空",
                    carrier="MM",
                    price=7350,
                    segments=[_make_seg("NRT", "TPE", [18, 30], [21, 15], 225, [2027, 1, 19], [2027, 1, 19], "MM", "627", "樂桃航空")],
                )
            ]
        )

    fetcher = GoogleFlightsFetcher(sample_config, fetch_html_fn=_fake_fetch, warmup_session=False)
    finalize_scan_pipeline(
        sample_config, batch, no_email=True, dry_run=True, today=date(2027, 1, 1), db=tmp_db, fetcher=fetcher
    )
    assert calls == 0

    summary = finalize_scan_pipeline(
        sample_config, batch, no_email=True, dry_run=False, today=date(2027, 1, 1), db=tmp_db, fetcher=fetcher
    )
    assert calls == 1
    assert summary.analysis is not None
    assert len(summary.analysis.evaluated_offers[0].offer.return_options) == 1
    assert summary.analysis.evaluated_offers[0].offer.return_options[0].price_delta == 350


def test_reporter_embeds_return_options_only_when_present_and_preserves_dynamic_fallback(
    sample_config: AppConfig, tmp_db: FlightDatabase, tmp_path: Path
) -> None:
    cal = HolidayCalendar(sample_config.holidays, years=[2027])
    ret_opt = ReturnFlightOption(
        id="MM627_1830",
        flight_no="MM627",
        airline_name="樂桃航空",
        depart_time="18:30",
        arrival_time="21:15",
        next_day=False,
        duration_minutes=225,
        price_delta=450,
        is_base=False,
    )
    deal_with_ret = make_offer(price=7000, return_options=(ret_opt,))
    non_deal_plain = make_offer(
        dest="HND", depart_date=date(2027, 1, 22), return_date=date(2027, 1, 26),
        airline_name="長榮航空", airline_code="BR", carrier_type="fsc", price=19500,
    )
    analysis: AnalysisResult = evaluate_offers(
        [deal_with_ret, non_deal_plain],
        config=sample_config,
        calendar=cal,
        db=tmp_db,
        record_to_db=False,
    )
    reports_dir = tmp_path / "out_reports"
    html_path, _ = generate_reports(
        analysis,
        reports_dir=reports_dir,
        long_weekends=[],
        config=sample_config,
        update_latest=True,
    )
    html = html_path.read_text(encoding="utf-8")
    m = re.search(r'<script id="flight-data" type="application/json">(.*?)</script>', html, re.S)
    assert m is not None
    payload = json.loads(m.group(1))
    assert len(payload["offers"]) == 2
    # 達標含回程航班列有第 19 欄 (r[18])，非達標無回程資料維持 18 欄零膨脹
    assert len(payload["offers"][0]) == 19
    assert payload["offers"][0][18][0]["flight_no"] == "MM627"
    assert len(payload["offers"][1]) == 18

    # 同時包含「回程航班選項」與無資料時動態切換回退「同日期其他航空比價」及平手優先排序
    assert "回程航班選項" in html
    assert "同日期其他航空比價" in html
    assert "hasReturnOptions" in html

    # 新版出發地軸線、輕量化工具列與手機版方案 A 橫滑收合結構驗證
    assert 'id="origin-strip"' in html
    assert 'data-origin="TPE"' in html
    assert 'data-origin="RMQ"' in html
    assert 'class="quiet-action"' in html
    assert 'id="status-controls"' in html
    assert "getAvailableOrigins" in html
    assert 'id="quick-chips"' in html
    assert 'id="view-primary-row"' in html
    assert ".view-primary-row #btn-starred-only" in html
    assert 'id="mobile-date-slot"' in html
    assert 'id="mobile-drawer-actions"' in html
    assert "syncResponsiveToolbar" in html
    assert "grid-column: 1 / -1;" in html

    latest_json = json.loads((reports_dir / "latest.json").read_text(encoding="utf-8"))
    assert len(latest_json["offers"][0]["return_options"]) == 1
    assert "return_options" not in latest_json["offers"][1]


def test_fetch_return_options_retries_once_on_empty_or_transient(sample_config: AppConfig) -> None:
    empty_then_ok_calls = 0

    def _empty_then_ok(_q: Any) -> str:
        nonlocal empty_then_ok_calls
        empty_then_ok_calls += 1
        if empty_then_ok_calls == 1:
            return _wrap_ds1_html([])
        return _wrap_ds1_html(
            [
                _make_flight_entry(
                    airline_raw="樂桃航空",
                    carrier="MM",
                    price=7500,
                    segments=[_make_seg("NRT", "TPE", [18, 30], [21, 15], 225, [2027, 1, 19], [2027, 1, 19], "MM", "627", "樂桃航空")],
                )
            ]
        )

    f1 = GoogleFlightsFetcher(sample_config, fetch_html_fn=_empty_then_ok, sleep_fn=lambda _: None, warmup_session=False)
    offer = make_offer(outbound_segments=(("TPE", "2027-01-15", "NRT", "MM", "620"),))
    opts1 = f1.fetch_return_options(offer)
    assert empty_then_ok_calls == 2
    assert len(opts1) == 1
    assert opts1[0].flight_no == "MM627"

    transient_then_ok_calls = 0

    def _transient_then_ok(_q: Any) -> str:
        nonlocal transient_then_ok_calls
        transient_then_ok_calls += 1
        if transient_then_ok_calls == 1:
            return '<html><body><script class="ds:1">AF_initDataCallback({key:"ds:1",data:errorHasStatus});</script></body></html>'
        return _wrap_ds1_html(
            [
                _make_flight_entry(
                    airline_raw="樂桃航空",
                    carrier="MM",
                    price=7600,
                    segments=[_make_seg("NRT", "TPE", [13, 10], [16, 0], 230, [2027, 1, 19], [2027, 1, 19], "MM", "623", "樂桃航空")],
                )
            ]
        )

    f2 = GoogleFlightsFetcher(sample_config, fetch_html_fn=_transient_then_ok, sleep_fn=lambda _: None, warmup_session=False)
    opts2 = f2.fetch_return_options(offer)
    assert transient_then_ok_calls == 2
    assert len(opts2) == 1
    assert opts2[0].flight_no == "MM623"


def test_enrich_targets_cheapest_frontend_lead_row_per_group(
    sample_config: AppConfig, tmp_db: FlightDatabase
) -> None:
    cal = HolidayCalendar(sample_config.holidays, years=[2027])
    # 同一群組 TPE->NRT 樂桃航空：較便宜但日期較前（7100）應優先於較貴但假設 S 級（7400）被補抓
    cheaper_lead = make_offer(
        origin="TPE", dest="NRT", dest_city_code="TYO", dest_city_name="東京",
        depart_date=date(2027, 1, 14), return_date=date(2027, 1, 18),
        airline_name="樂桃航空", price=7100,
        outbound_segments=(("TPE", "2027-01-14", "NRT", "MM", "620"),),
    )
    pricier_child = make_offer(
        origin="TPE", dest="NRT", dest_city_code="TYO", dest_city_name="東京",
        depart_date=date(2027, 2, 18), return_date=date(2027, 2, 22),
        airline_name="樂桃航空", price=7400,
        outbound_segments=(("TPE", "2027-02-18", "NRT", "MM", "622"),),
    )
    analysis = evaluate_offers([pricier_child, cheaper_lead], config=sample_config, calendar=cal, db=tmp_db, record_to_db=False)
    fetched_dates: list[str] = []

    def _fake_fetch(q: Any) -> str:
        tfs = q.params()["tfs"]
        raw = base64.urlsafe_b64decode(tfs + "=" * (-len(tfs) % 4))
        fetched_dates.append("2027-01-14" if b"2027-01-14" in raw else "2027-02-18")
        return _wrap_ds1_html(
            [
                _make_flight_entry(
                    airline_raw="樂桃航空",
                    carrier="MM",
                    price=7100,
                    segments=[_make_seg("NRT", "TPE", [14, 10], [16, 40], 210, [2027, 1, 18], [2027, 1, 18], "MM", "623", "樂桃航空")],
                )
            ]
        )

    fetcher = GoogleFlightsFetcher(sample_config, fetch_html_fn=_fake_fetch, warmup_session=False)
    enriched = enrich_analysis_return_options(analysis, sample_config, fetcher=fetcher, max_fetches=1)
    assert fetched_dates == ["2027-01-14"]
    lead_ev = [ev for ev in enriched.evaluated_offers if ev.offer.depart_date == date(2027, 1, 14)][0]
    assert len(lead_ev.offer.return_options) == 1


def test_report_html_includes_group_hierarchy_and_collapse_footer(
    sample_config: AppConfig, tmp_db: FlightDatabase, tmp_path: Any
) -> None:
    cal = HolidayCalendar(sample_config.holidays, years=[2027])
    o1 = make_offer(
        origin="TPE", dest="NRT", dest_city_code="TYO", dest_city_name="東京",
        depart_date=date(2027, 1, 14), return_date=date(2027, 1, 18),
        airline_name="樂桃航空", price=7100,
    )
    o2 = make_offer(
        origin="TPE", dest="NRT", dest_city_code="TYO", dest_city_name="東京",
        depart_date=date(2027, 2, 18), return_date=date(2027, 2, 22),
        airline_name="樂桃航空", price=7400,
    )
    analysis = evaluate_offers([o1, o2], config=sample_config, calendar=cal, db=tmp_db, record_to_db=False)
    html_path, _ = generate_reports(
        analysis,
        reports_dir=tmp_path,
        long_weekends=[],
        config=sample_config,
    )
    html = html_path.read_text(encoding="utf-8")

    assert ".index-row.is-group-expanded.is-focused" in html
    assert ".group-children-tray .index-row.is-child.is-focused" in html
    assert ".group-children-tray .index-row.is-child:last-of-type" in html
    assert ".group-collapse-foot" in html
    assert "outline-offset: -2px;" in html
    assert '.expand-btn[aria-expanded="true"]' in html
    assert '<div class="drawer-inner"><div class="group-children-tray">' in html
    assert "data-group-collapse=" in html
    assert "data-group-lead=" in html
    assert "child-branch" in html
    assert html.index("expandBtn.focus({ preventScroll: true })") < html.index("setDrawerState(wrapEl, willOpen)")
    assert "renderActiveFilters();" in html[html.index("const setGroupExpanded"):html.index("_activeSetGroupExpanded = setGroupExpanded;")]
    assert 'e.target.closest(".expand-btn")' in html


def test_reporter_perf_optimizations_tfs_compression_js_syntax_and_edge_cases(
    sample_config: AppConfig, tmp_db: FlightDatabase, tmp_path: Path
) -> None:
    import dataclasses
    import shutil
    import subprocess
    from src.fetcher import PriceInsights
    from src.reporter import _extract_google_tfs_or_url

    # 1. _extract_google_tfs_or_url 須同時支援 /travel/flights 與 /travel/flights/search，並阻擋惡意協定與控制字元
    assert _extract_google_tfs_or_url("https://www.google.com/travel/flights/search?tfs=abc+1/2=&hl=zh-TW") == "tfs:abc 1/2="
    assert _extract_google_tfs_or_url("https://www.google.com/travel/flights/search?tfs=abc%2B1%2F2%3D&hl=zh-TW") == "tfs:abc+1/2="
    assert _extract_google_tfs_or_url("https://www.google.com/travel/flights?tfs=xyz789") == "tfs:xyz789"
    assert _extract_google_tfs_or_url("https://www.google.com/travel/flights/search?hl=zh-TW") == "https://www.google.com/travel/flights/search?hl=zh-TW"
    assert _extract_google_tfs_or_url("javascript:alert(1)") == "#"
    assert _extract_google_tfs_or_url("https://www.google.com/travel/flights/search?tfs=ok\r\nX:1") == "#"
    assert _extract_google_tfs_or_url("https://evil.example/travel/flights/search?tfs=abc") == "https://evil.example/travel/flights/search?tfs=abc"

    # 2. 同 trip 第一筆無效網址時，後續有效網址應補回；gnotes 去重；自訂紅眼區間於 HTML flags 與 latest.json 一致
    custom_cfg = dataclasses.replace(
        sample_config,
        general=dataclasses.replace(sample_config.general, exclude_redeye=False, redeye_start_hour=23, redeye_end_hour=6),
    )
    cal = HolidayCalendar(custom_cfg.holidays, years=[2027])
    ins_low = PriceInsights(
        price_level=1, current_low=5400, range_low=6200, range_high=8900,
        typical_price=6990, hist_62d_min=5400, hist_62d_max=9800,
    )
    o_redeye_bad_url = make_offer(
        airline_name="樂桃航空", carrier_type="lcc", price=5400, depart_time="23:30",
        depart_date=date(2027, 1, 14), return_date=date(2027, 1, 18),
        booking_url="javascript:void(0)", price_insights=ins_low,
    )
    o_good_1 = make_offer(
        airline_name="台灣虎航", carrier_type="lcc", price=5400, depart_time="10:30",
        depart_date=date(2027, 1, 14), return_date=date(2027, 1, 18),
        booking_url="https://www.google.com/travel/flights/search?tfs=GOODTOKEN&curr=TWD&hl=zh-TW",
        price_insights=ins_low,
    )
    o_good_2 = make_offer(
        airline_name="酷航", carrier_type="lcc", price=5400, depart_time="11:30",
        depart_date=date(2027, 1, 14), return_date=date(2027, 1, 18),
        booking_url="https://www.google.com/travel/flights/search?tfs=GOODTOKEN&curr=TWD&hl=zh-TW",
        price_insights=ins_low,
    )
    o_unknown = make_offer(
        airline_name="未知航空", airline_code="ZZ", carrier_type="unknown", price=9900, depart_time="11:00",
        depart_date=date(2027, 2, 10), return_date=date(2027, 2, 14),
        booking_url="https://www.google.com/travel/flights/search?tfs=UNKTOKEN",
    )
    analysis = evaluate_offers([o_redeye_bad_url, o_good_1, o_good_2, o_unknown], config=custom_cfg, calendar=cal, db=tmp_db, record_to_db=False)
    html_path, csv_path = generate_reports(analysis, reports_dir=tmp_path, long_weekends=[], config=custom_cfg, update_latest=True)
    html = html_path.read_text(encoding="utf-8")

    m = re.search(r'<script id="flight-data" type="application/json">(.*?)</script>', html, re.S)
    assert m is not None
    payload = json.loads(m.group(1))
    assert payload["trips"][0][10] == "tfs:GOODTOKEN"
    assert isinstance(payload["gnotes"], list) and len(payload["gnotes"]) == 1
    by_airline = {payload["airlines"][row[1]]: row for row in payload["offers"]}
    assert by_airline["台灣虎航"][17] == 0 and by_airline["酷航"][17] == 0
    assert by_airline["未知航空"][17] == -1
    assert by_airline["台灣虎航"][2] == 1  # lcc
    assert by_airline["未知航空"][2] == 2  # unknown
    # 23:30 在自訂 redeye_start_hour=23 下須標記為紅眼（bit 4），10:30 非紅眼
    assert bool(by_airline["樂桃航空"][16] & 4) is True
    assert bool(by_airline["台灣虎航"][16] & 4) is False

    # latest.json 與 CSV 須保留完整 https URL（不可流出 tfs: 壓縮代號）且紅眼判定一致
    latest_json = json.loads((tmp_path / "latest.json").read_text(encoding="utf-8"))
    json_by_airline = {row["airline"]: row for row in latest_json["offers"]}
    assert json_by_airline["樂桃航空"]["is_red_eye"] is True
    assert json_by_airline["台灣虎航"]["is_red_eye"] is False
    assert json_by_airline["台灣虎航"]["booking_url"].startswith("https://www.google.com/travel/flights/search?tfs=GOODTOKEN")
    csv_text = csv_path.read_text(encoding="utf-8-sig")
    assert "https://www.google.com/travel/flights/search?tfs=GOODTOKEN" in csv_text
    assert "tfs:GOODTOKEN" not in csv_text

    # 3. 關鍵最佳化特徵不可退化：非阻塞字型、translate3d tooltip、分批展開續接、單一事件委派
    assert 'media="print" onload="this.media=\'all\'"' in html
    assert 'decoding="async"' in html
    assert "translate3d(" in html
    assert ".chart-tooltip.visible.is-sliding" in html
    assert "scheduleRemainingGroupRows" in html
    assert "data-hydrated-count=" in html
    assert "void listEl.offsetWidth" not in html
    assert "void wrapEl.offsetHeight" not in html

    # 4. Node.js 執行期語法檢查 + 真實抽出函式行為驗證
    node_bin = shutil.which("node")
    if node_bin:
        scripts = re.findall(r"<script(?![^>]*type=\"application/json\")[^>]*>([\s\S]*?)</script>", html)
        assert len(scripts) >= 2
        main_js = scripts[-1]
        js_file = tmp_path / "check_report.js"
        js_file.write_text(main_js, encoding="utf-8")
        chk = subprocess.run([node_bin, "--check", str(js_file)], capture_output=True, text=True, check=False)
        assert chk.returncode == 0, f"JS syntax error: {chk.stderr}"

        m_safe = re.search(r"const safeUrl = [\s\S]*?\n    \};", main_js)
        m_gurl = re.search(r"function buildGoogleUrl\([\s\S]*?\n    \}", main_js)
        m_sdate = re.search(r"const _shortDateCache[\s\S]*?function shortDate\([\s\S]*?\n    \}", main_js)
        m_eval = re.search(r"function evalRow\([\s\S]*?\n    \}", main_js)
        assert m_safe and m_gurl and m_sdate and m_eval
        smoke = "\n".join([
            'const WEEKDAYS = ["日", "一", "二", "三", "四", "五", "六"];',
            'const state = { includeBaggage: true };',
            m_safe.group(0),
            m_gurl.group(0),
            m_sdate.group(0),
            m_eval.group(0),
            'const assert = (c, m) => { if (!c) throw new Error(m); };',
            'assert(buildGoogleUrl("tfs:ABC+1") === "https://www.google.com/travel/flights/search?tfs=ABC%2B1&curr=TWD&hl=zh-TW", "tfs restore");',
            'assert(buildGoogleUrl("javascript:alert(1)") === "#", "block js url");',
            'assert(safeUrl("https://ok.test/a\\nb") === "#", "block backslash");',
            'assert(shortDate("2027-01-14") === "01/14(四)", "utc weekday");',
            'const evBag = evalRow({ price: 5000, bag_fee_added: 2200, ref_bag: 10000, ref_bare: 8000, carrier_type: "lcc", is_below_threshold: true, inv_bare: 0, inv_bag: 0, tier_bag: "S", tier_bare: "A", is_deal: true }, true);',
            'assert(evBag.price === 7200 && evBag.tier === "S" && evBag.isValueDeal === true && evBag.savePct === 28, "evalRow bag");',
            'const evBare = evalRow({ price: 5000, bag_fee_added: 2200, ref_bag: 10000, ref_bare: 8000, carrier_type: "lcc", is_below_threshold: true, inv_bare: 0, inv_bag: 0, tier_bag: "S", tier_bare: "A", is_deal: true }, false);',
            'assert(evBare.price === 5000 && evBare.tier === "A" && evBare.bagAdded === false, "evalRow bare");',
        ])
        proc = subprocess.run([node_bin, "-e", smoke], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f"Node runtime smoke failed: {proc.stderr}"
