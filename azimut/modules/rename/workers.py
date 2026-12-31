"""Workers d'Azimut Rename : analyse (dates), application des renommages, annulation."""
from __future__ import annotations

import os
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Sequence

from PySide6.QtCore import QObject, QT_TRANSLATE_NOOP

from azimut.core.fsutil import FolderLockError, folder_lock, path_key
from azimut.core.logs import get_logger
from azimut.core.storage import get_storage
from azimut.core.workers import BaseWorker
from azimut.modules.rename import engine as eng
from azimut.modules.tags import api as tags

_log = get_logger("rename.workers")

# ExifTool est rapide sur un lot normal ; ces délais bornent un blocage (réseau, fichier
# défectueux) sans relancer cent appels de deux minutes chacun.
BATCH_TIMEOUT_BASE = 60.0
BATCH_TIMEOUT_PER_FILE = 3.0
FALLBACK_TIMEOUT = 15.0


class RenameRefused(RuntimeError):
    """Refus attendu (verrou de dossier, sauvegarde d'annulation) : message clair sans traceback."""

    expected = True


def _absolute_path(value: Path | str) -> Path:
    try:
        return Path(os.path.abspath(os.path.expanduser(os.fspath(value))))
    except (TypeError, ValueError, OSError):
        return Path(os.path.abspath(str(value)))


def _exiftool_line_ok(path: Path) -> bool:
    """Vrai si le chemin peut figurer sur une ligne du fichier d'arguments ExifTool."""
    try:
        text = os.fspath(path)
    except TypeError:
        return False
    if not isinstance(text, str) or not text:
        return False
    if "\n" in text or "\r" in text or not os.path.isabs(text):
        return False
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _pair_folders(pairs: Sequence[tuple[int, Path, Path]]) -> list[Path]:
    """Dossiers concernés par un lot, sans doublon et dans un ordre stable (verrouillage sans interblocage)."""
    folders: dict[str, Path] = {}
    for _idx, src, dst in pairs:
        for path in (src, dst):
            try:
                folder = Path(os.path.abspath(str(path.parent)))
            except (OSError, ValueError):
                continue
            folders.setdefault(path_key(folder), folder)
    return [folders[key] for key in sorted(folders)]


@dataclass
class ScanResult:
    rows: list[eng.RenameRow] = field(default_factory=list)
    entries: dict[str, dict[str, int]] = field(default_factory=dict)
    base_dir: Path | None = None
    without_meta: int = 0


def _records_for_paths(paths: Sequence[Path], records: list[dict] | None) -> list[dict] | None:
    """Aligne les enregistrements ExifTool sur ``paths`` en vérifiant ``SourceFile``."""
    if not isinstance(records, list) or len(records) != len(paths):
        return None
    if not records:
        return []
    keyed: dict[str, dict] = {}
    all_named = True
    for record in records:
        if not isinstance(record, dict):
            return None
        source = record.get("SourceFile")
        if not isinstance(source, str) or not source:
            all_named = False
            break
        keyed[path_key(source)] = record
    if not all_named:
        return list(records)
    matched: list[dict] = []
    for path in paths:
        record = keyed.get(path_key(path))
        if record is None:
            return None
        matched.append(record)
    return matched


class ScanWorker(BaseWorker):
    """Liste les médias choisis (fichiers et/ou dossiers) et lit leur date de prise de vue (ExifTool, par lots).

    Résultat : ScanResult. ``paths`` limite l'analyse aux chemins indiqués (un fichier choisi
    n'entraîne pas le scan de son dossier) ; sans ``paths``, le dossier ``folder`` est parcouru.
    """

    def __init__(self, folder: Path | str, recursive: bool, exiftool: Path | None,
                 parent: QObject | None = None, *, paths: Sequence[Path | str] | None = None) -> None:
        super().__init__(parent)
        self._folder = _absolute_path(folder)
        self._paths = [_absolute_path(p) for p in paths] if paths is not None else None
        self._recursive = recursive
        self._exiftool = Path(exiftool) if exiftool else None

    # ── Lecture d'un lot ──
    @staticmethod
    def _timeout_for(count: int) -> float:
        return max(BATCH_TIMEOUT_BASE, BATCH_TIMEOUT_PER_FILE * max(1, count))

    def _read_batch(self, batch: Sequence[Path]) -> list[datetime | None]:
        self.check_cancelled()
        if self._exiftool is None:                  # pas d'ExifTool : aucune date connue (pas de crash tardif)
            return [None for _ in batch]
        out: list[datetime | None] = [None for _ in batch]
        # Un nom avec retour à la ligne ou non encodable en UTF-8 ne peut pas passer par le
        # fichier d'arguments ExifTool : il est écarté seul, sans priver le lot de ses dates.
        indices = [i for i, path in enumerate(batch) if _exiftool_line_ok(path)]
        if not indices:
            return out
        paths = [batch[i] for i in indices]
        records, retry = self._run([str(p) for p in paths], self._timeout_for(len(paths)))
        aligned = _records_for_paths(paths, records)
        if aligned is not None:
            for index, record in zip(indices, aligned, strict=True):
                out[index] = eng.date_from_record(record)
            return out
        if not retry or len(paths) == 1:
            return out
        # Sortie incohérente ou erreur d'un fichier : on isole fichier par fichier, avec un
        # délai court, et on s'arrête au premier blocage global au lieu d'enchaîner des minutes.
        for index, path in zip(indices, paths, strict=True):
            self.check_cancelled()
            single, retry_single = self._run([str(path)], FALLBACK_TIMEOUT)
            aligned_single = _records_for_paths([path], single)
            if aligned_single is not None:
                out[index] = eng.date_from_record(aligned_single[0])
            elif single is None and not retry_single:
                self.emit_log("WARN", f"Lecture des dates interrompue pour ce lot après l'échec de « {path.name} ».")
                break
        return out

    def _run(self, lines: list[str], timeout: float) -> tuple[list[dict] | None, bool]:
        """Interroge ExifTool ; renvoie (enregistrements, nouvel essai fichier par fichier possible ?)."""
        try:
            argfile = tags.write_argfile(lines)
        except (OSError, ValueError, UnicodeError) as exc:
            self.emit_log("WARN", f"Fichier d'arguments ExifTool impossible : {exc}")
            return None, False
        try:
            res = self.run_process(eng.read_command(self._exiftool, argfile), timeout=timeout)
        except OSError as exc:
            self.emit_log("WARN", f"ExifTool n'a pas pu être lancé : {exc}")
            return None, False
        finally:
            try:
                argfile.unlink()
            except OSError as exc:
                _log.debug("Fichier d'arguments non supprimé (%s) : %s", argfile, exc)
        if res.cancelled:
            self.check_cancelled()
            return None, False
        if res.timed_out:
            self.emit_log("WARN", f"ExifTool n'a pas répondu dans le délai imparti ({timeout:.0f} s).")
            return None, False
        if res.returncode == -1:                    # lancement impossible (déjà journalisé par run_process)
            return None, False
        return eng.parse_json_records(res.stdout), True

    def do_work(self) -> ScanResult:
        self.emit_status(self.tr("Recherche des fichiers…"))
        targets = self._paths if self._paths is not None else [self._folder]
        if self._paths is not None:
            inv = eng.list_paths(self._paths, self._recursive, cancel=self.is_cancelled)
        else:
            inv = eng.list_files(self._folder, self._recursive, cancel=self.is_cancelled)
        self.check_cancelled()
        if inv.missing:
            shown = ", ".join(str(p) for p in inv.missing[:3]) + ("…" if len(inv.missing) > 3 else "")
            self.emit_log("WARN", f"Chemin(s) introuvable(s), ignoré(s) : {shown}")
        if inv.unreadable:
            shown = ", ".join(str(p) for p in inv.unreadable[:3]) + ("…" if len(inv.unreadable) > 3 else "")
            self.emit_log("WARN", f"Dossier(s) illisible(s), ignoré(s) : {shown}")
        existing = [p for p in targets if p.exists()]
        base_dir = eng.common_base(existing) if existing else None
        if base_dir is None:
            base_dir = self._folder.parent if self._folder.is_file() else self._folder
        total = len(inv.files)
        if inv.ignored:
            top = sorted(inv.ignored.items(), key=lambda kv: -kv[1])[:12]
            self.emit_log("INFO", f"{sum(inv.ignored.values())} fichier(s) d'un autre type ignorés : "
                                  + ", ".join(f"{e} ×{n}" for e, n in top))
        if inv.parasites:
            self.emit_log("INFO", f"{inv.parasites} fichier(s) parasites (« ._* », temporaires) ignorés.")
        if total == 0:
            self.emit_log("WARN", "Aucun fichier image, vidéo ou audio trouvé.")
            return ScanResult(base_dir=base_dir)
        self.emit_log("INFO", f"{total} fichier(s) à analyser.")

        batches: list[list[Path]] = []
        if self._exiftool is None:
            self.emit_log("ERR", "ExifTool introuvable : aucune date de métadonnées n'a pu être lue.")
            dates: list[datetime | None] = [None] * total
            progress_total = total
        else:
            bad_names = sum(1 for path in inv.files if not _exiftool_line_ok(path))
            if bad_names:
                self.emit_log("WARN", f"{bad_names} fichier(s) au nom incompatible avec ExifTool "
                                      "(retour à la ligne ou encodage) : date de métadonnées non lue.")
            batches = [inv.files[i:i + eng.READ_CHUNK] for i in range(0, total, eng.READ_CHUNK)]
            progress_total = len(batches) + total
            self.emit_status(self.tr("Lecture des dates de prise de vue…"))
            out = self.map_parallel(self._read_batch, batches, workers=max(2, min(4, os.cpu_count() or 2)),
                                    label="Lecture des dates", progress_base=0,
                                    progress_total=progress_total)
            dates = []
            for batch, result in zip(batches, out, strict=False):
                dates.extend(result if result is not None and len(result) == len(batch) else [None] * len(batch))
        rows: list[eng.RenameRow] = []
        done_before = len(batches) if self._exiftool is not None else 0
        progress_label = self.tr("Analyse des fichiers…")
        self.emit_status(progress_label)
        self.emit_progress(done_before, progress_total, progress_label)
        for position, (path, date_value) in enumerate(zip(inv.files, dates, strict=False)):
            if position % 64 == 0:
                self.check_cancelled()
            rows.append(eng.make_row(path, date_value))
            self.emit_progress(done_before + position + 1, progress_total, progress_label)
        without = sum(1 for r in rows if r.date_meta is None)
        self.ok_count, self.error_count = total - without, without
        self.set_summary(QT_TRANSLATE_NOOP(
            "ScanWorker", "{dated} avec date de métadonnées, {undated} sans"),
            dated=total - without, undated=without)
        self.emit_log("OK", f"Analyse terminée : {self.summary}.")
        return ScanResult(rows=rows, entries=eng.folder_entries(rows), base_dir=base_dir, without_meta=without)


class ApplyWorker(BaseWorker):
    """Applique les renommages cochés. L'enregistrement d'annulation est écrit AVANT le premier renommage.

    Le dossier est verrouillé pendant l'opération (une autre instance Azimut ne peut pas le
    modifier en même temps). Résultat : {"results": {id: (ok, erreur)}, "key": clé d'annulation | None}.
    """

    def __init__(self, pairs: Sequence[tuple[int, Path, Path]], parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._pairs = list(pairs)
        self.ok_count = 0
        self.error_count = 0
        self.summary = ""
        self.result: dict | None = None        # renseigné même si le lot est annulé

    def do_work(self) -> dict:
        self.result = {"results": {}, "key": None}
        folders = _pair_folders(self._pairs)
        try:
            with ExitStack() as locks:
                for folder in folders:
                    locks.enter_context(folder_lock(folder))
                key = self._save_undo([(s, d) for _i, s, d in self._pairs])
                if key is None and self._pairs:
                    # Sans enregistrement d'annulation, un renommage serait irréversible : on refuse le lot.
                    raise RenameRefused("Sauvegarde d'annulation impossible : aucun fichier n'a été renommé.")
                results = eng.execute_renames(self._pairs, cancel=self.is_cancelled, log=self.emit_log,
                                              progress=self.emit_progress)
                self.ok_count = sum(1 for ok, _ in results.values() if ok)
                self.error_count = sum(1 for ok, _ in results.values() if not ok)
                if key:
                    done = [(s, d) for i, s, d in self._pairs if results.get(i, (False, ""))[0]]
                    if done:
                        self._save_undo(done, key, after=True)        # ne garde que ce qui a réellement été renommé
                    else:
                        try:
                            get_storage().delete(eng.UNDO_COLLECTION, key)
                        except Exception as exc:                      # noqa: BLE001
                            _log.debug("Enregistrement d'annulation non supprimé : %s", exc)
                        key = None
        except FolderLockError as exc:
            self.ok_count, self.error_count = 0, len(self._pairs)
            self.set_summary(QT_TRANSLATE_NOOP(
                "ApplyWorker", "{ok} fichier(s) renommé(s), {errors} erreur(s)"),
                ok=0, errors=self.error_count)
            raise RenameRefused(f"{exc} Aucun fichier n'a été renommé.") from exc
        self.set_summary(QT_TRANSLATE_NOOP(
            "ApplyWorker", "{ok} fichier(s) renommé(s), {errors} erreur(s)"),
            ok=self.ok_count, errors=self.error_count)
        self.emit_log("OK" if not self.error_count else "WARN", self.summary)
        self.result = {"results": results, "key": key}
        self.check_cancelled()
        return self.result

    def _save_undo(self, pairs: Sequence[tuple[Path, Path]], key: str | None = None,
                   *, after: bool = False) -> str | None:
        if not pairs:
            return key
        key = key or tags.new_undo_key()
        try:
            storage = get_storage()
            storage.save(eng.UNDO_COLLECTION, key,
                         eng.undo_record(pairs, datetime.now().isoformat(timespec="seconds"), after=after))
        except Exception as exc:                              # le stockage ne doit pas faire échouer le lot
            self.emit_log("WARN", f"Sauvegarde d'annulation impossible : {exc}")
            return None
        try:
            for old in tags.keys_to_prune(storage.list_keys(eng.UNDO_COLLECTION)):
                storage.delete(eng.UNDO_COLLECTION, old)
        except Exception as exc:                              # noqa: BLE001 - élagage secondaire
            _log.debug("Anciens enregistrements d'annulation non élagués : %s", exc)
        return key


class UndoWorker(BaseWorker):
    """Rend aux fichiers leur ancien nom d'après un enregistrement d'annulation. Résultat : (restaurés, erreurs).

    L'enregistrement est mis à jour : les paires restaurées en sortent, les paires encore
    introuvables ou en échec restent pour une tentative ultérieure. Il est supprimé quand il
    n'y a plus rien à restaurer.
    """

    def __init__(self, key: str, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._key = key
        self.ok_count = 0
        self.error_count = 0
        self.summary = ""

    def do_work(self) -> tuple[int, int]:
        storage = get_storage()
        record = storage.load(eng.UNDO_COLLECTION, self._key)
        if not isinstance(record, dict):
            self.emit_log("ERR", "Enregistrement d'annulation introuvable.")
            return 0, 0
        initial_entries = eng.undo_entries(record)
        folders = _pair_folders([(i, Path(entry["new"]), Path(entry["old"]))
                                 for i, entry in enumerate(initial_entries)])
        locations: dict[int, Path] = {}
        try:
            with ExitStack() as locks:
                for folder in folders:
                    locks.enter_context(folder_lock(folder))
                # Une autre instance a pu annuler ou modifier ce lot pendant l'attente du verrou.
                record = storage.load(eng.UNDO_COLLECTION, self._key)
                if not isinstance(record, dict):
                    self.emit_log("ERR", "Enregistrement d'annulation introuvable.")
                    return 0, 0
                entries_count = len(eng.undo_entries(record))
                plan, skipped = eng.plan_undo(record, check=self.check_cancelled)
                if skipped:
                    self.emit_log("WARN", f"{len(skipped)} fichier(s) absents sous leur nouveau nom (non renommés, ou "
                                          f"déplacés depuis) : ignorés. Ex. : {', '.join(skipped[:3])}")
                if not plan:
                    if entries_count == 0:                   # document vide ou mal formé : on le retire
                        try:
                            storage.delete(eng.UNDO_COLLECTION, self._key)
                        except Exception as exc:             # noqa: BLE001
                            _log.debug("Enregistrement d'annulation mal formé non supprimé : %s", exc)
                    self.set_summary(QT_TRANSLATE_NOOP(
                        "UndoWorker", "{ok} fichier(s) restauré(s), {errors} erreur(s)"), ok=0, errors=0)
                    self.emit_log("OK", self.summary)
                    return 0, 0
                results = eng.execute_renames(plan, cancel=self.is_cancelled, log=self.emit_log,
                                              progress=self.emit_progress, restore=True,
                                              locations=locations)
        except FolderLockError as exc:
            self.ok_count, self.error_count = 0, len(initial_entries)
            self.set_summary(QT_TRANSLATE_NOOP(
                "UndoWorker", "{ok} fichier(s) restauré(s), {errors} erreur(s)"),
                ok=0, errors=self.error_count)
            raise RenameRefused(f"{exc} Aucune restauration effectuée.") from exc

        self.ok_count = sum(1 for ok, _ in results.values() if ok)
        self.error_count = sum(1 for ok, _ in results.values() if not ok)
        self.set_summary(QT_TRANSLATE_NOOP(
            "UndoWorker", "{ok} fichier(s) restauré(s), {errors} erreur(s)"),
            ok=self.ok_count, errors=self.error_count)
        self.emit_log("OK" if not self.error_count else "WARN", self.summary)

        restored_ids = {i for i, (ok, _err) in results.items() if ok}
        remaining = eng.undo_remaining_entries(record, restored_ids, locations)
        try:
            if not remaining:
                storage.delete(eng.UNDO_COLLECTION, self._key)            # annulé : n'est plus proposé
            elif remaining != eng.undo_entries(record):
                updated = dict(record)
                updated["pairs"] = remaining
                storage.save(eng.UNDO_COLLECTION, self._key, updated)
        except Exception as exc:                                          # noqa: BLE001
            self.emit_log("WARN", f"Enregistrement d'annulation non mis à jour : {exc}")
        self.check_cancelled()
        return self.ok_count, self.error_count
