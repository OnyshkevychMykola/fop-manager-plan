"""Імпорт банківських виписок CSV/XLSX із захистом від дублювання.

Валютні зарахування (кредит не в UAH) стають кандидатами в дохід. Продаж валюти, перекази між власними
рахунками та повернення не вважаються доходом. Комісії в UAH записуються в bank_fees.
"""
from __future__ import annotations

import csv
import io
import json
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path

from ..money import MoneyError, to_decimal
from ..storage import CONFIG_DIR, parse_date

KIND_INCOME = "income"
KIND_FEE = "fee"
KIND_SALE = "excluded"
KIND_SKIP = "skip"


@dataclass
class StatementRow:
    line: int
    day: date
    amount: Decimal  # >0 — надходження, <0 — списання
    currency: str
    description: str
    counterparty: str
    external_id: str
    kind: str = KIND_SKIP
    reason: str = ""


@dataclass
class ImportResult:
    rows: list[StatementRow] = field(default_factory=list)
    added_income: list[int] = field(default_factory=list)
    added_fees: list[int] = field(default_factory=list)
    duplicates: list[StatementRow] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def load_mapping(path: str | Path | None = None) -> dict:
    with open(path or CONFIG_DIR / "bank_statement.json", encoding="utf-8") as fh:
        return json.load(fh)


def _read_csv(data: bytes) -> list[list[str]]:
    for encoding in ("utf-8-sig", "cp1251"):
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ValueError("Не вдалося визначити кодування CSV")
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=";,\t")
        delimiter = dialect.delimiter
    except csv.Error:
        delimiter = ";"
    return [row for row in csv.reader(io.StringIO(text), delimiter=delimiter)]


def _read_xlsx(path: Path) -> list[list]:
    try:
        from openpyxl import load_workbook
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("Для XLSX потрібен пакет openpyxl: pip install openpyxl") from exc
    wb = load_workbook(path, read_only=True, data_only=True)
    ws = wb.active
    rows = [["" if v is None else v for v in row] for row in ws.iter_rows(values_only=True)]
    wb.close()
    return rows


def read_table(path: str | Path) -> list[list]:
    path = Path(path)
    if path.suffix.lower() in (".xlsx", ".xlsm"):
        return _read_xlsx(path)
    return _read_csv(path.read_bytes())


def _find_header(rows: list[list], columns: dict[str, list[str]]) -> tuple[int, dict[str, int]]:
    for idx, row in enumerate(rows[:50]):
        cells = [str(c).strip().lower() for c in row]
        found: dict[str, int] = {}
        for fld, aliases in columns.items():
            for alias in aliases:  # порядок аліасів = пріоритет
                hit = next((i for i, c in enumerate(cells) if c and alias in c and i not in found.values()), None)
                if hit is not None:
                    found[fld] = hit
                    break
        if "date" in found and ("amount" in found or "credit" in found):
            return idx, found
    raise ValueError("Не знайдено рядок заголовків виписки (потрібні колонки дати та суми/кредиту)")


def _num(value) -> Decimal:
    if value in (None, ""):
        return Decimal("0")
    if isinstance(value, float):
        value = repr(value)
    try:
        return to_decimal(value)
    except MoneyError:
        return Decimal("0")


def parse_statement(path: str | Path, mapping: dict | None = None) -> list[StatementRow]:
    mapping = mapping or load_mapping()
    rows = read_table(path)
    header_idx, cols = _find_header(rows, mapping["columns"])
    default_currency = mapping.get("default_currency", "USD")
    exclude = [k.lower() for k in mapping.get("exclude_income_keywords", [])]
    fee_kw = [k.lower() for k in mapping.get("fee_keywords", [])]

    def cell(row, fld):
        i = cols.get(fld)
        return row[i] if i is not None and i < len(row) else ""

    result = []
    for line, row in enumerate(rows[header_idx + 1:], start=header_idx + 2):
        if not any(str(c).strip() for c in row):
            continue
        try:
            day = parse_date(cell(row, "date"))
        except ValueError:
            continue  # підсумкові або службові рядки
        if "credit" in cols or "debit" in cols:
            amount = _num(cell(row, "credit")) - abs(_num(cell(row, "debit")))
            if amount == 0 and "amount" in cols:
                amount = _num(cell(row, "amount"))
        else:
            amount = _num(cell(row, "amount"))
        if amount == 0:
            continue
        currency = (str(cell(row, "currency")).strip().upper() or default_currency)
        description = str(cell(row, "description")).strip()
        counterparty = str(cell(row, "counterparty")).strip()
        external_id = str(cell(row, "external_id")).strip()
        if not external_id:
            from ..services.income import make_external_id
            external_id = make_external_id(day.isoformat(), amount, currency, counterparty, description)
        item = StatementRow(line, day, amount, currency, description, counterparty, external_id)
        text = f"{description} {counterparty}".lower()
        if any(k in text for k in fee_kw) and amount < 0:
            item.kind, item.reason = KIND_FEE, "комісія банку"
        elif amount > 0 and currency != "UAH":
            hit = next((k for k in exclude if k in text), None)
            if hit:
                item.kind, item.reason = KIND_SALE, f"не дохід: «{hit}»"
            else:
                item.kind, item.reason = KIND_INCOME, "валютне надходження"
        elif amount > 0:
            hit = next((k for k in exclude if k in text), None)
            item.kind = KIND_SKIP
            item.reason = f"гривневе зарахування ({hit})" if hit else "гривневе зарахування — перевірте вручну"
        else:
            item.kind, item.reason = KIND_SKIP, "списання"
        result.append(item)
    return result


def import_statement(path: str | Path, income_service, payment_service=None, mapping: dict | None = None,
                     dry_run: bool = False, source_label: str = "bank statement") -> ImportResult:
    """Імпортує надходження (і комісії, якщо передано payment_service). Дублікати пропускаються."""
    from ..services.income import DuplicateIncomeError

    result = ImportResult(rows=parse_statement(path, mapping))
    for row in result.rows:
        if row.kind == KIND_INCOME:
            if income_service.find_by_external_id(row.external_id):
                result.duplicates.append(row)
                continue
            if dry_run:
                continue
            try:
                entry, _ = income_service.add(
                    row.day, row.amount, row.currency, source=row.counterparty or source_label,
                    external_id=row.external_id,
                )
                result.added_income.append(entry.id)
            except DuplicateIncomeError:
                result.duplicates.append(row)
            except Exception as exc:  # курс недоступний тощо — рядок не імпортується мовчки
                result.errors.append(f"Рядок {row.line} ({row.day}, {row.amount} {row.currency}): {exc}")
        elif row.kind == KIND_FEE and payment_service is not None and row.currency == "UAH":
            exists = payment_service.db.query_one("SELECT 1 FROM bank_fees WHERE external_id = ?", (row.external_id,))
            if exists:
                result.duplicates.append(row)
                continue
            if dry_run:
                continue
            fee_id = payment_service.add_fee(row.day, "bank", abs(row.amount), row.external_id, row.description)
            result.added_fees.append(fee_id)
    return result
