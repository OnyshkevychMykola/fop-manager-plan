"""Податковий калькулятор: ЄП 5%, ВЗ 1% від доходу; ЄСВ — окремо, фіксований щомісячний внесок."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from ..models import ESV, MILITARY_LEVY, SINGLE_TAX, IncomeCalculation, TaxRule
from ..money import round_money, to_decimal
from ..periods import Period
from ..storage import Database, load_tax_config, parse_date

ZERO = Decimal("0")


class TaxRuleError(LookupError):
    pass


def find_rule(rules: list[TaxRule], tax_type: str, day: date) -> TaxRule | None:
    matching = [
        r for r in rules
        if r.tax_type == tax_type and r.valid_from <= day and (r.valid_to is None or day <= r.valid_to)
    ]
    # Найпізніше правило має пріоритет (дозволяє накладати пільги поверх базового правила)
    return max(matching, key=lambda r: r.valid_from) if matching else None


def rate_for(rules: list[TaxRule], tax_type: str, day: date) -> Decimal:
    rule = find_rule(rules, tax_type, day)
    if rule is None:
        # Немає правила — податок не застосовується на цю дату (напр. ВЗ для 3 групи до 2025)
        return ZERO
    if rule.rate is None:
        raise TaxRuleError(f"Правило {tax_type} від {rule.valid_from} не містить ставки")
    return rule.rate


def esv_for_month(rules: list[TaxRule], year: int, month: int) -> Decimal:
    rule = find_rule(rules, ESV, date(year, month, 1))
    if rule is None or rule.fixed_amount is None:
        return ZERO
    return rule.fixed_amount


def calculate_income(
    amount, rate, single_tax_rate: Decimal = Decimal("0.05"), military_levy_rate: Decimal = Decimal("0.01"),
    currency: str = "USD",
) -> IncomeCalculation:
    """Орієнтовний резерв по одному надходженню. Кожна сума округлюється до копійок."""
    amount = to_decimal(amount)
    rate = to_decimal(rate)
    if amount <= 0:
        raise ValueError("Сума надходження має бути додатною")
    if rate <= 0:
        raise ValueError("Курс має бути додатним")
    uah = round_money(amount * rate)
    return IncomeCalculation(
        amount=amount,
        currency=currency.upper(),
        rate=rate,
        uah=uah,
        single_tax=round_money(uah * single_tax_rate),
        military_levy=round_money(uah * military_levy_rate),
        single_tax_rate=single_tax_rate,
        military_levy_rate=military_levy_rate,
    )


def calculate_for_date(db: Database, amount, rate, day: date, currency: str = "USD") -> IncomeCalculation:
    rules = db.tax_rules()
    calc = calculate_income(
        amount, rate,
        single_tax_rate=rate_for(rules, SINGLE_TAX, day),
        military_levy_rate=rate_for(rules, MILITARY_LEVY, day),
        currency=currency,
    )
    calc.esv_month = esv_for_month(rules, day.year, day.month)
    return calc


def period_tax(rules: list[TaxRule], tax_type: str, incomes: list[tuple[date, Decimal]]) -> Decimal:
    """Податок за період: ставка застосовується до доходу за датою надходження, округлення — один раз."""
    total = sum((uah * rate_for(rules, tax_type, day) for day, uah in incomes), ZERO)
    return round_money(total)


def period_esv(rules: list[TaxRule], period: Period) -> Decimal:
    return round_money(sum((esv_for_month(rules, y, m) for y, m in period.months()), ZERO))


def load_deadlines() -> dict:
    return load_tax_config().get("deadlines", {})


def due_date(tax_type: str, quarter: Period, deadlines: dict | None = None) -> date:
    if quarter.kind != "quarter":
        raise ValueError("Строки сплати рахуються для кварталу")
    d = deadlines if deadlines is not None else load_deadlines()
    end = quarter.end
    if tax_type == ESV:
        nxt = end + timedelta(days=1)
        return date(nxt.year, nxt.month, int(d.get("esv_day_of_next_month", 20)))
    days = int(d.get(f"{tax_type}_days_after_quarter", 50))
    return end + timedelta(days=days)


def declaration_due(quarter: Period, deadlines: dict | None = None) -> date:
    d = deadlines if deadlines is not None else load_deadlines()
    return quarter.end + timedelta(days=int(d.get("declaration_days_after_quarter", 40)))


def parse_rule_args(tax_type: str, valid_from, valid_to=None, rate=None, fixed_amount=None, note=None) -> TaxRule:
    if (rate is None) == (fixed_amount is None):
        raise ValueError("Вкажіть або ставку (rate), або фіксовану суму (fixed_amount)")
    return TaxRule(
        tax_type=tax_type,
        valid_from=parse_date(valid_from),
        valid_to=parse_date(valid_to) if valid_to else None,
        rate=to_decimal(rate) if rate is not None else None,
        fixed_amount=to_decimal(fixed_amount) if fixed_amount is not None else None,
        note=note,
    )
