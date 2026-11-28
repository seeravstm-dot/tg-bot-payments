"""Processing a payment notification exactly once.

A payment provider guarantees *at least once* delivery, never exactly once.
It retries on any non-2xx, it retries on a timeout even though the request
succeeded, and it will happily deliver the same `payment.succeeded` four
times. Handling that is the whole job of this module, and it is the part of a
payment integration that quietly goes wrong in production rather than loudly
in testing.

Five failure modes, and what is done about each:

1. **The same notification twice.** ``webhook_events.idempotency_key`` is
   ``UNIQUE``. The second insert fails, so the second delivery cannot apply.
2. **A crash between "recorded" and "applied".** The event row, the payment
   update and the access grant are written in **one** transaction. Without
   that, a crash in the middle leaves the event remembered and the access
   never granted - a paying user with nothing to show for it, and a retry that
   refuses to help because the event is already on file. This is the reason
   :func:`access.repo.AccessService.grant` takes a connection.
3. **Out-of-order delivery.** ``payment.waiting_for_capture`` can arrive after
   ``payment.succeeded``. Transitions out of a terminal state are ignored
   rather than applied, so a late notification cannot un-pay a payment.
4. **A tampered or mismatched amount.** The amount is compared against what
   was recorded when the payment was created. A notification claiming a
   different figure is rejected, not applied.
5. **A notification for an unknown payment.** Recorded and acknowledged, never
   applied. Returning an error would make the provider retry forever.

The HTTP layer is in :mod:`server`; this module is pure logic over a database
and returns a result object, which is why all of the above is testable without
a web server.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from dataclasses import dataclass
from typing import Literal

from access.plans import plan_by_code
from access.repo import AccessService
from core.db import Database

from .provider import PaymentProvider, SignatureError

__all__ = ["WebhookProcessor", "WebhookResult", "Outcome"]

log = logging.getLogger("payments.webhook")

Outcome = Literal["applied", "duplicate", "ignored", "rejected", "unauthenticated"]

#: Statuses from which nothing can move. A notification trying to leave one is
#: a late delivery, not news.
TERMINAL = {"succeeded", "canceled", "refunded"}

#: Which event moves a payment where. Events outside this map are
#: acknowledged and dropped: providers add event types over time, and an
#: unknown one is not an error.
EVENT_STATUS: dict[str, str] = {
    "payment.succeeded": "succeeded",
    "payment.canceled": "canceled",
    "refund.succeeded": "refunded",
}
GRANTING_EVENTS = {"payment.succeeded"}
REFUNDING_EVENTS = {"refund.succeeded"}


@dataclass(frozen=True, slots=True)
class WebhookResult:
    outcome: Outcome
    detail: str
    payment_id: str | None = None
    user_id: int | None = None

    @property
    def http_status(self) -> int:
        """What to answer the provider.

        Everything the provider cannot fix by retrying gets a 200. A 4xx on a
        duplicate or an unknown payment makes a well-behaved provider retry it
        for hours, and some of them escalate to disabling the endpoint.
        Only a failed authentication is worth a 401.
        """
        return 401 if self.outcome == "unauthenticated" else 200


class WebhookProcessor:
    def __init__(
        self,
        db: Database,
        access: AccessService,
        provider: PaymentProvider,
        *,
        clock=time.time,
    ) -> None:
        self.db = db
        self.access = access
        self.provider = provider
        self._now = clock

    def process(
        self,
        *,
        raw_body: bytes,
        signature: str | None = None,
        source_ip: str | None = None,
    ) -> WebhookResult:
        try:
            self.provider.authenticate(
                raw_body=raw_body, signature=signature, source_ip=source_ip
            )
        except SignatureError as exc:
            # Deliberately not recorded: an unauthenticated body is attacker
            # input, and writing it to the events table on every request is a
            # free way for anyone to fill the disk.
            log.warning("rejected unauthenticated notification: %s", exc)
            return WebhookResult("unauthenticated", str(exc))

        try:
            payload = json.loads(raw_body)
            event = str(payload["event"])
            obj = payload["object"]
            payment_id = str(obj["id"])
        except (json.JSONDecodeError, KeyError, TypeError) as exc:
            return WebhookResult("rejected", f"malformed notification: {exc}")

        key = f"{event}:{payment_id}"
        payment = self.db.one(
            "SELECT * FROM payments WHERE provider_payment_id = ?", (payment_id,)
        )

        if payment is None:
            # Test notifications from the provider dashboard land here, as do
            # payments created by another environment against the same shop.
            self._record(key, event, payment_id, "ignored", raw_body)
            return WebhookResult("ignored", "no such payment", payment_id)

        if event in GRANTING_EVENTS:
            mismatch = self._amount_mismatch(payment, obj)
            if mismatch is not None:
                self._record(key, event, payment_id, "rejected", raw_body)
                return WebhookResult("rejected", mismatch, payment_id)

        if payment["status"] in TERMINAL:
            # Defence in depth: even if the event row were missing - restored
            # backup, manual delete - a second success cannot grant twice.
            #
            # The same event again is a retry; a *different* event arriving
            # after a terminal one is a late delivery, and the two are worth
            # telling apart when reading the log six weeks later.
            same_transition = EVENT_STATUS.get(event) == payment["status"]
            outcome: Outcome = "duplicate" if same_transition else "ignored"
            detail = (
                f"payment already {payment['status']}"
                if same_transition
                else f"stale {event} after payment reached {payment['status']}"
            )
            self._record(key, event, payment_id, outcome, raw_body)
            return WebhookResult(
                outcome, detail, payment_id, int(payment["user_id"])
            )

        return self._apply(key, event, payment, raw_body)

    # ------------------------------------------------------------- applying

    def _apply(
        self,
        key: str,
        event: str,
        payment: sqlite3.Row,
        raw_body: bytes,
    ) -> WebhookResult:
        payment_id = str(payment["provider_payment_id"])
        user_id = int(payment["user_id"])
        now = self._now()

        new_status = EVENT_STATUS.get(event)
        if new_status is None:
            self._record(key, event, payment_id, "ignored", raw_body)
            return WebhookResult("ignored", f"unhandled event {event}", payment_id, user_id)
        grant = event in GRANTING_EVENTS

        try:
            # One transaction: the event row, the status change and the access
            # grant. Any failure inside rolls back all three, which leaves the
            # provider's next retry able to apply it properly.
            with self.db.transaction() as conn:
                conn.execute(
                    "INSERT INTO webhook_events "
                    "(idempotency_key, event, payment_id, outcome, received_at, raw) "
                    "VALUES (?, ?, ?, 'applied', ?, ?)",
                    (key, event, payment_id, now, raw_body.decode("utf-8", "replace")),
                )
                conn.execute(
                    "UPDATE payments SET status = ?, updated_at = ? WHERE id = ?",
                    (new_status, now, int(payment["id"])),
                )
                if grant:
                    plan = plan_by_code(str(payment["plan_code"]))
                    self.access.grant(conn, user_id, plan, "payment", now=now)
                elif event in REFUNDING_EVENTS:
                    conn.execute(
                        "UPDATE entitlements SET expires_at = ? "
                        " WHERE user_id = ? AND expires_at > ? AND plan_code = ?",
                        (now, user_id, now, str(payment["plan_code"])),
                    )
        except sqlite3.IntegrityError:
            # The UNIQUE key did its job: this transition is already applied.
            return WebhookResult("duplicate", "already processed", payment_id, user_id)

        log.info("applied %s for payment %s (user %s)", event, payment_id, user_id)
        return WebhookResult("applied", f"{event} applied", payment_id, user_id)

    # -------------------------------------------------------------- helpers

    def _amount_mismatch(self, payment: sqlite3.Row, obj: object) -> str | None:
        """Compare the notified amount with what was recorded at creation.

        Done in integer minor units. Parsing ``"499.00"`` into a float and
        comparing it to another float is how a payment of the wrong size slips
        through on a rounding difference.
        """
        try:
            amount = obj["amount"]  # type: ignore[index]
            minor = _to_minor_units(str(amount["value"]))
            currency = str(amount["currency"])
        except (KeyError, TypeError, ValueError):
            return "notification has no readable amount"

        expected = int(payment["amount"])
        if minor != expected:
            return (
                f"amount mismatch: notified {minor}, expected {expected} "
                f"({payment['currency']})"
            )
        if currency != str(payment["currency"]):
            return f"currency mismatch: notified {currency}, expected {payment['currency']}"
        return None

    def _record(
        self, key: str, event: str, payment_id: str, outcome: str, raw_body: bytes
    ) -> None:
        """Record an event that is acknowledged but not applied.

        ``INSERT OR IGNORE``: a retried duplicate of an already-ignored event
        must not raise, because the answer to the provider is the same 200
        either way.
        """
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO webhook_events "
                "(idempotency_key, event, payment_id, outcome, received_at, raw) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    key,
                    event,
                    payment_id,
                    outcome,
                    self._now(),
                    raw_body.decode("utf-8", "replace"),
                ),
            )


def _to_minor_units(value: str) -> int:
    """``"499.00"`` -> ``49900``, without going through a float."""
    text = value.strip()
    if "." in text:
        whole, _, frac = text.partition(".")
    else:
        whole, frac = text, ""
    frac = (frac + "00")[:2]
    return int(whole) * 100 + int(frac)
