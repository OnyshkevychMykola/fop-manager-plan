"""Книга обліку доходів: додавання, редагування з історією змін, фільтри, підсумки."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from ..integrations.nbu import RateService
from ..models import RATE_SOURCE_MANUAL, IncomeCalculation, IncomeEntry
from ..money import from_kopecks, round_money, to_decimal, to_kopecks
from ..periods import Period
from ..storage import Database, now_iso, parse_date
from . import taxes


class DuplicateIncomeError(ValueError):
    pass


@dataclass
class PeriodTotals:
    period: str
    count: int
    uah: Decimal
    single_tax: Decimal
    military_levy: Decimal
    by_currency: dict[str, Decimal]

    @property
    def reserve(self) -> Decimal:
        return self.single_tax + self.military_levy


def make_external_id(*parts) -> str:
    raw = "|".join(str(p).strip().lower() for p in parts)
    return "h:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _row_to_entry(r) -> IncomeEntry:
    return IncomeEntry(
        id=r["id"],
        credited_date=parse_date(r["credited_date"]),
        currency=r["currency"],
        amount=Decimal(r["amount"]),
        nbu_rate=Decimal(r["nbu_rate"]),
        rate_date=parse_date(r["rate_date"]),
        rate_source=r["rate_source"],
        uah=from_kopecks(r["uah_kop"]),
        source=r["source"],
        invoice=r["invoice"],
        external_id=r["external_id"],
    )


def _entry_json(e: IncomeEntry) -> str:
    return json.dumps(
        {
            "credited_date": e.credited_date.isoformat(), "currency": e.currency, "amount": str(e.amount),
            "nbu_rate": str(e.nbu_rate), "rate_source": e.rate_source, "uah": str(e.uah),
            "source": e.source, "invoice": e.invoice, "external_id": e.external_id,
        },
        ensure_ascii=False,
    )


class IncomeService:
    def __init__(self, db: Database, rates: RateService | None = None):
        self.db = db
        self.rates = rates or RateService(db)

    # ---------- розрахунок ----------
    def resolve_rate(self, day: date, currency: str, manual_rate=None) -> tuple[Decimal, str]:
        if manual_rate is not None and str(manual_rate).strip() != "":
            self.rates.set_manual(day, currency, manual_rate)
        return self.rates.get(day, currency)

    def preview(self, credited_date, amount, currency: str = "USD", manual_rate=None) -> IncomeCalculation:
        day = parse_date(credited_date)
        rate, _ = self.resolve_rate(day, currency, manual_rate)
        return taxes.calculate_for_date(self.db, amount, rate, day, currency)

    # ---------- CRUD ----------
    def add(
        self, credited_date, amount, currency: str = "USD", source: str | None = None,
        invoice: str | None = None, external_id: str | None = None, manual_rate=None,
    ) -> tuple[IncomeEntry, IncomeCalculation]:
        day = parse_date(credited_date)
        currency = currency.upper()
        amount = round_money(to_decimal(amount))
        if external_id and self.find_by_external_id(external_id):
            raise DuplicateIncomeError(f"Надходження з ідентифікатором {external_id} вже є в книзі")
        rate, rate_source = self.resolve_rate(day, currency, manual_rate)
        calc = taxes.calculate_for_date(self.db, amount, rate, day, currency)
        ts = now_iso()
        with self.db.transaction() as c:
            cur = c.execute(
                "INSERT INTO income_entries(credited_date, currency, amount, nbu_rate, rate_date, rate_source, "
                "uah_kop, source, invoice, external_id, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (day.isoformat(), currency, str(amount), str(rate), day.isoformat(), rate_source,
                 to_kopecks(calc.uah), source or None, invoice or None, external_id or None, ts, ts),
            )
            entry_id = cur.lastrowid
        entry = self.get(entry_id)
        self._log(entry_id, "create", None, entry, None)
        return entry, calc

    def get(self, entry_id: int) -> IncomeEntry:
        row = self.db.query_one("SELECT * FROM income_entries WHERE id = ?", (entry_id,))
        if not row:
            raise KeyError(f"Надходження #{entry_id} не знайдено")
        return _row_to_entry(row)

    def find_by_external_id(self, external_id: str) -> IncomeEntry | None:
        row = self.db.query_one("SELECT * FROM income_entries WHERE external_id = ?", (external_id,))
        return _row_to_entry(row) if row else None

    def update(self, entry_id: int, reason: str | None = None, manual_rate=None, **changes) -> IncomeEntry:
        """Редагування із фіксацією змін. Зміна дати/валюти/суми перераховує курс і гривневий еквівалент."""
        old = self.get(entry_id)
        allowed = {"credited_date", "amount", "currency", "source", "invoice", "external_id"}
        unknown = set(changes) - allowed
        if unknown:
            raise ValueError(f"Невідомі поля: {', '.join(sorted(unknown))}")
        changes = {k: v for k, v in changes.items() if v is not None}
        day = parse_date(changes.get("credited_date", old.credited_date))
        currency = str(changes.get("currency", old.currency)).upper()
        amount = round_money(to_decimal(changes.get("amount", old.amount)))
        if manual_rate is not None or day != old.credited_date or currency != old.currency:
            rate, rate_source = self.resolve_rate(day, currency, manual_rate)
        else:
            rate, rate_source = old.nbu_rate, old.rate_source
        uah = round_money(amount * rate)
        ext = changes.get("external_id", old.external_id)
        if ext and ext != old.external_id and self.find_by_external_id(ext):
            raise DuplicateIncomeError(f"Ідентифікатор {ext} вже використано")
        with self.db.transaction() as c:
            c.execute(
                "UPDATE income_entries SET credited_date=?, currency=?, amount=?, nbu_rate=?, rate_date=?, "
                "rate_source=?, uah_kop=?, source=?, invoice=?, external_id=?, updated_at=? WHERE id=?",
                (day.isoformat(), currency, str(amount), str(rate), day.isoformat(), rate_source, to_kopecks(uah),
                 changes.get("source", old.source), changes.get("invoice", old.invoice), ext, now_iso(), entry_id),
            )
        new = self.get(entry_id)
        self._log(entry_id, "update", old, new, reason)
        return new

    def delete(self, entry_id: int, reason: str | None = None) -> None:
        old = self.get(entry_id)
        with self.db.transaction() as c:
            c.execute("DELETE FROM income_entries WHERE id = ?", (entry_id,))
        self._log(entry_id, "delete", old, None, reason)

    def history(self, entry_id: int | None = None) -> list[dict]:
        sql = "SELECT * FROM income_history"
        params: tuple = ()
        if entry_id is not None:
            sql += " WHERE income_id = ?"
            params = (entry_id,)
        return [dict(r) for r in self.db.query(sql + " ORDER BY id", params)]

    def _log(self, entry_id: int, change_type: str, old: IncomeEntry | None, new: IncomeEntry | None,
             reason: str | None) -> None:
        with self.db.transaction() as c:
            c.execute(
                "INSERT INTO income_history(income_id, changed_at, change_type, old_data, new_data, reason) "
                "VALUES(?,?,?,?,?,?)",
                (entry_id, now_iso(), change_type, _entry_json(old) if old else None,
                 _entry_json(new) if new else None, reason),
            )

    # ---------- вибірки ----------
    def list(self, period: Period | None = None, start: date | None = None, end: date | None = None) -> list[IncomeEntry]:
        if period is not None:
            start, end = period.start, period.end
        sql = "SELECT * FROM income_entries WHERE 1=1"
        params: list = []
        if start:
            sql += " AND credited_date >= ?"
            params.append(start.isoformat())
        if end:
            sql += " AND credited_date <= ?"
            params.append(end.isoformat())
        sql += " ORDER BY credited_date, id"
        return [_row_to_entry(r) for r in self.db.query(sql, params)]

    def totals(self, period: Period) -> PeriodTotals:
        entries = self.list(period)
        rules = self.db.tax_rules()
        pairs = [(e.credited_date, e.uah) for e in entries]
        by_currency: dict[str, Decimal] = {}
        for e in entries:
            by_currency[e.currency] = by_currency.get(e.currency, Decimal("0")) + e.amount
        return PeriodTotals(
            period=period.key,
            count=len(entries),
            uah=sum((e.uah for e in entries), Decimal("0.00")),
            single_tax=taxes.period_tax(rules, "single_tax", pairs),
            military_levy=taxes.period_tax(rules, "military_levy", pairs),
            by_currency=by_currency,
        )

    def first_date(self) -> date | None:
        row = self.db.query_one("SELECT MIN(credited_date) AS d FROM income_entries")
        return parse_date(row["d"]) if row and row["d"] else None
