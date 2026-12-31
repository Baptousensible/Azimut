"""Régressions de l'audit S6 : Scope (F3, F5, F6, F10, P1, P3)."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from azimut.modules.scope import engine as eng
from azimut.modules.scope.engine import ImageSignature


def run_worker(worker):
    from PySide6.QtCore import QCoreApplication
    app = QCoreApplication.instance() or QCoreApplication([])
    out: dict = {}
    worker.completed.connect(lambda r: (out.setdefault("result", r), app.quit()))
    worker.failed.connect(lambda m: (out.setdefault("error", m), app.quit()))
    worker.cancelled.connect(lambda: (out.setdefault("cancelled", True), app.quit()))
    worker.finished.connect(app.quit)
    worker.start()
    app.exec()
    worker.wait()
    return out


def _structure(root: Path, names: tuple[str, ...] = ("a.jpg",)):
    s = eng.Structure(root=root)
    s.counts = {".": len(names)}
    s.kinds = {".": {eng.FILE_KIND_IMAGES: len(names)}}
    s.file_names = {".": {eng.FILE_KIND_IMAGES: names}}
    return s


def test_visual_similar_rejects_reduced_resolution_and_does_not_equate(tmp_path):
    base = 0x123456789ABCDEF0
    big = ImageSignature(base, 4000, 3000)
    small = ImageSignature(base, 160, 120)
    assert not eng.visual_similar(big, small)
    a = _structure(tmp_path / "a")
    b = _structure(tmp_path / "b")
    a.digests = {".": {eng.FILE_KIND_IMAGES: {"a.jpg": "digest-a"}}}
    b.digests = {".": {eng.FILE_KIND_IMAGES: {"a.jpg": "digest-b"}}}
    a.visuals = {".": {eng.FILE_KIND_IMAGES: {"a.jpg": big}}}
    b.visuals = {".": {eng.FILE_KIND_IMAGES: {"a.jpg": small}}}
    cmp = eng.compare(a, b, compare_content=True)
    assert not cmp.identical
    rows = eng.file_rows(cmp, ".", eng.FILE_KIND_IMAGES)
    assert rows and rows[0].state != eng.STATE_EQUAL


def test_visual_pair_is_reported_in_reports(tmp_path):
    base = 0x123456789ABCDEF0
    sig = ImageSignature(base, 4000, 3000)
    a = _structure(tmp_path / "a")
    b = _structure(tmp_path / "b")
    a.digests = {".": {eng.FILE_KIND_IMAGES: {"a.jpg": "digest-a"}}}
    b.digests = {".": {eng.FILE_KIND_IMAGES: {"a.jpg": "digest-b"}}}
    a.visuals = {".": {eng.FILE_KIND_IMAGES: {"a.jpg": sig}}}
    b.visuals = {".": {eng.FILE_KIND_IMAGES: {"a.jpg": sig}}}
    cmp = eng.compare(a, b, compare_content=True)
    assert cmp.identical
    for report in (eng.report_text(cmp), eng.report_csv(cmp), eng.report_html(cmp)):
        assert "visuel" in report.lower()
    assert eng.content_summary(cmp).visual_pairs == 1


def _make_link(link: Path, target: Path) -> bool:
    try:
        link.symlink_to(target)
        return True
    except (OSError, NotImplementedError):
        return False


def test_symlink_file_and_folder_are_not_identical(tmp_path):
    root_a, root_b = tmp_path / "a", tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    (root_a / "photo.jpg").write_bytes(b"photo")
    if not _make_link(root_b / "photo.jpg", root_a / "photo.jpg"):
        pytest.skip("liens symboliques indisponibles")
    cmp = eng.compare(eng.scan_structure(root_a), eng.scan_structure(root_b))
    assert not cmp.identical
    assert eng.scan_structure(root_a).counts["."] == 1
    assert eng.scan_structure(root_b).counts["."] == 0

    extra_a, extra_b = tmp_path / "ea", tmp_path / "eb"
    extra_a.mkdir()
    extra_b.mkdir()
    (extra_a / "photo.jpg").write_bytes(b"x")
    (extra_b / "photo.jpg").write_bytes(b"x")
    target = tmp_path / "target"
    target.mkdir()
    if not _make_link(extra_b / "linked", target):
        pytest.skip("liens symboliques indisponibles")
    cmp2 = eng.compare(eng.scan_structure(extra_a), eng.scan_structure(extra_b))
    assert not cmp2.identical
    for report in (eng.report_text(cmp2), eng.report_csv(cmp2), eng.report_html(cmp2)):
        assert "liens symboliques non vérifiés" in report.lower()


def test_scan_structure_uses_exact_trailing_space_folder(tmp_path):
    if sys.platform == "win32":
        pytest.skip("Windows retire l'espace final des noms de dossier")
    plain, spaced = tmp_path / "X", tmp_path / "X "
    plain.mkdir()
    spaced.mkdir()
    (plain / "a.jpg").write_bytes(b"a")
    (spaced / "b.jpg").write_bytes(b"b")
    s = eng.scan_structure(spaced)
    assert s.root.name == "X "
    assert s.file_names["."][eng.FILE_KIND_IMAGES] == ("b.jpg",)


def test_report_text_neutralizes_newline_in_folder_name(tmp_path):
    if sys.platform == "win32":
        pytest.skip("Windows interdit les sauts de ligne dans les noms de dossier")
    root_a, root_b = tmp_path / "a", tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    weird = "dossier\nforge"
    (root_a / weird).mkdir()
    (root_b / weird).mkdir()
    (root_a / weird / "a.jpg").write_bytes(b"a")
    (root_b / weird / "a.jpg").write_bytes(b"a")
    text = eng.report_text(eng.compare(eng.scan_structure(root_a), eng.scan_structure(root_b)))
    assert "dossier forge" in text
    assert "\nforge" not in text


def test_visual_pairing_dense_is_linear_and_cancellable():
    base = 0x123456789ABCDEF0
    sigs_a = {f"a{i:04d}.jpg": ImageSignature(base ^ (i & 1), 1000, 1000) for i in range(2000)}
    sigs_b = {f"b{i:04d}.jpg": ImageSignature(base ^ (i & 1), 1000, 1000) for i in range(1000)}

    calls = {"count": 0}
    real = eng.visual_similar

    def counted(a, b):
        calls["count"] += 1
        return real(a, b)

    eng.visual_similar = counted
    try:
        pairs = eng._visual_pairs_python(sigs_a, sigs_b)
    finally:
        eng.visual_similar = real
    assert len(pairs) == 1000
    assert calls["count"] < 50_000

    from azimut.core.workers import CancelledError
    with pytest.raises(CancelledError):
        eng._visual_pairs_python(sigs_a, sigs_b, cancel=lambda: True)


def test_fingerprint_visuals_skips_folder_without_counterpart(tmp_path, qapp, monkeypatch):
    from azimut.modules.scope import workers as wk

    a = _structure(tmp_path / "a")
    b = _structure(tmp_path / "b")
    a.file_names = {"only": {eng.FILE_KIND_IMAGES: ("a.jpg",)}}
    a.counts = {".": 1, "only": 1}
    a.kinds = {".": {eng.FILE_KIND_IMAGES: 1}, "only": {eng.FILE_KIND_IMAGES: 1}}
    a.digests = {"only": {eng.FILE_KIND_IMAGES: {"a.jpg": "digest-a"}}}
    worker = wk.CompareWorker(tmp_path / "a", tmp_path / "b", compare_content=True)

    def forbidden(path):
        raise AssertionError("image_signature ne devait pas être appelée")

    monkeypatch.setattr(wk.eng, "image_signature", forbidden)
    worker._fingerprint_visuals(a, b, progress_base=0)


def test_scan_structure_handles_unicode_numeric_filename(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "❶1.jpg").write_bytes(b"x")
    structure = eng.scan_structure(root)
    assert structure.counts["."] == 1
    assert structure.file_names["."][eng.FILE_KIND_IMAGES] == ("❶1.jpg",)
    assert eng._natural_key("❶1.jpg")


def test_nfc_nfd_file_names_are_matched_in_detail(tmp_path):
    import unicodedata

    root_a, root_b = tmp_path / "a", tmp_path / "b"
    folder_a = unicodedata.normalize("NFC", "Été")
    folder_b = unicodedata.normalize("NFD", "Été")
    (root_a / folder_a).mkdir(parents=True)
    (root_b / folder_b).mkdir(parents=True)
    name_a = unicodedata.normalize("NFC", "été_photo.jpg")
    name_b = unicodedata.normalize("NFD", "été_photo.jpg")
    (root_a / folder_a / name_a).write_bytes(b"IMAGE")
    (root_b / folder_b / name_b).write_bytes(b"IMAGE")
    a, b = eng.scan_structure(root_a), eng.scan_structure(root_b)
    folder_key = folder_a

    rows = eng.file_rows(eng.compare(a, b), folder_key, eng.FILE_KIND_IMAGES)
    assert len(rows) == 1
    assert rows[0].state == eng.STATE_EQUAL and rows[0].present_a and rows[0].present_b

    a.digests = {folder_key: {eng.FILE_KIND_IMAGES: {name_a: "one"}}}
    b.digests = {folder_key: {eng.FILE_KIND_IMAGES: {name_b: "two"}}}
    cmp = eng.compare(a, b, compare_content=True)
    rows = eng.file_rows(cmp, folder_key, eng.FILE_KIND_IMAGES)
    assert len(rows) == 1
    assert rows[0].state == eng.STATE_DIFF and rows[0].present_a and rows[0].present_b


def test_tree_label_and_csv_neutralize_control_characters(tmp_path):
    assert "\n" not in eng.tree_label("dossier\nforge")
    if sys.platform == "win32":
        pytest.skip("Windows interdit les sauts de ligne dans les noms de dossier")
    root_a, root_b = tmp_path / "a", tmp_path / "b"
    weird = "dossier\nforge"
    (root_a / weird).mkdir(parents=True)
    (root_b / weird).mkdir(parents=True)
    (root_a / weird / "a.jpg").write_bytes(b"a")
    (root_b / weird / "a.jpg").write_bytes(b"a")
    data = eng.report_csv(eng.compare(eng.scan_structure(root_a), eng.scan_structure(root_b)))
    assert "\nforge" not in data and "dossier forge" in data


def test_clean_path_keeps_trailing_space_in_quotes_and_file_url(tmp_path):
    if sys.platform == "win32":
        pytest.skip("Windows retire l'espace final des noms de dossier")
    spaced = tmp_path / "X "
    spaced.mkdir()
    (spaced / "b.jpg").write_bytes(b"b")
    assert eng.clean_path(f'"{spaced}"') == str(spaced)
    url = spaced.as_uri()
    assert url.endswith("%20")
    assert eng.clean_path(url) == str(spaced)
    assert eng.scan_structure(f'"{spaced}"').root.name == "X "
    assert eng.scan_structure(url).root.name == "X "


def test_compare_worker_and_tree_report_unverified_symlinks(qapp, tmp_path):
    from azimut.modules.scope.treeview import ComparisonTree
    from azimut.modules.scope.workers import CompareWorker

    root_a, root_b = tmp_path / "a", tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    (root_a / "photo.jpg").write_bytes(b"photo")
    if not _make_link(root_b / "photo.jpg", root_a / "photo.jpg"):
        pytest.skip("liens symboliques indisponibles")
    worker = CompareWorker(root_a, root_b, compare_content=True)
    result = run_worker(worker)
    assert "err" not in result, result.get("err")
    cmp = result["result"]
    assert "contenu vérifié" not in worker.summary
    assert "lien" in worker.summary.lower() and "non vérifié" in worker.summary.lower()
    tree = ComparisonTree()
    try:
        tree.set_comparison(cmp)
        assert "lien" in tree.gap.text().lower()
        assert "non vérifié" in tree.gap.text().lower()
        assert "lien" in tree.chip_files.toolTip().lower()
    finally:
        tree.close()


# ── R3 : performance, annulation et contrôles ────────────────────────────────
def test_visual_pairing_large_sets_stays_exact_and_matches_native():
    import random

    rnd = random.Random(1234)
    sigs_a = {f"a{r:04d}.jpg": ImageSignature((rnd.getrandbits(32) << 32) | 0xEFCDAB89, 1000, 1000)
              for r in range(600)}
    sigs_b = {f"b{r:04d}.jpg": ImageSignature(sigs_a[f"a{r:04d}.jpg"].dhash ^ (1 << 32), 1000, 1000)
              for r in range(600)}
    chunks = eng._visual_chunks()
    assert chunks == ((0, 0xFFFF), (16, 0xFFFF), (32, 0xFFFF), (48, 0xFFFF))
    assert eng._visual_candidate_volume(sigs_a, sigs_b, chunks) < eng._VISUAL_CANDIDATE_BUDGET
    assert not eng._visual_use_dense(sigs_a, sigs_b)
    pairs_python = eng._visual_pairs_python(sigs_a, sigs_b)
    assert len(pairs_python) == 600
    assert all(pairs_python[f"a{r:04d}.jpg"] == f"b{r:04d}.jpg" for r in range(600))
    pairs = eng._visual_pairs(sigs_a, sigs_b)
    assert pairs == pairs_python


def test_visual_pairing_dense_remains_selected_for_big_buckets():
    base = 0x123456789ABCDEF0
    sigs_a = {f"a{i:04d}.jpg": ImageSignature(base ^ (i & 1), 1000, 1000) for i in range(2000)}
    sigs_b = {f"b{i:04d}.jpg": ImageSignature(base ^ (i & 1), 1000, 1000) for i in range(1000)}
    assert eng._visual_use_dense(sigs_a, sigs_b)


def test_visual_pairing_falls_back_when_native_refuses(monkeypatch):
    sig_a = ImageSignature(0x123456789ABCDEF0, 1000, 1000)
    sigs_a = {"a.jpg": sig_a}
    sigs_b = {"b.jpg": ImageSignature(sig_a.dhash ^ 1, 1000, 1000)}

    class BrokenAccelerator:
        def pair_visual_images(self, *_args, **_kwargs):
            raise ValueError("trop de paires visuelles candidates")

    monkeypatch.setattr(eng.native, "load", lambda: BrokenAccelerator())
    assert eng._visual_pairs(sigs_a, sigs_b) == {"a.jpg": "b.jpg"}


def test_native_hash_batches_pack_medium_files_and_parallelize(tmp_path, monkeypatch):
    from azimut.modules.scope import workers as wk

    def make_structure(root: Path, prefix: str) -> eng.Structure:
        root.mkdir()
        names = tuple(f"{prefix}{i:02d}.jpg" for i in range(4))
        for name in names:
            with (root / name).open("wb") as handle:
                handle.truncate(9 * 1024 * 1024)
        return eng.Structure(root, files=len(names), counts={".": len(names)},
                             kinds={".": {eng.FILE_KIND_IMAGES: len(names)}},
                             file_names={".": {eng.FILE_KIND_IMAGES: names}})

    a = make_structure(tmp_path / "a", "a")
    b = make_structure(tmp_path / "b", "b")
    tasks = [(a, ".", eng.FILE_KIND_IMAGES, name) for name in a.file_names["."][eng.FILE_KIND_IMAGES]]
    tasks += [(b, ".", eng.FILE_KIND_IMAGES, name) for name in b.file_names["."][eng.FILE_KIND_IMAGES]]
    worker = wk.CompareWorker(a.root, b.root, compare_content=True)
    expected = [eng.full_digest(worker._task_path(task)) for task in tasks]
    by_path = {str(worker._task_path(task)): expected[i] for i, task in enumerate(tasks)}
    calls: list[tuple[list[Path], int]] = []
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    active = {"now": 0, "max": 0}
    lock = threading.Lock()

    def read_one(path):
        with lock:
            active["now"] += 1
            active["max"] = max(active["max"], active["now"])
        time.sleep(0.01)
        with lock:
            active["now"] -= 1
        return by_path[str(Path(path))], True, None

    def fake_digest_batch(paths, _mode, workers=None, max_full_bytes=None, cancel=None):
        calls.append((list(paths), workers))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(read_one, paths))

    monkeypatch.setattr(wk.native, "digest_batch", fake_digest_batch)
    events: list[tuple[int, int, str]] = []
    worker.progress.connect(lambda done, total, label: events.append((done, total, label)))
    results = worker._fingerprint_native(tasks, progress_total=len(tasks))
    assert results == expected
    assert any(len(paths) >= 2 and workers >= 2 for paths, workers in calls)
    assert active["max"] >= 2
    assert all(workers == min(wk.HASH_WORKERS, len(paths)) for paths, workers in calls)
    assert events and events[-1][0] == len(tasks)
    assert all(total == len(tasks) for _done, total, _label in events)
    assert [done for done, _total, _label in events] == sorted(done for done, _total, _label in events)


def test_native_hash_routes_large_files_to_parallel_python_pool(tmp_path, monkeypatch):
    from azimut.modules.scope import workers as wk

    root = tmp_path / "big"
    root.mkdir()
    names = ("big1.jpg", "big2.jpg")
    for name in names:
        with (root / name).open("wb") as handle:
            handle.truncate(wk.BATCH_BYTES + 1024)
    structure = eng.Structure(root, files=len(names), counts={".": len(names)},
                              kinds={".": {eng.FILE_KIND_IMAGES: len(names)}},
                              file_names={".": {eng.FILE_KIND_IMAGES: names}})
    tasks = [(structure, ".", eng.FILE_KIND_IMAGES, name) for name in names]
    worker = wk.CompareWorker(root, root, compare_content=True)
    expected = [eng.full_digest(worker._task_path(task)) for task in tasks]
    native_calls = {"n": 0}

    def forbidden_digest_batch(*_args, **_kwargs):
        native_calls["n"] += 1
        raise AssertionError("digest_batch ne doit pas recevoir les gros fichiers")

    monkeypatch.setattr(wk.native, "digest_batch", forbidden_digest_batch)
    pool_calls: list[tuple[int, int, int, int | None]] = []
    real_map_parallel = worker.map_parallel

    def spy_map_parallel(fn, items, *, workers=4, label="", report_progress=True,
                         progress_base=0, progress_total=None):
        pool_calls.append((len(items), workers, progress_base, progress_total))
        return real_map_parallel(fn, items, workers=workers, label=label,
                                 report_progress=report_progress,
                                 progress_base=progress_base, progress_total=progress_total)

    monkeypatch.setattr(worker, "map_parallel", spy_map_parallel)
    results = worker._fingerprint_native(tasks, progress_total=len(tasks))
    assert results == expected
    assert native_calls["n"] == 0
    assert pool_calls and pool_calls[0][0] == len(tasks)
    assert pool_calls[0][1] == wk.HASH_WORKERS and pool_calls[0][2] == 0
    assert pool_calls[0][3] == len(tasks)


def test_native_hash_failure_falls_back_to_deferred_python_pool(tmp_path, monkeypatch):
    from azimut.modules.scope import workers as wk

    root = tmp_path / "small"
    root.mkdir()
    names = tuple(f"f{i:03d}.jpg" for i in range(wk.BATCH_FILES + 6))
    for name in names:
        (root / name).write_bytes(name.encode())
    structure = eng.Structure(root, files=len(names), counts={".": len(names)},
                              kinds={".": {eng.FILE_KIND_IMAGES: len(names)}},
                              file_names={".": {eng.FILE_KIND_IMAGES: names}})
    tasks = [(structure, ".", eng.FILE_KIND_IMAGES, name) for name in names]
    worker = wk.CompareWorker(root, root, compare_content=True)
    expected = [eng.full_digest(worker._task_path(task)) for task in tasks]
    native_calls = {"n": 0}

    def broken_digest_batch(*_args, **_kwargs):
        native_calls["n"] += 1
        raise RuntimeError("extension en panne")

    monkeypatch.setattr(wk.native, "digest_batch", broken_digest_batch)
    logs: list[tuple[str, str]] = []
    worker.log.connect(lambda level, text: logs.append((level, text)))
    results = worker._fingerprint_native(tasks, progress_total=len(tasks))
    assert results == expected
    assert native_calls["n"] == 1                    # les lots suivants passent directement au repli
    assert sum(1 for level, text in logs if level == "WARN" and "Extension native" in text) == 1


def test_native_hash_routes_batch_retry_to_deferred_python_pool(tmp_path, monkeypatch):
    from azimut.modules.scope import workers as wk

    root = tmp_path / "retry"
    root.mkdir()
    names = ("grew.jpg", "ok.jpg")
    for name in names:
        (root / name).write_bytes(name.encode())
    structure = eng.Structure(root, files=len(names), counts={".": len(names)},
                              kinds={".": {eng.FILE_KIND_IMAGES: len(names)}},
                              file_names={".": {eng.FILE_KIND_IMAGES: names}})
    tasks = [(structure, ".", eng.FILE_KIND_IMAGES, name) for name in names]
    worker = wk.CompareWorker(root, root, compare_content=True)
    expected = [eng.full_digest(worker._task_path(task)) for task in tasks]

    def retry_digest_batch(paths, _mode, workers=None, max_full_bytes=None, cancel=None):
        assert [Path(path).name for path in paths] == ["grew.jpg", "ok.jpg"]
        return [(None, True, wk.native.BatchRetry("fichier agrandi")),
                (expected[1], True, None)]

    monkeypatch.setattr(wk.native, "digest_batch", retry_digest_batch)
    pool_calls: list[tuple[int, int, int, int | None]] = []
    real_map_parallel = worker.map_parallel

    def spy_map_parallel(fn, items, *, workers=4, label="", report_progress=True,
                         progress_base=0, progress_total=None):
        pool_calls.append((len(items), workers, progress_base, progress_total))
        return real_map_parallel(fn, items, workers=workers, label=label,
                                 report_progress=report_progress,
                                 progress_base=progress_base, progress_total=progress_total)

    monkeypatch.setattr(worker, "map_parallel", spy_map_parallel)
    results = worker._fingerprint_native(tasks, progress_total=len(tasks))
    assert results == expected
    assert pool_calls == [(1, wk.HASH_WORKERS, 1, len(tasks))]


def test_visual_fingerprints_decode_identical_copies_once(tmp_path, monkeypatch):
    from azimut.modules.scope import workers as wk

    a = _structure(tmp_path / "a", tuple(f"a{i}.jpg" for i in range(5)))
    b = _structure(tmp_path / "b", ("b0.jpg",))
    a.digests = {".": {eng.FILE_KIND_IMAGES: {f"a{i}.jpg": "same" for i in range(5)}}}
    b.digests = {".": {eng.FILE_KIND_IMAGES: {"b0.jpg": "other"}}}
    sig_a = ImageSignature(0x1111111111111111, 1000, 1000)
    sig_b = ImageSignature(0x2222222222222222, 1000, 1000)
    calls: list[str] = []

    def fake_signature(path):
        name = Path(path).name
        calls.append(name)
        return sig_b if name.startswith("b") else sig_a

    monkeypatch.setattr(wk.eng, "image_signature", fake_signature)
    worker = wk.CompareWorker(a.root, b.root, compare_content=True)
    monkeypatch.setattr(worker, "wait_for_memory", lambda **_kwargs: None)
    steps: list[list[tuple[str, str, int]]] = []
    logs: list[tuple[str, str]] = []
    worker.steps_planned.connect(steps.append)
    worker.log.connect(lambda level, text: logs.append((level, text)))
    worker._fingerprint_visuals(a, b, progress_base=0)
    assert calls == ["a0.jpg", "b0.jpg"]
    assert steps[-1] == [("visual", steps[-1][0][1], 2)]
    assert all(a.visuals["."][eng.FILE_KIND_IMAGES][f"a{i}.jpg"] == sig_a for i in range(5))
    assert b.visuals["."][eng.FILE_KIND_IMAGES]["b0.jpg"] == sig_b
    assert any("6 images" in text for _level, text in logs)


def test_visual_fingerprints_try_next_copy_when_representative_is_unreadable(tmp_path, monkeypatch):
    from azimut.modules.scope import workers as wk

    a = _structure(tmp_path / "a", ("bad.jpg", "good.jpg"))
    b = _structure(tmp_path / "b", ("other.jpg",))
    a.digests = {".": {eng.FILE_KIND_IMAGES: {"bad.jpg": "same", "good.jpg": "same"}}}
    b.digests = {".": {eng.FILE_KIND_IMAGES: {"other.jpg": "other"}}}
    sig = ImageSignature(0x3333333333333333, 1000, 1000)
    calls: list[str] = []

    def fake_signature(path):
        name = Path(path).name
        calls.append(name)
        if name == "bad.jpg":
            raise OSError("illisible")
        return sig

    monkeypatch.setattr(wk.eng, "image_signature", fake_signature)
    worker = wk.CompareWorker(a.root, b.root, compare_content=True)
    monkeypatch.setattr(worker, "wait_for_memory", lambda **_kwargs: None)
    worker._fingerprint_visuals(a, b, progress_base=0)
    assert calls == ["bad.jpg", "good.jpg", "other.jpg"]
    assert all(a.visuals["."][eng.FILE_KIND_IMAGES][name] == sig for name in ("bad.jpg", "good.jpg"))
    assert b.visuals["."][eng.FILE_KIND_IMAGES]["other.jpg"] == sig


def test_has_videos_is_computed_once_for_reports(tmp_path):
    class CountingDict(dict):
        def __init__(self, data, counter):
            super().__init__(data)
            self.counter = counter

        def values(self):
            self.counter["values"] += 1
            return super().values()

    counter = {"values": 0}
    a = eng.Structure(tmp_path / "a", files=1, counts={".": 1},
                      kinds=CountingDict({".": {eng.FILE_KIND_VIDEOS: 1}}, counter))
    b = eng.Structure(tmp_path / "b", files=1, counts={".": 1},
                      kinds=CountingDict({".": {eng.FILE_KIND_VIDEOS: 1}}, counter))
    a.digests, b.digests = {}, {}
    cmp = eng.compare(a, b, compare_content=True)
    counter["values"] = 0
    assert cmp.has_videos is True
    assert cmp.has_videos is True
    first = counter["values"]
    assert first >= 1
    csv_text = eng.report_csv(cmp)
    html_text = eng.report_html(cmp)
    text = eng.report_text(cmp)
    assert cmp.has_videos is True and counter["values"] == first
    assert "vidéos" in text.lower() and "non comparées" in text.lower()
    assert "Vidéos non comparées" in html_text
    assert "Vidéos non comparées" in csv_text


def test_fingerprint_interleaves_a_and_b_only_on_distinct_volumes(tmp_path, monkeypatch):
    from azimut.modules.scope import workers as wk

    a = _structure(tmp_path / "a", ("a1.jpg", "a2.jpg"))
    b = _structure(tmp_path / "b", ("b1.jpg", "b2.jpg"))
    worker = wk.CompareWorker(a.root, b.root, compare_content=True)
    seen: list[list[str]] = []

    def fake_native(tasks, _progress_total):
        seen.append([task[3] for task in tasks])
        return [f"d:{task[3]}" for task in tasks]

    monkeypatch.setattr(wk.native, "load", lambda: object())
    monkeypatch.setattr(worker, "_fingerprint_native", fake_native)
    monkeypatch.setattr(worker, "_fingerprint_visuals", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(wk, "_same_volume", lambda *_args: True)
    worker._fingerprint(a, b)
    assert seen[-1] == ["a1.jpg", "a2.jpg", "b1.jpg", "b2.jpg"]
    assert a.digests["."][eng.FILE_KIND_IMAGES]["a1.jpg"] == "d:a1.jpg"
    assert b.digests["."][eng.FILE_KIND_IMAGES]["b2.jpg"] == "d:b2.jpg"

    seen.clear()
    monkeypatch.setattr(wk, "_same_volume", lambda *_args: False)
    worker._fingerprint(a, b)
    assert seen[-1] == ["a1.jpg", "b1.jpg", "a2.jpg", "b2.jpg"]
    assert a.digests["."][eng.FILE_KIND_IMAGES]["a2.jpg"] == "d:a2.jpg"
    assert b.digests["."][eng.FILE_KIND_IMAGES]["b1.jpg"] == "d:b1.jpg"


def test_scan_structure_cancels_inside_large_flat_folder_without_partial_register(tmp_path, monkeypatch):
    root = tmp_path / "flat"
    root.mkdir()
    for i in range(600):
        (root / f"f{i:03d}.jpg").write_bytes(b"x")
    state = {"cancelled": False, "matches": 0}
    real_matches = eng._matches_kinds

    def matches_then_cancel(name, kinds):
        state["matches"] += 1
        if state["matches"] == 100:
            state["cancelled"] = True
        return real_matches(name, kinds)

    monkeypatch.setattr(eng, "_matches_kinds", matches_then_cancel)
    result = eng.scan_structure(root, cancel=lambda: state["cancelled"])
    assert state["matches"] <= 256
    assert "." not in result.counts and result.files == 0
    assert result.file_names == {}
