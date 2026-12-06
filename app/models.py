"""Типи даних застосунку."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

SINGLE_TAX = "single_tax"
MILITARY_LEVY = "military_levy"
ESV = "esv"

TAX_TYPES = (SINGLE_TAX, MILITARY_LEVY, ESV)
TAX_NAMES = {
    SINGLE_TAX: "Єдиний податок",
    MILITARY_LEVY: "Військовий збір",
    ESV: "ЄСВ",
}

STATUS_PLANNED = "planned"
STATUS_PAID = "paid"
STATUS_CONFIRMED = "confirmed"
PAYMENT_STATUSES = (STATUS_PLANNED, STATUS_PAID, STATUS_CONFIRMED)
STATUS_NAMES = {
    STATUS_PLANNED: "заплановано",
    STATUS_PAID: "сплачено",
    STATUS_CONFIRMED: "підтверджено ДПС",
}

RATE_SOURCE_NBU = "nbu"
RATE_SOURCE_MANUAL = "manual"


@dataclass
class IncomeCalculation:
    amount: Decimal
    currency: str
    rate: Decimal
    uah: Decimal
    single_tax: Decimal
    military_levy: Decimal
    single_tax_rate: Decimal
    military_levy_rate: Decimal
    esv_month: Decimal | None = None  # окремо, не входить у reserve

    @property
    def reserve(self) -> Decimal:
        return self.single_tax + self.military_levy


@dataclass
class IncomeEntry:
    id: int | None
    credited_date: date
    currency: str
    amount: Decimal
    nbu_rate: Decimal
    rate_date: date
    rate_source: str
    uah: Decimal
    source: str | None = None
    invoice: str | None = None
    external_id: str | None = None


@dataclass
class TaxRule:
    tax_type: str
    valid_from: date
    valid_to: date | None
    rate: Decimal | None
    fixed_amount: Decimal | None
    note: str | None = None
    id: int | None = None


@dataclass
class Obligation:
    id: int | None
    tax_type: str
    period: str
    calculated: Decimal
    due_date: date
    paid: Decimal = Decimal("0.00")  # сплачено або підтверджено
    planned: Decimal = Decimal("0.00")

    @property
    def remaining(self) -> Decimal:
        rest = self.calculated - self.paid
        return rest if rest > 0 else Decimal("0.00")

    @property
    def name(self) -> str:
        return TAX_NAMES.get(self.tax_type, self.tax_type)


@dataclass
class TaxAccount:
    id: int | None
    tax_type: str
    territorial_key: str
    iban: str
    recipient: str
    recipient_tin: str
    budget_code: str | None
    source: str
    verified_at: str | None = None
    active: bool = True
    extra: dict = field(default_factory=dict)
