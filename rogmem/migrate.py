"""SQLite 版本化迁移（Hindsight P2 吸收）。

历史库的列补齐仍由 ``engine.connect`` 里幂等的 ALTER 引导（视为版本 0 基线）。
本模块用 ``PRAGMA user_version`` 登记从 1 起的显式步骤；新 schema 变更只加这里，
不再往 connect 堆无名 ALTER。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable

# 当前库应达到的版本。新增步骤时只加一档，并写进 _STEPS。
SCHEMA_VERSION = 6


def current_version(con: sqlite3.Connection) -> int:
    row = con.execute("PRAGMA user_version").fetchone()
    return int(row[0] if row else 0)


def _set_version(con: sqlite3.Connection, version: int) -> None:
    # PRAGMA user_version 不接受绑定参数。
    con.execute(f"PRAGMA user_version = {int(version)}")


def _v1_defense_hits(con: sqlite3.Connection) -> None:
    """审计命中指纹（永不存原值）+ 决策计数。"""
    con.execute(
        """CREATE TABLE IF NOT EXISTS defense_hits (
             id INTEGER PRIMARY KEY,
             at TEXT NOT NULL,
             action TEXT NOT NULL,
             detector TEXT NOT NULL DEFAULT '',
             preview TEXT NOT NULL DEFAULT '',
             source_kind TEXT NOT NULL DEFAULT ''
           )"""
    )
    con.execute(
        "CREATE INDEX IF NOT EXISTS defense_hits_at ON defense_hits(at DESC, id DESC)"
    )
    con.execute(
        """CREATE TABLE IF NOT EXISTS defense_stats (
             action TEXT PRIMARY KEY,
             count INTEGER NOT NULL DEFAULT 0
           )"""
    )
    for action in ("allow", "redact", "block"):
        con.execute(
            "INSERT OR IGNORE INTO defense_stats(action, count) VALUES(?, 0)",
            (action,),
        )


def _v2_opening_session(con: sqlite3.Connection) -> None:
    """Carry each turn's session onto its opening row, so core can group excerpts by session
    without opening the archive. Runs once; the triggers keep it current afterwards."""
    columns = {row[1] for row in con.execute("PRAGMA table_info(source_openings)")}
    if not columns:
        return
    if "session_id" not in columns:
        con.execute("ALTER TABLE source_openings ADD COLUMN session_id TEXT NOT NULL DEFAULT ''")
    con.execute(
        """UPDATE source_openings
           SET session_id = IFNULL(
                 (SELECT s.session_id FROM sources s WHERE s.id = source_openings.id), '')"""
    )


def _v3_host_incidents(con: sqlite3.Connection) -> None:
    """Host black-box exception log table for runtime health telemetry."""
    from rogmem.health_telemetry import ensure_host_incidents_table

    ensure_host_incidents_table(con)



def _v4_recall_audit(con: sqlite3.Connection) -> None:
    """Seven-day search log and recall audit tables."""
    from rogmem.recall_audit import ensure_recall_audit_tables

    ensure_recall_audit_tables(con)


def _v5_sources_hotspot_indexes(con: sqlite3.Connection) -> None:
    """Indexes for admin source reads. Safe to repeat; does not rewrite rows."""
    exists = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sources'"
    ).fetchone()
    if not exists:
        return
    con.execute("CREATE INDEX IF NOT EXISTS sources_turn_id ON sources(turn_id)")
    con.execute(
        "CREATE INDEX IF NOT EXISTS sources_kind_ingested ON sources(kind, ingested_at, id)"
    )
    con.execute(
        """CREATE INDEX IF NOT EXISTS sources_facet
           ON sources(kind, agent_id, device_name, agent_name, project_ref, status)"""
    )
    con.execute(
        """CREATE INDEX IF NOT EXISTS sources_session_counts
           ON sources(kind, agent_id, lane, device_name, agent_name)"""
    )


def _ensure_child_vector_indexes(con: sqlite3.Connection) -> None:
    """Create covering indexes used by file-list vector counts; upgrade an earlier v6 index."""
    columns = [row[2] for row in con.execute("PRAGMA index_info(chunks_child_source)")]
    if columns and columns != ["source_id", "role"]:
        # Only the index is rebuilt. A savepoint keeps the old index if creation fails.
        con.execute("SAVEPOINT rebuild_chunks_child_source")
        try:
            con.execute("DROP INDEX chunks_child_source")
            con.execute(
                """CREATE INDEX chunks_child_source
                   ON chunks(source_id, role) WHERE role != 'parent'"""
            )
        except Exception:
            con.execute("ROLLBACK TO rebuild_chunks_child_source")
            con.execute("RELEASE rebuild_chunks_child_source")
            raise
        con.execute("RELEASE rebuild_chunks_child_source")
    else:
        con.execute(
            """CREATE INDEX IF NOT EXISTS chunks_child_source
               ON chunks(source_id, role) WHERE role != 'parent'"""
        )
    con.execute(
        """CREATE INDEX IF NOT EXISTS chunks_child_missing_vec
           ON chunks(source_id, role, vec_json)
           WHERE role != 'parent' AND vec_json IS NULL"""
    )


def _v6_admin_read_hotspots(con: sqlite3.Connection) -> None:
    """Eliminate cold random page-read amplification on /admin/sources?tab=file and /admin/skills.

    1) Extend source_cards with coverage / last_error / redacted and backfill file rows only
       (never scanning tens of thousands of session rows) so file list reads never cross
       sources.body overflow pages.
    2) Add covering partial index chunks_child_source so _child_vector_counts never reads
       chunks.text / chunks.vec_json overflow pages.
    3) Add covering index skill_uses_skill_agent_time so usage_summary avoids 2x full-table
       lookups on skill_uses.
    """
    tables = {
        row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "source_cards" in tables:
        card_cols = {row[1] for row in con.execute("PRAGMA table_info(source_cards)")}
        if "coverage" not in card_cols:
            con.execute("ALTER TABLE source_cards ADD COLUMN coverage TEXT NOT NULL DEFAULT ''")
        if "last_error" not in card_cols:
            con.execute("ALTER TABLE source_cards ADD COLUMN last_error TEXT NOT NULL DEFAULT ''")
        if "redacted" not in card_cols:
            con.execute("ALTER TABLE source_cards ADD COLUMN redacted INTEGER NOT NULL DEFAULT 0")
        if "sources" in tables:
            con.execute(
                """INSERT INTO source_cards(
                     id, kind, filename, ingested_at, pipeline, status,
                     body_chars, body_preview, coverage, last_error, redacted
                   )
                   SELECT
                     id,
                     IFNULL(kind, ''),
                     IFNULL(filename, ''),
                     IFNULL(ingested_at, ''),
                     IFNULL(pipeline, ''),
                     IFNULL(status, ''),
                     length(body),
                     replace(replace(substr(body, 1, 80), char(10), ' '), char(13), ' '),
                     IFNULL(coverage, ''),
                     IFNULL(last_error, ''),
                     IFNULL(redacted, 0)
                   FROM sources
                   WHERE kind = 'file'
                   ON CONFLICT(id) DO UPDATE SET
                     kind = excluded.kind,
                     filename = excluded.filename,
                     ingested_at = excluded.ingested_at,
                     pipeline = excluded.pipeline,
                     status = excluded.status,
                     coverage = excluded.coverage,
                     last_error = excluded.last_error,
                     redacted = excluded.redacted"""
            )
    if "chunks" in tables:
        _ensure_child_vector_indexes(con)
    if "skill_uses" in tables:
        con.execute(
            """CREATE INDEX IF NOT EXISTS skill_uses_skill_agent_time
               ON skill_uses(skill_id, agent_id, called_at, id)"""
        )


_STEPS: list[tuple[int, Callable[[sqlite3.Connection], None]]] = [
    (1, _v1_defense_hits),
    (2, _v2_opening_session),
    (3, _v3_host_incidents),
    (4, _v4_recall_audit),
    (5, _v5_sources_hotspot_indexes),
    (6, _v6_admin_read_hotspots),
]


def apply(con: sqlite3.Connection) -> int:
    """跑到 SCHEMA_VERSION。返回本轮新执行的步骤数。"""
    ver = current_version(con)
    ran = 0
    for target, step in _STEPS:
        if ver >= target:
            continue
        if target > SCHEMA_VERSION:
            break
        step(con)
        _set_version(con, target)
        ver = target
        ran += 1
    if ver < SCHEMA_VERSION:
        # 无对应步骤的版本空洞时直接抬到目标，避免卡死。
        _set_version(con, SCHEMA_VERSION)
    if ver == 6:
        # 开发期间的首版 v6 只索引了 source_id；已记录为 v6 的测试库也要补齐。
        # 正常数据库这里只读检查索引定义，不执行 DDL。
        columns = [row[2] for row in con.execute("PRAGMA index_info(chunks_child_source)")]
        if columns == ["source_id"]:
            _ensure_child_vector_indexes(con)
    return ran
