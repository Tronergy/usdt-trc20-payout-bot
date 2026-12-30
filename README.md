# USDT TRC20 Payout Bot

A Telegram bot that pays out USDT on TRON. A user asks for a withdrawal, you press Approve, and the bot rents the missing TRON energy, sends the USDT from your payout wallet and reports back when the block is final.

Made by [Tronergy](https://tronergy.io/?utm_source=railway&utm_medium=template&utm_campaign=payout-bot), a TRON energy rental service. The bot orders energy from us. To use another provider, replace the function `rent` in [energy.py](energy.py).

**This moves real money on TRON mainnet.** Start with 1 USDT to your own address and keep the limits low.

## What you need

| Variable | What it is |
| --- | --- |
| `BOT_TOKEN` | Token from [@BotFather](https://t.me/BotFather) |
| `ADMIN_IDS` | Telegram user IDs that may approve payouts, separated by commas |
| `HOT_WALLET_KEY` | Private key of a separate wallet, 64 hexadecimal characters |
| `TRONERGY_API_KEY` | API key from your [Tronergy account](https://dash.tronergy.io/signup?utm_source=railway&utm_medium=template&utm_campaign=payout-bot) |

Put only as much USDT into this wallet as you could lose if the server is broken into, plus a few TRX for bandwidth. Top up the Tronergy balance with a small amount first: it is prepaid and cannot be withdrawn.

Optional: `MAX_PAYOUT_USDT` (100), `MAX_DAY_USDT` (500), `IF_NO_ENERGY` (`wait` or `burn`), `BURN_LIMIT_TRX` (0), `ENERGY_WAIT_SECONDS` (180), `TRON_NODE_URL`, `TRONGRID_API_KEY`. See [.env.example](.env.example).

## First payout

1. Every administrator and every user sends `/start` to the bot once. Telegram does not let a bot write first.
2. The log shows `Hot wallet T...`. Send your USDT and a few TRX there.
3. An administrator sends `/credit TELEGRAM_ID 1` to give a user a balance.
4. The user sends `/payout ADDRESS 1`.
5. The administrator presses **Approve**.

| Command | Who | What it does |
| --- | --- | --- |
| `/balance` | user | Shows the balance |
| `/payout ADDRESS AMOUNT` | user | Asks for a withdrawal and reserves the amount |
| `/credit TELEGRAM_ID AMOUNT` | administrator | Adds to a balance in the bot. It sends nothing on TRON |
| `/queue` | administrator | Lists open requests with their buttons |

## Why it does not pay twice

The state of each payout is saved before every step, in a SQLite file on the volume at `/data`. The energy order has one idempotency key, saved before the first request. The signed transfer is saved before the broadcast, so after a crash the bot sends the same transfer again, and the network executes it once. If a transfer expired and cannot be found, the bot stops that payout and asks an administrator.

This protection lives on the volume. Never delete the volume while requests are open, never run two copies with the same wallet, and do not send from this wallet by hand while a payout is running. On Railway the bot refuses to start without a volume.

## Run it elsewhere

```sh
cp .env.example .env && chmod 600 .env   # fill in the four required values
docker compose up -d --build
```

## Tests

The tests need no Telegram, no TRON network, no Tronergy account and no money. They use local stand-ins and need Node.js 22 or newer, once:

```sh
python3.12 -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt pytest
git clone https://github.com/Tronergy/tronergy-packages .mocks && git -C .mocks checkout -q e3ed0a6
npm ci --prefix .mocks --ignore-scripts
python -m pytest
docker build -t tron-payout-bot . && IMAGE=tron-payout-bot python -m pytest test_container.py
```

One test stops the bot after every database write and every answer, restarts it, and checks that the recipient got the money exactly once. The container test kills the image right after the broadcast and starts a new container on the same volume, as a redeploy does. On 30 December 2026 all 36 tests passed, the container test included. We have not run the bot with the real Telegram or with real money.

## Not included

No identity check, no AML check, no automatic deposits and no answer to whether you need a licence. You approve each payout yourself. An example that credits incoming USDT is in [aiogram-usdt-trc20](https://github.com/Tronergy/aiogram-usdt-trc20) (Russian comments).

[MIT](LICENSE)
