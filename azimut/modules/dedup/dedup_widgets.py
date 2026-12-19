"""Constantes, arbres, orbes et pages compactes de la fenêtre Dedup."""
from __future__ import annotations

import math
from pathlib import Path
from PySide6.QtCore import QCoreApplication, QEasingCurve, QEvent, QPointF, QRectF, QSize, QT_TRANSLATE_NOOP, Qt, QVariantAnimation, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen, QStandardItem
from PySide6.QtWidgets import QAbstractButton, QScrollArea, QSizePolicy, QStyle, QStyledItemDelegate, QStyleOptionViewItem, QTreeView, QWidget
from azimut.core.fsutil import path_key
from azimut.modules.dedup.actions import MODE_DELETE, MODE_QUARANTINE, MODE_TRASH
from azimut.modules.dedup.engine import MEDIA_EXTS
from azimut.modules.dedup.livephoto import DEFAULT_MAX_SECONDS
from azimut.modules.dedup.model import ACTION_DELETE, ACTION_KEEP, KIND_EXACT, KIND_LIVE, KIND_MODIFIED, KIND_SIMILAR, Strategy
from azimut.ui.selection import attach_row_marker, paint_row_markers
from azimut.ui.theme import ThemeManager, accent_ink, connect_theme, scaled, token
from azimut.ui.widgets import PathDropZone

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
COLUMNS = (
    QT_TRANSLATE_NOOP("DedupWindow", "Chemin"),
    QT_TRANSLATE_NOOP("DedupWindow", "Côté"),
    QT_TRANSLATE_NOOP("DedupWindow", "Taille"),
    QT_TRANSLATE_NOOP("DedupWindow", "Date"),
    QT_TRANSLATE_NOOP("DedupWindow", "Dimensions"),
    QT_TRANSLATE_NOOP("DedupWindow", "Action"),
)
COL_PATH, COL_SIDE, COL_SIZE, COL_DATE, COL_DIMENSIONS, COL_ACTION = range(len(COLUMNS))
TOLERANCES = ((QT_TRANSLATE_NOOP("DedupWindow", "Strict (1)"), 1),
              (QT_TRANSLATE_NOOP("DedupWindow", "Équilibré (3)"), 3),
              (QT_TRANSLATE_NOOP("DedupWindow", "Large (5)"), 5),
              (QT_TRANSLATE_NOOP("DedupWindow", "Très large (7)"), 7))
FILTERS = (
    QT_TRANSLATE_NOOP("DedupWindow", "Tous"),
    QT_TRANSLATE_NOOP("DedupWindow", "Doublons exacts"),
    QT_TRANSLATE_NOOP("DedupWindow", "Images similaires"),
    QT_TRANSLATE_NOOP("DedupWindow", "Live Photos"),
    QT_TRANSLATE_NOOP("DedupWindow", "Même chemin, contenu différent"),
    QT_TRANSLATE_NOOP("DedupWindow", "Proposés à la suppression"),
)
FILTER_KINDS = {1: KIND_EXACT, 2: KIND_SIMILAR, 3: KIND_LIVE, 4: KIND_MODIFIED}
KIND_TEXT = {
    KIND_EXACT: QT_TRANSLATE_NOOP("DedupWindow", "doublons exacts"),
    KIND_SIMILAR: QT_TRANSLATE_NOOP("DedupWindow", "images similaires"),
    KIND_MODIFIED: QT_TRANSLATE_NOOP("DedupWindow", "même chemin, contenu différent"),
    KIND_LIVE: QT_TRANSLATE_NOOP("DedupWindow", "Live Photo (photo + vidéo)"),
}
ACTION_TEXT = {
    ACTION_KEEP: QT_TRANSLATE_NOOP("DedupWindow", "Garder"),
    ACTION_DELETE: QT_TRANSLATE_NOOP("DedupWindow", "Supprimer"),
}
STRATEGY_TEXT = {
    Strategy.A_FIRST: QT_TRANSLATE_NOOP("DedupWindow", "A prioritaire"),
    Strategy.B_FIRST: QT_TRANSLATE_NOOP("DedupWindow", "B prioritaire"),
    Strategy.OLDEST: QT_TRANSLATE_NOOP("DedupWindow", "Le plus ancien"),
    Strategy.NEWEST: QT_TRANSLATE_NOOP("DedupWindow", "Le plus récent"),
    Strategy.BEST_QUALITY: QT_TRANSLATE_NOOP("DedupWindow", "Meilleure qualité (résolution, taille)"),
    Strategy.CLEANEST_NAME: QT_TRANSLATE_NOOP("DedupWindow", "Nom le plus propre (sans « copie », « (1) »)"),
    Strategy.SHORTEST_PATH: QT_TRANSLATE_NOOP("DedupWindow", "Chemin le plus court"),
}
LIVE_DURATIONS = ((QT_TRANSLATE_NOOP("DedupWindow", "3 s (strict)"), 3.0),
                  (QT_TRANSLATE_NOOP("DedupWindow", "5 s (équilibré)"), DEFAULT_MAX_SECONDS),
                  (QT_TRANSLATE_NOOP("DedupWindow", "10 s (large)"), 10.0))
MODE_LABELS = {
    MODE_QUARANTINE: QT_TRANSLATE_NOOP("DedupWindow", "Quarantaine (réversible, par défaut)"),
    MODE_TRASH: QT_TRANSLATE_NOOP("DedupWindow", "Corbeille système"),
    MODE_DELETE: QT_TRANSLATE_NOOP("DedupWindow", "Suppression définitive"),
}
HINT_DOUBLE = QT_TRANSLATE_NOOP(
    "DedupWindow",
    "A est la référence et reste protégé par défaut : seuls les fichiers de B "
    "sont proposés à la suppression. Cliquez sur le cadenas de A pour changer cela.")


def _translate_label(text: str) -> str:
    """Traduit un libellé extrait par ``QT_TRANSLATE_NOOP`` au moment de l'affichage."""
    return QCoreApplication.translate("DedupWindow", text)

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
        return path_key(a, resolve=True) == path_key(b, resolve=True)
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


