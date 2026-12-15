"""Skill-use events: who called which skill, and the catalog column that reads them."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from rogmem import skill_hub, skill_store
from rogmem.ui import skills_page


def _con() -> sqlite3.Connection:
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    skill_store.ensure(con)
    return con


def _agent(**overrides) -> dict:
    agent = {
        "id": "host-1",
        "device_id": "dev-1",
        "device_name": "工作室",
        "program": "Cursor",
        "display_name": "工作室 · Cursor",
    }
    agent.update(overrides)
    return agent


def _use(event_id: str, skill_id: str = "lane-pack", at: str = "2026-12-12T10:59:30+00:00", rev: str = "") -> dict:
    return {"id": event_id, "skill_id": skill_id, "rev": rev, "at": at}


def test_events_count_by_skill_and_host_and_keep_the_latest_call():
    con = _con()
    first = _agent()
    second = _agent(id="host-2", device_id="dev-2", device_name="另一台", program="Hermes", display_name="另一台 · Hermes")
    skill_store.record_uses(con, first, [_use("aaaaaaaa", at="2026-12-12T10:00:00+00:00")], source="hint")
    skill_store.record_uses(con, first, [_use("bbbbbbbb", at="2026-12-12T10:00:00+00:00")], source="skills")
    skill_store.record_uses(con, second, [_use("cccccccc", at="2026-12-12T09:00:00+00:00")], source="hint")
    skill_store.record_uses(con, first, [_use("dddddddd", skill_id="lane-drop", at="2026-12-11T00:00:00+00:00")], source="hint")
    summary = skill_store.usage_summary(con)
    packed = summary["lane-pack"]
    assert packed["total"] == 3
    assert [item["agent_id"] for item in packed["hosts"]] == ["host-1", "host-2"]
    assert packed["hosts"][0]["count"] == 2
    assert packed["hosts"][0]["host_name"] == "工作室 · Cursor"
    assert packed["latest"]["host_name"] == "工作室 · Cursor"
    assert packed["latest"]["called_at"].startswith("2026-12-12T10:00:00")
    assert summary["lane-drop"]["total"] == 1
    again = skill_store.record_uses(con, first, [_use("bbbbbbbb")], source="hint")
    assert "bbbbbbbb" in again["accepted"]
    assert skill_store.usage_summary(con)["lane-pack"]["total"] == 3


def test_a_renamed_directory_does_not_inherit_counts_and_bad_rows_are_dropped():
    con = _con()
    now = datetime.now(timezone.utc)
    future = (now + timedelta(hours=2)).isoformat()
    rev = "ab" * 32
    result = skill_store.record_uses(
        con,
        _agent(display_name="本机 · Cursor", device_name="工作室"),
        [
            _use("event-ok1", rev=rev),
            _use("event-ok1", skill_id="lane-drop"),
            {"id": "event-bad", "skill_id": "Not A Slug", "at": "2026-12-12T10:59:30+00:00"},
            {"id": "event-time", "skill_id": "lane-pack", "at": "yesterday"},
            {"id": "event-soon", "skill_id": "lane-pack", "at": future, "rev": "nope"},
            {"id": "event-old", "skill_id": "lane-renamed", "at": "2020-01-02T03:04:05+00:00"},
        ],
        source="hint",
    )
    assert result["accepted"] == ["event-ok1", "event-ok1", "event-soon", "event-old"]
    assert con.execute("SELECT COUNT(*) AS n FROM skill_uses WHERE id='event-ok1'").fetchone()["n"] == 1
    assert "event-bad" in result["dropped"] and "event-time" in result["dropped"]
    row = con.execute("SELECT rev, host_name FROM skill_uses WHERE id='event-ok1'").fetchone()
    assert row["rev"] == rev
    assert row["host_name"] == "工作室 · Cursor"
    assert "本机" not in row["host_name"]
    soon = con.execute("SELECT called_at, rev FROM skill_uses WHERE id='event-soon'").fetchone()
    assert soon["rev"] == ""
    assert soon["called_at"] <= (now + timedelta(minutes=1)).isoformat()
    old = con.execute("SELECT called_at FROM skill_uses WHERE id='event-old'").fetchone()
    assert old["called_at"].startswith("2020-01-02T03:04:05")
    assert "lane-renamed" in skill_store.usage_summary(con)
    assert skill_store.usage_summary(con)["lane-pack"]["total"] == 2


def test_stopping_or_deleting_the_host_leaves_the_recorded_name():
    con = _con()
    con.execute("CREATE TABLE agents(id TEXT, display_name TEXT, status TEXT)")
    con.execute("INSERT INTO agents VALUES ('host-1', '后来改名', '停用')")
    skill_store.record_uses(con, _agent(), [_use("event-ok1")], source="hint")
    con.execute("UPDATE agents SET display_name='本机', status='停用'")
    con.execute("DELETE FROM agents")
    latest = skill_store.usage_summary(con)["lane-pack"]["latest"]
    assert latest["host_name"] == "工作室 · Cursor"
    page = skills_page(
        [
            {
                "id": "lane-pack",
                "position": "把虚构航线的装箱步骤留成以后能重复的做法",
                "rev": "cd" * 32,
                "device_name": "发布机器",
                "updated_at": "2026-12-12T01:00:00+00:00",
                "usage": skill_store.usage_summary(con)["lane-pack"],
            }
        ]
    )
    assert "<div>工作室 · Cursor</div>" in page
    assert "2026-12-12 18:59" in page
    assert "2026-12-12 18:59:30" in page
    assert "后来改名" not in page
    assert "（本机）" not in page
    assert ">本机<" not in page


def test_the_catalog_leaves_unused_skills_blank():
    blank = skills_page([])
    assert "还没有技能" in blank
    assert "调用次数和最近调用在宿主用到之后才出现" not in blank
    page = skills_page(
        [
            {
                "id": "lane-pack",
                "position": "把虚构航线的装箱步骤留成以后能重复的做法",
                "rev": "cd" * 32,
                "device_name": "工作室",
                "updated_at": "2026-12-12T01:00:00+00:00",
            }
        ]
    )
    assert ">调用次数</a>" in page
    assert ">最近调用</a>" in page
    assert "<td class='count'></td>" in page
    assert "<td class='fit latest'></td>" in page
    assert "没有用过就空着" not in page
    assert "同一台电脑上的宿主共用" not in page
    assert "class='skill-total'>共 1 个</span>" in page
    hosts = [
        {"agent_id": f"h{i}", "host_name": f"宿主{i}", "device_name": f"设备{i}", "program": "Cursor", "count": 6 - i, "called_at": "2026-12-12T10:00:00+00:00"}
        for i in range(5)
    ]
    crowded = skills_page(
        [
            {
                "id": "lane-pack",
                "position": "把虚构航线的装箱步骤留成以后能重复的做法",
                "rev": "cd" * 32,
                "device_name": "工作室",
                "updated_at": "2026-12-12T01:00:00+00:00",
                "usage": {
                    "total": 20,
                    "hosts": hosts,
                    "latest": {"host_name": "宿主0", "device_name": "设备0", "program": "Cursor", "called_at": "2026-12-12T10:00:00+00:00"},
                },
            }
        ]
    )
    assert crowded.count("class='by-host'") == 4
    assert "宿主4" in crowded


def test_the_hook_queues_a_naming_without_the_prompt_or_the_key(tmp_path):
    from rogmem.host_hook import handle

    home = tmp_path / "home"
    skill_hub.save(
        home,
        name="lane-pack",
        position="把虚构航线的装箱步骤留成以后能重复的做法",
        body="先核对舱单。\n",
        device="dev-1",
    )
    prompt = "把虚构航线的装箱步骤做完 口令rm_secret"
    payload = {"hook_event_name": "beforeSubmitPrompt", "session_id": "s-lane", "prompt": prompt}
    result = handle(payload, home=home, program="Cursor")
    assert "【rogmem 技能】" in result["additional_context"]
    queued = (home / ".rogmem" / "skills" / ".ledger" / "uses.json").read_text(encoding="utf-8")
    assert "lane-pack" in queued
    assert "口令" not in queued
    assert "rm_secret" not in queued
    assert "先核对舱单" not in queued
    handle(payload, home=home, program="Cursor")
    again = json.loads((home / ".rogmem" / "skills" / ".ledger" / "uses.json").read_text(encoding="utf-8"))
    assert len(again) == 1
    assert set(again[0]) == {"id", "program", "skill_id", "rev", "at"}


def test_a_closed_hub_keeps_the_queue_and_each_host_posts_with_its_own_key(tmp_path, monkeypatch):
    home = tmp_path / "home"
    moment = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)
    skill_hub.enqueue_uses(
        home,
        program="Cursor",
        session_id="s",
        need="口令不要出现",
        uses=[{"id": "lane-pack", "rev": "ab" * 32}],
        at=moment,
    )
    skill_hub.enqueue_uses(
        home,
        program="Hermes",
        session_id="s",
        need="口令不要出现",
        uses=[{"id": "lane-drop", "rev": ""}],
        at=moment,
    )
    monkeypatch.setattr(
        "rogmem.host_hook._endpoint",
        lambda _home, program: ("http://127.0.0.1:9/mcp", f"rm_{program}", "dev-1") if program in {"Cursor", "Hermes"} else ("", "", ""),
    )
    report = skill_hub.flush_uses(home, timeout=0.3)
    assert report["sent"] == 0
    kept = (home / ".rogmem" / "skills" / ".ledger" / "uses.json").read_text(encoding="utf-8")
    assert "lane-pack" in kept and "lane-drop" in kept
    assert "口令" not in kept and "rm_" not in kept

    seen: list[tuple[str, str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length).decode("utf-8")
            body = json.loads(raw)
            auth = self.headers.get("Authorization") or ""
            if auth.endswith("rm_Hermes"):
                self.send_response(401)
                self.end_headers()
                return
            seen.append((self.path.split("?", 1)[0], auth, self.headers.get("X-Rogmem-Device") or ""))
            assert "口令" not in raw
            accepted = [item["id"] for item in body["uses"]]
            payload = json.dumps({"ok": True, "accepted": accepted, "dropped": []}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def endpoint(_home, program):
        if program == "Cursor":
            return (f"http://127.0.0.1:{port}/mcp", "rm_cursor_key", "dev-c")
        if program == "Hermes":
            return (f"http://127.0.0.1:{port}/mcp", "rm_Hermes", "dev-h")
        return "", "", ""

    try:
        monkeypatch.setattr("rogmem.host_hook._endpoint", endpoint)
        skill_hub.flush_uses(home, timeout=2)
    finally:
        server.shutdown()
    left = json.loads((home / ".rogmem" / "skills" / ".ledger" / "uses.json").read_text(encoding="utf-8"))
    assert [item["program"] for item in left] == ["Hermes"]
    assert seen == [("/skills/uses", "Bearer rm_cursor_key", "dev-c")]


def test_a_locked_queue_spills_and_then_joins_the_main_file(tmp_path):
    home = tmp_path / "home"
    fd = skill_hub._acquire_uses_lock(home)
    assert fd is not None
    try:
        spilled = skill_hub.enqueue_uses(
            home,
            program="Cursor",
            session_id="s",
            need="舱单原文",
            uses=[{"id": "lane-pack", "rev": ""}],
        )
    finally:
        skill_hub._release_uses_lock(home, fd)
    assert spilled.get("spilled") is True
    spill = home / ".rogmem" / "skills" / ".ledger" / f"uses-{os.getpid()}.json"
    assert "舱单原文" not in spill.read_text(encoding="utf-8")
    skill_hub.flush_uses(home, timeout=0.2)
    merged = json.loads((home / ".rogmem" / "skills" / ".ledger" / "uses.json").read_text(encoding="utf-8"))
    assert [item["skill_id"] for item in merged] == ["lane-pack"]
    assert not spill.exists()


def test_the_queue_drops_the_oldest_past_two_thousand(tmp_path):
    home = tmp_path / "home"
    uses = [{"id": f"s{index}", "rev": ""} for index in range(2001)]
    skill_hub.enqueue_uses(home, program="Cursor", session_id="s", need="x", uses=uses)
    stored = json.loads((home / ".rogmem" / "skills" / ".ledger" / "uses.json").read_text(encoding="utf-8"))
    assert len(stored) == 2000
    assert all(item["skill_id"] != "s0" for item in stored)
    assert stored[-1]["skill_id"] == "s2000"


def test_sync_and_save_do_not_count_and_a_stopped_host_can_deliver(tmp_path, monkeypatch):
    from starlette.testclient import TestClient

    from rogmem.app import CURRENT, _skill_tool
    from rogmem.skill_hub import render_skill

    data = tmp_path / "data"
    monkeypatch.setenv("ROGMEM_DATA", str(data))
    monkeypatch.setenv("ROGMEM_SCAN", str(data / "scan"))
    monkeypatch.setenv("ROGMEM_EMBED", "off")
    monkeypatch.setenv("ROGMEM_NO_PASSWORD", "1")
    from rogmem import engine
    from rogmem.app import build_app

    engine.connect(data, data / "scan")
    live = "rm_live_host"
    stopped = "rm_stopped_host"
    pending = "rm_pending_host"
    live_hash = __import__("hashlib").sha256(live.encode()).hexdigest()
    stopped_hash = __import__("hashlib").sha256(stopped.encode()).hexdigest()
    pending_hash = __import__("hashlib").sha256(pending.encode()).hexdigest()
    stamp = "2026-12-01T00:00:00+00:00"
    engine.db().execute(
        """INSERT INTO agents(id,device_id,device_name,program,display_name,status,pubkey,key_hash,created_at,last_used,call_count)
           VALUES('agent-live','dev-live','工作室','Cursor','工作室 · Cursor','启用','bGl2',?,?,?,4)""",
        (live_hash, stamp, stamp),
    )
    engine.db().execute(
        """INSERT INTO agents(id,device_id,device_name,program,display_name,status,pubkey,key_hash,created_at,last_used,call_count)
           VALUES('agent-stop','dev-stop','旧机','Hermes','本机 · Hermes','停用','c3RvcA',?,?,?,4)""",
        (stopped_hash, stamp, stamp),
    )
    engine.db().execute(
        """INSERT INTO agents(id,device_id,device_name,program,display_name,status,pubkey,key_hash,created_at)
           VALUES('agent-wait','dev-wait','等候','Cursor','等候 · Cursor','待放行','d2FpdA',?,?)""",
        (pending_hash, stamp),
    )
    engine.db().commit()
    client = TestClient(build_app())
    headers = {"Authorization": f"Bearer {live}", "X-Rogmem-Device": "dev-live"}
    position = "把虚构航线的装箱步骤留成以后能重复的做法"
    published = client.put(
        "/skills/pack/lane-pack",
        headers={**headers, "Content-Type": "application/json"},
        json={
            "id": "lane-pack",
            "position": position,
            "base": "",
            "files": {"SKILL.md": render_skill("lane-pack", position, "先核对舱单。\n" + ("甲" * 48001))},
        },
    )
    assert published.status_code == 200
    assert client.get("/skills/index", headers=headers).status_code == 200
    assert client.get("/skills/pack/lane-pack", headers=headers).status_code == 200
    assert engine.db().execute("SELECT COUNT(*) AS n FROM skill_uses").fetchone()["n"] == 0
    before = client.get("/admin/skills")
    assert before.status_code == 200
    assert "<td class='count'></td>" in before.text
    assert "<td class='fit latest'></td>" in before.text

    agent = dict(engine.db().execute("SELECT * FROM agents WHERE id='agent-live'").fetchone())
    token = CURRENT.set(agent)
    try:
        found = json.loads(_skill_tool(need="虚构航线的装箱", position="", name="", body="", update=""))
        saved = json.loads(
            _skill_tool(
                need="",
                position="把虚构航线的卸箱步骤留成以后能重复的做法",
                name="lane-drop",
                body="卸完再点一次。\n",
                update="",
            )
        )
    finally:
        CURRENT.reset(token)
    assert found["skills"][0]["truncated"] is True
    assert saved["ok"] is True
    assert engine.db().execute("SELECT COUNT(*) AS n FROM skill_uses").fetchone()["n"] == 1
    assert engine.db().execute("SELECT source FROM skill_uses").fetchone()["source"] == "skills"

    stopped_headers = {"Authorization": f"Bearer {stopped}", "X-Rogmem-Device": "dev-stop"}
    assert client.get("/skills/index", headers=stopped_headers).status_code == 401
    delivered = client.post(
        "/skills/uses",
        headers={**stopped_headers, "Content-Type": "application/json"},
        json={"uses": [_use("stopped01", skill_id="lane-pack", at="2020-01-02T03:04:05+00:00")]},
    )
    assert delivered.status_code == 200
    assert delivered.json()["accepted"] == ["stopped01"]
    row = engine.db().execute("SELECT host_name, agent_id, source FROM skill_uses WHERE id='stopped01'").fetchone()
    assert row["agent_id"] == "agent-stop"
    assert row["host_name"] == "旧机 · Hermes"
    assert "本机" not in row["host_name"]
    assert row["source"] == "hint"
    host = engine.db().execute("SELECT status, last_used, call_count FROM agents WHERE id='agent-stop'").fetchone()
    assert host["status"] == "停用"
    assert host["last_used"] == stamp
    assert host["call_count"] == 4
    assert client.post(
        "/skills/uses",
        headers={"Authorization": f"Bearer {pending}", "X-Rogmem-Device": "dev-wait", "Content-Type": "application/json"},
        json={"uses": [_use("pending01")]},
    ).status_code == 401
    page = client.get("/admin/skills")
    assert "旧机 · Hermes" in page.text
    assert "2020-01-02 11:04" in page.text
    assert "（本机）" not in page.text


def _catalog_row(skill_id, updated_at="", total=0, called_at=""):
    usage = None
    if total or called_at:
        latest = None
        if called_at:
            latest = {
                "host_name": "宿主",
                "device_name": "设备",
                "program": "Cursor",
                "called_at": called_at,
            }
        usage = {"total": total, "hosts": [], "latest": latest}
    return {
        "id": skill_id,
        "position": "定位",
        "rev": "ab" * 32,
        "device_name": "工作室",
        "updated_at": updated_at,
        "usage": usage,
    }


def _catalog_ids(page: str) -> list[str]:
    return re.findall(r"<td class='skill'>([^<]*)</td>", page)


def test_the_four_skill_columns_share_one_header_toggle():
    rows = [
        _catalog_row("Zebra", updated_at="2026-12-12T02:00:00+00:00", total=2, called_at="2026-12-12T02:00:00+00:00"),
        _catalog_row("alpha", updated_at="2026-12-12T09:00:00+08:00", total=2, called_at="2026-12-12T09:00:00+08:00"),
        _catalog_row("quiet", updated_at="", total=0, called_at=""),
        _catalog_row("岸线", updated_at="2026-12-01T00:00:00+00:00", total=9, called_at="not-a-time"),
    ]
    original = [row["id"] for row in rows]
    blank = skills_page([], sort="called", order="desc")
    assert "还没有技能" in blank
    assert "<a class='sort'" not in blank

    default = skills_page(rows)
    assert _catalog_ids(default) == ["alpha", "quiet", "Zebra", "岸线"]
    assert "<th class='skill' aria-sort='ascending'><a class='sort' href='/admin/skills?sort=name&order=desc' title='改为降序'>技能<span class='dir' aria-hidden='true'>↑</span></a></th>" in default
    for field in ("calls", "updated", "called"):
        assert f"href='/admin/skills?sort={field}&order=asc' title='按升序排列'" in default
    assert default.count("aria-sort='none'") == 3
    assert "<th class='brief'>简介</th>" in default
    assert "<th class='fit'>版本</th>" in default
    assert "<th class='fit'>设备名称</th>" in default
    assert "sort=brief" not in default

    assert _catalog_ids(skills_page(rows, sort="name", order="desc")) == ["岸线", "Zebra", "quiet", "alpha"]
    assert _catalog_ids(skills_page(rows, sort="calls", order="asc")) == ["quiet", "alpha", "Zebra", "岸线"]
    assert _catalog_ids(skills_page(rows, sort="calls", order="desc")) == ["岸线", "alpha", "Zebra", "quiet"]
    # 09:00+08 is 01:00Z, earlier than 02:00Z, even though the text sorts the other way.
    assert _catalog_ids(skills_page(rows, sort="updated", order="asc")) == ["岸线", "alpha", "Zebra", "quiet"]
    assert _catalog_ids(skills_page(rows, sort="updated", order="desc")) == ["Zebra", "alpha", "岸线", "quiet"]
    assert _catalog_ids(skills_page(rows, sort="called", order="asc")) == ["alpha", "Zebra", "quiet", "岸线"]
    assert _catalog_ids(skills_page(rows, sort="called", order="desc")) == ["Zebra", "alpha", "quiet", "岸线"]
    assert _catalog_ids(skills_page(rows, sort="CALLS", order="DESC")) == ["岸线", "alpha", "Zebra", "quiet"]
    assert _catalog_ids(skills_page(rows, sort="device", order="desc")) == ["alpha", "quiet", "Zebra", "岸线"]
    assert [row["id"] for row in rows] == original

    flipped = skills_page(rows, sort="called", order="desc")
    assert "<th class='fit' aria-sort='descending'><a class='sort' href='/admin/skills?sort=called&order=asc' title='改为升序'>最近调用<span class='dir' aria-hidden='true'>↓</span></a></th>" in flipped
    assert "href='/admin/skills?sort=name&order=asc' title='按升序排列'" in flipped
    assert "href='/admin/skills?sort=calls&order=asc' title='按升序排列'" in flipped
    assert "href='/admin/skills?sort=updated&order=asc' title='按升序排列'" in flipped
    assert flipped.count("class='sort'") == 4


def test_the_admin_catalog_sorts_from_the_query(tmp_path, monkeypatch):
    from starlette.testclient import TestClient

    data = tmp_path / "data"
    monkeypatch.setenv("ROGMEM_DATA", str(data))
    monkeypatch.setenv("ROGMEM_SCAN", str(data / "scan"))
    monkeypatch.setenv("ROGMEM_EMBED", "off")
    monkeypatch.setenv("ROGMEM_NO_PASSWORD", "1")
    from rogmem import engine, skill_store
    from rogmem.app import build_app

    engine.connect(data, data / "scan")
    con = engine.db()
    skill_store.ensure(con)
    tips = (
        ("Zebra", "2026-12-03T00:00:00+00:00"),
        ("alpha", "2026-12-01T00:00:00+00:00"),
        ("quiet", "2026-12-02T00:00:00+00:00"),
    )
    for skill_id, updated in tips:
        con.execute(
            "INSERT INTO skill_tips(id, position, rev, device_id, updated_at) VALUES(?,?,?,?,?)",
            (skill_id, "定位", "ab" * 32, "dev", updated),
        )
    uses = (
        ("use-z1", "Zebra", "2026-12-12T01:00:00+00:00"),
        ("use-z2", "Zebra", "2026-12-12T08:00:00+00:00"),
        ("use-a1", "alpha", "2026-12-12T01:00:00+00:00"),
    )
    for event_id, skill_id, called in uses:
        con.execute(
            """INSERT INTO skill_uses(
                   id, skill_id, rev, agent_id, device_id, device_name, program, host_name, called_at, source
               ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (event_id, skill_id, "", "agent", "dev", "设备", "Cursor", "宿主", called, "hint"),
        )
    con.commit()
    client = TestClient(build_app())

    def ids(query: str) -> list[str]:
        response = client.get("/admin/skills" + query)
        assert response.status_code == 200
        return _catalog_ids(response.text)

    assert ids("") == ["alpha", "quiet", "Zebra"]
    assert ids("?sort=name&order=desc") == ["Zebra", "quiet", "alpha"]
    assert ids("?sort=calls&order=asc") == ["quiet", "alpha", "Zebra"]
    assert ids("?sort=calls&order=desc") == ["Zebra", "alpha", "quiet"]
    assert ids("?sort=updated&order=asc") == ["alpha", "quiet", "Zebra"]
    assert ids("?sort=updated&order=desc") == ["Zebra", "quiet", "alpha"]
    assert ids("?sort=called&order=asc") == ["alpha", "Zebra", "quiet"]
    assert ids("?sort=called&order=desc") == ["Zebra", "alpha", "quiet"]
    assert ids("?sort=device&order=desc") == ["alpha", "quiet", "Zebra"]
    assert ids("?sort=calls&order=sideways") == ["quiet", "alpha", "Zebra"]
    shown = client.get("/admin/skills?sort=calls&order=desc")
    assert "sort=calls&order=asc" in shown.text
    assert "aria-sort='descending'" in shown.text


def test_the_catalog_searches_by_name_or_brief_and_counts_the_whole_library():
    from urllib.parse import urlencode

    rows = [
        {
            "id": "lane-pack",
            "position": "把虚构航线的装箱步骤留成以后能重复的做法",
            "rev": "ab" * 32,
            "device_name": "工作室",
            "updated_at": "2026-12-12T01:00:00+00:00",
            "enabled": True,
        },
        {
            "id": "lane-drop",
            "position": "把虚构航线的卸箱步骤留成以后能重复的做法",
            "rev": "cd" * 32,
            "device_name": "工作室",
            "updated_at": "2026-12-12T02:00:00+00:00",
            "enabled": False,
        },
    ]
    plain = skills_page(rows)
    assert "class='skill-total'>共 2 个</span>" in plain
    assert "class='skill-now'" not in plain
    assert "placeholder='名字或简介'" in plain
    assert ">启用所选</button>" in plain and ">停用所选</button>" in plain
    assert "value='lane-pack' checked aria-label='lane-pack'>" in plain
    assert "value='lane-drop' aria-label='lane-drop'>" in plain
    assert "data-on='0'" in plain and "data-on='1'" in plain

    found = skills_page(rows, q=" 装箱 ")
    assert _catalog_ids(found) == ["lane-pack"]
    assert "class='skill-now'>当前 1 个</span>" in found
    assert "class='skill-total'>共 2 个</span>" in found
    packed = "/admin/skills?" + urlencode([("q", "装箱"), ("sort", "name"), ("order", "desc")])
    assert f"href='{packed}'" in found

    assert _catalog_ids(skills_page(rows, q="DROP")) == ["lane-drop"]
    stopped = skills_page(rows, status="停用", sort="calls", order="desc")
    assert _catalog_ids(stopped) == ["lane-drop"]
    assert "当前 1 个" in stopped and "共 2 个" in stopped
    kept = urlencode([("status", "停用"), ("sort", "calls"), ("order", "asc")])
    assert kept in stopped
    empty = skills_page(rows, q="没有这回事")
    assert "没有符合的技能" in empty
    assert "当前 0 个" in empty and "共 2 个" in empty
    assert _catalog_ids(skills_page(rows, status="旁边")) == ["lane-drop", "lane-pack"]
    mixed = [
        _catalog_row("Zebra", updated_at="2026-12-12T02:00:00+00:00", total=9, called_at="2026-12-12T08:00:00+00:00"),
        _catalog_row("alpha", updated_at="2026-12-12T09:00:00+08:00", total=2, called_at="2026-12-12T01:00:00+00:00"),
        _catalog_row("quiet", updated_at="", total=0, called_at=""),
        _catalog_row("岸线", updated_at="2026-12-01T00:00:00+00:00", total=1, called_at="not-a-time"),
    ]
    mixed[0]["enabled"] = False
    shown = skills_page(mixed, q="定", status="启用", sort="called", order="desc")
    assert _catalog_ids(shown) == ["alpha", "quiet", "岸线"]
    assert "class='skill-total'>共 4 个</span>" in shown
    assert "class='skill-now'>当前 3 个</span>" in shown
    assert "status=%E5%90%AF%E7%94%A8" in shown and "sort=called" in shown


def test_stopping_leaves_the_call_log_and_a_later_edit_stays_stopped():
    from rogmem.skill_hub import render_skill

    con = _con()
    position = "把虚构航线的装箱步骤留成以后能重复的做法"
    made = skill_store.accept(
        con,
        {
            "id": "lane-pack",
            "position": position,
            "base": "",
            "files": {"SKILL.md": render_skill("lane-pack", position, "先核对舱单。\n")},
        },
        "dev-1",
    )
    assert made["ok"] is True
    skill_store.record_uses(con, _agent(), [_use("event-ok1")], source="hint")
    before = con.execute("SELECT updated_at FROM skill_tips WHERE id='lane-pack'").fetchone()["updated_at"]
    result = skill_store.set_enabled(con, ["lane-pack", "lane-pack", "../nope"], False)
    assert result["updated"] == ["lane-pack"]
    row = con.execute("SELECT updated_at, enabled FROM skill_tips WHERE id='lane-pack'").fetchone()
    assert row["updated_at"] == before and row["enabled"] == 0
    assert skill_store.index(con)[0]["enabled"] is False
    assert skill_store.usage_summary(con)["lane-pack"]["total"] == 1
    edited = skill_store.accept(
        con,
        {
            "id": "lane-pack",
            "position": position,
            "base": made["rev"],
            "update": "lane-pack",
            "files": {"SKILL.md": render_skill("lane-pack", position, "先核对舱单。\n再点一次。\n")},
        },
        "dev-1",
    )
    assert edited["ok"] is True and edited["id"] == "lane-pack"
    assert skill_store.index(con)[0]["enabled"] is False
    assert skill_store.usage_summary(con)["lane-pack"]["total"] == 1


def test_an_older_catalog_starts_enabled():
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.execute(
        """CREATE TABLE skill_tips (
            id TEXT PRIMARY KEY,
            position TEXT NOT NULL,
            rev TEXT NOT NULL,
            device_id TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )"""
    )
    con.execute(
        "INSERT INTO skill_tips(id, position, rev, device_id, updated_at) VALUES (?,?,?,?,?)",
        ("lane-pack", "定位", "ab" * 32, "dev", "2026-12-01T00:00:00+00:00"),
    )
    skill_store.ensure(con)
    skill_store.ensure(con)
    assert skill_store.index(con)[0]["enabled"] is True


def test_lookup_skips_a_stopped_skill_and_the_page_can_stop_several(tmp_path, monkeypatch):
    from urllib.parse import quote

    from starlette.testclient import TestClient

    from rogmem.app import CURRENT, _skill_tool

    data = tmp_path / "data"
    monkeypatch.setenv("ROGMEM_DATA", str(data))
    monkeypatch.setenv("ROGMEM_SCAN", str(data / "scan"))
    monkeypatch.setenv("ROGMEM_EMBED", "off")
    monkeypatch.setenv("ROGMEM_NO_PASSWORD", "1")
    from rogmem import engine
    from rogmem.app import build_app

    engine.connect(data, data / "scan")
    live = "rm_live_host"
    live_hash = __import__("hashlib").sha256(live.encode()).hexdigest()
    stamp = "2026-12-01T00:00:00+00:00"
    engine.db().execute(
        """INSERT INTO agents(id,device_id,device_name,program,display_name,status,pubkey,key_hash,created_at,last_used,call_count)
           VALUES('agent-live','dev-live','工作室','Cursor','工作室 · Cursor','启用','bGl2',?,?,?,4)""",
        (live_hash, stamp, stamp),
    )
    engine.db().commit()
    client = TestClient(build_app())
    headers = {"Authorization": f"Bearer {live}", "X-Rogmem-Device": "dev-live"}
    from rogmem.skill_hub import render_skill

    pack = "把虚构航线的装箱步骤留成以后能重复的做法"
    drop = "把虚构航线的卸箱步骤留成以后能重复的做法"
    for skill_id, position in (("lane-pack", pack), ("lane-drop", drop)):
        published = client.put(
            f"/skills/pack/{skill_id}",
            headers={**headers, "Content-Type": "application/json"},
            json={
                "id": skill_id,
                "position": position,
                "base": "",
                "files": {"SKILL.md": render_skill(skill_id, position, "先核对舱单。\n")},
            },
        )
        assert published.status_code == 200
    listed = client.get("/skills/index", headers=headers)
    assert {row["id"]: row["enabled"] for row in listed.json()["skills"]} == {"lane-drop": True, "lane-pack": True}
    agent = dict(engine.db().execute("SELECT * FROM agents WHERE id='agent-live'").fetchone())
    token = CURRENT.set(agent)
    try:
        skill_store.record_uses(engine.db(), agent, [_use("event-ok1", skill_id="lane-pack")], source="hint")
        before = engine.db().execute("SELECT updated_at FROM skill_tips WHERE id='lane-pack'").fetchone()["updated_at"]
        stopped = client.post("/admin/api/skills/enabled", json={"ids": ["lane-pack"], "enabled": False})
        assert stopped.status_code == 200 and stopped.json()["updated"] == ["lane-pack"]
        assert engine.db().execute("SELECT updated_at FROM skill_tips WHERE id='lane-pack'").fetchone()["updated_at"] == before
        assert client.post("/admin/api/skills/enabled", json={"ids": [], "enabled": True}).status_code == 400
        assert client.post("/admin/api/skills/enabled", json={"ids": ["missing"], "enabled": True}).status_code == 400
        assert client.post("/admin/api/skills/enabled", json={"ids": ["lane-pack"], "enabled": 0}).status_code == 400
        missed = json.loads(_skill_tool(need="pack", position="", name="", body="", update=""))
        assert missed["skills"] == []
        assert engine.db().execute("SELECT COUNT(*) AS n FROM skill_uses WHERE skill_id='lane-pack'").fetchone()["n"] == 1
        found = json.loads(_skill_tool(need="drop", position="", name="", body="", update=""))
        assert [item["id"] for item in found["skills"]] == ["lane-drop"]
    finally:
        CURRENT.reset(token)
    page = client.get("/admin/skills")
    assert "value='lane-pack' aria-label='lane-pack'>" in page.text
    assert "value='lane-drop' checked aria-label='lane-drop'>" in page.text
    assert "class='skill-total'>共 2 个</span>" in page.text
    assert "工作室 · Cursor" in page.text
    narrowed = client.get("/admin/skills", params={"q": "装箱", "sort": "name", "order": "asc"})
    assert _catalog_ids(narrowed.text) == ["lane-pack"]
    assert "当前 1 个" in narrowed.text and "共 2 个" in narrowed.text
    assert quote("装箱") in narrowed.text
    only_off = client.get("/admin/skills", params={"status": "停用"})
    assert _catalog_ids(only_off.text) == ["lane-pack"]
    client.post("/admin/api/skills/enabled", json={"ids": ["lane-pack", "lane-drop"], "enabled": False})
    assert _catalog_ids(client.get("/admin/skills", params={"status": "启用"}).text) == []
    assert client.post("/admin/api/skills/enabled", json={"ids": ["lane-drop"], "enabled": True}).status_code == 200
    assert engine.db().execute("SELECT COUNT(*) AS n FROM skill_uses WHERE skill_id='lane-pack'").fetchone()["n"] == 1
    restored = client.get("/skills/index", headers=headers)
    flags = {row["id"]: row["enabled"] for row in restored.json()["skills"]}
    assert flags == {"lane-drop": True, "lane-pack": False}
