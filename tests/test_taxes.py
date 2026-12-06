from datetime import date
from decimal import Decimal

import pytest

from app.money import MoneyError, fmt_money, from_kopecks, round_money, to_decimal, to_kopecks
from app.periods import Period
from app.services import taxes
from app.services.taxes import calculate_income


def test_plan_example():
    calc = calculate_income("2736", "45.3206")
    assert calc.uah == Decimal("123997.16")
    assert calc.single_tax == Decimal("6199.86")
    assert calc.military_levy == Decimal("1239.97")
    assert calc.reserve == Decimal("7439.83")


def test_rounding_half_up():
    assert round_money(Decimal("0.005")) == Decimal("0.01")
    assert round_money(Decimal("0.0049")) == Decimal("0.00")
    assert round_money(Decimal("-1.005")) == Decimal("-1.01")
    calc = calculate_income("0.10", "1.05")  # 0.105 грн -> 0.11
    assert calc.uah == Decimal("0.11")


def test_float_rejected_and_parsing():
    with pytest.raises(MoneyError):
        to_decimal(1.1)
    assert to_decimal("1 234,56") == Decimal("1234.56")
    assert to_decimal("1 234.5") == Decimal("1234.5")
    with pytest.raises(MoneyError):
        to_decimal("abc")


def test_kopecks_roundtrip():
    assert to_kopecks("123997.16") == 12399716
    assert from_kopecks(12399716) == Decimal("123997.16")
    assert fmt_money(Decimal("123997.16")) == "123 997,16"


def test_invalid_amounts():
    with pytest.raises(ValueError):
        calculate_income("0", "40")
    with pytest.raises(ValueError):
        calculate_income("100", "-1")


def test_rules_by_date(db):
    rules = db.tax_rules()
    assert taxes.rate_for(rules, "single_tax", date(2026, 3, 1)) == Decimal("0.05")
    assert taxes.rate_for(rules, "military_levy", date(2026, 3, 1)) == Decimal("0.01")
    assert taxes.rate_for(rules, "military_levy", date(2024, 6, 1)) == 0  # до 2025 для 3 групи не було
    assert taxes.esv_for_month(rules, 2025, 5) == Decimal("1760.00")
    assert taxes.esv_for_month(rules, 2026, 5) == Decimal("1902.34")


def test_esv_exemption_rule_overrides(db):
    db.add_tax_rule(taxes.parse_rule_args("esv", "2026-04-01", "2026-06-30", fixed_amount="0", note="пільга"))
    rules = db.tax_rules()
    assert taxes.esv_for_month(rules, 2026, 3) == Decimal("1902.34")
    assert taxes.esv_for_month(rules, 2026, 5) == Decimal("0.00")
    assert taxes.esv_for_month(rules, 2026, 7) == Decimal("1902.34")
    assert taxes.period_esv(rules, Period.parse("2026-Q2")) == Decimal("0.00")
    assert taxes.period_esv(rules, Period.parse("2026-Q1")) == Decimal("5707.02")


def test_rule_args_validation():
    with pytest.raises(ValueError):
        taxes.parse_rule_args("esv", "2026-01-01")
    with pytest.raises(ValueError):
        taxes.parse_rule_args("esv", "2026-01-01", rate="0.1", fixed_amount="1")


def test_period_tax_rounds_once(db):
    rules = db.tax_rules()
    incomes = [(date(2026, 1, 10), Decimal("0.10")), (date(2026, 1, 11), Decimal("0.10"))]
    # 0.005 + 0.005 = 0.01 (а не 0.01 + 0.01 при округленні кожного)
    assert taxes.period_tax(rules, "single_tax", incomes) == Decimal("0.01")


def test_due_dates():
    dl = {"single_tax_days_after_quarter": 50, "military_levy_days_after_quarter": 50,
          "esv_day_of_next_month": 20, "declaration_days_after_quarter": 40}
    q1 = Period.parse("2026-Q1")
    assert taxes.due_date("single_tax", q1, dl) == date(2026, 5, 20)
    assert taxes.declaration_due(q1, dl) == date(2026, 5, 10)
    assert taxes.due_date("esv", q1, dl) == date(2026, 4, 20)
    q4 = Period.parse("2026-Q4")
    assert taxes.due_date("esv", q4, dl) == date(2027, 1, 20)
    assert taxes.due_date("military_levy", q4, dl) == date(2027, 2, 19)


def test_periods():
    assert Period.parse("2026-Q2").start == date(2026, 4, 1)
    assert Period.parse("2026-Q2").end == date(2026, 6, 30)
    assert Period.parse("2026-02").end == date(2026, 2, 28)
    assert Period.parse("2026").months()[-1] == (2026, 12)
    assert Period.parse("2026-Q4").next().key == "2027-Q1"
    assert Period.quarter_of(date(2026, 11, 9)).key == "2026-Q4"
    with pytest.raises(ValueError):
        Period.parse("2026-13")
