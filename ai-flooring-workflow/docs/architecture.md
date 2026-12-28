# Architecture

## Flow (overview section 02)

```
Homeowner or contractor intake ─ photos, video, RoomPlan scan, point cloud, scaled plan; location, scope, preferences
        │
        ▼
Master orchestrator ─ job state, permissions, retries, budgets, approval gates (policy.py, queue.py, approvals.py)
        │
        ├─ Space analysis ─ floor mask, floor quad, room hints ──┐
        ├─ Measurement ─ plan tracing, scan import, scale status ├─ room model (versioned, editable) ─ 3D modeling (glTF)
        │                                                        ┘
        ├─ Materials ─ catalog, price revisions, texture authorization
        ├─ Design ─ renders selections into photos (and finishes for 3D)
        ├─ Cost estimation ─ deterministic takeoff and pricing from the rate card
        ├─ Proposal ─ branded PDF; manager approves sending
        ├─ Contractor matching ─ homeowner-authorized shares, leads, reminders, approved messages
        └─ Monitoring ─ daily checks, retention, KPIs, agent status (throughout)
        │
        ▼
Contractor verification (human) ─ site measurements, conditions, review, sign-off ─▶ final proposal ─▶ customer acceptance
```

Workers run concurrently when their inputs exist: a photo can be analyzed while a plan is traced; a design renders as
soon as a room model and a capture exist.

## Agents and job types

| Agent | Job types | Notes |
|---|---|---|
| Master orchestrator | `project.intake` | Routing, stage changes; policy decides automatic / approval / human-only / forbidden for every action (`floorflow/policy.py`) |
| Space analysis | `capture.analyze` | Photos: EXIF-free copy, floor mask, floor quad, optional Claude room hints. Video: key frames only. Plans: rendered page, waits for calibration. Scans: hand off to measurement |
| Measurement | `plan.trace`, `scan.import` | Calibrated plans → room polygons measured to inner wall faces. RoomPlan JSON and PLY point clouds → room polygons in feet |
| 3D modeling | `model.build` | glTF (floors, exclusions, walls) stored with the model version |
| Design | `design.render` | Renders each design into each project photo; uses authorized textures only |
| Materials | `catalog.import`, `catalog.apply_prices`, `catalog.check` | Price revisions; changes over the threshold wait for a manager; weekly check for missing prices or dimensions, discontinued products still offered and unauthorized textures |
| Cost estimation | `estimate.compute` | `services/takeoff.py` turns the model and design into inputs; `services/estimating.py` prices them |
| Proposal | `proposal.draft`, `proposal.send`, `proposal.expire` | Final drafts require a final, signed-off estimate; sending requires an approval |
| Contractor matching | `lead.notify`, `lead.followups`, `message.draft`, `message.send` | Messages wait in Approvals; numbers are stripped from drafts |
| Monitoring | `monitoring.daily`, `privacy.retention_sweep`, `privacy.widget_sweep` | Dead letters, approvals waiting past 48 hours, AI spend at 80% of budget; deletion of inactive homeowner accounts; a safety sweep for anonymous visualizer projects (renders are not stored, so normally nothing is found) |

Every job runs in an `AgentContext` (`agents/base.py`) bound to one tenant: rows outside the tenant (or outside the
homeowner's share for that company) are invisible, so a forged job for another company's project dies with no effect.

## Data and guardrails

* **One geometry for everything.** The room model drives the 2D takeoff, the 3D model, the visualizer scale and the
  estimate, as the overview requires.
* **Scale status** travels with each model version: `unscaled`, `approximate`, `customer_measured`, `calibrated`,
  `scanned`, `verified`. It sets the estimate status (`conceptual`, `preliminary`, `reviewed`, `final`) and the
  homeowner's budget range (±30%, ±15%, ±5%).
* **Deterministic numbers.** The language model never sees prices it could change and never returns numbers that are
  used. Unpriced items (a transition strip with no unit price) are flagged and block a final estimate.
* **Approvals.** Sending a proposal, sending a customer message, large price changes and large discounts need a
  person with the right role. Unknown actions fail closed to a manager's approval.
* **Consent.** `ProjectShare` rows hold the homeowner's scopes per company; revoking one hides the project again.

## Runtime

FastAPI serves the API and the static apps; a separate FastAPI app serves management. Workers lease jobs from
PostgreSQL with `SELECT … FOR UPDATE SKIP LOCKED`, heartbeat, retry with backoff and dead-letter after five attempts.
The scheduler enqueues recurring jobs with idempotency keys per time slot, either as a service or as a one-shot task
from EventBridge Scheduler. Storage is S3 with KMS in production; uploads are scanned (ClamAV locally, GuardDuty
Malware Protection for S3 in AWS) before use.

## What the overview's stack maps to

LangGraph and Step Functions become the job graph above on a PostgreSQL queue (no extra runtime, same audit trail).
Next.js becomes static pages over the same API. SAM 2 is an optional segmenter behind one interface. Blender,
COLMAP and Open3D are left out of the MVP; RoomPlan scans and point clouds cover dimensional 3D, and video gives key
frames only. Langfuse, Grafana and Datadog read the OpenTelemetry traces and Prometheus metrics the app already emits.
