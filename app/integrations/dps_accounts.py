"""Публічні бюджетні рахунки ДПС: пошук XLSX на офіційній сторінці, парсинг, пошук рахунку.

URL конкретного XLSX не зашито: посилання береться зі сторінки ДПС під час завантаження.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin

import requests

from ..services.accounts import AccountError, validate_iban

DEFAULT_PAGE = "https://lv.tax.gov.ua/rahunki-dlya-splati-platejiv"

# Коди класифікації доходів бюджету (перевіряйте актуальність)
BUDGET_CODES = {
    "single_tax": ["18050400"],   # Єдиний податок з фізичних осіб
    "military_levy": ["11011000"],  # Військовий збір
}

# Порядок важливий: специфічніші поля зіставляються першими, щоб не перехопити чужу колонку
HEADER_ALIASES = {
    "katottg": ["катоттг", "кодифікатор"],
    "recipient_tin": ["код отримувача", "єдрпоу"],
    "iban": ["iban", "номер рахунку", "рахунок"],
    "budget_code": ["код класифікації", "код бюджетної", "ккдб", "класифікації доходів"],
    "budget_name": ["найменування коду", "назва платежу", "найменування платежу", "найменування податку"],
    "territory": ["найменування ато", "територіальн", "громад", "найменування бюджету", "найменування адміністративно"],
    "recipient": ["найменування отримувача", "отримувач"],
}


class DpsParseError(ValueError):
    pass


@dataclass
class BudgetAccount:
    territory: str
    budget_code: str
    budget_name: str
    recipient: str
    recipient_tin: str
    iban: str
    katottg: str = ""
    sheet: str = ""
    row: int = 0


class _LinkParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links: list[tuple[str, str]] = []
        self._href: str | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._href = dict(attrs).get("href")
            self._text = []

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._href:
            self.links.append((self._href, " ".join("".join(self._text).split())))
            self._href = None


def find_xlsx_links(html: str, base_url: str) -> list[tuple[str, str]]:
    parser = _LinkParser()
    parser.feed(html)
    return [
        (urljoin(base_url, href), text)
        for href, text in parser.links
        if re.search(r"\.xlsx?(\?|$)", href, re.IGNORECASE)
    ]


def fetch_xlsx_links(page_url: str = DEFAULT_PAGE, session=None) -> list[tuple[str, str]]:
    http = session or requests
    resp = http.get(page_url, timeout=20)
    resp.raise_for_status()
    return find_xlsx_links(resp.text, page_url)


def download(url: str, dest: str | Path, session=None) -> Path:
    if not url.lower().startswith("https://") or ".tax.gov.ua" not in url.lower():
        raise ValueError("Завантаження дозволене лише з офіційних сайтів *.tax.gov.ua через HTTPS")
    http = session or requests
    resp = http.get(url, timeout=60)
    resp.raise_for_status()
    dest = Path(dest)
    dest.write_bytes(resp.content)
    return dest


def _clean(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return " ".join(str(value).split())


def _match_header(row: list) -> dict[str, int] | None:
    cells = [_clean(c).lower() for c in row]
    found: dict[str, int] = {}
    for fld, aliases in HEADER_ALIASES.items():
        for alias in aliases:
            hit = next((i for i, c in enumerate(cells) if c and alias in c and i not in found.values()), None)
            if hit is not None:
                found[fld] = hit
                break
    return found if {"iban", "budget_code"} <= found.keys() else None


def parse_rows(rows: list[list], sheet: str = "") -> list[BudgetAccount]:
    header = None
    header_idx = -1
    for idx, row in enumerate(rows[:40]):
        header = _match_header(row)
        if header:
            header_idx = idx
            break
    if not header:
        return []
    out: list[BudgetAccount] = []
    last_territory = ""
    for idx, row in enumerate(rows[header_idx + 1:], start=header_idx + 2):
        def get(fld):
            i = header.get(fld)
            return _clean(row[i]) if i is not None and i < len(row) else ""

        iban = re.sub(r"\s+", "", get("iban")).upper()
        if not iban.startswith("UA"):
            continue
        try:
            iban = validate_iban(iban)
        except AccountError:
            continue
        territory = get("territory") or last_territory  # об'єднані комірки
        last_territory = territory
        code = re.sub(r"\D", "", get("budget_code"))
        out.append(BudgetAccount(
            territory=territory, budget_code=code, budget_name=get("budget_name"), recipient=get("recipient"),
            recipient_tin=re.sub(r"\D", "", get("recipient_tin")), iban=iban, katottg=get("katottg"),
            sheet=sheet, row=idx,
        ))
    return out


def parse_xlsx(path: str | Path) -> list[BudgetAccount]:
    try:
        from openpyxl import load_workbook
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("Для XLSX потрібен пакет openpyxl: pip install openpyxl") from exc
    wb = load_workbook(path, read_only=True, data_only=True)
    result: list[BudgetAccount] = []
    try:
        for ws in wb.worksheets:
            rows = [list(r) for r in ws.iter_rows(values_only=True)]
            result.extend(parse_rows(rows, ws.title))
    finally:
        wb.close()
    if not result:
        raise DpsParseError("У файлі не знайдено таблиці з колонками IBAN та коду класифікації доходів")
    return result


def find_accounts(accounts: list[BudgetAccount], tax_type: str, territory_query: str) -> list[BudgetAccount]:
    """Шукає рахунки за кодом податку та територією (КАТОТТГ або назва громади).

    Порожній результат або кілька збігів означають, що потрібен ручний вибір.
    """
    codes = BUDGET_CODES.get(tax_type)
    if not codes:
        raise ValueError(f"Для {tax_type} немає коду бюджетної класифікації; ЄСВ додайте вручну з Е-кабінету")
    q = territory_query.strip().lower()
    by_code = [a for a in accounts if a.budget_code in codes]
    exact = [a for a in by_code if q and (a.katottg.lower() == q or a.territory.lower() == q)]
    if exact:
        return exact
    return [a for a in by_code if q and (q in a.territory.lower() or q in a.katottg.lower())]
