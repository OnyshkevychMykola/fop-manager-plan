"""Командний рядок FOP Manager. Запуск: python -m app <команда> ..."""
from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

from .integrations import bank_statement, dps_accounts
from .integrations.nbu import NbuError, RateService
from .models import PAYMENT_STATUSES, STATUS_NAMES, TAX_NAMES, TAX_TYPES
from .money import fmt_money, fmt_rate
from .periods import Period
from .services import export, reminders, taxes
from .services.accounts import AccountService
from .services.income import IncomeService
from .services.payments import PaymentService
from .storage import Database, parse_date


def table(headers: list[str], rows: list[list]) -> str:
    rows = [[("" if v is None else str(v)) for v in r] for r in rows]
    widths = [max(len(h), *(len(r[i]) for r in rows)) if rows else len(h) for i, h in enumerate(headers)]
    line = "  ".join(h.ljust(w) for h, w in zip(headers, widths))
    sep = "  ".join("-" * w for w in widths)
    body = ["  ".join(c.ljust(w) for c, w in zip(r, widths)) for r in rows]
    return "\n".join([line, sep, *body])


def period_arg(value: str | None) -> Period | None:
    return Period.parse(value) if value else None


def pct(rate) -> str:
    return fmt_rate((rate * 100).normalize())


def print_calc(calc) -> None:
    print(f"Надходження:            {fmt_money(calc.amount)} {calc.currency}")
    print(f"Курс НБУ:               {fmt_rate(calc.rate)} грн/{calc.currency}")
    print(f"Дохід для обліку:       {fmt_money(calc.uah)} грн")
    print(f"Єдиний податок ({pct(calc.single_tax_rate)}%): {fmt_money(calc.single_tax)} грн")
    print(f"Військовий збір ({pct(calc.military_levy_rate)}%): {fmt_money(calc.military_levy)} грн")
    print(f"Резерв на два податки:  {fmt_money(calc.reserve)} грн")
    if calc.esv_month is not None:
        print(f"ЄСВ за місяць (окремо, не з кожного надходження): {fmt_money(calc.esv_month)} грн")


# ---------------- команди ----------------

def cmd_init(db: Database, args) -> None:
    if args.force:
        db.seed_tax_rules(force=True)
    print(f"БД: {db.path}. Податкових правил: {len(db.tax_rules())} (див. `rules list`)")


def cmd_rate(db: Database, args) -> None:
    rates = RateService(db)
    day = parse_date(args.date)
    if args.manual:
        rate = rates.set_manual(day, args.currency, args.manual)
        print(f"Збережено ручний курс {fmt_rate(rate)} за {day:%d.%m.%Y} (джерело: manual)")
        return
    rate, source = rates.get(day, args.currency, refresh=args.refresh)
    print(f"{args.currency.upper()} {day:%d.%m.%Y}: {fmt_rate(rate)} грн (джерело: {source})")


def cmd_calc(db: Database, args) -> None:
    calc = IncomeService(db).preview(args.date, args.amount, args.currency, manual_rate=args.rate)
    print_calc(calc)


def cmd_income_add(db: Database, args) -> None:
    entry, calc = IncomeService(db).add(
        args.date, args.amount, args.currency, source=args.source, invoice=args.invoice,
        external_id=args.external_id, manual_rate=args.rate,
    )
    print(f"Додано надходження #{entry.id} ({entry.rate_source})")
    print_calc(calc)


def cmd_income_list(db: Database, args) -> None:
    service = IncomeService(db)
    period = period_arg(args.period)
    entries = service.list(period)
    print(table(
        ["#", "Дата", "Сума", "Вал.", "Курс", "Дж.", "Дохід, грн", "Джерело/інвойс"],
        [[e.id, e.credited_date.strftime("%d.%m.%Y"), fmt_money(e.amount), e.currency, fmt_rate(e.nbu_rate),
          e.rate_source, fmt_money(e.uah), " / ".join(x for x in (e.source, e.invoice) if x)] for e in entries],
    ))
    if period:
        t = service.totals(period)
        print(f"\n{period.label}: {t.count} надходжень, дохід {fmt_money(t.uah)} грн; "
              f"ЄП {fmt_money(t.single_tax)} грн, ВЗ {fmt_money(t.military_levy)} грн")


def cmd_income_edit(db: Database, args) -> None:
    entry = IncomeService(db).update(
        args.id, reason=args.reason, manual_rate=args.rate, credited_date=args.date, amount=args.amount,
        currency=args.currency, source=args.source, invoice=args.invoice,
    )
    print(f"Оновлено #{entry.id}: {entry.credited_date:%d.%m.%Y} {fmt_money(entry.amount)} {entry.currency} "
          f"× {fmt_rate(entry.nbu_rate)} = {fmt_money(entry.uah)} грн")


def cmd_income_delete(db: Database, args) -> None:
    IncomeService(db).delete(args.id, reason=args.reason)
    print(f"Видалено #{args.id} (зміну збережено в історії)")


def cmd_income_history(db: Database, args) -> None:
    rows = IncomeService(db).history(args.id)
    print(table(["#", "Запис", "Коли", "Тип", "Причина", "Було", "Стало"],
                [[r["id"], r["income_id"], r["changed_at"], r["change_type"], r["reason"] or "",
                  r["old_data"] or "", r["new_data"] or ""] for r in rows]))


def cmd_income_export(db: Database, args) -> None:
    period = period_arg(args.period)
    entries = IncomeService(db).list(period)
    path = Path(args.output)
    if path.suffix.lower() == ".xlsx":
        export.export_xlsx(db, entries, path, period)
    else:
        export.export_csv(db, entries, path, period)
    print(f"Експортовано {len(entries)} записів у {path}")


def cmd_obligations(db: Database, args) -> None:
    service = PaymentService(db)
    if args.period:
        period = Period.parse(args.period)
        if period.kind == "year":
            quarters = [Period(period.year, "quarter", n) for n in range(1, 5)]
        else:
            quarters = [Period.quarter_of(period.start)]
        obligations = [o for q in quarters for o in service.recalculate(q)]
    else:
        obligations = service.recalculate_all()
    print(table(
        ["#", "Період", "Податок", "Нараховано", "Сплачено", "Заплановано", "Залишок", "Строк"],
        [[o.id, o.period, o.name, fmt_money(o.calculated), fmt_money(o.paid), fmt_money(o.planned),
          fmt_money(o.remaining), o.due_date.strftime("%d.%m.%Y")] for o in obligations],
    ))


def cmd_pay_add(db: Database, args) -> None:
    pid = PaymentService(db).add_payment(args.obligation_id, args.amount, args.date, args.ref, args.status, args.note)
    print(f"Платіж #{pid} записано зі статусом «{STATUS_NAMES[args.status]}»")


def cmd_pay_status(db: Database, args) -> None:
    PaymentService(db).set_status(args.id, args.status, args.ref)
    print(f"Платіж #{args.id}: {STATUS_NAMES[args.status]}")


def cmd_pay_list(db: Database, args) -> None:
    rows = PaymentService(db).payments(args.obligation_id)
    print(table(["#", "Зоб.", "Податок", "Період", "Сума", "Дата", "Статус", "Референс"],
                [[r["id"], r["obligation_id"], TAX_NAMES.get(r["tax_type"]), r["period"], fmt_money(r["amount"]),
                  r["date"], STATUS_NAMES[r["status"]], r["bank_reference"] or ""] for r in rows]))


def cmd_pay_details(db: Database, args) -> None:
    d = PaymentService(db).payment_details(args.obligation_id, args.amount)
    print(f"Податок:          {d.tax_name} за {d.period}")
    print(f"Сума:             {fmt_money(d.amount)} грн (строк: {d.due_date:%d.%m.%Y})")
    print(f"IBAN:             {d.iban}")
    print(f"Отримувач:        {d.recipient}")
    print(f"ЄДРПОУ:           {d.recipient_tin}")
    if d.budget_code:
        print(f"Код бюдж. класиф.: {d.budget_code}")
    print(f"Призначення:      {d.purpose}")
    print(f"Джерело реквізитів: {d.account_source}; перевірено: {d.verified_at}")
    print("\nПлатіж створюйте й підтверджуйте вручну в UKRSIB business. "
          "Позначка «сплачено» тут не є підтвердженням зарахування ДПС.")


def cmd_fee_add(db: Database, args) -> None:
    fid = PaymentService(db).add_fee(args.date, args.type, args.amount, args.external_id, args.note)
    print(f"Комісію #{fid} записано")


def cmd_fee_list(db: Database, args) -> None:
    rows = PaymentService(db).fees(period_arg(args.period))
    print(table(["#", "Дата", "Тип", "Сума, грн", "Примітка"],
                [[r["id"], r["date"], r["fee_type"], fmt_money(r["amount"]), r["note"] or ""] for r in rows]))
    print(f"Разом: {fmt_money(sum((r['amount'] for r in rows), 0))} грн")


def cmd_sale_add(db: Database, args) -> None:
    sid = PaymentService(db).add_sale(args.date, args.amount, args.rate, args.commission, args.currency,
                                      gross_uah=args.gross, note=args.note)
    print(f"Продаж валюти #{sid} записано (не є доходом для оподаткування)")


def cmd_sale_list(db: Database, args) -> None:
    rows = PaymentService(db).sales(period_arg(args.period))
    print(table(["#", "Дата", "Сума", "Вал.", "Курс банку", "Гривні", "Комісія", "Чисті"],
                [[r["id"], r["date"], r["amount"], r["currency"], r["bank_rate"], fmt_money(r["gross_uah"]),
                  fmt_money(r["commission_uah"]), fmt_money(r["net_uah"])] for r in rows]))


def cmd_available(db: Database, args) -> None:
    res = PaymentService(db).available_for_transfer(args.balance, args.fee_reserve)
    print(f"Фактичний залишок гривневого рахунку: {fmt_money(res.balance)} грн")
    for o in res.details:
        print(f"  − {o.name} за {Period.parse(o.period).label}: {fmt_money(o.remaining)} грн (до {o.due_date:%d.%m.%Y})")
    print(f"Несплачені зобов'язання:  {fmt_money(res.unpaid_obligations)} грн")
    print(f"Резерв на комісії:        {fmt_money(res.fee_reserve)} грн")
    print(f"Доступно для переказу:    {fmt_money(res.available)} грн")
    print("Перевірте реальний баланс у банку перед переказом.")


def cmd_accounts_add(db: Database, args) -> None:
    a = AccountService(db).add(args.tax_type, args.territory, args.iban, args.recipient, args.tin,
                               args.budget_code, source=args.source, verified=args.verified)
    print(f"Реквізити #{a.id} збережено ({'перевірені' if a.verified_at else 'НЕ перевірені'})")


def cmd_accounts_list(db: Database, args) -> None:
    rows = AccountService(db).list(args.tax_type, include_inactive=args.all)
    print(table(["#", "Податок", "Територія", "IBAN", "Отримувач", "ЄДРПОУ", "ККДБ", "Джерело", "Перевірено"],
                [[a.id, TAX_NAMES.get(a.tax_type, a.tax_type), a.territorial_key, a.iban, a.recipient,
                  a.recipient_tin, a.budget_code or "", a.source, a.verified_at or "НІ"] for a in rows]))


def cmd_accounts_verify(db: Database, args) -> None:
    a = AccountService(db).verify(args.id)
    print(f"Реквізити #{a.id} позначено як перевірені ({a.verified_at})")


def cmd_accounts_deactivate(db: Database, args) -> None:
    AccountService(db).deactivate(args.id)
    print(f"Реквізити #{args.id} деактивовано")


def cmd_accounts_links(db: Database, args) -> None:
    for url, text in dps_accounts.fetch_xlsx_links(args.page):
        print(f"{text}\n  {url}")


def cmd_accounts_import(db: Database, args) -> None:
    path = Path(args.file) if args.file else None
    if args.url:
        path = dps_accounts.download(args.url, Path(db.path).parent / "dps_accounts.xlsx")
        print(f"Завантажено {args.url} -> {path}")
    if path is None:
        raise SystemExit("Вкажіть --file або --url")
    accounts = dps_accounts.parse_xlsx(path)
    print(f"Знайдено рядків з IBAN: {len(accounts)}")
    territory = args.territory or db.get_setting("territorial_key")
    if not territory:
        print("Вкажіть --territory (назва громади або КАТОТТГ), щоб знайти рахунки")
        return
    service = AccountService(db)
    source = f"ДПС XLSX: {args.url or path.name}"
    for tax_type in ("single_tax", "military_levy"):
        found = dps_accounts.find_accounts(accounts, tax_type, territory)
        if len(found) != 1:
            print(f"{TAX_NAMES[tax_type]}: знайдено {len(found)} варіантів — потрібен ручний вибір:")
            for a in found[:20]:
                print(f"  {a.territory} | {a.katottg} | {a.iban} | {a.recipient} ({a.sheet}:{a.row})")
            continue
        a = found[0]
        key = db.get_setting("territorial_key") or territory
        account, changes = service.upsert_from_source(tax_type, key, a.iban, a.recipient, a.recipient_tin,
                                                      a.budget_code, source)
        if changes:
            print(f"УВАГА! {TAX_NAMES[tax_type]}: реквізити змінились (#{account.id}):")
            for ch in changes:
                print(f"  {ch.field}: {ch.old_value} -> {ch.new_value}")
            print("  Позначку перевірки знято. Звірте з Е-кабінетом: accounts verify", account.id)
        else:
            state = "перевірені" if account.verified_at else "потребують перевірки"
            print(f"{TAX_NAMES[tax_type]}: #{account.id} {account.iban} — без змін, {state}")


def cmd_import(db: Database, args) -> None:
    income = IncomeService(db)
    res = bank_statement.import_statement(args.file, income, PaymentService(db, income), dry_run=args.dry_run)
    print(table(["Рядок", "Дата", "Сума", "Вал.", "Тип", "Пояснення", "Контрагент"],
                [[r.line, r.day, r.amount, r.currency, r.kind, r.reason, r.counterparty[:40]] for r in res.rows]))
    print(f"\nДодано надходжень: {len(res.added_income)}, комісій: {len(res.added_fees)}, "
          f"дублікатів пропущено: {len(res.duplicates)}{' (пробний запуск)' if args.dry_run else ''}")
    for err in res.errors:
        print("ПОМИЛКА:", err)


def cmd_reminders(db: Database, args) -> None:
    items = reminders.upcoming(db, days=args.days)
    if not items:
        print(f"Немає строків у найближчі {args.days} днів")
    for r in items:
        flag = "ПРОСТРОЧЕНО " if r.overdue else ""
        print(f"{r.due:%d.%m.%Y}  {flag}{r.title} {r.amount}")
    print("\nСтроки розраховані без перенесення з вихідних; звіряйте з ПКУ та Е-кабінетом.")


def cmd_backup(db: Database, args) -> None:
    print(f"Резервну копію збережено: {reminders.backup(db, args.dest)}")


def cmd_settings(db: Database, args) -> None:
    if args.key and args.value is not None:
        db.set_setting(args.key, args.value)
        print(f"{args.key} = {args.value}")
    elif args.key:
        print(db.get_setting(args.key, ""))
    else:
        for k, v in db.all_settings().items():
            print(f"{k} = {v}")


def cmd_rules_list(db: Database, args) -> None:
    print(table(["#", "Податок", "Діє з", "Діє до", "Ставка", "Фікс. сума", "Примітка"],
                [[r.id, r.tax_type, r.valid_from, r.valid_to or "", r.rate if r.rate is not None else "",
                  r.fixed_amount if r.fixed_amount is not None else "", r.note or ""] for r in db.tax_rules()]))


def cmd_rules_add(db: Database, args) -> None:
    rule = taxes.parse_rule_args(args.tax_type, args.valid_from, args.valid_to, args.rate, args.fixed, args.note)
    db.add_tax_rule(rule)
    print("Правило збережено")


# ---------------- парсер ----------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="fop", description="FOP Manager: облік доходів і податків ФОП 3 групи")
    p.add_argument("--db", help="Шлях до SQLite БД (за замовчуванням data/fop.db або FOP_DB)")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("init", help="Створити БД і завантажити правила з config/tax_rules.json")
    s.add_argument("--force", action="store_true", help="Перезаписати правила з конфігурації")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("rate", help="Курс НБУ на дату")
    s.add_argument("date")
    s.add_argument("--currency", default="USD")
    s.add_argument("--refresh", action="store_true", help="Оновити з API навіть якщо є в кеші")
    s.add_argument("--manual", help="Зберегти курс вручну (якщо API недоступний)")
    s.set_defaults(func=cmd_rate)

    s = sub.add_parser("calc", help="Розрахунок без збереження")
    s.add_argument("amount")
    s.add_argument("date")
    s.add_argument("--currency", default="USD")
    s.add_argument("--rate", help="Курс вручну")
    s.set_defaults(func=cmd_calc)

    inc = sub.add_parser("income", help="Книга обліку доходів").add_subparsers(dest="action", required=True)
    s = inc.add_parser("add", help="Додати надходження")
    s.add_argument("amount")
    s.add_argument("date", help="Дата фактичного зарахування (YYYY-MM-DD або ДД.ММ.РРРР)")
    s.add_argument("--currency", default="USD")
    s.add_argument("--source", help="Джерело / клієнт")
    s.add_argument("--invoice")
    s.add_argument("--external-id", help="ID банківської транзакції")
    s.add_argument("--rate", help="Курс вручну (позначається як manual)")
    s.set_defaults(func=cmd_income_add)
    s = inc.add_parser("list", help="Перелік надходжень")
    s.add_argument("--period", help="2026, 2026-Q1 або 2026-03")
    s.set_defaults(func=cmd_income_list)
    s = inc.add_parser("edit", help="Редагувати надходження (зміни фіксуються)")
    s.add_argument("id", type=int)
    s.add_argument("--date")
    s.add_argument("--amount")
    s.add_argument("--currency")
    s.add_argument("--source")
    s.add_argument("--invoice")
    s.add_argument("--rate")
    s.add_argument("--reason", required=True, help="Причина зміни")
    s.set_defaults(func=cmd_income_edit)
    s = inc.add_parser("delete")
    s.add_argument("id", type=int)
    s.add_argument("--reason", required=True)
    s.set_defaults(func=cmd_income_delete)
    s = inc.add_parser("history", help="Історія змін")
    s.add_argument("id", type=int, nargs="?")
    s.set_defaults(func=cmd_income_history)
    s = inc.add_parser("export", help="Експорт у CSV/XLSX")
    s.add_argument("output", help="Файл .csv або .xlsx")
    s.add_argument("--period")
    s.set_defaults(func=cmd_income_export)

    s = sub.add_parser("obligations", help="Податкові зобов'язання (перерахунок)")
    s.add_argument("--period", help="2026-Q1 або 2026; без параметра — усі квартали")
    s.set_defaults(func=cmd_obligations)

    pay = sub.add_parser("pay", help="Платежі податків").add_subparsers(dest="action", required=True)
    s = pay.add_parser("add", help="Записати платіж")
    s.add_argument("obligation_id", type=int)
    s.add_argument("amount")
    s.add_argument("date")
    s.add_argument("--ref", help="Номер/референс платежу в банку")
    s.add_argument("--status", default="paid", choices=PAYMENT_STATUSES)
    s.add_argument("--note")
    s.set_defaults(func=cmd_pay_add)
    s = pay.add_parser("status", help="Змінити статус платежу")
    s.add_argument("id", type=int)
    s.add_argument("status", choices=PAYMENT_STATUSES)
    s.add_argument("--ref")
    s.set_defaults(func=cmd_pay_status)
    s = pay.add_parser("list")
    s.add_argument("--obligation-id", type=int)
    s.set_defaults(func=cmd_pay_list)
    s = pay.add_parser("details", help="Дані для платіжки")
    s.add_argument("obligation_id", type=int)
    s.add_argument("--amount")
    s.set_defaults(func=cmd_pay_details)

    fee = sub.add_parser("fee", help="Банківські комісії").add_subparsers(dest="action", required=True)
    s = fee.add_parser("add")
    s.add_argument("amount")
    s.add_argument("date")
    s.add_argument("--type", default="bank", help="bank, conversion, transfer, service ...")
    s.add_argument("--external-id")
    s.add_argument("--note")
    s.set_defaults(func=cmd_fee_add)
    s = fee.add_parser("list")
    s.add_argument("--period")
    s.set_defaults(func=cmd_fee_list)

    sale = sub.add_parser("sale", help="Продаж валюти (не дохід)").add_subparsers(dest="action", required=True)
    s = sale.add_parser("add")
    s.add_argument("amount")
    s.add_argument("date")
    s.add_argument("--rate", required=True, help="Фактичний курс банку")
    s.add_argument("--commission", default="0")
    s.add_argument("--gross", help="Отримано гривень (якщо відрізняється від сума × курс)")
    s.add_argument("--currency", default="USD")
    s.add_argument("--note")
    s.set_defaults(func=cmd_sale_add)
    s = sale.add_parser("list")
    s.add_argument("--period")
    s.set_defaults(func=cmd_sale_list)

    s = sub.add_parser("available", help="Скільки можна переказати на особисту картку")
    s.add_argument("balance", help="Фактичний доступний залишок гривневого рахунку")
    s.add_argument("--fee-reserve", help="Резерв на комісії (за замовчуванням налаштування fee_reserve_uah)")
    s.set_defaults(func=cmd_available)

    acc = sub.add_parser("accounts", help="Реквізити для сплати").add_subparsers(dest="action", required=True)
    s = acc.add_parser("add", help="Додати реквізити вручну (з Е-кабінету)")
    s.add_argument("tax_type", choices=TAX_TYPES)
    s.add_argument("iban")
    s.add_argument("--recipient", required=True)
    s.add_argument("--tin", required=True, help="ЄДРПОУ отримувача")
    s.add_argument("--territory", required=True, help="Територіальна прив'язка (громада або КАТОТТГ)")
    s.add_argument("--budget-code")
    s.add_argument("--source", default="Е-кабінет (вручну)")
    s.add_argument("--verified", action="store_true", help="Реквізити звірені з Е-кабінетом")
    s.set_defaults(func=cmd_accounts_add)
    s = acc.add_parser("list")
    s.add_argument("--tax-type", choices=TAX_TYPES)
    s.add_argument("--all", action="store_true")
    s.set_defaults(func=cmd_accounts_list)
    s = acc.add_parser("verify", help="Позначити як звірені з Е-кабінетом")
    s.add_argument("id", type=int)
    s.set_defaults(func=cmd_accounts_verify)
    s = acc.add_parser("deactivate")
    s.add_argument("id", type=int)
    s.set_defaults(func=cmd_accounts_deactivate)
    s = acc.add_parser("links", help="Знайти XLSX на сторінці ДПС")
    s.add_argument("--page", default=dps_accounts.DEFAULT_PAGE)
    s.set_defaults(func=cmd_accounts_links)
    s = acc.add_parser("import-xlsx", help="Імпорт рахунків з XLSX ДПС із перевіркою змін")
    s.add_argument("--file")
    s.add_argument("--url", help="Посилання на XLSX з сайту *.tax.gov.ua (див. accounts links)")
    s.add_argument("--territory", help="Назва громади або КАТОТТГ для пошуку")
    s.set_defaults(func=cmd_accounts_import)

    s = sub.add_parser("import", help="Імпорт банківської виписки CSV/XLSX")
    s.add_argument("file")
    s.add_argument("--dry-run", action="store_true", help="Лише показати, що буде імпортовано")
    s.set_defaults(func=cmd_import)

    s = sub.add_parser("reminders", help="Найближчі строки сплати та звітності")
    s.add_argument("--days", type=int, default=30)
    s.set_defaults(func=cmd_reminders)

    s = sub.add_parser("backup", help="Резервна копія БД")
    s.add_argument("--dest")
    s.set_defaults(func=cmd_backup)

    s = sub.add_parser("settings", help="Налаштування: rnokpp, territorial_key, fee_reserve_uah, start_date ...")
    s.add_argument("key", nargs="?")
    s.add_argument("value", nargs="?")
    s.set_defaults(func=cmd_settings)

    rules = sub.add_parser("rules", help="Податкові правила за періодами").add_subparsers(dest="action", required=True)
    s = rules.add_parser("list")
    s.set_defaults(func=cmd_rules_list)
    s = rules.add_parser("add", help="Додати/оновити правило (напр. пільгу ЄСВ: --fixed 0)")
    s.add_argument("tax_type", choices=TAX_TYPES)
    s.add_argument("valid_from")
    s.add_argument("--valid-to")
    s.add_argument("--rate")
    s.add_argument("--fixed", help="Фіксована сума на місяць (ЄСВ)")
    s.add_argument("--note")
    s.set_defaults(func=cmd_rules_add)
    return p


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    db = Database(args.db)
    try:
        db.seed_tax_rules()
        args.func(db, args)
    except (ValueError, KeyError, LookupError, NbuError, RuntimeError) as exc:
        msg = exc.args[0] if isinstance(exc, KeyError) and exc.args else exc
        print(f"Помилка: {msg}", file=sys.stderr)
        if isinstance(exc, NbuError):
            print("Можна ввести курс вручну: --rate <курс> (буде позначено як manual)", file=sys.stderr)
        return 1
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
