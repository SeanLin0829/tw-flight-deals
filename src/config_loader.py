"""載入與驗證 config.yaml 及 .env 設定。"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv


def parse_recipients(recipient: str | list[str]) -> list[str]:
    """解析收件人字串或清單（支援逗號、分號、換行分隔，自動去空白並去重保序）。"""
    if isinstance(recipient, list):
        items = recipient
    else:
        items = recipient.replace(";", ",").replace("\n", ",").split(",")
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in items:
        addr = str(item).strip()
        lower = addr.lower()
        if addr and lower not in seen:
            seen.add(lower)
            cleaned.append(addr)
    return cleaned


@dataclass(frozen=True)
class RoutePair:
    origin: str
    dest: str
    scan_combos: tuple[ScanCombo, ...] = ()


@dataclass(frozen=True)
class ScanCombo:
    """單一週期掃描組合：(出發星期 0=週一..6=週日, 總行程天數)。"""

    weekday: int
    duration: int


@dataclass(frozen=True)
class DestinationConfig:
    code: str
    name: str
    country: str
    airports: list[str]
    route_pairs: list[RoutePair]
    thresholds: dict[str, dict[str, int]]  # {"lcc": {"weekday": ..., ...}, "fsc": {...}}
    scan_combos: list[ScanCombo] = field(default_factory=list)
    holiday_trip_durations: list[int] | None = None

    def get_threshold(self, carrier_type: str, trip_category: str) -> int:
        carrier_key = "lcc" if carrier_type in ("lcc", "unknown") else "fsc"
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
    max_pto_days: int = 3
    exclude_redeye: bool = True
    redeye_start_hour: int = 0
    redeye_end_hour: int = 6


@dataclass(frozen=True)
class ScannerConfig:
    concurrency: int = 3
    delay_min_seconds: float = 1.0
    delay_max_seconds: float = 2.2
    max_retries: int = 2
    weekday_sample_days: list[int] = field(default_factory=list)
    weekend_sample_days: list[int] = field(default_factory=lambda: [4])
    include_holiday_combos: bool = True
    request_timeout_seconds: float = 15.0
    cooldown_after_blocks: int = 5
    circuit_breaker_threshold: int = 15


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
    attach_html_report: bool = False
    report_web_url: str = ""
    failure_alert_rate_threshold: float = 0.50


@dataclass(frozen=True)
class PathsConfig:
    database: Path
    reports_dir: Path
    logs_dir: Path
    reports_keep_count: int = 14
    db_retention_days: int = 120


@dataclass(frozen=True)
class EmailCredentials:
    sender: str
    app_password: str
    recipient: str

    @property
    def recipients(self) -> list[str]:
        """支援逗號、分號或換行分隔多位收件人（已去重保序）。"""
        return parse_recipients(self.recipient)

    @property
    def is_configured(self) -> bool:
        compact_pw = self.app_password.replace(" ", "").lower()
        return bool(
            self.sender
            and compact_pw
            and self.recipients
            and "your_email@" not in self.sender.lower()
            and compact_pw != "xxxxxxxxxxxxxxxx"
            and len(compact_pw) >= 8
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
    _dest_lookup: dict[str, DestinationConfig] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        lookup: dict[str, DestinationConfig] = {}
        for dest in self.destinations:
            lookup[dest.code.upper()] = dest
            for airport in dest.airports:
                lookup.setdefault(airport.upper(), dest)
        object.__setattr__(self, "_dest_lookup", lookup)

    def get_destination_by_code(self, code: str) -> DestinationConfig | None:
        return self._dest_lookup.get(code.upper())


def _build_route_pairs(dest_raw: dict[str, Any], default_origins: list[str]) -> list[RoutePair]:
    dest_code = str(dest_raw.get("code", "")).upper()
    if "route_pairs" in dest_raw and dest_raw["route_pairs"]:
        return [
            RoutePair(
                origin=str(rp["origin"]).upper(),
                dest=str(rp["dest"]).upper(),
                scan_combos=tuple(_parse_scan_combos(rp.get("scan_combos"), dest_code)),
            )
            for rp in dest_raw["route_pairs"]
        ]
    origins = [str(o).upper() for o in dest_raw.get("origins", default_origins)]
    airports = [str(a).upper() for a in dest_raw.get("airports", [dest_raw["code"]])]
    return [RoutePair(origin=o, dest=a) for o in origins for a in airports]


def _parse_scan_combos(raw_combos: Any, dest_code: str) -> list[ScanCombo]:
    if not raw_combos:
        return []
    combos: list[ScanCombo] = []
    for item in raw_combos:
        if isinstance(item, dict):
            wd = int(item["weekday"])
            dur = int(item["duration"])
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            wd = int(item[0])
            dur = int(item[1])
        else:
            raise ValueError(f"城市 {dest_code} 的 scan_combos 格式錯誤：{item!r}")
        if not (0 <= wd <= 6):
            raise ValueError(f"城市 {dest_code} 的 scan_combos weekday 必須為 0..6：{wd}")
        if dur < 2:
            raise ValueError(f"城市 {dest_code} 的 scan_combos duration 必須 >= 2：{dur}")
        combos.append(ScanCombo(weekday=wd, duration=dur))
    return combos


def _validate_thresholds(dest_code: str, thresholds: Any) -> dict[str, dict[str, int]]:
    if not isinstance(thresholds, dict):
        raise ValueError(f"城市 {dest_code} 缺少 thresholds 設定")
    cleaned: dict[str, dict[str, int]] = {}
    for ctype in ("lcc", "fsc"):
        sub = thresholds.get(ctype)
        if not isinstance(sub, dict):
            raise ValueError(f"城市 {dest_code} 的 thresholds 缺少 {ctype} 分類")
        cleaned[ctype] = {}
        for cat in ("weekday", "weekend", "holiday"):
            if cat not in sub:
                raise ValueError(f"城市 {dest_code} 的 thresholds.{ctype} 缺少 {cat} 門檻")
            val = int(sub[cat])
            if val <= 0:
                raise ValueError(f"城市 {dest_code} 的 thresholds.{ctype}.{cat} 必須 > 0")
            cleaned[ctype][cat] = val
    return cleaned


def _validate_config(
    general: GeneralConfig,
    scanner: ScannerConfig,
    destinations: list[DestinationConfig],
) -> None:
    if general.min_days_ahead < 0 or general.max_days_ahead < general.min_days_ahead:
        raise ValueError(
            f"無效的日期窗口設定：min_days_ahead={general.min_days_ahead}, max_days_ahead={general.max_days_ahead}"
        )
    if not general.trip_durations or any(d < 2 for d in general.trip_durations):
        raise ValueError("general.trip_durations 不可為空且每項必須 >= 2")
    if not general.holiday_trip_durations or any(d < 2 for d in general.holiday_trip_durations):
        raise ValueError("general.holiday_trip_durations 不可為空且每項必須 >= 2")
    if general.max_stops is not None and general.max_stops < 0:
        raise ValueError("general.max_stops 不可小於 0")
    if general.max_pto_days < 0:
        raise ValueError("general.max_pto_days 不可小於 0")
    if not (0 <= general.redeye_start_hour <= 23 and 0 <= general.redeye_end_hour <= 23):
        raise ValueError("general.redeye_start_hour / redeye_end_hour 必須介於 0..23")
    if scanner.delay_min_seconds < 0 or scanner.delay_max_seconds < scanner.delay_min_seconds:
        raise ValueError(
            f"無效的延遲區間：delay_min={scanner.delay_min_seconds}, delay_max={scanner.delay_max_seconds}"
        )
    if scanner.max_retries < 0:
        raise ValueError("scanner.max_retries 不可小於 0")
    if scanner.request_timeout_seconds <= 0:
        raise ValueError("scanner.request_timeout_seconds 必須 > 0")
    if not destinations:
        raise ValueError("destinations 不可為空")


def load_config(config_path: str | Path | None = None) -> AppConfig:
    """從 config.yaml 與 .env 載入並驗證完整應用程式設定。"""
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

    gen_raw = raw.get("general", {}) or {}
    raw_max_stops = gen_raw.get("max_stops", 0)
    max_stops = None if raw_max_stops is None else int(raw_max_stops)
    general = GeneralConfig(
        currency=str(gen_raw.get("currency", "TWD")).upper(),
        min_days_ahead=int(gen_raw.get("min_days_ahead", 7)),
        max_days_ahead=int(gen_raw.get("max_days_ahead", 90)),
        trip_durations=[int(d) for d in gen_raw.get("trip_durations", [5])],
        holiday_trip_durations=[int(d) for d in gen_raw.get("holiday_trip_durations", [4, 5, 6])],
        max_stops=max_stops,
        adults=max(1, int(gen_raw.get("adults", 1))),
        seat=str(gen_raw.get("seat", "economy")),
        origins=[str(o).upper() for o in gen_raw.get("origins", ["TPE", "TSA"])],
        lcc_baggage_estimate_twd=max(0, int(gen_raw.get("lcc_baggage_estimate_twd", 2200))),
        max_pto_days=int(gen_raw.get("max_pto_days", 3)),
        exclude_redeye=bool(gen_raw.get("exclude_redeye", True)),
        redeye_start_hour=int(gen_raw.get("redeye_start_hour", 0)),
        redeye_end_hour=int(gen_raw.get("redeye_end_hour", 6)),
    )

    scan_raw = raw.get("scanner", {}) or {}
    scanner = ScannerConfig(
        concurrency=max(1, int(scan_raw.get("concurrency", 3))),
        delay_min_seconds=float(scan_raw.get("delay_min_seconds", 1.0)),
        delay_max_seconds=float(scan_raw.get("delay_max_seconds", 2.2)),
        max_retries=int(scan_raw.get("max_retries", 2)),
        weekday_sample_days=[int(x) for x in scan_raw.get("weekday_sample_days", [])],
        weekend_sample_days=[int(x) for x in scan_raw.get("weekend_sample_days", [4])],
        include_holiday_combos=bool(scan_raw.get("include_holiday_combos", True)),
        request_timeout_seconds=float(scan_raw.get("request_timeout_seconds", 15.0)),
        cooldown_after_blocks=max(1, int(scan_raw.get("cooldown_after_blocks", 5))),
        circuit_breaker_threshold=max(2, int(scan_raw.get("circuit_breaker_threshold", 15))),
    )

    destinations: list[DestinationConfig] = []
    for d in raw.get("destinations", []) or []:
        code = str(d["code"]).upper()
        hol_durs_raw = d.get("holiday_trip_durations")
        hol_durs = [int(x) for x in hol_durs_raw] if hol_durs_raw else None
        if hol_durs is not None and any(x < 2 for x in hol_durs):
            raise ValueError(f"城市 {code} 的 holiday_trip_durations 必須 >= 2")
        destinations.append(
            DestinationConfig(
                code=code,
                name=str(d["name"]),
                country=str(d["country"]).upper(),
                airports=[str(a).upper() for a in d.get("airports", [code])],
                route_pairs=_build_route_pairs(d, general.origins),
                thresholds=_validate_thresholds(code, d.get("thresholds")),
                scan_combos=_parse_scan_combos(d.get("scan_combos"), code),
                holiday_trip_durations=hol_durs,
            )
        )

    _validate_config(general, scanner, destinations)

    hol_raw = raw.get("holidays", {}) or {}
    holidays_cfg = HolidaysConfig(
        min_consecutive_holiday_days=max(2, int(hol_raw.get("min_consecutive_holiday_days", 3))),
        custom_tw_holidays={str(k): str(v) for k, v in (hol_raw.get("custom_tw_holidays") or {}).items()},
        tw_makeup_workdays=[str(x) for x in (hol_raw.get("tw_makeup_workdays") or [])],
    )

    alert_raw = raw.get("alerts", {}) or {}
    report_web_url = str(alert_raw.get("report_web_url") or os.getenv("REPORT_WEB_URL", "")).strip()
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
        email_max_pto_days=min(general.max_pto_days, max(0, int(alert_raw.get("email_max_pto_days", general.max_pto_days)))),
        email_max_total_deals=max(1, int(alert_raw.get("email_max_total_deals", 5))),
        email_max_per_city=max(1, int(alert_raw.get("email_max_per_city", 1))),
        send_daily_digest_if_no_deals=bool(alert_raw.get("send_daily_digest_if_no_deals", True)),
        attach_html_report=bool(alert_raw.get("attach_html_report", False)),
        report_web_url=report_web_url,
        failure_alert_rate_threshold=min(1.0, max(0.1, float(alert_raw.get("failure_alert_rate_threshold", 0.50)))),
    )

    paths_raw = raw.get("paths", {}) or {}
    paths = PathsConfig(
        database=(root_dir / paths_raw.get("database", "data/flight_prices.db")).resolve(),
        reports_dir=(root_dir / paths_raw.get("reports_dir", "reports")).resolve(),
        logs_dir=(root_dir / paths_raw.get("logs_dir", "logs")).resolve(),
        reports_keep_count=max(1, int(paths_raw.get("reports_keep_count", 14))),
        db_retention_days=max(30, int(paths_raw.get("db_retention_days", 120))),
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
