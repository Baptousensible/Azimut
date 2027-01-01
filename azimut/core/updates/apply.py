"""Application transactionnelle des mises à jour, sans Qt.

Chaque remplacement prépare une copie voisine, vérifie taille et SHA-256, sauvegarde
l'ancienne version, puis bascule. Un échec de bascule ou de vérification restaure la
sauvegarde. Les archives TAR sont extraites sans accepter de lien sortant ni de traversée
de chemin. Les bundles macOS sont vérifiés (version, signature) avant remplacement.
"""
from __future__ import annotations

import ctypes
import errno
import hashlib
import lzma
import os
import plistlib
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile
import zlib
from contextlib import suppress
from pathlib import Path
from typing import Callable

from azimut.core.logs import get_logger
from azimut.core.system_tools import find_system_tool
from azimut.core.updates.install import KNOWN_INSTALL_NAMES
from azimut.core.updates.launchers import ensure_appimage_alias, rewrite_appimage_shortcuts
from azimut.core.updates.manifest import UpdateError
from azimut.core.updates.service import replace_with_retry as _replace_with_retry, verify_file

log = get_logger(__name__)

MAX_EXTRACTED_BYTES = 4 * 1024 ** 3
MAX_ARCHIVE_MEMBERS = 100_000

#: Étape d'installation en cours, octets traités et total connu (0 si inconnu).
ProgressCallback = Callable[[str, int, int], None]


def _report_progress(progress: ProgressCallback | None, stage: str, done: int,
                     total: int) -> None:
    """Annonce l'avancement sans jamais faire échouer l'installation."""
    if progress is None:
        return
    with suppress(Exception):
        progress(stage, max(0, int(done)), max(0, int(total)))


class UpdateApplyError(UpdateError):
    """Une mise à jour vérifiée n'a pas pu être appliquée proprement."""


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


def _fsync_extracted(output) -> None:
    """Synchronise un fichier extrait ; sous Linux, ``syncfs`` global suivra l'extraction."""
    if sys.platform.startswith("linux"):
        return
    output.flush()
    os.fsync(output.fileno())


def _sync_filesystem(path: Path) -> None:
    """Synchronise le système de fichiers qui contient ``path`` sous Linux.

    ``syncfs`` attend l'écriture du seul disque concerné, au lieu de ``os.sync()`` qui
    attend tous les disques de la machine et peut bloquer longtemps sur un PC occupé.
    Sans ``syncfs`` disponible, on revient à ``os.sync()``.
    """
    fixed = False
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        syncfs = libc.syncfs
        syncfs.argtypes = [ctypes.c_int]
        syncfs.restype = ctypes.c_int
        fd = os.open(path, os.O_RDONLY)
        try:
            while True:
                result = syncfs(fd)
                if result == 0:
                    fixed = True
                    break
                if ctypes.get_errno() != errno.EINTR:
                    break
        finally:
            os.close(fd)
    except (OSError, AttributeError):
        fixed = False
    if not fixed:
        sync = getattr(os, "sync", None)
        if sync is not None:
            with suppress(OSError):
                sync()


def _sync_extracted_tree(root: Path) -> None:
    """Synchronise une fois les fichiers extraits sous Linux (pas un fsync par fichier)."""
    if sys.platform.startswith("linux"):
        _sync_filesystem(root)


def _is_regular(path: Path) -> bool:
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def _is_directory(path: Path) -> bool:
    try:
        info = os.lstat(path)
        return stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode)
    except OSError:
        return False


def _unique_backup(target: Path) -> Path:
    parent = target.parent
    for counter in range(100):
        # Nom visible : une sauvegarde laissée par une coupure peut être restaurée à la main.
        candidate = parent / f"{target.name}.bak-{os.getpid()}-{time.time_ns()}-{counter}"
        if not os.path.lexists(candidate):
            return candidate
    raise UpdateApplyError("Impossible de créer un nom de sauvegarde.",
                           code="apply_backup_failed")


def _backup_file(path: Path) -> Path:
    """Crée une sauvegarde voisine d'un fichier (lien physique, sinon copie).

    Une copie interrompue est retirée pour ne pas laisser de sauvegarde partielle.
    """
    backup = _unique_backup(path)
    try:
        try:
            os.link(path, backup)
        except OSError:
            shutil.copy2(path, backup)
    except OSError as exc:
        with suppress(OSError):
            if os.path.lexists(backup):
                backup.unlink()
        raise UpdateApplyError("L'ancienne installation ne peut pas être sauvegardée.",
                               code="apply_backup_failed") from exc
    return backup


def recover_interrupted_replace(target: Path) -> None:
    """Restaure la sauvegarde la plus récente si une interruption a laissé la cible absente."""
    target = Path(target)
    if os.path.lexists(target):
        return
    prefixes = (f"{target.name}.bak-", f".{target.name}.bak-")  # ancien nom caché accepté
    try:
        candidates = []
        for entry in target.parent.iterdir():
            if not entry.name.startswith(prefixes):
                continue
            try:
                info = os.lstat(entry)
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode):
                candidates.append((info.st_mtime_ns, entry))
    except OSError:
        return
    if not candidates:
        return
    _, newest = max(candidates, key=lambda item: item[0])
    try:
        os.replace(newest, target)
        _fsync_dir(target.parent)
        log.warning("Sauvegarde de mise à jour restaurée après interruption : %s", target)
    except OSError as exc:
        log.error("Restauration de sauvegarde impossible (%s) : %s", target, exc)


def _copy_file_verified(source: Path, destination: Path, *, expected_size: int,
                        expected_sha256: str,
                        progress: ProgressCallback | None = None) -> None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        source_fd = os.open(source, flags)
    except OSError as exc:
        raise UpdateApplyError("Le paquet de mise à jour est illisible.",
                               code="apply_source_invalid") from exc
    dest_fd = -1
    try:
        if not stat.S_ISREG(os.fstat(source_fd).st_mode):
            raise UpdateApplyError("Le paquet de mise à jour n'est pas un fichier régulier.",
                                   code="apply_source_invalid")
        dest_flags = (os.O_WRONLY | os.O_CREAT | os.O_TRUNC
                      | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
        try:
            dest_fd = os.open(destination, dest_flags, 0o600)
            if not stat.S_ISREG(os.fstat(dest_fd).st_mode):
                raise UpdateApplyError("La copie de mise à jour n'est pas un fichier régulier.",
                                       code="apply_write_failed")
        except OSError as exc:
            raise UpdateApplyError("La copie de mise à jour ne peut pas être écrite.",
                                   code="apply_write_failed") from exc
        digest = hashlib.sha256()
        total = 0
        with os.fdopen(source_fd, "rb") as reader:
            source_fd = -1
            with os.fdopen(dest_fd, "wb") as writer:
                dest_fd = -1
                while True:
                    chunk = reader.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > expected_size:
                        raise UpdateApplyError(
                            "Le paquet reçu dépasse la taille annoncée.",
                            code="apply_source_invalid")
                    digest.update(chunk)
                    writer.write(chunk)
                    _report_progress(progress, "copy", total, expected_size)
                writer.flush()
                os.fsync(writer.fileno())
        if total != expected_size or digest.hexdigest() != expected_sha256:
            raise UpdateApplyError("Le paquet de mise à jour a changé avant l'installation.",
                                   code="apply_source_invalid")
    except UpdateApplyError:
        raise
    except OSError as exc:
        raise UpdateApplyError("La copie de mise à jour a échoué.",
                               code="apply_write_failed") from exc
    finally:
        if source_fd >= 0:
            os.close(source_fd)
        if dest_fd >= 0:
            os.close(dest_fd)


def _restore_backup(backup: Path, target: Path) -> bool:
    """Restaure une sauvegarde, en retirant d'abord une cible nouvelle invalide si besoin."""
    try:
        os.replace(backup, target)
        return True
    except OSError as exc:
        log.debug("Restauration directe impossible, nouvel essai : %s", exc)
    with suppress(OSError):
        if _is_directory(target):
            shutil.rmtree(target)
        elif os.path.lexists(target):
            os.unlink(target)
    with suppress(OSError):
        os.replace(backup, target)
    if os.path.lexists(backup):
        log.error("Restauration de sauvegarde impossible : %s", target)
        return False
    return True


def _exchange_paths(first: Path, second: Path) -> bool:
    """Échange atomiquement deux chemins si l'OS le permet ; False sinon."""
    if sys.platform.startswith("linux"):
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            renameat2 = libc.renameat2
        except (OSError, AttributeError):
            return False
        renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                              ctypes.c_char_p, ctypes.c_uint]
        renameat2.restype = ctypes.c_int
        result = renameat2(-100, os.fsencode(first), -100, os.fsencode(second), 2)
        if result == 0:
            return True
        error = ctypes.get_errno()
        if error in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP, errno.EXDEV):
            return False
        raise OSError(error, os.strerror(error))
    if sys.platform == "darwin":
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            renamex_np = libc.renamex_np
        except (OSError, AttributeError):
            return False
        renamex_np.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        renamex_np.restype = ctypes.c_int
        result = renamex_np(os.fsencode(first), os.fsencode(second), 0x00000002)
        if result == 0:
            return True
        error = ctypes.get_errno()
        if error in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP, errno.EXDEV):
            return False
        raise OSError(error, os.strerror(error))
    return False


def replace_file_transactionally(source: Path, target: Path, *, expected_size: int,
                                 expected_sha256: str, mode: int | None = None,
                                 new_name: str | None = None,
                                 progress: ProgressCallback | None = None) -> Path:
    """Remplace un fichier (AppImage) avec copie voisine, sauvegarde et rollback.

    Si ``new_name`` est fourni et diffère du nom courant, le nouveau fichier est installé
    sous ce nom dans le même dossier, puis l'ancien fichier est retiré une fois la copie
    vérifiée. Un fichier déjà présent sous le nouveau nom est sauvegardé pour pouvoir
    être restauré si une étape échoue.
    """
    source = Path(source)
    target = Path(target).resolve()
    if new_name is not None and (
            not isinstance(new_name, str) or new_name in ("", ".", "..")
            or "/" in new_name or "\\" in new_name or "\x00" in new_name):
        raise UpdateApplyError("Le nom du fichier de mise à jour est invalide.",
                               code="apply_source_invalid")
    destination = target if new_name is None else target.parent / new_name
    renaming = destination != target
    # La copie voisine recalcule elle-même la taille et l'empreinte du paquet pendant
    # qu'elle l'écrit : inutile de relire tout le fichier une fois de plus avant.
    try:
        source_info = os.lstat(source)
    except OSError as exc:
        raise UpdateApplyError("Le paquet de mise à jour est illisible.",
                               code="apply_source_invalid") from exc
    if not stat.S_ISREG(source_info.st_mode) or source_info.st_size != expected_size:
        raise UpdateApplyError("Le paquet de mise à jour est invalide.",
                               code="apply_source_invalid")
    recover_interrupted_replace(target)
    try:
        target_info = os.lstat(target)
    except OSError as exc:
        raise UpdateApplyError("L'installation actuelle est introuvable.",
                               code="apply_target_missing") from exc
    if not stat.S_ISREG(target_info.st_mode):
        raise UpdateApplyError("L'installation actuelle n'est pas un fichier régulier.",
                               code="apply_target_invalid")
    if not _is_directory(target.parent):
        raise UpdateApplyError("Le dossier d'installation est inaccessible.",
                               code="apply_target_not_writable")
    existing_destination = False
    if renaming:
        try:
            destination_info = os.lstat(destination)
        except FileNotFoundError:
            destination_info = None
        except OSError as exc:
            raise UpdateApplyError("Le dossier d'installation est inaccessible.",
                                   code="apply_target_not_writable") from exc
        if destination_info is not None:
            if not stat.S_ISREG(destination_info.st_mode):
                raise UpdateApplyError("Le nouveau fichier ne peut pas être installé.",
                                       code="apply_replace_failed")
            existing_destination = True
    if mode is None:
        mode = stat.S_IMODE(target_info.st_mode) | stat.S_IXUSR
    try:
        fd, temporary = tempfile.mkstemp(prefix=f".{destination.name}.new-",
                                        dir=target.parent)
    except OSError as exc:
        raise UpdateApplyError("Le dossier d'installation n'est pas accessible en écriture.",
                               code="apply_target_not_writable") from exc
    staged = Path(temporary)
    try:
        if hasattr(os, "fchmod"):
            with suppress(OSError):
                os.fchmod(fd, 0o600)
        os.close(fd)
        _copy_file_verified(source, staged, expected_size=expected_size,
                            expected_sha256=expected_sha256, progress=progress)
        with suppress(OSError):
            os.chmod(staged, mode)
        if not renaming:
            backup = _backup_file(target)
            try:
                # Remplacement atomique : la cible n'est jamais absente, même en cas de
                # coupure entre la sauvegarde et l'installation.
                _replace_with_retry(staged, target)
            except OSError as exc:
                with suppress(OSError):
                    backup.unlink()
                raise UpdateApplyError("Le nouveau fichier ne peut pas être installé.",
                                       code="apply_replace_failed") from exc
            if not verify_file(
                    target, expected_size, expected_sha256,
                    progress=lambda done, total: _report_progress(
                        progress, "verify_installed", done, total)):
                _restore_backup(backup, target)
                raise UpdateApplyError("Le fichier installé ne correspond pas au paquet vérifié.",
                                       code="apply_verify_failed")
            with suppress(OSError):
                backup.unlink()
            _fsync_dir(target.parent)
            return target
        destination_backup: Path | None = None
        if existing_destination:
            destination_backup = _backup_file(destination)
        installed = False
        try:
            try:
                _replace_with_retry(staged, destination)
            except OSError as exc:
                raise UpdateApplyError("Le nouveau fichier ne peut pas être installé.",
                                       code="apply_replace_failed") from exc
            installed = True
            if not verify_file(
                    destination, expected_size, expected_sha256,
                    progress=lambda done, total: _report_progress(
                        progress, "verify_installed", done, total)):
                raise UpdateApplyError("Le fichier installé ne correspond pas au paquet vérifié.",
                                       code="apply_verify_failed")
            # Le nouveau fichier est vérifié : retire l'ancien nom pour terminer le
            # renommage. En cas d'échec, tout est remis dans son état précédent.
            try:
                target.unlink()
            except OSError as exc:
                raise UpdateApplyError("Le nouveau fichier ne peut pas être installé.",
                                       code="apply_replace_failed") from exc
        except BaseException:
            if installed:
                with suppress(OSError):
                    destination.unlink()
                if destination_backup is not None:
                    _restore_backup(destination_backup, destination)
                elif os.path.lexists(destination):
                    log.error("Nouveau fichier de mise à jour non retiré : %s", destination)
            elif destination_backup is not None:
                with suppress(OSError):
                    destination_backup.unlink()
            raise
        if destination_backup is not None:
            with suppress(OSError):
                destination_backup.unlink()
        _fsync_dir(target.parent)
        return destination
    finally:
        with suppress(OSError):
            if staged.exists():
                staged.unlink()


def _write_recovery_note(target: Path, backup: Path) -> Path | None:
    """Écrit la consigne de restauration voisine avant un remplacement non atomique."""
    note = target.parent / f"{target.name}.RECUPERATION.txt"
    if os.name == "nt":
        command = f'Move-Item -LiteralPath "{backup}" -Destination "{target}"'
    else:
        command = f'mv -- "{backup}" "{target}"'
    content = (
        "Mise à jour d'Azimut interrompue.\n"
        f"Si le dossier « {target} » a disparu, restaurez la sauvegarde :\n"
        f"{backup}\n"
        f"Commande : {command}\n"
    )
    try:
        with open(note, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        _fsync_dir(note.parent)
    except OSError as exc:
        log.warning("Consigne de récupération non écrite (%s) : %s", note, exc)
        return None
    return note


def swap_directory_transactionally(staged_dir: Path, target_dir: Path, *,
                                   verify: Callable[[Path], bool] | None = None) -> Path:
    """Remplace un dossier (bundle macOS, archive portable) par un dossier préparé voisin."""
    staged_dir = Path(staged_dir)
    target_dir = Path(target_dir)
    if not _is_directory(staged_dir):
        raise UpdateApplyError("Le dossier préparé est invalide.", code="apply_source_invalid")
    recover_interrupted_replace(target_dir)
    if not _is_directory(target_dir):
        raise UpdateApplyError("L'installation actuelle est introuvable.",
                               code="apply_target_missing")
    try:
        same_device = os.stat(staged_dir).st_dev == os.stat(target_dir.parent).st_dev
    except OSError as exc:
        raise UpdateApplyError("Le dossier préparé est inaccessible.",
                               code="apply_source_invalid") from exc
    if not same_device:
        raise UpdateApplyError("Le dossier préparé n'est pas sur le même disque que l'installation.",
                               code="apply_source_invalid")
    try:
        exchanged = _exchange_paths(staged_dir, target_dir)
    except OSError as exc:
        raise UpdateApplyError("Le nouveau dossier ne peut pas être installé.",
                               code="apply_replace_failed") from exc
    if exchanged:
        if verify is not None:
            try:
                valid = bool(verify(target_dir))
            except Exception:
                valid = False
            if not valid:
                try:
                    if not _exchange_paths(staged_dir, target_dir):
                        raise OSError("échange inverse indisponible")
                except OSError as exc:
                    log.error("Échange inverse impossible (%s) : %s", target_dir, exc)
                    with suppress(OSError):
                        if _is_directory(target_dir):
                            shutil.rmtree(target_dir)
                    try:
                        os.replace(staged_dir, target_dir)
                    except OSError as restore_exc:
                        # Ne jamais laisser le nettoyage du dossier temporaire effacer
                        # l'ancienne installation : on la met en sauvegarde voisine.
                        backup = _unique_backup(target_dir)
                        with suppress(OSError):
                            os.replace(staged_dir, backup)
                        log.error("Ancienne installation conservée dans %s : %s",
                                  backup, restore_exc)
                raise UpdateApplyError(
                    "Le dossier installé ne correspond pas au paquet vérifié.",
                    code="apply_verify_failed")
        # staged_dir contient maintenant l'ancienne installation, devenue inutile.
        shutil.rmtree(staged_dir, ignore_errors=True)
        _fsync_dir(target_dir.parent)
        return target_dir
    backup = _unique_backup(target_dir)
    # Sans échange atomique, une coupure entre les deux renommages laisse la cible
    # absente et l'application ne peut plus se relancer pour exécuter la récupération.
    # Une consigne voisine nomme donc la sauvegarde à restaurer à la main.
    note = _write_recovery_note(target_dir, backup)
    try:
        os.replace(target_dir, backup)
    except OSError as exc:
        if note is not None:
            with suppress(OSError):
                note.unlink()
        raise UpdateApplyError("L'ancienne installation ne peut pas être sauvegardée.",
                               code="apply_backup_failed") from exc
    try:
        os.replace(staged_dir, target_dir)
    except OSError as exc:
        if _restore_backup(backup, target_dir) and note is not None:
            with suppress(OSError):
                note.unlink()
        raise UpdateApplyError("Le nouveau dossier ne peut pas être installé.",
                               code="apply_replace_failed") from exc
    if verify is not None:
        try:
            valid = bool(verify(target_dir))
        except Exception:
            valid = False
        if not valid:
            if _restore_backup(backup, target_dir) and note is not None:
                with suppress(OSError):
                    note.unlink()
            raise UpdateApplyError("Le dossier installé ne correspond pas au paquet vérifié.",
                                   code="apply_verify_failed")
    shutil.rmtree(backup, ignore_errors=True)
    if note is not None:
        with suppress(OSError):
            note.unlink()
    _fsync_dir(target_dir.parent)
    return target_dir


def apply_appimage_update(downloaded: Path, target_path: Path, *, expected_size: int,
                          expected_sha256: str, new_name: str | None = None,
                          progress: ProgressCallback | None = None) -> Path:
    """Remplace l'AppImage courante par le paquet vérifié.

    Quand ``new_name`` est fourni (nom du paquet publié, avec la nouvelle version), le
    fichier installé prend ce nom dans le même dossier et l'ancien fichier est retiré.
    Le lien fixe ``Azimut.AppImage`` du dossier est ensuite créé ou mis à jour, et les
    raccourcis ``.desktop`` du compte qui visaient l'ancien fichier sont redirigés.
    Un échec de lanceur est journalisé sans faire échouer la mise à jour.
    """
    previous = Path(os.path.abspath(target_path)).resolve()
    destination = replace_file_transactionally(
        downloaded, target_path, expected_size=expected_size,
        expected_sha256=expected_sha256, new_name=new_name, progress=progress)
    try:
        stable = ensure_appimage_alias(previous, destination)
        rewrite_appimage_shortcuts(previous, stable)
    except Exception:
        log.warning("Lanceurs AppImage non mis à jour après le remplacement", exc_info=True)
    return destination


def safe_extract_zip(archive: Path, destination: Path) -> None:
    """Extrait un ZIP portable en refusant traversées, liens et entrées chiffrées."""
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    root = destination.resolve()
    total_size = 0
    members = 0
    seen: set[str] = set()
    try:
        with zipfile.ZipFile(archive) as bundle:
            for info in bundle.infolist():
                members += 1
                if members > MAX_ARCHIVE_MEMBERS:
                    raise UpdateApplyError("Archive de mise à jour trop volumineuse.",
                                           code="apply_archive_invalid")
                if info.flag_bits & 0x1:
                    raise UpdateApplyError("Archive de mise à jour chiffrée non prise en charge.",
                                           code="apply_archive_invalid")
                name = info.filename
                if (not name or name.startswith("/") or "\\" in name or ":" in name
                        or "\x00" in name):
                    raise UpdateApplyError("Chemin d'archive de mise à jour invalide.",
                                           code="apply_archive_invalid")
                parts = Path(name).parts
                if not parts or any(part in ("", ".", "..") for part in parts):
                    raise UpdateApplyError("Chemin d'archive de mise à jour invalide.",
                                           code="apply_archive_invalid")
                target = Path(os.path.normpath(str(root / name)))
                if target != root and root not in target.parents:
                    raise UpdateApplyError("Chemin d'archive hors du dossier cible.",
                                           code="apply_archive_invalid")
                folded = str(target).casefold()
                if folded in seen:
                    raise UpdateApplyError("Entrée d'archive en double.",
                                           code="apply_archive_invalid")
                seen.add(folded)
                mode = (info.external_attr >> 16) & 0o170000
                if mode == stat.S_IFLNK:
                    raise UpdateApplyError("Archive de mise à jour avec lien interdit.",
                                           code="apply_archive_invalid")
                if info.is_dir() or name.endswith("/"):
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                if info.file_size < 0:
                    raise UpdateApplyError("Taille d'entrée d'archive invalide.",
                                           code="apply_archive_invalid")
                total_size += info.file_size
                if total_size > MAX_EXTRACTED_BYTES:
                    raise UpdateApplyError("Archive de mise à jour trop volumineuse.",
                                           code="apply_archive_invalid")
                target.parent.mkdir(parents=True, exist_ok=True)
                with bundle.open(info) as source, open(target, "wb") as output:
                    shutil.copyfileobj(source, output, length=1024 * 1024)
                    _fsync_extracted(output)
                permissions = (info.external_attr >> 16) & 0o777
                if permissions:
                    with suppress(OSError):
                        os.chmod(target, permissions)
    except UpdateApplyError:
        raise
    except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError, EOFError,
            RuntimeError, NotImplementedError, zlib.error) as exc:
        raise UpdateApplyError("Archive de mise à jour illisible ou corrompue.",
                               code="apply_archive_invalid") from exc


def _foreign_entries(folder: Path, candidate: Path) -> list[str]:
    """Entrées de ``folder`` absentes du paquet préparé et des fichiers Azimut connus."""
    try:
        expected = {entry.name.casefold() for entry in candidate.iterdir()}
        return sorted(entry.name for entry in folder.iterdir()
                      if entry.name.casefold() not in expected
                      and entry.name.casefold() not in KNOWN_INSTALL_NAMES)
    except OSError as exc:
        raise UpdateApplyError("Le dossier d'installation est inaccessible.",
                               code="apply_target_missing") from exc


def _check_install_root_replaceable(install_root: Path, candidate_root: Path) -> None:
    """Refuse de remplacer un dossier qui contient des fichiers étrangers à Azimut.

    Les entrées de premier niveau sont contrôlées, ainsi que celles du sous-dossier
    « Azimut » de la disposition archive. Les sous-dossiers applicatifs (``_internal``,
    ``usr``) ne sont pas parcourus : leurs fichiers changent d'une version à l'autre.
    """
    pairs = [(install_root, candidate_root)]
    old_app = install_root / "Azimut"
    new_app = candidate_root / "Azimut"
    if _is_directory(old_app) and _is_directory(new_app):
        pairs.append((old_app, new_app))
    for folder, candidate in pairs:
        foreign = _foreign_entries(folder, candidate)
        if foreign:
            shown = ", ".join(foreign[:5]) + ("…" if len(foreign) > 5 else "")
            log.warning("Mise à jour refusée : fichiers étrangers dans %s : %s",
                        folder, shown)
            raise UpdateApplyError(
                f"Le dossier d'installation contient des fichiers étrangers à Azimut ({shown}).",
                code="apply_target_invalid")


def apply_zip_update(downloaded: Path, target_executable: Path, install_root: Path, *,
                     expected_size: int, expected_sha256: str,
                     expected_version: str) -> Path:
    """Extrait et installe l'archive portable Windows, puis retourne l'exécutable."""
    archive = Path(downloaded)
    install_root = Path(install_root).resolve()
    target_executable = Path(target_executable).resolve()
    if not verify_file(archive, expected_size, expected_sha256):
        raise UpdateApplyError("Le paquet de mise à jour est invalide.",
                               code="apply_source_invalid")
    try:
        relative = target_executable.relative_to(install_root)
    except ValueError as exc:
        raise UpdateApplyError("L'exécutable est hors du dossier d'installation.",
                               code="apply_target_invalid") from exc
    if _is_directory(install_root.parent):
        recover_interrupted_replace(install_root)
    if not _is_directory(install_root) or not _is_directory(install_root.parent):
        raise UpdateApplyError("Le dossier d'installation est introuvable.",
                               code="apply_target_missing")
    try:
        staging = Path(tempfile.mkdtemp(prefix=f".{install_root.name}.new-",
                                        dir=install_root.parent))
    except OSError as exc:
        raise UpdateApplyError("Le dossier d'installation n'est pas accessible en écriture.",
                               code="apply_target_not_writable") from exc
    try:
        safe_extract_zip(archive, staging)
        _sync_extracted_tree(staging)
        entries = list(staging.iterdir())
        candidates: list[Path] = []
        if len(entries) == 1 and _is_directory(entries[0]):
            candidates.append(entries[0])
        candidates.append(staging)
        if _is_directory(staging / "Azimut"):
            candidates.append(staging / "Azimut")
        candidate_root: Path | None = None
        new_executable: Path | None = None
        for candidate in candidates:
            executable = candidate / relative
            if _is_regular(executable) and (os.name == "nt" or os.access(executable, os.X_OK)):
                candidate_root = candidate
                new_executable = executable
                break
        if candidate_root is None or new_executable is None:
            raise UpdateApplyError("L'archive ne contient pas l'exécutable attendu.",
                                   code="apply_archive_invalid")
        _check_install_root_replaceable(install_root, candidate_root)
        _check_executable_version(new_executable, expected_version)
        swap_directory_transactionally(
            candidate_root, install_root,
            verify=lambda root: (_is_regular(root / relative)
                                 and (os.name == "nt" or os.access(root / relative, os.X_OK))
                                 and _version_matches(root / relative, expected_version)))
        return install_root / relative
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _member_target(root: Path, name: str) -> Path:
    if not name or name.startswith("/") or "\\" in name or "\x00" in name:
        raise UpdateApplyError("Chemin d'archive de mise à jour invalide.",
                               code="apply_archive_invalid")
    parts = Path(name).parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise UpdateApplyError("Chemin d'archive de mise à jour invalide.",
                               code="apply_archive_invalid")
    target = Path(os.path.normpath(str(root / name)))
    if target != root and root not in target.parents:
        raise UpdateApplyError("Chemin d'archive hors du dossier cible.",
                               code="apply_archive_invalid")
    return target


def _within_root(root: Path, path: Path) -> bool:
    """Vrai si ``path`` résolu (liens symboliques suivis) reste dans ``root``."""
    try:
        real_root = os.path.normcase(os.path.realpath(root))
        real_path = os.path.normcase(os.path.realpath(path))
    except (OSError, ValueError):
        return False
    return real_path == real_root or real_path.startswith(real_root + os.sep)


def _link_target(root: Path, base: Path, linkname: object, *, from_root: bool) -> Path:
    if (not isinstance(linkname, str) or not linkname or linkname.startswith("/")
            or "\\" in linkname or "\x00" in linkname):
        raise UpdateApplyError("Lien d'archive de mise à jour invalide.",
                               code="apply_archive_invalid")
    joined = (root / linkname) if from_root else (base / linkname)
    target = Path(os.path.normpath(str(joined)))
    if target != root and root not in target.parents:
        raise UpdateApplyError("Lien d'archive hors du dossier cible.",
                               code="apply_archive_invalid")
    return target


class _HashingReader:
    """Flux de lecture qui calcule le SHA-256 de l'archive en une seule passe.

    L'extraction lit l'archive à travers ce flux : l'empreinte et la taille sont donc
    vérifiées pendant l'extraction, sans relire tout le fichier une seconde fois. Le
    flux ne gère que la lecture séquentielle, ce qui suffit au mode « flux » de tarfile.
    """

    def __init__(self, handle, *, size: int,
                 progress: ProgressCallback | None = None) -> None:
        self._handle = handle
        self._digest = hashlib.sha256()
        self._done = 0
        self._size = max(0, int(size))
        self._progress = progress
        self._last_report = -1

    def read(self, size: int = -1) -> bytes:
        data = self._handle.read(size)
        if data:
            self._digest.update(data)
            self._done += len(data)
            if self._progress is not None:
                step = max(1, self._size // 100)
                if (self._last_report < 0 or self._done == self._size
                        or self._done - self._last_report >= step):
                    self._last_report = self._done
                    _report_progress(self._progress, "extract", self._done, self._size)
        return data

    def tell(self) -> int:
        return self._done

    def readable(self) -> bool:
        return True

    def close(self) -> None:
        """Le fichier sous-jacent est fermé par son propriétaire, pas par tarfile."""

    @property
    def digest(self) -> str:
        return self._digest.hexdigest()

    @property
    def done(self) -> int:
        return self._done


def _drain_reader(reader: _HashingReader) -> None:
    """Lit jusqu'à la fin de l'archive pour terminer le calcul d'empreinte."""
    with suppress(OSError):
        while reader.read(1024 * 1024):
            pass


def safe_extract_tar(archive: Path, destination: Path, *,
                     progress: ProgressCallback | None = None,
                     expected_size: int | None = None,
                     expected_sha256: str | None = None) -> None:
    """Extrait un TAR en refusant traversées, périphériques et liens sortants.

    Les liens symboliques et physiques internes à l'archive (produits par ``cp -a`` lors
    de l'empaquetage) sont acceptés uniquement s'ils restent dans le dossier cible. Ils
    sont créés après les fichiers pour qu'aucune écriture ne traverse un lien.

    Quand ``expected_size`` ou ``expected_sha256`` est fourni, l'archive est lue à
    travers un flux qui calcule son empreinte pendant l'extraction : une archive modifiée
    est refusée avant toute installation, sans avoir à la relire entièrement.
    """
    archive = Path(archive)
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    root = destination.resolve()
    verify = expected_size is not None or expected_sha256 is not None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(archive, flags)
    except OSError as exc:
        raise UpdateApplyError("Le paquet de mise à jour est illisible.",
                               code="apply_source_invalid") from exc
    raw = os.fdopen(fd, "rb")
    total_size = 0
    members = 0
    seen: set[str] = set()                # chemins repliés en casse (Windows/macOS) : doublon détecté
    links: list[tuple[Path, str, bool]] = []
    created_symlinks: list[Path] = []
    try:
        info = os.fstat(raw.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise UpdateApplyError("Le paquet de mise à jour n'est pas un fichier régulier.",
                                   code="apply_source_invalid")
        size = info.st_size
        reader = _HashingReader(raw, size=size, progress=progress)
        try:
            with tarfile.open(fileobj=reader, mode="r|*") as tar:
                for member in tar:
                    members += 1
                    if members > MAX_ARCHIVE_MEMBERS:
                        raise UpdateApplyError("Archive de mise à jour trop volumineuse.",
                                               code="apply_archive_invalid")
                    if member.isdev() or member.isfifo() or member.isblk() or member.ischr():
                        raise UpdateApplyError("Archive de mise à jour avec entrée interdite.",
                                               code="apply_archive_invalid")
                    target = _member_target(root, member.name)
                    target_key = str(target).casefold()
                    if target_key in seen:
                        raise UpdateApplyError("Entrée d'archive en double.",
                                               code="apply_archive_invalid")
                    seen.add(target_key)
                    if member.issym():
                        _link_target(root, target.parent, member.linkname, from_root=False)
                        links.append((target, member.linkname, True))
                        continue
                    if member.islnk():
                        _link_target(root, root, member.linkname, from_root=True)
                        links.append((target, member.linkname, False))
                        continue
                    if member.isdir():
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    if not member.isfile():
                        raise UpdateApplyError("Entrée d'archive de mise à jour non prise en charge.",
                                               code="apply_archive_invalid")
                    if member.size < 0:
                        raise UpdateApplyError("Taille d'entrée d'archive invalide.",
                                               code="apply_archive_invalid")
                    total_size += member.size
                    if total_size > MAX_EXTRACTED_BYTES:
                        raise UpdateApplyError("Archive de mise à jour trop volumineuse.",
                                               code="apply_archive_invalid")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    source = tar.extractfile(member)
                    if source is None:
                        raise UpdateApplyError("Entrée d'archive illisible.",
                                               code="apply_archive_invalid")
                    with source, open(target, "wb") as output:
                        shutil.copyfileobj(source, output, length=1024 * 1024)
                        _fsync_extracted(output)
                    with suppress(OSError):
                        os.chmod(target, member.mode & 0o777)
        except (tarfile.TarError, OSError, EOFError, zlib.error, lzma.LZMAError) as exc:
            _drain_reader(reader)
            if verify and not _archive_matches(reader, size, expected_size, expected_sha256):
                raise UpdateApplyError("Le paquet de mise à jour est invalide ou a changé.",
                                       code="apply_source_invalid") from exc
            raise UpdateApplyError("Archive de mise à jour illisible ou corrompue.",
                                   code="apply_archive_invalid") from exc
        # Le mode flux de tarfile peut s'arrêter avant la fin du fichier compressé :
        # on lit le reste pour que l'empreinte couvre l'archive entière.
        _drain_reader(reader)
        if verify and not _archive_matches(reader, size, expected_size, expected_sha256):
            raise UpdateApplyError("Le paquet de mise à jour est invalide ou a changé.",
                                   code="apply_source_invalid")
        for target, linkname, is_symlink in links:
            if os.path.lexists(target):
                raise UpdateApplyError("Entrée d'archive en double.",
                                       code="apply_archive_invalid")
            if not _within_root(root, target.parent):
                raise UpdateApplyError("Lien d'archive hors du dossier cible.",
                                       code="apply_archive_invalid")
            target.parent.mkdir(parents=True, exist_ok=True)
            if is_symlink:
                os.symlink(linkname, target)
                created_symlinks.append(target)
                if not _within_root(root, target):
                    with suppress(OSError):
                        target.unlink()
                    raise UpdateApplyError("Lien d'archive hors du dossier cible.",
                                           code="apply_archive_invalid")
            else:
                source = _link_target(root, root, linkname, from_root=True)
                if not _within_root(root, source):
                    raise UpdateApplyError("Lien d'archive hors du dossier cible.",
                                           code="apply_archive_invalid")
                try:
                    info = os.lstat(source)
                except OSError as exc:
                    raise UpdateApplyError("Lien physique d'archive invalide.",
                                           code="apply_archive_invalid") from exc
                if not stat.S_ISREG(info.st_mode):
                    raise UpdateApplyError("Lien physique d'archive invalide.",
                                           code="apply_archive_invalid")
                os.link(source, target)
        # Un lien créé plus tard peut changer la résolution d'un lien déjà accepté
        # (par exemple « a -> . » puis « b -> a/.. ») : on revalide tous les liens
        # symboliques une fois la boucle terminée.
        for link in created_symlinks:
            if not os.path.lexists(link):
                continue
            if not _within_root(root, link):
                raise UpdateApplyError("Lien d'archive hors du dossier cible.",
                                       code="apply_archive_invalid")
    except UpdateApplyError:
        for created in created_symlinks:
            with suppress(OSError):
                created.unlink()
        raise
    except (tarfile.TarError, OSError, EOFError, zlib.error, lzma.LZMAError) as exc:
        for created in created_symlinks:
            with suppress(OSError):
                created.unlink()
        raise UpdateApplyError("Archive de mise à jour illisible ou corrompue.",
                               code="apply_archive_invalid") from exc
    finally:
        raw.close()


def _archive_matches(reader: _HashingReader, size: int, expected_size: int | None,
                     expected_sha256: str | None) -> bool:
    """Vrai si tous les octets lus par le flux correspondent à la taille et à l'empreinte."""
    if expected_size is not None and (size != expected_size or reader.done != expected_size):
        return False
    if reader.done != size:
        return False
    if expected_sha256 is not None and reader.digest != expected_sha256.lower():
        return False
    return True


def _check_executable_version(executable: Path, expected_version: str) -> None:
    env = os.environ.copy()
    env.setdefault("QT_QPA_PLATFORM", "offscreen")
    try:
        result = subprocess.run([str(executable), "--version"], capture_output=True,
                                text=True, timeout=20, check=False, env=env)
    except (OSError, subprocess.SubprocessError) as exc:
        raise UpdateApplyError("Impossible de vérifier la version du nouveau paquet.",
                               code="apply_version_check_failed") from exc
    output = f"{result.stdout or ''}\n{result.stderr or ''}"
    if result.returncode != 0 or expected_version not in output.split():
        raise UpdateApplyError("La version du nouveau paquet ne correspond pas.",
                               code="apply_version_mismatch")


def _version_matches(executable: Path, expected_version: str) -> bool:
    try:
        _check_executable_version(executable, expected_version)
        return True
    except UpdateApplyError:
        return False


def apply_tar_update(downloaded: Path, target_executable: Path, install_root: Path, *,
                     expected_size: int, expected_sha256: str,
                     expected_version: str,
                     progress: ProgressCallback | None = None) -> Path:
    """Extrait et installe une archive portable Linux, puis retourne le nouvel exécutable."""
    archive = Path(downloaded)
    install_root = Path(install_root).resolve()
    target_executable = Path(target_executable).resolve()
    try:
        archive_info = os.lstat(archive)
    except OSError as exc:
        raise UpdateApplyError("Le paquet de mise à jour est illisible.",
                               code="apply_source_invalid") from exc
    if not stat.S_ISREG(archive_info.st_mode) or archive_info.st_size != expected_size:
        raise UpdateApplyError("Le paquet de mise à jour est invalide.",
                               code="apply_source_invalid")
    try:
        relative = target_executable.relative_to(install_root)
    except ValueError as exc:
        raise UpdateApplyError("L'exécutable est hors du dossier d'installation.",
                               code="apply_target_invalid") from exc
    if _is_directory(install_root.parent):
        recover_interrupted_replace(install_root)
    if not _is_directory(install_root) or not _is_directory(install_root.parent):
        raise UpdateApplyError("Le dossier d'installation est introuvable.",
                               code="apply_target_missing")
    try:
        staging = Path(tempfile.mkdtemp(prefix=f".{install_root.name}.new-",
                                        dir=install_root.parent))
    except OSError as exc:
        raise UpdateApplyError("Le dossier d'installation n'est pas accessible en écriture.",
                               code="apply_target_not_writable") from exc
    try:
        safe_extract_tar(archive, staging, progress=progress,
                         expected_size=expected_size, expected_sha256=expected_sha256)
        _report_progress(progress, "sync", 0, 0)
        _sync_extracted_tree(staging)
        entries = list(staging.iterdir())
        if len(entries) != 1 or not _is_directory(entries[0]):
            raise UpdateApplyError("L'archive de mise à jour n'a pas la forme attendue.",
                                   code="apply_archive_invalid")
        new_root = entries[0]
        # Deux dispositions existent : celle de l'archive officielle extraite
        # (racine « Azimut-<version>-… » contenant « Azimut/Azimut ») et celle d'une
        # installation où la racine EST le dossier « Azimut » (archive déplacée dans
        # /opt/azimut ou copiée à la main). On sélectionne le dossier à substituer.
        candidate_root = new_root
        new_executable = new_root / relative
        if not (_is_regular(new_executable) and os.access(new_executable, os.X_OK)):
            candidate_root = new_root / "Azimut"
            new_executable = candidate_root / relative
        if (not _is_directory(candidate_root)
                or not _is_regular(new_executable)
                or not os.access(new_executable, os.X_OK)):
            raise UpdateApplyError("L'archive ne contient pas l'exécutable attendu.",
                                   code="apply_archive_invalid")
        _check_install_root_replaceable(install_root, candidate_root)
        _report_progress(progress, "check", 0, 0)
        _check_executable_version(new_executable, expected_version)
        try:
            staged_info = os.stat(new_executable)
        except OSError as exc:
            raise UpdateApplyError("L'archive ne contient pas l'exécutable attendu.",
                                   code="apply_archive_invalid") from exc
        # Le dossier extrait est ensuite déplacé tel quel (échange atomique) : contrôler
        # l'inode et la taille installés prouve que le fichier vérifié est bien celui qui
        # est en place, sans relancer une seconde fois le nouvel exécutable.
        def _verify_installed(root: Path) -> bool:
            installed = root / relative
            if not _is_regular(installed) or not os.access(installed, os.X_OK):
                return False
            try:
                info = os.stat(installed)
            except OSError:
                return False
            if info.st_size != staged_info.st_size or info.st_dev != staged_info.st_dev:
                return False
            return not staged_info.st_ino or info.st_ino == staged_info.st_ino

        _report_progress(progress, "install", 0, 0)
        swap_directory_transactionally(candidate_root, install_root,
                                        verify=_verify_installed)
        return install_root / relative
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def verify_macos_bundle(bundle: Path, *, expected_version: str,
                        expected_team_id: str | None = None) -> None:
    """Vérifie la version et la signature codesign d'un bundle macOS."""
    bundle = Path(bundle)
    plist_path = bundle / "Contents" / "Info.plist"
    try:
        with open(plist_path, "rb") as handle:
            info = plistlib.load(handle)
    except (OSError, ValueError, plistlib.InvalidFileException) as exc:
        raise UpdateApplyError("Le bundle macOS n'a pas d'Info.plist lisible.",
                               code="apply_archive_invalid") from exc
    version = info.get("CFBundleShortVersionString") if isinstance(info, dict) else None
    if not isinstance(version, str) or version != expected_version:
        raise UpdateApplyError("La version du bundle macOS ne correspond pas.",
                               code="apply_version_mismatch")
    codesign = find_system_tool("codesign")
    if codesign is None:
        raise UpdateApplyError("L'outil codesign est introuvable.",
                               code="apply_tool_missing")
    verify_command = [codesign, "--verify", "--deep", "--strict"]
    if expected_team_id:
        if (not isinstance(expected_team_id, str) or not expected_team_id
                or any(char in expected_team_id for char in '"\\\r\n\x00')):
            raise UpdateApplyError("Identifiant d'équipe macOS invalide.",
                                   code="apply_signature_invalid")
        requirement = (
            '=anchor apple generic and certificate leaf[subject.OU] = '
            f'"{expected_team_id}" and '
            'certificate leaf[field.1.2.840.113635.100.6.1.13] exists')
        verify_command += ["-R", requirement]
    verify_command.append(str(bundle))
    try:
        verify = subprocess.run(verify_command, capture_output=True, text=True,
                                timeout=120, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise UpdateApplyError("La vérification de signature macOS a échoué.",
                               code="apply_signature_invalid") from exc
    if verify.returncode != 0:
        raise UpdateApplyError("La signature du bundle macOS est invalide.",
                               code="apply_signature_invalid")


def _copy_bundle(source: Path, destination: Path) -> None:
    ditto = find_system_tool("ditto")
    if ditto is not None:
        try:
            result = subprocess.run([ditto, str(source), str(destination)],
                                    capture_output=True, text=True, timeout=300, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            raise UpdateApplyError("La copie du bundle macOS a échoué.",
                                   code="apply_replace_failed") from exc
        if result.returncode != 0:
            raise UpdateApplyError("La copie du bundle macOS a échoué.",
                                   code="apply_replace_failed")
        return
    try:
        shutil.copytree(source, destination, symlinks=True)
    except OSError as exc:
        raise UpdateApplyError("La copie du bundle macOS a échoué.",
                               code="apply_replace_failed") from exc


def apply_macos_dmg_update(downloaded: Path, target_executable: Path, install_root: Path, *,
                           expected_size: int, expected_sha256: str,
                           expected_version: str,
                           expected_team_id: str | None = None) -> Path:
    """Monte le DMG, vérifie le bundle, le copie et remplace l'application macOS."""
    dmg = Path(downloaded)
    install_root = Path(install_root)
    target_executable = Path(target_executable).resolve()
    if not verify_file(dmg, expected_size, expected_sha256):
        raise UpdateApplyError("Le paquet de mise à jour est invalide.",
                               code="apply_source_invalid")
    if not _is_directory(install_root) or not install_root.name.endswith(".app"):
        raise UpdateApplyError("L'application macOS actuelle est introuvable.",
                               code="apply_target_missing")
    try:
        relative = target_executable.relative_to(install_root.resolve())
    except ValueError as exc:
        raise UpdateApplyError("L'exécutable est hors du bundle macOS.",
                               code="apply_target_invalid") from exc
    hdiutil = find_system_tool("hdiutil")
    if hdiutil is None:
        raise UpdateApplyError("L'outil hdiutil est introuvable.",
                               code="apply_tool_missing")
    try:
        mount = Path(tempfile.mkdtemp(prefix="azimut-dmg-"))
    except OSError as exc:
        raise UpdateApplyError("Impossible de préparer le montage du DMG.",
                               code="apply_target_not_writable") from exc
    mounted = False
    staging: Path | None = None
    try:
        try:
            attach = subprocess.run([hdiutil, "attach", "-nobrowse", "-readonly",
                                     "-mountpoint", str(mount), str(dmg)],
                                    capture_output=True, text=True, timeout=180, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            raise UpdateApplyError("Le DMG de mise à jour ne peut pas être monté.",
                                   code="apply_archive_invalid") from exc
        if attach.returncode != 0:
            raise UpdateApplyError("Le DMG de mise à jour ne peut pas être monté.",
                                   code="apply_archive_invalid")
        mounted = True
        bundles = [entry for entry in mount.iterdir()
                   if entry.is_dir() and entry.name.endswith(".app")]
        if len(bundles) != 1:
            raise UpdateApplyError("Le DMG ne contient pas une seule application Azimut.",
                                   code="apply_archive_invalid")
        source_bundle = bundles[0]
        verify_macos_bundle(source_bundle, expected_version=expected_version,
                            expected_team_id=expected_team_id)
        try:
            staging = Path(tempfile.mkdtemp(prefix=f".{install_root.name}.new-",
                                            dir=install_root.parent))
        except OSError as exc:
            raise UpdateApplyError("Le dossier Applications n'est pas accessible en écriture.",
                                   code="apply_target_not_writable") from exc
        staged_bundle = staging / install_root.name
        _copy_bundle(source_bundle, staged_bundle)
        verify_macos_bundle(staged_bundle, expected_version=expected_version,
                            expected_team_id=expected_team_id)
        def _verify_installed(root: Path) -> bool:
            if not _is_regular(root / relative):
                return False
            verify_macos_bundle(root, expected_version=expected_version,
                                expected_team_id=expected_team_id)
            return True

        swap_directory_transactionally(staged_bundle, install_root,
                                        verify=_verify_installed)
        return install_root.resolve() / relative
    finally:
        if mounted:
            with suppress(OSError, subprocess.SubprocessError):
                subprocess.run([hdiutil, "detach", str(mount), "-quiet", "-force"],
                               capture_output=True, timeout=60, check=False)
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
        shutil.rmtree(mount, ignore_errors=True)
