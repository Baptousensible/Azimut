"""Fenêtre d'Azimut Dedup : dossiers A/B, options, arbre de groupes, comparaison, application."""
from __future__ import annotations

import csv
import math
import os
import time
from collections import deque
from pathlib import Path
from typing import Callable

from PySide6.QtCore import (
    QCoreApplication,
    QEasingCurve,
    QEvent,
    QModelIndex,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QUrl,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import (
    QBrush,
    QCloseEvent,
    QColor,
    QDesktopServices,
    QFont,
    QKeySequence,
    QPainter,
    QPainterPath,
    QPen,
    QShortcut,
    QStandardItem,
    QStandardItemModel,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractItemView,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTreeView,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid

from azimut.core import binaries
from azimut.core.fsutil import format_size
from azimut.core.module_spec import ModuleSpec
from azimut.core.prefs import Preferences
from azimut.modules.dedup.actions import (
    MODE_DELETE,
    MODE_QUARANTINE,
    MODE_TRASH,
    ApplyOptions,
    ApplyReport,
    default_quarantine_parent,
    export_report,
    format_timestamp,
    journal_is_trusted,
    plan_deletions,
    trash_available,
)
from azimut.modules.dedup.engine import MEDIA_EXTS, ScanOptions, ScanResult
from azimut.modules.dedup.livephoto import DEFAULT_MAX_SECONDS
from azimut.modules.dedup.model import (
    ACTION_DELETE,
    ACTION_KEEP,
    KIND_EXACT,
    KIND_LABELS,
    KIND_LIVE,
    KIND_MODIFIED,
    KIND_SIMILAR,
    STRATEGY_LABELS,
    FileItem,
    Group,
    Strategy,
    keep_only,
    resolve_selection,
    set_actions,
    strategy_from_key,
    totals,
)
from azimut.modules.dedup.workers import ApplyWorker, ScanWorker, UndoWorker
from azimut.ui import icons
from azimut.ui.controls import (CHECK_TEXT_GAP, OPTION_GAP, CheckBox, HoldConfirmButton, NoWheelComboBox,
                                 NoWheelSpinBox, SearchField, SegmentedControl, fit_combo_to_panel,
                                 set_action_available)
from azimut.ui.file_dialog import choose_directory, choose_file, choose_save_file
from azimut.ui.flow_layout import FlowLayout
from azimut.ui.module_window import ModuleWindow
from azimut.ui.selection import attach_row_marker, paint_row_markers
from azimut.ui.theme import ThemeManager, accent_ink, connect_theme, scaled, token
from azimut.ui.widgets import Card, MediaPreview, PathDropZone, PathField, plain_tooltip

# Extensions qu'un double-clic peut ouvrir sans risque ; tout le reste est seulement montré dans son dossier.
OPENABLE_EXTS = MEDIA_EXTS | {".pdf", ".txt"}

ROLE = Qt.ItemDataRole.UserRole
# Au-delà de ces seuils, les lignes de fichiers sont construites à l'ouverture du
# groupe : 3 000 fichiers demandaient plusieurs secondes de gel de l'interface.
EAGER_GROUP_LIMIT = 500
EAGER_FILE_LIMIT = 1000
EXPAND_SLICE_GROUPS = 64      # plafond de groupes par tranche
ROW_SLICE_FILES = 32          # plafond de fichiers ajoutés par tranche
EXPAND_SLICE_SECONDS = 0.03   # durée visée d'une tranche : l'interface reste réactive
SEARCH_DEBOUNCE_MS = 150      # pause avant de filtrer une grande liste
COLUMNS = (QCoreApplication.translate("DedupWindow", "Chemin"), QCoreApplication.translate("DedupWindow", "Côté"), QCoreApplication.translate("DedupWindow", "Taille"), QCoreApplication.translate("DedupWindow", "Date"), QCoreApplication.translate("DedupWindow", "Dimensions"), QCoreApplication.translate("DedupWindow", "Action"))
COL_PATH, COL_SIDE, COL_SIZE, COL_DATE, COL_DIMENSIONS, COL_ACTION = range(len(COLUMNS))
TOLERANCES = ((QCoreApplication.translate("DedupWindow", "Strict (1)"), 1), (QCoreApplication.translate("DedupWindow", "Équilibré (3)"), 3),
              (QCoreApplication.translate("DedupWindow", "Large (5)"), 5), (QCoreApplication.translate("DedupWindow", "Très large (7)"), 7))
FILTERS = (QCoreApplication.translate("DedupWindow", "Tous"), QCoreApplication.translate("DedupWindow", "Doublons exacts"), QCoreApplication.translate("DedupWindow", "Images similaires"),
           QCoreApplication.translate("DedupWindow", "Live Photos"), QCoreApplication.translate("DedupWindow", "Même chemin, contenu différent"),
           QCoreApplication.translate("DedupWindow", "Proposés à la suppression"))
FILTER_KINDS = {1: KIND_EXACT, 2: KIND_SIMILAR, 3: KIND_LIVE, 4: KIND_MODIFIED}
KIND_TEXT = {
    KIND_EXACT: QCoreApplication.translate("DedupWindow", "doublons exacts"),
    KIND_SIMILAR: QCoreApplication.translate("DedupWindow", "images similaires"),
    KIND_MODIFIED: QCoreApplication.translate("DedupWindow", "même chemin, contenu différent"),
    KIND_LIVE: QCoreApplication.translate("DedupWindow", "Live Photo (photo + vidéo)"),
}
ACTION_TEXT = {
    ACTION_KEEP: QCoreApplication.translate("DedupWindow", "Garder"),
    ACTION_DELETE: QCoreApplication.translate("DedupWindow", "Supprimer"),
}
STRATEGY_TEXT = {
    Strategy.A_FIRST: QCoreApplication.translate("DedupWindow", "A prioritaire"),
    Strategy.B_FIRST: QCoreApplication.translate("DedupWindow", "B prioritaire"),
    Strategy.OLDEST: QCoreApplication.translate("DedupWindow", "Le plus ancien"),
    Strategy.NEWEST: QCoreApplication.translate("DedupWindow", "Le plus récent"),
    Strategy.BEST_QUALITY: QCoreApplication.translate("DedupWindow", "Meilleure qualité (résolution, taille)"),
    Strategy.CLEANEST_NAME: QCoreApplication.translate("DedupWindow", "Nom le plus propre (sans « copie », « (1) »)"),
    Strategy.SHORTEST_PATH: QCoreApplication.translate("DedupWindow", "Chemin le plus court"),
}
LIVE_DURATIONS = ((QCoreApplication.translate("DedupWindow", "3 s (strict)"), 3.0), (QCoreApplication.translate("DedupWindow", "5 s (équilibré)"), DEFAULT_MAX_SECONDS),
                  (QCoreApplication.translate("DedupWindow", "10 s (large)"), 10.0))
MODE_LABELS = {
    MODE_QUARANTINE: QCoreApplication.translate("DedupWindow", "Quarantaine (réversible, par défaut)"),
    MODE_TRASH: QCoreApplication.translate("DedupWindow", "Corbeille système"),
    MODE_DELETE: QCoreApplication.translate("DedupWindow", "Suppression définitive"),
}
HINT_DOUBLE = QCoreApplication.translate(
    "DedupWindow",
    "A est la référence et reste protégé par défaut : seuls les fichiers de B "
    "sont proposés à la suppression. Cliquez sur le cadenas de A pour changer cela.")

#: Raccourcis de la main gauche des corrections manuelles ; les flèches restent à la main
#: droite pour naviguer. Ces lettres tombent sous les mêmes doigts en QWERTY, AZERTY et
#: QWERTZ : elles ne changent pas de camp quand la disposition latine change.
QUICK_KEYS: dict[str, str] = {
    "keep": "G",        # Garder
    "delete": "S",      # Supprimer
    "delete_all": "T",  # Tout supprimer
    "keep_only": "C",   # Garder uniquement celui-ci
    "auto": "A",        # Proposition auto pour la sélection
}
#: Caractères que produisent ces mêmes touches sur les claviers non latins des langues
#: d'Azimut : ЙЦУКЕН (ru, uk), grec, hébreu (israélien), arabe (101) et devanagari
#: (InScript). Sans cette table, G cesserait de répondre dès que le clavier passe en
#: cyrillique. Les caractères sont en échappement Unicode : « с » cyrillique et « c »
#: latin sont identiques à l'œil.
QUICK_KEY_FALLBACKS: dict[str, str] = {
    "\u043f": "G", "\u044b": "S", "\u0456": "S",   # п (ru), ы (ru), і (uk)
    "\u0435": "T", "\u0441": "C", "\u0444": "A",   # е, с, ф
    "\u03b3": "G", "\u03c3": "S", "\u03c4": "T",   # γ, σ, τ
    "\u03c8": "C", "\u03b1": "A",                  # ψ, α
    "\u05e2": "G", "\u05d3": "S", "\u05d0": "T",   # ע, ד, א
    "\u05d1": "C", "\u05e9": "A",                  # ב, ש
    "\u0644": "G", "\u0633": "S", "\u0641": "T",   # ل, س, ف
    "\u0624": "C", "\u0634": "A",                  # ؤ, ش
    "\u0941": "G", "\u0947": "S", "\u0942": "T",   # ु, े, ू
    "\u092e": "C", "\u094b": "A",                  # म, ो
}


class _ResultsDelegate(QStyledItemDelegate):
    """Peint la ligne sans fond de sélection : le vert/rouge de l'action reste lisible.

    Le style Qt repeint le fond et le texte d'une ligne sélectionnée ou survolée,
    ce qui masquait justement la couleur verte ou rouge. On retire ces deux états
    au moment de peindre la cellule ; la sélection réelle est conservée par le
    modèle et signalée par la barre orange ou le fin encadrement de l'arbre
    (Préférences → Apparence, « Sélection de ligne »). Les règles QSS
    ``QTreeView#DedupTree`` font l'autre moitié du travail : elles suppriment le
    fond natif des branches et du survol. Les deux vont ensemble.
    """

    def paint(self, painter, option, index) -> None:  # noqa: N802 - API Qt
        quiet = QStyleOptionViewItem(option)
        quiet.state &= ~(QStyle.StateFlag.State_Selected
                         | QStyle.StateFlag.State_MouseOver)
        super().paint(painter, quiet, index)


class _ResultsTree(QTreeView):
    """Arbre des groupes ; Espace, Suppr et les touches des corrections passent par des signaux."""

    toggleRequested = Signal()
    deleteRequested = Signal()
    quickKeyRequested = Signal(str)
    PATH_COLUMN = 0
    COLUMN_WIDTHS = (275, 95, 75, 145, 95, 85)
    PATH_DEFAULT_WIDTH = COLUMN_WIDTHS[0]
    MIN_HEIGHT = 180

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        # Les lettres n'agissent que sur une sélection réelle ; sinon elles restent
        # disponibles pour la recherche par frappe de l'arbre.
        self._quick_actions_enabled = False
        # Par défaut, Qt étire la dernière section (« Action », la plus étroite) quand la
        # fenêtre s'agrandit ; la zone Chemin, elle, restait figée à sa largeur initiale.
        self.header().setStretchLastSection(False)
        self.setObjectName("DedupTree")
        self.setItemDelegate(_ResultsDelegate(self))

    def setModel(self, model) -> None:  # noqa: N802 - API Qt
        super().setModel(model)
        attach_row_marker(self)

    def paintEvent(self, event) -> None:  # noqa: N802 - API Qt
        super().paintEvent(event)
        paint_row_markers(self, event, fill_indent=True)

    def set_quick_actions_enabled(self, enabled: bool) -> None:
        """Réserve G/S/T/C/A aux corrections quand la sélection permet d'agir."""
        self._quick_actions_enabled = bool(enabled)

    def apply_default_widths(self) -> None:
        """Réapplique les largeurs et la hauteur minimale (construit, peuplé ou zoomé)."""
        widths = [scaled(width) for width in self.COLUMN_WIDTHS]
        date_sample = "2026-12-16 23:59"
        widths[COL_DATE] = max(
            widths[COL_DATE],
            self.fontMetrics().horizontalAdvance(date_sample) + scaled(16))
        for col, width in enumerate(widths):
            self.setColumnWidth(col, width)
        self.setMinimumHeight(scaled(self.MIN_HEIGHT))
        self.fit_path_column()

    def fit_path_column(self) -> None:
        """Allonge Chemin sur la largeur restante, sans le réduire sous sa taille par défaut."""
        model = self.model()
        if model is None:
            return
        others = sum(self.columnWidth(col)
                     for col in range(self.PATH_COLUMN + 1, model.columnCount()))
        self.setColumnWidth(
            self.PATH_COLUMN,
            max(scaled(self.PATH_DEFAULT_WIDTH), self.viewport().width() - others))

    def resizeEvent(self, event) -> None:  # noqa: N802 - API Qt
        super().resizeEvent(event)
        self.fit_path_column()

    def viewportEvent(self, event: QEvent) -> bool:  # noqa: N802 - API Qt
        """Recale Chemin quand une barre verticale apparaît ou disparaît."""
        handled = super().viewportEvent(event)
        if event.type() == QEvent.Type.Resize:
            self.fit_path_column()
        return handled

    def keyPressEvent(self, event) -> None:  # noqa: N802 - API Qt
        # Les corrections restent au clavier tant que la liste a le focus : aucune
        # fenêtre globale ne vient voler « A », « S » ou « T » aux listes déroulantes.
        # Les caractères non latins remplacent la lettre : la touche physique qui porte
        # « G » produit « п » en cyrillique, « γ » en grec, et le geste reste le même.
        if self._quick_actions_enabled and event.modifiers() in (
                Qt.KeyboardModifier.NoModifier, Qt.KeyboardModifier.ShiftModifier):
            text = event.text().casefold()
            quick = text.upper() if text.upper() in QUICK_KEYS.values() \
                else QUICK_KEY_FALLBACKS.get(text)
            if quick is not None:
                self.quickKeyRequested.emit(quick)
                event.accept()
                return
        if event.key() == Qt.Key.Key_Space and not event.modifiers():
            self.toggleRequested.emit()
            event.accept()
            return
        if event.key() == Qt.Key.Key_Delete:
            self.deleteRequested.emit()
            event.accept()
            return
        super().keyPressEvent(event)


def _cell(text: str = "") -> QStandardItem:
    item = QStandardItem(text)
    item.setEditable(False)
    return item


def _same_dir(a: Path, b: Path) -> bool:
    try:
        return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))
    except (OSError, ValueError):
        return False


def _is_dir(path_text: str) -> bool:
    try:
        return Path(path_text).is_dir()
    except (OSError, ValueError):
        return False


def _is_inside(child: Path, parent: Path) -> bool:
    try:
        return child.resolve().is_relative_to(parent.resolve())
    except (OSError, RuntimeError, ValueError):
        return False


def _blend(a: QColor, b: QColor, amount: float) -> QColor:
    """Mélange opaque entre deux couleurs, pour les transitions du cadenas."""
    t = max(0.0, min(1.0, float(amount)))
    return QColor(round(a.red() + (b.red() - a.red()) * t),
                  round(a.green() + (b.green() - a.green()) * t),
                  round(a.blue() + (b.blue() - a.blue()) * t))


class _ProtectOrb(QAbstractButton):
    """Cadenas rond logé dans le renflement d'une zone d'import.

    Il reprend l'API d'une case à cocher (``isChecked``, ``setChecked``, ``clicked``,
    ``toggled``) : les connexions et la sauvegarde des préférences restent inchangées.
    """

    DIAMETER = 48

    def __init__(self, side: str, label: str, tooltip: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._side = side
        self._diameter = scaled(self.DIAMETER)
        self._hover = 0.0
        self._check = 0.0
        self.setCheckable(True)
        self.setFixedSize(self._diameter, self._diameter)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setText(label)
        self.setToolTip(tooltip)
        self.setAccessibleName(label)
        self.setAccessibleDescription(tooltip)
        self.toggled.connect(self._animate_check)
        self._hover_anim = QVariantAnimation(self)
        self._hover_anim.setDuration(160)
        self._hover_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._hover_anim.valueChanged.connect(self._set_hover)
        self._check_anim = QVariantAnimation(self)
        self._check_anim.setDuration(260)
        self._check_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._check_anim.valueChanged.connect(self._set_check)
        connect_theme(self, self._on_theme)
        connect_theme(self, self.update, "accessibility_changed")

    # ── Animations ──────────────────────────────────────────────────────────
    def _on_theme(self, _name: str = "") -> None:
        self.update()

    def _set_hover(self, value: object) -> None:
        self._hover = max(0.0, min(1.0, float(value)))
        self.update()

    def _set_check(self, value: object) -> None:
        self._check = max(0.0, min(1.0, float(value)))
        self.update()

    def _animate(self, animation: QVariantAnimation, current: float, target: float) -> None:
        animation.stop()
        if not self.isVisible() or ThemeManager.instance().reduce_motion():
            animation.setStartValue(target)
            animation.setEndValue(target)
            if animation is self._hover_anim:
                self._set_hover(target)
            else:
                self._set_check(target)
            return
        animation.setStartValue(current)
        animation.setEndValue(target)
        animation.start()

    def _animate_check(self, checked: bool) -> None:
        self._animate(self._check_anim, self._check, 1.0 if checked else 0.0)

    def enterEvent(self, event) -> None:  # noqa: N802 - API Qt
        super().enterEvent(event)
        if self.isEnabled():
            self._animate(self._hover_anim, self._hover, 1.0)

    def leaveEvent(self, event) -> None:  # noqa: N802 - API Qt
        super().leaveEvent(event)
        self._animate(self._hover_anim, self._hover, 0.0)

    def focusInEvent(self, event) -> None:  # noqa: N802 - API Qt
        super().focusInEvent(event)
        self.update()

    def focusOutEvent(self, event) -> None:  # noqa: N802 - API Qt
        super().focusOutEvent(event)
        self.update()

    def changeEvent(self, event) -> None:  # noqa: N802 - API Qt
        super().changeEvent(event)
        if event.type() == QEvent.Type.EnabledChange:
            self.update()

    def keyPressEvent(self, event) -> None:  # noqa: N802 - API Qt
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.click()
            event.accept()
            return
        super().keyPressEvent(event)

    # ── Peinture ────────────────────────────────────────────────────────────
    def sizeHint(self) -> QSize:  # noqa: N802 - API Qt
        return QSize(self._diameter, self._diameter)

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - API Qt
        return self.sizeHint()

    def paintEvent(self, event) -> None:  # noqa: N802 - API Qt
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if not self.isEnabled():
            painter.setOpacity(0.45)
        hover, check = self._hover, self._check
        center = QPointF(self.width() / 2.0, self.height() / 2.0)
        radius = self._diameter / 2.0 - scaled(2)

        # Halo de survol : le renflement s'allume sans changer de taille.
        if hover > 0.01:
            halo = QColor(token("focus"))
            halo.setAlphaF(0.30 * hover)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(halo)
            painter.drawEllipse(center, radius + scaled(3), radius + scaled(3))

        fill = _blend(QColor(token("surface_alt")), QColor(token("accent")), check)
        if hover > 0.01:
            fill = _blend(fill, QColor(token("accent_hover")), 0.32 * hover * check
                          + 0.06 * hover * (1.0 - check))
        border = _blend(QColor(token("border")), QColor(token("accent")), check)
        if hover > 0.01:
            border = _blend(border, QColor(token("focus")), 0.55 * hover)
        painter.setPen(QPen(border, max(1.0, scaled(1))))
        painter.setBrush(fill)
        painter.drawEllipse(center, radius, radius)

        ink = _blend(QColor(token("muted")), QColor(accent_ink()), check)
        if hover > 0.01 and check < 0.5:
            ink = _blend(ink, QColor(token("text")), hover)
        self._paint_padlock(painter, QPointF(center.x(), center.y() - scaled(4)), ink, fill, check)
        font = QFont(self.font())
        font.setPixelSize(max(7, scaled(9)))
        font.setWeight(QFont.Weight.DemiBold)
        painter.setFont(font)
        painter.setPen(ink)
        painter.drawText(int(0), int(center.y() + scaled(6)), self.width(), scaled(14),
                         int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop), self._side)

        if self.hasFocus() and self.property("keyboardFocus") is True:
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor(token("focus")), max(2.0, scaled(2))))
            painter.drawEllipse(center, radius + scaled(1), radius + scaled(1))
        painter.end()

    @staticmethod
    def _shackle_angle(check: float) -> float:
        """Angle de l'anse : positive quand le cadenas est ouvert, nulle quand il est fermé."""
        return 34.0 * (1.0 - max(0.0, min(1.0, check)))

    @staticmethod
    def _paint_padlock(painter: QPainter, center: QPointF, ink: QColor,
                       background: QColor, check: float) -> None:
        """Cadenas vectoriel : l'anse se relève à l'ouverture et retombe à la fermeture."""
        painter.save()
        painter.translate(center)
        painter.scale(scaled(18) / 18.0, scaled(18) / 18.0)
        # Petit rebond au passage, sans déformer le cadenas au repos.
        pulse = 1.0 + 0.07 * math.sin(math.pi * check)
        painter.scale(pulse, pulse)

        # Anse : le pied droit reste sur le corps, le pied gauche se relève à l'ouverture.
        # La rotation positive soulève l'anse ; la fermeture la fait redescendre dans le corps.
        shackle = QPainterPath()
        shackle.moveTo(-3.5, 0.6)
        shackle.lineTo(-3.5, -3.4)
        shackle.arcTo(QRectF(-3.5, -7.0, 7.0, 7.0), 180.0, -180.0)
        shackle.lineTo(3.5, 0.6)
        painter.save()
        pivot = QPointF(3.5, 0.6)
        painter.translate(pivot)
        painter.rotate(_ProtectOrb._shackle_angle(check))
        painter.translate(-pivot)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(ink, 1.7, Qt.PenStyle.SolidLine,
                            Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        painter.drawPath(shackle)
        painter.restore()

        # Corps et trou de serrure découpé dans la couleur du fond de l'orbe.
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(ink)
        painter.drawRoundedRect(QRectF(-6.0, 0.4, 12.0, 8.0), 2.3, 2.3)
        painter.setBrush(background)
        painter.drawEllipse(QPointF(0.0, 3.8), 1.25, 1.25)
        keyhole = QPainterPath()
        keyhole.moveTo(-0.6, 4.5)
        keyhole.lineTo(-1.0, 6.7)
        keyhole.lineTo(1.0, 6.7)
        keyhole.lineTo(0.6, 4.5)
        keyhole.closeSubpath()
        painter.drawPath(keyhole)
        painter.restore()


class _ProtectBulge(QWidget):
    """Zone d'import avec un renflement circulaire sur son bord extérieur.

    Le cadenas chevauche la moitié du bord : la zone garde sa forme rectangulaire,
    mais l'ensemble se lit comme une excroissance qui contient le bouton de protection.
    """

    def __init__(self, field: PathDropZone, orb: _ProtectOrb, side: str,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._field = field
        self._orb = orb
        self._side = side
        self._field.setParent(self)
        self._orb.setParent(self)
        self._field.show()
        self._orb.show()
        self._orb.raise_()
        self.setMinimumHeight(field.minimumHeight())
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

    def sizeHint(self) -> QSize:  # noqa: N802 - API Qt
        hint = self._field.sizeHint()
        return QSize(hint.width() + self._orb.width() // 2,
                     max(hint.height(), self._orb.height()))

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - API Qt
        hint = self._field.minimumSizeHint()
        return QSize(hint.width() + self._orb.width() // 2,
                     max(hint.height(), self._orb.height()))

    def resizeEvent(self, event) -> None:  # noqa: N802 - API Qt
        super().resizeEvent(event)
        overlap = self._orb.width() // 2
        field_width = max(1, self.width() - overlap)
        orb_y = max(0, (self.height() - self._orb.height()) // 2)
        if self._side == "left":
            self._field.setGeometry(overlap, 0, field_width, self.height())
            self._orb.move(0, orb_y)
        else:
            self._field.setGeometry(0, 0, field_width, self.height())
            self._orb.move(max(0, self.width() - self._orb.width()), orb_y)


COMPACT_PAGE_HINT = 260


def _compact_height_hint(hint: QSize) -> QSize:
    """Hauteur souhaitée plafonnée : la zone interne gère le défilement ou l'expansion."""
    return QSize(hint.width(), min(hint.height(), scaled(COMPACT_PAGE_HINT)))


class _CompactOptionsScroll(QScrollArea):
    """Page Options défilante, dont la hauteur souhaitée ne pousse pas la fenêtre à défiler."""

    def sizeHint(self) -> QSize:  # noqa: N802 - API Qt
        return _compact_height_hint(super().sizeHint())


class _CompactResultsPage(QWidget):
    """Page Résultats compacte : l'arbre prend toute la hauteur disponible dans la fenêtre."""

    def sizeHint(self) -> QSize:  # noqa: N802 - API Qt
        return _compact_height_hint(super().sizeHint())


class DedupWindow(ModuleWindow):
    """Fenêtre du module Dedup."""

    # Hauteur réservée aux légendes : elle ne doit pas suivre la longueur du chemin
    # ni des métadonnées, sinon « Corrections manuelles » se déplace à chaque sélection.
    CAPTION_HEIGHT = 90

    def __init__(self, spec: ModuleSpec, parent: QWidget | None = None) -> None:
        super().__init__(spec, parent)
        self._groups: list[Group] = []
        self._scan_order: dict[int, int] = {}
        self._sort_column: int | None = None
        self._sort_order = Qt.SortOrder.AscendingOrder
        self._result: ScanResult | None = None
        self._scan_signature: tuple | None = None
        self._group_rows: dict[Group, QStandardItem] = {}
        self._item_rows: dict[FileItem, list[QStandardItem]] = {}
        self._item_group: dict[FileItem, Group] = {}
        self._dd_worker = None
        self._last_journal: Path | None = None
        self._protect_a_touched = False
        self._quarantine_touched = False
        self._programmatic = False
        self._quick_keys: dict[str, QPushButton] = {}
        # Mode « plein écran » : l'en-tête, les dossiers et le sélecteur se replient.
        self._focus_mode = False
        self._focus_switching = False
        self._focus_prev_state = Qt.WindowState.WindowNoState
        self._focus_prev_geometry: QRect | None = None
        self._focus_prev_normal_geometry: QRect | None = None
        self._focus_target: QWidget | None = None
        self._focus_log_was_visible = False
        self._focus_prev_subtab = 0
        self._focus_cancel_shortcut = QKeySequence()
        self._layout_zoom = ThemeManager.instance().zoom()
        self.set_run_label(self.tr("Démarrer l'analyse"))

        self._build_ui()
        self._focus_shortcut = QShortcut(QKeySequence("F11"), self)
        self._focus_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._focus_shortcut.activated.connect(self._toggle_focus_mode)
        self._load_prefs()
        self._update_hint()
        self._update_stats()

        self.btn_apply = self.add_action_button(
            self.tr("Appliquer les modifications"), self._on_apply, kind="success",
            tooltip=self.tr("Retire les fichiers marqués « Supprimer » selon le mode choisi"))
        self.btn_undo = self.add_action_button(
            self.tr("Annuler une application…"), self._on_undo, kind="secondary",
            tooltip=self.tr("Remet en place les fichiers d'une quarantaine à partir de son journal.csv"),
            button_class=HoldConfirmButton)
        self.btn_export = self.add_action_button(
            self.tr("Exporter le rapport…"), self._on_export, kind="secondary",
            tooltip=self.tr("Enregistre le rapport complet des groupes en CSV"))
        self.busyChanged.connect(self._update_action_states)
        self._update_action_states()
        self._refresh_run_state()
        self.show_binary_status(("ffmpeg", "ffprobe"))
        # Méthode liée : la connexion tombe avec la fenêtre, sans garder un lambda en vie.
        connect_theme(self, self._refresh_colors)
        self.resize(1250, 800)

    # ── Construction de l'interface ───────────────────────────────────

    def _build_ui(self) -> None:
        root = QWidget()
        layout = QVBoxLayout(root)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(10)

        # Dossiers : A à gauche, B à droite, avec inversion au centre comme dans Scope.
        self._folders_card = folders = Card(self.tr("Dossiers"))
        self.field_a = PathDropZone(self.tr("Dossier A :"))
        self.field_b = PathDropZone(self.tr("Dossier B (facultatif) :"))
        self.chk_protect_a = _ProtectOrb(
            "A", self.tr("Protéger A (référence)"),
            self.tr("Protéger A (référence)\nFermé, les fichiers de A ne sont jamais proposés à la "
                      "suppression.\nCliquez pour ouvrir ou fermer le cadenas."))
        self.chk_protect_b = _ProtectOrb(
            "B", self.tr("Protéger B (comparaison)"),
            self.tr("Protéger B (comparaison)\nFermé, les fichiers de B ne sont jamais proposés à la "
                      "suppression.\nCliquez pour ouvrir ou fermer le cadenas."))
        fields = QHBoxLayout()
        fields.setSpacing(10)
        # Le cadenas occupe un renflement sur le bord extérieur de sa zone : à gauche pour A,
        # à droite pour B. Les deux zones restent dans le même parent pour l'animation d'échange.
        self.bulge_a = _ProtectBulge(self.field_a, self.chk_protect_a, "left")
        self.bulge_b = _ProtectBulge(self.field_b, self.chk_protect_b, "right")

        fields.addWidget(self.bulge_a, 1)
        self.btn_swap = QPushButton()
        self.btn_swap.setObjectName("SwapButton")
        self.btn_swap.setProperty("kind", "secondary")
        self.btn_swap.setIcon(icons.icon("swap-horizontal", "text", scaled(18)))
        self.btn_swap.setIconSize(QSize(scaled(18), scaled(18)))
        self.btn_swap.setFixedSize(scaled(38), scaled(38))
        self.btn_swap.setToolTip(self.tr("Échange les dossiers A et B"))
        self.btn_swap.setAccessibleName(self.tr("Inverser les dossiers A et B"))
        self.btn_swap.clicked.connect(self._swap)
        fields.addWidget(self.btn_swap, 0, Qt.AlignmentFlag.AlignVCenter)
        fields.addWidget(self.bulge_b, 1)
        folders.body_layout.addLayout(fields)
        self.lbl_hint = QLabel()
        self.lbl_hint.setWordWrap(True)
        folders.body_layout.addWidget(self.lbl_hint)
        self.field_a.pathChanged.connect(self._on_a_changed)
        self.field_b.pathChanged.connect(self._on_b_changed)
        self.chk_protect_a.clicked.connect(self._on_protect_a_clicked)
        self.chk_protect_a.toggled.connect(self._on_protection_toggled)
        self.chk_protect_b.toggled.connect(self._on_protection_toggled)
        layout.addWidget(folders)

        # Deux pages au-dessus des options, avec le sélecteur à capsule des thèmes :
        # la configuration à gauche, les résultats (zone Chemin) à droite.
        self._nav_row = QWidget()
        nav = QHBoxLayout(self._nav_row)
        nav.setContentsMargins(0, 0, 0, 0)
        nav.setSpacing(4)
        self._subtab_strip = SegmentedControl()
        for label in (self.tr("Options"), self.tr("Résultats")):
            self._subtab_strip.addItem(label)
        self._subtab_strip.currentIndexChanged.connect(self._show_subtab)
        nav.addWidget(self._subtab_strip)
        nav.addStretch(1)
        layout.addWidget(self._nav_row)

        # Options : chaque famille de réglages est regroupée dans une zone visuelle.
        options = Card(self.tr("Options"))

        # Les rangées d'options passent à la ligne dans une fenêtre étroite :
        # aucune case ni valeur n'est coupée, la page défile verticalement.
        scope_row = FlowLayout(h_spacing=scaled(OPTION_GAP), v_spacing=scaled(6))
        self.chk_recursive = CheckBox(self.tr("Inclure les sous-dossiers"))
        self.chk_recursive.setChecked(True)
        self.chk_media = CheckBox(self.tr("Photos, vidéos et audios uniquement"))
        self.chk_hidden = CheckBox(self.tr("Ignorer les fichiers cachés"))
        self.chk_hidden.setChecked(True)
        for w in (self.chk_recursive, self.chk_media, self.chk_hidden):
            scope_row.addWidget(w)
            w.toggled.connect(self._on_scan_options_changed)
        self.spin_min_size = NoWheelSpinBox()
        self.spin_min_size.setRange(0, 10_000_000)
        self.spin_min_size.setSingleStep(100)
        self.spin_min_size.setSuffix(self.tr(" Ko"))
        self.spin_min_size.setSpecialValueText(self.tr("Tous"))
        self.spin_min_size.setToolTip(self.tr(
            "Ignorer les fichiers plus petits que cette taille ; 0 analyse tout."))
        self.spin_min_size.valueChanged.connect(self._on_scan_options_changed)
        scope_row.addWidget(self._inline_option(self.tr("Taille minimale :"), self.spin_min_size))
        options.body_layout.addWidget(self._option_group(self.tr("Portée de l'analyse"), scope_row))

        detect_row = FlowLayout(h_spacing=scaled(OPTION_GAP), v_spacing=scaled(6))
        self.chk_exact = CheckBox(self.tr("Doublons exacts"))
        self.chk_exact.setChecked(True)
        self.chk_exact.setToolTip(self.tr("Contenu identique, quel que soit le nom (empreinte BLAKE2b)."))
        self.chk_modified = CheckBox(self.tr("Fichiers modifiés"))
        self.chk_modified.setChecked(True)
        self.chk_modified.setToolTip(self.tr("Même chemin relatif dans A et B, mais contenu différent. "
                                             "Jamais proposés à la suppression."))
        self.chk_similar = CheckBox(self.tr("Similaires"))
        self.chk_similar.setToolTip(self.tr("Détecter les images visuellement proches (dHash) ; la tolérance règle l'écart accepté."))
        self.cmb_tolerance = NoWheelComboBox()
        for label, value in TOLERANCES:
            self.cmb_tolerance.addItem(label, value)
        self.cmb_tolerance.setCurrentIndex(1)
        fit_combo_to_panel(self.cmb_tolerance)
        self.cmb_tolerance.setEnabled(False)
        self.chk_similar.toggled.connect(self.cmb_tolerance.setEnabled)
        self.cmb_tolerance.currentIndexChanged.connect(self._on_scan_options_changed)
        detect_row.addWidget(self.chk_exact)
        detect_row.addWidget(self._linked_option(
            self.chk_similar, self.tr("Tolérance :"), self.cmb_tolerance))
        detect_row.addWidget(self.chk_modified)

        live_row = FlowLayout(h_spacing=scaled(OPTION_GAP), v_spacing=scaled(6))
        self.chk_live = CheckBox(self.tr("Live Photos"))
        self.chk_live.setToolTip(self.tr("Repère les paires IMG_1234.HEIC + IMG_1234.MOV (ou les noms convertis "
                                 "IMG_1234_heic.avif + IMG_1234_mov.webm). Elles sont seulement signalées, "
                                 "sauf si vous demandez d'écarter la vidéo."))
        self.cmb_live_max = NoWheelComboBox()
        for label, value in LIVE_DURATIONS:
            self.cmb_live_max.addItem(label, value)
        self.cmb_live_max.setCurrentIndex(1)
        fit_combo_to_panel(self.cmb_live_max)
        self.cmb_live_max.setEnabled(False)
        self.chk_live_drop = CheckBox(self.tr("Écarter la vidéo"))
        self.chk_live_drop.setEnabled(False)
        self.chk_live_drop.setToolTip(self.tr("Proposer la vidéo à la suppression ; la photo est conservée."))
        self.chk_live.toggled.connect(self.cmb_live_max.setEnabled)
        self.chk_live.toggled.connect(self.chk_live_drop.setEnabled)
        self.cmb_live_max.currentIndexChanged.connect(self._on_scan_options_changed)
        self.chk_live_drop.toggled.connect(self._on_scan_options_changed)
        for check in (self.chk_exact, self.chk_similar, self.chk_live, self.chk_modified):
            check.toggled.connect(self._on_scan_options_changed)
        live_row.addWidget(self._linked_option(
            self.chk_live, self.tr("Durée max :"), self.cmb_live_max))
        # « Écarter la vidéo » reste sous Live Photos : collé à la durée, il sortait
        # de la carte à 150 % lorsque la barre de défilement réduisait la largeur utile.
        live_drop_row = FlowLayout(h_spacing=scaled(OPTION_GAP), v_spacing=scaled(6))
        live_drop_row.addWidget(self.chk_live_drop)
        options.body_layout.addWidget(
            self._option_group(self.tr("Détection"), detect_row, live_row, live_drop_row))

        strategy_row = FlowLayout(h_spacing=scaled(OPTION_GAP), v_spacing=scaled(6))
        self.cmb_strategy = NoWheelComboBox()
        for strat in STRATEGY_LABELS:
            self.cmb_strategy.addItem(STRATEGY_TEXT.get(strat, STRATEGY_LABELS[strat]), strat.value)
        fit_combo_to_panel(self.cmb_strategy)
        strategy_row.addWidget(self._inline_option(self.tr("Proposition automatique :"), self.cmb_strategy))

        mode_row = FlowLayout(h_spacing=scaled(OPTION_GAP), v_spacing=scaled(6))
        self.cmb_mode = NoWheelComboBox()
        self.cmb_mode.addItem(MODE_LABELS[MODE_QUARANTINE], MODE_QUARANTINE)
        if trash_available():
            self.cmb_mode.addItem(MODE_LABELS[MODE_TRASH], MODE_TRASH)
        self.cmb_mode.addItem(MODE_LABELS[MODE_DELETE], MODE_DELETE)
        self.cmb_mode.currentIndexChanged.connect(lambda _i: self._update_mode_widgets())
        # « Quarantaine (réversible, par défaut) » est long : une largeur de 10
        # caractères le coupait dès 80 %. Il tient dans la rangée, qui passe à la ligne.
        fit_combo_to_panel(self.cmb_mode, 30)
        mode_row.addWidget(self._inline_option(self.tr("Mode de suppression :"), self.cmb_mode))
        self.chk_empty_dirs = CheckBox(self.tr("Dossiers vides"))
        self.chk_empty_dirs.setToolTip(self.tr("Supprimer les dossiers devenus vides après les suppressions."))
        mode_row.addWidget(self.chk_empty_dirs)

        self.field_quarantine = PathField(self.tr("Dossier de quarantaine :"), mode="dir")
        self.field_quarantine.pathChanged.connect(self._on_quarantine_changed)
        options.body_layout.addWidget(
            self._option_group(self.tr("Traitement"), strategy_row, mode_row, self.field_quarantine))
        options_page = QWidget()
        options_layout = QVBoxLayout(options_page)
        options_layout.setContentsMargins(0, 0, 0, 0)
        options_layout.setSpacing(0)
        options_layout.addWidget(options)
        options_layout.addStretch(1)
        options_scroll = _CompactOptionsScroll()
        options_scroll.setWidgetResizable(True)
        options_scroll.setFrameShape(QFrame.Shape.NoFrame)
        options_scroll.setWidget(options_page)
        options_page.setAutoFillBackground(False)
        options_scroll.viewport().setAutoFillBackground(False)
        self._page_scroll = options_scroll
        self.subtabs = QStackedWidget()
        self.subtabs.addWidget(options_scroll)

        # Résultats
        # Deux rangées : les contrôles gardent leur largeur naturelle (et passent à la
        # ligne si besoin), tandis que les statistiques, longues, s'étalent dessous et
        # s'enroulent au lieu d'être rognées ou de comprimer le filtre.
        bar = QVBoxLayout()
        bar.setSpacing(6)
        controls = FlowLayout(h_spacing=8, v_spacing=6)
        controls.addWidget(QLabel(self.tr("Afficher :")))
        self.cmb_filter = NoWheelComboBox()
        self.cmb_filter.addItems(FILTERS)
        self.cmb_filter.currentIndexChanged.connect(lambda _i: self._apply_filter())
        controls.addWidget(self.cmb_filter)
        self.edit_search = SearchField(expanded_width=280)
        self.edit_search.setPlaceholderText(self.tr("Rechercher un nom ou un dossier…"))
        self.edit_search.setClearButtonEnabled(True)
        self.edit_search.setToolTip(self.tr("Filtrer les groupes par nom de fichier ou par dossier (Ctrl+F)."))
        self.edit_search.textChanged.connect(self._on_search_text_changed)
        # Échap vide d'abord la recherche : le plein écran reste ouvert.
        self._clear_search_shortcut = QShortcut(QKeySequence("Esc"), self.edit_search)
        self._clear_search_shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
        self._clear_search_shortcut.activated.connect(self.edit_search.escape)
        controls.addWidget(self.edit_search)
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(SEARCH_DEBOUNCE_MS)
        self._search_timer.timeout.connect(self._apply_filter)
        self._expand_timer = QTimer(self)
        self._expand_timer.setSingleShot(True)
        self._expand_timer.timeout.connect(self._expand_next_slice)
        self._expand_cursor = 0
        self._expand_total = 0
        self._row_timer = QTimer(self)
        self._row_timer.setSingleShot(True)
        self._row_timer.timeout.connect(self._load_more_rows)
        self._row_queue: deque[tuple[Group, QStandardItem, int]] = deque()
        find_shortcut = QShortcut(QKeySequence.StandardKey.Find, self)
        find_shortcut.activated.connect(self.edit_search.setFocus)
        # Deux actions explicites plutôt qu'un bouton à bascule : au-delà de 500 groupes
        # l'arbre démarre replié, et « Tout déplier » est le premier geste attendu.
        self.btn_expand = QPushButton(self.tr("Tout déplier"))
        self.btn_expand.setProperty("kind", "secondary")
        self.btn_expand.setEnabled(False)
        self.btn_expand.clicked.connect(self._expand_all_groups)
        controls.addWidget(self.btn_expand)
        self.btn_collapse = QPushButton(self.tr("Tout replier"))
        self.btn_collapse.setProperty("kind", "secondary")
        self.btn_collapse.setEnabled(False)
        self.btn_collapse.clicked.connect(self._collapse_all_groups)
        controls.addWidget(self.btn_collapse)
        self.btn_focus = QPushButton(self.tr("Plein écran"))
        self.btn_focus.setProperty("kind", "secondary")
        self.btn_focus.setAccessibleName(self.tr("Plein écran"))
        self.btn_focus.setToolTip(self.tr(
            "Afficher les résultats en plein écran, ou revenir à la fenêtre normale (F11)"))
        self.btn_focus.setEnabled(False)
        self.btn_focus.clicked.connect(self._toggle_focus_mode)
        controls.addWidget(self.btn_focus)
        bar.addLayout(controls)
        self.lbl_stats = QLabel()
        self.lbl_stats.setWordWrap(True)
        self.lbl_stats.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        bar.addWidget(self.lbl_stats)
        # Dans Dedup, la progression se lit sous les actions d'analyse, pas au-dessus.
        action_layout = self.action_bar.layout()
        action_layout.removeWidget(self.progress_bar)
        action_layout.addWidget(self.progress_bar)

        self._tree_model = QStandardItemModel(self)
        self._tree_model.setHorizontalHeaderLabels(list(COLUMNS))
        self.tree = _ResultsTree()
        self.tree.setModel(self._tree_model)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tree.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tree.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tree.setExpandsOnDoubleClick(False)
        self.tree.setUniformRowHeights(True)
        self.tree.setAlternatingRowColors(False)
        # Le tri se fait en cliquant l'en-tête : les colonnes restent les seuls
        # contrôles, sans liste « Trier : » qui masquait la relation avec les données.
        self.tree.setSortingEnabled(False)
        header = self.tree.header()
        header.setSectionsClickable(True)
        header.setSortIndicatorShown(False)
        header.sectionClicked.connect(self._on_header_clicked)
        self.tree.apply_default_widths()
        self.tree.selectionModel().selectionChanged.connect(lambda *_: self._on_selection_changed())
        self.tree.doubleClicked.connect(self._on_double_click)
        self.tree.expanded.connect(self._on_group_expanded)
        self.tree.toggleRequested.connect(self._toggle_selection)
        self.tree.deleteRequested.connect(lambda: self._set_action(ACTION_DELETE))
        self.tree.quickKeyRequested.connect(self._quick_key)
        results_page = _CompactResultsPage()
        results_layout = QVBoxLayout(results_page)
        results_layout.setContentsMargins(0, 0, 0, 0)
        results_layout.setSpacing(10)
        results_layout.addLayout(bar)
        results_layout.addWidget(self.tree, 1)
        results_page.setAutoFillBackground(False)
        self.subtabs.addWidget(results_page)
        # La barre d'actions reste hors des onglets et hors de la zone défilante :
        # Démarrer, Annuler, Appliquer et Exporter restent visibles depuis les deux pages,
        # même quand le contenu doit défiler dans une fenêtre basse.
        layout.addWidget(self.subtabs, 1)

        root.setAutoFillBackground(False)
        self.set_content(root)
        self._outer_layout.addWidget(self.action_bar)
        self._show_subtab(0)

        self._build_side_panel()
        self._update_mode_widgets()
        self._update_swap_enabled()

    def _show_subtab(self, index: int) -> None:
        """Affiche Options ou Résultats et synchronise le sélecteur."""
        if not 0 <= index < self.subtabs.count():
            return
        self.subtabs.setCurrentIndex(index)
        self._subtab_strip.setCurrentIndex(index)

    # ── Plein écran ─────────────────────────────────────────────────────────
    def _toggle_focus_mode(self) -> None:
        """Bascule entre la fenêtre complète et les résultats en plein écran."""
        self._set_focus_mode(not self._focus_mode)

    def _set_focus_mode(self, enabled: bool, *, restore_window: bool = True) -> None:
        """Donne tout l'écran aux résultats, comme le mode plein écran de Scope.

        L'en-tête, les dossiers et le sélecteur Options/Résultats se replient : il
        reste les filtres, l'arbre, l'aperçu, les corrections et la barre d'actions.
        Dans Azimut, seule la place de l'onglet est donnée aux résultats ; la fenêtre
        hôte garde son état. F11 ou « Quitter le plein écran » sortent du mode.
        """
        enabled = bool(enabled)
        # Sans résultat, il n'y a rien à agrandir : les dossiers restent la seule chose utile.
        if enabled and not self._groups:
            return
        if enabled == self._focus_mode:
            self._sync_focus_controls()
            return

        self._focus_mode = enabled
        self._focus_switching = True
        try:
            if enabled:
                self._focus_target = self.window() if self._embedded else self
                self._focus_prev_subtab = self.subtabs.currentIndex()
                self._focus_log_was_visible = not self.log_dock.isHidden()
                self._show_subtab(1)
                self.header.hide()
                self.toolbar.hide()
                self.menuBar().hide()
                self._folders_card.hide()
                self._nav_row.hide()
                # Échap doit d'abord annuler un traitement, puis sortir du mode : le
                # raccourci du bouton « Annuler » est donc pris par la fenêtre.
                self._focus_cancel_shortcut = self.cancel_button.shortcut()
                self.cancel_button.setShortcut(QKeySequence())
                if self._focus_log_was_visible:
                    self.log_dock.hide()
                self._apply_window_limits()
                if not self._embedded:
                    self._focus_prev_state = self.windowState()
                    self._focus_prev_geometry = self.geometry()
                    self._focus_prev_normal_geometry = self.normalGeometry()
                    self.showFullScreen()
                self.tree.setFocus(Qt.FocusReason.OtherFocusReason)
            else:
                self.header.show()
                self._folders_card.show()
                self._nav_row.show()
                if self._focus_log_was_visible:
                    self.log_dock.show()
                self._focus_log_was_visible = False
                self.cancel_button.setShortcut(self._focus_cancel_shortcut)
                target = self._focus_target or self
                self._focus_target = None
                if restore_window and not self._embedded and target is self:
                    previous = self._focus_prev_state
                    if previous & Qt.WindowState.WindowFullScreen:
                        self.showNormal()
                        normal = self._focus_prev_normal_geometry
                        if normal is not None and normal.isValid():
                            self.setGeometry(normal)
                    elif previous & Qt.WindowState.WindowMaximized:
                        self.showMaximized()
                    else:
                        self.showNormal()
                        if self._focus_prev_geometry is not None:
                            self.setGeometry(self._focus_prev_geometry)
                if not self._embedded:
                    self.toolbar.show()
                    self.menuBar().show()
                self._apply_window_limits()
                if 0 <= self._focus_prev_subtab < self.subtabs.count():
                    self._show_subtab(self._focus_prev_subtab)
            self._sync_focus_controls()
        finally:
            self._focus_switching = False

    def _sync_focus_controls(self) -> None:
        """Le bouton nomme exactement ce que fera le prochain clic."""
        self.btn_focus.setText(self.tr("Quitter le plein écran") if self._focus_mode
                               else self.tr("Plein écran"))
        self.btn_focus.setAccessibleName(self.btn_focus.text())

    def _focus_minimum_size(self) -> tuple[int, int]:
        """Minimum du plein écran : l'arbre, l'aperçu et les actions restent utiles."""
        return scaled(640), scaled(420)

    def _apply_window_limits(self) -> None:
        """En plein écran, un minimum compact remplace celui du module."""
        if getattr(self, "_focus_mode", False):
            self.setMinimumSize(*self._focus_minimum_size())
            return
        super()._apply_window_limits()

    def _check_focus_fullscreen(self) -> None:
        """Replie le mode si le gestionnaire de fenêtres sort du plein écran."""
        if not self._focus_mode or self._focus_switching:
            return
        target = self._focus_target
        if (target is None or not target.isVisible() or target.isMinimized()
                or target.isFullScreen()):
            return
        self._set_focus_mode(False, restore_window=False)

    def keyPressEvent(self, event) -> None:  # noqa: N802 - API Qt
        """Échap quitte le plein écran, sauf dans le champ de recherche."""
        if (event.key() == Qt.Key.Key_Escape and self._focus_mode
                and not self.edit_search.hasFocus()):
            if self.is_busy():
                self.cancel_current()      # un traitement en cours s'arrête avant tout
            else:
                self._set_focus_mode(False)
            event.accept()
            return
        super().keyPressEvent(event)

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802 - API Qt
        """Une sortie de plein écran venue de l'extérieur replie le mode aussi."""
        super().changeEvent(event)
        if (event.type() == QEvent.Type.WindowStateChange and self._focus_mode
                and not self._focus_switching and not self._embedded):
            # L'état change avant la fin de showFullScreen : laisser la boucle se stabiliser.
            QTimer.singleShot(0, self._check_focus_fullscreen)

    def resizeEvent(self, event) -> None:  # noqa: N802 - API Qt
        super().resizeEvent(event)
        if hasattr(self, "caption_a"):
            # La largeur réelle des légendes n'est connue qu'après la pose du layout.
            QTimer.singleShot(0, self._fit_captions)

    @staticmethod
    def _inline_option(label: str, widget: QWidget) -> QWidget:
        """Libellé et contrôle inséparables dans une rangée qui passe à la ligne.

        Deux widgets ajoutés séparément au FlowLayout pouvaient être coupés entre eux :
        « Tolérance : » restait en fin de ligne et sa liste descendait seule.
        """
        box = QWidget()
        row = QHBoxLayout(box)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        row.addWidget(QLabel(label))
        row.addWidget(widget)
        return box

    @staticmethod
    def _linked_option(check: QWidget, label: str, widget: QWidget) -> QWidget:
        """Case et réglage qu'elle commande, inséparables dans une rangée qui passe à la ligne.

        « Similaires » et sa tolérance, « Live Photos » et sa durée, restent ensemble :
        sinon la liste descendait seule sous la ligne et l'on ne savait plus quelle case
        la commandait.
        """
        box = QWidget()
        row = QHBoxLayout(box)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(scaled(CHECK_TEXT_GAP))
        row.addWidget(check)
        row.addWidget(QLabel(label))
        row.addWidget(widget)
        return box

    @staticmethod
    def _option_group(title: str, *content: QLayout | QWidget) -> QFrame:
        """Zone discrète qui relie visuellement les réglages d'une même catégorie."""
        group = QFrame()
        group.setObjectName("OptionGroup")
        lay = QVBoxLayout(group)
        lay.setContentsMargins(12, 10, 12, 12)
        lay.setSpacing(8)
        heading = QLabel(title)
        heading.setObjectName("OptionGroupTitle")
        lay.addWidget(heading)
        for item in content:
            if isinstance(item, QLayout):
                lay.addLayout(item)
            else:
                lay.addWidget(item)
        return group

    def _build_side_panel(self) -> None:
        panel = QWidget()
        col = QVBoxLayout(panel)
        col.setContentsMargins(8, 8, 8, 8)
        col.setSpacing(8)

        previews = QHBoxLayout()
        self.preview_a = MediaPreview(size=230, volume_controls=True)     # image, ou lecteur audio/vidéo intégré
        self.preview_b = MediaPreview(size=230, volume_controls=True)
        self.preview_a.playbackStarted.connect(self.preview_b.pause)     # comparer : un seul son à la fois
        self.preview_b.playbackStarted.connect(self.preview_a.pause)
        self.caption_a = QLabel()
        self.caption_a.setTextFormat(Qt.TextFormat.PlainText)
        self.caption_b = QLabel()
        self.caption_b.setTextFormat(Qt.TextFormat.PlainText)
        self.box_a, self.box_b = QWidget(), QWidget()
        for box, preview, caption in ((self.box_a, self.preview_a, self.caption_a),
                                      (self.box_b, self.preview_b, self.caption_b)):
            lay = QVBoxLayout(box)
            lay.setContentsMargins(0, 0, 0, 0)
            caption.setWordWrap(True)
            caption.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            # La légende ne participe pas au calcul de la largeur : un chemin sans
            # espace ne peut plus élargir le panneau latéral.
            caption.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            caption.setMinimumWidth(0)
            caption.setFixedHeight(scaled(self.CAPTION_HEIGHT))
            caption.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
            lay.addWidget(preview)
            lay.addWidget(caption)
            lay.addStretch(1)
            previews.addWidget(box)
        # Chaque aperçu porte son petit bouton d'ouverture, sous la timeline du lecteur :
        # le double-clic existait déjà, ce bouton le rend visible.
        self.open_a, self.open_b = self.preview_a.open_btn, self.preview_b.open_btn
        for btn in (self.open_a, self.open_b):
            btn.failed.connect(lambda msg: self._say("WARN", msg))
        self.box_b.setVisible(False)
        col.addLayout(previews)
        # Un peu d'air sous les aperçus : la zone des corrections descend et respire.
        col.addSpacing(scaled(18))

        title = QLabel(self.tr("Corrections manuelles"))
        title.setStyleSheet("font-weight: 500;")
        col.addWidget(title)
        self._correction_buttons: list[QPushButton] = []
        for text, tip, quick, callback in self._corrections():
            # Le raccourci est écrit dans le bouton et affiché par l'infobulle ; l'arbre
            # l'intercepte pour ne pas voler la frappe des listes de la page Options.
            btn = QPushButton(self._shortcut_label(text, quick))
            btn.setToolTip(f"{tip} · {self._shortcut_text(quick)}")
            btn.clicked.connect(lambda _checked=False, cb=callback: self._run_correction(cb))
            col.addWidget(btn)
            self._correction_buttons.append(btn)
            self._quick_keys[quick] = btn
        hint = QLabel(self.tr("Espace : bascule Garder / Supprimer · Suppr : Supprimer · "
                              "Double-clic : lire (audio, vidéo) ou ouvrir le fichier"))
        hint.setWordWrap(True)
        col.addWidget(hint)
        col.addStretch(1)
        # Le panneau dépasse la hauteur d'une fenêtre courte (704 px à 110 %) : sans
        # défilement, « Corrections manuelles » et l'aide clavier sortaient du cadre.
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(panel)
        panel.setAutoFillBackground(False)
        self.set_side_panel(scroll, self.tr("Aperçu et corrections"))

    # ── Préférences ───────────────────────────────────────────────────

    def _load_prefs(self) -> None:
        p = self.prefs
        self.chk_recursive.setChecked(bool(p.get("recursive", True)))
        self.chk_media.setChecked(bool(p.get("media_only", False)))
        self.chk_hidden.setChecked(bool(p.get("skip_hidden", True)))
        self.chk_similar.setChecked(bool(p.get("similar", False)))
        self.chk_exact.setChecked(bool(p.get("exact", True)))
        self.chk_live.setChecked(bool(p.get("live", False)))
        self.chk_live_drop.setChecked(bool(p.get("live_drop_video", False)))
        self.chk_modified.setChecked(bool(p.get("find_modified", True)))
        idx = self.cmb_live_max.findData(p.get("live_max_seconds", DEFAULT_MAX_SECONDS))
        if idx >= 0:
            self.cmb_live_max.setCurrentIndex(idx)
        self.chk_empty_dirs.setChecked(bool(p.get("remove_empty", False)))
        self.spin_min_size.setValue(int(p.get("min_size_kb", 0) or 0))
        column = int(p.get("sort_column", -1) or -1)
        if 0 <= column < len(COLUMNS):
            self._sort_column = column
            self._sort_order = (Qt.SortOrder.DescendingOrder if p.get("sort_desc", False)
                                else Qt.SortOrder.AscendingOrder)
            self._sync_sort_indicator()
        idx = self.cmb_tolerance.findData(p.get("tolerance", 3))
        if idx >= 0:
            self.cmb_tolerance.setCurrentIndex(idx)
        idx = self.cmb_strategy.findData(p.get("strategy", Strategy.A_FIRST.value))
        if idx >= 0:
            self.cmb_strategy.setCurrentIndex(idx)
        idx = self.cmb_mode.findData(p.get("mode", MODE_QUARANTINE))
        if idx >= 0:
            self.cmb_mode.setCurrentIndex(idx)

    def _save_prefs(self) -> None:
        p = self.prefs
        p.set("recursive", self.chk_recursive.isChecked())
        p.set("media_only", self.chk_media.isChecked())
        p.set("skip_hidden", self.chk_hidden.isChecked())
        p.set("similar", self.chk_similar.isChecked())
        p.set("exact", self.chk_exact.isChecked())
        p.set("live", self.chk_live.isChecked())
        p.set("live_drop_video", self.chk_live_drop.isChecked())
        p.set("live_max_seconds", self.cmb_live_max.currentData())
        p.set("find_modified", self.chk_modified.isChecked())
        p.set("tolerance", self.cmb_tolerance.currentData())
        p.set("strategy", self.cmb_strategy.currentData())
        p.set("mode", self.cmb_mode.currentData())
        p.set("remove_empty", self.chk_empty_dirs.isChecked())
        p.set("min_size_kb", self.spin_min_size.value())
        p.set("sort_column", self._sort_column if self._sort_column is not None else -1)
        p.set("sort_desc", self._sort_order == Qt.SortOrder.DescendingOrder)

    # ── Dossiers et protection ────────────────────────────────────────

    def open_paths(self, paths: list[str]) -> None:
        """Le premier chemin devient A, le second B (un fichier est remplacé par son dossier)."""
        dirs = []
        for raw in paths[:2]:
            p = Path(raw)
            dirs.append(str(p if p.is_dir() else p.parent))
        if dirs:
            self.field_a.set_path(dirs[0])
        if len(dirs) > 1:
            self.field_b.set_path(dirs[1])

    def on_open(self) -> None:
        start = str(Preferences.instance().get("last_dir", "") or "")
        folder = choose_directory(self, self.tr("Importer un dossier"), start)
        if not folder:
            return
        Preferences.instance().set("last_dir", folder)
        (self.field_b if self.field_a.path().strip() else self.field_a).set_path(folder)

    def _swap(self) -> None:
        """Échange A et B, sans toucher aux protections choisies."""
        if self.is_busy():
            return
        a, b = self.field_a.path(), self.field_b.path()
        if not a or not b:
            return
        self.field_a.animate_swap(self.field_b)
        # Les renflements restent au-dessus des copies animées des zones.
        self.bulge_a.raise_()
        self.bulge_b.raise_()

    def _update_swap_enabled(self) -> None:
        self.btn_swap.setEnabled(bool(self.field_a.path().strip() and self.field_b.path().strip())
                                 and not self.is_busy())

    def _options_signature(self) -> tuple:
        """Signature des options qui déterminent le contenu d'une analyse."""
        similar = self.chk_similar.isChecked()
        live = self.chk_live.isChecked()
        return (
            self.field_a.path().strip(), self.field_b.path().strip(),
            self.chk_protect_a.isChecked(), self.chk_protect_b.isChecked(),
            self.chk_recursive.isChecked(), self.chk_media.isChecked(), self.chk_hidden.isChecked(),
            self.spin_min_size.value(),
            self.chk_exact.isChecked(), similar, self.cmb_tolerance.currentData() if similar else None,
            self.chk_modified.isChecked(), live, self.cmb_live_max.currentData() if live else None,
            self.chk_live_drop.isChecked() if live else None,
        )

    def _on_scan_options_changed(self, *_args: object) -> None:
        self._refresh_run_state()
        if hasattr(self, "lbl_stats"):
            self._update_stats()

    def _on_protection_toggled(self, *_args: object) -> None:
        self._update_hint()
        if hasattr(self, "lbl_stats"):
            self._update_stats()

    def _refresh_run_state(self, *_args: object) -> None:
        """« Démarrer l'analyse » exige un dossier A valide et au moins une détection."""
        a = self.field_a.path().strip()
        b = self.field_b.path().strip()
        detection = (self.chk_exact.isChecked() or self.chk_similar.isChecked()
                     or self.chk_live.isChecked()
                     or (self.chk_modified.isChecked() and bool(b)))
        valid = bool(a) and _is_dir(a) and (not b or _is_dir(b))
        self.set_run_enabled(valid and detection)

    def _on_a_changed(self, path: str) -> None:
        if not self._quarantine_touched and path.strip():
            self._programmatic = True
            self.field_quarantine.set_path(str(default_quarantine_parent(Path(path.strip()))))
            self._programmatic = False
        self._update_swap_enabled()
        self._refresh_run_state()
        if hasattr(self, "lbl_stats"):
            self._update_stats()

    def _on_b_changed(self, _path: str) -> None:
        self._update_protection()
        self._update_swap_enabled()
        self._refresh_run_state()
        if hasattr(self, "lbl_stats"):
            self._update_stats()

    def _on_quarantine_changed(self, _path: str) -> None:
        if not self._programmatic:
            self._quarantine_touched = True

    def _on_protect_a_clicked(self) -> None:
        self._protect_a_touched = True

    def _update_protection(self) -> None:
        """Avec deux dossiers, A (référence) est protégé par défaut ; avec un seul, il ne l'est pas."""
        if not self._protect_a_touched:
            self.chk_protect_a.setChecked(bool(self.field_b.path().strip()))
        self._update_hint()

    def _update_hint(self) -> None:
        two = bool(self.field_b.path().strip())
        # Le message mono-dossier est superflu : masquer la ligne rend la carte Dossiers
        # plus compacte et libère de la hauteur pour les résultats.
        self.lbl_hint.setVisible(two)
        self.lbl_hint.setText(HINT_DOUBLE if two else "")

    def _update_mode_widgets(self) -> None:
        self.field_quarantine.setVisible(self.cmb_mode.currentData() == MODE_QUARANTINE)

    def _scroll_to_top(self) -> None:
        """Garde la page au début quand une analyse démarre."""
        bar = self._page_scroll.verticalScrollBar()
        bar.setValue(bar.minimum())

    def _lockable(self) -> list[QWidget]:
        return [self.field_a, self.field_b, self.btn_swap, self.chk_protect_a, self.chk_protect_b,
                self.chk_recursive, self.chk_media, self.chk_hidden, self.spin_min_size,
                self.chk_similar, self.cmb_tolerance, self.cmb_strategy, self.chk_exact, self.chk_live,
                self.cmb_live_max, self.chk_live_drop, self.chk_modified, self.cmb_mode,
                self.chk_empty_dirs, self.field_quarantine]

    def _say(self, level: str, text: str) -> None:
        self.log_panel.append_log(level, text)

    def _shortcut_label(self, text: str, sequence: str) -> str:
        """Libellé du bouton suivi de son raccourci, comme « Garder · G »."""
        return f"{text} · {self._shortcut_text(sequence)}"

    def _corrections(self) -> list[tuple[str, str, str, Callable[[], None]]]:
        """(libellé, infobulle, touche, action) des corrections, dans l'ordre des boutons.

        Une seule table : les boutons et l'aide affichent les mêmes textes et les mêmes
        touches, et le clic comme la touche passent par la même action. Les lettres sont
        fixes, quelle que soit la langue de l'interface : c'est un geste de la main
        gauche, pas une initiale.
        """
        return [
            (self.tr("Garder"), self.tr("Garder la sélection"), QUICK_KEYS["keep"],
             lambda: self._set_action(ACTION_KEEP)),
            (self.tr("Supprimer"), self.tr("Proposer la sélection à la suppression (Suppr)"),
             QUICK_KEYS["delete"], lambda: self._set_action(ACTION_DELETE)),
            (self.tr("Tout supprimer"),
             self.tr("Proposer tous les fichiers du groupe sélectionné à la suppression "
                     "(les fichiers protégés sont conservés)"),
             QUICK_KEYS["delete_all"], self._delete_all),
            (self.tr("Garder uniquement celui-ci"),
             self.tr("Garder ce fichier, proposer les autres du groupe"),
             QUICK_KEYS["keep_only"], self._keep_only_selected),
            (self.tr("Proposition auto pour la sélection"),
             self.tr("Appliquer la stratégie choisie à la sélection"),
             QUICK_KEYS["auto"], self._auto_selection),
        ]

    def _quick_key(self, sequence: str) -> None:
        """Raccourci d'une correction : même chemin qu'un clic, donc mêmes garde-fous."""
        button = self._quick_keys.get(sequence)
        if button is not None and button.isEnabled():
            button.click()

    def _run_correction(self, action: Callable[[], None]) -> None:
        """Exécute une correction, puis rend la liste au clavier, même après un refus.

        Sans cela, un clic laissait le focus sur le bouton : la lettre écrite dessus ne
        répondait plus et le bouton semblait cassé.
        """
        action()
        if self.tree.isVisible():
            self.tree.setFocus(Qt.FocusReason.OtherFocusReason)

    def _help_shortcuts(self) -> list[tuple[str, str]]:
        """Raccourcis de l'ossature, puis ceux des corrections de la main gauche."""
        entries = super()._help_shortcuts()
        entries.extend((self._shortcut_text(quick), text)
                       for text, _tip, quick, _callback in self._corrections())
        return entries

    def _release_players(self) -> None:
        """Coupe le son et lâche les fichiers des deux aperçus (déplacements, suppressions, fermeture)."""
        for name in ("preview_a", "preview_b"):
            preview = getattr(self, name, None)
            # Une fenêtre à demi construite (ou déjà détruite par Qt) n'a pas d'aperçu
            # utilisable : la fermeture doit rester sans effet plutôt que lever.
            if preview is not None and isValid(preview):
                preview.release()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - API Qt
        self._expand_timer.stop()
        self._search_timer.stop()
        self._row_timer.stop()
        self._row_queue.clear()
        self._expand_cursor = self._expand_total = 0
        self._release_players()
        super().closeEvent(event)
        # Un traitement qui ne s'arrête pas reporte la fermeture : la fenêtre reste
        # visible et doit garder son plein écran. Sinon, la fenêtre se ferme.
        if event.isAccepted() and self._focus_mode:
            self._set_focus_mode(False, restore_window=False)

    # ── Analyse ───────────────────────────────────────────────────────

    def _collect_options(self) -> ScanOptions | None:
        a_txt, b_txt = self.field_a.path().strip(), self.field_b.path().strip()
        if not a_txt:
            self._say("ERR", self.tr("Choisissez le dossier A."))
            return None
        folder_a = Path(a_txt)
        if not _is_dir(a_txt):
            self._say("ERR", self.tr("Dossier A introuvable : {path}").format(path=folder_a))
            return None
        folder_b: Path | None = None
        if b_txt:
            folder_b = Path(b_txt)
            if not _is_dir(b_txt):
                self._say("ERR", self.tr("Dossier B introuvable : {path}").format(path=folder_b))
                return None
            if _same_dir(folder_a, folder_b):
                self._say("WARN", self.tr("A et B sont le même dossier : recherche dans A seulement."))
                folder_b = None
        protect_a = self.chk_protect_a.isChecked()
        protect_b = self.chk_protect_b.isChecked() and folder_b is not None
        if protect_a and folder_b is None:
            self._say("WARN", self.tr("A est protégé et B est vide : aucun fichier ne sera proposé à la suppression."))
        elif protect_a and protect_b:
            self._say("WARN", self.tr("A et B sont protégés : aucun fichier ne sera proposé à la suppression."))
        detection = (self.chk_exact.isChecked() or self.chk_similar.isChecked()
                     or self.chk_live.isChecked()
                     or (self.chk_modified.isChecked() and folder_b is not None))
        if not detection:
            self._say("ERR", self.tr(
                "Cochez au moins une détection : doublons exacts, images similaires, Live Photos ou "
                "fichiers modifiés (avec un dossier B)."))
            return None
        ffprobe = None
        if self.chk_live.isChecked():
            try:
                ffprobe = binaries.resolve("ffprobe").path
            except Exception:                                  # noqa: BLE001 - détection défaillante : sans durée
                ffprobe = None
        return ScanOptions(
            folder_a=folder_a, folder_b=folder_b, protect_a=protect_a, protect_b=protect_b,
            recursive=self.chk_recursive.isChecked(), media_only=self.chk_media.isChecked(),
            skip_hidden=self.chk_hidden.isChecked(), similar=self.chk_similar.isChecked(),
            tolerance=int(self.cmb_tolerance.currentData() or 3),
            strategy=strategy_from_key(self.cmb_strategy.currentData()),
            exact=self.chk_exact.isChecked(), find_modified=self.chk_modified.isChecked(),
            live=self.chk_live.isChecked(), live_max_seconds=float(self.cmb_live_max.currentData()),
            live_drop_video=self.chk_live_drop.isChecked(), ffprobe=ffprobe,
            min_size=self.spin_min_size.value() * 1024,
        )

    def on_run(self) -> None:
        """Bouton « Démarrer l'analyse »."""
        if self.is_busy():
            return
        options = self._collect_options()
        if options is None:
            return
        self._save_prefs()
        self._release_players()
        self._say("INFO", self.tr("Analyse en cours…"))
        worker = ScanWorker(options, self)
        self._dd_worker = worker
        progresses = [self.field_a.import_progress]
        if self.field_b.path().strip():
            progresses.append(self.field_b.import_progress)
        self.run_worker(worker, on_completed=self._on_scan_done,
                        on_failed=lambda msg: self._say(
                            "ERR", self.tr("Échec de l'analyse : {message}").format(message=msg)),
                        on_cancelled=lambda: self._say("WARN", self.tr("Analyse annulée.")),
                        lock_widgets=self._lockable(), import_progress=progresses,
                        # La barre du bas et celle des zones d'import lisent les mêmes
                        # valeurs, sans plafond à 90 %, et restent visibles au moins
                        # aussi longtemps que l'animation d'import minimale.
                        min_progress_ms=1000, progress_cap=None,
                        history_action="Analyse")
        self._show_subtab(1)                              # les résultats s'ouvrent au démarrage
        self._scroll_to_top()
        QTimer.singleShot(0, self._scroll_to_top)     # après le changement d'état des boutons

    def _on_scan_done(self, result: object) -> None:
        if not isinstance(result, ScanResult):
            return
        self._result = result
        self._scan_signature = self._options_signature()
        self._groups = result.groups
        self._scan_order = {id(g): number for number, g in enumerate(self._groups)}
        self._apply_sort()
        self._populate()
        if not self._groups:
            self._say("OK", self.tr("Aucun doublon trouvé."))

    # ── Arbre des résultats ───────────────────────────────────────────

    def _on_header_clicked(self, column: int) -> None:
        """Trie groupes et fichiers depuis l'en-tête, sans liste de tri intermédiaire."""
        if not 0 <= column < len(COLUMNS):
            return
        if column == self._sort_column:
            self._sort_order = (Qt.SortOrder.DescendingOrder
                                if self._sort_order == Qt.SortOrder.AscendingOrder
                                else Qt.SortOrder.AscendingOrder)
        else:
            self._sort_column = column
            # Les colonnes numériques ou de date sont plus utiles du plus grand au
            # plus petit ; Chemin et Côté se lisent d'abord dans l'ordre naturel.
            self._sort_order = (Qt.SortOrder.AscendingOrder
                                if column in (COL_PATH, COL_SIDE)
                                else Qt.SortOrder.DescendingOrder)
        if self._groups:
            self._apply_sort()
            self._populate()
        self._sync_sort_indicator()

    def _sync_sort_indicator(self) -> None:
        """Réapplique la flèche après la reconstruction du modèle par ``_populate``."""
        header = self.tree.header()
        if self._sort_column is None:
            header.setSortIndicatorShown(False)
            return
        header.setSortIndicatorShown(True)
        header.setSortIndicator(self._sort_column, self._sort_order)

    def _apply_sort(self) -> None:
        """Ordonne les groupes par agrégat et les fichiers par valeur de colonne."""
        if self._sort_column is None:
            self._groups.sort(key=lambda g: self._scan_order.get(id(g), 0))
            return
        column = self._sort_column
        reverse = self._sort_order == Qt.SortOrder.DescendingOrder
        groups, missing = self._split_dimension_rows(
            self._groups, lambda g: max((it.pixels for it in g.items), default=0)) \
            if column == COL_DIMENSIONS else (self._groups, [])
        groups.sort(key=lambda g: self._group_sort_key(g, column), reverse=reverse)
        self._groups[:] = groups + missing
        for group in self._groups:
            present, without = self._split_dimension_rows(
                group.items, lambda it: it.pixels) \
                if column == COL_DIMENSIONS else (group.items, [])
            present.sort(key=lambda it: self._item_sort_key(it, column), reverse=reverse)
            group.items[:] = present + without

    @staticmethod
    def _split_dimension_rows(rows: list, value) -> tuple[list, list]:
        """Sépare les lignes sans dimensions : elles restent en fin de liste."""
        present = [row for row in rows if value(row) > 0]
        missing = [row for row in rows if value(row) <= 0]
        return present, missing

    @staticmethod
    def _group_sort_key(group: Group, column: int):
        items = group.items
        if column == COL_PATH:
            return min((str(it.path).casefold() for it in items), default="")
        if column == COL_SIDE:
            return tuple(sorted({it.side for it in items}))
        if column == COL_SIZE:
            return group.total_size
        if column == COL_DATE:
            return max((it.mtime for it in items), default=0.0)
        if column == COL_DIMENSIONS:
            return max((it.pixels for it in items), default=0)
        return sum(1 for it in items if it.action == ACTION_DELETE)

    @staticmethod
    def _item_sort_key(item: FileItem, column: int):
        if column == COL_PATH:
            return str(item.path).casefold()
        if column == COL_SIDE:
            return item.side
        if column == COL_SIZE:
            return item.size
        if column == COL_DATE:
            return item.mtime
        if column == COL_DIMENSIONS:
            return item.pixels
        return 0 if item.action == ACTION_KEEP else 1

    def _append_group_items(self, g: Group, head: QStandardItem) -> None:
        """Construit les lignes des fichiers d'un groupe (à l'ouverture si l'arbre est grand)."""
        brushes = (QBrush(QColor(token("ok_bg"))), QBrush(QColor(token("err_bg"))))
        for it in g.items:
            self._append_item_row(g, head, it, brushes)

    def _append_item_row(self, g: Group, head: QStandardItem, it: FileItem,
                         brushes: tuple[QBrush, QBrush]) -> None:
        """Une ligne complète, couleur comprise : un groupe n'a pas besoin d'un second passage."""
        side = it.side + (self.tr(" · protégé") if it.protected else "")
        cells = [_cell(str(it.path)), _cell(side), _cell(format_size(it.size)),
                 _cell(format_timestamp(it.mtime, "%Y-%m-%d %H:%M")),
                 _cell(it.dimensions_text), _cell(ACTION_TEXT.get(it.action, it.action))]
        brush = brushes[0] if it.action == ACTION_KEEP else brushes[1]
        for cell in cells:
            cell.setBackground(brush)
        cells[0].setData(it, ROLE)
        cells[0].setToolTip(str(it.path))
        head.appendRow(cells)
        self._item_rows[it] = cells
        self._item_group[it] = g

    def _on_group_expanded(self, index: QModelIndex) -> None:
        """Charge les fichiers d'un groupe replié, une seule fois, à son ouverture."""
        if index.column() != 0:
            return
        g = index.data(ROLE)
        head = self._group_rows.get(g) if isinstance(g, Group) else None
        if head is None or head.rowCount() != 1:
            return
        first = head.child(0, 0)
        if first is None or first.data(ROLE) is not None:
            return                                   # déjà chargé (un vrai fichier porte ROLE)
        head.removeRow(0)
        self._row_queue.append((g, head, 0))
        self._load_more_rows()                      # première tranche tout de suite, le reste au timer

    def _load_more_rows(self) -> None:
        """Ajoute les fichiers par tranches : 3 000 lignes ne figent plus l'ouverture d'un groupe."""
        start = time.monotonic()
        brushes = (QBrush(QColor(token("ok_bg"))), QBrush(QColor(token("err_bg"))))
        added = 0
        while (self._row_queue and added < ROW_SLICE_FILES
               and time.monotonic() - start < EXPAND_SLICE_SECONDS):
            g, head, position = self._row_queue[0]
            end = min(len(g.items), position + ROW_SLICE_FILES - added)
            for it in g.items[position:end]:
                self._append_item_row(g, head, it, brushes)
            added += end - position
            if end >= len(g.items):
                self._row_queue.popleft()
            else:
                self._row_queue[0] = (g, head, end)
            self.tree.viewport().update()
        if self._row_queue:
            self._row_timer.start(0)

    def _populate(self) -> None:
        self._expand_timer.stop()
        self._search_timer.stop()
        self._row_timer.stop()
        self._row_queue.clear()
        self._expand_cursor = self._expand_total = 0
        self.tree.setUpdatesEnabled(False)
        self._tree_model.clear()
        self._tree_model.setHorizontalHeaderLabels(list(COLUMNS))
        self.tree.apply_default_widths()
        self._sync_sort_indicator()
        self._group_rows.clear()
        self._item_rows.clear()
        self._item_group.clear()
        lazy = (len(self._groups) > EAGER_GROUP_LIMIT
                or sum(len(g.items) for g in self._groups) > EAGER_FILE_LIMIT)
        brushes = (QBrush(QColor(token("ok_bg"))), QBrush(QColor(token("err_bg"))))
        for g in self._groups:
            head = _cell()
            head.setData(g, ROLE)
            self._tree_model.appendRow([head])          # les autres colonnes d'un groupe restent vides
            self.tree.setFirstColumnSpanned(self._tree_model.rowCount() - 1, QModelIndex(), True)
            self._group_rows[g] = head
            if lazy:
                head.appendRow([_cell()])               # chevron, contenu chargé à l'ouverture
            else:
                self._append_group_items(g, head)
            self._refresh_group(g, update_view=False, brushes=brushes)
        if not lazy:
            self.tree.expandAll()
        self.tree.setUpdatesEnabled(True)
        self.tree.viewport().update()
        self._apply_filter()
        self._update_stats()
        self._on_selection_changed()
        self._update_action_states()

    def _update_action_states(self, *_args: object) -> None:
        """N'allume que les actions qui ont réellement quelque chose à traiter."""
        busy = self.is_busy()
        if hasattr(self, "btn_swap"):
            self._update_swap_enabled()
        self.btn_apply.setEnabled(not busy and bool(plan_deletions(self._groups)))
        self.btn_export.setEnabled(not busy and bool(self._groups))
        self.btn_undo.setEnabled(not busy)
        self.btn_expand.setEnabled(bool(self._groups))
        self.btn_collapse.setEnabled(bool(self._groups))
        self.btn_focus.setEnabled(bool(self._groups))
        if not self._groups and self._focus_mode:
            self._set_focus_mode(False)
        objects = self._selected_objects()
        selected = bool(objects) and not busy
        # Chaque correction s'allume exactement quand son action peut aboutir : un
        # bouton fantôme évite un refus qui ne s'écrirait que dans le journal caché.
        selected_files = [obj for obj in objects if isinstance(obj, FileItem)]
        groups = self._by_group(self._selected_items())
        can_delete_all = any(not item.protected for group in groups for item in group.items)
        states = {
            QUICK_KEYS["keep"]: selected,
            QUICK_KEYS["delete"]: selected,
            QUICK_KEYS["delete_all"]: selected and can_delete_all,
            QUICK_KEYS["keep_only"]: selected and len(selected_files) == 1,
            QUICK_KEYS["auto"]: selected,
        }
        for quick, button in getattr(self, "_quick_keys", {}).items():
            set_action_available(button, states.get(quick, False))
        # Sans sélection, la lettre redevient une lettre pour la recherche de l'arbre.
        self.tree.set_quick_actions_enabled(selected)

    def _refresh_group(self, g: Group, *, update_view: bool = True,
                       brushes: tuple[QBrush, QBrush] | None = None) -> None:
        head = self._group_rows.get(g)
        if head is None:
            return
        kind = KIND_TEXT.get(g.kind, KIND_LABELS.get(g.kind, g.kind))
        head.setText(self.tr("Groupe {id} · {kind} · {count} fichiers · gain : {gain}").format(
            id=g.id, kind=kind, count=len(g.items), gain=format_size(g.reclaimable)))
        if brushes is None:
            brushes = (QBrush(QColor(token("ok_bg"))), QBrush(QColor(token("err_bg"))))
        ok_brush, err_brush = brushes
        for it in g.items:
            cells = self._item_rows.get(it)
            if not cells:
                continue
            cells[1].setText(it.side + (self.tr(" · protégé") if it.protected else ""))
            cells[5].setText(ACTION_TEXT.get(it.action, it.action))
            brush = ok_brush if it.action == ACTION_KEEP else err_brush
            for cell in cells:
                cell.setBackground(brush)
        # La bande d'indentation est peinte par la vue, hors des cellules : elle doit
        # suivre tout de suite un passage de Garder à Supprimer (sinon elle reste à
        # l'ancienne couleur jusqu'au prochain défilement).
        if update_view:
            self.tree.viewport().update()

    def _refresh_colors(self, _name: str = "") -> None:
        zoom = ThemeManager.instance().zoom()
        if zoom != self._layout_zoom:
            self._layout_zoom = zoom
            self.tree.apply_default_widths()
        brushes = (QBrush(QColor(token("ok_bg"))), QBrush(QColor(token("err_bg"))))
        for g in self._groups:
            self._refresh_group(g, update_view=False, brushes=brushes)
        self.tree.viewport().update()      # la barre de sélection suit le nouvel accent

    def _update_stats(self) -> None:
        files, count, gain = totals(self._groups)
        if self._result is None:
            self.lbl_stats.setText(self.tr("Aucune analyse effectuée."))
            return
        text = self.tr(
            "{scanned} fichier(s) analysé(s) · {count} groupe(s) · {files} fichier(s) concerné(s) · "
            "gain libérable : {gain}").format(scanned=self._result.stats.scanned, count=count, files=files,
                                               gain=format_size(gain))
        if self._result.stats.small_skipped:
            text += self.tr(" · {count} fichier(s) ignoré(s) (taille)").format(
                count=self._result.stats.small_skipped)
        if self._scan_signature is not None and self._options_signature() != self._scan_signature:
            text += self.tr(" · résultats obsolètes : relancez l'analyse")
        visible = sum(1 for row in range(len(self._groups))
                      if not self.tree.isRowHidden(row, QModelIndex()))
        if visible != len(self._groups):
            text += self.tr(" · {visible} groupe(s) affiché(s)").format(visible=visible)
        self.lbl_stats.setText(text)

    def _expand_all_groups(self) -> None:
        """Déplie tous les groupes par tranches : 1 500 groupes ne figent plus la fenêtre."""
        self._expand_timer.stop()
        self._expand_total = self._tree_model.rowCount()
        self._expand_cursor = 0
        self._expand_next_slice()

    def _expand_next_slice(self) -> None:
        """Une tranche courte, puis la suivante après le retour à la boucle Qt."""
        start = time.monotonic()
        processed = 0
        while (self._expand_cursor < self._expand_total
               and processed < EXPAND_SLICE_GROUPS
               and time.monotonic() - start < EXPAND_SLICE_SECONDS):
            row = self._expand_cursor
            self._expand_cursor += 1
            processed += 1
            if not self.tree.isRowHidden(row, QModelIndex()):
                self.tree.expand(self._tree_model.index(row, 0))
        if self._expand_cursor < self._expand_total:
            self._expand_timer.start(0)

    def _collapse_all_groups(self) -> None:
        """Replie tous les groupes pour retrouver une vue d'ensemble."""
        self._expand_timer.stop()
        self._expand_cursor = self._expand_total = 0
        self.tree.setUpdatesEnabled(False)
        try:
            self.tree.collapseAll()
        finally:
            self.tree.setUpdatesEnabled(True)

    def _on_search_text_changed(self, _text: str) -> None:
        """Sur une grande liste, filtre après une pause : chaque frappe ne parcourt plus tout."""
        self._search_timer.stop()
        if len(self._groups) <= EAGER_GROUP_LIMIT:
            self._apply_filter()
        else:
            self._search_timer.start()

    def _apply_filter(self) -> None:
        mode = self.cmb_filter.currentIndex()
        wanted = FILTER_KINDS.get(mode)
        query = self.edit_search.text().strip().casefold()
        for row, g in enumerate(self._groups):
            if wanted is not None:
                hidden = g.kind != wanted
            elif mode == len(FILTERS) - 1:
                hidden = not g.to_delete()
            else:
                hidden = False
            if not hidden and query:
                hidden = not any(query in str(it.path).casefold() for it in g.items)
            self.tree.setRowHidden(row, QModelIndex(), hidden)
        self._update_stats()

    # ── Sélection, aperçu, comparaison ────────────────────────────────

    def _selected_objects(self) -> list[object]:
        return [idx.data(ROLE) for idx in self.tree.selectionModel().selectedRows(0)]

    def _selected_items(self) -> list[FileItem]:
        """Fichiers sélectionnés ; une ligne de groupe compte pour tous ses fichiers."""
        out: list[FileItem] = []
        for obj in self._selected_objects():
            members = obj.items if isinstance(obj, Group) else [obj] if isinstance(obj, FileItem) else []
            for it in members:
                if it not in out:
                    out.append(it)
        return out

    def _by_group(self, items: list[FileItem]) -> dict[Group, list[FileItem]]:
        grouped: dict[Group, list[FileItem]] = {}
        for it in items:
            g = self._item_group.get(it)
            if g is not None:
                grouped.setdefault(g, []).append(it)
        return grouped

    def _describe(self, it: FileItem) -> str:
        g = self._item_group.get(it)
        side = self.tr("Côté {side}").format(side=it.side)
        if it.protected:
            side += self.tr(" (protégé)")
        lines = [it.name, str(it.path), side,
                 self.tr("Taille : {size}").format(size=format_size(it.size)),
                 self.tr("Modifié : {date}").format(date=format_timestamp(it.mtime))]
        if it.dimensions_text:
            lines.append(self.tr("Dimensions : {dimensions}").format(dimensions=it.dimensions_text))
        if it.duration is not None:
            lines.append(self.tr("Durée : {seconds} s").format(seconds=f"{it.duration:.1f}"))
        if it.digest:
            lines.append(self.tr("Empreinte : {digest}…").format(digest=it.digest[:16]))
        lines.append(self.tr("Action : {action}").format(
            action=ACTION_TEXT.get(it.action, it.action)))
        if g is not None:
            lines.append(self.tr("Groupe {id} ({kind})").format(
                id=g.id, kind=KIND_TEXT.get(g.kind, KIND_LABELS.get(g.kind, g.kind))))
        return "\n".join(lines)

    def _on_selection_changed(self) -> None:
        objs = self._selected_objects()
        files = [o for o in objs if isinstance(o, FileItem)]
        groups = [o for o in objs if isinstance(o, Group)]
        self.box_b.setVisible(False)
        self.open_a.set_path(None)
        self.open_b.set_path(None)
        two_files = (len(files) == 2 and not groups
                     and self._item_group.get(files[0]) is self._item_group.get(files[1]))
        if not two_files:
            self.preview_b.release()                      # l'aperçu caché ne doit ni jouer ni garder le fichier ouvert
        if len(files) == 1 and not groups:
            self._show_preview(self.preview_a, files[0].path)
            self.open_a.set_path(files[0].path)
            self.caption_a.setText(self._describe(files[0]))
        elif two_files:
            self.box_b.setVisible(True)
            self._show_preview(self.preview_a, files[0].path)
            self._show_preview(self.preview_b, files[1].path)
            self.open_a.set_path(files[0].path)
            self.open_b.set_path(files[1].path)
            self.caption_a.setText(self._describe(files[0]))
            self.caption_b.setText(self._describe(files[1]))
        elif len(groups) == 1 and not files:
            g = groups[0]
            self.preview_a.show_text(self.tr("Groupe {id}").format(id=g.id))
            self.caption_a.setText(self.tr("{count} fichiers · {kind}\nTaille totale : {size}\n"
                                           "Gain libérable : {gain}").format(
                count=len(g.items), kind=KIND_TEXT.get(g.kind, KIND_LABELS.get(g.kind, g.kind)),
                size=format_size(g.total_size), gain=format_size(g.reclaimable)))
        elif objs:
            self.preview_a.show_text(self.tr(
                "Sélectionnez un fichier, ou deux fichiers du même groupe pour les comparer."))
            self.caption_a.setText(self.tr("{count} fichier(s) sélectionné(s)").format(
                count=len(self._selected_items())))
        else:
            self.preview_a.clear()
            self.caption_a.setText("")
        # La légende s'adapte à la longueur du chemin et à la taille de police :
        # une hauteur fixe rognait les dernières lignes à 125 % ou 150 %.
        self._fit_captions()
        for caption in (self.caption_a, self.caption_b):
            text = caption.text()
            caption.setToolTip(plain_tooltip(text) if text else "")
        # Une ligne qui vient d'être sélectionnée rend les corrections manuelles utilisables.
        # Sans cette remise à jour, les boutons restaient désactivés après un clic dans l'arbre
        # (seuls un scan ou une action précédente les réactivaient).
        if hasattr(self, "btn_apply"):
            self._update_action_states()

    @staticmethod
    def _show_preview(preview: MediaPreview, path: Path) -> None:
        """Ne relance pas le chargement de l'aperçu quand c'est déjà le fichier affiché."""
        if preview.current_path() == path:
            return
        preview.show_file(path)

    def _caption_height(self, caption: QLabel, width: int) -> int:
        """Hauteur nécessaire pour afficher toute la légende à cette largeur."""
        base = scaled(self.CAPTION_HEIGHT)
        text = caption.text()
        if not text:
            return base
        metrics = caption.fontMetrics()
        margins = caption.contentsMargins()
        available = max(1, width - margins.left() - margins.right())
        flags = int(Qt.TextFlag.TextWordWrap | Qt.TextFlag.TextWrapAnywhere)
        rect = metrics.boundingRect(QRect(0, 0, available, 100000), flags, text)
        needed = rect.height() + margins.top() + margins.bottom() + scaled(4)
        return max(base, needed)

    def _fit_captions(self) -> None:
        """Ajuste la hauteur des deux légendes, sans jamais couper le texte."""
        for caption in (getattr(self, "caption_a", None), getattr(self, "caption_b", None)):
            if caption is None:
                continue
            width = caption.width()
            if width < 20:
                width = scaled(180)                 # avant le premier affichage
            height = self._caption_height(caption, width)
            if caption.height() != height:
                caption.setFixedHeight(height)

    def _on_double_click(self, index: QModelIndex) -> None:
        obj = index.siblingAtColumn(0).data(ROLE)
        if isinstance(obj, FileItem):
            if MediaPreview.is_playable(obj.path):
                for preview in (self.preview_a, self.preview_b):      # audio/vidéo : lecture intégrée, sans application externe
                    if preview.can_play() and preview.current_path() == obj.path:
                        preview.toggle_playback()
                        return
            # Un type inconnu (.exe, .bat, .lnk, .desktop, script…) n'est jamais lancé : le gestionnaire du
            # système l'exécuterait. On montre alors seulement le dossier qui le contient (AZ-006).
            target = obj.path if obj.path.suffix.lower() in OPENABLE_EXTS and obj.path.is_file() else obj.path.parent
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(target))):
                self._say("WARN", self.tr("Impossible d'ouvrir : {path}").format(path=target))
        elif isinstance(obj, Group):
            self.tree.setExpanded(index.siblingAtColumn(0), not self.tree.isExpanded(index.siblingAtColumn(0)))

    # ── Corrections manuelles ─────────────────────────────────────────

    def _after_change(self, groups: set[Group] | list[Group]) -> None:
        for g in groups:
            self._refresh_group(g)
        self._apply_filter()
        self._update_stats()
        self._on_selection_changed()
        self._update_action_states()

    def _set_action(self, action: str) -> None:
        if self.is_busy() or not self._groups:
            return
        changed: list[Group] = []
        for g, items in self._by_group(self._selected_items()).items():
            ok, message = set_actions(g, items, action)
            if ok:
                changed.append(g)
            else:
                self._say("WARN", message)
        self._after_change(changed)

    def _delete_all(self) -> None:
        """Bouton « Tout supprimer » : propose tous les fichiers des groupes sélectionnés.

        Une ligne de groupe compte pour tout le groupe ; un fichier sélectionné fait
        traiter tout son groupe. Les fichiers des dossiers protégés restent gardés.
        Seules les actions sont modifiées : rien n'est supprimé avant « Appliquer les
        modifications », qui demande alors confirmation (et signale les groupes dont plus
        aucun fichier ne serait conservé).
        """
        if self.is_busy() or not self._groups:
            return
        groups = list(self._by_group(self._selected_items()))
        if not groups:
            self._say("WARN", self.tr(
                "Sélectionnez un groupe (ou un fichier de ce groupe) pour tout y supprimer."))
            return
        targets = [it for g in groups for it in g.items if not it.protected]
        if not targets:
            self._say("WARN", self.tr(
                "Aucun fichier à supprimer : les fichiers de ce groupe sont protégés."))
            return
        changed: list[Group] = []
        for g in groups:
            items = [it for it in g.items if not it.protected]
            if items and set_actions(g, items, ACTION_DELETE)[0]:
                changed.append(g)
        self._after_change(changed)
        message = self.tr("{count} fichier(s) proposé(s) à la suppression dans {groups} groupe(s).").format(
            count=len(targets), groups=len(groups))
        protected = sum(1 for g in groups for it in g.items if it.protected)
        if protected:
            message += " " + self.tr("{count} fichier(s) protégé(s) conservé(s).").format(count=protected)
        self._say("INFO", message)

    def _toggle_selection(self) -> None:
        if self.is_busy() or not self._groups:
            return
        changed: list[Group] = []
        for g, items in self._by_group(self._selected_items()).items():
            target = ACTION_DELETE if items[0].action == ACTION_KEEP else ACTION_KEEP
            ok, message = set_actions(g, items, target)
            if ok:
                changed.append(g)
            else:
                self._say("WARN", message)
        self._after_change(changed)

    def _keep_only_selected(self) -> None:
        if self.is_busy():
            return
        items = [o for o in self._selected_objects() if isinstance(o, FileItem)]
        if len(items) != 1:
            self._say("WARN", self.tr(
                "Sélectionnez un seul fichier pour « Garder uniquement celui-ci »."))
            return
        g = self._item_group[items[0]]
        ok, message = keep_only(g, items[0])
        self._say("INFO" if ok else "WARN", message)
        self._after_change([g] if ok else [])

    def _auto_selection(self) -> None:
        if self.is_busy() or not self._groups:
            return
        strategy = strategy_from_key(self.cmb_strategy.currentData())
        changed = []
        for g, items in self._by_group(self._selected_items()).items():
            resolve_selection(g, items, strategy, self.chk_live_drop.isChecked() and self.chk_live.isChecked())
            changed.append(g)
        self._after_change(changed)

    # ── Application ───────────────────────────────────────────────────

    def _ask(self, title: str, text: str, danger: bool = False) -> bool:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning if danger else QMessageBox.Icon.Question)
        box.setWindowTitle(title)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(text)
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        box.setDefaultButton(QMessageBox.StandardButton.No)
        accepted = box.exec() == QMessageBox.StandardButton.Yes
        box.deleteLater()
        return accepted

    def _quarantine_preflight(self, parent: Path) -> str | None:
        """Raison de refuser le dossier de quarantaine avant de lancer l'application."""
        try:
            candidate = Path(os.path.abspath(str(parent)))
        except (OSError, ValueError) as exc:
            return self.tr("Dossier de quarantaine invalide : {path} ({error})").format(
                path=parent, error=exc)
        probe = candidate
        while not os.path.lexists(probe) and probe != probe.parent:
            probe = probe.parent
        if not probe.is_dir():
            return self.tr("Le dossier de quarantaine n'est pas un dossier : {path}").format(path=probe)
        if not os.access(probe, os.W_OK | os.X_OK):
            return self.tr("Le dossier de quarantaine n'est pas accessible en écriture : {path}").format(
                path=probe)
        return None

    def _on_apply(self) -> None:
        """Bouton « Appliquer les modifications »."""
        if self.is_busy():
            return
        plan = plan_deletions(self._groups)
        if not plan:
            self._say("INFO", self.tr("Aucun fichier proposé à la suppression."))
            return
        count, size = len(plan), sum(it.size for _, it in plan)
        # Un groupe dont tous les fichiers sont proposés ne doit pas passer inaperçu.
        keeperless = [g for g in self._groups if g.to_delete() and not g.kept()]
        warning = ""
        if keeperless:
            warning = self.tr(
                "Aucun fichier ne sera conservé dans {groups} groupe(s) ({files} fichier(s)).\n"
                "Tous les fichiers de ces groupes seront supprimés.\n\n").format(
                    groups=len(keeperless), files=sum(len(g.to_delete()) for g in keeperless))
        stale = (self._scan_signature is not None
                 and self._options_signature() != self._scan_signature)
        if stale:
            warning += self.tr(
                "Les options ou dossiers ont changé depuis l'analyse : relancez l'analyse pour des "
                "résultats à jour.\n\n")
        mode = self.cmb_mode.currentData()
        quarantine_parent: Path | None = None
        if mode == MODE_QUARANTINE:
            text = self.field_quarantine.path().strip()
            if not text and self._result is not None and self._result.options is not None:
                text = str(default_quarantine_parent(self._result.options.folder_a))
            if not text:
                self._say("ERR", self.tr("Choisissez le dossier de quarantaine."))
                return
            quarantine_parent = Path(text)
            problem = self._quarantine_preflight(quarantine_parent)
            if problem is not None:
                self._say("ERR", problem)
                return
            question = self.tr(
                "{count} fichier(s) ({size}) vont être déplacés dans un dossier « Quarantaine_… » "
                "créé dans :\n{folder}\n\nL'opération est réversible grâce au journal.csv.").format(
                    count=count, size=format_size(size), folder=quarantine_parent)
            if self._result is not None and self._result.options is not None:
                root_paths = [Path(self._result.options.folder_a)]
                if self._result.options.folder_b is not None:
                    root_paths.append(Path(self._result.options.folder_b))
                for root in root_paths:
                    if _is_inside(quarantine_parent, root):
                        question += self.tr(
                            "\n\nAttention : la quarantaine sera créée à l'intérieur du dossier analysé "
                            "« {path} ».").format(path=root)
                        break
        elif mode == MODE_TRASH:
            question = self.tr(
                "{count} fichier(s) ({size}) vont être envoyés à la corbeille du système.").format(
                    count=count, size=format_size(size))
        else:
            question = self.tr(
                "{count} fichier(s) ({size}) vont être supprimés DÉFINITIVEMENT.\n"
                "Cette opération est irréversible.").format(count=count, size=format_size(size))
        title = self.tr("Aucun fichier conservé") if keeperless else self.tr("Appliquer les modifications")
        if not self._ask(title, warning + question + "\n\n" + self.tr("Continuer ?"),
                         danger=mode == MODE_DELETE or bool(keeperless) or stale):
            return
        if mode == MODE_DELETE and not self._ask(
                self.tr("Dernière confirmation"),
                self.tr("Supprimer définitivement {count} fichier(s) sans passer par la corbeille ?").format(
                    count=count), danger=True):
            return
        self._save_prefs()
        options = ApplyOptions(mode=mode, quarantine_parent=quarantine_parent,
                               remove_empty_dirs=self.chk_empty_dirs.isChecked(),
                               tolerance=int(self.cmb_tolerance.currentData() or 3),
                               allow_keeperless=bool(keeperless))
        self._release_players()                              # un fichier lu reste ouvert : Windows refuserait de le supprimer
        worker = ApplyWorker(self._groups, options, self)
        self._dd_worker = worker
        self.run_worker(worker, on_completed=lambda r: self._after_apply(r if isinstance(r, ApplyReport) else None),
                        on_failed=lambda msg: self._say(
                            "ERR", self.tr("Échec de l'application : {message}").format(message=msg)),
                        on_cancelled=lambda: self._after_apply(worker.report),
                        lock_widgets=self._lockable(), history_action="Application")

    def _after_apply(self, report: ApplyReport | None) -> None:
        if report is None:
            return
        done = set(report.done)
        if done:
            for g in self._groups:
                g.items = [i for i in g.items if i not in done]
            self._groups = [g for g in self._groups if len(g.items) >= 2]
            self._populate()
        if report.journal is not None:
            self._last_journal = report.journal
            self._say("OK", self.tr("Journal de quarantaine : {path}").format(path=report.journal))
        if report.removed_dirs:
            self._say("INFO", self.tr("{count} dossier(s) vidé(s) supprimé(s).").format(
                count=report.removed_dirs))
        if report.skipped or report.errors:
            self._say("WARN", self.tr(
                "{skipped} fichier(s) ignoré(s) par sécurité, {errors} erreur(s) : consultez le journal.")
                .format(skipped=len(report.skipped), errors=report.errors))
        if report.mode == MODE_DELETE:
            self._say("INFO", self.tr(
                "Libéré : {size}. Relancez une analyse pour actualiser les résultats.").format(
                    size=format_size(report.freed)))
        elif report.mode == MODE_TRASH:
            self._say("INFO", self.tr(
                "Envoyé à la corbeille : {size} (pas encore libéré). "
                "Relancez une analyse pour actualiser les résultats.").format(
                    size=format_size(report.quarantined)))
        else:
            self._say("INFO", self.tr(
                "Déplacé en quarantaine : {size} (pas encore libéré). "
                "Relancez une analyse pour actualiser les résultats.").format(
                    size=format_size(report.quarantined)))

    # ── Annulation d'une application ──────────────────────────────────

    def _on_undo(self) -> None:
        """Bouton « Annuler une application… »."""
        if self.is_busy():
            return
        start = str(self._last_journal.parent if self._last_journal else
                    Preferences.instance().get("last_dir", "") or "")
        path = choose_file(self, self.tr("Choisir le journal d'une quarantaine"), start,
                           self.tr("Journal (journal.csv);;Fichiers CSV (*.csv)"))
        if not path:
            return
        journal = Path(path)
        allow_foreign = False
        if not journal_is_trusted(journal):
            # Journal importé, venu d'une autre machine, ou métadonnées non authentiques :
            # ses chemins de destination ne sont pas vérifiables. Texte brut : le journal
            # peut contenir des noms de fichiers hostiles.
            if not self._ask(
                    self.tr("Journal non vérifiable"),
                    self.tr("Ce journal ne contient pas la liste des dossiers analysés (journal importé ou antérieur).\n\n"
                            "La restauration déplacera des fichiers vers les emplacements qu'il indique. "
                            "Ne continuez que si vous faites entièrement confiance à ce journal.\n\nRestaurer ?"),
                    danger=True):
                self._say("WARN", self.tr("Restauration annulée : journal non vérifiable."))
                return
            allow_foreign = True
        self._release_players()
        worker = UndoWorker(journal, self, allow_foreign=allow_foreign)
        self._dd_worker = worker
        self.run_worker(worker, on_completed=lambda _r: self._say(
                            "INFO", self.tr(
                                "Restauration terminée. Relancez une analyse pour actualiser les résultats.")),
                        on_failed=lambda msg: self._say(
                            "ERR", self.tr("Échec de la restauration : {message}").format(message=msg)),
                        on_cancelled=lambda: self._say("WARN", self.tr("Restauration interrompue.")),
                        lock_widgets=self._lockable(), history_action="Annulation")

    # ── Export ────────────────────────────────────────────────────────

    def _on_export(self) -> None:
        """Bouton « Exporter le rapport… »."""
        if self.is_busy():
            return
        if not self._groups:
            self._say("INFO", self.tr("Aucun résultat à exporter : lancez d'abord une analyse."))
            return
        start = str(Path(str(Preferences.instance().get("last_dir", "") or "")) / "rapport_doublons.csv")
        path = choose_save_file(self, self.tr("Exporter le rapport"), start,
                                self.tr("Fichiers CSV (*.csv)"))
        if not path:
            return
        try:
            rows = export_report(self._groups, Path(path))
        except (OSError, ValueError, UnicodeError, csv.Error) as exc:
            self._say("ERR", self.tr("Export impossible : {error}").format(error=exc))
            return
        self._say("OK", self.tr("Rapport exporté ({rows} ligne(s)) : {path}").format(
            rows=rows, path=path))
