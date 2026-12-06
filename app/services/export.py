"""Експорт книги обліку доходів у CSV та XLSX."""
from __future__ import annotations

import csv
from pathlib import Path

from ..models import IncomeEntry
from ..money import round_money
from ..periods import Period
from ..storage import Database
from . import taxes

HEADERS = [
    "№", "Дата зарахування", "Валюта", "Сума у валюті", "Курс НБУ", "Дата курсу", "Джерело курсу",
    "Дохід, грн", "Єдиний податок (орієнт.), грн", "Військовий збір (орієнт.), грн", "Джерело / інвойс",
    "ID транзакції",
]


def build_rows(db: Database, entries: list[IncomeEntry]) -> list[list]:
    rules = db.tax_rules()
    rows = []
    for i, e in enumerate(entries, 1):
        rows.append([
            i, e.credited_date.strftime("%d.%m.%Y"), e.currency, e.amount, e.nbu_rate,
            e.rate_date.strftime("%d.%m.%Y"), e.rate_source, e.uah,
            round_money(e.uah * taxes.rate_for(rules, "single_tax", e.credited_date)),
            round_money(e.uah * taxes.rate_for(rules, "military_levy", e.credited_date)),
            " / ".join(x for x in (e.source, e.invoice) if x), e.external_id or "",
        ])
    return rows


def export_csv(db: Database, entries: list[IncomeEntry], path: str | Path, period: Period | None = None) -> Path:
    path = Path(path)
    rows = build_rows(db, entries)
    total = sum((e.uah for e in entries), 0)
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.writer(fh, delimiter=";")
        if period:
            writer.writerow([f"Книга обліку доходів — {period.label}"])
        writer.writerow(HEADERS)
        for row in rows:
            writer.writerow([str(v).replace(".", ",") if not isinstance(v, (int, str)) else v for v in row])
        writer.writerow(["", "Разом", "", "", "", "", "", str(total).replace(".", ",")])
    return path


def export_xlsx(db: Database, entries: list[IncomeEntry], path: str | Path, period: Period | None = None) -> Path:
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font
    except ImportError as exc:  # pragma: no cover - залежить від середовища
        raise RuntimeError("Для XLSX потрібен пакет openpyxl: pip install openpyxl") from exc
    path = Path(path)
    wb = Workbook()
    ws = wb.active
    ws.title = "Книга доходів"
    if period:
        ws.append([f"Книга обліку доходів — {period.label}"])
        ws["A1"].font = Font(bold=True)
    ws.append(HEADERS)
    for cell in ws[ws.max_row]:
        cell.font = Font(bold=True)
    for row in build_rows(db, entries):
        ws.append(row)  # Decimal зберігається як число без float-округлення в рядках
    ws.append(["", "Разом", "", "", "", "", "", sum((e.uah for e in entries), 0)])
    ws[ws.max_row][1].font = Font(bold=True)
    for col, width in zip("ABCDEFGHIJKL", (5, 14, 8, 14, 11, 12, 10, 16, 16, 16, 28, 26)):
        ws.column_dimensions[col].width = width
    wb.save(path)
    return path
