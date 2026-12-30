"""Payout bot. Keys are read only from environment variables and never reach the log."""
import asyncio
import logging
import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from tronpy import Tron
from tronpy.keys import PrivateKey, is_base58check_address
from tronpy.providers import HTTPProvider

from energy import rent
from store import Store, to_units, usdt
from worker import USDT, Rules, Worker, lock_wallet

BUTTONS = {"confirm": "Approve", "cancel": "Cancel", "check": "Check again",
           "refund": "No transfer found, refund"}
HELP = "/payout ADDRESS AMOUNT - withdraw USDT (TRC20)\n/balance - your balance"


@dataclass(frozen=True)
class Settings:
    admins: tuple
    max_payout: int
    max_day: int
    rules: Rules
    db: str
    node: str
    pause: float
    key: PrivateKey = field(repr=False)
    node_key: str = field(repr=False, default="")


def is_address(text: str) -> bool:
    try:  # tronpy raises on a typo instead of returning False
        return is_base58check_address(text)
    except (ValueError, IndexError):
        return False


def units(name: str, default: str) -> int:
    value = to_units(os.environ.get(name, default))
    if value is None:
        raise SystemExit(f"{name}: a number of zero or more, up to six decimals")
    return value


def settings_from_environment() -> Settings:
    missing = [name for name in ("BOT_TOKEN", "ADMIN_IDS", "HOT_WALLET_KEY", "TRONERGY_API_KEY")
               if not os.environ.get(name)]
    if missing:
        raise SystemExit("Missing variables: " + ", ".join(missing))
    try:
        key = PrivateKey(bytes.fromhex(os.environ["HOT_WALLET_KEY"]))
    except Exception:
        raise SystemExit("HOT_WALLET_KEY: a private key of 64 hexadecimal characters is required") from None
    try:
        admins = tuple(int(admin) for admin in os.environ["ADMIN_IDS"].split(","))
    except ValueError:
        raise SystemExit("ADMIN_IDS: numbers separated by commas are required") from None
    if_no_energy = os.environ.get("IF_NO_ENERGY", "wait")
    if if_no_energy not in ("wait", "burn"):
        raise SystemExit("IF_NO_ENERGY: wait or burn")
    return Settings(
        admins=admins, max_payout=units("MAX_PAYOUT_USDT", "100"), max_day=units("MAX_DAY_USDT", "500"),
        rules=Rules(if_no_energy, units("BURN_LIMIT_TRX", "0"), float(os.environ.get("ENERGY_WAIT_SECONDS", "180"))),
        db=os.environ.get("BOT_DB", "bot.db"), node=os.environ.get("TRON_NODE_URL", "https://tron-rpc.publicnode.com"),
        pause=float(os.environ.get("PAUSE_SECONDS", "5")), key=key, node_key=os.environ.get("TRONGRID_API_KEY", ""))


def check_volume(db: str) -> None:
    """On Railway a file outside a volume is lost with each deploy, and with it the record of what was already paid."""
    if not os.environ.get("RAILWAY_ENVIRONMENT_ID"):
        return
    volume = os.environ.get("RAILWAY_VOLUME_MOUNT_PATH")
    if not volume or not Path(db).resolve().is_relative_to(Path(volume).resolve()):
        raise SystemExit(f"BOT_DB={db} is not on a volume. Attach a Railway volume with the mount path /data, "
                         "otherwise a new deploy forgets which payouts were already sent.")


def handlers(store: Store, settings: Settings) -> Dispatcher:
    dp = Dispatcher()
    wallet = settings.key.public_key.to_base58check_address()

    @dp.message(Command("start", "help"), F.chat.type == "private")
    async def start(message: Message):
        await message.answer(HELP)

    @dp.message(Command("balance"), F.chat.type == "private")
    async def balance(message: Message):
        await message.answer(f"Balance: {usdt(store.balance(message.from_user.id))} USDT")

    @dp.message(Command("payout"), F.chat.type == "private")
    async def payout(message: Message, command: CommandObject):
        words = (command.args or "").split()
        if len(words) != 2:
            return await message.answer(HELP)
        recipient, amount = words[0], to_units(words[1])
        if not is_address(recipient) or recipient in (wallet, USDT):
            return await message.answer("This address does not work. Send a TRON address of the recipient, it starts with T.")
        if not amount:
            return await message.answer("The amount must be above zero, with up to six decimals.")
        if amount > settings.max_payout:
            return await message.answer(f"One withdrawal can be up to {usdt(settings.max_payout)} USDT.")
        request = f"{message.chat.id}:{message.message_id}"
        if store.request(request, message.from_user.id, recipient, amount, wallet) is None:
            await message.answer(f"Not enough USDT. Balance: {usdt(store.balance(message.from_user.id))} USDT")

    @dp.message(Command("credit"), F.chat.type == "private", F.from_user.id.in_(settings.admins))
    async def credit(message: Message, command: CommandObject):
        words = (command.args or "").split()
        amount = to_units(words[1]) if len(words) == 2 and re.fullmatch("[0-9]{1,15}", words[0]) else None
        if not amount:
            return await message.answer("/credit TELEGRAM_ID AMOUNT")
        user = int(words[0])
        store.credit(f"credit:{message.chat.id}:{message.message_id}", user, amount)
        logging.info("Administrator %s credited %s USDT to %s", message.from_user.id, usdt(amount), user)
        await message.answer(f"Balance of {user}: {usdt(store.balance(user))} USDT")

    @dp.message(Command("queue"), F.chat.type == "private", F.from_user.id.in_(settings.admins))
    async def queue(message: Message):
        waiting = store.in_state("requested", "queued", "renting", "signed", "refund_check", "unknown")
        for item in waiting[:20]:
            buttons = {"requested": "confirm,cancel", "queued": "cancel", "renting": "cancel", "unknown": "check,refund"}
            text = f"#{item['id']} {item['state']}: {usdt(item['units'])} USDT to {item['recipient']}. {item['note'] or ''}"
            await message.answer(text, reply_markup=keyboard(item["id"], buttons.get(item["state"], "")))
        if not waiting:
            await message.answer("No open requests")

    @dp.callback_query(F.data.regexp(r"^(confirm|cancel|check|refund):[0-9]+$"))
    async def press(query: CallbackQuery):
        action, payout_id = query.data.split(":")
        if query.from_user.id not in settings.admins:
            return await query.answer("Only an administrator can do this")
        logging.info("Administrator %s: %s, request #%s", query.from_user.id, action, payout_id)
        if action == "confirm":
            return await query.answer(store.confirm(int(payout_id), settings.max_day))
        if action == "cancel":
            return await query.answer(store.cancel(int(payout_id)))
        item = store.payout(int(payout_id))
        done = item and store.move(item, ("unknown",), "signed" if action == "check" else "refund_check")
        return await query.answer("Checking" if done else "Already handled")

    return dp


def keyboard(payout_id: int, buttons: str):
    row = [InlineKeyboardButton(text=BUTTONS[name], callback_data=f"{name}:{payout_id}")
           for name in buttons.split(",") if name]
    return InlineKeyboardMarkup(inline_keyboard=[row]) if row else None


async def deliver(bot: Bot, store: Store, pause: float = 1) -> None:
    """Sends messages from the database. After a Telegram outage or a restart they go out later."""
    while True:
        for row in store.db.execute("select * from messages where sent = 0 order by id limit 20").fetchall():
            try:
                await bot.send_message(row["chat_id"], row["text"],
                                       reply_markup=keyboard(row["payout_id"], row["buttons"] or ""))
            except (TelegramForbiddenError, TelegramBadRequest) as error:
                logging.warning("Message to %s was not delivered: %s", row["chat_id"], error)
            except TelegramAPIError as error:
                logging.warning("Message will be sent later: %s", error)
                break
            with store.saving():
                store.db.execute("update messages set sent = 1 where id = ?", (row["id"],))
        await asyncio.sleep(pause)


def work(settings: Settings, stop: threading.Event) -> None:
    provider = HTTPProvider(settings.node, api_key=settings.node_key or None)
    Worker(Store(settings.db, settings.admins), Tron(provider), settings.key, rent, settings.rules).run(
        stop.is_set, settings.pause)


async def main(bot: Bot, settings: Settings) -> None:
    wallet = settings.key.public_key.to_base58check_address()
    lock = lock_wallet(f"{settings.db}.{wallet}.lock")
    store = Store(settings.db, settings.admins)
    open_states = ("requested", "queued", "renting", "signed", "refund_check", "unknown")
    if any(item["wallet"] != wallet for item in store.in_state(*open_states)):
        raise SystemExit("The database has open requests of another wallet. Finish them with the old key first.")
    logging.info("Hot wallet %s", wallet)
    stop = threading.Event()
    worker = asyncio.create_task(asyncio.to_thread(work, settings, stop))
    messages = asyncio.create_task(deliver(bot, store))
    polling = asyncio.create_task(handlers(store, settings).start_polling(bot))
    try:  # if any of the three parts stops, the whole bot stops
        await asyncio.wait({polling, worker, messages}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stop.set()
        polling.cancel()
        messages.cancel()
        results = await asyncio.gather(polling, worker, messages, return_exceptions=True)
        lock.close()
    for problem in results:
        if isinstance(problem, Exception):
            raise problem


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx2").setLevel(logging.WARNING)  # otherwise one line for each node request
    options = settings_from_environment()
    check_volume(options.db)
    telegram = TelegramAPIServer.from_base(os.environ.get("TELEGRAM_API_URL", "https://api.telegram.org"))
    asyncio.run(main(Bot(os.environ["BOT_TOKEN"], session=AiohttpSession(api=telegram)), options))
