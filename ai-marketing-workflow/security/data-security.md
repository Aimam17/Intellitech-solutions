# Data security

The platform holds prospects' and customers' names, work emails, titles, company facts, messages and payment
events for several businesses at once. Tests in `tests/test_security_privacy.py` cover isolation, signatures,
suppression and privacy rules.

| Area | Control |
|---|---|
| Transport | TLS 1.3 policy at the ALB (HTTP redirects); RDS requires TLS; HSTS and strict headers (CSP `default-src 'none'`, `frame-ancestors 'none'`, no-store on API responses) |
| Encryption at rest | One customer-managed KMS key (rotation on) for RDS, S3, Secrets Manager, CloudWatch Logs and ECR |
| Identity | Staff: Cognito with MFA and admin-created users, or OIDC; the ALB-signed header is verified (ES256, ALB ARN). Development sign-in is refused in production |
| Roles | viewer < marketer < manager < owner, plus compliance reviewer. Marketers draft and import; managers approve publishing, launches, sequences and proposals; owners raise budgets, manage the team and event keys. Nobody approves their own request |
| Business isolation | `tenant_id` on every row, checked on every lookup (API and agents); "not yours" and "not there" return the same 404 |
| Public links | Unsubscribe and proposal links are stateless HMAC tokens bound to the business, kind and record; product events and mail hooks need an HMAC-SHA256 signature made with that business's secret |
| Uploads | Allow-listed types with content checks (images, PDF, MP4, CSV), size caps, ClamAV / GuardDuty scan before use |
| Untrusted text | Replies, research notes and imports given to the model are data inside tags; drafts are checked against approved claims and wait for approval |
| Logging | JSON logs with ids, counts and error classes; no email addresses, message bodies, prompts or query strings |
| Audit | Append-only `audit_events` for every consequential action: imports, approvals, sends, suppressions, budget changes, pauses, exports, erasures |
| Containers | Read-only root filesystem, UID 10001, all capabilities dropped, private subnets only, image scanning in CI and ECR |
| Network | WAF managed rules, rate limits (tighter on landing-page forms and booking), VPC flow logs |
| Backups | RDS automated backups (35 days) with deletion protection; S3 versioning with 7-day non-current retention |
| Secrets | Secrets Manager only, injected as ECS secrets; nothing in the repository (gitleaks in review); rotation runbook in `docs/deployment.md` |
| Payments and ads | No card data touches the platform (Stripe checkout); no write access to ad accounts; agents cannot make payments |
