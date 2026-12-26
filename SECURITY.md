# Security Policy

## Reporting a Vulnerability

Please **do not** open public GitHub issues for security vulnerabilities.

Instead, report vulnerabilities privately via **GitHub Security Advisories** on `https://github.com/glassreef/control-plane/security/advisories/new`.

Please include:
- A clear description of the vulnerability and its potential impact (e.g., tenant isolation, SSRF, auth bypass, secret exposure).
- Minimal reproduction steps or a failing test case.
- Affected version / commit SHA and deployment topology (Docker Compose, Kubernetes Helm, or Cloud Run).

## Security Architecture Baseline

- **Tenant Isolation:** 10 Postgres tables enforce `ENABLE` + `FORCE ROW LEVEL SECURITY` under a `NOBYPASSRLS` runtime role.
- **Federation:** Cross-reef peering requires explicit one-time invite redemption (`peering_invites`), Fernet-encrypted HMAC-SHA256 webhook secrets (`±300s` replay window), and instant revocation.
- **Human-in-the-Loop & Tool Governance:** Per-profile `allowed_tools`, `denied_tools`, and `approval_required_tools` policies with durable Postgres-checkpointed `interrupt()` / `Command(resume=...)`.
- **Sandboxing:** Local shell sandbox execution is disabled by default (`GLASSREEF_ALLOW_UNSAFE_LOCAL_SANDBOX=false`); use isolated container/Cloud Run Job execution in production.
