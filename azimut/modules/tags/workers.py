"""Workers d'Azimut Tags : lecture, écriture et annulation (ExifTool via session persistante)."""
from __future__ import annotations

import os
import queue
import shutil
import stat
import subprocess
import sys
import threading
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Callable, Sequence
from uuid import uuid4

from PySide6.QtCore import QCoreApplication, QT_TRANSLATE_NOOP

from azimut.core import proctree
from azimut.core.fsutil import FolderLockError, folder_lock, iter_files
from azimut.core.logs import get_logger
from azimut.core.storage import get_storage
from azimut.core.workers import BaseWorker, CancelledError, ProcessResult
from azimut.modules.tags import engine as eng

_log = get_logger("tags.workers")
_UNDO_DISK_MARGIN = 16 * 1024 * 1024
_MAX_SESSION_OUTPUT = 64 * 1024 * 1024
_MAX_SESSION_LINE = 8 * 1024 * 1024
_MAX_SESSION_STDERR_LINE = 64 * 1024
_SESSION_QUEUE_MAX = 256
_SESSION_LINE_OVERFLOW = object()
_MAX_SESSION_STDERR_LINES = 200
_READY = "{ready}"
_ERR_READY = "{err-ready}"
_ECHO_READY_GRACE = 0.5
_READ_INACTIVITY_TIMEOUT = 120.0
_WRITE_BASE_TIMEOUT = 120.0
_WRITE_MIN_BYTES_PER_SECOND = 1024 * 1024      # délai minimal accordé même sur un support lent


def write_timeout_for_size(size: int) -> float:
    """Délai d'écriture ExifTool : 120 s + le temps de recopier un fichier au débit minimal."""
    return _WRITE_BASE_TIMEOUT + max(0, int(size)) / _WRITE_MIN_BYTES_PER_SECOND


def _cleanup_exiftool_temp(path: Path) -> None:
    """Retire le temporaire ExifTool propre au fichier après un arrêt forcé."""
    for candidate in (Path(f"{path}_exiftool_tmp"), path.with_name(f".{path.name}_exiftool_tmp")):
        try:
            if candidate.is_symlink() or candidate.is_file():
                candidate.unlink()
        except OSError as exc:
            _log.debug("Temporaire ExifTool non supprimé (%s) : %s", candidate, exc)


def _unlink_backup_link(path: Path | None) -> None:
    """Retire un lien « _original » créé pour un fichier mal étiqueté, sans lever."""
    if path is None:
        return
    try:
        path.unlink()
    except OSError as exc:
        _log.debug("Lien « _original » non supprimé (%s) : %s", path, exc)


class _ExifToolSession:
    """Processus ExifTool persistant (``-stay_open``) : un seul démarrage pour tout le lot.

    Chaque commande est envoyée sur stdin et se termine par ``-execute`` ; ExifTool répond
    ``{ready}`` quand elle est finie. stdout et stderr sont lus séparément pour que les
    avertissements ne corrompent pas le JSON ; chaque erreur reste associée à sa commande.
    Toute panne du processus le rend inutilisable ; l'appelant reçoit un échec propre, sans
    exception qui ferait tomber le worker.
    """

    def __init__(self, owner: "_ExifToolWorker") -> None:
        self._owner = owner
        self._proc: subprocess.Popen | None = None
        self._out_lines: queue.Queue = queue.Queue(maxsize=_SESSION_QUEUE_MAX)
        self._err_lines: queue.Queue = queue.Queue(maxsize=_SESSION_QUEUE_MAX)
        self._readers: list[threading.Thread] = []
        self._stop = threading.Event()
        self._activity_lock = threading.Lock()
        self._activity_seq = 0
        self._activity = threading.Event()
        self._echo_err = True

    def _start(self) -> tuple[bool, str]:
        if self._proc is not None and self._proc.poll() is None:
            return True, ""
        self.close()
        kwargs: dict = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        else:
            kwargs["start_new_session"] = True
        try:
            proc = subprocess.Popen(
                [str(self._owner._exiftool), "-stay_open", "True", "-@", "-"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                bufsize=0, **kwargs)
        except OSError as exc:
            return False, f"Impossible de lancer « {self._owner._exiftool.name} » : {exc}"
        proctree.remember_group(proc)
        self._proc = proc
        self._out_lines = queue.Queue(maxsize=_SESSION_QUEUE_MAX)
        self._err_lines = queue.Queue(maxsize=_SESSION_QUEUE_MAX)
        self._stop = threading.Event()
        with self._activity_lock:
            self._activity_seq = 0
        self._activity = threading.Event()
        self._echo_err = True
        self._owner.track_process(proc)
        self._readers = []
        for stream, lines, name, line_max, marker in (
                (proc.stdout, self._out_lines, "azimut-exiftool-out", _MAX_SESSION_LINE, _READY),
                (proc.stderr, self._err_lines, "azimut-exiftool-err", _MAX_SESSION_STDERR_LINE, None)):
            reader = threading.Thread(target=self._pump, args=(stream, lines), name=name, daemon=True,
                                      kwargs={"stop": self._stop, "max_line": line_max,
                                              "truncate": line_max == _MAX_SESSION_STDERR_LINE,
                                              "marker": marker, "max_output": _MAX_SESSION_OUTPUT,
                                              "activity": self._note_activity})
            reader.start()
            self._readers.append(reader)
        return True, ""

    def _note_activity(self) -> None:
        with self._activity_lock:
            self._activity_seq += 1
        self._activity.set()

    @staticmethod
    def _put(q: queue.Queue, item, stop: threading.Event) -> bool:
        while not stop.is_set():
            try:
                q.put(item, timeout=0.1)
                return True
            except queue.Full:
                continue
        return False

    @staticmethod
    def _find_marker(buf: bytearray | bytes, marker: bytes) -> tuple[int, int] | None:
        """Position d'une ligne de sentinelle entière (``\n`` ou ``\r\n``) dans ``buf``."""
        start = 0
        length = len(buf)
        mlen = len(marker)
        while True:
            idx = buf.find(marker, start)
            if idx < 0:
                return None
            if idx > 0 and buf[idx - 1] != 10:
                start = idx + 1
                continue
            end = idx + mlen
            if end >= length:
                return None
            if buf[end] == 10:
                return idx, end + 1
            if buf[end] == 13:
                if end + 1 >= length:
                    return None
                if buf[end + 1] == 10:
                    return idx, end + 2
            start = idx + 1

    @staticmethod
    def _pump_block(stream, lines: queue.Queue, *, stop: threading.Event, marker: str,
                    max_output: int, activity: Callable[[], None] | None = None) -> None:
        """Lit stdout en gros blocs : un seul élément mis en file par commande."""
        marker_bytes = marker.encode("utf-8")
        buf = bytearray()
        read_fn = getattr(stream, "read1", None) or getattr(stream, "read", None)
        try:
            def consume(chunk: bytes) -> bool:
                buf.extend(chunk)
                while True:
                    found = _ExifToolSession._find_marker(buf, marker_bytes)
                    if found is None:
                        break
                    index, end = found
                    block = bytes(buf[:index])
                    del buf[:end]
                    if block.endswith(b"\r\n"):
                        block = block[:-2]
                    elif block.endswith(b"\n"):
                        block = block[:-1]
                    if len(block) > max_output:
                        _ExifToolSession._put(lines, _SESSION_LINE_OVERFLOW, stop)
                        return False
                    text = block.decode("utf-8", errors="replace")
                    if not _ExifToolSession._put(lines, text, stop):
                        return False
                if len(buf) > max_output + len(marker_bytes) + 2:
                    _ExifToolSession._put(lines, _SESSION_LINE_OVERFLOW, stop)
                    return False
                return True

            if read_fn is None:
                for raw in iter(stream.readline, b""):
                    if stop.is_set():
                        return
                    if activity is not None:
                        activity()
                    if not consume(raw):
                        return
            else:
                while not stop.is_set():
                    chunk = read_fn(65536)
                    if not chunk:
                        break
                    if activity is not None:
                        activity()
                    if not consume(chunk):
                        return
            # EOF sans sentinelle : ne rien livrer (None signalera l'arrêt à execute).
        except (OSError, ValueError) as exc:
            _log.debug("Lecture d'ExifTool interrompue : %s", exc)
        finally:
            if not stop.is_set():
                _ExifToolSession._put(lines, None, stop)
            try:
                stream.close()
            except (OSError, ValueError) as exc:
                _log.debug("Fermeture du flux ExifTool impossible : %s", exc)

    @staticmethod
    def _pump(stream, lines: queue.Queue, *, stop: threading.Event | None = None,
              max_line: int = _MAX_SESSION_LINE, truncate: bool = False,
              marker: str | None = None, max_output: int = _MAX_SESSION_OUTPUT,
              activity: Callable[[], None] | None = None) -> None:
        """Lit un flux ExifTool par blocs, avec borne de ligne et file bornée (REV-R2).

        Sans ``marker``, découpe en lignes (stderr ou test). Avec ``marker``, accumule stdout et
        ne place qu'un bloc par commande. ``truncate`` (stderr) : une ligne trop longue est coupée.
        """
        stop = stop or threading.Event()
        if marker is not None:
            _ExifToolSession._pump_block(stream, lines, stop=stop, marker=marker,
                                         max_output=max_output, activity=activity)
            return
        read_fn = getattr(stream, "read1", None) or getattr(stream, "read", None)
        try:
            if read_fn is None:
                for raw in iter(stream.readline, b""):
                    if stop.is_set():
                        return
                    if activity is not None:
                        activity()
                    if len(raw) > max_line + 2:
                        if not truncate:
                            _ExifToolSession._put(lines, _SESSION_LINE_OVERFLOW, stop)
                            return
                        raw = raw[:max_line]
                    text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                    if not _ExifToolSession._put(lines, text, stop):
                        return
            else:
                buf = bytearray()
                while not stop.is_set():
                    chunk = read_fn(65536)
                    if not chunk:
                        break
                    if activity is not None:
                        activity()
                    buf += chunk
                    start = 0
                    while True:
                        nl = buf.find(b"\n", start)
                        if nl < 0:
                            break
                        raw = bytes(buf[start:nl])
                        start = nl + 1
                        text = raw.decode("utf-8", errors="replace").rstrip("\r")
                        if len(raw) > max_line:
                            if not truncate:
                                _ExifToolSession._put(lines, _SESSION_LINE_OVERFLOW, stop)
                                return
                            text = text[:max_line]
                        if not _ExifToolSession._put(lines, text, stop):
                            return
                    if start:
                        del buf[:start]
                    if len(buf) > max_line:
                        if not truncate:
                            _ExifToolSession._put(lines, _SESSION_LINE_OVERFLOW, stop)
                            return
                        # stderr : ligne géante tronquée, le reste est jeté jusqu'à la suivante
                        _ExifToolSession._put(
                            lines, bytes(buf[:max_line]).decode("utf-8", errors="replace"), stop)
                        buf.clear()
                if buf and not stop.is_set():
                    raw = bytes(buf)
                    if len(raw) > max_line:
                        if not truncate:
                            _ExifToolSession._put(lines, _SESSION_LINE_OVERFLOW, stop)
                        else:
                            _ExifToolSession._put(
                                lines, raw[:max_line].decode("utf-8", errors="replace"), stop)
                    else:
                        _ExifToolSession._put(
                            lines, raw.decode("utf-8", errors="replace").rstrip("\r"), stop)
        except (OSError, ValueError) as exc:
            _log.debug("Lecture d'ExifTool interrompue : %s", exc)
        finally:
            if not stop.is_set():
                _ExifToolSession._put(lines, None, stop)
            try:
                stream.close()
            except (OSError, ValueError) as exc:
                _log.debug("Fermeture du flux ExifTool impossible : %s", exc)

    @staticmethod
    def _drain(q: queue.Queue) -> list[str]:
        out: list[str] = []
        while True:
            try:
                line = q.get_nowait()
            except queue.Empty:
                return out
            if line is None or line is _SESSION_LINE_OVERFLOW:
                continue
            out.append(line)

    def execute(self, lines: list[str], timeout: float = 120.0) -> ProcessResult:
        """Envoie une commande et renvoie un ``ProcessResult``.

        Si l'annulation arrive après la fin réelle de la commande (marqueur ``{ready}`` déjà reçu),
        le résultat est renvoyé : le fichier a été écrit et doit être compté. Sinon l'annulation
        arrête le processus et lève ``CancelledError``.
        """
        started, reason = self._start()
        if not started:
            return ProcessResult(-1, "", reason)
        proc = self._proc
        if proc is None or proc.stdin is None:                 # pragma: no cover - invariant
            return ProcessResult(-1, "", "ExifTool indisponible.")
        # Ajoutés après validation des arguments par l'appelant : la sentinelle n'est pas un chemin.
        payload = "\n".join([*lines, "-echo4", _ERR_READY, "-execute"]) + "\n"
        self._drain(self._out_lines)              # éléments résiduels d'une commande précédente
        self._drain(self._err_lines)
        try:
            proc.stdin.write(payload.encode("utf-8"))
            proc.stdin.flush()
        except (OSError, ValueError, UnicodeError) as exc:
            self.close(force=True)
            return ProcessResult(-1, "", f"ExifTool interrompu : {exc}")
        err_lines: list[str] = []
        err_ready = threading.Event()

        def handle_err(item) -> None:
            if item is None or item is _SESSION_LINE_OVERFLOW:
                return
            if item == _ERR_READY:
                err_ready.set()
                return
            err_lines.append(item)
            if len(err_lines) > _MAX_SESSION_STDERR_LINES:
                del err_lines[:len(err_lines) - _MAX_SESSION_STDERR_LINES]

        def collect_err() -> None:
            while True:
                try:
                    handle_err(self._err_lines.get_nowait())
                except queue.Empty:
                    return

        last_activity = time.monotonic()
        with self._activity_lock:
            activity_seq = self._activity_seq
        while True:
            if not self._err_lines.empty():       # vide stderr pendant l'attente : pas de blocage du tube
                collect_err()
            block: str | None
            try:
                block = self._out_lines.get_nowait()
            except queue.Empty:
                if self._owner.is_cancelled():
                    self.close(force=True)
                    self._owner.check_cancelled()
                now = time.monotonic()
                with self._activity_lock:
                    seq = self._activity_seq
                if seq != activity_seq:
                    activity_seq = seq
                    last_activity = now
                    self._activity.clear()
                remaining = timeout - (now - last_activity)
                if remaining <= 0:
                    self.close(force=True)
                    return ProcessResult(-1, "", "", timed_out=True)
                try:
                    block = self._out_lines.get(timeout=min(0.01, remaining))
                except queue.Empty:
                    continue
            if block is _SESSION_LINE_OVERFLOW:
                self.close(force=True)
                return ProcessResult(-1, "", "sortie ExifTool trop volumineuse.")
            if block is None:
                collect_err()
                self.close(force=True)
                reason = "ExifTool s'est arrêté avant la fin de la commande."
                return ProcessResult(-1, "", "\n".join([*err_lines, reason]))
            collect_err()
            if self._echo_err and not err_ready.is_set():
                err_deadline = time.monotonic() + _ECHO_READY_GRACE
                while not err_ready.is_set():
                    remaining = err_deadline - time.monotonic()
                    if remaining <= 0:                 # faux script legacy ignorant -echo4
                        self._echo_err = False
                        break
                    try:
                        handle_err(self._err_lines.get(timeout=min(0.01, remaining)))
                    except queue.Empty:
                        continue
                collect_err()
            return ProcessResult(0, block, "\n".join(err_lines))

    def close(self, *, force: bool = False) -> None:
        proc = self._proc
        if proc is None:
            return
        self._proc = None
        if proc.poll() is None and not force:
            try:
                if proc.stdin is not None:
                    proc.stdin.write(b"-stay_open\nFalse\n")
                    proc.stdin.flush()
                    proc.stdin.close()
            except (OSError, ValueError) as exc:
                _log.debug("Arrêt propre d'ExifTool impossible : %s", exc)
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                force = True
        if proc.poll() is None:
            self._owner.stop_process(proc)
        else:
            self._owner.untrack_process(proc)
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except (OSError, ValueError) as exc:
            _log.debug("Fermeture de stdin ExifTool impossible : %s", exc)
        self._stop.set()                # libère les lectures bloquées sur une file pleine
        readers, self._readers = self._readers, []
        for reader in readers:
            if reader.is_alive() and reader is not threading.current_thread():
                reader.join(timeout=0.5)


class ExifToolWorker(BaseWorker):
    """Socle commun public : exécution d'ExifTool dans une session persistante UTF-8.

    Les autres modules (Takeout) héritent de ce socle sans dépendre d'un nom privé.
    """

    def __init__(self, exiftool: Path, parent=None) -> None:
        super().__init__(parent)
        self._exiftool = Path(exiftool)
        self.ok_count = 0
        self.error_count = 0
        self.summary = ""
        self._session = _ExifToolSession(self)

    def _cleanup(self) -> None:
        self._session.close()

    def _exec(self, lines: list[str], timeout: float) -> ProcessResult:
        self.check_cancelled()
        try:
            eng.validate_session_lines(lines)
        except ValueError as exc:
            return ProcessResult(-1, "", str(exc))
        res = self._session.execute(lines, timeout)
        if self.is_cancelled() and res.returncode != 0 and not res.timed_out:
            self.check_cancelled()
        return res

    def read_records(self, paths: Sequence[Path], *, numeric: bool = False,
                     struct: bool = False) -> list[dict] | None:
        """Enregistrements alignés sur `paths`, ou None si la sortie est inexploitable."""
        # En mode -stay_open, -q supprime aussi le marqueur {ready} : on l'omet ici.
        options = [opt for opt in eng.read_args(numeric=numeric, struct=struct) if opt != "-q"]
        lines = [*options, *[str(p) for p in paths]]
        res = self._exec(lines, _READ_INACTIVITY_TIMEOUT)
        if res.timed_out:
            self.emit_log("WARN", "ExifTool : délai dépassé pendant la lecture.")
            return None
        if res.returncode != 0 and not res.stdout.strip():
            detail = res.stderr.strip()[-200:]
            self.emit_log("WARN", f"ExifTool : lecture impossible. {detail}".rstrip())
            return None
        records = eng.parse_json_output(res.stdout)
        if records is None:
            self.emit_log("WARN", f"ExifTool : sortie inexploitable. {res.stderr.strip()[-200:]}")
            return None
        return eng.match_records(paths, records)

    def snapshot_entries_for(self, path: Path, entries: list[eng.TagEntry],
                             changes: Sequence[eng.TagChange]) -> list[eng.TagEntry]:
        """Entrées d'instantané : lecture -struct si les changements peuvent toucher du XMP."""
        if not eng.changes_may_touch_xmp(changes):
            return entries
        if not any(e.group.lower().startswith("xmp") for e in entries):
            return entries
        try:
            records = self.read_records([path], numeric=True, struct=True)
        except TypeError:
            # Lecteur remplacé par un test ou un ancien adaptateur sans le paramètre `struct`.
            return entries
        if records and records[0]:
            return eng.parse_entries(records[0])
        return entries

    def write_tags(self, path: Path, tag_args: list[str], *, numeric: bool = False,
                   backup: bool = False, changes: Sequence[eng.TagChange] | None = None,
                   matroska_raw: str | None = None) -> tuple[bool, str]:
        if changes is not None:
            try:
                operation = eng.matroska_date_operation(path, changes)
            except ValueError as exc:
                return False, str(exc)
            if operation is not None:
                op, value = operation
                raw = None
                if op == "set" and isinstance(matroska_raw, str) and len(matroska_raw) == 16:
                    try:
                        raw = bytes.fromhex(matroska_raw)
                    except ValueError:
                        raw = None
                return eng.write_matroska_date(
                    path, value if op == "set" else None, backup=backup, raw_bytes=raw,
                    check=self.check_cancelled)
        ok, msg = self._write_once(path, tag_args, numeric=numeric, backup=backup)
        if ok or not eng.is_type_mismatch(msg):
            return ok, msg
        return self._write_mislabelled(path, tag_args, msg, numeric=numeric, backup=backup)

    def _write_once(self, path: Path, tag_args: list[str], *, numeric: bool, backup: bool) -> tuple[bool, str]:
        problem = eng.path_problem(path)
        if problem:
            return False, problem
        try:
            lines = eng.session_command_lines(path, tag_args, numeric=numeric, backup=backup)
        except ValueError as exc:
            return False, str(exc)
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        try:
            res = self._exec(lines, write_timeout_for_size(size))
        except CancelledError:
            _cleanup_exiftool_temp(path)
            raise
        if res.timed_out:
            _cleanup_exiftool_temp(path)
            return False, "délai dépassé"
        if res.returncode != 0:
            return False, (res.stderr.strip() or "écriture ExifTool impossible")
        return eng.parse_write_result(0, res.stdout, res.stderr,
                                      unchanged_ok=bool(getattr(self, "_unchanged_ok", False)))

    def _write_mislabelled(self, path: Path, tag_args: list[str], reason: str, *,
                           numeric: bool, backup: bool) -> tuple[bool, str]:
        """Écrit dans une copie portant la vraie extension, puis la remplace atomiquement.

        L'original reste intact jusqu'au remplacement : une erreur d'écriture ne l'altère pas.
        """
        real = eng.sniff_extension(path)
        if real is None or real not in eng.SUPPORTED_EXTENSIONS or real in eng.MATROSKA_EXTENSIONS:
            return False, f"{reason} — contenu non reconnu ou format non modifiable, extension à corriger."
        temp = path.with_name(f".azimut-tmp-{uuid4().hex}{real}")
        original_fp = eng.file_fingerprint(path)
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
            fd = os.open(temp, flags, 0o600)         # jamais plus permissif que nécessaire avant copystat
            with os.fdopen(fd, "wb") as dst, open(path, "rb") as src:
                shutil.copyfileobj(eng.checked_reader(src, self.check_cancelled), dst)
            shutil.copystat(path, temp)
        except BaseException as exc:
            try:
                temp.unlink()
            except OSError as unlink_exc:
                _log.debug("Copie temporaire non supprimée (%s) : %s", temp, unlink_exc)
            if isinstance(exc, OSError):
                return False, f"{reason} — copie temporaire impossible : {exc}"
            raise
        replaced = False
        original: Path | None = None
        created_link = False
        try:
            ok, msg = self._write_once(temp, tag_args, numeric=numeric, backup=False)
            if not ok:
                return ok, msg
            if original_fp is None or not eng.fingerprint_matches(original_fp, eng.file_fingerprint(path)):
                return False, (f"{reason} — fichier modifié pendant l'écriture : remplacement annulé, "
                               "état actuel non sauvegardé.")
            note_backup = ""
            try:
                if backup:
                    original = Path(f"{path}_original")
                    try:
                        created_link = eng.backup_exclusive(
                            path, original, check=self.check_cancelled)
                    except FileExistsError as exc:
                        try:
                            existing = original.lstat()
                        except OSError:
                            existing = None
                        if existing is None or not stat.S_ISREG(existing.st_mode):
                            return False, (f"{reason} — sauvegarde « {original.name} » existante non "
                                           "ordinaire : fichier non remplacé, état actuel non sauvegardé.")
                        # Copie régulière déjà présente : jamais écrasée (S110 : pas de « pass » muet).
                        _log.debug("Copie « _original » déjà présente (%s) : %s", original, exc)
                        note_backup = ("copie « _original » existante conservée : "
                                       "état actuel non sauvegardé")
                    except OSError as exc:
                        return False, (f"{reason} — sauvegarde « {original.name} » impossible ({exc}) : "
                                       "fichier non remplacé, état actuel non sauvegardé.")
                if original_fp is None or not eng.fingerprint_matches(
                        original_fp, eng.file_fingerprint(path), ignore_ctime=created_link):
                    if created_link:
                        _unlink_backup_link(original)
                    return False, (f"{reason} — fichier modifié pendant l'écriture : remplacement annulé, "
                                   "état actuel non sauvegardé.")
                shutil.copystat(path, temp)          # droits, dates et xattrs du fichier d'origine
                try:
                    os.replace(temp, path)           # même dossier : remplacement atomique
                except OSError as exc:
                    if created_link:
                        _unlink_backup_link(original)
                    return False, f"écriture effectuée mais remplacement du fichier impossible : {exc}"
                replaced = True
            except OSError as exc:
                if created_link:
                    _unlink_backup_link(original)
                return False, f"écriture effectuée mais remplacement du fichier impossible : {exc}"
            note = (f"extension {path.suffix.lower()} incohérente avec le contenu ({real}) : "
                    "métadonnées écrites via une copie temporaire")
            if note_backup:
                note = f"{note}; {note_backup}"
            return True, f"{msg}; {note}" if msg else note
        finally:
            if not replaced and temp.exists():
                try:
                    temp.unlink()
                except OSError as exc:
                    _log.debug("Copie temporaire non supprimée (%s) : %s", temp, exc)


_ExifToolWorker = ExifToolWorker             # compatibilité interne et tests existants


# ═════════════════════════════════════════════════════════════════════════════
class ReadWorker(ExifToolWorker):
    """Parcourt les chemins (dossiers inclus) et lit les métadonnées par paquets parallèles.

    Résultat : list[FileTags].
    """
    READ_BATCH_SIZE = 50
    READ_SESSION_COUNT = min(4, max(2, os.cpu_count() or 2))

    def __init__(self, exiftool: Path, paths: Sequence[Path | str], recursive: bool = True, parent=None) -> None:
        super().__init__(exiftool, parent)
        self._paths = [Path(p) for p in paths]
        self._recursive = recursive
        self._thread_local = threading.local()
        self._sessions: list[_ExifToolSession] = []
        self._sessions_lock = threading.Lock()

    def _thread_session(self) -> _ExifToolSession:
        session = getattr(self._thread_local, "session", None)
        if session is None:
            session = _ExifToolSession(self)
            self._thread_local.session = session
            with self._sessions_lock:
                self._sessions.append(session)
        return session

    def _close_read_sessions(self) -> None:
        with self._sessions_lock:
            sessions, self._sessions = self._sessions, []
        for session in sessions:
            session.close()
        self._thread_local = threading.local()

    def _cleanup(self) -> None:
        try:
            self._close_read_sessions()
        finally:
            super()._cleanup()

    def _collect(self) -> tuple[list[Path], list[eng.FileTags]]:
        seen: set[str] = set()
        files: list[Path] = []
        pre_errors: list[eng.FileTags] = []

        def add(p: Path) -> None:
            absolute = Path(os.path.abspath(os.fspath(p)))
            key = eng.path_key(absolute)
            if key in seen:
                return
            seen.add(key)
            problem = eng.path_problem(absolute)
            if problem:
                pre_errors.append(eng.FileTags(path=absolute, error=problem))
                self.emit_log("WARN", f"{absolute.name} : {problem}")
            else:
                files.append(absolute)

        self.emit_status(self.tr("Recherche des fichiers…"))
        for raw in self._paths:
            p = Path(raw)
            if p.is_dir():
                root = Path(os.path.abspath(os.fspath(p)))
                for f in iter_files(root, recursive=self._recursive, extensions=eng.SUPPORTED_EXTENSIONS,
                                    skip_hidden=True, cancel=self.is_cancelled):
                    add(f)
            elif p.is_file():
                add(p)
            else:
                self.emit_log("WARN", f"Introuvable : {p}")
        self.check_cancelled()
        files.sort(key=lambda f: str(f).lower())
        return files, pre_errors

    def _read_with_session(self, session: _ExifToolSession, paths: Sequence[Path], *,
                           numeric: bool = False, struct: bool = False
                           ) -> tuple[list[dict] | None, list[tuple[str, str]]]:
        """Lecture silencieuse dans une session : renvoie les enregistrements et les avertissements."""
        warnings: list[tuple[str, str]] = []
        options = [opt for opt in eng.read_args(numeric=numeric, struct=struct) if opt != "-q"]
        lines = [*options, *[str(p) for p in paths]]
        try:
            eng.validate_session_lines(lines)
        except ValueError as exc:
            warnings.append(("WARN", f"ExifTool : lecture impossible. {exc}"))
            return None, warnings
        self.check_cancelled()
        res = session.execute(lines, _READ_INACTIVITY_TIMEOUT)
        if self.is_cancelled() and res.returncode != 0 and not res.timed_out:
            self.check_cancelled()
        if res.timed_out:
            warnings.append(("WARN", "ExifTool : délai dépassé pendant la lecture."))
            return None, warnings
        if res.returncode != 0 and not res.stdout.strip():
            detail = res.stderr.strip()[-200:]
            warnings.append(("WARN", f"ExifTool : lecture impossible. {detail}".rstrip()))
            return None, warnings
        records = eng.parse_json_output(res.stdout)
        if records is None:
            warnings.append(("WARN", f"ExifTool : sortie inexploitable. {res.stderr.strip()[-200:]}"))
            return None, warnings
        return eng.match_records(paths, records), warnings

    def _read_task(self, batch: list[Path]) -> tuple[list[Path], list[dict], list[tuple[str, str]]]:
        session = self._thread_session()
        warnings: list[tuple[str, str]] = []
        self.check_cancelled()
        records, more = self._read_with_session(session, batch)
        warnings.extend(more)
        if records is None and len(batch) > 1:           # repli : fichier par fichier
            warnings.append(("WARN", "Lecture groupée impossible : lecture fichier par fichier."))
            records = []
            for p in batch:
                self.check_cancelled()
                one, more = self._read_with_session(session, [p])
                warnings.extend(more)
                records.append(one[0] if one else {})
        elif records is None:
            records = [{}]
        return batch, records, warnings

    def do_work(self) -> list[eng.FileTags]:
        files, pre_errors = self._collect()
        total = len(files) + len(pre_errors)
        results: list[eng.FileTags] = list(pre_errors)
        self.error_count = len(pre_errors)
        self.emit_log("INFO", f"{total} fichier(s) à lire.")
        done = len(pre_errors)
        entry_cache: dict = {}
        batches = [files[i:i + self.READ_BATCH_SIZE]
                   for i in range(0, len(files), self.READ_BATCH_SIZE)]
        completed: dict[int, tuple[list[Path], list[dict], list[tuple[str, str]]] | None] = {}
        next_index = 0

        def emit_batch(index: int, task) -> None:
            nonlocal done
            batch = batches[index]
            if task is None:
                records = [{} for _ in batch]
                warnings: list[tuple[str, str]] = []
            else:
                _batch, records, warnings = task
            for level, text in warnings:
                self.emit_log(level, text)
            for p, rec in zip(batch, records, strict=False):
                try:
                    size = p.stat().st_size
                except OSError:
                    size = 0
                ft = eng.FileTags(path=p, size=size)
                if not rec:
                    ft.error = "lecture impossible"
                    self.error_count += 1
                    self.emit_log("ERR", f"{p.name} : lecture impossible.")
                else:
                    err = eng.record_error(p, rec)
                    entries = eng.parse_entries(rec, cache=entry_cache)
                    if err:
                        ft.error = err
                        ft.entries = entries
                        self.error_count += 1
                        self.emit_log("ERR", f"{p.name} : {err}")
                    else:
                        ft.entries = entries
                        self.ok_count += 1
                results.append(ft)
                done += 1
                self.emit_progress(done, total, p.name)

        def on_result(index: int, task) -> None:
            nonlocal next_index
            completed[index] = task
            while next_index in completed:
                emit_batch(next_index, completed.pop(next_index))
                next_index += 1

        try:
            self.map_parallel(self._read_task, batches, workers=self.READ_SESSION_COUNT,
                              report_progress=False, on_result=on_result)
        finally:
            self._close_read_sessions()
        self.set_summary(QT_TRANSLATE_NOOP(
            "ReadWorker", "{ok} fichier(s) lu(s), {errors} erreur(s)"),
            ok=self.ok_count, errors=self.error_count)
        self.emit_log("OK" if not self.error_count else "WARN", self.summary)
        return results


def undo_target_problem(path: Path, *, need_space: bool) -> str | None:
    """Garde-fous avant écriture : fichier ordinaire, inscriptible, espace libre."""
    try:
        st = path.lstat()
    except OSError:
        return "Fichier introuvable."
    if not stat.S_ISREG(st.st_mode):
        return "Lien symbolique ou fichier spécial refusé : aucune écriture."
    if not (st.st_mode & 0o222):
        return "Fichier en lecture seule : aucune écriture."
    if need_space:
        if not os.access(path.parent, os.W_OK):
            return "Dossier en lecture seule : aucune écriture."
        try:
            free = shutil.disk_usage(path.parent).free
        except OSError:
            free = None
        if free is not None and free < st.st_size + _UNDO_DISK_MARGIN:
            return "Espace disque insuffisant pour réécrire le fichier."
    return None


def _remove_temp_files(temp_files: Sequence[Path]) -> None:
    for p in temp_files:
        try:
            p.unlink()
        except OSError as exc:
            _log.debug("Fichier de valeur non supprimé (%s) : %s", p, exc)


def _delete_parts(storage, collection: str, key: str, *,
                  keep: set[str] | frozenset[str] = frozenset()) -> None:
    parts_coll = eng.undo_parts_collection(collection)
    prefix = eng.undo_part_prefix(key)
    try:
        keys = storage.list_keys(parts_coll)
    except Exception as exc:
        _log.debug("Liste des parties d'annulation impossible : %s", exc)
        return
    for pk in keys:
        if pk.startswith(prefix) and pk not in keep:
            try:
                storage.delete(parts_coll, pk)
            except Exception as exc:
                _log.debug("Partie d'annulation non supprimée (%s) : %s", pk, exc)


def _lock_folders(stack: ExitStack, paths: Sequence[Path], *,
                  worker: BaseWorker | None = None) -> None:
    folders = sorted({p.parent for p in paths}, key=lambda f: str(f).lower())
    total = len(folders)
    for index, folder in enumerate(folders, 1):
        if worker is not None:
            worker.check_cancelled()
            if index == 1 or index % 100 == 0 or index == total:
                label = QCoreApplication.translate("ModuleWindow", "Traitement en cours…")
                worker.emit_status(f"{label} ({index}/{total})")
        stack.enter_context(folder_lock(folder))
    if worker is not None:
        worker.check_cancelled()                 # annulation pendant l'entrée dans le dernier verrou


# ═════════════════════════════════════════════════════════════════════════════
class WriteWorker(ExifToolWorker):
    """Applique les modifications à chaque fichier, après enregistrement de l'état précédent.

    Résultat : {"written": list[Path], "key": clé d'annulation | None, "targets": [...]}.
    """

    def __init__(self, exiftool: Path, files: Sequence[Path | str], changes: Sequence[eng.TagChange],
                 align_mtime: bool = False, parent=None, *, backup: bool = False) -> None:
        super().__init__(exiftool, parent)
        seen: set[str] = set()
        normalized: list[Path] = []
        for f in files:
            p = Path(os.path.abspath(os.fspath(f)))
            k = eng.path_key(p)
            if k not in seen:
                seen.add(k)
                normalized.append(p)
        self._files = normalized
        self._changes = list(changes)
        self._align = align_mtime
        # « Tout supprimer » efface aussi des groupes hors instantané : copie _original obligatoire.
        self._backup = bool(backup or eng.deletes_all(self._changes))
        self.result: dict | None = None        # renseigné même si le lot est annulé

    def _base_result(self) -> dict:
        return {"written": [], "key": None, "total": len(self._files),
                "cancelled": False, "targets": [str(p) for p in self._files]}

    def do_work(self) -> dict:
        problems = eng.validate_changes(self._changes)
        if problems:
            for p in problems:
                self.emit_log("ERR", p)
            self.error_count = len(self._files)
            self.set_summary(QT_TRANSLATE_NOOP("WriteWorker", "Modifications refusées : {reason}"),
                             reason=problems[0])
            self.result = self._base_result()
            return self.result

        when = eng.date_from_changes(self._changes) if self._align else None
        total = len(self._files)
        records: list[dict] = []
        written: list[Path] = []
        key: str | None = None
        storage = None
        result = self._base_result()
        try:
            with ExitStack() as locks:
                aborted = False
                try:
                    _lock_folders(locks, self._files, worker=self)
                except (FolderLockError, OSError) as exc:
                    self.error_count = total
                    aborted = True
                    self.emit_log("ERR", f"{exc} Aucune écriture effectuée.")
                if not aborted:
                    try:
                        storage = get_storage()
                        key = eng.new_undo_key()
                        storage.save(eng.UNDO_COLLECTION, key,
                                     eng.undo_record([], self._changes, complete=False))
                    except Exception as exc:
                        self.error_count = total
                        aborted = True
                        key = None
                        self.emit_log("ERR", f"Sauvegarde d'annulation impossible : {exc}. "
                                             "Aucune écriture effectuée.")
                if not aborted:
                    for i, path in enumerate(self._files, 1):
                        self.check_cancelled()
                        self._one(path, when, i, key, storage, records, written)
                        self.emit_progress(i, total, path.name)
        finally:
            if key is not None and storage is not None:
                key = self._finalize_undo(storage, key, records)
            self.set_summary(QT_TRANSLATE_NOOP(
                "WriteWorker", "{ok} fichier(s) modifié(s), {errors} erreur(s)"),
                ok=self.ok_count, errors=self.error_count)
            result = {"written": list(written), "key": key, "total": total,
                      "cancelled": self.is_cancelled(), "targets": [str(p) for p in self._files]}
            self.result = result
        self.emit_log("OK" if not self.error_count else "WARN", self.summary)
        self.check_cancelled()
        return result

    def _one(self, path: Path, when, idx: int, key: str, storage,
             records: list[dict], written: list[Path]) -> None:
        refusal = eng.write_changes_refusal(path, self._changes)
        if refusal:
            self.error_count += 1
            self.emit_log("ERR", refusal)
            return
        matroska = eng.can_edit_matroska_dates(path)
        problem = undo_target_problem(path, need_space=not matroska or self._backup)
        if problem:
            self.error_count += 1
            self.emit_log("ERR", f"{path.name} : {problem}")
            return
        try:
            st = path.stat()
        except OSError:
            self.error_count += 1
            self.emit_log("ERR", f"{path.name} : fichier introuvable.")
            return
        pre = eng.fingerprint_from_stat(st)
        mtime, atime = st.st_mtime, st.st_atime
        recs = self.read_records([path], numeric=True)
        rec = recs[0] if recs else None
        if not rec:
            self.error_count += 1
            self.emit_log("ERR", f"{path.name} : lecture préalable impossible, aucune écriture.")
            return
        record_error = eng.record_error(path, rec)
        if record_error:
            self.error_count += 1
            self.emit_log("ERR", f"{path.name} : {record_error} Aucune écriture.")
            return
        entries = eng.parse_entries(rec)
        if not eng.fingerprint_matches(pre, eng.file_fingerprint(path)):
            self.error_count += 1
            self.emit_log("ERR", f"{path.name} : modifié pendant la lecture, aucune écriture.")
            return
        temp_files: list[Path] = []
        part_key = eng.undo_part_key(key, idx)
        part_saved = False
        try:
            try:
                resolved = eng.resolve_changes(path, self._changes, entries=entries)
                tag_args = eng.change_args_exact(resolved, temp_files)
            except ValueError as exc:
                self.error_count += 1
                self.emit_log("ERR", f"{path.name} : {exc}")
                return
            snapshot_entries = self.snapshot_entries_for(path, entries, resolved)
            before, unrestorable = eng.snapshot_before(snapshot_entries, resolved)
            force_backup = eng.deletes_structured_xmp(snapshot_entries, resolved)
            record = eng.snapshot_record(path, mtime, before, unrestorable, atime=atime, pre=pre)
            record["index"] = idx
            if matroska:
                raw_hex = eng.matroska_date_raw_hex(path)
                if raw_hex is not None:
                    record["matroska_date_raw"] = raw_hex
            if before:
                try:
                    storage.save(eng.UNDO_PARTS_COLLECTION, part_key, {"file": record})
                    part_saved = True
                except Exception as exc:
                    self.error_count += 1
                    self.emit_log("ERR", f"{path.name} : instantané d'annulation impossible ({exc}), "
                                         "aucune écriture.")
                    return
            if not eng.fingerprint_matches(pre, eng.file_fingerprint(path)):
                self.error_count += 1
                self.emit_log("ERR", f"{path.name} : modifié avant l'écriture, aucune écriture.")
                if part_saved:
                    try:
                        storage.delete(eng.UNDO_PARTS_COLLECTION, part_key)
                    except Exception as exc:
                        _log.debug("Partie d'annulation non supprimée : %s", exc)
                return
            try:
                if matroska:
                    ok, msg = self.write_tags(path, tag_args, backup=self._backup or force_backup,
                                              changes=resolved)
                else:
                    ok, msg = self.write_tags(path, tag_args, backup=self._backup or force_backup)
            except CancelledError:
                # Écriture interrompue : le fichier est peut-être modifié. L'instantané reste
                # disponible pour l'annulation, mais le fichier n'est pas déclaré écrit.
                if part_saved:
                    uncertain = dict(record)
                    after = eng.file_fingerprint(path)
                    if after is not None:
                        uncertain["post"] = after
                    uncertain["uncertain"] = True
                    records.append(uncertain)
                    try:
                        storage.save(eng.UNDO_PARTS_COLLECTION, part_key, {"file": uncertain})
                    except Exception as exc:
                        self.emit_log("WARN", f"{path.name} : mise à jour de l'instantané "
                                              f"partiel impossible ({exc}).")
                raise
            if not ok:
                self.error_count += 1
                self.emit_log("ERR", f"{path.name} : {msg}")
                if part_saved:
                    # Un échec signalé peut avoir laissé le fichier partiellement modifié :
                    # ne supprimer l'annulation que si l'empreinte prouve qu'il est intact.
                    after = eng.file_fingerprint(path)
                    if after is not None and eng.fingerprint_matches(pre, after):
                        try:
                            storage.delete(eng.UNDO_PARTS_COLLECTION, part_key)
                        except Exception as exc:
                            _log.debug("Partie d'annulation non supprimée : %s", exc)
                    else:
                        uncertain = dict(record)
                        if after is not None:
                            uncertain["post"] = after
                        uncertain["uncertain"] = True
                        records.append(uncertain)
                        try:
                            storage.save(eng.UNDO_PARTS_COLLECTION, part_key, {"file": uncertain})
                        except Exception as exc:
                            self.emit_log("WARN", f"{path.name} : mise à jour de l'instantané "
                                                  f"partiel impossible ({exc}).")
                return
            if msg:
                self.emit_log("WARN", f"{path.name} : {msg}")
            if when is not None:
                try:
                    ts = when.timestamp()
                    current = path.stat().st_mtime
                    if abs(current - ts) > 1e-6:
                        os.utime(path, (ts, ts))
                except (OSError, OverflowError, ValueError) as exc:
                    self.emit_log("WARN", f"{path.name} : date de modification non alignée ({exc}).")
            if unrestorable:
                self.emit_log("WARN", f"{path.name} : {len(unrestorable)} valeur(s) ou groupe(s) "
                                      "non restaurables.")
            post = eng.file_fingerprint(path)
            if post is None:
                self.emit_log("WARN", f"{path.name} : empreinte après écriture indisponible.")
            final_record = eng.snapshot_record(path, mtime, before, unrestorable, atime=atime,
                                               pre=pre, post=post)
            final_record["index"] = idx
            if "matroska_date_raw" in record:
                final_record["matroska_date_raw"] = record["matroska_date_raw"]
            if before and part_saved:
                try:
                    storage.save(eng.UNDO_PARTS_COLLECTION, part_key, {"file": final_record})
                except Exception as exc:
                    self.emit_log("WARN", f"{path.name} : mise à jour de l'instantané partiel impossible "
                                          f"({exc}).")
            records.append(final_record)
            written.append(path)
            self.ok_count += 1
            self.emit_log("OK", f"{path.name} : {len(tag_args)} modification(s) écrite(s).")
        finally:
            _remove_temp_files(temp_files)

    def _finalize_undo(self, storage, key: str, records: list[dict]) -> str | None:
        useful = [r for r in records if isinstance(r.get("before"), dict) and r["before"]]
        if not useful:
            if records:
                self.emit_log("INFO", "Aucune valeur à restaurer : pas d'annulation enregistrée.")
            try:
                eng.delete_undo_batch(storage, eng.UNDO_COLLECTION, key)
            except Exception as exc:
                self.emit_log("WARN", f"Nettoyage de l'annulation impossible : {exc}")
            return None
        try:
            storage.save(eng.UNDO_COLLECTION, key,
                         eng.undo_record(useful, self._changes, complete=True))
        except Exception as exc:
            # Le document incomplet et les parties déjà écrites restent exploitables au prochain lancement.
            self.emit_log("ERR", f"Finalisation de l'annulation impossible ({exc}) : "
                                 "les parties enregistrées restent utilisables.")
            return key
        if not self.is_cancelled():
            _delete_parts(storage, eng.UNDO_COLLECTION, key)
        try:
            old_keys = eng.keys_to_prune(eng.list_undo_keys(storage, eng.UNDO_COLLECTION))
            for old in old_keys:
                if old != key:
                    try:
                        eng.delete_undo_batch(storage, eng.UNDO_COLLECTION, old)
                    except Exception as exc:
                        self.emit_log("WARN", f"Nettoyage de l'ancienne annulation {old} impossible : {exc}")
        except Exception as exc:
            self.emit_log("WARN", f"Nettoyage des annulations impossible : {exc}")
        return key


# ═════════════════════════════════════════════════════════════════════════════
class UndoWorker(ExifToolWorker):
    """Rétablit l'état enregistré par une application (valeurs, ou suppression des tags absents).

    Résultat : {"restored": list[Path], "failed": int, "failed_paths": [...], "remaining": int}.
    """
    _summary_context = "UndoWorker"        # sous-classe TakeoutUndoWorker : même contexte

    def __init__(self, exiftool: Path, key: str, parent=None, *,
                 collection: str = eng.UNDO_COLLECTION, lock_folders: bool = True) -> None:
        super().__init__(exiftool, parent)
        self._key = key
        self._collection = collection
        self._lock_folders = lock_folders
        self._unchanged_ok = True              # restaurer un état déjà atteint est un succès
        self.result: dict | None = None
        self._moved: dict[str, list[tuple[dict, dict]]] = {}

    def do_work(self) -> dict:
        storage = get_storage()
        try:
            rec = eng.load_undo_record(storage, self._collection, self._key)
        except Exception as exc:
            self.emit_log("ERR", f"Sauvegarde d'annulation illisible : {exc}")
            self.set_summary(QT_TRANSLATE_NOOP(
                "UndoWorker", "Aucune sauvegarde d'annulation exploitable"))
            self.result = {"restored": [], "failed": 0, "failed_paths": [], "remaining": 0}
            return self.result
        if not isinstance(rec, dict) or not isinstance(rec.get("files"), list):
            self.emit_log("ERR", "Sauvegarde d'annulation introuvable ou vide.")
            self.set_summary(QT_TRANSLATE_NOOP(
                "UndoWorker", "Aucune sauvegarde d'annulation exploitable"))
            self.result = {"restored": [], "failed": 0, "failed_paths": [], "remaining": 0}
            return self.result
        unreadable_parts = set(eng.undo_unreadable_parts(storage, self._collection, self._key))
        raw_items = rec["files"]
        items = [item for item in raw_items if isinstance(item, dict)]
        invalid = len(raw_items) - len(items)
        if not items:
            if invalid:
                self.emit_log("ERR", "Sauvegarde d'annulation invalide.")
            else:
                self.emit_log("ERR", "Sauvegarde d'annulation introuvable ou vide.")
            self.set_summary(QT_TRANSLATE_NOOP(
                "UndoWorker", "Aucune sauvegarde d'annulation exploitable"))
            self.result = {"restored": [], "failed": invalid, "failed_paths": [], "remaining": 0}
            # Un lot incomplet sans fichier lisible peut avoir des parties momentanément
            # indisponibles : le conserver plutôt que d'effacer une sauvegarde à l'aveugle.
            if rec.get("complete") is not False and not unreadable_parts:
                try:                              # lot vide (plantage avant écriture) ou corrompu
                    eng.delete_undo_batch(storage, self._collection, self._key)
                except Exception as exc:
                    _log.debug("Annulation vide non supprimée : %s", exc)
            return self.result
        remaining: dict[int, dict] = dict(enumerate(items))
        self._moved = {}
        restored: list[Path] = []
        failed_paths: list[str] = []
        failed_count = invalid
        total = len(items)
        persist = True
        self.result = None
        try:
            with ExitStack() as locks:
                if self._lock_folders:
                    try:
                        _lock_folders(locks, [Path(str(item.get("path", ""))) for item in items
                                              if isinstance(item.get("path"), str) and item.get("path")],
                                      worker=self)
                    except (FolderLockError, OSError) as exc:
                        self.emit_log("ERR", f"{exc} Aucune restauration effectuée.")
                        failed_count += total
                        failed_paths.extend(str(item.get("path", "")) for item in items)
                        persist = False
                    except CancelledError:
                        persist = False
                        raise
                if persist:
                    for i, item in enumerate(items, 1):
                        self.check_cancelled()
                        path, message, retryable = self._undo_one(item, storage)
                        if isinstance(path, Path):
                            restored.append(path)
                            remaining.pop(i - 1, None)
                        else:
                            failed_count += 1
                            failed_paths.append(str(item.get("path", "")))
                            self.emit_log("ERR", f"{Path(str(item.get('path', ''))).name} : {message}")
                            if not retryable:
                                remaining.pop(i - 1, None)
                        self.emit_progress(i, total, Path(str(item.get("path", ""))).name)
                        if i % 200 == 0:
                            self._flush_older_undo_batches(storage)
        finally:
            remaining_items = [remaining[i] for i in sorted(remaining)]
            if persist:
                try:
                    if remaining_items or unreadable_parts:
                        saved = {**rec, "files": remaining_items, "complete": bool(remaining_items)}
                        if unreadable_parts:
                            saved["preserved_parts"] = sorted(unreadable_parts)
                        storage.save(self._collection, self._key, saved)
                        if unreadable_parts:
                            _delete_parts(storage, self._collection, self._key, keep=unreadable_parts)
                        elif not self.is_cancelled():
                            _delete_parts(storage, self._collection, self._key)
                    else:
                        eng.delete_undo_batch(storage, self._collection, self._key)
                except Exception as exc:
                    self.emit_log("WARN", f"Mise à jour de la sauvegarde d'annulation impossible : {exc}")
            try:
                self._flush_older_undo_batches(storage)
            except Exception as exc:
                self.emit_log("WARN", f"Mise à jour des annulations antérieures impossible : {exc}")
            self.ok_count, self.error_count = len(restored), failed_count
            self.set_summary(QT_TRANSLATE_NOOP(
                "UndoWorker", "{ok} fichier(s) restauré(s), {errors} erreur(s)"),
                ok=self.ok_count, errors=self.error_count)
            self.result = {"restored": restored, "failed": failed_count,
                           "failed_paths": failed_paths, "remaining": len(remaining_items)}
        self.emit_log("OK" if not failed_count else "WARN", self.summary)
        return self.result

    def _undo_one(self, item: dict, storage) -> tuple[Path | None, str, bool]:
        """Restaure un fichier ; renvoie (chemin, message, réessayable plus tard)."""
        raw = item.get("path")
        if not isinstance(raw, str) or not os.path.isabs(raw):
            return None, "chemin d'annulation invalide.", False
        path = Path(raw)
        before = item.get("before")
        if not isinstance(before, dict):
            return None, "état précédent invalide dans la sauvegarde.", False
        try:
            changes = eng.restoration_changes(before)
        except ValueError as exc:
            return None, str(exc), False
        matroska = eng.can_edit_matroska_dates(path)
        problem = undo_target_problem(path, need_space=bool(changes) and not matroska)
        if problem:
            return None, problem, not problem.startswith("Lien symbolique")
        refusal = eng.write_changes_refusal(path, changes) if changes else None
        if refusal:
            return None, refusal, False
        current = eng.file_fingerprint(path)
        post = item.get("post")
        pre = item.get("pre")
        if isinstance(post, dict):
            if not eng.fingerprint_matches(post, current):
                return None, "fichier modifié ou remplacé depuis l'application : annulation ignorée.", True
        elif isinstance(pre, dict) and isinstance(current, dict):
            # Partie enregistrée avant l'écriture mais jamais finalisée (plantage) : contrôler au moins
            # l'identité du fichier avec l'empreinte « pre » avant de restaurer.
            same_identity = all(pre.get(k) is not None and pre.get(k) == current.get(k)
                                for k in ("dev", "ino"))
            if not same_identity:
                return None, "fichier remplacé depuis l'instantané : annulation ignorée.", True
            if not eng.fingerprint_matches(pre, current):
                self.emit_log("WARN", f"{path.name} : écriture interrompue, restauration prudente "
                                      "depuis l'instantané.")
        elif item.get("uncertain"):
            self.emit_log("WARN", f"{path.name} : écriture interrompue, restauration de l'état précédent.")
        else:
            # Ancienne sauvegarde (ou partie non finalisée avant l'ajout des empreintes).
            self.emit_log("WARN", f"{path.name} : ancienne sauvegarde sans empreinte, "
                                  "contrôle d'identité impossible.")
        temp_files: list[Path] = []
        try:
            if changes:
                args = eng.change_args_exact(changes, temp_files)
                if not eng.fingerprint_matches(current, eng.file_fingerprint(path)):
                    return None, "fichier modifié pendant la préparation : annulation ignorée.", False
                try:
                    if matroska:
                        raw_hex = item.get("matroska_date_raw")
                        ok, msg = self.write_tags(
                            path, args, numeric=True, changes=changes,
                            matroska_raw=raw_hex if isinstance(raw_hex, str) else None)
                    else:
                        ok, msg = self.write_tags(path, args, numeric=True)
                except CancelledError:
                    # Annulation en pleine restauration : le fichier a pu changer avant l'arrêt.
                    # On enregistre son empreinte pour pouvoir reprendre sans le confondre avec
                    # une modification ultérieure de l'utilisateur.
                    after = eng.file_fingerprint(path)
                    if after is not None and not eng.fingerprint_matches(current, after):
                        item["post"] = after
                    raise
            else:
                ok, msg = True, ""
        except ValueError as exc:
            return None, str(exc), False
        finally:
            _remove_temp_files(temp_files)
        if msg:
            self.emit_log("WARN", f"{path.name} : {msg}")
        if not ok:
            # Écriture signalée en échec mais le fichier a pu être partiellement muté :
            # enregistrer son empreinte réelle pour que la reprise ne soit pas bloquée.
            after = eng.file_fingerprint(path)
            if after is not None and not eng.fingerprint_matches(current, after):
                item["post"] = after
                item.pop("uncertain", None)
            return None, msg or "écriture ExifTool impossible", True
        if before:
            structured_restore = any(eng.is_structured_value(value) for value in before.values())
            if structured_restore:
                records = self.read_records([path], numeric=True, struct=True)
            else:
                records = self.read_records([path], numeric=True)
            entries = eng.parse_entries(records[0]) if records and records[0] else None
            if entries is None:
                after = eng.file_fingerprint(path)
                if after is not None:
                    item["post"] = after
                return None, "restauration non vérifiable : relecture impossible.", True
            mismatches = eng.restoration_mismatches(before, entries)
            if mismatches:
                after = eng.file_fingerprint(path)
                if after is not None:
                    item["post"] = after
                detail = ", ".join(mismatches[:5])
                if len(mismatches) > 5:
                    detail += f" (+{len(mismatches) - 5})"
                self.emit_log("WARN", f"{path.name} : restauration incomplète, écart(s) : {detail}.")
                return None, f"restauration incomplète ({', '.join(mismatches[:3])})", True
        mt = item.get("mtime")
        if mt is not None:
            at = item.get("atime")
            try:                         # atime absent des anciens enregistrements
                os.utime(path, (at if at is not None else mt, mt))
            except (OSError, OverflowError, ValueError) as exc:
                _log.debug("Date du fichier non restaurée (%s) : %s", path, exc)
        if isinstance(pre, dict):
            current = eng.file_fingerprint(path)
            if current is not None:
                self._moved.setdefault(eng.path_key(path), []).append((pre, current))
        self.emit_log("OK", f"Restauré : {path.name}")
        return path, "", False

    def _flush_older_undo_batches(self, storage) -> None:
        """Reporte les empreintes accumulées sur chaque ancien lot, en une seule passe par lot.

        Les lots de Tags et de Takeout peuvent se suivre sur un même fichier : les deux
        collections sont parcourues pour que l'annulation précédente reste applicable.
        """
        if not self._moved:
            return
        moves, self._moved = self._moved, {}
        failed_paths: set[str] = set()
        collections = sorted({self._collection, eng.UNDO_COLLECTION, eng.TAKEOUT_UNDO_COLLECTION})
        for collection in collections:
            try:
                keys = eng.list_undo_keys(storage, collection)
            except Exception as exc:
                self.emit_log("WARN", f"Mise à jour des annulations antérieures impossible : {exc}")
                failed_paths.update(moves)
                continue
            for key in sorted(keys):
                if key >= self._key:
                    continue
                try:
                    rec = eng.load_undo_record(storage, collection, key)
                except Exception as exc:
                    _log.debug("Lot d'annulation antérieur illisible (%s) : %s", key, exc)
                    failed_paths.update(moves)
                    continue
                if not isinstance(rec, dict) or not isinstance(rec.get("files"), list):
                    continue
                changed = False
                matched: set[str] = set()
                for entry in rec["files"]:
                    if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                        continue
                    path_key = eng.path_key(entry["path"])
                    path_moves = moves.get(path_key)
                    if not path_moves:
                        continue
                    for pre, current in path_moves:
                        if eng.fingerprint_matches(entry.get("post"), pre):
                            entry["post"] = dict(current)
                            changed = True
                            matched.add(path_key)
                if changed:
                    try:
                        storage.save(collection, key, rec)
                    except Exception as exc:
                        failed_paths.update(matched)
                        self.emit_log("WARN", f"Mise à jour de l'annulation antérieure {key} impossible : {exc}")
        if failed_paths:
            for path_key in failed_paths:
                path_moves = moves.get(path_key)
                if path_moves:
                    self._moved[path_key] = path_moves + self._moved.get(path_key, [])
