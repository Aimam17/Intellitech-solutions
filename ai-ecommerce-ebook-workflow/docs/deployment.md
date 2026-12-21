# Deployment runbook (AWS, ECS Fargate)

## What gets built

```
Internet ─▶ WAF ─▶ ALB (HTTPS, TLS 1.3 policy)
                    ├─ /d/* /webhooks/shopify/* /health ─▶ api (signed download tokens / Shopify HMAC)
                    └─ everything else ─▶ Cognito sign-in (MFA) ─▶ api (verifies the ALB-signed x-amzn-oidc-data)
Private subnets: api (autoscaling), worker (2 vCPU / 4 GB, FFmpeg), scheduler ×1, migrate (one-off)
                 │                                       └─ RDS PostgreSQL (encrypted, TLS only, 35-day backups)
                 └─ NAT ─▶ Anthropic, OpenAI, ElevenLabs, Shopify, Lulu
S3 assets (KMS, versioned) ◀─ GuardDuty Malware Protection        SES (download emails)        Secrets Manager
CloudWatch logs + alarms ─▶ SNS (+ Teams webhook from the app)    ECR (immutable tags, scan on push)
```

The specification lists API Gateway, Step Functions and EventBridge. This build uses an ALB with Cognito in front
of FastAPI, and a PostgreSQL job queue for orchestration. The queue gives leases, retries with backoff,
dead-lettering and idempotency keys, at lower cost and with fewer moving parts. Move to Step Functions when a
workflow needs cross-service fan-out the queue can't express.

## One-time setup

1. **Certificate.** Request an ACM certificate for the studio host name (e.g. `studio.example-books.com`).
2. **Terraform.**
   ```bash
   cd infra/terraform
   cp terraform.tfvars.example terraform.tfvars   # fill in; git-ignored
   terraform init && terraform apply
   ```
   Configure a remote state backend (S3 with locking) first. The state holds the generated database password and
   download-link key.
3. **DNS and email.**
   * Point the host name at `terraform output alb_dns_name`.
   * Publish the SES DKIM records (`terraform output ses_dkim_tokens`).
   * Ask AWS to move SES out of the sandbox so download emails reach customers.
4. **Staff accounts.** Create users in the Cognito pool (`terraform output cognito_user_pool_id`). Sign-up is
   admin-only and MFA is required. Signing in gives no access by itself: an owner adds each person to the studio
   with a role.
5. **Secrets.** Replace each `set-me` in the app secret (`terraform output app_secret_arn`). The services refuse to
   start while any placeholder remains.
   ```bash
   aws secretsmanager get-secret-value --secret-id <arn> --query SecretString --output text > /tmp/app.json
   # EBOOKFLOW_ANTHROPIC_API_KEY, EBOOKFLOW_OPENAI_API_KEY, EBOOKFLOW_ELEVENLABS_API_KEY,
   # EBOOKFLOW_SHOPIFY_CLIENT_ID / _CLIENT_SECRET (Dev Dashboard app), EBOOKFLOW_SHOPIFY_WEBHOOK_SECRET
   # (the app's client secret, which signs webhooks), EBOOKFLOW_LULU_CLIENT_KEY / _CLIENT_SECRET,
   # EBOOKFLOW_ALERT_WEBHOOK_URL (Microsoft Teams Workflows webhook; may stay empty)
   aws secretsmanager put-secret-value --secret-id <arn> --secret-string file:///tmp/app.json && shred -u /tmp/app.json
   ```
6. **Shopify.**
   * Create the app in the Dev Dashboard with scopes `write_products`, `write_orders` (orders and refunds), `write_fulfillments`,
     `write_merchant_managed_fulfillment_orders`, `write_discounts` and `write_publications`.
   * Install it on the store.
   * Register webhooks at `https://<host>/webhooks/shopify/<studio-slug>` for `orders/paid`, `refunds/create`,
     `app/uninstalled`, `customers/data_request`, `customers/redact` and `shop/redact`.
7. **GitHub.**
   * Create the environment `ebookflow-production` with required reviewers.
   * Add these variables: `EBOOKFLOW_DEPLOY_ROLE_ARN`, `AWS_REGION`, `ECR_REPOSITORY_URL`, `ECS_NAME`
     (`ebookflow-production`), `PRIVATE_SUBNETS` and `TASK_SECURITY_GROUP`.
8. **First release.** Run *ai-ecommerce-ebook-workflow deploy* on a commit with green CI. It builds, scans and pushes
   the image, runs migrations as a one-off task, then rolls the services.
9. **First studio.** Sign in with an address in `platform_admins`, call `POST /tenants` (it seeds the five starter
   franchises), add the team, and have a publisher record each franchise's trademark search.

## Releases

* CI on every push covers:
  - lint, and tests on SQLite and PostgreSQL;
  - migrations up/down/check;
  - the full-HD demo;
  - image build, Trivy scan and a read-only non-root container check;
  - the compose stack with ClamAV, running the full demo *inside the production image* on PostgreSQL;
  - shellcheck, and Terraform fmt/validate.
* The production image does not include EPUBCheck: the Java libraries bundled with it carry known CVEs, which the
  image scan rejects. CI runs EPUBCheck on every rendered test book. In production, QA reports EPUB validation as
  "structural checks only", and the KDP checklist has the uploader run EPUBCheck and Kindle Previewer first.
* Deploys are manual. They need an environment approval and a green CI run for the exact commit. A failed migration
  stops the release, and ECS circuit breakers roll back unhealthy tasks.

## Operating

| Need | How |
|---|---|
| What needs a person | Dashboard → Approvals and Tasks (KDP uploads, licence checks, QA failures, refunds, POs, campaign set-up) |
| Agent health | Dashboard → Agents (jobs by agent and status; replay dead-letter jobs after fixing the cause) |
| Spend | Dashboard → Budgets (per-agent monthly caps, per-story costs, ad caps) |
| Alerts | SNS topic `ebookflow-production-alerts` (ALB 5xx, unhealthy hosts, DB, missing workers, app errors, dead letters, budget caps) and the Teams webhook |
| Customer cannot download | Dashboard → Orders → Resend links; `ebookflow-admin revoke-downloads` for abuse |
| Restore | RDS point-in-time restore (35 days); S3 versioning |
| Scale | `api_count` / `worker_count` in Terraform. Workers lease jobs with `SKIP LOCKED`, so more workers is safe. Rendering is the heavy step. |
