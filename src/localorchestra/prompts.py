"""Prompt templates for headless agent invocations.

Each Task type has a prompt builder that injects repository conventions
(AGENTS.md/CLAUDE.md, GLOSSARY.md, docs/adr/), the Agent Brief, and the
behavioral contracts for /tdd and /pr into a single CLI-agnostic prompt.
"""

from __future__ import annotations

from localorchestra.models import Ticket


def build_implement_prompt(ticket: Ticket, check_commands: list[str] | None = None) -> str:
    """Build the headless prompt for an `implement` Task Run."""
    checks_block = (
        "\n".join(f"- `{cmd}`" for cmd in check_commands)
        if check_commands
        else "- Run the repository's configured test suite, linter, and typechecker."
    )

    return f"""You are an autonomous coding agent implementing a GitHub issue.

## Repository Context (Read First)

Before editing code, read these files if they exist in `/workspace`:
- `AGENTS.md` or `CLAUDE.md` (engineering conventions and skill pointers)
- `GLOSSARY.md` (canonical domain vocabulary — use these exact terms, avoid forbidden synonyms)
- `docs/adr/` (Architectural Decision Records relevant to the area you touch)
- `docs/agents/` (issue tracker and domain rules)

## Issue #{ticket.number}: {ticket.title}

{ticket.body}

## Implementation Contract (/tdd)

1. Explore the codebase to locate the public seams relevant to this issue.
2. Work in vertical red-green slices:
   - Write a failing test at the agreed seam first.
   - Write only enough production code to pass that test.
   - Repeat for each acceptance criterion.
3. Verify every check passes:
{checks_block}
4. Commit your changes on the current branch with a clear commit message referencing `#{ticket.number}`.
   Do NOT attempt to push or call GitHub APIs (the Orchestrator pushes outside this container).

## Output Artifact (/pr)

When finished, write a JSON file to `/run/summary.json` with this exact structure:
{{
  "branch": "<current branch name>",
  "commit_sha": "<HEAD commit sha>",
  "title": "<concise PR title>",
  "body": "## Summary\\n\\n<diagram, call tree, or diff sketch>\\n\\n## Evidence\\n\\n- **Before:** <failing check/output>\\n  **After:** <passing check/output>\\n\\n## Merge Danger\\n\\n**Door:** <one-way or two-way>\\n\\n**Blast Radius:** <one-word scope>",
  "tests_passed": true,
  "typecheck_passed": true
}}
"""
