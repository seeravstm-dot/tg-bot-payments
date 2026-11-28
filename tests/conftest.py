"""Shared fixtures.

Everything runs against a real in-memory SQLite database and a real
``FakeProvider`` that really signs its notifications. The only things faked
are the clock and the network: a test that stubs out signature verification
or the database proves nothing about either.
"""

from __future__ import annotations

import pytest

from access.repo import AccessService
from admin.service import AdminService
from core.db import Database
from payments.provider import FakeProvider
from payments.service import PaymentService
from payments.webhook import WebhookProcessor

OWNER_TG_ID = 1
USER_TG_ID = 777_000


class FakeClock:
    """Epoch seconds that only move when a test says so."""

    def __init__(self, now: float = 1_700_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds

    def advance_days(self, days: float) -> None:
        self.now += days * 86_400


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def db() -> Database:
    with Database(":memory:") as database:
        yield database


@pytest.fixture
def provider() -> FakeProvider:
    return FakeProvider(secret="unit-test-secret")


@pytest.fixture
def access(db: Database, clock: FakeClock) -> AccessService:
    return AccessService(db, clock=clock)


@pytest.fixture
def payments(db: Database, provider: FakeProvider, clock: FakeClock) -> PaymentService:
    return PaymentService(db, provider, clock=clock)


@pytest.fixture
def webhooks(
    db: Database, access: AccessService, provider: FakeProvider, clock: FakeClock
) -> WebhookProcessor:
    return WebhookProcessor(db, access, provider, clock=clock)


@pytest.fixture
def admin(db: Database, access: AccessService, clock: FakeClock) -> AdminService:
    return AdminService(db, access, frozenset({OWNER_TG_ID}), clock=clock)


@pytest.fixture
def user_id(access: AccessService) -> int:
    return access.get_or_create_user(USER_TG_ID, "tester")


@pytest.fixture
def deliver(provider: FakeProvider, webhooks: WebhookProcessor):
    """Deliver a correctly signed notification, the way the provider would."""

    def _deliver(payment_id: str, event: str, amount: int, currency: str = "RUB"):
        body = provider.notification(payment_id, event, amount, currency)
        return webhooks.process(raw_body=body, signature=provider.sign(body))

    return _deliver
