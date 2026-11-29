"""Parse unified diffs (BUILD-SEQUENCE Phase 1.2)."""

from __future__ import annotations

import re

_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_DEF_RE = re.compile(r"^\+\s*(?:async\s+)?(?:def|class)\s+(\w+)")
_ANY_DEF = re.compile(r"^(\s*)(?:async\s+)?(?:def|class)\s+(\w+)")


def _indent(text: str) -> int:
    return len(text) - len(text.lstrip(" \t"))


def _body_edited_defs(hunk: dict) -> list[str]:
    """Names of functions whose body lines changed in this hunk, even when the def line did not.

    Tracks the enclosing def from the hunk header and the context lines. A changed line indented deeper
    than that def marks it. Any other line at or above the def's indent ends the scope.
    """
    cur: tuple[str, int] | None = None
    header = _ANY_DEF.match(hunk.get("section") or "")
    if header:
        cur = (header.group(2), _indent(header.group(1)))
    found: list[str] = []
    for line in hunk.get("content", "").splitlines():
        if not line or line[0] not in " +-":
            continue
        kind, text = line[0], line[1:]
        if not text.strip():
            continue
        match = _ANY_DEF.match(text)
        if match and kind != "-":
            cur = (match.group(2), _indent(match.group(1)))
            continue
        if cur is None:
            continue
        if _indent(text) > cur[1]:
            if kind != " " and cur[0] not in found:
                found.append(cur[0])
        elif kind != "-":
            cur = None
    return found


def parse_diff(diff_text: str) -> dict:
    files: list[dict] = []
    current: dict | None = None
    hunk: dict | None = None
    adds = dels = 0

    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            if current:
                files.append(current)
            parts = line.split(" b/", 1)
            path = parts[1] if len(parts) == 2 else line.split()[-1]
            current = {"path": path, "status": "modified", "hunks": []}
            hunk = None
            continue
        if line.startswith("new file"):
            if current:
                current["status"] = "added"
            continue
        if line.startswith("deleted file"):
            if current:
                current["status"] = "deleted"
            continue
        if line.startswith("+++ "):
            path = line[4:].strip()
            if path.startswith("b/"):
                path = path[2:]
            if current and path != "/dev/null":
                current["path"] = path
            continue
        m = _HUNK.match(line)
        if m and current is not None:
            start = int(m.group(2))
            hunk = {"start_line": start, "end_line": start, "content": "", "section": line[m.end():].strip("\n")[1:]}
            current["hunks"].append(hunk)
            continue
        if hunk is not None:
            hunk["content"] += line + "\n"
            if line.startswith("+") and not line.startswith("+++"):
                hunk["end_line"] += 1
                adds += 1
            elif line.startswith("-") and not line.startswith("---"):
                dels += 1
            elif not line.startswith("\\"):
                hunk["end_line"] += 1

    if current:
        files.append(current)

    return {
        "files": files,
        "summary": f"{len(files)} files changed, +{adds} -{dels}",
    }


def extract_changed_identifiers(diff_data, dep_graph: dict | None = None) -> list[str]:
    """Accept parsed dict or raw unified diff string."""
    if isinstance(diff_data, str):
        return _ids_from_raw(diff_data)
    changed: list[str] = []
    seen: set[str] = set()
    for f in diff_data.get("files", []):
        path = f.get("path", "")
        if not path.endswith(".py"):
            continue
        mod = _module_from_path(path)
        for hunk in f.get("hunks", []):
            for line in hunk.get("content", "").splitlines():
                m = _DEF_RE.match(line)
                if not m:
                    continue
                qid = f"{mod}.{m.group(1)}"
                if qid not in seen:
                    seen.add(qid)
                    changed.append(qid)
            for name in _body_edited_defs(hunk):
                qid = f"{mod}.{name}"
                if qid not in seen:
                    seen.add(qid)
                    changed.append(qid)
        if dep_graph:
            # optional: map hunk lines to graph nodes
            for node in dep_graph.get("nodes", []):
                if node.get("file") != path:
                    continue
                line = node.get("line", 0)
                for hunk in f.get("hunks", []):
                    if hunk["start_line"] <= line <= hunk.get("end_line", line):
                        nid = node["id"]
                        if nid not in seen:
                            seen.add(nid)
                            changed.append(nid)
    return changed


_DEL_DEF_RE = re.compile(r"^-\s*(?:async\s+)?(?:def|class)\s+(\w+)")


def extract_added_identifiers(diff_data) -> list[str]:
    """Definitions that are new in the diff. A def line added with no removed def of the same name is new.

    A signature edit shows as a removed and an added def line for one name, so it counts as edited, not new.
    """
    parsed = parse_diff(diff_data) if isinstance(diff_data, str) else diff_data
    added: list[str] = []
    for f in parsed.get("files", []):
        path = f.get("path", "")
        if not path.endswith(".py"):
            continue
        mod = _module_from_path(path)
        plus: list[str] = []
        minus: set[str] = set()
        for hunk in f.get("hunks", []):
            for line in hunk.get("content", "").splitlines():
                m = _DEF_RE.match(line)
                if m:
                    plus.append(m.group(1))
                m = _DEL_DEF_RE.match(line)
                if m:
                    minus.add(m.group(1))
        for name in plus:
            qid = f"{mod}.{name}"
            if name not in minus and qid not in added:
                added.append(qid)
    return added


def _ids_from_raw(diff: str) -> list[str]:
    return extract_changed_identifiers(parse_diff(diff))


def extract_changed_files(diff: str) -> list[str]:
    return [f["path"] for f in parse_diff(diff)["files"]]


def is_code_file(path: str) -> bool:
    return path.endswith(".py") and "__pycache__" not in path and not path.startswith("test")


def is_test_file(path: str) -> bool:
    name = path.replace("\\", "/").split("/")[-1]
    return path.endswith(".py") and ("test_" in name or name.startswith("test"))


def is_trivial_diff(diff: str) -> bool:
    files = extract_changed_files(diff)
    if not files:
        return True
    return all(not f.endswith(".py") for f in files)


def _module_from_path(path: str) -> str:
    # BUILD-SEQUENCE: src/auth.py → auth ; keep src.auth for our existing graph ids
    p = path.replace("\\", "/").removesuffix(".py")
    return p.replace("/", ".")
