# Monitoring

The monitoring agent and the platform's telemetry cover what the overview lists: worker activity, failures, costs,
accuracy and financial KPIs.

| Signal | Source | Where to look |
|---|---|---|
| Jobs by agent and outcome, run time, queue depth, approvals waiting | Prometheus metrics (`/metrics`, bearer token) | `grafana/floorflow.json` (import into Grafana; Amazon Managed Prometheus with `enable_managed_prometheus`) |
| AI tokens and cost by agent and purpose | metrics + `llm_usage` table | Grafana; `GET /tenants/{id}/billing`; management command center |
| API latency by route template | metrics | Grafana |
| Traces | OpenTelemetry (OTLP/HTTP), e.g. Langfuse | span per job and request; ids only |
| Errors, dead letters, AI budget reached | CloudWatch log metric filters → alarms → SNS | `infrastructure/terraform/ops.tf` |
| Processing failures | worker → company notification + Teams alert | management API, Teams channel |
| Measurement accuracy, quantity and quote accuracy, visualizer ratings | pilot metrics from verifications, job costs and feedback | `GET /tenants/{id}/pilot/launch-gates` |
| Booked revenue, active projects, leads, outstanding proposals, conversion, margins, funnel | CRM records per period | contractor command center (`GET /tenants/{id}/command-center`) |
| Leads unanswered past 24 h, proposals expiring, approvals waiting past 48 h, AI spend at 80% | `lead.followups`, `monitoring.daily` | company notifications |
| Catalog problems | weekly `catalog.check` | company notifications |
| Access | audit log | `GET /tenants/{id}/audit` |
| Incidents | `Incident` records | management API |

Datadog can ingest the same OTLP traces and scrape the same Prometheus endpoint; no code changes are needed.
Nothing in metrics, logs or traces carries names, addresses, photos, prompts or model output.
