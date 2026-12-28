# Deployment runbook (AWS, ECS Fargate)

## What gets built

```
Internet ─▶ WAF ─▶ ALB (HTTPS, TLS 1.3 policy)
                    ├─ /portal/* /student /parent /billing/webhook /health ─▶ api (login-card links / Stripe signatures)
                    ├─ /manage /manage/* (operator network only) ─▶ sign-in ─▶ management (platform admin + X-Management-Token)
                    └─ everything else ─▶ sign-in (Cognito with MFA, or the school's OIDC) ─▶ api (verifies x-amzn-oidc-data)
Private subnets: api ×2+ (autoscaling), management ×1, worker ×2, scheduler (EventBridge, every 5 min), migrate (one-off)
                 sandbox (one-shot per student program: S3 endpoint only, no secrets)
                 RDS PostgreSQL 16 + pgvector (Multi-AZ, TLS only)
                 NAT ─▶ Anthropic, Stripe, LMS APIs; Textract and SES via AWS APIs
                 S3 documents (KMS) ◀─ GuardDuty Malware Protection
Secrets Manager (app + integrations) ─▶ ECS secrets   CloudWatch logs + alarms ─▶ SNS   ECR (immutable, scan on push)
```

## One-time setup

1. **Certificate and sign-in.**
   * Request an ACM certificate for your host name (e.g. `learn.yourschools.org`).
   * Staff sign-in defaults to Cognito (`auth_provider = "cognito"`): MFA required, no self sign-up. Create teacher users in the pool (`terraform output cognito_user_pool_id`).
   * Alternatively, use a district's identity provider (`auth_provider = "oidc"`, Google Workspace or Entra ID). Register `https://<host>/oauth2/idpresponse` and restrict the client to staff.
   * Either way, a signed-in person sees nothing until an owner or school admin adds them to an organization.
2. **SES.** Verify the sender domain or address used for reports (`mail_from`). Request production access, then set `ses_identity_arn`.
3. **Terraform.**
   ```bash
   cd infrastructure/terraform
   cp terraform.tfvars.example terraform.tfvars      # fill in; git-ignored
   terraform init && terraform apply
   ```
   Configure a remote state backend (S3 with locking) first. The state holds generated passwords.
4. **DNS.** Point the host name at `terraform output alb_dns_name`.
5. **Secrets.** Replace each `set-me` in the app secret (`terraform output app_secret_arn`):
   ```bash
   aws secretsmanager get-secret-value --secret-id <arn> --query SecretString --output text > /tmp/app.json
   # edit: EDUFLOW_ANTHROPIC_API_KEY, EDUFLOW_STRIPE_API_KEY, EDUFLOW_STRIPE_WEBHOOK_SECRET
   aws secretsmanager put-secret-value --secret-id <arn> --secret-string file:///tmp/app.json && shred -u /tmp/app.json
   ```
   `EDUFLOW_MANAGEMENT_TOKEN` and the portal secret are generated. The containers refuse to start in production while
   any value is `set-me`, or any check in `eduflow/checks.py` fails: fake providers, the local code runner, an incomplete
   sandbox configuration, an AI vendor that is not in `approved_ai_vendors`, a short management token.
6. **Integrations secret** (`terraform output integrations_secret_arn`):
   * `EDUFLOW_LMS_CREDENTIALS`: `{"<connection id>": {"access_token": "…", "base_url": "https://school.instructure.com"}}`.
     The connection id comes from `POST /tenants/{org}/lms/connections`. Tokens come from each platform's OAuth flow with
     the narrowest scopes: Classroom courses/rosters read-only plus coursework for students; Canvas teacher token;
     Graph `EduRoster.ReadBasic` and `EduAssignments.ReadWrite`; Clever and ClassLink district tokens.
   * `EDUFLOW_TEAMS_WEBHOOK_URL`, `EDUFLOW_VOYAGE_API_KEY`, `EDUFLOW_OTEL_EXPORTER_HEADERS`.
   * `EDUFLOW_METRICS_TOKEN` is generated.
   * Empty values leave an integration off.
7. **Stripe.** Create the Teacher Pro and Premium prices and set `stripe_price_teacher_pro` and `stripe_price_premium`. Add a webhook to `https://<host>/billing/webhook` for `checkout.session.completed`, `customer.subscription.*` and `invoice.payment_failed`.
8. **GitHub.** Create the environment `eduflow-production` with required reviewers and these variables:
   * `EDUFLOW_DEPLOY_ROLE_ARN`
   * `AWS_REGION`
   * `ECR_REPOSITORY_URL`
   * `ECS_NAME` (`eduflow-production`)
   * `PRIVATE_SUBNETS`
   * `TASK_SECURITY_GROUP`
9. **First release.** Run *ai-education-workflow deploy* on a commit with green CI. It builds, scans, pushes, migrates (pgvector is enabled by the migration), then rolls api, management, worker and scheduler. It also registers the sandbox task definition.
10. **First organization.** As a `platform_admins` user, `POST /tenants` (kind `school` or `district`, plan, contract), or run `eduflow-admin create-org` as a one-off task, then `eduflow-admin seed-standards`. The school admin records the DPA and the COPPA school authorization (`POST /agreements`) before any student work is processed.

## Rotation runbook

| Secret | How |
|---|---|
| Anthropic, Voyage, Stripe keys | Create a new key at the provider, put it in the secret, redeploy (or force a new deployment), revoke the old key |
| Stripe webhook secret | Roll it in Stripe (both are valid for a period), update the secret, redeploy |
| LMS tokens | Re-authorize the connection at the platform and replace the entry. Revoking at the platform stops access at once |
| Management token | `aws secretsmanager put-secret-value` with a new 48-character hex value, then force a new deployment of `management` |
| Portal secret | Rotating it invalidates every student and parent link and every printed answer sheet's code. Do it only after an incident, and reissue login cards |
| Database password | RDS master password change, update `EDUFLOW_DATABASE_URL`, redeploy all roles |

## Operating

| Need | How |
|---|---|
| Logs | CloudWatch `/eduflow-production/app` (JSON; ids and counts, no names, answers or query strings) |
| Alerts | SNS `eduflow-production-alerts`. Alarms cover ALB 5xx, unhealthy hosts, DB CPU/storage, worker missing, scheduler errors, app errors, dead letters and AI budget |
| Agents, dead letters, incidents | `https://<host>/manage` from the operator network, with the management token |
| Restore | RDS point-in-time restore (35 days); S3 versioning |
| Scale | `api_count`, `api_max_count`, `worker_count`. Workers lease jobs with `SKIP LOCKED`, so more workers are safe; OCR and OpenCV run in workers |
| Retention | The monitoring agent deletes an organization's student records 60 days after `contract_ends_on` (daily sweep) |
| Launch gates | `eduflow-admin launch-check --org <slug>` ([roadmap.md](roadmap.md)) |
