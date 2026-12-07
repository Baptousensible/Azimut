"""Détection de la forme d'installation, pour choisir le bon paquet et le bon handoff.

Aucun import Qt : ce module ne fait que lire l'environnement et les fichiers. Il ne
télécharge rien, n'exécute rien et n'élève jamais de privilèges.
"""
from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Mapping

INNO_APP_ID = "{6E2B8C1A-4F37-4D59-A1C8-3B9E7D50F2A4}"
INNO_UNINSTALL_KEY = rf"Software\Microsoft\Windows\CurrentVersion\Uninstall\{INNO_APP_ID}_is1"


class InstallKind(str, Enum):
    """Forme d'installation détectée (le libellé affiché est traduit par l'UI)."""

    INNO = "inno"
    PORTABLE = "portable"
    STORE = "store"
    DMG = "dmg"
    APPIMAGE = "appimage"
    DEB = "deb"
    RPM = "rpm"
    TAR = "tar"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class InstallTarget:
    """Installation courante et paquet à télécharger pour la mettre à jour."""

    kind: InstallKind
    asset_key: str | None

    @property
    def is_store(self) -> bool:
        """Une application MSIX/Store est mise à jour par le Store, pas par ce module."""
        return self.kind is InstallKind.STORE


def _windows_package_full_name() -> str:
    """Nom complet du paquet MSIX courant, ou "" hors Store (API Windows, sans élévation)."""
    if sys.platform != "win32":
        return ""
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        get_name = kernel32.GetCurrentPackageFullName
        get_name.argtypes = [ctypes.POINTER(wintypes.UINT), wintypes.LPWSTR]
        get_name.restype = wintypes.LONG
        length = wintypes.UINT(0)
        result = get_name(ctypes.byref(length), None)
        if result != 122 or length.value <= 0:          # ERROR_INSUFFICIENT_BUFFER
            return ""
        buffer = ctypes.create_unicode_buffer(length.value)
        result = get_name(ctypes.byref(length), buffer)
        return buffer.value if result == 0 else ""
    except Exception:                                    # plateforme ou API indisponible
        return ""


def _windows_inno_location() -> Path | None:
    """Dossier d'installation Inno enregistré par l'installeur Azimut, ou None."""
    if sys.platform != "win32":
        return None
    try:
        import winreg

        views = (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY)
        for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            for view in views:
                try:
                    with winreg.OpenKey(root, INNO_UNINSTALL_KEY, 0,
                                        winreg.KEY_READ | view) as key:
                        value, _kind = winreg.QueryValueEx(key, "InstallLocation")
                except OSError:
                    continue
                if isinstance(value, str) and value.strip():
                    return Path(value.strip())
    except Exception:                                    # registre inaccessible : repli portable
        return None
    return None


def mark_downloaded(path: Path) -> None:
    """Marque un fichier comme venant d'Internet, pour que l'OS applique ses avertissements.

    Sans cette marque, un téléchargement Python n'a ni le « Mark-of-the-Web » Windows ni
    l'attribut de quarantaine macOS : SmartScreen et Gatekeeper ne pourraient pas jouer leur
    rôle. L'échec est silencieux (système de fichiers sans attributes, outil absent) : la
    vérification Ed25519 et SHA-256 reste la barrière principale.
    """
    if sys.platform == "win32":
        try:
            with open(f"{path}:Zone.Identifier", "w", encoding="ascii") as handle:
                handle.write("[ZoneTransfer]\r\nZoneId=3\r\n")
        except OSError:
            return
    elif sys.platform == "darwin":
        try:
            subprocess.run(["xattr", "-w", "com.apple.quarantine",
                            "0081;00000000;Azimut;", str(path)],
                           capture_output=True, timeout=5, check=False)
        except (OSError, subprocess.SubprocessError):
            return


def _is_under(path: Path, parent: Path, *, case_insensitive: bool | None = None) -> bool:
    """Vrai si ``path`` est ``parent`` ou l'un de ses descendants.

    La comparaison Windows est insensible à la casse et accepte les deux séparateurs ;
    l'égalité compte (l'exécutable peut être directement à la racine du dossier Inno).
    Les tests peuvent imposer la sémantique d'une autre plateforme.
    """
    try:
        path = path.resolve()
        parent = parent.resolve()
    except OSError:
        return False
    if case_insensitive is None:
        case_insensitive = sys.platform == "win32"
    # Comparer les chaînes, pas les objets Path : sous Windows, deux Path ne différant
    # que par la casse sont égaux même quand on demande une comparaison sensible.
    separator = "\\" if sys.platform == "win32" else "/"
    left = str(path).replace("/", separator).rstrip(separator)
    right = str(parent).replace("/", separator).rstrip(separator)
    if case_insensitive:
        left, right = left.lower(), right.lower()
    return left == right or left.startswith(right + separator)


def _linux_package_kind(executable: Path) -> InstallKind:
    """Détermine si /opt/azimut appartient vraiment à un paquet .deb ou .rpm.

    La simple présence de dpkg/rpm ne suffit pas : une archive extraite à la main dans
    /opt/azimut ne doit pas être remplacée par un paquet système. Sans preuve
    d'appartenance, on retourne UNKNOWN pour traiter l'installation comme une archive.
    """
    if shutil.which("dpkg"):
        try:
            result = subprocess.run(["dpkg", "-S", str(executable)],
                                    capture_output=True, text=True, timeout=3,
                                    check=False)
        except (OSError, subprocess.SubprocessError):
            result = None
        if result is not None and result.returncode == 0 \
                and "azimut" in (result.stdout or "").lower():
            return InstallKind.DEB
    if shutil.which("rpm"):
        try:
            result = subprocess.run(["rpm", "-qf", str(executable)],
                                    capture_output=True, text=True, timeout=3,
                                    check=False)
        except (OSError, subprocess.SubprocessError):
            result = None
        if result is not None and result.returncode == 0 \
                and "azimut" in (result.stdout or "").lower():
            return InstallKind.RPM
    return InstallKind.UNKNOWN


def _windows_target(executable: Path) -> InstallTarget:
    if _windows_package_full_name():
        return InstallTarget(InstallKind.STORE, None)
    app_dir = executable.parent
    installed_at = _windows_inno_location()
    is_inno = (app_dir / "unins000.exe").is_file() or (
        installed_at is not None and _is_under(app_dir, installed_at, case_insensitive=True))
    if is_inno:
        return InstallTarget(InstallKind.INNO, "windows-x64-installer")
    return InstallTarget(InstallKind.PORTABLE, "windows-x64-portable")


def _macos_target(_executable: Path) -> InstallTarget:
    machine = platform.machine().lower()
    asset = "macos-arm64-dmg" if machine in ("arm64", "aarch64") else "macos-x64-dmg"
    return InstallTarget(InstallKind.DMG, asset)


def _linux_target(executable: Path, env: Mapping[str, str]) -> InstallTarget:
    machine = platform.machine().lower()
    supported = machine in ("x86_64", "amd64")
    appimage = str(env.get("APPIMAGE") or "").strip()
    if appimage:
        return InstallTarget(InstallKind.APPIMAGE,
                             "linux-x64-appimage" if supported else None)
    app_dir = executable.parent
    if _is_under(app_dir, Path("/opt/azimut"), case_insensitive=False):
        kind = _linux_package_kind(executable)
        if kind in (InstallKind.DEB, InstallKind.RPM):
            asset = "linux-x64-deb" if kind is InstallKind.DEB else "linux-x64-rpm"
            return InstallTarget(kind, asset if supported else None)
        # Archive extraite à la main dans /opt/azimut : la traiter comme un tar évite
        # de lancer un paquet système qui ne possède pas ces fichiers.
        return InstallTarget(InstallKind.TAR, "linux-x64-tar" if supported else None)
    return InstallTarget(InstallKind.TAR, "linux-x64-tar" if supported else None)


def detect_install_target(*, system: str | None = None, executable: Path | None = None,
                          env: Mapping[str, str] | None = None) -> InstallTarget:
    """Détecte l'installation courante. Les paramètres servent aux tests multiplateformes."""
    system = system or sys.platform
    executable = Path(executable or sys.executable)
    environment = os.environ if env is None else env
    if system == "win32":
        return _windows_target(executable)
    if system == "darwin":
        return _macos_target(executable)
    if system.startswith("linux"):
        return _linux_target(executable, environment)
    return InstallTarget(InstallKind.UNKNOWN, None)
