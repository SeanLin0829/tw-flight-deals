"""SQLite 私人歷史票價資料庫：連線生命週期治理、版本化 Migration、每日去重統計與保留期限清理。"""

from __future__ import annotations

import bisect
import logging
import math
import sqlite3
import zlib
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterable, Iterator

from src.clock import iso_taipei, now_taipei, parse_taipei_datetime, today_taipei

logger = logging.getLogger(__name__)

CURRENT_SCHEMA_VERSION = 2


@dataclass(frozen=True)
class HistoricalStats:
    avg_price_30d: float | None
    min_price_30d: int | None
    sample_count: int
    distinct_scan_days: int = 0
    min_price_90d: int | None = None
    p5_price_90d: int | None = None
    p50_price_90d: int | None = None


@dataclass(frozen=True)
class HistoryOverview:
    distinct_scan_days: int
    total_snapshots: int


@dataclass(frozen=True)
class PriceSnapshotRow:
    scanned_at: str
    scan_date: str
    deal_key: str
    origin: str
    dest: str
    dest_city_code: str
    depart_date: str
    return_date: str
    airline_name: str
    carrier_type: str
    trip_category: str
    price: int
    currency: str
    depart_time: str = "--:--"
    arrival_time: str = "--:--"
    duration_minutes: int = 0

    def to_tuple(self) -> tuple:
        return (
            self.scanned_at,
            self.scan_date,
            self.deal_key,
            self.origin,
            self.dest,
            self.dest_city_code,
            self.depart_date,
            self.return_date,
            self.airline_name,
            self.carrier_type,
            self.trip_category,
            int(self.price),
            self.currency,
            self.depart_time,
            self.arrival_time,
            int(self.duration_minutes),
        )


@dataclass(frozen=True)
class NotifiedRecord:
    deal_key: str
    price: int
    origin: str
    dest: str
    depart_date: str
    return_date: str
    airline_name: str
    notified_at: datetime | None = None


EMPTY_HISTORICAL_STATS = HistoricalStats(
    avg_price_30d=None,
    min_price_30d=None,
    sample_count=0,
    distinct_scan_days=0,
    min_price_90d=None,
    p5_price_90d=None,
    p50_price_90d=None,
)


def _compute_stats_from_entries(
    entries: list[tuple[str, int]],
    *,
    cutoff_30d_date: str,
    percentile_q: float,
) -> HistoricalStats:
    """從 (scan_date, daily_min_price) 清單計算 HistoricalStats。"""
    if not entries:
        return EMPTY_HISTORICAL_STATS

    prices_long = sorted(p for _, p in entries)
    scan_days = {sd for sd, _ in entries if sd}
    prices_30d = [p for sd, p in entries if sd >= cutoff_30d_date]

    avg_30 = (sum(prices_30d) / len(prices_30d)) if prices_30d else None
    min_30 = min(prices_30d) if prices_30d else None

    return HistoricalStats(
        avg_price_30d=float(avg_30) if avg_30 is not None else None,
        min_price_30d=int(min_30) if min_30 is not None else None,
        sample_count=len(prices_30d),
        distinct_scan_days=len(scan_days),
        min_price_90d=prices_long[0],
        p5_price_90d=_percentile(prices_long, percentile_q),
        p50_price_90d=_percentile(prices_long, 0.50),
    )


class RouteHistoryIndex:
    """單次 SQL 預載之歷史票價記憶體索引，以 bisect 快速切出 ±30 天同檔期統計，消除 N+1 查詢。"""

    def __init__(
        self,
        buckets: dict[tuple[str, str, str], tuple[list[str], list[tuple[str, int]]]],
        *,
        cutoff_30d_date: str,
        percentile_q: float = 0.05,
    ) -> None:
        self._buckets = buckets
        self._cutoff_30d_date = cutoff_30d_date
        self._percentile_q = percentile_q
        self._full_stats_cache: dict[tuple[str, str, str], HistoricalStats] = {}
        self._seasonal_cache: dict[tuple[str, str, str, str], HistoricalStats] = {}

    def _get_full_stats(self, bucket_key: tuple[str, str, str]) -> HistoricalStats:
        cached = self._full_stats_cache.get(bucket_key)
        if cached is not None:
            return cached
        bucket = self._buckets.get(bucket_key)
        if not bucket:
            self._full_stats_cache[bucket_key] = EMPTY_HISTORICAL_STATS
            return EMPTY_HISTORICAL_STATS
        stats = _compute_stats_from_entries(
            bucket[1],
            cutoff_30d_date=self._cutoff_30d_date,
            percentile_q=self._percentile_q,
        )
        self._full_stats_cache[bucket_key] = stats
        return stats

    def get_stats(
        self,
        *,
        dest_city_code: str,
        carrier_type: str,
        trip_category: str,
        target_depart_date: date | str | None = None,
        depart_window_days: int = 30,
        min_seasonal_scan_days: int = 7,
    ) -> HistoricalStats:
        bucket_key = (dest_city_code.upper(), carrier_type, trip_category)
        bucket = self._buckets.get(bucket_key)
        if not bucket:
            return EMPTY_HISTORICAL_STATS

        if target_depart_date is None:
            return self._get_full_stats(bucket_key)

        target_dep = (
            date.fromisoformat(target_depart_date)
            if isinstance(target_depart_date, str)
            else target_depart_date
        )
        dep_iso = target_dep.isoformat()
        cache_key = (*bucket_key, dep_iso)
        cached = self._seasonal_cache.get(cache_key)
        if cached is not None:
            return cached

        dep_start = (target_dep - timedelta(days=depart_window_days)).isoformat()
        dep_end = (target_dep + timedelta(days=depart_window_days)).isoformat()
        depart_dates, entries = bucket
        lo = bisect.bisect_left(depart_dates, dep_start)
        hi = bisect.bisect_right(depart_dates, dep_end)
        if lo < hi:
            seasonal_entries = entries[lo:hi]
            seasonal_scan_days = {sd for sd, _ in seasonal_entries if sd}
            if len(seasonal_scan_days) >= min_seasonal_scan_days:
                stats = _compute_stats_from_entries(
                    seasonal_entries,
                    cutoff_30d_date=self._cutoff_30d_date,
                    percentile_q=self._percentile_q,
                )
                self._seasonal_cache[cache_key] = stats
                return stats

        stats = self._get_full_stats(bucket_key)
        self._seasonal_cache[cache_key] = stats
        return stats


def _percentile(sorted_vals: list[int], q: float) -> int | None:
    """從已排序整數清單計算線性插值百分位（0.0 ~ 1.0）。"""
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return int(sorted_vals[0])
    pos = max(0.0, min(1.0, q)) * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return int(sorted_vals[lo])
    frac = pos - lo
    return int(round(sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac))


def evaluate_notification_eligibility(
    *,
    last_record: tuple[datetime, int] | None,
    current_price: int,
    cooldown_hours: int,
    price_drop_renotify_twd: int,
    renotify_on_cooldown_expiry: bool = False,
    now: datetime | None = None,
) -> tuple[bool, str]:
    """純函式：依據前次通知紀錄判斷此筆必搶特價是否該寄出通知。"""
    if last_record is None:
        return True, "新發現必搶"

    ref_now = parse_taipei_datetime(iso_taipei(now))
    last_time, last_price = last_record

    if last_price - current_price >= price_drop_renotify_twd:
        return True, f"再降價 -{last_price - current_price:,} 元！"

    if renotify_on_cooldown_expiry and ref_now - last_time >= timedelta(hours=cooldown_hours):
        return True, "冷卻期滿持續特價"

    return False, "已通知過（無明顯再降價）"


class FlightDatabase:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        """安全連線管理：自動 commit/rollback，並於退出時確實關閉 SQLite 連線。"""
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout = 15000")
            conn.execute("PRAGMA foreign_keys = ON")
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._session() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS price_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scanned_at TEXT NOT NULL,
                    scan_date TEXT,
                    deal_key TEXT,
                    origin TEXT NOT NULL,
                    dest TEXT NOT NULL,
                    dest_city_code TEXT NOT NULL,
                    depart_date TEXT NOT NULL,
                    return_date TEXT NOT NULL,
                    airline_name TEXT NOT NULL,
                    carrier_type TEXT NOT NULL,
                    trip_category TEXT NOT NULL,
                    price INTEGER NOT NULL,
                    currency TEXT NOT NULL,
                    depart_time TEXT DEFAULT '--:--',
                    arrival_time TEXT DEFAULT '--:--',
                    duration_minutes INTEGER DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS alert_history (
                    deal_key TEXT PRIMARY KEY,
                    last_notified_at TEXT NOT NULL,
                    last_price INTEGER NOT NULL,
                    origin TEXT NOT NULL,
                    dest TEXT NOT NULL,
                    depart_date TEXT NOT NULL,
                    return_date TEXT NOT NULL,
                    airline_name TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS scan_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at TEXT NOT NULL,
                    finished_at TEXT NOT NULL,
                    queries_executed INTEGER NOT NULL,
                    offers_found INTEGER NOT NULL,
                    deals_triggered INTEGER NOT NULL,
                    emails_sent INTEGER NOT NULL,
                    queries_failed INTEGER DEFAULT 0,
                    blocked_count INTEGER DEFAULT 0,
                    duration_seconds INTEGER DEFAULT 0,
                    status TEXT DEFAULT 'ok',
                    error_summary TEXT DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS empty_task_cache (
                    task_key TEXT PRIMARY KEY,
                    depart_date TEXT NOT NULL,
                    consecutive_empty INTEGER NOT NULL,
                    last_empty_date TEXT NOT NULL,
                    next_probe_date TEXT NOT NULL
                );
                """
            )

            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if version < CURRENT_SCHEMA_VERSION:
                self._migrate_to_v2(conn)
                conn.execute(f"PRAGMA user_version = {CURRENT_SCHEMA_VERSION}")

            conn.executescript(
                """
                CREATE INDEX IF NOT EXISTS idx_snapshots_city_cat_date
                ON price_snapshots (dest_city_code, carrier_type, trip_category, scanned_at, price);

                CREATE INDEX IF NOT EXISTS idx_snapshots_deal_key_time
                ON price_snapshots (deal_key, scanned_at DESC, price);

                CREATE INDEX IF NOT EXISTS idx_snapshots_scan_date
                ON price_snapshots (scan_date);
                """
            )

    def _migrate_to_v2(self, conn: sqlite3.Connection) -> None:
        """平滑升級舊版資料庫至 Schema v2，移除冗餘索引並補齊時段與健康度欄位。"""
        snap_cols = {row["name"] for row in conn.execute("PRAGMA table_info(price_snapshots)").fetchall()}
        if "scan_date" not in snap_cols:
            conn.execute("ALTER TABLE price_snapshots ADD COLUMN scan_date TEXT")
        if "deal_key" not in snap_cols:
            conn.execute("ALTER TABLE price_snapshots ADD COLUMN deal_key TEXT")
        if "depart_time" not in snap_cols:
            conn.execute("ALTER TABLE price_snapshots ADD COLUMN depart_time TEXT DEFAULT '--:--'")
        if "arrival_time" not in snap_cols:
            conn.execute("ALTER TABLE price_snapshots ADD COLUMN arrival_time TEXT DEFAULT '--:--'")
        if "duration_minutes" not in snap_cols:
            conn.execute("ALTER TABLE price_snapshots ADD COLUMN duration_minutes INTEGER DEFAULT 0")

        conn.execute(
            """
            UPDATE price_snapshots
            SET scan_date = substr(scanned_at, 1, 10)
            WHERE scan_date IS NULL OR scan_date = ''
            """
        )
        conn.execute(
            """
            UPDATE price_snapshots
            SET deal_key = UPPER(origin) || '|' || UPPER(dest) || '|' || depart_date || '|' || return_date || '|' || airline_name
            WHERE deal_key IS NULL OR deal_key = ''
            """
        )

        # 移除全專案未曾查詢過的冗餘索引，縮小 DB 體積並加速寫入
        conn.execute("DROP INDEX IF EXISTS idx_snapshots_route_airline")

        run_cols = {row["name"] for row in conn.execute("PRAGMA table_info(scan_runs)").fetchall()}
        for col_name, col_def in (
            ("queries_failed", "INTEGER DEFAULT 0"),
            ("blocked_count", "INTEGER DEFAULT 0"),
            ("duration_seconds", "INTEGER DEFAULT 0"),
            ("status", "TEXT DEFAULT 'ok'"),
            ("error_summary", "TEXT DEFAULT ''"),
        ):
            if col_name not in run_cols:
                conn.execute(f"ALTER TABLE scan_runs ADD COLUMN {col_name} {col_def}")

    @staticmethod
    def build_deal_key(
        origin: str,
        dest: str,
        depart_date: str,
        return_date: str,
        airline_name: str,
    ) -> str:
        return f"{origin.upper()}|{dest.upper()}|{depart_date}|{return_date}|{airline_name}"

    def record_snapshot(
        self,
        *,
        origin: str,
        dest: str,
        dest_city_code: str,
        depart_date: str,
        return_date: str,
        airline_name: str,
        carrier_type: str,
        trip_category: str,
        price: int,
        currency: str,
        depart_time: str = "--:--",
        arrival_time: str = "--:--",
        duration_minutes: int = 0,
        scanned_at: datetime | None = None,
    ) -> None:
        ref = scanned_at or now_taipei()
        ts_iso = iso_taipei(ref)
        self.record_snapshots_bulk(
            [
                PriceSnapshotRow(
                    scanned_at=ts_iso,
                    scan_date=ts_iso[:10],
                    deal_key=self.build_deal_key(origin, dest, depart_date, return_date, airline_name),
                    origin=origin.upper(),
                    dest=dest.upper(),
                    dest_city_code=dest_city_code.upper(),
                    depart_date=depart_date,
                    return_date=return_date,
                    airline_name=airline_name,
                    carrier_type=carrier_type,
                    trip_category=trip_category,
                    price=int(price),
                    currency=currency.upper(),
                    depart_time=depart_time,
                    arrival_time=arrival_time,
                    duration_minutes=int(duration_minutes),
                )
            ]
        )

    def record_snapshots_bulk(
        self,
        rows: Iterable[PriceSnapshotRow | tuple],
    ) -> None:
        """單一交易批次寫入票價快照（支援 PriceSnapshotRow 與舊版 13 欄 tuple）。"""
        normalized: list[tuple] = []
        for item in rows:
            if isinstance(item, PriceSnapshotRow):
                normalized.append(item.to_tuple())
            elif len(item) == 13:
                normalized.append((*item, "--:--", "--:--", 0))
            else:
                normalized.append(tuple(item))
        if not normalized:
            return
        with self._session() as conn:
            conn.executemany(
                """
                INSERT INTO price_snapshots (
                    scanned_at, scan_date, deal_key, origin, dest, dest_city_code,
                    depart_date, return_date, airline_name, carrier_type,
                    trip_category, price, currency,
                    depart_time, arrival_time, duration_minutes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                normalized,
            )

    def get_history_overview(self) -> HistoryOverview:
        """回傳私人歷史資料庫目前累積的不重複掃描天數與總快照數。"""
        with self._session() as conn:
            row = conn.execute(
                """
                SELECT COUNT(DISTINCT scan_date) AS days, COUNT(*) AS cnt
                FROM price_snapshots
                """
            ).fetchone()
        if not row:
            return HistoryOverview(distinct_scan_days=0, total_snapshots=0)
        return HistoryOverview(
            distinct_scan_days=int(row["days"] or 0),
            total_snapshots=int(row["cnt"] or 0),
        )

    def load_route_history_index(
        self,
        *,
        days: int = 30,
        window_days: int = 90,
        percentile_q: float = 0.05,
        now: datetime | None = None,
    ) -> RouteHistoryIndex:
        """單一連線、單次 SQL 預載視窗內每日最低價歷史，供批次評估使用（消除 N+1 連線與 GROUP BY）。"""
        ref_now = parse_taipei_datetime(iso_taipei(now))
        cutoff_long = iso_taipei(ref_now - timedelta(days=max(days, window_days)))
        cutoff_30d_date = (ref_now - timedelta(days=days)).date().isoformat()
        before_iso = iso_taipei(ref_now)

        raw_buckets: dict[tuple[str, str, str], list[tuple[str, str, int]]] = defaultdict(list)
        with self._session() as conn:
            rows = conn.execute(
                """
                SELECT
                    dest_city_code,
                    carrier_type,
                    trip_category,
                    depart_date,
                    scan_date,
                    MIN(price) AS daily_min_price
                FROM price_snapshots
                WHERE scanned_at >= ?
                  AND scanned_at < ?
                GROUP BY dest_city_code, carrier_type, trip_category, depart_date, scan_date, deal_key
                """,
                (cutoff_long, before_iso),
            ).fetchall()
            for r in rows:
                bkey = (str(r["dest_city_code"]).upper(), str(r["carrier_type"]), str(r["trip_category"]))
                raw_buckets[bkey].append(
                    (
                        str(r["depart_date"] or ""),
                        str(r["scan_date"] or ""),
                        int(r["daily_min_price"]),
                    )
                )

        sorted_buckets: dict[tuple[str, str, str], tuple[list[str], list[tuple[str, int]]]] = {}
        for bkey, items in raw_buckets.items():
            items.sort(key=lambda x: x[0])
            sorted_buckets[bkey] = (
                [x[0] for x in items],
                [(x[1], x[2]) for x in items],
            )

        return RouteHistoryIndex(
            sorted_buckets,
            cutoff_30d_date=cutoff_30d_date,
            percentile_q=percentile_q,
        )

    def get_route_stats(
        self,
        *,
        dest_city_code: str,
        carrier_type: str,
        trip_category: str,
        days: int = 30,
        window_days: int = 90,
        percentile_q: float = 0.05,
        now: datetime | None = None,
        target_depart_date: date | str | None = None,
        depart_window_days: int = 30,
        min_seasonal_scan_days: int = 7,
    ) -> HistoricalStats:
        """取得同城市、同航空類型、同假別之歷史統計（優先比對目標出發日 ±30 天同檔期，樣本不足再退回 90 天全池）。"""
        ref_now = parse_taipei_datetime(iso_taipei(now))
        cutoff_long = iso_taipei(ref_now - timedelta(days=max(days, window_days)))
        cutoff_30d_date = (ref_now - timedelta(days=days)).date().isoformat()
        before_iso = iso_taipei(ref_now)
        city_upper = dest_city_code.upper()

        rows: list[sqlite3.Row] = []
        with self._session() as conn:
            if target_depart_date is not None:
                target_dep = (
                    date.fromisoformat(target_depart_date)
                    if isinstance(target_depart_date, str)
                    else target_depart_date
                )
                dep_start = (target_dep - timedelta(days=depart_window_days)).isoformat()
                dep_end = (target_dep + timedelta(days=depart_window_days)).isoformat()
                seasonal_rows = conn.execute(
                    """
                    SELECT scan_date, deal_key, MIN(price) AS daily_min_price
                    FROM price_snapshots
                    WHERE dest_city_code = ?
                      AND carrier_type = ?
                      AND trip_category = ?
                      AND depart_date >= ?
                      AND depart_date <= ?
                      AND scanned_at >= ?
                      AND scanned_at < ?
                    GROUP BY scan_date, deal_key
                    """,
                    (
                        city_upper,
                        carrier_type,
                        trip_category,
                        dep_start,
                        dep_end,
                        cutoff_long,
                        before_iso,
                    ),
                ).fetchall()
                seasonal_scan_days = {str(r["scan_date"]) for r in seasonal_rows if r["scan_date"]}
                if len(seasonal_scan_days) >= min_seasonal_scan_days:
                    rows = seasonal_rows

            if not rows:
                rows = conn.execute(
                    """
                    SELECT scan_date, deal_key, MIN(price) AS daily_min_price
                    FROM price_snapshots
                    WHERE dest_city_code = ?
                      AND carrier_type = ?
                      AND trip_category = ?
                      AND scanned_at >= ?
                      AND scanned_at < ?
                    GROUP BY scan_date, deal_key
                    """,
                    (
                        city_upper,
                        carrier_type,
                        trip_category,
                        cutoff_long,
                        before_iso,
                    ),
                ).fetchall()

        if not rows:
            return HistoricalStats(
                avg_price_30d=None,
                min_price_30d=None,
                sample_count=0,
                distinct_scan_days=0,
                min_price_90d=None,
                p5_price_90d=None,
                p50_price_90d=None,
            )

        prices_long = sorted(int(r["daily_min_price"]) for r in rows)
        scan_days = {str(r["scan_date"]) for r in rows if r["scan_date"]}
        prices_30d = [int(r["daily_min_price"]) for r in rows if str(r["scan_date"] or "") >= cutoff_30d_date]

        avg_30 = (sum(prices_30d) / len(prices_30d)) if prices_30d else None
        min_30 = min(prices_30d) if prices_30d else None

        return HistoricalStats(
            avg_price_30d=float(avg_30) if avg_30 is not None else None,
            min_price_30d=int(min_30) if min_30 is not None else None,
            sample_count=len(prices_30d),
            distinct_scan_days=len(scan_days),
            min_price_90d=prices_long[0],
            p5_price_90d=_percentile(prices_long, percentile_q),
            p50_price_90d=_percentile(prices_long, 0.50),
        )

    def get_latest_deal_snapshots_map(
        self,
        *,
        deal_keys: Iterable[str],
        before: datetime | None = None,
        lookback_days: int = 14,
    ) -> dict[str, tuple[int, datetime]]:
        """使用 Window Function 批次取得每組 deal_key 最近一次掃描之 (票價, 掃描時間)。"""
        unique_keys = list(dict.fromkeys(deal_keys))
        if not unique_keys:
            return {}
        ref_now = parse_taipei_datetime(iso_taipei(before))
        cutoff = iso_taipei(ref_now - timedelta(days=lookback_days))
        before_iso = iso_taipei(ref_now)

        result: dict[str, tuple[int, datetime]] = {}
        chunk_size = 400
        with self._session() as conn:
            for i in range(0, len(unique_keys), chunk_size):
                chunk = unique_keys[i : i + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""
                    SELECT deal_key, price, scanned_at
                    FROM (
                        SELECT
                            deal_key,
                            price,
                            scanned_at,
                            ROW_NUMBER() OVER (PARTITION BY deal_key ORDER BY scanned_at DESC, price ASC) AS rn
                        FROM price_snapshots
                        WHERE deal_key IN ({placeholders})
                          AND scanned_at >= ?
                          AND scanned_at < ?
                    )
                    WHERE rn = 1
                    """,
                    (*chunk, cutoff, before_iso),
                ).fetchall()
                for row in rows:
                    result[str(row["deal_key"])] = (
                        int(row["price"]),
                        parse_taipei_datetime(str(row["scanned_at"])),
                    )
        return result

    def get_latest_deal_prices_map(
        self,
        *,
        deal_keys: Iterable[str],
        before: datetime | None = None,
        lookback_days: int = 14,
    ) -> dict[str, int]:
        """向下相容介面：批次查詢每組 deal_key 最近一次票價。"""
        snaps = self.get_latest_deal_snapshots_map(
            deal_keys=deal_keys,
            before=before,
            lookback_days=lookback_days,
        )
        return {dk: price for dk, (price, _) in snaps.items()}

    def get_alert_history_map(self, deal_keys: Iterable[str]) -> dict[str, tuple[datetime, int]]:
        """批次查詢 alert_history，消除 evaluate_offers 迴圈內的 N+1 資料庫查詢。"""
        unique_keys = list(dict.fromkeys(deal_keys))
        if not unique_keys:
            return {}
        result: dict[str, tuple[datetime, int]] = {}
        chunk_size = 400
        with self._session() as conn:
            for i in range(0, len(unique_keys), chunk_size):
                chunk = unique_keys[i : i + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT deal_key, last_notified_at, last_price FROM alert_history WHERE deal_key IN ({placeholders})",
                    chunk,
                ).fetchall()
                for row in rows:
                    result[str(row["deal_key"])] = (
                        parse_taipei_datetime(str(row["last_notified_at"])),
                        int(row["last_price"]),
                    )
        return result

    def should_notify(
        self,
        *,
        deal_key: str,
        current_price: int,
        cooldown_hours: int,
        price_drop_renotify_twd: int,
        renotify_on_cooldown_expiry: bool = False,
        now: datetime | None = None,
    ) -> tuple[bool, str]:
        """判斷單筆特價是否應該發送通知。"""
        history = self.get_alert_history_map([deal_key])
        return evaluate_notification_eligibility(
            last_record=history.get(deal_key),
            current_price=current_price,
            cooldown_hours=cooldown_hours,
            price_drop_renotify_twd=price_drop_renotify_twd,
            renotify_on_cooldown_expiry=renotify_on_cooldown_expiry,
            now=now,
        )

    def mark_notified_bulk(self, records: Iterable[NotifiedRecord]) -> None:
        """單一交易批次更新 alert_history（僅標記實際出現在 Email 中的特價卡片）。"""
        payload = [
            (
                rec.deal_key,
                iso_taipei(rec.notified_at),
                int(rec.price),
                rec.origin.upper(),
                rec.dest.upper(),
                rec.depart_date,
                rec.return_date,
                rec.airline_name,
            )
            for rec in records
        ]
        if not payload:
            return
        with self._session() as conn:
            conn.executemany(
                """
                INSERT INTO alert_history (
                    deal_key, last_notified_at, last_price, origin, dest,
                    depart_date, return_date, airline_name
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(deal_key) DO UPDATE SET
                    last_notified_at = excluded.last_notified_at,
                    last_price = excluded.last_price
                """,
                payload,
            )

    def mark_notified(
        self,
        *,
        deal_key: str,
        price: int,
        origin: str,
        dest: str,
        depart_date: str,
        return_date: str,
        airline_name: str,
        notified_at: datetime | None = None,
    ) -> None:
        self.mark_notified_bulk(
            [
                NotifiedRecord(
                    deal_key=deal_key,
                    price=price,
                    origin=origin,
                    dest=dest,
                    depart_date=depart_date,
                    return_date=return_date,
                    airline_name=airline_name,
                    notified_at=notified_at,
                )
            ]
        )

    def prune_old_data(
        self,
        *,
        retention_days: int = 120,
        today: date | None = None,
        vacuum_threshold: int = 200,
    ) -> tuple[int, int]:
        """清理超期歷史快照與已過出發日的通知去重紀錄，必要時執行 VACUUM 壓縮檔案體積。"""
        ref_today = today or today_taipei()
        cutoff_scan_date = (ref_today - timedelta(days=max(30, retention_days))).isoformat()
        today_iso = ref_today.isoformat()

        with self._session() as conn:
            cur1 = conn.execute(
                "DELETE FROM price_snapshots WHERE scan_date < ?",
                (cutoff_scan_date,),
            )
            cur2 = conn.execute(
                "DELETE FROM alert_history WHERE depart_date < ?",
                (today_iso,),
            )
            conn.execute(
                "DELETE FROM empty_task_cache WHERE depart_date < ?",
                (today_iso,),
            )
            pruned_snaps = int(cur1.rowcount or 0)
            pruned_alerts = int(cur2.rowcount or 0)

        if pruned_snaps + pruned_alerts >= vacuum_threshold:
            conn = sqlite3.connect(self.db_path, timeout=30.0)
            try:
                conn.execute("PRAGMA busy_timeout = 15000")
                conn.execute("VACUUM")
            finally:
                conn.close()
            logger.info(
                "資料庫已清理 %d 筆超期快照與 %d 筆過期通知紀錄並完成 VACUUM。",
                pruned_snaps,
                pruned_alerts,
            )
        return pruned_snaps, pruned_alerts

    def record_scan_run(
        self,
        *,
        started_at: datetime,
        finished_at: datetime,
        queries_executed: int,
        offers_found: int,
        deals_triggered: int,
        emails_sent: int,
        queries_failed: int = 0,
        blocked_count: int = 0,
        status: str = "ok",
        error_summary: str = "",
    ) -> None:
        duration_sec = max(0, int((finished_at - started_at).total_seconds()))
        with self._session() as conn:
            conn.execute(
                """
                INSERT INTO scan_runs (
                    started_at, finished_at, queries_executed,
                    offers_found, deals_triggered, emails_sent,
                    queries_failed, blocked_count, duration_seconds,
                    status, error_summary
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    iso_taipei(started_at),
                    iso_taipei(finished_at),
                    int(queries_executed),
                    int(offers_found),
                    int(deals_triggered),
                    int(emails_sent),
                    int(queries_failed),
                    int(blocked_count),
                    duration_sec,
                    status,
                    error_summary[:500],
                ),
            )

    @staticmethod
    def build_empty_cache_key(
        origin: str,
        dest: str,
        depart_date: date | str,
        return_date: date | str,
        *,
        max_stops: int | None,
        exclude_redeye: bool,
    ) -> str:
        """建立含篩選條件指紋的空查快取鍵值（變更直飛或紅眼設定後自動失效）。"""
        dep_s = depart_date.isoformat() if isinstance(depart_date, date) else str(depart_date)
        ret_s = return_date.isoformat() if isinstance(return_date, date) else str(return_date)
        stops_tag = "any" if max_stops is None else str(max_stops)
        redeye_tag = "1" if exclude_redeye else "0"
        return f"{origin.upper()}|{dest.upper()}|{dep_s}|{ret_s}|s{stops_tag}|re{redeye_tag}"

    def get_skippable_empty_tasks(
        self,
        *,
        today: date | None = None,
        min_consecutive: int = 2,
    ) -> set[str]:
        """取得已達連續空查門檻且尚未到下次重探日的快取鍵集合。"""
        ref_today = today or today_taipei()
        today_iso = ref_today.isoformat()
        with self._session() as conn:
            rows = conn.execute(
                """
                SELECT task_key
                FROM empty_task_cache
                WHERE consecutive_empty >= ? AND next_probe_date > ?
                """,
                (max(1, int(min_consecutive)), today_iso),
            ).fetchall()
        return {str(row["task_key"]) for row in rows}

    def update_empty_task_cache(
        self,
        ok_keys: Iterable[str],
        empty_items: Iterable[tuple[str, str]],
        *,
        today: date | None = None,
        ttl_days: int = 7,
        min_consecutive: int = 2,
    ) -> None:
        """單一交易更新空查快取：有班立即清除恢復日掃；連續空查以 CRC32 交錯 7 天重探。"""
        ref_today = today or today_taipei()
        today_iso = ref_today.isoformat()
        ttl = max(1, int(ttl_days))
        min_cnt = max(1, int(min_consecutive))

        uniq_ok = list(dict.fromkeys(str(k) for k in ok_keys if k))
        ok_set = set(uniq_ok)
        uniq_empty: dict[str, str] = {}
        for key, dep in empty_items:
            if key and str(key) not in ok_set:
                uniq_empty[str(key)] = dep.isoformat() if isinstance(dep, date) else str(dep)

        if not uniq_ok and not uniq_empty:
            return

        batch_size = 400
        with self._session() as conn:
            for i in range(0, len(uniq_ok), batch_size):
                chunk = uniq_ok[i : i + batch_size]
                placeholders = ",".join("?" for _ in chunk)
                conn.execute(
                    f"DELETE FROM empty_task_cache WHERE task_key IN ({placeholders})",
                    tuple(chunk),
                )

            if uniq_empty:
                empty_keys = list(uniq_empty.keys())
                prev_counts: dict[str, int] = {}
                for i in range(0, len(empty_keys), batch_size):
                    chunk = empty_keys[i : i + batch_size]
                    placeholders = ",".join("?" for _ in chunk)
                    rows = conn.execute(
                        f"SELECT task_key, consecutive_empty FROM empty_task_cache WHERE task_key IN ({placeholders})",
                        tuple(chunk),
                    ).fetchall()
                    for row in rows:
                        prev_counts[str(row["task_key"])] = int(row["consecutive_empty"])

                upsert_rows: list[tuple[str, str, int, str, str]] = []
                for key, dep_iso in uniq_empty.items():
                    new_cnt = prev_counts.get(key, 0) + 1
                    if new_cnt < min_cnt:
                        next_probe = ref_today + timedelta(days=1)
                    elif new_cnt == min_cnt:
                        offset = 1 + (zlib.crc32(key.encode("utf-8")) % ttl)
                        next_probe = ref_today + timedelta(days=offset)
                    else:
                        next_probe = ref_today + timedelta(days=ttl)
                    upsert_rows.append((key, dep_iso, new_cnt, today_iso, next_probe.isoformat()))

                conn.executemany(
                    """
                    INSERT INTO empty_task_cache (
                        task_key, depart_date, consecutive_empty, last_empty_date, next_probe_date
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(task_key) DO UPDATE SET
                        depart_date = excluded.depart_date,
                        consecutive_empty = excluded.consecutive_empty,
                        last_empty_date = excluded.last_empty_date,
                        next_probe_date = excluded.next_probe_date
                    """,
                    upsert_rows,
                )
