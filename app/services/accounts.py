"""Реквізити для сплати податків: збереження, перевірка, пошук, фіксація змін."""
from __future__ import annotations

import re
from dataclasses import dataclass

from ..models import TaxAccount
from ..storage import Database, now_iso


class AccountError(ValueError):
    pass


def normalize_iban(iban: str) -> str:
    return re.sub(r"\s+", "", str(iban)).upper()


def validate_iban(iban: str) -> str:
    """Перевіряє формат українського IBAN (UA + 27 символів) та контрольну суму mod-97."""
    iban = normalize_iban(iban)
    if not re.fullmatch(r"UA\d{27}", iban):
        raise AccountError(f"IBAN {iban!r} не відповідає формату UA + 27 цифр")
    rearranged = iban[4:] + iban[:4]
    numeric = "".join(str(int(ch, 36)) for ch in rearranged)
    if int(numeric) % 97 != 1:
        raise AccountError(f"IBAN {iban} має некоректну контрольну суму")
    return iban


def validate_tin(tin: str) -> str:
    tin = re.sub(r"\D", "", str(tin))
    if len(tin) not in (8, 10):
        raise AccountError(f"Код отримувача {tin!r} має містити 8 цифр (ЄДРПОУ)")
    return tin


def _row(r) -> TaxAccount:
    return TaxAccount(
        id=r["id"], tax_type=r["tax_type"], territorial_key=r["territorial_key"], iban=r["iban"],
        recipient=r["recipient"], recipient_tin=r["recipient_tin"], budget_code=r["budget_code"],
        source=r["source"], verified_at=r["verified_at"], active=bool(r["active"]),
    )


@dataclass
class AccountChange:
    account_id: int
    field: str
    old_value: str | None
    new_value: str | None


class AccountService:
    FIELDS = ("iban", "recipient", "recipient_tin", "budget_code")

    def __init__(self, db: Database):
        self.db = db

    def add(self, tax_type: str, territorial_key: str, iban: str, recipient: str, recipient_tin: str,
            budget_code: str | None = None, source: str = "manual", verified: bool = False) -> TaxAccount:
        iban = validate_iban(iban)
        recipient_tin = validate_tin(recipient_tin)
        if not recipient.strip():
            raise AccountError("Не вказано отримувача")
        ts = now_iso()
        with self.db.transaction() as c:
            cur = c.execute(
                "INSERT INTO tax_accounts(tax_type, territorial_key, iban, recipient, recipient_tin, budget_code, "
                "source, verified_at, active, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,1,?,?)",
                (tax_type, territorial_key.strip(), iban, recipient.strip(), recipient_tin, budget_code or None,
                 source, ts if verified else None, ts, ts),
            )
        return self.get(cur.lastrowid)

    def get(self, account_id: int) -> TaxAccount:
        r = self.db.query_one("SELECT * FROM tax_accounts WHERE id = ?", (account_id,))
        if not r:
            raise KeyError(f"Реквізити #{account_id} не знайдено")
        return _row(r)

    def list(self, tax_type: str | None = None, include_inactive: bool = False) -> list[TaxAccount]:
        sql = "SELECT * FROM tax_accounts WHERE 1=1"
        params: list = []
        if tax_type:
            sql += " AND tax_type = ?"
            params.append(tax_type)
        if not include_inactive:
            sql += " AND active = 1"
        return [_row(r) for r in self.db.query(sql + " ORDER BY tax_type, id", params)]

    def verify(self, account_id: int) -> TaxAccount:
        """Користувач підтвердив, що реквізити збігаються з Електронним кабінетом."""
        self.get(account_id)
        with self.db.transaction() as c:
            c.execute("UPDATE tax_accounts SET verified_at = ?, updated_at = ? WHERE id = ?",
                      (now_iso(), now_iso(), account_id))
        return self.get(account_id)

    def deactivate(self, account_id: int) -> None:
        with self.db.transaction() as c:
            c.execute("UPDATE tax_accounts SET active = 0, updated_at = ? WHERE id = ?", (now_iso(), account_id))

    def for_payment(self, tax_type: str, territorial_key: str | None) -> TaxAccount:
        """Повертає єдиний перевірений рахунок. Неоднозначність або неперевірений IBAN — помилка."""
        candidates = self.list(tax_type)
        if territorial_key:
            candidates = [a for a in candidates if a.territorial_key == territorial_key]
        verified = [a for a in candidates if a.verified_at]
        if not verified:
            if candidates:
                ids = ", ".join(f"#{a.id}" for a in candidates)
                raise AccountError(
                    f"Реквізити для {tax_type} ({territorial_key}) не перевірені: {ids}. "
                    "Звірте їх з Електронним кабінетом і позначте як перевірені."
                )
            raise AccountError(f"Немає збережених реквізитів для {tax_type} ({territorial_key or 'без прив’язки'})")
        if len(verified) > 1:
            ids = ", ".join(f"#{a.id}" for a in verified)
            raise AccountError(f"Неоднозначний вибір реквізитів для {tax_type}: {ids}. Деактивуйте зайві.")
        return verified[0]

    def upsert_from_source(self, tax_type: str, territorial_key: str, iban: str, recipient: str,
                           recipient_tin: str, budget_code: str | None, source: str) -> tuple[TaxAccount, list[AccountChange]]:
        """Додає або оновлює реквізити з зовнішнього джерела (XLSX ДПС).

        Якщо реквізити змінились — фіксує зміни, знімає позначку перевірки й повертає перелік змін.
        """
        iban = validate_iban(iban)
        recipient_tin = validate_tin(recipient_tin)
        existing = [a for a in self.list(tax_type) if a.territorial_key == territorial_key]
        if not existing:
            return self.add(tax_type, territorial_key, iban, recipient, recipient_tin, budget_code, source), []
        account = existing[0]
        new_values = {"iban": iban, "recipient": recipient.strip(), "recipient_tin": recipient_tin,
                      "budget_code": budget_code or None}
        changes = [
            AccountChange(account.id, f, getattr(account, f), v)
            for f, v in new_values.items()
            if (getattr(account, f) or None) != (v or None)
        ]
        if changes:
            ts = now_iso()
            with self.db.transaction() as c:
                for ch in changes:
                    c.execute(
                        "INSERT INTO tax_account_changes(account_id, detected_at, field, old_value, new_value, source) "
                        "VALUES(?,?,?,?,?,?)", (ch.account_id, ts, ch.field, ch.old_value, ch.new_value, source),
                    )
                c.execute(
                    "UPDATE tax_accounts SET iban=?, recipient=?, recipient_tin=?, budget_code=?, source=?, "
                    "verified_at=NULL, updated_at=? WHERE id=?",
                    (iban, new_values["recipient"], recipient_tin, new_values["budget_code"], source, ts, account.id),
                )
        return self.get(account.id), changes

    def changes(self, account_id: int | None = None) -> list[dict]:
        sql = "SELECT * FROM tax_account_changes"
        params: tuple = ()
        if account_id is not None:
            sql += " WHERE account_id = ?"
            params = (account_id,)
        return [dict(r) for r in self.db.query(sql + " ORDER BY id DESC", params)]
