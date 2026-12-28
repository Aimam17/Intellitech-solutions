# Monitoring

The monitoring and compliance agent, plus the platform's telemetry, cover what the plan lists: jobs, costs,
latency, grading quality, access and incidents.

| Signal | Source | Where to look |
|---|---|---|
| Jobs by agent and outcome, run time, queue depth, approvals waiting | Prometheus metrics (`/metrics`, bearer token) | `grafana/eduflow.json` (import into Grafana; Amazon Managed Prometheus with `enable_managed_prometheus`) |
| AI tokens and cost by agent and purpose | metrics + `llm_usage` table | Grafana; `GET /tenants/{org}/billing`; management command center |
| API latency by route template | metrics | Grafana |
| Traces | OpenTelemetry (OTLP/HTTP), e.g. Langfuse | span per job and request; ids only |
| Errors, dead letters, AI budget reached | CloudWatch log metric filters → alarms → SNS | `infrastructure/terraform/ops.tf` |
| Processing failures | worker → admin notification + Teams alert | management API, Teams channel |
| Grading quality | calibration per method; pilot metrics | `GET /tenants/{org}/calibration`, `/pilot/metrics` |
| Approvals waiting > 48 h, agreements expiring, budget at 80% | `monitoring.daily` | teacher and admin notifications |
| Access | audit log, membership `last_seen_at` | `GET /tenants/{org}/audit` |
| Incidents | `Incident` records | management API |

Datadog can ingest the same OTLP traces and scrape the same Prometheus endpoint; no code changes are needed.
Nothing in metrics, logs or traces carries student names, answers, prompts or model output.
