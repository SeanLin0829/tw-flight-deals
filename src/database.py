"""SQLite 私人歷史票價資料庫：記錄每日票價快照、計算 90 天歷史新低／P5 百分位與同班次跳水，並處理去重通知。"""

from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable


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


class FlightDatabase:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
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
                    currency TEXT NOT NULL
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
                    emails_sent INTEGER NOT NULL
                );
                """
            )

            # 舊版資料庫平滑遷移：補上 scan_date 與 deal_key 欄位並回填既有快照
            existing_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(price_snapshots)").fetchall()
            }
            if "scan_date" not in existing_cols:
                conn.execute("ALTER TABLE price_snapshots ADD COLUMN scan_date TEXT")
            if "deal_key" not in existing_cols:
                conn.execute("ALTER TABLE price_snapshots ADD COLUMN deal_key TEXT")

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

            conn.executescript(
                """
                CREATE INDEX IF NOT EXISTS idx_snapshots_route_airline
                ON price_snapshots (origin, dest, airline_name, trip_category, scanned_at);

                CREATE INDEX IF NOT EXISTS idx_snapshots_city_cat_date
                ON price_snapshots (dest_city_code, carrier_type, trip_category, scanned_at, price);

                CREATE INDEX IF NOT EXISTS idx_snapshots_deal_key_time
                ON price_snapshots (deal_key, scanned_at DESC);

                CREATE INDEX IF NOT EXISTS idx_snapshots_scan_date
                ON price_snapshots (scan_date);
                """
            )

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
        scanned_at: datetime | None = None,
    ) -> None:
        ref = scanned_at or datetime.now()
        self.record_snapshots_bulk(
            [
                (
                    ref.isoformat(timespec="seconds"),
                    ref.date().isoformat(),
                    self.build_deal_key(origin, dest, depart_date, return_date, airline_name),
                    origin.upper(),
                    dest.upper(),
                    dest_city_code.upper(),
                    depart_date,
                    return_date,
                    airline_name,
                    carrier_type,
                    trip_category,
                    int(price),
                    currency.upper(),
                )
            ]
        )

    def record_snapshots_bulk(
        self,
        rows: Iterable[tuple[str, str, str, str, str, str, str, str, str, str, str, int, str]],
    ) -> None:
        """單一交易批次寫入票價快照，避免大量單筆 commit 造成磁碟 I/O 瓶頸。"""
        row_list = list(rows)
        if not row_list:
            return
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO price_snapshots (
                    scanned_at, scan_date, deal_key, origin, dest, dest_city_code,
                    depart_date, return_date, airline_name, carrier_type,
                    trip_category, price, currency
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                row_list,
            )

    def get_history_overview(self) -> HistoryOverview:
        """回傳私人歷史資料庫目前累積的不重複掃描天數與總快照數。"""
        with self._connect() as conn:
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
    ) -> HistoricalStats:
        """取得同城市、同航空類型、同假別近 30 天均價與近 90 天歷史新低／P5／P50／有效掃描天數。"""
        ref_now = now or datetime.now()
        cutoff_long = (ref_now - timedelta(days=max(days, window_days))).isoformat(timespec="seconds")
        cutoff_30d = (ref_now - timedelta(days=days)).isoformat(timespec="seconds")

        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT price, scanned_at, scan_date
                FROM price_snapshots
                WHERE dest_city_code = ?
                  AND carrier_type = ?
                  AND trip_category = ?
                  AND scanned_at >= ?
                  AND scanned_at < ?
                ORDER BY price ASC
                """,
                (
                    dest_city_code.upper(),
                    carrier_type,
                    trip_category,
                    cutoff_long,
                    ref_now.isoformat(timespec="seconds"),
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

        prices_long = [int(r["price"]) for r in rows]
        scan_days = {str(r["scan_date"] or r["scanned_at"][:10]) for r in rows}
        prices_30d = [int(r["price"]) for r in rows if str(r["scanned_at"]) >= cutoff_30d]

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

    def get_latest_deal_prices_map(
        self,
        *,
        deal_keys: Iterable[str],
        before: datetime | None = None,
        lookback_days: int = 14,
    ) -> dict[str, int]:
        """批次查詢每組 deal_key 在本次掃描之前的最近一次票價，用於偵測單日跳水。"""
        unique_keys = list(dict.fromkeys(deal_keys))
        if not unique_keys:
            return {}
        ref_now = before or datetime.now()
        cutoff = (ref_now - timedelta(days=lookback_days)).isoformat(timespec="seconds")
        before_iso = ref_now.isoformat(timespec="seconds")

        result: dict[str, int] = {}
        chunk_size = 400
        with self._connect() as conn:
            for i in range(0, len(unique_keys), chunk_size):
                chunk = unique_keys[i : i + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""
                    SELECT deal_key, price, scanned_at
                    FROM price_snapshots
                    WHERE deal_key IN ({placeholders})
                      AND scanned_at >= ?
                      AND scanned_at < ?
                    ORDER BY deal_key ASC, scanned_at DESC
                    """,
                    (*chunk, cutoff, before_iso),
                ).fetchall()
                for row in rows:
                    dk = str(row["deal_key"])
                    if dk not in result:
                        result[dk] = int(row["price"])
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
        """判斷此筆特價是否應該發送通知（新發現 / 再降價達標；預設關閉冷卻期滿盲目重寄）。"""
        ref_now = now or datetime.now()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT last_notified_at, last_price FROM alert_history WHERE deal_key = ?",
                (deal_key,),
            ).fetchone()

        if row is None:
            return True, "新發現必搶"

        last_time = datetime.fromisoformat(row["last_notified_at"])
        last_price = int(row["last_price"])

        if last_price - current_price >= price_drop_renotify_twd:
            return True, f"再降價 -{last_price - current_price:,} 元！"

        if renotify_on_cooldown_expiry and ref_now - last_time >= timedelta(hours=cooldown_hours):
            return True, "冷卻期滿持續特價"

        return False, "已通知過（無明顯再降價）"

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
        ts = (notified_at or datetime.now()).isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO alert_history (
                    deal_key, last_notified_at, last_price, origin, dest,
                    depart_date, return_date, airline_name
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(deal_key) DO UPDATE SET
                    last_notified_at = excluded.last_notified_at,
                    last_price = excluded.last_price
                """,
                (
                    deal_key,
                    ts,
                    int(price),
                    origin.upper(),
                    dest.upper(),
                    depart_date,
                    return_date,
                    airline_name,
                ),
            )

    def record_scan_run(
        self,
        *,
        started_at: datetime,
        finished_at: datetime,
        queries_executed: int,
        offers_found: int,
        deals_triggered: int,
        emails_sent: int,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO scan_runs (
                    started_at, finished_at, queries_executed,
                    offers_found, deals_triggered, emails_sent
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    started_at.isoformat(timespec="seconds"),
                    finished_at.isoformat(timespec="seconds"),
                    queries_executed,
                    offers_found,
                    deals_triggered,
                    emails_sent,
                ),
            )
