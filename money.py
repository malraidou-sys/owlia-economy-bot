"""Exact arbitrary-precision money parsing and formatting.

Money values are represented as Decimal in Python and canonical decimal strings
when persisted. Never pass a Money value through float.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, localcontext
import re
from typing import Union

MoneyInput = Union[str, int, Decimal]
_SUFFIXES = {
    "K": Decimal("1e3"),
    "M": Decimal("1e6"),
    "B": Decimal("1e9"),
    "T": Decimal("1e12"),
    "QI": Decimal("1e15"),
    "QA": Decimal("1e18"),
    "SX": Decimal("1e21"),
    "SP": Decimal("1e24"),
    "OC": Decimal("1e27"),
    "NO": Decimal("1e30"),
}
_NUMBER = re.compile(
    r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+))(?:\s*([A-Za-z]+|10\^\d+))?$"
)


class MoneyError(ValueError):
    """Raised when a money value is malformed or outside supported bounds."""


def parse_money(value: MoneyInput, *, allow_zero: bool = True) -> Decimal:
    """Parse a plain amount, named suffix, or 10^N notation exactly."""
    if isinstance(value, bool) or isinstance(value, float):
        raise MoneyError("Use a string, integer, or Decimal; floats are not exact.")
    if isinstance(value, Decimal):
        amount = value
    elif isinstance(value, int):
        amount = Decimal(value)
    elif isinstance(value, str):
        raw = value.strip().replace(",", "").replace("_", "")
        match = _NUMBER.fullmatch(raw)
        if not match:
            raise MoneyError("Invalid money format.")
        try:
            amount = Decimal(match.group(1))
            suffix = (match.group(2) or "").upper()
            if suffix:
                if suffix.startswith("10^"):
                    exponent_text = suffix[3:]
                    if len(exponent_text) > 5:
                        raise MoneyError("Exponent must be between 0 and 10000.")
                    exponent = int(exponent_text)
                    if not 0 <= exponent <= 10000:
                        raise MoneyError("Exponent must be between 0 and 10000.")
                    with localcontext() as ctx:
                        ctx.prec = max(10050, len(amount.as_tuple().digits) + exponent + 8)
                        amount = amount * (Decimal(10) ** exponent)
                elif suffix in _SUFFIXES:
                    with localcontext() as ctx:
                        ctx.prec = max(100, len(amount.as_tuple().digits) + 40)
                        amount = amount * _SUFFIXES[suffix]
                else:
                    raise MoneyError("Unknown money suffix.")
        except (InvalidOperation, OverflowError) as exc:
            raise MoneyError("Invalid money amount.") from exc
    else:
        raise MoneyError("Money must be text, an integer, or Decimal.")

    if not amount.is_finite():
        raise MoneyError("Money must be finite.")
    if amount < 0:
        raise MoneyError("Money cannot be negative.")
    if not allow_zero and amount == 0:
        raise MoneyError("Money must be greater than zero.")
    return amount


def money_to_db(value: MoneyInput) -> str:
    """Return a canonical, non-exponent decimal string for TEXT storage."""
    amount = parse_money(value)
    return format(amount, "f")


def money_from_db(value: object) -> Decimal:
    """Read a canonical decimal string or a legacy SQLite numeric value."""
    if value is None:
        return Decimal("0")
    if isinstance(value, float):
        # Legacy REAL values have already lost precision; preserve their
        # shortest round-trippable decimal representation during migration.
        return Decimal(str(value))
    try:
        amount = Decimal(str(value))
    except InvalidOperation as exc:
        raise MoneyError("Corrupt money value in database.") from exc
    if not amount.is_finite():
        raise MoneyError("Corrupt non-finite money value in database.")
    return amount


def format_money(value: MoneyInput, *, currency: str = "$") -> str:
    """Human-readable compact amount without converting through float."""
    amount = parse_money(value)
    if amount == 0:
        return f"{currency}0"
    for suffix, factor in reversed(tuple(_SUFFIXES.items())):
        if factor <= amount < factor * Decimal(1000):
            with localcontext() as ctx:
                ctx.prec = max(10050, len(amount.as_tuple().digits) + 40)
                scaled = amount / factor
                rendered = format(scaled.quantize(Decimal("0.01")), "f").rstrip("0").rstrip(".")
            return f"{currency}{rendered}{suffix}"
    if amount >= Decimal("1e33"):
        exponent = amount.adjusted()
        with localcontext() as ctx:
            ctx.prec = max(10050, len(amount.as_tuple().digits) + 40)
            mantissa = amount.scaleb(-exponent)
            rendered = format(mantissa.quantize(Decimal("0.01")), "f").rstrip("0").rstrip(".")
        return f"{currency}{rendered}e{exponent}"
    return f"{currency}{format(amount, 'f')}"


def _work_precision(*values: Decimal) -> int:
    return max(
        50,
        max((max(0, value.adjusted()) + len(value.as_tuple().digits) + 16) for value in values),
    )


def add_money(left: MoneyInput, right: MoneyInput) -> Decimal:
    left_value, right_value = parse_money(left), parse_money(right)
    with localcontext() as ctx:
        ctx.prec = _work_precision(left_value, right_value)
        return left_value + right_value


def subtract_money(left: MoneyInput, right: MoneyInput) -> Decimal:
    left_value, right_value = parse_money(left), parse_money(right)
    with localcontext() as ctx:
        ctx.prec = _work_precision(left_value, right_value)
        result = left_value - right_value
    if result < 0:
        raise MoneyError("Insufficient funds.")
    return result


def add_signed_money(left: Decimal, right: Decimal) -> Decimal:
    """Add finite Decimal values, including signed deltas, without rounding."""
    if not left.is_finite() or not right.is_finite():
        raise MoneyError("Money must be finite.")
    with localcontext() as ctx:
        ctx.prec = _work_precision(left, right)
        return left + right


def signed_difference(left: MoneyInput, right: MoneyInput) -> Decimal:
    left_value, right_value = parse_money(left), parse_money(right)
    with localcontext() as ctx:
        ctx.prec = _work_precision(left_value, right_value)
        return left_value - right_value


def divide_money(value: MoneyInput, divisor: int) -> Decimal:
    if isinstance(divisor, bool) or not isinstance(divisor, int) or divisor <= 0:
        raise MoneyError("Divisor must be a positive integer.")
    amount = parse_money(value)
    with localcontext() as ctx:
        ctx.prec = _work_precision(amount) + 8
        return amount / Decimal(divisor)
