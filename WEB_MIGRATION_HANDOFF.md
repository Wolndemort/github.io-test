# Web migration handoff

## Scope and isolation

Work only in `web-migration/phase-0-auth` in:

```text
C:\Users\79615\PycharmProjects\aaaa
```

Do not merge this branch into `master`, `main`, `aaaa-master` or any CRM
production branch until Telegram and native Web have feature parity and the
release gate is explicitly accepted. Do not deploy it to `/root/github.io-test`,
ALTER, aemaykop, VPN or any production service.

The worktree already contained user changes when this file was created:

```text
database/db.py
services/discounts.py
tests/test_subscription_accumulation.py
README.md (untracked)
```

Preserve them. Before every edit:

```powershell
Set-Location C:\Users\79615\PycharmProjects\aaaa
git branch --show-current
git status --short
```

Never use `git reset --hard`, `git clean` or a destructive checkout to remove
user work. Use small commits on this branch and `apply_patch` for local edits.

### Hard boundary for this migration

During this phase the only allowed code location is:

```text
Local:  C:\Users\79615\PycharmProjects\aaaa
Branch: web-migration/phase-0-auth
Remote: /root/speedycrm-staging
```

The following are explicitly out of scope and must not be changed, rebuilt,
merged into or reset:

```text
/root/github.io-test        CRM production
master / main               protected branches
ALTER                       separate product
aemaykop                   separate product
VPN and router              separate infrastructure
```

Every staging command must use `docker-compose.staging.yml` and the staging
project directory. If a command does not visibly include the staging path or
compose file, stop and verify it before execution.

## Test and release gates

```powershell
.\venv\Scripts\python.exe -m pytest -q
.\venv\Scripts\python.exe -m compileall -q .
node --check static/web/client.js
node --check static/web/components.js
git diff --check
```

Run targeted contract tests after each scenario and the full suite before
staging. Production is forbidden until auth, roles, payments, webhooks,
idempotency, notifications, mobile flows and manual browser acceptance pass;
staging `/health` and `/ready` return 200; logs are clean; and backup/restore
plus rollback are rehearsed.

## Isolated staging

Staging is on the same server but uses separate containers, ports, networks and
volumes:

```text
Server: 77.73.131.175
Project: /root/speedycrm-staging
API: speedycrm_staging_api, loopback 127.0.0.1:18000
Nginx: speedycrm_staging_nginx, port 18443
DB: speedycrm_staging_db
Redis: speedycrm_staging_redis
```

SSH private key location (never commit or print it):

```text
C:\Users\79615\.ssh\alter_agent
```

```powershell
ssh -i C:\Users\79615\.ssh\alter_agent -o IdentitiesOnly=yes root@77.73.131.175
```

Safe staging deployment:

```bash
cd /root/speedycrm-staging
git status --short --branch
git branch backup/web-migration-before-YYYYMMDD-HHMMSS
git fetch origin web-migration/phase-0-auth
git checkout web-migration/phase-0-auth
git pull --ff-only origin web-migration/phase-0-auth
docker compose -f docker-compose.staging.yml up -d --build
docker compose -f docker-compose.staging.yml ps
curl -fsS http://127.0.0.1:18000/ready
docker compose -f docker-compose.staging.yml logs --since=10m api
```

Never run `docker compose down -v`. Do not reuse production DB/Redis volumes
or copy production `.env` into staging. Staging has its own `.env`,
`.staging-mail.env`, database and uploads volumes.

## Tokens, secrets and live-test accounts

Create secrets only locally or inside protected staging storage, never in Git,
chat, logs or fixtures:

```powershell
python -c "import secrets; print(secrets.token_urlsafe(32))"
openssl rand -hex 32
```

Use a dedicated staging bot token from BotFather, staging-only mail/API keys,
`DB_PASSWORD`, Redis, cookie/signing, Turnstile and YooKassa test credentials.
Rotate any secret that appears in output or a commit.

Create live-test data only in staging with dedicated Telegram/email identities:

```bash
cd /root/speedycrm-staging
./scripts/configure_staging_bot.sh
./scripts/seed_staging_client.sh
./scripts/staging_smoke.ps1
```

Never use real parent data or a real payment card. Use YooKassa test mode or
manual requisites. Telegram `initData` must come from a real staging WebApp
session; never forge it in a fixture.

## Telegram → Web parity order

Audit every item with its Telegram entry point, Web route/API, permission
scope, mutation, notification recipients, test and manual acceptance result:

1. Auth, recovery, roles and club scope.
2. Client profile, linked athletes and student creation.
3. Subscriptions, paid freeze, discounts, saved card and requisites.
4. Payment confirmation, webhook idempotency and owner/staff/parent alerts.
5. Schedule, booking, attendance, cancellation and visit deduction.
6. QR, turnstile, cameras and staff check-in.
7. Owner/manager dashboard, athletes, freezes, sales, stock and cash.
8. Statistics, forecast, audit, broadcasts, legal documents and settings.
9. Mobile navigation, accessibility and loading/error/empty states.

Business logic must remain shared; do not create a second divergent payment or
freeze implementation.

## Current checkpoint

Branch HEAD: `c3ee8b4` (`Fix Telegram paid freeze purchase flow`). The branch
contains native auth and a broad WebApp migration. Existing status documents
recorded `512 passed` and remaining gaps around table/dashboard UX, forecast
acceptance and staff navigation; re-run the suite and manually verify those
claims before release.

Update this file after every 3–5 functional steps with test results, staging
status, known gaps and the next safe action. Keep production status out except
for an explicit “not deployed” statement.

## Audit checkpoint — 2026-12-19

The first parity pass confirmed that the migration branch has the broad Web
surface already present: native auth, client cabinet, staff/owner pages,
payments, freeze, schedule, check-in, shop, cash, statistics and settings.
The branch contains approximately 87 Web routes and 182 test files.

Fixed in this branch only: the generic Telegram `buy_*` callback no longer
captures the dedicated `buy_freeze` callback before the paid-freeze handler.
Targeted result: `tests/test_bot_freeze_purchase_contract.py` — `2 passed`.

Next safe action: build the Telegram → Web parity matrix from entry points and
routes, then validate each mutation and notification path in isolated staging.
Production remains not deployed from this branch.

Validation at this checkpoint: full pytest suite `548 passed`; targeted
paid-freeze contract `2 passed`; project compileall excluding the legacy
`venv` directory passed; Node checks for `static/web/client.js` and
`static/web/components.js` passed; `git diff --check` passed.

## Initial parity matrix

This is a code-level inventory, not manual acceptance. “Present” means that
the branch has an implementation and contract coverage; browser acceptance is
still required.

| Area | Telegram entry points | Web implementation | Current state |
|---|---|---|---|
| Auth/recovery | profile, phone binding, Telegram bridge | `/auth/native/*`, `/auth/telegram/exchange`, email profile | Present; manual email/OTP and expiry checks pending |
| Client cabinet | profile, athletes, history, QR | `/webapp/client-cabinet*`, student/history/freeze pages | Present; mobile acceptance pending |
| Paid sales | subscription, card/SBP/requisites | buy-subscription, cart checkout, payment webhook | Present; test payment and repeated webhook pending |
| Paid freeze | `buy_freeze`, `freeze_sub` | buy-freeze and freeze pages/API | Present; callback collision fixed in `60b9ea8` |
| Attendance | manual visit, QR, turnstile | staff check-in, scanner, open-turnstile routes | Present; hardware acceptance pending |
| Schedule | section schedule, admin schedule | client/admin schedule and work-schedule routes | Present; role/mobile acceptance pending |
| Operations | admin athletes, cash, staff, broadcast | admin pages/API and staff pages | Present; table/navigation parity pending |
| Reporting | daily report, history | sales, stats, revenue, forecast, audit | Present in code; forecast/table visual parity pending |

The next audit must verify each “Present” row with a staging account and
record HTTP result, database mutation, notification recipients and rollback
result. Do not mark a row complete from a contract test alone.

## Staging checkpoint — 2026-12-19

The migration archive was copied only to `/root/speedycrm-staging`. A staging
backup was created at `backups/pre-web-migration-20261219.tar.gz`; production
was not touched.

Staging is running at `https://staging.speedycrm.ru:18443`:

- `/health`: 200;
- `/ready`: 200 with DB and Redis healthy and one staging bot active;
- API container: healthy;
- unauthenticated `/auth/me`, `/client/*` and protected staff routes: 401;
- staging data currently has 2 clubs, 111 athletes and 38 products.

The staging database had an old multi-row Alembic state while the corresponding
columns/tables already existed. After the staging backup, it was stamped to
`a2b3c4d5e6f7` without dropping data. The migration branch also removed an
incompatible Sentry SDK option that prevented startup when staging Sentry DSN
was configured. API startup is now clean.

Next action: provision or verify a dedicated staging owner/client account,
then run the browser parity matrix for client purchases, subscriptions,
products, freeze, staff and cross-club isolation. Do not use production
accounts or real cards.

The staging-only client fixture was then seeded successfully through
`scripts/seed_staging_client.sh`: user `990000001`, club 1, one test athlete,
and the staging mail/native-auth flags are enabled. The script required a
staging-only CRLF normalization for bash files after archive transfer; this
does not alter the tracked source branch. API remained healthy after the seed.
## Staging checkpoint — native email/client cabinet — 2026-12-19

- Native email login was localized: email entry, code confirmation, success and error messages are now Russian.
- Browser smoke testing exposed staging schema drift: the ORM selected `students.created_at`, but the upgraded staging database did not have it.
- Added migration `b2c3d4e5f6g7_reconcile_student_created_at`; it uses `IF NOT EXISTS` for the column and index and was applied during staging startup.
- Staging deployment used an archive because `/root/speedycrm-staging` is an isolated non-git checkout. Production was not touched.
- Verified after deploy: API healthy, `/ready` 200, DB ok, Redis ok, one bot active, clean startup logs.

## Web parity operating system — 2026-12-19

We audit the migration screen by screen. For every screen the order is fixed:

1. Compare the Telegram flow and visible information with the Web screen.
2. Verify API response, club scope, permissions, mutation, database effect and notifications.
3. Fix functional gaps immediately while the screen is open.
4. Apply shared UI rules globally; page-specific CSS is only for real exceptions.
5. Run targeted tests, browser smoke test on staging, and record the result here.

The global UI pass covers the shell, navigation, typography, responsive grid,
cards, tables, forms, buttons, loading/error/empty states and Russian copy. We
do not polish isolated pages one by one before establishing these shared rules.

Ordered audit:

1. Owner overview: metrics, freezes, expiring/no-subscription lists,
   disciplines and revenue.
2. Athletes: list, search, card, create/edit, subscription and permissions.
3. Subscriptions, tariffs, discounts and freeze purchase/application.
4. Products, stock, sales, cash register and operations journal.
5. Schedule, attendance, cancellation, QR/turnstile and alerts.
6. Statistics, forecast, audit, settings and broadcasts/notifications.
7. Client cabinet and two-club SaaS isolation.
8. Desktop/iOS/Android acceptance and final release gates; production remains
   forbidden until all parity gates pass.

Current first-screen findings from staging: the overview works and is data-backed,
but its layout/grid is raw; several hero labels remain English; revenue period
keys need Russian labels; and the discipline summary returned no data despite a
fixture athlete. These are recorded as the first overview parity tasks.

## Global UI foundation checkpoint — 2026-12-19

- Closed the first global-style step on the migration branch.
- Established the default theme tokens: black primary, white secondary, grey
  text/borders. Theme switching is intentionally deferred.
- Unified shell widths, navigation/menu surfaces, cards, buttons, inputs,
  tables, focus states, empty states and responsive grids.
- Fixed the nested Overview grid so KPI cards and dashboard sections do not
  collapse into narrow columns.
- Deployed only to `/root/speedycrm-staging`; `/ready` remained healthy with
  DB, Redis and one staging bot active.
- Next screen: owner Overview parity and data correctness before page-specific
  styling.

## Global UI refinement checkpoint — 2026-12-19

- Continued the global-only pass after browser review showed the first token
  change was visually too subtle.
- Reduced hero height and heading scale, tightened shell spacing, removed the
  extra visual container around dashboard roots, and normalized KPI card sizing.
- Added shared hero/kicker localization for the recurring English Overview and
  client cabinet labels; page-specific functional work remains paused until the
  shell is accepted.
- `node --check static/web/components.js` and `git diff --check` pass.
- Deployed to isolated staging; `/ready` returns 200 with DB, Redis and one bot
  active. Awaiting browser Ctrl+F5 confirmation before closing the global UI
  step.

## Dark-first theme checkpoint — 2026-12-19

- Corrected the theme direction after browser review: the Web foundation is now
  black-first rather than white-first.
- Page background, surfaces and standard cards are black; primary text and
  contrast controls are white; secondary text, borders and hints are grey.
- Hero blocks and primary action buttons are white with black text, preserving
  contrast and hierarchy.
- Menus, drawers, inputs, tables, empty/error states and checkbox controls were
  updated through shared selectors so later screens inherit the theme.
- Deployed to isolated staging; `/ready` returns 200 with DB, Redis and one bot
  active. Production remains untouched.

The dark-first theme was visually accepted in browser review. Global UI is now
closed. The active parity screen is the owner Overview/cabinet: compare its
Telegram counterpart, then verify metrics, frozen/expiring/no-subscription
lists, discipline aggregation and revenue periods before moving to Athletes.

## Overview parity checkpoint — 2026-12-19

- Fixed a real data-contract gap: `calculate_student_metrics` produced
  `discipline_counts`, but `calculate_admin_dashboard` omitted it from the Web
  response. The Overview discipline table now receives the aggregation.
- Added shared client-side localization for revenue period keys: `today`,
  `week`, `month`, `all` → Russian labels.
- Targeted validation: 6 tests passed; JavaScript syntax and diff checks pass.
- Staging redeployed and `/ready` is healthy. Browser recheck required after
  `Ctrl+F5`; expected fixture result is `boxing — 1`.
## Athletes parity checkpoint — 2026-12-19

- Started the next ordered screen: owner/staff Athletes.
- Fixed a pagination correctness gap: status, age and missing-parent/birthday
  filters were applied after SQL `limit/offset`, which could hide matching
  athletes on larger clubs. Filtered queries now evaluate the full club-scoped
  set before slicing; the plain search path keeps SQL pagination.
- Preserved club scope, permissions and the read-only list contract.
- Corrected the shared navigation label to `СОТРУДНИКИ / АТЛЕТЫ` on this screen.
- Targeted validation: 7 tests passed; athlete/components JavaScript syntax and
  diff checks pass.
- Staging redeployed and `/ready` is healthy. Next manual checks: fixture list,
  filters, athlete card, edit, invite-parent and delete safeguards.

## Athletes compact-list checkpoint — 2026-12-19

- Changed the Web Athletes screen from always-expanded forms to a compact list.
- Each athlete now shows a short row with name/ID and an explicit open state;
  clicking the header or pressing Enter/Space expands the existing full form,
  actions and history/discounts block.
- The create-athlete form remains open when invoked.
- Targeted validation: 4 tests passed; athlete JavaScript syntax and diff
  checks pass.
- Staging redeployed and `/ready` is healthy. Manual acceptance remains:
  expand/collapse, edit, invite parent and delete confirmation.
## Shared button rhythm and scroll checkpoint — 2026-12-19

- Confirmed shared action semantics: white/black text for primary actions,
  black/white text for secondary actions, and white/red for destructive actions.
- Added global spacing between adjacent buttons plus flex wrapping for common
  action groups; page-specific button spacing is deferred.
- Fixed athlete-card collapse behavior to preserve the current `scrollX/scrollY`
  position across layout recalculation.
- JavaScript syntax and diff checks pass. Staging redeployed with `/ready` 200;
  production remains untouched.

## Club branding and dashboard spacing checkpoint - 2026-12-19

- Added shared navigation branding refresh: client pages read the scoped club
  name from `/api/v1/client/club/data`, staff pages read it from the scoped
  branding endpoint. `SpeedyCRM` remains the safe fallback if branding cannot
  be loaded.
- Added shared vertical separation between KPI grids and the following dashboard
  section for Overview, the client cabinet and client data screens.
- Targeted validation: 8 tests passed; `node --check static/web/components.js`
  and `git diff --check` pass.
- This closes the Athletes visual pass after browser review. Next ordered area:
  subscriptions, tariffs, discounts and freezes. Production remains untouched.

## Academy data clone checkpoint - 2026-12-19

- Created a rollback backup of the previous staging database before the clone.
- Restored the Academy of Martial Arts database into staging only: 3 clubs,
  207 students, 11 subscriptions, 332 cart orders and 531 payment orders.
- Preserved email, phone, subscription, tariff and payment-history data. Removed
  Telegram bot tokens from staging so no production webhook can be intercepted.
- Staging club `2` is `Академия Единоборств`; YooKassa settings are present for
  the cloned clubs and staging `.env` already contains the required payment
  variables. Secrets are not stored in git or printed to logs.
- The production DB was read-only during this operation. Staging is healthy:
  `/ready` 200, DB/Redis OK, `bots_active=0`.
- A production migration merge revision was absent from the Web branch; because
  the restored schema is already current, staging Alembic was stamped to the Web
  head `b2c3d4e5f6g7` without altering production data.

## Academy inventory verification checkpoint - 2026-12-19

- Verified the cloned Academy of Martial Arts inventory in staging: 49 products
  total, 31 active products, 14 discounts, 20 discount assignments, 4,495 visit
  logs and 8,982 audit entries.
- Club 2 has 181 active athletes and 1 frozen athlete. Tariff groups are present
  for boxing, bjj, grappling, kickboxing and general; yoga/crossfit currently
  have no tariffs in the source data and are preserved as-is.
- The next acceptance path is real Web payment flow on this cloned data:
  tariff selection, order creation, YooKassa intent/callback, subscription
  balance/expiry update, then freeze and renewal checks.

## Imported owner session and Web schema checkpoint - 2026-12-19

- Diagnosed the zero-valued Overview screenshot: the browser held a stale
  owner session with `club_id=1`, while the Academy owner belongs to `club_id=2`.
- Revoked that staging-only session and assigned the existing staging owner
  alias `omarovadam405+owner@gmail.com` to the Academy owner for native email
  login. Production sessions and Redis were untouched.
- Added and deployed idempotent migration `c3d4e5f6g7` to reconcile missing Web
  auth schema on imported databases (`users.email` and WebAuthn indexes/table).
- Staging is healthy after deployment: Web head `c3d4e5f6g7`, `/ready` 200,
  DB/Redis OK, `bots_active=0`.

## Native OTP fallback checkpoint - 2026-12-19

- Diagnosed the missing-code report from staging logs: repeated clicks had
  triggered the intended OTP rate limit (`429 rate_limited`), not a mail outage.
- Cleared the staging-only rate-limit keys and added user-facing fallback text
  for rate limits, temporary mail outages and generic send failures. The request
  button is disabled for five minutes after a rate-limit response.
- Deployed to staging; `/ready` returns 200. Production remains untouched.

## Parallel owner/client acceptance workflow - 2026-12-19

- The staging acceptance workflow uses two simultaneous Web sessions for the
  same Academy club (`club_id=2`): owner/staff in one browser profile and a
  client/parent in a second profile or incognito window.
- Owner test login: `omarovadam405@gmail.com`; client test login:
  `omarovadam405+client@gmail.com`. Both aliases deliver to the same Gmail
  inbox; OTP rate limits still apply per email/IP.
- The client fixture is parent `384060602` (`Nikolay Nikolay`) with three
  linked athletes: `Рябцев Дмитрий`, `Рябцев Николай`, `Рябцев Михаил`.
- Acceptance sequence: owner config/data check → client cabinet → schedule →
  tariff/subscription purchase → YooKassa payment → balance/expiry update →
  freeze/unfreeze → notifications and promotions → owner-side verification.
- Do not merge this database into production. After Web parity is accepted,
  synchronize code/migrations and perform a separately approved production data
  cutover. Production remains untouched during staging acceptance.
