"""Project discovery and deterministic, stack-aware build gates.

The tracker must validate the repository it is actually changing.  This module
turns repository markers (or an explicit ``.agent-tracker.json``) into setup and
verification commands shared by the planner, sandbox and UI.
"""

from __future__ import annotations

import json
import os
import re
import shlex
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Iterable

from . import services as service_manager
from . import smoke


CONFIG_NAME = ".agent-tracker.json"
KNOWN_STACKS = {"angular", "astro", "node", "python", "maven", "gradle", "rust", "go"}
_IGNORED = {".git", ".idea", ".astro", ".venv", "venv", "__pycache__",
            "node_modules", "dist", "build", "target"}
_BOOTSTRAP_FILES = {
    "astro": ("package.json",), "angular": ("package.json", "angular.json"),
    "node": ("package.json",), "python": ("pyproject.toml", "requirements.txt"),
    "maven": ("pom.xml",), "gradle": ("build.gradle", "build.gradle.kts"),
    "rust": ("Cargo.toml",), "go": ("go.mod",),
}
_CONFIG_KEYS = {
    "config_version", "stack", "preflight", "setup", "checks", "shared_files",
    "smoke", "services",
}


def _display(argv: Iterable[str]) -> str:
    return " ".join(shlex.quote(str(part)) for part in argv)


def _command(argv: list[str], *, stage: str = "verify", timeout: int = 300) -> dict:
    return {
        "kind": "setup" if stage == "setup" else "command",
        "stage": stage,
        "run": _display(argv),
        "argv": argv,
        "expect": "exit 0",
        "timeout": timeout,
    }


def _configured_command(value, *, stage: str) -> dict:
    """Normalize explicit config commands; arrays avoid shell interpretation."""
    if isinstance(value, list) and value and all(isinstance(x, str) for x in value):
        return _command(value, stage=stage, timeout=900 if stage == "setup" else 600)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{CONFIG_NAME}: {stage} commands must be a string or string array")
    # String commands remain supported for operator-authored configs. Generated
    # profiles always use argv, so model output is never executed through a shell.
    return {
        "kind": "setup" if stage == "setup" else "command",
        "stage": stage,
        "run": value.strip(),
        "expect": "exit 0",
        "timeout": 900 if stage == "setup" else 600,
        "operator_configured": True,
    }


@dataclass(frozen=True)
class ProjectProfile:
    stack: str
    root: Path | None
    setup: tuple[dict, ...] = ()
    checks: tuple[dict, ...] = ()
    shared_files: tuple[str, ...] = ()
    markers: tuple[str, ...] = ()
    configured: bool = False
    # The run-the-app gate (orchestrator/smoke.py), after every check: a green test
    # suite written by the builder does not prove the app starts.
    smoke: dict | None = None
    # Operator-owned infrastructure checks that must pass before any model is
    # dispatched. Examples: a disposable database is reachable, a local service
    # account can create its schema, or the managed preview proxy is available.
    preflight: tuple[dict, ...] = ()
    # Human-authored host/runtime contracts. They are not worker acceptance
    # commands: the deterministic service supervisor owns them before dispatch.
    services: tuple[service_manager.ServiceSpec, ...] = ()

    def acceptance(self) -> list[dict]:
        return [*[dict(item) for item in self.preflight],
                *[dict(item) for item in self.setup],
                *[dict(item) for item in self.checks],
                *([dict(self.smoke)] if self.smoke else []),
                {"kind": "review", "approver": "agent:reviewer"}]

    def facts(self) -> str:
        preflight = ", ".join(item["run"] for item in self.preflight) or "none"
        services = ", ".join(item.id for item in self.services) or "none"
        checks = ", ".join(item["run"] for item in self.checks) or "none configured"
        setup = ", ".join(item["run"] for item in self.setup) or "none"
        shared = ", ".join(self.shared_files) or "none detected"
        run_check = f"\nRun check: {self.smoke['run']}" if self.smoke else ""
        return (f"Stack: {self.stack}\nServices: {services}\nPreflight: {preflight}\nSetup: {setup}\n"
                f"Required checks: {checks}{run_check}\n"
                f"Shared integration files: {shared}")

    @property
    def is_new(self) -> bool:
        return "new project" in self.markers


def bootstrap_files(profile: ProjectProfile) -> tuple[str, ...]:
    return _BOOTSTRAP_FILES.get(profile.stack, ()) if profile.is_new else ()


def hint_from_answers(answers: list[dict] | None) -> str | None:
    text = " ".join(str(a.get("a") or "") for a in (answers or [])).lower()
    aliases = (
        ("angular", ("angular", "anguar")),
        ("astro", ("astro",)),
        ("maven", ("maven", "spring boot", "springboot")),
        ("gradle", ("gradle",)),
        ("rust", ("rust", "cargo")),
        ("go", ("golang", "go 1.", " go ")),
        ("python", ("python", "django", "flask", "fastapi", "pytest")),
        ("node", ("node", "typescript", "javascript", "react", "next.js", "nextjs")),
    )
    return next((stack for stack, words in aliases if any(word in f" {text} " for word in words)), None)


def _package(root: Path) -> tuple[dict, dict]:
    path = root / "package.json"
    if not path.exists():
        return {}, {}
    try:
        package = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read {path}: {exc}") from exc
    return package, package.get("scripts") or {}


def _node_setup(root: Path) -> tuple[dict, ...]:
    if (root / "package-lock.json").exists():
        return (_command(["npm", "ci", "--no-audit", "--progress=false"],
                         stage="setup", timeout=900),)
    return (_command(["npm", "install", "--no-audit", "--progress=false"],
                     stage="setup", timeout=900),)


def _new_profile(root: Path, stack: str) -> ProjectProfile:
    """A deterministic gate for a repository that has not been scaffolded yet."""
    if stack in ("astro", "angular", "node"):
        setup = dict(_command(["npm", "install", "--no-audit", "--progress=false"],
                              stage="setup", timeout=900))
        setup["when_present"] = "package.json"
        shared = {
            "astro": ("src/pages/index.astro", "package.json", "astro.config.mjs"),
            "angular": ("src/app/app.component.ts", "src/app/app.routes.ts",
                        "angular.json", "package.json"),
            "node": ("src/index.ts", "src/index.js", "package.json"),
        }[stack]
        # A new Node/TypeScript app must prove both behavioral tests and its
        # production compilation. The scaffold ticket owns creating these scripts;
        # freezing only `test` here lets build-only TypeScript failures escape every
        # downstream ticket in the plan.
        check_names = ("test", "build") if stack == "node" else ("build",)
        return ProjectProfile(stack, root, (setup,),
                              tuple(_command(["npm", "run", name], timeout=600)
                                    for name in check_names),
                              shared, ("new project",), smoke=smoke.item())
    if stack == "python":
        return ProjectProfile(stack, root, (),
                              (_command([os.environ.get("PYTHON", "python"), "-m",
                                         "unittest", "discover", "-q"], timeout=600),),
                              ("pyproject.toml", "src"), ("new project",))
    if stack == "maven":
        return ProjectProfile(stack, root, (), (_command(["mvn", "test"], timeout=900),),
                              ("pom.xml",), ("new project",))
    if stack == "gradle":
        return ProjectProfile(stack, root, (), (_command(["gradle", "test"], timeout=900),),
                              ("build.gradle", "settings.gradle"), ("new project",))
    if stack == "rust":
        return ProjectProfile(stack, root, (), (_command(["cargo", "test"], timeout=900),),
                              ("Cargo.toml", "src/main.rs"), ("new project",))
    if stack == "go":
        return ProjectProfile(stack, root, (), (_command(["go", "test", "./..."], timeout=900),),
                              ("go.mod", "main.go"), ("new project",))
    raise ValueError(f"unsupported new-project stack: {stack}")


def _script_is_real(name: str, script: str) -> bool:
    value = (script or "").lower()
    if name != "test":
        return bool(value.strip())
    return bool(value.strip()) and "no test specified" not in value and "exit 1" not in value


def _node_profile(root: Path, package: dict, scripts: dict) -> ProjectProfile:
    deps = {**(package.get("dependencies") or {}), **(package.get("devDependencies") or {})}
    if "astro" in deps or (root / "astro.config.mjs").exists() or (root / "astro.config.ts").exists():
        stack = "astro"
        candidates = ("src/pages/index.astro", "src/layouts/Layout.astro", "package.json",
                      "package-lock.json", "astro.config.mjs", "astro.config.ts")
    elif "@angular/core" in deps or (root / "angular.json").exists():
        stack = "angular"
        candidates = ("src/app/app.component.ts", "src/app/app.component.html",
                      "src/app/app.module.ts", "src/app/app.routes.ts", "angular.json",
                      "package.json", "package-lock.json")
    else:
        stack = "node"
        candidates = ("package.json", "package-lock.json", "src/index.ts", "src/index.js")

    checks = []
    for name in ("lint", "test", "typecheck", "build"):
        if _script_is_real(name, str(scripts.get(name) or "")):
            checks.append(_command(["npm", "run", name], timeout=600))
    if not checks:
        raise ValueError(f"{root} has package.json but no runnable lint/test/typecheck/build scripts; "
                         f"add one or configure {CONFIG_NAME}")
    shared = tuple(path for path in candidates if (root / path).exists())
    return ProjectProfile(stack, root, _node_setup(root), tuple(checks), shared,
                          ("package.json",), smoke=smoke.item())


def _python_profile(root: Path) -> ProjectProfile:
    pytest_markers = (root / "pytest.ini", root / "conftest.py")
    text = ""
    for name in ("pyproject.toml", "requirements.txt", "requirements-dev.txt"):
        path = root / name
        if path.exists():
            text += path.read_text(encoding="utf-8", errors="replace").lower()
    pytest = any(p.exists() for p in pytest_markers) or "pytest" in text
    argv = [os.environ.get("PYTHON", "python"), "-m", "pytest", "-q"] if pytest else [
        os.environ.get("PYTHON", "python"), "-m", "unittest", "discover", "-q"]
    candidates = ("pyproject.toml", "requirements.txt", "setup.py", "setup.cfg", "src")
    return ProjectProfile("python", root, (), (_command(argv, timeout=600),),
                          tuple(str(x) for x in candidates if (root / x).exists()),
                          tuple(str(x) for x in candidates if (root / x).exists()))


def _configured_profile(root: Path) -> ProjectProfile:
    path = root / CONFIG_NAME
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read {path}: {exc}") from exc
    if not isinstance(cfg, dict):
        raise ValueError(f"{path} must contain one JSON object")
    version = cfg.get("config_version", 1)
    if version != 1:
        raise ValueError(f"{path}: unsupported config_version {version!r}; supported: 1")
    unknown = sorted(set(cfg) - _CONFIG_KEYS)
    if unknown:
        raise ValueError(f"{path}: unrecognized key(s): {', '.join(unknown)}; supported keys: "
                         + ", ".join(sorted(_CONFIG_KEYS)))
    stack = str(cfg.get("stack") or "custom").strip().lower()
    preflight = tuple(_configured_command(x, stage="preflight")
                      for x in (cfg.get("preflight") or []))
    setup = tuple(_configured_command(x, stage="setup") for x in (cfg.get("setup") or []))
    checks = tuple(_configured_command(x, stage="verify") for x in (cfg.get("checks") or []))
    if not checks:
        raise ValueError(f"{path} must define at least one check")
    shared = tuple(str(x) for x in (cfg.get("shared_files") or []))
    service_specs = service_manager.parse(cfg.get("services"))
    validate_files(shared, stack)
    return ProjectProfile(stack, root, setup, checks, shared, (CONFIG_NAME,), True,
                          smoke=_configured_smoke(cfg.get("smoke"), stack),
                          preflight=preflight, services=service_specs)


def _configured_smoke(value, stack: str) -> dict | None:
    """`"smoke": true` detects how to run the app; an object pins the target
    ("auto", "web" or "process"), a `command` array, page `dirs`, or a `timeout`.
    Operator configs opt in explicitly, so an absent key adds no gate."""
    if value in (None, False):
        return None
    if value is True:
        return smoke.item()
    if not isinstance(value, dict):
        raise ValueError(f"{CONFIG_NAME}: smoke must be true, false or an object")
    target = value.get("target", "auto")
    if target not in ("auto", "web", "process"):
        raise ValueError(f"{CONFIG_NAME}: smoke.target must be auto, web or process")
    command = value.get("command")
    if command is not None and not (isinstance(command, list) and command
                                    and all(isinstance(x, str) for x in command)):
        raise ValueError(f"{CONFIG_NAME}: smoke.command must be a string array")
    dirs = value.get("dirs")
    if dirs is not None:
        if not (isinstance(dirs, list) and all(isinstance(x, str) for x in dirs)):
            raise ValueError(f"{CONFIG_NAME}: smoke.dirs must be a string array")
        validate_files(dirs, stack)
    timeout = value.get("timeout")
    if timeout is not None and not (isinstance(timeout, int) and 10 <= timeout <= 1800):
        raise ValueError(f"{CONFIG_NAME}: smoke.timeout must be 10-1800 seconds")
    return smoke.item(target=target, command=command, dirs=dirs, timeout=timeout)


def detect(root: str | Path | None, stack_hint: str | None = None,
           *, require_checks: bool = True) -> ProjectProfile:
    """Detect a repository's real stack and refuse contradictory human answers."""
    if root is None:
        return ProjectProfile(stack_hint or "unspecified", None, (), (), (), ())
    folder = Path(root).expanduser().resolve()
    if not folder.exists():
        raise ValueError(f"target repo does not exist: {folder}")
    if not folder.is_dir():
        raise ValueError(f"target repo is not a directory: {folder}")

    if (folder / CONFIG_NAME).exists():
        profile = _configured_profile(folder)
    elif (folder / "package.json").exists():
        profile = _node_profile(folder, *_package(folder))
    elif any((folder / name).exists() for name in
             ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt")):
        profile = _python_profile(folder)
    elif (folder / "pom.xml").exists():
        profile = ProjectProfile("maven", folder, (), (_command(["mvn", "test"], timeout=900),),
                                 ("pom.xml",), ("pom.xml",))
    elif (folder / "gradlew").exists() or (folder / "gradlew.bat").exists():
        wrapper = "gradlew.bat" if os.name == "nt" else "./gradlew"
        profile = ProjectProfile("gradle", folder, (), (_command([wrapper, "test"], timeout=900),),
                                 tuple(x for x in ("build.gradle", "build.gradle.kts", "settings.gradle")
                                       if (folder / x).exists()), (wrapper,))
    elif (folder / "Cargo.toml").exists():
        profile = ProjectProfile("rust", folder, (), (_command(["cargo", "test"], timeout=900),),
                                 ("Cargo.toml",), ("Cargo.toml",))
    elif (folder / "go.mod").exists():
        profile = ProjectProfile("go", folder, (), (_command(["go", "test", "./..."], timeout=900),),
                                 ("go.mod",), ("go.mod",))
    else:
        if stack_hint in KNOWN_STACKS:
            profile = _new_profile(folder, stack_hint)
        elif require_checks:
            raise ValueError(f"cannot detect a supported project in {folder}; add {CONFIG_NAME} "
                             "with explicit setup/check commands, or select the project "
                             "type when creating a new project")
        else:
            profile = ProjectProfile(stack_hint or "unknown", folder)

    if stack_hint and stack_hint in KNOWN_STACKS and profile.stack != stack_hint:
        raise ValueError(f"project decision says '{stack_hint}', but {folder} is detected as "
                         f"'{profile.stack}'. Update the decision or choose the correct repo.")
    return profile


def validate_files(files: Iterable[str], stack: str) -> None:
    for raw in files:
        path = str(raw).replace("\\", "/").strip()
        pure = PurePosixPath(path)
        if not path or pure.is_absolute() or ".." in pure.parts or re.match(r"^[A-Za-z]:", path):
            raise ValueError(f"unsafe planned file path: {raw!r}")
        lower = path.lower()
        if stack == "astro" and (lower.startswith("src/app/") or ".component." in lower
                                  or lower == "angular.json"):
            raise ValueError(f"planned Angular path '{path}' does not match the detected Astro repo")
        if stack == "angular" and lower.endswith(".astro"):
            raise ValueError(f"planned Astro path '{path}' does not match the detected Angular repo")


def repository_files(profile: ProjectProfile, limit: int = 50) -> list[str]:
    if not profile.root:
        return []
    out: list[str] = []
    for path in sorted(profile.root.rglob("*")):
        if len(out) >= limit:
            break
        if path.is_file() and not _IGNORED.intersection(path.relative_to(profile.root).parts):
            out.append(path.relative_to(profile.root).as_posix())
    return out


def describe(profile: ProjectProfile) -> str:
    files = repository_files(profile)
    tree = "\n".join(f"- {path}" for path in files) or "- (empty)"
    return f"{profile.facts()}\nExisting files (sample):\n{tree}"
