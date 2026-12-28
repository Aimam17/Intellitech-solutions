# Data security

Home photos, floor plans and contact details reveal where people live and what is inside their homes. The controls
below protect them; tests in `tests/test_security_privacy.py` cover the isolation and consent rules.

| Area | Control |
|---|---|
| Transport | TLS 1.3 policy at the ALB (HTTP redirects); RDS requires TLS; HSTS and strict headers (CSP `default-src 'none'`, `frame-ancestors 'none'` except the white-label page, which allows only the company's registered origins; no-store on API responses) |
| Encryption at rest | One customer-managed KMS key (rotation on) for RDS, S3, Secrets Manager, CloudWatch Logs and ECR |
| Identity | Company staff: Cognito with MFA and admin-created users, or the company's OIDC provider; the ALB-signed header is verified (ES256, ALB ARN). Homeowners and customers: random 256-bit link tokens stored as HMAC, expiring, revocable; sign-in requests answer the same whether or not an account exists. Development sign-in is refused in production |
| Roles | installer < estimator < manager < owner. Estimators prepare; managers approve sends, sign off finals and change prices; owners manage the team, billing, widget and large discounts. No one grants a role above their own |
| Tenant isolation | `tenant_id` on every row and checked on every lookup (API and agents); "not yours" and "not there" return the same 404; a forged job for another company's project dies without effect |
| Consent scopes | A company sees a homeowner's project only through a `ProjectShare`, and only the parts shared: design (always), photos, plans, contact, address. Revocation takes effect at once |
| Uploads | Allow-listed types with magic-byte checks (images, PDF, video, RoomPlan JSON, PLY, USDZ, CSV), size caps, ClamAV / GuardDuty scan before processing. Photos are re-encoded without EXIF (GPS, device) before storage |
| Product assets | Textures are shown only with recorded manufacturer permission; otherwise a neutral stand-in |
| Untrusted text | Customer text given to the model is data inside tags; drafts carry no numbers and wait for approval |
| Logging | JSON logs with ids, counts and error classes; no names, addresses, images, prompts or query strings |
| Audit | Append-only `audit_events` for every consequential action: shares, verifications, sign-offs, approvals, sends, acceptances (with the PDF's SHA-256), deletions |
| Containers | Read-only root filesystem, UID 10001, all capabilities dropped, private subnets only, image scanning in CI and ECR |
| Network | WAF managed rules, rate limits (tighter on white-label renders and homeowner sign-in), VPC flow logs |
| Backups | RDS automated backups (35 days) with deletion protection; S3 versioning with 7-day non-current retention so deleted photos really go |
| Secrets | Secrets Manager only, injected as ECS secrets; nothing in the repository (gitleaks in review); rotation runbook in `docs/deployment.md` |
