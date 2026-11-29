"""Bounded-parallel, size-capped file fetch for the dependency graph and the coverage pass."""

from __future__ import annotations

import asyncio
import logging

from app.config import settings
from app.services.github_client import FileSkipped, GitHubClient

logger = logging.getLogger(__name__)


async def fetch_files(
    gh: GitHubClient,
    owner: str,
    repo: str,
    ref: str,
    paths: list[str],
    memo: dict[str, str] | None = None,
) -> tuple[dict[str, str], dict[str, str]]:
    """Return (path -> text, path -> reason it was not read). Nothing is dropped silently.

    `memo` holds texts already read for this ref, so a second pass over overlapping paths costs no calls.
    """
    memo = memo if memo is not None else {}
    max_bytes = settings.GRAPH_MAX_FILE_BYTES
    gate = asyncio.Semaphore(max(1, settings.GRAPH_FETCH_CONCURRENCY))
    failed: dict[str, str] = {}

    async def one(path: str) -> None:
        if path in memo:
            return
        async with gate:
            try:
                memo[path] = await gh.fetch_source(owner, repo, path, ref, max_bytes)
            except FileSkipped as e:
                failed[path] = e.reason
                logger.warning("graph fetch skipped %s: %s", path, e.reason)
            except Exception as e:
                failed[path] = f"{type(e).__name__}: {e}"
                logger.warning("graph fetch failed for %s: %s", path, failed[path])

    await asyncio.gather(*(one(p) for p in paths))
    return {p: memo[p] for p in paths if p in memo}, failed
