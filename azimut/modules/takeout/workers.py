"""Workers d'Azimut Takeout : analyse des dossiers, application des dates et positions."""
from __future__ import annotations

import os
import stat
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Sequence

from PySide6.QtCore import QObject, QT_TRANSLATE_NOOP

from azimut.core.fsutil import FolderLockError, folder_lock
from azimut.core.storage import get_storage
from azimut.core.workers import BaseWorker, CancelledError
from azimut.modules.tags import api as tags
from azimut.modules.tags.api import ExifToolWorker, UndoWorker, _delete_parts
from azimut.modules.takeout import engine as eng

READ_BATCH = 50                       # fichiers lus en un seul appel ExifTool
READ_BATCH_BYTES = 256 * 1024 * 1024  # plafond par lecture groupée (grosses vidéos)
UNDO_CHECKPOINT_FILES = 25            # taille d'un groupe de préparation (lecture/écriture par lots bornés)


class _UndoUnavailable(Exception):
    """Impossible d'enregistrer l'instantané d'annulation : arrêt avant toute écriture."""


def _unique_paths(paths: Sequence[Path]) -> list[Path]:
    seen: set[str] = set()
    out: list[Path] = []
    for path in paths:
        key = tags.path_key(path)
        if key not in seen:
            seen.add(key)
            out.append(path)
    return sorted(out, key=lambda p: str(p).lower())


def _common_roots(paths: Sequence[Path]) -> list[Path]:
    """Dossiers parents à verrouiller quand un lot n'a pas de racines mémorisées.

    Ne jamais remonter jusqu'à « / » (ou la racine d'un volume) : sur POSIX, deux fichiers
    sous /home et /media partageraient sinon le verrou de la racine du système.
    """
    return _unique_paths([Path(path).parent for path in paths])


def _record_problem(path: Path, rec: dict) -> str | None:
    """Erreur de format signalée par ExifTool pour ce fichier, ou None si lisible."""
    if not isinstance(rec, dict):
        return "Lecture impossible."
    if any(k in rec for k in ("Error", "ExifTool:Error", "File:FileType", "File:FileTypeExtension")):
        return tags.record_error(path, rec)
    return None


@dataclass
class _ReadState:
    """Tags relus une fois, avec l'état du fichier au moment de cette lecture."""
    entries: list[tags.TagEntry]
    mtime: float
    atime: float
    problem: str = ""                 # chemin refusé ou lecture impossible pour ce seul fichier
    pre: dict | None = None           # empreinte du fichier avant lecture (contrôle de dérive)


@dataclass
class _PendingOp:
    """Écriture préparée, pas encore exécutée ; son instantané d'annulation est prêt."""
    idx: int
    item: eng.TakeoutItem
    state: _ReadState
    plan: eng.Plan
    args: list[str]
    before: dict
    unrestorable: list[str]
    record: dict
    force_backup: bool = False


class AnalyzeWorker(BaseWorker):                          # pas besoin d'ExifTool pour analyser
    """Apparie médias et JSON. Résultat : `engine.Analysis`."""

    def __init__(self, folders: Sequence[Path | str], recursive: bool, parent: QObject | None = None,
                 *, files: Sequence[Path | str] = ()) -> None:
        super().__init__(parent)
        self._folders = [Path(f) for f in folders]
        self._files = [Path(f) for f in files]
        self._recursive = recursive
        self._base_done = 0
        self._base_total = 0

    def _on_progress(self, done: int, total: int, label: str) -> None:
        if total <= 0 and done <= 0:
            self.emit_progress(self._base_done, self._base_total, label)
            return
        self.emit_progress(self._base_done + done, self._base_total + total, label)

    def do_work(self) -> eng.Analysis:
        self.emit_status(self.tr("Recherche des médias et des JSON…"))
        self.emit_progress(0, 0, "")
        total = eng.Analysis()
        for folder in self._folders:
            self.check_cancelled()
            if not folder.is_dir():
                self.emit_log("WARN", f"Dossier introuvable : {folder}")
                continue
            def on_error(path: Path, exc: OSError) -> None:
                self.emit_log("WARN", f"Dossier illisible : {path} ({exc})")

            part = eng.analyze(folder, recursive=self._recursive, cancel=self.is_cancelled,
                               progress=self._on_progress, on_error=on_error)
            self.check_cancelled()
            total.items += part.items
            total.orphan_json += part.orphan_json
            self._base_done += len(part.items)
            self._base_total += len(part.items)
        if self._files:
            present: list[Path] = []
            for path in self._files:
                self.check_cancelled()
                if path.exists():
                    present.append(path)
                else:
                    self.emit_log("WARN", f"Fichier introuvable : {path}")
            part = eng.analyze_selected(present, cancel=self.is_cancelled, progress=self._on_progress)
            self.check_cancelled()
            total.items += part.items
            self._base_done += len(part.items)
            self._base_total += len(part.items)
        ready = total.count(eng.STATE_READY)
        self.ok_count, self.error_count = ready, total.count(eng.STATE_NO_JSON) + total.count(eng.STATE_ILLEGIBLE)
        self.set_summary(
            QT_TRANSLATE_NOOP(
                "AnalyzeWorker",
                "{media} média(s) : {ready} prêt(s), {no_json} sans JSON, {no_data} sans données ; "
                "{orphans} JSON sans média"),
            media=len(total.items), ready=ready, no_json=total.count(eng.STATE_NO_JSON),
            no_data=total.count(eng.STATE_NO_DATA), orphans=total.orphan_json)
        self.emit_log("INFO", self.summary)
        return total


class ApplyWorker(ExifToolWorker):
    """Écrit dates et GPS fichier par fichier, avec instantané d'annulation.

    Les tags sont lus par lots (un appel ExifTool pour plusieurs fichiers). Les écritures
    passent par un processus ExifTool persistant (`-stay_open`) : un seul démarrage pour tout
    le lot. Le lot est découpé en groupes : l'instantané d'annulation du groupe est enregistré
    AVANT la première écriture du groupe, donc un arrêt brutal laisse toujours un retour possible.

    Résultat : {"states": {indice: (état, message)}, "key": clé d'annulation | None}.
    """

    def __init__(self, exiftool: Path, items: Sequence[eng.TakeoutItem], options: eng.Options,
                 parent: QObject | None = None, roots: Sequence[Path | str] | None = None) -> None:
        super().__init__(exiftool, parent)
        self._items = list(items)
        self._options = options
        self._roots = [Path(r) for r in roots] if roots else None
        self.result: dict | None = None        # renseigné même si le lot est annulé
        self._undo_saved = False
        self._undo_key: str | None = None

    def do_work(self) -> dict:
        todo = [(i, it) for i, it in enumerate(self._items) if it.state == eng.STATE_READY and it.sidecar]
        total = len(todo)
        states: dict[int, tuple[str, str]] = {}
        records: list[dict] = []
        key: str | None = None
        done = 0
        aborted = False
        self._undo_key = None
        lock_roots = self._lock_roots(todo)
        try:
            with ExitStack() as locks:
                for root in lock_roots:
                    locks.enter_context(folder_lock(root))
                for chunk in self._chunks(todo):
                    self.check_cancelled()
                    prepared = self._read_chunk(chunk)
                    for start in range(0, len(chunk), UNDO_CHECKPOINT_FILES):
                        self.check_cancelled()
                        group = chunk[start:start + UNDO_CHECKPOINT_FILES]
                        pending: list[_PendingOp] = []
                        for idx, item in group:
                            self.check_cancelled()
                            try:
                                result = self._prepare(idx, item, prepared.get(idx))
                            except CancelledError:
                                raise
                            except Exception as exc:              # un fichier ne fait pas tomber le lot
                                self.error_count += 1
                                message = f"Erreur inattendue ({type(exc).__name__}) : {str(exc)[:120]}"
                                self.emit_log("ERR", f"{item.path.name} : {message}")
                                result = (eng.STATE_ERROR, message)
                            if isinstance(result, _PendingOp):
                                pending.append(result)
                            else:
                                state, message = result
                                states[idx] = (state, message)
                                done += 1
                                self.emit_progress(done, total, item.path.name)
                        for op in pending:
                            self.check_cancelled()
                            try:
                                state, message = self._execute(op, records, lock_roots)
                            except CancelledError:
                                raise
                            except _UndoUnavailable:
                                # Plus d'écriture sans retour arrière possible : rien de plus n'est écrit.
                                self.emit_log("ERR", "Instantané d'annulation non enregistrable : "
                                                     "arrêt du lot avant d'autres écritures.")
                                aborted = True
                                break
                            except Exception as exc:          # l'instantané reste enregistré en finally
                                self.error_count += 1
                                message = f"Erreur inattendue ({type(exc).__name__}) : {str(exc)[:120]}"
                                self.emit_log("ERR", f"{op.item.path.name} : {message}")
                                state = eng.STATE_ERROR
                            states[op.idx] = (state, message)
                            done += 1
                            self.emit_progress(done, total, op.item.path.name)
                        if aborted:
                            break
                    if aborted:
                        break
        finally:
            self.emit_status(self.tr("Enregistrement de l'annulation…"))
            key = self._save_undo(records, lock_roots)
            self.set_summary(QT_TRANSLATE_NOOP(
                "ApplyWorker", "{ok} fichier(s) mis à jour, {errors} erreur(s)"),
                ok=self.ok_count, errors=self.error_count)
            self.result = {"states": dict(states), "key": key}
        self.emit_log("OK" if not self.error_count else "WARN", self.summary)
        self.check_cancelled()
        return self.result

    def _lock_roots(self, todo: Sequence[tuple[int, eng.TakeoutItem]]) -> list[Path]:
        """Dossiers verrouillés : les racines analysées, sinon les dossiers parents des fichiers."""
        if self._roots:
            return _unique_paths(self._roots)
        return _common_roots([item.path for _i, item in todo])

    @staticmethod
    def _chunks(todo: Sequence[tuple[int, eng.TakeoutItem]]) -> Iterator[list[tuple[int, eng.TakeoutItem]]]:
        """Lots de `READ_BATCH` fichiers, plafonnés en octets pour les grosses vidéos."""
        chunk: list[tuple[int, eng.TakeoutItem]] = []
        size = 0
        for pair in todo:
            try:
                length = pair[1].path.stat().st_size
            except OSError:
                length = 0
            if chunk and (len(chunk) >= READ_BATCH or size + length > READ_BATCH_BYTES):
                yield chunk
                chunk, size = [], 0
            chunk.append(pair)
            size += length
        if chunk:
            yield chunk

    def _read_chunk(self, chunk: Sequence[tuple[int, eng.TakeoutItem]]) -> dict[int, _ReadState | None]:
        """Lit les tags d'un lot en un seul appel ; l'état de chaque fichier est relevé AVANT la lecture."""
        prepared: dict[int, _ReadState | None] = {}
        to_read: list[tuple[int, Path, _ReadState]] = []
        for idx, item in chunk:
            path = item.path
            try:
                st = path.lstat()
            except OSError:
                prepared[idx] = None                 # `_prepare` produira le message exact
                continue
            problem = tags.path_problem(path)
            if problem:
                prepared[idx] = _ReadState([], 0.0, 0.0, problem=problem)
                continue
            if not stat.S_ISREG(st.st_mode):
                prepared[idx] = _ReadState([], 0.0, 0.0,
                                           problem="Lien symbolique ou fichier spécial refusé : aucune écriture.")
                continue
            state = _ReadState([], st.st_mtime, st.st_atime, pre=tags.fingerprint_from_stat(st))
            if tags.write_refusal(path) is not None or not (st.st_mode & 0o222):
                prepared[idx] = state                # ni tags à lire, ni écriture possible
            else:
                to_read.append((idx, path, state))
        if not to_read:
            return prepared
        try:
            records = self.read_records([path for _i, path, _s in to_read], numeric=True)
        except CancelledError:
            raise
        except Exception as exc:
            self.emit_log("WARN", f"Lecture groupée impossible : {exc}")
            records = None
        if records is None:
            if len(to_read) == 1:
                return prepared
            self.emit_log("WARN", "Lecture groupée impossible : lecture fichier par fichier.")
            records = [self._read_one_record(path) for _i, path, _s in to_read]
        for (idx, path, state), rec in zip(to_read, records, strict=False):
            if not rec:
                prepared[idx] = None
            else:
                problem = _record_problem(path, rec)
                if problem:
                    state.problem = problem
                    prepared[idx] = state
                else:
                    state.entries = tags.parse_entries(rec)
                    prepared[idx] = state
        return prepared

    def _read_one_record(self, path: Path) -> dict | None:
        try:
            records = self.read_records([path], numeric=True)
        except CancelledError:
            raise
        except Exception:
            return None
        return records[0] if records else None

    def _prepare(self, idx: int, item: eng.TakeoutItem,
                 state: _ReadState | None) -> _PendingOp | tuple[str, str]:
        path, sc = item.path, item.sidecar
        if sc is None:                              # invariant rompu : erreur explicite, jamais d'AttributeError
            self.error_count += 1
            self.emit_log("ERR", f"{path.name} : données Takeout introuvables.")
            return eng.STATE_ERROR, "Données Takeout introuvables."
        try:
            st = path.lstat()
        except OSError:
            self.error_count += 1
            self.emit_log("ERR", f"{path.name} : fichier introuvable.")
            return eng.STATE_ERROR, "Fichier introuvable."
        if not stat.S_ISREG(st.st_mode):
            self.error_count += 1
            self.emit_log("ERR", f"{path.name} : lien symbolique ou fichier spécial refusé.")
            return eng.STATE_ERROR, "Lien symbolique ou fichier spécial refusé : aucune écriture."
        # Aucun bit d'écriture : le fichier est protégé, mais ExifTool le réécrirait (mode conservé).
        if not (st.st_mode & 0o222):
            self.error_count += 1
            self.emit_log("ERR", f"{path.name} : fichier en lecture seule, aucune écriture.")
            return eng.STATE_ERROR, "Fichier en lecture seule : aucune écriture."
        if state is None:
            self.error_count += 1
            self.emit_log("ERR", f"{path.name} : lecture préalable impossible, aucune écriture.")
            return eng.STATE_ERROR, "Lecture impossible."
        if state.problem:
            self.error_count += 1
            self.emit_log("ERR", f"{path.name} : {state.problem}")
            return eng.STATE_ERROR, state.problem
        if not tags.fingerprint_matches(state.pre, tags.fingerprint_from_stat(st)):
            # Le fichier a changé depuis la lecture groupée : relire avant de décider quoi écrire.
            rec = self._read_one_record(path)
            if not rec:
                self.error_count += 1
                self.emit_log("ERR", f"{path.name} : modifié pendant le traitement, relecture impossible.")
                return eng.STATE_ERROR, "Fichier modifié pendant le traitement : relecture impossible."
            problem = _record_problem(path, rec)
            if problem:
                self.error_count += 1
                self.emit_log("ERR", f"{path.name} : {problem}")
                return eng.STATE_ERROR, problem
            self.emit_log("WARN", f"{path.name} : modifié entre la lecture et l'écriture, relu.")
            state = _ReadState(tags.parse_entries(rec), st.st_mtime, st.st_atime,
                               pre=tags.fingerprint_from_stat(st))
        return self._make_op(idx, item, state)

    def _make_op(self, idx: int, item: eng.TakeoutItem,
                 state: _ReadState) -> _PendingOp | tuple[str, str]:
        path, sc = item.path, item.sidecar
        if sc is None:                              # pragma: no cover - déjà vérifié dans `_prepare`
            return eng.STATE_ERROR, "Données Takeout introuvables."
        try:
            plan = eng.build_plan(path, sc, state.entries, self._options)
            resolved = tags.resolve_changes(path, plan.changes, entries=state.entries)
            args = tags.change_args(resolved)
        except ValueError as exc:
            self.error_count += 1
            self.emit_log("ERR", f"{path.name} : {exc}")
            return eng.STATE_ERROR, str(exc)
        if plan.is_empty:
            return eng.STATE_UNCHANGED, " ".join(plan.notes)
        if args:
            problem = eng.write_space_problem(path)
            if problem:
                self.error_count += 1
                self.emit_log("ERR", f"{path.name} : {problem}")
                return eng.STATE_ERROR, problem
            snapshot_entries = self.snapshot_entries_for(path, state.entries, resolved)
            before, unrestorable = tags.snapshot_before(snapshot_entries, resolved)
            force_backup = tags.deletes_structured_xmp(snapshot_entries, resolved)
        else:
            before, unrestorable, force_backup = {}, [], False
        record = tags.snapshot_record(path, state.mtime, before, unrestorable,
                                       atime=state.atime, pre=state.pre)
        return _PendingOp(idx, item, state, plan, args, before, unrestorable, record, force_backup)

    def _execute(self, op: _PendingOp, records: list[dict],
                 lock_roots: Sequence[Path]) -> tuple[str, str]:
        item = op.item
        path = item.path
        try:
            st = path.lstat()
        except OSError:
            self.error_count += 1
            self.emit_log("ERR", f"{path.name} : fichier introuvable.")
            return eng.STATE_ERROR, "Fichier introuvable."
        if not stat.S_ISREG(st.st_mode):
            self.error_count += 1
            self.emit_log("ERR", f"{path.name} : lien symbolique ou fichier spécial refusé.")
            return eng.STATE_ERROR, "Lien symbolique ou fichier spécial refusé : aucune écriture."
        if not (st.st_mode & 0o222):
            self.error_count += 1
            self.emit_log("ERR", f"{path.name} : fichier en lecture seule, aucune écriture.")
            return eng.STATE_ERROR, "Fichier en lecture seule : aucune écriture."
        if not tags.fingerprint_matches(op.state.pre, tags.fingerprint_from_stat(st)):
            # Dérive détectée juste avant l'écriture : relire et refaire le plan avant d'enregistrer
            # l'instantané corrigé (une seule partie bornée, pas tout l'historique).
            rec = self._read_one_record(path)
            if not rec:
                self.error_count += 1
                self.emit_log("ERR", f"{path.name} : modifié pendant le traitement, relecture impossible.")
                return eng.STATE_ERROR, "Fichier modifié pendant le traitement : relecture impossible."
            problem = _record_problem(path, rec)
            if problem:
                self.error_count += 1
                self.emit_log("ERR", f"{path.name} : {problem}")
                return eng.STATE_ERROR, problem
            self.emit_log("WARN", f"{path.name} : modifié entre la lecture et l'écriture, relu.")
            new_state = _ReadState(tags.parse_entries(rec), st.st_mtime, st.st_atime,
                                   pre=tags.fingerprint_from_stat(st))
            rebuilt = self._make_op(op.idx, item, new_state)
            if not isinstance(rebuilt, _PendingOp):
                return rebuilt
            op = rebuilt
        op.record["index"] = op.idx
        # Le lot principal (une fois) et la partie de CE fichier sont enregistrés AVANT toute
        # mutation : l'annulation est incrémentale (coût borné par fichier, jamais quadratique).
        _, ok = self._ensure_undo_main(lock_roots)
        if not ok:
            raise _UndoUnavailable()
        op.record["uncertain"] = True                # écriture interrompue : l'annulation restera possible
        if not self._save_undo_part(op.record):
            raise _UndoUnavailable()
        records.append(op.record)
        if op.args:
            try:
                ok, msg = self.write_tags(path, op.args, backup=self._options.backup or op.force_backup)
            except CancelledError:
                after = tags.file_fingerprint(path)
                if after is not None and not tags.fingerprint_matches(op.state.pre, after):
                    op.record["post"] = after
                self._save_undo_part(op.record)
                raise
            if not ok:
                # Échec signalé, mais le fichier a pu être partiellement modifié : ne perdre
                # l'annulation que si l'empreinte prouve que le fichier est resté intact.
                after = tags.file_fingerprint(path)
                if after is not None and tags.fingerprint_matches(op.state.pre, after):
                    records.pop()
                    self._drop_undo_part(op.record)
                elif after is not None:
                    op.record["post"] = after
                    self._save_undo_part(op.record)
                self.error_count += 1
                self.emit_log("ERR", f"{path.name} : {msg}")
                return eng.STATE_ERROR, msg
            if msg:
                self.emit_log("WARN", f"{path.name} : {msg}")
        if op.plan.mtime is not None:
            try:
                ts = op.plan.mtime.timestamp()
                try:
                    current = path.stat().st_mtime
                except OSError:
                    current = None
                if current is None or abs(current - ts) > 1e-6:
                    os.utime(path, (ts, ts))
            except (OSError, OverflowError, ValueError) as exc:
                self.emit_log("WARN", f"{path.name} : date de modification non alignée ({exc}).")
        post = tags.file_fingerprint(path)
        if post is None:
            self.emit_log("WARN", f"{path.name} : empreinte après écriture indisponible.")
        else:
            op.record["post"] = post
        op.record.pop("uncertain", None)
        self._save_undo_part(op.record)
        self.ok_count += 1
        note = " ".join(op.plan.notes)
        self.emit_log("OK", f"{path.name} : {len(op.args)} modification(s) écrite(s)" + (f" ({note})" if note else "."))
        return (eng.STATE_DONE if op.args else eng.STATE_MTIME_ONLY), note

    def _ensure_undo_main(self, roots: Sequence[Path] | None) -> tuple[str | None, bool]:
        """Crée une seule fois le document principal incomplet du lot ; (clé, succès)."""
        if self._undo_key is not None:
            return self._undo_key, True
        key = tags.new_undo_key()
        try:
            get_storage().save(eng.UNDO_COLLECTION, key,
                               tags.undo_record([], [], roots=roots, complete=False))
        except Exception as exc:
            self.emit_log("WARN", f"Sauvegarde d'annulation impossible : {exc}")
            return None, False
        self._undo_key = key
        self._undo_saved = True
        return key, True

    def _save_undo_part(self, record: dict) -> bool:
        """Enregistre la partie d'annulation d'un seul fichier (taille constante)."""
        key = self._undo_key
        if key is None:
            return False
        index = record.get("index")
        if not isinstance(index, int):
            return False
        try:
            get_storage().save(tags.undo_parts_collection(eng.UNDO_COLLECTION),
                               tags.undo_part_key(key, index), {"file": record})
        except Exception as exc:
            self.emit_log("WARN", f"Sauvegarde d'annulation impossible : {exc}")
            return False
        self._undo_saved = True
        return True

    def _drop_undo_part(self, record: dict) -> None:
        key = self._undo_key
        index = record.get("index")
        if key is None or not isinstance(index, int):
            return
        try:
            get_storage().delete(tags.undo_parts_collection(eng.UNDO_COLLECTION),
                                 tags.undo_part_key(key, index))
        except Exception as exc:
            self.emit_log("WARN", f"Nettoyage partiel de l'annulation impossible : {exc}")

    def _save_undo(self, records: list[dict], roots: Sequence[Path] | None = None) -> str | None:
        key = self._undo_key
        if key is None:
            if not records:
                return None
            key, ok = self._ensure_undo_main(roots)
            if not ok or key is None:
                return None
        if not records:
            # Aucun fichier finalement écrit : retirer le document vide et ses parties.
            try:
                tags.delete_undo_batch(get_storage(), eng.UNDO_COLLECTION, key)
            except Exception as exc:
                self.emit_log("WARN", f"Nettoyage de l'annulation vide impossible : {exc}")
            self._undo_key = None
            return None
        ok = False
        try:
            get_storage().save(eng.UNDO_COLLECTION, key,
                               tags.undo_record(records, [], roots=roots, complete=True))
            ok = True
            self._undo_saved = True
        except Exception as exc:
            # Le document incomplet et les parties restent exploitables (load_undo_record les fusionne).
            self.emit_log("WARN", f"Sauvegarde d'annulation impossible : {exc}")
        if ok:
            try:
                _delete_parts(get_storage(), eng.UNDO_COLLECTION, key)
            except Exception as exc:
                self.emit_log("WARN", f"Nettoyage des parties d'annulation impossible : {exc}")
            try:
                storage = get_storage()
                for old in tags.keys_to_prune(tags.list_undo_keys(storage, eng.UNDO_COLLECTION)):
                    if old != key:
                        try:
                            tags.delete_undo_batch(storage, eng.UNDO_COLLECTION, old)
                        except Exception as exc:
                            self.emit_log("WARN", f"Nettoyage de l'ancienne annulation {old} impossible : {exc}")
            except Exception as exc:
                self.emit_log("WARN", f"Nettoyage des annulations impossible : {exc}")
        return key if ok or self._undo_saved else None


class TakeoutUndoWorker(UndoWorker):
    """Rétablit l'état d'avant la dernière application de Takeout, sous verrou du dossier."""

    def __init__(self, exiftool: Path, key: str, parent: QObject | None = None) -> None:
        super().__init__(exiftool, key, parent, collection=eng.UNDO_COLLECTION,
                         lock_folders=False)

    @staticmethod
    def _lock_roots(rec: dict) -> list[Path]:
        roots = rec.get("roots")
        if isinstance(roots, list):
            paths = [Path(raw) for raw in roots if isinstance(raw, str) and raw]
            if paths:
                return _unique_paths(paths)
        # Ancien enregistrement sans racines : verrouillage des dossiers parents.
        paths = [Path(item["path"]) for item in rec.get("files", [])
                 if isinstance(item, dict) and isinstance(item.get("path"), str) and item["path"]]
        return _common_roots(paths)

    def do_work(self) -> dict:
        storage = get_storage()
        try:
            rec = tags.load_undo_record(storage, eng.UNDO_COLLECTION, self._key)
        except Exception:                                         # le stockage tranchera dans UndoWorker
            rec = None
        roots = self._lock_roots(rec) if isinstance(rec, dict) else []
        try:
            with ExitStack() as locks:
                for root in roots:
                    locks.enter_context(folder_lock(root))
                return super().do_work()
        except FolderLockError as exc:
            # Même refus propre que UndoWorker (tags) : rien n'est restauré, la sauvegarde reste
            # intacte et le dossier verrouillé par l'autre instance n'est pas modifié.
            raw_files = rec.get("files") if isinstance(rec, dict) else None
            raw_files = raw_files if isinstance(raw_files, list) else []
            files = [item for item in raw_files if isinstance(item, dict)]
            invalid = len(raw_files) - len(files)
            paths = [str(item.get("path", "")) for item in files]
            failed = invalid + len(files)
            self.emit_log("ERR", f"{exc} Aucune restauration effectuée.")
            self.ok_count, self.error_count = 0, failed
            self.set_summary(QT_TRANSLATE_NOOP(
                "UndoWorker", "{ok} fichier(s) restauré(s), {errors} erreur(s)"),
                ok=0, errors=failed)
            self.result = {"restored": [], "failed": failed,
                           "failed_paths": paths, "remaining": len(files)}
            self.emit_log("WARN", self.summary)
            return self.result
