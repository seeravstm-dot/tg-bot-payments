"""Telegram handlers.

Thin by design. Every handler does three things: work out who is asking, call
a service, format the answer. No access rules, no payment logic, no SQL - all
of that is in :mod:`access`, :mod:`payments` and :mod:`admin`, where it can be
tested without a Telegram token.

That split is why the test suite covers the payment flow without ever starting
a bot, and why a pricing change does not require touching this file.
"""

from __future__ import annotations

import logging

from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    CallbackQuery,
)

from access.plans import PURCHASABLE, plan_by_code
from access.repo import AccessService
from admin.service import AdminService, NotAuthorised
from payments.service import PaymentService

log = logging.getLogger("bot.handlers")

router = Router()


def setup(
    access: AccessService, payments: PaymentService, admin: AdminService
) -> Router:
    """Wire the services into the router and return it.

    Passed in rather than imported from a global: it is what lets the handlers
    be exercised against an in-memory database if you ever want to.
    """
    router["access"] = access
    router["payments"] = payments
    router["admin"] = admin
    return router


def plans_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"{plan.title} - {plan.price_display}",
                    callback_data=f"buy:{plan.code}",
                )
            ]
            for plan in PURCHASABLE.values()
        ]
    )


# --------------------------------------------------------------- user commands


@router.message(Command("start"))
async def cmd_start(message: Message, access: AccessService) -> None:
    user_id = access.get_or_create_user(
        message.from_user.id, message.from_user.username
    )
    state = access.state(user_id)

    if state.trial_used_at is None:
        await message.answer(
            "Send me a page URL and I will audit it.\n\n"
            "Your 2-day trial is ready - /trial to start it, or /buy to see plans."
        )
    else:
        await message.answer("Send me a page URL to audit. /status for your plan.")


@router.message(Command("trial"))
async def cmd_trial(message: Message, access: AccessService) -> None:
    user_id = access.get_or_create_user(message.from_user.id)
    decision = access.start_trial(user_id)
    await message.answer(decision.message or decision.reason)


@router.message(Command("status"))
async def cmd_status(message: Message, access: AccessService) -> None:
    user_id = access.get_or_create_user(message.from_user.id)
    state = access.state(user_id)
    decision = access.check(user_id)

    lines = [f"Plan: {state.active_plan_code or 'none'}"]
    if state.active_until:
        lines.append(f"Active until: {_fmt(state.active_until)}")
    if state.credits:
        lines.append(f"One-off audits left: {state.credits}")
    lines.append(f"Used in last 24h: {state.used_in_last_24h}")
    lines.append("")
    lines.append(decision.message)
    await message.answer("\n".join(lines))


@router.message(Command("buy"))
async def cmd_buy(message: Message) -> None:
    await message.answer("Pick a plan:", reply_markup=plans_keyboard())


@router.callback_query(F.data.startswith("buy:"))
async def on_buy(
    callback: CallbackQuery, access: AccessService, payments: PaymentService
) -> None:
    plan_code = callback.data.split(":", 1)[1]
    user_id = access.get_or_create_user(callback.from_user.id)

    try:
        plan = plan_by_code(plan_code)
        purchase = payments.start_purchase(user_id, plan_code)
    except ValueError:
        await callback.answer("That plan is no longer available.", show_alert=True)
        return

    # A double tap lands here twice. PaymentService returns the same payment
    # both times, so the user sees one link and is charged once.
    await callback.message.answer(
        f"{plan.title} - {plan.price_display}\n{purchase.confirmation_url}\n\n"
        "Access is granted automatically once the payment goes through."
    )
    await callback.answer()


@router.message(F.text.startswith("http"))
async def on_url(message: Message, access: AccessService) -> None:
    user_id = access.get_or_create_user(message.from_user.id)
    decision = access.check(user_id)

    if not decision.allowed:
        await message.answer(decision.message, reply_markup=plans_keyboard())
        return

    try:
        access.consume(user_id, decision)
    except RuntimeError:
        # Two audits raced for one credit and this one lost.
        await message.answer("Your last one-off audit was just used. /buy for more.")
        return

    await message.answer(f"{decision.message}\nAuditing {message.text} ...")
    # The audit itself is out of scope for this repository.


# -------------------------------------------------------------- owner commands


@router.message(Command("stats"))
async def cmd_stats(message: Message, admin: AdminService) -> None:
    try:
        await message.answer(admin.stats(message.from_user.id).as_text())
    except NotAuthorised:
        # Silence, not an error message: a stranger probing for admin commands
        # learns nothing from no reply.
        log.info("non-owner %s tried /stats", message.from_user.id)


@router.message(Command("user"))
async def cmd_user(message: Message, admin: AdminService, command: CommandObject) -> None:
    if not command.args:
        await message.answer("Usage: /user <telegram_id>")
        return
    try:
        await message.answer(admin.find_user(message.from_user.id, int(command.args)))
    except NotAuthorised:
        log.info("non-owner %s tried /user", message.from_user.id)
    except ValueError:
        await message.answer("That is not a telegram id.")


@router.message(Command("grant"))
async def cmd_grant(message: Message, admin: AdminService, command: CommandObject) -> None:
    parts = (command.args or "").split(maxsplit=2)
    if len(parts) < 2:
        await message.answer("Usage: /grant <telegram_id> <plan> [reason]")
        return

    tg_id, plan_code = parts[0], parts[1]
    reason = parts[2] if len(parts) > 2 else ""
    try:
        await message.answer(
            admin.grant(message.from_user.id, int(tg_id), plan_code, reason=reason)
        )
    except NotAuthorised:
        log.info("non-owner %s tried /grant", message.from_user.id)
    except ValueError as exc:
        await message.answer(str(exc))


@router.message(Command("revoke"))
async def cmd_revoke(message: Message, admin: AdminService, command: CommandObject) -> None:
    if not command.args:
        await message.answer("Usage: /revoke <telegram_id> [reason]")
        return

    parts = command.args.split(maxsplit=1)
    try:
        await message.answer(
            admin.revoke(
                message.from_user.id,
                int(parts[0]),
                reason=parts[1] if len(parts) > 1 else "",
            )
        )
    except NotAuthorised:
        log.info("non-owner %s tried /revoke", message.from_user.id)
    except ValueError:
        await message.answer("That is not a telegram id.")


@router.message(Command("failed"))
async def cmd_failed(message: Message, admin: AdminService) -> None:
    """Notifications that were rejected or ignored - the support view."""
    try:
        rows = admin.failed_webhooks(message.from_user.id)
    except NotAuthorised:
        log.info("non-owner %s tried /failed", message.from_user.id)
        return

    if not rows:
        await message.answer("No failed notifications.")
        return
    await message.answer(
        "\n".join(
            f"{_fmt(row['received_at'])} {row['event']} {row['payment_id']} "
            f"-> {row['outcome']}"
            for row in rows
        )
    )


def _fmt(epoch: float | None) -> str:
    import time

    if epoch is None:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(epoch))
