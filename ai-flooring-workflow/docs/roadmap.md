# Roadmap and launch gates

The overview's suggested sequence, with what this repository already covers. Start with photo visualization,
scaled plans and confirmed measurements; do not promise video-to-accurate-3D in the MVP.

| Weeks | Deliverable (overview) | Status here |
|---|---|---|
| 1–2 | Contractor discovery, sample project dataset, product catalog, secure upload and project workspace | Catalog import with revisions, sample catalog, scanned uploads, projects. Discovery interviews and a real sample dataset are still to do |
| 3–5 | Floor segmentation, photo previews, manual/plan-calibrated measurements, editable room geometry | Built. Tune segmentation on real photos; decide whether SAM 2 is needed |
| 6–8 | 3D viewer, material mapping, pricing rules, carton rounding, quantity validation | Built (glTF + three.js, estimating engine, overview examples as tests) |
| 9–11 | Contractor dashboard, branded proposal PDFs, permissions and approval workflow | Built (command center, proposals, roles, approvals) |
| 12–16 | Pilot, accuracy testing, guided capture on supported devices, billing, controlled launch | Pilot metrics, launch gates, Stripe modules and the RoomPlan reference are in place. The native capture apps, real accuracy data and the pilot itself remain |

## Launch gates (`GET /tenants/{id}/pilot/launch-gates`, `floorflow-admin launch-check`)

| Gate | Passes when (starting thresholds in `services/pilot.py`) |
|---|---|
| Area vs verified measurements | At least 10 verified models; mean absolute deviation ≤ 5%; 90% within tolerance |
| Quantities vs actual jobs | At least 5 accepted jobs; purchased material area vs installed area recorded in job costs within 8% on average |
| Quotes vs actual jobs | At least 5 accepted jobs; the estimate's direct cost vs the recorded job cost within 10% on average |
| Authorized product assets | No texture uploaded without recorded permission |
| Photo visualizer quality | At least 20 staff ratings of previews (1–5), averaging 4 or more |
| Sign-off before final proposals | No final proposal without a signed-off estimate |
| Privacy/security review, legal review | Recorded with reviewer and reference |

Pilot with a small set of flooring companies and a limited catalog first. Small samples are noisy, so every figure
carries its sample size; thresholds are starting points to revisit with the pilot companies.

## After the MVP

* Native capture apps (RoomPlan on iOS, ARCore Depth on supported Android devices) built from `mobile/`.
* Multi-view reconstruction (COLMAP/Open3D) for video, once accuracy can be shown against verified jobs.
* PBR materials (roughness and normal maps) in the 3D viewer; photoreal offline renders.
* Supplier price feeds and availability APIs where suppliers offer them.
* Step Functions or LangGraph only if the job graph outgrows the queue.
