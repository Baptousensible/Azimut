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
