"""航空公司名稱正規化、傳統/廉航分類與托運行李附加費規則目錄。"""

from __future__ import annotations

import functools
import logging
import re
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AirlineInfo:
    code: str
    display_name: str
    carrier_type: str  # "fsc" | "lcc" | "unknown"
    raw_name: str
    included_baggage_kg: int = 0
    baggage_multiplier: float = 0.0  # 0.0=免額外加計, 0.5=去回混搭單程加計, 1.0=來回純廉航加計

    @property
    def carrier_type_label(self) -> str:
        if self.carrier_type == "lcc":
            return "廉價航空"
        if self.carrier_type == "fsc":
            return "傳統航空"
        return "未分類航空"

    def estimate_baggage_addon(self, default_roundtrip_twd: int) -> int:
        """回傳該航空需額外加計的托運行李試算費（TWD）。"""
        if self.baggage_multiplier <= 0:
            return 0
        return int(round(default_roundtrip_twd * self.baggage_multiplier))


# (關鍵字清單, IATA 代碼, 繁體中文顯示名稱, 類型, 內含免費托運kg, 額外行李加計倍率)
_AIRLINE_RULES: list[tuple[tuple[str, ...], str, str, str, int, float]] = [
    # --- 台灣傳統航空 ---
    (("eva air", "長榮"), "BR", "長榮航空", "fsc", 23, 0.0),
    (("china airlines", "中華航空", "華航"), "CI", "中華航空", "fsc", 23, 0.0),
    (("starlux", "星宇"), "JX", "星宇航空", "fsc", 23, 0.0),
    (("mandarin airlines", "華信"), "AE", "華信航空", "fsc", 23, 0.0),
    (("uni air", "uni airways", "立榮"), "B7", "立榮航空", "fsc", 23, 0.0),
    # --- 韓國傳統航空（注意：asiana 置於 ana 之前，且英文採詞界比對） ---
    (("korean air", "大韓航空", "大韓"), "KE", "大韓航空", "fsc", 23, 0.0),
    (("asiana", "韓亞航空", "韓亞"), "OZ", "韓亞航空", "fsc", 23, 0.0),
    # --- 日本傳統航空 ---
    (("japan airlines", "japan transocean", "jta", "jal", "日本航空", "日本越洋", "日航"), "JL", "日本航空", "fsc", 23, 0.0),
    (("all nippon", "ana", "全日空"), "NH", "全日空", "fsc", 23, 0.0),
    # --- 其他直飛/第五航權傳統航空 ---
    (("cathay pacific", "國泰"), "CX", "國泰航空", "fsc", 23, 0.0),
    (("singapore airlines", "新加坡航空"), "SQ", "新加坡航空", "fsc", 25, 0.0),
    (("thai airways", "泰國國際航空", "泰國航空", "泰航"), "TG", "泰國航空", "fsc", 23, 0.0),
    (("bangkok airways", "曼谷航空"), "PG", "曼谷航空", "fsc", 20, 0.0),
    (("malaysia airlines", "馬來西亞航空"), "MH", "馬來西亞航空", "fsc", 20, 0.0),
    (("philippine airlines", "菲律賓航空"), "PR", "菲律賓航空", "fsc", 23, 0.0),
    (("vietnam airlines", "越南航空"), "VN", "越南航空", "fsc", 23, 0.0),
    (("bamboo airways", "越竹"), "QH", "越竹航空", "fsc", 20, 0.0),
    (("klm", "荷蘭皇家"), "KL", "荷蘭皇家航空", "fsc", 23, 0.0),
    (("united", "聯合航空"), "UA", "聯合航空", "fsc", 23, 0.0),
    # --- 含免費托運之韓系 LCC / 混合航空 (HSC) ---
    (("jin air", "真航空"), "LJ", "真航空", "lcc", 15, 0.0),
    (("air premia", "普萊米亞"), "YP", "普萊米亞航空", "lcc", 15, 0.0),
    # --- 一般廉價航空 (LCC，無免費托運需加計) ---
    (("tigerair taiwan", "tigerair", "台灣虎航", "虎航"), "IT", "台灣虎航", "lcc", 0, 1.0),
    (("peach", "樂桃"), "MM", "樂桃航空", "lcc", 0, 1.0),
    (("scoot", "酷航"), "TR", "酷航", "lcc", 0, 1.0),
    (("jetstar japan", "jetstar asia", "jetstar", "捷星"), "GK", "捷星日本", "lcc", 0, 1.0),
    (("jeju air", "jeju", "濟州航空", "濟州"), "7C", "濟州航空", "lcc", 0, 1.0),
    (("t'way", "tway", "德威", "泰赫"), "TW", "德威航空", "lcc", 0, 1.0),
    (("air busan", "釜山航空"), "BX", "釜山航空", "lcc", 0, 1.0),
    (("eastar", "易斯達"), "ZE", "易斯達航空", "lcc", 0, 1.0),
    (("air seoul", "首爾航空"), "RS", "首爾航空", "lcc", 0, 1.0),
    (("aero k", "可依航空"), "RF", "可依航空", "lcc", 0, 1.0),
    (("parata", "fly gangwon"), "4V", "Parata Air", "lcc", 0, 1.0),
    (("airasia x", "thai airasia", "airasia", "亞航", "亞洲航空"), "AK", "亞洲航空", "lcc", 0, 1.0),
    (("thai lion", "泰國獅航", "泰獅", "獅航", "獅子航空"), "SL", "泰國獅子航空", "lcc", 0, 1.0),
    (("batik air", "峇迪"), "OD", "峇迪航空", "lcc", 0, 1.0),
    (("thai vietjet", "thai vietjetair", "泰國越捷", "泰越捷"), "VZ", "泰國越捷航空", "lcc", 0, 1.0),
    (("vietjet", "vietjetair", "越捷"), "VJ", "越捷航空", "lcc", 0, 1.0),
    (("vietravel airlines", "vietravel", "越旅"), "VU", "越旅航空", "lcc", 0, 1.0),
    (("hk express", "香港快運"), "UO", "香港快運", "lcc", 0, 1.0),
    (("greater bay", "大灣區航空"), "HB", "大灣區航空", "lcc", 0, 1.0),
    (("zipair",), "ZG", "ZIPAIR", "lcc", 0, 1.0),
    (("spring airlines", "春秋航空"), "9C", "春秋航空", "lcc", 0, 1.0),
    (("cebu pacific", "宿霧太平洋"), "5J", "宿霧太平洋航空", "lcc", 0, 1.0),
    (("air japan", "airjapan"), "NQ", "AirJapan", "lcc", 0, 1.0),
]

_LCC_FALLBACK_KEYWORDS = (
    "tiger",
    "peach",
    "scoot",
    "jetstar",
    "jeju",
    "t'way",
    "tway",
    "jin air",
    "eastar",
    "busan",
    "seoul",
    "aero k",
    "airasia",
    "lion",
    "vietjet",
    "batik",
    "express",
    "zipair",
    "spring",
    "cebu",
    "premia",
)

_ASCII_PATTERN_CACHE: dict[str, re.Pattern[str]] = {}


def _keyword_matches(keyword: str, lower_text: str) -> bool:
    """純 ASCII 關鍵字採詞界正則匹配（避免 ana 誤中 asiana / air canada）；中文採子字串匹配。"""
    if keyword.isascii():
        pat = _ASCII_PATTERN_CACHE.get(keyword)
        if pat is None:
            pat = re.compile(rf"(?<![a-z0-9]){re.escape(keyword)}(?![a-z0-9])")
            _ASCII_PATTERN_CACHE[keyword] = pat
        return pat.search(lower_text) is not None
    return keyword in lower_text


@functools.lru_cache(maxsize=256)
def classify_airline(raw_name: str) -> AirlineInfo:
    """將 Google Flights 回傳的航空公司名稱正規化並判定為 fsc / lcc / unknown。"""
    cleaned = (raw_name or "").strip()
    if not cleaned:
        return AirlineInfo(code="UNK", display_name="未知航空", carrier_type="unknown", raw_name="")

    parts = [p.strip() for p in cleaned.replace("、", ",").split(",") if p.strip()]
    matched: list[tuple[str, str, str, int, float]] = []

    for part in parts:
        lower = part.lower()
        # Google Flights 常將泰國航空簡寫為 "THAI"，僅精準等於時正規化，避免誤中 Thai Lion / Thai AirAsia / Thai Vietjet
        if lower == "thai":
            lower = "thai airways"
        hit: tuple[str, str, str, int, float] | None = None
        for keywords, code, display_name, ctype, bag_kg, bag_mult in _AIRLINE_RULES:
            if any(_keyword_matches(kw, lower) for kw in keywords):
                hit = (code, display_name, ctype, bag_kg, bag_mult)
                break
        if hit:
            if hit not in matched:
                matched.append(hit)
        elif any(_keyword_matches(kw, lower) for kw in _LCC_FALLBACK_KEYWORDS):
            matched.append(("OTH", part, "lcc", 0, 1.0))
        else:
            logger.warning("未收錄航空公司「%s」，保守標記為 unknown（不觸發必搶與倒贏）", part)
            matched.append(("UNK", part, "unknown", 0, 0.0))

    if len(matched) == 1:
        code, display_name, ctype, bag_kg, bag_mult = matched[0]
        return AirlineInfo(
            code=code,
            display_name=display_name,
            carrier_type=ctype,
            raw_name=cleaned,
            included_baggage_kg=bag_kg,
            baggage_multiplier=bag_mult,
        )

    # 多家混合時：計算代表分類與行李加計倍率
    codes = "/".join(m[0] for m in matched if m[0] not in ("OTH", "UNK")) or "MIX"
    names = " + ".join(m[1] for m in matched)
    types = {m[2] for m in matched}
    if "lcc" in types:
        ctype = "lcc"
    elif "unknown" in types:
        ctype = "unknown"
    else:
        ctype = "fsc"

    # 若為傳航 + 需自購行李廉航混搭，行李倍率取平均（約單程 0.5）；若皆免加計則為 0.0
    avg_mult = sum(m[4] for m in matched) / len(matched)
    min_bag_kg = min(m[3] for m in matched)
    return AirlineInfo(
        code=codes,
        display_name=names,
        carrier_type=ctype,
        raw_name=cleaned,
        included_baggage_kg=min_bag_kg,
        baggage_multiplier=round(avg_mult, 2),
    )
