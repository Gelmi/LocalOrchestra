"""Prompt templates for headless agent invocations.

Each Task type (`implement`, `review`, `rework`) injects repository conventions
(AGENTS.md/CLAUDE.md, GLOSSARY.md, docs/adr/), the Agent Brief, and the
behavioral contracts for /tdd, /code-review, and /pr into a CLI-agnostic prompt.
"""

from __future__ import annotations

from localorchestra.models import Ticket

_REPO_CONTEXT = """## Repository Context (Read First)

Before editing or reviewing code, read these files if they exist in `/workspace`:
- `AGENTS.md` or `CLAUDE.md` (engineering conventions and skill pointers)
- `GLOSSARY.md` (canonical domain vocabulary — use these exact terms, avoid forbidden synonyms)
- `docs/adr/` (Architectural Decision Records relevant to the area you touch)
- `docs/agents/` (issue tracker and domain rules)"""


def build_implement_prompt(ticket: Ticket, check_commands: list[str] | None = None) -> str:
    """Build the headless prompt for an `implement` Task Run."""
    checks_block = _format_checks(check_commands)

    return f"""You are an autonomous coding agent implementing a GitHub issue.

{_REPO_CONTEXT}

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

{_RUN_SUMMARY_SCHEMA}
"""


def build_review_prompt(ticket: Ticket, base_branch: str = "main") -> str:
    """Build the cold headless prompt for a two-axis `/code-review` Run."""
    return f"""You are an independent cold code reviewer evaluating a Pull Request branch.
Do NOT modify repository files or push branches.

{_REPO_CONTEXT}

## Originating Issue #{ticket.number}: {ticket.title}

{ticket.body}

## Review Contract (/code-review)

Inspect `git diff origin/{base_branch}...HEAD` and `git log origin/{base_branch}..HEAD --oneline` along two separate axes:

1. **Standards axis**:
   - Check every change against documented standards (`AGENTS.md`, `CODING_STANDARDS.md`, `CONTRIBUTING.md`, `GLOSSARY.md`, `docs/adr/`).
   - Check the baseline Fowler code smells (Mysterious Name, Duplicated Code, Feature Envy, Data Clumps, Primitive Obsession, Repeated Switches, Shotgun Surgery, Divergent Change, Speculative Generality, Message Chains, Middle Man, Refused Bequest).
2. **Spec axis**:
   - Missing or partial requirements from Issue #{ticket.number}
   - Unrequested scope creep
   - Broken or wrong behavior against acceptance criteria

Set `"passed": true` ONLY if there are zero hard standard violations and zero spec failures.

## Output Artifact

Write a JSON file to `/run/summary.json` with this exact structure:
{{
  "passed": true,
  "standards": "<concise Standards findings or 'No issues found'>",
  "spec": "<concise Spec findings or 'All acceptance criteria satisfied'>",
  "summary": "<one-line verdict across both axes>"
}}
"""


def build_rework_prompt(
    ticket: Ticket,
    *,
    feedback: str,
    attempt: int,
    check_commands: list[str] | None = None,
) -> str:
    """Build the headless prompt for a `rework` Task Run."""
    checks_block = _format_checks(check_commands)

    return f"""You are an autonomous coding agent fixing findings on an existing Pull Request branch (rework attempt #{attempt}).

{_REPO_CONTEXT}

## Issue #{ticket.number}: {ticket.title}

{ticket.body}

## Feedback to Fix (CI / Automated Review)

{feedback}

## Rework Contract (/tdd)

1. Address ONLY the CI failures or review findings listed above — do not introduce unrelated refactors.
2. Add or update regression tests for any defect fixed.
3. Verify every check passes:
{checks_block}
4. Commit your fixes to the current branch referencing `#{ticket.number}`.
   Do NOT push or call GitHub APIs.

{_RUN_SUMMARY_SCHEMA}
"""


def _format_checks(check_commands: list[str] | None) -> str:
    return (
        "\n".join(f"- `{cmd}`" for cmd in check_commands)
        if check_commands
        else "- Run the repository's configured test suite, linter, and typechecker."
    )


_RUN_SUMMARY_SCHEMA = """## Output Artifact (/pr)

When finished, write a JSON file to `/run/summary.json` with this exact structure:
{{
  "branch": "<current branch name>",
  "commit_sha": "<HEAD commit sha>",
  "title": "<concise PR title>",
  "body": "## Summary\\n\\n<diagram, call tree, or diff sketch>\\n\\n## Evidence\\n\\n- **Before:** <failing check/output>\\n  **After:** <passing check/output>\\n\\n## Merge Danger\\n\\n**Door:** <one-way or two-way>\\n\\n**Blast Radius:** <one-word scope>",
  "tests_passed": true,
  "typecheck_passed": true
}}"""
