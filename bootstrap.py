#!/usr/bin/env python3
"""Tiny persistent runtime bootstrap for safe UI-driven GameSourceHub updates.

The immutable container/base install keeps this launcher. Update archives live in the
persistent data volume; an active release only overrides Python/static/legacy code.
State (data/exports) always stays rooted at the base installation.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

BASE_ROOT = Path(__file__).resolve().parent
STATE_ROOT = Path(os.getenv("GSH_ROOT") or BASE_ROOT).resolve()
UPDATE_ROOT = STATE_ROOT / "data" / "self-update"
ACTIVE = UPDATE_ROOT / "active.json"
RESTART = UPDATE_ROOT / "restart.request"
RELEASES = UPDATE_ROOT / "releases"


def read_json(path: Path):
    try: return json.loads(path.read_text(encoding="utf-8"))
    except Exception: return {}


def valid_release(path: str) -> Path | None:
    if not path: return None
    try:
        p = Path(path).resolve(); p.relative_to(RELEASES.resolve())
    except (OSError, ValueError): return None
    return p if (p / "app" / "main.py").is_file() else None


def select_root() -> tuple[Path, dict]:
    meta = read_json(ACTIVE)
    active = valid_release(str(meta.get("path") or "")) if isinstance(meta, dict) else None
    return (active or BASE_ROOT), (meta if active else {})


def env_for(root: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["GSH_ROOT"] = str(STATE_ROOT)
    env["GSH_BOOTSTRAP_MANAGED"] = "1"
    # v0.1.182: lets the updater tell when a staged release ships a newer launcher.
    env["GSH_BOOTSTRAP_PATH"] = str(Path(__file__).resolve())
    old = str(env.get("PYTHONPATH") or "")
    env["PYTHONPATH"] = str(root) + (os.pathsep + old if old else "")
    return env


def terminate(proc: subprocess.Popen) -> None:
    if proc.poll() is not None: return
    proc.terminate()
    try: proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        proc.kill(); proc.wait(timeout=5)


def rollback_after_failed_start(meta: dict) -> bool:
    prev = meta.get("previous") if isinstance(meta, dict) else None
    if not isinstance(prev, dict): return False
    path = str(prev.get("path") or "")
    if path and not valid_release(path): return False
    try:
        if path:
            ACTIVE.write_text(json.dumps({"version": prev.get("version"), "path": path, "activated_at": time.time(), "previous": {}}), encoding="utf-8")
        else:
            ACTIVE.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def _run_as() -> tuple[int, int] | None:
    """The user the server must run as: ``GSH_RUN_AS=uid:gid``, read only when started as root.

    0.1.395. The image sets ``10001:10001``; ``0:0`` (or nothing) keeps root. A container
    started with ``user:`` in Compose is already unprivileged: nothing to do."""
    raw = str(os.getenv("GSH_RUN_AS") or "").strip()
    if not raw or not hasattr(os, "geteuid") or os.geteuid() != 0:
        return None
    uid, _, gid = raw.partition(":")
    try:
        target = int(uid), int(gid or uid)
    except ValueError:
        print(f"[GameSourceHub bootstrap] GSH_RUN_AS={raw!r} is not uid:gid; staying root", flush=True)
        return None
    if target[0] <= 0 or target[1] <= 0:
        return None
    return target


def _give(path: str, uid: int, gid: int) -> int:
    try:
        st = os.lstat(path)
        if st.st_uid == uid and st.st_gid == gid:
            return 0
        os.lchown(path, uid, gid)
        return 1
    except FileNotFoundError:
        return 0  # removed meanwhile


def _own(folders: list[Path], uid: int, gid: int) -> int:
    """Give the state folders to the server user. Returns how many entries changed owner.

    Data written by earlier versions belongs to root. Links are not followed: the link
    itself changes owner, never what it points to. Any refusal is raised so that the
    caller stays root."""
    changed = 0
    for top in folders:
        top = top.resolve()  # the state folder itself may be a link chosen by the administrator
        if not top.is_dir():
            continue
        for folder, dirs, files in os.walk(top, followlinks=False):
            changed += _give(folder, uid, gid)
            for name in files:
                changed += _give(os.path.join(folder, name), uid, gid)
            for name in dirs:  # a linked folder is listed here and never entered
                path = os.path.join(folder, name)
                if os.path.islink(path):
                    changed += _give(path, uid, gid)
    return changed


def _account(uid: int) -> tuple[str, str]:
    """Name and home of the server user; a user unknown to the image gets /tmp as home."""
    try:
        import pwd
        entry = pwd.getpwuid(uid)
        if entry.pw_dir and os.path.isdir(entry.pw_dir):
            return entry.pw_name, entry.pw_dir
        return entry.pw_name, "/tmp"
    except (ImportError, KeyError):
        return "", "/tmp"


def drop_privileges() -> str:
    """Leave root before the server starts. Returns what was done, for the log and the tests.

    Order matters: the state folders change owner first, while it is still allowed; if
    that fails (read-only volume, a file system that refuses it), nothing is dropped and
    the server runs as before rather than without access to its own data."""
    target = _run_as()
    if target is None:
        return "unchanged"
    uid, gid = target
    name, home = _account(uid)  # read while the password file is certainly readable
    started = time.monotonic()
    try:
        for folder in (STATE_ROOT / "data", STATE_ROOT / "exports"):
            folder.mkdir(parents=True, exist_ok=True)
        changed = _own([STATE_ROOT / "data", STATE_ROOT / "exports"], uid, gid)
    except OSError as exc:
        print(f"[GameSourceHub bootstrap] cannot give data/ and exports/ to {uid}:{gid} ({exc}); staying root", flush=True)
        return "kept_root"
    try:
        os.setgroups([])
        os.setgid(gid)
        os.setuid(uid)
    except OSError as exc:
        print(f"[GameSourceHub bootstrap] cannot switch to {uid}:{gid} ({exc}); staying root", flush=True)
        return "kept_root"
    os.environ["HOME"] = home
    for key in ("USER", "LOGNAME"):
        if name:
            os.environ[key] = name
        else:
            os.environ.pop(key, None)
    print(f"[GameSourceHub bootstrap] running as {uid}:{gid}, home {home}; "
          f"{changed} entries changed owner in {time.monotonic() - started:.1f} s", flush=True)
    return "dropped"


_STOP = {"requested": False, "proc": None}


def _forward_stop(signum, _frame) -> None:
    """v0.1.182: docker stop / systemctl stop reach uvicorn.

    As PID 1 a process ignores SIGTERM unless it installs a handler, and as a plain
    process the default action killed the bootstrap and orphaned uvicorn: the server kept
    the port and its lifespan shutdown never ran. The signal is forwarded to the server,
    which stops gracefully, then the bootstrap exits."""
    _STOP["requested"] = True
    proc = _STOP.get("proc")
    if proc is not None and proc.poll() is None:
        try: proc.send_signal(signal.SIGTERM if signum == signal.SIGHUP else signum)
        except OSError: pass


def main() -> int:
    drop_privileges()
    port = str(os.getenv("PORT") or "8787")
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, _forward_stop)
    while True:
        if _STOP["requested"]:
            return 0  # a stop arrived while a restart was being handled
        root, meta = select_root()
        RESTART.unlink(missing_ok=True)
        started = time.monotonic()
        proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", port], cwd=str(root), env=env_for(root))
        _STOP["proc"] = proc
        if _STOP["requested"]:
            _forward_stop(signal.SIGTERM, None)
        while proc.poll() is None:
            if _STOP["requested"]:
                try: proc.wait(timeout=25)
                except subprocess.TimeoutExpired: terminate(proc)
                return 0
            if RESTART.exists():
                terminate(proc)
                RESTART.unlink(missing_ok=True)
                break
            time.sleep(0.75)
        else:
            if _STOP["requested"]:
                return 0
            code = int(proc.returncode or 0)
            # A freshly activated overlay that dies almost immediately is rolled back
            # once to the previous release/base. Ordinary crashes remain visible to the
            # container/service manager instead of causing a hidden restart loop here.
            if meta and time.monotonic() - started < 12 and rollback_after_failed_start(meta):
                print("[GameSourceHub bootstrap] update failed to start; rolling back", flush=True)
                continue
            return code


if __name__ == "__main__":
    raise SystemExit(main())
