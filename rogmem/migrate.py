"""SQLite 版本化迁移（Hindsight P2 吸收）。

历史库的列补齐仍由 ``engine.connect`` 里幂等的 ALTER 引导（视为版本 0 基线）。
本模块用 ``PRAGMA user_version`` 登记从 1 起的显式步骤；新 schema 变更只加这里，
不再往 connect 堆无名 ALTER。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable

# 当前库应达到的版本。新增步骤时只加一档，并写进 _STEPS。
SCHEMA_VERSION = 2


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


_STEPS: list[tuple[int, Callable[[sqlite3.Connection], None]]] = [
    (1, _v1_defense_hits),
    (2, _v2_opening_session),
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
    return ran
