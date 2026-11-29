"""Owner-only operations, with the authorisation check in one place.

The mistake this module avoids: scattering ``if user_id == OWNER_ID`` across
bot handlers. One forgotten check is a stranger granting themselves a plan, so
every method goes through :meth:`AdminService._require_owner` and every call
is written to ``admin_log``.

The log is not decoration. "Why does this user have a Pro plan they never paid
for?" is a question that gets asked, and the answer should be a row, not a
guess.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass

from access.plans import DAY, PLANS, plan_by_code
from access.repo import AccessService
from core.db import Database

__all__ = ["AdminService", "Stats", "NotAuthorised"]


class NotAuthorised(PermissionError):
    """Someone who is not an owner tried an owner action."""


@dataclass(frozen=True, slots=True)
class Stats:
    users: int
    active_subscribers: int
    trials_started: int
    paid_users: int
    revenue: int
    revenue_by_plan: dict[str, int]
    payments_pending: int
    audits_last_24h: int

    @property
    def trial_conversion(self) -> float:
        """Share of trials that turned into a payment, 0.0 to 1.0."""
        if not self.trials_started:
            return 0.0
        return self.paid_users / self.trials_started

    def as_text(self) -> str:
        lines = [
            f"Users: {self.users}",
            f"Active subscribers: {self.active_subscribers}",
            f"Trials started: {self.trials_started}",
            f"Paid users: {self.paid_users}",
            f"Trial to paid: {self.trial_conversion:.0%}",
            f"Revenue: {self.revenue / 100:.2f}",
            f"Payments pending: {self.payments_pending}",
            f"Audits in last 24h: {self.audits_last_24h}",
        ]
        if self.revenue_by_plan:
            lines.append("By plan:")
            lines += [
                f"  {code}: {amount / 100:.2f}"
                for code, amount in sorted(
                    self.revenue_by_plan.items(), key=lambda kv: -kv[1]
                )
            ]
        return "\n".join(lines)


class AdminService:
    def __init__(
        self,
        db: Database,
        access: AccessService,
        owner_ids: frozenset[int],
        *,
        clock=time.time,
    ) -> None:
        self.db = db
        self.access = access
        self.owner_ids = owner_ids
        self._now = clock

    def is_owner(self, tg_id: int) -> bool:
        return tg_id in self.owner_ids

    def _require_owner(self, tg_id: int) -> None:
        if not self.is_owner(tg_id):
            raise NotAuthorised(f"tg_id {tg_id} is not an owner")

    # ---------------------------------------------------------------- reads

    def stats(self, actor_tg_id: int) -> Stats:
        self._require_owner(actor_tg_id)
        now = self._now()

        revenue_rows = self.db.all(
            "SELECT plan_code, SUM(amount) AS total FROM payments "
            " WHERE status = 'succeeded' GROUP BY plan_code"
        )
        revenue_by_plan = {str(r["plan_code"]): int(r["total"]) for r in revenue_rows}

        return Stats(
            users=int(self.db.scalar("SELECT COUNT(*) FROM users", default=0)),
            active_subscribers=int(
                self.db.scalar(
                    "SELECT COUNT(DISTINCT user_id) FROM entitlements WHERE expires_at > ?",
                    (now,),
                    default=0,
                )
            ),
            trials_started=int(
                self.db.scalar(
                    "SELECT COUNT(*) FROM users WHERE trial_used_at IS NOT NULL", default=0
                )
            ),
            paid_users=int(
                self.db.scalar(
                    "SELECT COUNT(DISTINCT user_id) FROM payments WHERE status = 'succeeded'",
                    default=0,
                )
            ),
            revenue=sum(revenue_by_plan.values()),
            revenue_by_plan=revenue_by_plan,
            payments_pending=int(
                self.db.scalar(
                    "SELECT COUNT(*) FROM payments WHERE status = 'pending'", default=0
                )
            ),
            audits_last_24h=int(
                self.db.scalar(
                    "SELECT COUNT(*) FROM usage_log WHERE at > ?", (now - DAY,), default=0
                )
            ),
        )

    def find_user(self, actor_tg_id: int, tg_id: int) -> str:
        """A one-screen answer to "what is going on with this user?"."""
        self._require_owner(actor_tg_id)

        row = self.db.one("SELECT id FROM users WHERE tg_id = ?", (tg_id,))
        if row is None:
            return f"No user with tg_id {tg_id}."

        state = self.access.state(int(row["id"]))
        payments = self.db.all(
            "SELECT plan_code, amount, status, created_at FROM payments "
            " WHERE user_id = ? ORDER BY created_at DESC, id DESC LIMIT 5",
            (state.id,),
        )
        lines = [
            f"tg_id {state.tg_id} (internal {state.id})",
            f"plan: {state.active_plan_code or 'none'}"
            + (f" until {_fmt(state.active_until)}" if state.active_until else ""),
            f"credits: {state.credits}",
            f"trial used: {_fmt(state.trial_used_at) if state.trial_used_at else 'no'}",
            f"blocked: {'yes' if state.is_blocked else 'no'}",
            f"audits in last 24h: {state.used_in_last_24h}",
        ]
        if payments:
            lines.append("recent payments:")
            lines += [
                f"  {p['plan_code']} {int(p['amount']) / 100:.2f} {p['status']} "
                f"{_fmt(p['created_at'])}"
                for p in payments
            ]
        return "\n".join(lines)

    def recent_payments(self, actor_tg_id: int, limit: int = 20) -> list[dict[str, object]]:
        self._require_owner(actor_tg_id)
        rows = self.db.all(
            "SELECT p.provider_payment_id, u.tg_id, p.plan_code, p.amount, p.status, "
            "       p.created_at FROM payments p JOIN users u ON u.id = p.user_id "
            " ORDER BY p.created_at DESC, p.id DESC LIMIT ?",
            (limit,),
        )
        return [dict(row) for row in rows]

    def failed_webhooks(self, actor_tg_id: int, limit: int = 20) -> list[dict[str, object]]:
        """Notifications that were rejected or ignored.

        The first place to look when a user says they paid and got nothing.
        """
        self._require_owner(actor_tg_id)
        rows = self.db.all(
            "SELECT event, payment_id, outcome, received_at FROM webhook_events "
            " WHERE outcome IN ('rejected', 'ignored') "
            " ORDER BY received_at DESC, id DESC LIMIT ?",
            (limit,),
        )
        return [dict(row) for row in rows]

    # --------------------------------------------------------------- writes

    def grant(
        self, actor_tg_id: int, tg_id: int, plan_code: str, *, reason: str = ""
    ) -> str:
        """Give a user a plan without a payment: support, comp, apology."""
        self._require_owner(actor_tg_id)
        plan = plan_by_code(plan_code)
        user_id = self.access.get_or_create_user(tg_id)
        now = self._now()

        with self.db.transaction() as conn:
            expires_at = self.access.grant(conn, user_id, plan, "admin_grant", now=now)
            self._log(
                conn, actor_tg_id, "grant", str(tg_id),
                {"plan": plan_code, "reason": reason},
            )

        if expires_at is None:
            return f"Granted {plan.credits} credit(s) of {plan.title} to {tg_id}."
        return f"Granted {plan.title} to {tg_id}, active until {_fmt(expires_at)}."

    def revoke(self, actor_tg_id: int, tg_id: int, *, reason: str = "") -> str:
        self._require_owner(actor_tg_id)
        row = self.db.one("SELECT id FROM users WHERE tg_id = ?", (tg_id,))
        if row is None:
            return f"No user with tg_id {tg_id}."

        count = self.access.revoke_all(int(row["id"]))
        with self.db.transaction() as conn:
            self._log(conn, actor_tg_id, "revoke", str(tg_id), {"reason": reason})
        return f"Revoked {count} active period(s) for {tg_id}."

    def set_blocked(self, actor_tg_id: int, tg_id: int, blocked: bool) -> str:
        self._require_owner(actor_tg_id)
        row = self.db.one("SELECT id FROM users WHERE tg_id = ?", (tg_id,))
        if row is None:
            return f"No user with tg_id {tg_id}."

        self.access.set_blocked(int(row["id"]), blocked)
        with self.db.transaction() as conn:
            self._log(
                conn, actor_tg_id, "block" if blocked else "unblock", str(tg_id), {}
            )
        return f"{'Blocked' if blocked else 'Unblocked'} {tg_id}."

    def audit_trail(self, actor_tg_id: int, limit: int = 50) -> list[dict[str, object]]:
        self._require_owner(actor_tg_id)
        rows = self.db.all(
            "SELECT actor_id, action, target, detail, at FROM admin_log "
            " ORDER BY at DESC, id DESC LIMIT ?",
            (limit,),
        )
        return [dict(row) for row in rows]

    def _log(self, conn, actor_tg_id: int, action: str, target: str, detail: dict) -> None:
        conn.execute(
            "INSERT INTO admin_log (actor_id, action, target, detail, at) "
            "VALUES (?, ?, ?, ?, ?)",
            (actor_tg_id, action, target, json.dumps(detail, ensure_ascii=False), self._now()),
        )


def plan_menu() -> str:
    lines = ["Plans:"]
    for plan in PLANS.values():
        bits = [plan.title, plan.price_display if plan.amount else "free"]
        if plan.duration_days:
            bits.append(f"{plan.duration_days}d")
        if plan.credits:
            bits.append(f"{plan.credits} audit(s)")
        lines.append("  " + " | ".join(bits))
    return "\n".join(lines)


def _fmt(epoch: float | None) -> str:
    if epoch is None:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(epoch))
