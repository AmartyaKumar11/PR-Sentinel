"""Verify, end to end, on the real task state machine and a real SQLite database.

Only the outside world is faked: Cursor, the GitHub-backed tool registry, the Jev scorer and the Discord channel.
Everything between is real: create_task, the status transitions, start_fix (Approve Fix), the webhook trigger,
the verify run, verification_json, the PR comment text, the Discord embed and the Merge gate.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json

import httpx
import pytest

from app.agent.orchestrator import VERIFY_ERRORED_COMMENT, AgentOrchestrator
from app.config import settings
from app.database import get_db
from app.discord import views
from app.discord.bot import bot
from app.main import app
from app.routes import webhook
from app.services.task_manager import create_task, get_task, update_task_status
from tests.test_merge_gate import _click
from tests.test_verify_untested import COVERED, GRAPH, _diagnosis, _Jev, _Tools

SECRET = "e2e-secret"
OLD, NEW = "a" * 40, "b" * 40
TASK = "e2e-task"
PARTIAL_LINE = "• Still no test: src.admin.dashboard"
ERRORED_MSG = "Verification errored for the latest commit. Click Merge again to merge anyway."


class _Channel:
    def __init__(self):
        self.sent = []

    async def send(self, content=None, embed=None, view=None):
        self.sent.append(embed)


class _RaisingJev:
    async def evaluate(self, state, questions):
        raise RuntimeError("scorer down")


@pytest.fixture
def world(monkeypatch):
    """The fakes, and the record of what reached them."""
    w = type("W", (), {})()
    w.channel, w.merges, w.head = _Channel(), [], NEW
    w.tools = None

    monkeypatch.setattr(settings, "GITHUB_WEBHOOK_SECRET", SECRET)
    monkeypatch.setattr(settings, "DISCORD_OWNER_ID", "42")
    monkeypatch.setattr(bot, "channel", w.channel)
    monkeypatch.setattr(bot, "is_ready", lambda: True)
    monkeypatch.setattr("app.agent.orchestrator.build_tool_registry", lambda owner, repo: w.tools)
    monkeypatch.setattr(webhook._agent, "jev", _Jev())

    async def launch_on_pull(repo, number, prompt, model=None):
        return {"agent_id": "bc-1", "model": "auto", "branch": "tf/x", "pr_url": f"https://github.com/{repo}/pull/{number}"}

    async def run_status(agent_id):
        return {"status": "completed"}

    async def read_head(repo, number):
        return {"head_sha": w.head, "branch": "tf/x", "url": f"https://github.com/{repo}/pull/{number}"}

    async def merge(owner, repo, number, channel, merge_method="squash"):
        w.merges.append(number)
        return {"merged": True}

    monkeypatch.setattr(views.cursor, "launch_on_pull", launch_on_pull)
    monkeypatch.setattr(views.cursor, "get_run_status", run_status)
    monkeypatch.setattr(views, "_read_head", read_head)
    monkeypatch.setattr(views, "merge_with_conflict_resolution", merge)
    views._merge_warned.clear()
    views._busy.clear()
    views._claimed.clear()
    return w


async def _approved_task(status_path=("dispatched",)):
    """A task that went through the real Approve Fix path: dispatched, then accepted by start_fix."""
    db = await get_db()
    await create_task(db, TASK, "o/r", 182, OLD, "LOW", "dispatch", _diagnosis(), {}, "md", "Fix only the findings below")
    for status in status_path:
        await update_task_status(db, TASK, status)
    result, reason = await views.start_fix(TASK)
    assert reason is None and result["agent_id"] == "bc-1"
    assert (await get_task(db, TASK))["status"] == "accepted"
    return db


async def _push_and_verify(world, jev=None):
    """A webhook 'synchronize' for the new head, through the real route; waits for the verify run."""
    done = asyncio.Event()

    async def run(*a, **k):
        try:
            await AgentOrchestrator.run(webhook._agent, *a, **k)
        finally:
            done.set()

    webhook._agent.run = run
    if jev is not None:
        webhook._agent.jev = jev
    payload = {
        "action": "synchronize",
        "repository": {"full_name": "o/r"},
        "pull_request": {
            "number": 182, "title": "t", "body": "", "user": {"login": "me"},
            "head": {"sha": NEW, "ref": "tf/0f95/x"}, "base": {"ref": "main"},
        },
    }
    raw = json.dumps(payload).encode()
    sig = "sha256=" + hmac.new(SECRET.encode(), raw, hashlib.sha256).hexdigest()
    headers = {"X-Hub-Signature-256": sig, "X-GitHub-Event": "pull_request", "Content-Type": "application/json"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        response = await client.post("/api/webhook/github", content=raw, headers=headers)
    assert response.status_code == 202, response.text
    await asyncio.wait_for(done.wait(), 4)


def _untested_world(world):
    world.tools = _Tools(GRAPH, {"covered": COVERED, "complete": True})  # dashboard is still untested


def _covered_world(world):
    world.tools = _Tools(GRAPH, {"covered": COVERED + ["src.admin.dashboard"], "complete": True})


async def test_partial_after_approve_fix_is_stored_commented_posted_and_warned(world):
    _untested_world(world)
    db = await _approved_task()
    await _push_and_verify(world)

    task = await get_task(db, TASK)
    assert task["status"] == "accepted"  # a valid status, not 'error', not an invalid move to 'dispatched'
    v = json.loads(task["verification_json"])
    assert v["all_resolved"] is False and v["head_sha"] == NEW
    assert v["untested_recheck"]["still_untested"] == ["src.admin.dashboard"]
    assert "Still no test: src.admin.dashboard" in v["remaining_items"]

    assert world.tools.names().count("post_pr_review") == 1
    assert world.tools.comment == "PR Sentinel: 1 issues remain.\nStill no test for: src.admin.dashboard"
    assert len(world.channel.sent) == 1
    embed = world.channel.sent[0]
    assert embed.title == "⚠️ Verification Partial"
    assert any("Still no test: src.admin.dashboard" in f.value for f in embed.fields)

    first = _click(TASK)
    await views.handle_component(first)
    assert first.response.sent and PARTIAL_LINE in first.response.sent[0][0] and world.merges == []
    await views.handle_component(_click(TASK))
    assert world.merges == [182]


async def test_resolved_after_approve_fix(world):
    _covered_world(world)
    db = await _approved_task()
    await _push_and_verify(world)

    task = await get_task(db, TASK)
    assert task["status"] == "resolved" and task["is_verified"] == 1 and task["resolved_sha"] == NEW
    v = json.loads(task["verification_json"])
    assert v["all_resolved"] is True and v["head_sha"] == NEW
    assert world.tools.comment == "PR Sentinel: All issues addressed."
    assert world.tools.names().count("post_pr_review") == 1
    assert len(world.channel.sent) == 1 and world.channel.sent[0].title == "✅ Verification Passed"

    click = _click(TASK)
    await views.handle_component(click)
    assert click.response.sent == [] and world.merges == [182]  # no warning, merged on the first click


async def test_errored_verify_is_visible_and_never_blocks_merge_or_rerun(world):
    _untested_world(world)
    db = await _approved_task()
    await _push_and_verify(world, jev=_RaisingJev())

    task = await get_task(db, TASK)
    assert task["status"] == "accepted"  # not 'error'
    v = json.loads(task["verification_json"])
    assert v["errored"] is True and v["all_resolved"] is False and v["head_sha"] == NEW
    assert v["error"] == "RuntimeError" and "scorer down" not in json.dumps(v)  # the class only, never the message

    assert world.tools.names().count("post_pr_review") == 1
    assert world.tools.comment == VERIFY_ERRORED_COMMENT == "PR Sentinel: Verification errored, review manually."
    assert len(world.channel.sent) == 1
    assert world.channel.sent[0].title == "⚠️ Verification Errored"
    assert world.channel.sent[0].description == "Verification errored, review manually."

    # Re-run Agent is not reserved away, and Merge needs a second click, then merges
    assert await views._reserve("Re-run Agent", TASK) is None
    first = _click(TASK)
    await views.handle_component(first)
    assert first.response.sent == [(ERRORED_MSG, True)] and world.merges == []
    await views.handle_component(_click(TASK))
    assert world.merges == [182]


@pytest.mark.parametrize("path", [(), ("dispatched",), ("dispatched", "accepted"), ("dispatched", "accepted", "in_progress")])
@pytest.mark.parametrize("covered", [False, True])
async def test_verify_never_makes_an_invalid_status_move(world, path, covered):
    """Every status a live task can have when a push arrives: pending, dispatched, accepted, in_progress."""
    world.tools = _Tools(GRAPH, {"covered": COVERED + (["src.admin.dashboard"] if covered else []), "complete": True})
    db = await get_db()
    await create_task(db, TASK, "o/r", 182, OLD, "LOW", "dispatch", _diagnosis(), {}, "md", "p")
    for status in path:
        await update_task_status(db, TASK, status)
    before = (await get_task(db, TASK))["status"]
    orch = AgentOrchestrator()
    orch.jev = _Jev()
    await orch._run_jev_verify(TASK, "o", "r", 182, NEW)  # raises on any invalid transition

    task = await get_task(db, TASK)
    assert json.loads(task["verification_json"])["head_sha"] == NEW
    if covered:
        assert task["status"] == "resolved"
    else:
        assert task["status"] == ("dispatched" if before == "pending" else before)
