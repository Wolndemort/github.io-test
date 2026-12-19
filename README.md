# SpeedyCRM working checkpoint

## Notification hardening — 2026-12-19

The audit confirmed that ordinary subscription and paid-freeze alerts were
sent only to the club owner. The payment path now targets the owner plus active
`manager` and `cashier` staff.
Cancellation delivery failures are logged per recipient.

The expiry query already excludes frozen students. Production records remain
read-only during diagnosis; no direct SQL repair is allowed. Targeted checks
are `tests/test_access_flow_contracts.py` and
`tests/test_scheduler_notifications.py`, followed by the full pytest suite.

Validation passed: targeted checks passed 29 tests and the full CRM pytest
suite passed 400 tests. Production commit `c6ac644` is deployed; `gym-api` is
healthy and Alembic reports `af2b3c4d5e6f (head)`. The previous server state is
preserved in `backup/crm-notify-before-20261219`. No database or Redis volume
was removed; ALTER, aemaykop and VPN remained running.
