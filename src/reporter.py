"""產出 Hallmark Dusk 暮色攝影沉浸風格互動式 HTML 報表（滿版黃昏攝影、煙燻玻璃神票面板、7 城市電影感攝影卡、骨白高可讀航班清單）與 Excel 相容 CSV。"""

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
from src.clock import now_taipei, parse_time_hour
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
    if parsed.netloc == "www.google.com" and parsed.path == "/travel/flights":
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
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta name="referrer" content="no-referrer" />
  <meta name="description" content="台北松山與桃園直飛日韓未來三個月特價機票看板，自動整合含行李實付價、連假請假天數與傳航倒贏廉航偵測。" />
  <title>台北飛日韓特價機票</title>
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link rel="preconnect" href="https://cdn.jsdelivr.net" crossorigin />
  <link href="https://fonts.googleapis.com/css2?family=Wix+Madefor+Display:wght@500;600;700&display=swap" rel="stylesheet" />
  <script src="https://cdn.jsdelivr.net/npm/gsap@3.12.7/dist/gsap.min.js" defer></script>
  <script src="https://cdn.jsdelivr.net/npm/gsap@3.12.7/dist/ScrollTrigger.min.js" defer></script>
  <style>
/* Hallmark · shape: app screen · genre: modern-minimal · theme: Dusk (by request) · redesign: full
 * nav: embedded hero controls over golden-hour street photograph · signature: smoked-glass top-3 fare panel and 7-city atmospheric photo strip above bone-well ledger · states: full, empty, filtered · dusk: shore/periwinkle-apricot/glass
 * axes: dark/grotesk-sans/cool · posture: committed · contrast: pass · v2.0.0 */
/* Hallmark · pre-emit critique: P5 H5 E5 S5 R5 V5 · weakest: E, tuned smoked-glass scrim and bone-well contrast so dense flight figures remain effortless to scan */

:root {
  color-scheme: dark;
  --space-2xs: 4px; --space-xs: 8px; --space-sm: 12px; --space-md: 16px;
  --space-lg: 24px; --space-xl: 36px; --space-2xl: 48px;
  --text-xs: 0.75rem; --text-sm: 0.875rem; --text-md: 0.95rem;
  --text-lg: 1.15rem; --text-xl: 1.44rem; --text-2xl: 1.9rem; --text-3xl: 2.35rem;
  --dur-micro: 140ms; --dur-short: 240ms;
  --container: 1240px; --gutter: 28px;
  --z-base: 1; --z-content: 2; --z-tooltip: 600;

  --color-paper: oklch(17.5% 0.014 268);
  --color-paper-2: oklch(21.5% 0.016 268);
  --color-paper-3: oklch(25.5% 0.017 268);
  --color-ink: oklch(96% 0.006 75);
  --color-ink-2: oklch(84% 0.010 262);
  --color-muted: oklch(71% 0.015 262);
  --color-rule: oklch(31% 0.016 266);

  --color-accent: oklch(78% 0.10 274);
  --color-accent-hi: oklch(85% 0.085 274);
  --color-accent-ink: oklch(18% 0.032 274);
  --color-accent-2: oklch(83% 0.10 62);
  --color-focus: oklch(82% 0.10 62);

  --color-well: oklch(96.5% 0.007 75);
  --color-well-hover: oklch(93.8% 0.009 75);
  --color-well-card: oklch(99% 0.004 75);
  --color-well-ink: oklch(20% 0.016 268);
  --color-well-ink-2: oklch(34% 0.015 266);
  --color-well-muted: oklch(46% 0.015 265);
  --color-well-rule: oklch(87% 0.010 75);
  --color-well-link: oklch(42% 0.13 274);
  --color-well-hol: oklch(83% 0.10 62 / 0.25);

  --glass: oklch(17% 0.018 268 / 0.72);
  --glass-row: oklch(100% 0 0 / 0.06);
  --glass-border: oklch(100% 0 0 / 0.14);
  --glass-border-soft: oklch(100% 0 0 / 0.08);
  --glass-btn-bg: oklch(17% 0.018 268 / 0.56);
  --glass-btn-border: oklch(100% 0 0 / 0.28);
  --hero-scrim-top: oklch(14% 0.016 268 / 0.52);
  --hero-scrim-mid: oklch(17.5% 0.014 268 / 0.84);
  --card-scrim-end: oklch(12% 0.016 268 / 0.90);
  --shadow-glass: 0 32px 64px -28px oklch(6% 0.02 268 / 0.85);

  --radius-card: 18px;
  --radius-inner: 12px;
  --radius-sm: 8px;
  --radius-pill: 999px;
  --font-display: "Wix Madefor Display", "Noto Sans TC", "Microsoft JhengHei", system-ui, sans-serif;
  --font-body: "Wix Madefor Display", "Noto Sans TC", "Microsoft JhengHei", system-ui, sans-serif;
}

*, *::before, *::after { box-sizing: border-box; }
html, body { overflow-x: clip; }
html { scrollbar-color: var(--color-muted) var(--color-paper); }
body {
  margin: 0;
  background: var(--color-paper);
  color: var(--color-ink);
  font-family: var(--font-body);
  font-size: var(--text-md);
  line-height: 1.55;
  font-variant-numeric: tabular-nums;
  caret-color: var(--color-accent-2);
  -webkit-font-smoothing: antialiased;
}
::selection { background: var(--color-accent-2); color: var(--color-accent-ink); }
:focus-visible { outline: 2px solid var(--color-focus); outline-offset: 2px; }
a { color: inherit; text-underline-offset: 0.18em; }
button, input, select { font: inherit; color: inherit; }
button, a, select, summary { cursor: pointer; -webkit-tap-highlight-color: transparent; }
h1, h2, h3 {
  margin: 0;
  font-family: var(--font-display);
  font-weight: 600;
  line-height: 1.12;
  letter-spacing: -0.02em;
  overflow-wrap: break-word;
  min-width: 0;
  text-wrap: balance;
}
p { margin: 0; }
svg { display: block; }
[hidden], .hidden { display: none !important; }

.wrap {
  width: 100%;
  max-width: var(--container);
  margin-inline: auto;
  padding-inline: var(--gutter);
}

/* Top Scroll Progress Hairline */
.scroll-progress {
  position: fixed;
  top: 0;
  left: 0;
  width: 100%;
  height: 2px;
  z-index: 900;
  pointer-events: none;
  background: linear-gradient(90deg, var(--color-accent-2) 0%, var(--color-accent) 62%, var(--color-accent-hi) 100%);
  transform-origin: left center;
  transform: scaleX(0);
  will-change: transform;
}

/* Full-Bleed Golden Hour Hero */
.dusk-hero {
  position: relative;
  overflow: hidden;
  background: var(--color-paper);
  padding-block: var(--space-2xl) var(--space-xl);
}
.hero-backdrop,
.hero-backdrop-alt {
  position: absolute;
  inset: -8% 0;
  background-size: cover;
  background-position: center 40%;
  pointer-events: none;
  z-index: 0;
  will-change: transform;
}
.hero-backdrop {
  background-image: url("{{ hero_photo_url }}");
}
.hero-backdrop-alt {
  opacity: 0;
  visibility: hidden;
}
.hero-scrim {
  position: absolute;
  inset: 0;
  pointer-events: none;
  z-index: 1;
  background:
    radial-gradient(ellipse 75% 65% at 78% 35%, oklch(20% 0.03 274 / 0.16), transparent 72%),
    linear-gradient(180deg, var(--hero-scrim-top) 0%, var(--hero-scrim-mid) 68%, var(--color-paper) 100%);
}
.dusk-hero > .wrap {
  position: relative;
  z-index: 2;
}
.hero-split {
  display: grid;
  grid-template-columns: minmax(0, 0.92fr) minmax(0, 1.28fr);
  gap: var(--space-xl);
  align-items: center;
}
.hero-title {
  font-size: clamp(1.9rem, 3.1vw, var(--text-3xl));
  color: var(--color-ink);
}
.hero-sub {
  margin-top: var(--space-sm);
  color: var(--color-ink-2);
  font-size: var(--text-sm);
  max-width: 42ch;
}
.hero-meta {
  margin-top: var(--space-xs);
  font-size: var(--text-xs);
  color: var(--color-muted);
}
.hero-controls {
  margin-top: var(--space-lg);
  display: flex;
  gap: var(--space-xs);
  flex-wrap: wrap;
}
.glass-toggle {
  padding: var(--space-xs) var(--space-md);
  min-height: 36px;
  border-radius: var(--radius-pill);
  border: 1px solid var(--glass-btn-border);
  background: var(--glass-btn-bg);
  backdrop-filter: blur(12px);
  -webkit-backdrop-filter: blur(12px);
  color: var(--color-ink);
  font-size: var(--text-xs);
  font-weight: 600;
  white-space: nowrap;
  transition: background-color var(--dur-micro) ease, border-color var(--dur-micro) ease;
}
.glass-toggle:hover { border-color: var(--color-ink); }
.glass-toggle:active { transform: translateY(1px); }
.glass-toggle[aria-pressed="true"] {
  border-color: var(--color-accent-2);
  color: var(--color-accent-2);
}

/* Smoked Glass Top-3 Panel */
.glass-panel {
  position: relative;
  overflow: hidden;
  background: var(--glass);
  backdrop-filter: blur(22px);
  -webkit-backdrop-filter: blur(22px);
  border-radius: var(--radius-card);
  padding: var(--space-md) var(--space-lg);
  border: 1px solid var(--glass-border);
  box-shadow: var(--shadow-glass);
  display: flex;
  flex-direction: column;
  gap: var(--space-sm);
  color: var(--color-ink);
}
.glass-spotlight {
  position: absolute;
  top: 0;
  left: 0;
  width: 360px;
  height: 360px;
  margin-left: -180px;
  margin-top: -180px;
  border-radius: 50%;
  pointer-events: none;
  z-index: 0;
  opacity: 0;
  background: radial-gradient(circle, oklch(85% 0.09 62 / 0.14) 0%, oklch(78% 0.10 274 / 0.06) 44%, transparent 72%);
  will-change: transform, opacity;
}
.glass-head,
.hero-grid {
  position: relative;
  z-index: 1;
}
.glass-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--space-sm);
  padding-bottom: var(--space-xs);
  border-bottom: 1px solid var(--glass-border-soft);
  font-size: var(--text-xs);
  color: var(--color-muted);
}
.hero-grid {
  display: flex;
  flex-direction: column;
  gap: var(--space-xs);
}
.glass-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto auto;
  gap: var(--space-md);
  align-items: center;
  padding: var(--space-sm) var(--space-md);
  border-radius: var(--radius-inner);
  background: var(--glass-row);
  border: 1px solid var(--glass-border-soft);
  transition: background-color 220ms ease, border-color 220ms ease;
}
.glass-row:hover {
  background: oklch(100% 0 0 / 0.095);
  border-color: oklch(100% 0 0 / 0.22);
}
.gr-tag {
  font-size: var(--text-xs);
  color: var(--color-accent-2);
  font-weight: 600;
}
.gr-route {
  margin-top: var(--space-2xs);
  font-size: var(--text-md);
  font-weight: 600;
  color: var(--color-ink);
}
.gr-sub {
  font-size: var(--text-xs);
  color: var(--color-muted);
}
.gr-price-box { text-align: right; }
.gr-price {
  font-size: var(--text-xl);
  font-weight: 700;
  color: var(--color-accent-2);
  line-height: 1.05;
  font-variant-numeric: tabular-nums;
}
.gr-save {
  margin-top: var(--space-2xs);
  font-size: var(--text-xs);
  color: var(--color-ink-2);
}
.gr-actions {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: var(--space-2xs);
}
.gr-compare {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: var(--space-xs);
  flex-wrap: nowrap;
}
.gr-sub-link {
  font-size: var(--text-xs);
  color: var(--color-ink-2);
  text-decoration: none;
  white-space: nowrap;
  transition: color var(--dur-micro) ease;
}
.gr-sub-link:hover { color: var(--color-accent-2); text-decoration: underline; }
.gr-sub-link:active { transform: translateY(1px); }

/* Single Filled Primary Button Recipe (Periwinkle) */
.btn-primary {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: var(--space-xs) var(--space-md);
  min-height: 36px;
  border-radius: var(--radius-pill);
  border: 1px solid var(--color-accent);
  background: var(--color-accent);
  color: var(--color-accent-ink);
  text-decoration: none;
  font-size: var(--text-xs);
  font-weight: 700;
  white-space: nowrap;
  box-shadow: 0 6px 18px -10px oklch(78% 0.10 274 / 0.55);
  transition: background-color var(--dur-micro) ease, border-color var(--dur-micro) ease, box-shadow 220ms ease;
}
.btn-primary:hover {
  background: var(--color-accent-hi);
  border-color: var(--color-accent-hi);
  box-shadow: 0 10px 24px -8px oklch(85% 0.085 274 / 0.65);
}
.btn-primary:active { transform: translateY(1px); }

.btn-glass-outline {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: var(--space-xs) var(--space-md);
  min-height: 36px;
  border-radius: var(--radius-pill);
  border: 1px solid var(--glass-btn-border);
  background: transparent;
  color: var(--color-ink);
  text-decoration: none;
  font-size: var(--text-xs);
  font-weight: 600;
  white-space: nowrap;
  transition: border-color var(--dur-micro) ease, color var(--dur-micro) ease;
}
.btn-glass-outline:hover { border-color: var(--color-accent-2); color: var(--color-accent-2); }
.btn-glass-outline:active { transform: translateY(1px); }

/* 7-City Atmospheric Photo Strip */
.cities-band {
  padding-block: var(--space-md) var(--space-xl);
}
.band-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--space-sm);
  margin-bottom: var(--space-sm);
  flex-wrap: wrap;
}
.band-title {
  font-size: var(--text-lg);
  color: var(--color-ink);
}
.band-note {
  font-size: var(--text-xs);
  color: var(--color-muted);
}
.city-strip {
  display: grid;
  grid-template-columns: repeat(7, minmax(0, 1fr));
  gap: var(--space-sm);
}
.dc-card {
  position: relative;
  overflow: hidden;
  border-radius: var(--radius-inner);
  border: 1px solid var(--color-rule);
  aspect-ratio: 4 / 5;
  padding: var(--space-sm);
  text-align: left;
  color: var(--color-ink);
  background: var(--color-paper-2);
  display: flex;
  flex-direction: column;
  justify-content: flex-end;
  transition: border-color 220ms ease, box-shadow 260ms ease;
}
.dc-card img {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: cover;
  filter: brightness(0.66) saturate(0.96);
  pointer-events: none;
}
.dc-card::before {
  content: "";
  position: absolute;
  inset: 0;
  z-index: 1;
  background: oklch(12% 0.016 268 / 0.36);
  opacity: 0;
  pointer-events: none;
  transition: opacity 220ms ease;
}
.dc-glare {
  display: none;
  position: absolute;
  top: 0;
  left: 0;
  width: 220px;
  height: 220px;
  margin-left: -110px;
  margin-top: -110px;
  border-radius: 50%;
  pointer-events: none;
  z-index: 1;
  opacity: 0;
  background: radial-gradient(circle, oklch(98% 0.03 75 / 0.24) 0%, transparent 68%);
  will-change: transform, opacity;
}
@media (hover: hover) and (pointer: fine) {
  .dc-card img {
    transition: filter var(--dur-short) ease;
    will-change: transform;
  }
  .dc-glare { display: block; }
  .dc-card:hover {
    border-color: var(--color-ink-2);
    box-shadow: 0 20px 34px -18px oklch(4% 0.02 268 / 0.85);
  }
  .dc-card:hover img { filter: brightness(0.78) saturate(1.04); }
  .city-strip.has-selection .dc-card:not([aria-pressed="true"]):hover::before {
    opacity: 0.08;
  }
}
.dc-card[aria-pressed="true"] {
  border-color: var(--color-accent-2);
  box-shadow: inset 0 0 0 1px var(--color-accent-2), 0 16px 32px -16px oklch(83% 0.10 62 / 0.36);
}
.city-strip.has-selection .dc-card:not([aria-pressed="true"])::before {
  opacity: 1;
}
.dc-card::after {
  content: "";
  position: absolute;
  inset: 0;
  pointer-events: none;
  background: linear-gradient(180deg, transparent 32%, var(--card-scrim-end) 100%);
}
.dc-content { position: relative; z-index: var(--z-content); }
.dc-city { font-size: var(--text-md); font-weight: 700; color: var(--color-ink); }
.dc-price {
  margin-top: var(--space-2xs);
  font-size: var(--text-lg);
  font-weight: 700;
  color: var(--color-accent-2);
  font-variant-numeric: tabular-nums;
}
.dc-air {
  font-size: var(--text-xs);
  color: var(--color-ink-2);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

/* Bone Well: Calm High-Readability Flight Explorer */
.well-band {
  padding-bottom: var(--space-2xl);
}
.bone-well {
  background: var(--color-well);
  color: var(--color-well-ink);
  border-radius: var(--radius-card);
  padding: var(--space-lg);
  box-shadow: 0 28px 60px -32px oklch(5% 0.02 268 / 0.72);
  scroll-margin-top: 12px;
}
.well-controls {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-sm);
  flex-wrap: wrap;
}
.chip-group {
  display: flex;
  gap: var(--space-xs);
  flex-wrap: wrap;
  align-items: center;
}
.w-chip {
  padding: var(--space-xs) var(--space-sm);
  min-height: 36px;
  border-radius: var(--radius-pill);
  border: 1px solid var(--color-well-rule);
  background: var(--color-well-card);
  color: var(--color-well-ink-2);
  font-size: var(--text-xs);
  font-weight: 600;
  white-space: nowrap;
  transition: border-color var(--dur-micro) ease, color var(--dur-micro) ease;
}
.w-chip:hover { border-color: var(--color-well-ink); color: var(--color-well-ink); }
.w-chip:active { transform: translateY(1px); }
.w-chip[aria-pressed="true"],
.w-chip[aria-expanded="true"] {
  border-color: var(--color-well-ink);
  color: var(--color-well-ink);
  background: var(--color-well-hover);
  font-weight: 700;
}

.sub-panel {
  margin-top: var(--space-sm);
  padding: var(--space-md);
  border-radius: var(--radius-inner);
  background: var(--color-well-card);
  border: 1px solid var(--color-well-rule);
}
.more-grid {
  display: grid;
  grid-template-columns: 1.4fr repeat(4, minmax(120px, 1fr)) auto;
  gap: var(--space-sm);
  align-items: end;
}
.field {
  display: flex;
  flex-direction: column;
  gap: var(--space-2xs);
  min-width: 0;
}
.field label {
  font-size: var(--text-xs);
  font-weight: 600;
  color: var(--color-well-muted);
}
.field input,
.field select {
  width: 100%;
  height: 36px;
  padding: 0 var(--space-xs);
  border-radius: var(--radius-sm);
  border: 1px solid var(--color-well-rule);
  background: var(--color-well);
  color: var(--color-well-ink);
  font-size: var(--text-xs);
}

.well-status {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--space-sm);
  flex-wrap: wrap;
  margin-block: var(--space-md) var(--space-xs);
  font-size: var(--text-xs);
  color: var(--color-well-muted);
}

.table-scroll { width: 100%; overflow-x: auto; -webkit-overflow-scrolling: touch; }
.well-table { width: 100%; border-collapse: collapse; font-size: var(--text-sm); }
.well-table th,
.well-table td {
  padding: var(--space-sm) var(--space-xs);
  text-align: left;
  vertical-align: middle;
}
.well-table th {
  font-size: var(--text-xs);
  font-weight: 600;
  color: var(--color-well-muted);
  border-bottom: 1.5px solid var(--color-well-ink);
  white-space: nowrap;
}
.well-table td { border-bottom: 1px solid var(--color-well-rule); }
.well-table tbody tr { transition: background-color 160ms ease; }
.well-table tbody tr:last-child td { border-bottom: 0; }
.well-table tbody tr:hover { background: var(--color-well-hover); }
.well-table tbody tr.child-row { background: var(--color-well-card); }
.well-table tbody tr.child-row td:first-child { padding-left: var(--space-xl); }

th button.sort-btn {
  display: inline-flex;
  align-items: center;
  gap: var(--space-2xs);
  border: 0;
  background: transparent;
  padding: 0;
  color: inherit;
  font-size: inherit;
  font-weight: inherit;
}
th button.sort-btn:hover { color: var(--color-well-ink); }
th button.sort-btn:active { transform: translateY(1px); }

.nowrap { white-space: nowrap; }
.well-table th.num-col,
.well-table td.num-col { text-align: right; white-space: nowrap; }

.route-wrap { display: flex; align-items: flex-start; gap: var(--space-xs); min-width: 0; }
.route-info { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 6px; min-width: 0; flex: 1; }
.route-title { display: inline-flex; align-items: baseline; gap: 4px; white-space: nowrap; }
.star-btn {
  width: 28px;
  height: 28px;
  border: 0;
  border-radius: var(--radius-pill);
  background: transparent;
  color: var(--color-well-muted);
  display: grid;
  place-items: center;
  padding: 0;
  flex-shrink: 0;
}
.star-btn:hover { color: var(--color-well-ink); background: var(--color-well-hover); }
.star-btn:active { transform: translateY(1px); }
.star-btn[aria-pressed="true"] svg { fill: var(--color-accent-2); stroke: var(--color-well-ink); }

.cell-main { font-weight: 600; color: var(--color-well-ink); }
.cell-sub { font-size: var(--text-xs); color: var(--color-well-muted); margin-top: var(--space-2xs); }

.w-mark-s {
  display: inline-block;
  padding: 2px var(--space-xs);
  border-radius: var(--radius-pill);
  background: var(--color-paper);
  color: var(--color-accent-2);
  font-size: var(--text-xs);
  font-weight: 700;
  white-space: nowrap;
  max-width: 100%;
}
.w-mark-outline {
  display: inline-block;
  padding: 2px var(--space-xs);
  border-radius: var(--radius-pill);
  border: 1px solid var(--color-well-ink);
  color: var(--color-well-ink);
  font-size: var(--text-xs);
  font-weight: 600;
  white-space: nowrap;
  max-width: 100%;
}

.price-fig {
  font-size: var(--text-lg);
  font-weight: 700;
  color: var(--color-well-ink);
  font-variant-numeric: tabular-nums;
}
.price-strike {
  font-size: var(--text-xs);
  color: var(--color-well-muted);
  text-decoration: line-through;
  margin-right: var(--space-xs);
}
.save-strong {
  font-size: var(--text-xs);
  font-weight: 700;
  color: var(--color-well-link);
}

.expand-btn {
  border: 0;
  background: transparent;
  padding: 0;
  margin-top: var(--space-2xs);
  color: var(--color-well-link);
  font-size: var(--text-xs);
  font-weight: 600;
  text-decoration: underline;
}
.expand-btn:active { transform: translateY(1px); }

.w-link {
  display: inline-block;
  padding: var(--space-2xs) 0;
  color: var(--color-well-link);
  font-size: var(--text-xs);
  font-weight: 700;
  text-decoration: none;
  white-space: nowrap;
}
.w-link:hover { text-decoration: underline; }
.w-link:active { transform: translateY(1px); }

.action-stack {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: var(--space-2xs);
}
.compare-links {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: var(--space-sm);
  flex-wrap: nowrap;
}
.w-sub-link {
  font-size: var(--text-xs);
  font-weight: 500;
  color: var(--color-well-muted);
  text-decoration: none;
  white-space: nowrap;
  transition: color var(--dur-micro) ease;
}
.w-sub-link:hover { color: var(--color-well-ink); text-decoration: underline; }
.w-sub-link:active { transform: translateY(1px); }

/* Chart inside Disclosure */
.chart-stage { position: relative; width: 100%; overflow-x: auto; margin-top: var(--space-sm); }
.chart-svg { width: 100%; min-width: 660px; height: auto; }
.chart-tooltip {
  position: absolute;
  top: 0;
  left: 0;
  pointer-events: none;
  background: var(--color-paper);
  color: var(--color-ink);
  border: 1px solid var(--glass-border);
  border-radius: var(--radius-sm);
  padding: var(--space-xs) var(--space-sm);
  font-size: var(--text-xs);
  min-width: 196px;
  z-index: var(--z-tooltip);
  box-shadow: 0 16px 32px -14px oklch(5% 0.02 268 / 0.75);
  opacity: 0;
  visibility: hidden;
  transition: opacity var(--dur-micro) ease;
}
.chart-tooltip.visible { opacity: 1; visibility: visible; }
.chart-tip-price { color: var(--color-accent-2); font-weight: 700; font-size: var(--text-md); }

.back-to-top {
  position: fixed;
  right: 24px;
  bottom: 24px;
  z-index: 500;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 10px 16px;
  min-height: 38px;
  border-radius: var(--radius-pill);
  border: 1px solid var(--glass-border);
  background: var(--glass);
  backdrop-filter: blur(18px);
  -webkit-backdrop-filter: blur(18px);
  color: var(--color-ink);
  font-size: var(--text-xs);
  font-weight: 600;
  box-shadow: 0 18px 36px -14px oklch(5% 0.02 268 / 0.8);
  opacity: 0;
  visibility: hidden;
  pointer-events: none;
  transition: border-color var(--dur-micro) ease, color var(--dur-micro) ease;
}
.back-to-top:hover { border-color: var(--color-accent-2); color: var(--color-accent-2); }
.back-to-top:active { transform: translateY(1px); }
.back-to-top.is-visible { pointer-events: auto; }

.pager {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-sm);
  flex-wrap: wrap;
  margin-top: var(--space-md);
}
.pager-btns { display: flex; gap: var(--space-xs); }
.pager-btn {
  padding: var(--space-xs) var(--space-sm);
  min-height: 36px;
  border-radius: var(--radius-pill);
  border: 1px solid var(--color-well-rule);
  background: var(--color-well-card);
  color: var(--color-well-ink);
  font-size: var(--text-xs);
  font-weight: 600;
}
.pager-btn:hover:not(:disabled) { border-color: var(--color-well-ink); }
.pager-btn:active:not(:disabled) { transform: translateY(1px); }
.pager-btn:disabled { opacity: 0.4; cursor: not-allowed; }

.empty-state {
  padding: var(--space-xl) var(--space-md);
  text-align: center;
  color: var(--color-well-muted);
  font-size: var(--text-sm);
}

details.threshold-drawer {
  margin-top: var(--space-sm);
  padding-top: var(--space-sm);
  border-top: 1px solid var(--color-well-rule);
}
details.threshold-drawer summary {
  font-size: var(--text-xs);
  font-weight: 600;
  color: var(--color-well-muted);
}
details.threshold-drawer .table-scroll { overflow-x: auto; }

.credits {
  margin-top: var(--space-lg);
  font-size: var(--text-xs);
  color: var(--color-muted);
}

.mobile-sort-wrap {
  display: none;
  align-items: center;
  gap: 6px;
  font-size: var(--text-xs);
  color: var(--color-well-muted);
}
.mobile-sort-wrap select {
  padding: 5px 10px;
  border-radius: var(--radius-inner);
  border: 1px solid var(--color-well-rule);
  background: var(--color-well-card);
  color: var(--color-well-ink);
  font-size: var(--text-xs);
}
.dc-card.img-err {
  background: linear-gradient(155deg, oklch(26% 0.04 268), oklch(19% 0.03 240));
}
.dc-card.img-err img { display: none; }

@media (max-width: 64rem) {
  :root { --gutter: 20px; }
  .hero-split { grid-template-columns: 1fr; }
  .city-strip { grid-template-columns: repeat(4, minmax(0, 1fr)); }
  .more-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 52rem) {
  .mobile-sort-wrap { display: inline-flex; }
  .offers-table thead { display: none; }
  .offers-table tbody { display: flex; flex-direction: column; gap: var(--space-xs); }
  .offers-table tbody tr {
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto;
    gap: var(--space-xs) var(--space-sm);
    padding: var(--space-sm);
    border: 1px solid var(--color-well-rule);
    border-radius: var(--radius-inner);
    background: var(--color-well-card);
  }
  .offers-table tbody tr.child-row { margin-left: var(--space-md); }
  .offers-table tbody tr td { padding: 0; border-bottom: 0; white-space: normal; min-width: 0; }
  .offers-table tbody tr.child-row td:first-child { padding-left: 0; }
  .offers-table tbody tr td.col-route { grid-column: 1 / 2; grid-row: 1 / 2; min-width: 0; }
  .offers-table tbody tr td.col-price { grid-column: 2 / 3; grid-row: 1 / 3; align-self: start; text-align: right; white-space: nowrap; padding-left: var(--space-xs); }
  .offers-table tbody tr td.col-price .cell-sub { white-space: normal; max-width: 135px; margin-left: auto; line-height: 1.35; }
  .offers-table tbody tr td.col-airline { grid-column: 1 / 2; min-width: 0; }
  .offers-table tbody tr td.col-dates { grid-column: 1 / -1; }
  .offers-table tbody tr td.col-pto { grid-column: 1 / -1; }
  .offers-table tbody tr td.col-actions {
    grid-column: 1 / -1;
    padding-top: var(--space-xs);
    border-top: 1px solid var(--color-well-rule);
  }
  .offers-table tbody tr td.col-actions .action-stack {
    flex-direction: row;
    align-items: center;
    justify-content: space-between;
  }
}
@media (max-width: 40rem) {
  :root { --gutter: 16px; }
  .city-strip { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .more-grid { grid-template-columns: 1fr; }
  .glass-row { grid-template-columns: minmax(0, 1fr) auto; }
  .glass-row .gr-actions {
    grid-column: 1 / -1;
    flex-direction: row;
    align-items: center;
    justify-content: space-between;
  }
  .bone-well { padding: var(--space-md); }
  .back-to-top { right: 16px; bottom: 16px; padding: 8px 14px; }
}
@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after { transition-duration: 0.01ms !important; animation-duration: 0.01ms !important; }
  .scroll-progress { display: none; }
}
  </style>
</head>
<body>
  <div class="scroll-progress" id="scroll-progress" aria-hidden="true"></div>
  <header class="dusk-hero">
    <div class="hero-backdrop" id="hero-backdrop" aria-hidden="true"></div>
    <div class="hero-backdrop-alt" id="hero-backdrop-alt" aria-hidden="true"></div>
    <div class="hero-scrim" aria-hidden="true"></div>
    <div class="wrap hero-split">
      <div class="hero-copy">
        <h1 class="hero-title">台北飛日韓特價機票</h1>
        <p class="hero-sub">從松山與桃園直飛七座日韓城市，整合含行李實付價與台灣連假請假天數，直接挑出未來三個月最值得出發的班次。</p>
        <p class="hero-meta">更新時間 {{ generated_at }}，直飛來回含稅 TWD{% if exclude_redeye %} ｜ 已排除紅眼班機{% endif %} ｜ 請假 ≤ {{ max_pto_days }} 天{% if history_days > 0 %} ｜ 私人歷史庫已累積 {{ history_days }} 天 ({{ "{:,}".format(total_snapshots) }} 筆){% endif %}</p>
        <div class="hero-controls">
          <button id="btn-baggage" class="glass-toggle" type="button" aria-pressed="true">含 20kg 行李實付 (+{{ "{:,}".format(lcc_baggage_estimate_twd) }})</button>
          <button id="btn-no-redeye" class="glass-toggle" type="button" aria-pressed="{{ 'true' if exclude_redeye else 'false' }}">排除紅眼航班</button>
        </div>
      </div>

      <section class="glass-panel" id="glass-panel" aria-label="本期 3 張必搶神票">
        <div class="glass-spotlight" id="glass-spotlight" aria-hidden="true"></div>
        <div class="glass-head">
          <span id="hero-panel-title">本期 3 張必搶神票</span>
          <span id="hero-mode-hint"></span>
        </div>
        <div class="hero-grid" id="hero-grid"></div>
        <noscript>
          <p class="gr-sub">請開啟 JavaScript 以檢視完整互動機票看板。</p>
        </noscript>
      </section>
    </div>
  </header>

  <section class="wrap cities-band" aria-label="選擇目的地城市">
    <div class="band-head">
      <h2 class="band-title">選擇目的地城市</h2>
      <span class="band-note">點擊城市卡片即可連動篩選下方清單與走勢圖</span>
    </div>
    <div class="city-strip" id="city-strip"></div>
  </section>

  <main class="wrap well-band">
    <section class="bone-well" id="flight-explorer" aria-label="航班探索清單">
      <div class="well-controls">
        <div class="chip-group" role="group" aria-label="核心篩選">
          <button id="chip-deals" class="w-chip" type="button" aria-pressed="true">特價精選</button>
          <button id="chip-inv" class="w-chip" type="button" aria-pressed="false">傳航比廉航便宜 (<span id="inv-count">0</span>)</button>
          <button id="chip-hol" class="w-chip" type="button" aria-pressed="false">台灣連假</button>
          <button id="chip-low-pto" class="w-chip" type="button" aria-pressed="false">請假 ≤ 2 天</button>
          <button id="btn-starred-only" class="w-chip" type="button" aria-pressed="false">收藏 (<span id="star-count">0</span>)</button>
        </div>

        <div class="chip-group">
          <button id="btn-group-dates" class="w-chip" type="button" aria-pressed="true">折疊同航線</button>
          <button id="btn-toggle-chart" class="w-chip" type="button" aria-expanded="false" aria-controls="chart-drawer">走勢圖</button>
          <button id="btn-more-filters" class="w-chip" type="button" aria-expanded="false" aria-controls="more-filters-drawer">更多篩選<span id="more-count-badge"></span></button>
          <button id="btn-reset" class="w-chip" type="button">重設</button>
        </div>
      </div>

      {% if long_weekends %}
      <div id="holiday-drawer" class="sub-panel hidden">
        <div class="chip-group" id="holiday-chips">
          <button class="w-chip" type="button" data-lw="" aria-pressed="true">全部連假</button>
          {% for lw in long_weekends %}
          <button class="w-chip" type="button" data-lw="{{ lw.name }}" aria-pressed="false">{{ lw.name }} {{ lw.start_date.strftime('%m/%d') }} ({{ lw.length }}天)</button>
          {% endfor %}
        </div>
      </div>
      {% endif %}

      <div id="more-filters-drawer" class="sub-panel hidden">
        <div class="more-grid">
          <div class="field">
            <label for="f-search">關鍵字搜尋</label>
            <input id="f-search" type="search" placeholder="航空、城市、日期" />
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
              <option value="">松山與桃園</option>
              <option value="TPE">桃園 TPE</option>
              <option value="TSA">松山 TSA</option>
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
        </div>

        {% if threshold_rows %}
        <details class="threshold-drawer">
          <summary>檢視後端特價門檻表 (config.yaml)</summary>
          <div class="table-scroll" style="margin-top:var(--space-xs);">
            <table class="well-table">
              <thead>
                <tr>
                  <th>城市</th>
                  <th>廉航平日</th>
                  <th>廉航週末</th>
                  <th>廉航連假</th>
                  <th>傳航平日</th>
                  <th>傳航週末</th>
                  <th>傳航連假</th>
                </tr>
              </thead>
              <tbody>
                {% for t in threshold_rows %}
                <tr>
                  <td class="cell-main">{{ t.name }}</td>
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

      <div id="chart-drawer" class="sub-panel hidden">
        <div class="well-controls">
          <div class="chip-group" id="chart-city-tabs" role="group" aria-label="切換走勢圖城市"></div>
          <span class="cell-sub" id="chart-summary-text"></span>
        </div>
        <div class="chart-stage">
          <svg id="trend-svg" class="chart-svg" viewBox="0 0 980 240" role="img" aria-label="未來三個月廉航與傳航最低票價走勢圖"></svg>
          <div id="chart-tooltip" class="chart-tooltip" role="status" aria-live="polite"></div>
        </div>
      </div>

      <div class="well-status">
        <span id="result-status" role="status" aria-atomic="true"></span>
        <label class="mobile-sort-wrap" for="mobile-sort">
          排序
          <select id="mobile-sort" aria-label="排序方式">
            <option value="price:asc">實付價 低→高</option>
            <option value="price:desc">實付價 高→低</option>
            <option value="depart_date:asc">出發日期 近→遠</option>
            <option value="depart_date:desc">出發日期 遠→近</option>
            <option value="pto_days:asc">請假天數 少→多</option>
          </select>
        </label>
        <span>點擊星號可加入個人比價清單</span>
      </div>

      <div class="table-scroll">
        <table class="well-table offers-table">
          <thead>
            <tr>
              <th>航線</th>
              <th>航空與起飛</th>
              <th><button class="sort-btn" data-sort="depart_date" type="button">去回日期 <span class="sort-ind"></span></button></th>
              <th><button class="sort-btn" data-sort="pto_days" type="button">請假 <span class="sort-ind"></span></button></th>
              <th class="num-col"><button class="sort-btn" data-sort="price" type="button">實付價 <span class="sort-ind">↑</span></button></th>
              <th class="num-col">訂票與比價</th>
            </tr>
          </thead>
          <tbody id="offers-tbody"></tbody>
        </table>
      </div>
      <div id="empty-state" class="empty-state hidden">目前條件沒有符合航班，可關閉「特價精選」或重設篩選。</div>

      <div class="pager">
        <span id="pager-info" class="cell-sub"></span>
        <div class="pager-btns">
          <button id="prev-page" class="pager-btn" type="button">上一頁</button>
          <button id="next-page" class="pager-btn" type="button">下一頁</button>
        </div>
      </div>
    </section>

    <footer class="credits">
      Photographs:
      <a href="https://commons.wikimedia.org/wiki/File:Gyedong-gil_street_with_climbing_plants_at_golden_hour_in_Seoul_South_Korea.jpg" target="_blank" rel="noopener noreferrer">Basile Morin (Seoul, Kyoto)</a>,
      <a href="https://commons.wikimedia.org/wiki/File:Onta_Pottery_drying_in_the_sun.jpg" target="_blank" rel="noopener noreferrer">STA3816</a>,
      <a href="https://commons.wikimedia.org/wiki/File:Aerial_View,_A_coastline_of_Hailing_Island,_Yangjiang_City.jpg" target="_blank" rel="noopener noreferrer">YikyuenG</a>,
      <a href="https://commons.wikimedia.org/wiki/File:Newlyn_old_harbour_pier_July_2026_01.jpg" target="_blank" rel="noopener noreferrer">ArildV</a>,
      <a href="https://commons.wikimedia.org/wiki/File:Peterborough_(AU),_Port_Campbell_National_Park,_Worm_Bay_--_2019_--_0863.jpg" target="_blank" rel="noopener noreferrer">Dietmar Rabich</a>,
      <a href="https://commons.wikimedia.org/wiki/File:Mountain_hut_Ciadinat_S%C3%ABlva.jpg" target="_blank" rel="noopener noreferrer">Wikimedia Commons (CC BY-SA)</a>.
    </footer>
  </main>

  <button id="back-to-top" class="back-to-top" type="button" aria-label="回到頁面頂部">
    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 19V5"/><path d="m5 12 7-7 7 7"/></svg>
    <span>回到頂部</span>
  </button>

  <script id="flight-data" type="application/json">{{ payload_json | safe }}</script>
  <script>
    const PAYLOAD = JSON.parse(document.getElementById("flight-data").textContent || "{}");
    const CITY_PHOTOS = PAYLOAD.city_photos || {};
    const BAGGAGE_FEE = Number(PAYLOAD.baggage_fee ?? {{ lcc_baggage_estimate_twd }});
    const PAGE_SIZE = 40;
    const WEEKDAYS = ["日", "一", "二", "三", "四", "五", "六"];
    const STAR_STORAGE_KEY = "tw_flight_starred_v1";

    function safeUrl(u) {
      const s = String(u || "").trim();
      return /^https?:\/\//i.test(s) ? s : "#";
    }
    function buildGoogleUrl(token) {
      const s = String(token || "");
      if (s.startsWith("tfs:")) {
        return `https://www.google.com/travel/flights?tfs=${encodeURIComponent(s.slice(4))}&curr=TWD&hl=zh-TW`;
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

    const _TRIPS = PAYLOAD.trips || [];
    const _AIRLINES = PAYLOAD.airlines || [];
    const OFFERS = (PAYLOAD.offers || []).map((r) => {
      const t = _TRIPS[r[0]] || [];
      const airlineName = _AIRLINES[r[1]] || "";
      const minLccAirline = r[12] >= 0 ? (_AIRLINES[r[12]] || "") : "";
      const flags = r[16] || 0;
      const origin = t[0] || "";
      const dest = t[1] || "";
      const dep = t[3] || "";
      const ret = t[4] || "";
      const directOnly = Boolean(flags & 64);
      const destCity = t[2] || "";
      const holidayLabel = t[7] || "";
      const destHolidays = t[9] || [];
      return {
        deal_key: `${origin}|${dest}|${dep}|${ret}|${airlineName}`,
        origin,
        dest,
        dest_city_name: destCity,
        depart_date: dep,
        return_date: ret,
        total_days: t[5] || 0,
        trip_category: t[6] || "weekday",
        holiday_label: holidayLabel,
        pto_days: t[8] || 0,
        dest_holidays: destHolidays,
        search_hay: `${destCity} ${origin} ${dest} ${airlineName} ${dep} ${ret} ${holidayLabel} ${destHolidays.join(" ")}`.toLowerCase(),
        booking_url: buildGoogleUrl(t[10]),
        skyscanner_url: buildSkyscannerUrl(origin, dest, dep, ret, directOnly),
        tripcom_url: buildTripcomUrl(origin, dest, dep, ret, directOnly),
        airline_name: airlineName,
        carrier_type: r[2] || "fsc",
        depart_time: r[3] || "--:--",
        arrival_time: r[4] || "--:--",
        duration_minutes: r[5] || 0,
        price: r[6] || 0,
        bag_fee_added: r[7] || 0,
        ref_bare: r[8] || 0,
        ref_bag: r[9] || 0,
        inv_bare: r[10] || 0,
        inv_bag: r[11] || 0,
        min_lcc_airline: minLccAirline,
        tier_bag: r[13] || "none",
        tier_bare: r[14] || "none",
        single_day_drop_twd: r[15] || 0,
        is_deal: Boolean(flags & 1),
        is_below_threshold: Boolean(flags & 2),
        is_red_eye: Boolean(flags & 4),
        is_historical_low_90d: Boolean(flags & 8),
        is_p5_90d: Boolean(flags & 16),
        is_single_day_plunge: Boolean(flags & 32),
        is_google_62d_low: Boolean(flags & 128),
        is_google_fsc_breakthrough: Boolean(flags & 256),
        google_note: r[17] || ""
      };
    });

    const VALID_DEAL_KEYS = new Set(OFFERS.map((o) => o.deal_key));

    let starredSet = new Set();
    try {
      const rawStars = JSON.parse(localStorage.getItem(STAR_STORAGE_KEY) || "[]");
      if (Array.isArray(rawStars)) starredSet = new Set(rawStars);
    } catch (_) {}

    const expandedGroups = new Set();

    const state = {
      includeBaggage: true,
      excludeRedEye: Boolean(PAYLOAD.exclude_redeye),
      dealsOnly: true,
      invOnly: false,
      holidayOpen: false,
      holidayKeyword: "",
      lowPtoOnly: false,
      starredOnly: false,
      groupDates: true,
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

    const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (m) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;" }[m]));
    const fmtDollar = (n) => n != null ? "$" + Number(n).toLocaleString("zh-TW") : "";
    const fmtDuration = (m) => m > 0 ? `${Math.floor(m / 60)}h${String(m % 60).padStart(2, "0")}m` : "";

    const _shortDateCache = new Map();
    function shortDate(iso) {
      let cached = _shortDateCache.get(iso);
      if (cached !== undefined) return cached;
      const [y, m, d] = iso.split("-").map(Number);
      const dt = new Date(y, m - 1, d);
      cached = `${String(m).padStart(2, "0")}/${String(d).padStart(2, "0")}(${WEEKDAYS[dt.getDay()]})`;
      _shortDateCache.set(iso, cached);
      return cached;
    }

    const TIER_RANK = { S: 0, A: 1, B: 2, none: 3 };

    function evalRow(o) {
      const bagAdded = state.includeBaggage && o.bag_fee_added > 0;
      const price = o.price + (bagAdded ? o.bag_fee_added : 0);
      const refPrice = state.includeBaggage ? o.ref_bag : o.ref_bare;
      const saveAmt = refPrice > 0 ? Math.round(refPrice - price) : 0;
      const savePct = refPrice > 0 ? Math.round(((refPrice - price) / refPrice) * 100) : 0;
      const foldNum = refPrice > 0 ? Math.round((price / refPrice) * 100) : 100;
      const foldLabel = foldNum < 95 ? (foldNum % 10 === 0 ? `${foldNum / 10}折` : `${foldNum}折`) : "";

      const invDiff = state.includeBaggage ? o.inv_bag : o.inv_bare;
      const isInv = o.carrier_type === "fsc" && o.is_below_threshold && (
        state.includeBaggage ? (o.inv_bare > 0 || o.inv_bag >= 1000) : (o.inv_bare > 0)
      );

      // 嚴格採用後端單一真實來源評級（已受 is_below_threshold 價格天花板約束，絕不漂移）
      const tier = state.includeBaggage ? o.tier_bag : o.tier_bare;
      const tierRank = TIER_RANK[tier] ?? 3;

      return {
        o, price, bagAdded, refPrice, saveAmt, savePct, foldLabel,
        invDiff, isInv, tier, tierRank, isValueDeal: o.is_deal && tier !== "none"
      };
    }

    let _cachedBasePool = null;
    let _cachedPoolKey = "";
    function getBasePool() {
      const key = `${state.includeBaggage ? 1 : 0}|${state.excludeRedEye ? 1 : 0}`;
      if (_cachedBasePool !== null && _cachedPoolKey === key) return _cachedBasePool;
      _cachedPoolKey = key;
      _cachedBasePool = OFFERS.filter((o) => !state.excludeRedEye || !o.is_red_eye).map(evalRow);
      return _cachedBasePool;
    }

    /* GSAP Dusk Editorial Motion Controller (graceful fallback when offline or prefers-reduced-motion) */
    const Motion = (() => {
      let enabled = false;
      let finePointer = false;
      let mm = null;
      let heroPlayed = false;
      let citiesRevealed = false;
      let wellRevealed = false;
      let currentHeroCity = "";
      let refreshTimer = null;
      let tipXTo = null;
      let tipYTo = null;

      function hasGsap() {
        return typeof window.gsap !== "undefined";
      }

      function scheduleRefresh() {
        if (!enabled || !hasGsap() || typeof window.ScrollTrigger === "undefined") return;
        clearTimeout(refreshTimer);
        refreshTimer = setTimeout(() => window.ScrollTrigger.refresh(), 90);
      }

      function rollNumber(el, fromVal, toVal, duration = 0.55) {
        if (!el) return;
        const target = Number(toVal) || 0;
        const start = Number.isFinite(fromVal) ? fromVal : Math.round(target * 0.86);
        el.dataset.val = String(target);
        if (!enabled || !hasGsap() || start === target) {
          el.textContent = fmtDollar(target);
          return;
        }
        if (el._rollTween) el._rollTween.kill();
        const counter = { val: start };
        el._rollTween = window.gsap.to(counter, {
          val: target,
          duration,
          ease: "power2.out",
          onUpdate: () => {
            el.textContent = fmtDollar(Math.round(counter.val));
          },
          onComplete: () => {
            el.textContent = fmtDollar(target);
          }
        });
      }

      function init() {
        const backToTopBtn = document.getElementById("back-to-top");
        if (backToTopBtn) {
          backToTopBtn.addEventListener("click", () => {
            window.scrollTo({ top: 0, behavior: enabled ? "smooth" : "auto" });
          });
        }

        if (!hasGsap()) return;
        const gsap = window.gsap;
        const hasST = typeof window.ScrollTrigger !== "undefined";
        if (hasST) {
          gsap.registerPlugin(window.ScrollTrigger);
          window.ScrollTrigger.config({ ignoreMobileResize: true });
        }
        gsap.defaults({ ease: "power3.out" });

        mm = gsap.matchMedia();
        mm.add(
          {
            isDesktop: "(min-width: 800px)",
            isMobile: "(max-width: 799px)",
            hasFinePointer: "(hover: hover) and (pointer: fine)",
            reduceMotion: "(prefers-reduced-motion: reduce)"
          },
          (context) => {
            const { isDesktop, hasFinePointer, reduceMotion } = context.conditions;
            enabled = !reduceMotion;
            finePointer = hasFinePointer && !reduceMotion;
            const cleanups = [];

            if (reduceMotion) {
              gsap.set(".hero-copy > *, .glass-panel, #hero-grid .glass-row, #city-strip .dc-card, .bone-well", {
                clearProps: "all"
              });
              return () => {};
            }

            // 1. Top scroll progress hairline
            if (hasST) {
              gsap.to("#scroll-progress", {
                scaleX: 1,
                ease: "none",
                scrollTrigger: {
                  trigger: document.body,
                  start: "top top",
                  end: "bottom bottom",
                  scrub: 0.15
                }
              });

              // 2. Hero backdrop parallax on desktop
              if (isDesktop) {
                gsap.to(["#hero-backdrop", "#hero-backdrop-alt"], {
                  yPercent: 10,
                  ease: "none",
                  scrollTrigger: {
                    trigger: ".dusk-hero",
                    start: "top top",
                    end: "bottom top",
                    scrub: 0.6
                  }
                });
              }

              // 3. Back-to-top smoked-glass pill
              if (backToTopBtn) {
                gsap.set(backToTopBtn, { autoAlpha: 0, y: 12, scale: 0.94 });
                window.ScrollTrigger.create({
                  start: 460,
                  end: "max",
                  onEnter: () => {
                    backToTopBtn.classList.add("is-visible");
                    gsap.to(backToTopBtn, {
                      autoAlpha: 1,
                      y: 0,
                      scale: 1,
                      duration: 0.32,
                      ease: "power3.out",
                      overwrite: "auto"
                    });
                  },
                  onLeaveBack: () => {
                    backToTopBtn.classList.remove("is-visible");
                    gsap.to(backToTopBtn, {
                      autoAlpha: 0,
                      y: 12,
                      scale: 0.94,
                      duration: 0.22,
                      ease: "power2.in",
                      overwrite: "auto"
                    });
                  }
                });
              }
            }

            // 4. Choreographed Hero Entrance Timeline (once per page load)
            if (!heroPlayed) {
              heroPlayed = true;
              const tl = gsap.timeline({ defaults: { ease: "power3.out" } });
              tl.addLabel("intro", 0)
                .from("#hero-backdrop", {
                  scale: 1.07,
                  duration: 1.35,
                  ease: "power2.out",
                  clearProps: "scale"
                }, "intro")
                .from(".hero-copy > *", {
                  y: 18,
                  autoAlpha: 0,
                  duration: 0.62,
                  stagger: 0.07,
                  clearProps: "transform,opacity,visibility"
                }, "intro")
                .addLabel("panel", "intro+=0.14")
                .from("#glass-panel", {
                  y: 22,
                  scale: 0.985,
                  autoAlpha: 0,
                  duration: 0.68,
                  clearProps: "transform,opacity,visibility"
                }, "panel")
                .addLabel("rows", "panel+=0.16")
                .from("#hero-grid .glass-row", {
                  y: 14,
                  autoAlpha: 0,
                  duration: 0.48,
                  stagger: 0.08,
                  clearProps: "transform,opacity,visibility"
                }, "rows");

              document.querySelectorAll("#hero-grid .gr-price").forEach((el) => {
                const target = Number(el.dataset.val) || 0;
                if (target > 0) rollNumber(el, Math.round(target * 0.84), target, 0.72);
              });
            }

            // 5. Smoked-glass cursor spotlight (quickTo for 60fps zero-alloc tracking)
            const panel = document.getElementById("glass-panel");
            const spot = document.getElementById("glass-spotlight");
            if (panel && spot && finePointer) {
              const xTo = gsap.quickTo(spot, "x", { duration: 0.42, ease: "power3.out" });
              const yTo = gsap.quickTo(spot, "y", { duration: 0.42, ease: "power3.out" });
              const onEnter = (e) => {
                const r = panel.getBoundingClientRect();
                gsap.set(spot, { x: e.clientX - r.left, y: e.clientY - r.top });
                gsap.to(spot, { opacity: 1, duration: 0.28, ease: "power2.out", overwrite: "auto" });
              };
              const onMove = (e) => {
                const r = panel.getBoundingClientRect();
                xTo(e.clientX - r.left);
                yTo(e.clientY - r.top);
              };
              const onLeave = () => {
                gsap.to(spot, { opacity: 0, duration: 0.36, ease: "power2.out", overwrite: "auto" });
              };
              panel.addEventListener("pointerenter", onEnter);
              panel.addEventListener("pointermove", onMove);
              panel.addEventListener("pointerleave", onLeave);
              cleanups.push(() => {
                panel.removeEventListener("pointerenter", onEnter);
                panel.removeEventListener("pointermove", onMove);
                panel.removeEventListener("pointerleave", onLeave);
              });
            }

            // 6. 7-City Photo Strip scroll reveal (once)
            if (hasST && !citiesRevealed) {
              citiesRevealed = true;
              gsap.from(".cities-band .band-head", {
                y: 14,
                autoAlpha: 0,
                duration: 0.5,
                clearProps: "transform,opacity,visibility",
                scrollTrigger: { trigger: ".cities-band", start: "top 92%", once: true }
              });
              gsap.from("#city-strip .dc-card", {
                y: 24,
                scale: 0.97,
                autoAlpha: 0,
                duration: 0.58,
                stagger: 0.055,
                ease: "power3.out",
                clearProps: "transform,opacity,visibility",
                scrollTrigger: { trigger: "#city-strip", start: "top 90%", once: true }
              });
            }

            // 7. Bone Well Flight Explorer scroll reveal (once)
            if (hasST && !wellRevealed) {
              wellRevealed = true;
              gsap.from(".bone-well", {
                y: 20,
                autoAlpha: 0,
                duration: 0.62,
                clearProps: "transform,opacity,visibility",
                scrollTrigger: { trigger: ".bone-well", start: "top 94%", once: true }
              });
            }

            bindHeroRows();
            bindCityCards();

            return () => {
              cleanups.forEach((fn) => fn());
            };
          }
        );
      }

      function bindHeroRows() {
        if (!finePointer || !hasGsap()) return;
        const gsap = window.gsap;
        document.querySelectorAll("#hero-grid .glass-row").forEach((row) => {
          if (row.dataset.motionBound) return;
          row.dataset.motionBound = "1";
          row.addEventListener("pointerenter", () => {
            if (!finePointer) return;
            gsap.to(row, { y: -2, duration: 0.24, ease: "power2.out", overwrite: "auto" });
          });
          row.addEventListener("pointerleave", () => {
            gsap.to(row, { y: 0, duration: 0.3, ease: "power3.out", overwrite: "auto" });
          });
        });
      }

      function animateHeroUpdate(prevPrices) {
        bindHeroRows();
        if (!enabled || !hasGsap()) return;
        const gsap = window.gsap;
        gsap.fromTo(
          "#hero-grid .glass-row",
          { y: 8, autoAlpha: 0.35 },
          {
            y: 0,
            autoAlpha: 1,
            duration: 0.36,
            stagger: 0.055,
            ease: "power3.out",
            clearProps: "transform,opacity,visibility",
            overwrite: "auto"
          }
        );
        document.querySelectorAll("#hero-grid .gr-price").forEach((el, idx) => {
          const target = Number(el.dataset.val) || 0;
          const prev = prevPrices[idx];
          if (target > 0) rollNumber(el, prev !== undefined ? prev : Math.round(target * 0.88), target, 0.52);
        });
      }

      function setHeroCity(city) {
        if (city === currentHeroCity) return;
        currentHeroCity = city;
        const alt = document.getElementById("hero-backdrop-alt");
        if (!alt) return;

        if (!city || !CITY_PHOTOS[city]) {
          if (enabled && hasGsap()) {
            window.gsap.to(alt, { autoAlpha: 0, duration: 0.55, ease: "power2.out", overwrite: "auto" });
          } else {
            alt.style.opacity = "0";
            alt.style.visibility = "hidden";
          }
          return;
        }

        const photoUrl = safeUrl(CITY_PHOTOS[city].url);
        if (photoUrl === "#") return;
        const img = new Image();
        img.referrerPolicy = "no-referrer";
        img.onload = () => {
          if (currentHeroCity !== city) return;
          alt.style.backgroundImage = `url("${photoUrl.replace(/"/g, '\\"')}")`;
          if (enabled && hasGsap()) {
            window.gsap.fromTo(
              alt,
              { autoAlpha: 0, scale: 1.05 },
              { autoAlpha: 1, scale: 1.0, duration: 0.72, ease: "power2.out", overwrite: "auto" }
            );
          } else {
            alt.style.opacity = "1";
            alt.style.visibility = "visible";
          }
        };
        img.src = photoUrl;
      }

      function bindCityCards() {
        if (!finePointer || !hasGsap()) return;
        const gsap = window.gsap;
        document.querySelectorAll("#city-strip .dc-card").forEach((card) => {
          if (card.dataset.motionBound) return;
          card.dataset.motionBound = "1";
          const img = card.querySelector("img");
          const content = card.querySelector(".dc-content");
          const glare = card.querySelector(".dc-glare");

          const rotXTo = gsap.quickTo(card, "rotationX", { duration: 0.35, ease: "power3.out" });
          const rotYTo = gsap.quickTo(card, "rotationY", { duration: 0.35, ease: "power3.out" });
          const glareXTo = glare ? gsap.quickTo(glare, "x", { duration: 0.28, ease: "power3.out" }) : null;
          const glareYTo = glare ? gsap.quickTo(glare, "y", { duration: 0.28, ease: "power3.out" }) : null;

          card.addEventListener("pointerenter", (e) => {
            if (!finePointer) return;
            gsap.set(card, { transformPerspective: 800 });
            gsap.to(card, { y: -4, duration: 0.3, ease: "power2.out", overwrite: "auto" });
            if (img) gsap.to(img, { scale: 1.08, duration: 0.55, ease: "power2.out", overwrite: "auto" });
            if (content) gsap.to(content, { y: -4, duration: 0.32, ease: "power2.out", overwrite: "auto" });
            if (glare) {
              const r = card.getBoundingClientRect();
              gsap.set(glare, { x: e.clientX - r.left, y: e.clientY - r.top });
              gsap.to(glare, { opacity: 1, duration: 0.25, overwrite: "auto" });
            }
          });

          card.addEventListener("pointermove", (e) => {
            if (!finePointer) return;
            const r = card.getBoundingClientRect();
            const px = (e.clientX - r.left) / r.width;
            const py = (e.clientY - r.top) / r.height;
            rotYTo((px - 0.5) * 8);
            rotXTo((0.5 - py) * 8);
            if (glareXTo && glareYTo) {
              glareXTo(e.clientX - r.left);
              glareYTo(e.clientY - r.top);
            }
          });

          card.addEventListener("pointerleave", () => {
            if (!finePointer || !hasGsap()) return;
            gsap.to(card, {
              y: 0,
              rotationX: 0,
              rotationY: 0,
              duration: 0.48,
              ease: "power3.out",
              overwrite: "auto"
            });
            if (img) gsap.to(img, { scale: 1, duration: 0.5, ease: "power3.out", overwrite: "auto" });
            if (content) gsap.to(content, { y: 0, duration: 0.36, ease: "power3.out", overwrite: "auto" });
            if (glare) gsap.to(glare, { opacity: 0, duration: 0.3, overwrite: "auto" });
          });
        });
      }

      function settleCityCards() {
        if (!hasGsap()) return;
        const gsap = window.gsap;
        gsap.killTweensOf("#city-strip .dc-card");
        gsap.set("#city-strip .dc-card", { clearProps: "transform,opacity,visibility" });
      }

      function pulseCityCard(card) {
        if (!finePointer || !enabled || !hasGsap() || !card) return;
        window.gsap.fromTo(
          card,
          { scale: 0.96 },
          { scale: 1, duration: 0.34, ease: "back.out(2.0)", clearProps: "scale", overwrite: "auto" }
        );
      }

      let scrollTween = null;

      function cancelAutoScroll() {
        if (scrollTween) {
          scrollTween.kill();
          scrollTween = null;
        }
      }

      function scrollToWellOnMobile() {
        if (!window.matchMedia("(max-width: 52rem)").matches) return;
        const well = document.getElementById("flight-explorer");
        if (!well) return;
        cancelAutoScroll();
        clearTimeout(refreshTimer);
        if (hasGsap()) {
          window.gsap.killTweensOf(well);
          window.gsap.set(well, { clearProps: "transform,opacity,visibility" });
        }
        requestAnimationFrame(() => {
          const targetY = Math.max(0, window.scrollY + well.getBoundingClientRect().top - 12);
          if (!enabled || !hasGsap()) {
            window.scrollTo(0, targetY);
            return;
          }
          const proxy = { y: window.scrollY };
          const stopOnInput = () => cancelAutoScroll();
          window.addEventListener("touchstart", stopOnInput, { once: true, passive: true });
          window.addEventListener("wheel", stopOnInput, { once: true, passive: true });
          scrollTween = window.gsap.to(proxy, {
            y: targetY,
            duration: 0.56,
            ease: "power3.out",
            onUpdate: () => window.scrollTo(0, proxy.y),
            onComplete: () => {
              window.removeEventListener("touchstart", stopOnInput);
              window.removeEventListener("wheel", stopOnInput);
              scrollTween = null;
              scheduleRefresh();
            }
          });
        });
      }

      function toggleDrawer(el, open, onOpened) {
        if (!el) return;
        if (!enabled || !hasGsap()) {
          el.classList.toggle("hidden", !open);
          if (open && onOpened) onOpened();
          return;
        }
        const gsap = window.gsap;
        gsap.killTweensOf(el);
        if (open) {
          el.classList.remove("hidden");
          if (onOpened) onOpened();
          gsap.fromTo(
            el,
            { autoAlpha: 0, y: -10, clipPath: "inset(0% 0% 100% 0% round 12px)" },
            {
              autoAlpha: 1,
              y: 0,
              clipPath: "inset(0% 0% 0% 0% round 12px)",
              duration: 0.36,
              ease: "power3.out",
              clearProps: "transform,clipPath,opacity,visibility",
              onComplete: scheduleRefresh
            }
          );
        } else {
          if (el.classList.contains("hidden")) return;
          gsap.to(el, {
            autoAlpha: 0,
            y: -8,
            clipPath: "inset(0% 0% 100% 0% round 12px)",
            duration: 0.22,
            ease: "power2.in",
            onComplete: () => {
              el.classList.add("hidden");
              gsap.set(el, { clearProps: "all" });
              scheduleRefresh();
            }
          });
        }
      }

      function animateTableRows(tbody, expandedGroupKey) {
        if (!enabled || !hasGsap() || !tbody) return;
        const gsap = window.gsap;
        if (expandedGroupKey) {
          const children = Array.from(tbody.querySelectorAll("tr.child-row")).filter(
            (tr) => tr.dataset.parentGroup === expandedGroupKey
          );
          if (children.length) {
            gsap.fromTo(
              children.slice(0, 16),
              { y: -8, autoAlpha: 0 },
              {
                y: 0,
                autoAlpha: 1,
                duration: 0.28,
                stagger: 0.028,
                ease: "power2.out",
                clearProps: "transform,opacity,visibility",
                overwrite: "auto"
              }
            );
          }
          scheduleRefresh();
          return;
        }
        const rows = Array.from(tbody.querySelectorAll("tr")).slice(0, 18);
        if (!rows.length) return;
        gsap.fromTo(
          rows,
          { y: 10, autoAlpha: 0 },
          {
            y: 0,
            autoAlpha: 1,
            duration: 0.32,
            stagger: 0.018,
            ease: "power2.out",
            clearProps: "transform,opacity,visibility",
            overwrite: "auto"
          }
        );
        scheduleRefresh();
      }

      function popStar(btn) {
        if (!enabled || !hasGsap() || !btn) return;
        const gsap = window.gsap;
        const svg = btn.querySelector("svg");
        if (svg) {
          gsap.fromTo(
            svg,
            { scale: 0.68, rotation: -16 },
            { scale: 1, rotation: 0, duration: 0.42, ease: "back.out(2.6)", clearProps: "transform" }
          );
        }
        const starChip = document.getElementById("btn-starred-only");
        if (starChip) {
          gsap.fromTo(
            starChip,
            { scale: 1.05 },
            { scale: 1, duration: 0.28, ease: "power2.out", clearProps: "transform" }
          );
        }
      }

      function pulseStatus(el) {
        if (!enabled || !hasGsap() || !el) return;
        window.gsap.fromTo(
          el,
          { autoAlpha: 0.45, y: -3 },
          { autoAlpha: 1, y: 0, duration: 0.28, ease: "power2.out", clearProps: "transform,opacity,visibility" }
        );
      }

      function animateTrendChart(svg, plotW) {
        if (!enabled || !hasGsap() || !svg) return;
        const gsap = window.gsap;
        const tl = gsap.timeline();
        const holBands = svg.querySelectorAll(".chart-hol-band");
        const clipRect = svg.querySelector("#trend-clip-rect");
        const markers = svg.querySelectorAll(".pt-marker");

        if (holBands.length) {
          tl.fromTo(holBands, { opacity: 0 }, { opacity: 1, duration: 0.36, stagger: 0.03, ease: "power2.out" }, 0);
        }
        if (clipRect) {
          tl.fromTo(clipRect, { attr: { width: 0 } }, { attr: { width: plotW }, duration: 0.82, ease: "power2.inOut" }, 0.04);
        }
        if (markers.length) {
          tl.fromTo(
            markers,
            { scale: 0, autoAlpha: 0, transformOrigin: "50% 50%" },
            {
              scale: 1,
              autoAlpha: 1,
              duration: 0.34,
              stagger: { amount: 0.34, from: "start" },
              ease: "back.out(1.7)"
            },
            0.22
          );
        }
      }

      function moveChartTooltip(tooltip, x, y, wasVisible) {
        if (!tooltip) return;
        if (!enabled || !hasGsap()) {
          tooltip.style.transform = `translate3d(${x}px, ${y}px, 0)`;
          tooltip.classList.add("visible");
          return;
        }
        const gsap = window.gsap;
        if (!tipXTo || !tipYTo) {
          tipXTo = gsap.quickTo(tooltip, "x", { duration: 0.2, ease: "power3.out" });
          tipYTo = gsap.quickTo(tooltip, "y", { duration: 0.2, ease: "power3.out" });
        }
        if (!wasVisible) {
          gsap.set(tooltip, { x, y });
          tooltip.classList.add("visible");
          gsap.fromTo(
            tooltip,
            { autoAlpha: 0, scale: 0.95 },
            { autoAlpha: 1, scale: 1, duration: 0.2, ease: "power2.out", overwrite: "auto" }
          );
        } else {
          tipXTo(x);
          tipYTo(y);
        }
      }

      function hideChartTooltip(tooltip) {
        if (!tooltip) return;
        tooltip.classList.remove("visible");
        if (enabled && hasGsap()) {
          window.gsap.to(tooltip, { autoAlpha: 0, scale: 0.96, duration: 0.16, ease: "power2.in", overwrite: "auto" });
        }
      }

      function hoverChartMarker(el, active) {
        if (!enabled || !hasGsap() || !el) return;
        window.gsap.to(el, {
          scale: active ? 1.55 : 1,
          transformOrigin: "50% 50%",
          duration: active ? 0.2 : 0.24,
          ease: active ? "back.out(2.2)" : "power2.out",
          overwrite: "auto"
        });
      }

      return {
        init,
        rollNumber,
        bindHeroRows,
        animateHeroUpdate,
        setHeroCity,
        bindCityCards,
        settleCityCards,
        pulseCityCard,
        scrollToWellOnMobile,
        toggleDrawer,
        animateTableRows,
        popStar,
        pulseStatus,
        animateTrendChart,
        moveChartTooltip,
        hideChartTooltip,
        hoverChartMarker,
        scheduleRefresh
      };
    })();

    let _isBooted = false;
    let _renderedCityOrderKey = "";

    /* Hero Toggles */
    const btnBaggage = document.getElementById("btn-baggage");
    btnBaggage.addEventListener("click", () => {
      state.includeBaggage = !state.includeBaggage;
      btnBaggage.setAttribute("aria-pressed", String(state.includeBaggage));
      btnBaggage.textContent = state.includeBaggage
        ? `含 20kg 行李實付 (+${BAGGAGE_FEE.toLocaleString("zh-TW")})`
        : "目前顯示：手提裸價 (點此加行李)";
      state.page = 1;
      renderAll({ animateHero: true, animateRows: true });
    });

    const btnNoRedEye = document.getElementById("btn-no-redeye");
    btnNoRedEye.addEventListener("click", () => {
      state.excludeRedEye = !state.excludeRedEye;
      btnNoRedEye.setAttribute("aria-pressed", String(state.excludeRedEye));
      state.page = 1;
      renderAll({ animateHero: true, animateRows: true });
    });

    /* Smoked Glass Top-3 Panel */
    function renderHeroSteals(pool, animate = false) {
      const prevPrices = Array.from(document.querySelectorAll("#hero-grid .gr-price")).map((el) =>
        Number(el.dataset.val)
      );
      const dealsPool = pool.filter((e) => e.isValueDeal);
      const sourcePool = dealsPool.length ? dealsPool : pool;
      const hasDeals = dealsPool.length > 0;
      document.getElementById("hero-panel-title").textContent = hasDeals
        ? "本期 3 張必搶神票"
        : "暫無達標特價 · 參考最低價";
      document.getElementById("hero-mode-hint").textContent = state.includeBaggage
        ? `廉航含行李 +${BAGGAGE_FEE.toLocaleString("zh-TW")}`
        : "未含行李裸價";

      const used = new Set();
      const picks = [];

      const invPool = sourcePool.filter((e) => e.isInv);
      if (invPool.length) {
        invPool.sort((a, b) => (Number(a.o.is_red_eye) - Number(b.o.is_red_eye)) || (b.invDiff - a.invDiff) || (a.price - b.price));
        const p = invPool[0];
        const target = p.o.min_lcc_airline || "廉航";
        picks.push({ tag: `傳航比${target}省 ${fmtDollar(p.invDiff)}`, ev: p, primary: true });
        used.add(p.o.deal_key);
      }

      const holPool = sourcePool.filter((e) => !used.has(e.o.deal_key) && e.o.trip_category === "holiday" && e.o.pto_days <= 2);
      if (holPool.length) {
        holPool.sort((a, b) => (Number(a.o.is_red_eye) - Number(b.o.is_red_eye)) || (a.tierRank - b.tierRank) || (b.savePct - a.savePct) || (a.price - b.price));
        const p = holPool[0];
        const hShort = p.o.holiday_label.replace(/（\d+天）/, "");
        picks.push({ tag: `${hShort} 請 ${p.o.pto_days} 休 ${p.o.total_days}`, ev: p, primary: picks.length === 0 });
        used.add(p.o.deal_key);
      }

      const cleanPool = sourcePool.filter((e) => !used.has(e.o.deal_key) && !e.o.is_red_eye);
      const rest = cleanPool.length ? cleanPool : sourcePool.filter((e) => !used.has(e.o.deal_key));
      if (rest.length) {
        rest.sort((a, b) => (a.tierRank - b.tierRank) || (b.savePct - a.savePct) || (a.price - b.price));
        picks.push({
          tag: hasDeals ? (cleanPool.length ? "免紅眼破盤低價" : "全場最低") : "本場參考最低",
          ev: rest[0],
          primary: picks.length === 0
        });
      }

      document.getElementById("hero-grid").innerHTML = picks.map(({ tag, ev, primary }) => {
        const o = ev.o;
        const btnCls = primary ? "btn-primary" : "btn-glass-outline";
        return `
          <article class="glass-row">
            <div>
              <div class="gr-tag">${esc(tag)}</div>
              <div class="gr-route">${esc(o.origin)} → ${esc(o.dest)} ${esc(o.dest_city_name)}，${esc(o.airline_name)}</div>
              <div class="gr-sub">${shortDate(o.depart_date)} ${shortDate(o.return_date)} (請 ${o.pto_days} 休 ${o.total_days})</div>
            </div>
            <div class="gr-price-box">
              <div class="gr-price" data-val="${ev.price}">${fmtDollar(ev.price)}</div>
              ${ev.saveAmt > 0 ? `<div class="gr-save">${ev.foldLabel} 省 ${fmtDollar(ev.saveAmt)}</div>` : ""}
            </div>
            <div class="gr-actions">
              <a class="${btnCls}" href="${esc(safeUrl(o.booking_url))}" target="_blank" rel="noopener noreferrer">Google 訂票</a>
              <div class="gr-compare">
                <a class="gr-sub-link" href="${esc(safeUrl(o.skyscanner_url))}" target="_blank" rel="noopener noreferrer">Skyscanner</a>
                <a class="gr-sub-link" href="${esc(safeUrl(o.tripcom_url))}" target="_blank" rel="noopener noreferrer">Trip.com</a>
              </div>
            </div>
          </article>
        `;
      }).join("");

      if (animate) Motion.animateHeroUpdate(prevPrices);
      else Motion.bindHeroRows();
    }

    function syncCitySelectionUi(clickedCard) {
      Motion.settleCityCards();
      const strip = document.getElementById("city-strip");
      strip.classList.toggle("has-selection", Boolean(state.city));
      strip.querySelectorAll(".dc-card").forEach((b) => {
        b.setAttribute("aria-pressed", String(b.dataset.city === state.city));
      });
      if (clickedCard && state.city) Motion.pulseCityCard(clickedCard);
      Motion.setHeroCity(state.city);
    }

    /* 7-City Atmospheric Photo Strip */
    function renderCityStrip(pool) {
      const byCity = new Map();
      pool.forEach((ev) => {
        const c = ev.o.dest_city_name;
        if (!byCity.has(c)) byCity.set(c, []);
        byCity.get(c).push(ev);
      });

      const cards = Array.from(byCity.entries()).map(([city, items]) => {
        const best = items.reduce((a, b) => (a.price <= b.price ? a : b));
        return { city, best };
      }).sort((a, b) => a.best.price - b.best.price);

      const strip = document.getElementById("city-strip");
      const orderKey = cards.map((c) => c.city).join("|");

      if (_renderedCityOrderKey === orderKey && strip.children.length === cards.length) {
        cards.forEach(({ city, best }) => {
          const card = Array.from(strip.children).find((el) => el.dataset.city === city);
          if (!card) return;
          card.setAttribute("aria-pressed", String(state.city === city));
          const priceEl = card.querySelector(".dc-price");
          const airEl = card.querySelector(".dc-air");
          if (priceEl) {
            const prev = Number(priceEl.dataset.val);
            Motion.rollNumber(priceEl, Number.isFinite(prev) ? prev : best.price, best.price, 0.5);
          }
          if (airEl) airEl.textContent = best.o.airline_name;
        });
        strip.classList.toggle("has-selection", Boolean(state.city));
        Motion.setHeroCity(state.city);
        return;
      }

      const prevCityPrices = new Map();
      strip.querySelectorAll(".dc-card").forEach((c) => {
        const p = c.querySelector(".dc-price");
        if (p && p.dataset.val) prevCityPrices.set(c.dataset.city, Number(p.dataset.val));
      });

      _renderedCityOrderKey = orderKey;
      strip.classList.toggle("has-selection", Boolean(state.city));
      strip.innerHTML = cards.map(({ city, best }) => {
        const ph = CITY_PHOTOS[city] || CITY_PHOTOS["大阪"] || { url: "", alt: city };
        return `
          <button class="dc-card" type="button" data-city="${esc(city)}" aria-pressed="${state.city === city}">
            <img src="${esc(safeUrl(ph.url))}" alt="${esc(ph.alt)}" referrerpolicy="no-referrer" loading="lazy" onerror="this.parentElement.classList.add('img-err')" />
            <span class="dc-glare" aria-hidden="true"></span>
            <div class="dc-content">
              <div class="dc-city">${esc(city)}</div>
              <div class="dc-price" data-val="${best.price}">${fmtDollar(best.price)}</div>
              <div class="dc-air">${esc(best.o.airline_name)}</div>
            </div>
          </button>
        `;
      }).join("");

      strip.querySelectorAll(".dc-card").forEach((btn) => {
        if (prevCityPrices.has(btn.dataset.city)) {
          const pEl = btn.querySelector(".dc-price");
          const target = Number(pEl.dataset.val);
          const prev = prevCityPrices.get(btn.dataset.city);
          if (prev !== target) Motion.rollNumber(pEl, prev, target, 0.5);
        }
        btn.addEventListener("click", () => {
          const picked = btn.dataset.city;
          state.city = state.city === picked ? "" : picked;
          if (state.city) state.chartCity = state.city;
          state.page = 1;
          syncCitySelectionUi(btn);
          renderTableSection(getBasePool(), { animateRows: true });
          if (!chartDrawer.classList.contains("hidden")) renderTrendChart();
          if (state.city) Motion.scrollToWellOnMobile();
        });
      });

      Motion.bindCityCards();
      Motion.setHeroCity(state.city);
    }

    /* Controls Binding */
    const chipDeals = document.getElementById("chip-deals");
    chipDeals.addEventListener("click", () => {
      state.dealsOnly = !state.dealsOnly;
      chipDeals.setAttribute("aria-pressed", String(state.dealsOnly));
      state.page = 1;
      renderTableSection(getBasePool(), { animateRows: true });
    });

    const chipInv = document.getElementById("chip-inv");
    chipInv.addEventListener("click", () => {
      state.invOnly = !state.invOnly;
      chipInv.setAttribute("aria-pressed", String(state.invOnly));
      state.page = 1;
      renderTableSection(getBasePool(), { animateRows: true });
    });

    const chipHol = document.getElementById("chip-hol");
    const holDrawer = document.getElementById("holiday-drawer");
    chipHol.addEventListener("click", () => {
      state.holidayOpen = !state.holidayOpen;
      chipHol.setAttribute("aria-pressed", String(state.holidayOpen));
      if (holDrawer) Motion.toggleDrawer(holDrawer, state.holidayOpen);
      if (!state.holidayOpen) state.holidayKeyword = "";
      state.page = 1;
      renderTableSection(getBasePool(), { animateRows: true });
    });

    document.querySelectorAll("#holiday-chips .w-chip").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.holidayKeyword = btn.dataset.lw;
        document.querySelectorAll("#holiday-chips .w-chip").forEach((b) => {
          b.setAttribute("aria-pressed", String(b.dataset.lw === state.holidayKeyword));
        });
        state.page = 1;
        renderTableSection(getBasePool(), { animateRows: true });
      });
    });

    const chipLowPto = document.getElementById("chip-low-pto");
    chipLowPto.addEventListener("click", () => {
      state.lowPtoOnly = !state.lowPtoOnly;
      chipLowPto.setAttribute("aria-pressed", String(state.lowPtoOnly));
      state.page = 1;
      renderTableSection(getBasePool(), { animateRows: true });
    });

    const btnStarOnly = document.getElementById("btn-starred-only");
    btnStarOnly.addEventListener("click", () => {
      state.starredOnly = !state.starredOnly;
      btnStarOnly.setAttribute("aria-pressed", String(state.starredOnly));
      state.page = 1;
      renderTableSection(getBasePool(), { animateRows: true });
    });

    const btnGroupDates = document.getElementById("btn-group-dates");
    btnGroupDates.addEventListener("click", () => {
      state.groupDates = !state.groupDates;
      btnGroupDates.setAttribute("aria-pressed", String(state.groupDates));
      state.page = 1;
      renderTableSection(getBasePool(), { animateRows: true });
    });

    const btnToggleChart = document.getElementById("btn-toggle-chart");
    const chartDrawer = document.getElementById("chart-drawer");
    btnToggleChart.addEventListener("click", () => {
      const opening = chartDrawer.classList.contains("hidden");
      btnToggleChart.setAttribute("aria-expanded", String(opening));
      Motion.toggleDrawer(chartDrawer, opening, () => {
        renderTrendChart();
      });
    });

    const btnMore = document.getElementById("btn-more-filters");
    const moreDrawer = document.getElementById("more-filters-drawer");
    btnMore.addEventListener("click", () => {
      const opening = moreDrawer.classList.contains("hidden");
      btnMore.setAttribute("aria-expanded", String(opening));
      Motion.toggleDrawer(moreDrawer, opening);
    });

    function updateMoreFiltersBadge() {
      const count = [state.search, state.airline, state.carrier, state.origin, state.tierFilter].filter(Boolean).length;
      const badge = document.getElementById("more-count-badge");
      if (badge) badge.textContent = count > 0 ? ` · ${count}` : "";
    }

    function syncSortIndicators() {
      document.querySelectorAll("button.sort-btn").forEach((b) => {
        const ind = b.querySelector(".sort-ind");
        if (ind) ind.textContent = b.dataset.sort === state.sortKey ? (state.sortDir === "asc" ? "↑" : "↓") : "";
      });
      const mobileSort = document.getElementById("mobile-sort");
      if (mobileSort) {
        const val = `${state.sortKey}:${state.sortDir}`;
        if (Array.from(mobileSort.options).some((opt) => opt.value === val)) mobileSort.value = val;
      }
    }

    function bindInput(id, key, debounceMs = 0) {
      const el = document.getElementById(id);
      let timer = null;
      const apply = () => {
        state[key] = el.value.trim();
        state.page = 1;
        updateMoreFiltersBadge();
        renderTableSection(getBasePool(), { animateRows: true });
      };
      el.addEventListener(el.tagName === "INPUT" ? "input" : "change", () => {
        if (debounceMs > 0) {
          clearTimeout(timer);
          timer = setTimeout(apply, debounceMs);
        } else {
          apply();
        }
      });
    }
    bindInput("f-search", "search", 150);
    bindInput("f-airline", "airline");
    bindInput("f-carrier", "carrier");
    bindInput("f-origin", "origin");
    bindInput("f-tier", "tierFilter");

    document.getElementById("btn-reset").addEventListener("click", () => {
      Object.assign(state, {
        dealsOnly: true, invOnly: false, holidayOpen: false, holidayKeyword: "",
        lowPtoOnly: false, starredOnly: false, city: "", search: "", airline: "",
        carrier: "", origin: "", tierFilter: "", sortKey: "price", sortDir: "asc", page: 1
      });
      ["f-search", "f-airline", "f-carrier", "f-origin", "f-tier"].forEach((id) => (document.getElementById(id).value = ""));
      chipDeals.setAttribute("aria-pressed", "true");
      chipInv.setAttribute("aria-pressed", "false");
      chipHol.setAttribute("aria-pressed", "false");
      chipLowPto.setAttribute("aria-pressed", "false");
      btnStarOnly.setAttribute("aria-pressed", "false");
      document.querySelectorAll("#holiday-chips .w-chip").forEach((b) => {
        b.setAttribute("aria-pressed", String(b.dataset.lw === ""));
      });
      if (holDrawer) Motion.toggleDrawer(holDrawer, false);
      updateMoreFiltersBadge();
      syncSortIndicators();
      syncCitySelectionUi(null);
      renderAll({ animateHero: false, animateRows: true });
    });

    document.querySelectorAll("button.sort-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const key = btn.dataset.sort;
        if (state.sortKey === key) state.sortDir = state.sortDir === "asc" ? "desc" : "asc";
        else { state.sortKey = key; state.sortDir = "asc"; }
        syncSortIndicators();
        state.page = 1;
        renderTableSection(getBasePool(), { animateRows: true });
      });
    });

    const mobileSortEl = document.getElementById("mobile-sort");
    if (mobileSortEl) {
      mobileSortEl.addEventListener("change", () => {
        const [k, d] = mobileSortEl.value.split(":");
        state.sortKey = k || "price";
        state.sortDir = d || "asc";
        syncSortIndicators();
        state.page = 1;
        renderTableSection(getBasePool(), { animateRows: true });
      });
    }

    function updateStarCount() {
      let n = 0;
      starredSet.forEach((k) => { if (VALID_DEAL_KEYS.has(k)) n++; });
      document.getElementById("star-count").textContent = String(n);
    }
    function toggleStar(key, btnEl) {
      const nowStarred = !starredSet.has(key);
      if (nowStarred) starredSet.add(key);
      else starredSet.delete(key);
      try { localStorage.setItem(STAR_STORAGE_KEY, JSON.stringify(Array.from(starredSet))); } catch (_) {}
      updateStarCount();
      if (state.starredOnly) {
        renderTableSection(getBasePool(), { animateRows: true });
      } else if (btnEl) {
        btnEl.setAttribute("aria-pressed", String(nowStarred));
        Motion.popStar(btnEl);
      } else {
        renderTableSection(getBasePool(), { animateRows: false });
      }
    }
    function starSvg() {
      return `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/></svg>`;
    }

    /* Bone Well Flight Table */
    function renderTableSection(pool, opts = {}) {
      const { animateRows = false, expandedGroupKey = null } = opts;
      const kw = state.search.toLowerCase();

      // 先套用「除了 invOnly 與 dealsOnly 之外」的所有情境條件，讓「傳航比廉航便宜 (N)」的數字 100% 反映點下去能看到的筆數
      const contextPool = pool.filter((ev) => {
        const o = ev.o;
        if (state.city && o.dest_city_name !== state.city) return false;
        if (state.holidayOpen && o.trip_category !== "holiday") return false;
        if (state.holidayKeyword && !o.holiday_label.includes(state.holidayKeyword)) return false;
        if (state.lowPtoOnly && o.pto_days > 2) return false;
        if (state.starredOnly && !starredSet.has(o.deal_key)) return false;
        if (state.airline && o.airline_name !== state.airline) return false;
        if (state.carrier && o.carrier_type !== state.carrier) return false;
        if (state.origin && o.origin !== state.origin) return false;
        if (state.tierFilter === "S" && ev.tier !== "S") return false;
        if (state.tierFilter === "SA" && ev.tier !== "S" && ev.tier !== "A") return false;
        if (kw && !o.search_hay.includes(kw)) return false;
        return true;
      });

      const invAvailable = contextPool.filter((e) => e.isInv).length;
      document.getElementById("inv-count").textContent = String(invAvailable);

      const filtered = contextPool.filter((ev) => {
        if (state.invOnly) return ev.isInv;
        if (state.dealsOnly && !ev.isValueDeal) return false;
        return true;
      });

      const dir = state.sortDir === "asc" ? 1 : -1;
      const compareEv = (a, b) => {
        if (state.sortKey === "depart_date") return a.o.depart_date.localeCompare(b.o.depart_date) * dir;
        if (state.sortKey === "pto_days") return ((a.o.pto_days - b.o.pto_days) || (a.price - b.price)) * dir;
        return ((a.price - b.price) || (a.o.pto_days - b.o.pto_days)) * dir;
      };

      let units = [];
      if (state.groupDates && !state.starredOnly) {
        const map = new Map();
        filtered.forEach((ev) => {
          const gKey = `${ev.o.origin}|${ev.o.dest}|${ev.o.airline_name}`;
          if (!map.has(gKey)) map.set(gKey, []);
          map.get(gKey).push(ev);
        });
        map.forEach((items, gKey) => {
          // 折疊時優先以最低實付價作為代表列，確保與上方 7 城市卡片金額 100% 一致
          items.sort((a, b) => (a.price - b.price) || (a.o.pto_days - b.o.pto_days));
          units.push({ gKey, primary: items[0], extras: items.slice(1) });
        });
        units.sort((u1, u2) => compareEv(u1.primary, u2.primary));
      } else {
        filtered.sort(compareEv);
        units = filtered.map((ev) => ({ gKey: ev.o.deal_key, primary: ev, extras: [] }));
      }

      const totalUnits = units.length;
      const totalPages = Math.max(1, Math.ceil(totalUnits / PAGE_SIZE));
      state.page = Math.min(state.page, totalPages);
      const start = (state.page - 1) * PAGE_SIZE;
      const pageUnits = units.slice(start, start + PAGE_SIZE);

      const sCnt = filtered.filter((x) => x.tier === "S").length;
      const statusEl = document.getElementById("result-status");
      const nextStatus = `${filtered.length.toLocaleString("zh-TW")} 筆航班，必搶 ${sCnt} 筆`;
      const statusChanged = statusEl.textContent !== nextStatus;
      statusEl.textContent = nextStatus;
      if (animateRows && statusChanged) Motion.pulseStatus(statusEl);
      document.getElementById("empty-state").classList.toggle("hidden", totalUnits > 0);

      function renderRowHtml(ev, isChild, gKey, extraCount) {
        const o = ev.o;
        const isStarred = starredSet.has(o.deal_key);
        const holShort = o.holiday_label.replace(/（\d+天）/, "");

        let flag = "";
        if (o.is_deal && o.is_historical_low_90d) flag = `<span class="w-mark-s">90天新低</span>`;
        else if (o.is_deal && o.is_single_day_plunge) flag = `<span class="w-mark-s">跳水 -${fmtDollar(o.single_day_drop_twd)}</span>`;
        else if (o.is_deal && o.is_google_fsc_breakthrough) flag = `<span class="w-mark-s">打穿Google低價</span>`;
        else if (o.is_deal && o.is_google_62d_low && ev.tier === "S") flag = `<span class="w-mark-s">62天最低</span>`;
        else if (ev.tier === "S") flag = `<span class="w-mark-s">必搶</span>`;
        else if (ev.isInv) {
          const invTarget = o.min_lcc_airline ? `比${esc(o.min_lcc_airline)}省 ${fmtDollar(ev.invDiff)}` : `倒贏廉航 ${fmtDollar(ev.invDiff)}`;
          flag = `<span class="w-mark-outline">${invTarget}</span>`;
        }

        const isExp = expandedGroups.has(gKey);
        const expandBtn = (!isChild && extraCount > 0)
          ? `<div><button class="expand-btn" type="button" data-group="${esc(gKey)}" aria-expanded="${isExp}">${isExp ? "收合日期" : `+${extraCount} 個日期`}</button></div>`
          : "";

        const destHol = o.dest_holidays.length ? ` (${esc(o.dest_holidays[0])})` : "";
        const timeMark = o.is_red_eye ? `<span class="w-mark-outline">紅眼</span>` : "";
        const arrPart = o.arrival_time && o.arrival_time !== "--:--" ? `→${esc(o.arrival_time)}` : "";
        const durPart = o.duration_minutes > 0 ? ` (${fmtDuration(o.duration_minutes)})` : "";
        const ctypeZh = o.carrier_type === "lcc" ? "廉航" : (o.carrier_type === "fsc" ? "傳航" : "未分類");
        const saveSub = ev.refPrice > ev.price && ev.saveAmt > 0
          ? `<div class="cell-sub"><span class="price-strike">${fmtDollar(ev.refPrice)}</span><span class="save-strong">${ev.foldLabel} 省 ${fmtDollar(ev.saveAmt)}</span></div>`
          : (ev.bagAdded ? `<div class="cell-sub">含行李估</div>` : "");
        const googleSub = o.google_note
          ? `<div class="cell-sub" style="color:${o.google_note.includes("高檔") ? "#b45309" : "#0f766e"};">${esc(o.google_note)}</div>`
          : "";

        return `
          <tr class="${isChild ? "child-row" : ""}"${isChild ? ` data-parent-group="${esc(gKey)}"` : ""}>
            <td class="col-route">
              <div class="route-wrap">
                <button class="star-btn" type="button" data-star="${esc(o.deal_key)}" aria-pressed="${isStarred}" aria-label="收藏 ${esc(o.dest_city_name)} ${esc(o.airline_name)}">${starSvg()}</button>
                <div class="route-info">
                  <span class="route-title"><span class="cell-main">${esc(o.origin)} → ${esc(o.dest)}</span><span class="cell-sub">${esc(o.dest_city_name)}</span></span>
                  ${flag}
                </div>
              </div>
            </td>
            <td class="col-airline">
              <div class="cell-main">${esc(o.airline_name)}</div>
              <div class="cell-sub">${ctypeZh} ${esc(o.depart_time)}${arrPart}${durPart}${timeMark}</div>
            </td>
            <td class="nowrap col-dates">
              <div>${shortDate(o.depart_date)} ${shortDate(o.return_date)}</div>
              ${expandBtn}
            </td>
            <td class="col-pto">
              <div class="cell-main nowrap">請 ${o.pto_days} 休 ${o.total_days}</div>
              <div class="cell-sub">${esc(holShort)}${destHol}</div>
            </td>
            <td class="num-col col-price">
              <div class="price-fig">${fmtDollar(ev.price)}</div>
              ${saveSub}
              ${googleSub}
            </td>
            <td class="num-col col-actions">
              <div class="action-stack">
                <a class="w-link" href="${esc(safeUrl(o.booking_url))}" target="_blank" rel="noopener noreferrer">Google 訂票</a>
                <div class="compare-links">
                  <a class="w-sub-link" href="${esc(safeUrl(o.skyscanner_url))}" target="_blank" rel="noopener noreferrer">Skyscanner</a>
                  <a class="w-sub-link" href="${esc(safeUrl(o.tripcom_url))}" target="_blank" rel="noopener noreferrer">Trip.com</a>
                </div>
              </div>
            </td>
          </tr>
        `;
      }

      const htmlParts = [];
      pageUnits.forEach((u) => {
        htmlParts.push(renderRowHtml(u.primary, false, u.gKey, u.extras.length));
        if (u.extras.length && expandedGroups.has(u.gKey)) {
          u.extras.forEach((childEv) => htmlParts.push(renderRowHtml(childEv, true, u.gKey, 0)));
        }
      });

      const tbody = document.getElementById("offers-tbody");
      tbody.innerHTML = htmlParts.join("");

      document.getElementById("pager-info").textContent =
        totalUnits === 0 ? "" : `第 ${state.page} / ${totalPages} 頁 (${totalUnits} 列)`;
      document.getElementById("prev-page").disabled = state.page <= 1;
      document.getElementById("next-page").disabled = state.page >= totalPages;

      if (expandedGroupKey) Motion.animateTableRows(tbody, expandedGroupKey);
      else if (animateRows) Motion.animateTableRows(tbody, null);
    }

    document.getElementById("offers-tbody").addEventListener("click", (evt) => {
      const starBtn = evt.target.closest(".star-btn");
      if (starBtn) {
        toggleStar(starBtn.dataset.star, starBtn);
        return;
      }
      const expandBtn = evt.target.closest(".expand-btn");
      if (expandBtn) {
        const gk = expandBtn.dataset.group;
        const opening = !expandedGroups.has(gk);
        if (opening) expandedGroups.add(gk);
        else expandedGroups.delete(gk);
        renderTableSection(getBasePool(), { animateRows: false, expandedGroupKey: opening ? gk : null });
      }
    });

    document.getElementById("prev-page").addEventListener("click", () => {
      if (state.page > 1) {
        state.page--;
        renderTableSection(getBasePool(), { animateRows: true });
      }
    });
    document.getElementById("next-page").addEventListener("click", () => {
      state.page++;
      renderTableSection(getBasePool(), { animateRows: true });
    });

    /* Collapsible 3-Month Trend Chart */
    function renderTrendChart() {
      const pool = getBasePool();
      const cities = Array.from(new Set(pool.map((e) => e.o.dest_city_name)));
      if (!cities.includes(state.chartCity) && cities.length) state.chartCity = cities[0];

      const tabs = document.getElementById("chart-city-tabs");
      tabs.innerHTML = cities.map((c) => `
        <button class="w-chip" type="button" data-cc="${esc(c)}" aria-pressed="${state.chartCity === c}">${esc(c)}</button>
      `).join("");
      tabs.querySelectorAll(".w-chip").forEach((b) => {
        b.addEventListener("click", () => { state.chartCity = b.dataset.cc; renderTrendChart(); });
      });

      const svg = document.getElementById("trend-svg");
      const summaryEl = document.getElementById("chart-summary-text");
      const tooltip = document.getElementById("chart-tooltip");
      tooltip.classList.remove("visible");

      const cityItems = pool.filter((e) => e.o.dest_city_name === state.chartCity);
      if (!cityItems.length) { svg.innerHTML = ""; summaryEl.textContent = ""; return; }

      // 單趟 O(N) 聚合每日最低價與連假標記，消除 O(D*N) 巢狀 filter/sort
      const byDate = new Map();
      cityItems.forEach((ev) => {
        const d = ev.o.depart_date;
        let rec = byDate.get(d);
        if (!rec) {
          rec = { lcc: null, fsc: null, isHoliday: false };
          byDate.set(d, rec);
        }
        if (ev.o.trip_category === "holiday") rec.isHoliday = true;
        if (ev.o.carrier_type === "lcc" && (!rec.lcc || ev.price < rec.lcc.price)) rec.lcc = ev;
        else if (ev.o.carrier_type === "fsc" && (!rec.fsc || ev.price < rec.fsc.price)) rec.fsc = ev;
      });

      const dates = Array.from(byDate.keys()).sort();
      const lccPts = [], fscPts = [], allP = [];
      dates.forEach((d, idx) => {
        const rec = byDate.get(d);
        if (rec.lcc) { lccPts.push({ idx, ev: rec.lcc }); allP.push(rec.lcc.price); }
        if (rec.fsc) { fscPts.push({ idx, ev: rec.fsc }); allP.push(rec.fsc.price); }
      });

      const minP = Math.floor((Math.min(...allP) * 0.9) / 500) * 500;
      const maxP = Math.ceil((Math.max(...allP) * 1.08) / 500) * 500;
      const rangeP = Math.max(1000, maxP - minP);
      const W = 980, H = 240, padL = 64, padR = 20, padT = 16, padB = 32;
      const plotW = W - padL - padR, plotH = H - padT - padB;
      const xOf = (idx) => dates.length === 1 ? padL + plotW / 2 : padL + (idx / (dates.length - 1)) * plotW;
      const yOf = (p) => padT + (1 - (p - minP) / rangeP) * plotH;

      let html = `
        <defs>
          <clipPath id="trend-reveal-clip">
            <rect id="trend-clip-rect" x="${padL}" y="${padT - 8}" width="${plotW}" height="${plotH + 16}" />
          </clipPath>
          <linearGradient id="lcc-area-grad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stop-color="var(--color-well-link)" stop-opacity="0.16" />
            <stop offset="100%" stop-color="var(--color-well-link)" stop-opacity="0.0" />
          </linearGradient>
        </defs>
      `;
      dates.forEach((d, idx) => {
        if (byDate.get(d).isHoliday) {
          const cx = xOf(idx), bw = Math.max(16, plotW / Math.max(dates.length, 12));
          html += `<rect class="chart-hol-band" x="${(cx - bw / 2).toFixed(1)}" y="${padT}" width="${bw.toFixed(1)}" height="${plotH}" fill="var(--color-well-hol)"/>`;
        }
      });
      for (let i = 0; i <= 4; i++) {
        const val = Math.round(minP + (rangeP * i) / 4), y = yOf(val);
        html += `<line x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}" stroke="var(--color-well-rule)" stroke-width="1"/>`;
        html += `<text x="${padL - 8}" y="${(y + 4).toFixed(1)}" text-anchor="end" font-size="11" fill="var(--color-well-muted)">$${val.toLocaleString("zh-TW")}</text>`;
      }
      const step = Math.max(1, Math.ceil(dates.length / 9));
      dates.forEach((d, idx) => {
        if (idx % step === 0 || idx === dates.length - 1) {
          html += `<text x="${xOf(idx).toFixed(1)}" y="${H - 8}" text-anchor="middle" font-size="11" fill="var(--color-well-muted)">${d.slice(5)}</text>`;
        }
      });
      html += `<g clip-path="url(#trend-reveal-clip)">`;
      if (lccPts.length > 1) {
        const lccPath = lccPts.map((p, i) => `${i === 0 ? "M" : "L"}${xOf(p.idx).toFixed(1)},${yOf(p.ev.price).toFixed(1)}`).join(" ");
        const firstX = xOf(lccPts[0].idx).toFixed(1);
        const lastX = xOf(lccPts[lccPts.length - 1].idx).toFixed(1);
        const baseY = (padT + plotH).toFixed(1);
        html += `<path d="${lccPath} L${lastX},${baseY} L${firstX},${baseY} Z" fill="url(#lcc-area-grad)"/>`;
        html += `<path d="${lccPath}" fill="none" stroke="var(--color-well-link)" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/>`;
      }
      if (fscPts.length > 1) {
        html += `<path d="${fscPts.map((p, i) => `${i === 0 ? "M" : "L"}${xOf(p.idx).toFixed(1)},${yOf(p.ev.price).toFixed(1)}`).join(" ")}" fill="none" stroke="var(--color-well-ink)" stroke-width="2" stroke-dasharray="6 4" stroke-linecap="round"/>`;
      }
      html += `</g>`;
      lccPts.forEach((p, i) => {
        html += `<circle class="pt-marker" tabindex="0" data-s="lcc" data-i="${i}" cx="${xOf(p.idx).toFixed(1)}" cy="${yOf(p.ev.price).toFixed(1)}" r="4.5" fill="var(--color-well-link)" stroke="var(--color-well-card)" stroke-width="1.5" style="cursor:pointer;"/>`;
      });
      fscPts.forEach((p, i) => {
        const cx = xOf(p.idx), cy = yOf(p.ev.price);
        html += `<rect class="pt-marker" tabindex="0" data-s="fsc" data-i="${i}" x="${(cx - 4).toFixed(1)}" y="${(cy - 4).toFixed(1)}" width="8" height="8" rx="1.5" fill="var(--color-well-ink)" stroke="var(--color-well-card)" stroke-width="1.5" style="cursor:pointer;"/>`;
      });
      svg.innerHTML = html;

      const minL = lccPts.length ? Math.min(...lccPts.map((p) => p.ev.price)) : null;
      const minF = fscPts.length ? Math.min(...fscPts.map((p) => p.ev.price)) : null;
      summaryEl.textContent = `藍實線廉航最低 ${fmtDollar(minL)}，深虛線傳航最低 ${fmtDollar(minF)}`;

      Motion.animateTrendChart(svg, plotW);

      function showTip(el) {
        const pt = el.dataset.s === "lcc" ? lccPts[Number(el.dataset.i)] : fscPts[Number(el.dataset.i)];
        if (!pt) return;
        const ev = pt.ev, o = ev.o;
        const wasVisible = tooltip.classList.contains("visible");
        tooltip.innerHTML = `
          <div>${esc(o.origin)} → ${esc(o.dest)} ${esc(o.airline_name)}</div>
          <div class="chart-tip-price">${fmtDollar(ev.price)}</div>
          <div>${shortDate(o.depart_date)} ${shortDate(o.return_date)}</div>
        `;
        const sr = svg.parentElement.getBoundingClientRect(), er = el.getBoundingClientRect();
        let left = er.left - sr.left + 14;
        if (left + 205 > sr.width) left = Math.max(8, er.left - sr.left - 212);
        const top = Math.max(8, er.top - sr.top - 10);
        Motion.moveChartTooltip(tooltip, left, top, wasVisible);
      }
      svg.querySelectorAll(".pt-marker").forEach((el) => {
        el.addEventListener("mouseenter", () => {
          Motion.hoverChartMarker(el, true);
          showTip(el);
        });
        el.addEventListener("focus", () => {
          Motion.hoverChartMarker(el, true);
          showTip(el);
        });
        el.addEventListener("mouseleave", () => {
          Motion.hoverChartMarker(el, false);
          Motion.hideChartTooltip(tooltip);
        });
        el.addEventListener("blur", () => {
          Motion.hoverChartMarker(el, false);
          Motion.hideChartTooltip(tooltip);
        });
      });
    }

    function renderAll(opts = {}) {
      const { animateHero = false, animateRows = false } = opts;
      const pool = getBasePool();
      updateStarCount();
      renderHeroSteals(pool, animateHero);
      renderCityStrip(pool);
      renderTableSection(pool, { animateRows });
      if (!chartDrawer.classList.contains("hidden")) renderTrendChart();
    }

    function boot() {
      if (_isBooted) return;
      _isBooted = true;
      renderAll({ animateHero: false, animateRows: false });
      Motion.init();
    }

    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", boot, { once: true });
    } else {
      boot();
    }
  </script>
</body>
</html>
"""
)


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
    """產出 Dusk 暮色攝影沉浸風格輕量 HTML 報表（正規化 JSON、原子寫入、自動清理舊報表）與 Excel 相容 CSV。"""
    reports_dir.mkdir(parents=True, exist_ok=True)
    ts = generated_at or now_taipei()
    stamp = ts.strftime("%Y%m%d_%H%M%S")

    html_path = reports_dir / f"flight_report_{stamp}.html"
    csv_path = reports_dir / f"flight_report_{stamp}.csv"
    latest_html = reports_dir / "latest.html"
    latest_csv = reports_dir / "latest.csv"

    baggage_fee = (
        lcc_baggage_estimate_twd
        if lcc_baggage_estimate_twd is not None
        else (config.general.lcc_baggage_estimate_twd if config else 2200)
    )
    exclude_redeye = config.general.exclude_redeye if config else True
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

    # 正規化雙表壓縮：大幅減少重複 URL 與冗長鍵名，讓報表體積縮減 ~90%
    trip_index: dict[tuple[str, str, str, str, str], int] = {}
    trips_table: list[list[Any]] = []
    airline_index: dict[str, int] = {}
    airlines_table: list[str] = []

    def _get_airline_idx(name: str) -> int:
        if not name:
            return -1
        idx = airline_index.get(name)
        if idx is None:
            idx = len(airlines_table)
            airline_index[name] = idx
            airlines_table.append(name)
        return idx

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
                    _extract_google_tfs_or_url(o.booking_url),
                ]
            )

        a_idx = _get_airline_idx(o.airline_name)
        lcc_idx = _get_airline_idx(item.fsc_inversion_lcc_airline) if item.fsc_inversion_lcc_airline else -1
        _, _, is_red_eye = classify_departure_slot(o.depart_time)

        flags = 0
        if item.is_deal:
            flags |= 1
        if item.is_below_threshold:
            flags |= 2
        if is_red_eye:
            flags |= 4
        if item.is_historical_low_90d:
            flags |= 8
        if item.is_p5_90d:
            flags |= 16
        if item.is_single_day_plunge:
            flags |= 32
        if o.stops == 0:
            flags |= 64
        if item.is_google_62d_low:
            flags |= 128
        if item.is_google_fsc_breakthrough:
            flags |= 256

        ref_bare = item.bare_ref_price or o.price
        ref_bag = item.market_ref_price or item.effective_price or o.price
        tier_bag = item.tier
        tier_bare = item.tier_bare if item.tier_bare != "none" or not item.is_deal else item.tier

        compact_offers.append(
            [
                t_idx,
                a_idx,
                o.carrier_type,
                o.depart_time,
                o.arrival_time,
                o.duration_minutes,
                o.price,
                item.baggage_fee_added,
                ref_bare,
                ref_bag,
                item.fsc_inversion_bare_diff,
                item.fsc_inversion_diff,
                lcc_idx,
                tier_bag,
                tier_bare,
                item.single_day_drop_twd,
                flags,
                item.google_insight_note,
            ]
        )

    payload = {
        "trips": trips_table,
        "airlines": airlines_table,
        "offers": compact_offers,
        "city_photos": CITY_PHOTOS,
        "baggage_fee": baggage_fee,
        "exclude_redeye": exclude_redeye,
        "max_pto_days": max_pto_days,
    }

    rendered = _HTML_TEMPLATE.render(
        generated_at=ts.strftime("%Y-%m-%d %H:%M"),
        hero_photo_url=_sanitize_url(HERO_PHOTO_URL),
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
        _, slot_label, _ = classify_departure_slot(item.offer.depart_time)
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
                    item.offer.depart_time,
                    item.offer.arrival_time,
                    slot_label,
                    item.offer.duration_minutes,
                    item.offer.price,
                    item.effective_price or item.offer.price,
                    item.threshold_price,
                    item.savings_vs_threshold,
                    round(item.avg_price_30d) if item.avg_price_30d else "",
                    "、".join(item.calendar_info.dest_holidays),
                    _sanitize_url(item.offer.booking_url),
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
