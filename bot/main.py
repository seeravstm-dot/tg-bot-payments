"""Entry point: the bot and the webhook server in one process.

Both are asyncio, so one process runs them together: ``uvicorn`` serving the
provider's notifications and ``aiogram`` long-polling Telegram. One process
means one SQLite file with no cross-process locking to reason about, which is
the right trade at this scale - and the thing to change first if the bot ever
needs more than one replica.
"""

from __future__ import annotations

import asyncio
import logging

from access.repo import AccessService
from admin.service import AdminService
from core.config import Settings
from core.db import Database
from payments.provider import FakeProvider, PaymentProvider, YooKassaProvider
from payments.service import PaymentService
from payments.webhook import WebhookProcessor

log = logging.getLogger("bot")


def build_provider(settings: Settings) -> PaymentProvider:
    if settings.provider == "yookassa":
        return YooKassaProvider(
            settings.yookassa_shop_id,
            settings.yookassa_secret_key,
            allowed_networks=settings.allowed_networks,
        )
    return FakeProvider(secret=settings.webhook_secret)


async def serve_webhooks(settings: Settings, processor: WebhookProcessor) -> None:
    import uvicorn

    from server import create_app

    app = create_app(processor, trusted_proxies=settings.trusted_proxies)
    config = uvicorn.Config(
        app,
        host=settings.webhook_host,
        port=settings.webhook_port,
        log_level=settings.log_level.lower(),
    )
    await uvicorn.Server(config).serve()


async def serve_bot(settings: Settings, access, payments, admin) -> None:
    from aiogram import Bot, Dispatcher

    from .handlers import setup

    bot = Bot(settings.bot_token)
    dispatcher = Dispatcher()
    dispatcher.include_router(setup(access, payments, admin))

    # Drop messages queued while the bot was down. A restart should not replay
    # an hour of "/buy" taps and create an hour of payments.
    await bot.delete_webhook(drop_pending_updates=True)
    await dispatcher.start_polling(bot, access=access, payments=payments, admin=admin)


async def main() -> None:
    settings = Settings.load()
    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s %(levelname)-7s %(name)s %(message)s",
    )

    db = Database(settings.database_path)
    provider = build_provider(settings)
    access = AccessService(db)
    payments = PaymentService(db, provider, return_url=settings.return_url)
    processor = WebhookProcessor(db, access, provider)
    admin = AdminService(db, access, settings.owner_ids)

    log.info(
        "starting: provider=%s owners=%d webhook=%s:%s",
        settings.provider,
        len(settings.owner_ids),
        settings.webhook_host,
        settings.webhook_port,
    )

    try:
        await asyncio.gather(
            serve_webhooks(settings, processor),
            serve_bot(settings, access, payments, admin),
        )
    finally:
        db.close()


if __name__ == "__main__":
    asyncio.run(main())
