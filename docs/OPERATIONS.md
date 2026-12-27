# Operating the Bot

Keys and custody, transactions, logs and updates of a running bot. The
[README](../README.md) covers installation and configuration.

## Signing Keys

- `XIAN_BOT_WALLET_KEY` (required): 32 random bytes as 64 hex characters, e.g.
  `python3 -c "import secrets; print(secrets.token_hex(32))"`. Users' wallet
  private keys are stored in `dat/global.db` encrypted with
  XChaCha20-Poly1305 under this key, bound to the Telegram user id. The bot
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

`/backup` archives contain only encrypted wallets: `.env`, dotfiles and any
configured `*_FILE` secret are excluded.

Older revisions committed a faucet private key in `plg/testnet/cfg/testnet.json`.
Treat that key as public: move any funds to a newly generated faucet key.

## Hybrid Accounts

Set `XIAN_BOT_ACTIVE_BACKUP_DIR` and `XIAN_BOT_BACKUP_PASSWORD` to require encrypted hybrid active credentials for existing custody rows. Each file is named with its recorded lowercase address and the `.json` suffix. Register each address before selecting this mode. When loading a hybrid wallet for deposits, tips or signing, the bot requires a synced node on the backup chain and a committed account record matching the active backup. Refresh the backup after a key rotation. Missing files prevent signing and this mode disables automatic legacy wallet creation. The bot checks the configured node’s committed account policy before issuing a legacy address. On a strict network it requires an existing registered hybrid account, its custody row and its active backup. New users require operator provisioning. The faucet independently accepts `XIAN_BOT_FAUCET_ACTIVE_BACKUP_FILE` with `XIAN_BOT_FAUCET_BACKUP_PASSWORD`. Remove its legacy signing key when configuring a hybrid credential.

For a historical credential without a wire-policy marker, set `XIAN_ACCOUNT_POLICY_VERSION` to the confirmed chain policy (`1` or `2`). A native credential generated for policy 2 carries its own marker. Keep the offline master and recovery material separate from the active signer.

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
