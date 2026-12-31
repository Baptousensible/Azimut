"""Scope : régressions du lot R10 (performance, budget et travail hors fil UI)."""
from __future__ import annotations

import gc
import os
import threading
import time
import weakref

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path

from azimut.modules.scope import engine as eng


def _structure(root: Path, folder: str, names: tuple[str, ...]) -> eng.Structure:
    return eng.Structure(
        root,
        folders=1 if folder else 0,
        files=len(names),
        counts={".": 1, folder: len(names)} if folder else {".": len(names)},
        kinds={".": {}, folder: {eng.FILE_KIND_IMAGES: len(names)}} if folder
        else {".": {eng.FILE_KIND_IMAGES: len(names)}},
        file_names={".": {}, folder: {eng.FILE_KIND_IMAGES: names}} if folder
        else {".": {eng.FILE_KIND_IMAGES: names}},
        parents={".": None, folder: "."} if folder else {".": None},
    )


def _many_cmp(tmp_path: Path, count: int = 3000) -> eng.Comparison:
    names = tuple(f"IMG_{i:05d}.jpg" for i in range(count))
    a = _structure(tmp_path / "mere", "many", names)
    b = _structure(tmp_path / "fille", "many", names[1:])
    return eng.compare(a, b)


def _small_cmp(tmp_path: Path, equal: bool = True) -> eng.Comparison:
    names = ("a.jpg", "b.jpg")
    a = _structure(tmp_path / "mere", "sub", names)
    b = _structure(tmp_path / "fille", "sub", names if equal else names[1:])
    return eng.compare(a, b)


def _visible_placeholders(view) -> bool:
    from PySide6.QtCore import QModelIndex

    from azimut.modules.scope.tree_model import PLACEHOLDER_ROLE

    model = view.model()
    if model is None:
        return False

    def walk(parent: QModelIndex) -> bool:
        for row in range(model.rowCount(parent)):
            index = model.index(row, 0, parent)
            if index.data(PLACEHOLDER_ROLE):
                return True
            if view.isExpanded(index) and walk(index):
                return True
        return False

    return walk(QModelIndex())


def _wait_until(qapp, predicate, timeout: float = 5.0) -> None:
    from PySide6.QtTest import QTest

    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        qapp.processEvents()
        QTest.qWait(10)
    assert predicate()


def _wait_keys(qapp, predicate, timeout: float = 5.0) -> None:
    from PySide6.QtTest import QTest

    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        QTest.qWait(10)
    assert predicate()


def _ready_hashed(root: Path) -> eng.Structure:
    structure = eng.scan_structure(root)
    structure.digests = {}
    for folder, kind, name in eng.iter_files(structure):
        if eng.content_audited(kind):
            digest = eng.full_digest(eng.file_path(structure, folder, name))
            assert digest is not None
            eng.record_digest(structure, folder, kind, name, digest)
    return structure


def test_r10_n1_cancel_and_done_rebuild_once_and_keep_search(qapp, tmp_path):
    from azimut.modules.scope import MODULE
    from azimut.modules.scope.window import ScopeWindow

    cmp = _small_cmp(tmp_path)
    w = ScopeWindow(MODULE)
    try:
        w._cmp = cmp
        w._render()
        w.tree.set_search("a.jpg")
        calls: list[int] = []
        original = w.tree._rebuild

        def counted(*args, **kwargs):
            calls.append(1)
            return original(*args, **kwargs)

        w.tree._rebuild = counted
        w._on_cancelled()
        assert calls == [1]                 # pas de reconstruction de l'ancien arbre
        assert w.search.text() == "" and w._cmp is None
    finally:
        w.close()

    w = ScopeWindow(MODULE)
    try:
        w._cmp = cmp
        w._render()
        w.search.setText("a.jpg")
        w.tree.set_search("a.jpg")
        calls = []
        original = w.tree._rebuild

        def counted(*args, **kwargs):
            calls.append(1)
            return original(*args, **kwargs)

        w.tree._rebuild = counted
        w._on_done(eng.compare(cmp.a, cmp.b))
        assert calls == [1]                 # nouvelle analyse : un seul rendu
        assert w.search.text() == ""
        assert w.tree.search_result_count() == 0
    finally:
        w.close()


def test_r10_p1_no_compare_model_and_same_preorder(qapp, tmp_path):
    from azimut.modules.scope import tree_model as tm
    from azimut.modules.scope.treeview import ComparisonTree

    assert not hasattr(tm, "_CompareModel")
    tree = ComparisonTree()
    try:
        tree.set_comparison(_small_cmp(tmp_path))
        assert not hasattr(tree, "_model")
        roots = tree._base_nodes(False)
        assert tree.folders() == [node.folder for node in tm._walk(roots)]
    finally:
        tree.close()


def test_r10_p2_p3_budget_and_f7_opens_target(qapp, tmp_path):
    from azimut.modules.scope.tree_model import FILE_ROLE, FILES_LOADED_ROLE, KIND_ROLE
    from azimut.modules.scope.treeview import ComparisonTree

    tree = ComparisonTree()
    try:
        tree.set_comparison(_many_cmp(tmp_path))
        model = tree._kind_model
        assert model is not None
        category = next(iter(model.category_items().values()))
        assert not tree.kind_view.isExpanded(category.index())
        assert bool(category.data(FILES_LOADED_ROLE)) is False
        assert model.row_count() < 3000

        tree.set_tree_mode("folders")
        side = tree.view.left_view.model()
        cat_index = next(iter(side.category_items().values())).index()
        assert not tree.view.left_view.isExpanded(cat_index)
        assert not tree.view.right_view.isExpanded(
            tree.view.right_view.item_index(side._category_key("many", eng.FILE_KIND_IMAGES)))

        tree.select_next_difference()
        current = tree.view.left_view.currentIndex()
        assert current.isValid() and current.data(FILE_ROLE)
        assert current.parent().data(KIND_ROLE) == eng.FILE_KIND_IMAGES
        assert tree.view.left_view.isExpanded(current.parent())
    finally:
        tree.close()

    # Recherche large : les familles restent repliées au-delà du budget.
    equal = _structure(tmp_path / "same_a", "many",
                      tuple(f"IMG_{i:05d}.jpg" for i in range(3000)))
    tree = ComparisonTree()
    try:
        tree.set_comparison(eng.compare(equal, eng.compare(equal, equal).b))
        tree.set_search("img")
        assert tree.search_result_count() == 1
        model = tree._kind_model
        assert model is not None
        category = next(iter(model.category_items().values()))
        assert not tree.kind_view.isExpanded(category.index())
        assert model.row_count() < 3000
        tree.set_tree_mode("folders")
        tree.set_search("img")
        left = tree.view.left_view.model()
        cat = next(iter(left.category_items().values())).index()
        assert not tree.view.left_view.isExpanded(cat)
        assert left.rowCount(cat) == 1
        assert not left.index(0, 0, cat).data(FILE_ROLE)
    finally:
        tree.close()


def test_r10_p4_expand_all_opens_folders_not_families(qapp, tmp_path):
    from azimut.modules.scope.tree_model import FILES_LOADED_ROLE
    from azimut.modules.scope.treeview import ComparisonTree

    tree = ComparisonTree()
    try:
        tree.set_comparison(_small_cmp(tmp_path))
        tree.collapse_all()
        tree.expand_all()
        model = tree._kind_model
        assert tree.kind_view.isExpanded(tree.kind_view.folder_index("sub"))
        for item in model.category_items().values():
            assert not tree.kind_view.isExpanded(item.index())
            assert bool(item.data(FILES_LOADED_ROLE)) is False
        assert not _visible_placeholders(tree.kind_view)

        tree.set_tree_mode("folders")
        tree.collapse_all()
        tree.expand_all()
        left = tree.view.left_view
        side = left.model()
        assert left.isExpanded(side.folder_index("sub"))
        for item in side.category_items().values():
            assert not left.isExpanded(item.index())
            assert bool(item.data(FILES_LOADED_ROLE)) is False
        assert not _visible_placeholders(left)
        right = tree.view.right_view.model()
        for item in right.category_items().values():
            assert not tree.view.right_view.isExpanded(item.index())
            assert bool(item.data(FILES_LOADED_ROLE)) is False
    finally:
        tree.close()


def test_r10_p5_row_count_limit_and_fit_height(qapp, tmp_path):
    from azimut.modules.scope import MODULE
    from azimut.modules.scope.treeview import ComparisonTree
    from azimut.modules.scope.window import ScopeWindow

    tree = ComparisonTree()
    try:
        tree.set_comparison(_small_cmp(tmp_path))
        full = tree.row_count()
        assert full > 2
        assert tree.row_count(limit=2) == 2
        assert tree.has_rows()
    finally:
        tree.close()

    w = ScopeWindow(MODULE)
    try:
        w._cmp = _small_cmp(tmp_path)
        w._render()
        seen: list[int | None] = []
        original = w.tree.row_count

        def counted(limit=None):
            seen.append(limit)
            return original(limit)

        w.tree.row_count = counted
        w._fit_results_height()
        assert seen and seen[0] is not None and seen[0] >= 1
    finally:
        w.close()


def test_r10_p6_shared_cache_and_tips(qapp, tmp_path, monkeypatch):
    from azimut.modules.scope import MODULE  # noqa: F401 - application Qt
    from azimut.modules.scope.treeview import ComparisonTree

    calls = 0
    original = eng.file_rows

    def counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(eng, "file_rows", counted)
    tree = ComparisonTree()
    try:
        tree.set_comparison(_small_cmp(tmp_path))
        tree.set_tree_mode("folders")
        left = tree.view.left_view
        right = tree.view.right_view
        left_model, right_model = left.model(), right.model()
        assert left_model._file_rows_cache is right_model._file_rows_cache
        assert left_model._category_tips is right_model._category_tips
        tree.view.expand_category("sub", eng.FILE_KIND_IMAGES)
        assert left_model._file_rows_cache is not None
        assert calls == 1
        left_item = next(iter(left_model.category_items().values()))
        right_item = next(iter(right_model.category_items().values()))
        assert left_item.index().isValid() and right_item.index().isValid()
        assert left_item.toolTip() == right_item.toolTip()
        assert left_item.toolTip().startswith("<qt>")
        assert len(left_model._file_rows_cache) >= 2
    finally:
        tree.close()


def test_r10_p7_no_collapse_all_on_fresh_models(qapp, tmp_path, monkeypatch):
    from azimut.modules.scope import tree_model as tm
    from azimut.modules.scope import treeview as tv
    from azimut.modules.scope.treeview import ComparisonTree

    calls = 0
    kind_collapse = tm._KindTreeView.collapseAll
    side_collapse = tv._SideTreeView.collapseAll

    def counted_kind(self):
        nonlocal calls
        calls += 1
        return kind_collapse(self)

    def counted_side(self):
        nonlocal calls
        calls += 1
        return side_collapse(self)

    monkeypatch.setattr(tm._KindTreeView, "collapseAll", counted_kind)
    monkeypatch.setattr(tv._SideTreeView, "collapseAll", counted_side)
    tree = ComparisonTree()
    try:
        tree.set_comparison(_small_cmp(tmp_path))
        tree.set_tree_mode("folders")
        tree.set_search("a")
        tree.set_search("")
        assert calls == 0                   # jamais de repli sur un modèle neuf
    finally:
        tree.close()


def test_r10_p8_export_only_chosen_format_and_bytes(qapp, tmp_path, monkeypatch):
    from azimut.modules.scope import MODULE
    from azimut.modules.scope import window as scope_window
    from azimut.modules.scope.window import ScopeWindow

    cmp = _small_cmp(tmp_path)
    w = ScopeWindow(MODULE)
    try:
        w._cmp = cmp
        w._render()
        calls = 0
        original_text = eng.report_text

        def counted_text(*args, **kwargs):
            nonlocal calls
            calls += 1
            return original_text(*args, **kwargs)

        monkeypatch.setattr(eng, "report_text", counted_text)
        for suffix, builder in ((".csv", eng.report_csv), (".html", eng.report_html),
                                (".txt", original_text)):
            target = tmp_path / f"rapport{suffix}"
            monkeypatch.setattr(scope_window, "choose_save_file", lambda *a, _target=target, **k: str(_target))
            expected = builder(cmp, w.chk_diff.isChecked()).encode("utf-8")
            before = calls
            w._export()
            _wait_keys(qapp, lambda t=target: t.is_file() and w._report_worker is None)
            assert target.read_bytes() == expected
            if suffix == ".csv":
                assert calls == before         # CSV n'appelle jamais report_text
            if suffix == ".txt":
                assert calls == before + 1
    finally:
        w.close()


def test_r10_n2_swap_does_not_touch_disk_while_busy(qapp, tmp_path, monkeypatch):
    from azimut.modules.scope import MODULE
    from azimut.modules.scope import window as scope_window
    from azimut.modules.scope.window import ScopeWindow

    w = ScopeWindow(MODULE)
    try:
        w.field_a.set_path(str(tmp_path / "a"))
        w.field_b.set_path(str(tmp_path / "b"))
        monkeypatch.setattr(type(w), "is_busy", lambda self: True)
        monkeypatch.setattr(scope_window, "_same_folder",
                            lambda *a, **k: (_ for _ in ()).throw(AssertionError("disque")))
        w._update_swap_enabled()
        assert not w.btn_swap.isEnabled()
    finally:
        w.close()


def test_r10_a1_recompare_runs_off_ui_thread_and_keeps_search(qapp, tmp_path, monkeypatch):
    from azimut.modules.scope import MODULE
    from azimut.modules.scope.window import ScopeWindow

    root_a, root_b = tmp_path / "a", tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    (root_a / "Voyage").mkdir()
    (root_b / "Voyage").mkdir()
    (root_a / "Voyage" / "ancien.jpg").write_bytes(b"photo")
    (root_b / "Voyage" / "nouveau.jpg").write_bytes(b"photo")
    s_a, s_b = _ready_hashed(root_a), _ready_hashed(root_b)
    w = ScopeWindow(MODULE)
    try:
        w._cmp = eng.compare(s_a, s_b)
        w._render()
        w.search.setText("voyage")
        w.tree.set_search("voyage")
        assert w.tree.search_result_count() >= 1
        main_thread = threading.get_ident()
        seen_threads: list[int] = []
        original = eng.compare

        def recorded(*args, **kwargs):
            seen_threads.append(threading.get_ident())
            return original(*args, **kwargs)

        monkeypatch.setattr(eng, "compare", recorded)
        w.chk_content.setChecked(True)
        _wait_until(qapp, lambda: w._cmp is not None and w._cmp.compare_content
                    and w.chk_content.isEnabled())
        assert main_thread not in seen_threads
        assert w.search.text() == "voyage"
        assert w.tree.search_result_count() >= 1
        w.chk_content.setChecked(False)
        _wait_until(qapp, lambda: w._cmp is not None and not w._cmp.compare_content
                    and w.chk_content.isEnabled())
        assert main_thread not in seen_threads
    finally:
        w.close()


def test_r10_a2_releases_hidden_models_and_old_cmp(qapp, tmp_path):
    from azimut.modules.scope.treeview import ComparisonTree

    tree = ComparisonTree()
    try:
        cmp = _small_cmp(tmp_path)
        reference = weakref.ref(cmp)
        tree.set_comparison(cmp)
        tree.set_tree_mode("folders")
        assert tree.view.left_view.model() is not None
        del cmp
        tree.set_comparison(None)
        gc.collect()
        assert reference() is None
        assert tree._nodes_cmp is None and tree._nodes_cache == {}
        assert tree._kind_model is None
        assert tree.view.left_view.model() is None
        assert tree.folders() == []
    finally:
        tree.close()


def test_r10_a3_no_state_capture_on_next_search_character(qapp, tmp_path, monkeypatch):
    from azimut.modules.scope.treeview import ComparisonTree

    tree = ComparisonTree()
    try:
        tree.set_comparison(_small_cmp(tmp_path))
        calls = 0
        original = tree.kind_view.expanded_folders

        def counted():
            nonlocal calls
            calls += 1
            return original()

        monkeypatch.setattr(tree.kind_view, "expanded_folders", counted)
        tree.set_search("a")
        calls = 0
        tree.set_search("aj")
        assert calls == 0
    finally:
        tree.close()


def test_r10_a4_counts_and_summary_cached_per_comparison(qapp, tmp_path, monkeypatch):
    from azimut.modules.scope.treeview import ComparisonTree

    cmp = _small_cmp(tmp_path)
    tree = ComparisonTree()
    try:
        tree.set_comparison(cmp)
        state_calls = 0
        row_state = eng.row_state
        summary_calls = 0
        summary = eng.content_summary

        def counted_state(*args, **kwargs):
            nonlocal state_calls
            state_calls += 1
            return row_state(*args, **kwargs)

        def counted_summary(*args, **kwargs):
            nonlocal summary_calls
            summary_calls += 1
            return summary(*args, **kwargs)

        monkeypatch.setattr(eng, "row_state", counted_state)
        monkeypatch.setattr(eng, "content_summary", counted_summary)
        tree._counts_cmp = None             # force un premier comptage instrumenté
        tree._counts_cache = None
        tree.counts()
        first = state_calls
        assert first == len(cmp.rows)
        tree.counts()
        assert state_calls == first         # deuxième appel : cache, aucun row_state
        assert summary_calls == 0           # résumé déjà en cache pour ce cmp
        tree._update_stats()
        tree._update_gap()
        tree.set_search("a")
        tree.set_search("")
        assert summary_calls == 0           # toujours un seul calcul par comparaison
    finally:
        tree.close()


def test_r10_a5_f7_uses_shared_cache_and_positions(qapp, tmp_path, monkeypatch):
    from azimut.modules.scope.treeview import ComparisonTree

    tree = ComparisonTree()
    try:
        tree.set_comparison(_many_cmp(tmp_path))
        calls = 0
        original = eng.file_rows

        def counted(*args, **kwargs):
            nonlocal calls
            calls += 1
            return original(*args, **kwargs)

        monkeypatch.setattr(eng, "file_rows", counted)
        tree.select_next_difference()
        assert calls == 0                   # lignes déjà en cache après le rendu
        assert tree._nav_positions_cache
        tree.select_next_difference()
        assert calls == 0
    finally:
        tree.close()


def test_r10_close_deferred_waits_for_active_analysis(qapp, tmp_path, monkeypatch):
    from azimut.modules.scope import MODULE
    from azimut.modules.scope.window import ScopeWindow

    w = ScopeWindow(MODULE)
    try:
        closed: list[bool] = []
        monkeypatch.setattr(type(w), "is_busy", lambda self: True)
        monkeypatch.setattr(w, "close", lambda: closed.append(True))
        w._close_deferred = True
        w._maybe_close_deferred()
        assert closed == []
        assert not w._close_deferred and w._close_pending
    finally:
        w._close_pending = False
        w._close_deferred = False
        w.close()


def test_r10_a7_open_paths_off_ui_thread(qapp, tmp_path, monkeypatch):
    from azimut.modules.scope import MODULE
    from azimut.modules.scope.window import ScopeWindow

    target = tmp_path / "photo.jpg"
    target.write_bytes(b"x")
    main_thread = threading.get_ident()
    seen_threads: list[int] = []
    original = Path.is_dir

    def slow_is_dir(self):
        seen_threads.append(threading.get_ident())
        time.sleep(0.03)
        return original(self)

    monkeypatch.setattr(Path, "is_dir", slow_is_dir)
    w = ScopeWindow(MODULE)
    try:
        seen_threads.clear()
        started = time.monotonic()
        w.open_paths([str(target)])
        assert time.monotonic() - started < 0.25   # l'interface n'attend pas les is_dir
        assert main_thread not in seen_threads
        _wait_keys(qapp, lambda: w.field_a.path() == str(tmp_path))
        assert w.field_a.path() == str(tmp_path)
        assert seen_threads and main_thread not in seen_threads
    finally:
        w.close()
