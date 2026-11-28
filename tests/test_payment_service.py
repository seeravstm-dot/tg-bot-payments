"""Creating payments: the double-charge the notification side cannot fix.

A user taps Pay twice, or the handler times out and the bot retries. Without a
stable idempotency key the provider happily creates two payments and takes the
money twice, and no amount of care in the webhook handler undoes that.
"""

from __future__ import annotations

import pytest

from payments.service import PURCHASE_WINDOW

from .conftest import FakeClock


def test_a_purchase_is_recorded_as_pending(payments, user_id, db):
    purchase = payments.start_purchase(user_id, "basic")

    row = db.one(
        "SELECT * FROM payments WHERE provider_payment_id = ?", (purchase.payment_id,)
    )
    assert row["status"] == "pending"
    assert row["amount"] == 49_900
    assert row["currency"] == "RUB"
    assert row["plan_code"] == "basic"


def test_the_recorded_amount_comes_from_the_catalogue(payments, user_id, db):
    """Not from the request. This row is what the webhook checks against, so
    if a caller could influence it the amount check would be worthless."""
    payments.start_purchase(user_id, "pro")

    assert db.scalar("SELECT amount FROM payments", default=0) == 149_900


def test_tapping_pay_twice_creates_one_payment(payments, user_id, provider, db):
    first = payments.start_purchase(user_id, "basic")
    second = payments.start_purchase(user_id, "basic")

    assert first.payment_id == second.payment_id
    assert second.reused
    assert len(provider.created) == 1
    assert db.scalar("SELECT COUNT(*) FROM payments", default=0) == 1


def test_four_rapid_taps_still_create_one_payment(payments, user_id, provider):
    ids = {payments.start_purchase(user_id, "basic").payment_id for _ in range(4)}

    assert len(ids) == 1
    assert len(provider.created) == 1


def test_different_plans_are_different_payments(payments, user_id, provider):
    basic = payments.start_purchase(user_id, "basic")
    single = payments.start_purchase(user_id, "single")

    assert basic.payment_id != single.payment_id
    assert len(provider.created) == 2


def test_different_users_are_different_payments(payments, access, provider):
    first = access.get_or_create_user(1001)
    second = access.get_or_create_user(1002)

    a = payments.start_purchase(first, "basic")
    b = payments.start_purchase(second, "basic")

    assert a.payment_id != b.payment_id
    assert len(provider.created) == 2


def test_buying_again_later_is_a_new_payment(payments, user_id, clock: FakeClock, provider):
    """The key is stable for one attempt, not forever: a user who genuinely
    wants to buy the same plan again must be able to."""
    first = payments.start_purchase(user_id, "basic")
    clock.advance(PURCHASE_WINDOW * 2)

    second = payments.start_purchase(user_id, "basic")

    assert first.payment_id != second.payment_id
    assert not second.reused
    assert len(provider.created) == 2


def test_the_idempotency_key_is_derived_not_random(payments, user_id):
    """A uuid4() per request looks like protection and provides none."""
    key_one = payments._idempotency_key(user_id, "basic", 1_700_000_000.0)
    key_two = payments._idempotency_key(user_id, "basic", 1_700_000_001.0)

    assert key_one == key_two


def test_the_key_separates_users_and_plans(payments):
    now = 1_700_000_000.0

    keys = {
        payments._idempotency_key(1, "basic", now),
        payments._idempotency_key(2, "basic", now),
        payments._idempotency_key(1, "pro", now),
    }

    assert len(keys) == 3


def test_the_trial_cannot_be_bought(payments, user_id):
    with pytest.raises(ValueError, match="not for sale"):
        payments.start_purchase(user_id, "trial")


def test_an_unknown_plan_is_refused(payments, user_id):
    with pytest.raises(ValueError):
        payments.start_purchase(user_id, "enterprise")


def test_the_confirmation_url_is_handed_back(payments, user_id):
    purchase = payments.start_purchase(user_id, "basic")

    assert purchase.confirmation_url.startswith("https://")
    assert purchase.plan.price_display == "499.00 RUB"
