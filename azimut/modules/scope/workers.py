"""Worker d'Azimut Scope : parcours des deux dossiers (lecture seule)."""
from __future__ import annotations

import os
from collections.abc import Iterable, Sequence
from itertools import zip_longest
from pathlib import Path

from PySide6.QtCore import QObject, QT_TRANSLATE_NOOP, Signal

from azimut.core import native
from azimut.core.fsutil import atomic_write_text
from azimut.core.logs import get_logger
from azimut.core.workers import BaseWorker
from azimut.modules.scope import engine as eng

_log = get_logger(__name__)

# Quelques lectures simultanées suffisent : le disque reste le facteur limitant.
HASH_WORKERS = 4
# Le décodage d'images consomme beaucoup plus de mémoire que la lecture par blocs :
# deux images à la fois suffisent, avec l'attente mémoire de BaseWorker.
VISUAL_WORKERS = 2
# La RAM peut rester saturée durablement (navigateur, machine de 8 Go…) : après cette attente
# bornée, la phase visuelle continue avec un avertissement au lieu de rester bloquée.
VISUAL_MEMORY_MAX_WAIT = 20.0
# Lots du hachage natif : bornés pour publier la progression et s'arrêter vite à l'annulation.
BATCH_FILES = 64
BATCH_BYTES = 16 * 1024 * 1024


def _same_volume(root_a: Path | str, root_b: Path | str) -> bool:
    """Vrai si les deux racines sont sur le même volume (ou si l'information manque)."""
    try:
        return os.stat(root_a).st_dev == os.stat(root_b).st_dev
    except (OSError, ValueError):
        return True


def _interleave_tasks(tasks_a: list, tasks_b: list) -> list:
    """Alterne les tâches A et B pour faire travailler deux volumes en parallèle."""
    merged = []
    for left, right in zip_longest(tasks_a, tasks_b):
        if left is not None:
            merged.append(left)
        if right is not None:
            merged.append(right)
    return merged


class _ReportWriteError(Exception):
    """Erreur d'écriture attendue : message court, sans trace inutile dans le journal."""

    expected = True


class ReportWorker(BaseWorker):
    """Génère un rapport Scope, ou l'écrit, hors du fil de l'interface."""

    keeps_awake = False

    def __init__(self, cmp: eng.Comparison, only_differences: bool, fmt: str,
                 *, path: str | None = None, mode: str = "copy",
                 parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._cmp = cmp
        self._only_differences = bool(only_differences)
        self._format = fmt
        self._path = path
        self.mode = mode
        self.path = path

    def do_work(self) -> str | None:
        builders = {"txt": eng.report_text, "csv": eng.report_csv, "html": eng.report_html}
        self.check_cancelled()
        text = builders[self._format](self._cmp, self._only_differences)
        self.check_cancelled()
        if self._path is None:
            return text
        try:
            atomic_write_text(Path(self._path), text, encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise _ReportWriteError(str(exc)) from exc
        try:                       # export choisi par l'utilisateur : droits d'un fichier ordinaire
            os.chmod(self._path, 0o644)
        except OSError as exc:
            _log.debug("Droits du rapport exporté non modifiés (%s) : %s", self._path, exc)
        return None


class RecompareWorker(BaseWorker):
    """Relance la comparaison des structures déjà analysées (audit du contenu)."""

    keeps_awake = False

    def __init__(self, a: eng.Structure, b: eng.Structure, compare_content: bool,
                 parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._a, self._b = a, b
        self._compare_content = bool(compare_content)

    def do_work(self) -> eng.Comparison:
        self.check_cancelled()
        result = eng.compare(self._a, self._b, compare_content=self._compare_content,
                             cancel=self.is_cancelled)
        self.check_cancelled()
        return result


class PathImportWorker(BaseWorker):
    """Résout les dossiers des chemins importés sans appels disque sur le fil UI."""

    announces_busy = False
    keeps_awake = False

    def __init__(self, paths: list[str], parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._paths = list(paths)
        self.directory_checks: dict[str, bool] = {}
        self.same_folder = False

    def do_work(self) -> list[str]:
        self.check_cancelled()
        dirs: list[str] = []
        seen: set[str] = set()
        for raw in self._paths:
            self.check_cancelled()
            cleaned = eng.clean_path(raw)
            if not cleaned:
                continue
            path = Path(cleaned)
            directory = str(path if path.is_dir() else path.parent)
            if directory not in seen:
                seen.add(directory)
                dirs.append(directory)
        checks: dict[str, bool] = {}
        for directory in dirs[:2]:
            self.check_cancelled()
            checks[eng.clean_path(directory)] = Path(directory).is_dir()
        same = False
        if len(dirs) >= 2:
            self.check_cancelled()
            try:
                same = Path(dirs[0]).resolve() == Path(dirs[1]).resolve()
            except (ValueError, OSError):
                same = False
        self.directory_checks = checks
        self.same_folder = same
        self.check_cancelled()
        return dirs


class CompareWorker(BaseWorker):
    """Compte les fichiers des deux dossiers ; en audit, calcule les empreintes vérifiables.

    Les vidéos sont exclues de l'audit : aucun octet n'est lu pour elles, elles
    restent comparées par nom et effectif. Résultat : `engine.Comparison`.
    """

    steps_planned = Signal(object)                 # [(clé, libellé, nombre de fichiers), …]

    def __init__(self, folder_a: Path | str, folder_b: Path | str, parent: QObject | None = None,
                 *, file_kind: str = eng.FILE_KIND_DEFAULT,
                 file_kinds: Iterable[str] | None = None,
                 compare_content: bool = False) -> None:
        super().__init__(parent)
        self._a, self._b = folder_a, folder_b
        self._file_kind = file_kind
        self._file_kinds = tuple(file_kinds) if file_kinds is not None else None
        self._compare_content = compare_content
        self.ok_count = 0
        self.error_count = 0
        self.summary = ""

    def do_work(self) -> eng.Comparison:
        self.emit_status(self.tr("Analyse de la mère…"))
        a = eng.scan_structure(self._a, cancel=self.is_cancelled, file_kind=self._file_kind,
                               file_kinds=self._file_kinds)
        self.check_cancelled()
        self.emit_status(self.tr("Analyse de la fille…"))
        b = eng.scan_structure(self._b, cancel=self.is_cancelled, file_kind=self._file_kind,
                               file_kinds=self._file_kinds)
        self.check_cancelled()
        if self._compare_content:
            self._fingerprint(a, b)
        cmp = eng.compare(a, b, compare_content=self._compare_content,
                          cancel=self.is_cancelled)
        diffs = len(cmp.differences())
        self.ok_count, self.error_count = len(cmp.rows) - diffs, diffs
        audit_spec: dict = {"context": "CompareWorker", "parts": []}
        content = eng.content_summary(cmp)
        link_parts: list = []
        if content.links:
            link_parts.append([
                QT_TRANSLATE_NOOP("CompareWorker", " · {count} lien(s) symbolique(s) non vérifié(s)"),
                {"count": content.links}])
        if self._compare_content:
            parts: list = []
            if content.unverified_files:
                parts.append([
                    QT_TRANSLATE_NOOP("CompareWorker", " · contenu non vérifié pour {count} fichier(s)"),
                    {"count": content.unverified_files}])
            parts.extend(link_parts)
            if parts:
                audit_spec = {"context": "CompareWorker", "parts": parts}
            elif cmp.has_videos:
                audit_spec = {"context": "CompareWorker", "parts": [[
                    QT_TRANSLATE_NOOP("CompareWorker", " · contenu vérifié (hors vidéos)"), {}]]}
            else:
                audit_spec = {"context": "CompareWorker", "parts": [[
                    QT_TRANSLATE_NOOP("CompareWorker", " · contenu vérifié"), {}]]}
        elif link_parts:
            audit_spec = {"context": "CompareWorker", "parts": link_parts}
        self.set_summary(
            QT_TRANSLATE_NOOP(
                "CompareWorker",
                "mère {a_files} fichier(s) / {a_folders} dossier(s) · fille {b_files} fichier(s) / "
                "{b_folders} dossier(s) · {diffs} dossier(s) différent(s){audit}"),
            a_files=a.files, a_folders=a.folders, b_files=b.files, b_folders=b.folders,
            diffs=diffs, audit=audit_spec)
        self.emit_log("OK" if cmp.identical else "WARN", self.summary)
        return cmp

    def _fingerprint(self, a: eng.Structure, b: eng.Structure) -> None:
        """Calcule les empreintes exactes, puis visuelles des images, avec progression."""
        self.emit_status(self.tr("Calcul des empreintes (lecture seule)…"))
        a.digests, b.digests = {}, {}

        def collect(structure: eng.Structure) -> list[tuple[eng.Structure, str, str, str]]:
            collected: list[tuple[eng.Structure, str, str, str]] = []
            for folder, kind, name in eng.iter_files(structure):
                # Les vidéos ne sont pas vérifiées : aucun octet n'est lu. Leurs
                # noms et effectifs restent comparés par la structure.
                if eng.content_audited(kind):
                    collected.append((structure, folder, kind, name))
            return collected

        tasks_a = collect(a)
        tasks_b = collect(b)
        # Deux volumes distincts peuvent lire en parallèle : alterner les tâches
        # évite que toutes celles de A précèdent celles de B dans les lots.
        tasks = tasks_a + tasks_b if _same_volume(a.root, b.root) else _interleave_tasks(tasks_a, tasks_b)
        image_capacity = sum(1 for _structure, _folder, kind, _name in tasks
                             if kind == eng.FILE_KIND_IMAGES)
        if not tasks:
            return
        # La fonction renvoie le total des unités de travail annoncées, pour que
        # les segments et l'échelle de la barre ne puissent pas diverger.
        progress_total = self._announce_steps(len(tasks), image_capacity)
        results = None
        if native.load() is not None:
            results = self._fingerprint_native(tasks, progress_total)
        if results is None:
            results = self.map_parallel(self._hash_task, tasks, workers=HASH_WORKERS,
                                        label=self.tr("Empreintes"),
                                        progress_total=progress_total)
        for (structure, folder, kind, name), digest in zip(tasks, results, strict=False):
            if digest:
                eng.record_digest(structure, folder, kind, name, digest)
            else:
                # Sentinelle unique : un fichier illisible ne peut jamais être déclaré
                # identique à un autre fichier. Le WARN a déjà été émis.
                eng.record_digest(structure, folder, kind, name,
                                  f"\x00{structure.root}\x00{folder}\x00{kind}\x00{name}")
        # Jalon forcé : même si les empreintes de deux petits dossiers finissent
        # dans la même fenêtre de limitation, la barre atteint la frontière des
        # deux phases avant que l'analyse visuelle (plus lente) ne commence.
        self.emit_progress(len(tasks), progress_total, self.tr("Empreintes"), force=True)
        self._fingerprint_visuals(a, b, progress_base=len(tasks))
        self.check_cancelled()

    @staticmethod
    def _task_path(task: tuple[eng.Structure, str, str, str]) -> Path:
        structure, folder, _kind, name = task
        return eng.file_path(structure, folder, name)

    @staticmethod
    def _safe_size(path: Path) -> int:
        try:
            return max(0, int(os.lstat(path).st_size))
        except (OSError, ValueError):
            return 0

    def _fingerprint_native(self, tasks: list[tuple[eng.Structure, str, str, str]],
                            progress_total: int) -> list[str] | None:
        """Hache les fichiers par lots Rust ; None si un chemin impose le repli Python."""
        default_digest = getattr(eng, "_DEFAULT_FULL_DIGEST", eng.full_digest)
        if eng.full_digest is not default_digest:
            return None                     # wrapper remplacé (test, personnalisation) : repli Python
        for position, task in enumerate(tasks):
            if position % 256 == 0:
                self.check_cancelled()
            try:
                raw_path = os.fspath(self._task_path(task))
                raw_path.encode("utf-8")
                if "\x00" in raw_path:
                    return None
            except (TypeError, UnicodeEncodeError):
                return None                 # nom non UTF-8 : tout le lot passe par le repli Python
        self.check_cancelled()
        results = [""] * len(tasks)
        sizes: list[int] = []
        for position, task in enumerate(tasks):
            if position % 256 == 0:
                self.check_cancelled()
            sizes.append(self._safe_size(self._task_path(task)))
        self.check_cancelled()
        label = self.tr("Empreintes")
        self.emit_progress(0, progress_total, label)
        done = 0
        native_failed = False
        python_jobs: list[int] = []
        batch_cap = BATCH_BYTES * HASH_WORKERS

        def flush_batch(batch_indices: list[int], batch_paths: list[Path]) -> None:
            nonlocal done, native_failed
            self.check_cancelled()
            if native_failed:
                python_jobs.extend(batch_indices)
                return
            try:
                outcomes = native.digest_batch(
                    batch_paths, "full", workers=min(HASH_WORKERS, len(batch_indices)),
                    max_full_bytes=BATCH_BYTES, cancel=self.is_cancelled)
            except Exception:               # noqa: BLE001 - l'extension ne doit jamais bloquer l'audit
                outcomes = None
            if outcomes is None and self.is_cancelled():
                self.check_cancelled()
            if outcomes is None:
                if not native_failed:
                    native_failed = True
                    self.emit_log("WARN", self.tr(
                        "Extension native en échec pour les empreintes : repli Python fichier par fichier."
                    ))
                python_jobs.extend(batch_indices)
                return
            retry_indices: list[int] = []
            for offset, task_index in enumerate(batch_indices):
                digest, _full, error = outcomes[offset]
                current_path = batch_paths[offset]
                if isinstance(error, native.BatchRetry):
                    # Fichier agrandi entre l'inventaire et le lot : il rejoint le
                    # pool Python différé, sans bloquer les lots suivants.
                    retry_indices.append(task_index)
                    continue
                if error is None and digest is None:
                    error = OSError(f"lecture incomplète : {current_path}")
                if error is not None:
                    self.emit_log("WARN", self.tr(
                        "Fichier illisible, contenu non vérifié : {path} ({error})"
                    ).format(path=current_path, error=error))
                    results[task_index] = ""
                else:
                    results[task_index] = digest
            python_jobs.extend(retry_indices)
            done += len(batch_indices) - len(retry_indices)
            self.emit_progress(done, progress_total, label)

        batch_indices: list[int] = []
        batch_paths: list[Path] = []
        batch_bytes = 0
        for index, size in enumerate(sizes):
            if index % 256 == 0:
                self.check_cancelled()
            if size > BATCH_BYTES:
                # Gros fichier : pool Python parallèle et annulable, avec les autres gros.
                python_jobs.append(index)
                continue
            if batch_indices and (len(batch_indices) >= BATCH_FILES
                                  or batch_bytes + size > batch_cap):
                flush_batch(batch_indices, batch_paths)
                batch_indices, batch_paths = [], []
                batch_bytes = 0
            batch_indices.append(index)
            batch_paths.append(self._task_path(tasks[index]))
            batch_bytes += size
        if batch_indices:
            flush_batch(batch_indices, batch_paths)
        if python_jobs:
            python_tasks = [tasks[index] for index in python_jobs]
            python_results = self.map_parallel(
                self._hash_task, python_tasks, workers=HASH_WORKERS, label=label,
                progress_base=done, progress_total=progress_total)
            for task_index, digest in zip(python_jobs, python_results, strict=False):
                results[task_index] = digest or ""
        self.check_cancelled()
        return results

    def _announce_steps(self, hashed: int, images: int) -> int:
        """Annonce les phases et renvoie leur total en unités de travail.

        Les images sont déjà comprises dans les fichiers empreintés : elles
        comptent une seconde fois comme travail visuel.
        """
        steps: list[tuple[str, str, int]] = []
        if hashed:
            steps.append(("hash", self.tr("Empreintes (fichiers, rapide)"), hashed))
        if images:
            steps.append(("visual", self.tr("Analyse visuelle (images, plus lente)"), images))
        self.steps_planned.emit(steps)
        return hashed + images

    def _fingerprint_visuals(self, a: eng.Structure, b: eng.Structure, *,
                             progress_base: int) -> None:
        """Calcule les empreintes visuelles des images sans équivalent exact en face.

        Une bibliothèque où les deux côtés sont identiques ne décode donc aucune
        image : l'empreinte perceptuelle ne sert qu'aux fichiers dont les octets
        ont changé. La progression reprend après les empreintes exactes, sur une
        échelle recalculée à partir des seules images réellement à analyser.
        """
        # Un fichier n'a besoin d'une empreinte visuelle que s'il peut rester sans
        # équivalent exact après l'appariement par contenu : côté où le nombre de
        # copies d'une même empreinte dépasse celui de l'autre côté. Un doublon
        # resté en surnombre est donc analysé même si une copie exacte existe en
        # face ; sinon un réencodage en face ne pourrait jamais lui être apparié.
        counts: list[dict[tuple[str, str, str], int]] = [{}, {}]
        for index, structure in enumerate((a, b)):
            bucket = counts[index]
            for folder, kind, name in eng.iter_files(structure):
                if kind != eng.FILE_KIND_IMAGES:
                    continue
                digest = (structure.digests or {}).get(folder, {}).get(kind, {}).get(name)
                if not digest or digest.startswith("\x00"):
                    continue
                key = (folder, kind, digest)
                bucket[key] = bucket.get(key, 0) + 1
        # Un dossier sans image en surnombre d'un côté ne peut produire aucune paire :
        # inutile de décoder ses images. Le vis-à-vis doit être en surnombre des deux côtés.
        surplus_folders: list[set[str]] = [set(), set()]
        for index in (0, 1):
            mine, theirs = counts[index], counts[1 - index]
            by_folder: dict[str, list[tuple[tuple[str, str, str], int]]] = {}
            for key, amount in mine.items():
                by_folder.setdefault(key[0], []).append((key, amount))
            for folder, entries in by_folder.items():
                surplus = sum(max(0, amount - theirs.get(key, 0)) for key, amount in entries)
                if surplus > 0:
                    surplus_folders[index].add(folder)
        shared_folders = surplus_folders[0] & surplus_folders[1]
        candidates: list[tuple[eng.Structure, str, str, str]] = []
        for index, structure in enumerate((a, b)):
            mine, theirs = counts[index], counts[1 - index]
            for folder, kind, name in eng.iter_files(structure):
                if kind != eng.FILE_KIND_IMAGES or folder not in shared_folders:
                    continue
                digest = (structure.digests or {}).get(folder, {}).get(kind, {}).get(name)
                if not digest or digest.startswith("\x00"):
                    continue
                key = (folder, kind, digest)
                if mine.get(key, 0) > theirs.get(key, 0):
                    candidates.append((structure, folder, kind, name))
        # Les copies identiques d'un même contenu partagent un seul décodage ; le
        # représentant illisible cède la place à la copie suivante du groupe.
        groups_by_digest: dict[str, list[tuple[eng.Structure, str, str, str]]] = {}
        for task in candidates:
            structure, folder, kind, name = task
            digest = (structure.digests or {}).get(folder, {}).get(kind, {}).get(name)
            if not digest or digest.startswith("\x00"):
                continue
            groups_by_digest.setdefault(digest, []).append(task)
        groups = list(groups_by_digest.values())
        visual_total = self._announce_steps(progress_base, len(groups))
        if not groups:
            # Aucune image à décoder : la barre rejoint tout de suite la fin de
            # l'échelle recalculée, sans laisser une phase visuelle fantôme.
            self.emit_progress(progress_base, visual_total,
                               self.tr("Analyse visuelle"), force=True)
            self.emit_log("INFO", self.tr(
                "Empreintes BLAKE2b : {count} · images à comparer visuellement : 0.")
                          .format(count=eng.fr_count(progress_base, "fichier empreinté", "fichiers empreintés")))
            return
        # Rebase explicite : la capacité visuelle initiale est remplacée par les
        # seuls contenus réellement à décoder, et le total diminue d'autant. Le
        # pourcentage ne peut donc qu'avancer, jamais revenir en arrière.
        self.emit_progress(progress_base, visual_total,
                           self.tr("Analyse visuelle"), force=True)
        self.emit_status(self.tr("Analyse visuelle des images…"))
        results = self.map_parallel(self._visual_group_task, groups, workers=VISUAL_WORKERS,
                                    label=self.tr("Analyse visuelle"),
                                    progress_base=progress_base, progress_total=visual_total)
        image_count = 0
        for group, signature in zip(groups, results, strict=False):
            if signature is None:
                continue
            for structure, folder, kind, name in group:
                eng.record_visual(structure, folder, kind, name, signature)
                image_count += 1
        self._finish_visual_progress(progress_base + len(groups), visual_total)
        self.emit_log("INFO", self.tr(
            "Empreintes BLAKE2b : {count} · images analysées : {images}."
        ).format(count=eng.fr_count(progress_base, "fichier empreinté", "fichiers empreintés"),
                 images=eng.fr_count(image_count, "image", "images")))

    def _finish_visual_progress(self, completed: int, total: int) -> None:
        """Complète l'échelle si des images n'ont pas eu d'empreinte à calculer."""
        if total > completed:
            self.emit_progress(total, total, self.tr("Analyse visuelle"), force=True)

    def _hash_task(self, task: tuple[eng.Structure, str, str, str]) -> str:
        structure, folder, kind, name = task
        path = eng.file_path(structure, folder, name)
        try:
            digest = eng.full_digest(path, self.is_cancelled)
        except OSError as exc:
            self.emit_log("WARN", self.tr(
                "Fichier illisible, contenu non vérifié : {path} ({error})"
            ).format(path=path, error=exc))
            return ""
        if digest is None:
            self.check_cancelled()
        return digest or ""

    def _visual_group_task(self, tasks: Sequence[tuple[eng.Structure, str, str, str]]) -> object | None:
        self.wait_for_memory(max_wait=VISUAL_MEMORY_MAX_WAIT)   # annulable ; protège contre une grosse image
        for structure, folder, _kind, name in tasks:
            self.check_cancelled()
            try:
                return eng.image_signature(eng.file_path(structure, folder, name))
            except OSError:
                # L'empreinte exacte reste valable ; l'image sera simplement
                # comparée comme les autres fichiers si elle est réencodée. Une
                # copie identique lisible peut encore fournir la signature.
                continue
        return None
