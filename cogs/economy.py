import asyncio
import datetime
from decimal import Decimal
import discord
from discord import app_commands
from discord.ext import commands
from database import adjust_wallet, get_db, get_user_managed_parties, get_wallet_balances, set_wallet_balances
from views import TreasuryPartySelect, HistoryView
from safety import safety_wrapper, financial_safety, InputValidator
from utils.errors import SmartErrorMessages
from cogs.modals import ConfirmTransactionModal
from money import MoneyError, add_money, add_signed_money, divide_money, format_money, parse_money, subtract_money


class EconomyCog(commands.Cog):

    def __init__(self, bot):
        self.bot = bot
        self._bid_lock = asyncio.Lock()

    async def conclude_bidding_war(self, guild_id: int):
        async with self._bid_lock:
            bid_state = self.bot.ACTIVE_BIDS.get(guild_id)
            if not bid_state:
                return

            winning_party_id = bid_state["party_id"]
            winning_bid = bid_state["amount"]
            guild = self.bot.get_guild(guild_id)

            with get_db() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "SELECT * FROM parties WHERE party_id = ?", (winning_party_id,)
                )
                party = cursor.fetchone()
                cursor.execute(
                    "SELECT paid_channel_id, bids_channel_id FROM guild_config WHERE guild_id = ?",
                    (guild_id,),
                )
                cfg = cursor.fetchone()

            if party and cfg and cfg["paid_channel_id"]:
                ads_channel = guild.get_channel(cfg["paid_channel_id"])
                bids_channel = guild.get_channel(cfg["bids_channel_id"])
                party_role = (
                    guild.get_role(int(party["role_id"])) if party["role_id"] else None
                )

                if bids_channel:
                    await bids_channel.send(
                        f"🏆 **BIDDING WAR CONCLUDED!**\n**{party['name']}** won the bid with **${winning_bid:.2f}**! Advertising channel locked for 5 minutes."
                    )

                if ads_channel and party_role:
                    await ads_channel.set_permissions(
                        guild.default_role, send_messages=False, view_channel=True
                    )
                    await ads_channel.set_permissions(
                        party_role, send_messages=True, view_channel=True
                    )
                    await ads_channel.send(
                        f"🔒 Channel reserved for **{party['name']}** ({party_role.mention}) for the next 5 minutes!"
                    )

                    async def reset_channel():
                        await asyncio.sleep(300)
                        await ads_channel.set_permissions(
                            party_role, overwrite=None
                        )
                        await ads_channel.set_permissions(
                            guild.default_role, send_messages=False, view_channel=True
                        )
                        await ads_channel.send(
                            "🔓 Paid channel reservation has expired."
                        )

                    self.bot.loop.create_task(reset_channel())

            self.bot.ACTIVE_BIDS.pop(guild_id, None)

    @app_commands.command(
        name="pay",
        description="💸 Send money from your balance to another user."
    )
    @app_commands.describe(
        target="The user you want to pay",
        amount="Amount to send"
    )
    @safety_wrapper("financial")
    async def pay(
        self,
        interaction: discord.Interaction,
        target: discord.User,
        amount: str
    ):
        try:
            amount = parse_money(amount, allow_zero=False)
        except MoneyError:
            await interaction.response.send_message(
                "❌ Invalid amount. Use values like `250`, `1.5M`, `3T`, or `2NO`.",
                ephemeral=True,
            )
            return

        if target.id == interaction.user.id:
            await interaction.response.send_message(
                "❌ You cannot send money to yourself.",
                ephemeral=True
            )
            return

        if target.bot:
            await interaction.response.send_message(
                "❌ You cannot send money to bots.",
                ephemeral=True
            )
            return

        with get_db() as conn:
            cursor = conn.cursor()
            sender_bal, _ = get_wallet_balances(cursor, interaction.user.id)

            if sender_bal < amount:
                await interaction.response.send_message(
                    f"❌ Insufficient funds. Wallet: {format_money(sender_bal)} | Required: {format_money(amount)}.",
                    ephemeral=True,
                )
                return

        # Show confirmation modal
        async def execute_payment(modal_interaction: discord.Interaction):
            with get_db() as conn:
                cursor = conn.cursor()
                cursor.execute("BEGIN IMMEDIATE")

                sender_wallet, sender_savings = get_wallet_balances(cursor, interaction.user.id)
                target_wallet, target_savings = get_wallet_balances(cursor, target.id)
                if sender_wallet < amount:
                    conn.rollback()
                    await modal_interaction.response.send_message(
                        "❌ Your balance changed and is no longer sufficient for this payment.",
                        ephemeral=True,
                    )
                    return

                set_wallet_balances(
                    cursor,
                    interaction.user.id,
                    wallet=subtract_money(sender_wallet, amount),
                )
                set_wallet_balances(
                    cursor,
                    target.id,
                    wallet=add_money(target_wallet, amount),
                )
                
                # Log transaction
                cursor.execute(
                    """
                    INSERT INTO transaction_log (user_id, transaction_type, amount, amount_exact, description, party_id)
                    VALUES (?, ?, 0, ?, ?, ?)
                    """,
                    (interaction.user.id, "pay", "-" + format(amount, "f"), f"Payment to {target.display_name}", None)
                )
                cursor.execute(
                    """
                    INSERT INTO transaction_log (user_id, transaction_type, amount, amount_exact, description, party_id)
                    VALUES (?, ?, 0, ?, ?, ?)
                    """,
                    (target.id, "pay", format(amount, "f"), f"Payment from {interaction.user.display_name}", None)
                )
                conn.commit()

            await modal_interaction.response.send_message(
                f"✅ Successfully sent **{format_money(amount)}** to {target.mention}!",
                ephemeral=True
            )

            try:
                await target.send(
                    f"💸 **{interaction.user.display_name}** sent you **{format_money(amount)}**!"
                )
            except discord.Forbidden:
                pass

        modal = ConfirmTransactionModal(
            "pay",
            amount,
            target.display_name,
            execute_payment,
            "pay"
        )
        await interaction.response.send_modal(modal)

    @app_commands.command(
        name="account",
        description="View your exact wallet and savings balances.",
    )
    @safety_wrapper("default")
    async def account(self, interaction: discord.Interaction):
        with get_db() as conn:
            wallet, savings = get_wallet_balances(conn.cursor(), interaction.user.id)
        embed = discord.Embed(
            title=f"{interaction.user.display_name}'s Account",
            color=discord.Color.blurple(),
        )
        embed.add_field(name="Wallet", value=format_money(wallet), inline=True)
        embed.add_field(name="Savings", value=format_money(savings), inline=True)
        embed.add_field(name="Total", value=format_money(add_money(wallet, savings)), inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    async def _move_wallet_funds(self, interaction, raw_amount: str, *, to_savings: bool):
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute("BEGIN IMMEDIATE")
            wallet, savings = get_wallet_balances(cursor, interaction.user.id)
            source = wallet if to_savings else savings
            keyword = raw_amount.strip().lower()
            if keyword in {"all", "كامل", "كل"}:
                amount = source
            elif keyword in {"half", "نص"}:
                amount = divide_money(source, 2)
            elif keyword in {"quarter", "ربع"}:
                amount = divide_money(source, 4)
            else:
                try:
                    amount = parse_money(raw_amount, allow_zero=False)
                except MoneyError:
                    conn.rollback()
                    await interaction.response.send_message(
                        "❌ Invalid amount. Use a number, 1.5M, 3T, 2NO, all, half, or quarter.",
                        ephemeral=True,
                    )
                    return

            if amount <= 0:
                conn.rollback()
                await interaction.response.send_message(
                    "❌ There are no available funds to move.",
                    ephemeral=True,
                )
                return
            if amount > source:
                conn.rollback()
                await interaction.response.send_message(
                    f"❌ Available balance: {format_money(source)}.",
                    ephemeral=True,
                )
                return

            if to_savings:
                set_wallet_balances(
                    cursor,
                    interaction.user.id,
                    wallet=subtract_money(wallet, amount),
                    savings=add_money(savings, amount),
                )
                tx_type = "deposit"
                message = f"Moved {format_money(amount)} from wallet to savings."
            else:
                set_wallet_balances(
                    cursor,
                    interaction.user.id,
                    wallet=add_money(wallet, amount),
                    savings=subtract_money(savings, amount),
                )
                tx_type = "withdraw"
                message = f"Moved {format_money(amount)} from savings to wallet."

            cursor.execute(
                """
                INSERT INTO transaction_log
                (user_id, transaction_type, amount, amount_exact, description, party_id)
                VALUES (?, ?, 0, ?, ?, NULL)
                """,
                (
                    interaction.user.id,
                    tx_type,
                    format(amount, "f"),
                    message,
                ),
            )

        await interaction.response.send_message(f"✅ {message}", ephemeral=True)

    @app_commands.command(
        name="deposit",
        description="Move money from your wallet into savings.",
    )
    @app_commands.describe(amount="Amount, all, half, or quarter")
    @safety_wrapper("financial")
    async def deposit(self, interaction: discord.Interaction, amount: str):
        await self._move_wallet_funds(interaction, amount, to_savings=True)

    @app_commands.command(
        name="withdraw",
        description="Move money from savings into your wallet.",
    )
    @app_commands.describe(amount="Amount, all, half, or quarter")
    @safety_wrapper("financial")
    async def withdraw(self, interaction: discord.Interaction, amount: str):
        await self._move_wallet_funds(interaction, amount, to_savings=False)

    @app_commands.command(
        name="messages",
        description="📊 Check your total message count and party contribution stats."
    )
    @safety_wrapper("default")
    async def messages(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)

        with get_db() as conn:
            cursor = conn.cursor()

            cursor.execute(
                "SELECT message_count FROM users WHERE user_id = ?",
                (interaction.user.id,)
            )
            user_row = cursor.fetchone()
            msg_count = user_row["message_count"] if user_row else 0

            cursor.execute(
                """
                SELECT p.name, p.party_id, s.messages_sent 
                FROM party_member_stats s
                JOIN parties p ON s.party_id = p.party_id
                WHERE s.user_id = ?
                """,
                (interaction.user.id,)
            )
            party_stats = cursor.fetchall()

        embed = discord.Embed(
            title=f"📊 Message Stats for {interaction.user.display_name}",
            color=discord.Color.blue()
        )

        remaining = max(0, 50 - msg_count)
        embed.add_field(
            name="💵 Income Progress",
            value=f"**{msg_count}/50** messages sent\n*(**{remaining}** more until next $1.00 payout)*",
            inline=False
        )

        if party_stats:
            party_desc = ""
            for p in party_stats:
                party_desc += f"• **{p['name']}** (`{p['party_id']}`): `{p['messages_sent']}` messages\n"
            embed.add_field(
                name="🏛️ Party Contributions",
                value=party_desc,
                inline=False
            )
        else:
            embed.add_field(
                name="🏛️ Party Contributions",
                value="*No party message contributions recorded yet.*",
                inline=False
            )

        await interaction.followup.send(embed=embed)

    @app_commands.command(
        name="treasury", description="🏛️ View and manage party/company Treasury funds."
    )
    @safety_wrapper("default")
    async def treasury(self, interaction: discord.Interaction):
        managed = get_user_managed_parties(interaction.user)
        if not managed:
            await interaction.response.send_message(
                "❌ You are not a manager or admin of any entity.", ephemeral=True
            )
            return

        if len(managed) == 1:
            p = managed[0]
            embed = discord.Embed(
                title=f"🏛️ {p['name']} Treasury",
                description=f"Current Balance: **${p['treasury']:.2f}**\nUse `/treasury_spend` to transfer funds.",
                color=discord.Color.gold(),
            )
            await interaction.response.send_message(embed=embed, ephemeral=True)
        else:
            view = discord.ui.View(timeout=300)
            view.add_item(TreasuryPartySelect(managed))
            await interaction.response.send_message(
                "You manage multiple entities. Select one:",
                view=view,
                ephemeral=True,
            )

    @app_commands.command(
        name="treasury_spend",
        description="💸 Spend/transfer money from entity Treasury.",
    )
    @app_commands.describe(
        party_id="Target entity ID",
        target="Recipient user",
        amount="Amount to send",
    )
    @safety_wrapper("financial")
    @financial_safety(required_balance=False)
    async def treasury_spend(
        self,
        interaction: discord.Interaction,
        party_id: str,
        target: discord.User,
        amount: float,
    ):
        # Safety: Validate party_id
        valid, msg = InputValidator.validate_party_id(party_id)
        if not valid:
            await interaction.response.send_message(f"❌ {msg}", ephemeral=True)
            return
        
        # Safety: Validate amount
        valid, msg = InputValidator.validate_amount(amount, allow_zero=False)
        if not valid:
            await interaction.response.send_message(
                SmartErrorMessages.invalid_amount(amount),
                ephemeral=True
            )
            return
        
        if amount <= 0:
            await interaction.response.send_message(
                SmartErrorMessages.invalid_amount(amount),
                ephemeral=True
            )
            return

        clean_party_id = party_id.strip().lower()
        managed = get_user_managed_parties(interaction.user)
        party = next(
            (p for p in managed if p["party_id"] == clean_party_id), None
        )

        if not party:
            await interaction.response.send_message(
                f"❌ You do not manage entity `{clean_party_id}`.",
                ephemeral=True
            )
            return

        if party["treasury"] < amount:
            await interaction.response.send_message(
                SmartErrorMessages.insufficient_treasury(
                    party["treasury"], 
                    amount, 
                    party["name"]
                ),
                ephemeral=True
            )
            return

        # Show confirmation modal
        async def execute_treasury_spend(modal_interaction: discord.Interaction):
            with get_db() as conn:
                cursor = conn.cursor()
                cursor.execute("BEGIN IMMEDIATE")
                cursor.execute(
                    "UPDATE parties SET treasury = treasury - ? WHERE party_id = ? AND treasury >= ?",
                    (amount, clean_party_id, amount),
                )
                if cursor.rowcount != 1:
                    conn.rollback()
                    await modal_interaction.response.send_message(
                        "❌ The entity treasury changed and no longer has enough funds.",
                        ephemeral=True,
                    )
                    return
                cursor.execute(
                    """
                    INSERT INTO users (user_id, balance, message_count, premium_credits) VALUES (?, ?, 0, 0)
                    ON CONFLICT(user_id) DO UPDATE SET balance = balance + ?
                """,
                    (target.id, amount, amount),
                )
                
                # Log transaction
                cursor.execute(
                    """
                    INSERT INTO transaction_log (user_id, transaction_type, amount, description, party_id)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (interaction.user.id, "treasury_spend", -amount, f"Treasury spend from {party['name']} to {target.display_name}", clean_party_id)
                )
                cursor.execute(
                    """
                    INSERT INTO transaction_log (user_id, transaction_type, amount, description, party_id)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (target.id, "treasury_spend", amount, f"Treasury payment from {party['name']}", clean_party_id)
                )
                conn.commit()

            await modal_interaction.response.send_message(
                f"✅ Transferred **${amount:.2f}** from **{party['name']}** Treasury to {target.mention}.",
                ephemeral=True
            )

        modal = ConfirmTransactionModal(
            "treasury spend",
            amount,
            f"{party['name']} → {target.display_name}",
            execute_treasury_spend,
            "treasury_spend"
        )
        await interaction.response.send_modal(modal)

    @app_commands.command(
        name="party_bid",
        description="⚔️ Bid from Treasury to reserve the paid channel for 5 minutes.",
    )
    @app_commands.describe(
        party_id="Your party ID",
        bid_amount="Bid amount (Leave 0 for default starting bid)",
    )
    @safety_wrapper("financial")
    @financial_safety(required_balance=False)
    async def party_bid(
        self,
        interaction: discord.Interaction,
        party_id: str,
        bid_amount: float = 0.0,
    ):
        async with self._bid_lock:
            await interaction.response.defer(ephemeral=True)
            
            # Safety: Validate party_id
            valid, msg = InputValidator.validate_party_id(party_id)
            if not valid:
                await interaction.followup.send(f"❌ {msg}", ephemeral=True)
                return
            
            # Zero selects the default opening bid; negative and non-finite bids are invalid.
            valid, msg = InputValidator.validate_amount(bid_amount, allow_zero=True)
            if not valid:
                await interaction.followup.send(
                    SmartErrorMessages.invalid_amount(bid_amount),
                    ephemeral=True
                )
                return
            
            guild_id = interaction.guild_id
            clean_party_id = party_id.strip().lower()

            managed = get_user_managed_parties(interaction.user)
            party = next(
                (p for p in managed if p["party_id"] == clean_party_id), None
            )

            if not party:
                await interaction.followup.send(
                    f"❌ You do not manage party `{clean_party_id}`.",
                    ephemeral=True
                )
                return

            with get_db() as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT MAX(treasury) as max_val FROM parties")
                max_treasury = cursor.fetchone()["max_val"] or 50.0
                cursor.execute(
                    "SELECT bids_channel_id FROM guild_config WHERE guild_id = ?",
                    (guild_id,),
                )
                bids_channel_id = cursor.fetchone()["bids_channel_id"]

            min_start_bid = max_treasury / 6.0
            current_bid = self.bot.ACTIVE_BIDS.get(guild_id)

            if not current_bid:
                offer = max(bid_amount, min_start_bid)
            else:
                if bid_amount <= current_bid["amount"]:
                    await interaction.followup.send(
                        f"❌ Counter-bid must be higher than current highest bid of **${current_bid['amount']:.2f}**.",
                        ephemeral=True
                    )
                    return
                offer = bid_amount

            available_treasury = party["treasury"]
            if current_bid and current_bid["party_id"] == clean_party_id:
                available_treasury += current_bid["amount"]

            if available_treasury < offer:
                await interaction.followup.send(
                    SmartErrorMessages.insufficient_treasury(
                        available_treasury,
                        offer,
                        party["name"]
                    ),
                    ephemeral=True
                )
                return

            with get_db() as conn:
                cursor = conn.cursor()
                cursor.execute("BEGIN IMMEDIATE")

                # Refund the previous bidder before charging the new high bid.
                if current_bid:
                    cursor.execute(
                        "UPDATE parties SET treasury = treasury + ? WHERE party_id = ?",
                        (current_bid["amount"], current_bid["party_id"]),
                    )
                    if cursor.rowcount != 1:
                        conn.rollback()
                        await interaction.followup.send(
                            "❌ The previous bid could not be settled. Please retry.",
                            ephemeral=True,
                        )
                        return
                    if current_bid.get("user_id"):
                        cursor.execute(
                            """
                            INSERT INTO transaction_log
                            (user_id, transaction_type, amount, description, party_id)
                            VALUES (?, 'party_bid_refund', ?, ?, ?)
                            """,
                            (
                                current_bid["user_id"],
                                current_bid["amount"],
                                "Previous bid refunded after being outbid",
                                current_bid["party_id"],
                            ),
                        )

                cursor.execute(
                    "UPDATE parties SET treasury = treasury - ? WHERE party_id = ? AND treasury >= ?",
                    (offer, clean_party_id, offer),
                )
                if cursor.rowcount != 1:
                    conn.rollback()
                    await interaction.followup.send(
                        "❌ The party treasury changed and no longer has enough funds for this bid.",
                        ephemeral=True,
                    )
                    return

                # Log transaction
                cursor.execute(
                    """
                    INSERT INTO transaction_log (user_id, transaction_type, amount, description, party_id)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (interaction.user.id, "party_bid", -offer, f"Bid for {party['name']}", clean_party_id)
                )
                conn.commit()

            if current_bid and current_bid.get("task"):
                current_bid["task"].cancel()

            async def timer_task():
                await asyncio.sleep(60)
                await self.conclude_bidding_war(guild_id)

            task = self.bot.loop.create_task(timer_task())
            self.bot.ACTIVE_BIDS[guild_id] = {
                "party_id": clean_party_id,
                "user_id": interaction.user.id,
                "amount": offer,
                "task": task,
            }

            bids_channel = (
                interaction.guild.get_channel(bids_channel_id)
                if bids_channel_id
                else None
            )
            if bids_channel:
                if current_bid:
                    await bids_channel.send(
                        f"⚔️ **COUNTER BID!** **{party['name']}** raised the bid to **${offer:.2f}**! Counter-bid timer reset to 1 minute!"
                    )
                else:
                    await bids_channel.send(
                        f"📢 **NEW BID!** **{party['name']}** placed a starting bid of **${offer:.2f}** for the paid channel! 1 minute remaining for counter-offers!"
                    )

            await interaction.followup.send(
                f"✅ Placed bid of **${offer:.2f}** for **{party['name']}**.",
                ephemeral=True
            )

    @app_commands.command(
        name="paid_message",
        description="💬 Spend $1.00 to send a message in the paid channel.",
    )
    @app_commands.describe(message_text="The message you want to post")
    @safety_wrapper("financial")
    @financial_safety(required_balance=True)
    async def paid_message(
        self, interaction: discord.Interaction, message_text: str
    ):
        await interaction.response.defer(ephemeral=True)
        
        # Safety: Validate message length
        if len(message_text) > 2000:
            await interaction.followup.send("❌ Message too long (max 2000 characters).", ephemeral=True)
            return
        
        with get_db() as conn:
            cursor = conn.cursor()
            user_bal, _ = get_wallet_balances(cursor, interaction.user.id)

            if user_bal < 1.0:
                await interaction.followup.send(
                    SmartErrorMessages.insufficient_funds(user_bal, 1.0, "paid_message"),
                    ephemeral=True
                )
                return

            cursor.execute(
                "SELECT paid_channel_id FROM guild_config WHERE guild_id = ?",
                (interaction.guild_id,),
            )
            cfg = cursor.fetchone()
            if not cfg or not cfg["paid_channel_id"]:
                await interaction.followup.send(
                    "❌ Paid channel is not configured.",
                    ephemeral=True
                )
                return

            chan = interaction.guild.get_channel(cfg["paid_channel_id"])
            if not chan:
                await interaction.followup.send(
                    "❌ Could not locate paid channel.",
                    ephemeral=True
                )
                return

            adjust_wallet(cursor, interaction.user.id, -1)
            
            # Log transaction
            cursor.execute(
                """
                INSERT INTO transaction_log (user_id, transaction_type, amount, amount_exact, description, party_id)
                VALUES (?, ?, 0, '-1', ?, ?)
                """,
                (interaction.user.id, "paid_message", f"Paid message: {message_text[:50]}...", None)
            )
            conn.commit()

        await chan.send(
            f"📣 **Paid Message from {interaction.user.mention}:**\n{message_text}"
        )
        await interaction.followup.send(
            "✅ Paid message posted successfully ($1.00 deducted)!",
            ephemeral=True
        )

    @app_commands.command(
        name="info",
        description="📊 View your portfolio, net worth, and balance information."
    )
    @app_commands.describe(
        user="Optional: View another user's info (defaults to yourself)"
    )
    @safety_wrapper("default")
    async def info(
        self,
        interaction: discord.Interaction,
        user: discord.User = None
    ):
        """Display comprehensive user financial information."""
        await interaction.response.defer(ephemeral=True)
        
        target_user = user or interaction.user
        
        with get_db() as conn:
            cursor = conn.cursor()
            
            # Get user balance and debt
            cursor.execute(
                "SELECT balance, debt, message_count FROM users WHERE user_id = ?",
                (target_user.id,)
            )
            user_data = cursor.fetchone()
            
            if not user_data:
                if target_user.id == interaction.user.id:
                    await interaction.followup.send(
                        "❌ You don't have any financial data yet. Start by sending messages in designated channels!"
                    )
                else:
                    await interaction.followup.send(
                        f"❌ {target_user.display_name} doesn't have any financial data yet."
                    )
                return
            
            balance, savings = get_wallet_balances(cursor, target_user.id)
            debt = user_data["debt"] or 0.0
            message_count = user_data["message_count"] or 0
            
            # Get all shares the user owns
            cursor.execute(
                """
                SELECT s.party_id, s.shares_owned, p.name, p.treasury, p.total_shares, p.is_company
                FROM shares s
                JOIN parties p ON s.party_id = p.party_id
                WHERE s.user_id = ? AND s.shares_owned > 0
                ORDER BY (p.treasury / p.total_shares) * s.shares_owned DESC
                """,
                (target_user.id,)
            )
            holdings = cursor.fetchall()
            
            # Calculate total stock value
            total_stock_value = 0.0
            for h in holdings:
                price = h["treasury"] / h["total_shares"] if h["total_shares"] > 0 else 0.0
                total_stock_value += price * h["shares_owned"]
            
            # Get total shares of each company for percentage calculation
            company_totals = {}
            for h in holdings:
                cursor.execute(
                    "SELECT SUM(shares_owned) as total FROM shares WHERE party_id = ?",
                    (h["party_id"],)
                )
                total_row = cursor.fetchone()
                company_totals[h["party_id"]] = total_row["total"] if total_row else 0.0
            
            # Get user's roles for party membership
            member = interaction.guild.get_member(target_user.id)
            user_roles = {str(r.id) for r in member.roles} if member else set()
            
            # Check if user is in any parties
            cursor.execute(
                """
                SELECT party_id, name, role_id FROM parties 
                WHERE is_company = 0 AND role_id IS NOT NULL
                """
            )
            all_parties = cursor.fetchall()
            user_parties = []
            for p in all_parties:
                if p["role_id"] in user_roles:
                    user_parties.append(p)
            
            # Get active loans
            cursor.execute(
                """
                SELECT request_id, company_id, amount, interest_rate, status, due_time
                FROM loan_requests
                WHERE user_id = ? AND status IN ('PENDING', 'APPROVED')
                ORDER BY request_time DESC
                """,
                (target_user.id,)
            )
            loans = cursor.fetchall()
            
            # Get pending loan requests (as borrower)
            cursor.execute(
                """
                SELECT request_id, company_id, amount, interest_rate, status
                FROM loan_requests
                WHERE user_id = ? AND status = 'PENDING'
                """,
                (target_user.id,)
            )
            pending_loans = cursor.fetchall()
        
        # Calculate net worth
        net_worth = add_signed_money(
            add_signed_money(balance, Decimal(str(total_stock_value))),
            -Decimal(str(debt)),
        )
        net_worth_text = (
            f"-{format_money(abs(net_worth))}"
            if net_worth < 0
            else format_money(net_worth)
        )
        
        # Build the embed
        is_self = target_user.id == interaction.user.id
        title = f"📊 {target_user.display_name}'s Portfolio" if not is_self else "📊 Your Portfolio"
        
        embed = discord.Embed(
            title=title,
            color=discord.Color.green() if net_worth >= 0 else discord.Color.red(),
            timestamp=datetime.datetime.now()
        )
        
        # Add user avatar if available
        if target_user.avatar:
            embed.set_thumbnail(url=target_user.avatar.url)
        
        # Financial Summary
        embed.add_field(
            name="💰 Financial Summary",
            value=(
                f"**Wallet:** {format_money(balance)}\n"
                f"**Savings:** {format_money(savings)}\n"
                f"**Stock Value:** ${total_stock_value:.2f}\n"
                f"**Debt:** ${debt:.2f}\n"
                f"**Net Worth:** **{net_worth_text}**"
            ),
            inline=False
        )
        
        # Message Progress
        remaining = max(0, 50 - message_count)
        embed.add_field(
            name="💬 Message Progress",
            value=f"**{message_count}/50** messages\n*(**{remaining}** more until next $1.00 payout)*",
            inline=True
        )
        
        # Party Membership
        if user_parties:
            party_names = ", ".join([f"**{p['name']}**" for p in user_parties])
            embed.add_field(
                name="🏛️ Party Membership",
                value=party_names,
                inline=True
            )
        else:
            embed.add_field(
                name="🏛️ Party Membership",
                value="*No party membership*",
                inline=True
            )
        
        # Stock Holdings
        if holdings:
            holdings_text = ""
            total_shares_owned = 0
            for h in holdings:
                price = h["treasury"] / h["total_shares"] if h["total_shares"] > 0 else 0.0
                value = price * h["shares_owned"]
                total_shares_owned += h["shares_owned"]
                
                # Calculate ownership percentage
                total_company_shares = company_totals.get(h["party_id"], 1.0)
                pct = (h["shares_owned"] / total_company_shares * 100) if total_company_shares > 0 else 0
                
                tag = "🏬" if h["is_company"] else "🏢"
                holdings_text += f"{tag} **{h['name']}**: {h['shares_owned']:.2f} shares (${value:.2f}) - {pct:.1f}% of company\n"
            
            # Truncate if too long
            if len(holdings_text) > 1000:
                holdings_text = holdings_text[:997] + "..."
            
            embed.add_field(
                name=f"📈 Stock Holdings ({len(holdings)} entities)",
                value=holdings_text,
                inline=False
            )
            
            embed.add_field(
                name="📊 Total Shares Owned",
                value=f"{total_shares_owned:.2f} shares",
                inline=True
            )
        else:
            embed.add_field(
                name="📈 Stock Holdings",
                value="*No stock holdings*",
                inline=False
            )
        
        # Loans
        if loans or pending_loans:
            loan_text = ""
            for l in loans:
                status_emoji = {
                    "PENDING": "⏳",
                    "APPROVED": "✅",
                    "REJECTED": "❌",
                    "REPAID": "💚",
                    "DEFAULTED": "💀"
                }.get(l["status"], "❓")
                
                total_owed = l["amount"] + (l["amount"] * l["interest_rate"] / 100)
                loan_text += f"{status_emoji} ${l['amount']:.2f} from **{l['company_id']}** (Owes: ${total_owed:.2f})"
                if l["status"] == "APPROVED" and l["due_time"]:
                    due = datetime.datetime.strptime(l["due_time"], "%Y-%m-%d %H:%M:%S")
                    loan_text += f" - Due <t:{int(due.timestamp())}:R>"
                loan_text += "\n"
            
            if loan_text:
                embed.add_field(
                    name="💳 Loans",
                    value=loan_text,
                    inline=False
                )
        
        # Debt warning
        if debt > 0:
            embed.add_field(
                name="⚠️ Debt Warning",
                value=f"You have **${debt:.2f}** in debt! Use `/manage_debt` to view and pay off your debt.",
                inline=False
            )
        
        # Footer with timestamp
        embed.set_footer(
            text=f"Requested by {interaction.user.display_name}",
            icon_url=interaction.user.avatar.url if interaction.user.avatar else None
        )
        
        await interaction.followup.send(embed=embed)

    @app_commands.command(
        name="history",
        description="📜 View your transaction history with pagination."
    )
    @app_commands.describe(
        page="Page number to view (starts at 1)"
    )
    @safety_wrapper("default")
    async def history(
        self,
        interaction: discord.Interaction,
        page: int = 1
    ):
        """View user's transaction history with pagination."""
        await interaction.response.defer(ephemeral=True)
        
        if page < 1:
            page = 1
        
        per_page = 5
        offset = (page - 1) * per_page
        
        with get_db() as conn:
            cursor = conn.cursor()
            
            # Get total count for pagination
            cursor.execute(
                "SELECT COUNT(*) as total FROM transaction_log WHERE user_id = ?",
                (interaction.user.id,)
            )
            total_row = cursor.fetchone()
            total = total_row["total"] if total_row else 0
            
            if total == 0:
                await interaction.followup.send(
                    "📭 You have no transaction history yet.",
                    ephemeral=True
                )
                return
            
            # Get transactions for current page
            cursor.execute(
                """
                SELECT log_id, transaction_type, amount, description, party_id, timestamp
                FROM transaction_log 
                WHERE user_id = ? 
                ORDER BY timestamp DESC 
                LIMIT ? OFFSET ?
                """,
                (interaction.user.id, per_page, offset)
            )
            transactions = cursor.fetchall()
        
        total_pages = (total + per_page - 1) // per_page
        
        if page > total_pages:
            await interaction.followup.send(
                f"❌ Page {page} doesn't exist. Total pages: {total_pages}",
                ephemeral=True
            )
            return
        
        # Create the view with pagination
        view = HistoryView(transactions, page, total_pages, total, self.bot)
        embed = view.get_embed()
        
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)


async def setup(bot):
    await bot.add_cog(EconomyCog(bot))