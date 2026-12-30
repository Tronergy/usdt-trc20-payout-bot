"""The built image against local stand-ins: approve a payout, kill the container right after the broadcast, remove it,
start a new one on the same volume (this is what a redeploy does) and check that the recipient was paid once.

Spends nothing and contacts no real service. Needs Docker. HOST_ALIAS is the name under which a container reaches
this computer: host.docker.internal by default, host.lima.internal with Colima.
Run: IMAGE=tron-payout-bot python -m pytest test_container.py
"""
import os
import subprocess

import pytest

from test_payouts import (ADMIN, AMOUNT, API_KEY, HOLDER, KEY, USER, Telegram, bench, front)  # noqa: F401

IMAGE = os.environ.get("IMAGE")
HOST = os.environ.get("HOST_ALIAS", "host.docker.internal")
NAME, VOLUME = "tron-payout-bot-test", "tron-payout-bot-test-data"
pytestmark = pytest.mark.skipif(not IMAGE, reason="set IMAGE to the name of the built image")


def docker(*words, check=True):
    return subprocess.run(["docker", *words], check=check, capture_output=True, text=True)


def clean():
    docker("rm", "-f", NAME, check=False)
    docker("volume", "rm", VOLUME, check=False)


def test_redeploy_after_the_broadcast_pays_once(bench):  # noqa: F811
    clean()
    telegram = Telegram()
    variables = {
        "BOT_TOKEN": "9:SECRETTOKEN", "ADMIN_IDS": str(ADMIN), "HOT_WALLET_KEY": KEY, "TRONERGY_API_KEY": API_KEY,
        "TRONERGY_API_URL": f"http://{HOST}:{bench.front.server_port}/api",
        "TRON_NODE_URL": f"http://{HOST}:{bench.front.server_port}",
        "TELEGRAM_API_URL": f"http://{HOST}:{telegram.port}", "PAUSE_SECONDS": "0.05",
        "RAILWAY_ENVIRONMENT_ID": "test"}
    settings = [word for name, value in variables.items() for word in ("-e", f"{name}={value}")]

    def launch(*more):
        return docker("run", "-d", "--name", NAME, *more, *settings, IMAGE)

    def said(text, chat):
        return any(text in message for to, message, _ in telegram.messages if to == chat)

    try:
        launch()
        assert docker("wait", NAME).stdout.strip() == "1"
        assert "not on a volume" in docker("logs", NAME).stderr
        docker("rm", NAME)

        mount = ("-v", f"{VOLUME}:/data", "-e", "RAILWAY_VOLUME_MOUNT_PATH=/data")
        launch(*mount)
        telegram.write(ADMIN, f"/credit {USER} 100")
        telegram.wait(lambda: said(f"Balance of {USER}: 100 USDT", ADMIN), 40)
        telegram.write(USER, f"/payout {HOLDER} 12.5")
        telegram.wait(lambda: said("Request #1", ADMIN))
        assert bench.sent() == [] and bench.front.orders == []
        telegram.press(ADMIN, "confirm:1")
        telegram.wait(bench.sent, 40)
        docker("kill", NAME)
        log = docker("logs", NAME)
        docker("rm", NAME)

        launch(*mount)
        bench.block()
        telegram.wait(lambda: said("12.5 USDT sent", USER), 40)
        telegram.write(USER, "/balance")
        telegram.wait(lambda: said("Balance: 87.5 USDT", USER))
        docker("stop", "-t", "20", NAME)
        assert docker("inspect", "-f", "{{.State.ExitCode}}", NAME).stdout.strip() == "0"
        second = docker("logs", NAME)
        assert bench.got() == AMOUNT and len(set(bench.sent())) == 1 and len(bench.front.orders) == 1
        for text in (log.stdout, log.stderr, second.stdout, second.stderr):
            assert not any(secret in text for secret in (KEY, API_KEY, "SECRETTOKEN"))
    finally:
        clean()
        telegram.close()
