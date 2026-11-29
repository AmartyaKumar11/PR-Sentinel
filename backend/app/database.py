import asyncio

import aiosqlite

from app.config import settings

_db: aiosqlite.Connection | None = None

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id                  TEXT PRIMARY KEY,
    repo                TEXT NOT NULL,
    pr_number           INTEGER NOT NULL,
    head_sha            TEXT NOT NULL,
    severity            TEXT NOT NULL
                        CHECK(severity IN ('TRIVIAL','LOW','MEDIUM','HIGH','CRITICAL')),
    action              TEXT NOT NULL
                        CHECK(action IN ('skip','comment_only','dispatch','dispatch_urgent')),
    diagnosis_json      TEXT,
    triage_json         TEXT,
    review_markdown     TEXT,
    composer_prompt     TEXT,
    affected_files      TEXT,
    blast_radius_json   TEXT,
    suggested_fix       TEXT,
    status              TEXT NOT NULL DEFAULT 'pending'
                        CHECK(status IN ('pending','dispatched','accepted',
                                         'in_progress','resolved','error','dismissed')),
    github_comment_id   INTEGER,
    github_comment_url  TEXT,
    github_issue_id     INTEGER,
    created_at          TEXT NOT NULL,
    dispatched_at       TEXT,
    accepted_at         TEXT,
    resolved_at         TEXT,
    resolved_sha        TEXT,
    verification_json   TEXT,
    is_verified         INTEGER DEFAULT 0,
    jev_confidences     TEXT,
    requirement_scores  TEXT,
    cursor_agent_id     TEXT,
    quality_gate_json   TEXT
);

CREATE TABLE IF NOT EXISTS trace_steps (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id         TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    step_number     INTEGER NOT NULL,
    phase           TEXT NOT NULL
                    CHECK(phase IN ('diagnose','triage','dispatch','verify')),
    type            TEXT NOT NULL
                    CHECK(type IN ('thought','action','observation','answer','error')),
    content         TEXT NOT NULL,
    tool_name       TEXT,
    tool_args       TEXT,
    elapsed_ms      INTEGER,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pending_analysis (
    id          TEXT PRIMARY KEY,
    repo        TEXT NOT NULL,
    pr_number   INTEGER NOT NULL,
    head_sha    TEXT NOT NULL,
    title       TEXT,
    body        TEXT,
    author      TEXT,
    files_json  TEXT,
    head_ref    TEXT,
    base_ref    TEXT,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cache (
    cache_key       TEXT PRIMARY KEY,
    value           TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    expires_at      TEXT
);

CREATE TABLE IF NOT EXISTS webhook_deliveries (
    delivery_id  TEXT PRIMARY KEY,
    received_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS verify_runs (
    repo      TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    head_sha  TEXT NOT NULL,
    PRIMARY KEY (repo, pr_number, head_sha)
);

CREATE TABLE IF NOT EXISTS summary_comments (
    repo      TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    head_sha  TEXT NOT NULL,
    PRIMARY KEY (repo, pr_number, head_sha)
);

CREATE TABLE IF NOT EXISTS auto_fixes (
    repo      TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    head_sha  TEXT NOT NULL,
    PRIMARY KEY (repo, pr_number, head_sha)
);

CREATE INDEX IF NOT EXISTS idx_tasks_repo_pr ON tasks(repo, pr_number);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_repo_pending ON tasks(repo, status)
    WHERE status IN ('pending', 'dispatched', 'accepted', 'in_progress');
CREATE INDEX IF NOT EXISTS idx_trace_task ON trace_steps(task_id);
CREATE INDEX IF NOT EXISTS idx_trace_task_phase ON trace_steps(task_id, phase);
CREATE INDEX IF NOT EXISTS idx_pending_repo_pr ON pending_analysis(repo, pr_number);

CREATE TABLE IF NOT EXISTS repo_context (
    repo_full_name    TEXT PRIMARY KEY,
    hard_facts        TEXT NOT NULL DEFAULT '{}',
    conventions       TEXT NOT NULL DEFAULT '{}',
    config_hashes     TEXT NOT NULL DEFAULT '{}',
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    version           INTEGER NOT NULL DEFAULT 1,
    full_index_done   INTEGER NOT NULL DEFAULT 0,
    instruction_text  TEXT NOT NULL DEFAULT ''
);
"""


async def get_db() -> aiosqlite.Connection:
    global _db
    if _db is not None:
        return _db
    async with _init_lock():
        if _db is None:
            conn = await aiosqlite.connect(settings.DATABASE_PATH)
            conn.row_factory = aiosqlite.Row
            # WAL needs a real file; :memory: stays in rollback journal mode.
            if settings.DATABASE_PATH != ":memory:":
                await conn.execute("PRAGMA journal_mode=WAL")
            await conn.execute("PRAGMA foreign_keys=ON")
            await _init_schema(conn)
            _db = conn
    return _db


_lock_state: dict = {}


def _init_lock() -> asyncio.Lock:
    """One init at a time, so concurrent first requests do not migrate twice."""
    loop = asyncio.get_running_loop()
    if _lock_state.get("loop") is not loop:
        _lock_state.update(loop=loop, lock=asyncio.Lock())
    return _lock_state["lock"]


async def _init_schema(db: aiosqlite.Connection) -> None:
    await db.executescript(_SCHEMA)
    await _migrate_columns(db)
    await db.commit()


async def _migrate_columns(db: aiosqlite.Connection) -> None:
    """Add columns introduced after v1 without wiping existing DBs."""
    cur = await db.execute("PRAGMA table_info(tasks)")
    existing = {row[1] for row in await cur.fetchall()}
    for col, decl in (
        ("jev_confidences", "TEXT"),
        ("requirement_scores", "TEXT"),
        ("cursor_agent_id", "TEXT"),
        ("quality_gate_json", "TEXT"),
        ("fix_attempts", "INTEGER"),
        ("prompt_history", "TEXT"),
    ):
        if col not in existing:
            await db.execute(f"ALTER TABLE tasks ADD COLUMN {col} {decl}")
    # One pending row per (repo, pr, sha). Drop older duplicates before the unique index.
    await db.execute(
        "DELETE FROM pending_analysis WHERE rowid NOT IN "
        "(SELECT MAX(rowid) FROM pending_analysis GROUP BY repo, pr_number, head_sha)"
    )
    await db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_pending_repo_pr_sha "
        "ON pending_analysis(repo, pr_number, head_sha)"
    )
    cur = await db.execute("PRAGMA table_info(repo_context)")
    context_cols = {row[1] for row in await cur.fetchall()}
    for col, decl in (
        ("full_index_done", "INTEGER NOT NULL DEFAULT 0"),
        ("instruction_text", "TEXT NOT NULL DEFAULT ''"),
    ):
        if context_cols and col not in context_cols:
            await db.execute(f"ALTER TABLE repo_context ADD COLUMN {col} {decl}")


async def close_db() -> None:
    global _db
    if _db:
        await _db.close()
        _db = None
