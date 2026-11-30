"""Merge asks for a second click unless verification passed for the latest commit."""

from __future__ import annotations

import json
from types import SimpleNamespace

import discord
import pytest

from app.config import settings
from app.database import get_db
from app.discord import views
from app.services.task_manager import create_task

OWNER = 42
HEAD1, HEAD2 = "a" * 40, "b" * 40
PARTIAL_MSG = (
    "Verification is Partial for the latest commit:\n"
    "• Still no test: src.admin.dashboard\n"
    "Click Merge again to merge anyway."
)
UNFINISHED_MSG = "Verification hasn't finished for the latest commit. Click Merge again to merge anyway."


class _Response:
    def __init__(self):
        self.sent: list[tuple[str, bool]] = []
        self.done = False

    def is_done(self):
        return self.done

    async def send_message(self, text, ephemeral=False):
        self.sent.append((text, ephemeral))
        self.done = True

    async def defer(self):
        self.done = True

    async def edit_message(self, **_kw):
        self.done = True


_next_id = [1000]


def _click(task_id):
    _next_id[0] += 1
    custom_id = f"prs:merge:{task_id}"
    response = _Response()
    followups: list[str] = []

    async def followup_send(text, ephemeral=False):
        followups.append(text)

    return SimpleNamespace(
        id=_next_id[0],
        type=discord.InteractionType.component,
        data={"custom_id": custom_id},
        user=SimpleNamespace(id=OWNER),
        message=SimpleNamespace(components=[SimpleNamespace(children=[SimpleNamespace(custom_id=custom_id, label="Merge")])]),
        response=response,
        followup=SimpleNamespace(send=followup_send),
        channel=object(),
        followups=followups,
    )


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(settings, "DISCORD_OWNER_ID", str(OWNER))
    views._merge_warned.clear()
    views._busy.clear()
    views._claimed.clear()
    state = SimpleNamespace(head=HEAD1, merges=[])

    async def read_head(repo, pr_number):
        return {"head_sha": state.head, "branch": "tf/x", "url": f"https://github.com/{repo}/pull/{pr_number}"}

    async def merge(owner, repo, pr_num, channel, merge_method="squash"):
        state.merges.append((owner, repo, pr_num))
        return {"merged": True}

    monkeypatch.setattr(views, "_read_head", read_head)
    monkeypatch.setattr(views, "merge_with_conflict_resolution", merge)
    return state


async def _task(task_id, verification=None):
    db = await get_db()
    await create_task(db, task_id, "o/r", 182, "s1", "LOW", "dispatch", {}, {}, "md", "")
    if verification is not None:
        await db.execute("UPDATE tasks SET verification_json = ? WHERE id = ?", (json.dumps(verification), task_id))
        await db.commit()


def _partial(head=HEAD1):
    return {
        "all_resolved": False,
        "remaining_items": ["Still no test: src.admin.dashboard"],
        "resolved_items": [],
        "head_sha": head,
    }


def _passed(head=HEAD1):
    return {"all_resolved": True, "remaining_items": [], "resolved_items": ["Now has a test: src.admin.dashboard"], "head_sha": head}


async def test_partial_first_click_warns_with_remaining_items_second_click_merges(_env):
    await _task("t1", _partial())
    first = _click("t1")
    await views.handle_component(first)
    assert first.response.sent == [(PARTIAL_MSG, True)]
    assert _env.merges == []
    second = _click("t1")
    await views.handle_component(second)
    assert second.response.sent == []  # no warning this time
    assert _env.merges == [("o", "r", 182)]
    assert second.followups == ["✅ PR #182 merged!"]


async def test_removed_caller_is_listed_too(_env):
    v = _partial()
    v["remaining_items"] = ["Caller removed: src.admin.dashboard (review needed)"]
    await _task("t1b", v)
    first = _click("t1b")
    await views.handle_component(first)
    assert "• Caller removed: src.admin.dashboard (review needed)" in first.response.sent[0][0]
    assert _env.merges == []


async def test_passed_first_click_merges(_env):
    await _task("t2", _passed())
    click = _click("t2")
    await views.handle_component(click)
    assert click.response.sent == []
    assert _env.merges == [("o", "r", 182)]


async def test_no_verification_yet_warns_then_merges(_env):
    await _task("t3")
    first = _click("t3")
    await views.handle_component(first)
    assert first.response.sent == [(UNFINISHED_MSG, True)]
    assert _env.merges == []
    await views.handle_component(_click("t3"))
    assert _env.merges == [("o", "r", 182)]


async def test_verification_of_an_older_commit_counts_as_not_finished(_env):
    await _task("t4", _passed(HEAD1))
    _env.head = HEAD2  # a push after the verify run
    click = _click("t4")
    await views.handle_component(click)
    assert click.response.sent == [(UNFINISHED_MSG, True)]
    assert _env.merges == []


async def test_a_new_push_resets_the_confirmation(_env):
    await _task("t5", _partial(HEAD1))
    await views.handle_component(_click("t5"))  # warns for HEAD1
    _env.head = HEAD2  # new push, and its verify run also came back Partial
    db = await get_db()
    await db.execute("UPDATE tasks SET verification_json = ? WHERE id = ?", (json.dumps(_partial(HEAD2)), "t5"))
    await db.commit()
    again = _click("t5")
    await views.handle_component(again)
    assert again.response.sent and again.response.sent[0][0] == PARTIAL_MSG  # asked again, not merged
    assert _env.merges == []
    await views.handle_component(_click("t5"))
    assert _env.merges == [("o", "r", 182)]


async def test_double_click_guard_still_blocks_a_second_merge(_env):
    await _task("t6", _passed())
    views._take("merge:t6")  # a merge for this task is already running
    click = _click("t6")
    await views.handle_component(click)
    assert click.response.sent == [("Already merging this pull request.", True)]
    assert _env.merges == []


async def test_warned_click_leaves_the_buttons_enabled(_env):
    await _task("t7", _partial())
    click = _click("t7")
    await views.handle_component(click)
    # the ack that disables the buttons runs only for a click that goes on to merge
    assert "merge:t7" not in views._busy
    assert click.response.sent[0][1] is True


def test_merge_warning_pure():
    assert views.merge_warning(_passed(HEAD1), HEAD1) is None
    assert views.merge_warning(_passed(HEAD1), None) is None  # head lookup failed: trust the stored result
    assert views.merge_warning({"all_resolved": True, "remaining_items": []}, HEAD1) is None  # stored before heads were recorded
    assert "New problems were detected." in views.merge_warning(
        {"all_resolved": False, "remaining_items": [], "head_sha": HEAD1}, HEAD1
    )


async def test_errored_verification_warns_then_merges(_env):
    await _task("t8", {"errored": True, "all_resolved": False, "head_sha": HEAD1, "remaining_items": []})
    first = _click("t8")
    await views.handle_component(first)
    assert first.response.sent == [
        ("Verification errored for the latest commit. Click Merge again to merge anyway.", True)
    ]
    assert _env.merges == []
    await views.handle_component(_click("t8"))
    assert _env.merges == [("o", "r", 182)]


def test_errored_result_of_an_older_commit_counts_as_not_finished():
    errored = {"errored": True, "all_resolved": False, "head_sha": HEAD1}
    assert views.merge_warning(errored, HEAD2) == UNFINISHED_MSG
    assert "errored" in views.merge_warning(errored, HEAD1)
