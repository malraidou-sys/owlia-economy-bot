import discord
import math
from discord import app_commands
from discord.ext import commands
from database import get_db, get_order_acceptances, get_order_remaining_shares, get_total_accepted_shares
from views import BuyFromBotView, ManageStockOrderSelect, MarketInteractView
from utils.errors import SmartErrorMessages
from cogs.modals import ConfirmPurchaseModal, ConfirmSellModal


class MarketCog(commands.Cog):

    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(
        name="buy", description="Create a buy order for shares of an entity."
    )
    @app_commands.describe(
        party_id="Target entity ID",
        shares="Shares count",
        use_suggested="Use auto-calculated price? (Y/N)",
        price_per_share="Custom offered price",
    )
    async def buy(
        self,
        interaction: discord.Interaction,
        party_id: str,
        shares: float,
        use_suggested: str,
        price_per_share: float = 0.0,
    ):
        # Do NOT defer here - modals require interaction.response
        guild_id = interaction.guild_id
        if not math.isfinite(shares) or shares <= 0 or shares > 1000000:
            await interaction.response.send_message(
                SmartErrorMessages.invalid_amount(shares, 0.01, 1000000.0),
                ephemeral=True
            )
            return

        clean_party_id = party_id.strip().lower()
        clean_suggested = use_suggested.strip().upper()

        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT name, treasury, total_shares, is_setup, is_company FROM parties WHERE party_id = ?",
                (clean_party_id,),
            )
            party = cursor.fetchone()

            if not party:
                await interaction.response.send_message(
                    SmartErrorMessages.party_not_found(clean_party_id),
                    ephemeral=True
                )
                return

            standard_cost = (
                (party["treasury"] / party["total_shares"])
                if party["total_shares"] > 0
                else 0.0
            )
            cursor.execute(
                "SELECT SUM(shares_owned) as h_shares FROM shares WHERE party_id = ?",
                (clean_party_id,),
            )
            h_row = cursor.fetchone()
            human_shares = h_row["h_shares"] if h_row and h_row["h_shares"] else 0.0
            ai_shares = party["total_shares"] - human_shares

            if (
                not party["is_company"]
                and party["is_setup"] == 1
                and 0 < human_shares < party["total_shares"]
                and ai_shares >= shares
            ):
                embed = discord.Embed(
                    title=f"Buy from bot? (Price: ${standard_cost:.2f})",
                    description=f"Party in setup phase. Share cost: **${standard_cost:.2f}**.",
                    color=discord.Color.gold(),
                )
                view = BuyFromBotView(
                    clean_party_id,
                    shares,
                    standard_cost,
                    interaction.user.id,
                    self.bot.refresh_market_embeds,
                )
                await interaction.response.send_message(embed=embed, view=view, ephemeral=True)
                return

            actual_price = (
                standard_cost
                if clean_suggested in ["Y", "YES"]
                else price_per_share
            )
            if not math.isfinite(actual_price) or actual_price <= 0:
                await interaction.response.send_message(
                    "❌ Price per share must be a positive finite amount.",
                    ephemeral=True,
                )
                return

            if not party["is_company"] and human_shares == 0 and actual_price != standard_cost:
                await interaction.response.send_message(
                    f"❌ AI-managed party. Must buy at standard cost (`${standard_cost:.2f}`) with use_suggested=Y.",
                    ephemeral=True
                )
                return

            total_cost = shares * actual_price
            if not math.isfinite(total_cost) or total_cost <= 0:
                await interaction.response.send_message(
                    "❌ The total purchase value is invalid.",
                    ephemeral=True,
                )
                return
            cursor.execute(
                "SELECT balance FROM users WHERE user_id = ?",
                (interaction.user.id,),
            )
            user_row = cursor.fetchone()
            user_bal = user_row["balance"] if user_row else 0.0

            if user_bal < total_cost:
                await interaction.response.send_message(
                    SmartErrorMessages.insufficient_funds(user_bal, total_cost, "buy"),
                    ephemeral=True
                )
                return

            if not party["is_company"] and ai_shares >= shares and actual_price == standard_cost:
                # Show confirmation modal for direct purchase
                async def execute_direct_purchase(modal_interaction: discord.Interaction):
                    with get_db() as conn:
                        cursor = conn.cursor()
                        cursor.execute("BEGIN IMMEDIATE")
                        cursor.execute(
                            "SELECT treasury, total_shares FROM parties WHERE party_id = ?",
                            (clean_party_id,),
                        )
                        live_party = cursor.fetchone()
                        if not live_party or live_party["total_shares"] <= 0:
                            conn.rollback()
                            await modal_interaction.response.send_message(
                                "❌ This entity is no longer available.",
                                ephemeral=True,
                            )
                            return
                        cursor.execute(
                            "SELECT COALESCE(SUM(shares_owned), 0) AS owned FROM shares WHERE party_id = ?",
                            (clean_party_id,),
                        )
                        live_owned = cursor.fetchone()["owned"]
                        available_ai_shares = max(0.0, live_party["total_shares"] - live_owned)
                        live_price = live_party["treasury"] / live_party["total_shares"]
                        if available_ai_shares < shares:
                            conn.rollback()
                            await modal_interaction.response.send_message(
                                f"❌ Only {available_ai_shares:.2f} unissued shares remain.",
                                ephemeral=True,
                            )
                            return
                        if abs(live_price - actual_price) > 1e-9:
                            conn.rollback()
                            await modal_interaction.response.send_message(
                                "❌ The share price changed while the confirmation was open. Please create the purchase again.",
                                ephemeral=True,
                            )
                            return
                        cursor.execute(
                            "UPDATE users SET balance = balance - ? WHERE user_id = ? AND balance >= ?",
                            (total_cost, interaction.user.id, total_cost),
                        )
                        if cursor.rowcount != 1:
                            conn.rollback()
                            await modal_interaction.response.send_message(
                                "❌ Your balance changed and is no longer sufficient for this purchase.",
                                ephemeral=True,
                            )
                            return
                        cursor.execute(
                            """
                            INSERT INTO shares (user_id, party_id, shares_owned) VALUES (?, ?, ?)
                            ON CONFLICT(user_id, party_id) DO UPDATE SET shares_owned = shares_owned + ?
                        """,
                            (interaction.user.id, clean_party_id, shares, shares),
                        )
                        
                        # Log transaction
                        cursor.execute(
                            """
                            INSERT INTO transaction_log (user_id, transaction_type, amount, description, party_id)
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            (interaction.user.id, "buy", -total_cost, f"Purchased {shares:.2f} shares of {party['name']}", clean_party_id)
                        )
                        conn.commit()
                        
                    await modal_interaction.response.send_message(
                        f"✅ Purchased {shares:.2f} shares of **{party['name']}** directly from AI at **${actual_price:.2f}** each!",
                        ephemeral=True
                    )
                    if guild_id:
                        await self.bot.refresh_market_embeds(guild_id)
                
                modal = ConfirmPurchaseModal(
                    party['name'],
                    shares,
                    actual_price,
                    total_cost,
                    execute_direct_purchase
                )
                await interaction.response.send_modal(modal)
                return

            # Show confirmation for market order
            async def execute_market_order(modal_interaction: discord.Interaction):
                with get_db() as conn:
                    cursor = conn.cursor()
                    cursor.execute("BEGIN IMMEDIATE")
                    cursor.execute(
                        "SELECT 1 FROM parties WHERE party_id = ?",
                        (clean_party_id,),
                    )
                    if not cursor.fetchone():
                        conn.rollback()
                        await modal_interaction.response.send_message(
                            "❌ This entity no longer exists.",
                            ephemeral=True,
                        )
                        return
                    cursor.execute(
                        "UPDATE users SET balance = balance - ? WHERE user_id = ? AND balance >= ?",
                        (total_cost, interaction.user.id, total_cost),
                    )
                    if cursor.rowcount != 1:
                        conn.rollback()
                        await modal_interaction.response.send_message(
                            "❌ Your balance changed and is no longer sufficient for this order.",
                            ephemeral=True,
                        )
                        return
                    cursor.execute(
                        """
                        INSERT INTO market_orders (user_id, party_id, order_type, shares_count, price_per_share)
                        VALUES (?, ?, 'BUY', ?, ?)
                    """,
                        (interaction.user.id, clean_party_id, shares, actual_price),
                    )
                    order_id = cursor.lastrowid
                    
                    # Initialize order status
                    cursor.execute(
                        "INSERT INTO market_order_status (order_id, status) VALUES (?, 'OPEN')",
                        (order_id,)
                    )
                    
                    # Log transaction
                    cursor.execute(
                        """
                        INSERT INTO transaction_log (user_id, transaction_type, amount, description, party_id)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (interaction.user.id, "buy", -total_cost, f"Buy order for {shares:.2f} shares of {party['name']}", clean_party_id)
                    )
                    conn.commit()

                if guild_id:
                    await self.bot.refresh_market_embeds(guild_id)
                await modal_interaction.response.send_message(
                    f"✅ Posted buy offer for **{shares:.2f}** share(s) of **{party['name']}** at **${actual_price:.2f}** each!\n"
                    f"📋 Sellers can accept your offer using the market buttons.",
                    ephemeral=True
                )

            modal = ConfirmPurchaseModal(
                party['name'],
                shares,
                actual_price,
                total_cost,
                execute_market_order
            )
            await interaction.response.send_modal(modal)

    @app_commands.command(
        name="sell", description="Create a sell order for shares you own."
    )
    @app_commands.describe(
        party_id="Target entity ID",
        shares="Shares count",
        price_per_share="Asking price per share",
    )
    async def sell(
        self,
        interaction: discord.Interaction,
        party_id: str,
        shares: float,
        price_per_share: float,
    ):
        # Do NOT defer here - modals require interaction.response
        guild_id = interaction.guild_id
        if (
            not math.isfinite(shares)
            or not math.isfinite(price_per_share)
            or shares <= 0
            or shares > 1000000
            or price_per_share <= 0
        ):
            await interaction.response.send_message(
                SmartErrorMessages.invalid_amount(shares if shares <= 0 else price_per_share, 0.01, 1000000.0),
                ephemeral=True
            )
            return

        clean_party_id = party_id.strip().lower()
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT name FROM parties WHERE party_id = ?",
                (clean_party_id,),
            )
            party = cursor.fetchone()

            if not party:
                await interaction.response.send_message(
                    SmartErrorMessages.party_not_found(clean_party_id),
                    ephemeral=True
                )
                return

            cursor.execute(
                "SELECT shares_owned FROM shares WHERE user_id = ? AND party_id = ?",
                (interaction.user.id, clean_party_id),
            )
            share_row = cursor.fetchone()
            owned = share_row["shares_owned"] if share_row else 0.0

            if owned < shares:
                await interaction.response.send_message(
                    SmartErrorMessages.insufficient_shares(owned, shares, party['name']),
                    ephemeral=True
                )
                return

        # Show confirmation modal
        total_value = shares * price_per_share
        
        async def execute_sell(modal_interaction: discord.Interaction):
            with get_db() as conn:
                cursor = conn.cursor()
                cursor.execute("BEGIN IMMEDIATE")
                cursor.execute(
                    "SELECT 1 FROM parties WHERE party_id = ?",
                    (clean_party_id,),
                )
                if not cursor.fetchone():
                    conn.rollback()
                    await modal_interaction.response.send_message(
                        "❌ This entity no longer exists.",
                        ephemeral=True,
                    )
                    return
                # Hold the shares in escrow - they're locked until the order is filled or cancelled
                # We reduce the user's shares and track them in the order
                # This prevents double-selling
                cursor.execute(
                    "UPDATE shares SET shares_owned = shares_owned - ? WHERE user_id = ? AND party_id = ? AND shares_owned >= ?",
                    (shares, interaction.user.id, clean_party_id, shares),
                )
                if cursor.rowcount != 1:
                    conn.rollback()
                    await modal_interaction.response.send_message(
                        "❌ Your share balance changed and you no longer own enough shares.",
                        ephemeral=True,
                    )
                    return
                cursor.execute(
                    """
                    INSERT INTO market_orders (user_id, party_id, order_type, shares_count, price_per_share)
                    VALUES (?, ?, 'SELL', ?, ?)
                """,
                    (interaction.user.id, clean_party_id, shares, price_per_share),
                )
                order_id = cursor.lastrowid
                
                # Initialize order status
                cursor.execute(
                    "INSERT INTO market_order_status (order_id, status) VALUES (?, 'OPEN')",
                    (order_id,)
                )
                
                # Log transaction
                cursor.execute(
                    """
                    INSERT INTO transaction_log (user_id, transaction_type, amount, description, party_id)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (interaction.user.id, "sell", shares * price_per_share, f"Sell order for {shares:.2f} shares of {party['name']}", clean_party_id)
                )
                conn.commit()

            if guild_id:
                await self.bot.refresh_market_embeds(guild_id)
            await modal_interaction.response.send_message(
                f"✅ Posted sell offer for **{shares:.2f}** share(s) of **{party['name']}** at **${price_per_share:.2f}** each!\n"
                f"📋 Buyers can accept your offer using the market buttons.",
                ephemeral=True
            )

        modal = ConfirmSellModal(
            party['name'],
            shares,
            price_per_share,
            total_value,
            execute_sell
        )
        await interaction.response.send_modal(modal)

    @app_commands.command(
        name="manage_stock",
        description="Inspect counter-offers, acceptances, or cancel your active stock listings.",
    )
    async def manage_stock(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT mo.*, mos.status as order_status
                FROM market_orders mo
                LEFT JOIN market_order_status mos ON mo.order_id = mos.order_id
                WHERE mo.user_id = ?
                """,
                (interaction.user.id,),
            )
            orders = cursor.fetchall()

        if not orders:
            await interaction.followup.send(
                "❌ You have no active listings on the market."
            )
            return

        view = discord.ui.View(timeout=300)
        view.add_item(
            ManageStockOrderSelect(orders, self.bot.refresh_market_embeds)
        )
        await interaction.followup.send(
            "Select one of your active listings to manage:", view=view
        )

    @app_commands.command(
        name="check_stock",
        description="📊 Check your active stock orders and acceptances."
    )
    async def check_stock(self, interaction: discord.Interaction):
        """View all your active orders and their acceptance status."""
        import datetime
        await interaction.response.defer(ephemeral=True)
        
        with get_db() as conn:
            cursor = conn.cursor()
            
            # Get user's active orders
            cursor.execute(
                """
                SELECT mo.*, mos.status as order_status,
                       (SELECT COUNT(*) FROM market_acceptances WHERE order_id = mo.order_id AND status = 'PENDING') as pending_acceptances,
                       (SELECT COUNT(*) FROM market_acceptances WHERE order_id = mo.order_id AND status = 'ACCEPTED') as accepted_acceptances,
                       (SELECT COALESCE(SUM(shares_count), 0) FROM market_acceptances WHERE order_id = mo.order_id AND status IN ('PENDING', 'ACCEPTED')) as total_accepted_shares
                FROM market_orders mo
                LEFT JOIN market_order_status mos ON mo.order_id = mos.order_id
                WHERE mo.user_id = ?
                ORDER BY mo.created_at DESC
                """,
                (interaction.user.id,)
            )
            orders = cursor.fetchall()
            
            if not orders:
                await interaction.followup.send(
                    "📭 You have no active stock orders.",
                    ephemeral=True
                )
                return
            
            embed = discord.Embed(
                title="📊 Your Active Stock Orders",
                color=discord.Color.blue(),
                timestamp=datetime.datetime.now()
            )
            
            for order in orders:
                party_name = order["party_id"]
                cursor.execute("SELECT name FROM parties WHERE party_id = ?", (order["party_id"],))
                party = cursor.fetchone()
                if party:
                    party_name = party["name"]
                
                status_emoji = {
                    "OPEN": "🟢",
                    "PARTIAL": "🟡",
                    "FILLED": "✅",
                    "CANCELLED": "❌"
                }.get(order["order_status"], "🟢")
                
                order_type_emoji = "📈" if order["order_type"] == "BUY" else "📉"
                
                remaining = order["shares_count"] - order["total_accepted_shares"]
                
                embed.add_field(
                    name=f"{status_emoji} {order_type_emoji} Order #{order['order_id']} - {party_name}",
                    value=(
                        f"**Type:** {order['order_type']}\n"
                        f"**Shares:** {order['shares_count']:.2f} total ({order['total_accepted_shares']:.2f} accepted, {remaining:.2f} remaining)\n"
                        f"**Price:** ${order['price_per_share']:.2f}\n"
                        f"**Status:** {order['order_status']}\n"
                        f"**Pending Acceptances:** {order['pending_acceptances']}\n"
                        f"**Accepted:** {order['accepted_acceptances']}\n"
                        f"*Use `/manage_stock` to view acceptances or cancel*"
                    ),
                    inline=False
                )
            
            embed.set_footer(text="Use /manage_stock to interact with acceptances")
            await interaction.followup.send(embed=embed)


async def setup(bot):
    await bot.add_cog(MarketCog(bot))