"""Classe de base des tâches longues (QThread) : annulation, progression, processus externes."""
from __future__ import annotations

import logging
import os  # noqa: F401 - les tests remplacent workers.os.getpgid / workers.os.killpg
import queue
import subprocess
import sys
import threading
import time
import traceback
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import nullcontext
from contextvars import copy_context
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence, TypeVar

from PySide6.QtCore import QObject, QThread, Signal

from azimut.core import proctree
from azimut.core.history import render_summary_spec
from azimut.core.logs import get_logger
from azimut.core.power import keep_awake

_log = get_logger("workers")

T = TypeVar("T")
R = TypeVar("R")

LEVELS: tuple[str, ...] = ("INFO", "OK", "WARN", "ERR")

_PY_LEVELS = {"INFO": logging.INFO, "OK": logging.INFO, "WARN": logging.WARNING, "ERR": logging.ERROR}
_PROGRESS_INTERVAL = 0.1        # ~10 émissions par seconde
_STDERR_MAX = 64 * 1024         # octets conservés de stderr
_STDOUT_MAX = 64 * 1024 * 1024   # octets conservés de stdout (au-delà : arrêt de la commande)
_STDOUT_LINE_MAX = 8 * 1024 * 1024  # longueur maximale d'une ligne stdout (drainage sans accumulation)
_QUEUE_MAX = 1024               # lignes en attente entre le lecteur et le worker
# La file est aussi bornée en volume (octets UTF-8) pour ne jamais accumuler
# 1024 lignes de 8 Mio avant que le consommateur ne les traite.
_QUEUE_MAX_BYTES = _STDOUT_MAX
_LINE_OVERFLOW = object()       # sentinelle : ligne trop longue, le flux doit être arrêté
_KILL_DELAY = 2.0               # terminate → kill
_MEMORY_MAX_WAIT = 30.0          # attente mémoire maximale par défaut (secondes)
_POLL = 0.1
_NOTHING = object()
_IS_WINDOWS = sys.platform == "win32"
_TASKKILL_TIMEOUT = 5.0         # délai laissé à taskkill pour tuer le sous-arbre Windows
_FAILURE_LOG_LIMIT = 100        # échecs détaillés dans le journal avant le compteur final


class CancelledError(Exception):
    """Levée quand l'utilisateur a demandé l'annulation."""


@dataclass
class ProcessResult:
    returncode: int
    stdout: str
    stderr: str                 # 64 Ko finaux au plus
    timed_out: bool = False
    cancelled: bool = False
    stalled: bool = False       # arrêté faute de signe de vie (voir ``stall_timeout``) ; ``timed_out`` est aussi vrai


def _close_quietly(stream) -> None:
    try:
        if stream is not None:
            stream.close()
    except (OSError, ValueError) as exc:
        _log.debug("Fermeture de flux ignorée : %s", exc)


def _line_bytes(text: str) -> int:
    """Coût en octets UTF-8 d'une ligne, avec le séparateur de ligne."""
    return len(text.encode("utf-8", errors="replace")) + 1


class _BoundedLineQueue:
    """File FIFO bornée en nombre de lignes et en volume (octets UTF-8)."""

    def __init__(self, max_lines: int = _QUEUE_MAX, max_bytes: int = _QUEUE_MAX_BYTES) -> None:
        self._max_lines = max(1, int(max_lines))
        self._max_bytes = max(1, int(max_bytes))
        self._items: deque = deque()
        self._bytes = 0
        self._cond = threading.Condition()

    @staticmethod
    def _cost(item) -> int:
        if not isinstance(item, str):
            return 0
        return len(item) + 1 if item.isascii() else _line_bytes(item)

    def _can_put(self, cost: int) -> bool:
        if not self._items:
            return True
        return len(self._items) < self._max_lines and self._bytes + cost <= self._max_bytes

    def put(self, item, block: bool = True, timeout: float | None = None) -> None:
        cost = self._cost(item)
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while not self._can_put(cost):
                if not block:
                    raise queue.Full
                if deadline is None:
                    self._cond.wait()
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise queue.Full
                self._cond.wait(remaining)
            self._items.append((item, cost))
            self._bytes += cost
            self._cond.notify_all()

    def put_nowait(self, item) -> None:
        self.put(item, block=False)

    def get(self, block: bool = True, timeout: float | None = None):
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while not self._items:
                if not block:
                    raise queue.Empty
                if deadline is None:
                    self._cond.wait()
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise queue.Empty
                self._cond.wait(remaining)
            item, cost = self._items.popleft()
            self._bytes -= cost
            self._cond.notify_all()
            return item

    def get_nowait(self):
        return self.get(block=False)


def _put_line(lines: queue.Queue, item, stop_event: threading.Event | None) -> bool:
    """Dépose une ligne sans bloquer indéfiniment le lecteur (file bornée + arrêt)."""
    if stop_event is None:
        lines.put(item)
        return True
    while not stop_event.is_set():
        try:
            lines.put(item, timeout=0.1)
            return True
        except queue.Full:
            continue
    return False


def _pump_stdout(stream, lines: "queue.Queue", *, stop_event: threading.Event | None = None,
                 max_line: int = _STDOUT_LINE_MAX) -> None:
    """Lit stdout par blocs, ligne à ligne, avec borne de ligne ; ``None`` marque la fin du flux.

    La lecture par blocs évite qu'une ligne sans fin (flux hostile ou binaire) ne soit accumulée
    sans limite ; au-delà de ``max_line``, la sentinelle ``_LINE_OVERFLOW`` prévient l'appelant.
    """
    try:
        read1 = getattr(stream, "read1", None)
        if read1 is None:                            # flux minimal (tests) : repli ligne à ligne
            for raw in iter(stream.readline, b""):
                if stop_event is not None and stop_event.is_set():
                    break
                if len(raw) > max_line + 2:
                    _put_line(lines, _LINE_OVERFLOW, stop_event)
                    return
                if not _put_line(lines, raw.decode("utf-8", errors="replace").rstrip("\r\n"), stop_event):
                    return
        else:
            buf = bytearray()
            while True:
                if stop_event is not None and stop_event.is_set():
                    return
                chunk = read1(65536)
                if not chunk:
                    break
                buf += chunk
                start = 0
                while True:
                    nl = buf.find(b"\n", start)
                    if nl < 0:
                        break
                    raw = bytes(buf[start:nl])
                    start = nl + 1
                    if len(raw) > max_line:
                        _put_line(lines, _LINE_OVERFLOW, stop_event)
                        return
                    if not _put_line(lines, raw.decode("utf-8", errors="replace").rstrip("\r"), stop_event):
                        return
                if start:
                    del buf[:start]
                if len(buf) > max_line:
                    _put_line(lines, _LINE_OVERFLOW, stop_event)
                    return
            if buf:
                raw = bytes(buf)
                if len(raw) > max_line:
                    _put_line(lines, _LINE_OVERFLOW, stop_event)
                    return
                _put_line(lines, raw.decode("utf-8", errors="replace").rstrip("\r"), stop_event)
    except (OSError, ValueError) as exc:
        _log.debug("Lecture de stdout interrompue : %s", exc)
    finally:
        if stop_event is None or not stop_event.is_set():
            _put_line(lines, None, stop_event)
        _close_quietly(stream)                       # le lecteur ferme son flux, jamais un autre thread


def _drain_stderr(stream, buf: bytearray) -> None:
    """Vide stderr en continu (évite l'interblocage) en ne gardant que la fin."""
    try:
        while True:
            chunk = stream.read1(8192)
            if not chunk:
                break
            buf += chunk
            if len(buf) > 2 * _STDERR_MAX:
                del buf[:-_STDERR_MAX]
    except (OSError, ValueError) as exc:
        _log.debug("Lecture de stderr interrompue : %s", exc)
    finally:
        _close_quietly(stream)


def _taskkill(proc: subprocess.Popen, *, force: bool) -> bool:
    """Tue le sous-arbre Windows (``taskkill /T``) ; True si la commande a réussi."""
    return proctree.taskkill(proc, force=force, is_windows=_IS_WINDOWS,
                              timeout=_TASKKILL_TIMEOUT)


def _terminate_tree(proc: subprocess.Popen) -> bool:
    """Arrêt doux du sous-arbre : SIGTERM au groupe (POSIX), ``taskkill /T`` (Windows)."""
    return proctree.terminate_tree(proc, is_windows=_IS_WINDOWS)


def _kill_tree(procs: list[subprocess.Popen]) -> None:
    proctree.kill_tree(procs, is_windows=_IS_WINDOWS)


def _stop_and_reap(proc: subprocess.Popen) -> None:
    """SIGTERM au groupe, puis SIGKILL après ``_KILL_DELAY`` s, puis attend la fin du processus."""
    proctree.stop_and_reap(proc, is_windows=_IS_WINDOWS, kill_delay=_KILL_DELAY)


class BaseWorker(QThread):
    """Tâche exécutée dans un thread. Une instance = une exécution (ne pas relancer après annulation)."""

    # Une sonde interne (détection d'encodeurs, par exemple) ne doit ni empêcher la
    # veille ni faire croire à l'utilisateur qu'un traitement est lancé.
    keeps_awake: bool = True
    announces_busy: bool = True

    progress = Signal(int, int, str)     # (fait, total, libellé courant)
    status = Signal(str)                 # texte d'état court
    log = Signal(str, str)               # (niveau parmi LEVELS, texte)
    completed = Signal(object)           # résultat renvoyé par do_work() (succès)
    cancelled = Signal()                 # annulation prise en compte
    failed = Signal(str)                 # exception inattendue (message court + trace dans le journal)
    # QThread.finished est toujours émis en dernier.

    ok_count: int
    error_count: int
    summary: str

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._cancel_flag = threading.Event()
        self._memory_waiver = False             # garde mémoire suspendue jusqu'au retour à la normale
        self._memory_lock = threading.Lock()    # sérialise les attentes entre threads d'une phase
        self._pause_gate = threading.Event()
        self._pause_gate.set()
        self._procs: set[subprocess.Popen] = set()
        self._procs_lock = threading.Lock()
        self._progress_lock = threading.Lock()
        self._last_progress = float("-inf")
        self._logger = get_logger(f"worker.{type(self).__name__}")
        self.ok_count = 0
        self.error_count = 0
        self.summary = ""
        self._summary_spec: dict | None = None

    # ── Résumé traduisible (historique) ────────────────────────────────────
    _summary_context = ""              # contexte Qt à utiliser pour un héritage (ex. UndoWorker)

    def _summary_ctx(self) -> str:
        return self._summary_context or type(self).__name__

    def set_summary(self, template: str, **params: object) -> None:
        """Définit ``summary`` dans la langue active et garde son modèle pour l'affichage."""
        self._summary_spec = {"context": self._summary_ctx(),
                              "parts": [[template, dict(params)]]}
        self.summary = render_summary_spec(self._summary_spec)

    def add_summary(self, template: str, **params: object) -> None:
        """Ajoute un fragment au résumé courant, retraduit avec son ensemble à l'affichage."""
        if self._summary_spec is None:
            self._summary_spec = {"context": self._summary_ctx(), "parts": []}
        self._summary_spec["parts"].append([template, dict(params)])
        self.summary = render_summary_spec(self._summary_spec)

    def set_summary_spec(self, spec: dict) -> None:
        """Résumé déjà structuré (contexte et paramètres fournis par le worker)."""
        self._summary_spec = spec
        self.summary = render_summary_spec(spec)

    def history_summary(self) -> dict | None:
        """Modèle du résumé à enregistrer dans l'historique (``None`` si aucun)."""
        return self._summary_spec

    # ── À surcharger ─────────────────────────────────────────────────────
    def do_work(self) -> object:
        """Exécuté dans le thread ; renvoie le résultat. À surcharger."""
        raise NotImplementedError("do_work() doit être surchargée.")

    # ── Cycle de vie ─────────────────────────────────────────────────────
    def run(self) -> None:
        try:
            with keep_awake() if self.keeps_awake else nullcontext():
                result = self.do_work()
        except CancelledError:
            self.cancelled.emit()
        except Exception as e:
            message = (str(e) or type(e).__name__)[:300]
            if getattr(e, "expected", False):          # refus attendu : pas de traceback dans le journal
                self.emit_log("ERR", message)
            else:
                self.emit_log("ERR", traceback.format_exc())
            self.failed.emit(message)
        else:
            self.completed.emit(result)
        finally:
            try:
                self._cleanup()
            except Exception:                            # noqa: BLE001 - ne masque pas le résultat du worker
                _log.exception("Nettoyage du worker impossible")

    def _cleanup(self) -> None:
        """Libère les ressources propres au worker (processus persistant, par exemple)."""

    def track_process(self, proc: subprocess.Popen) -> None:
        """Ajoute un processus au registre partagé pour que ``cancel()`` puisse l'arrêter."""
        with self._procs_lock:
            self._procs.add(proc)

    def untrack_process(self, proc: subprocess.Popen) -> None:
        """Retire un processus terminé du registre."""
        with self._procs_lock:
            self._procs.discard(proc)

    def stop_process(self, proc: subprocess.Popen) -> None:
        """Arrête un processus et son sous-arbre, puis le retire du registre."""
        try:
            if proc.poll() is None:
                _stop_and_reap(proc)
        finally:
            self.untrack_process(proc)

    # ── Annulation ───────────────────────────────────────────────────────
    def cancel(self) -> None:
        """Thread-safe : lève le drapeau et termine les processus enregistrés (kill après 2 s)."""
        self._cancel_flag.set()
        self._pause_gate.set()                 # une pause ne doit pas retarder l'annulation
        with self._procs_lock:
            procs = list(self._procs)
        if not procs:
            return

        def terminate() -> None:
            try:
                self._terminate(procs)
            except Exception:                # noqa: BLE001 - l'annulation ne doit jamais bloquer ni lever
                _log.exception("Arrêt des processus du worker impossible")

        threading.Thread(target=terminate, name="azimut-cancel", daemon=True).start()

    def is_cancelled(self) -> bool:
        return self._cancel_flag.is_set()

    def pause(self) -> None:
        """Suspend le lancement des prochains éléments ; ceux déjà en cours se terminent."""
        self._pause_gate.clear()

    def resume(self) -> None:
        self._pause_gate.set()

    def is_paused(self) -> bool:
        return not self._pause_gate.is_set()

    def wait_if_paused(self) -> None:
        """Bloque au point d'arrêt suivant, en restant annulable pendant la pause."""
        while not self._pause_gate.wait(0.1):
            self.check_cancelled()
        self.check_cancelled()

    def check_cancelled(self) -> None:
        if self._cancel_flag.is_set():
            raise CancelledError()

    @staticmethod
    def _terminate(procs: list[subprocess.Popen]) -> None:
        alive = [proc for proc in procs if _terminate_tree(proc)]
        if alive:
            timer = threading.Timer(_KILL_DELAY, _kill_tree, args=(alive,))
            timer.daemon = True
            timer.start()

    # ── Émission de signaux ──────────────────────────────────────────────
    def emit_progress(self, done: int, total: int, label: str = "", *,
                      force: bool = False) -> None:
        """Limité à ~10 émissions par seconde, sauf jalon explicite (``force``).

        Un worker qui reprojette ses phases sur une échelle globale peut terminer une
        phase à 35/100 : sans ``force``, le limiteur comparerait 35 à 100 et perdrait
        ce jalon, alors que la phase vient réellement de finir.
        """
        now = time.monotonic()
        with self._progress_lock:
            if not force and done < total and now - self._last_progress < _PROGRESS_INTERVAL:
                return
            self._last_progress = now
        self.progress.emit(int(done), int(total), label)

    def emit_status(self, text: str) -> None:
        self.status.emit(text)

    def emit_log(self, level: str, text: str) -> None:
        """Émet ``log`` ET écrit dans le logger Python."""
        if level not in LEVELS:
            level = "INFO"
        self._logger.log(_PY_LEVELS[level], "%s", text)
        self.log.emit(level, text)

    # ── Processus externes ───────────────────────────────────────────────
    def run_process(self, cmd: list[str], *, on_stdout_line: Callable[[str], None] | None = None,
                    timeout: float | None = None, cwd: Path | None = None,
                    env: dict[str, str] | None = None, nice: int | None = None,
                    stall_timeout: float | None = None, capture_stdout: bool = True,
                    activity: Callable[[], object] | None = None) -> ProcessResult:
        """Lance un processus (jamais via un shell) et attend sa fin.

        ``on_stdout_line`` est appelée dans le thread qui exécute ``run_process`` (donc celui du worker).
        Une exception levée par ce rappel (ex. ``CancelledError``) arrête le processus puis se propage.

        ``nice`` : priorité abaissée du processus (valeur Unix, ex. 10 ; « sous la normale » sous Windows).
        ``stall_timeout`` + ``activity`` : si la valeur renvoyée par ``activity()`` (sondée toutes les 0,1 s)
        ne change plus pendant ``stall_timeout`` secondes, le processus est arrêté (``stalled``).
        ``capture_stdout=False`` : stdout n'est pas conservé (seul ``on_stdout_line`` et le code de retour
        comptent) ; ``stdout`` vaut alors "" — utile pour un encodage bavard.
        """
        if self.is_cancelled():
            return ProcessResult(-1, "", "", cancelled=True)
        kwargs: dict = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
            if nice:
                kwargs["creationflags"] |= subprocess.BELOW_NORMAL_PRIORITY_CLASS
        else:
            kwargs["start_new_session"] = True               # groupe propre : l'annulation vise tout le sous-arbre
        args = [str(c) for c in cmd]
        try:
            proc = subprocess.Popen(
                args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                cwd=str(cwd) if cwd is not None else None, env=env, **kwargs)
        except OSError as e:
            message = f"Impossible de lancer « {args[0] if args else '?'} » : {e}"
            self.emit_log("ERR", message)
            return ProcessResult(-1, "", message)

        proctree.remember_group(proc)
        with self._procs_lock:
            self._procs.add(proc)
        if nice and sys.platform != "win32":
            try:                                         # relatif à notre propre priorité, borné à 19
                target = min(19, os.getpriority(os.PRIO_PROCESS, 0) + int(nice))
                os.setpriority(os.PRIO_PROCESS, proc.pid, target)
            except (OSError, AttributeError) as exc:
                _log.debug("Priorité %s non appliquée au processus %s : %s", nice, proc.pid, exc)
        readers: list[tuple[threading.Thread, object]] = []
        stop_event = threading.Event()
        try:
            if self.is_cancelled():                      # cancel() passé entre le contrôle et l'enregistrement
                self._terminate([proc])
            lines = _BoundedLineQueue(_QUEUE_MAX, _STDOUT_MAX)
            err_buf = bytearray()
            t_out = threading.Thread(target=_pump_stdout, args=(proc.stdout, lines), daemon=True,
                                     kwargs={"stop_event": stop_event})
            t_err = threading.Thread(target=_drain_stderr, args=(proc.stderr, err_buf), daemon=True)
            readers = [(t_out, proc.stdout), (t_err, proc.stderr)]
            t_out.start()
            t_err.start()

            out_lines: list[str] = []
            out_chars = 0
            overflow: list[str] = []

            def handle(line: str) -> None:
                nonlocal out_chars
                if capture_stdout:
                    out_chars += (len(line) + 1 if line.isascii() else _line_bytes(line))
                    if out_chars > _STDOUT_MAX:
                        overflow.append("sortie trop volumineuse")
                        return
                    out_lines.append(line)
                if on_stdout_line is not None:
                    on_stdout_line(line)

            deadline = None if timeout is None else time.monotonic() + timeout
            timed_out = False
            stalled = False
            stdout_done = False
            stdout_overflow = False
            last_key: object = _NOTHING
            last_change = time.monotonic()
            next_probe = last_change
            while True:
                if self.is_cancelled():
                    if proc.poll() is not None:
                        # Le leader est déjà sorti (souvent 0) mais un descendant peut tenir
                        # encore les tubes : signaler l'annulation et laisser le finally nettoyer.
                        return ProcessResult(-1, "", "", cancelled=True)
                    break
                item = _NOTHING
                if stdout_done:
                    # Le tube est fermé : plus rien ne peut arriver dans la file. Attendre le
                    # processus directement évite de perdre jusqu'à _POLL après une course.
                    try:
                        proc.wait(timeout=_POLL)
                    except subprocess.TimeoutExpired:
                        item = _NOTHING                  # processus encore en cours : on repollera
                else:
                    try:
                        item = lines.get(timeout=_POLL)
                    except queue.Empty:
                        item = _NOTHING
                if item is _LINE_OVERFLOW:
                    overflow.append("ligne trop longue")
                    stdout_overflow = True
                    break
                if item is None:
                    stdout_done = True
                elif item is not _NOTHING:
                    handle(item)
                    if overflow:
                        stdout_overflow = True
                        break
                if item is _NOTHING and proc.poll() is not None:
                    if proctree.tree_alive(proc):         # leader fini mais sous-arbre vivant
                        _stop_and_reap(proc)
                    t_out.join(1.0)                       # processus fini : dernières lignes
                    while True:
                        try:
                            rest = lines.get_nowait()
                        except queue.Empty:
                            break
                        if rest is _LINE_OVERFLOW:
                            overflow.append("ligne trop longue")
                            break
                        if rest is not None:
                            handle(rest)
                            if overflow:
                                break
                    if overflow:
                        stdout_overflow = True
                    break
                if stdout_done and proc.poll() is not None:
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    timed_out = True
                    break
                if stall_timeout is not None and activity is not None:
                    now = time.monotonic()
                    if now >= next_probe:
                        next_probe = now + _POLL
                        try:
                            key = activity()
                        except Exception:  # noqa: BLE001 - une sonde défaillante ne doit pas tuer le traitement
                            key = last_key
                        if key != last_key:
                            last_key, last_change = key, now
                        elif now - last_change >= stall_timeout:
                            timed_out = stalled = True
                            break
            if stdout_overflow:
                stop_event.set()                         # libère le lecteur bloqué sur la file pleine
                _stop_and_reap(proc)
            elif timed_out:
                _stop_and_reap(proc)
            t_err.join(2.0)
            t_out.join(1.0)
            returncode = proc.poll()
            if returncode is None:
                returncode = -9
            stderr = bytes(err_buf[-_STDERR_MAX:]).decode("utf-8", errors="replace")
            if stdout_overflow:
                reason = overflow[0] if overflow else "sortie trop volumineuse"
                message = f"Sortie du processus rejetée ({reason}) : la commande a été arrêtée."
                return ProcessResult(
                    returncode=-1,
                    stdout="",
                    stderr=(stderr + "\n" if stderr else "") + message,
                    timed_out=False,
                    cancelled=False,
                    stalled=False)
            out_lines.append("")
            stdout_text = "\n".join(out_lines)
            return ProcessResult(
                returncode=returncode,
                stdout=stdout_text,
                stderr=stderr,
                timed_out=timed_out,
                cancelled=self.is_cancelled() and not timed_out and returncode != 0,
                stalled=stalled)
        finally:
            stop_event.set()
            if proctree.tree_alive(proc):                # petit-fils encore vivant même leader terminé
                _stop_and_reap(proc)
            for thread, stream in readers or [(None, stream) for stream in (proc.stdout, proc.stderr)]:
                if thread is not None and thread.is_alive():
                    continue                             # close() attendrait le verrou tenu par readline()
                _close_quietly(stream)
            with self._procs_lock:
                self._procs.discard(proc)

    # ── Mémoire ──────────────────────────────────────────────────────────
    def wait_for_memory(self, threshold_pct: float = 75.0, reserve_pct: float = 20.0,
                        max_wait: float | None = _MEMORY_MAX_WAIT) -> None:
        """Attend que la pression mémoire redevienne raisonnable (annulable). Sans mesure possible : ne bloque pas.

        ``max_wait`` borne l'attente en secondes (par défaut 30 s ; ``None`` : illimité). Si la pression persiste
        au-delà, la garde est suspendue pour la suite du lot avec un avertissement, puis réarmée
        dès que la mémoire redevient disponible : une machine durablement chargée ne bloque
        jamais la tâche indéfiniment.
        """
        from azimut.core.sysinfo import memory_ok, memory_status
        # Les threads d'une même phase partagent le verrou : un seul attend et journalise,
        # les autres patientent puis voient l'attente résolue ou la garde suspendue.
        with self._memory_lock:
            warned = False
            deadline = None if max_wait is None else time.monotonic() + max(0.0, float(max_wait))
            while True:
                self.check_cancelled()
                status = memory_status()
                if memory_ok(status, threshold_pct, reserve_pct):
                    # Hystérésis : une seule mesure tout juste sous le seuil ne doit pas
                    # réarmer la garde et relancer une attente de 30 s à la prochaine oscillation.
                    if memory_ok(status, threshold_pct - 5.0, reserve_pct):
                        self._memory_waiver = False
                    return
                if self._memory_waiver:                       # pression chronique déjà signalée : ne pas réattendre
                    return
                if not warned and status is not None:
                    warned = True
                    self.emit_log("WARN", f"Pression mémoire : RAM utilisée {status.used_pct:.0f} %, disponible "
                                          f"{status.available_pct:.0f} % — attente avant le prochain fichier…")
                self.emit_status(self.tr("En attente de mémoire disponible…"))
                for _ in range(20):                           # ~2 s, interrompu dès l'annulation
                    self.check_cancelled()
                    time.sleep(_POLL)
                    if deadline is not None and time.monotonic() >= deadline:
                        break
                if deadline is not None and time.monotonic() >= deadline:
                    self._memory_waiver = True
                    detail = (f"RAM utilisée {status.used_pct:.0f} %, disponible {status.available_pct:.0f} %"
                              if status is not None else "mesure indisponible")
                    self.emit_log("WARN", f"Pression mémoire persistante ({detail}) : la garde est suspendue "
                                          f"jusqu'au retour à la normale, la tâche continue avec prudence.")
                    return

    # ── Parallélisme ─────────────────────────────────────────────────────
    def map_parallel(self, fn: Callable[[T], R], items: Sequence[T], *, workers: int = 4,
                     label: str = "", report_progress: bool = True,
                     progress_base: int = 0, progress_total: int | None = None,
                     on_result: Callable[[int, R | None], None] | None = None) -> list[R | None]:
        """Applique ``fn`` à chaque élément sur ``workers`` threads ; résultats dans l'ordre de ``items``.

        Une exception dans ``fn`` donne ``None`` + un WARN. L'annulation lève ``CancelledError`` :
        les tâches non démarrées sont abandonnées, celles en cours se terminent.
        ``report_progress=False`` : le pool n'émet pas son propre compteur (une tâche qui publie déjà
        une progression globale, comme Convert, ne doit pas voir la barre repartir de zéro).
        ``progress_base`` et ``progress_total`` permettent d'enchaîner plusieurs pools sur une même
        échelle : le second reprend après le premier au lieu de repartir de 0 avec un autre total.
        ``on_result(index, résultat)`` est appelé dans le thread appelant dès qu'un élément est
        terminé (échec compris, résultat ``None``), pour publier une progression ordonnée.

        La file est bornée à deux fois le nombre de threads : sur des centaines de milliers de
        fichiers, les tâches en attente et leurs objets Python ne s'accumulent pas en mémoire.
        """
        total = len(items)
        results: list = [None] * total
        if total == 0:
            return results
        self.check_cancelled()
        base = max(0, int(progress_base))
        span = base + total if progress_total is None else max(base + total, int(progress_total))
        if report_progress:
            self.emit_progress(base, span, label)
        pool_size = max(1, min(int(workers), total))
        window = pool_size * 2
        executor = ThreadPoolExecutor(max_workers=pool_size)
        done_count = 0
        failure_count = 0
        pending: dict = {}
        next_index = 0

        def submit_more() -> None:
            nonlocal next_index
            while next_index < total and len(pending) < window:
                # Copier le contexte propage notamment ``deferred_dir_sync()`` aux
                # threads du pool : leurs synchronisations sont regroupées avec le lot.
                context = copy_context()
                future = executor.submit(context.run, fn, items[next_index])
                pending[future] = next_index
                next_index += 1

        try:
            submit_more()
            while pending:
                self.check_cancelled()
                # ``wait`` rend la main dès qu'une tâche finit ou après un court délai pour
                # vérifier l'annulation ; seules ``window`` tâches sont soumises à la fois.
                finished, _ = wait(pending, timeout=_POLL, return_when=FIRST_COMPLETED)
                for fut in finished:
                    i = pending.pop(fut)
                    try:
                        results[i] = fut.result()
                    except CancelledError:
                        raise
                    except Exception as e:
                        failure_count += 1
                        if failure_count <= _FAILURE_LOG_LIMIT:
                            prefix = f"{label} : " if label else ""
                            self.emit_log("WARN", f"{prefix}élément {i + 1}/{total} en échec "
                                                  f"({type(e).__name__} : {e})")
                    done_count += 1
                    if report_progress:
                        self.emit_progress(base + done_count, span, label)
                    if on_result is not None:
                        on_result(i, results[i])
                submit_more()
        finally:
            executor.shutdown(wait=True, cancel_futures=True)
        if failure_count > _FAILURE_LOG_LIMIT:
            prefix = f"{label} : " if label else ""
            self.emit_log("WARN", f"{prefix}{failure_count - _FAILURE_LOG_LIMIT} autre(s) "
                                  f"élément(s) en échec non détaillé(s) "
                                  f"({failure_count} échec(s) au total)")
        return results
