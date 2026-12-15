"""One library per computer, causal sync, and a merge that keeps both sides."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from rogmem.skill_hub import (
    CloudDown,
    content_hash,
    covers,
    ensure,
    list_skills,
    merge_text,
    prepare,
    query,
    reconcile,
    relation,
    save,
)
from rogmem.skill_store import accept, ensure as ensure_store, index, pack


class StoreTransport:
    def __init__(self, con: sqlite3.Connection, device: str):
        self.con = con
        self.device = device

    def index(self):
        return index(self.con)

    def get(self, skill_id):
        return pack(self.con, skill_id)

    def put(self, payload):
        return accept(self.con, payload, self.device)


class DownTransport:
    def index(self):
        raise CloudDown("closed")

    def get(self, skill_id):
        raise CloudDown("closed")

    def put(self, payload):
        raise CloudDown("closed")


def _db() -> sqlite3.Connection:
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    ensure_store(con)
    con.commit()
    return con


def _home(tmp_path: Path, name: str) -> Path:
    home = tmp_path / name
    (home / ".cursor").mkdir(parents=True)
    (home / ".hermes").mkdir()
    rule = home / ".dsh" / "skills" / "rogmem"
    rule.mkdir(parents=True)
    (rule / "SKILL.md").write_text("规则留在这里\n", encoding="utf-8")
    return home


def _edit(home: Path, skill_id: str, line: str, device: str) -> None:
    from rogmem.skill_hub import _apply_local

    item = next(skill for skill in list_skills(home) if skill["id"] == skill_id)
    text = item["files"]["SKILL.md"].rstrip() + "\n\n" + line + "\n"
    files = {**item["files"], "SKILL.md": text}
    _apply_local(home, skill_id, files, base=item["base"], device=device, position=item["position"])


def test_relation_follows_the_shared_base():
    local = {"rev": "aaa", "base": "aaa"}
    assert relation(local, "aaa") == "identical"
    assert relation(local, "bbb") == "remote_ahead"
    local["rev"] = "ccc"
    assert relation(local, "aaa") == "local_ahead"
    assert relation(local, "ddd") == "concurrent"
    assert relation(None, "bbb") == "remote_only"
    assert relation(local, "") == "local_only"


def test_a_line_one_side_changed_is_kept_and_a_line_both_changed_keeps_both():
    base = "共同的开头\n共同的中间\n共同的结尾\n"
    left = "甲改的开头\n共同的中间\n共同的结尾\n"
    right = "共同的开头\n共同的中间\n乙改的结尾\n"
    merged = merge_text(base, left, right)
    assert "甲改的开头" in merged
    assert "共同的中间" in merged
    assert "乙改的结尾" in merged
    both = merge_text(base, "共同的开头\n甲的中间\n共同的结尾\n", "共同的开头\n乙的中间\n共同的结尾\n")
    assert "甲的中间" in both and "乙的中间" in both
    assert "<<<<<<<" not in both


def test_one_position_containing_another_is_the_same_skill():
    assert covers("把部署到极空间的步骤留成以后能重复的做法", "部署到极空间的步骤")
    assert not covers("部署", "部署到极空间的步骤")
    assert not covers("整理发票报销的月度步骤", "部署到极空间的步骤")


def test_install_creates_one_library_and_links_it_without_replacing_a_real_folder(tmp_path):
    home = _home(tmp_path, "home")
    created = ensure(home)
    assert Path(created["path"]).is_dir()
    saved = save(
        home,
        name="deploy-space",
        position="把部署到极空间的步骤留成以后能重复的做法",
        body="先核对镜像，再换过去。\n",
        device="dev-a",
    )
    assert saved["action"] == "created"
    link = home / ".cursor" / "skills" / "deploy-space"
    assert link.is_symlink()
    assert link.resolve() == (home / ".rogmem" / "skills" / "deploy-space").resolve()
    assert (home / ".hermes" / "skills" / "deploy-space").is_symlink()
    assert (home / ".dsh" / "skills" / "rogmem" / "SKILL.md").read_text(encoding="utf-8") == "规则留在这里\n"
    again = save(
        home,
        name="deploy-again",
        position="部署到极空间的步骤",
        body="先核对镜像，再换过去。\n补上烟测。\n",
        device="dev-a",
    )
    assert again["action"] == "updated" and again["id"] == "deploy-space"
    other = save(
        home,
        name="invoice-month",
        position="整理发票报销的月度步骤",
        body="按月把发票收齐。\n",
        device="dev-a",
    )
    assert other["action"] == "created" and other["id"] == "invoice-month"
    assert len(list_skills(home)) == 2


def test_skills_already_on_a_host_move_into_the_library_and_upload(tmp_path):
    home = _home(tmp_path, "home")
    cursor = home / ".cursor" / "skills" / "invoice-month"
    cursor.mkdir(parents=True)
    (cursor / "SKILL.md").write_text(
        "---\nname: invoice-month\ndescription: 整理发票报销的月度步骤\n---\n\n按月把发票收齐。\n",
        encoding="utf-8",
    )
    hermes = home / ".hermes" / "skills" / "invoice-month"
    hermes.mkdir(parents=True)
    (hermes / "SKILL.md").write_text(
        "---\nname: invoice-month\ndescription: 整理发票报销的月度步骤\n---\n\n按月把发票收齐。\n乙侧还留了报销单号。\n",
        encoding="utf-8",
    )
    outside = tmp_path / "outside-skill"
    outside.mkdir()
    (outside / "SKILL.md").write_text(
        "---\nname: outside-note\ndescription: 外面的一份笔记技能留在原处\n---\n\n不要删掉外面的原件。\n",
        encoding="utf-8",
    )
    codex = home / ".codex" / "skills"
    codex.mkdir(parents=True)
    (codex / "outside-note").symlink_to(outside, target_is_directory=True)

    created = ensure(home)
    assert created["adopted"].count("invoice-month") == 2
    assert "outside-note" in created["adopted"]
    shared = home / ".rogmem" / "skills" / "invoice-month" / "SKILL.md"
    text = shared.read_text(encoding="utf-8")
    assert "按月把发票收齐。" in text
    assert "乙侧还留了报销单号。" in text
    assert (home / ".cursor" / "skills" / "invoice-month").is_symlink()
    assert (home / ".hermes" / "skills" / "invoice-month").resolve() == shared.parent.resolve()
    assert (outside / "SKILL.md").is_file()
    assert "不要删掉外面的原件。" in (home / ".rogmem" / "skills" / "outside-note" / "SKILL.md").read_text(encoding="utf-8")
    assert (home / ".codex" / "skills" / "outside-note").is_symlink()
    assert (home / ".codex" / "skills" / "outside-note").resolve() == (home / ".rogmem" / "skills" / "outside-note").resolve()
    rule = home / ".dsh" / "skills" / "rogmem"
    assert not rule.is_symlink()
    assert (rule / "SKILL.md").read_text(encoding="utf-8") == "规则留在这里\n"
    assert ensure(home)["adopted"] == []

    con = _db()
    report = reconcile(home, StoreTransport(con, "dev-a"), device="dev-a", full=True)
    assert "invoice-month" in report["pushed"]
    assert "outside-note" in report["pushed"]
    stored = pack(con, "invoice-month")["files"]["SKILL.md"]
    assert "按月把发票收齐。" in stored and "乙侧还留了报销单号。" in stored
    assert "不要删掉外面的原件。" in pack(con, "outside-note")["files"]["SKILL.md"]


def test_grouped_host_skills_join_the_one_library_and_upload(tmp_path):
    """A host that files skills under categories, profiles, or a second catalog still has one library."""
    home = _home(tmp_path, "home")
    nested = home / ".hermes" / "skills" / "research" / "blogwatcher"
    nested.mkdir(parents=True)
    text = "---\nname: blogwatcher\ndescription: 盯住一个主题的新材料\n---\n\n每天看一遍新材料。\n"
    (nested / "SKILL.md").write_text(text, encoding="utf-8")
    helper = nested / "references" / "extra"
    helper.mkdir(parents=True)
    (helper / "SKILL.md").write_text(
        "---\nname: extra\ndescription: 附在技能里的材料不是另一份技能\n---\n\n材料。\n",
        encoding="utf-8",
    )
    archived = home / ".hermes" / "skills" / ".archive" / "old-note"
    archived.mkdir(parents=True)
    (archived / "SKILL.md").write_text(
        "---\nname: old-note\ndescription: 已经收起来的旧技能\n---\n\n不要再带上。\n",
        encoding="utf-8",
    )
    bundled = home / ".cursor" / "skills-cursor" / "create-hook"
    bundled.mkdir(parents=True)
    (bundled / "SKILL.md").write_text(
        "---\nname: create-hook\ndescription: 给宿主加一个钩子\n---\n\n钩子跟着宿主走。\n",
        encoding="utf-8",
    )
    profile = home / ".hermes" / "profiles" / "nuan" / "skills" / "research" / "blogwatcher"
    profile.mkdir(parents=True)
    (profile / "SKILL.md").write_text(text, encoding="utf-8")
    broken = home / ".cursor" / "skills" / "council"
    broken.parent.mkdir(parents=True, exist_ok=True)
    broken.symlink_to(home / "missing-council", target_is_directory=True)

    created = ensure(home)
    assert "blogwatcher" in created["adopted"]
    assert "create-hook" in created["adopted"]
    assert "old-note" not in created["adopted"]
    assert "extra" not in created["adopted"]
    assert "council" not in created["adopted"]
    library = home / ".rogmem" / "skills" / "blogwatcher"
    assert nested.is_symlink() and nested.resolve() == library.resolve()
    assert profile.is_symlink() and profile.resolve() == library.resolve()
    assert (home / ".cursor" / "skills" / "blogwatcher").resolve() == library.resolve()
    assert bundled.is_symlink()
    assert (home / ".cursor" / "skills" / "create-hook").is_symlink()
    assert not (home / ".cursor" / "skills-cursor" / "blogwatcher").exists()
    assert archived.is_dir() and not archived.is_symlink()
    assert broken.is_symlink() and not (home / ".rogmem" / "skills" / "council").exists()
    assert not (home / ".rogmem" / "skills" / "old-note").exists()
    assert ensure(home)["adopted"] == []

    con = _db()
    report = reconcile(home, StoreTransport(con, "dev-a"), device="dev-a", full=True)
    assert "blogwatcher" in report["pushed"]
    assert "create-hook" in report["pushed"]
    ids = {row["id"] for row in index(con)}
    assert "old-note" not in ids and "council" not in ids and "extra" not in ids


def test_a_second_copy_keeps_bytes_the_pack_cannot_carry(tmp_path):
    home = _home(tmp_path, "home")
    first = home / ".hermes" / "skills" / "research" / "map-pack"
    first.mkdir(parents=True)
    (first / "SKILL.md").write_text(
        "---\nname: map-pack\ndescription: 带一份图的技能\n---\n\n看图。\n",
        encoding="utf-8",
    )
    (first / "plate.bin").write_bytes(b"\x89PNG\r\n\x00")
    second = home / ".cursor" / "skills" / "map-pack"
    second.mkdir(parents=True)
    (second / "SKILL.md").write_text(
        "---\nname: map-pack\ndescription: 带一份图的技能\n---\n\n看图。\n补了一句。\n",
        encoding="utf-8",
    )
    (second / "extra.bin").write_bytes(b"\x00\x01\x02")
    later = home / ".cursor" / "skills-cursor" / "small-note"
    later.mkdir(parents=True)
    (later / "SKILL.md").write_text(
        "---\nname: small-note\ndescription: 后面这份仍然要收进来\n---\n\n短。\n",
        encoding="utf-8",
    )

    created = ensure(home)
    library = home / ".rogmem" / "skills" / "map-pack"
    text = (library / "SKILL.md").read_text(encoding="utf-8")
    assert "看图。" in text and "补了一句。" in text
    assert (library / "plate.bin").read_bytes() == b"\x89PNG\r\n\x00"
    assert (library / "extra.bin").read_bytes() == b"\x00\x01\x02"
    assert first.is_symlink() and second.is_symlink()
    assert second.resolve() == library.resolve()
    assert "small-note" in created["adopted"]

    outside = tmp_path / "outside-map"
    outside.mkdir()
    (outside / "SKILL.md").write_text(
        "---\nname: map-pack\ndescription: 带一份图的技能\n---\n\n看图。\n外面再补一句。\n",
        encoding="utf-8",
    )
    (outside / "stamp.bin").write_bytes(b"\xff\xd8")
    second.unlink()
    second.symlink_to(outside, target_is_directory=True)
    ensure(home)
    assert (library / "stamp.bin").read_bytes() == b"\xff\xd8"
    assert "外面再补一句。" in (library / "SKILL.md").read_text(encoding="utf-8")
    assert (outside / "stamp.bin").is_file()
    assert second.resolve() == library.resolve()


def test_two_devices_keep_both_edits_and_a_quiet_hub_does_not_drop_local_work(tmp_path):
    con = _db()
    left = _home(tmp_path, "left")
    right = _home(tmp_path, "right")
    save(
        left,
        name="deploy-space",
        position="把部署到极空间的步骤留成以后能重复的做法",
        body="先核对镜像。\n",
        device="dev-a",
    )
    first = reconcile(left, StoreTransport(con, "dev-a"), device="dev-a", full=True)
    assert first["cloud"] == "synced" and "deploy-space" in first["pushed"]
    second = reconcile(right, StoreTransport(con, "dev-b"), device="dev-b", full=True)
    assert "deploy-space" in second["pulled"]
    _edit(left, "deploy-space", "甲侧补上烟测。", "dev-a")
    _edit(right, "deploy-space", "乙侧补上回滚。", "dev-b")
    reconcile(left, StoreTransport(con, "dev-a"), device="dev-a", full=True)
    reconcile(right, StoreTransport(con, "dev-b"), device="dev-b", full=True)
    reconcile(left, StoreTransport(con, "dev-a"), device="dev-a", full=True)
    for home in (left, right):
        text = (home / ".rogmem" / "skills" / "deploy-space" / "SKILL.md").read_text(encoding="utf-8")
        assert "甲侧补上烟测。" in text
        assert "乙侧补上回滚。" in text
        assert "先核对镜像。" in text

    _edit(left, "deploy-space", "丙侧在断线时写下的一步。", "dev-a")
    quiet = reconcile(left, DownTransport(), device="dev-a", full=True)
    assert quiet["cloud"] == "deferred"
    kept = (left / ".rogmem" / "skills" / "deploy-space" / "SKILL.md").read_text(encoding="utf-8")
    assert "丙侧在断线时写下的一步。" in kept
    reconcile(left, StoreTransport(con, "dev-a"), device="dev-a", full=True)
    remote = pack(con, "deploy-space")
    assert remote is not None
    assert "丙侧在断线时写下的一步。" in remote["files"]["SKILL.md"]


def test_a_request_pulls_a_new_matching_skill_and_leaves_unrelated_ones(tmp_path):
    con = _db()
    origin = _home(tmp_path, "origin")
    guest = _home(tmp_path, "guest")
    save(origin, name="deploy-space", position="把部署到极空间的步骤留成以后能重复的做法", body="先核对镜像。\n", device="dev-a")
    save(origin, name="invoice-month", position="整理发票报销的月度步骤", body="按月把发票收齐。\n", device="dev-a")
    reconcile(origin, StoreTransport(con, "dev-a"), device="dev-a", full=True)
    reconcile(guest, StoreTransport(con, "dev-b"), device="dev-b", full=False, need="这次要把部署到极空间做完")
    names = {item["id"] for item in list_skills(guest)}
    assert names == {"deploy-space"}
    assert query(guest, "部署到极空间")[0]["id"] == "deploy-space"


def test_prepare_names_a_local_skill_when_the_hub_is_closed(tmp_path):
    home = _home(tmp_path, "home")
    save(
        home,
        name="deploy-space",
        position="把部署到极空间的步骤留成以后能重复的做法",
        body="先核对镜像。\n",
        device="dev-a",
    )
    text, uses = prepare(
        home,
        need="帮我把部署到极空间做完",
        base_url="http://127.0.0.1:9",
        token="rm_test",
        device="dev-a",
        timeout=0.4,
    )
    assert "deploy-space" in text
    assert "没连上" in text
    assert uses and uses[0]["id"] == "deploy-space"
    assert content_hash(list_skills(home)[0]["files"])


def test_the_hook_puts_a_matching_skill_in_front_of_the_agent(tmp_path):
    from rogmem.host_hook import handle

    home = _home(tmp_path, "home")
    save(
        home,
        name="deploy-space",
        position="把部署到极空间的步骤留成以后能重复的做法",
        body="先核对镜像。\n",
        device="dev-a",
    )
    result = handle(
        {"hook_event_name": "beforeSubmitPrompt", "session_id": "s", "prompt": "把部署到极空间的步骤留下来"},
        home=home,
        program="Cursor",
    )
    assert "【rogmem 技能】" in result["additional_context"]
    assert "deploy-space" in result["additional_context"]


def test_rules_tell_every_host_to_update_a_skill_that_already_covers_the_job(tmp_path):
    from rogmem.host_rules import RULES_REV, write_host_rule

    home = _home(tmp_path, "home")
    path = write_host_rule(home, "Cursor")
    text = path.read_text(encoding="utf-8")
    assert f"rogmem 规则版本：{RULES_REV}" in text
    assert "超过五步" in text and "同一件事" in text and "skills" in text


def test_http_catalog_requires_the_host_key_and_lists_what_was_published(tmp_path, monkeypatch):
    from starlette.testclient import TestClient

    data = tmp_path / "data"
    monkeypatch.setenv("ROGMEM_DATA", str(data))
    monkeypatch.setenv("ROGMEM_SCAN", str(data / "scan"))
    monkeypatch.setenv("ROGMEM_EMBED", "off")
    monkeypatch.setenv("ROGMEM_NO_PASSWORD", "1")
    from rogmem import engine
    from rogmem.app import build_app

    engine.connect(data, data / "scan")
    token = "rm_skill_hub"
    digest = __import__("hashlib").sha256(token.encode()).hexdigest()
    engine.db().execute(
        """INSERT INTO agents(id,device_id,device_name,program,display_name,status,pubkey,key_hash,created_at)
           VALUES('agent-s','dev-s','电脑S','Cursor','电脑S · Cursor','启用','cHVi',?,?)""",
        (digest, "2026-12-11T00:00:00+00:00"),
    )
    engine.db().execute(
        """INSERT INTO agents(id,device_id,device_name,program,display_name,status,pubkey,key_hash,created_at)
           VALUES('agent-old','dev-s','旧机器名','Hermes','旧机器名 · Hermes','停用','b2xk',?,?)""",
        ("old", "2026-12-12T00:00:00+00:00"),
    )
    engine.db().commit()
    client = TestClient(build_app())
    assert client.get("/skills/index").status_code == 401
    headers = {"Authorization": f"Bearer {token}", "X-Rogmem-Device": "dev-s"}
    body = "先核对镜像。\n"
    from rogmem.skill_hub import render_skill

    published = client.put(
        "/skills/pack/deploy-space",
        headers={**headers, "Content-Type": "application/json"},
        json={
            "id": "deploy-space",
            "position": "把部署到极空间的步骤留成以后能重复的做法",
            "base": "",
            "files": {"SKILL.md": render_skill("deploy-space", "把部署到极空间的步骤留成以后能重复的做法", body)},
        },
    )
    assert published.status_code == 200
    assert published.json()["action"] == "created"
    listed = client.get("/skills/index", headers=headers)
    assert listed.status_code == 200
    assert listed.json()["skills"][0]["id"] == "deploy-space"
    page = client.get("/admin/skills")
    assert page.status_code == 200
    assert "deploy-space" in page.text
    assert "共享技能" in page.text
    assert "<th class='brief'>简介</th>" in page.text
    assert "<th>定位</th>" not in page.text
    assert "<th class='fit'>设备名称</th>" in page.text
    assert ">最近更新</a>" in page.text
    assert "电脑S" in page.text
    assert "旧机器名" not in page.text
    assert "dev-s" not in page.text
    assert "td class='brief'" in page.text
    assert "table.sources.skills td.brief" in page.text
    assert "<time datetime='" in page.text
    found = client.get("/skills/pack/deploy-space", headers=headers)
    assert "先核对镜像" in found.json()["files"]["SKILL.md"]


def test_cli_save_updates_the_skill_that_already_covers_the_job(tmp_path, capsys):
    import rogmem.cli as cli

    home = _home(tmp_path, "home")
    assert (
        cli.main(
            [
                "skills",
                "save",
                "--home",
                str(home),
                "--name",
                "deploy-space",
                "--position",
                "把部署到极空间的步骤留成以后能重复的做法",
                "--body",
                "先核对镜像。\n",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert (
        cli.main(
            [
                "skills",
                "save",
                "--home",
                str(home),
                "--name",
                "deploy-again",
                "--position",
                "部署到极空间的步骤",
                "--body",
                "补上烟测。\n",
            ]
        )
        == 0
    )
    captured = json.loads(capsys.readouterr().out)
    assert captured["action"] == "updated" and captured["id"] == "deploy-space"
    assert cli.main(["skills", "list", "--home", str(home)]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [item["id"] for item in listed["skills"]] == ["deploy-space"]


def test_a_missing_skill_subcommand_is_refused():
    import rogmem.cli as cli

    assert cli.main(["skills"]) == 1


def test_a_host_mcp_address_is_the_hub_root_for_skill_routes():
    from rogmem.skill_hub import hub_origin

    assert hub_origin("http://127.0.0.1:18780/mcp") == "http://127.0.0.1:18780"
    assert hub_origin("https://door.example/proxy/mcp") == "https://door.example/proxy"
    assert hub_origin("http://127.0.0.1:18780/") == "http://127.0.0.1:18780"
    assert hub_origin("http://127.0.0.1:18780/mcp?x=1") == "http://127.0.0.1:18780"


def test_a_new_turn_pulls_the_newer_skill_through_the_host_mcp_address(tmp_path):
    """The hook stores the MCP endpoint. Skill routes are beside it, not under it."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from rogmem.host_hook import handle
    from rogmem.skill_hub import _write_ledger, content_hash, read_files, render_skill, skill_dir

    home = _home(tmp_path, "home")
    save(
        home,
        name="deploy-space",
        position="把部署到极空间的步骤留成以后能重复的做法",
        body="先核对镜像。\n",
        device="dev-s",
    )
    directory = skill_dir(home, "deploy-space")
    current = read_files(directory)
    old = content_hash(current)
    _write_ledger(
        directory,
        skill_id="deploy-space",
        position="把部署到极空间的步骤留成以后能重复的做法",
        rev=old,
        base=old,
        device="dev-s",
    )
    fresh = render_skill(
        "deploy-space",
        "把部署到极空间的步骤留成以后能重复的做法",
        "云端这一步先做烟测。\n",
    )
    new = content_hash({"SKILL.md": fresh})
    seen: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_GET(self):
            seen.append(self.path.split("?", 1)[0])
            if self.path.split("?", 1)[0] == "/skills/index":
                payload = {
                    "ok": True,
                    "skills": [
                        {
                            "id": "deploy-space",
                            "position": "把部署到极空间的步骤留成以后能重复的做法",
                            "rev": new,
                            "device_id": "hub",
                            "updated_at": "2026-12-11T00:00:00+00:00",
                        }
                    ],
                }
            elif self.path.split("?", 1)[0] == "/skills/pack/deploy-space":
                payload = {
                    "ok": True,
                    "id": "deploy-space",
                    "position": "把部署到极空间的步骤留成以后能重复的做法",
                    "rev": new,
                    "device_id": "hub",
                    "files": {"SKILL.md": fresh},
                }
            else:
                self.send_response(404)
                self.end_headers()
                return
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        (home / ".cursor" / "mcp.json").write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "rogmem": {
                            "url": f"http://127.0.0.1:{port}/mcp",
                            "headers": {"Authorization": "Bearer rm_host", "X-Rogmem-Device": "dev-s"},
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        opened = handle(
            {"hook_event_name": "sessionStart", "session_id": "s-new"},
            home=home,
            program="Cursor",
        )
        assert (home / ".cursor" / "skills" / "deploy-space").is_symlink()
        asked = handle(
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "s-new",
                "prompt": "把部署到极空间的步骤做完",
            },
            home=home,
            program="Cursor",
        )
    finally:
        server.shutdown()
    assert "/skills/index" in seen
    assert all(not path.startswith("/mcp/") for path in seen)
    updated = (home / ".rogmem" / "skills" / "deploy-space" / "SKILL.md").read_text(encoding="utf-8")
    assert "云端这一步先做烟测。" in updated
    context = asked.get("hookSpecificOutput", {}).get("additionalContext") or asked.get("additional_context") or ""
    assert "deploy-space" in context
    assert "【rogmem 技能】" in context
    assert opened == {} or "deploy-space" not in json.dumps(opened, ensure_ascii=False)
    assert prepare(home, need="今天天气怎么样")[0] == ""


class _BudgetTransport(StoreTransport):
    """The catalog's attempt ends after a fixed number of calls."""

    def __init__(self, con: sqlite3.Connection, device: str, limit: int):
        super().__init__(con, device)
        self.limit = limit
        self.calls = 0

    def _tick(self):
        self.calls += 1
        if self.calls > self.limit:
            raise CloudDown("budget")

    def index(self):
        self._tick()
        return super().index()

    def get(self, skill_id):
        self._tick()
        return super().get(skill_id)

    def put(self, payload):
        self._tick()
        return super().put(payload)


def test_a_turn_refreshes_the_skill_it_will_use_and_leaves_the_others(tmp_path):
    con = _db()
    home = _home(tmp_path, "home")
    specs = [
        ("alpha-note", "整理发票报销的月度步骤", "发票还是旧的。\n"),
        ("middle-note", "记录会议室预定的做法", "会议室还是旧的。\n"),
        ("zeta-deploy", "把部署到极空间的步骤留成以后能重复的做法", "部署还是旧的。\n"),
    ]
    for name, position, body in specs:
        save(home, name=name, position=position, body=body, device="dev-a")
    reconcile(home, StoreTransport(con, "dev-a"), device="dev-a", full=True)
    from rogmem.skill_hub import render_skill

    for name, position, _body in specs:
        current = next(skill for skill in list_skills(home) if skill["id"] == name)
        text = render_skill(name, position, f"{name} 的云端新句。\n")
        updated = accept(
            con,
            {"id": name, "position": position, "base": current["rev"], "files": {"SKILL.md": text}},
            "dev-hub",
        )
        assert updated["ok"]
    report = reconcile(home, StoreTransport(con, "dev-b"), device="dev-b", full=False, need="把部署到极空间做完")
    assert report["pulled"] == ["zeta-deploy"]
    zeta = (home / ".rogmem" / "skills" / "zeta-deploy" / "SKILL.md").read_text(encoding="utf-8")
    alpha = (home / ".rogmem" / "skills" / "alpha-note" / "SKILL.md").read_text(encoding="utf-8")
    assert "zeta-deploy 的云端新句。" in zeta
    assert "云端新句" not in alpha


def test_a_catalog_walk_resumes_after_the_budget_instead_of_restarting(tmp_path):
    """One skill that spends the whole budget goes to the back. The next attempt moves on."""
    con = _db()
    home = _home(tmp_path, "home")
    for name in ("skill-a", "skill-b", "skill-c"):
        save(home, name=name, position=f"{name} 的定位陈述要够长", body=f"{name} 的正文。\n", device="dev-a")
    first = reconcile(home, _BudgetTransport(con, "dev-a", limit=1), device="dev-a", full=True)
    assert first["cloud"] == "deferred"
    assert pack(con, "skill-a") is None
    second = reconcile(home, _BudgetTransport(con, "dev-a", limit=2), device="dev-a", full=True)
    assert pack(con, "skill-b") is not None
    assert pack(con, "skill-a") is None


def test_a_refused_skill_stays_local_and_the_catalog_moves_on(tmp_path):
    from rogmem.skill_hub import Refused

    class RefuseNamed(StoreTransport):
        def __init__(self, con, device):
            super().__init__(con, device)
            self.puts: list[str] = []

        def put(self, payload):
            self.puts.append(payload["id"])
            if payload["id"] == "too-big":
                raise Refused("too big")
            return super().put(payload)

    con = _db()
    home = _home(tmp_path, "home")
    save(home, name="too-big", position="这份大到中枢不收的技能留在本机", body="太大了。\n", device="dev-a")
    save(home, name="ok-note", position="这份普通技能应该送上去", body="可以送。\n", device="dev-a")
    transport = RefuseNamed(con, "dev-a")
    first = reconcile(home, transport, device="dev-a", full=True)
    assert first["cloud"] == "synced"
    assert "too-big" in first["refused"]
    assert pack(con, "ok-note") is not None
    assert pack(con, "too-big") is None
    again = RefuseNamed(con, "dev-a")
    second = reconcile(home, again, device="dev-a", full=True)
    assert second["cloud"] == "synced"
    assert "too-big" not in again.puts


def test_opening_a_session_does_not_adopt_the_host_tree(tmp_path):
    home = _home(tmp_path, "home")
    folder = home / ".cursor" / "skills" / "invoice-month"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        "---\nname: invoice-month\ndescription: 整理发票报销的月度步骤\n---\n\n按月把发票收齐。\n",
        encoding="utf-8",
    )
    prepare(home, need="", base_url="http://127.0.0.1:9", token="rm_test", device="dev-a", timeout=0.2)
    assert folder.is_dir() and not folder.is_symlink()
    ensured = ensure(home)
    assert "invoice-month" in ensured["adopted"]
    assert folder.is_symlink()


def test_the_host_plugin_ships_the_skill_library_and_the_hook():
    from rogmem.host_client import client_files

    files = client_files()
    assert "rogmem/skill_hub.py" in files
    assert "rogmem/host_hook.py" in files
    assert b"def _skill_hint" in files["rogmem/host_hook.py"]
    assert b"def hub_origin" in files["rogmem/skill_hub.py"]
    assert "rogmem/skill_store.py" not in files


def test_rank_skips_a_stopped_skill_and_keeps_one_that_does_not_say():
    from rogmem.skill_hub import rank

    stopped = {
        "id": "lane-pack",
        "position": "把虚构航线的装箱步骤留成以后能重复的做法",
        "enabled": False,
    }
    other = {
        "id": "lane-drop",
        "position": "把虚构航线的卸箱步骤留成以后能重复的做法",
        "enabled": True,
    }
    assert rank("lane-pack", [stopped]) == []
    assert [item["id"] for item in rank("lane-pack", [stopped, other])] == ["lane-drop"]
    assert [item["id"] for item in rank("lane-pack", [{**stopped, "enabled": True}, other])] == ["lane-pack", "lane-drop"]
    assert [item["id"] for item in rank("卸箱", [stopped, other])] == ["lane-drop"]
    crowded = [
        {"id": "a", "position": "alpha alpha alpha", "enabled": False},
        {"id": "b", "position": "alpha alpha", "enabled": False},
        {"id": "c", "position": "alpha alpha", "enabled": False},
        {"id": "d", "position": "alpha", "enabled": True},
    ]
    assert [item["id"] for item in rank("alpha", crowded, limit=3)] == ["d"]


def test_a_stopped_skill_is_not_named_and_stays_stopped_while_the_hub_is_down(tmp_path):
    from rogmem.host_hook import handle
    from rogmem.skill_hub import hint
    from rogmem.skill_store import set_enabled

    home = _home(tmp_path, "home")
    position = "把虚构航线的装箱步骤留成以后能重复的做法"
    save(home, name="lane-pack", position=position, body="先核对舱单。\n", device="dev-a")
    con = _db()
    reconcile(home, StoreTransport(con, "dev-a"), device="dev-a", full=True)
    text, named = hint(home, "把虚构航线的装箱步骤做完", cloud="synced", attempted=True)
    assert "lane-pack" in text and named[0]["id"] == "lane-pack"

    assert set_enabled(con, ["lane-pack"], False)["updated"] == ["lane-pack"]
    reconcile(home, StoreTransport(con, "dev-a"), device="dev-a", full=False, need="把虚构航线的装箱步骤做完")
    text, named = hint(home, "把虚构航线的装箱步骤做完", cloud="synced", attempted=True)
    assert text == "" and named == []
    assert (home / ".rogmem" / "skills" / "lane-pack" / "SKILL.md").is_file()
    assert list_skills(home)[0]["enabled"] is False
    result = handle(
        {"hook_event_name": "beforeSubmitPrompt", "session_id": "s-lane", "prompt": "把虚构航线的装箱步骤做完"},
        home=home,
        program="Cursor",
    )
    assert "lane-pack" not in result.get("additional_context", "")
    assert "【rogmem 技能】" not in result.get("additional_context", "")
    uses = home / ".rogmem" / "skills" / ".ledger" / "uses.json"
    if uses.exists():
        assert "lane-pack" not in uses.read_text(encoding="utf-8")

    quiet = reconcile(home, DownTransport(), device="dev-a", full=False, need="把虚构航线的装箱步骤做完")
    assert quiet["cloud"] == "deferred"
    assert hint(home, "把虚构航线的装箱步骤做完", cloud="deferred", attempted=True)[1] == []

    set_enabled(con, ["lane-pack"], True)
    reconcile(home, StoreTransport(con, "dev-a"), device="dev-a", full=False, need="把虚构航线的装箱步骤做完")
    assert hint(home, "把虚构航线的装箱步骤做完", cloud="synced", attempted=True)[1][0]["id"] == "lane-pack"


def test_a_request_does_not_pull_a_stopped_skill_just_to_name_it(tmp_path):
    from rogmem.skill_hub import hint
    from rogmem.skill_store import index, set_enabled

    origin = _home(tmp_path, "origin")
    position = "把虚构航线的装箱步骤留成以后能重复的做法"
    save(origin, name="lane-pack", position=position, body="先核对舱单。\n", device="dev-a")
    con = _db()
    reconcile(origin, StoreTransport(con, "dev-a"), device="dev-a", full=True)
    set_enabled(con, ["lane-pack"], False)
    assert index(con)[0]["enabled"] is False

    guest = _home(tmp_path, "guest")
    reconcile(guest, StoreTransport(con, "dev-b"), device="dev-b", full=False, need="把虚构航线的装箱步骤做完")
    assert not (guest / ".rogmem" / "skills" / "lane-pack").exists()
    assert hint(guest, "把虚构航线的装箱步骤做完", cloud="synced", attempted=True)[1] == []

    reconcile(guest, StoreTransport(con, "dev-b"), device="dev-b", full=True)
    kept = guest / ".rogmem" / "skills" / "lane-pack" / "SKILL.md"
    assert kept.is_file() and "先核对舱单" in kept.read_text(encoding="utf-8")
    assert list_skills(guest)[0]["enabled"] is False
    assert hint(guest, "把虚构航线的装箱步骤做完", cloud="synced", attempted=True)[1] == []


def test_rewriting_the_body_does_not_turn_a_stopped_skill_back_on(tmp_path):
    from rogmem.skill_hub import hint
    from rogmem.skill_store import set_enabled

    home = _home(tmp_path, "home")
    position = "把虚构航线的装箱步骤留成以后能重复的做法"
    save(home, name="lane-pack", position=position, body="先核对舱单。\n", device="dev-a")
    con = _db()
    reconcile(home, StoreTransport(con, "dev-a"), device="dev-a", full=True)
    set_enabled(con, ["lane-pack"], False)
    reconcile(home, StoreTransport(con, "dev-a"), device="dev-a", full=False, need="把虚构航线的装箱步骤做完")
    save(
        home,
        name="lane-pack",
        position=position,
        body="先核对舱单。\n再点一次。\n",
        device="dev-a",
        update="lane-pack",
    )
    assert list_skills(home)[0]["enabled"] is False
    assert hint(home, "pack", cloud="local", attempted=False)[1] == []
    ledger = json.loads((home / ".rogmem" / "skills" / "lane-pack" / ".rogmem.json").read_text(encoding="utf-8"))
    assert "enabled" not in ledger
    mark = json.loads((home / ".rogmem" / "skills" / ".ledger" / "enabled.json").read_text(encoding="utf-8"))
    assert mark["off"] == ["lane-pack"]


def test_a_failed_switch_mirror_keeps_the_previous_mark_and_the_turn(tmp_path, monkeypatch):
    from rogmem.skill_hub import _write_json, hint
    from rogmem.skill_store import set_enabled

    home = _home(tmp_path, "home")
    pack = "把虚构航线的装箱步骤留成以后能重复的做法"
    drop = "把虚构航线的卸箱步骤留成以后能重复的做法"
    save(home, name="lane-pack", position=pack, body="先核对舱单。\n", device="dev-a")
    save(home, name="lane-drop", position=drop, body="卸完再点一次。\n", device="dev-a")
    con = _db()
    reconcile(home, StoreTransport(con, "dev-a"), device="dev-a", full=True)
    set_enabled(con, ["lane-pack"], False)
    reconcile(home, StoreTransport(con, "dev-a"), device="dev-a", full=True)
    assert hint(home, "pack", cloud="synced", attempted=True)[1] == []
    assert [item["id"] for item in hint(home, "卸箱", cloud="synced", attempted=True)[1]] == ["lane-drop"]

    set_enabled(con, ["lane-pack"], True)
    original = _write_json

    def boom(path, data):
        if path.name == "enabled.json":
            raise OSError("full")
        original(path, data)

    monkeypatch.setattr("rogmem.skill_hub._write_json", boom)
    report = reconcile(home, StoreTransport(con, "dev-a"), device="dev-a", full=False, need="卸箱")
    assert report["ok"] is True
    assert hint(home, "pack", cloud="synced", attempted=True)[1] == []
    assert [item["id"] for item in hint(home, "卸箱", cloud="synced", attempted=True)[1]] == ["lane-drop"]
