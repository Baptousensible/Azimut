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
import unicodedata
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Callable, Iterable, Iterator

from azimut.core import native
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


def _atomic_write(path: Path, data: bytes) -> None:
    """Écrit des octets via un fichier temporaire voisin puis ``os.replace``."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError as exc:
            _log.debug("Fichier temporaire non supprimé (%s) : %s", tmp_name, exc)
        raise


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    """Écrit via un fichier temporaire voisin puis ``os.replace`` (jamais de fichier à moitié écrit)."""
    _atomic_write(Path(path), text.encode(encoding, errors="backslashreplace"))


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Écrit des octets via un fichier temporaire voisin puis ``os.replace``."""
    _atomic_write(Path(path), data)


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


class NonRegularFileError(OSError):
    """Refus d'un lien symbolique ou d'un objet qui n'est pas un fichier régulier."""


class MoveCancelled(Exception):
    """Déplacement annulé pendant la copie entre volumes ; source et destination intactes."""


COPY_BLOCK_BYTES = 1024 * 1024
COPY_SYNC_BYTES = 64 * 1024 * 1024   # borne de données non synchronisées pendant une copie


def open_regular_fd(path: Path | str, *, max_bytes: int | None = None) -> int:
    """Ouvre un fichier régulier en lecture sûre et renvoie son descripteur.

    Un lien symbolique est refusé avant l'ouverture, ``O_NOFOLLOW`` ferme la course, et
    ``O_NONBLOCK`` empêche un tube nommé de figer l'appel ; le ``fstat`` final vérifie que
    l'objet ouvert est bien un fichier régulier. ``max_bytes`` refuse un fichier trop gros.
    """
    try:
        initial = os.lstat(path)
    except OSError:
        initial = None                   # laisse l'ouverture produire l'erreur système exacte
    if initial is not None:
        if stat.S_ISLNK(initial.st_mode):
            raise NonRegularFileError(f"lien symbolique refusé : {path}")
        if not stat.S_ISREG(initial.st_mode):
            raise NonRegularFileError(f"n'est pas un fichier régulier : {path}")
    elif os.path.islink(path):
        raise NonRegularFileError(f"lien symbolique refusé : {path}")
    flags = (os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
             | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:                # lien apparu entre le contrôle et l'ouverture
            raise NonRegularFileError(f"lien symbolique refusé : {path}") from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise NonRegularFileError(f"n'est pas un fichier régulier : {path}")
        if max_bytes is not None and st.st_size > max_bytes:
            raise OSError(f"trop volumineux : {path}")
    except BaseException:
        os.close(fd)
        raise
    return fd


def open_regular(path: Path | str, *, max_bytes: int | None = None):
    """Fichier régulier ouvert en lecture binaire, sans lien suivi ni blocage sur un tube."""
    return os.fdopen(open_regular_fd(path, max_bytes=max_bytes), "rb")


def blake2b_file(path: Path | str, cancel: Callable[[], bool] | None = None,
                 *, block_size: int = 1024 * 1024) -> str | None:
    """Empreinte BLAKE2b-256 complète d'un fichier régulier ; None si annulé en cours de lecture."""
    with open_regular(path) as handle:
        accelerator = native.load()
        if accelerator is not None:
            return accelerator.blake2b_file(handle, cancel)
        digest = hashlib.blake2b(digest_size=32)
        while True:
            if cancel is not None and cancel():
                return None
            block = handle.read(block_size)
            if not block:
                break
            digest.update(block)
        return digest.hexdigest()


def _link_exclusive(src: Path, dst: Path) -> None:
    """Lien physique sans suivre un lien symbolique source (course lstat → lien fermée)."""
    try:
        os.link(src, dst, follow_symlinks=False)
    except (TypeError, NotImplementedError):
        os.link(src, dst)


def _refuse_non_regular_link(dst: Path, src: Path) -> None:
    """Contrôle le lien tout juste créé ; retire-le et refuse si la source a changé de nature."""
    try:
        linked = os.lstat(dst)
    except OSError:
        raise
    if stat.S_ISREG(linked.st_mode):
        return
    try:
        os.unlink(dst)
    except OSError as exc:
        _log.debug("Lien non régulier non retiré (%s) : %s", dst, exc)
    if stat.S_ISLNK(linked.st_mode):
        raise NonRegularFileError(f"lien symbolique refusé : {src}")
    raise NonRegularFileError(f"n'est pas un fichier régulier : {src}")


def _claim_exclusive(path: Path) -> int:
    """Réserve ``path`` par création exclusive ; ``FileExistsError`` si le nom est déjà pris.

    Un jeton aléatoire est écrit dans le marqueur : même sans numéro d'inode (FAT/exFAT),
    un autre fichier vide apparu au même nom ne peut pas se faire passer pour notre réservation.
    """
    flags = (os.O_CREAT | os.O_EXCL | os.O_WRONLY
             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    fd = os.open(path, flags, 0o600)
    try:
        token = os.urandom(16)
        written = 0
        while written < len(token):
            count = os.write(fd, token[written:])
            if count <= 0:
                raise OSError(f"écriture incomplète du marqueur : {path}")
            written += count
    except BaseException:
        try:
            marker_stat = os.fstat(fd)
        except OSError:
            marker_stat = None
        try:
            os.close(fd)
        except OSError as exc:
            _log.debug("Descripteur de marqueur non fermé (%s) : %s", path, exc)
        if marker_stat is not None:
            _unlink_if_matches(path, marker_stat)
        else:
            try:
                os.unlink(path)
            except OSError as exc:
                _log.debug("Marqueur non retiré (%s) : %s", path, exc)
        raise
    return fd


def _path_matches_stat(path: Path, expected: os.stat_result) -> bool:
    """Vrai si ``path`` désigne toujours le même fichier régulier que ``expected``."""
    try:
        current = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(current.st_mode) or not stat.S_ISREG(current.st_mode):
        return False
    if expected.st_ino:
        return current.st_dev == expected.st_dev and current.st_ino == expected.st_ino
    return (current.st_size == expected.st_size
            and getattr(current, "st_mtime_ns", None) == getattr(expected, "st_mtime_ns", None)
            and getattr(current, "st_ctime_ns", None) == getattr(expected, "st_ctime_ns", None))


def _unlink_if_matches(path: Path, expected: os.stat_result) -> bool:
    """Retire ``path`` uniquement si c'est encore le fichier que nous avons créé."""
    if not _path_matches_stat(path, expected):
        return False
    try:
        os.unlink(path)
    except PermissionError:
        if os.name != "nt":
            _log.debug("Fichier non retiré (%s) : permission refusée", path)
            return False
        try:
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
            os.unlink(path)
        except OSError as exc:
            _log.debug("Fichier non retiré (%s) : %s", path, exc)
            return False
    except OSError as exc:
        _log.debug("Fichier non retiré (%s) : %s", path, exc)
        return False
    return True


def _fsync_dir(directory: Path) -> None:
    """Synchronise le dossier après une publication ou un retrait (meilleur effort)."""
    if os.name != "posix":
        return
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError as exc:
        _log.debug("Dossier non ouvert pour synchronisation (%s) : %s", directory, exc)
        return
    try:
        os.fsync(fd)
    except OSError as exc:
        _log.debug("Synchronisation du dossier impossible (%s) : %s", directory, exc)
    finally:
        os.close(fd)


class _DeferredDirBatch:
    """Dossiers sources à synchroniser en fin de lot, partagés entre threads d'un pool."""

    __slots__ = ("_lock", "_pending", "_closed")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: dict[Path, None] = {}
        self._closed = False

    def add(self, directory: Path) -> bool:
        with self._lock:
            if self._closed:
                return False
            self._pending[Path(directory)] = None
            return True

    def close(self) -> list[Path]:
        with self._lock:
            self._closed = True
            directories = list(self._pending)
            self._pending.clear()
            return directories


_DEFERRED_SYNC: ContextVar[_DeferredDirBatch | None] = ContextVar(
    "azimut_deferred_dir_sync", default=None)


@contextmanager
def deferred_dir_sync() -> Iterator[None]:
    """Regroupe les synchronisations de dossiers sources d'un lot de renommages.

    La synchronisation de la destination reste immédiate ; celle du retrait de la source
    est différée à la sortie du lot, y compris après une erreur ou une annulation. Le
    contexte est propagé aux tâches de ``BaseWorker.map_parallel`` : leurs déplacements
    sont regroupés dans le même lot. Sans contexte, ``move_no_replace`` et
    ``publish_no_replace`` gardent leur synchronisation immédiate pour préserver la
    durabilité fichier par fichier.
    """
    if _DEFERRED_SYNC.get() is not None:
        yield
        return
    batch = _DeferredDirBatch()
    token = _DEFERRED_SYNC.set(batch)
    try:
        yield
    finally:
        try:
            for directory in batch.close():
                _fsync_dir(directory)
        finally:
            _DEFERRED_SYNC.reset(token)


def _fsync_source_dir(directory: Path) -> None:
    """Synchronise le dossier source, ou le met en attente dans un lot ``deferred_dir_sync``."""
    batch = _DEFERRED_SYNC.get()
    if batch is None or not batch.add(directory):
        _fsync_dir(directory)


def _source_matches_stat(current: os.stat_result, expected: os.stat_result) -> bool:
    """Vrai si la source n'a pas changé depuis l'état relevé (nature, inode, taille, dates)."""
    if stat.S_ISLNK(current.st_mode) or not stat.S_ISREG(current.st_mode):
        return False
    if expected.st_ino or current.st_ino:
        if current.st_dev != expected.st_dev or current.st_ino != expected.st_ino:
            return False
    if current.st_size != expected.st_size:
        return False
    if getattr(current, "st_mtime_ns", None) != getattr(expected, "st_mtime_ns", None):
        return False
    expected_ctime = getattr(expected, "st_ctime_ns", None)
    return expected_ctime is None or getattr(current, "st_ctime_ns", None) == expected_ctime


class _BlockReader:
    """Lit au plus un bloc du fichier source pour que ``shutil.copyfileobj`` reste annulable."""

    def __init__(self, handle, limit: int) -> None:
        self._handle = handle
        self._left = limit
        self.read_bytes = 0

    def read(self, size: int = -1) -> bytes:
        if self._left <= 0:
            return b""
        count = self._left if size is None or size < 0 else min(size, self._left)
        data = self._handle.read(count)
        self._left -= len(data)
        self.read_bytes += len(data)
        return data


def _publish_temp_no_replace(tmp: Path, dst: Path) -> None:
    """Publie un temporaire voisin sous ``dst`` sans jamais écraser un fichier existant.

    Le nom final n'est réservé qu'à la publication, après la copie complète et synchronisée.
    """
    try:
        _link_exclusive(tmp, dst)
    except FileExistsError:
        raise FileExistsError(f"« {dst} » existe déjà.") from None
    except OSError as link_error:
        try:
            fd = _claim_exclusive(dst)
        except FileExistsError:
            raise FileExistsError(f"« {dst} » existe déjà.") from None
        except OSError:
            if os.path.lexists(dst):
                raise FileExistsError(f"« {dst} » existe déjà.") from None
            raise link_error from None
        try:
            marker_stat = os.fstat(fd)
        finally:
            os.close(fd)
        try:
            if not _path_matches_stat(dst, marker_stat):
                raise FileExistsError(f"« {dst} » existe déjà.")
            os.replace(tmp, dst)
        except BaseException:
            _unlink_if_matches(dst, marker_stat)
            raise
        _fsync_dir(dst.parent)
        return
    try:
        _refuse_non_regular_link(dst, tmp)
        os.unlink(tmp)
    except OSError:
        try:
            linked_stat = os.lstat(tmp)
        except OSError:
            linked_stat = None
        if linked_stat is not None:
            _unlink_if_matches(dst, linked_stat)
        raise
    _fsync_dir(dst.parent)


def _copy_to_claimed(source: Path, dst: Path, marker_stat: os.stat_result | None = None,
                     *, cancel: Callable[[], bool] | None = None) -> os.stat_result:
    """Copie ``source`` dans un temporaire voisin puis le publie sous ``dst`` sans écrasement.

    La destination finale n'est pas réservée pendant la copie : une interruption ne laisse
    au pire qu'un temporaire ``.azimut-part-*`` voisin, jamais un faux fichier au nom final.
    La copie se fait par blocs et consulte ``cancel`` ; ``MoveCancelled`` est levée si annulée.
    Ne retire jamais ``source``. Renvoie les métadonnées de la copie publiée.
    """
    del marker_stat                            # conservé pour la signature historique des appelants
    src_handle = open_regular(source)
    fd = -1
    tmp: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(dir=str(dst.parent), prefix=".azimut-part-", suffix=".tmp")
        tmp = Path(tmp_name)
        with os.fdopen(fd, "wb") as dst_handle:
            fd = -1
            pending_bytes = 0
            while True:
                if cancel is not None and cancel():
                    raise MoveCancelled(f"Copie annulée : {source}")
                reader = _BlockReader(src_handle, COPY_BLOCK_BYTES)
                shutil.copyfileobj(reader, dst_handle, COPY_BLOCK_BYTES)
                if reader.read_bytes == 0:
                    break
                pending_bytes += reader.read_bytes
                if pending_bytes >= COPY_SYNC_BYTES:
                    if cancel is not None and cancel():
                        raise MoveCancelled(f"Copie annulée : {source}")
                    dst_handle.flush()
                    getattr(os, "fdatasync", os.fsync)(dst_handle.fileno())
                    pending_bytes = 0
            if cancel is not None and cancel():
                raise MoveCancelled(f"Copie annulée : {source}")
            dst_handle.flush()
            os.fsync(dst_handle.fileno())
        shutil.copystat(source, tmp)
        if cancel is not None and cancel():
            raise MoveCancelled(f"Copie annulée : {source}")
        _publish_temp_no_replace(tmp, dst)
        tmp = None
        return os.lstat(dst)
    finally:
        src_handle.close()
        if fd >= 0:
            try:
                os.close(fd)
            except OSError as exc:
                _log.debug("Descripteur temporaire non fermé : %s", exc)
        if tmp is not None:
            try:
                tmp.unlink()
            except OSError as exc:
                _log.debug("Fichier temporaire non supprimé (%s) : %s", tmp, exc)


def publish_no_replace(part: Path, target: Path, attempts: int = 100, *,
                       cancel: Callable[[], bool] | None = None) -> Path:
    """Publie ``part`` sous ``target`` **sans jamais écraser** (création exclusive).

    ``os.replace`` écrase silencieusement : un fichier apparu entre la vérification et l'appel serait perdu.
    ``os.link`` échoue si la destination existe (atomique) ; on réessaie alors avec un nom suffixé. Les systèmes
    de fichiers sans liens physiques (FAT/exFAT, partages réseau) réservent d'abord le nom par création
    exclusive (``O_CREAT | O_EXCL``), puis remplacent ce marqueur qui nous appartient : une course ne peut
    jamais écraser le fichier d'un autre (REV-S4). Entre deux volumes, le contenu est copié dans un
    temporaire voisin de la destination puis publié atomiquement à la place de notre marqueur.
    ``cancel`` interrompt la copie entre volumes (``MoveCancelled``) sans retirer la source.
    """
    part, target = Path(part), Path(target)
    if cancel is not None and cancel():
        raise MoveCancelled(f"Publication annulée : {part}")
    part_stat = os.lstat(part)
    if stat.S_ISLNK(part_stat.st_mode):
        raise NonRegularFileError(f"lien symbolique refusé : {part}")
    if not stat.S_ISREG(part_stat.st_mode):
        raise NonRegularFileError(f"n'est pas un fichier régulier : {part}")
    for _ in range(attempts):
        candidate = unique_path(target)
        try:
            _link_exclusive(part, candidate)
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
            try:
                marker_stat = os.fstat(fd)
            finally:
                os.close(fd)
            try:
                if not _path_matches_stat(candidate, marker_stat):
                    continue                          # réservation remplacée : ne rien écraser
                os.replace(part, candidate)
            except OSError as replace_error:
                if getattr(replace_error, "errno", None) == errno.EXDEV:
                    # Copie d'abord dans un temporaire voisin : le nom final reste libre.
                    _unlink_if_matches(candidate, marker_stat)
                    try:
                        if cancel is None:
                            copied_stat = _copy_to_claimed(part, candidate, None)
                        else:
                            copied_stat = _copy_to_claimed(part, candidate, None, cancel=cancel)
                    except FileExistsError:
                        continue                      # apparu pendant la copie : nom suivant
                    except BaseException:
                        raise
                    if cancel is not None and cancel():
                        _unlink_if_matches(candidate, copied_stat)
                        raise MoveCancelled(f"Publication annulée : {part}") from None
                    try:
                        os.unlink(part)
                    except OSError:
                        _unlink_if_matches(candidate, copied_stat)
                        raise
                    _fsync_source_dir(part.parent)
                    return candidate
                _unlink_if_matches(candidate, marker_stat)
                raise
            _fsync_dir(candidate.parent)
            if part.parent != candidate.parent:
                _fsync_source_dir(part.parent)
            return candidate
        _refuse_non_regular_link(candidate, part)
        _fsync_dir(candidate.parent)
        try:
            os.unlink(part)
        except OSError:
            # ``candidate`` est publié avec l'identité de ``part`` : on ne retire que
            # ce fichier-là, jamais celui d'un autre apparu entre-temps.
            _unlink_if_matches(candidate, part_stat)
            raise
        _fsync_source_dir(part.parent)
        return candidate
    raise OSError(f"Impossible de publier « {target} » sans écrasement.")


def publish_replacing(part: Path, target: Path, replace_size: int | None = None, *,
                      cancel: Callable[[], bool] | None = None) -> Path:
    """Publie ``part`` sous ``target`` : remplace notre sortie si sa taille est encore ``replace_size``.

    Le remplacement n'est permis que si la destination est un fichier ordinaire de la taille attendue
    (celle que le manifeste a écrite). Sinon, publication sans écrasement.
    """
    part, target = Path(part), Path(target)
    if cancel is not None and cancel():
        raise MoveCancelled(f"Publication annulée : {part}")
    if replace_size is not None and target.exists() and not target.is_symlink():
        try:
            if target.stat().st_size == replace_size:
                os.replace(part, target)
                return target
        except OSError as exc:
            _log.debug("Remplacement de %s impossible (%s) : publication sans écrasement.", target, exc)
    return publish_no_replace(part, target, cancel=cancel)


def move_no_replace(src: Path, dst: Path, *, expected_stat: os.stat_result | None = None,
                    cancel: Callable[[], bool] | None = None) -> None:
    """Déplace ``src`` vers ``dst`` en refusant d'écraser (``FileExistsError``).

    Sous POSIX, ``os.rename`` écrase silencieusement : on crée d'abord un lien physique exclusif. Sans liens
    physiques (FAT/exFAT, partages réseau) ou entre deux volumes, le nom de destination est d'abord réservé
    brièvement par création exclusive ; entre deux volumes, une copie complète et synchronisée est d'abord
    écrite dans un temporaire voisin, puis publiée sans écrasement, et la source n'est retirée qu'en dernier
    après contrôle de son état. Un lien symbolique ou un objet spécial n'est jamais suivi ni déplacé.

    ``expected_stat`` (relevé avant l'empreinte par l'appelant) et ``cancel`` permettent de refuser une
    source modifiée ou une copie annulée sans perdre la nouvelle version (``MoveCancelled``).
    """
    src, dst = Path(src), Path(dst)
    if cancel is not None and cancel():
        raise MoveCancelled(f"Déplacement annulé : {src}")
    try:
        source_stat = os.lstat(src)
    except OSError:
        raise
    if stat.S_ISLNK(source_stat.st_mode):
        raise NonRegularFileError(f"lien symbolique refusé : {src}")
    if not stat.S_ISREG(source_stat.st_mode):
        raise NonRegularFileError(f"n'est pas un fichier régulier : {src}")
    if expected_stat is not None and not _source_matches_stat(source_stat, expected_stat):
        raise OSError(errno.EBUSY, f"source modifiée depuis l'empreinte : {src}")
    try:
        _link_exclusive(src, dst)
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
        try:
            marker_stat = os.fstat(fd)
        finally:
            os.close(fd)
        try:
            if not _path_matches_stat(dst, marker_stat):
                raise FileExistsError(f"« {dst} » existe déjà.")
            os.replace(src, dst)
        except OSError as replace_error:
            if getattr(replace_error, "errno", None) == errno.EXDEV:
                # Le marqueur est retiré avant la copie : aucun faux fichier au nom final.
                _unlink_if_matches(dst, marker_stat)
                if cancel is not None and cancel():
                    raise MoveCancelled(f"Déplacement annulé : {src}") from None
                if cancel is None:
                    copied_stat = _copy_to_claimed(src, dst, None)
                else:
                    copied_stat = _copy_to_claimed(src, dst, None, cancel=cancel)
                if cancel is not None and cancel():
                    _unlink_if_matches(dst, copied_stat)
                    raise MoveCancelled(f"Déplacement annulé : {src}") from None

                def source_unchanged() -> None:
                    try:
                        current = os.lstat(src)
                    except OSError:
                        _unlink_if_matches(dst, copied_stat)
                        raise
                    if not _source_matches_stat(current, source_stat):
                        _unlink_if_matches(dst, copied_stat)
                        raise OSError(errno.EBUSY,
                                      f"source modifiée pendant la copie : {src}") from None

                source_unchanged()               # juste avant le retrait de la source
                if cancel is not None and cancel():
                    _unlink_if_matches(dst, copied_stat)
                    raise MoveCancelled(f"Déplacement annulé : {src}") from None
                try:
                    os.unlink(src)
                except OSError:
                    _unlink_if_matches(dst, copied_stat)
                    raise
                _fsync_source_dir(src.parent)
                return
            _unlink_if_matches(dst, marker_stat)
            raise
        _fsync_dir(dst.parent)
        _fsync_source_dir(src.parent)
        return
    _refuse_non_regular_link(dst, src)
    # La destination doit être durable avant que la source ne disparaisse (P3).
    _fsync_dir(dst.parent)
    try:
        os.unlink(src)
    except OSError:
        _unlink_if_matches(dst, source_stat)
        raise
    _fsync_source_dir(src.parent)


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


# Tag Windows d'une jonction NTFS (point de montage de dossier). Les autres points d'analyse
# (OneDrive, déduplication, cloud) ne sont pas des jonctions et doivent rester parcourus.
IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003


def _win_reparse_tag(path: str | os.PathLike[str]) -> int:
    """Tag de point d'analyse Windows (0 si absent ou illisible), sans ouvrir le fichier."""
    try:
        return int(getattr(os.lstat(path), "st_reparse_tag", 0) or 0)
    except (OSError, TypeError, ValueError):
        return 0


def is_junction(path: Path | str) -> bool:
    """Vrai uniquement pour une jonction NTFS (Windows) ; faux pour OneDrive/cloud et ailleurs."""
    if sys.platform != "win32":
        return False
    check = getattr(os.path, "isjunction", None)        # Python 3.12+
    if callable(check):
        try:
            return bool(check(path))
        except (OSError, TypeError, ValueError):
            return False
    return _win_reparse_tag(path) == IO_REPARSE_TAG_MOUNT_POINT


def _is_junction(entry: os.DirEntry) -> bool:
    """Jonction NTFS d'une entrée de parcours (Windows uniquement, sans confondre un cloud)."""
    if sys.platform != "win32":
        return False
    check = getattr(entry, "is_junction", None)         # Python 3.12+
    if callable(check):
        try:
            return bool(check())
        except (OSError, TypeError, ValueError):
            return False
    path = getattr(entry, "path", None)
    return bool(path) and is_junction(path)


# Attributs Windows d'un fichier dont le contenu n'est pas sur le disque : OneDrive « à la demande »,
# iCloud Drive, stockage hiérarchisé. L'ouvrir pour le lire le téléchargerait (hydratation).
FILE_ATTRIBUTE_OFFLINE = 0x1000
FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x40000
FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x400000
CLOUD_ONLY_ATTRIBUTES = FILE_ATTRIBUTE_OFFLINE | FILE_ATTRIBUTE_RECALL_ON_OPEN | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS


def is_cloud_only(st: object) -> bool:
    """Vrai si ``st`` décrit un fichier hors ligne ou dans le cloud (attributs Windows)."""
    attrs = getattr(st, "st_file_attributes", 0) or 0
    return bool(attrs & CLOUD_ONLY_ATTRIBUTES)


def fold_path_case(text: str) -> str:
    """Replie la casse d'un chemin là où le système de fichiers par défaut l'ignore.

    Windows (NTFS) et macOS (APFS) sont insensibles à la casse par défaut ; ``os.path.normcase``
    ne fait rien sous macOS, d'où le ``casefold()`` (AZ-C11). Sous macOS, le repli s'applique
    aussi à un volume APFS sensible à la casse (deux orthographes y sont alors confondues,
    compromis assumé et documenté dans COMPATIBILITE.md). Sous Linux (ext4), le chemin est
    rendu tel quel.
    """
    if sys.platform == "win32":
        return os.path.normcase(text)
    if sys.platform == "darwin":
        return unicodedata.normalize("NFC", text).casefold()
    return text


def path_key(path: str | os.PathLike[str], *, resolve: bool = False) -> str:
    """Clé de comparaison d'un chemin : absolu, casse repliée selon le système.

    ``resolve=True`` suit les liens symboliques quand c'est possible (même fichier par deux
    chemins) ; en cas d'échec, le chemin absolu sert de repli.
    """
    try:
        text = os.path.abspath(os.fspath(path))
    except (TypeError, ValueError):
        text = str(path)
    if resolve:
        try:
            text = os.path.realpath(text)
        except (OSError, ValueError) as exc:
            _log.debug("Résolution du chemin impossible (%s) : %s", text, exc)
    return fold_path_case(text)


def iter_files(root: Path, *, recursive: bool = True, extensions: Iterable[str] | None = None,
               skip_hidden: bool = True, follow_symlinks: bool = False,
               cancel: Callable[[], bool] | None = None,
               on_link: Callable[[Path], None] | None = None,
               on_error: Callable[[Path, OSError], None] | None = None,
               skip_cloud_only: bool = False,
               on_cloud: Callable[[Path], None] | None = None,
               sizes: dict[Path, int | None] | None = None) -> Iterator[Path]:
    """Parcourt ``root`` et produit les fichiers (ordre alphabétique par dossier).

    ``extensions`` : minuscules avec le point (« .jpg ») ; ``None`` = tous.
    S'arrête dès que ``cancel()`` renvoie True ; les erreurs d'accès sont ignorées.
    Sont « cachés » les noms commençant par un point (fichiers et dossiers).
    ``on_link(chemin)`` est appelé pour chaque lien symbolique écarté (sans ``follow_symlinks``) dont l'extension
    est demandée : le compteur « liens ignorés » d'un journal repose dessus (LOG-011).
    ``on_error(dossier, exception)`` est appelé quand un dossier ne peut pas être parcouru :
    l'appelant peut ainsi signaler les dossiers illisibles au lieu de les taire.
    ``skip_cloud_only`` écarte les fichiers uniquement dans le cloud (OneDrive à la demande…) et
    appelle ``on_cloud(chemin)`` pour chacun : les lire déclencherait leur téléchargement (AZ-C13).
    Si ``sizes`` est fourni, il reçoit la taille de chaque fichier produit (ou None si son statut
    est illisible) : le parcours réutilise le statut déjà demandé par ``DirEntry`` (gratuit pour
    les fichiers ordinaires sous Windows), au lieu de refaire un ``stat`` après coup.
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
                entries = []
                for entry in it:
                    if cancel is not None and cancel():
                        return
                    entries.append(entry)
            entries.sort(key=lambda e: e.name)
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
                            wanted is None or file_suffix(name).lower() in wanted):
                        on_link(Path(entry.path))
                    continue
            except OSError:
                continue
            if wanted is not None and file_suffix(name).lower() not in wanted:
                continue
            entry_stat = None
            if skip_cloud_only and sys.platform == "win32":
                try:
                    entry_stat = entry.stat(follow_symlinks=follow_symlinks)
                except OSError:
                    entry_stat = None
                if entry_stat is not None and is_cloud_only(entry_stat):
                    if on_cloud is not None:
                        on_cloud(Path(entry.path))
                    continue
            path = Path(entry.path)
            if sizes is not None:
                if entry_stat is None:
                    try:
                        entry_stat = entry.stat(follow_symlinks=follow_symlinks)
                    except OSError:
                        entry_stat = None
                sizes[path] = (int(entry_stat.st_size)
                               if entry_stat is not None and stat.S_ISREG(entry_stat.st_mode) else None)
            yield path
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
            busy = (getattr(exc, "errno", None)
                    in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK)
                    or (sys.platform == "win32"
                        and getattr(exc, "winerror", None) in (32, 33)))
            if not busy:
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
    key = path_key(path).encode("utf-8", "surrogatepass")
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
    key = path_key(path)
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
