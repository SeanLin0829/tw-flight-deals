"""產出雙主題（範本 A 曜石溫炭單層毛玻璃／淺色和紙）互動式 HTML 報表（10 城攝影條、滑展式篩選抽屜、雙欄活頁預覽與手機 Bottom Sheet）與 Excel 相容 CSV。"""

from __future__ import annotations

import csv
import io
import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from jinja2 import Environment, select_autoescape

from src.analyzer import AnalysisResult
from src.calendar_utils import LongWeekend
from src.clock import is_redeye_departure, iso_taipei, now_taipei, parse_time_hour
from src.config_loader import AppConfig

_JINJA_ENV = Environment(autoescape=select_autoescape(default=True, default_for_string=True))

# 各城市代表風景照片（皆經外連 HTTP 200 實測；頁面搭配 no-referrer 避免第三方圖床防盜連）
CITY_PHOTOS: dict[str, dict[str, str]] = {
    "大阪": {
        "url": "https://res-3.cloudinary.com/jnto/image/upload/w_1000,h_667,c_fill,f_auto,fl_lossy,q_auto/v1514378461/osaka/Osaka798_4",
        "alt": "大阪道頓堀巨型章魚招牌與霓虹街景（日本國家旅遊局 JNTO）",
    },
    "東京": {
        "url": "https://static.gltjp.com/glt/data/directory/11000/10541/20191110_172604_b50abb1c_w1920.webp",
        "alt": "東京城市代表風景",
    },
    "沖繩": {
        "url": "https://images.vocus.cc/b3e7cb7f-58a7-45bf-8154-44e29e40a886.jpg",
        "alt": "沖繩海島代表風景",
    },
    "首爾": {
        "url": "https://cdn.sanity.io/images/nxpteyfv/goguides/2714b8e8870c3311292792721f35d0c2cbaf487d-1600x1066.jpg?fp-x=0.5&fp-y=0.5&w=1600&q=75&fit=max&auto=format",
        "alt": "首爾城市代表風景",
    },
    "釜山": {
        "url": "https://www.visitbusan.net/uploadImgs/files/cntnts/20191229160529389",
        "alt": "釜山廣安里海灘與廣安大橋金色日出剪影（Visit Busan 釜山觀光公社）",
    },
    "福岡": {
        "url": "https://xingyetsai.com/wp-content/uploads/2025/04/DSC00958.jpg",
        "alt": "福岡城市代表風景",
    },
    "札幌": {
        "url": "https://res.klook.com/images/fl_lossy.progressive,q_65/c_fill,w_1295,h_862/w_80,x_15,y_15,g_south_west,l_Klook_water_br_trans_yhcmh3/activities/kj1w14d57nvzxnmssbdb/%E5%8C%97%E6%B5%B7%E9%81%93%E6%B4%9E%E7%88%BA%E6%B9%96%E5%92%8C%E7%99%BB%E5%88%A5%E7%A7%81%E4%BA%BA%E4%B8%80%E6%97%A5%E9%81%8A.jpg",
        "alt": "札幌北海道代表風景",
    },
    "曼谷": {
        "url": "https://upload.wikimedia.org/wikipedia/commons/thumb/2/2f/Sunset_at_Wat_Arun%2C_Bangkok_%282026%29_-_IMG_01.jpg/1280px-Sunset_at_Wat_Arun%2C_Bangkok_%282026%29_-_IMG_01.jpg",
        "alt": "曼谷鄭王廟昭披耶河畔日落（Wikimedia Commons）",
    },
    "胡志明市": {
        "url": "https://upload.wikimedia.org/wikipedia/commons/thumb/0/08/Ho_Chi_Minh_City_panorama_2019.jpg/1280px-Ho_Chi_Minh_City_panorama_2019.jpg",
        "alt": "胡志明市西貢天際線黃昏全景（Wikimedia Commons）",
    },
    "河內": {
        "url": "https://upload.wikimedia.org/wikipedia/commons/thumb/2/25/Evening_at_the_lake_%284855499739%29.jpg/1280px-Evening_at_the_lake_%284855499739%29.jpg",
        "alt": "河內還劍湖暮色倒影（Wikimedia Commons）",
    },
}

HERO_PHOTO_URL = CITY_PHOTOS["東京"]["url"]


def _safe_json_for_script(obj: Any) -> str:
    """將物件序列化為緊湊且防 XSS 逃逸的 JSON 字串，供 <script type='application/json'> 內嵌。"""
    return (
        json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _sanitize_url(url: str) -> str:
    """僅允許 http:// 或 https:// 協定且具合法主機，阻擋 javascript: / data: 與控制字元注入。"""
    cleaned = (url or "").strip()
    if not cleaned or any(ch in cleaned for ch in ("\r", "\n", "\x00")):
        return "#"
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() in ("http", "https") and parsed.netloc:
        return cleaned
    return "#"


_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _sanitize_csv_cell(val: Any) -> Any:
    """防範 Excel CSV Formula Injection（僅處理字串型別，保留數值負號不誤傷）。"""
    if isinstance(val, str):
        stripped = val.lstrip(" ")
        if stripped and stripped[0] in _CSV_FORMULA_PREFIXES:
            return "'" + val
    return val


def _extract_google_tfs_or_url(url: str) -> str:
    """若為標準 Google Flights tfs 連結，僅保留精簡 tfs token（可大幅縮小 JSON 體積）。"""
    safe = _sanitize_url(url)
    if safe == "#":
        return "#"
    parsed = urlparse(safe)
    if parsed.netloc == "www.google.com" and parsed.path in ("/travel/flights", "/travel/flights/search"):
        qs = parse_qs(parsed.query)
        tfs = qs.get("tfs", [None])[0]
        if tfs:
            return f"tfs:{tfs}"
    return safe


def _atomic_write_text(path: Path, content: str, encoding: str = "utf-8") -> None:
    """透過同目錄暫存檔 + os.replace 達成原子寫入，避免寫檔中途損毀報表。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="") as f:
            f.write(content)
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _prune_old_reports(reports_dir: Path, keep_count: int) -> None:
    """自動清理超過保留數量的舊時間戳 HTML / CSV 報表（永遠保留 latest.html / latest.csv）。"""
    for pattern in ("flight_report_*.html", "flight_report_*.csv"):
        files = sorted(reports_dir.glob(pattern), key=lambda p: p.name, reverse=True)
        for stale in files[keep_count:]:
            stale.unlink(missing_ok=True)


def classify_departure_slot(depart_time: str) -> tuple[str, str, bool]:
    """依起飛時間 (HH:MM) 分類時段，回傳 (slot_key, zh_label, is_red_eye)。缺失時間不誤判紅眼。"""
    hour = parse_time_hour(depart_time)
    if hour is None:
        return ("unknown", "", False)
    if 0 <= hour < 6:
        return ("red_eye", "紅眼", True)
    if 6 <= hour < 12:
        return ("morning", "早去", False)
    if 12 <= hour < 18:
        return ("afternoon", "午去", False)
    return ("evening", "晚去", False)


_HTML_TEMPLATE = _JINJA_ENV.from_string(
    r"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <meta name="referrer" content="no-referrer" />
  <meta name="description" content="台北桃園與台中直飛日韓泰越未來六個月特價機票看板，自動整合含行李實付價、連假請假天數與傳航比廉航便宜偵測。" />
  <title>台北／台中飛日韓泰越特價機票</title>
  <script>(function(){document.documentElement.classList.add("js");var t="dark";try{t=localStorage.getItem("tw_flight_theme_v2")==="light"?"light":"dark";}catch(_){}document.documentElement.dataset.theme=t;})();</script>
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link href="https://fonts.googleapis.com/css2?family=Cormorant+Garamond:wght@700&family=Hanken+Grotesk:wght@500;600;700&family=Noto+Sans+TC:wght@400;500;600;700&family=Noto+Serif+TC:wght@700&display=swap" rel="stylesheet" media="print" onload="this.media='all'" />
  <noscript><link href="https://fonts.googleapis.com/css2?family=Cormorant+Garamond:wght@700&family=Hanken+Grotesk:wght@500;600;700&family=Noto+Sans+TC:wght@400;500;600;700&family=Noto+Serif+TC:wght@700&display=swap" rel="stylesheet" /></noscript>
  <style>
/* Hallmark · shape: dual-theme editorial travel almanac · genre: atmospheric-editorial · theme: Warm Obsidian & Smoked Brass + Light Washi (Template A) · redesign: full
 * nav: integrated translucent masthead · signature: always-priced city photo accordion, single-layer smoked-glass backdrop, interactive dual-theme & mobile bottom-sheet folio · states: full, empty, filtered · palette: warm obsidian / satin glass / smoked brass / celadon / terracotta + warm washi light · v2.1.0 */

:root {
  color-scheme: dark;
  /* 範本 A：曜石溫炭 × 燻金青瓷 ＋ 單層輕毛玻璃 ＋ 靜態低彩深底 */
  --color-paper: oklch(12.5% 0.005 260);
  --color-paper-2: oklch(16.5% 0.005 260);
  --color-card: oklch(20.5% 0.006 260);
  --glass-surface: oklch(16.5% 0.005 260 / 0.84);
  --glass-surface-strong: oklch(22% 0.006 260 / 0.90);
  --glass-surface-soft: oklch(14% 0.005 260 / 0.66);
  --panel-surface: linear-gradient(180deg, oklch(19.2% 0.006 260 / 0.91) 0%, oklch(16.0% 0.005 260 / 0.94) 100%);
  --glass-border: oklch(100% 0 0 / 0.12);
  --glass-border-strong: oklch(100% 0 0 / 0.21);
  --glass-highlight: inset 0 1px 0 oklch(100% 0 0 / 0.11);
  --glass-dark-chip: oklch(9% 0.005 260 / 0.72);
  --panel-blur: blur(10px) saturate(1.12);
  --float-blur: blur(16px) saturate(1.15);
  --color-active-surface: oklch(25.5% 0.024 74 / 0.92);
  --ambient-veil: radial-gradient(ellipse at 50% 22%, oklch(10% 0.005 260 / 0.78) 0%, oklch(8% 0.005 260 / 0.89) 100%);
  --ambient-filter: blur(7px) saturate(0.82) brightness(0.56);
  --photo-ink: oklch(96% 0.004 80);
  --photo-ink-2: oklch(86% 0.006 80);
  --photo-price: oklch(86% 0.104 76);
  --sheet-veil: oklch(9% 0.006 260 / 0.70);

  --color-ink: oklch(95% 0.005 80);
  --color-ink-2: oklch(82% 0.006 80);
  --color-muted: oklch(71% 0.006 80);
  --color-rule: oklch(100% 0 0 / 0.10);
  --color-rule-strong: oklch(100% 0 0 / 0.18);

  --color-accent: oklch(77% 0.118 74);
  --color-accent-hi: oklch(83% 0.112 74);
  --color-accent-soft: oklch(77% 0.118 74 / 0.16);
  --color-accent-bd: oklch(77% 0.118 74 / 0.50);
  --color-accent-text: oklch(86% 0.104 76);
  --color-accent-ink: oklch(15% 0.020 68);
  --color-shimmer: oklch(77% 0.118 74 / 0.22);

  --color-celadon: oklch(76% 0.098 164);
  --color-celadon-soft: oklch(76% 0.098 164 / 0.15);
  --color-celadon-bd: oklch(76% 0.098 164 / 0.44);

  --color-slate-soft: oklch(100% 0 0 / 0.07);
  --color-slate-bd: oklch(100% 0 0 / 0.22);
  --color-slate-text: oklch(86% 0.006 80);

  /* 陶土紅警示：與香檳金拉開 >45° 色相角，避免紅眼與特價金混淆 */
  --color-amber-soft: oklch(62% 0.125 26 / 0.18);
  --color-amber-bd: oklch(68% 0.120 26 / 0.44);
  --color-amber-ink: oklch(79% 0.115 26);

  --color-early-soft: oklch(76% 0.088 215 / 0.18);
  --color-early-bd: oklch(76% 0.088 215 / 0.48);
  --color-early-text: oklch(86% 0.072 215);

  --color-focus: oklch(82% 0.116 74);
  --scrim-accordion: linear-gradient(180deg, oklch(8% 0.004 60 / 0.10) 0%, oklch(8% 0.004 60 / 0.36) 54%, oklch(7% 0.005 60 / 0.92) 100%);
  --shadow-glass: 0 4px 16px oklch(4% 0.006 260 / 0.40), 0 22px 46px -24px oklch(3% 0.006 260 / 0.80);

  --trend-lcc: oklch(81% 0.116 74);
  --trend-fsc: oklch(76% 0.098 164);
  --trend-grid: oklch(100% 0 0 / 0.09);
  --trend-label: oklch(74% 0.006 80);
  --trend-dot-bg: oklch(20.5% 0.006 260);
  --scrollbar-thumb: oklch(42% 0.008 260 / 0.55);

  --font-display: "Cormorant Garamond", "Noto Serif TC", Georgia, serif;
  --font-body: "Hanken Grotesk", "Noto Sans TC", "Microsoft JhengHei", system-ui, sans-serif;
  --radius-lg: 16px;
  --radius-md: 12px;
  --radius-sm: 8px;
  --radius-pill: 999px;
  --container: 1380px;
  --gutter: 28px;
  --dur-fast: 150ms;
  --dur-med: 320ms;
}

:root[data-theme="light"] {
  color-scheme: light;
  --color-paper: oklch(95.5% 0.008 82);
  --color-paper-2: oklch(97.5% 0.006 82);
  --color-card: oklch(99% 0.004 82);
  --glass-surface: oklch(99% 0.005 82 / 0.90);
  --glass-surface-strong: oklch(99.5% 0.004 82 / 0.96);
  --glass-surface-soft: oklch(94.5% 0.008 82 / 0.85);
  --panel-surface: var(--glass-surface);
  --glass-border: oklch(22% 0.015 250 / 0.12);
  --glass-border-strong: oklch(22% 0.015 250 / 0.22);
  --glass-highlight: inset 0 0 0 0 transparent;
  --panel-blur: none;
  --float-blur: blur(14px);
  --color-active-surface: oklch(92% 0.024 76 / 0.96);
  --ambient-veil: oklch(95.5% 0.008 82 / 1);
  --ambient-filter: none;

  --color-ink: oklch(20% 0.016 250);
  --color-ink-2: oklch(34% 0.016 250);
  --color-muted: oklch(46% 0.016 250);
  --color-rule: oklch(22% 0.015 250 / 0.11);
  --color-rule-strong: oklch(22% 0.015 250 / 0.20);

  --color-accent: oklch(47% 0.118 68);
  --color-accent-hi: oklch(41% 0.118 68);
  --color-accent-soft: oklch(58% 0.115 70 / 0.13);
  --color-accent-bd: oklch(50% 0.115 68 / 0.44);
  --color-accent-text: oklch(43% 0.116 66);
  --color-accent-ink: oklch(98.5% 0.005 80);
  --color-shimmer: oklch(58% 0.115 70 / 0.20);

  --color-celadon: oklch(42% 0.098 164);
  --color-celadon-soft: oklch(52% 0.095 164 / 0.13);
  --color-celadon-bd: oklch(45% 0.095 164 / 0.40);

  --color-slate-soft: oklch(22% 0.015 250 / 0.07);
  --color-slate-bd: oklch(22% 0.015 250 / 0.22);
  --color-slate-text: oklch(34% 0.016 250);

  --color-amber-soft: oklch(56% 0.125 26 / 0.14);
  --color-amber-bd: oklch(50% 0.120 26 / 0.36);
  --color-amber-ink: oklch(43% 0.122 26);

  --color-early-soft: oklch(52% 0.092 218 / 0.13);
  --color-early-bd: oklch(48% 0.092 218 / 0.38);
  --color-early-text: oklch(40% 0.092 218);

  --color-focus: oklch(47% 0.118 68);
  --shadow-glass: 0 4px 16px oklch(20% 0.015 250 / 0.07), 0 18px 40px -22px oklch(20% 0.015 250 / 0.14);

  --trend-lcc: oklch(47% 0.118 68);
  --trend-fsc: oklch(42% 0.098 164);
  --trend-grid: oklch(22% 0.015 250 / 0.11);
  --trend-label: oklch(42% 0.016 250);
  --trend-dot-bg: oklch(99% 0.004 82);
  --scrollbar-thumb: oklch(55% 0.012 82 / 0.45);
}
:root[data-theme="light"] .ambient-layer { display: none; }

*, *::before, *::after { box-sizing: border-box; }
html {
  scrollbar-gutter: stable;
  scrollbar-width: thin;
  scrollbar-color: var(--scrollbar-thumb) transparent;
}
html, body { overflow-x: clip; }
body {
  margin: 0;
  position: relative;
  background: var(--color-paper);
  color: var(--color-ink);
  font-family: var(--font-body);
  font-size: 0.94rem;
  line-height: 1.55;
  font-variant-numeric: tabular-nums;
  -webkit-font-smoothing: antialiased;
}
:focus-visible { outline: 2px solid var(--color-focus); outline-offset: 2px; }
button, input, select { font: inherit; color: inherit; }
button, a, select, summary { cursor: pointer; }
/* 僅對小型操作按鈕與 CTA 套用按壓回饋，排除大型風琴與回程卡片 */
.paper-toggle:active:not(:disabled),
.country-tab:active:not(:disabled),
.e-chip:active:not(:disabled),
.seg-btn:active:not(:disabled),
.quiet-action:active:not(:disabled),
.quiet-chip:active:not(:disabled),
.btn-primary:active,
.btn-secondary:active,
.expand-btn:active:not(:disabled),
.sheet-close:active:not(:disabled),
.back-top:active:not(:disabled),
.active-pill:active:not(:disabled) {
  transform: scale(0.97);
}
h1, h2, h3 {
  margin: 0;
  font-family: var(--font-display);
  font-weight: 700;
  line-height: 1.1;
  overflow-wrap: break-word;
  min-width: 0;
  text-wrap: balance;
}
p { margin: 0; }
svg { display: block; }
[hidden], .hidden { display: none !important; }

.skip-link {
  position: fixed;
  top: -120px;
  left: 16px;
  z-index: 120;
  padding: 8px 16px;
  border-radius: var(--radius-pill);
  background: var(--color-accent);
  color: var(--color-accent-ink);
  font-size: 0.8rem;
  font-weight: 700;
  text-decoration: none;
  box-shadow: var(--shadow-glass);
  transition: top var(--dur-fast) ease;
}
.skip-link:focus { top: 14px; }

/* 固定低彩暗色背景層 */
.ambient-backdrop {
  position: fixed;
  inset: 0;
  z-index: 0;
  pointer-events: none;
  overflow: hidden;
  contain: strict;
  background: var(--color-paper);
}
.ambient-layer {
  position: absolute;
  inset: -36px;
  background-size: cover;
  background-position: center;
  filter: var(--ambient-filter);
  transform: scale(1.06);
}
.ambient-veil {
  position: absolute;
  inset: 0;
  background: var(--ambient-veil);
}

.wrap {
  width: 100%;
  max-width: var(--container);
  margin-inline: auto;
  padding-inline: var(--gutter);
}

/* 融合式報頭 */
.masthead {
  position: relative;
  z-index: 1;
  padding-block: 24px 6px;
}
.masthead-divider {
  padding-bottom: 18px;
  border-bottom: 1px solid var(--color-rule-strong);
}
.masthead-row {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  justify-content: space-between;
  gap: 14px 24px;
}
.masthead-title-wrap {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.masthead-top-line {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
}
.hero-title {
  font-size: clamp(1.9rem, 3.1vw, 2.65rem);
  letter-spacing: -0.02em;
  color: var(--color-ink);
}
.masthead-meta-wrap {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 12px;
}
.masthead-meta {
  font-size: 0.8rem;
  color: var(--color-ink-2);
}
.stale-badge {
  display: inline-flex;
  align-items: center;
  padding: 2px 10px;
  border-radius: var(--radius-sm);
  background: var(--color-amber-soft);
  border: 1px solid var(--color-amber-bd);
  color: var(--color-amber-ink);
  font-size: 0.72rem;
  font-weight: 600;
}
.masthead-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.paper-toggle {
  min-height: 36px;
  padding: 6px 14px;
  border-radius: var(--radius-pill);
  border: 1px solid var(--glass-border);
  background: var(--glass-surface-soft);
  color: var(--color-ink-2);
  font-size: 0.78rem;
  font-weight: 600;
  transition: background-color var(--dur-fast) ease, border-color var(--dur-fast) ease, color var(--dur-fast) ease, transform 90ms ease;
}
.paper-toggle:hover { border-color: var(--glass-border-strong); color: var(--color-ink); }
.paper-toggle[aria-pressed="true"] {
  border-color: var(--color-accent-bd);
  background: var(--color-active-surface);
  color: var(--color-accent-text);
}
.theme-toggle {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.help-details {
  margin-top: 10px;
  font-size: 0.78rem;
  color: var(--color-ink-2);
}
.help-details summary {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  list-style: none;
  font-weight: 600;
}
.help-details summary::-webkit-details-marker { display: none; }
.help-details summary:hover { color: var(--color-accent-text); }
.help-body {
  margin-top: 10px;
  padding: 12px 16px;
  border-radius: var(--radius-md);
  background: var(--glass-surface-strong);
  backdrop-filter: var(--float-blur);
  -webkit-backdrop-filter: var(--float-blur);
  border: 1px solid var(--glass-border);
  color: var(--color-ink);
  line-height: 1.65;
  box-shadow: var(--glass-highlight), var(--shadow-glass);
}
.help-body ul { margin: 0; padding-left: 1.2em; }
.mini-table-wrap { overflow-x: auto; margin-top: 8px; }

.gallery-note {
  font-size: 0.78rem;
  font-weight: 500;
  color: var(--color-ink-2);
}
.seal-s,
.seal-a,
.seal-b,
.seal-inv {
  display: inline-flex;
  align-items: center;
  white-space: nowrap;
}
.seal-s {
  padding: 2px 8px;
  border-radius: var(--radius-sm);
  background: var(--color-accent-soft);
  color: var(--color-accent-text);
  border: 1px solid var(--color-accent-bd);
  font-size: 0.72rem;
  font-weight: 700;
}
.seal-a {
  padding: 2px 8px;
  border-radius: var(--radius-sm);
  background: var(--color-slate-soft);
  color: var(--color-slate-text);
  border: 1px solid var(--color-slate-bd);
  font-size: 0.72rem;
  font-weight: 600;
}
.seal-b {
  padding: 2px 8px;
  border-radius: var(--radius-sm);
  background: var(--glass-surface-soft);
  color: var(--color-muted);
  border: 1px solid var(--glass-border);
  font-size: 0.72rem;
  font-weight: 600;
}
.seal-inv {
  padding: 2px 8px;
  border-radius: var(--radius-sm);
  background: var(--color-celadon-soft);
  color: var(--color-celadon);
  border: 1px solid var(--color-celadon-bd);
  font-size: 0.72rem;
  font-weight: 600;
}
.star-btn {
  width: 28px;
  height: 28px;
  border-radius: var(--radius-pill);
  border: 1px solid var(--glass-border-strong);
  background: var(--glass-surface-strong);
  color: var(--color-muted);
  display: grid;
  place-items: center;
  padding: 0;
  transition: border-color var(--dur-fast) ease, color var(--dur-fast) ease, background-color var(--dur-fast) ease;
}
.star-btn:hover { border-color: var(--color-accent-bd); color: var(--color-ink); }
.star-btn[aria-pressed="true"] {
  border-color: var(--color-accent-bd);
  background: var(--color-accent-soft);
  color: var(--color-accent-text);
}
@keyframes starBounce {
  0% { transform: scale(1); }
  50% { transform: scale(1.2); }
  100% { transform: scale(1); }
}
.star-btn[aria-pressed="true"] svg {
  fill: var(--color-accent-text);
  animation: starBounce 220ms cubic-bezier(0.22, 1, 0.36, 1);
}

.btn-primary,
.btn-secondary {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border-radius: var(--radius-pill);
  text-decoration: none;
  white-space: nowrap;
  transition: background-color var(--dur-fast) ease, border-color var(--dur-fast) ease, color var(--dur-fast) ease, transform 90ms ease;
}
.btn-primary {
  min-height: 30px;
  padding: 4px 12px;
  background: var(--color-accent);
  color: var(--color-accent-ink);
  font-size: 0.75rem;
  font-weight: 700;
}
.btn-primary:hover { background: var(--color-accent-hi); }
.btn-secondary {
  min-height: 32px;
  padding: 5px 12px;
  background: var(--glass-surface-strong);
  border: 1px solid var(--glass-border-strong);
  color: var(--color-ink);
  font-size: 0.74rem;
  font-weight: 500;
}
.btn-secondary:hover {
  background: var(--color-accent-soft);
  border-color: var(--color-accent-bd);
  color: var(--color-accent-text);
}

/* 常駐最低價風琴攝影廊 */
.gallery-hero {
  position: relative;
  z-index: 1;
  padding-block: 18px 8px;
}
.gallery-divider {
  padding-bottom: 18px;
  border-bottom: 1px solid var(--color-rule);
}
.gallery-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 12px;
  margin-bottom: 12px;
}
.geo-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.geo-sep {
  color: var(--color-muted);
  font-size: 0.78rem;
  user-select: none;
}
.country-strip {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.country-tab {
  min-height: 32px;
  padding: 4px 14px;
  border-radius: var(--radius-pill);
  border: 1px solid var(--glass-border);
  background: var(--glass-surface-soft);
  color: var(--color-ink-2);
  font-size: 0.78rem;
  font-weight: 600;
  transition: background-color var(--dur-fast) ease, color var(--dur-fast) ease, border-color var(--dur-fast) ease, transform 90ms ease;
}
.country-tab:hover { border-color: var(--glass-border-strong); color: var(--color-ink); }
.country-tab[aria-pressed="true"] {
  background: var(--color-active-surface);
  border-color: var(--color-accent-bd);
  color: var(--color-accent-text);
}

.accordion-rail {
  display: flex;
  gap: 8px;
  height: 300px;
  contain: layout style;
  scrollbar-width: thin;
  scrollbar-color: var(--scrollbar-thumb) transparent;
}
.accordion-rail.is-empty {
  height: auto;
}
.acc-panel {
  position: relative;
  flex: 1 1 0;
  min-width: 82px;
  border: 1px solid var(--glass-border);
  border-radius: var(--radius-lg);
  overflow: hidden;
  background: var(--color-paper);
  color: var(--color-ink);
  padding: 0;
  text-align: left;
  contain: layout style paint;
  box-shadow: var(--shadow-glass);
  transition: flex-grow 360ms cubic-bezier(0.22, 1, 0.36, 1), border-color var(--dur-fast) ease, box-shadow var(--dur-fast) ease;
}
.acc-panel.is-open {
  flex: 3.1 1 0;
  border-color: var(--glass-border-strong);
}
.acc-panel[aria-pressed="true"] {
  border-color: var(--color-accent);
  box-shadow: 0 0 0 1px var(--color-accent), var(--shadow-glass);
}
.acc-img {
  position: absolute;
  top: 0;
  left: 50%;
  translate: -50% 0;
  width: max(100%, 380px);
  height: 100%;
  max-width: none;
  object-fit: cover;
  transform: scale(1.03);
  backface-visibility: hidden;
  transition: transform 360ms cubic-bezier(0.22, 1, 0.36, 1), opacity var(--dur-med) ease;
  opacity: 0.80;
}
.acc-panel.is-open .acc-img {
  transform: scale(1);
  opacity: 0.95;
}
.acc-panel[aria-pressed="true"] .acc-img {
  opacity: 1;
  transform: scale(1);
}
/* 以暗色遮罩純 opacity 取代 filter: saturate() 動畫，維持純 GPU 合成 */
.acc-dim {
  position: absolute;
  inset: 0;
  background: var(--color-paper);
  opacity: 0;
  pointer-events: none;
  transition: opacity 260ms ease;
}
.accordion-rail.has-city-selection .acc-panel[aria-pressed="false"] .acc-dim {
  opacity: 0.56;
}
.accordion-rail.has-city-selection .acc-panel[aria-pressed="false"]:hover .acc-dim,
.accordion-rail.has-city-selection .acc-panel[aria-pressed="false"]:focus-visible .acc-dim {
  opacity: 0.16;
}
.acc-scrim {
  position: absolute;
  inset: 0;
  background: var(--scrim-accordion);
  pointer-events: none;
  border-radius: inherit;
}

.acc-collapsed {
  position: absolute;
  inset: 0;
  z-index: 2;
  padding: 12px 6px;
  display: flex;
  flex-direction: column;
  justify-content: flex-end;
  align-items: center;
  text-align: center;
  pointer-events: none;
  opacity: 0;
  transition: opacity 150ms ease;
}
.js .acc-panel:not(.is-open) .acc-collapsed { opacity: 1; }
.js .acc-panel.is-open .acc-collapsed { opacity: 0; }
.acc-mini-bottom {
  width: 100%;
  padding: 6px 4px;
  border-radius: var(--radius-sm);
  background: var(--glass-dark-chip);
  border: 1px solid transparent;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 2px;
}
.acc-panel[aria-pressed="true"] .acc-mini-bottom {
  border-color: var(--color-accent-bd);
}
.acc-mini-city {
  font-size: 0.82rem;
  font-weight: 700;
  color: var(--photo-ink);
  white-space: nowrap;
}
.acc-mini-price {
  font-family: var(--font-body);
  font-size: 0.94rem;
  font-weight: 700;
  line-height: 1.1;
  font-variant-numeric: tabular-nums;
  letter-spacing: -0.02em;
  color: var(--photo-price);
  white-space: nowrap;
}

.acc-body {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  z-index: 3;
  min-width: 220px;
  padding: 16px;
  display: flex;
  flex-direction: column;
  justify-content: flex-end;
  color: var(--photo-ink);
  pointer-events: none;
  transform: translateY(5px);
  transition: opacity 180ms ease, transform 240ms cubic-bezier(0.22, 1, 0.36, 1);
}
.js .acc-panel:not(.is-open) .acc-body {
  opacity: 0;
  transform: translateY(5px);
}
.js .acc-panel.is-open .acc-body {
  opacity: 1;
  transform: translateY(0);
}
.acc-city-row {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 10px;
}
.acc-city-name {
  font-family: var(--font-display);
  font-size: 1.85rem;
  font-weight: 700;
  line-height: 1;
  white-space: nowrap;
}
.acc-city-price {
  font-family: var(--font-body);
  font-size: 1.42rem;
  font-weight: 700;
  line-height: 1;
  font-variant-numeric: tabular-nums;
  letter-spacing: -0.02em;
  color: var(--photo-price);
  white-space: nowrap;
}

/* 滑展／收縮共用抽屜（CSS Grid 0fr -> 1fr，無突兀彈出） */
.drawer-collapse {
  display: grid;
  grid-template-rows: 1fr;
  opacity: 1;
  transition: grid-template-rows 280ms cubic-bezier(0.22, 1, 0.36, 1), opacity 220ms ease;
}
.js .drawer-collapse:not(.is-open) {
  grid-template-rows: 0fr;
  opacity: 0;
  pointer-events: none;
}
.drawer-inner {
  overflow: hidden;
  min-height: 0;
}

/* 主體雙欄與篩選工具列 */
.almanac-main {
  position: relative;
  padding-block: 22px 36px;
}
.filter-toolbar {
  position: relative;
  z-index: 1;
  padding: 16px 18px;
  border-radius: var(--radius-lg);
  background: var(--panel-surface);
  border: 1px solid var(--glass-border);
  color: var(--color-ink);
  box-shadow: var(--glass-highlight), var(--shadow-glass);
  margin-bottom: 20px;
}
.toolbar-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.view-primary-row {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}
.quick-chips {
  flex: 1 1 auto;
}
.toolbar-actions {
  margin-left: auto;
}
.mobile-drawer-actions {
  margin-top: 12px;
  padding-top: 12px;
  border-top: 1px solid var(--color-rule);
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 8px;
}
@media (min-width: 761px) {
  #btn-toggle-chart { order: 1; margin-left: auto; }
  #btn-more-filters { order: 2; }
}
.chip-group {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.seg-group {
  display: inline-flex;
  padding: 4px;
  border-radius: var(--radius-pill);
  background: var(--glass-surface-soft);
  border: 1px solid var(--glass-border);
}
.seg-btn {
  min-height: 30px;
  padding: 4px 12px;
  border: 0;
  border-radius: var(--radius-pill);
  background: transparent;
  color: var(--color-ink-2);
  font-size: 0.78rem;
  font-weight: 600;
  transition: background-color var(--dur-fast) ease, color var(--dur-fast) ease, box-shadow var(--dur-fast) ease, transform 90ms ease;
}
.seg-btn:hover { color: var(--color-ink); }
.seg-btn[aria-pressed="true"] {
  background: var(--color-active-surface);
  color: var(--color-accent-text);
  box-shadow: inset 0 0 0 1px var(--color-accent-bd);
}
.e-chip {
  min-height: 33px;
  padding: 4px 12px;
  border-radius: var(--radius-pill);
  border: 1px solid var(--glass-border);
  background: var(--glass-surface-soft);
  color: var(--color-ink-2);
  font-size: 0.78rem;
  font-weight: 600;
  transition: border-color var(--dur-fast) ease, background-color var(--dur-fast) ease, color var(--dur-fast) ease, transform 90ms ease;
}
.e-chip:hover:not(:disabled) { border-color: var(--glass-border-strong); color: var(--color-ink); }
.e-chip:disabled { opacity: 0.4; cursor: not-allowed; }
.e-chip[aria-pressed="true"],
.e-chip[aria-expanded="true"] {
  border-color: var(--color-accent-bd);
  background: var(--color-active-surface);
  color: var(--color-accent-text);
}
.quiet-action {
  min-height: 32px;
  padding: 4px 8px;
  border: 0;
  border-radius: var(--radius-sm);
  background: transparent;
  color: var(--color-ink-2);
  font-size: 0.78rem;
  font-weight: 600;
  transition: background-color var(--dur-fast) ease, color var(--dur-fast) ease, transform 90ms ease;
}
.quiet-action:hover:not(:disabled) {
  background: var(--glass-surface-soft);
  color: var(--color-ink);
}
.quiet-action:disabled { opacity: 0.4; cursor: not-allowed; }
.quiet-chip {
  min-height: 32px;
  padding: 4px 12px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--glass-border);
  background: var(--glass-surface-soft);
  color: var(--color-ink-2);
  font-size: 0.78rem;
  font-weight: 600;
  transition: border-color var(--dur-fast) ease, background-color var(--dur-fast) ease, color var(--dur-fast) ease, transform 90ms ease;
}
.quiet-chip:hover { border-color: var(--glass-border-strong); color: var(--color-ink); }
.quiet-chip[aria-pressed="true"] {
  border-color: var(--color-accent-bd);
  background: var(--color-active-surface);
  color: var(--color-accent-text);
}

.date-row {
  margin-top: 12px;
  padding-top: 12px;
  border-top: 1px solid var(--color-rule);
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}
.date-input {
  min-height: 32px;
  padding: 4px 10px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--glass-border-strong);
  background: var(--color-paper);
  color: var(--color-ink);
  font-size: 0.78rem;
}
.sub-panel {
  margin-top: 12px;
  padding: 14px;
  border-radius: var(--radius-md);
  background: var(--glass-surface-soft);
  border: 1px solid var(--glass-border);
}
.more-grid {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  gap: 10px;
}
.field {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.field label { font-size: 0.74rem; color: var(--color-muted); font-weight: 600; }
.field input,
.field select {
  min-height: 34px;
  padding: 5px 10px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--glass-border-strong);
  background: var(--color-paper);
  color: var(--color-ink);
  font-size: 0.8rem;
}
.mini-table { width: 100%; border-collapse: collapse; margin-top: 8px; font-size: 0.76rem; }
.mini-table th, .mini-table td {
  padding: 6px 8px;
  border-bottom: 1px solid var(--color-rule);
  text-align: right;
  white-space: nowrap;
}
.mini-table th:first-child, .mini-table td:first-child { text-align: left; }

.chart-stage { position: relative; margin-top: 10px; }
.chart-svg { width: 100%; height: auto; display: block; overflow: visible; }
.chart-svg .pt-marker {
  transform-box: fill-box;
  transform-origin: center;
  transition: transform 140ms cubic-bezier(0.22, 1, 0.36, 1);
}
.chart-svg .pt-marker:hover,
.chart-svg .pt-marker:focus-visible,
.chart-svg .pt-marker.is-active {
  transform: scale(1.42);
}
.chart-legend {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 14px;
}
.legend-item {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.legend-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  flex-shrink: 0;
}
.legend-dot.is-lcc { background: var(--trend-lcc); }
.legend-dot.is-fsc { background: var(--trend-fsc); border-radius: 2px; }
.chart-tooltip {
  position: absolute;
  left: 0;
  top: 0;
  pointer-events: none;
  padding: 8px 12px;
  border-radius: var(--radius-sm);
  background: var(--color-card);
  backdrop-filter: var(--float-blur);
  -webkit-backdrop-filter: var(--float-blur);
  border: 1px solid var(--color-accent-bd);
  color: var(--color-ink);
  font-size: 0.75rem;
  max-width: calc(100% - 16px);
  box-shadow: var(--glass-highlight), var(--shadow-glass);
  opacity: 0;
  visibility: hidden;
  transform: translate3d(0, 0, 0);
  transition: opacity 140ms ease, visibility 0s linear 140ms;
  z-index: 10;
}
.chart-tooltip.visible {
  opacity: 1;
  visibility: visible;
  transition: opacity 140ms ease, visibility 0s linear 0s;
}
.chart-tooltip.visible.is-sliding {
  transition: opacity 140ms ease, transform 150ms cubic-bezier(0.22, 1, 0.36, 1), visibility 0s linear 0s;
}

#active-filters-bar {
  transition: none;
}
.active-bar-inner {
  margin-top: 12px;
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
@keyframes pillPop {
  from { opacity: 0; transform: scale(0.95); }
  to { opacity: 1; transform: scale(1); }
}
.active-pill {
  padding: 4px 12px;
  border-radius: var(--radius-pill);
  border: 1px solid var(--color-accent-bd);
  background: var(--color-accent-soft);
  color: var(--color-accent-text);
  font-size: 0.74rem;
  font-weight: 600;
  transition: transform 90ms ease;
}
.active-pill.is-new {
  animation: pillPop 140ms cubic-bezier(0.22, 1, 0.36, 1) both;
}

/* 雙欄清單 + Sticky 活頁 */
.folio-split {
  display: grid;
  grid-template-columns: minmax(0, 1.45fr) minmax(290px, 0.75fr);
  gap: 24px;
  align-items: start;
}
.index-panel {
  position: relative;
  z-index: 1;
  background: var(--panel-surface);
  border: 1px solid var(--glass-border);
  border-radius: var(--radius-lg);
  padding: 18px 20px;
  color: var(--color-ink);
  box-shadow: var(--glass-highlight), var(--shadow-glass);
}
#index-list {
  contain: layout style;
}
.status-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding-bottom: 12px;
  border-bottom: 1px solid var(--color-rule-strong);
  font-size: 0.8rem;
  color: var(--color-ink-2);
}
.status-controls {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.sort-select {
  min-height: 32px;
  padding: 4px 10px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--glass-border-strong);
  background: var(--color-paper);
  color: var(--color-ink);
  font-size: 0.78rem;
}

@keyframes listBatchFade {
  from { opacity: 0.78; }
  to { opacity: 1; }
}
#index-list.is-batch-refresh {
  animation: listBatchFade 130ms ease-out;
}
.index-row {
  position: relative;
  display: grid;
  grid-template-columns: 30px minmax(0, 1.25fr) minmax(0, 1fr) 122px;
  gap: 12px;
  align-items: center;
  padding: 14px 12px;
  border-bottom: 1px solid var(--color-rule);
  cursor: pointer;
  contain: layout style;
  content-visibility: auto;
  contain-intrinsic-size: auto 74px;
  transition: background-color var(--dur-fast) ease;
}
.index-row::before {
  content: "";
  position: absolute;
  left: 0;
  top: 0;
  bottom: 0;
  width: 3px;
  background: var(--color-accent);
  opacity: 0;
  transition: opacity var(--dur-fast) ease;
}
.index-row:focus-visible { outline-offset: -2px; }
.index-row.is-group-expanded {
  background: var(--glass-surface-strong);
  border-radius: var(--radius-md);
  border-bottom-color: transparent;
  box-shadow: inset 0 0 0 1px var(--color-rule-strong);
  overflow: hidden;
  scroll-margin-top: 12px;
}
.index-row.is-group-expanded.is-focused {
  box-shadow: inset 0 0 0 1px var(--color-accent-bd);
}
.group-children-tray {
  margin: 4px 0 12px 24px;
  border: 1px solid var(--color-rule-strong);
  border-radius: var(--radius-md);
  background: var(--glass-surface-soft);
  overflow: hidden;
}
.group-children-tray .index-row.is-child {
  background: transparent;
  padding: 8px 12px;
  content-visibility: auto;
  contain-intrinsic-size: auto 58px;
}
.group-children-tray .index-row.is-child:hover,
.group-children-tray .index-row.is-child.is-focused {
  background: var(--glass-surface-strong);
}
.group-children-tray .index-row.is-child.is-focused {
  box-shadow: inset 0 0 0 1px var(--color-accent-bd);
}
.group-children-tray .index-row.is-child:last-of-type {
  border-bottom: 0;
}
.index-row.is-child .row-route .row-title {
  font-size: 0.88rem;
  font-weight: 600;
  color: var(--color-ink-2);
}
.child-branch {
  color: var(--color-muted);
  font-weight: 400;
}
.index-row.is-child .row-price-num {
  font-size: 1.02rem;
}
.group-collapse-foot {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
  width: 100%;
  min-height: 36px;
  padding: 8px 12px;
  border: 0;
  border-top: 1px solid var(--color-rule);
  background: var(--glass-surface);
  color: var(--color-accent-text);
  font-size: 0.76rem;
  font-weight: 600;
  transition: background-color var(--dur-fast) ease, color var(--dur-fast) ease;
}
.group-collapse-foot:hover {
  background: var(--color-accent-soft);
  color: var(--color-ink);
}
.group-children-tray .index-row.is-child:focus-visible,
.group-collapse-foot:focus-visible {
  outline-offset: -2px;
}
.index-row:hover,
.index-row.is-focused {
  background: var(--glass-surface-strong);
}
.index-row.is-focused::before {
  opacity: 1;
}
.row-star {
  display: flex;
  align-items: center;
  justify-content: center;
}
.row-title {
  font-weight: 700;
  color: var(--color-ink);
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}
.row-sub {
  margin-top: 3px;
  font-size: 0.76rem;
  color: var(--color-muted);
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}
.slot-tag {
  display: inline-flex;
  align-items: center;
  white-space: nowrap;
  padding: 1px 6px;
  border-radius: 4px;
  background: var(--glass-surface-soft);
  border: 1px solid var(--glass-border);
  color: var(--color-ink-2);
  font-size: 0.72rem;
  font-weight: 500;
}
.slot-tag.is-redeye {
  background: var(--color-amber-soft);
  border-color: var(--color-amber-bd);
  color: var(--color-amber-ink);
  font-weight: 600;
}
.slot-tag.is-early-land {
  background: var(--color-early-soft);
  border-color: var(--color-early-bd);
  color: var(--color-early-text);
}
.slot-tag.is-late-ret {
  background: var(--color-celadon-soft);
  border-color: var(--color-celadon-bd);
  color: var(--color-celadon);
  font-weight: 600;
}
.row-price {
  text-align: right;
  font-variant-numeric: tabular-nums;
}
.row-price-num {
  font-family: var(--font-body);
  font-size: 1.16rem;
  font-weight: 700;
  line-height: 1.1;
  font-variant-numeric: tabular-nums;
  letter-spacing: -0.02em;
  color: var(--color-ink);
}
.index-row.is-tier-s .row-price-num {
  color: var(--color-accent-text);
}
.row-price-sub {
  margin-top: 3px;
  font-size: 0.72rem;
  color: var(--color-muted);
  font-weight: 500;
  white-space: nowrap;
}
.expand-btn {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 4px 8px;
  border-radius: var(--radius-pill);
  border: 1px solid var(--glass-border-strong);
  background: var(--glass-surface-soft);
  color: var(--color-ink-2);
  font-size: 0.72rem;
  font-weight: 600;
  line-height: 1.3;
  white-space: nowrap;
  transition: border-color var(--dur-fast) ease, background-color var(--dur-fast) ease, color var(--dur-fast) ease, transform 90ms ease;
}
.expand-btn:hover { border-color: var(--color-accent-bd); color: var(--color-accent-text); }
.expand-btn[aria-expanded="true"] {
  border-color: var(--color-accent-bd);
  background: var(--color-active-surface);
  color: var(--color-accent-text);
  font-weight: 700;
}
.expand-chevron {
  transition: transform 200ms cubic-bezier(0.22, 1, 0.36, 1);
}
.expand-btn[aria-expanded="true"] .expand-chevron {
  transform: rotate(180deg);
}

/* 右側 Sticky 活頁預覽與回程選項 */
.folio-rail {
  position: sticky;
  top: 18px;
  max-height: calc(100vh - 36px);
  max-height: calc(100dvh - 36px);
  display: flex;
  flex-direction: column;
  gap: 12px;
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
  scrollbar-width: thin;
  scrollbar-color: var(--scrollbar-thumb) transparent;
}
.folio-preview,
.folio-returns {
  background: var(--panel-surface);
  border: 1px solid var(--glass-border);
  border-radius: var(--radius-lg);
  overflow: hidden;
  contain: layout style;
  color: var(--color-ink);
  box-shadow: var(--glass-highlight), var(--shadow-glass);
}
.folio-preview {
  flex: 0 0 auto;
}
.folio-photo-wrap {
  position: relative;
  height: 132px;
  background: var(--color-paper);
  overflow: hidden;
}
.folio-photo {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: cover;
  opacity: 0;
  transform: scale(1.03);
  transition: opacity 260ms ease, transform 320ms cubic-bezier(0.22, 1, 0.36, 1);
}
.folio-photo.is-active {
  opacity: 1;
  transform: scale(1);
}
.folio-photo-caption {
  position: absolute;
  left: 14px;
  right: 14px;
  bottom: 12px;
  color: var(--photo-ink);
  z-index: 2;
}
.folio-cap-en { font-size: 0.74rem; color: var(--photo-ink-2); }
.folio-cap-city { font-family: var(--font-display); font-size: 1.55rem; font-weight: 700; }
.folio-photo-scrim {
  position: absolute;
  inset: 0;
  z-index: 1;
  background: var(--scrim-accordion);
}
.folio-body {
  padding: 14px 16px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.folio-row {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  gap: 10px;
  font-size: 0.8rem;
  padding-bottom: 8px;
  border-bottom: 1px solid var(--color-rule);
  border-radius: 4px;
}
.folio-row > span:first-child {
  flex-shrink: 0;
  white-space: nowrap;
}
.folio-row > strong {
  text-align: right;
  min-width: 0;
}
.folio-price-em {
  display: inline-block;
  padding: 1px 6px;
  margin-right: -6px;
  border-radius: 6px;
  font-family: var(--font-body);
  font-size: 1.08rem;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
  letter-spacing: -0.02em;
  color: var(--color-accent-text);
}
.folio-note {
  padding: 10px 12px;
  border-radius: var(--radius-sm);
  background: var(--glass-surface-strong);
  border: 1px solid var(--glass-border);
  border-left-width: 3px;
  font-size: 0.76rem;
  color: var(--color-ink);
  display: flex;
  flex-direction: column;
  gap: 3px;
}
.folio-note-title {
  font-weight: 700;
  font-size: 0.78rem;
}
.folio-note-text {
  color: var(--color-ink-2);
  line-height: 1.5;
}
.folio-note.is-breakthrough {
  background-color: var(--glass-surface-strong);
  background-image: linear-gradient(var(--color-celadon-soft), var(--color-celadon-soft));
  border-color: var(--color-celadon-bd);
  border-left-color: var(--color-celadon);
}
.folio-note.is-breakthrough .folio-note-title { color: var(--color-celadon); }
.folio-note.is-low {
  background-color: var(--glass-surface-strong);
  background-image: linear-gradient(var(--color-accent-soft), var(--color-accent-soft));
  border-color: var(--color-accent-bd);
  border-left-color: var(--color-accent);
}
.folio-note.is-low .folio-note-title { color: var(--color-accent-text); }
.folio-note.is-high {
  background-color: var(--glass-surface-strong);
  background-image: linear-gradient(var(--color-amber-soft), var(--color-amber-soft));
  border-color: var(--color-amber-ink);
  border-left-color: var(--color-amber-ink);
}
.folio-note.is-high .folio-note-title { color: var(--color-amber-ink); }
.folio-foot {
  margin-top: 4px;
  padding-top: 10px;
  border-top: 1px solid var(--color-rule);
  display: grid;
  grid-template-columns: minmax(0, 1.32fr) minmax(0, 1.02fr) minmax(0, 0.84fr);
  gap: 6px;
}
.folio-cta {
  width: 100%;
  min-width: 0;
  min-height: 34px;
  padding: 4px 4px;
  font-size: 0.72rem;
  overflow: hidden;
  text-overflow: ellipsis;
}
.folio-returns {
  flex: 1 1 auto;
  min-height: 0;
  padding: 14px 16px;
  display: flex;
  flex-direction: column;
  gap: 8px;
  overflow: hidden;
}
.folio-returns:has(.ret-list) {
  min-height: 210px;
}
.ret-head {
  flex: 0 0 auto;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.ret-title {
  font-size: 1.08rem;
  color: var(--color-ink);
}
.ret-route-tag {
  padding: 2px 8px;
  border-radius: var(--radius-pill);
  border: 1px solid var(--glass-border);
  background: var(--glass-surface-soft);
  color: var(--color-ink-2);
  font-size: 0.72rem;
  font-weight: 600;
  white-space: nowrap;
}
.ret-sub {
  flex: 0 0 auto;
  font-size: 0.74rem;
  color: var(--color-muted);
}
.ret-list {
  flex: 1 1 auto;
  min-height: 0;
  display: flex;
  flex-direction: column;
  gap: 8px;
  overflow-y: auto;
  padding-right: 4px;
  scrollbar-width: thin;
  scrollbar-color: var(--scrollbar-thumb) transparent;
}
/* 矮視口桌機改由 .folio-rail 單一捲軸統一瀏覽，避免內外雙捲軸卡住 */
@media (max-height: 820px) and (min-width: 1025px) {
  .folio-returns,
  .folio-returns:has(.ret-list) {
    flex: 0 0 auto;
    min-height: 0;
    overflow: visible;
  }
  .ret-list {
    overflow-y: visible;
    padding-right: 0;
  }
}
.ret-option {
  width: 100%;
  text-align: left;
  padding: 10px 12px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--glass-border);
  background: var(--glass-surface-soft);
  color: var(--color-ink);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  transition: background-color var(--dur-fast) ease, border-color var(--dur-fast) ease;
}
.ret-option:hover {
  background: var(--glass-surface-strong);
  border-color: var(--glass-border-strong);
}
.ret-option[aria-pressed="true"] {
  background: var(--color-active-surface);
  border-color: var(--color-accent-bd);
}
.ret-opt-main {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.ret-opt-time {
  font-size: 0.84rem;
  font-weight: 700;
  color: var(--color-ink);
  font-variant-numeric: tabular-nums;
}
.ret-opt-meta {
  font-size: 0.72rem;
  color: var(--color-muted);
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}
.ret-opt-price {
  flex-shrink: 0;
  text-align: right;
  font-variant-numeric: tabular-nums;
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 2px;
}
.ret-opt-delta {
  font-size: 0.72rem;
  font-weight: 600;
  color: var(--color-muted);
}
.ret-opt-delta.is-base {
  color: var(--color-celadon);
}
.ret-opt-total {
  font-family: var(--font-body);
  font-size: 0.98rem;
  font-weight: 700;
  line-height: 1.1;
  font-variant-numeric: tabular-nums;
  letter-spacing: -0.02em;
  color: var(--color-accent-text);
}

html.sheet-locked,
body.sheet-locked {
  overflow: hidden;
}
.sheet-body {
  display: contents;
}
.mobile-cue,
.sheet-bar,
.sheet-backdrop {
  display: none;
}

.empty-box {
  padding: 36px 16px;
  text-align: center;
  color: var(--color-ink-2);
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 14px;
}
.empty-actions {
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  gap: 8px;
}
.pager {
  margin-top: 14px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  font-size: 0.78rem;
  color: var(--color-muted);
}
.pager-btns { display: flex; gap: 8px; }

.credits {
  position: relative;
  z-index: 1;
  margin-top: 26px;
  padding: 12px 16px;
  border-radius: var(--radius-md);
  background: var(--panel-surface);
  border: 1px solid var(--glass-border);
  box-shadow: var(--glass-highlight);
  font-size: 0.76rem;
  color: var(--color-ink-2);
  line-height: 1.6;
}
.credits a { color: var(--color-ink); }

.toast {
  position: fixed;
  bottom: calc(24px + env(safe-area-inset-bottom, 0px));
  left: 50%;
  transform: translateX(-50%) translateY(16px);
  padding: 8px 16px;
  border-radius: var(--radius-pill);
  background: var(--color-accent);
  color: var(--color-accent-ink);
  font-size: 0.8rem;
  font-weight: 700;
  opacity: 0;
  pointer-events: none;
  transition: opacity var(--dur-fast) ease, transform var(--dur-fast) ease;
  z-index: 95;
}
.toast.is-visible { opacity: 1; transform: translateX(-50%) translateY(0); }
.back-top {
  position: fixed;
  right: 20px;
  bottom: calc(20px + env(safe-area-inset-bottom, 0px));
  padding: 8px 16px;
  border-radius: var(--radius-pill);
  border: 1px solid var(--glass-border-strong);
  background: var(--glass-surface-strong);
  backdrop-filter: var(--float-blur);
  -webkit-backdrop-filter: var(--float-blur);
  color: var(--color-ink);
  font-size: 0.78rem;
  font-weight: 600;
  transition: opacity var(--dur-fast) ease, transform var(--dur-fast) ease, border-color var(--dur-fast) ease, color var(--dur-fast) ease, visibility 0s linear var(--dur-fast);
  z-index: 45;
}
.back-top:hover { border-color: var(--color-accent-bd); color: var(--color-accent-text); }
.js .back-top {
  opacity: 0;
  visibility: hidden;
  pointer-events: none;
  transform: translateY(10px);
}
.js .back-top.is-visible {
  opacity: 1;
  visibility: visible;
  pointer-events: auto;
  transform: translateY(0);
  transition: opacity var(--dur-fast) ease, transform var(--dur-fast) ease, border-color var(--dur-fast) ease, color var(--dur-fast) ease, visibility 0s linear 0s;
}
.js body.sheet-locked .back-top.is-visible,
body.sheet-locked .back-top { opacity: 0; visibility: hidden; pointer-events: none; }

@media (max-width: 1220px) {
  .accordion-rail {
    height: auto;
    overflow-x: auto;
    scroll-snap-type: x mandatory;
    overscroll-behavior-x: contain;
    -webkit-overflow-scrolling: touch;
    padding-bottom: 8px;
  }
  .acc-panel,
  .acc-panel.is-open {
    flex: 0 0 272px;
    height: 250px;
    scroll-snap-align: start;
  }
  .acc-img,
  .acc-panel.is-open .acc-img {
    left: 0;
    translate: none;
    width: 100%;
    transform: none;
    opacity: 0.94;
  }
  .acc-collapsed,
  .js .acc-panel:not(.is-open) .acc-collapsed,
  .js .acc-panel.is-open .acc-collapsed {
    display: none;
    opacity: 0;
  }
  .acc-body,
  .js .acc-panel:not(.is-open) .acc-body {
    width: 100%;
    min-width: 0;
    opacity: 1;
    transform: none;
  }
}
@media (max-width: 1024px) {
  /* 行動版關閉浮層 backdrop-filter 並拉高暗色面板不透明度，杜絕背景光斑透字 */
  :root:not([data-theme="light"]) {
    --glass-surface: oklch(16.5% 0.005 260 / 0.96);
    --glass-surface-strong: oklch(21.5% 0.006 260 / 0.98);
    --glass-surface-soft: oklch(14% 0.005 260 / 0.94);
    --panel-surface: var(--glass-surface);
  }
  .ambient-backdrop {
    bottom: auto;
    height: 120vh;
    height: 100lvh;
  }
  .help-body,
  .back-top,
  .chart-tooltip {
    backdrop-filter: none;
    -webkit-backdrop-filter: none;
  }
  .folio-split { grid-template-columns: minmax(0, 1fr); }
  .more-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .mobile-cue {
    display: inline-flex;
    margin-left: auto;
    color: var(--color-accent-text);
    font-weight: 600;
  }
  .sheet-backdrop {
    display: block;
    position: fixed;
    inset: 0;
    z-index: 55;
    background: var(--sheet-veil);
    overscroll-behavior: none;
    touch-action: none;
    transition: opacity 210ms cubic-bezier(0.4, 0, 1, 1);
  }
  .js .sheet-backdrop {
    opacity: 0;
    pointer-events: none;
  }
  .js .sheet-backdrop.is-open {
    opacity: 1;
    pointer-events: auto;
    transition: opacity 280ms cubic-bezier(0.22, 1, 0.36, 1);
  }
  .sheet-bar {
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 8px;
    position: static;
    flex: 0 0 auto;
    width: 100%;
    padding: 10px 16px;
    background: var(--color-paper-2);
    border-bottom: 1px solid var(--color-rule);
    touch-action: none;
  }
  .sheet-handle {
    width: 36px;
    height: 4px;
    border-radius: var(--radius-pill);
    background: var(--glass-border-strong);
  }
  .sheet-bar-row {
    width: 100%;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
  }
  .sheet-bar-title {
    font-size: 0.88rem;
    font-weight: 700;
    color: var(--color-ink);
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .sheet-close {
    min-height: 30px;
    padding: 4px 12px;
    border-radius: var(--radius-pill);
    border: 1px solid var(--glass-border-strong);
    background: var(--glass-surface-strong);
    color: var(--color-ink);
    font-size: 0.76rem;
    font-weight: 600;
    white-space: nowrap;
    transition: border-color var(--dur-fast) ease, color var(--dur-fast) ease, transform 90ms ease;
  }
  .sheet-close:hover {
    border-color: var(--color-accent-bd);
    color: var(--color-accent-text);
  }
  .folio-rail {
    position: fixed;
    left: 0;
    right: 0;
    bottom: 0;
    top: auto;
    z-index: 60;
    max-height: 84vh;
    max-height: 84svh;
    overflow: hidden;
    padding: 0;
    gap: 0;
    background: var(--color-paper-2);
    border-top: 1px solid var(--glass-border-strong);
    border-radius: var(--radius-lg) var(--radius-lg) 0 0;
    box-shadow: var(--shadow-glass);
  }
  .js .folio-rail {
    transform: translateY(105%);
    pointer-events: none;
    transition: transform 210ms cubic-bezier(0.4, 0, 1, 1);
  }
  .js .folio-rail.is-sheet-open {
    transform: translateY(0);
    pointer-events: auto;
    transition: transform 280ms cubic-bezier(0.22, 1, 0.36, 1);
  }
  .sheet-body {
    display: flex;
    flex-direction: column;
    flex: 1 1 auto;
    min-height: 0;
    gap: 12px;
    padding: 12px 12px calc(24px + env(safe-area-inset-bottom, 0px));
    overflow-y: auto;
    -webkit-overflow-scrolling: touch;
    overscroll-behavior: contain;
    touch-action: pan-y;
    scrollbar-width: thin;
    scrollbar-color: var(--scrollbar-thumb) transparent;
  }
  .folio-preview,
  .folio-returns {
    flex: 0 0 auto;
    margin-inline: 0;
    background: var(--color-card);
    box-shadow: none;
  }
  .folio-returns,
  .folio-returns:has(.ret-list) {
    min-height: 0;
    overflow: visible;
  }
  .ret-list {
    overflow-y: visible;
    padding-right: 0;
  }
  .folio-photo-wrap { height: 128px; }
}
@media (max-width: 760px) {
  .gallery-head {
    flex-direction: column;
    align-items: stretch;
    gap: 8px;
  }
  .geo-bar {
    width: 100%;
    min-width: 0;
    flex-direction: column;
    flex-wrap: nowrap;
    align-items: stretch;
    gap: 8px;
  }
  #origin-sep,
  #city-band-note {
    display: none !important;
  }
  .origin-seg {
    width: 100%;
    flex-wrap: nowrap;
    border-radius: var(--radius-pill);
  }
  .view-primary-row {
    width: 100%;
    min-width: 0;
    display: flex;
    align-items: stretch;
    gap: 8px;
  }
  #view-seg {
    flex: 1 1 auto;
    min-width: 0;
    flex-wrap: nowrap;
    overflow-x: auto;
    overflow-y: hidden;
    -webkit-overflow-scrolling: touch;
    touch-action: pan-x pan-y;
    overscroll-behavior-x: contain;
    scrollbar-width: none;
    border-radius: var(--radius-pill);
  }
  #view-seg::-webkit-scrollbar {
    display: none;
  }
  .view-primary-row #btn-starred-only {
    flex: 0 0 auto;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    min-height: 44px;
    padding: 4px 11px;
    font-size: 0.76rem;
    white-space: nowrap;
  }
  .origin-seg .seg-btn,
  #view-seg .seg-btn {
    flex: 1 1 auto;
    min-height: 36px;
    padding: 4px 8px;
    text-align: center;
    font-size: 0.76rem;
    white-space: nowrap;
  }
  .origin-seg .seg-btn {
    flex: 1 1 0;
  }
  .country-strip,
  .quick-chips,
  #month-chips {
    width: 100%;
    max-width: 100%;
    min-width: 0;
    flex-wrap: nowrap;
    overflow-x: auto;
    overflow-y: hidden;
    -webkit-overflow-scrolling: touch;
    touch-action: pan-x pan-y;
    overscroll-behavior-x: contain;
    scrollbar-width: none;
    padding-right: 12px;
  }
  .country-strip::-webkit-scrollbar,
  .quick-chips::-webkit-scrollbar,
  #month-chips::-webkit-scrollbar {
    display: none;
  }
  .country-tab,
  .quick-chips .e-chip,
  #month-chips .e-chip {
    flex: 0 0 auto;
    min-height: 36px;
    white-space: nowrap;
  }
  .toolbar-row {
    flex-direction: column;
    flex-wrap: nowrap;
    align-items: stretch;
    min-width: 0;
    gap: 8px;
  }
  .quick-chips {
    flex: 0 0 auto;
  }
  .toolbar-actions {
    margin-left: 0;
    justify-content: flex-end;
  }
  .date-row {
    display: block;
    margin-top: 8px;
    padding-top: 8px;
  }
  .mobile-date-slot {
    grid-column: 1 / -1;
  }
  .mobile-date-slot .date-range-group {
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto minmax(0, 1fr);
    align-items: center;
    gap: 8px;
  }
  .mobile-date-slot .date-range-group label {
    display: none;
  }
  .mobile-date-slot .date-input {
    width: 100%;
    min-width: 0;
  }
  .acc-panel,
  .acc-panel.is-open {
    flex: 0 0 220px;
    height: 156px;
  }
  .acc-body { padding: 12px; }
  .acc-city-name { font-size: 1.38rem; }
  .acc-city-price { font-size: 1.12rem; }
  .index-row {
    grid-template-columns: 30px minmax(0, 1fr) auto;
    gap: 8px 10px;
    align-items: start;
    contain-intrinsic-size: auto 140px;
  }
  .row-star {
    grid-column: 1;
    grid-row: 1;
    padding-top: 2px;
  }
  .row-route {
    grid-column: 2;
    grid-row: 1;
    min-width: 0;
  }
  .row-price {
    grid-column: 3;
    grid-row: 1;
    text-align: right;
  }
  .row-date {
    grid-column: 2 / -1;
    grid-row: 2;
    padding-top: 8px;
    border-top: 1px dashed var(--color-rule);
  }
  .group-children-tray {
    margin: 4px 0 12px 12px;
  }
}
@media (max-width: 600px) {
  :root { --gutter: 14px; }
  .index-panel { padding: 14px 12px; }
  .filter-toolbar { padding: 12px; }
  .more-grid { grid-template-columns: minmax(0, 1fr); }
}
@media (max-width: 420px) {
  .mobile-date-slot .date-range-group {
    grid-template-columns: minmax(0, 1fr);
    gap: 6px;
  }
  .mobile-date-slot .date-range-group > span {
    display: none;
  }
  .view-primary-row {
    gap: 6px;
  }
  #view-seg {
    padding: 3px;
  }
  #view-seg .seg-btn {
    padding: 4px 7px;
    font-size: 0.74rem;
  }
  .view-primary-row #btn-starred-only {
    padding: 4px 10px;
    font-size: 0.74rem;
  }
}
@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after {
    animation-duration: 0.01ms !important;
    animation-delay: 0ms !important;
    animation-iteration-count: 1 !important;
    transition-duration: 0.01ms !important;
    transition-delay: 0ms !important;
    scroll-behavior: auto !important;
  }
  .acc-img,
  .folio-photo,
  button:active,
  a:active {
    transform: none !important;
  }
}
  </style>
</head>
<body>
  <a class="skip-link" href="#flight-explorer">跳至航班篩選與清單</a>
  <div class="ambient-backdrop" aria-hidden="true">
    <div class="ambient-layer" id="ambient-bg"></div>
    <div class="ambient-veil"></div>
  </div>

  <header class="masthead">
    <div class="wrap masthead-divider">
      <div class="masthead-row">
        <div class="masthead-title-wrap">
          <div class="masthead-top-line">
            <h1 class="hero-title">台北／台中飛日韓泰越特價機票</h1>
          </div>
          <div class="masthead-meta-wrap">
            <p class="masthead-meta">
              <span>更新時間 {{ generated_at }} ｜ 直飛來回含稅 TWD<span id="hero-meta-redeye">{% if exclude_redeye %} ｜ 已排除紅眼班機{% else %} ｜ 含紅眼班機{% endif %}</span> ｜ 請假 ≤ {{ max_pto_days }} 天{% if history_days > 0 %} ｜ 私人歷史庫已累積 {{ history_days }} 天 ({{ "{:,}".format(total_snapshots) }} 筆){% endif %}</span>
            </p>
            <span id="stale-badge" class="stale-badge hidden" role="status"></span>
          </div>
        </div>
        <div class="masthead-actions">
          <button id="btn-baggage" class="paper-toggle" type="button" aria-pressed="true">含 20kg 行李實付 (+${{ "{:,}".format(lcc_baggage_estimate_twd) }})</button>
          <button id="btn-redeye" class="paper-toggle" type="button" aria-pressed="{{ 'true' if exclude_redeye else 'false' }}">{{ '已排除紅眼航班' if exclude_redeye else '含紅眼航班' }}</button>
          <button id="btn-theme" class="paper-toggle theme-toggle" type="button" aria-pressed="true">深色模式</button>
        </div>
      </div>
      <details class="help-details">
        <summary>計價、行李估計與折數怎麼算？</summary>
        <div class="help-body">
          <ul>
            <li><strong>含行李實付價</strong>：純廉航預設加計來回 20kg 托運行李估計費 +${{ "{:,}".format(lcc_baggage_estimate_twd) }}（真航空、Air Premia 已含免加計；傳航／廉航混搭折半），讓傳航與廉航公平比價。</li>
            <li><strong>折數與省幅基準</strong>：與同城市、同航空類型（傳航／廉航分池）、同假別的本季行情中位數比較算出。</li>
            <li><strong>Google 行情備註</strong>：Google Flights 提供的偏低／平常／高檔區間均以<strong>不含行李價</strong>計算。</li>
          </ul>
        </div>
      </details>
    </div>
  </header>

  <section class="gallery-hero" id="cities-section" aria-label="目的地城市最低價攝影廊">
    <div class="wrap gallery-divider">
      <div class="gallery-head">
        <div class="geo-bar">
          <div class="seg-group origin-seg" id="origin-strip" role="group" aria-label="依出發機場篩選">
            <button class="seg-btn" type="button" data-origin="" aria-pressed="true">全部出發</button>
            <button class="seg-btn" type="button" data-origin="TPE" aria-pressed="false">台北 TPE</button>
            <button class="seg-btn" type="button" data-origin="RMQ" aria-pressed="false">台中 RMQ</button>
          </div>
          <span class="geo-sep" id="origin-sep" aria-hidden="true">→</span>
          <div class="country-strip" id="country-strip" role="group" aria-label="依目的地國家篩選"></div>
        </div>
        <span class="gallery-note" id="city-band-note">一眼對比各城最低價，點擊城市鎖定篩選</span>
      </div>
      <div class="accordion-rail" id="accordion-rail"></div>
    </div>
  </section>

  <main class="wrap almanac-main">
    <section class="filter-toolbar" aria-label="航班條件篩選器">
      <div class="toolbar-row">
        <div class="view-primary-row" id="view-primary-row">
          <div class="seg-group" id="view-seg" role="group" aria-label="檢視範圍">
            <button id="view-deals" class="seg-btn" type="button" aria-pressed="true">特價精選</button>
            <button id="view-inv" class="seg-btn" type="button" aria-pressed="false">傳航比廉航便宜 (<span id="inv-count">0</span>)</button>
            <button id="view-all" class="seg-btn" type="button" aria-pressed="false">全部</button>
          </div>
        </div>
        <div class="chip-group quick-chips" id="quick-chips" role="group" aria-label="快捷篩選">
          <button id="btn-more-filters" class="e-chip" type="button" aria-expanded="false" aria-controls="more-filters-drawer">更多篩選<span id="more-count-badge"></span></button>
          <button id="chip-hol" class="e-chip" type="button" aria-pressed="false"{% if long_weekends %} aria-expanded="false" aria-controls="holiday-drawer"{% endif %}>台灣連假</button>
          <button id="chip-low-pto" class="e-chip" type="button" aria-pressed="false">請假 ≤ 2 天</button>
          <button id="chip-long-trip" class="e-chip" type="button" aria-pressed="false">出遊 ≥ 5 天</button>
          <button id="btn-starred-only" class="e-chip" type="button" aria-pressed="false">收藏 (<span id="star-count">0</span>)</button>
          <button id="btn-toggle-chart" class="e-chip" type="button" aria-expanded="false" aria-controls="chart-drawer">走勢圖</button>
        </div>
        <div class="chip-group toolbar-actions" id="toolbar-actions">
          <button id="btn-share-link" class="quiet-action" type="button" aria-label="複製目前篩選條件的分享連結">分享連結</button>
          <button id="btn-reset" class="quiet-action hidden" type="button" disabled>重設</button>
        </div>
      </div>

      <div id="date-filter-bar" class="date-row" role="group" aria-label="出發月份與日期區間篩選">
        <div class="chip-group" id="month-chips" role="group" aria-label="依出發月份快篩（可複選）"></div>
        <div id="date-range-group" class="chip-group date-range-group" role="group" aria-label="自訂出發日期區間">
          <label for="f-date-from" class="gallery-note">出發日</label>
          <input id="f-date-from" class="date-input" type="date" aria-label="出發最早日期" />
          <span class="gallery-note" aria-hidden="true">至</span>
          <input id="f-date-to" class="date-input" type="date" aria-label="出發最晚日期" />
        </div>
      </div>

      {% if long_weekends %}
      <div id="holiday-drawer" class="drawer-collapse">
        <div class="drawer-inner">
          <div class="sub-panel">
            <div class="chip-group" id="holiday-chips">
              <button class="e-chip" type="button" data-lw="" aria-pressed="true">全部連假</button>
              {% for lw in long_weekends %}
              <button class="e-chip" type="button" data-lw="{{ lw.name }}" aria-pressed="false">{{ lw.name }} {{ lw.start_date.strftime('%m/%d') }} ({{ lw.length }}天)</button>
              {% endfor %}
            </div>
          </div>
        </div>
      </div>
      {% endif %}

      <div id="more-filters-drawer" class="drawer-collapse">
        <div class="drawer-inner">
          <div class="sub-panel">
            <div class="more-grid">
              <div class="field">
                <label for="f-search">關鍵字搜尋</label>
                <input id="f-search" type="search" placeholder="城市、航空、日期或連假" />
              </div>
              <div class="field">
                <label for="f-airline">航空公司</label>
                <select id="f-airline">
                  <option value="">全部航空</option>
                  {% for a in airlines %}
                  <option value="{{ a }}">{{ a }}</option>
                  {% endfor %}
                </select>
              </div>
              <div class="field">
                <label for="f-carrier">航空類型</label>
                <select id="f-carrier">
                  <option value="">傳航與廉航</option>
                  <option value="fsc">僅傳統航空</option>
                  <option value="lcc">僅廉價航空</option>
                </select>
              </div>
              <div class="field">
                <label for="f-origin">出發機場</label>
                <select id="f-origin">
                  <option value="">桃園與台中</option>
                  <option value="TPE">桃園 TPE</option>
                  <option value="RMQ">台中 RMQ</option>
                </select>
              </div>
              <div class="field">
                <label for="f-tier">神價分級</label>
                <select id="f-tier">
                  <option value="">不限分級</option>
                  <option value="S">僅必搶 (S)</option>
                  <option value="SA">必搶與超值 (S/A)</option>
                </select>
              </div>
              <div class="field mobile-date-slot" id="mobile-date-slot" hidden>
                <span class="gallery-note">自訂出發日區間</span>
              </div>
            </div>
            <div class="mobile-drawer-actions" id="mobile-drawer-actions" hidden></div>
            {% if threshold_rows %}
            <details class="help-details">
              <summary>各城市特價判定門檻（來回含稅不含行李價上限）</summary>
              <div class="mini-table-wrap">
                <table class="mini-table" id="threshold-table">
                  <thead>
                    <tr><th>城市</th><th>廉航平日</th><th>廉航週末</th><th>廉航連假</th><th>傳航平日</th><th>傳航週末</th><th>傳航連假</th></tr>
                  </thead>
                  <tbody>
                    {% for t in threshold_rows %}
                    <tr>
                      <td><strong>{{ t.name }}</strong></td>
                      <td>${{ "{:,}".format(t.lcc_weekday) }}</td>
                      <td>${{ "{:,}".format(t.lcc_weekend) }}</td>
                      <td>${{ "{:,}".format(t.lcc_holiday) }}</td>
                      <td>${{ "{:,}".format(t.fsc_weekday) }}</td>
                      <td>${{ "{:,}".format(t.fsc_weekend) }}</td>
                      <td>${{ "{:,}".format(t.fsc_holiday) }}</td>
                    </tr>
                    {% endfor %}
                  </tbody>
                </table>
              </div>
            </details>
            {% endif %}
          </div>
        </div>
      </div>

      <div id="chart-drawer" class="drawer-collapse">
        <div class="drawer-inner">
          <div class="sub-panel">
            <div class="toolbar-row">
              <div class="chip-group" id="chart-city-tabs" role="group" aria-label="切換走勢圖城市"></div>
              <span class="gallery-note" id="chart-summary"></span>
            </div>
            <div class="chart-stage">
              <svg id="trend-svg" class="chart-svg" viewBox="0 0 980 240" role="group" aria-label="未來六個月廉航與傳航最低票價走勢圖"></svg>
              <div id="chart-tooltip" class="chart-tooltip" role="status" aria-live="polite"></div>
            </div>
          </div>
        </div>
      </div>

      <div id="active-filters-bar" class="drawer-collapse" role="group" aria-label="目前套用條件">
        <div class="drawer-inner">
          <div class="active-bar-inner" id="active-filters-inner"></div>
        </div>
      </div>
    </section>

    <div class="folio-split">
      <section class="index-panel" id="flight-explorer" tabindex="-1" aria-label="特價機票明細索引">
        <div class="status-bar">
          <span id="result-status" role="status" aria-atomic="true"></span>
          <div class="status-controls" id="status-controls">
            <button id="btn-group-dates" class="quiet-chip" type="button" aria-pressed="true">折疊同航線</button>
            <label for="sort-select">排序
              <select id="sort-select" class="sort-select">
                <option value="price:asc">實付價 低→高</option>
                <option value="price:desc">實付價 高→低</option>
                <option value="depart_date:asc">出發日期 近→遠</option>
                <option value="depart_date:desc">出發日期 遠→近</option>
                <option value="pto_days:asc">請假天數 少→多</option>
              </select>
            </label>
          </div>
        </div>
        <div id="index-list"></div>
        <div id="empty-state" class="empty-box hidden" role="status" aria-live="polite"></div>
        <div class="pager" id="pager">
          <span id="pager-info"></span>
          <div class="pager-btns">
            <button id="prev-page" class="e-chip" type="button">上一頁</button>
            <button id="next-page" class="e-chip" type="button">下一頁</button>
          </div>
        </div>
      </section>

      <aside class="folio-rail" id="folio-rail" aria-label="航班細節與同日選擇">
        <div class="sheet-bar">
          <span class="sheet-handle" aria-hidden="true"></span>
          <div class="sheet-bar-row">
            <span class="sheet-bar-title" id="sheet-bar-title">航班明細與同日選項</span>
            <button class="sheet-close" id="sheet-close" type="button" aria-label="關閉航班明細">關閉 ✕</button>
          </div>
        </div>
        <div class="sheet-body" id="sheet-body">
          <section class="folio-preview" id="folio-preview" aria-label="航班細節活頁預覽"></section>
          <section class="folio-returns" id="folio-returns" aria-label="回程與同日期班次參考"></section>
        </div>
      </aside>
    </div>

    <footer class="credits">
      城市代表攝影圖源：日本國家旅遊局 JNTO（大阪）、釜山觀光公社 Visit Busan（釜山）、
      <a href="https://commons.wikimedia.org/wiki/File:Sunset_at_Wat_Arun,_Bangkok_(2026)_-_IMG_01.jpg" target="_blank" rel="noopener noreferrer">Wikimedia Commons（曼谷）</a>、
      <a href="https://commons.wikimedia.org/wiki/File:Ho_Chi_Minh_City_panorama_2019.jpg" target="_blank" rel="noopener noreferrer">Wikimedia Commons（胡志明市）</a>、
      <a href="https://commons.wikimedia.org/wiki/File:Evening_at_the_lake_(4855499739).jpg" target="_blank" rel="noopener noreferrer">Wikimedia Commons（河內）</a>
      及各地公開旅遊指南素材（CC BY-SA／公開觀光圖庫）。
    </footer>
  </main>

  <div class="sheet-backdrop" id="sheet-backdrop" aria-hidden="true"></div>
  <div id="toast" class="toast" role="status" aria-live="polite"></div>
  <button id="back-top" class="back-top" type="button" aria-label="回到頁面頂部">回到頂部</button>

  <script id="flight-data" type="application/json">{{ payload_json | safe }}</script>
  <script>
  (function () {
    "use strict";
    const PAYLOAD = JSON.parse((document.getElementById("flight-data") || {}).textContent || "{}");
    const CITY_PHOTOS = PAYLOAD.city_photos || {};
    const HERO_FALLBACK_PHOTO = PAYLOAD.hero_photo_url || "";
    const BAGGAGE_FEE = Number(PAYLOAD.baggage_fee ?? {{ lcc_baggage_estimate_twd }});
    const DEFAULT_EXCLUDE_REDEYE = PAYLOAD.exclude_redeye !== undefined ? Boolean(PAYLOAD.exclude_redeye) : true;
    const PAGE_SIZE = 40;
    const GROUP_INITIAL_CHUNK = 24;
    const GROUP_APPEND_CHUNK = 32;
    const WEEKDAYS = ["日", "一", "二", "三", "四", "五", "六"];
    const STAR_STORAGE_KEY = "tw_flight_starred_v1";
    const THEME_STORAGE_KEY = "tw_flight_theme_v2";
    const COUNTRY_LABELS = { JP: "日本", KR: "韓國", TH: "泰國", VN: "越南" };
    const COUNTRY_ORDER = ["JP", "KR", "TH", "VN"];
    const CARRIER_ENUM = ["fsc", "lcc", "unknown"];
    const TIER_ENUM = ["none", "B", "A", "S"];

    const el = (id) => document.getElementById(id);
    const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (m) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;"
    }[m]));
    const _numFmt = new Intl.NumberFormat("zh-TW");
    const fmtDollar = (n) => n != null ? "$" + _numFmt.format(Number(n)) : "";
    const cmpIso = (a, b) => (a < b ? -1 : (a > b ? 1 : 0));
    const setText = (node, txt) => { if (node && node.textContent !== txt) node.textContent = txt; };
    const setAttr = (node, name, val) => { if (node && node.getAttribute(name) !== val) node.setAttribute(name, val); };
    const fmtDuration = (m) => m > 0 ? `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, "0")}m` : "";
    const safeUrl = (u) => {
      const s = String(u || "").trim();
      return /^https?:\/\//i.test(s) && !/[\r\n\x00\\]/.test(s) ? s : "#";
    };
    const starIcon = () => '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/></svg>';
    const chevronIcon = () => '<svg class="expand-chevron" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="6 9 12 15 18 9"/></svg>';
    const safeCssUrl = (u) => String(u || "").replace(/[\r\n\0]/g, "").replace(/["\\]/g, "\\$&");
    const prefersReducedMotion = () => Boolean(reducedMotionMq && reducedMotionMq.matches);
    const themeIcon = (isDark) => isDark
      ? '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>'
      : '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/></svg>';

    function buildGoogleUrl(token) {
      const s = String(token || "");
      if (s.startsWith("tfs:")) {
        return `https://www.google.com/travel/flights/search?tfs=${encodeURIComponent(s.slice(4))}&curr=TWD&hl=zh-TW`;
      }
      return safeUrl(s);
    }
    function buildSkyscannerUrl(origin, dest, depIso, retIso, directOnly) {
      const depCode = depIso.replace(/-/g, "").slice(2);
      const retCode = retIso.replace(/-/g, "").slice(2);
      return `https://www.skyscanner.com.tw/transport/flights/${origin.toLowerCase()}/${dest.toLowerCase()}/${depCode}/${retCode}/?adults=1&adultsv2=1&cabinclass=economy&preferdirects=${directOnly ? "true" : "false"}&rtn=1`;
    }
    function buildTripcomUrl(origin, dest, depIso, retIso, directOnly) {
      return `https://tw.trip.com/flights/showfarefirst?dcity=${origin.toLowerCase()}&acity=${dest.toLowerCase()}&ddate=${depIso}&rdate=${retIso}&triptype=rt&class=y&quantity=1&nonstoponly=${directOnly ? "on" : "off"}&curr=TWD`;
    }
    function getOfferLinks(o) {
      return {
        booking_url: buildGoogleUrl(o.google_token),
        skyscanner_url: buildSkyscannerUrl(o.origin, o.dest, o.depart_date, o.return_date, o.direct_only),
        tripcom_url: buildTripcomUrl(o.origin, o.dest, o.depart_date, o.return_date, o.direct_only)
      };
    }
    function getSearchHay(o) {
      if (o._hay !== undefined) return o._hay;
      const tm = o._tm;
      o._hay = `${tm.hayBase} ${o.airline_name.toLowerCase()}`;
      return o._hay;
    }

    const _TRIPS = PAYLOAD.trips || [];
    const _AIRLINES = PAYLOAD.airlines || [];
    const _GNOTES = PAYLOAD.gnotes || [];
    const ISO_DATE_RE = /^(\d{4})-(\d{2})-(\d{2})$/;
    function isValidIsoDate(s) {
      const m = ISO_DATE_RE.exec(String(s || "").trim());
      if (!m) return false;
      const y = Number(m[1]), mo = Number(m[2]), d = Number(m[3]);
      const dt = new Date(Date.UTC(y, mo - 1, d));
      return dt.getUTCFullYear() === y && dt.getUTCMonth() === mo - 1 && dt.getUTCDate() === d;
    }

    const _TRIPS_META = _TRIPS.map((t) => {
      const origin = t[0] || "";
      const dest = t[1] || "";
      const destCity = t[2] || "";
      const dep = t[3] || "";
      const ret = t[4] || "";
      const holidayLabel = t[7] || "";
      const destHolidays = t[9] || [];
      const destCountry = String(t[11] || "").toUpperCase();
      const countryZh = COUNTRY_LABELS[destCountry] || destCountry;
      return {
        origin,
        dest,
        destCity,
        destCountry,
        dep,
        depMonth: dep.slice(0, 7),
        ret,
        totalDays: t[5] || 0,
        tripCategory: t[6] || "weekday",
        holidayLabel,
        holShort: holidayLabel.replace(/（\d+天）/, ""),
        ptoDays: t[8] || 0,
        destHolidays,
        googleToken: t[10] || "",
        sdKey: `${origin}|${dest}|${dep}|${ret}`,
        hayBase: `${destCity} ${countryZh} ${destCountry} ${origin} ${dest} ${dep} ${ret} ${holidayLabel} ${destHolidays.join(" ")}`.toLowerCase()
      };
    });
    const _EMPTY_TM = {
      origin: "", dest: "", destCity: "", destCountry: "", dep: "", depMonth: "", ret: "",
      totalDays: 0, tripCategory: "weekday", holidayLabel: "", holShort: "", ptoDays: 0,
      destHolidays: [], googleToken: "", sdKey: "|||", hayBase: ""
    };

    const VALID_DEAL_KEYS = new Set();
    const OFFERS = (PAYLOAD.offers || []).map((r, offerIdx) => {
      const tm = _TRIPS_META[r[0]] || _EMPTY_TM;
      const airlineName = _AIRLINES[r[1]] || "";
      const flags = r[16] || 0;
      const carrierRaw = r[2];
      const carrierType = typeof carrierRaw === "number" ? (CARRIER_ENUM[carrierRaw] || "fsc") : (carrierRaw || "fsc");
      const tierBagRaw = r[13];
      const tierBareRaw = r[14];
      const tierBag = typeof tierBagRaw === "number" ? (TIER_ENUM[tierBagRaw] || "none") : (tierBagRaw || "none");
      const tierBare = typeof tierBareRaw === "number" ? (TIER_ENUM[tierBareRaw] || "none") : (tierBareRaw || "none");
      const gNoteRaw = r[17];
      const googleNote = typeof gNoteRaw === "number" ? (gNoteRaw >= 0 ? (_GNOTES[gNoteRaw] || "") : "") : (gNoteRaw || "");
      const returnOptions = Array.isArray(r[18]) ? r[18] : null;
      const dealKey = `${tm.sdKey}|${airlineName}`;
      VALID_DEAL_KEYS.add(dealKey);
      return {
        _tm: tm,
        deal_key: dealKey,
        row_key: `${dealKey}|${r[3] || ""}|${offerIdx}`,
        origin: tm.origin,
        dest: tm.dest,
        dest_city_name: tm.destCity,
        dest_country: tm.destCountry,
        depart_date: tm.dep,
        depart_month: tm.depMonth,
        return_date: tm.ret,
        total_days: tm.totalDays,
        trip_category: tm.tripCategory,
        holiday_label: tm.holidayLabel,
        hol_short: tm.holShort,
        pto_days: tm.ptoDays,
        dest_holidays: tm.destHolidays,
        google_token: tm.googleToken,
        direct_only: Boolean(flags & 64),
        airline_name: airlineName,
        carrier_type: carrierType,
        depart_time: r[3] || "--:--",
        arrival_time: r[4] || "--:--",
        duration_minutes: r[5] || 0,
        price: r[6] || 0,
        bag_fee_added: r[7] || 0,
        ref_bare: r[8] || 0,
        ref_bag: r[9] || 0,
        inv_bare: r[10] || 0,
        inv_bag: r[11] || 0,
        tier_bag: tierBag,
        tier_bare: tierBare,
        single_day_drop_twd: r[15] || 0,
        is_deal: Boolean(flags & 1),
        is_below_threshold: Boolean(flags & 2),
        is_red_eye: Boolean(flags & 4),
        is_historical_low_90d: Boolean(flags & 8),
        google_note: googleNote,
        return_options: returnOptions,
        has_return_options: Boolean(returnOptions && returnOptions.length)
      };
    });

    const VALID_AIRLINES = new Set(_AIRLINES);
    const VALID_COUNTRIES = new Set();
    const VALID_CITIES = new Set();
    const _depDateSet = new Set();
    for (let i = 0; i < _TRIPS_META.length; i++) {
      const tm = _TRIPS_META[i];
      if (tm.destCountry) VALID_COUNTRIES.add(tm.destCountry);
      if (tm.destCity) VALID_CITIES.add(tm.destCity);
      if (isValidIsoDate(tm.dep)) _depDateSet.add(tm.dep);
    }
    const VALID_HOLIDAYS = new Set(
      Array.from(document.querySelectorAll("#holiday-chips [data-lw]"))
        .map((b) => b.dataset.lw)
        .filter(Boolean)
    );
    const _ALL_DEP_DATES = Array.from(_depDateSet).sort();
    const DATA_MIN_DATE = _ALL_DEP_DATES.length ? _ALL_DEP_DATES[0] : "";
    const DATA_MAX_DATE = _ALL_DEP_DATES.length ? _ALL_DEP_DATES[_ALL_DEP_DATES.length - 1] : "";
    const ALL_MONTHS = Array.from(new Set(_ALL_DEP_DATES.map((d) => d.slice(0, 7)))).sort();
    const VALID_MONTHS = new Set(ALL_MONTHS);

    let starredSet = new Set();
    try {
      const rawStars = JSON.parse(localStorage.getItem(STAR_STORAGE_KEY) || "[]");
      if (Array.isArray(rawStars)) starredSet = new Set(rawStars);
    } catch (_) {}

    const expandedGroups = new Set();
    const selectedReturnByDeal = new Map();
    const reducedMotionMq = window.matchMedia ? window.matchMedia("(prefers-reduced-motion: reduce)") : null;
    const mobileMq = window.matchMedia ? window.matchMedia("(max-width: 1024px)") : { matches: false };
    const mobileToolbarMq = window.matchMedia ? window.matchMedia("(max-width: 760px)") : { matches: false };

    const state = {
      includeBaggage: true,
      excludeRedEye: DEFAULT_EXCLUDE_REDEYE,
      viewMode: "deals",
      holidayOpen: false,
      holidayKeyword: "",
      lowPtoOnly: false,
      longTripOnly: false,
      starredOnly: false,
      groupDates: true,
      months: [],
      dateFrom: "",
      dateTo: "",
      country: "",
      city: "",
      search: "",
      airline: "",
      carrier: "",
      origin: "",
      tierFilter: "",
      sortKey: "price",
      sortDir: "asc",
      page: 1,
      chartCity: OFFERS.length ? OFFERS[0].dest_city_name : ""
    };

    let chartOpen = false;
    let moreOpen = false;
    let activeAccordionCity = state.chartCity || "大阪";
    let focusedDealKey = "";
    let activeOfferEv = null;
    let mobileSheetOpen = false;
    let lastSheetTrigger = null;
    let _isBooted = false;
    let _suppressHashWrite = false;
    let _lastTotalPages = 1;
    let _toastTimer = null;
    let _searchTimer = null;
    let _hashSyncTimer = null;
    let _monthClickSeq = 0;
    let _isComposing = false;
    let _accordionHoverTimer = 0;
    let _accordionOrderedPoolKey = "";

    const _countryBtnMap = new Map();
    const _monthBtnMap = new Map();
    let _monthSet = new Set();
    const _accPanelMap = new Map();

    function setSelectedMonths(list) {
      const next = Array.from(new Set((list || []).filter((ym) => VALID_MONTHS.has(ym)))).sort();
      state.months = next;
      _monthSet = new Set(next);
    }
    let _accEmptyEl = null;
    let _openAccordionEl = null;
    let _lastAccRenderKey = "";
    let _lastChartRenderKey = "";
    let _ambientLoaded = false;
    let _shimmerColor = "rgba(218, 178, 108, 0.22)";
    let _starVersion = 0;
    let _folioUi = null;
    let _folioPhotoSlot = 0;
    let _folioPhotoUrl = "";
    let _folioPhotoSeq = 0;
    let _lastReturnsKey = "";
    let _lastSameDateAlts = [];
    let _chartLccPts = [];
    let _chartFscPts = [];
    let _activeChartMarker = null;
    let _cachedFilterGroupKey = "";
    let _cachedSortSig = "";
    let _cachedUnits = [];
    let _cachedFilteredCount = 0;
    let _cachedSCnt = 0;
    let _cachedInvCount = 0;
    let _cachedContextCount = 0;
    let _displayedByKey = new Map();
    let _groupItemByKey = new Map();
    const _groupHydrateSeq = new Map();
    let _hydrateTokenSeq = 0;
    let _lastRenderPool = [];
    let _activeSetGroupExpanded = null;

    function shimmerOnce(node) {
      if (!node || prefersReducedMotion() || typeof node.animate !== "function") return;
      try {
        node.getAnimations().forEach((a) => a.cancel());
        node.animate(
          [{ backgroundColor: _shimmerColor }, { backgroundColor: "transparent" }],
          { duration: 380, easing: "cubic-bezier(0.22, 1, 0.36, 1)" }
        );
      } catch (_) {}
    }

    function runViewSwap(fn, allowTransition) {
      if (allowTransition && typeof document.startViewTransition === "function" && !prefersReducedMotion()) {
        try {
          document.startViewTransition(fn);
          return;
        } catch (_) {}
      }
      fn();
    }

    function notifyToast(msg) {
      const box = el("toast");
      if (!box) return;
      box.textContent = msg;
      box.classList.add("is-visible");
      clearTimeout(_toastTimer);
      _toastTimer = setTimeout(() => box.classList.remove("is-visible"), 2200);
    }

    const _shortDateCache = new Map();
    function shortDate(iso) {
      let cached = _shortDateCache.get(iso);
      if (cached !== undefined) return cached;
      const parts = String(iso || "").split("-").map(Number);
      if (parts.length !== 3) return iso || "";
      const dt = new Date(Date.UTC(parts[0], parts[1] - 1, parts[2]));
      cached = `${String(parts[1]).padStart(2, "0")}/${String(parts[2]).padStart(2, "0")}(${WEEKDAYS[dt.getUTCDay()]})`;
      _shortDateCache.set(iso, cached);
      return cached;
    }
    function formatMonthPillLabel(ym, prevYm) {
      const y = ym.slice(0, 4);
      const m = Number(ym.slice(5, 7));
      return prevYm && prevYm.slice(0, 4) !== y ? `${y}/${m}月` : `${m}月`;
    }
    function formatDateScopeLabel() {
      if (state.months.length) {
        return state.months.map((ym, idx) => {
          const prevYear = idx > 0 ? state.months[idx - 1].slice(0, 4) : "";
          const m = Number(ym.slice(5, 7));
          return ym.slice(0, 4) === prevYear ? `${m}月` : `${ym.slice(0, 4)}/${m}月`;
        }).join("・");
      }
      const fmtMd = (iso) => `${iso.slice(5, 7)}/${iso.slice(8, 10)}`;
      if (state.dateFrom && state.dateTo) {
        return state.dateFrom === state.dateTo ? fmtMd(state.dateFrom) : `${fmtMd(state.dateFrom)}～${fmtMd(state.dateTo)}`;
      }
      if (state.dateFrom) return `${fmtMd(state.dateFrom)} 起`;
      if (state.dateTo) return `${fmtMd(state.dateTo)} 止`;
      return "";
    }

    function classifyDepSlot(hhmm) {
      const m = /^(\d{1,2}):(\d{2})$/.exec(String(hhmm || "").trim());
      if (!m) return { key: "unknown", label: "" };
      const h = Number(m[1]), min = Number(m[2]);
      if (h < 0 || h > 23 || min < 0 || min > 59) return { key: "unknown", label: "" };
      if (h < 6) return { key: "red_eye", label: "紅眼" };
      if (h < 12) return { key: "morning", label: "早去" };
      if (h < 18) return { key: "afternoon", label: "午去" };
      return { key: "evening", label: "晚去" };
    }
    function classifyReturnSlot(hhmm) {
      const m = /^(\d{1,2}):(\d{2})$/.exec(String(hhmm || "").trim());
      if (!m) return { key: "unknown", label: "" };
      const h = Number(m[1]), min = Number(m[2]);
      if (h < 0 || h > 23 || min < 0 || min > 59) return { key: "unknown", label: "" };
      if (h < 6 || h >= 23) return { key: "red_eye", label: "深夜紅眼" };
      if (h < 12) return { key: "morning", label: "早回" };
      if (h < 17) return { key: "afternoon", label: "午回" };
      return { key: "late", label: "晚回玩滿" };
    }
    function isEarlyLanding(o) {
      if (!o || o.is_red_eye) return false;
      const m = /^(\d{1,2}):(\d{2})$/.exec(String(o.arrival_time || "").trim());
      if (!m) return false;
      const h = Number(m[1]), min = Number(m[2]);
      return h >= 6 && h < 16 && min >= 0 && min <= 59;
    }

    function parseGoogleNote(raw) {
      const s = String(raw || "").trim();
      if (!s) return null;
      const m = /^(.+?)[（(](.+)[）)]$/.exec(s);
      const rawLabel = (m ? m[1] : s).trim();
      const refRaw = (m ? m[2] : "").trim();
      const badge = rawLabel
        .replace(/^Google\s*(?:評為|認證)偏低/, "Google 偏低")
        .replace(/^傳航打穿\s*Google\s*典型低價/, "打穿 Google 低價")
        .replace(/・/g, " · ");
      const refShort = refRaw.replace(/\s*不含行李/, "").trim();
      return { badge, refRaw, refShort, isHigh: rawLabel.includes("高檔") };
    }
    function classifyGoogleNote(note) {
      const s = String(note || "").trim();
      if (!s) return null;
      if (s.includes("打穿")) return { kind: "breakthrough", title: "傳航打穿 Google 典型低價", text: s };
      if (s.includes("高檔")) return { kind: "high", title: "Google 評為高檔區間", text: s };
      if (s.includes("最低") || s.includes("偏低")) return { kind: "low", title: "Google 歷史低價訊號", text: s };
      return { kind: "neutral", title: "Google 行情參考", text: s };
    }

    function formatPriceSub(ev) {
      if (ev.savePct > 0) {
        return ev.foldLabel ? `省 ${ev.savePct}%（${ev.foldLabel}）` : `省 ${ev.savePct}%`;
      }
      if (ev.bagAdded) return `含 ${fmtDollar(ev.o.bag_fee_added)} 托運`;
      if (ev.o.carrier_type === "fsc") return "傳統航空已含行李";
      if (ev.o.bag_fee_added === 0) return "已含托運行李";
      return "不含托運行李";
    }

    function evalRow(o, includeBaggage) {
      const incBag = includeBaggage !== undefined ? includeBaggage : state.includeBaggage;
      const bagAdded = incBag && o.bag_fee_added > 0;
      const price = o.price + (bagAdded ? o.bag_fee_added : 0);
      const refPrice = incBag ? o.ref_bag : o.ref_bare;
      const savePct = refPrice > 0 ? Math.round(((refPrice - price) / refPrice) * 100) : 0;
      const foldNum = refPrice > 0 ? Math.round((price / refPrice) * 100) : 100;
      const foldLabel = foldNum < 95 ? (foldNum % 10 === 0 ? `${foldNum / 10}折` : `${foldNum}折`) : "";
      const isInv = o.carrier_type === "fsc" && o.is_below_threshold && (
        incBag ? (o.inv_bare > 0 || o.inv_bag >= 1000) : (o.inv_bare > 0)
      );
      const tier = incBag ? o.tier_bag : o.tier_bare;
      return {
        o, price, bagAdded, savePct, foldLabel,
        isInv, tier, isValueDeal: o.is_deal && tier !== "none"
      };
    }

    const _evalByBag = [null, null];
    function getEvaluatedOffers(includeBaggage) {
      const idx = includeBaggage ? 1 : 0;
      let arr = _evalByBag[idx];
      if (!arr) {
        arr = OFFERS.map((o) => evalRow(o, includeBaggage));
        _evalByBag[idx] = arr;
      }
      return arr;
    }

    let _cachedBasePool = null;
    let _cachedPoolMeta = null;
    let _cachedPoolKey = "";
    let _cachedOriginsKey = "";
    let _cachedAvailOrigins = null;
    function getAvailableOrigins() {
      const key = state.excludeRedEye ? "1" : "0";
      if (_cachedAvailOrigins !== null && _cachedOriginsKey === key) return _cachedAvailOrigins;
      _cachedOriginsKey = key;
      const set = new Set();
      for (let i = 0; i < OFFERS.length; i++) {
        const o = OFFERS[i];
        if ((!state.excludeRedEye || !o.is_red_eye) && o.origin) set.add(o.origin);
      }
      _cachedAvailOrigins = set;
      return _cachedAvailOrigins;
    }
    function getBasePool() {
      const key = `${state.includeBaggage ? 1 : 0}|${state.excludeRedEye ? 1 : 0}|${state.origin || ""}`;
      if (_cachedBasePool !== null && _cachedPoolKey === key) return _cachedBasePool;
      _cachedPoolKey = key;
      const allEval = getEvaluatedOffers(state.includeBaggage);
      const pool = [];
      const validMonths = new Set();
      const validCountries = new Set();
      const citySet = new Set();
      const citiesByCountry = new Map();
      const cityMinPrice = new Map();
      const sameDateMap = new Map();
      const exRed = state.excludeRedEye;
      const org = state.origin;
      for (let i = 0; i < allEval.length; i++) {
        const ev = allEval[i];
        const o = ev.o;
        if ((exRed && o.is_red_eye) || (org && o.origin !== org)) continue;
        pool.push(ev);
        if (VALID_MONTHS.has(o.depart_month)) validMonths.add(o.depart_month);
        if (o.dest_country) validCountries.add(o.dest_country);
        if (o.dest_city_name) {
          citySet.add(o.dest_city_name);
          const prevMin = cityMinPrice.get(o.dest_city_name);
          if (prevMin === undefined || ev.price < prevMin) cityMinPrice.set(o.dest_city_name, ev.price);
          if (o.dest_country) {
            let cs = citiesByCountry.get(o.dest_country);
            if (!cs) { cs = new Set(); citiesByCountry.set(o.dest_country, cs); }
            cs.add(o.dest_city_name);
          }
        }
        const sdKey = o._tm.sdKey;
        let sdArr = sameDateMap.get(sdKey);
        if (!sdArr) { sdArr = []; sameDateMap.set(sdKey, sdArr); }
        sdArr.push(ev);
      }
      _cachedBasePool = pool;
      const countryOrdered = COUNTRY_ORDER.filter((c) => validCountries.has(c)).concat(
        Array.from(validCountries).filter((c) => !COUNTRY_ORDER.includes(c)).sort()
      );
      const cityOrder = Array.from(cityMinPrice.entries())
        .sort((a, b) => a[1] - b[1])
        .map((x) => x[0]);
      _cachedPoolMeta = {
        poolKey: key,
        validMonths,
        monthsSorted: Array.from(validMonths).sort(),
        validCountries,
        countryOrdered,
        cityTotal: citySet.size,
        citySet,
        citiesByCountry,
        cityOrder,
        sameDateMap
      };
      return _cachedBasePool;
    }

    function matchesDateFilter(o) {
      if (_monthSet.size && !_monthSet.has(o.depart_month)) return false;
      if (state.dateFrom && o.depart_date < state.dateFrom) return false;
      if (state.dateTo && o.depart_date > state.dateTo) return false;
      return true;
    }
    function getDatePool(pool) {
      if (!_monthSet.size && !state.dateFrom && !state.dateTo) return pool;
      return pool.filter((ev) => matchesDateFilter(ev.o));
    }
    function isMonthChipPressed(ym) {
      return ym ? _monthSet.has(ym) : (!_monthSet.size && !state.dateFrom && !state.dateTo);
    }

    function matchesContextFilters(ev, kw) {
      const o = ev.o;
      if (!matchesDateFilter(o)) return false;
      if (state.country && o.dest_country !== state.country) return false;
      if (state.city && o.dest_city_name !== state.city) return false;
      if (state.holidayOpen && o.trip_category !== "holiday") return false;
      if (state.holidayKeyword && !o.holiday_label.includes(state.holidayKeyword)) return false;
      if (state.lowPtoOnly && o.pto_days > 2) return false;
      if (state.longTripOnly && o.total_days < 5) return false;
      if (state.starredOnly && !starredSet.has(o.deal_key)) return false;
      if (state.airline && o.airline_name !== state.airline) return false;
      if (state.carrier && o.carrier_type !== state.carrier) return false;
      if (state.origin && o.origin !== state.origin) return false;
      if (state.tierFilter === "S" && ev.tier !== "S") return false;
      if (state.tierFilter === "SA" && ev.tier !== "S" && ev.tier !== "A") return false;
      if (kw && !getSearchHay(o).includes(kw)) return false;
      return true;
    }

    function applyTheme(theme, persist) {
      const next = theme === "light" ? "light" : "dark";
      runViewSwap(() => {
        document.documentElement.dataset.theme = next;
        if (persist) {
          try { localStorage.setItem(THEME_STORAGE_KEY, next); } catch (_) {}
        }
        if (next === "dark") initAmbientPhoto();
        try {
          _shimmerColor = getComputedStyle(document.documentElement).getPropertyValue("--color-shimmer").trim() || "rgba(218, 178, 108, 0.22)";
        } catch (_) {}
        const btn = el("btn-theme");
        if (btn) {
          const isDark = next === "dark";
          btn.setAttribute("aria-pressed", String(isDark));
          btn.innerHTML = `${themeIcon(isDark)}<span>${isDark ? "深色模式" : "淺色模式"}</span>`;
        }
      }, persist);
    }

    function setDrawerState(drawerEl, isOpen) {
      if (!drawerEl) return;
      drawerEl.classList.toggle("is-open", isOpen);
      drawerEl.inert = !isOpen;
    }

    function setSheetBackgroundInert(isInert) {
      document.querySelectorAll("a.skip-link, header.masthead, section.gallery-hero, .filter-toolbar, .index-panel, footer.credits, #back-top").forEach((node) => {
        node.inert = isInert;
      });
    }

    function syncMobileSheetState() {
      const rail = el("folio-rail");
      const backdrop = el("sheet-backdrop");
      if (!rail || !backdrop) return;
      if (!mobileMq.matches) {
        mobileSheetOpen = false;
        rail.classList.remove("is-sheet-open");
        backdrop.classList.remove("is-open");
        document.documentElement.classList.remove("sheet-locked");
        document.body.classList.remove("sheet-locked");
        rail.removeAttribute("role");
        rail.removeAttribute("aria-modal");
        rail.inert = false;
        setSheetBackgroundInert(false);
        return;
      }
      rail.classList.toggle("is-sheet-open", mobileSheetOpen);
      backdrop.classList.toggle("is-open", mobileSheetOpen);
      document.documentElement.classList.toggle("sheet-locked", mobileSheetOpen);
      document.body.classList.toggle("sheet-locked", mobileSheetOpen);
      if (mobileSheetOpen) {
        rail.setAttribute("role", "dialog");
        rail.setAttribute("aria-modal", "true");
        rail.inert = false;
        setSheetBackgroundInert(true);
        const bodyEl = el("sheet-body");
        if (bodyEl) bodyEl.scrollTop = 0;
      } else {
        rail.removeAttribute("role");
        rail.removeAttribute("aria-modal");
        rail.inert = true;
        setSheetBackgroundInert(false);
      }
    }

    function openMobileSheet(triggerEl) {
      if (!mobileMq.matches) return;
      if (triggerEl) lastSheetTrigger = triggerEl;
      mobileSheetOpen = true;
      syncMobileSheetState();
      const closeBtn = el("sheet-close");
      if (closeBtn) closeBtn.focus({ preventScroll: true });
    }

    function closeMobileSheet() {
      if (!mobileSheetOpen) return;
      mobileSheetOpen = false;
      syncMobileSheetState();
      if (lastSheetTrigger && document.body.contains(lastSheetTrigger)) {
        lastSheetTrigger.focus({ preventScroll: true });
      }
    }

    function returnSelectionKey(o) {
      return `${o.deal_key}|${o.depart_time || ""}`;
    }

    function getSelectedReturn(o) {
      const opts = (o && Array.isArray(o.return_options)) ? o.return_options : [];
      if (!opts.length) return null;
      const pickedId = selectedReturnByDeal.get(returnSelectionKey(o));
      return opts.find((x) => x.id === pickedId) || opts.find((x) => x.is_base) || opts[0];
    }

    function initAmbientPhoto() {
      if (_ambientLoaded || document.documentElement.dataset.theme === "light") return;
      const bgEl = el("ambient-bg");
      const rawUrl = (CITY_PHOTOS["東京"] && CITY_PHOTOS["東京"].url) || HERO_FALLBACK_PHOTO;
      const photoUrl = safeUrl(rawUrl);
      if (!bgEl || photoUrl === "#") return;
      _ambientLoaded = true;
      bgEl.style.backgroundImage = `url("${safeCssUrl(photoUrl)}")`;
    }

    function renderStaleNotice() {
      const badge = el("stale-badge");
      if (!badge || !PAYLOAD.generated_at_iso) return;
      const parsed = Date.parse(PAYLOAD.generated_at_iso);
      if (!Number.isFinite(parsed)) return;
      const hours = Math.floor((Date.now() - parsed) / 3600000);
      if (hours >= 24) {
        badge.textContent = `資料已更新逾 ${hours} 小時，跳轉前請以訂票頁即時票價為準`;
        badge.classList.remove("hidden");
      } else {
        badge.classList.add("hidden");
      }
    }

    function updateStarCount() {
      let n = 0;
      starredSet.forEach((k) => { if (VALID_DEAL_KEYS.has(k)) n++; });
      setText(el("star-count"), String(n));
    }

    function toggleStar(key, btnEl) {
      const nowStarred = !starredSet.has(key);
      if (nowStarred) starredSet.add(key);
      else starredSet.delete(key);
      _starVersion++;
      try { localStorage.setItem(STAR_STORAGE_KEY, JSON.stringify(Array.from(starredSet))); } catch (_) {}
      updateStarCount();
      if (state.starredOnly) {
        let focusRestore = null;
        if (btnEl && btnEl.closest("#index-list")) {
          const allBtns = Array.from(document.querySelectorAll("#index-list .star-btn"));
          focusRestore = { type: "star", key, index: allBtns.indexOf(btnEl) };
        }
        renderAll({ animateRows: false, focusRestore });
        return;
      }
      document.querySelectorAll("#index-list .star-btn").forEach((b) => {
        if (b.dataset.star === key) b.setAttribute("aria-pressed", String(nowStarred));
      });
    }

    function scrollToExplorerTop() {
      const well = el("flight-explorer");
      if (!well) return;
      const top = Math.max(0, window.scrollY + well.getBoundingClientRect().top - 12);
      if (window.scrollY > top) {
        window.scrollTo({ top, behavior: prefersReducedMotion() ? "auto" : "smooth" });
      }
    }

    /* Hash State Sync */
    function buildHashString() {
      const p = new URLSearchParams();
      if (!state.includeBaggage) p.set("bag", "0");
      if (state.excludeRedEye !== DEFAULT_EXCLUDE_REDEYE) p.set("re", state.excludeRedEye ? "1" : "0");
      if (state.viewMode !== "deals") p.set("view", state.viewMode);
      if (state.holidayOpen) p.set("hol", "1");
      if (state.holidayKeyword) p.set("hlw", state.holidayKeyword);
      if (state.lowPtoOnly) p.set("pto", "1");
      if (state.longTripOnly) p.set("d5", "1");
      if (state.starredOnly) p.set("star", "1");
      if (!state.groupDates) p.set("grp", "0");
      if (state.months.length) p.set("m", state.months.join(","));
      if (state.dateFrom) p.set("df", state.dateFrom);
      if (state.dateTo) p.set("dt", state.dateTo);
      if (state.country) p.set("ctry", state.country);
      if (state.city) p.set("city", state.city);
      if (state.search) p.set("q", state.search);
      if (state.airline) p.set("air", state.airline);
      if (state.carrier) p.set("car", state.carrier);
      if (state.origin) p.set("org", state.origin);
      if (state.tierFilter) p.set("tier", state.tierFilter);
      if (state.sortKey !== "price" || state.sortDir !== "asc") p.set("sort", `${state.sortKey}:${state.sortDir}`);
      return p.toString();
    }

    function syncStateToHash() {
      clearTimeout(_hashSyncTimer);
      if (!_isBooted || _suppressHashWrite) return;
      const hashStr = buildHashString();
      const targetUrl = hashStr ? `#${hashStr}` : `${location.pathname}${location.search}`;
      try {
        if ((hashStr ? `#${hashStr}` : "") !== location.hash) {
          history.replaceState(null, "", targetUrl);
        }
      } catch (_) {}
    }

    function scheduleHashSync() {
      if (!_isBooted || _suppressHashWrite) return;
      clearTimeout(_hashSyncTimer);
      _hashSyncTimer = setTimeout(syncStateToHash, 180);
    }

    function resetStateToDefaults(includeGlobalModes) {
      if (includeGlobalModes) {
        state.includeBaggage = true;
        state.excludeRedEye = DEFAULT_EXCLUDE_REDEYE;
      }
      Object.assign(state, {
        viewMode: "deals", holidayOpen: false, holidayKeyword: "",
        lowPtoOnly: false, longTripOnly: false, starredOnly: false, groupDates: true,
        dateFrom: "", dateTo: "",
        country: "", city: "", search: "", airline: "",
        carrier: "", origin: "", tierFilter: "", sortKey: "price", sortDir: "asc", page: 1
      });
      setSelectedMonths([]);
    }

    function readStateFromHash() {
      const raw = (location.hash || "").replace(/^#/, "");
      if (!raw) {
        resetStateToDefaults(true);
        return true;
      }
      if (!raw.includes("=")) return false;
      resetStateToDefaults(true);
      const p = new URLSearchParams(raw);
      if (p.get("bag") === "0") state.includeBaggage = false;
      else if (p.get("bag") === "1") state.includeBaggage = true;
      if (p.get("re") === "0") state.excludeRedEye = false;
      else if (p.get("re") === "1") state.excludeRedEye = true;

      const view = p.get("view");
      if (view === "deals" || view === "inv" || view === "all") state.viewMode = view;
      if (p.get("hol") === "1") state.holidayOpen = true;
      const hlw = p.get("hlw") || "";
      if (hlw && VALID_HOLIDAYS.has(hlw)) {
        state.holidayKeyword = hlw;
        state.holidayOpen = true;
      }
      if (p.get("pto") === "1") state.lowPtoOnly = true;
      if (p.get("d5") === "1") state.longTripOnly = true;
      if (p.get("star") === "1") state.starredOnly = true;
      if (p.get("grp") === "0") state.groupDates = false;

      const rawMonths = p.getAll("m").join(",");
      if (rawMonths) {
        setSelectedMonths(rawMonths.split(",").map((s) => s.trim()));
      }
      const df = (p.get("df") || "").trim();
      const dt = (p.get("dt") || "").trim();
      if (df && isValidIsoDate(df)) state.dateFrom = df;
      if (dt && isValidIsoDate(dt)) state.dateTo = dt;
      if (state.dateFrom && state.dateTo && state.dateFrom > state.dateTo) {
        const tmp = state.dateFrom; state.dateFrom = state.dateTo; state.dateTo = tmp;
      }
      if (state.dateFrom || state.dateTo) setSelectedMonths([]);

      const ctry = (p.get("ctry") || "").toUpperCase();
      if (ctry && VALID_COUNTRIES.has(ctry)) state.country = ctry;
      const city = p.get("city") || "";
      if (city && VALID_CITIES.has(city)) {
        state.city = city;
        state.chartCity = city;
      }
      const q = (p.get("q") || "").trim().slice(0, 80);
      if (q) state.search = q;
      const air = p.get("air") || "";
      if (air && VALID_AIRLINES.has(air)) state.airline = air;
      const car = p.get("car") || "";
      if (car === "fsc" || car === "lcc") state.carrier = car;
      const org = (p.get("org") || "").toUpperCase();
      if (org === "TPE" || org === "RMQ") state.origin = org;
      const tier = p.get("tier") || "";
      if (tier === "S" || tier === "SA") state.tierFilter = tier;

      const sort = p.get("sort") || "";
      if (sort.includes(":")) {
        const [sk, sd] = sort.split(":");
        if (["price", "depart_date", "pto_days"].includes(sk) && (sd === "asc" || sd === "desc")) {
          state.sortKey = sk;
          state.sortDir = sd;
        }
      }
      return true;
    }

    function getActiveFilterItems() {
      const items = [];
      if (state.country) items.push({ key: "country", label: `國家：${COUNTRY_LABELS[state.country] || state.country}` });
      if (state.city) items.push({ key: "city", label: `城市：${state.city}` });
      if (state.months.length) items.push({ key: "month", label: `月份：${formatDateScopeLabel()}` });
      if (state.dateFrom || state.dateTo) items.push({ key: "dateRange", label: `出發日：${formatDateScopeLabel()}` });
      if (state.viewMode === "all") items.push({ key: "viewMode", label: "顯示全部航班" });
      if (state.viewMode === "inv") items.push({ key: "viewMode", label: "傳航比廉航便宜" });
      if (state.holidayOpen) items.push({ key: "holiday", label: state.holidayKeyword ? `連假：${state.holidayKeyword}` : "台灣連假" });
      if (state.lowPtoOnly) items.push({ key: "lowPtoOnly", label: "請假 ≤ 2 天" });
      if (state.longTripOnly) items.push({ key: "longTripOnly", label: "出遊 ≥ 5 天" });
      if (state.starredOnly) items.push({ key: "starredOnly", label: "僅看收藏" });
      if (state.search) items.push({ key: "search", label: `關鍵字：${state.search}` });
      if (state.airline) items.push({ key: "airline", label: `航空：${state.airline}` });
      if (state.carrier) items.push({ key: "carrier", label: state.carrier === "fsc" ? "僅傳統航空" : "僅廉價航空" });
      if (state.origin) items.push({ key: "origin", label: `出發：${state.origin}` });
      if (state.tierFilter) items.push({ key: "tierFilter", label: state.tierFilter === "S" ? "僅必搶 (S)" : "必搶與超值 (S/A)" });
      if (!state.groupDates && !state.starredOnly) items.push({ key: "groupDates", label: "展開所有日期" });
      return items;
    }

    function syncGlobalControlsUi() {
      const bagBtn = el("btn-baggage");
      const redBtn = el("btn-redeye");
      const priceWord = state.includeBaggage ? "實付價" : "不含行李價";
      setAttr(bagBtn, "aria-pressed", String(state.includeBaggage));
      setText(bagBtn, state.includeBaggage
        ? `含 20kg 行李實付 (+$${_numFmt.format(BAGGAGE_FEE)})`
        : "手提不含行李");
      setAttr(redBtn, "aria-pressed", String(state.excludeRedEye));
      setText(redBtn, state.excludeRedEye ? "已排除紅眼航班" : "含紅眼航班");

      setText(el("hero-meta-redeye"), state.excludeRedEye ? " ｜ 已排除紅眼班機" : " ｜ 含紅眼班機");

      const sortSel = el("sort-select");
      if (sortSel) {
        const ascOpt = sortSel.querySelector('option[value="price:asc"]');
        const descOpt = sortSel.querySelector('option[value="price:desc"]');
        setText(ascOpt, `${priceWord} 低→高`);
        setText(descOpt, `${priceWord} 高→低`);
        const val = `${state.sortKey}:${state.sortDir}`;
        if (sortSel.value !== val && Array.from(sortSel.options).some((opt) => opt.value === val)) sortSel.value = val;
      }

      setAttr(el("view-deals"), "aria-pressed", String(state.viewMode === "deals"));
      setAttr(el("view-inv"), "aria-pressed", String(state.viewMode === "inv"));
      setAttr(el("view-all"), "aria-pressed", String(state.viewMode === "all"));

      const holDrawer = el("holiday-drawer");
      setAttr(el("chip-hol"), "aria-pressed", String(state.holidayOpen));
      if (holDrawer) {
        setAttr(el("chip-hol"), "aria-expanded", String(state.holidayOpen));
        setDrawerState(holDrawer, state.holidayOpen);
        document.querySelectorAll("#holiday-chips [data-lw]").forEach((b) => {
          setAttr(b, "aria-pressed", String((b.dataset.lw || "") === state.holidayKeyword));
        });
      }
      setAttr(el("chip-low-pto"), "aria-pressed", String(state.lowPtoOnly));
      setAttr(el("chip-long-trip"), "aria-pressed", String(state.longTripOnly));
      setAttr(el("btn-starred-only"), "aria-pressed", String(state.starredOnly));
      const grpBtn = el("btn-group-dates");
      if (grpBtn) {
        grpBtn.disabled = state.starredOnly;
        setAttr(grpBtn, "aria-pressed", String(state.groupDates && !state.starredOnly));
      }

      const mapVals = {
        "f-search": state.search,
        "f-airline": state.airline,
        "f-carrier": state.carrier,
        "f-origin": state.origin,
        "f-tier": state.tierFilter
      };
      Object.entries(mapVals).forEach(([id, val]) => {
        const node = el(id);
        if (node && !(id === "f-search" && document.activeElement === node) && node.value !== val) node.value = val;
      });
      const moreExtras = mobileToolbarMq.matches && (state.dateFrom || state.dateTo) ? 1 : 0;
      const mc = [state.search, state.airline, state.carrier, state.tierFilter].filter(Boolean).length + moreExtras;
      setText(el("more-count-badge"), mc ? ` · ${mc}` : "");

      const availOrigins = getAvailableOrigins();
      const originStrip = el("origin-strip");
      if (originStrip) {
        originStrip.hidden = availOrigins.size <= 1;
        originStrip.querySelectorAll("[data-origin]").forEach((btn) => {
          const code = btn.dataset.origin || "";
          btn.hidden = Boolean(code && !availOrigins.has(code));
          setAttr(btn, "aria-pressed", String(state.origin === code));
        });
      }
    }

    function renderCountries(meta) {
      const strip = el("country-strip");
      const sep = el("origin-sep");
      const originStrip = el("origin-strip");
      if (!strip) return;
      const m = meta || _cachedPoolMeta;
      const ordered = m ? m.countryOrdered : [];
      if (ordered.length <= 1) {
        state.country = "";
        strip.hidden = true;
        if (sep) sep.hidden = true;
        return;
      }
      strip.hidden = false;
      if (sep) sep.hidden = Boolean(originStrip && originStrip.hidden);
      const cityTotal = m ? m.cityTotal : 0;
      const allLabel = cityTotal > 0 ? `全部 ${cityTotal} 城` : "全部";
      const items = [{ code: "", label: allLabel }].concat(
        ordered.map((c) => ({ code: c, label: COUNTRY_LABELS[c] || c }))
      );
      const nextCodes = new Set(items.map((it) => it.code));
      _countryBtnMap.forEach((btn, code) => {
        if (!nextCodes.has(code)) {
          btn.remove();
          _countryBtnMap.delete(code);
        }
      });
      items.forEach((it, idx) => {
        let btn = _countryBtnMap.get(it.code);
        if (!btn) {
          btn = document.createElement("button");
          btn.className = "country-tab";
          btn.type = "button";
          btn.dataset.ctry = it.code;
          btn.addEventListener("click", () => {
            const next = btn.dataset.ctry || "";
            if (next === "") {
              state.country = "";
              state.city = "";
            } else if (state.country === next && !state.city) {
              state.country = "";
            } else {
              state.country = next;
              state.city = "";
            }
            state.page = 1;
            renderAll({ animateRows: true });
          });
          _countryBtnMap.set(it.code, btn);
        }
        const isActive = it.code === "" ? (!state.country && !state.city) : (state.country === it.code);
        if (btn.textContent !== it.label) btn.textContent = it.label;
        btn.setAttribute("aria-pressed", String(isActive));
        if (strip.children[idx] !== btn) strip.insertBefore(btn, strip.children[idx] || null);
      });
    }

    function getOrCreateAccordionPanel(cityName) {
      let entry = _accPanelMap.get(cityName);
      if (entry) return entry;
      const ph = CITY_PHOTOS[cityName] || null;
      const imgUrl = ph ? safeUrl(ph.url) : "#";
      const btn = document.createElement("button");
      btn.className = "acc-panel";
      btn.type = "button";
      btn.dataset.city = cityName;
      btn.setAttribute("aria-pressed", "false");
      btn.innerHTML = `
        ${imgUrl !== "#" ? `<img class="acc-img" src="${esc(imgUrl)}" alt="${esc((ph && ph.alt) || cityName)}" referrerpolicy="no-referrer" loading="lazy" decoding="async" />` : ""}
        <div class="acc-dim" aria-hidden="true"></div>
        <div class="acc-scrim" aria-hidden="true"></div>
        <div class="acc-collapsed" aria-hidden="true">
          <div class="acc-mini-bottom">
            <span class="acc-mini-city">${esc(cityName)}</span>
            <span class="acc-mini-price" data-acc-mini-price></span>
          </div>
        </div>
        <div class="acc-body">
          <div class="acc-city-row">
            <span class="acc-city-name">${esc(cityName)}</span>
            <span class="acc-city-price" data-acc-price></span>
          </div>
        </div>
      `;
      const activatePanel = () => {
        if (btn.hidden || activeAccordionCity === cityName) return;
        activeAccordionCity = cityName;
        if (_openAccordionEl && _openAccordionEl !== btn) _openAccordionEl.classList.remove("is-open");
        btn.classList.add("is-open");
        _openAccordionEl = btn;
      };
      btn.addEventListener("mouseenter", () => {
        clearTimeout(_accordionHoverTimer);
        _accordionHoverTimer = setTimeout(activatePanel, 50);
      });
      btn.addEventListener("mouseleave", () => clearTimeout(_accordionHoverTimer));
      btn.addEventListener("focus", () => {
        clearTimeout(_accordionHoverTimer);
        activatePanel();
      });
      btn.addEventListener("click", () => {
        state.city = state.city === cityName ? "" : cityName;
        if (state.city) {
          state.chartCity = state.city;
          activeAccordionCity = state.city;
        }
        state.page = 1;
        renderAll({ animateRows: true });
      });
      entry = {
        el: btn,
        imgEl: btn.querySelector(".acc-img"),
        miniPriceEl: btn.querySelector("[data-acc-mini-price]"),
        priceEl: btn.querySelector("[data-acc-price]")
      };
      _accPanelMap.set(cityName, entry);
      return entry;
    }

    function renderAccordion(pool, dateKey) {
      const section = el("cities-section");
      const rail = el("accordion-rail");
      if (!section || !rail) return;
      if (!OFFERS.length) {
        section.classList.add("hidden");
        return;
      }
      section.classList.remove("hidden");

      const accKey = `${_cachedPoolMeta ? _cachedPoolMeta.poolKey : ""}|${dateKey || ""}|${state.country}|${state.city}`;
      if (accKey === _lastAccRenderKey) return;
      _lastAccRenderKey = accKey;
      clearTimeout(_accordionHoverTimer);

      const noteEl = el("city-band-note");
      if (noteEl) {
        const originLabel = state.origin === "TPE" ? "台北 TPE 出發" : (state.origin === "RMQ" ? "台中 RMQ 出發" : "");
        const scopeLabel = formatDateScopeLabel();
        const nextNote = (originLabel && scopeLabel)
          ? `${originLabel} · ${scopeLabel} 最低價，點擊城市鎖定篩選`
          : (originLabel ? `${originLabel}各城最低價，點擊城市鎖定篩選`
            : (scopeLabel ? `目前顯示 ${scopeLabel} 出發最低價，點擊城市鎖定篩選`
              : "一眼對比各城最低價，點擊城市鎖定篩選"));
        setText(noteEl, nextNote);
      }

      const datePool = getDatePool(pool);
      const byCity = new Map();
      for (let i = 0; i < datePool.length; i++) {
        const ev = datePool[i];
        const o = ev.o;
        if (state.country && o.dest_country !== state.country) continue;
        const c = o.dest_city_name;
        if (!c) continue;
        const curr = byCity.get(c);
        if (curr === undefined || ev.price < curr) byCity.set(c, ev.price);
      }

      /* 依基準池固定城市順序：切換月份／日期時僅原地更新價格，不呼叫 insertBefore 搬動 10 張高解析圖片 */
      const baseOrder = (_cachedPoolMeta && _cachedPoolMeta.cityOrder) || Array.from(byCity.keys());
      const needReorder = _accordionOrderedPoolKey !== (_cachedPoolMeta ? _cachedPoolMeta.poolKey : "");
      if (needReorder) {
        _accordionOrderedPoolKey = _cachedPoolMeta ? _cachedPoolMeta.poolKey : "";
        baseOrder.forEach((cityName, idx) => {
          const entry = getOrCreateAccordionPanel(cityName);
          if (rail.children[idx] !== entry.el) rail.insertBefore(entry.el, rail.children[idx] || null);
        });
      }

      const visibleCities = baseOrder.filter((c) => byCity.has(c));
      rail.classList.toggle("has-city-selection", Boolean(state.city) && byCity.has(state.city));
      rail.classList.toggle("is-empty", !visibleCities.length);

      if (!_accEmptyEl) {
        _accEmptyEl = document.createElement("p");
        _accEmptyEl.className = "gallery-note";
        _accEmptyEl.hidden = true;
        rail.appendChild(_accEmptyEl);
      }

      if (!visibleCities.length) {
        _accPanelMap.forEach((entry) => { entry.el.hidden = true; });
        setText(_accEmptyEl, (state.months.length || state.dateFrom || state.dateTo)
          ? "此日期區間暫無直飛航班，請調整出發月份或日期範圍"
          : "目前條件暫無直飛航班");
        _accEmptyEl.hidden = false;
        return;
      }

      _accEmptyEl.hidden = true;
      if (state.city && byCity.has(state.city)) activeAccordionCity = state.city;
      else if (!byCity.has(activeAccordionCity)) activeAccordionCity = visibleCities[0];

      _openAccordionEl = null;
      _accPanelMap.forEach((entry, cityName) => {
        const minPrice = byCity.get(cityName);
        if (minPrice === undefined) {
          entry.el.hidden = true;
          return;
        }
        const shortPrice = minPrice ? fmtDollar(minPrice) : "暫無";
        const isOpen = cityName === activeAccordionCity;
        entry.el.hidden = false;
        setText(entry.miniPriceEl, shortPrice);
        setText(entry.priceEl, shortPrice);
        entry.el.classList.toggle("is-open", isOpen);
        if (isOpen) {
          _openAccordionEl = entry.el;
          if (entry.imgEl && !entry.imgEl.getAttribute("fetchpriority")) {
            entry.imgEl.setAttribute("fetchpriority", "high");
          }
        }
        setAttr(entry.el, "aria-pressed", String(state.city === cityName));
      });
    }

    function renderMonthChips(meta) {
      const bar = el("date-filter-bar");
      const chipsEl = el("month-chips");
      if (!bar || !chipsEl) return;
      const fromEl = el("f-date-from");
      const toEl = el("f-date-to");
      if (fromEl) {
        if (DATA_MIN_DATE) setAttr(fromEl, "min", DATA_MIN_DATE); else if (fromEl.hasAttribute("min")) fromEl.removeAttribute("min");
        if (DATA_MAX_DATE) setAttr(fromEl, "max", DATA_MAX_DATE); else if (fromEl.hasAttribute("max")) fromEl.removeAttribute("max");
        if (fromEl.value !== state.dateFrom) fromEl.value = state.dateFrom;
      }
      if (toEl) {
        if (DATA_MIN_DATE) setAttr(toEl, "min", DATA_MIN_DATE); else if (toEl.hasAttribute("min")) toEl.removeAttribute("min");
        if (DATA_MAX_DATE) setAttr(toEl, "max", DATA_MAX_DATE); else if (toEl.hasAttribute("max")) toEl.removeAttribute("max");
        if (toEl.value !== state.dateTo) toEl.value = state.dateTo;
      }
      const m = meta || _cachedPoolMeta;
      const months = m ? m.monthsSorted : [];
      if (!months.length) {
        bar.classList.add("hidden");
        return;
      }
      bar.classList.remove("hidden");
      const items = [{ ym: "", label: "全部月份" }].concat(
        months.map((ym, idx) => ({ ym, label: formatMonthPillLabel(ym, months[idx - 1]) }))
      );
      const nextMonths = new Set(items.map((it) => it.ym));
      _monthBtnMap.forEach((btn, ym) => {
        if (!nextMonths.has(ym)) {
          btn.remove();
          _monthBtnMap.delete(ym);
        }
      });
      items.forEach(({ ym, label }, idx) => {
        let btn = _monthBtnMap.get(ym);
        if (!btn) {
          btn = document.createElement("button");
          btn.className = "e-chip";
          btn.type = "button";
          btn.dataset.month = ym;
          btn.addEventListener("click", () => {
            const picked = btn.dataset.month || "";
            if (!picked) {
              if (!_monthSet.size && !state.dateFrom && !state.dateTo) return;
              setSelectedMonths([]);
            } else if (_monthSet.has(picked)) {
              setSelectedMonths(state.months.filter((mKey) => mKey !== picked));
            } else {
              setSelectedMonths(state.months.concat(picked));
            }
            state.dateFrom = "";
            state.dateTo = "";
            state.page = 1;
            /* 首幀即時翻轉按鈕高亮（INP < 10ms），並以序號守衛合併快速連點 */
            _monthBtnMap.forEach((b, mKey) => setAttr(b, "aria-pressed", String(isMonthChipPressed(mKey))));
            const seq = ++_monthClickSeq;
            requestAnimationFrame(() => {
              if (seq !== _monthClickSeq) return;
              renderAll({ animateRows: false });
            });
          });
          _monthBtnMap.set(ym, btn);
        }
        setText(btn, label);
        setAttr(btn, "aria-pressed", String(isMonthChipPressed(ym)));
        if (chipsEl.children[idx] !== btn) chipsEl.insertBefore(btn, chipsEl.children[idx] || null);
      });
    }

    function syncToolbarActionsVisibility() {
      const actions = el("toolbar-actions");
      if (actions) {
        actions.hidden = Boolean(mobileToolbarMq.matches);
      }
    }

    function syncResponsiveToolbar() {
      const isNarrow = Boolean(mobileToolbarMq.matches);
      const dateGroup = el("date-range-group");
      const dateBar = el("date-filter-bar");
      const mobileDateSlot = el("mobile-date-slot");
      const shareBtn = el("btn-share-link");
      const actions = el("toolbar-actions");
      const resetBtn = el("btn-reset");
      const mobileDrawerActions = el("mobile-drawer-actions");
      const viewPrimaryRow = el("view-primary-row");
      const quickChips = el("quick-chips");
      const starredBtn = el("btn-starred-only");
      const toggleChartBtn = el("btn-toggle-chart");

      if (starredBtn && viewPrimaryRow && quickChips) {
        if (isNarrow) {
          if (starredBtn.parentElement !== viewPrimaryRow) viewPrimaryRow.appendChild(starredBtn);
        } else if (starredBtn.parentElement !== quickChips) {
          if (toggleChartBtn && toggleChartBtn.parentElement === quickChips) {
            quickChips.insertBefore(starredBtn, toggleChartBtn);
          } else {
            quickChips.appendChild(starredBtn);
          }
        }
      }

      if (dateGroup && dateBar && mobileDateSlot) {
        if (isNarrow) {
          if (dateGroup.parentElement !== mobileDateSlot) mobileDateSlot.appendChild(dateGroup);
          mobileDateSlot.hidden = false;
        } else {
          if (dateGroup.parentElement !== dateBar) dateBar.appendChild(dateGroup);
          mobileDateSlot.hidden = true;
        }
      }
      if (shareBtn && resetBtn && actions && mobileDrawerActions) {
        if (isNarrow) {
          if (shareBtn.parentElement !== mobileDrawerActions) mobileDrawerActions.appendChild(shareBtn);
          if (resetBtn.parentElement !== mobileDrawerActions) mobileDrawerActions.appendChild(resetBtn);
          mobileDrawerActions.hidden = false;
        } else {
          if (shareBtn.parentElement !== actions) actions.appendChild(shareBtn);
          if (resetBtn.parentElement !== actions) actions.appendChild(resetBtn);
          mobileDrawerActions.hidden = true;
        }
      }
      syncToolbarActionsVisibility();
    }

    function handleClearFilterClick(btn, k) {
      const barInner = el("active-filters-inner");
      const resetBtn = el("btn-reset");
      const wasFocused = document.activeElement === btn;
      const neighbor = btn.nextElementSibling || btn.previousElementSibling;
      const neighborKey = neighbor && neighbor.dataset ? neighbor.dataset.clear : "";
      if (k === "__all__" || k === "search") clearTimeout(_searchTimer);
      if (k === "__all__") { resetStateToDefaults(false); expandedGroups.clear(); }
      else if (k === "country") state.country = "";
      else if (k === "city") state.city = "";
      else if (k === "month") setSelectedMonths([]);
      else if (k === "dateRange") { state.dateFrom = ""; state.dateTo = ""; }
      else if (k === "viewMode") state.viewMode = "deals";
      else if (k === "holiday") { state.holidayOpen = false; state.holidayKeyword = ""; }
      else if (k === "lowPtoOnly") state.lowPtoOnly = false;
      else if (k === "longTripOnly") state.longTripOnly = false;
      else if (k === "starredOnly") state.starredOnly = false;
      else if (k === "groupDates") state.groupDates = true;
      else if (k === "search" || k === "airline" || k === "carrier" || k === "origin" || k === "tierFilter") state[k] = "";
      state.page = 1;
      renderAll({ animateRows: k === "__all__" || k === "country" || k === "city" || k === "origin" || k === "viewMode" });
      if (wasFocused && barInner) {
        const remainingBtns = Array.from(barInner.querySelectorAll("button[data-clear]"));
        const target = (neighborKey && remainingBtns.find((b) => b.dataset.clear === neighborKey))
          || remainingBtns.find((b) => b.dataset.clear !== "__all__")
          || remainingBtns[0]
          || null;
        const canFocusReset = resetBtn && !resetBtn.disabled && !resetBtn.classList.contains("hidden") && !resetBtn.closest("[hidden]") && !resetBtn.closest(".drawer-collapse:not(.is-open)");
        const fallback = canFocusReset ? resetBtn : el("view-deals");
        const focusEl = target || fallback;
        if (focusEl && typeof focusEl.focus === "function") focusEl.focus({ preventScroll: true });
      }
    }

    function renderActiveFilters() {
      const items = getActiveFilterItems();
      const hasActive = items.length > 0 || expandedGroups.size > 0 || state.sortKey !== "price" || state.sortDir !== "asc";
      const resetBtn = el("btn-reset");
      resetBtn.disabled = !hasActive;
      resetBtn.classList.toggle("hidden", !hasActive);
      syncToolbarActionsVisibility();
      const barWrap = el("active-filters-bar");
      const barInner = el("active-filters-inner");

      const existing = new Map();
      Array.from(barInner.querySelectorAll("button[data-clear]")).forEach((b) => existing.set(b.dataset.clear, b));
      const nextKeys = new Set(items.map((p) => p.key));
      if (items.length >= 2) nextKeys.add("__all__");

      existing.forEach((btn, key) => {
        if (!nextKeys.has(key)) btn.remove();
      });

      if (!items.length) {
        setDrawerState(barWrap, false);
        return;
      }

      items.forEach((p, idx) => {
        const text = `${p.label} ×`;
        let btn = existing.get(p.key);
        if (btn) {
          btn.classList.remove("is-new");
          if (btn.textContent !== text) btn.textContent = text;
          setAttr(btn, "aria-label", `移除篩選：${p.label}`);
          if (barInner.children[idx] !== btn) barInner.insertBefore(btn, barInner.children[idx] || null);
        } else {
          btn = document.createElement("button");
          btn.className = "active-pill is-new";
          btn.type = "button";
          btn.dataset.clear = p.key;
          btn.setAttribute("aria-label", `移除篩選：${p.label}`);
          btn.textContent = text;
          barInner.insertBefore(btn, barInner.children[idx] || null);
        }
      });

      if (items.length >= 2) {
        let clearAllBtn = existing.get("__all__");
        if (!clearAllBtn) {
          clearAllBtn = document.createElement("button");
          clearAllBtn.className = "quiet-action";
          clearAllBtn.type = "button";
          clearAllBtn.dataset.clear = "__all__";
          clearAllBtn.textContent = "清除全部";
        }
        if (barInner.children[items.length] !== clearAllBtn) barInner.insertBefore(clearAllBtn, barInner.children[items.length] || null);
      }
      setDrawerState(barWrap, true);
    }

    function ensureFolioScaffold() {
      if (_folioUi) return _folioUi;
      const box = el("folio-preview");
      box.innerHTML = `
        <div class="folio-body" data-f="empty" hidden>
          <p class="gallery-note">請在左側點選任一航班以檢視詳細拆解與同日選擇。</p>
        </div>
        <div data-f="content">
          <div class="folio-photo-wrap">
            <img class="folio-photo is-active" data-f="photo0" alt="" referrerpolicy="no-referrer" decoding="async" />
            <img class="folio-photo" data-f="photo1" alt="" referrerpolicy="no-referrer" decoding="async" />
            <div class="folio-photo-scrim" aria-hidden="true"></div>
            <div class="folio-photo-caption">
              <div class="folio-cap-en" data-f="cap-en"></div>
              <div class="folio-cap-city" data-f="cap-city"></div>
            </div>
          </div>
          <div class="folio-body">
            <div class="folio-row"><span>去程航班</span><strong data-f="dep"></strong></div>
            <div class="folio-row" data-f="ret-row"><span>回程班次</span><strong data-f="ret"></strong></div>
            <div class="folio-row"><span>去回日期與請假</span><strong data-f="dates"></strong></div>
            <div class="folio-row"><span>機票原價（不含托運）</span><strong data-f="bare"></strong></div>
            <div class="folio-row"><span>20kg 行李估計</span><strong data-f="bag"></strong></div>
            <div class="folio-row"><span data-f="total-label">實付總價</span><strong><span class="folio-price-em" data-f="total-num"></span><span data-f="total-delta"></span></strong></div>
            <div data-f="note-slot"></div>
            <div class="folio-foot" role="group" aria-label="比價與訂票連結">
              <a class="btn-primary folio-cta" data-f="cta-gf" href="#" target="_blank" rel="noopener noreferrer" aria-label="前往 Google Flights 比價">Google Flights</a>
              <a class="btn-secondary folio-cta" data-f="cta-sky" href="#" target="_blank" rel="noopener noreferrer" aria-label="前往 Skyscanner 比價">Skyscanner</a>
              <a class="btn-secondary folio-cta" data-f="cta-trip" href="#" target="_blank" rel="noopener noreferrer" aria-label="前往 Trip.com 比價">Trip.com</a>
            </div>
          </div>
        </div>
      `;
      const q = (k) => box.querySelector(`[data-f="${k}"]`);
      _folioUi = {
        empty: q("empty"),
        content: q("content"),
        photos: [q("photo0"), q("photo1")],
        capEn: q("cap-en"),
        capCity: q("cap-city"),
        dep: q("dep"),
        retRow: q("ret-row"),
        ret: q("ret"),
        dates: q("dates"),
        bare: q("bare"),
        bag: q("bag"),
        totalLabel: q("total-label"),
        totalNum: q("total-num"),
        totalDelta: q("total-delta"),
        noteSlot: q("note-slot"),
        ctaGf: q("cta-gf"),
        ctaSky: q("cta-sky"),
        ctaTrip: q("cta-trip")
      };
      return _folioUi;
    }

    function updateFolioPhoto(ui, imgUrl, altText) {
      const photoUrl = safeUrl(imgUrl);
      const seq = ++_folioPhotoSeq;
      if (photoUrl === "#") {
        _folioPhotoUrl = "";
        ui.photos.forEach((img) => {
          img.classList.remove("is-active");
          img.removeAttribute("src");
          img.alt = "";
        });
        return;
      }
      if (photoUrl === _folioPhotoUrl) return;
      if (!_folioPhotoUrl || prefersReducedMotion()) {
        _folioPhotoUrl = photoUrl;
        const img = ui.photos[_folioPhotoSlot];
        img.src = photoUrl;
        img.alt = altText;
        img.classList.add("is-active");
        ui.photos[1 - _folioPhotoSlot].classList.remove("is-active");
        return;
      }
      const nextSlot = 1 - _folioPhotoSlot;
      const nextImg = ui.photos[nextSlot];
      const curImg = ui.photos[_folioPhotoSlot];
      const commit = () => {
        if (seq !== _folioPhotoSeq) return;
        _folioPhotoUrl = photoUrl;
        nextImg.classList.add("is-active");
        curImg.classList.remove("is-active");
        _folioPhotoSlot = nextSlot;
      };
      nextImg.alt = altText;
      nextImg.src = photoUrl;
      if (typeof nextImg.decode === "function") {
        nextImg.decode().then(commit, commit);
      } else if (nextImg.complete && nextImg.naturalWidth > 0) {
        commit();
      } else {
        nextImg.onload = commit;
        nextImg.onerror = commit;
      }
    }

    function renderFolioPreview(ev, opts) {
      const ui = ensureFolioScaffold();
      const titleEl = el("sheet-bar-title");
      const highlightReturn = Boolean(opts && opts.highlightReturn);
      if (!ev) {
        if (titleEl) titleEl.textContent = "航班明細與同日選項";
        ui.empty.hidden = false;
        ui.content.hidden = true;
        return;
      }
      ui.empty.hidden = true;
      ui.content.hidden = false;

      const o = ev.o;
      if (titleEl) titleEl.textContent = `${o.dest_city_name} · ${o.origin}-${o.dest}`;
      const ph = CITY_PHOTOS[o.dest_city_name] || null;
      const imgUrl = ph ? safeUrl(ph.url) : HERO_FALLBACK_PHOTO;
      updateFolioPhoto(ui, imgUrl, (ph && ph.alt) || o.dest_city_name);

      ui.capEn.textContent = `${o.origin}-${o.dest} · ${COUNTRY_LABELS[o.dest_country] || o.dest_country}`;
      ui.capCity.textContent = o.dest_city_name;

      const slot = classifyDepSlot(o.depart_time);
      const earlyLand = isEarlyLanding(o);
      const retOpt = getSelectedReturn(o);
      const retSlot = retOpt ? classifyReturnSlot(retOpt.depart_time) : { key: "", label: "" };
      const retDelta = retOpt ? Number(retOpt.price_delta || 0) : 0;
      const totalPrice = ev.price + retDelta;
      const bagText = o.bag_fee_added === 0
        ? "票價已含托運"
        : (ev.bagAdded ? "+" + fmtDollar(o.bag_fee_added) : `不含托運（加購約 +${fmtDollar(o.bag_fee_added)}）`);

      const gClass = classifyGoogleNote(o.google_note);
      const gParsed = parseGoogleNote(o.google_note);
      let noteHtml = "";
      if (gClass) {
        const cls = gClass.kind === "breakthrough" ? "is-breakthrough" : (gClass.kind === "low" ? "is-low" : (gClass.kind === "high" ? "is-high" : ""));
        noteHtml = `<div class="folio-note ${cls}"><span class="folio-note-title">${esc(gClass.title)}</span><span class="folio-note-text">${esc(gParsed && gParsed.refRaw ? o.google_note : gClass.text)}</span></div>`;
      } else if (o.is_historical_low_90d || o.single_day_drop_twd > 0) {
        const parts = [];
        if (o.is_historical_low_90d) parts.push("近 90 天同季節歷史新低");
        if (o.single_day_drop_twd > 0) parts.push(`單日跳水省 ${fmtDollar(o.single_day_drop_twd)}`);
        noteHtml = `<div class="folio-note is-low"><span class="folio-note-title">歷史低價強訊號</span><span class="folio-note-text">${esc(parts.join("，"))}</span></div>`;
      }

      const arrText = o.arrival_time && o.arrival_time !== "--:--" ? o.arrival_time : "";
      const timeRight = earlyLand && arrText
        ? ` <span class="slot-tag is-early-land">${esc(arrText)}抵達</span>`
        : (arrText ? ` → ${esc(arrText)}` : "");
      const depPart = o.depart_time && o.depart_time !== "--:--" ? `${slot.label ? `${esc(slot.label)} ` : ""}${esc(o.depart_time)}` : (slot.label || "--:--");
      const durPart = o.duration_minutes > 0 ? ` (${fmtDuration(o.duration_minutes)})` : "";

      ui.dep.innerHTML = `${esc(o.airline_name)}（${depPart}${esc(durPart)}）${timeRight}`;
      if (retOpt) {
        ui.retRow.hidden = false;
        ui.ret.innerHTML = `${retOpt.airline_name && retOpt.airline_name !== o.airline_name ? `${esc(retOpt.airline_name)} ` : ""}${esc(retOpt.flight_no)} ${esc(retOpt.depart_time)} → ${esc(retOpt.arrival_time)}${retOpt.next_day ? "+1" : ""}${retSlot.label ? ` <span class="slot-tag ${retSlot.key === "red_eye" ? "is-redeye" : (retSlot.key === "late" ? "is-late-ret" : "")}">${esc(retSlot.label)}</span>` : ""}`;
      } else {
        ui.retRow.hidden = true;
      }
      ui.dates.textContent = `${shortDate(o.depart_date)} 至 ${shortDate(o.return_date)}（請 ${o.pto_days} 天）`;
      ui.bare.textContent = fmtDollar(o.price);
      ui.bag.textContent = bagText;
      ui.totalLabel.textContent = state.includeBaggage ? "實付總價" : "目前顯示總價";
      ui.totalNum.textContent = fmtDollar(totalPrice);
      ui.totalDelta.innerHTML = retDelta !== 0 ? `<br><span class="ret-opt-delta">含回程差額 ${retDelta > 0 ? "+" : "-"}${fmtDollar(Math.abs(retDelta))}</span>` : "";
      ui.noteSlot.innerHTML = noteHtml;
      const links = getOfferLinks(o);
      ui.ctaGf.href = safeUrl(links.booking_url);
      ui.ctaSky.href = safeUrl(links.skyscanner_url);
      ui.ctaTrip.href = safeUrl(links.tripcom_url);

      if (highlightReturn) {
        shimmerOnce(ui.retRow);
        shimmerOnce(ui.totalNum);
      }
    }

    function renderFolioReturns(ev, pool) {
      const box = el("folio-returns");
      if (!box) return;
      if (!ev || !ev.o) {
        _lastReturnsKey = "";
        _lastSameDateAlts = [];
        box.innerHTML = `<div class="ret-head"><h2 class="ret-title">同日期與回程參考</h2></div><p class="ret-sub">請在左側點選航班以檢視同日期的航空選擇。</p>`;
        return;
      }
      const o = ev.o;
      if (o.has_return_options) {
        _lastSameDateAlts = [];
        const activeRet = getSelectedReturn(o);
        const nextKey = `${returnSelectionKey(o)}|${ev.price}`;
        if (nextKey === _lastReturnsKey) {
          box.querySelectorAll(".ret-option").forEach((btn) => {
            btn.setAttribute("aria-pressed", String(Boolean(activeRet && activeRet.id === btn.dataset.retId)));
          });
          return;
        }
        _lastReturnsKey = nextKey;
        box.innerHTML = `
          <div class="ret-head">
            <h2 class="ret-title">回程航班選項</h2>
            <span class="ret-route-tag">${esc(o.dest)}→${esc(o.origin)} ${esc(shortDate(o.return_date))}</span>
          </div>
          <p class="ret-sub">點選切換回程時段，上方總價即時試算</p>
          <div class="ret-list">
            ${o.return_options.map((opt) => {
              const slot = classifyReturnSlot(opt.depart_time);
              const isSel = activeRet && activeRet.id === opt.id;
              const delta = Number(opt.price_delta || 0);
              const total = ev.price + delta;
              const slotCls = slot.key === "red_eye" ? "is-redeye" : (slot.key === "late" ? "is-late-ret" : "");
              const deltaText = delta === 0 ? "基準票價 +$0" : (delta > 0 ? `加價 +${fmtDollar(delta)}` : `折抵 -${fmtDollar(Math.abs(delta))}`);
              const flightLabel = (opt.airline_name && opt.airline_name !== o.airline_name) ? `${opt.airline_name} ${opt.flight_no}` : opt.flight_no;
              return `
                <button class="ret-option" type="button" data-ret-id="${esc(opt.id)}" aria-pressed="${isSel}">
                  <div class="ret-opt-main">
                    <div class="ret-opt-time">${esc(opt.depart_time)} → ${esc(opt.arrival_time)}${opt.next_day ? " (+1)" : ""}</div>
                    <div class="ret-opt-meta">
                      <span>${esc(flightLabel)}</span>
                      <span>${esc(fmtDuration(opt.duration_minutes))}</span>
                      ${slot.label ? `<span class="slot-tag ${slotCls}">${esc(slot.label)}</span>` : ""}
                    </div>
                  </div>
                  <div class="ret-opt-price">
                    <span class="ret-opt-delta ${delta <= 0 ? "is-base" : ""}">${deltaText}</span>
                    <span class="ret-opt-total">${fmtDollar(total)}</span>
                  </div>
                </button>
              `;
            }).join("")}
          </div>
        `;
        return;
      }

      _lastReturnsKey = "";
      const sdKey = o._tm.sdKey;
      const sdBucket = (_cachedPoolMeta && _cachedPoolMeta.sameDateMap.get(sdKey)) || [];
      const sameDateAlts = sdBucket
        .filter((x) => x.o.row_key !== o.row_key)
        .sort((a, b) => a.price - b.price)
        .slice(0, 5);
      _lastSameDateAlts = sameDateAlts;

      box.innerHTML = `
        <div class="ret-head">
          <h2 class="ret-title">同日期其他航空比價</h2>
          <span class="ret-route-tag">${esc(o.origin)}↔${esc(o.dest)} ${esc(shortDate(o.depart_date))}</span>
        </div>
        <p class="ret-sub">${sameDateAlts.length ? "同組去回日期亦有收錄以下航空，點選可切換檢視；實際回程時刻請於上方比價連結挑選。" : "實際回程時刻與加價選項請於上方 Google Flights、Skyscanner 或 Trip.com 連結挑選。"}</p>
        ${sameDateAlts.length ? `
          <div class="ret-list">
            ${sameDateAlts.map((alt) => {
              const ao = alt.o;
              const slot = classifyDepSlot(ao.depart_time);
              const diff = alt.price - ev.price;
              const diffLabel = diff === 0 ? "同價" : (diff > 0 ? `+${fmtDollar(diff)}` : `-${fmtDollar(Math.abs(diff))}`);
              const early = isEarlyLanding(ao);
              return `
                <button class="ret-option" type="button" data-alt-deal="${esc(ao.row_key)}" aria-pressed="false">
                  <div class="ret-opt-main">
                    <div class="ret-opt-time">${esc(ao.airline_name)} · 去程 ${esc(ao.depart_time)}${ao.arrival_time && ao.arrival_time !== "--:--" ? `→${esc(ao.arrival_time)}` : ""}</div>
                    <div class="ret-opt-meta">
                      <span>${ao.carrier_type === "fsc" ? "傳統航空" : "廉價航空"}</span>
                      ${slot.label ? `<span class="slot-tag ${slot.key === "red_eye" ? "is-redeye" : ""}">${esc(slot.label)}</span>` : ""}
                      ${early ? `<span class="slot-tag is-early-land">${esc(ao.arrival_time)}抵達</span>` : ""}
                    </div>
                  </div>
                  <div class="ret-opt-price">
                    <span class="ret-opt-delta ${diff <= 0 ? "is-base" : ""}">${diffLabel}</span>
                    <span class="ret-opt-total">${fmtDollar(alt.price)}</span>
                  </div>
                </button>
              `;
            }).join("")}
          </div>
        ` : ""}
      `;
    }

    function showChartTooltip(node) {
      const svg = el("trend-svg");
      const tooltip = el("chart-tooltip");
      if (!svg || !tooltip || !node) return;
      const pt = node.dataset.s === "lcc" ? _chartLccPts[Number(node.dataset.i)] : _chartFscPts[Number(node.dataset.i)];
      if (!pt) return;
      if (_activeChartMarker && _activeChartMarker !== node) _activeChartMarker.classList.remove("is-active");
      _activeChartMarker = node;
      node.classList.add("is-active");
      const wasVisible = tooltip.classList.contains("visible");
      const o = pt.ev.o;
      tooltip.innerHTML = `<div>${esc(o.origin)} → ${esc(o.dest)} ${esc(o.airline_name)}</div><strong>${fmtDollar(pt.ev.price)}</strong><div>${esc(shortDate(o.depart_date))} - ${esc(shortDate(o.return_date))}</div>`;
      const sr = svg.parentElement.getBoundingClientRect();
      const er = node.getBoundingClientRect();
      const tipW = tooltip.offsetWidth || 180;
      const tipH = tooltip.offsetHeight || 64;
      let left = er.left - sr.left + 14;
      if (left + tipW + 8 > sr.width) left = er.left - sr.left - tipW - 14;
      left = Math.max(8, Math.min(Math.max(8, sr.width - tipW - 8), left));
      let top = er.top - sr.top - 10;
      if (top + tipH + 8 > sr.height) top = er.top - sr.top - tipH - 12;
      top = Math.max(8, Math.min(Math.max(8, sr.height - tipH - 8), top));
      tooltip.classList.toggle("is-sliding", wasVisible);
      tooltip.style.transform = `translate3d(${left.toFixed(0)}px, ${top.toFixed(0)}px, 0)`;
      if (!wasVisible) tooltip.classList.add("visible");
    }

    function hideChartTooltip() {
      if (_activeChartMarker) {
        _activeChartMarker.classList.remove("is-active");
        _activeChartMarker = null;
      }
      const tooltip = el("chart-tooltip");
      if (tooltip) {
        tooltip.classList.remove("visible");
        tooltip.classList.remove("is-sliding");
      }
    }

    function renderTrendChart(pool, dateKey) {
      const basePool = getDatePool(pool || getBasePool());
      const scoped = state.country ? basePool.filter((e) => e.o.dest_country === state.country) : basePool;
      const citySet = new Set();
      for (let i = 0; i < scoped.length; i++) {
        const c = scoped[i].o.dest_city_name;
        if (c) citySet.add(c);
      }
      const cities = Array.from(citySet);
      if (!cities.includes(state.chartCity) && cities.length) state.chartCity = cities[0];

      const dKey = dateKey !== undefined ? dateKey : `${state.months.join(",")}|${state.dateFrom}|${state.dateTo}`;
      const chartKey = `${_cachedPoolMeta ? _cachedPoolMeta.poolKey : ""}|${dKey}|${state.country}|${state.chartCity}`;
      if (chartKey === _lastChartRenderKey) return;
      _lastChartRenderKey = chartKey;

      const tabsEl = el("chart-city-tabs");
      if (tabsEl) {
        tabsEl.innerHTML = cities.map((c) => `<button class="e-chip" type="button" data-city="${esc(c)}" aria-pressed="${state.chartCity === c}">${esc(c)}</button>`).join("");
      }

      const svg = el("trend-svg");
      const summaryEl = el("chart-summary");
      const tooltip = el("chart-tooltip");
      if (!svg || !summaryEl || !tooltip) return;
      hideChartTooltip();

      const cityItems = scoped.filter((e) => e.o.dest_city_name === state.chartCity);
      if (!cityItems.length) {
        _chartLccPts = [];
        _chartFscPts = [];
        svg.innerHTML = "";
        summaryEl.textContent = (state.months.length || state.dateFrom || state.dateTo) ? "此日期區間暫無走勢資料" : "";
        return;
      }

      const byDate = new Map();
      for (let i = 0; i < cityItems.length; i++) {
        const ev = cityItems[i];
        const d = ev.o.depart_date;
        let rec = byDate.get(d);
        if (!rec) { rec = { lcc: null, fsc: null, isHoliday: false }; byDate.set(d, rec); }
        if (ev.o.trip_category === "holiday") rec.isHoliday = true;
        if (ev.o.carrier_type === "lcc" && (!rec.lcc || ev.price < rec.lcc.price)) rec.lcc = ev;
        else if (ev.o.carrier_type === "fsc" && (!rec.fsc || ev.price < rec.fsc.price)) rec.fsc = ev;
      }

      const dates = Array.from(byDate.keys()).sort();
      const lccPts = [], fscPts = [];
      let rawMinP = Infinity, rawMaxP = -Infinity;
      let minL = Infinity, minF = Infinity;
      for (let idx = 0; idx < dates.length; idx++) {
        const rec = byDate.get(dates[idx]);
        if (rec.lcc) {
          const p = rec.lcc.price;
          lccPts.push({ idx, ev: rec.lcc });
          if (p < rawMinP) rawMinP = p;
          if (p > rawMaxP) rawMaxP = p;
          if (p < minL) minL = p;
        }
        if (rec.fsc) {
          const p = rec.fsc.price;
          fscPts.push({ idx, ev: rec.fsc });
          if (p < rawMinP) rawMinP = p;
          if (p > rawMaxP) rawMaxP = p;
          if (p < minF) minF = p;
        }
      }
      _chartLccPts = lccPts;
      _chartFscPts = fscPts;

      if (!lccPts.length && !fscPts.length) {
        svg.innerHTML = "";
        summaryEl.textContent = "此條件暫無可繪製走勢資料";
        return;
      }

      const minP = Math.floor((rawMinP * 0.9) / 500) * 500;
      const maxP = Math.ceil((rawMaxP * 1.08) / 500) * 500;
      const rangeP = Math.max(1000, maxP - minP);
      const W = 980, H = 240, padL = 64, padR = 20, padT = 16, padB = 32;
      const plotW = W - padL - padR, plotH = H - padT - padB;
      const xOf = (idx) => dates.length === 1 ? padL + plotW / 2 : padL + (idx / (dates.length - 1)) * plotW;
      const yOf = (p) => padT + (1 - (p - minP) / rangeP) * plotH;

      const parts = [];
      for (let idx = 0; idx < dates.length; idx++) {
        if (byDate.get(dates[idx]).isHoliday) {
          const cx = xOf(idx), bw = Math.max(16, plotW / Math.max(dates.length, 12));
          parts.push(`<rect x="${(cx - bw / 2).toFixed(1)}" y="${padT}" width="${bw.toFixed(1)}" height="${plotH}" fill="var(--color-celadon-soft)"/>`);
        }
      }
      for (let i = 0; i <= 4; i++) {
        const val = Math.round(minP + (rangeP * i) / 4), y = yOf(val);
        parts.push(`<line x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}" stroke="var(--trend-grid)" stroke-width="1"/>`);
        parts.push(`<text x="${padL - 8}" y="${(y + 4).toFixed(1)}" text-anchor="end" font-size="11" fill="var(--trend-label)">$${_numFmt.format(val)}</text>`);
      }
      const step = Math.max(1, Math.ceil(dates.length / 9));
      for (let idx = 0; idx < dates.length; idx++) {
        if (idx % step === 0 || idx === dates.length - 1) {
          parts.push(`<text x="${xOf(idx).toFixed(1)}" y="${H - 8}" text-anchor="middle" font-size="11" fill="var(--trend-label)">${esc(dates[idx].slice(5))}</text>`);
        }
      }
      if (lccPts.length > 1) {
        const dPath = lccPts.map((p, i) => `${i === 0 ? "M" : "L"}${xOf(p.idx).toFixed(1)},${yOf(p.ev.price).toFixed(1)}`).join(" ");
        parts.push(`<path d="${dPath}" fill="none" stroke="var(--trend-lcc)" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>`);
      }
      if (fscPts.length > 1) {
        const fPath = fscPts.map((p, i) => `${i === 0 ? "M" : "L"}${xOf(p.idx).toFixed(1)},${yOf(p.ev.price).toFixed(1)}`).join(" ");
        parts.push(`<path d="${fPath}" fill="none" stroke="var(--trend-fsc)" stroke-width="2.2" stroke-dasharray="6 4" stroke-linecap="round"/>`);
      }
      const modeZh = state.includeBaggage ? "實付價" : "不含行李價";
      for (let i = 0; i < lccPts.length; i++) {
        const p = lccPts[i], o = p.ev.o;
        const aria = `${o.dest_city_name} ${shortDate(o.depart_date)} 至 ${shortDate(o.return_date)}，廉航 ${o.airline_name}，${modeZh} ${fmtDollar(p.ev.price)}`;
        parts.push(`<circle class="pt-marker" role="img" tabindex="0" aria-label="${esc(aria)}" data-s="lcc" data-i="${i}" cx="${xOf(p.idx).toFixed(1)}" cy="${yOf(p.ev.price).toFixed(1)}" r="4.5" fill="var(--trend-lcc)" stroke="var(--trend-dot-bg)" stroke-width="1.5" style="cursor:pointer;"/>`);
      }
      for (let i = 0; i < fscPts.length; i++) {
        const p = fscPts[i], o = p.ev.o;
        const cx = xOf(p.idx), cy = yOf(p.ev.price);
        const aria = `${o.dest_city_name} ${shortDate(o.depart_date)} 至 ${shortDate(o.return_date)}，傳航 ${o.airline_name}，${modeZh} ${fmtDollar(p.ev.price)}`;
        parts.push(`<rect class="pt-marker" role="img" tabindex="0" aria-label="${esc(aria)}" data-s="fsc" data-i="${i}" x="${(cx - 4).toFixed(1)}" y="${(cy - 4).toFixed(1)}" width="8" height="8" rx="1.5" fill="var(--trend-fsc)" stroke="var(--trend-dot-bg)" stroke-width="1.5" style="cursor:pointer;"/>`);
      }
      svg.innerHTML = parts.join("");

      summaryEl.innerHTML = `
        <span class="chart-legend">
          <span>${esc(state.chartCity)}最低：</span>
          <span class="legend-item"><i class="legend-dot is-lcc" aria-hidden="true"></i>廉航 ${Number.isFinite(minL) ? fmtDollar(minL) : "無"}</span>
          <span class="legend-item"><i class="legend-dot is-fsc" aria-hidden="true"></i>傳航 ${Number.isFinite(minF) ? fmtDollar(minF) : "無"}</span>
        </span>
      `;
    }

    function renderEmptyState(pool, contextCount) {
      const emptyEl = el("empty-state");
      if (!emptyEl) return;
      let msg = "";
      const actions = [];
      const hasExtraFilters = Boolean(
        state.months.length || state.dateFrom || state.dateTo ||
        state.country || state.city || state.holidayOpen || state.lowPtoOnly || state.longTripOnly ||
        state.search || state.airline || state.carrier || state.origin || state.tierFilter
      );
      if (OFFERS.length === 0) {
        msg = "本期掃描尚未收集到直飛航班資料，請稍後再查看最新報表。";
      } else if (pool.length === 0 && state.excludeRedEye) {
        msg = `目前開啟「排除紅眼航班」，已過濾全部 ${_numFmt.format(OFFERS.length)} 筆班次。`;
        actions.push({ action: "show-redeye", label: `顯示含紅眼班機（${_numFmt.format(OFFERS.length)} 筆）`, primary: true });
      } else if (state.starredOnly) {
        let starredInPool = 0;
        for (let i = 0; i < pool.length; i++) {
          if (starredSet.has(pool[i].o.deal_key)) starredInPool++;
        }
        if (starredInPool === 0) {
          msg = "目前尚未收藏符合條件的航班，點選任一航班左側的星號即可加入收藏比價。";
          actions.push({ action: "clear-starred", label: "返回航班清單", primary: true });
        } else {
          msg = `目前已收藏 ${_numFmt.format(starredInPool)} 筆航班，但與目前其他篩選條件沒有交集。`;
          actions.push({ action: "starred-all", label: `顯示全部收藏（${_numFmt.format(starredInPool)} 筆）`, primary: true });
          actions.push({ action: "clear-starred", label: "取消僅看收藏", primary: false });
        }
      } else if (state.viewMode === "deals" && contextCount > 0) {
        msg = `目前條件沒有達標特價，但仍有 ${_numFmt.format(contextCount)} 筆一般報價可供參考。`;
        actions.push({ action: "view-all", label: `查看 ${_numFmt.format(contextCount)} 筆一般報價`, primary: true });
        if (hasExtraFilters) actions.push({ action: "reset-all", label: "重設全部篩選", primary: false });
      } else if (state.viewMode === "inv" && contextCount > 0) {
        msg = `目前條件沒有「傳航比廉航便宜」的班次（同條件仍有 ${_numFmt.format(contextCount)} 筆航班）。`;
        actions.push({ action: "view-all", label: `查看全部 ${_numFmt.format(contextCount)} 筆航班`, primary: true });
        if (hasExtraFilters) actions.push({ action: "reset-all", label: "重設全部篩選", primary: false });
      } else {
        const labels = getActiveFilterItems().filter((it) => it.key !== "groupDates").map((it) => it.label);
        msg = labels.length ? `目前篩選條件（${labels.join("、")}）沒有符合的直飛航班。` : "目前條件沒有符合的直飛航班。";
        if (hasExtraFilters) actions.push({ action: "reset-all", label: "重設全部篩選", primary: true });
        else if (pool.length > 0) actions.push({ action: "reset-view-all", label: `查看全部 ${_numFmt.format(pool.length)} 筆航班`, primary: true });
      }

      emptyEl.innerHTML = `<p>${esc(msg)}</p>${actions.length ? `<div class="empty-actions">${actions.map((a) => `<button type="button" class="${a.primary ? "btn-primary" : "e-chip"}" data-empty-action="${esc(a.action)}">${esc(a.label)}</button>`).join("")}</div>` : ""}`;
    }

    function renderRowHtml(ev, isChild, groupKey, extraCount) {
      const o = ev.o;
      const slot = classifyDepSlot(o.depart_time);
      const earlyLand = isEarlyLanding(o);
      const isStarred = starredSet.has(o.deal_key);
      const expanded = expandedGroups.has(groupKey);
      const isGroupExpanded = !isChild && extraCount > 0 && expanded;
      const tierLabel = ev.tier === "S" ? "必搶 S" : (ev.tier === "A" ? "超值 A" : (ev.tier === "B" ? "達標 B" : "參考"));
      const sealCls = ev.tier === "S" ? "seal-s" : (ev.tier === "A" ? "seal-a" : "seal-b");
      const tierRowCls = ev.tier === "S" ? "is-tier-s" : "";
      const holShort = o.hol_short;
      const gInfo = parseGoogleNote(o.google_note);
      const gPill = gInfo ? `<span class="slot-tag ${gInfo.isHigh ? "is-redeye" : ""}">${esc(gInfo.badge)}</span>` : "";
      return `
        <article class="index-row ${tierRowCls} ${isChild ? "is-child" : ""} ${isGroupExpanded ? "is-group-expanded" : ""} ${focusedDealKey === o.row_key ? "is-focused" : ""}" data-deal="${esc(o.row_key)}"${!isChild && extraCount > 0 ? ` data-group-lead="${esc(groupKey)}"` : ""} tabindex="0">
          <div class="row-star">
            <button class="star-btn" type="button" data-star="${esc(o.deal_key)}" aria-pressed="${isStarred}" aria-label="收藏 ${esc(o.dest_city_name)} ${esc(o.airline_name)}">${starIcon()}</button>
          </div>
          <div class="row-route">
            <div class="row-title">
              ${isChild ? '<span class="child-branch" aria-hidden="true">↳</span>' : ""}<span>${esc(o.dest_city_name)}</span>
              <span class="${sealCls}">${tierLabel}</span>
              ${ev.isInv ? `<span class="seal-inv">傳航比廉航便宜</span>` : ""}
              ${gPill}
            </div>
            <div class="row-sub">
              <span>${esc(o.origin)}-${esc(o.dest)}</span>
              <span>${esc(o.airline_name)}</span>
              ${slot.label ? `<span class="slot-tag ${slot.key === "red_eye" ? "is-redeye" : ""}">${esc(slot.label)}${o.depart_time && o.depart_time !== "--:--" ? ` ${esc(o.depart_time)}` : ""}</span>` : ""}
              ${earlyLand ? `<span class="slot-tag is-early-land">${esc(o.arrival_time)}抵達</span>` : ""}
            </div>
          </div>
          <div class="row-date">
            <div class="row-title">
              <span>${esc(shortDate(o.depart_date))} 出發（${Number(o.total_days)}天）</span>
              ${!isChild && extraCount > 0 ? `<button class="expand-btn" type="button" data-group="${esc(groupKey)}" aria-expanded="${expanded}"><span data-expand-label>${expanded ? "收合日期" : `還有 ${extraCount} 個日期`}</span>${chevronIcon()}</button>` : ""}
            </div>
            <div class="row-sub">
              <span>請假 ${Number(o.pto_days)} 天</span>
              ${holShort && holShort !== "週末" && holShort !== "平日" ? `<span>${esc(holShort)}</span>` : ""}
              ${o.dest_holidays.length ? `<span>${esc(o.dest_holidays[0])}</span>` : ""}
              <span class="mobile-cue" aria-hidden="true">明細與選項 ›</span>
            </div>
          </div>
          <div class="row-price">
            <div class="row-price-num">${fmtDollar(ev.price)}</div>
            <div class="row-price-sub">${esc(formatPriceSub(ev))}</div>
          </div>
        </article>
      `;
    }

    function buildGroupTrayHtml(item, limit) {
      const slice = limit ? item.children.slice(0, limit) : item.children;
      const childHtml = slice.map((ch) => renderRowHtml(ch, true, item.groupKey, 0)).join("");
      const collapseFoot = `<button class="group-collapse-foot" type="button" data-group-collapse="${esc(item.groupKey)}">收合 ${esc(item.lead.o.dest_city_name)} 其他 ${item.children.length} 個日期 ▴</button>`;
      return `<div class="drawer-inner"><div class="group-children-tray">${childHtml}${collapseFoot}</div></div>`;
    }

    function scheduleRemainingGroupRows(wrapEl, item, token, delayMs, startOffset = GROUP_INITIAL_CHUNK) {
      let offset = startOffset;
      if (offset >= item.children.length) return;
      const appendNext = () => {
        if (_groupHydrateSeq.get(item.groupKey) !== token || !wrapEl.isConnected || !expandedGroups.has(item.groupKey)) return;
        const tray = wrapEl.querySelector(".group-children-tray");
        if (!tray) return;
        const foot = tray.querySelector(".group-collapse-foot");
        const end = Math.min(offset + GROUP_APPEND_CHUNK, item.children.length);
        let chunkHtml = "";
        for (let i = offset; i < end; i++) chunkHtml += renderRowHtml(item.children[i], true, item.groupKey, 0);
        const tpl = document.createElement("template");
        tpl.innerHTML = chunkHtml;
        tray.insertBefore(tpl.content, foot || null);
        offset = end;
        wrapEl.dataset.hydratedCount = String(offset);
        if (offset < item.children.length) requestAnimationFrame(appendNext);
      };
      if (delayMs > 0) {
        setTimeout(() => {
          if (_groupHydrateSeq.get(item.groupKey) === token && wrapEl.isConnected && expandedGroups.has(item.groupKey)) {
            requestAnimationFrame(appendNext);
          }
        }, delayMs);
      } else {
        requestAnimationFrame(appendNext);
      }
    }

    function renderAll(opts = {}) {
      ++_monthClickSeq;
      const { animateRows = true, focusRestore = null } = opts;
      const availOrigins = getAvailableOrigins();
      if (state.origin && !availOrigins.has(state.origin)) state.origin = "";
      const pool = getBasePool();
      const meta = _cachedPoolMeta;

      if (state.months.length) {
        const keptMonths = state.months.filter((ym) => meta.validMonths.has(ym));
        if (keptMonths.length !== state.months.length) setSelectedMonths(keptMonths);
      }
      if (state.country && (meta.validCountries.size <= 1 || !meta.validCountries.has(state.country))) state.country = "";
      if (state.city) {
        const allowedCities = state.country ? meta.citiesByCountry.get(state.country) : meta.citySet;
        if (!allowedCities || !allowedCities.has(state.city)) state.city = "";
      }

      const dateKey = `${state.months.join(",")}|${state.dateFrom}|${state.dateTo}`;
      syncGlobalControlsUi();
      updateStarCount();
      renderCountries(meta);
      renderAccordion(pool, dateKey);
      renderMonthChips(meta);
      if (chartOpen) renderTrendChart(pool, dateKey);

      const kw = state.search.trim().toLowerCase();
      const isGrouped = state.groupDates && !state.starredOnly;
      const filterGroupKey = `${meta.poolKey}|${dateKey}|${state.country}|${state.city}|${state.holidayOpen ? 1 : 0}|${state.holidayKeyword}|${state.lowPtoOnly ? 1 : 0}|${state.longTripOnly ? 1 : 0}|${state.starredOnly ? `1:${_starVersion}` : "0"}|${state.airline}|${state.carrier}|${state.tierFilter}|${kw}|${state.viewMode}|${isGrouped ? 1 : 0}`;
      const sortSig = `${state.sortKey}:${state.sortDir}`;

      const hasReturnOptions = (ev) => Boolean(ev && ev.o && ev.o.has_return_options);
      const retTieCompare = (a, b) => (Number(hasReturnOptions(b)) - Number(hasReturnOptions(a))) || cmpIso(a.o.depart_date, b.o.depart_date);
      const dir = state.sortDir === "asc" ? 1 : -1;
      const compareEv = (a, b) => {
        if (state.sortKey === "depart_date") return (cmpIso(a.o.depart_date, b.o.depart_date) * dir) || retTieCompare(a, b);
        if (state.sortKey === "pto_days") return (((a.o.pto_days - b.o.pto_days) || (a.price - b.price)) * dir) || retTieCompare(a, b);
        return (((a.price - b.price) || (a.o.pto_days - b.o.pto_days)) * dir) || retTieCompare(a, b);
      };

      let units = _cachedUnits;
      let filteredCount = _cachedFilteredCount;
      let sCnt = _cachedSCnt;
      let invCount = _cachedInvCount;
      let contextCount = _cachedContextCount;

      if (_cachedFilterGroupKey !== filterGroupKey) {
        invCount = 0;
        sCnt = 0;
        contextCount = 0;
        const filtered = [];
        for (let i = 0; i < pool.length; i++) {
          const ev = pool[i];
          if (!matchesContextFilters(ev, kw)) continue;
          contextCount++;
          if (ev.isInv) invCount++;
          const keep = state.viewMode === "inv" ? ev.isInv : (state.viewMode === "deals" ? ev.isValueDeal : true);
          if (keep) {
            filtered.push(ev);
            if (ev.tier === "S") sCnt++;
          }
        }
        filteredCount = filtered.length;
        units = [];
        if (isGrouped) {
          const map = new Map();
          for (let i = 0; i < filtered.length; i++) {
            const ev = filtered[i];
            const gKey = `${ev.o.origin}|${ev.o.dest}|${ev.o.airline_name}`;
            let arr = map.get(gKey);
            if (!arr) { arr = []; map.set(gKey, arr); }
            arr.push(ev);
          }
          map.forEach((items, gKey) => {
            if (items.length > 1) {
              items.sort((a, b) => (a.price - b.price) || (a.o.pto_days - b.o.pto_days) || retTieCompare(a, b));
            }
            units.push({ groupKey: gKey, lead: items[0], children: items.length > 1 ? items.slice(1) : [] });
          });
          units.sort((u1, u2) => compareEv(u1.lead, u2.lead));
        } else {
          filtered.sort(compareEv);
          units = filtered.map((ev) => ({ groupKey: ev.o.row_key, lead: ev, children: [] }));
        }
        _cachedFilterGroupKey = filterGroupKey;
        _cachedSortSig = sortSig;
        _cachedUnits = units;
        _cachedFilteredCount = filteredCount;
        _cachedSCnt = sCnt;
        _cachedInvCount = invCount;
        _cachedContextCount = contextCount;
      } else if (_cachedSortSig !== sortSig) {
        units.sort((u1, u2) => compareEv(u1.lead, u2.lead));
        _cachedSortSig = sortSig;
      }

      setText(el("inv-count"), String(invCount));

      const totalUnits = units.length;
      const totalPages = Math.max(1, Math.ceil(totalUnits / PAGE_SIZE));
      _lastTotalPages = totalPages;
      state.page = Math.min(state.page, totalPages);
      const start = (state.page - 1) * PAGE_SIZE;
      const pageItems = units.slice(start, start + PAGE_SIZE);

      renderActiveFilters();
      scheduleHashSync();

      setText(
        el("result-status"),
        isGrouped
          ? `顯示 ${_numFmt.format(totalUnits)} 組航線（共 ${_numFmt.format(filteredCount)} 筆航班，必搶 ${sCnt} 筆）`
          : `顯示 ${_numFmt.format(filteredCount)} 筆航班（必搶 ${sCnt} 筆）`
      );

      const listEl = el("index-list");
      const emptyEl = el("empty-state");
      const displayedByKey = new Map();
      const groupItemByKey = new Map();
      _displayedByKey = displayedByKey;
      _groupItemByKey = groupItemByKey;
      _lastRenderPool = pool;
      _groupHydrateSeq.clear();

      if (!pageItems.length) {
        listEl.innerHTML = "";
        emptyEl.classList.remove("hidden");
        renderEmptyState(pool, contextCount);
        activeOfferEv = null;
        _activeSetGroupExpanded = null;
        renderFolioPreview(null);
        renderFolioReturns(null, pool);
      } else {
        emptyEl.classList.add("hidden");
        if (emptyEl.firstChild) emptyEl.innerHTML = "";

        /* 先決定 focusedDealKey，renderRowHtml 一次輸出正確 is-focused，省去二次 querySelectorAll */
        const deferredExpandedItems = [];
        pageItems.forEach((item) => {
          displayedByKey.set(item.lead.o.row_key, item.lead);
          if (item.children.length > 0) {
            groupItemByKey.set(item.groupKey, item);
            item.children.forEach((ch) => { displayedByKey.set(ch.o.row_key, ch); });
          }
        });
        const activeEv = displayedByKey.get(focusedDealKey) || pageItems[0].lead;
        focusedDealKey = activeEv.o.row_key;
        activeOfferEv = activeEv;

        /* 折疊群組延遲渲染子列：未展開僅輸出含 inert 的空殼；大群組先渲染首屏子列再分批補齊 */
        listEl.innerHTML = pageItems.map((item) => {
          let html = renderRowHtml(item.lead, false, item.groupKey, item.children.length);
          if (item.children.length > 0) {
            const isExp = expandedGroups.has(item.groupKey);
            if (isExp) {
              const initLimit = item.children.length > GROUP_INITIAL_CHUNK ? GROUP_INITIAL_CHUNK : 0;
              const hydratedCnt = initLimit || item.children.length;
              if (initLimit) deferredExpandedItems.push(item);
              html += `<div class="group-children drawer-collapse is-open" data-group-wrap="${esc(item.groupKey)}" data-child-count="${item.children.length}" data-hydrated="1" data-hydrated-count="${hydratedCnt}">${buildGroupTrayHtml(item, initLimit)}</div>`;
            } else {
              html += `<div class="group-children drawer-collapse" inert data-group-wrap="${esc(item.groupKey)}" data-child-count="${item.children.length}" data-hydrated-count="0"><div class="drawer-inner"></div></div>`;
            }
          }
          return html;
        }).join("");

        if (deferredExpandedItems.length) {
          deferredExpandedItems.forEach((item) => {
            const wrapEl = listEl.querySelector(`.group-children[data-group-wrap="${CSS.escape(item.groupKey)}"]`);
            if (!wrapEl) return;
            const tok = ++_hydrateTokenSeq;
            _groupHydrateSeq.set(item.groupKey, tok);
            scheduleRemainingGroupRows(wrapEl, item, tok, 0, GROUP_INITIAL_CHUNK);
          });
        }

        if (animateRows && !prefersReducedMotion() && typeof listEl.animate === "function") {
          try {
            listEl.getAnimations().forEach((a) => a.cancel());
            listEl.animate([{ opacity: 0.78 }, { opacity: 1 }], { duration: 130, easing: "ease-out" });
          } catch (_) {}
        }

        renderFolioPreview(activeEv);
        renderFolioReturns(activeEv, pool);

        const setGroupExpanded = (gk, willOpen, fromFooter, triggerEl) => {
          if (willOpen) expandedGroups.add(gk); else expandedGroups.delete(gk);
          const tok = ++_hydrateTokenSeq;
          _groupHydrateSeq.set(gk, tok);

          let leadRow = null;
          let wrapEl = null;
          let expandBtn = null;
          if (triggerEl) {
            if (fromFooter) {
              wrapEl = triggerEl.closest(".group-children");
              leadRow = wrapEl && wrapEl.previousElementSibling && wrapEl.previousElementSibling.dataset.groupLead === gk ? wrapEl.previousElementSibling : null;
            } else {
              leadRow = triggerEl.closest(".index-row");
              wrapEl = leadRow && leadRow.nextElementSibling && leadRow.nextElementSibling.dataset.groupWrap === gk ? leadRow.nextElementSibling : null;
              expandBtn = triggerEl;
            }
          }
          if (!wrapEl) wrapEl = listEl.querySelector(`.group-children[data-group-wrap="${CSS.escape(gk)}"]`);
          if (!leadRow && wrapEl && wrapEl.previousElementSibling && wrapEl.previousElementSibling.dataset.groupLead === gk) leadRow = wrapEl.previousElementSibling;
          if (!leadRow) leadRow = listEl.querySelector(`[data-group-lead="${CSS.escape(gk)}"]`);
          if (!expandBtn && leadRow) expandBtn = leadRow.querySelector(".expand-btn");

          const needScrollLead = !willOpen && fromFooter && leadRow && leadRow.getBoundingClientRect().top < 16;
          let justHydrated = false;
          if (willOpen && wrapEl) {
            const item = groupItemByKey.get(gk);
            const hydratedCnt = Number(wrapEl.dataset.hydratedCount || 0);
            if (item && hydratedCnt === 0) {
              const initLimit = item.children.length > GROUP_INITIAL_CHUNK ? GROUP_INITIAL_CHUNK : 0;
              wrapEl.innerHTML = buildGroupTrayHtml(item, initLimit);
              wrapEl.dataset.hydrated = "1";
              wrapEl.dataset.hydratedCount = String(initLimit || item.children.length);
              justHydrated = true;
              if (initLimit) {
                scheduleRemainingGroupRows(wrapEl, item, tok, prefersReducedMotion() ? 0 : 290, initLimit);
              }
            } else if (item && hydratedCnt < item.children.length) {
              scheduleRemainingGroupRows(wrapEl, item, tok, prefersReducedMotion() ? 0 : 290, hydratedCnt);
            }
          }
          if (!willOpen && fromFooter && wrapEl && wrapEl.contains(document.activeElement) && expandBtn) {
            expandBtn.focus({ preventScroll: true });
          }
          if (leadRow) leadRow.classList.toggle("is-group-expanded", willOpen);
          if (expandBtn) {
            expandBtn.setAttribute("aria-expanded", String(willOpen));
            const count = wrapEl ? Number(wrapEl.dataset.childCount || 0) : 0;
            const lbl = expandBtn.querySelector("[data-expand-label]");
            if (lbl) lbl.textContent = willOpen ? "收合日期" : `還有 ${count} 個日期`;
          }
          if (wrapEl) {
            if (willOpen && justHydrated && !prefersReducedMotion()) {
              requestAnimationFrame(() => {
                if (_groupHydrateSeq.get(gk) === tok && expandedGroups.has(gk) && wrapEl.isConnected) {
                  setDrawerState(wrapEl, true);
                }
              });
            } else {
              setDrawerState(wrapEl, willOpen);
            }
          }
          renderActiveFilters();
          if (needScrollLead) {
            leadRow.scrollIntoView({ behavior: prefersReducedMotion() ? "auto" : "smooth", block: "nearest" });
          }
        };
        _activeSetGroupExpanded = setGroupExpanded;
      }

      el("pager").classList.toggle("hidden", !pageItems.length);
      setText(el("pager-info"), pageItems.length ? `第 ${state.page} / ${totalPages} 頁 (${totalUnits} ${isGrouped ? "組" : "筆"})` : "");
      el("prev-page").disabled = state.page <= 1;
      el("next-page").disabled = state.page >= totalPages;

      if (focusRestore && focusRestore.type === "star") {
        const stars = Array.from(listEl.querySelectorAll(".star-btn"));
        const target = stars.find((b) => b.dataset.star === focusRestore.key)
          || (stars.length ? stars[Math.min(Math.max(0, focusRestore.index), stars.length - 1)] : null)
          || (emptyEl && !emptyEl.classList.contains("hidden") ? emptyEl.querySelector("button") : null)
          || el("btn-starred-only");
        if (target && typeof target.focus === "function") target.focus({ preventScroll: true });
      }
    }

    function bindEvents() {
      const listEl = el("index-list");
      if (listEl) {
        const focusListRow = (row) => {
          const dk = row.dataset.deal;
          if (!dk) return;
          if (focusedDealKey !== dk) {
            const prevRow = listEl.querySelector(".index-row.is-focused");
            if (prevRow) prevRow.classList.remove("is-focused");
            focusedDealKey = dk;
            row.classList.add("is-focused");
            const found = _displayedByKey.get(dk);
            if (found) {
              activeOfferEv = found;
              renderFolioPreview(found);
              renderFolioReturns(found, _lastRenderPool);
            }
          }
          if (mobileMq.matches) openMobileSheet(row);
        };
        listEl.addEventListener("click", (e) => {
          const starBtn = e.target.closest(".star-btn");
          if (starBtn) {
            toggleStar(starBtn.dataset.star, starBtn);
            return;
          }
          const expandBtn = e.target.closest(".expand-btn");
          if (expandBtn && _activeSetGroupExpanded) {
            const gk = expandBtn.dataset.group;
            _activeSetGroupExpanded(gk, !expandedGroups.has(gk), false, expandBtn);
            return;
          }
          const footBtn = e.target.closest(".group-collapse-foot");
          if (footBtn && _activeSetGroupExpanded) {
            _activeSetGroupExpanded(footBtn.dataset.groupCollapse, false, true, footBtn);
            return;
          }
          if (e.target.closest("a, button")) return;
          const row = e.target.closest(".index-row");
          if (row) focusListRow(row);
        });
        listEl.addEventListener("keydown", (e) => {
          if (e.key !== "Enter" && e.key !== " ") return;
          if (!e.target.classList || !e.target.classList.contains("index-row")) return;
          e.preventDefault();
          focusListRow(e.target);
        });
      }

      const activeBarInner = el("active-filters-inner");
      if (activeBarInner) {
        activeBarInner.addEventListener("click", (e) => {
          const btn = e.target.closest("button[data-clear]");
          if (btn) handleClearFilterClick(btn, btn.dataset.clear || "");
        });
      }

      const returnsBox = el("folio-returns");
      if (returnsBox) {
        returnsBox.addEventListener("click", (e) => {
          const retBtn = e.target.closest("[data-ret-id]");
          if (retBtn && activeOfferEv && activeOfferEv.o) {
            const retId = retBtn.dataset.retId || "";
            selectedReturnByDeal.set(returnSelectionKey(activeOfferEv.o), retId);
            renderFolioPreview(activeOfferEv, { highlightReturn: true });
            renderFolioReturns(activeOfferEv, _lastRenderPool);
            return;
          }
          const altBtn = e.target.closest("[data-alt-deal]");
          if (altBtn) {
            const rk = altBtn.dataset.altDeal;
            const found = _lastSameDateAlts.find((x) => x.o.row_key === rk);
            if (!found) return;
            focusedDealKey = rk;
            activeOfferEv = found;
            const listNode = el("index-list");
            if (listNode) {
              const prevRow = listNode.querySelector(".index-row.is-focused");
              if (prevRow) prevRow.classList.remove("is-focused");
              const nextRow = listNode.querySelector(`.index-row[data-deal="${CSS.escape(rk)}"]`);
              if (nextRow) nextRow.classList.add("is-focused");
            }
            renderFolioPreview(found);
            renderFolioReturns(found, _lastRenderPool);
          }
        });
      }

      const emptyBox = el("empty-state");
      if (emptyBox) {
        emptyBox.addEventListener("click", (e) => {
          const btn = e.target.closest("[data-empty-action]");
          if (!btn) return;
          const act = btn.dataset.emptyAction;
          clearTimeout(_searchTimer);
          if (act === "show-redeye") state.excludeRedEye = false;
          else if (act === "view-all") state.viewMode = "all";
          else if (act === "clear-starred") state.starredOnly = false;
          else if (act === "starred-all") { resetStateToDefaults(false); expandedGroups.clear(); state.viewMode = "all"; state.starredOnly = true; }
          else if (act === "reset-view-all") { resetStateToDefaults(false); expandedGroups.clear(); state.viewMode = "all"; }
          else if (act === "reset-all") { resetStateToDefaults(false); expandedGroups.clear(); }
          state.page = 1;
          renderAll({ animateRows: true });
        });
      }

      const chartTabsEl = el("chart-city-tabs");
      if (chartTabsEl) {
        chartTabsEl.addEventListener("click", (e) => {
          const btn = e.target.closest("button[data-city]");
          if (!btn) return;
          state.chartCity = btn.dataset.city || "";
          renderTrendChart();
        });
      }

      const trendSvg = el("trend-svg");
      if (trendSvg) {
        const leaveMarker = (e) => {
          const m = e.target.closest(".pt-marker");
          if (!m) return;
          const nextM = e.relatedTarget && typeof e.relatedTarget.closest === "function"
            ? e.relatedTarget.closest(".pt-marker")
            : null;
          if (!nextM) hideChartTooltip();
        };
        trendSvg.addEventListener("mouseover", (e) => {
          const m = e.target.closest(".pt-marker");
          if (m) showChartTooltip(m);
        });
        trendSvg.addEventListener("mouseout", leaveMarker);
        trendSvg.addEventListener("focusin", (e) => {
          const m = e.target.closest(".pt-marker");
          if (m) showChartTooltip(m);
        });
        trendSvg.addEventListener("focusout", leaveMarker);
      }

      const skipLinkEl = document.querySelector(".skip-link");
      if (skipLinkEl) {
        skipLinkEl.addEventListener("click", (e) => {
          const target = el("flight-explorer");
          if (!target) return;
          e.preventDefault();
          target.focus({ preventScroll: true });
          scrollToExplorerTop();
        });
      }

      el("btn-baggage").addEventListener("click", () => { state.includeBaggage = !state.includeBaggage; state.page = 1; renderAll({ animateRows: false }); });
      el("btn-redeye").addEventListener("click", () => { state.excludeRedEye = !state.excludeRedEye; state.page = 1; renderAll({ animateRows: false }); });
      el("btn-theme").addEventListener("click", () => {
        const curr = document.documentElement.dataset.theme === "light" ? "light" : "dark";
        applyTheme(curr === "dark" ? "light" : "dark", true);
      });
      el("view-deals").addEventListener("click", () => { state.viewMode = "deals"; state.page = 1; renderAll({ animateRows: true }); });
      el("view-inv").addEventListener("click", () => { state.viewMode = "inv"; state.page = 1; renderAll({ animateRows: true }); });
      el("view-all").addEventListener("click", () => { state.viewMode = "all"; state.page = 1; renderAll({ animateRows: true }); });

      el("chip-hol").addEventListener("click", () => {
        state.holidayOpen = !state.holidayOpen;
        if (!state.holidayOpen) state.holidayKeyword = "";
        state.page = 1;
        renderAll({ animateRows: false });
      });
      document.querySelectorAll("#holiday-chips [data-lw]").forEach((btn) => {
        btn.addEventListener("click", () => { state.holidayKeyword = btn.dataset.lw || ""; state.page = 1; renderAll({ animateRows: false }); });
      });

      document.querySelectorAll("#origin-strip [data-origin]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const picked = btn.dataset.origin || "";
          state.origin = picked && state.origin === picked ? "" : picked;
          state.page = 1;
          renderAll({ animateRows: true });
        });
      });

      el("chip-low-pto").addEventListener("click", () => { state.lowPtoOnly = !state.lowPtoOnly; state.page = 1; renderAll({ animateRows: false }); });
      el("chip-long-trip").addEventListener("click", () => { state.longTripOnly = !state.longTripOnly; state.page = 1; renderAll({ animateRows: false }); });
      el("btn-starred-only").addEventListener("click", () => { state.starredOnly = !state.starredOnly; state.page = 1; renderAll({ animateRows: false }); });
      el("btn-group-dates").addEventListener("click", () => { state.groupDates = !state.groupDates; state.page = 1; renderAll({ animateRows: false }); });

      el("btn-toggle-chart").addEventListener("click", () => {
        chartOpen = !chartOpen;
        el("btn-toggle-chart").setAttribute("aria-expanded", String(chartOpen));
        setDrawerState(el("chart-drawer"), chartOpen);
        if (chartOpen) renderTrendChart();
        else hideChartTooltip();
      });
      el("btn-more-filters").addEventListener("click", () => {
        moreOpen = !moreOpen;
        el("btn-more-filters").setAttribute("aria-expanded", String(moreOpen));
        setDrawerState(el("more-filters-drawer"), moreOpen);
      });

      el("btn-share-link").addEventListener("click", () => {
        syncStateToHash();
        const hashStr = buildHashString();
        const shareUrl = `${location.href.split("#")[0]}${hashStr ? `#${hashStr}` : ""}`;
        const fallbackCopy = () => {
          try {
            const ta = document.createElement("textarea");
            ta.value = shareUrl; ta.setAttribute("readonly", "");
            ta.style.position = "fixed"; ta.style.opacity = "0";
            document.body.appendChild(ta); ta.select();
            const ok = document.execCommand("copy");
            document.body.removeChild(ta);
            notifyToast(ok ? "已複製目前篩選連結" : "已更新網址篩選參數");
          } catch (_) { notifyToast("已更新網址篩選參數"); }
        };
        if (window.isSecureContext && navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(shareUrl).then(() => notifyToast("已複製目前篩選連結")).catch(fallbackCopy);
        } else fallbackCopy();
      });

      el("btn-reset").addEventListener("click", () => {
        clearTimeout(_searchTimer);
        resetStateToDefaults(false);
        expandedGroups.clear();
        renderAll({ animateRows: true });
      });

      el("f-date-from").addEventListener("change", (e) => {
        const raw = e.target.value.trim();
        if (raw && !isValidIsoDate(raw)) { e.target.value = state.dateFrom; return; }
        state.dateFrom = raw;
        if (state.dateFrom || state.dateTo) setSelectedMonths([]);
        if (state.dateFrom && state.dateTo && state.dateFrom > state.dateTo) state.dateTo = state.dateFrom;
        state.page = 1;
        renderAll({ animateRows: false });
      });
      el("f-date-to").addEventListener("change", (e) => {
        const raw = e.target.value.trim();
        if (raw && !isValidIsoDate(raw)) { e.target.value = state.dateTo; return; }
        state.dateTo = raw;
        if (state.dateFrom || state.dateTo) setSelectedMonths([]);
        if (state.dateFrom && state.dateTo && state.dateTo < state.dateFrom) state.dateFrom = state.dateTo;
        state.page = 1;
        renderAll({ animateRows: false });
      });

      const searchEl = el("f-search");
      const commitSearch = () => {
        state.search = searchEl.value.trim();
        state.page = 1;
        renderAll({ animateRows: false });
      };
      searchEl.addEventListener("compositionstart", () => { _isComposing = true; });
      searchEl.addEventListener("compositionend", () => {
        _isComposing = false;
        clearTimeout(_searchTimer);
        commitSearch();
      });
      searchEl.addEventListener("input", () => {
        if (_isComposing) return;
        clearTimeout(_searchTimer);
        _searchTimer = setTimeout(commitSearch, 150);
      });
      el("f-airline").addEventListener("change", (e) => { state.airline = e.target.value; state.page = 1; renderAll({ animateRows: false }); });
      el("f-carrier").addEventListener("change", (e) => { state.carrier = e.target.value; state.page = 1; renderAll({ animateRows: false }); });
      el("f-origin").addEventListener("change", (e) => { state.origin = e.target.value; state.page = 1; renderAll({ animateRows: true }); });
      el("f-tier").addEventListener("change", (e) => { state.tierFilter = e.target.value; state.page = 1; renderAll({ animateRows: false }); });
      el("sort-select").addEventListener("change", (e) => {
        const [k, d] = e.target.value.split(":");
        state.sortKey = k || "price";
        state.sortDir = d || "asc";
        state.page = 1;
        renderAll({ animateRows: false });
      });

      el("prev-page").addEventListener("click", () => {
        if (state.page > 1) {
          state.page--;
          renderAll({ animateRows: true });
          scrollToExplorerTop();
          if (el("prev-page").disabled && el("flight-explorer")) el("flight-explorer").focus({ preventScroll: true });
        }
      });
      el("next-page").addEventListener("click", () => {
        if (state.page < _lastTotalPages) {
          state.page++;
          renderAll({ animateRows: true });
          scrollToExplorerTop();
          if (el("next-page").disabled && el("flight-explorer")) el("flight-explorer").focus({ preventScroll: true });
        }
      });

      el("back-top").addEventListener("click", () => {
        window.scrollTo({ top: 0, behavior: prefersReducedMotion() ? "auto" : "smooth" });
      });
      const backTopBtn = el("back-top");
      let backTopVisible = false;
      window.addEventListener("scroll", () => {
        const show = window.scrollY > 360;
        if (show !== backTopVisible) {
          backTopVisible = show;
          backTopBtn.classList.toggle("is-visible", show);
        }
      }, { passive: true });

      el("sheet-close").addEventListener("click", closeMobileSheet);
      el("sheet-backdrop").addEventListener("click", closeMobileSheet);
      const sheetBar = document.querySelector(".sheet-bar");
      if (sheetBar) {
        let touchStartX = null;
        let touchStartY = null;
        const resetSwipe = () => { touchStartX = null; touchStartY = null; };
        sheetBar.addEventListener("touchstart", (e) => {
          if (e.touches.length === 1) {
            touchStartX = e.touches[0].clientX;
            touchStartY = e.touches[0].clientY;
          } else {
            resetSwipe();
          }
        }, { passive: true });
        sheetBar.addEventListener("touchend", (e) => {
          if (touchStartY !== null && e.changedTouches.length === 1) {
            const dx = e.changedTouches[0].clientX - touchStartX;
            const dy = e.changedTouches[0].clientY - touchStartY;
            if (dy > 64 && dy > Math.abs(dx)) closeMobileSheet();
          }
          resetSwipe();
        }, { passive: true });
        sheetBar.addEventListener("touchcancel", resetSwipe, { passive: true });
      }

      if (mobileMq.addEventListener) mobileMq.addEventListener("change", syncMobileSheetState);
      else if (mobileMq.addListener) mobileMq.addListener(syncMobileSheetState);
      const onToolbarMqChange = () => {
        syncResponsiveToolbar();
        syncGlobalControlsUi();
      };
      if (mobileToolbarMq.addEventListener) mobileToolbarMq.addEventListener("change", onToolbarMqChange);
      else if (mobileToolbarMq.addListener) mobileToolbarMq.addListener(onToolbarMqChange);

      window.addEventListener("hashchange", () => {
        clearTimeout(_searchTimer);
        clearTimeout(_hashSyncTimer);
        if (mobileSheetOpen) closeMobileSheet();
        if (!readStateFromHash()) return;
        _suppressHashWrite = true;
        expandedGroups.clear();
        renderAll({ animateRows: false });
        _suppressHashWrite = false;
      });

      document.addEventListener("keydown", (e) => {
        if (e.isComposing || e.keyCode === 229) return;
        if (e.key === "Escape") {
          if (mobileSheetOpen) { closeMobileSheet(); return; }
          const tip = el("chart-tooltip");
          if (tip && tip.classList.contains("visible")) {
            hideChartTooltip();
            return;
          }
          if (chartOpen) {
            chartOpen = false;
            el("btn-toggle-chart").setAttribute("aria-expanded", "false");
            setDrawerState(el("chart-drawer"), false);
            el("btn-toggle-chart").focus({ preventScroll: true });
            return;
          }
          if (moreOpen) {
            moreOpen = false;
            el("btn-more-filters").setAttribute("aria-expanded", "false");
            setDrawerState(el("more-filters-drawer"), false);
            el("btn-more-filters").focus({ preventScroll: true });
            return;
          }
          if (state.holidayOpen && el("holiday-drawer")) {
            state.holidayOpen = false;
            state.holidayKeyword = "";
            state.page = 1;
            renderAll({ animateRows: false });
            el("chip-hol").focus({ preventScroll: true });
          }
          return;
        }
        if (e.key === "/" && !e.ctrlKey && !e.metaKey && !e.altKey) {
          if (mobileSheetOpen) return;
          const tag = document.activeElement && document.activeElement.tagName;
          if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || (document.activeElement && document.activeElement.isContentEditable)) return;
          const searchEl = el("f-search");
          if (!searchEl) return;
          e.preventDefault();
          if (!moreOpen) {
            moreOpen = true;
            el("btn-more-filters").setAttribute("aria-expanded", "true");
            setDrawerState(el("more-filters-drawer"), true);
          }
          searchEl.focus();
        }
      });
    }

    function boot() {
      if (_isBooted) return;
      _suppressHashWrite = true;
      applyTheme(document.documentElement.dataset.theme === "light" ? "light" : "dark", false);
      setDrawerState(el("holiday-drawer"), state.holidayOpen);
      setDrawerState(el("more-filters-drawer"), moreOpen);
      setDrawerState(el("chart-drawer"), chartOpen);
      setDrawerState(el("active-filters-bar"), false);
      syncMobileSheetState();
      syncResponsiveToolbar();
      readStateFromHash();
      bindEvents();
      renderStaleNotice();
      renderAll({ animateRows: false });
      _suppressHashWrite = false;
      _isBooted = true;
    }

    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", boot, { once: true });
    } else {
      boot();
    }
  })();
  </script>
</body>
</html>
"""
)

def _serialize_return_options(options: tuple[Any, ...] | list[Any]) -> list[dict[str, Any]]:
    """將 ReturnFlightOption 序列化為報表前端與 latest.json 共用的字典陣列。"""
    return [
        {
            "id": ro.id,
            "flight_no": ro.flight_no,
            "airline_name": ro.airline_name,
            "depart_time": ro.depart_time,
            "arrival_time": ro.arrival_time,
            "next_day": bool(ro.next_day),
            "duration_minutes": int(ro.duration_minutes),
            "price_delta": int(ro.price_delta),
            "is_base": bool(ro.is_base),
        }
        for ro in options
    ]


_CARRIER_TO_CODE: dict[str, int] = {"fsc": 0, "lcc": 1, "unknown": 2}
_TIER_TO_CODE: dict[str, int] = {"none": 0, "B": 1, "A": 2, "S": 3}


def _build_latest_json_payload(
    analysis: AnalysisResult,
    *,
    ts: datetime,
    currency: str,
    baggage_fee: int,
    exclude_redeye: bool,
    max_pto_days: int,
    redeye_start_hour: int = 0,
    redeye_end_hour: int = 6,
    url_cache: dict[str, str] | None = None,
    redeye_cache: dict[str, bool] | None = None,
) -> dict[str, Any]:
    """組裝供外部程式／AI 直接讀取的扁平結構化 latest.json 內容。"""
    u_cache = url_cache if url_cache is not None else {}
    r_cache = redeye_cache if redeye_cache is not None else {}
    offers: list[dict[str, Any]] = []
    for item in analysis.evaluated_offers:
        o = item.offer
        cal = item.calendar_info
        is_red_eye = r_cache.get(o.depart_time)
        if is_red_eye is None:
            is_red_eye = is_redeye_departure(o.depart_time, redeye_start_hour, redeye_end_hour)
            r_cache[o.depart_time] = is_red_eye
        safe_u = u_cache.get(o.booking_url)
        if safe_u is None:
            safe_u = _sanitize_url(o.booking_url)
            u_cache[o.booking_url] = safe_u
        tier_bare = item.tier_bare if item.tier_bare != "none" or not item.is_deal else item.tier

        signals: list[str] = []
        if item.is_historical_low_90d:
            signals.append("historical_low_90d")
        if item.is_p5_90d:
            signals.append("p5_90d")
        if item.is_single_day_plunge:
            signals.append("single_day_plunge")
        if item.is_google_62d_low:
            signals.append("google_62d_low")
        if item.is_google_fsc_breakthrough:
            signals.append("google_fsc_breakthrough")

        row: dict[str, Any] = {
            "origin": o.origin,
            "dest": o.dest,
            "city": o.dest_city_name,
            "country": o.dest_country,
            "depart_date": o.depart_date.isoformat(),
            "return_date": o.return_date.isoformat(),
            "days": cal.total_days,
            "trip_category": cal.trip_category,
            "holiday_label": cal.holiday_label,
            "pto_days": cal.pto_days,
            "airline": o.airline_name,
            "carrier_type": o.carrier_type,
            "depart_time": o.depart_time,
            "arrival_time": o.arrival_time,
            "duration_min": o.duration_minutes,
            "stops": o.stops,
            "price": o.price,
            "baggage_fee": item.baggage_fee_added,
            "effective_price": item.effective_price or o.price,
            "threshold_price": item.threshold_price,
            "tier": item.tier,
            "tier_bare": tier_bare,
            "is_deal": bool(item.is_deal),
            "is_red_eye": bool(is_red_eye),
            "booking_url": safe_u,
        }
        if cal.dest_holidays:
            row["dest_holidays"] = list(cal.dest_holidays)
        if signals:
            row["signals"] = signals
        if item.google_insight_note:
            row["google_insight"] = item.google_insight_note
        if o.return_options:
            row["return_options"] = _serialize_return_options(o.return_options)
        offers.append(row)

    return {
        "generated_at": iso_taipei(ts),
        "currency": currency,
        "baggage_fee_estimate": baggage_fee,
        "exclude_redeye": exclude_redeye,
        "max_pto_days": max_pto_days,
        "total_offers": len(offers),
        "offers": offers,
    }


def generate_reports(
    analysis: AnalysisResult,
    *,
    reports_dir: Path,
    long_weekends: list[LongWeekend],
    generated_at: datetime | None = None,
    config: AppConfig | None = None,
    lcc_baggage_estimate_twd: int | None = None,
    update_latest: bool = True,
) -> tuple[Path, Path]:
    """產出雙主題曜石溫炭單層毛玻璃（範本 A）輕量 HTML 報表（正規化 JSON、原子寫入、自動清理舊報表）與 Excel 相容 CSV。"""
    reports_dir.mkdir(parents=True, exist_ok=True)
    ts = generated_at or now_taipei()
    stamp = ts.strftime("%Y%m%d_%H%M%S")

    html_path = reports_dir / f"flight_report_{stamp}.html"
    csv_path = reports_dir / f"flight_report_{stamp}.csv"
    latest_html = reports_dir / "latest.html"
    latest_csv = reports_dir / "latest.csv"
    latest_json = reports_dir / "latest.json"

    baggage_fee = (
        lcc_baggage_estimate_twd
        if lcc_baggage_estimate_twd is not None
        else (config.general.lcc_baggage_estimate_twd if config else 2200)
    )
    exclude_redeye = config.general.exclude_redeye if config else True
    redeye_start_hour = config.general.redeye_start_hour if config else 0
    redeye_end_hour = config.general.redeye_end_hour if config else 6
    max_pto_days = config.general.max_pto_days if config else 3
    keep_count = config.paths.reports_keep_count if config else 14

    airlines = sorted({e.offer.airline_name for e in analysis.evaluated_offers})

    threshold_rows: list[dict[str, Any]] = []
    if config is not None:
        for d in config.destinations:
            threshold_rows.append(
                {
                    "code": d.code,
                    "name": d.name,
                    "lcc_weekday": d.get_threshold("lcc", "weekday"),
                    "lcc_weekend": d.get_threshold("lcc", "weekend"),
                    "lcc_holiday": d.get_threshold("lcc", "holiday"),
                    "fsc_weekday": d.get_threshold("fsc", "weekday"),
                    "fsc_weekend": d.get_threshold("fsc", "weekend"),
                    "fsc_holiday": d.get_threshold("fsc", "holiday"),
                }
            )

    # 正規化雙表＋字典壓縮：大幅減少重複 URL、Google 註解與枚舉字串，讓報表體積與解析時間最小化
    trip_index: dict[tuple[str, str, str, str, str], int] = {}
    trips_table: list[list[Any]] = []
    airline_index: dict[str, int] = {}
    airlines_table: list[str] = []
    gnote_index: dict[str, int] = {}
    gnotes_table: list[str] = []
    url_cache: dict[str, str] = {}
    tfs_cache: dict[str, str] = {}
    redeye_cache: dict[str, bool] = {}
    slot_label_cache: dict[str, str] = {}

    def _get_airline_idx(name: str) -> int:
        if not name:
            return -1
        idx = airline_index.get(name)
        if idx is None:
            idx = len(airlines_table)
            airline_index[name] = idx
            airlines_table.append(name)
        return idx

    def _get_gnote_idx(note: str) -> int:
        if not note:
            return -1
        idx = gnote_index.get(note)
        if idx is None:
            idx = len(gnotes_table)
            gnote_index[note] = idx
            gnotes_table.append(note)
        return idx

    def _get_tfs(url: str) -> str:
        tok = tfs_cache.get(url)
        if tok is None:
            tok = _extract_google_tfs_or_url(url)
            tfs_cache[url] = tok
        return tok

    compact_offers: list[list[Any]] = []
    for item in analysis.evaluated_offers:
        o = item.offer
        cal = item.calendar_info
        dep_iso = o.depart_date.isoformat()
        ret_iso = o.return_date.isoformat()
        t_key = (o.origin, o.dest, o.dest_city_name, dep_iso, ret_iso)
        t_idx = trip_index.get(t_key)
        if t_idx is None:
            t_idx = len(trips_table)
            trip_index[t_key] = t_idx
            trips_table.append(
                [
                    o.origin,
                    o.dest,
                    o.dest_city_name,
                    dep_iso,
                    ret_iso,
                    cal.total_days,
                    cal.trip_category,
                    cal.holiday_label,
                    cal.pto_days,
                    list(cal.dest_holidays),
                    _get_tfs(o.booking_url),
                    o.dest_country,
                ]
            )
        elif trips_table[t_idx][10] == "#" and o.booking_url:
            cand_tfs = _get_tfs(o.booking_url)
            if cand_tfs != "#":
                trips_table[t_idx][10] = cand_tfs

        a_idx = _get_airline_idx(o.airline_name)
        is_red_eye = redeye_cache.get(o.depart_time)
        if is_red_eye is None:
            is_red_eye = is_redeye_departure(o.depart_time, redeye_start_hour, redeye_end_hour)
            redeye_cache[o.depart_time] = is_red_eye

        flags = 0
        if item.is_deal:
            flags |= 1
        if item.is_below_threshold:
            flags |= 2
        if is_red_eye:
            flags |= 4
        if item.is_historical_low_90d:
            flags |= 8
        if o.stops == 0:
            flags |= 64

        ref_bare = item.bare_ref_price or o.price
        ref_bag = item.market_ref_price or item.effective_price or o.price
        tier_bag = item.tier
        tier_bare = item.tier_bare if item.tier_bare != "none" or not item.is_deal else item.tier

        row_compact: list[Any] = [
            t_idx,
            a_idx,
            _CARRIER_TO_CODE.get(o.carrier_type, o.carrier_type),
            o.depart_time,
            o.arrival_time,
            o.duration_minutes,
            o.price,
            item.baggage_fee_added,
            ref_bare,
            ref_bag,
            item.fsc_inversion_bare_diff,
            item.fsc_inversion_diff,
            -1,
            _TIER_TO_CODE.get(tier_bag, tier_bag),
            _TIER_TO_CODE.get(tier_bare, tier_bare),
            item.single_day_drop_twd,
            flags,
            _get_gnote_idx(item.google_insight_note),
        ]
        if o.return_options:
            row_compact.append(_serialize_return_options(o.return_options))
        compact_offers.append(row_compact)

    payload = {
        "trips": trips_table,
        "airlines": airlines_table,
        "gnotes": gnotes_table,
        "offers": compact_offers,
        "city_photos": CITY_PHOTOS,
        "hero_photo_url": _sanitize_url(HERO_PHOTO_URL),
        "baggage_fee": baggage_fee,
        "exclude_redeye": exclude_redeye,
        "max_pto_days": max_pto_days,
        "generated_at_iso": iso_taipei(ts),
    }

    rendered = _HTML_TEMPLATE.render(
        generated_at=ts.strftime("%Y-%m-%d %H:%M"),
        long_weekends=long_weekends,
        threshold_rows=threshold_rows,
        lcc_baggage_estimate_twd=baggage_fee,
        exclude_redeye=exclude_redeye,
        max_pto_days=max_pto_days,
        airlines=airlines,
        history_days=analysis.history_days_accumulated,
        total_snapshots=analysis.total_snapshots_in_db,
        payload_json=_safe_json_for_script(payload),
    )
    _atomic_write_text(html_path, rendered, encoding="utf-8")
    if update_latest:
        _atomic_write_text(latest_html, rendered, encoding="utf-8")
        json_payload = _build_latest_json_payload(
            analysis,
            ts=ts,
            currency=config.general.currency if config else "TWD",
            baggage_fee=baggage_fee,
            exclude_redeye=exclude_redeye,
            max_pto_days=max_pto_days,
            redeye_start_hour=redeye_start_hour,
            redeye_end_hour=redeye_end_hour,
            url_cache=url_cache,
            redeye_cache=redeye_cache,
        )
        _atomic_write_text(
            latest_json,
            json.dumps(json_payload, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )

    csv_lines: list[list[Any]] = [
        [
            "是否達標特價",
            "出發機場",
            "目的地機場",
            "目的地城市",
            "航空公司",
            "航空代碼",
            "航空類型",
            "出發日期",
            "回程日期",
            "總天數",
            "假期分類",
            "假期標籤",
            "需請假天數",
            "去程起飛",
            "去程抵達",
            "時段分類",
            "飛行分鐘",
            "含稅來回價(TWD)",
            "含行李實付價(TWD)",
            "門檻價(TWD)",
            "低於門檻(TWD)",
            "近30天均價",
            "目的地當地假日",
            "訂票連結",
        ]
    ]
    for item in analysis.evaluated_offers:
        dep_t = item.offer.depart_time
        slot_label = slot_label_cache.get(dep_t)
        if slot_label is None:
            _, slot_label, _ = classify_departure_slot(dep_t)
            slot_label_cache[dep_t] = slot_label
        safe_u = url_cache.get(item.offer.booking_url)
        if safe_u is None:
            safe_u = _sanitize_url(item.offer.booking_url)
            url_cache[item.offer.booking_url] = safe_u
        csv_lines.append(
            [
                _sanitize_csv_cell(v)
                for v in (
                    "是" if item.is_deal else "否",
                    item.offer.origin,
                    item.offer.dest,
                    item.offer.dest_city_name,
                    item.offer.airline_name,
                    item.offer.airline_code,
                    item.carrier_type_zh,
                    item.offer.depart_date.isoformat(),
                    item.offer.return_date.isoformat(),
                    item.calendar_info.total_days,
                    item.calendar_info.trip_category_zh,
                    item.calendar_info.holiday_label,
                    item.calendar_info.pto_days,
                    dep_t,
                    item.offer.arrival_time,
                    slot_label,
                    item.offer.duration_minutes,
                    item.offer.price,
                    item.effective_price or item.offer.price,
                    item.threshold_price,
                    item.savings_vs_threshold,
                    round(item.avg_price_30d) if item.avg_price_30d else "",
                    "、".join(item.calendar_info.dest_holidays),
                    safe_u,
                )
            ]
        )

    csv_buf = io.StringIO()
    writer = csv.writer(csv_buf)
    writer.writerows(csv_lines)
    csv_text = csv_buf.getvalue()
    _atomic_write_text(csv_path, csv_text, encoding="utf-8-sig")
    if update_latest:
        _atomic_write_text(latest_csv, csv_text, encoding="utf-8-sig")

    _prune_old_reports(reports_dir, keep_count=keep_count)
    return html_path, csv_path
