import sqlite3
import datetime
from decimal import Decimal

from money import add_signed_money, money_from_db, money_to_db, parse_money

DB_NAME = "server_economy.db"


def get_db():
    conn = sqlite3.connect(DB_NAME, timeout=30.0)
    conn.row_factory = sqlite3.Row
    sync_state = {"suppressed": False}

    def decimal_add(left, right):
        return format(add_signed_money(money_from_db(left), money_from_db(right)), "f")

    def decimal_delta(old_value, new_value):
        return format(add_signed_money(money_from_db(new_value), -money_from_db(old_value)), "f")

    def wallet_sync_suppressed():
        return int(sync_state["suppressed"])

    def decimal_is_negative(value):
        return int(money_from_db(value) < 0)

    def set_wallet_sync_suppressed(value):
        sync_state["suppressed"] = bool(value)
        return 1

    conn.create_function("decimal_add", 2, decimal_add)
    conn.create_function("decimal_delta", 2, decimal_delta)
    conn.create_function("wallet_sync_suppressed", 0, wallet_sync_suppressed)
    conn.create_function("decimal_is_negative", 1, decimal_is_negative)
    conn.create_function("set_wallet_sync_suppressed", 1, set_wallet_sync_suppressed)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db():
    with get_db() as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        cursor = conn.cursor()

        # Create the base users table before applying column migrations.
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                balance REAL DEFAULT 0,
                message_count INTEGER DEFAULT 0,
                premium_credits INTEGER DEFAULT 0,
                debt REAL DEFAULT 0
            )
            """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS wallet_accounts (
                user_id INTEGER PRIMARY KEY,
                wallet TEXT NOT NULL DEFAULT '0',
                savings TEXT NOT NULL DEFAULT '0',
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        cursor.execute(
            """
            INSERT OR IGNORE INTO wallet_accounts (user_id, wallet, savings)
            SELECT user_id, CAST(balance AS TEXT), '0' FROM users
            """
        )

        cursor.execute(
            """
            CREATE TRIGGER IF NOT EXISTS users_wallet_insert_sync
            AFTER INSERT ON users
            BEGIN
                INSERT OR IGNORE INTO wallet_accounts (user_id, wallet, savings)
                VALUES (NEW.user_id, CAST(NEW.balance AS TEXT), '0');
            END
            """
        )
        cursor.execute(
            """
            CREATE TRIGGER IF NOT EXISTS users_wallet_prevent_overdraft
            BEFORE UPDATE OF balance ON users
            WHEN wallet_sync_suppressed() = 0 AND NEW.balance IS NOT OLD.balance
            BEGIN
                SELECT CASE
                    WHEN decimal_is_negative(
                        decimal_add(
                            COALESCE(
                                (SELECT wallet FROM wallet_accounts WHERE user_id = OLD.user_id),
                                CAST(OLD.balance AS TEXT)
                            ),
                            decimal_delta(OLD.balance, NEW.balance)
                        )
                    )
                    THEN RAISE(ABORT, 'Insufficient exact wallet balance')
                END;
            END
            """
        )
        cursor.execute(
            """
            CREATE TRIGGER IF NOT EXISTS users_wallet_update_sync
            AFTER UPDATE OF balance ON users
            WHEN wallet_sync_suppressed() = 0 AND NEW.balance IS NOT OLD.balance
            BEGIN
                UPDATE wallet_accounts
                SET wallet = decimal_add(wallet, decimal_delta(OLD.balance, NEW.balance)),
                    updated_at = CURRENT_TIMESTAMP
                WHERE user_id = NEW.user_id;
            END
            """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS special_coupons (
                coupon_id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT UNIQUE NOT NULL,
                user_id INTEGER,
                amount REAL DEFAULT 300.00,
                claimed_at TIMESTAMP,
                expires_at TIMESTAMP,
                redeemed_by INTEGER,
                redeemed_at TIMESTAMP
            )
        """
        )

        cursor.execute("PRAGMA table_info(users)")
        u_cols = [col["name"] for col in cursor.fetchall()]
        if "last_daily" not in u_cols:
            cursor.execute("ALTER TABLE users ADD COLUMN last_daily TIMESTAMP")
        if "last_weekly" not in u_cols:
            cursor.execute("ALTER TABLE users ADD COLUMN last_weekly TIMESTAMP")
        if "last_monthly" not in u_cols:
            cursor.execute("ALTER TABLE users ADD COLUMN last_monthly TIMESTAMP")
        if "last_yearly" not in u_cols:
            cursor.execute("ALTER TABLE users ADD COLUMN last_yearly TIMESTAMP")
        if "last_coupon" not in u_cols:
            cursor.execute("ALTER TABLE users ADD COLUMN last_coupon TIMESTAMP")

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS guild_config (
                guild_id INTEGER PRIMARY KEY,
                designated_channels TEXT,
                board_channel_id INTEGER,
                buy_channel_id INTEGER,
                sell_channel_id INTEGER,
                board_msg_id INTEGER,
                buy_msg_id INTEGER,
                sell_msg_id INTEGER,
                paid_channel_id INTEGER,
                bids_channel_id INTEGER,
                loans_channel_id INTEGER,
                loans_msg_id INTEGER,
                audit_channel_id INTEGER
            )
        """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                balance REAL DEFAULT 0,
                message_count INTEGER DEFAULT 0,
                premium_credits INTEGER DEFAULT 0,
                debt REAL DEFAULT 0
            )
        """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS parties (
                party_id TEXT PRIMARY KEY,
                name TEXT,
                treasury REAL DEFAULT 50.0,
                total_shares REAL DEFAULT 20.0,
                total_messages INTEGER DEFAULT 0,
                tax_enabled INTEGER DEFAULT 0,
                tax_percentage REAL DEFAULT 0.0,
                role_id TEXT,
                manager_role_id TEXT,
                is_setup INTEGER DEFAULT 1,
                is_company INTEGER DEFAULT 0,
                structure_type TEXT DEFAULT 'party',
                vote_interval_days INTEGER DEFAULT 7,
                category_id INTEGER DEFAULT 0,
                chat_channel_id INTEGER DEFAULT 0,
                vote_channel_id INTEGER DEFAULT 0,
                creation_pending INTEGER DEFAULT 0,
                initial_invested REAL DEFAULT 0.0,
                max_positions INTEGER DEFAULT 1
            )
        """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS company_investments (
                company_id TEXT,
                user_id INTEGER,
                amount REAL,
                PRIMARY KEY (company_id, user_id)
            )
        """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS company_paychecks (
                company_id TEXT,
                user_id INTEGER,
                salary REAL DEFAULT 0.0,
                last_paid_at TIMESTAMP,
                PRIMARY KEY (company_id, user_id)
            )
        """
        )

        cursor.execute("PRAGMA table_info(company_paychecks)")
        paycheck_columns = [col["name"] for col in cursor.fetchall()]
        if "last_paid_at" not in paycheck_columns:
            cursor.execute("ALTER TABLE company_paychecks ADD COLUMN last_paid_at TIMESTAMP")
            # Existing schedules may have been paid by the old 60-second loop.
            # Start their new six-hour interval at migration time.
            cursor.execute(
                "UPDATE company_paychecks SET last_paid_at = CURRENT_TIMESTAMP WHERE last_paid_at IS NULL"
            )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS company_votes (
                vote_id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_id TEXT,
                vote_type TEXT,
                description TEXT,
                shares_to_create REAL DEFAULT 0,
                sell_price_per_share REAL DEFAULT 0,
                yes_votes REAL DEFAULT 0.0,
                no_votes REAL DEFAULT 0.0,
                status TEXT DEFAULT 'OPEN',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS company_ballots (
                vote_id INTEGER,
                user_id INTEGER,
                vote_choice TEXT,
                weight REAL,
                PRIMARY KEY (vote_id, user_id)
            )
        """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS board_elections (
                election_id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_id TEXT,
                seat_number INTEGER,
                status TEXT DEFAULT 'NOMINATION',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                nomination_end TIMESTAMP,
                voting_end TIMESTAMP
            )
        """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS board_candidates (
                candidate_id INTEGER PRIMARY KEY AUTOINCREMENT,
                election_id INTEGER,
                user_id INTEGER,
                nomination_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(election_id) REFERENCES board_elections(election_id),
                UNIQUE(election_id, user_id)
            )
        """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS board_votes (
                vote_id INTEGER PRIMARY KEY AUTOINCREMENT,
                election_id INTEGER,
                candidate_id INTEGER,
                user_id INTEGER,
                weight REAL,
                company_id TEXT,
                timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(election_id) REFERENCES board_elections(election_id),
                FOREIGN KEY(candidate_id) REFERENCES board_candidates(candidate_id),
                UNIQUE(election_id, user_id)
            )
        """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS board_members (
                company_id TEXT,
                user_id INTEGER,
                seat_number INTEGER,
                elected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (company_id, seat_number)
            )
        """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS stock_history (
                history_id INTEGER PRIMARY KEY AUTOINCREMENT,
                party_id TEXT,
                price REAL,
                timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS loan_requests (
                request_id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_id TEXT,
                user_id INTEGER,
                amount REAL,
                duration_hours INTEGER,
                interest_rate REAL DEFAULT 0.0,
                status TEXT DEFAULT 'PENDING',
                request_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                approved_time TIMESTAMP,
                due_time TIMESTAMP,
                approved_by INTEGER,
                FOREIGN KEY(company_id) REFERENCES parties(party_id)
            )
        """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS loan_payments (
                payment_id INTEGER PRIMARY KEY AUTOINCREMENT,
                request_id INTEGER,
                user_id INTEGER,
                amount REAL,
                payment_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(request_id) REFERENCES loan_requests(request_id)
            )
        """
        )

        # ─── NEW: Market Order Acceptance Queue ──────────────────────────────
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS market_acceptances (
                acceptance_id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                shares_count REAL NOT NULL,
                price_per_share REAL NOT NULL,
                status TEXT DEFAULT 'PENDING',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                executed_at TIMESTAMP,
                FOREIGN KEY(order_id) REFERENCES market_orders(order_id) ON DELETE CASCADE,
                UNIQUE(order_id, user_id)
            )
        """
        )

        # ─── NEW: Market Order Status Table ──────────────────────────────────
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS market_order_status (
                order_id INTEGER PRIMARY KEY,
                status TEXT DEFAULT 'OPEN',
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(order_id) REFERENCES market_orders(order_id) ON DELETE CASCADE
            )
        """
        )

        # Create transaction_log with all columns from the start
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS transaction_log (
                log_id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                transaction_type TEXT,
                amount REAL,
                amount_exact TEXT,
                description TEXT,
                party_id TEXT,
                timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """
        )
        cursor.execute("PRAGMA table_info(transaction_log)")
        transaction_columns = {row["name"] for row in cursor.fetchall()}
        if "amount_exact" not in transaction_columns:
            cursor.execute("ALTER TABLE transaction_log ADD COLUMN amount_exact TEXT")

        # ─── SHOUT SYSTEM TABLES ──────────────────────────────────────────────
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS shout_log (
                shout_id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                guild_id INTEGER,
                message TEXT,
                cost REAL DEFAULT 500.0,
                total_targeted INTEGER DEFAULT 0,
                total_sent INTEGER DEFAULT 0,
                total_failed INTEGER DEFAULT 0,
                status TEXT DEFAULT 'PENDING',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                completed_at TIMESTAMP,
                cooldown_until TIMESTAMP,
                strike_window_end TIMESTAMP,
                strike_reason TEXT,
                struck_by INTEGER,
                include_bots INTEGER DEFAULT 0,
                entity_id TEXT,
                entity_name TEXT,
                is_company_shout INTEGER DEFAULT 0
            )
        """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS shout_messages (
                message_id INTEGER PRIMARY KEY AUTOINCREMENT,
                shout_id INTEGER,
                user_id INTEGER,
                status TEXT DEFAULT 'SENT',
                sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(shout_id) REFERENCES shout_log(shout_id) ON DELETE CASCADE
            )
        """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS shout_blacklist (
                user_id INTEGER PRIMARY KEY,
                opted_out_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                refund_amount REAL DEFAULT 20.0
            )
        """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS shout_cooldowns (
                user_id INTEGER PRIMARY KEY,
                last_shout_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS shout_entity_cooldowns (
                entity_id TEXT PRIMARY KEY,
                last_shout_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """
        )

        # ─── SCHEMA MIGRATION CHECKS ──────────────────────────────────────────

        # Schema Migration Checks - Parties Table
        cursor.execute("PRAGMA table_info(parties)")
        columns = [col["name"] for col in cursor.fetchall()]
        if "role_id" not in columns:
            cursor.execute("ALTER TABLE parties ADD COLUMN role_id TEXT")
        if "manager_role_id" not in columns:
            cursor.execute(
                "ALTER TABLE parties ADD COLUMN manager_role_id TEXT"
            )
        if "is_setup" not in columns:
            cursor.execute(
                "ALTER TABLE parties ADD COLUMN is_setup INTEGER DEFAULT 1"
            )
        if "is_company" not in columns:
            cursor.execute("ALTER TABLE parties ADD COLUMN is_company INTEGER DEFAULT 0")
        if "structure_type" not in columns:
            cursor.execute("ALTER TABLE parties ADD COLUMN structure_type TEXT DEFAULT 'party'")
        if "vote_interval_days" not in columns:
            cursor.execute("ALTER TABLE parties ADD COLUMN vote_interval_days INTEGER DEFAULT 7")
        if "category_id" not in columns:
            cursor.execute("ALTER TABLE parties ADD COLUMN category_id INTEGER DEFAULT 0")
        if "chat_channel_id" not in columns:
            cursor.execute("ALTER TABLE parties ADD COLUMN chat_channel_id INTEGER DEFAULT 0")
        if "vote_channel_id" not in columns:
            cursor.execute("ALTER TABLE parties ADD COLUMN vote_channel_id INTEGER DEFAULT 0")
        if "creation_pending" not in columns:
            cursor.execute("ALTER TABLE parties ADD COLUMN creation_pending INTEGER DEFAULT 0")
        if "initial_invested" not in columns:
            cursor.execute("ALTER TABLE parties ADD COLUMN initial_invested REAL DEFAULT 0.0")
        if "max_positions" not in columns:
            cursor.execute("ALTER TABLE parties ADD COLUMN max_positions INTEGER DEFAULT 1")

        # Schema Migration Checks - Guild Config Table
        cursor.execute("PRAGMA table_info(guild_config)")
        g_cols = [col["name"] for col in cursor.fetchall()]
        if "paid_channel_id" not in g_cols:
            cursor.execute(
                "ALTER TABLE guild_config ADD COLUMN paid_channel_id INTEGER"
            )
        if "bids_channel_id" not in g_cols:
            cursor.execute(
                "ALTER TABLE guild_config ADD COLUMN bids_channel_id INTEGER"
            )
        if "loans_channel_id" not in g_cols:
            cursor.execute(
                "ALTER TABLE guild_config ADD COLUMN loans_channel_id INTEGER"
            )
        if "loans_msg_id" not in g_cols:
            cursor.execute(
                "ALTER TABLE guild_config ADD COLUMN loans_msg_id INTEGER"
            )

        # Schema Migration Checks - Users Table
        cursor.execute("PRAGMA table_info(users)")
        u_cols = [col["name"] for col in cursor.fetchall()]
        if "debt" not in u_cols:
            cursor.execute(
                "ALTER TABLE users ADD COLUMN debt REAL DEFAULT 0"
            )

        # Schema Migration Checks - Board Votes Table (add company_id if missing)
        cursor.execute("PRAGMA table_info(board_votes)")
        bv_cols = [col["name"] for col in cursor.fetchall()]
        if "company_id" not in bv_cols:
            cursor.execute(
                "ALTER TABLE board_votes ADD COLUMN company_id TEXT"
            )

        # Schema Migration Checks - Shout Tables (ensure all columns exist)
        cursor.execute("PRAGMA table_info(shout_log)")
        shout_cols = [col["name"] for col in cursor.fetchall()]
        if "completed_at" not in shout_cols:
            cursor.execute("ALTER TABLE shout_log ADD COLUMN completed_at TIMESTAMP")
        if "cooldown_until" not in shout_cols:
            cursor.execute("ALTER TABLE shout_log ADD COLUMN cooldown_until TIMESTAMP")
        if "entity_id" not in shout_cols:
            cursor.execute("ALTER TABLE shout_log ADD COLUMN entity_id TEXT")
        if "entity_name" not in shout_cols:
            cursor.execute("ALTER TABLE shout_log ADD COLUMN entity_name TEXT")
        if "is_company_shout" not in shout_cols:
            cursor.execute("ALTER TABLE shout_log ADD COLUMN is_company_shout INTEGER DEFAULT 0")

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS party_member_stats (
                user_id INTEGER,
                party_id TEXT,
                messages_sent INTEGER DEFAULT 0,
                PRIMARY KEY (user_id, party_id)
            )
        """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS shares (
                user_id INTEGER,
                party_id TEXT,
                shares_owned REAL DEFAULT 0,
                PRIMARY KEY (user_id, party_id)
            )
        """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS market_orders (
                order_id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                party_id TEXT,
                order_type TEXT,
                shares_count REAL,
                price_per_share REAL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS counter_offers (
                offer_id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER,
                user_id INTEGER,
                price REAL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(order_id) REFERENCES market_orders(order_id) ON DELETE CASCADE
            )
        """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS barred_users (
                user_id INTEGER,
                party_id TEXT,
                PRIMARY KEY (user_id, party_id)
            )
        """
        )

        # Seed initial history points
        cursor.execute("SELECT party_id, treasury, total_shares FROM parties")
        existing_parties = cursor.fetchall()
        now = datetime.datetime.utcnow()
        for p in existing_parties:
            cursor.execute(
                "SELECT COUNT(*) as count FROM stock_history WHERE party_id = ?",
                (p["party_id"],),
            )
            cnt = cursor.fetchone()["count"]
            if cnt == 0:
                price = p["treasury"] / p["total_shares"] if p["total_shares"] > 0 else 0.0
                old_time = now - datetime.timedelta(days=120)
                cursor.execute(
                    "INSERT INTO stock_history (party_id, price, timestamp) VALUES (?, ?, ?)",
                    (p["party_id"], price, old_time.strftime("%Y-%m-%d %H:%M:%S")),
                )
                cursor.execute(
                    "INSERT INTO stock_history (party_id, price, timestamp) VALUES (?, ?, ?)",
                    (p["party_id"], price, now.strftime("%Y-%m-%d %H:%M:%S")),
                )

        conn.commit()


def get_user_managed_parties(member):
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM parties")
        all_parties = cursor.fetchall()

    managed = []
    user_role_ids = {str(r.id) for r in member.roles}

    for p in all_parties:
        if member.guild_permissions.administrator or (
            p["manager_role_id"] and p["manager_role_id"] in user_role_ids
        ):
            managed.append(p)
    return managed


def get_party_share_distribution(party_id: str):
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT total_shares FROM parties WHERE party_id = ?",
            (party_id,),
        )
        party = cursor.fetchone()
        if not party:
            return 0.0, 0.0, 0.0

        total_shares = party["total_shares"]

        cursor.execute(
            "SELECT SUM(shares_owned) AS h_shares FROM shares WHERE party_id = ?",
            (party_id,),
        )
        row = cursor.fetchone()
        human_shares = row["h_shares"] if row and row["h_shares"] else 0.0

        unissued_shares = max(0.0, total_shares - human_shares)
        return total_shares, human_shares, unissued_shares


def get_user_share_weight(user_id: int, company_id: str):
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT shares_owned FROM shares WHERE user_id = ? AND party_id = ?",
            (user_id, company_id)
        )
        row = cursor.fetchone()
        return row["shares_owned"] if row else 0.0


def get_company_board_members(company_id: str):
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT user_id, seat_number FROM board_members WHERE company_id = ? ORDER BY seat_number",
            (company_id,)
        )
        return cursor.fetchall()


def get_company_ceo(company_id: str):
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT user_id FROM board_members WHERE company_id = ? AND seat_number = 0",
            (company_id,)
        )
        return cursor.fetchone()


def is_company_shareholder(user_id: int, company_id: str):
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT shares_owned FROM shares WHERE user_id = ? AND party_id = ? AND shares_owned > 0",
            (user_id, company_id)
        )
        return cursor.fetchone() is not None


def get_user_loans(user_id: int, status: str = None):
    with get_db() as conn:
        cursor = conn.cursor()
        if status:
            cursor.execute(
                """
                SELECT l.*, p.name as company_name
                FROM loan_requests l
                JOIN parties p ON l.company_id = p.party_id
                WHERE l.user_id = ? AND l.status = ?
                ORDER BY l.request_time DESC
                """,
                (user_id, status)
            )
        else:
            cursor.execute(
                """
                SELECT l.*, p.name as company_name
                FROM loan_requests l
                JOIN parties p ON l.company_id = p.party_id
                WHERE l.user_id = ?
                ORDER BY l.request_time DESC
                """,
                (user_id,)
            )
        return cursor.fetchall()


def get_company_loans(company_id: str, status: str = None):
    with get_db() as conn:
        cursor = conn.cursor()
        if status:
            cursor.execute(
                """
                SELECT l.*, p.name as company_name
                FROM loan_requests l
                JOIN parties p ON l.company_id = p.party_id
                WHERE l.company_id = ? AND l.status = ?
                ORDER BY l.request_time DESC
                """,
                (company_id, status)
            )
        else:
            cursor.execute(
                """
                SELECT l.*, p.name as company_name
                FROM loan_requests l
                JOIN parties p ON l.company_id = p.party_id
                WHERE l.company_id = ?
                ORDER BY l.request_time DESC
                """,
                (company_id,)
            )
        return cursor.fetchall()


def get_user_debt(user_id: int):
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT debt FROM users WHERE user_id = ?", (user_id,))
        row = cursor.fetchone()
        return row["debt"] if row else 0.0


def check_user_can_buy(user_id: int) -> bool:
    """Check if user has debt that prevents them from buying."""
    debt = get_user_debt(user_id)
    return debt <= 0.001  # Allow small floating point errors


def get_user_transactions(user_id: int, limit: int = 50, offset: int = 0):
    """Get user's transaction history with pagination."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT log_id, transaction_type, amount, amount_exact, description, party_id, timestamp
            FROM transaction_log 
            WHERE user_id = ? 
            ORDER BY timestamp DESC 
            LIMIT ? OFFSET ?
            """,
            (user_id, limit, offset)
        )
        return cursor.fetchall()


def get_transaction_count(user_id: int) -> int:
    """Get total number of transactions for a user."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT COUNT(*) as total FROM transaction_log WHERE user_id = ?",
            (user_id,)
        )
        row = cursor.fetchone()
        return row["total"] if row else 0


def get_order_acceptances(order_id: int, status: str = None):
    """Get all acceptances for a market order."""
    with get_db() as conn:
        cursor = conn.cursor()
        if status:
            cursor.execute(
                """
                SELECT * FROM market_acceptances 
                WHERE order_id = ? AND status = ?
                ORDER BY created_at ASC
                """,
                (order_id, status)
            )
        else:
            cursor.execute(
                """
                SELECT * FROM market_acceptances 
                WHERE order_id = ?
                ORDER BY created_at ASC
                """,
                (order_id,)
            )
        return cursor.fetchall()


def get_order_acceptance_count(order_id: int, status: str = None) -> int:
    """Get count of acceptances for a market order."""
    with get_db() as conn:
        cursor = conn.cursor()
        if status:
            cursor.execute(
                "SELECT COUNT(*) as count FROM market_acceptances WHERE order_id = ? AND status = ?",
                (order_id, status)
            )
        else:
            cursor.execute(
                "SELECT COUNT(*) as count FROM market_acceptances WHERE order_id = ?",
                (order_id,)
            )
        row = cursor.fetchone()
        return row["count"] if row else 0


def get_total_accepted_shares(order_id: int) -> float:
    """Get total shares accepted for an order."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT COALESCE(SUM(shares_count), 0) as total FROM market_acceptances WHERE order_id = ? AND status = 'ACCEPTED'",
            (order_id,)
        )
        row = cursor.fetchone()
        return row["total"] if row else 0.0


def get_order_remaining_shares(order_id: int) -> float:
    """Get remaining shares available on an order."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT shares_count FROM market_orders WHERE order_id = ?",
            (order_id,)
        )
        order = cursor.fetchone()
        if not order:
            return 0.0
        
        total_accepted = get_total_accepted_shares(order_id)
        return max(0.0, order["shares_count"] - total_accepted)


def delete_entity_data(cursor, entity_id: str):
    """Delete an entity and its dependent records in foreign-key-safe order."""
    cursor.execute(
        "DELETE FROM loan_payments WHERE request_id IN (SELECT request_id FROM loan_requests WHERE company_id = ?)",
        (entity_id,),
    )
    cursor.execute("DELETE FROM loan_requests WHERE company_id = ?", (entity_id,))
    cursor.execute(
        "DELETE FROM board_votes WHERE election_id IN (SELECT election_id FROM board_elections WHERE company_id = ?)",
        (entity_id,),
    )
    cursor.execute(
        "DELETE FROM board_candidates WHERE election_id IN (SELECT election_id FROM board_elections WHERE company_id = ?)",
        (entity_id,),
    )
    cursor.execute("DELETE FROM board_elections WHERE company_id = ?", (entity_id,))
    cursor.execute(
        "DELETE FROM company_ballots WHERE vote_id IN (SELECT vote_id FROM company_votes WHERE company_id = ?)",
        (entity_id,),
    )
    cursor.execute("DELETE FROM company_votes WHERE company_id = ?", (entity_id,))
    cursor.execute("DELETE FROM company_paychecks WHERE company_id = ?", (entity_id,))
    cursor.execute("DELETE FROM company_investments WHERE company_id = ?", (entity_id,))
    cursor.execute("DELETE FROM board_members WHERE company_id = ?", (entity_id,))
    cursor.execute("DELETE FROM party_member_stats WHERE party_id = ?", (entity_id,))
    cursor.execute("DELETE FROM barred_users WHERE party_id = ?", (entity_id,))
    cursor.execute("DELETE FROM shares WHERE party_id = ?", (entity_id,))
    # Child market rows cascade from market_orders because foreign keys are enabled.
    cursor.execute("DELETE FROM market_orders WHERE party_id = ?", (entity_id,))
    cursor.execute("DELETE FROM stock_history WHERE party_id = ?", (entity_id,))
    cursor.execute("DELETE FROM parties WHERE party_id = ?", (entity_id,))


async def execute_trade(
    conn,
    cursor,
    buyer_id,
    seller_id,
    party_id,
    shares,
    trade_price,
    order_type,
    order_id,
    acceptance_id: int = None,
):
    """Execute one market fill with guarded balance/share updates.

    Raises ValueError when the order, acceptance, buyer funds, or seller shares
    are no longer valid. The caller owns the connection and must commit.
    """
    import math

    try:
        shares = float(shares)
        trade_price = float(trade_price)
    except (TypeError, ValueError):
        raise ValueError("Invalid trade amount.")

    if not math.isfinite(shares) or not math.isfinite(trade_price) or shares <= 0 or trade_price <= 0:
        raise ValueError("Trade shares and price must be positive finite numbers.")

    order_type = str(order_type).upper()
    if order_type not in ("BUY", "SELL"):
        raise ValueError("Invalid order type.")

    # Lock before reading the order so cancellation, edits, and competing fills
    # cannot invalidate the state between validation and settlement.
    cursor.execute("BEGIN IMMEDIATE")

    cursor.execute(
        "SELECT * FROM market_orders WHERE order_id = ? AND party_id = ? AND order_type = ?",
        (order_id, party_id, order_type),
    )
    order = cursor.fetchone()
    if not order:
        raise ValueError("This market order is no longer active.")

    if order_type == "SELL" and order["user_id"] != seller_id:
        raise ValueError("Seller does not own this sell listing.")
    if order_type == "BUY" and order["user_id"] != buyer_id:
        raise ValueError("Buyer does not own this buy listing.")

    if shares > float(order["shares_count"]) + 1e-9:
        raise ValueError("The order no longer has enough shares remaining.")

    cursor.execute(
        "SELECT treasury, total_shares FROM parties WHERE party_id = ?",
        (party_id,),
    )
    party = cursor.fetchone()
    if not party:
        raise ValueError("The company or party no longer exists.")

    if acceptance_id is not None:
        cursor.execute(
            """
            UPDATE market_acceptances
            SET status = 'EXECUTED', executed_at = CURRENT_TIMESTAMP
            WHERE acceptance_id = ? AND order_id = ? AND status = 'PENDING'
            """,
            (acceptance_id, order_id),
        )
        if cursor.rowcount != 1:
            raise ValueError("This acceptance has already been processed.")

    total_cost = shares * trade_price
    original_cost = shares * float(order["price_per_share"])
    standard_price = (
        float(party["treasury"]) / float(party["total_shares"])
        if party["total_shares"] > 0 else 0.0
    )

    # A BUY order has already escrowed its original limit-price amount.
    # A SELL order requires the accepting buyer to pay at execution time.
    if order_type == "SELL":
        cursor.execute(
            "UPDATE users SET balance = balance - ? WHERE user_id = ? AND balance >= ?",
            (total_cost, buyer_id, total_cost),
        )
        if cursor.rowcount != 1:
            raise ValueError("Buyer no longer has enough funds.")
    else:
        difference = original_cost - total_cost
        if difference > 0:
            cursor.execute(
                "UPDATE users SET balance = balance + ? WHERE user_id = ?",
                (difference, buyer_id),
            )
        elif difference < 0:
            extra = -difference
            cursor.execute(
                "UPDATE users SET balance = balance - ? WHERE user_id = ? AND balance >= ?",
                (extra, buyer_id, extra),
            )
            if cursor.rowcount != 1:
                raise ValueError("Buyer no longer has enough funds to cover the counter price.")

    # SELL orders escrow their shares when the listing is created.
    # BUY orders do not escrow seller shares, so validate and debit them here.
    if order_type == "BUY":
        cursor.execute(
            "UPDATE shares SET shares_owned = shares_owned - ? WHERE user_id = ? AND party_id = ? AND shares_owned >= ?",
            (shares, seller_id, party_id, shares),
        )
        if cursor.rowcount != 1:
            raise ValueError("Seller no longer owns enough shares.")

    cursor.execute(
        """
        INSERT INTO shares (user_id, party_id, shares_owned)
        VALUES (?, ?, ?)
        ON CONFLICT(user_id, party_id)
        DO UPDATE SET shares_owned = shares_owned + excluded.shares_owned
        """,
        (buyer_id, party_id, shares),
    )
    cursor.execute(
        """
        INSERT INTO users (user_id, balance, message_count, premium_credits)
        VALUES (?, ?, 0, 0)
        ON CONFLICT(user_id) DO UPDATE SET balance = balance + excluded.balance
        """,
        (seller_id, total_cost),
    )

    treasury_shift = (trade_price - standard_price) * shares
    new_treasury = max(0.0, float(party["treasury"]) + treasury_shift)
    cursor.execute(
        "UPDATE parties SET treasury = ? WHERE party_id = ?",
        (new_treasury, party_id),
    )

    cursor.execute(
        "SELECT treasury, total_shares FROM parties WHERE party_id = ?",
        (party_id,),
    )
    latest = cursor.fetchone()
    new_price = (
        latest["treasury"] / latest["total_shares"]
        if latest and latest["total_shares"] > 0 else 0.0
    )
    cursor.execute(
        "INSERT INTO stock_history (party_id, price) VALUES (?, ?)",
        (party_id, new_price),
    )

    remaining = max(0.0, float(order["shares_count"]) - shares)
    if remaining <= 1e-9:
        cursor.execute(
            "UPDATE market_order_status SET status = 'FILLED', updated_at = CURRENT_TIMESTAMP WHERE order_id = ?",
            (order_id,),
        )
        cursor.execute("DELETE FROM market_orders WHERE order_id = ?", (order_id,))
    else:
        cursor.execute(
            "UPDATE market_orders SET shares_count = ? WHERE order_id = ?",
            (remaining, order_id),
        )
        cursor.execute(
            "UPDATE market_order_status SET status = 'PARTIAL', updated_at = CURRENT_TIMESTAMP WHERE order_id = ?",
            (order_id,),
        )

    buyer_log_amount = -total_cost if order_type == "SELL" else (original_cost - total_cost)
    if buyer_log_amount != 0:
        cursor.execute(
            """
            INSERT INTO transaction_log (user_id, transaction_type, amount, description, party_id)
            VALUES (?, 'market_trade', ?, ?, ?)
            """,
            (buyer_id, buyer_log_amount, f"Market order #{order_id} settlement", party_id),
        )
    cursor.execute(
        """
        INSERT INTO transaction_log (user_id, transaction_type, amount, description, party_id)
        VALUES (?, 'market_trade', ?, ?, ?)
        """,
        (seller_id, total_cost, f"Sold {shares:.2f} shares from order #{order_id}", party_id),
    )


def ensure_wallet_account(cursor, user_id: int):
    """Create an exact wallet from the legacy balance once, without overwriting it."""
    cursor.execute(
        """
        INSERT OR IGNORE INTO wallet_accounts (user_id, wallet, savings)
        SELECT user_id, CAST(balance AS TEXT), '0' FROM users WHERE user_id = ?
        """,
        (user_id,),
    )
    cursor.execute(
        "INSERT OR IGNORE INTO wallet_accounts (user_id, wallet, savings) VALUES (?, '0', '0')",
        (user_id,),
    )


def get_wallet_balances(cursor, user_id: int):
    """Return exact wallet and savings balances as Decimal values."""
    ensure_wallet_account(cursor, user_id)
    row = cursor.execute(
        "SELECT wallet, savings FROM wallet_accounts WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    return money_from_db(row["wallet"]), money_from_db(row["savings"])


def adjust_wallet(cursor, user_id: int, delta):
    """Apply a signed exact wallet delta inside the caller's transaction."""
    current_wallet, current_savings = get_wallet_balances(cursor, user_id)
    delta_value = money_from_db(delta)
    next_wallet = add_signed_money(current_wallet, delta_value)
    if next_wallet < 0:
        raise ValueError("Insufficient wallet balance.")
    set_wallet_balances(cursor, user_id, wallet=next_wallet)
    return next_wallet


def set_wallet_balances(cursor, user_id: int, *, wallet=None, savings=None):
    """Update one or both exact account balances inside the caller's transaction."""
    current_wallet, current_savings = get_wallet_balances(cursor, user_id)
    next_wallet = current_wallet if wallet is None else parse_money(wallet)
    next_savings = current_savings if savings is None else parse_money(savings)
    cursor.execute("SELECT set_wallet_sync_suppressed(1)")
    try:
        cursor.execute(
            """
            UPDATE wallet_accounts
            SET wallet = ?, savings = ?, updated_at = CURRENT_TIMESTAMP
            WHERE user_id = ?
            """,
            (money_to_db(next_wallet), money_to_db(next_savings), user_id),
        )
        # Keep the legacy balance as a compatibility mirror while it can be
        # represented by a finite SQLite REAL. Exact TEXT remains authoritative.
        try:
            legacy_value = float(next_wallet)
            if legacy_value != float("inf") and legacy_value == legacy_value:
                cursor.execute(
                    """
                    INSERT INTO users (user_id, balance, message_count, premium_credits)
                    VALUES (?, ?, 0, 0)
                    ON CONFLICT(user_id) DO UPDATE SET balance = excluded.balance
                    """,
                    (user_id, legacy_value),
                )
            else:
                cursor.execute(
                    """
                    INSERT OR IGNORE INTO users (user_id, balance, message_count, premium_credits)
                    VALUES (?, 0, 0, 0)
                    """,
                    (user_id,),
                )
        except (OverflowError, ValueError):
            cursor.execute(
                "INSERT OR IGNORE INTO users (user_id, balance, message_count, premium_credits) VALUES (?, 0, 0, 0)",
                (user_id,),
            )
    finally:
        cursor.execute("SELECT set_wallet_sync_suppressed(0)")
