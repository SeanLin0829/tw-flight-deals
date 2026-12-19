"""台灣與日韓泰越假日／連假判斷、請假天數 (PTO) 計算與分城市智慧日期組合規劃器。"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, timedelta

import holidays

from src.clock import today_taipei
from src.config_loader import AppConfig, DestinationConfig, HolidaysConfig, ScanCombo

logger = logging.getLogger(__name__)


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
    dest_holidays: list[str]    # 涵蓋的目的地 (日/韓/泰/越) 國定假日名稱

    @property
    def trip_category_zh(self) -> str:
        mapping = {
            "holiday": "台灣連假",
            "weekend": "週末",
            "weekday": "平日",
        }
        return mapping.get(self.trip_category, "平日")


class HolidayCalendar:
    """整合台灣、日本、韓國、泰國、越南國定假日與自訂連假／補班日。"""

    def __init__(self, holidays_cfg: HolidaysConfig, years: list[int] | None = None) -> None:
        self.cfg = holidays_cfg
        if years is None:
            today = today_taipei()
            years = [today.year, today.year + 1, today.year + 2]
        self._years = sorted(set(years))

        self._tw_base = holidays.country_holidays("TW", years=self._years)
        self._dest_bases = {
            "JP": holidays.country_holidays("JP", years=self._years),
            "KR": holidays.country_holidays("KR", years=self._years),
            "TH": holidays.country_holidays("TH", years=self._years, language="en_US"),
            "VN": holidays.country_holidays("VN", years=self._years, language="en_US"),
        }

        self._custom_tw: dict[date, str] = {}
        for ds, name in holidays_cfg.custom_tw_holidays.items():
            try:
                self._custom_tw[date.fromisoformat(ds)] = name
            except ValueError:
                logger.warning("config.yaml 自訂假日日期格式無效，已略過：%s (%s)", ds, name)

        self._makeup_workdays: set[date] = set()
        for ds in holidays_cfg.tw_makeup_workdays:
            try:
                self._makeup_workdays.add(date.fromisoformat(ds))
            except ValueError:
                logger.warning("config.yaml 補班日日期格式無效，已略過：%s", ds)

        self._lw_cache: dict[tuple[date, date], list[LongWeekend]] = {}
        self._trip_cache: dict[tuple[date, date, str], TripCalendarInfo] = {}
        self._precomputed_start = date(self._years[0], 1, 1) - timedelta(days=10)
        self._precomputed_end = date(self._years[-1], 12, 31) + timedelta(days=10)
        self._all_long_weekends = self._scan_long_weekends_in_range(
            self._precomputed_start,
            self._precomputed_end,
        )

    def get_tw_holiday_name(self, d: date) -> str | None:
        if d in self._makeup_workdays:
            return None
        if d in self._custom_tw:
            return self._custom_tw[d]
        name = self._tw_base.get(d)
        return str(name) if name else None

    def get_dest_holiday_name(self, d: date, country: str) -> str | None:
        c = country.upper()
        base = self._dest_bases.get(c)
        if base is None:
            return None
        name = base.get(d)
        return translate_dest_holiday(str(name), c) if name else None

    def is_tw_day_off(self, d: date) -> bool:
        if d in self._makeup_workdays:
            return False
        if self.get_tw_holiday_name(d) is not None:
            return True
        return d.weekday() >= 5  # 週六 (5) 或 週日 (6)

    def _scan_long_weekends_in_range(self, scan_start: date, scan_end: date) -> list[LongWeekend]:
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

    def find_tw_long_weekends(self, start: date, end: date) -> list[LongWeekend]:
        """找出區間內所有連續放假 >= min_consecutive_holiday_days 且包含國定假日的台灣連假（含預計算與快取）。"""
        cache_key = (start, end)
        cached = self._lw_cache.get(cache_key)
        if cached is not None:
            return cached

        if start >= self._precomputed_start + timedelta(days=10) and end <= self._precomputed_end - timedelta(days=10):
            result = [lw for lw in self._all_long_weekends if lw.end_date >= start and lw.start_date <= end]
        else:
            scanned = self._scan_long_weekends_in_range(start - timedelta(days=10), end + timedelta(days=10))
            result = [lw for lw in scanned if lw.end_date >= start and lw.start_date <= end]

        self._lw_cache[cache_key] = result
        return result

    def count_pto_days(self, depart: date, ret: date) -> int:
        """快速計算去回區間內的台灣上班日（需請假天數）。"""
        pto = 0
        cur = depart
        while cur <= ret:
            if not self.is_tw_day_off(cur):
                pto += 1
            cur += timedelta(days=1)
        return pto

    def classify_trip(self, depart: date, ret: date, dest_country: str) -> TripCalendarInfo:
        """分析某組去回日期的假日分類、台灣連假名稱、日韓當地假日與需請假天數（含實例級快取）。"""
        if ret < depart:
            raise ValueError("回程日期不可早於出發日期")

        tkey = (depart, ret, dest_country.upper())
        cached = self._trip_cache.get(tkey)
        if cached is not None:
            return cached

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

        # 防呆：若需請假 > 3 天（偽連假），不得套用寬鬆台灣連假門檻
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

        info = TripCalendarInfo(
            depart_date=depart,
            return_date=ret,
            total_days=total_days,
            trip_category=trip_category,
            holiday_label=holiday_label,
            pto_days=pto_days,
            tw_holidays=tw_holidays,
            dest_holidays=dest_holidays,
        )
        self._trip_cache[tkey] = info
        return info

    def _build_windows_from_combos(
        self,
        *,
        combos: list[ScanCombo],
        holiday_durations: list[int],
        win_start: date,
        win_end: date,
        include_holiday_combos: bool,
        max_pto_days: int,
    ) -> list[tuple[date, date]]:
        pairs: set[tuple[date, date]] = set()

        # 1) 每週高勝率出發組合（依城市客製：如韓國 3/4/5 天、日本 4/5 天與錯峰週四/週六）
        by_weekday: dict[int, list[int]] = {}
        for c in combos:
            by_weekday.setdefault(c.weekday, []).append(c.duration)

        cur = win_start
        while cur <= win_end:
            durs = by_weekday.get(cur.weekday())
            if durs:
                for dur in durs:
                    ret = cur + timedelta(days=max(1, dur - 1))
                    if ret <= win_end + timedelta(days=7) and self.count_pto_days(cur, ret) <= max_pto_days:
                        pairs.add((cur, ret))
            cur += timedelta(days=1)

        # 2) 未來三個月台灣國定連假黃金組合（含連假前 1 天、首日與第 2 天錯峰出發）
        if include_holiday_combos and holiday_durations:
            long_weekends = self.find_tw_long_weekends(win_start, win_end)
            for lw in long_weekends:
                candidate_departs = [
                    lw.start_date - timedelta(days=1),
                    lw.start_date,
                    lw.start_date + timedelta(days=1),  # 錯峰第 2 天出發常避開最高價尖峰
                ]
                preferred_dur = min(
                    holiday_durations,
                    key=lambda d: abs(d - max(min(holiday_durations), min(6, lw.length))),
                )
                for dep in candidate_departs:
                    if dep < win_start or dep > win_end:
                        continue
                    ret = dep + timedelta(days=max(1, preferred_dur - 1))
                    if ret <= win_end + timedelta(days=10) and self.count_pto_days(dep, ret) <= max_pto_days:
                        pairs.add((dep, ret))

        return sorted(pairs)

    def generate_search_windows_for_destination(
        self,
        config: AppConfig,
        dest_cfg: DestinationConfig,
        today: date | None = None,
        *,
        scan_combos_override: list[ScanCombo] | tuple[ScanCombo, ...] | None = None,
    ) -> list[tuple[date, date]]:
        """依個別目的地（或特定航線覆寫）設定產生未來區間去回日期組合（強制符合 max_pto_days）。"""
        base = today or today_taipei()
        win_start = base + timedelta(days=config.general.min_days_ahead)
        win_end = base + timedelta(days=config.general.max_days_ahead)

        raw_combos = scan_combos_override if scan_combos_override else dest_cfg.scan_combos
        if raw_combos:
            combos = list(raw_combos)
        else:
            sample_weekdays = sorted(set(config.scanner.weekday_sample_days) | set(config.scanner.weekend_sample_days))
            combos = [
                ScanCombo(weekday=wd, duration=dur)
                for wd in sample_weekdays
                for dur in config.general.trip_durations
            ]

        hol_durs = dest_cfg.holiday_trip_durations or config.general.holiday_trip_durations
        return self._build_windows_from_combos(
            combos=combos,
            holiday_durations=hol_durs,
            win_start=win_start,
            win_end=win_end,
            include_holiday_combos=config.scanner.include_holiday_combos,
            max_pto_days=config.general.max_pto_days,
        )

    def generate_search_windows(
        self,
        config: AppConfig,
        today: date | None = None,
    ) -> list[tuple[date, date]]:
        """產生全域聯集的智慧掃描去回日期清單（向下相容舊介面，並套用 max_pto_days）。"""
        base = today or today_taipei()
        win_start = base + timedelta(days=config.general.min_days_ahead)
        win_end = base + timedelta(days=config.general.max_days_ahead)

        sample_weekdays = sorted(set(config.scanner.weekday_sample_days) | set(config.scanner.weekend_sample_days))
        combos = [
            ScanCombo(weekday=wd, duration=dur)
            for wd in sample_weekdays
            for dur in config.general.trip_durations
        ]
        return self._build_windows_from_combos(
            combos=combos,
            holiday_durations=config.general.holiday_trip_durations,
            win_start=win_start,
            win_end=win_end,
            include_holiday_combos=config.scanner.include_holiday_combos,
            max_pto_days=config.general.max_pto_days,
        )


def _simplify_holiday_label(names: list[str]) -> str:
    joined = " / ".join(names)
    if any(k in joined for k in ("春節", "除夕", "Lunar New Year", "Chinese New Year")):
        return "農曆春節連假"
    if any(k in joined for k in ("元旦", "開國", "New Year's Day", "Founding Day")):
        return "元旦連假"
    if any(k in joined for k in ("228", "和平紀念日", "Peace Memorial")):
        return "228連假"
    if any(k in joined for k in ("清明", "兒童", "民族掃墓", "Tomb Sweeping", "Children")):
        return "清明兒童連假"
    if any(k in joined for k in ("勞動節", "Labor Day", "Labour Day")):
        return "勞動節連假"
    if any(k in joined for k in ("端午", "Dragon Boat")):
        return "端午連假"
    if any(k in joined for k in ("中秋", "Mid-Autumn")):
        return "中秋連假"
    if any(k in joined for k in ("孔子誕辰", "教師節", "Confucius")):
        return "教師節連假"
    if any(k in joined for k in ("國慶", "雙十", "National Day")):
        return "國慶連假"
    if any(k in joined for k in ("臺灣光復", "台灣光復", "古寧頭", "Retrocession")):
        return "光復節連假"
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

_TH_HOLIDAY_ZH: dict[str, str] = {
    "New Year's Day": "泰國元旦",
    "New Year's Eve": "泰國跨年",
    "National Children's Day": "泰國兒童節",
    "Makha Bucha": "泰國萬佛節",
    "Chakri Memorial Day": "泰國卻克里紀念日",
    "Songkran Festival": "泰國潑水節",
    "National Labor Day": "泰國勞動節",
    "Coronation Day": "泰國泰皇加冕日",
    "Visakha Bucha": "泰國佛誕節",
    "HM Queen Suthida's Birthday": "泰國王后誕辰",
    "Asarnha Bucha": "泰國三寶佛節",
    "Buddhist Lent Day": "泰國守夏節",
    "HM King Maha Vajiralongkorn's Birthday": "泰國泰皇誕辰",
    "HM Queen Sirikit The Queen Mother's Birthday": "泰國王太后誕辰",
    "National Mother's Day": "泰國母親節",
    "HM King Bhumibol Adulyadej Memorial Day": "泰國拉瑪九世紀念日",
    "HM King Chulalongkorn Memorial Day": "泰國五世皇紀念日",
    "HM King Bhumibol Adulyadej the Great's Birthday": "泰國九世皇誕辰",
    "National Day": "泰國國慶日",
    "National Father's Day": "泰國父親節",
    "Constitution Day": "泰國憲法日",
    "Bridge Public Holiday": "泰國彈性連假",
}

_VN_HOLIDAY_ZH: dict[str, str] = {
    "New Year's Day": "越南元旦",
    "29 of Lunar New Year": "越南除夕前日",
    "Lunar New Year's Eve": "越南除夕",
    "Lunar New Year": "越南春節初一",
    "Second Day of Lunar New Year": "越南春節初二",
    "Third Day of Lunar New Year": "越南春節初三",
    "Fourth Day of Lunar New Year": "越南春節初四",
    "Fifth Day of Lunar New Year": "越南春節初五",
    "Hung Kings' Commemoration Day": "越南雄王祭祖日",
    "Liberation Day/Reunification Day": "越南南方解放日",
    "International Labor Day": "越南勞動節",
    "National Day": "越南國慶日",
    "Vietnam Cultural Day": "越南文化日",
}

_HOLIDAY_TABLES: dict[str, dict[str, str]] = {
    "JP": _JP_HOLIDAY_ZH,
    "KR": _KR_HOLIDAY_ZH,
    "TH": _TH_HOLIDAY_ZH,
    "VN": _VN_HOLIDAY_ZH,
}


def translate_dest_holiday(raw_name: str, country: str) -> str:
    """將日本、韓國、泰國或越南國定假日名稱翻譯為易讀繁體中文。"""
    c = country.upper()
    parts = [p.strip() for p in raw_name.split(";") if p.strip()]
    table = _HOLIDAY_TABLES.get(c, {})
    translated: list[str] = []
    for part in parts:
        zh = table.get(part)
        if not zh:
            if c == "KR" and "대체 휴일" in part:
                base = part.replace("대체 휴일", "").strip()
                base_zh = table.get(base, base)
                zh = f"{base_zh}補假" if not base_zh.endswith("補假") else base_zh
            elif c in ("TH", "VN") and (part.endswith("(in lieu)") or part.endswith("(observed)")):
                base = part.replace("(in lieu)", "").replace("(observed)", "").strip()
                base_zh = table.get(base, base)
                zh = f"{base_zh}補假" if not base_zh.endswith("補假") else base_zh
            elif c == "VN" and part.startswith("Day off"):
                zh = "越南調休假日"
            else:
                zh = part
        if zh not in translated:
            translated.append(zh)
    return "／".join(translated)
