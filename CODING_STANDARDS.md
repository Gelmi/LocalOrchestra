# Coding Standards

Judgement-call rules for code review (`/code-review` and automated cold `review` Runs). Mechanical checks (formatting, imports, unused symbols, typing, non-root path alignment) are enforced deterministically by `ruff`, `mypy`, and `pytest` — keep them out of this file.

## State & Concurrency

- **Preserve terminal Run states:** Never overwrite `RunStatus.ABORTED` or fire `on_failure` escalation callbacks when a background worker exits after `cancel_run` aborted the Run.
- **Propagate post-container failures:** When host-side steps after a successful container exit (`push_branch`, PR creation) fail, mark the Run failed, include the underlying stderr/reason in `Run.error`, and invoke failure/escalation handling so tickets cannot retry indefinitely.
- **Keep active PR lifecycles on requeue:** Requeuing a ticket with an open PR (`awaiting_ci`, `awaiting_review`, `needs_rework`, `ready_for_human`) must retain its `PrLifecycle` link instead of deleting it and restarting `implement`.

## Module Seams & Interfaces

- **Keep HTTP routes thin:** Web Dashboard handlers in `src/localorchestra/dashboard.py` delegate state transitions to `Orchestrator` rather than duplicating claim/lifecycle/container cleanup logic.
- **Keep Provider credentials isolated (ADR-0004):** Never forward `GH_TOKEN` or `GITHUB_TOKEN` into Runner containers; all GitHub CLI operations and `git push` run on the Worker Node / Orchestrator host.
- **Use `GLOSSARY.md` terms cleanly:** Prefer canonical domain terms (`Orchestrator`, `Ticket Tracker`, `Git Host`, `Task`, `Trigger`, `Run`, `Runner`, `Worker Node`, `Provider`, `Frontier`, `Agent Brief`) in new symbols, prompts, logs, and docs.
