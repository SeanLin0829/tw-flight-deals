"""共用測試 Fixtures：完全與生產 config.yaml 隔離，提供可控設定、報價工廠與臨時資料庫。"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pytest

from src.config_loader import (
    AlertsConfig,
    AppConfig,
    DestinationConfig,
    EmailCredentials,
    GeneralConfig,
    HolidaysConfig,
    PathsConfig,
    RoutePair,
    ScanCombo,
    ScannerConfig,
)
from src.database import FlightDatabase
from src.fetcher import FlightOffer


@pytest.fixture
def sample_config(tmp_path: Path) -> AppConfig:
    """獨立可控的 AppConfig，避免修改生產 config.yaml 影響單元測試穩定性。"""
    return AppConfig(
        root_dir=tmp_path,
        general=GeneralConfig(
            currency="TWD",
            min_days_ahead=7,
            max_days_ahead=90,
            trip_durations=[5],
            holiday_trip_durations=[4, 5, 6],
            max_stops=0,
            adults=1,
            seat="economy",
            origins=["TPE", "TSA"],
            lcc_baggage_estimate_twd=2200,
            max_pto_days=3,
            exclude_redeye=True,
            redeye_start_hour=0,
            redeye_end_hour=6,
        ),
        scanner=ScannerConfig(
            concurrency=2,
            delay_min_seconds=0.0,
            delay_max_seconds=0.0,
            max_retries=2,
            weekday_sample_days=[],
            weekend_sample_days=[4],
            include_holiday_combos=True,
            request_timeout_seconds=5.0,
            cooldown_after_blocks=3,
            circuit_breaker_threshold=5,
        ),
        destinations=[
            DestinationConfig(
                code="TYO",
                name="東京",
                country="JP",
                airports=["NRT", "HND"],
                route_pairs=[
                    RoutePair("TPE", "NRT"),
                    RoutePair("TPE", "HND"),
                    RoutePair("TSA", "HND"),
                ],
                thresholds={
                    "lcc": {"weekday": 7500, "weekend": 9500, "holiday": 12500},
                    "fsc": {"weekday": 12000, "weekend": 14500, "holiday": 17500},
                },
                scan_combos=[ScanCombo(3, 5), ScanCombo(4, 5), ScanCombo(5, 4)],
            ),
            DestinationConfig(
                code="SEL",
                name="首爾",
                country="KR",
                airports=["ICN", "GMP"],
                route_pairs=[RoutePair("TPE", "ICN"), RoutePair("TSA", "GMP")],
                thresholds={
                    "lcc": {"weekday": 5500, "weekend": 7000, "holiday": 9500},
                    "fsc": {"weekday": 9000, "weekend": 11000, "holiday": 13500},
                },
                scan_combos=[ScanCombo(4, 3), ScanCombo(5, 3), ScanCombo(4, 4), ScanCombo(3, 5)],
                holiday_trip_durations=[3, 4, 5],
            ),
            DestinationConfig(
                code="OKA",
                name="沖繩",
                country="JP",
                airports=["OKA"],
                route_pairs=[RoutePair("TPE", "OKA")],
                thresholds={
                    "lcc": {"weekday": 5000, "weekend": 6500, "holiday": 8500},
                    "fsc": {"weekday": 8500, "weekend": 10000, "holiday": 12500},
                },
                scan_combos=[ScanCombo(4, 4), ScanCombo(5, 4), ScanCombo(3, 5)],
            ),
        ],
        holidays=HolidaysConfig(
            min_consecutive_holiday_days=3,
            custom_tw_holidays={
                "2027-01-01": "中華民國開國紀念日（元旦連假）",
                "2027-03-01": "和平紀念日補假（228連假）",
                "2027-04-05": "清明節",
            },
            tw_makeup_workdays=[],
        ),
        alerts=AlertsConfig(
            email_max_pto_days=3,
            email_max_total_deals=5,
            email_max_per_city=1,
            attach_html_report=False,
            report_web_url="https://example.github.io/tw-flight-deals/",
        ),
        paths=PathsConfig(
            database=tmp_path / "data" / "test.db",
            reports_dir=tmp_path / "reports",
            logs_dir=tmp_path / "logs",
            reports_keep_count=3,
            db_retention_days=120,
        ),
        email=EmailCredentials(
            sender="bot@example.com",
            app_password="abcd efgh ijkl mnop",
            recipient="user1@example.com, user2@example.com",
        ),
    )


@pytest.fixture
def tmp_db(tmp_path: Path) -> FlightDatabase:
    return FlightDatabase(tmp_path / "flight_test.db")


def make_offer(**overrides: Any) -> FlightOffer:
    """快速建立可控 FlightOffer 的測試工廠。"""
    base: dict[str, Any] = {
        "origin": "TPE",
        "dest": "NRT",
        "dest_city_code": "TYO",
        "dest_city_name": "東京",
        "dest_country": "JP",
        "depart_date": date(2027, 1, 15),
        "return_date": date(2027, 1, 19),
        "airline_code": "MM",
        "airline_name": "樂桃航空",
        "airline_raw": "樂桃航空",
        "carrier_type": "lcc",
        "price": 7500,
        "currency": "TWD",
        "depart_time": "09:30",
        "arrival_time": "13:45",
        "duration_minutes": 195,
        "stops": 0,
        "is_best": True,
        "booking_url": "https://www.google.com/travel/flights?tfs=TESTTOKEN123&curr=TWD&hl=zh-TW",
    }
    base.update(overrides)
    return FlightOffer(**base)
