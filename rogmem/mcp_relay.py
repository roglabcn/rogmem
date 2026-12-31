"""Single-process HTTPS rendezvous. This file runs alone on the trusted relay.

No upstream URL, HTTP forwarding, persistence or dependency on the hub.
Each signed poll offers one slot; an assigned call is never put back.
"""

import asyncio
import base64
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from starlette.applications import Starlette
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

RELAY_PROTOCOL = "2"
RELAY_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()

MAX_REQUEST = 256 * 1024
MAX_ENROLL_REQUEST = 16 * 1024
MAX_PACKET = 2 * 1024 * 1024
POLL_SECONDS = 5
CALL_SECONDS = 25
LANE_GRACE_SECONDS = 0.25

FAST_LANE = "fast"
SLOW_LANE = "slow"
ENROLL_LANE = "enroll"
_ANY_LANE = "any"
LANE_LIMITS = {
    FAST_LANE: 3,
    SLOW_LANE: 2,
    ENROLL_LANE: 1,
}

TOOLS = frozenset({
    "guide", "core", "search", "read_section", "read_chain", "read_source",
    "read_revisions", "submit_turn", "submit_draft",
    "health_metrics", "host_exception_logs", "recall_audit",
})
SLOW_TOOLS = frozenset({"submit_turn", "submit_draft"})
ENROLL_PATHS = frozenset({
    "/enroll/apply",
    "/enroll/claim",
    "/enroll/redeem",
    "/enroll/reclaim",
})
_ENROLL_RAW_PATHS = frozenset(p.encode("ascii") for p in ENROLL_PATHS)

ENROLL_RATE_LIMIT = 5
ENROLL_RATE_WINDOW = 60.0
ENROLL_MAX_INFLIGHT = 4

ENROLL_TICKET_PREFIX = "rg2"
_ENROLL_TICKET_CONTEXT = b"rogmem-enroll-ticket-v2\n"
_SIGNING_CONTEXT = b"rogmem-relay-v1 POST /mcp\n"
_NO_STORE = {"Cache-Control": "no-store"}
_CLIENT_AUTH_RE = re.compile(r"Bearer rm_[A-Za-z0-9_-]{24,128}")


def _hub_headers() -> dict[str, str]:
    return {
        "Cache-Control": "no-store",
        "X-Rogmem-Relay-Protocol": RELAY_PROTOCOL,
        "X-Rogmem-Relay-Sha256": RELAY_SHA256,
    }


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sign_enroll_ticket(private_key, payload: dict) -> str:
    """Sign an admission or self-check probe ticket with the hub Ed25519 private key."""
    body_b64 = _b64(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    signature = _b64(private_key.sign(_ENROLL_TICKET_CONTEXT + body_b64.encode("ascii")))
    return f"{ENROLL_TICKET_PREFIX}.{body_b64}.{signature}"


def verify_enroll_ticket(public_key: Ed25519PublicKey, token: str, *, now: float | None = None) -> dict | None:
    """Verify an Ed25519-signed enrollment/probe ticket offline using only the hub public key."""
    if not isinstance(token, str):
        return None
    parts = token.strip().split(".")
    if len(parts) != 3 or parts[0] != ENROLL_TICKET_PREFIX:
        return None
    body_b64, sig_b64 = parts[1], parts[2]
    if not body_b64 or not sig_b64:
        return None
    try:
        sig = _unb64(sig_b64)
        public_key.verify(sig, _ENROLL_TICKET_CONTEXT + body_b64.encode("ascii"))
        payload = json.loads(_unb64(body_b64).decode("utf-8"))
    except (InvalidSignature, ValueError, TypeError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    now_ts = time.time() if now is None else float(now)
    if "exp" in payload:
        try:
            exp_ts = float(payload["exp"])
        except (TypeError, ValueError):
            return None
        if now_ts >= exp_ts:
            return None
    elif "expires_at" in payload:
        raw_exp = payload.get("expires_at")
        if not isinstance(raw_exp, str) or not raw_exp.strip():
            return None
        try:
            exp_dt = datetime.fromisoformat(raw_exp)
        except ValueError:
            return None
        if exp_dt.tzinfo is None:
            exp_dt = exp_dt.replace(tzinfo=timezone.utc)
        if now_ts >= exp_dt.timestamp():
            return None
    else:
        return None
    return payload


def _matches_key(allowed, digest: str) -> bool:
    if isinstance(allowed, str):
        return hmac.compare_digest(allowed, digest)
    if isinstance(allowed, list):
        matched = False
        for item in allowed:
            if isinstance(item, str) and hmac.compare_digest(item, digest):
                matched = True
        return matched
    return False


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


def classify_mcp_lane(rpc: dict) -> str:
    if rpc.get("method") == "tools/call":
        name = rpc["params"]["name"]
        if name in SLOW_TOOLS or "sync" in name:
            return SLOW_LANE
    return FAST_LANE


def _nonempty_str(value: object, *, max_len: int = 4096) -> bool:
    return isinstance(value, str) and 1 <= len(value.strip()) <= max_len


def _validate_enroll_payload(path: str, payload: object, public: Ed25519PublicKey) -> int | None:
    if not isinstance(payload, dict):
        return 400
    if path == "/enroll/redeem":
        ticket = payload.get("ticket")
        if not isinstance(ticket, str) or not ticket.strip():
            return 403
        verified = verify_enroll_ticket(public, ticket)
        if verified is None:
            return 403
        if verified.get("probe") is True:
            return None
        if not all(_nonempty_str(payload.get(k)) for k in ("grant", "device_id", "program", "pubkey")):
            return 400
        if payload.get("device_name") is not None and not isinstance(payload.get("device_name"), str):
            return 400
        return None
    if path == "/enroll/apply":
        if not all(_nonempty_str(payload.get(k)) for k in ("device_id", "program", "pubkey")):
            return 400
        if payload.get("device_name") is not None and not isinstance(payload.get("device_name"), str):
            return 400
        return None
    if path == "/enroll/claim":
        if not _nonempty_str(payload.get("pubkey")):
            return 400
        return None
    if path == "/enroll/reclaim":
        if not all(_nonempty_str(payload.get(k)) for k in ("pubkey", "device_id", "program")):
            return 400
        return None
    return 404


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
    lane: str = FAST_LANE
    claimed: bool = False


class Relay:
    def __init__(self, public):
        self.public = public
        self.seen = {}
        self.slots: dict[str, dict[str, asyncio.Future]] = {
            FAST_LANE: {},
            SLOW_LANE: {},
            ENROLL_LANE: {},
            _ANY_LANE: {},
        }
        self.calls: dict[str, Call] = {}
        self.keys = {}
        self.enroll_inflight = 0
        self.enroll_waiters: deque[tuple[asyncio.Future, float]] = deque()
        self.lane_waiters: dict[str, deque[tuple[asyncio.Future, float]]] = {
            FAST_LANE: deque(),
            SLOW_LANE: deque(),
        }
        self._lane_seen: set[str] = set()
        self._enroll_rate: dict[str, deque[float]] = {}

    def _client_ip(self, request: Request) -> str:
        peer = request.client.host if request.client and request.client.host else "unknown"
        if os.environ.get("ROGMEM_TRUST_PROXY") == "1" and peer in ("127.0.0.1", "::1"):
            forwarded = request.headers.get("x-real-ip") or request.headers.get("x-forwarded-for", "").split(",")[0]
            if forwarded.strip():
                return forwarded.strip()
        return peer

    def _allow_enroll_rate(self, client_ip: str) -> bool:
        now = time.monotonic()
        cutoff = now - ENROLL_RATE_WINDOW
        bucket = self._enroll_rate.get(client_ip)
        if bucket is not None:
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if not bucket:
                self._enroll_rate.pop(client_ip, None)
                bucket = None
        if bucket is not None and len(bucket) >= ENROLL_RATE_LIMIT:
            return False
        if bucket is None:
            if len(self._enroll_rate) >= 8192:
                stale = [ip for ip, dq in self._enroll_rate.items() if not dq or dq[-1] <= cutoff]
                for ip in stale:
                    self._enroll_rate.pop(ip, None)
                if len(self._enroll_rate) >= 8192:
                    return False
            bucket = deque()
            self._enroll_rate[client_ip] = bucket
        bucket.append(now)
        return True

    def _lane_active_count(self, lane: str) -> int:
        return len(self.slots[lane]) + sum(1 for c in self.calls.values() if c.lane == lane and not c.answer.done())

    def _total_active_count(self) -> int:
        return sum(len(s) for s in self.slots.values()) + sum(1 for c in self.calls.values() if not c.answer.done())

    async def _read_body(self, request: Request, limit: int) -> bytearray | Response:
        body = bytearray()
        async with asyncio.timeout(8):
            async for chunk in request.stream():
                if len(body) + len(chunk) > limit:
                    return Response(status_code=413, headers=_NO_STORE)
                body.extend(chunk)
        return body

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
            if (not _CLIENT_AUTH_RE.fullmatch(auth)
                    or len(headers.getlist("x-rogmem-device")) != 1
                    or not _matches_key(self.keys.get(device), digest)):
                return Response(status_code=401)
        if headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            return Response(status_code=415)
        try:
            body = await self._read_body(request, MAX_PACKET if hub else MAX_REQUEST)
            if isinstance(body, Response):
                return body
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

    async def handle_enroll(self, request: Request):
        raw_path = request.scope["raw_path"]
        if raw_path not in _ENROLL_RAW_PATHS or request.scope["query_string"]:
            return Response(status_code=404)
        if request.scope["scheme"] != "https" or "origin" in request.headers:
            return Response(status_code=403)
        headers = request.headers
        if headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            return Response(status_code=415)
        path = raw_path.decode("ascii")
        try:
            body = await self._read_body(request, MAX_ENROLL_REQUEST)
            if isinstance(body, Response):
                return body
            payload = json.loads(body)
        except (ClientDisconnect, TimeoutError):
            return Response(status_code=408)
        except (ValueError, TypeError, RecursionError):
            return Response(status_code=400)

        err_status = _validate_enroll_payload(path, payload, self.public)
        if err_status is not None:
            return Response(status_code=err_status, headers=_NO_STORE)

        client_ip = self._client_ip(request)
        if self.enroll_inflight >= ENROLL_MAX_INFLIGHT:
            return Response(status_code=429, headers={**_NO_STORE, "Retry-After": "5"})
        if not self._allow_enroll_rate(client_ip):
            return Response(status_code=429, headers={**_NO_STORE, "Retry-After": str(int(ENROLL_RATE_WINDOW))})

        return await self.dispatch_enroll(request, path, payload, client_ip)

    async def exchange(self, packet):
        now = time.time()
        self.seen = {k: v for k, v in self.seen.items() if v >= now}
        nonce = packet["nonce"]
        if abs(now - packet["ts"]) > 30 or nonce in self.seen or len(self.seen) >= 8192:
            return Response(status_code=401)
        self.seen[nonce] = now + 61
        hub_hdrs = _hub_headers()
        if "keys" in packet or "lane" in packet:
            lane = packet.get("lane", _ANY_LANE)
            if lane != _ANY_LANE and lane not in LANE_LIMITS:
                return Response(status_code=400, headers=hub_hdrs)
            if lane == _ANY_LANE:
                if self._total_active_count() >= 8:
                    return Response(status_code=429, headers=hub_hdrs)
            else:
                if self._lane_active_count(lane) >= LANE_LIMITS[lane]:
                    return Response(status_code=429, headers=hub_hdrs)
            if "keys" in packet:
                self.keys = packet["keys"]
            slot = asyncio.get_running_loop().create_future()
            if lane in LANE_LIMITS:
                self._lane_seen.add(lane)
            waiters = self.enroll_waiters if lane == ENROLL_LANE else self.lane_waiters.get(lane)
            if waiters:
                assigned = False
                now_mono = time.monotonic()
                while waiters:
                    waiter, deadline = waiters.popleft()
                    if waiter.done() or deadline <= now_mono:
                        continue
                    waiter.set_result((nonce, slot))
                    assigned = True
                    break
                if assigned:
                    try:
                        job = await asyncio.wait_for(slot, CALL_SECONDS)
                        return JSONResponse(job, headers=hub_hdrs)
                    except TimeoutError:
                        return Response(status_code=204, headers=hub_hdrs)
            self.slots[lane][nonce] = slot
            try:
                job = await asyncio.wait_for(slot, POLL_SECONDS)
                return JSONResponse(job, headers=hub_hdrs)
            except TimeoutError:
                return Response(status_code=204, headers=hub_hdrs)
            finally:
                self.slots[lane].pop(nonce, None)

        call_id = packet.get("claim") or packet.get("reply")
        call = self.calls.get(call_id)
        if not call or call.answer.done() or call.deadline <= time.monotonic():
            return Response(status_code=409, headers=hub_hdrs)
        if "claim" in packet:
            if call.claimed:
                return Response(status_code=409, headers=hub_hdrs)
            call.claimed = True
            if await call.client.is_disconnected():
                if not call.answer.done():
                    call.answer.set_result(Response(status_code=409))
                return Response(status_code=409, headers=hub_hdrs)
        elif call.claimed:
            status = packet["status"]
            result = packet.get("result")
            if status in (200, 400, 403, 429) and isinstance(result, dict):
                response = JSONResponse(result, status_code=status, headers=_NO_STORE)
            elif status == 200:
                response = JSONResponse(result, headers=_NO_STORE)
            else:
                response = Response(
                    status_code=status if status in (202, 400, 401, 403, 413, 429, 504) else 502,
                    headers=_NO_STORE,
                )
            call.answer.set_result(response)
            self.calls.pop(call_id, None)
        else:
            return Response(status_code=409, headers=hub_hdrs)
        return Response(status_code=204, headers=hub_hdrs)

    def _pop_slot(self, *lanes: str) -> tuple[str, asyncio.Future] | None:
        for lane in lanes:
            bucket = self.slots[lane]
            while bucket:
                nonce, slot = bucket.popitem()
                if not slot.done():
                    return nonce, slot
        return None

    async def dispatch(self, request, auth, device, rpc):
        lane = classify_mcp_lane(rpc)
        picked = self._pop_slot(lane, _ANY_LANE)
        if picked is None and lane in self._lane_seen and self._lane_active_count(lane) < LANE_LIMITS[lane]:
            waiter = asyncio.get_running_loop().create_future()
            entry = (waiter, time.monotonic() + LANE_GRACE_SECONDS)
            self.lane_waiters[lane].append(entry)
            try:
                picked = await asyncio.wait_for(waiter, LANE_GRACE_SECONDS)
            except TimeoutError:
                picked = None
            finally:
                try:
                    self.lane_waiters[lane].remove(entry)
                except ValueError:
                    pass
        if picked is None:
            return Response(status_code=503, headers=_NO_STORE)
        nonce, slot = picked
        answer = asyncio.get_running_loop().create_future()
        self.calls[nonce] = Call(request, time.monotonic() + CALL_SECONDS, answer, lane=lane)
        slot.set_result({
            "id": nonce,
            "kind": "mcp",
            "lane": lane,
            "auth": auth,
            "device": device,
            "rpc": rpc,
            "expires": time.time() + CALL_SECONDS,
        })
        try:
            return await asyncio.wait_for(answer, CALL_SECONDS)
        except TimeoutError:
            return Response(status_code=504, headers=_NO_STORE)
        finally:
            self.calls.pop(nonce, None)

    async def dispatch_enroll(self, request: Request, path: str, payload: dict, client_ip: str):
        self.enroll_inflight += 1
        deadline = time.monotonic() + CALL_SECONDS
        nonce = None
        try:
            picked = self._pop_slot(ENROLL_LANE)
            if picked is None:
                waiter = asyncio.get_running_loop().create_future()
                entry = (waiter, deadline)
                self.enroll_waiters.append(entry)
                try:
                    remaining = max(0.01, deadline - time.monotonic())
                    picked = await asyncio.wait_for(waiter, remaining)
                except TimeoutError:
                    return Response(status_code=503, headers=_NO_STORE)
                finally:
                    try:
                        self.enroll_waiters.remove(entry)
                    except ValueError:
                        pass
            nonce, slot = picked
            if slot.done():
                return Response(status_code=503, headers=_NO_STORE)
            answer = asyncio.get_running_loop().create_future()
            remaining = max(0.01, deadline - time.monotonic())
            self.calls[nonce] = Call(request, deadline, answer, lane=ENROLL_LANE)
            slot.set_result({
                "id": nonce,
                "kind": "enroll",
                "lane": ENROLL_LANE,
                "path": path,
                "payload": payload,
                "client_ip": client_ip,
                "expires": time.time() + remaining,
            })
            try:
                return await asyncio.wait_for(answer, remaining)
            except TimeoutError:
                return Response(status_code=504, headers=_NO_STORE)
        finally:
            if nonce is not None:
                self.calls.pop(nonce, None)
            self.enroll_inflight -= 1


def create_app():
    public = Ed25519PublicKey.from_public_bytes(bytes.fromhex(os.environ["ROGMEM_HUB_PUBLIC_KEY"]))
    relay = Relay(public)
    app = Starlette(routes=[
        Route("/mcp", relay.handle, methods=["POST"]),
        Route("/enroll/apply", relay.handle_enroll, methods=["POST"]),
        Route("/enroll/claim", relay.handle_enroll, methods=["POST"]),
        Route("/enroll/redeem", relay.handle_enroll, methods=["POST"]),
        Route("/enroll/reclaim", relay.handle_enroll, methods=["POST"]),
    ])
    app.router.redirect_slashes = False
    return app
