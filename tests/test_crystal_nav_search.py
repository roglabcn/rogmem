"""结晶导航搜索：篇名、别名、速写和正文走已有结晶索引，结果带稳定 id。"""

from __future__ import annotations

import urllib.parse

import pytest

from rogmem.crystal_store import CrystalStore, ThinCrystal
from rogmem.ui import crystal_page


def _open(tmp_path, monkeypatch):
    monkeypatch.setenv("ROGMEM_DATA", str(tmp_path))
    monkeypatch.setenv("ROGMEM_SCAN", str(tmp_path / "scan"))
    monkeypatch.setenv("ROGMEM_NO_PASSWORD", "1")
    monkeypatch.setenv("ROGMEM_EMBED", "off")
    monkeypatch.delenv("ROGMEM_LLM_BASE", raising=False)
    from rogmem import engine

    engine.connect(tmp_path, tmp_path / "scan")
    engine.set_embed_mode("off")
    return engine


def _put(engine, **kwargs):
    kwargs.setdefault("revision", 0)
    kwargs.setdefault("status", "active")
    CrystalStore(engine.db()).put(ThinCrystal(**kwargs))


def test_blank_query_does_not_touch_the_index(tmp_path, monkeypatch):
    engine = _open(tmp_path, monkeypatch)

    def boom():
        raise AssertionError("空查询不该读库")

    monkeypatch.setattr(engine, "db", boom)
    assert engine.crystal_nav_search("   ") == {"items": []}


def test_nav_search_matches_name_alias_sketch_and_body(tmp_path, monkeypatch):
    engine = _open(tmp_path, monkeypatch)
    _put(engine, id="by-name", type="概念", name="北港灯塔", body_md="正文没有检索词。")
    _put(
        engine,
        id="by-alias",
        type="概念",
        name="航标页",
        aliases=["雾季航标"],
        body_md="正文只写如何指路，没有别名那几个字。",
    )
    _put(engine, id="by-sketch", type="概念", name="速写页", sketch_md="速写里有 NAVSKETCHMARK。", body_md="速写页正文。")
    _put(engine, id="by-body", type="概念", name="正文页", body_md="段落中间出现 NAVBODYMARK 然后结束。")
    _put(engine, id="withdrawn", type="概念", name="已撤回灯塔", status="rejected", body_md="NAVBODYMARK 不该出现。")

    by_name = engine.crystal_nav_search("北港灯塔")["items"]
    assert [item["id"] for item in by_name] == ["by-name"]
    assert by_name[0]["name"] == "北港灯塔"

    by_alias = engine.crystal_nav_search("雾季航标")["items"]
    assert [item["id"] for item in by_alias] == ["by-alias"]
    assert "雾季航标" in by_alias[0]["excerpt"]

    by_sketch = engine.crystal_nav_search("NAVSKETCHMARK")["items"]
    assert [item["id"] for item in by_sketch] == ["by-sketch"]
    assert "NAVSKETCHMARK" in by_sketch[0]["excerpt"]

    by_body = engine.crystal_nav_search("NAVBODYMARK")["items"]
    assert [item["id"] for item in by_body] == ["by-body"]
    assert "NAVBODYMARK" in by_body[0]["excerpt"]
    assert "\n" not in by_body[0]["excerpt"]


def test_nav_search_uses_the_crystal_index_not_a_body_scan(tmp_path, monkeypatch):
    engine = _open(tmp_path, monkeypatch)
    _put(engine, id="lamp", type="概念", name="灯塔", body_md="正文里有 ONLYINDEXMARK。")
    engine.db().execute("DELETE FROM fts_crystal WHERE crystal_id=?", ("lamp",))
    engine.db().commit()
    assert engine.crystal_nav_search("ONLYINDEXMARK")["items"] == []


def test_nav_search_api_returns_stable_ids(tmp_path, monkeypatch):
    engine = _open(tmp_path, monkeypatch)
    _put(engine, id="lamp-page", type="概念", name="北港灯塔", body_md="APIHARBORMARK 在正文。")
    from starlette.testclient import TestClient
    from rogmem.app import mcp

    client = TestClient(mcp.streamable_http_app())
    blank = client.get("/admin/api/crystals/search", params={"q": "  "})
    assert blank.status_code == 200
    assert blank.json() == {"items": []}
    found = client.get("/admin/api/crystals/search", params={"q": "APIHARBORMARK"})
    assert found.status_code == 200
    assert found.json()["items"] == [
        {"id": "lamp-page", "name": "北港灯塔", "excerpt": found.json()["items"][0]["excerpt"]}
    ]
    assert "APIHARBORMARK" in found.json()["items"][0]["excerpt"]


def _detail() -> dict:
    return {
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
        "body_md": "# 云岚甲\n\n正文留在中间。\n",
        "sketch_md": "",
    }


def _serve(html: str):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = html.encode()
            self.send_response(200)
            self.send_header("content-type", "text/html; charset=utf-8")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = __import__("threading").Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


_SEARCH_STUB = """
window.fetch = function (url) {
  var target = String(url);
  if (target.indexOf("/admin/api/crystals/search") >= 0) {
    return Promise.resolve({
      ok: true,
      status: 200,
      json: function () {
        return Promise.resolve({items: [{id: "hit-1", name: "灯塔", excerpt: "一段摘录"}]});
      }
    });
  }
  if (target.indexOf("/admin/api/graph") >= 0) {
    return Promise.resolve({ok: true, status: 200, json: function () { return Promise.resolve({nodes: [], edges: []}); }});
  }
  return Promise.resolve({ok: true, status: 200, json: function () { return Promise.resolve({}); }});
};
"""


def test_cancel_keeps_the_page_that_was_open_and_results_keep_their_id():
    """Cancel returns to the same view. A result link carries that page and a stable id."""
    playwright = pytest.importorskip("playwright.sync_api")
    html = crystal_page(_detail(), [], [{"id": "c1", "name": "云岚甲"}], "", "active", view="graph")
    server = _serve(html)
    host, port = server.server_address
    try:
        with playwright.sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page()
            page.add_init_script(_SEARCH_STUB)
            page.goto(f"http://{host}:{port}/admin/crystals/c1?view=graph", wait_until="domcontentloaded")
            assert page.locator("#graph").count() == 1
            page.click("#crystal-nav-search")
            page.fill("#crystal-nav-q", "灯塔")
            page.locator("#crystal-nav-find button[type=submit]").click()
            page.wait_for_selector(".nav-hits a")
            href = page.locator(".nav-hits a").get_attribute("href") or ""
            assert "/admin/crystals/hit-1" in href
            assert "view=graph" in href or "view%3Dgraph" in href
            assert page.locator("#graph").count() == 1
            page.click("#crystal-nav-cancel")
            page.wait_for_function("() => !document.querySelector('.nav-hits')")
            assert page.locator("#graph").count() == 1
            assert "view=graph" in page.url
            assert page.url.rstrip("/").endswith("/admin/crystals/c1") or "/admin/crystals/c1?" in page.url
            browser.close()
    finally:
        server.shutdown()


def test_title_back_returns_to_the_page_open_before_the_result():
    """标题上的返回回到跳进来之前的那一页。搜索结果列表交给取消，不再占这个按钮。"""
    playwright = pytest.importorskip("playwright.sync_api")
    detail = _detail()
    detail["id"] = "hit-1"
    detail["name"] = "灯塔"
    html = crystal_page(detail, [], [{"id": "hit-1", "name": "灯塔"}], "", "active", view="graph")
    server = _serve(html)
    host, port = server.server_address
    origin = "/admin/crystals/c1?view=graph"
    try:
        with playwright.sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page()
            page.add_init_script(_SEARCH_STUB)
            quoted = urllib.parse.quote(origin, safe="")
            page.goto(
                f"http://{host}:{port}/admin/crystals/hit-1?q={urllib.parse.quote('灯塔')}&from={quoted}",
                wait_until="domcontentloaded",
            )
            page.wait_for_selector("#crystal-search-back:not([hidden])")
            page.click("#crystal-search-back")
            page.wait_for_url("**/admin/crystals/c1?view=graph")
            browser.close()
    finally:
        server.shutdown()


def test_cancel_does_not_follow_a_return_address_outside_the_console():
    playwright = pytest.importorskip("playwright.sync_api")
    detail = _detail()
    detail["id"] = "hit-1"
    detail["name"] = "灯塔"
    html = crystal_page(detail, [], [{"id": "hit-1", "name": "灯塔"}], "", "active")
    server = _serve(html)
    host, port = server.server_address
    try:
        with playwright.sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page()
            page.add_init_script(_SEARCH_STUB)
            page.goto(
                f"http://{host}:{port}/admin/crystals/hit-1?q={urllib.parse.quote('灯塔')}&from=https://evil.example/phish",
                wait_until="domcontentloaded",
            )
            page.click("#crystal-nav-cancel")
            page.wait_for_function("() => location.search.indexOf('evil.example') < 0")
            assert page.url.startswith(f"http://{host}:{port}/admin/crystals/hit-1")
            assert "evil.example" not in page.url
            browser.close()
    finally:
        server.shutdown()
    html = crystal_page(_detail(), [], [{"id": "c1", "name": "云岚甲"}], "", "active")
    head = html.split("class='nav-head'", 1)[1].split("id='crystal-nav-body'", 1)[0]
    assert head.index("结晶导航") < head.index("id='crystal-nav-search'") < head.index("id='crystal-nav-fold'")
    assert "aria-label='搜索结晶'" in head
    assert ">搜索</button>" in head
    assert "id='crystal-nav-cancel'" in head
    assert ">取消</button>" in head
    assert "id='crystal-nav-find'" in head
    column = html.split("<div class='wiki-main'>", 1)[1].split("<article class='wiki-article'>", 1)[0]
    assert column.index("id='crystal-search-back'") < column.index("云岚甲")
    assert ">返回</button>" in column
    script = html.split("id='crystal-nav-find'", 1)[1]
    assert "300" in script
    assert "/admin/api/crystals/search?q=" in script
    assert "if (!text) return;" in script
    assert "rogmem-crystal-nav-search" in script
    assert "crystal-search-back" in script
    assert "没有找到结晶。" in script
