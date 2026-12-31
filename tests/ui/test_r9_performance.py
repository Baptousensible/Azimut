"""Régressions du lot R9 : groupes non chargés, sélection, aperçus et budgets de temps."""
from __future__ import annotations

import math
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QModelIndex, QObject, Qt
from PySide6.QtGui import QColor, QImage

from azimut.modules.dedup import MODULE
from azimut.modules.dedup import window as dedup_window
from azimut.modules.dedup.model import ACTION_DELETE, ACTION_KEEP, KIND_EXACT, FileItem, Group
from azimut.modules.dedup.window import COL_SIZE, DedupWindow
from azimut.ui import media_preview
from azimut.ui.widgets import VideoPreview


def _group(number: int, root: Path, count: int = 2) -> Group:
    items = [FileItem(path=root / f"g{number}-{index}.jpg", side="A", root=root,
                      size=100, mtime=0.0) for index in range(count)]
    return Group(number, KIND_EXACT, items)


def _window(qapp, groups: list[Group]) -> DedupWindow:
    win = DedupWindow(MODULE)
    win._groups = groups
    win._populate()
    return win


def test_delete_all_marks_a_group_never_opened(qapp, tmp_path, monkeypatch):
    """P1 : l'index métier est rempli même si les lignes d'un groupe ne sont pas construites."""
    monkeypatch.setattr(dedup_window, "EAGER_GROUP_LIMIT", 1)
    protected = FileItem(tmp_path / "protected.jpg", "A", tmp_path, 100, 1.0, protected=True)
    free_a = FileItem(tmp_path / "a.jpg", "A", tmp_path, 100, 1.0)
    free_b = FileItem(tmp_path / "b.jpg", "A", tmp_path, 100, 1.0)
    group = Group(1, KIND_EXACT, [protected, free_a, free_b])
    other = _group(2, tmp_path)
    win = _window(qapp, [group, other])
    try:
        parent = win._tree_model.index(0, 0)
        assert win._tree_model.rowCount(parent) == 1       # simple ligne factice, aucun fichier chargé
        assert win._item_rows == {}
        monkeypatch.setattr(win, "_selected_objects", lambda: [group])
        win._delete_all()
        assert protected.action == ACTION_KEEP
        assert free_a.action == ACTION_DELETE
        assert free_b.action == ACTION_DELETE
    finally:
        win.close()


def test_correcting_a_header_changes_the_whole_group_while_slices_are_pending(
        qapp, tmp_path, monkeypatch):
    """P1 : une tranche en attente ne limite pas la correction aux lignes déjà construites."""
    monkeypatch.setattr(dedup_window, "EAGER_FILE_LIMIT", 5)
    monkeypatch.setattr(dedup_window, "ROW_SLICE_FILES", 3)
    group = _group(1, tmp_path, 10)
    win = _window(qapp, [group])
    try:
        parent = win._tree_model.index(0, 0)
        assert win._tree_model.rowCount(parent) == 1
        win.tree.expand(parent)
        win._row_timer.stop()
        loaded = win._tree_model.rowCount(parent)
        assert 0 < loaded < len(group.items)
        monkeypatch.setattr(win, "_selected_objects", lambda: [group])
        win._set_action(ACTION_DELETE)
        assert all(item.action == ACTION_DELETE for item in group.items)
        for row in range(loaded):
            assert win._tree_model.index(row, 0, parent).data(dedup_window.ROLE).action == ACTION_DELETE
    finally:
        win.close()


def test_every_group_header_spans_all_columns(qapp, tmp_path):
    """P2 : l'étendue est appliquée à chaque en-tête après la construction des lignes."""
    win = _window(qapp, [_group(number, tmp_path, 1) for number in range(1, 5)])
    try:
        assert win._tree_model.rowCount() == 4
        assert all(win.tree.isFirstColumnSpanned(row, QModelIndex()) for row in range(4))
    finally:
        win.close()


def test_clearing_comparison_preview_is_immediate_and_release_still_waits(
        qapp, tmp_path, monkeypatch):
    """P3 : clear() ne bloque pas ; _release_players() attend toujours les tâches en cours."""
    group = _group(1, tmp_path, 2)
    for item in group.items:
        item.path.write_bytes(b"x")
    started = threading.Event()
    allow_finish = threading.Event()
    tasks = []

    def slow_load(_path, _size, _is_current):
        started.set()
        allow_finish.wait(2.0)
        return None, "fin"

    class Pool:
        def start(self, task):
            tasks.append(task)
            threading.Thread(target=task.run, daemon=True).start()

    monkeypatch.setattr(media_preview, "load_preview", slow_load)
    monkeypatch.setattr(media_preview, "_pool", lambda: Pool())
    win = _window(qapp, [group])
    try:
        monkeypatch.setattr(win, "_selected_objects", lambda: [group.items[0], group.items[1]])
        win._on_selection_changed()
        assert started.wait(1.0)
        assert len(tasks) == 2
        clear_calls: list[bool] = []
        original_clear = win.preview_b.clear

        def clear_spy():
            clear_calls.append(True)
            original_clear()

        monkeypatch.setattr(win.preview_b, "clear", clear_spy)
        monkeypatch.setattr(win, "_selected_objects", lambda: [group.items[0]])
        start = time.perf_counter()
        win._on_selection_changed()
        elapsed = time.perf_counter() - start
        assert elapsed < 0.1
        assert clear_calls and not win.box_b.isVisible()
        threading.Timer(0.15, allow_finish.set).start()
        start = time.perf_counter()
        win._release_players()
        waited = time.perf_counter() - start
        assert waited >= 0.1
        assert all(task.finished.is_set() for task in tasks)
    finally:
        allow_finish.set()
        win.close()


def test_selected_items_deduplicates_in_order_and_is_linear(qapp, tmp_path, monkeypatch):
    """P4 : sélection mixte sans doublon, ordre conservé, 10 000 fichiers en moins de 50 ms."""
    items = [FileItem(tmp_path / f"f{index}.jpg", "A", tmp_path, 1, 1.0) for index in range(10_000)]
    group = Group(1, KIND_EXACT, items)
    win = _window(qapp, [])
    try:
        monkeypatch.setattr(win, "_selected_objects",
                            lambda: [items[5], items[0], group, items[5], items[-1]])
        start = time.perf_counter()
        selected = win._selected_items()
        elapsed = time.perf_counter() - start
        assert elapsed < 0.05
        assert len(selected) == 10_000
        assert len(set(selected)) == 10_000
        assert selected[:6] == [items[5], items[0], items[1], items[2], items[3], items[4]]
    finally:
        win.close()


def test_correction_counts_totals_and_plan_once(qapp, tmp_path, monkeypatch):
    """P5 : une correction ne calcule plus deux fois les totaux ni le plan de suppression."""
    group = _group(1, tmp_path)
    win = _window(qapp, [group])
    try:
        monkeypatch.setattr(win, "_selected_objects", lambda: [group])
        calls = {"totals": 0, "plan": 0}
        real_totals, real_plan = dedup_window.totals, dedup_window.plan_deletions

        def counting_totals(groups):
            calls["totals"] += 1
            return real_totals(groups)

        def counting_plan(groups):
            calls["plan"] += 1
            return real_plan(groups)

        monkeypatch.setattr(dedup_window, "totals", counting_totals)
        monkeypatch.setattr(dedup_window, "plan_deletions", counting_plan)
        win._set_action(ACTION_DELETE)
        assert calls == {"totals": 1, "plan": 1}
        calls.update(totals=0, plan=0)
        win._populate()
        assert calls == {"totals": 1, "plan": 1}
    finally:
        win.close()


@pytest.mark.parametrize("orientation", range(1, 9))
@pytest.mark.parametrize("suffix", (".jpg", ".png", ".tiff", ".webp"))
def test_image_preview_respects_all_exif_orientations(tmp_path, orientation, suffix):
    """P6 : réduire avant de transposer conserve les huit orientations EXIF."""
    Image = pytest.importorskip("PIL.Image")
    ImageOps = pytest.importorskip("PIL.ImageOps")
    base = Image.new("RGB", (40, 20), (255, 0, 0))
    pixels = base.load()
    for y in range(20):
        for x in range(40):
            if x >= 20 and y < 10:
                pixels[x, y] = (0, 255, 0)
            elif x < 20 and y >= 10:
                pixels[x, y] = (0, 0, 255)
            elif x >= 20 and y >= 10:
                pixels[x, y] = (255, 255, 0)
    exif = Image.Exif()
    exif[274] = orientation
    path = tmp_path / f"orientation-{orientation}{suffix}"
    options = {"exif": exif}
    if suffix in (".jpg", ".webp"):
        options["quality"] = 95
    base.save(path, **options)
    image = media_preview._load_image_file(path, 32)
    assert image is not None and not image.isNull()
    with Image.open(path) as source:
        reference = ImageOps.exif_transpose(source)
        reference.thumbnail((32, 32))
        width, height = reference.size
        rgba = reference.convert("RGBA")
        assert (image.width(), image.height()) == (width, height)
        for point in ((width // 4, height // 4), (3 * width // 4, height // 4),
                      (width // 4, 3 * height // 4), (3 * width // 4, 3 * height // 4)):
            color = image.pixelColor(*point)
            expected = rgba.getpixel(point)
            assert abs(color.red() - expected[0]) <= 20
            assert abs(color.green() - expected[1]) <= 20
            assert abs(color.blue() - expected[2]) <= 20


def _frame(counter: list[int]) -> object:
    class Frame:
        def toImage(self):
            counter[0] += 1
            image = QImage(8, 8, QImage.Format.Format_RGB32)
            image.fill(QColor("red"))
            return image
    return Frame()


def test_video_pacing_accepts_thirty_fps_and_halves_sixty_fps(qapp, monkeypatch):
    """P7/N1 : échéance avec tolérance et horloge fine, même à ±3 ms de gigue."""
    now = [100.0]
    monkeypatch.setattr(media_preview.time, "perf_counter", lambda: now[0])

    def accepted(rate: int, frames: int = 300) -> int:
        video = VideoPreview(size=80)
        try:
            assert video._next_due == 0.0
            monkeypatch.setattr(video, "is_playing", lambda: True)
            counter = [0]
            frame = _frame(counter)
            for index in range(frames):
                jitter = 0.003 * math.sin(index * 1.7)
                now[0] = 100.0 + index / rate + jitter
                video._on_frame(frame)
            video.stop()
            assert video._next_due == 0.0
            return counter[0]
        finally:
            video.close()

    thirty = accepted(30)
    sixty = accepted(60)
    assert thirty >= round(300 * 0.95)
    assert round(300 * 0.45) <= sixty <= round(300 * 0.55)



def test_video_pacing_does_not_accumulate_deadline_while_paused(qapp, monkeypatch):
    """P7 : une rafale d'images en pause ne retarde pas la reprise de la lecture."""
    now = [100.0]
    monkeypatch.setattr(media_preview.time, "perf_counter", lambda: now[0])
    video = VideoPreview(size=80)
    try:
        playing = [False]
        monkeypatch.setattr(video, "is_playing", lambda: playing[0])
        counter = [0]
        frame = _frame(counter)
        for _ in range(100):
            video._on_frame(frame)
        assert counter[0] == 100
        playing[0] = True
        accepted = 0
        start = now[0]
        for index in range(60):
            now[0] = start + index / 30 + 0.003 * math.sin(index * 1.7)
            before = counter[0]
            video._on_frame(frame)
            accepted += counter[0] - before
        assert accepted >= round(60 * 0.95)
    finally:
        video.close()


def test_window_slice_budgets_use_a_fine_clock(qapp, monkeypatch):
    """N1 : les tranches de l'arbre n'utilisent plus l'horloge grossière de Windows."""
    fake_time = SimpleNamespace(perf_counter=lambda: 0.0,
                                monotonic=lambda: pytest.fail("horloge grossière utilisée"))
    monkeypatch.setattr(dedup_window, "time", fake_time)
    win = _window(qapp, [])
    try:
        win._expand_cursor = win._expand_total = 0
        win._expand_next_slice()
        win._load_more_rows()
    finally:
        win.close()


def test_button_path_resolution_happens_once_per_new_file(qapp, tmp_path, monkeypatch):
    """N2/P8 : le bouton d'ouverture ne résout pas deux fois le même fichier."""
    first = tmp_path / "premier.png"
    second = tmp_path / "second.png"
    first.write_bytes(b"a")
    second.write_bytes(b"b")
    group = Group(1, KIND_EXACT, [
        FileItem(first, "A", tmp_path, 1, 1.0),
        FileItem(second, "A", tmp_path, 1, 1.0),
    ])
    win = _window(qapp, [group])
    try:
        calls: list[Path] = []
        real_resolve = Path.resolve

        def tracked_resolve(self, *args, **kwargs):
            calls.append(self)
            return real_resolve(self, *args, **kwargs)

        monkeypatch.setattr(Path, "resolve", tracked_resolve)
        monkeypatch.setattr(win, "_selected_objects", lambda: [group.items[0], group.items[1]])
        win._on_selection_changed()
        resolved = [path for path in calls if path in (first, second)]
        assert resolved == [first, second]
        win._after_change([group])
        resolved = [path for path in calls if path in (first, second)]
        assert resolved == [first, second]
    finally:
        win.close()


def test_refresh_keeps_second_preview_visible_and_does_not_pause_it(qapp, tmp_path, monkeypatch):
    """P8 : rafraîchir la sélection ne masque plus B puis ne le réaffiche pas."""
    first = tmp_path / "a.jpg"
    second = tmp_path / "b.jpg"
    first.write_bytes(b"a")
    second.write_bytes(b"b")
    group = Group(1, KIND_EXACT, [
        FileItem(first, "A", tmp_path, 1, 1.0),
        FileItem(second, "A", tmp_path, 1, 1.0),
    ])
    win = _window(qapp, [group])
    try:
        win.resize(1200, 800)
        win.show()
        win._show_subtab(1)
        qapp.processEvents()
        monkeypatch.setattr(win, "_selected_objects", lambda: [group.items[0], group.items[1]])
        win._on_selection_changed()
        qapp.processEvents()
        assert win.box_b.isVisible()

        class HideSpy(QObject):
            def __init__(self):
                super().__init__()
                self.hidden = False

            def eventFilter(self, _obj, event):
                if event.type() == QEvent.Type.Hide:
                    self.hidden = True
                return False

        spy = HideSpy()
        win.preview_b.installEventFilter(spy)
        playing_state = None
        if media_preview.MULTIMEDIA_AVAILABLE:
            from PySide6.QtMultimedia import QMediaPlayer
            playing_state = QMediaPlayer.PlaybackState.PlayingState

        class FakePlayer:
            def __init__(self):
                self.paused = 0

            def playbackState(self):
                return playing_state

            def pause(self):
                self.paused += 1

            def stop(self):
                pass

            def setSource(self, _url):
                pass

        fake_player = FakePlayer()
        original_player = win.preview_b.video._player
        monkeypatch.setattr(win.preview_b.video, "_player", fake_player)
        if playing_state is not None:
            assert win.preview_b.is_playing()
        win._after_change([group])
        qapp.processEvents()
        assert fake_player.paused == 0
        assert not spy.hidden
        assert win.box_b.isVisible()
        assert win.preview_b.current_path() == second
        if playing_state is not None:
            assert win.preview_b.is_playing()
        win.preview_b.video._player = original_player
    finally:
        win.close()


def test_giant_group_header_does_not_build_item_lists(qapp, tmp_path, monkeypatch):
    """N3 : un clic sur un groupe de 20 000 fichiers ne compare plus les fichiers entre eux."""
    items = [FileItem(tmp_path / f"p{index}.jpg", "A", tmp_path, 1, 1.0, protected=True)
             for index in range(20_000)]
    group = Group(1, KIND_EXACT, items)
    win = _window(qapp, [group])
    try:
        monkeypatch.setattr(win, "_selected_objects", lambda: [group])
        start = time.perf_counter()
        win._update_action_states()
        elapsed = time.perf_counter() - start
        assert elapsed < 0.05
        delete_all = next(b for b in win._correction_buttons
                          if b.text().startswith("Tout supprimer"))
        assert not delete_all.isEnabled()
    finally:
        win.close()


def test_header_sorting_is_blocked_while_busy(qapp, tmp_path, monkeypatch):
    """A1 : un tri ne modifie pas la liste pendant qu'un worker l'utilise."""
    small = Group(1, KIND_EXACT, [FileItem(tmp_path / "s1.jpg", "A", tmp_path, 10, 1.0),
                                  FileItem(tmp_path / "s2.jpg", "A", tmp_path, 10, 2.0)])
    big = Group(2, KIND_EXACT, [FileItem(tmp_path / "b1.jpg", "A", tmp_path, 100, 1.0),
                                FileItem(tmp_path / "b2.jpg", "A", tmp_path, 100, 2.0)])
    win = _window(qapp, [small, big])
    try:
        before = list(win._groups)
        monkeypatch.setattr(win, "is_busy", lambda: True)
        win._on_header_clicked(COL_SIZE)
        assert win._groups == before
        assert win._sort_column is None
        win._sort_column = COL_SIZE
        win._sort_order = Qt.SortOrder.DescendingOrder
        win._apply_sort()
        assert win._groups == before
    finally:
        win.close()
