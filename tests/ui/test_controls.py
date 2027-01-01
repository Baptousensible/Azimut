"""Les commandes animées gardent le comportement des widgets qu'elles remplacent."""
from __future__ import annotations

import os
import time
from contextlib import contextmanager

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QFocusEvent, QFont, QKeyEvent, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLabel, QSlider, QVBoxLayout, QWidget

from azimut.ui.controls import (
    CheckBox,
    CopyFeedbackButton,
    CountdownButton,
    HoldConfirmButton,
    MirroredSlider,
    NoWheelComboBox,
    NoWheelSlider,
    NoWheelSpinBox,
    SearchField,
    SegmentedControl,
    Switch,
    SwitchRow,
    ValueBubble,
    attach_value_bubble,
)
from azimut.ui.theme import ThemeManager, action_color, scaled, token
from azimut.ui.widgets import SeekSlider


def _wait_until(condition, timeout: float = 2.0) -> bool:
    """Attend qu'une condition devienne vraie sans supposer un runner rapide."""
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        QTest.qWait(10)
    QApplication.processEvents()
    return bool(condition())


@contextmanager
def _hold_scene(qapp, button: HoldConfirmButton, *,
                margins: tuple[int, int, int, int] = (40, 70, 40, 40),
                size: tuple[int, int] = (520, 220)):
    """Fenêtre d'essai avec le bouton, animations réduites actives puis restaurées."""
    manager = ThemeManager.instance()
    previous = manager.reduce_motion()
    manager.set_reduce_motion(True)
    host = QWidget()
    layout = QVBoxLayout(host)
    layout.setContentsMargins(*margins)
    layout.addWidget(button)
    layout.addStretch(1)
    host.resize(*size)
    host.show()
    qapp.processEvents()
    try:
        yield host
    finally:
        host.close()
        host.deleteLater()
        manager.set_reduce_motion(previous)
        qapp.processEvents()


def test_switch_toggles_and_keeps_the_liquid_face(qapp) -> None:
    switch = Switch()
    switch.show()
    qapp.processEvents()
    assert not switch.isChecked()
    switch.setChecked(True)
    qapp.processEvents()
    assert switch.isChecked()
    assert switch.width() > switch.height()
    assert not switch.grab().isNull()


def test_switch_row_matches_the_checkbox_api(qapp) -> None:
    seen: list[bool] = []
    row = SwitchRow("Option")
    row.toggled.connect(seen.append)
    assert not row.isChecked()
    row.setChecked(True)
    assert row.isChecked()
    row.switch.toggle()
    assert seen == [True, False]
    row.setText("Autre option")
    assert row.text() == "Autre option"
    row.setEnabled(False)
    assert not row.switch.isEnabled()


def test_switch_row_keeps_its_switch_next_to_the_label(qapp) -> None:
    host = QWidget()
    layout = QVBoxLayout(host)
    row = SwitchRow("Option")
    layout.addWidget(row)
    host.resize(600, 80)
    host.show()
    qapp.processEvents()
    gap = row.switch.x() - (row.label.x() + row.label.width())
    assert 0 <= gap <= 12
    assert row.switch.x() < host.width() // 2
    host.close()


def test_switch_row_aligned_right_keeps_its_label_on_one_line(qapp) -> None:
    """Le libellé reçoit la largeur libre, même quand la police est petite."""
    host = QWidget()
    layout = QVBoxLayout(host)
    row = SwitchRow("Réduire les animations", align_right=True)
    layout.addWidget(row)
    host.resize(750, 80)
    host.show()
    qapp.processEvents()
    needed = row.label.fontMetrics().horizontalAdvance(row.text())
    assert row.label.width() >= needed
    assert row.switch.x() > row.width() // 2
    host.close()


def test_checkbox_click_area_matches_the_painted_box_in_rtl(qapp) -> None:
    """En RTL, la case peinte à gauche reste la zone cliquable ; le vide à droite n'agit pas."""
    box = CheckBox("Option")
    box.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
    box.resize(300, 30)
    box.show()
    qapp.processEvents()
    assert box.hitButton(QPoint(4, 15))
    assert not box.hitButton(QPoint(290, 15))
    QTest.mouseClick(box, Qt.MouseButton.LeftButton, pos=QPoint(5, 15))
    assert box.isChecked()
    QTest.mouseClick(box, Qt.MouseButton.LeftButton, pos=QPoint(290, 15))
    assert box.isChecked()
    box.close()


def test_switch_mirrors_its_knob_in_rtl(qapp) -> None:
    """Le bouton glissé part de droite et coulisse vers la gauche en lecture RTL."""
    switch = Switch()
    switch.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
    switch.show()
    qapp.processEvents()
    assert switch._position(0.0) > switch.width() / 2
    assert switch._position(1.0) < switch.width() / 2
    QTest.mouseClick(switch, Qt.MouseButton.LeftButton,
                     pos=QPoint(switch.width() // 2, switch.height() // 2))
    assert switch.isChecked()
    switch.close()


def test_rtl_live_switch_updates_checkbox_hit_and_seek_slider(qapp) -> None:
    """Basculer RTL ↔ LTR à chaud recalcule la zone cliquable et le sens du curseur."""
    box = CheckBox("Option")
    box.resize(300, 30)
    box.show()
    slider = SeekSlider(Qt.Orientation.Horizontal)
    slider.setRange(0, 1000)
    slider.resize(200, 24)
    slider.show()
    qapp.processEvents()
    for direction in (Qt.LayoutDirection.RightToLeft, Qt.LayoutDirection.LeftToRight):
        box.setLayoutDirection(direction)
        slider.setLayoutDirection(direction)
        qapp.processEvents()
        assert box.hitButton(QPoint(4, 15))
        assert not box.hitButton(QPoint(290, 15))
        slider.setValue(0)
        QTest.mouseClick(slider, Qt.MouseButton.LeftButton, pos=QPoint(10, 12))
        if direction == Qt.LayoutDirection.RightToLeft:
            assert 900 < slider.value() <= 1000
        else:
            assert 0 <= slider.value() < 100
    box.close()
    slider.close()


def test_seek_slider_rtl_fill_property_follows_layout_direction(qapp) -> None:
    """Le remplissage horizontal bascule de piste à chaud avec le sens de lecture."""
    slider = SeekSlider(Qt.Orientation.Horizontal)
    slider.resize(200, 24)
    slider.show()
    slider.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
    qapp.processEvents()
    assert slider.property("rtlFill") is False
    slider.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
    qapp.processEvents()
    assert slider.property("rtlFill") is True
    slider.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
    qapp.processEvents()
    assert slider.property("rtlFill") is False
    slider.close()


def test_icon_label_and_chip_mirror_their_icon_and_text_in_rtl(qapp) -> None:
    """L'icône passe à droite du libellé et le texte s'aligne avec elle en RTL."""
    from azimut.ui.widgets import IconLabel, StatusChip

    label = IconLabel("ffmpeg", "check", "text")
    chip = StatusChip("✔ ffmpeg", "ok")
    for widget in (label, chip):
        widget.resize(180, 30)
        widget.show()

        def ink_center(widget=widget) -> float:
            image = widget.grab().toImage()
            bg = image.pixelColor(2, 2)
            xs = [x for x in range(image.width()) for y in range(image.height())
                  if (lambda c: abs(c.red() - bg.red()) + abs(c.green() - bg.green())
                      + abs(c.blue() - bg.blue()) > 90)(image.pixelColor(x, y))]
            assert xs
            return sum(xs) / len(xs)

        widget.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
        qapp.processEvents()
        assert ink_center() < widget.width() / 2
        widget.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        qapp.processEvents()
        assert ink_center() > widget.width() / 2
        flags = widget.alignment()
        assert flags & Qt.AlignmentFlag.AlignRight and flags & Qt.AlignmentFlag.AlignAbsolute
        widget.close()


def test_switch_dark_track_has_a_visible_gradient(qapp) -> None:
    manager = ThemeManager.instance()
    previous = manager.theme()
    previous_style = manager.style()
    manager.set_style("basic")
    manager.set_theme("dark")
    try:
        switch = Switch()
        switch.show()
        qapp.processEvents()
        image = switch.grab().toImage()
        # Le bord supérieur du rail est plus clair que le bord inférieur.
        top = image.pixelColor(switch.width() // 2, 5).lightness()
        bottom = image.pixelColor(switch.width() // 2, switch.height() - 5).lightness()
        assert top > bottom + 8
    finally:
        switch.close()
        manager.set_theme(previous)
        manager.set_style(previous_style)


def test_switch_snaps_when_motion_is_reduced(qapp) -> None:
    manager = ThemeManager.instance()
    previous = manager.reduce_motion()
    manager.set_reduce_motion(True)
    try:
        switch = Switch()
        switch.show()
        switch.setChecked(True)
        assert switch._p == 1.0
        assert not switch._timer.isActive()
    finally:
        manager.set_reduce_motion(previous)


def test_switch_can_show_its_own_slide_while_motion_is_reduced(qapp) -> None:
    """Le réglage qui coupe les animations peut garder son propre retour visuel (accueil)."""
    manager = ThemeManager.instance()
    previous = manager.reduce_motion()
    manager.set_reduce_motion(True)
    try:
        switch = Switch(animate_always=True)
        switch.show()
        # Certains bureaux hors écran (macOS) n'exposent la visibilité qu'après
        # quelques tours de boucle : l'animation ne démarre que si le widget est visible.
        for _ in range(100):
            qapp.processEvents()
            if switch.isVisible():
                break
            QTest.qWait(10)
        assert switch.isVisible()
        switch.setChecked(True)
        assert switch._timer.isActive()
        assert switch._p == 0.0                    # le pouce part de zéro, sans sauter
        # Le premier tick peut tarder sur un runner chargé : attendre son effet
        # plutôt qu'une durée fixe, sans jamais dépasser une seconde.
        for _ in range(100):
            if switch._p > 0.0:
                break
            QTest.qWait(10)
        assert 0.0 < switch._p < 1.1
    finally:
        switch.close()
        manager.set_reduce_motion(previous)


def test_segmented_control_speaks_the_combo_language(qapp) -> None:
    control = SegmentedControl()
    control.addItem("Système", "system")
    control.addItem("Sombre", "dark")
    control.addItem("Clair", "light")
    seen: list[int] = []
    control.currentIndexChanged.connect(seen.append)
    assert control.count() == 3
    assert control.findData("dark") == 1
    assert control.currentData() == "system"
    control.setCurrentIndex(2)
    assert control.currentIndex() == 2
    assert control.currentText() == "Clair"
    assert seen == [2]
    control.show()
    qapp.processEvents()
    assert control.width() == control._segment * 3
    assert not control.grab().isNull()


def test_segmented_control_mirrors_its_order_in_rtl(qapp) -> None:
    """En arabe/hébreu, le premier choix est peint à droite et cliqué à droite."""
    control = SegmentedControl()
    for text, data in (("Système", "system"), ("Sombre", "dark"), ("Clair", "light")):
        control.addItem(text, data)
    control.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
    control.show()
    qapp.processEvents()

    QTest.mouseClick(control, Qt.MouseButton.LeftButton,
                     pos=QPoint(control._segment // 2, control.height() // 2))
    assert control.currentIndex() == 2

    QTest.keyClick(control, Qt.Key.Key_Right)
    assert control.currentIndex() == 1
    assert not control.grab().isNull()


def test_segmented_control_follows_a_zoom_reduction(qapp) -> None:
    """150 % → 100 % : les segments et leurs libellés reprennent l'échelle demandée."""
    manager = ThemeManager.instance()
    original_zoom = manager.zoom()
    try:
        manager.set_zoom(1.5)
        control = SegmentedControl()
        for text, data in (("Système", "system"), ("Sombre", "dark"), ("Clair", "light")):
            control.addItem(text, data)
        large_segment, large_height = control._segment, control.height()
        large_font = control._label_font(QFont.Weight.DemiBold).pixelSize()

        manager.set_zoom(1.0)

        # Le sélecteur ouvert à 150 % rejoint exactement celui construit à 100 %.
        fresh = SegmentedControl()
        for text, data in (("Système", "system"), ("Sombre", "dark"), ("Clair", "light")):
            fresh.addItem(text, data)
        assert control._segment < large_segment and control.height() < large_height
        assert control._segment == fresh._segment
        assert control.height() == fresh.height()
        assert control._label_font(QFont.Weight.DemiBold).pixelSize() \
            == fresh._label_font(QFont.Weight.DemiBold).pixelSize()
        assert control._label_font(QFont.Weight.DemiBold).pixelSize() < large_font
    finally:
        manager.set_zoom(original_zoom)


def test_segmented_control_fit_width_uses_available_width(qapp) -> None:
    """Un sélecteur à cinq choix se resserre au lieu de déborder de sa carte."""
    manager = ThemeManager.instance()
    original_zoom = manager.zoom()
    try:
        for zoom in (1.0, 1.5):
            manager.set_zoom(zoom)
            control = SegmentedControl(fit_width=True)
            for text, data in (("Azimut", "azimut"), ("Lagon", "dune"),
                               ("Aurore", "boreale"), ("Signal", "graphite"),
                               ("Absinthe", "amethyste")):
                control.addItem(text, data)
            # À 150 %, la largeur naturelle dépend des métriques de la police : sur macOS
            # elle tient déjà dans 640 px. Réduire la place disponible de 20 px sous la
            # largeur naturelle garantit que le sélecteur doit réellement se resserrer.
            available = 420 if zoom == 1.0 else min(640, control.sizeHint().width() - 20)
            assert available >= control.minimumWidth()
            container = QWidget()
            layout = QVBoxLayout(container)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.addWidget(control)
            container.resize(available, 80)
            container.show()
            qapp.processEvents()
            assert control.sizeHint().width() > available
            assert control.minimumWidth() <= control.width() <= available
            assert abs(control._slot_width() * 5 - control.width()) < 0.01
            QTest.mouseClick(control, Qt.MouseButton.LeftButton,
                             pos=QPoint(round(control._slot_width() * 4.5),
                                        control.height() // 2))
            assert control.currentIndex() == 4
            container.close()
    finally:
        manager.set_zoom(original_zoom)


def _contrast(first: QColor, second: QColor) -> float:
    """Rapport de contraste WCAG entre deux couleurs opaques."""
    def luminance(value: QColor) -> float:
        channels = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
                    for c in (value.redF(), value.greenF(), value.blueF())]
        return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]
    high, low = sorted((luminance(first), luminance(second)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def test_segmented_control_track_stands_out_in_dark_theme(qapp) -> None:
    """La piste garde un fond visible en thème sombre.

    ``surface_alt`` y vaut exactement la couleur de la surface : la piste se confondait
    avec le panneau et seuls les libellés restaient visibles.
    """
    manager = ThemeManager.instance()
    original = manager.theme()
    original_style = manager.style()
    try:
        manager.set_style("basic")
        manager.set_theme("dark")
        control = SegmentedControl()
        for text in ("Système", "Sombre", "Clair"):
            control.addItem(text)
        control.show()
        qapp.processEvents()
        image = control.grab().toImage()
        # Bord supérieur au milieu : ni pouce, ni halo, ni libellé à cet endroit.
        track = image.pixelColor(control.width() // 2, 3)
        assert _contrast(track, QColor(token("surface"))) >= 1.2, track.name()
        # Les libellés au repos restent lisibles sur ce fond (AA, 4,5:1).
        assert _contrast(QColor(token("muted")), track) >= 4.5, track.name()
        control.close()
    finally:
        manager.set_theme(original)
        manager.set_style(original_style)


def test_segmented_control_has_a_hover_glow(qapp) -> None:
    control = SegmentedControl()
    control.addItem("Système", "system")
    control.addItem("Sombre", "dark")
    control.addItem("Clair", "light")
    control.show()
    qapp.processEvents()
    QTest.mouseMove(control, QPoint(control._segment + 4, control.height() // 2))
    QTest.qWait(240)
    qapp.processEvents()
    assert control._hover_index == 1
    assert control._hover_value > 0.8
    assert not control.grab().isNull()
    control.close()


def test_segmented_control_focus_ring_follows_keyboard_focus_only(qapp) -> None:
    """Le clavier allume l'anneau orange, le clic souris l'éteint sans retirer le focus."""
    from azimut.ui.theme import install_focus_ring_filter

    install_focus_ring_filter(qapp)
    control = SegmentedControl()
    control.addItem("Options")
    control.addItem("Résultats")
    control.show()
    control.activateWindow()
    qapp.processEvents()

    control.clearFocus()
    qapp.processEvents()
    control.setFocus(Qt.FocusReason.TabFocusReason)
    qapp.processEvents()
    assert control.hasFocus()
    assert control.property("keyboardFocus") is True

    QTest.mouseClick(control, Qt.MouseButton.LeftButton,
                     pos=QPoint(control._segment + 2, control.height() // 2))
    qapp.processEvents()
    assert control.hasFocus()
    assert control.property("keyboardFocus") is False
    assert control.currentIndex() == 1

    control.clearFocus()
    qapp.processEvents()
    assert control.property("keyboardFocus") is False
    control.close()


def test_value_bubble_follows_the_slider_then_hides(qapp) -> None:
    window = QWidget()
    layout = QVBoxLayout(window)
    slider = QSlider(Qt.Orientation.Horizontal)
    slider.setRange(0, 10)
    slider.setValue(4)
    layout.addWidget(slider)
    link = attach_value_bubble(slider, lambda: f"{slider.value() * 10} %")
    window.show()
    qapp.processEvents()

    slider.sliderPressed.emit()
    qapp.processEvents()
    bubble = window.findChild(ValueBubble)
    assert bubble is not None and bubble.isVisible()
    assert bubble.text() == "40 %"

    slider.setValue(7)
    qapp.processEvents()
    assert bubble.text() == "70 %"

    slider.sliderReleased.emit()
    qapp.processEvents()
    assert not bubble.isVisible()
    assert link._bubble is bubble


def test_copy_button_confirms_then_restores(qapp) -> None:
    button = CopyFeedbackButton("Copier")
    button.show()
    qapp.processEvents()
    button.click()
    QTest.qWait(250)
    assert button.text() == "Copié"
    QTest.qWait(CopyFeedbackButton.HOLD_MS)
    assert button.text() == "Copier"


def test_hold_confirm_button_requires_a_full_hold(qapp) -> None:
    button = HoldConfirmButton("Effacer", hold_ms=240)
    hits: list[bool] = []
    button.clicked.connect(lambda _checked=False: hits.append(True))
    button.show()
    qapp.processEvents()
    assert button.toolTip() == "Maintenez le bouton appuyé pour confirmer."
    assert button.accessibleDescription() == button.toolTip()
    centre = button.rect().center()

    QTest.mousePress(button, Qt.MouseButton.LeftButton, pos=centre)
    assert _wait_until(lambda: button._hold_progress > 0.0)
    assert not hits and 0.0 < button._hold_progress < 1.0
    assert not button.grab().isNull()
    QTest.mouseRelease(button, Qt.MouseButton.LeftButton, pos=centre)
    assert 0.0 < button._hold_progress < 1.0     # le retour animé part de la progression atteinte
    assert _wait_until(lambda: button._hold_progress == 0.0)
    assert not hits

    QTest.mousePress(button, Qt.MouseButton.LeftButton, pos=centre)
    assert _wait_until(lambda: bool(hits), 3.0)
    assert hits == [True]
    assert button._hold_progress == 1.0
    QTest.mouseRelease(button, Qt.MouseButton.LeftButton, pos=centre)
    assert _wait_until(lambda: button._hold_progress == 0.0)
    assert hits == [True]
    button.close()


def test_hold_confirm_button_keyboard_and_programmatic_click(qapp) -> None:
    button = HoldConfirmButton("Effacer", hold_ms=100)
    hits: list[bool] = []
    button.clicked.connect(lambda _checked=False: hits.append(True))
    button.show()
    button.setFocus()
    qapp.processEvents()

    QTest.keyPress(button, Qt.Key.Key_Space)
    QTest.qWait(40)
    QTest.keyRelease(button, Qt.Key.Key_Space)
    QTest.qWait(120)
    assert hits == []

    QTest.keyPress(button, Qt.Key.Key_Return)
    QTest.qWait(140)
    QTest.keyRelease(button, Qt.Key.Key_Return)
    assert hits == [True]

    button.click()
    assert hits == [True, True]
    button.close()


def test_hold_confirm_button_ignores_disabled_and_cancels_on_disable(qapp) -> None:
    button = HoldConfirmButton("Effacer", hold_ms=80)
    hits: list[bool] = []
    button.clicked.connect(lambda _checked=False: hits.append(True))
    button.show()
    qapp.processEvents()

    button.setEnabled(False)
    QTest.mousePress(button, Qt.MouseButton.LeftButton, pos=button.rect().center())
    QTest.qWait(120)
    QTest.mouseRelease(button, Qt.MouseButton.LeftButton, pos=button.rect().center())
    assert hits == []

    button.setEnabled(True)
    QTest.mousePress(button, Qt.MouseButton.LeftButton, pos=button.rect().center())
    QTest.qWait(30)
    button.setEnabled(False)
    qapp.processEvents()
    assert button._hold_progress == 0.0
    QTest.mouseRelease(button, Qt.MouseButton.LeftButton, pos=button.rect().center())
    QTest.qWait(100)
    assert hits == []
    button.close()


def test_hold_confirm_button_fills_from_the_reading_side(qapp) -> None:
    background = QColor("#606060").lightness()
    for direction, fill_on_left in ((Qt.LayoutDirection.LeftToRight, True),
                                    (Qt.LayoutDirection.RightToLeft, False)):
        button = HoldConfirmButton("Effacer", hold_ms=100)
        button.setProperty("kind", "danger")
        button.setStyleSheet("QPushButton { background-color: #606060; color: #ffffff;"
                             " border: none; border-radius: 6px; }")
        button.setLayoutDirection(direction)
        button.resize(240, 36)
        button.show()
        qapp.processEvents()
        button._hold_progress = 0.5
        image = button.grab().toImage()
        left = image.pixelColor(8, 6).lightness()
        right = image.pixelColor(button.width() - 8, 6).lightness()
        painted, untouched = (left, right) if fill_on_left else (right, left)
        assert abs(painted - background) > 5, (direction, left, right)
        assert abs(untouched - background) <= 1, (direction, left, right)
        button.close()


def test_hold_confirm_button_paints_progress_under_the_label(qapp, monkeypatch) -> None:
    """Le voile et le rappel passent sous le libellé : l'encre garde son contraste."""
    from azimut.ui import controls as controls_module
    from azimut.ui.theme import contrast_ratio

    def tones(image) -> list[int]:
        return [image.pixelColor(x, y).lightness()
                for y in range(4, image.height() - 4)
                for x in range(image.width() // 4, image.width() * 3 // 4)]

    for background, ink in (("#c93b3b", "#ffffff"), ("#e34b00", "#10171a")):
        monkeypatch.setattr(controls_module, "_button_icon_ink",
                            lambda _kind, ink=ink: QColor(ink))
        button = HoldConfirmButton("Effacer", hold_ms=100)
        button.setProperty("kind", "danger")
        button.setStyleSheet(f"QPushButton {{ background-color: {background}; color: {ink};"
                             " border: none; border-radius: 6px; }")
        base = QColor(background).lightness()
        light_ink = QColor(ink).lightness() > 127
        with _hold_scene(qapp, button):
            for state in ("progress", "hint"):
                if state == "progress":
                    button._hold_progress = 0.5
                else:
                    button._hold_progress = 0.0
                    assert button._hint.show()
                qapp.processEvents()
                image = button.grab().toImage()
                fill = image.pixelColor(8, 6)
                assert contrast_ratio(ink, fill.name()) >= 4.5, (background, state, fill.name())
                if light_ink:
                    assert fill.lightness() < base, (background, state, fill.name())
                    assert max(tones(image)) >= 250, (background, state)
                else:
                    assert fill.lightness() > base, (background, state, fill.name())
                    assert min(tones(image)) <= 30, (background, state)
                button._hint.dismiss()


def test_hold_confirm_button_reduced_motion_uses_steps(qapp) -> None:
    manager = ThemeManager.instance()
    previous = manager.reduce_motion()
    manager.set_reduce_motion(True)
    button = HoldConfirmButton("Effacer", hold_ms=200)
    hits: list[bool] = []
    button.clicked.connect(lambda _checked=False: hits.append(True))
    try:
        button.show()
        qapp.processEvents()
        QTest.mousePress(button, Qt.MouseButton.LeftButton, pos=button.rect().center())
        assert button._hold_timer.interval() == 50
        for _ in range(20):
            if button._hold_progress > 0.0:
                break
            QTest.qWait(10)
        assert 0.0 < button._hold_progress < 1.0
        QTest.qWait(220)
        assert hits == [True]
        QTest.mouseRelease(button, Qt.MouseButton.LeftButton, pos=button.rect().center())
    finally:
        button.close()
        manager.set_reduce_motion(previous)


def test_hold_confirm_button_short_click_shows_the_hold_hint(qapp) -> None:
    """Clic bref : un rappel visible dit qu'il faut maintenir, même sans animation."""
    button = HoldConfirmButton("Effacer", hold_ms=260)
    button.HOLD_HINT_MS = 160
    hits: list[bool] = []
    button.clicked.connect(lambda _checked=False: hits.append(True))
    with _hold_scene(qapp, button) as host:
        assert not button.is_hold_hint_visible()
        assert HoldConfirmButton.HOLD_HINT_MS >= 2000
        centre = button.rect().center()

        QTest.mousePress(button, Qt.MouseButton.LeftButton, pos=centre)
        QTest.qWait(20)
        QTest.mouseRelease(button, Qt.MouseButton.LeftButton, pos=centre)
        qapp.processEvents()

        assert not hits
        assert button._hold_progress == 0.0
        assert button.is_hold_hint_visible()
        bubble = host.findChild(QLabel, "HoldHintBubble")
        assert bubble is not None and bubble.isVisible()
        assert bubble.text() == button.toolTip() == "Maintenez le bouton appuyé pour confirmer."
        assert host.rect().contains(bubble.geometry())
        origin = button.mapTo(host, QPoint(0, 0))
        assert bubble.geometry().bottom() < origin.y()      # le rappel est posé au-dessus

        assert _wait_until(lambda: not button.is_hold_hint_visible(), 1.5)
        assert not bubble.isVisible()


def test_hold_confirm_button_full_hold_never_shows_the_hint(qapp) -> None:
    """Un maintien complet n'affiche pas le rappel ; un nouvel appui efface l'ancien."""
    button = HoldConfirmButton("Effacer", hold_ms=100)
    button.HOLD_HINT_MS = 600
    hits: list[bool] = []
    button.clicked.connect(lambda _checked=False: hits.append(True))
    with _hold_scene(qapp, button, margins=(30, 60, 30, 30), size=(460, 180)) as host:
        centre = button.rect().center()

        QTest.mousePress(button, Qt.MouseButton.LeftButton, pos=centre)
        assert _wait_until(lambda: bool(hits), 2.0)
        assert not button.is_hold_hint_visible()
        QTest.mouseRelease(button, Qt.MouseButton.LeftButton, pos=centre)
        qapp.processEvents()
        assert not button.is_hold_hint_visible()
        assert host.findChildren(QLabel, "HoldHintBubble") == []

        QTest.mousePress(button, Qt.MouseButton.LeftButton, pos=centre)
        QTest.qWait(20)
        QTest.mouseRelease(button, Qt.MouseButton.LeftButton, pos=centre)
        qapp.processEvents()
        assert button.is_hold_hint_visible()
        bubble = host.findChild(QLabel, "HoldHintBubble")
        assert bubble is not None and bubble.isVisible()

        QTest.mousePress(button, Qt.MouseButton.LeftButton, pos=centre)
        qapp.processEvents()
        assert not button.is_hold_hint_visible() and not bubble.isVisible()
        QTest.qWait(20)
        QTest.mouseRelease(button, Qt.MouseButton.LeftButton, pos=centre)
        qapp.processEvents()
        assert button.is_hold_hint_visible()

        button.hide()
        qapp.processEvents()
        assert not button.is_hold_hint_visible() and not bubble.isVisible()
        assert hits == [True]


def test_hold_confirm_button_short_click_outlines_the_button(qapp) -> None:
    """Pendant le rappel, le bouton porte un contour d'accent en plus de la bulle."""
    button = HoldConfirmButton("Effacer", hold_ms=260)
    button.HOLD_HINT_MS = 160
    button.setStyleSheet("QPushButton { background-color: #202020; color: #ffffff;"
                         " border: none; border-radius: 6px; }")
    with _hold_scene(qapp, button, margins=(30, 60, 30, 30), size=(420, 180)):
        idle = button.grab().toImage()
        QTest.mousePress(button, Qt.MouseButton.LeftButton, pos=button.rect().center())
        QTest.qWait(20)
        QTest.mouseRelease(button, Qt.MouseButton.LeftButton, pos=button.rect().center())
        qapp.processEvents()
        assert button.is_hold_hint_visible()
        hint = button.grab().toImage()
        middle = button.height() // 2
        edge = hint.pixelColor(1, middle)
        accent = QColor(token("accent"))
        assert idle.pixelColor(1, middle) != edge
        assert max(abs(edge.red() - accent.red()), abs(edge.green() - accent.green()),
                   abs(edge.blue() - accent.blue())) <= 8
        # Fond hors du libellé centré : sur un bouton bas, le bas du texte reste blanc
        # (le rappel est peint sous le libellé) et ne montre pas le voile.
        plain = (button.width() // 4, button.height() // 2)
        assert idle.pixelColor(*plain) != hint.pixelColor(*plain)


def test_hold_hint_wraps_in_a_narrow_window_and_follows_the_button(qapp) -> None:
    """Fenêtre étroite : la bulle passe à la ligne et reste collée au bouton qui bouge."""
    button = HoldConfirmButton("Effacer", hold_ms=260)
    button.HOLD_HINT_MS = 900
    with _hold_scene(qapp, button, margins=(10, 6, 10, 10), size=(220, 360)) as host:
        QTest.mousePress(button, Qt.MouseButton.LeftButton, pos=button.rect().center())
        QTest.qWait(20)
        QTest.mouseRelease(button, Qt.MouseButton.LeftButton, pos=button.rect().center())
        qapp.processEvents()
        assert button.is_hold_hint_visible()
        bubble = host.findChild(QLabel, "HoldHintBubble")
        assert bubble is not None and bubble.isVisible()
        assert bubble.wordWrap() and bubble.width() <= host.width()
        assert bubble.height() >= bubble.heightForWidth(bubble.width())
        origin = button.mapTo(host, QPoint(0, 0))
        assert bubble.geometry().top() > origin.y()        # pas de place au-dessus : en dessous
        assert host.rect().contains(bubble.geometry())

        before = bubble.geometry()
        host.layout().insertSpacing(0, 150)                # le layout déplace le bouton
        qapp.processEvents()
        moved = button.mapTo(host, QPoint(0, 0))
        assert moved.y() > origin.y()
        assert bubble.geometry() != before
        assert host.rect().contains(bubble.geometry())
        assert (bubble.geometry().bottom() < moved.y()
                or bubble.geometry().top() > moved.y() + button.height())

        host.resize(200, 420)
        qapp.processEvents()
        assert bubble.wordWrap() and host.rect().contains(bubble.geometry())
        assert button.is_hold_hint_visible()


def test_hold_confirm_button_cancels_on_leave_focus_out_and_auto_repeat(qapp) -> None:
    button = HoldConfirmButton("Effacer", hold_ms=100)
    hits: list[bool] = []
    button.clicked.connect(lambda _checked=False: hits.append(True))
    button.show()
    button.setFocus()
    qapp.processEvents()
    centre = button.rect().center()

    QTest.mousePress(button, Qt.MouseButton.LeftButton, pos=centre)
    QTest.qWait(30)
    QCoreApplication.sendEvent(button, QEvent(QEvent.Type.Leave))
    assert button._hold_progress == 0.0
    QTest.mouseRelease(button, Qt.MouseButton.LeftButton, pos=centre)

    repeat = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier, " ", True)
    QCoreApplication.sendEvent(button, repeat)
    QTest.qWait(140)
    assert hits == []

    QTest.keyPress(button, Qt.Key.Key_Space)
    QTest.qWait(30)
    QCoreApplication.sendEvent(button, QFocusEvent(QEvent.Type.FocusOut))
    assert button._hold_progress == 0.0
    QTest.keyRelease(button, Qt.Key.Key_Space)
    QTest.qWait(120)
    assert hits == []
    button.close()


def test_hold_confirm_button_clears_fill_when_a_modal_takes_the_release(qapp) -> None:
    """Le relâchement reçu par la boîte de confirmation ne laisse pas le bouton rempli."""
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QMessageBox

    button = HoldConfirmButton("Effacer", hold_ms=100)
    hits: list[bool] = []
    state: dict[str, bool] = {"modal_seen": False, "done": False}

    def confirm(_checked=False) -> None:
        hits.append(True)
        QMessageBox.question(button, "Confirmer", "Effacer ?",
                             QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                             QMessageBox.StandardButton.No)
        state["done"] = True

    def answer_no() -> None:
        modal = QApplication.activeModalWidget()
        if isinstance(modal, QMessageBox):
            state["modal_seen"] = True
            # Comme avec une vraie boîte modale : le relâchement ne va pas au bouton.
            QTest.keyRelease(modal, Qt.Key.Key_Return)
            modal.reject()

    button.clicked.connect(confirm)
    poll = QTimer()
    poll.setInterval(10)
    poll.timeout.connect(answer_no)
    try:
        button.show()
        button.setFocus()
        qapp.processEvents()
        poll.start()
        QTest.keyPress(button, Qt.Key.Key_Return)
        assert _wait_until(lambda: state["done"], 3.0)
        assert state["modal_seen"] is True
        assert hits == [True]
        assert button._hold_progress == 0.0
        assert button._hold_origin is None
        assert not button.isDown()
        QTest.keyRelease(button, Qt.Key.Key_Return)
        qapp.processEvents()
        assert hits == [True]
    finally:
        poll.stop()
        button.close()


def test_hold_confirm_button_action_icon_follows_theme_zoom_and_direction(qapp) -> None:
    from azimut.ui import icons

    manager = ThemeManager.instance()
    previous_theme, previous_zoom = manager.theme(), manager.zoom()
    button = HoldConfirmButton("Annuler")
    try:
        button.set_action_icon("arrow-left")
        assert icons.icon_name(button.icon()) == "arrow-left"
        assert button.iconSize().width() == scaled(HoldConfirmButton.ICON_SIZE)
        manager.set_theme("light" if previous_theme == "dark" else "dark")
        assert icons.icon_name(button.icon()) == "arrow-left"
        manager.set_zoom(1.5)
        assert button.iconSize().width() == scaled(HoldConfirmButton.ICON_SIZE)
        button.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        assert icons.icon_name(button.icon()) == "arrow-right"
        button.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
        assert icons.icon_name(button.icon()) == "arrow-left"
    finally:
        button.close()
        manager.set_theme(previous_theme)
        manager.set_zoom(previous_zoom)


def test_countdown_button_fit_width_widens_without_shrinking_below_idle(qapp) -> None:
    button = CountdownButton("Démarrer", countdown_ms=10_000)
    button.show()
    qapp.processEvents()
    try:
        idle = button.sizeHint()
        assert button.idle_width() == idle.width()
        assert button.fit_width() is None
        button.set_fit_width(idle.width() + 120)
        assert button.sizeHint().width() == idle.width() + 120
        assert button.sizeHint().height() == idle.height()
        assert button.idle_width() == idle.width()
        button.set_fit_width(10)                 # une demande plus courte ne rétrécit pas le bouton
        assert button.sizeHint().width() == idle.width()
        button.set_fit_width(None)
        assert button.sizeHint() == idle
        assert button.fit_width() is None
    finally:
        button.close()


def test_countdown_button_click_runs_after_the_delayed_timer_icon(qapp) -> None:
    from azimut.ui import icons

    button = CountdownButton("Démarrer", countdown_ms=220)
    hits: list[bool] = []
    button.clicked.connect(lambda _checked=False: hits.append(True))
    button.setIcon(icons.icon("play", "#ffffff", CountdownButton.ICON_SIZE))
    button.show()
    qapp.processEvents()
    try:
        assert "10 secondes" in button.toolTip() and "maintenez" in button.toolTip()
        assert "Cliquez à nouveau" in button.toolTip()
        assert button.accessibleDescription() == button.toolTip()
        assert icons.icon_name(button.icon()) == "play"
        QTest.mouseClick(button, Qt.MouseButton.LeftButton, pos=button.rect().center())
        assert button.is_counting_down() and hits == []
        assert icons.icon_name(button.icon()) == ""
        assert button.accessibleDescription() == "Temps restant : 1 s"
        assert 0 < button.countdown_remaining_ms() <= 220
        first = button.icon().pixmap(button.iconSize()).toImage()
        assert not first.isNull()
        assert _wait_until(lambda: button.countdown_remaining_ms() < 120, 1.0)
        second = button.icon().pixmap(button.iconSize()).toImage()
        assert first != second                       # l'anneau et le chiffre avancent
        assert _wait_until(lambda: hits == [True], 2.0)
        assert not button.is_counting_down()
        assert icons.icon_name(button.icon()) == "play"
        assert "maintenez" in button.accessibleDescription()
    finally:
        button.close()


def test_countdown_button_reserves_its_icon_slot_and_announces(qapp) -> None:
    button = CountdownButton("Appliquer les modifications", countdown_ms=10_000)
    button.show()
    qapp.processEvents()
    try:
        before = button.sizeHint()
        assert not button.icon().isNull()         # emplacement réservé par une icône transparente
        blank = button.icon().pixmap(button.iconSize()).toImage()
        assert all(blank.pixelColor(x, y).alpha() == 0
                   for y in range(blank.height()) for x in range(blank.width()))
        button.click()
        qapp.processEvents()
        assert button.is_counting_down()
        assert button.sizeHint() == before
        timer = button.icon().pixmap(button.iconSize()).toImage()
        assert timer != blank
        assert button.accessibleDescription() == "Temps restant : 10 s"
        button.cancel_countdown()
        qapp.processEvents()
        assert not button.is_counting_down() and button.sizeHint() == before
        assert button.accessibleDescription() == button.toolTip()
    finally:
        button.close()


def test_countdown_button_hold_click_cancels_without_relaunching(qapp) -> None:
    button = CountdownButton("Démarrer", countdown_ms=10_000)
    hits: list[bool] = []
    button.clicked.connect(lambda _checked=False: hits.append(True))
    button.show()
    qapp.processEvents()
    try:
        centre = button.rect().center()
        QTest.mouseClick(button, Qt.MouseButton.LeftButton, pos=centre)
        assert button.is_counting_down()
        QTest.mousePress(button, Qt.MouseButton.LeftButton, pos=centre)
        assert not button.is_counting_down() and hits == []
        QTest.mouseRelease(button, Qt.MouseButton.LeftButton, pos=centre)
        qapp.processEvents()
        assert not button.is_counting_down() and hits == []

        button.click()
        assert button.is_counting_down()
        button.click()
        assert not button.is_counting_down() and hits == []

        button.click()
        button.setEnabled(False)
        assert not button.is_counting_down()
        assert button.accessibleDescription() == button.toolTip()
        button.setEnabled(True)
        button.click()
        assert button.is_counting_down()
        button.hide()
        assert not button.is_counting_down()
        QTest.qWait(40)
        assert hits == []
    finally:
        button.close()


def test_countdown_button_keyboard_and_shortcut_use_the_same_guard(qapp) -> None:
    button = CountdownButton("Démarrer", countdown_ms=100)
    button.setShortcut("Ctrl+Return")
    hits: list[bool] = []
    button.clicked.connect(lambda _checked=False: hits.append(True))
    button.show()
    button.setFocus()
    qapp.processEvents()
    try:
        QTest.keyClick(button, Qt.Key.Key_Space)
        assert button.is_counting_down() and hits == []
        QTest.keyClick(button, Qt.Key.Key_Space)
        assert not button.is_counting_down() and hits == []

        QTest.keyClick(button, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
        assert button.is_counting_down() and hits == []
        assert _wait_until(lambda: hits == [True], 2.0)
        assert not button.is_counting_down()
    finally:
        button.close()


def test_search_field_expands_on_click_and_collapses_when_empty(qapp) -> None:
    from azimut.ui.theme import ThemeManager

    manager = ThemeManager.instance()
    previous = manager.reduce_motion()
    try:
        manager.set_reduce_motion(False)
        host = QWidget()
        layout = QHBoxLayout(host)
        field = SearchField(expanded_width=220)
        field.setPlaceholderText("Rechercher un dossier…")
        other = QSlider(Qt.Orientation.Horizontal)
        layout.addWidget(field)
        layout.addWidget(other)
        host.resize(560, 60)
        host.show()
        host.activateWindow()
        qapp.processEvents()
        other.setFocus()
        field.collapse(animate=False)
        qapp.processEvents()
        collapsed = field.width()
        assert not field.is_expanded()
        assert collapsed == field.collapsed_width() < field.expanded_width()
        assert field.placeholderText() == "Rechercher un dossier…"
        assert field.accessibleName() == "Rechercher un dossier"
        assert field.isReadOnly()
        assert field.focusPolicy() & Qt.FocusPolicy.TabFocus

        QTest.mouseClick(field, Qt.MouseButton.LeftButton, pos=field.rect().center())
        qapp.processEvents()
        assert field.is_expanded() and field.hasFocus() and not field.isReadOnly()
        assert _wait_until(lambda: field.width() == field.expanded_width())

        QTest.keyClicks(field, "voyage")
        assert field.text() == "voyage"
        other.setFocus()
        qapp.processEvents()
        assert _wait_until(lambda: field.is_expanded() and field.width() == field.expanded_width())

        field.setFocus()
        qapp.processEvents()
        QTest.keyClick(field, Qt.Key.Key_Escape)
        qapp.processEvents()
        assert _wait_until(lambda: not field.is_expanded() and field.width() == collapsed)
        assert field.text() == "" and field.hasFocus()

        QTest.keyClick(field, Qt.Key.Key_Space)
        qapp.processEvents()
        assert _wait_until(lambda: field.is_expanded() and field.width() == field.expanded_width())

        # Un clic sur le fond, sans changement de focus, replie aussi le champ vide.
        QTest.mouseClick(host, Qt.MouseButton.LeftButton, pos=QPoint(2, 2))
        qapp.processEvents()
        assert _wait_until(lambda: not field.is_expanded() and field.width() == collapsed)

        field.setFocus()
        qapp.processEvents()
        assert _wait_until(lambda: field.is_expanded())
        other.setFocus()
        qapp.processEvents()
        assert _wait_until(lambda: not field.is_expanded() and field.width() == collapsed)
        host.close()
    finally:
        manager.set_reduce_motion(previous)


def test_search_field_opens_and_closes_instantly_with_reduced_motion(qapp) -> None:
    from azimut.ui.theme import ThemeManager

    manager = ThemeManager.instance()
    previous = manager.reduce_motion()
    try:
        manager.set_reduce_motion(True)
        host = QWidget()
        layout = QHBoxLayout(host)
        field = SearchField(expanded_width=200)
        other = QSlider(Qt.Orientation.Horizontal)
        layout.addWidget(field)
        layout.addWidget(other)
        host.resize(560, 60)
        host.show()
        qapp.processEvents()
        other.setFocus()
        field.collapse(animate=False)
        qapp.processEvents()

        field.setText("photo")
        qapp.processEvents()
        assert field.is_expanded() and field.width() == field.expanded_width()
        field.clear()
        qapp.processEvents()
        assert not field.is_expanded() and field.width() == field.collapsed_width()

        QTest.mouseClick(field, Qt.MouseButton.LeftButton, pos=field.rect().center())
        qapp.processEvents()
        assert field.is_expanded() and field.width() == field.expanded_width()
        assert field.hasFocus() and not field.isReadOnly()
        QTest.keyClick(field, Qt.Key.Key_Escape)
        qapp.processEvents()
        assert not field.is_expanded() and field.width() == field.collapsed_width()
        host.close()
    finally:
        manager.set_reduce_motion(previous)


def _wheel_event(angle_y: int = 0, pixel_y: int = 0) -> QWheelEvent:
    return QWheelEvent(QPointF(10, 10), QPointF(10, 10), QPoint(0, pixel_y), QPoint(0, angle_y),
                       Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                       Qt.ScrollPhase.NoScrollPhase, False)


def test_segmented_control_steps_with_wheel_and_accumulates_trackpad(qapp) -> None:
    control = SegmentedControl()
    for text in ("Système", "Sombre", "Clair"):
        control.addItem(text)
    seen: list[int] = []
    control.currentIndexChanged.connect(seen.append)
    control.show()
    qapp.processEvents()

    down = _wheel_event(angle_y=-120)
    QApplication.sendEvent(control, down)
    assert control.currentIndex() == 1 and seen == [1] and down.isAccepted()

    down = _wheel_event(angle_y=-120)
    QApplication.sendEvent(control, down)
    assert control.currentIndex() == 2 and seen == [1, 2]

    # Dernier choix : le contrôle ne déborde pas et la page peut défiler, même avec
    # un petit geste de trackpad qui n'atteint pas le seuil.
    for _ in range(2):
        edge = _wheel_event(angle_y=-15)
        QApplication.sendEvent(control, edge)
        assert control.currentIndex() == 2 and not edge.isAccepted()
    edge = _wheel_event(angle_y=-120)
    QApplication.sendEvent(control, edge)
    assert control.currentIndex() == 2 and not edge.isAccepted()

    up = _wheel_event(angle_y=120)
    QApplication.sendEvent(control, up)
    assert control.currentIndex() == 1 and seen == [1, 2, 1]

    # Trackpad : un petit geste est cumulé avant de changer de choix.
    control.setCurrentIndex(0)
    seen.clear()
    at_start = _wheel_event(angle_y=15)
    QApplication.sendEvent(control, at_start)
    assert control.currentIndex() == 0 and not at_start.isAccepted()
    partial = _wheel_event(pixel_y=-12)
    QApplication.sendEvent(control, partial)
    assert control.currentIndex() == 0 and partial.isAccepted()
    QApplication.sendEvent(control, _wheel_event(pixel_y=-12))
    assert control.currentIndex() == 1 and seen == [1]

    # Désactivé ou avec un seul choix, le contrôle laisse défiler la page.
    control.setEnabled(False)
    blocked = _wheel_event(angle_y=-120)
    QApplication.sendEvent(control, blocked)
    assert control.currentIndex() == 1
    control.setEnabled(True)
    single = SegmentedControl()
    single.addItem("Unique")
    single.show()
    qapp.processEvents()
    alone = _wheel_event(angle_y=-120)
    QApplication.sendEvent(single, alone)
    assert single.currentIndex() == 0 and not alone.isAccepted()
    single.close()
    control.close()


def test_no_wheel_controls_ignore_wheel_events(qapp) -> None:
    host = QWidget()
    layout = QVBoxLayout(host)
    combo = NoWheelComboBox()
    combo.addItems(["A", "B", "C"])
    combo.setCurrentIndex(1)
    spin = NoWheelSpinBox()
    spin.setRange(0, 10)
    spin.setValue(5)
    slider = NoWheelSlider(Qt.Orientation.Horizontal)
    slider.setRange(0, 10)
    slider.setValue(5)
    mirrored = MirroredSlider(Qt.Orientation.Horizontal)
    mirrored.setRange(0, 10)
    mirrored.setValue(5)
    widgets = (combo, spin, slider, mirrored)
    for widget in widgets:
        layout.addWidget(widget)
    host.show()
    qapp.processEvents()

    for delta in (120, -120):
        for widget in widgets:
            event = _wheel_event(angle_y=delta)
            QApplication.sendEvent(widget, event)
            assert not event.isAccepted()
    assert combo.currentIndex() == 1
    assert spin.value() == 5
    assert slider.value() == 5
    assert mirrored.value() == 5
    host.close()


def test_combo_popup_paints_rounded_glass_and_selected_pill(qapp) -> None:
    """Le menu ouvert est une plaque arrondie ; le choix courant est une pastille d'action."""
    previous_qss = qapp.styleSheet()
    manager = ThemeManager.instance()
    manager.set_style("basic")
    manager.apply(qapp)
    combo = NoWheelComboBox()
    combo.addItems(["Un", "Deux", "Trois"])
    combo.resize(240, 34)
    combo.show()
    qapp.processEvents()
    try:
        combo.showPopup()
        qapp.processEvents()
        popup = combo.view().window()
        assert popup.objectName() == "AzimutComboPopup"
        assert popup.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        image = popup.grab().toImage()
        assert image.pixelColor(0, 0).alpha() == 0
        assert image.pixelColor(image.width() // 2, 0).name() == token("border")
        view = combo.view()
        rect = view.visualRect(view.model().index(0, 0))
        point = view.viewport().mapTo(popup, QPoint(rect.right() - scaled(8), rect.center().y()))
        assert image.pixelColor(point).name() == action_color()
    finally:
        combo.hidePopup()
        combo.close()
        qapp.setStyleSheet(previous_qss)


def test_search_field_extends_towards_the_left_in_rtl(qapp) -> None:
    host = QWidget()
    host.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
    layout = QHBoxLayout(host)
    field = SearchField(expanded_width=220)
    layout.addWidget(field)
    layout.addStretch(1)
    host.resize(520, 60)
    host.show()
    qapp.processEvents()
    field.clearFocus()
    field.collapse(animate=False)
    qapp.processEvents()
    right = field.geometry().right()
    x_before = field.x()
    field.expand(focus=False, animate=False)
    qapp.processEvents()
    assert field.is_expanded() and field.width() == field.expanded_width()
    assert field.geometry().right() == right
    assert field.x() < x_before
    host.close()
