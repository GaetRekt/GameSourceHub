from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote, urlsplit

import requests

from app import __version__, db
from app.paths import CODE_ROOT, state_root

CONFIG_KEY = "self_update"
_MASK = "••••••••"
_TRUTHY = {"1", "true", "yes", "on"}
_MAX_ARCHIVE_BYTES = 250 * 1024 * 1024
_MAX_EXTRACTED_BYTES = 700 * 1024 * 1024
_VERSION_RE = re.compile(r"(?<!\d)(\d+)\.(\d+)\.(\d+)(?!\d)")
_SKIP_TOP = {"data", "exports", ".git", ".pytest_cache", "__pycache__"}


def _enabled() -> bool:
    return str(os.getenv("GSH_SELF_UPDATE_ENABLED") or "").strip().casefold() in _TRUTHY


def _managed() -> bool:
    return str(os.getenv("GSH_BOOTSTRAP_MANAGED") or "").strip().casefold() in _TRUTHY


def _root() -> Path:
    p = state_root() / "data" / "self-update"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _manifest_path() -> Path:
    return _root() / "staged.json"


def _active_path() -> Path:
    return _root() / "active.json"


def _restart_path() -> Path:
    return _root() / "restart.request"


def _safe_read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _atomic_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n"); fh.flush(); os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try: os.unlink(tmp)
        except OSError: pass
        raise


def parse_repo_url(value: Any) -> dict[str, str]:
    raw = str(value or "").strip().rstrip("/")
    if not raw:
        return {"repo_url": "", "base_url": "", "owner": "", "repo": ""}
    p = urlsplit(raw)
    if p.scheme not in {"http", "https"} or not p.hostname or p.username is not None or p.password is not None or p.query or p.fragment:
        raise ValueError("URL du dépôt Gitea invalide")
    parts = [x for x in p.path.split("/") if x]
    if len(parts) < 2:
        raise ValueError("URL Gitea attendue sous la forme https://gitea/owner/repo")
    owner, repo = parts[-2], parts[-1]
    if repo.endswith(".git"):
        repo = repo[:-4]
    base_path = "/" + "/".join(parts[:-2]) if len(parts) > 2 else ""
    base_url = f"{p.scheme}://{p.netloc}{base_path}".rstrip("/")
    return {"repo_url": f"{base_url}/{owner}/{repo}", "base_url": base_url, "owner": owner, "repo": repo}


def _normalize(payload: dict[str, Any] | None, current: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = dict(payload or {})
    cur = dict(current or {})
    repo_url = payload.get("repo_url", cur.get("repo_url", ""))
    parsed = parse_repo_url(repo_url) if repo_url else {"repo_url": "", "base_url": "", "owner": "", "repo": ""}
    channel = str(payload.get("channel", cur.get("channel", "stable")) or "stable").strip().lower()
    if channel not in {"stable", "prerelease"}:
        raise ValueError("Canal de mise à jour inconnu")
    token = payload.get("token", cur.get("token", ""))
    if token in {None, "", _MASK, "********"} and cur.get("token"):
        token = cur.get("token")
    return {**parsed, "token": str(token or ""), "channel": channel}


def get_settings(*, safe: bool = True) -> dict[str, Any]:
    raw = _normalize(db.get_app_config(CONFIG_KEY, {}) or {})
    if safe and raw.get("token"):
        raw = dict(raw); raw["token"] = _MASK
    return raw


def save_settings(payload: dict[str, Any]) -> dict[str, Any]:
    cur = db.get_app_config(CONFIG_KEY, {}) or {}
    settings = _normalize(payload, cur)
    # Same anti-token-exfiltration invariant as the publisher: changing Gitea host
    # without typing a fresh token must not forward the old credential elsewhere.
    if cur.get("token") and payload.get("token") in {None, "", _MASK, "********"}:
        old_host = urlsplit(str(cur.get("base_url") or "")).netloc.casefold()
        new_host = urlsplit(str(settings.get("base_url") or "")).netloc.casefold()
        if old_host and new_host != old_host:
            raise ValueError("Changement de serveur Gitea : ressaisis le token de mise à jour")
    db.set_app_config(CONFIG_KEY, settings)
    return get_settings(safe=True)


def use_publisher_settings() -> dict[str, Any]:
    """Copy the configured Gitea publisher target server-side.

    The publisher token never crosses the browser for this operation.  This is both
    nicer on a phone and prevents a masked token from being accidentally replaced.
    """
    publisher = db.get_app_config("publisher", {}) or {}
    if str(publisher.get("kind") or "").strip().casefold() != "gitea":
        raise ValueError("La publication doit être configurée sur Gitea")
    base = str(publisher.get("base_url") or "").strip().rstrip("/")
    owner = str(publisher.get("owner") or "").strip().strip("/")
    repo = str(publisher.get("repo") or "").strip().strip("/")
    if not base or not owner or not repo:
        raise ValueError("Configuration Gitea de publication incomplète")
    current = db.get_app_config(CONFIG_KEY, {}) or {}
    settings = _normalize({
        "repo_url": f"{base}/{owner}/{repo}",
        "token": str(publisher.get("token") or ""),
        "channel": str(current.get("channel") or "stable"),
    }, current)
    db.set_app_config(CONFIG_KEY, settings)
    return get_settings(safe=True)


def _headers(settings: dict[str, Any]) -> dict[str, str]:
    h = {"Accept": "application/json", "User-Agent": f"GameSourceHub/{__version__}"}
    if settings.get("token"):
        h["Authorization"] = f"Bearer {settings['token']}"
    return h


def _version_tuple(value: str) -> tuple[int, int, int]:
    m = _VERSION_RE.search(str(value or ""))
    return tuple(map(int, m.groups())) if m else (0, 0, 0)


def _version_from_tag(tag: str) -> str:
    m = _VERSION_RE.search(str(tag or ""))
    return ".".join(m.groups()) if m else ""


def _api_url(settings: dict[str, Any], suffix: str) -> str:
    return f"{settings['base_url']}/api/v1/repos/{quote(settings['owner'], safe='')}/{quote(settings['repo'], safe='')}{suffix}"


def _release_asset(release: dict[str, Any]) -> dict[str, Any] | None:
    assets = [x for x in release.get("assets") or [] if isinstance(x, dict)]
    candidates = []
    for a in assets:
        name = str(a.get("name") or "")
        if name.lower().endswith(".zip") and "gamesourcehub" in name.lower() and "source" in name.lower():
            candidates.append(a)
    if not candidates:
        return None
    # Prefer an asset naming the release version/tag, then newest/largest as stable tie-break.
    tag_ver = _version_from_tag(str(release.get("tag_name") or ""))
    candidates.sort(key=lambda a: (tag_ver in str(a.get("name") or ""), int(a.get("created_at") is not None), int(a.get("size") or 0)), reverse=True)
    return candidates[0]


def check_latest() -> dict[str, Any]:
    settings = _normalize(db.get_app_config(CONFIG_KEY, {}) or {})
    if not settings.get("base_url"):
        raise ValueError("Configure d'abord le dépôt Gitea de mise à jour")
    endpoint = _api_url(settings, "/releases/latest") if settings.get("channel") == "stable" else _api_url(settings, "/releases?limit=20")
    r = requests.get(endpoint, headers=_headers(settings), timeout=(8, 20))
    if r.status_code != 200:
        raise RuntimeError(f"Gitea HTTP {r.status_code}")
    raw = r.json()
    if isinstance(raw, list):
        releases = [x for x in raw if isinstance(x, dict) and not x.get("draft")]
        if settings.get("channel") == "stable":
            releases = [x for x in releases if not x.get("prerelease")]
        if not releases:
            raise RuntimeError("Aucune release Gitea disponible")
        raw = releases[0]
    if not isinstance(raw, dict):
        raise RuntimeError("Réponse release Gitea invalide")
    tag = str(raw.get("tag_name") or raw.get("name") or "")
    version = _version_from_tag(tag)
    asset = _release_asset(raw)
    asset_url = str((asset or {}).get("browser_download_url") or (asset or {}).get("url") or "")
    fallback = _api_url(settings, f"/archive/{quote(tag, safe='')}.zip") if tag else ""
    digest = str((asset or {}).get("digest") or "")
    return {
        "current_version": __version__, "latest_version": version, "tag": tag,
        "newer": bool(version and _version_tuple(version) > _version_tuple(__version__)),
        "release_name": raw.get("name"), "published_at": raw.get("published_at") or raw.get("created_at"),
        "html_url": raw.get("html_url"), "asset_name": (asset or {}).get("name"),
        "asset_size": (asset or {}).get("size"), "asset_url": asset_url or fallback,
        "asset_digest": digest, "using_repo_archive": not bool(asset),
    }


def _download(url: str, destination: Path, settings: dict[str, Any]) -> tuple[int, str]:
    expected_host = urlsplit(str(settings.get("base_url") or "")).hostname
    if not expected_host or urlsplit(url).scheme not in {"http", "https"}:
        raise ValueError("URL d'archive invalide")
    h = _headers(settings); h["Accept"] = "application/octet-stream,application/zip,*/*"
    with requests.get(url, headers=h, timeout=(10, 60), stream=True, allow_redirects=True) as r:
        if r.status_code != 200:
            raise RuntimeError(f"Téléchargement Gitea HTTP {r.status_code}")
        final_host = urlsplit(str(r.url)).hostname
        if not final_host or final_host.casefold() != expected_host.casefold():
            raise RuntimeError("Gitea a redirigé l'archive vers un autre hôte; téléchargement refusé")
        declared = int(r.headers.get("Content-Length") or 0)
        if declared > _MAX_ARCHIVE_BYTES:
            raise ValueError("Archive de mise à jour trop volumineuse")
        sha = hashlib.sha256(); total = 0
        with destination.open("wb") as fh:
            for chunk in r.iter_content(chunk_size=256 * 1024):
                if not chunk: continue
                total += len(chunk)
                if total > _MAX_ARCHIVE_BYTES:
                    raise ValueError("Archive de mise à jour trop volumineuse")
                sha.update(chunk); fh.write(chunk)
        return total, sha.hexdigest()


def _zip_prefix(zf: zipfile.ZipFile) -> str:
    names = [n for n in zf.namelist() if n and not n.endswith("/")]
    matches = [n[:-len("app/__init__.py")] for n in names if n.endswith("app/__init__.py")]
    matches = list(dict.fromkeys(matches))
    if len(matches) != 1:
        raise ValueError("Archive GameSourceHub invalide: app/__init__.py introuvable ou ambigu")
    return matches[0]


def _safe_members(zf: zipfile.ZipFile, prefix: str) -> list[tuple[zipfile.ZipInfo, PurePosixPath]]:
    out = []; total = 0
    for info in zf.infolist():
        name = info.filename
        if not name.startswith(prefix):
            continue
        rel = name[len(prefix):].lstrip("/")
        if not rel or info.is_dir():
            continue
        path = PurePosixPath(rel)
        if path.is_absolute() or ".." in path.parts or not path.parts:
            raise ValueError("Archive contenant un chemin non sûr: refusée")
        if path.parts[0] in _SKIP_TOP:
            continue
        mode = (info.external_attr >> 16) & 0o170000
        if mode == 0o120000:
            raise ValueError("Archive contenant un lien symbolique: refusée")
        total += int(info.file_size or 0)
        if total > _MAX_EXTRACTED_BYTES:
            raise ValueError("Archive décompressée trop volumineuse")
        out.append((info, path))
    return out


def _archive_version(zf: zipfile.ZipFile, prefix: str) -> str:
    text = zf.read(prefix + "app/__init__.py").decode("utf-8", "replace")
    m = re.search(r'__version__\s*=\s*["\']([^"\']+)', text)
    version = str(m.group(1) if m else "").strip()
    if not _VERSION_RE.fullmatch(version):
        raise ValueError("Version GameSourceHub invalide dans l'archive")
    return version


def _requirements_text(root: Path) -> str:
    try:
        lines = []
        for line in (root / "requirements.txt").read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                lines.append(line)
        return "\n".join(lines)
    except OSError:
        return ""


def _launcher_update(target: Path) -> bool:
    """True when the staged release ships a ``bootstrap.py`` the running launcher lacks.

    The launcher lives in the base install (Docker image / run.sh checkout) and runs
    every overlay: activating a release never replaces it. Informational only; the
    release still activates, the launcher change needs a rebuild/redeploy.
    """
    new = target / "bootstrap.py"
    if not new.is_file():
        return False
    current = str(os.getenv("GSH_BOOTSTRAP_PATH") or "").strip()
    if not current:
        # Launchers older than v0.1.182 do not advertise themselves.
        return _managed()
    try:
        return Path(current).read_bytes() != new.read_bytes()
    except OSError:
        return False


def download_and_stage() -> dict[str, Any]:
    latest = check_latest()
    if not latest.get("asset_url"):
        raise RuntimeError("La release Gitea ne fournit aucune archive téléchargeable")
    settings = _normalize(db.get_app_config(CONFIG_KEY, {}) or {})
    downloads = _root() / "downloads"; downloads.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix="gamesourcehub-", suffix=".zip", dir=str(downloads)); os.close(fd)
    tmp = Path(temp_name)
    try:
        size, sha = _download(str(latest["asset_url"]), tmp, settings)
        digest = str(latest.get("asset_digest") or "").strip().lower()
        if digest.startswith("sha256:") and digest.split(":", 1)[1] != sha:
            raise ValueError("SHA-256 de l'asset Gitea invalide")
        with zipfile.ZipFile(tmp) as zf:
            prefix = _zip_prefix(zf)
            version = _archive_version(zf, prefix)
            members = _safe_members(zf, prefix)
            if latest.get("latest_version") and version != latest["latest_version"]:
                raise ValueError(f"Version asset ({version}) différente de la release ({latest['latest_version']})")
            target = _root() / "releases" / version
            stage = target.with_name(target.name + ".staging")
            shutil.rmtree(stage, ignore_errors=True); stage.mkdir(parents=True, exist_ok=True)
            for info, rel in members:
                dest = stage.joinpath(*rel.parts)
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, dest.open("wb") as dst:
                    shutil.copyfileobj(src, dst, length=256 * 1024)
            if not (stage / "app" / "main.py").is_file() or not (stage / "app" / "__init__.py").is_file():
                raise ValueError("Archive extraite incomplète")
            shutil.rmtree(target, ignore_errors=True)
            os.replace(stage, target)
        requires_rebuild = _requirements_text(target) != _requirements_text(CODE_ROOT)
        manifest = {
            "version": version, "path": str(target), "downloaded_at": time.time(),
            "sha256": sha, "size_bytes": size, "tag": latest.get("tag"),
            "asset_name": latest.get("asset_name"), "requires_rebuild": requires_rebuild,
            "launcher_update": _launcher_update(target),
        }
        _atomic_json(_manifest_path(), manifest)
        return {"ok": True, "staged": manifest, "latest": latest}
    finally:
        try: tmp.unlink(missing_ok=True)
        except OSError: pass


def status() -> dict[str, Any]:
    staged = _safe_read_json(_manifest_path(), {})
    active = _safe_read_json(_active_path(), {})
    staged_newer = bool(staged and _version_tuple(str(staged.get("version") or "")) > _version_tuple(__version__))
    return {
        "current_version": __version__, "enabled": _enabled(), "bootstrap_managed": _managed(),
        "settings": get_settings(safe=True), "staged": staged or None, "active": active or None,
        "staged_newer": staged_newer,
        "can_apply": bool(_enabled() and _managed() and staged_newer and not staged.get("requires_rebuild")),
    }


def apply_staged() -> dict[str, Any]:
    if not _enabled():
        raise RuntimeError("Mise à jour distante désactivée: définis GSH_SELF_UPDATE_ENABLED=1")
    if not _managed():
        raise RuntimeError("Cette instance n'est pas lancée par bootstrap.py; redéploie une fois la v0.1.176")
    staged = _safe_read_json(_manifest_path(), {})
    if not staged or not Path(str(staged.get("path") or "")).is_dir():
        raise RuntimeError("Aucune release téléchargée")
    if staged.get("requires_rebuild"):
        raise RuntimeError("Cette release change requirements.txt: rebuild Docker requis")
    staged_version = str(staged.get("version") or "")
    if _version_tuple(staged_version) <= _version_tuple(__version__):
        raise RuntimeError(
            f"La release préparée {staged_version or '?'} n'est pas plus récente que la version active {__version__}; utilise Rollback pour revenir en arrière"
        )
    releases_root = (_root() / "releases").resolve()
    target = Path(str(staged["path"])).resolve()
    try: target.relative_to(releases_root)
    except ValueError as exc: raise RuntimeError("Chemin de release staged invalide") from exc
    old = _safe_read_json(_active_path(), {})
    previous = {"version": __version__, "path": str(old.get("path") or "")} if old else {"version": __version__, "path": ""}
    active = {"version": staged["version"], "path": str(target), "activated_at": time.time(), "previous": previous}
    _atomic_json(_active_path(), active)
    _restart_path().write_text(json.dumps({"reason": "self_update", "version": staged["version"], "at": time.time()}), encoding="utf-8")
    return {"ok": True, "restart_requested": True, "active": active}


def rollback() -> dict[str, Any]:
    if not _enabled() or not _managed():
        raise RuntimeError("Rollback distant indisponible sur cette instance")
    active = _safe_read_json(_active_path(), {})
    previous = active.get("previous") if isinstance(active, dict) else None
    if not isinstance(previous, dict):
        raise RuntimeError("Aucune version précédente enregistrée")
    path = str(previous.get("path") or "")
    if path:
        prev_path = Path(path).resolve()
        try: prev_path.relative_to((_root() / "releases").resolve())
        except ValueError as exc: raise RuntimeError("Chemin de rollback invalide") from exc
        if not (prev_path / "app" / "main.py").is_file():
            raise RuntimeError("Version précédente absente du cache")
        _atomic_json(_active_path(), {"version": previous.get("version"), "path": str(prev_path), "activated_at": time.time(), "previous": {"version": __version__, "path": str(active.get("path") or "")}})
    else:
        _active_path().unlink(missing_ok=True)
    _restart_path().write_text(json.dumps({"reason": "rollback", "at": time.time()}), encoding="utf-8")
    return {"ok": True, "restart_requested": True, "target": previous}
