# Orchestrator

An autonomous orchestrator that consumes structured GitHub tickets, selects an available AI subscription provider, and delivers reviewed Pull Requests for human approval.

## Language

**Orchestrator**:
The central component that polls the Ticket Tracker, selects which Provider and Worker Node to use, enforces quotas and cooldowns, and manages the Run lifecycle.
_Avoid_: dispatcher, scheduler, control plane

**Ticket Tracker**:
The system where tickets, specs, triage labels, and status comments live (GitHub Issues).
_Avoid_: issue tracker, ticket manager, board

**Git Host**:
The system where branches, Pull Requests, and code reviews live (GitHub).
_Avoid_: code host, forge, repo

**Project**:
A single `owner/repo` registered with the Orchestrator as a unit of polling, Runner configuration, and operational control across its Ticket Tracker and Git Host.
_Avoid_: repo, repository, workspace

**Task**:
A recurring kind of work performed by the Orchestrator, such as `explore`, `implement`, `review`, or `rework`.
_Avoid_: job, workflow, action

**Trigger**:
The event or condition that starts a Run, such as a triage label applied in the Ticket Tracker, a newly opened PR, or the completion of another Run.

**Run**:
A single execution of a Task inside a disposable Runner, from start to finish, with no local state persisted across executions.
_Avoid_: session

**Runner**:
The ephemeral, isolated environment where a Run executes against a single isolated copy of the source code.
_Avoid_: sandbox, execution container

**Worker Node**:
A physical or virtual machine (such as the Proxmox LXC or an external Linux workstation) that hosts Runners and reports telemetry to the Orchestrator.
_Avoid_: server, host, box, machine

**Provider**:
A configured AI subscription and CLI backend in the pool (Claude, Gemini/Antigravity, Codex, or OpenCode), tracked as a unit of quota, concurrency, and circuit breaking.
_Avoid_: cli, backend, account, subscription

**Provider Auth**:
The persisted OAuth credential state for a Provider stored on a Worker Node and snapshotted into each ephemeral Runner for execution.
_Avoid_: session, login state, token folder

**Quota Snapshot**:
A point-in-time reading of a Provider's remaining subscription allowance across its rate-limit windows (such as 5-hour or weekly buckets) and their reset timestamps, used for observability.
_Avoid_: consumption, usage log, token counter

**Frontier**:
The set of `ready-for-agent` tickets whose blocking dependencies (`blocked_by`) are all closed and that have no active Run.

**Agent Brief**:
The structured contract posted in the issue or triage comment describing current behavior, desired behavior, key interfaces, acceptance criteria, and out-of-scope boundaries.
