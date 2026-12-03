# Turnstone Gateway

Get a message on your phone when a Turnstone agent needs your approval, finishes or fails, and answer from Discord or Telegram.

## The problem

AI agents run for a long time and stop whenever they need a person to approve a tool call. If you are not looking at the browser, the work just waits. You also do not notice when a job fails or when the model server is down. Turnstone Gateway sends those events to your messaging app and lets you answer there.

It is an independent companion service: it talks to the Turnstone API like any other client and does not change your Turnstone installation.

## Features

- Approval requests with **Approve**, **Deny** and **Always approve** buttons.
- Notifications when a job finishes or fails, a session is stuck, or Turnstone or the model backend is down.
- Commands: `/status`, `/sessions`, `/new`, `/send`, `/mute`, `/unmute`, `/help`, and for bot admins `/admin`, `/approvals`, `/config`, `/reload`.
- Discord and Telegram, with several bots per platform if needed.
- Allowlist per bot, optionally combined with the account links stored in Turnstone.
- Optional per-person Turnstone tokens, so each decision is recorded under the person who made it.
- The gateway never approves or denies anything by itself. There is no timeout that decides for you.
- Audit log of decisions and commands.
- Optional short summaries of long messages through [PhraserAI](https://github.com/MikeAlmogy/phraserai).

## Tested setup

**Requirements:** Docker with Docker Compose, a running Turnstone installation with an API token, and a Discord and/or Telegram bot.

**How it was tested:** deployed through [Dockge](https://github.com/louislam/dockge) on TrueNAS SCALE `27.0.0-RC.1`, against one Turnstone installation, with an image built on that machine. It has not been tested through the built-in apps interface of TrueNAS SCALE.

> **Security warning:** whoever controls an allowed chat account can approve actions your agents take. Protect those accounts, keep the allowlist short and the tokens private. The `/health` port has no authentication; do not expose it to the internet.

## Quick start (Docker Compose)

Create a folder with these two files.

`compose.yaml`

```yaml
services:
  turnstone-gateway:
    image: mikealmogy/turnstone-gateway:${TG_IMAGE_TAG}
    container_name: turnstone-gateway
    restart: unless-stopped
    user: "${TG_UID}:${TG_GID}"
    read_only: true
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    tmpfs: ["/tmp"]
    env_file: .env
    volumes:
      - ./config:/config:ro
      - ./data:/data
    ports:
      - "${TG_PORT}:8787"
```

`.env`

```ini
TG_IMAGE_TAG=2.0.2
TG_UID=3000
TG_GID=3000
TG_PORT=8787

# Turnstone API token (required)
TS_TOKEN=

# Fill in the channel(s) you enable in config/config.yaml
DISCORD_TOKEN=
TELEGRAM_TOKEN=
# Numeric Telegram user ids allowed to talk to the bot, comma separated
TELEGRAM_AUTH_USER_ID=

# Optional: PhraserAI summaries. Empty means off.
PHRASER_URL=
PHRASER_TOKEN=
```

Then:

1. Create the folders `config` and `data`. The user in `TG_UID` / `TG_GID` must be able to write to `data`.
2. Copy [`config/config.example.yaml`](https://github.com/MikeAlmogy/turnstone-gateway/blob/main/config/config.example.yaml) to `config/config.yaml`.
3. In that file set `turnstone.url`, enable `discord` and/or `telegram`, and put your numeric user id in `bot_admin_id`. A bot without an admin does not start. For Discord also set `room_id` and `allowed_user_ids`.
4. Fill in the tokens in `.env`. Create a Telegram bot with `@BotFather`, or a Discord bot in the Discord developer portal and invite it with the `applications.commands` scope.
5. Run `docker compose up -d` and open `http://<server>:8787/health`.

In Telegram each user has to open the bot and press **Start** once.

## Settings

Values that differ between installations, and all secrets, can be kept in `.env`:

| Variable | Meaning |
| --- | --- |
| `TG_IMAGE_TAG` | Image version. |
| `TG_UID`, `TG_GID` | User the container runs as. |
| `TG_PORT` | Host port for `/health`. |
| `TS_TOKEN` | Turnstone API token. Starting sessions and sending messages needs write access. |
| `DISCORD_TOKEN` | Discord bot token. |
| `TELEGRAM_TOKEN` | Telegram bot token. |
| `TELEGRAM_AUTH_USER_ID` | Telegram users allowed to talk to the bot. Empty means the Telegram channel does not start. |
| `PHRASER_URL`, `PHRASER_TOKEN` | Optional PhraserAI address and token. |

Behaviour is set in `config/config.yaml`: the Turnstone address and TLS check, the channels and bots, which notifications are sent, which health checks run, and PhraserAI options. The example file is commented.

If your Turnstone uses a self-signed certificate, set `verify_tls` to the path of its CA file. Setting it to `false` also works, but then the connection is not verified.

## Who may use it

Each channel has an `identity_source`: `allowlist` (the ids in your settings), `directory` (ids linked to a user in Turnstone; the gateway token needs the `admin.users` permission) or `both`.

With one person the gateway token is enough. With several, set `turnstone.user_tokens_dir` and mount a read-only folder with one Turnstone token file per person. A person without a token cannot answer approvals.

## Answering approvals

- **Approve** runs that one call. It asks for a second tap when the Turnstone judge recommended denying.
- **Deny** refuses that one call.
- **Always approve** also creates a lasting rule for that tool and always asks for a second tap.

The first answer wins, whether it comes from the browser or from a chat app.

## Known limitations

- **Deny**, **Always approve** (including the second tap) and a late tap on an answered request were tested only against a simulated Turnstone.
- A real Turnstone outage, a message from an unknown Telegram user and a network cut while sending to Discord were also not tested live.
- **Always approve** applies to the whole tool, not to one command. Approving `bash` this way allows every later `bash` command.
- Sessions cannot be stopped, closed or resumed from chat. Use the browser.
- The gateway token needs write access to Turnstone.
- Telegram group chats are ignored; the bot works in private chats.

## TODO list

Planned, with no defined timeline:

- 2.1: delegated rights for **Always approve**.
- 2.2: web administration interface.
- 2.3: AI administration of the gateway itself, through a built-in MCP server (not Turnstone sessions or approvals).

## Security notes

- Tokens are read from environment variables or secret files, never from `config.yaml`.
- The container in the example runs unprivileged, read-only and without Linux capabilities.
- Message text of `/new` and `/send` is not written to the audit log.
- Notifications pass through Discord or Telegram servers, and may contain parts of your agents' work.

## Full user guide

All commands, buttons and mute behaviour: [docs/COMMANDS.md](docs/COMMANDS.md).

Words used in this project: a **channel** is the platform (Discord or Telegram), a **bot** is one connection to it, and a **room** is a text room inside a Discord server.

## Build from source

```
docker build -t turnstone-gateway:local .
```

To use your own build, set `image: turnstone-gateway:local` in `compose.yaml`.

## Tests

```
pip install ".[dev]"
python3 -m pytest
```

The code is in `src/`. Docker Hub image: `mikealmogy/turnstone-gateway`.

## License

MIT, Copyright (c) 2026 Mike Almogy. Free to use, modify and share. If you build on Turnstone Gateway, a mention of the original project is appreciated.

## Credits

This document was written by MikeAlmogy and Claude (Anthropic).
