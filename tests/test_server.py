"""The HTTP endpoint, including the header that quietly defeats IP allowlists."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from payments.provider import YooKassaProvider
from payments.webhook import WebhookProcessor
from server import client_address, create_app

BASIC_AMOUNT = 49_900


@pytest.fixture
def client(webhooks) -> TestClient:
    return TestClient(create_app(webhooks))


@pytest.fixture
def pending_payment(payments, user_id) -> str:
    return payments.start_purchase(user_id, "basic").payment_id


def test_health(client: TestClient):
    assert client.get("/health").json() == {"status": "ok"}


def test_a_signed_notification_is_applied(client, provider, pending_payment, access, user_id):
    body = provider.notification(pending_payment, "payment.succeeded", BASIC_AMOUNT)

    response = client.post(
        "/webhooks/payment", content=body, headers={"X-Signature": provider.sign(body)}
    )

    assert response.status_code == 200
    assert response.json() == {"outcome": "applied"}
    assert access.state(user_id).active_plan_code == "basic"


def test_an_unsigned_notification_gets_401(client, provider, pending_payment):
    body = provider.notification(pending_payment, "payment.succeeded", BASIC_AMOUNT)

    response = client.post("/webhooks/payment", content=body)

    assert response.status_code == 401


def test_a_duplicate_gets_200_not_an_error(client, provider, pending_payment):
    body = provider.notification(pending_payment, "payment.succeeded", BASIC_AMOUNT)
    headers = {"X-Signature": provider.sign(body)}

    first = client.post("/webhooks/payment", content=body, headers=headers)
    second = client.post("/webhooks/payment", content=body, headers=headers)

    assert first.json() == {"outcome": "applied"}
    assert second.status_code == 200
    assert second.json() == {"outcome": "duplicate"}


def test_malformed_body_does_not_500(client, provider):
    body = b"{definitely not json"

    response = client.post(
        "/webhooks/payment", content=body, headers={"X-Signature": provider.sign(body)}
    )

    assert response.status_code == 200
    assert response.json() == {"outcome": "rejected"}


def test_the_signature_is_checked_against_the_raw_body(
    client, provider, pending_payment, access, user_id
):
    """Re-serialising the JSON before verifying is the classic way to spend an
    evening debugging a signature algorithm that was never wrong."""
    body = provider.notification(pending_payment, "payment.succeeded", BASIC_AMOUNT)
    reordered = b'{"event": "payment.succeeded", "object": ' + body.split(b'"object":')[1]

    response = client.post(
        "/webhooks/payment", content=reordered, headers={"X-Signature": provider.sign(body)}
    )

    assert response.status_code == 401
    assert access.state(user_id).active_plan_code is None


# --------------------------------------------------------- the client address


def test_without_a_trusted_proxy_the_peer_address_is_used() -> None:
    assert client_address("10.0.0.5", "1.2.3.4", trusted_proxies=()) == "10.0.0.5"


def test_a_spoofed_forwarded_header_is_ignored() -> None:
    """The attack: send X-Forwarded-For with an allowlisted address and walk
    straight through an IP-based check."""
    assert (
        client_address("203.0.113.9", "185.71.76.1", trusted_proxies=("10.0.0.0/8",))
        == "203.0.113.9"
    )


def test_behind_a_trusted_proxy_the_header_is_used() -> None:
    assert (
        client_address("10.0.0.5", "185.71.76.1", trusted_proxies=("10.0.0.0/8",))
        == "185.71.76.1"
    )


def test_the_last_hop_wins() -> None:
    """Earlier entries were appended by the client and prove nothing."""
    assert (
        client_address(
            "10.0.0.5", "evil, 198.51.100.7, 185.71.76.1", trusted_proxies=("10.0.0.0/8",)
        )
        == "185.71.76.1"
    )


def test_ipv6_proxies_work() -> None:
    assert (
        client_address("::1", "185.71.76.1", trusted_proxies=("::1/128",)) == "185.71.76.1"
    )


def test_a_malformed_peer_address_is_not_trusted() -> None:
    assert client_address("not-an-ip", "185.71.76.1", trusted_proxies=("10.0.0.0/8",)) == (
        "not-an-ip"
    )


def test_a_typo_in_the_proxy_list_does_not_trust_everything() -> None:
    assert (
        client_address("10.0.0.5", "185.71.76.1", trusted_proxies=("10.0.0.0/8x",))
        == "10.0.0.5"
    )


# ------------------------------------------------- ip-authenticated providers


def test_ip_authentication_accepts_an_allowlisted_address(db, access, clock):
    provider = YooKassaProvider(
        "shop", "key", allowed_networks=("185.71.76.0/27", "77.75.156.11/32")
    )
    processor = WebhookProcessor(db, access, provider, clock=clock)
    app = create_app(processor, trusted_proxies=("10.0.0.0/8",))

    # TestClient reports "testclient" as the peer unless told otherwise; the
    # proxy check needs a real address to compare against the allowlist.
    with TestClient(app, client=("10.0.0.5", 1234)) as client:
        response = client.post(
            "/webhooks/payment",
            content=b'{"event": "payment.succeeded", "object": {"id": "x"}}',
            headers={"X-Forwarded-For": "185.71.76.5"},
        )

    # Authenticated by IP, then ignored because no such payment exists.
    assert response.json() == {"outcome": "ignored"}


def test_ip_authentication_rejects_everything_else(db, access, clock):
    provider = YooKassaProvider("shop", "key", allowed_networks=("185.71.76.0/27",))
    processor = WebhookProcessor(db, access, provider, clock=clock)
    app = create_app(processor, trusted_proxies=("10.0.0.0/8",))

    # TestClient reports "testclient" as the peer unless told otherwise; the
    # proxy check needs a real address to compare against the allowlist.
    with TestClient(app, client=("10.0.0.5", 1234)) as client:
        response = client.post(
            "/webhooks/payment",
            content=b'{"event": "payment.succeeded", "object": {"id": "x"}}',
            headers={"X-Forwarded-For": "203.0.113.1"},
        )

    assert response.status_code == 401


def test_an_empty_allowlist_rejects_rather_than_allows(db, access, clock):
    """Misconfiguration must fail closed. An empty list meaning "allow all" is
    how a staging config reaches production and opens the endpoint."""
    provider = YooKassaProvider("shop", "key", allowed_networks=())
    processor = WebhookProcessor(db, access, provider, clock=clock)

    with TestClient(create_app(processor)) as client:
        response = client.post(
            "/webhooks/payment",
            content=b'{"event": "payment.succeeded", "object": {"id": "x"}}',
        )

    assert response.status_code == 401
