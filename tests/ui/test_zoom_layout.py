"""Mise en page : Dedup et Tags restent utilisables à 80, 100, 125 et 150 %."""
from __future__ import annotations

import pytest

from azimut.modules.dedup import MODULE as DEDUP
from azimut.modules.dedup.window import DedupWindow
from azimut.modules.tags import MODULE as TAGS
from azimut.modules.tags.window import TagsWindow
from azimut.ui.theme import ThemeManager

WIDTH, HEIGHT = 1100, 760


@pytest.mark.parametrize("zoom", [0.8, 1.0, 1.25, 1.5])
def test_dedup_and_tags_fit_at_each_zoom(qapp, zoom):
    theme = ThemeManager.instance()
    previous = theme.zoom
    windows = []
    try:
        theme.set_zoom(zoom)
        for cls, module in ((DedupWindow, DEDUP), (TagsWindow, TAGS)):
            win = cls(module)
            windows.append(win)
            win.resize(WIDTH, HEIGHT)
            win.show()
            qapp.processEvents()
            minimum = win.minimumSizeHint()
            assert minimum.width() <= WIDTH - 80, (cls.__name__, zoom, minimum)
            assert minimum.height() <= HEIGHT - 20, (cls.__name__, zoom, minimum)
            assert win.width() >= minimum.width()
    finally:
        for win in windows:
            win.close()
        theme.set_zoom(previous)
