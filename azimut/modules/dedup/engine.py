"""Moteur d'Azimut Dedup : inventaire, empreintes, dHash, regroupement (logique pure, sans Qt)."""
from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Callable, Sequence
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from PySide6.QtCore import QT_TRANSLATE_NOOP

from azimut.core import native
from azimut.core.fsutil import (
    blake2b_file, fold_path_case, format_size, iter_files, open_regular, path_key,
)
from azimut.core.history import render_summary_spec
from azimut.core.imagehash import dhash_file, native_dimensions_many, read_dimensions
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
# Originaux capturés à l'import : si un test ou un instrument remplace os.scandir/os.lstat,
# l'inventaire natif laisse le repli Python produire exactement le comportement instrumenté.
_OS_SCANDIR = os.scandir
_OS_LSTAT = os.lstat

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
BKTREE_THRESHOLD = 256             # au-delà : index BK-tree pour éviter les comparaisons deux à deux
MAX_TOLERANCE = 7                  # écart maximal ; l'index découpe 64 bits en tolérance + 1 tranches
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
PHASE_DIGESTS = "Empreintes de vérification"
PHASE_DURATIONS = "Durée des vidéos"
PHASE_DIMENSIONS = "Dimensions"
# Phases limitées par le processeur (dHash, empreintes, dimensions) : plusieurs threads y sont
# utiles même pour de petits fichiers, contrairement aux lectures de gros médias.
CPU_BOUND_PHASES = frozenset({PHASE_VISUAL, PHASE_DIGESTS, PHASE_DIMENSIONS})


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


def phase_worker_count(items: Sequence[Any], label: str) -> int:
    """Threads adaptés à la phase : CPU-bornée ou lectures de fichiers."""
    if label == PHASE_VISUAL:
        # Décodage d'image : 2 threads maximum, comme Scope, pour contenir les pics mémoire.
        return max(1, min(2, os.cpu_count() or 1, len(items)))
    if label in CPU_BOUND_PHASES or label == PHASE_DURATIONS:
        # Sondes ffprobe et calculs CPU : la taille des fichiers ne prédit pas leur durée.
        return max(1, min(4, os.cpu_count() or 1, len(items)))
    return worker_count(items)


@dataclass
class Hooks:
    """Liens avec l'extérieur. Un ScanWorker y branche cancel, emit_log, emit_progress, emit_status,
    wait_memory et `map_parallel` (fn, items, libellé) ; par défaut, un pool de threads local est utilisé."""

    cancel: Callable[[], bool] = _never
    log: Callable[[str, str], None] = _default_log
    progress: Callable[[int, int, str], None] = _no_progress
    status: Callable[[str], None] = _no_status
    map_parallel: Callable[[Callable[[Any], Any], Sequence[Any], str], list[Any]] | None = None
    workers: int | None = None          # None : choisi selon la taille des fichiers
    wait_memory: Callable[[], None] | None = None

    def check(self) -> None:
        if self.cancel():
            raise ScanCancelled()

    def memory_gate(self) -> None:
        """Attend que la RAM redevienne disponible avant un lot ou une image, si branché."""
        if self.wait_memory is not None:
            self.wait_memory()

    def pmap(self, fn: Callable[[Any], Any], items: Sequence[Any], label: str) -> list[Any]:
        """Résultats dans l'ordre ; None pour un élément en échec. Lève ScanCancelled si annulé."""
        def watched(item: Any) -> Any:
            self.memory_gate()
            return fn(item)

        if self.map_parallel is not None:
            return self.map_parallel(watched, items, label)
        return self._local_map(watched, items, label)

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
        pool_size = max(1, self.workers or phase_worker_count(items, label))
        window = pool_size * 2
        pool = ThreadPoolExecutor(max_workers=pool_size)
        pending: dict = {}
        next_index = 0
        done = 0

        def submit_more() -> None:
            nonlocal next_index
            while next_index < total and len(pending) < window:
                future = pool.submit(self._run_one, fn, items[next_index])
                pending[future] = next_index
                next_index += 1

        try:
            submit_more()
            while pending:
                self.check()
                finished, _ = wait(pending, timeout=0.1, return_when=FIRST_COMPLETED)
                for fut in finished:
                    results[pending.pop(fut)] = fut.result()
                    done += 1
                    self.progress(done, total, label)
                submit_more()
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
    unreadable_dirs: int = 0
    cloud_skipped: int = 0
    _unreadable_seen: set[int] = field(default_factory=set, repr=False, compare=False)

    @property
    def group_count(self) -> int:
        return self.exact_groups + self.similar_groups + self.live_groups + self.modified_groups

    def summary_spec(self) -> dict:
        """Modèle du résumé traduisible (contexte DedupStats, compteurs et gain)."""
        kinds = [
            [QT_TRANSLATE_NOOP("DedupStats", "{count} identique(s)"), {"count": self.exact_groups}],
            [QT_TRANSLATE_NOOP("DedupStats", "{count} similaire(s)"), {"count": self.similar_groups}],
        ]
        if self.small_skipped:
            kinds.append([QT_TRANSLATE_NOOP("DedupStats", "{count} ignoré(s) (taille)"),
                          {"count": self.small_skipped}])
        if self.live_groups:
            kinds.append([QT_TRANSLATE_NOOP("DedupStats", "{count} Live Photo(s)"),
                          {"count": self.live_groups}])
        if self.modified_groups:
            kinds.append([QT_TRANSLATE_NOOP("DedupStats", "{count} modifié(s)"),
                          {"count": self.modified_groups}])
        if self.unreadable_dirs:
            kinds.append([QT_TRANSLATE_NOOP("DedupStats", "{count} dossier(s) illisible(s)"),
                          {"count": self.unreadable_dirs}])
        return {"context": "DedupStats", "parts": [[
            QT_TRANSLATE_NOOP(
                "DedupStats",
                "{scanned} fichier(s) analysé(s), {groups} groupe(s) ({kinds}), gain libérable : {gain}"),
            {"scanned": self.scanned, "groups": self.group_count,
             "kinds": {"context": "DedupStats", "join": ", ", "parts": kinds},
             "gain": format_size(self.reclaimable)},
        ]]}

    def summary(self) -> str:
        """Résumé traduit de l'analyse (affiché dans l'historique et la notification de fin)."""
        return render_summary_spec(self.summary_spec())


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
    # Les dossiers protégés passent en premier : un dossier protégé inclus dans l'autre
    # (A = Photos, B = Photos/Originaux) doit garder le drapeau protected de ses fichiers.
    # L'inventaire natif parcourt les racines dans l'ordre reçu et déduplique par inode.
    roots.sort(key=lambda r: not r[2])
    extensions = MEDIA_EXTS if options.media_only else None
    seen: set[str] = set()
    seen_inodes: set[tuple[int, int]] = set()
    items: list[FileItem] = []
    def count_link(_link: Path) -> None:
        stats.symlinks += 1                              # lien écarté par le parcours (jamais suivi)

    unreadable_dirs: set[str] = set()

    def count_dir_error(folder: Path, exc: OSError) -> None:
        key = path_key(folder, resolve=True)
        if key in unreadable_dirs:
            return
        unreadable_dirs.add(key)
        stats.unreadable_dirs += 1
        hooks.log("WARN", f"Dossier illisible, ignoré : {folder} ({exc})")

    def count_cloud(_path: Path) -> None:
        stats.cloud_skipped += 1                          # fichier non téléchargé (AZ-C13)

    if os.scandir is _OS_SCANDIR and os.lstat is _OS_LSTAT:
        native_result = native.dedup_inventory(
            [str(root) for _side, root, _protected in roots], options.recursive,
            extensions, options.skip_hidden, options.min_size, hooks.cancel)
        if native_result is not None:
            raw_items, counts, errors, cancelled = native_result
            for side_idx, rel_folder, code in errors:
                _side, root, _protected = roots[side_idx]
                folder = root / rel_folder if rel_folder else root
                try:
                    detail = os.strerror(code)
                except (ValueError, OverflowError):
                    detail = f"erreur système {code}"
                count_dir_error(folder, OSError(code, detail, str(folder)) if code else OSError(detail))
            # L'inventaire natif est réservé à Unix (None sous Windows) : sur Windows, le
            # parcours Python ci-dessous applique skip_cloud_only (OneDrive, AZ-C13).
            scanned, empty, small, repeated, symlinks, unreadable = counts
            stats.scanned += scanned
            stats.empty += empty
            stats.small_skipped += small
            stats.repeated += repeated
            stats.symlinks += symlinks
            stats.unreadable += unreadable
            for side_idx, rel_path, size, mtime in raw_items:
                side, root, protected = roots[side_idx]
                items.append(FileItem(path=root / rel_path, side=side, root=root, size=size,
                                      mtime=mtime, protected=protected))
            if cancelled:
                hooks.check()
            return items

    for side, root, protected in roots:
        for path in iter_files(root, recursive=options.recursive, extensions=extensions,
                               skip_hidden=options.skip_hidden, follow_symlinks=False,
                               cancel=hooks.cancel, on_link=count_link, on_error=count_dir_error,
                               skip_cloud_only=True, on_cloud=count_cloud):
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
                real = path_key(path, resolve=True)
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

def quick_digest(path: Path, size: int) -> tuple[str, bool]:
    """Empreinte rapide. (hex, True) si elle couvre tout le fichier (≤ 128 Ko), sinon (hex, False).

    L'extension Rust calcule la même empreinte (BLAKE2b-256 ou condensat tronqué à 16 octets) ;
    sans elle, le repli Python ci-dessous s'applique.
    """
    def check_size(f: Any) -> None:
        actual = os.fstat(f.fileno()).st_size
        if actual != size:
            raise native.SizeChanged(f"taille modifiée pendant la lecture : {path} "
                                     f"(attendue {size}, réelle {actual})")

    with open_regular(path) as f:
        check_size(f)
        accelerator = native.load()
        if accelerator is not None:
            digest, full = accelerator.quick_digest(f, size, QUICK_LIMIT, SAMPLE)
            check_size(f)
            return digest, full
        if size <= QUICK_LIMIT:
            data = f.read(size)
            if len(data) != size:
                raise OSError(f"lecture incomplète : {path} "
                              f"({size} octet(s) attendu(s), {len(data)} lu(s))")
            check_size(f)
            h = hashlib.blake2b(data, digest_size=32)   # pas de tampon de 128 Kio pour un petit fichier
            return h.hexdigest(), True
        h = hashlib.blake2b(size.to_bytes(8, "little"), digest_size=16)
        h.update(f.read(SAMPLE))
        f.seek(max(0, size // 2 - SAMPLE // 2))
        h.update(f.read(SAMPLE))
        f.seek(max(0, size - SAMPLE))
        h.update(f.read(SAMPLE))
        check_size(f)
    return h.hexdigest(), False


def full_digest(path: Path, cancel: Callable[[], bool] = _never) -> str | None:
    """Empreinte complète (BLAKE2b 32 octets, blocs de 1 Mio) ; None si annulé en cours de lecture."""
    return blake2b_file(path, cancel, block_size=BLOCK)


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

    Retourne None si l'extension manque ou si des wrappers de hachage ont été remplacés :
    tout le lot repasse alors par le pmap Python d'origine. Un nom non UTF-8 isolé passe
    par le wrapper Python fichier par fichier sans priver les autres du lot natif. Les gros
    fichiers sont isolés dans le wrapper historique pour que l'annulation réponde pendant la lecture.
    """
    if native.load() is None:
        return None
    if (quick_digest is not _DEFAULT_QUICK_DIGEST
            or full_digest is not _DEFAULT_FULL_DIGEST):
        return None
    if not jobs:
        return []
    direct_indices: set[int] = set()
    for index, (item, _mode) in enumerate(jobs):
        try:
            raw_path = os.fspath(item.path)
            if isinstance(raw_path, bytes):
                raw_path = os.fsdecode(raw_path)
            raw_path.encode("utf-8")
            if "\x00" in raw_path:
                direct_indices.add(index)
        except (TypeError, UnicodeEncodeError):
            direct_indices.add(index)
    outcomes: list[tuple[str | None, bool, OSError | None]] = [(None, False, None)] * len(jobs)
    by_mode: dict[str, list[int]] = {}
    for index, (_item, mode) in enumerate(jobs):
        by_mode.setdefault(mode, []).append(index)
    done = 0
    total = len(jobs)
    cancel_errors: list[BaseException] = []
    native_failed = False

    def tracked_cancel() -> bool:
        try:
            return bool(hooks.cancel())
        except BaseException as exc:        # remonte tel quel après l'arrêt des threads Rust
            if not cancel_errors:
                cancel_errors.append(exc)
            raise

    for mode, indices in by_mode.items():
        if mode not in ("quick", "full"):
            return None
        batch_indices: list[int] = []
        batch_bytes = 0
        large_jobs: list[tuple[int, FileItem, str]] = []

        def flush(batch: list[int], mode: str = mode,
                  large_jobs: list[tuple[int, FileItem, str]] = large_jobs) -> None:
            nonlocal done, native_failed
            if not batch:
                return
            hooks.memory_gate()
            hooks.check()
            batch_items = [jobs[i][0] for i in batch]
            paths = [item.path for item in batch_items]
            try:
                if mode == "quick":
                    sizes = [max(0, int(item.size)) for item in batch_items]
                    raw = native.digest_batch(
                        paths, "quick", sizes, limit=QUICK_LIMIT, sample=SAMPLE,
                        workers=_batch_workers(batch_items, label, hooks),
                        cancel=tracked_cancel)
                else:
                    raw = native.digest_batch(
                        paths, "full", workers=_batch_workers(batch_items, label, hooks),
                        max_full_bytes=DIGEST_BATCH_BYTES, cancel=tracked_cancel)
            except Exception as exc:      # noqa: BLE001 - repli fichier par fichier si l'extension échoue
                if cancel_errors:
                    raise
                if hooks.cancel():
                    hooks.check()
                if not native_failed:
                    native_failed = True
                    hooks.log("WARN", f"Extension native en échec pour {label} : "
                                      f"repli Python fichier par fichier ({exc}).")
                raw = None
            if raw is None and hooks.cancel():
                hooks.check()
            if raw is None:
                # Repli Python : le même pool local que les gros fichiers prendra ces emplois,
                # avec une progression relayée sur le total de la phase.
                if not native_failed:
                    native_failed = True
                    hooks.log("WARN", f"Extension native en échec pour {label} : "
                                      "repli Python fichier par fichier.")
                for job_index in batch:
                    large_jobs.append((job_index, jobs[job_index][0], mode))
                return
            # Fichier agrandi après l'inventaire : l'extension a refusé de le lire dans le
            # lot ; le wrapper historique le lit par blocs et répond à l'annulation.
            def retry_outcome(item: FileItem, item_mode: str) -> tuple[str | None, bool, OSError | None]:
                if item_mode == "quick":
                    # La taille d'inventaire ne vaut plus : une empreinte complète reste
                    # sûre (elle couvre tout le contenu actuel) et le moteur garde le fichier.
                    try:
                        digest = full_digest(item.path, hooks.cancel)
                    except OSError as exc:
                        return None, False, exc
                    if digest is None:
                        return None, False, OSError(f"lecture incomplète : {item.path}")
                    return digest, True, None
                return _python_digest_outcome(item, item_mode, hooks)

            def needs_retry(outcome: tuple[str | None, bool, OSError | None]) -> bool:
                error = outcome[2]
                return isinstance(error, (native.BatchRetry, native.SizeChanged))

            raw = [
                retry_outcome(batch_items[pos], mode) if needs_retry(outcome) else outcome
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
            if index in direct_indices:
                # Nom non UTF-8 ou octet nul : seul ce fichier passe par le wrapper Python ;
                # les fichiers valides du même appel restent groupés dans le lot natif.
                large_jobs.append((index, item, mode))
                continue
            if mode == "full" and size > DIGEST_BATCH_BYTES:
                # Gros fichier : hachage Python (annulable pendant la lecture) mais en
                # parallèle via le pool de la phase, comme le repli sans extension.
                if batch_indices:
                    flush(batch_indices)
                    batch_indices = []
                    batch_bytes = 0
                large_jobs.append((index, item, mode))
                continue
            cost = size if mode == "full" or size <= QUICK_LIMIT else 3 * SAMPLE
            if batch_indices and (len(batch_indices) >= DIGEST_BATCH_FILES
                                  or batch_bytes + cost > DIGEST_BATCH_BYTES):
                flush(batch_indices)
                batch_indices = []
                batch_bytes = 0
            batch_indices.append(index)
            batch_bytes += cost
        flush(batch_indices)
        if large_jobs:
            # Pool local unique pour les gros fichiers et le repli d'extension : sa progression
            # est relayée avec le décalage du total de la phase, sans passer par map_parallel
            # (dont la progression par lot ferait reculer la barre globale). La garde mémoire
            # et l'annulation restent branchées sur le Hooks d'origine.
            large_items = [item for _index, item, _mode in large_jobs]
            pool_size = (hooks.workers if hooks.workers is not None
                         else _batch_workers(large_items, label, hooks))
            base = done

            def relay_progress(d: int, _t: int, _l: str, base: int = base) -> None:
                hooks.progress(base + d, total, label)

            runner = Hooks(cancel=hooks.cancel, log=hooks.log, progress=relay_progress,
                           status=hooks.status, map_parallel=None,
                           workers=pool_size, wait_memory=hooks.wait_memory)

            def run_large(job: tuple[int, FileItem, str]) -> tuple[str | None, bool, OSError | None]:
                _index, item, item_mode = job
                return _python_digest_outcome(item, item_mode, hooks)

            results = runner.pmap(run_large, large_jobs, label)
            hooks.check()
            for (index, item, _mode), outcome in zip(large_jobs, results, strict=True):
                if outcome is None:
                    outcome = (None, False, OSError(f"lecture incomplète : {item.path}"))
                outcomes[index] = outcome
                done += 1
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


def _native_batch_cache(items: Sequence[FileItem],
                        batch: Callable[..., Sequence[Any] | None],
                        hooks: Hooks, *, chunk_size: int,
                        with_cancel: bool = False) -> dict[int, Any]:
    """Valeurs non None des sondes par lot ; un lot en échec laisse le repli fichier par fichier."""
    known: dict[int, Any] = {}
    for start in range(0, len(items), chunk_size):
        hooks.memory_gate()
        hooks.check()
        chunk = list(items[start:start + chunk_size])
        paths = [it.path for it in chunk]
        try:
            if with_cancel:
                try:
                    results = batch(paths, cancel=hooks.cancel)
                except TypeError as exc:     # ancien espion ou API sans cancel
                    if "cancel" not in str(exc):
                        raise
                    results = batch(paths)
            else:
                results = batch(paths)
            if results is None:
                if hooks.cancel():
                    hooks.check()
                continue
            if len(results) != len(chunk):
                raise RuntimeError(f"résultat de lot incomplet ({len(results)}/{len(chunk)})")
            for it, value in zip(chunk, results, strict=True):
                if value is not None:
                    known[id(it)] = value
        except native.BatchCancelled:
            hooks.check()
            continue
        except Exception as exc:  # noqa: BLE001 - le repli fichier par fichier garde la main
            hooks.log("WARN", f"Sonde par lot ignorée, repli fichier par fichier : {exc}")
            break
        hooks.check()
    return known


def _mark_unreadable(stats: ScanStats, item: FileItem) -> None:
    """Compte un fichier illisible une seule fois, même s'il traverse plusieurs phases."""
    key = id(item)
    if key in stats._unreadable_seen:
        return
    stats._unreadable_seen.add(key)
    stats.unreadable += 1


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
                _mark_unreadable(stats, it)
                continue
            it.digest, it.digest_full = res[0], res[1]
            quick_groups.setdefault((it.size, res[0]), []).append(it)
    else:
        hooks.check()
        for it, (digest, full, error) in zip(candidates, outcomes, strict=True):
            if error is not None or digest is None:
                _log_unreadable(hooks, it, error)
                _mark_unreadable(stats, it)
                continue
            it.digest, it.digest_full = digest, full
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
                    it.digest, it.digest_full = "", False   # empreinte partielle inutilisable comme preuve
                    _mark_unreadable(stats, it)
                    continue
                it.digest, it.digest_full = digest, True
                full_groups.setdefault((it.size, digest), []).append(it)
        else:
            hooks.check()
            for it, (digest, _full, error) in zip(need_full, outcomes, strict=True):
                if error is not None or digest is None:
                    _log_unreadable(hooks, it, error)
                    it.digest, it.digest_full = "", False
                    _mark_unreadable(stats, it)
                    continue
                it.digest, it.digest_full = digest, True
                full_groups.setdefault((it.size, digest), []).append(it)
        exact.extend(m for m in full_groups.values() if len(m) > 1)
    return exact


# ── 3. Images similaires ──────────────────────────────────────────────

def _hash_image(item: FileItem) -> tuple[int, int, int] | None:
    try:
        # Le plafond de pixels par défaut de dhash_file (MAX_VISUAL_PIXELS) protège
        # aussi la similarité Dedup contre les images géantes ou piégées.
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
            _mark_unreadable(stats, unit[0])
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

    n = len(valid)
    hashes = [h for _, h in valid]
    tol = max(0, min(int(options.tolerance), MAX_TOLERANCE))
    hooks.memory_gate()
    order = sorted(range(n), key=lambda idx: (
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
        known_durations: dict[int, float] = _native_batch_cache(
            videos, native.media_duration_many, hooks, chunk_size=64, with_cancel=True)

        def duration(item: FileItem) -> float | None:
            known = known_durations.get(id(item))
            if known is not None:
                return known
            return livephoto.video_duration(ffprobe, item.path, cancel=hooks.cancel)

        durations = hooks.pmap(_guarded(hooks, duration), videos, PHASE_DURATIONS)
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


def _modified_pairs(items: list[FileItem]) -> list[tuple[FileItem, FileItem]]:
    """Couples A/B au même chemin relatif, avant toute comparaison de contenu."""
    by_rel: dict[str, dict[str, FileItem]] = {}
    for it in items:
        by_rel.setdefault(fold_path_case(str(it.relative_path)), {}).setdefault(it.side, it)
    return [(sides[SIDE_A], sides[SIDE_B]) for sides in by_rel.values()
            if SIDE_A in sides and SIDE_B in sides]


def _plan_digest_work(pairs: list[tuple[FileItem, FileItem]],
                      extras: Sequence[FileItem] = ()) -> dict[int, tuple[FileItem, str]]:
    """Empreintes manquantes des fichiers groupés ou comparés.

    Tout fichier de plus de QUICK_LIMIT reçoit une empreinte **complète** : la vérification d'une
    suppression définitive doit porter sur tout le contenu, pas seulement sur trois échantillons.
    Un petit fichier est haché en entier par l'empreinte rapide."""
    work: dict[int, tuple[FileItem, str]] = {}

    def want(item: FileItem) -> None:
        if item.size > QUICK_LIMIT:
            if not (item.digest and item.digest_full):
                work[id(item)] = (item, "full")
        elif not item.digest:
            work[id(item)] = (item, "quick")

    for item in extras:
        want(item)
    for a, b in pairs:
        want(a)
        want(b)
    return work


def _run_digest_phase(work: dict[int, tuple[FileItem, str]], hooks: Hooks,
                      stats: ScanStats) -> None:
    """Calcule les empreintes manquantes en une phase parallèle annulable."""
    if not work:
        return
    hooks.status("Empreintes de vérification…")
    jobs = list(work.values())

    def digest_job(entry: tuple[FileItem, str]) -> tuple | None:
        item, mode = entry
        try:
            if mode == "full":
                digest = full_digest(item.path, hooks.cancel)
                return None if digest is None else ("full", digest)
            hexdigest, full = quick_digest(item.path, item.size)
            return ("quick", hexdigest, full)
        except OSError as exc:
            hooks.log("WARN", f"Fichier illisible, ignoré : {item.path} ({exc})")
            return None

    outcomes = _native_digest_batch(jobs, hooks, PHASE_DIGESTS)
    if outcomes is None:
        results = hooks.pmap(digest_job, jobs, PHASE_DIGESTS)
        hooks.check()
        for (item, mode), result in zip(jobs, results, strict=False):
            if result is None:
                item.digest, item.digest_full = "", False
                _mark_unreadable(stats, item)
                continue
            if mode == "full":
                item.digest, item.digest_full = result[1], True
            else:
                item.digest, item.digest_full = result[1], result[2]
    else:
        hooks.check()
        for (item, mode), (digest, full, error) in zip(jobs, outcomes, strict=True):
            if error is not None or digest is None:
                item.digest, item.digest_full = "", False
                _log_unreadable(hooks, item, error)
                _mark_unreadable(stats, item)
                continue
            if mode == "full":
                item.digest, item.digest_full = digest, True
            else:
                item.digest, item.digest_full = digest, full


def _pair_content_state(a: FileItem, b: FileItem) -> str | None:
    """« same », « different », ou None si le contenu n'a pas pu être vérifié."""
    if a.size != b.size:
        return "different"
    if a.size > QUICK_LIMIT and not (a.digest_full and b.digest_full):
        return None
    if a.digest and b.digest:
        return "same" if a.digest == b.digest else "different"
    return None


def _classify_modified(pairs: list[tuple[FileItem, FileItem]], hooks: Hooks) -> list[list[FileItem]]:
    modified: list[list[FileItem]] = []
    for a, b in pairs:
        state = _pair_content_state(a, b)
        if state == "different":
            modified.append([a, b])
        elif state is None:
            hooks.log("WARN", f"Comparaison A/B impossible, paire ignorée : {a.relative_path}")
    return modified


def find_modified_groups(items: list[FileItem], hooks: Hooks | None = None,
                         stats: ScanStats | None = None) -> list[list[FileItem]]:
    """Fichiers de A et de B au même chemin relatif dont le contenu diffère réellement.

    Une paire de même taille n'est jamais annoncée « modifiée » sans preuve : ses empreintes
    complètes sont comparées (ou rapides pour un petit fichier). Un fichier illisible donne
    une paire ignorée, jamais un faux « modifié »."""
    pairs = _modified_pairs(items)
    if not pairs:
        return []
    hooks = hooks or Hooks()
    stats = stats or ScanStats()
    _run_digest_phase(_plan_digest_work(pairs), hooks, stats)
    return _classify_modified(pairs, hooks)


# ── 4. Assemblage ─────────────────────────────────────────────────────

def _sorted_items(items: list[FileItem]) -> list[FileItem]:
    return sorted(items, key=lambda i: (i.side, str(i.path).lower()))


def _fill_dimensions(groups: list[Group], hooks: Hooks) -> None:
    todo = [i for g in groups for i in g.items
            if i.width is None and i.path.suffix.lower() in IMAGE_EXTS]
    if not todo:
        return
    hooks.status("Lecture des dimensions…")
    known_dimensions: dict[int, tuple[int, int]] = _native_batch_cache(
        todo, lambda paths: native_dimensions_many(paths, cancel=hooks.cancel),
        hooks, chunk_size=256)

    def dimensions(item: FileItem) -> tuple[int, int]:
        known = known_dimensions.get(id(item))
        if known is not None:
            return known
        return read_dimensions(item.path)

    dims = hooks.pmap(_guarded(hooks, dimensions), todo, PHASE_DIMENSIONS)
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
    hooks.memory_gate()
    items = build_inventory(options, hooks, stats)
    cloud_note = (f", {stats.cloud_skipped} fichier(s) uniquement dans le cloud ignoré(s)"
                  if stats.cloud_skipped else "")
    hooks.log("INFO", f"Inventaire : {stats.scanned} fichier(s) retenu(s), {stats.empty} vide(s), "
                      f"{stats.symlinks} lien(s) et {stats.repeated} fichier(s) déjà vu(s) ignoré(s)"
                      f"{cloud_note}.")
    if stats.cloud_skipped:
        hooks.log("WARN", f"{stats.cloud_skipped} fichier(s) uniquement dans le cloud ou hors ligne "
                          "(OneDrive, iCloud Drive…) ignoré(s) pour éviter de les télécharger. "
                          "Rendez-les disponibles hors ligne pour les analyser.")

    live: list[list[FileItem]] = []
    if options.live:
        live, items = find_live_groups(items, options, hooks, stats)
    detection = (options.exact or options.similar or options.live
                 or (options.find_modified and options.folder_b is not None))
    if not detection:
        hooks.log("WARN", "Aucune détection activée : rien à analyser.")

    exact = find_exact_groups(items, hooks, stats) if options.exact else []
    similar: list[list[FileItem]] = []
    if options.similar:
        exact, similar = find_similar_groups(exact, items, options, hooks, stats)
        hooks.log("INFO", f"{stats.uniform_skipped} image(s) quasi unie(s) ignorée(s) pour la similarité.")

    grouped = {id(i) for g in (*exact, *similar, *live) for i in g}
    remaining = [i for i in items if id(i) not in grouped]
    pairs: list[tuple[FileItem, FileItem]] = []
    if options.find_modified and options.folder_b is not None:
        pairs = _modified_pairs(remaining)
    # Une seule phase d'empreintes : comparaison des paires « modifiées » et vérification
    # ultérieure (suppression définitive) des groupes Live, similaires et exacts.
    extras = [i for g in (*live, *exact, *similar) for i in g]
    _run_digest_phase(_plan_digest_work(pairs, extras), hooks, stats)
    modified = _classify_modified(pairs, hooks) if pairs else []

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
    if stats.unreadable_dirs:
        hooks.log("WARN", f"{stats.unreadable_dirs} dossier(s) illisible(s) ignoré(s).")
    hooks.log("OK", stats.summary())
    return ScanResult(groups=groups, stats=stats, options=options)
