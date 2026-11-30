"""A PR with no concrete findings gets no fix: no button, no prompt, no launch from any path."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.agent.composer_prompt import format_review_markdown
from app.agent.orchestrator import AgentOrchestrator
from app.config import settings
from app.database import get_db
from app.discord import views
from app.discord.bot import bot
from app.discord.embeds import build_task_embed
from app.services.findings import (
    NO_FINDINGS_REFUSAL,
    build_findings_prompt,
    concrete_findings,
    has_concrete_findings,
)
from app.services.github_client import GitHubClient
from app.services.task_manager import create_task

CLEAN = {
    "changed_files": ["tests/test_billing.py"],
    "intent_alignment": {"addressed": ["charge works"], "missing": [], "scope_creep": []},
    "blast_radius": {
        "risk_score": 0.07,
        "highest_risk_path": "a -> b",
        "impacted_details": [{"name": "caller_a", "depth": 1, "via": "caller"}],
    },
}
MISSING = {
    **CLEAN,
    "changed_files": ["src/orders.py"],
    "intent_alignment": {"addressed": [], "missing": ["create_order rejects more than 50 items"], "scope_creep": []},
}


def _task(diag, severity="LOW"):
    return {
        "id": "abcdef12-0000", "repo": "o/r", "pr_number": 5, "severity": severity,
        "suggested_fix": "", "diagnosis_json": json.dumps(diag), "jev_confidences": "{}",
    }


def test_definition_of_concrete_findings():
    assert not has_concrete_findings(CLEAN)
    assert has_concrete_findings(MISSING)
    scope = {**CLEAN, "intent_alignment": {"missing": [], "scope_creep": ["README.md"]}}
    assert has_concrete_findings(scope)
    untested = {**CLEAN, "blast_radius": {**CLEAN["blast_radius"], "untested_impacted": ["caller_a"]}}
    assert [f["kind"] for f in concrete_findings(untested)] == ["missing_test"]
    unknown = {**CLEAN, "blast_radius": {**CLEAN["blast_radius"], "coverage_unknown": ["caller_a"]}}
    assert not has_concrete_findings(unknown)  # unknown coverage is not a finding
    assert has_concrete_findings({**CLEAN, "security_findings": ["token logged"]})
    assert has_concrete_findings({**CLEAN, "failed_checks": ["pytest"]})


def test_prompt_is_built_from_findings_only():
    assert build_findings_prompt(CLEAN) == ""
    prompt = build_findings_prompt(MISSING)
    assert "create_order rejects more than 50 items" in prompt
    assert "src/orders.py" in prompt
    assert "No specific defect" not in prompt and "Review the" not in prompt


async def test_craft_prompt_low_uses_findings_not_generic_text():
    from app.services.prompt_crafter import craft_prompt

    text = await craft_prompt(MISSING, {"severity": "LOW", "suggested_fix_approach": "Review the order-processing logic"})
    assert "create_order rejects more than 50 items" in text
    assert "Review the order-processing logic" not in text


def test_clean_embed_says_no_issues_with_same_impacted_count_as_comment():
    embed = build_task_embed(_task(CLEAN))
    assert embed.description == "No issues found."
    blast = next(f.value for f in embed.fields if "Blast radius" in f.name)
    comment = format_review_markdown(CLEAN, {"severity": "LOW"})
    assert "Impacted: 1" in blast and "Impacted: 1 downstream" in comment


def test_findings_embed_keeps_missing_requirement():
    embed = build_task_embed(_task(MISSING, "MEDIUM"))
    assert embed.description != "No issues found."
    assert any("create_order rejects" in f.value for f in embed.fields)


class _Channel:
    def __init__(self):
        self.sent = []

    async def send(self, embed=None, view=None):
        self.sent.append((embed, view))


@pytest.mark.parametrize("diag,buttons", [(CLEAN, ["View Details"]), (MISSING, ["Approve Fix", "Reject", "View Details"])])
async def test_discord_buttons(monkeypatch, diag, buttons):
    channel = _Channel()
    monkeypatch.setattr(bot, "channel", channel)
    await bot.send_task_notification(_task(diag))
    _embed, view = channel.sent[0]
    assert [c.label for c in view.children] == buttons


async def _make(task_id, diag, triage=None):
    await create_task(await get_db(), task_id, "o/r", 7, "s1", "LOW", "dispatch", diag, triage or {}, "md", "")


async def test_autopilot_refuses_without_findings_even_with_flag(monkeypatch):
    monkeypatch.setattr(settings, "AUTOPILOT_APPROVE_FIX", True)
    called = []

    async def start_fix(task_id):
        called.append(task_id)
        return {"agent_id": "a"}, None

    async def info(self, *a):
        called.append("pr_info")
        return {"branch": "tf/run/a", "body": "", "head_sha": "x"}

    monkeypatch.setattr(views, "start_fix", start_fix)
    monkeypatch.setattr(GitHubClient, "get_pr_info", info)
    orch = AgentOrchestrator()
    assert not await orch._autopilot_fix("t1", "o", "r", 7, "s1", {"action": "dispatch"}, CLEAN)
    assert not await orch._autopilot_fix("t1", "o", "r", 7, "s1", {"action": "dispatch"})
    assert called == []


async def test_start_fix_and_relaunch_refuse_without_findings(monkeypatch):
    launched = []

    async def launch(*a, **k):
        launched.append(a)
        return {"agent_id": "a", "model": "m", "branch": "b"}

    monkeypatch.setattr(views.cursor, "launch_on_pull", launch)
    await _make("clean", CLEAN)
    result, reason = await views.start_fix("clean")
    assert result is None and reason == NO_FINDINGS_REFUSAL

    sent = []

    async def send(text, ephemeral=False):
        sent.append(text)

    interaction = SimpleNamespace(followup=SimpleNamespace(send=send))
    await views._relaunch(interaction, "clean")
    assert sent == [NO_FINDINGS_REFUSAL]
    assert launched == []


async def test_chat_launch_refuses_without_findings(monkeypatch):
    from app.discord import conversation

    await _make("clean2", CLEAN)
    task = {"id": "clean2", "repo": "o/r", "pr_number": 7, "diagnosis_json": json.dumps(CLEAN), "triage_json": "{}"}
    assert await conversation._launch(task, {}) == NO_FINDINGS_REFUSAL


async def test_api_accept_refuses_without_findings():
    from app.routes.tasks import StatusUpdate, patch_task

    await _make("clean3", CLEAN)
    with pytest.raises(HTTPException) as err:
        await patch_task("clean3", StatusUpdate(status="accepted"))
    assert err.value.status_code == 409 and err.value.detail == NO_FINDINGS_REFUSAL
    assert (await patch_task("clean3", StatusUpdate(status="dismissed")))["ok"]

    await _make("real", MISSING)
    from app.services.task_manager import update_task_status

    await update_task_status(await get_db(), "real", "dispatched")
    assert (await patch_task("real", StatusUpdate(status="accepted")))["ok"]


async def test_triage_skips_the_narrative_llm_when_clean(monkeypatch):
    class Ans(SimpleNamespace):
        pass

    answers = {
        "severity": Ans(choice="LOW", confidence=0.9), "action": Ans(choice="dispatch", confidence=0.9),
        "is_trivial": Ans(noul=0.0), "is_phantom_pr": Ans(noul=0.0),
        "is_underspecified_issue": Ans(noul=0.0), "touches_auth_security": Ans(noul=0.0), "risk_level": Ans(score=0.0),
    }

    class Jev:
        async def evaluate(self, state=None, questions=None):
            return answers

    class DeepSeek:
        async def chat(self, *a, **k):
            raise AssertionError("narrative LLM must not run without findings")

    orch = AgentOrchestrator()
    orch.jev, orch.deepseek = Jev(), DeepSeek()
    triage = await orch._run_jev_triage("t", dict(CLEAN))
    assert triage["suggested_fix_approach"] == "" and triage["affected_files_priority"] == []
