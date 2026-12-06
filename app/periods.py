"""Звітні періоди: місяць (2026-03), квартал (2026-Q1), рік (2026)."""
from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import date

ROMAN = {1: "I", 2: "II", 3: "III", 4: "IV"}
MONTHS_UA = [
    "", "січень", "лютий", "березень", "квітень", "травень", "червень",
    "липень", "серпень", "вересень", "жовтень", "листопад", "грудень",
]


@dataclass(frozen=True, order=True)
class Period:
    year: int
    kind: str  # "year" | "quarter" | "month"
    number: int = 0  # номер кварталу або місяця

    @classmethod
    def parse(cls, text: str) -> "Period":
        text = text.strip().upper()
        if m := re.fullmatch(r"(\d{4})", text):
            return cls(int(m[1]), "year")
        if m := re.fullmatch(r"(\d{4})-?Q([1-4])", text):
            return cls(int(m[1]), "quarter", int(m[2]))
        if m := re.fullmatch(r"(\d{4})-(\d{1,2})", text):
            month = int(m[2])
            if 1 <= month <= 12:
                return cls(int(m[1]), "month", month)
        raise ValueError(f"Невідомий формат періоду: {text!r} (очікується 2026, 2026-Q1 або 2026-03)")

    @classmethod
    def quarter_of(cls, day: date) -> "Period":
        return cls(day.year, "quarter", (day.month - 1) // 3 + 1)

    @classmethod
    def month_of(cls, day: date) -> "Period":
        return cls(day.year, "month", day.month)

    @property
    def start(self) -> date:
        if self.kind == "year":
            return date(self.year, 1, 1)
        if self.kind == "quarter":
            return date(self.year, (self.number - 1) * 3 + 1, 1)
        return date(self.year, self.number, 1)

    @property
    def end(self) -> date:
        if self.kind == "year":
            return date(self.year, 12, 31)
        last_month = self.number * 3 if self.kind == "quarter" else self.number
        return date(self.year, last_month, calendar.monthrange(self.year, last_month)[1])

    @property
    def key(self) -> str:
        if self.kind == "year":
            return f"{self.year}"
        if self.kind == "quarter":
            return f"{self.year}-Q{self.number}"
        return f"{self.year}-{self.number:02d}"

    @property
    def label(self) -> str:
        if self.kind == "year":
            return f"{self.year} рік"
        if self.kind == "quarter":
            return f"{ROMAN[self.number]} квартал {self.year} р."
        return f"{MONTHS_UA[self.number]} {self.year} р."

    def months(self) -> list[tuple[int, int]]:
        start, end = self.start, self.end
        return [(self.year, m) for m in range(start.month, end.month + 1)]

    def contains(self, day: date) -> bool:
        return self.start <= day <= self.end

    def next(self) -> "Period":
        if self.kind == "year":
            return Period(self.year + 1, "year")
        limit = 4 if self.kind == "quarter" else 12
        if self.number == limit:
            return Period(self.year + 1, self.kind, 1)
        return Period(self.year, self.kind, self.number + 1)

    def __str__(self) -> str:
        return self.key


def quarters_between(first: date, last: date) -> list[Period]:
    result = []
    current = Period.quarter_of(first)
    end = Period.quarter_of(last)
    while current <= end:
        result.append(current)
        current = current.next()
    return result
