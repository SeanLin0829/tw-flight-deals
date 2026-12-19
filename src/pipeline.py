"""機票監控掃描編排層 (ScanPipeline)：負責任務規劃、並發抓取、健康度守衛、報表產出、精準通知標記與 DB 清理。"""

from __future__ import annotations

import json
import logging
import random
import threading
import time
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from src.analyzer import AnalysisResult, EvaluatedOffer, evaluate_offers
from src.calendar_utils import HolidayCalendar
from src.clock import iso_taipei, now_taipei, parse_taipei_datetime, today_taipei
from src.config_loader import AppConfig, DestinationConfig
from src.database import FlightDatabase, NotifiedRecord
from src.fetcher import (
    FetchResult,
    FlightOffer,
    GoogleFlightsFetcher,
    PriceInsights,
    ReturnFlightOption,
)
from src.notifier import (
    send_daily_digest_email,
    send_deal_alert_email,
    send_error_alert_email,
)
from src.reporter import generate_reports

logger = logging.getLogger(__name__)


@dataclass
class ScanRunSummary:
    started_at: datetime
    finished_at: datetime
    queries_planned: int
    queries_executed: int
    queries_failed: int
    blocked_count: int
    circuit_tripped: bool
    status: str  # "ok" | "degraded" | "failed"
    exit_code: int
    analysis: AnalysisResult | None = None
    html_path: Path | None = None
    csv_path: Path | None = None
    emails_sent: int = 0
    email_mode: str = "未寄信"
    error_summary: str = ""
    pruned_snapshots: int = 0
    pruned_alerts: int = 0
    queries_empty: int = 0
    queries_skipped_empty: int = 0

    @property
    def duration_seconds(self) -> int:
        return max(0, int((self.finished_at - self.started_at).total_seconds()))


ScanTask = tuple[str, str, str, str, str, date, date]
_MIN_COVERAGE_FOR_LATEST_HTML = 0.80


def _to_rmq_cache_entry(
    task_key: str,
    *,
    max_stops: int | None,
    exclude_redeye: bool,
) -> tuple[str, str] | None:
    if not task_key.startswith("RMQ|"):
        return None
    parts = task_key.split("|", 3)
    if len(parts) != 4:
        return None
    origin, dest, dep_s, ret_s = parts
    ck = FlightDatabase.build_empty_cache_key(
        origin,
        dest,
        dep_s,
        ret_s,
        max_stops=max_stops,
        exclude_redeye=exclude_redeye,
    )
    return ck, dep_s


def _task_key(origin: str, dest: str, dep: date | str, ret: date | str) -> str:
    dep_s = dep.isoformat() if isinstance(dep, date) else str(dep)
    ret_s = ret.isoformat() if isinstance(ret, date) else str(ret)
    return f"{origin.upper()}|{dest.upper()}|{dep_s}|{ret_s}"


def _serialize_task(task: ScanTask) -> dict[str, str]:
    origin, dest, city_code, city_name, country, dep, ret = task
    return {
        "origin": origin,
        "dest": dest,
        "dest_city_code": city_code,
        "dest_city_name": city_name,
        "dest_country": country,
        "depart_date": dep.isoformat(),
        "return_date": ret.isoformat(),
    }


def _deserialize_task(raw: dict[str, Any]) -> ScanTask:
    return (
        str(raw["origin"]),
        str(raw["dest"]),
        str(raw["dest_city_code"]),
        str(raw["dest_city_name"]),
        str(raw["dest_country"]),
        date.fromisoformat(str(raw["depart_date"])),
        date.fromisoformat(str(raw["return_date"])),
    )


def load_tasks_file(path: Path) -> list[ScanTask]:
    """讀取補抓任務清單 JSON（供 --tasks-file 換新 IP 精準補抓）。"""
    raw = json.loads(path.read_text(encoding="utf-8"))
    items = raw.get("tasks", raw) if isinstance(raw, dict) else raw
    return [_deserialize_task(item) for item in items if isinstance(item, dict)]


def build_scan_tasks(
    config: AppConfig,
    calendar: HolidayCalendar,
    destinations: list[DestinationConfig],
    *,
    today: date | None = None,
    max_windows: int | None = None,
    shuffle: bool = True,
    shard_index: int = 0,
    shard_total: int = 1,
) -> list[ScanTask]:
    """依各城市個人化掃描矩陣建立查詢任務清單；支援決定性輪詢切分多片並於片內打散。"""
    ref_today = today or today_taipei()
    per_dest_lists: list[list[ScanTask]] = []
    for dest_cfg in destinations:
        default_windows = calendar.generate_search_windows_for_destination(config, dest_cfg, today=ref_today)
        if max_windows is not None and max_windows > 0:
            default_windows = default_windows[:max_windows]
        dest_tasks: list[ScanTask] = []
        for rp in dest_cfg.route_pairs:
            if rp.scan_combos:
                rp_windows = calendar.generate_search_windows_for_destination(
                    config,
                    dest_cfg,
                    today=ref_today,
                    scan_combos_override=rp.scan_combos,
                )
                if max_windows is not None and max_windows > 0:
                    rp_windows = rp_windows[:max_windows]
            else:
                rp_windows = default_windows
            for dep, ret in rp_windows:
                dest_tasks.append(
                    (rp.origin, rp.dest, dest_cfg.code, dest_cfg.name, dest_cfg.country, dep, ret)
                )
        if dest_tasks:
            per_dest_lists.append(dest_tasks)

    # 跨城市決定性輪詢交錯排列，確保多分片切分時每片都均攤所有城市（單片失效也不會讓單城消失）
    tasks: list[ScanTask] = []
    max_len = max((len(lst) for lst in per_dest_lists), default=0)
    for i in range(max_len):
        for lst in per_dest_lists:
            if i < len(lst):
                tasks.append(lst[i])

    if shard_total > 1:
        if not (0 <= shard_index < shard_total):
            raise ValueError(f"無效的分片參數：shard_index={shard_index}, shard_total={shard_total}")
        tasks = [t for idx, t in enumerate(tasks) if idx % shard_total == shard_index]

    if shuffle and len(tasks) > 1:
        random.shuffle(tasks)
    return tasks


@dataclass
class FetchBatchResult:
    """純抓取階段之結構化成果，供單機管線直接分析或跨機器分片 JSON 合併與補抓。"""

    started_at: datetime
    finished_at: datetime
    queries_planned: int
    queries_executed: int
    queries_failed: int
    blocked_count: int
    circuit_tripped: bool
    error_samples: list[str]
    offers: list[FlightOffer]
    succeeded_tasks: list[str] = field(default_factory=list)
    failed_tasks: list[dict[str, str]] = field(default_factory=list)
    ok_tasks: list[str] = field(default_factory=list)
    empty_tasks: list[str] = field(default_factory=list)
    skipped_empty_count: int = 0


def _serialize_offer(offer: FlightOffer) -> dict[str, Any]:
    data = asdict(offer)
    data["depart_date"] = offer.depart_date.isoformat()
    data["return_date"] = offer.return_date.isoformat()
    return data


def _deserialize_offer(raw: dict[str, Any]) -> FlightOffer:
    ins_raw = raw.get("price_insights")
    insights = PriceInsights(**ins_raw) if isinstance(ins_raw, dict) else None
    raw_segs = raw.get("outbound_segments") or ()
    outbound_segments = tuple(
        tuple(str(part) for part in seg)
        for seg in raw_segs
        if isinstance(seg, (list, tuple)) and len(seg) == 5
    )
    raw_rets = raw.get("return_options") or ()
    return_options = tuple(
        ReturnFlightOption(
            id=str(r["id"]),
            flight_no=str(r["flight_no"]),
            airline_name=str(r.get("airline_name", "")),
            depart_time=str(r["depart_time"]),
            arrival_time=str(r["arrival_time"]),
            next_day=bool(r.get("next_day", False)),
            duration_minutes=int(r.get("duration_minutes") or 0),
            price_delta=int(r.get("price_delta") or 0),
            is_base=bool(r.get("is_base", False)),
        )
        for r in raw_rets
        if isinstance(r, dict) and {"id", "flight_no", "depart_time", "arrival_time"} <= r.keys()
    )
    return FlightOffer(
        origin=str(raw["origin"]),
        dest=str(raw["dest"]),
        dest_city_code=str(raw["dest_city_code"]),
        dest_city_name=str(raw["dest_city_name"]),
        dest_country=str(raw["dest_country"]),
        depart_date=date.fromisoformat(str(raw["depart_date"])),
        return_date=date.fromisoformat(str(raw["return_date"])),
        airline_code=str(raw["airline_code"]),
        airline_name=str(raw["airline_name"]),
        airline_raw=str(raw["airline_raw"]),
        carrier_type=str(raw["carrier_type"]),
        price=int(raw["price"]),
        currency=str(raw["currency"]),
        depart_time=str(raw["depart_time"]),
        arrival_time=str(raw["arrival_time"]),
        duration_minutes=int(raw.get("duration_minutes", 0)),
        stops=int(raw.get("stops", 0)),
        is_best=bool(raw.get("is_best", False)),
        booking_url=str(raw.get("booking_url", "")),
        included_baggage_kg=int(raw.get("included_baggage_kg", 0)),
        baggage_multiplier=(
            float(raw["baggage_multiplier"]) if raw.get("baggage_multiplier") is not None else None
        ),
        price_insights=insights,
        outbound_segments=outbound_segments,  # type: ignore[arg-type]
        return_options=return_options,
    )


def dump_fetch_batch(batch: FetchBatchResult, output_path: Path) -> Path:
    """將分片抓取成果寫出為輕量 JSON（供 GitHub Actions 多 IP 平行分片與補抓上傳）。"""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": 2,
        "started_at": iso_taipei(batch.started_at),
        "finished_at": iso_taipei(batch.finished_at),
        "queries_planned": batch.queries_planned,
        "queries_executed": batch.queries_executed,
        "queries_failed": batch.queries_failed,
        "blocked_count": batch.blocked_count,
        "circuit_tripped": batch.circuit_tripped,
        "error_samples": list(batch.error_samples),
        "succeeded_tasks": list(batch.succeeded_tasks),
        "failed_tasks": list(batch.failed_tasks),
        "ok_tasks": list(batch.ok_tasks),
        "empty_tasks": list(batch.empty_tasks),
        "skipped_empty_count": int(batch.skipped_empty_count),
        "offers": [_serialize_offer(o) for o in batch.offers],
    }
    output_path.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return output_path


def _offer_dedup_key(offer: FlightOffer) -> tuple[str, str, date, date, str, str]:
    return (
        offer.origin,
        offer.dest,
        offer.depart_date,
        offer.return_date,
        offer.airline_name,
        offer.depart_time,
    )


def _merge_offer_if_better(
    best_by_key: dict[tuple[str, str, date, date, str, str], FlightOffer],
    offer: FlightOffer,
) -> None:
    """同航線/日期/航司/起飛時間去重：優先保留較低價；同價優先保留含 Price Insights 或最佳航班者。"""
    key = _offer_dedup_key(offer)
    prev = best_by_key.get(key)
    if prev is None:
        best_by_key[key] = offer
        return
    if offer.price < prev.price:
        best_by_key[key] = offer
        return
    if offer.price == prev.price:
        prev_score = (
            1 if prev.return_options else 0,
            1 if prev.outbound_segments else 0,
            1 if prev.price_insights is not None else 0,
            1 if prev.is_best else 0,
        )
        new_score = (
            1 if offer.return_options else 0,
            1 if offer.outbound_segments else 0,
            1 if offer.price_insights is not None else 0,
            1 if offer.is_best else 0,
        )
        if new_score > prev_score:
            best_by_key[key] = offer


def load_and_merge_shards(shard_paths: list[Path]) -> FetchBatchResult:
    """讀取並合併多個分片 JSON（含補抓輪次），以 Task-Key 歸約精準計算真實覆蓋率。"""
    valid_paths = sorted((p for p in shard_paths if p.is_file()), key=lambda p: str(p))
    if not valid_paths:
        now = now_taipei()
        return FetchBatchResult(
            started_at=now,
            finished_at=now,
            queries_planned=0,
            queries_executed=0,
            queries_failed=1,
            blocked_count=0,
            circuit_tripped=False,
            error_samples=["找不到任何有效的分片結果 JSON 檔"],
            offers=[],
        )

    started_list: list[datetime] = []
    finished_list: list[datetime] = []
    legacy_planned = 0
    legacy_executed = 0
    legacy_failed = 0
    blocked = 0
    circuit_tripped = False
    error_samples: list[str] = []
    best_offers_by_key: dict[tuple[str, str, date, date, str, str], FlightOffer] = {}
    succeeded_set: set[str] = set()
    ok_set: set[str] = set()
    empty_set: set[str] = set()
    skipped_empty_count = 0
    failed_map: dict[str, dict[str, str]] = {}
    has_task_tracking = False

    for path in valid_paths:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if raw.get("started_at"):
            started_list.append(parse_taipei_datetime(str(raw["started_at"])))
        if raw.get("finished_at"):
            finished_list.append(parse_taipei_datetime(str(raw["finished_at"])))
        legacy_planned += int(raw.get("queries_planned", 0))
        legacy_executed += int(raw.get("queries_executed", 0))
        legacy_failed += int(raw.get("queries_failed", 0))
        blocked += int(raw.get("blocked_count", 0))
        circuit_tripped = circuit_tripped or bool(raw.get("circuit_tripped", False))
        skipped_empty_count += int(raw.get("skipped_empty_count", 0))
        for sample in raw.get("error_samples", []):
            if sample and len(error_samples) < 10:
                error_samples.append(str(sample))

        raw_succ = raw.get("succeeded_tasks")
        raw_fail = raw.get("failed_tasks")
        if isinstance(raw_succ, list) or isinstance(raw_fail, list):
            if raw_succ or raw_fail:
                has_task_tracking = True
            for tk in raw_succ or []:
                succeeded_set.add(str(tk))
            for tk in raw.get("ok_tasks") or []:
                ok_set.add(str(tk))
            for tk in raw.get("empty_tasks") or []:
                empty_set.add(str(tk))
            for fitem in raw_fail or []:
                if isinstance(fitem, dict) and "origin" in fitem and "dest" in fitem:
                    tk = _task_key(fitem["origin"], fitem["dest"], fitem["depart_date"], fitem["return_date"])
                    failed_map[tk] = fitem

        for item in raw.get("offers", []):
            _merge_offer_if_better(best_offers_by_key, _deserialize_offer(item))

    # Task-Key 歸約：只要任一輪（首輪或補抓輪）成功，即從殘餘失敗清單中移除
    unresolved_failed = {tk: fitem for tk, fitem in failed_map.items() if tk not in succeeded_set}
    empty_set -= ok_set

    if has_task_tracking:
        unique_total = len(succeeded_set | set(unresolved_failed.keys()))
        planned = unique_total
        executed = unique_total
        failed = len(unresolved_failed)
    else:
        planned = legacy_planned
        executed = legacy_executed
        failed = legacy_failed

    now = now_taipei()
    return FetchBatchResult(
        started_at=min(started_list) if started_list else now,
        finished_at=max(finished_list) if finished_list else now,
        queries_planned=planned,
        queries_executed=executed,
        queries_failed=failed,
        blocked_count=blocked,
        circuit_tripped=circuit_tripped,
        error_samples=error_samples,
        offers=list(best_offers_by_key.values()),
        succeeded_tasks=sorted(succeeded_set),
        failed_tasks=list(unresolved_failed.values()),
        ok_tasks=sorted(ok_set),
        empty_tasks=sorted(empty_set),
        skipped_empty_count=skipped_empty_count,
    )


def prepare_backfill_plan(
    shard_paths: list[Path],
    backfill_dir: Path,
    *,
    min_fail_ratio: float = 0.03,
    max_tasks_per_shard: int = 95,
    max_backfill_shards: int = 6,
) -> dict[str, Any]:
    """彙整第一輪分片失敗任務，決定是否啟動換新 IP 條件式補抓並切分補抓任務檔。"""
    merged = load_and_merge_shards(shard_paths)
    total_planned = merged.queries_planned
    failed_tasks = list(merged.failed_tasks)
    failed_count = len(failed_tasks)
    fail_rate = (failed_count / total_planned) if total_planned > 0 else 0.0

    backfill_dir.mkdir(parents=True, exist_ok=True)
    should_backfill = failed_count > 0 and fail_rate > min_fail_ratio
    matrix_indices: list[int] = []

    if should_backfill:
        random.shuffle(failed_tasks)
        shard_count = min(
            max_backfill_shards,
            max(1, (failed_count + max_tasks_per_shard - 1) // max_tasks_per_shard),
        )
        buckets: list[list[dict[str, str]]] = [[] for _ in range(shard_count)]
        for idx, item in enumerate(failed_tasks):
            buckets[idx % shard_count].append(item)
        for s_idx, bucket in enumerate(buckets):
            if not bucket:
                continue
            out_file = backfill_dir / f"tasks-{s_idx}.json"
            out_file.write_text(
                json.dumps({"tasks": bucket}, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
            matrix_indices.append(s_idx)

    plan = {
        "should_backfill": bool(matrix_indices),
        "total_planned": total_planned,
        "failed_count": failed_count,
        "fail_rate": round(fail_rate, 4),
        "shard_count": len(matrix_indices),
        "matrix_indices": matrix_indices,
    }
    (backfill_dir / "plan.json").write_text(
        json.dumps(plan, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return plan


def run_fetch_only(
    config: AppConfig,
    *,
    selected_destinations: list[DestinationConfig] | None = None,
    explicit_tasks: list[ScanTask] | None = None,
    max_windows: int | None = None,
    today: date | None = None,
    fetcher: GoogleFlightsFetcher | None = None,
    shuffle_tasks: bool = True,
    shard_index: int = 0,
    shard_total: int = 1,
    retry_transient_data: bool = True,
    dump_path: Path | None = None,
    skip_empty_cache_keys: set[str] | None = None,
) -> FetchBatchResult:
    """只執行抓取階段（不寫入 SQLite、不寄信、不產報表），支援多片輪詢、指定補抓清單與輸出分片 JSON。"""
    ref_today = today or today_taipei()
    skipped_empty_count = 0
    if explicit_tasks is not None:
        tasks = list(explicit_tasks)
        if shuffle_tasks and len(tasks) > 1:
            random.shuffle(tasks)
        city_cnt = len({t[2] for t in tasks})
    else:
        calendar = HolidayCalendar(
            config.holidays,
            years=[ref_today.year, ref_today.year + 1, ref_today.year + 2],
        )
        destinations = selected_destinations if selected_destinations is not None else config.destinations
        tasks = build_scan_tasks(
            config,
            calendar,
            destinations,
            today=ref_today,
            max_windows=max_windows,
            shuffle=shuffle_tasks,
            shard_index=shard_index,
            shard_total=shard_total,
        )
        if skip_empty_cache_keys:
            filtered_tasks: list[ScanTask] = []
            for t in tasks:
                if t[0].upper() == "RMQ":
                    ck = FlightDatabase.build_empty_cache_key(
                        t[0],
                        t[1],
                        t[5],
                        t[6],
                        max_stops=config.general.max_stops,
                        exclude_redeye=config.general.exclude_redeye,
                    )
                    if ck in skip_empty_cache_keys:
                        skipped_empty_count += 1
                        continue
                filtered_tasks.append(t)
            tasks = filtered_tasks
        city_cnt = len(destinations)

    total_queries = len(tasks)
    shard_tag = f"（分片 {shard_index + 1}/{shard_total}）" if shard_total > 1 else ""
    skip_tag = f"，已依快取略過 {skipped_empty_count} 筆 RMQ 確認空查" if skipped_empty_count > 0 else ""
    logger.info(
        "開始掃描日韓泰越機票%s：%d 個城市，共計 %d 次查詢（請假 ≤ %d 天，排除紅眼：%s%s）...",
        shard_tag,
        city_cnt,
        total_queries,
        config.general.max_pto_days,
        "是" if config.general.exclude_redeye else "否",
        skip_tag,
    )

    started_at = now_taipei()
    shared_fetcher = fetcher or GoogleFlightsFetcher(
        config,
        retry_transient_data=retry_transient_data,
    )

    best_offers_by_key: dict[tuple[str, str, date, date, str, str], FlightOffer] = {}
    succeeded_tasks: list[str] = []
    ok_tasks: list[str] = []
    empty_tasks: list[str] = []
    failed_tasks: list[dict[str, str]] = []
    done = 0
    failed = 0
    blocked = 0
    error_samples: list[str] = []
    lock = threading.Lock()
    workers = max(1, config.scanner.concurrency)
    logger.info("啟用並行查詢數：%d", workers)

    def _run_one(task: ScanTask) -> tuple[ScanTask, FetchResult]:
        origin, dest, city_code, city_name, country, dep, ret = task
        res = shared_fetcher.fetch_route_result(
            origin=origin,
            dest=dest,
            dest_city_code=city_code,
            dest_city_name=city_name,
            dest_country=country,
            depart_date=dep,
            return_date=ret,
        )
        return task, res

    with ThreadPoolExecutor(max_workers=workers) as executor:
        future_to_task = {executor.submit(_run_one, t): t for t in tasks}
        for fut in as_completed(future_to_task):
            task = future_to_task[fut]
            try:
                _, res = fut.result()
                origin, dest, _, city_name, _, dep, ret = task
                tkey = _task_key(origin, dest, dep, ret)
                with lock:
                    done += 1
                    if res.status in ("blocked", "error", "circuit_open"):
                        failed += 1
                        failed_tasks.append(_serialize_task(task))
                        if res.status == "blocked":
                            blocked += 1
                        if res.error_message and len(error_samples) < 5:
                            error_samples.append(f"{origin}->{dest} {dep}: {res.error_message}")
                    else:
                        succeeded_tasks.append(tkey)
                        if res.status == "ok":
                            ok_tasks.append(tkey)
                        elif res.status == "empty":
                            empty_tasks.append(tkey)
                    for o in res.offers:
                        _merge_offer_if_better(best_offers_by_key, o)
                    if done % 25 == 0 or done == total_queries or done <= 3:
                        logger.info(
                            "進度 [%d/%d] %s -> %s (%s) %s~%s：狀態=%s，取得 %d 筆",
                            done,
                            total_queries,
                            origin,
                            dest,
                            city_name,
                            dep,
                            ret,
                            res.status,
                            len(res.offers),
                        )
            except Exception as exc:  # noqa: BLE001
                origin, dest, _, _, _, dep, _ = task
                with lock:
                    done += 1
                    failed += 1
                    failed_tasks.append(_serialize_task(task))
                    if len(error_samples) < 5:
                        error_samples.append(f"{origin}->{dest} {dep}: {exc}")
                logger.error("單筆任務執行發生未預期錯誤 (%s->%s %s)：%s", origin, dest, dep, exc)

    all_offers = list(best_offers_by_key.values())

    batch = FetchBatchResult(
        started_at=started_at,
        finished_at=now_taipei(),
        queries_planned=total_queries,
        queries_executed=done,
        queries_failed=failed,
        blocked_count=blocked,
        circuit_tripped=shared_fetcher.circuit_breaker.is_open,
        error_samples=error_samples,
        offers=all_offers,
        succeeded_tasks=succeeded_tasks,
        failed_tasks=failed_tasks,
        ok_tasks=ok_tasks,
        empty_tasks=empty_tasks,
        skipped_empty_count=skipped_empty_count,
    )
    if dump_path is not None:
        dump_fetch_batch(batch, dump_path)
        logger.info(
            "已輸出分片結果至 %s（%d 筆報價，成功 %d / 失敗 %d / 總計 %d）",
            dump_path,
            len(all_offers),
            len(succeeded_tasks),
            len(failed_tasks),
            total_queries,
        )
    return batch


def _return_fetch_key(offer: FlightOffer) -> tuple[str, str, date, date, tuple[tuple[str, str, str, str, str], ...]]:
    return (
        offer.origin,
        offer.dest,
        offer.depart_date,
        offer.return_date,
        offer.outbound_segments,
    )


def enrich_analysis_return_options(
    analysis: AnalysisResult,
    config: AppConfig,
    *,
    fetcher: GoogleFlightsFetcher | None = None,
    max_fetches: int = 80,
    max_options_per_offer: int = 6,
    max_elapsed_seconds: float = 180.0,
) -> AnalysisResult:
    """為精選達標特價自動補抓 Google Flights 第二步真實回程航班選項（對齊首屏主列、城市均衡、限額且軟降級）。"""
    all_deal_offers = [ev for ev in analysis.all_deals if ev.is_deal]
    candidates = [
        ev
        for ev in all_deal_offers
        if ev.offer.outbound_segments and not ev.offer.return_options
    ]
    if not candidates or max_fetches <= 0:
        return analysis

    # 與前端分組規則對齊：先按 (origin, dest, airline_name) 找出每個首屏主列代表
    def _lead_sort_key(ev: EvaluatedOffer) -> tuple[int, int, date]:
        return (ev.effective_price, ev.calendar_info.pto_days, ev.offer.depart_date)

    grouped_deals: dict[tuple[str, str, str], list[EvaluatedOffer]] = defaultdict(list)
    for ev in all_deal_offers:
        o = ev.offer
        grouped_deals[(o.origin, o.dest, o.airline_name)].append(ev)

    lead_items: list[EvaluatedOffer] = []
    secondary_items: list[EvaluatedOffer] = []
    for items in grouped_deals.values():
        items.sort(key=_lead_sort_key)
        lead = items[0]
        if lead.offer.outbound_segments and not lead.offer.return_options:
            lead_items.append(lead)
        for ch in items[1:]:
            if ch.offer.outbound_segments and not ch.offer.return_options:
                secondary_items.append(ch)

    by_city: dict[str, list[EvaluatedOffer]] = defaultdict(list)
    for ev in lead_items:
        by_city[ev.offer.dest_city_code].append(ev)

    sorted_cities = sorted(
        by_city.values(),
        key=lambda items: min(_lead_sort_key(x) for x in items),
    )
    city_queues: list[deque[EvaluatedOffer]] = []
    for items in sorted_cities:
        items.sort(key=_lead_sort_key)
        city_queues.append(deque(items[:3]))

    selected: list[tuple[tuple[Any, ...], FlightOffer]] = []
    seen_global: set[tuple[Any, ...]] = set()

    def _enqueue(ev: EvaluatedOffer) -> bool:
        if len(selected) >= max_fetches:
            return False
        fk = _return_fetch_key(ev.offer)
        if fk in seen_global:
            return False
        seen_global.add(fk)
        selected.append((fk, ev.offer))
        return True

    # 第一階段：城市均衡輪詢（每城先納前 3 組最便宜首屏主列）
    while len(selected) < max_fetches and city_queues:
        next_queues: list[deque[EvaluatedOffer]] = []
        for q in city_queues:
            if len(selected) >= max_fetches:
                break
            if q:
                _enqueue(q.popleft())
            if q:
                next_queues.append(q)
        city_queues = next_queues

    # 第二階段：全站剩餘首屏群組主列按價格由低至高補齊，剩餘額度再補同組其他日期
    for ev in sorted(lead_items, key=_lead_sort_key):
        if len(selected) >= max_fetches:
            break
        _enqueue(ev)
    for ev in sorted(secondary_items, key=_lead_sort_key):
        if len(selected) >= max_fetches:
            break
        _enqueue(ev)

    if not selected or max_elapsed_seconds <= 0 or (fetcher is not None and fetcher.circuit_breaker.is_open):
        return analysis

    active_fetcher = fetcher or GoogleFlightsFetcher(config, retry_transient_data=False)
    workers = min(2, max(1, config.scanner.concurrency))
    started = time.monotonic()
    results_by_key: dict[tuple[Any, ...], tuple[ReturnFlightOption, ...]] = {}
    attempted = 0

    with ThreadPoolExecutor(max_workers=workers) as executor:
        for start_idx in range(0, len(selected), workers):
            if active_fetcher.circuit_breaker.is_open or (time.monotonic() - started) >= max_elapsed_seconds:
                break
            chunk = selected[start_idx : start_idx + workers]
            fut_map = {
                executor.submit(
                    active_fetcher.fetch_return_options,
                    offer,
                    max_options=max_options_per_offer,
                ): fk
                for fk, offer in chunk
            }
            for fut in as_completed(fut_map):
                attempted += 1
                fk = fut_map[fut]
                try:
                    opts = fut.result()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("回程選項補抓非預期例外，將自動回退同日期比價：%s", exc)
                    opts = ()
                if opts:
                    results_by_key[fk] = opts

    logger.info(
        "達標特價回程航班補抓完成：成功 %d / 嘗試 %d 組（候選共 %d 筆，額度上限 %d）",
        len(results_by_key),
        attempted,
        len(candidates),
        max_fetches,
    )
    if not results_by_key:
        return analysis

    def _apply(evs: list[EvaluatedOffer]) -> list[EvaluatedOffer]:
        updated: list[EvaluatedOffer] = []
        for ev in evs:
            opts = results_by_key.get(_return_fetch_key(ev.offer))
            updated.append(replace(ev, offer=replace(ev.offer, return_options=opts)) if opts else ev)
        return updated

    return replace(
        analysis,
        evaluated_offers=_apply(analysis.evaluated_offers),
        all_deals=_apply(analysis.all_deals),
        deals_to_notify=_apply(analysis.deals_to_notify),
        by_airline={k: _apply(v) for k, v in analysis.by_airline.items()} if analysis.by_airline else {},
    )


def finalize_scan_pipeline(
    config: AppConfig,
    batch: FetchBatchResult,
    *,
    no_email: bool = False,
    dry_run: bool = False,
    today: date | None = None,
    db: FlightDatabase | None = None,
    fetcher: GoogleFlightsFetcher | None = None,
    enrich_returns: bool = True,
) -> ScanRunSummary:
    """接續抓取批次，執行健康度守衛、統一評級、寫入 SQLite、產報表與寄信。"""
    ref_today = today or today_taipei()
    calendar = HolidayCalendar(
        config.holidays,
        years=[ref_today.year, ref_today.year + 1, ref_today.year + 2],
    )
    database = db or FlightDatabase(config.paths.database)

    started_at = batch.started_at
    total_queries = batch.queries_planned
    done = batch.queries_executed
    failed = batch.queries_failed
    blocked = batch.blocked_count
    circuit_tripped = batch.circuit_tripped
    error_samples = batch.error_samples
    all_offers = batch.offers

    failure_rate = (failed / total_queries) if total_queries > 0 else 0.0
    if all_offers:
        insights_hits = sum(1 for o in all_offers if o.price_insights is not None)
        logger.info(
            "Google Price Insights 涵蓋：%d/%d 筆報價（%.1f%%）",
            insights_hits,
            len(all_offers),
            (insights_hits / len(all_offers)) * 100.0,
        )

    # 健康度守衛：全部抓取失敗或完全無報價且有錯誤時，保護舊 latest.html 不被覆蓋並發系統告警
    if (total_queries > 0 or failed > 0) and len(all_offers) == 0 and (failed > 0 or circuit_tripped):
        finished_at = now_taipei()
        err_summary = (
            f"本次 {total_queries} 次查詢全無有效報價（失敗 {failed} 次、封鎖 {blocked} 次、"
            f"熔斷={'是' if circuit_tripped else '否'}）。"
        )
        logger.error("掃描全面失敗，保留原有 reports/latest.html 不覆蓋：%s", err_summary)
        emails_sent = 0
        email_mode = "異常告警未寄出"
        if not no_email and not dry_run:
            try:
                if send_error_alert_email(
                    config,
                    title="機票抓取全面失敗（已保留舊報表）",
                    summary=err_summary,
                    details="\n".join(error_samples),
                ):
                    emails_sent = 1
                    email_mode = "已寄出系統異常告警信"
            except Exception as exc:  # noqa: BLE001
                logger.error("寄出系統異常告警信失敗：%s", exc)

        if not dry_run:
            database.record_scan_run(
                started_at=started_at,
                finished_at=finished_at,
                queries_executed=done,
                offers_found=0,
                deals_triggered=0,
                emails_sent=emails_sent,
                queries_failed=failed,
                blocked_count=blocked,
                status="failed",
                error_summary=err_summary,
            )
        return ScanRunSummary(
            started_at=started_at,
            finished_at=finished_at,
            queries_planned=total_queries,
            queries_executed=done,
            queries_failed=failed,
            blocked_count=blocked,
            circuit_tripped=circuit_tripped,
            status="failed",
            exit_code=2,
            emails_sent=emails_sent,
            email_mode=email_mode,
            error_summary=err_summary,
            queries_empty=len(batch.empty_tasks),
            queries_skipped_empty=batch.skipped_empty_count,
        )

    analysis = evaluate_offers(
        all_offers,
        config=config,
        calendar=calendar,
        db=database,
        now=now_taipei(),
        record_to_db=not dry_run,
    )

    win_start = ref_today + timedelta(days=config.general.min_days_ahead)
    win_end = ref_today + timedelta(days=config.general.max_days_ahead)
    long_weekends = calendar.find_tw_long_weekends(win_start, win_end)

    coverage_rate = (1.0 - failure_rate) if total_queries > 0 else 1.0
    update_latest_report = (
        (total_queries == 0 and batch.skipped_empty_count == 0)
        or (total_queries > 0 and coverage_rate >= _MIN_COVERAGE_FOR_LATEST_HTML)
    )
    if enrich_returns and (not dry_run) and update_latest_report and (not circuit_tripped):
        analysis = enrich_analysis_return_options(analysis, config, fetcher=fetcher)
    if not update_latest_report:
        logger.warning(
            "真實查詢覆蓋率僅 %.1f%%（低於 %.0f%% 門檻），僅保存歷史快照並保留既有 latest.html 不覆蓋線上看板。",
            coverage_rate * 100.0,
            _MIN_COVERAGE_FOR_LATEST_HTML * 100.0,
        )

    html_path, csv_path = generate_reports(
        analysis,
        reports_dir=config.paths.reports_dir,
        long_weekends=long_weekends,
        generated_at=now_taipei(),
        config=config,
        update_latest=update_latest_report,
    )

    emails_sent = 0
    email_mode = "未寄信"
    email_error = ""
    if not no_email and not dry_run:
        try:
            if analysis.deals_to_notify:
                sent_featured = send_deal_alert_email(
                    config,
                    analysis.deals_to_notify,
                    history_days=analysis.history_days_accumulated,
                    total_snapshots=analysis.total_snapshots_in_db,
                    html_report_path=html_path,
                )
                if sent_featured:
                    emails_sent = 1
                    email_mode = f"已寄出 Dusk 必搶快報（實寄 {len(sent_featured)} 筆）"
                    # 關鍵修復：只將「實際出現在 Email 內的 featured 卡片」標記為已通知！
                    database.mark_notified_bulk(
                        [
                            NotifiedRecord(
                                deal_key=deal.deal_key,
                                price=deal.offer.price,
                                origin=deal.offer.origin,
                                dest=deal.offer.dest,
                                depart_date=deal.offer.depart_date.isoformat(),
                                return_date=deal.offer.return_date.isoformat(),
                                airline_name=deal.offer.airline_name,
                            )
                            for deal in sent_featured
                        ]
                    )
            elif config.alerts.send_daily_digest_if_no_deals and analysis.evaluated_offers:
                sent = send_daily_digest_email(config, analysis, html_report_path=html_path)
                if sent:
                    emails_sent = 1
                    email_mode = "已寄出今日簡短日報（暫無新神票）"

            # 若覆蓋率低於 80% 或失敗率偏高（部分降級），額外補寄告警通知
            if (not update_latest_report) or (failure_rate >= config.alerts.failure_alert_rate_threshold):
                send_error_alert_email(
                    config,
                    title=f"抓取覆蓋率偏低（覆蓋 {coverage_rate * 100:.0f}% / 失敗 {failure_rate * 100:.0f}%）",
                    summary=(
                        f"共 {total_queries} 查詢中有 {failed} 次失敗（封鎖 {blocked} 次），仍取得 {len(all_offers)} 筆報價。"
                        + ("（已保護舊 latest.html 不覆蓋線上看板）" if not update_latest_report else "")
                    ),
                    details="\n".join(error_samples),
                )
        except Exception as exc:  # noqa: BLE001
            email_error = f"寄信失敗：{exc}"
            email_mode = f"寄信失敗（已保留報表與資料庫）"
            logger.error("Email 寄送階段發生例外（不中斷掃描落盤）：%s", exc)

    pruned_snaps, pruned_alerts = 0, 0
    finished_at = now_taipei()
    run_status = (
        "degraded"
        if ((not update_latest_report) or failure_rate >= config.alerts.failure_alert_rate_threshold or email_error)
        else "ok"
    )
    err_note = "; ".join(part for part in [email_error, "; ".join(error_samples[:2])] if part)

    if not dry_run:
        baseline_ok = sum(1 for k in batch.ok_tasks if k.startswith(("TPE|", "TSA|")))
        baseline_empty = sum(1 for k in batch.empty_tasks if k.startswith(("TPE|", "TSA|")))
        baseline_total = baseline_ok + baseline_empty
        baseline_ok_ratio = (baseline_ok / baseline_total) if baseline_total > 0 else 1.0
        sentinel_ok = (
            len(all_offers) > 0
            and not circuit_tripped
            and failure_rate < 0.05
            and (baseline_total == 0 or baseline_ok_ratio >= 0.85)
        )
        if sentinel_ok:
            rmq_ok_keys: list[str] = []
            for k in batch.ok_tasks:
                entry = _to_rmq_cache_entry(
                    k,
                    max_stops=config.general.max_stops,
                    exclude_redeye=config.general.exclude_redeye,
                )
                if entry is not None:
                    rmq_ok_keys.append(entry[0])
            rmq_empty_items: list[tuple[str, str]] = []
            for k in batch.empty_tasks:
                entry = _to_rmq_cache_entry(
                    k,
                    max_stops=config.general.max_stops,
                    exclude_redeye=config.general.exclude_redeye,
                )
                if entry is not None:
                    rmq_empty_items.append(entry)
            if rmq_ok_keys or rmq_empty_items:
                database.update_empty_task_cache(rmq_ok_keys, rmq_empty_items, today=ref_today)
        elif any(k.startswith("RMQ|") for k in batch.ok_tasks) or any(
            k.startswith("RMQ|") for k in batch.empty_tasks
        ):
            logger.warning(
                "未通過防毒化健康哨兵（失敗率 %.1f%%，TPE/TSA 有班率 %.1f%%），本次跳過更新 RMQ 空查快取。",
                failure_rate * 100.0,
                baseline_ok_ratio * 100.0,
            )

        database.record_scan_run(
            started_at=started_at,
            finished_at=finished_at,
            queries_executed=done,
            offers_found=len(analysis.evaluated_offers),
            deals_triggered=len(analysis.all_deals),
            emails_sent=emails_sent,
            queries_failed=failed,
            blocked_count=blocked,
            status=run_status,
            error_summary=err_note,
        )
        pruned_snaps, pruned_alerts = database.prune_old_data(
            retention_days=config.paths.db_retention_days,
            today=ref_today,
        )

    return ScanRunSummary(
        started_at=started_at,
        finished_at=finished_at,
        queries_planned=total_queries,
        queries_executed=done,
        queries_failed=failed,
        blocked_count=blocked,
        circuit_tripped=circuit_tripped,
        status=run_status,
        exit_code=0,
        analysis=analysis,
        html_path=html_path,
        csv_path=csv_path,
        emails_sent=emails_sent,
        email_mode=email_mode,
        error_summary=err_note,
        pruned_snapshots=pruned_snaps,
        pruned_alerts=pruned_alerts,
        queries_empty=len(batch.empty_tasks),
        queries_skipped_empty=batch.skipped_empty_count,
    )


def run_scan_pipeline(
    config: AppConfig,
    *,
    selected_destinations: list[DestinationConfig] | None = None,
    max_windows: int | None = None,
    no_email: bool = False,
    dry_run: bool = False,
    today: date | None = None,
    fetcher: GoogleFlightsFetcher | None = None,
    db: FlightDatabase | None = None,
    shuffle_tasks: bool = True,
) -> ScanRunSummary:
    """執行完整掃描管線並回傳結構化執行摘要（可獨立進行端對端整合測試）。"""
    ref_today = today or today_taipei()
    database = db or FlightDatabase(config.paths.database)
    skip_keys = database.get_skippable_empty_tasks(today=ref_today)
    batch = run_fetch_only(
        config,
        selected_destinations=selected_destinations,
        max_windows=max_windows,
        today=ref_today,
        fetcher=fetcher,
        shuffle_tasks=shuffle_tasks,
        skip_empty_cache_keys=skip_keys,
    )
    return finalize_scan_pipeline(
        config,
        batch,
        no_email=no_email,
        dry_run=dry_run,
        today=ref_today,
        db=database,
        fetcher=fetcher,
    )


def run_merge_pipeline(
    config: AppConfig,
    shard_paths: list[Path],
    *,
    no_email: bool = False,
    dry_run: bool = False,
    today: date | None = None,
    db: FlightDatabase | None = None,
    fetcher: GoogleFlightsFetcher | None = None,
    enrich_returns: bool = True,
) -> ScanRunSummary:
    """合併多個平行分片 JSON 檔，統一執行評級、寫入 SQLite、產報表與寄信。"""
    logger.info("合併 %d 個平行分片結果：%s", len(shard_paths), ", ".join(str(p) for p in shard_paths))
    batch = load_and_merge_shards(shard_paths)
    return finalize_scan_pipeline(
        config,
        batch,
        no_email=no_email,
        dry_run=dry_run,
        today=today,
        db=db,
        fetcher=fetcher,
        enrich_returns=enrich_returns,
    )
