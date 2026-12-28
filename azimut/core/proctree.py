"""Arrêt sûr des sous-arbres de processus (groupes POSIX, ``taskkill /T`` sous Windows).

Un script ou un wrapper qui lance le vrai outil laisse sinon son petit-fils vivant.
Toutes les sondes, les aperçus et les workers passent par ces primitives : le groupe
POSIX est visé (SIGTERM puis SIGKILL) et Windows utilise ``taskkill /T`` pour couvrir
tout le sous-arbre.

Sous POSIX, la fin du *groupe* est attendue, pas seulement celle du processus leader :
un petit-fils qui ignore SIGTERM survit à la sortie du wrapper. Le groupe est mémorisé
sur l'objet ``Popen`` avant tout signal, car ``os.getpgid`` échoue une fois le leader
récolté.
"""
from __future__ import annotations

import errno
import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterable

from azimut.core.logs import get_logger
from azimut.core.system_tools import find_system_tool

log = get_logger("proctree")
IS_WINDOWS = sys.platform == "win32"
TASKKILL_TIMEOUT = 5.0
KILL_GRACE = 1.0
_POLL_STEP = 0.05                     # pas de sondage du groupe en attendant sa fin


def _no_window_kwargs(is_windows: bool) -> dict[str, object]:
    """``CREATE_NO_WINDOW`` uniquement quand il existe réellement (Windows)."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if is_windows else 0
    return {"creationflags": flags} if flags else {}


def remember_group(proc: subprocess.Popen) -> None:
    """Mémorise le groupe POSIX du sous-arbre juste après ``Popen(start_new_session=True)``."""
    if os.name != "posix":
        return
    try:
        proc._azimut_pgid = proc.pid        # type: ignore[attr-defined]
    except (AttributeError, TypeError) as exc:
        log.debug("Groupe du processus %s non mémorisable : %s", getattr(proc, "pid", "?"), exc)


def _group_of(proc: subprocess.Popen) -> int | None:
    """Groupe POSIX du sous-arbre, mémorisé sur ``proc`` dès qu'il est connu.

    Ne demande jamais le groupe d'un PID déjà récolté : le numéro pourrait être réutilisé
    par un processus sans rapport. Le groupe enregistré reste la seule voie vers les
    petits-fils quand le leader est déjà mort.
    """
    pgid = getattr(proc, "_azimut_pgid", None)
    if isinstance(pgid, int) and pgid > 1:
        return pgid
    try:
        if proc.poll() is not None:
            return None
        pgid = os.getpgid(proc.pid)
    except (OSError, AttributeError, ValueError):
        return None
    if not isinstance(pgid, int) or pgid <= 1:
        return None
    try:
        own_pgid = os.getpgrp()
    except (OSError, AttributeError):
        own_pgid = None
    if pgid == own_pgid:
        return None                         # ne jamais viser le groupe du processus appelant
    try:
        proc._azimut_pgid = pgid            # type: ignore[attr-defined]
    except (AttributeError, TypeError) as exc:
        log.debug("Groupe %s non mémorisable sur le processus %s : %s", pgid, proc.pid, exc)
    return pgid


def _group_alive(pgid: int) -> bool:
    """Vrai s'il reste au moins un processus dans le groupe ``pgid``."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except OSError as exc:
        return getattr(exc, "errno", None) == errno.EPERM
    return True


def _wait_tree_end(proc: subprocess.Popen, pgid: int | None, delay: float) -> bool:
    """Attend (au plus ``delay`` s) la fin du leader ET du groupe ; True s'ils ont disparu."""
    deadline = time.monotonic() + max(0.0, float(delay))
    reaped = proc.poll() is not None
    while True:
        if not reaped:
            remaining = deadline - time.monotonic()
            timeout = max(0.0, min(_POLL_STEP, remaining)) if remaining > 0 else 0.0
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                reaped = False
            except (OSError, ValueError, AttributeError):
                reaped = proc.poll() is not None
            else:
                reaped = True
        if reaped and (pgid is None or not _group_alive(pgid)):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        if reaped:
            time.sleep(min(_POLL_STEP, remaining))


def tree_alive(proc: subprocess.Popen) -> bool:
    """Vrai si le processus ou un membre de son groupe POSIX mémorisé vit encore."""
    if proc.poll() is None:
        return True
    pgid = getattr(proc, "_azimut_pgid", None)
    return isinstance(pgid, int) and pgid > 1 and _group_alive(pgid)


def taskkill(proc: subprocess.Popen, *, force: bool,
             is_windows: bool = IS_WINDOWS, timeout: float = TASKKILL_TIMEOUT) -> bool:
    """Tue le sous-arbre Windows (``taskkill /T``) ; True si la commande a réussi."""
    exe = find_system_tool("taskkill")
    if exe is None:
        log.debug("taskkill introuvable pour le processus %s", proc.pid)
        return False
    args = [exe, "/T", "/PID", str(proc.pid)]
    if force:
        args.insert(2, "/F")
    try:
        result = subprocess.run(
            args, timeout=timeout, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            check=False, **_no_window_kwargs(is_windows))
    except (OSError, subprocess.SubprocessError) as exc:
        log.debug("taskkill a échoué pour le processus %s : %s", proc.pid, exc)
        return False
    return getattr(result, "returncode", 0) == 0


def terminate_tree(proc: subprocess.Popen, *, is_windows: bool = IS_WINDOWS) -> bool:
    """Arrêt du sous-arbre : SIGTERM au groupe (POSIX), ``taskkill /T /F`` (Windows).

    Sous POSIX, le groupe mémorisé est visé même si le leader est déjà terminé.
    False si le processus et son groupe sont déjà terminés.
    """
    if is_windows:
        if proc.poll() is not None:
            return False
        if taskkill(proc, force=True, is_windows=True):
            return True
        try:
            proc.terminate()
        except OSError:
            return False
        return True
    pgid = _group_of(proc)
    if pgid is not None:
        try:
            os.killpg(pgid, signal.SIGTERM)       # petit-fils d'un script compris
            return True
        except OSError as exc:                   # groupe déjà disparu : viser le processus
            log.debug("SIGTERM au groupe impossible (groupe déjà disparu ?) : %s", exc)
    if proc.poll() is not None:
        return False
    try:
        proc.terminate()
    except OSError:
        return False
    return True


def kill_tree(procs: Iterable[subprocess.Popen], *, is_windows: bool = IS_WINDOWS) -> None:
    """Tue les sous-arbres sans attendre (SIGKILL au groupe ou ``taskkill /T /F``).

    Sous POSIX, le groupe mémorisé est visé même si le leader est déjà terminé : ses
    petits-fils peuvent encore être vivants.
    """
    for proc in procs:
        if is_windows:
            if proc.poll() is not None:
                continue
            killed = taskkill(proc, force=True, is_windows=is_windows)
            if not killed:
                try:
                    proc.kill()
                except OSError as exc:
                    log.debug("kill() impossible (processus déjà terminé ?) : %s", exc)
            continue
        killed = False
        pgid = _group_of(proc)
        if pgid is not None:
            try:
                os.killpg(pgid, signal.SIGKILL)
                killed = True
            except OSError as exc:
                log.debug("SIGKILL au groupe impossible (groupe déjà disparu ?) : %s", exc)
        if not killed and proc.poll() is None:
            try:
                proc.kill()
            except OSError as exc:
                log.debug("kill() impossible (processus déjà terminé ?) : %s", exc)


def stop_and_reap(proc: subprocess.Popen, *, is_windows: bool = IS_WINDOWS,
                  kill_delay: float = 2.0, wait_after_kill: float = 5.0) -> None:
    """SIGTERM au groupe, puis SIGKILL après ``kill_delay`` s, puis attend la fin du groupe.

    La fin attendue est celle de tout le sous-arbre : si le wrapper meurt sur SIGTERM mais
    qu'un petit-fils l'ignore, le groupe enregistré est visé par SIGKILL après ``kill_delay``.
    """
    if is_windows:
        terminate_tree(proc, is_windows=True)
        try:
            proc.wait(timeout=kill_delay)
        except subprocess.TimeoutExpired:
            kill_tree([proc], is_windows=True)
            try:
                proc.wait(timeout=wait_after_kill)
            except subprocess.TimeoutExpired:
                log.warning("Processus %s toujours vivant après SIGKILL", proc.pid)
        return
    pgid = _group_of(proc)
    terminate_tree(proc, is_windows=False)
    if _wait_tree_end(proc, pgid, kill_delay):
        return
    kill_tree([proc], is_windows=False)
    if not _wait_tree_end(proc, pgid, wait_after_kill):
        log.warning("Processus %s toujours vivant après SIGKILL", proc.pid)


def kill_process_tree(proc: subprocess.Popen, *, is_windows: bool = IS_WINDOWS,
                      grace: float = KILL_GRACE, taskkill_timeout: float = TASKKILL_TIMEOUT) -> None:
    """Arrête une sonde ou un outil d'aperçu, petit-fils compris, sans attendre son délai.

    POSIX : SIGTERM au groupe, attente de la fin du groupe pendant ``grace``, puis SIGKILL
    au groupe (même si le leader est déjà mort) et repli ``kill()``.
    Windows : ``taskkill /T /F``, attente ``grace``, puis repli ``kill()``.
    """
    if is_windows:
        if proc.poll() is not None:
            return
        taskkill(proc, force=True, is_windows=is_windows, timeout=taskkill_timeout)
        try:
            proc.wait(timeout=grace)
            return
        except subprocess.TimeoutExpired as exc:
            log.debug("Le processus %s ignore taskkill : %s", proc.pid, exc)
        try:
            proc.kill()
        except OSError as exc:
            log.debug("kill() impossible après taskkill (%s) : %s", proc.pid, exc)
        return
    pgid = _group_of(proc)
    if pgid is None:
        if proc.poll() is not None:
            return
        try:
            proc.kill()
        except OSError as exc:
            log.debug("kill() impossible (%s) : %s", proc.pid, exc)
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except OSError as exc:
        log.debug("SIGTERM au groupe impossible (%s) : %s", proc.pid, exc)
        if proc.poll() is not None:
            return
    if _wait_tree_end(proc, pgid, grace):
        return
    try:
        os.killpg(pgid, signal.SIGKILL)
        return
    except OSError as exc:
        log.debug("SIGKILL au groupe impossible (%s) : %s", proc.pid, exc)
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError as exc:
            log.debug("kill() impossible après le groupe (%s) : %s", proc.pid, exc)
