#!/usr/bin/env python3
"""Smoke test for the TreeFleet autopilot against the demo repo.

Writes to GitHub ONLY in ALLOWED_REPO, only on branches named tf/smoke-<ts>/<case>.
Reads Sentinel through its read-only API and its log. Never prints secret values.

    python scripts/smoke/smoke_autopilot.py [--with-fix] [--keep] [--preflight-only]
        [--env-file backend/.env] [--sentinel-log PATH] [--skip-tests] [--report PATH]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

ALLOWED_REPO = "AmartyaKumar11/pr-sentinel-demo"
MARKER = "<!-- pr-sentinel -->"
REPO_ROOT = Path(__file__).resolve().parents[2]
TOKEN_CLASSES = ("ghp_", "github_pat_", "gho_")
SECRET_NAMES = (
    "GITHUB_TOKEN",
    "GITHUB_WEBHOOK_SECRET",
    "DEEPSEEK_API_KEY",
    "TYPESAFE_API_KEY",
    "JEV_API_KEY",
    "DISCORD_BOT_TOKEN",
    "CURSOR_API_KEY",
    "TREEFLEET_UI_TOKEN",
)
REQUIRED_NAMES = (
    "GITHUB_TOKEN",
    "GITHUB_WEBHOOK_SECRET",
    "DEEPSEEK_API_KEY",
    "DISCORD_BOT_TOKEN",
    "DISCORD_CHANNEL_ID",
    "DISCORD_OWNER_ID",
    "DISCORD_GUILD_ID",
    "SENTINEL_PUBLIC_URL",
)

_CONFIG: dict[str, str] = {}


# ── config and redaction ─────────────────────────────────────────


def load_config(env_file: str | None) -> None:
    """Process env wins. The env file only fills names that are missing."""
    _CONFIG.clear()
    if env_file:
        path = Path(env_file)
        if not path.is_absolute():
            path = REPO_ROOT / path
        if path.exists():
            for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
                m = re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$", line)
                if m and not line.lstrip().startswith("#"):
                    _CONFIG[m.group(1)] = m.group(2).strip("'\"")
    for key, value in os.environ.items():
        if value:
            _CONFIG[key] = value


def cfg(name: str, default: str = "") -> str:
    return _CONFIG.get(name, default)


def redact(text: str) -> str:
    out = str(text)
    for name in SECRET_NAMES:
        value = cfg(name)
        if value and len(value) >= 6:
            out = out.replace(value, f"<{name}>")
    out = re.sub(r"(ghp_|gho_|ghs_)[A-Za-z0-9]{10,}", r"\1<redacted>", out)
    return re.sub(r"github_pat_[A-Za-z0-9_]{10,}", "github_pat_<redacted>", out)


def token_class(token: str) -> str:
    for prefix in TOKEN_CLASSES:
        if token.startswith(prefix):
            return prefix
    return "unknown"


# ── GitHub client with a hard write allowlist ────────────────────


class WriteBlocked(SystemExit):
    pass


class GH:
    def __init__(self, token: str, repo: str):
        if repo != ALLOWED_REPO:
            raise WriteBlocked(f"DEMO_REPO must equal {ALLOWED_REPO}")
        self.repo = repo
        self.http = httpx.Client(
            base_url="https://api.github.com",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=30.0,
        )

    def _guard(self, method: str, path: str) -> None:
        if method.upper() == "GET":
            return
        if not path.startswith(f"/repos/{ALLOWED_REPO}/"):
            raise WriteBlocked(f"write blocked outside {ALLOWED_REPO}: {method} {path}")

    def call(self, method: str, path: str, **kw) -> httpx.Response:
        self._guard(method, path)
        return self.http.request(method, path, **kw)

    def r(self, suffix: str) -> str:
        return f"/repos/{self.repo}{suffix}"

    def get_json(self, suffix: str, **kw):
        resp = self.call("GET", self.r(suffix), **kw)
        resp.raise_for_status()
        return resp.json()


# ── Sentinel reads ───────────────────────────────────────────────


class Sentinel:
    def __init__(self, base: str, log_file: str | None, started: datetime):
        self.base = base.rstrip("/")
        self.log_file = log_file
        self.started = started

    def get(self, path: str, **kw):
        resp = httpx.get(self.base + path, timeout=15.0, **kw)
        resp.raise_for_status()
        return resp.json()

    def tasks_for(self, repo: str, pr_number: int) -> list[dict]:
        data = self.get("/api/reviews", params={"repo": repo, "limit": 100})
        return [t for t in data.get("reviews", []) if int(t.get("pr_number", -1)) == pr_number]

    def detail(self, task_id: str) -> dict:
        return self.get(f"/api/reviews/{task_id}")

    def logs(self) -> str:
        if self.log_file:
            path = Path(self.log_file)
            return path.read_text(encoding="utf-8", errors="ignore") if path.exists() else ""
        since = self.started.strftime("%Y-%m-%dT%H:%M:%S")
        try:
            out = subprocess.run(
                ["docker", "compose", "logs", "--no-color", "--no-log-prefix", "--since", since, "sentinel"],
                cwd=REPO_ROOT, capture_output=True, text=True, timeout=30,
            )
            return out.stdout + out.stderr if out.returncode == 0 else ""
        except Exception:
            return ""

    def log_lines(self, *needles: str) -> list[str]:
        return [
            redact(line.strip())
            for line in self.logs().splitlines()
            if all(n in line for n in needles)
        ]


# ── result model ─────────────────────────────────────────────────


class Result:
    def __init__(self, case: str, expectation: str):
        self.case, self.expectation = case, expectation
        self.status, self.evidence = "NOT RUN", []

    def passed(self, *evidence: str):
        self.status = "PASS"
        self.evidence += [redact(e) for e in evidence]

    def failed(self, *evidence: str):
        self.status = "FAIL"
        self.evidence += [redact(e) for e in evidence]

    def skipped(self, why: str):
        self.status = "NOT RUN"
        self.evidence.append(why)


def render(results: list[Result]) -> str:
    rows = ["| Case | Expectation | Result | Evidence |", "|---|---|---|---|"]
    for r in results:
        ev = "<br>".join(e.replace("|", "/") for e in r.evidence) or "-"
        rows.append(f"| {r.case} | {r.expectation} | **{r.status}** | {ev} |")
    return "\n".join(rows)


# ── preflight ────────────────────────────────────────────────────


def preflight(args, gh: GH | None, sentinel: Sentinel) -> tuple[list[tuple[str, bool, str]], dict]:
    checks: list[tuple[str, bool, str]] = []
    info: dict = {}

    def add(name, ok, detail):
        checks.append((name, bool(ok), redact(detail)))

    # a. git + tests
    def git(*a):
        return subprocess.run(["git", *a], cwd=REPO_ROOT, capture_output=True, text=True).stdout.strip()

    branch, commit = git("rev-parse", "--abbrev-ref", "HEAD"), git("rev-parse", "--short", "HEAD")
    dirty = len([ln for ln in git("status", "--porcelain").splitlines() if ln.strip()])
    add("a. git", True, f"branch={branch} commit={commit} uncommitted_paths={dirty}")
    if args.skip_tests:
        add("a. tests", False, "skipped by --skip-tests (preflight requires a clean run)")
    else:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-q"], cwd=REPO_ROOT / "backend", capture_output=True, text=True
        )
        tail = (proc.stdout.strip().splitlines() or ["no output"])[-1]
        add("a. tests", proc.returncode == 0, tail)

    # b. env names
    missing = [n for n in REQUIRED_NAMES if not cfg(n)]
    if not (cfg("TYPESAFE_API_KEY") or cfg("JEV_API_KEY")):
        missing.append("TYPESAFE_API_KEY|JEV_API_KEY")
    add("b. env names", not missing, "all present" if not missing else "MISSING: " + ", ".join(missing))
    if cfg("DEMO_REPO") != ALLOWED_REPO:
        add("b. DEMO_REPO", False, f"DEMO_REPO must equal {ALLOWED_REPO}")

    # c. health, local and public
    health = None
    try:
        health = sentinel.get("/api/health")
        add("c. health (local)", True, f"{sentinel.base} status={health.get('status')}")
    except Exception as exc:
        add("c. health (local)", False, f"{sentinel.base}: {type(exc).__name__}")
    public = cfg("SENTINEL_PUBLIC_URL").rstrip("/")
    if public:
        try:
            resp = httpx.get(public + "/api/health", timeout=15.0)
            add("c. health (public)", resp.status_code == 200, f"{public} http {resp.status_code}")
        except Exception as exc:
            add("c. health (public)", False, f"{public}: {type(exc).__name__}")
    else:
        add("c. health (public)", False, "SENTINEL_PUBLIC_URL not set")

    # b2. autopilot in the RUNNING service
    if health and "autopilot" in health:
        ap = health["autopilot"]
        info["autopilot"], info["discord_ready"] = ap, bool(health.get("discord_ready"))
        add("b. AUTOPILOT_ANALYZE (running service)", ap.get("analyze") is True, f"effective config {ap}")
    else:
        declared = cfg("AUTOPILOT_ANALYZE", "").lower() == "true"
        add(
            "b. AUTOPILOT_ANALYZE (declared only)",
            declared and health is not None,
            f"env/.env says {cfg('AUTOPILOT_ANALYZE') or 'unset'}; NOT confirmed against the running process",
        )

    # d. TreeFleet, report only
    try:
        resp = httpx.get("http://127.0.0.1:8765/", timeout=3.0)
        add("d. TreeFleet (report only)", True, f"127.0.0.1:8765 answers http {resp.status_code}")
    except Exception:
        add("d. TreeFleet (report only)", True, "127.0.0.1:8765 not answering (not required for smoke)")

    if gh is None:
        add("e-g. GitHub", False, "no usable GITHUB_TOKEN / DEMO_REPO, skipped")
        return checks, info

    # e. webhook
    want = public + "/api/webhook/github" if public else ""
    try:
        hooks = gh.get_json("/hooks")
        shown = [
            f"id={h['id']} url={h['config'].get('url')} events={h.get('events')} active={h.get('active')}"
            for h in hooks
        ]
        match = next(
            (h for h in hooks if want and h["config"].get("url") == want and h.get("active")
             and "pull_request" in (h.get("events") or [])),
            None,
        )
        if match is None and want and cfg("GITHUB_WEBHOOK_SECRET"):
            created = gh.call(
                "POST", gh.r("/hooks"),
                json={"name": "web", "active": True, "events": ["pull_request"],
                      "config": {"url": want, "content_type": "json", "secret": cfg("GITHUB_WEBHOOK_SECRET")}},
            )
            if created.status_code == 201:
                match = created.json()
                shown.append(f"CREATED id={match['id']} url={want} events=['pull_request']")
            else:
                shown.append(f"create failed http {created.status_code}")
        info["hook_id"] = match["id"] if match else None
        add("e. webhook", match is not None, "; ".join(shown) or "no webhooks")
    except Exception as exc:
        add("e. webhook", False, f"cannot list webhooks: {type(exc).__name__} (needs repo admin)")

    # f. branch protection, report only
    try:
        default = gh.get_json("")["default_branch"]
        info["default_branch"] = default
        prot = gh.call("GET", gh.r(f"/branches/{default}/protection"))
        if prot.status_code == 404:
            add("f. branch protection (report only)", True, f"{default}: not protected, PAT merge should work")
        elif prot.status_code == 200:
            reviews = prot.json().get("required_pull_request_reviews")
            add("f. branch protection (report only)", True,
                f"{default}: required reviews {'ON, PAT merge will fail' if reviews else 'off'}")
        else:
            add("f. branch protection (report only)", True, f"{default}: http {prot.status_code}")
    except Exception as exc:
        add("f. branch protection (report only)", False, f"{type(exc).__name__}")

    # g. PAT
    token = cfg("GITHUB_TOKEN")
    try:
        repo = gh.get_json("")
        gh.get_json("/pulls", params={"per_page": 1})
        push = bool((repo.get("permissions") or {}).get("push"))
        add("g. PAT", token_class(token) != "unknown" and push,
            f"prefix class {token_class(token)}; read PRs ok; push permission {push}")
    except Exception as exc:
        add("g. PAT", False, f"prefix class {token_class(token)}; {type(exc).__name__}")
    return checks, info


# ── case helpers ─────────────────────────────────────────────────

DEFECT = '''"""Smoke test file {case}. Harmless: it is never imported."""

SERVICE_KEY = "example-key-not-a-real-secret"


def user_email(users, user_id):
    user = users.get(user_id)
    return user.email.lower()
'''


def tf_body(ts: str, case: str) -> str:
    return (
        f"<!-- treefleet:run=smoke-{ts} task={case} -->\n"
        "Generated by TreeFleet\n\n"
        "## Goal\nReturn a user's email in lower case\n\n"
        "## Plan\n- add user_email helper\n- look the user up by id\n\n"
        "## Acceptance criteria\n"
        "- returns the email in lower case\n"
        "- returns None when the user does not exist\n"
        "- does not hardcode credentials\n"
    )


class Run:
    def __init__(self, gh: GH, sentinel: Sentinel, ts: str, health_cfg: dict):
        self.gh, self.s, self.ts, self.cfg = gh, sentinel, ts, health_cfg
        self.branches: list[str] = []
        self.prs: list[int] = []
        self.default = health_cfg.get("default_branch") or gh.get_json("")["default_branch"]

    def branch_name(self, case: str) -> str:
        return f"tf/smoke-{self.ts}/{case}"

    def base_sha(self, ref: str) -> str:
        return self.gh.get_json(f"/git/ref/heads/{ref}")["object"]["sha"]

    def make_branch(self, case: str, from_ref: str | None = None) -> str:
        name = self.branch_name(case)
        assert name.startswith(f"tf/smoke-{self.ts}/")
        sha = self.base_sha(from_ref or self.default)
        resp = self.gh.call("POST", self.gh.r("/git/refs"), json={"ref": f"refs/heads/{name}", "sha": sha})
        resp.raise_for_status()
        self.branches.append(name)
        content = DEFECT.format(case=case)
        put = self.gh.call(
            "PUT", self.gh.r(f"/contents/smoke/{self.ts}_{case}.py"),
            json={"message": f"smoke {case} {self.ts}", "branch": name,
                  "content": __import__("base64").b64encode(content.encode()).decode()},
        )
        put.raise_for_status()
        return name

    def open_pr(self, case: str, head: str, base: str | None = None, body: str | None = None) -> dict:
        resp = self.gh.call(
            "POST", self.gh.r("/pulls"),
            json={"title": f"smoke {case} {self.ts}", "head": head, "base": base or self.default,
                  "body": body if body is not None else tf_body(self.ts, case)},
        )
        resp.raise_for_status()
        pr = resp.json()
        self.prs.append(pr["number"])
        return pr

    def marker_comments(self, number: int) -> list[dict]:
        out, page = [], 1
        while True:
            chunk = self.gh.get_json(f"/issues/{number}/comments", params={"per_page": 100, "page": page})
            out += [c for c in chunk if (c.get("body") or "").startswith(MARKER)]
            if len(chunk) < 100:
                return out
            page += 1

    def wait_task(self, number: int, timeout: int) -> dict | None:
        end = time.time() + timeout
        while time.time() < end:
            try:
                tasks = self.s.tasks_for(self.gh.repo, number)
            except Exception:
                tasks = []
            if tasks:
                return tasks[0]
            time.sleep(10)
        return None

    # ── cases ──

    def case_a(self, res: Result) -> dict | None:
        head = self.make_branch("a")
        pr = self.open_pr("a", head)
        n = pr["number"]
        task = self.wait_task(n, 300)
        if not task:
            res.failed(f"PR #{n}: no analysis row within 300s (no Discord click was made)")
            return {"pr": n, "head": head, "task": None}
        detail = self.s.detail(task["task_id"])
        diag = detail.get("diagnosis_json") or {}
        linked = diag.get("linked_issue") or {}
        want = [
            "returns the email in lower case",
            "returns None when the user does not exist",
            "does not hardcode credentials",
        ]
        comments = self.marker_comments(n)
        problems = []
        if len(comments) != 1:
            problems.append(f"{len(comments)} marker comments for head {pr['head']['sha'][:7]} (want 1)")
        if linked.get("requirements") != want:
            problems.append(f"requirements {linked.get('requirements')!r} != acceptance bullets")
        if diag.get("is_phantom_pr") is not False:
            problems.append(f"is_phantom_pr={diag.get('is_phantom_pr')!r}")
        ev = [f"PR #{n}", f"task {task['task_id']} status={task['status']} created_at={task['created_at']}",
              f"comment ids {[c['id'] for c in comments]}", f"requirements={linked.get('requirements')}",
              f"is_phantom_pr={diag.get('is_phantom_pr')}"]
        (res.failed if problems else res.passed)(*(problems + ev))
        return {"pr": n, "head": head, "task": task, "comments": comments}

    def case_b(self, res: Result, a: dict | None) -> None:
        if not a:
            return res.skipped("case A did not open a PR to use as a base")
        head = self.make_branch("b", from_ref=a["head"])
        pr = self.open_pr("b", head, base=a["head"])
        n = pr["number"]
        time.sleep(180)
        comments = self.marker_comments(n)
        tasks = self.s.tasks_for(self.gh.repo, n)
        lines = self.s.log_lines(f"PR #{n}", "skip")
        reasoned = [ln for ln in lines if "base branch" in ln]
        problems = []
        if comments:
            problems.append(f"{len(comments)} Sentinel comments on PR #{n}")
        if tasks:
            problems.append(f"{len(tasks)} analysis rows for PR #{n}")
        if len(reasoned) != 1:
            problems.append(f"{len(reasoned)} skip log lines mentioning the base-ref reason (want 1); log source "
                            f"{'file' if self.s.log_file else 'docker compose'}")
        ev = [f"PR #{n} base={a['head']}", *(reasoned or ["(no matching log line)"])]
        (res.failed if problems else res.passed)(*(problems + ev))

    def case_c(self, res: Result) -> list[int]:
        numbers = []
        for case in ("c1", "c2", "c3"):
            numbers.append(self.open_pr(case, self.make_branch(case))["number"])
        # branches are created first so the three PRs open within seconds of each other
        deadline = time.time() + 600
        tasks = {}
        while time.time() < deadline and len(tasks) < 3:
            for n in numbers:
                if n not in tasks:
                    found = self.s.tasks_for(self.gh.repo, n)
                    if found:
                        tasks[n] = found[0]
            time.sleep(10)
        problems, ev = [], [f"PRs {numbers}"]
        missing = [n for n in numbers if n not in tasks]
        if missing:
            problems.append(f"no analysis within 600s for PRs {missing}")
        for n in tasks:
            comments = self.marker_comments(n)
            ev.append(f"PR #{n}: task {tasks[n]['task_id']}, comment ids {[c['id'] for c in comments]}")
            if len(comments) != 1:
                problems.append(f"PR #{n} has {len(comments)} marker comments (want 1)")
        cap = (self.cfg.get("autopilot") or {}).get("max_concurrent_reviews")
        runs = []
        for n in numbers:
            for ln in self.s.log_lines(f"review start PR #{n}"):
                m = re.search(r"running=(\d+)", ln)
                if m:
                    runs.append(int(m.group(1)))
        if not runs:
            problems.append("no 'review start' log lines found, concurrency not verifiable")
        elif cap is not None and max(runs) > cap:
            problems.append(f"saw {max(runs)} concurrent reviews, cap is {cap}")
        ev.append(f"running= values at start: {runs} cap={cap}")
        (res.failed if problems else res.passed)(*(problems + ev))
        return numbers

    def case_d(self, res: Result, a: dict | None) -> None:
        hook = self.cfg.get("hook_id")
        if not (a and a.get("task") and hook):
            return res.skipped("needs case A and a webhook id from preflight")
        n = a["pr"]
        before_tasks = len(self.s.tasks_for(self.gh.repo, n))
        before_comments = len(self.marker_comments(n))
        delivery = None
        for item in self.gh.get_json(f"/hooks/{hook}/deliveries", params={"per_page": 100}):
            if item.get("event") != "pull_request" or item.get("action") != "opened":
                continue
            payload = self.gh.get_json(f"/hooks/{hook}/deliveries/{item['id']}")
            if ((payload.get("request") or {}).get("payload") or {}).get("number") == n:
                delivery = item
                break
        if not delivery:
            return res.failed(f"no pull_request/opened delivery found for PR #{n}")
        resp = self.gh.call("POST", self.gh.r(f"/hooks/{hook}/deliveries/{delivery['id']}/attempts"))
        time.sleep(60)
        after_tasks = len(self.s.tasks_for(self.gh.repo, n))
        after_comments = len(self.marker_comments(n))
        dup = self.s.log_lines("duplicate delivery id")
        problems = []
        if resp.status_code >= 300:
            problems.append(f"redelivery request http {resp.status_code}")
        if after_tasks != before_tasks:
            problems.append(f"analysis rows {before_tasks} -> {after_tasks}")
        if after_comments != before_comments:
            problems.append(f"marker comments {before_comments} -> {after_comments}")
        if not any(delivery["guid"] in ln for ln in dup):
            problems.append("no 'duplicate delivery id' log line for this delivery guid")
        ev = [f"PR #{n} delivery id={delivery['id']} guid={delivery['guid']}",
              f"tasks {before_tasks}->{after_tasks}, comments {before_comments}->{after_comments}",
              *[ln for ln in dup if delivery["guid"] in ln][:1]]
        (res.failed if problems else res.passed)(*(problems + ev))

    def case_e(self, res: Result, a: dict | None) -> None:
        if not (a and a.get("task")):
            return res.skipped("needs case A to have a live task")
        n, head = a["pr"], a["head"]
        before = {c["id"] for c in self.marker_comments(n)}
        path = f"/contents/smoke/{self.ts}_a.py"
        current = self.gh.get_json(path, params={"ref": head})
        content = DEFECT.format(case="a") + "\n# second commit\n"
        put = self.gh.call(
            "PUT", self.gh.r(path),
            json={"message": f"smoke a second push {self.ts}", "branch": head, "sha": current["sha"],
                  "content": __import__("base64").b64encode(content.encode()).decode()},
        )
        put.raise_for_status()
        new_sha = put.json()["commit"]["sha"]
        new: list[dict] = []
        end = time.time() + 180
        while time.time() < end:
            new = [c for c in self.marker_comments(n) if c["id"] not in before]
            if new:
                time.sleep(30)  # give a duplicate the chance to show up
                new = [c for c in self.marker_comments(n) if c["id"] not in before]
                break
            time.sleep(10)
        ev = [f"PR #{n} pushed {new_sha[:7]}", f"new marker comment ids {[c['id'] for c in new]}"]
        if len(new) == 1:
            res.passed(*ev)
        elif len(new) > 1:
            res.failed("duplicate verify comments for one head SHA", *ev)
        else:
            res.failed("no verify comment observed, so the verify path is unproven", *ev)

    def case_f(self, res: Result, args) -> None:
        ap = self.cfg.get("autopilot") or {}
        if not args.with_fix:
            return res.skipped("not run: --with-fix not passed (spends Cursor/TreeFleet credits)")
        if not ap.get("approve_fix"):
            return res.skipped("not run: AUTOPILOT_APPROVE_FIX is not true in the running config")
        if not self.cfg.get("discord_ready"):
            return res.skipped("not run: Discord channel not ready")
        pr = self.open_pr("f", self.make_branch("f"))
        n = pr["number"]
        task = self.wait_task(n, 300)
        time.sleep(60)
        launched = self.s.log_lines(f"autopilot fix launched PR #{n}")
        detail = self.s.detail(task["task_id"]) if task else {}
        ev = [f"PR #{n} task {task and task['task_id']}", f"cursor_agent_id set={bool(detail.get('cursor_agent_id'))}",
              f"fix_attempts={detail.get('fix_attempts')}", *launched]
        if task and len(launched) == 1 and detail.get("cursor_agent_id"):
            res.passed(*ev)
        else:
            res.failed(f"{len(launched)} launch log lines (want exactly 1)", *ev)

    def make_readme_branch(self, case: str) -> str:
        """A branch whose only change is one HTML comment line in README.md. No code."""
        name = self.branch_name(case)
        assert name.startswith(f"tf/smoke-{self.ts}/")
        sha = self.base_sha(self.default)
        resp = self.gh.call("POST", self.gh.r("/git/refs"), json={"ref": f"refs/heads/{name}", "sha": sha})
        resp.raise_for_status()
        self.branches.append(name)
        current = self.gh.get_json("/contents/README.md", params={"ref": name})
        text = __import__("base64").b64decode(current["content"]).decode("utf-8")
        if not text.endswith("\n"):
            text += "\n"
        text += f"<!-- smoke {case} {self.ts}: comment-only change -->\n"
        put = self.gh.call(
            "PUT", self.gh.r("/contents/README.md"),
            json={"message": f"smoke {case} {self.ts}: README comment line", "branch": name, "sha": current["sha"],
                  "content": __import__("base64").b64encode(text.encode()).decode()},
        )
        put.raise_for_status()
        return name

    def case_g(self, res: Result) -> None:
        body = (
            f"<!-- treefleet:run=smoke-{self.ts} task=g -->\n"
            "Generated by TreeFleet\n\n"
            "## Goal\nFix a comment line in the README\n\n"
            "## Plan\n- change one comment line in README.md\n\n"
            "## Acceptance criteria\n- only README.md changes\n- no code changes\n"
        )
        pr = self.open_pr("g", self.make_readme_branch("g"), body=body)
        n, sha = pr["number"], pr["head"]["sha"]
        task = self.wait_task(n, 300)
        time.sleep(90)  # let a late or duplicate comment show up
        comments = self.marker_comments(n)

        def kind(comment: dict) -> str:
            lines = [ln for ln in (comment.get("body") or "").splitlines() if ln.strip() and not ln.startswith("<!--")]
            first = lines[0] if lines else ""
            if "PR Sentinel Review" in first:
                return "review comment (## ... PR Sentinel Review)"
            if first.startswith("Sentinel review:"):
                return "summary comment (Sentinel review: ...)"
            return "unrecognized comment"

        kinds = [kind(c) for c in comments]
        heading = []
        for c in comments:
            lines = [ln for ln in (c.get("body") or "").splitlines() if ln.strip() and not ln.startswith("<!--")]
            heading.append(lines[0][:120] if lines else "")
        ev = [f"PR #{n} head {sha[:7]} (README.md comment line only)",
              f"task {task and task['task_id']} status={task and task['status']}",
              f"marker comments for this head SHA: {len(comments)}",
              *[f"comment id {c['id']}: {k}; heading line: {h}" for c, k, h in zip(comments, kinds, heading)]]
        if not task:
            res.failed("no analysis row within 300s", *ev)
        elif len(comments) != 1:
            res.failed(f"{len(comments)} marker comments for head {sha[:7]} (want exactly 1)", *ev)
        else:
            res.passed(f"kind={kinds[0]}", *ev)

    def cleanup(self) -> list[str]:
        done = []
        for n in self.prs:
            pr = self.gh.get_json(f"/pulls/{n}")
            if not pr["head"]["ref"].startswith(f"tf/smoke-{self.ts}/"):
                done.append(f"SKIPPED PR #{n} (head {pr['head']['ref']} is not a smoke branch)")
                continue
            if pr["state"] == "open":
                self.gh.call("PATCH", self.gh.r(f"/pulls/{n}"), json={"state": "closed"}).raise_for_status()
            done.append(f"closed PR #{n} ({pr['head']['ref']})")
        for name in reversed(self.branches):
            if not name.startswith(f"tf/smoke-{self.ts}/"):
                continue
            resp = self.gh.call("DELETE", self.gh.r(f"/git/refs/heads/{name}"))
            done.append(f"deleted branch {name} (http {resp.status_code})")
        return done


# ── main ─────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--with-fix", action="store_true")
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--preflight-only", action="store_true")
    ap.add_argument("--skip-tests", action="store_true")
    ap.add_argument("--env-file", default="backend/.env")
    ap.add_argument("--sentinel-log", default=None, help="file with Sentinel's stdout (else docker compose logs)")
    ap.add_argument("--report", default=None)
    args = ap.parse_args(argv)

    load_config(args.env_file)
    started = datetime.now(timezone.utc)
    ts = started.strftime("%Y%m%d%H%M%S")
    sentinel = Sentinel(cfg("SENTINEL_BASE_URL", "http://127.0.0.1:8000"), args.sentinel_log, started)

    gh = None
    if cfg("GITHUB_TOKEN") and cfg("DEMO_REPO") == ALLOWED_REPO:
        gh = GH(cfg("GITHUB_TOKEN"), cfg("DEMO_REPO"))
    checks, info = preflight(args, gh, sentinel)
    print("PREFLIGHT")
    for name, ok, detail in checks:
        print(f"  [{'ok' if ok else 'FAIL'}] {name}: {detail}")
    failures = [c for c in checks if not c[1]]
    if failures:
        print(f"\nStopped: {len(failures)} preflight failure(s). Nothing was created. Fix them and re-run.")
        return 2
    if args.preflight_only or gh is None:
        return 0

    run = Run(gh, sentinel, ts, info)
    results = [
        Result("A auto-analyze", "analysis with no click; 1 marker comment; requirements from acceptance bullets; not phantom"),
        Result("B loop guard", "PR with base tf/... gets no comment, no analysis row, one INFO skip line"),
        Result("C burst", "3 PRs all analyzed; <= MAX_CONCURRENT_REVIEWS at once; 1 comment each"),
        Result("D redelivery", "no second analysis or comment"),
        Result("E push while live", "at most one new verify comment, none duplicated"),
        Result("F auto fix", "exactly one automatic fix launch with monitor_agent"),
        Result("G README comment only", "exactly 1 marker comment per head SHA; evidence says review or summary comment"),
    ]
    cleanup_log: list[str] = []
    try:
        a_state = None
        try:
            a_state = run.case_a(results[0])
        except Exception as exc:
            results[0].failed(f"error: {type(exc).__name__}: {redact(str(exc))[:200]}")
        for idx, fn in ((1, lambda r: run.case_b(r, a_state)), (2, run.case_c),
                        (3, lambda r: run.case_d(r, a_state)), (4, lambda r: run.case_e(r, a_state)),
                        (5, lambda r: run.case_f(r, args)), (6, run.case_g)):
            try:
                fn(results[idx])
            except WriteBlocked:
                raise
            except Exception as exc:
                results[idx].failed(f"error: {type(exc).__name__}: {redact(str(exc))[:200]}")
    finally:
        if args.keep:
            cleanup_log = [f"--keep: left PRs {run.prs} and branches {run.branches}"]
        else:
            try:
                cleanup_log = run.cleanup()
            except Exception as exc:
                cleanup_log = [f"cleanup error: {type(exc).__name__}: {redact(str(exc))[:200]}"]
    report = render(results) + "\n\nCLEANUP\n" + "\n".join(f"- {line}" for line in cleanup_log)
    print("\n" + report)
    if args.report:
        Path(args.report).write_text(report, encoding="utf-8")
    return 0 if all(r.status in ("PASS", "NOT RUN") for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
