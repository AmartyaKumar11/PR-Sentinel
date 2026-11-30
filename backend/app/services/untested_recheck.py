"""Re-check, after a fix, the impacted callers that the review said had no test.

Pure: it reads a freshly built dependency graph and coverage result, and decides each caller's state.
An unknown result is never untested, so it never blocks.
"""

from __future__ import annotations


def recheck_untested(original: list[str], graph: dict | None, coverage: dict | None) -> dict:
    """Sort the originally untested callers into now_covered, removed, still_untested and unknown."""
    graph = graph or {}
    coverage = coverage or {}
    covered = set(coverage.get("covered") or [])
    complete = bool(coverage.get("complete"))
    node_ids = {n.get("id") for n in graph.get("nodes") or []}
    graph_ok = bool(node_ids) and not graph.get("error")
    out: dict[str, list[str]] = {"now_covered": [], "removed": [], "still_untested": [], "unknown": []}
    for name in original:
        if name in covered:
            out["now_covered"].append(name)
        elif not graph_ok or not complete:
            out["unknown"].append(name)
        elif name not in node_ids:
            out["removed"].append(name)
        else:
            out["still_untested"].append(name)
    return {"checked": list(original), **out}


def apply_untested_recheck(verification: dict, recheck: dict) -> dict:
    """Fold the recheck into the verification result. A caller still untested, or removed, keeps it from resolving."""
    resolved = list(verification.get("resolved_items") or [])
    remaining = list(verification.get("remaining_items") or [])
    resolved += [f"Now has a test: {n}" for n in recheck["now_covered"]]
    # A caller that vanished is not a test: it may have been deleted to hide the finding, so a person looks.
    remaining += [f"Caller removed: {n} (review needed)" for n in recheck["removed"]]
    remaining += [f"Still no test: {n}" for n in recheck["still_untested"]]
    return {
        **verification,
        "all_resolved": bool(verification.get("all_resolved"))
        and not recheck["still_untested"]
        and not recheck["removed"],
        "resolved_items": resolved,
        "remaining_items": remaining,
        "untested_recheck": recheck,
    }
