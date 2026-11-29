---
status: accepted
---

# Dashboard-Managed Provider Auth, Worker Node Sync, and SQLite Config Overrides

Provider Auth and operational Provider settings (`enabled`, `model`, `effort`, `max_concurrent`) are managed from the Web Dashboard rather than by manually SSH-ing into each Worker Node or editing `config.yaml`: OAuth login runs inside an isolated container exposed via an embedded WebSocket PTY modal (with remote `localhost` callback forwarding), the resulting Provider Auth is synced across Worker Nodes over `Transport`, and operational overrides are stored in SQLite over a read-only `config.yaml`.

## Considered Options

- **WebSocket PTY login container + callback forwarder + tar/SSH sync + SQLite overrides (chosen):** works uniformly across all four Provider CLIs (`claude`, `agy`, `codex`, `opencode`) without brittle stdout scraping, handles remote LAN/Tailscale OAuth redirects without manual SSH tunnels, keeps `config.yaml` clean/read-only, and lets offline Worker Nodes catch up automatically before executing Runs.
- **Parsed native OAuth wizard in HTML:** avoids a terminal widget, but breaks whenever any Provider CLI changes its interactive login prompts or device-code flow.
- **Independent per-Worker-Node login and direct `config.yaml` mutation:** simpler locally, but forces repetitive manual logins across nodes, requires write permissions on `/etc/localorchestra/config.yaml`, and strips YAML comments/formatting.

## Consequences

- Each Worker Node uses a managed default `auth_base` (`~/.localorchestra/auth/<provider>`) whenever `session_dir` is not explicitly configured in `config.yaml`; explicit `session_dir` overrides remain respected.
- The login WebSocket endpoint enforces a strict per-Provider command allowlist inside an ephemeral container (no arbitrary host shell, at most one active login per Provider) and relies on LAN/Tailscale network trust matching the existing dashboard surface.
- Provider Auth sync tracks a content version/hash in SQLite per `(provider, worker_node)`: online nodes sync immediately after login, offline nodes are marked pending and auto-sync before their next Run, and disconnecting clears online nodes, marks offline nodes for pre-Run cleanup, and invalidates cached Quota Snapshots.
- SQLite Provider config overrides take precedence over `config.yaml` at runtime and survive restarts, with an explicit reset-to-default action per Provider.
