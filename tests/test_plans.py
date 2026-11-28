"""Plan rules, as pure functions.

No database, no clock, no bot. These are the tests that get read when someone
asks "what happens if a user buys Basic while Pro is still active?" - and
they run in milliseconds, so they can be as exhaustive as the question.
"""

from __future__ import annotations

import pytest

from access.plans import (
    DAY,
    PLANS,
    PURCHASABLE,
    TRIAL,
    can_start_trial,
    decide_access,
    extended_expiry,
    plan_by_code,
)

NOW = 1_700_000_000.0


# --------------------------------------------------------------- the catalogue


def test_every_price_is_an_integer_of_minor_units() -> None:
    """Money as float is how 499.00 becomes 498.99999999999994."""
    for plan in PLANS.values():
        assert isinstance(plan.amount, int)


def test_the_trial_is_not_for_sale() -> None:
    assert "trial" not in PURCHASABLE
    assert TRIAL.amount == 0


def test_every_paid_plan_grants_something() -> None:
    for plan in PURCHASABLE.values():
        assert plan.duration_days or plan.credits, f"{plan.code} grants nothing"


def test_plan_codes_match_their_keys() -> None:
    for code, plan in PLANS.items():
        assert plan.code == code


def test_price_display() -> None:
    assert plan_by_code("basic").price_display == "499.00 RUB"


def test_unknown_plan_raises() -> None:
    with pytest.raises(ValueError, match="unknown plan"):
        plan_by_code("enterprise")


# ------------------------------------------------------------ access decisions


def test_active_subscription_allows() -> None:
    decision = decide_access(
        is_blocked=False, active_plan_code="basic", credits=0, used_in_last_24h=0
    )
    assert decision.allowed
    assert decision.reason == "subscription"
    assert not decision.consumes_credit


def test_no_plan_and_no_credits_denies() -> None:
    decision = decide_access(
        is_blocked=False, active_plan_code=None, credits=0, used_in_last_24h=0
    )
    assert not decision.allowed
    assert decision.reason == "no_access"


def test_credits_allow_without_a_subscription() -> None:
    decision = decide_access(
        is_blocked=False, active_plan_code=None, credits=2, used_in_last_24h=0
    )
    assert decision.allowed
    assert decision.reason == "credit"
    assert decision.consumes_credit


def test_a_subscriber_does_not_burn_a_credit() -> None:
    """Order matters: someone with both must not lose the one-off they bought."""
    decision = decide_access(
        is_blocked=False, active_plan_code="basic", credits=5, used_in_last_24h=0
    )
    assert decision.reason == "subscription"
    assert not decision.consumes_credit


def test_blocked_beats_everything() -> None:
    decision = decide_access(
        is_blocked=True, active_plan_code="pro", credits=10, used_in_last_24h=0
    )
    assert not decision.allowed
    assert decision.reason == "blocked"


def test_daily_limit_denies_at_the_cap() -> None:
    basic = plan_by_code("basic")
    at_cap = decide_access(
        is_blocked=False,
        active_plan_code="basic",
        credits=0,
        used_in_last_24h=basic.audits_per_day,
    )
    below = decide_access(
        is_blocked=False,
        active_plan_code="basic",
        credits=0,
        used_in_last_24h=basic.audits_per_day - 1,
    )
    assert not at_cap.allowed
    assert at_cap.reason == "daily_limit_reached"
    assert below.allowed


def test_the_limit_message_says_what_the_limit_is() -> None:
    """A denial a user cannot act on generates a support message."""
    decision = decide_access(
        is_blocked=False, active_plan_code="basic", credits=0, used_in_last_24h=10
    )
    assert "10" in decision.message
    assert "24h" in decision.message


def test_trial_is_reported_as_a_trial_not_a_subscription() -> None:
    """Useful in analytics: trial usage and paid usage are different numbers."""
    decision = decide_access(
        is_blocked=False, active_plan_code="trial", credits=0, used_in_last_24h=0
    )
    assert decision.allowed
    assert decision.reason == "trial"


def test_a_plan_without_a_daily_cap_is_unlimited() -> None:
    assert plan_by_code("single").audits_per_day == 0
    decision = decide_access(
        is_blocked=False, active_plan_code="single", credits=0, used_in_last_24h=10_000
    )
    assert decision.allowed


# -------------------------------------------------------------------- expiry


def test_a_lapsed_subscription_starts_fresh() -> None:
    basic = plan_by_code("basic")
    expired_last_week = NOW - 7 * DAY

    assert extended_expiry(expired_last_week, basic, NOW) == NOW + 30 * DAY


def test_no_previous_subscription_starts_from_now() -> None:
    assert extended_expiry(None, plan_by_code("basic"), NOW) == NOW + 30 * DAY


def test_renewing_early_adds_to_the_time_left() -> None:
    """Thirty days bought three days early is thirty-three days, not twenty-seven.

    The version that replaces the expiry is the one users notice.
    """
    three_days_left = NOW + 3 * DAY

    result = extended_expiry(three_days_left, plan_by_code("basic"), NOW)

    assert result == NOW + 33 * DAY


def test_expiry_exactly_now_counts_as_lapsed() -> None:
    assert extended_expiry(NOW, plan_by_code("basic"), NOW) == NOW + 30 * DAY


def test_a_credits_plan_has_no_duration() -> None:
    single = plan_by_code("single")
    assert single.duration_seconds == 0
    assert extended_expiry(None, single, NOW) == NOW


# --------------------------------------------------------------------- trial


def test_trial_is_available_once() -> None:
    assert can_start_trial(None).allowed


def test_trial_cannot_be_taken_twice() -> None:
    decision = can_start_trial(NOW - 365 * DAY)

    assert not decision.allowed
    assert decision.reason == "trial_already_used"
