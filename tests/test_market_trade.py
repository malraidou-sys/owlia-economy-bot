import asyncio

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
