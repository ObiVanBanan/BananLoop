"""Per-invocation cgroup v2 scopes for crash-survivable process cleanup."""
from __future__ import annotations

import os
import re
import time
import uuid
from pathlib import Path


_SCOPE_NAME = re.compile(r"^bananloop-worker-[0-9a-f]{24}$")
_SERVICE_DELEGATED_ROOT: Path | None = None


class ProcessScopeError(RuntimeError):
    """A process scope could not be created, killed, or confirmed empty."""


def _unescape_mount_field(value: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), value)


def current_cgroup_v2_path() -> Path | None:
    """Return the current process's cgroup v2 directory when safely writable."""
    if not sys_platform_linux():
        return None
    if _SERVICE_DELEGATED_ROOT is not None:
        return _SERVICE_DELEGATED_ROOT
    try:
        cgroup_path = next(
            line.split("::", 1)[1].strip()
            for line in Path("/proc/self/cgroup").read_text(encoding="ascii").splitlines()
            if line.startswith("0::")
        )
        matches: list[tuple[int, Path, str]] = []
        for index, line in enumerate(Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines()):
            before, separator, after = line.partition(" - ")
            if not separator:
                continue
            fields, post = before.split(), after.split()
            if len(fields) < 5 or not post or post[0] != "cgroup2":
                continue
            mount_root = _unescape_mount_field(fields[3]).rstrip("/") or "/"
            mount_point = Path(_unescape_mount_field(fields[4]))
            if cgroup_path == mount_root:
                relative = ""
            elif cgroup_path.startswith(mount_root.rstrip("/") + "/"):
                relative = cgroup_path[len(mount_root):].lstrip("/")
            else:
                continue
            matches.append((len(mount_point.parts), mount_point / relative, f"{index}"))
        if not matches:
            return None
        return _safe_delegated_root(max(matches, key=lambda row: row[0])[1])
    except (OSError, StopIteration, ValueError, IndexError):
        return None


def sys_platform_linux() -> bool:
    return os.name == "posix" and Path("/proc/self/cgroup").exists()


def _is_cgroup2_path(path: Path) -> bool:
    try:
        resolved = path.resolve(strict=True)
        for line in Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines():
            before, separator, after = line.partition(" - ")
            if not separator or not after.split() or after.split()[0] != "cgroup2":
                continue
            fields = before.split()
            if len(fields) >= 5:
                mountpoint = Path(_unescape_mount_field(fields[4])).resolve(strict=True)
                if resolved.is_relative_to(mountpoint):
                    return True
    except (OSError, RuntimeError):
        return False
    return False


def _safe_delegated_root(root: Path) -> Path | None:
    try:
        if (not root.is_absolute() or any(part.is_symlink() for part in (root, *root.parents))
                or not root.is_dir() or not _is_cgroup2_path(root)):
            return None
        info = root.stat()
        if (info.st_uid != os.geteuid() or info.st_mode & 0o022
                or not os.access(root, os.W_OK)):
            return None
        if not all((root / name).is_file() for name in
                   ("cgroup.procs", "cgroup.events", "cgroup.kill")):
            return None
        if (not os.access(root / "cgroup.procs", os.W_OK)
                or not os.access(root / "cgroup.kill", os.W_OK)):
            return None
        return root
    except OSError:
        return None


def configure_service_delegated_root(root: str | Path | None) -> None:
    """Bind a detached reaper to the root validated by its launching service."""
    global _SERVICE_DELEGATED_ROOT
    if root is None:
        _SERVICE_DELEGATED_ROOT = None
        return
    validated = _safe_delegated_root(Path(root))
    if validated is None:
        raise ProcessScopeError("service delegated cgroup root is invalid")
    _SERVICE_DELEGATED_ROOT = validated


def create_process_scope(job_id: str, fence: int) -> Path | None:
    """Create a uniquely named child scope, or return None if unsupported."""
    root = current_cgroup_v2_path()
    if root is None:
        return None
    token = uuid.uuid4().hex[:24]
    scope = root / f"bananloop-worker-{token}"
    created = False
    try:
        scope.mkdir(mode=0o700)
        created = True
        if not all((scope / name).is_file() for name in ("cgroup.procs", "cgroup.events", "cgroup.kill")):
            raise ProcessScopeError("cgroup v2 scope lacks process-tree controls")
        if not os.access(scope / "cgroup.procs", os.W_OK) or not os.access(scope / "cgroup.kill", os.W_OK):
            raise ProcessScopeError("cgroup v2 process-tree controls are not writable")
        return scope
    except OSError as exc:
        if created:
            try:
                scope.rmdir()
            except OSError:
                pass
        raise ProcessScopeError("cannot create delegated cgroup v2 process scope") from exc
    except ProcessScopeError:
        if created:
            try:
                scope.rmdir()
            except OSError:
                pass
        raise


def attach_process(scope_path: str | Path, pid: int) -> None:
    scope = _validate_scope_path(scope_path)
    try:
        (scope / "cgroup.procs").write_text(str(pid), encoding="ascii")
        if str(pid) not in (scope / "cgroup.procs").read_text(encoding="ascii").split():
            raise ProcessScopeError("process did not enter its lease cgroup")
    except OSError as exc:
        raise ProcessScopeError("cannot attach worker subprocess to its lease cgroup") from exc


def kill_process_scope(scope_path: str | Path, *, timeout: float = 5.0) -> bool:
    """Kill and confirm an entire cgroup subtree, then remove its directory.

    A missing path is already empty: a host reboot or completed cleanup may
    have removed it. Existing but unmanageable scopes fail closed.
    """
    raw = Path(scope_path)
    if not raw.exists():
        return True
    scope = _validate_scope_path(raw)
    try:
        (scope / "cgroup.kill").write_text("1", encoding="ascii")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            events = (scope / "cgroup.events").read_text(encoding="ascii").splitlines()
            if "populated 0" in events:
                scope.rmdir()
                return True
            time.sleep(0.02)
    except OSError as exc:
        raise ProcessScopeError("cannot kill or inspect lease cgroup") from exc
    raise ProcessScopeError("lease cgroup remained populated after cgroup.kill")


def _validate_scope_path(path: str | Path) -> Path:
    scope = Path(path)
    delegated_root = current_cgroup_v2_path()
    if (not scope.is_absolute() or scope.is_symlink() or not _SCOPE_NAME.fullmatch(scope.name)
            or not scope.is_dir() or scope.parent.is_symlink() or delegated_root is None):
        raise ProcessScopeError("invalid persisted worker process scope")
    if (any(part.is_symlink() for part in (scope, *scope.parents))
            or not _is_cgroup2_path(scope)
            or scope.parent.resolve(strict=True) != delegated_root.resolve(strict=True)):
        raise ProcessScopeError("persisted worker process scope is outside the service delegated subtree")
    info = scope.stat()
    if info.st_uid != os.geteuid():
        raise ProcessScopeError("worker process scope owner changed")
    if not all((scope / name).is_file() for name in ("cgroup.procs", "cgroup.events", "cgroup.kill")):
        raise ProcessScopeError("persisted worker process scope is no longer a cgroup v2 scope")
    return scope
