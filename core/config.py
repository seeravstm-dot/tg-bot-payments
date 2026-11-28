"""Configuration from the environment, validated at startup.

Deliberately strict: a bot that starts with a missing payment secret and only
discovers it when the first notification arrives has already lost a payment.
Everything that must be present is checked in :meth:`Settings.load`, which
fails loudly before the bot accepts a single message.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

__all__ = ["Settings", "ConfigError"]


class ConfigError(RuntimeError):
    """Something required is missing or unusable."""


@dataclass(frozen=True, slots=True)
class Settings:
    bot_token: str
    owner_ids: frozenset[int]
    database_path: str = "data/bot.db"

    provider: str = "fake"  # fake | yookassa
    yookassa_shop_id: str = ""
    yookassa_secret_key: str = ""
    webhook_secret: str = ""
    #: Networks the provider sends notifications from. Taken from the
    #: provider's documentation, not hard-coded here: they change, and a
    #: hard-coded list turns that into an outage.
    allowed_networks: tuple[str, ...] = ()
    #: Networks your own reverse proxy sits in. Only requests arriving from
    #: these are allowed to set X-Forwarded-For.
    trusted_proxies: tuple[str, ...] = ()

    return_url: str = "https://t.me"
    webhook_host: str = "0.0.0.0"
    webhook_port: int = 8080
    log_level: str = "INFO"

    extra: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, env: dict[str, str] | None = None) -> Settings:
        env = dict(os.environ if env is None else env)

        token = env.get("BOT_TOKEN", "").strip()
        if not token:
            raise ConfigError("BOT_TOKEN is required")

        owners = _int_set(env.get("OWNER_IDS", ""))
        if not owners:
            raise ConfigError(
                "OWNER_IDS is required - without an owner nobody can run admin "
                "commands, and there is no way to add one later without a deploy"
            )

        provider = env.get("PAYMENT_PROVIDER", "fake").strip().lower()
        if provider not in {"fake", "yookassa"}:
            raise ConfigError(f"unknown PAYMENT_PROVIDER: {provider!r}")

        settings = cls(
            bot_token=token,
            owner_ids=owners,
            database_path=env.get("DATABASE_PATH", "data/bot.db"),
            provider=provider,
            yookassa_shop_id=env.get("YOOKASSA_SHOP_ID", "").strip(),
            yookassa_secret_key=env.get("YOOKASSA_SECRET_KEY", "").strip(),
            webhook_secret=env.get("WEBHOOK_SECRET", "").strip(),
            allowed_networks=_csv(env.get("WEBHOOK_ALLOWED_NETWORKS", "")),
            trusted_proxies=_csv(env.get("TRUSTED_PROXIES", "")),
            return_url=env.get("RETURN_URL", "https://t.me"),
            webhook_host=env.get("WEBHOOK_HOST", "0.0.0.0"),
            webhook_port=int(env.get("WEBHOOK_PORT", "8080")),
            log_level=env.get("LOG_LEVEL", "INFO").upper(),
        )
        settings.validate()
        return settings

    def validate(self) -> None:
        if self.provider == "yookassa":
            if not (self.yookassa_shop_id and self.yookassa_secret_key):
                raise ConfigError(
                    "YOOKASSA_SHOP_ID and YOOKASSA_SECRET_KEY are required "
                    "when PAYMENT_PROVIDER=yookassa"
                )
            if not self.allowed_networks:
                raise ConfigError(
                    "WEBHOOK_ALLOWED_NETWORKS is required when PAYMENT_PROVIDER=yookassa: "
                    "notifications are unsigned, so the source address is the only "
                    "thing authenticating them"
                )
        if self.provider == "fake" and not self.webhook_secret:
            raise ConfigError("WEBHOOK_SECRET is required when PAYMENT_PROVIDER=fake")


def _csv(raw: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _int_set(raw: str) -> frozenset[int]:
    out: set[int] = set()
    for part in _csv(raw):
        try:
            out.add(int(part))
        except ValueError:
            raise ConfigError(f"not a telegram id: {part!r}") from None
    return frozenset(out)
