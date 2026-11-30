"""What counts as a concrete finding, and the fix prompt built from those findings only.

A concrete finding is one of: a missing requirement, scope creep, a failed or missing-test finding (an impacted
caller with no test), a security finding, or a failed check. A review with none of these has nothing to fix, so no
fix may be offered or launched for it.
"""

from __future__ import annotations

import json

from app.services.blast_radius import untested_and_unknown

NO_FINDINGS_REFUSAL = "No concrete findings on this PR, so there is nothing to fix."


def _as_dict(value) -> dict:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return {}
    return value if isinstance(value, dict) else {}


def _texts(items) -> list[str]:
    out = []
    for item in items or []:
        text = item if isinstance(item, str) else (item or {}).get("name") or (item or {}).get("summary") or ""
        text = str(text).strip()
        if text:
            out.append(text)
    return out


def concrete_findings(diagnosis, triage=None) -> list[dict]:
    """Findings as {kind, text, file}, in the order they should be fixed. Empty means a clean review."""
    diag = _as_dict(diagnosis)
    tri = _as_dict(triage)
    intent = {**(diag.get("intent_alignment") or {}), **{k: v for k, v in (tri.get("intent_alignment") or {}).items() if v}}
    files = [str(f) for f in diag.get("changed_files") or []]
    found: list[dict] = []
    for req in _texts(intent.get("missing")):
        found.append({"kind": "missing_requirement", "text": req, "file": ""})
    for item in _texts(intent.get("scope_creep")):
        found.append({"kind": "scope_creep", "text": item, "file": item if item in files else ""})
    untested, _unknown = untested_and_unknown(diag.get("blast_radius") or {})
    for name in untested:
        found.append({"kind": "missing_test", "text": name, "file": ""})
    for text in _texts(diag.get("test_findings")):
        found.append({"kind": "missing_test", "text": text, "file": ""})
    for text in _texts(diag.get("security_findings")):
        found.append({"kind": "security", "text": text, "file": ""})
    for text in _texts(diag.get("failed_checks")):
        found.append({"kind": "failed_check", "text": text, "file": ""})
    return found


def has_concrete_findings(diagnosis, triage=None) -> bool:
    return bool(concrete_findings(diagnosis, triage))


_HEADINGS = {
    "missing_requirement": "Missing requirements (implement each one)",
    "scope_creep": "Scope creep (revert unless the issue requires it)",
    "missing_test": "Impacted code with no test",
    "security": "Security findings (fix each one)",
    "failed_check": "Failed checks (make each pass)",
}


def _line(finding: dict) -> str:
    where = f" (in `{finding['file']}`)" if finding["file"] else ""
    if finding["kind"] == "missing_test":
        return f"- Add tests for {finding['text']}{where}"
    return f"- {finding['text']}{where}"


def _changed_names(diag: dict) -> str:
    """The changed functions, or the changed files when no function was identified."""
    names = [str(i) for i in diag.get("changed_identifiers") or [] if str(i).strip()]
    if not names:
        names = [str(f) for f in diag.get("changed_files") or [] if str(f).strip()]
    return ", ".join(names) or "the code changed in this PR"


def build_findings_prompt(diagnosis, triage=None) -> str:
    """A fix prompt made only from the findings. Empty string when there are none, never generic text."""
    found = concrete_findings(diagnosis, triage)
    if not found:
        return ""
    diag = _as_dict(diagnosis)
    files = ", ".join(str(f) for f in diag.get("changed_files") or []) or "the files changed in this PR"
    lines = [f"Fix only the findings below in this PR. Files in the PR: {files}.", ""]
    for kind, heading in _HEADINGS.items():
        group = [f for f in found if f["kind"] == kind]
        if not group:
            continue
        lines.append(f"## {heading}")
        lines.extend(_line(f) for f in group)
        lines.append("")
    lines.append("Constraints: change nothing else, don't break existing tests, match code style.")
    if all(f["kind"] == "missing_test" for f in found):
        lines.append(f"Only add or edit test files. Do not change the implementation of {_changed_names(diag)}.")
    return "\n".join(lines)
