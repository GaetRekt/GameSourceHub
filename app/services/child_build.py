"""Run a large build in a child process and give its memory back to the system (0.1.445).

0.1.379 moved the ROM export into a child process: its 2.5 GiB peak used to leave 750 MiB
to 1 GiB of fragmented heap in the server process. The PC catalogue rebuild and the console
snapshot still ran in the server process; on 22 December 2026 the server kept 1.6 GB at rest
(``malloc_trim`` gave back 25 MB), and a build peak added to it in one process: when the
container went over its limit, the kernel killed the server itself (19 December).

``run()`` starts a fresh Python process that imports the code, calls one function and
writes its JSON result to a file. The calling thread waits, keeps its locks and receives
the child's events (progress, diagnostics) on its own thread, as the in-process build used
to call them. The child asks the kernel to be chosen first on a memory overflow
(``oom_score_adj`` 1000): an overflow ends that build, which is retried, and not the server.
It also ends itself when the server process goes away, so an orphan never publishes files
after a restart.

Callers keep their in-process path: ``ChildUnavailable`` means the child could not be
started, and their environment variable set to ``0`` turns the child off. Under pytest the
build stays in the test process unless the variable is set.
"""
from __future__ import annotations

import json
import os
import queue
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

_FALSE = {"0", "false", "no", "off"}
POLL_SECONDS = 0.2
STOP_GRACE_SECONDS = 30.0


class ChildUnavailable(Exception):
    """The child process could not be started: the caller builds in its own process."""


class ChildCancelled(BaseException):
    """Raised in the child at its next progress event once the server cancelled the build."""


class ChildBuildError(RuntimeError):
    """A child failed with an exception type the caller did not list."""

    def __init__(self, message: str, *, child_type: str = ""):
        super().__init__(message)
        self.child_type = child_type


# Exception types rebuilt with the same type and message in the parent. Anything else
# becomes ``ChildBuildError("Type: message")``.
_KNOWN_EXCEPTIONS: dict[str, type[BaseException]] = {
    cls.__name__: cls for cls in (
        RuntimeError, ValueError, TypeError, OSError, FileNotFoundError, PermissionError,
        IsADirectoryError, NotADirectoryError, TimeoutError, MemoryError,
        sqlite3.Error, sqlite3.DatabaseError, sqlite3.OperationalError, sqlite3.IntegrityError,
    )
}


class CrossProcessRLock:
    """A re-entrant thread lock that also holds an exclusive ``flock`` on a file.

    The threads of one process wait on the thread lock as before; a child process doing the
    same final writes takes the same file lock, so its writes and the server's never
    interleave. The file lock is released by the kernel if its holder dies. When the file
    cannot be locked (unsupported filesystem, unwritable folder), only the thread lock is
    held and ``cross_process`` stays False: callers then keep the build in their process."""

    def __init__(self, path: Callable[[], Path]):
        self._path = path
        self._lock = threading.RLock()
        self._depth = 0
        self._handle = None
        self.cross_process = False

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        if not self._lock.acquire(blocking, timeout):
            return False
        if self._depth == 0:
            self._handle = None
            self.cross_process = False
            try:
                import fcntl
                target = Path(self._path())
                target.parent.mkdir(parents=True, exist_ok=True)
                handle = open(target, "a+b")
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                except OSError:
                    handle.close()
                    raise
                self._handle = handle
                self.cross_process = True
            except Exception:
                pass
        self._depth += 1
        return True

    def release(self) -> None:
        self._depth -= 1
        if self._depth == 0 and self._handle is not None:
            handle, self._handle = self._handle, None
            try:
                handle.close()  # closing the descriptor releases the flock
            except OSError:
                pass
        self._lock.release()

    def __enter__(self) -> "CrossProcessRLock":
        self.acquire()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.release()


def enabled(variable: str) -> bool:
    """True when the build of ``variable`` (for example ``GSH_UNIFIED_ISOLATED``) runs in a child."""
    if os.getenv("PYTEST_CURRENT_TEST") and os.getenv(variable) is None:
        return False
    return os.getenv(variable, "1").strip().casefold() not in _FALSE


def prefer_oom_kill() -> None:
    """Ask the kernel to kill this process first on a memory overflow.

    An unprivileged process may raise its own value. The server keeps its own (0)."""
    try:
        with open("/proc/self/oom_score_adj", "w", encoding="ascii") as handle:
            handle.write("1000")
    except OSError:
        pass


def _die_with_parent(parent_pid: int) -> None:
    """SIGTERM when the thread that started this process ends (Linux), then check it is still there."""
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        libc.prctl(1, int(signal.SIGTERM), 0, 0, 0)  # PR_SET_PDEATHSIG
    except Exception:
        pass
    if parent_pid and os.getppid() != parent_pid:
        os._exit(143)  # the server already went away between fork and prctl


def _stop_on_sigterm() -> None:
    # The build's ``finally`` blocks run (temporary files removed) instead of a bare exit.
    def handler(signum, frame):
        raise SystemExit(143)
    try:
        signal.signal(signal.SIGTERM, handler)
    except (ValueError, OSError):
        pass


def _resolve(entry: str) -> Callable[..., Any]:
    module_name, _, function_name = entry.partition(":")
    import importlib
    return getattr(importlib.import_module(module_name), function_name)


def _json_default(value: Any) -> Any:
    if isinstance(value, (set, frozenset, tuple)):
        return list(value)
    if isinstance(value, Path):
        return str(value)
    return str(value)


def child_main(spec_path: str) -> None:
    """Entry point of the child (``python -c``). Never returns: the process exits here."""
    spec = json.loads(Path(spec_path).read_text(encoding="utf-8"))
    _die_with_parent(int(spec.get("parent") or 0))
    prefer_oom_kill()
    _stop_on_sigterm()
    channel = None
    lock = threading.Lock()
    if spec.get("events_fd") is not None:
        channel = os.fdopen(int(spec["events_fd"]), "w", encoding="utf-8", buffering=1)

    cancel_path = spec.get("cancel")

    def emit(event: dict[str, Any]) -> None:
        if channel is None:
            return
        # A progress event is a cancellation point, as the progress callback was when the
        # build ran in the server: the build stops there instead of at a random moment.
        if cancel_path and isinstance(event, dict) and event.get("kind") == "progress" and os.path.exists(cancel_path):
            raise ChildCancelled()
        line = json.dumps(event, ensure_ascii=False, separators=(",", ":"), default=_json_default)
        with lock:
            channel.write(line + "\n")

    try:
        outcome = {"status": "ok", "value": _resolve(spec["entry"])(spec.get("params") or {}, emit)}
    except BaseException as exc:
        outcome = {"status": "error", "type": type(exc).__name__, "message": str(exc)[:4000],
                   "bases": [cls.__name__ for cls in type(exc).__mro__[1:]]}
    try:
        if channel is not None:
            with lock:
                channel.close()
    except OSError:
        pass
    code = 0
    try:
        text = json.dumps(outcome, ensure_ascii=False, default=_json_default)
    except (TypeError, ValueError) as exc:
        text = json.dumps({"status": "error", "type": "ChildBuildError", "message": f"résultat illisible: {exc}"[:4000]})
    try:
        tmp = Path(spec["result"] + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, spec["result"])
    except OSError:
        code = 1
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            pass
    # No wait for background threads of the build (samplers, pools): their work is done.
    os._exit(code)


def _reader(fd: int, out: "queue.Queue[Any]") -> None:
    try:
        with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as stream:
            for line in stream:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.put(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    finally:
        out.put(StopIteration)


def _coalesced(events: list[Any]) -> list[Any]:
    """Keep every event, except a progress event followed by another one of the same phase."""
    kept: list[Any] = []
    for event in events:
        if (isinstance(event, dict) and event.get("kind") == "progress" and kept
                and isinstance(kept[-1], dict) and kept[-1].get("kind") == "progress"
                and (kept[-1].get("value") or {}).get("phase") == (event.get("value") or {}).get("phase")):
            kept[-1] = event
        else:
            kept.append(event)
    return kept


def _stop(process: subprocess.Popen, grace: float) -> None:
    if process.poll() is not None:
        return
    try:
        process.terminate()
        process.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
    except OSError:
        pass


_SUBCLASSES: dict[tuple[str, type[BaseException]], type[BaseException]] = {}


def _exception(outcome: dict[str, Any], exceptions: dict[str, type[BaseException]]) -> BaseException:
    """The child's exception, same type name and message. A type not listed here (for example
    ``JSONDecodeError``) comes back as a class of that name derived from its nearest listed
    base (``ValueError``), so ``except`` clauses and logged names stay what they were."""
    name = str(outcome.get("type") or "")
    message = str(outcome.get("message") or "")
    known = {**_KNOWN_EXCEPTIONS, **exceptions}
    cls = known.get(name)
    if cls is None:
        base = next((known[b] for b in outcome.get("bases") or [] if b in known), None)
        if base is not None and name.isidentifier():
            cls = _SUBCLASSES.get((name, base))
            if cls is None:
                cls = _SUBCLASSES.setdefault((name, base), type(name, (base,), {"child_type": name}))
    if cls is not None:
        try:
            return cls(message)
        except Exception:
            pass
    return ChildBuildError(f"{name}: {message}" if name else (message or "échec du processus enfant"), child_type=name)


def run(entry: str, params: dict[str, Any], *, label: str,
        on_event: Callable[[Any], None] | None = None,
        exceptions: dict[str, type[BaseException]] | None = None,
        poll_seconds: float = POLL_SECONDS, stop_grace_seconds: float = STOP_GRACE_SECONDS) -> dict[str, Any]:
    """Run ``entry`` (``"module:function"``, called as ``function(params, emit)``) in a child.

    Returns ``{"value": …, "pid": …, "exitCode": …, "seconds": …}``. Events the child
    emits are given to ``on_event`` on the calling thread; an exception raised there stops
    the child at its next progress event (SIGTERM after ``stop_grace_seconds``, then SIGKILL)
    and is raised here; when the child still ended with a result (no progress event came
    after the cancellation), that result is on the exception as ``child_result``. A
    failure in the child is raised with its type and message (see ``_exception``); a child
    that ends without a result raises ``RuntimeError``."""
    code_root = Path(__file__).resolve().parents[2]
    started = time.monotonic()
    try:
        workdir = tempfile.TemporaryDirectory(prefix="gsh-child-")
    except OSError as exc:
        raise ChildUnavailable(str(exc)) from exc
    with workdir as tmp:
        spec_path = Path(tmp) / "spec.json"
        result_path = Path(tmp) / "result.json"
        read_fd = write_fd = None
        if on_event is not None:
            try:
                read_fd, write_fd = os.pipe()
            except OSError as exc:
                raise ChildUnavailable(str(exc)) from exc
        cancel_path = Path(tmp) / "cancel"
        spec = {"entry": entry, "params": params, "result": str(result_path), "parent": os.getpid(),
                "events_fd": write_fd, "cancel": str(cancel_path)}
        try:
            spec_path.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
        except (OSError, TypeError, ValueError) as exc:
            for fd in (read_fd, write_fd):
                if fd is not None:
                    os.close(fd)
            raise ChildUnavailable(str(exc)) from exc
        command = [sys.executable, "-c",
                   "import sys;from app.services.child_build import child_main;child_main(sys.argv[1])", str(spec_path)]
        env = {**os.environ, "PYTHONPATH": os.pathsep.join(x for x in (str(code_root), os.environ.get("PYTHONPATH", "")) if x)}
        try:
            process = subprocess.Popen(command, cwd=str(code_root), env=env, stdin=subprocess.DEVNULL,
                                       pass_fds=(write_fd,) if write_fd is not None else ())
        except OSError as exc:
            for fd in (read_fd, write_fd):
                if fd is not None:
                    os.close(fd)
            raise ChildUnavailable(str(exc)) from exc
        events: "queue.Queue[Any]" = queue.Queue()
        reader = None
        if write_fd is not None:
            os.close(write_fd)  # only the child writes: its exit closes the channel
            reader = threading.Thread(target=_reader, args=(read_fd, events), name="gsh-child-events", daemon=True)
            reader.start()

        def deliver() -> None:
            pending = []
            while True:
                try:
                    event = events.get_nowait()
                except queue.Empty:
                    break
                if event is not StopIteration:
                    pending.append(event)
            for event in _coalesced(pending):
                on_event(event)

        try:
            while True:
                try:
                    process.wait(timeout=poll_seconds)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if on_event is not None:
                    deliver()
            if reader is not None:
                reader.join(timeout=30)
            if on_event is not None:
                deliver()
        except BaseException as cancel:
            # Cancelled from an event: the child stops at its next progress event, or is
            # terminated after the grace delay.
            try:
                cancel_path.write_text("1", encoding="ascii")
                process.wait(timeout=stop_grace_seconds)
            except (OSError, subprocess.TimeoutExpired):
                pass
            _stop(process, stop_grace_seconds)
            # A cancellation that came after the child's last progress event did not stop
            # it: the build finished (and published). The caller sees that result on the
            # exception (``child_result``, same shape as the return value of ``run``).
            try:
                late = json.loads(result_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                late = None
            if isinstance(late, dict) and late.get("status") == "ok":
                try:
                    cancel.child_result = {"value": late.get("value"), "pid": process.pid,
                                           "exitCode": process.returncode,
                                           "seconds": round(time.monotonic() - started, 1)}
                except Exception:
                    pass
            raise
        try:
            outcome = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            outcome = None
    seconds = round(time.monotonic() - started, 1)
    if not isinstance(outcome, dict):
        hint = " (tué par le système, probablement faute de mémoire)" if process.returncode in (-9, 137) else ""
        print(f"[GameSourceHub] ⚠️ {label} : processus enfant terminé sans résultat, code {process.returncode}{hint}.", flush=True)
        raise RuntimeError(f"{label} : processus interrompu (code {process.returncode})")
    if outcome.get("status") != "ok":
        raise _exception(outcome, dict(exceptions or {}))
    return {"value": outcome.get("value"), "pid": process.pid, "exitCode": process.returncode, "seconds": seconds}
