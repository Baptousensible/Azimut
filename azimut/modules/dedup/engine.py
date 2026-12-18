"""Moteur d'Azimut Dedup : inventaire, empreintes, dHash, regroupement (logique pure, sans Qt)."""
from __future__ import annotations

import errno
import hashlib
import os
import stat
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from azimut.core import native
from azimut.core.fsutil import format_size, iter_files
from azimut.core.imagehash import dhash_file, read_dimensions
from azimut.core.logs import get_logger
from azimut.modules.dedup import livephoto
from azimut.modules.dedup.model import (
    KIND_EXACT,
    KIND_LIVE,
    KIND_MODIFIED,
    KIND_SIMILAR,
    SIDE_A,
    SIDE_B,
    FileItem,
    Group,
    Strategy,
    resolve_group,
    strategy_from_key,
    totals,
)

_LOG = get_logger(__name__)

IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tif", ".tiff", ".webp",
                        ".heic", ".heif", ".avif"})
RAW_EXTS = frozenset({".cr2", ".cr3", ".nef", ".arw", ".dng", ".orf", ".rw2", ".raf", ".pef", ".srw"})
# Images que Pillow ne lit pas toujours : comparées en exact (hachage), pas en similarité visuelle.
EXACT_ONLY_IMAGE_EXTS = frozenset({".jxl", ".jp2", ".qoi", ".tga"})
VIDEO_EXTS = frozenset({".mp4", ".mov", ".avi", ".mkv", ".m4v", ".mpg", ".mpeg", ".wmv", ".webm",
                        ".3gp", ".mts", ".m2ts"})
AUDIO_EXTS = frozenset({".mp3", ".m4a", ".m4b", ".aac", ".wav", ".flac", ".ogg", ".oga", ".opus", ".wma", ".mka",
                        ".aiff", ".aif", ".amr", ".ape", ".wv"})
MEDIA_EXTS = IMAGE_EXTS | RAW_EXTS | EXACT_ONLY_IMAGE_EXTS | VIDEO_EXTS | AUDIO_EXTS
SIMILAR_EXTS = IMAGE_EXTS          # les RAW, les vidéos et les audios ne sont comparés qu'en exact

QUICK_LIMIT = 128 * 1024           # au plus : fichier entier haché d'emblée
SAMPLE = 64 * 1024                 # taille de chaque échantillon (début, milieu, fin)
BLOCK = 1024 * 1024                # bloc de l'empreinte complète
LARGE_BUCKET = 3000                # paquet signalé, mais plus jamais abandonné
MAX_TOLERANCE = 7                  # écart maximal ; l'index découpe 64 bits en tolérance + 1 tranches
BKTREE_THRESHOLD = 256             # au-delà : index BK-tree pour éviter les comparaisons deux à deux
FULL64 = (1 << 64) - 1
PARALLEL_MIN_BYTES = 256 * 1024    # en dessous : la série est plus rapide que les threads
PARALLEL_FULL_BYTES = 4 * 1024 * 1024   # au-delà : quatre threads

# Libellés des phases d'analyse. Ils servent aussi de clés à la projection de progression
# de ScanWorker : les renommer sans mettre à jour workers._PHASE_SPANS ferait repartir la
# barre de zéro au milieu de l'analyse.
PHASE_INVENTORY = "Inventaire"
PHASE_QUICK = "Empreintes rapides"
PHASE_FULL = "Empreintes complètes"
PHASE_VISUAL = "Analyse visuelle"
PHASE_DURATIONS = "Durée des vidéos"
PHASE_DIMENSIONS = "Dimensions"


class ScanCancelled(Exception):
    """Analyse annulée (le ScanWorker la convertit en CancelledError du socle)."""


# ── Rappels (progression, annulation, parallélisme) ───────────────────

def _never() -> bool:
    return False


def _default_log(level: str, text: str) -> None:
    _LOG.log({"WARN": 30, "ERR": 40}.get(level, 20), text)


def _no_progress(done: int, total: int, label: str) -> None:
    return None


def _no_status(text: str) -> None:
    return None


def worker_count(items: Sequence[Any]) -> int:
    """Nombre de threads adapté à la taille médiane des fichiers.

    Quatre threads ralentissent des milliers de petits fichiers (5,55 s contre 4,04 s en
    série sur la machine de l'audit) ; ils restent utiles pour de gros médias. La médiane
    ignore les quelques fichiers énormes qui fausseraient une moyenne.
    """
    sizes = sorted(it.size for it in items if getattr(it, "size", 0) > 0)
    if not sizes:
        return 1
    median = sizes[len(sizes) // 2]
    if median < PARALLEL_MIN_BYTES:
        return 1
    if median < PARALLEL_FULL_BYTES:
        return 2
    return 4


@dataclass
class Hooks:
    """Liens avec l'extérieur. Un ScanWorker y branche cancel, emit_log, emit_progress, emit_status
    et `map_parallel` (fn, items, libellé) ; par défaut, un pool de threads local est utilisé."""

    cancel: Callable[[], bool] = _never
    log: Callable[[str, str], None] = _default_log
    progress: Callable[[int, int, str], None] = _no_progress
    status: Callable[[str], None] = _no_status
    map_parallel: Callable[[Callable[[Any], Any], Sequence[Any], str], list[Any]] | None = None
    workers: int | None = None          # None : choisi selon la taille des fichiers

    def check(self) -> None:
        if self.cancel():
            raise ScanCancelled()

    def pmap(self, fn: Callable[[Any], Any], items: Sequence[Any], label: str) -> list[Any]:
        """Résultats dans l'ordre ; None pour un élément en échec. Lève ScanCancelled si annulé."""
        if self.map_parallel is not None:
            return self.map_parallel(fn, items, label)
        return self._local_map(fn, items, label)

    def _run_one(self, fn: Callable[[Any], Any], item: Any) -> Any:
        if self.cancel():
            return None
        try:
            return fn(item)
        except ScanCancelled:
            return None
        except Exception as exc:  # noqa: BLE001 - un fichier en échec ne bloque jamais
            self.log("WARN", f"Échec sur {item} : {exc}")
            return None

    def _local_map(self, fn: Callable[[Any], Any], items: Sequence[Any], label: str) -> list[Any]:
        total = len(items)
        results: list[Any] = [None] * total
        if total == 0:
            return results
        pool = ThreadPoolExecutor(max_workers=max(1, self.workers or worker_count(items)))
        try:
            futures = {pool.submit(self._run_one, fn, it): i for i, it in enumerate(items)}
            done = 0
            for fut in as_completed(futures):
                self.check()
                results[futures[fut]] = fut.result()
                done += 1
                self.progress(done, total, label)
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
        return results


# ── Options et résultats ──────────────────────────────────────────────

@dataclass
class ScanOptions:
    folder_a: Path
    folder_b: Path | None = None
    protect_a: bool = False
    protect_b: bool = False
    recursive: bool = True
    media_only: bool = False
    skip_hidden: bool = True
    similar: bool = False
    tolerance: int = 3
    strategy: Strategy | str = Strategy.A_FIRST
    exact: bool = True                         # doublons exacts (contenu identique, quel que soit le nom)
    find_modified: bool = True                 # A et B : même chemin relatif, contenu différent
    live: bool = False                         # Live Photos : photo + courte vidéo de même nom
    live_max_seconds: float = livephoto.DEFAULT_MAX_SECONDS
    live_drop_video: bool = False              # proposer d'écarter la vidéo des Live Photos
    ffprobe: Path | None = None                # durée des vidéos (sans lui : jumelage par le nom seul)
    min_size: int = 0                          # ignorer les fichiers sous cette taille (octets)


@dataclass
class ScanStats:
    scanned: int = 0
    empty: int = 0
    small_skipped: int = 0
    symlinks: int = 0
    repeated: int = 0
    unreadable: int = 0
    uniform_skipped: int = 0
    exact_groups: int = 0
    similar_groups: int = 0
    live_groups: int = 0
    modified_groups: int = 0
    live_ambiguous: int = 0
    live_too_long: int = 0
    live_unknown_duration: int = 0
    grouped_files: int = 0
    reclaimable: int = 0

    @property
    def group_count(self) -> int:
        return self.exact_groups + self.similar_groups + self.live_groups + self.modified_groups

    def summary(self) -> str:
        """Résumé traduit de l'analyse (affiché dans l'historique et la notification de fin)."""
        from PySide6.QtCore import QCoreApplication
        parts = [
            QCoreApplication.translate("DedupStats", "{count} identique(s)").format(count=self.exact_groups),
            QCoreApplication.translate("DedupStats", "{count} similaire(s)").format(count=self.similar_groups),
        ]
        if self.small_skipped:
            parts.append(QCoreApplication.translate("DedupStats", "{count} ignoré(s) (taille)")
                         .format(count=self.small_skipped))
        if self.live_groups:
            parts.append(QCoreApplication.translate("DedupStats", "{count} Live Photo(s)")
                         .format(count=self.live_groups))
        if self.modified_groups:
            parts.append(QCoreApplication.translate("DedupStats", "{count} modifié(s)")
                         .format(count=self.modified_groups))
        return QCoreApplication.translate(
            "DedupStats",
            "{scanned} fichier(s) analysé(s), {groups} groupe(s) ({kinds}), gain libérable : {gain}"
        ).format(scanned=self.scanned, groups=self.group_count, kinds=", ".join(parts),
                 gain=format_size(self.reclaimable))


@dataclass
class ScanResult:
    groups: list[Group] = field(default_factory=list)
    stats: ScanStats = field(default_factory=ScanStats)
    options: ScanOptions | None = None


# ── 1. Inventaire ─────────────────────────────────────────────────────

def build_inventory(options: ScanOptions, hooks: Hooks, stats: ScanStats) -> list[FileItem]:
    """Liste les fichiers de A puis de B (liens ignorés, vides ignorés, même fichier compté une fois)."""
    roots = [(SIDE_A, Path(options.folder_a), options.protect_a)]
    if options.folder_b is not None:
        roots.append((SIDE_B, Path(options.folder_b), options.protect_b))
    extensions = MEDIA_EXTS if options.media_only else None
    seen: set[str] = set()
    seen_inodes: set[tuple[int, int]] = set()
    items: list[FileItem] = []
    def count_link(_link: Path) -> None:
        stats.symlinks += 1                              # lien écarté par le parcours (jamais suivi)

    for side, root, protected in roots:
        for path in iter_files(root, recursive=options.recursive, extensions=extensions,
                               skip_hidden=options.skip_hidden, follow_symlinks=False,
                               cancel=hooks.cancel, on_link=count_link):
            try:
                st = os.lstat(path)
            except OSError:
                stats.unreadable += 1
                continue
            if stat.S_ISLNK(st.st_mode):
                stats.symlinks += 1
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            if st.st_size == 0:
                stats.empty += 1
                continue
            if options.min_size and st.st_size < options.min_size:
                stats.small_skipped += 1
                continue
            # Le couple (périphérique, inode) reconnaît le même fichier sans résoudre le chemin
            # complet : `realpath` relisait chaque dossier parent (6,6 s pour 12 000 fichiers).
            if st.st_ino:
                inode = (st.st_dev, st.st_ino)
                if inode in seen_inodes:
                    stats.repeated += 1
                    continue
                seen_inodes.add(inode)
            else:                               # système de fichiers sans inode : repli sur le chemin réel
                real = os.path.normcase(os.path.realpath(path))
                if real in seen:
                    stats.repeated += 1
                    continue
                seen.add(real)
            items.append(FileItem(path=Path(path), side=side, root=root, size=st.st_size,
                                  mtime=st.st_mtime, protected=protected))
            stats.scanned += 1
        hooks.check()
    return items


# ── 2. Doublons exacts ────────────────────────────────────────────────

def _open_regular(path: Path):
    """Ouvre un fichier régulier sans suivre de lien symbolique ni bloquer sur un tube."""
    try:
        initial = os.lstat(path)
    except OSError:
        initial = None                   # laisse l'ouverture produire l'erreur système exacte
    if initial is not None:
        if stat.S_ISLNK(initial.st_mode):
            raise OSError(f"lien symbolique refusé : {path}")
        if not stat.S_ISREG(initial.st_mode):
            raise OSError(f"n'est pas un fichier régulier : {path}")
    elif os.path.islink(path):
        raise OSError(f"lien symbolique refusé : {path}")
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    flags = (os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
             | getattr(os, "O_BINARY", 0) | nofollow)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:                # lien apparu entre le contrôle et l'ouverture
            raise OSError(f"lien symbolique refusé : {path}") from exc
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"n'est pas un fichier régulier : {path}")
    except BaseException:
        os.close(fd)
        raise
    return os.fdopen(fd, "rb")


def quick_digest(path: Path, size: int) -> tuple[str, bool]:
    """Empreinte rapide. (hex, True) si elle couvre tout le fichier (≤ 128 Ko), sinon (hex, False).

    L'extension Rust calcule la même empreinte (BLAKE2b-256 ou condensat tronqué à 16 octets) ;
    sans elle, le repli Python ci-dessous s'applique.
    """
    with _open_regular(path) as f:
        accelerator = native.load()
        if accelerator is not None:
            digest, full = accelerator.quick_digest(f, size, QUICK_LIMIT, SAMPLE)
            return digest, full
        if size <= QUICK_LIMIT:
            h = hashlib.blake2b(f.read(size), digest_size=32)   # pas de tampon de 128 Kio pour un petit fichier
            return h.hexdigest(), True
        h = hashlib.blake2b(size.to_bytes(8, "little"), digest_size=16)
        h.update(f.read(SAMPLE))
        f.seek(max(0, size // 2 - SAMPLE // 2))
        h.update(f.read(SAMPLE))
        f.seek(max(0, size - SAMPLE))
        h.update(f.read(SAMPLE))
    return h.hexdigest(), False


def full_digest(path: Path, cancel: Callable[[], bool] = _never) -> str | None:
    """Empreinte complète (BLAKE2b 32 octets, blocs de 1 Mio) ; None si annulé en cours de lecture."""
    with _open_regular(path) as f:
        accelerator = native.load()
        if accelerator is not None:
            return accelerator.blake2b_file(f, cancel)
        h = hashlib.blake2b(digest_size=32)
        while True:
            if cancel():
                return None
            block = f.read(BLOCK)
            if not block:
                break
            h.update(block)
        return h.hexdigest()


_DEFAULT_QUICK_DIGEST = quick_digest        # un wrapper remplacé (test, personnalisation) impose le repli
_DEFAULT_FULL_DIGEST = full_digest
DIGEST_BATCH_FILES = 64                     # fichiers par lot natif
DIGEST_BATCH_BYTES = 16 * 1024 * 1024       # volume par lot natif (et seuil des gros fichiers)


def _batch_workers(items: list[FileItem], label: str, hooks: Hooks) -> int:
    """Threads du lot natif, dans le même esprit que le pool Python de la phase."""
    if hooks.workers:
        return max(1, int(hooks.workers))
    try:
        chooser = globals().get("phase_worker_count")
        if chooser is not None:
            count = chooser(items, label)
        else:
            chooser = globals().get("worker_count")
            count = chooser(items) if chooser is not None else 1
    except Exception:                     # noqa: BLE001 - un compteur en échec ne bloque jamais
        count = 1
    return max(1, min(int(count or 1), len(items)))


def _python_digest_outcome(item: FileItem, mode: str, hooks: Hooks
                           ) -> tuple[str | None, bool, OSError | None]:
    """Hache un fichier par le wrapper historique (gros fichiers annulables, repli)."""
    try:
        if mode == "full":
            digest = full_digest(item.path, hooks.cancel)
            if digest is None:
                return None, False, OSError(f"lecture incomplète : {item.path}")
            return digest, True, None
        digest, full = quick_digest(item.path, item.size)
        return digest, full, None
    except OSError as exc:
        return None, False, exc


def _log_unreadable(hooks: Hooks, item: FileItem, error: OSError | None) -> None:
    detail = str(error) if error is not None else "lecture incomplète"
    hooks.log("WARN", f"Fichier illisible, ignoré : {item.path} ({detail})")


def _native_digest_batch(jobs: list[tuple[FileItem, str]], hooks: Hooks, label: str
                         ) -> list[tuple[str | None, bool, OSError | None]] | None:
    """Hache des emplois (fichier, « quick » ou « full ») par lots Rust.

    Retourne None si l'extension manque ou si un chemin n'est pas encodable en UTF-8 :
    tout le lot repasse alors par le pmap Python d'origine. Les gros fichiers sont
    isolés dans le wrapper historique pour que l'annulation réponde pendant la lecture.
    """
    if native.load() is None:
        return None
    if (quick_digest is not _DEFAULT_QUICK_DIGEST
            or full_digest is not _DEFAULT_FULL_DIGEST):
        return None
    if not jobs:
        return []
    for item, _mode in jobs:
        try:
            raw_path = os.fspath(item.path)
            raw_path.encode("utf-8")
            if "\x00" in raw_path:
                return None
        except (TypeError, UnicodeEncodeError):
            return None
    outcomes: list[tuple[str | None, bool, OSError | None]] = [(None, False, None)] * len(jobs)
    by_mode: dict[str, list[int]] = {}
    for index, (_item, mode) in enumerate(jobs):
        by_mode.setdefault(mode, []).append(index)
    done = 0
    total = len(jobs)
    for mode, indices in by_mode.items():
        if mode not in ("quick", "full"):
            return None
        batch_indices: list[int] = []
        batch_bytes = 0

        def flush(batch: list[int], mode: str = mode) -> None:
            nonlocal done
            if not batch:
                return
            hooks.check()
            batch_items = [jobs[i][0] for i in batch]
            paths = [item.path for item in batch_items]
            try:
                if mode == "quick":
                    sizes = [max(0, int(item.size)) for item in batch_items]
                    raw = native.digest_batch(
                        paths, "quick", sizes, limit=QUICK_LIMIT, sample=SAMPLE,
                        workers=_batch_workers(batch_items, label, hooks))
                else:
                    raw = native.digest_batch(
                        paths, "full", workers=_batch_workers(batch_items, label, hooks),
                        max_full_bytes=DIGEST_BATCH_BYTES)
            except Exception:             # noqa: BLE001 - repli fichier par fichier si l'extension échoue
                raw = None
            if raw is None:
                raw = [_python_digest_outcome(item, mode, hooks) for item in batch_items]
            else:
                # Fichier agrandi après l'inventaire : l'extension a refusé de le lire dans le
                # lot ; le wrapper historique le lit par blocs et répond à l'annulation.
                raw = [
                    _python_digest_outcome(batch_items[pos], mode, hooks)
                    if isinstance(outcome[2], native.BatchRetry) else outcome
                    for pos, outcome in enumerate(raw)
                ]
            hooks.check()
            for job_index, outcome in zip(batch, raw, strict=True):
                outcomes[job_index] = outcome
            done += len(batch)
            hooks.progress(done, total, label)

        for index in indices:
            item = jobs[index][0]
            try:
                size = max(0, int(item.size))
            except (TypeError, ValueError):
                size = 0
            if size > DIGEST_BATCH_BYTES:
                if batch_indices:
                    flush(batch_indices)
                    batch_indices = []
                    batch_bytes = 0
                hooks.check()
                outcomes[index] = _python_digest_outcome(item, mode, hooks)
                hooks.check()
                done += 1
                hooks.progress(done, total, label)
                continue
            if batch_indices and (len(batch_indices) >= DIGEST_BATCH_FILES
                                  or batch_bytes + size > DIGEST_BATCH_BYTES):
                flush(batch_indices)
                batch_indices = []
                batch_bytes = 0
            batch_indices.append(index)
            batch_bytes += size
        flush(batch_indices)
    return outcomes


def _guarded(hooks: Hooks, fn: Callable[[FileItem], Any]) -> Callable[[FileItem], Any]:
    """Fichier illisible : WARN et None, sans jamais bloquer l'analyse."""
    def run(item: FileItem) -> Any:
        try:
            return fn(item)
        except OSError as exc:
            hooks.log("WARN", f"Fichier illisible, ignoré : {item.path} ({exc})")
            return None
    return run


def find_exact_groups(items: list[FileItem], hooks: Hooks, stats: ScanStats) -> list[list[FileItem]]:
    """Taille, puis empreinte rapide, puis empreinte complète pour les candidats restants."""
    by_size: dict[int, list[FileItem]] = {}
    for it in items:
        by_size.setdefault(it.size, []).append(it)
    candidates = [it for grp in by_size.values() if len(grp) > 1 for it in grp]
    if not candidates:
        return []

    hooks.status("Empreintes rapides…")
    quick_groups: dict[tuple[int, str], list[FileItem]] = {}
    outcomes = _native_digest_batch([(it, "quick") for it in candidates], hooks, PHASE_QUICK)
    if outcomes is None:
        quick = hooks.pmap(_guarded(hooks, lambda it: quick_digest(it.path, it.size)),
                           candidates, PHASE_QUICK)
        hooks.check()
        for it, res in zip(candidates, quick, strict=False):
            if res is None:
                stats.unreadable += 1
                continue
            it.digest = res[0]
            quick_groups.setdefault((it.size, res[0]), []).append(it)
    else:
        hooks.check()
        for it, (digest, _full, error) in zip(candidates, outcomes, strict=True):
            if error is not None or digest is None:
                _log_unreadable(hooks, it, error)
                stats.unreadable += 1
                continue
            it.digest = digest
            quick_groups.setdefault((it.size, digest), []).append(it)

    exact: list[list[FileItem]] = []
    need_full: list[FileItem] = []
    for (size, _), members in quick_groups.items():
        if len(members) < 2:
            continue
        if size <= QUICK_LIMIT:
            exact.append(members)          # l'empreinte rapide couvre déjà tout le fichier
        else:
            need_full.extend(members)

    if need_full:
        hooks.status("Empreintes complètes…")
        full_groups: dict[tuple[int, str], list[FileItem]] = {}
        outcomes = _native_digest_batch([(it, "full") for it in need_full], hooks, PHASE_FULL)
        if outcomes is None:
            full = hooks.pmap(_guarded(hooks, lambda it: full_digest(it.path, hooks.cancel)),
                              need_full, PHASE_FULL)
            hooks.check()
            for it, digest in zip(need_full, full, strict=False):
                if digest is None:
                    stats.unreadable += 1
                    continue
                it.digest = digest
                full_groups.setdefault((it.size, digest), []).append(it)
        else:
            hooks.check()
            for it, (digest, _full, error) in zip(need_full, outcomes, strict=True):
                if error is not None or digest is None:
                    _log_unreadable(hooks, it, error)
                    stats.unreadable += 1
                    continue
                it.digest = digest
                full_groups.setdefault((it.size, digest), []).append(it)
        exact.extend(m for m in full_groups.values() if len(m) > 1)
    return exact


# ── 3. Images similaires ──────────────────────────────────────────────

def _hash_image(item: FileItem) -> tuple[int, int, int] | None:
    try:
        return dhash_file(item.path)
    except Exception as exc:  # noqa: BLE001 - Pillow lève des types variés
        raise OSError(str(exc)) from exc


class _BKTree:
    """Arbre BK sur la distance de Hamming de 64 bits : recherche des empreintes proches sans
    comparer toutes les paires. Parcours itératif (pas de récursion sur de grands paquets)."""

    __slots__ = ("_root", "_children", "_values", "_check")

    def __init__(self, check: Callable[[], None] | None = None) -> None:
        self._root: int | None = None
        self._children: dict[int, list[int]] = {}
        self._values: dict[int, list[int]] = {}
        self._check = check or (lambda: None)

    def add(self, key: int, value: Any) -> None:
        if self._root is None:
            self._root = key
            self._children[key] = []
            self._values[key] = [value]
            return
        node = self._root
        while True:
            distance = (key ^ node).bit_count()
            if distance == 0:
                self._values[node].append(value)    # doublons : même nœud, valeurs multiples
                return
            for child in self._children[node]:
                # L'arête porte la distance entre le nœud courant et son enfant.
                if (node ^ child).bit_count() == distance:
                    node = child
                    break
            else:
                self._children[node].append(key)
                self._children[key] = []
                self._values[key] = [value]
                return

    def query(self, key: int, max_distance: int) -> list[Any]:
        if self._root is None:
            return []
        found: list[Any] = []
        stack = [self._root]
        visited = 0
        while stack:
            node = stack.pop()
            visited += 1
            if visited % 256 == 0:
                self._check()
            distance = (key ^ node).bit_count()
            if distance <= max_distance:
                found.extend(self._values[node])
            low, high = max(0, distance - max_distance), distance + max_distance
            for child in self._children[node]:
                edge = (node ^ child).bit_count()
                if low <= edge <= high:
                    stack.append(child)
        return found


def _similar_clusters_python(hashes: list[int], tolerance: int, order: list[int],
                             hooks: Hooks) -> tuple[list[list[int]], list[int], int]:
    """Repli Python : composantes connexes puis grappes en étoile (même résultat que l'extension).

    Retourne (grappes d'indices croissants, ancres restées seules, plus grand paquet), avec
    exactement la sémantique de ``similar_groups`` de l'extension Rust.
    """
    n = len(hashes)
    tol = tolerance
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    # Empreintes identiques : un seul représentant. Avant, 3 001 images au même dHash
    # remplissaient les huit paquets et étaient toutes abandonnées ; elles forment
    # maintenant un groupe, sans comparaison deux à deux.
    representatives: dict[int, int] = {}
    for idx, h in enumerate(hashes):
        first = representatives.setdefault(h, idx)
        if first != idx:
            parent[idx] = first

    # Partager les 64 bits en « tolérance + 1 » tranches : deux hashes à distance ≤ tol
    # en partagent forcément une. Des tranches plus larges réduisent beaucoup les paires
    # candidates : quatre tranches de 16 bits à tolérance 3 au lieu de huit tranches de
    # 8 bits. Aucun plafond : un paquet de milliers d'images est comparé, pas écarté.
    parts = 0 if tol == 0 else min(tol + 1, 8)
    shifts: list[tuple[int, int]] = []
    width, extra = divmod(64, parts) if parts else (0, 0)
    offset = 0
    for index in range(parts):
        bits = width + (1 if index < extra else 0)
        shifts.append((offset, (1 << bits) - 1))
        offset += bits
    chunk_values = [tuple((h >> shift) & mask for shift, mask in shifts) for h in hashes]
    buckets: dict[tuple[int, int], list[int]] = {}
    for idx in representatives.values():
        for chunk, value in enumerate(chunk_values[idx]):
            buckets.setdefault((chunk, value), []).append(idx)
    largest = max((len(members) for members in buckets.values()), default=0)
    if largest > LARGE_BUCKET:
        hooks.log("INFO", f"Paquet de {largest} empreintes proches : comparaison complète, "
                          "aucune image écartée.")

    # Une paire proche n'est traitée que dans la première tranche où elle est égale : les
    # tranches sont parcourues dans l'ordre et les valeurs déjà égales le disent. La distance
    # passe avant l'union : une paire lointaine (le cas courant) ne paie pas deux parcours
    # d'ensemble. Aucun ensemble de paires en mémoire, donc pas de pic sur une grande grappe.
    for (chunk, _value), members in sorted(buckets.items()):
        if len(members) < 2:
            continue
        hooks.check()
        if len(members) > BKTREE_THRESHOLD:
            # Gros paquet : l'arbre BK ne visite que les empreintes à distance ≤ tolérance.
            tree = _BKTree(hooks.check)
            for pos, ia in enumerate(members):
                if pos % 128 == 0:
                    hooks.check()
                for ib in tree.query(hashes[ia], tol):
                    ra, rb = find(ia), find(ib)
                    if ra != rb:
                        parent[rb] = ra
                tree.add(hashes[ia], ia)
            continue
        for a in range(len(members) - 1):
            ia = members[a]
            ha = hashes[ia]
            va = chunk_values[ia]
            if a % 128 == 0:
                hooks.check()
            for b in range(a + 1, len(members)):
                ib = members[b]
                if (ha ^ hashes[ib]).bit_count() > tol:
                    continue
                if chunk:
                    vb = chunk_values[ib]
                    if any(va[earlier] == vb[earlier] for earlier in range(chunk)):
                        continue
                ra, rb = find(ia), find(ib)
                if ra != rb:
                    parent[rb] = ra

    comps: dict[int, list[int]] = {}
    for idx in range(n):
        comps.setdefault(find(idx), []).append(idx)

    rank = {idx: position for position, idx in enumerate(order)}
    clusters: list[list[int]] = []
    singles: list[int] = []
    for comp in comps.values():
        pending = set(comp)
        tree = None
        ordered = sorted(comp, key=rank.__getitem__)
        if len(comp) > BKTREE_THRESHOLD:
            tree = _BKTree(hooks.check)
            for idx in comp:
                tree.add(hashes[idx], idx)
        for anchor in ordered:
            if anchor not in pending:
                continue
            hooks.check()
            ah = hashes[anchor]
            if tree is not None:
                cluster = [idx for idx in tree.query(ah, tol) if idx in pending]
            else:
                cluster = [idx for idx in pending if (hashes[idx] ^ ah).bit_count() <= tol]
            if len(cluster) >= 2:
                clusters.append(sorted(cluster))
            elif cluster:
                singles.append(cluster[0])
            pending.difference_update(cluster)
    return clusters, singles, largest


def find_similar_groups(exact: list[list[FileItem]], items: list[FileItem], options: ScanOptions,
                        hooks: Hooks, stats: ScanStats) -> tuple[list[list[FileItem]], list[list[FileItem]]]:
    """Regroupe les images proches par dHash. Un groupe de doublons exacts d'images est représenté
    par un seul exemplaire et rejoint, avec tous ses membres, le groupe similaire qui l'accueille.
    Retourne (groupes exacts restants, groupes similaires)."""
    grouped = {id(i) for g in exact for i in g}
    units: list[list[FileItem]] = [g for g in exact if g[0].path.suffix.lower() in SIMILAR_EXTS]
    units += [[i] for i in items if id(i) not in grouped and i.path.suffix.lower() in SIMILAR_EXTS]
    passthrough = [g for g in exact if g[0].path.suffix.lower() not in SIMILAR_EXTS]
    if len(units) < 2:
        return exact, []

    hooks.status("Analyse visuelle…")
    res = hooks.pmap(_guarded(hooks, _hash_image), [u[0] for u in units], PHASE_VISUAL)
    hooks.check()

    valid: list[tuple[list[FileItem], int]] = []
    unhashed: list[list[FileItem]] = []
    for unit, out in zip(units, res, strict=False):
        if out is None:
            stats.unreadable += 1
            unhashed.append(unit)
            continue
        bits, width, height = out
        for member in unit:
            member.width, member.height = width, height
            member.similar_hash = bits
        if bits == 0 or bits == FULL64:
            stats.uniform_skipped += 1
            unhashed.append(unit)
            continue
        valid.append((unit, bits))

    hashes = [h for _, h in valid]
    tol = max(0, min(int(options.tolerance), MAX_TOLERANCE))
    order = sorted(range(len(valid)), key=lambda idx: (
        valid[idx][0][0].pixels, valid[idx][0][0].size,
        str(valid[idx][0][0].path).lower()), reverse=True)
    accelerator = native.load()
    if accelerator is not None:
        clusters, singles, largest = accelerator.similar_groups(hashes, tol, order, hooks.check)
        if largest > LARGE_BUCKET:
            hooks.log("INFO", f"Paquet de {largest} empreintes proches : comparaison complète, "
                              "aucune image écartée.")
    else:
        clusters, singles, largest = _similar_clusters_python(hashes, tol, order, hooks)

    similar: list[list[FileItem]] = []
    remaining = list(passthrough)
    remaining += [u for u in unhashed if len(u) > 1]
    # Grappes « en étoile » autour du meilleur exemplaire de chaque composante : la transitivité du
    # union-find ne doit pas faire entrer un fichier visuellement éloigné du gardien dans le groupe.
    for cluster in clusters:
        similar.append([m for idx in cluster for m in valid[idx][0]])
    for idx in singles:
        if len(valid[idx][0]) > 1:
            remaining.append(valid[idx][0])
    return remaining, similar


# ── 3b. Live Photos et fichiers « modifiés » ──────────────────────────

def find_live_groups(items: list[FileItem], options: ScanOptions, hooks: Hooks,
                     stats: ScanStats) -> tuple[list[list[FileItem]], list[FileItem]]:
    """Jumelle photo + courte vidéo de même nom (même côté, même dossier).

    Retourne (groupes [photos…, vidéo], fichiers restants). Les fichiers jumelés sortent de la suite de
    l'analyse : un groupe de doublons ne peut pas les « avaler » et les faire disparaître de la liste.
    """
    entries = [(f"{it.side}|{it.relative_path.parent.as_posix()}", it.name) for it in items]
    pairs, stats.live_ambiguous = livephoto.pair_up(entries)
    n_photos = sum(1 for _, n in entries if livephoto.is_photo_name(n))
    n_videos = sum(1 for _, n in entries if livephoto.is_video_name(n))
    hooks.log("INFO", f"Live Photos : {n_photos} photo(s) et {n_videos} vidéo(s) candidates → "
                      f"{len(pairs)} nom(s) en commun (photo + vidéo dans le même dossier).")
    if stats.live_ambiguous:
        hooks.log("WARN", f"{stats.live_ambiguous} nom(s) avec plusieurs vidéos (ex. .MOV et .MP4) : ignorés.")
    if not pairs:
        if n_photos and n_videos:
            ex_p = [n for _, n in entries if livephoto.is_photo_name(n)][:3]
            ex_v = [n for _, n in entries if livephoto.is_video_name(n)][:3]
            hooks.log("WARN", "Aucune photo n'a le même nom (hors extension) qu'une vidéo dans son dossier. "
                              f"Ex. photos : {', '.join(ex_p)} | ex. vidéos : {', '.join(ex_v)}")
        return [], items

    videos = [items[v] for _, v in pairs]
    ffprobe = options.ffprobe
    if ffprobe is not None:
        hooks.status("Durée des vidéos…")
        durations = hooks.pmap(_guarded(hooks, lambda it: livephoto.video_duration(ffprobe, it.path,
                                                                                    cancel=hooks.cancel)),
                               videos, PHASE_DURATIONS)
        hooks.check()
    else:
        hooks.log("WARN", "ffprobe absent : durée des vidéos non vérifiée (jumelage par le nom seul).")
        durations = [None] * len(videos)

    groups: list[list[FileItem]] = []
    taken: set[int] = set()
    too_long: list[str] = []
    for (photo_idx, video_idx), duration in zip(pairs, durations, strict=False):
        video = items[video_idx]
        video.duration = duration
        if duration is None:
            stats.live_unknown_duration += 1
        elif duration > options.live_max_seconds:
            stats.live_too_long += 1
            too_long.append(f"{video.name} ({duration:.1f} s)")
            continue
        members = [items[i] for i in photo_idx] + [video]
        groups.append(members)
        taken.update(id(m) for m in members)
    if too_long:
        hooks.log("INFO", f"{len(too_long)} paire(s) écartée(s) : vidéo plus longue que "
                          f"{options.live_max_seconds:g} s (pas une Live Photo). Ex. : {', '.join(too_long[:3])}"
                          " — relevez la durée max si ce sont bien des Live Photos.")
    if stats.live_unknown_duration:
        hooks.log("WARN", f"{stats.live_unknown_duration} vidéo(s) de durée illisible : retenues d'après le nom "
                          "seul ; l'option « écarter la vidéo » ne s'appliquera pas à elles.")
    hooks.log("OK" if groups else "WARN", f"Live Photos repérées : {len(groups)}")
    return groups, [it for it in items if id(it) not in taken]


def find_modified_groups(items: list[FileItem]) -> list[list[FileItem]]:
    """Fichiers de A et de B au même chemin relatif (hors groupes déjà constitués) : le contenu diffère,
    puisque les doublons exacts ont déjà été retirés."""
    by_rel: dict[str, dict[str, FileItem]] = {}
    for it in items:
        by_rel.setdefault(os.path.normcase(str(it.relative_path)), {}).setdefault(it.side, it)
    return [[sides[SIDE_A], sides[SIDE_B]] for sides in by_rel.values() if SIDE_A in sides and SIDE_B in sides]


# ── 4. Assemblage ─────────────────────────────────────────────────────

def _sorted_items(items: list[FileItem]) -> list[FileItem]:
    return sorted(items, key=lambda i: (i.side, str(i.path).lower()))


def _fill_dimensions(groups: list[Group], hooks: Hooks) -> None:
    todo = [i for g in groups for i in g.items
            if i.width is None and i.path.suffix.lower() in IMAGE_EXTS]
    if not todo:
        return
    hooks.status("Lecture des dimensions…")
    dims = hooks.pmap(_guarded(hooks, lambda it: read_dimensions(it.path)), todo, PHASE_DIMENSIONS)
    hooks.check()
    for it, wh in zip(todo, dims, strict=False):
        if wh is not None:
            it.width, it.height = wh


def scan(options: ScanOptions, hooks: Hooks | None = None) -> ScanResult:
    """Analyse complète. Lève ScanCancelled si hooks.cancel() devient vrai ; ValueError si un dossier manque."""
    hooks = hooks or Hooks()
    if not Path(options.folder_a).is_dir():
        raise ValueError(f"Dossier A introuvable : {options.folder_a}")
    if options.folder_b is not None and not Path(options.folder_b).is_dir():
        raise ValueError(f"Dossier B introuvable : {options.folder_b}")
    stats = ScanStats()

    hooks.status("Inventaire des fichiers…")
    items = build_inventory(options, hooks, stats)
    hooks.log("INFO", f"Inventaire : {stats.scanned} fichier(s) retenu(s), {stats.empty} vide(s), "
                      f"{stats.symlinks} lien(s) et {stats.repeated} fichier(s) déjà vu(s) ignoré(s).")

    live: list[list[FileItem]] = []
    if options.live:
        live, items = find_live_groups(items, options, hooks, stats)
    if not (options.exact or options.similar or options.live):
        hooks.log("WARN", "Aucune détection activée : rien à analyser.")

    exact = find_exact_groups(items, hooks, stats) if options.exact else []
    similar: list[list[FileItem]] = []
    if options.similar:
        exact, similar = find_similar_groups(exact, items, options, hooks, stats)
        hooks.log("INFO", f"{stats.uniform_skipped} image(s) quasi unie(s) ignorée(s) pour la similarité.")

    modified: list[list[FileItem]] = []
    if options.find_modified and options.folder_b is not None:
        grouped = {id(i) for g in (*exact, *similar) for i in g}
        modified = find_modified_groups([i for i in items if id(i) not in grouped])

    groups = [Group(0, KIND_LIVE, _sorted_items(g)) for g in live]
    groups += [Group(0, KIND_EXACT, _sorted_items(g)) for g in exact]
    groups += [Group(0, KIND_SIMILAR, _sorted_items(g)) for g in similar]
    groups += [Group(0, KIND_MODIFIED, _sorted_items(g)) for g in modified]
    _fill_dimensions(groups, hooks)
    strategy = strategy_from_key(options.strategy)
    for g in groups:
        resolve_group(g, strategy, options.live_drop_video)
    groups.sort(key=lambda g: (-g.reclaimable, -g.potential_gain, str(g.items[0].path).lower()))
    for number, g in enumerate(groups, start=1):
        g.id = number

    files, _, gain = totals(groups)
    stats.exact_groups = sum(1 for g in groups if g.kind == KIND_EXACT)
    stats.similar_groups = sum(1 for g in groups if g.kind == KIND_SIMILAR)
    stats.live_groups = sum(1 for g in groups if g.kind == KIND_LIVE)
    stats.modified_groups = sum(1 for g in groups if g.kind == KIND_MODIFIED)
    stats.grouped_files, stats.reclaimable = files, gain
    if stats.unreadable:
        hooks.log("WARN", f"{stats.unreadable} fichier(s) illisible(s) ignoré(s).")
    hooks.log("OK", stats.summary())
    return ScanResult(groups=groups, stats=stats, options=options)
