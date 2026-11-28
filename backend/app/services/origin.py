"""TreeFleet origin detection and PR-body spec parsing. One place, used everywhere."""

from __future__ import annotations

import re

COMMENT_MARKER = "<!-- pr-sentinel -->"
TREEFLEET_BRANCH_PREFIX = "tf/"
TREEFLEET_BODY_MARKER = "<!-- treefleet:"

_FENCE = re.compile(r"```.*?```|~~~.*?~~~", re.DOTALL)
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_INLINE_CODE = re.compile(r"`[^`\n]*`")
_HEADING = re.compile(r"^#{2,3}\s+(.+?)\s*#*\s*$")


def is_treefleet_pr(head_ref: str | None, body: str | None) -> bool:
    return (head_ref or "").startswith(TREEFLEET_BRANCH_PREFIX) or TREEFLEET_BODY_MARKER in (body or "")


def with_marker(body: str) -> str:
    """Every comment Sentinel posts starts with the marker line."""
    text = body or ""
    if text.startswith(COMMENT_MARKER):
        return text
    return f"{COMMENT_MARKER}\n{text}"


def strip_noise(body: str | None) -> str:
    """Drop code blocks and HTML comments so a stray #12 in them is never read as an issue."""
    text = _FENCE.sub("", body or "")
    text = _HTML_COMMENT.sub("", text)
    return _INLINE_CODE.sub("", text)


def has_acceptance_section(body: str | None) -> bool:
    return bool(parse_sections(body).get("acceptance_present"))


def parse_sections(body: str | None) -> dict:
    """Read ## Goal, ## Plan, ## Acceptance criteria. Fences and comments are ignored."""
    text = _HTML_COMMENT.sub("", _FENCE.sub(lambda m: "", body or ""))
    sections: dict[str, list[str]] = {}
    current = None
    for line in text.splitlines():
        m = _HEADING.match(line.strip())
        if m:
            name = m.group(1).strip().lower()
            if name == "goal":
                current = "goal"
            elif name == "plan":
                current = "plan"
            elif name.startswith("acceptance criteria"):
                current = "acceptance"
            else:
                current = None
            if current:
                sections.setdefault(current, [])
            continue
        if current:
            sections[current].append(line)
    goal = "\n".join(sections.get("goal", [])).strip()
    plan = "\n".join(sections.get("plan", [])).strip()
    acc_text = "\n".join(sections.get("acceptance", [])).strip()
    acceptance = [
        ln.strip()[2:].strip()
        for ln in acc_text.splitlines()
        if ln.strip().startswith("- ") and ln.strip()[2:].strip()
    ]
    return {
        "goal": goal,
        "plan": plan,
        "acceptance_text": acc_text,
        "acceptance": acceptance,
        "acceptance_present": "acceptance" in sections,
        "any": bool(sections),
    }


def pseudo_issue(body: str | None) -> dict | None:
    """Spec carried by the PR itself. None when the body has no recognised section."""
    parsed = parse_sections(body)
    if not parsed["any"]:
        return None
    goal = parsed["goal"]
    title = next((ln.strip() for ln in goal.splitlines() if ln.strip()), "") or "PR goal"
    parts = []
    if goal:
        parts.append(f"Goal:\n{goal}")
    if parsed["plan"]:
        parts.append(f"Plan:\n{parsed['plan']}")
    if parsed["acceptance_text"]:
        parts.append(f"Acceptance criteria:\n{parsed['acceptance_text']}")
    return {
        "number": None,
        "title": title,
        "body": "\n\n".join(parts)[:4000],
        "labels": [],
        "state": None,
        "acceptance": parsed["acceptance"],
    }
