"""Coverage pass: full-text fetch with a size cap, bounded retries, tests kept out of the graph."""

import asyncio
import base64
import json
import logging

import httpx
import pytest

from app.agent.composer_prompt import format_review_markdown
from app.agent.tools.setup import build_tool_registry
from app.config import settings
from app.services import github_client as ghc
from app.services.blast_radius import trace, untested_and_unknown
from app.services.coverage import compute_coverage
from app.services.github_client import FileSkipped, GitHubClient
from app.services.source_fetch import fetch_files

ORDERS = "def create_order(x):\n    return send(x)\n\n\ndef send(x):\n    return x\n"
USERS = "def get_user(x):\n    return x\n"
CLIENT_TS = """
const create_order = ((i: number) => i) as (i: number) => number;
export function createOrder(i: number): number {
  return create_order(i);
}
"""
TEST_PY = "from src.orders import create_order\n\n\ndef test_create_order():\n    create_order(1)\n"
TEST_TS = 'import { createOrder } from "../src/client/apiClient";\n\nfunction check() {\n  createOrder(1);\n}\n'


def _content(text: str, size: int | None = None) -> dict:
    raw = text.encode()
    return {
        "type": "file",
        "encoding": "base64",
        "size": size if size is not None else len(raw),
        "content": base64.b64encode(raw).decode(),
    }


def _gh(handler) -> GitHubClient:
    gh = GitHubClient(token="", owner="o", repo="r")
    gh._client = httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(handler))
    return gh


# ---- fetch_source -------------------------------------------------------------------------------------------


async def test_fetch_source_returns_the_whole_long_file():
    big = "\n".join(f"line{i}" for i in range(377)) + "\n"
    gh = _gh(lambda req: httpx.Response(200, json=_content(big)))
    assert await gh.fetch_source("o", "r", "tests/test_auth.py", "sha", 200_000) == big


async def test_get_file_content_still_truncates_for_other_callers():
    big = "\n".join(f"line{i}" for i in range(377)) + "\n"
    gh = _gh(lambda req: httpx.Response(200, json=_content(big)))
    assert len((await gh.get_file_content("o", "r", "x.py", "sha")).splitlines()) == 20


async def test_fetch_source_skips_over_the_cap_naming_the_file():
    gh = _gh(lambda req: httpx.Response(200, json=_content("x", size=500_000)))
    with pytest.raises(FileSkipped) as err:
        await gh.fetch_source("o", "r", "src/huge.py", "sha", 200_000)
    assert "src/huge.py" in str(err.value) and "200000" in str(err.value)


@pytest.mark.parametrize("status", [403, 429])
async def test_fetch_source_retries_then_succeeds(monkeypatch, status):
    sleeps: list[float] = []

    async def fake_sleep(d):
        sleeps.append(d)

    monkeypatch.setattr(ghc, "_sleep", fake_sleep)
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        return httpx.Response(status) if calls["n"] < 3 else httpx.Response(200, json=_content("ok"))

    assert await _gh(handler).fetch_source("o", "r", "a.py", "sha", 1000) == "ok"
    assert calls["n"] == 3 and sleeps == [0.5, 1.0]


async def test_fetch_source_honours_retry_after_and_gives_up(monkeypatch):
    sleeps: list[float] = []

    async def fake_sleep(d):
        sleeps.append(d)

    monkeypatch.setattr(ghc, "_sleep", fake_sleep)
    gh = _gh(lambda req: httpx.Response(429, headers={"retry-after": "2"}))
    with pytest.raises(httpx.HTTPStatusError):
        await gh.fetch_source("o", "r", "a.py", "sha", 1000)
    assert sleeps == [2.0, 2.0, 2.0]


async def test_fetch_source_does_not_retry_404():
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        return httpx.Response(404)

    with pytest.raises(httpx.HTTPStatusError):
        await _gh(handler).fetch_source("o", "r", "a.py", "sha", 1000)
    assert calls["n"] == 1


# ---- fetch_files --------------------------------------------------------------------------------------------


class FakeGH:
    def __init__(self, files, fail=()):
        self.files, self.fail, self.now, self.peak, self.calls = files, set(fail), 0, 0, []

    async def fetch_source(self, owner, repo, path, ref, max_bytes):
        self.calls.append(path)
        self.now += 1
        self.peak = max(self.peak, self.now)
        await asyncio.sleep(0.01)
        self.now -= 1
        if path in self.fail:
            raise FileSkipped(path, "too big") if path.endswith("big.py") else RuntimeError("boom")
        return self.files[path]


async def test_fetch_files_is_bounded_and_memoised(monkeypatch):
    monkeypatch.setattr(settings, "GRAPH_FETCH_CONCURRENCY", 5)
    paths = [f"src/f{i}.py" for i in range(20)]
    gh = FakeGH({p: "x = 1\n" for p in paths})
    memo: dict[str, str] = {}
    files, failed = await fetch_files(gh, "o", "r", "sha", paths, memo)
    assert len(files) == 20 and not failed and 1 < gh.peak <= 5
    await fetch_files(gh, "o", "r", "sha", paths, memo)
    assert len(gh.calls) == 20  # the second pass reads from the memo


async def test_fetch_files_reports_and_logs_every_skip(caplog):
    gh = FakeGH({"src/a.py": "x=1\n", "src/big.py": "", "src/b.py": ""}, fail={"src/big.py", "src/b.py"})
    with caplog.at_level(logging.WARNING):
        files, failed = await fetch_files(gh, "o", "r", "sha", ["src/a.py", "src/big.py", "src/b.py"])
    assert list(files) == ["src/a.py"]
    assert set(failed) == {"src/big.py", "src/b.py"}
    assert "src/big.py" in caplog.text and "src/b.py" in caplog.text


# ---- compute_coverage ---------------------------------------------------------------------------------------


def test_coverage_direct_and_chain():
    cov = compute_coverage({"src/orders.py": ORDERS, "tests/test_orders.py": TEST_PY})
    assert cov["complete"] and cov["unknown_reason"] == []
    assert "src.orders.create_order" in cov["covered"]
    assert "src.orders.send" in cov["covered"]  # through the call chain
    assert all(not c.startswith("tests.") for c in cov["covered"])


def test_coverage_leaves_untouched_symbols_out():
    cov = compute_coverage({"src/orders.py": ORDERS, "src/users.py": USERS, "tests/test_orders.py": TEST_PY})
    assert "src.users.get_user" not in cov["covered"] and cov["complete"]


def test_typescript_test_file_makes_create_order_tested():
    files = {"src/client/apiClient.ts": CLIENT_TS, "tests/client.test.ts": TEST_TS}
    cov = compute_coverage(files)
    assert cov["complete"], cov
    assert "client.apiClient.createOrder" in cov["covered"]


def test_unparseable_test_file_makes_coverage_incomplete():
    files = {"src/orders.py": ORDERS, "tests/test_bad.py": "def test_x(:\n    pass\n"}
    cov = compute_coverage(files)
    assert not cov["complete"]
    assert cov["unknown_reason"] == ["tests/test_bad.py: test file did not parse"]


def test_failed_fetch_makes_coverage_incomplete():
    cov = compute_coverage({"src/orders.py": ORDERS}, {"tests/test_auth.py": "too big"})
    assert not cov["complete"] and "tests/test_auth.py" in cov["unknown_reason"][0]


# ---- trace + comment ----------------------------------------------------------------------------------------


def _graph():
    ids = ["src.a.target", "src.b.tested", "src.c.bare"]
    return {
        "nodes": [{"id": i, "file": f"src/{i.split('.')[1]}.py", "type": "function", "line": 1} for i in ids],
        "edges": [
            {"from": "src.b.tested", "to": "src.a.target", "type": "calls"},
            {"from": "src.c.bare", "to": "src.a.target", "type": "calls"},
        ],
    }


def _md(blast):
    return format_review_markdown({"blast_radius": blast, "intent_alignment": {}}, {"severity": "LOW"})


def test_complete_coverage_lists_only_real_gaps():
    r = trace(["src.a.target"], _graph(), coverage={"covered": ["src.b.tested"], "complete": True})
    assert r["untested_impacted"] == ["src.c.bare"] and r["coverage_unknown"] == []
    md = _md(r)
    assert "- Untested, of those impacted: src.c.bare" in md
    assert "coverage unknown" not in md.lower()


def test_incomplete_coverage_never_lists_symbols_as_untested():
    cov = {"covered": ["src.b.tested"], "complete": False, "unknown_reason": ["tests/test_auth.py: x"]}
    r = trace(["src.a.target"], _graph(), coverage=cov)
    assert r["untested_impacted"] == [] and r["coverage_unknown"] == ["src.c.bare"]
    md = _md(r)
    assert "- Untested, of those impacted: none confirmed" in md
    assert "- Test coverage unknown for: src.c.bare" in md
    assert "Untested, of those impacted: src.c.bare" not in md


def test_missing_coverage_means_unknown_for_every_impacted_symbol():
    r = trace(["src.a.target"], _graph())
    assert r["untested_impacted"] == []
    assert sorted(r["coverage_unknown"]) == ["src.b.tested", "src.c.bare"]
    assert "Test coverage unknown for: src.b.tested, src.c.bare" in _md(r)


def test_coverage_does_not_change_impacted_lists():
    a = trace(["src.a.target"], _graph(), coverage={"covered": ["src.b.tested", "src.c.bare"], "complete": True})
    b = trace(["src.a.target"], _graph(), coverage={"covered": [], "complete": False})
    assert a["depth_1_impacted"] == b["depth_1_impacted"]
    assert a["impacted"] == b["impacted"]
    assert not any(n.startswith("tests.") for n in a["depth_1_impacted"])


def test_hardcoded_demo_names_no_longer_imply_tested():
    g = {
        "nodes": [
            {"id": "src.auth.f", "file": "src/auth.py", "type": "function", "line": 1},
            {"id": "src.users.g", "file": "src/users.py", "type": "function", "line": 1},
        ],
        "edges": [{"from": "src.users.g", "to": "src.auth.f", "type": "calls"}],
    }
    r = trace(["src.auth.f"], g, coverage={"covered": [], "complete": True})
    assert r["untested_impacted"] == ["src.users.g"]


def test_untested_and_unknown_are_limited_to_callers():
    g = {
        "nodes": [{"id": i, "file": "src/m.py", "type": "function", "line": 1} for i in ("src.m.new", "src.m.callee")],
        "edges": [{"from": "src.m.new", "to": "src.m.callee", "type": "calls"}],
    }
    blast = trace(["src.m.new"], g, added=["src.m.new"], coverage={"covered": [], "complete": True})
    assert blast["untested_impacted"] == ["src.m.callee"]  # the callee hop is still tracked for risk
    assert untested_and_unknown(blast) == ([], [])  # but the comment lists callers only


# ---- tools --------------------------------------------------------------------------------------------------


class ToolGH:
    def __init__(self, files, tree_error=False):
        self.files, self.tree_error = files, tree_error
        self.owner = self.repo = None
        self.tree_calls = 0

    async def get_file_tree(self, owner, repo, ref, path_filter=""):
        self.tree_calls += 1
        if self.tree_error:
            raise RuntimeError("tree down")
        return [p for p in self.files if p.startswith(path_filter)]

    async def fetch_source(self, owner, repo, path, ref, max_bytes):
        return self.files[path]


@pytest.fixture
def memcache(monkeypatch):
    store: dict[str, dict] = {}

    async def get(key):
        return store.get(key)

    async def put(key, value, expires_at=None):
        store[key] = value

    from app.services import cache

    monkeypatch.setattr(cache, "cache_get", get)
    monkeypatch.setattr(cache, "cache_set", put)
    return store


FILES = {"src/orders.py": ORDERS, "tests/test_orders.py": TEST_PY, "tests/test_bad.py": "def t(:\n"}
GOOD = {k: v for k, v in FILES.items() if k != "tests/test_bad.py"}


async def test_depgraph_excludes_tests_and_coverage_uses_its_own_cache_key(memcache):
    gh = ToolGH(FILES)
    reg = build_tool_registry("o", "r", gh=gh)
    graph = await reg.execute("build_dependency_graph", ref="sha", path_filter="src/")
    assert {n["file"] for n in graph["nodes"]} == {"src/orders.py"}
    assert "depgraph:o/r:sha:src/" in memcache
    cov = await reg.execute("build_coverage", ref="sha")
    assert not cov["complete"]  # tests/test_bad.py does not parse
    assert "coverage:o/r:sha" not in memcache  # incomplete coverage is not cached
    assert gh.tree_calls == 1  # one tree call shared by both passes


async def test_complete_coverage_is_cached_per_sha(memcache):
    gh = ToolGH(dict(GOOD))
    reg = build_tool_registry("o", "r", gh=gh)
    cov = await reg.execute("build_coverage", ref="sha")
    assert cov["complete"] and "src.orders.create_order" in cov["covered"]
    assert memcache["coverage:o/r:sha"] == cov
    gh.files = {}  # a cached result needs no fetch
    assert (await build_tool_registry("o", "r", gh=gh).execute("build_coverage", ref="sha")) == cov


async def test_tests_fetch_failure_yields_unknown_not_untested(memcache):
    reg = build_tool_registry("o", "r", gh=ToolGH(FILES, tree_error=True))
    cov = await reg.execute("build_coverage", ref="sha")
    assert cov["complete"] is False and cov["covered"] == []
    graph = {
        "nodes": [
            {"id": "src.orders.send", "file": "src/orders.py", "type": "function", "line": 1},
            {"id": "src.orders.create_order", "file": "src/orders.py", "type": "function", "line": 1},
        ],
        "edges": [{"from": "src.orders.create_order", "to": "src.orders.send", "type": "calls"}],
    }
    r = trace(["src.orders.send"], graph, coverage=cov)
    assert r["untested_impacted"] == [] and r["coverage_unknown"] == ["src.orders.create_order"]


async def test_one_file_over_cap_is_skipped_and_flagged(memcache):
    class CapGH(ToolGH):
        async def fetch_source(self, owner, repo, path, ref, max_bytes):
            if path == "tests/test_orders.py":
                raise FileSkipped(path, "too large")
            return self.files[path]

    reg = build_tool_registry("o", "r", gh=CapGH(dict(GOOD)))
    cov = await reg.execute("build_coverage", ref="sha")
    assert not cov["complete"] and "tests/test_orders.py: too large" in cov["unknown_reason"]


# ---- same count everywhere ----------------------------------------------------------------------------------


async def test_comment_orchestrator_and_stored_count_agree():
    from app.agent.orchestrator import AgentOrchestrator
    from app.services.task_manager import get_tasks

    blast = trace(["src.a.target"], _graph(), coverage={"covered": ["src.b.tested"], "complete": True})
    diagnosis = {"blast_radius": blast, "intent_alignment": {}, "changed_files": []}
    assert "- Impacted: 2 downstream dependents" in _md(blast)

    seen = {}

    class Jev:
        async def evaluate(self, state, questions):
            seen.update(state)
            raise RuntimeError("stop")

    orch = AgentOrchestrator()
    orch.jev = Jev()
    with pytest.raises(RuntimeError):
        await orch._run_jev_triage("t", diagnosis)
    assert seen["blast_radius"]["impacted_count"] == 2
    assert seen["blast_radius"]["untested_count"] == 1

    row = {
        "id": "1", "pr_number": 1, "severity": "LOW", "status": "x", "suggested_fix": "", "affected_files": "[]",
        "composer_prompt": "", "blast_radius_json": json.dumps(blast), "diagnosis_json": "{}", "created_at": "",
    }

    class Cur:
        async def fetchall(self):
            return [row]

    class DB:
        async def execute(self, *a, **k):
            return Cur()

    (task,) = await get_tasks(DB(), "o/r", ["x"])
    assert task["blast_radius_summary"].startswith("2 downstream dependents")
