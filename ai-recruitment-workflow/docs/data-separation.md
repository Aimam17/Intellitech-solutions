# Agency data separation

Each agency's data is kept apart twice:

1. **In the code.** Every staff, portal and agent query is scoped by agency (`tenant_id`), and every route checks the
   caller's membership. `tests/test_security.py` proves an agency's people cannot read or change another agency's
   records through the API.
2. **In the database (PostgreSQL).** Migration `0008` turns on row-level security for all 52 tables that hold a
   `tenant_id`, with `FORCE ROW LEVEL SECURITY` so it applies to the tables' owner too. Once a transaction is bound to
   an agency, PostgreSQL hides every other agency's rows and refuses to write them, even if a query forgets its
   `tenant_id` filter.

## When a transaction is bound

`recruitops.db.bind_tenant(session, tenant_id)` runs `SELECT set_config('app.tenant_id', :id, true)`. The setting
lasts until that transaction commits or rolls back. It is called:

| Where | When |
|---|---|
| `auth.member()` (every staff route) and `compliance_officer` | after the membership and role check passes |
| `auth.portal_subject` (candidate and client portals) | after the magic link is verified |
| `worker.run_one` | before each job's handler runs, for the job's agency |
| Public job pages, apply, `/api/v1/agencies/{slug}/…` forms | after the agency is looked up by its slug |

## What runs unbound

Work that spans agencies on purpose runs without the binding, and so sees every agency's rows: the scheduler's loop
over agencies, the worker's job claim, platform-admin pages (`/platform/…`), agency sign-up and verification, the
Stripe webhook before it knows the agency, and the text-reminder STOP webhook (it only knows a phone number). Each of
these still filters by agency in code where it acts on one.

## What it needs in production

Superusers and roles with `BYPASSRLS` skip row-level security. The app connects as the RDS master user Terraform
creates, which is not a PostgreSQL superuser; confirm it cannot bypass row security either:
`recruitops-admin launch-check --agency <slug>` has a `tenant_isolation` gate that fails if the app's role can bypass
it or if fewer than 50 tables have it on. If it fails, create an ordinary role for the app and point
`RECRUITOPS_DATABASE_URL` at it (keep the master user for migrations).

## How it is tested

The PostgreSQL CI job creates an ordinary role (`NOSUPERUSER NOBYPASSRLS`) and runs the whole suite as that role, so
every test runs under row-level security. `tests/test_row_security.py` binds a transaction to one agency and checks
that the other agency's rows are invisible, that inserting one fails and that updating one touches nothing. Locally:

```bash
RECRUITOPS_TEST_DATABASE_URL=postgresql+psycopg://app:app@localhost:5432/recruitops_test \
RECRUITOPS_TEST_DATABASE_ADMIN_URL=postgresql+psycopg://postgres:postgres@localhost:5432/recruitops_test pytest -q
```

The admin URL resets the schema and creates the pgvector extension (that needs a superuser); the tests run as the
first URL's role.

New tables with a `tenant_id` need a policy: add it in their migration with `recruitops.db.apply_rls(conn, [(table,
nullable)])`. `init_db()` (local runs and tests) applies policies to every such table automatically.
