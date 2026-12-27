# Operating the Bot

Keys and custody, transactions, logs and updates of a running bot. The
[README](../README.md) covers installation and configuration.

## Signing Keys

- `XIAN_BOT_WALLET_KEY` (required): 32 random bytes as 64 hex characters, e.g.
  `python3 -c "import secrets; print(secrets.token_hex(32))"`. Users' wallet
  private keys are stored in `dat/global.db` encrypted with
  XChaCha20-Poly1305 under this key, bound to the Telegram user id, and so are
  the master seeds of their accounts. The bot
  refuses to start unless the key opens every stored wallet. Losing this key
  makes every stored wallet unrecoverable, so back it up separately from the
  database.
  Telegram reports anonymous admins, posts by channels and forwarded channel
  posts under the shared user IDs `1087968824`, `136817688` and `777000`. These
  have no wallet, since anyone could spend it. A database from an earlier
  release may hold wallets with a balance under these IDs; move those funds.
- `XIAN_BOT_FAUCET_PRIVKEY` (optional): private key of the `/testnet claim`
  faucet wallet. Without it, claims are refused. The faucet's `chain_id` is
  discovered from `testnet_node` unless set in `plg/testnet/cfg/testnet.json`.

`/backup` archives contain only encrypted wallets: `.env`, dotfiles, any
configured `*_FILE` secret and your own account backups are excluded.

Older revisions committed a faucet private key in `plg/testnet/cfg/testnet.json`.
Treat that key as public: move any funds to a newly generated faucet key.

## Accounts on a Strict Network

A strict network takes only post-quantum accounts. An address there can receive
at once, but it can send only after its keys are registered, which costs 4,096
chi (8.192 XIAN). The bot does this for its users:

1. Whoever uses the bot or gets a tip has an address. The bot makes its keys
   offline, so this costs nothing. The master seed is stored in the table
   `accounts` of `dat/global.db`, encrypted like the wallets.
2. The first command that spends registers the account. Your operator account
   pays the fee, and then the command does what the user asked. The user waits
   about three seconds, once.

### Your Operator Account

Use an account only for this purpose, for example one from
[`xian-wallet`](https://github.com/xian-technology/xian-wallet-cli). Register it,
fund it, and store its encrypted **active** backup outside the bot directory.
Never put its master or recovery backup on the server. Then set:

- `XIAN_BOT_OPERATOR_ACTIVE_BACKUP_FILE`: path of the encrypted active backup
- `XIAN_BOT_OPERATOR_BACKUP_PASSWORD`, or a file in
  `XIAN_BOT_OPERATOR_BACKUP_PASSWORD_FILE`: its password

Without them the bot starts, and addresses can receive. Whoever wants to spend
for the first time hears that you have to finish the setup, and you get a
message. Each account costs you about 8.9 XIAN: the fee and your transfer.

### Limits

The settings are in `plg/accounts/cfg/accounts.json`:

| Setting | Default | Meaning |
| --- | --- | --- |
| `pay` | `true` | `false` pays for nobody; open accounts keep working |
| `per_day` | `20` | accounts in any 24 hours, for all users together |
| `reserve` | `50` | XIAN that stay in your operator account |
| `min_balance` | `1` | XIAN a user must have before you pay |

You pay at most once for a user, and only if the command would work. Nobody can
take the money out, because an address without a registered account cannot send.
If a limit is reached, users hear when to try again and keep their funds, and
you get one message a day. `/accounts` shows you how many accounts you paid for
and what is left.

A payment is stored before it is sent. If the bot or the node stops in between,
the next command of the user continues with the same transaction.

### Old Addresses

An old wallet row stays in the database. If the network lists its address for
an upgrade, the bot keeps the address and registers new keys for it at the first
spend. The address pays the fee from its own balance. Every other user with an
old wallet gets a new address.

The network closes this upgrade one day. After that nobody can move what is left
at an old address, so send `/accounts upgrade` to the bot before. It upgrades the
listed addresses of all users, also of those who no longer use the bot. You can
repeat it at any time.

### Backups

A backup without a user's account cannot give access to that address, even with
the wallet key. Run `/backup` often, and after restoring an older archive tell
users to check `/address` before they deposit.

Keys belong to one chain ID. If `testnet_node` is another strict network, its
addresses can receive and claim there, but not send, because your operator account
does not exist there.

## Accounts You Prepared

Set `XIAN_BOT_ACTIVE_BACKUP_DIR` and `XIAN_BOT_BACKUP_PASSWORD` if you registered
accounts for users yourself. Each user needs a row in the table `wallets`, and an
encrypted active backup named with the lowercase address and `.json`. The bot
requires a synced node and an account record that matches the backup, so refresh
the backup after a key rotation. If a file is missing, this user cannot use the
wallet. Users without a row get an account from the bot on a strict network, and
an error on any other.

The faucet accepts `XIAN_BOT_FAUCET_ACTIVE_BACKUP_FILE` with
`XIAN_BOT_FAUCET_BACKUP_PASSWORD`. Remove its old signing key then.

For an old backup without a policy marker, set `XIAN_ACCOUNT_POLICY_VERSION` to
the confirmed policy of the chain (`1` or `2`). With `2` the bot also refuses a
node that says otherwise.

## Transactions and Charts

Transaction commands report success after a finalized receipt confirms execution.
When the SDK cannot determine admission but has a submitted hash, the bot can
still check its receipt. A confirmation timeout retains the hash so the user can
look it up before trying again. The bot shares an
HTTP session across SDK clients and closes it during shutdown. Chart image
rendering with Kaleido 1.x requires Chrome; install it with
`uv run plotly_get_chrome` before enabling chart commands.

`price` and `chart` read pair-filtered candles from the node's BDS `dex_candles`
query (`dex_candles.py`) and follow its cursor across the requested time window.
`price` reports when there were no trades in the last 24 hours, even if the
selected window includes older trades.
The configured node must run with BDS enabled. Pair and token symbols come
from BDS GraphQL.

## Logs

Run `uv sync` before starting the PM2 profile: `start.sh` uses the existing
`.venv/bin/python` to run `run_bot.py`. The entrypoint configures logging before
loading the bot and captures failed imports and fatal runtime exceptions with an
incident ID, exception type, and bounded frame locations. It does not record
exception payloads, source lines or local variables. A missing Python interpreter
cannot produce an application log; inspect `pm2 describe tg-bot` for failed
process starts and rerun `uv sync`.

Lines use `UTC timestamp | LEVEL | tg-bot/component | message | context`.
`log/bot.log` is the current file. The single bot process rotates **hourly or at
50 MiB**, keeps at most **250 MiB** of its owned files, and expires segments by
the oldest record's age after **7 days**. A restart recovers active segment age
from its first timestamp instead of refreshing old records' retention. Cleanup
runs at startup, rotation, and every 60 seconds while idle; normal writes use
cached size/time metadata without directory scans. One complete active-file
allowance is reserved inside the total budget, so archives use at most 200 MiB.
Size retention may shorten history below seven days.

Only `bot.log`, `bot.<digits>.log`, and legacy Loguru timestamp names such as
`2026-11-03_12-30-00_123456.log` belong to this policy. Other files are left alone.
Existing oversized or expired owned legacy files are removed on startup. Keep
this directory dedicated to one bot process. Records are single-line, escape
Unicode control/format characters, and are bounded to 16 KiB in files; oversized
records carry a truncation marker. Integer context is bounded before formatting.
New log directories and files use owner-only permissions.

The supplied PM2 profile forces application file logging and discards duplicate
PM2 stdout/stderr files, so use `tail -F log/bot.log` instead of `pm2 logs` for
application diagnostics. Standalone runs also emit to stderr. PM2's own supervisor
log is managed separately by the host and is **not bounded by this application**.
The host owner must apply a separate retention policy to that daemon log.
Use the inspectable [dedicated-account logrotate template and deployment
instructions](../deploy/README.md): seven-day maximum archive age, 50 MiB rotation
threshold and four retained archives, with scheduled checks while idle. This is
not a hard quota between scheduled checks. No host changes or global PM2 module
installation are performed by starting the bot. Historical PM2 application files
are not deleted automatically; archive or remove them after stopping the old profile.

Database diagnostics include only the statement type and argument count, never
SQL text or values. Update and error diagnostics use handler/update and incident
IDs rather than message text, chat/user state or wallet material. Admin error
notifications use the same safe metadata. Third-party service logs preserve the
component, level, HTTP method/status where available, and exception type/frame
locations; request URLs and bodies are never forwarded. Bundled plugin exception
logs and transaction diagnostics use the same safe metadata, including at
`LOG_LEVEL=DEBUG`. Do not add private keys, tokens or user message bodies
to plugin log messages or context fields.

## Updating

Your settings are in files that an update can change, and Git refuses to update a
file you edited. Save them first and put them back afterwards. `git status` shows
the files you edited; add those that are missing here.

```bash
pm2 stop tg-bot
tar -cf ../tg-bot-settings.tar cfg/global.json plg/{buybot,manage}/cfg/*.json
git checkout -- cfg/global.json plg/{buybot,manage}/cfg/*.json
git pull origin main
tar -xf ../tg-bot-settings.tar
uv sync
pm2 restart tg-bot
```

The restored files replace the new ones, so look at `git diff` for settings that
the release changed. Review release notes for configuration or schema changes, and run the test
suite before restarting.
