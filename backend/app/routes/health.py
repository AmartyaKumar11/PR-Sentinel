import time

from fastapi import APIRouter

from app.config import settings
from app.database import get_db
from app.services.task_manager import get_health_stats

router = APIRouter()
_started_at = time.time()


@router.get("/api/health")
async def health():
    db = await get_db()
    stats = await get_health_stats(db)
    return {
        "status": "ok",
        "uptime_seconds": int(time.time() - _started_at),
        "reviews_completed": stats["reviews_completed"],
        "last_webhook_at": stats["last_webhook_at"],
        "llm_provider": settings.LLM_MODEL,
        "cache_size_kb": stats["cache_size_kb"],
        # Effective config of the running process. Booleans and numbers only, never secrets.
        "autopilot": {
            "analyze": settings.AUTOPILOT_ANALYZE,
            "approve_fix": settings.AUTOPILOT_APPROVE_FIX,
            "max_concurrent_reviews": settings.MAX_CONCURRENT_REVIEWS,
        },
        "discord_ready": _discord_ready(),
    }


def _discord_ready() -> bool:
    try:
        from app.discord.bot import bot

        return bool(bot.is_ready() and bot.channel is not None)
    except Exception:
        return False
