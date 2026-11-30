"""Phased agent: DIAGNOSE → Jev TRIAGE → DISPATCH / VERIFY."""

from __future__ import annotations

import asyncio
import json
import logging
import re

from app.agent.composer_prompt import format_review_markdown, generate_composer_prompt
from app.agent.parser import parse_agent_output
from app.agent.tools.setup import build_tool_registry
from app.config import settings
from app.database import get_db
from app.services.diff_parser import extract_added_identifiers, extract_changed_identifiers, is_trivial_diff
from app.services.blast_radius import impacted_callers, untested_and_unknown
from app.services.findings import has_concrete_findings
from app.services.jev_client import JevClient
from app.services.jev_triage import (
    assemble_triage,
    assemble_verification,
    build_triage_questions,
    build_verify_questions,
    trivial_check_questions,
)
from app.services.limits import review_slot
from app.services.llm_client import LLMClient
from app.services.untested_recheck import apply_untested_recheck, recheck_untested
from app.services.sse_manager import sse_manager
from app.services.task_manager import (
    create_task,
    get_task,
    save_trace_step,
    store_verification,
    update_task_status,
)

logger = logging.getLogger(__name__)

VERIFY_ERRORED_COMMENT = "PR Sentinel: Verification errored, review manually."


def _truncate(s: str, max_chars: int = 6000) -> str:
    return s if len(s) <= max_chars else s[:max_chars] + "\n...truncated..."


def _reqs_from_issue(issue: dict | None) -> list[str]:
    if not issue:
        return []
    acceptance = issue.get("acceptance")
    if acceptance:
        return [b.strip() for b in acceptance if len(b.strip()) > 3][:12]
    body = issue.get("body") or ""
    bullets = re.findall(r"^[\-\*]\s+(.+)$", body, re.MULTILINE)
    if bullets:
        return [b.strip() for b in bullets if len(b.strip()) > 3][:12]
    # sentences as weak requirements
    parts = [p.strip() for p in re.split(r"[.\n]", body) if len(p.strip()) > 15]
    return parts[:5]


def _changed_paths(diagnosis: dict) -> list[str]:
    paths = []
    for item in diagnosis.get("changed_files") or []:
        if isinstance(item, str):
            paths.append(item)
        elif isinstance(item, dict) and item.get("path"):
            paths.append(item["path"])
    return paths


def _with_context(base: str, block: str) -> str:
    from app.services.repo_context import with_context

    return with_context(base, block)


class AgentOrchestrator:
    def __init__(self, deepseek: LLMClient | None = None, jev: JevClient | None = None):
        self.deepseek = deepseek or LLMClient()
        self.jev = jev or JevClient()
        self.sse = sse_manager
        # ponytail: trace_steps FK requires the task row, which dispatch creates.
        # Buffer per task_id until then. Upgrade when the webhook inserts the row first.
        self._pending_traces: dict[str, list] = {}

    async def run(
        self,
        task_id: str,
        owner: str,
        repo: str,
        pr_number: int,
        head_sha: str,
        mode: str = "full",
        summary: bool = False,
    ):
        try:
            if mode == "full":
                async with review_slot(pr_number):
                    await self._run_full(
                        task_id, owner, repo, pr_number, head_sha, summary=summary
                    )
            elif mode == "verify":
                await self._run_verify_guarded(task_id, owner, repo, pr_number, head_sha)
        except Exception as e:
            await self._fail(task_id, e)

    async def _fail(self, task_id, e):
        logger.error("agent failed task=%s", task_id, exc_info=e)
        await self._emit_and_persist(
            task_id,
            {"step": 0, "phase": "diagnose", "type": "error", "content": str(e)},
        )
        db = await get_db()
        try:
            await update_task_status(db, task_id, "error")
        except Exception:
            pass

    async def _run_full(self, task_id, owner, repo, pr_number, head_sha, summary: bool = False):
        diagnosis, context_block = await self._run_diagnose(
            task_id, owner, repo, pr_number, head_sha
        )
        if diagnosis.get("is_trivial"):
            triage = {
                "severity": "TRIVIAL",
                "action": "skip",
                "justification": "Trivial non-code PR",
                "suggested_fix_approach": "",
                "affected_files_priority": [],
                "intent_alignment": diagnosis.get("intent_alignment")
                or {"addressed": [], "missing": [], "scope_creep": []},
                "confidence_scores": {"is_trivial": 1.0},
            }
        else:
            triage = await self._run_jev_triage(task_id, diagnosis)
        await self._run_dispatch(
            task_id,
            owner,
            repo,
            pr_number,
            head_sha,
            diagnosis,
            triage,
            context_block,
            summary=summary,
        )

    async def _emit(self, task_id, step, phase, type_, content, **extra):
        event = {"step": step, "phase": phase, "type": type_, "content": content, **extra}
        await self._emit_and_persist(task_id, event)

    async def _emit_and_persist(self, task_id, event):
        self.sse.emit(task_id, event)
        content = event.get("content", "")
        if not isinstance(content, str):
            content = json.dumps(content)
        row = (
            event.get("step", 0),
            event.get("phase") or "diagnose",
            event.get("type") or "thought",
            content[:2000],
            event.get("tool"),
            event.get("args"),
            event.get("elapsed_ms"),
        )
        db = await get_db()
        if await get_task(db, task_id):
            await self._flush_traces(task_id)
            await save_trace_step(db, task_id, *row)
        else:
            self._pending_traces.setdefault(task_id, []).append(row)

    async def _flush_traces(self, task_id):
        pending = self._pending_traces.pop(task_id, [])
        if not pending:
            return
        db = await get_db()
        for row in pending:
            await save_trace_step(db, task_id, *row)

    async def _run_diagnose(self, task_id, owner, repo, pr_number, head_sha) -> dict:
        tools = build_tool_registry(owner, repo)
        step = 0

        await self._emit(task_id, step, "diagnose", "thought", "Fetching PR diff")
        step += 1
        await self._emit(
            task_id, step, "diagnose", "action", f"fetch_pr_diff({pr_number})", tool="fetch_pr_diff", args={"pr_number": pr_number}
        )
        diff_result = await tools.execute("fetch_pr_diff", pr_number=pr_number)
        raw_diff = diff_result.get("diff", "") if isinstance(diff_result, dict) else str(diff_result)
        files = diff_result.get("files", []) if isinstance(diff_result, dict) else []
        await self._emit(task_id, step, "diagnose", "observation", _truncate(raw_diff, 500))

        # Jev fast-exit
        step += 1
        await self._emit(task_id, step, "diagnose", "thought", "Jev trivial check")
        try:
            trivial = await self.jev.evaluate(
                state={"diff": _truncate(raw_diff, 4000)},
                questions=trivial_check_questions(),
            )
            is_triv = trivial["is_trivial"].noul > 0.9
            skip_graph = trivial["touches_functions"].noul < 0.2
        except Exception as e:
            logger.warning("jev trivial check failed: %s", e)
            is_triv = is_trivial_diff(raw_diff)
            skip_graph = is_triv

        if is_triv:
            diagnosis = {
                "is_trivial": True,
                "changed_files": files,
                "changed_identifiers": [],
                "linked_issue": None,
                "is_phantom_pr": False,
                "is_underspecified_issue": False,
                "diff_summary": _truncate(raw_diff, 2000),
                "intent_alignment": {"addressed": [], "missing": [], "scope_creep": []},
                "blast_radius": {
                    "directly_changed": [],
                    "depth_1_impacted": [],
                    "depth_2_impacted": [],
                    "highest_risk_path": "",
                    "risk_score": 0.0,
                    "untested_impacted": [],
                },
            }
            await self._emit(task_id, step, "diagnose", "answer", json.dumps(diagnosis))
            return diagnosis, ""

        step += 1
        await self._emit(task_id, step, "diagnose", "action", "fetch_linked_issue", tool="fetch_linked_issue")
        issue = await tools.execute("fetch_linked_issue", pr_number=pr_number)
        if isinstance(issue, dict) and issue.get("error"):
            issue = None
        await self._emit(task_id, step, "diagnose", "observation", json.dumps(issue)[:500] if issue else "null")

        identifiers = extract_changed_identifiers(raw_diff)
        blast = {
            "directly_changed": identifiers,
            "depth_1_impacted": [],
            "depth_2_impacted": [],
            "highest_risk_path": "",
            "risk_score": 0.0,
            "untested_impacted": [],
            "coverage_unknown": [],
        }
        if not skip_graph and identifiers:
            step += 1
            await self._emit(task_id, step, "diagnose", "action", "build_dependency_graph", tool="build_dependency_graph")
            graph = await tools.execute("build_dependency_graph", ref=head_sha, path_filter="src/")
            step += 1
            await self._emit(task_id, step, "diagnose", "action", "trace_blast_radius", tool="trace_blast_radius")
            step += 1
            await self._emit(task_id, step, "diagnose", "action", "build_coverage", tool="build_coverage")
            coverage = await tools.execute("build_coverage", ref=head_sha)
            blast = await tools.execute(
                "trace_blast_radius",
                changed_identifiers=identifiers,
                dep_graph=graph,
                added=extract_added_identifiers(raw_diff),
                coverage=coverage,
            )

        context_block = ""
        try:
            from app.services.repo_context import context_for_diagnosis

            context_block = await context_for_diagnosis(owner, repo, head_sha)
        except Exception:
            logger.warning("context read failed", exc_info=True)

        reqs = _reqs_from_issue(issue)
        phantom = issue is None
        diagnosis = {
            "is_trivial": False,
            "changed_files": files,
            "changed_identifiers": identifiers,
            "linked_issue": (
                {
                    "number": issue.get("number"),
                    "title": issue.get("title", ""),
                    "body": issue.get("body", ""),
                    "requirements": reqs,
                }
                if issue
                else None
            ),
            "is_phantom_pr": phantom,
            "is_underspecified_issue": bool(issue) and len(reqs) < 2,
            "diff_summary": _truncate(raw_diff, 2000),
            "intent_alignment": {
                "addressed": [],
                "missing": [],
                "scope_creep": files if phantom else [],
            },
            "blast_radius": blast,
        }
        # DeepSeek judges whether the diff implements each requirement.
        if issue and reqs:
            step += 1
            await self._emit(task_id, step, "diagnose", "thought", "DeepSeek intent alignment")
            try:
                msg = await self.deepseek.chat(
                    system=_with_context(
                        (
                            "You are analyzing a PR diff against issue requirements. "
                            "For each requirement, determine if the diff ACTUALLY IMPLEMENTS it — "
                            "not just mentions related words. A function that takes an email parameter "
                            "does NOT implement email validation unless it contains validation logic "
                            "(regex, format check, library call). A comment that only says validation is missing does not count. Be strict. "
                            "Copy each requirement string exactly into addressed or missing. "
                            "Return only JSON."
                        ),
                        context_block,
                    ),
                    messages=[
                        {
                            "role": "user",
                            "content": (
                                "Requirements:\n"
                                + "\n".join(f"- {r}" for r in reqs)
                                + f"\nChanged files: {files}\n"
                                f"Diff:\n{_truncate(raw_diff, 3000)}\n"
                                'Return JSON: {"addressed":[],"missing":[],"scope_creep":[]}'
                            ),
                        }
                    ],
                )
                parsed = parse_agent_output(msg)
                if parsed.type == "answer":
                    intent = json.loads(parsed.content)
                    diagnosis["intent_alignment"].update(
                        {
                            "addressed": intent.get("addressed") or [],
                            "missing": intent.get("missing") or [],
                            "scope_creep": intent.get("scope_creep") or [],
                        }
                    )
            except Exception as e:
                logger.warning("intent LLM failed: %s", e)

        step += 1
        await self._emit(task_id, step, "diagnose", "answer", json.dumps(diagnosis)[:2000])
        return diagnosis, context_block

    async def _run_jev_triage(self, task_id, diagnosis) -> dict:
        questions = build_triage_questions(diagnosis)
        br = diagnosis.get("blast_radius") or {}
        intent = diagnosis.get("intent_alignment") or {}
        missing = intent.get("missing") or []
        scope = intent.get("scope_creep") or []
        state = {
            "diff_summary": diagnosis.get("diff_summary", ""),
            "issue_title": (diagnosis.get("linked_issue") or {}).get("title", ""),
            "issue_body": (diagnosis.get("linked_issue") or {}).get("body", ""),
            "changed_files": diagnosis.get("changed_files") or [],
            "missing_count": len(missing),
            "has_scope_creep": len(scope) > 0,
            "has_missing_requirements": len(missing) > 0,
            "blast_radius": {
                "impacted_count": len(impacted_callers(br)),
                "untested_count": len(untested_and_unknown(br)[0]),
                "highest_risk_path": br.get("highest_risk_path", ""),
            },
        }
        answers = await self.jev.evaluate(state=state, questions=questions)
        triage = assemble_triage(diagnosis, answers)

        # No concrete findings: nothing to fix, so no narrative (the LLM would invent a generic defect).
        if not has_concrete_findings(diagnosis, triage):
            triage["suggested_fix_approach"] = ""
            triage["affected_files_priority"] = []
            await self._emit_and_persist(
                task_id,
                {
                    "step": 0,
                    "phase": "triage",
                    "type": "answer",
                    "content": json.dumps({"severity": triage["severity"], "action": triage["action"]}),
                },
            )
            return triage

        # Narrative via DeepSeek
        try:
            narrative = await self.deepseek.chat(
                system="You are a code review assistant. Reply with Answer: JSON only.",
                messages=[
                    {
                        "role": "user",
                        "content": (
                            f"Missing: {triage['intent_alignment'].get('missing')}\n"
                            f"Scope: {triage['intent_alignment'].get('scope_creep')}\n"
                            f"Files: {diagnosis.get('changed_files')}\n"
                            'Answer: {"suggested_fix_approach":"...","affected_files_priority":[{"path":"...","lines":[],"change_type":"modified"}]}'
                        ),
                    }
                ],
            )
            parsed = parse_agent_output(narrative)
            if parsed.type == "answer":
                data = json.loads(parsed.content)
                triage["suggested_fix_approach"] = data.get("suggested_fix_approach", "")
                triage["affected_files_priority"] = data.get("affected_files_priority") or []
        except Exception as e:
            logger.warning("narrative LLM failed: %s", e)
            triage["suggested_fix_approach"] = triage.get("justification", "")
            triage["affected_files_priority"] = [
                {"path": f, "lines": [], "change_type": "modified"}
                for f in (diagnosis.get("changed_files") or [])[:5]
            ]

        await self._emit_and_persist(
            task_id,
            {
                "step": 0,
                "phase": "triage",
                "type": "answer",
                "content": json.dumps(
                    {"severity": triage["severity"], "action": triage["action"]}
                ),
            },
        )
        return triage

    async def _run_dispatch(
        self, task_id, owner, repo, pr_number, head_sha, diagnosis, triage,
        context_block: str = "", summary: bool = False,
    ):
        # Sync intent onto diagnosis for templates
        if triage.get("intent_alignment"):
            diagnosis["intent_alignment"] = {
                **diagnosis.get("intent_alignment", {}),
                **triage["intent_alignment"],
            }

        if has_concrete_findings(diagnosis, triage):
            composer = generate_composer_prompt(diagnosis, triage)
            try:
                from app.services.prompt_crafter import craft_prompt

                composer = await craft_prompt(
                    diagnosis, triage, deepseek=self.deepseek, context_prompt=context_block
                )
            except Exception:
                logger.warning("prompt craft failed", exc_info=True)
        else:
            composer = ""  # nothing to fix: no fix prompt is stored or offered
        review_md = format_review_markdown(diagnosis, triage)
        db = await get_db()
        await create_task(
            db,
            task_id,
            f"{owner}/{repo}",
            pr_number,
            head_sha,
            triage["severity"],
            triage["action"],
            diagnosis,
            triage,
            review_md,
            composer,
        )
        await self._flush_traces(task_id)

        if triage.get("action") != "skip":
            tools = build_tool_registry(owner, repo)
            result = await tools.execute(
                "post_pr_review", pr_number=pr_number, review_body=review_md
            )
            if isinstance(result, dict) and not result.get("error"):
                await update_task_status(
                    db,
                    task_id,
                    "dispatched",
                    github_comment_id=result.get("id"),
                    github_comment_url=result.get("html_url"),
                )
            else:
                await update_task_status(db, task_id, "dispatched")
        else:
            await update_task_status(db, task_id, "dispatched")
            if summary:
                await self._post_summary(owner, repo, pr_number, head_sha, diagnosis, triage)

        await self._emit_and_persist(
            task_id,
            {"step": 0, "phase": "dispatch", "type": "answer", "content": "Task dispatched."},
        )
        await self._notify_discord(
            task_id, owner, repo, pr_number, diagnosis, triage, composer, head_sha
        )
        try:
            from app.services.repo_context import spawn_refresh

            spawn_refresh(owner, repo, head_sha, _changed_paths(diagnosis))
        except Exception:
            logger.warning("context refresh schedule failed", exc_info=True)

    async def _post_summary(self, owner, repo, pr_number, head_sha, diagnosis, triage):
        """Autopilot, TreeFleet PRs only: one comment per head SHA when nothing else is posted."""
        from app.services.origin import build_summary
        from app.services.task_manager import claim_summary, release_summary

        db = await get_db()
        full = f"{owner}/{repo}"
        if not await claim_summary(db, full, pr_number, head_sha):
            logger.info("skip PR #%s: summary already posted for %s", pr_number, head_sha[:7])
            return
        github = None
        try:
            from app.services.github_client import GitHubClient

            github = GitHubClient()
            await github.post_comment(
                owner, repo, pr_number, build_summary(diagnosis, triage)
            )
            logger.info("summary comment posted PR #%s", pr_number)
        except Exception:
            await release_summary(db, full, pr_number, head_sha)
            logger.warning("summary comment failed PR #%s", pr_number, exc_info=True)
        finally:
            if github is not None:
                try:
                    await github.close()
                except Exception:
                    pass

    async def _run_verify_guarded(self, task_id, owner, repo, pr_number, head_sha):
        """A verify run never leaves the task in 'error' and never fails silently."""
        try:
            await self._run_jev_verify(task_id, owner, repo, pr_number, head_sha)
        except Exception as exc:
            await self._verify_errored(task_id, owner, repo, pr_number, head_sha, exc)

    async def _verify_errored(self, task_id, owner, repo, pr_number, head_sha, exc):
        logger.error(
            "verify errored task=%s pr=%s head=%s: %s",
            task_id, pr_number, (head_sha or "")[:7], type(exc).__name__, exc_info=exc,
        )
        db = await get_db()
        try:
            task = await get_task(db, task_id)
            stored = (task or {}).get("verification_json")
            stored = json.loads(stored) if isinstance(stored, str) and stored else {}
            if stored.get("head_sha") == head_sha and not stored.get("errored"):
                return  # the result for this head was already stored; a later step failed, not the verification
            # The error class only: a message can carry a URL or a token.
            verification = {
                "errored": True,
                "all_resolved": False,
                "head_sha": head_sha,
                "error": type(exc).__name__,
                "resolved_items": [],
                "remaining_items": [],
            }
            await store_verification(db, task_id, verification)
        except Exception:
            logger.error("could not store the errored verification task=%s", task_id, exc_info=True)
            verification = {"errored": True, "all_resolved": False, "head_sha": head_sha, "remaining_items": []}
        try:
            tools = build_tool_registry(owner, repo)
            await tools.execute("post_pr_review", pr_number=pr_number, review_body=VERIFY_ERRORED_COMMENT)
        except Exception:
            logger.warning("errored verification comment failed task=%s", task_id, exc_info=True)
        try:
            from app.discord.bot import bot

            if bot.is_ready():
                await bot.send_verification_result(task_id, verification)
        except Exception:
            logger.warning("discord errored-verification notify failed task=%s", task_id, exc_info=True)

    async def _run_jev_verify(self, task_id, owner, repo, pr_number, head_sha):
        db = await get_db()
        task = await get_task(db, task_id)
        if not task:
            return
        diagnosis = task.get("diagnosis_json")
        if isinstance(diagnosis, str):
            diagnosis = json.loads(diagnosis)
        intent = (diagnosis or {}).get("intent_alignment") or {}
        prev_missing = intent.get("missing") or []
        prev_scope = intent.get("scope_creep") or []

        tools = build_tool_registry(owner, repo)
        diff_result = await tools.execute("fetch_pr_diff", pr_number=pr_number)
        raw = diff_result.get("diff", "") if isinstance(diff_result, dict) else ""

        questions = build_verify_questions(prev_missing, prev_scope)
        answers = await self.jev.evaluate(
            state={
                "new_diff": _truncate(raw, 4000),
                "original_issue": (diagnosis or {}).get("linked_issue") or {},
                "previously_missing": prev_missing,
                "previously_flagged_scope_creep": prev_scope,
            },
            questions=questions,
        )
        verification = assemble_verification(prev_missing, prev_scope, answers)
        verification["head_sha"] = head_sha  # lets Merge tell whether this result is for the latest commit

        # Callers the review found untested are re-checked against the new head. Only when there were any.
        originally_untested, _unknown = untested_and_unknown((diagnosis or {}).get("blast_radius") or {})
        if originally_untested:
            try:
                graph = await tools.execute("build_dependency_graph", ref=head_sha, path_filter="src/")
                coverage = await tools.execute("build_coverage", ref=head_sha)
            except Exception:
                logger.warning("untested re-check failed, treating coverage as unknown", exc_info=True)
                graph, coverage = {}, {}
            verification = apply_untested_recheck(
                verification, recheck_untested(originally_untested, graph, coverage)
            )

        # Valid moves only. Resolved is reachable from dispatched, accepted and in_progress, but not from pending.
        # A result that is not resolved keeps the status the fix left (accepted cannot go back to dispatched).
        if verification["all_resolved"]:
            if task["status"] == "pending":
                await update_task_status(db, task_id, "dispatched")
            await update_task_status(
                db,
                task_id,
                "resolved",
                resolved_sha=head_sha,
                verification_json=json.dumps(verification),
                is_verified=1,
            )
            await tools.execute(
                "post_pr_review",
                pr_number=pr_number,
                review_body="PR Sentinel: All issues addressed.",
            )
        else:
            if task["status"] == "pending":
                await update_task_status(db, task_id, "dispatched", verification_json=json.dumps(verification))
            else:
                await store_verification(db, task_id, verification)
            n = len(verification["remaining_items"])
            body = f"PR Sentinel: {n} issues remain."
            recheck = verification.get("untested_recheck") or {}
            if recheck.get("still_untested"):
                body += "\nStill no test for: " + ", ".join(recheck["still_untested"])
            if recheck.get("removed"):
                body += "\nCaller removed, review needed: " + ", ".join(recheck["removed"])
            await tools.execute("post_pr_review", pr_number=pr_number, review_body=body)
        await self._emit_and_persist(
            task_id,
            {
                "step": 0,
                "phase": "verify",
                "type": "answer",
                "content": json.dumps(verification),
            },
        )
        try:
            from app.discord.bot import bot

            if bot.is_ready():
                await bot.send_verification_result(task_id, verification)
        except Exception:
            logger.warning("discord verify notify failed", exc_info=True)

    async def _autopilot_fix(self, task_id, owner, repo, pr_number, head_sha, triage, diagnosis=None) -> bool:
        """AUTOPILOT_APPROVE_FIX: same path as the Approve Fix button, TreeFleet PRs only.

        Deterministic: no CURSOR_API_KEY and no Jev check involved. One launch per head SHA.
        """
        if not settings.AUTOPILOT_APPROVE_FIX or triage.get("action") == "skip":
            return False
        if not has_concrete_findings(diagnosis, triage):
            logger.info("autopilot fix refused PR #%s: no concrete findings", pr_number)
            return False
        from app.services.github_client import GitHubClient
        from app.services.origin import is_treefleet_pr
        from app.services.task_manager import claim_auto_fix, release_auto_fix

        github = GitHubClient()
        try:
            info = await github.get_pr_info(owner, repo, pr_number)
        except Exception:
            logger.warning("autopilot origin lookup failed pr=%s", pr_number, exc_info=True)
            return False
        finally:
            await github.close()
        if not is_treefleet_pr(info.get("branch"), info.get("body")):
            return False
        db = await get_db()
        full = f"{owner}/{repo}"
        if not await claim_auto_fix(db, full, pr_number, head_sha):
            logger.info("skip PR #%s: automatic fix already started for %s", pr_number, head_sha[:7])
            return True
        from app.discord.bot import bot
        from app.discord.views import monitor_agent, start_fix

        # Nothing would poll or quality-gate an unmonitored run. Wait for a manual approval.
        if bot.channel is None or not bot.is_ready():
            await release_auto_fix(db, full, pr_number, head_sha)
            logger.warning(
                "autopilot fix deferred for PR #%s: Discord bot/channel not ready, waiting for manual approval",
                pr_number,
            )
            try:
                await save_trace_step(
                    db,
                    task_id,
                    0,
                    "dispatch",
                    "observation",
                    "Autopilot fix not started: Discord is not ready. Waiting for manual approval.",
                )
            except Exception:
                logger.warning("could not record autopilot deferral", exc_info=True)
            return True

        try:
            result, reason = await start_fix(task_id)
        except Exception:
            await release_auto_fix(db, full, pr_number, head_sha)
            logger.warning("autopilot fix launch failed pr=%s", pr_number, exc_info=True)
            return False
        if result is None:
            await release_auto_fix(db, full, pr_number, head_sha)
            logger.warning("autopilot fix refused pr=%s: %s", pr_number, reason)
            return False
        asyncio.create_task(monitor_agent(result["agent_id"], bot.channel, task_id))
        logger.info("autopilot fix launched PR #%s agent=%s monitor started", pr_number, result.get("agent_id"))
        return True

    async def _notify_discord(self, task_id, owner, repo, pr_number, diagnosis, triage, composer, head_sha=""):
        if await self._autopilot_fix(task_id, owner, repo, pr_number, head_sha, triage, diagnosis):
            return
        # No other path may launch a fix here. A fix starts only from _autopilot_fix (flag on, TreeFleet PR,
        # not skip) or when the owner presses Approve Fix. The old Jev "auto_approvable" launch is removed.
        try:
            from app.discord.bot import bot

            if not bot.is_ready():
                return
            await bot.send_task_notification(
                {
                    "id": task_id,
                    "repo": f"{owner}/{repo}",
                    "pr_number": pr_number,
                    "severity": triage["severity"],
                    "suggested_fix": triage.get("suggested_fix_approach", ""),
                    "diagnosis_json": json.dumps(diagnosis),
                    "jev_confidences": json.dumps(triage.get("confidence_scores") or {}),
                }
            )
        except Exception:
            logger.warning("discord notify failed", exc_info=True)
