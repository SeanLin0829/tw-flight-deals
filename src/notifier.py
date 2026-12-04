"""Gmail SMTP 通知模組：Hallmark Dusk 風格一致化精簡卡片快報（Top 5／請假 ≤ 3 天）與無新神票簡短日報。"""

from __future__ import annotations

import logging
import smtplib
from collections import defaultdict
from datetime import date, datetime
from email import encoders
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

from jinja2 import Template

from src.analyzer import AnalysisResult, EvaluatedOffer
from src.config_loader import AppConfig

logger = logging.getLogger(__name__)

_WEEKDAYS_ZH = ("一", "二", "三", "四", "五", "六", "日")


def _fmt_short_date(d: date) -> str:
    return f"{d.month:02d}/{d.day:02d}({_WEEKDAYS_ZH[d.weekday()]})"


def _short_holiday(label: str) -> str:
    idx = label.find("（")
    return label[:idx] if idx > 0 else label


def _deal_priority_key(d: EvaluatedOffer) -> tuple:
    """精選排序鍵：優先再降價／歷史新低／單日跳水 → 傳航倒贏 → S 級必搶 → 省下比例高 → 實付價低 → 請假少。"""
    is_redrop = "再降價" in d.notify_reason
    is_hist = d.is_historical_low_90d or d.is_single_day_plunge or d.is_p5_90d
    is_inv_bare = d.fsc_inversion_bare_diff > 0
    is_inv_bag = d.fsc_inversion_diff > 0
    tier_order = {"S": 0, "A": 1, "B": 2, "none": 3}.get(d.tier, 3)
    eff = d.effective_price or d.offer.price
    thresh_ratio = d.savings_vs_threshold / max(1, d.threshold_price)
    return (
        0 if (is_redrop or is_hist) else 1,
        0 if is_inv_bare else (1 if is_inv_bag else 2),
        tier_order,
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
    if "傳航比廉航" in tag:
        return "background:#DCFCE7;color:#166534;border:1px solid #86EFAC;"
    if "S 級" in tag:
        return "background:#1B1D24;color:#E8B88A;"
    return "background:#EDE9E0;color:#44403C;"


def _build_card_vm(item: EvaluatedOffer, idx: int, baggage_fee: int) -> dict:
    eff = item.effective_price if item.effective_price > 0 else (
        item.offer.price + (baggage_fee if item.offer.carrier_type == "lcc" else 0)
    )
    bag_added = item.baggage_fee_added if item.effective_price > 0 else (
        baggage_fee if item.offer.carrier_type == "lcc" else 0
    )
    tags = list(item.highlight_tags)
    if not tags and "再降價" in item.notify_reason:
        tags.append(item.notify_reason)
    if not tags and item.is_below_threshold:
        tags.append(f"低於門檻 ${item.savings_vs_threshold:,}")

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
        "depart_time": item.offer.depart_time,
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
        "booking_url": item.offer.booking_url,
        "skyscanner_url": item.offer.skyscanner_url,
        "tripcom_url": item.offer.tripcom_url,
        "badges": [(t, _badge_style(t)) for t in tags[:3]],
    }


_DUSK_DEAL_EMAIL_TEMPLATE = Template(
    r"""<!DOCTYPE html>
<html lang="zh-Hant">
<head><meta charset="UTF-8" /></head>
<body style="margin:0;padding:0;background:#ECEAE4;font-family:'Microsoft JhengHei','PingFang TC',Arial,sans-serif;color:#1C1917;-webkit-font-smoothing:antialiased;">
  <div style="max-width:640px;margin:20px auto;background:#F5F3EE;border-radius:12px;overflow:hidden;border:1px solid #DDD8CE;">
    <!-- Dusk Slate Header -->
    <div style="background:#1B1D24;border-top:3px solid #E8B88A;padding:24px 24px 20px;color:#F7F5F0;">
      <div style="font-size:11px;letter-spacing:1.4px;color:#E8B88A;font-weight:bold;text-transform:uppercase;margin-bottom:6px;">
        TAIPEI → JP · KR FLIGHT BRIEF
      </div>
      <h1 style="margin:0 0 8px;font-size:21px;line-height:1.3;color:#F7F5F0;font-weight:700;">
        本日必搶精選 Top {{ cards|length }}
      </h1>
      <p style="margin:0;font-size:12.5px;color:#B6BAC6;line-height:1.5;">
        {{ sent_at }} ｜ 僅篩選請假 ≤ {{ max_pto_days }} 天 ｜ 廉航已計入 +${{ "{:,}".format(baggage_fee) }} 托運行李
      </p>
      {% if history_status_text %}
      <div style="margin-top:10px;display:inline-block;padding:4px 10px;border-radius:999px;background:#262934;border:1px solid #3A3E4D;font-size:11.5px;color:#D6D9E2;">
        {{ history_status_text }}
      </div>
      {% endif %}
    </div>

    <!-- Bone-White Single-Column Dusk Cards -->
    <div style="padding:18px 20px 10px;">
      {% for c in cards %}
      <div style="background:#FDFCFA;border:1px solid {% if c.is_primary %}#D9A77A{% else %}#E5E0D5{% endif %};border-radius:10px;padding:16px 18px;margin-bottom:12px;">
        {% if c.badges %}
        <div style="margin-bottom:10px;">
          {% for b_text, b_style in c.badges %}
          <span style="display:inline-block;padding:3px 9px;border-radius:999px;font-size:11px;font-weight:bold;margin-right:6px;margin-bottom:4px;{{ b_style }}">{{ b_text }}</span>
          {% endfor %}
        </div>
        {% endif %}

        <table role="presentation" style="width:100%;border-collapse:collapse;">
          <tr>
            <td style="vertical-align:top;padding-right:12px;">
              <div style="font-size:16px;font-weight:700;color:#1B1D24;line-height:1.35;">
                {{ c.city }}
                <span style="font-size:13px;font-weight:500;color:#57534E;">{{ c.origin }} → {{ c.dest }}</span>
              </div>
              <div style="font-size:13px;color:#44403C;margin-top:3px;">
                <strong>{{ c.airline }}</strong>
                <span style="color:#78716C;">· {{ c.carrier_zh }} · {{ c.depart_time }} 起飛</span>
              </div>
              <div style="font-size:12.5px;color:#57534E;margin-top:6px;">
                {{ c.depart_str }} – {{ c.return_str }}
                <span style="display:inline-block;margin-left:4px;padding:1px 7px;border-radius:999px;font-size:11px;font-weight:bold;{% if c.trip_category == 'holiday' %}background:#FEF3C7;color:#92400E;{% else %}background:#EDE9E0;color:#44403C;{% endif %}">
                  請 {{ c.pto_days }} 休 {{ c.total_days }} · {{ c.holiday_short }}
                </span>
              </div>
              {% if c.dest_holidays %}
              <div style="font-size:11.5px;color:#B91C1C;margin-top:5px;">
                提醒：遇當地假日（{{ c.dest_holidays | join("、") }}）
              </div>
              {% endif %}
            </td>

            <td style="vertical-align:top;text-align:right;white-space:nowrap;width:155px;">
              <div style="font-size:22px;font-weight:800;color:{% if c.is_primary %}#9A4D1C{% else %}#1B1D24{% endif %};line-height:1.15;">
                TWD {{ "{:,}".format(c.effective_price) }}
              </div>
              <div style="font-size:11px;color:#78716C;margin-top:3px;">
                {% if c.bag_added > 0 %}
                  含行李實付（裸價 ${{ "{:,}".format(c.bare_price) }}）
                {% else %}
                  傳統航空含托運行李
                {% endif %}
              </div>
              {% if c.save_pct >= 10 %}
              <div style="font-size:11.5px;color:#15803D;font-weight:bold;margin-top:3px;">
                比行情省 {{ c.save_pct }}%
              </div>
              {% elif c.savings_vs_threshold > 0 %}
              <div style="font-size:11.5px;color:#15803D;font-weight:bold;margin-top:3px;">
                低於門檻 ${{ "{:,}".format(c.savings_vs_threshold) }}
              </div>
              {% endif %}
              <div style="margin-top:10px;">
                <a href="{{ c.booking_url }}" style="display:inline-block;background:{% if c.is_primary %}#C26D3A{% else %}#1B1D24{% endif %};color:#FDFCFA;text-decoration:none;padding:7px 14px;border-radius:7px;font-size:12px;font-weight:bold;">
                  Google 訂票
                </a>
              </div>
              <div style="margin-top:6px;font-size:11px;color:#78716C;">
                <a href="{{ c.skyscanner_url }}" style="color:#57534E;text-decoration:underline;margin-right:8px;">Skyscanner</a>
                <a href="{{ c.tripcom_url }}" style="color:#57534E;text-decoration:underline;">Trip.com</a>
              </div>
            </td>
          </tr>
        </table>
      </div>
      {% endfor %}

      <!-- Subtle Footer -->
      <div style="margin:12px 0 8px;padding:12px 14px;background:#EDEAE2;border-radius:8px;font-size:12px;color:#44403C;line-height:1.6;">
        {% if has_attachment %}
        <strong>完整互動報表已隨信附上</strong>：下載本信附件（<code>.html</code>）並用瀏覽器開啟，即可完整篩選所有日期、排除紅眼與檢視 3 個月價格走勢圖（本機亦同步存於 <code style="background:#FDFCFA;padding:2px 6px;border-radius:4px;color:#1B1D24;">reports/latest.html</code>）。
        {% else %}
        想篩選所有日期、排除紅眼班次或查看 3 個月走勢圖，請開啟本機互動報表：<code style="background:#FDFCFA;padding:2px 6px;border-radius:4px;color:#1B1D24;">reports/latest.html</code>
        {% endif %}
      </div>
      <p style="margin:8px 0 12px;font-size:11px;color:#78716C;line-height:1.5;">
        註：票價擷取自 Google Flights 即時含稅來回價；廉航實付價已計入估計來回 20kg 托運行李 TWD {{ "{:,}".format(baggage_fee) }}，實際餘位與價格以航空公司／訂票頁為準。
      </p>
    </div>
  </div>
</body>
</html>
"""
)


_DUSK_DAILY_DIGEST_TEMPLATE = Template(
    r"""<!DOCTYPE html>
<html lang="zh-Hant">
<head><meta charset="UTF-8" /></head>
<body style="margin:0;padding:0;background:#ECEAE4;font-family:'Microsoft JhengHei','PingFang TC',Arial,sans-serif;color:#1C1917;-webkit-font-smoothing:antialiased;">
  <div style="max-width:640px;margin:20px auto;background:#F5F3EE;border-radius:12px;overflow:hidden;border:1px solid #DDD8CE;">
    <!-- Dusk Slate Header -->
    <div style="background:#1B1D24;border-top:3px solid #E8B88A;padding:22px 24px 18px;color:#F7F5F0;">
      <div style="font-size:11px;letter-spacing:1.4px;color:#E8B88A;font-weight:bold;text-transform:uppercase;margin-bottom:6px;">
        TAIPEI → JP · KR DAILY DIGEST
      </div>
      <h1 style="margin:0 0 6px;font-size:20px;line-height:1.3;color:#F7F5F0;font-weight:700;">
        今日票價日報｜暫無新破盤神票
      </h1>
      <p style="margin:0;font-size:12.5px;color:#B6BAC6;line-height:1.5;">
        {{ sent_at }} ｜ 已完成請假 ≤ {{ max_pto_days }} 天全航線巡檢 ｜ 廉航已計入 +${{ "{:,}".format(baggage_fee) }} 行李
      </p>
      {% if history_status_text %}
      <div style="margin-top:10px;display:inline-block;padding:4px 10px;border-radius:999px;background:#262934;border:1px solid #3A3E4D;font-size:11.5px;color:#D6D9E2;">
        {{ history_status_text }}
      </div>
      {% endif %}
    </div>

    <div style="padding:18px 20px 14px;">
      <div style="background:#FDFCFA;border:1px solid #E5E0D5;border-radius:10px;padding:14px 16px;margin-bottom:14px;font-size:13px;color:#44403C;line-height:1.6;">
        本次掃描未出現新的 <strong>S 級必搶</strong>、<strong>傳航倒贏</strong>、<strong>歷史新低</strong> 或 <strong>再降 ≥ ${{ "{:,}".format(renotify_drop_twd) }}</strong> 的航班。以下為各城市目前最低參考價（實付含行李）：
      </div>

      <div style="background:#FDFCFA;border:1px solid #E5E0D5;border-radius:10px;overflow:hidden;">
        <table style="width:100%;border-collapse:collapse;font-size:12.5px;">
          <thead>
            <tr style="background:#EDEAE2;color:#44403C;text-align:left;">
              <th style="padding:9px 12px;font-weight:700;">城市</th>
              <th style="padding:9px 8px;font-weight:700;">最低航班與日期</th>
              <th style="padding:9px 8px;font-weight:700;">請假</th>
              <th style="padding:9px 12px;text-align:right;font-weight:700;">實付最低價</th>
            </tr>
          </thead>
          <tbody>
            {% for r in rows %}
            <tr>
              <td style="padding:10px 12px;border-top:1px solid #ECE8DF;font-weight:700;color:#1B1D24;white-space:nowrap;">
                {{ r.city }}
              </td>
              <td style="padding:10px 8px;border-top:1px solid #ECE8DF;color:#44403C;">
                <strong>{{ r.airline }}</strong> <span style="color:#78716C;">({{ r.carrier_zh }})</span><br/>
                <span style="font-size:11.5px;color:#78716C;">{{ r.depart_str }} – {{ r.return_str }}</span>
              </td>
              <td style="padding:10px 8px;border-top:1px solid #ECE8DF;color:#57534E;white-space:nowrap;">
                請 {{ r.pto_days }} 休 {{ r.total_days }}
              </td>
              <td style="padding:10px 12px;border-top:1px solid #ECE8DF;text-align:right;white-space:nowrap;">
                <a href="{{ r.booking_url }}" style="color:#1B1D24;font-weight:800;text-decoration:none;font-size:14px;">
                  TWD {{ "{:,}".format(r.effective_price) }}
                </a>
                <div style="margin-top:3px;font-size:11px;">
                  <a href="{{ r.skyscanner_url }}" style="color:#78716C;text-decoration:underline;margin-right:6px;">Skyscanner</a>
                  <a href="{{ r.tripcom_url }}" style="color:#78716C;text-decoration:underline;">Trip.com</a>
                </div>
              </td>
            </tr>
            {% endfor %}
          </tbody>
        </table>
      </div>

      <div style="margin:14px 0 8px;padding:11px 14px;background:#EDEAE2;border-radius:8px;font-size:12px;color:#44403C;line-height:1.6;">
        {% if has_attachment %}
        <strong>完整互動報表已隨信附上</strong>：下載本信附件（<code>.html</code>）用瀏覽器開啟即可瀏覽完整清單與 3 個月走勢圖（本機亦存於 <code style="background:#FDFCFA;padding:2px 6px;border-radius:4px;color:#1B1D24;">reports/latest.html</code>）。
        {% else %}
        完整清單與 3 個月價格走勢圖請開啟本機報表：<code style="background:#FDFCFA;padding:2px 6px;border-radius:4px;color:#1B1D24;">reports/latest.html</code>
        {% endif %}
      </div>
      <p style="margin:6px 0 4px;font-size:11px;color:#78716C;">
        註：系統持續為您每日累積私人歷史票價庫，一旦出現新神票或顯著降價將立刻切換為「必搶快報」呈現。
      </p>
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


def render_deal_email_html(
    deals: list[EvaluatedOffer],
    sent_at: datetime | None = None,
    total_deals_count: int | None = None,  # 保留參數相容性，刻意不在文案中顯示製造焦慮的總筆數
    *,
    baggage_fee: int = 2200,
    max_pto_days: int = 3,
    history_days: int = 0,
    total_snapshots: int = 0,
    history_min_days: int = 7,
    has_attachment: bool = False,
) -> str:
    """渲染 Hallmark Dusk 風格一致化的精簡卡片式必搶快報 HTML（100% Gmail 相容）。"""
    _ = total_deals_count
    cards = [_build_card_vm(item, idx, baggage_fee) for idx, item in enumerate(deals)]
    return _DUSK_DEAL_EMAIL_TEMPLATE.render(
        cards=cards,
        sent_at=(sent_at or datetime.now()).strftime("%Y-%m-%d %H:%M"),
        baggage_fee=baggage_fee,
        max_pto_days=max_pto_days,
        history_status_text=_format_history_status(history_days, total_snapshots, history_min_days),
        has_attachment=has_attachment,
    )


def render_daily_digest_email_html(
    city_floors: list[EvaluatedOffer],
    sent_at: datetime | None = None,
    *,
    baggage_fee: int = 2200,
    max_pto_days: int = 3,
    renotify_drop_twd: int = 500,
    history_days: int = 0,
    total_snapshots: int = 0,
    history_min_days: int = 7,
    has_attachment: bool = False,
) -> str:
    """渲染無新神票時的 Dusk 風格簡短日報 HTML（7 城市最新底價總覽）。"""
    rows = [_build_card_vm(item, idx, baggage_fee) for idx, item in enumerate(city_floors)]
    return _DUSK_DAILY_DIGEST_TEMPLATE.render(
        rows=rows,
        sent_at=(sent_at or datetime.now()).strftime("%Y-%m-%d %H:%M"),
        baggage_fee=baggage_fee,
        max_pto_days=max_pto_days,
        renotify_drop_twd=renotify_drop_twd,
        history_status_text=_format_history_status(history_days, total_snapshots, history_min_days),
        has_attachment=has_attachment,
    )


def _resolve_html_attachment(config: AppConfig, html_report_path: Path | None) -> tuple[Path | None, str | None]:
    if not config.alerts.attach_html_report or html_report_path is None:
        return None, None
    path = Path(html_report_path)
    if not path.is_file():
        return None, None
    filename = f"tw_flight_deals_{datetime.now().strftime('%Y%m%d_%H%M')}.html"
    return path, filename


def send_deal_alert_email(
    config: AppConfig,
    deals: list[EvaluatedOffer],
    *,
    history_days: int = 0,
    total_snapshots: int = 0,
    html_report_path: Path | None = None,
) -> bool:
    """寄出 Dusk 精簡卡片式必搶快報（請假 ≤ 3 天、Top 5、每城 1 筆，並可附完整 HTML 報表）。"""
    if not deals:
        return False

    if not config.email.is_configured:
        logger.warning(
            "發現 %d 筆必搶機票，但尚未在 .env 設定有效的 Gmail 寄信憑證，略過寄信。",
            len(deals),
        )
        return False

    featured = select_top_deals_for_email(
        deals,
        max_total=config.alerts.email_max_total_deals,
        max_per_city=config.alerts.email_max_per_city,
        max_pto_days=config.alerts.email_max_pto_days,
    )
    if not featured:
        return False

    attach_path, attach_name = _resolve_html_attachment(config, html_report_path)
    baggage_fee = config.general.lcc_baggage_estimate_twd
    lead = featured[0]
    lead_eff = lead.effective_price or (
        lead.offer.price + (baggage_fee if lead.offer.carrier_type == "lcc" else 0)
    )
    lead_note = "（比廉航便宜）" if lead.fsc_inversion_diff > 0 else "起"
    subject = (
        f"{config.alerts.email_subject_prefix} "
        f"本日必搶 {len(featured)} 筆（請假 ≤ {config.alerts.email_max_pto_days} 天）｜"
        f"{lead.offer.dest_city_name} {lead.offer.airline_name} 實付 TWD {lead_eff:,} {lead_note}"
    ).strip()

    html_body = render_deal_email_html(
        featured,
        baggage_fee=baggage_fee,
        max_pto_days=config.alerts.email_max_pto_days,
        history_days=history_days,
        total_snapshots=total_snapshots,
        history_min_days=config.alerts.history_min_days,
        has_attachment=attach_path is not None,
    )

    plain_lines = [
        f"台北出發日韓必搶機票精選 Top {len(featured)}（請假 ≤ {config.alerts.email_max_pto_days} 天，廉航已含 +${baggage_fee:,} 行李）：",
        "",
    ]
    for d in featured:
        eff = d.effective_price or (d.offer.price + (baggage_fee if d.offer.carrier_type == "lcc" else 0))
        tags_str = f" [{' / '.join(d.highlight_tags[:2])}]" if d.highlight_tags else ""
        plain_lines.append(
            f"- {d.offer.dest_city_name} ({d.offer.origin}->{d.offer.dest}) {d.offer.airline_name}{tags_str} "
            f"| {d.offer.depart_date}~{d.offer.return_date} (請{d.calendar_info.pto_days}休{d.calendar_info.total_days}) "
            f"| 實付 TWD {eff:,} | {d.offer.booking_url}"
        )
    plain_lines.append("")
    if attach_path is not None:
        plain_lines.append("完整互動式報表已隨信附上（下載附件 .html 後用瀏覽器開啟即可互動篩選）。")
    else:
        plain_lines.append("完整清單與 3 個月走勢圖請開啟本機報表 reports/latest.html。")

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


def send_daily_digest_email(
    config: AppConfig,
    analysis: AnalysisResult,
    *,
    html_report_path: Path | None = None,
) -> bool:
    """無新神票時寄出簡短「今日票價日報」（各城市請假 ≤ 3 天最低實付價總覽，並可附完整 HTML 報表）。"""
    if not analysis.evaluated_offers:
        return False

    if not config.email.is_configured:
        logger.warning("尚未在 .env 設定有效的 Gmail 寄信憑證，略過簡短日報寄信。")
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
    cheapest_eff = cheapest.effective_price or (
        cheapest.offer.price + (baggage_fee if cheapest.offer.carrier_type == "lcc" else 0)
    )
    subject = (
        f"[機票日報] 今日暫無新神票（請假 ≤ {config.alerts.email_max_pto_days} 天）｜"
        f"目前最低 {cheapest.offer.dest_city_name} 實付 TWD {cheapest_eff:,}"
    )

    html_body = render_daily_digest_email_html(
        city_floors,
        baggage_fee=baggage_fee,
        max_pto_days=config.alerts.email_max_pto_days,
        renotify_drop_twd=config.alerts.price_drop_renotify_twd,
        history_days=analysis.history_days_accumulated,
        total_snapshots=analysis.total_snapshots_in_db,
        history_min_days=config.alerts.history_min_days,
        has_attachment=attach_path is not None,
    )

    plain_lines = [
        f"今日票價日報（請假 ≤ {config.alerts.email_max_pto_days} 天）：暫無新 S 級神票或顯著再降價。",
        "各城市目前實付最低參考價（廉航已含行李）：",
        "",
    ]
    for d in city_floors:
        eff = d.effective_price or (d.offer.price + (baggage_fee if d.offer.carrier_type == "lcc" else 0))
        plain_lines.append(
            f"- {d.offer.dest_city_name}: {d.offer.airline_name} | {d.offer.depart_date}~{d.offer.return_date} "
            f"(請{d.calendar_info.pto_days}休{d.calendar_info.total_days}) | TWD {eff:,} | {d.offer.booking_url}"
        )
    plain_lines.append("")
    if attach_path is not None:
        plain_lines.append("完整互動式報表已隨信附上（下載附件 .html 後用瀏覽器開啟即可互動篩選）。")
    else:
        plain_lines.append("完整清單與走勢圖請開啟本機報表 reports/latest.html。")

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


def send_test_email(config: AppConfig) -> bool:
    """寄出一封測試信以確認 Gmail SMTP 與應用程式密碼設定正確。"""
    if not config.email.is_configured:
        raise RuntimeError("請先複製 .env.example 為 .env，並填入您的 GMAIL_SENDER、GMAIL_APP_PASSWORD 與 GMAIL_RECIPIENT。")

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    subject = f"{config.alerts.email_subject_prefix} Gmail 通知連線測試成功"
    plain_body = f"恭喜！台北飛日韓便宜機票監控工具的 Gmail 通知功能已設定完成。\n測試時間：{now_str}"
    html_body = (
        "<div style='font-family:Microsoft JhengHei,Arial,sans-serif;max-width:560px;margin:20px auto;"
        "background:#F5F3EE;border-radius:12px;overflow:hidden;border:1px solid #DDD8CE;'>"
        "<div style='background:#1B1D24;border-top:3px solid #E8B88A;padding:20px 24px;color:#F7F5F0;'>"
        "<h2 style='margin:0;color:#E8B88A;font-size:18px;'>✈ Gmail 通知測試成功</h2>"
        "</div>"
        "<div style='padding:18px 24px;color:#1C1917;font-size:13.5px;line-height:1.6;'>"
        "<p style='margin:0 0 8px;'>您的台北出發日韓便宜機票監控工具已可正常透過 Gmail 寄出 Dusk 風格快報與每日日報。</p>"
        f"<p style='margin:0;color:#78716C;font-size:12px;'>測試時間：{now_str}</p>"
        "</div></div>"
    )
    return _send_smtp(
        sender=config.email.sender,
        app_password=config.email.app_password,
        recipient=config.email.recipient,
        subject=subject,
        plain_body=plain_body,
        html_body=html_body,
    )


def parse_recipients(recipient: str | list[str]) -> list[str]:
    """將收件人字串（支援逗號、分號或換行分隔）或清單正規化為乾淨的 Email 清單。"""
    if isinstance(recipient, list):
        items = recipient
    else:
        items = recipient.replace(";", ",").replace("\n", ",").split(",")
    cleaned: list[str] = []
    for addr in items:
        s = addr.strip()
        if s and s not in cleaned:
            cleaned.append(s)
    return cleaned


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

    msg["Subject"] = subject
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
) -> bool:
    recipients = parse_recipients(recipient)
    if not recipients:
        raise ValueError("未設定有效的收件人 Email（GMAIL_RECIPIENT）")

    msg = build_email_message(
        sender=sender,
        recipient=recipients,
        subject=subject,
        plain_body=plain_body,
        html_body=html_body,
        attachment_path=attachment_path,
        attachment_name=attachment_name,
    )

    # Gmail 應用程式密碼有時含空白，移除後再登入
    clean_password = app_password.replace(" ", "")
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as server:
        server.login(sender, clean_password)
        server.sendmail(sender, recipients, msg.as_string())

    attach_note = f"（附檔：{attachment_name or attachment_path.name}）" if attachment_path else ""
    logger.info("已成功寄出 Email 通知給 %s（主旨：%s）%s", ", ".join(recipients), subject, attach_note)
    return True
