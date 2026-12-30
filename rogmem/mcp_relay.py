"""Single-process HTTPS rendezvous. This file runs alone on the trusted relay.

No upstream URL, HTTP forwarding, persistence or dependency on the hub.
Each signed poll offers one slot; an assigned call is never put back.
"""

import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from dataclasses import dataclass

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from starlette.applications import Starlette
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

MAX_REQUEST = 256 * 1024
MAX_PACKET = 2 * 1024 * 1024
POLL_SECONDS = 5
CALL_SECONDS = 25
TOOLS = frozenset({
    "guide", "core", "search", "read_section", "read_chain", "read_source",
    "read_revisions", "submit_turn", "submit_draft",
})
_SIGNING_CONTEXT = b"rogmem-relay-v1 POST /mcp\n"
_NO_STORE = {"Cache-Control": "no-store"}


def allowed(rpc):
    if not isinstance(rpc, dict) or rpc.get("jsonrpc") != "2.0":
        return False
    method = rpc.get("method")
    if method == "notifications/initialized":
        return "id" not in rpc
    if type(rpc.get("id")) not in (str, int):
        return False
    if method == "tools/call":
        params = rpc.get("params")
        return (isinstance(params, dict) and isinstance(params.get("name"), str)
                and params["name"] in TOOLS and isinstance(params.get("arguments", {}), dict))
    return method in ("initialize", "ping", "tools/list")


def signed(key, payload, *, now=None):
    body = json.dumps(dict(payload, ts=int(time.time()) if now is None else now,
                           nonce=secrets.token_hex(16)), separators=(",", ":"), ensure_ascii=False).encode()
    signature = key.sign(_SIGNING_CONTEXT + body).hex()
    return {"content": body, "headers": {"Authorization": "RogmemHub " + signature,
                                         "Content-Type": "application/json"}}


@dataclass
class Call:
    client: Request
    deadline: float
    answer: asyncio.Future
    claimed: bool = False


class Relay:
    def __init__(self, public):
        self.public = public
        self.seen = {}
        self.slots = {}
        self.calls = {}
        self.keys = {}

    async def handle(self, request: Request):
        if request.scope["raw_path"] != b"/mcp" or request.scope["query_string"]:
            return Response(status_code=404)
        if request.scope["scheme"] != "https" or "origin" in request.headers:
            return Response(status_code=403)
        headers = request.headers
        if len(headers.getlist("authorization")) != 1:
            return Response(status_code=401)
        auth = headers["authorization"]
        hub = auth.startswith("RogmemHub ")
        if hub and not re.fullmatch(r"RogmemHub [0-9a-f]{128}", auth):
            return Response(status_code=401)
        device = headers.get("x-rogmem-device", "")
        if not hub:
            digest = hashlib.sha256(auth[7:].encode()).hexdigest()
            if (not re.fullmatch(r"Bearer rm_remote_[0-9a-f]{64}", auth)
                    or len(headers.getlist("x-rogmem-device")) != 1
                    or not hmac.compare_digest(self.keys.get(device, ""), digest)):
                return Response(status_code=401)
        if headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            return Response(status_code=415)
        body = bytearray()
        try:
            async with asyncio.timeout(8):
                async for chunk in request.stream():
                    if len(body) + len(chunk) > (MAX_PACKET if hub else MAX_REQUEST):
                        return Response(status_code=413)
                    body.extend(chunk)
            if hub:
                self.public.verify(bytes.fromhex(auth[10:]), _SIGNING_CONTEXT + body)
                return await self.exchange(json.loads(body))
            rpc = json.loads(body)
            if not allowed(rpc):
                return Response(status_code=403)
            return await self.dispatch(request, auth, device, rpc)
        except InvalidSignature:
            return Response(status_code=401)
        except (ClientDisconnect, TimeoutError):
            return Response(status_code=408)
        except (ValueError, TypeError, KeyError, RecursionError):
            return Response(status_code=400)

    async def exchange(self, packet):
        now = time.time()
        self.seen = {k: v for k, v in self.seen.items() if v >= now}
        nonce = packet["nonce"]
        if abs(now - packet["ts"]) > 30 or nonce in self.seen or len(self.seen) >= 8192:
            return Response(status_code=401)
        self.seen[nonce] = now + 61
        if "keys" in packet:
            if len(self.slots) + len(self.calls) >= 8:
                return Response(status_code=429)
            self.keys = packet["keys"]
            slot = asyncio.get_running_loop().create_future()
            self.slots[nonce] = slot
            try:
                job = await asyncio.wait_for(slot, POLL_SECONDS)
                return JSONResponse(job, headers=_NO_STORE)
            except TimeoutError:
                return Response(status_code=204)
            finally:
                self.slots.pop(nonce, None)

        call = self.calls.get(packet.get("claim") or packet.get("reply"))
        if not call or call.answer.done() or call.deadline <= time.monotonic():
            return Response(status_code=409)
        if "claim" in packet:
            if call.claimed:
                return Response(status_code=409)
            call.claimed = True
            if await call.client.is_disconnected():
                if not call.answer.done():
                    call.answer.set_result(Response(status_code=409))
                return Response(status_code=409)
        elif call.claimed:
            status = packet["status"]
            if status == 200:
                response = JSONResponse(packet["result"], headers=_NO_STORE)
            else:
                response = Response(status_code=status if status in (202, 400, 401, 403, 413, 504) else 502)
            call.answer.set_result(response)
        else:
            return Response(status_code=409)
        return Response(status_code=204)

    async def dispatch(self, request, auth, device, rpc):
        while self.slots:
            nonce, slot = self.slots.popitem()
            if slot.done():
                continue
            answer = asyncio.get_running_loop().create_future()
            self.calls[nonce] = Call(request, time.monotonic() + CALL_SECONDS, answer)
            slot.set_result({"id": nonce, "auth": auth, "device": device, "rpc": rpc,
                             "expires": time.time() + CALL_SECONDS})
            try:
                return await asyncio.wait_for(answer, CALL_SECONDS)
            except TimeoutError:
                return Response(status_code=504)
            finally:
                self.calls.pop(nonce, None)
        return Response(status_code=503)


def create_app():
    public = Ed25519PublicKey.from_public_bytes(bytes.fromhex(os.environ["ROGMEM_HUB_PUBLIC_KEY"]))
    app = Starlette(routes=[Route("/mcp", Relay(public).handle, methods=["POST"])])
    app.router.redirect_slashes = False
    return app
