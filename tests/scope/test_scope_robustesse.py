"""Scope : cas limites (dossiers illisibles, Unicode, liens, mémoire, arbres profonds)."""
from __future__ import annotations

import os
import shutil
import unicodedata

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path

import pytest

from azimut.modules.scope import engine as eng


def _run_worker(worker):
    from PySide6.QtCore import QEventLoop

    loop = QEventLoop()
    out = {}
    worker.completed.connect(lambda r: (out.setdefault("r", r), loop.quit()))
    worker.failed.connect(lambda m: (out.setdefault("err", m), loop.quit()))
    worker.start()
    loop.exec()
    worker.wait()
    return out


def _photo(path: Path, fmt: str) -> None:
    """Petite image structurée pour les empreintes visuelles."""
    Image = pytest.importorskip("PIL.Image")
    from PIL import ImageDraw

    im = Image.new("RGB", (320, 180), (245, 242, 235))
    draw = ImageDraw.Draw(im)
    for y in range(180):
        draw.line([(0, y), (320, y)], fill=(30 + y // 3, 90 + y // 4, 170 - y // 4))
    for x in range(0, 320, 40):
        top = 30 + (x // 8) % 70
        draw.rectangle([x, top, x + 26, top + 90], fill=(240, 120, (x * 3) % 255),
                       outline=(20, 20, 20), width=2)
    draw.ellipse([220, 35, 300, 115], fill=(250, 220, 30), outline=(0, 0, 0), width=3)
    im.save(path, format=fmt)


def test_an_inaccessible_folder_is_never_reported_equal(tmp_path):
    """Un dossier présent mais illisible ne doit jamais passer pour identique ou absent."""
    if not hasattr(os, "geteuid") or os.geteuid() == 0:
        pytest.skip("droits POSIX requis pour simuler un dossier illisible")
    a, b = tmp_path / "a", tmp_path / "b"
    (a / "secret").mkdir(parents=True)
    (a / "secret" / "x.jpg").write_bytes(b"x")
    (b / "secret").mkdir(parents=True)
    (b / "secret" / "x.jpg").write_bytes(b"x")
    try:
        os.chmod(a / "secret", 0)
        sa, sb = eng.scan_structure(a), eng.scan_structure(b)
        assert "secret" in sa.inaccessible and sb.inaccessible == {}
        cmp = eng.compare(sa, sb)
        assert not cmp.identical
        row = next(r for r in cmp.rows if r.folder == "secret")
        assert row.state == eng.STATE_INACCESSIBLE
        assert "secret" in cmp.inaccessible_folders
        assert "Inaccessible" in eng.report_csv(cmp)
        report = eng.report_text(cmp)
        assert "INACCESSIBLE" in report and "non calculable" in report
        html = eng.report_html(cmp)
        assert "Dossiers inaccessibles" in html and "Inaccessible" in html
        assert "hors dossiers inaccessibles" in report and "hors dossiers inaccessibles" in html

        # En audit du contenu, les fichiers de la face lisible restent non vérifiés.
        sa.digests, sb.digests = {}, {}
        for folder, kind, name in eng.iter_files(sb):
            eng.record_digest(sb, folder, kind, name,
                              eng.full_digest(eng.file_path(sb, folder, name)))
        cmp = eng.compare(sa, sb, compare_content=True)
        summary = eng.content_summary(cmp)
        assert summary.different_files == summary.unverified_files == 1
        assert summary.verified_differences == 0
        rows = eng.file_rows(cmp, "secret", eng.FILE_KIND_IMAGES)
        assert len(rows) == 1 and rows[0].unverified and rows[0].state == eng.STATE_DIFF
        assert "secret;" in eng.report_csv(cmp) and ";1\n" in eng.report_csv(cmp)
    finally:
        os.chmod(a / "secret", 0o755)


def test_nfc_nfd_folders_match_and_real_paths_are_used(tmp_path):
    """Été (NFC) et Été (NFD) sont le même dossier, mais les fichiers se lisent au vrai chemin."""
    nfc = "Été"
    nfd = unicodedata.normalize("NFD", nfc)
    assert nfc != nfd
    a, b = tmp_path / "a", tmp_path / "b"
    (a / nfc).mkdir(parents=True)
    (b / nfd).mkdir(parents=True)
    (a / nfc / "f.jpg").write_bytes(b"photo")
    (b / nfd / "f.jpg").write_bytes(b"photo")
    sa, sb = eng.scan_structure(a), eng.scan_structure(b)
    assert set(sa.counts) == {".", nfc} and set(sb.counts) == {".", nfc}
    assert sa.counts[nfc] == sb.counts[nfc] == 1
    assert eng.compare(sa, sb).identical
    for structure in (sa, sb):
        path = eng.file_path(structure, nfc, "f.jpg")
        assert path.is_file() and path.name == "f.jpg"
        assert eng.full_digest(path) is not None


def test_colliding_unicode_folders_stay_distinct(tmp_path):
    """Deux dossiers qui ne diffèrent que par la forme Unicode ne sont jamais fusionnés."""
    nfc = "Été"
    nfd = unicodedata.normalize("NFD", nfc)
    a, b = tmp_path / "a", tmp_path / "b"
    (a / nfc).mkdir(parents=True)
    try:
        (a / nfd).mkdir(parents=True)
    except FileExistsError:
        pytest.skip("système de fichiers qui fusionne les formes Unicode NFC/NFD")
    (a / nfc / "un.jpg").write_bytes(b"1")
    (a / nfd / "un.jpg").write_bytes(b"1")
    (a / nfd / "deux.jpg").write_bytes(b"2")
    (b / nfc).mkdir(parents=True)
    (b / nfc / "un.jpg").write_bytes(b"1")
    sa, sb = eng.scan_structure(a), eng.scan_structure(b)
    assert len(sa.counts) == 3                     # « . » + les deux dossiers distincts
    assert sorted(sa.counts[key] for key in sa.counts if key != ".") == [1, 2]
    paths = {eng.folder_path(sa, key).name for key in sa.counts if key != "."}
    assert paths == {nfc, nfd}
    cmp = eng.compare(sa, sb)
    assert not cmp.identical
    extra = [r for r in cmp.rows if r.folder != "." and r.folder not in sb.counts]
    assert len(extra) == 1 and extra[0].count_a == 2 and extra[0].state == eng.STATE_ONLY_A


def test_child_of_colliding_unicode_folder_keeps_its_parent(tmp_path):
    """Un enfant d'un homonyme Unicode gardé à part ne fusionne pas avec le canonique."""
    nfc = "Été"
    nfd = unicodedata.normalize("NFD", nfc)
    a, b = tmp_path / "a", tmp_path / "b"
    (a / nfc).mkdir(parents=True)
    try:
        (a / nfd).mkdir()
    except FileExistsError:
        pytest.skip("système de fichiers qui fusionne les formes Unicode NFC/NFD")
    (a / nfd / "sub").mkdir(parents=True)
    (a / nfd / "sub" / "x.jpg").write_bytes(b"x")
    (b / nfc / "sub").mkdir(parents=True)
    (b / nfc / "sub" / "x.jpg").write_bytes(b"x")
    sa, sb = eng.scan_structure(a), eng.scan_structure(b)
    keys_a = {key for key in sa.counts if key != "."}
    keys_b = {key for key in sb.counts if key != "."}
    assert nfc in keys_a and nfc in keys_b
    # Les deux chemins « sub » sont distincts et rattachés chacun à leur vrai parent.
    assert len(keys_a) == 3 and len(keys_b) == 2
    sub_a = next(key for key in keys_a if key.endswith("sub"))
    assert sa.parents[sub_a] == nfd and sb.parents["Été/sub"] == nfc
    assert eng.compare(sa, sb).differences()


def test_symlinks_are_refused_by_exact_and_visual_fingerprints(tmp_path):
    target = tmp_path / "outside.jpg"
    _photo(target, "JPEG")
    root = tmp_path / "root"
    root.mkdir()
    link = root / "lien.jpg"
    os.symlink(target, link)
    assert eng.full_digest(target) is not None
    with pytest.raises(OSError, match="lien symbolique"):
        eng.full_digest(link)
    with pytest.raises(OSError, match="lien symbolique"):
        eng.image_signature(link)


def test_duplicate_plus_reencoded_image_is_matched_visually(tmp_path, qapp):
    """Un doublon exact resté en surnombre face à un réencodage doit être analysé."""
    from azimut.modules.scope.workers import CompareWorker

    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    Image = pytest.importorskip("PIL.Image")
    _photo(a / "original.jpg", "JPEG")
    shutil.copyfile(a / "original.jpg", a / "copie.jpg")      # doublon exact côté mère
    shutil.copyfile(a / "original.jpg", b / "original.jpg")
    with Image.open(a / "original.jpg") as im:                 # mêmes pixels, autres octets
        im.save(b / "converti.png", format="PNG")

    result = _run_worker(CompareWorker(a, b, compare_content=True))
    assert "err" not in result, result.get("err")
    cmp = result["r"]
    assert eng.file_differences(cmp) == 0 and cmp.identical
    rows = eng.file_rows(cmp, ".", eng.FILE_KIND_IMAGES)
    assert len(rows) == 2
    assert any(row.visual and row.state == eng.STATE_EQUAL for row in rows)
    # Le doublon en surnombre a bien reçu une empreinte visuelle, comme le réencodage.
    assert set(cmp.a.visuals["."][eng.FILE_KIND_IMAGES]) == {"original.jpg", "copie.jpg"}
    assert set(cmp.b.visuals["."][eng.FILE_KIND_IMAGES]) == {"converti.png"}


def test_dhash_file_and_signature_enforce_the_pixel_budget(tmp_path, monkeypatch):
    from azimut.core.imagehash import dhash_file

    path = tmp_path / "photo.jpg"
    _photo(path, "JPEG")
    assert dhash_file(path, max_pixels=1_000_000)[1:] == (320, 180)
    with pytest.raises(ValueError, match="trop grande"):
        dhash_file(path, max_pixels=1000)
    monkeypatch.setattr(eng, "VISUAL_MAX_PIXELS", 1000)
    with pytest.raises(OSError, match="trop grande"):
        eng.image_signature(path)


def test_deep_tree_and_search_do_not_hit_the_recursion_limit(qapp):
    from azimut.modules.scope.treeview import ComparisonTree

    count = 1050
    keys, parts = ["."], []
    for i in range(count):
        parts.append(f"d{i}")
        keys.append("/".join(parts))
    counts_a = {key: 1 for key in keys}
    counts_b = dict(counts_a)
    counts_b[keys[-1]] = 2
    cmp = eng.compare(eng.Structure(Path("/mere"), counts=counts_a, folders=count),
                      eng.Structure(Path("/fille"), counts=counts_b, folders=count))
    assert len(eng.tree_rows(cmp)) == count + 1
    assert [row.folder for row in eng.tree_rows(cmp, only_differences=True)] == keys

    tree = ComparisonTree()
    try:
        tree.set_comparison(cmp)
        assert len(tree.folders()) == count + 1
        assert tree.kind_view.model().row_count() >= count + 1
        tree.set_tree_mode("folders")
        assert tree.view.row_count() >= count + 1
        tree.set_search("d1049")
        assert tree.search_result_count() == 1
        assert len(tree.folders()) == count + 1     # le chemin du résultat reste visible
    finally:
        tree.close()


def test_reports_and_export_survive_non_utf8_folder_names(tmp_path):
    bad = "dossier\udcff"
    cmp = eng.Comparison(eng.Structure(Path("/mere")), eng.Structure(Path("/fille")),
                         [eng.Row(bad, 1, 2)])
    for report in (eng.report_csv(cmp), eng.report_text(cmp), eng.report_html(cmp)):
        assert "\udcff" not in report
        assert "\ufffd" in report
        report.encode("utf-8")
    out = tmp_path / "export.txt"
    from azimut.core.fsutil import atomic_write_text
    atomic_write_text(out, eng.report_text(cmp))
    assert "\ufffd" in out.read_text(encoding="utf-8")


def test_rebuild_and_failure_release_models_and_stale_results(qapp, tmp_path):
    from PySide6.QtCore import QCoreApplication, QEvent
    from shiboken6 import isValid

    from azimut.modules.scope import MODULE
    from azimut.modules.scope.treeview import ComparisonTree
    from azimut.modules.scope.window import ScopeWindow

    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "x.jpg").write_bytes(b"x")
    (b / "x.jpg").write_bytes(b"y")
    cmp = eng.compare(eng.scan_structure(a), eng.scan_structure(b))
    tree = ComparisonTree()
    try:
        tree.set_comparison(cmp)
        old_kind, old_model = tree._kind_model, tree._model
        tree.set_search("x")
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert not isValid(old_kind) and not isValid(old_model)
    finally:
        tree.close()

    w = ScopeWindow(MODULE)
    try:
        w._cmp = cmp
        w._render()
        w.copy_button.setEnabled(True)
        w.export_button.setEnabled(True)
        seen = {}
        w.run_worker = lambda worker, **kwargs: seen.update(kwargs)
        w.field_a.set_path(str(a))
        w.field_b.set_path(str(b))
        w.on_run()
        assert callable(seen.get("on_cancelled"))
        w._on_cancelled()
        assert w._cmp is None and w.tree.folders() == []
        assert not w.copy_button.isEnabled() and not w.export_button.isEnabled()
        assert not w.search.isEnabled()

        w._cmp = cmp
        w._render()
        w._on_failed("erreur simulée")
        assert w._cmp is None and w.tree.folders() == []
        w._cmp = cmp
        w._render()
        called = []
        w._fit_results_height = lambda: called.append(True)
        w._on_diff_toggled(True)
        assert called
    finally:
        w.close()
        w.deleteLater()
        qapp.processEvents()


def test_content_audit_without_difference_does_not_expand_families(qapp, tmp_path):
    from azimut.modules.scope.treeview import KIND_ROLE, ComparisonTree

    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "same.jpg").write_bytes(b"meme contenu")
    (b / "same.jpg").write_bytes(b"meme contenu")
    sa, sb = eng.scan_structure(a), eng.scan_structure(b)
    for structure in (sa, sb):
        structure.digests = {}
        for folder, kind, name in eng.iter_files(structure):
            eng.record_digest(structure, folder, kind, name,
                              eng.full_digest(eng.file_path(structure, folder, name)))
    cmp = eng.compare(sa, sb, compare_content=True)
    tree = ComparisonTree()
    try:
        tree.set_comparison(cmp)
        model = tree.kind_view.model()
        root = tree.kind_view.folder_index(".")
        assert tree.kind_view.isExpanded(root)
        assert model.rowCount(root) >= 1
        folder_item = model.itemFromIndex(root)
        category = next(folder_item.child(r) for r in range(folder_item.rowCount())
                        if folder_item.child(r).data(KIND_ROLE) == eng.FILE_KIND_IMAGES)
        assert not tree.kind_view.isExpanded(category.index())     # famille repliée
        assert model.rowCount(category.index()) == 1               # simple placeholder
        assert tree.kind_view.model().row_count() < 100             # pas tout l'arbre matérialisé

        # Tout déplier / tout replier n'agit que sur la vue active.
        tree.set_tree_mode("folders")
        side_model = tree.view.left_view.model()
        category_item = side_model.category_items()[
            side_model._category_key(".", eng.FILE_KIND_IMAGES)]
        assert not tree.view.left_view.isExpanded(category_item.index())
        tree.collapse_all()
        assert not tree.view.left_view.isExpanded(side_model.folder_index("."))
        tree.set_tree_mode("kinds")
        assert tree.kind_view.isExpanded(tree.kind_view.folder_index("."))
        tree.collapse_all()
        assert not tree.kind_view.isExpanded(tree.kind_view.folder_index("."))
    finally:
        tree.close()


def test_html_keeps_indentation_with_css_and_folder_class():
    cmp = eng.Comparison(eng.Structure(Path("/mere")), eng.Structure(Path("/fille")),
                         [eng.Row(".", 0, 0), eng.Row("  indente", 1, 2)])
    html = eng.report_html(cmp)
    assert 'class="folder"' in html and "td.folder{white-space:pre}" in html
    assert 'class="folder">└──   indente</td>' in html


def test_window_export_handles_a_non_utf8_name(qapp, tmp_path, monkeypatch):
    from azimut.modules.scope import MODULE
    from azimut.modules.scope import window as scope_window
    from azimut.modules.scope.window import ScopeWindow

    cmp = eng.Comparison(eng.Structure(Path("/mere")), eng.Structure(Path("/fille")),
                         [eng.Row("dossier\udcff", 1, 2)])
    out = tmp_path / "rapport.txt"
    monkeypatch.setattr(scope_window, "choose_save_file", lambda *a, **k: str(out))
    w = ScopeWindow(MODULE)
    try:
        w._cmp = cmp
        w._render()
        w._export()
        assert out.is_file()
        text = out.read_text(encoding="utf-8")
        assert "\ufffd" in text and "\udcff" not in text
    finally:
        w.close()
        w.deleteLater()
        qapp.processEvents()


def test_cancelling_a_real_run_clears_the_previous_comparison(qapp, tmp_path, monkeypatch):
    import threading
    import time

    from PySide6.QtCore import Signal
    from PySide6.QtTest import QTest

    from azimut.core.workers import BaseWorker
    from azimut.modules.scope import MODULE
    from azimut.modules.scope import window as scope_window
    from azimut.modules.scope.window import ScopeWindow

    class WaitingWorker(BaseWorker):
        steps_planned = Signal(object)

        def __init__(self, *args, **kwargs):
            super().__init__()
            self.started = threading.Event()

        def do_work(self):
            self.started.set()
            while not self.is_cancelled():
                time.sleep(0.01)
            self.check_cancelled()

    monkeypatch.setattr(scope_window, "CompareWorker", WaitingWorker)
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "x.jpg").write_bytes(b"x")
    (b / "x.jpg").write_bytes(b"y")
    cmp = eng.compare(eng.scan_structure(a), eng.scan_structure(b))
    w = ScopeWindow(MODULE)
    try:
        w.field_a.set_path(str(a))
        w.field_b.set_path(str(b))
        for check in w.type_checks.values():
            check.setChecked(True)
        w._cmp = cmp
        w._render()
        w.on_run()
        worker = w._worker
        assert isinstance(worker, WaitingWorker)
        deadline = time.monotonic() + 5
        while not worker.started.is_set() and time.monotonic() < deadline:
            QTest.qWait(10)
        assert worker.started.is_set()
        w.cancel_current()
        deadline = time.monotonic() + 5
        while w.is_busy() and time.monotonic() < deadline:
            QTest.qWait(10)
        assert not w.is_busy()
        assert w._cmp is None and w.tree.folders() == []
        assert not w.copy_button.isEnabled() and not w.export_button.isEnabled()
    finally:
        w.close()
        w.deleteLater()
        qapp.processEvents()


def test_hidden_view_and_base_nodes_are_not_rebuilt_on_each_search(qapp, monkeypatch):
    """Une recherche ne reconstruit que la vue active, et les nœuds de base restent en cache."""
    from azimut.modules.scope import treeview as tv
    from azimut.modules.scope.treeview import ComparisonTree

    def make_struct(root: Path, n: int = 120) -> eng.Structure:
        counts: dict[str, int] = {".": 0}
        kinds: dict[str, dict[str, int]] = {".": {}}
        names: dict[str, dict[str, tuple[str, ...]]] = {".": {}}
        parents: dict[str, str | None] = {".": None}
        for i in range(n):
            folder = f"dossier{i}"
            counts[folder] = 1
            counts["."] = counts.get(".", 0) + 1
            kinds[folder] = {eng.FILE_KIND_IMAGES: 1}
            names[folder] = {eng.FILE_KIND_IMAGES: (f"photo{i}.jpg",)}
            parents[folder] = "."
        return eng.Structure(Path(root), folders=n, files=n, counts=counts,
                             kinds=kinds, file_names=names, parents=parents)

    cmp = eng.compare(make_struct("/mere"), make_struct("/fille"))
    counts = {"nodes": 0, "cmp": 0, "kind": 0, "side": 0}
    original_build = tv._build_nodes

    def counted_build(comparison, only_differences):
        counts["nodes"] += 1
        return original_build(comparison, only_differences)

    monkeypatch.setattr(tv, "_build_nodes", counted_build)
    for cls, key in ((tv._CompareModel, "cmp"), (tv._KindModel, "kind"), (tv._SideModel, "side")):
        original_init = cls.__init__

        def counted_init(self, *args, _init=original_init, _key=key, **kwargs):
            counts[_key] += 1
            _init(self, *args, **kwargs)

        monkeypatch.setattr(cls, "__init__", counted_init)

    tree = ComparisonTree()
    try:
        tree.set_comparison(cmp)
        assert counts["nodes"] == 1
        assert counts["cmp"] == 1 and counts["kind"] == 1 and counts["side"] == 0
        full_nodes = tree._base_nodes(False)
        before_children = [len(node.children) for node in full_nodes]

        counts.update(nodes=0, cmp=0, kind=0, side=0)
        tree.set_search("dossier42")
        assert counts["nodes"] == 0              # arbre de base réutilisé
        assert counts["cmp"] == 1 and counts["kind"] == 1 and counts["side"] == 0
        assert [len(node.children) for node in full_nodes] == before_children  # cache intact
        assert tree.folders() == [".", "dossier42"]

        counts.update(nodes=0, cmp=0, kind=0, side=0)
        tree.set_search("dossier7")
        assert counts["nodes"] == 0 and counts["kind"] == 1 and counts["side"] == 0

        counts.update(nodes=0, cmp=0, kind=0, side=0)
        tree.set_search("")
        assert counts["nodes"] == 0 and counts["kind"] == 1 and counts["side"] == 0
        assert len(tree.folders()) == len(cmp.rows)

        # La vue face-à-face n'est construite qu'au passage en mode « folders ».
        counts.update(nodes=0, cmp=0, kind=0, side=0)
        tree.set_tree_mode("folders")
        assert counts["nodes"] == 0 and counts["side"] == 2 and counts["kind"] == 0
        counts.update(nodes=0, cmp=0, kind=0, side=0)
        tree.set_search("dossier42")
        assert counts["nodes"] == 0 and counts["side"] == 2 and counts["kind"] == 0   # une seule vue reconstruite

        counts.update(nodes=0, cmp=0, kind=0, side=0)
        tree.set_search("")
        assert counts["nodes"] == 0 and counts["side"] == 2 and counts["kind"] == 0
        counts.update(nodes=0, cmp=0, kind=0, side=0)
        tree.set_tree_mode("kinds")
        assert counts["nodes"] == 0 and counts["side"] == 0 and counts["kind"] == 1
        assert len(tree.folders()) == len(cmp.rows)
    finally:
        tree.close()


def test_tooltips_escape_html_from_folder_and_file_names(qapp, tmp_path):
    """Un nom contenant du HTML reste littéral dans toutes les infobulles de Scope."""
    from PySide6.QtCore import Qt

    from azimut.modules.scope.treeview import ComparisonTree

    if os.name == "nt":                 # '<', '>' et ':' sont interdits dans un nom Windows
        html_folder, folder_escaped, folder_raw = "a&b gras", "a&amp;b gras", "a&b"
        html_file, file_escaped, file_raw = "x&y.jpg", "x&amp;y.jpg", "x&y"
    else:
        html_folder, folder_escaped, folder_raw = "<b>gras", "&lt;b&gt;gras", "<b>"
        html_file, file_escaped, file_raw = "<i>photo.jpg", "&lt;i&gt;photo.jpg", "<i>"
    root_a, root_b = tmp_path / "mere", tmp_path / "fille"
    for root in (root_a, root_b):
        (root / html_folder).mkdir(parents=True)
        (root / html_folder / html_file).write_bytes(b"x")
    tree = ComparisonTree()
    try:
        tree.set_comparison(eng.compare(eng.scan_structure(root_a), eng.scan_structure(root_b)))

        model = tree.kind_view.model()
        folder_index = tree.kind_view.folder_index(html_folder)
        folder_tip = model.itemFromIndex(folder_index).toolTip()
        assert folder_tip.startswith("<qt>")
        assert folder_escaped in folder_tip and folder_raw not in folder_tip

        tree.kind_view.expand(folder_index)
        category = model.category_items()[(html_folder, eng.FILE_KIND_IMAGES)]
        tree.kind_view.expand(category.index())
        file_tip = model.itemFromIndex(model.index(0, 0, category.index())).toolTip()
        assert file_tip.startswith("<qt>") and file_raw not in file_tip

        compare_tip = tree._model.data(tree._model.folder_index(html_folder),
                                       Qt.ItemDataRole.ToolTipRole)
        assert compare_tip.startswith("<qt>") and folder_escaped in compare_tip
        assert folder_raw not in compare_tip

        tree.set_tree_mode("folders")
        left = tree.view.left_view
        side_model = left.model()
        side_folder = side_model.folder_index(html_folder)
        side_tip = side_model.itemFromIndex(side_folder).toolTip()
        assert side_tip.startswith("<qt>")
        assert folder_escaped in side_tip and folder_raw not in side_tip
        header_tip = side_model.headerData(0, Qt.Orientation.Horizontal,
                                           Qt.ItemDataRole.ToolTipRole)
        assert isinstance(header_tip, str) and header_tip.startswith("<qt>")

        left.expand(side_folder)
        side_category = side_model.category_items()[
            side_model._category_key(html_folder, eng.FILE_KIND_IMAGES)]
        left.expand(side_category.index())
        side_file_tip = side_model.itemFromIndex(
            side_model.index(0, 0, side_category.index())).toolTip()
        assert side_file_tip.startswith("<qt>")
        assert file_escaped in side_file_tip and file_raw not in side_file_tip
    finally:
        tree.close()
