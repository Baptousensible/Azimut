"""Architecture du processus courant, sans dépendance tierce.

Sous Windows ARM64, ``platform.machine()`` interroge WMI et renvoie l'architecture du
processeur hôte (« ARM64 ») même dans un processus x64 émulé. Pour choisir les binaires
embarqués et les paquets de mise à jour, il faut l'architecture du processus, pas celle
de la machine : ``sysconfig.get_platform()`` (« win-amd64 » ou « win-arm64 », calculé à
partir de ``sys.version``), puis ``sys.version``, ``PROCESSOR_ARCHITECTURE`` et enfin
``platform.machine()`` en dernier recours.
"""
from __future__ import annotations

import os
import platform
import sys


def windows_process_arch() -> str:
    """« arm64 » pour un processus natif ARM64, « x64 » pour un processus x64 (émulé ou non)."""
    try:
        import sysconfig
        target = sysconfig.get_platform().lower()
    except Exception:
        target = ""
    if target.startswith(("win-arm64", "win-aarch64")):
        return "arm64"
    if target.startswith("win-amd64") or target.startswith(("win-x86", "win32")):
        return "x64"
    version = sys.version.lower()
    if "(arm64)" in version or "aarch64" in version:
        return "arm64"
    if "amd64" in version or "x86_64" in version or "(x86)" in version:
        return "x64"
    env = os.environ.get("PROCESSOR_ARCHITECTURE", "").lower()
    if env == "arm64":
        return "arm64"
    if env in ("amd64", "ia64", "x86"):
        return "x64"
    return "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x64"


def platform_tag() -> str:
    """« windows-x64 », « windows-arm64 », « macos-arm64 », « macos-x64 », « linux-x64 » ou « linux-arm64 »."""
    if sys.platform == "win32":
        return f"windows-{windows_process_arch()}"
    arm = platform.machine().lower() in ("arm64", "aarch64")
    if sys.platform == "darwin":
        return "macos-arm64" if arm else "macos-x64"
    return "linux-arm64" if arm else "linux-x64"
