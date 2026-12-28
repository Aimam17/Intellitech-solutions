# Data security

| Area (plan: TLS, KMS, MFA, RBAC, tenant isolation, audit, incident response) | Control |
|---|---|
| Transport | TLS 1.3 policy at the ALB (HTTP redirects); RDS requires TLS (`sslmode=require`); HSTS and strict headers (CSP `default-src 'none'`, frame-ancestors none, no-store on API responses) |
| Encryption at rest | One customer-managed KMS key (rotation on) for RDS, S3, Secrets Manager, CloudWatch Logs and ECR |
| Identity | Staff: Cognito with MFA required and admin-created users, or a school's OIDC IdP; the ALB-signed header is verified (ES256, ALB ARN). Development sign-in is refused in production. Students/parents: random 256-bit tokens, stored as HMAC, expiring, revocable, reissued with login cards |
| Management | Separate service and ALB rule, operator network CIDRs, platform admin + management token, audited |
| Role-based access | teacher < school_admin < district_admin < owner, plus classroom assignment for teachers; platform admin for organizations |
| Tenant isolation | `tenant_id` on every row and checked on every lookup (API and agents); the same 404 for "not yours" as "not there"; tests cover cross-organization and cross-classroom access |
| Least privilege | Task role: documents bucket and key, Textract DetectDocumentText, SES from one sender, RunTask on the sandbox family only. Sandbox role: its own S3 prefixes only. Deploy role: only from the protected GitHub environment |
| Uploads | Allow-listed types with magic-byte checks, size caps, no executables, ClamAV/GuardDuty scan before any processing |
| Untrusted code | Student programs: isolated Fargate task, no secrets, S3-only egress, `python -I -S`, empty environment, CPU/memory/file/process limits, expected values never sent |
| Untrusted text | Student answers and curriculum are data to the model: rubric evidence must be verbatim quotes; outputs are validated and clamped; tutor replies are length-limited with links removed |
| Logging | JSON logs with ids, counts and error classes; no bodies, query strings, names, answers or prompts. Traces carry the same |
| Audit | Append-only `audit_events` for every consequential action and policy decision |
| Containers | Read-only root filesystem, UID 10001, all capabilities dropped, no ECS Exec, private subnets only, image scanning in CI and ECR |
| Network | WAF managed rule groups and rate limits, optional CloudFront with origin secret, VPC flow logs, default security group locked |
| Backups | RDS automated backups (35 days) with deletion protection; S3 versioning with short non-current retention so deleted records really go |
| Secrets | Secrets Manager only, injected as ECS secrets; nothing in the repository (gitleaks in review), rotation runbook in `docs/deployment.md` |
