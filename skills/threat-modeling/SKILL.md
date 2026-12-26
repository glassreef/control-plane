---
category: security
name: threat-modeling
description: Map trust boundaries, tenant isolation invariants, and rollback paths.
---
# Threat Modeling Runbook
1. Identify every trust boundary crossed (auth, tenant RLS, MCP egress, token vault).
2. State the exact invariant that prevents cross-tenant leakage or secret exposure.
