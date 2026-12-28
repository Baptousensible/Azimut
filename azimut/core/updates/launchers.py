"""Lanceurs Linux de l'AppImage : lien fixe et raccourcis ``.desktop``, sans Qt.

L'AppImage change de nom à chaque version publiée. Pour qu'un lanceur créé par
l'utilisateur continue de fonctionner, un lien symbolique au nom fixe
``Azimut.AppImage`` est tenu à jour dans le dossier de l'AppImage. Les raccourcis
``.desktop`` du compte qui visaient l'ancien chemin sont aussi redirigés.

Les opérations restent prudentes : un fichier ou dossier qui n'est pas un lien géré
n'est jamais remplacé, et un échec de lanceur ne fait jamais échouer la mise à jour.
"""
from __future__ import annotations

import os
import stat
import sys
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from typing import Callable

from azimut.core.logs import get_logger

log = get_logger(__name__)

#: Nom fixe du lien voisin qui suit l'AppImage installée (utilisable dans un lanceur).
APPIMAGE_ALIAS_NAME = "Azimut.AppImage"
MAX_DESKTOP_FILE_BYTES = 1024 * 1024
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
        return real
    stable = ensure_appimage_alias(real, real)
    try:
        repair_stale_appimage_shortcuts(real, stable)
    except Exception:
        log.debug("Raccourcis AppImage non réparés au démarrage", exc_info=True)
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
    temporary: str | None = None
    try:
        fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp",
                                         dir=path.parent)
        with suppress(AttributeError, OSError):
            os.fchmod(fd, stat.S_IMODE(info.st_mode))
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
        log.warning("Raccourci non mis à jour (%s) : %s", path, exc)
        return False
    finally:
        if temporary is not None:
            with suppress(OSError):
                os.unlink(temporary)
    log.info("Raccourci AppImage redirigé : %s", path)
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
