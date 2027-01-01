# Changelog

The headings set the next version, see the
[changelog rules](https://github.com/xian-technology/xian-meta/blob/main/docs/REPO_CONVENTIONS.md#changelog).
Earlier releases are on [GitHub](https://github.com/xian-technology/xian-tg-bot/releases).

## Unreleased

## 0.4.0 - 2027-01-01

### Added

- `/simulate` shows the estimated fee in XIAN and the network's fee mode.

### Fixed

- Old addresses can enroll and spend without fees on free metered networks.
  On paid networks the bot checks both enrollment and the first call’s
  budget before taking a fee.
- A failed receipt lookup no longer shows the operator's RPC URL in chat.
  The reply keeps the transaction hash so the user can check it before retrying.
- Token imports and DEX pair discovery stop on a repeated GraphQL cursor
  before processing the same page again.
- `/tokens` refuses invalid ticker and precision settings. `/balance` still
  works with a bad saved precision and lists the native currency first
  even after a ticker change. Tokens without a text symbol are skipped.
- `/tip` explains when a replied-to message has no user to pay. It used to
  stop with an error.
- `/send`, `/tip`, `/rain`, `/bless` and `/lottery` ask for a contract name
  when several tokens share a ticker. They could spend the first matching
  token. Tickers saved in lowercase now work for payments too.

## 0.3.0 - 2026-12-28

### Added

- On a network that takes only post-quantum accounts, everybody gets an account
  of their own that receives and spends at once. Nobody registers it or pays for
  it: its first transaction carries the keys and costs the same as any other.
  Before, the operator had to prepare each user's account by hand. Old wallets
  stay in the database.
- If the network lists a user's old address for the upgrade, the bot keeps the
  address and gives it new keys at the first spend. The address pays the fee
  itself. The new command `/accounts upgrade` does this for all users, also for
  those who never come back, before the network closes the upgrade.
- `/lottery show` posts your running lotteries again. If their message was
  deleted, nobody could end them and the deposit stayed locked.
- `TG_TOKEN_FILE` reads the bot token from a file, as documented.

### Changed

- The plugin `event` is gone. It kept a connection to the node and read every
  transaction, but nothing used it.
- `buybot` and `manage` come without chats, topics and users. The files named those
  of a real group. If your bot uses them, save both files before you update and put
  them back afterwards, see [Updating](docs/OPERATIONS.md#updating). In a restored
  `buybot.json`, `watched_contracts` must name `con_dex`.
- `manage` does nothing until `thread_id` and `allowed_user_list` are set. Without
  a topic it deleted every message outside topics.
- `con_multisend` spends from the account that calls it. Before, a contract that a
  user called could spend what was left of the user's allowance. This counts from
  your next deployment of the contract; one that is on the chain stays as it is.
- `admin_tg_id` in `cfg/global.json` is empty, and the bot does not start until
  you set it. The file named a real account, which became administrator of every
  bot whose owner missed the line.
- The bot checks its settings before it starts and names each wrong one. A
  second bot on the same wallets refuses to start: both could carry out one
  payment command.
- `/send` pays names from the current name registry (XSC-006) and shows the
  full account.
- Anonymous group admins, channels and bots no longer get a wallet, because
  strangers share these identities. `/tip` and `/rain` leave them out.

### Fixed

- `/send` and `/testnet send` failed for accounts from
  `XIAN_BOT_ACTIVE_BACKUP_DIR` as soon as the recipient was an address.
- A payment whose answer from the node got lost was shown as failed, which
  invited a second payment. The bot now looks up what happened to it.
- A lottery is posted even if the node or Telegram failed after the deposit.
  Without its message nobody could end it, and the deposit stayed locked.
- When the node fails, chats no longer read its address, which can contain an
  access key.
- Settings can be saved when the temporary folder is on another file system.
- Token names from the chain are shown as plain text. A token could place its
  own link in messages of the bot.
- About one start in forty left some command without an answer until the next
  restart, because its plugin shared a place with one that reads all messages.
- The bot starts even if the administrator has never written to it or Telegram
  refuses the start message.
- Uploading a broken plugin was reported as success. The answer now names the
  error.
- After a broken upload the corrected file was ignored, because its plugin was
  no longer loaded.
- `/address/{telegram_id}` answers a failed lookup with an error. It returned
  the first letter of the database's message as the address, marked as success.
- `/backup` copies each database as of one moment, also while the bot writes to
  it. It names files it could not read, and an archive
  that Telegram refuses, for example for its size, stays on the disk as the
  message says.
- A command gets an answer if the node cannot be reached. Most commands that
  need a wallet stayed silent then.
- Buy alerts watch the current DEX, `con_dex`. They also come back after the
  node was away for more than half a minute, which ended them until a restart.
- Feedback that contains `<` reaches the administrator.
