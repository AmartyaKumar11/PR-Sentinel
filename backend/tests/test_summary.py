"""Autopilot summary comment: one per head SHA, only when nothing else is posted."""

from __future__ import annotations

import uuid

import pytest

import app.agent.orchestrator as orch_mod
import app.routes.webhook as webhook
from app.agent.orchestrator import AgentOrchestrator
from app.config import settings
from app.services import origin
from app.services.github_client import GitHubClient
from tests.test_autopilot import SECRET, TF_BODY, payload, send, settle  # noqa: F401

CLEAN = {
    "changed_files": ["tests/test_x.py"],
    "intent_alignment": {"addressed": ["a", "b"], "missing": [], "scope_creep": []},
    "blast_radius": {"impacted_details": []},
}
SKIP = {"severity": "LOW", "action": "skip", "justification": "ok", "intent_alignment": CLEAN["intent_alignment"]}
FINDINGS = {**SKIP, "action": "dispatch", "severity": "MEDIUM"}


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setattr(settings, "GITHUB_WEBHOOK_SECRET", SECRET)
    monkeypatch.setattr(settings, "AUTOPILOT_ANALYZE", False)
    monkeypatch.setattr(settings, "AUTOPILOT_APPROVE_FIX", False)


@pytest.fixture
def posts(monkeypatch):
    out = {"summary": [], "review": [], "fail": False}

    async def post_comment(self, owner, repo, number, body):
        if out["fail"]:
            raise RuntimeError("github down")
        out["summary"].append(origin.with_marker(body))
        return {"id": 1, "html_url": "u"}

    class Tools:
        async def execute(self, name, **kw):
            out["review"].append(name)
            return {"id": 1, "html_url": "u"}

    async def noop(*_a, **_k):
        return None

    monkeypatch.setattr(GitHubClient, "post_comment", post_comment)
    monkeypatch.setattr(orch_mod, "build_tool_registry", lambda o, r: Tools())
    monkeypatch.setattr(AgentOrchestrator, "_notify_discord", noop)
    return out


async def dispatch(diagnosis, triage, sha="s1", pr=7, summary=True):
    orch = AgentOrchestrator()
    await orch._run_dispatch(
        str(uuid.uuid4()), "o", "r", pr, sha, dict(diagnosis), dict(triage), "", summary=summary
    )


async def test_clean_treefleet_pr_gets_one_summary(posts):
    await dispatch(CLEAN, SKIP)
    assert len(posts["summary"]) == 1
    body = posts["summary"][0]
    assert body.startswith("<!-- pr-sentinel -->")
    assert "no blocking issues found" in body
    assert "2 of 2 satisfied" in body and "Files reviewed: 1" in body
    assert len(body.splitlines()) <= 25
    assert posts["review"] == []


async def test_rerun_or_redelivery_same_sha_adds_none(posts):
    await dispatch(CLEAN, SKIP, sha="s2")
    await dispatch(CLEAN, SKIP, sha="s2")
    assert len(posts["summary"]) == 1
    await dispatch(CLEAN, SKIP, sha="s3")
    assert len(posts["summary"]) == 2


async def test_pr_with_findings_gets_existing_comment_and_no_summary(posts):
    await dispatch(CLEAN, FINDINGS, sha="s4")
    assert posts["review"] == ["post_pr_review"]
    assert posts["summary"] == []


async def test_not_autopilot_unchanged(posts):
    await dispatch(CLEAN, SKIP, sha="s5", summary=False)
    assert posts["summary"] == [] and posts["review"] == []


async def test_summary_failure_is_logged_not_fatal_and_retryable(posts, caplog):
    posts["fail"] = True
    await dispatch(CLEAN, SKIP, sha="s6")
    assert "summary comment failed" in caplog.text
    posts["fail"] = False
    await dispatch(CLEAN, SKIP, sha="s6")
    assert len(posts["summary"]) == 1


def test_triage_skip_with_unmet_criteria_names_reason():
    diag = {**CLEAN, "intent_alignment": {"addressed": ["a"], "missing": ["b"], "scope_creep": []}}
    body = origin.build_summary(diag, {"severity": "TRIVIAL", "justification": "Trivial non-code PR"})
    assert "triage skipped this PR: Trivial non-code PR" in body
    assert "1 of 2 satisfied" in body and "unmet: b" in body


def test_summary_lists_top_dependents_and_stays_short():
    det = [{"name": f"f{i}", "depth": 1, "file": f"src/f{i}.py"} for i in range(30)]
    body = origin.build_summary({**CLEAN, "blast_radius": {"impacted_details": det}}, SKIP)
    assert "f0 (src/f0.py)" in body and len(body.splitlines()) <= 25


async def test_webhook_passes_summary_only_for_autopilot(monkeypatch):
    seen = []

    async def run(*a, **k):
        seen.append(k.get("summary"))

    async def notify(meta):
        return None

    monkeypatch.setattr(webhook._agent, "run", run)
    monkeypatch.setattr(webhook, "_notify_pr", notify)
    monkeypatch.setattr(settings, "AUTOPILOT_ANALYZE", True)
    assert (await send(payload(number=41, sha="b" * 40), "sum-1")).status_code == 202
    await settle()
    assert seen == [True]
    # a non-TreeFleet PR is never auto-started
    r = await send(payload(number=42, sha="c" * 40, head="feature/x", body="plain"), "sum-2")
    await settle()
    assert seen == [True]
    # the Analyze button path
    db = await webhook.get_db()
    pend = await webhook.get_pending_for_pr(db, "o/r", 42)
    assert await webhook.start_analysis(pend["id"])
    await settle()
    assert seen == [True, False]
