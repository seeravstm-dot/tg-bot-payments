"""The plan catalogue and the access decision.

Everything about what a user is allowed to do lives here, in pure functions
over plain data, because this is the part product people change weekly. It
takes no database handle and sends no messages, so a pricing change is a
one-line edit with a test next to it rather than an archaeology expedition
through bot handlers.

Three rules that came out of real support tickets:

* **A trial is once per account, forever.** ``users.trial_used_at`` is set the
  first time and never cleared, so cancelling does not earn another one.
* **Buying while subscribed extends, it does not replace.** Someone who
  renews three days early paid for thirty days and should get thirty-three,
  not twenty-seven. Replacing is the version users notice and complain about.
* **A daily cap is counted over a rolling 24 hours, not "today".** A calendar
  day means the cap resets at a time that depends on the server's timezone,
  which is how a user in another country gets twice the quota.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

__all__ = [
    "Plan",
    "PLANS",
    "TRIAL",
    "AccessDecision",
    "plan_by_code",
    "decide_access",
    "extended_expiry",
    "DAY",
]

DAY = 86_400.0

Source = Literal["payment", "trial", "admin_grant"]
Reason = Literal[
    "subscription",
    "trial",
    "credit",
    "no_access",
    "trial_already_used",
    "daily_limit_reached",
    "blocked",
]


@dataclass(frozen=True, slots=True)
class Plan:
    code: str
    title: str
    #: Minor units: kopecks for RUB. Never a float.
    amount: int
    currency: str
    #: ``0`` means the plan is not time-based - it grants credits instead.
    duration_days: int = 0
    #: Credits granted on purchase, for one-off products.
    credits: int = 0
    competitor_limit: int = 0
    audits_per_day: int = 0
    is_trial: bool = False

    @property
    def price_display(self) -> str:
        return f"{self.amount / 100:.2f} {self.currency}"

    @property
    def duration_seconds(self) -> float:
        return self.duration_days * DAY


TRIAL = Plan(
    code="trial",
    title="Trial, 2 days",
    amount=0,
    currency="RUB",
    duration_days=2,
    competitor_limit=1,
    audits_per_day=3,
    is_trial=True,
)

PLANS: dict[str, Plan] = {
    plan.code: plan
    for plan in (
        TRIAL,
        Plan(
            code="single",
            title="One audit",
            amount=29_000,  # 290.00 RUB
            currency="RUB",
            credits=1,
        ),
        Plan(
            code="basic",
            title="Basic, 30 days",
            amount=49_900,  # 499.00 RUB
            currency="RUB",
            duration_days=30,
            competitor_limit=3,
            audits_per_day=10,
        ),
        Plan(
            code="pro",
            title="Pro, 30 days",
            amount=149_900,  # 1499.00 RUB
            currency="RUB",
            duration_days=30,
            competitor_limit=15,
            audits_per_day=100,
        ),
    )
}

#: Plans a user can buy. The trial is granted, not sold.
PURCHASABLE = {code: plan for code, plan in PLANS.items() if not plan.is_trial}


def plan_by_code(code: str) -> Plan:
    try:
        return PLANS[code]
    except KeyError:
        raise ValueError(f"unknown plan: {code!r}") from None


@dataclass(frozen=True, slots=True)
class AccessDecision:
    """Why a user may or may not run an audit right now."""

    allowed: bool
    reason: Reason
    #: Set when the decision consumes a one-off credit, so the caller knows to
    #: decrement. Keeping the decision and the side effect separate is what
    #: makes this function testable.
    consumes_credit: bool = False
    plan_code: str | None = None
    message: str = ""


def decide_access(
    *,
    is_blocked: bool,
    active_plan_code: str | None,
    credits: int,
    used_in_last_24h: int,
) -> AccessDecision:
    """Decide whether an audit may run, and on what basis.

    Order matters: an active subscription is checked before credits, so a
    subscriber does not silently burn a one-off audit they bought earlier.
    """
    if is_blocked:
        return AccessDecision(
            False, "blocked", message="This account is blocked. Reply here if that is wrong."
        )

    if active_plan_code is not None:
        plan = plan_by_code(active_plan_code)
        if plan.audits_per_day and used_in_last_24h >= plan.audits_per_day:
            return AccessDecision(
                False,
                "daily_limit_reached",
                plan_code=plan.code,
                message=(
                    f"Daily limit reached: {plan.audits_per_day} audits per 24h on "
                    f"{plan.title}. It frees up as your earlier audits pass 24 hours."
                ),
            )
        return AccessDecision(
            True,
            "trial" if plan.is_trial else "subscription",
            plan_code=plan.code,
            message=f"Running on {plan.title}.",
        )

    if credits > 0:
        return AccessDecision(
            True,
            "credit",
            consumes_credit=True,
            plan_code="single",
            message=f"Using 1 of your {credits} one-off audits.",
        )

    return AccessDecision(
        False, "no_access", message="No active plan. Pick one with /buy."
    )


def extended_expiry(current_expiry: float | None, plan: Plan, now: float) -> float:
    """Where a purchase should push the expiry to.

    Renewing early adds to the time left instead of throwing it away; a lapsed
    subscription starts fresh from now.
    """
    base = current_expiry if current_expiry and current_expiry > now else now
    return base + plan.duration_seconds


def can_start_trial(trial_used_at: float | None) -> AccessDecision:
    if trial_used_at is not None:
        return AccessDecision(
            False,
            "trial_already_used",
            message="The trial has already been used on this account.",
        )
    return AccessDecision(True, "trial", plan_code=TRIAL.code)
