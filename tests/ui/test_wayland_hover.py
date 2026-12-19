"""Survol Wayland sans position globale du pointeur (AZ-C15)."""
from __future__ import annotations

from pathlib import Path

from azimut.ui import glass, icon_motion

ROOT = Path(__file__).resolve().parents[2]


def test_hover_code_does_not_read_global_cursor_position():
    for rel in ("azimut/launcher/atlas_window.py", "azimut/ui/glass.py",
                "azimut/ui/icon_motion.py", "azimut/ui/widgets.py"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "QCursor.pos(" not in text, rel
        assert "widgetAt(" not in text, rel


def test_glass_hover_uses_qt_under_mouse_tracking(qapp, monkeypatch):
    frame = glass.GlassFrame(interactive=True)
    frame.show()
    qapp.processEvents()
    monkeypatch.setattr(frame, "underMouse", lambda: True)
    frame.sync_hover()
    assert frame._hover._target == 1.0
    # None explicite = aucun widget sous le pointeur, même si underMouse() dit oui.
    frame.sync_hover(None)
    assert frame._hover._target == 0.0
    frame.sync_hover()
    assert frame._hover._target == 1.0
    monkeypatch.setattr(frame, "underMouse", lambda: False)
    frame.sync_hover()
    assert frame._hover._target == 0.0
    frame.close()


def test_icon_motion_enter_uses_event_position(qapp):
    from PySide6.QtCore import QEvent, QPointF
    from PySide6.QtGui import QEnterEvent

    from azimut.ui import icons

    if not icons.available("search"):
        return
    from PySide6.QtWidgets import QTabBar

    bar = QTabBar()
    bar.addTab("a")
    bar.addTab("b")
    bar.show()
    qapp.processEvents()
    motion = icon_motion.HoverTabIcons(bar)
    resized = icons.icon("search", "text", 16)
    bar.setTabIcon(1, resized)
    rect = bar.tabRect(1)
    event = QEnterEvent(QPointF(rect.center()), QPointF(rect.center()), QPointF(rect.center()))
    assert event.type() == QEvent.Type.Enter
    motion.eventFilter(bar, event)
    assert motion._last_pos.x() == rect.center().x()
    bar.close()
