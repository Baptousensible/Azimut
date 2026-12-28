"""Informations système légères : pression mémoire (psutil, /proc, cgroup ou API Windows)."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import NamedTuple


class MemoryStatus(NamedTuple):
    used_pct: float             # RAM utilisée, en %
    available_pct: float        # RAM disponible, en % du total


_CGROUP_ROOT = Path("/sys/fs/cgroup")
_CGROUP_V1_ROOT = _CGROUP_ROOT / "memory"
_CGROUP_UNLIMITED = 1 << 60     # valeur des cgroups sans plafond (surtout v1)


def _via_psutil() -> MemoryStatus | None:
    try:
        import psutil
        vm = psutil.virtual_memory()
        if not vm.total:
            return None
        return MemoryStatus(float(vm.percent), vm.available / vm.total * 100.0)
    except Exception:  # noqa: BLE001 - une sonde mémoire défaillante ne doit jamais bloquer
        return None


def _via_proc() -> MemoryStatus | None:
    try:
        values: dict[str, int] = {}
        with open("/proc/meminfo", "r", encoding="ascii", errors="ignore") as fh:
            for line in fh:
                key, _, rest = line.partition(":")
                if key in ("MemTotal", "MemAvailable"):
                    values[key] = int(rest.split()[0])
        total, avail = values.get("MemTotal", 0), values.get("MemAvailable")
        if not total or avail is None:
            return None
        avail_pct = avail / total * 100.0
        return MemoryStatus(100.0 - avail_pct, avail_pct)
    except (OSError, ValueError, IndexError):
        return None


def _via_windows() -> MemoryStatus | None:
    try:
        import ctypes

        class _Mem(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

        st = _Mem()
        st.dwLength = ctypes.sizeof(_Mem)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):     # type: ignore[attr-defined]
            return None
        if not st.ullTotalPhys:
            return None
        return MemoryStatus(float(st.dwMemoryLoad), st.ullAvailPhys / st.ullTotalPhys * 100.0)
    except Exception:  # noqa: BLE001 - jamais bloquant
        return None


def _cgroup_reclaimable(base: Path) -> int:
    """Octets de cache fichier inactif que le noyau peut libérer avant de manquer de RAM."""
    try:
        with open(base / "memory.stat", "r", encoding="ascii", errors="ignore") as fh:
            for line in fh:
                key, _, rest = line.partition(" ")
                if key != "inactive_file":
                    continue
                try:
                    return max(0, int(rest.split()[0]))
                except (ValueError, IndexError):
                    return 0
    except OSError:
        return 0
    return 0


def _cgroup_status_at(base: Path) -> MemoryStatus | None:
    """Pression mémoire du cgroup dont les fichiers sont dans ``base``, ou None."""
    limit_file = base / "memory.max"
    usage_file = base / "memory.current"
    if not limit_file.is_file():
        limit_file = base / "memory.limit_in_bytes"
        usage_file = base / "memory.usage_in_bytes"
    try:
        raw_limit = limit_file.read_text(encoding="ascii", errors="ignore").strip()
        if raw_limit == "max":
            return None
        limit = int(raw_limit)
        usage = int(usage_file.read_text(encoding="ascii", errors="ignore").strip())
    except (OSError, ValueError):
        return None
    if limit <= 0 or limit >= _CGROUP_UNLIMITED or usage < 0:
        return None
    # memory.current et memory.usage_in_bytes incluent le cache de fichiers : on retire
    # la part inactive, récupérable par le noyau, comme MemAvailable le fait pour l'hôte.
    used = max(0, min(usage - _cgroup_reclaimable(base), limit))
    available = limit - used
    return MemoryStatus(used / limit * 100.0, available / limit * 100.0)


def _append_ancestors(candidates: list[Path], start: Path, root: Path) -> None:
    """Ajoute ``start`` puis chaque parent jusqu'à ``root`` inclus."""
    path = start
    while True:
        candidates.append(path)
        if path == root or path.parent == path:
            return
        path = path.parent


def _cgroup_candidates() -> list[Path]:
    """Chemins cgroup du processus courant (v2 et v1) et de leurs ancêtres, puis les racines."""
    candidates: list[Path] = []
    try:
        lines = Path("/proc/self/cgroup").read_text(
            encoding="ascii", errors="ignore").splitlines()
    except OSError:
        lines = []
    for line in lines:
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        hierarchy, controllers, relative = parts
        rel_path = Path(relative.lstrip("/"))
        if ".." in rel_path.parts:
            continue
        if hierarchy == "0" and controllers == "":
            _append_ancestors(candidates, _CGROUP_ROOT / rel_path, _CGROUP_ROOT)
        elif "memory" in controllers.split(","):
            _append_ancestors(candidates, _CGROUP_V1_ROOT / rel_path, _CGROUP_V1_ROOT)
    candidates.extend((_CGROUP_ROOT, _CGROUP_V1_ROOT))
    unique: list[Path] = []
    for path in candidates:
        if path not in unique:
            unique.append(path)
    return unique


def _cgroup_status() -> MemoryStatus | None:
    """Retient la limite cgroup la plus stricte parmi le processus et ses ancêtres."""
    status: MemoryStatus | None = None
    for base in _cgroup_candidates():
        status = _merge_status(status, _cgroup_status_at(base))
    return status


def _merge_status(host: MemoryStatus | None, cgroup: MemoryStatus | None) -> MemoryStatus | None:
    """Retient la pression la plus forte entre l'hôte et la limite du cgroup."""
    if host is None:
        return cgroup
    if cgroup is None:
        return host
    return MemoryStatus(max(host.used_pct, cgroup.used_pct),
                        min(host.available_pct, cgroup.available_pct))


def memory_status() -> MemoryStatus | None:
    """Pression mémoire actuelle, ou None si elle ne peut pas être mesurée (le garde-fou est alors inactif)."""
    status = _via_psutil()
    if sys.platform == "win32":
        if status is None:
            status = _via_windows()
        return status
    if status is None:
        status = _via_proc()
    return _merge_status(status, _cgroup_status())


def memory_ok(status: MemoryStatus | None, threshold_pct: float = 75.0, reserve_pct: float = 20.0) -> bool:
    """Vrai si l'on peut lancer un traitement de plus."""
    if status is None:
        return True
    return status.used_pct < threshold_pct and status.available_pct >= reserve_pct
