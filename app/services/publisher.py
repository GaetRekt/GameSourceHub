from __future__ import annotations

import base64
import hashlib
import os
import time
from pathlib import Path
from urllib.parse import quote

import requests


def _headers(kind: str, token: str):
    if kind == "github":
        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
    return {"Authorization": f"token {token}", "Accept": "application/json"}


def api_base(cfg: dict):
    if cfg.get("kind") == "github":
        return "https://api.github.com"
    return str(cfg.get("base_url") or "").rstrip("/") + "/api/v1"


def validate_config(cfg: dict):
    missing = [k for k in ("kind", "owner", "repo", "token") if not str(cfg.get(k) or "").strip()]
    if cfg.get("kind") not in ("github", "gitea"):
        missing.append("kind(github|gitea)")
    if cfg.get("kind") == "gitea" and not str(cfg.get("base_url") or "").strip():
        missing.append("base_url")
    if missing:
        raise ValueError("Configuration de publication incomplète : " + ", ".join(dict.fromkeys(missing)))


def test_connection(cfg: dict):
    validate_config(cfg)
    url = f"{api_base(cfg)}/repos/{quote(str(cfg['owner']), safe='')}/{quote(str(cfg['repo']), safe='')}"
    r = requests.get(url, headers=_headers(cfg["kind"], cfg["token"]), timeout=20)
    return r.status_code, r.text[:1000]


def _result_links(payload: dict) -> dict:
    content = payload.get("content") if isinstance(payload.get("content"), dict) else {}
    commit = payload.get("commit") if isinstance(payload.get("commit"), dict) else {}
    out = {}
    for key, value in (
        ("html_url", content.get("html_url")),
        ("download_url", content.get("download_url")),
        ("commit_url", commit.get("html_url") or commit.get("url")),
        ("api_url", content.get("url") or payload.get("url")),
    ):
        if value:
            out[key] = value
    return out


def _extract_remote_sha(response) -> str | None:
    """Return the blob SHA from a contents response.

    Gitea normally expose ``sha`` directly.  Some versions/proxies may
    leave it empty while still exposing a git blob URL, so keep a conservative
    fallback.  ``last_commit_sha`` is deliberately *not* used: the update API
    expects the existing file/blob SHA, not the commit SHA.
    """
    try:
        data = response.json()
    except Exception:
        return None
    if not isinstance(data, dict):
        return None

    sha = str(data.get("sha") or "").strip()
    if sha:
        return sha

    candidates = [
        data.get("git_url"),
        (data.get("_links") or {}).get("git") if isinstance(data.get("_links"), dict) else None,
    ]
    for value in candidates:
        value = str(value or "").rstrip("/")
        marker = "/git/blobs/"
        if marker in value:
            candidate = value.rsplit(marker, 1)[-1].strip()
            if candidate:
                return candidate
    return None


def _git_blob_sha(data: bytes) -> str:
    header = f"blob {len(data)}\0".encode()
    return hashlib.sha1(header + data).hexdigest()


def _upload_read_timeout_seconds(cfg: dict, size_bytes: int) -> int:
    """Return a size-aware read timeout for repository content uploads.

    Gitea can spend several minutes decoding, hashing and committing a large
    base64 JSON body even after the client finished sending it.  The old fixed 60 s
    read timeout therefore produced false failures for the unified catalogue while
    smaller exports succeeded.  Keep a sane lower bound and scale conservatively
    with payload size; operators can override it through config/env.
    """
    try:
        configured = float(
            cfg.get("read_timeout_seconds")
            or os.getenv("GSH_PUBLISH_READ_TIMEOUT_SECONDS", "0")
            or 0
        )
    except Exception:
        configured = 0.0
    mib = max(0.0, float(size_bytes) / (1024.0 * 1024.0))
    # A contents API request carries base64 (+33%) and Gitea must create a git blob
    # and commit.  Four seconds/MiB leaves headroom on slower disks/reverse proxies.
    dynamic = 60.0 + mib * 4.0
    return int(max(60.0, min(1200.0, max(configured, dynamic))))


def _upload_write_timeout_seconds(cfg: dict, size_bytes: int) -> int:
    """Adaptive socket budget while transmitting a large contents-API body."""
    try:
        configured = float(cfg.get("write_timeout_seconds") or os.getenv("GSH_PUBLISH_WRITE_TIMEOUT_SECONDS", "0") or 0)
    except Exception:
        configured = 0.0
    mib = max(0.0, float(size_bytes) / (1024.0 * 1024.0))
    return int(max(60.0, min(1200.0, max(configured, 60.0 + mib * 3.0))))


def _read_remote_file(url: str, *, headers: dict, branch: str, timeout: int = 60):
    """Return (exists, blob_sha, response) for a repository contents path."""
    g = requests.get(url, headers=headers, params={"ref": branch}, timeout=(10, max(20, timeout)))
    if g.status_code == 200:
        sha = _extract_remote_sha(g)
        if not sha:
            raise RuntimeError(
                "Fichier distant existant mais SHA blob introuvable; "
                "publication annulée pour éviter un écrasement incorrect"
            )
        return True, sha, g
    if g.status_code == 404:
        return False, None, g
    raise RuntimeError(f"Lecture distante: HTTP {g.status_code} {g.text[:500]}")


def _reconcile_after_uncertain_upload(
    url: str, *, headers: dict, branch: str, local_sha: str, attempts: int = 3
) -> tuple[bool, bool, bool, str | None]:
    """Check whether a timed-out upload actually committed.

    A read timeout is ambiguous: the server may have committed successfully after the
    client stopped waiting.  Poll the remote SHA before retrying so we do not create a
    duplicate commit or hit a stale-SHA conflict.
    """
    observed = False
    exists = False
    sha = None
    for idx in range(max(1, attempts)):
        if idx:
            time.sleep(min(4.0, 1.0 + idx))
        try:
            exists, sha, _ = _read_remote_file(url, headers=headers, branch=branch, timeout=60)
            observed = True
        except Exception:
            continue
        if sha and sha.lower() == local_sha.lower():
            return True, observed, exists, sha
    return False, observed, exists, sha


def publish_file(cfg: dict, local_path: Path, remote_path: str, message: str):
    validate_config(cfg)
    base = api_base(cfg)
    owner = str(cfg["owner"])
    repo = str(cfg["repo"])
    branch = str(cfg.get("branch") or "main")
    token = str(cfg["token"])
    kind = str(cfg["kind"])
    remote_path = remote_path.strip("/")
    if not remote_path:
        raise ValueError("Chemin distant vide")

    enc_path = "/".join(quote(x, safe="") for x in remote_path.split("/"))
    url = f"{base}/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/contents/{enc_path}"
    headers = _headers(kind, token)

    exists, sha, _ = _read_remote_file(url, headers=headers, branch=branch, timeout=60)

    local_bytes = local_path.read_bytes()
    local_sha = _git_blob_sha(local_bytes)
    if exists and sha and sha.lower() == local_sha.lower():
        return {
            "remote_path": remote_path,
            "action": "unchanged",
            "status": 200,
        }

    encoded = base64.b64encode(local_bytes).decode()
    read_timeout = _upload_read_timeout_seconds(cfg, len(local_bytes))
    write_timeout = _upload_write_timeout_seconds(cfg, len(local_bytes))
    try:
        retries = max(0, min(int(cfg.get("http_retries") or os.getenv("GSH_PUBLISH_HTTP_RETRIES", "2") or 2), 5))
    except Exception:
        retries = 2

    last_error: Exception | None = None
    for attempt in range(retries + 1):
        payload = {
            "message": message,
            "content": encoded,
            "branch": branch,
        }
        if exists and sha:
            payload["sha"] = sha

        if kind == "gitea":
            request = requests.put if exists else requests.post
            expected = (200,) if exists else (201,)
        else:
            request = requests.put
            expected = (200, 201)

        try:
            r = request(url, headers=headers, json=payload, timeout=(write_timeout, read_timeout))
        except requests.RequestException as exc:
            last_error = exc
            committed, observed, refreshed_exists, refreshed_sha = _reconcile_after_uncertain_upload(
                url, headers=headers, branch=branch, local_sha=local_sha
            )
            if committed:
                return {
                    "remote_path": remote_path,
                    "action": "updated" if exists else "created",
                    "status": 200,
                    "reconciled_after_timeout": True,
                    "upload_read_timeout_seconds": read_timeout,
                    "upload_write_timeout_seconds": write_timeout,
                }
            if observed:
                exists, sha = refreshed_exists, refreshed_sha
            if attempt >= retries:
                break
            time.sleep(min(5.0, 1.5 * (attempt + 1)))
            continue

        if r.status_code in expected:
            data = r.json()
            return {
                "remote_path": remote_path,
                "action": "updated" if exists else "created",
                "status": r.status_code,
                "upload_read_timeout_seconds": read_timeout,
                    "upload_write_timeout_seconds": write_timeout,
                **_result_links(data),
            }

        # A stale-SHA response can happen when the first request committed but its
        # response was lost.  Reconcile before treating 409/422/5xx as a hard error.
        if r.status_code in {409, 422, 429} or r.status_code >= 500:
            committed, observed, refreshed_exists, refreshed_sha = _reconcile_after_uncertain_upload(
                url, headers=headers, branch=branch, local_sha=local_sha
            )
            if committed:
                return {
                    "remote_path": remote_path,
                    "action": "updated" if exists else "created",
                    "status": 200,
                    "reconciled_after_timeout": True,
                    "upload_read_timeout_seconds": read_timeout,
                    "upload_write_timeout_seconds": write_timeout,
                }
            if observed:
                exists, sha = refreshed_exists, refreshed_sha
            if attempt < retries:
                time.sleep(min(5.0, 1.5 * (attempt + 1)))
                continue

        raise RuntimeError(f"Publication {remote_path}: HTTP {r.status_code} {r.text[:800]}")

    raise RuntimeError(
        f"Publication {remote_path}: échec après {retries + 1} tentative(s) "
        f"(timeouts adaptatifs écriture={write_timeout}s, lecture={read_timeout}s): {last_error}"
    )

