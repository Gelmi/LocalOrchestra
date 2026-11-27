---
status: accepted
---

# 1 Issue → 1 PR in V1 (defer integration branch)

In V1, each eligible ticket from the Frontier runs independently from the default branch (`main`) and opens its own Pull Request (`Closes #ID`), deferring shared `integration branch` support across sub-issues of a Spec.

## Considered Options

- **1 Issue → 1 PR (chosen for V1):** keeps git state management, conflict detection, and PR lifecycle simple while validating the core `implement` → `review` → `rework` pipeline.
- **Per-Spec integration branch in V1:** mirrors `/implement-spec` from day one, but requires continuous branch merging between concurrent Runners and chained PR management before runner telemetry is battle-tested.

## Consequences

- Tickets created by `/to-tickets` with `blocked_by` dependencies execute sequentially in V1: a downstream ticket enters the Frontier only after its blocker's PR is reviewed and merged by a human into the default branch.
- **V2 direction:** when a ticket belongs to a parent Spec issue, the Orchestrator should create a `spec/<parent-id>` integration branch, run unblocked sub-issues against it (matching `/implement-spec`), and maintain a single consolidated PR for the entire Spec.
