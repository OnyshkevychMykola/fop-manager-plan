"""Офіційний курс НБУ: запит до відкритого API та кеш у локальній БД."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Callable

import requests

from ..models import RATE_SOURCE_MANUAL, RATE_SOURCE_NBU
from ..money import to_decimal
from ..storage import Database

NBU_URL = "https://bank.gov.ua/NBUStatService/v1/statdirectory/exchange"


class NbuError(RuntimeError):
    """Курс НБУ недоступний або відповідь некоректна."""


def get_nbu_rate(day: date, currency: str = "USD", session=None, timeout: float = 10) -> Decimal:
    currency = currency.upper()
    http = session or requests
    try:
        response = http.get(
            NBU_URL,
            params={"valcode": currency, "date": day.strftime("%Y%m%d"), "json": ""},
            timeout=timeout,
        )
        response.raise_for_status()
        data = response.json(parse_float=Decimal)
    except requests.RequestException as exc:
        raise NbuError(f"API НБУ недоступний: {exc}") from exc
    except ValueError as exc:
        raise NbuError("НБУ повернув некоректний JSON") from exc

    if not isinstance(data, list) or not data:
        raise NbuError(f"НБУ не повернув курс {currency} за {day:%d.%m.%Y}")
    item = data[0]
    if not isinstance(item, dict) or "rate" not in item:
        raise NbuError("Неочікуваний формат відповіді НБУ")
    if item.get("cc") != currency or item.get("exchangedate") != day.strftime("%d.%m.%Y"):
        raise NbuError(
            f"Отриманий курс не відповідає запиту: {item.get('cc')} за {item.get('exchangedate')}, "
            f"очікувалось {currency} за {day:%d.%m.%Y}"
        )
    rate = to_decimal(str(item["rate"]))
    if rate <= 0:
        raise NbuError("Некоректний курс (<= 0)")
    return rate


RateFetcher = Callable[[date, str], Decimal]


class RateService:
    """Повертає курс із кешу або з API НБУ. Ручне введення позначається джерелом manual.

    Курс іншої дати ніколи не підставляється автоматично.
    """

    def __init__(self, db: Database, fetcher: RateFetcher | None = None):
        self.db = db
        self.fetcher = fetcher or (lambda d, c: get_nbu_rate(d, c))

    def get(self, day: date, currency: str = "USD", refresh: bool = False) -> tuple[Decimal, str]:
        currency = currency.upper()
        if currency == "UAH":
            return Decimal("1"), RATE_SOURCE_NBU
        if not refresh:
            cached = self.db.get_rate(day, currency)
            if cached:
                return Decimal(cached["rate"]), cached["source"]
        rate = self.fetcher(day, currency)
        self.db.save_rate(day, currency, rate, RATE_SOURCE_NBU)
        return rate, RATE_SOURCE_NBU

    def set_manual(self, day: date, currency: str, rate) -> Decimal:
        rate = to_decimal(rate)
        if rate <= 0:
            raise ValueError("Курс має бути додатним")
        cached = self.db.get_rate(day, currency)
        if cached and cached["source"] == RATE_SOURCE_NBU:
            official = Decimal(cached["rate"])
            if official != rate:
                raise ValueError(
                    f"Для {day:%d.%m.%Y} вже збережено офіційний курс НБУ {official}; "
                    f"ручний курс {rate} не застосовано"
                )
            return official
        self.db.save_rate(day, currency.upper(), rate, RATE_SOURCE_MANUAL)
        return rate
