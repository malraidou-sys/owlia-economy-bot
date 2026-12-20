from decimal import Decimal, localcontext
import sqlite3

import pytest

from money import (
    MoneyError,
    add_money,
    format_money,
    money_from_db,
    money_to_db,
    parse_money,
    subtract_money,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1", "1"),
        ("1.25", "1.25"),
        ("1,250.50", "1250.50"),
        ("2K", "2000"),
        ("1.5M", "1500000.0"),
        ("3T", "3000000000000"),
        ("4QI", "4E+15"),
        ("5NO", "5E+30"),
        ("1.25 10^1000", "1.25E+1000"),
    ],
)
def test_parse_money_suffixes_and_exponents(raw, expected):
    assert parse_money(raw) == Decimal(expected)


def test_huge_money_keeps_all_input_digits():
    raw = "123456789012345678901234567890123456789.123456789 10^1000"
    with localcontext() as ctx:
        ctx.prec = 1200
        expected = Decimal("123456789012345678901234567890123456789.123456789") * (Decimal(10) ** 1000)
    assert parse_money(raw) == expected
    assert money_from_db(money_to_db(expected)) == expected


def test_money_storage_is_plain_text_and_exact():
    amount = Decimal("987654321098765432109876543210987654321.123456789")
    encoded = money_to_db(amount)
    assert "E" not in encoded.upper()
    assert money_from_db(encoded) == amount


def test_money_arithmetic_is_exact():
    assert add_money("999999999999999999999999999999", "1") == Decimal(
        "1000000000000000000000000000000"
    )
    assert subtract_money("1NO", "999999999999999999999999999999") == Decimal("1")


def test_money_format_uses_suffixes_without_float_conversion():
    assert format_money("1500000") == "$1.5M"
    assert format_money("2500000000000000000000000000000") == "$2.5NO"
    assert format_money("1 10^1000") == "$1e1000"


@pytest.mark.parametrize("raw", ["", "abc", "NaN", "Infinity", "-1", "1XYZ", "1 10^10001", "1 10^" + "9" * 5000])
def test_invalid_money_is_rejected(raw):
    with pytest.raises(MoneyError):
        parse_money(raw)


def test_float_is_rejected_to_prevent_precision_loss():
    with pytest.raises(MoneyError):
        parse_money(0.1)


def test_zero_policy():
    assert parse_money("0") == Decimal("0")
    with pytest.raises(MoneyError):
        parse_money("0", allow_zero=False)


def test_exact_wallet_keeps_large_values_and_syncs_legacy_deltas(tmp_path, monkeypatch):
    import database

    monkeypatch.setattr(database, "DB_NAME", str(tmp_path / "wallet.sqlite3"))
    database.init_db()

    with database.get_db() as conn:
        conn.execute(
            "INSERT INTO users (user_id, balance, message_count, premium_credits) VALUES (77, 100, 0, 0)"
        )
        wallet, savings = database.get_wallet_balances(conn.cursor(), 77)
        assert wallet == Decimal("100")
        assert savings == Decimal("0")

        huge = parse_money("1 10^1000")
        database.set_wallet_balances(conn.cursor(), 77, wallet=huge)
        assert database.get_wallet_balances(conn.cursor(), 77)[0] == huge

        # Existing legacy code can still apply a small balance delta. The
        # database trigger carries that delta into the exact TEXT wallet.
        conn.execute("UPDATE users SET balance = balance + 1 WHERE user_id = 77")
        updated = database.get_wallet_balances(conn.cursor(), 77)[0]
        assert updated == add_money(huge, "1")

        database.set_wallet_balances(conn.cursor(), 77, wallet="10")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE users SET balance = balance - 11 WHERE user_id = 77")
        assert database.get_wallet_balances(conn.cursor(), 77)[0] == Decimal("10")


def test_wallet_savings_transfer_preserves_exact_total(tmp_path, monkeypatch):
    import database

    monkeypatch.setattr(database, "DB_NAME", str(tmp_path / "savings.sqlite3"))
    database.init_db()
    with database.get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO users (user_id, balance, message_count, premium_credits) VALUES (88, 125.75, 0, 0)"
        )
        wallet, savings = database.get_wallet_balances(cursor, 88)
        moved = parse_money("25.75")
        database.set_wallet_balances(
            cursor,
            88,
            wallet=subtract_money(wallet, moved),
            savings=add_money(savings, moved),
        )
        next_wallet, next_savings = database.get_wallet_balances(cursor, 88)
        assert next_wallet == Decimal("100")
        assert next_savings == Decimal("25.75")
        assert add_money(next_wallet, next_savings) == Decimal("125.75")
