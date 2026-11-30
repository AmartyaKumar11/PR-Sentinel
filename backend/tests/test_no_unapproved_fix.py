"""With AUTOPILOT_APPROVE_FIX off, no fix launches without the owner pressing Approve Fix.

Regression for PR #150 (comment_only, 2026-11-29): the Jev "auto_approvable" path launched a Cursor agent
whenever CURSOR_API_KEY was set, whatever the flag and whoever opened the PR.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.agent.orchestrator import AgentOrchestrator
from app.config import settings
from app.database import get_db
from app.services.github_client import GitHubClient
from app.services.task_manager import create_task


DIAG = {"intent_alignment": {"missing": ["Reject 51 items"]}}


class _Jev:
    """Says every fix is auto-approvable. Must never matter."""

    def __init__(self):
        self.calls = 0

    async def evaluate(self, state=None, questions=None, **_kw):
        self.calls += 1
        return {name: SimpleNamespace(noul=0.99) for name in (questions or {})}


@pytest.fixture
def env(monkeypatch):
    from app.discord import views
    from app.discord.bot import bot

    seen = SimpleNamespace(launches=[], notices=[], branch="tf/run/a")

    async def launch(repo, number, prompt, model=None):
        seen.launches.append((repo, number))
        return {"agent_id": f"a{len(seen.launches)}", "model": "m", "branch": "b"}

    async def monitor(*_a, **_k):
        return None

    async def notify(meta):
        seen.notices.append(meta)

    async def info(self, owner, repo, number):
        return {"branch": seen.branch, "body": "", "head_sha": "x"}

    monkeypatch.setattr(views.cursor, "launch_on_pull", launch)
    monkeypatch.setattr(views, "monitor_agent", monitor)
    monkeypatch.setattr(bot, "channel", object())
    monkeypatch.setattr(bot, "is_ready", lambda: True)
    monkeypatch.setattr(bot, "send_task_notification", notify, raising=False)
    monkeypatch.setattr(GitHubClient, "get_pr_info", info)
    monkeypatch.setattr(settings, "CURSOR_API_KEY", "key-present")
    monkeypatch.setattr(settings, "AUTOPILOT_APPROVE_FIX", False)
    return seen


async def _run(action: str, sha: str = "s1", task_id: str = "t1"):
    db = await get_db()
    existing = await (await db.execute("SELECT id FROM tasks WHERE id = ?", (task_id,))).fetchone()
    if not existing:
        await create_task(db, task_id, "o/r", 7, sha, "LOW", action, DIAG, {}, "md", "prompt")
    orch = AgentOrchestrator()
    orch.jev = _Jev()
    triage = {"action": action, "severity": "LOW"}
    await orch._notify_discord(task_id, "o", "r", 7, DIAG, triage, "prompt", sha)
    return orch


@pytest.mark.parametrize("action", ["comment_only", "dispatch", "skip"])
async def test_flag_off_never_launches_even_with_key_and_high_jev(env, action):
    orch = await _run(action)
    assert env.launches == []
    assert orch.jev.calls == 0
    status = await (await (await get_db()).execute("SELECT status FROM tasks WHERE id='t1'")).fetchone()
    assert status["status"] != "accepted"


async def test_flag_off_still_notifies_the_owner(env):
    await _run("comment_only")
    assert len(env.notices) == 1


@pytest.mark.parametrize("flag", [True, False])
async def test_skip_never_launches(env, monkeypatch, flag):
    monkeypatch.setattr(settings, "AUTOPILOT_APPROVE_FIX", flag)
    await _run("skip")
    assert env.launches == []


async def test_flag_on_non_skip_treefleet_pr_launches_once(env, monkeypatch):
    monkeypatch.setattr(settings, "AUTOPILOT_APPROVE_FIX", True)
    await _run("comment_only")
    await _run("comment_only")
    assert env.launches == [("o/r", 7)]
    row = await (await (await get_db()).execute("SELECT status, fix_attempts FROM tasks WHERE id='t1'")).fetchone()
    assert row["status"] == "accepted" and row["fix_attempts"] == 1


async def test_flag_on_non_treefleet_pr_does_not_launch(env, monkeypatch):
    monkeypatch.setattr(settings, "AUTOPILOT_APPROVE_FIX", True)
    env.branch = "feature/x"
    await _run("dispatch")
    assert env.launches == []


async def test_approve_fix_button_path_is_unchanged(env):
    from app.discord.views import start_fix

    db = await get_db()
    await create_task(db, "t9", "o/r", 9, "s9", "LOW", "comment_only", DIAG, {}, "md", "the prompt")
    result, reason = await start_fix("t9")
    assert reason is None and result["agent_id"] == "a1"
    assert env.launches == [("o/r", 9)]
    row = await (await db.execute("SELECT status, cursor_agent_id, fix_attempts FROM tasks WHERE id='t9'")).fetchone()
    assert (row["status"], row["cursor_agent_id"], row["fix_attempts"]) == ("accepted", "a1", 1)
