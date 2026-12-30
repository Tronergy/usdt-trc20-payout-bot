"""One payout at a time: energy, signature, save, broadcast, final block.

A new transfer is built only from the states queued and renting. A signed transfer can only be sent again unchanged,
with the same transaction ID, so the network never executes it twice.
"""
import json
import logging
import sqlite3
import time
from dataclasses import dataclass
from typing import Callable

from tronpy import Tron
from tronpy.exceptions import TransactionNotFound, TvmError
from tronpy.keys import PrivateKey, to_hex_address
from tronpy.proto import calculate_raw_data_hex, calculate_txid_from_raw_data

from energy import MINIMUM, Rental
from store import Store, usdt

USDT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
TRANSFER = "a9059cbb"  # transfer(address,uint256)
TRANSFER_BYTES = 345
# Public nodes can be minutes apart, so "not found" is only trusted after this margin.
EXPIRY_MARGIN_MS = 15 * 60_000


@dataclass(frozen=True)
class Rules:
    if_no_energy: str = "wait"  # or burn
    burn_limit_sun: int = 0
    energy_wait: float = 180


def lock_wallet(path: str) -> sqlite3.Connection:
    """Stops a second process for the same wallet. The lock is released when the process ends."""
    lock = sqlite3.connect(path, timeout=0, isolation_level=None)
    try:
        lock.execute("begin exclusive")
    except sqlite3.OperationalError:
        raise SystemExit(f"Another process already serves this wallet: {path} is locked") from None
    return lock


class Worker:
    def __init__(self, store: Store, tron: Tron, key: PrivateKey, rent: Callable[..., Rental], rules: Rules,
                 now: Callable[[], float] = time.time):
        self.store, self.tron, self.key, self.rent, self.rules, self.now = store, tron, key, rent, rules, now
        self.wallet = key.public_key.to_base58check_address()

    def step(self) -> bool:
        """Moves the oldest payout one step. False: nothing to do."""
        for states, action in ((("signed", "refund_check"), self.follow), (("renting", "queued"), self.prepare)):
            waiting = self.store.in_state(*states)
            if waiting:
                action(waiting[0])
                return True
        return False

    def prepare(self, payout: sqlite3.Row) -> None:
        call = f"{to_hex_address(payout['recipient'])[2:]:0>64}{payout['units']:064x}"
        try:
            needed = self.tron.trigger_constant_contract(
                self.wallet, USDT, "transfer(address,uint256)", call)["energy_used"]
        except TvmError:
            return self.store.hold(payout, "The network would reject this transfer. Check that the wallet has enough USDT "
                                           "and that the recipient address is right.", "cancel")
        resources = self.tron.get_account_resource(self.wallet)
        prices = {item["key"]: item.get("value", 0) for item in self.tron.get_chain_parameters()}
        missing = max(0, needed - resources.get("EnergyLimit", 0) + resources.get("EnergyUsed", 0))
        bandwidth = max(resources.get("freeNetLimit", 0) - resources.get("freeNetUsed", 0),
                        resources.get("NetLimit", 0) - resources.get("NetUsed", 0))
        cost = 0 if bandwidth >= TRANSFER_BYTES else TRANSFER_BYTES * prices["getTransactionFee"]
        trx = self.tron.get_account(self.wallet).get("balance", 0)

        if missing and trx >= cost:
            payout = self.order_energy(payout, missing)
            burn = missing * prices["getEnergyFee"]
            if not self.may_burn(payout, burn):
                return None
            cost += burn
        if trx < cost:
            return self.store.hold(payout, "The wallet has too little TRX for the network fee.", "cancel")
        return self.sign(payout, call, needed * prices["getEnergyFee"] * 6 // 5)

    def order_energy(self, payout: sqlite3.Row, missing: int) -> sqlite3.Row:
        """Orders the missing energy or reads the order. The size is saved before the first request and never changes."""
        if payout["state"] == "queued":
            energy = max(MINIMUM, missing * 101 // 100)
            self.store.move(payout, ("queued",), "renting", rent_energy=energy, waiting_since=self.now())
            payout = self.store.payout(payout["id"])
        if payout["state"] != "renting" or payout["rental"] in ("delivered", "failed"):
            return payout
        rental = self.rent(self.wallet, payout["rent_energy"], payout["rental_key"], payout["order_id"])
        if (rental.order_id, rental.state) != (payout["order_id"], payout["rental"]):
            self.store.move(payout, ("renting",), "renting", order_id=rental.order_id, rental=rental.state)
            payout = self.store.payout(payout["id"])
        if rental.state == "failed":
            self.store.hold(payout, f"The energy rental failed: {rental.reason}.", "cancel")
        if rental.state == "refused":
            self.store.hold(payout, f"The energy provider answered: {rental.reason}. The bot repeats the same request.", "cancel")
        return self.store.payout(payout["id"])

    def may_burn(self, payout: sqlite3.Row, burn: int) -> bool:
        late = payout["state"] == "renting" and self.now() - payout["waiting_since"] > self.rules.energy_wait
        if payout["state"] != "renting" or not (late or payout["rental"] == "failed"):
            return False
        if self.rules.if_no_energy == "burn" and burn <= self.rules.burn_limit_sun:
            return True
        if not payout["note"]:
            self.store.hold(payout, "The wallet lacks energy. The payout continues when the energy arrives.",
                            "cancel")
        return False

    def sign(self, payout: sqlite3.Row, call: str, fee_limit: int) -> None:
        transaction = (self.tron.get_contract(USDT).functions.transfer(payout["recipient"], payout["units"])
                       .with_owner(self.wallet).fee_limit(fee_limit).build())
        # The node sent these bytes and this ID. Compute both here, or a bad node could get another transfer signed.
        raw = transaction.to_json()["raw_data"]
        expected = {"owner_address": to_hex_address(self.wallet), "contract_address": to_hex_address(USDT),
                    "data": TRANSFER + call, "call_value": 0, "call_token_value": 0, "token_id": 0}
        if (raw["contract"][0]["parameter"]["value"] != expected
                or transaction.raw_data_hex != calculate_raw_data_hex(raw)
                or transaction.txid != calculate_txid_from_raw_data(raw)):
            raise ValueError("The node returned a different transfer, refusing to sign it")
        signed = transaction.sign(self.key).to_json()
        if self.store.move(payout, ("queued", "renting"), "signed", txid=signed["txID"], signed_tx=json.dumps(signed),
                           expiration=signed["raw_data"]["expiration"], note=None):
            self.broadcast(self.store.payout(payout["id"]))

    def broadcast(self, payout: sqlite3.Row) -> None:
        answer = self.tron.provider.make_request("wallet/broadcasttransaction", json.loads(payout["signed_tx"]))
        if not answer.get("result") and answer.get("code") != "DUP_TRANSACTION_ERROR":
            reason = answer.get("code") or answer.get("Error") or "no reason given"
            self.store.hold(payout, f"The node refused transfer {payout['txid']}: {reason}. The bot checks if it is "
                                    "already in a block.")

    def follow(self, payout: sqlite3.Row) -> None:
        number, txid = payout["id"], payout["txid"]
        # Time first, then the search. Otherwise the transfer could enter a block between the two questions.
        final_time = self.tron.get_latest_solid_block()["block_header"]["raw_data"]["timestamp"]
        try:
            receipt = self.tron.get_solid_transaction_info(txid)
        except TransactionNotFound:
            receipt = None
        amount, link = usdt(payout["units"]), f"https://tronscan.org/#/transaction/{txid}"
        here = (payout["state"],)
        if receipt and receipt.get("result") == "FAILED":
            reason = receipt["receipt"].get("result", "FAILED")
            self.store.move(payout, here, "failed", note=reason,
                            user=f"Payout #{number} did not go through. {amount} USDT is back on your balance.",
                            admins=f"Payout #{number} failed: {reason}. The USDT stayed in the wallet and the amount is back "
                                   f"on the user balance. {link}")
        elif receipt and receipt["receipt"].get("result") == "SUCCESS":
            self.store.move(payout, here, "paid", note=None, user=f"Payout #{number}: {amount} USDT sent. {link}",
                            admins=f"Payout #{number} is complete. {link}")
        elif receipt:
            self.unknown(payout, "The node gave an unclear answer")
        elif final_time <= payout["expiration"] + EXPIRY_MARGIN_MS:
            if payout["state"] == "signed" and self.now() * 1000 < payout["expiration"]:
                self.broadcast(payout)
        elif payout["state"] == "refund_check":
            self.store.move(payout, here, "cancelled",
                            user=f"Payout #{number} did not go through. {amount} USDT is back on your balance.")
        else:
            self.unknown(payout, "The transfer expired and the node does not see it in a block")

    def unknown(self, payout: sqlite3.Row, reason: str) -> None:
        self.store.move(payout, (payout["state"],), "unknown", note=reason, buttons="check,refund",
                        admins=f"Payout #{payout['id']} stopped. {reason}. Check the transaction ID on another node or on "
                               f"Tronscan: https://tronscan.org/#/transaction/{payout['txid']}")

    def run(self, stopped: Callable[[], bool], pause: float) -> None:
        failures = 0
        while not stopped():
            try:
                self.step()
                failures = 0
            except Exception as error:  # the state is saved, the next step starts from it
                failures += 1
                logging.warning("Trying again in %s s: %s: %s", pause, type(error).__name__, error)
                if failures == 10:
                    with self.store.saving():
                        self.store.tell_admins(f"Payouts are stuck after ten errors in a row: {type(error).__name__}. "
                                               "See the bot log.")
            time.sleep(pause)
