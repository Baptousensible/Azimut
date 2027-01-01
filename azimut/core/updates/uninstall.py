"""Désinstallation d'Azimut : paquets, archives, Windows et macOS, sans Qt.

La désinstallation retire aussi les paquets de mise à jour téléchargés ; elle ne supprime
jamais les données utilisateur (préférences, historique, journaux). Chaque cible est
vérifiée avant toute action :

- paquet `.deb` / `.rpm` : seul le paquet « azimut » qui possède l'exécutable est retiré ;
- AppImage : seul un fichier exécutable régulier est supprimé, après la fermeture d'Azimut ;
- archive portable Linux : seul un dossier `Azimut` / `Azimut-…` contenant l'application est
  supprimé, après la fermeture d'Azimut ;
- Windows Inno : le désinstalleur `unins000.exe` du dossier d'installation est lancé après la
  fermeture d'Azimut ;
- Windows portable : le dossier `Azimut…` contenant `Azimut.exe` est supprimé après la
  fermeture d'Azimut par une commande PowerShell détachée ;
- macOS : le bundle `Azimut.app` vérifié est déplacé dans la Corbeille après la fermeture ;
- Microsoft Store : Azimut est géré par Windows, la désinstallation passe par Paramètres.
"""
from __future__ import annotations

import base64
import os
import re
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

from azimut.core.logs import get_logger
from azimut.core.system_tools import _windows_system32
from azimut.core.updates.apply import UpdateApplyError
from azimut.core.updates.install import (
    KNOWN_INSTALL_NAMES,
    InstallKind,
    InstallTarget,
    linux_package_name,
)
from azimut.core.updates.launchers import (
    MANAGED_ICON_NAME,
    appimage_alias_for,
    link_points_to,
    managed_application_entries,
    managed_desktop_icon,
    managed_desktop_shortcuts,
    managed_legacy_icon,
    managed_theme_icon_in_use,
    managed_theme_icons,
    resolve_appimage_file,
)
from azimut.core.updates.manifest import UpdateError
from azimut.core.updates.package_install import (
    can_remove_package,
    remove_system_package,
)

log = get_logger(__name__)


class UninstallError(UpdateError):
    """Une désinstallation n'a pas pu être préparée ou exécutée."""


@dataclass(frozen=True)
class UninstallPlan:
    """Cible vérifiée prête à être désinstallée."""

    kind: InstallKind
    method: str                     # « package », « appimage », « tar », « inno », « portable » ou « dmg »
    package_name: str | None = None
    path: Path | None = None
    executable: Path | None = None
    aliases: tuple[Path, ...] = ()  # liens symboliques de lancement de l'AppImage
    cleanup: tuple[Path, ...] = ()  # raccourci Bureau et icône créés par Azimut


def _fail(message: str, code: str) -> None:
    raise UninstallError(message, code=code)


def _invalid_target() -> None:
    _fail("L'emplacement de l'installation n'a pas pu être vérifié.",
          "uninstall_target_invalid")


def _unsupported() -> None:
    _fail("La désinstallation automatique n'est pas disponible pour cette installation.",
          "uninstall_unsupported")


def _is_real_directory(path: Path) -> bool:
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode)


def _is_regular_file(path: Path) -> bool:
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and not stat.S_ISLNK(info.st_mode)


def _has_foreign_entries(root: Path) -> bool:
    """Vrai si le dossier contient une entrée qui n'est pas livrée avec Azimut."""
    try:
        entries = list(root.iterdir())
    except OSError:
        _invalid_target()
        return True
    return any(entry.name.casefold() not in KNOWN_INSTALL_NAMES for entry in entries)


def _resolved_pair(root: Path, executable: Path) -> tuple[Path, Path, Path]:
    """Résout racine, exécutable et dossier personnel, ou refuse la cible."""
    try:
        root_real = root.resolve(strict=True)
        executable_real = executable.resolve(strict=True)
        home = Path.home().resolve()
    except (OSError, RuntimeError):
        _invalid_target()
    if root_real == Path(root_real.anchor) or root_real == home or root_real in home.parents:
        _invalid_target()
    return root_real, executable_real, home


def _plan_package(target: InstallTarget) -> UninstallPlan:
    if not can_remove_package(target.kind):
        _fail("Le gestionnaire de paquets requis ou l'autorisation administrateur est indisponible.",
              "uninstall_package_tool_missing")
    executable = target.install_path
    if executable is None:
        _invalid_target()
    package_name = linux_package_name(target.kind, Path(executable))
    if package_name is None:
        _fail("Le paquet système de cette installation n'a pas pu être identifié.",
              "uninstall_package_unknown")
    return UninstallPlan(target.kind, "package", package_name=package_name)


def _plan_appimage(target: InstallTarget) -> UninstallPlan:
    path = target.install_path
    if path is None:
        _invalid_target()
    path = Path(path)
    if not path.is_absolute():
        _invalid_target()
    real = resolve_appimage_file(path)
    if real is None or not os.access(real, os.X_OK):
        _invalid_target()
    parent = real.parent
    if not _is_real_directory(parent):
        _invalid_target()
    if not os.access(parent, os.W_OK | os.X_OK):
        _fail("Azimut se trouve dans un dossier non modifiable par votre compte.",
              "uninstall_read_only")
    aliases: list[Path] = []
    alias = appimage_alias_for(real)
    if alias is not None:
        aliases.append(alias)
    if path.is_symlink() and link_points_to(path, real):
        key = os.path.normpath(str(path))
        if all(os.path.normpath(str(existing)) != key for existing in aliases):
            aliases.append(path)
    cleanup: list[Path] = []
    try:
        managed = managed_desktop_shortcuts(real)
    except Exception:
        managed = []
    for shortcut in managed:
        cleanup.append(shortcut)
        icon = managed_desktop_icon(shortcut, real)
        if icon is not None and icon not in cleanup:
            cleanup.append(icon)
    legacy_icon = managed_legacy_icon(real)
    if legacy_icon is not None and legacy_icon not in cleanup:
        cleanup.append(legacy_icon)
    try:
        entries = managed_application_entries(real)
    except Exception:
        entries = []
    for entry in entries:
        if entry not in cleanup:
            cleanup.append(entry)
    # Les icônes du thème hicolor ne sont retirées que si un raccourci ou l'entrée
    # d'application créés par Azimut les utilisent (``Icon=azimut``).
    try:
        use_theme_icons = managed_theme_icon_in_use(real)
    except Exception:
        use_theme_icons = False
    theme_icons = managed_theme_icons() if use_theme_icons else []
    for icon in theme_icons:
        if icon not in cleanup:
            cleanup.append(icon)
    return UninstallPlan(InstallKind.APPIMAGE, "appimage", path=real,
                         aliases=tuple(aliases), cleanup=tuple(cleanup))


def _plan_tar(target: InstallTarget) -> UninstallPlan:
    root = target.install_root
    executable = target.install_path
    if root is None or executable is None:
        _invalid_target()
    root = Path(root)
    executable = Path(executable)
    if not root.is_absolute() or not executable.is_absolute():
        _invalid_target()
    if not _is_real_directory(root):
        _invalid_target()
    root_real, executable_real, _home = _resolved_pair(root, executable)
    if root_real not in executable_real.parents:
        _invalid_target()
    archive_layout = (
        root.name.startswith("Azimut-")
        and (root_real / "LISEZMOI.txt").is_file()
        and (root_real / "Azimut" / "Azimut").is_file()
    )
    folder_layout = root.name == "Azimut" and (root_real / "Azimut").is_file()
    if not (archive_layout or folder_layout):
        _invalid_target()
    try:
        expected = ((root_real / "Azimut" / "Azimut") if archive_layout
                    else (root_real / "Azimut")).resolve(strict=True)
    except (OSError, RuntimeError):
        _invalid_target()
    if executable_real != expected:
        _invalid_target()
    if _has_foreign_entries(root_real):
        _invalid_target()
    if not os.access(root_real.parent, os.W_OK | os.X_OK):
        _fail("Azimut se trouve dans un dossier non modifiable par votre compte.",
              "uninstall_read_only")
    return UninstallPlan(InstallKind.TAR, "tar", path=root_real)


def _plan_inno(target: InstallTarget) -> UninstallPlan:
    root = target.install_root
    executable = target.install_path
    if root is None or executable is None:
        _invalid_target()
    root = Path(root)
    executable = Path(executable)
    if not root.is_absolute() or not executable.is_absolute():
        _invalid_target()
    if not _is_real_directory(root):
        _invalid_target()
    root_real, executable_real, _home = _resolved_pair(root, executable)
    if (executable_real.parent != root_real
            or executable_real.name.lower() != "azimut.exe"
            or not _is_regular_file(executable_real)):
        _invalid_target()
    if not _is_regular_file(root_real / "unins000.exe"):
        _invalid_target()
    return UninstallPlan(InstallKind.INNO, "inno", path=root_real,
                         executable=executable_real)


def _plan_portable(target: InstallTarget) -> UninstallPlan:
    root = target.install_root
    executable = target.install_path
    if root is None or executable is None:
        _invalid_target()
    root = Path(root)
    executable = Path(executable)
    if not root.is_absolute() or not executable.is_absolute():
        _invalid_target()
    if not _is_real_directory(root):
        _invalid_target()
    root_real, executable_real, _home = _resolved_pair(root, executable)
    if (not root_real.name.casefold().startswith("azimut")
            or executable_real.parent != root_real
            or executable_real.name.lower() != "azimut.exe"
            or not _is_regular_file(executable_real)
            or not _is_real_directory(root_real / "_internal")):
        _invalid_target()
    if _has_foreign_entries(root_real):
        _invalid_target()
    if not os.access(root_real.parent, os.W_OK | os.X_OK):
        _fail("Azimut se trouve dans un dossier non modifiable par votre compte.",
              "uninstall_read_only")
    return UninstallPlan(InstallKind.PORTABLE, "portable", path=root_real,
                         executable=executable_real)


def _plan_dmg(target: InstallTarget) -> UninstallPlan:
    root = target.install_root
    executable = target.install_path
    if root is None or executable is None:
        _invalid_target()
    root = Path(root)
    executable = Path(executable)
    if not root.is_absolute() or not executable.is_absolute():
        _invalid_target()
    if not _is_real_directory(root):
        _invalid_target()
    root_real, executable_real, home = _resolved_pair(root, executable)
    if not root_real.name.lower().endswith(".app"):
        _invalid_target()
    if not (root_real / "Contents" / "Info.plist").is_file():
        _invalid_target()
    macos_dir = root_real / "Contents" / "MacOS"
    try:
        macos_real = macos_dir.resolve(strict=True)
    except (OSError, RuntimeError):
        _invalid_target()
    if not _is_real_directory(macos_dir) or executable_real.parent != macos_real:
        _invalid_target()
    if not os.access(root_real.parent, os.W_OK | os.X_OK) \
            or not os.access(home, os.W_OK | os.X_OK):
        _fail("Azimut se trouve dans un dossier non modifiable par votre compte.",
              "uninstall_read_only")
    return UninstallPlan(InstallKind.DMG, "dmg", path=root_real,
                         executable=executable_real)


def prepare_uninstall(target: InstallTarget) -> UninstallPlan:
    """Vérifie la cible détectée et prépare sa désinstallation.

    Lève :class:`UninstallError` avec un code stable si la forme d'installation n'est pas
    prise en charge ou si les chemins ne correspondent pas à une installation connue.
    """
    kind = target.kind
    if kind in (InstallKind.DEB, InstallKind.RPM):
        return _plan_package(target)
    if kind is InstallKind.APPIMAGE:
        return _plan_appimage(target)
    if kind is InstallKind.TAR:
        return _plan_tar(target)
    if kind is InstallKind.INNO:
        return _plan_inno(target)
    if kind is InstallKind.PORTABLE:
        return _plan_portable(target)
    if kind is InstallKind.DMG:
        return _plan_dmg(target)
    if kind is InstallKind.STORE:
        _fail("Azimut est installé depuis le Microsoft Store : désinstallez-le dans "
              "Paramètres → Applications.", "uninstall_store_managed")
    _unsupported()


def remove_system_package_plan(plan: UninstallPlan, *, runner=None, timeout: float | None = None) -> None:
    """Retire le paquet système associé au plan via le gestionnaire de la distribution."""
    if plan.method != "package" or plan.kind not in (InstallKind.DEB, InstallKind.RPM) \
            or not plan.package_name:
        _unsupported()
    try:
        if timeout is None:
            remove_system_package(plan.kind, plan.package_name, runner=runner)
        else:
            remove_system_package(plan.kind, plan.package_name, runner=runner, timeout=timeout)
    except UpdateApplyError as exc:
        code = exc.code if isinstance(exc.code, str) and exc.code.startswith("uninstall_") \
            else "uninstall_package_failed"
        raise UninstallError(str(exc), code=code) from exc


def inno_uninstaller_path(plan: UninstallPlan) -> Path:
    """Chemin vérifié de ``unins000.exe`` pour un plan Inno."""
    if plan.method != "inno" or plan.path is None:
        _unsupported()
    uninstaller = plan.path / "unins000.exe"
    if not _is_regular_file(uninstaller):
        _invalid_target()
    return uninstaller


def launch_inno_uninstaller(plan: UninstallPlan) -> None:
    """Lance le désinstalleur Inno en mode silencieux (sans confirmation supplémentaire)."""
    uninstaller = inno_uninstaller_path(plan)
    try:
        subprocess.Popen(
            [str(uninstaller), "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True, cwd=str(Path.home()))
    except (OSError, ValueError) as exc:
        raise UninstallError("Le désinstalleur Windows d'Azimut n'a pas pu être lancé.",
                             code="uninstall_remove_failed") from exc


def windows_portable_removal_command(plan: UninstallPlan, *, pid: int) -> tuple[str, list[str]]:
    """Commande PowerShell détachée qui supprime un dossier portable après la sortie d'Azimut.

    Le script attend la fin du processus ``pid``, réessaie la suppression quelques secondes
    (fichiers encore verrouillés) puis affiche un message natif si le dossier reste présent.
    Le chemin est encodé dans la commande, sans interpolation de shell.
    """
    if plan.method != "portable" or plan.path is None:
        _unsupported()
    if not isinstance(pid, int) or pid <= 0:
        _invalid_target()
    # PowerShell traite aussi les apostrophes typographiques comme des délimiteurs.
    quoted = re.sub("(['\u2018\u2019\u201a\u201b])", r"\1\1", str(plan.path))
    script = (
        "$path = '" + quoted + "'; "
        "Wait-Process -Id " + str(pid) + " -ErrorAction SilentlyContinue; "
        "for ($i = 0; $i -lt 40; $i++) { "
        "try { if (Test-Path -LiteralPath $path) { "
        "Remove-Item -LiteralPath $path -Recurse -Force -ErrorAction Stop }; break } "
        "catch { Start-Sleep -Milliseconds 250 } }; "
        "if (Test-Path -LiteralPath $path) { "
        "try { Add-Type -AssemblyName PresentationFramework; "
        "[System.Windows.MessageBox]::Show(\"La suppression d'Azimut a échoué. "
        "Supprimez manuellement : $path\", \"Azimut\", \"OK\", \"Warning\") | Out-Null } "
        "catch {} }"
    )
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    powershell = str(_windows_system32() / "WindowsPowerShell" / "v1.0" / "powershell.exe")
    return powershell, [
        "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
        "-WindowStyle", "Hidden", "-EncodedCommand", encoded,
    ]


def removal_command(plan: UninstallPlan, *, pid: int,
                    trash_dir: Path | None = None) -> tuple[str, list[str]]:
    """Commande POSIX détachée qui supprime ou met à la corbeille après la sortie d'Azimut.

    Le chemin est passé en argument positionnel et cité par le shell : aucune interpolation
    de chemin dans le script. Le script attend la fin du processus ``pid`` avant d'agir.
    """
    if not isinstance(pid, int) or pid <= 0:
        _invalid_target()
    if plan.path is None:
        _unsupported()
    if plan.method in ("appimage", "tar"):
        if os.name != "posix":
            _unsupported()
        wait = ('cd / 2>/dev/null || cd /tmp; i=0; '
                'while kill -0 "$1" 2>/dev/null && [ "$i" -lt 600 ]; do sleep 0.2; i=$((i+1)); done; '
                'if kill -0 "$1" 2>/dev/null; then exit 1; fi; ')
        if plan.method == "tar":
            return "/bin/sh", ["-c", wait + 'rm -rf -- "$2"', "azimut-uninstall",
                               str(pid), str(plan.path)]
        real_key = os.path.normpath(str(plan.path))
        aliases: list[Path] = []
        for alias_path in plan.aliases:
            alias_path = Path(alias_path)
            if (not alias_path.is_absolute()
                    or os.path.normpath(str(alias_path)) == real_key):
                _invalid_target()
            aliases.append(alias_path)
        cleanup: list[Path] = []
        seen = {real_key, *(os.path.normpath(str(alias_path)) for alias_path in aliases)}
        for entry in plan.cleanup:
            entry = Path(entry)
            key = os.path.normpath(str(entry))
            if not entry.is_absolute() or key in seen:
                _invalid_target()
            seen.add(key)
            cleanup.append(entry)
        if not aliases and not cleanup:
            remove = 'rm -f -- "$2"'
        else:
            # Un lien de lancement n'est retiré que s'il est toujours un lien symbolique.
            # Un raccourci du Bureau n'est retiré que s'il porte le marqueur Azimut ; une
            # icône gérée n'est retirée que si elle est restée un fichier régulier voisin
            # de l'AppImage. Un fichier ordinaire placé à leur nom est donc préservé.
            remove = ('azimut_real="$2"; rm -f -- "$2"; shift 2; '
                      'for azimut_file in "$@"; do '
                      'case "${azimut_file##*/}" in '
                      '*.desktop) '
                      'managed=0; '
                      'while IFS= read -r line || [ -n "$line" ]; do '
                      '[ "$line" = "X-Azimut-Managed=true" ] && managed=1 && break; '
                      'done < "$azimut_file" 2>/dev/null; '
                      'if [ "$managed" = 1 ] && [ -f "$azimut_file" ] && [ ! -L "$azimut_file" ]; '
                      'then rm -f -- "$azimut_file"; fi ;; '
                      f'{MANAGED_ICON_NAME}) '
                      'if [ -f "$azimut_file" ] && [ ! -L "$azimut_file" ] && '
                      '[ "${azimut_file%/*}" = "${azimut_real%/*}" ]; '
                      'then rm -f -- "$azimut_file"; fi ;; '
                      'azimut.png|azimut.svg) '
                      'case "${azimut_file%/*}" in '
                      '*/icons/hicolor/*/apps) '
                      'if [ -f "$azimut_file" ] && [ ! -L "$azimut_file" ]; '
                      'then rm -f -- "$azimut_file"; fi ;; '
                      'esac ;; '
                      '*) if [ -L "$azimut_file" ]; then rm -f -- "$azimut_file"; fi ;; '
                      'esac; done')
        paths = [str(plan.path), *(str(alias_path) for alias_path in aliases),
                 *(str(entry) for entry in cleanup)]
        return "/bin/sh", ["-c", wait + remove, "azimut-uninstall", str(pid), *paths]
    if plan.method == "dmg":
        if os.name != "posix":
            _unsupported()
        trash = Path(trash_dir) if trash_dir is not None else Path.home() / ".Trash"
        if not trash.is_absolute():
            _invalid_target()
        alert = ('display alert "Azimut" message "Le déplacement vers la Corbeille a '
                 'échoué. Déplacez Azimut.app dans la Corbeille manuellement."')
        script = (
            'cd / 2>/dev/null || cd /tmp; '
            'i=0; while kill -0 "$1" 2>/dev/null && [ "$i" -lt 600 ]; do sleep 0.2; i=$((i+1)); done; '
            'if kill -0 "$1" 2>/dev/null; then exit 1; fi; '
            "alert='" + alert + "'; "
            'if ! mkdir -p "$3"; then osascript -e "$alert" >/dev/null 2>&1 || true; exit 1; fi; '
            'name="${2##*/}"; dest="$3/$name"; n=1; '
            'while [ -e "$dest" ]; do dest="$3/$name-$n"; n=$((n+1)); done; '
            'if ! mv "$2" "$dest"; then osascript -e "$alert" >/dev/null 2>&1 || true; fi'
        )
        return "/bin/sh", ["-c", script, "azimut-uninstall", str(pid),
                           str(plan.path), str(trash)]
    _unsupported()


def clear_update_downloads(cache_root: Path | None = None) -> None:
    """Retire les paquets de mise à jour téléchargés, après une désinstallation.

    Ne lève jamais : un cache non nettoyé ne doit pas empêcher la désinstallation. Les
    préférences, l'historique et les journaux ne sont pas touchés.
    """
    try:
        from azimut.core.updates.service import clear_update_cache

        clear_update_cache(cache_root)
    except Exception:
        log.debug("Cache des mises à jour non nettoyé", exc_info=True)


__all__ = [
    "UninstallError",
    "UninstallPlan",
    "clear_update_downloads",
    "inno_uninstaller_path",
    "launch_inno_uninstaller",
    "prepare_uninstall",
    "remove_system_package_plan",
    "removal_command",
    "windows_portable_removal_command",
]
