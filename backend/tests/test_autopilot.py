"""TreeFleet autopilot: signed webhooks, dedupe, limits, spec parsing, startup checks."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging

import aiosqlite
import httpx
import pytest

import app.routes.webhook as webhook
from app.config import Settings, settings, validate_startup
from app.database import _SCHEMA, _migrate_columns, get_db
from app.main import app
from app.services import origin
from app.services.github_client import GitHubClient, _find_issue_number
from app.utils.hmac_verify import verify_hmac

SECRET = "test-webhook-secret"
TF_BODY = (
    "<!-- treefleet:run=abc -->\n## Goal\nAdd email validation\n\n"
    "## Plan\n- touch users.py, see #12\n\n"
    "## Acceptance criteria\n- rejects bad emails\n- accepts good emails\n"
)


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    monkeypatch.setattr(settings, "GITHUB_WEBHOOK_SECRET", SECRET)
    monkeypatch.setattr(settings, "AUTOPILOT_ANALYZE", False)
    monkeypatch.setattr(settings, "AUTOPILOT_APPROVE_FIX", False)
    monkeypatch.setattr(settings, "MAX_CONCURRENT_REVIEWS", 2)


@pytest.fixture
def runs(monkeypatch):
    calls = []

    async def _run(*args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr(webhook._agent, "run", _run)
    return calls


@pytest.fixture
def notices(monkeypatch):
    seen = []

    async def _notify(meta):
        seen.append(dict(meta))

    monkeypatch.setattr(webhook, "_notify_pr", _notify)
    return seen


def payload(action="opened", number=7, sha="a" * 40, head="tf/run1/a", base="main", body=TF_BODY):
    return {
        "action": action,
        "repository": {"full_name": "o/r"},
        "pull_request": {
            "number": number,
            "title": "t",
            "body": body,
            "user": {"login": "me"},
            "head": {"sha": sha, "ref": head},
            "base": {"ref": base},
        },
    }


async def send(data: dict, delivery: str | None = None):
    raw = json.dumps(data).encode()
    sig = "sha256=" + hmac.new(SECRET.encode(), raw, hashlib.sha256).hexdigest()
    headers = {"X-Hub-Signature-256": sig, "X-GitHub-Event": "pull_request", "Content-Type": "application/json"}
    if delivery:
        headers["X-GitHub-Delivery"] = delivery
    assert verify_hmac(raw, sig, SECRET)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        return await client.post("/api/webhook/github", content=raw, headers=headers)


async def settle():
    for _ in range(5):
        await asyncio.sleep(0.01)


async def pending_rows():
    db = await get_db()
    return [dict(r) for r in await (await db.execute("SELECT * FROM pending_analysis")).fetchall()]


# ── origin helper ─────────────────────────────────────────────


def test_is_treefleet_pr():
    assert origin.is_treefleet_pr("tf/x/y", "")
    assert origin.is_treefleet_pr("feature/a", "hi <!-- treefleet:run=1 -->")
    assert not origin.is_treefleet_pr("feature/a", "plain")
    assert not origin.is_treefleet_pr(None, None)


# ── triggers and skips ────────────────────────────────────────


async def test_treefleet_pr_autostarts_analysis(monkeypatch, runs, notices):
    monkeypatch.setattr(settings, "AUTOPILOT_ANALYZE", True)
    r = await send(payload(), "d1")
    await settle()
    assert r.status_code == 202
    assert len(runs) == 1
    assert runs[0][1]["mode"] == "full" and runs[0][0][3] == 7
    assert await pending_rows() == []
    assert len(notices) == 1 and notices[0]["auto_started"] is True


async def test_flag_off_only_queues_notice(runs, notices):
    r = await send(payload(), "d1")
    await settle()
    assert r.status_code == 202
    assert runs == []
    assert len(await pending_rows()) == 1
    assert len(notices) == 1 and not notices[0].get("auto_started")


async def test_flag_does_not_touch_non_treefleet_pr(monkeypatch, runs, notices):
    monkeypatch.setattr(settings, "AUTOPILOT_ANALYZE", True)
    await send(payload(head="feature/x", body="plain"), "d1")
    await settle()
    assert runs == []
    assert len(await pending_rows()) == 1


async def test_analysis_runs_when_discord_not_ready(monkeypatch, runs, caplog):
    """No _notify_pr patch: the bot is not ready, analysis must still start."""
    monkeypatch.setattr(settings, "AUTOPILOT_ANALYZE", True)
    with caplog.at_level(logging.WARNING):
        await send(payload(), "d1")
        await settle()
    assert len(runs) == 1
    assert await pending_rows() == []
    assert "discord not ready" in caplog.text


@pytest.mark.parametrize("base", ["tf/x/y", "pr-sentinel/fix"])
async def test_fix_target_base_is_skipped(runs, notices, caplog, base):
    with caplog.at_level(logging.INFO):
        r = await send(payload(number=9, base=base), "d1")
    assert r.json()["skipped"] is True
    assert runs == [] and notices == [] and await pending_rows() == []
    assert any("PR #9" in m and base in m for m in caplog.messages)


async def test_treefleet_pr_with_pr_sentinel_in_body_is_not_skipped(notices):
    body = TF_BODY + "\nReviewed by PR Sentinel [pr-sentinel]"
    r = await send(payload(body=body), "d1")
    assert r.status_code == 202
    assert len(await pending_rows()) == 1


async def test_plain_pr_with_pr_sentinel_body_still_skipped(notices):
    r = await send(payload(head="feature/x", body="made by PR Sentinel"), "d1")
    assert r.json()["skipped"] is True


async def test_ready_for_review_triggers(runs, notices):
    r = await send(payload(action="ready_for_review"), "d1")
    assert r.status_code == 202
    assert len(await pending_rows()) == 1 and len(notices) == 1


async def test_duplicate_delivery_and_duplicate_sha_make_one_row(notices):
    first = await send(payload(), "same-id")
    again = await send(payload(), "same-id")
    other_delivery = await send(payload(), "different-id")
    await settle()
    assert first.status_code == 202
    assert again.json() == {"skipped": True, "reason": "duplicate delivery"}
    assert other_delivery.status_code == 202
    assert len(await pending_rows()) == 1
    assert len(notices) == 1


async def test_one_verify_per_head_sha(runs, notices):
    from app.services.task_manager import create_task

    db = await get_db()
    await create_task(db, "t1", "o/r", 7, "old", "HIGH", "dispatch", {"intent_alignment": {"missing": ["Reject 51 items"]}}, {}, "md", "p")
    a = await send(payload(action="synchronize", sha="b" * 40), "v1")
    b = await send(payload(action="synchronize", sha="b" * 40), "v2")
    c = await send(payload(action="synchronize", sha="c" * 40), "v3")
    await settle()
    assert a.status_code == 202 and c.status_code == 202
    assert b.json()["reason"] == "already verified this head SHA"
    assert [kw["mode"] for _, kw in runs] == ["verify", "verify"]


async def test_pending_migration_dedupes_and_adds_unique_index():
    db = await aiosqlite.connect(":memory:")
    db.row_factory = aiosqlite.Row
    await db.executescript(_SCHEMA)
    for pid in ("p1", "p2"):
        await db.execute(
            "INSERT INTO pending_analysis (id, repo, pr_number, head_sha, created_at) VALUES (?, 'o/r', 1, 's', 'now')",
            (pid,),
        )
    await _migrate_columns(db)
    rows = await (await db.execute("SELECT id FROM pending_analysis")).fetchall()
    assert len(rows) == 1
    with pytest.raises(aiosqlite.IntegrityError):
        await db.execute(
            "INSERT INTO pending_analysis (id, repo, pr_number, head_sha, created_at) VALUES ('p3', 'o/r', 1, 's', 'now')"
        )
    await db.close()


# ── concurrency ───────────────────────────────────────────────


async def test_five_webhooks_run_at_most_max_concurrent(monkeypatch):
    from app.agent.orchestrator import AgentOrchestrator

    monkeypatch.setattr(settings, "AUTOPILOT_ANALYZE", True)
    orch = AgentOrchestrator()
    state = {"now": 0, "peak": 0, "done": 0}

    async def diagnose(*_a, **_k):
        state["now"] += 1
        state["peak"] = max(state["peak"], state["now"])
        await asyncio.sleep(0.05)
        state["now"] -= 1
        return {"is_trivial": True}, ""

    async def dispatch(*_a, **_k):
        state["done"] += 1

    monkeypatch.setattr(orch, "_run_diagnose", diagnose)
    monkeypatch.setattr(orch, "_run_dispatch", dispatch)
    monkeypatch.setattr(webhook._agent, "run", orch.run)
    monkeypatch.setattr(webhook, "_notify_pr", lambda meta: asyncio.sleep(0))

    await asyncio.gather(
        *(send(payload(number=n, sha=f"{n:040d}"), f"c{n}") for n in range(1, 6))
    )
    for _ in range(100):
        if state["done"] == 5:
            break
        await asyncio.sleep(0.02)
    assert state["done"] == 5
    assert state["peak"] == 2


async def test_merges_serialize_per_repo(monkeypatch):
    from app.discord import views

    state = {"now": 0, "peak": 0}

    async def fake_merge(self, owner, repo, number, *_a, **_k):
        state["now"] += 1
        state["peak"] = max(state["peak"], state["now"])
        await asyncio.sleep(0.03)
        state["now"] -= 1
        return {"merged": True, "message": ""}

    monkeypatch.setattr(GitHubClient, "merge_pr_safe", fake_merge)
    await asyncio.gather(
        *(views.merge_with_conflict_resolution("o", "r", n, None) for n in (1, 2, 3))
    )
    assert state["peak"] == 1


# ── spec from the PR body ─────────────────────────────────────


def test_section_parsing():
    parsed = origin.parse_sections(TF_BODY)
    assert parsed["goal"] == "Add email validation"
    assert parsed["acceptance"] == ["rejects bad emails", "accepts good emails"]
    spec = origin.pseudo_issue(TF_BODY)
    assert spec["number"] is None and spec["title"] == "Add email validation"
    assert "Plan:" in spec["body"] and "accepts good emails" in spec["body"]
    assert origin.pseudo_issue("just text") is None


def _fake_info(monkeypatch, branch, body):
    async def info(self, owner, repo, number):
        return {"title": "", "body": body, "branch": branch, "head_sha": "x", "state": "open",
                "draft": False, "node_id": "", "mergeable": True}

    monkeypatch.setattr(GitHubClient, "get_pr_info", info)


async def test_stray_issue_number_in_treefleet_body_is_ignored(monkeypatch):
    _fake_info(monkeypatch, "tf/run/a", TF_BODY)
    issue = await GitHubClient().get_linked_issue("o", "r", 7)
    assert issue["number"] is None
    assert issue["acceptance"] == ["rejects bad emails", "accepts good emails"]


async def test_acceptance_section_wins_over_hash_n_on_any_branch(monkeypatch):
    _fake_info(monkeypatch, "feature/x", "Closes #3\n## Acceptance criteria\n- one thing\n")
    issue = await GitHubClient().get_linked_issue("o", "r", 7)
    assert issue["number"] is None


def test_hash_n_ignored_in_code_and_comments():
    body = "<!-- see #99 -->\n```\nfoo #12\n```\nuse `#13` inline\n"
    assert _find_issue_number(body, "main") is None
    assert _find_issue_number(body + "\nFixes #5", "main") == 5


async def test_pseudo_issue_is_not_phantom_and_alignment_runs(monkeypatch):
    from app.agent import orchestrator as orch_mod
    from app.agent.orchestrator import AgentOrchestrator, _reqs_from_issue

    spec = origin.pseudo_issue(TF_BODY)
    assert _reqs_from_issue(spec) == ["rejects bad emails", "accepts good emails"]

    class Tools:
        async def execute(self, name, **kw):
            if name == "fetch_pr_diff":
                return {"diff": "diff --git a/users.py b/users.py\n+def validate(email):\n+    return '@' in email\n", "files": ["users.py"]}
            if name == "fetch_linked_issue":
                return spec
            return {}

    async def no_context(*_a, **_k):
        return ""

    monkeypatch.setattr(orch_mod, "build_tool_registry", lambda *_a: Tools())
    monkeypatch.setattr("app.services.repo_context.context_for_diagnosis", no_context)
    orch = AgentOrchestrator()
    asked = []

    async def chat(system, messages):
        asked.append(messages[0]["content"])
        return json.dumps({"addressed": ["rejects bad emails"], "missing": ["accepts good emails"], "scope_creep": []})

    monkeypatch.setattr(orch.deepseek, "chat", chat)
    diagnosis, _ = await orch._run_diagnose("tid", "o", "r", 7, "sha")
    assert diagnosis["is_phantom_pr"] is False
    assert diagnosis["linked_issue"]["number"] is None
    assert diagnosis["linked_issue"]["title"] == "Add email validation"
    assert len(asked) == 1 and "rejects bad emails" in asked[0]
    assert diagnosis["intent_alignment"]["missing"] == ["accepts good emails"]


# ── comment marker ────────────────────────────────────────────


def test_with_marker_first_line_once():
    out = origin.with_marker("hello")
    assert out.splitlines()[0] == "<!-- pr-sentinel -->"
    assert origin.with_marker(out) == out


async def test_post_comment_and_create_issue_carry_marker(monkeypatch):
    sent = []

    class R:
        status_code = 201

        def raise_for_status(self):
            return None

        def json(self):
            return {"id": 1, "html_url": "u", "number": 2}

    gh = GitHubClient()

    async def post(url, json=None, **_k):
        sent.append(json["body"])
        return R()

    monkeypatch.setattr(gh._client, "post", post)
    await gh.post_comment("o", "r", 1, "review")
    await gh.create_issue("o", "r", "t", "body")
    assert all(b.splitlines()[0] == "<!-- pr-sentinel -->" for b in sent) and len(sent) == 2
    await gh.close()


# ── auto approve fix ──────────────────────────────────────────


@pytest.fixture
def fix_env(monkeypatch):
    from app.discord import views
    from app.discord.bot import bot

    launched = []

    async def start_fix(task_id):
        launched.append(task_id)
        return {"agent_id": f"a{len(launched)}"}, None

    async def monitor(*_a, **_k):
        return None

    async def info(self, owner, repo, number):
        return {"branch": "tf/run/a", "body": "", "head_sha": "x"}

    monkeypatch.setattr(views, "start_fix", start_fix)
    monkeypatch.setattr(views, "monitor_agent", monitor)
    monkeypatch.setattr(bot, "channel", object())
    monkeypatch.setattr(bot, "is_ready", lambda: True)
    monkeypatch.setattr(GitHubClient, "get_pr_info", info)
    monkeypatch.setattr(settings, "CURSOR_API_KEY", "")
    return launched


async def test_approve_fix_one_launch_per_head_sha(monkeypatch, fix_env):
    from app.agent.orchestrator import AgentOrchestrator

    monkeypatch.setattr(settings, "AUTOPILOT_APPROVE_FIX", True)
    orch = AgentOrchestrator()
    triage = {"action": "dispatch", "intent_alignment": {"missing": ["Reject 51 items"]}}
    assert await orch._autopilot_fix("t1", "o", "r", 7, "s1", triage)
    assert await orch._autopilot_fix("t1", "o", "r", 7, "s1", triage)
    assert fix_env == ["t1"]
    assert await orch._autopilot_fix("t2", "o", "r", 7, "s2", triage)
    assert fix_env == ["t1", "t2"]


async def test_approve_fix_off_skip_and_non_treefleet(monkeypatch, fix_env):
    from app.agent.orchestrator import AgentOrchestrator

    orch = AgentOrchestrator()
    assert not await orch._autopilot_fix("t1", "o", "r", 7, "s1", {"action": "dispatch", "intent_alignment": {"missing": ["Reject 51 items"]}})
    monkeypatch.setattr(settings, "AUTOPILOT_APPROVE_FIX", True)
    assert not await orch._autopilot_fix("t1", "o", "r", 7, "s1", {"action": "skip"})

    async def info(self, owner, repo, number):
        return {"branch": "feature/x", "body": "", "head_sha": "x"}

    monkeypatch.setattr(GitHubClient, "get_pr_info", info)
    assert not await orch._autopilot_fix("t1", "o", "r", 7, "s1", {"action": "dispatch", "intent_alignment": {"missing": ["Reject 51 items"]}})
    assert fix_env == []


async def test_refused_launch_releases_the_claim(monkeypatch, fix_env):
    from app.agent.orchestrator import AgentOrchestrator
    from app.discord import views

    monkeypatch.setattr(settings, "AUTOPILOT_APPROVE_FIX", True)
    calls = []

    async def refuse(task_id):
        calls.append(task_id)
        return None, "nope"

    monkeypatch.setattr(views, "start_fix", refuse)
    orch = AgentOrchestrator()
    assert not await orch._autopilot_fix("t1", "o", "r", 7, "s1", {"action": "dispatch", "intent_alignment": {"missing": ["Reject 51 items"]}})
    assert not await orch._autopilot_fix("t1", "o", "r", 7, "s1", {"action": "dispatch", "intent_alignment": {"missing": ["Reject 51 items"]}})
    assert calls == ["t1", "t1"]


# ── startup validation ────────────────────────────────────────


def _cfg(**kw):
    base = {"GITHUB_WEBHOOK_SECRET": "real-secret", "GITHUB_TOKEN": "ghp_abc"}
    return Settings(_env_file=None, **{**base, **kw})


def test_startup_accepts_good_config():
    validate_startup(_cfg())
    validate_startup(_cfg(GITHUB_TOKEN="github_pat_x"))
    validate_startup(_cfg(GITHUB_TOKEN="gho_x"))


@pytest.mark.parametrize(
    "kw",
    [
        {"GITHUB_WEBHOOK_SECRET": "dev_secret_change_in_prod"},
        {"GITHUB_WEBHOOK_SECRET": ""},
        {"GITHUB_TOKEN": ""},
        {"GITHUB_TOKEN": "abc123"},
        {"GITHUB_TOKEN": "ghs_wrongkind"},
    ],
)
def test_startup_refuses_bad_config(kw):
    with pytest.raises(RuntimeError, match="Refusing to start"):
        validate_startup(_cfg(**kw))


def test_startup_escape_hatch():
    validate_startup(_cfg(GITHUB_WEBHOOK_SECRET="", GITHUB_TOKEN="", ALLOW_INSECURE_DEV=True))


def test_flag_defaults_are_off():
    cfg = Settings(_env_file=None)
    assert cfg.AUTOPILOT_ANALYZE is False
    assert cfg.AUTOPILOT_APPROVE_FIX is False
    assert cfg.MAX_CONCURRENT_REVIEWS == 2
    assert cfg.ALLOW_INSECURE_DEV is False


async def test_discord_not_ready_defers_fix_then_retry_launches_once(monkeypatch, fix_env, caplog):
    from app.agent.orchestrator import AgentOrchestrator
    from app.discord.bot import bot
    from app.services.task_manager import create_task

    monkeypatch.setattr(settings, "AUTOPILOT_APPROVE_FIX", True)
    db = await get_db()
    await create_task(db, "t1", "o/r", 7, "s1", "HIGH", "dispatch", {"intent_alignment": {"missing": ["Reject 51 items"]}}, {}, "md", "p")
    orch = AgentOrchestrator()
    triage = {"action": "dispatch", "intent_alignment": {"missing": ["Reject 51 items"]}}

    for not_ready in ({"channel": None, "ready": True}, {"channel": object(), "ready": False}):
        monkeypatch.setattr(bot, "channel", not_ready["channel"])
        monkeypatch.setattr(bot, "is_ready", lambda r=not_ready["ready"]: r)
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            assert await orch._autopilot_fix("t1", "o", "r", 7, "s1", triage)
        assert fix_env == []
        assert sum("PR #7" in m and "not ready" in m for m in caplog.messages) == 1
        claims = await (await db.execute("SELECT COUNT(*) FROM auto_fixes")).fetchone()
        assert claims[0] == 0
        task = await (await db.execute("SELECT status FROM tasks WHERE id='t1'")).fetchone()
        assert task["status"] == "pending"
        note = await (await db.execute(
            "SELECT content FROM trace_steps WHERE task_id='t1' ORDER BY id DESC LIMIT 1")).fetchone()
        assert "manual approval" in note["content"]

    monkeypatch.setattr(bot, "channel", object())
    monkeypatch.setattr(bot, "is_ready", lambda: True)
    assert await orch._autopilot_fix("t1", "o", "r", 7, "s1", triage)
    assert await orch._autopilot_fix("t1", "o", "r", 7, "s1", triage)
    assert fix_env == ["t1"]


async def test_health_reports_effective_autopilot_config(monkeypatch):
    monkeypatch.setattr(settings, "AUTOPILOT_ANALYZE", True)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        data = (await client.get("/api/health")).json()
    assert data["autopilot"] == {"analyze": True, "approve_fix": False, "max_concurrent_reviews": 2}
    assert data["discord_ready"] is False
    assert SECRET not in json.dumps(data)


async def test_review_slot_logs_running_count(caplog):
    from app.services.limits import review_slot

    with caplog.at_level(logging.INFO):
        async with review_slot(5):
            pass
    assert "review start PR #5 running=1" in caplog.text
    assert "review end PR #5 running=0" in caplog.text
