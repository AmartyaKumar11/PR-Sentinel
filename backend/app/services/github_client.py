"""GitHub REST API wrapper (BUILD-SEQUENCE Phase 1.1)."""

from __future__ import annotations

import asyncio
import base64
import json
import re

import httpx

from app.config import settings
from app.services.graph_builder import is_supported_source
from app.services.origin import (
    has_acceptance_section,
    is_treefleet_pr,
    pseudo_issue,
    strip_noise,
    with_marker,
)


class FileSkipped(Exception):
    """A file the graph fetch deliberately did not read (too large, or no inline content)."""

    def __init__(self, path: str, reason: str):
        super().__init__(f"{path}: {reason}")
        self.path = path
        self.reason = reason


_RETRY_STATUSES = {403, 429}
_FETCH_ATTEMPTS = 4
_sleep = asyncio.sleep


class GitHubClient:
    def __init__(self, token: str | None = None, owner: str | None = None, repo: str | None = None):
        self.owner = owner
        self.repo = repo
        self.token = token if token is not None else settings.GITHUB_TOKEN
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        # gho_ = gh auth oauth; ghp_/github_pat_ = classic/fine-grained PATs
        if (
            self.token
            and self.token.startswith(("ghp_", "github_pat_", "gho_"))
            and "YOUR_" not in self.token
        ):
            headers["Authorization"] = f"Bearer {self.token}"
        self._client = httpx.AsyncClient(
            base_url="https://api.github.com",
            headers=headers,
            timeout=30.0,
        )

    def set_repo(self, full_name: str) -> None:
        self.owner, self.repo = full_name.split("/", 1)

    async def close(self) -> None:
        await self._client.aclose()

    async def get_pr_diff(self, owner: str, repo: str, pr_number: int) -> str:
        r = await self._client.get(
            f"/repos/{owner}/{repo}/pulls/{pr_number}",
            headers={"Accept": "application/vnd.github.v3.diff"},
        )
        r.raise_for_status()
        text = r.text
        if len(text) <= 12000:
            return text
        return text[:6000] + "\n... truncated ...\n" + text[-6000:]

    async def get_pr_files(self, owner: str, repo: str, pr_number: int) -> list[dict]:
        r = await self._client.get(f"/repos/{owner}/{repo}/pulls/{pr_number}/files")
        r.raise_for_status()
        return [
            {
                "filename": f.get("filename", ""),
                "status": f.get("status", ""),
                "additions": f.get("additions", 0),
                "deletions": f.get("deletions", 0),
                "patch": f.get("patch") or "",
            }
            for f in r.json()
        ]

    async def get_commit_status(self, owner: str, repo: str, sha: str) -> dict:
        r = await self._client.get(f"/repos/{owner}/{repo}/commits/{sha}/status")
        r.raise_for_status()
        return r.json()

    async def get_check_runs(self, owner: str, repo: str, sha: str) -> list:
        r = await self._client.get(f"/repos/{owner}/{repo}/commits/{sha}/check-runs")
        r.raise_for_status()
        return r.json().get("check_runs") or []

    async def get_pr_info(self, owner: str, repo: str, pr_number: int) -> dict:
        r = await self._client.get(f"/repos/{owner}/{repo}/pulls/{pr_number}")
        r.raise_for_status()
        pr = r.json()
        return {
            "title": pr.get("title", ""),
            "body": pr.get("body") or "",
            "head_sha": (pr.get("head") or {}).get("sha", ""),
            "branch": (pr.get("head") or {}).get("ref", ""),
            "state": pr.get("state", ""),
            "draft": bool(pr.get("draft")),
            "node_id": pr.get("node_id") or "",
            "mergeable": pr.get("mergeable"),
        }

    async def get_linked_issue(self, owner: str, repo: str, pr_number: int) -> dict | None:
        info = await self.get_pr_info(owner, repo, pr_number)
        if is_treefleet_pr(info["branch"], info["body"]) or has_acceptance_section(info["body"]):
            spec = pseudo_issue(info["body"])
            if spec is not None:
                return spec
        issue_num = _find_issue_number(info["body"], info["branch"])
        if issue_num is None:
            return None
        ir = await self._client.get(f"/repos/{owner}/{repo}/issues/{issue_num}")
        if ir.status_code == 404:
            return None
        ir.raise_for_status()
        issue = ir.json()
        return {
            "number": issue["number"],
            "title": issue.get("title", ""),
            "body": (issue.get("body") or "")[:2000],
            "labels": [lb.get("name") for lb in issue.get("labels", [])],
            "state": issue.get("state"),
        }

    async def get_file_content(self, owner: str, repo: str, path: str, ref: str) -> str:
        r = await self._client.get(
            f"/repos/{owner}/{repo}/contents/{path}",
            params={"ref": ref},
        )
        r.raise_for_status()
        data = r.json()
        content = base64.b64decode(data.get("content", "")).decode("utf-8", errors="replace")
        lines = content.splitlines()
        if len(lines) <= 200:
            return content
        # Keep a middle window around line 100
        start = max(0, 90)
        end = min(len(lines), 110)
        return "\n".join(lines[start:end])

    async def fetch_source(self, owner: str, repo: str, path: str, ref: str, max_bytes: int) -> str:
        """Full file text for the graph fetch. No line truncation.

        Retries 403 and 429 with backoff (Retry-After wins when present). Raises FileSkipped for a file over
        max_bytes or one GitHub will not inline, and raises on any other failure.
        """
        for attempt in range(_FETCH_ATTEMPTS):
            r = await self._client.get(f"/repos/{owner}/{repo}/contents/{path}", params={"ref": ref})
            if r.status_code in _RETRY_STATUSES and attempt < _FETCH_ATTEMPTS - 1:
                try:
                    delay = float(r.headers.get("retry-after", ""))
                except ValueError:
                    delay = 0.5 * 2**attempt
                await _sleep(min(max(delay, 0.0), 10.0))
                continue
            r.raise_for_status()
            data = r.json()
            if not isinstance(data, dict):
                raise FileSkipped(path, "not a file")
            if int(data.get("size") or 0) > max_bytes:
                raise FileSkipped(path, f"{data.get('size')} bytes is over the {max_bytes} byte cap")
            if data.get("encoding") != "base64":
                raise FileSkipped(path, "GitHub returned no inline content")
            return base64.b64decode(data.get("content") or "").decode("utf-8", errors="replace")
        raise RuntimeError("unreachable")

    async def read_text(self, owner: str, repo: str, path: str, ref: str) -> str | None:
        """Full file text. None when the path is missing. Does not truncate."""
        response = await self._client.get(
            f"/repos/{owner}/{repo}/contents/{path}",
            params={"ref": ref},
        )
        if response.status_code != 200:
            return None
        data = response.json()
        if not isinstance(data, dict) or data.get("encoding") != "base64":
            return None
        return base64.b64decode(data.get("content") or "").decode("utf-8", errors="replace")

    async def list_dir(self, owner: str, repo: str, path: str, ref: str) -> list[str]:
        response = await self._client.get(
            f"/repos/{owner}/{repo}/contents/{path}",
            params={"ref": ref},
        )
        if response.status_code != 200:
            return []
        data = response.json()
        if not isinstance(data, list):
            return []
        return [item["path"] for item in data if item.get("type") == "file" and item.get("path")]

    async def get_file_tree(
        self, owner: str, repo: str, ref: str, path_filter: str = ""
    ) -> list[str]:
        r = await self._client.get(
            f"/repos/{owner}/{repo}/git/trees/{ref}",
            params={"recursive": "1"},
        )
        r.raise_for_status()
        out = []
        for item in r.json().get("tree", []):
            if item.get("type") != "blob":
                continue
            p = item["path"]
            if path_filter and not p.startswith(path_filter):
                continue
            if not is_supported_source(p):
                continue
            out.append(p)
        return out

    async def list_tree_paths(self, owner: str, repo: str, ref: str) -> list[str]:
        """Every blob path. One recursive call, then one request per subtree if GitHub truncates."""
        response = await self._client.get(
            f"/repos/{owner}/{repo}/git/trees/{ref}",
            params={"recursive": "1"},
        )
        if response.status_code != 200:
            return []
        data = response.json()
        if not data.get("truncated"):
            return [item["path"] for item in data.get("tree") or [] if item.get("type") == "blob" and item.get("path")]
        return await self._walk_tree(owner, repo, data.get("sha") or ref, "")

    async def _walk_tree(self, owner: str, repo: str, sha: str, prefix: str) -> list[str]:
        response = await self._client.get(f"/repos/{owner}/{repo}/git/trees/{sha}")
        if response.status_code != 200:
            return []
        paths = []
        for item in response.json().get("tree") or []:
            name = item.get("path") or ""
            path = f"{prefix}/{name}" if prefix else name
            if item.get("type") == "blob":
                paths.append(path)
            elif item.get("type") == "tree" and item.get("sha"):
                paths.extend(await self._walk_tree(owner, repo, item["sha"], path))
        return paths

    async def post_comment(self, owner: str, repo: str, pr_number: int, body: str) -> dict:
        r = await self._client.post(
            f"/repos/{owner}/{repo}/issues/{pr_number}/comments",
            json={"body": with_marker(body)},
        )
        r.raise_for_status()
        data = r.json()
        return {"id": data.get("id"), "html_url": data.get("html_url")}

    async def create_issue(
        self, owner: str, repo: str, title: str, body: str, labels: list[str] | None = None
    ) -> dict:
        payload: dict = {"title": title, "body": with_marker(body)}
        if labels:
            payload["labels"] = labels
        r = await self._client.post(f"/repos/{owner}/{repo}/issues", json=payload)
        r.raise_for_status()
        data = r.json()
        return {"number": data.get("number"), "id": data.get("id"), "html_url": data.get("html_url")}

    # ── aliases used by earlier tools/tests ──
    async def fetch_pr_diff(self, pr_number: int, max_chars: int = 12000) -> str:
        text = await self.get_pr_diff(self.owner, self.repo, pr_number)
        return text[:max_chars]

    async def fetch_linked_issue(self, pr_number: int) -> dict | None:
        return await self.get_linked_issue(self.owner, self.repo, pr_number)

    async def fetch_file_content(self, path: str, ref: str) -> str:
        return await self.get_file_content(self.owner, self.repo, path, ref)

    async def list_files(self, ref: str, path_filter: str = "") -> list[str]:
        return await self.get_file_tree(self.owner, self.repo, ref, path_filter)

    async def merge_pr(self, owner: str, repo: str, pr_number: int, merge_method: str = "squash") -> dict:
        r = await self._client.put(
            f"/repos/{owner}/{repo}/pulls/{pr_number}/merge",
            json={"merge_method": merge_method},
        )
        if r.status_code >= 400:
            return {"merged": False, "message": _github_error(r.text)}
        data = r.json()
        return {"merged": bool(data.get("merged")), "message": data.get("message", "")}

    async def _mark_ready(self, node_id: str) -> dict | None:
        # REST cannot clear draft. GraphQL markPullRequestReadyForReview can.
        query = """
        mutation($prId: ID!) {
            markPullRequestReadyForReview(input: {pullRequestId: $prId}) {
                pullRequest { id isDraft }
            }
        }
        """
        response = await self._client.post(
            "/graphql",
            json={"query": query, "variables": {"prId": node_id}},
        )
        if response.status_code >= 400:
            return {"merged": False, "message": response.text[:300]}
        errors = (response.json() or {}).get("errors") or []
        if errors:
            return {"merged": False, "message": errors[0].get("message", "Could not mark the pull request ready")}
        return None

    async def update_branch(self, owner: str, repo: str, pr_number: int) -> dict:
        """Merge the base branch into the PR head. Works when the base is stale and there is no real conflict."""
        info = await self.get_pr_info(owner, repo, pr_number)
        sha = info.get("head_sha") or ""
        if not sha:
            return {"ok": False, "message": "Pull request has no head SHA", "head_sha": ""}
        response = await self._client.put(
            f"/repos/{owner}/{repo}/pulls/{pr_number}/update-branch",
            json={"expected_head_sha": sha},
        )
        if response.status_code in (200, 202):
            return {"ok": True, "message": "", "head_sha": sha}
        return {"ok": False, "message": _github_error(response.text), "head_sha": sha}

    async def merge_pr_safe(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        merge_method: str = "squash",
        ignore_mergeable: bool = False,
    ) -> dict:
        """Mark ready if the pull request is a draft, then merge."""
        info = await self.get_pr_info(owner, repo, pr_number)
        if info.get("mergeable") is False and not ignore_mergeable:
            return {
                "merged": False,
                "message": (
                    "This pull request has merge conflicts with the base branch. "
                    "GitHub will not merge it until those conflicts are resolved."
                ),
            }
        if info.get("draft"):
            node_id = info.get("node_id")
            if not node_id:
                return {"merged": False, "message": "Pull request is a draft and has no node_id"}
            failed = await self._mark_ready(node_id)
            if failed:
                return failed
            await asyncio.sleep(2)
        return await self.merge_pr(owner, repo, pr_number, merge_method)

    async def close_pr(self, owner: str, repo: str, pr_number: int) -> dict:
        r = await self._client.patch(
            f"/repos/{owner}/{repo}/pulls/{pr_number}",
            json={"state": "closed"},
        )
        if r.status_code >= 400:
            return {"closed": False, "message": r.text[:300]}
        return {"closed": True, "message": ""}

    async def post_pr_review(self, pr_number: int, review_body: str) -> dict:
        result = await self.post_comment(self.owner, self.repo, pr_number, review_body)
        return {"comment_id": result.get("id"), "url": result.get("html_url")}


def is_merge_conflict(result: dict) -> bool:
    return "merge conflict" in (result.get("message") or "").lower()


def _github_error(body: str) -> str:
    try:
        message = (json.loads(body).get("message") or "").strip()
    except json.JSONDecodeError:
        message = body.strip()
    if "merge conflict" in message.lower():
        return (
            "This pull request has merge conflicts with the base branch. "
            "GitHub will not merge it until those conflicts are resolved."
        )
    return (message or "GitHub rejected the merge.")[:300]


def _find_issue_number(body: str, branch: str) -> int | None:
    m = re.search(r"#(\d+)", strip_noise(body))
    if m:
        return int(m.group(1))
    m = re.search(r"(?:feature|fix|issue)[/-](\d+)", branch or "")
    if m:
        return int(m.group(1))
    return None
