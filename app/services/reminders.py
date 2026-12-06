"""Нагадування про строки звітності та сплати; резервне копіювання БД."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from ..money import fmt_money
from ..periods import Period
from ..storage import ROOT, Database
from . import taxes
from .payments import PaymentService


@dataclass
class Reminder:
    due: date
    title: str
    amount: str = ""
    overdue: bool = False


def upcoming(db: Database, today: date | None = None, days: int = 30) -> list[Reminder]:
    today = today or date.today()
    horizon = today + timedelta(days=days)
    service = PaymentService(db)
    service.recalculate_all(today)
    items: list[Reminder] = []
    for ob in service.obligations():
        if ob.remaining > 0 and ob.due_date <= horizon:
            items.append(Reminder(
                ob.due_date, f"Сплатити: {ob.name} за {Period.parse(ob.period).label}",
                f"{fmt_money(ob.remaining)} грн", overdue=ob.due_date < today,
            ))
    # декларація за попередній квартал
    prev = Period.quarter_of(today - timedelta(days=95))
    for q in (prev, prev.next()):
        due = taxes.declaration_due(q)
        if q.end < today and today <= due <= horizon:
            items.append(Reminder(due, f"Подати декларацію платника ЄП за {q.label}"))
    return sorted(items, key=lambda r: r.due)


def backup(db: Database, dest_dir: str | Path | None = None) -> Path:
    dest_dir = Path(dest_dir or ROOT / "backups")
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / f"fop-{datetime.now():%Y%m%d-%H%M%S}.db"
    out = sqlite3.connect(target)
    try:
        db.conn.backup(out)
    finally:
        out.close()
    return target
