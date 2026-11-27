"""Deterministic host-service supervision for agent work.

Services are human-authored project infrastructure contracts.  Workers never get
unrestricted host administration: the harness checks health and may run only the
explicit argv stored in ``.agent-tracker.json``.  A healthy service is reused, a
failed start is bounded, and managed-process identity/log metadata survives a UI
restart under ``runs/services``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from . import cancellation
from .commands import command_env, resolve_argv, run_bounded


ROOT = Path(__file__).resolve().parent.parent
STATE_ROOT = ROOT / "runs" / "services"
SERVICE_MODES = {"oneshot", "process"}
_SERVICE_KEYS = {
    "id", "start", "check", "mode", "auto_start", "required",
    "startup_timeout", "check_timeout",
}
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}
_ID = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")
_CACHE: dict[str, tuple[float, list[dict]]] = {}
_CACHE_LOCK = threading.Lock()
_START_LOCKS: dict[tuple[str, str], threading.Lock] = {}
_LOCKS_LOCK = threading.Lock()


@dataclass(frozen=True)
class ServiceSpec:
    id: str
    start: tuple[str, ...]
    check: dict
    mode: str = "oneshot"
    auto_start: bool = False
    required: bool = True
    startup_timeout: int = 90
    check_timeout: int = 5

    def public(self) -> dict:
        value = asdict(self)
        value["start"] = list(self.start)
        return value


class ServiceFailure(RuntimeError):
    """A typed host/environment failure that must not consume model retries."""

    def __init__(self, code: str, service_id: str, detail: str):
        self.code = code
        self.service_id = service_id
        self.detail = detail.strip()
        super().__init__(f"[{code}] service {service_id}: {self.detail}")


def classify_failure(text: str | None, default: str = "service_unavailable") -> str:
    value = (text or "").lower()
    if any(x in value for x in ("permission denied", "access is denied", "not approved",
                                "operation not permitted", "eperm", "winerror 5")):
        return "host_permission"
    if any(x in value for x in ("address already in use", "eaddrinuse", "port conflict")):
        return "port_conflict"
    if any(x in value for x in ("command not found", "file not found", "cannot find the file",
                                "is not recognized")):
        return "tool_missing"
    if "timed out" in value or "timeout" in value:
        return "service_timeout"
    if any(x in value for x in ("unrecognized key", "unknown key", "schema", "config_version")):
        return "configuration_schema"
    return default


def _argv(value, field: str) -> tuple[str, ...]:
    if not (isinstance(value, list) and value and all(isinstance(x, str) and x for x in value)):
        raise ValueError(f"services.{field} must be a non-empty string array")
    return tuple(value)


def _check(value, service_id: str) -> dict:
    if isinstance(value, list):
        return {"command": list(_argv(value, f"{service_id}.check"))}
    if not isinstance(value, dict) or len(value) != 1:
        raise ValueError(
            f"service {service_id}.check must contain exactly one of command, tcp or http")
    kind, target = next(iter(value.items()))
    if kind == "command":
        return {kind: list(_argv(target, f"{service_id}.check.command"))}
    if kind == "tcp":
        if not isinstance(target, dict):
            raise ValueError(f"service {service_id}.check.tcp must be an object")
        host = str(target.get("host") or "127.0.0.1").strip().lower()
        port = target.get("port")
        if host not in _LOOPBACK or not isinstance(port, int) or not 1 <= port <= 65535:
            raise ValueError(
                f"service {service_id}.check.tcp requires a loopback host and port 1-65535")
        return {kind: {"host": host, "port": port}}
    if kind == "http":
        if not isinstance(target, str):
            raise ValueError(f"service {service_id}.check.http must be a URL string")
        parsed = urlparse(target)
        if parsed.scheme not in ("http", "https") or (parsed.hostname or "").lower() not in _LOOPBACK:
            raise ValueError(f"service {service_id}.check.http must use a loopback HTTP(S) URL")
        return {kind: target}
    raise ValueError(f"service {service_id}.check has unsupported kind {kind!r}")


def parse(raw: object) -> tuple[ServiceSpec, ...]:
    if raw in (None, []):
        return ()
    if not isinstance(raw, list):
        raise ValueError("services must be an array")
    out, seen = [], set()
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"services[{index}] must be an object")
        unknown = sorted(set(item) - _SERVICE_KEYS)
        if unknown:
            raise ValueError(f"service {item.get('id', index)} has unrecognized key(s): "
                             + ", ".join(unknown))
        sid = str(item.get("id") or "").strip().lower()
        if not _ID.fullmatch(sid):
            raise ValueError(f"services[{index}].id must match {_ID.pattern}")
        if sid in seen:
            raise ValueError(f"duplicate service id: {sid}")
        seen.add(sid)
        mode = str(item.get("mode") or "oneshot").strip().lower()
        if mode not in SERVICE_MODES:
            raise ValueError(f"service {sid}.mode must be one of: {', '.join(sorted(SERVICE_MODES))}")
        start = _argv(item.get("start"), f"{sid}.start")
        startup_timeout = item.get("startup_timeout", 90)
        check_timeout = item.get("check_timeout", 5)
        if not isinstance(startup_timeout, int) or not 5 <= startup_timeout <= 900:
            raise ValueError(f"service {sid}.startup_timeout must be 5-900 seconds")
        if not isinstance(check_timeout, int) or not 1 <= check_timeout <= 60:
            raise ValueError(f"service {sid}.check_timeout must be 1-60 seconds")
        out.append(ServiceSpec(
            sid, start, _check(item.get("check"), sid), mode,
            bool(item.get("auto_start", False)), bool(item.get("required", True)),
            startup_timeout, check_timeout,
        ))
    return tuple(out)


def _state_path(root: Path) -> Path:
    digest = hashlib.sha256(str(root.resolve()).lower().encode()).hexdigest()[:12]
    return STATE_ROOT / f"{root.name[:30]}-{digest}.json"


def _load_state(root: Path) -> dict:
    path = _state_path(root)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_state(root: Path, state: dict) -> None:
    STATE_ROOT.mkdir(parents=True, exist_ok=True)
    path = _state_path(root)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    temp.replace(path)


def _tail(path: Path, limit: int = 1500) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[-limit:]
    except OSError:
        return ""


def _health(spec: ServiceSpec, root: Path) -> dict:
    checked = datetime.now(timezone.utc).isoformat()
    try:
        if "command" in spec.check:
            argv = resolve_argv(spec.check["command"], root)
            result = run_bounded(argv, cwd=root, timeout=spec.check_timeout,
                                 env=command_env())
            healthy = result.returncode == 0
            detail = (result.stdout + result.stderr)[-1000:] or f"exit {result.returncode}"
        elif "tcp" in spec.check:
            target = spec.check["tcp"]
            with socket.create_connection((target["host"], target["port"]),
                                          timeout=spec.check_timeout):
                pass
            healthy, detail = True, f"tcp {target['host']}:{target['port']} accepted"
        else:
            url = spec.check["http"]
            request = urllib.request.Request(url, headers={"User-Agent": "agent-tracker-health/1"})
            with urllib.request.urlopen(request, timeout=spec.check_timeout) as response:
                status = int(response.status)
            healthy, detail = 200 <= status < 400, f"http {status} from {url}"
    except subprocess.TimeoutExpired:
        healthy, detail = False, f"health check timed out after {spec.check_timeout}s"
    except (OSError, urllib.error.URLError, ValueError) as exc:
        healthy, detail = False, f"{type(exc).__name__}: {exc}"
    saved = (_load_state(root).get("services") or {}).get(spec.id) or {}
    return {
        "id": spec.id, "healthy": healthy,
        "code": None if healthy else classify_failure(detail),
        "detail": detail.strip(), "checked_at": checked,
        "mode": spec.mode, "auto_start": spec.auto_start, "required": spec.required,
        **({"pid": saved["pid"]} if saved.get("pid") else {}),
        **({"log": saved["log"]} if saved.get("log") else {}),
    }


def status(root: str | Path, specs: tuple[ServiceSpec, ...] | None = None,
           *, max_age: float = 3.0) -> list[dict]:
    folder = Path(root).expanduser().resolve()
    specs = specs if specs is not None else load(folder)
    key, now = str(folder).lower(), time.monotonic()
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
        if cached and now - cached[0] <= max_age:
            return [dict(item) for item in cached[1]]
    result = [_health(spec, folder) for spec in specs]
    with _CACHE_LOCK:
        _CACHE[key] = (now, result)
    return [dict(item) for item in result]


def _invalidate(root: Path) -> None:
    with _CACHE_LOCK:
        _CACHE.pop(str(root.resolve()).lower(), None)


def _lock(root: Path, service_id: str) -> threading.Lock:
    key = (str(root.resolve()).lower(), service_id)
    with _LOCKS_LOCK:
        return _START_LOCKS.setdefault(key, threading.Lock())


def _start(spec: ServiceSpec, root: Path) -> subprocess.Popen | None:
    argv = resolve_argv(spec.start, root)
    if spec.mode == "oneshot":
        result = run_bounded(argv, cwd=root, timeout=spec.startup_timeout,
                             env=command_env())
        if result.returncode != 0:
            detail = (result.stdout + result.stderr)[-1500:] or f"exit {result.returncode}"
            raise ServiceFailure(classify_failure(detail), spec.id,
                                 f"start command failed: {detail}")
        return None

    state = _load_state(root)
    log_dir = STATE_ROOT / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log = log_dir / f"{_state_path(root).stem}-{spec.id}.log"
    creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    with open(log, "a", encoding="utf-8") as handle:
        handle.write(f"\n[{datetime.now(timezone.utc).isoformat()}] starting: {' '.join(spec.start)}\n")
        handle.flush()
        proc = subprocess.Popen(
            argv, cwd=root, env=command_env(), stdin=subprocess.DEVNULL,
            stdout=handle, stderr=subprocess.STDOUT, text=True,
            creationflags=creationflags, start_new_session=os.name != "nt",
        )
    services = dict(state.get("services") or {})
    services[spec.id] = {
        "pid": proc.pid, "log": str(log), "command": list(spec.start),
        "started_at": datetime.now(timezone.utc).isoformat(),
    }
    _save_state(root, {"root": str(root), "services": services})
    return proc


def ensure(root: str | Path, spec: ServiceSpec) -> dict:
    folder = Path(root).expanduser().resolve()
    with _lock(folder, spec.id):
        current = _health(spec, folder)
        if current["healthy"]:
            return current
        proc = None
        try:
            proc = _start(spec, folder)
        except ServiceFailure:
            raise
        except subprocess.TimeoutExpired as exc:
            raise ServiceFailure("service_timeout", spec.id,
                                 f"start command timed out after {exc.timeout}s") from exc
        except (OSError, ValueError) as exc:
            detail = f"{type(exc).__name__}: {exc}"
            raise ServiceFailure(classify_failure(detail), spec.id, detail) from exc

        deadline, delay, last = time.monotonic() + spec.startup_timeout, 0.15, current
        while time.monotonic() < deadline:
            if proc is not None and proc.poll() is not None:
                log = Path((_load_state(folder).get("services") or {}).get(spec.id, {}).get("log", ""))
                detail = f"managed process exited with code {proc.returncode}. {_tail(log)}"
                raise ServiceFailure(classify_failure(detail), spec.id, detail)
            time.sleep(delay)
            delay = min(1.5, delay * 1.7)
            last = _health(spec, folder)
            if last["healthy"]:
                _invalidate(folder)
                return last
        if proc is not None and proc.poll() is None:
            cancellation.kill_tree(proc)
        detail = f"not ready after {spec.startup_timeout}s: {last.get('detail', '')}"
        raise ServiceFailure(classify_failure(detail, "service_timeout"), spec.id, detail)


def admit(root: str | Path, specs: tuple[ServiceSpec, ...] | None = None) -> list[dict]:
    """Make required services healthy before any model worker is dispatched."""
    folder = Path(root).expanduser().resolve()
    specs = specs if specs is not None else load(folder)
    results = []
    for spec in specs:
        current = _health(spec, folder)
        if current["healthy"]:
            results.append(current)
            continue
        if not spec.required:
            results.append(current)
            continue
        if not spec.auto_start:
            raise ServiceFailure(current["code"] or "service_unavailable", spec.id,
                                 current["detail"] + "; auto_start is disabled")
        results.append(ensure(folder, spec))
    _invalidate(folder)
    return results


def start_all(root: str | Path) -> list[dict]:
    """Human-triggered start of every unhealthy configured service."""
    folder = Path(root).expanduser().resolve()
    specs = load(folder)
    if not specs:
        raise ServiceFailure("configuration_schema", "environment",
                             "no services are declared in .agent-tracker.json")
    results = []
    for spec in specs:
        current = _health(spec, folder)
        results.append(current if current["healthy"] else ensure(folder, spec))
    _invalidate(folder)
    return results


def load(root: str | Path) -> tuple[ServiceSpec, ...]:
    folder = Path(root).expanduser().resolve()
    path = folder / ".agent-tracker.json"
    if not path.exists():
        return ()
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read {path}: {exc}") from exc
    return parse(config.get("services") if isinstance(config, dict) else None)


def environment(root: str | Path) -> dict:
    folder = Path(root).expanduser().resolve()
    try:
        specs = load(folder)
        items = status(folder, specs)
        return {"repo": str(folder), "configured": bool(specs), "healthy": all(
            item["healthy"] or not item["required"] for item in items), "services": items}
    except (OSError, ValueError) as exc:
        return {"repo": str(folder), "configured": True, "healthy": False,
                "code": "configuration_schema", "error": str(exc), "services": []}
