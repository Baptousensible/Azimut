"""Workers d'Azimut Takeout : analyse des dossiers, application des dates et positions."""
from __future__ import annotations

import os
import stat
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Sequence

from PySide6.QtCore import QObject, QT_TRANSLATE_NOOP

from azimut.core.fsutil import folder_lock
from azimut.core.storage import get_storage
from azimut.core.workers import BaseWorker, CancelledError
from azimut.modules.tags import engine as tags
from azimut.modules.tags.workers import UndoWorker, _ExifToolWorker
from azimut.modules.takeout import engine as eng

READ_BATCH = 50                       # fichiers lus en un seul appel ExifTool
READ_BATCH_BYTES = 256 * 1024 * 1024  # plafond par lecture groupée (grosses vidéos)
UNDO_CHECKPOINT_FILES = 25            # taille d'un groupe : instantané enregistré AVANT ses écritures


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
    """Ancêtre commun par volume (au mieux) : verrouillage des anciens lots sans racines."""
    by_anchor: dict[str, list[str]] = {}
    for path in paths:
        by_anchor.setdefault(path.anchor, []).append(str(path.parent))
    roots: list[Path] = []
    for parts in by_anchor.values():
        try:
            roots.append(Path(os.path.commonpath(parts)))
        except ValueError:                              # volumes différents : verrou par dossier
            roots.extend(Path(p) for p in parts)
    return _unique_paths(roots)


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
            part = eng.analyze(folder, recursive=self._recursive, cancel=self.is_cancelled,
                               progress=self._on_progress)
            self.check_cancelled()
            total.items += part.items
            total.orphan_json += part.orphan_json
            self._base_done += len(part.items)
            self._base_total += len(part.items)
        if self._files:
            self.check_cancelled()
            missing = [f for f in self._files if not f.exists()]
            for path in missing:
                self.emit_log("WARN", f"Fichier introuvable : {path}")
            present = [f for f in self._files if f.exists()]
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


class ApplyWorker(_ExifToolWorker):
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

    def do_work(self) -> dict:
        todo = [(i, it) for i, it in enumerate(self._items) if it.state == eng.STATE_READY and it.sidecar]
        total = len(todo)
        states: dict[int, tuple[str, str]] = {}
        records: list[dict] = []
        key: str | None = None
        done = 0
        aborted = False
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
                        if pending:
                            planned = records + [op.record for op in pending]
                            key, ok = self._save_undo_step(planned, key, lock_roots)
                            if not ok:
                                # Plus d'écriture sans retour arrière possible : rien du groupe n'est écrit.
                                self.emit_log("ERR", "Instantané d'annulation non enregistrable : "
                                                     "arrêt du lot avant d'autres écritures.")
                                aborted = True
                                break
                            for pos, op in enumerate(pending):
                                self.check_cancelled()
                                try:
                                    state, message = self._execute(op, records, pending[pos:], key, lock_roots)
                                except CancelledError:
                                    raise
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
            key = self._save_undo(records, key, lock_roots)
            self.set_summary(QT_TRANSLATE_NOOP(
                "ApplyWorker", "{ok} fichier(s) mis à jour, {errors} erreur(s)"),
                ok=self.ok_count, errors=self.error_count)
            self.result = {"states": dict(states), "key": key}
        self.emit_log("OK" if not self.error_count else "WARN", self.summary)
        self.check_cancelled()
        return self.result

    def _lock_roots(self, todo: Sequence[tuple[int, eng.TakeoutItem]]) -> list[Path]:
        """Dossiers verrouillés : les racines analysées, sinon un ancêtre commun par volume."""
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
        for (idx, _path, state), rec in zip(to_read, records, strict=False):
            if not rec:
                prepared[idx] = None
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
            resolved = tags.resolve_changes(path, plan.changes)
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
            before, unrestorable = tags.snapshot_before(state.entries, resolved)
        else:
            before, unrestorable = {}, []
        record = tags.snapshot_record(path, state.mtime, before, unrestorable,
                                       atime=state.atime, pre=state.pre)
        return _PendingOp(idx, item, state, plan, args, before, unrestorable, record)

    def _execute(self, op: _PendingOp, records: list[dict], pending_tail: Sequence[_PendingOp],
                 key: str | None, lock_roots: Sequence[Path]) -> tuple[str, str]:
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
            # Dérive détectée juste avant l'écriture : relire et refaire le plan, puis réenregistrer
            # l'instantané d'annulation corrigé AVANT d'écrire.
            rec = self._read_one_record(path)
            if not rec:
                self.error_count += 1
                self.emit_log("ERR", f"{path.name} : modifié pendant le traitement, relecture impossible.")
                return eng.STATE_ERROR, "Fichier modifié pendant le traitement : relecture impossible."
            self.emit_log("WARN", f"{path.name} : modifié entre la lecture et l'écriture, relu.")
            new_state = _ReadState(tags.parse_entries(rec), st.st_mtime, st.st_atime,
                                   pre=tags.fingerprint_from_stat(st))
            rebuilt = self._make_op(op.idx, item, new_state)
            if not isinstance(rebuilt, _PendingOp):
                return rebuilt
            op = rebuilt
            planned = records + [op.record] + [p.record for p in pending_tail[1:]]
            key, ok = self._save_undo_step(planned, key, lock_roots)
            if not ok:
                self.error_count += 1
                self.emit_log("ERR", f"{path.name} : instantané d'annulation non enregistrable, aucune écriture.")
                return eng.STATE_ERROR, "Instantané d'annulation non enregistrable : aucune écriture."
        # L'entrée d'annulation est enregistrée AVANT toute mutation : une annulation ou un arrêt
        # pendant l'écriture garde un retour possible.
        records.append(op.record)
        if op.args:
            op.record["uncertain"] = True            # écriture interrompue : l'annulation restera possible
            ok, msg = self.write_tags(path, op.args, backup=self._options.backup)
            if not ok:
                records.pop()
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
        self.ok_count += 1
        note = " ".join(op.plan.notes)
        self.emit_log("OK", f"{path.name} : {len(op.args)} modification(s) écrite(s)" + (f" ({note})" if note else "."))
        return (eng.STATE_DONE if op.args else eng.STATE_MTIME_ONLY), note

    def _save_undo_step(self, records: list[dict], key: str | None,
                        roots: Sequence[Path] | None = None) -> tuple[str | None, bool]:
        """Écrit l'instantané courant ; renvoie (clé, succès)."""
        if not records:
            return key, True
        key = key or tags.new_undo_key()
        try:
            get_storage().save(eng.UNDO_COLLECTION, key, tags.undo_record(records, [], roots=roots))
        except Exception as exc:                                  # le stockage ne doit pas faire échouer le lot
            self.emit_log("WARN", f"Sauvegarde d'annulation impossible : {exc}")
            return key, False
        self._undo_saved = True
        return key, True

    def _save_undo(self, records: list[dict], key: str | None = None,
                   roots: Sequence[Path] | None = None) -> str | None:
        if not records:
            if key is not None and self._undo_saved:
                # L'instantané pré-groupe contenait des fichiers finalement non écrits : on le retire.
                try:
                    get_storage().delete(eng.UNDO_COLLECTION, key)
                except Exception as exc:
                    self.emit_log("WARN", f"Nettoyage de l'annulation vide impossible : {exc}")
            return None
        key, ok = self._save_undo_step(records, key, roots)
        if ok and records:
            try:
                storage = get_storage()
                for old in tags.keys_to_prune(storage.list_keys(eng.UNDO_COLLECTION)):
                    if old != key:
                        storage.delete(eng.UNDO_COLLECTION, old)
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
        # Ancien enregistrement sans racines : ancêtre commun par volume (au mieux).
        paths = [Path(item["path"]) for item in rec.get("files", [])
                 if isinstance(item, dict) and isinstance(item.get("path"), str) and item["path"]]
        return _common_roots(paths)

    def do_work(self) -> dict:
        try:
            storage = get_storage()
            rec = eng.load_undo_record(storage, eng.UNDO_COLLECTION, self._key)
            roots = self._lock_roots(rec) if isinstance(rec, dict) else []
        except Exception:                                         # le stockage tranchera dans UndoWorker
            roots = []
        with ExitStack() as locks:
            for root in roots:
                locks.enter_context(folder_lock(root))
            return super().do_work()
