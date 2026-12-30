"""Hub side of the optional MCP rendezvous. No inbound relay endpoints."""

import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
import re
import secrets
import time

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from rogmem import crypto, engine, mcp_relay as relay, webhook_policy
from rogmem.version import release_channel


def available(agent_id=None):
    if release_channel() not in ("DEV", "PUB") or not engine.user_password_set():
        return False
    if not agent_id:
        return True
    config = _config()
    return bool(config and agent_id.startswith(_prefix(config)))


def _config():
    return json.loads(engine.get_setting("remote_mcp") or "{}")


def _prefix(config):
    return "remote-" + config["public"][:24] + "-"


def _plan(url):
    if not re.fullmatch(r"https://[A-Za-z0-9.:\[\]-]+/mcp", url):
        raise ValueError("请填写公网 HTTPS 地址，路径只能是 /mcp")
    plan, error = webhook_policy._plan(url)
    if error or not plan:
        raise ValueError("请输入可解析的公网域名或公网地址")
    return plan


def manage(data):
    action = data.get("action")
    if action == "pair":
        url = str(data.get("url", ""))
        _plan(url)  # Never hold the writer lock over DNS.
    with engine.LOCK:
        config = _config()
        extra = {}
        if action == "pair":
            if config.get("enabled"):
                raise ValueError("先停用原来的连接")
            if config:
                # Re-pairing retires credentials; toggling off and back on does not.
                engine.db().execute(
                    "UPDATE agents SET status='停用',key_hash=NULL WHERE id GLOB ?",
                    (_prefix(config) + "*",),
                )
            key = Ed25519PrivateKey.generate()
            config = {"url": url, "enabled": True, "public": key.public_key().public_bytes_raw().hex(),
                      "secret": engine._seal_secret(key.private_bytes_raw().hex())}
        elif action in ("enable", "disable") and config:
            config["enabled"] = action == "enable"
            # A poll from before a stop cannot become valid on a quick restart.
            config["generation"] = secrets.token_hex(16)
        elif action == "issue" and config.get("enabled"):
            label = str(data.get("label") or "").strip()
            digest = str(data.get("digest") or "")
            if not 1 <= len(label) <= 64 or not re.fullmatch("[0-9a-f]{64}", digest):
                raise ValueError("请填写客户端名称并提供有效摘要")
            con = engine.db()
            if con.execute("SELECT 1 FROM agents WHERE key_hash=?", (digest,)).fetchone():
                raise ValueError("每个客户端需要独立密钥")
            if error := engine.remote_capacity_error():
                raise ValueError(error)
            aid = _prefix(config) + secrets.token_hex(8)
            device = "remote-" + secrets.token_hex(16)
            now = engine.utcnow()
            con.execute(
                """INSERT INTO agents(id,device_id,device_name,program,display_name,status,pubkey,
                                      key_hash,created_at,connected_at)
                   VALUES(?,?,?,'远程 MCP',?,'启用',?,?,?,?)""",
                (aid, device, label, label + " · 远程 MCP", secrets.token_urlsafe(24), digest, now, now),
            )
            extra = {"id": aid, "device": device}
        elif action != "status":
            raise ValueError("需要先配对并启用连接")
        if action != "status":
            engine.set_setting("remote_mcp", json.dumps(config))
            engine.db().commit()
        return {"enabled": bool(config.get("enabled")), "url": config.get("url", ""),
                "public": config.get("public", ""), **extra}


def _keys(config):
    return dict(engine.db().execute(
        "SELECT device_id, key_hash FROM agents WHERE id GLOB ? AND status='启用'",
        (_prefix(config) + "*",),
    ))


def _active():
    config = _config() if available() else {}
    return config if config.get("enabled") else None


def _authorized(config, job):
    if config != _active() or not re.fullmatch(r"Bearer rm_remote_[0-9a-f]{64}", job["auth"]):
        return False
    return _keys(config).get(job["device"]) == hashlib.sha256(job["auth"][7:].encode()).hexdigest()


def _exchange(config, message):
    """One pinned TLS POST. No proxy, redirect, retry or unbounded read."""
    plan = _plan(config["url"])
    key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(engine._open_secret(config["secret"])))
    packet = relay.signed(key, message)
    if len(packet["content"]) > relay.MAX_PACKET:
        packet = relay.signed(key, {"reply": message["reply"], "status": 413})
    host = plan["host"]
    authority = f"[{host}]" if ":" in host else host
    packet["headers"]["Host"] = authority if plan["port"] == 443 else f"{authority}:{plan['port']}"
    conn = webhook_policy._PinnedHTTPS(plan["ip"], plan["port"], host, relay.POLL_SECONDS + 5)
    try:
        conn.request("POST", "/mcp", body=packet["content"], headers=packet["headers"])
        response = conn.getresponse()
        if response.status == 204:
            return None
        if response.status != 200 or "keys" not in message:
            raise ValueError("relay refused")
        body = response.read(relay.MAX_PACKET + 1)
        if len(body) > relay.MAX_PACKET:
            raise ValueError("oversize")
        job = json.loads(body)
        if job["id"] != json.loads(packet["content"])["nonce"]:
            raise ValueError("stale poll")
        return job
    finally:
        conn.close()


def _scoped_id(*parts: str) -> str:
    """Hash the full tuple, not a delimiter join or a truncated client ID."""
    encoded = json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode()
    return "remote-" + crypto.b64encode(hashlib.sha256(encoded).digest()).rstrip("=")


async def _invoke(app, config, job):
    """Revalidate on the hub; only ever enter its fixed MCP handler."""
    from rogmem.app import BearerGate

    if not await asyncio.to_thread(_authorized, config, job):
        return 401, None
    rpc, auth, device = job["rpc"], job["auth"], job["device"]
    if not relay.allowed(rpc) or len(json.dumps(rpc, ensure_ascii=False, separators=(",", ":")).encode()) > relay.MAX_REQUEST:
        return 403, None
    remaining = min(relay.CALL_SECONDS, job["expires"] - time.time())
    if remaining <= 0:
        return 504, None
    if rpc.get("method") == "tools/call" and rpc["params"]["name"] == "submit_turn":
        # Ingest deduplicates within a session but pairs by turn_id alone.
        params = rpc["params"]
        args = params.get("arguments", {})
        session, turn = args.get("session_id"), args.get("turn_id")
        if not all(isinstance(value, str) and value.strip() for value in (session, turn)):
            return 400, None
        scoped = dict(args, session_id=_scoped_id(device, session), turn_id=_scoped_id(device, session, turn))
        rpc = dict(rpc, params=dict(params, arguments=scoped))
    transport = httpx.ASGITransport(app=BearerGate(app, remote_prefix=_prefix(config)), client=("", 0))
    headers = {"Authorization": auth, "X-Rogmem-Device": device, "Accept": "application/json, text/event-stream"}
    async with asyncio.timeout(remaining), httpx.AsyncClient(transport=transport) as client:
        response = await client.post("http://localhost/mcp", headers=headers, json=rpc)
    if response.status_code != 200:
        return response.status_code, None
    if len(response.content) > relay.MAX_PACKET:
        return 413, None
    result = response.json()
    if rpc["method"] == "tools/list" and "result" in result:
        tools = result["result"]["tools"]
        result["result"]["tools"] = [tool for tool in tools if tool["name"] in relay.TOOLS]
    return 200, result


async def _worker(app):
    pause = 1
    while True:
        try:
            config = await asyncio.to_thread(_active)
            if not config:
                await asyncio.sleep(3)
                continue
            keys = await asyncio.to_thread(_keys, config)
            job = await asyncio.to_thread(_exchange, config, {"keys": keys})
            pause = 1
            if not job:
                continue
            # Verify that the client is still waiting before touching memory.
            # A new poll always has a fresh nonce, even after an ambiguous write.
            await asyncio.to_thread(_exchange, config, {"claim": job["id"]})
            try:
                status, result = await _invoke(app, config, job)
            except Exception:
                status, result = 502, None
            if not await asyncio.to_thread(_authorized, config, job):
                status, result = 401, None
            await asyncio.to_thread(_exchange, config, {"reply": job["id"], "status": status, "result": result})
        except Exception as exc:
            # Never print URLs, credentials, bodies or exception messages.
            print("ROGMEM_RELAY " + type(exc).__name__, flush=True)
            await asyncio.sleep(pause)
            pause = min(30, pause * 2)


def attach(app):
    """Run within FastMCP's existing lifespan and event loop, not in another service."""
    if release_channel() not in ("DEV", "PUB"):
        return
    original = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application):
        async with original(application) as state:
            tasks = [asyncio.create_task(_worker(app)) for _ in range(2)]
            try:
                yield state
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    app.router.lifespan_context = lifespan
