"""Owner operations: the authorisation check and the audit trail."""

from __future__ import annotations

import pytest

from access.plans import DAY, plan_by_code
from admin.service import NotAuthorised

from .conftest import OWNER_TG_ID, USER_TG_ID, FakeClock

STRANGER = 999_999


# ------------------------------------------------------------ authorisation


@pytest.mark.parametrize(
    "method,args",
    [
        ("stats", ()),
        ("find_user", (USER_TG_ID,)),
        ("recent_payments", ()),
        ("failed_webhooks", ()),
        ("audit_trail", ()),
        ("grant", (USER_TG_ID, "pro")),
        ("revoke", (USER_TG_ID,)),
        ("set_blocked", (USER_TG_ID, True)),
    ],
)
def test_every_owner_method_refuses_a_stranger(admin, method: str, args: tuple):
    """One forgotten check is a stranger granting themselves a Pro plan, so
    the check lives in the service, not in the bot handlers."""
    with pytest.raises(NotAuthorised):
        getattr(admin, method)(STRANGER, *args)


def test_the_owner_is_allowed(admin):
    assert admin.is_owner(OWNER_TG_ID)
    assert not admin.is_owner(STRANGER)


def test_a_refused_call_changes_nothing(admin, access, user_id):
    with pytest.raises(NotAuthorised):
        admin.grant(STRANGER, USER_TG_ID, "pro")

    assert access.state(user_id).active_plan_code is None


# -------------------------------------------------------------------- grants


def test_granting_a_plan_gives_access(admin, access, user_id):
    message = admin.grant(OWNER_TG_ID, USER_TG_ID, "pro", reason="support apology")

    assert access.state(user_id).active_plan_code == "pro"
    assert "Pro" in message


def test_granting_a_credits_plan_adds_credits(admin, access, user_id):
    admin.grant(OWNER_TG_ID, USER_TG_ID, "single")

    assert access.state(user_id).credits == 1


def test_granting_to_an_unknown_user_creates_them(admin, access):
    admin.grant(OWNER_TG_ID, 4242, "basic")

    user_id = access.get_or_create_user(4242)
    assert access.state(user_id).active_plan_code == "basic"


def test_an_admin_grant_is_marked_as_such(admin, db, user_id):
    """So a later "did this user pay?" has an answer."""
    admin.grant(OWNER_TG_ID, USER_TG_ID, "pro")

    assert db.scalar("SELECT source FROM entitlements", default="") == "admin_grant"


def test_an_unknown_plan_cannot_be_granted(admin):
    with pytest.raises(ValueError):
        admin.grant(OWNER_TG_ID, USER_TG_ID, "enterprise")


def test_revoking_ends_access(admin, access, user_id):
    admin.grant(OWNER_TG_ID, USER_TG_ID, "pro")

    message = admin.revoke(OWNER_TG_ID, USER_TG_ID)

    assert access.state(user_id).active_plan_code is None
    assert "1 active period" in message


def test_revoking_an_unknown_user_says_so(admin):
    assert "No user" in admin.revoke(OWNER_TG_ID, 31337)


def test_blocking_and_unblocking(admin, access, user_id):
    admin.grant(OWNER_TG_ID, USER_TG_ID, "pro")

    admin.set_blocked(OWNER_TG_ID, USER_TG_ID, True)
    assert access.check(user_id).reason == "blocked"

    admin.set_blocked(OWNER_TG_ID, USER_TG_ID, False)
    assert access.check(user_id).allowed


# ----------------------------------------------------------------- audit log


def test_every_write_is_logged(admin, user_id):
    admin.grant(OWNER_TG_ID, USER_TG_ID, "pro", reason="comp")
    admin.revoke(OWNER_TG_ID, USER_TG_ID)
    admin.set_blocked(OWNER_TG_ID, USER_TG_ID, True)

    actions = [row["action"] for row in admin.audit_trail(OWNER_TG_ID)]

    assert actions == ["block", "revoke", "grant"]  # newest first


def test_the_log_records_who_and_why(admin, user_id):
    admin.grant(OWNER_TG_ID, USER_TG_ID, "pro", reason="refund apology")

    entry = admin.audit_trail(OWNER_TG_ID)[0]

    assert entry["actor_id"] == OWNER_TG_ID
    assert entry["target"] == str(USER_TG_ID)
    assert "refund apology" in str(entry["detail"])


def test_reads_are_not_logged(admin, user_id):
    """Only writes. Logging every /stats makes the trail unreadable."""
    admin.stats(OWNER_TG_ID)
    admin.find_user(OWNER_TG_ID, USER_TG_ID)

    assert admin.audit_trail(OWNER_TG_ID) == []


# --------------------------------------------------------------------- stats


def test_stats_on_an_empty_database(admin):
    stats = admin.stats(OWNER_TG_ID)

    assert stats.users == 0
    assert stats.revenue == 0
    assert stats.trial_conversion == 0.0  # not a ZeroDivisionError


def test_stats_counts_revenue_only_from_succeeded_payments(
    admin, payments, deliver, user_id, clock: FakeClock
):
    paid = payments.start_purchase(user_id, "basic").payment_id
    deliver(paid, "payment.succeeded", 49_900)

    clock.advance(DAY)
    payments.start_purchase(user_id, "pro")  # left pending

    stats = admin.stats(OWNER_TG_ID)

    assert stats.revenue == 49_900
    assert stats.revenue_by_plan == {"basic": 49_900}
    assert stats.payments_pending == 1
    assert stats.paid_users == 1


def test_stats_counts_active_subscribers_not_expired_ones(
    admin, access, user_id, db, clock: FakeClock
):
    with db.transaction() as conn:
        access.grant(conn, user_id, plan_by_code("basic"), "payment")
    assert admin.stats(OWNER_TG_ID).active_subscribers == 1

    clock.advance_days(31)
    assert admin.stats(OWNER_TG_ID).active_subscribers == 0


def test_trial_conversion(admin, access, payments, deliver, user_id):
    access.start_trial(user_id)
    other = access.get_or_create_user(2002)
    access.start_trial(other)

    paid = payments.start_purchase(user_id, "basic").payment_id
    deliver(paid, "payment.succeeded", 49_900)

    stats = admin.stats(OWNER_TG_ID)

    assert stats.trials_started == 2
    assert stats.paid_users == 1
    assert stats.trial_conversion == pytest.approx(0.5)


def test_stats_renders_as_text(admin, access, user_id):
    access.start_trial(user_id)

    text = admin.stats(OWNER_TG_ID).as_text()

    assert "Users: 1" in text
    assert "Trials started: 1" in text


# ------------------------------------------------------------- support views


def test_find_user_summarises_one_account(admin, payments, deliver, user_id):
    paid = payments.start_purchase(user_id, "basic").payment_id
    deliver(paid, "payment.succeeded", 49_900)

    text = admin.find_user(OWNER_TG_ID, USER_TG_ID)

    assert str(USER_TG_ID) in text
    assert "basic" in text
    assert "499.00 succeeded" in text


def test_find_user_on_an_unknown_id(admin):
    assert "No user" in admin.find_user(OWNER_TG_ID, 31337)


def test_failed_webhooks_surface_the_support_cases(admin, payments, deliver, user_id):
    """"I paid and got nothing" starts here."""
    paid = payments.start_purchase(user_id, "basic").payment_id
    deliver(paid, "payment.succeeded", 1)  # wrong amount -> rejected

    failures = admin.failed_webhooks(OWNER_TG_ID)

    assert len(failures) == 1
    assert failures[0]["outcome"] == "rejected"
    assert failures[0]["payment_id"] == paid


def test_successful_webhooks_are_not_in_the_failure_list(admin, payments, deliver, user_id):
    paid = payments.start_purchase(user_id, "basic").payment_id
    deliver(paid, "payment.succeeded", 49_900)

    assert admin.failed_webhooks(OWNER_TG_ID) == []


def test_recent_payments_joins_the_telegram_id(admin, payments, user_id):
    payments.start_purchase(user_id, "basic")

    rows = admin.recent_payments(OWNER_TG_ID)

    assert rows[0]["tg_id"] == USER_TG_ID
    assert rows[0]["plan_code"] == "basic"
