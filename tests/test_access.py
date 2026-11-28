"""Access state against a real database: trials, credits, rolling limits."""

from __future__ import annotations

import pytest

from access.plans import DAY, plan_by_code

from .conftest import USER_TG_ID, FakeClock


def test_first_contact_creates_a_user(access):
    user_id = access.get_or_create_user(555, "newcomer")

    assert access.state(user_id).tg_id == 555


def test_the_same_telegram_id_maps_to_one_user(access):
    first = access.get_or_create_user(555, "newcomer")
    second = access.get_or_create_user(555, "newcomer")

    assert first == second


def test_state_of_an_unknown_user_raises(access):
    with pytest.raises(KeyError):
        access.state(4242)


# ---------------------------------------------------------------------- trial


def test_starting_the_trial_grants_access(access, user_id):
    assert access.check(user_id).reason == "no_access"

    access.start_trial(user_id)

    assert access.check(user_id).reason == "trial"


def test_the_trial_expires(access, user_id, clock: FakeClock):
    access.start_trial(user_id)
    clock.advance_days(2.1)

    assert access.check(user_id).reason == "no_access"


def test_the_trial_cannot_be_restarted_after_it_expires(access, user_id, clock: FakeClock):
    """Cancelling and coming back does not earn a second free period."""
    access.start_trial(user_id)
    clock.advance_days(30)

    decision = access.start_trial(user_id)

    assert not decision.allowed
    assert decision.reason == "trial_already_used"


def test_trial_used_at_is_not_moved_by_a_later_grant(access, user_id, db, clock: FakeClock):
    access.start_trial(user_id)
    first = access.state(user_id).trial_used_at

    clock.advance_days(10)
    with db.transaction() as conn:
        access.grant(conn, user_id, plan_by_code("trial"), "admin_grant")

    assert access.state(user_id).trial_used_at == first


# -------------------------------------------------------------------- credits


def test_credits_are_granted_and_spent(access, user_id, db):
    with db.transaction() as conn:
        access.grant(conn, user_id, plan_by_code("single"), "payment")
    assert access.state(user_id).credits == 1

    decision = access.check(user_id)
    access.consume(user_id, decision)

    assert access.state(user_id).credits == 0
    assert access.check(user_id).reason == "no_access"


def test_credits_accumulate(access, user_id, db):
    for _ in range(3):
        with db.transaction() as conn:
            access.grant(conn, user_id, plan_by_code("single"), "payment")

    assert access.state(user_id).credits == 3


def test_spending_a_credit_you_do_not_have_raises(access, user_id):
    """Two audits racing on one credit must not both go through."""
    from access.plans import AccessDecision

    fake = AccessDecision(True, "credit", consumes_credit=True)

    with pytest.raises(RuntimeError, match="no credit"):
        access.consume(user_id, fake)


def test_a_failed_consume_writes_no_usage_row(access, user_id, db):
    from access.plans import AccessDecision

    with pytest.raises(RuntimeError):
        access.consume(user_id, AccessDecision(True, "credit", consumes_credit=True))

    assert db.scalar("SELECT COUNT(*) FROM usage_log", default=0) == 0


# ---------------------------------------------------------- the rolling limit


def test_the_daily_limit_is_a_rolling_window(access, user_id, db, clock: FakeClock):
    """Not "today": a calendar day resets at a time that depends on the
    server timezone, which hands users in other countries a double quota."""
    with db.transaction() as conn:
        access.grant(conn, user_id, plan_by_code("basic"), "payment")

    for _ in range(10):
        access.consume(user_id, access.check(user_id))
    assert access.check(user_id).reason == "daily_limit_reached"

    clock.advance(DAY * 0.9)
    assert access.check(user_id).reason == "daily_limit_reached"

    clock.advance(DAY * 0.2)  # the first audits are now over 24h old
    assert access.check(user_id).allowed


def test_usage_frees_up_gradually(access, user_id, db, clock: FakeClock):
    with db.transaction() as conn:
        access.grant(conn, user_id, plan_by_code("basic"), "payment")

    for _ in range(10):
        access.consume(user_id, access.check(user_id))
        clock.advance(600)  # ten minutes between audits

    # Move to just past 24h after the *first* audit: that one has aged out of
    # the window and the other nine have not.
    clock.advance(DAY - 6_000 + 1)

    assert access.state(user_id).used_in_last_24h == 9
    assert access.check(user_id).allowed


# ------------------------------------------------------------ periods stacking


def test_buying_while_subscribed_extends(access, user_id, db, clock: FakeClock):
    basic = plan_by_code("basic")
    with db.transaction() as conn:
        access.grant(conn, user_id, basic, "payment")
    clock.advance_days(27)

    with db.transaction() as conn:
        access.grant(conn, user_id, basic, "payment")

    days_left = (access.state(user_id).active_until - clock()) / DAY
    assert days_left == pytest.approx(33.0, abs=0.01)


def test_the_longest_period_is_the_active_one(access, user_id, db):
    """A Pro period bought on top of Basic must not be hidden by it."""
    with db.transaction() as conn:
        access.grant(conn, user_id, plan_by_code("basic"), "payment")
        access.grant(conn, user_id, plan_by_code("pro"), "payment")

    assert access.state(user_id).active_plan_code == "pro"


# ------------------------------------------------------------- block / revoke


def test_blocking_denies_access(access, user_id, db):
    with db.transaction() as conn:
        access.grant(conn, user_id, plan_by_code("pro"), "payment")

    access.set_blocked(user_id, True)
    assert access.check(user_id).reason == "blocked"

    access.set_blocked(user_id, False)
    assert access.check(user_id).allowed


def test_revoke_ends_active_periods_only(access, user_id, db, clock: FakeClock):
    with db.transaction() as conn:
        access.grant(conn, user_id, plan_by_code("basic"), "payment")

    revoked = access.revoke_all(user_id)

    assert revoked == 1
    assert access.state(user_id).active_plan_code is None
    # Running it again is a no-op rather than an error.
    assert access.revoke_all(user_id) == 0


def test_revoke_keeps_the_history(access, user_id, db):
    with db.transaction() as conn:
        access.grant(conn, user_id, plan_by_code("basic"), "payment")
    access.revoke_all(user_id)

    assert db.scalar("SELECT COUNT(*) FROM entitlements", default=0) == 1


def test_the_source_of_access_is_recorded(access, user_id, db):
    """"Why does this user have a plan?" should be one query, not a guess."""
    with db.transaction() as conn:
        access.grant(conn, user_id, plan_by_code("pro"), "admin_grant")

    assert db.scalar("SELECT source FROM entitlements WHERE user_id = ?", (user_id,)) == (
        "admin_grant"
    )


def test_user_id_fixture_matches_the_telegram_id(access, user_id):
    assert access.state(user_id).tg_id == USER_TG_ID
