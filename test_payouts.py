"""Needs no network, no Telegram and no money. The TRON node and the provider API are stand-ins from .mocks (see README)."""
import asyncio
import hashlib
import json
import logging
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx2
import pytest
from aiogram.methods import GetMe
from aiohttp import web
from tronpy import Tron
from tronpy.keys import PrivateKey, to_hex_address
from tronpy.proto import calculate_raw_data_hex, calculate_txid_from_raw_data
from tronpy.providers import HTTPProvider

import energy
from bot import check_volume, is_address, settings_from_environment
from store import Store, to_units
from worker import USDT, Rules, Worker, lock_wallet

HERE = Path(__file__).parent
MOCKS = Path(os.environ.get("MOCKS", HERE / ".mocks"))
# Public test keys from tronergy-packages. Never send real money to them.
KEY = hashlib.sha256(b"tronergy-packages test sender").hexdigest()
KEY_WITHOUT_RENTAL = hashlib.sha256(b"tronergy-packages test sender without energy").hexdigest()
API_KEY = "omk_test0000.local"
HOLDER, NEWCOMER = "TPjjvMwjPoDC32V2dGDYTkLH4E5LAtBZ6C", "TB7mhtkvfhsRBRhe5FuRa4tFXSEyGDe4eA"
USER, ADMIN, OTHER_ADMIN = 777, 1, 2
AMOUNT = 12_500_000


class Crash(BaseException):
    """The process died: no code after this line ran."""


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def ask(url, body=None, headers=None, method="POST"):
    request = urllib.request.Request(url, json.dumps(body or {}).encode() if method == "POST" else None,
                                     {"content-type": "application/json", **(headers or {})}, method=method)
    with urllib.request.urlopen(request, timeout=3) as answer:
        return json.load(answer)


class Front(ThreadingHTTPServer):
    """Sits in front of both servers and links them: ordered energy shows up on the wallet."""
    def restart(self):
        self.orders, self.arrived, self.own, self.late = [], {}, 0, False


class Handler(BaseHTTPRequestHandler):
    def forward(self):
        body = self.rfile.read(int(self.headers.get("content-length") or 0))
        api = self.path.startswith("/api")
        headers = {name: self.headers[name] for name in ("content-type", "x-api-key") if self.headers[name]}
        request = urllib.request.Request((self.server.api if api else self.server.node) + self.path, body or None,
                                         headers, method=self.command)
        try:
            with urllib.request.urlopen(request, timeout=2) as answer:
                status, data = answer.status, answer.read()
        except urllib.error.HTTPError as error:
            status, data = error.code, error.read()
        except Exception:  # no answer, drop the connection
            status, data = None, b""
        if self.path.endswith("/execute"):
            order = json.loads(body)
            self.server.orders.append(order)
            if status in (200, 202) or status is None:
                self.server.arrived[order["idempotencyKey"]] = order["payload"]["energy_amount"]
        if status and self.path.endswith("/getaccountresource"):
            resources = json.loads(data)
            came = 0 if self.server.late else sum(self.server.arrived.values())
            resources["EnergyLimit"] = self.server.own + came
            data = json.dumps(resources).encode()
        if status is None:
            self.close_connection = True
            return self.connection.shutdown(socket.SHUT_RDWR)
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = forward

    def log_message(self, *args):
        pass


def start(command, port, probe, **environment):
    process = subprocess.Popen(command, stdout=subprocess.DEVNULL, env={**os.environ, **environment})
    for _ in range(100):
        try:
            ask(f"http://127.0.0.1:{port}{probe}", method="GET")
            return process
        except OSError:
            time.sleep(0.1)
    process.terminate()
    raise RuntimeError(f"Did not start: {command}")


@pytest.fixture(scope="session")
def front():
    node_port, api_port = free_port(), free_port()
    node = start([str(MOCKS / "node_modules/.bin/tron-mock-node"), "--port", str(node_port)], node_port,
                 "/__mock/requests")
    api = start(["node", str(MOCKS / "tests/mock-api.mjs")], api_port, "/api/__log", PORT=str(api_port))
    server = Front(("127.0.0.1", 0), Handler)
    server.node, server.api = f"http://127.0.0.1:{node_port}", f"http://127.0.0.1:{api_port}"
    server.url = f"http://127.0.0.1:{server.server_port}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    for process in (node, api):
        process.terminate()
        process.wait()


class Bench:
    def __init__(self, front, folder):
        self.front, self.path, self.shift = front, str(folder / "bot.db"), 0
        self.store = Store(self.path, (ADMIN, OTHER_ADMIN))
        self.reset()

    def reset(self, key=KEY, trx="100", usdt="1000", real_energy=1_000_000):
        """real_energy is what the wallet has on the network. The bot sees front.own plus what was rented."""
        self.front.restart()
        ask(f"{self.front.api}/api/__fail", {"times": 0})
        self.key = PrivateKey(bytes.fromhex(key))
        self.wallet = self.key.public_key.to_base58check_address()
        self.control("reset", accounts={self.wallet: {"trx": trx, "usdt": usdt, "energy": real_energy},
                                        HOLDER: {"usdt": "1"}})
        self.worker = self.new_worker()

    def control(self, action, **body):
        return ask(f"{self.front.node}/__mock/{action}", body)

    def new_worker(self, rules=Rules()):
        tron = Tron(HTTPProvider(self.front.url, timeout=3))
        return Worker(Store(self.path, (ADMIN, OTHER_ADMIN)), tron, self.key, energy.rent, rules,
                      lambda: time.time() + self.shift)

    def credit(self, units=100_000_000, user=USER):
        with self.store.saving():
            self.store.db.execute("insert into deposits (id, user_id, units, tx) values (?, ?, ?, 'x')",
                                  (os.urandom(8).hex(), user, units))

    def ask_payout(self, recipient=HOLDER, units=AMOUNT, confirm=True):
        payout_id = self.store.request(os.urandom(8).hex(), USER, recipient, units, self.wallet)
        if confirm:
            assert self.store.confirm(payout_id, 10**12) == "Approved"
        return payout_id

    def steps(self, count=8, blocks=True):
        for _ in range(count):
            self.worker.step()
            if blocks:
                self.block()

    def block(self):
        self.control("mine")
        self.control("solidify")

    def much_later(self):
        """The expiry and the margin have passed, and the network made a final block meanwhile."""
        self.shift += 3600
        self.control("time", ms=int((time.time() + self.shift) * 1000))
        self.block()

    def state(self, payout_id):
        return self.store.payout(payout_id)["state"]

    def got(self, address=HOLDER):
        before = 1_000_000 if address == HOLDER else 0
        return self.worker.tron.get_contract(USDT).functions.balanceOf(address) - before

    def sent(self):
        requests = ask(f"{self.front.node}/__mock/requests", method="GET")
        return [item["body"]["txID"] for item in requests if item["path"] == "wallet/broadcasttransaction"]

    def receipt(self, payout_id):
        return self.worker.tron.get_solid_transaction_info(self.store.payout(payout_id)["txid"])

    def messages(self, chat=ADMIN):
        return [row["text"] for row in self.store.db.execute("select text from messages where chat_id = ?", (chat,))]


@pytest.fixture
def bench(front, tmp_path, monkeypatch):
    monkeypatch.setenv("TRONERGY_API_KEY", API_KEY)
    monkeypatch.setenv("TRONERGY_API_URL", f"{front.url}/api")
    monkeypatch.setattr(energy, "_client", None)
    made = Bench(front, tmp_path)
    made.credit()
    return made


def test_normal_payout(bench):
    payout_id = bench.ask_payout()
    bench.steps()
    payout = bench.store.payout(payout_id)
    assert payout["state"] == "paid" and bench.got() == AMOUNT and bench.store.balance(USER) == 87_500_000
    assert [order["idempotencyKey"] for order in bench.front.orders] == [payout["rental_key"]]
    assert bench.front.orders[0]["payload"]["energy_amount"] == 64_927  # 64,285 plus a margin of 1%
    assert "energy_fee" not in bench.receipt(payout_id)["receipt"]
    assert len(set(bench.sent())) == 1
    assert bench.messages(USER)[-1].startswith(f"Payout #{payout_id}: 12.5 USDT sent")


def test_paid_only_after_the_final_block(bench):
    payout_id = bench.ask_payout()
    bench.steps(blocks=False)
    bench.control("mine")
    bench.steps(blocks=False)
    assert bench.state(payout_id) == "signed"
    bench.control("solidify")
    bench.steps(1)
    assert bench.state(payout_id) == "paid"


def test_recipient_without_usdt_needs_twice_the_energy(bench):
    payout_id = bench.ask_payout(NEWCOMER)
    bench.steps()
    assert bench.state(payout_id) == "paid" and bench.got(NEWCOMER) == AMOUNT
    assert bench.front.orders[0]["payload"]["energy_amount"] == 131_587


def test_own_energy_is_used_first(bench):
    bench.front.own = 64_285
    first = bench.ask_payout()
    bench.steps()
    assert bench.state(first) == "paid" and bench.front.orders == []
    bench.front.own = 64_285 + 20_000
    second = bench.ask_payout()
    bench.steps()
    assert bench.state(second) == "paid" and bench.front.orders[0]["payload"]["energy_amount"] == 44_727


def test_a_small_rest_is_rented_as_the_minimum(bench):
    bench.front.own = 60_000
    bench.ask_payout()
    bench.steps()
    assert bench.front.orders[0]["payload"]["energy_amount"] == 32_000 and bench.got() == AMOUNT


def test_failed_rental_waits_and_can_be_cancelled(bench):
    bench.reset(KEY_WITHOUT_RENTAL)
    bench.front.late = True
    payout_id = bench.ask_payout()
    bench.steps()
    assert bench.state(payout_id) == "renting" and bench.sent() == [] and len(bench.front.orders) == 1
    assert sum("The energy rental failed: ENERGY_NOT_DELIVERED" in text for text in bench.messages()) == 1
    assert bench.store.cancel(payout_id) == "Cancelled"
    bench.front.own = 1_000_000
    bench.steps()
    assert bench.sent() == [] and bench.store.balance(USER) == 100_000_000


def test_failed_rental_continues_with_energy_from_elsewhere(bench):
    bench.reset(KEY_WITHOUT_RENTAL)
    bench.front.late = True
    payout_id = bench.ask_payout()
    bench.steps()
    bench.front.own = 65_000
    bench.steps()
    assert bench.state(payout_id) == "paid" and bench.got() == AMOUNT and len(bench.front.orders) == 1


def test_late_energy_is_waited_for(bench):
    bench.front.late = True
    payout_id = bench.ask_payout()
    bench.steps()
    assert bench.sent() == [] and len(bench.messages()) == 1
    bench.shift += 200
    bench.steps()
    assert bench.state(payout_id) == "renting" and bench.sent() == []
    assert sum("The wallet lacks energy" in text for text in bench.messages()) == 1
    bench.front.late = False
    bench.steps()
    assert bench.state(payout_id) == "paid" and len(bench.front.orders) == 1 and bench.got() == AMOUNT


@pytest.mark.parametrize("limit, paid", [(6_428_500, True), (6_428_499, False)])
def test_burning_only_when_allowed_and_within_the_limit(bench, limit, paid):
    bench.reset(real_energy=0)
    bench.front.late = True
    bench.worker = bench.new_worker(Rules("burn", limit, 180))
    payout_id = bench.ask_payout()
    bench.steps()
    assert bench.sent() == []  # the time is not up yet
    bench.shift += 200
    bench.steps()
    assert (bench.state(payout_id) == "paid") is paid and bench.got() == (AMOUNT if paid else 0)
    if paid:
        assert bench.receipt(payout_id)["receipt"]["energy_fee"] == 6_428_500


def test_refused_order_is_repeated_with_the_same_key(bench):
    ask(f"{bench.front.api}/api/__fail", {"times": 2, "status": 402, "error": "INSUFFICIENT_BALANCE"})
    payout_id = bench.ask_payout()
    bench.steps()
    assert bench.state(payout_id) == "paid" and bench.got() == AMOUNT
    assert len(bench.front.orders) == 3 and len({order["idempotencyKey"] for order in bench.front.orders}) == 1
    assert sum("INSUFFICIENT_BALANCE" in text for text in bench.messages()) == 1


def test_lost_answer_to_an_order_buys_once(bench):
    ask(f"{bench.front.api}/api/__fail", {"times": 1, "lost": "answer"})
    payout_id = bench.ask_payout()
    bench.steps()
    assert bench.state(payout_id) == "paid" and bench.got() == AMOUNT
    assert len(bench.front.orders) == 2 and len({order["idempotencyKey"] for order in bench.front.orders}) == 1


@pytest.mark.parametrize("fault", ["timeout_after_accept", "timeout_before_accept", "server_busy", "duplicate", "http_429"])
def test_unclear_broadcast_never_makes_a_second_transfer(bench, fault):
    bench.control("fault", path="wallet/broadcasttransaction", type=fault)
    payout_id = bench.ask_payout()
    for _ in range(8):
        try:
            bench.worker.step()
        except Exception:
            assert bench.state(payout_id) == "signed"  # the ID is saved before the broadcast
    bench.block()
    bench.steps()
    assert bench.state(payout_id) == "paid" and bench.got() == AMOUNT and len(set(bench.sent())) == 1


def test_another_transfer_from_the_node_is_not_signed(bench, monkeypatch):
    """The node returns a transfer of all TRX to a stranger and hides the right USDT call in the memo. Its ID is valid."""
    post = httpx2.AsyncClient.post

    async def swapped(client, *args, **kwargs):
        answer = await post(client, *args, **kwargs)
        if not kwargs["url"].endswith("getsignweight"):
            return answer
        raw, data = json.loads(json.dumps(kwargs["json"]["raw_data"])), answer.json()
        raw["data"] = raw["contract"][0]["parameter"]["value"]["data"]
        raw["contract"] = [{"type": "TransferContract", "parameter": {
            "type_url": "type.googleapis.com/protocol.TransferContract",
            "value": {"owner_address": to_hex_address(bench.wallet), "to_address": to_hex_address(NEWCOMER),
                      "amount": 99_000_000}}}]
        data["transaction"]["transaction"].update(raw_data_hex=calculate_raw_data_hex(raw),
                                                  txID=calculate_txid_from_raw_data(raw))
        return httpx2.Response(200, json=data, request=answer.request)

    payout_id = bench.ask_payout()
    with monkeypatch.context() as patch:
        patch.setattr(httpx2.AsyncClient, "post", swapped)
        bench.worker.step()
        with pytest.raises(ValueError, match="different transfer"):
            for _ in range(5):
                bench.worker.step()
    assert bench.store.payout(payout_id)["signed_tx"] is None and bench.sent() == []
    bench.steps()
    assert bench.state(payout_id) == "paid" and bench.got() == AMOUNT


def test_wrong_admin_ids_are_named(monkeypatch):
    for name, value in (("BOT_TOKEN", "9:x"), ("ADMIN_IDS", "1,@me"), ("HOT_WALLET_KEY", KEY), ("TRONERGY_API_KEY", API_KEY)):
        monkeypatch.setenv(name, value)
    with pytest.raises(SystemExit, match="ADMIN_IDS"):
        settings_from_environment()


def test_lost_transfer_stops_the_payout_until_an_admin_decides(bench):
    bench.control("fault", path="wallet/broadcasttransaction", type="drop_after_accept", times=50)
    payout_id = bench.ask_payout()
    bench.steps(4)
    assert bench.state(payout_id) == "signed"
    bench.much_later()
    bench.steps(4)
    assert bench.state(payout_id) == "unknown" and bench.got() == 0 and bench.store.balance(USER) == 87_500_000
    assert bench.store.cancel(payout_id) == "Too late to cancel"
    assert len(set(bench.sent())) == 1 and "stopped" in bench.messages()[-1]
    next_one = bench.ask_payout(NEWCOMER)
    bench.steps(1)
    assert bench.state(next_one) != "queued"  # a stopped payout does not block the queue
    bench.store.move(bench.store.payout(payout_id), ("unknown",), "refund_check")
    bench.steps(3)
    assert bench.state(payout_id) == "cancelled" and bench.store.balance(USER) == 87_500_000


def test_refund_button_finds_a_transfer_that_was_paid(bench):
    payout_id = bench.ask_payout()
    bench.steps(blocks=False)
    bench.block()
    bench.store.move(bench.store.payout(payout_id), ("signed",), "unknown")
    bench.store.move(bench.store.payout(payout_id), ("unknown",), "refund_check")
    bench.steps(1)
    assert bench.state(payout_id) == "paid" and bench.got() == AMOUNT and bench.store.balance(USER) == 87_500_000


def test_node_that_is_behind_does_not_stop_or_repeat_the_payout(bench):
    payout_id = bench.ask_payout()
    bench.steps(blocks=False)
    bench.control("mine", count=5)
    bench.control("solidify")
    bench.control("lag", blocks=5)
    bench.steps(3, blocks=False)
    assert bench.state(payout_id) == "signed"
    bench.control("lag", blocks=0)
    bench.steps(1)
    assert bench.state(payout_id) == "paid" and bench.got() == AMOUNT and len(set(bench.sent())) == 1


def crash_after(monkeypatch, count):
    """Kills the work after event number count: a database write, a node answer or a provider answer."""
    events = {"left": count}

    def event():
        events["left"] -= 1
        if events["left"] == 0:
            raise Crash

    saving, post, rent = Store.saving, httpx2.AsyncClient.post, energy.rent

    async def node_answered(*args, **kwargs):
        answer = await post(*args, **kwargs)
        event()
        return answer

    def rent_answered(*args):
        rental = rent(*args)
        event()
        return rental

    class Saving:
        def __init__(self, store):
            self.inner = saving(store)

        def __enter__(self):
            return self.inner.__enter__()

        def __exit__(self, *problem):
            self.inner.__exit__(*problem)
            if problem[0] is None:
                event()

    monkeypatch.setattr(Store, "saving", lambda store: Saving(store))
    monkeypatch.setattr(httpx2.AsyncClient, "post", node_answered)
    monkeypatch.setattr(energy, "rent", rent_answered)
    return events


def test_crash_after_every_step_pays_once(bench):
    crashes, stages = 0, set()
    while True:
        bench.reset()
        payout_id = bench.ask_payout()
        with pytest.MonkeyPatch.context() as patch:
            events = crash_after(patch, crashes + 1)
            worker = bench.new_worker()
            try:
                for _ in range(8):
                    worker.step()
                    bench.block()
            except Crash:
                pass
        if events["left"] > 0:
            break
        crashes += 1
        stages.add(bench.state(payout_id))
        bench.block()
        bench.worker = bench.new_worker()
        bench.steps()
        assert bench.state(payout_id) == "paid", f"crash {crashes}"
        assert bench.got() == AMOUNT, f"crash {crashes}"
        assert len({order["idempotencyKey"] for order in bench.front.orders}) == 1
        assert len(set(bench.sent())) == 1, f"crash {crashes}"
        bench.credit(AMOUNT)
    print(f"crashes: {crashes}, states: {sorted(stages)}")
    assert stages == {"queued", "renting", "signed", "paid"} and crashes >= 20


def test_out_of_energy_returns_the_amount(bench):
    bench.reset(trx="1", real_energy=0)  # another transfer took the energy after the check
    bench.front.own = 65_000
    payout_id = bench.ask_payout()
    bench.steps()
    payout = bench.store.payout(payout_id)
    assert (payout["state"], payout["note"]) == ("failed", "OUT_OF_ENERGY")
    assert bench.got() == 0 and bench.store.balance(USER) == 100_000_000 and len(set(bench.sent())) == 1


def test_wallet_without_usdt_or_trx_waits(bench):
    bench.reset(usdt="1")
    payout_id = bench.ask_payout()
    bench.steps()
    assert bench.state(payout_id) == "queued" and bench.front.orders == [] and bench.sent() == []
    assert sum("would reject" in text for text in bench.messages()) == 1
    bench.store.cancel(payout_id)
    bench.reset(trx="0")
    payout_id = bench.ask_payout()
    # Free bandwidth covers one transfer, 345 of 600 bytes. The second one needs TRX.
    bench.steps()
    second = bench.ask_payout()
    bench.steps()
    assert bench.state(payout_id) == "paid" and bench.state(second) == "queued"
    assert len(bench.front.orders) == 1 and "too little TRX" in bench.messages()[-1]


def test_two_payouts_go_one_after_another(bench):
    first, second = bench.ask_payout(), bench.ask_payout(NEWCOMER, 7_000_000)
    for _ in range(20):
        bench.worker.step()
        assert not {bench.state(first), bench.state(second)} >= {"renting", "signed"}
        assert len(bench.store.in_state("renting", "signed")) <= 1
        bench.block()
    assert bench.state(first) == bench.state(second) == "paid"
    assert bench.got() == AMOUNT and bench.got(NEWCOMER) == 7_000_000 and len(set(bench.sent())) == 2
    assert len({order["idempotencyKey"] for order in bench.front.orders}) == 2


def at_once(path, action, count=8):
    """Runs an action in several threads at once, each with its own database connection."""
    ready, results = threading.Barrier(count), []

    def one(number):
        store = Store(path, (ADMIN,))
        ready.wait()
        results.append(action(store, number))

    threads = [threading.Thread(target=one, args=(number,)) for number in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results


def test_confirm_pressed_many_times_at_once(bench):
    payout_id = bench.ask_payout(confirm=False)
    answers = at_once(bench.path, lambda store, _: store.confirm(payout_id, 10**12))
    assert sorted(answers).count("Approved") == 1
    bench.steps()
    assert bench.got() == AMOUNT and len(set(bench.sent())) == 1


def test_balance_can_not_be_reserved_twice(bench):
    ids = at_once(bench.path, lambda store, number: store.request(f"r{number}", USER, HOLDER, 60_000_000, bench.wallet))
    assert sum(payout_id is not None for payout_id in ids) == 1 and bench.store.balance(USER) == 40_000_000
    same = at_once(bench.path, lambda store, _: store.request("same", USER, HOLDER, 1_000_000, bench.wallet))
    assert len(set(same)) == 1 and bench.store.balance(USER) == 39_000_000


def test_day_limit(bench):
    first, second = bench.ask_payout(confirm=False), bench.ask_payout(confirm=False)
    assert bench.store.confirm(first, 20_000_000) == "Approved"
    assert "The daily limit is 20 USDT" in bench.store.confirm(second, 20_000_000)
    assert bench.state(second) == "requested"
    bench.store.cancel(first)
    assert bench.store.confirm(second, 20_000_000) == "Approved"


def test_only_one_worker_for_a_wallet(tmp_path):
    first = lock_wallet(str(tmp_path / "w.lock"))
    with pytest.raises(SystemExit):
        lock_wallet(str(tmp_path / "w.lock"))
    first.close()
    lock_wallet(str(tmp_path / "w.lock")).close()


def test_amounts_and_addresses():
    assert [to_units(text) for text in ("12.5", "0,000001", "7", "-1", "1e3", "1.0000001", "", "٣")] == [
        12_500_000, 1, 7_000_000, None, None, None, None, None]
    assert is_address(HOLDER)
    for wrong in ("", HOLDER[:-1] + "D", HOLDER[:-1], "0x" + "a" * 40, "41" + "a" * 40, "Т" * 34):
        assert not is_address(wrong)


class Telegram:
    """Local stand-in for the Bot API: feeds commands and button presses to the bot and keeps its messages."""
    def __init__(self):
        self.updates, self.messages, self.answers, self.number = {}, [], [], 0
        self.port = free_port()
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        asyncio.run_coroutine_threadsafe(self.serve(), self.loop).result(5)

    async def serve(self):
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self.answer)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        await web.TCPSite(self.runner, "127.0.0.1", self.port).start()

    async def answer(self, request):
        method, data = request.path.rsplit("/", 1)[1].lower(), dict(await request.post())
        if method == "getupdates":
            await asyncio.sleep(0.05)
            for number in [number for number in self.updates if number < int(data.get("offset", 0))]:
                del self.updates[number]
            return web.json_response({"ok": True, "result": list(self.updates.values())})
        if method == "getme":
            flags = {name: False for name in GetMe.__returning__.model_fields
                     if name.startswith(("can_", "supports_", "needs_", "has_", "allows_"))}
            return web.json_response({"ok": True, "result": {**flags, "id": 9, "is_bot": True, "first_name": "b", "username": "b"}})
        if method == "sendmessage":
            self.messages.append((int(data["chat_id"]), data["text"], data.get("reply_markup", "")))
            return web.json_response({"ok": True, "result": {"message_id": 1, "date": 0, "text": "x",
                                                             "chat": {"id": 1, "type": "private"}}})
        if method == "answercallbackquery":
            self.answers.append(data.get("text"))
        return web.json_response({"ok": True, "result": True})

    def person(self, user):
        return {"id": user, "is_bot": False, "first_name": "u"}

    def write(self, user, text):
        self.number += 1
        self.updates[self.number] = {"update_id": self.number, "message": {
            "message_id": self.number, "date": 0, "text": text, "chat": {"id": user, "type": "private"},
            "from": self.person(user),
            "entities": [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]}}

    def press(self, user, data):
        self.number += 1
        self.updates[self.number] = {"update_id": self.number, "callback_query": {
            "id": str(self.number), "from": self.person(user), "chat_instance": "1", "data": data}}

    def wait(self, check, seconds=20):
        until = time.time() + seconds
        while not check():
            assert time.time() < until, (self.messages, self.answers)
            time.sleep(0.05)

    def close(self):
        asyncio.run_coroutine_threadsafe(self.runner.cleanup(), self.loop).result(5)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)


def test_whole_bot_killed_after_broadcast(bench, tmp_path):
    """The real process python bot.py: commands, buttons, kill -9 after the broadcast, new start, no keys in the log."""
    telegram, journal = Telegram(), tmp_path / "journal.txt"
    token = "9:SECRETTOKEN"
    environment = {**os.environ, "BOT_TOKEN": token, "ADMIN_IDS": f"{ADMIN},{OTHER_ADMIN}", "HOT_WALLET_KEY": KEY,
                   "TRONERGY_API_KEY": API_KEY, "TRONERGY_API_URL": f"{bench.front.url}/api",
                   "TRON_NODE_URL": bench.front.url, "TELEGRAM_API_URL": f"http://127.0.0.1:{telegram.port}",
                   "BOT_DB": bench.path, "PAUSE_SECONDS": "0.05", "MAX_PAYOUT_USDT": "50", "PYTHONPATH": ""}

    def launch():
        return subprocess.Popen([sys.executable, "bot.py"], cwd=HERE, env=environment, stdout=journal.open("a"),
                                stderr=subprocess.STDOUT)

    def said(text, chat):
        return any(text in message for to, message, _ in telegram.messages if to == chat)

    process = launch()
    try:
        telegram.write(USER, f"/payout {HOLDER[:-1]}D 5")
        telegram.wait(lambda: said("This address does not work", USER))
        telegram.write(USER, f"/payout {bench.wallet} 5")
        telegram.write(USER, f"/payout {HOLDER} 51")
        telegram.wait(lambda: said("up to 50 USDT", USER))
        telegram.write(OTHER_ADMIN, f"/payout {HOLDER} 5")
        telegram.wait(lambda: said("Not enough USDT. Balance: 0 USDT", OTHER_ADMIN))
        assert bench.store.in_state("requested") == []

        telegram.write(USER, f"/payout {HOLDER} 12.5")
        telegram.wait(lambda: said("Request #1", ADMIN) and said("amount is reserved", USER))
        assert any("confirm:1" in buttons for to, _, buttons in telegram.messages if to == ADMIN)
        telegram.press(USER, "confirm:1")
        telegram.wait(lambda: telegram.answers == ["Only an administrator can do this"])
        assert bench.state(1) == "requested"
        telegram.press(ADMIN, "confirm:1")
        telegram.press(ADMIN, "confirm:1")
        telegram.press(OTHER_ADMIN, "confirm:1")
        telegram.wait(lambda: len(telegram.answers) == 4 and bench.sent())
        assert telegram.answers[1:] == ["Approved", "Already handled", "Already handled"]

        second = subprocess.run([sys.executable, "bot.py"], cwd=HERE, env=environment, capture_output=True, text=True,
                                timeout=30)
        assert second.returncode == 1 and "already serves this wallet" in second.stderr
        process.kill()
        process.wait()
        assert bench.state(1) == "signed"
        bench.block()
        process = launch()
        telegram.wait(lambda: said("12.5 USDT sent", USER))
        telegram.write(USER, f"/credit {USER} 1000")
        telegram.write(ADMIN, "/credit nobody 5")
        telegram.wait(lambda: said("/credit TELEGRAM_ID AMOUNT", ADMIN))
        telegram.write(ADMIN, f"/credit {USER + 1} 2.5")
        telegram.wait(lambda: said(f"Balance of {USER + 1}: 2.5 USDT", ADMIN))
        telegram.write(USER, "/balance")
        telegram.wait(lambda: said("Balance: 87.5 USDT", USER))
        telegram.write(ADMIN, "/queue")
        telegram.wait(lambda: said("No open requests", ADMIN))
        process.terminate()
        assert process.wait(15) == 0
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        telegram.close()
    assert bench.got() == AMOUNT and len(set(bench.sent())) == 1 and len(bench.front.orders) == 1
    dump = "\n".join(sqlite3.connect(bench.path).iterdump()) + journal.read_text()
    for secret in (KEY, API_KEY, token):
        assert secret not in dump


def test_secrets_stay_out_of_the_most_detailed_log(bench, caplog):
    with caplog.at_level(logging.DEBUG):
        bench.ask_payout()
        bench.steps()
    assert bench.got() == AMOUNT and KEY not in caplog.text and API_KEY not in caplog.text


def test_credit_counts_one_message_once(bench):
    before = bench.store.balance(USER)
    bench.store.credit("credit:1:5", USER, 3_000_000)
    bench.store.credit("credit:1:5", USER, 3_000_000)
    assert bench.store.balance(USER) == before + 3_000_000


def test_railway_without_a_volume_does_not_start(monkeypatch, tmp_path):
    monkeypatch.delenv("RAILWAY_ENVIRONMENT_ID", raising=False)
    monkeypatch.delenv("RAILWAY_VOLUME_MOUNT_PATH", raising=False)
    check_volume("bot.db")
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID", "x")
    with pytest.raises(SystemExit, match="not on a volume"):
        check_volume(str(tmp_path / "bot.db"))
    monkeypatch.setenv("RAILWAY_VOLUME_MOUNT_PATH", str(tmp_path))
    check_volume(str(tmp_path / "bot.db"))
    with pytest.raises(SystemExit, match="not on a volume"):
        check_volume(str(tmp_path / ".." / "bot.db"))
