import asyncio
import json
import logging
import uuid

import aiosqlite
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from app.agent.orchestrator import AgentOrchestrator
from app.config import settings
from app.database import get_db
from app.services.origin import is_treefleet_pr
from app.services.task_manager import (
    claim_pending,
    claim_verify,
    get_existing_task,
    get_pending,
    get_pending_for_pr,
    record_delivery,
    save_pending_atomic,
    update_pending_sha,
)
from app.utils.hmac_verify import verify_hmac

logger = logging.getLogger(__name__)
router = APIRouter()
_agent = AgentOrchestrator()


@router.post("/api/webhook/github")
async def github_webhook(request: Request):
    body = await request.body()

    signature = request.headers.get("X-Hub-Signature-256", "")
    if not verify_hmac(body, signature, settings.GITHUB_WEBHOOK_SECRET):
        raise HTTPException(401, "Invalid webhook signature")

    payload = json.loads(body)
    event_type = request.headers.get("X-GitHub-Event", "")

    if event_type != "pull_request":
        return {"skipped": True, "reason": f"Event type: {event_type}"}

    action = payload.get("action")
    if action not in _ACTIONS:
        return {"skipped": True, "reason": f"Action: {action}"}

    db = await get_db()
    delivery = request.headers.get("X-GitHub-Delivery", "")
    if delivery and not await record_delivery(db, delivery):
        logger.info("skip delivery %s: duplicate delivery id", delivery)
        return {"skipped": True, "reason": "duplicate delivery"}

    pr = payload["pull_request"]
    full = payload["repository"]["full_name"]
    owner, repo = full.split("/", 1)
    pr_number = pr["number"]
    head_sha = pr["head"]["sha"]

    reason = skip_reason(pr, action)
    if reason:
        logger.info("skip PR #%s: %s", pr_number, reason)
        return {"skipped": True, "reason": reason}

    from app.services.repo_context import spawn_full_index

    spawn_full_index(owner, repo, head_sha)

    existing = await get_existing_task(db, full, pr_number)

    if action == "synchronize" and existing:
        if not await claim_verify(db, full, pr_number, head_sha):
            logger.info("skip PR #%s: already verified %s", pr_number, head_sha[:7])
            return {"skipped": True, "reason": "already verified this head SHA"}
        asyncio.create_task(
            _agent.run(existing["id"], owner, repo, pr_number, head_sha, mode="verify")
        )
        return JSONResponse({"task_id": existing["id"]}, status_code=202)

    if action == "ready_for_review" and existing:
        logger.info("skip PR #%s: already has a live task", pr_number)
        return {"skipped": True, "reason": "already analyzed"}

    if action == "synchronize" and await _head_is_agent_fix(owner, repo, head_sha):
        logger.info("skip PR #%s: agent fix commit", pr_number)
        return {"skipped": True, "reason": "agent fix commit"}

    meta = _pr_meta(payload, full)
    pending = await get_pending_for_pr(db, full, pr_number)
    if pending and pending["head_sha"] != head_sha:
        try:
            await update_pending_sha(db, pending["id"], head_sha)
        except aiosqlite.IntegrityError:
            pass
        pending_id, created = pending["id"], False
    else:
        meta["id"] = str(uuid.uuid4())
        pending_id, created = await save_pending_atomic(db, meta)

    auto = settings.AUTOPILOT_ANALYZE and is_treefleet_pr(meta["head_ref"], pr.get("body"))
    if auto:
        started = await start_analysis(pending_id, summary=True)
        if created or started:
            meta["auto_started"] = True
            meta["id"] = pending_id
            asyncio.create_task(_notify_pr(meta))
        return JSONResponse({"pending_id": pending_id, "auto_started": started}, status_code=202)
    if created:
        meta["id"] = pending_id
        asyncio.create_task(_notify_pr(meta))
    return JSONResponse({"pending_id": pending_id}, status_code=202)


_ACTIONS = ("opened", "synchronize", "ready_for_review")


async def start_analysis(pending_id: str, summary: bool = False) -> bool:
    """The Analyze button path. Claims the pending row once, then runs mode=full.

    summary=True is only passed by the autopilot webhook path (TreeFleet PRs).
    """
    db = await get_db()
    pending = await get_pending(db, pending_id)
    if not pending or not await claim_pending(db, pending_id):
        return False
    owner, repo = pending["repo"].split("/", 1)
    asyncio.create_task(
        _agent.run(
            str(uuid.uuid4()),
            owner,
            repo,
            int(pending["pr_number"]),
            pending["head_sha"],
            mode="full",
            summary=summary,
        )
    )
    return True


def skip_reason(pr: dict, action: str) -> str | None:
    """Why this PR gets no review, or None."""
    base = ((pr.get("base") or {}).get("ref") or "")
    if base.startswith(("tf/", "pr-sentinel/")):
        return f"base branch {base} is a fix target"
    if action in ("opened", "ready_for_review") and sentinel_pr(pr):
        return "PR created by PR Sentinel"
    return None


def is_agent_fix(message: str = "", login: str = "", name: str = "", email: str = "") -> bool:
    """Agent commits carry a marker, or Cursor's own author. Humans do not."""
    blob = "\n".join([message or "", login or "", name or "", email or ""]).lower()
    if "[pr-sentinel-fix]" in blob or "cursoragent" in blob:
        return True
    return (login or "").lower().endswith("[bot]")


async def _head_is_agent_fix(owner: str, repo: str, sha: str) -> bool:
    from app.services.github_client import GitHubClient

    github = GitHubClient()
    try:
        response = await github._client.get(f"/repos/{owner}/{repo}/commits/{sha}")
        if response.status_code >= 400:
            return False
        data = response.json()
        commit = data.get("commit") or {}
        git_author = commit.get("author") or {}
        login = ((data.get("author") or {}).get("login") or "")
        return is_agent_fix(
            commit.get("message") or "",
            login,
            git_author.get("name") or "",
            git_author.get("email") or "",
        )
    except Exception:
        logger.warning("agent commit check failed", exc_info=True)
        return False
    finally:
        await github.close()


def sentinel_pr(pr: dict) -> bool:
    """Skip fix PRs this bot asked Cursor to open. The GitHub token owner is the human."""
    branch = ((pr.get("head") or {}).get("ref") or "")
    body = (pr.get("body") or "").lower()
    author = ((pr.get("user") or {}).get("login") or "").lower()
    if branch.startswith("pr-sentinel/"):
        return True
    if not is_treefleet_pr(branch, pr.get("body")) and (
        "[pr-sentinel]" in body or "pr sentinel" in body
    ):
        return True
    return author == "cursoragent" or author.endswith("[bot]")


def _pr_meta(payload: dict, full: str) -> dict:
    pr = payload["pull_request"]
    files = []
    for item in pr.get("files") or []:
        if isinstance(item, str):
            files.append(item)
        elif isinstance(item, dict) and item.get("filename"):
            files.append(item["filename"])
    if not files and pr.get("changed_files") is not None:
        files = [f"{pr['changed_files']} files"]
    user = pr.get("user") or {}
    return {
        "repo": full,
        "pr_number": pr["number"],
        "head_sha": pr["head"]["sha"],
        "title": pr.get("title") or "",
        "body": (pr.get("body") or "")[:300],
        "author": user.get("login") or "unknown",
        "files": files,
        "head_ref": (pr.get("head") or {}).get("ref") or "",
        "base_ref": (pr.get("base") or {}).get("ref") or "",
    }


async def _notify_pr(meta: dict) -> None:
    try:
        from app.discord.bot import bot

        if not bot.is_ready():
            logger.warning("discord not ready; raw PR notice skipped for #%s", meta["pr_number"])
            return
        await bot.send_pr_notice(meta)
    except Exception:
        logger.warning("discord raw PR notice failed", exc_info=True)
