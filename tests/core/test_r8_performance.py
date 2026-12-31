"""Non-régressions R8 : attentes de processus, fsync, verrous, traduction et parcours."""
from __future__ import annotations

import errno
import json
import os
from contextlib import nullcontext
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from azimut.core import fsutil
from azimut.core import history as history_mod
from azimut.core import storage as storage_mod
from azimut.core import workers
from azimut.core.fsutil import document_lock
from azimut.core.history import HistoryEntry, HistoryStore
from azimut.core.storage import LocalJsonStorage
from azimut.core.workers import BaseWorker


# ── P1 : attente du processus une fois stdout fermé ────────────────────────
def test_run_process_does_not_wait_poll_after_stdout_closes(qapp, monkeypatch):
    monkeypatch.setattr(workers, "_POLL", 1.0)
    worker = BaseWorker()
    code = "import os, time; os.close(1); time.sleep(0.05)"
    started = time.monotonic()
    result = worker.run_process([sys.executable, "-c", code], timeout=5)
    elapsed = time.monotonic() - started
    assert result.returncode == 0 and not result.timed_out and not result.cancelled
    assert elapsed < 0.8


# ── P2 : fsync source différé dans un lot ───────────────────────────────────
def test_deferred_dir_sync_batches_source_syncs(tmp_path, monkeypatch):
    calls: list[Path] = []
    monkeypatch.setattr(fsutil, "_fsync_dir", lambda directory: calls.append(Path(directory)))
    with fsutil.deferred_dir_sync():
        for i in range(100):
            src = tmp_path / f"src-{i}.bin"
            src.write_bytes(b"x")
            fsutil.move_no_replace(src, tmp_path / f"dst-{i}.bin")
    assert len(calls) == 101

    calls.clear()
    with fsutil.deferred_dir_sync():
        for i in range(100):
            part = tmp_path / f"part-{i}.bin"
            part.write_bytes(b"x")
            fsutil.publish_no_replace(part, tmp_path / f"out-{i}.bin")
    assert len(calls) == 101

    calls.clear()
    with pytest.raises(RuntimeError):
        with fsutil.deferred_dir_sync():
            src = tmp_path / "rollback-src.bin"
            src.write_bytes(b"x")
            fsutil.move_no_replace(src, tmp_path / "rollback-dst.bin")
            raise RuntimeError("annulation après un déplacement")
    assert len(calls) == 2                     # destination immédiate + source en sortie de lot


def test_deferred_dir_sync_groups_multiple_dirs_and_nested_contexts(tmp_path, monkeypatch):
    calls: list[Path] = []
    monkeypatch.setattr(fsutil, "_fsync_dir", lambda directory: calls.append(Path(directory)))
    for name in ("a", "b", "c"):
        (tmp_path / name).mkdir()
    with fsutil.deferred_dir_sync():
        for src_dir in ("a", "a", "b"):
            src = tmp_path / src_dir / f"f-{len(calls)}-{src_dir}.bin"
            src.write_bytes(b"x")
            fsutil.move_no_replace(src, tmp_path / "c" / f"out-{src.name}")
        with fsutil.deferred_dir_sync():
            src = tmp_path / "a" / "nested.bin"
            src.write_bytes(b"x")
            fsutil.move_no_replace(src, tmp_path / "c" / "nested.bin")
    assert len(calls) == 6          # 4 destinations + sources a et b une seule fois


def test_deferred_dir_sync_crosses_map_parallel_threads(tmp_path, monkeypatch, qapp):
    calls: list[Path] = []
    monkeypatch.setattr(fsutil, "_fsync_dir", lambda directory: calls.append(Path(directory)))
    worker = BaseWorker()

    def move(i: int) -> int:
        src = tmp_path / f"parallel-src-{i}.bin"
        src.write_bytes(b"x")
        fsutil.move_no_replace(src, tmp_path / f"parallel-dst-{i}.bin")
        return i

    with fsutil.deferred_dir_sync():
        assert worker.map_parallel(move, list(range(20)), workers=4, report_progress=False) == list(range(20))
    assert len(calls) == 21         # 20 destinations + une seule source


def test_publish_no_replace_fallback_syncs_source_directory(tmp_path, monkeypatch):
    source_dir = tmp_path / "a"
    target_dir = tmp_path / "b"
    source_dir.mkdir()
    target_dir.mkdir()
    part = source_dir / "part.bin"
    part.write_bytes(b"payload")
    target = target_dir / "out.bin"
    monkeypatch.setattr(fsutil.os, "link",
                        lambda *_a, **_k: (_ for _ in ()).throw(OSError(errno.EPERM, "liens indisponibles")))
    calls: list[Path] = []
    monkeypatch.setattr(fsutil, "_fsync_dir", lambda directory: calls.append(Path(directory)))
    with fsutil.deferred_dir_sync():
        assert fsutil.publish_no_replace(part, target) == target
    assert target.read_bytes() == b"payload"
    assert calls == [target_dir, source_dir]


# ── N1 : synchronisation périodique pendant la copie ───────────────────────
def test_copy_to_claimed_syncs_periodically_and_keeps_final_fsync(tmp_path, monkeypatch):
    src = tmp_path / "src.bin"
    src.write_bytes(b"x" * 10)
    dst = tmp_path / "dst.bin"
    monkeypatch.setattr(fsutil, "COPY_BLOCK_BYTES", 4)
    monkeypatch.setattr(fsutil, "COPY_SYNC_BYTES", 4)
    monkeypatch.setattr(fsutil, "_fsync_dir", lambda _directory: None)
    calls: list[str] = []
    monkeypatch.setattr(fsutil.os, "fdatasync", lambda fd: calls.append("fdatasync"), raising=False)
    monkeypatch.setattr(fsutil.os, "fsync", lambda fd: calls.append("fsync"))
    fsutil._copy_to_claimed(src, dst)
    assert calls.count("fdatasync") == 2
    assert calls.count("fsync") == 1
    assert dst.read_bytes() == b"x" * 10


def test_publish_no_replace_cancel_stops_cross_volume_copy(tmp_path, monkeypatch):
    part = tmp_path / "part.bin"
    part.write_bytes(b"payload" * 100)
    target = tmp_path / "out.bin"
    real_link, real_replace = os.link, os.replace
    real_copy = fsutil.shutil.copyfileobj
    state = {"stop": False}

    def no_link(_a, _b, *args, **kwargs):
        raise OSError(errno.EPERM, "liens indisponibles")

    def exdev_part(a, b, *args, **kwargs):
        if Path(a) == part:
            raise OSError(errno.EXDEV, "volumes différents")
        return real_replace(a, b, *args, **kwargs)

    def copy_then_cancel(src_handle, dst_handle, length=0):
        real_copy(src_handle, dst_handle, length)
        state["stop"] = True

    monkeypatch.setattr(fsutil.os, "link", no_link)
    monkeypatch.setattr(fsutil.os, "replace", exdev_part)
    monkeypatch.setattr(fsutil.shutil, "copyfileobj", copy_then_cancel)
    with pytest.raises(fsutil.MoveCancelled):
        fsutil.publish_no_replace(part, target, cancel=lambda: state["stop"])
    monkeypatch.setattr(fsutil.os, "link", real_link)
    monkeypatch.setattr(fsutil.os, "replace", real_replace)
    monkeypatch.setattr(fsutil.shutil, "copyfileobj", real_copy)
    assert part.read_bytes() == b"payload" * 100
    assert not target.exists()
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".azimut-part-")]


# ── N2 : hystérésis de la garde mémoire ─────────────────────────────────────
def test_memory_guard_hysteresis_does_not_rearm_on_single_dip(monkeypatch, qapp):
    from azimut.core import sysinfo

    class Clock:
        ticks = 0

        def monotonic(self):
            return self.ticks / 10.0

        def sleep(self, seconds):
            self.ticks += max(1, round(seconds * 10))

    clock = Clock()
    monkeypatch.setattr(workers, "time", clock)
    state = {"status": sysinfo.MemoryStatus(82.0, 17.0)}
    monkeypatch.setattr(sysinfo, "memory_status", lambda: state["status"])
    worker = BaseWorker()
    worker.wait_for_memory(max_wait=1.0)
    assert worker._memory_waiver is True
    ticks = clock.ticks

    state["status"] = sysinfo.MemoryStatus(74.9, 25.1)
    worker.wait_for_memory(max_wait=1.0)
    assert clock.ticks == ticks and worker._memory_waiver is True

    state["status"] = sysinfo.MemoryStatus(76.0, 24.0)
    worker.wait_for_memory(max_wait=1.0)
    assert clock.ticks == ticks and worker._memory_waiver is True

    state["status"] = sysinfo.MemoryStatus(69.0, 31.0)
    worker.wait_for_memory(max_wait=1.0)
    assert worker._memory_waiver is False
    state["status"] = sysinfo.MemoryStatus(76.0, 24.0)
    worker.wait_for_memory(max_wait=1.0)
    assert clock.ticks > ticks


# ── P5 : un seul encodage et mêmes octets sur disque ───────────────────────
def test_storage_save_writes_the_same_bytes_with_one_encoding(tmp_path, monkeypatch):
    st = LocalJsonStorage(tmp_path)
    payload = {"texte": "é", "surrogate": "a\udcff", "n": [1, 2]}
    expected = json.dumps(payload, indent=2, ensure_ascii=False,
                          default=str).encode("utf-8", errors="backslashreplace")
    st.save("col", "k", payload)
    path = st.path_for("col", "k")
    assert path.read_bytes() == expected
    monkeypatch.setattr(storage_mod, "MAX_DOCUMENT_BYTES", len(expected) - 1)
    with pytest.raises(OSError):
        st.save("col", "k", {"x": "x" * 200})
    assert path.read_bytes() == expected
    monkeypatch.setattr(storage_mod, "MAX_DOCUMENT_BYTES", len(expected))
    st.save("col", "k", payload)
    assert path.read_bytes() == expected


# ── P3 : ordre des verrous et erreurs Windows ───────────────────────────────
def test_storage_save_waits_for_document_lock_without_blocking_loads(tmp_path):
    st = LocalJsonStorage(tmp_path)
    st.save("col", "b", {"v": 1})
    path_a = st.path_for("col", "a")
    ready = threading.Event()
    release = threading.Event()

    def hold():
        with document_lock(path_a):
            ready.set()
            release.wait(5)

    holder = threading.Thread(target=hold)
    holder.start()
    assert ready.wait(2)
    saver = threading.Thread(target=lambda: st.save("col", "a", {"v": 2}))
    saver.start()
    time.sleep(0.05)
    timer = threading.Timer(0.5, release.set)
    timer.start()
    started = time.monotonic()
    loaded = st.load("col", "b")
    elapsed = time.monotonic() - started
    release.set()
    holder.join(5)
    saver.join(5)
    timer.cancel()
    assert loaded == {"v": 1}
    assert elapsed < 0.1


def test_history_recent_is_not_blocked_by_add_waiting_document_lock(tmp_path):
    store = LocalJsonStorage(tmp_path)
    hs = HistoryStore(store)
    hs.add(HistoryEntry(module="convert", action="Conversion", summary="avant"))
    path = store.path_for("history", "entries")
    ready = threading.Event()
    release = threading.Event()

    def hold():
        with document_lock(path):
            ready.set()
            release.wait(5)

    holder = threading.Thread(target=hold)
    holder.start()
    assert ready.wait(2)
    adder = threading.Thread(target=lambda: hs.add(
        HistoryEntry(module="convert", action="Conversion", summary="après")))
    adder.start()
    time.sleep(0.05)
    timer = threading.Timer(0.5, release.set)
    timer.start()
    started = time.monotonic()
    entries = hs.recent()
    elapsed = time.monotonic() - started
    release.set()
    holder.join(5)
    adder.join(5)
    timer.cancel()
    assert [e.summary for e in entries] == ["avant"]
    assert elapsed < 0.1


def test_history_recent_is_not_blocked_by_clear_waiting_document_lock(tmp_path):
    store = LocalJsonStorage(tmp_path)
    hs = HistoryStore(store)
    hs.add(HistoryEntry(module="convert", action="Conversion", summary="avant"))
    path = store.path_for("history", "entries")
    ready = threading.Event()
    release = threading.Event()

    def hold():
        with document_lock(path):
            ready.set()
            release.wait(5)

    holder = threading.Thread(target=hold)
    holder.start()
    assert ready.wait(2)
    clearer = threading.Thread(target=hs.clear)
    clearer.start()
    time.sleep(0.05)
    timer = threading.Timer(0.5, release.set)
    timer.start()
    started = time.monotonic()
    entries = hs.recent()
    elapsed = time.monotonic() - started
    release.set()
    holder.join(5)
    clearer.join(5)
    timer.cancel()
    assert [e.summary for e in entries] == ["avant"]
    assert elapsed < 0.1


def test_storage_delete_waits_for_document_lock_without_blocking_loads(tmp_path):
    st = LocalJsonStorage(tmp_path)
    st.save("col", "a", {"v": 1})
    st.save("col", "b", {"v": 2})
    path_a = st.path_for("col", "a")
    ready = threading.Event()
    release = threading.Event()

    def hold():
        with document_lock(path_a):
            ready.set()
            release.wait(5)

    holder = threading.Thread(target=hold)
    holder.start()
    assert ready.wait(2)
    deleter = threading.Thread(target=lambda: st.delete("col", "a"))
    deleter.start()
    time.sleep(0.05)
    timer = threading.Timer(0.5, release.set)
    timer.start()
    started = time.monotonic()
    loaded = st.load("col", "b")
    elapsed = time.monotonic() - started
    release.set()
    holder.join(5)
    deleter.join(5)
    timer.cancel()
    assert loaded == {"v": 2}
    assert elapsed < 0.1


class _LockHandle:
    def fileno(self):
        return 7

    def seek(self, _position):
        return None


def test_acquire_os_lock_refuses_permanent_windows_error_immediately(monkeypatch):
    permanent = OSError(errno.ENOSYS, "non pris en charge")
    fake_msvcrt = SimpleNamespace(LK_NBLCK=0, locking=lambda *_args: (_ for _ in ()).throw(permanent))
    monkeypatch.setitem(sys.modules, "msvcrt", fake_msvcrt)
    monkeypatch.setattr(fsutil, "sys", SimpleNamespace(platform="win32"))
    started = time.monotonic()
    with pytest.raises(OSError):
        fsutil._acquire_os_lock(_LockHandle(), timeout=1.0)
    assert time.monotonic() - started < 0.2

    busy = OSError(errno.EACCES, "verrou occupé")
    fake_msvcrt.locking = lambda *_args: (_ for _ in ()).throw(busy)
    assert fsutil._acquire_os_lock(_LockHandle(), timeout=0.02) is False


# ── P4 : un seul appel de traduction pour un résumé français inchangé ──────
def test_legacy_summary_without_outer_spaces_is_evaluated_once(monkeypatch, qapp):
    real = history_mod._translate_any_text
    calls: list[str] = []

    def counting(text, depth):
        calls.append(text)
        return real(text, depth)

    history_mod._translate_legacy_cached.cache_clear()
    monkeypatch.setattr(history_mod, "_translate_any_text", counting)
    raw = "Résumé français inconnu"
    try:
        assert history_mod._translate_legacy_cached("fr", 0, raw) == raw
    finally:
        history_mod._translate_legacy_cached.cache_clear()
    assert len(calls) == 1


# ── N3 : annulation pendant le listage d'un dossier ─────────────────────────
def test_iter_files_cancels_during_scandir_before_sorting(tmp_path, monkeypatch):
    class Entry:
        def __init__(self, index):
            self.name = f"f-{index:04d}.jpg"
            self.path = str(tmp_path / self.name)

    class Scandir:
        consumed = 0
        closed = False

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            self.closed = True
            return False

        def __iter__(self):
            return self

        def __next__(self):
            if self.consumed >= 100:
                raise StopIteration
            self.consumed += 1
            return Entry(self.consumed)

    fake = Scandir()
    monkeypatch.setattr(fsutil.os, "scandir", lambda _folder: fake)
    result = list(fsutil.iter_files(tmp_path, cancel=lambda: fake.consumed >= 10))
    assert result == []
    assert fake.closed
    assert 10 <= fake.consumed <= 11


# ── P6 : sonde limitée et sortie identique ──────────────────────────────────
def test_run_process_probes_activity_at_poll_interval_and_keeps_stdout(qapp):
    calls = 0

    def activity():
        nonlocal calls
        calls += 1
        return 0

    code = "for i in range(10000): print('ligne', i)"
    started = time.monotonic()
    result = BaseWorker().run_process([sys.executable, "-c", code], capture_stdout=False,
                                      on_stdout_line=lambda _line: None,
                                      activity=activity, stall_timeout=60, timeout=20)
    elapsed = time.monotonic() - started
    assert result.returncode == 0 and not result.stalled
    assert calls <= max(3, int(elapsed / workers._POLL) + 3)

    for code, expected in (("pass", ""), ("print('a')", "a\n"),
                           ("print('a'); print(''); print('b')", "a\n\nb\n")):
        res = BaseWorker().run_process([sys.executable, "-c", code], timeout=10)
        assert res.stdout == expected


# ── P8 : suffixes identiques et stat cloud limité à Windows ────────────────
def test_iter_files_suffix_fast_path_matches_path_suffix(tmp_path):
    for name in (".bashrc", "a.", "..jpg", "A.JPG", "photo.jpeg"):
        (tmp_path / name).write_bytes(b"x")
    assert [p.name for p in fsutil.iter_files(tmp_path, skip_hidden=False,
                                              extensions=[".jpg"])] == ["..jpg", "A.JPG"]
    assert fsutil.file_suffix(".bashrc") == ""
    assert fsutil.file_suffix("a.") == ""
    assert fsutil.file_suffix("..jpg") == ".jpg"
    assert fsutil.file_suffix("A.JPG") == ".JPG"


def test_rename_and_convert_batches_use_deferred_sync(tmp_path, monkeypatch, qapp):
    from azimut.modules.convert import workers as convert_workers
    from azimut.modules.rename import engine as rename_engine

    calls: list[Path] = []
    monkeypatch.setattr(fsutil, "_fsync_dir", lambda directory: calls.append(Path(directory)))
    pairs = []
    for i in range(20):
        src = tmp_path / f"rename-src-{i}.jpg"
        src.write_bytes(b"x")
        pairs.append((i, src, tmp_path / f"rename-dst-{i}.jpg"))
    results = rename_engine.execute_renames(pairs)
    assert all(ok for ok, _error in results.values())
    assert len(calls) == 21         # 20 destinations + une source

    calls.clear()
    fake_self = SimpleNamespace(is_cancelled=lambda: False)
    job = SimpleNamespace(output_base=tmp_path, dest=tmp_path / "published.bin",
                          replace_existing=False, replace_size=None)
    seen: list[object] = []

    def fake_publish(part, target, *, cancel=None):
        seen.append(cancel)
        part.replace(target)
        return target

    monkeypatch.setattr(convert_workers, "publish_no_replace", fake_publish)
    part = tmp_path / "part.bin"
    part.write_bytes(b"x")
    assert convert_workers.ConvertWorker._publish(
        fake_self, job, part, tmp_path / "published.bin") == tmp_path / "published.bin"
    assert seen and seen[0]() is False

    def cancelled_publish(part, target, *, cancel=None):
        raise fsutil.MoveCancelled("annulé")

    monkeypatch.setattr(convert_workers, "publish_no_replace", cancelled_publish)
    part.write_bytes(b"x")
    with pytest.raises(workers.CancelledError):
        convert_workers.ConvertWorker._publish(fake_self, job, part, tmp_path / "published.bin")


def test_dedup_batches_use_deferred_sync_context(monkeypatch):
    from azimut.modules.dedup import actions as dedup_actions

    seen: list[object] = []
    monkeypatch.setattr(dedup_actions, "folder_lock", lambda _folder: nullcontext())
    monkeypatch.setattr(dedup_actions, "_apply_groups_unlocked",
                        lambda *args, **kwargs: seen.append(fsutil._DEFERRED_SYNC.get()) or "apply")
    monkeypatch.setattr(dedup_actions, "_undo_journal_unlocked",
                        lambda *args, **kwargs: seen.append(fsutil._DEFERRED_SYNC.get()) or "undo")
    assert dedup_actions.apply_groups([], object()) == "apply"
    assert dedup_actions.undo_journal(Path("journal.csv")) == "undo"
    assert len(seen) == 2 and all(batch is not None for batch in seen)
    assert fsutil._DEFERRED_SYNC.get() is None


@pytest.mark.skipif(sys.platform == "win32", reason="stat cloud limité à Windows")
def test_iter_files_does_not_stat_cloud_on_posix(tmp_path, monkeypatch):
    class Entry:
        name = "photo.jpg"
        path = str(tmp_path / "photo.jpg")

        def is_dir(self, follow_symlinks=False):
            return False

        def is_file(self, follow_symlinks=False):
            return True

        def is_symlink(self):
            return False

        def stat(self, follow_symlinks=False):
            raise AssertionError("stat cloud ne doit pas être appelé sous Linux")

    class Scandir:
        def __enter__(self):
            return iter([Entry()])

        def __exit__(self, *_exc):
            return False

    monkeypatch.setattr(fsutil.os, "scandir", lambda _folder: Scandir())
    result = list(fsutil.iter_files(tmp_path, skip_cloud_only=True))
    assert [p.name for p in result] == ["photo.jpg"]
