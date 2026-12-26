---
category: qa
name: cross-vendor-audit
description: Run blind diff review and classify SAFETY vs LIVENESS findings.
---
# Cross-Vendor Audit Runbook
1. Classify every finding as SAFETY (data loss, tenant leak, security) or LIVENESS (hang, stall, UX regression).
2. Emit a binary PASS or FAIL verdict via `comment_card`; never patch code directly.
