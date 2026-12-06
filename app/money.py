"""Грошові утиліти: лише Decimal, округлення до копійок, зберігання в копійках."""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

CENT = Decimal("0.01")


class MoneyError(ValueError):
    pass


def to_decimal(value) -> Decimal:
    """Перетворює рядок/int/Decimal на Decimal. float заборонено, щоб не втрачати точність."""
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool) or isinstance(value, float):
        raise MoneyError("Використовуйте Decimal або рядок, а не float")
    if isinstance(value, int):
        return Decimal(value)
    text = str(value).strip().replace(" ", "").replace(" ", "").replace(",", ".")
    if not text:
        raise MoneyError("Порожнє числове значення")
    try:
        result = Decimal(text)
    except InvalidOperation as exc:
        raise MoneyError(f"Некоректне число: {value!r}") from exc
    if not result.is_finite():
        raise MoneyError(f"Некоректне число: {value!r}")
    return result


def round_money(value: Decimal) -> Decimal:
    return to_decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def to_kopecks(value) -> int:
    return int((round_money(to_decimal(value)) * 100).to_integral_value())


def from_kopecks(kopecks: int) -> Decimal:
    return (Decimal(int(kopecks)) / 100).quantize(CENT)


def fmt_money(value: Decimal, places: int = 2) -> str:
    """123997.16 -> '123 997,16'"""
    q = Decimal(1).scaleb(-places)
    text = f"{to_decimal(value).quantize(q, rounding=ROUND_HALF_UP):,.{places}f}"
    return text.replace(",", " ").replace(".", ",")


def fmt_rate(value: Decimal) -> str:
    return str(to_decimal(value)).replace(".", ",")
