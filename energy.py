"""Energy rental from Tronergy. For another provider replace the function rent, no other file knows about Tronergy."""
import os
from typing import NamedTuple, Optional

from tronergy import Tronergy, TronergyError

MINIMUM = 32_000  # the smallest Tronergy order


class Rental(NamedTuple):
    order_id: Optional[str]
    state: str  # waiting, delivered, failed or refused: the order was not accepted and may be repeated
    reason: str = ""


_client = None


def client() -> Tronergy:
    global _client
    if _client is None:
        url = os.environ.get("TRONERGY_API_URL", "https://apiv2.tronergy.io/api")
        _client = Tronergy(os.environ["TRONERGY_API_KEY"], base_url=url)
    return _client


def rent(address: str, energy: int, key: str, order_id: Optional[str]) -> Rental:
    """Orders energy for address or, if order_id is known, reads the order.

    The bot calls this many times with the same key. A repeat with the same key must not buy energy twice.
    """
    try:
        if order_id is None:
            return Rental(client().rent_energy(address, energy, idempotency_key=key).operation_id, "waiting")
        order = client().operation(order_id)
    except TronergyError as error:
        return Rental(order_id, "refused", error.code)
    if order.status == "completed":
        return Rental(order_id, "delivered")
    if order.status in ("failed", "voided", "expired"):
        return Rental(order_id, "failed", order.error_code or order.status)
    return Rental(order_id, "waiting")
