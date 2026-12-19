"""已经确认没有调用方的函数不要再回到运行路径。

宿主按方法名调用的接口，以及已经注册的 HTTP 路由，不在这张名单里。
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

RETIRED = {
    "rogmem/engine.py": frozenset(
        {
            "list_agents",
            "ingest_saved",
            "_fill_missing_vectors",
            "embed_public",
            "_index_document",
            "_call_not_taken",
            "_pipeline_value",
            "_first_real_line",
            "_integrate_decision",
            "_existing_page_body",
            "_style_delta",
            "_as_clock",
            "_slice_live_rows",
            "_turn_in_project",
            "_age",
            "list_crystals",
            "_parse_iso",
            "read_document",
            "_apply_outcome",
            "agent_has_capability",
            "_valid_until_expired",
            "_effective_valid_until",
        }
    ),
    "rogmem/ui.py": frozenset({"_one_sentence", "_origin_links_html"}),
    "rogmem/app.py": frozenset({"_bearer"}),
}


def _python_files():
    for path in ROOT.rglob("*.py"):
        if "vendor" in path.parts or "__pycache__" in path.parts or path.resolve() == Path(__file__).resolve():
            continue
        if any(part.startswith(".") for part in path.relative_to(ROOT).parts):
            continue
        yield path


def _defined(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def test_retired_helpers_are_not_defined():
    for rel, names in RETIRED.items():
        found = sorted(names & _defined(ROOT / rel))
        assert found == [], rel


def test_retired_names_have_no_python_references():
    names = sorted({name for group in RETIRED.values() for name in group})
    pattern = re.compile(r"\b(?:" + "|".join(re.escape(name) for name in names) + r")\b")
    hits = []
    for path in _python_files():
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if pattern.search(line):
                hits.append(f"{path.relative_to(ROOT)}:{lineno}")
    assert hits == []


def test_host_callbacks_and_registered_routes_stay():
    hermes = (ROOT / "rogmem/hermes_memory.py").read_text(encoding="utf-8")
    assert "def is_available" in hermes
    assert "def handle_tool_call" in hermes
    installer = (ROOT / "installer/rogmem_installer.py").read_text(encoding="utf-8")
    assert "def do_OPTIONS" in installer
    app = (ROOT / "rogmem/app.py").read_text(encoding="utf-8")
    assert '@mcp.custom_route("/healthz"' in app
    assert '@mcp.custom_route("/admin/api/diag/write-lock"' in app
