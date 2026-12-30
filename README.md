# USDT TRC20 Payout Bot

English | [中文](#中文) | [Русский](#русский)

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

## 中文

Telegram USDT（TRC20）提现机器人：用户申请提现，管理员点击 **Approve** 批准，机器人租用不足的波场能量，从出款钱包转出 USDT，区块最终确认后通知双方。每一步先写入数据库，重启后不会重复付款。

这是主网真实资金，请先用 1 USDT 转给自己的地址测试，并保持较低限额。复制 `.env.example` 为 `.env`，填写四个必填项（机器人令牌、管理员 ID、单独出款钱包的私钥、Tronergy API 密钥），然后运行 `docker compose up -d --build`。机器人界面为英文。能量默认向 [Tronergy](https://tronergy.io/zh/?utm_source=github&utm_medium=repo&utm_campaign=payout-bot) 租用，可在 [energy.py](energy.py) 中替换。

## Русский

Телеграм-бот для выплат USDT TRC20: пользователь просит вывод, администратор нажимает **Approve**, бот арендует недостающую энергию TRON, отправляет USDT с кошелька для выплат и сообщает, когда блок окончательный. Каждый шаг сначала записывается в базу, поэтому после перезапуска бот не платит второй раз.

Это настоящие деньги в основной сети: начните с 1 USDT на свой адрес и держите лимиты низкими. Скопируйте `.env.example` в `.env`, заполните четыре обязательных значения (токен бота, ID администраторов, ключ отдельного кошелька, API-ключ Tronergy) и запустите `docker compose up -d --build`. Интерфейс бота на английском. Энергию бот берёт у [Tronergy](https://tronergy.io/ru/?utm_source=github&utm_medium=repo&utm_campaign=payout-bot), поставщика можно заменить в [energy.py](energy.py). Нужен приём USDT или бот на русском: [aiogram-usdt-trc20](https://github.com/Tronergy/aiogram-usdt-trc20).

[MIT](LICENSE)
