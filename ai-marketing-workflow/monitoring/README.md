# Monitoring

The monitoring agent and the platform's telemetry cover what the overview lists: worker activity, failures, costs,
deliverability, spend and the marketing funnel.

| Signal | Source | Where to look |
|---|---|---|
| Jobs by agent and outcome, run time, queue depth, approvals waiting | Prometheus metrics (`/metrics`, bearer token) | `grafana/mktflow.json` (import into Grafana; Amazon Managed Prometheus with `enable_managed_prometheus`) |
| AI tokens and cost by agent and purpose | metrics + `llm_usage` table | Grafana; `GET /tenants/{id}/billing`; management command center |
| API latency by route template | metrics | Grafana |
| Traces | OpenTelemetry (OTLP/HTTP), e.g. Langfuse | span per job and request; ids only |
| Errors, dead letters, AI budget reached | CloudWatch log metric filters → alarms → SNS | `infrastructure/terraform/ops.tf` |
| Processing failures | worker → business notification + Teams alert | management API, Teams channel |
| Leads, qualified rate, meetings, proposals, revenue, MRR, spend, CAC by channel and campaign | events, touches, spend | marketing dashboard (`GET /tenants/{id}/analytics/kpis`, `/analytics/channels`); portfolio view (`GET /portfolio`) |
| Sends, replies, unsubscribes, bounces, complaints; limits reached | outreach jobs and suppressions | command center (`GET /tenants/{id}/command-center`) |
| Spend at 80% of the monthly budget; campaigns paused at caps; approvals waiting past 48 h; AI spend at 80% | `spend.guard`, `monitoring.daily` | business notifications, Teams |
| Inbound leads and prospect replies not answered within 24 h | `sales.followups` | business notifications |
| Access | audit log | `GET /tenants/{id}/audit` |
| Incidents | `Incident` records | management API |

Datadog can ingest the same OTLP traces and scrape the same Prometheus endpoint; no code changes are needed.
Nothing in metrics, logs or traces carries names, email addresses, message bodies, prompts or model output.
