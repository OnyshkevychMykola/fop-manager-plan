"""SQLite-сховище. Гривні — цілими копійками, курси та валютні суми — десятковими рядками."""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from .money import from_kopecks, to_decimal, to_kopecks
from .models import TaxRule

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = ROOT / "data" / "fop.db"
CONFIG_DIR = ROOT / "config"

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS exchange_rates (
    date       TEXT NOT NULL,
    currency   TEXT NOT NULL,
    rate       TEXT NOT NULL,
    source     TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (date, currency)
);

CREATE TABLE IF NOT EXISTS income_entries (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    credited_date TEXT NOT NULL,
    currency      TEXT NOT NULL,
    amount        TEXT NOT NULL,
    nbu_rate      TEXT NOT NULL,
    rate_date     TEXT NOT NULL,
    rate_source   TEXT NOT NULL,
    uah_kop       INTEGER NOT NULL,
    source        TEXT,
    invoice       TEXT,
    external_id   TEXT UNIQUE,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_income_date ON income_entries(credited_date);

CREATE TABLE IF NOT EXISTS income_history (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    income_id   INTEGER NOT NULL,
    changed_at  TEXT NOT NULL,
    change_type TEXT NOT NULL,
    old_data    TEXT,
    new_data    TEXT,
    reason      TEXT
);

CREATE TABLE IF NOT EXISTS currency_sales (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    date               TEXT NOT NULL,
    currency           TEXT NOT NULL DEFAULT 'USD',
    amount             TEXT NOT NULL,
    bank_rate          TEXT NOT NULL,
    gross_uah_kop      INTEGER NOT NULL,
    commission_uah_kop INTEGER NOT NULL DEFAULT 0,
    external_id        TEXT UNIQUE,
    note               TEXT
);

CREATE TABLE IF NOT EXISTS tax_rules (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    tax_type   TEXT NOT NULL,
    valid_from TEXT NOT NULL,
    valid_to   TEXT,
    rate       TEXT,
    fixed_kop  INTEGER,
    note       TEXT,
    UNIQUE (tax_type, valid_from)
);

CREATE TABLE IF NOT EXISTS tax_obligations (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    tax_type       TEXT NOT NULL,
    period         TEXT NOT NULL,
    calculated_kop INTEGER NOT NULL,
    due_date       TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    UNIQUE (tax_type, period)
);

CREATE TABLE IF NOT EXISTS tax_accounts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    tax_type        TEXT NOT NULL,
    territorial_key TEXT NOT NULL,
    iban            TEXT NOT NULL,
    recipient       TEXT NOT NULL,
    recipient_tin   TEXT NOT NULL,
    budget_code     TEXT,
    source          TEXT NOT NULL,
    verified_at     TEXT,
    active          INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tax_account_changes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id  INTEGER NOT NULL,
    detected_at TEXT NOT NULL,
    field       TEXT NOT NULL,
    old_value   TEXT,
    new_value   TEXT,
    source      TEXT
);

CREATE TABLE IF NOT EXISTS tax_payments (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    obligation_id  INTEGER NOT NULL REFERENCES tax_obligations(id),
    amount_kop     INTEGER NOT NULL,
    date           TEXT NOT NULL,
    bank_reference TEXT,
    status         TEXT NOT NULL,
    note           TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bank_fees (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    date        TEXT NOT NULL,
    fee_type    TEXT NOT NULL,
    amount_kop  INTEGER NOT NULL,
    external_id TEXT UNIQUE,
    note        TEXT
);
"""


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def parse_date(value) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y", "%Y%m%d", "%d.%m.%y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    # "2026-11-09 14:30:00" / "09.11.2026 14:30"
    head = text.split(" ")[0].split("T")[0]
    if head != text:
        return parse_date(head)
    raise ValueError(f"Некоректна дата: {value!r}")


class Database:
    def __init__(self, path: str | os.PathLike | None = None):
        path = path or os.environ.get("FOP_DB") or DEFAULT_DB_PATH
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def transaction(self):
        try:
            yield self.conn
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def query(self, sql: str, params=()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, params).fetchall()

    def query_one(self, sql: str, params=()) -> sqlite3.Row | None:
        return self.conn.execute(sql, params).fetchone()

    # ---------- settings ----------
    def get_setting(self, key: str, default: str | None = None) -> str | None:
        row = self.query_one("SELECT value FROM settings WHERE key = ?", (key,))
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self.transaction() as c:
            c.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )

    def all_settings(self) -> dict[str, str]:
        return {r["key"]: r["value"] for r in self.query("SELECT key, value FROM settings ORDER BY key")}

    # ---------- exchange rates ----------
    def get_rate(self, day: date, currency: str) -> sqlite3.Row | None:
        return self.query_one(
            "SELECT * FROM exchange_rates WHERE date = ? AND currency = ?",
            (day.isoformat(), currency.upper()),
        )

    def save_rate(self, day: date, currency: str, rate: Decimal, source: str) -> None:
        with self.transaction() as c:
            c.execute(
                "INSERT INTO exchange_rates(date, currency, rate, source, fetched_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(date, currency) DO UPDATE SET rate = excluded.rate, "
                "source = excluded.source, fetched_at = excluded.fetched_at",
                (day.isoformat(), currency.upper(), str(rate), source, now_iso()),
            )

    # ---------- tax rules ----------
    def add_tax_rule(self, rule: TaxRule) -> int:
        with self.transaction() as c:
            cur = c.execute(
                "INSERT INTO tax_rules(tax_type, valid_from, valid_to, rate, fixed_kop, note) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(tax_type, valid_from) DO UPDATE SET "
                "valid_to = excluded.valid_to, rate = excluded.rate, fixed_kop = excluded.fixed_kop, "
                "note = excluded.note",
                (
                    rule.tax_type,
                    rule.valid_from.isoformat(),
                    rule.valid_to.isoformat() if rule.valid_to else None,
                    str(rule.rate) if rule.rate is not None else None,
                    to_kopecks(rule.fixed_amount) if rule.fixed_amount is not None else None,
                    rule.note,
                ),
            )
            return cur.lastrowid

    def tax_rules(self, tax_type: str | None = None) -> list[TaxRule]:
        sql = "SELECT * FROM tax_rules"
        params: tuple = ()
        if tax_type:
            sql += " WHERE tax_type = ?"
            params = (tax_type,)
        sql += " ORDER BY tax_type, valid_from"
        return [_row_to_rule(r) for r in self.query(sql, params)]

    def seed_tax_rules(self, config_path: Path | None = None, force: bool = False) -> int:
        """Завантажує правила з config/tax_rules.json, якщо таблиця порожня (або force)."""
        if not force and self.query_one("SELECT 1 FROM tax_rules LIMIT 1"):
            return 0
        data = load_tax_config(config_path)
        count = 0
        for item in data.get("rules", []):
            self.add_tax_rule(
                TaxRule(
                    tax_type=item["tax_type"],
                    valid_from=parse_date(item["valid_from"]),
                    valid_to=parse_date(item["valid_to"]) if item.get("valid_to") else None,
                    rate=to_decimal(item["rate"]) if item.get("rate") is not None else None,
                    fixed_amount=to_decimal(item["fixed_amount"]) if item.get("fixed_amount") is not None else None,
                    note=item.get("note"),
                )
            )
            count += 1
        return count


def _row_to_rule(r: sqlite3.Row) -> TaxRule:
    return TaxRule(
        id=r["id"],
        tax_type=r["tax_type"],
        valid_from=parse_date(r["valid_from"]),
        valid_to=parse_date(r["valid_to"]) if r["valid_to"] else None,
        rate=Decimal(r["rate"]) if r["rate"] is not None else None,
        fixed_amount=from_kopecks(r["fixed_kop"]) if r["fixed_kop"] is not None else None,
        note=r["note"],
    )


def load_tax_config(config_path: Path | None = None) -> dict:
    path = config_path or CONFIG_DIR / "tax_rules.json"
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def row_to_dict(row: sqlite3.Row | None) -> dict | None:
    return dict(row) if row is not None else None
