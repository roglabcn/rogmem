"""Pure release-tag parser, comparator, and about-page view builder.

No network, no DB, no HTML. Converts stored state (last successful tag,
last check times, last error kind) into the dict the UI renders.
"""

from __future__ import annotations

import re

# A formal release belongs to one repository line. DEV is private production,
# PUB is public production. The optional S- marks a server tag; P- is a plugin
# and is not a server release. Old tags without S- are still server tags.
FORMAL_TAG = re.compile(r"^(?:S-)?V([1-9]\d*)-(\d{10})-(DEV|PUB)$")
RELEASE_TAG = FORMAL_TAG
LOCAL_TAG = re.compile(r"^(?:S-)?V([1-9]\d*)-(\d{10})(?:-(DEV|PUB|PRE))?$")

ERROR_MESSAGES = {
    "ok": "",
    "not_modified": "",
    "never_checked": "",
    "config_missing": "尚未配置发布核对源",
    "config_invalid": "发布核对源地址非法",
    "not_found": "核对源不存在",
    "rate_limited": "核对源请求过频，稍后再试",
    "server_error": "核对源暂时不可用",
    "timeout": "核对超时",
    "network": "核对源无法连通",
    "parse": "核对源返回了无法解析的内容",
    "schema": "核对源内容格式不被支持",
    "too_large": "核对源返回数据过大",
    "line_absent": "核对源里没有当前正式版本",
    "private_unavailable": "发布机无法读取私仓，请检查 GitHub 读取权限和网络",
    "unknown": "核对没有完成",
}

TRANSIENT_KINDS = {"ok", "not_modified", "never_checked", ""}


def relation(local: str, latest: str) -> str:
    """How the local version compares to one formal remote tag.

    DEV and PUB are different lines. A private production build is current
    only against a DEV tag of the same pack; a public one only against PUB.
    PRE and a bare pack stamp have no line of their own, so they compare
    with the formal tag they were handed.
    """
    left = LOCAL_TAG.fullmatch(local or "")
    right = FORMAL_TAG.fullmatch(latest or "")
    if left is None or right is None:
        return ""
    local_suffix = left.group(3) or ""
    if local_suffix in {"DEV", "PUB"} and local_suffix != right.group(3):
        return ""
    left_key = (int(left.group(1)), int(left.group(2)))
    right_key = (int(right.group(1)), int(right.group(2)))
    if left_key == right_key:
        return "已是最新"
    if left_key < right_key:
        return "有新版本"
    return "本地较新"


def select_latest_from_tags(tags, suffix: str) -> str:
    """Pick the highest formal tag of this repository line.

    `suffix` is DEV for the private repo and PUB for the public repo.
    The other line's tags are not candidates, whatever their pack time.
    """
    if suffix not in {"DEV", "PUB"}:
        return ""
    best = ""
    best_key = None
    for tag in tags or []:
        text = str(tag or "")
        match = FORMAL_TAG.fullmatch(text)
        if match is None or match.group(3) != suffix:
            continue
        key = (int(match.group(1)), int(match.group(2)))
        if best_key is None or key > best_key:
            best_key = key
            best = text
    return best


def github_server_tag(rows: list, suffix: str) -> str:
    """The same GitHub REST release rules on the publisher and on public hubs."""
    return select_latest_from_tags(
        (row.get("tag_name") for row in rows if isinstance(row, dict)
         and row.get("draft") is False and row.get("prerelease") is False
         and row.get("published_at")),
        suffix,
    )


def snapshot_view(local: str, snapshot: dict) -> dict:
    """A publisher observation is never a live query from the server."""
    from rogmem.version import PRIVATE_RELEASE_REPO

    tag = snapshot.get("tag", "")
    kind = snapshot.get("error_kind", "")
    view = present(
        local, latest=tag, last_success_at=snapshot.get("checked_at", ""),
        last_fail_at=snapshot.get("failed_at", ""), error_kind=kind,
        source_url=f"https://github.com/{PRIVATE_RELEASE_REPO}/releases",
    )
    view.update(repository=PRIVATE_RELEASE_REPO, cached_only=True)
    if not kind and tag:
        view.update(display=tag, freshness="snapshot", error_kind="snapshot",
                    snapshot_relation=relation(local, tag))
    elif not kind:
        view["display"] = "尚未收到发布机核对结果"
    return view


def online_tag(tags, line: str, fallback: str = "") -> str:
    """The online version this process should recognize.

    A DEV or PUB process sees only that suffix. Anything else keeps the
    manifest's stable pointer when that pointer is itself a formal tag.
    """
    if line in {"DEV", "PUB"}:
        return select_latest_from_tags(tags, line)
    text = fallback or ""
    return text if FORMAL_TAG.fullmatch(text) else ""


def error_text(kind: str, fallback: str = "") -> str:
    """Public, no-secret text for an `error_kind`."""
    return ERROR_MESSAGES.get(kind or "", fallback)


def present(
    local: str,
    *,
    latest: str = "",
    last_success_at: str = "",
    last_fail_at: str = "",
    error_kind: str = "",
    error_message: str = "",
    source_url: str = "",
) -> dict:
    """Assemble the dict the UI renders.

    `freshness` says whether the information shown describes the current
    probe's outcome (`"fresh"`), the last known good value with a newer
    failure overlaid (`"stale"`), or nothing at all (`"none"`).  A stale
    view MUST NOT display `已是最新/有新版本/本地较新` — those words
    describe *right now*, and right now the probe failed.  The UI shows
    the historical tag explicitly as `上次成功 V1-...`.

    Invariants:
    - A failure never says "已是最新" or masquerades as success.
    - The last successful tag is preserved across a failure, but only as
      `last_success_tag` and a historical display, never as a current
      `latest` with a live relation.
    - `never_checked`, `config_missing`, `config_invalid` are distinct
      states with their own displays.
    """
    local = local or ""
    latest = latest or ""
    last_success_at = last_success_at or ""
    last_fail_at = last_fail_at or ""
    error_kind = error_kind or ""
    source_url = source_url or ""
    friendly = error_text(error_kind, error_message)
    base = {
        "display": "",
        "relation": "",
        "detail": "",
        "error_kind": error_kind or "never_checked",
        "latest": "",
        "last_success_tag": latest,
        "checked_at": last_success_at,
        "last_success_at": last_success_at,
        "last_fail_at": last_fail_at,
        "source_url": source_url,
        "fail_detail": "",
        "freshness": "none",
    }
    if error_kind == "config_missing":
        base.update(display="尚未配置发布核对源", error_kind="config_missing")
        return base
    if error_kind == "config_invalid":
        base.update(display="发布核对源地址非法", error_kind="config_invalid")
        return base
    if error_kind in ("ok", "not_modified") and latest:
        base["display"] = latest
        base["latest"] = latest
        base["relation"] = relation(local, latest)
        base["freshness"] = "fresh"
        return base
    if error_kind and error_kind not in TRANSIENT_KINDS:
        if latest:
            base["display"] = f"上次成功 {latest}"
            base["fail_detail"] = friendly or error_message or "核对没有完成"
            base["freshness"] = "stale"
            return base
        base["display"] = f"请求失败，{friendly or error_message or '核对没有完成'}"
        base["freshness"] = "none"
        return base
    base["display"] = "未核对"
    base["error_kind"] = "never_checked"
    base["freshness"] = "none"
    return base
