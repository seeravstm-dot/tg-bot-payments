"""Creating a payment, and the idempotency key that stops double charges.

The notification side gets all the attention, but the creation side has its
own double-spend: a user taps "Pay" twice, or the handler times out and the
bot retries, and the provider creates two payments. Providers solve this with
an idempotency key supplied by the caller - and the key has to be derived from
*what the user is buying*, not generated fresh, or it does nothing.
"""

from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass

from access.plans import PURCHASABLE, Plan, plan_by_code
from core.db import Database

from .provider import CreatedPayment, PaymentProvider

__all__ = ["PaymentService", "PendingPurchase"]

log = logging.getLogger("payments.service")

#: How long one "attempt to buy" keeps the same idempotency key. Long enough
#: to cover a double tap and a retry, short enough that a user who genuinely
#: wants to buy the same plan again an hour later gets a new payment.
PURCHASE_WINDOW = 900.0


@dataclass(frozen=True, slots=True)
class PendingPurchase:
    payment_id: str
    confirmation_url: str
    plan: Plan
    reused: bool = False


class PaymentService:
    def __init__(
        self,
        db: Database,
        provider: PaymentProvider,
        *,
        return_url: str = "https://t.me/your_bot",
        clock=time.time,
    ) -> None:
        self.db = db
        self.provider = provider
        self.return_url = return_url
        self._now = clock

    def start_purchase(self, user_id: int, plan_code: str) -> PendingPurchase:
        """Create (or re-find) a payment for this user and plan."""
        if plan_code not in PURCHASABLE:
            raise ValueError(f"plan {plan_code!r} is not for sale")
        plan = plan_by_code(plan_code)
        now = self._now()

        existing = self.db.one(
            "SELECT provider_payment_id FROM payments "
            " WHERE user_id = ? AND plan_code = ? AND status = 'pending' "
            "   AND created_at > ? ORDER BY created_at DESC LIMIT 1",
            (user_id, plan_code, now - PURCHASE_WINDOW),
        )

        key = self._idempotency_key(user_id, plan_code, now)
        created = self.provider.create_payment(
            amount=plan.amount,
            currency=plan.currency,
            description=f"{plan.title} - user {user_id}",
            idempotency_key=key,
            metadata={"user_id": str(user_id), "plan_code": plan_code},
            return_url=self.return_url,
        )

        if existing and existing["provider_payment_id"] == created.provider_payment_id:
            # The provider recognised the key and handed back the same payment.
            return PendingPurchase(
                created.provider_payment_id, created.confirmation_url, plan, reused=True
            )

        self._record(user_id, plan, created, now)
        return PendingPurchase(created.provider_payment_id, created.confirmation_url, plan)

    def _idempotency_key(self, user_id: int, plan_code: str, now: float) -> str:
        """Stable for one user, one plan, one time window.

        A key generated per request - ``uuid4()`` in the handler - is worse
        than no key at all: it looks like protection and provides none.
        """
        window = int(now // PURCHASE_WINDOW)
        raw = f"{user_id}:{plan_code}:{window}"
        return hashlib.sha256(raw.encode()).hexdigest()[:32]

    def _record(
        self, user_id: int, plan: Plan, created: CreatedPayment, now: float
    ) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO payments "
                "(provider_payment_id, user_id, plan_code, amount, currency, "
                " status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)",
                (
                    created.provider_payment_id,
                    user_id,
                    plan.code,
                    plan.amount,
                    plan.currency,
                    now,
                    now,
                ),
            )
        log.info(
            "payment %s created for user %s (%s)",
            created.provider_payment_id,
            user_id,
            plan.code,
        )

    def payment(self, provider_payment_id: str):
        return self.db.one(
            "SELECT * FROM payments WHERE provider_payment_id = ?", (provider_payment_id,)
        )
