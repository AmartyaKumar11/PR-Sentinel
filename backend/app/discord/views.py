"""Approve / review buttons. Task id is in the button custom_id."""

from __future__ import annotations

import asyncio
import logging
import re

import discord

from app.config import settings
from app.database import get_db
from app.services.blast_radius import impacted_callers, untested_and_unknown
from app.services.findings import NO_FINDINGS_REFUSAL, has_concrete_findings
from app.services.cursor_client import cursor, format_progress, launch_refusal, model_label
from app.services.github_client import GitHubClient, is_merge_conflict
from app.services.task_manager import (
    accept_task,
    get_pending,
    get_task,
    update_task_status,
)

logger = logging.getLogger(__name__)

_PR_URL = re.compile(r"github\.com/([^/]+)/([^/]+)/pull/(\d+)")
MAX_ATTEMPTS = 3
_conflict_tasks: set = set()


def append_prompt_history(raw, attempt: int, prompt: str, summary: str) -> str:
    """Keep the prompt we are about to replace."""
    import json

    try:
        existing = json.loads(raw or "[]")
    except json.JSONDecodeError:
        existing = []
    if not isinstance(existing, list):
        existing = []
    existing.append({
        "attempt": attempt,
        "prompt": prompt or "",
        "gate_result": summary or "",
    })
    return json.dumps(existing)


def refining_message(attempt: int) -> str | None:
    """Discord line for the next try. None means the user can see the failure."""
    if attempt >= MAX_ATTEMPTS:
        return None
    return f"🔄 Refining fix (attempt {attempt + 1}/{MAX_ATTEMPTS})..."


async def owner_only(interaction: discord.Interaction) -> bool:
    if interaction.user.id != int(settings.DISCORD_OWNER_ID):
        await interaction.response.send_message(
            "Only the repo owner can do this.", ephemeral=True
        )
        return False
    return True


def parse_pr_url(url: str) -> tuple[str, str, int] | None:
    match = _PR_URL.search(url or "")
    if not match:
        return None
    return match.group(1), match.group(2), int(match.group(3))


def pr_url_for_task(task: dict | None) -> str | None:
    """The developer's pull request. Agent runs do not open a second one."""
    if not task:
        return None
    if task.get("pr_url"):
        return task["pr_url"]
    repo = task.get("repo")
    number = task.get("pr_number")
    if repo and number:
        return f"https://github.com/{repo}/pull/{number}"
    return None


def _tag(view: discord.ui.View, task_id: str) -> None:
    for child in view.children:
        label = getattr(child, "label", "") or ""
        slug = label.split()[0].lower()
        child.custom_id = f"prs:{slug}:{task_id}"[:100]


_claimed: set[int] = set()
_override_ready: set[str] = set()
_busy: set[str] = set()
_GUARDED = {"Approve Fix", "Analyze with PR Sentinel", "Merge", "Merge Anyway", "Re-run Agent"}


def component_parts(custom_id: str) -> tuple[str, str]:
    parts = (custom_id or "").split(":", 2)
    if len(parts) != 3 or parts[0] != "prs" or not parts[1] or not parts[2]:
        return "", ""
    return parts[1], parts[2]


def claim_interaction(interaction: discord.Interaction) -> bool:
    """One click must launch once. The view callback and the fallback listener both call in."""
    if interaction.id in _claimed or interaction.response.is_done():
        return False
    _claimed.add(interaction.id)
    return True


def _component_label(interaction: discord.Interaction) -> str:
    custom_id = (interaction.data or {}).get("custom_id")
    message = interaction.message
    if not message or not custom_id:
        return ""
    for row in message.components:
        for child in getattr(row, "children", ()) or ():
            if getattr(child, "custom_id", None) == custom_id:
                return child.label or ""
    return ""


def _pr_url_from_message(interaction: discord.Interaction) -> str | None:
    message = interaction.message
    if not message:
        return None
    for embed in message.embeds:
        for field in embed.fields:
            if field.name == "Pull Request" and field.value:
                return field.value
    return None


async def _disable_buttons(interaction: discord.Interaction) -> None:
    message = interaction.message
    if not message or not message.components:
        return
    try:
        view = discord.ui.View.from_message(message, timeout=None)
        for child in view.children:
            child.disabled = True
        await message.edit(view=view)
    except Exception:
        logger.exception("could not disable discord buttons")


def _take(key: str) -> bool:
    if key in _busy:
        return False
    _busy.add(key)
    return True


def _release(key: str) -> None:
    _busy.discard(key)


async def _reserve(label: str, entity_id: str) -> str | None:
    """None means this click may proceed. The action is reserved."""
    if label == "Approve Fix":
        task = await get_task(await get_db(), entity_id)
        if task and task.get("status") in ("accepted", "in_progress"):
            return "Already approved — agent is running."
        if task and task.get("cursor_agent_id"):
            return "Agent already launched."
        if not _take(f"approve:{entity_id}"):
            return "Already approved — agent is running."
        return None
    if label == "Analyze with PR Sentinel":
        if not await get_pending(await get_db(), entity_id):
            return "Already analyzed."
        if not _take(f"analyze:{entity_id}"):
            return "Already analyzed."
        return None
    if label in ("Merge", "Merge Anyway"):
        if not _take(f"merge:{entity_id}"):
            return "Already merging this pull request."
        return None
    if label == "Re-run Agent":
        task = await get_task(await get_db(), entity_id)
        if task and task.get("cursor_agent_id"):
            try:
                state = await cursor.get_run_status(task["cursor_agent_id"])
                if state.get("status") == "running":
                    return "Agent already launched."
            except Exception:
                logger.warning("rerun status check failed", exc_info=True)
        if not _take(f"rerun:{entity_id}"):
            return "Agent already launched."
        return None
    return None


def _busy_key(label: str, entity_id: str) -> str:
    if label == "Approve Fix":
        return f"approve:{entity_id}"
    if label == "Analyze with PR Sentinel":
        return f"analyze:{entity_id}"
    if label in ("Merge", "Merge Anyway"):
        return f"merge:{entity_id}"
    return f"rerun:{entity_id}"


async def _ack_disable(interaction: discord.Interaction) -> None:
    """Disable the buttons as the interaction acknowledgement."""
    message = interaction.message
    if message and message.components:
        try:
            view = discord.ui.View.from_message(message, timeout=None)
            for child in view.children:
                child.disabled = True
            await interaction.response.edit_message(view=view)
            return
        except Exception:
            logger.warning("could not disable buttons on ack", exc_info=True)
    if not interaction.response.is_done():
        await interaction.response.defer()


async def _run_button(interaction: discord.Interaction, work, label: str = "", entity_id: str = "") -> None:
    """Ack the click, then do the work. A second click does not start a second action."""
    if not await owner_only(interaction):
        return
    guarded = label in _GUARDED
    if guarded:
        blocked = await _reserve(label, entity_id)
        if blocked:
            await interaction.response.send_message(blocked, ephemeral=True)
            return
        await _ack_disable(interaction)
    else:
        await interaction.response.defer()
    try:
        await work()
    except Exception as exc:
        logger.exception("discord button failed")
        if guarded:
            _release(_busy_key(label, entity_id))
        await interaction.followup.send(f"⚠️ Failed: {exc}", ephemeral=True)
        return
    if not guarded and label != "View Details":
        await _disable_buttons(interaction)


class DetailsOnlyView(discord.ui.View):
    """A clean review: View Details and nothing else. No Approve Fix, no path to a fix."""

    def __init__(self, task_id: str):
        super().__init__(timeout=None)
        self.task_id = task_id
        _tag(self, task_id)

    @discord.ui.button(label="View Details", style=discord.ButtonStyle.blurple, emoji="📋")
    async def details(self, interaction: discord.Interaction, button: discord.ui.Button):
        await handle_component(interaction)


class ApprovalView(discord.ui.View):
    def __init__(self, task_id: str, repo: str, pr_number: int):
        super().__init__(timeout=None)
        self.task_id = task_id
        self.repo = repo
        self.pr_number = pr_number
        _tag(self, task_id)

    @discord.ui.button(label="Approve Fix", style=discord.ButtonStyle.green, emoji="✅")
    async def approve(self, interaction: discord.Interaction, button: discord.ui.Button):
        await handle_component(interaction)

    @discord.ui.button(label="Reject", style=discord.ButtonStyle.red, emoji="❌")
    async def reject(self, interaction: discord.Interaction, button: discord.ui.Button):
        await handle_component(interaction)

    @discord.ui.button(label="View Details", style=discord.ButtonStyle.blurple, emoji="📋")
    async def details(self, interaction: discord.Interaction, button: discord.ui.Button):
        await handle_component(interaction)

async def _edit_or_send(msg, channel, content: str):
    if msg is not None:
        try:
            await msg.edit(content=content)
            return
        except Exception:
            logger.warning("progress edit failed", exc_info=True)
    await channel.send(content)


async def _read_head(repo: str, pr_number: int) -> dict:
    owner, name = repo.split("/", 1)
    github = GitHubClient()
    try:
        info = await github.get_pr_info(owner, name, int(pr_number))
    finally:
        await github.close()
    info["url"] = f"https://github.com/{repo}/pull/{int(pr_number)}"
    return info


def _no_push_gate() -> dict:
    return {
        "passed": False,
        "verdict": "failed",
        "ci_status": "no_ci",
        "summary": "Agent finished without pushing a commit to the branch.",
        "requirement_alignment": {},
        "diff_sanity": {},
    }


async def monitor_agent(agent_id: str, channel, task_id: str) -> None:
    """Poll until the cloud agent finishes. One Discord message, edited in place."""
    from app.discord.bot import bot

    pr_number = "?"
    attempt = 1
    current_agent_id = agent_id
    before_sha = ""
    branch = ""
    pr_url = ""
    try:
        task = await get_task(await get_db(), task_id)
        if task and task.get("pr_number") is not None:
            pr_number = task["pr_number"]
            pr_url = f"https://github.com/{task['repo']}/pull/{pr_number}"
            try:
                info = await _read_head(task["repo"], int(pr_number))
                before_sha = info.get("head_sha") or task.get("head_sha") or ""
                branch = info.get("branch") or ""
                pr_url = info["url"]
            except Exception:
                logger.warning("head sha lookup failed", exc_info=True)
                before_sha = task.get("head_sha") or ""
        if task and task.get("fix_attempts"):
            attempt = int(task["fix_attempts"])
    except Exception:
        logger.warning("progress pr lookup failed", exc_info=True)
    msg = None
    try:
        msg = await channel.send(f"🔧 **Agent working on PR #{pr_number}**\nStatus: starting")
    except Exception:
        logger.exception("progress message failed")

    failures = 0
    max_failures = 10
    while failures < max_failures:
        await asyncio.sleep(15)
        try:
            status = await cursor.get_run_status(current_agent_id)
            failures = 0
        except Exception as exc:
            failures += 1
            logger.exception("cursor status failed agent=%s (%s/%s)", current_agent_id, failures, max_failures)
            if failures >= max_failures:
                await _edit_or_send(
                    msg,
                    channel,
                    f"⚠️ Lost contact with agent `{current_agent_id}` "
                    f"after {max_failures} failed checks. "
                    f"Last error: {exc}\n"
                    f"Check cursor.com/agents for its status.",
                )
                return
            continue
        state = status.get("status")
        if state == "completed":
            task = await get_task(await get_db(), task_id)
            if not task or task.get("pr_number") is None:
                await bot.send_agent_complete(task_id, status, message=msg)
                return
            try:
                info = await _read_head(task["repo"], int(task["pr_number"]))
            except Exception:
                logger.exception("head sha after agent failed task=%s", task_id)
                info = {"head_sha": before_sha, "branch": branch, "url": pr_url}
            status["pr_url"] = status.get("pr_url") or info.get("url") or pr_url
            status["branch"] = info.get("branch") or branch
            status["pushed_to_pr"] = task["pr_number"]
            if before_sha and info.get("head_sha") == before_sha:
                gate = _no_push_gate()
            else:
                try:
                    gate = await _store_gate(task_id, status)
                except Exception as exc:
                    logger.exception("quality gate failed task=%s", task_id)
                    gate = {
                        "passed": False,
                        "verdict": "failed",
                        "ci_status": "failed",
                        "summary": f"Quality gate failed: {exc}",
                    }
            if gate.get("passed"):
                await bot.send_gate_result(task_id, status, gate, message=msg)
                return
            notice = refining_message(attempt)
            if notice:
                launched = await _launch_retry(channel, task_id, status, gate, attempt, notice)
                if launched:
                    attempt += 1
                    current_agent_id = launched
                    failures = 0
                    if info.get("head_sha"):
                        before_sha = info["head_sha"]
                    continue
            await _send_exhausted(channel, task_id, status, gate)
            return
        if state in ("failed", "cancelled", "expired"):
            await _edit_or_send(
                msg,
                channel,
                f"⚠️ Agent `{current_agent_id}` {state}."
                f"\n{status.get('result_text') or status.get('last_activity') or 'No details.'}",
            )
            return
        if msg is not None:
            shown = dict(status)
            if pr_url:
                shown["pr_url"] = shown.get("pr_url") or pr_url
            if branch and not shown.get("branch"):
                shown["branch"] = branch
            try:
                await msg.edit(content=format_progress(pr_number, shown))
            except Exception:
                logger.warning("progress edit failed", exc_info=True)


class AnalyzeView(discord.ui.View):
    def __init__(self, pending_id: str):
        super().__init__(timeout=None)
        self.pending_id = pending_id
        _tag(self, pending_id)

    @discord.ui.button(label="Analyze with PR Sentinel", style=discord.ButtonStyle.green, emoji="🔍")
    async def analyze(self, interaction: discord.Interaction, button: discord.ui.Button):
        await handle_component(interaction)


class ReviewView(discord.ui.View):
    def __init__(self, task_id: str, pr_url: str | None = None):
        super().__init__(timeout=None)
        self.task_id = task_id
        self.pr_url = pr_url
        _tag(self, task_id)

    @discord.ui.button(label="Merge", style=discord.ButtonStyle.green, emoji="🔀")
    async def merge(self, interaction: discord.Interaction, button: discord.ui.Button):
        await handle_component(interaction)

    @discord.ui.button(label="Reject Fix", style=discord.ButtonStyle.red, emoji="🚫")
    async def reject_fix(self, interaction: discord.Interaction, button: discord.ui.Button):
        await handle_component(interaction)

    @discord.ui.button(label="Re-run Agent", style=discord.ButtonStyle.blurple, emoji="🔄")
    async def rerun(self, interaction: discord.Interaction, button: discord.ui.Button):
        await handle_component(interaction)


class OverrideView(discord.ui.View):
    """Shown only after every automatic retry has failed."""

    def __init__(self, task_id: str, pr_url: str | None = None):
        super().__init__(timeout=None)
        self.task_id = task_id
        self.pr_url = pr_url
        self.confirmed = False
        _tag(self, task_id)

    @discord.ui.button(label="Override & Merge", style=discord.ButtonStyle.green, emoji="⚠️")
    async def override(self, interaction: discord.Interaction, button: discord.ui.Button):
        await handle_component(interaction)

    @discord.ui.button(label="Dismiss", style=discord.ButtonStyle.red, emoji="🗑️")
    async def dismiss(self, interaction: discord.Interaction, button: discord.ui.Button):
        await handle_component(interaction)


class FailedGateView(discord.ui.View):
    def __init__(self, task_id: str, pr_url: str | None = None):
        super().__init__(timeout=None)
        self.task_id = task_id
        self.pr_url = pr_url
        self.confirmed = False
        _tag(self, task_id)

    @discord.ui.button(label="Re-run Agent", style=discord.ButtonStyle.blurple, emoji="🔄")
    async def rerun(self, interaction: discord.Interaction, button: discord.ui.Button):
        await handle_component(interaction)

    @discord.ui.button(label="Override & Merge", style=discord.ButtonStyle.green, emoji="⚠️")
    async def override(self, interaction: discord.Interaction, button: discord.ui.Button):
        await handle_component(interaction)

    @discord.ui.button(label="Dismiss", style=discord.ButtonStyle.red, emoji="🗑️")
    async def dismiss(self, interaction: discord.Interaction, button: discord.ui.Button):
        await handle_component(interaction)


class PartialGateView(discord.ui.View):
    def __init__(self, task_id: str, pr_url: str | None = None):
        super().__init__(timeout=None)
        self.task_id = task_id
        self.pr_url = pr_url
        _tag(self, task_id)

    @discord.ui.button(label="Merge Anyway", style=discord.ButtonStyle.green, emoji="🔀")
    async def merge(self, interaction: discord.Interaction, button: discord.ui.Button):
        await handle_component(interaction)

    @discord.ui.button(label="Re-run Agent", style=discord.ButtonStyle.blurple, emoji="🔄")
    async def rerun(self, interaction: discord.Interaction, button: discord.ui.Button):
        await handle_component(interaction)

    @discord.ui.button(label="Dismiss", style=discord.ButtonStyle.red, emoji="🗑️")
    async def dismiss(self, interaction: discord.Interaction, button: discord.ui.Button):
        await handle_component(interaction)


async def handle_component(interaction: discord.Interaction) -> None:
    """Answer a button even when the in-memory view was lost."""
    if interaction.type != discord.InteractionType.component:
        return
    slug, entity_id = component_parts((interaction.data or {}).get("custom_id") or "")
    if not slug:
        return
    if not claim_interaction(interaction):
        return
    label = _component_label(interaction)
    logger.info("discord component %s %s", label or slug, entity_id)
    if label == "Override & Merge":
        await _override_click(interaction, entity_id)
        return
    # Before _run_button: its ack would disable the buttons, and a warned click must leave Merge usable.
    if label == "Merge" and not await _merge_confirmed(interaction, entity_id):
        return

    async def work():
        await _dispatch_label(label, entity_id, interaction)

    await _run_button(interaction, work, label, entity_id)


async def _dispatch_label(label: str, entity_id: str, interaction: discord.Interaction) -> None:
    if label == "Approve Fix":
        await _approve_fix(interaction, entity_id)
    elif label == "Reject":
        await _dismiss(interaction, entity_id)
    elif label == "View Details":
        await _show_details(interaction, entity_id)
    elif label == "Analyze with PR Sentinel":
        await _analyze_pending(interaction, entity_id)
    elif label in ("Merge", "Merge Anyway"):
        await _merge_pr(interaction, entity_id)
    elif label == "Reject Fix":
        parsed = parse_pr_url(_pr_url_from_message(interaction) or "")
        if parsed:
            await GitHubClient().close_pr(*parsed)
        await interaction.followup.send(
            "Fix PR closed. Task re-dispatched for manual fix.", ephemeral=True
        )
    elif label == "Re-run Agent":
        await _relaunch(interaction, entity_id)
    elif label == "Dismiss":
        await _dismiss(interaction, entity_id)
    else:
        await interaction.followup.send(f"Unknown button: {label or 'unlabeled'}", ephemeral=True)


_merge_warned: set[tuple[str, str]] = set()  # (task id, head sha): the first Merge click was answered with a warning


def merge_warning(verification: dict | None, head_sha: str | None) -> str | None:
    """Why the first Merge click must be confirmed. None means verification passed for the latest commit."""
    stale = bool(verification) and bool(head_sha) and verification.get("head_sha") not in (None, "", head_sha)
    if not verification or stale:
        return "Verification hasn't finished for the latest commit. Click Merge again to merge anyway."
    if verification.get("errored"):
        return "Verification errored for the latest commit. Click Merge again to merge anyway."
    if verification.get("all_resolved"):
        return None
    items =[str(i) for i in verification.get("remaining_items") or []] or ["New problems were detected."]
    return (
        "Verification is Partial for the latest commit:\n"
        + "\n".join(f"• {i}" for i in items)
        + "\nClick Merge again to merge anyway."
    )


async def _merge_confirmed(interaction: discord.Interaction, task_id: str) -> bool:
    """True when this Merge click may go on. Otherwise the warning was sent and the next click confirms.

    The confirmation is per task and per head SHA, so a new push asks again.
    """
    if not await owner_only(interaction):
        return False
    task = await get_task(await get_db(), task_id)
    head = None
    if task and task.get("pr_number") is not None:
        try:
            head = (await _read_head(task["repo"], int(task["pr_number"]))).get("head_sha") or None
        except Exception:
            logger.warning("head lookup before merge failed", exc_info=True)
    warning = merge_warning(json_loads((task or {}).get("verification_json")) or None, head)
    if warning is None:
        return True
    key = (task_id, head or "")
    if key in _merge_warned:
        _merge_warned.discard(key)
        return True
    _merge_warned.add(key)
    await interaction.response.send_message(warning, ephemeral=True)
    return False


async def _override_click(interaction: discord.Interaction, entity_id: str) -> None:
    if not await owner_only(interaction):
        return
    task = await get_task(await get_db(), entity_id)
    parsed = parse_pr_url(pr_url_for_task(task) or "")
    if entity_id not in _override_ready:
        _override_ready.add(entity_id)
        number = parsed[2] if parsed else "?"
        await interaction.response.send_message(
            f"Are you sure? This will merge PR #{number}. Click Override & Merge again to confirm.",
            ephemeral=True,
        )
        return
    await _run_button(interaction, lambda: _merge_pr(interaction, entity_id), "Merge", entity_id)


async def start_fix(task_id: str) -> tuple[dict | None, str | None]:
    """The Approve Fix path: accept, launch, store agent id and fix_attempts=1.

    Returns (result, None) on success or (None, reason) when the launch is refused.
    """
    db = await get_db()
    task = await get_task(db, task_id)
    if not task:
        return None, "Task not found."
    if not has_concrete_findings(task.get("diagnosis_json"), task.get("triage_json")):
        return None, NO_FINDINGS_REFUSAL
    await accept_task(db, task_id)
    result = await cursor.launch_on_pull(
        task["repo"], int(task["pr_number"]), task.get("composer_prompt") or ""
    )
    reason = launch_refusal(result)
    if reason is not None:
        return None, f"Can't launch agent — {reason}"
    await db.execute(
        "UPDATE tasks SET cursor_agent_id = ?, fix_attempts = ? WHERE id = ?",
        (result["agent_id"], 1, task_id),
    )
    await db.commit()
    return result, None


async def _approve_fix(interaction: discord.Interaction, task_id: str) -> None:
    result, reason = await start_fix(task_id)
    if result is None:
        text = reason or "Failed."
        await interaction.followup.send(
            text if text == "Task not found." else f"⚠️ {text}", ephemeral=True
        )
        return
    text = (
        f"🚀 Cursor Cloud Agent launched!\n"
        f"**Agent ID:** `{result['agent_id']}`\n"
        f"**Model:** {model_label(result['model'])}\n"
        f"**Branch:** `{result['branch']}`\n"
        f"**PR:** {result.get('pr_url') or 'not yet'}\n\n"
        f"Use `/status` to check progress, `/stop` to cancel."
    )
    if result.get("note"):
        text += f"\n{result['note']}"
    await interaction.followup.send(text)
    asyncio.create_task(monitor_agent(result["agent_id"], interaction.channel, task_id))


async def _show_details(interaction: discord.Interaction, task_id: str) -> None:
    db = await get_db()
    task = await get_task(db, task_id)
    diag = json_loads((task or {}).get("diagnosis_json"))
    missing = (diag.get("intent_alignment") or {}).get("missing") or []
    creep = (diag.get("intent_alignment") or {}).get("scope_creep") or []
    blast = diag.get("blast_radius") or {}
    lines = ["**Missing requirements:**"]
    lines += [f"  ⚠️ {m}" for m in missing] or ["  none"]
    lines.append("\n**Scope creep:**")
    lines += [f"  🔀 {s}" for s in creep] or ["  none"]
    lines.append(f"\n**Blast radius:** risk {blast.get('risk_score', 0):.2f}")
    lines.append(f"**Path:** `{blast.get('highest_risk_path') or 'N/A'}`")
    untested_names, unknown_names = untested_and_unknown(blast)
    untested = ", ".join(untested_names) or ("none confirmed" if unknown_names else "all covered")
    lines.append(f"**Impacted:** {len(impacted_callers(blast))} downstream dependents")
    lines.append(f"**Untested:** {untested}")
    if unknown_names:
        lines.append(f"**Coverage unknown:** {', '.join(unknown_names)}")
    await interaction.followup.send("\n".join(lines), ephemeral=True)


async def _analyze_pending(interaction: discord.Interaction, pending_id: str) -> None:
    db = await get_db()
    pending = await get_pending(db, pending_id)
    if not pending:
        await interaction.followup.send("This PR is no longer waiting for analysis.", ephemeral=True)
        return
    from app.routes.webhook import start_analysis

    if not await start_analysis(pending_id):
        await interaction.followup.send("This PR is no longer waiting for analysis.", ephemeral=True)
        return
    await interaction.followup.send(f"🔍 Analyzing PR #{pending['pr_number']}...")


def conflict_prompt(branch: str) -> str:
    """Tell the agent to rebase this branch. The pull request already exists."""
    return (
        f"The PR branch {branch} has merge conflicts with main. "
        "Your job is to resolve them.\n\n"
        "Steps:\n"
        "1. Fetch the latest main: git fetch origin main\n"
        "2. Rebase onto main: git rebase origin/main\n"
        "3. For each conflict:\n"
        "   - Keep the PR's changes (the fix) over main's version\n"
        "   - If both sides added different code to the same area, "
        "keep BOTH — the PR's fix AND main's existing code\n"
        "   - Never delete code that exists on main unless the PR's "
        "fix explicitly replaces it\n"
        "4. After resolving all conflicts: git rebase --continue\n"
        f"5. Force push to the PR branch: git push --force origin {branch}\n"
        "6. Run the test suite to make sure nothing broke: pytest tests/ -v\n\n"
        "Do NOT create a new branch. Do NOT open a new PR. "
        f"Push the resolved result to {branch}."
    )


async def _settle_branch_update(github: GitHubClient, owner: str, repo: str, pr_number: int, old_sha: str) -> None:
    """GitHub applies update-branch in the background. Wait until the head moves."""
    for _ in range(4):
        await asyncio.sleep(3)
        info = await github.get_pr_info(owner, repo, pr_number)
        sha = info.get("head_sha") or ""
        if (sha and sha != old_sha) or info.get("mergeable") is True:
            return


async def _remember_agent(owner: str, repo: str, pr_number: int, agent_id: str) -> None:
    db = await get_db()
    await db.execute(
        "UPDATE tasks SET cursor_agent_id = ? "
        "WHERE repo = ? AND pr_number = ? AND status NOT IN ('resolved', 'dismissed', 'error')",
        (agent_id, f"{owner}/{repo}", pr_number),
    )
    await db.commit()


async def monitor_conflict_resolution(agent_id: str, owner: str, repo: str, pr_number: int, channel) -> None:
    """Poll the conflict agent, then merge the same pull request. No quality gate."""
    failures = 0
    while failures < 10:
        await asyncio.sleep(15)
        try:
            status = await cursor.get_run_status(agent_id)
            failures = 0
        except Exception as exc:
            failures += 1
            logger.exception("conflict agent status failed agent=%s", agent_id)
            if failures >= 10:
                await channel.send(
                    f"⚠️ Lost contact with the conflict-resolution agent `{agent_id}`. Last error: {exc}"
                )
            continue
        state = status.get("status")
        if state == "completed":
            await asyncio.sleep(5)
            github = GitHubClient()
            try:
                result = await github.merge_pr_safe(owner, repo, pr_number, ignore_mergeable=True)
            finally:
                await github.close()
            if result.get("merged"):
                await channel.send(f"✅ Conflicts resolved and PR #{pr_number} merged!")
            else:
                detail = (result.get("message") or "unknown error")[:200]
                await channel.send(
                    f"❌ Merge still failing after conflict resolution: {detail}\nManual merge required."
                )
            return
        if state in ("failed", "cancelled", "expired"):
            await channel.send("❌ Agent couldn't resolve conflicts. Manual intervention needed.")
            return
    return


_merge_locks: dict[str, asyncio.Lock] = {}


def _merge_lock(owner: str, repo: str) -> asyncio.Lock:
    """Per-repo. In-process, so this assumes a single uvicorn worker."""
    return _merge_locks.setdefault(f"{owner}/{repo}".lower(), asyncio.Lock())


async def merge_with_conflict_resolution(
    owner: str, repo: str, pr_number: int, channel, merge_method: str = "squash"
) -> dict:
    """Serialize merges per repo, so the next one sees the updated base."""
    async with _merge_lock(owner, repo):
        return await _merge_with_conflict_resolution(owner, repo, pr_number, channel, merge_method)


async def _merge_with_conflict_resolution(
    owner: str, repo: str, pr_number: int, channel, merge_method: str = "squash"
) -> dict:
    """Merge. A stale base is updated in place. A real conflict goes to the agent on the same branch."""
    github = GitHubClient()
    try:
        result = await github.merge_pr_safe(owner, repo, pr_number, merge_method)
        if result.get("merged") or not is_merge_conflict(result):
            return result
        if channel is None:
            return result
        await channel.send("🔄 Resolving conflicts...")
        updated = await github.update_branch(owner, repo, pr_number)
        if updated.get("ok"):
            await _settle_branch_update(github, owner, repo, pr_number, updated.get("head_sha") or "")
            result = await github.merge_pr_safe(
                owner, repo, pr_number, merge_method, ignore_mergeable=True
            )
            if result.get("merged"):
                await channel.send("✅ Rebased and merged!")
                return {**result, "announced": True}
        await channel.send("⚠️ Auto-rebase failed — launching agent to resolve conflicts...")
        info = await github.get_pr_info(owner, repo, pr_number)
        branch = info.get("branch") or ""
        if not branch:
            await channel.send("❌ Merge still failing after conflict resolution: PR has no head branch.\nManual merge required.")
            return {"merged": False, "announced": True, "message": "PR has no head branch"}
        try:
            launched = await cursor.launch_agent(
                f"{owner}/{repo}",
                conflict_prompt(branch),
                branch=branch,
            )
        except Exception as exc:
            logger.exception("conflict agent launch failed pr=%s", pr_number)
            await channel.send(
                f"❌ Merge still failing after conflict resolution: {str(exc)[:200]}\nManual merge required."
            )
            return {"merged": False, "announced": True, "message": str(exc)}
        try:
            await _remember_agent(owner, repo, pr_number, launched["agent_id"])
        except Exception:
            logger.warning("could not store conflict agent id", exc_info=True)
        task = asyncio.create_task(
            monitor_conflict_resolution(launched["agent_id"], owner, repo, pr_number, channel)
        )
        _conflict_tasks.add(task)
        task.add_done_callback(_conflict_tasks.discard)
        return {"merged": False, "announced": True, "message": "agent resolving conflicts", "agent_id": launched["agent_id"]}
    finally:
        await github.close()


async def _merge_pr(interaction: discord.Interaction, task_id: str) -> None:
    task = await get_task(await get_db(), task_id)
    parsed = parse_pr_url(pr_url_for_task(task) or "")
    if not parsed:
        await interaction.followup.send("No PR URL available.", ephemeral=True)
        return
    owner, repo, pr_num = parsed
    result = await merge_with_conflict_resolution(owner, repo, pr_num, interaction.channel)
    if result.get("announced"):
        return
    if result.get("merged"):
        await interaction.followup.send(f"✅ PR #{pr_num} merged!")
    else:
        await interaction.followup.send(f"❌ Merge failed: {result.get('message', 'unknown error')}")


async def _relaunch(interaction: discord.Interaction, task_id: str) -> None:
    db = await get_db()
    task = await get_task(db, task_id)
    if not task:
        await interaction.followup.send("Task not found.", ephemeral=True)
        return
    if not has_concrete_findings(task.get("diagnosis_json"), task.get("triage_json")):
        await interaction.followup.send(NO_FINDINGS_REFUSAL, ephemeral=True)
        return
    result = await cursor.launch_on_pull(
        task["repo"], int(task["pr_number"]), task.get("composer_prompt") or ""
    )
    reason = launch_refusal(result)
    if reason is not None:
        await interaction.followup.send(f"⚠️ Can't launch agent — {reason}", ephemeral=True)
        return
    await db.execute(
        "UPDATE tasks SET cursor_agent_id = ? WHERE id = ?",
        (result["agent_id"], task_id),
    )
    await db.commit()
    text = f"🔄 Re-launched agent `{result['agent_id']}` with model {model_label(result['model'])}"
    if result.get("note"):
        text += f"\n{result['note']}"
    await interaction.followup.send(text)
    asyncio.create_task(monitor_agent(result["agent_id"], interaction.channel, task_id))


async def _dismiss(interaction: discord.Interaction, task_id: str) -> None:
    try:
        await update_task_status(await get_db(), task_id, "dismissed")
    except ValueError as exc:
        await interaction.followup.send(str(exc), ephemeral=True)
        return
    await interaction.followup.send("Task dismissed.", ephemeral=True)


async def _launch_retry(channel, task_id: str, status: dict, gate: dict, attempt: int, notice: str) -> str | None:
    """Start the next agent. Returns the new agent id, or None if the launch itself failed."""
    from app.services.llm_client import LLMClient
    from app.services.retry_diagnostics import build_fallback_retry_prompt, build_retry_prompt

    db = await get_db()
    task = await get_task(db, task_id)
    if not task:
        return None
    pr_url = f"https://github.com/{task['repo']}/pull/{task['pr_number']}"
    try:
        retry_prompt = await build_retry_prompt(task_id, gate, pr_url, LLMClient())
    except Exception as exc:
        logger.exception("retry diagnosis failed task=%s", task_id)
        retry_prompt = build_fallback_retry_prompt(
            gate,
            task.get("composer_prompt") or "",
            json_loads(task.get("diagnosis_json")),
        )
        await channel.send(
            f"⚠️ Detailed analysis failed ({str(exc)[:100]}), retrying with simplified feedback..."
        )
    await channel.send(notice)
    try:
        result = await cursor.launch_on_pull(task["repo"], int(task["pr_number"]), retry_prompt)
    except Exception:
        logger.exception("retry launch failed task=%s", task_id)
        return None
    if launch_refusal(result) is not None:
        logger.warning("retry launch refused task=%s", task_id)
        return None
    next_attempt = attempt + 1
    history = append_prompt_history(
        task.get("prompt_history"),
        attempt,
        task.get("composer_prompt") or "",
        gate.get("summary") or "",
    )
    await db.execute(
        "UPDATE tasks SET cursor_agent_id = ?, fix_attempts = ?, prompt_history = ?, composer_prompt = ? WHERE id = ?",
        (result["agent_id"], next_attempt, history, retry_prompt, task_id),
    )
    await db.commit()
    return result["agent_id"]


async def _send_exhausted(channel, task_id: str, status: dict, gate: dict) -> None:
    summary = gate.get("summary") or "unknown"
    await channel.send(
        f"⚠️ Fix didn't pass after {MAX_ATTEMPTS} attempts.\n**Last issue:** {summary}"
    )
    await channel.send(
        "You can override and merge, or dismiss.",
        view=OverrideView(task_id=task_id, pr_url=status.get("pr_url")),
    )


async def _store_gate(task_id: str, status: dict) -> dict:
    import json

    from app.services.quality_gate import validate

    db = await get_db()
    task = await get_task(db, task_id)
    parsed = parse_pr_url(pr_url_for_task(task) or "")
    if not parsed:
        raise RuntimeError("Fix PR URL is missing")
    diag = json_loads((task or {}).get("diagnosis_json"))
    github = GitHubClient()
    try:
        owner, repo, number = parsed
        info = await github.get_pr_info(owner, repo, number)
        diff = await github.get_pr_diff(owner, repo, number)
        gate = await validate(
            {
                "owner": owner,
                "repo": repo,
                "pr_number": number,
                "head_sha": info["head_sha"],
                "diff": diff,
            },
            diag,
            github=github,
        )
    finally:
        await github.close()
    await db.execute(
        "UPDATE tasks SET quality_gate_json = ? WHERE id = ?",
        (json.dumps(gate), task_id),
    )
    await db.commit()
    return gate


def json_loads(raw) -> dict:
    import json

    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw or "{}")
    except json.JSONDecodeError:
        return {}


