"""Reading and writing access state.

Every write here takes an explicit ``conn``, which is how the atomicity in
:mod:`payments.webhook` is possible: the caller opens one transaction and
passes it in, so granting access and recording the payment either both happen
or neither does. Functions that quietly open their own transaction cannot be
composed, and a payment system is exactly where that bites.
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass

from core.db import Database

from .plans import DAY, AccessDecision, Plan, can_start_trial, decide_access, extended_expiry

__all__ = ["AccessService", "UserState"]


@dataclass(frozen=True, slots=True)
class UserState:
    id: int
    tg_id: int
    username: str | None
    is_blocked: bool
    credits: int
    trial_used_at: float | None
    active_plan_code: str | None
    active_until: float | None
    used_in_last_24h: int

    @property
    def has_active_plan(self) -> bool:
        return self.active_plan_code is not None


class AccessService:
    def __init__(self, db: Database, *, clock=time.time) -> None:
        self.db = db
        self._now = clock

    # ------------------------------------------------------------- reading

    def get_or_create_user(self, tg_id: int, username: str | None = None) -> int:
        """Return the internal user id, creating the row on first contact."""
        row = self.db.one("SELECT id FROM users WHERE tg_id = ?", (tg_id,))
        if row is not None:
            return int(row["id"])

        now = self._now()
        with self.db.transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO users (tg_id, username, created_at) VALUES (?, ?, ?)",
                (tg_id, username, now),
            )
            return int(cursor.lastrowid)

    def state(self, user_id: int) -> UserState:
        """Everything needed for an access decision, in two queries."""
        user = self.db.one("SELECT * FROM users WHERE id = ?", (user_id,))
        if user is None:
            raise KeyError(f"unknown user: {user_id}")

        now = self._now()
        active = self.db.one(
            "SELECT plan_code, expires_at FROM entitlements "
            " WHERE user_id = ? AND expires_at > ? "
            " ORDER BY expires_at DESC LIMIT 1",
            (user_id, now),
        )
        used = self.db.scalar(
            "SELECT COUNT(*) FROM usage_log WHERE user_id = ? AND at > ?",
            (user_id, now - DAY),
            default=0,
        )
        return UserState(
            id=int(user["id"]),
            tg_id=int(user["tg_id"]),
            username=user["username"],
            is_blocked=bool(user["is_blocked"]),
            credits=int(user["audit_credits"]),
            trial_used_at=user["trial_used_at"],
            active_plan_code=active["plan_code"] if active else None,
            active_until=active["expires_at"] if active else None,
            used_in_last_24h=int(used),
        )

    def check(self, user_id: int) -> AccessDecision:
        state = self.state(user_id)
        return decide_access(
            is_blocked=state.is_blocked,
            active_plan_code=state.active_plan_code,
            credits=state.credits,
            used_in_last_24h=state.used_in_last_24h,
        )

    # ------------------------------------------------------------- writing

    def grant(
        self,
        conn: sqlite3.Connection,
        user_id: int,
        plan: Plan,
        source: str,
        *,
        now: float | None = None,
    ) -> float | None:
        """Apply a plan to a user inside the caller's transaction.

        Returns the new expiry, or ``None`` for a credits-only plan. Time-based
        plans extend an active period rather than replacing it.
        """
        now = self._now() if now is None else now

        if plan.credits:
            conn.execute(
                "UPDATE users SET audit_credits = audit_credits + ? WHERE id = ?",
                (plan.credits, user_id),
            )

        if not plan.duration_days:
            return None

        row = conn.execute(
            "SELECT MAX(expires_at) AS e FROM entitlements WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        expires_at = extended_expiry(row["e"] if row else None, plan, now)

        conn.execute(
            "INSERT INTO entitlements "
            "(user_id, plan_code, source, starts_at, expires_at, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (user_id, plan.code, source, now, expires_at, now),
        )
        if plan.is_trial:
            # Set once, never cleared: one trial per account, forever.
            conn.execute(
                "UPDATE users SET trial_used_at = ? WHERE id = ? AND trial_used_at IS NULL",
                (now, user_id),
            )
        return expires_at

    def start_trial(self, user_id: int) -> AccessDecision:
        from .plans import TRIAL

        state = self.state(user_id)
        decision = can_start_trial(state.trial_used_at)
        if not decision.allowed:
            return decision

        with self.db.transaction() as conn:
            expires_at = self.grant(conn, user_id, TRIAL, "trial")
        return AccessDecision(
            True,
            "trial",
            plan_code=TRIAL.code,
            message=f"Trial active until {_fmt(expires_at)}.",
        )

    def consume(self, user_id: int, decision: AccessDecision, action: str = "audit") -> None:
        """Record a use, and spend a credit if that is what paid for it.

        Both writes are in one transaction: a credit spent without a usage row
        is money taken for nothing, and a usage row without the credit spent
        is a free audit.
        """
        now = self._now()
        with self.db.transaction() as conn:
            if decision.consumes_credit:
                updated = conn.execute(
                    "UPDATE users SET audit_credits = audit_credits - 1 "
                    " WHERE id = ? AND audit_credits > 0",
                    (user_id,),
                ).rowcount
                if not updated:
                    # Two audits started at the same moment on one credit.
                    raise RuntimeError("no credit left to spend")
            conn.execute(
                "INSERT INTO usage_log (user_id, action, at) VALUES (?, ?, ?)",
                (user_id, action, now),
            )

    def set_blocked(self, user_id: int, blocked: bool) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE users SET is_blocked = ? WHERE id = ?", (int(blocked), user_id)
            )

    def revoke_all(self, user_id: int) -> int:
        """Expire every active period. Used by admin and by refunds."""
        now = self._now()
        with self.db.transaction() as conn:
            return conn.execute(
                "UPDATE entitlements SET expires_at = ? "
                " WHERE user_id = ? AND expires_at > ?",
                (now, user_id, now),
            ).rowcount


def _fmt(epoch: float | None) -> str:
    if epoch is None:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(epoch))
