"""Template Composer prompt + GitHub review markdown."""

from __future__ import annotations

from app.services.blast_radius import impacted_callers, untested_and_unknown


def generate_composer_prompt(diagnosis: dict, triage: dict) -> str:
    intent = diagnosis.get("intent_alignment") or {}
    issue_ref = ""
    if diagnosis.get("linked_issue"):
        number = diagnosis["linked_issue"].get("number")
        issue_ref = f"## Requirements from issue #{number}\n" if number else "## Requirements from the PR description\n"
        for req in intent.get("missing") or []:
            issue_ref += f"- [ ] {req}\n"

    scope_section = ""
    if intent.get("scope_creep"):
        scope_section = "## Scope creep to address\n"
        for item in intent["scope_creep"]:
            scope_section += f"- {item} — not in the issue, consider reverting\n"

    files_section = "## Affected files (work in this order)\n"
    for f in triage.get("affected_files_priority") or []:
        lines = ", ".join(str(n) for n in f.get("lines", []))
        files_section += f"- `{f['path']}` line {lines}: {f.get('change_type', '')}\n"

    blast_section = ""
    br = diagnosis.get("blast_radius") or {}
    if br.get("risk_score", 0) > 0:
        impacted = len(impacted_callers(br))
        blast_section = f"""## Blast radius warning
This change impacts {impacted} downstream functions.
Highest risk path: {br.get('highest_risk_path', '')}
Ensure tests exist for: {', '.join(br.get('untested_impacted') or []) or 'all covered'}
"""

    return f"""# PR Sentinel fix request

## What needs to be fixed
{triage.get('suggested_fix_approach', '')}

{issue_ref}
{scope_section}
{files_section}
{blast_section}
## Instructions
1. Address each missing requirement listed above
2. Review scope creep items — revert unrelated changes if appropriate
3. Verify that existing tests still pass for impacted functions
4. If no tests exist for impacted code, add basic smoke tests
"""


def truncate_words(text: str, limit: int = 120) -> str:
    """Cut at a word boundary and add an ellipsis. Text within the limit is returned unchanged."""
    text = " ".join(str(text).split())
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    if text[limit - 1] != " " and " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:-") + "…"


def format_review_markdown(diagnosis: dict, triage: dict) -> str:
    severity_emoji = {
        "TRIVIAL": "⚪",
        "LOW": "🟢",
        "MEDIUM": "🟡",
        "HIGH": "🟠",
        "CRITICAL": "🔴",
    }
    e = severity_emoji.get(triage.get("severity", ""), "⚪")
    intent = diagnosis.get("intent_alignment") or {}
    addressed = "\n".join(f"- ✅ {r}" for r in intent.get("addressed") or []) or "- None identified"
    missing = "\n".join(f"- ⚠️ {r}" for r in intent.get("missing") or []) or "- None"
    creep = "\n".join(f"- 🔀 {r}" for r in intent.get("scope_creep") or []) or "- None"
    linked = diagnosis.get("linked_issue") or {}
    if linked.get("number"):
        issue_line = f"Linked issue: #{linked['number']}"
    elif linked.get("title"):
        issue_line = f"PR goal: {truncate_words(linked['title'])}"
    else:
        issue_line = "Linked issue: No issue linked"
    br = diagnosis.get("blast_radius") or {}
    risk = float(br.get("risk_score") or 0)
    callers = impacted_callers(br)
    names = [c["name"] for c in callers]
    top = ", ".join(names[:5]) + (f" (+{len(names) - 5} more)" if len(names) > 5 else "")
    untested, unknown = untested_and_unknown(br)
    if untested:
        untested_text = ", ".join(untested)
    else:
        untested_text = "none confirmed" if unknown else "all covered"
    unknown_line = (
        f"{chr(10)}- Test coverage unknown for: {', '.join(unknown)} (tests could not be fully read)" if unknown else ""
    )

    return f"""## {e} PR Sentinel Review

### Intent alignment
{issue_line}

**Addressed:**
{addressed}

**Missing from PR:**
{missing}

**Scope creep:**
{creep}

### Blast radius
- Changed: {', '.join(br.get('directly_changed') or []) or 'none'}
- Impacted: {len(callers)} downstream dependents (callers){chr(10) + '- Top impacted: ' + top if top else ''}
- Highest-risk path: `{br.get('highest_risk_path') or 'N/A'}`
- Risk score: {risk:.2f}
- Untested, of those impacted: {untested_text}{unknown_line}

### Overall: {triage.get('severity')}
{triage.get('justification', '')}

---
*Reviewed by PR Sentinel*
"""
