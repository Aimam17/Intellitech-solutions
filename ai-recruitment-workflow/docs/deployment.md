# Deployment runbook (AWS, ECS Fargate)

## What gets built

```
Internet ─▶ WAF ─▶ ALB (HTTPS, TLS 1.3 policy)
                    ├─ /portal/* /jobs/* /public/* /webhooks/stripe /health ─▶ api (no staff SSO; magic links / signatures)
                    └─ everything else ─▶ OIDC sign-in (agency IdP) ─▶ api (verifies the ALB-signed x-amzn-oidc-data)
Private subnets: api ×2+ (autoscaling), worker ×2, scheduler ×1, migrate (one-off) ── RDS PostgreSQL (Multi-AZ, TLS only)
                 └─ NAT ─▶ Anthropic, Google, Stripe, Greenhouse          └─ S3 documents (KMS) ◀─ GuardDuty Malware Protection
Secrets Manager (app secret) ─▶ ECS secrets      CloudWatch logs + alarms ─▶ SNS      ECR (immutable, scan on push)
```

## One-time setup

1. **Certificate and identity provider.**
   * Request an ACM certificate for your host name (e.g. `app.youragency.com`).
   * Create an OIDC web client in your identity provider (Google Workspace, Entra ID or Okta).
   * Register the redirect URI `https://<host>/oauth2/idpresponse`.
   * Restrict the client to your staff (internal app / assigned users). The ALB lets in anyone the IdP authenticates; RecruitOps then shows them nothing until an owner adds them to an agency.
2. **Terraform.**
   ```bash
   cd infra/terraform
   cp terraform.tfvars.example terraform.tfvars      # fill in; git-ignored
   export TF_VAR_oidc_client_secret=...               # never commit it
   terraform init && terraform apply
   ```
   Configure a remote state backend (S3 with locking) before production use. The state holds the generated database password.
3. **DNS.** Point the host name at `terraform output alb_dns_name`.
4. **Secrets.** Replace each `set-me` value in the app secret (`terraform output app_secret_arn`):
   ```bash
   aws secretsmanager get-secret-value --secret-id <arn> --query SecretString --output text > /tmp/app.json
   # edit /tmp/app.json: RECRUITOPS_ANTHROPIC_API_KEY, RECRUITOPS_STRIPE_API_KEY, RECRUITOPS_STRIPE_WEBHOOK_SECRET,
   # RECRUITOPS_STRIPE_PRICES ({"starter":"price_…","growth":"price_…","scale":"price_…"}),
   # RECRUITOPS_GOOGLE_TOKENS ({"<agency id>": {authorized-user token JSON}, "platform": {…}} – "platform" sends agency sign-up mail),
   # RECRUITOPS_GREENHOUSE_CREDENTIALS ({"<employer id>": {"client_id": "…", "client_secret": "…"}})
   aws secretsmanager put-secret-value --secret-id <arn> --secret-string file:///tmp/app.json && shred -u /tmp/app.json
   ```
   The containers refuse to start in production while any value is still `set-me`, or while any other production check fails (`recruitops/checks.py`).
5. **Stripe.** Add a webhook endpoint `https://<host>/webhooks/stripe` for `invoice.paid`, `invoice.payment_failed`, `invoice.voided` and `customer.subscription.*`.
6. **GitHub.**
   * Create the environment `recruitops-production` with required reviewers.
   * Add these environment variables: `RECRUITOPS_DEPLOY_ROLE_ARN`, `AWS_REGION`, `ECR_REPOSITORY_URL`, `ECS_NAME` (`recruitops-production`), `PRIVATE_SUBNETS` (comma separated) and `TASK_SECURITY_GROUP`. The deploy role trusts only that environment of this repository.
7. **First release.** Run the *ai-recruitment-workflow deploy* workflow on a commit with green CI. It builds, scans and pushes the image, runs migrations, and rolls the services. The services start on the placeholder `bootstrap` tag until this first release.
8. **First agency.**
   * Sign in at `https://<host>/` with an address listed in `platform_admins`.
   * Create the agency with `POST /tenants`. Alternatively, run `recruitops-admin create-agency` as a one-off ECS task using the migrate task definition with a command override.
   * Add members on the dashboard; owners manage roles.

## Options added for the workflow overview

| Variable | Default | What it does |
|---|---|---|
| `auth_provider` | `oidc` | `cognito` creates a user pool (MFA required, admin-created users only) and signs staff in through it; `terraform output cognito_user_pool_id` |
| `enable_cloudfront` | `false` | CloudFront in front of the ALB. Set `origin_domain_name` (resolves to the ALB, covered by `certificate_arn`) and `cloudfront_certificate_arn` (us-east-1). The ALB then accepts only CloudFront's addresses, and WAF blocks requests without the distribution's secret header. Point `domain_name` at `terraform output cloudfront_domain_name`. |
| `scheduler_mode` | `eventbridge` | EventBridge Scheduler runs `recruitops-scheduler --once` every 5 minutes (the scheduler service stays at 0 tasks); `service` keeps an always-on scheduler |
| `enable_managed_prometheus` | `false` | Amazon Managed Prometheus workspace and an ADOT sidecar in API tasks; import `deploy/grafana/recruitops.json` into Grafana |
| `otel_exporter_endpoint` | empty | OTLP/HTTP traces, e.g. Langfuse `https://us.cloud.langfuse.com/api/public/otel`; put `Authorization=Basic <base64 public:secret>` in `RECRUITOPS_OTEL_EXPORTER_HEADERS` |
| `embedding_provider` | `none` | `voyage` turns on semantic talent-pool search; put `RECRUITOPS_VOYAGE_API_KEY` in the integrations secret |

**Integrations secret** (`terraform output integrations_secret_arn`): `RECRUITOPS_TEAMS_WEBHOOK_URL` (a Teams
Workflows webhook for operator alerts), `RECRUITOPS_METRICS_TOKEN` (generated), `RECRUITOPS_VOYAGE_API_KEY`,
`RECRUITOPS_OTEL_EXPORTER_HEADERS`, `RECRUITOPS_LEVER_CREDENTIALS` (`{"<employer id>": {"api_key": "…", "perform_as": "<user id>"}}`)
and `RECRUITOPS_BULLHORN_CREDENTIALS` (`{"<employer id>": {"client_id": "…", "client_secret": "…", "refresh_token": "…"}}`),
and `RECRUITOPS_TWILIO_ACCOUNT_SID`, `RECRUITOPS_TWILIO_AUTH_TOKEN`, `RECRUITOPS_TWILIO_FROM_NUMBER` for opt-in
interview text reminders (with `sms_provider = "twilio"`; see [text-reminders.md](text-reminders.md)).
Empty values leave an integration off. Stripe prices for add-ons and CareerAI go in `RECRUITOPS_STRIPE_PRICES`
(`govtalent_team`, `govtalent_program`, `govtalent_enterprise`, `careerai_basic`, `careerai_plus`, `careerai_pro`).

**Upgrading an existing environment** (migration `0002`):

* The migration runs `CREATE EXTENSION IF NOT EXISTS vector`. RDS PostgreSQL 16 supports pgvector, and the migration runs as the master user.
* Existing employers keep their recorded fee and terms, with agreement status `none`. Have a lead propose each active employer's terms (Dashboard → Employers → Propose terms) and the owner approve them **before** the next submission or placement; both are refused until then.
* Placements now need the candidate's acceptance of the offer, recorded in the portal or by a recruiter with evidence (`POST /submissions/{id}/candidate-decision`).

**Upgrading an existing environment** (migrations `0008` and `0009`):

* Add the three `RECRUITOPS_TWILIO_*` keys to the integrations secret **before** deploying, with empty values if you
  are not using text reminders. ECS refuses to start a task whose secret is missing a listed key.
* Migration `0008` turns on row-level security ([data-separation.md](data-separation.md)). After the release, run
  `recruitops-admin launch-check --agency <slug>`: its `tenant_isolation` gate must pass. If it says the role skips
  row-level security, connect the app as an ordinary role.
* Migration `0009` adds the candidate's text-reminder number. Text reminders stay off until `sms_provider` is set.

## Releases

* Every push to `main` runs CI: tests on SQLite and PostgreSQL (with pgvector), migration up/down/check, the demo, image build and Trivy scan, a read-only non-root container check, the compose stack with ClamAV, shellcheck, and Terraform fmt/validate plus Checkov.
* Deploys are manual (`workflow_dispatch`) and need an environment approval and a green CI run for the exact commit.
* A failed migration stops the release before any service changes.
* Each ECS deployment circuit breaker rolls back automatically if new tasks fail health checks.

## Operating

| Need | How |
|---|---|
| Logs | CloudWatch group `/recruitops-production/app` (JSON; no request bodies or query strings) |
| Alerts | SNS topic `recruitops-production-alerts`. Alarms cover ALB 5xx, unhealthy hosts, DB CPU/storage, missing worker or scheduler, app errors, dead-letter jobs and model budget. |
| Failed jobs | Dashboard → Jobs → Replay (leads), after fixing the cause |
| Pending human work | Dashboard → Review queue and Tasks |
| Portal link problems | `recruitops-admin portal-link` / `revoke-portal-links` (one-off task) |
| Restore | RDS point-in-time restore (35 days); S3 versioning |
| Scale | `api_count`/`api_max_count`/`worker_count` in Terraform; workers lease jobs with `SKIP LOCKED`, so adding workers is safe |
| Agents | Dashboard → Command center: live state, pause/resume and monthly AI caps per agent (owner) |
| Escalation | Teams: dead-lettered jobs at once; the daily report flags approvals waiting over 24 h, overdue legal explanations and fairness flags |
| Launch gates | `recruitops-admin launch-check --agency <slug>` or `GET /tenants/{id}/launch-readiness` ([roadmap.md](roadmap.md)) |
| Access reviews | Every 90 days (a task is raised): Dashboard → Compliance → Access review |

## Security notes

* Staff identity: the ALB's ES256-signed `x-amzn-oidc-data` header is verified against the load balancer's ARN and AWS's published key. A forged header fails verification. Development sign-in (`X-User-Email`) is refused in production.
* Candidate and employer access uses magic links. The token sits in the URL fragment, is stored as an HMAC, expires (14 days by default) and can be revoked. WAF logs redact the `X-Portal-Token` header.
* Tasks run read-only, as UID 10001, with all Linux capabilities dropped. They have no ECS Exec and no public IPs. Their IAM role can only touch the documents bucket and its key.
* Uploads are size-capped and type-checked (PDF, DOCX without macros or embedded objects, TXT). They are scanned by GuardDuty, and no text is extracted until the scan reports clean.
