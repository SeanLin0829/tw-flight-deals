"""台灣與日韓假日／連假判斷、請假天數 (PTO) 計算與未來三個月智慧日期組合規劃器。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

import holidays

from src.config_loader import AppConfig, HolidaysConfig


@dataclass(frozen=True)
class LongWeekend:
    start_date: date
    end_date: date
    name: str
    length: int


@dataclass(frozen=True)
class TripCalendarInfo:
    depart_date: date
    return_date: date
    total_days: int
    trip_category: str          # "weekday" | "weekend" | "holiday"
    holiday_label: str          # 例如 "平日"、"週末"、"農曆春節連假"、"228連假"
    pto_days: int               # 行程中需請假的台灣上班日數
    tw_holidays: list[str]      # 涵蓋的台灣國定假日名稱
    dest_holidays: list[str]    # 涵蓋的目的地 (日/韓) 國定假日名稱

    @property
    def trip_category_zh(self) -> str:
        mapping = {
            "holiday": "台灣連假",
            "weekend": "週末",
            "weekday": "平日",
        }
        return mapping.get(self.trip_category, "平日")


class HolidayCalendar:
    """整合台灣、日本、韓國國定假日與自訂連假／補班日。"""

    def __init__(self, holidays_cfg: HolidaysConfig, years: list[int] | None = None) -> None:
        self.cfg = holidays_cfg
        if years is None:
            today = date.today()
            years = [today.year, today.year + 1, today.year + 2]
        self._years = sorted(set(years))

        self._tw_base = holidays.country_holidays("TW", years=self._years)
        self._jp_base = holidays.country_holidays("JP", years=self._years)
        self._kr_base = holidays.country_holidays("KR", years=self._years)

        self._custom_tw: dict[date, str] = {}
        for ds, name in holidays_cfg.custom_tw_holidays.items():
            try:
                self._custom_tw[date.fromisoformat(ds)] = name
            except ValueError:
                continue

        self._makeup_workdays: set[date] = set()
        for ds in holidays_cfg.tw_makeup_workdays:
            try:
                self._makeup_workdays.add(date.fromisoformat(ds))
            except ValueError:
                continue

    def get_tw_holiday_name(self, d: date) -> str | None:
        if d in self._makeup_workdays:
            return None
        if d in self._custom_tw:
            return self._custom_tw[d]
        name = self._tw_base.get(d)
        return str(name) if name else None

    def get_dest_holiday_name(self, d: date, country: str) -> str | None:
        c = country.upper()
        if c == "JP":
            name = self._jp_base.get(d)
            return translate_dest_holiday(str(name), "JP") if name else None
        if c == "KR":
            name = self._kr_base.get(d)
            return translate_dest_holiday(str(name), "KR") if name else None
        return None

    def is_tw_day_off(self, d: date) -> bool:
        if d in self._makeup_workdays:
            return False
        if self.get_tw_holiday_name(d) is not None:
            return True
        return d.weekday() >= 5  # 週六 (5) 或 週日 (6)

    def find_tw_long_weekends(self, start: date, end: date) -> list[LongWeekend]:
        """找出區間內所有連續放假 >= min_consecutive_holiday_days 且包含國定假日的台灣連假。"""
        # 往前後多看 10 天以完整偵測跨界連假
        scan_start = start - timedelta(days=10)
        scan_end = end + timedelta(days=10)

        blocks: list[list[date]] = []
        current: list[date] = []
        cur = scan_start
        while cur <= scan_end:
            if self.is_tw_day_off(cur):
                current.append(cur)
            else:
                if current:
                    blocks.append(current)
                    current = []
            cur += timedelta(days=1)
        if current:
            blocks.append(current)

        result: list[LongWeekend] = []
        min_len = self.cfg.min_consecutive_holiday_days
        for blk in blocks:
            if len(blk) < min_len:
                continue
            names: list[str] = []
            for d in blk:
                h = self.get_tw_holiday_name(d)
                if h and h not in names:
                    names.append(h)
            if not names:
                continue
            # 只保留與目標區間有重疊的連假
            if blk[-1] < start or blk[0] > end:
                continue
            label = _simplify_holiday_label(names)
            result.append(
                LongWeekend(
                    start_date=blk[0],
                    end_date=blk[-1],
                    name=label,
                    length=len(blk),
                )
            )
        return result

    def classify_trip(self, depart: date, ret: date, dest_country: str) -> TripCalendarInfo:
        """分析某組去回日期的假日分類、台灣連假名稱、日韓當地假日與需請假天數。"""
        if ret < depart:
            raise ValueError("回程日期不可早於出發日期")

        total_days = (ret - depart).days + 1
        pto_days = 0
        has_weekend = False
        tw_holidays: list[str] = []
        dest_holidays: list[str] = []

        cur = depart
        while cur <= ret:
            tw_name = self.get_tw_holiday_name(cur)
            if tw_name and tw_name not in tw_holidays:
                tw_holidays.append(tw_name)

            if not self.is_tw_day_off(cur):
                pto_days += 1
            elif cur.weekday() >= 5:
                has_weekend = True

            dest_name = self.get_dest_holiday_name(cur, dest_country)
            if dest_name and dest_name not in dest_holidays:
                dest_holidays.append(dest_name)

            cur += timedelta(days=1)

        long_weekends = self.find_tw_long_weekends(depart, ret)
        overlapping_lw: LongWeekend | None = None
        for lw in long_weekends:
            overlap_start = max(depart, lw.start_date)
            overlap_end = min(ret, lw.end_date)
            overlap_days = (overlap_end - overlap_start).days + 1
            if overlap_days >= 2 or any(
                lw.start_date <= depart + timedelta(days=i) <= lw.end_date
                and self.get_tw_holiday_name(depart + timedelta(days=i)) is not None
                for i in range(total_days)
            ):
                overlapping_lw = lw
                break

        # 防呆：若需請假 > 3 天（例如週一去週五回僅沾到 1 天國定假日的「偽連假」），
        # 不得套用寬鬆的台灣連假高門檻，改依是否跨週末歸類為週末或平日
        if overlapping_lw is not None and pto_days <= 3:
            trip_category = "holiday"
            holiday_label = f"{overlapping_lw.name}（{overlapping_lw.length}天）"
        elif has_weekend:
            trip_category = "weekend"
            holiday_label = _simplify_holiday_label(tw_holidays) if tw_holidays else "週末"
        elif tw_holidays and pto_days <= 3:
            trip_category = "weekend"
            holiday_label = _simplify_holiday_label(tw_holidays)
        else:
            trip_category = "weekday"
            holiday_label = f"平日（含{_simplify_holiday_label(tw_holidays)}）" if tw_holidays else "平日"

        return TripCalendarInfo(
            depart_date=depart,
            return_date=ret,
            total_days=total_days,
            trip_category=trip_category,
            holiday_label=holiday_label,
            pto_days=pto_days,
            tw_holidays=tw_holidays,
            dest_holidays=dest_holidays,
        )

    def generate_search_windows(
        self,
        config: AppConfig,
        today: date | None = None,
    ) -> list[tuple[date, date]]:
        """產生未來三個月的智慧掃描去回日期清單（每週平日/週末取樣 + 所有台灣連假黃金檔期）。"""
        base = today or date.today()
        win_start = base + timedelta(days=config.general.min_days_ahead)
        win_end = base + timedelta(days=config.general.max_days_ahead)

        pairs: set[tuple[date, date]] = set()

        # 1) 每週平日與週末代表出發日
        sample_weekdays = set(config.scanner.weekday_sample_days) | set(config.scanner.weekend_sample_days)
        cur = win_start
        while cur <= win_end:
            if cur.weekday() in sample_weekdays:
                for dur in config.general.trip_durations:
                    ret = cur + timedelta(days=max(1, dur - 1))
                    if ret <= win_end + timedelta(days=7):
                        pairs.add((cur, ret))
            cur += timedelta(days=1)

        # 2) 自動涵蓋未來 90 天內所有台灣國定連假黃金組合
        if config.scanner.include_holiday_combos:
            long_weekends = self.find_tw_long_weekends(win_start, win_end)
            for lw in long_weekends:
                # 連假前 1 天或連假首日出發，讓使用者請少少假玩滿連假
                candidate_departs = [
                    lw.start_date - timedelta(days=1),
                    lw.start_date,
                ]
                for dep in candidate_departs:
                    if dep < win_start or dep > win_end:
                        continue
                    # 選擇最貼合連假長度的 1~2 種停留天數，避免重複轟炸
                    preferred_dur = min(
                        config.general.holiday_trip_durations,
                        key=lambda d: abs(d - max(4, min(6, lw.length))),
                    )
                    ret = dep + timedelta(days=max(1, preferred_dur - 1))
                    if ret <= win_end + timedelta(days=10):
                        pairs.add((dep, ret))

        return sorted(pairs)


def _simplify_holiday_label(names: list[str]) -> str:
    joined = " / ".join(names)
    if any(k in joined for k in ("春節", "除夕", "Lunar New Year", "Chinese New Year")):
        return "農曆春節連假"
    if any(k in joined for k in ("元旦", "開國", "New Year's Day", "Founding Day")):
        return "元旦連假"
    if any(k in joined for k in ("228", "和平紀念日", "Peace Memorial")):
        return "228連假"
    if any(k in joined for k in ("清明", "兒童", "Tomb Sweeping", "Children")):
        return "清明兒童連假"
    if any(k in joined for k in ("端午", "Dragon Boat")):
        return "端午連假"
    if any(k in joined for k in ("中秋", "Mid-Autumn")):
        return "中秋連假"
    if any(k in joined for k in ("國慶", "雙十", "National Day")):
        return "國慶連假"
    if any(k in joined for k in ("行憲", "Constitution")):
        return "行憲紀念日"
    return names[0] if names else "連假"


_JP_HOLIDAY_ZH: dict[str, str] = {
    "元日": "日本新年",
    "成人の日": "日本成人節",
    "建国記念の日": "日本建國紀念日",
    "天皇誕生日": "日本天皇誕辰",
    "春分の日": "日本春分",
    "昭和の日": "日本昭和日(黃金週)",
    "憲法記念日": "日本憲法紀念日(黃金週)",
    "みどりの日": "日本綠之日(黃金週)",
    "こどもの日": "日本兒童節(黃金週)",
    "海の日": "日本海之日",
    "山の日": "日本山之日",
    "敬老の日": "日本敬老節",
    "秋分の日": "日本秋分",
    "スポーツの日": "日本體育節",
    "文化の日": "日本文化節",
    "勤労感謝の日": "日本勤勞感謝日",
    "国民の休日": "日本國民休日",
    "振替休日": "日本補假",
}

_KR_HOLIDAY_ZH: dict[str, str] = {
    "신정연휴": "韓國元旦",
    "설날 전날": "韓國春節前夕",
    "설날": "韓國春節",
    "설날 다음날": "韓國春節翌日",
    "설날 대체 휴일": "韓國春節補假",
    "삼일절": "韓國三一節",
    "삼일절 대체 휴일": "韓國三一節補假",
    "노동절": "韓國勞動節",
    "노동절 대체 휴일": "韓國勞動節補假",
    "어린이날": "韓國兒童節",
    "어린이날 대체 휴일": "韓國兒童節補假",
    "부처님오신날": "韓國佛誕日",
    "부처님오신날 대체 휴일": "韓國佛誕日補假",
    "현충일": "韓國顯忠日",
    "제헌절": "韓國制憲節",
    "제헌절 대체 휴일": "韓國制憲節補假",
    "광복절": "韓國光復節",
    "광복절 대체 휴일": "韓國光復節補假",
    "추석 전날": "韓國秋夕前夕",
    "추석": "韓國秋夕(中秋)",
    "추석 다음날": "韓國秋夕翌日",
    "추석 대체 휴일": "韓國秋夕補假",
    "개천절": "韓國開天節",
    "개천절 대체 휴일": "韓國開天節補假",
    "한글날": "韓國韓文日",
    "한글날 대체 휴일": "韓國韓文日補假",
    "기독탄신일": "韓國聖誕節",
    "기독탄신일 대체 휴일": "韓國聖誕節補假",
    "지방선거일": "韓國地方選舉日",
}


def translate_dest_holiday(raw_name: str, country: str) -> str:
    """將日本或韓國國定假日名稱翻譯為易讀繁體中文。"""
    parts = [p.strip() for p in raw_name.split(";") if p.strip()]
    table = _JP_HOLIDAY_ZH if country.upper() == "JP" else _KR_HOLIDAY_ZH
    translated: list[str] = []
    for part in parts:
        zh = table.get(part)
        if not zh:
            # 處理複合補假名稱（例如 "OOO 대체 휴일"）
            if country.upper() == "KR" and "대체 휴일" in part:
                base = part.replace("대체 휴일", "").strip()
                base_zh = table.get(base, base)
                zh = f"{base_zh}補假" if not base_zh.endswith("補假") else base_zh
            else:
                zh = part
        if zh not in translated:
            translated.append(zh)
    return "／".join(translated)

