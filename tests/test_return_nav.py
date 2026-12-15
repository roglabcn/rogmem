"""管理台返回：同一套历史。页内按钮和浏览器后退都回到这次进入之前的那一页。"""

from __future__ import annotations

import re
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from rogmem.ui import _return_button, crystal_page, page, source_detail, sources_page


def _detail(**extra) -> dict:
    detail = {
        "id": "c1",
        "type": "人物",
        "name": "云岚甲",
        "status": "active",
        "status_label": "活跃",
        "summary": {},
        "chapters": {},
        "field_marks": {},
        "chapter_marks": {},
        "lede": [],
        "chains": {},
        "body_md": "见[[乙页]]。\n",
        "sketch_md": "",
        "link_targets": {"乙页": "b-page"},
        "source_marks": {"s1": "s1"},
    }
    detail.update(extra)
    return detail


def _row(**extra) -> dict:
    row = {
        "id": "s1",
        "kind": "user",
        "preview": "一句原话",
        "filename": "note.md",
        "status": "完成",
        "pipeline": "",
        "ingested_at": "",
        "body": "原文在这里。",
    }
    row.update(extra)
    return row


def test_crystal_title_back_is_always_available_and_points_at_the_crystal_list():
    html = crystal_page(_detail(), [], [{"id": "c1", "name": "云岚甲"}], "", "active")
    head = html.split("<div class='entry-head'>", 1)[1].split("</h1>", 1)[0]
    assert "id='crystal-search-back'" in head
    assert "data-rogmem-back" in head
    assert "data-fallback='/admin/crystals'" in head
    assert " hidden" not in head
    assert head.index("crystal-search-back") < head.index("云岚甲")
    assert "href='/admin/crystals/b-page'" in html
    assert "rogmem-return-stack" in html


def test_source_back_uses_the_list_for_that_kind_when_nothing_else_is_recorded():
    file_page = source_detail(_row(kind="file"), [], None, "file")
    assert "data-fallback='/admin/sources?tab=file'" in file_page
    assert ">返回</button>" in file_page
    assert "返回列表" not in file_page
    assert "onclick='post(\"/admin/api/sources/s1/retry\")'" in file_page
    session_page = source_detail(_row(), [], None, "session")
    assert "data-fallback='/admin/sources?tab=session'" in session_page
    implied = source_detail(_row(kind="file"), [], None, "")
    assert "data-fallback='/admin/sources?tab=file'" in implied
    implied_session = source_detail(_row(kind="user"), [], None, "")
    assert "data-fallback='/admin/sources?tab=session'" in implied_session


def test_a_pinned_session_list_can_return_and_the_plain_list_does_not_grow_a_button():
    pinned = sources_page([], "session", {"session": "sess-9", "turn": "turn-1"}, {})
    assert "<div class='page-head'><button type='button' class='quiet' data-rogmem-back" in pinned
    assert "data-fallback='/admin/sources?tab=session'" in pinned
    plain = sources_page([], "session", {}, {})
    assert "data-fallback='/admin/sources?tab=session'" not in plain
    files = sources_page([], "file", {}, {})
    assert "data-rogmem-back" not in files.split("<main", 1)[1].split("<script", 1)[0]


def _serve(routes: dict[str, str]):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            key = parsed.path
            if parsed.query:
                key = parsed.path + "?" + parsed.query
            body = routes.get(key) or routes.get(parsed.path)
            if body is None:
                self.send_response(404)
                self.end_headers()
                return
            raw = body.encode()
            self.send_response(200)
            self.send_header("content-type", "text/html; charset=utf-8")
            self.send_header("content-length", str(len(raw)))
            self.send_header("cache-control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def _path(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    return parsed.path + (("?" + parsed.query) if parsed.query else "")


def test_back_returns_to_the_page_that_opened_this_one_and_matches_the_browser():
    playwright = pytest.importorskip("playwright.sync_api")
    crystal_button = _return_button("/admin/crystals", crystal=True)
    session_button = _return_button("/admin/sources?tab=session")
    file_button = _return_button("/admin/sources?tab=file")
    crystal_a = page(
        "甲",
        "crystals",
        "<h1>"
        + crystal_button
        + "甲</h1>"
        + "<a id='to-b' href='/admin/crystals/b'>乙</a>"
        + "<a id='to-src' href='/admin/sources/s1?from=session'>原文</a>"
        + "<a id='to-file' href='/admin/sources/f1?from=file'>文件</a>"
        + "<a id='to-sess' href='/admin/sources?tab=session&amp;session=abc'>会话</a>"
        + "<a id='to-graph' href='/admin/crystals/a?view=graph'>图谱</a>"
        + "<p id='where'>body</p>",
    )
    crystal_a_graph = page(
        "甲",
        "crystals",
        "<h1>" + crystal_button + "甲</h1><p id='where'>graph</p><a id='to-b' href='/admin/crystals/b'>乙</a>",
    )
    crystal_b = page(
        "乙",
        "crystals",
        "<h1>" + crystal_button + "乙</h1><a id='to-a' href='/admin/crystals/a'>甲</a><p id='where'>b</p>",
    )
    source = page(
        "原文",
        "session",
        "<div class='page-head'>"
        + session_button
        + "</div><a id='to-crystal' href='/admin/crystals/a'>甲</a><p id='where'>source</p>",
    )
    file_source = page(
        "文件",
        "file",
        "<div class='page-head'>" + file_button + "</div><a id='to-crystal' href='/admin/crystals/b'>乙</a>",
    )
    session_list = page("会话", "session", "<h1>会话列表</h1>")
    pinned_session = page(
        "会话",
        "session",
        "<div class='page-head'>" + session_button + "</div><p id='where'>pinned</p>",
    )
    crystal_list = page("结晶", "crystals", "<h1>结晶列表</h1>")
    file_list = page("文件", "file", "<h1>文件列表</h1>")
    queue = page(
        "队列",
        "queue",
        "<a id='to-src' href='/admin/sources/s1?from=session'>材料</a><p id='where'>queue</p>",
    )
    routes = {
        "/admin/crystals/a": crystal_a,
        "/admin/crystals/a?view=graph": crystal_a_graph,
        "/admin/crystals/b": crystal_b,
        "/admin/sources/s1": source,
        "/admin/sources/s1?from=session": source,
        "/admin/sources/f1": file_source,
        "/admin/sources/f1?from=file": file_source,
        "/admin/sources": session_list,
        "/admin/sources?tab=session": session_list,
        "/admin/sources?tab=session&session=abc": pinned_session,
        "/admin/sources?tab=file": file_list,
        "/admin/crystals": crystal_list,
        "/admin/settings/queue?span=7d": queue,
    }
    server = _serve(routes)
    host, port = server.server_address
    base = f"http://{host}:{port}"

    def back_to(tab, url_part: str) -> None:
        tab.locator("[data-rogmem-back]").click()
        tab.wait_for_url(re.compile(re.escape(url_part) + r"(?:$|[?#])"))

    try:
        with playwright.sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)

            chain = browser.new_page()
            chain.goto(base + "/admin/crystals/a", wait_until="domcontentloaded")
            chain.click("#to-b")
            chain.wait_for_url("**/admin/crystals/b")
            back_to(chain, "/admin/crystals/a")
            assert chain.locator("#where").inner_text() == "body"
            chain.click("#to-b")
            chain.wait_for_url("**/admin/crystals/b")
            chain.go_back()
            chain.wait_for_url("**/admin/crystals/a")
            assert _path(chain.url).split("?")[0] == "/admin/crystals/a"
            back_to(chain, "/admin/crystals")
            assert _path(chain.url) == "/admin/crystals"

            evidence = browser.new_page()
            evidence.goto(base + "/admin/crystals/a", wait_until="domcontentloaded")
            evidence.click("#to-src")
            evidence.wait_for_url("**/admin/sources/s1**")
            back_to(evidence, "/admin/crystals/a")
            assert evidence.locator("#where").inner_text() == "body"
            evidence.click("#to-file")
            evidence.wait_for_url("**/admin/sources/f1**")
            back_to(evidence, "/admin/crystals/a")

            reverse = browser.new_page()
            reverse.goto(base + "/admin/sources/s1?from=session", wait_until="domcontentloaded")
            reverse.click("#to-crystal")
            reverse.wait_for_url("**/admin/crystals/a")
            back_to(reverse, "/admin/sources/s1")
            assert "from=session" in reverse.url

            same = browser.new_page()
            same.goto(base + "/admin/crystals/b", wait_until="domcontentloaded")
            same.click("#to-a")
            same.wait_for_url("**/admin/crystals/a")
            same.click("#to-graph")
            same.wait_for_url("**/admin/crystals/a?view=graph")
            assert same.locator("#where").inner_text() == "graph"
            back_to(same, "/admin/crystals/b")
            assert same.locator("#where").inner_text() == "b"

            fresh_crystal = browser.new_page()
            fresh_crystal.goto(base + "/admin/crystals/b", wait_until="domcontentloaded")
            back_to(fresh_crystal, "/admin/crystals")
            assert _path(fresh_crystal.url) == "/admin/crystals"

            fresh_file = browser.new_page()
            fresh_file.goto(base + "/admin/sources/f1?from=file", wait_until="domcontentloaded")
            back_to(fresh_file, "/admin/sources?tab=file")
            assert _path(fresh_file.url) == "/admin/sources?tab=file"

            pinned = browser.new_page()
            pinned.goto(base + "/admin/crystals/a", wait_until="domcontentloaded")
            pinned.click("#to-sess")
            pinned.wait_for_url(re.compile(r"session=abc"))
            back_to(pinned, "/admin/crystals/a")
            fresh_pin = browser.new_page()
            fresh_pin.goto(base + "/admin/sources?tab=session&session=abc", wait_until="domcontentloaded")
            back_to(fresh_pin, "/admin/sources?tab=session")
            assert _path(fresh_pin.url) == "/admin/sources?tab=session"

            from_queue = browser.new_page()
            from_queue.goto(base + "/admin/settings/queue?span=7d", wait_until="domcontentloaded")
            from_queue.click("#to-src")
            from_queue.wait_for_url("**/admin/sources/s1**")
            back_to(from_queue, "/admin/settings/queue?span=7d")
            assert from_queue.locator("#where").inner_text() == "queue"

            hinted = browser.new_page()
            hinted.goto(
                base + "/admin/crystals/b?from=" + urllib.parse.quote("/admin/sources/f1?from=file", safe=""),
                wait_until="domcontentloaded",
            )
            back_to(hinted, "/admin/sources/f1")
            assert "from=file" in hinted.url

            browser.close()
    finally:
        server.shutdown()


def test_back_restores_the_reading_position_on_crystal_session_and_file():
    """离开结晶、会话、文件再返回，回到跳走前的滚动位置。页内返回和浏览器后退同一处。"""
    playwright = pytest.importorskip("playwright.sync_api")
    button = _return_button("/admin/crystals", crystal=True)
    tall = "<div style='height:4000px'></div>"
    crystal = page(
        "甲",
        "crystals",
        "<article class='wiki-article' id='read' style='height:180px;overflow:auto'>"
        + tall
        + "<a id='leave' href='/admin/crystals/b'>乙</a></article>",
    )
    session = page(
        "会话",
        "session",
        tall + "<a id='leave' href='/admin/crystals/b'>乙</a><p id='kind'>session</p>",
    )
    file_page = page(
        "文件",
        "file",
        "<div id='file-preview-stage' style='height:180px;overflow:auto'>"
        + tall
        + "</div><a id='leave' href='/admin/crystals/b'>乙</a>",
    )
    other = page("乙", "crystals", "<h1>" + button + "乙</h1>")
    assert "rogmem-return-pos" in crystal
    server = _serve(
        {
            "/admin/crystals/a": crystal,
            "/admin/crystals/b": other,
            "/admin/sources/s1": session,
            "/admin/sources/f1": file_page,
        }
    )
    host, port = server.server_address
    base = f"http://{host}:{port}"

    def moved(tab, script: str) -> int:
        value = tab.evaluate(script)
        assert value >= 600
        return value

    try:
        with playwright.sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            crystal_tab = browser.new_page()
            crystal_tab.goto(base + "/admin/crystals/a", wait_until="domcontentloaded")
            moved(crystal_tab, "() => { var el = document.querySelector('.wiki-article'); el.scrollTop = 700; return el.scrollTop; }")
            crystal_tab.click("#leave")
            crystal_tab.wait_for_url(re.compile(r"/admin/crystals/b$"))
            crystal_tab.locator("[data-rogmem-back]").click()
            crystal_tab.wait_for_url(re.compile(r"/admin/crystals/a(?:$|[?#])"))
            crystal_tab.wait_for_function("() => document.querySelector('.wiki-article').scrollTop >= 600")
            crystal_tab.click("#leave")
            crystal_tab.wait_for_url(re.compile(r"/admin/crystals/b$"))
            crystal_tab.go_back()
            crystal_tab.wait_for_url(re.compile(r"/admin/crystals/a(?:$|[?#])"))
            crystal_tab.wait_for_function("() => document.querySelector('.wiki-article').scrollTop >= 600")

            session_tab = browser.new_page()
            session_tab.goto(base + "/admin/sources/s1", wait_until="domcontentloaded")
            moved(
                session_tab,
                "() => { var el = document.scrollingElement; el.scrollTop = 900; return el.scrollTop; }",
            )
            session_tab.click("#leave")
            session_tab.wait_for_url(re.compile(r"/admin/crystals/b$"))
            session_tab.go_back()
            session_tab.wait_for_url(re.compile(r"/admin/sources/s1(?:$|[?#])"))
            session_tab.wait_for_function("() => document.scrollingElement.scrollTop >= 600")

            file_tab = browser.new_page()
            file_tab.goto(base + "/admin/sources/f1", wait_until="domcontentloaded")
            moved(
                file_tab,
                "() => { var el = document.getElementById('file-preview-stage'); el.scrollTop = 700; return el.scrollTop; }",
            )
            file_tab.click("#leave")
            file_tab.wait_for_url(re.compile(r"/admin/crystals/b$"))
            file_tab.locator("[data-rogmem-back]").click()
            file_tab.wait_for_url(re.compile(r"/admin/sources/f1(?:$|[?#])"))
            file_tab.wait_for_function("() => document.getElementById('file-preview-stage').scrollTop >= 600")
            browser.close()
    finally:
        server.shutdown()
