"""Google Flights 免費即時票價擷取引擎（含雙區塊解析、容錯、節流與訂票連結生成）。"""

from __future__ import annotations

import json
import logging
import random
import time
from dataclasses import dataclass
from datetime import date
from typing import Callable

from fast_flights import FlightQuery, Passengers, create_query, fetch_flights_html
from selectolax.lexbor import LexborHTMLParser

from src.airline_catalog import AirlineInfo, classify_airline
from src.config_loader import AppConfig

logger = logging.getLogger(__name__)


def build_skyscanner_url(
    origin: str,
    dest: str,
    depart_date: date,
    return_date: date,
    *,
    adults: int = 1,
    direct_only: bool = True,
) -> str:
    """產生自動帶入機場、去回日期與直飛篩選的 Skyscanner 台灣站比價連結。"""
    dep_code = depart_date.strftime("%y%m%d")
    ret_code = return_date.strftime("%y%m%d")
    direct_flag = "true" if direct_only else "false"
    return (
        f"https://www.skyscanner.com.tw/transport/flights/"
        f"{origin.lower()}/{dest.lower()}/{dep_code}/{ret_code}/"
        f"?adults={adults}&adultsv2={adults}&cabinclass=economy&preferdirects={direct_flag}&rtn=1"
    )


def build_tripcom_url(
    origin: str,
    dest: str,
    depart_date: date,
    return_date: date,
    *,
    adults: int = 1,
    direct_only: bool = True,
    currency: str = "TWD",
) -> str:
    """產生自動帶入機場、去回日期與直飛篩選的 Trip.com 台灣站比價連結。"""
    nonstop = "on" if direct_only else "off"
    return (
        f"https://tw.trip.com/flights/showfarefirst"
        f"?dcity={origin.lower()}&acity={dest.lower()}"
        f"&ddate={depart_date.isoformat()}&rdate={return_date.isoformat()}"
        f"&triptype=rt&class=y&quantity={adults}&nonstoponly={nonstop}&curr={currency.upper()}"
    )


@dataclass(frozen=True)
class FlightOffer:
    origin: str
    dest: str
    dest_city_code: str
    dest_city_name: str
    dest_country: str
    depart_date: date
    return_date: date
    airline_code: str
    airline_name: str
    airline_raw: str
    carrier_type: str        # "fsc" | "lcc"
    price: int
    currency: str
    depart_time: str         # 去程起飛時間 HH:MM
    arrival_time: str        # 去程抵達時間 HH:MM
    duration_minutes: int    # 去程飛行時間（分鐘）
    stops: int
    is_best: bool            # 是否為 Google Flights「最佳航班」
    booking_url: str

    @property
    def skyscanner_url(self) -> str:
        return build_skyscanner_url(
            self.origin,
            self.dest,
            self.depart_date,
            self.return_date,
            direct_only=(self.stops == 0),
        )

    @property
    def tripcom_url(self) -> str:
        return build_tripcom_url(
            self.origin,
            self.dest,
            self.depart_date,
            self.return_date,
            direct_only=(self.stops == 0),
            currency=self.currency,
        )


def _parse_time_tuple(value: list[int | None] | None) -> str:
    padded = [*(value or []), None, None]
    hour = padded[0] or 0
    minute = padded[1] or 0
    return f"{hour:02d}:{minute:02d}"


def _extract_price(item: list) -> int | None:
    """安全提取票價整數；若 Google Flights 該班次無票價則回傳 None。"""
    try:
        price_block = item[1]
        if not isinstance(price_block, list) or not price_block:
            return None
        first = price_block[0]
        if not isinstance(first, list) or len(first) < 2:
            return None
        val = first[1]
        if isinstance(val, (int, float)) and val > 0:
            return int(round(val))
    except (IndexError, TypeError, ValueError):
        return None
    return None


def parse_google_flights_html(
    html: str,
    *,
    origin: str,
    dest: str,
    dest_city_code: str,
    dest_city_name: str,
    dest_country: str,
    depart_date: date,
    return_date: date,
    currency: str,
    booking_url: str,
    max_stops: int | None = 0,
) -> list[FlightOffer]:
    """解析 Google Flights HTML，同時抓取「最佳航班 (payload[2])」與「其他航班 (payload[3])」。"""
    parser = LexborHTMLParser(html)
    script = parser.css_first(r"script.ds\:1")
    if script is None:
        logger.warning("Google Flights 回傳頁面中找不到航班資料腳本 (%s->%s %s)", origin, dest, depart_date)
        return []

    raw_text = script.text()
    if "data:" not in raw_text:
        return []

    data_str = raw_text.split("data:", 1)[1].rsplit(",", 1)[0]
    if data_str.endswith("errorHasStatus: true"):
        return []

    try:
        payload = json.loads(data_str)
    except json.JSONDecodeError as exc:
        logger.warning("解析 Google Flights JSON 失敗 (%s->%s): %s", origin, dest, exc)
        return []

    sections: list[tuple[bool, list]] = []
    if len(payload) > 2 and isinstance(payload[2], list) and payload[2] and isinstance(payload[2][0], list):
        sections.append((True, payload[2][0]))
    if len(payload) > 3 and isinstance(payload[3], list) and payload[3] and isinstance(payload[3][0], list):
        sections.append((False, payload[3][0]))

    offers: list[FlightOffer] = []
    for is_best, entries in sections:
        for item in entries:
            if not isinstance(item, list) or not item:
                continue
            price = _extract_price(item)
            if price is None:
                continue

            try:
                flight_block = item[0]
                raw_airlines = flight_block[1] if isinstance(flight_block[1], list) else [str(flight_block[1])]
                segments = flight_block[2] if isinstance(flight_block[2], list) else []
            except (IndexError, TypeError):
                continue

            if not segments:
                continue

            stops = max(0, len(segments) - 1)
            if max_stops is not None and stops > max_stops:
                continue

            first_seg = segments[0]
            last_seg = segments[-1]
            try:
                seg_origin = str(first_seg[3] or origin).upper()
                seg_dest = str(last_seg[6] or dest).upper()
                dep_time = _parse_time_tuple(first_seg[8])
                arr_time = _parse_time_tuple(last_seg[10])
                duration_min = sum(int(s[11] or 0) for s in segments if isinstance(s, list) and len(s) > 11)
            except (IndexError, TypeError, ValueError):
                seg_origin = origin
                seg_dest = dest
                dep_time = "--:--"
                arr_time = "--:--"
                duration_min = 0

            raw_airline_str = ", ".join(str(a) for a in raw_airlines if a)
            airline_info: AirlineInfo = classify_airline(raw_airline_str)

            offers.append(
                FlightOffer(
                    origin=seg_origin,
                    dest=seg_dest,
                    dest_city_code=dest_city_code,
                    dest_city_name=dest_city_name,
                    dest_country=dest_country,
                    depart_date=depart_date,
                    return_date=return_date,
                    airline_code=airline_info.code,
                    airline_name=airline_info.display_name,
                    airline_raw=airline_info.raw_name,
                    carrier_type=airline_info.carrier_type,
                    price=price,
                    currency=currency,
                    depart_time=dep_time,
                    arrival_time=arr_time,
                    duration_minutes=duration_min,
                    stops=stops,
                    is_best=is_best,
                    booking_url=booking_url,
                )
            )

    # 同一組「航線+日期+航空公司」只保留最便宜的班次（同時保留最佳航班優先）
    best_by_airline: dict[tuple[str, str, str], FlightOffer] = {}
    for offer in offers:
        key = (offer.origin, offer.dest, offer.airline_name)
        prev = best_by_airline.get(key)
        if prev is None or offer.price < prev.price or (offer.price == prev.price and offer.is_best and not prev.is_best):
            best_by_airline[key] = offer

    return sorted(best_by_airline.values(), key=lambda x: x.price)


class GoogleFlightsFetcher:
    """具備隨機延遲與重試機制的 Google Flights 免費抓取器。"""

    def __init__(self, config: AppConfig, sleep_fn: Callable[[float], None] = time.sleep) -> None:
        self.config = config
        self._sleep = sleep_fn
        self._request_count = 0

    def fetch_route(
        self,
        *,
        origin: str,
        dest: str,
        dest_city_code: str,
        dest_city_name: str,
        dest_country: str,
        depart_date: date,
        return_date: date,
    ) -> list[FlightOffer]:
        """查詢單一航線與單一去回日期的所有直飛（或指定轉機上限）航空最低價。"""
        if self._request_count > 0:
            delay = random.uniform(
                self.config.scanner.delay_min_seconds,
                self.config.scanner.delay_max_seconds,
            )
            self._sleep(delay)
        self._request_count += 1

        max_stops = self.config.general.max_stops
        q = create_query(
            flights=[
                FlightQuery(
                    date=depart_date.isoformat(),
                    from_airport=origin,
                    to_airport=dest,
                    max_stops=max_stops,
                ),
                FlightQuery(
                    date=return_date.isoformat(),
                    from_airport=dest,
                    to_airport=origin,
                    max_stops=max_stops,
                ),
            ],
            trip="round-trip",
            passengers=Passengers(adults=self.config.general.adults),
            seat=self.config.general.seat,
            currency=self.config.general.currency,
            language="zh-TW",
            max_stops=max_stops,
        )
        booking_url = q.url()

        last_err: Exception | None = None
        for attempt in range(self.config.scanner.max_retries + 1):
            try:
                html = fetch_flights_html(q)
                return parse_google_flights_html(
                    html,
                    origin=origin,
                    dest=dest,
                    dest_city_code=dest_city_code,
                    dest_city_name=dest_city_name,
                    dest_country=dest_country,
                    depart_date=depart_date,
                    return_date=return_date,
                    currency=self.config.general.currency,
                    booking_url=booking_url,
                    max_stops=max_stops,
                )
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                logger.warning(
                    "查詢失敗 (%s->%s %s~%s) 第 %d/%d 次：%s",
                    origin,
                    dest,
                    depart_date,
                    return_date,
                    attempt + 1,
                    self.config.scanner.max_retries + 1,
                    exc,
                )
                if attempt < self.config.scanner.max_retries:
                    self._sleep(2.5 * (attempt + 1))

        logger.error(
            "放棄查詢 (%s->%s %s~%s)，最後錯誤：%s",
            origin,
            dest,
            depart_date,
            return_date,
            last_err,
        )
        return []
