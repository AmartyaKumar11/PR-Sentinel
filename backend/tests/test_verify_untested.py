"""A fix must leave no originally untested impacted caller untested, and the fix prompt must carry the findings."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app.agent.orchestrator import AgentOrchestrator
from app.database import get_db
from app.discord.bot import bot
from app.discord.embeds import build_verification_embed
from app.services.blast_radius import trace
from app.services.findings import build_findings_prompt
from app.services.prompt_crafter import craft_prompt
from app.services.quality_gate import _summary
from app.services.task_manager import create_task, get_task, update_task_status
from app.services.untested_recheck import recheck_untested

CHANGED = "src.auth.check_permissions"
CALLERS = ["src.admin.dashboard", "src.users.deactivate_user", "src.users.update_profile"]
GRAPH = {
    "nodes": [{"id": CHANGED, "file": "src/auth.py"}]
    + [{"id": c, "file": "src/" + c.split(".")[1] + ".py"} for c in CALLERS],
    "edges": [{"from": c, "to": CHANGED} for c in CALLERS],
}
COVERED = [CHANGED, "src.users.deactivate_user", "src.users.update_profile"]


def _diagnosis(missing=None):
    blast = trace([CHANGED], GRAPH, None, {"covered": COVERED, "complete": True})
    return {
        "changed_files": ["src/auth.py"],
        "changed_identifiers": [CHANGED],
        "linked_issue": None,
        "intent_alignment": {"addressed": [], "missing": missing or [], "scope_creep": []},
        "blast_radius": blast,
        "diff_summary": "diff",
    }


# ── fix prompt ────────────────────────────────────────────────────────────


class _RaisingDeepSeek:
    async def chat(self, *a, **k):
        raise AssertionError("DeepSeek must not be called when the only finding is an untested caller")


@pytest.mark.parametrize("severity", ["MEDIUM", "HIGH", "LOW"])
async def test_only_untested_caller_gets_findings_prompt_at_any_severity(severity):
    triage = {"severity": severity, "suggested_fix_approach": "No specific defect or requirement was provided."}
    text = await craft_prompt(_diagnosis(), triage, deepseek=_RaisingDeepSeek())
    assert "Add tests for src.admin.dashboard" in text
    assert f"Only add or edit test files. Do not change the implementation of {CHANGED}." in text
    assert "No specific defect" not in text
    assert "Open a PR" not in text


def test_findings_prompt_exact_text_for_the_182_case():
    assert build_findings_prompt(_diagnosis()) == (
        "Fix only the findings below in this PR. Files in the PR: src/auth.py.\n"
        "\n"
        "## Impacted code with no test\n"
        "- Add tests for src.admin.dashboard\n"
        "\n"
        "Constraints: change nothing else, don't break existing tests, match code style.\n"
        "Only add or edit test files. Do not change the implementation of src.auth.check_permissions."
    )


def test_test_only_line_is_absent_when_other_findings_exist():
    prompt = build_findings_prompt(_diagnosis(missing=["reject empty type"]))
    assert "Add tests for src.admin.dashboard" in prompt
    assert "reject empty type" in prompt
    assert "Only add or edit test files" not in prompt


class _StubDeepSeek:
    def __init__(self, reply="# Fix: crafted\n\n## Tests required\nTest: x"):
        self.calls = 0
        self.reply = reply

    async def chat(self, *a, **k):
        self.calls += 1
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


@pytest.mark.parametrize("severity", ["MEDIUM", "HIGH"])
async def test_missing_requirement_still_uses_deepseek(severity):
    ds = _StubDeepSeek()
    text = await craft_prompt(_diagnosis(missing=["reject empty type"]), {"severity": severity}, deepseek=ds)
    assert ds.calls == 1
    assert text.startswith("# Fix: crafted")


async def test_deepseek_failure_falls_back_to_findings_not_generic_text():
    triage = {"severity": "HIGH", "suggested_fix_approach": "No specific defect or requirement was provided."}
    for reply in (RuntimeError("boom"), ""):
        text = await craft_prompt(
            _diagnosis(missing=["reject empty type"]), triage, deepseek=_StubDeepSeek(reply)
        )
        assert "reject empty type" in text and "Add tests for src.admin.dashboard" in text
        assert "No specific defect" not in text


# ── wording ───────────────────────────────────────────────────────────────


def test_gate_text_does_not_claim_missing_requirements():
    text = _summary("passed", "pass", {}, None, "passed")
    assert "missing requirements" not in text
    assert "addresses the reported findings" in text


# ── verify run ────────────────────────────────────────────────────────────


class _Jev:
    async def evaluate(self, state, questions):
        return {name: SimpleNamespace(noul=0.1) for name in questions}


class _Tools:
    """Stands in for the GitHub-backed tool registry. Records calls and the review comment."""

    def __init__(self, graph, coverage):
        self.graph, self.coverage = graph, coverage
        self.calls: list[tuple[str, dict]] = []
        self.comment = None

    async def execute(self, name, **kw):
        self.calls.append((name, kw))
        if name == "fetch_pr_diff":
            return {"diff": "+tests", "files": ["tests/test_other.py"]}
        if name == "build_dependency_graph":
            return self.graph
        if name == "build_coverage":
            return self.coverage
        if name == "post_pr_review":
            self.comment = kw["review_body"]
            return {}
        raise AssertionError(name)

    def names(self):
        return [n for n, _ in self.calls]


async def _verify(monkeypatch, diagnosis, graph, coverage, task_id="v1"):
    db = await get_db()
    await create_task(db, task_id, "o/r", 182, "s1", "LOW", "dispatch", diagnosis, {}, "md", "")
    await update_task_status(db, task_id, "dispatched")
    tools = _Tools(graph, coverage)
    monkeypatch.setattr("app.agent.orchestrator.build_tool_registry", lambda owner, repo: tools)
    sent = []

    async def send(task, verification):
        sent.append(verification)

    monkeypatch.setattr(bot, "is_ready", lambda: True)
    monkeypatch.setattr(bot, "send_verification_result", send)
    orch = AgentOrchestrator()
    orch.jev = _Jev()
    await orch._run_jev_verify(task_id, "o", "r", 182, "newsha")
    task = await get_task(db, task_id)
    return tools, task, sent


async def test_green_commit_that_leaves_the_caller_untested_does_not_resolve(monkeypatch):
    tools, task, sent = await _verify(
        monkeypatch, _diagnosis(), GRAPH, {"covered": COVERED, "complete": True}
    )
    assert task["status"] == "dispatched"
    v = json.loads(task["verification_json"])
    assert v["all_resolved"] is False
    assert v["head_sha"] == "newsha"  # Merge uses this to tell whether the result is for the latest commit
    assert v["untested_recheck"]["still_untested"] == ["src.admin.dashboard"]
    assert "Still no test: src.admin.dashboard" in v["remaining_items"]
    assert "src.admin.dashboard" in tools.comment and "All issues addressed" not in tools.comment
    embed = build_verification_embed(sent[0])
    assert "Partial" in embed.title and "Passed" not in embed.title
    assert any("Still no test: src.admin.dashboard" in f.value for f in embed.fields)
    # the graph and coverage are rebuilt at the new head, with the same arguments a full review uses
    assert ("build_dependency_graph", {"ref": "newsha", "path_filter": "src/"}) in tools.calls
    assert ("build_coverage", {"ref": "newsha"}) in tools.calls


async def test_caller_now_covered_resolves(monkeypatch):
    tools, task, sent = await _verify(
        monkeypatch, _diagnosis(), GRAPH, {"covered": COVERED + ["src.admin.dashboard"], "complete": True}
    )
    assert task["status"] == "resolved"
    v = json.loads(task["verification_json"])
    assert v["all_resolved"] is True and v["untested_recheck"]["now_covered"] == ["src.admin.dashboard"]
    assert tools.comment == "PR Sentinel: All issues addressed."
    assert "Passed" in build_verification_embed(sent[0]).title


async def test_caller_removed_by_the_fix_is_partial_not_resolved(monkeypatch):
    graph = {
        "nodes": [n for n in GRAPH["nodes"] if n["id"] != "src.admin.dashboard"],
        "edges": [e for e in GRAPH["edges"] if e["from"] != "src.admin.dashboard"],
    }
    tools, task, sent = await _verify(monkeypatch, _diagnosis(), graph, {"covered": COVERED, "complete": True})
    assert task["status"] == "dispatched"
    v = json.loads(task["verification_json"])
    assert v["all_resolved"] is False
    assert v["untested_recheck"]["removed"] == ["src.admin.dashboard"]
    assert "Caller removed: src.admin.dashboard (review needed)" in v["remaining_items"]
    assert not any("dashboard" in r for r in v["resolved_items"])
    assert "Caller removed, review needed: src.admin.dashboard" in tools.comment
    assert "All issues addressed" not in tools.comment
    embed = build_verification_embed(sent[0])
    assert "Partial" in embed.title
    assert any("Caller removed: src.admin.dashboard (review needed)" in f.value for f in embed.fields)


async def test_unknown_coverage_never_blocks(monkeypatch):
    for n, coverage in enumerate(
        [
            {"covered": COVERED, "complete": False, "unknown_reason": ["tests/test_x.py: not read"]},
            {"covered": [], "complete": False, "unknown_reason": ["coverage fetch failed"]},
        ]
    ):
        _tools, task, _sent = await _verify(monkeypatch, _diagnosis(), GRAPH, coverage, task_id=f"u{n}")
        assert task["status"] == "resolved"
        v = json.loads(task["verification_json"])
        assert v["untested_recheck"]["unknown"] == ["src.admin.dashboard"]
        assert v["untested_recheck"]["still_untested"] == []


async def test_failed_graph_build_is_unknown_not_untested(monkeypatch):
    _tools, task, _sent = await _verify(
        monkeypatch, _diagnosis(), {"error": "boom", "nodes": [], "edges": []},
        {"covered": [], "complete": True},
    )
    assert task["status"] == "resolved"


async def test_task_without_missing_test_findings_behaves_as_before(monkeypatch):
    diag = _diagnosis()
    diag["blast_radius"] = trace([CHANGED], GRAPH, None, {"covered": COVERED + CALLERS, "complete": True})
    tools, task, sent = await _verify(monkeypatch, diag, GRAPH, {"covered": [], "complete": True})
    assert task["status"] == "resolved"
    assert "build_dependency_graph" not in tools.names() and "build_coverage" not in tools.names()
    v = json.loads(task["verification_json"])
    assert "untested_recheck" not in v
    assert tools.comment == "PR Sentinel: All issues addressed."


def test_recheck_states():
    cov = {"covered": ["a"], "complete": True}
    graph = {"nodes": [{"id": "a"}, {"id": "b"}], "edges": []}
    r = recheck_untested(["a", "b", "gone"], graph, cov)
    assert (r["now_covered"], r["still_untested"], r["removed"], r["unknown"]) == (["a"], ["b"], ["gone"], [])
    r = recheck_untested(["a", "b"], graph, {"covered": ["a"], "complete": False})
    assert (r["now_covered"], r["still_untested"], r["unknown"]) == (["a"], [], ["b"])
