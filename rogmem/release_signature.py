"""The DEV release publisher can only submit and confirm one observation."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from rogmem.release_parser import FORMAL_TAG
from rogmem.version import PRIVATE_RELEASE_REPO, line_suffix, product_version

PIN = Path("/app/DEV_RELEASE_PUBLIC_KEY")
_FIELDS = {"repository", "build", "hub", "tag", "checked_at"}


def install_public_key(public: str) -> None:
    """Docker build only. A public checkout does not supply this argument."""
    if not public:
        return
    if not re.fullmatch("[a-f0-9]{64}", public):
        raise ValueError("DEV 发布公钥格式错误")
    PIN.write_text(public, encoding="ascii")


def signing_bytes(operation: str, message: dict) -> bytes:
    if operation not in ("snapshot", "receipt"):
        raise ValueError("不是 DEV 版本核对操作")
    prefix = f"rogmem:dev-release:v1:{operation}\n"
    return (prefix + json.dumps(message, sort_keys=True, separators=(",", ":"))).encode("ascii")


def verified_message(envelope: dict, operation: str, hub: str, *, stored: bool = False) -> dict | None:
    """Only the image pin is authoritative. Stored proofs keep their original timestamp."""
    if line_suffix() != "DEV" or not isinstance(envelope, dict) or set(envelope) != {"message", "signature"}:
        return None
    message, signature = envelope["message"], envelope["signature"]
    if not isinstance(message, dict) or set(message) != _FIELDS or not isinstance(signature, str):
        return None
    if not all(isinstance(value, str) and value.isascii() for value in message.values()):
        return None
    tag = FORMAL_TAG.fullmatch(message["tag"])
    if (
        message["repository"] != PRIVATE_RELEASE_REPO
        or message["build"] != product_version()
        or not re.fullmatch(r"S-V[1-9]\d*-\d{10}-DEV", message["build"])
        or not hub or message["hub"] != hub
        or not tag or tag.group(3) != "DEV" or len(message["tag"]) > 100
        or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z", message["checked_at"])
    ):
        return None
    try:
        checked = datetime.fromisoformat(message["checked_at"].replace("Z", "+00:00"))
        if not stored and abs((datetime.now(timezone.utc) - checked).total_seconds()) > 300:
            return None
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(PIN.read_text(encoding="ascii").strip()))
        key.verify(bytes.fromhex(signature), signing_bytes(operation, message))
    except (OSError, ValueError, InvalidSignature):
        return None
    return message
