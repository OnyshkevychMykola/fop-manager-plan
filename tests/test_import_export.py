from decimal import Decimal

import pytest

from app.integrations import bank_statement, dps_accounts
from app.periods import Period
from app.services import export
from tests.test_income_payments import IBAN_EP, IBAN_VZ

STATEMENT = """Виписка по рахунку
Дата операції;Номер документа;Контрагент;Призначення платежу;Валюта;Дебет;Кредит
09.11.2026;A-1;ACME Inc;Payment for invoice INV-1;USD;;2736,00
10.11.2026;A-2;UKRSIBBANK;Продаж валюти за дорученням;UAH;;45000,00
10.11.2026;A-3;UKRSIBBANK;Комісія за продаж валюти;UAH;22,55;
11.11.2026;A-4;ФОП;Переказ власних коштів;USD;;100,00
12.11.2026;A-5;Me;Переказ на картку;UAH;10000,00;
Разом;;;;;;
"""


def write_statement(tmp_path, text=STATEMENT, encoding="utf-8"):
    path = tmp_path / "statement.csv"
    path.write_bytes(text.encode(encoding))
    return path


def test_parse_statement_classification(tmp_path):
    rows = bank_statement.parse_statement(write_statement(tmp_path))
    kinds = {r.external_id: r.kind for r in rows}
    assert kinds == {"A-1": "income", "A-2": "skip", "A-3": "fee", "A-4": "excluded", "A-5": "skip"}
    assert rows[0].amount == Decimal("2736.00")
    assert rows[2].amount == Decimal("-22.55")


def test_parse_cp1251(tmp_path):
    rows = bank_statement.parse_statement(write_statement(tmp_path, encoding="cp1251"))
    assert len(rows) == 5


def test_import_is_idempotent(tmp_path, income, payments):
    path = write_statement(tmp_path)
    dry = bank_statement.import_statement(path, income, payments, dry_run=True)
    assert dry.added_income == [] and income.list() == []
    res = bank_statement.import_statement(path, income, payments)
    assert len(res.added_income) == 1 and len(res.added_fees) == 1
    assert income.list()[0].uah == Decimal("123997.16")
    again = bank_statement.import_statement(path, income, payments)
    assert again.added_income == [] and again.added_fees == []
    assert len(again.duplicates) == 2


def test_import_without_id_uses_hash(tmp_path, income):
    text = "Дата;Сума;Валюта;Призначення\n2026-11-09;500.00;USD;invoice 7\n"
    path = write_statement(tmp_path, text)
    first = bank_statement.import_statement(path, income)
    second = bank_statement.import_statement(path, income)
    assert len(first.added_income) == 1 and len(second.duplicates) == 1
    assert income.list()[0].external_id.startswith("h:")


def test_import_reports_rate_errors(tmp_path, income, fake_rates):
    fake_rates.fail = True
    res = bank_statement.import_statement(write_statement(tmp_path), income)
    assert res.added_income == [] and len(res.errors) == 1


def test_csv_export(tmp_path, db, income):
    income.add("2026-11-09", "2736", source="ACME", invoice="INV-1")
    path = export.export_csv(db, income.list(), tmp_path / "book.csv", Period.parse("2026-Q4"))
    content = path.read_text(encoding="utf-8-sig")
    assert "123997,16" in content and "6199,86" in content and "ACME / INV-1" in content


def test_find_xlsx_links():
    html = '<a href="/data/files/rahunki_2026.xlsx">Рахунки 2026</a><a href="/news">Новини</a>' \
           '<a href="https://lv.tax.gov.ua/x/esv.XLSX?v=2"> ЄСВ </a>'
    links = dps_accounts.find_xlsx_links(html, "https://lv.tax.gov.ua/rahunki-dlya-splati-platejiv")
    assert links == [("https://lv.tax.gov.ua/data/files/rahunki_2026.xlsx", "Рахунки 2026"),
                     ("https://lv.tax.gov.ua/x/esv.XLSX?v=2", "ЄСВ")]


def test_download_only_official():
    with pytest.raises(ValueError):
        dps_accounts.download("https://evil.example.com/a.xlsx", "x.xlsx")
    with pytest.raises(ValueError):
        dps_accounts.download("http://lv.tax.gov.ua/a.xlsx", "x.xlsx")


DPS_ROWS = [
    ["Рахунки для сплати платежів"],
    [],
    ["Найменування АТО", "Код за КАТОТТГ", "Отримувач", "Код отримувача (ЄДРПОУ)", "Банк отримувача",
     "Номер рахунку (IBAN)", "Код класифікації доходів бюджету", "Найменування коду класифікації доходів бюджету"],
    ["Львівська МТГ", "UA46060250010015970", "ГУК у Льв.обл/Львівська МТГ/18050400", 38008294.0,
     "Казначейство України", IBAN_EP, "18050400", "Єдиний податок з фізичних осіб"],
    ["", "UA46060250010015970", "ГУК у Льв.обл/Львівська МТГ/11011000", "38008294",
     "Казначейство України", IBAN_VZ, "11011000", "Військовий збір"],
    ["Брюховицька ТГ", "UA46060250020000001", "ГУК у Льв.обл/Брюх./18050400", "38008294",
     "Казначейство України", IBAN_VZ, "18050400", "Єдиний податок з фізичних осіб"],
    ["Сміття", "", "", "", "", "UA123", "", ""],
]


def test_parse_dps_rows_and_find():
    accounts = dps_accounts.parse_rows(DPS_ROWS, "Лист1")
    assert len(accounts) == 3
    assert accounts[0].recipient_tin == "38008294"
    assert accounts[1].territory == "Львівська МТГ"  # успадковано з об'єднаної комірки
    ep = dps_accounts.find_accounts(accounts, "single_tax", "Львівська МТГ")
    assert [a.iban for a in ep] == [IBAN_EP]
    assert [a.iban for a in dps_accounts.find_accounts(accounts, "military_levy", "UA46060250010015970")] == [IBAN_VZ]
    assert len(dps_accounts.find_accounts(accounts, "single_tax", "ТГ")) == 2  # неоднозначно
    with pytest.raises(ValueError):
        dps_accounts.find_accounts(accounts, "esv", "Львівська МТГ")


def test_xlsx_roundtrip(tmp_path, db, income):
    openpyxl = pytest.importorskip("openpyxl")
    wb = openpyxl.Workbook()
    for row in DPS_ROWS:
        wb.active.append(row)
    path = tmp_path / "dps.xlsx"
    wb.save(path)
    assert len(dps_accounts.parse_xlsx(path)) == 3
    income.add("2026-11-09", "2736")
    out = export.export_xlsx(db, income.list(), tmp_path / "book.xlsx")
    assert openpyxl.load_workbook(out).active.max_row == 3
