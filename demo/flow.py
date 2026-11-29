"""The whole subscription lifecycle, without Telegram and without a provider.

Run it:

    python -m demo.flow

It walks a user from first contact to a paid plan and then deliberately does
the things that break payment integrations: delivers the same success four
times, delivers a success for the wrong amount, delivers a late cancellation
after the payment already succeeded, and burns through a daily limit.

The clock is a variable, so a two-day trial expiring takes no real time.
Nothing here is mocked except the provider and the clock: the database, the
idempotency keys and the access rules are the real ones.
"""

from __future__ import annotations

import logging
import time

from access.plans import PLANS, TRIAL
from access.repo import AccessService
from admin.service import AdminService
from core.db import Database
from payments.provider import FakeProvider
from payments.service import PaymentService
from payments.webhook import WebhookProcessor

OWNER_TG_ID = 1
USER_TG_ID = 777_000


class Clock:
    """A clock you can push forward."""

    def __init__(self, now: float | None = None) -> None:
        self.now = now if now is not None else time.time()

    def __call__(self) -> float:
        return self.now

    def advance_days(self, days: float) -> None:
        self.now += days * 86_400
        print(f"\n  ... {days:g} day(s) pass ...")


def step(title: str) -> None:
    print(f"\n{'=' * 68}\n{title}\n{'=' * 68}")


def show(label: str, value: object) -> None:
    print(f"  {label:<34} {value}")


def main() -> None:
    # The modules under test log rejections as warnings, which is right in
    # production and only scrambles the transcript here.
    logging.disable(logging.WARNING)

    clock = Clock()
    db = Database(":memory:")
    provider = FakeProvider(secret="demo-secret")
    access = AccessService(db, clock=clock)
    payments = PaymentService(db, provider, clock=clock)
    webhooks = WebhookProcessor(db, access, provider, clock=clock)
    admin = AdminService(db, access, frozenset({OWNER_TG_ID}), clock=clock)

    step("1. A new user arrives and starts the trial")
    user_id = access.get_or_create_user(USER_TG_ID, "new_user")
    show("access before trial:", access.check(user_id).reason)
    decision = access.start_trial(user_id)
    show("trial started:", decision.message)
    show("access now:", access.check(user_id).reason)

    step("2. The trial is used up, then asked for again")
    for _ in range(3):
        access.consume(user_id, access.check(user_id))
    denied = access.check(user_id)
    show(f"after {TRIAL.audits_per_day} audits:", f"{denied.allowed} / {denied.reason}")
    clock.advance_days(2.1)
    show("after the trial expires:", access.check(user_id).reason)
    show("asking for a second trial:", access.start_trial(user_id).reason)

    step("3. The user buys the Basic plan")
    purchase = payments.start_purchase(user_id, "basic")
    show("payment id:", purchase.payment_id)
    show("amount:", purchase.plan.price_display)
    show("access while pending:", access.check(user_id).reason)

    step("4. The provider delivers payment.succeeded")
    body = provider.notification(purchase.payment_id, "payment.succeeded", 49_900)
    result = webhooks.process(raw_body=body, signature=provider.sign(body))
    show("outcome:", result.outcome)
    state = access.state(user_id)
    show("plan:", state.active_plan_code)
    show("active until:", time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(state.active_until)))
    first_expiry = state.active_until

    step("5. The provider delivers it three more times")
    print("  A provider guarantees at-least-once delivery, so this is normal,")
    print("  not an attack. Each retry must change nothing.\n")
    for attempt in range(2, 5):
        result = webhooks.process(raw_body=body, signature=provider.sign(body))
        show(f"delivery #{attempt}:", result.outcome)
    unchanged = access.state(user_id).active_until == first_expiry
    show("expiry moved?", "no" if unchanged else "YES - BUG")

    step("6. A notification with an unsigned body, and one with a wrong amount")
    show("no signature:", webhooks.process(raw_body=body, signature=None).outcome)
    show("wrong signature:", webhooks.process(raw_body=body, signature="deadbeef").outcome)

    tampered = provider.notification(purchase.payment_id, "payment.succeeded", 100)
    result = webhooks.process(raw_body=tampered, signature=provider.sign(tampered))
    show("amount 1.00 instead of 499.00:", result.outcome)
    print(f"      reason: {result.detail}")

    step("7. A late cancellation arrives after the payment succeeded")
    print("  Notifications are not ordered. A late one must not un-pay a payment.\n")
    late = provider.notification(purchase.payment_id, "payment.canceled", 49_900)
    result = webhooks.process(raw_body=late, signature=provider.sign(late))
    show("outcome:", result.outcome)
    show("plan still active:", access.state(user_id).active_plan_code)

    step("8. Renewing early adds to the time left")
    clock.advance_days(27)
    before = access.state(user_id).active_until
    renewal = payments.start_purchase(user_id, "basic")
    body = provider.notification(renewal.payment_id, "payment.succeeded", 49_900)
    webhooks.process(raw_body=body, signature=provider.sign(body))
    after = access.state(user_id).active_until
    show("days left before renewal:", f"{(before - clock()) / 86_400:.1f}")
    show("days left after renewal:", f"{(after - clock()) / 86_400:.1f}")
    print("      (33, not 30: the three unused days were paid for)")

    step("9. A one-off purchase, used once")
    single = payments.start_purchase(user_id, "single")
    body = provider.notification(single.payment_id, "payment.succeeded", 29_000)
    webhooks.process(raw_body=body, signature=provider.sign(body))
    show("credits:", access.state(user_id).credits)
    decision = access.check(user_id)
    show("decision basis:", decision.reason)
    print("      (subscription, not credit: an active plan is used first so the")
    print("       one-off audit is not silently burnt)")

    step("10. What the owner sees")
    print(admin.stats(OWNER_TG_ID).as_text())
    print()
    print(admin.find_user(OWNER_TG_ID, USER_TG_ID))

    step("11. An ordinary user running an owner command")
    try:
        admin.stats(USER_TG_ID)
    except PermissionError as exc:
        show("refused:", exc)

    step("Plans on offer")
    for plan in PLANS.values():
        show(plan.code, f"{plan.title} - {plan.price_display or 'free'}")

    db.close()
    print("\nDone. Nothing above touched a network.\n")


if __name__ == "__main__":
    main()
