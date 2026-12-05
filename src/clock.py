"""統一台北時區 (Asia/Taipei) 時間與航班起飛時段判斷工具。"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    TAIPEI_TZ = ZoneInfo("Asia/Taipei")
except ZoneInfoNotFoundError:
    # Windows 環境若未安裝 tzdata，台灣全年固定 UTC+8（無夏令時間）
    TAIPEI_TZ = timezone(timedelta(hours=8), name="Asia/Taipei")


def now_taipei() -> datetime:
    """回傳目前台北時區之 timezone-aware datetime。"""
    return datetime.now(TAIPEI_TZ)


def today_taipei() -> date:
    """回傳目前台北時區之日期。"""
    return now_taipei().date()


def iso_taipei(dt: datetime | None = None) -> str:
    """將 datetime 轉為台北時區 ISO-8601 字串（含 +08:00 偏移，精確至秒）。"""
    target = now_taipei() if dt is None else dt
    if target.tzinfo is None:
        target = target.replace(tzinfo=TAIPEI_TZ)
    else:
        target = target.astimezone(TAIPEI_TZ)
    return target.isoformat(timespec="seconds")


def parse_taipei_datetime(iso_str: str) -> datetime:
    """解析資料庫中的 ISO 時間字串（向下相容舊版 naive 字串，一律歸一至台北時區）。"""
    dt = datetime.fromisoformat(iso_str)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=TAIPEI_TZ)
    return dt.astimezone(TAIPEI_TZ)


def parse_time_hour(time_str: str | None) -> int | None:
    """從 HH:MM 字串安全解析小時數（0..23）；缺失或無效格式回傳 None。"""
    if not time_str or ":" not in time_str or "--" in time_str:
        return None
    parts = time_str.strip().split(":", 1)
    try:
        hour = int(parts[0])
        minute = int(parts[1])
    except ValueError:
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour


def is_redeye_departure(time_str: str | None, start_hour: int = 0, end_hour: int = 6) -> bool:
    """判斷起飛時間是否屬於紅眼時段（預設 00:00–05:59）。缺失時間回傳 False。"""
    hour = parse_time_hour(time_str)
    if hour is None:
        return False
    if start_hour <= end_hour:
        return start_hour <= hour < end_hour
    return hour >= start_hour or hour < end_hour


def is_evening_departure(time_str: str | None, start_hour: int = 18) -> bool:
    """判斷起飛時間是否屬於晚去時段（預設 18:00–23:59）。缺失時間回傳 False。"""
    hour = parse_time_hour(time_str)
    if hour is None:
        return False
    return hour >= start_hour


def classify_departure_slot(time_str: str | None) -> tuple[str, str]:
    """將去程起飛時間歸類為時段代碼與繁中標籤。"""
    hour = parse_time_hour(time_str)
    if hour is None:
        return "unknown", "時段未知"
    if 0 <= hour < 6:
        return "redeye", "紅眼"
    if 6 <= hour < 12:
        return "morning", "早去"
    if 12 <= hour < 18:
        return "afternoon", "午去"
    return "evening", "晚去"


def departure_slot_group(time_str: str | None) -> str:
    """供航司班次去重使用的粗分時段：區分日間黃金班 (daytime) 與晚班 (evening)／紅眼 (redeye)。"""
    hour = parse_time_hour(time_str)
    if hour is None:
        return "daytime"
    if 0 <= hour < 6:
        return "redeye"
    if 6 <= hour < 16:
        return "daytime"
    return "evening"
