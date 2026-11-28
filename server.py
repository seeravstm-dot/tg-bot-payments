"""The HTTP endpoint the provider posts notifications to.

Thin on purpose: read the raw body, work out who the request really came from,
hand both to :class:`payments.webhook.WebhookProcessor`, answer with whatever
status it says. No business logic here, which is what makes the business logic
testable without a web server.

Two details that matter more than the amount of code suggests.

**The raw body.** Signature verification runs over the exact bytes received.
Letting a framework parse the JSON and re-serialising it changes key order and
whitespace, the HMAC stops matching, and the evening goes on verifying a
signature algorithm that was never wrong.

**The client address.** Behind nginx the peer address is always the proxy, so
the real client is in ``X-Forwarded-For``. But that header is attacker-supplied
whenever the request did not come through the proxy - trusting it
unconditionally turns an IP allowlist into a formality anyone can satisfy by
sending one extra header. It is therefore trusted only when the direct peer is
a configured proxy.
"""

from __future__ import annotations

import ipaddress
import logging

from fastapi import FastAPI, Request, Response

from payments.webhook import WebhookProcessor

__all__ = ["create_app", "client_address"]

log = logging.getLogger("server")


def client_address(
    peer: str | None,
    forwarded_for: str | None,
    trusted_proxies: tuple[str, ...],
) -> str | None:
    """Work out the real client address.

    ``X-Forwarded-For`` is honoured only when the direct peer is a trusted
    proxy, and then the *last* entry is taken: everything before it was
    appended by whoever sent the request and is not evidence of anything.
    """
    if not forwarded_for or not _is_trusted(peer, trusted_proxies):
        return peer

    hops = [hop.strip() for hop in forwarded_for.split(",") if hop.strip()]
    return hops[-1] if hops else peer


def _is_trusted(peer: str | None, trusted_proxies: tuple[str, ...]) -> bool:
    if not peer or not trusted_proxies:
        return False
    try:
        address = ipaddress.ip_address(peer)
    except ValueError:
        return False
    for network in trusted_proxies:
        try:
            if address in ipaddress.ip_network(network, strict=False):
                return True
        except ValueError:
            continue
    return False


def create_app(
    processor: WebhookProcessor,
    *,
    signature_header: str = "X-Signature",
    trusted_proxies: tuple[str, ...] = (),
) -> FastAPI:
    app = FastAPI(title="payments webhook", docs_url=None, redoc_url=None)

    @app.post("/webhooks/payment")
    async def webhook(request: Request) -> Response:
        raw_body = await request.body()
        peer = request.client.host if request.client else None
        source_ip = client_address(
            peer, request.headers.get("X-Forwarded-For"), trusted_proxies
        )

        result = processor.process(
            raw_body=raw_body,
            signature=request.headers.get(signature_header),
            source_ip=source_ip,
        )

        if result.outcome in {"rejected", "unauthenticated"}:
            log.warning(
                "notification %s from %s: %s", result.outcome, source_ip, result.detail
            )

        # The body is for a human reading logs; the provider only reads the
        # status code.
        return Response(
            status_code=result.http_status,
            media_type="application/json",
            content=f'{{"outcome":"{result.outcome}"}}',
        )

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    return app
