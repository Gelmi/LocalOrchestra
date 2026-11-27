---
status: accepted
---

# Mandatory Human Merge Gate in V1 (Start Slow)

In V1, no Pull Request created by the Orchestrator is auto-merged: every delivery stops in a review-ready state after passing deterministic checks and a cold cross-provider Automated Review (`code-review`).

## Considered Options

- **Human merge gate on 100% of PRs (chosen for V1):** follows the *Start Slow* principle (`software-factory`), ensuring spec gaps or hallucinations are caught by a human and fed back into deterministic checks and repo instructions before granting merge autonomy.
- **Immediate auto-merge for `risk:low` (< 250 lines):** speeds up delivery, but line count is a fragile proxy (a 5-line database migration can be destructive while a 300-line test refactor is safe) and risks creating a *slop cannon* before brakes earn trust.

## Consequences

- Every PR opened by the Orchestrator must follow the `/pr` structure (including `Evidence` and `Merge Danger: Door / Blast Radius`) and include a structured Automated Review comment covering both **Standards** and **Spec** axes.
- The engineer is notified only when a PR is ready for the merge click or when an issue is moved to `ready-for-human` after exhausting `rework` attempts.
- **V2 direction:** enable opt-in squash auto-merge only under strict predicates: `CI == green`, `Automated Review == PASS`, `Merge Danger Door == two-way`, zero protected paths touched (e.g., migrations, auth, billing, CI/infra), and an explicit opt-in label (e.g., `auto-merge`).
