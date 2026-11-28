"""Global cap on concurrent full analyses.

In-process: this assumes a single uvicorn worker. With more workers each one
gets its own cap.
"""

from __future__ import annotations

import asyncio

from app.config import settings

_state: dict = {"loop": None, "size": None, "sem": None}


def review_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    size = max(1, int(settings.MAX_CONCURRENT_REVIEWS))
    if _state["sem"] is None or _state["loop"] is not loop or _state["size"] != size:
        _state.update(loop=loop, size=size, sem=asyncio.Semaphore(size))
    return _state["sem"]
