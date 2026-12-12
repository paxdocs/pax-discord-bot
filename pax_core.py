"""PredictAsiaX helpers shared by the bot: markets, quotes, orders and connected accounts.

Every call goes through the official SDK (`pax-api`) with your API key. The SDK is synchronous, so
each call runs in a worker thread and never blocks the bot's event loop.

A user's account is named by the reference PredictAsiaX returned when they connected your app
(`pxu_...`). Orders for them use your API key plus `on_behalf_of=<pxu_...>`: they run on the user's
own account and balance, within the limits the user set when they approved, and your builder is
the execution builder for the fill.
"""
from __future__ import annotations

import asyncio
import math
import sqlite3
import threading
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from pax_api import PaxClient, PaxError

MIN_ORDER_USDT = 1.0  # orders below 1 USDT are refused by the API (BELOW_MIN_NOTIONAL)


def _data(res: Any) -> Any:
    return res.get("data", res) if isinstance(res, dict) else res


def pct(p: Any) -> str:
    try:
        n = float(p)
    except (TypeError, ValueError):
        return "-"
    return f"{n * 100:.1f}%" if n < 0.1 or n > 0.9 else f"{n * 100:.0f}%"


def usd(v: Any) -> str:
    try:
        n = float(v)
    except (TypeError, ValueError):
        return "-"
    if n >= 1e6:
        return f"${n / 1e6:.2f}M"
    if n >= 1e3:
        return f"${n / 1e3:.1f}K"
    return f"${n:.2f}"


def error_text(e: Exception) -> str:
    """A message for the user. The codes below are the ones a connected user can act on."""
    code = getattr(e, "code", None) or ""
    hints = {
        "BUILDER_FEE_NOT_APPROVED": "This bot charges a builder fee your account has not approved yet. Approve it on predictasiax.com in Settings, Connected apps, then try again.",
        "BUILDER_FEE_EXCEEDS_APPROVAL": "This bot's builder fee is above the maximum you approved. Raise it on predictasiax.com in Settings, Connected apps.",
        "DELEGATION_MISSING": "Your connection has ended. Use /connect to connect again.",
        "DELEGATION_SCOPE_MISMATCH": "This order is outside the limits you approved for this bot.",
        "INSUFFICIENT_BALANCE": "Your PredictAsiaX balance is too low for this order.",
        "BELOW_MIN_NOTIONAL": "Orders must be at least 1 USDT.",
        "MARKET_NOT_FOUND": "That market does not exist.",
        "RATE_LIMITED": "Too many requests right now. Please try again in a moment.",
    }
    if code in hints:
        return hints[code]
    if isinstance(e, PaxError):
        msg = str(e)
        return f"{msg} ({code})" if code and code not in msg else msg
    return "Something went wrong. Please try again."


OPEN_STATUSES = {"open", "partially_filled"}


def order_view(o: Any) -> Dict[str, Any]:
    """One order in a single shape. Live keys return `id`/`price` and upper-case values; sandbox
    keys return `order_id`/`limit_price`; a new order may come wrapped in `order`."""
    o = o.get("order", o) if isinstance(o, dict) else {}
    return {
        "id": o.get("id") or o.get("order_id"),
        "market_id": o.get("market_id"),
        "action": str(o.get("action") or "buy").upper(),
        "side": str(o.get("side") or "").upper(),
        "price": o.get("price") if o.get("price") is not None else o.get("limit_price"),
        "size": o.get("size"),
        "filled_size": o.get("filled_size"),
        "status": str(o.get("status") or "").lower(),
    }


def position_view(p: Dict[str, Any]) -> Dict[str, Any]:
    """One position in a single shape (live keys return `lots`, sandbox keys `shares`)."""
    return {
        "market_id": p.get("market_id"),
        "side": str(p.get("side") or "").upper(),
        "shares": p.get("lots") if p.get("lots") is not None else p.get("shares"),
        "avg_price": p.get("avg_price"),
    }


@dataclass
class OrderPlan:
    market_id: str
    title: str
    side: str          # "yes" | "no"
    amount: float      # USDT the user wants to spend
    price: float       # limit price
    size: float        # shares
    fills_now: bool    # whether sellers are on the book right now
    avg_price: Optional[str]
    fee_usdt: Optional[str]


class Pax:
    def __init__(self, api_key: str, client_id: str, user_agent: str):
        self.client = PaxClient(api_key=api_key, user_agent=user_agent)
        self.client_id = client_id

    async def _run(self, fn, *args, **kwargs):
        return await asyncio.to_thread(fn, *args, **kwargs)

    # ---- markets -------------------------------------------------------------------------------
    async def top_markets(self, limit: int = 8) -> List[Dict[str, Any]]:
        res = await self._run(self.client.request, "GET", "/v1/markets/top-volume", {"limit": limit * 2})
        rows = [m for m in (_data(res).get("markets") or []) if m.get("status") == "open"][:limit]
        out = []
        for m in rows:
            try:
                full = await self.market(m["id"])
                full["volume_usdt"] = m.get("volume_usdt")
                out.append(full)
            except PaxError:
                continue
        return out

    async def search(self, q: str, limit: int = 8) -> List[Dict[str, Any]]:
        res = await self._run(self.client.list_markets, q=q, limit=limit)
        return _data(res).get("markets") or []

    async def market(self, market_id: str) -> Dict[str, Any]:
        d = _data(await self._run(self.client.get_market, market_id))
        return d.get("market", d)

    @staticmethod
    def is_binary(m: Dict[str, Any]) -> bool:
        p = m.get("prices") or {}
        return isinstance(p.get("yes"), (int, float)) and isinstance(p.get("no"), (int, float))

    async def plan_buy(self, market_id: str, side: str, amount: float, price: Optional[float] = None) -> OrderPlan:
        """Prices a buy of `amount` USDT. Without `price`, it is the worst price the quote fills at
        (or the current price when no one is selling); the size keeps size x price within amount."""
        if amount < MIN_ORDER_USDT:
            raise ValueError("Orders must be at least 1 USDT.")
        m = await self.market(market_id)
        q = _data(await self._run(self.client.quote, market_id, side, amount=amount))
        fill = q.get("fill") or {}
        fills_now = float(fill.get("shares") or 0) > 0 and bool(fill.get("worst_price"))
        if price is None:
            price = float(fill["worst_price"]) if fills_now else float((m.get("prices") or {}).get(side) or 0)
        price = min(0.9999, max(0.0001, round(price, 4)))
        size = math.floor(amount / price * 100) / 100
        if size <= 0:
            raise ValueError("The amount is too small for this price.")
        return OrderPlan(market_id, m.get("title") or market_id, side, amount, price, size, fills_now,
                         fill.get("avg_price") if fills_now else None, fill.get("fee_usdt") if fills_now else None)

    # ---- trading for a connected user ---------------------------------------------------------
    async def place(self, account: str, plan: OrderPlan) -> Dict[str, Any]:
        res = await self._run(self.client.place_order, plan.market_id, plan.side, str(plan.price), str(plan.size),
                              on_behalf_of=account)
        return order_view(_data(res))

    async def positions(self, account: str) -> List[Dict[str, Any]]:
        rows = _data(await self._run(self.client.get_positions, on_behalf_of=account)).get("positions") or []
        return [position_view(p) for p in rows]

    async def open_orders(self, account: str) -> List[Dict[str, Any]]:
        res = await self._run(self.client.get_orders, status=["open", "partially_filled"], on_behalf_of=account, limit=50)
        rows = [order_view(o) for o in _data(res).get("orders") or []]
        return [o for o in rows if o["status"] in OPEN_STATUSES and o["id"]]

    async def cancel(self, account: str, order_id: str) -> None:
        await self._run(self.client.cancel_order, order_id, on_behalf_of=account)

    # ---- connecting a user (device connect: no callback URL needed) ---------------------------
    async def start_connect(self) -> Dict[str, Any]:
        return _data(await self._run(self.client.start_device_connect, self.client_id, "trade read_positions"))

    async def wait_connect(self, device: Dict[str, Any], stop: threading.Event) -> Dict[str, Any]:
        """Resolves with the connection (`account_ref`, `connection_id`, `scopes`, limits) once the
        user approves. Raises when they decline or the link expires (10 minutes)."""
        return await self._run(self.client.wait_for_connection, device, stop=stop)


class Store:
    """Which chat user is connected to which PredictAsiaX account reference. SQLite, one file."""

    def __init__(self, path: str):
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._lock = threading.Lock()
        with self._lock:
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS connections (user_id TEXT PRIMARY KEY, account_ref TEXT NOT NULL, "
                "connection_id TEXT, connected_at INTEGER NOT NULL)")
            self._db.commit()

    def get(self, user_id: Any) -> Optional[str]:
        with self._lock:
            row = self._db.execute("SELECT account_ref FROM connections WHERE user_id = ?", (str(user_id),)).fetchone()
        return row[0] if row else None

    def put(self, user_id: Any, account_ref: str, connection_id: Optional[str]) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO connections (user_id, account_ref, connection_id, connected_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET account_ref = excluded.account_ref, "
                "connection_id = excluded.connection_id, connected_at = excluded.connected_at",
                (str(user_id), account_ref, connection_id, int(time.time())))
            self._db.commit()

    def forget(self, user_id: Any) -> None:
        with self._lock:
            self._db.execute("DELETE FROM connections WHERE user_id = ?", (str(user_id),))
            self._db.commit()
