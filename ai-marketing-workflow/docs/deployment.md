# Deployment runbook (AWS, ECS Fargate)

## What gets built

```
Internet ─▶ WAF ─▶ ALB (HTTPS, TLS 1.3 policy)
                    ├─ /l/* /book/* /u /p /health ───────────────▶ api (landing pages, booking, signed unsubscribe and proposal links)
                    ├─ /events/* /hooks/* /billing/webhook /static/* ─▶ api (HMAC signatures per business / Stripe signatures)
                    ├─ /manage /manage/* (operator network only) ─▶ sign-in ─▶ management (platform admin + X-Management-Token)
                    └─ everything else ─▶ sign-in (Cognito with MFA, or OIDC) ─▶ api (verifies x-amzn-oidc-data)
Private subnets: api ×2+ (autoscaling), management ×1, worker ×2, scheduler (EventBridge, every 5 min), migrate (one-off)
                 RDS PostgreSQL 16 (Multi-AZ, TLS only)
                 NAT ─▶ Anthropic, Stripe, a contracted lead data API (optional); SES via AWS APIs
                 S3 documents (KMS): assets, imports, proposals ◀─ GuardDuty Malware Protection
Secrets Manager (app + integrations) ─▶ ECS secrets   CloudWatch logs + alarms ─▶ SNS   ECR (immutable, scan on push)
```

## One-time setup

1. **Certificate and sign-in.** Request an ACM certificate for the host name. Staff sign in through Cognito by
   default (MFA required, no self sign-up; create users in `terraform output cognito_user_pool_id`), or set
   `auth_provider = "oidc"` and register `https://<host>/oauth2/idpresponse`. A signed-in person sees nothing until
   an owner adds them to a business.
2. **SES.** Verify the platform sender (`mail_from`, used for alerts) and **each business's own from-address or
   domain** (outreach is sent as the business). Set up SPF, DKIM and DMARC for those domains, request production
   access, and set `ses_identity_arn`. Route replies, bounces and complaints to `/hooks/{tenant}/email` (for example
   SES receipt rules and SNS through a small forwarder that signs with the business's event secret).
3. **Terraform.**
   ```bash
   cd infrastructure/terraform
   cp terraform.tfvars.example terraform.tfvars      # fill in; git-ignored
   terraform init && terraform apply
   ```
   Configure a remote state backend (S3 with locking) first. The state holds generated secrets.
4. **DNS.** Point the host name at `terraform output alb_dns_name`.
5. **Secrets.** Replace each `set-me` in the app secret (`terraform output app_secret_arn`):
   ```bash
   aws secretsmanager get-secret-value --secret-id <arn> --query SecretString --output text > /tmp/app.json
   # edit: MKTFLOW_ANTHROPIC_API_KEY, MKTFLOW_STRIPE_API_KEY, MKTFLOW_STRIPE_WEBHOOK_SECRET
   aws secretsmanager put-secret-value --secret-id <arn> --secret-string file:///tmp/app.json && shred -u /tmp/app.json
   ```
   The link secret and management token are generated. Containers refuse to start in production while any value is
   `set-me` or any check in `mktflow/checks.py` fails (fake providers, a short link secret, `lead_data_provider =
   fake`, an AI vendor outside `approved_ai_vendors`, a short management token).
6. **Integrations secret** (`terraform output integrations_secret_arn`): `MKTFLOW_TEAMS_WEBHOOK_URL`,
   `MKTFLOW_OTEL_EXPORTER_HEADERS` and, only with a contract, `MKTFLOW_APOLLO_API_KEY` (empty leaves them off).
7. **Stripe.** Add a webhook to `https://<host>/billing/webhook` for `checkout.session.completed`. Checkout links
   are created per proposal from the business's offer.
8. **GitHub.** Create the environment `mktflow-production` with required reviewers and these variables:
   `MKTFLOW_DEPLOY_ROLE_ARN`, `AWS_REGION`, `ECR_REPOSITORY_URL`, `ECS_NAME` (`mktflow-production`),
   `PRIVATE_SUBNETS`, `TASK_SECURITY_GROUP`.
9. **First release.** Run *ai-marketing-workflow deploy* on a commit with green CI. It builds, scans, pushes,
   migrates, then rolls api, management, worker and scheduler.
10. **Businesses.** As a one-off task: `mktflow-admin create-business --config flooring
    --owner <email>`, then in the business portal set the sender and postal address, approve claims with evidence,
    and create the event key for the product.

## Rotation runbook

| Secret | How |
|---|---|
| Anthropic, Stripe keys | Create a new key at the provider, put it in the secret, force a new deployment, revoke the old key |
| Stripe webhook secret | Roll it in Stripe (both are valid for a period), update the secret, redeploy |
| A business's event secret | `POST /tenants/{id}/ingest-key` (owner); the old secret stops working at once; update the product or n8n |
| Management token | Put a new 48-character hex value in the secret, force a new deployment of `management` |
| Link secret | Invalidates outstanding unsubscribe and proposal links **and every business's event secret**. Only after an incident; then re-issue event keys. Unsubscribes already recorded are kept |
| Database password | RDS master password change, update `MKTFLOW_DATABASE_URL`, redeploy all roles |

## Operating

| Need | How |
|---|---|
| Logs | CloudWatch `/mktflow-production/app` (JSON; ids and counts, no email addresses, message bodies or query strings) |
| Alerts | SNS `mktflow-production-alerts`: ALB 5xx, unhealthy hosts, DB CPU and storage, worker missing, scheduler errors, app errors, dead letters, AI budget |
| Agents, dead letters, incidents | `https://<host>/manage` from the operator network, with the management token |
| Stop a business | Pause switch in the business portal (marketer and above) or `mktflow-admin pause --business <slug> --reason "..."` |
| Restore | RDS point-in-time restore (35 days); S3 versioning (deleted objects expire 7 days after deletion) |
| Scale | `api_count`, `api_max_count`, `worker_count`. Workers lease jobs with `SKIP LOCKED`, so more workers are safe |
| Retention | `privacy.retention` deletes inactive contacts after `contact_retention_days` (default 730) and messages after 400 days; deleted addresses stay suppressed |
