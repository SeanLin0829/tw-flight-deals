"""Gmail SMTP 通知模組：Hallmark Dusk 風格響應式快報（Top 5／線上看板直達／僅標記實際寄出／系統異常告警）。"""

from __future__ import annotations

import logging
import re
import smtplib
import time
from collections import defaultdict
from datetime import date, datetime
from email import encoders
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

from jinja2 import Environment, select_autoescape

from src.analyzer import AnalysisResult, EvaluatedOffer
from src.clock import is_evening_departure, now_taipei
from src.config_loader import AppConfig, parse_recipients

logger = logging.getLogger(__name__)

_JINJA_ENV = Environment(autoescape=select_autoescape(default=True, default_for_string=True))
_WEEKDAYS_ZH = ("一", "二", "三", "四", "五", "六", "日")
_MAX_EMAIL_HTML_BYTES = 92_000  # 低於 Gmail 102KB 截斷線


_EMAIL_ADDR_RE = re.compile(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}")


def _mask_emails(text: str) -> str:
    """遮罩錯誤日誌中的 Email 地址，避免於 Public Repo 執行日誌外洩個人信箱。"""
    return _EMAIL_ADDR_RE.sub("***@***", text)


def _sanitize_url(url: str) -> str:
    cleaned = (url or "").strip()
    if not cleaned or any(ch in cleaned for ch in ("\r", "\n", "\x00")):
        return "#"
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() in ("http", "https") and parsed.netloc:
        return cleaned
    return "#"


def _fmt_short_date(d: date) -> str:
    return f"{d.month:02d}/{d.day:02d}({_WEEKDAYS_ZH[d.weekday()]})"


def _short_holiday(label: str) -> str:
    idx = label.find("（")
    return label[:idx] if idx > 0 else label


def _effective_price(item: EvaluatedOffer, baggage_fee: int) -> int:
    if item.effective_price > 0:
        return item.effective_price
    return item.offer.price + (baggage_fee if item.offer.carrier_type == "lcc" else 0)


def _deal_priority_key(d: EvaluatedOffer) -> tuple:
    """精選排序鍵：優先再降價／歷史新低／單日跳水 → 傳航倒贏 → S 級必搶 → 日間出發優先於晚去 → 省下比例高 → 實付價低 → 請假少。"""
    is_redrop = "再降價" in d.notify_reason
    is_hist = d.is_historical_low_90d or d.is_single_day_plunge or d.is_p5_90d
    is_inv_bare = d.fsc_inversion_bare_diff > 0
    is_inv_bag = d.fsc_inversion_diff >= 1000
    tier_order = {"S": 0, "A": 1, "B": 2, "none": 3}.get(d.tier, 3)
    is_evening = is_evening_departure(d.offer.depart_time)
    eff = d.effective_price or d.offer.price
    thresh_ratio = d.savings_vs_threshold / max(1, d.threshold_price)
    return (
        0 if (is_redrop or is_hist) else 1,
        0 if is_inv_bare else (1 if is_inv_bag else 2),
        tier_order,
        1 if is_evening else 0,
        -d.save_pct,
        -thresh_ratio,
        eff,
        d.calendar_info.pto_days,
    )


def select_top_deals_for_email(
    deals: list[EvaluatedOffer],
    *,
    max_total: int = 5,
    max_per_city: int = 1,
    max_pto_days: int | None = 3,
) -> list[EvaluatedOffer]:
    """三層漏斗 L3 收斂：強制請假上限、依強訊號排序、每城市限最神代表卡、封頂 Top N。"""
    pool = [
        d
        for d in deals
        if max_pto_days is None or d.calendar_info.pto_days <= max_pto_days
    ]
    ranked = sorted(pool, key=_deal_priority_key)
    selected: list[EvaluatedOffer] = []
    per_city_count: dict[str, int] = defaultdict(int)
    for item in ranked:
        city = item.offer.dest_city_code
        if per_city_count[city] >= max_per_city:
            continue
        selected.append(item)
        per_city_count[city] += 1
        if len(selected) >= max_total:
            break
    return selected


def select_city_floors_for_digest(
    offers: list[EvaluatedOffer],
    *,
    max_pto_days: int = 3,
) -> list[EvaluatedOffer]:
    """為「簡短日報」挑選各城市目前（請假 ≤ max_pto_days）實付價最低的 1 筆參考航班。"""
    pool = [o for o in offers if o.calendar_info.pto_days <= max_pto_days]
    if not pool:
        pool = list(offers)
    by_city: dict[str, EvaluatedOffer] = {}
    for item in sorted(pool, key=lambda x: (x.effective_price or x.offer.price, x.calendar_info.pto_days)):
        code = item.offer.dest_city_code
        if code not in by_city:
            by_city[code] = item
    return sorted(by_city.values(), key=lambda x: x.effective_price or x.offer.price)


def _badge_style(tag: str) -> str:
    if "再降價" in tag or "跳水" in tag:
        return "background:#991B1B;color:#FEF2F2;"
    if "90 天新低" in tag or "前 5%" in tag:
        return "background:#FEF3C7;color:#92400E;border:1px solid #F59E0B;"
    if "Google" in tag:
        return "background:#E0F2FE;color:#075985;border:1px solid #7DD3FC;"
    if "比" in tag and "省" in tag:
        return "background:#DCFCE7;color:#166534;border:1px solid #86EFAC;"
    if "S 級" in tag:
        return "background:#1B1D24;color:#E8B88A;"
    return "background:#EDE9E0;color:#44403C;"


def _build_card_vm(item: EvaluatedOffer, idx: int, baggage_fee: int) -> dict:
    eff = _effective_price(item, baggage_fee)
    bag_added = item.baggage_fee_added if item.effective_price > 0 else (
        baggage_fee if item.offer.carrier_type == "lcc" else 0
    )
    tags = list(item.highlight_tags)
    if not tags and "再降價" in item.notify_reason:
        tags.append(item.notify_reason)
    if not tags and item.is_below_threshold:
        tags.append(f"低於門檻 ${item.savings_vs_threshold:,}")

    arr_suffix = f"→{item.offer.arrival_time}" if item.offer.arrival_time and item.offer.arrival_time != "--:--" else ""
    return {
        "rank": idx + 1,
        "is_primary": idx == 0,
        "city": item.offer.dest_city_name,
        "origin": item.offer.origin,
        "dest": item.offer.dest,
        "airline": item.offer.airline_name,
        "carrier_zh": item.carrier_type_zh,
        "depart_str": _fmt_short_date(item.offer.depart_date),
        "return_str": _fmt_short_date(item.offer.return_date),
        "depart_time": f"{item.offer.depart_time}{arr_suffix}",
        "pto_days": item.calendar_info.pto_days,
        "total_days": item.calendar_info.total_days,
        "holiday_short": _short_holiday(item.calendar_info.holiday_label),
        "trip_category": item.calendar_info.trip_category,
        "dest_holidays": item.calendar_info.dest_holidays,
        "effective_price": eff,
        "bare_price": item.offer.price,
        "bag_added": bag_added,
        "save_pct": item.save_pct,
        "savings_vs_threshold": item.savings_vs_threshold,
        "notify_reason": item.notify_reason,
        "booking_url": _sanitize_url(item.offer.booking_url),
        "skyscanner_url": _sanitize_url(item.offer.skyscanner_url),
        "tripcom_url": _sanitize_url(item.offer.tripcom_url),
        "google_insight_note": item.google_insight_note,
        "badges": [(t, _badge_style(t)) for t in tags[:3]],
    }


_DUSK_DEAL_EMAIL_TEMPLATE = _JINJA_ENV.from_string(
    r"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta name="x-apple-disable-message-reformatting" />
  <meta name="color-scheme" content="light dark" />
  <meta name="supported-color-schemes" content="light dark" />
  <style>
    @media only screen and (max-width: 520px) {
      .card-table, .card-table tbody, .card-table tr, .card-table td { display: block !important; width: 100% !important; text-align: left !important; padding-right: 0 !important; }
      .price-col { margin-top: 12px !important; padding-top: 10px !important; border-top: 1px solid #ECE8DF !important; }
      .cta-btn { display: block !important; text-align: center !important; padding: 11px 16px !important; font-size: 13.5px !important; }
    }
    @media (prefers-color-scheme: dark) {
      .dusk-header { background: #1B1D24 !important; color: #F7F5F0 !important; }
    }
  </style>
</head>
<body style="margin:0;padding:0;background:#ECEAE4;font-family:'Microsoft JhengHei','PingFang TC',Arial,sans-serif;color:#1C1917;-webkit-font-smoothing:antialiased;">
  <div style="display:none;max-height:0;overflow:hidden;opacity:0;mso-hide:all;">{{ preheader }}</div>
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#ECEAE4;padding:16px 8px;">
    <tr>
      <td align="center">
        <!--[if mso]><table role="presentation" width="640" cellpadding="0" cellspacing="0"><tr><td><![endif]-->
        <div style="max-width:640px;margin:0 auto;background:#F5F3EE;border-radius:12px;overflow:hidden;border:1px solid #DDD8CE;text-align:left;">
          <!-- Dusk Slate Header -->
          <div class="dusk-header" style="background:#1B1D24;border-top:3px solid #E8B88A;padding:22px 22px 18px;color:#F7F5F0;">
            <div style="font-size:11px;letter-spacing:1.4px;color:#E8B88A;font-weight:bold;text-transform:uppercase;margin-bottom:6px;">
              TAIPEI → JP · KR · TH · VN FLIGHT BRIEF
            </div>
            <h1 style="margin:0 0 8px;font-size:20px;line-height:1.3;color:#F7F5F0;font-weight:700;">
              本日必搶精選 Top {{ cards|length }}
            </h1>
            <p style="margin:0;font-size:12.5px;color:#B6BAC6;line-height:1.5;">
              {{ sent_at }} ｜ 請假 ≤ {{ max_pto_days }} 天{% if exclude_redeye %} ｜ 已排除紅眼{% endif %} ｜ 廉航計入行李
            </p>
            {% if history_status_text %}
            <div style="margin-top:10px;display:inline-block;padding:4px 10px;border-radius:999px;background:#262934;border:1px solid #3A3E4D;font-size:11.5px;color:#D6D9E2;">
              {{ history_status_text }}
            </div>
            {% endif %}
            {% if report_web_url %}
            <div style="margin-top:14px;">
              <a href="{{ report_web_url }}" style="display:inline-block;background:#E8B88A;color:#1B1D24;text-decoration:none;padding:9px 16px;border-radius:8px;font-size:13px;font-weight:700;">
                開啟線上互動機票看板 →
              </a>
            </div>
            {% endif %}
          </div>

          <!-- Bone-White Single-Column Dusk Cards -->
          <div style="padding:16px 18px 10px;">
            {% for c in cards %}
            <div style="background:#FDFCFA;border:1px solid {% if c.is_primary %}#D9A77A{% else %}#E5E0D5{% endif %};border-radius:10px;padding:15px 16px;margin-bottom:12px;">
              {% if c.badges %}
              <div style="margin-bottom:10px;">
                {% for b_text, b_style in c.badges %}
                <span style="display:inline-block;padding:3px 9px;border-radius:999px;font-size:11px;font-weight:bold;margin-right:6px;margin-bottom:4px;{{ b_style }}">{{ b_text }}</span>
                {% endfor %}
              </div>
              {% endif %}

              <table role="presentation" class="card-table" style="width:100%;border-collapse:collapse;">
                <tr>
                  <td style="vertical-align:top;padding-right:12px;">
                    <div style="font-size:16px;font-weight:700;color:#1B1D24;line-height:1.35;">
                      {{ c.city }}
                      <span style="font-size:13px;font-weight:500;color:#57534E;">{{ c.origin }} → {{ c.dest }}</span>
                    </div>
                    <div style="font-size:13px;color:#44403C;margin-top:3px;">
                      <strong>{{ c.airline }}</strong>
                      <span style="color:#78716C;">· {{ c.carrier_zh }} · 去程 {{ c.depart_time }}</span>
                    </div>
                    <div style="font-size:12.5px;color:#57534E;margin-top:6px;">
                      {{ c.depart_str }} – {{ c.return_str }}
                      <span style="display:inline-block;margin-left:4px;padding:1px 7px;border-radius:999px;font-size:11px;font-weight:bold;{% if c.trip_category == 'holiday' %}background:#FEF3C7;color:#92400E;{% else %}background:#EDE9E0;color:#44403C;{% endif %}">
                        請 {{ c.pto_days }} 休 {{ c.total_days }} · {{ c.holiday_short }}
                      </span>
                    </div>
                    {% if c.google_insight_note %}
                    <div style="font-size:11.5px;color:{% if '高檔' in c.google_insight_note %}#B45309{% else %}#0F766E{% endif %};font-weight:600;margin-top:5px;">
                      {{ c.google_insight_note }}
                    </div>
                    {% endif %}
                    {% if c.dest_holidays %}
                    <div style="font-size:11.5px;color:#B91C1C;margin-top:5px;">
                      提醒：遇當地假日（{{ c.dest_holidays | join("、") }}）
                    </div>
                    {% endif %}
                  </td>

                  <td class="price-col" style="vertical-align:top;text-align:right;white-space:nowrap;width:165px;">
                    <div style="font-size:22px;font-weight:800;color:{% if c.is_primary %}#9A4D1C{% else %}#1B1D24{% endif %};line-height:1.15;">
                      TWD {{ "{:,}".format(c.effective_price) }}
                    </div>
                    <div style="font-size:11px;color:#78716C;margin-top:3px;">
                      {% if c.bag_added > 0 %}
                        含行李實付（不含行李 ${{ "{:,}".format(c.bare_price) }}）
                      {% else %}
                        已含免費托運行李
                      {% endif %}
                    </div>
                    {% if c.save_pct >= 10 %}
                    <div style="font-size:11.5px;color:#15803D;font-weight:bold;margin-top:3px;">
                      比同級行情省 {{ c.save_pct }}%
                    </div>
                    {% elif c.savings_vs_threshold > 0 %}
                    <div style="font-size:11.5px;color:#15803D;font-weight:bold;margin-top:3px;">
                      低於門檻 ${{ "{:,}".format(c.savings_vs_threshold) }}
                    </div>
                    {% endif %}
                    <div style="margin-top:10px;">
                      <a class="cta-btn" href="{{ c.booking_url }}" style="display:inline-block;background:{% if c.is_primary %}#C26D3A{% else %}#1B1D24{% endif %};color:#FDFCFA;text-decoration:none;padding:9px 15px;border-radius:7px;font-size:12.5px;font-weight:bold;">
                        Google 訂票
                      </a>
                    </div>
                    <div style="margin-top:8px;font-size:11.5px;color:#78716C;">
                      <a href="{{ c.skyscanner_url }}" style="color:#57534E;text-decoration:underline;margin-right:10px;">Skyscanner</a>
                      <a href="{{ c.tripcom_url }}" style="color:#57534E;text-decoration:underline;">Trip.com</a>
                    </div>
                  </td>
                </tr>
              </table>
            </div>
            {% endfor %}

            <!-- Footer CTA -->
            <div style="margin:12px 0 8px;padding:13px 15px;background:#EDEAE2;border-radius:8px;font-size:12.5px;color:#44403C;line-height:1.6;">
              {% if report_web_url %}
              <strong>完整互動機票看板已同步更新</strong>：手機與電腦皆可直接點擊上方按鈕或 <a href="{{ report_web_url }}" style="color:#9A4D1C;font-weight:700;">開啟線上看板</a>，自由篩選所有日期與 6 個月價格走勢。
              {% elif has_attachment %}
              <strong>完整互動報表已隨信附上</strong>：下載附件（<code>.html</code>）以瀏覽器開啟即可互動篩選。
              {% else %}
              完整清單與 6 個月走勢圖請檢視 <code style="background:#FDFCFA;padding:2px 6px;border-radius:4px;color:#1B1D24;">reports/latest.html</code>。
              {% endif %}
            </div>
            <p style="margin:8px 0 12px;font-size:11px;color:#78716C;line-height:1.5;">
              註：票價擷取自 Google Flights 即時含稅來回價；純廉航已計入估計來回 20kg 托運行李 TWD {{ "{:,}".format(baggage_fee) }}（真航空／Air Premia 本身已含行李，不另加計），實際價格以訂票頁為準。
            </p>
          </div>
        </div>
        <!--[if mso]></td></tr></table><![endif]-->
      </td>
    </tr>
  </table>
</body>
</html>
"""
)


_DUSK_DAILY_DIGEST_TEMPLATE = _JINJA_ENV.from_string(
    r"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta name="x-apple-disable-message-reformatting" />
  <meta name="color-scheme" content="light dark" />
  <meta name="supported-color-schemes" content="light dark" />
  <style>
    @media (prefers-color-scheme: dark) {
      .dusk-header { background: #1B1D24 !important; color: #F7F5F0 !important; }
    }
  </style>
</head>
<body style="margin:0;padding:0;background:#ECEAE4;font-family:'Microsoft JhengHei','PingFang TC',Arial,sans-serif;color:#1C1917;-webkit-font-smoothing:antialiased;">
  <div style="display:none;max-height:0;overflow:hidden;opacity:0;mso-hide:all;">{{ preheader }}</div>
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#ECEAE4;padding:16px 8px;">
    <tr>
      <td align="center">
        <!--[if mso]><table role="presentation" width="640" cellpadding="0" cellspacing="0"><tr><td><![endif]-->
        <div style="max-width:640px;margin:0 auto;background:#F5F3EE;border-radius:12px;overflow:hidden;border:1px solid #DDD8CE;text-align:left;">
          <div class="dusk-header" style="background:#1B1D24;border-top:3px solid #E8B88A;padding:22px 22px 18px;color:#F7F5F0;">
            <div style="font-size:11px;letter-spacing:1.4px;color:#E8B88A;font-weight:bold;text-transform:uppercase;margin-bottom:6px;">
              TAIPEI → JP · KR · TH · VN DAILY DIGEST
            </div>
            <h1 style="margin:0 0 6px;font-size:20px;line-height:1.3;color:#F7F5F0;font-weight:700;">
              今日票價日報｜暫無新破盤神票
            </h1>
            <p style="margin:0;font-size:12.5px;color:#B6BAC6;line-height:1.5;">
              {{ sent_at }} ｜ 請假 ≤ {{ max_pto_days }} 天{% if exclude_redeye %} ｜ 已排除紅眼{% endif %}
            </p>
            {% if history_status_text %}
            <div style="margin-top:10px;display:inline-block;padding:4px 10px;border-radius:999px;background:#262934;border:1px solid #3A3E4D;font-size:11.5px;color:#D6D9E2;">
              {{ history_status_text }}
            </div>
            {% endif %}
            {% if report_web_url %}
            <div style="margin-top:14px;">
              <a href="{{ report_web_url }}" style="display:inline-block;background:#E8B88A;color:#1B1D24;text-decoration:none;padding:9px 16px;border-radius:8px;font-size:13px;font-weight:700;">
                開啟線上互動機票看板 →
              </a>
            </div>
            {% endif %}
          </div>

          <div style="padding:16px 18px 14px;">
            <div style="background:#FDFCFA;border:1px solid #E5E0D5;border-radius:10px;padding:13px 15px;margin-bottom:14px;font-size:13px;color:#44403C;line-height:1.6;">
              本次掃描未出現新的 <strong>S 級必搶</strong>、<strong>傳航倒贏</strong>、<strong>歷史新低</strong> 或 <strong>再降 ≥ ${{ "{:,}".format(renotify_drop_twd) }}</strong> 的航班。以下為各城市目前最低實付參考價（點擊價格直達 Google 訂票）：
            </div>

            <div style="background:#FDFCFA;border:1px solid #E5E0D5;border-radius:10px;overflow:hidden;">
              <table role="presentation" style="width:100%;border-collapse:collapse;font-size:12.5px;">
                <tbody>
                  {% for r in rows %}
                  <tr>
                    <td style="padding:11px 12px;border-top:{% if loop.first %}0{% else %}1px solid #ECE8DF{% endif %};color:#44403C;">
                      <div style="font-size:14px;font-weight:700;color:#1B1D24;">
                        {{ r.city }}
                        <span style="font-size:12px;font-weight:500;color:#78716C;">· {{ r.airline }} ({{ r.carrier_zh }})</span>
                      </div>
                      <div style="font-size:11.5px;color:#78716C;margin-top:3px;">
                        {{ r.depart_str }} – {{ r.return_str }} ｜ 請 {{ r.pto_days }} 休 {{ r.total_days }}
                      </div>
                    </td>
                    <td style="padding:11px 12px;border-top:{% if loop.first %}0{% else %}1px solid #ECE8DF{% endif %};text-align:right;white-space:nowrap;vertical-align:middle;">
                      <a href="{{ r.booking_url }}" style="display:inline-block;background:#EDE9E0;color:#1B1D24;font-weight:800;text-decoration:none;font-size:13.5px;padding:6px 10px;border-radius:6px;">
                        TWD {{ "{:,}".format(r.effective_price) }} ›
                      </a>
                      <div style="margin-top:4px;font-size:11px;">
                        <a href="{{ r.skyscanner_url }}" style="color:#78716C;text-decoration:underline;margin-right:8px;">Skyscanner</a>
                        <a href="{{ r.tripcom_url }}" style="color:#78716C;text-decoration:underline;">Trip.com</a>
                      </div>
                    </td>
                  </tr>
                  {% endfor %}
                </tbody>
              </table>
            </div>

            <div style="margin:14px 0 8px;padding:11px 14px;background:#EDEAE2;border-radius:8px;font-size:12px;color:#44403C;line-height:1.6;">
              {% if report_web_url %}
              想依連假或航空公司細篩？直接 <a href="{{ report_web_url }}" style="color:#9A4D1C;font-weight:700;">開啟線上互動機票看板</a>。
              {% elif has_attachment %}
              完整互動報表已隨信附上（下載 <code>.html</code> 附件以瀏覽器開啟）。
              {% else %}
              完整清單與 6 個月走勢圖請開啟 <code style="background:#FDFCFA;padding:2px 6px;border-radius:4px;color:#1B1D24;">reports/latest.html</code>。
              {% endif %}
            </div>
          </div>
        </div>
        <!--[if mso]></td></tr></table><![endif]-->
      </td>
    </tr>
  </table>
</body>
</html>
"""
)


_DUSK_ERROR_ALERT_TEMPLATE = _JINJA_ENV.from_string(
    r"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
</head>
<body style="margin:0;padding:16px 8px;background:#ECEAE4;font-family:'Microsoft JhengHei','PingFang TC',Arial,sans-serif;color:#1C1917;">
  <div style="max-width:600px;margin:0 auto;background:#F5F3EE;border-radius:12px;overflow:hidden;border:1px solid #DDD8CE;">
    <div style="background:#7F1D1D;border-top:3px solid #FCA5A5;padding:20px 22px;color:#FEF2F2;">
      <div style="font-size:11px;letter-spacing:1.2px;color:#FECACA;font-weight:bold;">SYSTEM HEALTH ALERT</div>
      <h1 style="margin:6px 0 0;font-size:19px;">{{ title }}</h1>
    </div>
    <div style="padding:18px 22px;font-size:13.5px;line-height:1.65;color:#1C1917;">
      <p style="margin:0 0 10px;"><strong>摘要：</strong>{{ summary }}</p>
      <p style="margin:0 0 12px;font-size:12px;color:#57534E;">時間：{{ sent_at }}</p>
      {% if details %}
      <pre style="background:#FDFCFA;border:1px solid #E5E0D5;border-radius:8px;padding:12px;font-size:12px;white-space:pre-wrap;overflow-x:auto;color:#44403C;">{{ details }}</pre>
      {% endif %}
      <p style="margin:12px 0 0;font-size:12px;color:#57534E;">
        本次系統已保護既有 <code>reports/latest.html</code> 不被空白資料覆蓋，請檢查 GitHub Actions 執行日誌確認是否遭遇 Google 限流或格式變動。
      </p>
    </div>
  </div>
</body>
</html>
"""
)


_DUSK_TEST_EMAIL_TEMPLATE = _JINJA_ENV.from_string(
    r"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
</head>
<body style="margin:0;padding:16px 8px;background:#ECEAE4;font-family:'Microsoft JhengHei','PingFang TC',Arial,sans-serif;color:#1C1917;">
  <div style="max-width:560px;margin:0 auto;background:#F5F3EE;border-radius:12px;overflow:hidden;border:1px solid #DDD8CE;">
    <div style="background:#1B1D24;border-top:3px solid #E8B88A;padding:20px 24px;color:#F7F5F0;">
      <h2 style="margin:0;color:#E8B88A;font-size:18px;">Gmail 通知連線測試成功</h2>
    </div>
    <div style="padding:18px 24px;color:#1C1917;font-size:13.5px;line-height:1.6;">
      <p style="margin:0 0 8px;">您的台北／台中出發日韓泰越便宜機票監控工具已可正常透過 Gmail 寄出 Dusk 風格快報、每日日報與系統異常告警。</p>
      {% if report_web_url %}
      <p style="margin:10px 0;"><a href="{{ report_web_url }}" style="color:#9A4D1C;font-weight:700;">測試開啟線上互動看板 →</a></p>
      {% endif %}
      <p style="margin:0;color:#78716C;font-size:12px;">測試時間：{{ sent_at }}</p>
    </div>
  </div>
</body>
</html>
"""
)


def _format_history_status(
    history_days: int,
    total_snapshots: int,
    history_min_days: int,
) -> str:
    if total_snapshots <= 0 and history_days <= 0:
        return ""
    if history_days < history_min_days:
        return (
            f"私人歷史庫累積中：第 {history_days} / {history_min_days} 天"
            f"（已收錄 {total_snapshots:,} 筆，滿 {history_min_days} 天啟用 90 天新低偵測）"
        )
    return f"私人歷史庫已上線：累計追蹤 {history_days} 天 · {total_snapshots:,} 筆歷史報價"


def _render_deal_email_html_with_count(
    deals: list[EvaluatedOffer],
    sent_at: datetime | None = None,
    *,
    baggage_fee: int = 2200,
    max_pto_days: int = 3,
    exclude_redeye: bool = True,
    history_days: int = 0,
    total_snapshots: int = 0,
    history_min_days: int = 7,
    has_attachment: bool = False,
    report_web_url: str = "",
) -> tuple[str, int]:
    """渲染 Hallmark Dusk 風格必搶快報 HTML 並回傳 (html, 實際保留卡片數) 以防 92KB 截斷不同步。"""
    web_url = _sanitize_url(report_web_url) if report_web_url else ""
    if web_url == "#":
        web_url = ""

    ts_str = (sent_at or now_taipei()).strftime("%Y-%m-%d %H:%M")
    hist_text = _format_history_status(history_days, total_snapshots, history_min_days)
    all_cards = [_build_card_vm(item, idx, baggage_fee) for idx, item in enumerate(deals)]

    # Gmail 102KB 防截斷熔斷：若卡片過多使 HTML 超過 92KB，自動收斂卡片數
    cards = list(all_cards)
    while True:
        preheader = " ｜ ".join(
            f"{c['city']} {c['airline']} TWD {c['effective_price']:,}" for c in cards[:2]
        )
        rendered = _DUSK_DEAL_EMAIL_TEMPLATE.render(
            cards=cards,
            preheader=preheader,
            sent_at=ts_str,
            baggage_fee=baggage_fee,
            max_pto_days=max_pto_days,
            exclude_redeye=exclude_redeye,
            history_status_text=hist_text,
            has_attachment=has_attachment,
            report_web_url=web_url,
        )
        if len(rendered.encode("utf-8")) <= _MAX_EMAIL_HTML_BYTES or len(cards) <= 1:
            return rendered, len(cards)
        cards.pop()


def render_deal_email_html(
    deals: list[EvaluatedOffer],
    sent_at: datetime | None = None,
    total_deals_count: int | None = None,
    *,
    baggage_fee: int = 2200,
    max_pto_days: int = 3,
    exclude_redeye: bool = True,
    history_days: int = 0,
    total_snapshots: int = 0,
    history_min_days: int = 7,
    has_attachment: bool = False,
    report_web_url: str = "",
) -> str:
    """渲染 Hallmark Dusk 風格一致化的響應式必搶快報 HTML（內建 92KB Gmail 防截斷保護）。"""
    _ = total_deals_count
    rendered, _ = _render_deal_email_html_with_count(
        deals,
        sent_at=sent_at,
        baggage_fee=baggage_fee,
        max_pto_days=max_pto_days,
        exclude_redeye=exclude_redeye,
        history_days=history_days,
        total_snapshots=total_snapshots,
        history_min_days=history_min_days,
        has_attachment=has_attachment,
        report_web_url=report_web_url,
    )
    return rendered


def render_daily_digest_email_html(
    city_floors: list[EvaluatedOffer],
    sent_at: datetime | None = None,
    *,
    baggage_fee: int = 2200,
    max_pto_days: int = 3,
    exclude_redeye: bool = True,
    renotify_drop_twd: int = 500,
    history_days: int = 0,
    total_snapshots: int = 0,
    history_min_days: int = 7,
    has_attachment: bool = False,
    report_web_url: str = "",
) -> str:
    """渲染無新神票時的 Dusk 風格簡短日報 HTML（各城市最新底價總覽）。"""
    web_url = _sanitize_url(report_web_url) if report_web_url else ""
    if web_url == "#":
        web_url = ""

    rows = [_build_card_vm(item, idx, baggage_fee) for idx, item in enumerate(city_floors)]
    preheader = " ｜ ".join(f"{r['city']} ${r['effective_price']:,}" for r in rows[:3])
    return _DUSK_DAILY_DIGEST_TEMPLATE.render(
        rows=rows,
        preheader=preheader,
        sent_at=(sent_at or now_taipei()).strftime("%Y-%m-%d %H:%M"),
        baggage_fee=baggage_fee,
        max_pto_days=max_pto_days,
        exclude_redeye=exclude_redeye,
        renotify_drop_twd=renotify_drop_twd,
        history_status_text=_format_history_status(history_days, total_snapshots, history_min_days),
        has_attachment=has_attachment,
        report_web_url=web_url,
    )


def _resolve_html_attachment(config: AppConfig, html_report_path: Path | None) -> tuple[Path | None, str | None]:
    if not config.alerts.attach_html_report or html_report_path is None:
        return None, None
    path = Path(html_report_path)
    if not path.is_file():
        return None, None
    filename = f"tw_flight_deals_{now_taipei().strftime('%Y%m%d_%H%M')}.html"
    return path, filename


def send_deal_alert_email(
    config: AppConfig,
    deals: list[EvaluatedOffer],
    *,
    history_days: int = 0,
    total_snapshots: int = 0,
    html_report_path: Path | None = None,
) -> list[EvaluatedOffer]:
    """寄出 Dusk 必搶快報，並回傳實際出現在信件內的 featured 清單（供精準標記 alert_history）。"""
    if not deals:
        return []

    if not config.email.is_configured:
        logger.warning(
            "發現 %d 筆必搶機票，但尚未設定有效的 Gmail 寄信憑證，略過寄信。",
            len(deals),
        )
        return []

    featured = select_top_deals_for_email(
        deals,
        max_total=config.alerts.email_max_total_deals,
        max_per_city=config.alerts.email_max_per_city,
        max_pto_days=config.alerts.email_max_pto_days,
    )
    if not featured:
        return []

    attach_path, attach_name = _resolve_html_attachment(config, html_report_path)
    baggage_fee = config.general.lcc_baggage_estimate_twd
    html_body, kept_count = _render_deal_email_html_with_count(
        featured,
        baggage_fee=baggage_fee,
        max_pto_days=config.alerts.email_max_pto_days,
        exclude_redeye=config.general.exclude_redeye,
        history_days=history_days,
        total_snapshots=total_snapshots,
        history_min_days=config.alerts.history_min_days,
        has_attachment=attach_path is not None,
        report_web_url=config.alerts.report_web_url,
    )
    featured = featured[:kept_count]

    lead = featured[0]
    lead_eff = _effective_price(lead, baggage_fee)
    lead_note = "(贏廉航)" if (lead.fsc_inversion_bare_diff > 0 or lead.fsc_inversion_diff >= 1000) else ""
    subject = (
        f"{config.alerts.email_subject_prefix} "
        f"{lead.offer.dest_city_name}{lead.offer.airline_name} ${lead_eff:,}{lead_note}"
        f" 等{len(featured)}筆｜請≤{config.alerts.email_max_pto_days}天"
    ).strip()

    plain_lines = [
        f"台北／台中出發日韓泰越必搶機票精選 Top {len(featured)}（請假 ≤ {config.alerts.email_max_pto_days} 天）：",
        "",
    ]
    for d in featured:
        eff = _effective_price(d, baggage_fee)
        tags_str = f" [{' / '.join(d.highlight_tags[:2])}]" if d.highlight_tags else ""
        plain_lines.append(
            f"- {d.offer.dest_city_name} ({d.offer.origin}->{d.offer.dest}) {d.offer.airline_name}{tags_str} "
            f"| {d.offer.depart_date}~{d.offer.return_date} (請{d.calendar_info.pto_days}休{d.calendar_info.total_days}) "
            f"| 實付 TWD {eff:,}"
        )
        plain_lines.append(f"  訂票：{_sanitize_url(d.offer.booking_url)}")
    plain_lines.append("")
    if config.alerts.report_web_url:
        plain_lines.append(f"線上互動看板：{_sanitize_url(config.alerts.report_web_url)}")
    elif attach_path is not None:
        plain_lines.append("完整互動式報表已隨信附上（下載附件 .html 後用瀏覽器開啟）。")

    sent = _send_smtp(
        sender=config.email.sender,
        app_password=config.email.app_password,
        recipient=config.email.recipient,
        subject=subject,
        plain_body="\n".join(plain_lines),
        html_body=html_body,
        attachment_path=attach_path,
        attachment_name=attach_name,
    )
    return featured if sent else []


def send_daily_digest_email(
    config: AppConfig,
    analysis: AnalysisResult,
    *,
    html_report_path: Path | None = None,
) -> bool:
    """無新神票時寄出簡短「今日票價日報」。"""
    if not analysis.evaluated_offers:
        return False

    if not config.email.is_configured:
        logger.warning("尚未設定有效的 Gmail 寄信憑證，略過簡短日報寄信。")
        return False

    city_floors = select_city_floors_for_digest(
        analysis.evaluated_offers,
        max_pto_days=config.alerts.email_max_pto_days,
    )
    if not city_floors:
        return False

    attach_path, attach_name = _resolve_html_attachment(config, html_report_path)
    baggage_fee = config.general.lcc_baggage_estimate_twd
    cheapest = city_floors[0]
    cheapest_eff = _effective_price(cheapest, baggage_fee)
    subject = (
        f"[機票日報] {cheapest.offer.dest_city_name} ${cheapest_eff:,} 起"
        f"｜暫無新神票（請≤{config.alerts.email_max_pto_days}天）"
    )

    html_body = render_daily_digest_email_html(
        city_floors,
        baggage_fee=baggage_fee,
        max_pto_days=config.alerts.email_max_pto_days,
        exclude_redeye=config.general.exclude_redeye,
        renotify_drop_twd=config.alerts.price_drop_renotify_twd,
        history_days=analysis.history_days_accumulated,
        total_snapshots=analysis.total_snapshots_in_db,
        history_min_days=config.alerts.history_min_days,
        has_attachment=attach_path is not None,
        report_web_url=config.alerts.report_web_url,
    )

    plain_lines = [
        f"今日票價日報（請假 ≤ {config.alerts.email_max_pto_days} 天）：暫無新 S 級神票或顯著再降價。",
        "各城市目前實付最低參考價：",
        "",
    ]
    for d in city_floors:
        eff = _effective_price(d, baggage_fee)
        plain_lines.append(
            f"- {d.offer.dest_city_name}: {d.offer.airline_name} | {d.offer.depart_date}~{d.offer.return_date} "
            f"(請{d.calendar_info.pto_days}休{d.calendar_info.total_days}) | TWD {eff:,}"
        )
        plain_lines.append(f"  訂票：{_sanitize_url(d.offer.booking_url)}")
    plain_lines.append("")
    if config.alerts.report_web_url:
        plain_lines.append(f"線上互動看板：{_sanitize_url(config.alerts.report_web_url)}")

    return _send_smtp(
        sender=config.email.sender,
        app_password=config.email.app_password,
        recipient=config.email.recipient,
        subject=subject,
        plain_body="\n".join(plain_lines),
        html_body=html_body,
        attachment_path=attach_path,
        attachment_name=attach_name,
    )


def send_error_alert_email(
    config: AppConfig,
    *,
    title: str,
    summary: str,
    details: str = "",
) -> bool:
    """當爬蟲全敗、遭大規模封鎖或嚴重異常時，寄送系統異常告警信消滅沉默故障。"""
    if not config.email.is_configured:
        logger.warning("系統異常但未設定 Gmail 憑證，無法寄出告警信：%s", summary)
        return False

    sent_at = now_taipei().strftime("%Y-%m-%d %H:%M:%S %Z")
    subject = f"[機票監控異常告警] {title}"
    html_body = _DUSK_ERROR_ALERT_TEMPLATE.render(
        title=title,
        summary=summary,
        details=details,
        sent_at=sent_at,
    )
    plain_body = f"【機票監控異常告警】{title}\n時間：{sent_at}\n摘要：{summary}\n\n{details}".strip()
    return _send_smtp(
        sender=config.email.sender,
        app_password=config.email.app_password,
        recipient=config.email.recipient,
        subject=subject,
        plain_body=plain_body,
        html_body=html_body,
    )


def send_test_email(config: AppConfig) -> bool:
    """寄出一封測試信以確認 Gmail SMTP 與應用程式密碼設定正確。"""
    if not config.email.is_configured:
        raise RuntimeError("請先複製 .env.example 為 .env，並填入您的 GMAIL_SENDER、GMAIL_APP_PASSWORD 與 GMAIL_RECIPIENT。")

    now_str = now_taipei().strftime("%Y-%m-%d %H:%M:%S %Z")
    web_url = _sanitize_url(config.alerts.report_web_url) if config.alerts.report_web_url else ""
    if web_url == "#":
        web_url = ""
    subject = f"{config.alerts.email_subject_prefix} Gmail 通知連線測試成功"
    plain_body = f"恭喜！台北／台中飛日韓泰越便宜機票監控工具的 Gmail 通知功能已設定完成。\n測試時間：{now_str}"
    html_body = _DUSK_TEST_EMAIL_TEMPLATE.render(sent_at=now_str, report_web_url=web_url)
    return _send_smtp(
        sender=config.email.sender,
        app_password=config.email.app_password,
        recipient=config.email.recipient,
        subject=subject,
        plain_body=plain_body,
        html_body=html_body,
    )


def build_email_message(
    *,
    sender: str,
    recipient: str | list[str],
    subject: str,
    plain_body: str,
    html_body: str,
    attachment_path: Path | None = None,
    attachment_name: str | None = None,
) -> MIMEMultipart:
    """組裝 MIME 信件（支援多位收件人；有附件時採 mixed + alternative 結構）。"""
    recipients = parse_recipients(recipient)
    alt_part = MIMEMultipart("alternative")
    alt_part.attach(MIMEText(plain_body, "plain", "utf-8"))
    alt_part.attach(MIMEText(html_body, "html", "utf-8"))

    if attachment_path is not None and Path(attachment_path).is_file():
        msg = MIMEMultipart("mixed")
        msg.attach(alt_part)
        attach_file = Path(attachment_path)
        filename = attachment_name or attach_file.name
        part = MIMEBase("text", "html", charset="utf-8")
        part.set_payload(attach_file.read_bytes())
        encoders.encode_base64(part)
        part.add_header("Content-Disposition", "attachment", filename=filename)
        msg.attach(part)
    else:
        msg = alt_part

    msg["Subject"] = re.sub(r"[\r\n]+", " ", subject).strip()
    msg["From"] = sender
    msg["To"] = ", ".join(recipients)
    return msg


def _send_smtp(
    *,
    sender: str,
    app_password: str,
    recipient: str | list[str],
    subject: str,
    plain_body: str,
    html_body: str,
    attachment_path: Path | None = None,
    attachment_name: str | None = None,
    max_retries: int = 2,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> bool:
    recipients = parse_recipients(recipient)
    if not recipients:
        raise ValueError("未設定有效的收件人 Email（GMAIL_RECIPIENT）")

    actual_attached = bool(attachment_path is not None and Path(attachment_path).is_file())
    msg = build_email_message(
        sender=sender,
        recipient=recipients,
        subject=subject,
        plain_body=plain_body,
        html_body=html_body,
        attachment_path=attachment_path,
        attachment_name=attachment_name,
    )

    clean_password = app_password.replace(" ", "")
    last_exc: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as server:
                server.login(sender, clean_password)
                server.sendmail(sender, recipients, msg.as_string())
            attach_note = (
                f"（附檔：{attachment_name or Path(attachment_path).name}）"
                if actual_attached and attachment_path is not None
                else ""
            )
            # Public Repo 隱私保護：僅記錄收件人數，不將個人信箱地址輸出至公開日誌
            logger.info("已成功寄出 Email 通知（收件人 %d 位，主旨：%s）%s", len(recipients), subject, attach_note)
            return True
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            logger.warning("SMTP 寄信失敗（第 %d/%d 次）：%s", attempt + 1, max_retries + 1, _mask_emails(str(exc)))
            if attempt < max_retries:
                sleep_fn(2.0 * (2**attempt))

    raise RuntimeError(f"SMTP 寄信重試後仍失敗：{_mask_emails(str(last_exc))}") from last_exc
