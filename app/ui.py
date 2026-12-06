"""Простий вебінтерфейс на Streamlit. Запуск: streamlit run app/ui.py"""
from __future__ import annotations

import sys
import tempfile
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import streamlit as st  # noqa: E402

from app.integrations import bank_statement, dps_accounts  # noqa: E402
from app.models import PAYMENT_STATUSES, STATUS_NAMES, TAX_NAMES, TAX_TYPES  # noqa: E402
from app.money import fmt_money, fmt_rate  # noqa: E402
from app.periods import Period  # noqa: E402
from app.services import export, reminders, taxes  # noqa: E402
from app.services.accounts import AccountService  # noqa: E402
from app.services.income import IncomeService  # noqa: E402
from app.services.payments import PaymentService  # noqa: E402
from app.storage import Database  # noqa: E402

st.set_page_config(page_title="FOP Manager", layout="wide")


def get_db() -> Database:
    # sqlite-з'єднання не можна ділити між потоками Streamlit, тому — нове на кожен запуск скрипта
    db = Database()
    db.seed_tax_rules()
    return db


db = get_db()
income = IncomeService(db)
payments = PaymentService(db, income)
accounts = AccountService(db)


def current_quarter() -> str:
    return Period.quarter_of(date.today()).key


def show_error(exc: Exception) -> None:
    st.error(str(exc.args[0]) if isinstance(exc, KeyError) and exc.args else str(exc))


page = st.sidebar.radio("Розділ", [
    "Нове надходження", "Книга доходів", "Зобов'язання і платежі", "Реквізити", "Доступний залишок",
    "Комісії та продаж валюти", "Імпорт виписки", "Нагадування", "Налаштування",
])
st.sidebar.caption("Застосунок готує інформацію; платежі та продаж валюти виконуються вручну в банку.")

# ---------------------------------------------------------------------------
if page == "Нове надходження":
    st.header("Валютне надходження")
    with st.form("income"):
        c1, c2, c3 = st.columns(3)
        credited = c1.date_input("Дата фактичного зарахування", value=date.today(), format="DD.MM.YYYY")
        amount = c2.text_input("Сума", value="")
        currency = c3.selectbox("Валюта", ["USD", "EUR", "GBP", "PLN"])
        c4, c5, c6 = st.columns(3)
        source = c4.text_input("Джерело / клієнт")
        invoice = c5.text_input("Інвойс")
        external_id = c6.text_input("ID банківської транзакції")
        manual_rate = st.text_input("Курс вручну (лише якщо API НБУ недоступний)")
        col_a, col_b = st.columns(2)
        preview = col_a.form_submit_button("Розрахувати")
        save = col_b.form_submit_button("Зберегти в книгу", type="primary")
    if (preview or save) and amount:
        try:
            if save:
                entry, calc = income.add(credited, amount, currency, source, invoice, external_id or None,
                                         manual_rate or None)
                st.success(f"Збережено надходження #{entry.id} (курс: {entry.rate_source})")
            else:
                calc = income.preview(credited, amount, currency, manual_rate or None)
            m = st.columns(4)
            m[0].metric("Курс НБУ", f"{fmt_rate(calc.rate)} грн")
            m[1].metric("Дохід, грн", fmt_money(calc.uah))
            m[2].metric("Єдиний податок", fmt_money(calc.single_tax))
            m[3].metric("Військовий збір", fmt_money(calc.military_levy))
            st.info(f"Резерв на ЄП + ВЗ: **{fmt_money(calc.reserve)} грн**. "
                    f"ЄСВ за місяць (окремо): {fmt_money(calc.esv_month or 0)} грн.")
        except Exception as exc:  # noqa: BLE001
            show_error(exc)
            st.caption("Якщо API НБУ недоступний — введіть курс вручну, його буде позначено як manual.")

# ---------------------------------------------------------------------------
elif page == "Книга доходів":
    st.header("Книга обліку доходів")
    period_text = st.text_input("Період (2026, 2026-Q1, 2026-03)", value=str(date.today().year))
    try:
        period = Period.parse(period_text)
        entries = income.list(period)
        totals = income.totals(period)
        st.dataframe([{
            "#": e.id, "Дата": e.credited_date.strftime("%d.%m.%Y"), "Сума": str(e.amount), "Валюта": e.currency,
            "Курс НБУ": str(e.nbu_rate), "Джерело курсу": e.rate_source, "Дохід, грн": str(e.uah),
            "Джерело": e.source or "", "Інвойс": e.invoice or "", "ID": e.external_id or "",
        } for e in entries], use_container_width=True, hide_index=True)
        c = st.columns(4)
        c[0].metric("Надходжень", totals.count)
        c[1].metric("Дохід, грн", fmt_money(totals.uah))
        c[2].metric("ЄП", fmt_money(totals.single_tax))
        c[3].metric("ВЗ", fmt_money(totals.military_levy))

        tmp = Path(tempfile.gettempdir())
        csv_path = export.export_csv(db, entries, tmp / f"income-{period.key}.csv", period)
        st.download_button("Експорт CSV", csv_path.read_bytes(), csv_path.name, "text/csv")
        try:
            xlsx_path = export.export_xlsx(db, entries, tmp / f"income-{period.key}.xlsx", period)
            st.download_button("Експорт XLSX", xlsx_path.read_bytes(), xlsx_path.name)
        except RuntimeError as exc:
            st.caption(str(exc))

        if entries:
            st.subheader("Редагування")
            ids = [e.id for e in entries]
            selected = st.selectbox("Запис", ids)
            e = income.get(selected)
            with st.form("edit"):
                c1, c2, c3 = st.columns(3)
                new_date = c1.date_input("Дата", value=e.credited_date, format="DD.MM.YYYY")
                new_amount = c2.text_input("Сума", value=str(e.amount))
                new_source = c3.text_input("Джерело", value=e.source or "")
                reason = st.text_input("Причина зміни (обов'язково)")
                c4, c5 = st.columns(2)
                do_edit = c4.form_submit_button("Зберегти зміни")
                do_delete = c5.form_submit_button("Видалити запис")
            if (do_edit or do_delete) and not reason:
                st.warning("Вкажіть причину зміни")
            elif do_edit:
                try:
                    income.update(selected, reason=reason, credited_date=new_date, amount=new_amount,
                                  source=new_source)
                    st.success("Збережено")
                    st.rerun()
                except Exception as exc:  # noqa: BLE001
                    show_error(exc)
            elif do_delete:
                income.delete(selected, reason=reason)
                st.rerun()
            with st.expander("Історія змін"):
                st.dataframe(income.history(selected), use_container_width=True, hide_index=True)
    except Exception as exc:  # noqa: BLE001
        show_error(exc)

# ---------------------------------------------------------------------------
elif page == "Зобов'язання і платежі":
    st.header("Податкові зобов'язання")
    q_text = st.text_input("Квартал", value=current_quarter())
    try:
        quarter = Period.parse(q_text)
        obligations = payments.recalculate(quarter)
        st.caption(f"{quarter.label}; декларація до {taxes.declaration_due(quarter):%d.%m.%Y}")
        st.dataframe([{
            "#": o.id, "Податок": o.name, "Нараховано": str(o.calculated), "Сплачено": str(o.paid),
            "Заплановано": str(o.planned), "Залишок": str(o.remaining), "Строк": o.due_date.strftime("%d.%m.%Y"),
        } for o in obligations], use_container_width=True, hide_index=True)

        options = {f"#{o.id} {o.name} ({fmt_money(o.remaining)} грн)": o for o in obligations}
        choice = options[st.selectbox("Зобов'язання", list(options))]

        st.subheader("Дані для платіжки")
        try:
            d = payments.payment_details(choice.id)
            st.code(
                f"Сума: {d.amount}\nIBAN: {d.iban}\nОтримувач: {d.recipient}\nЄДРПОУ: {d.recipient_tin}\n"
                f"Призначення: {d.purpose}", language=None,
            )
            st.caption(f"Джерело реквізитів: {d.account_source}; перевірено {d.verified_at}. "
                       "Платіж створюйте й підтверджуйте вручну в UKRSIB business.")
        except Exception as exc:  # noqa: BLE001
            show_error(exc)

        with st.form("payment"):
            c1, c2, c3, c4 = st.columns(4)
            amount = c1.text_input("Сума", value=str(choice.remaining))
            pay_date = c2.date_input("Дата", value=date.today(), format="DD.MM.YYYY")
            ref = c3.text_input("Референс платежу")
            status = c4.selectbox("Статус", PAYMENT_STATUSES, format_func=STATUS_NAMES.get, index=1)
            if st.form_submit_button("Записати платіж"):
                try:
                    payments.add_payment(choice.id, amount, pay_date, ref or None, status)
                    st.rerun()
                except Exception as exc:  # noqa: BLE001
                    show_error(exc)

        st.subheader("Платежі")
        rows = payments.payments()
        st.dataframe([{
            "#": r["id"], "Податок": TAX_NAMES[r["tax_type"]], "Період": r["period"], "Сума": str(r["amount"]),
            "Дата": r["date"], "Статус": STATUS_NAMES[r["status"]], "Референс": r["bank_reference"] or "",
        } for r in rows], use_container_width=True, hide_index=True)
        if rows:
            c1, c2, c3 = st.columns(3)
            pid = c1.selectbox("Платіж", [r["id"] for r in rows])
            new_status = c2.selectbox("Новий статус", PAYMENT_STATUSES, format_func=STATUS_NAMES.get)
            if c3.button("Змінити статус"):
                payments.set_status(pid, new_status)
                st.rerun()
        st.caption("Позначка «сплачено» не є підтвердженням зарахування — звіряйте з Е-кабінетом.")
    except Exception as exc:  # noqa: BLE001
        show_error(exc)

# ---------------------------------------------------------------------------
elif page == "Реквізити":
    st.header("Реквізити для сплати")
    st.dataframe([{
        "#": a.id, "Податок": TAX_NAMES.get(a.tax_type), "Територія": a.territorial_key, "IBAN": a.iban,
        "Отримувач": a.recipient, "ЄДРПОУ": a.recipient_tin, "ККДБ": a.budget_code or "", "Джерело": a.source,
        "Перевірено": a.verified_at or "НІ",
    } for a in accounts.list()], use_container_width=True, hide_index=True)

    with st.form("account"):
        st.subheader("Додати вручну (з Електронного кабінету)")
        c1, c2 = st.columns(2)
        tax_type = c1.selectbox("Податок", TAX_TYPES, format_func=TAX_NAMES.get)
        territory = c2.text_input("Територіальна прив'язка", value=db.get_setting("territorial_key", ""))
        iban = st.text_input("IBAN")
        c3, c4, c5 = st.columns(3)
        recipient = c3.text_input("Отримувач")
        tin = c4.text_input("ЄДРПОУ отримувача")
        code = c5.text_input("Код бюджетної класифікації")
        verified = st.checkbox("Звірено з Електронним кабінетом")
        if st.form_submit_button("Зберегти"):
            try:
                accounts.add(tax_type, territory, iban, recipient, tin, code or None, "Е-кабінет (вручну)", verified)
                st.rerun()
            except Exception as exc:  # noqa: BLE001
                show_error(exc)

    c1, c2, c3 = st.columns(3)
    acc_id = c1.number_input("ID реквізитів", min_value=1, step=1)
    if c2.button("Позначити як перевірені"):
        try:
            accounts.verify(int(acc_id))
            st.rerun()
        except Exception as exc:  # noqa: BLE001
            show_error(exc)
    if c3.button("Деактивувати"):
        accounts.deactivate(int(acc_id))
        st.rerun()

    st.subheader("Імпорт з XLSX ДПС")
    page_url = st.text_input("Сторінка ДПС", value=dps_accounts.DEFAULT_PAGE)
    if st.button("Знайти XLSX на сторінці"):
        try:
            for url, text in dps_accounts.fetch_xlsx_links(page_url):
                st.write(f"[{text or url}]({url})  \n`{url}`")
        except Exception as exc:  # noqa: BLE001
            show_error(exc)
    upload = st.file_uploader("Або завантажте XLSX вручну", type=["xlsx"])
    query = st.text_input("Громада або КАТОТТГ для пошуку", value=db.get_setting("territorial_key", ""))
    if upload and query:
        tmp = Path(tempfile.gettempdir()) / "dps_upload.xlsx"
        tmp.write_bytes(upload.getvalue())
        try:
            parsed = dps_accounts.parse_xlsx(tmp)
            for tax_type in ("single_tax", "military_levy"):
                found = dps_accounts.find_accounts(parsed, tax_type, query)
                st.markdown(f"**{TAX_NAMES[tax_type]}** — збігів: {len(found)}")
                for i, a in enumerate(found[:20]):
                    st.write(f"{a.territory} | {a.katottg} | `{a.iban}` | {a.recipient}")
                    if st.button("Взяти ці реквізити", key=f"take-{tax_type}-{i}"):
                        acc, changes = accounts.upsert_from_source(
                            tax_type, db.get_setting("territorial_key") or query, a.iban, a.recipient,
                            a.recipient_tin, a.budget_code, f"ДПС XLSX: {upload.name}")
                        if changes:
                            st.warning("Реквізити змінились: " + "; ".join(
                                f"{c.field}: {c.old_value} → {c.new_value}" for c in changes)
                                + ". Позначку перевірки знято.")
                        else:
                            st.success(f"Збережено #{acc.id}. Звірте з Е-кабінетом і позначте як перевірені.")
        except Exception as exc:  # noqa: BLE001
            show_error(exc)
    changes = accounts.changes()
    if changes:
        with st.expander("Журнал змін реквізитів"):
            st.dataframe(changes, use_container_width=True, hide_index=True)

# ---------------------------------------------------------------------------
elif page == "Доступний залишок":
    st.header("Скільки можна переказати на особисту картку")
    c1, c2 = st.columns(2)
    balance = c1.text_input("Фактичний доступний залишок гривневого рахунку")
    fee_reserve = c2.text_input("Резерв на комісії", value=db.get_setting("fee_reserve_uah", "0"))
    if balance:
        try:
            res = payments.available_for_transfer(balance, fee_reserve)
            st.dataframe([{
                "Податок": o.name, "Період": o.period, "Залишок до сплати": str(o.remaining),
                "Строк": o.due_date.strftime("%d.%m.%Y"),
            } for o in res.details], use_container_width=True, hide_index=True)
            m = st.columns(3)
            m[0].metric("Несплачені зобов'язання", fmt_money(res.unpaid_obligations))
            m[1].metric("Резерв на комісії", fmt_money(res.fee_reserve))
            m[2].metric("Доступно для переказу", fmt_money(res.available))
            st.caption("Вже сплачені податки та списані комісії не віднімаються вдруге. "
                       "Перевірте реальний баланс у банку.")
        except Exception as exc:  # noqa: BLE001
            show_error(exc)

# ---------------------------------------------------------------------------
elif page == "Комісії та продаж валюти":
    st.header("Банківські комісії")
    with st.form("fee"):
        c1, c2, c3, c4 = st.columns(4)
        fee_date = c1.date_input("Дата", value=date.today(), format="DD.MM.YYYY")
        fee_type = c2.selectbox("Тип", ["conversion", "service", "transfer", "bank"])
        fee_amount = c3.text_input("Сума, грн")
        fee_note = c4.text_input("Примітка")
        if st.form_submit_button("Додати комісію") and fee_amount:
            try:
                payments.add_fee(fee_date, fee_type, fee_amount, note=fee_note or None)
                st.rerun()
            except Exception as exc:  # noqa: BLE001
                show_error(exc)
    st.dataframe([{**r, "amount": str(r["amount"])} for r in payments.fees()], use_container_width=True,
                 hide_index=True)

    st.header("Продаж валюти (не є доходом)")
    with st.form("sale"):
        c1, c2, c3, c4 = st.columns(4)
        sale_date = c1.date_input("Дата продажу", value=date.today(), format="DD.MM.YYYY")
        sale_amount = c2.text_input("Сума у валюті")
        bank_rate = c3.text_input("Фактичний курс банку")
        commission = c4.text_input("Комісія, грн", value="0")
        if st.form_submit_button("Додати продаж") and sale_amount and bank_rate:
            try:
                payments.add_sale(sale_date, sale_amount, bank_rate, commission)
                st.rerun()
            except Exception as exc:  # noqa: BLE001
                show_error(exc)
    st.dataframe([{k: str(v) for k, v in r.items()} for r in payments.sales()], use_container_width=True,
                 hide_index=True)

# ---------------------------------------------------------------------------
elif page == "Імпорт виписки":
    st.header("Імпорт виписки UKRSIB business (CSV/XLSX)")
    st.caption("Колонки налаштовуються у config/bank_statement.json. Дублікати за ID транзакції пропускаються.")
    upload = st.file_uploader("Файл виписки", type=["csv", "xlsx"])
    if upload:
        tmp = Path(tempfile.gettempdir()) / f"statement{Path(upload.name).suffix}"
        tmp.write_bytes(upload.getvalue())
        try:
            dry = bank_statement.import_statement(tmp, income, payments, dry_run=True)
            st.dataframe([{
                "Рядок": r.line, "Дата": r.day.isoformat(), "Сума": str(r.amount), "Валюта": r.currency,
                "Тип": r.kind, "Пояснення": r.reason, "Контрагент": r.counterparty, "ID": r.external_id,
                "Дублікат": r in dry.duplicates,
            } for r in dry.rows], use_container_width=True, hide_index=True)
            if st.button("Імпортувати", type="primary"):
                res = bank_statement.import_statement(tmp, income, payments)
                st.success(f"Додано надходжень: {len(res.added_income)}, комісій: {len(res.added_fees)}, "
                           f"дублікатів: {len(res.duplicates)}")
                for err in res.errors:
                    st.error(err)
        except Exception as exc:  # noqa: BLE001
            show_error(exc)

# ---------------------------------------------------------------------------
elif page == "Нагадування":
    st.header("Найближчі строки")
    days = st.slider("Горизонт, днів", 7, 120, 45)
    items = reminders.upcoming(db, days=days)
    if not items:
        st.info("Немає строків у вибраному горизонті")
    for r in items:
        text = f"**{r.due:%d.%m.%Y}** — {r.title} {r.amount}"
        (st.error if r.overdue else st.warning)(("ПРОСТРОЧЕНО: " if r.overdue else "") + text)
    st.caption("Строки без перенесення з вихідних; звіряйте з ПКУ та Е-кабінетом.")
    if st.button("Створити резервну копію БД"):
        st.success(f"Збережено: {reminders.backup(db)}")

# ---------------------------------------------------------------------------
elif page == "Налаштування":
    st.header("Налаштування")
    with st.form("settings"):
        rnokpp = st.text_input("РНОКПП (для призначення платежу)", value=db.get_setting("rnokpp", ""))
        territorial = st.text_input("Територіальна прив'язка (громада/КАТОТТГ)",
                                    value=db.get_setting("territorial_key", ""))
        fee_reserve = st.text_input("Резерв на комісії, грн", value=db.get_setting("fee_reserve_uah", "0"))
        start = st.text_input("Початок обліку (YYYY-MM-DD, необов'язково)", value=db.get_setting("start_date", ""))
        if st.form_submit_button("Зберегти"):
            for key, value in (("rnokpp", rnokpp), ("territorial_key", territorial),
                               ("fee_reserve_uah", fee_reserve), ("start_date", start)):
                if value:
                    db.set_setting(key, value.strip())
            st.success("Збережено")

    st.subheader("Податкові правила за періодами")
    st.dataframe([{
        "#": r.id, "Податок": r.tax_type, "Діє з": r.valid_from.isoformat(),
        "Діє до": r.valid_to.isoformat() if r.valid_to else "", "Ставка": str(r.rate or ""),
        "Фікс. сума/міс": str(r.fixed_amount if r.fixed_amount is not None else ""), "Примітка": r.note or "",
    } for r in db.tax_rules()], use_container_width=True, hide_index=True)
    with st.form("rule"):
        c1, c2, c3, c4, c5 = st.columns(5)
        r_type = c1.selectbox("Податок", TAX_TYPES, format_func=TAX_NAMES.get)
        r_from = c2.date_input("Діє з", format="DD.MM.YYYY")
        r_to = c3.text_input("Діє до (YYYY-MM-DD)")
        r_rate = c4.text_input("Ставка (0.05)")
        r_fixed = c5.text_input("Фікс. сума/міс")
        r_note = st.text_input("Примітка (напр. пільга ЄСВ)")
        if st.form_submit_button("Зберегти правило"):
            try:
                db.add_tax_rule(taxes.parse_rule_args(r_type, r_from, r_to or None, r_rate or None,
                                                      r_fixed or None, r_note or None))
                st.rerun()
            except Exception as exc:  # noqa: BLE001
                show_error(exc)
