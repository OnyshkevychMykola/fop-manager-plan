import json
from datetime import date
from decimal import Decimal

import pytest

from app.periods import Period
from app.services.accounts import AccountError, AccountService
from app.services.income import DuplicateIncomeError
from app.services.payments import PaymentError
from app.services.reminders import backup, upcoming


def make_iban(bban: str) -> str:
    bban = bban.rjust(25, "0")
    check = 98 - int(bban + "3010" + "00") % 97
    return f"UA{check:02d}{bban}"


IBAN_EP = make_iban("8999980334179879000013999")
IBAN_VZ = make_iban("8999980313111256000013999")
IBAN_ESV = make_iban("8999980000355659201022013")


def test_add_income_and_totals(income):
    entry, calc = income.add("2026-11-09", "2736", source="Client", invoice="INV-1", external_id="tx1")
    assert entry.uah == Decimal("123997.16")
    assert entry.rate_source == "nbu"
    assert calc.reserve == Decimal("7439.83")
    assert calc.esv_month == Decimal("1902.34")
    income.add("09.10.2026", "1000.50")
    totals = income.totals(Period.parse("2026-Q4"))
    assert totals.count == 2
    assert totals.uah == Decimal("123997.16") + Decimal("45343.26")  # 1000.50 * 45.3206 = 45343.2603
    assert totals.by_currency == {"USD": Decimal("3736.50")}
    assert len(income.list(Period.parse("2026-11"))) == 1
    assert income.list(Period.parse("2025")) == []


def test_duplicate_external_id(income):
    income.add("2026-11-09", "100", external_id="tx1")
    with pytest.raises(DuplicateIncomeError):
        income.add("2026-11-10", "100", external_id="tx1")


def test_manual_rate_when_api_fails(income, fake_rates):
    fake_rates.fail = True
    from app.integrations.nbu import NbuError
    with pytest.raises(NbuError):
        income.add("2026-11-09", "100")
    entry, _ = income.add("2026-11-09", "100", manual_rate="41.00")
    assert entry.rate_source == "manual"
    assert entry.uah == Decimal("4100.00")


def test_edit_keeps_history_and_recalculates(income, fake_rates):
    fake_rates.rates[(date(2026, 11, 10), "USD")] = Decimal("40")
    entry, _ = income.add("2026-11-09", "100")
    updated = income.update(entry.id, reason="помилка в даті", credited_date="2026-11-10")
    assert updated.nbu_rate == Decimal("40")
    assert updated.uah == Decimal("4000.00")
    updated = income.update(entry.id, reason="сума", amount="200")
    assert updated.uah == Decimal("8000.00")  # курс збережений, не перезапитується
    hist = income.history(entry.id)
    assert [h["change_type"] for h in hist] == ["create", "update", "update"]
    assert json.loads(hist[1]["old_data"])["credited_date"] == "2026-11-09"
    assert hist[1]["reason"] == "помилка в даті"
    income.delete(entry.id, reason="тест")
    assert income.history(entry.id)[-1]["change_type"] == "delete"
    with pytest.raises(KeyError):
        income.get(entry.id)


def test_obligations_and_payments(income, payments):
    income.add("2026-11-09", "2736")
    obs = {o.tax_type: o for o in payments.recalculate(Period.parse("2026-Q4"))}
    assert obs["single_tax"].calculated == Decimal("6199.86")
    assert obs["military_levy"].calculated == Decimal("1239.97")
    assert obs["esv"].calculated == Decimal("5707.02")
    assert obs["single_tax"].due_date == date(2027, 2, 19)

    ep = obs["single_tax"]
    payments.add_payment(ep.id, "1000", "2026-12-01", status="planned")
    pid = payments.add_payment(ep.id, "6000", "2026-12-02", bank_reference="REF1")
    ob = payments.get_obligation(ep.id)
    assert ob.paid == Decimal("6000.00")
    assert ob.planned == Decimal("1000.00")
    assert ob.remaining == Decimal("199.86")
    payments.set_status(pid, "confirmed")
    assert payments.get_obligation(ep.id).paid == Decimal("6000.00")
    with pytest.raises(PaymentError):
        payments.add_payment(ep.id, "1", "2026-12-02", status="unknown")
    with pytest.raises(PaymentError):
        payments.add_payment(ep.id, "0", "2026-12-02")

    # перерахунок не втрачає платежі
    income.add("2026-12-01", "100")
    ob = {o.tax_type: o for o in payments.recalculate(Period.parse("2026-Q4"))}["single_tax"]
    assert ob.paid == Decimal("6000.00")
    assert ob.calculated == Decimal("6426.46")  # (123997.16 + 4532.06) * 5%


def test_available_for_transfer(income, payments, db):
    income.add("2026-11-09", "2736")
    res = payments.available_for_transfer("200000", fee_reserve="500", as_of=date(2026, 12, 6))
    # 6199.86 + 1239.97 + ЄСВ за Q4 5707.02
    assert res.unpaid_obligations == Decimal("13146.85")
    assert res.available == Decimal("200000.00") - Decimal("13146.85") - Decimal("500.00")
    ep = next(o for o in res.details if o.tax_type == "single_tax")
    payments.add_payment(ep.id, ep.remaining, "2026-12-06")
    # баланс після сплати вже менший — сплачене не віднімається вдруге
    res2 = payments.available_for_transfer(Decimal("200000") - ep.remaining, fee_reserve="500", as_of=date(2026, 12, 6))
    assert res2.available == res.available
    db.set_setting("fee_reserve_uah", "1000")
    assert payments.available_for_transfer("100", as_of=date(2026, 12, 6)).available == Decimal("0.00")


def test_fees_and_sales(payments):
    payments.add_fee("2026-11-10", "conversion", "120.50", external_id="f1")
    with pytest.raises(PaymentError):
        payments.add_fee("2026-11-10", "conversion", "1", external_id="f1")
    assert payments.fees(Period.parse("2026-11"))[0]["amount"] == Decimal("120.50")
    payments.add_sale("2026-11-10", "1000", "45.10", commission="22.55")
    sale = payments.sales()[0]
    assert sale["gross_uah"] == Decimal("45100.00")
    assert sale["net_uah"] == Decimal("45077.45")


def test_accounts_validation_and_payment_details(db, income, payments):
    accounts = AccountService(db)
    with pytest.raises(AccountError):
        accounts.add("single_tax", "Львівська МТГ", "UA000000000000000000000000000", "ГУК", "38008294")
    with pytest.raises(AccountError):
        accounts.add("single_tax", "Львівська МТГ", IBAN_EP, "ГУК", "123")

    income.add("2026-11-09", "2736")
    ep = {o.tax_type: o for o in payments.recalculate(Period.parse("2026-Q4"))}["single_tax"]
    db.set_setting("territorial_key", "Львівська МТГ")
    db.set_setting("rnokpp", "1234567890")
    with pytest.raises(AccountError, match="Немає"):
        payments.payment_details(ep.id)
    acc = accounts.add("single_tax", "Львівська МТГ", IBAN_EP, "ГУК у Львівській обл.", "38008294", "18050400")
    with pytest.raises(AccountError, match="не перевірені"):
        payments.payment_details(ep.id)
    accounts.verify(acc.id)
    d = payments.payment_details(ep.id)
    assert d.iban == IBAN_EP
    assert d.amount == Decimal("6199.86")
    assert d.purpose == "*;101;1234567890;Єдиний податок з фізичних осіб за IV квартал 2026 р.;;;"

    acc2 = accounts.add("single_tax", "Львівська МТГ", IBAN_VZ, "Інший", "38008294", verified=True)
    with pytest.raises(AccountError, match="Неоднозначний"):
        payments.payment_details(ep.id)
    accounts.deactivate(acc2.id)
    assert payments.payment_details(ep.id).iban == IBAN_EP


def test_account_change_detection(db):
    accounts = AccountService(db)
    a, changes = accounts.upsert_from_source("single_tax", "Львівська МТГ", IBAN_EP, "ГУК", "38008294",
                                             "18050400", "xlsx-1")
    assert changes == []
    accounts.verify(a.id)
    a2, changes = accounts.upsert_from_source("single_tax", "Львівська МТГ", IBAN_EP, "ГУК", "38008294",
                                              "18050400", "xlsx-2")
    assert changes == [] and a2.verified_at  # без змін — перевірка зберігається
    a3, changes = accounts.upsert_from_source("single_tax", "Львівська МТГ", IBAN_VZ, "ГУК", "38008294",
                                              "18050400", "xlsx-3")
    assert [c.field for c in changes] == ["iban"]
    assert a3.iban == IBAN_VZ and a3.verified_at is None
    assert accounts.changes(a.id)[0]["old_value"] == IBAN_EP


def test_reminders_and_backup(db, income, tmp_path):
    income.add("2026-11-09", "2736")
    items = upcoming(db, today=date(2027, 2, 1), days=30)
    titles = [r.title for r in items]
    assert any("Подати декларацію" in t for t in titles)
    assert any("Єдиний податок" in t for t in titles)
    esv = next(r for r in items if "ЄСВ" in r.title and "IV квартал" in r.title)
    assert esv.overdue  # 20.01.2027 минуло
    path = backup(db, tmp_path)
    assert path.exists() and path.stat().st_size > 0
