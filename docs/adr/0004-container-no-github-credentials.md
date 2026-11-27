---
status: accepted
---

# Zero GitHub Credentials Inside Runner Containers

Runner containers execute without GitHub tokens or SSH keys: the agent only reads mounted issue context, edits files, runs local checks, and commits to its isolated branch, while the Worker Node and Orchestrator outside the container perform `git push` and all `gh` API mutations.

## Considered Options

- **No GitHub credentials inside containers (chosen):** prevents a `--dangerously-skip-permissions` agent run from force-pushing protected branches, closing issues prematurely, or modifying unrelated repo settings, and keeps PR formatting and label transitions deterministic in Python.
- **Scoped PAT mounted in the container:** allows the agent CLI to call `gh pr create` directly, but widens the blast radius of autonomous tool execution and forces secret rotation across containers.

## Consequences

- The container writes a structured run summary artifact (used by the Orchestrator to populate the `/pr` body) and commits to the checked-out feature branch.
- The Worker Node validates the local branch diff against `main`, pushes the branch, and the Orchestrator creates/updates the PR and issue comments via `gh`.
