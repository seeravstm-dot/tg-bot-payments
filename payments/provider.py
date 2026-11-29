"""Payment providers, and how an incoming notification is authenticated.

Two providers are implemented because the authentication story differs and
the difference is the interesting part:

* **Stripe-style**: the notification carries an HMAC of the raw body. Verified
  with :func:`verify_hmac`, on the *raw bytes* - re-serialising the JSON first
  changes the signature and every check fails for reasons that take an evening
  to find.
* **YooKassa-style**: the notification is not signed at all. It is
  authenticated by source IP, and then the payment is re-read from the API to
  confirm the amount and status. Trusting an unsigned POST body because it
  looks right is how a bot gets paid in fake successes.

:class:`FakeProvider` backs the demo and the tests.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import uuid
from dataclasses import dataclass, field
from typing import Protocol

__all__ = [
    "CreatedPayment",
    "PaymentProvider",
    "FakeProvider",
    "YooKassaProvider",
    "verify_hmac",
    "ip_allowed",
    "SignatureError",
]


class SignatureError(Exception):
    """The notification could not be authenticated."""


@dataclass(frozen=True, slots=True)
class CreatedPayment:
    provider_payment_id: str
    confirmation_url: str
    amount: int
    currency: str


class PaymentProvider(Protocol):
    name: str

    def create_payment(
        self,
        *,
        amount: int,
        currency: str,
        description: str,
        idempotency_key: str,
        metadata: dict[str, str],
        return_url: str,
    ) -> CreatedPayment: ...

    def authenticate(
        self, *, raw_body: bytes, signature: str | None, source_ip: str | None
    ) -> None:
        """Raise :class:`SignatureError` if the notification is not genuine."""
        ...


def verify_hmac(raw_body: bytes, signature: str | None, secret: str) -> None:
    """Constant-time HMAC-SHA256 check over the raw request body.

    ``compare_digest`` rather than ``==``: string comparison returns early on
    the first differing byte, which leaks how much of a guess was right.
    """
    if not signature:
        raise SignatureError("missing signature header")

    expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature.strip().lower()):
        raise SignatureError("signature mismatch")


def ip_allowed(source_ip: str | None, networks: tuple[str, ...]) -> None:
    """Check a source address against CIDR networks, IPv4 and IPv6.

    The allowlist is configuration, not a constant in the code: providers
    change their notification ranges, and a hard-coded list turns that into an
    outage. Take the current list from the provider's own documentation.
    """
    if not networks:
        raise SignatureError("no allowed networks configured")
    if not source_ip:
        raise SignatureError("missing source address")

    try:
        address = ipaddress.ip_address(source_ip)
    except ValueError:
        raise SignatureError(f"malformed source address: {source_ip!r}") from None

    for network in networks:
        try:
            if address in ipaddress.ip_network(network, strict=False):
                return
        except ValueError:
            continue  # a typo in config must not silently allow everything
    raise SignatureError(f"source address not allowed: {source_ip}")


@dataclass
class FakeProvider:
    """In-process provider for the demo and the tests.

    Signs with HMAC so the signature path is exercised for real rather than
    stubbed out - a test that skips verification proves nothing about it.
    """

    secret: str = "test-secret"
    name: str = "fake"
    created: list[CreatedPayment] = field(default_factory=list)
    _seen_keys: dict[str, CreatedPayment] = field(default_factory=dict)

    def create_payment(
        self,
        *,
        amount: int,
        currency: str,
        description: str,
        idempotency_key: str,
        metadata: dict[str, str],
        return_url: str,
    ) -> CreatedPayment:
        # Replaying an idempotency key returns the same payment, which is what
        # a real provider does and what a retrying bot handler depends on.
        if idempotency_key in self._seen_keys:
            return self._seen_keys[idempotency_key]

        payment = CreatedPayment(
            provider_payment_id=f"fake-{uuid.uuid4().hex[:12]}",
            confirmation_url=f"https://pay.example/{uuid.uuid4().hex[:8]}",
            amount=amount,
            currency=currency,
        )
        self._seen_keys[idempotency_key] = payment
        self.created.append(payment)
        return payment

    def authenticate(
        self, *, raw_body: bytes, signature: str | None, source_ip: str | None
    ) -> None:
        verify_hmac(raw_body, signature, self.secret)

    def sign(self, raw_body: bytes) -> str:
        """Produce the header a genuine notification would carry."""
        return hmac.new(self.secret.encode(), raw_body, hashlib.sha256).hexdigest()

    def notification(
        self, payment_id: str, event: str, amount: int, currency: str = "RUB"
    ) -> bytes:
        """Build a provider-shaped notification body."""
        return json.dumps(
            {
                "type": "notification",
                "event": event,
                "object": {
                    "id": payment_id,
                    "status": event.split(".", 1)[1],
                    "amount": {"value": f"{amount / 100:.2f}", "currency": currency},
                    "paid": event == "payment.succeeded",
                },
            }
        ).encode()


class YooKassaProvider:
    """YooKassa over HTTP.

    Notes that cost time to learn:

    * ``Idempotence-Key`` is required on payment creation. Without it a
      retried request creates a second payment and the user is charged twice.
    * Notifications are unsigned. They are authenticated by source IP, and
      :meth:`fetch_payment` then re-reads the payment from the API so the
      amount and status come from a channel the caller controls.
    """

    name = "yookassa"
    API = "https://api.yookassa.ru/v3"

    def __init__(
        self,
        shop_id: str,
        secret_key: str,
        *,
        allowed_networks: tuple[str, ...] = (),
        timeout: float = 15.0,
        client: object | None = None,
    ) -> None:
        self.shop_id = shop_id
        self.secret_key = secret_key
        self.allowed_networks = allowed_networks
        self.timeout = timeout
        self._client = client

    def _http(self):
        if self._client is None:
            import httpx

            self._client = httpx.Client(
                base_url=self.API,
                auth=(self.shop_id, self.secret_key),
                timeout=self.timeout,
            )
        return self._client

    def create_payment(
        self,
        *,
        amount: int,
        currency: str,
        description: str,
        idempotency_key: str,
        metadata: dict[str, str],
        return_url: str,
    ) -> CreatedPayment:
        response = self._http().post(
            "/payments",
            headers={"Idempotence-Key": idempotency_key},
            json={
                "amount": {"value": f"{amount / 100:.2f}", "currency": currency},
                "capture": True,
                "description": description[:128],
                "confirmation": {"type": "redirect", "return_url": return_url},
                "metadata": metadata,
            },
        )
        response.raise_for_status()
        body = response.json()
        return CreatedPayment(
            provider_payment_id=body["id"],
            confirmation_url=body["confirmation"]["confirmation_url"],
            amount=amount,
            currency=currency,
        )

    def authenticate(
        self, *, raw_body: bytes, signature: str | None, source_ip: str | None
    ) -> None:
        ip_allowed(source_ip, self.allowed_networks)

    def fetch_payment(self, payment_id: str) -> dict[str, object]:
        """Re-read a payment from the API.

        The notification says what happened; this says whether it is true.
        """
        response = self._http().get(f"/payments/{payment_id}")
        response.raise_for_status()
        return response.json()
