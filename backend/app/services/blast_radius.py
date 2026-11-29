"""BFS blast-radius tracer (BUILD-SEQUENCE Phase 1.4)."""

from __future__ import annotations

from collections import defaultdict, deque


def trace(
    changed_identifiers: list[str],
    dep_graph: dict,
    added: list[str] | set[str] | None = None,
    coverage: dict | None = None,
) -> dict:
    """BFS reverse dependents of changed identifiers.

    `added` lists identifiers whose definition is new in the diff. Only those have their callees counted as
    the first hop. An edited existing function never does, with or without callers: what it calls did not change.

    `coverage` is the result of the separate coverage pass ({"covered": [...], "complete": bool}). A symbol in
    `covered` is tested. Outside it, the symbol is untested only when coverage is complete. With no coverage,
    or an incomplete one, its test status is unknown and it is listed in `coverage_unknown`, never as untested.
    """
    added_ids = set(added or ())
    nodes = {n["id"]: n for n in dep_graph.get("nodes", [])}
    reverse: dict[str, list[str]] = defaultdict(list)
    forward: dict[str, list[str]] = defaultdict(list)
    for e in dep_graph.get("edges", []):
        src = e.get("from") or e.get("source")
        tgt = e.get("to") or e.get("target")
        if src and tgt:
            reverse[tgt].append(src)
            forward[src].append(tgt)

    seeds = []
    new_seeds: set[str] = set()
    for cid in changed_identifiers:
        if cid in nodes:
            seeds.append(cid)
            if cid in added_ids:
                new_seeds.add(cid)
        else:
            # A dotted id names its module, so it may match only that module's symbol (src.orders.f for
            # orders.f). It never falls back to a same-named function elsewhere, e.g. a test-file helper.
            # Only a bare name with no module is matched by name alone.
            for nid in nodes:
                if nid == cid or nid.endswith("." + cid):
                    seeds.append(nid)
                    if cid in added_ids or nid in added_ids:
                        new_seeds.add(nid)
                    break

    depth_of: dict[str, int] = {}
    q: deque[tuple[str, int]] = deque()
    for s in seeds:
        depth_of[s] = 0
        q.append((s, 0))

    while q:
        node, d = q.popleft()
        for caller in reverse.get(node, []):
            if caller not in depth_of:
                depth_of[caller] = d + 1
                q.append((caller, d + 1))

    # A function added in this diff has no callers yet, so its callees are the first hop. An edited existing
    # function never gets this: its callees are unchanged, so they are not downstream of the change.
    callee_hops: set[str] = set()
    for s in list(seeds):
        if s not in new_seeds:
            continue
        for callee in forward.get(s, []):
            if callee not in depth_of:
                depth_of[callee] = 1
                callee_hops.add(callee)

    directly = [n for n, d in depth_of.items() if d == 0]
    depth_1 = [n for n, d in depth_of.items() if d == 1]
    depth_2 = [n for n, d in depth_of.items() if d == 2]
    depth_3 = [n for n, d in depth_of.items() if d >= 3]

    covered = set((coverage or {}).get("covered") or [])
    complete = bool((coverage or {}).get("complete"))
    impacted_details = []
    untested = []
    unknown = []
    for n, d in depth_of.items():
        if d == 0:
            continue
        path = nodes.get(n, {}).get("file", "")
        has_test = True if n in covered else (False if complete else None)
        impacted_details.append(
            {
                "name": n,
                "depth": d,
                "file": path,
                "has_test": has_test,
                "via": "callee" if n in callee_hops else "caller",
            }
        )
        if has_test is False:
            untested.append(n)
        elif has_test is None:
            unknown.append(n)

    total = max(len(nodes), 1)
    num_impacted = len([d for d in depth_of.values() if d > 0])
    depth_weight = (
        len(depth_1) * 1.0 + len(depth_2) * 0.7 + len(depth_3) * 0.4
    ) or 1.0
    # normalize depth_weight a bit so score stays in range
    depth_weight = min(3.0, 1.0 + depth_weight / max(num_impacted, 1))
    untested_penalty = 1.0 + 0.1 * len(untested)
    risk = min(1.0, (num_impacted / total) * depth_weight * untested_penalty)
    if any("auth" in (nodes.get(n, {}).get("file") or "") for n in directly):
        risk = max(risk, 0.5)

    return {
        "directly_changed": directly,
        "depth_1_impacted": depth_1,
        "depth_2_impacted": depth_2,
        "depth_3_impacted": depth_3,
        "highest_risk_path": _highest_path(
            seeds, reverse, depth_of, {s: forward.get(s, []) for s in new_seeds}
        ),
        "risk_score": round(risk, 2),
        "untested_impacted": untested,
        "untested": untested,
        "coverage_unknown": unknown,
        "coverage_complete": complete,
        "coverage_unknown_reason": list((coverage or {}).get("unknown_reason") or []),
        "impacted": [
            {"name": i["name"], "depth": i["depth"], "path": i["file"]}
            for i in impacted_details
        ],
        "impacted_details": impacted_details,
    }


def impacted_callers(blast: dict) -> list[dict]:
    """The one list the review comment counts and names from: callers of the change, nearest first.

    Sorted by depth, then name. Callees of a newly added function are left out, since a new function has
    no dependents yet. Falls back to the depth lists for a result that carries no impacted_details.
    """
    details = blast.get("impacted_details")
    if details is None:
        details = [
            {"name": n, "depth": d, "via": "caller"}
            for d, key in ((1, "depth_1_impacted"), (2, "depth_2_impacted"), (3, "depth_3_impacted"))
            for n in blast.get(key) or []
        ]
    callers = [i for i in details if i.get("via", "caller") == "caller"]
    return sorted(callers, key=lambda i: (i.get("depth", 9), i.get("name", "")))


def untested_and_unknown(blast: dict) -> tuple[list[str], list[str]]:
    """Untested and coverage-unknown names, limited to the impacted callers the comment counts."""
    callers = [c["name"] for c in impacted_callers(blast)]
    untested = set(blast.get("untested_impacted") or [])
    unknown = set(blast.get("coverage_unknown") or [])
    return [n for n in callers if n in untested], [n for n in callers if n in unknown]


def trace_blast_radius(
    changed_identifiers: list[str], dep_graph: dict, added: list[str] | None = None, coverage: dict | None = None
) -> dict:
    return trace(changed_identifiers, dep_graph, added, coverage)


def _highest_path(seeds: list[str], reverse: dict, depth_of: dict, forward: dict | None = None) -> str:
    if not seeds or not depth_of:
        return seeds[0] if seeds else ""
    deepest = max(depth_of, key=depth_of.get)
    if forward and deepest not in seeds:
        for s in seeds:
            if deepest in forward.get(s, []):
                return f"{s} → {deepest}"
    parent: dict[str, str | None] = {s: None for s in seeds}
    q = deque(seeds)
    while q:
        n = q.popleft()
        for caller in reverse.get(n, []):
            if caller not in parent:
                parent[caller] = n
                q.append(caller)
    chain = []
    cur: str | None = deepest
    while cur is not None:
        chain.append(cur)
        cur = parent.get(cur)
    chain.reverse()
    if len(chain) == 1 and forward:
        callees = [c for c in forward.get(chain[0], []) if c in depth_of]
        if callees:
            chain.append(callees[0])
    return " → ".join(chain) if chain else deepest
