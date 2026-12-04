"""載入與驗證 config.yaml 及 .env 設定。"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv


@dataclass(frozen=True)
class RoutePair:
    origin: str
    dest: str


@dataclass(frozen=True)
class DestinationConfig:
    code: str
    name: str
    country: str
    airports: list[str]
    route_pairs: list[RoutePair]
    thresholds: dict[str, dict[str, int]]  # {"lcc": {"weekday": ..., ...}, "fsc": {...}}

    def get_threshold(self, carrier_type: str, trip_category: str) -> int:
        carrier_key = "lcc" if carrier_type == "lcc" else "fsc"
        cat_key = trip_category if trip_category in ("weekday", "weekend", "holiday") else "weekday"
        return int(self.thresholds[carrier_key][cat_key])


@dataclass(frozen=True)
class GeneralConfig:
    currency: str = "TWD"
    min_days_ahead: int = 7
    max_days_ahead: int = 90
    trip_durations: list[int] = field(default_factory=lambda: [5])
    holiday_trip_durations: list[int] = field(default_factory=lambda: [4, 5, 6])
    max_stops: int | None = 0
    adults: int = 1
    seat: str = "economy"
    origins: list[str] = field(default_factory=lambda: ["TPE", "TSA"])
    lcc_baggage_estimate_twd: int = 2200


@dataclass(frozen=True)
class ScannerConfig:
    concurrency: int = 3
    delay_min_seconds: float = 1.0
    delay_max_seconds: float = 2.2
    max_retries: int = 2
    weekday_sample_days: list[int] = field(default_factory=list)
    weekend_sample_days: list[int] = field(default_factory=lambda: [4])
    include_holiday_combos: bool = True
    fetch_mode: str = "auto"


@dataclass(frozen=True)
class HolidaysConfig:
    min_consecutive_holiday_days: int = 3
    custom_tw_holidays: dict[str, str] = field(default_factory=dict)
    tw_makeup_workdays: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class AlertsConfig:
    anomaly_drop_ratio: float = 0.20
    notify_on_anomaly: bool = False
    history_min_days: int = 7
    history_window_days: int = 90
    history_percentile: float = 0.05
    single_day_drop_ratio: float = 0.15
    single_day_drop_min_twd: int = 1000
    dedup_cooldown_hours: int = 72
    renotify_on_cooldown_expiry: bool = False
    price_drop_renotify_twd: int = 500
    email_subject_prefix: str = "[機票快報]"
    email_max_pto_days: int = 3
    email_max_total_deals: int = 5
    email_max_per_city: int = 1
    send_daily_digest_if_no_deals: bool = True
    attach_html_report: bool = True


@dataclass(frozen=True)
class PathsConfig:
    database: Path
    reports_dir: Path
    logs_dir: Path


@dataclass(frozen=True)
class EmailCredentials:
    sender: str
    app_password: str
    recipient: str

    @property
    def recipients(self) -> list[str]:
        """支援逗號、分號或換行分隔多位收件人（例如 a@gmail.com,b@gmail.com）。"""
        normalized = self.recipient.replace(";", ",").replace("\n", ",")
        return [addr.strip() for addr in normalized.split(",") if addr.strip()]

    @property
    def is_configured(self) -> bool:
        return bool(
            self.sender
            and self.app_password
            and self.recipients
            and "your_email@" not in self.sender
            and "xxxx" not in self.app_password.lower()
        )


@dataclass(frozen=True)
class AppConfig:
    root_dir: Path
    general: GeneralConfig
    scanner: ScannerConfig
    destinations: list[DestinationConfig]
    holidays: HolidaysConfig
    alerts: AlertsConfig
    paths: PathsConfig
    email: EmailCredentials

    def get_destination_by_code(self, code: str) -> DestinationConfig | None:
        code_upper = code.upper()
        for dest in self.destinations:
            if dest.code.upper() == code_upper or code_upper in [a.upper() for a in dest.airports]:
                return dest
        return None


def _build_route_pairs(dest_raw: dict[str, Any], default_origins: list[str]) -> list[RoutePair]:
    if "route_pairs" in dest_raw and dest_raw["route_pairs"]:
        return [
            RoutePair(origin=rp["origin"].upper(), dest=rp["dest"].upper())
            for rp in dest_raw["route_pairs"]
        ]
    origins = [o.upper() for o in dest_raw.get("origins", default_origins)]
    airports = [a.upper() for a in dest_raw.get("airports", [dest_raw["code"]])]
    return [RoutePair(origin=o, dest=a) for o in origins for a in airports]


def load_config(config_path: str | Path | None = None) -> AppConfig:
    """從 config.yaml 與 .env 載入完整應用程式設定。"""
    if config_path is None:
        root_dir = Path(__file__).resolve().parent.parent
        cfg_file = root_dir / "config.yaml"
    else:
        cfg_file = Path(config_path).resolve()
        root_dir = cfg_file.parent

    if not cfg_file.exists():
        raise FileNotFoundError(f"找不到設定檔：{cfg_file}")

    load_dotenv(root_dir / ".env")

    with cfg_file.open("r", encoding="utf-8") as f:
        raw: dict[str, Any] = yaml.safe_load(f) or {}

    gen_raw = raw.get("general", {})
    general = GeneralConfig(
        currency=str(gen_raw.get("currency", "TWD")).upper(),
        min_days_ahead=int(gen_raw.get("min_days_ahead", 7)),
        max_days_ahead=int(gen_raw.get("max_days_ahead", 90)),
        trip_durations=[int(d) for d in gen_raw.get("trip_durations", [5])],
        holiday_trip_durations=[int(d) for d in gen_raw.get("holiday_trip_durations", [4, 5, 6])],
        max_stops=gen_raw.get("max_stops", 0),
        adults=int(gen_raw.get("adults", 1)),
        seat=str(gen_raw.get("seat", "economy")),
        origins=[str(o).upper() for o in gen_raw.get("origins", ["TPE", "TSA"])],
        lcc_baggage_estimate_twd=int(gen_raw.get("lcc_baggage_estimate_twd", 2200)),
    )

    scan_raw = raw.get("scanner", {})
    scanner = ScannerConfig(
        concurrency=max(1, int(scan_raw.get("concurrency", 3))),
        delay_min_seconds=float(scan_raw.get("delay_min_seconds", 1.0)),
        delay_max_seconds=float(scan_raw.get("delay_max_seconds", 2.2)),
        max_retries=int(scan_raw.get("max_retries", 2)),
        weekday_sample_days=[int(x) for x in scan_raw.get("weekday_sample_days", [])],
        weekend_sample_days=[int(x) for x in scan_raw.get("weekend_sample_days", [4])],
        include_holiday_combos=bool(scan_raw.get("include_holiday_combos", True)),
        fetch_mode=str(scan_raw.get("fetch_mode", "auto")),
    )

    destinations: list[DestinationConfig] = []
    for d in raw.get("destinations", []):
        destinations.append(
            DestinationConfig(
                code=str(d["code"]).upper(),
                name=str(d["name"]),
                country=str(d["country"]).upper(),
                airports=[str(a).upper() for a in d.get("airports", [d["code"]])],
                route_pairs=_build_route_pairs(d, general.origins),
                thresholds=d["thresholds"],
            )
        )

    hol_raw = raw.get("holidays", {})
    holidays_cfg = HolidaysConfig(
        min_consecutive_holiday_days=int(hol_raw.get("min_consecutive_holiday_days", 3)),
        custom_tw_holidays={str(k): str(v) for k, v in (hol_raw.get("custom_tw_holidays") or {}).items()},
        tw_makeup_workdays=[str(x) for x in (hol_raw.get("tw_makeup_workdays") or [])],
    )

    alert_raw = raw.get("alerts", {})
    alerts = AlertsConfig(
        anomaly_drop_ratio=float(alert_raw.get("anomaly_drop_ratio", 0.20)),
        notify_on_anomaly=bool(alert_raw.get("notify_on_anomaly", False)),
        history_min_days=max(1, int(alert_raw.get("history_min_days", 7))),
        history_window_days=max(7, int(alert_raw.get("history_window_days", 90))),
        history_percentile=min(0.5, max(0.01, float(alert_raw.get("history_percentile", 0.05)))),
        single_day_drop_ratio=float(alert_raw.get("single_day_drop_ratio", 0.15)),
        single_day_drop_min_twd=int(alert_raw.get("single_day_drop_min_twd", 1000)),
        dedup_cooldown_hours=int(alert_raw.get("dedup_cooldown_hours", 72)),
        renotify_on_cooldown_expiry=bool(alert_raw.get("renotify_on_cooldown_expiry", False)),
        price_drop_renotify_twd=int(alert_raw.get("price_drop_renotify_twd", 500)),
        email_subject_prefix=str(alert_raw.get("email_subject_prefix", "[機票快報]")),
        email_max_pto_days=max(0, int(alert_raw.get("email_max_pto_days", 3))),
        email_max_total_deals=max(1, int(alert_raw.get("email_max_total_deals", 5))),
        email_max_per_city=max(1, int(alert_raw.get("email_max_per_city", 1))),
        send_daily_digest_if_no_deals=bool(alert_raw.get("send_daily_digest_if_no_deals", True)),
        attach_html_report=bool(alert_raw.get("attach_html_report", True)),
    )

    paths_raw = raw.get("paths", {})
    paths = PathsConfig(
        database=(root_dir / paths_raw.get("database", "data/flight_prices.db")).resolve(),
        reports_dir=(root_dir / paths_raw.get("reports_dir", "reports")).resolve(),
        logs_dir=(root_dir / paths_raw.get("logs_dir", "logs")).resolve(),
    )

    email = EmailCredentials(
        sender=os.getenv("GMAIL_SENDER", "").strip(),
        app_password=os.getenv("GMAIL_APP_PASSWORD", "").strip(),
        recipient=os.getenv("GMAIL_RECIPIENT", "").strip(),
    )

    return AppConfig(
        root_dir=root_dir,
        general=general,
        scanner=scanner,
        destinations=destinations,
        holidays=holidays_cfg,
        alerts=alerts,
        paths=paths,
        email=email,
    )
