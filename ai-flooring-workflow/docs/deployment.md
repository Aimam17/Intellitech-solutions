# Deployment runbook (AWS, ECS Fargate)

## What gets built

```
Internet ─▶ WAF ─▶ ALB (HTTPS, TLS 1.3 policy)
                    ├─ /home /homeowner/* /p /proposal-link* /health ─▶ api (emailed links)
                    ├─ /v/* /widget/* /static/* /billing/webhook ─────▶ api (widget key + frame-ancestors / Stripe signatures)
                    ├─ /manage /manage/* (operator network only) ─▶ sign-in ─▶ management (platform admin + X-Management-Token)
                    └─ everything else ─▶ sign-in (Cognito with MFA, or the company's OIDC) ─▶ api (verifies x-amzn-oidc-data)
Private subnets: api ×2+ (autoscaling), management ×1, worker ×2 (OpenCV segmentation and rendering),
                 scheduler (EventBridge, every 5 min), migrate (one-off)
                 RDS PostgreSQL 16 (Multi-AZ, TLS only)
                 NAT ─▶ Anthropic, Stripe, optional SAM 2 endpoint; SES via AWS APIs
                 S3 documents (KMS): captures, renders, textures, proposals ◀─ GuardDuty Malware Protection
Secrets Manager (app + integrations) ─▶ ECS secrets   CloudWatch logs + alarms ─▶ SNS   ECR (immutable, scan on push)
```

## One-time setup

1. **Certificate and sign-in.**
   * Request an ACM certificate for your host name (e.g. `app.floorflow.example`).
   * Company staff sign in through Cognito by default (`auth_provider = "cognito"`): MFA required, no self sign-up.
     Create staff users in the pool (`terraform output cognito_user_pool_id`).
   * Or use a company's identity provider (`auth_provider = "oidc"`). Register `https://<host>/oauth2/idpresponse`.
   * A signed-in person sees nothing until an owner adds them to a company. Homeowners never use the pool: they sign
     in with emailed links.
2. **SES.** Verify the sender (`mail_from`) used for sign-in links and proposals. Request production access, then set
   `ses_identity_arn`.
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
   # edit: FLOORFLOW_ANTHROPIC_API_KEY, FLOORFLOW_STRIPE_API_KEY, FLOORFLOW_STRIPE_WEBHOOK_SECRET
   aws secretsmanager put-secret-value --secret-id <arn> --secret-string file:///tmp/app.json && shred -u /tmp/app.json
   ```
   The management token and the portal secret are generated. Containers refuse to start in production while any
   value is `set-me` or any check in `floorflow/checks.py` fails: fake providers, image metadata stripping turned
   off, a SAM 2 endpoint without HTTPS, an AI vendor outside `approved_ai_vendors`, a short management token.
6. **Integrations secret** (`terraform output integrations_secret_arn`): `FLOORFLOW_TEAMS_WEBHOOK_URL` and
   `FLOORFLOW_OTEL_EXPORTER_HEADERS` (empty leaves them off). `FLOORFLOW_METRICS_TOKEN` is generated.
7. **Stripe.** Create a price per module and set `stripe_prices` (`measure=price_…,estimate=price_…,crm=price_…,
   white_label=price_…`). Add a webhook to `https://<host>/billing/webhook` for `checkout.session.completed`,
   `customer.subscription.*` and `invoice.payment_failed`.
8. **SAM 2 (optional).** The default segmenter needs no GPU. To use SAM 2, host it yourself behind HTTPS in your
   account (for example a GPU instance or SageMaker endpoint that accepts an image and returns a mask), then set
   `segmenter = "sam2"` and `sam2_endpoint`. Images then go to that service only.
9. **GitHub.** Create the environment `floorflow-production` with required reviewers and these variables:
   `FLOORFLOW_DEPLOY_ROLE_ARN`, `AWS_REGION`, `ECR_REPOSITORY_URL`, `ECS_NAME` (`floorflow-production`),
   `PRIVATE_SUBNETS`, `TASK_SECURITY_GROUP`.
10. **First release.** Run *ai-flooring-workflow deploy* on a commit with green CI. It builds, scans, pushes,
    migrates, then rolls api, management, worker and scheduler.
11. **Platform data.** As a one-off task: `floorflow-admin seed-showcase` (the homeowner showcase catalog; replace
    it with authorized products before launch), then `floorflow-admin create-company …` or `POST /tenants` per pilot
    company, and `floorflow-admin verify-company` after checking licence and insurance.

## Rotation runbook

| Secret | How |
|---|---|
| Anthropic, Stripe keys | Create a new key at the provider, put it in the secret, force a new deployment, revoke the old key |
| Stripe webhook secret | Roll it in Stripe (both are valid for a period), update the secret, redeploy |
| Management token | `aws secretsmanager put-secret-value` with a new 48-character hex value, then force a new deployment of `management` |
| Portal secret | Invalidates every homeowner sign-in link and customer proposal link. Do it only after an incident; homeowners request a new link, contractors resend proposals |
| Widget keys | `PUT /tenants/{id}/widget` keeps the key; to rotate, clear `widget_key` in the database and save again, then update the embed code |
| Database password | RDS master password change, update `FLOORFLOW_DATABASE_URL`, redeploy all roles |

## Operating

| Need | How |
|---|---|
| Logs | CloudWatch `/floorflow-production/app` (JSON; ids and counts, no names, addresses, images or query strings) |
| Alerts | SNS `floorflow-production-alerts`: ALB 5xx, unhealthy hosts, DB CPU/storage, worker missing, scheduler errors, app errors, dead letters, AI budget |
| Agents, dead letters, incidents | `https://<host>/manage` from the operator network, with the management token |
| Restore | RDS point-in-time restore (35 days); S3 versioning (deleted homeowner files expire 7 days after deletion) |
| Scale | `api_count`, `api_max_count`, `worker_count`. Workers lease jobs with `SKIP LOCKED`, so more workers are safe; segmentation and rendering run in workers (white-label renders run in the API) |
| Retention | The monitoring agent deletes inactive homeowner accounts, photos and plans after `homeowner_retention_days` unless a proposal was accepted |
| Launch gates | `floorflow-admin launch-check --company <slug>` ([roadmap.md](roadmap.md)) |
