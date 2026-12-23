"""Notifications liquides : apparition, file d'attente et mode sans animation."""
from __future__ import annotations

import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QEvent, QObject, QPoint, QRect, Qt
from PySide6.QtGui import QFont, QFontMetrics
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QVBoxLayout, QWidget

from azimut.core.prefs import Preferences
from azimut.ui.notification import (
    LiquidNotification,
    SleepGuardNotification,
    notify_persistent,
    notify_window,
)
from azimut.ui.theme import ThemeManager


@pytest.fixture(scope="module")
def qt_app():
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def manager(qt_app, tmp_path, monkeypatch):
    theme = ThemeManager(Preferences(tmp_path / "prefs.json"))
    monkeypatch.setattr(ThemeManager, "_instance", theme)
    return theme


def _host(qt_app) -> QWidget:
    host = QWidget()
    host.resize(800, 360)
    layout = QVBoxLayout(host)
    layout.addWidget(QLabel("Contenu"))
    host.show()
    qt_app.processEvents()
    return host


def _is_on_top(host: QWidget, widget: QWidget) -> bool:
    """Le widget est-il celui que la fenêtre renvoie à l'endroit où il se trouve ?"""
    found = host.childAt(widget.mapTo(host, widget.rect().center()))
    while found is not None and found is not widget:
        found = found.parentWidget()
    return found is widget


def _wait_for(qt_app, predicate, timeout: float = 1.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        qt_app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _pill_rect(toast: LiquidNotification, host: QWidget) -> tuple[float, float, float, float]:
    """Rectangle cible de la capsule peinte, dans les coordonnées de ``host``."""
    z, width, height, center_y = toast._metrics()
    if toast.inline:
        left, span = toast._available_span(z)
        center_x = left + span / 2.0
    else:
        center_x = toast.width() / 2.0
    origin = toast.mapTo(host, QPoint(0, 0))
    return (origin.x() + center_x - width / 2.0, origin.y() + center_y - height / 2.0,
            width, height)


def _overlaps(a: tuple[float, float, float, float],
              b: tuple[float, float, float, float]) -> bool:
    return (min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0]) > 0.5
            and min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1]) > 0.5)


class _PaintCounter(QObject):
    """Compte les événements de peinture reçus par un widget."""

    def __init__(self) -> None:
        super().__init__()
        self.count = 0

    def eventFilter(self, watched: object, event: QEvent) -> bool:  # noqa: N802
        if event.type() == QEvent.Type.Paint:
            self.count += 1
        return False


def test_toast_appears_with_its_content_and_can_be_dismissed(qt_app):
    host = _host(qt_app)
    toast = LiquidNotification(host)
    toast.show_notification("Convert", "3 fichiers traités")
    qt_app.processEvents()
    assert toast.is_animating() and toast.isVisibleTo(host)
    assert toast.title() == "Convert" and toast.message() == "3 fichiers traités"
    assert toast.kind() == "success" and not toast.grab().isNull()

    toast.dismiss()
    qt_app.processEvents()
    assert not toast.is_animating() and not toast.isVisible()
    host.close()


def test_notifications_are_queued_and_reuse_the_window_toast(qt_app):
    host = _host(qt_app)
    first = notify_window(host, "Convert", "Premier")
    second = notify_window(host, "Dedup", "Deuxième")
    assert first is second and first.title() == "Convert"
    assert len(first._queue) == 1
    first.dismiss()
    assert _wait_for(qt_app, lambda: first.title() == "Dedup")
    first.dismiss()
    host.close()


def test_inline_notification_stays_inside_its_header_lane(qt_app):
    host = _host(qt_app)
    lane = QWidget(host)
    lane.setGeometry(250, 60, 300, 40)
    lane.show()
    qt_app.processEvents()

    toast = LiquidNotification(lane, inline=True)
    toast.show_notification("Convert", "3 fichiers traités")
    qt_app.processEvents()
    assert toast.inline and toast.is_animating()
    assert toast.geometry() == lane.rect()
    _, target_w, target_h, _ = toast._metrics()
    assert 0 < target_w <= lane.width()
    assert 0 < target_h <= lane.height()
    assert not toast.grab().isNull()

    toast.dismiss()
    host.close()


def test_inline_notification_width_follows_its_content(qt_app):
    host = _host(qt_app)
    lane = QWidget(host)
    lane.setGeometry(100, 60, 700, 40)
    lane.show()
    qt_app.processEvents()

    short = LiquidNotification(lane, inline=True)
    short.show_notification("Convert", "3 fichiers traités")
    _, short_width, _, _ = short._metrics()
    long = LiquidNotification(lane, inline=True)
    long.show_notification("Un titre vraiment beaucoup plus long que les autres",
                           "avec un message encore plus long pour tester la largeur")
    _, long_width, _, _ = long._metrics()

    assert 0 < short_width < long_width <= lane.width()
    short.dismiss()
    long.dismiss()
    host.close()


def test_notify_window_prefers_the_visible_notification_lane(qt_app):
    host = _host(qt_app)
    lane = QWidget(host)
    lane.setGeometry(250, 60, 300, 40)
    lane.show()
    host.notification_lane = lane
    qt_app.processEvents()

    toast = notify_window(lane, "Convert", "Premier")
    assert toast.parentWidget() is lane and toast.inline

    toast.dismiss()
    lane.resize(80, 40)                       # trop étroite : retour au toast de fenêtre
    qt_app.processEvents()
    fallback = notify_window(host, "Convert", "Deuxième")
    assert fallback.parentWidget() is host and not fallback.inline
    fallback.dismiss()
    host.close()


def test_toast_hides_automatically_after_its_duration(qt_app):
    host = _host(qt_app)
    toast = LiquidNotification(host)
    toast.total_ms = 80
    toast.show_notification("Convert", "3 fichiers traités")
    assert toast.is_animating()
    assert _wait_for(qt_app, lambda: not toast.is_animating(), timeout=1.0)
    assert not toast.isVisible()
    host.close()


def test_reduced_motion_shows_the_toast_without_the_drop(qt_app, manager):
    manager.set_reduce_motion(True)
    try:
        host = _host(qt_app)
        toast = LiquidNotification(host)
        toast.show_notification("Convert", "3 fichiers traités")
        qt_app.processEvents()
        assert toast.is_animating() and toast._reduced
        assert not toast.grab().isNull()
        toast.dismiss()
        host.close()
    finally:
        manager.set_reduce_motion(False)


def test_persistent_notification_stays_until_it_is_closed(qt_app):
    """La carte ne s'efface jamais seule : elle attend le clic sur sa croix."""
    host = _host(qt_app)
    text = "Merci d'avoir téléchargé cette application !\n\nDeuxième paragraphe."
    card = notify_persistent(host, "Merci !", text)
    qt_app.processEvents()

    assert card is not None and card.isVisibleTo(host)
    assert card.title() == "Merci !" and card.message() == text
    assert card.geometry().top() >= 0 and card.width() <= host.width()
    assert not card.grab().isNull()

    assert _wait_for(qt_app, lambda: card._progress >= 0.999)   # fin de l'ouverture
    qt_app.processEvents()                     # le temps passe : rien ne la retire
    assert card.isVisible()

    closed: list[int] = []
    card.closed.connect(lambda: closed.append(1))
    card.close_button.click()
    assert _wait_for(qt_app, lambda: closed == [1], timeout=1.0)
    host.close()


def test_persistent_notification_opens_and_closes_as_a_splash(qt_app):
    """La carte naît en goutte et se referme dans l'autre sens, le texte en fondu."""
    host = _host(qt_app)
    card = notify_persistent(host, "Merci !", "Un texte assez long.\n\nDeuxième paragraphe.")

    assert card._progress < 0.999
    assert card._splash_rect().width() < card._card_rect().width()
    assert card._opacity.opacity() == 0.0            # le texte attend la fin de l'ouverture

    assert _wait_for(qt_app, lambda: card._progress >= 0.999)
    assert card._opacity.opacity() == 1.0
    assert card._splash_rect() == card._card_rect()

    closed: list[int] = []
    card.closed.connect(lambda: closed.append(1))
    card.close_button.click()
    assert card._closing
    assert _wait_for(qt_app, lambda: card._progress < 0.5, timeout=0.5)
    assert card._splash_rect().width() < card._card_rect().width()
    assert _wait_for(qt_app, lambda: closed == [1], timeout=1.0)
    host.close()


def test_persistent_notification_genie_starts_from_its_anchor(qt_app):
    """Le splash naît au centre du logo et non au centre de la future carte."""
    host = _host(qt_app)
    anchor = QLabel(host)
    anchor.setGeometry(60, 12, 28, 28)
    anchor.show()
    qt_app.processEvents()

    card = notify_persistent(host, "Merci !", "Texte", anchor=anchor)
    qt_app.processEvents()
    assert card is not None and card._start_pos is not None

    # Au début, la goutte est peinte au centre local (largeur/2, pad + goutte/2).
    z = ThemeManager.instance().zoom()
    drop = max(16.0, 30.0 * z)
    centre = anchor.mapTo(host, anchor.rect().center())
    assert abs(card._start_pos.x() + card.width() / 2 - centre.x()) <= 1.5
    assert abs(card._start_pos.y() + card._pad + drop / 2 - centre.y()) <= 1.5

    assert _wait_for(qt_app, lambda: card._progress >= 0.999)
    assert card.geometry().left() >= 0
    anchor_left = anchor.mapTo(host, QPoint(0, 0)).x()
    assert abs(card.geometry().left() + card._pad - anchor_left) <= 2
    assert card.geometry().center().x() < host.width() // 2
    card.close_button.click()
    assert _wait_for(qt_app, lambda: not card.isVisible(), timeout=1.0)
    host.close()


def test_persistent_notification_returns_above_content_added_later(qt_app):
    """Un repli de module ou une page ajoutée après coup ne doit pas couvrir la carte."""
    host = _host(qt_app)
    card = notify_persistent(host, "Merci !", "Texte")
    assert _wait_for(qt_app, lambda: card._progress >= 0.999)

    cover = QLabel("Autre page", host)
    cover.setGeometry(0, 0, host.width(), host.height())
    cover.show()
    cover.raise_()

    assert _wait_for(qt_app, lambda: _is_on_top(host, card))
    assert card.isVisible()
    host.close()


def test_persistent_notification_can_be_closed_while_it_opens(qt_app):
    host = _host(qt_app)
    card = notify_persistent(host, "Merci !", "Texte")
    assert card._progress < 0.999

    closed: list[int] = []
    card.closed.connect(lambda: closed.append(1))
    card.close_button.click()
    assert _wait_for(qt_app, lambda: closed == [1], timeout=1.0)
    host.close()


def test_persistent_notification_skips_the_splash_when_motion_is_reduced(qt_app, manager):
    manager.set_reduce_motion(True)
    try:
        host = _host(qt_app)
        card = notify_persistent(host, "Merci !", "Texte")
        qt_app.processEvents()
        assert card._progress == 1.0 and card._opacity.opacity() == 1.0
        assert card._splash_rect() == card._card_rect()

        card.close_button.click()
        assert not card.isVisible()
        host.close()
    finally:
        manager.set_reduce_motion(False)


def test_sleep_guard_notification_opens_then_collapses_to_a_round_icon(qt_app):
    host = _host(qt_app)
    host.resize(800, 420)
    notice = SleepGuardNotification(host)
    notice.auto_collapse_ms = 60
    try:
        notice.show_active()
        qt_app.processEvents()
        assert notice.isVisibleTo(host) and notice.is_expanded()
        assert notice.title() == "Veille automatique suspendue"
        assert notice.geometry().right() <= host.width()
        assert notice.x() > host.width() // 2
        assert not notice.grab().isNull()

        assert _wait_for(qt_app, lambda: notice._progress > 0.95, timeout=1.5)
        assert notice.width() > notice.height()

        assert _wait_for(qt_app, lambda: not notice.is_expanded() and notice._progress == 0.0,
                        timeout=1.5)
        assert notice.width() == notice.height() < notice.CARD_WIDTH

        notice.auto_collapse_ms = 800       # laisse l'animation de dépliage se terminer
        QTest.mouseClick(notice, Qt.MouseButton.LeftButton, pos=notice.rect().center())
        assert _wait_for(qt_app, lambda: notice._progress > 0.95, timeout=1.5)
        assert notice.is_expanded() and notice.width() > notice.height()

        notice.collapse()
        assert _wait_for(qt_app, lambda: notice._progress == 0.0, timeout=1.5)
        assert notice.width() == notice.height() < notice.CARD_WIDTH

        notice.show_inactive()
        assert notice.is_closing() and notice.isVisible()
        assert _wait_for(qt_app, lambda: 0.0 < notice._exit < 1.0, timeout=1.0)
        assert notice.isVisible()
        assert _wait_for(qt_app, lambda: not notice.isVisible(), timeout=1.5)
        assert not notice.is_closing()
    finally:
        host.close()


def test_sleep_guard_notification_sits_just_left_of_its_anchor(qt_app):
    from PySide6.QtWidgets import QPushButton

    host = _host(qt_app)
    anchor = QPushButton("Outils", host)
    anchor.setGeometry(620, 30, 100, 38)
    anchor.show()
    notice = SleepGuardNotification(host)
    notice.set_anchor(anchor)
    notice.show_active()
    qt_app.processEvents()
    try:
        assert notice.geometry().right() < anchor.geometry().left()
        assert anchor.geometry().left() - notice.geometry().right() <= 12
        assert abs(notice.geometry().center().y() - anchor.geometry().center().y()) <= 2
    finally:
        notice.show_inactive()
        host.close()


def test_sleep_guard_and_toast_never_overlap_in_a_narrow_lane(qt_app):
    """Dans un couloir étroit, le témoin se replie et laisse toute la place au toast."""
    host = _host(qt_app)
    lane = QWidget(host)
    lane.setGeometry(250, 60, 200, 40)
    lane.show()
    anchor = QPushButton("Outils", host)
    anchor.setGeometry(460, 62, 80, 36)
    anchor.show()
    host.notification_lane = lane
    notice = SleepGuardNotification(host)
    notice.set_anchor(anchor)
    notice.auto_collapse_ms = 60000
    host.sleep_guard_notification = notice
    qt_app.processEvents()
    try:
        notice.show_active()
        qt_app.processEvents()
        assert _wait_for(qt_app, lambda: notice._inline and not notice._entering
                        and notice._progress >= 0.999)
        assert notice.is_expanded() and notice.width() > notice.height()

        toast = notify_window(lane, "Traitement terminé",
                              "12 fichier(s) traité(s) · 0 erreur(s)")
        qt_app.processEvents()
        assert toast.inline
        assert _wait_for(qt_app, lambda: not notice.is_expanded() and notice._progress == 0.0)

        n = QRect(notice.mapTo(host, QPoint(0, 0)), notice.size())
        lane_rect = lane.geometry()
        assert lane_rect.contains(n)
        pill = _pill_rect(toast, host)
        assert pill[0] >= lane_rect.left() - 1
        assert pill[0] + pill[2] <= lane_rect.left() + lane_rect.width() + 1
        assert not _overlaps(pill, (n.x(), n.y(), n.width(), n.height()))

        # Le clic sur la pastille ne déplie pas le témoin tant que le toast est là.
        QTest.mouseClick(notice, Qt.MouseButton.LeftButton, pos=notice.rect().center())
        qt_app.processEvents()
        assert not notice.is_expanded() and notice._progress == 0.0
        # Toast retiré, le témoin peut à nouveau s'ouvrir.
        toast.dismiss()
        qt_app.processEvents()
        notice.expand()
        assert _wait_for(qt_app, lambda: notice.is_expanded() and not notice._entering
                        and notice._progress > 0.95)
    finally:
        notice.show_inactive()
        host.close()


def test_sleep_guard_and_toast_stay_open_side_by_side_in_a_wide_lane(qt_app):
    """Quand le couloir est assez large, le témoin déplié et la capsule cohabitent."""
    host = _host(qt_app)
    host.resize(900, 360)
    lane = QWidget(host)
    lane.setGeometry(150, 60, 460, 40)
    lane.show()
    anchor = QPushButton("Outils", host)
    anchor.setGeometry(620, 62, 80, 36)
    anchor.show()
    host.notification_lane = lane
    notice = SleepGuardNotification(host)
    notice.set_anchor(anchor)
    notice.auto_collapse_ms = 60000
    host.sleep_guard_notification = notice
    qt_app.processEvents()
    try:
        notice.show_active()
        qt_app.processEvents()
        assert _wait_for(qt_app, lambda: notice._inline and not notice._entering
                        and notice._progress >= 0.999)
        assert notice.is_expanded() and notice.width() > notice.height()

        toast = notify_window(lane, "Traitement terminé",
                              "12 fichier(s) traité(s) · 0 erreur(s)")
        qt_app.processEvents()
        assert toast.inline
        assert notice.is_expanded() and notice._progress >= 0.999

        n = QRect(notice.mapTo(host, QPoint(0, 0)), notice.size())
        pill = _pill_rect(toast, host)
        lane_rect = lane.geometry()
        assert lane_rect.contains(n)
        assert not _overlaps(pill, (n.x(), n.y(), n.width(), n.height()))
        assert pill[0] + pill[2] < n.x()
    finally:
        notice.show_inactive()
        host.close()


def test_free_toast_rests_below_the_header_with_its_spout_and_full_message(qt_app):
    """Le toast libre laisse le bec sous l'en-tête et n'élide pas son message."""
    host = _host(qt_app)
    header = QWidget(host)
    header.setGeometry(0, 0, 800, 80)
    header.show()
    host.header = header
    qt_app.processEvents()
    message = "3 fichier(s) traité(s) · 0 erreur(s)"
    toast = notify_window(host, "Convert", message)
    qt_app.processEvents()
    try:
        assert not toast.inline
        z, width, height, center_y = toast._metrics()
        top = center_y - height / 2.0
        header_bottom = header.mapTo(host, QPoint(0, header.height())).y()
        assert top - toast.SPOUT * z >= header_bottom + 12 - 0.5
        font = QFont(toast.font())
        font.setPixelSize(max(9, round(12 * z)))
        needed = QFontMetrics(font).horizontalAdvance(message)
        assert width - 76 * z >= needed + 2
        assert not toast.grab().isNull()
        # Pendant la chute comme au retrait, le bec reste sous l'en-tête.
        for moment in (0.0, 0.1, 0.25, 3.45, 3.65):
            _, frame_h, frame_cy, _, _ = toast._layout(moment)
            assert frame_cy - frame_h / 2.0 - toast.SPOUT * z >= header_bottom - 0.5, moment
    finally:
        toast.dismiss()
        host.close()


def test_reduced_motion_repaints_the_inline_toast_when_the_guard_reappears(qt_app, manager):
    """Toast immobile déjà affiché : la pastille qui revient doit le faire se redessiner."""
    manager.set_reduce_motion(True)
    host = _host(qt_app)
    lane = QWidget(host)
    lane.setGeometry(250, 60, 200, 40)
    lane.show()
    anchor = QPushButton("Outils", host)
    anchor.setGeometry(460, 62, 80, 36)
    anchor.show()
    host.notification_lane = lane
    notice = SleepGuardNotification(host)
    notice.set_anchor(anchor)
    notice.auto_collapse_ms = 60000
    host.sleep_guard_notification = notice
    qt_app.processEvents()
    toast = None
    counter = _PaintCounter()
    try:
        notice.show_active()
        qt_app.processEvents()
        assert notice._inline and notice.is_expanded()
        toast = notify_window(lane, "Traitement terminé",
                              "12 fichier(s) traité(s) · 0 erreur(s)")
        qt_app.processEvents()
        assert toast.inline and toast._reduced
        assert not notice.is_expanded() and notice._progress == 0.0
        QTest.qWait(40)
        qt_app.processEvents()

        notice.show_inactive()             # disparaît immédiatement en mouvement réduit
        qt_app.processEvents()
        assert not notice.isVisible()
        QTest.qWait(40)
        qt_app.processEvents()

        toast.installEventFilter(counter)
        notice.show_active()               # même géométrie repliée, mais le toast doit suivre
        qt_app.processEvents()
        assert notice.isVisible() and not notice.is_expanded() and notice._progress == 0.0
        QTest.qWait(60)
        qt_app.processEvents()
        assert counter.count > 0, "le toast doit se redessiner pour laisser la place à la pastille"
        n = QRect(notice.mapTo(host, QPoint(0, 0)), notice.size())
        assert not _overlaps(_pill_rect(toast, host), (n.x(), n.y(), n.width(), n.height()))
    finally:
        if toast is not None:
            toast.removeEventFilter(counter)
            toast.dismiss()
        notice.show_inactive()
        host.close()
        manager.set_reduce_motion(False)


def test_reduced_motion_repaints_the_free_toast_below_a_sleep_card(qt_app, manager):
    """Toast libre immobile : la carte de veille apparue après lui le replace et le redessine."""
    manager.set_reduce_motion(True)
    host = _host(qt_app)
    header = QWidget(host)
    header.setGeometry(0, 0, 800, 80)
    header.show()
    host.header = header
    host.header_host = header
    anchor = QPushButton("Outils", host)
    anchor.setGeometry(620, 200, 80, 36)
    anchor.show()
    qt_app.processEvents()
    toast = notify_window(host, "Convert", "3 fichier(s) traité(s) · 0 erreur(s)")
    qt_app.processEvents()
    QTest.qWait(30)
    qt_app.processEvents()
    notice = SleepGuardNotification(host)
    notice.set_anchor(anchor)
    notice.auto_collapse_ms = 60000
    host.sleep_guard_notification = notice
    counter = _PaintCounter()
    toast.installEventFilter(counter)
    try:
        notice.show_active()
        qt_app.processEvents()
        QTest.qWait(40)
        qt_app.processEvents()
        assert notice.isVisible() and notice.is_expanded() and not notice._inline
        z, _, height, center_y = toast._metrics()
        n = QRect(notice.mapTo(host, QPoint(0, 0)), notice.size())
        assert center_y - height / 2.0 >= n.y() + n.height() + 12 - 0.5
        assert not _overlaps(_pill_rect(toast, host), (n.x(), n.y(), n.width(), n.height()))
        assert counter.count > 0, "le toast libre doit se redessiner sous la carte"

        # En mode normal, la chute et le retrait restent eux aussi sous la carte.
        manager.set_reduce_motion(False)
        toast._reduced = False
        for moment in (0.0, 0.1, 0.25, 3.45, 3.65):
            _, frame_h, frame_cy, _, _ = toast._layout(moment)
            assert frame_cy - frame_h / 2.0 - toast.SPOUT * z >= n.y() + n.height() - 0.5, moment
    finally:
        toast.removeEventFilter(counter)
        toast.dismiss()
        notice.show_inactive()
        host.close()
        manager.set_reduce_motion(False)


def test_inline_toast_ignores_a_floating_sleep_card_outside_the_lane(qt_app):
    """Seul un témoin réellement intégré au couloir réduit la bande utile du toast."""
    host = _host(qt_app)
    lane = QWidget(host)
    lane.setGeometry(100, 20, 500, 40)
    lane.show()
    host.notification_lane = lane
    notice = SleepGuardNotification(host)
    host.sleep_guard_notification = notice
    notice.show()
    qt_app.processEvents()
    assert notice.isVisible() and not notice._inline
    toast = notify_window(lane, "Convert", "3 fichier(s) traité(s) · 0 erreur(s)")
    qt_app.processEvents()
    try:
        assert toast.inline
        left, span = toast._available_span(toast._zoom())
        assert left == 0.0 and span == float(lane.width())
    finally:
        toast.dismiss()
        notice.hide()
        host.close()


def test_persistent_notification_is_unique_per_window(qt_app):
    host = _host(qt_app)
    first = notify_persistent(host, "Merci !", "Texte")
    second = notify_persistent(host, "Autre", "Autre texte")
    qt_app.processEvents()
    assert first is second and second.title() == "Autre"

    second.close_button.click()
    host.close()
