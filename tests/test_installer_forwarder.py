"""18780 门口转发：响应一旦开始写出，不得再重放第二个入口。

旧行为：宿主钩子短超时在响应写到一半时断开，_pipe 把这个异常当成
「这一跳不可用」并试下一个入口，把第二份响应追加到半截字节流，
客户端收到 IncompleteRead / UnicodeDecodeError。
"""
from __future__ import annotations

import json
import threading
import time

from installer import rogmem_installer as inst
from installer.rogmem_installer import _Proxy


class _Upstream:
    """连上、先给响应头、再给一段正文、然后 EOF；silent 表示连上却不出声。"""

    def __init__(self, silent: bool = False):
        self.n = 0
        self.silent = silent

    def settimeout(self, timeout):
        pass

    def sendall(self, data):
        pass

    def recv(self, size):
        if self.silent:
            return b""
        self.n += 1
        if self.n == 1:
            return b"HTTP/1.1 200 OK\r\nContent-Length: 200\r\n\r\n" + b"x" * 40
        if self.n == 2:
            return b"y" * 50
        return b""

    def close(self):
        pass


class _DroppingWfile:
    """客户端在第二次写入时断开。"""

    def __init__(self):
        self.n = 0

    def write(self, data):
        self.n += 1
        if self.n >= 2:
            raise ConnectionAbortedError("client dropped mid-stream")

    def flush(self):
        pass


class _RecordingWfile:
    def __init__(self):
        self.chunks: list[bytes] = []

    def write(self, data):
        self.chunks.append(data)

    def flush(self):
        pass


def _run(command: str, upstreams: list[_Upstream], wfile):
    proxy = _Proxy.__new__(_Proxy)  # 不初始化真实 socket
    proxy.command = command
    proxy.wfile = wfile
    proxy.close_connection = False
    dials: list[str] = []
    fails: list = []
    it = iter(upstreams)

    def fake_dial(origin, target):
        dials.append(origin)
        return next(it), "127.0.0.1:10000"

    proxy._places = lambda: iter([
        ("http://127.0.0.1:10000", 0, False),
        ("http://127.0.0.1:10007", 0, False),
    ])
    proxy._dial = fake_dial
    proxy._request_bytes = lambda body, headers, host: b"POST /mcp HTTP/1.1\r\n\r\n"
    proxy._forget_cache = lambda origin: None
    proxy._another_binding = lambda: ""
    proxy._fail = lambda status, exc: fails.append(status)
    proxy._pipe(None, {})
    return len(dials), fails, proxy.close_connection


def test_committed_response_is_never_replayed_to_another_hop():
    """不可重放的 tools/call 写一半断连：只准用第一跳，且不写错误页。"""
    hops, fails, closed = _run("POST", [_Upstream(), _Upstream()], _DroppingWfile())
    assert hops == 1, "响应字节已写出后不应再尝试下一个入口"
    assert fails == [], "不得往已提交的响应流写错误页"
    assert closed is True, "应关闭连接，由宿主重试"


def test_replayable_get_still_falls_through_to_the_next_entrance():
    """可重放的 GET 遇到静默 hop 仍能换入口——修复不能误伤入口切换。"""
    wfile = _RecordingWfile()
    hops, fails, _ = _run("GET", [_Upstream(silent=True), _Upstream()], wfile)
    assert hops == 2, "GET 应仍能回退到下一个入口"
    assert fails == []
    assert b"".join(wfile.chunks).startswith(b"HTTP/1.1 200 OK")


# --- high-level fix: the door owns the slow answer, the hook owns the deadline ---

_CORE_BODY = b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"core","arguments":{}}}'
_WRITE_BODY = b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"submit_turn","arguments":{}}}'


class _FullUpstream:
    """A complete answer delivered in two chunks, the way a large hub packet arrives."""

    def __init__(self, payload: bytes = b"z" * 200):
        self.raw = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(payload) + payload
        self.n = 0

    def settimeout(self, timeout):
        pass

    def sendall(self, data):
        pass

    def recv(self, size):
        self.n += 1
        if self.n == 1:
            return self.raw[:100]
        if self.n == 2:
            return self.raw[100:]
        return b""

    def close(self):
        pass


class _DeadClient:
    """The hook's two-second deadline already fired."""

    def write(self, data):
        raise ConnectionAbortedError("client gone")

    def flush(self):
        pass


def _core_proxy(wfile, upstreams, places=2):
    proxy = _Proxy.__new__(_Proxy)
    proxy.command = "POST"
    proxy.wfile = wfile
    proxy.close_connection = False
    dials: list[str] = []
    it = iter(upstreams)

    def fake_dial(origin, target):
        dials.append(origin)
        return next(it), "127.0.0.1:10000"

    proxy._dial = fake_dial
    proxy._places = lambda: iter(
        [("http://127.0.0.1:10000", 0, False), ("http://127.0.0.1:10007", 0, False)][:places]
    )
    proxy._request_bytes = lambda body, headers, host: b"POST /mcp HTTP/1.1\r\n\r\n"
    proxy._forget_cache = lambda origin: None
    proxy._another_binding = lambda: ""
    fails: list[int] = []
    proxy._fail = lambda status, exc: fails.append(status)
    return proxy, dials, fails


def _headers(device: str = "dev-1") -> dict[str, str]:
    return {"X-Rogmem-Device": device}


def test_response_complete_requires_the_declared_length():
    assert inst._response_complete(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhello") is True
    assert inst._response_complete(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhel") is False


def test_incomplete_answer_is_never_committed_to_the_client():
    """第一跳只给 90/200 字节就 EOF：幂等读可换入口，客户端只准收到完整包。"""
    inst._reset_core_memory()
    wfile = _RecordingWfile()
    proxy, dials, fails = _core_proxy(wfile, [_Upstream(), _FullUpstream()])
    proxy._pipe(_CORE_BODY, _headers())
    assert fails == [], "幂等读应能回退到下一个入口，不该报错页"
    assert len(dials) == 2, "半截的第一跳应触发第二跳"
    assert b"".join(wfile.chunks) == _FullUpstream().raw, "客户端收到的是完整响应，不是半截"


def test_core_cache_serves_the_next_opening_without_touching_the_hub():
    """第二次开场直接命中门口缓存，2 秒预算内必达。"""
    inst._reset_core_memory()
    first = _RecordingWfile()
    proxy, dials, _ = _core_proxy(first, [_FullUpstream()])
    proxy._pipe(_CORE_BODY, _headers())
    assert len(dials) == 1
    second = _RecordingWfile()
    proxy2, dials2, fails2 = _core_proxy(second, [])
    proxy2._pipe(_CORE_BODY, _headers())
    assert dials2 == [], "缓存命中不得再拨通中枢"
    assert fails2 == []
    assert b"".join(second.chunks) == b"".join(first.chunks)


def test_client_drop_still_leaves_a_full_answer_for_the_retry():
    """客户端断了也要把完整包留住，hook 的那一次快速重试才能命中。"""
    inst._reset_core_memory()
    proxy, _, _ = _core_proxy(_DeadClient(), [_FullUpstream()])
    proxy._pipe(_CORE_BODY, _headers("dev-drop"))
    assert proxy.close_connection is True
    retry = _RecordingWfile()
    proxy2, dials2, _ = _core_proxy(retry, [])
    proxy2._pipe(_CORE_BODY, _headers("dev-drop"))
    assert dials2 == [], "重试应命中门口留下的完整包"
    assert b"".join(retry.chunks) == _FullUpstream().raw


def test_cache_is_keyed_by_device_and_request():
    inst._reset_core_memory()
    proxy, _, _ = _core_proxy(_RecordingWfile(), [_FullUpstream()])
    proxy._pipe(_CORE_BODY, _headers("dev-a"))
    proxy2, dials2, _ = _core_proxy(_RecordingWfile(), [_FullUpstream()])
    proxy2._pipe(_CORE_BODY, _headers("dev-b"))
    assert len(dials2) == 1, "不同设备的开场包不能互相串用"


def test_write_tool_is_still_never_replayed():
    """非幂等的写请求仍走原来的保护：已提交的响应不许换 hop。"""
    inst._reset_core_memory()
    proxy, dials, fails = _core_proxy(_DroppingWfile(), [_Upstream(), _Upstream()])
    proxy._pipe(_WRITE_BODY, _headers())
    assert len(dials) == 1, "submit_turn 不得重放到第二个入口"
    assert fails == [], "不得往已提交的流写错误页"


class _ResetAfterFullUpstream(_FullUpstream):
    """完整字节给完，最后一次 recv 抛 RST——隧道常见的尾巴。"""

    def recv(self, size):
        self.n += 1
        if self.n == 1:
            return self.raw[:100]
        if self.n == 2:
            return self.raw[100:]
        raise ConnectionResetError("RST after the last byte")


class _EofUpstream:
    """没有 Content-Length 时，EOF 才是边界。"""

    def __init__(self):
        self.raw = b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + b"q" * 50
        self.n = 0

    def settimeout(self, timeout):
        pass

    def sendall(self, data):
        pass

    def recv(self, size):
        self.n += 1
        if self.n == 1:
            return self.raw[:30]
        if self.n == 2:
            return self.raw[30:]
        return b""

    def close(self):
        pass


def test_rst_after_the_last_byte_is_not_a_failure():
    """hub 按 Content-Length 界定响应：收够就停，不等会抛异常的 EOF。"""
    inst._reset_core_memory()
    wfile = _RecordingWfile()
    proxy, dials, fails = _core_proxy(wfile, [_ResetAfterFullUpstream()])
    proxy._pipe(_CORE_BODY, _headers())
    assert fails == [], "收齐后的 RST 不该变成 502"
    assert len(dials) == 1, "完整响应不该触发第二个入口"
    assert b"".join(wfile.chunks) == _FullUpstream().raw


def test_eof_delimited_answer_still_reads_to_the_end():
    """无 Content-Length 的响应仍以 EOF 为界，修复不能误伤。"""
    inst._reset_core_memory()
    upstream = _EofUpstream()
    wfile = _RecordingWfile()
    proxy, dials, fails = _core_proxy(wfile, [upstream])
    proxy._pipe(_CORE_BODY, _headers())
    assert fails == []
    assert len(dials) == 1
    assert b"".join(wfile.chunks) == upstream.raw


def _core_body(project: str = "", before: str = "") -> bytes:
    arguments: dict[str, str] = {}
    if project:
        arguments["project"] = project
    if before:
        arguments["before"] = before
    return json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "core", "arguments": arguments}},
        ensure_ascii=False,
    ).encode()


def _age_cached(key: str) -> None:
    with inst._core_cache_lock:
        raw = inst._core_cache[key][1]
        inst._core_cache[key] = (time.monotonic() - inst._CORE_CACHE_TTL - 5, raw)


class _BoomUpstream:
    def settimeout(self, timeout):
        pass

    def sendall(self, data):
        pass

    def recv(self, size):
        raise TimeoutError("timed out")

    def close(self):
        pass


class _HoldUpstream(_FullUpstream):
    """First byte waits, so a second caller can arrive while the fetch is in flight."""

    def __init__(self, started: threading.Event, release: threading.Event):
        super().__init__()
        self.started = started
        self.release = release
        self.held = False

    def recv(self, size):
        if not self.held:
            self.held = True
            self.started.set()
            assert self.release.wait(3)
        return super().recv(size)


def test_opening_with_a_project_does_not_reuse_the_empty_packet():
    """钩子带仓库地址来取开场包。空参数的那一份不能冒充它。"""
    inst._reset_core_memory()
    first, _, _ = _core_proxy(_RecordingWfile(), [_FullUpstream(b"a" * 200)])
    first._pipe(_core_body(), _headers())
    second, dials, fails = _core_proxy(_RecordingWfile(), [_FullUpstream(b"b" * 200)])
    second._pipe(_core_body("https://github.com/roglabcn/rogmem-dev.git"), _headers())
    assert fails == []
    assert len(dials) == 1


def test_continuation_is_not_the_opening_packet():
    """before 是另一页。门口不得把开场包交给续读。"""
    inst._reset_core_memory()
    opening = _FullUpstream(b"o" * 200)
    first, _, _ = _core_proxy(_RecordingWfile(), [opening])
    first._pipe(_core_body("https://example.com/mem.git"), _headers())
    later = _FullUpstream(b"n" * 200)
    wfile = _RecordingWfile()
    proxy, dials, fails = _core_proxy(wfile, [later])
    proxy._pipe(_core_body("https://example.com/mem.git", before="2020-01-01T00:00:00+00:00"), _headers())
    assert fails == []
    assert len(dials) == 1
    assert b"".join(wfile.chunks) == later.raw


def test_plugin_header_does_not_split_the_opening_cache():
    """旧钩子不带插件头，新钩子带。两份请求要命中同一份开场包。"""
    inst._reset_core_memory()
    body = _core_body("https://example.com/mem.git")
    first, _, _ = _core_proxy(_RecordingWfile(), [_FullUpstream()])
    first._pipe(body, _headers())
    wfile = _RecordingWfile()
    proxy, dials, fails = _core_proxy(wfile, [])
    proxy._pipe(body, {**_headers(), "X-Rogmem-Plugin": "2.old"})
    assert dials == []
    assert fails == []
    assert b"".join(wfile.chunks) == _FullUpstream().raw


def test_stale_opening_is_served_without_waiting_for_the_hub():
    """钩子不重试。过期的完整包必须在这一次调用里交出去，刷新留在后台。"""
    inst._reset_core_memory()
    inst._refresh_async = False
    try:
        upstream = _FullUpstream(b"s" * 200)
        filled, _, _ = _core_proxy(_RecordingWfile(), [upstream])
        filled._pipe(_CORE_BODY, _headers("dev-stale"))
        key = filled._core_key(_CORE_BODY, _headers("dev-stale"))
        _age_cached(key)
        wfile = _RecordingWfile()
        proxy, dials, fails = _core_proxy(wfile, [_BoomUpstream()], places=1)
        inst._refresh_deferred.clear()
        proxy._pipe(_CORE_BODY, _headers("dev-stale"))
        assert dials == [], "交过期包时不得拨中枢"
        assert fails == []
        assert b"".join(wfile.chunks) == upstream.raw
        assert len(inst._refresh_deferred) == 1
        inst._refresh_deferred[0]()
        assert inst._core_lookup(key, fresh_only=False) == upstream.raw
    finally:
        inst._refresh_async = True
        inst._reset_core_memory()


def test_cached_opening_answers_with_the_callers_rpc_id():
    """预热用 id 1。宿主这次用别的 id。交缓存时必须改成这次的，否则宿主会一直等。"""
    inst._reset_core_memory()
    packet = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"content": [{"type": "text", "text": "正文里的 id 1 不能被改掉"}]},
        },
        ensure_ascii=False,
    ).encode()
    first, _, _ = _core_proxy(_RecordingWfile(), [_FullUpstream(packet)])
    first._pipe(_core_body(), _headers("dev-rpc"))
    caller = json.dumps(
        {"jsonrpc": "2.0", "id": 42, "method": "tools/call", "params": {"name": "core", "arguments": {}}},
        ensure_ascii=False,
    ).encode()
    wfile = _RecordingWfile()
    proxy, dials, fails = _core_proxy(wfile, [])
    proxy._pipe(caller, _headers("dev-rpc"))
    assert dials == [], "已经有开场包，不得再打中枢"
    assert fails == []
    raw = b"".join(wfile.chunks)
    head, _, body = raw.partition(b"\r\n\r\n")
    assert int(head.split(b"Content-Length: ", 1)[1].split(b"\r\n", 1)[0]) == len(body)
    obj = json.loads(body)
    assert obj["id"] == 42
    assert obj["result"]["content"][0]["text"] == "正文里的 id 1 不能被改掉"


def test_matching_rpc_id_keeps_the_cached_bytes():
    packet = b'{"jsonrpc":"2.0","id":1,"result":{"ok":true}}'
    raw = _FullUpstream(packet).raw
    assert inst._retarget_response(raw, 1) == raw


def test_sse_cache_stamps_only_the_envelope_id():
    payload = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "result": {"text": "id 1 stays in text"}},
        ensure_ascii=False,
    )
    sse = f"event: message\r\ndata: {payload}\r\n\r\n".encode()
    raw = b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(sse)).encode() + b"\r\n\r\n" + sse
    out = inst._retarget_response(raw, 7)
    head, _, body = out.partition(b"\r\n\r\n")
    assert int(head.split(b"Content-Length: ", 1)[1]) == len(body)
    data = next(line[5:].strip() for line in body.decode().splitlines() if line.startswith("data:"))
    obj = json.loads(data)
    assert obj["id"] == 7
    assert obj["result"]["text"] == "id 1 stays in text"
    assert b"event: message" in body


def test_error_answer_is_not_kept_for_the_next_opening():
    """中枢的超时页不能占住缓存，否则钩子会一直拿到同一份失败。"""
    inst._reset_core_memory()
    payload = b'{"jsonrpc":"2.0","id":1,"error":{"message":"core timed out"}}'
    first, dials1, _ = _core_proxy(_RecordingWfile(), [_FullUpstream(payload)])
    first._pipe(_CORE_BODY, _headers("dev-err"))
    assert len(dials1) == 1
    assert inst._core_cache == {}
    second, dials2, _ = _core_proxy(_RecordingWfile(), [_FullUpstream(b"z" * 200)])
    second._pipe(_CORE_BODY, _headers("dev-err"))
    assert len(dials2) == 1


def test_concurrent_openings_share_one_fetch():
    """同一份开场包只去中枢一次。后到的调用等这一次，不再各打一遍。"""
    inst._reset_core_memory()
    started = threading.Event()
    release = threading.Event()
    first_out = _RecordingWfile()
    second_out = _RecordingWfile()
    proxy1, dials, fails1 = _core_proxy(first_out, [_HoldUpstream(started, release)])
    proxy2, _, fails2 = _core_proxy(second_out, [_FullUpstream(b"q" * 200)])
    dials2: list[str] = []

    def fail_dial(origin, target):
        dials2.append(origin)
        raise AssertionError("second opening dialed the hub")

    proxy2._dial = fail_dial
    worker1 = threading.Thread(target=lambda: proxy1._pipe(_CORE_BODY, _headers("dev-sf")))
    worker2 = threading.Thread(target=lambda: proxy2._pipe(_CORE_BODY, _headers("dev-sf")))
    worker1.start()
    assert started.wait(2)
    worker2.start()
    worker2.join(0.3)
    assert worker2.is_alive()
    assert dials2 == []
    release.set()
    worker1.join(3)
    worker2.join(3)
    assert not worker1.is_alive() and not worker2.is_alive()
    assert fails1 == [] and fails2 == []
    assert len(dials) == 1
    assert b"".join(second_out.chunks) == b"".join(first_out.chunks) == _FullUpstream().raw


def test_recorded_projects_are_what_the_door_warms():
    """预热要覆盖钩子写下来的仓库，而不是只打一份空参数。"""
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        marks = home / ".rogmem" / "hook-core"
        marks.mkdir(parents=True)
        (marks / "Cursor-a.project").write_text("https://github.com/roglabcn/rogmem-dev.git\n", encoding="utf-8")
        (marks / "Cursor-b.project").write_text("not a remote\n", encoding="utf-8")
        projects = inst._known_opening_projects(home)
    assert projects[0] == ""
    assert "https://github.com/roglabcn/rogmem-dev.git" in projects
    assert "not a remote" not in projects


def test_disk_copy_answers_the_opening_after_the_door_restarts(tmp_path):
    """进程重启后，上一份完整开场包仍然能在钩子的这一次调用里交出去。"""
    inst._reset_core_memory()
    inst._refresh_async = False
    try:
        upstream = _FullUpstream(b"d" * 200)
        body = _core_body("https://github.com/roglabcn/rogmem-dev.git")
        headers = _headers("dev-disk")
        probe, _, _ = _core_proxy(_RecordingWfile(), [upstream])
        key = probe._core_key(body, headers)
        inst._core_store(key, upstream.raw, tmp_path)
        inst._reset_core_memory()
        inst._load_core_disk(tmp_path)
        assert inst._core_cached(key) is None
        wfile = _RecordingWfile()
        proxy, dials, fails = _core_proxy(wfile, [])
        inst._refresh_deferred.clear()
        proxy._pipe(body, headers)
        assert dials == []
        assert fails == []
        assert b"".join(wfile.chunks) == upstream.raw
    finally:
        inst._refresh_async = True
        inst._reset_core_memory()


def test_a_bad_budget_does_not_drop_the_project():
    """预算读不出来时，不能改去交另一份开场包。"""
    inst._reset_core_memory()
    empty = _FullUpstream(b"e" * 200)
    first, _, _ = _core_proxy(_RecordingWfile(), [empty])
    first._pipe(_core_body(), _headers("dev-budget"))
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "core",
                "arguments": {"project": "https://example.com/mem.git", "budget": "nope"},
            },
        },
        ensure_ascii=False,
    ).encode()
    wfile = _RecordingWfile()
    proxy, dials, fails = _core_proxy(wfile, [_FullUpstream(b"p" * 200)])
    proxy._pipe(body, _headers("dev-budget"))
    assert fails == []
    assert len(dials) == 1
    assert b"".join(wfile.chunks) != empty.raw


def test_ancient_disk_copy_is_not_served_as_an_opening(tmp_path):
    """超过钩子自己的保留期，磁盘上的旧包不再当作这次开场。"""
    import os

    inst._reset_core_memory()
    upstream = _FullUpstream(b"o" * 200)
    body = _core_body("https://example.com/mem.git")
    headers = _headers("dev-old")
    probe, _, _ = _core_proxy(_RecordingWfile(), [upstream])
    key = probe._core_key(body, headers)
    inst._core_store(key, upstream.raw, tmp_path)
    root = tmp_path / ".rogmem" / "door-cache"
    ancient = time.time() - 8 * 24 * 3600
    for path in root.glob("*.bin"):
        os.utime(path, (ancient, ancient))
    inst._reset_core_memory()
    inst._load_core_disk(tmp_path)
    assert inst._core_lookup(key, fresh_only=False) is None


def test_concurrent_disk_writes_keep_one_whole_packet(tmp_path):
    """两路同时落盘不能共用一个临时文件，读回来的必须是其中一整份。"""
    inst._reset_core_memory()
    raw_a = _FullUpstream(b"a" * 200).raw
    raw_b = _FullUpstream(b"b" * 200).raw
    key = "dev-race\ncore\nhttps://example.com/mem.git\n0\n"
    barrier = threading.Barrier(2)

    def write(raw: bytes) -> None:
        barrier.wait(2)
        inst._write_core_disk(tmp_path, key, raw)

    workers = [threading.Thread(target=write, args=(raw,)) for raw in (raw_a, raw_b)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(3)
    inst._load_core_disk(tmp_path)
    assert inst._core_lookup(key, fresh_only=False) in (raw_a, raw_b)
