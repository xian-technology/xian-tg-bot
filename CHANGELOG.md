# Changelog

The headings set the next version, see the
[changelog rules](https://github.com/xian-technology/xian-meta/blob/main/docs/REPO_CONVENTIONS.md#changelog).
Earlier releases are on [GitHub](https://github.com/xian-technology/xian-tg-bot/releases).

## Unreleased

### Changed

- `/send` pays names from the current name registry (XSC-006) and shows the
  full account.
- Anonymous group admins, channels and bots no longer get a wallet, because
  strangers share these identities. `/tip` and `/rain` leave them out.

### Fixed

- Token names from the chain are shown as plain text. A token could place its
  own link in messages of the bot.
