"""The crystal index is the page a reader can open.

Claims live in their own index. A page can be full while that claim index is
empty, and search would then miss the crystal. This index follows the stored
page: its name, the names it already publishes, the short sketch, and the body.
"""

from __future__ import annotations

import json
import re
import sqlite3

import jieba

_UNSET = {"", "尚无来源", "暂无来源"}
CRYSTAL_INDEX_VERSION = 1


def tokens(text: str) -> str:
    parts = [part for part in jieba.cut_for_search(text or "") if part.strip()]
    return " ".join(parts)


_FOOTNOTE_REF = re.compile(r"[ \t]*\[\^\d+\]")
_EXCESS_BLANKS = re.compile(r"\n{3,}")


def readable_text(name: str, body: str, sketch: str) -> str:
    from rogmem.pages_md import strip_source_marks

    # 〔源 …〕 marks and dangling [^N] footnote anchors carry no retrieval content.
    # When body_md is present, sketch_md is a summary of the same page; concatenating
    # both duplicates prose in search passages. Fall back to sketch_md only when body_md is empty.
    primary = strip_source_marks(body or "").strip()
    if not primary:
        primary = strip_source_marks(sketch or "").strip()
    if primary:
        primary = _FOOTNOTE_REF.sub("", primary)
        primary = _EXCESS_BLANKS.sub("\n\n", primary).strip()
    title = (name or "").strip()
    if not primary:
        return title
    if not title:
        return primary
    first_line = primary.splitlines()[0].lstrip("#").strip()
    if first_line.lower().startswith(title.lower()):
        return primary
    return f"{title}\n{primary}"


def published_labels(envelope_json: str, crystal_id: str = "") -> list[str]:
    """Names already used to open this page, besides the stored title."""
    labels: list[str] = []

    def add(raw: str) -> None:
        text = str(raw or "").strip()
        if text in _UNSET or text in labels:
            return
        labels.append(text)

    if crystal_id == "owner":
        add("记忆主人")
    try:
        envelope = json.loads(envelope_json or "{}")
    except json.JSONDecodeError:
        envelope = {}
    if not isinstance(envelope, dict):
        return labels
    raw_aliases = envelope.get("aliases")
    if isinstance(raw_aliases, str):
        raw_aliases = re.split(r"[、,，]", raw_aliases)
    if isinstance(raw_aliases, list):
        for item in raw_aliases:
            add(str(item))
    keys = envelope.get("keys") if isinstance(envelope.get("keys"), dict) else {}
    summary = envelope.get("summary") if isinstance(envelope.get("summary"), dict) else {}
    for bucket in (keys, summary):
        for key in ("真名", "别名"):
            raw = str(bucket.get(key) or "")
            if raw in _UNSET:
                continue
            for part in re.split(r"[、,，]", raw):
                add(part)
    return labels


def index_page(name: str, body: str, sketch: str, labels: list[str]) -> str:
    """Page text plus sketch terms and published names, so FTS can land on body, sketch, or alias."""
    from rogmem.pages_md import strip_source_marks

    page = readable_text(name, body, sketch)
    extra: list[str] = []
    clean_sketch = _FOOTNOTE_REF.sub("", strip_source_marks(sketch or "")).strip()
    if clean_sketch and clean_sketch not in page:
        extra.append(clean_sketch)
    for label in labels:
        if label and label not in page and label not in extra:
            extra.append(label)
    if not extra:
        return page
    if not page:
        return "\n".join(extra)
    return page + "\n" + "\n".join(extra)


def excerpt(page: str, query: str, limit: int = 240) -> str:
    text = (page or "").strip()
    if len(text) <= limit:
        return text
    at = -1
    for part in jieba.cut_for_search(query or ""):
        piece = part.strip()
        if not piece:
            continue
        at = text.find(piece)
        if at >= 0:
            break
    if at < 0:
        return text[:limit].rstrip()
    start = max(0, at - 40)
    return text[start : start + limit].strip()



# Function words carry no topic. Left in, a long unrelated block can outscore
# the block that shares the query's content words. Language-level lists only.
_EN_STOPWORDS = frozenset(
    """
    a an the and or but if then than so as of at by for with about into onto from to in on
    off over under up down out is am are was were be been being do does did done have has had
    having will would shall should can could may might must not no nor it its this that these
    those there here i me my we us our you your he him his she her they them their who whom
    whose which what when where why how all any some each every both few more most other such
    only own same too very just also
    """.split()
)
_ZH_STOPWORDS = frozenset(
    """
    的 了 在 是 和 与 及 或 也 都 就 而 被 把 着 过 吗 呢 吧 啊 呀 么 之 其 这 那 有 又 还
    很 不 没 我 你 他 她 它 们 我们 你们 他们 她们 自己 什么 怎么 怎样 哪 哪里 哪个 哪些 谁
    一个 一些 这个 那个 这些 那些 以及 因为 所以 但是 如果 然后 还是 或者 而且 并且 就是
    可以 已经 时候 于 对 向 从 到 等 并
    """.split()
)
_STOPWORDS = _EN_STOPWORDS | _ZH_STOPWORDS
_TOKEN_RUN = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]+")


def _content_tokens(text: str) -> list[str]:
    """Lowercased word tokens without punctuation, stopwords or single-letter noise.

    Latin runs split on non-word characters, as ``search_lanes._token_overlap``
    does; Chinese runs are segmented into words so function words can be dropped.
    """
    out: list[str] = []
    for run in _TOKEN_RUN.findall((text or "").lower()):
        if "\u4e00" <= run[0] <= "\u9fff":
            parts = [part.strip() for part in jieba.cut(run)]
        else:
            parts = [run]
        for part in parts:
            if not part or part in _STOPWORDS:
                continue
            if len(part) == 1 and part.isascii():
                continue
            out.append(part)
    return out


def _relevance(block_tokens: list[str], query_tokens: set[str]) -> tuple[int, int]:
    """(distinct matched query tokens, total occurrences of those tokens)."""
    if not block_tokens or not query_tokens:
        return 0, 0
    counts: dict[str, int] = {}
    for token in block_tokens:
        counts[token] = counts.get(token, 0) + 1
    matched = [token for token in query_tokens if token in counts]
    return len(matched), sum(counts[token] for token in matched)


def _section_spans(text: str) -> list[tuple[int, int]]:
    """Spans of ``## `` sections; leading prose before the first heading is its own span."""
    starts = [0]
    pos = 0
    for line in text.splitlines(keepends=True):
        if line.startswith("## ") and pos > 0:
            starts.append(pos)
        pos += len(line)
    spans = []
    for index, start in enumerate(starts):
        end = starts[index + 1] if index + 1 < len(starts) else len(text)
        if text[start:end].strip():
            spans.append((start, end))
    return spans


def _paragraph_spans(text: str, start: int, end: int) -> list[tuple[int, int]]:
    """Spans of blank-line separated paragraphs inside ``text[start:end]``."""
    spans: list[tuple[int, int]] = []
    cursor = start
    for match in re.finditer(r"\n[ \t]*\n\s*", text[start:end]):
        stop = start + match.start()
        if text[cursor:stop].strip():
            spans.append((cursor, stop))
        cursor = start + match.end()
    if text[cursor:end].strip():
        spans.append((cursor, end))
    return spans


def _best_span(text: str, spans: list[tuple[int, int]], query_tokens: set[str]) -> int:
    """Index of the best span: coverage first, then frequency, then earlier position."""
    best_index = 0
    best_key = (-1, -1)
    for index, (start, end) in enumerate(spans):
        key = _relevance(_content_tokens(text[start:end]), query_tokens)
        if key > best_key:
            best_key = key
            best_index = index
    return best_index


def _slice(text: str, start: int, end: int) -> str:
    return text[start:end].strip()


def relevant_passage(page: str, query: str, *, max_chars: int = 1200) -> str:
    """Return the query-relevant Markdown section or paragraph for search hits.

    Search used to take a fixed 240-character window around the first query
    token, which often cut facts written later in the same section. Short pages
    stay intact. Otherwise the best ``## `` section is returned whole when it
    fits ``max_chars``; a longer section narrows to the best paragraph and its
    neighbours. Blocks are ranked by distinct matched content tokens, then by
    matched frequency, then by earlier position. The result is always a
    continuous slice of the page. Admin list summaries keep calling
    ``excerpt(..., limit=160)``.
    """
    text = (page or "").strip()
    if not text:
        return ""
    if len(text) <= 240:
        return text
    query_tokens = set(_content_tokens(query))
    sections = _section_spans(text)
    if len(sections) <= 1:
        candidates = _paragraph_spans(text, 0, len(text))
    else:
        candidates = sections
    if len(candidates) <= 1 and len(text) <= max_chars:
        return text
    if not candidates:
        return excerpt(text, query, limit=max_chars)

    index = _best_span(text, candidates, query_tokens)
    start, end = candidates[index]
    if len(_slice(text, start, end)) <= max_chars:
        return _slice(text, start, end)

    paragraphs = _paragraph_spans(text, start, end)
    if len(paragraphs) <= 1:
        return excerpt(_slice(text, start, end), query, limit=max_chars)
    hit = _best_span(text, paragraphs, query_tokens)
    hit_start, hit_end = paragraphs[hit]
    lo = max(0, hit - 1)
    hi = min(len(paragraphs), hit + 2)
    if len(_slice(text, paragraphs[lo][0], paragraphs[hi - 1][1])) <= max_chars:
        return _slice(text, paragraphs[lo][0], paragraphs[hi - 1][1])
    if len(_slice(text, hit_start, hit_end)) <= max_chars:
        return _slice(text, hit_start, hit_end)
    return excerpt(_slice(text, hit_start, hit_end), query, limit=max_chars)

def _labels_for(con: sqlite3.Connection, crystal_id: str) -> list[str]:
    try:
        row = con.execute(
            "SELECT IFNULL(envelope_json,'') AS envelope_json FROM crystallizations WHERE id=?",
            (crystal_id,),
        ).fetchone()
    except sqlite3.OperationalError:
        return published_labels("", crystal_id)
    if row is None:
        return published_labels("", crystal_id)
    return published_labels(row["envelope_json"] or "", crystal_id)


def sync_crystal(
    con: sqlite3.Connection,
    crystal_id: str,
    name: str,
    body: str,
    sketch: str,
    status: str,
    labels: list[str] | None = None,
) -> None:
    try:
        con.execute("DELETE FROM fts_crystal WHERE crystal_id=?", (crystal_id,))
    except sqlite3.OperationalError:
        return
    if status != "active":
        return
    if labels is None:
        labels = _labels_for(con, crystal_id)
    page = index_page(name, body, sketch, labels)
    if not page:
        return
    con.execute("INSERT INTO fts_crystal(crystal_id, text) VALUES(?,?)", (crystal_id, tokens(page)))


def reindex_crystals(con: sqlite3.Connection) -> None:
    con.execute("DELETE FROM fts_crystal")
    rows = con.execute(
        """SELECT id, name, status, IFNULL(body_md,'') AS body_md, IFNULL(sketch_md,'') AS sketch_md,
                  IFNULL(envelope_json,'') AS envelope_json
           FROM crystallizations"""
    )
    for row in rows:
        sync_crystal(
            con,
            row["id"],
            row["name"] or "",
            row["body_md"] or "",
            row["sketch_md"] or "",
            row["status"] or "",
            published_labels(row["envelope_json"] or "", row["id"]),
        )
    # 段级索引不在这里全量重建：它只在口径升版或首次接入时重建一次（ensure_index_current），
    # 每次启动都重切段+逐段分词是纯开销。


def ensure_crystal_index_current(
    con: sqlite3.Connection, version: int = CRYSTAL_INDEX_VERSION
) -> bool:
    """口径没变且索引非空时不动；首次、升版或已有活跃词条但 FTS 为空时全量重建并记下版本。"""
    try:
        row = con.execute(
            "SELECT v FROM settings WHERE k='crystal_index_version'"
        ).fetchone()
    except sqlite3.OperationalError:
        return False
    if row is not None and str(row[0]) == str(version):
        try:
            if con.execute("SELECT 1 FROM fts_crystal LIMIT 1").fetchone() is not None:
                return False
            if (
                con.execute(
                    "SELECT 1 FROM crystallizations WHERE status='active' LIMIT 1"
                ).fetchone()
                is None
            ):
                return False
        except sqlite3.OperationalError:
            return False
    try:
        reindex_crystals(con)
        con.execute(
            "INSERT INTO settings(k,v) VALUES('crystal_index_version',?)"
            " ON CONFLICT(k) DO UPDATE SET v=excluded.v",
            (str(version),),
        )
    except sqlite3.OperationalError:
        return False
    return True
