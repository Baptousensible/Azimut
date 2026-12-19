"""Utilitaires fichiers : formats d'affichage, écriture atomique, parcours."""
from __future__ import annotations

import errno
import hashlib
import os
import shutil
import stat
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterable, Iterator

from azimut.core.logs import get_logger
from azimut.core.paths import user_cache_dir, user_config_dir

_log = get_logger("fsutil")

_UNIT_COUNT = 5
_UNITS = ("o", "Ko", "Mo", "Go", "To")


def _unit(index: int) -> str:
    """Symbole d'unité traduit (« o/Ko/Mo… » en français, « B/KB/MB… » en anglais).

    Les littéraux sont écrits un par un : ``pyside6-lupdate`` n'extrait que les chaînes
    passées directement à ``translate()``. L'import de Qt reste local pour que ``fsutil``
    serve aussi aux scripts d'empaquetage, qui n'ont pas besoin de PySide6.
    """
    try:
        from PySide6.QtCore import QCoreApplication
    except ImportError:                                  # pragma: no cover - environnement sans Qt
        return _UNITS[index]
    labels = (
        QCoreApplication.translate("Units", "o"),
        QCoreApplication.translate("Units", "Ko"),
        QCoreApplication.translate("Units", "Mo"),
        QCoreApplication.translate("Units", "Go"),
        QCoreApplication.translate("Units", "To"),
    )
    return labels[index]


def _decimal_separator() -> str:
    """Séparateur décimal de la langue active (virgule en français, point en anglais)."""
    try:
        from PySide6.QtCore import QLocale
    except ImportError:                                  # pragma: no cover - environnement sans Qt
        return ","
    return QLocale().decimalPoint()


def format_size(n: float) -> str:
    """Taille lisible dans la langue active : « 1,5 Mo » (fr), « 1.5 MB » (en, base 1024)."""
    value = max(0.0, float(n))
    i = 0
    while value >= 1024 and i < _UNIT_COUNT - 1:
        value /= 1024
        i += 1
    if i == 0:
        return f"{int(value)} {_unit(0)}"
    text = f"{value:.1f}"
    if float(text) >= 1024 and i < _UNIT_COUNT - 1:      # 1023,96 Ko → « 1,0 Mo »
        value /= 1024
        i += 1
        text = f"{value:.1f}"
    return f"{text.replace('.', _decimal_separator())} {_unit(i)}"


def format_duration(seconds: float) -> str:
    """Durée lisible : « 12 s », « 3 min 05 s », « 1 h 02 min 03 s »."""
    total = max(0, int(round(seconds)))
    h, rest = divmod(total, 3600)
    m, s = divmod(rest, 60)
    if h:
        return f"{h} h {m:02d} min {s:02d} s"
    if m:
        return f"{m} min {s:02d} s"
    return f"{s} s"


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    """Écrit via un fichier temporaire voisin puis ``os.replace`` (jamais de fichier à moitié écrit)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError as exc:
            _log.debug("Fichier temporaire non supprimé (%s) : %s", tmp_name, exc)
        raise


MAX_NAME_BYTES = 255


def numbered_name(dest: Path, index: int) -> str:
    """« nom__index.ext » tenant en 255 octets UTF-8 (même schéma que Convert).

    Un nom déjà proche de la limite est tronqué sans casser un caractère multi-octets, avec un
    condensat déterministe : « photo__1.avif » reste lisible, un nom long reste unique.
    """
    dest = Path(dest)
    suffix = dest.suffix
    suffix_b = suffix.encode("utf-8")
    if len(suffix_b) > MAX_NAME_BYTES:
        suffix = suffix_b[:MAX_NAME_BYTES].decode("utf-8", errors="ignore")
        suffix_b = suffix.encode("utf-8")
    stem = f"{dest.stem}__{index}"
    full = stem + suffix
    if len(full.encode("utf-8")) <= MAX_NAME_BYTES:
        return full
    digest = hashlib.sha256(f"{dest.name}__{index}".encode("utf-8", errors="surrogatepass")).hexdigest()[:8]
    marker = f"~{digest}"
    budget = MAX_NAME_BYTES - len(suffix_b) - len(marker)
    if budget < 1:
        return marker[:max(1, MAX_NAME_BYTES - len(suffix_b))]
    raw = stem.encode("utf-8")
    head = raw[:budget].decode("utf-8", errors="ignore")
    return f"{head}{marker}{suffix}"


def unique_path(dest: Path) -> Path:
    """``dest`` s'il est libre, sinon « nom__1.ext », « nom__2.ext »… (noms bornés en octets)."""
    dest = Path(dest)
    if not os.path.lexists(dest):
        return dest
    i = 1
    while True:
        candidate = dest.with_name(numbered_name(dest, i))
        if not os.path.lexists(candidate):
            return candidate
        i += 1


def _claim_exclusive(path: Path) -> int:
    """Réserve ``path`` par création exclusive ; ``FileExistsError`` si le nom est déjà pris."""
    flags = (os.O_CREAT | os.O_EXCL | os.O_WRONLY
             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    return os.open(path, flags, 0o600)


def publish_no_replace(part: Path, target: Path, attempts: int = 100) -> Path:
    """Publie ``part`` sous ``target`` **sans jamais écraser** (création exclusive).

    ``os.replace`` écrase silencieusement : un fichier apparu entre la vérification et l'appel serait perdu.
    ``os.link`` échoue si la destination existe (atomique) ; on réessaie alors avec un nom suffixé. Les systèmes
    de fichiers sans liens physiques (FAT/exFAT, partages réseau) réservent d'abord le nom par création
    exclusive (``O_CREAT | O_EXCL``), puis remplacent ce marqueur qui nous appartient : une course ne peut
    jamais écraser le fichier d'un autre (REV-S4).
    """
    part, target = Path(part), Path(target)
    for _ in range(attempts):
        candidate = unique_path(target)
        try:
            os.link(part, candidate)
        except FileExistsError:
            continue                                  # apparu entre-temps : nom suivant
        except OSError as link_error:
            try:
                fd = _claim_exclusive(candidate)
            except FileExistsError:
                continue                              # apparu entre-temps : nom suivant
            except OSError:
                if os.path.lexists(candidate):
                    continue
                raise link_error from None
            os.close(fd)
            try:
                os.replace(part, candidate)
            except OSError:
                try:
                    os.unlink(candidate)             # retirer notre marqueur vide
                except OSError as exc:
                    _log.debug("Marqueur de publication non retiré (%s) : %s", candidate, exc)
                raise
            return candidate
        os.unlink(part)
        return candidate
    raise OSError(f"Impossible de publier « {target} » sans écrasement.")


def publish_replacing(part: Path, target: Path, replace_size: int | None = None) -> Path:
    """Publie ``part`` sous ``target`` : remplace notre sortie si sa taille est encore ``replace_size``.

    Le remplacement n'est permis que si la destination est un fichier ordinaire de la taille attendue
    (celle que le manifeste a écrite). Sinon, publication sans écrasement.
    """
    part, target = Path(part), Path(target)
    if replace_size is not None and target.exists() and not target.is_symlink():
        try:
            if target.stat().st_size == replace_size:
                os.replace(part, target)
                return target
        except OSError as exc:
            _log.debug("Remplacement de %s impossible (%s) : publication sans écrasement.", target, exc)
    return publish_no_replace(part, target)


def move_no_replace(src: Path, dst: Path) -> None:
    """Déplace ``src`` vers ``dst`` en refusant d'écraser (``FileExistsError``).

    Sous POSIX, ``os.rename`` écrase silencieusement : on crée d'abord un lien physique exclusif. Sans liens
    physiques (FAT/exFAT, partages réseau) ou entre deux volumes, le nom de destination est d'abord réservé
    par création exclusive ; une copie y est écrite avant de retirer la source (REV-S4).
    """
    src, dst = Path(src), Path(dst)
    try:
        os.link(src, dst)
    except FileExistsError:
        raise
    except OSError as link_error:
        try:
            fd = _claim_exclusive(dst)
        except FileExistsError:
            raise FileExistsError(f"« {dst} » existe déjà.") from None
        except OSError:
            if os.path.lexists(dst):
                raise FileExistsError(f"« {dst} » existe déjà.") from None
            raise link_error from None
        os.close(fd)
        try:
            os.replace(src, dst)
        except OSError as replace_error:
            if getattr(replace_error, "errno", None) == errno.EXDEV:
                try:
                    shutil.copyfile(src, dst)
                    shutil.copystat(src, dst)
                    os.unlink(src)
                except OSError:
                    try:
                        os.unlink(dst)               # retirer notre marqueur/copie partielle
                    except OSError as exc:
                        _log.debug("Destination partielle non retirée (%s) : %s", dst, exc)
                    raise
                return
            try:
                os.unlink(dst)
            except OSError as exc:
                _log.debug("Marqueur de déplacement non retiré (%s) : %s", dst, exc)
            raise
        return
    os.unlink(src)


def safe_relative(path: Path, root: Path) -> Path:
    """Chemin relatif à ``root`` ; ``ValueError`` si ``path`` est hors de ``root``."""
    p = Path(os.path.abspath(str(path)))
    r = Path(os.path.abspath(str(root)))
    try:
        return p.relative_to(r)
    except ValueError:
        raise ValueError(f"« {path} » est en dehors de « {root} ».") from None


def file_suffix(name: str) -> str:
    """Suffixe d'un nom, même règle que ``Path(name).suffix``, sans construire de Path.

    Un point initial (``.bashrc``) ou final (``a.``) ne crée pas d'extension ;
    ``..jpg`` en a une (``.jpg``), comme avec ``Path``.
    """
    dot = name.rfind(".")
    return name[dot:] if 0 < dot < len(name) - 1 else ""


def _norm_ext(ext: str) -> str:
    ext = ext.lower()
    return ext if ext.startswith(".") else "." + ext


_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF


def _win_is_reparse_point(path: str | os.PathLike[str]) -> bool:
    """Point d'analyse Windows (jonction NTFS, lien) via l'API native, sans suivre le lien.

    Utilisé quand ``DirEntry.is_junction`` manque (Python 3.11) : sans cela, une jonction
    comme « Application Data » faisait boucler le parcours (REV-R4).
    """
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        get_attrs = kernel32.GetFileAttributesW
        get_attrs.argtypes = [ctypes.c_wchar_p]
        get_attrs.restype = ctypes.c_uint32
        attrs = int(get_attrs(os.fspath(path)))
    except (AttributeError, OSError, TypeError, ValueError):
        return False
    if attrs == _INVALID_FILE_ATTRIBUTES:
        return False
    return bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT)


def _is_junction(entry: os.DirEntry) -> bool:
    """Jonction NTFS (Windows) : un dossier qui en cache un autre, parfois en boucle (« Application Data »).

    `DirEntry.is_dir(follow_symlinks=False)` la présente comme un dossier ordinaire et le parcours la suivrait
    sans fin. ``is_junction`` n'existe que depuis Python 3.12 : avant, on interroge les attributs
    Windows (``FILE_ATTRIBUTE_REPARSE_POINT``) pour conserver la protection (REV-R4).
    """
    if sys.platform != "win32":
        return False
    check = getattr(entry, "is_junction", None)
    try:
        if callable(check):
            return bool(check())
        path = getattr(entry, "path", None)
        return bool(path) and _win_is_reparse_point(path)
    except (OSError, TypeError, ValueError):
        return False


def iter_files(root: Path, *, recursive: bool = True, extensions: Iterable[str] | None = None,
               skip_hidden: bool = True, follow_symlinks: bool = False,
               cancel: Callable[[], bool] | None = None,
               on_link: Callable[[Path], None] | None = None,
               on_error: Callable[[Path, OSError], None] | None = None) -> Iterator[Path]:
    """Parcourt ``root`` et produit les fichiers (ordre alphabétique par dossier).

    ``extensions`` : minuscules avec le point (« .jpg ») ; ``None`` = tous.
    S'arrête dès que ``cancel()`` renvoie True ; les erreurs d'accès sont ignorées.
    Sont « cachés » les noms commençant par un point (fichiers et dossiers).
    ``on_link(chemin)`` est appelé pour chaque lien symbolique écarté (sans ``follow_symlinks``) dont l'extension
    est demandée : le compteur « liens ignorés » d'un journal repose dessus (LOG-011).
    ``on_error(dossier, exception)`` est appelé quand un dossier ne peut pas être parcouru :
    l'appelant peut ainsi signaler les dossiers illisibles au lieu de les taire.
    """
    wanted = None if extensions is None else {_norm_ext(e) for e in extensions}
    stack: list[Path] = [Path(root)]
    seen: set[str] = set()
    while stack:
        if cancel is not None and cancel():
            return
        folder = stack.pop()
        if follow_symlinks:                      # évite les boucles de liens
            try:
                real = os.path.realpath(folder)
            except OSError:
                continue
            if real in seen:
                continue
            seen.add(real)
        try:
            with os.scandir(folder) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as exc:
            if on_error is not None:
                on_error(folder, exc)
            continue
        subdirs: list[Path] = []
        for entry in entries:
            if cancel is not None and cancel():
                return
            name = entry.name
            if skip_hidden and name.startswith("."):
                continue
            try:
                if entry.is_dir(follow_symlinks=follow_symlinks):
                    if recursive and (follow_symlinks or not _is_junction(entry)):
                        subdirs.append(Path(entry.path))
                    continue
                if not entry.is_file(follow_symlinks=follow_symlinks):
                    if on_link is not None and entry.is_symlink() and (
                            wanted is None or Path(name).suffix.lower() in wanted):
                        on_link(Path(entry.path))
                    continue
            except OSError:
                continue
            if wanted is not None and Path(name).suffix.lower() not in wanted:
                continue
            yield Path(entry.path)
        stack.extend(reversed(subdirs))


class FolderLockError(RuntimeError):
    """Le dossier est déjà en cours de traitement par une autre instance d'Azimut."""


def _lock_dir() -> Path:
    """Dossier des verrous : cache de l'utilisateur (privé), jamais le dossier temporaire partagé."""
    return user_cache_dir() / "locks"


def _lock_path(folder: Path, directory: Path | None = None) -> Path:
    """Fichier de verrou stable pour un dossier, hors de l'export et hors de ``/tmp``.

    Le dossier temporaire système est partagé entre utilisateurs (``/tmp`` sous Linux) : un
    autre compte pouvait y créer ``azimut-locks`` et un lien symbolique au nom du verrou, puis
    faire écrire Azimut à travers ce lien (CWE-377/CWE-59). Le cache de l'utilisateur est privé.
    """
    try:
        real = os.path.realpath(folder)
    except OSError:
        real = os.path.abspath(str(folder))
    # SHA-1 sert d'identifiant stable, pas de garantie de sécurité : aucune donnée secrète.
    digest = hashlib.sha1(os.fsencode(real)).hexdigest()
    return (directory if directory is not None else _lock_dir()) / f"{digest}.lock"


def _prepare_lock_dir(directory: Path) -> None:
    """Crée le dossier des verrous et le réserve au propriétaire (0700)."""
    if directory.is_symlink():
        raise OSError(f"dossier de verrous qui est un lien symbolique : {directory}")
    directory.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(directory, 0o700)


def _open_lock_file(path: Path):
    """Ouvre un verrou sans suivre un lien symbolique ni accepter un fichier spécial.

    Un lien symbolique ou un fichier spécial planté dans notre dossier privé (même compte
    ou dossier hérité) est retiré — jamais suivi ni écrit — puis remplacé par un fichier
    de verrou régulier. Sans cela, un verrou impossible à ouvrir faisait poursuivre le
    traitement sans aucune protection.
    """
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    for attempt in range(2):
        try:
            fd = os.open(path, flags, 0o600)
        except OSError:
            if attempt == 0:
                try:
                    info = os.lstat(path)
                except OSError:
                    raise
                if not stat.S_ISREG(info.st_mode):
                    os.unlink(path)                   # lien ou fichier spécial : on le remplace
                    continue
            raise
        try:
            if stat.S_ISREG(os.fstat(fd).st_mode):
                return os.fdopen(fd, "a+b")
        except BaseException:
            os.close(fd)
            raise
        os.close(fd)
        if attempt == 0:
            try:
                info = os.lstat(path)
            except OSError:
                raise
            if not stat.S_ISREG(info.st_mode):
                os.unlink(path)
                continue
        raise OSError(f"verrou qui n'est pas un fichier régulier : {path}")
    raise OSError(f"verrou inutilisable : {path}")            # pragma: no cover - boucle ci-dessus


def _write_lock_byte(handle) -> None:
    """Windows réserve un octet : un verrou vide ne peut pas être posé."""
    try:
        if os.fstat(handle.fileno()).st_size == 0:
            handle.write(b"\0")
            handle.flush()
    except OSError as exc:
        _log.debug("Initialisation du verrou ignorée : %s", exc)


def _acquire_os_lock(handle, *, timeout: float) -> bool:
    """Pose ``flock``/``msvcrt.locking`` exclusif non bloquant, avec attente bornée."""
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        try:
            if sys.platform == "win32":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError as exc:
            busy = (sys.platform != "win32"
                    and getattr(exc, "errno", None) in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK))
            if not busy and sys.platform != "win32":
                raise
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)


def _release_os_lock(handle) -> None:
    try:
        if sys.platform == "win32":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError as exc:
        _log.debug("Verrou non libéré explicitement : %s", exc)


_THREAD_LOCKS: dict[str, threading.RLock] = {}
_THREAD_LOCKS_GUARD = threading.Lock()
_HELD_LOCKS = threading.local()


def _lock_bases() -> tuple[Path, ...]:
    """Dossiers candidats des verrous : cache privé puis configuration privée."""
    return (user_cache_dir() / "locks", user_config_dir() / "locks")


def _thread_lock_for(key: str) -> threading.RLock:
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = _THREAD_LOCKS[key] = threading.RLock()
        return lock


def _io_lock_path(path: Path, directory: Path) -> Path:
    """Fichier de verrou stable pour un document, hors du dossier du document."""
    key = os.path.normcase(os.path.abspath(str(Path(path)))).encode("utf-8", "surrogatepass")
    return directory / f"io-{hashlib.sha256(key).hexdigest()}.lock"


def _open_in_any_lock_dir(make_path: Callable[[Path], Path]):
    """Ouvre un verrou dans le premier dossier utilisable ; renvoie ``(chemin, fichier)``."""
    errors: list[str] = []
    for base in _lock_bases():
        try:
            path = make_path(base)
            _prepare_lock_dir(path.parent)
            return path, _open_lock_file(path)
        except OSError as exc:
            errors.append(str(exc))
    raise OSError("; ".join(errors) or "aucun dossier de verrous disponible")


@contextmanager
def document_lock(path: Path, *, timeout: float = 10.0) -> Iterator[None]:
    """Verrou exclusif inter-processus sur un document (JSON, préférences…).

    Le vrai verrou système (``flock`` ou ``msvcrt.locking``) protège la lecture-modification-
    écriture entre deux instances d'Azimut ; un verrou de thread évite en plus les courses
    internes. Le verrou est réentrant dans un même thread. Si aucun dossier de verrous
    n'est utilisable, l'accès reste sérialisé entre threads et un avertissement est écrit.
    """
    key = os.path.normcase(os.path.abspath(str(Path(path))))
    held = getattr(_HELD_LOCKS, "paths", None)
    if held is None:
        held = _HELD_LOCKS.paths = {}
    depth = held.get(key, 0)
    if depth:
        held[key] = depth + 1
        try:
            yield
        finally:
            held[key] -= 1
        return
    with _thread_lock_for(key):
        handle = None
        locked = False
        try:
            try:
                _lock_file, handle = _open_in_any_lock_dir(lambda base: _io_lock_path(path, base))
            except OSError as exc:
                _log.warning("Verrou inter-processus indisponible pour « %s » (%s) : accès sérialisé "
                             "entre threads seulement.", path, exc)
                held[key] = 1
                try:
                    yield
                finally:
                    held.pop(key, None)
                return
            _write_lock_byte(handle)
            try:
                locked = _acquire_os_lock(handle, timeout=timeout)
            except OSError as exc:
                _log.warning("Verrou inter-processus impossible pour « %s » (%s) : accès sans verrou.",
                             path, exc)
            if not locked and handle is not None:
                _log.warning("Verrou inter-processus non obtenu pour « %s » après %.1f s : accès sans "
                             "verrou.", path, timeout)
            held[key] = 1
            try:
                yield
            finally:
                held.pop(key, None)
        finally:
            if handle is not None:
                if locked:
                    _release_os_lock(handle)
                try:
                    handle.close()
                except OSError as exc:
                    _log.debug("Fermeture du verrou ignorée : %s", exc)


@contextmanager
def folder_lock(folder: Path) -> Iterator[None]:
    """Verrou exclusif inter-processus sur un dossier, libéré par le noyau.

    ``flock`` (POSIX) et ``msvcrt.locking`` (Windows) sont rendus à la fermeture du fichier ou à la
    mort du processus : un plantage ne laisse donc jamais de verrou définitif. Le fichier vit dans le
    cache privé de l'utilisateur — aucun fichier n'est déposé dans l'export, qui peut être en
    lecture seule, et aucun autre compte ne peut s'y substituer à un verrou. Si aucun verrou ne peut
    être posé, l'opération est refusée (``FolderLockError``) au lieu de continuer sans protection.
    """
    try:
        path, handle = _open_in_any_lock_dir(lambda base: _lock_path(Path(folder), base))
    except OSError as exc:
        _log.warning("Verrou de dossier indisponible (%s) : %s", folder, exc)
        raise FolderLockError(
            f"Impossible de sécuriser le verrou du dossier « {folder} » : {exc}"
        ) from exc
    try:
        _write_lock_byte(handle)
        try:
            locked = _acquire_os_lock(handle, timeout=0.0)
        except OSError as exc:
            raise FolderLockError(
                f"Impossible de sécuriser le verrou du dossier « {folder} » : {exc}"
            ) from exc
        if not locked:
            raise FolderLockError(
                f"Le dossier « {folder} » est déjà en cours de traitement par une autre instance d'Azimut."
            )
        yield
    finally:
        if not handle.closed:
            _release_os_lock(handle)
            handle.close()
