"""A Discord bot for PredictAsiaX prediction markets.

Anyone in your server can browse markets; each member connects their own PredictAsiaX account once
and buys YES or NO with slash commands and buttons. Confirmations are only visible to the member who
trades. Orders run on that member's own account, within the limits they approved; your builder is
the execution builder for every fill. Run:  python bot.py
"""
from __future__ import annotations

import logging
import os
import threading
from typing import Optional

import discord
from discord import app_commands
from dotenv import load_dotenv

from pax_api import PaxError, PaxWaitAbortedError
from pax_core import OrderPlan, Pax, Store, error_text, pct, usd

load_dotenv()
logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
log = logging.getLogger("pax-discord-bot")


def require(name: str) -> str:
    v = os.environ.get(name, "").strip()
    if not v:
        raise SystemExit(f"Missing {name}: copy .env.example to .env and fill it in.")
    return v


TOKEN = require("DISCORD_BOT_TOKEN")
PAX = Pax(require("PAX_API_KEY"), require("PAX_CLIENT_ID"), "pax-discord-bot/0.1.0")
STORE = Store(os.environ.get("DB_PATH", "bot.sqlite3"))
GUILD_ID = os.environ.get("DISCORD_GUILD_ID", "").strip()  # optional: commands appear at once in this server
AMOUNTS = [float(a) for a in os.environ.get("QUICK_AMOUNTS_USDT", "5,10,25").split(",") if a.strip()]
MAX_ORDER_USDT = float(os.environ.get("MAX_ORDER_USDT", "100"))
STOP = threading.Event()
PENDING: set[int] = set()  # members with a connect link still open

intents = discord.Intents.default()
client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)


def market_embed(m: dict) -> discord.Embed:
    e = discord.Embed(title=m.get("title", m["id"])[:256])
    p = m.get("prices") or {}
    if PAX.is_binary(m):
        e.add_field(name="YES", value=pct(p["yes"]))
        e.add_field(name="NO", value=pct(p["no"]))
    e.add_field(name="Volume", value=usd(m.get("volume_usd") or m.get("volume_usdt")))
    e.set_footer(text=f"{m.get('category') or ''}  |  {m['id']}"[:2048])
    return e


# ---- views -----------------------------------------------------------------------------------

class MarketList(discord.ui.View):
    """A menu of markets; picking one shows it with quick-buy buttons."""

    def __init__(self, rows: list):
        super().__init__(timeout=900)
        options = [discord.SelectOption(label=(m.get("title") or m["id"])[:100], value=m["id"][:100],
                                        description=(f"YES {pct((m.get('prices') or {}).get('yes'))}" if PAX.is_binary(m) else None))
                   for m in rows[:25] if len(m["id"]) <= 100]
        select = discord.ui.Select(placeholder="Pick a market", options=options)
        select.callback = self.picked
        self.add_item(select)
        self.select = select

    async def picked(self, interaction: discord.Interaction) -> None:
        await show_market(interaction, self.select.values[0])


class BuyButtons(discord.ui.View):
    """Quick-buy buttons under a market. Whoever presses one gets a private confirmation for their
    own account."""

    def __init__(self, market_id: str):
        super().__init__(timeout=1800)
        self.market_id = market_id
        for side, style in (("yes", discord.ButtonStyle.success), ("no", discord.ButtonStyle.danger)):
            for a in AMOUNTS:
                b = discord.ui.Button(label=f"{side.upper()} {a:g} USDT", style=style)
                b.callback = self._buy(side, a)
                self.add_item(b)

    def _buy(self, side: str, amount: float):
        async def cb(interaction: discord.Interaction) -> None:
            await propose(interaction, self.market_id, side, amount, None)
        return cb


class Confirm(discord.ui.View):
    def __init__(self, user_id: int, plan: OrderPlan):
        super().__init__(timeout=120)
        self.user_id = user_id
        self.plan = plan

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.user_id

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.primary)
    async def ok(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        self.stop()
        account = STORE.get(interaction.user.id)
        if not account:
            await interaction.response.edit_message(content="Connect your PredictAsiaX account first: /connect", view=None)
            return
        await interaction.response.defer()
        try:
            order = await PAX.place(account, self.plan)
            status = str(order.get("status") or "accepted").lower()
            text = f"Order placed: {self.plan.size:g} {self.plan.side.upper()} at up to {self.plan.price:g}. Status: {status}."
        except PaxError as e:
            text = error_text(e)
        await interaction.edit_original_response(content=text, view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def no(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        self.stop()
        await interaction.response.edit_message(content="Cancelled.", view=None)


class CancelOrder(discord.ui.View):
    def __init__(self, user_id: int, order_id: str):
        super().__init__(timeout=600)
        self.user_id = user_id
        self.order_id = order_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.user_id

    @discord.ui.button(label="Cancel order", style=discord.ButtonStyle.danger)
    async def cancel(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        account = STORE.get(interaction.user.id)
        try:
            if account:
                await PAX.cancel(account, self.order_id)
            text = "Order cancelled."
        except PaxError as e:
            text = error_text(e)
        await interaction.response.edit_message(content=text, view=None)


# ---- shared steps ----------------------------------------------------------------------------

async def show_market(interaction: discord.Interaction, market_id: str) -> None:
    await interaction.response.defer()
    try:
        m = await PAX.market(market_id)
    except PaxError as e:
        await interaction.followup.send(error_text(e), ephemeral=True)
        return
    view = BuyButtons(m["id"]) if PAX.is_binary(m) and m.get("status") == "open" else None
    await interaction.followup.send(embed=market_embed(m), view=view) if view else await interaction.followup.send(embed=market_embed(m))


async def propose(interaction: discord.Interaction, market_id: str, side: str, amount: float, price: Optional[float]) -> None:
    await interaction.response.defer(ephemeral=True, thinking=True)
    if not STORE.get(interaction.user.id):
        await interaction.followup.send("Connect your PredictAsiaX account first: /connect", ephemeral=True)
        return
    if amount > MAX_ORDER_USDT:
        await interaction.followup.send(f"This bot takes orders up to {MAX_ORDER_USDT:g} USDT.", ephemeral=True)
        return
    try:
        plan = await PAX.plan_buy(market_id, side, amount, price)
    except (PaxError, ValueError) as e:
        await interaction.followup.send(error_text(e) if isinstance(e, PaxError) else str(e), ephemeral=True)
        return
    now = (f"Fills now at an average of {plan.avg_price} (fee {plan.fee_usdt} USDT)." if plan.fills_now
           else "No one is selling right now: the order waits on the book at your price.")
    await interaction.followup.send(
        f"**{plan.title}**\nBuy {plan.size:g} {side.upper()} shares at up to {plan.price:g} "
        f"(at most {plan.size * plan.price:.2f} USDT).\n{now}",
        view=Confirm(interaction.user.id, plan), ephemeral=True)


# ---- commands --------------------------------------------------------------------------------

@tree.command(name="markets", description="The most traded prediction markets")
async def markets_cmd(interaction: discord.Interaction) -> None:
    await interaction.response.defer()
    rows = await PAX.top_markets(10)
    await interaction.followup.send("Most traded markets", view=MarketList(rows)) if rows else await interaction.followup.send("No open markets found.")


@tree.command(name="search", description="Find a prediction market")
@app_commands.describe(query="Words in the market's title, e.g. bitcoin")
async def search_cmd(interaction: discord.Interaction, query: str) -> None:
    await interaction.response.defer()
    rows = await PAX.search(query, 10)
    await interaction.followup.send(f"Markets matching \"{query}\"", view=MarketList(rows)) if rows else await interaction.followup.send("No open markets found.")


@tree.command(name="market", description="Show one market by its id")
async def market_cmd(interaction: discord.Interaction, market_id: str) -> None:
    await show_market(interaction, market_id)


@tree.command(name="buy", description="Buy YES or NO with any amount, optionally at your own limit price")
@app_commands.describe(market_id="The market id", side="yes or no", amount="USDT to spend", price="Optional limit price, 0.0001 to 0.9999")
@app_commands.choices(side=[app_commands.Choice(name="YES", value="yes"), app_commands.Choice(name="NO", value="no")])
async def buy_cmd(interaction: discord.Interaction, market_id: str, side: app_commands.Choice[str], amount: float, price: Optional[float] = None) -> None:
    await propose(interaction, market_id, side.value, amount, price)


@tree.command(name="connect", description="Connect your PredictAsiaX account")
async def connect_cmd(interaction: discord.Interaction) -> None:
    uid = interaction.user.id
    if uid in PENDING:
        await interaction.response.send_message("A connect link is already waiting for you. Open it, or wait 10 minutes for it to expire.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    device = await PAX.start_connect()
    PENDING.add(uid)
    view = discord.ui.View()
    view.add_item(discord.ui.Button(label="Connect PredictAsiaX", url=device["verification_uri_complete"]))
    await interaction.followup.send("Open this link, sign in to PredictAsiaX, choose your limits and approve. I will confirm here.", view=view, ephemeral=True)
    try:
        conn = await PAX.wait_connect(device, STOP)
        STORE.put(uid, conn["account_ref"], conn.get("connection_id"))
        limit = conn.get("max_notional_usdt")
        await interaction.followup.send("Connected. You can trade now." + (f" Each order can be up to {limit} USDT." if limit else ""), ephemeral=True)
    except PaxWaitAbortedError:
        pass
    except PaxError as e:
        msg = "You declined the connection." if e.code == "ACCESS_DENIED" else "The connect link expired. Use /connect again." if e.code == "DEVICE_REQUEST_EXPIRED" else error_text(e)
        await interaction.followup.send(msg, ephemeral=True)
    finally:
        PENDING.discard(uid)


@tree.command(name="disconnect", description="Make this bot forget your PredictAsiaX account")
async def disconnect_cmd(interaction: discord.Interaction) -> None:
    STORE.forget(interaction.user.id)
    await interaction.response.send_message(
        "I have forgotten your account. To end the connection itself, remove this app on predictasiax.com in Settings, Connected apps.", ephemeral=True)


@tree.command(name="positions", description="Your open positions")
async def positions_cmd(interaction: discord.Interaction) -> None:
    await interaction.response.defer(ephemeral=True)
    account = STORE.get(interaction.user.id)
    if not account:
        await interaction.followup.send("Connect your PredictAsiaX account first: /connect", ephemeral=True)
        return
    rows = await PAX.positions(account)
    if not rows:
        await interaction.followup.send("No open positions.", ephemeral=True)
        return
    lines = [f"{r.get('side')} {r.get('shares')} @ {r.get('avg_price')}  `{r.get('market_id')}`" for r in rows[:20]]
    more = f"\n...and {len(rows) - 20} more" if len(rows) > 20 else ""
    await interaction.followup.send("**Positions**\n" + "\n".join(lines) + more, ephemeral=True)


@tree.command(name="orders", description="Your open orders")
async def orders_cmd(interaction: discord.Interaction) -> None:
    await interaction.response.defer(ephemeral=True)
    account = STORE.get(interaction.user.id)
    if not account:
        await interaction.followup.send("Connect your PredictAsiaX account first: /connect", ephemeral=True)
        return
    rows = await PAX.open_orders(account)
    if not rows:
        await interaction.followup.send("No open orders.", ephemeral=True)
        return
    for o in rows[:10]:
        await interaction.followup.send(
            f"{o.get('action')} {o.get('side')} {o.get('size')} @ {o.get('price')} (filled {o.get('filled_size')})  `{o.get('market_id')}`",
            view=CancelOrder(interaction.user.id, o["id"]), ephemeral=True)


@tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
    original = getattr(error, "original", error)
    log.error("command failed", exc_info=original)
    text = error_text(original) if isinstance(original, Exception) else "Something went wrong."
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=True)
    else:
        await interaction.response.send_message(text, ephemeral=True)


@client.event
async def setup_hook() -> None:
    if GUILD_ID:
        guild = discord.Object(id=int(GUILD_ID))
        tree.copy_global_to(guild=guild)
        await tree.sync(guild=guild)
    else:
        await tree.sync()  # global commands can take a while to appear the first time


@client.event
async def on_ready() -> None:
    log.info("logged in as %s", client.user)


if __name__ == "__main__":
    try:
        client.run(TOKEN, log_handler=None)
    finally:
        STOP.set()
