# AI Flooring Workflow (FloorFlow)

An AI flooring visualization, measurement, estimating and project platform, built from the *AI Flooring Workflow
Overview*. Homeowners see new floors in photos of their own rooms and get an early budget. Flooring contractors turn
those projects (and their own) into verified measurements, priced estimates and branded proposals, then schedule,
order and invoice. Retailers embed a white-label visualizer on their own sites.

The rules that shape everything here:

* **AI never invents quantities or prices.** Room areas, baseboards, cartons, waste, labor, markup and tax come from
  deterministic geometry and the contractor's own versioned rate card and catalog prices. Language models only write
  room hints and short text with no numbers in it (numbers are stripped and checked).
* **No final quote before the contractor verifies on site and signs off.** A final estimate needs a reviewed room
  model, site measurements within tolerance (5% by default) with recorded conditions, every counted item priced, and
  a manager's sign-off. The owner signs off discounts above the company's limit. Proposals go out only after a manager
  approves the send.
* **Homeowners decide who sees what.** Nothing is shared with a contractor until the homeowner chooses the company and
  the scopes (design, photos, plans, contact, address). Photos are stored without location metadata. Homeowners can
  export or delete their data; inactive accounts are deleted after a retention period.
* **Illustrative figures are labelled as such.** The overview's example rates and prices, module prices and budget are
  starting points, not quotes or results. Visualizer previews say they are illustrative. Product textures render
  only when the manufacturer's permission is recorded; otherwise a neutral stand-in at the product's real size is
  used.

## What is in the box

| Area | What it does |
|---|---|
| Ten agents ([`floorflow/workforce.py`](floorflow/workforce.py)) | Master orchestrator, space analysis, measurement, 3D modeling, design, materials, cost estimation, proposal, contractor matching, monitoring. Each job type routes to one agent; agents can be paused or capped from the management API |
| Visualizer ([`services/vision.py`](floorflow/services/vision.py)) | Finds the floor in a room photo (OpenCV region growing with GrabCut fallback, or a self-hosted SAM 2 endpoint), keeps furniture and walls, and renders planks, herringbone, chevron, diagonal, brick, tile with grout, stone, carpet or epoxy in perspective at the product's real size, with the photo's lighting kept. Before/after comparison |
| Measurement ([`services/measurement.py`](floorflow/services/measurement.py), [`geometry.py`](floorflow/services/geometry.py)) | Calibrated floor plans (trace rooms after setting a known length), RoomPlan exports from the iPhone app, point clouds (PLY), and manual or homeowner dimensions. Zones, exclusions, doorways, transitions, stairs, baseboards, cut-layout waste suggestions, site verification with deviation |
| 2D and 3D | Editable room model (versioned), takeoff drawing (SVG), glTF 3D model with plank-scaled UVs, a three.js viewer in the contractor app |
| Estimating ([`services/estimating.py`](floorflow/services/estimating.py)) | Cartons = round up [area × (1 + waste) / coverage]; labor on installed area; removal, prep, underlayment, baseboard, transitions and stairs; pattern waste; overhead, markup, minimum job, discount and tax. Reproduces the overview's worked examples exactly ($10,752 and $13,400) |
| Catalog and rates | CSV import with price revisions (changes above 10% wait for a manager), availability and lead times, texture authorization, versioned rate cards. Estimates pin the revisions and rate card version they used |
| Proposals ([`services/proposals.py`](floorflow/services/proposals.py)) | Branded PDF: before/after visuals, floor plan, rooms, SKUs and quantities, itemized price, assumptions, exclusions, schedule, payment milestones, warranty, acceptance. Preliminary proposals are labelled and cannot be accepted |
| Homeowner app (`/home`) | Email sign-in link, guided capture, dimensions, try floors in your room, compare designs, early budget range, find and choose contractors with scopes, compare and accept proposals, export or delete my data |
| Contractor app (`/`) | Command center (booked revenue, active projects, new leads, outstanding proposals, conversion, gross margin, pipeline, agents, approvals), projects with the room editor and 3D viewer, site verification, designs, estimates, sign-off, proposals, leads, catalog, rate cards, crews, team, white-label settings, launch gates |
| CRM | Leads with response reminders, notes and approved messages, crews and installation scheduling without double booking, material orders at pinned prices, milestone invoices on acceptance, job costs, estimated vs actual margin |
| White-label visualizer (`/v/{key}`) | Embeddable on the retailer's registered sites only (frame-ancestors). Renders are stateless; a quote request needs the visitor's consent to share contact details |
| Management (`/manage`) | Separate service: agent status, pause/resume, monthly AI caps, dead letters and replay, incidents, live command center |
| Mobile capture ([`mobile/`](mobile/)) | Reference RoomPlan exporter for iOS and ARCore notes; the API imports their output |

## Quick start (local)

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
pytest -q                      # 57 tests: engines, workflow, security and privacy, operations
cd /tmp && python -m floorflow.demo   # the whole journey with fake providers; files land in ./data/demo/
```

The demo creates a company, a homeowner project from a synthetic room photo, two visualizer renders, an early
budget, a contractor correction and site verification, a signed-off final estimate, an approved proposal (PDF), the
homeowner's acceptance, a crew booking, material orders and the command center figures.

To run the apps:

```bash
FLOORFLOW_PLATFORM_ADMINS=ops@example.com uvicorn floorflow.api:app --reload    # contractor app at /, homeowner app at /home
floorflow-worker                                                                  # in another terminal
floorflow-admin seed-showcase                                                     # homeowner showcase catalog
```

In development, the contractor app shows a "Dev sign-in" box (an email that is sent as `X-User-Email`); the
homeowner app shows the sign-in link instead of emailing it. `docker compose up` runs the full stack with PostgreSQL,
ClamAV, the management API, worker and scheduler (copy `.env.example` to `.env` first).

## How the overview maps to this build

| Overview | Here |
|---|---|
| Multi-agent orchestration (LangGraph or similar) | A PostgreSQL job queue with leases (`SKIP LOCKED`), retries, dead letters and idempotency keys; each job type is one agent's step, and agents enqueue the next step. The same graph without another runtime; see [docs/architecture.md](docs/architecture.md) |
| AWS Step Functions for long workflows | The queue plus EventBridge Scheduler (one-shot scheduler task every 5 minutes). Step Functions can wrap the same job types later |
| Next.js front end | Static pages served by FastAPI (no build step), same API. A Next.js front end can replace them without API changes |
| Space analysis: SAM 2, OpenCV, vision models | OpenCV by default (no GPU); `FLOORFLOW_SEGMENTER=sam2` calls a self-hosted SAM 2 endpoint; Claude vision adds room hints (validated enum values only) |
| 3D modeling: COLMAP, Open3D, Blender; Three.js and PBR | Editable room geometry from scans, point clouds (RANSAC floor plane, outline) and calibrated plans; glTF with plank-scaled UVs; three.js viewer. COLMAP multi-view reconstruction and Blender renders are not in the MVP: the overview says not to promise video-to-accurate-3D, so video gives key frames only |
| Monitoring: Langfuse, Grafana, Datadog | Prometheus metrics, OpenTelemetry traces and CloudWatch alarms; Datadog can ingest the same OTLP and scrape the same endpoint |
| Proposal: LLM-assisted drafts, PDF renderer | Claude drafts the cover note and customer messages with numbers stripped (every figure comes from the estimate); ReportLab renders the PDF; messages need approval before sending |

## Documents

* [docs/architecture.md](docs/architecture.md): agents, data flow, guardrails
* [docs/estimating.md](docs/estimating.md): the estimating method and worked examples
* [docs/visualizer-measurement.md](docs/visualizer-measurement.md): capture methods, reliability, rendering
* [docs/commercial.md](docs/commercial.md): customers, modules and proposed pricing, competitors, budget
* [docs/roadmap.md](docs/roadmap.md): the 16-week plan and launch gates
* [docs/deployment.md](docs/deployment.md): AWS deployment and operations
* [security/](security/): data security, privacy, AI vendors, incident response, accessibility
* [database/README.md](database/README.md), [monitoring/README.md](monitoring/README.md), [mobile/README.md](mobile/README.md)

Compliance notes describe how the design aligns with the relevant rules; they are not certifications or legal advice.
