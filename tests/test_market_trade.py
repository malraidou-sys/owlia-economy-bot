import asyncio
import sqlite3
from decimal import Decimal

import pytest

import database


def make_database(tmp_path):
    database.DB_NAME = str(tmp_path / "test.sqlite3")
    database.init_db()
    return database.DB_NAME


def seed_party(conn):
    conn.execute(
        "INSERT INTO parties (party_id, name, treasury, total_shares) VALUES (?, ?, ?, ?)",
        ("demo", "Demo Company", 100.0, 10.0),
    )


def test_sell_order_partial_fill_is_atomic(tmp_path):
    make_database(tmp_path)
    with database.get_db() as conn:
        conn.executemany(
            "INSERT INTO users (user_id, balance, message_count, premium_credits) VALUES (?, ?, 0, 0)",
            [(1, 100.0), (2, 0.0)],
        )
        seed_party(conn)
        conn.execute(
            "INSERT INTO shares (user_id, party_id, shares_owned) VALUES (2, 'demo', 3.0)"
        )
        conn.execute(
            "INSERT INTO market_orders (user_id, party_id, order_type, shares_count, price_per_share) VALUES (2, 'demo', 'SELL', 2.0, 10.0)"
        )
        order_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO market_order_status (order_id, status) VALUES (?, 'OPEN')",
            (order_id,),
        )
        conn.execute(
            "INSERT INTO market_acceptances (order_id, user_id, shares_count, price_per_share, status) VALUES (?, 1, 1.0, 10.0, 'PENDING')",
            (order_id,),
        )
        acceptance_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    with database.get_db() as conn:
        asyncio.run(
            database.execute_trade(
                conn, conn.cursor(), 1, 2, "demo", 1.0, 10.0,
                "SELL", order_id, acceptance_id
            )
        )
        conn.commit()

    with database.get_db() as conn:
        assert conn.execute("SELECT balance FROM users WHERE user_id = 1").fetchone()[0] == 90.0
        assert conn.execute("SELECT balance FROM users WHERE user_id = 2").fetchone()[0] == 10.0
        assert database.get_wallet_balances(conn.cursor(), 1)[0] == Decimal("90")
        assert database.get_wallet_balances(conn.cursor(), 2)[0] == Decimal("10")
        assert conn.execute("SELECT shares_owned FROM shares WHERE user_id = 1 AND party_id = 'demo'").fetchone()[0] == 1.0
        assert conn.execute("SELECT shares_owned FROM shares WHERE user_id = 2 AND party_id = 'demo'").fetchone()[0] == 3.0
        assert conn.execute("SELECT shares_count FROM market_orders WHERE order_id = ?", (order_id,)).fetchone()[0] == 1.0
        assert conn.execute("SELECT status FROM market_acceptances WHERE acceptance_id = ?", (acceptance_id,)).fetchone()[0] == "EXECUTED"
        assert conn.execute("SELECT status FROM market_order_status WHERE order_id = ?", (order_id,)).fetchone()[0] == "PARTIAL"


def test_buy_order_refunds_limit_price_difference(tmp_path):
    make_database(tmp_path)
    with database.get_db() as conn:
        conn.executemany(
            "INSERT INTO users (user_id, balance, message_count, premium_credits) VALUES (?, ?, 0, 0)",
            [(1, 0.0), (2, 0.0)],
        )
        seed_party(conn)
        conn.execute(
            "INSERT INTO shares (user_id, party_id, shares_owned) VALUES (2, 'demo', 2.0)"
        )
        conn.execute(
            "INSERT INTO market_orders (user_id, party_id, order_type, shares_count, price_per_share) VALUES (1, 'demo', 'BUY', 2.0, 10.0)"
        )
        order_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO market_order_status (order_id, status) VALUES (?, 'OPEN')",
            (order_id,),
        )
        conn.execute(
            "INSERT INTO market_acceptances (order_id, user_id, shares_count, price_per_share, status) VALUES (?, 2, 2.0, 8.0, 'PENDING')",
            (order_id,),
        )
        acceptance_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    with database.get_db() as conn:
        asyncio.run(
            database.execute_trade(
                conn, conn.cursor(), 1, 2, "demo", 2.0, 8.0,
                "BUY", order_id, acceptance_id
            )
        )
        conn.commit()

    with database.get_db() as conn:
        assert conn.execute("SELECT balance FROM users WHERE user_id = 1").fetchone()[0] == 4.0
        assert conn.execute("SELECT balance FROM users WHERE user_id = 2").fetchone()[0] == 16.0
        assert database.get_wallet_balances(conn.cursor(), 1)[0] == Decimal("4")
        assert database.get_wallet_balances(conn.cursor(), 2)[0] == Decimal("16")
        assert conn.execute("SELECT shares_owned FROM shares WHERE user_id = 1 AND party_id = 'demo'").fetchone()[0] == 2.0
        assert conn.execute("SELECT shares_owned FROM shares WHERE user_id = 2 AND party_id = 'demo'").fetchone()[0] == 0.0
        assert conn.execute("SELECT COUNT(*) FROM market_orders WHERE order_id = ?", (order_id,)).fetchone()[0] == 0


def test_failed_sell_trade_rolls_back_everything(tmp_path):
    make_database(tmp_path)
    with database.get_db() as conn:
        conn.executemany(
            "INSERT INTO users (user_id, balance, message_count, premium_credits) VALUES (?, ?, 0, 0)",
            [(1, 5.0), (2, 0.0)],
        )
        seed_party(conn)
        conn.execute(
            "INSERT INTO shares (user_id, party_id, shares_owned) VALUES (2, 'demo', 2.0)"
        )
        conn.execute(
            "INSERT INTO market_orders (user_id, party_id, order_type, shares_count, price_per_share) VALUES (2, 'demo', 'SELL', 1.0, 10.0)"
        )
        order_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO market_order_status (order_id, status) VALUES (?, 'OPEN')",
            (order_id,),
        )
        conn.execute(
            "INSERT INTO market_acceptances (order_id, user_id, shares_count, price_per_share, status) VALUES (?, 1, 1.0, 10.0, 'PENDING')",
            (order_id,),
        )
        acceptance_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    with pytest.raises(ValueError, match="Buyer no longer has enough funds"):
        with database.get_db() as conn:
            asyncio.run(
                database.execute_trade(
                    conn, conn.cursor(), 1, 2, "demo", 1.0, 10.0,
                    "SELL", order_id, acceptance_id
                )
            )

    with database.get_db() as conn:
        assert conn.execute("SELECT balance FROM users WHERE user_id = 1").fetchone()[0] == 5.0
        assert conn.execute("SELECT balance FROM users WHERE user_id = 2").fetchone()[0] == 0.0
        assert conn.execute("SELECT shares_owned FROM shares WHERE user_id = 2 AND party_id = 'demo'").fetchone()[0] == 2.0
        assert conn.execute("SELECT status FROM market_acceptances WHERE acceptance_id = ?", (acceptance_id,)).fetchone()[0] == "PENDING"


def test_paycheck_schema_tracks_last_payment_time(tmp_path):
    make_database(tmp_path)
    with database.get_db() as conn:
        columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(company_paychecks)").fetchall()
        }
        assert "last_paid_at" in columns


def test_entity_deletion_removes_foreign_key_dependents(tmp_path):
    make_database(tmp_path)
    with database.get_db() as conn:
        conn.execute(
            "INSERT INTO parties (party_id, name, treasury, total_shares, is_company) VALUES ('demo', 'Demo', 100, 10, 1)"
        )
        conn.execute(
            "INSERT INTO loan_requests (company_id, user_id, amount, duration_hours, status) VALUES ('demo', 1, 20, 24, 'APPROVED')"
        )
        loan_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO loan_payments (request_id, user_id, amount) VALUES (?, 1, 5)",
            (loan_id,),
        )
        conn.execute(
            "INSERT INTO board_elections (company_id, seat_number, status) VALUES ('demo', 1, 'CLOSED')"
        )
        election_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO board_candidates (election_id, user_id) VALUES (?, 2)",
            (election_id,),
        )
        candidate_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO board_votes (election_id, candidate_id, user_id, weight, company_id) VALUES (?, ?, 3, 1, 'demo')",
            (election_id, candidate_id),
        )
        conn.execute(
            "INSERT INTO company_votes (company_id, vote_type) VALUES ('demo', 'delete_company')"
        )
        vote_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO company_ballots (vote_id, user_id, vote_choice, weight) VALUES (?, 3, 'YES', 1)",
            (vote_id,),
        )
        conn.execute(
            "INSERT INTO market_orders (user_id, party_id, order_type, shares_count, price_per_share) VALUES (1, 'demo', 'SELL', 1, 2)"
        )
        order_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO market_order_status (order_id, status) VALUES (?, 'OPEN')",
            (order_id,),
        )
        conn.execute(
            "INSERT INTO market_acceptances (order_id, user_id, shares_count, price_per_share) VALUES (?, 2, 1, 2)",
            (order_id,),
        )
        conn.execute(
            "INSERT INTO counter_offers (order_id, user_id, price) VALUES (?, 3, 2)",
            (order_id,),
        )
        conn.commit()

    with database.get_db() as conn:
        database.delete_entity_data(conn.cursor(), "demo")
        conn.commit()

    with database.get_db() as conn:
        checks = [
            ("parties", "party_id", "demo"),
            ("loan_requests", "company_id", "demo"),
            ("loan_payments", "request_id", loan_id),
            ("board_elections", "company_id", "demo"),
            ("board_candidates", "election_id", election_id),
            ("board_votes", "election_id", election_id),
            ("company_votes", "company_id", "demo"),
            ("company_ballots", "vote_id", vote_id),
            ("market_orders", "party_id", "demo"),
            ("market_order_status", "order_id", order_id),
            ("market_acceptances", "order_id", order_id),
            ("counter_offers", "order_id", order_id),
        ]
        for table, column, value in checks:
            assert conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {column} = ?",
                (value,),
            ).fetchone()[0] == 0


def test_financial_validators_reject_negative_and_non_finite_values():
    from safety import InputValidator

    assert InputValidator.validate_amount(0, allow_zero=True)[0]
    assert not InputValidator.validate_amount(-1, allow_zero=True)[0]
    assert not InputValidator.validate_amount(float("nan"))[0]
    assert not InputValidator.validate_amount(float("inf"))[0]
    assert not InputValidator.validate_shares(float("nan"))[0]


def test_legacy_paycheck_table_is_migrated(tmp_path):
    legacy_path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(legacy_path) as conn:
        conn.execute(
            """
            CREATE TABLE company_paychecks (
                company_id TEXT,
                user_id INTEGER,
                salary REAL DEFAULT 0.0,
                PRIMARY KEY (company_id, user_id)
            )
            """
        )
        conn.execute(
            "INSERT INTO company_paychecks (company_id, user_id, salary) VALUES ('legacy', 42, 25.0)"
        )
        conn.execute(
            "INSERT INTO users (user_id, balance, message_count, premium_credits) VALUES (42, 1234.5, 0, 0)"
        )

    database.DB_NAME = str(legacy_path)
    database.init_db()

    with database.get_db() as conn:
        columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(company_paychecks)").fetchall()
        }
        assert "last_paid_at" in columns
        migrated = conn.execute(
            "SELECT last_paid_at FROM company_paychecks WHERE company_id = 'legacy' AND user_id = 42"
        ).fetchone()
        assert migrated["last_paid_at"] is not None
        wallet = conn.execute(
            "SELECT wallet, savings FROM wallet_accounts WHERE user_id = 42"
        ).fetchone()
        assert wallet["wallet"] == "1234.5"
        assert wallet["savings"] == "0"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
