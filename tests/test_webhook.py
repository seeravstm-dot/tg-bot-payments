"""Webhook processing: the tests that stop a user being charged twice.

Grouped by the failure mode each one covers, because that is how the module is
organised and how it should be read.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from access.repo import AccessService
from core.db import Database
from payments.provider import FakeProvider
from payments.webhook import WebhookProcessor

from .conftest import FakeClock

BASIC_AMOUNT = 49_900


@pytest.fixture
def paid_payment(payments, user_id: int) -> str:
    """A pending Basic payment, as if the user had just tapped Pay."""
    return payments.start_purchase(user_id, "basic").payment_id


# ------------------------------------------------------------ authentication


def test_correctly_signed_notification_is_applied(deliver, paid_payment, access, user_id):
    result = deliver(paid_payment, "payment.succeeded", BASIC_AMOUNT)

    assert result.outcome == "applied"
    assert access.state(user_id).active_plan_code == "basic"


def test_unsigned_notification_is_rejected(webhooks, provider, paid_payment, access, user_id):
    body = provider.notification(paid_payment, "payment.succeeded", BASIC_AMOUNT)

    result = webhooks.process(raw_body=body, signature=None)

    assert result.outcome == "unauthenticated"
    assert access.state(user_id).active_plan_code is None


def test_wrong_signature_is_rejected(webhooks, provider, paid_payment, access, user_id):
    body = provider.notification(paid_payment, "payment.succeeded", BASIC_AMOUNT)

    result = webhooks.process(raw_body=body, signature="f" * 64)

    assert result.outcome == "unauthenticated"
    assert access.state(user_id).active_plan_code is None


def test_signature_covers_the_body(webhooks, provider, paid_payment, access, user_id):
    """A signature lifted from one body must not validate another."""
    honest = provider.notification(paid_payment, "payment.succeeded", 100)
    tampered = provider.notification(paid_payment, "payment.succeeded", BASIC_AMOUNT)

    result = webhooks.process(raw_body=tampered, signature=provider.sign(honest))

    assert result.outcome == "unauthenticated"


def test_unauthenticated_bodies_are_not_stored(webhooks, provider, paid_payment, db):
    """Otherwise anyone can fill the disk by posting junk at the endpoint."""
    body = provider.notification(paid_payment, "payment.succeeded", BASIC_AMOUNT)

    for _ in range(5):
        webhooks.process(raw_body=body, signature="bad")

    assert db.scalar("SELECT COUNT(*) FROM webhook_events", default=0) == 0


def test_unauthenticated_gets_401_everything_else_200(webhooks, provider, paid_payment):
    body = provider.notification(paid_payment, "payment.succeeded", BASIC_AMOUNT)

    assert webhooks.process(raw_body=body, signature="bad").http_status == 401
    assert webhooks.process(raw_body=body, signature=provider.sign(body)).http_status == 200


# --------------------------------------------------------------- idempotency


def test_the_same_notification_four_times_grants_once(deliver, paid_payment, access, user_id):
    first = deliver(paid_payment, "payment.succeeded", BASIC_AMOUNT)
    expiry = access.state(user_id).active_until

    repeats = [deliver(paid_payment, "payment.succeeded", BASIC_AMOUNT) for _ in range(3)]

    assert first.outcome == "applied"
    assert [r.outcome for r in repeats] == ["duplicate"] * 3
    assert access.state(user_id).active_until == expiry


def test_retries_do_not_stack_entitlement_rows(deliver, paid_payment, db):
    for _ in range(4):
        deliver(paid_payment, "payment.succeeded", BASIC_AMOUNT)

    assert db.scalar("SELECT COUNT(*) FROM entitlements", default=0) == 1


def test_duplicate_is_answered_200_so_the_provider_stops(deliver, paid_payment):
    deliver(paid_payment, "payment.succeeded", BASIC_AMOUNT)
    repeat = deliver(paid_payment, "payment.succeeded", BASIC_AMOUNT)

    assert repeat.outcome == "duplicate"
    assert repeat.http_status == 200


def test_idempotency_survives_a_lost_event_row(deliver, paid_payment, db, access, user_id):
    """Defence in depth: a restored backup must not re-grant a plan.

    The event table is the first line of defence; the payment status is the
    second. Deleting the first should not be enough to double-grant.
    """
    deliver(paid_payment, "payment.succeeded", BASIC_AMOUNT)
    expiry = access.state(user_id).active_until

    with db.transaction() as conn:
        conn.execute("DELETE FROM webhook_events")

    result = deliver(paid_payment, "payment.succeeded", BASIC_AMOUNT)

    assert result.outcome == "duplicate"
    assert access.state(user_id).active_until == expiry


def test_two_different_payments_are_independent(deliver, payments, user_id):
    first = payments.start_purchase(user_id, "basic").payment_id
    second = payments.start_purchase(user_id, "single").payment_id

    assert deliver(first, "payment.succeeded", BASIC_AMOUNT).outcome == "applied"
    assert deliver(second, "payment.succeeded", 29_000).outcome == "applied"


# ------------------------------------------------------------------ ordering


def test_late_cancellation_does_not_unpay_a_payment(deliver, paid_payment, access, user_id):
    deliver(paid_payment, "payment.succeeded", BASIC_AMOUNT)

    result = deliver(paid_payment, "payment.canceled", BASIC_AMOUNT)

    assert result.outcome == "ignored"
    assert "stale" in result.detail
    assert access.state(user_id).active_plan_code == "basic"


def test_a_stale_event_is_told_apart_from_a_retry(deliver, paid_payment):
    deliver(paid_payment, "payment.succeeded", BASIC_AMOUNT)

    retry = deliver(paid_payment, "payment.succeeded", BASIC_AMOUNT)
    stale = deliver(paid_payment, "payment.canceled", BASIC_AMOUNT)

    assert retry.outcome == "duplicate"
    assert stale.outcome == "ignored"


def test_cancellation_before_success_blocks_the_success(
    deliver, paid_payment, access, user_id
):
    """Once canceled, a later success for the same payment is not applied.

    A payment that reached a terminal state is finished. If the provider
    really did take the money afterwards it is a support case, not something
    to resolve by silently granting a plan.
    """
    assert deliver(paid_payment, "payment.canceled", BASIC_AMOUNT).outcome == "applied"

    result = deliver(paid_payment, "payment.succeeded", BASIC_AMOUNT)

    assert result.outcome == "ignored"
    assert access.state(user_id).active_plan_code is None


def test_refund_ends_access(deliver, paid_payment, access, user_id):
    deliver(paid_payment, "payment.succeeded", BASIC_AMOUNT)
    assert access.state(user_id).active_plan_code == "basic"

    # A refund arrives as its own payment record in most providers; here the
    # same id is used for brevity.
    with access.db.transaction() as conn:
        conn.execute(
            "UPDATE payments SET status = 'pending' WHERE provider_payment_id = ?",
            (paid_payment,),
        )

    result = deliver(paid_payment, "refund.succeeded", BASIC_AMOUNT)

    assert result.outcome == "applied"
    assert access.state(user_id).active_plan_code is None


# -------------------------------------------------------------------- amounts


def test_amount_mismatch_is_rejected(deliver, paid_payment, access, user_id):
    result = deliver(paid_payment, "payment.succeeded", 100)

    assert result.outcome == "rejected"
    assert "amount mismatch" in result.detail
    assert access.state(user_id).active_plan_code is None


def test_currency_mismatch_is_rejected(deliver, paid_payment, access, user_id):
    result = deliver(paid_payment, "payment.succeeded", BASIC_AMOUNT, currency="USD")

    assert result.outcome == "rejected"
    assert "currency mismatch" in result.detail
    assert access.state(user_id).active_plan_code is None


def test_amount_is_compared_in_minor_units(deliver, paid_payment):
    """499.00 and 499 are the same money; 499.01 is not."""
    assert deliver(paid_payment, "payment.succeeded", 49_901).outcome == "rejected"


@pytest.mark.parametrize(
    ("value", "expected_minor"),
    [
        ("499.00", 49_900),
        ("499", 49_900),
        ("499.5", 49_950),
        ("0.01", 1),
        ("1234.56", 123_456),
    ],
)
def test_minor_unit_parsing(value: str, expected_minor: int) -> None:
    from payments.webhook import _to_minor_units

    assert _to_minor_units(value) == expected_minor


def test_amount_without_a_readable_figure_is_rejected(webhooks, provider, paid_payment):
    body = json.dumps(
        {"event": "payment.succeeded", "object": {"id": paid_payment, "amount": {}}}
    ).encode()

    result = webhooks.process(raw_body=body, signature=provider.sign(body))

    assert result.outcome == "rejected"
    assert "amount" in result.detail


# --------------------------------------------------------------- odd payloads


def test_unknown_payment_is_acknowledged_not_errored(webhooks, provider, db):
    """Provider dashboard test notifications land here. A 4xx makes them retry
    for hours, and some providers then disable the endpoint."""
    body = provider.notification("never-seen", "payment.succeeded", BASIC_AMOUNT)

    result = webhooks.process(raw_body=body, signature=provider.sign(body))

    assert result.outcome == "ignored"
    assert result.http_status == 200
    assert db.scalar("SELECT COUNT(*) FROM webhook_events", default=0) == 1


def test_unknown_payment_repeated_does_not_crash(webhooks, provider):
    """INSERT OR IGNORE: the second delivery of an ignored event is still 200."""
    body = provider.notification("never-seen", "payment.succeeded", BASIC_AMOUNT)

    outcomes = {
        webhooks.process(raw_body=body, signature=provider.sign(body)).outcome
        for _ in range(3)
    }

    assert outcomes == {"ignored"}


def test_unknown_event_type_is_ignored(deliver, paid_payment, access, user_id):
    result = deliver(paid_payment, "payment.waiting_for_capture", BASIC_AMOUNT)

    assert result.outcome == "ignored"
    assert "unhandled" in result.detail
    assert access.state(user_id).active_plan_code is None


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"not json",
        b"{}",
        b'{"event": "payment.succeeded"}',
        b'{"object": {"id": "x"}}',
        b"[]",
    ],
)
def test_malformed_payloads_are_rejected_without_raising(webhooks, provider, body: bytes):
    result = webhooks.process(raw_body=body, signature=provider.sign(body))

    assert result.outcome == "rejected"
    assert result.http_status == 200


# ------------------------------------------------------------------ atomicity


class ExplodingAccess(AccessService):
    """Grants access, then fails - a crash at the worst possible moment."""

    def grant(self, conn, user_id, plan, source, *, now=None):
        super().grant(conn, user_id, plan, source, now=now)
        raise RuntimeError("process killed mid-grant")


def test_a_crash_mid_grant_leaves_nothing_behind(
    db: Database, provider: FakeProvider, clock: FakeClock
):
    """The whole reason grant() takes a connection.

    If the event row committed separately from the grant, this crash would
    leave the event recorded and the access missing - and the provider's retry
    would be answered "already processed". The user pays and gets nothing, and
    the logs say everything is fine.
    """
    from payments.service import PaymentService

    access = ExplodingAccess(db, clock=clock)
    payments = PaymentService(db, provider, clock=clock)
    webhooks = WebhookProcessor(db, access, provider, clock=clock)

    user_id = access.get_or_create_user(999, "unlucky")
    payment_id = payments.start_purchase(user_id, "basic").payment_id
    body = provider.notification(payment_id, "payment.succeeded", BASIC_AMOUNT)

    with pytest.raises(RuntimeError):
        webhooks.process(raw_body=body, signature=provider.sign(body))

    # Nothing was committed: no event, no entitlement, payment still pending.
    assert db.scalar("SELECT COUNT(*) FROM webhook_events", default=0) == 0
    assert db.scalar("SELECT COUNT(*) FROM entitlements", default=0) == 0
    assert db.scalar(
        "SELECT status FROM payments WHERE provider_payment_id = ?", (payment_id,)
    ) == "pending"

    # So the provider's retry, against a healthy process, still works.
    healthy = WebhookProcessor(db, AccessService(db, clock=clock), provider, clock=clock)
    result = healthy.process(raw_body=body, signature=provider.sign(body))

    assert result.outcome == "applied"
    assert AccessService(db, clock=clock).state(user_id).active_plan_code == "basic"


def test_idempotency_key_is_unique_in_the_schema(db: Database):
    """The guarantee is enforced by the database, not by application code."""
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO webhook_events (idempotency_key, event, outcome, received_at) "
            "VALUES ('k', 'e', 'applied', 0)"
        )

    with pytest.raises(sqlite3.IntegrityError), db.transaction() as conn:
        conn.execute(
            "INSERT INTO webhook_events (idempotency_key, event, outcome, received_at) "
            "VALUES ('k', 'e', 'applied', 1)"
        )
