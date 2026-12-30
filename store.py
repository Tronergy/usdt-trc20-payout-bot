"""Requests, balances and messages in SQLite. A payout state and its message are saved in one database transaction."""
import re
import sqlite3
import sys
import time
import uuid
from contextlib import contextmanager
from typing import Iterable, Optional

SCHEMA = """
create table if not exists deposits (
    id text primary key, user_id integer not null, units integer not null, tx text not null,
    notified integer not null default 0);
create table if not exists payouts (
    id integer primary key autoincrement, request text not null unique, user_id integer not null,
    recipient text not null, units integer not null, wallet text not null, state text not null default 'requested',
    rental_key text not null, rent_energy integer, order_id text, rental text, waiting_since real,
    txid text, signed_tx text, expiration integer, note text, created_at real not null, confirmed_at real);
create table if not exists messages (
    id integer primary key autoincrement, chat_id integer not null, text text not null,
    payout_id integer, buttons text, sent integer not null default 0);
"""

UNSIGNED = ("requested", "queued", "renting")
RETURNED = ("cancelled", "failed")
DAY = 24 * 60 * 60


def usdt(units: int) -> str:
    whole, part = divmod(units, 1_000_000)
    return f"{whole}.{part:06d}".rstrip("0").rstrip(".")


def to_units(amount: str) -> Optional[int]:
    match = re.fullmatch(r"([0-9]{1,12})(?:[.,]([0-9]{1,6}))?", amount)
    return int(match[1]) * 1_000_000 + int((match[2] or "").ljust(6, "0")) if match else None


def marks(values: Iterable) -> str:
    return ",".join("?" * len(tuple(values)))


class Store:
    def __init__(self, path: str, admins: Iterable[int] = ()):
        self.admins = tuple(admins)
        self.db = sqlite3.connect(path, timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    @contextmanager
    def saving(self):
        self.db.execute("begin immediate")
        try:
            yield
        except BaseException:
            self.db.execute("rollback")
            raise
        self.db.execute("commit")

    def payout(self, payout_id: int) -> Optional[sqlite3.Row]:
        return self.db.execute("select * from payouts where id = ?", (payout_id,)).fetchone()

    def in_state(self, *states: str) -> list:
        query = f"select * from payouts where state in ({marks(states)}) order by coalesce(confirmed_at, created_at), id"
        return self.db.execute(query, states).fetchall()

    def balance(self, user_id: int) -> int:
        came = self.db.execute("select coalesce(sum(units), 0) from deposits where user_id = ?", (user_id,))
        left = self.db.execute(
            f"select coalesce(sum(units), 0) from payouts where user_id = ? and state not in ({marks(RETURNED)})",
            (user_id, *RETURNED))
        return came.fetchone()[0] - left.fetchone()[0]

    def tell(self, chat_id: int, text: str, payout_id: Optional[int] = None, buttons: str = "") -> None:
        row = (chat_id, text, payout_id, buttons)
        self.db.execute("insert into messages (chat_id, text, payout_id, buttons) values (?, ?, ?, ?)", row)

    def tell_admins(self, text: str, payout_id: Optional[int] = None, buttons: str = "") -> None:
        for admin in self.admins:
            self.tell(admin, text, payout_id, buttons)

    def credit(self, deposit_id: str, user_id: int, units: int) -> None:
        """Adds an amount to a user balance. The same deposit_id counts once."""
        with self.saving():
            self.db.execute("insert or ignore into deposits (id, user_id, units, tx, notified) values (?, ?, ?, 'manual', 1)",
                            (deposit_id, user_id, units))

    def request(self, request: str, user_id: int, recipient: str, units: int, wallet: str) -> Optional[int]:
        """Reserves the amount and creates a request. None: not enough balance. request stops one message counting twice."""
        with self.saving():
            known = self.db.execute("select id from payouts where request = ?", (request,)).fetchone()
            if known:
                return known[0]
            if units <= 0 or units > self.balance(user_id):
                return None
            payout_id = self.db.execute(
                "insert into payouts (request, user_id, recipient, units, wallet, rental_key, created_at)"
                " values (?, ?, ?, ?, ?, ?, ?)",
                (request, user_id, recipient, units, wallet, str(uuid.uuid4()), time.time())).lastrowid
            self.tell(user_id, f"Request #{payout_id}: {usdt(units)} USDT to {recipient}. "
                               "The amount is reserved, waiting for approval.")
            self.tell_admins(f"Request #{payout_id}: {usdt(units)} USDT to {recipient}, user {user_id}.",
                             payout_id, "confirm,cancel")
        return payout_id

    def confirm(self, payout_id: int, day_limit: int) -> str:
        with self.saving():
            payout = self.payout(payout_id)
            if payout is None or payout["state"] != "requested":
                return "Already handled"
            spent = self.db.execute(
                f"select coalesce(sum(units), 0) from payouts where confirmed_at > ? and state not in ({marks(RETURNED)})",
                (time.time() - DAY, *RETURNED)).fetchone()[0]
            if spent + payout["units"] > day_limit:
                return f"The daily limit is {usdt(day_limit)} USDT, {usdt(spent)} is already approved"
            self.db.execute("update payouts set state = 'queued', confirmed_at = ? where id = ?",
                            (time.time(), payout_id))
        return "Approved"

    def cancel(self, payout_id: int) -> str:
        """Cancels a payout until the transfer is signed. After that it cannot be cancelled."""
        payout = self.payout(payout_id)
        if payout and self.move(payout, UNSIGNED, "cancelled",
                                user=f"Request #{payout_id} is cancelled. {usdt(payout['units'])} USDT is back on your balance."):
            return "Cancelled"
        return "Too late to cancel"

    def move(self, payout: sqlite3.Row, before: Iterable[str], after: str, user: str = "", admins: str = "",
             buttons: str = "", **fields) -> bool:
        """Changes the state unless something else changed it first."""
        before, fields = tuple(before), {"state": after, **fields}
        with self.saving():
            changed = self.db.execute(
                f"update payouts set {', '.join(f'{name} = ?' for name in fields)}"
                f" where id = ? and state in ({marks(before)})", (*fields.values(), payout["id"], *before)).rowcount
            if changed and user:
                self.tell(payout["user_id"], user)
            if changed and admins:
                self.tell_admins(admins, payout["id"], buttons)
        return bool(changed)

    def hold(self, payout: sqlite3.Row, note: str, buttons: str = "") -> None:
        """Saves what the payout waits for. Administrators hear about the same reason once."""
        if payout["note"] != note:
            self.move(payout, (payout["state"],), payout["state"], note=note,
                      admins=f"Payout #{payout['id']} is waiting. {note}", buttons=buttons)


if __name__ == "__main__":  # python store.py bot.db 123456789 25.5
    path, user_id, amount = sys.argv[1:]
    credit = to_units(amount)
    if not credit:
        sys.exit("Amount: a number above zero, up to six decimals")
    store = Store(path)
    store.credit(f"manual:{uuid.uuid4()}", int(user_id), credit)
    print(f"Balance {user_id}: {usdt(store.balance(int(user_id)))} USDT")
