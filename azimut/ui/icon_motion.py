"""Animations de survol des icônes animées (lucide-animated).

Les SVG sont statiques une fois rendus par ``QSvgRenderer``. Ce module anime donc les
pixmaps existants : rotation, translation, échelle et opacité propres à chaque icône
(voir ``icons.hovered_pixmap`` et :mod:`azimut.ui.icon_animation`). Il respecte
« Réduire les animations » et n'anime que les QIcon créés par :mod:`azimut.ui.icons`.
"""
from __future__ import annotations

import math
import time
from collections.abc import Callable
from contextlib import suppress

from PySide6.QtCore import QEasingCurve, QEvent, QObject, QPoint, QSize, QTimer, Qt, QVariantAnimation
from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtWidgets import QTabBar, QWidget
from shiboken6 import isValid

from azimut.ui import icons
from azimut.ui.theme import ThemeManager


class _HoverAnimation(QObject):
    """Horloge commune : progression 0 → 1 à l'entrée, retour à 0 à la sortie."""

    DURATION_MS = 260

    def __init__(self, watch: QWidget) -> None:
        super().__init__(watch)
        self._watch: QWidget | None = watch
        self._progress = 0.0
        self._active = False
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(self.DURATION_MS)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._anim.valueChanged.connect(self._on_frame)
        self._anim.finished.connect(self._on_finished)
        watch.installEventFilter(self)
        # Les connexions au thème sont globales : sans cette déconnexion, un widget
        # détruit continuait de recevoir des signaux et de peindre son icône, ce qui
        # levait « Internal C++ object already deleted » dans la boucle d'événements.
        watch.destroyed.connect(self._on_watch_destroyed)
        self._manager = ThemeManager.instance()
        self._manager.changed.connect(self._on_environment_changed)
        self._manager.accessibility_changed.connect(self._on_environment_changed)

    def _watch_alive(self) -> bool:
        # Pendant la destruction d'un widget, Qt appelle encore ses filtres alors que
        # PySide a déjà vidé les attributs Python du filtre : getattr est indispensable.
        watch = getattr(self, "_watch", None)
        return watch is not None and isValid(watch)

    def _on_watch_destroyed(self, *_args: object) -> None:
        """Le widget surveillé n'existe plus : on coupe l'animation et les signaux."""
        self._watch = None
        anim = getattr(self, "_anim", None)
        if anim is not None:
            anim.stop()
        # Le singleton reste accessible même si les attributs de l'objet ont été vidés.
        manager = getattr(self, "_manager", None) or ThemeManager.instance()
        for signal in (manager.changed, manager.accessibility_changed):
            with suppress(RuntimeError, TypeError):
                signal.disconnect(self._on_environment_changed)

    def eventFilter(self, watched: object, event: QEvent) -> bool:  # noqa: N802
        watch = getattr(self, "_watch", None)
        if watch is None or watched is not watch or not self._watch_alive():
            return False
        if event.type() == QEvent.Type.Enter:
            self._to(1.0)
        elif event.type() in (QEvent.Type.Leave, QEvent.Type.Hide):
            self._to(0.0)
        return False

    def _to(self, target: float) -> None:
        if not self._watch_alive():
            return
        if target > 0.0:
            if not icons.motion_enabled():
                self._restore()
                return
            if not self._active and not self._capture():
                return
            if self._active and self._progress >= 0.999:
                return
            start = self._progress
        else:
            if not self._active:
                return
            start = self._progress
        self._anim.stop()
        self._anim.setStartValue(start)
        self._anim.setEndValue(float(target))
        self._anim.start()

    def _on_frame(self, value: object) -> None:
        try:
            self._progress = max(0.0, min(1.0, float(value)))
        except (TypeError, ValueError):
            return
        self._apply(self._progress)

    def _on_finished(self) -> None:
        if self._progress <= 0.001:
            self._restore()

    def _on_environment_changed(self, *_args: object) -> None:
        """Le thème ou l'accessibilité change : on repose immédiatement l'icône."""
        if not self._watch_alive():
            self._on_watch_destroyed()
            return
        self._anim.stop()
        self._restore()

    def _restore(self) -> None:
        if self._watch_alive() and getattr(self, "_active", False):
            self._apply(0.0)
        self._active = False
        self._progress = 0.0

    def _capture(self) -> bool:  # pragma: no cover - interface
        raise NotImplementedError

    def _apply(self, progress: float) -> None:  # pragma: no cover - interface
        raise NotImplementedError


class HoverIcon(_HoverAnimation):
    """Fait respirer l'icône d'un bouton ou d'un autre widget à QIcon."""

    def __init__(self, widget: QWidget, get_icon: Callable[[], QIcon],
                 set_icon: Callable[[QIcon], None]) -> None:
        self._get_icon = get_icon
        self._set_icon = set_icon
        self._name = ""
        self._base_icon = QIcon()
        self._base_pixmap = QPixmap()
        self._disabled_pixmap = QPixmap()
        super().__init__(widget)

    def _capture(self) -> bool:
        watch = self._watch
        if watch is None or not isValid(watch):
            return False
        icon = self._get_icon()
        if icon.isNull():
            return False
        name = icons.icon_name(icon)
        if not name:
            return False
        # Le bouton peut demander une taille d'icône différente de celle du QIcon
        # (souvent 16 px alors que le pictogramme est rendu en 18 px) : garder la
        # taille native évite de le rétrécir pendant l'animation.
        sizes = [size for size in icon.availableSizes() if size.isValid()]
        size = sizes[0] if sizes else watch.iconSize()
        if not size.isValid() or size.width() <= 0 or size.height() <= 0:
            size = QSize(18, 18)
        base = icon.pixmap(size, QIcon.Mode.Normal)
        if base.isNull():
            return False
        self._name = name
        self._base_icon = QIcon(icon)
        self._base_pixmap = base
        self._disabled_pixmap = icon.pixmap(size, QIcon.Mode.Disabled)
        self._anim.setDuration(icons.hover_duration(name, self.DURATION_MS))
        self._active = True
        return True

    def _apply(self, progress: float) -> None:
        if not getattr(self, "_active", False) or not self._watch_alive():
            return
        if progress <= 0.001:
            self._set_icon(self._base_icon)
            return
        pixmap = icons.hovered_pixmap(self._base_pixmap, self._name, progress)
        animated = QIcon()
        animated.addPixmap(pixmap, QIcon.Mode.Normal)
        if not self._disabled_pixmap.isNull():
            animated.addPixmap(self._disabled_pixmap, QIcon.Mode.Disabled)
        self._set_icon(animated)


class HoverPixmap(_HoverAnimation):
    """Anime un pixmap affiché par un QLabel.

    ``watch`` peut être le libellé ou un parent (zone de dépôt) qui reçoit le
    survol ; ``name_provider`` permet de suivre un nom d'icône qui change.
    """

    def __init__(self, watch: QWidget, get_pixmap: Callable[[], QPixmap],
                 set_pixmap: Callable[[QPixmap], None],
                 name_provider: Callable[[], str]) -> None:
        self._get_pixmap = get_pixmap
        self._set_pixmap = set_pixmap
        self._name_provider = name_provider
        self._name = ""
        self._base_pixmap = QPixmap()
        super().__init__(watch)

    def _capture(self) -> bool:
        pixmap = self._get_pixmap()
        if pixmap.isNull():
            return False
        self._name = str(self._name_provider() or "")
        self._base_pixmap = QPixmap(pixmap)
        self._anim.setDuration(icons.hover_duration(self._name, self.DURATION_MS))
        self._active = True
        return True

    def _apply(self, progress: float) -> None:
        if not getattr(self, "_active", False) or not self._watch_alive():
            return
        if progress <= 0.001:
            self._set_pixmap(self._base_pixmap)
            return
        self._set_pixmap(icons.hovered_pixmap(self._base_pixmap, self._name, progress))


# Battement commun des boucles de démonstration : toutes les icônes animées de
# l'accueil s'animent au même instant, puis se reposent jusqu'au battement suivant.
_BEAT_EPOCH = time.monotonic()


def _ms_until_beat(interval_ms: int, minimum_ms: float = 0.0) -> int:
    """Millisecondes jusqu'au prochain battement commun, au moins ``minimum_ms``."""
    target = (time.monotonic() - _BEAT_EPOCH) * 1000.0 + max(0.0, minimum_ms)
    remainder = target % interval_ms
    delay = int(math.ceil((interval_ms - remainder) % interval_ms))
    return delay or int(interval_ms)


class DemoLoop(QObject):
    """Rejoue l'animation de survol sans survol, sur un battement commun.

    Sert aux aperçus de l'accueil, où l'utilisateur n'a pas à deviner qu'il faut
    survoler l'icône : une courte boucle part peu après l'apparition, puis se répète
    toutes les ``interval_ms``. Toutes les boucles partagent la même horloge : les
    icônes d'une page s'animent ensemble, au même rythme, sans décalage.

    « Réduire les animations » et un pack d'icônes fixe (Papicons, Solar, Vadivam) figent
    immédiatement le dessin ; ``reload`` redessine le pixmap de repos quand le thème change.
    """

    INTERVAL_MS = 2600
    FIRST_DELAY_MS = 500
    DURATION_MS = 320

    def __init__(self, watch: QWidget, get_pixmap: Callable[[], QPixmap],
                 set_pixmap: Callable[[QPixmap], None],
                 name_provider: Callable[[], str], *,
                 reload: Callable[[], None] | None = None,
                 interval_ms: int = INTERVAL_MS) -> None:
        super().__init__(watch)
        self._watch: QWidget | None = watch
        self._get_pixmap = get_pixmap
        self._set_pixmap = set_pixmap
        self._name_provider = name_provider
        self._reload = reload
        self._interval = max(800, int(interval_ms))
        self._anim = QVariantAnimation(self)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._anim.valueChanged.connect(self._on_frame)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.timeout.connect(self._on_beat)
        watch.installEventFilter(self)
        watch.destroyed.connect(self._on_watch_destroyed)
        self._manager = ThemeManager.instance()
        self._manager.changed.connect(self._on_environment_changed)
        self._manager.accessibility_changed.connect(self._on_environment_changed)

    def _watch_alive(self) -> bool:
        watch = getattr(self, "_watch", None)
        return watch is not None and isValid(watch)

    def _on_watch_destroyed(self, *_args: object) -> None:
        self._watch = None
        timer = getattr(self, "_timer", None)
        if timer is not None:
            timer.stop()
        anim = getattr(self, "_anim", None)
        if anim is not None:
            anim.stop()
        manager = getattr(self, "_manager", None) or ThemeManager.instance()
        for signal in (manager.changed, manager.accessibility_changed):
            with suppress(RuntimeError, TypeError):
                signal.disconnect(self._on_environment_changed)

    def is_animating(self) -> bool:
        """Vrai si la boucle tourne (battement armé ou animation en cours)."""
        return (self._timer.isActive()
                or self._anim.state() == QVariantAnimation.State.Running)

    def play(self) -> None:
        """Rejoue un passage complet, si l'icône peut bouger maintenant."""
        watch = getattr(self, "_watch", None)
        if watch is None or not isValid(watch):
            return
        if self._get_pixmap().isNull() or not icons.motion_enabled():
            return
        if not watch.isVisible():
            return
        self._anim.stop()
        self._anim.setDuration(icons.hover_duration(self._name_provider(), self.DURATION_MS))
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.start()

    def _on_beat(self) -> None:
        """Battement commun : l'icône s'anime, puis prend rendez-vous au suivant."""
        if not self._watch_alive():
            return
        next_beat = _ms_until_beat(self._interval)
        if next_beat < self._interval // 2:
            # Réveillé avant l'heure par le minuteur : on se recale sans jouer,
            # sinon l'icône partait deux fois d'affilée.
            self._timer.start(next_beat)
            return
        self.play()
        watch = self._watch
        if watch is not None and isValid(watch) and icons.motion_enabled() and watch.isVisible():
            self._timer.start(next_beat)

    def stop(self) -> None:
        """Arrête la boucle et repose le pixmap de repos."""
        timer = getattr(self, "_timer", None)
        if timer is not None:
            timer.stop()
        anim = getattr(self, "_anim", None)
        if anim is not None:
            anim.stop()
        if not self._watch_alive():
            return
        base = self._get_pixmap()
        if not base.isNull():
            self._set_pixmap(base)

    def eventFilter(self, watched: object, event: QEvent) -> bool:  # noqa: N802
        watch = getattr(self, "_watch", None)
        if watch is None or watched is not watch or not self._watch_alive():
            return False
        if event.type() == QEvent.Type.Show:
            self._sync()
        elif event.type() == QEvent.Type.Hide:
            self.stop()
        elif event.type() == QEvent.Type.Enter:
            self.play()
        return False

    def _sync(self) -> None:
        """Démarre ou arrête la boucle selon le jeu d'icônes et l'accessibilité."""
        watch = getattr(self, "_watch", None)
        if watch is None or not isValid(watch):
            return
        if icons.motion_enabled() and watch.isVisible():
            if not self._timer.isActive():
                # Première apparition : au prochain battement commun, après le temps
                # de pose qui laisse la page se dessiner.
                self._timer.start(_ms_until_beat(self._interval, self.FIRST_DELAY_MS))
        else:
            self.stop()

    def _on_frame(self, value: object) -> None:
        if not self._watch_alive():
            return
        base = self._get_pixmap()
        if base.isNull():
            return
        try:
            progress = max(0.0, min(1.0, float(value)))
        except (TypeError, ValueError):
            return
        if progress <= 0.001:
            self._set_pixmap(base)
            return
        # La place libre autour du pixmap dans le libellé sert de marge : l'épingle de
        # map-pin monte de 5 unités et sortait de sa case sans cela, rognée au bord.
        dpr = base.devicePixelRatio() or 1.0
        room = max(0.0, (self._watch.width() - base.width() / dpr) / 2.0)
        self._set_pixmap(icons.hovered_pixmap(base, self._name_provider(), progress,
                                              padding=room))

    def _on_environment_changed(self, *_args: object) -> None:
        """Thème ou accessibilité : le pixmap de repos est refait, puis la boucle repart."""
        if not self._watch_alive():
            self._on_watch_destroyed()
            return
        self.stop()
        if self._reload is not None:
            self._reload()
        self._sync()


class HoverTabIcons(QObject):
    """Anime l'icône de l'onglet survolé d'une QTabBar."""

    DURATION_MS = 260

    def __init__(self, bar: QTabBar) -> None:
        super().__init__(bar)
        self._bar: QTabBar | None = bar
        self._index = -1
        self._progress = 0.0
        self._base_icon = QIcon()
        self._base_pixmap = QPixmap()
        self._disabled_pixmap = QPixmap()
        self._name = ""
        self._last_pos = QPoint()
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(self.DURATION_MS)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._anim.valueChanged.connect(self._on_frame)
        self._anim.finished.connect(self._on_finished)
        bar.setMouseTracking(True)
        bar.installEventFilter(self)
        bar.destroyed.connect(self._on_bar_destroyed)
        self._manager = ThemeManager.instance()
        self._manager.changed.connect(self._restore)
        self._manager.accessibility_changed.connect(self._restore)

    def _bar_alive(self) -> bool:
        bar = getattr(self, "_bar", None)
        return bar is not None and isValid(bar)

    def _on_bar_destroyed(self, *_args: object) -> None:
        self._bar = None
        anim = getattr(self, "_anim", None)
        if anim is not None:
            anim.stop()
        manager = getattr(self, "_manager", None) or ThemeManager.instance()
        for signal in (manager.changed, manager.accessibility_changed):
            with suppress(RuntimeError, TypeError):
                signal.disconnect(self._restore)

    def eventFilter(self, watched: object, event: QEvent) -> bool:  # noqa: N802
        bar = getattr(self, "_bar", None)
        if bar is None or watched is not bar or not self._bar_alive():
            return False
        if event.type() == QEvent.Type.MouseMove:
            self._last_pos = event.position().toPoint()
            self._hover_at(bar.tabAt(self._last_pos))
        elif event.type() == QEvent.Type.Enter:
            # Position locale de l'événement : aucune position globale (Wayland, AZ-C15).
            position = getattr(event, "position", None)
            if callable(position):
                self._last_pos = position().toPoint()
            self._hover_at(bar.tabAt(self._last_pos))
        elif event.type() in (QEvent.Type.Leave, QEvent.Type.Hide):
            self._leave()
        return False

    def _hover_at(self, index: int) -> None:
        bar = getattr(self, "_bar", None)
        if bar is None or not isValid(bar):
            return
        if index == self._index:
            return
        self._restore()
        if index < 0 or not icons.motion_enabled():
            return
        icon = bar.tabIcon(index)
        if icon.isNull():
            return
        name = icons.icon_name(icon)
        if not name:
            return
        sizes = [size for size in icon.availableSizes() if size.isValid()]
        size = sizes[0] if sizes else bar.iconSize()
        if not size.isValid() or size.width() <= 0:
            size = QSize(18, 18)
        base = icon.pixmap(size, QIcon.Mode.Normal)
        if base.isNull():
            return
        self._index = index
        self._name = name
        self._base_icon = QIcon(icon)
        self._base_pixmap = base
        self._disabled_pixmap = icon.pixmap(size, QIcon.Mode.Disabled)
        self._progress = 0.0
        self._anim.stop()
        self._anim.setDuration(icons.hover_duration(name, self.DURATION_MS))
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.start()

    def _leave(self) -> None:
        if getattr(self, "_index", -1) < 0:
            return
        self._anim.stop()
        self._anim.setStartValue(self._progress)
        self._anim.setEndValue(0.0)
        self._anim.start()

    def _on_frame(self, value: object) -> None:
        if getattr(self, "_index", -1) < 0:
            return
        try:
            self._progress = max(0.0, min(1.0, float(value)))
        except (TypeError, ValueError):
            return
        bar = getattr(self, "_bar", None)
        if bar is None or not isValid(bar) or not 0 <= self._index < bar.count():
            self._restore()
            return
        if self._progress <= 0.001:
            bar.setTabIcon(self._index, self._base_icon)
            return
        animated = QIcon()
        animated.addPixmap(
            icons.hovered_pixmap(self._base_pixmap, self._name, self._progress),
            QIcon.Mode.Normal)
        if not self._disabled_pixmap.isNull():
            animated.addPixmap(self._disabled_pixmap, QIcon.Mode.Disabled)
        bar.setTabIcon(self._index, animated)

    def _on_finished(self) -> None:
        if getattr(self, "_progress", 0.0) <= 0.001:
            self._restore()

    def _restore(self, *_args: object) -> None:
        if not self._bar_alive():
            self._on_bar_destroyed()
        bar = getattr(self, "_bar", None)
        index = getattr(self, "_index", -1)
        base = getattr(self, "_base_icon", QIcon())
        if bar is not None and isValid(bar) and index >= 0 and index < bar.count() and not base.isNull():
            bar.setTabIcon(index, base)
        anim = getattr(self, "_anim", None)
        if anim is not None:
            anim.stop()
        self._index = -1
        self._progress = 0.0
        self._base_icon = QIcon()
        self._base_pixmap = QPixmap()
        self._disabled_pixmap = QPixmap()
