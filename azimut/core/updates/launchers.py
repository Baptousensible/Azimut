"""Lanceurs Linux de l'AppImage : lien fixe et raccourcis ``.desktop``, sans Qt.

L'AppImage change de nom à chaque version publiée. Pour qu'un lanceur créé par
l'utilisateur continue de fonctionner, un lien symbolique au nom fixe
``Azimut.AppImage`` est tenu à jour dans le dossier de l'AppImage. Les raccourcis
``.desktop`` du compte qui visaient l'ancien chemin sont aussi redirigés.

Les opérations restent prudentes : un fichier ou dossier qui n'est pas un lien géré
n'est jamais remplacé, et un échec de lanceur ne fait jamais échouer la mise à jour.
"""
from __future__ import annotations

import errno
import os
import stat
import struct
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from azimut import APP_NAME
from azimut.core.icon_sizes import LINUX_HICOLOR_SIZES
from azimut.core.logs import get_logger
from azimut.core.system_tools import find_system_tool

log = get_logger(__name__)

#: Nom fixe du lien voisin qui suit l'AppImage installée (utilisable dans un lanceur).
APPIMAGE_ALIAS_NAME = "Azimut.AppImage"
#: Dossier personnel où ranger l'AppImage et son lien fixe.
APPLICATIONS_DIR_NAME = "Applications"
#: Nom du raccourci créé sur le Bureau.
DESKTOP_ENTRY_NAME = "azimut.desktop"
#: Ligne qui distingue un raccourci créé par Azimut d'un raccourci personnel.
MANAGED_DESKTOP_MARKER = "X-Azimut-Managed=true"
#: Icône copiée à côté de l'AppImage pour le raccourci créé par Azimut (ancien style).
MANAGED_ICON_NAME = ".azimut.png"
#: Nom de l'icône et de l'entrée d'application du compte (thème hicolor, Plank, menus).
ICON_THEME_NAME = "azimut"
#: Fichier d'icône du thème hicolor.
ICON_FILE_NAME = "azimut.png"
#: Fichier vectoriel optionnel du thème hicolor.
ICON_SVG_NAME = "azimut.svg"
#: Classe WM_CLASS de la fenêtre Qt d'Azimut (``QGuiApplication::applicationName()``)
#: et nom du binaire lancé par l'AppImage. Plank/BAMF compare StartupWMClass à cette
#: valeur sans ignorer la casse : la minuscule laisse la fenêtre sans entrée associée.
STARTUP_WM_CLASS = APP_NAME
MAX_DESKTOP_FILE_BYTES = 1024 * 1024
MAX_ICON_FILE_BYTES = 4 * 1024 * 1024
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_EXEC_SPECIAL = frozenset(" \t\n\"'\\><~|&;$*?#()`")
_APPIMAGE_SUFFIX = "-linux-x86_64.AppImage"


def _fsync_dir(path: Path) -> None:
    if os.name != "posix":
        return
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        with suppress(OSError):
            os.fsync(fd)
    finally:
        os.close(fd)


def _lstat(path: Path) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except OSError:
        return None


def link_points_to(link: Path, target: Path) -> bool:
    """Vrai si ``link`` est un lien symbolique qui désigne ``target`` (chemins résolus)."""
    link = Path(link)
    info = _lstat(link)
    if info is None or not stat.S_ISLNK(info.st_mode):
        return False
    try:
        raw = os.readlink(link)
        resolved = (link.parent / raw).resolve(strict=False)
        expected = Path(target).resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return False
    return resolved == expected


def resolve_appimage_file(path: Path) -> Path | None:
    """Fichier régulier désigné par ``path`` (suit un lien symbolique), ou None."""
    path = Path(path)
    info = _lstat(path)
    if info is None:
        return None
    if stat.S_ISREG(info.st_mode):
        try:
            return path.resolve(strict=False)
        except (OSError, RuntimeError):
            return path
    if not stat.S_ISLNK(info.st_mode):
        return None
    try:
        real = path.resolve(strict=True)
        real_info = os.lstat(real)
    except (OSError, RuntimeError, ValueError):
        return None
    if not stat.S_ISREG(real_info.st_mode):
        return None
    return real


def _replace_symlink(link: Path, target: Path) -> bool:
    """Pointe ``link`` vers ``target`` par un lien relatif atomique.

    Un fichier ou dossier existant n'est jamais écrasé. Un lien symbolique existant
    est remplacé atomiquement. Ne lève jamais.
    """
    existing = _lstat(link)
    if existing is not None and not stat.S_ISLNK(existing.st_mode):
        log.warning("Lien AppImage non remplacé, un fichier existe déjà : %s", link)
        return False
    try:
        target_real = Path(target).resolve(strict=False)
        # Le lien est créé dans le dossier réel : un parent lui-même symbolique ne doit
        # pas fausser le chemin relatif inscrit dans le lien.
        base_real = link.parent.resolve(strict=True)
        relative = os.path.relpath(target_real, base_real)
    except (OSError, RuntimeError, ValueError):
        log.warning("Lien AppImage impossible vers %s", target)
        return False
    if existing is None:
        try:
            os.symlink(relative, link)
        except OSError as exc:
            log.warning("Lien AppImage non créé (%s) : %s", link, exc)
            return False
        _fsync_dir(link.parent)
        return True
    temporary: Path | None = None
    for _ in range(20):
        candidate = link.parent / f".{link.name}.new-{os.getpid()}-{time.time_ns()}"
        if not os.path.lexists(candidate):
            temporary = candidate
            break
    if temporary is None:
        log.warning("Lien AppImage non mis à jour : %s", link)
        return False
    try:
        os.symlink(relative, temporary)
        current = _lstat(link)
        if current is None or not stat.S_ISLNK(current.st_mode):
            raise OSError("la cible du lien a changé")
        os.replace(temporary, link)
        temporary = None
        _fsync_dir(link.parent)
        return True
    except OSError as exc:
        log.warning("Lien AppImage non mis à jour (%s) : %s", link, exc)
        return False
    finally:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink()


def appimage_alias_for(target: Path) -> Path | None:
    """Lien fixe voisin qui pointe vers l'AppImage ``target``, ou None."""
    try:
        target = Path(target).resolve(strict=False)
    except (OSError, RuntimeError):
        return None
    alias = target.parent / APPIMAGE_ALIAS_NAME
    if alias == target:
        return None
    if link_points_to(alias, target):
        return alias
    return None


def _dangling_alias_is_stale(alias: Path, folder: Path) -> bool:
    """Vrai si le lien cassé désignait une AppImage versionnée du même dossier.

    Un ``Azimut.AppImage`` cassé qui visait un fichier voisin ``Azimut-…-linux-x86_64.AppImage``
    est un résidu d'une mise à jour interrompue : il peut être répointé. Un lien cassé qui
    visait un autre fichier reste intact.
    """
    try:
        raw = os.readlink(alias)
        candidate = (alias.parent / raw).resolve(strict=False)
        if not _is_versioned_appimage_name(candidate.name):
            return False
        return candidate.parent.resolve(strict=False) == folder
    except (OSError, RuntimeError, ValueError):
        return False


def ensure_appimage_alias(old_target: Path, new_target: Path) -> Path:
    """Maintient le lien fixe après un remplacement d'AppImage.

    Crée ou met à jour le lien ``Azimut.AppImage`` dans le dossier de la nouvelle
    AppImage. Retourne le chemin stable à inscrire dans les raccourcis : le lien fixe
    s'il est utilisable, sinon ``new_target``. Ne remplace jamais un fichier ou dossier
    ordinaire, ni un lien cassé qui visait un autre fichier, et ne lève jamais.
    """
    try:
        new_target = Path(new_target).resolve(strict=False)
    except (OSError, RuntimeError):
        return Path(new_target)
    if os.name != "posix":
        return new_target
    try:
        old_resolved = Path(old_target).resolve(strict=False)
    except (OSError, RuntimeError):
        old_resolved = Path(old_target)
    alias = new_target.parent / APPIMAGE_ALIAS_NAME
    stable = new_target
    if new_target.name != APPIMAGE_ALIAS_NAME:
        info = _lstat(alias)
        if info is None:
            if _replace_symlink(alias, new_target):
                stable = alias
        elif stat.S_ISLNK(info.st_mode):
            try:
                dangling = not alias.exists()
            except OSError:
                dangling = False
            if (link_points_to(alias, old_resolved) or link_points_to(alias, new_target)
                    or (dangling and _dangling_alias_is_stale(alias, new_target.parent))):
                if _replace_symlink(alias, new_target):
                    stable = alias
            else:
                log.warning("Lien fixe AppImage laissé intact, il vise un autre fichier : %s",
                            alias)
        else:
            log.warning("Lien fixe AppImage impossible, un fichier existe déjà : %s", alias)
    return stable


def _appimage_belongs_to_process() -> bool:
    """Vrai si ``$APPIMAGE`` correspond à l'AppImage du processus courant.

    Le runtime AppImage définit ``APPDIR`` (dossier de montage) et y place l'exécutable.
    Une variable ``APPIMAGE`` héritée d'une autre application n'est pas retenue.
    """
    appdir = os.environ.get("APPDIR", "").strip()
    if not appdir or not os.path.isabs(appdir):
        return False
    try:
        appdir_real = os.path.realpath(appdir)
        executable_real = os.path.realpath(sys.executable)
    except (OSError, ValueError):
        return False
    return (executable_real == appdir_real
            or executable_real.startswith(appdir_real.rstrip(os.sep) + os.sep))


def ensure_appimage_launcher(appimage_path: str | os.PathLike[str] | None = None) -> Path | None:
    """Prépare le lien fixe de l'AppImage lancée, sans jamais bloquer le démarrage.

    Sans argument, lit ``$APPIMAGE`` seulement si ``$APPDIR`` contient l'exécutable
    courant. Retourne le chemin stable (l'AppImage elle-même si elle porte déjà le nom
    fixe), ou None hors AppImage ou si le dossier n'est pas modifiable. Répare aussi
    les raccourcis restés sur un ancien fichier voisin disparu. Ne lève jamais.
    """
    if os.name != "posix":
        return None
    if appimage_path is None:
        if not _appimage_belongs_to_process():
            return None
        raw = os.environ.get("APPIMAGE", "")
    else:
        raw = str(appimage_path)
    raw = raw.strip()
    if not raw or not os.path.isabs(raw):
        return None
    real = resolve_appimage_file(Path(raw))
    if real is None:
        return None
    if not os.access(real.parent, os.W_OK | os.X_OK):
        if appimage_path is None:
            try:
                ensure_appimage_desktop_integration(real, real,
                                                    icon_source=_appimage_hicolor_source())
            except Exception:
                log.debug("Intégration du lanceur AppImage non préparée au démarrage",
                          exc_info=True)
        return real
    stable = ensure_appimage_alias(real, real)
    try:
        repair_stale_appimage_shortcuts(real, stable)
    except Exception:
        log.debug("Raccourcis AppImage non réparés au démarrage", exc_info=True)
    if appimage_path is None:
        try:
            ensure_appimage_desktop_integration(real, stable,
                                                icon_source=_appimage_hicolor_source())
        except Exception:
            log.debug("Intégration du lanceur AppImage non préparée au démarrage",
                      exc_info=True)
    return stable


# ── Raccourcis .desktop ───────────────────────────────────────────────────────
def _configured_desktop_dir(home: Path, config_dir: Path) -> Path | None:
    """Dossier du Bureau déclaré dans ``user-dirs.dirs``, ou None."""
    try:
        content = (config_dir / "user-dirs.dirs").read_text(encoding="utf-8",
                                                            errors="replace")
    except OSError:
        return None
    for raw in content.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if not separator or key.strip() != "XDG_DESKTOP_DIR":
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
            value = value[1:-1]
        value = value.replace("${HOME}", str(home)).replace("$HOME", str(home))
        if not value or "$" in value:
            return None
        candidate = Path(value)
        if not candidate.is_absolute():
            return None
        return candidate
    return None


def _shortcut_search_dirs(home: Path | None = None) -> list[Path]:
    """Dossiers de raccourcis du compte : applications et Bureau."""
    if os.name != "posix":
        return []
    base = Path(home) if home is not None else Path.home()
    if home is not None:
        applications = [base / ".local" / "share" / "applications"]
        config = base / ".config"
    else:
        xdg_data = os.environ.get("XDG_DATA_HOME", "")
        data_home = Path(xdg_data) if os.path.isabs(xdg_data) else base / ".local" / "share"
        applications = [data_home / "applications", base / ".local" / "share" / "applications"]
        xdg_config = os.environ.get("XDG_CONFIG_HOME", "")
        config = Path(xdg_config) if os.path.isabs(xdg_config) else base / ".config"
    candidates = [*applications]
    desktop = _configured_desktop_dir(base, config)
    if desktop is not None:
        candidates.append(desktop)
    candidates.append(base / "Desktop")
    directories: list[Path] = []
    seen: set[str] = set()
    for path in candidates:
        key = os.path.normpath(str(path))
        if key in seen:
            continue
        seen.add(key)
        try:
            if path.is_dir():
                directories.append(path)
        except OSError:
            continue
    return directories


def _split_exec_arguments(value: str) -> list[tuple[int, int, str]]:
    """Découpe une valeur ``Exec`` en jetons : début, fin et valeur déquotée."""
    tokens: list[tuple[int, int, str]] = []
    index = 0
    length = len(value)
    while index < length:
        while index < length and value[index] in " \t":
            index += 1
        if index >= length:
            break
        start = index
        decoded: list[str] = []
        quoted = False
        while index < length:
            char = value[index]
            if not quoted and char in " \t":
                break
            if char == '"':
                quoted = not quoted
                index += 1
                continue
            if char == "\\" and index + 1 < length:
                following = value[index + 1]
                if quoted and following not in ('"', "`", "$", "\\"):
                    decoded.append(char)
                    index += 1
                    continue
                decoded.append(following)
                index += 2
                continue
            decoded.append(char)
            index += 1
        # ``%%`` représente un pourcent littéral dans Exec (les codes %f, %U… restent).
        tokens.append((start, index, "".join(decoded).replace("%%", "%")))
    return tokens


def _same_launcher_path(argument: str, old: str) -> bool:
    if argument == old:
        return True
    if not argument or not os.path.isabs(argument) or not os.path.isabs(old):
        return False
    try:
        arg_path = Path(os.path.normpath(argument))
        old_path = Path(os.path.normpath(old))
        if arg_path == old_path:
            return True
        if arg_path.name != old_path.name:
            return False
        # Un dossier parent symbolique (par exemple ~/Apps → /mnt/data/Apps) ne doit pas
        # empêcher la redirection immédiate : on compare les dossiers résolus.
        return arg_path.parent.resolve(strict=False) == old_path.parent.resolve(strict=False)
    except (TypeError, ValueError, OSError, RuntimeError):
        return False


def _quote_exec_argument(argument: str) -> str:
    text = argument.replace("%", "%%")
    if text and not any(char in _EXEC_SPECIAL for char in text):
        return text
    escaped: list[str] = []
    for char in text:
        if char in ('"', "`", "$", "\\"):
            escaped.append("\\")
        escaped.append(char)
    return '"' + "".join(escaped) + '"'


def _desktop_safe(value: str) -> bool:
    """Un chemin réécrit ne doit jamais injecter de ligne dans un fichier .desktop."""
    return not any(char in value for char in ("\r", "\n", "\x00"))


def _rewrite_exec_value(value: str, redirect: Callable[[str], str | None]) -> str | None:
    tokens = _split_exec_arguments(value)
    pieces: list[str] = []
    cursor = 0
    changed = False
    for start, end, argument in tokens:
        replacement = redirect(argument)
        if replacement is not None and _desktop_safe(replacement):
            pieces.append(value[cursor:start])
            pieces.append(_quote_exec_argument(replacement))
            cursor = end
            changed = True
    if not changed:
        return None
    pieces.append(value[cursor:])
    return "".join(pieces)


def _rewrite_tryexec_value(value: str, redirect: Callable[[str], str | None]) -> str | None:
    stripped = value.strip()
    if not stripped:
        return None
    quoted = len(stripped) >= 2 and stripped[0] == '"' and stripped[-1] == '"'
    candidate = stripped[1:-1] if quoted else stripped
    replacement = redirect(candidate)
    if replacement is None or not _desktop_safe(replacement):
        return None
    # TryExec est un simple chemin : on garde le style d'origine (guillemets ou non).
    replacement_text = f'"{replacement}"' if quoted else replacement
    leading = value[: len(value) - len(value.lstrip())]
    trailing = value[len(value.rstrip()):]
    return leading + replacement_text + trailing


def _rewrite_desktop_file(path: Path, redirect: Callable[[str], str | None]) -> bool:
    info = _lstat(path)
    if (info is None or not stat.S_ISREG(info.st_mode)
            or stat.S_ISLNK(info.st_mode)):
        return False
    if hasattr(os, "getuid") and info.st_uid != os.getuid():
        return False
    if info.st_size > MAX_DESKTOP_FILE_BYTES:
        return False
    try:
        data = path.read_bytes()
    except OSError as exc:
        log.debug("Raccourci illisible (%s) : %s", path, exc)
        return False
    if len(data) > MAX_DESKTOP_FILE_BYTES:
        return False
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    lines = text.splitlines(keepends=True)
    changed = False
    for index, raw in enumerate(lines):
        body = raw.rstrip("\r\n")
        ending = raw[len(body):]
        key, separator, value = body.partition("=")
        if not separator:
            continue
        if key == "Exec":
            updated = _rewrite_exec_value(value, redirect)
        elif key == "TryExec":
            updated = _rewrite_tryexec_value(value, redirect)
        else:
            continue
        if updated is not None:
            lines[index] = f"{key}={updated}{ending}"
            changed = True
    if not changed:
        return False
    payload = "".join(lines).encode("utf-8")
    if not _replace_desktop_payload(path, payload, stat.S_IMODE(info.st_mode)):
        return False
    log.info("Raccourci AppImage redirigé : %s", path)
    return True


def _replace_desktop_payload(path: Path, payload: bytes, mode: int) -> bool:
    """Remplace atomiquement un fichier ``.desktop`` régulier du compte."""
    temporary: str | None = None
    try:
        fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp",
                                         dir=path.parent)
        with suppress(AttributeError, OSError):
            os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        current = _lstat(path)
        if (current is None or not stat.S_ISREG(current.st_mode)
                or stat.S_ISLNK(current.st_mode)):
            raise OSError("le fichier a changé")
        os.replace(temporary, path)
        temporary = None
        _fsync_dir(path.parent)
    except OSError as exc:
        log.warning("Fichier .desktop non mis à jour (%s) : %s", path, exc)
        return False
    finally:
        if temporary is not None:
            with suppress(OSError):
                os.unlink(temporary)
    return True


def _rewrite_shortcuts(redirect: Callable[[str], str | None], *,
                       home: Path | None = None) -> list[Path]:
    changed: list[Path] = []
    visited: set[str] = set()
    for directory in _shortcut_search_dirs(home):
        try:
            with os.scandir(directory) as iterator:
                entries = sorted(iterator, key=lambda entry: entry.name)
        except OSError:
            continue
        for entry in entries:
            if not entry.name.lower().endswith(".desktop"):
                continue
            path = directory / entry.name
            key = os.path.normpath(str(path))
            if key in visited:
                continue
            visited.add(key)
            if _rewrite_desktop_file(path, redirect):
                changed.append(path)
    return changed


def rewrite_appimage_shortcuts(old_path: Path, new_path: Path, *,
                               home: Path | None = None) -> list[Path]:
    """Redirige les raccourcis ``.desktop`` du compte de ``old_path`` vers ``new_path``.

    Ne touche qu'aux fichiers ``.desktop`` réguliers du compte, dans les dossiers
    d'applications et le Bureau. Les erreurs sont journalisées : un raccourci non
    modifié ne fait jamais échouer la mise à jour.
    """
    if os.name != "posix":
        return []
    old = os.path.abspath(str(old_path))
    new = os.path.abspath(str(new_path))
    if old == new:
        return []

    def redirect(argument: str) -> str | None:
        return new if _same_launcher_path(argument, old) else None

    return _rewrite_shortcuts(redirect, home=home)


def _is_versioned_appimage_name(name: str) -> bool:
    return (name.startswith("Azimut-") and name.endswith(_APPIMAGE_SUFFIX)
            and len(name) > len("Azimut-") + len(_APPIMAGE_SUFFIX))


def repair_stale_appimage_shortcuts(current_path: Path, stable_path: Path | None = None, *,
                                    home: Path | None = None) -> list[Path]:
    """Redirige les raccourcis qui visaient un ancien fichier voisin disparu.

    Après une mise à jour interrompue entre le remplacement de l'AppImage et la
    réécriture des raccourcis, le démarrage suivant répare les entrées ``.desktop``
    qui pointent vers un fichier ``Azimut-…-linux-x86_64.AppImage`` absent du même
    dossier que l'AppImage courante. Un fichier encore présent ou un autre dossier
    n'est jamais touché.
    """
    if os.name != "posix":
        return []
    try:
        current = Path(current_path).resolve(strict=False)
        folder = current.parent.resolve(strict=False)
        stable = Path(os.path.abspath(stable_path if stable_path is not None else current))
    except (OSError, RuntimeError, ValueError, TypeError):
        return []
    stable_text = str(stable)

    def redirect(argument: str) -> str | None:
        if not argument or not os.path.isabs(argument):
            return None
        try:
            candidate = Path(os.path.normpath(argument))
        except (TypeError, ValueError):
            return None
        if (candidate.name == current.name
                or not _is_versioned_appimage_name(candidate.name)):
            return None
        try:
            if candidate.parent.resolve(strict=False) != folder:
                return None
            if os.path.lexists(candidate):
                return None
        except (OSError, RuntimeError):
            return None
        return stable_text

    return _rewrite_shortcuts(redirect, home=home)


# ── Installation dans ~/Applications et lanceur du Bureau ────────────────────
class AppImageSetupError(RuntimeError):
    """Échec de l'installation de l'AppImage, avec un code stable pour l'interface."""

    def __init__(self, message: str, *, code: str = "appimage_setup_failed") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class AppImageSetup:
    """Résultat de l'installation d'une AppImage dans le dossier Applications."""

    path: Path                              # fichier AppImage réel après installation
    stable: Path                            # lien fixe (ou fichier) à inscrire dans les lanceurs
    moved: bool                             # l'AppImage a changé de dossier
    desktop_shortcut: Path | None           # lanceur du Bureau utilisé ou créé
    created_shortcut: bool                  # un nouveau lanceur a été créé
    updated_shortcuts: tuple[Path, ...] = ()  # raccourcis .desktop réécrits
    desktop_error: str | None = None        # échec de création du lanceur, fichiers déjà rangés


def default_applications_dir(home: Path | None = None) -> Path:
    """Dossier personnel « Applications » du compte (créé à l'installation si besoin)."""
    base = Path(home) if home is not None else Path.home()
    return base / APPLICATIONS_DIR_NAME


def desktop_dir(home: Path | None = None) -> Path:
    """Dossier du Bureau déclaré par XDG, sinon ``~/Desktop``."""
    base = Path(home) if home is not None else Path.home()
    if home is not None:
        config = base / ".config"
    else:
        xdg_config = os.environ.get("XDG_CONFIG_HOME", "")
        config = Path(xdg_config) if os.path.isabs(xdg_config) else base / ".config"
    configured = _configured_desktop_dir(base, config)
    return configured if configured is not None else base / "Desktop"


def user_data_dir(home: Path | None = None) -> Path:
    """Dossier XDG des données du compte (``~/.local/share`` par défaut)."""
    if home is not None:
        return Path(home) / ".local" / "share"
    base = Path.home()
    xdg_data = os.environ.get("XDG_DATA_HOME", "")
    return Path(xdg_data) if os.path.isabs(xdg_data) else base / ".local" / "share"


def user_applications_dir(home: Path | None = None) -> Path:
    """Dossier des entrées d'application du compte (menu, Plank)."""
    return user_data_dir(home) / "applications"


def user_icon_theme_dir(home: Path | None = None, theme: str = "hicolor") -> Path:
    """Dossier du thème d'icônes du compte."""
    return user_data_dir(home) / "icons" / theme


def _user_application_dirs(home: Path | None = None) -> list[Path]:
    if home is not None:
        return [user_applications_dir(home)]
    candidates: list[Path] = []
    xdg_data = os.environ.get("XDG_DATA_HOME", "")
    if os.path.isabs(xdg_data):
        candidates.append(Path(xdg_data) / "applications")
    candidates.append(Path.home() / ".local" / "share" / "applications")
    directories: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        key = os.path.normpath(str(candidate))
        if key not in seen:
            seen.add(key)
            directories.append(candidate)
    return directories


def current_appimage_file() -> Path | None:
    """Fichier AppImage réel du processus courant, ou None hors AppImage."""
    if os.name != "posix" or not _appimage_belongs_to_process():
        return None
    raw = os.environ.get("APPIMAGE", "").strip()
    if not raw or not os.path.isabs(raw):
        return None
    return resolve_appimage_file(Path(raw))


def _desktop_entry_text(path: Path) -> str | None:
    """Texte d'un raccourci régulier du compte, ou None s'il est refusé ou illisible."""
    info = _lstat(path)
    if info is None or not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
        return None
    if hasattr(os, "getuid") and info.st_uid != os.getuid():
        return None
    if info.st_size > MAX_DESKTOP_FILE_BYTES:
        return None
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if len(data) > MAX_DESKTOP_FILE_BYTES:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _desktop_entry_arguments(path: Path) -> list[str]:
    """Jetons de Exec et TryExec d'un raccourci du compte, ou liste vide."""
    text = _desktop_entry_text(path)
    if text is None:
        return []
    arguments: list[str] = []
    for raw in text.splitlines():
        key, separator, value = raw.partition("=")
        if not separator:
            continue
        if key == "Exec":
            arguments.extend(argument for _start, _end, argument
                             in _split_exec_arguments(value))
        elif key == "TryExec":
            candidate = value.strip()
            if len(candidate) >= 2 and candidate[0] == '"' and candidate[-1] == '"':
                candidate = candidate[1:-1]
            if candidate:
                arguments.append(candidate)
    return arguments


def _desktop_entry_has_marker(path: Path) -> bool:
    text = _desktop_entry_text(path)
    return text is not None and MANAGED_DESKTOP_MARKER in text.splitlines()


def _desktop_entry_icon(path: Path) -> Path | None:
    text = _desktop_entry_text(path)
    if text is None:
        return None
    for raw in text.splitlines():
        key, separator, value = raw.partition("=")
        if separator and key == "Icon" and value.strip():
            icon = Path(value.strip())
            return icon if icon.is_absolute() else None
    return None


def _desktop_entry_is_azimut(path: Path) -> bool:
    """Vrai si le raccourci lance une AppImage d'Azimut ou est un ancien azimut.desktop."""
    if any(_looks_like_azimut_appimage(argument)
           for argument in _desktop_entry_arguments(path)):
        return True
    if path.name.casefold() != DESKTOP_ENTRY_NAME:
        return False
    text = _desktop_entry_text(path)
    if text is None:
        return False
    for raw in text.splitlines():
        key, separator, value = raw.partition("=")
        if separator and key == "Name" and value.strip() == "Azimut":
            return True
    return False


def _looks_like_azimut_appimage(argument: str) -> bool:
    """Vrai si le chemin d'un jeton Exec/TryExec désigne une AppImage d'Azimut."""
    if not argument or not os.path.isabs(argument) or not _desktop_safe(argument):
        return False
    name = os.path.basename(os.path.normpath(argument))
    if name == APPIMAGE_ALIAS_NAME or _is_versioned_appimage_name(name):
        return True
    lowered = name.lower()
    return lowered.startswith("azimut") and lowered.endswith(".appimage")


def _desktop_launchers(desktop: Path) -> list[Path]:
    """Raccourcis ``.desktop`` du Bureau qui lancent une AppImage d'Azimut."""
    try:
        with os.scandir(desktop) as iterator:
            entries = sorted(iterator, key=lambda entry: entry.name)
    except OSError:
        return []
    launchers: list[Path] = []
    for entry in entries:
        if not entry.name.lower().endswith(".desktop"):
            continue
        path = desktop / entry.name
        if _desktop_entry_is_azimut(path):
            launchers.append(path)
    return launchers


def _shortcut_targets(shortcut: Path, stable: Path) -> bool:
    """Vrai si le raccourci lance déjà le chemin stable demandé."""
    stable_text = os.path.abspath(str(stable))
    return any(_same_launcher_path(argument, stable_text)
               for argument in _desktop_entry_arguments(shortcut))


def redirect_appimage_shortcuts(stable_path: Path, *,
                               home: Path | None = None) -> list[Path]:
    """Redirige tout raccourci ``.desktop`` du compte qui lance une AppImage d'Azimut.

    Les entrées du Bureau et du menu qui visaient une autre version ou un autre
    emplacement sont réécrites vers ``stable_path``. Un raccourci qui ne concerne pas
    une AppImage d'Azimut n'est jamais modifié.
    """
    if os.name != "posix":
        return []
    try:
        stable = os.path.abspath(str(stable_path))
    except (OSError, TypeError, ValueError):
        return []

    def redirect(argument: str) -> str | None:
        if not argument or _same_launcher_path(argument, stable):
            return None
        if argument in ("Azimut", "azimut"):
            return stable
        if not os.path.isabs(argument):
            return None
        return stable if _looks_like_azimut_appimage(argument) else None

    return _rewrite_shortcuts(redirect, home=home)


def appimage_setup_needed(appimage_path: str | os.PathLike[str], *,
                          home: Path | None = None) -> bool:
    """Vrai si l'AppImage n'est pas dans ``~/Applications`` ou manque d'un lanceur Bureau."""
    if os.name != "posix":
        return False
    try:
        real = resolve_appimage_file(Path(appimage_path))
    except (TypeError, ValueError):
        return False
    if real is None:
        return False
    try:
        in_applications = (real.parent.resolve(strict=False)
                           == default_applications_dir(home).resolve(strict=False))
    except (OSError, RuntimeError):
        in_applications = False
    if not in_applications:
        return True
    stable = appimage_alias_for(real) or real
    return not any(_shortcut_targets(shortcut, stable)
                   for shortcut in _desktop_launchers(desktop_dir(home)))


def _prepare_icon(icon_source: Path | None, applications: Path) -> Path | None:
    """Copie l'icône de l'AppImage à côté d'elle pour le lanceur, ou None."""
    if icon_source is None:
        return None
    try:
        source = Path(icon_source)
        info = os.lstat(source)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_DESKTOP_FILE_BYTES:
            return None
        data = source.read_bytes()
    except OSError:
        return None
    destination = applications / MANAGED_ICON_NAME
    descriptor = -1
    temporary: Path | None = None
    try:
        descriptor, temp_name = tempfile.mkstemp(prefix=".azimut-icon-", suffix=".tmp",
                                                 dir=applications)
        temporary = Path(temp_name)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                descriptor = -1
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        finally:
            if descriptor >= 0:
                os.close(descriptor)
        os.chmod(temporary, 0o644)
        os.replace(temporary, destination)
        temporary = None
        _fsync_dir(applications)
        return destination
    except OSError as exc:
        log.debug("Icône AppImage non copiée : %s", exc)
        return None
    finally:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink()


def _new_desktop_shortcut_path(desktop: Path) -> Path | None:
    """Nom libre pour un nouveau raccourci, sans jamais écraser un fichier existant."""
    candidates = [desktop / DESKTOP_ENTRY_NAME, desktop / "azimut-lanceur.desktop"]
    candidates.extend(desktop / f"azimut-lanceur-{index}.desktop"
                      for index in range(2, 100))
    for candidate in candidates:
        if not os.path.lexists(candidate):
            return candidate
    return None


def _desktop_entry_content(stable: Path, icon_value: str) -> str:
    """Contenu d'une entrée ``.desktop`` gérée qui lance ``stable``."""
    exec_path = _quote_exec_argument(str(stable))
    # TryExec est un chemin, pas une ligne de commande : ni guillemets forcés ni %%.
    try_exec = str(stable)
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Version=1.0\n"
        "Name=Azimut\n"
        "GenericName=Utilitaires pour fichiers\n"
        "Comment=Suite d'utilitaires pour fichiers photo, vidéo, audio et JSON\n"
        f"Exec={exec_path} %U\n"
        f"TryExec={try_exec}\n"
        f"Icon={icon_value}\n"
        "Terminal=false\n"
        "Categories=Utility;Graphics;AudioVideo;\n"
        "Keywords=photo;video;audio;convert;dedup;rename;tags;\n"
        "StartupNotify=true\n"
        f"StartupWMClass={STARTUP_WM_CLASS}\n"
        f"{MANAGED_DESKTOP_MARKER}\n"
    )


def _create_desktop_shortcut(desktop: Path, stable: Path,
                             icon: Path | None) -> Path:
    """Écrit un nouveau raccourci du Bureau qui lance ``stable``."""
    try:
        desktop.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise AppImageSetupError(
            f"Le dossier du Bureau « {desktop} » n'a pas pu être créé : {exc}",
            code="desktop_failed") from exc
    if not desktop.is_dir():
        raise AppImageSetupError(
            f"Le dossier du Bureau « {desktop} » est introuvable.", code="desktop_failed")
    if not _desktop_safe(str(stable)):
        raise AppImageSetupError(
            "Le chemin de l'AppImage contient un caractère interdit dans un lanceur.",
            code="desktop_failed")
    path = _new_desktop_shortcut_path(desktop)
    if path is None:
        raise AppImageSetupError(
            "Aucun nom de raccourci libre sur le Bureau.", code="desktop_failed")
    icon_value = ICON_THEME_NAME
    if icon is not None and _desktop_safe(str(icon)):
        icon_value = str(icon)
    content = _desktop_entry_content(stable, icon_value)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags, 0o755)
    except OSError as exc:
        raise AppImageSetupError(
            f"Le raccourci « {path} » n'a pas pu être créé : {exc}",
            code="desktop_failed") from exc
    try:
        with os.fdopen(descriptor, "wb") as handle:
            descriptor = -1
            handle.write(content.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
            with suppress(OSError):
                os.fchmod(handle.fileno(), 0o755)
    except OSError as exc:
        with suppress(OSError):
            path.unlink()
        raise AppImageSetupError(
            f"Le raccourci « {path} » n'a pas pu être écrit : {exc}",
            code="desktop_failed") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    _fsync_dir(desktop)
    return path


def _mark_desktop_trusted(path: Path) -> None:
    """Autorise le lancement du raccourci sur GNOME quand gio et ses métadonnées existent.

    Best effort : un bureau sans GVFS ou sans gio ignore simplement cette étape.
    """
    if os.name != "posix":
        return
    try:
        gio = find_system_tool("gio")
        if gio is None:
            return
        subprocess.run(
            [gio, "set", "-t", "string", str(path), "metadata::trusted", "true"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=3, check=False)
    except (OSError, ValueError, subprocess.SubprocessError):
        log.debug("Marquage du raccourci comme digne de confiance ignoré : %s", path)


def _appimage_target_texts(appimage_path: str | os.PathLike[str]) -> list[str]:
    try:
        real = resolve_appimage_file(Path(appimage_path))
    except (TypeError, ValueError):
        return []
    if real is None:
        return []
    targets = [real]
    alias = appimage_alias_for(real)
    if alias is not None:
        targets.append(alias)
    # Le lien fixe peut avoir été supprimé à la main : les raccourcis qui le visent restent
    # ceux d'Azimut et doivent encore être retrouvés (désinstallation, icône, entrée).
    standard = real.parent / APPIMAGE_ALIAS_NAME
    if all(os.path.normpath(str(existing)) != os.path.normpath(str(standard))
           for existing in targets):
        targets.append(standard)
    return [os.path.abspath(str(target)) for target in targets]


def _managed_desktop_entries_in(directories: list[Path],
                                target_texts: list[str]) -> list[Path]:
    """Entrées ``.desktop`` gérées par Azimut qui lancent l'une des cibles."""
    if not target_texts:
        return []
    entries: list[Path] = []
    seen: set[str] = set()
    for directory in directories:
        try:
            with os.scandir(directory) as iterator:
                listing = sorted(iterator, key=lambda entry: entry.name)
        except OSError:
            continue
        for entry in listing:
            if not entry.name.lower().endswith(".desktop"):
                continue
            path = directory / entry.name
            key = os.path.normpath(str(path))
            if key in seen or not _desktop_entry_has_marker(path):
                continue
            seen.add(key)
            arguments = _desktop_entry_arguments(path)
            if any(_same_launcher_path(argument, text)
                   for argument in arguments for text in target_texts):
                entries.append(path)
    return entries


def managed_desktop_shortcuts(appimage_path: str | os.PathLike[str], *,
                              home: Path | None = None) -> list[Path]:
    """Raccourcis du Bureau créés par Azimut pour cette AppImage (marqueur interne)."""
    if os.name != "posix":
        return []
    target_texts = _appimage_target_texts(appimage_path)
    if not target_texts:
        return []
    return _managed_desktop_entries_in([desktop_dir(home)], target_texts)


def managed_application_entries(appimage_path: str | os.PathLike[str], *,
                                home: Path | None = None) -> list[Path]:
    """Entrées d'application du compte créées par Azimut pour cette AppImage."""
    if os.name != "posix":
        return []
    target_texts = _appimage_target_texts(appimage_path)
    if not target_texts:
        return []
    return _managed_desktop_entries_in(_user_application_dirs(home), target_texts)


def managed_theme_icons(*, home: Path | None = None) -> list[Path]:
    """Icônes du thème hicolor installées par Azimut dans le compte (fichiers réguliers)."""
    if os.name != "posix":
        return []
    root = user_icon_theme_dir(home)
    relatives = [Path(f"{size}x{size}") / "apps" / ICON_FILE_NAME
                 for size in LINUX_HICOLOR_SIZES]
    relatives.append(Path("scalable") / "apps" / ICON_SVG_NAME)
    icons: list[Path] = []
    for relative in relatives:
        path = root / relative
        info = _lstat(path)
        if info is None or not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
            continue
        if hasattr(os, "getuid") and info.st_uid != os.getuid():
            continue
        icons.append(path)
    return icons


def managed_theme_icon_in_use(appimage_path: str | os.PathLike[str], *,
                               home: Path | None = None) -> bool:
    """Vrai si un raccourci ou l'entrée gérée de cette AppImage utilise ``Icon=azimut``."""
    if os.name != "posix":
        return False
    target_texts = _appimage_target_texts(appimage_path)
    if not target_texts:
        return False
    entries = _managed_desktop_entries_in([desktop_dir(home)], target_texts)
    entries.extend(_managed_desktop_entries_in(_user_application_dirs(home), target_texts))
    for path in entries:
        text = _desktop_entry_text(path)
        if text is None:
            continue
        for raw in text.splitlines():
            key, separator, value = raw.partition("=")
            if separator and key == "Icon" and value.strip() == ICON_THEME_NAME:
                return True
    return False


def managed_legacy_icon(appimage_path: str | os.PathLike[str]) -> Path | None:
    """Ancienne icône ``.azimut.png`` copiée près de l'AppImage, si elle y est encore."""
    if os.name != "posix":
        return None
    try:
        real = resolve_appimage_file(Path(appimage_path))
    except (TypeError, ValueError):
        return None
    if real is None:
        return None
    icon = real.parent / MANAGED_ICON_NAME
    info = _lstat(icon)
    if info is None or not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
        return None
    if hasattr(os, "getuid") and info.st_uid != os.getuid():
        return None
    return icon


# ── Thème d'icônes hicolor et entrée d'application (Plank, menus) ─────────────
def _png_dimensions(data: bytes) -> tuple[int, int] | None:
    if len(data) < 24 or not data.startswith(_PNG_MAGIC) or data[12:16] != b"IHDR":
        return None
    width, height = struct.unpack(">II", data[16:24])
    return width, height


def _read_icon_source_file(path: Path, *, expected_size: int | None = None) -> bytes | None:
    """Octets d'une icône régulière bornée (lien refusé), ou None si taille ou format diffère."""
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
            return None
        if info.st_size > MAX_ICON_FILE_BYTES:
            return None
        data = path.read_bytes()
    except (OSError, ValueError):
        return None
    if len(data) > MAX_ICON_FILE_BYTES:
        return None
    if expected_size is not None and _png_dimensions(data) != (expected_size, expected_size):
        return None
    return data


def _read_svg_icon_file(path: Path) -> bytes | None:
    data = _read_icon_source_file(path)
    if data is None:
        return None
    head = data[:4096].lstrip().lower()
    if not (head.startswith(b"<svg") or head.startswith(b"<?xml")) or b"<svg" not in head:
        return None
    return data


def _store_icon_file(destination: Path, data: bytes, *, root: Path) -> bool:
    """Écrit une icône du thème du compte sans suivre ni écraser un lien ou dossier."""
    if os.name != "posix":
        return False
    try:
        root_real = root.resolve(strict=True)
    except (OSError, RuntimeError):
        return False
    existing = _lstat(destination)
    if existing is not None:
        if not stat.S_ISREG(existing.st_mode) or stat.S_ISLNK(existing.st_mode):
            return False
        if hasattr(os, "getuid") and existing.st_uid != os.getuid():
            return False
        if existing.st_size == len(data):
            try:
                if destination.read_bytes() == data:
                    return True
            except OSError:
                return False
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        parent_real = destination.parent.resolve(strict=True)
    except (OSError, RuntimeError):
        return False
    if parent_real != root_real and root_real not in parent_real.parents:
        return False
    temporary: str | None = None
    try:
        fd, temporary = tempfile.mkstemp(prefix=f".{destination.name}.", suffix=".tmp",
                                         dir=destination.parent)
        with suppress(AttributeError, OSError):
            os.fchmod(fd, 0o644)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        current = _lstat(destination)
        if (current is not None and (not stat.S_ISREG(current.st_mode)
                                     or stat.S_ISLNK(current.st_mode))):
            raise OSError("la destination a changé")
        os.replace(temporary, destination)
        temporary = None
        _fsync_dir(destination.parent)
        return True
    except OSError as exc:
        log.debug("Icône du thème non installée (%s) : %s", destination, exc)
        return False
    finally:
        if temporary is not None:
            with suppress(OSError):
                os.unlink(temporary)


def _install_icon_theme(icon_source: Path | None, home: Path | None = None) -> bool:
    """Copie le jeu hicolor de l'AppImage vers le thème du compte.

    Seul un dossier contenant des PNG valides aux dimensions de leur dossier est retenu.
    Retourne True si l'icône 48 px est présente dans le thème du compte après l'opération.
    Ne lève jamais.
    """
    if icon_source is None or os.name != "posix":
        return False
    try:
        source = Path(icon_source)
        if not source.is_dir() or source.is_symlink():
            return False
        root = user_icon_theme_dir(home)
        root.mkdir(parents=True, exist_ok=True)
        if not root.is_dir():
            return False
    except OSError:
        return False
    icons: dict[Path, bytes] = {}
    for size in LINUX_HICOLOR_SIZES:
        data = _read_icon_source_file(
            source / f"{size}x{size}" / "apps" / ICON_FILE_NAME, expected_size=size)
        if data is not None:
            icons[Path(f"{size}x{size}") / "apps" / ICON_FILE_NAME] = data
    required = Path("48x48") / "apps" / ICON_FILE_NAME
    if required not in icons:
        return False
    # L'icône 48 px est écrite en premier : sans elle, aucune autre taille n'est copiée.
    if not _store_icon_file(root / required, icons[required], root=root):
        return False
    for relative, data in icons.items():
        if relative != required:
            _store_icon_file(root / relative, data, root=root)
    svg = _read_svg_icon_file(source / "scalable" / "apps" / ICON_SVG_NAME)
    if svg is not None:
        _store_icon_file(root / "scalable" / "apps" / ICON_SVG_NAME, svg, root=root)
    return True


def _write_new_application_entry(path: Path, content: str) -> bool:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = -1
    created = False
    try:
        descriptor = os.open(path, flags, 0o644)
        created = True
        with os.fdopen(descriptor, "wb") as handle:
            descriptor = -1
            handle.write(content.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        if created:
            with suppress(OSError):
                path.unlink()
        log.debug("Entrée d'application non créée (%s) : %s", path, exc)
        return False
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    _fsync_dir(path.parent)
    return True


def _system_application_entry_exists() -> bool:
    raw_dirs = os.environ.get("XDG_DATA_DIRS", "/usr/local/share:/usr/share")
    for raw in raw_dirs.split(":"):
        if not raw or not os.path.isabs(raw):
            continue
        try:
            if os.path.lexists(Path(raw) / "applications" / DESKTOP_ENTRY_NAME):
                return True
        except OSError:
            continue
    return False


def ensure_application_entry(stable_path: Path, *, home: Path | None = None,
                             icon_value: str = ICON_THEME_NAME) -> Path | None:
    """Crée ou met à jour l'entrée d'application du compte pour Plank et les menus.

    Une entrée gérée (marqueur Azimut) est mise à jour ; une entrée personnelle ou un
    paquet système n'est jamais remplacé. Ne lève jamais.
    """
    if os.name != "posix":
        return None
    try:
        stable = Path(stable_path)
        if not stable.is_absolute() or not _desktop_safe(str(stable)):
            return None
        icon = icon_value if _desktop_safe(icon_value) else ICON_THEME_NAME
        applications = user_applications_dir(home)
        path = applications / DESKTOP_ENTRY_NAME
        existing = _lstat(path)
        if existing is None and home is None and _system_application_entry_exists():
            return None
        if existing is not None:
            if (not stat.S_ISREG(existing.st_mode) or stat.S_ISLNK(existing.st_mode)
                    or (hasattr(os, "getuid") and existing.st_uid != os.getuid())):
                return None
            text = _desktop_entry_text(path)
            if text is None or MANAGED_DESKTOP_MARKER not in text.splitlines():
                return None
            desired = _desktop_entry_content(stable, icon)
            if text == desired:
                return path
            applications.mkdir(parents=True, exist_ok=True)
            if not _replace_desktop_payload(path, desired.encode("utf-8"),
                                            stat.S_IMODE(existing.st_mode)):
                return None
            log.info("Entrée d'application Azimut mise à jour : %s", path)
            return path
        applications.mkdir(parents=True, exist_ok=True)
        if not applications.is_dir():
            return None
        content = _desktop_entry_content(stable, icon)
        if not _write_new_application_entry(path, content):
            return None
        log.info("Entrée d'application Azimut créée : %s", path)
        return path
    except (OSError, TypeError, ValueError):
        log.debug("Entrée d'application Azimut non préparée", exc_info=True)
        return None


def _shortcut_uses_legacy_icon(path: Path) -> bool:
    icon = _desktop_entry_icon(path)
    return icon is not None and icon.name == MANAGED_ICON_NAME


def _rewrite_managed_entry(path: Path, icon_value: str | None) -> bool:
    """Met à jour ``Icon`` et ``StartupWMClass`` d'un raccourci géré (ou resté sur ``.azimut.png``).

    Seul le groupe ``[Desktop Entry]`` est modifié. La classe de fenêtre n'est corrigée
    que sur les raccourcis gérés : une valeur en minuscules (``azimut``) ne correspond
    pas au WM_CLASS de Qt (``Azimut``) et Plank affiche alors l'icône basse résolution de
    la fenêtre au lieu de celle du thème. Avec ``icon_value`` à None (thème hicolor non
    installé), seule ``StartupWMClass`` est corrigée et ``Icon`` reste inchangée.
    """
    if icon_value is not None and not _desktop_safe(icon_value):
        return False
    text = _desktop_entry_text(path)
    if text is None:
        return False
    lines = text.splitlines(keepends=True)
    managed = MANAGED_DESKTOP_MARKER in text.splitlines()
    if not managed and (icon_value is None or not _shortcut_uses_legacy_icon(path)):
        return False
    changed = False
    has_wmclass = False
    marker_index: int | None = None
    section: str | None = None
    for index, raw in enumerate(lines):
        body = raw.rstrip("\r\n")
        stripped = body.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped
            continue
        if section != "[Desktop Entry]":
            continue
        if stripped == MANAGED_DESKTOP_MARKER:
            if marker_index is None:
                marker_index = index
            continue
        ending = raw[len(body):]
        key, separator, value = body.partition("=")
        if not separator:
            continue
        if key == "Icon":
            if icon_value is not None and value.strip() != icon_value:
                lines[index] = f"Icon={icon_value}{ending}"
                changed = True
        elif key == "StartupWMClass" and managed:
            has_wmclass = True
            if value.strip() != STARTUP_WM_CLASS:
                lines[index] = f"StartupWMClass={STARTUP_WM_CLASS}{ending}"
                changed = True
    if managed and not has_wmclass and marker_index is not None:
        ending = lines[marker_index][len(lines[marker_index].rstrip("\r\n")):] or "\n"
        lines.insert(marker_index, f"StartupWMClass={STARTUP_WM_CLASS}{ending}")
        changed = True
    if not changed:
        return False
    info = _lstat(path)
    if info is None:
        return False
    payload = "".join(lines).encode("utf-8")
    if _replace_desktop_payload(path, payload, stat.S_IMODE(info.st_mode)):
        log.info("Raccourci Azimut mis à jour : %s", path)
        return True
    return False


def _appimage_shortcut_entries(directories: list[Path],
                               target_texts: list[str]) -> list[Path]:
    """Raccourcis d'Azimut (gérés ou ancienne icône ``.azimut.png``) pour ces cibles."""
    if not target_texts:
        return []
    entries: list[Path] = []
    seen: set[str] = set()
    for directory in directories:
        try:
            with os.scandir(directory) as iterator:
                listing = sorted(iterator, key=lambda entry: entry.name)
        except OSError:
            continue
        for entry in listing:
            if not entry.name.lower().endswith(".desktop"):
                continue
            path = directory / entry.name
            key = os.path.normpath(str(path))
            if key in seen:
                continue
            seen.add(key)
            if not (_desktop_entry_has_marker(path) or _shortcut_uses_legacy_icon(path)):
                continue
            arguments = _desktop_entry_arguments(path)
            if any(_same_launcher_path(argument, text)
                   for argument in arguments for text in target_texts):
                entries.append(path)
    return entries


def _migrate_managed_shortcuts(target_texts: list[str], icon_value: str | None, *,
                               home: Path | None = None) -> list[Path]:
    """Met à jour les raccourcis gérés ; l'entrée d'application reste à ensure_application_entry."""
    excluded = {
        os.path.normpath(str(directory / DESKTOP_ENTRY_NAME))
        for directory in _user_application_dirs(home)
    }
    changed: list[Path] = []
    for path in _appimage_shortcut_entries(_shortcut_search_dirs(home), target_texts):
        if os.path.normpath(str(path)) in excluded:
            continue
        if _rewrite_managed_entry(path, icon_value):
            changed.append(path)
    return changed


def _has_valid_hicolor_theme(directory: Path) -> bool:
    """Vrai si ``directory`` contient le jeu hicolor minimal utilisable (PNG 48 px valide)."""
    try:
        if not directory.is_dir() or directory.is_symlink():
            return False
    except OSError:
        return False
    required = directory / "48x48" / "apps" / ICON_FILE_NAME
    return _read_icon_source_file(required, expected_size=48) is not None


def appimage_icon_source() -> Path | None:
    """Icônes embarquées dans l'AppImage du processus courant : hicolor sinon azimut.png."""
    appdir = os.environ.get("APPDIR", "").strip()
    if not appdir or not os.path.isabs(appdir):
        return None
    root = Path(appdir)
    hicolor = root / "usr" / "share" / "icons" / "hicolor"
    candidate = root / "azimut.png"
    try:
        if _has_valid_hicolor_theme(hicolor):
            return hicolor
        return candidate if candidate.is_file() and not candidate.is_symlink() else None
    except OSError:
        return None


def _appimage_hicolor_source() -> Path | None:
    """Dossier hicolor embarqué dans l'AppImage du processus courant, ou None."""
    source = appimage_icon_source()
    if source is None or source.name != "hicolor":
        return None
    return source


def ensure_appimage_desktop_integration(appimage_path: str | os.PathLike[str],
                                        stable_path: Path | None = None, *,
                                        icon_source: Path | None = None,
                                        home: Path | None = None) -> bool:
    """Installe icônes et entrée d'application du compte pour un lanceur net.

    Plank et les menus trouvent l'icône par son nom (thème hicolor) et rattachent la
    fenêtre à son entrée ``.desktop`` grâce à ``StartupWMClass=Azimut``, la classe
    WM_CLASS réelle de la fenêtre Qt. Sans jeu hicolor valide, elle ne crée pas
    l'entrée d'application et laisse l'icône des raccourcis inchangée, mais corrige
    quand même ``StartupWMClass`` dans les raccourcis gérés. Ne lève jamais.
    """
    if os.name != "posix":
        return False
    try:
        real = resolve_appimage_file(Path(appimage_path))
    except (TypeError, ValueError):
        return False
    if real is None:
        return False
    try:
        if stable_path is not None:
            stable = Path(stable_path)
        else:
            stable = appimage_alias_for(real) or real
    except (OSError, RuntimeError, TypeError, ValueError):
        return False
    source = icon_source if icon_source is not None else _appimage_hicolor_source()
    theme_installed = _install_icon_theme(source, home)
    targets = _appimage_target_texts(real)
    stable_text = os.path.abspath(str(stable))
    if stable_text not in targets:
        targets.append(stable_text)
    try:
        _migrate_managed_shortcuts(
            targets, ICON_THEME_NAME if theme_installed else None, home=home)
    except Exception:
        log.debug("Raccourcis AppImage non mis à jour", exc_info=True)
    if not theme_installed:
        return False
    ensure_application_entry(stable, home=home, icon_value=ICON_THEME_NAME)
    return True


def managed_desktop_icon(shortcut: Path,
                         appimage_path: str | os.PathLike[str]) -> Path | None:
    """Icône copiée par Azimut pour un raccourci géré, toujours un fichier régulier du compte."""
    if os.name != "posix":
        return None
    icon = _desktop_entry_icon(shortcut)
    if icon is None or icon.name != MANAGED_ICON_NAME:
        return None
    try:
        real = resolve_appimage_file(Path(appimage_path))
    except (TypeError, ValueError):
        return None
    if real is None:
        return None
    try:
        if icon.parent.resolve(strict=False) != real.parent.resolve(strict=False):
            return None
        info = os.lstat(icon)
    except (OSError, RuntimeError):
        return None
    if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
        return None
    if hasattr(os, "getuid") and info.st_uid != os.getuid():
        return None
    return icon


def _copy_and_remove_appimage(source: Path, destination: Path) -> None:
    """Copie vérifiable d'une AppImage vers un autre système de fichiers, puis retire la source."""
    descriptor = -1
    temporary: Path | None = None
    try:
        info = os.stat(source)
        mode = stat.S_IMODE(info.st_mode)
        descriptor, temp_name = tempfile.mkstemp(prefix=f".{destination.name}.",
                                                 suffix=".part", dir=destination.parent)
        temporary = Path(temp_name)
        os.fchmod(descriptor, mode)
        source_descriptor = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            with os.fdopen(source_descriptor, "rb") as reader:
                source_descriptor = -1
                with os.fdopen(descriptor, "wb") as writer:
                    descriptor = -1
                    while True:
                        chunk = reader.read(1024 * 1024)
                        if not chunk:
                            break
                        writer.write(chunk)
                    writer.flush()
                    os.fsync(writer.fileno())
        finally:
            if source_descriptor >= 0:
                os.close(source_descriptor)
        if os.path.lexists(destination):
            raise AppImageSetupError(
                f"Un fichier du même nom existe déjà : {destination}",
                code="destination_exists")
        os.replace(temporary, destination)
        temporary = None
        _fsync_dir(destination.parent)
        try:
            source.unlink()
        except OSError as exc:
            with suppress(OSError):
                destination.unlink()
            _fsync_dir(destination.parent)
            raise AppImageSetupError(
                f"Le déplacement de « {source} » a échoué : {exc}",
                code="move_failed") from exc
        _fsync_dir(source.parent)
    except AppImageSetupError:
        raise
    except OSError as exc:
        raise AppImageSetupError(
            f"La copie de « {source} » vers « {destination} » a échoué : {exc}",
            code="move_failed") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink()


def _move_appimage_file(source: Path, destination: Path) -> None:
    """Déplace l'AppImage sans écraser de fichier existant, même entre disques."""
    if os.path.lexists(destination):
        raise AppImageSetupError(
            f"Un fichier du même nom existe déjà : {destination}",
            code="destination_exists")
    try:
        # Un lien physique donne un déplacement atomique sans écrasement ; les systèmes
        # de fichiers sans lien physique (FAT, exFAT…) passent par la copie vérifiée.
        os.link(source, destination)
    except FileExistsError as exc:
        raise AppImageSetupError(
            f"Un fichier du même nom existe déjà : {destination}",
            code="destination_exists") from exc
    except OSError as exc:
        if exc.errno in (errno.EXDEV, errno.EPERM, errno.EACCES, errno.ENOTSUP,
                         getattr(errno, "EOPNOTSUPP", errno.ENOTSUP)):
            _copy_and_remove_appimage(source, destination)
            return
        raise AppImageSetupError(
            f"Le déplacement de « {source} » vers « {destination} » a échoué : {exc}",
            code="move_failed") from exc
    try:
        source.unlink()
    except OSError as exc:
        with suppress(OSError):
            destination.unlink()
        raise AppImageSetupError(
            f"Le déplacement de « {source} » a échoué : {exc}",
            code="move_failed") from exc
    _fsync_dir(source.parent)
    _fsync_dir(destination.parent)


def _is_current_appimage(real: Path) -> bool:
    if os.name != "posix" or not _appimage_belongs_to_process():
        return False
    raw = os.environ.get("APPIMAGE", "").strip()
    if not raw or not os.path.isabs(raw):
        return False
    current = resolve_appimage_file(Path(raw))
    if current is None:
        try:
            current = Path(raw).resolve(strict=False)
        except (OSError, RuntimeError):
            return False
    try:
        return current.resolve(strict=False) == real.resolve(strict=False)
    except (OSError, RuntimeError):
        return False


def install_appimage(appimage_path: str | os.PathLike[str], *,
                     home: Path | None = None,
                     icon_source: Path | None = None) -> AppImageSetup:
    """Range l'AppImage et son lien fixe dans ``~/Applications`` et prépare le Bureau.

    Le fichier garde son nom versionné ; ``Azimut.AppImage`` devient un lien relatif vers
    lui. Un raccourci Azimut déjà présent sur le Bureau est mis à jour au lieu d'en créer
    un second. Les raccourcis du menu et du Bureau qui visaient l'ancien chemin suivent
    aussi le déplacement. Ne remplace jamais un fichier ordinaire et ne lève que
    ``AppImageSetupError``.
    """
    if os.name != "posix":
        raise AppImageSetupError(
            "L'installation de l'AppImage n'est possible que sous Linux.", code="unsupported")
    try:
        real = resolve_appimage_file(Path(appimage_path))
    except (TypeError, ValueError):
        real = None
    if real is None:
        raise AppImageSetupError(
            "Le fichier AppImage est introuvable ou n'est pas un fichier régulier.",
            code="source_invalid")
    real = real.resolve()
    if not os.access(real, os.X_OK):
        raise AppImageSetupError("Le fichier AppImage n'est pas exécutable.",
                                 code="source_invalid")
    base_home = Path(home) if home is not None else Path.home()
    applications = default_applications_dir(base_home)
    try:
        in_applications = (real.parent.resolve(strict=False)
                           == applications.resolve(strict=False))
    except (OSError, RuntimeError):
        in_applications = False
    old_alias = appimage_alias_for(real)
    was_current = _is_current_appimage(real)
    moved = False
    if not in_applications:
        try:
            applications.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise AppImageSetupError(
                f"Le dossier « {applications} » n'a pas pu être créé : {exc}",
                code="applications_failed") from exc
        if not applications.is_dir():
            raise AppImageSetupError(
                f"Le dossier « {applications} » est introuvable.", code="applications_failed")
        new_path = applications / real.name
        _move_appimage_file(real, new_path)
        moved = True
    else:
        new_path = real

    if new_path.name == APPIMAGE_ALIAS_NAME:
        stable = new_path
    else:
        alias_candidate = new_path.parent / APPIMAGE_ALIAS_NAME
        alias_old_target = real
        try:
            if alias_candidate.is_symlink():
                target = alias_candidate.resolve(strict=False)
                if (_is_versioned_appimage_name(target.name)
                        and target.parent.resolve(strict=False)
                        == new_path.parent.resolve(strict=False)):
                    alias_old_target = target
        except (OSError, RuntimeError, ValueError):
            log.debug("Lien AppImage existant illisible : %s", alias_candidate, exc_info=True)
        stable = ensure_appimage_alias(alias_old_target, new_path)

    if moved and old_alias is not None and old_alias != stable:
        try:
            if old_alias.is_symlink() and link_points_to(old_alias, real):
                old_alias.unlink()
                _fsync_dir(old_alias.parent)
        except OSError as exc:
            log.warning("Ancien lien AppImage non retiré (%s) : %s", old_alias, exc)

    if was_current:
        # Le processus tourne encore depuis l'ancien chemin : les mises à jour et la
        # désinstallation doivent viser la nouvelle copie installée.
        os.environ["APPIMAGE"] = str(stable)

    theme_icons = _install_icon_theme(icon_source, home)
    icon_value = ICON_THEME_NAME
    legacy_icon: Path | None = None
    if not theme_icons:
        legacy_icon = _prepare_icon(icon_source, new_path.parent)
        if legacy_icon is not None:
            icon_value = str(legacy_icon)
    ensure_application_entry(stable, home=home, icon_value=icon_value)

    desktop = desktop_dir(home)
    previous_launchers = [
        entry for entry in _desktop_launchers(desktop)
        if _shortcut_targets(entry, real)
        or (old_alias is not None and _shortcut_targets(entry, old_alias))
    ]
    updated: list[Path] = []
    try:
        if moved:
            updated.extend(rewrite_appimage_shortcuts(real, stable, home=home))
            if old_alias is not None and old_alias != real:
                updated.extend(rewrite_appimage_shortcuts(old_alias, stable, home=home))
        updated.extend(redirect_appimage_shortcuts(stable, home=home))
    except Exception:
        log.warning("Raccourcis AppImage non mis à jour", exc_info=True)

    unique_updated: list[Path] = []
    seen: set[str] = set()
    for entry in updated:
        key = os.path.normpath(str(entry))
        if key not in seen:
            seen.add(key)
            unique_updated.append(entry)

    targets = [os.path.abspath(str(path))
               for path in (new_path, stable, real, old_alias)
               if path is not None]
    try:
        _migrate_managed_shortcuts(
            targets, icon_value if (theme_icons or legacy_icon is not None) else None,
            home=home)
    except Exception:
        log.debug("Raccourcis AppImage non mis à jour", exc_info=True)

    existing = _desktop_launchers(desktop)
    if existing:
        kept = [entry for entry in previous_launchers if entry in existing]
        targeting = [entry for entry in existing if _shortcut_targets(entry, stable)]
        shortcut = (kept or targeting or existing)[0]
        created = False
        _mark_desktop_trusted(shortcut)
    else:
        try:
            shortcut = _create_desktop_shortcut(desktop, stable, legacy_icon)
        except AppImageSetupError as exc:
            log.warning("Raccourci du Bureau non créé : %s", exc)
            return AppImageSetup(path=new_path, stable=stable, moved=moved,
                                 desktop_shortcut=None, created_shortcut=False,
                                 updated_shortcuts=tuple(unique_updated),
                                 desktop_error=str(exc))
        created = True
        _mark_desktop_trusted(shortcut)
    return AppImageSetup(path=new_path, stable=stable, moved=moved,
                         desktop_shortcut=shortcut, created_shortcut=created,
                         updated_shortcuts=tuple(unique_updated))
