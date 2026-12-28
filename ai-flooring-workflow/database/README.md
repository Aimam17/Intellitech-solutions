# Database

PostgreSQL 16 in production (RDS), SQLite for local development and tests. The schema is in `floorflow/models.py`;
migrations are Alembic (`floorflow/migrations/versions`). CI applies them on PostgreSQL, checks that they match the
models, downgrades to base and upgrades again.

```bash
floorflow-migrate upgrade      # deploys run this as a one-off task before new containers start
floorflow-migrate check        # fails if models and migrations disagree
floorflow-migrate current
```

Production never creates tables at startup (`checks.require_migrated`).

## Entities

| Domain | Tables |
|---|---|
| Identity and access | `tenants` (contractor, retailer, designer, and one `consumer` tenant holding homeowners; modules, service area, flooring types, verification, widget key and origins), `memberships`, `homeowners`, `portal_tokens`, `project_shares` (homeowner consent per company with scopes) |
| Projects and capture | `projects` (stage, source, customer fields for a contractor's own customers, ZIP, preferences, budget), `captures` (photo, video, floor plan, RoomPlan, point cloud; analysis; calibration), `room_models` (versioned rooms JSON, scale status, flags, area, review), `measurement_verifications` (method, per-room areas, conditions, deviation) |
| Catalog and pricing | `products` (dimensions, coverage, textures, texture authorization), `product_revisions` (price, supplier, availability, lead time), `rate_cards` (versioned) |
| Design and sales | `design_options` (selections, previews), `estimates` (status, pinned inputs, line items, quantities, totals, flags, review and sign-off), `proposals` (number, kind, status, PDF key and SHA-256, validity, acceptance), `leads` (source, status, fee), `communications` |
| Operations (CRM) | `crews`, `installations`, `material_orders`, `invoices`, `job_costs` |
| Platform | `jobs`, `approvals`, `notifications`, `audit_events`, `llm_usage`, `agent_controls`, `incidents`, `billing_events`, `feedback` |

## Design rules visible in the schema

* Every row carries `tenant_id`. A homeowner's project belongs to the consumer tenant; companies reach it only
  through `project_shares`.
* Prices are revisions, rate cards are versions, room models are versions; estimates record which ones they used, so
  a proposal keeps its original pricing.
* The estimate's status and sign-off are columns; a final proposal points to a signed-off estimate.
* Deleting a homeowner removes captures, renders and messages, revokes shares and links, and pseudonymizes the account.
