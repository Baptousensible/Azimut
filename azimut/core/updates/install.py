"""Détection de la forme d'installation, pour choisir le bon paquet et le bon handoff.

Aucun import Qt : ce module ne fait que lire l'environnement et les fichiers. Il ne
télécharge rien, n'exécute rien et n'élève jamais de privilèges.
"""
from __future__ import annotations

import os
import platform
import re
import subprocess
import sys
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Mapping

from azimut.core.arch import windows_process_arch
from azimut.core.system_tools import find_system_tool
from azimut.core.updates.launchers import resolve_appimage_file

INNO_APP_ID = "{6E2B8C1A-4F37-4D59-A1C8-3B9E7D50F2A4}"
INNO_UNINSTALL_KEY = rf"Software\Microsoft\Windows\CurrentVersion\Uninstall\{INNO_APP_ID}_is1"
LINUX_INSTALL_DIR = Path("/opt/azimut")

# Noms distribués à la racine d'une installation Azimut (archive Linux, dossier portable
# Windows, sous-dossier « Azimut »). Les entrées système courantes sont tolérées.
KNOWN_INSTALL_NAMES = frozenset({
    "azimut", "azimut.exe", "_internal", "lisezmoi.txt", "license",
    "third_party_notices.md", "azimut.desktop", "azimut.png", "usr",
    ".diricon", ".ds_store", "thumbs.db", "desktop.ini",
})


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
    # Chemin de l'exécutable (ou de l'AppImage) et racine à remplacer pour un remplacement
    # transactionnel (bundle macOS, dossier portable). Absents dans les tests et pour les
    # paquets gérés par le système.
    install_path: Path | None = None
    install_root: Path | None = None

    @property
    def is_store(self) -> bool:
        """Une application MSIX/Store est mise à jour par le Store, pas par ce module."""
        return self.kind is InstallKind.STORE


# Clés d'asset autorisées pour chaque forme d'installation. Le manifeste signé lie déjà
# chaque clé à un suffixe de fichier ; ce tableau empêche aussi qu'un type d'installation
# reçoive le paquet d'une autre plateforme (un RPM ne doit jamais recevoir un .deb, etc.).
KIND_ASSET_KEYS: dict[InstallKind, frozenset[str]] = {
    InstallKind.INNO: frozenset({"windows-x64-installer", "windows-arm64-installer"}),
    InstallKind.PORTABLE: frozenset({"windows-x64-portable", "windows-arm64-portable"}),
    InstallKind.DMG: frozenset({"macos-arm64-dmg", "macos-x64-dmg"}),
    InstallKind.APPIMAGE: frozenset({"linux-x64-appimage"}),
    InstallKind.DEB: frozenset({"linux-x64-deb"}),
    InstallKind.RPM: frozenset({"linux-x64-rpm"}),
    InstallKind.TAR: frozenset({"linux-x64-tar"}),
}


def asset_key_matches_kind(kind: InstallKind, asset_key: str | None) -> bool:
    """Vrai si ``asset_key`` est un paquet publié pour ce type d'installation."""
    if not isinstance(asset_key, str) or not asset_key:
        return False
    allowed = KIND_ASSET_KEYS.get(kind)
    return allowed is not None and asset_key in allowed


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
        xattr = find_system_tool("xattr")
        if xattr is None:
            return
        try:
            subprocess.run([xattr, "-w", "com.apple.quarantine",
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


_PACKAGE_QUERY_TIMEOUT = 10.0
_PACKAGE_TOOL_FALLBACKS = {
    "dpkg-query": ("/usr/bin/dpkg-query", "/bin/dpkg-query"),
    "dpkg": ("/usr/bin/dpkg", "/bin/dpkg"),
    "rpm": ("/usr/bin/rpm", "/bin/rpm", "/usr/sbin/rpm"),
}


def _find_package_tool(name: str) -> str | None:
    """Cherche un outil de paquet dans les seuls dossiers système, jamais dans PATH.

    Un lancement depuis le menu ou Discover peut hériter d'un PATH réduit ou modifié :
    les emplacements système fixes restent trouvables sans faire confiance au PATH.
    """
    found = find_system_tool(name)
    if found:
        return found
    for candidate in _PACKAGE_TOOL_FALLBACKS.get(name, ()):
        path = Path(candidate)
        try:
            if path.is_file() and os.access(path, os.X_OK):
                return str(path)
        except OSError:
            continue
    return None


def _bundled_library_dirs() -> tuple[str, ...]:
    """Dossiers de bibliothèques de l'application empaquetée (PyInstaller), résolus."""
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if isinstance(meipass, str) and meipass:
        candidates.append(Path(meipass))
    executable = Path(sys.executable)
    candidates.append(executable.parent / "_internal")
    try:
        resolved_executable = executable.resolve()
    except (OSError, RuntimeError):
        resolved_executable = executable
    candidates.append(resolved_executable.parent / "_internal")
    result: list[str] = []
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except (OSError, RuntimeError):
            resolved = candidate
        for value in (str(candidate), str(resolved)):
            if value not in result:
                result.append(value)
    return tuple(result)


def system_tool_env() -> dict[str, str]:
    """Environnement propre pour un outil système lancé depuis l'application empaquetée.

    PyInstaller ajoute les bibliothèques embarquées à ``LD_LIBRARY_PATH`` (et garde la
    valeur précédente dans ``LD_LIBRARY_PATH_ORIG`` seulement si elle existait). Un outil
    système comme ``rpm`` ou ``dpkg`` lancé avec ce chemin charge la bibliothèque C++ de
    l'application, parfois plus ancienne que celle du système, puis échoue : la détection
    croit alors à une archive et l'installation automatique n'est plus proposée. On retire
    donc les dossiers de l'application de ``LD_LIBRARY_PATH``, en repartant de la valeur
    d'origine lorsque PyInstaller l'a conservée ; la variable disparaît si rien ne reste.
    """
    env = dict(os.environ)
    bundled = _bundled_library_dirs()
    original = env.pop("LD_LIBRARY_PATH_ORIG", None)
    source = original if original is not None else env.get("LD_LIBRARY_PATH", "")
    kept: list[str] = []
    for entry in source.split(os.pathsep):
        if not entry or entry in kept:
            continue
        try:
            forms = (entry, str(Path(entry).resolve()))
        except (OSError, RuntimeError):
            forms = (entry,)
        if any(form in bundled for form in forms):
            continue
        kept.append(entry)
    if kept:
        env["LD_LIBRARY_PATH"] = os.pathsep.join(kept)
    else:
        env.pop("LD_LIBRARY_PATH", None)
    return env


def _linux_executable_candidates(executable: Path) -> list[Path]:
    """Chemins à interroger : lancé par /usr/bin/azimut (lien), le vrai binaire est dans /opt/azimut."""
    candidates: list[Path] = []
    for path in (executable, LINUX_INSTALL_DIR / "Azimut"):
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        for candidate in (path, resolved):
            if candidate not in candidates:
                candidates.append(candidate)
    return candidates


def _owns_package(tool_names: tuple[str, ...], base_args: tuple[str, ...],
                  candidates: list[Path]) -> bool:
    """Vrai si l'un des outils de paquet attribue l'un des fichiers au paquet azimut."""
    kind = InstallKind.RPM if "rpm" in tool_names else InstallKind.DEB
    for tool_name in tool_names:
        tool = _find_package_tool(tool_name)
        if tool is None:
            continue
        for candidate in candidates:
            try:
                result = subprocess.run([tool, *base_args, str(candidate)],
                                        capture_output=True, text=True,
                                        timeout=_PACKAGE_QUERY_TIMEOUT, check=False,
                                        env=system_tool_env())
            except (OSError, subprocess.SubprocessError):
                continue
            if getattr(result, "returncode", 1) != 0:
                continue
            name = _package_name_from_output(kind, str(getattr(result, "stdout", "") or ""))
            if name is not None and name.lower() == "azimut":
                return True
    return False


def _linux_package_kind(executable: Path) -> InstallKind:
    """Détermine si /opt/azimut appartient vraiment à un paquet .deb ou .rpm.

    La simple présence de dpkg/rpm ne suffit pas : une archive extraite à la main dans
    /opt/azimut ne doit pas être remplacée par un paquet système. Sans preuve
    d'appartenance, on retourne UNKNOWN pour traiter l'installation comme une archive.
    Le binaire peut être lancé via le lien /usr/bin/azimut : on interroge aussi le
    chemin résolu, et rpm/dpkg sont cherchés hors du PATH s'il le faut.
    """
    candidates = _linux_executable_candidates(executable)
    if _owns_package(("dpkg-query", "dpkg"), ("-S",), candidates):
        return InstallKind.DEB
    if _owns_package(("rpm",), ("-qf", "--qf", "%{NAME}\n"), candidates):
        return InstallKind.RPM
    return InstallKind.UNKNOWN


_DEB_OWNER_LINE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9+.-]*)(?::[A-Za-z0-9-]+)?:\s")
_PACKAGE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9+.-]*\Z")


def _package_name_from_output(kind: InstallKind, stdout: str) -> str | None:
    """Nom de paquet extrait de la sortie de dpkg-query -S ou rpm -qf."""
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if kind is InstallKind.DEB:
            match = _DEB_OWNER_LINE.match(line)
            name = match.group(1) if match else ""
        else:
            name = line
        if name and _PACKAGE_NAME_RE.fullmatch(name):
            return name
    return None


def linux_package_name(kind: InstallKind, executable: Path, *, runner=None) -> str | None:
    """Nom du paquet système qui possède l'exécutable, ou None.

    Seul le paquet « azimut » est reconnu : la désinstallation automatique ne doit
    jamais retirer un autre paquet qui posséderait ce chemin par erreur.
    """
    if kind not in (InstallKind.DEB, InstallKind.RPM):
        return None
    candidates = _linux_executable_candidates(Path(executable))
    if kind is InstallKind.DEB:
        tools = (("dpkg-query", ("-S",)), ("dpkg", ("-S",)))
    else:
        tools = (("rpm", ("-qf", "--qf", "%{NAME}\n")),)
    for tool_name, base_args in tools:
        tool = _find_package_tool(tool_name)
        if tool is None:
            continue
        for candidate in candidates:
            command = [tool, *base_args, str(candidate)]
            try:
                if runner is None:
                    result = subprocess.run(command, capture_output=True, text=True,
                                            timeout=_PACKAGE_QUERY_TIMEOUT, check=False,
                                            env=system_tool_env())
                else:
                    result = runner(command, capture_output=True, text=True,
                                    timeout=_PACKAGE_QUERY_TIMEOUT, check=False,
                                    env=system_tool_env())
            except (OSError, subprocess.SubprocessError):
                continue
            if getattr(result, "returncode", 1) != 0:
                continue
            name = _package_name_from_output(kind, str(getattr(result, "stdout", "") or ""))
            if name is not None and name.lower() == "azimut":
                return name
    return None


def _windows_arch() -> str:
    """« arm64 » pour un processus natif ARM64, « x64 » pour un processus x64 (émulé ou non).

    platform.machine() interroge WMI sous Windows : un Python x64 émulé sur Windows 11 ARM64
    y rapporte « ARM64 ». On suit donc l'architecture du processus (windows_process_arch) :
    un paquet x64 installé sur ARM64 garde les paquets de mise à jour x64.
    """
    return windows_process_arch()


def _windows_target(executable: Path) -> InstallTarget:
    if _windows_package_full_name():
        return InstallTarget(InstallKind.STORE, None)
    app_dir = executable.parent
    installed_at = _windows_inno_location()
    is_inno = (app_dir / "unins000.exe").is_file() or (
        installed_at is not None and _is_under(app_dir, installed_at, case_insensitive=True))
    arch = _windows_arch()
    if is_inno:
        return InstallTarget(InstallKind.INNO, f"windows-{arch}-installer",
                             install_path=executable, install_root=app_dir)
    return InstallTarget(InstallKind.PORTABLE, f"windows-{arch}-portable",
                         install_path=executable, install_root=app_dir)


def _macos_bundle_root(executable: Path) -> Path | None:
    """Remonte le chemin jusqu'au paquet ``.app`` qui contient l'exécutable."""
    try:
        candidate = executable.resolve()
    except OSError:
        candidate = executable
    for parent in (candidate, *candidate.parents):
        if parent.name.endswith(".app"):
            return parent
    return None


def _macos_target(executable: Path) -> InstallTarget:
    machine = platform.machine().lower()
    asset = "macos-arm64-dmg" if machine in ("arm64", "aarch64") else "macos-x64-dmg"
    bundle = _macos_bundle_root(executable)
    return InstallTarget(InstallKind.DMG, asset, install_path=executable,
                         install_root=bundle)


def _linux_target(executable: Path, env: Mapping[str, str]) -> InstallTarget:
    machine = platform.machine().lower()
    supported = machine in ("x86_64", "amd64")
    appimage = str(env.get("APPIMAGE") or "").strip()
    appdir = str(env.get("APPDIR") or "").strip()
    if appimage and appdir:
        candidate = Path(appimage)
        mount = Path(appdir)
        executable_path = None
        # APPIMAGE est hérité par les processus enfants : il n'est retenu que si
        # APPDIR (dossier de montage du runtime AppImage) contient l'exécutable courant.
        if candidate.is_absolute() and mount.is_absolute():
            # Un lancement par le lien fixe « Azimut.AppImage » mène au vrai fichier
            # versionné, qui est la cible à remplacer.
            resolved = resolve_appimage_file(candidate)
            if (resolved is not None and os.access(resolved, os.X_OK)
                    and _is_under(executable, mount, case_insensitive=False)):
                executable_path = resolved
        if executable_path is not None:
            return InstallTarget(InstallKind.APPIMAGE,
                                 "linux-x64-appimage" if supported else None,
                                 install_path=executable_path)
    try:
        resolved = executable.resolve()
    except OSError:
        resolved = executable
    app_dir = resolved.parent
    if _is_under(app_dir, LINUX_INSTALL_DIR, case_insensitive=False):
        kind = _linux_package_kind(executable)
        if kind in (InstallKind.DEB, InstallKind.RPM):
            asset = "linux-x64-deb" if kind is InstallKind.DEB else "linux-x64-rpm"
            return InstallTarget(kind, asset if supported else None,
                                 install_path=resolved)
        # Archive extraite à la main dans /opt/azimut : la traiter comme un tar évite
        # de lancer un paquet système qui ne possède pas ces fichiers.
        return InstallTarget(InstallKind.TAR, "linux-x64-tar" if supported else None,
                             install_path=resolved, install_root=app_dir)
    root = app_dir
    if (app_dir.name == "Azimut" and app_dir.parent.name.startswith("Azimut-")
            and (app_dir.parent / "LISEZMOI.txt").is_file()):
        # Archive officielle extraite : remplacer le dossier racine « Azimut-<version>-… ».
        root = app_dir.parent
    return InstallTarget(InstallKind.TAR, "linux-x64-tar" if supported else None,
                         install_path=resolved, install_root=root)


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
