# Deploying and operating the pilot

One firm, one private AWS host, no inbound network access. Everything below is done once per firm unless it says
otherwise.

```
staff browser ──(aws ssm port forward)──▶ host 127.0.0.1:4180 oauth2-proxy ── Google SSO + 2-Step ──▶ api
                                                                                  worker ×2, scheduler
                                          PostgreSQL (internal network, no internet) · ClamAV
GitHub "deploy" workflow ──OIDC──▶ AWS deploy role ──▶ ECR image + S3 release bundle ──SSM──▶ deploy.sh
```

## 1. Before anything else

- Finish the compliance items in the README's "Before the pilot" list (FTC Safeguards Rule, IRS Pub. 4557, IRC §7216
  consent, data-processing terms). The deployment controls below support those reviews; they don't replace them.
- In the firm's Google Workspace admin console, **enforce 2-Step Verification** for everyone who will sign in. That
  is the MFA requirement: oauth2-proxy accepts only Workspace accounts from the firm's domain, and Google refuses
  sign-in without the second factor.

## 2. Infrastructure

```bash
cd infra/terraform
cp terraform.tfvars.example terraform.tfvars      # tenant_slug, alert_email
terraform init && terraform apply
```

Confirm the SNS subscription email so alarms reach you. Note the outputs; you need them below.

> Cost note: the hardened stack needs `t3.medium` (4 GB). ClamAV alone uses about 1.2 GB, so the proposal's
> `t3.small` line no longer fits. Budget roughly $30/month for the instance instead of $15, before storage, KMS,
> CloudTrail and GuardDuty.

## 3. Secrets

1. Create a Google OAuth client of type **Web application** with redirect URI
   `http://localhost:4180/oauth2/callback` (for sign-in) and, separately, the *Desktop* client for Gmail/Calendar
   (README, "Connecting Gmail").
2. Fill in a copy of `.env.example` and store the whole file as the value of the `app-env` secret
   (`terraform output app_env_secret_arn`). Generate every random value with `openssl rand`.
3. Set `INTELLITECH_S3_BUCKET` and `INTELLITECH_S3_KMS_KEY_ID` from the Terraform outputs.

The services refuse to start in production if anything required is missing or unsafe (SQLite, the shared API key,
stand-in mail/calendar, no ClamAV, a short proxy secret). The error names the setting.

## 4. GitHub deploy

In the repository settings, create the environment **production** with **required reviewers** and these
environment *variables* (identifiers, not secrets): `AWS_DEPLOY_ROLE_ARN`, `AWS_REGION`, `ECR_REPOSITORY_URL`,
`OPS_BUCKET`, `INSTANCE_ID`. The deploy role can only be assumed by jobs running in that environment.

Deploy: Actions → **ai-accountant-workflow deploy** → Run workflow → the commit SHA (it must have passed CI).
The workflow builds and scans that commit, pushes it to ECR under the SHA (tags are immutable), uploads the release
bundle and runs `deploy/deploy.sh` over SSM. On the host the script:

1. writes `.env` from Secrets Manager and renders the oauth2-proxy config,
2. pulls the image, **backs up the database**, records the schema revision,
3. runs migrations and starts the new release, waits until every service is healthy and `/ready` passes,
4. otherwise migrates the schema back and restarts the previous release.

## 5. First firm and first users

```bash
aws ssm start-session --target <instance_id>
sudo -i && cd /opt/intellitech/current
docker compose --project-name intellitech --env-file .env -f docker-compose.yml -f docker-compose.aws.yml \
  exec api intellitech-admin create-tenant "Rivera & Co. CPAs" rivera-cpas --owner dana@riveracpas.com
```

From then on the owner manages people in the API (`PUT /tenants/{id}/members`), and every change is attributed to
the signed-in owner in the audit log. Roles, lowest to highest:

| Role | Can |
|---|---|
| viewer | read the queue, tasks, jobs, documents, reports |
| staff | poll mail, upload documents, approve routine emails and reminders, close tasks |
| accountant | everything above, plus approve postings, uncertain categories and sensitive emails; manage clients; replay dead jobs; read the audit log |
| cpa | everything above (professional-only items are routed to this role as tasks) |
| owner | everything above, plus manage members |

Copy the Gmail/Calendar token into the app volume:
`docker compose ... cp google_token_<TENANT_ID>.json api:/data/`.

## 6. Daily use

```bash
aws ssm start-session --target <instance_id> --document-name AWS-StartPortForwardingSession \
  --parameters portNumber=4180,localPortNumber=4180
```

Open <http://localhost:4180>, sign in with the firm Google account. Mail polling, the 8:00 briefing and the 16:30
report run on their own (`intellitech-scheduler`).

## 7. Monitoring

CloudWatch alarms email `alert_email` when:

| Alarm | Meaning / action |
|---|---|
| `system-status` | AWS hardware fault; the instance is recovered automatically |
| `instance-status` | the OS stopped responding; reboot from the console, then check the logs |
| `cpu` | sustained load; check for a stuck job or move to `t3.large` |
| `errors` | application errors: CloudWatch log group `/intellitech/...`, filter `{ $.level = "ERROR" }` |
| `dead_letter` | a job failed permanently: dashboard → jobs, fix the cause, replay |
| `unauthorized` | a bot action was blocked by policy: read the audit log for that correlation id |
| `worker_lost` | a worker died mid-job; the job was reclaimed automatically |

Patch Manager installs OS security updates every Sunday 08:00 UTC and reboots if needed. The containers come back
by themselves (`restart: unless-stopped`).

## 8. Backups and restore

- **Database:** logical `pg_dump` nightly (06:30 UTC) and before every deploy, to `s3://<ops_bucket>/db-backups/`,
  KMS-encrypted, kept `backup_retention_days`. AWS Backup also snapshots the whole volume daily.
- **Documents:** S3 versioning plus the lifecycle rules on the documents bucket.

Restore the database:

```bash
cd /opt/intellitech/current
aws s3 cp s3://<ops_bucket>/db-backups/<file>.dump /tmp/restore.dump
C="docker compose --project-name intellitech --env-file .env -f docker-compose.yml -f docker-compose.aws.yml"
$C stop api worker scheduler oauth2-proxy
$C cp /tmp/restore.dump db:/tmp/restore.dump
$C exec db pg_restore -U intellitech -d intellitech --clean --if-exists /tmp/restore.dump
$C up -d
```

**Test a restore before the pilot starts** (README checklist), and every quarter after.

## 9. Rollback

Run the deploy workflow with the previous good SHA. Releases are immutable, so this is the same image that ran
before. If a migration cannot be reversed, restore the pre-deploy backup (`*-pre-deploy-<sha>.dump`).

## 10. Removing the stack

Set `termination_protection = false`, apply, then `terraform destroy`. The KMS key waits 30 days before deletion;
the buckets must be emptied first, which keeps you from deleting client documents by accident.
