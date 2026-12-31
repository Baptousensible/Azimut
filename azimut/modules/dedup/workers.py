"""Threads d'Azimut Dedup : analyse, application, annulation d'une application."""
from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Sequence
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QT_TRANSLATE_NOOP

from azimut.core.fsutil import folder_lock, path_key
from azimut.core.workers import BaseWorker, CancelledError
from azimut.modules.dedup import actions
from azimut.modules.dedup.actions import ApplyOptions, ApplyReport, UndoReport
from azimut.modules.dedup.engine import (
    PHASE_DIGESTS,
    PHASE_DIMENSIONS,
    PHASE_DURATIONS,
    PHASE_FULL,
    PHASE_INVENTORY,
    PHASE_QUICK,
    PHASE_VISUAL,
    Hooks,
    ScanCancelled,
    ScanOptions,
    ScanResult,
    phase_worker_count,
    scan,
)
from azimut.modules.dedup.model import Group

# Tranches de la barre globale (0–100 %) attribuées aux phases de l'analyse, dans l'ordre
# réel d'exécution (les durées des Live Photos sont sondées avant les empreintes). Chaque phase
# possède son propre total : sans cette projection, la barre repartirait de zéro à chaque
# changement de phase — trois fois de suite pour une analyse exacts + similaires.
# Comme Scope, la phase mémoire attend un peu avant de continuer avec un avertissement :
# une RAM saturée durablement (navigateur, machine de 8 Go…) ne doit pas bloquer le lot.
MEMORY_MAX_WAIT = 20.0

_PHASE_SPANS: dict[str, tuple[int, int]] = {
    PHASE_DURATIONS: (5, 10),
    PHASE_QUICK: (10, 35),
    PHASE_FULL: (35, 65),
    PHASE_VISUAL: (65, 90),
    PHASE_DIGESTS: (90, 95),
    PHASE_DIMENSIONS: (95, 100),
}


def _enter_folder_locks(stack: ExitStack, folders: Iterable[Path]) -> None:
    """Verrouille chaque dossier une seule fois, dans un ordre stable (anti-interblocage)."""
    seen_raw: set[object] = set()
    unique: dict[str, Path] = {}
    for folder in folders:
        raw = os.fspath(folder)
        if raw in seen_raw:
            continue
        seen_raw.add(raw)
        path = Path(folder)
        try:
            key = path_key(path, resolve=True)
        except (OSError, ValueError):
            key = path_key(path)
        unique.setdefault(key, path)
    for key in sorted(unique):
        stack.enter_context(folder_lock(unique[key]))


def phase_progress(label: str, done: int, total: int) -> tuple[int, int] | None:
    """Projette (fait, total) d'une phase sur la barre globale ; None si le libellé est inconnu."""
    span = _PHASE_SPANS.get(label)
    if span is None or total <= 0:
        return None
    low, high = span
    done = max(0, min(done, total))
    return low + round((high - low) * done / total), 100


class ScanWorker(BaseWorker):
    """Inventaire, empreintes, dHash et regroupement. `completed` transmet un ScanResult."""

    def __init__(self, options: ScanOptions, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.options = options
        self.result: ScanResult | None = None
        self.ok_count = 0
        self.error_count = 0
        self.summary = ""

    def emit_progress(self, done: int, total: int, label: str = "") -> None:
        """Ramène chaque phase de l'analyse dans sa tranche d'une barre unique."""
        mapped = phase_progress(label, done, total)
        if mapped is None:
            super().emit_progress(done, total, label)
            return
        # Début et fin de phase sont des jalons : la projection ramène la fin à une
        # valeur globale inférieure à 100 (35, 65, 90…), donc le limiteur de BaseWorker
        # la prendrait pour une émission intermédiaire et pourrait la supprimer.
        milestone = total > 0 and (done <= 0 or done >= total)
        super().emit_progress(*mapped, label, force=milestone)

    def _pmap(self, fn: Callable[[Any], Any], items: Sequence[Any], label: str) -> list[Any]:
        return self.map_parallel(fn, items, workers=phase_worker_count(items, label), label=label)

    def do_work(self) -> ScanResult:
        hooks = Hooks(cancel=self.is_cancelled, log=self.emit_log, progress=self.emit_progress,
                      status=self.emit_status, map_parallel=self._pmap,
                      wait_memory=lambda: self.wait_for_memory(max_wait=MEMORY_MAX_WAIT))
        folders = [Path(self.options.folder_a)]
        if self.options.folder_b is not None:
            folders.append(Path(self.options.folder_b))
        with ExitStack() as stack:
            _enter_folder_locks(stack, folders)
            # L'inventaire ne connaît pas son total : une bande animée vaut mieux qu'une barre
            # absente pendant le parcours de milliers de fichiers.
            self.emit_progress(0, 0, PHASE_INVENTORY)
            try:
                result = scan(self.options, hooks)
            except ScanCancelled:
                raise CancelledError() from None
        self.result = result
        self.ok_count = len(result.groups)
        self.error_count = result.stats.unreadable
        self.set_summary_spec(result.stats.summary_spec())
        # Les phases optionnelles (similaires, Live Photos, dimensions) peuvent être
        # sautées : sans ce jalon final, la barre s'arrêtait sur la dernière tranche
        # exécutée alors que l'analyse était bien terminée.
        self.emit_progress(100, 100)
        return result


class ApplyWorker(BaseWorker):
    """Applique les suppressions. `completed` transmet un ApplyReport ; en cas d'annulation,
    le rapport partiel reste disponible dans `self.report`."""

    def __init__(self, groups: list[Group], options: ApplyOptions, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.groups = groups
        self.options = options
        self.report: ApplyReport | None = None
        self.ok_count = 0
        self.error_count = 0
        self.summary = ""

    def do_work(self) -> ApplyReport:
        hooks = Hooks(cancel=self.is_cancelled, log=self.emit_log,
                      progress=self.emit_progress, status=self.emit_status)
        self.emit_status(self.tr("Application des suppressions…"))
        # Toutes les racines des groupes, gardiens conservés compris : un fichier gardé
        # peut être déplacé ou modifié par une autre instance si sa racine n'est pas verrouillée.
        roots = [Path(item.root) for group in self.groups for item in group.items]
        with ExitStack() as stack:
            _enter_folder_locks(stack, roots)
            report = actions.apply_groups(self.groups, self.options, hooks)
        self.report = report
        self.ok_count = report.moved
        self.error_count = report.errors + len(report.skipped)
        self.set_summary(QT_TRANSLATE_NOOP(
            "ApplyWorker", "{moved} fichier(s) traité(s), {skipped} ignoré(s), {errors} erreur(s)"),
            moved=report.moved, skipped=len(report.skipped), errors=report.errors)
        if report.cancelled:
            raise CancelledError()
        return report


class UndoWorker(BaseWorker):
    """Relit un journal.csv et remet les fichiers à leur place. `completed` transmet un UndoReport."""

    def __init__(self, journal: Path, parent: QObject | None = None, *, allow_foreign: bool = False,
                 roots: Iterable[Path] | None = None) -> None:
        super().__init__(parent)
        self.journal = Path(journal)
        self._allow_foreign = allow_foreign      # journal sans racines connues : confirmé par l'utilisateur
        self._roots = [Path(root) for root in roots] if roots is not None else None
        self.report: UndoReport | None = None
        self.ok_count = 0
        self.error_count = 0
        self.summary = ""

    def do_work(self) -> UndoReport:
        hooks = Hooks(cancel=self.is_cancelled, log=self.emit_log,
                      progress=self.emit_progress, status=self.emit_status)
        self.emit_status(self.tr("Restauration depuis le journal…"))
        folders = [self.journal.parent]
        if self._roots is not None:
            folders.extend(self._roots)
        elif not self._allow_foreign:
            roots = actions.journal_roots(self.journal)
            if roots:
                folders.extend(roots)
        with ExitStack() as stack:
            _enter_folder_locks(stack, folders)
            report = actions.undo_journal(self.journal, hooks, roots=self._roots,
                                          allow_foreign=self._allow_foreign)
        self.report = report
        self.ok_count = report.restored
        self.error_count = report.errors
        self.set_summary(QT_TRANSLATE_NOOP(
            "UndoWorker", "{restored} fichier(s) restauré(s), {skipped} ignoré(s), {errors} erreur(s)"),
            restored=report.restored, skipped=report.skipped, errors=report.errors)
        if report.cancelled:
            raise CancelledError()
        return report
