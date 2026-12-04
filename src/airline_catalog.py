"""航空公司名稱正規化與傳統航空 (FSC) / 廉價航空 (LCC) 分類目錄。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class AirlineInfo:
    code: str
    display_name: str
    carrier_type: str  # "fsc" or "lcc"
    raw_name: str

    @property
    def carrier_type_label(self) -> str:
        return "廉價航空" if self.carrier_type == "lcc" else "傳統航空"


# 常見台北 <-> 日韓航線航空公司對照表
# (關鍵字清單, IATA 代碼, 繁體中文顯示名稱, 類型)
_AIRLINE_RULES: list[tuple[tuple[str, ...], str, str, str]] = [
    # --- 台灣傳統航空 ---
    (("eva air", "長榮"), "BR", "長榮航空", "fsc"),
    (("china airlines", "中華航空", "華航"), "CI", "中華航空", "fsc"),
    (("starlux", "星宇"), "JX", "星宇航空", "fsc"),
    # --- 日本傳統航空 ---
    (("japan airlines", "jal", "日本航空", "日航"), "JL", "日本航空", "fsc"),
    (("ana", "all nippon", "全日空"), "NH", "全日空", "fsc"),
    # --- 韓國傳統航空 ---
    (("korean air", "大韓航空", "大韓"), "KE", "大韓航空", "fsc"),
    (("asiana", "韓亞航空", "韓亞"), "OZ", "韓亞航空", "fsc"),
    # --- 其他直飛/第五航權傳統航空 ---
    (("cathay pacific", "國泰"), "CX", "國泰航空", "fsc"),
    (("singapore airlines", "新加坡航空"), "SQ", "新加坡航空", "fsc"),
    (("thai airways", "泰國航空"), "TG", "泰國航空", "fsc"),
    (("malaysia airlines", "馬來西亞航空"), "MH", "馬來西亞航空", "fsc"),
    (("philippine airlines", "菲律賓航空"), "PR", "菲律賓航空", "fsc"),
    (("vietnam airlines", "越南航空"), "VN", "越南航空", "fsc"),
    (("klm", "荷蘭皇家"), "KL", "荷蘭皇家航空", "fsc"),
    (("united", "聯合航空"), "UA", "聯合航空", "fsc"),
    # --- 廉價航空 (LCC) ---
    (("tigerair taiwan", "tigerair", "台灣虎航", "虎航"), "IT", "台灣虎航", "lcc"),
    (("peach", "樂桃"), "MM", "樂桃航空", "lcc"),
    (("scoot", "酷航"), "TR", "酷航", "lcc"),
    (("jetstar japan", "jetstar", "捷星"), "GK", "捷星日本", "lcc"),
    (("jeju air", "jeju", "濟州航空", "濟州"), "7C", "濟州航空", "lcc"),
    (("t'way", "tway", "德威", "泰赫"), "TW", "德威航空", "lcc"),
    (("jin air", "真航空"), "LJ", "真航空", "lcc"),
    (("air busan", "釜山航空"), "BX", "釜山航空", "lcc"),
    (("eastar", "易斯達"), "ZE", "易斯達航空", "lcc"),
    (("air seoul", "首爾航空"), "RS", "首爾航空", "lcc"),
    (("aero k", "可依航空"), "RF", "可依航空", "lcc"),
    (("air premia", "普萊米亞"), "YP", "普萊米亞航空", "lcc"),
    (("parata", "fly gangwon"), "4V", "Parata Air", "lcc"),
    (("airasia x", "thai airasia", "airasia", "亞航", "亞洲航空"), "AK", "亞洲航空", "lcc"),
    (("thai lion", "泰國獅航", "泰獅", "獅航", "獅子航空"), "SL", "泰國獅子航空", "lcc"),
    (("batik air", "峇迪"), "OD", "峇迪航空", "lcc"),
    (("thai vietjet", "vietjet", "越捷"), "VZ", "越捷航空", "lcc"),
    (("hk express", "香港快運"), "UO", "香港快運", "lcc"),
    (("greater bay", "大灣區航空"), "HB", "大灣區航空", "lcc"),
    (("zipair",), "ZG", "ZIPAIR", "lcc"),
    (("spring airlines", "春秋航空"), "9C", "春秋航空", "lcc"),
    (("cebu pacific", "宿霧太平洋"), "5J", "宿霧太平洋航空", "lcc"),
    (("air japan",), "NQ", "AirJapan", "lcc"),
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


def classify_airline(raw_name: str) -> AirlineInfo:
    """將 Google Flights 回傳的航空公司名稱正規化並判定為傳航 (fsc) 或廉航 (lcc)。"""
    cleaned = (raw_name or "").strip()
    if not cleaned:
        return AirlineInfo(code="UNK", display_name="未知航空", carrier_type="fsc", raw_name="")

    # Google Flights 有時會以逗號列出多間航空（例如去回不同航空或聯營）
    parts = [p.strip() for p in cleaned.replace("、", ",").split(",") if p.strip()]
    matched: list[tuple[str, str, str]] = []

    for part in parts:
        lower = part.lower()
        hit = None
        for keywords, code, display_name, ctype in _AIRLINE_RULES:
            if any(kw in lower for kw in keywords):
                hit = (code, display_name, ctype)
                break
        if hit:
            if hit not in matched:
                matched.append(hit)
        else:
            ctype = "lcc" if any(kw in lower for kw in _LCC_FALLBACK_KEYWORDS) else "fsc"
            matched.append(("OTH", part, ctype))

    if len(matched) == 1:
        code, display_name, ctype = matched[0]
        return AirlineInfo(code=code, display_name=display_name, carrier_type=ctype, raw_name=cleaned)

    # 多家混合時：只要包含廉航就歸類為 lcc（或混合顯示）
    codes = "/".join(m[0] for m in matched if m[0] != "OTH") or "MIX"
    names = " + ".join(m[1] for m in matched)
    ctype = "lcc" if any(m[2] == "lcc" for m in matched) else "fsc"
    return AirlineInfo(code=codes, display_name=names, carrier_type=ctype, raw_name=cleaned)
