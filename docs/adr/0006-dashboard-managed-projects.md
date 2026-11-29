---
status: accepted
---

# Dashboard-Managed Projects in SQLite Over Read-Only YAML

Projects are managed from a dedicated `/projects` page in the Web Dashboard and persisted as full records in SQLite on top of read-only `config.yaml` / `projects_file` definitions, using SQLite tombstones (`deleted = true`) so YAML-seeded Projects can be edited, paused, or removed uniformly without mutating YAML files on disk.

## Considered Options

- **SQLite full-record overlay with tombstones over read-only YAML (chosen):** matches ADR-0005 by keeping YAML files read-only and versionable, lets operators add/edit/pause/remove Projects at runtime without restarts, and stores complete Project records in SQLite so `projects_file` and YAML config can be retired cleanly in a future migration.
- **Immediate full migration to SQLite (dropping `projects_file` now):** simpler precedence rules, but breaks existing deployments and setup docs before the broader move away from YAML configuration is planned.
- **Direct YAML file mutation from the Dashboard:** avoids precedence/tombstone logic, but requires write permissions on config directories, risks stripping YAML comments/formatting, and diverges from ADR-0005.

## Consequences

- Effective Projects at runtime are computed by merging YAML-seeded Projects with SQLite records: SQLite rows take precedence, `deleted = true` hides a YAML-seeded Project across restarts, and re-adding the same `owner/repo` resurrects it with the new configuration.
- Pausing a Project (`enabled = false`) drains in-flight Runs and halts all new Orchestrator activity for that Project (including Frontier polling, PR `review`, and `rework`).
- Removing a Project is blocked while any Run is active for it and preserves historical Runs in SQLite as well as git mirrors and `cache_volumes` on Worker Nodes.
- Creating a Project validates access via `gh repo view <owner/repo>` (blocking save on failure), with optional on-demand discovery via `gh repo list`.
