"""Global cap on concurrent full analyses.

In-process: this assumes a single uvicorn worker. With more workers each one
gets its own cap.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

from app.config import settings

logger = logging.getLogger(__name__)
_running = 0

_state: dict = {"loop": None, "size": None, "sem": None}


def review_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    size = max(1, int(settings.MAX_CONCURRENT_REVIEWS))
    if _state["sem"] is None or _state["loop"] is not loop or _state["size"] != size:
        _state.update(loop=loop, size=size, sem=asyncio.Semaphore(size))
    return _state["sem"]


@asynccontextmanager
async def review_slot(pr_number):
    """Hold a review slot and log how many analyses run at once."""
    global _running
    async with review_semaphore():
        _running += 1
        logger.info("review start PR #%s running=%d", pr_number, _running)
        try:
            yield
        finally:
            _running -= 1
            logger.info("review end PR #%s running=%d", pr_number, _running)
