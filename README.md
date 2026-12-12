# PredictAsiaX Discord trading bot

A Discord bot for PredictAsiaX prediction markets, with slash commands. Anyone in your server
can browse markets; a member who connects their own PredictAsiaX account can buy, see positions
and cancel orders. Orders run on the member's own account and balance, within the limits they
approved; your builder is the execution builder for every fill.

- `/markets`, `/search`, `/market`: browse, with a menu to pick a market
- Quick-buy buttons on every market, and `/buy` with an optional limit price; each order is
  confirmed privately to the member who asked
- `/connect`: a link to approve on predictasiax.com (no callback URL, no passwords in Discord)
- `/positions`, `/orders` with cancel buttons, `/disconnect`

Account replies (connect, positions, orders, order confirmations) are ephemeral: only that
member sees them.

## Setup

1. **Create the bot.** In the [Discord Developer Portal](https://discord.com/developers/applications),
   create an application, add a bot and copy its token. Invite it to your server with the scopes
   `bot` and `applications.commands`. It needs no privileged intents.
2. **Get an API key and an app.** In the [Builder Portal](https://builder.predictasiax.com), create
   an app (you get a `client_id`, `app_...`) and an API key with the scopes `markets:read`,
   `orders:create`, `orders:cancel` and `portfolio:read`. No redirect URI is needed: the bot uses
   device connect.
3. **Run it.** Python 3.10 or later.

   ```bash
   python -m venv .venv && . .venv/bin/activate
   pip install -r requirements.txt
   cp .env.example .env   # then fill it in
   python bot.py
   ```

Set `DISCORD_GUILD_ID` while you develop: commands then appear in that server at once. Without
it they are registered globally, which can take a while the first time.

## Environment

| Variable | |
|---|---|
| `DISCORD_BOT_TOKEN` | Your bot's token. |
| `DISCORD_GUILD_ID` | Optional. Your server's id, for instant command registration. |
| `PAX_API_KEY` | Your API key. |
| `PAX_CLIENT_ID` | Your app's `client_id`. |
| `DB_PATH` | SQLite file that maps Discord members to connected accounts (`bot.sqlite3`). |
| `QUICK_AMOUNTS_USDT` | Amounts on the quick-buy buttons (`5,10,25`). |
| `MAX_ORDER_USDT` | The largest order the bot accepts. Each member's own limits also apply. |

## How connecting works

`/connect` asks PredictAsiaX for a device link and shows it to the member. They open it, sign
in, set the limits the bot may trade within, and approve. The bot polls for the result and
stores the account reference (`pxu_...`) for that member. Orders then go out with your API key
and `on_behalf_of=pxu_...`. A member who removes the app on predictasiax.com (Settings,
Connected apps) is disconnected on the next request.

## Builder fee

If you set a builder fee in the Builder Portal, each member has to approve it before your
orders for them go through. Until they do, orders return `BUILDER_FEE_NOT_APPROVED` and the bot
tells them where to approve it.

## Files

| File | |
|---|---|
| `bot.py` | Slash commands, menus, buttons, the connect flow |
| `pax_core.py` | Markets, quotes, orders and the connection store, on the [`pax-api`](https://pypi.org/project/pax-api/) SDK |

## Docs

- [Builders guide](https://docs.predictasiax.com/builders): app connections, builder fees, scopes
- [Device connect](https://docs.predictasiax.com/connect-device)
- [Error codes](https://docs.predictasiax.com/errors)

## License

MIT
