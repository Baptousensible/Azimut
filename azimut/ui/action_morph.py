"""Transitions animées du bouton de lancement et de son bouton Annuler.

Quand un compte à rebours démarre, les deux boutons sont peints comme une seule
capsule : l'icône et le libellé de lancement fusionnent au centre, l'icône
devient le cercle du minuteur et la zone « Annuler » rouge apparaît par la
droite, avec la même capsule élastique que les onglets d'Azimut. Au départ du
traitement, la capsule se sépare en deux boutons. Si un bouton intermédiaire
(Pause) est inscrit, il éclôt entre « Conversion en cours… » et « Annuler »
pendant cette séparation. Une annulation en cours de traitement rejoue la fusion
en sens inverse, avec un cercle d'activité.
"""
from __future__ import annotations

import math
from typing import TYPE_CHECKING, Callable

from PySide6.QtCore import (
    QElapsedTimer, QEvent, QPoint, QPointF, QRectF, QSizeF, Qt, QTimer, QVariantAnimation,
)
from PySide6.QtGui import QBrush, QColor, QFont, QFontMetricsF, QLinearGradient, QPainter, QPen
from PySide6.QtWidgets import QGraphicsOpacityEffect, QPushButton, QWidget

from azimut.ui import icons
from azimut.ui import neumorphism as neu
from azimut.ui.capsule import lerp_rect
from azimut.ui.motion import clamp01, ease, ease_back, ease_io, lerp, mix, rounded_path
from azimut.ui.theme import (
    FILLED_BUTTON_KINDS, ThemeManager, action_color, connect_theme, ink_on, repolish, scaled, token,
)

from azimut.ui.flow_layout import FlowLayout

if TYPE_CHECKING:
    from azimut.ui.controls import CountdownButton


class ActionMorphOverlay(QWidget):
    """Superposition qui anime la fusion et la séparation de Démarrer et Annuler."""

    DURATION_INTRO = 620
    DURATION_UNMERGE = 340
    DURATION_SPLIT = 500
    DURATION_CANCEL_MERGE = 470
    DURATION_CANCEL_EXIT = 420
    DURATION_FADE = 240
    CANCEL_MIN_MS = 720
    FRAME_MS = 33
    RADIUS = 6.0
    RUN_TEXT_IN_START = 0.26        # début de l'apparition du libellé pendant la séparation
    RUN_TEXT_IN_END = 0.96
    RUN_FADE_CONTENT_END = 0.35     # fin de l'effacement du contenu pendant la disparition
    CANCEL_GROW_END = 0.46          # largeur d'annulation atteinte avant l'apparition de son libellé
    CANCEL_FADE_END = 0.42          # fin de l'effacement du contenu pendant la sortie d'annulation

    def __init__(self, run_button: CountdownButton, cancel_button: QPushButton,
                 parent: QWidget, *, action_layout: FlowLayout | None = None) -> None:
        super().__init__(parent)
        self._primary_run = run_button
        self._run = run_button
        self._cancel = cancel_button
        self._action_layout = action_layout
        if action_layout is not None:
            action_layout.set_reserved(cancel_button, True)
            action_layout.set_reveal_progress(cancel_button, 0.0)
        self._pause: QPushButton | None = None
        self._pause_active = False
        self._state = "idle"
        self._progress = 0.0
        self._done_cb: Callable[[], None] | None = None
        self._running_text = ""
        self._run_width_base = 0
        self._run_width_target = 0
        self._run_cancel_width = 0
        self._run_width_applied: int | None = None
        self._run_idle_accessibility = (run_button.accessibleName(),
                                        run_button.accessibleDescription())
        self._timer_fraction = 1.0
        self._timer_seconds = 10
        self._cancel_done = False
        self._unmerge_start = 1.0
        self._cancel_active_style: bool | None = None
        self._hidden: dict[QPushButton, bool] = {}
        self._external_work = False
        self._cancel_from_external = False
        self._cancel_displaced = False
        self._cancel_home: QWidget | None = None
        self._push_progress = 0.0
        self._clock = QElapsedTimer()
        self._cancel_clock = QElapsedTimer()
        self._anim = QVariantAnimation(self)
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.valueChanged.connect(self._on_anim)
        self._anim.finished.connect(self._on_anim_finished)
        self._tick = QTimer(self)
        self._tick.setInterval(self.FRAME_MS)
        self._tick.timeout.connect(self._on_tick)
        self._delay = QTimer(self)
        self._delay.setSingleShot(True)
        self._delay.timeout.connect(self._on_delay)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.hide()
        self._watched: set[QWidget] = {parent, run_button, cancel_button}
        for watched in self._watched:
            watched.installEventFilter(self)
        connect_theme(self, self._on_theme)
        connect_theme(self, self._on_theme, "accessibility_changed")

    # ── API ────────────────────────────────────────────────────────────────
    def state(self) -> str:
        return self._state

    def set_running_text(self, text: str) -> None:
        self._running_text = str(text)
        if self._state != "idle":
            self._refresh_running_width()
        if self.isVisible():
            self.update()

    def set_pause_button(self, button: QPushButton | None) -> None:
        """Inscrit le bouton Pause révélé entre le traitement et Annuler."""
        if self._pause is button:
            return
        if self._pause is not None:
            self._watched.discard(self._pause)
            self._pause.removeEventFilter(self)
        self._pause = button
        if button is not None:
            self._watched.add(button)
            button.installEventFilter(self)

    def on_countdown_started(self, button: QPushButton | None = None) -> None:
        """Arme la capsule de décompte pour Démarrer ou une action secondaire."""
        source = self._primary_run if button is None else button
        if self._state != "idle":
            self._reset_to_idle()
        self._finish_external_work()
        if source is not self._primary_run:
            if source not in self._watched:
                self._watched.add(source)
                source.installEventFilter(self)
            if self._action_layout is not None:
                if not self._cancel_displaced:
                    self._cancel_home = self._action_layout.previous_widget(self._cancel)
                self._cancel_displaced = True
                self._action_layout.move_after(self._cancel, source)
        self._run = source
        if self._action_layout is not None:
            self._action_layout.relayout()
        if not self._buttons_aligned():
            self.stop()
            return
        self._pause_active = False
        self._stop_anim()
        self._delay.stop()
        self._state = "countdown"
        self._progress = 0.0
        self._cancel_done = False
        self._cancel_from_external = False
        self._run_cancel_width = 0
        self._apply_run_width()
        self._timer_fraction = self._run.countdown_fraction()
        self._timer_seconds = self._run.countdown_seconds()
        self._set_hidden(self._run, True)
        self._set_hidden(self._cancel, True)
        # Annuler reste réellement masqué (focus et accessibilité compris) : la
        # capsule le peint, et sa place réservée dans le flux pousse les actions
        # suivantes de la même ligne au rythme de son ouverture.
        self._set_push_progress(0.0)
        self._set_intercept(True, pointing=True)
        self._clock.restart()
        self._sync_geometry()
        self.show()
        self.raise_()
        self.update()
        self._start_tick()
        self._animate(self.DURATION_INTRO)

    def on_external_work_started(self) -> None:
        """Affiche Annuler pour un traitement lancé sans la capsule Démarrer."""
        if self._state in ("fade", "unmerge", "cancel_merge", "cancelling", "cancel_exit"):
            # Un nouveau travail peut démarrer pendant que la fin du précédent
            # s'affiche encore (fondu ou capsule d'annulation) : on repart du repos.
            self._reset_to_idle()
        if self._state != "idle" or self._external_work:
            return
        self._external_work = True
        self._style_cancel(True)
        self._set_push_progress(1.0)
        self._set_hidden(self._cancel, False)
        self._cancel.clearMask()
        self._cancel.show()

    def on_countdown_cancelled(self, button: QPushButton | None = None) -> None:
        """Referme la capsule de décompte ; ``button`` vérifie la source si fourni."""
        if self._state != "countdown":
            return
        if button is not None and button is not self._run:
            return
        start = clamp01(self._progress)
        self._stop_anim()
        self._delay.stop()
        self._stop_tick()
        if start < 0.02:
            self._reset_to_idle()
            return
        self._unmerge_start = start
        self._state = "unmerge"
        self._progress = 0.0
        self._set_intercept(True, pointing=False)
        self._sync_geometry()
        self.update()
        self._animate(self.DURATION_UNMERGE, self._reset_to_idle)

    def on_run_aborted(self, button: QPushButton | None = None) -> None:
        """Décompte fini sans travail : referme la capsule vers le bouton source."""
        if self._state == "countdown" and (button is None or button is self._run):
            self.on_countdown_cancelled()

    def on_worker_started(self) -> None:
        if self._state != "countdown":
            return
        if self._run.is_counting_down():
            self._run.cancel_countdown()   # un autre traitement a pris la main pendant le décompte
            return
        if self._run is not self._primary_run:
            # Décompte d'une action secondaire : le traitement s'ouvre comme un travail
            # hors capsule, Annuler reste à droite du bouton qui l'a lancé.
            self._open_external_work_from_countdown()
            return
        self._stop_anim()
        self._delay.stop()
        self._stop_tick()
        # Le cercle garde le dernier état affiché par le décompte pendant la séparation.
        self._state = "split"
        self._progress = 0.0
        self._cancel_from_external = False
        self._run_cancel_width = 0
        self._run_width_base, self._run_width_target = self._measure_running_width()
        self._apply_run_width()
        self._set_running_accessibility(True)
        self._style_cancel(True)
        self._pause_active = bool(self._pause is not None and not self._pause.isHidden())
        self._set_hidden(self._run, True)
        self._set_hidden(self._cancel, True)
        if self._pause_active and self._pause is not None:
            self._set_hidden(self._pause, True)
        self._sync_geometry()
        self._set_intercept(True, pointing=False)
        self._clock.restart()
        self.raise_()
        self.update()
        self._animate(self.DURATION_SPLIT, self._finish_split)

    def _open_external_work_from_countdown(self) -> None:
        """Passe du décompte d'une action secondaire au travail externe, sans déplacer Annuler."""
        self._stop_anim()
        self._delay.stop()
        self._stop_tick()
        self._state = "idle"
        self._progress = 0.0
        self._cancel_done = False
        self._external_work = True
        self._style_cancel(True)
        self._set_push_progress(1.0)
        self._set_hidden(self._run, False)
        self._set_hidden(self._cancel, False)
        self._cancel.clearMask()
        self._cancel.show()
        self._set_intercept(False)
        self.hide()

    def on_cancel_requested(self) -> None:
        if self._state == "running":
            self._cancel_from_external = False
            self._begin_cancel_merge()
        elif self._state == "idle" and self._external_work:
            # Traitement lancé hors décompte (par exemple « Appliquer les modifications »
            # dans Dedup) : Annuler rejoue la même capsule que pendant un traitement.
            self._cancel_from_external = True
            self._run_width_base, _ = self._measure_running_width()
            self._begin_cancel_merge()
        elif self._state == "split":
            self._anim.stop()
            self._done_cb = None
            self._finish_split()
            self.on_cancel_requested()

    def _begin_cancel_merge(self) -> None:
        self._measure_cancel_width()
        self._stop_anim()
        self._delay.stop()
        self._stop_tick()
        self._style_cancel(True)
        self._set_hidden(self._run, True)
        self._set_hidden(self._cancel, True)
        if self._pause is not None and self._pause_active:
            self._set_hidden(self._pause, True)
        self._state = "cancel_merge"
        self._progress = 0.0
        self._cancel_done = False
        self._cancel_clock.restart()
        self._clock.restart()
        self._set_intercept(True, pointing=False)
        self._apply_run_width(force=True)
        self._sync_geometry()
        self.show()
        self.raise_()
        self.update()
        self._start_tick()
        self._animate(self.DURATION_CANCEL_MERGE, self._finish_cancel_merge)

    def on_worker_finished(self, outcome: str | None) -> None:
        del outcome
        if self._state == "idle":
            self._finish_external_work()
            return
        if self._state == "split":
            self._anim.stop()
            self._done_cb = None
            self._finish_split()
        if self._state == "running":
            self._start_fade()
        elif self._state in ("cancel_merge", "cancelling"):
            self._cancel_done = True
            if self._state == "cancelling":
                self._schedule_cancel_exit()

    def stop(self) -> None:
        """Arrête tout et rend les boutons réels (fermeture de fenêtre)."""
        self._stop_anim()
        self._stop_tick()
        self._delay.stop()
        self._external_work = False
        self._cancel_from_external = False
        self._state = "idle"
        self._progress = 0.0
        self._cancel_done = False
        self._pause_active = False
        self._run_cancel_width = 0
        self._apply_run_width()
        self._set_running_accessibility(False)
        self._set_hidden(self._run, False)
        if self._pause is not None:
            self._set_hidden(self._pause, False)
        self._style_cancel(False)
        self._set_push_progress(0.0)
        self._hide_cancel_widget()
        self._restore_primary_run()
        self._set_intercept(False)
        self.hide()

    def _finish_external_work(self) -> None:
        if not self._external_work:
            return
        self._external_work = False
        if self._state != "idle":
            return
        self._style_cancel(False)
        self._hide_cancel_widget()
        self._set_push_progress(0.0)
        self._restore_primary_run()

    def _restore_primary_run(self) -> None:
        """Rend la main au bouton Démarrer et remet Annuler à sa place habituelle."""
        if self._run is not self._primary_run:
            self._set_hidden(self._run, False)
            self._run = self._primary_run
        if self._action_layout is not None and self._cancel_displaced:
            self._action_layout.move_after(self._cancel, self._cancel_home)
            self._cancel_displaced = False

    # ── Minuterie et états ─────────────────────────────────────────────────
    def _finish_split(self) -> None:
        self._state = "running"
        self._progress = 1.0
        self._apply_run_width()
        self._set_push_progress(1.0)
        self._cancel.show()
        self._set_hidden(self._cancel, False)
        if self._pause is not None and self._pause_active:
            self._set_hidden(self._pause, False)
        self._set_hidden(self._run, True)
        self._set_intercept(False)
        self._clock.restart()
        self._sync_geometry()
        self.update()
        if ThemeManager.instance().reduce_motion():
            self._stop_tick()
        else:
            self._start_tick()

    def _start_fade(self) -> None:
        self._stop_tick()
        self._state = "fade"
        self._progress = 0.0
        self._apply_run_width()
        self._set_hidden(self._run, True)
        self._set_cancel_opacity(1.0)
        self._set_intercept(False)
        self._sync_geometry()
        self.update()
        self._animate(self.DURATION_FADE, self._reset_to_idle)

    def _finish_cancel_merge(self) -> None:
        if self._state != "cancel_merge":
            return
        self._state = "cancelling"
        self._progress = 1.0
        self._apply_run_width()
        self.update()
        if self._cancel_done:
            self._schedule_cancel_exit()

    def _schedule_cancel_exit(self) -> None:
        if self._state != "cancelling":
            return
        if ThemeManager.instance().reduce_motion():
            self._start_cancel_exit()
            return
        remaining = self.CANCEL_MIN_MS - int(self._cancel_clock.elapsed())
        if remaining > 0:
            self._delay.start(int(remaining))
        else:
            self._start_cancel_exit()

    def _on_delay(self) -> None:
        if self._state == "cancelling":
            self._start_cancel_exit()

    def _start_cancel_exit(self) -> None:
        if self._state != "cancelling":
            return
        self._delay.stop()
        self._stop_tick()
        self._state = "cancel_exit"
        self._progress = 0.0
        self.update()
        self._animate(self.DURATION_CANCEL_EXIT, self._reset_to_idle)

    def _reset_to_idle(self) -> None:
        self._stop_anim()
        self._stop_tick()
        self._delay.stop()
        self._state = "idle"
        self._progress = 0.0
        self._cancel_done = False
        self._pause_active = False
        self._external_work = False
        self._cancel_from_external = False
        self._run_cancel_width = 0
        self._apply_run_width()
        self._set_running_accessibility(False)
        self._set_hidden(self._run, False)
        if self._pause is not None:
            self._set_hidden(self._pause, False)
        self._style_cancel(False)
        self._set_push_progress(0.0)
        self._hide_cancel_widget()
        self._restore_primary_run()
        self._set_intercept(False)
        self.hide()

    # ── Largeur du bouton pendant le traitement ────────────────────────────
    def _running_metrics(self, height: float) -> tuple[float, float, float]:
        """Icône, espace icône-texte et marge de chaque côté du groupe peint."""
        height = float(height or self._run.sizeHint().height() or 34)
        return (float(self._run.iconSize().width()), max(4.0, height * 0.17),
                max(8.0, height * 0.22))

    def _measure_running_width(self) -> tuple[int, int]:
        """Largeur de repos du bouton et largeur nécessaire pour afficher tout le libellé."""
        base = self._run.idle_width()
        icon, gap, pad = self._running_metrics(self._run.height())
        text = self._running_text or self._run.text()
        advance = QFontMetricsF(self._font()).horizontalAdvance(text)
        needed = int(math.ceil(2.0 * pad + icon + gap + advance)) + 2
        return base, max(base, needed)

    def _cancelling_text(self) -> str:
        """Libellé peint pendant l'annulation, ajusté au thème et à la langue."""
        return self.tr("Annulation demandée…")

    def _cancel_group_metrics(self, height: float) -> tuple[float, float, float]:
        """Spinner, espace et avance du libellé du groupe d'annulation fusionné."""
        height = float(height or self._run.sizeHint().height() or 34)
        advance = QFontMetricsF(self._font()).horizontalAdvance(self._cancelling_text())
        spinner = min(height * 0.62, self._run.height() * 0.66)
        gap = max(4.0, height * 0.18)
        return spinner, gap, advance

    def _cancel_group_width(self, height: float) -> int:
        """Largeur nécessaire au groupe spinner + libellé d'annulation, marges comprises."""
        spinner, gap, advance = self._cancel_group_metrics(height)
        _, _, pad = self._running_metrics(height)
        return int(math.ceil(2.0 * pad + spinner + gap + advance)) + 2

    def _measure_cancel_width(self) -> None:
        """Élargit la capsule si la place réservée ne suffit pas au libellé d'annulation."""
        _run, _cancel, combined = self._local_rects()
        overhead = max(0.0, combined.width() - self._run.width())
        needed = self._cancel_group_width(self._run.height()) - int(round(overhead))
        floor = self._run_width_base if self._cancel_from_external else self._run_width_target
        self._run_cancel_width = max(floor, needed)

    def _refresh_running_width(self) -> None:
        if self._state == "idle":
            return
        self._run_width_base, self._run_width_target = self._measure_running_width()
        if self._state in ("cancel_merge", "cancelling", "cancel_exit"):
            self._measure_cancel_width()
        else:
            self._run_cancel_width = 0
        self._apply_run_width(force=True)

    def _width_for_state(self) -> int | None:
        base, target = self._run_width_base, self._run_width_target
        start = base if self._cancel_from_external else target
        cancel_target = max(start, self._run_cancel_width)
        state = self._state
        if state == "split":
            # La largeur cible est atteinte avant que le libellé ne commence à apparaître.
            t = ease_io(clamp01(self._progress / self.RUN_TEXT_IN_START))
            width = int(round(lerp(base, target, t)))
        elif state == "running":
            width = target
        elif state == "cancel_merge":
            # La largeur d'annulation est atteinte avant l'apparition du groupe peint.
            t = ease_io(clamp01(self._progress / self.CANCEL_GROW_END))
            width = int(round(lerp(start, cancel_target, t)))
        elif state == "cancelling":
            width = cancel_target
        elif state == "fade":
            # Le contenu s'efface d'abord ; la largeur ne se replie qu'ensuite.
            t = ease_io(clamp01((self._progress - self.RUN_FADE_CONTENT_END)
                                / (1.0 - self.RUN_FADE_CONTENT_END)))
            width = int(round(lerp(target, base, t)))
        elif state == "cancel_exit":
            # Le contenu d'annulation s'efface avant que la capsule ne se replie.
            t = ease_io(clamp01((self._progress - self.CANCEL_FADE_END)
                                / (1.0 - self.CANCEL_FADE_END)))
            width = int(round(lerp(cancel_target, base, t)))
        else:
            return None
        return width if width > base else None

    def _apply_run_width(self, *, force: bool = False) -> None:
        """Élargit le bouton (et pousse les actions qui suivent) pour le libellé de traitement."""
        width = self._width_for_state()
        if not force and width == self._run_width_applied:
            return
        self._run_width_applied = width
        self._run.set_fit_width(width)
        if self._action_layout is not None:
            self._action_layout.relayout()
        self._sync_geometry()

    # ── Animation ──────────────────────────────────────────────────────────
    def _animate(self, duration: int, done: Callable[[], None] | None = None) -> None:
        self._anim.stop()
        self._done_cb = done
        self._progress = 0.0
        if ThemeManager.instance().reduce_motion():
            self._progress = 1.0
            self._on_anim(1.0)
            callback, self._done_cb = self._done_cb, None
            if callback is not None:
                callback()
            return
        self._anim.setDuration(max(1, int(duration)))
        self._anim.start()

    def _on_anim(self, value: object) -> None:
        self._progress = float(value)
        self._sync_push()
        self._apply_run_width()
        self.update()

    def _on_anim_finished(self) -> None:
        callback, self._done_cb = self._done_cb, None
        if callback is not None:
            callback()

    def _stop_anim(self) -> None:
        self._done_cb = None
        self._anim.stop()

    def _start_tick(self) -> None:
        reduced = ThemeManager.instance().reduce_motion()
        self._tick.setInterval(220 if reduced else self.FRAME_MS)
        if not self._tick.isActive():
            self._clock.restart()
            self._tick.start()

    def _stop_tick(self) -> None:
        self._tick.stop()

    def _on_tick(self) -> None:
        if self._state == "countdown":
            if self._run.is_counting_down():
                self._timer_fraction = self._run.countdown_fraction()
                self._timer_seconds = self._run.countdown_seconds()
            self.update()
        elif self._state in ("running", "cancelling", "cancel_merge"):
            self.update()
        else:
            self._tick.stop()

    def _on_theme(self, *_args: object) -> None:
        if self._state != "idle":
            # La police et le zoom peuvent changer la largeur nécessaire au libellé.
            self._refresh_running_width()
            QTimer.singleShot(0, self._refresh_running_width)
        if self.isVisible():
            self._sync_geometry()
            self.update()

    # ── Poussée des actions qui suivent Annuler ────────────────────────────
    def _hide_cancel_widget(self) -> None:
        if isinstance(self._cancel.graphicsEffect(), QGraphicsOpacityEffect):
            self._cancel.setGraphicsEffect(None)
        self._hidden.pop(self._cancel, None)
        self._cancel.clearMask()
        self._cancel.hide()

    def _countdown_reveal(self, progress: float) -> float:
        reveal_t = clamp01((progress - 0.36) / 0.58)
        return min(1.0, ease_back(reveal_t))

    def _sync_push(self) -> None:
        state = self._state
        if state == "countdown":
            self._set_push_progress(self._countdown_reveal(self._progress))
        elif state == "unmerge":
            q = self._unmerge_start * (1.0 - ease_io(clamp01(self._progress)))
            self._set_push_progress(self._countdown_reveal(q))
        elif state in ("split", "running", "cancel_merge"):
            self._set_push_progress(1.0)
        elif state == "fade":
            t = ease(clamp01(self._progress))
            self._set_push_progress(1.0 - t)
            self._set_cancel_opacity(1.0 - t)
        elif state == "cancel_exit":
            self._set_push_progress(1.0 - ease_io(clamp01(self._progress)))

    def _set_push_progress(self, value: float) -> None:
        target = max(0.0, min(1.0, float(value)))
        if abs(target - self._push_progress) < 0.0001:
            return
        self._push_progress = target
        if self._action_layout is not None:
            self._action_layout.set_reveal_progress(self._cancel, target)

    def _set_cancel_opacity(self, opacity: float) -> None:
        effect = self._cancel.graphicsEffect()
        if not isinstance(effect, QGraphicsOpacityEffect):
            effect = QGraphicsOpacityEffect(self._cancel)
            effect.setOpacity(1.0)
            self._cancel.setGraphicsEffect(effect)
        effect.setOpacity(clamp01(opacity))

    # ── Géométrie et visibilité ────────────────────────────────────────────
    def _set_hidden(self, button: QPushButton, hidden: bool) -> None:
        if self._hidden.get(button) == hidden:
            return
        self._hidden[button] = hidden
        if hidden:
            if button.graphicsEffect() is None:
                effect = QGraphicsOpacityEffect(button)
                effect.setOpacity(0.0)
                button.setGraphicsEffect(effect)
        else:
            if isinstance(button.graphicsEffect(), QGraphicsOpacityEffect):
                button.setGraphicsEffect(None)

    def _set_running_accessibility(self, running: bool) -> None:
        button = self._primary_run
        if running:
            label = self._running_text or button.text()
            button.setAccessibleName(label)
            button.setAccessibleDescription(label)
        else:
            name, description = self._run_idle_accessibility
            button.setAccessibleName(name)
            button.setAccessibleDescription(description)

    def _style_cancel(self, active: bool) -> None:
        if self._cancel_active_style == active:
            return
        self._cancel_active_style = active
        self._cancel.setProperty("kind", "danger" if active else "secondary")
        repolish(self._cancel)
        size = getattr(type(self._cancel), "ICON_SIZE", 18)
        tint = ink_on(token("danger")) if active else token("text")
        self._cancel.setIcon(icons.icon("cross", tint, scaled(size)))

    def _set_intercept(self, intercept: bool, *, pointing: bool = False) -> None:
        if intercept:
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, False)
            self.setCursor(Qt.CursorShape.PointingHandCursor if pointing
                           else Qt.CursorShape.ArrowCursor)
        else:
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            self.unsetCursor()

    def _sync_geometry(self) -> None:
        parent = self.parentWidget()
        if parent is None or self._state == "idle":
            return
        run = QRectF(self._run.mapTo(parent, QPoint(0, 0)), QSizeF(self._run.size()))
        cancel = QRectF(self._cancel.mapTo(parent, QPoint(0, 0)), QSizeF(self._cancel.size()))
        if run.width() <= 1 or cancel.width() <= 1:
            return
        if self._state in ("running", "fade"):
            target = run
        else:
            union = run.united(cancel)
            pad = min(scaled(10), max(0.0, parent.width() - union.right()))
            target = QRectF(union.x(), union.y(), union.width() + pad, union.height())
        self.setGeometry(target.toAlignedRect())

    def _is_rtl(self) -> bool:
        parent = self.parentWidget()
        return (parent is not None
                and parent.layoutDirection() == Qt.LayoutDirection.RightToLeft)

    def _buttons_aligned(self) -> bool:
        parent = self.parentWidget()
        if parent is None:
            return False
        run = QRectF(self._run.mapTo(parent, QPoint(0, 0)), QSizeF(self._run.size()))
        cancel = QRectF(self._cancel.mapTo(parent, QPoint(0, 0)),
                        QSizeF(self._cancel.size()))
        rtl = self._is_rtl()
        if rtl:
            separated = cancel.left() < run.left() and cancel.right() <= run.left()
        else:
            separated = cancel.left() > run.left() and cancel.left() >= run.right()
        if not (separated
                and abs(run.center().y() - cancel.center().y()) <= max(8.0, cancel.height() * 0.35)):
            return False
        if self._pause is not None and not self._pause.isHidden():
            pause = QRectF(self._pause.mapTo(parent, QPoint(0, 0)), QSizeF(self._pause.size()))
            if rtl:
                ordered = pause.right() <= run.left() and cancel.right() <= pause.left()
            else:
                ordered = run.right() <= pause.left() and pause.right() <= cancel.left()
            if not ordered:
                return False
            if abs(cancel.center().y() - pause.center().y()) > max(8.0, cancel.height() * 0.35):
                return False
        return True

    def _local_rect(self, button: QPushButton) -> QRectF:
        parent = self.parentWidget()
        if parent is None:
            return QRectF()
        point = button.mapTo(parent, QPoint(0, 0))
        return QRectF(point.x() - self.x(), point.y() - self.y(), button.width(), button.height())

    def _local_rects(self) -> tuple[QRectF, QRectF, QRectF]:
        run = self._local_rect(self._run)
        cancel = self._local_rect(self._cancel)
        left = min(run.left(), cancel.left())
        right = max(run.right(), cancel.right())
        combined = QRectF(left, run.top(), max(run.width(), right - left), run.height())
        return run, cancel, combined

    def _local_pause_rect(self) -> QRectF:
        if self._pause is None or self._pause.isHidden():
            return QRectF()
        return self._local_rect(self._pause)

    def eventFilter(self, watched: object, event: QEvent) -> bool:  # noqa: N802 - API Qt
        if (self._state != "idle"
                and watched in self._watched
                and event.type() in (QEvent.Type.Move, QEvent.Type.Resize,
                                     QEvent.Type.Show, QEvent.Type.Hide, QEvent.Type.LayoutRequest)):
            self._sync_geometry()
            self.update()
        return super().eventFilter(watched, event)

    def mousePressEvent(self, event) -> None:  # noqa: N802 - API Qt
        if event.button() == Qt.MouseButton.LeftButton:
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - API Qt
        if event.button() == Qt.MouseButton.LeftButton:
            event.accept()
            if self._state == "countdown" and self.rect().contains(event.position().toPoint()):
                self._run.cancel_countdown()
            return
        super().mouseReleaseEvent(event)

    # ── Peinture ───────────────────────────────────────────────────────────
    def paintEvent(self, event) -> None:  # noqa: N802 - API Qt
        del event
        if self._state == "idle":
            return
        run, cancel, combined = self._local_rects()
        if run.width() < 2 or cancel.width() < 2 or combined.width() < 2:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        now = self._clock.elapsed() / 1000.0 if self._clock.isValid() else 0.0
        if self._state == "countdown":
            self._paint_countdown(painter, run, cancel, combined)
        elif self._state == "unmerge":
            self._paint_unmerge(painter, run, cancel, combined, now)
        elif self._state == "split":
            self._paint_split(painter, run, cancel, combined, now)
        elif self._state == "running":
            self._paint_running(painter, run, 1.0, now)
        elif self._state == "fade":
            progress = clamp01(self._progress)
            content = 1.0 - ease(clamp01(progress / self.RUN_FADE_CONTENT_END))
            self._paint_running(painter, run, 1.0 - progress, now, content=content)
        elif self._state == "cancel_merge":
            self._paint_cancel_merge(painter, run, cancel, combined, now)
        elif self._state == "cancelling":
            self._paint_cancelling(painter, combined, now)
        elif self._state == "cancel_exit":
            self._paint_cancel_exit(painter, run, cancel, combined, now)
        painter.end()

    # ── Compositions ───────────────────────────────────────────────────────
    def _paint_countdown(self, painter: QPainter, run: QRectF, cancel: QRectF,
                         combined: QRectF, progress: float | None = None) -> None:
        p = clamp01(self._progress if progress is None else progress)
        fuse = ease_io(clamp01(p / 0.42))
        ring_t = clamp01((p - 0.36) / 0.32)
        reveal = self._countdown_reveal(p)
        width = max(run.width(), lerp(run.width(), combined.width(), reveal))
        rtl = self._is_rtl()
        left = run.right() - width if rtl else run.left()
        cap = QRectF(left, run.top(), width, run.height())
        brush = self._merged_brush(cap, rtl=rtl)
        self._fill_capsule(painter, cap, brush, gloss=clamp01(p / 0.25))
        painter.save()
        painter.setClipPath(rounded_path(cap, self.RADIUS), Qt.ClipOperation.IntersectClip)
        self._paint_cancel_zone(painter, cap, cancel, p)
        ink = QColor(ink_on(self._source_color()))
        font = self._font()
        init_icon, _init_text, init_cx, _tw = self._start_layout(run)
        icon_x = lerp(init_icon, run.center().x(), fuse)
        icon_size = float(self._run.iconSize().width())
        play_alpha = 1.0 - ease(ring_t)
        if play_alpha > 0.004:
            self._draw_icon(painter, self._run_icon_name(), icon_x, run.center().y(), icon_size,
                            ink, play_alpha)
        ring_alpha = ease(ring_t)
        if ring_alpha > 0.004:
            ring_size = min(run.height() * 0.72, icon_size * 1.35)
            grow = lerp(0.70, 1.0, ease_back(ring_t))
            self._draw_timer(painter, icon_x, run.center().y(), ring_size,
                             self._timer_fraction, self._timer_seconds, ink,
                             ring_alpha, grow)
        text_alpha = 1.0 - ease(clamp01((p - 0.04) / 0.24))
        if text_alpha > 0.004:
            text_cx = lerp(init_cx, run.center().x(), ease_io(clamp01(p / 0.38)))
            self._draw_text_centered(painter, self._run.text(), text_cx,
                                     run.center().y(), font, ink, text_alpha)
        painter.restore()

    def _paint_cancel_zone(self, painter: QPainter, cap: QRectF, cancel: QRectF,
                           p: float) -> None:
        alpha = ease(clamp01((p - 0.42) / 0.48))
        if alpha <= 0.004:
            return
        icon_x, text_x, _tw = self._cancel_layout(cancel)
        rtl = self._is_rtl()
        center_x = (cap.left() + cancel.width() / 2.0 if rtl
                    else cap.right() - cancel.width() / 2.0)
        slide = (1.0 - ease(clamp01((p - 0.40) / 0.52))) * self._px(8)
        slide = -slide if rtl else slide
        delta = center_x - cancel.center().x() + slide
        ink = QColor(ink_on(token("danger")))
        font = self._font()
        icon_size = float(self._cancel.iconSize().width())
        self._draw_icon(painter, "cross", icon_x + delta, cap.center().y(),
                        icon_size, ink, alpha)
        self._draw_text_left(painter, self._cancel.text(), text_x + delta,
                             cap.center().y(), font, ink, alpha)

    def _paint_unmerge(self, painter: QPainter, run: QRectF, cancel: QRectF,
                       combined: QRectF, _now: float) -> None:
        q = self._unmerge_start * (1.0 - ease_io(clamp01(self._progress)))
        self._paint_countdown(painter, run, cancel, combined, q)

    def _paint_split(self, painter: QPainter, run: QRectF, cancel: QRectF,
                     combined: QRectF, now: float) -> None:
        p = clamp01(self._progress)
        k = ease_io(p)
        rtl = self._is_rtl()
        width = lerp(combined.width(), run.width(), k)
        cap = QRectF(run.right() - width if rtl else run.left(), run.top(),
                     width, run.height())
        brush = self._split_brush(combined, k, rtl=rtl)
        self._fill_capsule(painter, cap, brush, gloss=1.0)
        # La capsule rouge se détache, se centre et rejoint la taille réelle d'Annuler.
        red_start = QRectF(cancel.left(), combined.top(), cancel.width(), combined.height())
        red = lerp_rect(red_start, cancel, k)
        red_alpha = ease(clamp01(p / 0.42))
        if red_alpha > 0.004:
            self._fill_capsule(painter, red, QColor(token("danger")), gloss=0.0, alpha=red_alpha)
        painter.save()
        painter.setClipPath(rounded_path(red, self.RADIUS), Qt.ClipOperation.IntersectClip)
        icon_x, text_x, _tw = self._cancel_layout(cancel)
        delta_x = red.center().x() - cancel.center().x()
        ink = QColor(ink_on(token("danger")))
        font = self._font()
        icon_size = float(self._cancel.iconSize().width())
        self._draw_icon(painter, "cross", icon_x + delta_x, red.center().y(), icon_size, ink, 1.0)
        self._draw_text_left(painter, self._cancel.text(), text_x + delta_x,
                             red.center().y(), font, ink, 1.0)
        painter.restore()
        # Le bouton Pause éclôt entre les deux, avec la même capsule élastique.
        self._paint_split_pause(painter, combined, p)
        # Côté lancement : le cercle redevient l'icône du bouton et le texte se déploie.
        ink = QColor(ink_on(self._source_color()))
        font = self._font()
        r_icon, _r_text, label, _tw = self._running_layout(run)
        icon_size = float(self._run.iconSize().width())
        icon_x = lerp(run.center().x(), r_icon, ease_io(clamp01(p / 0.80)))
        play_t = ease(clamp01((p - 0.18) / 0.45))
        ring_alpha = 1.0 - play_t
        painter.save()
        painter.setClipPath(rounded_path(cap, self.RADIUS), Qt.ClipOperation.IntersectClip)
        if ring_alpha > 0.004:
            ring_size = min(run.height() * 0.72, icon_size * 1.35)
            grow = lerp(1.0, 0.70, play_t)
            self._draw_timer(painter, icon_x, cap.center().y(), ring_size,
                             self._timer_fraction, self._timer_seconds, ink,
                             ring_alpha, grow)
        if play_t > 0.004:
            self._draw_icon(painter, self._run_icon_name(), icon_x, cap.center().y(), icon_size,
                            ink, play_t, scale=lerp(0.70, 1.0, ease_back(play_t)))
        text_t = ease(clamp01((p - self.RUN_TEXT_IN_START)
                              / (self.RUN_TEXT_IN_END - self.RUN_TEXT_IN_START)))
        if text_t > 0.004:
            tx = icon_x + icon_size / 2.0 + self._icon_gap(run)
            self._draw_text_left(painter, label, tx, cap.center().y(), font, ink, text_t)
        painter.restore()

    def _paint_split_pause(self, painter: QPainter, combined: QRectF, p: float) -> None:
        """Révèle le bouton Pause dans l'espace qui s'ouvre entre le traitement et Annuler."""
        pause = self._local_pause_rect()
        if self._pause is None or pause.width() < 2.0:
            return
        q = clamp01((p - 0.10) / 0.62)
        if q <= 0.004:
            return
        move = ease_io(clamp01((p - 0.10) / 0.78))
        center_x = lerp(combined.center().x(), pause.center().x(), move)
        width = max(1.0, pause.width() * ease_io(q))
        rect = QRectF(center_x - width / 2.0, pause.top(), width, pause.height())
        fill = QColor(token("pause"))
        self._fill_capsule(painter, rect, fill, gloss=0.0, alpha=ease(clamp01(q / 0.42)))
        painter.save()
        painter.setClipPath(rounded_path(rect, self.RADIUS), Qt.ClipOperation.IntersectClip)
        icon_x, text_x, text, _tw = self._pause_layout(pause)
        delta = rect.center().x() - pause.center().x()
        slide = (1.0 - ease(clamp01(q / 0.70))) * self._px(8)
        alpha = ease(clamp01((q - 0.18) / 0.50))
        ink = QColor(ink_on(token("pause")))
        font = self._font()
        if not self._pause.icon().isNull() and alpha > 0.004:
            icon_size = float(self._pause.iconSize().width())
            name = icons.icon_name(self._pause.icon()) or "pause"
            self._draw_icon(painter, name, icon_x + delta + slide, rect.center().y(),
                            icon_size, ink, alpha)
        self._draw_text_left(painter, text, text_x + delta + slide,
                             rect.center().y(), font, ink, alpha)
        painter.restore()

    def _paint_running(self, painter: QPainter, run: QRectF, opacity: float,
                       now: float, *, content: float = 1.0) -> None:
        if opacity <= 0.004:
            return
        painter.save()
        painter.setOpacity(painter.opacity() * opacity)
        brush = self._action_brush()
        self._fill_capsule(painter, run, brush, gloss=1.0)
        self._paint_running_sheen(painter, run, now)
        ink = QColor(ink_on(self._source_color()))
        font = self._font()
        icon_x, text_x, label, _tw = self._running_layout(run)
        self._draw_icon(painter, self._run_icon_name(), icon_x, run.center().y(),
                        float(self._run.iconSize().width()), ink, content)
        self._draw_text_left(painter, label, text_x, run.center().y(), font, ink, content)
        painter.restore()

    def _paint_cancel_merge(self, painter: QPainter, run: QRectF, cancel: QRectF,
                            combined: QRectF, now: float) -> None:
        p = clamp01(self._progress)
        # La capsule atteint sa largeur finale avant que le libellé d'annulation ne soit
        # peint : un libellé long tient ainsi sans être coupé pendant la fusion.
        k = ease_io(clamp01(p / self.CANCEL_GROW_END))
        rtl = self._is_rtl()
        cap_w = lerp(run.width(), combined.width(), k)
        cap_left = combined.right() - cap_w if rtl else combined.left()
        cap = QRectF(cap_left, combined.top(), cap_w, combined.height())
        seam = lerp(run.width() / max(1.0, combined.width()), 0.32, k)
        brush = self._merged_brush(cap, seam_frac=seam if cap_w > run.width() + 1 else 1.0,
                                   rtl=rtl)
        self._fill_capsule(painter, cap, brush, gloss=1.0)
        # La capsule rouge glisse dans la zone latérale et se fond dans le dégradé.
        zone_left = (combined.left() if rtl
                     else combined.right() - cancel.width())
        zone = QRectF(zone_left, combined.top(), cancel.width(), combined.height())
        red = lerp_rect(cancel, zone, k)
        red_alpha = 1.0 - ease(clamp01((p - 0.18) / 0.55))
        if red_alpha > 0.004:
            self._fill_capsule(painter, red, QColor(token("danger")), gloss=0.0, alpha=red_alpha)
        ink = QColor(ink_on(self._source_color()))
        danger_ink = QColor(ink_on(token("danger")))
        font = self._font()
        icon_size = float(self._run.iconSize().width())
        cancel_icon = float(self._cancel.iconSize().width())
        center_x = combined.center().x()
        center_y = combined.center().y()
        r_icon, r_text, r_label, _tw = self._running_layout(run)
        move_out = ease_io(clamp01(p / 0.42))
        play_alpha = 1.0 - ease(clamp01((p - 0.10) / 0.26))
        rtext_alpha = 1.0 - ease(clamp01(p / 0.22))
        c_icon, c_text, _ctw = self._cancel_layout(cancel)
        cancel_move = ease_io(clamp01(p / 0.46))
        shift_x = lerp(0.0, center_x - cancel.center().x(), cancel_move)
        shift_y = center_y - cancel.center().y()
        cross_alpha = 1.0 - ease(clamp01((p - 0.22) / 0.26))
        cancel_text_alpha = 1.0 - ease(clamp01(p / 0.24))
        painter.save()
        painter.setClipRect(combined)
        if cross_alpha > 0.004:
            self._draw_icon(painter, "cross", c_icon + shift_x, cancel.center().y() + shift_y,
                            cancel_icon, danger_ink, cross_alpha)
        if cancel_text_alpha > 0.004:
            self._draw_text_left(painter, self._cancel.text(), c_text + shift_x,
                                 cancel.center().y() + shift_y, font, danger_ink,
                                 cancel_text_alpha)
        painter.setClipPath(rounded_path(cap, self.RADIUS), Qt.ClipOperation.IntersectClip)
        if play_alpha > 0.004:
            self._draw_icon(painter, self._run_icon_name(), lerp(r_icon, center_x, move_out),
                            center_y, icon_size, ink, play_alpha)
        if rtext_alpha > 0.004:
            self._draw_text_left(painter, r_label, lerp(r_text, center_x, move_out),
                                 center_y, font, ink, rtext_alpha)
        spinner_in = ease(clamp01((p - 0.38) / 0.22))
        if spinner_in > 0.004:
            final_spinner_x, _text_x = self._cancel_group_layout(combined)
            move_t = ease(clamp01((p - 0.42) / 0.42))
            spinner_x = lerp(center_x, final_spinner_x, move_t)
            # Le libellé n'apparaît qu'une fois le spinner presque à sa place.
            text_alpha = ease(clamp01((p - 0.72) / 0.26))
            self._paint_cancelling_content(
                painter, combined, now, spinner_in,
                spinner_x_override=spinner_x, text_alpha=text_alpha)
        painter.restore()

    def _paint_cancelling(self, painter: QPainter, combined: QRectF, now: float) -> None:
        brush = self._merged_brush(combined, seam_frac=0.32, rtl=self._is_rtl())
        self._fill_capsule(painter, combined, brush, gloss=1.0)
        self._paint_cancelling_content(painter, combined, now, 1.0)

    def _paint_cancelling_content(self, painter: QPainter, combined: QRectF, now: float,
                                  alpha: float, *, spinner_x_override: float | None = None,
                                  text_alpha: float | None = None) -> None:
        layout_spinner_x, text_x = self._cancel_group_layout(combined)
        spinner_x = layout_spinner_x if spinner_x_override is None else spinner_x_override
        ink = QColor(ink_on(token("danger")))
        spinner_size = min(combined.height() * 0.62, self._run.height() * 0.66)
        phase = (now * 1.55) % 1.0
        self._draw_spinner(painter, spinner_x, combined.center().y(), spinner_size,
                           phase, ink, alpha)
        label_alpha = alpha if text_alpha is None else text_alpha
        if label_alpha > 0.004:
            font = self._font()
            shift = spinner_x - layout_spinner_x
            self._draw_text_left(painter, self._cancelling_text(), text_x + shift,
                                 combined.center().y(), font, ink, label_alpha)

    def _paint_cancel_exit(self, painter: QPainter, run: QRectF, cancel: QRectF,
                           combined: QRectF, now: float) -> None:
        p = clamp01(self._progress)
        rtl = self._is_rtl()
        shrink = ease_io(clamp01((p - self.CANCEL_FADE_END)
                                 / (1.0 - self.CANCEL_FADE_END)))
        end_width = float(self._run_width_base or self._run.idle_width() or run.width())
        width = lerp(combined.width(), end_width, shrink)
        cap = QRectF(run.right() - width if rtl else run.left(), run.top(),
                     width, run.height())
        seam = lerp(0.32, 1.0, shrink)
        brush = self._merged_brush(cap, seam_frac=seam if cap.width() > run.width() + 1 else 1.0,
                                   rtl=rtl)
        self._fill_capsule(painter, cap, brush, gloss=1.0 - ease(shrink))
        painter.save()
        painter.setClipPath(rounded_path(cap, self.RADIUS), Qt.ClipOperation.IntersectClip)
        fade = 1.0 - ease(clamp01(p / self.CANCEL_FADE_END))
        if fade > 0.004:
            self._paint_cancelling_content(painter, cap, now, fade)
        ink = QColor(ink_on(self._source_color()))
        font = self._font()
        init_icon, _init_text, _init_cx, _tw = self._start_layout(run)
        icon_size = float(self._run.iconSize().width())
        play_t = ease(clamp01((p - 0.22) / 0.48))
        icon_x = lerp(run.center().x(), init_icon, ease_io(clamp01(p / 0.78)))
        if play_t > 0.004:
            self._draw_icon(painter, self._run_icon_name(), icon_x, cap.center().y(), icon_size,
                            ink, play_t, scale=lerp(0.68, 1.0, ease_back(play_t)))
        text_t = ease(clamp01((p - 0.34) / 0.62))
        if text_t > 0.004:
            text_x = icon_x + icon_size / 2.0 + self._icon_gap(run)
            self._draw_text_left(painter, self._run.text(), text_x, cap.center().y(),
                                 font, ink, text_t)
        painter.restore()

    # ── Primitives de peinture ─────────────────────────────────────────────
    def _run_icon_name(self) -> str:
        """Pictogramme du bouton de lancement, « play » par défaut."""
        return self._run.action_icon_name() or "play"

    def _font(self, weight: QFont.Weight = QFont.Weight.Normal) -> QFont:
        font = QFont(self._run.font())
        font.setWeight(weight)
        return font

    def _px(self, value: float) -> float:
        return float(scaled(int(round(value))))

    def _icon_gap(self, rect: QRectF) -> float:
        return max(4.0, rect.height() * 0.17)

    def _start_layout(self, run: QRectF) -> tuple[float, float, float, float]:
        font = self._font()
        metrics = QFontMetricsF(font)
        text = self._run.text()
        tw = metrics.horizontalAdvance(text)
        icon = float(self._run.iconSize().width())
        gap = self._icon_gap(run)
        total = icon + gap + tw
        left = run.center().x() - total / 2.0
        return left + icon / 2.0, left + icon + gap, left + icon + gap + tw / 2.0, tw

    def _running_layout(self, run: QRectF) -> tuple[float, float, str, float]:
        font = self._font()
        metrics = QFontMetricsF(font)
        icon, gap, pad = self._running_metrics(run.height())
        avail = max(0.0, run.width() - 2.0 * pad - icon - gap)
        # Hors décompte, le bouton de lancement garde son libellé de repos pendant la fusion.
        text = (self._run.text() if self._cancel_from_external
                else self._running_text or self._run.text())
        label = metrics.elidedText(text, Qt.TextElideMode.ElideRight, int(max(0.0, avail)))
        tw = metrics.horizontalAdvance(label)
        total = icon + gap + tw
        left = run.center().x() - total / 2.0
        return left + icon / 2.0, left + icon + gap, label, tw

    def _cancel_layout(self, cancel: QRectF) -> tuple[float, float, float]:
        font = self._font()
        metrics = QFontMetricsF(font)
        icon = float(self._cancel.iconSize().width())
        gap = max(3.0, cancel.height() * 0.14)
        text = self._cancel.text()
        tw = metrics.horizontalAdvance(text)
        total = icon + gap + tw
        left = cancel.center().x() - total / 2.0
        return left + icon / 2.0, left + icon + gap, tw

    def _pause_layout(self, pause: QRectF) -> tuple[float, float, str, float]:
        if self._pause is None:
            return pause.center().x(), pause.center().x(), "", 0.0
        font = self._font()
        metrics = QFontMetricsF(font)
        text = self._pause.text()
        tw = metrics.horizontalAdvance(text)
        has_icon = not self._pause.icon().isNull()
        icon = float(self._pause.iconSize().width()) if has_icon else 0.0
        gap = max(3.0, pause.height() * 0.14) if has_icon else 0.0
        total = icon + gap + tw
        left = pause.center().x() - total / 2.0
        return left + icon / 2.0, left + icon + gap, text, tw

    def _cancel_group_layout(self, combined: QRectF) -> tuple[float, float]:
        spinner, gap, tw = self._cancel_group_metrics(combined.height())
        total = spinner + gap + tw
        left = combined.center().x() - total / 2.0
        return left + spinner / 2.0, left + spinner + gap

    def _source_color(self) -> str:
        """Couleur du bouton source : vert « success » pour Appliquer, orange de Démarrer."""
        kind = str(self._run.property("kind") or "primary")
        if kind == "primary" or kind not in FILLED_BUTTON_KINDS:
            return action_color()
        return token(kind)

    def _action_brush(self) -> QBrush:
        return QBrush(QColor(self._source_color()))

    def _merged_brush(self, rect: QRectF, *, seam_frac: float | None = None,
                      rtl: bool = False) -> QBrush:
        action = QColor(self._source_color())
        danger = QColor(token("danger"))
        if seam_frac is None:
            run_width = float(self._run.width())
            seam_frac = run_width / max(1.0, rect.width())
        if rtl:
            gradient = QLinearGradient(rect.right(), rect.top(), rect.left(), rect.top())
        else:
            gradient = QLinearGradient(rect.left(), rect.top(), rect.right(), rect.top())
        if seam_frac >= 0.995:
            gradient.setColorAt(0.0, action)
            gradient.setColorAt(1.0, action)
            return QBrush(gradient)
        seam = max(0.0, min(1.0, seam_frac))
        t0 = max(0.0, seam - 0.10)
        t2 = min(1.0, seam + 0.16)
        gradient.setColorAt(0.0, action)
        gradient.setColorAt(t0, action)
        gradient.setColorAt(seam, mix(action, danger, 0.5))
        gradient.setColorAt(t2, danger)
        gradient.setColorAt(1.0, danger)
        return QBrush(gradient)

    def _split_brush(self, combined: QRectF, k: float, *, rtl: bool = False) -> QBrush:
        """Dégradé de la capsule de lancement qui redevient orange pendant la séparation."""
        action = QColor(self._source_color())
        danger = QColor(token("danger"))
        seam = float(self._run.width()) / max(1.0, combined.width())
        t0 = max(0.0, min(1.0, seam - 0.10))
        t2 = min(1.0, max(0.0, seam + 0.16))
        mix_k = clamp01(k)
        if rtl:
            result = QLinearGradient(combined.right(), combined.top(),
                                     combined.left(), combined.top())
        else:
            result = QLinearGradient(combined.left(), combined.top(),
                                     combined.right(), combined.top())
        result.setColorAt(0.0, action)
        result.setColorAt(t0, action)
        result.setColorAt(max(0.0, min(1.0, seam)), mix(mix(action, danger, 0.5), action, mix_k))
        result.setColorAt(t2, mix(danger, action, mix_k))
        result.setColorAt(1.0, mix(danger, action, mix_k))
        return QBrush(result)

    def _fill_capsule(self, painter: QPainter, rect: QRectF, brush: QBrush | QColor,
                      *, gloss: float = 0.0, alpha: float = 1.0) -> None:
        if rect.width() < 1.0 or rect.height() < 1.0 or alpha <= 0.004:
            return
        if neu.is_active():
            # Relief mat : même biseau que les boutons pleins, sans reflet de verre.
            neu.paint_filled(painter, rect, self.RADIUS, brush, gloss=gloss, alpha=alpha)
            return
        path = rounded_path(rect, self.RADIUS)
        painter.save()
        if alpha < 0.999:
            painter.setOpacity(painter.opacity() * clamp01(alpha))
        painter.fillPath(path, brush if isinstance(brush, QBrush) else QBrush(brush))
        if gloss > 0.004:
            painter.setClipPath(path, Qt.ClipOperation.IntersectClip)
            sheen = QLinearGradient(rect.left(), rect.top(), rect.left(), rect.bottom())
            sheen.setColorAt(0.0, QColor(255, 255, 255, int(34 * gloss)))
            sheen.setColorAt(0.45, QColor(255, 255, 255, 0))
            sheen.setColorAt(1.0, QColor(0, 0, 0, int(26 * gloss)))
            painter.fillRect(rect, QBrush(sheen))
            painter.setPen(QPen(QColor(255, 255, 255, int(42 * gloss)), 1.0))
            painter.drawLine(QPointF(rect.left() + self.RADIUS, rect.top() + 0.9),
                             QPointF(rect.right() - self.RADIUS, rect.top() + 0.9))
        painter.restore()

    def _paint_running_sheen(self, painter: QPainter, rect: QRectF, now: float) -> None:
        if ThemeManager.instance().reduce_motion():
            return
        path = rounded_path(rect, self.RADIUS)
        band = rect.width() * 0.42
        cycle = 2.4
        phase = (now % cycle) / cycle
        center = rect.left() - band + phase * (rect.width() + 2.0 * band)
        gradient = QLinearGradient(center - band / 2.0, rect.top(),
                                   center + band / 2.0, rect.top())
        # En Neumorphism le balayage reste un repère de mouvement, plus discret et mat.
        peak = 14 if neu.is_active() else 26
        gradient.setColorAt(0.0, QColor(255, 255, 255, 0))
        gradient.setColorAt(0.5, QColor(255, 255, 255, peak))
        gradient.setColorAt(1.0, QColor(255, 255, 255, 0))
        painter.save()
        painter.setClipPath(path, Qt.ClipOperation.IntersectClip)
        painter.fillRect(rect, QBrush(gradient))
        painter.restore()

    def _draw_icon(self, painter: QPainter, name: str, cx: float, cy: float,
                   size: float, ink: QColor, alpha: float, *, scale: float = 1.0) -> None:
        if alpha <= 0.004 or size <= 1.0:
            return
        pixmap = icons.icon(name, ink.name(), max(8, round(size))).pixmap(
            max(8, round(size)), max(8, round(size)))
        if pixmap.isNull():
            return
        painter.save()
        painter.setOpacity(painter.opacity() * clamp01(alpha))
        painter.translate(QPointF(cx, cy))
        painter.scale(scale, scale)
        width = pixmap.width() / max(1.0, pixmap.devicePixelRatio())
        height = pixmap.height() / max(1.0, pixmap.devicePixelRatio())
        painter.drawPixmap(QPointF(-width / 2.0, -height / 2.0), pixmap)
        painter.restore()

    def _draw_text_left(self, painter: QPainter, text: str, x: float, cy: float,
                        font: QFont, ink: QColor, alpha: float) -> None:
        if alpha <= 0.004 or not text:
            return
        metrics = QFontMetricsF(font)
        baseline = cy + (metrics.ascent() - metrics.descent()) / 2.0
        painter.save()
        painter.setOpacity(painter.opacity() * clamp01(alpha))
        painter.setFont(font)
        painter.setPen(QPen(ink))
        painter.drawText(QPointF(x, baseline), text)
        painter.restore()

    def _draw_text_centered(self, painter: QPainter, text: str, cx: float, cy: float,
                            font: QFont, ink: QColor, alpha: float) -> None:
        metrics = QFontMetricsF(font)
        width = metrics.horizontalAdvance(text)
        self._draw_text_left(painter, text, cx - width / 2.0, cy, font, ink, alpha)

    def _draw_timer(self, painter: QPainter, cx: float, cy: float, diameter: float,
                    fraction: float, seconds: int, ink: QColor, alpha: float,
                    scale: float = 1.0) -> None:
        if alpha <= 0.004 or diameter <= 2.0:
            return
        painter.save()
        painter.setOpacity(painter.opacity() * clamp01(alpha))
        painter.translate(QPointF(cx, cy))
        painter.scale(scale, scale)
        stroke = max(2.0, diameter * 0.095)
        inset = stroke / 2.0 + 0.5
        ring = QRectF(-diameter / 2.0 + inset, -diameter / 2.0 + inset,
                      diameter - 2.0 * inset, diameter - 2.0 * inset)
        track = QColor(ink)
        track.setAlpha(78)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(track, stroke))
        painter.drawEllipse(ring)
        remaining = clamp01(fraction)
        if remaining > 0.002:
            arc_pen = QPen(ink, stroke)
            arc_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(arc_pen)
            painter.drawArc(ring, 90 * 16, int(-360 * 16 * remaining))
        if seconds > 0:
            font = self._font(QFont.Weight.Bold)
            px = max(8, round(diameter * (0.35 if seconds >= 10 else 0.44)))
            font.setPixelSize(px)
            painter.setFont(font)
            painter.setPen(QPen(ink))
            painter.drawText(QRectF(-diameter / 2.0, -diameter / 2.0, diameter, diameter),
                             Qt.AlignmentFlag.AlignCenter, str(seconds))
        painter.restore()

    def _draw_spinner(self, painter: QPainter, cx: float, cy: float, diameter: float,
                      phase: float, ink: QColor, alpha: float) -> None:
        if alpha <= 0.004 or diameter <= 2.0:
            return
        painter.save()
        painter.setOpacity(painter.opacity() * clamp01(alpha))
        painter.translate(QPointF(cx, cy))
        stroke = max(2.0, diameter * 0.11)
        inset = stroke / 2.0 + 0.5
        ring = QRectF(-diameter / 2.0 + inset, -diameter / 2.0 + inset,
                      diameter - 2.0 * inset, diameter - 2.0 * inset)
        track = QColor(ink)
        track.setAlpha(60)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(track, stroke))
        painter.drawEllipse(ring)
        arc_pen = QPen(ink, stroke)
        arc_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(arc_pen)
        start = int(-phase * 360 * 16)
        painter.drawArc(ring, start, int(-250 * 16))
        painter.restore()
