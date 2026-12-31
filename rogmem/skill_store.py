"""The hub's skill catalog.

Revisions are content-addressed. A push whose base is the current tip moves
the tip forward. A push whose base is anything else is merged with the tip,
so two devices editing one skill both keep their text. Nothing here asks a
person to pick a side.
"""

from __future__ import annotations

from collections import OrderedDict
import json
import os
import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

from rogmem.device_identity import display_device_name
from rogmem.skill_hub import content_hash, merge_files, resolve, slug, validate_files

_USE_ID = re.compile(r"^[A-Za-z0-9_-]{8,80}$")
_USE_REV = re.compile(r"^[0-9a-f]{64}$")
_LOCAL_HOST = frozenset({"本机", "localhost", "local"})


_ENSURE_LOCK = threading.Lock()
_ENSURED_CONNS: OrderedDict[int, sqlite3.Connection] = OrderedDict()
_ENSURED_DB_FILES: OrderedDict[tuple[str, int, int], bool] = OrderedDict()
_MAX_ENSURED_CONNS = 64
_MAX_ENSURED_DB_FILES = 128


def reset_ensure_cache() -> None:
    with _ENSURE_LOCK:
        _ENSURED_CONNS.clear()
        _ENSURED_DB_FILES.clear()


def _db_file_key(con: sqlite3.Connection) -> tuple[str, int, int] | None:
    try:
        rows = con.execute("PRAGMA database_list").fetchall()
    except sqlite3.Error:
        return None
    for row in rows:
        name = row[1] if len(row) > 1 else ""
        path = row[2] if len(row) > 2 else ""
        if name == "main" and path:
            try:
                real = os.path.realpath(path)
                st = os.stat(real)
                return (real, st.st_dev, st.st_ino)
            except OSError:
                return None
    return None


def _remember_ensured(con: sqlite3.Connection, file_key: tuple[str, int, int] | None) -> None:
    cid = id(con)
    with _ENSURE_LOCK:
        _ENSURED_CONNS[cid] = con
        _ENSURED_CONNS.move_to_end(cid)
        while len(_ENSURED_CONNS) > _MAX_ENSURED_CONNS:
            _ENSURED_CONNS.popitem(last=False)
        if file_key is not None:
            _ENSURED_DB_FILES[file_key] = True
            _ENSURED_DB_FILES.move_to_end(file_key)
            while len(_ENSURED_DB_FILES) > _MAX_ENSURED_DB_FILES:
                _ENSURED_DB_FILES.popitem(last=False)


_REQUIRED_TABLES = frozenset({"skill_revisions", "skill_tips", "skill_uses"})
_REQUIRED_INDEXES = frozenset(
    {
        "skill_revisions_skill",
        "skill_uses_skill_time",
        "skill_uses_skill_agent",
        "skill_uses_skill_agent_time",
    }
)


def _schema_ready(con: sqlite3.Connection) -> bool:
    """Pure read-only check so cold read requests do not execute DDL on ready databases."""
    rows = con.execute(
        """SELECT type, name FROM sqlite_master
           WHERE type IN ('table', 'index')
             AND name IN (
               'skill_revisions', 'skill_tips', 'skill_uses',
               'skill_revisions_skill', 'skill_uses_skill_time',
               'skill_uses_skill_agent', 'skill_uses_skill_agent_time'
             )"""
    ).fetchall()
    tables = {row[1] for row in rows if row[0] == "table"}
    indexes = {row[1] for row in rows if row[0] == "index"}
    if not (_REQUIRED_TABLES <= tables and _REQUIRED_INDEXES <= indexes):
        return False
    cols = {str(row[1]) for row in con.execute("PRAGMA table_info(skill_tips)")}
    return "enabled" in cols


def ensure(con: sqlite3.Connection, *, force: bool = False) -> None:
    if not force:
        cid = id(con)
        with _ENSURE_LOCK:
            cached = _ENSURED_CONNS.get(cid)
            if cached is con:
                _ENSURED_CONNS.move_to_end(cid)
                return
        file_key = _db_file_key(con)
        if file_key is not None:
            with _ENSURE_LOCK:
                known = file_key in _ENSURED_DB_FILES
            if known:
                has_table = con.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='skill_uses'"
                ).fetchone()
                if has_table is not None:
                    _remember_ensured(con, file_key)
                    return
        if _schema_ready(con):
            _remember_ensured(con, file_key)
            return
    else:
        file_key = _db_file_key(con)
    con.execute(
        """CREATE TABLE IF NOT EXISTS skill_revisions (
            rev TEXT PRIMARY KEY,
            skill_id TEXT NOT NULL,
            position TEXT NOT NULL,
            device_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            files_json TEXT NOT NULL
        )"""
    )
    con.execute(
        """CREATE TABLE IF NOT EXISTS skill_tips (
            id TEXT PRIMARY KEY,
            position TEXT NOT NULL,
            rev TEXT NOT NULL,
            device_id TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1
        )"""
    )
    con.execute("CREATE INDEX IF NOT EXISTS skill_revisions_skill ON skill_revisions(skill_id, created_at)")
    con.execute(
        """CREATE TABLE IF NOT EXISTS skill_uses (
            id TEXT PRIMARY KEY,
            skill_id TEXT NOT NULL,
            rev TEXT NOT NULL DEFAULT '',
            agent_id TEXT NOT NULL,
            device_id TEXT NOT NULL,
            device_name TEXT NOT NULL DEFAULT '',
            program TEXT NOT NULL DEFAULT '',
            host_name TEXT NOT NULL DEFAULT '',
            called_at TEXT NOT NULL,
            source TEXT NOT NULL
        )"""
    )
    con.execute("CREATE INDEX IF NOT EXISTS skill_uses_skill_time ON skill_uses(skill_id, called_at)")
    con.execute("CREATE INDEX IF NOT EXISTS skill_uses_skill_agent ON skill_uses(skill_id, agent_id)")
    con.execute(
        "CREATE INDEX IF NOT EXISTS skill_uses_skill_agent_time ON skill_uses(skill_id, agent_id, called_at, id)"
    )
    cols = {str(row[1]) for row in con.execute("PRAGMA table_info(skill_tips)")}
    if "enabled" not in cols:
        con.execute("ALTER TABLE skill_tips ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1")
    _remember_ensured(con, file_key)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _files_of(con: sqlite3.Connection, rev: str) -> dict[str, str]:
    if not rev:
        return {}
    row = con.execute("SELECT files_json FROM skill_revisions WHERE rev=?", (rev,)).fetchone()
    if row is None:
        return {}
    try:
        data = json.loads(row["files_json"] if isinstance(row, sqlite3.Row) else row[0])
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _tip(con: sqlite3.Connection, skill_id: str) -> sqlite3.Row | None:
    return con.execute("SELECT * FROM skill_tips WHERE id=?", (skill_id,)).fetchone()


def index(con: sqlite3.Connection) -> list[dict]:
    rows = con.execute(
        "SELECT id, position, rev, device_id, updated_at, enabled FROM skill_tips ORDER BY id"
    ).fetchall()
    return [
        {
            "id": row["id"],
            "position": row["position"],
            "rev": row["rev"],
            "device_id": row["device_id"],
            "updated_at": row["updated_at"],
            "enabled": bool(row["enabled"]) if row["enabled"] is not None else True,
        }
        for row in rows
    ]


def _catalog_id(value: str) -> str:
    text = str(value or "").strip()
    if not text or len(text) > 80 or any(part in text for part in ("/", "\\", "\x00")):
        return ""
    return text


def set_enabled(con: sqlite3.Connection, ids: list[str], enabled: bool) -> dict:
    """Turn skills on or off. The revision, the files, and the call log stay."""
    ensure(con)
    flag = 1 if enabled else 0
    updated: list[str] = []
    seen: set[str] = set()
    for raw in ids:
        skill_id = _catalog_id(raw)
        if not skill_id or skill_id in seen:
            continue
        seen.add(skill_id)
        cursor = con.execute("UPDATE skill_tips SET enabled=? WHERE id=?", (flag, skill_id))
        if cursor.rowcount:
            updated.append(skill_id)
    con.commit()
    return {"ok": True, "enabled": enabled, "updated": updated}


def pack(con: sqlite3.Connection, skill_id: str) -> dict | None:
    tip = _tip(con, skill_id)
    if tip is None:
        return None
    return {
        "ok": True,
        "id": tip["id"],
        "position": tip["position"],
        "rev": tip["rev"],
        "device_id": tip["device_id"],
        "files": _files_of(con, tip["rev"]),
    }


def _remember(con: sqlite3.Connection, skill_id: str, position: str, rev: str, device_id: str, files: dict[str, str]) -> None:
    con.execute(
        """INSERT INTO skill_revisions(rev, skill_id, position, device_id, created_at, files_json)
           VALUES(?,?,?,?,?,?)
           ON CONFLICT(rev) DO NOTHING""",
        (rev, skill_id, position, device_id, _now(), json.dumps(files, ensure_ascii=False)),
    )


def _claim(con: sqlite3.Connection, skill_id: str, position: str, rev: str, device_id: str, expected: str | None) -> bool:
    """Move the tip only if it is still the revision we merged against."""
    now = _now()
    if expected is None:
        try:
            con.execute(
                """INSERT INTO skill_tips(id, position, rev, device_id, updated_at)
                   VALUES(?,?,?,?,?)""",
                (skill_id, position, rev, device_id, now),
            )
        except sqlite3.IntegrityError:
            return False
        return True
    cursor = con.execute(
        """UPDATE skill_tips SET position=?, rev=?, device_id=?, updated_at=?
           WHERE id=? AND rev=?""",
        (position, rev, device_id, now, skill_id, expected),
    )
    return cursor.rowcount == 1


def _retarget(files: dict[str, str], skill_id: str, position: str) -> dict[str, str]:
    from rogmem.skill_hub import render_skill, split_front

    front, body = split_front(files.get("SKILL.md", ""))
    extra = {key: value for key, value in front.items() if key not in {"name", "description"}}
    return {**files, "SKILL.md": render_skill(skill_id, position or front.get("description") or "", body, extra)}


def accept(con: sqlite3.Connection, incoming: dict, device_id: str) -> dict:
    """Take a pack. Fast-forward when the sender based it on the tip; otherwise merge."""
    try:
        files = validate_files(incoming.get("files") or {})
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    position = str(incoming.get("position") or "").strip()
    requested = slug(str(incoming.get("id") or incoming.get("name") or ""))
    pinned = slug(str(incoming.get("update") or ""))
    catalog = index(con)
    if pinned:
        skill_id = pinned
    else:
        skill_id = resolve(catalog, requested, position) or requested
    if not skill_id:
        return {"ok": False, "error": "没有名字"}
    if skill_id != requested:
        files = _retarget(files, skill_id, position)
    if not position:
        from rogmem.skill_hub import position_of

        position = position_of(files)
    for _ in range(3):
        tip = _tip(con, skill_id)
        rev = content_hash(files)
        if tip is not None and tip["rev"] == rev:
            return {"ok": True, "action": "identical", "id": skill_id, "rev": rev, "position": tip["position"], "files": _files_of(con, rev) or files}
        if tip is None:
            _remember(con, skill_id, position, rev, device_id, files)
            if _claim(con, skill_id, position, rev, device_id, None):
                con.commit()
                return {"ok": True, "action": "created", "id": skill_id, "rev": rev, "position": position, "files": files}
            con.rollback()
            continue
        base = str(incoming.get("base") or "")
        if base == tip["rev"]:
            kept = position or tip["position"]
            _remember(con, skill_id, kept, rev, device_id, files)
            if _claim(con, skill_id, kept, rev, device_id, tip["rev"]):
                con.commit()
                return {"ok": True, "action": "fast_forward", "id": skill_id, "rev": rev, "position": kept, "files": files}
            con.rollback()
            continue
        ancestor = _files_of(con, base)
        tip_files = _files_of(con, tip["rev"])
        merged = merge_files(ancestor, tip_files, files, skill_id)
        merged_rev = content_hash(merged)
        merged_position = position or tip["position"]
        if merged_rev == tip["rev"]:
            return {"ok": True, "action": "identical", "id": skill_id, "rev": tip["rev"], "position": tip["position"], "files": tip_files}
        expected = tip["rev"]
        _remember(con, skill_id, merged_position, merged_rev, device_id, merged)
        if _claim(con, skill_id, merged_position, merged_rev, device_id, expected):
            con.commit()
            return {"ok": True, "action": "merged", "id": skill_id, "rev": merged_rev, "position": merged_position, "files": merged}
        con.rollback()
        files = merged
        position = merged_position
        incoming = {**incoming, "base": "", "files": merged}
    return {"ok": False, "error": "没有写上"}


def host_snapshot(agent) -> dict:
    """The host as it was when the call was written. Later renames do not flow back."""
    device_name = str(agent["device_name"] or "").strip()
    program = str(agent["program"] or "").strip()
    display = str(agent["display_name"] or "").replace("（本机）", "").strip()
    local = display.casefold() in _LOCAL_HOST
    if not local:
        for sep in (" · ", "·"):
            if display.startswith("本机" + sep):
                local = True
                break
    if local or not display:
        shown = display_device_name(device_name)
        display = f"{shown} · {program}" if program else shown
    return {
        "agent_id": str(agent["id"] or "").strip(),
        "device_id": str(agent["device_id"] or "").strip(),
        "device_name": device_name,
        "program": program,
        "host_name": display,
    }


def _clean_rev(value: str) -> str:
    text = (value or "").strip().lower()
    if _USE_REV.fullmatch(text):
        return text
    return ""


def _called_at(value: str, now: datetime) -> datetime | None:
    text = (value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    parsed = parsed.astimezone(timezone.utc)
    if parsed - now > timedelta(minutes=5):
        return now
    return parsed


def record_uses(con: sqlite3.Connection, agent, items, *, source: str) -> dict:
    """Append call events. A repeated id is accepted and does not add a second row."""
    ensure(con)
    if source not in {"hint", "skills"}:
        source = "hint"
    snap = host_snapshot(agent)
    if not snap["agent_id"]:
        return {"ok": False, "accepted": [], "dropped": []}
    now = datetime.now(timezone.utc)
    accepted: list[str] = []
    dropped: list[str] = []
    batch = list(items)[:100] if isinstance(items, list) else []
    for raw in batch:
        event_id = ""
        if not isinstance(raw, dict):
            dropped.append(event_id)
            continue
        event_id = str(raw.get("id") or "").strip()
        skill_id = str(raw.get("skill_id") or "").strip()
        if _USE_ID.fullmatch(event_id) is None or not skill_id or slug(skill_id) != skill_id:
            dropped.append(event_id)
            continue
        called = _called_at(str(raw.get("at") or ""), now)
        if called is None:
            dropped.append(event_id)
            continue
        con.execute(
            """INSERT INTO skill_uses(
                   id, skill_id, rev, agent_id, device_id, device_name, program, host_name, called_at, source
               ) VALUES(?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(id) DO NOTHING""",
            (
                event_id,
                skill_id,
                _clean_rev(str(raw.get("rev") or "")),
                snap["agent_id"],
                snap["device_id"],
                snap["device_name"],
                snap["program"],
                snap["host_name"],
                called.isoformat(),
                source,
            ),
        )
        accepted.append(event_id)
    con.commit()
    return {"ok": True, "accepted": accepted, "dropped": dropped}


def _later(new: dict, old: dict | None) -> bool:
    if old is None:
        return True
    if new["called_at"] != old["called_at"]:
        return new["called_at"] > old["called_at"]
    return new["id"] > old["id"]


def usage_summary(con: sqlite3.Connection) -> dict[str, dict]:
    """Counts and the latest call, aggregated in SQL. Names stay the ones written then."""
    ensure(con)
    rows = con.execute(
        """WITH host_counts AS (
               SELECT
                   skill_id,
                   agent_id,
                   COUNT(*) AS count,
                   MAX(called_at) AS max_called_at
               FROM skill_uses
               GROUP BY skill_id, agent_id
           ),
           host_latest AS (
               SELECT
                   u.skill_id,
                   u.agent_id,
                   u.id,
                   u.device_name,
                   u.program,
                   u.host_name,
                   u.called_at,
                   hc.count,
                   ROW_NUMBER() OVER (
                       PARTITION BY u.skill_id, u.agent_id
                       ORDER BY u.called_at DESC, u.id DESC
                   ) AS rn
               FROM skill_uses u
               JOIN host_counts hc
                 ON hc.skill_id = u.skill_id
                AND hc.agent_id = u.agent_id
                AND u.called_at = hc.max_called_at
           )
           SELECT skill_id, agent_id, id, device_name, program, host_name, called_at, count
           FROM host_latest
           WHERE rn = 1
           ORDER BY skill_id, count DESC, COALESCE(host_name, '') ASC"""
    ).fetchall()
    grouped: dict[str, dict] = {}
    for row in rows:
        skill_id = str(row["skill_id"] or "")
        bucket = grouped.get(skill_id)
        if bucket is None:
            bucket = {"total": 0, "hosts": [], "latest": None}
            grouped[skill_id] = bucket
        count = int(row["count"] or 0)
        event = {
            "id": str(row["id"] or ""),
            "agent_id": str(row["agent_id"] or ""),
            "device_name": str(row["device_name"] or ""),
            "program": str(row["program"] or ""),
            "host_name": str(row["host_name"] or ""),
            "called_at": str(row["called_at"] or ""),
        }
        bucket["total"] += count
        if _later(event, bucket["latest"]):
            bucket["latest"] = event
        bucket["hosts"].append(
            {
                "agent_id": event["agent_id"],
                "device_name": event["device_name"],
                "program": event["program"],
                "host_name": event["host_name"],
                "called_at": event["called_at"],
                "count": count,
            }
        )
    out: dict[str, dict] = {}
    for skill_id, bucket in grouped.items():
        hosts = bucket["hosts"]
        hosts.sort(key=lambda item: (-int(item["count"]), str(item.get("host_name") or "")))
        latest = bucket["latest"]
        if isinstance(latest, dict):
            latest = {key: value for key, value in latest.items() if key != "id"}
        out[skill_id] = {
            "total": bucket["total"],
            "hosts": hosts,
            "latest": latest,
        }
    return out
