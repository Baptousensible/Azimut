"""Régressions du lot S8 : socle système (processus, journaux, stockage, historique)."""
from __future__ import annotations

import contextlib
import logging
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import json
import ntpath
import queue
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import Qt

from azimut.core import crash, history, logs, proctree, storage as storage_mod, sysinfo
from azimut.core import system_accessibility as accessibility
from azimut.core import workers
from azimut.core.fsutil import atomic_write_text
from azimut.core.history import HistoryEntry, HistoryStore, render_summary_spec, translate_legacy_summary
from azimut.core.logs import get_logger
from azimut.core.prefs import Preferences
from azimut.core.storage import LocalJsonStorage
from azimut.core.workers import BaseWorker
from azimut.launcher import diagnostics


def _process_alive(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace").split()[2]
    except (OSError, IndexError):
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True
    return state != "Z"


def _wait_until(cond, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.05)
    return bool(cond())


# ── F1/F2 : taskkill Windows ─────────────────────────────────────────────
def test_taskkill_uses_absolute_system_tool(monkeypatch):
    calls = []

    class Proc:
        pid = 111

    fake = r"C:\Windows\System32\taskkill.exe"
    monkeypatch.setattr(proctree, "find_system_tool", lambda name: fake)
    monkeypatch.setattr(proctree.os, "path", ntpath)
    monkeypatch.setattr(proctree.subprocess, "run",
                        lambda args, **kwargs: calls.append(args) or subprocess.CompletedProcess(args, 0))
    assert proctree.taskkill(Proc(), force=True, is_windows=True) is True
    assert calls and os.path.isabs(calls[0][0])
    assert calls[0][0] == fake


def test_taskkill_returns_false_when_tool_missing(monkeypatch):
    class Proc:
        pid = 111

    monkeypatch.setattr(proctree, "find_system_tool", lambda name: None)
    monkeypatch.setattr(proctree.subprocess, "run",
                        lambda *a, **k: pytest.fail("taskkill ne doit pas être lancé sans outil"))
    assert proctree.taskkill(Proc(), force=True, is_windows=True) is False


def test_terminate_tree_windows_uses_force(monkeypatch):
    calls = []

    class Proc:
        pid = 112

        def poll(self):
            return None

    monkeypatch.setattr(proctree, "find_system_tool", lambda name: "/usr/bin/taskkill")
    monkeypatch.setattr(proctree.subprocess, "run",
                        lambda args, **kwargs: calls.append(args) or subprocess.CompletedProcess(args, 0))
    assert proctree.terminate_tree(Proc(), is_windows=True) is True
    assert calls[0] == ["/usr/bin/taskkill", "/T", "/F", "/PID", "112"]


# ── F3/F4 : expurgation des journaux ─────────────────────────────────────
@pytest.mark.parametrize("raw,forbidden", [
    (repr(r"C:\Users\jdupont\a.jpg"), "jdupont"),
    (r"\\serveur\jdupont\a.jpg", "jdupont"),
    (repr(r"\\serveur\jdupont\a.jpg"), "jdupont"),
    ("/home/jean/Dossier médical Dupont", "jean"),
    ("/home/jean/Photos de l'été/plage.jpg", "plage"),
    ("file:/home/jean/x.jpg", "jean"),
    ("file:///home/jean/x.jpg", "jean"),
    ("file://serveur/jean/x.jpg", "jean"),
    ("//serveur/jean/x.jpg", "jean"),
    (r"C:/Users/jdupont/a.jpg", "jdupont"),
    ("//serveur/jdupont/a.jpg", "jdupont"),
    ("/home/u/Photos de l'été/Dupont", "Dupont"),
    ("/home/u/Photos de l'été/Dupont", "été"),
])
def test_redact_log_hides_complex_paths(raw, forbidden):
    clean = diagnostics.redact_log(raw)
    assert forbidden not in clean
    assert "<chemin>" in clean


def test_redact_log_keeps_traceback_line_number():
    clean = diagnostics.redact_log('File "/home/u/x.py", line 42')
    assert clean == 'File "<chemin>", line 42'
    assert "home/u" not in clean


def test_redact_log_preserves_url_on_same_line():
    clean = diagnostics.redact_log("voir /home/jean/x.jpg puis https://example.com/a?x=1")
    assert "jean" not in clean
    assert "https://example.com/a?x=1" in clean


# ── F5 : document historique illisible et taille maximale ───────────────
def test_history_does_not_overwrite_unreadable_document(tmp_path, monkeypatch):
    store = LocalJsonStorage(tmp_path)
    path = store.path_for("history", "entries")
    path.parent.mkdir(parents=True, exist_ok=True)
    original = '{"entries": [{"module": "convert"'
    path.write_text(original, encoding="utf-8")
    hs = HistoryStore(store)
    hs.add(HistoryEntry(module="convert", action="Conversion", summary="test"))
    backups = sorted(path.parent.glob(path.name + ".corrupt*"))
    assert len(backups) == 1 and backups[0].read_text(encoding="utf-8") == original
    assert len(hs.recent()) == 1 and hs.recent()[0].summary == "test"

    original_clear = '{"entries": [{"module": "convert"}'
    path.write_text(original_clear, encoding="utf-8")
    hs.clear("convert")
    backups = sorted(path.parent.glob(path.name + ".corrupt*"))
    assert len(backups) == 2
    assert any(p.read_text(encoding="utf-8") == original_clear for p in backups)
    assert hs.recent() == []

    original_fail = '{"entries": ['
    path.write_text(original_fail, encoding="utf-8")
    monkeypatch.setattr(history.os, "replace",
                        lambda *a, **k: (_ for _ in ()).throw(PermissionError("verrouillé")))
    hs.add(HistoryEntry(module="convert", action="Conversion", summary="refusé"))
    assert path.read_text(encoding="utf-8") == original_fail
    hs.clear()
    assert path.read_text(encoding="utf-8") == original_fail
    assert len(sorted(path.parent.glob(path.name + ".corrupt*"))) == 2


@pytest.mark.parametrize("original", ['{"entries": {"module": "convert"}}', '{"autre": 1}'])
def test_history_quarantines_invalid_schema(tmp_path, original):
    store = LocalJsonStorage(tmp_path)
    path = store.path_for("history", "entries")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(original, encoding="utf-8")
    hs = HistoryStore(store)
    hs.add(HistoryEntry(module="convert", action="Conversion", summary="test"))
    backups = sorted(path.parent.glob(path.name + ".corrupt*"))
    assert len(backups) == 1 and backups[0].read_text(encoding="utf-8") == original
    assert len(hs.recent()) == 1 and hs.recent()[0].summary == "test"


def test_storage_save_rejects_oversized_document(tmp_path, monkeypatch):
    store = LocalJsonStorage(tmp_path)
    monkeypatch.setattr(storage_mod, "MAX_DOCUMENT_BYTES", 64)
    with pytest.raises(OSError):
        store.save("col", "big", {"data": "x" * 200})
    assert not store.path_for("col", "big").exists()


def test_storage_save_bounds_surrogate_document(tmp_path, monkeypatch):
    store = LocalJsonStorage(tmp_path)
    payload = {"data": "a\udcff"}
    written = len(json.dumps(payload, ensure_ascii=False).encode("utf-8", errors="backslashreplace"))
    monkeypatch.setattr(storage_mod, "MAX_DOCUMENT_BYTES", written - 1)
    with pytest.raises(OSError):
        store.save("col", "surrogate", payload)
    assert not store.path_for("col", "surrogate").exists()


# ── F6 : groupe POSIX visé même si le leader est déjà sorti ─────────────
@pytest.mark.skipif(sys.platform == "win32", reason="groupes de processus POSIX")
def test_terminate_tree_targets_saved_group_after_leader_exit():
    proc = subprocess.Popen(
        ["sh", "-c", "sleep 30 & echo $!; exit 0"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, start_new_session=True)
    child = 0
    try:
        proc._azimut_pgid = proc.pid
        child = int(proc.stdout.readline().strip())
        proc.wait(timeout=3)
        assert proctree.tree_alive(proc)
        assert proctree.terminate_tree(proc, is_windows=False) is True
        assert _wait_until(lambda: not _process_alive(child)), "le groupe mémorisé n'a pas été visé"
    finally:
        if child:
            with contextlib.suppress(OSError):
                os.kill(child, 9)


@pytest.mark.skipif(sys.platform == "win32", reason="groupes de processus POSIX")
def test_run_process_cleans_leftover_group_after_leader_exit(qapp):
    result = BaseWorker().run_process(["sh", "-c", "sleep 30 & echo $!; exit 0"], timeout=10)
    assert result.returncode == 0
    child = int(result.stdout.strip())
    assert _wait_until(lambda: not _process_alive(child)), "le petit-fils survit à run_process"
    assert result.stderr == ""


@pytest.mark.skipif(sys.platform == "win32", reason="groupes de processus POSIX")
def test_bounded_line_queue_limits_lines_and_bytes():
    q = workers._BoundedLineQueue(max_lines=10, max_bytes=10)
    q.put("123456")
    with pytest.raises(queue.Full):
        q.put("abc", timeout=0.05)
    assert q.get_nowait() == "123456"
    q.put("abc", timeout=0.1)
    q2 = workers._BoundedLineQueue(max_lines=2, max_bytes=100)
    q2.put("a")
    q2.put("b")
    with pytest.raises(queue.Full):
        q2.put("c", timeout=0.05)


@pytest.mark.skipif(sys.platform == "win32", reason="groupes de processus POSIX")
def test_run_process_cancel_after_leader_exit_returns_cancelled(qapp):
    worker = BaseWorker()
    cancelled_once = []

    def on_line(_line: str) -> None:
        if not cancelled_once:
            for proc in tuple(worker._procs):
                if proc.poll() is not None:
                    cancelled_once.append(True)
                    worker.cancel()
                    break

    started = time.monotonic()
    result = worker.run_process(["sh", "-c", "yes & exit 0"], on_stdout_line=on_line,
                                capture_stdout=False, timeout=15)
    assert time.monotonic() - started < 6
    assert cancelled_once, "le leader n'a pas été vu sorti avant l'annulation"
    assert result.returncode == -1 and result.cancelled is True
    assert worker._procs == set()


# ── F7/F12 : caractères spéciaux et forge de lignes de journal ──────────
def test_logs_escape_surrogates_and_newlines(tmp_path, monkeypatch):
    logger = logging.getLogger("azimut")
    previous = list(logger.handlers)
    for handler in previous:
        logger.removeHandler(handler)
    monkeypatch.setattr(logs, "user_log_dir", lambda: tmp_path)
    try:
        path = logs.setup_logging()
        get_logger("s8").warning("a\udcff")
        get_logger("s8").warning("ligne1\nligne2")
        for handler in list(logger.handlers):
            handler.flush()
        get_logger("s8").error("erreur\nforge", exc_info=RuntimeError("trace\npirate"))
        for handler in list(logger.handlers):
            handler.flush()
        text = path.read_text(encoding="utf-8")
        assert "\\udcff" in text
        assert "ligne1\\nligne2" in text
        assert "erreur\\nforge" in text and "trace\\npirate" in text
        assert "ligne2" not in [line.split()[-1] for line in text.splitlines()]
    finally:
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()
        for handler in previous:
            logger.addHandler(handler)


def test_prefs_and_atomic_write_escape_surrogates(tmp_path, qapp):
    prefs = Preferences(tmp_path / "prefs.json")
    prefs.set("last_dir", "a\udcff")
    assert json.loads((tmp_path / "prefs.json").read_text(encoding="utf-8"))["last_dir"]
    target = tmp_path / "text.txt"
    atomic_write_text(target, "a\udcff")
    assert "\\udcff" in target.read_text(encoding="utf-8")


# ── F8/F15 : résumé et entrée historique robustes ───────────────────────
def test_render_summary_spec_keeps_braces_inside_parameter_value(qapp):
    spec = {"context": "ModuleWindow", "parts": [["Échec : {reason}", {"reason": "{id}.jpg"}]]}
    assert render_summary_spec(spec) == "Échec : {id}.jpg"


def test_history_entry_ignores_overflow_numbers():
    assert history._entry_from_dict(
        {"module": "convert", "action": "Conversion", "summary": "ok", "ok": 1e999}) is None


# ── F9 : dossier de journaux impossible à créer ──────────────────────────
def test_setup_logging_falls_back_when_user_log_dir_raises(tmp_path, monkeypatch):
    logger = logging.getLogger("azimut")
    previous = list(logger.handlers)
    for handler in previous:
        logger.removeHandler(handler)
    fallback = tmp_path / "fallback.log"

    def refuse():
        raise OSError("dossier refusé")

    monkeypatch.setattr(logs, "user_log_dir", refuse)
    monkeypatch.setattr(logs, "_fallback_log_path", lambda: fallback)
    try:
        assert logs.setup_logging() == fallback
        get_logger("s8").error("journal de secours")
        for handler in list(logger.handlers):
            handler.flush()
        assert "journal de secours" in fallback.read_text(encoding="utf-8")
    finally:
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()
        for handler in previous:
            logger.addHandler(handler)


@pytest.mark.skipif(os.name != "posix", reason="modes POSIX")
def test_setup_logging_fallback_keeps_shared_parent_mode(tmp_path, monkeypatch):
    logger = logging.getLogger("azimut")
    previous = list(logger.handlers)
    for handler in previous:
        logger.removeHandler(handler)
    shared = tmp_path / "partage"
    shared.mkdir()
    os.chmod(shared, 0o755)
    fallback = shared / "azimut.log"
    monkeypatch.setattr(logs, "user_log_dir", lambda: (_ for _ in ()).throw(OSError("refusé")))
    monkeypatch.setattr(logs, "_fallback_log_path", lambda: fallback)
    try:
        assert logs.setup_logging() == fallback
        assert (shared.stat().st_mode & 0o777) == 0o755
    finally:
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()
        for handler in previous:
            logger.addHandler(handler)


def test_setup_logging_retries_primary_after_fallback(tmp_path, monkeypatch):
    logger = logging.getLogger("azimut")
    previous = list(logger.handlers)
    for handler in previous:
        logger.removeHandler(handler)
    main_dir = tmp_path / "principal"
    primary = main_dir / "azimut.log"
    fallback = tmp_path / "fallback.log"
    real_prepare = logs._prepare_private_dir
    monkeypatch.setattr(logs, "user_log_dir", lambda: main_dir)
    monkeypatch.setattr(logs, "_fallback_log_path", lambda: fallback)
    monkeypatch.setattr(logs, "_prepare_private_dir",
                        lambda _directory: (_ for _ in ()).throw(OSError("refus temporaire")))
    try:
        assert logs.setup_logging() == fallback
        monkeypatch.setattr(logs, "_prepare_private_dir", real_prepare)
        assert logs.setup_logging() == primary
        assert primary.exists()
    finally:
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()
        for handler in previous:
            logger.addHandler(handler)


def test_logs_rotation_moves_backups_normally(tmp_path, monkeypatch):
    logger = logging.getLogger("azimut")
    previous = list(logger.handlers)
    for handler in previous:
        logger.removeHandler(handler)
    monkeypatch.setattr(logs, "user_log_dir", lambda: tmp_path)
    try:
        path = logs.setup_logging()
        get_logger("s8").warning("premiere %s", "x" * 1_100_000)
        get_logger("s8").warning("seconde ligne")
        for handler in list(logger.handlers):
            handler.flush()
        assert "seconde ligne" in path.read_text(encoding="utf-8")
        assert "premiere" in (tmp_path / "azimut.log.1").read_text(encoding="utf-8")
    finally:
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()
        for handler in previous:
            logger.addHandler(handler)


def test_logs_rotation_keeps_backups_when_rename_fails(tmp_path, monkeypatch):
    logger = logging.getLogger("azimut")
    previous = list(logger.handlers)
    for handler in previous:
        logger.removeHandler(handler)
    monkeypatch.setattr(logs, "user_log_dir", lambda: tmp_path)
    try:
        path = logs.setup_logging()
        backups = [tmp_path / f"azimut.log.{i}" for i in (1, 2, 3)]
        for i, backup in enumerate(backups, start=1):
            backup.write_text(f"sauvegarde {i}\n", encoding="utf-8")
        real_rename = os.rename

        def refuse_base_rename(src, dst, *args, **kwargs):
            if os.path.abspath(str(src)) == os.path.abspath(str(path)) or str(dst).endswith(".probe"):
                raise PermissionError("journal tenu par un autre processus")
            return real_rename(src, dst, *args, **kwargs)

        monkeypatch.setattr(logs.os, "rename", refuse_base_rename)
        get_logger("s8").warning("%s", "x" * 1_100_000)
        get_logger("s8").warning("nouvelle ligne après rotation refusée")
        for handler in list(logger.handlers):
            handler.flush()
        assert [b.read_text(encoding="utf-8") for b in backups] == [
            "sauvegarde 1\n", "sauvegarde 2\n", "sauvegarde 3\n"]
        text = path.read_text(encoding="utf-8")
        assert "nouvelle ligne après rotation refusée" in text
    finally:
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()
        for handler in previous:
            logger.addHandler(handler)


def test_logs_rotation_keeps_backups_when_backup_locked(tmp_path, monkeypatch):
    logger = logging.getLogger("azimut")
    previous = list(logger.handlers)
    for handler in previous:
        logger.removeHandler(handler)
    monkeypatch.setattr(logs, "user_log_dir", lambda: tmp_path)
    try:
        path = logs.setup_logging()
        backups = [tmp_path / f"azimut.log.{i}" for i in (1, 2, 3)]
        for i, backup in enumerate(backups, start=1):
            backup.write_text(f"sauvegarde {i}\n", encoding="utf-8")
        real_rename = os.rename
        locked = os.path.abspath(str(backups[0]))

        def refuse_backup_rename(src, dst, *args, **kwargs):
            if os.path.abspath(str(src)) == locked:
                raise PermissionError("sauvegarde tenue par un autre processus")
            return real_rename(src, dst, *args, **kwargs)

        monkeypatch.setattr(logs.os, "rename", refuse_backup_rename)
        get_logger("s8").warning("%s", "x" * 1_100_000)
        get_logger("s8").warning("nouvelle ligne après rotation refusée")
        for handler in list(logger.handlers):
            handler.flush()
        assert [b.read_text(encoding="utf-8") for b in backups] == [
            "sauvegarde 1\n", "sauvegarde 2\n", "sauvegarde 3\n"]
        assert "nouvelle ligne après rotation refusée" in path.read_text(encoding="utf-8")
    finally:
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()
        for handler in previous:
            logger.addHandler(handler)


# ── F10 : dialogue de crash hors fil graphique ───────────────────────────
def test_crash_dialog_skipped_outside_gui_thread(monkeypatch):
    shown = []
    app = SimpleNamespace(thread=lambda: object())
    monkeypatch.setattr(crash.QApplication, "instance", staticmethod(lambda: app))
    monkeypatch.setattr(crash, "QThread", SimpleNamespace(currentThread=lambda: object()))
    monkeypatch.setattr(crash, "QMessageBox", lambda *a, **k: shown.append(True))
    monkeypatch.setattr(crash, "_dialog_open", False)
    crash._show_dialog(RuntimeError, RuntimeError("boum"), None)
    assert shown == [] and crash._dialog_open is False


# ── F13/F14 : sondes système tolérantes ─────────────────────────────────
def test_sysinfo_psutil_failure_returns_none(monkeypatch):
    module = SimpleNamespace(virtual_memory=lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setitem(sys.modules, "psutil", module)
    assert sysinfo._via_psutil() is None


def test_kde_accessibility_bad_encoding_returns_none(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    config = tmp_path / ".config" / "kdeglobals"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_bytes(b"[KDE]\nAnimationDurationFactor=\xff\n[General]\nColorScheme=\xff\n")
    assert accessibility._kde_animations_disabled() is None
    assert accessibility._kde_color_scheme() is None
    assert accessibility._kde_high_contrast() is None


# ── P1 : traduction d'un résumé à nombreuses clauses ────────────────────
def test_translate_legacy_summary_ten_clauses_stays_bounded(qapp, monkeypatch):
    original = history._translate_localized_text
    calls = 0

    def counting(text, depth):
        nonlocal calls
        calls += 1
        return original(text, depth)

    clause = ("12 konvertiert, 1 kopiert, 0 Quelle(n) behalten, 0 bereits konvertiert, "
              "0 nicht unterstützt, 0 Fehler; Gewinn: 10 Mo ; übersprungene Audiotitel: 2")
    monkeypatch.setattr(history, "_translate_localized_text", counting)
    result = translate_legacy_summary(" · ".join([clause] * 10))
    assert result
    assert calls < 100


# ── P2 : annulation non bloquante ───────────────────────────────────────
def test_cancel_returns_quickly_when_taskkill_is_slow(qapp, monkeypatch):
    finished = []

    class Proc:
        pid = 333

        def poll(self):
            return None

        def terminate(self):
            pass

    def slow_taskkill(args, **kwargs):
        time.sleep(1.0)
        finished.append(True)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(proctree, "find_system_tool", lambda name: "/usr/bin/taskkill")
    monkeypatch.setattr(proctree.subprocess, "run", slow_taskkill)
    monkeypatch.setattr(workers, "_IS_WINDOWS", True)
    monkeypatch.setattr(workers, "_kill_tree", lambda procs: None)
    worker = BaseWorker()
    with worker._procs_lock:
        worker._procs.add(Proc())
    started = time.monotonic()
    worker.cancel()
    elapsed = time.monotonic() - started
    assert elapsed < 0.2
    assert _wait_until(lambda: bool(finished), timeout=3)


# ── P4 : journal des échecs plafonné ────────────────────────────────────
def test_map_parallel_caps_failure_logs(qapp):
    def fail(_x: int) -> int:
        raise ValueError("panne")

    worker = BaseWorker()
    seen = []
    worker.log.connect(lambda level, text: seen.append((level, text)),
                       Qt.ConnectionType.DirectConnection)
    assert worker.map_parallel(fail, list(range(1000)), workers=8, label="Calcul") == [None] * 1000
    warns = [text for level, text in seen if level == "WARN"]
    assert len(warns) == 101 and "900" in warns[-1]


def test_run_process_stdout_cap_counts_utf8_bytes(qapp, monkeypatch):
    monkeypatch.setattr(workers, "_STDOUT_MAX", 20)
    worker = BaseWorker()
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    code = "import time; print('é' * 11, flush=True); time.sleep(30)"
    result = worker.run_process([sys.executable, "-c", code], timeout=6, env=env)
    assert result.returncode == -1 and "trop volumineuse" in result.stderr.lower()
    assert worker._procs == set()


# ── P3 : attente mémoire bornée par défaut ───────────────────────────────
def test_wait_for_memory_default_is_bounded(qapp, monkeypatch):
    class Clock:
        ticks = 0

        def monotonic(self):
            return self.ticks / 10.0

        def sleep(self, seconds):
            self.ticks += max(1, round(seconds * 10))

    clock = Clock()
    warnings = []

    class Recorder:
        def __init__(self, worker):
            worker.log.connect(lambda level, text: warnings.append((level, text)),
                               Qt.ConnectionType.DirectConnection)

    monkeypatch.setattr(workers, "time", clock)
    monkeypatch.setattr(sysinfo, "memory_status",
                        lambda: sysinfo.MemoryStatus(90.0, 10.0))
    worker = BaseWorker()
    Recorder(worker)
    worker.wait_for_memory()
    assert any("persistante" in text for level, text in warnings if level == "WARN")
    assert clock.ticks / 10.0 <= workers._MEMORY_MAX_WAIT + 0.5


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO POSIX")
def test_setup_logging_refuses_fifo_primary_and_uses_fallback(tmp_path, monkeypatch):
    logger = logging.getLogger("azimut")
    previous = list(logger.handlers)
    for handler in previous:
        logger.removeHandler(handler)
    main_dir = tmp_path / "principal"
    main_dir.mkdir()
    os.mkfifo(main_dir / "azimut.log")
    fallback = tmp_path / "fallback.log"
    monkeypatch.setattr(logs, "user_log_dir", lambda: main_dir)
    monkeypatch.setattr(logs, "_fallback_log_path", lambda: fallback)
    try:
        assert logs.setup_logging() == fallback
        get_logger("s8").error("via secours")
        for handler in list(logger.handlers):
            handler.flush()
        assert "via secours" in fallback.read_text(encoding="utf-8")
    finally:
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()
        for handler in previous:
            logger.addHandler(handler)


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="O_NOFOLLOW POSIX")
def test_rotating_handler_refuses_symlink_at_secure_open(tmp_path):
    real = tmp_path / "real.log"
    real.write_text("intact", encoding="utf-8")
    link = tmp_path / "azimut.log"
    try:
        link.symlink_to(real)
    except OSError:
        pytest.skip("liens symboliques indisponibles")
    with pytest.raises(OSError):
        logs._SafeRotatingHandler(link, maxBytes=100, backupCount=1, encoding="utf-8")
    assert real.read_text(encoding="utf-8") == "intact"
