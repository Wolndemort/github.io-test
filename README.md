# SpeedyCRM working checkpoint

## Notification hardening — 2026-12-19

The audit confirmed that ordinary subscription and paid-freeze alerts were
sent only to the club owner. The payment path now targets the owner plus active
`manager` and `cashier` staff; product-sale alerts include managers as well.
Cancellation delivery failures are logged per recipient.

The expiry query already excludes frozen students. Production records remain
read-only during diagnosis; no direct SQL repair is allowed. Targeted checks
are `tests/test_access_flow_contracts.py` and
`tests/test_scheduler_notifications.py`, followed by the full pytest suite.

Production deployment must preserve the server-only commits on `master`, must
not use `docker compose down -v`, and must verify CRM health/smoke without
stopping ALTER, aemaykop or VPN infrastructure.
