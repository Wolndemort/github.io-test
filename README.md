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

## Statistics and owner dashboard checkpoint

The next CRM change is prepared locally: the statistics page now calculates
confirmed sales over a rolling 30-day window and separates sold products from
subscriptions/freezes. Each row shows sold quantity and realized revenue;
catalogue stock is never treated as a sale. The owner dashboard exposes a
collapsed current-freezes list with each athlete and freeze end date.

Targeted checks pass 8 tests and the full CRM suite passes 404 tests.
Production commit `25a53d2` is deployed; `gym-api` is healthy and `/ready`
returned 200. The other CRM/ALTER/aemaykop/VPN services remained running.

## Paid freeze checkout checkpoint — 2026-12-19

Fixed the side-bot `buy_freeze` callback collision: it was intercepted by the
generic sports purchase handler and could report that a discipline was
unavailable. The bot now keeps the paid-freeze path independent from sports
discipline settings, calculates `freeze_price_per_day × days` in kopecks, and
stores a `FREEZE_*` order. WebApp direct saved-card charges use the same
`purchase_student_freeze` business operation as the bot/webhook. Saved-card
success now sends payment alerts to the owner, active manager/cashier staff,
and the student's other parent account.

Targeted validation: 7 tests passed; Python compilation passed. Full suite and
production rollout remain release steps for this checkpoint.
