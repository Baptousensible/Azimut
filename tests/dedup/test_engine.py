"""Dedup : inventaire — un lien physique n'est pas un doublon (même inode, même stockage)."""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest

from azimut.modules.dedup import engine as dedup_engine
from azimut.modules.dedup.engine import (
    PHASE_DURATIONS,
    PHASE_QUICK,
    PHASE_VISUAL,
    Hooks,
    ScanOptions,
    ScanStats,
    _BKTree,
    find_similar_groups,
    phase_worker_count,
    scan,
    worker_count,
)
from azimut.modules.dedup.model import FileItem


def write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_hard_link_in_the_same_folder_is_not_a_duplicate(tmp_path):
    """Deux noms sur le même inode : supprimer l'un ne libère aucun octet, ce n'est pas une copie."""
    a = tmp_path / "A"
    first = write(a / "photo.bin", b"JPEG" * 1000)
    os.link(first, a / "photo_lien.bin")
    res = scan(ScanOptions(folder_a=a))
    assert res.groups == []
    assert res.stats.repeated == 1
    assert res.stats.reclaimable == 0


def test_hard_link_between_a_and_b_is_not_a_duplicate(tmp_path):
    """Sauvegarde par liens physiques (rsync --link-dest) : B n'est pas une copie à supprimer."""
    a, b = tmp_path / "A", tmp_path / "B"
    original = write(a / "photo.bin", b"JPEG" * 1000)
    b.mkdir(parents=True)
    os.link(original, b / "photo.bin")
    res = scan(ScanOptions(folder_a=a, folder_b=b))
    assert res.groups == []
    assert res.stats.repeated == 1
    assert res.stats.reclaimable == 0


def test_worker_count_adapts_to_the_size_of_the_files():
    """Petits fichiers : série ; photos : deux threads ; gros médias : quatre."""
    def files(size: int) -> list[FileItem]:
        return [FileItem(Path(f"/tmp/f{index}.bin"), "A", Path("/tmp"), size, 0.0)
                for index in range(10)]

    assert worker_count([]) == 1
    assert worker_count(files(1024)) == 1
    assert worker_count(files(1024 * 1024)) == 2
    assert worker_count(files(8 * 1024 * 1024)) == 4


def test_thousands_of_identical_hashes_form_one_group(tmp_path):
    """3 001 images au même dHash ne sont plus abandonnées : elles forment un seul groupe."""
    items = [FileItem(tmp_path / f"image_{index:04d}.jpg", "A", tmp_path, 100, 1.0)
             for index in range(3001)]
    same = 0x123456789ABCDEF0
    hooks = Hooks(map_parallel=lambda _fn, batch, _label: [(same, 10, 10) for _ in batch])
    stats = ScanStats()
    remaining, similar = find_similar_groups(
        [], items, ScanOptions(folder_a=tmp_path, similar=True), hooks, stats)
    assert remaining == []
    assert len(similar) == 1 and len(similar[0]) == 3001
    assert len({id(item) for item in similar[0]}) == 3001


def test_a_large_distinct_bucket_is_compared_not_abandoned(tmp_path, monkeypatch):
    """Au-dessus du seuil de signalement, le paquet reste comparé : aucun plafond ne l'écarte."""
    monkeypatch.setattr("azimut.modules.dedup.engine.LARGE_BUCKET", 1)
    base = 0xAAAA000000000000
    hashes = [base, base ^ 1, base ^ (1 << 48)]      # distinctes, même tranche basse
    items = [FileItem(tmp_path / f"photo_{index}.jpg", "A", tmp_path, 100, 1.0)
             for index in range(3)]
    logs: list[tuple[str, str]] = []

    def mapped(_fn, batch, _label):
        return [(hashes[index], 10, 10) for index, _ in enumerate(batch)]

    hooks = Hooks(map_parallel=mapped, log=lambda level, text: logs.append((level, text)))
    remaining, similar = find_similar_groups(
        [], items, ScanOptions(folder_a=tmp_path, similar=True, tolerance=3), hooks, ScanStats())
    assert remaining == []
    assert len(similar) == 1 and len(similar[0]) == 3
    assert any("comparaison complète" in text for _, text in logs)


def test_a_symlinked_root_does_not_recount_the_same_files(tmp_path):
    """Le même dossier choisi directement puis par un lien : l'inode suffit à le reconnaître."""
    a = write(tmp_path / "A" / "photo.bin", b"JPEG" * 1000)
    link = tmp_path / "lien"
    try:
        os.symlink(a.parent, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("liens symboliques indisponibles")
    res = scan(ScanOptions(folder_a=a.parent, folder_b=link))
    assert res.groups == []
    assert res.stats.repeated == 1


def test_cpu_bound_phases_use_cpu_threads_even_for_small_files(monkeypatch, tmp_path):
    items = [FileItem(tmp_path / f"f{index}.jpg", "A", tmp_path, 1024, 0.0) for index in range(10)]
    monkeypatch.setattr(dedup_engine.os, "cpu_count", lambda: 8)
    assert phase_worker_count(items, PHASE_VISUAL) == 2      # décodage d'image plafonné à 2 threads
    assert phase_worker_count(items, PHASE_QUICK) == 1       # médiane 1 Ko : série pour les lectures
    monkeypatch.setattr(dedup_engine.os, "cpu_count", lambda: 1)
    assert phase_worker_count(items, PHASE_VISUAL) == 1
    monkeypatch.setattr(dedup_engine.os, "cpu_count", lambda: None)
    assert phase_worker_count(items, PHASE_VISUAL) == 1
    assert phase_worker_count([], PHASE_VISUAL) == 1


def test_bk_tree_finds_a_key_after_a_misleading_edge():
    """Régression : l'arête d'un enfant est la distance entre le nœud parent et lui, pas
    entre la clé insérée et l'enfant (l'ancien critère perdait la clé 1 sous le nœud 3)."""
    tree = _BKTree()
    for index, key in enumerate([0, 3, 1]):
        tree.add(key, index)
    assert tree.query(1, 0) == [2]


def test_bk_tree_query_handles_duplicates_and_tolerance():
    tree = _BKTree()
    far = (1 << 64) - 1
    keys = [0, 0, 1, 3, far, far ^ 8]
    for index, key in enumerate(keys):
        tree.add(key, index)
    assert sorted(tree.query(0, 1)) == [0, 1, 2]
    assert tree.query(0, 0) == [0, 1]
    assert sorted(tree.query(far, 1)) == [4, 5]
    assert tree.query(far, 0) == [4]


def test_bk_tree_query_propagates_cancellation():
    def check() -> None:
        raise dedup_engine.ScanCancelled()

    tree = _BKTree(check)
    for index in range(600):
        tree.add((index * 0x9E3779B97F4A7C15) & ((1 << 64) - 1), index)
    with pytest.raises(dedup_engine.ScanCancelled):
        tree.query(0, 64)


def test_large_bucket_bk_tree_matches_pairwise_result(tmp_path, monkeypatch):
    base = 0x123456789ABCDEF0
    hashes = [base, base ^ 1, base ^ 2, base ^ 0x100, base ^ 0x101, base ^ 0xFFFF_0000_0000_0000]
    names = [f"img_{index}.jpg" for index in range(len(hashes))]
    by_name = dict(zip(names, hashes, strict=True))
    items = [FileItem(tmp_path / name, "A", tmp_path, 100, 1.0) for name in names]

    def mapped(_fn, batch, _label):
        return [(by_name[Path(it.path).name], 10, 10) for it in batch]

    def run(threshold: int) -> set[frozenset[str]]:
        monkeypatch.setattr(dedup_engine, "BKTREE_THRESHOLD", threshold)
        hooks = Hooks(map_parallel=mapped)
        _remaining, similar = find_similar_groups(
            [], items, ScanOptions(folder_a=tmp_path, similar=True, tolerance=1),
            hooks, ScanStats())
        return {frozenset(item.name for item in group) for group in similar}

    pairwise = run(10_000)
    assert pairwise
    assert run(1) == pairwise


def test_unreadable_directory_is_reported_and_counted(tmp_path, monkeypatch):
    a = tmp_path / "A"
    write(a / "ok.bin", b"ok")
    secret = a / "secret"
    write(secret / "hidden.bin", b"x")
    real_scandir = os.scandir

    def guarded(path):
        if str(path).endswith("secret"):
            raise PermissionError("accès refusé")
        return real_scandir(path)

    monkeypatch.setattr(dedup_engine.os, "scandir", guarded)
    logs: list[tuple[str, str]] = []
    res = scan(ScanOptions(folder_a=a, exact=False, similar=False, live=False, find_modified=False),
               Hooks(log=lambda lv, tx: logs.append((lv, tx))))
    assert res.stats.unreadable_dirs == 1
    assert any("Dossier illisible" in tx for _, tx in logs)


def test_hooks_memory_gate_wraps_each_parallel_item():
    """La garde mémoire est appelée avant chaque élément, y compris via un pmap local."""
    calls: list[int] = []
    hooks = Hooks(wait_memory=lambda: calls.append(1), workers=2)
    assert hooks.pmap(lambda x: x * 2, [1, 2, 3], "Test") == [2, 4, 6]
    assert len(calls) == 3


def test_dhash_file_default_budget_rejects_oversized_image(monkeypatch):
    """Une image au-delà du plafond par défaut est refusée avant tout décodage."""
    from PIL import Image

    from azimut.core import imagehash

    class FakeImage:
        format = "TIFF"
        size = (20_000, 10_000)          # 200 M pixels > MAX_VISUAL_PIXELS

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    monkeypatch.setattr(Image, "open", lambda _path: FakeImage())
    with pytest.raises(ValueError, match="image trop grande"):
        imagehash.dhash_file("grande.tif")


def test_native_digest_batch_runs_large_files_in_parallel_via_blake2b(tmp_path, monkeypatch):
    """P1 : les gros fichiers passent par le pmap via blake2b_file, chemin natif conservé."""
    from azimut.core import fsutil
    from azimut.modules.dedup import engine as dedup

    items = []
    for index in range(2):
        path = write(tmp_path / f"big{index}.bin", b"x")
        items.append(FileItem(path, "A", tmp_path, 20, 0.0))
    barrier = threading.Barrier(2, timeout=5)

    def fake_blake2b(path, cancel=None, *, block_size=fsutil.COPY_BLOCK_BYTES):
        barrier.wait()
        return "b" * 64

    monkeypatch.setattr(dedup, "DIGEST_BATCH_BYTES", 10)
    monkeypatch.setattr(dedup.native, "load", lambda: object())
    monkeypatch.setattr(dedup, "blake2b_file", fake_blake2b)
    outcomes = dedup._native_digest_batch([(item, "full") for item in items],
                                          Hooks(workers=2), "Test")
    assert outcomes is not None
    assert all(outcome == ("b" * 64, True, None) for outcome in outcomes)


def test_native_digest_batch_cancels_large_files_via_blake2b(tmp_path, monkeypatch):
    """P1 : l'annulation pendant le hachage parallèle des gros fichiers lève ScanCancelled."""
    from azimut.modules.dedup import engine as dedup

    items = [FileItem(write(tmp_path / f"big{index}.bin", b"x"), "A", tmp_path, 20, 0.0)
             for index in range(3)]
    stop = False
    calls = 0

    def fake_blake2b(path, cancel=None, *, block_size=1024):
        nonlocal stop, calls
        calls += 1
        if calls >= 1:
            stop = True
        return "c" * 64

    monkeypatch.setattr(dedup, "DIGEST_BATCH_BYTES", 10)
    monkeypatch.setattr(dedup.native, "load", lambda: object())
    monkeypatch.setattr(dedup, "blake2b_file", fake_blake2b)
    hooks = Hooks(cancel=lambda: stop, workers=1)
    with pytest.raises(dedup_engine.ScanCancelled):
        dedup._native_digest_batch([(item, "full") for item in items], hooks, "Test")


def test_native_digest_batch_runs_large_files_in_parallel(tmp_path, monkeypatch):
    """P1 : les gros fichiers passent par le pmap parallèle au lieu d'un hachage en série."""
    from azimut.modules.dedup import engine as dedup

    items = []
    for index in range(4):
        path = tmp_path / f"big{index}.bin"
        path.write_bytes(b"x")
        items.append(FileItem(path, "A", tmp_path, 20, 0.0))
    barrier = threading.Barrier(2, timeout=5)

    def fake_digest(path, cancel=None):
        barrier.wait()
        return "a" * 64

    monkeypatch.setattr(dedup, "DIGEST_BATCH_BYTES", 10)
    monkeypatch.setattr(dedup.native, "load", lambda: object())
    monkeypatch.setattr(dedup, "full_digest", fake_digest)
    monkeypatch.setattr(dedup, "_DEFAULT_FULL_DIGEST", fake_digest)
    outcomes = dedup._native_digest_batch([(item, "full") for item in items],
                                          Hooks(workers=4), "Test")
    assert outcomes is not None
    assert all(outcome == ("a" * 64, True, None) for outcome in outcomes)


def test_native_digest_batch_cancels_large_files(tmp_path, monkeypatch):
    """P1 : l'annulation reste effective pendant le hachage parallèle des gros fichiers."""
    from azimut.modules.dedup import engine as dedup

    items = []
    for index in range(3):
        path = write(tmp_path / f"big{index}.bin", b"x")
        items.append(FileItem(path, "A", tmp_path, 20, 0.0))
    stop = False

    def fake_digest(path, cancel=None):
        nonlocal stop
        stop = True
        return "a" * 64

    monkeypatch.setattr(dedup, "DIGEST_BATCH_BYTES", 10)
    monkeypatch.setattr(dedup.native, "load", lambda: object())
    monkeypatch.setattr(dedup, "full_digest", fake_digest)
    monkeypatch.setattr(dedup, "_DEFAULT_FULL_DIGEST", fake_digest)
    hooks = Hooks(cancel=lambda: stop, workers=1)
    with pytest.raises(dedup_engine.ScanCancelled):
        dedup._native_digest_batch([(item, "full") for item in items], hooks, "Test")


def test_native_digest_batch_propage_exception_rappel_annulation(tmp_path):
    from azimut.core import native

    if native.load() is None:
        pytest.skip("extension Rust absente (python native/build.py)")
    item = FileItem(write(tmp_path / "a.bin", b"x" * 100), "A", tmp_path, 100, 0.0)
    calls = {"count": 0}

    class Boom(Exception):
        pass

    def cancel() -> bool:
        calls["count"] += 1
        if calls["count"] >= 2:
            raise Boom("stop")
        return False

    hooks = Hooks(cancel=cancel, workers=1)
    with pytest.raises(Boom, match="stop"):
        dedup_engine._native_digest_batch([(item, "full")], hooks, "Test")


def test_hooks_local_map_bounds_pending_tasks(monkeypatch):
    """Le pool local de Hooks ne soumet lui aussi que deux fois ses threads d'avance."""
    real_executor = dedup_engine.ThreadPoolExecutor

    class CountingExecutor:
        def __init__(self, max_workers):
            self.inner = real_executor(max_workers=max_workers)
            self.submitted = 0

        def submit(self, fn, *args, **kwargs):
            self.submitted += 1
            return self.inner.submit(fn, *args, **kwargs)

        def shutdown(self, wait=True, cancel_futures=False):
            return self.inner.shutdown(wait=wait, cancel_futures=cancel_futures)

    created: list[CountingExecutor] = []

    def factory(max_workers):
        executor = CountingExecutor(max_workers)
        created.append(executor)
        return executor

    monkeypatch.setattr(dedup_engine, "ThreadPoolExecutor", factory)
    lock = threading.Lock()
    both_started = threading.Event()
    release = threading.Event()
    started = 0

    def fn(x: int) -> int:
        nonlocal started
        with lock:
            started += 1
            if started >= 2:
                both_started.set()
        release.wait(5)
        return x * 2

    hooks = Hooks(workers=2)
    holder: dict[str, list[int]] = {}
    runner = threading.Thread(
        target=lambda: holder.setdefault("out", hooks.pmap(fn, list(range(20)), "Test")))
    runner.start()
    try:
        assert both_started.wait(2)
        time.sleep(0.1)
        assert created and created[0].submitted <= 4, created[0].submitted if created else None
        release.set()
        runner.join(5)
    finally:
        release.set()
        runner.join(5)
    assert holder.get("out") == [index * 2 for index in range(20)]


def test_scan_worker_memory_guard_is_bounded_and_logs(tmp_path, monkeypatch):
    """Sous pression durable, Dedup attend une fois puis continue avec un avertissement."""
    from azimut.core import sysinfo
    from azimut.core import workers as core_workers
    from azimut.modules.dedup import workers as dedup_workers

    class FakeClock:
        def __init__(self) -> None:
            self.ticks = 0

        def monotonic(self) -> float:
            return self.ticks / 10.0

        def sleep(self, seconds: float) -> None:
            self.ticks += max(1, round(seconds * 10))

    a = tmp_path / "A"
    write(a / "un.jpg", b"x" * 2048)
    write(a / "deux.jpg", b"x" * 2048)
    clock = FakeClock()
    monkeypatch.setattr(core_workers, "time", clock)
    monkeypatch.setattr(sysinfo, "memory_status", lambda: sysinfo.MemoryStatus(82.0, 17.0))
    worker = dedup_workers.ScanWorker(ScanOptions(
        folder_a=a, exact=True, similar=False, live=False, find_modified=False))
    logs: list[tuple[str, str]] = []
    worker.log.connect(lambda level, text: logs.append((level, text)))
    result = worker.do_work()
    assert result.groups
    assert clock.ticks >= round(dedup_workers.MEMORY_MAX_WAIT * 10) - 1
    assert any(level == "WARN" and "persistante" in text for level, text in logs)


def test_unreadable_file_counted_once_across_phases(tmp_path, monkeypatch):
    a = tmp_path / "A"
    write(a / "bad.jpg", b"same-bytes")
    write(a / "good.jpg", b"same-bytes")
    real_quick = dedup_engine.quick_digest

    def fake_quick(path, size):
        if Path(path).name == "bad.jpg":
            raise OSError("lecture impossible")
        return real_quick(path, size)

    monkeypatch.setattr(dedup_engine, "quick_digest", fake_quick)
    monkeypatch.setattr(dedup_engine, "dhash_file", lambda _p: (0x123456789ABCDEF0, 10, 10))
    res = scan(ScanOptions(folder_a=a, exact=True, similar=True, live=False, find_modified=False,
                           tolerance=0))
    assert res.stats.unreadable == 1


def test_native_digest_batch_relaie_la_progression_des_gros_fichiers(tmp_path, monkeypatch):
    a = tmp_path / "A"
    paths = [write(a / f"big{i}.bin", b"x" * 10) for i in range(4)]
    items = [FileItem(path, "A", a, 20, 0.0) for path in paths]
    monkeypatch.setattr(dedup_engine, "DIGEST_BATCH_BYTES", 10)
    monkeypatch.setattr(dedup_engine.native, "load", lambda: object())
    release = threading.Event()
    seen: list[int] = []
    blocked = paths[-1]

    def fake_digest(path, cancel=None):
        if Path(path) == blocked:
            assert release.wait(2), "la progression n'a pas atteint le fichier bloqué"
        return "d" * 64

    monkeypatch.setattr(dedup_engine, "full_digest", fake_digest)
    monkeypatch.setattr(dedup_engine, "_DEFAULT_FULL_DIGEST", fake_digest)

    def progress(done, total, _label):
        seen.append(done)
        if done == 3:
            release.set()

    outcomes = dedup_engine._native_digest_batch(
        [(item, "full") for item in items], Hooks(progress=progress, workers=1), "Test")
    assert outcomes is not None and len(outcomes) == 4
    assert all(outcome[0] == "d" * 64 and outcome[2] is None for outcome in outcomes)
    assert seen == [1, 2, 3, 4]


def test_native_digest_batch_rapide_budgete_les_octets_lus(tmp_path, monkeypatch):
    a = tmp_path / "A"
    a.mkdir()
    size = 20 * 1024 * 1024
    items: list[FileItem] = []
    for i in range(100):
        path = a / f"sparse{i}.bin"
        with open(path, "wb") as fh:
            fh.truncate(size)
        items.append(FileItem(path, "A", a, size, 0.0))
    if dedup_engine.native.load() is None:
        pytest.skip("extension native absente")
    calls: list[tuple[str, int]] = []
    real_batch = dedup_engine.native.digest_batch

    def spy(paths, mode, sizes=None, **kwargs):
        calls.append((mode, len(paths)))
        return real_batch(paths, mode, sizes, **kwargs)

    monkeypatch.setattr(dedup_engine.native, "digest_batch", spy)
    outcomes = dedup_engine._native_digest_batch(
        [(item, "quick") for item in items], Hooks(workers=1), PHASE_QUICK)
    assert outcomes is not None and len(outcomes) == 100
    assert calls == [("quick", 64), ("quick", 36)]
    assert all(digest and error is None for digest, _full, error in outcomes)


def test_native_digest_batch_extension_en_echec_un_warn_et_repli(tmp_path, monkeypatch):
    a = tmp_path / "A"
    paths = [write(a / f"f{i}.bin", b"x" * 10) for i in range(5)]
    items = [FileItem(path, "A", a, 10, 0.0) for path in paths]
    monkeypatch.setattr(dedup_engine.native, "load", lambda: object())
    monkeypatch.setattr(dedup_engine, "DIGEST_BATCH_FILES", 2)
    barrier = threading.Barrier(2)
    counter = {"value": 0}
    lock = threading.Lock()

    def fake_digest(path, cancel=None):
        with lock:
            counter["value"] += 1
            position = counter["value"]
        if position <= 2:
            barrier.wait(timeout=2)
        return "d" * 64

    monkeypatch.setattr(dedup_engine, "full_digest", fake_digest)
    monkeypatch.setattr(dedup_engine, "_DEFAULT_FULL_DIGEST", fake_digest)

    def broken_batch(*_args, **_kwargs):
        raise RuntimeError("extension en panne")

    monkeypatch.setattr(dedup_engine.native, "digest_batch", broken_batch)
    logs: list[tuple[str, str]] = []
    seen: list[int] = []
    hooks = Hooks(log=lambda level, text: logs.append((level, text)),
                  progress=lambda done, _total, _label: seen.append(done), workers=2)
    outcomes = dedup_engine._native_digest_batch(
        [(item, "full") for item in items], hooks, "Test")
    assert outcomes is not None and len(outcomes) == 5
    assert all(digest == "d" * 64 and error is None for digest, _full, error in outcomes)
    assert seen == [1, 2, 3, 4, 5]
    assert len([entry for entry in logs if entry[0] == "WARN"]) == 1


def test_scan_worker_progression_reste_monotone_au_repli_natif(tmp_path, monkeypatch):
    from azimut.modules.dedup import workers as dedup_workers
    from azimut.modules.dedup.engine import PHASE_QUICK, ScanOptions

    a = tmp_path / "A"
    a.mkdir()
    for i in range(5):
        (a / f"f{i}.bin").write_bytes(bytes([i]) * 100)
    if dedup_engine.native.load() is None:
        pytest.skip("extension native absente")
    monkeypatch.setattr("azimut.core.workers._PROGRESS_INTERVAL", 0)
    monkeypatch.setattr(dedup_engine, "DIGEST_BATCH_FILES", 2)

    def broken_batch(*_args, **_kwargs):
        raise RuntimeError("extension en panne")

    monkeypatch.setattr(dedup_engine.native, "digest_batch", broken_batch)
    worker = dedup_workers.ScanWorker(ScanOptions(
        folder_a=a, exact=True, similar=False, live=False, find_modified=False))
    seen: list[tuple[int, int, str]] = []
    worker.progress.connect(lambda done, total, label: seen.append((done, total, label)))
    worker.do_work()
    quick = [done for done, _total, label in seen if label == PHASE_QUICK]
    assert quick and quick == sorted(quick)
    assert quick[-1] == 35


@pytest.mark.skipif(os.name != "posix", reason="noms de fichiers binaires POSIX")
def test_native_digest_batch_isole_les_noms_non_utf8(tmp_path, monkeypatch):
    import hashlib

    if dedup_engine.native.load() is None:
        pytest.skip("extension native absente")
    a = tmp_path / "A"
    a.mkdir()
    ok1 = write(a / "ok1.bin", b"same")
    ok2 = write(a / "ok2.bin", b"same")
    raw_root = os.fsencode(str(a))
    try:
        fd = os.open(os.path.join(raw_root, b"bad\xff.bin"), os.O_WRONLY | os.O_CREAT, 0o600)
        os.write(fd, b"same")
        os.close(fd)
    except OSError:
        pytest.skip("système de fichiers sans noms binaires")
    bad = Path(os.fsdecode(os.path.join(raw_root, b"bad\xff.bin")))
    items = [FileItem(ok1, "A", a, 4, 0.0), FileItem(bad, "A", a, 4, 0.0),
             FileItem(ok2, "A", a, 4, 0.0)]
    calls: list[list[Path]] = []
    real_batch = dedup_engine.native.digest_batch

    def spy(paths, mode, sizes=None, **kwargs):
        calls.append([Path(p) for p in paths])
        return real_batch(paths, mode, sizes, **kwargs)

    monkeypatch.setattr(dedup_engine.native, "digest_batch", spy)
    outcomes = dedup_engine._native_digest_batch(
        [(item, "quick") for item in items], Hooks(workers=1), PHASE_QUICK)
    assert outcomes is not None and len(outcomes) == 3
    assert calls == [[ok1, ok2]]
    expected = hashlib.blake2b(b"same", digest_size=32).hexdigest()
    assert all(digest == expected and full and error is None for digest, full, error in outcomes)


def test_phase_durations_a_son_propre_nombre_de_threads(tmp_path, monkeypatch):
    items = [FileItem(tmp_path / f"v{i}.mov", "A", tmp_path, 3 * 1024 * 1024, 0.0) for i in range(6)]
    monkeypatch.setattr(os, "cpu_count", lambda: 8)
    assert phase_worker_count(items, PHASE_DURATIONS) == 4
    assert phase_worker_count([], PHASE_DURATIONS) == 1
