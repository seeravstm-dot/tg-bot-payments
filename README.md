# tg-bot-payments

[![tests](https://github.com/seeravstm-dot/tg-bot-payments/actions/workflows/ci.yml/badge.svg)](https://github.com/seeravstm-dot/tg-bot-payments/actions/workflows/ci.yml)
![python](https://img.shields.io/badge/python-3.11%20%7C%203.12-blue)
![tests count](https://img.shields.io/badge/tests-136-brightgreen)

A Telegram subscription bot: plans, a trial, one-off purchases, an owner admin
surface — and a payment webhook that survives being delivered four times.

Payment providers guarantee *at least once* delivery, never exactly once. They
retry on any non-2xx, they retry after a timeout on a request that actually
succeeded, and they will deliver the same `payment.succeeded` repeatedly.
Handling that is the part of a payment integration that goes wrong quietly in
production rather than loudly in testing, so it is what this repository is
about.

## Run it

```bash
docker compose up
```

No Telegram token, no payment account. It walks a user from first contact to a
paid plan and then does the things that break payment code:

```
5. The provider delivers it three more times
  delivery #2:                       duplicate
  delivery #3:                       duplicate
  delivery #4:                       duplicate
  expiry moved?                      no

6. A notification with an unsigned body, and one with a wrong amount
  no signature:                      unauthenticated
  wrong signature:                   unauthenticated
  amount 1.00 instead of 499.00:     rejected
      reason: amount mismatch: notified 100, expected 49900 (RUB)

7. A late cancellation arrives after the payment succeeded
  outcome:                           ignored
  plan still active:                 basic

8. Renewing early adds to the time left
  days left before renewal:          3.0
  days left after renewal:           33.0
```

Without Docker: `pip install -r requirements-dev.txt && python -m demo.flow`

## The part worth reading

**[`payments/webhook.py`](payments/webhook.py) — processing a notification
exactly once.** Five failure modes, each with a test next to it:

| what happens | what stops it |
|---|---|
| the same notification twice | `UNIQUE` on `webhook_events.idempotency_key` |
| a crash between "recorded" and "applied" | the event row, the status change and the access grant are in **one** transaction |
| `canceled` arriving after `succeeded` | transitions out of a terminal state are ignored, not applied |
| a notification claiming a different amount | compared against the amount recorded at creation, in integer minor units |
| a notification for an unknown payment | recorded, answered 200, never applied |

The second row is why [`access/repo.py`](access/repo.py)`.grant()` takes a
connection instead of opening its own. There is a test that crashes the
process mid-grant and asserts nothing was committed — because the alternative
is a paying user with no access and a log that says everything is fine.

**[`payments/service.py`](payments/service.py) — the double charge the webhook
cannot fix.** A user taps Pay twice and the provider creates two payments. The
idempotency key is derived from user, plan and a 15-minute window, so the
second tap returns the first payment. A `uuid4()` generated per request looks
like protection and provides none.

**[`access/plans.py`](access/plans.py) — the rules, as pure functions.** No
database, no clock, no bot, so a pricing change is a one-line edit with a test
beside it. Three rules that came out of real support tickets: a trial is once
per account forever; buying while subscribed *extends* rather than replaces
(30 days bought 3 days early is 33, not 27); a daily cap is a rolling 24 hours,
not a calendar day whose reset time depends on the server's timezone.

**[`admin/`](admin/service.py) — owner-only, checked in one place.** Every
method goes through one authorisation check and every write lands in
`admin_log`. Scattering `if user_id == OWNER_ID` across handlers means one
forgotten check is a stranger granting themselves a plan; there is a
parametrised test asserting all eight methods refuse a non-owner.

**[`server.py`](server.py) — two details that matter.** The signature is
verified over the raw bytes, because re-serialising the JSON changes it.
`X-Forwarded-For` is trusted only when the direct peer is a configured proxy —
otherwise an IP allowlist is a formality anyone satisfies with one extra
header.

## Tests

```bash
python -m pytest        # 136 tests in ~5s, no network, no Telegram token
```

- [`test_webhook.py`](tests/test_webhook.py) — duplicates, stale events,
  tampered amounts, malformed bodies, and the crash-mid-grant atomicity test
- [`test_plans.py`](tests/test_plans.py) — the access matrix, pure functions
- [`test_access.py`](tests/test_access.py) — trial once, rolling limits,
  credit races
- [`test_server.py`](tests/test_server.py) — the endpoint, including spoofed
  `X-Forwarded-For`

## Layout

```
payments/webhook.py   idempotency, ordering, amount checks
payments/service.py   payment creation and its idempotency key
payments/provider.py  YooKassa (IP-authenticated) + HMAC-signed + fake
access/plans.py       the plan catalogue and the access decision
access/repo.py        access state; writes take the caller's transaction
admin/service.py      owner operations behind one check, with an audit log
bot/handlers.py       Telegram handlers: who is asking, call a service, format
server.py             the webhook endpoint
demo/flow.py          the whole lifecycle, including the failures
```

## Notes

- **SQLite on purpose.** A subscription bot has a handful of writes per second
  at its busiest, and what matters is that a payment and the access it buys
  are written in one transaction. The point to move to PostgreSQL is when the
  bot needs more than one replica, and `core/db.py` says so where it matters.
- **Money is integer minor units** everywhere. `499.00 RUB` is `49900`. The
  amount check is an equality comparison, and floats make those unreliable.
- **Every timestamp is a UTC epoch.** A subscription expiring "at midnight"
  has to mean one instant, not one per timezone the user travels through.
- `aiogram` is an optional dependency: the payment logic, the webhook endpoint
  and the whole test suite run without it.
- The audit itself — what the bot actually does for the user — is out of scope
  here. This repository is the payment and access machinery around it.

MIT licensed.
