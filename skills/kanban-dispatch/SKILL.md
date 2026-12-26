---
category: orchestration
name: kanban-dispatch
description: Stage ready cards, monitor live runs, and enforce lane handoff invariants.
---
# Kanban Dispatch Runbook
1. Inspect the board with `list_cards` before making changes.
2. Keep lane boundaries strict: Architect writes specs, Runner builds, QA verifies, R&D Scout proposes.
3. Gate risky rollouts via `request_human_approval`, use `dispatch_card` to launch specialist workers, and post concise status updates to the War Room.
