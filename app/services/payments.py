"""Податкові зобов'язання, платежі, комісії, продаж валюти та доступний залишок."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from ..models import (
    ESV, MILITARY_LEVY, PAYMENT_STATUSES, SINGLE_TAX, STATUS_CONFIRMED, STATUS_PAID, STATUS_PLANNED,
    TAX_NAMES, Obligation,
)
from ..money import from_kopecks, round_money, to_decimal, to_kopecks
from ..periods import Period, quarters_between
from ..storage import Database, now_iso, parse_date
from . import taxes
from .accounts import AccountService
from .income import IncomeService

ZERO = Decimal("0.00")

DEFAULT_PURPOSE_TEMPLATES = {
    SINGLE_TAX: "*;101;{tin};Єдиний податок з фізичних осіб за {period};;;",
    MILITARY_LEVY: "*;101;{tin};Військовий збір за {period};;;",
    ESV: "*;101;{tin};Єдиний внесок на загальнообов'язкове державне соціальне страхування за {period};;;",
}


class PaymentError(ValueError):
    pass


@dataclass
class PaymentDetails:
    obligation_id: int
    tax_name: str
    period: str
    amount: Decimal
    iban: str
    recipient: str
    recipient_tin: str
    budget_code: str | None
    purpose: str
    account_source: str
    verified_at: str | None
    due_date: date


@dataclass
class AvailableBalance:
    balance: Decimal
    unpaid_obligations: Decimal
    fee_reserve: Decimal
    available: Decimal
    details: list[Obligation] = field(default_factory=list)


class PaymentService:
    def __init__(self, db: Database, income: IncomeService | None = None):
        self.db = db
        self.income = income or IncomeService(db)
        self.accounts = AccountService(db)

    # ---------- зобов'язання ----------
    def recalculate(self, quarter: Period) -> list[Obligation]:
        """Перераховує ЄП, ВЗ і ЄСВ за квартал та зберігає в tax_obligations."""
        if quarter.kind != "quarter":
            raise ValueError("Зобов'язання 3 групи рахуються поквартально (напр. 2026-Q1)")
        rules = self.db.tax_rules()
        entries = self.income.list(quarter)
        pairs = [(e.credited_date, e.uah) for e in entries]
        amounts = {
            SINGLE_TAX: taxes.period_tax(rules, SINGLE_TAX, pairs),
            MILITARY_LEVY: taxes.period_tax(rules, MILITARY_LEVY, pairs),
            ESV: taxes.period_esv(rules, quarter),
        }
        deadlines = taxes.load_deadlines()
        ts = now_iso()
        with self.db.transaction() as c:
            for tax_type, amount in amounts.items():
                c.execute(
                    "INSERT INTO tax_obligations(tax_type, period, calculated_kop, due_date, updated_at) "
                    "VALUES(?,?,?,?,?) ON CONFLICT(tax_type, period) DO UPDATE SET "
                    "calculated_kop = excluded.calculated_kop, due_date = excluded.due_date, "
                    "updated_at = excluded.updated_at",
                    (tax_type, quarter.key, to_kopecks(amount),
                     taxes.due_date(tax_type, quarter, deadlines).isoformat(), ts),
                )
        return self.obligations(quarter)

    def obligations(self, period: Period | None = None) -> list[Obligation]:
        sql = "SELECT * FROM tax_obligations"
        params: list = []
        if period is not None:
            if period.kind == "quarter":
                sql += " WHERE period = ?"
                params.append(period.key)
            elif period.kind == "year":
                sql += " WHERE period LIKE ?"
                params.append(f"{period.year}-Q%")
            else:
                sql += " WHERE period = ?"
                params.append(Period.quarter_of(period.start).key)
        rows = self.db.query(sql + " ORDER BY period, tax_type", params)
        return [self._obligation(r) for r in rows]

    def get_obligation(self, obligation_id: int) -> Obligation:
        r = self.db.query_one("SELECT * FROM tax_obligations WHERE id = ?", (obligation_id,))
        if not r:
            raise KeyError(f"Зобов'язання #{obligation_id} не знайдено")
        return self._obligation(r)

    def _obligation(self, r) -> Obligation:
        sums = self.db.query_one(
            "SELECT COALESCE(SUM(CASE WHEN status IN (?, ?) THEN amount_kop END), 0) AS paid, "
            "COALESCE(SUM(CASE WHEN status = ? THEN amount_kop END), 0) AS planned "
            "FROM tax_payments WHERE obligation_id = ?",
            (STATUS_PAID, STATUS_CONFIRMED, STATUS_PLANNED, r["id"]),
        )
        return Obligation(
            id=r["id"], tax_type=r["tax_type"], period=r["period"], calculated=from_kopecks(r["calculated_kop"]),
            due_date=parse_date(r["due_date"]), paid=from_kopecks(sums["paid"]), planned=from_kopecks(sums["planned"]),
        )

    def recalculate_all(self, until: date | None = None) -> list[Obligation]:
        """Перераховує всі квартали від першого надходження (або налаштування start_date) до поточного."""
        until = until or date.today()
        start_setting = self.db.get_setting("start_date")
        first = parse_date(start_setting) if start_setting else self.income.first_date()
        if first is None:
            return []
        result: list[Obligation] = []
        for q in quarters_between(first, until):
            result.extend(self.recalculate(q))
        return result

    # ---------- платежі ----------
    def add_payment(self, obligation_id: int, amount, day, bank_reference: str | None = None,
                    status: str = STATUS_PAID, note: str | None = None) -> int:
        if status not in PAYMENT_STATUSES:
            raise PaymentError(f"Невідомий статус {status!r}; допустимі: {', '.join(PAYMENT_STATUSES)}")
        self.get_obligation(obligation_id)
        amount = round_money(to_decimal(amount))
        if amount <= 0:
            raise PaymentError("Сума платежу має бути додатною")
        ts = now_iso()
        with self.db.transaction() as c:
            cur = c.execute(
                "INSERT INTO tax_payments(obligation_id, amount_kop, date, bank_reference, status, note, "
                "created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (obligation_id, to_kopecks(amount), parse_date(day).isoformat(), bank_reference, status, note, ts, ts),
            )
            return cur.lastrowid

    def set_status(self, payment_id: int, status: str, bank_reference: str | None = None) -> None:
        if status not in PAYMENT_STATUSES:
            raise PaymentError(f"Невідомий статус {status!r}")
        row = self.db.query_one("SELECT * FROM tax_payments WHERE id = ?", (payment_id,))
        if not row:
            raise KeyError(f"Платіж #{payment_id} не знайдено")
        with self.db.transaction() as c:
            c.execute(
                "UPDATE tax_payments SET status = ?, bank_reference = COALESCE(?, bank_reference), updated_at = ? "
                "WHERE id = ?", (status, bank_reference, now_iso(), payment_id),
            )

    def payments(self, obligation_id: int | None = None) -> list[dict]:
        sql = ("SELECT p.*, o.tax_type, o.period FROM tax_payments p "
               "JOIN tax_obligations o ON o.id = p.obligation_id")
        params: tuple = ()
        if obligation_id is not None:
            sql += " WHERE p.obligation_id = ?"
            params = (obligation_id,)
        result = []
        for r in self.db.query(sql + " ORDER BY p.date, p.id", params):
            d = dict(r)
            d["amount"] = from_kopecks(d.pop("amount_kop"))
            result.append(d)
        return result

    # ---------- реквізити для платежу ----------
    def payment_details(self, obligation_id: int, amount=None) -> PaymentDetails:
        ob = self.get_obligation(obligation_id)
        pay_amount = round_money(to_decimal(amount)) if amount is not None else ob.remaining
        if pay_amount <= 0:
            raise PaymentError(f"Зобов'язання #{obligation_id} вже сплачено повністю")
        territorial_key = self.db.get_setting("territorial_key")
        account = self.accounts.for_payment(ob.tax_type, territorial_key)
        tin = self.db.get_setting("rnokpp")
        if not tin:
            raise PaymentError("Не задано РНОКПП (налаштування rnokpp) для призначення платежу")
        template = self.db.get_setting(f"purpose_{ob.tax_type}") or DEFAULT_PURPOSE_TEMPLATES[ob.tax_type]
        period = Period.parse(ob.period)
        purpose = template.format(tin=tin, period=period.label, tax=TAX_NAMES[ob.tax_type])
        return PaymentDetails(
            obligation_id=ob.id, tax_name=ob.name, period=period.label, amount=pay_amount, iban=account.iban,
            recipient=account.recipient, recipient_tin=account.recipient_tin, budget_code=account.budget_code,
            purpose=purpose, account_source=account.source, verified_at=account.verified_at, due_date=ob.due_date,
        )

    # ---------- комісії та продаж валюти ----------
    def add_fee(self, day, fee_type: str, amount, external_id: str | None = None, note: str | None = None) -> int:
        amount = round_money(to_decimal(amount))
        if external_id and self.db.query_one("SELECT 1 FROM bank_fees WHERE external_id = ?", (external_id,)):
            raise PaymentError(f"Комісія {external_id} вже записана")
        with self.db.transaction() as c:
            cur = c.execute(
                "INSERT INTO bank_fees(date, fee_type, amount_kop, external_id, note) VALUES(?,?,?,?,?)",
                (parse_date(day).isoformat(), fee_type, to_kopecks(amount), external_id, note),
            )
            return cur.lastrowid

    def fees(self, period: Period | None = None) -> list[dict]:
        sql, params = "SELECT * FROM bank_fees", []
        if period:
            sql += " WHERE date BETWEEN ? AND ?"
            params = [period.start.isoformat(), period.end.isoformat()]
        out = []
        for r in self.db.query(sql + " ORDER BY date, id", params):
            d = dict(r)
            d["amount"] = from_kopecks(d.pop("amount_kop"))
            out.append(d)
        return out

    def add_sale(self, day, amount, bank_rate, commission=0, currency: str = "USD",
                 gross_uah=None, external_id: str | None = None, note: str | None = None) -> int:
        """Продаж валюти — не дохід для оподаткування, зберігається окремо."""
        amount = round_money(to_decimal(amount))
        bank_rate = to_decimal(bank_rate)
        gross = round_money(to_decimal(gross_uah)) if gross_uah is not None else round_money(amount * bank_rate)
        if external_id and self.db.query_one("SELECT 1 FROM currency_sales WHERE external_id = ?", (external_id,)):
            raise PaymentError(f"Продаж {external_id} вже записано")
        with self.db.transaction() as c:
            cur = c.execute(
                "INSERT INTO currency_sales(date, currency, amount, bank_rate, gross_uah_kop, commission_uah_kop, "
                "external_id, note) VALUES(?,?,?,?,?,?,?,?)",
                (parse_date(day).isoformat(), currency.upper(), str(amount), str(bank_rate), to_kopecks(gross),
                 to_kopecks(to_decimal(commission)), external_id, note),
            )
            return cur.lastrowid

    def sales(self, period: Period | None = None) -> list[dict]:
        sql, params = "SELECT * FROM currency_sales", []
        if period:
            sql += " WHERE date BETWEEN ? AND ?"
            params = [period.start.isoformat(), period.end.isoformat()]
        out = []
        for r in self.db.query(sql + " ORDER BY date, id", params):
            d = dict(r)
            d["gross_uah"] = from_kopecks(d.pop("gross_uah_kop"))
            d["commission_uah"] = from_kopecks(d.pop("commission_uah_kop"))
            d["net_uah"] = d["gross_uah"] - d["commission_uah"]
            out.append(d)
        return out

    # ---------- доступний залишок ----------
    def available_for_transfer(self, balance, fee_reserve=None, as_of: date | None = None) -> AvailableBalance:
        """Фактичний залишок − ще не сплачені зобов'язання − резерв на комісії.

        Вже сплачені податки та списані комісії не віднімаються вдруге: вони вже відображені в балансі.
        """
        balance = round_money(to_decimal(balance))
        if fee_reserve is None:
            fee_reserve = to_decimal(self.db.get_setting("fee_reserve_uah", "0"))
        fee_reserve = round_money(to_decimal(fee_reserve))
        obligations = self.recalculate_all(as_of)
        unpaid = [o for o in obligations if o.remaining > 0]
        unpaid_total = sum((o.remaining for o in unpaid), ZERO)
        available = balance - unpaid_total - fee_reserve
        return AvailableBalance(
            balance=balance, unpaid_obligations=unpaid_total, fee_reserve=fee_reserve,
            available=available if available > 0 else ZERO, details=unpaid,
        )
