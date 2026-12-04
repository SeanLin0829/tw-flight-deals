"""產出 Hallmark Dusk 暮色攝影沉浸風格互動式 HTML 報表（滿版黃昏攝影、煙燻玻璃神票面板、7 城市電影感攝影卡、骨白高可讀航班清單）與 Excel 相容 CSV。"""

from __future__ import annotations

import csv
import json
import shutil
import statistics
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

from jinja2 import Template

from src.analyzer import AnalysisResult
from src.calendar_utils import LongWeekend
from src.config_loader import AppConfig

# 精選 Wikimedia Commons CC 授權實景攝影（Hallmark 圖庫）
CITY_PHOTOS: dict[str, dict[str, str]] = {
    "大阪": {
        "url": "https://upload.wikimedia.org/wikipedia/commons/thumb/7/71/Wooden_gate_with_open_double_door_leading_to_the_garden_of_Isshinin_Buddhist_temple_in_the_compounds_of_Chion-in_Kyoto_Japan.jpg/960px-Wooden_gate_with_open_double_door_leading_to_the_garden_of_Isshinin_Buddhist_temple_in_the_compounds_of_Chion-in_Kyoto_Japan.jpg",
        "alt": "關西古寺木門與石庭小徑",
    },
    "東京": {
        "url": "https://upload.wikimedia.org/wikipedia/commons/thumb/7/71/Onta_Pottery_drying_in_the_sun.jpg/960px-Onta_Pottery_drying_in_the_sun.jpg",
        "alt": "日本陽光木架與陶藝風景",
    },
    "沖繩": {
        "url": "https://upload.wikimedia.org/wikipedia/commons/thumb/0/0b/Aerial_View%2C_A_coastline_of_Hailing_Island%2C_Yangjiang_City.jpg/960px-Aerial_View%2C_A_coastline_of_Hailing_Island%2C_Yangjiang_City.jpg",
        "alt": "碧藍島嶼海岸線俯瞰",
    },
    "首爾": {
        "url": "https://upload.wikimedia.org/wikipedia/commons/thumb/2/23/Gyedong-gil_street_with_climbing_plants_at_golden_hour_in_Seoul_South_Korea.jpg/1280px-Gyedong-gil_street_with_climbing_plants_at_golden_hour_in_Seoul_South_Korea.jpg",
        "alt": "首爾金色黃昏老街與綠意小店",
    },
    "釜山": {
        "url": "https://upload.wikimedia.org/wikipedia/commons/thumb/1/17/Newlyn_old_harbour_pier_July_2026_01.jpg/960px-Newlyn_old_harbour_pier_July_2026_01.jpg",
        "alt": "暮光下的海港碼頭與沿岸小鎮",
    },
    "福岡": {
        "url": "https://upload.wikimedia.org/wikipedia/commons/thumb/e/e2/Peterborough_%28AU%29%2C_Port_Campbell_National_Park%2C_Worm_Bay_--_2019_--_0863.jpg/960px-Peterborough_%28AU%29%2C_Port_Campbell_National_Park%2C_Worm_Bay_--_2019_--_0863.jpg",
        "alt": "金色海岸浪花與暖色岩岸",
    },
    "札幌": {
        "url": "https://upload.wikimedia.org/wikipedia/commons/thumb/0/05/Mountain_hut_Ciadinat_S%C3%ABlva.jpg/960px-Mountain_hut_Ciadinat_S%C3%ABlva.jpg",
        "alt": "白雪覆蓋的山間木屋與冬日山景",
    },
}

HERO_PHOTO_URL = CITY_PHOTOS["首爾"]["url"]


def _safe_json_for_script(obj: Any) -> str:
    """將物件序列化為可安全內嵌於 <script> 的 JSON 字串。"""
    return json.dumps(obj, ensure_ascii=False).replace("</", "<\\/")


def classify_departure_slot(depart_time: str) -> tuple[str, str, bool]:
    """依起飛時間 (HH:MM) 分類時段，回傳 (slot_key, zh_label, is_red_eye)。"""
    try:
        hour = int((depart_time or "").split(":")[0])
    except (ValueError, IndexError):
        return ("unknown", "", False)
    if 0 <= hour < 6:
        return ("red_eye", "紅眼", True)
    if 6 <= hour < 12:
        return ("morning", "早去", False)
    if 12 <= hour < 18:
        return ("afternoon", "午去", False)
    return ("evening", "晚去", False)


def _compute_percentile_rank(prices: list[int], value: int) -> int:
    """回傳 value 在 prices 中的百分位（0 = 最低點、100 = 最高點）。"""
    if len(prices) <= 1:
        return 0
    lower = sum(1 for p in prices if p < value)
    return int(round((lower / (len(prices) - 1)) * 100))


_HTML_TEMPLATE = Template(
    r"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta name="description" content="台北松山與桃園直飛日韓未來三個月特價機票看板，自動整合含行李實付價、連假請假天數與傳航倒贏廉航偵測。" />
  <title>台北飛日韓特價機票</title>
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link href="https://fonts.googleapis.com/css2?family=Wix+Madefor+Display:wght@500;600;700&display=swap" rel="stylesheet" />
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
button, a, select, summary { cursor: pointer; }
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

/* Full-Bleed Golden Hour Hero */
.dusk-hero {
  position: relative;
  background-image:
    linear-gradient(180deg, var(--hero-scrim-top) 0%, var(--hero-scrim-mid) 68%, var(--color-paper) 100%),
    url("{{ hero_photo_url }}");
  background-size: cover;
  background-position: center 40%;
  padding-block: var(--space-2xl) var(--space-xl);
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
  background: var(--glass);
  backdrop-filter: blur(22px);
  -webkit-backdrop-filter: blur(22px);
  border-radius: var(--radius-card);
  padding: var(--space-md) var(--space-lg);
  border: 1px solid var(--glass-border);
  display: flex;
  flex-direction: column;
  gap: var(--space-sm);
  color: var(--color-ink);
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
  transition: background-color var(--dur-micro) ease;
}
.btn-primary:hover { background: var(--color-accent-hi); border-color: var(--color-accent-hi); }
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
  transition: border-color var(--dur-micro) ease;
}
.dc-card img {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: cover;
  filter: brightness(0.62) saturate(0.95);
  transition: filter var(--dur-short) ease;
}
.dc-card:hover { border-color: var(--color-ink-2); }
.dc-card:hover img { filter: brightness(0.76) saturate(1.0); }
.dc-card:active { transform: translateY(1px); }
.dc-card[aria-pressed="true"] { border: 2px solid var(--color-accent-2); }
.dc-card::after {
  content: "";
  position: absolute;
  inset: 0;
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

.table-scroll { width: 100%; overflow-x: visible; }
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
.num-col { text-align: right; white-space: nowrap; }

.route-wrap { display: flex; align-items: center; gap: var(--space-xs); }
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
  margin-left: var(--space-xs);
}
.w-mark-outline {
  display: inline-block;
  padding: 2px var(--space-xs);
  border-radius: var(--radius-pill);
  border: 1px solid var(--color-well-ink);
  color: var(--color-well-ink);
  font-size: var(--text-xs);
  font-weight: 600;
  margin-left: var(--space-xs);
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
  pointer-events: none;
  background: var(--color-paper);
  color: var(--color-ink);
  border-radius: var(--radius-sm);
  padding: var(--space-xs) var(--space-sm);
  font-size: var(--text-xs);
  min-width: 196px;
  z-index: var(--z-tooltip);
  opacity: 0;
  transition: opacity var(--dur-micro) ease;
}
.chart-tooltip.visible { opacity: 1; }
.chart-tip-price { color: var(--color-accent-2); font-weight: 700; font-size: var(--text-md); }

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

@media (max-width: 64rem) {
  :root { --gutter: 20px; }
  .hero-split { grid-template-columns: 1fr; }
  .city-strip { grid-template-columns: repeat(4, minmax(0, 1fr)); }
  .more-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 52rem) {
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
  .offers-table tbody tr td { padding: 0; border-bottom: 0; }
  .offers-table tbody tr.child-row td:first-child { padding-left: 0; }
  .offers-table tbody tr td.col-route { grid-column: 1 / 2; }
  .offers-table tbody tr td.col-price { grid-column: 2 / 3; grid-row: 1 / 2; }
  .offers-table tbody tr td.col-airline { grid-column: 1 / 2; }
  .offers-table tbody tr td.col-dates { grid-column: 1 / 2; }
  .offers-table tbody tr td.col-pto { grid-column: 1 / 2; }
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
}
@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after { transition-duration: 0.01ms !important; animation-duration: 0.01ms !important; }
}
  </style>
</head>
<body>
  <header class="dusk-hero">
    <div class="wrap hero-split">
      <div>
        <h1 class="hero-title">台北飛日韓特價機票</h1>
        <p class="hero-sub">從松山與桃園直飛七座日韓城市，整合含行李實付價與台灣連假請假天數，直接挑出未來三個月最值得出發的班次。</p>
        <p class="hero-meta">更新時間 {{ generated_at }}，直飛來回含稅 TWD{% if history_days > 0 %} ｜ 私人歷史庫已累積 {{ history_days }} 天 ({{ "{:,}".format(total_snapshots) }} 筆){% endif %}</p>
        <div class="hero-controls">
          <button id="btn-baggage" class="glass-toggle" type="button" aria-pressed="true">含 20kg 行李實付 (+{{ "{:,}".format(lcc_baggage_estimate_twd) }})</button>
          <button id="btn-no-redeye" class="glass-toggle" type="button" aria-pressed="false">排除紅眼航班</button>
        </div>
      </div>

      <section class="glass-panel" aria-label="本期 3 張必搶神票">
        <div class="glass-head">
          <span>本期 3 張必搶神票</span>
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
    <section class="bone-well" aria-label="航班探索清單">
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
          <button id="btn-more-filters" class="w-chip" type="button" aria-expanded="false" aria-controls="more-filters-drawer">更多篩選</button>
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
          <button id="btn-reset" class="w-chip" type="button">重設</button>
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
      <a href="https://commons.wikimedia.org/wiki/File:Gyedong-gil_street_with_climbing_plants_at_golden_hour_in_Seoul_South_Korea.jpg" target="_blank" rel="noopener">Basile Morin (Seoul, Kyoto)</a>,
      <a href="https://commons.wikimedia.org/wiki/File:Onta_Pottery_drying_in_the_sun.jpg" target="_blank" rel="noopener">STA3816</a>,
      <a href="https://commons.wikimedia.org/wiki/File:Aerial_View,_A_coastline_of_Hailing_Island,_Yangjiang_City.jpg" target="_blank" rel="noopener">YikyuenG</a>,
      <a href="https://commons.wikimedia.org/wiki/File:Newlyn_old_harbour_pier_July_2026_01.jpg" target="_blank" rel="noopener">ArildV</a>,
      <a href="https://commons.wikimedia.org/wiki/File:Peterborough_(AU),_Port_Campbell_National_Park,_Worm_Bay_--_2019_--_0863.jpg" target="_blank" rel="noopener">Dietmar Rabich</a>,
      <a href="https://commons.wikimedia.org/wiki/File:Mountain_hut_Ciadinat_S%C3%ABlva.jpg" target="_blank" rel="noopener">Wikimedia Commons (CC BY-SA)</a>.
    </footer>
  </main>

  <script>
    const OFFERS = {{ offers_json | safe }};
    const CITY_PHOTOS = {{ city_photos_json | safe }};
    const BAGGAGE_FEE = {{ lcc_baggage_estimate_twd }};
    const PAGE_SIZE = 40;
    const WEEKDAYS = ["日", "一", "二", "三", "四", "五", "六"];
    const STAR_STORAGE_KEY = "tw_flight_starred_v1";

    let starredSet = new Set();
    try {
      const rawStars = JSON.parse(localStorage.getItem(STAR_STORAGE_KEY) || "[]");
      if (Array.isArray(rawStars)) starredSet = new Set(rawStars);
    } catch (_) {}

    const expandedGroups = new Set();

    const state = {
      includeBaggage: true,
      excludeRedEye: false,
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

    function shortDate(iso) {
      const [y, m, d] = iso.split("-").map(Number);
      const dt = new Date(y, m - 1, d);
      return `${String(m).padStart(2, "0")}/${String(d).padStart(2, "0")}(${WEEKDAYS[dt.getDay()]})`;
    }

    function evalRow(o) {
      const bagAdded = state.includeBaggage && o.carrier_type === "lcc";
      const price = o.price + (bagAdded ? BAGGAGE_FEE : 0);
      const refPrice = state.includeBaggage ? o.ref_bag : o.ref_bare;
      const saveAmt = refPrice > 0 ? Math.round(refPrice - price) : 0;
      const savePct = refPrice > 0 ? Math.round(((refPrice - price) / refPrice) * 100) : 0;
      const foldNum = refPrice > 0 ? Math.round((price / refPrice) * 100) : 100;
      const foldLabel = foldNum < 95 ? (foldNum % 10 === 0 ? `${foldNum / 10}折` : `${foldNum}折`) : "";

      const invDiff = state.includeBaggage ? o.inv_bag : o.inv_bare;
      const isInv = o.carrier_type === "fsc" && invDiff > 0;

      let tier = "none";
      let tierRank = 3;
      if (
        savePct >= 35 ||
        o.inv_bare > 0 ||
        (o.is_deal && (o.is_historical_low_90d || o.is_p5_90d || o.is_single_day_plunge)) ||
        (o.trip_category === "holiday" && o.pto_days <= 2 && (savePct >= 28 || invDiff >= 2000))
      ) {
        tier = "S";
        tierRank = 0;
      } else if (savePct >= 20 || invDiff >= 1000 || (o.is_deal && savePct >= 15)) {
        tier = "A";
        tierRank = 1;
      } else if (o.is_deal && saveAmt > 0) {
        tier = "B";
        tierRank = 2;
      }

      return {
        o, price, bagAdded, refPrice, saveAmt, savePct, foldLabel,
        invDiff, isInv, tier, tierRank, isValueDeal: tier !== "none"
      };
    }

    function getBasePool() {
      return OFFERS.filter((o) => !state.excludeRedEye || !o.is_red_eye).map(evalRow);
    }

    /* Hero Toggles */
    const btnBaggage = document.getElementById("btn-baggage");
    btnBaggage.addEventListener("click", () => {
      state.includeBaggage = !state.includeBaggage;
      btnBaggage.setAttribute("aria-pressed", String(state.includeBaggage));
      btnBaggage.textContent = state.includeBaggage
        ? `含 20kg 行李實付 (+${BAGGAGE_FEE.toLocaleString("zh-TW")})`
        : "目前顯示：手提裸價 (點此加行李)";
      state.page = 1;
      renderAll();
    });

    const btnNoRedEye = document.getElementById("btn-no-redeye");
    btnNoRedEye.addEventListener("click", () => {
      state.excludeRedEye = !state.excludeRedEye;
      btnNoRedEye.setAttribute("aria-pressed", String(state.excludeRedEye));
      state.page = 1;
      renderAll();
    });

    /* Smoked Glass Top-3 Panel */
    function renderHeroSteals(pool) {
      document.getElementById("hero-mode-hint").textContent = state.includeBaggage
        ? `廉航含行李 +${BAGGAGE_FEE.toLocaleString("zh-TW")}`
        : "未含行李裸價";

      const used = new Set();
      const picks = [];

      const invPool = pool.filter((e) => e.isInv);
      if (invPool.length) {
        invPool.sort((a, b) => (Number(a.o.is_red_eye) - Number(b.o.is_red_eye)) || (b.invDiff - a.invDiff) || (a.price - b.price));
        const p = invPool[0];
        picks.push({ tag: `傳航比廉航省 ${fmtDollar(p.invDiff)}`, ev: p, primary: true });
        used.add(p.o.deal_key);
      }

      const holPool = pool.filter((e) => !used.has(e.o.deal_key) && e.o.trip_category === "holiday" && e.o.pto_days <= 2);
      if (holPool.length) {
        holPool.sort((a, b) => (Number(a.o.is_red_eye) - Number(b.o.is_red_eye)) || (b.savePct - a.savePct) || (a.price - b.price));
        const p = holPool[0];
        const hShort = p.o.holiday_label.replace(/（\d+天）/, "");
        picks.push({ tag: `${hShort} 請 ${p.o.pto_days} 休 ${p.o.total_days}`, ev: p, primary: picks.length === 0 });
        used.add(p.o.deal_key);
      }

      const cleanPool = pool.filter((e) => !used.has(e.o.deal_key) && !e.o.is_red_eye);
      const rest = cleanPool.length ? cleanPool : pool.filter((e) => !used.has(e.o.deal_key));
      if (rest.length) {
        rest.sort((a, b) => (b.savePct - a.savePct) || (a.price - b.price));
        picks.push({ tag: cleanPool.length ? "免紅眼破盤低價" : "全場最低", ev: rest[0], primary: picks.length === 0 });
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
              <div class="gr-price">${fmtDollar(ev.price)}</div>
              ${ev.saveAmt > 0 ? `<div class="gr-save">${ev.foldLabel} 省 ${fmtDollar(ev.saveAmt)}</div>` : ""}
            </div>
            <div class="gr-actions">
              <a class="${btnCls}" href="${esc(o.booking_url)}" target="_blank" rel="noopener">Google 訂票</a>
              <div class="gr-compare">
                <a class="gr-sub-link" href="${esc(o.skyscanner_url)}" target="_blank" rel="noopener">Skyscanner</a>
                <a class="gr-sub-link" href="${esc(o.tripcom_url)}" target="_blank" rel="noopener">Trip.com</a>
              </div>
            </div>
          </article>
        `;
      }).join("");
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
      strip.innerHTML = cards.map(({ city, best }) => {
        const ph = CITY_PHOTOS[city] || CITY_PHOTOS["大阪"];
        return `
          <button class="dc-card" type="button" data-city="${esc(city)}" aria-pressed="${state.city === city}">
            <img src="${esc(ph.url)}" alt="${esc(ph.alt)}" loading="lazy" />
            <div class="dc-content">
              <div class="dc-city">${esc(city)}</div>
              <div class="dc-price">${fmtDollar(best.price)}</div>
              <div class="dc-air">${esc(best.o.airline_name)}</div>
            </div>
          </button>
        `;
      }).join("");

      strip.querySelectorAll(".dc-card").forEach((btn) => {
        btn.addEventListener("click", () => {
          const picked = btn.dataset.city;
          state.city = state.city === picked ? "" : picked;
          if (state.city) state.chartCity = state.city;
          state.page = 1;
          renderAll();
        });
      });
    }

    /* Controls Binding */
    const chipDeals = document.getElementById("chip-deals");
    chipDeals.addEventListener("click", () => {
      state.dealsOnly = !state.dealsOnly;
      chipDeals.setAttribute("aria-pressed", String(state.dealsOnly));
      state.page = 1;
      renderTableSection(getBasePool());
    });

    const chipInv = document.getElementById("chip-inv");
    chipInv.addEventListener("click", () => {
      state.invOnly = !state.invOnly;
      chipInv.setAttribute("aria-pressed", String(state.invOnly));
      state.page = 1;
      renderTableSection(getBasePool());
    });

    const chipHol = document.getElementById("chip-hol");
    const holDrawer = document.getElementById("holiday-drawer");
    chipHol.addEventListener("click", () => {
      state.holidayOpen = !state.holidayOpen;
      chipHol.setAttribute("aria-pressed", String(state.holidayOpen));
      if (holDrawer) holDrawer.classList.toggle("hidden", !state.holidayOpen);
      if (!state.holidayOpen) state.holidayKeyword = "";
      state.page = 1;
      renderTableSection(getBasePool());
    });

    document.querySelectorAll("#holiday-chips .w-chip").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.holidayKeyword = btn.dataset.lw;
        document.querySelectorAll("#holiday-chips .w-chip").forEach((b) => {
          b.setAttribute("aria-pressed", String(b.dataset.lw === state.holidayKeyword));
        });
        state.page = 1;
        renderTableSection(getBasePool());
      });
    });

    const chipLowPto = document.getElementById("chip-low-pto");
    chipLowPto.addEventListener("click", () => {
      state.lowPtoOnly = !state.lowPtoOnly;
      chipLowPto.setAttribute("aria-pressed", String(state.lowPtoOnly));
      state.page = 1;
      renderTableSection(getBasePool());
    });

    const btnStarOnly = document.getElementById("btn-starred-only");
    btnStarOnly.addEventListener("click", () => {
      state.starredOnly = !state.starredOnly;
      btnStarOnly.setAttribute("aria-pressed", String(state.starredOnly));
      state.page = 1;
      renderTableSection(getBasePool());
    });

    const btnGroupDates = document.getElementById("btn-group-dates");
    btnGroupDates.addEventListener("click", () => {
      state.groupDates = !state.groupDates;
      btnGroupDates.setAttribute("aria-pressed", String(state.groupDates));
      state.page = 1;
      renderTableSection(getBasePool());
    });

    const btnToggleChart = document.getElementById("btn-toggle-chart");
    const chartDrawer = document.getElementById("chart-drawer");
    btnToggleChart.addEventListener("click", () => {
      const opening = chartDrawer.classList.contains("hidden");
      chartDrawer.classList.toggle("hidden", !opening);
      btnToggleChart.setAttribute("aria-expanded", String(opening));
      if (opening) renderTrendChart();
    });

    const btnMore = document.getElementById("btn-more-filters");
    const moreDrawer = document.getElementById("more-filters-drawer");
    btnMore.addEventListener("click", () => {
      const opening = moreDrawer.classList.contains("hidden");
      moreDrawer.classList.toggle("hidden", !opening);
      btnMore.setAttribute("aria-expanded", String(opening));
    });

    function bindInput(id, key) {
      const el = document.getElementById(id);
      el.addEventListener(el.tagName === "INPUT" ? "input" : "change", () => {
        state[key] = el.value.trim();
        state.page = 1;
        renderTableSection(getBasePool());
      });
    }
    bindInput("f-search", "search");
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
      if (holDrawer) holDrawer.classList.add("hidden");
      renderAll();
    });

    document.querySelectorAll("button.sort-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const key = btn.dataset.sort;
        if (state.sortKey === key) state.sortDir = state.sortDir === "asc" ? "desc" : "asc";
        else { state.sortKey = key; state.sortDir = "asc"; }
        document.querySelectorAll("button.sort-btn .sort-ind").forEach((s) => (s.textContent = ""));
        btn.querySelector(".sort-ind").textContent = state.sortDir === "asc" ? "↑" : "↓";
        state.page = 1;
        renderTableSection(getBasePool());
      });
    });

    function updateStarCount() {
      const valid = new Set(OFFERS.map((o) => o.deal_key));
      let n = 0;
      starredSet.forEach((k) => { if (valid.has(k)) n++; });
      document.getElementById("star-count").textContent = String(n);
    }
    function toggleStar(key) {
      if (starredSet.has(key)) starredSet.delete(key);
      else starredSet.add(key);
      try { localStorage.setItem(STAR_STORAGE_KEY, JSON.stringify(Array.from(starredSet))); } catch (_) {}
      updateStarCount();
      renderTableSection(getBasePool());
    }
    function starSvg() {
      return `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/></svg>`;
    }

    /* Bone Well Flight Table */
    function renderTableSection(pool) {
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
        if (kw) {
          const hay = `${o.dest_city_name} ${o.origin} ${o.dest} ${o.airline_name} ${o.depart_date} ${o.return_date} ${o.holiday_label} ${o.dest_holidays.join(" ")}`.toLowerCase();
          if (!hay.includes(kw)) return false;
        }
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
      document.getElementById("result-status").textContent =
        `${filtered.length.toLocaleString("zh-TW")} 筆航班，必搶 ${sCnt} 筆`;
      document.getElementById("empty-state").classList.toggle("hidden", totalUnits > 0);

      function renderRowHtml(ev, isChild, gKey, extraCount) {
        const o = ev.o;
        const isStarred = starredSet.has(o.deal_key);
        const holShort = o.holiday_label.replace(/（\d+天）/, "");

        let flag = "";
        if (o.is_deal && o.is_historical_low_90d) flag = `<span class="w-mark-s">90天新低</span>`;
        else if (o.is_deal && o.is_single_day_plunge) flag = `<span class="w-mark-s">跳水 -${fmtDollar(o.single_day_drop_twd)}</span>`;
        else if (ev.tier === "S") flag = `<span class="w-mark-s">必搶</span>`;
        else if (ev.isInv) flag = `<span class="w-mark-outline">倒贏廉航</span>`;

        const isExp = expandedGroups.has(gKey);
        const expandBtn = (!isChild && extraCount > 0)
          ? `<div><button class="expand-btn" type="button" data-group="${esc(gKey)}">${isExp ? "收合日期" : `+${extraCount} 個日期`}</button></div>`
          : "";

        const destHol = o.dest_holidays.length ? ` (${esc(o.dest_holidays[0])})` : "";
        const timeMark = o.is_red_eye ? `<span class="w-mark-outline">紅眼</span>` : "";
        const saveSub = ev.refPrice > ev.price && ev.saveAmt > 0
          ? `<div class="cell-sub"><span class="price-strike">${fmtDollar(ev.refPrice)}</span><span class="save-strong">${ev.foldLabel} 省 ${fmtDollar(ev.saveAmt)}</span></div>`
          : (ev.bagAdded ? `<div class="cell-sub">含行李估</div>` : "");

        return `
          <tr class="${isChild ? "child-row" : ""}">
            <td class="nowrap col-route">
              <div class="route-wrap">
                <button class="star-btn" type="button" data-star="${esc(o.deal_key)}" aria-pressed="${isStarred}" aria-label="收藏 ${esc(o.dest_city_name)} ${esc(o.airline_name)}">${starSvg()}</button>
                <div>
                  <span class="cell-main">${esc(o.origin)} → ${esc(o.dest)}</span>
                  <span class="cell-sub" style="margin-left:var(--space-2xs);">${esc(o.dest_city_name)}</span>${flag}
                </div>
              </div>
            </td>
            <td class="nowrap col-airline">
              <div class="cell-main">${esc(o.airline_name)}</div>
              <div class="cell-sub">${o.carrier_type === "lcc" ? "廉航" : "傳航"} ${esc(o.depart_time)}${timeMark}</div>
            </td>
            <td class="nowrap col-dates">
              <div>${shortDate(o.depart_date)} ${shortDate(o.return_date)}</div>
              ${expandBtn}
            </td>
            <td class="nowrap col-pto">
              <div class="cell-main">請 ${o.pto_days} 休 ${o.total_days}</div>
              <div class="cell-sub">${esc(holShort)}${destHol}</div>
            </td>
            <td class="num-col col-price">
              <div class="price-fig">${fmtDollar(ev.price)}</div>
              ${saveSub}
            </td>
            <td class="num-col col-actions">
              <div class="action-stack">
                <a class="w-link" href="${esc(o.booking_url)}" target="_blank" rel="noopener">Google 訂票</a>
                <div class="compare-links">
                  <a class="w-sub-link" href="${esc(o.skyscanner_url)}" target="_blank" rel="noopener">Skyscanner</a>
                  <a class="w-sub-link" href="${esc(o.tripcom_url)}" target="_blank" rel="noopener">Trip.com</a>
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
      tbody.querySelectorAll(".star-btn").forEach((b) => b.addEventListener("click", () => toggleStar(b.dataset.star)));
      tbody.querySelectorAll(".expand-btn").forEach((b) => {
        b.addEventListener("click", () => {
          const gk = b.dataset.group;
          if (expandedGroups.has(gk)) expandedGroups.delete(gk);
          else expandedGroups.add(gk);
          renderTableSection(getBasePool());
        });
      });

      document.getElementById("pager-info").textContent =
        totalUnits === 0 ? "" : `第 ${state.page} / ${totalPages} 頁 (${totalUnits} 列)`;
      document.getElementById("prev-page").disabled = state.page <= 1;
      document.getElementById("next-page").disabled = state.page >= totalPages;
    }

    document.getElementById("prev-page").addEventListener("click", () => { if (state.page > 1) { state.page--; renderTableSection(getBasePool()); } });
    document.getElementById("next-page").addEventListener("click", () => { state.page++; renderTableSection(getBasePool()); });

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

      const dates = Array.from(new Set(cityItems.map((e) => e.o.depart_date))).sort();
      const lccPts = [], fscPts = [], allP = [];
      dates.forEach((d, idx) => {
        const day = cityItems.filter((e) => e.o.depart_date === d);
        const lcc = day.filter((e) => e.o.carrier_type === "lcc").sort((a, b) => a.price - b.price)[0];
        const fsc = day.filter((e) => e.o.carrier_type === "fsc").sort((a, b) => a.price - b.price)[0];
        if (lcc) { lccPts.push({ idx, ev: lcc }); allP.push(lcc.price); }
        if (fsc) { fscPts.push({ idx, ev: fsc }); allP.push(fsc.price); }
      });

      const minP = Math.floor((Math.min(...allP) * 0.9) / 500) * 500;
      const maxP = Math.ceil((Math.max(...allP) * 1.08) / 500) * 500;
      const rangeP = Math.max(1000, maxP - minP);
      const W = 980, H = 240, padL = 64, padR = 20, padT = 16, padB = 32;
      const plotW = W - padL - padR, plotH = H - padT - padB;
      const xOf = (idx) => dates.length === 1 ? padL + plotW / 2 : padL + (idx / (dates.length - 1)) * plotW;
      const yOf = (p) => padT + (1 - (p - minP) / rangeP) * plotH;

      let html = "";
      dates.forEach((d, idx) => {
        if (cityItems.some((e) => e.o.depart_date === d && e.o.trip_category === "holiday")) {
          const cx = xOf(idx), bw = Math.max(16, plotW / Math.max(dates.length, 12));
          html += `<rect x="${(cx - bw / 2).toFixed(1)}" y="${padT}" width="${bw.toFixed(1)}" height="${plotH}" fill="var(--color-well-hol)"/>`;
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
      if (lccPts.length > 1) {
        html += `<path d="${lccPts.map((p, i) => `${i === 0 ? "M" : "L"}${xOf(p.idx).toFixed(1)},${yOf(p.ev.price).toFixed(1)}`).join(" ")}" fill="none" stroke="var(--color-well-link)" stroke-width="2"/>`;
      }
      if (fscPts.length > 1) {
        html += `<path d="${fscPts.map((p, i) => `${i === 0 ? "M" : "L"}${xOf(p.idx).toFixed(1)},${yOf(p.ev.price).toFixed(1)}`).join(" ")}" fill="none" stroke="var(--color-well-ink)" stroke-width="2" stroke-dasharray="6 4"/>`;
      }
      lccPts.forEach((p, i) => {
        html += `<circle class="pt-marker" tabindex="0" data-s="lcc" data-i="${i}" cx="${xOf(p.idx).toFixed(1)}" cy="${yOf(p.ev.price).toFixed(1)}" r="4.5" fill="var(--color-well-link)" stroke="var(--color-well-card)" stroke-width="1.5" style="cursor:pointer;"/>`;
      });
      fscPts.forEach((p, i) => {
        const cx = xOf(p.idx), cy = yOf(p.ev.price);
        html += `<rect class="pt-marker" tabindex="0" data-s="fsc" data-i="${i}" x="${(cx - 4).toFixed(1)}" y="${(cy - 4).toFixed(1)}" width="8" height="8" fill="var(--color-well-ink)" stroke="var(--color-well-card)" stroke-width="1.5" style="cursor:pointer;"/>`;
      });
      svg.innerHTML = html;

      const minL = lccPts.length ? Math.min(...lccPts.map((p) => p.ev.price)) : null;
      const minF = fscPts.length ? Math.min(...fscPts.map((p) => p.ev.price)) : null;
      summaryEl.textContent = `藍實線廉航最低 ${fmtDollar(minL)}，深虛線傳航最低 ${fmtDollar(minF)}`;

      function showTip(el) {
        const pt = el.dataset.s === "lcc" ? lccPts[Number(el.dataset.i)] : fscPts[Number(el.dataset.i)];
        if (!pt) return;
        const ev = pt.ev, o = ev.o;
        tooltip.innerHTML = `
          <div>${esc(o.origin)} → ${esc(o.dest)} ${esc(o.airline_name)}</div>
          <div class="chart-tip-price">${fmtDollar(ev.price)}</div>
          <div>${shortDate(o.depart_date)} ${shortDate(o.return_date)}</div>
        `;
        const sr = svg.parentElement.getBoundingClientRect(), er = el.getBoundingClientRect();
        let left = er.left - sr.left + 12;
        if (left + 205 > sr.width) left = Math.max(8, er.left - sr.left - 210);
        tooltip.style.left = left + "px";
        tooltip.style.top = Math.max(8, er.top - sr.top - 8) + "px";
        tooltip.classList.add("visible");
      }
      svg.querySelectorAll(".pt-marker").forEach((el) => {
        el.addEventListener("mouseenter", () => showTip(el));
        el.addEventListener("focus", () => showTip(el));
        el.addEventListener("mouseleave", () => tooltip.classList.remove("visible"));
        el.addEventListener("blur", () => tooltip.classList.remove("visible"));
      });
    }

    function renderAll() {
      const pool = getBasePool();
      updateStarCount();
      renderHeroSteals(pool);
      renderCityStrip(pool);
      renderTableSection(pool);
      if (!chartDrawer.classList.contains("hidden")) renderTrendChart();
    }

    renderAll();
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
) -> tuple[Path, Path]:
    """產出 Dusk 暮色攝影沉浸風格 HTML 報表與 Excel 相容 CSV，回傳 (html_path, csv_path)。"""
    reports_dir.mkdir(parents=True, exist_ok=True)
    ts = generated_at or datetime.now()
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

    airlines = sorted({e.offer.airline_name for e in analysis.evaluated_offers})

    bare_cat_buckets: dict[tuple[str, str, str], list[int]] = defaultdict(list)
    bare_city_buckets: dict[tuple[str, str], list[int]] = defaultdict(list)
    bag_cat_buckets: dict[tuple[str, str], list[int]] = defaultdict(list)
    bag_city_buckets: dict[str, list[int]] = defaultdict(list)
    lcc_min_by_trip: dict[tuple[str, str, str], tuple[int, str]] = {}

    for item in analysis.evaluated_offers:
        city = item.offer.dest_city_name
        cat = item.calendar_info.trip_category
        ctype = item.offer.carrier_type
        p = item.offer.price
        eff_p = p + (baggage_fee if ctype == "lcc" else 0)

        bare_cat_buckets[(city, cat, ctype)].append(p)
        bare_city_buckets[(city, ctype)].append(p)
        bag_cat_buckets[(city, cat)].append(eff_p)
        bag_city_buckets[city].append(eff_p)

        if ctype == "lcc":
            tkey = (item.offer.dest_city_code, item.offer.depart_date.isoformat(), item.offer.return_date.isoformat())
            prev = lcc_min_by_trip.get(tkey)
            if prev is None or p < prev[0]:
                lcc_min_by_trip[tkey] = (p, item.offer.airline_name)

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

    offers_payload = []
    for item in analysis.evaluated_offers:
        city = item.offer.dest_city_name
        cat = item.calendar_info.trip_category
        ctype = item.offer.carrier_type
        p = item.offer.price
        eff_p = p + (baggage_fee if ctype == "lcc" else 0)

        bare_pool = bare_cat_buckets[(city, cat, ctype)]
        if len(bare_pool) < 3:
            bare_pool = bare_city_buckets[(city, ctype)]
        ref_bare = float(statistics.median(bare_pool)) if bare_pool else float(p)
        rank_bare = _compute_percentile_rank(bare_pool, p)

        bag_pool = bag_cat_buckets[(city, cat)]
        if len(bag_pool) < 3:
            bag_pool = bag_city_buckets[city]
        ref_bag = float(statistics.median(bag_pool)) if bag_pool else float(eff_p)
        rank_bag = _compute_percentile_rank(bag_pool, eff_p)

        inv_bare = 0
        inv_bag = 0
        min_lcc_airline = ""
        if ctype == "fsc":
            tkey = (item.offer.dest_city_code, item.offer.depart_date.isoformat(), item.offer.return_date.isoformat())
            lcc_hit = lcc_min_by_trip.get(tkey)
            if lcc_hit is not None:
                lcc_bare, min_lcc_airline = lcc_hit
                inv_bare = max(0, lcc_bare - p)
                inv_bag = max(0, (lcc_bare + baggage_fee) - p)

        slot_key, slot_label, is_red_eye = classify_departure_slot(item.offer.depart_time)
        offers_payload.append(
            {
                "deal_key": item.deal_key,
                "is_deal": item.is_deal,
                "origin": item.offer.origin,
                "dest": item.offer.dest,
                "dest_city_code": item.offer.dest_city_code,
                "dest_city_name": city,
                "airline_name": item.offer.airline_name,
                "airline_code": item.offer.airline_code,
                "carrier_type": ctype,
                "carrier_type_zh": item.carrier_type_zh,
                "depart_date": item.offer.depart_date.isoformat(),
                "return_date": item.offer.return_date.isoformat(),
                "total_days": item.calendar_info.total_days,
                "trip_category": cat,
                "holiday_label": item.calendar_info.holiday_label,
                "pto_days": item.calendar_info.pto_days,
                "depart_time": item.offer.depart_time,
                "arrival_time": item.offer.arrival_time,
                "slot_key": slot_key,
                "slot_label": slot_label,
                "is_red_eye": is_red_eye,
                "duration_minutes": item.offer.duration_minutes,
                "price": p,
                "threshold_price": item.threshold_price,
                "ref_bare": round(ref_bare),
                "ref_bag": round(ref_bag),
                "rank_bare": rank_bare,
                "rank_bag": rank_bag,
                "inv_bare": inv_bare,
                "inv_bag": inv_bag,
                "min_lcc_airline": min_lcc_airline,
                "is_historical_low_90d": item.is_historical_low_90d,
                "is_p5_90d": item.is_p5_90d,
                "is_single_day_plunge": item.is_single_day_plunge,
                "single_day_drop_twd": item.single_day_drop_twd,
                "dest_holidays": item.calendar_info.dest_holidays,
                "booking_url": item.offer.booking_url,
                "skyscanner_url": item.offer.skyscanner_url,
                "tripcom_url": item.offer.tripcom_url,
            }
        )

    rendered = _HTML_TEMPLATE.render(
        generated_at=ts.strftime("%Y-%m-%d %H:%M"),
        hero_photo_url=HERO_PHOTO_URL,
        long_weekends=long_weekends,
        threshold_rows=threshold_rows,
        lcc_baggage_estimate_twd=baggage_fee,
        airlines=airlines,
        history_days=analysis.history_days_accumulated,
        total_snapshots=analysis.total_snapshots_in_db,
        offers_json=_safe_json_for_script(offers_payload),
        city_photos_json=_safe_json_for_script(CITY_PHOTOS),
    )
    html_path.write_text(rendered, encoding="utf-8")
    shutil.copyfile(html_path, latest_html)

    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(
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
                "門檻價(TWD)",
                "低於門檻(TWD)",
                "近30天均價",
                "目的地當地假日",
                "訂票連結",
            ]
        )
        for item in analysis.evaluated_offers:
            _, slot_label, _ = classify_departure_slot(item.offer.depart_time)
            writer.writerow(
                [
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
                    item.threshold_price,
                    item.savings_vs_threshold,
                    round(item.avg_price_30d) if item.avg_price_30d else "",
                    "、".join(item.calendar_info.dest_holidays),
                    item.offer.booking_url,
                ]
            )
    shutil.copyfile(csv_path, latest_csv)

    return html_path, csv_path
