"""Infobulle d'aide d'un outil, posée dans la fenêtre comme la note personnelle.

Le bouton « Aide » d'un module n'ouvre plus de boîte de dialogue : la carte naît
au-dessus de son bouton, reste devant le contenu jusqu'à sa fermeture et se referme
par sa croix ou par un nouveau clic sur « Aide ». Elle reprend la matière, le geste
et les couleurs de la notification permanente d'Azimut (``PersistentNotification``).
"""
from __future__ import annotations

from typing import Callable, Sequence

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from azimut.ui import icons
from azimut.ui import neumorphism as neu
from azimut.ui.notification import PersistentNotification
from azimut.ui.theme import ThemeManager, accent_ink, token


class HelpPopover(PersistentNotification):
    """Aide d'un outil en carte flottante, ancrée sous son bouton « Aide »."""

    WIDTH = 460
    LIST_MAX_HEIGHT = 300
    ANCHOR_ALIGN = "right"
    ANCHOR_VERTICAL = "below"

    def __init__(
        self,
        parent: QWidget,
        *,
        anchor: QWidget | None,
        icon_name: str,
        title: str,
        tagline: str,
        version: str,
        shortcuts_title: str,
        shortcuts: Sequence[tuple[str, str]],
    ) -> None:
        self._icon_name = icon_name or "info"
        self._version_text = version
        self._shortcuts_title_text = shortcuts_title
        self._shortcuts = list(shortcuts)
        self._version_label: QLabel | None = None
        self._shortcuts_title: QLabel | None = None
        self._scroll: QScrollArea | None = None
        self._list_body: QWidget | None = None
        self._grid: QGridLayout | None = None
        self._shortcut_rows: list[tuple[QLabel, QLabel]] = []
        self._tips_button: QPushButton | None = None
        super().__init__(parent, title, tagline, anchor=anchor)

    # ── Contenu (point d'extension de PersistentNotification) ───────────────
    def _add_extra_content(self, layout: QVBoxLayout) -> None:
        self._version_label = QLabel(self._version_text, self._content)
        self._version_label.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self._version_label)

        self._shortcuts_title = QLabel(self._shortcuts_title_text, self._content)
        self._shortcuts_title.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self._shortcuts_title)

        self._list_body = QWidget(self._content)
        self._list_body.setObjectName("HelpShortcutsBody")
        self._list_body.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self._list_body.setAutoFillBackground(False)
        grid = QGridLayout(self._list_body)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(6)
        grid.setColumnStretch(1, 1)
        for row, (key, text) in enumerate(self._shortcuts):
            key_label = QLabel(key, self._list_body)
            key_label.setTextFormat(Qt.TextFormat.PlainText)
            key_label.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
            key_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
            desc_label = QLabel(text, self._list_body)
            desc_label.setTextFormat(Qt.TextFormat.PlainText)
            desc_label.setWordWrap(True)
            desc_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
            desc_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
            grid.addWidget(key_label, row, 0, Qt.AlignmentFlag.AlignTop)
            grid.addWidget(desc_label, row, 1, Qt.AlignmentFlag.AlignTop)
            self._shortcut_rows.append((key_label, desc_label))
        self._grid = grid

        self._scroll = QScrollArea(self._content)
        self._scroll.setObjectName("HelpShortcutsScroll")
        self._scroll.setWidgetResizable(False)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._scroll.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._scroll.viewport().setAutoFillBackground(False)
        self._scroll.setWidget(self._list_body)
        self._scroll.setStyleSheet(
            "QScrollArea#HelpShortcutsScroll { background: transparent; border: none; }"
            "QScrollArea#HelpShortcutsScroll > QWidget > QWidget { background: transparent; }")
        layout.addWidget(self._scroll)

    def set_tips_action(self, text: str, callback: Callable[[], None]) -> QPushButton:
        """Ajoute le bouton d'accès aux Conseils, sous la liste des raccourcis."""
        button = QPushButton(text, self._content)
        button.setObjectName("HelpTipsButton")
        button.setProperty("kind", "secondary")
        button.setAutoDefault(False)
        button.clicked.connect(lambda _checked=False: callback())
        layout = self._content.layout()
        if isinstance(layout, QVBoxLayout):
            layout.addWidget(button)
        self._tips_button = button
        self._restyle()
        return button

    # ── Style ────────────────────────────────────────────────────────────────
    def _font(self, pixels: float, weight: QFont.Weight = QFont.Weight.Normal) -> QFont:
        z = ThemeManager.instance().zoom()
        font = QFont(self.font())
        font.setPixelSize(max(9, round(pixels * z)))
        font.setWeight(weight)
        return font

    def _restyle(self, _name: str = "") -> None:
        super()._restyle(_name)
        z = ThemeManager.instance().zoom()
        icon_name = self._icon_name if icons.available(self._icon_name) else "info"
        icon_px = max(12, round(15 * z))
        if neu.is_active():
            ink = token("text")
            soft = token("muted")
            version_color, desc_color = soft, soft
            self._icon.setPixmap(icons.pixmap(icon_name, icon_px, ink))
            if self._tips_button is not None:
                self._tips_button.setStyleSheet(
                    f"QPushButton#HelpTipsButton {{ color: {ink}; }}")
        else:
            ink = accent_ink()
            color = QColor(ink)
            rgb = f"{color.red()}, {color.green()}, {color.blue()}"
            version_color = f"rgba({rgb}, 190)"
            desc_color = f"rgba({rgb}, 235)"
            self._icon.setPixmap(icons.pixmap(icon_name, icon_px, ink))
            if self._tips_button is not None:
                self._tips_button.setStyleSheet("")
        self._version_label.setFont(self._font(11.0))
        self._version_label.setStyleSheet(f"color: {version_color}; background: transparent;")
        self._shortcuts_title.setFont(self._font(12.5, QFont.Weight.DemiBold))
        self._shortcuts_title.setStyleSheet(f"color: {ink}; background: transparent;")
        key_font = self._font(12.0, QFont.Weight.DemiBold)
        desc_font = self._font(12.0)
        for key_label, desc_label in self._shortcut_rows:
            key_label.setFont(key_font)
            key_label.setStyleSheet(f"color: {ink}; background: transparent;")
            desc_label.setFont(desc_font)
            desc_label.setStyleSheet(f"color: {desc_color}; background: transparent;")
        self._place()

    # ── Géométrie (point d'extension de PersistentNotification) ─────────────
    def _prepare_card_width(self, _card_width: int) -> None:
        """Donne au corps des raccourcis la largeur de la carte et une hauteur bornée."""
        z = ThemeManager.instance().zoom()
        layout = self._content.layout()
        margins = layout.contentsMargins() if layout is not None else self._content.contentsMargins()
        reserve = max(10, round(12 * z))           # place de la barre de défilement éventuelle
        width = max(120, self.width() - margins.left() - margins.right() - reserve)
        self._list_body.setFixedWidth(width)
        height = self._grid.heightForWidth(width)
        if height <= 0:
            height = self._grid.sizeHint().height()
        height = max(24, int(height))
        max_height = round(self.LIST_MAX_HEIGHT * z)
        parent = self.parentWidget()
        if parent is not None:
            max_height = max(round(72 * z), min(max_height, parent.height() - round(230 * z)))
        self._list_body.resize(width, height)
        self._scroll.setFixedHeight(min(height, max_height))

    def close_immediately(self) -> None:
        """Referme la carte sans animation (navigation vers une autre page)."""
        self._finish_close()
