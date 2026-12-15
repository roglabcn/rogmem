"""Graph + temporal search lanes and per-lane caps (P0-1 / Hindsight parity)."""

from __future__ import annotations

from datetime import datetime, timezone

from rogmem.retrieve import (
    DEFAULT_LANE_CAP,
    cap_per_source,
    rrf_fuse,
    select_with_temporal_coverage,
)
from rogmem.temporal_query import extract_temporal_window, strip_temporal_phrases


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


def test_cap_per_source_matches_hindsight_semantics():
    rows = [("a", {}), ("b", {}), ("c", {}), ("d", {})]
    assert [k for k, _ in cap_per_source(rows, 2)] == ["a", "b"]
    assert cap_per_source(rows, 0) is rows
    assert cap_per_source(rows, -1) is rows
    assert cap_per_source(rows, 10) is rows
    assert DEFAULT_LANE_CAP > 0


def test_temporal_coverage_round_robin_spreads_buckets():
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    end = datetime(2025, 12, 31, tzinfo=timezone.utc)
    jan = datetime(2025, 1, 15, tzinfo=timezone.utc)
    jul = datetime(2025, 7, 15, tzinfo=timezone.utc)
    pool = [
        {"id": "j1", "similarity": 1.0, "event_at": jan},
        {"id": "j2", "similarity": 0.99, "event_at": jan},
        {"id": "j3", "similarity": 0.98, "event_at": jan},
        {"id": "u1", "similarity": 0.95, "event_at": jul},
    ]
    selected = select_with_temporal_coverage(pool, start, end, limit=2, n_buckets=8)
    months = {row["event_at"].month for row in selected}
    assert months == {1, 7}


def test_extract_temporal_window_chinese_season_and_english():
    ref = datetime(2026, 11, 20, tzinfo=timezone.utc)
    spring = extract_temporal_window("去年春天项目故障", ref)
    assert spring is not None
    assert spring[0].year == 2025 and spring[0].month == 1
    assert spring[1].month == 3
    assert "项目故障" in strip_temporal_phrases("去年春天项目故障")
    week = extract_temporal_window("last week", ref)
    assert week is not None
    assert week[0].date().isoformat() == "2026-11-09"
    assert extract_temporal_window("没有时间线索", ref) is None


def test_a_renamed_page_is_what_a_later_search_opens(tmp_path, monkeypatch):
    engine = _open(tmp_path, monkeypatch)
    con = engine.db()
    con.execute(
        "INSERT INTO crystallizations(id,type,name,status,summary_json,chapters_json,body_md) VALUES('north','概念','北窗','active','{}','{}','窗页')"
    )
    con.execute(
        "UPDATE crystallizations SET envelope_json=? WHERE id='north'",
        ('{"aliases":["小北"]}',),
    )
    con.commit()
    first = [item["crystal"] for _key, item in engine._pages_opened_by("小北", 3)]
    assert first == ["北窗"], first
    con.execute("UPDATE crystallizations SET name='灯塔', revision=COALESCE(revision, 0) + 1 WHERE id='north'")
    con.commit()
    renamed = [item["crystal"] for _key, item in engine._pages_opened_by("灯塔", 3)]
    assert renamed == ["灯塔"], renamed
    stale = [item["crystal"] for _key, item in engine._pages_opened_by("北窗", 3)]
    assert stale == [], stale


def test_graph_lane_does_not_open_pages_that_cannot_enter_the_answer(tmp_path, monkeypatch):
    """The answer is a short list. A weaker link's page cannot displace a stronger one."""
    from rogmem.search_lanes import graph_lane

    engine = _open(tmp_path, monkeypatch)
    con = engine.db()
    now = "2026-06-01T00:00:00+00:00"
    con.execute(
        """INSERT INTO sources(id,kind,ingested_at,content_hash,body,status,lane)
           VALUES('cap-src','user',?,'cap-h','夹具','已萃取','fast')""",
        (now,),
    )
    con.execute(
        "INSERT INTO crystallizations(id,type,name,status,summary_json,chapters_json,body_md) VALUES('seed','概念','入口','active','{}','{}','入口页')"
    )
    con.execute(
        "INSERT INTO crystallizations(id,type,name,status,summary_json,chapters_json,body_md) VALUES('hub','工程','灯塔','active','{}','{}','灯塔页正文')"
    )
    con.execute(
        """INSERT INTO statements(id,crystal_id,field,text,quote,source_id,trust,rank,event_at,created_at)
           VALUES('st-hub','hub','概述','雾灯口令只写在灯塔','雾灯口令只写在灯塔','cap-src','written','user',?,?)""",
        (now, now),
    )
    for index in range(8):
        con.execute(
            "INSERT INTO edges(id,src,dst,kind,statement_id,ended) VALUES(?,?,?,?,?,0)",
            (f"e-hub-{index}", "seed", "hub", "关联", "st-hub"),
        )
    for index in range(6):
        cid = f"weak-{index}"
        con.execute(
            "INSERT INTO crystallizations(id,type,name,status,summary_json,chapters_json,body_md) VALUES(?,?,?,'active','{}','{}',?)",
            (cid, "概念", f"旁支{index}", f"旁支{index}的正文"),
        )
        con.execute(
            "INSERT INTO edges(id,src,dst,kind,statement_id,ended) VALUES(?,?,?,?,?,0)",
            (f"e-weak-{index}", "seed", cid, "关联", ""),
        )
    con.commit()
    sqls: list[str] = []
    con.set_trace_callback(sqls.append)
    hits, raw = graph_lane(
        con,
        "入口",
        identity_crystal_ids=["seed"],
        statement_crystal_ids=[],
        budget=2,
    )
    con.set_trace_callback(None)
    body_reads = sum(1 for sql in sqls if "body_md" in sql)
    texts = [item.get("text", "") for _key, item in hits]
    assert body_reads <= 2, body_reads
    assert any("灯塔" in text for text in texts), hits
    assert any("雾灯口令" in text for text in texts), hits
    assert all("旁支" not in text for text in texts), hits
    assert raw > len(hits)


def test_graph_lane_reaches_neighbour_statement(tmp_path, monkeypatch):
    engine = _open(tmp_path, monkeypatch)
    con = engine.db()
    now = "2026-06-01T00:00:00+00:00"
    con.execute(
        """INSERT INTO sources(id,kind,ingested_at,content_hash,body,status,lane)
           VALUES('g-src','user',?,'g-h','夹具','已萃取','fast')""",
        (now,),
    )
    con.execute(
        "INSERT INTO crystallizations(id,type,name,status,summary_json,chapters_json) VALUES('alice','人物','爱丽丝','active','{}','{}')"
    )
    con.execute(
        "INSERT INTO crystallizations(id,type,name,status,summary_json,chapters_json) VALUES('proj','工程','灯塔计划','active','{}','{}')"
    )
    con.execute(
        """INSERT INTO statements(id,crystal_id,field,text,quote,source_id,trust,rank,event_at,created_at)
           VALUES('st-alice','alice','概述','爱丽丝负责灯塔计划','爱丽丝负责灯塔计划','g-src','written','user',?,?)""",
        (now, now),
    )
    con.execute(
        """INSERT INTO statements(id,crystal_id,field,text,quote,source_id,trust,rank,event_at,created_at)
           VALUES('st-proj','proj','概述','灯塔计划在雾季断电','灯塔计划在雾季断电','g-src','written','user',?,?)""",
        (now, now),
    )
    con.execute("INSERT INTO fts_stmt(stmt_id,text) VALUES(?,?)", ("st-alice", engine._tokens("爱丽丝负责灯塔计划")))
    con.execute(
        "INSERT INTO edges(id,src,dst,kind,statement_id,ended) VALUES('e1','alice','proj','关联','st-alice',0)"
    )
    con.commit()
    found = engine.search("爱丽丝", limit=5)
    texts = [item.get("text", "") for item in found.get("crystals", [])]
    assert any("雾季断电" in text for text in texts), found


def test_temporal_lane_prefers_in_window_event_at_not_ingested(tmp_path, monkeypatch):
    engine = _open(tmp_path, monkeypatch)
    con = engine.db()
    con.execute(
        """INSERT INTO sources(id,kind,event_at,event_basis,ingested_at,content_hash,body,status,lane)
           VALUES('t-old','user','2025-02-10T00:00:00+00:00','utterance','2026-11-01T00:00:00+00:00','t-old-h','旧','已萃取','fast')"""
    )
    con.execute(
        """INSERT INTO sources(id,kind,event_at,event_basis,ingested_at,content_hash,body,status,lane)
           VALUES('t-new','user','2025-08-10T00:00:00+00:00','utterance','2026-11-01T00:00:00+00:00','t-new-h','新','已萃取','fast')"""
    )
    con.execute(
        "INSERT INTO crystallizations(id,type,name,status,summary_json,chapters_json) VALUES('topic','概念','雾季课题','active','{}','{}')"
    )
    con.execute(
        """INSERT INTO statements(id,crystal_id,field,text,quote,source_id,trust,rank,event_at,created_at)
           VALUES('spring-hit','topic','概述','雾季课题春季故障复盘','雾季课题春季故障复盘','t-old','written','user',
                  '2025-02-10T00:00:00+00:00','2026-11-01T00:00:00+00:00')"""
    )
    con.execute(
        """INSERT INTO statements(id,crystal_id,field,text,quote,source_id,trust,rank,event_at,created_at)
           VALUES('summer-miss','topic','概述','雾季课题夏季扩容','雾季课题夏季扩容','t-new','written','user',
                  '2025-08-10T00:00:00+00:00','2026-11-01T00:00:00+00:00')"""
    )
    # No FTS rows: identity/FTS miss; temporal lane must surface the spring hit alone.
    found = engine.search("去年春天雾季课题", limit=5)
    texts = [item.get("text", "") for item in found.get("crystals", [])]
    assert any("春季故障" in text for text in texts), found
    assert all("夏季扩容" not in text for text in texts)


def test_search_still_ranks_strong_fts_first(tmp_path, monkeypatch):
    """Regression: existing FTS ranking must not regress after extra lanes."""
    engine = _open(tmp_path, monkeypatch)
    con = engine.db()
    query = "暹罗猫每天吃鱼"
    weak = "每天吃一点青菜"
    strong = "暹罗猫每天吃鱼 暹罗猫每天吃鱼 暹罗猫每天吃鱼"
    con.execute(
        "INSERT INTO crystallizations(id,type,name,status,summary_json,chapters_json) VALUES('rank-c','人物','夹具人','active','{}','{}')"
    )
    con.execute(
        """INSERT INTO sources(id,kind,ingested_at,content_hash,body,status,lane)
           VALUES('rank-src','user','2026-10-25T00:00:00+00:00','rank-h','夹具','已萃取','fast')"""
    )
    for i in range(24):
        sid = f"weak-{i:02d}"
        text = f"{weak} {i}"
        con.execute(
            """INSERT INTO statements(id,crystal_id,field,text,quote,source_id,trust,rank,created_at)
               VALUES(?,?,?,?,?,?, 'written','user',?)""",
            (sid, "rank-c", "概述", text, text, "rank-src", "2026-10-25T00:00:00+00:00"),
        )
        con.execute("INSERT INTO fts_stmt(stmt_id,text) VALUES(?,?)", (sid, engine._tokens(text)))
    con.execute(
        """INSERT INTO statements(id,crystal_id,field,text,quote,source_id,trust,rank,created_at)
           VALUES('strong-late','rank-c','概述',?,?, 'rank-src','written','user',?)""",
        (strong, strong, "2026-10-25T00:00:01+00:00"),
    )
    con.execute("INSERT INTO fts_stmt(stmt_id,text) VALUES(?,?)", ("strong-late", engine._tokens(strong)))
    con.commit()
    found = engine.search(query, limit=5)
    texts = [item.get("text", "") for item in found.get("crystals", [])]
    assert texts and strong in texts[0]


def test_rrf_fuse_still_k60():
    from rogmem import retrieve

    assert retrieve.RRF_K == 60
    fused = rrf_fuse([[("only", {"n": 1})], []])
    assert fused == [{"n": 1}]


def test_graph_per_seed_fanout_cap():
    from rogmem.search_lanes import GRAPH_PER_SEED_LIMIT, _neighbours

    assert GRAPH_PER_SEED_LIMIT == 200

    class _Row(dict):
        def __getitem__(self, key):
            return dict.__getitem__(self, key)

    class FakeCon:
        def execute(self, sql, params=()):
            # One hub with 250 neighbours; cap must keep 200.
            rows = [_Row({"src": "hub", "dst": f"n{i:03d}"}) for i in range(250)]

            class Result:
                def fetchall(self_inner):
                    return rows

            return Result()

    reached = _neighbours(FakeCon(), ["hub"], hops=1, per_seed_limit=200)
    assert len(reached) == 200


def test_graph_fanout_prefers_dense_edges_not_id_order():
    """Fan-out budget is structural strength, not alphabetical crystal id."""
    from rogmem.search_lanes import _neighbours

    class _Row(dict):
        def __getitem__(self, key):
            return dict.__getitem__(self, key)

    class FakeCon:
        def execute(self, sql, params=()):
            rows = [_Row({"src": "hub", "dst": f"aaa{i:02d}"}) for i in range(30)]
            rows.extend(_Row({"src": "hub", "dst": "zzz-strong"}) for _ in range(50))

            class Result:
                def fetchall(self_inner):
                    return rows

            return Result()

    reached = _neighbours(FakeCon(), ["hub"], hops=1, per_seed_limit=10)
    assert "zzz-strong" in reached
    assert reached["zzz-strong"][1] == 50


def test_temporal_pool_prefers_similarity_not_ingest_order(tmp_path, monkeypatch):
    """In-window hits must be similarity-ranked before TEMPORAL_POOL truncation."""
    engine = _open(tmp_path, monkeypatch)
    con = engine.db()
    con.execute(
        "INSERT INTO crystallizations(id,type,name,status,summary_json,chapters_json) VALUES('topic','概念','雾季课题','active','{}','{}')"
    )
    # Many weak recent rows + one older strong match; all inside 去年春天.
    for i in range(70):
        sid = f"weak-{i:02d}"
        src = f"src-w-{i:02d}"
        con.execute(
            """INSERT INTO sources(id,kind,event_at,event_basis,ingested_at,content_hash,body,status,lane)
               VALUES(?,?, '2025-02-20T00:00:00+00:00','utterance','2026-11-01T00:00:00+00:00',?, '弱','已萃取','fast')""",
            (src, "user", f"h-{src}"),
        )
        con.execute(
            """INSERT INTO statements(id,crystal_id,field,text,quote,source_id,trust,rank,event_at,created_at)
               VALUES(?,?, '概述',?,?,?,'written','user','2025-02-20T00:00:00+00:00','2026-11-02T00:00:00+00:00')""",
            (sid, "topic", f"无关絮语 {i}", f"无关絮语 {i}", src),
        )
    con.execute(
        """INSERT INTO sources(id,kind,event_at,event_basis,ingested_at,content_hash,body,status,lane)
           VALUES('src-strong','user','2025-02-01T00:00:00+00:00','utterance','2026-10-01T00:00:00+00:00','h-strong','强','已萃取','fast')"""
    )
    con.execute(
        """INSERT INTO statements(id,crystal_id,field,text,quote,source_id,trust,rank,event_at,created_at)
           VALUES('strong','topic','概述','雾季课题春季故障复盘','雾季课题春季故障复盘','src-strong','written','user',
                  '2025-02-01T00:00:00+00:00','2026-10-01T00:00:00+00:00')"""
    )
    con.commit()
    found = engine.search("去年春天雾季课题故障", limit=5)
    texts = [item.get("text", "") for item in found.get("crystals", [])]
    assert any("春季故障" in text for text in texts), texts


def test_temporal_lane_not_drowned_by_out_of_window_recent(tmp_path, monkeypatch):
    """Window membership is the SQL predicate — ingest-order LIMIT must not hide it."""
    engine = _open(tmp_path, monkeypatch)
    con = engine.db()
    con.execute(
        "INSERT INTO crystallizations(id,type,name,status,summary_json,chapters_json) VALUES('topic','概念','雾季课题','active','{}','{}')"
    )
    for i in range(400):
        src = f"s{i}"
        con.execute(
            """INSERT INTO sources(id,kind,event_at,event_basis,ingested_at,content_hash,body,status,lane)
               VALUES(?,?, '2025-08-01T00:00:00+00:00','utterance','2026-11-01T00:00:00+00:00',?, 'x','已萃取','fast')""",
            (src, "user", f"h{i}"),
        )
        con.execute(
            """INSERT INTO statements(id,crystal_id,field,text,quote,source_id,trust,rank,event_at,created_at)
               VALUES(?,?, '概述',?,?,?,'written','user','2025-08-01T00:00:00+00:00','2026-11-02T00:00:00+00:00')""",
            (f"o{i}", "topic", f"夏季絮语{i}", f"夏季絮语{i}", src),
        )
    con.execute(
        """INSERT INTO sources(id,kind,event_at,event_basis,ingested_at,content_hash,body,status,lane)
           VALUES('src-spring','user','2025-02-01T00:00:00+00:00','utterance','2026-10-01T00:00:00+00:00','hs','强','已萃取','fast')"""
    )
    con.execute(
        """INSERT INTO statements(id,crystal_id,field,text,quote,source_id,trust,rank,event_at,created_at)
           VALUES('spring','topic','概述','雾季课题春季故障复盘','雾季课题春季故障复盘','src-spring','written','user',
                  '2025-02-01T00:00:00+00:00','2026-10-01T00:00:00+00:00')"""
    )
    con.commit()
    found = engine.search("去年春天雾季课题故障", limit=5, trace=True)
    texts = [item.get("text", "") for item in found.get("crystals", [])]
    temporal = next(lane for lane in found["trace"]["lanes"] if lane["name"] == "temporal")
    assert any("春季故障" in text for text in texts), texts
    assert temporal["count"] >= 1


def test_graph_statement_hits_prefer_query_overlap():
    from rogmem.search_lanes import _statement_hits

    class _Row(dict):
        def __getitem__(self, key):
            return dict.__getitem__(self, key)

    class FakeCon:
        def execute(self, sql, params=()):
            rows = [
                _Row(
                    {
                        "id": "old",
                        "field": "概述",
                        "text": "昨日闲聊天气",
                        "source_id": "s1",
                        "crystal": "灯塔",
                    }
                ),
                _Row(
                    {
                        "id": "hit",
                        "field": "概述",
                        "text": "灯塔计划雾季断电",
                        "source_id": "s2",
                        "crystal": "灯塔",
                    }
                ),
            ]

            class Result:
                def fetchall(self_inner):
                    return rows

            return Result()

    hits = _statement_hits(FakeCon(), "proj", "雾季断电", limit=1)
    assert hits and hits[0][0] == "hit"


def test_rrf_raw_lanes_use_explicit_names():
    from rogmem.retrieve import DEFAULT_RAW_LANE_NAMES, rrf_fuse_scored

    scored = rrf_fuse_scored(
        [[("c1", {"text": "a"})], [("c1", {"text": "a"})]],
        lane_names=DEFAULT_RAW_LANE_NAMES,
    )
    assert scored[0][3] == {"chunks": 1, "vectors": 1}
