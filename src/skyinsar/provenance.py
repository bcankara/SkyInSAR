# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Process provenance record for the openEO UDP used by a submission.

The default process namespace is a ``raw.githubusercontent.com`` URL on a moving
branch, and the UDP JSON itself points at a CWL workflow on another moving branch, so
the process cannot be pinned. Instead every submission records what was actually
published at that moment: the fetch time, the SHA-256 of the UDP JSON bytes, the latest
commit that touched the UDP file and each referenced ``.cwl`` file (GitHub REST API,
unauthenticated), and the library versions. Every network failure is non-fatal: the
field is ``None`` and a short reason is stored next to it.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

HTTP_TIMEOUT = 10.0
GITHUB_COMMITS_API = "https://api.github.com/repos/{owner}/{repo}/commits"
_CWL_URL_RE = re.compile(r"https://raw\.githubusercontent\.com/[A-Za-z0-9_./~%+=@:-]+\.cwl")


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _http_get(url: str, timeout: float = HTTP_TIMEOUT) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "skyinsar", "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (https only)
        return resp.read()


def _reason(exc: BaseException) -> str:
    text = f"{type(exc).__name__}: {exc}".replace("\n", " ")
    return text[:200]


def parse_raw_github_url(url: str) -> dict[str, str] | None:
    """Split a raw GitHub file URL into ``owner``, ``repo``, ``branch`` and ``path``.

    Two forms are accepted:
    ``https://raw.githubusercontent.com/{owner}/{repo}/refs/heads/{branch}/{path}`` and
    ``https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{path}``. The branch is
    one path segment (a branch name containing ``/`` cannot be told from the path in
    either form). Other hosts and ``refs/tags/...`` forms give None.
    """
    parts = urllib.parse.urlparse(url)
    if parts.scheme != "https" or parts.netloc != "raw.githubusercontent.com":
        return None
    seg = [s for s in parts.path.split("/") if s]
    if len(seg) >= 6 and seg[2:4] == ["refs", "heads"]:
        branch, path = seg[4], seg[5:]
    elif len(seg) >= 4 and seg[2] != "refs":
        branch, path = seg[2], seg[3:]
    else:
        return None
    return {"owner": seg[0], "repo": seg[1], "branch": branch, "path": "/".join(path)}


def latest_commit(url: str, *, http_get: Any = None) -> dict[str, Any]:
    """Latest commit that touched the file behind a raw GitHub URL (best effort).

    Returns ``{"url", "commit_sha", "commit_date", "reason"}``; ``commit_sha`` and
    ``commit_date`` are None (with a short ``reason``) when it cannot be determined.
    """
    get = http_get or _http_get
    out: dict[str, Any] = {"url": url, "commit_sha": None, "commit_date": None, "reason": None}
    info = parse_raw_github_url(url)
    if info is None:
        out["reason"] = "not a raw.githubusercontent.com refs/heads URL"
        return out
    api = GITHUB_COMMITS_API.format(owner=info["owner"], repo=info["repo"]) + "?" + (
        urllib.parse.urlencode({"path": info["path"], "sha": info["branch"], "per_page": 1})
    )
    try:
        data = json.loads(get(api, HTTP_TIMEOUT))
        first = data[0]
        out["commit_sha"] = str(first["sha"])
        out["commit_date"] = first["commit"]["committer"]["date"]
    except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
        out["reason"] = _reason(exc)
        logger.warning("Could not read the commit of %s: %s", url, out["reason"])
    return out


def _library_versions() -> dict[str, Any]:
    from skyinsar import __version__

    try:
        import openeo

        openeo_version: str | None = str(openeo.__version__)
    except Exception:  # noqa: BLE001 - provenance must never block a submission
        openeo_version = None
    return {"skyinsar_version": __version__, "openeo_version": openeo_version}


def collect_process_provenance(
    process_id: str | None,
    namespace: str | None,
    *,
    http_get: Any = None,
) -> dict[str, Any]:
    """Build the ``process_provenance`` block for ``namespace``; never raises."""
    get = http_get or _http_get
    block: dict[str, Any] = {
        "process_id": process_id,
        "namespace": namespace,
        "fetched_utc": _utc_now(),
        "udp_sha256": None,
        "udp_fetch_reason": None,
        "udp_commit": None,
        "cwl": [],
        **_library_versions(),
    }
    if not namespace or not str(namespace).startswith(("http://", "https://")):
        block["udp_fetch_reason"] = "namespace is not an http(s) URL"
        return block
    try:
        body = get(namespace, HTTP_TIMEOUT)
        block["udp_sha256"] = hashlib.sha256(body).hexdigest()
    except Exception as exc:  # noqa: BLE001
        block["udp_fetch_reason"] = _reason(exc)
        logger.warning(
            "Process provenance: cannot fetch %s: %s", namespace, block["udp_fetch_reason"]
        )
        body = None
    block["udp_commit"] = latest_commit(namespace, http_get=get)
    if body is not None:
        try:
            text = body.decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            text = ""
        urls = sorted(set(_CWL_URL_RE.findall(text)))
        block["cwl"] = [latest_commit(u, http_get=get) for u in urls]
    return block


def fetch_udp_parameters(
    namespace: str | None, *, http_get: Any = None
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Parameter list of the UDP JSON behind ``namespace`` as ``(parameters, reason)``.

    ``parameters`` is None (with a short ``reason``) when the namespace is not an http(s)
    URL, cannot be fetched or has no ``parameters`` list; never raises.
    """
    get = http_get or _http_get
    if not namespace or not str(namespace).startswith(("http://", "https://")):
        return None, "namespace is not an http(s) URL"
    try:
        doc = json.loads(get(namespace, HTTP_TIMEOUT))
        params = doc["parameters"]
        if not isinstance(params, list):
            raise TypeError("'parameters' is not a list")
        return [p for p in params if isinstance(p, dict) and "name" in p], None
    except Exception as exc:  # noqa: BLE001 - validation is best effort
        return None, _reason(exc)


def blocks_from_manifest(manifest_path: str | Path) -> list[dict[str, Any]]:
    """Distinct ``process_provenance`` blocks of a ``jobs.json`` (request and jobs)."""
    try:
        doc = json.loads(Path(manifest_path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return []
    if not isinstance(doc, dict):
        return []
    found: list[Any] = []
    request = doc.get("request")
    if isinstance(request, dict):
        found.append(request.get("process_provenance"))
    for job in doc.get("jobs") or []:
        if isinstance(job, dict):
            found.append(job.get("process_provenance"))
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for block in found:
        if not isinstance(block, dict):
            continue
        key = json.dumps(block, sort_keys=True)
        if key not in seen:
            seen.add(key)
            out.append(block)
    return out
