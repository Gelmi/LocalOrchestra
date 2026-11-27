---
status: accepted
---

# Ephemeral Container per Run with Local Git Mirror and Shared Cache Volumes

Each Run executes inside a fresh disposable container (`docker run --rm`) backed by an isolated `git clone --local` from a per-project mirror on the Worker Node and shared package-manager cache volumes, instead of reusing persistent per-project containers with multiple git worktrees.

## Considered Options

- **1 disposable container per Run + local Git mirror + shared cache volumes (chosen):** guarantees process, port, and filesystem isolation between concurrent agents on the same repository while keeping dependency installation near-instant via local offline caches.
- **1 persistent container per project with multiple git worktrees:** avoids repeated package downloads, but allows concurrent agents to collide on ports, background processes, and dirty container state, and breaks `git worktree` resolution unless parent `.git` metadata is also exposed across containers.

## Consequences

- Each Worker Node maintains `/var/cache/orchestrator/repos/<owner>/<repo>.git` as a bare/mirror cache and persistent cache volumes per ecosystem (`pnpm`, `npm`, `uv`/`pip`, `cargo`, `go`, `playwright`), while project tooling and agent CLIs live in base Docker images.
- Every Run gets its own isolated working copy via `git clone --local` (hardlinking Git objects in milliseconds) and leaves zero mutable runtime state behind after the container exits.
