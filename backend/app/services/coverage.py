"""Which symbols do tests reach? A separate pass: test code never enters the dependency graph."""

from __future__ import annotations

from collections import deque

from app.services.graph_builder import build_graph, is_supported_source, parses_cleanly

TEST_PREFIXES = ("tests/", "test/")


def is_test_path(path: str) -> bool:
    return path.replace("\\", "/").startswith(TEST_PREFIXES)


def compute_coverage(files: dict[str, str], failed: dict[str, str] | None = None) -> dict:
    """`files` holds the source and test files that were read. `failed` maps a path to why it was not.

    covered: symbol ids reachable by call chain from any test function.
    complete: False when a file was not read or a test file did not parse. A symbol outside `covered` is then
    unknown, not untested.
    """
    failed = dict(failed or {})
    for path, text in files.items():
        if is_test_path(path) and is_supported_source(path) and not parses_cleanly(path, text):
            failed[path] = "test file did not parse"
    graph = build_graph(files)
    test_nodes = {n["id"] for n in graph["nodes"] if is_test_path(n["file"])}
    forward: dict[str, list[str]] = {}
    for e in graph["edges"]:
        forward.setdefault(e["from"], []).append(e["to"])
    seen = set(test_nodes)
    queue = deque(test_nodes)
    while queue:
        for callee in forward.get(queue.popleft(), []):
            if callee not in seen:
                seen.add(callee)
                queue.append(callee)
    return {
        "covered": sorted(seen - test_nodes),
        "complete": not failed,
        "unknown_reason": [f"{p}: {r}" for p, r in sorted(failed.items())],
    }
