# xian-tg-bot

[![CI](https://github.com/xian-technology/xian-tg-bot/actions/workflows/validate.yml/badge.svg)](https://github.com/xian-technology/xian-tg-bot/actions/workflows/validate.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

`xian-tg-bot` is the Telegram bot for Xian. In a chat, people check balances, send and tip
tokens, look up prices and charts, trade on the DEX and join lotteries.

It is also a framework: every command is a plugin, so you can switch features off or write
your own. It builds on
[`python-telegram-bot`](https://github.com/python-telegram-bot/python-telegram-bot) and
adds plugin discovery, a FastAPI web layer, SQLite storage and configuration.

> The bot holds the private keys of its users' wallets, encrypted on the server. Whoever
> runs it is responsible for those funds. Read [Signing keys](docs/OPERATIONS.md#signing-keys)
> before you start one.

## Overview

```mermaid
flowchart LR
  Telegram["Telegram updates"] --> Bot["TelegramBot runtime"]
  Bot --> Plugins["Plugin registry"]
  Plugins --> Chain["Xian chain plugins"]
  Plugins --> Market["Market and DEX plugins"]
  Plugins --> Admin["Admin plugins"]
  Plugins --> Web["FastAPI web routes"]
  Config["Global and plugin config"] --> Plugins
  Chain --> Node["Xian node"]
```

| Group | Plugins |
| --- | --- |
| Wallet and chain | `balance`, `address`, `send`, `tip`, `rain`, `simulate`, `submit`, `approve`, `tokens`, `tokenomics` |
| Markets and DEX | `price`, `chart`, `trend`, `buy`, `sell`, `cex`, `buybot` |
| Network and data | `active`, `api`, `testnet`, `backup`, `update` |
| Operator | `accounts`, `admin`, `manage`, `shutdown`, `logfile`, `debug`, `error`, `feedback` |
| Community | `lottery`, `bless`, `start`, `help`, `about`, `all` |

## Quick Start

You need Python 3.14, [`uv`](https://docs.astral.sh/uv/), a bot token from Telegram's
[BotFather](https://t.me/BotFather), and a Xian node with BDS for prices and charts.

The bot uses the SDK and account packages from sibling checkouts:

```bash
git clone https://github.com/xian-technology/xian-contracting.git
git clone https://github.com/xian-technology/xian-py.git
git clone https://github.com/xian-technology/xian-tg-bot.git
cd xian-tg-bot
uv sync
```

Create the key that encrypts the stored wallets, and keep a backup of it apart from the
database. If it is lost, no stored wallet can be recovered:

```bash
umask 077
python3 -c "import secrets; print(secrets.token_hex(32))" > /path/outside/the/bot/wallet-key
```

Create a `.env` file:

```env
TG_TOKEN=your_bot_token
XIAN_BOT_WALLET_KEY_FILE=/path/outside/the/bot/wallet-key
LOG_LEVEL=INFO
LOG_INTO_FILE=true
```

Set your Telegram ID and the node in `cfg/global.json`, then start the bot:

```bash
uv run python run_bot.py
```

## Configuration

Secrets come from the environment and never from a tracked file. Each secret `NAME` is read
from the variable `NAME` or from the file named in `NAME_FILE`. Setting both is an error.
Prefer the file, outside the bot directory, with mode `0600`.

| Variable | Meaning |
| --- | --- |
| `TG_TOKEN` | bot token from Telegram |
| `XIAN_BOT_WALLET_KEY` | required: 32 random bytes as 64 hex characters, which encrypt the stored wallets |
| `XIAN_BOT_FAUCET_PRIVKEY` | optional: wallet that pays `/testnet claim`; without it, claims are refused |
| `XIAN_BOT_ACTIVE_BACKUP_DIR`, `XIAN_BOT_BACKUP_PASSWORD` | optional: sign with [accounts that you prepared](docs/OPERATIONS.md#accounts-you-prepared) |
| `LOG_LEVEL` | `DEBUG`, `INFO`, `WARNING` or `ERROR` |
| `LOG_INTO_FILE` | also write `log/bot.log` |

Global settings are in `cfg/global.json`:

```json
{
  "admin_tg_id": 123456789,
  "webserver_host": "127.0.0.1",
  "webserver_port": 5001,
  "xian": {
    "node": "http://127.0.0.1:26657",
    "graph_ql": "http://127.0.0.1:5000/graphql",
    "explorer": "http://127.0.0.1:8080",
    "chain_id": "your-chain-id"
  }
}
```

Put your own Telegram user ID into `admin_tg_id`. The bot does not start without it,
because this account may use the administrator commands.

Keep `webserver_host` on loopback. The web API has no login, and `/address/{telegram_id}`
maps a Telegram user to their wallet address. Bind another host (`0.0.0.0`, or `::` for
IPv6) only behind a proxy or firewall that restricts access.

Each plugin may have its own settings in `plg/<plugin>/cfg/<plugin>.json`, with keys such as
`handle`, `description`, `category`, `aliases`, `dependency`, `blacklist` and `whitelist`.

### Plugins with Special Settings

- **`accounts`** gives the listed
  [old addresses](docs/OPERATIONS.md#old-addresses) of all users their new keys, before the
  network closes this upgrade.
- **`/buy` and `/sell`** trade through the helper contract named in `contract`. When the
  user confirms, the bot quotes the trade and signs a price limit widened by
  `slippage_percent`: `max_input` for a buy, `min_out` for a sell. The trade reverts if the
  price has moved past it.
- **`/send`** accepts an address, a contract or an XSC-006 name such as `alice`. It asks the
  contract in `name_registry` (`plg/send/cfg/send.json`, by default `con_nameservice`), pays
  the account behind the name at once and shows the name with the full account. If the name
  is free or the registry does not answer, nothing is paid.
- **`/send`, `/tip`, `/rain`, `/bless` and `/lottery`** match tickers in your token list
  without regard to case. If two tokens share a ticker, choose the contract from
  `/tokens list`, for example `/send con_gold 5 alice`. Omitting the token spends XIAN.
- **`buybot`** posts buys on the DEX. It starts without a chat: send `/buybot start` in
  each group or topic that wants them.
- **`manage`** keeps one topic for chosen users and deletes the messages of others there;
  group admins may always write. Set `thread_id` and `allowed_user_list` in
  `plg/manage/cfg/manage.json`. As long as one of them is `null`, it does nothing.
- **`/rain` and `/bless`** pay through [`con_multisend`](plg/rain/res/con_multisend.py). It
  spends only from the account that calls it.
- **`/lottery`** works with [`con_tg_lottery`](plg/lottery/res/con_tg_lottery.py), not with
  the library's `con_lottery`, whose commit and reveal steps it does not implement. Check
  the deployed source and `contract` in `plg/lottery/cfg/lottery.json` before you enable it.
  Keep the setting unchanged until all rounds are settled: changing it moves no balances
  and no pending rounds.

## Running in Production

Use PM2 (`npm install -g pm2`), and run `uv sync` first:

```bash
chmod +x start.sh
pm2 start pm2.config.json
tail -F log/bot.log
pm2 save && pm2 startup     # start again after a reboot
```

To update, follow [Updating](docs/OPERATIONS.md#updating): your settings are in files that
an update can change. Read the release notes for changes to settings or the database
first.

[docs/OPERATIONS.md](docs/OPERATIONS.md) covers keys, accounts, how transactions are
confirmed, and logs and their retention.

## Writing a Plugin

1. Create `plg/<feature>/<feature>.py` with a class that inherits `TGBFPlugin`.
2. Describe it in an optional `MANIFEST`, or let the framework derive one from the
   configuration.
3. Register handlers, jobs and web routes through the helper methods of `TGBFPlugin`.
4. Add tests under `tests/` and stub outside services.

[plg/README.md](plg/README.md) has a complete example and all patterns.

## Principles

- **A feature is a plugin.** Commands, handlers, web routes and scheduled jobs live in an
  isolated folder under `plg/`.
- **Async first.** Handlers, jobs and storage are coroutines, on `asyncio` and `aiosqlite`.
- **One process.** Plugins can serve FastAPI routes through `WebAppWrapper`, beside
  Telegram. Run only one bot per data directory.
- **Fee checks.** `/simulate` displays the estimated execution fee in XIAN
  alongside the chi used. The bot checks the full signed budget before
  [upgrading an old address](docs/OPERATIONS.md#old-addresses).
- **Success means finalized.** A transaction command reports success only after a finalized
  receipt. If confirmation fails, check the transaction hash in the explorer before
  trying again. The chat shows the failure type and keeps the node URL private.
- **No secrets in logs.** Diagnostics never contain keys, tokens or message text.

## Key Directories

- `run_bot.py`, `main.py` — entrypoint, runtime and lifecycle
- `plugin.py` — `TGBFPlugin`, manifests and decorators
- `plg/` — the plugins, one folder each
- `custody.py`, `credentials.py`, `wallet_crypto.py` — stored wallets, secrets and
  encryption
- `account_keys.py`, `upgrade.py` — accounts on a strict network, and the upgrade of old
  addresses
- `transactions.py`, `dex_trade.py`, `dex_quote.py`, `dex_candles.py` — chain and DEX
  access
- `kv_store.py` — key-value storage of plugins. Files are UTF-8 JSON (`.kv`), and each write
  replaces the file atomically.
- `web.py` — FastAPI wrapper that plugins extend
- `logging_setup.py` — startup diagnostics and bounded logs
- `cfg/`, `res/` — global settings and shared assets
- `deploy/` — log rotation for the PM2 daemon
- `pm2.config.json`, `start.sh` — production process
- `tests/` — async test suite

## Validation

```bash
uv run pytest
uv run ruff check .
uv run mypy
```

To test transactions against a local node:

```bash
uv run python scripts/tx_smoke.py --rpc-url http://127.0.0.1:26657 \
  --chain-id xian-localnet-1 --private-key "$FUNDED_LOCAL_PRIVATE_KEY"
```

## Related Docs

- [AGENTS.md](AGENTS.md) — guidance for AI agents and contributors
- [plg/README.md](plg/README.md) — how to write a plugin
- [docs/OPERATIONS.md](docs/OPERATIONS.md) — keys, custody, transactions, logs and updates
- [deploy/README.md](deploy/README.md) — log rotation for the PM2 daemon
- [`xian-py`](https://github.com/xian-technology/xian-py) — the SDK the bot uses

## License

MIT, see [LICENSE](LICENSE).
