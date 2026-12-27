"""Composants de l'Atlas : cartes de modules, barre d'onglets et en-tête."""
from __future__ import annotations

import math
import sys
from typing import NamedTuple
from PySide6.QtCore import QCoreApplication, QEasingCurve, QElapsedTimer, QEvent, QPoint, QPointF, QRect, QRectF, QSize, Qt, QVariantAnimation, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QMouseEvent, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QApplication, QGraphicsOpacityEffect, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QStyleFactory, QTabBar, QToolButton, QVBoxLayout, QWidget
from azimut.core.module_spec import ModuleSpec
from azimut.launcher.dashboard import safe_resolve
from azimut.ui import icons
from azimut.ui.glass import GlassTabBar, HoverIcon
from azimut.ui.theme import TITLE_SIZE_RATIO, ThemeManager, connect_theme, point_size_floor, scaled, token
from azimut.ui.widgets import GOLDEN_RATIO, Card, StatusChip, plain_tooltip


class _CardMetrics(NamedTuple):
    """Métriques du contenu d'une carte pour un zoom et une largeur donnés."""

    card_scale: float
    margin_x: int
    margin_y: int
    tile: int
    icon_box: int
    icon_px: int
    gap: int
    head_gap: int
    arrow: int
    body_pt: float
    title_pt: float
    tagline_pt: float
    measure: int
    wrap: bool


class ModuleCard(Card):
    """Carte d'un module : icône, nom, tagline, pastilles de binaires, bouton « Ouvrir »."""

    # Format au nombre d'or : la hauteur vaut la largeur divisée par φ (1,618…).
    # Les bornes gardent la carte lisible sans la laisser devenir un bandeau sur un
    # écran très large, ni une vignette écrasée sur un écran court.
    ASPECT = GOLDEN_RATIO
    CARD_MIN_WIDTH = 220
    CARD_MAX_WIDTH = 520
    CARD_MIN_HEIGHT = 148
    CARD_MAX_HEIGHT = 320
    # Largeur de référence au zoom 100 % : les métriques du contenu y valent leur
    # taille de base. Au-delà (grand écran), une carte plus large fait grandir un peu
    # titre, tuile, marges et interlignes ; en deçà, on ne rapetisse pas sous
    # l'échelle du zoom pour garder le texte lisible.
    BASE_WIDTH = 280
    MAX_CONTENT_SCALE = 1.30
    TILE_SIZE = 36
    TILE_BG_TOKEN = "accent_bg"
    ICON_TOKEN = "focus"
    ARROW_ICON = "arrow-right"
    # La carte étant survolée longtemps, sa boucle respire plus lentement que les
    # animations de boutons : 1,5× la durée propre de l'icône (630 à 1500 ms).
    ICON_LOOP_FACTOR = 1.5
    # 30 images/s suffisent pour ces petits tracés et laissent le curseur fluide ;
    # les images identiques sont en plus sautées dans ``_on_icon_frame``.
    ICON_FRAME_MS = 33

    openRequested = Signal(str)        # id du module
    backgroundOpenRequested = Signal(str)   # id du module, à ouvrir sans activer l'onglet
    pathsDropped = Signal(str, list)   # id du module, chemins déposés

    def __init__(self, spec: ModuleSpec, parent: QWidget | None = None) -> None:
        # Six halos de verre qui suivent le curseur repeignaient trop de surfaces à la
        # fois et faisaient apparaître des artefacts. La carte reçoit donc le halo doux
        # et fixe des boutons de page, en plus de son icône animée.
        super().__init__("", parent, interactive=False, glass=True, hover_glow=True)
        self.spec = spec
        self._error = ""
        self.chips: dict[str, StatusChip] = {}
        self.setAcceptDrops(True)
        self._metrics: _CardMetrics | None = None
        self._footer_wrapped = False
        self._arrow_key: tuple | None = None
        zoom = ThemeManager.instance().zoom()
        frame = self._frame_factor(zoom)
        self._icon_px = max(1, round(20 * frame))
        self._icon_box = max(1, round(28 * frame))
        self._tile_side = max(1, round(self.TILE_SIZE * frame))
        self._arrow_px = max(8, round(14 * frame))

        self._icon_base = QPixmap()
        self._icon_progress = 0.0
        self._icon_frame: bytes | None = None
        # Horodatage du dernier dessin : la boucle est plafonnée à ICON_FRAME_MS, ce qui
        # évite de repeindre le verre à chaque tick de l'animation (60 Hz).
        self._icon_clock = QElapsedTimer()
        self._icon_anim = QVariantAnimation(self)
        self._icon_anim.setDuration(180)
        self._icon_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._icon_anim.valueChanged.connect(self._on_icon_frame)
        self.icon_label = QLabel()
        self.icon_label.setFixedSize(self._icon_box, self._icon_box)
        self.icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.icon_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        # Tuile arrondie autour du pictogramme : elle ancre l'identité de l'outil et
        # donne à chaque carte le même point d'entrée visuel, quelle que soit sa taille.
        self.icon_tile = QLabel()
        self.icon_tile.setFixedSize(self._tile_side, self._tile_side)
        self.icon_tile.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        tile_layout = QVBoxLayout(self.icon_tile)
        tile_layout.setContentsMargins(0, 0, 0, 0)
        tile_layout.setSpacing(0)
        tile_layout.addWidget(self.icon_label, 0, Qt.AlignmentFlag.AlignCenter)
        self.name_label = QLabel(spec.name)
        self.name_label.setObjectName("ModuleName")
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        self._head_layout = head
        head.addWidget(self.icon_tile, 0, Qt.AlignmentFlag.AlignVCenter)
        head.addWidget(self.name_label, 1)
        self.body_layout.addLayout(head)

        # La tagline est traduite à l'affichage : la spec peut avoir été importée avant
        # l'installation du traducteur (c'est le cas de `python main.py <module>`).
        self.tagline_label = QLabel(QCoreApplication.translate("Modules", spec.tagline))
        self.tagline_label.setWordWrap(True)
        self.body_layout.addWidget(self.tagline_label)
        self._sync_header_alignment()

        self.chips_layout = QHBoxLayout()
        self.chips_layout.setContentsMargins(0, 0, 0, 0)
        for name in spec.requires:
            chip = StatusChip(name, "neutre")
            chip.setProperty("quiet", True)
            self.chips[name] = chip
            self.chips_layout.addWidget(chip, 0, Qt.AlignmentFlag.AlignVCenter)
        self.error_label = QLabel("")
        self.error_label.setTextFormat(Qt.TextFormat.PlainText)
        self.error_label.setWordWrap(True)
        self.error_label.hide()

        self.open_button = QPushButton(self.tr("Ouvrir"))
        self.open_button.setProperty("kind", "ghost")   # six CTA primaires se neutralisaient
        self.open_button.installEventFilter(self)
        self.open_button.clicked.connect(self._on_open_button_clicked)
        self._button_ctrl = False

        # Pied de carte : les binaires requis à gauche, l'action à droite. Sur une
        # carte étroite (zoom réduit, traduction longue), l'action passe sous les
        # pastilles au lieu de les écraser ou de sortir de la carte.
        self._footer_row = QHBoxLayout()
        self._footer_row.setContentsMargins(0, 0, 0, 0)
        self._footer_row.addLayout(self.chips_layout)
        self._footer_row.addStretch(1)
        self._footer_row.addWidget(self.open_button)
        self._footer_stack = QHBoxLayout()
        self._footer_stack.setContentsMargins(0, 0, 0, 0)
        self._footer_stack.addStretch(1)
        self.footer_layout = QVBoxLayout()
        self.footer_layout.setContentsMargins(0, 0, 0, 0)
        self.footer_layout.setSpacing(0)
        self.footer_layout.addLayout(self._footer_row)

        self.body_layout.addWidget(self.error_label)
        self.body_layout.addStretch(1)            # contenu aligné en haut quand la carte voisine est plus haute
        self.body_layout.addLayout(self.footer_layout)
        # Carte cliquable et utilisable au clavier : la cible ne se limite plus au bouton.
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(spec.name)
        self._card_size: tuple[int, int] | None = None

        self.refresh_binaries()
        self.restyle()
        connect_theme(self, self.restyle)

    def _sync_header_alignment(self) -> None:
        """Aligne le nom et la tagline du côté de l'icône, selon le sens de lecture."""
        rtl = self.layoutDirection() == Qt.LayoutDirection.RightToLeft
        align = (Qt.AlignmentFlag.AlignRight if rtl else Qt.AlignmentFlag.AlignLeft) \
            | Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignAbsolute
        self.name_label.setAlignment(align)
        self.tagline_label.setAlignment(align)
        error = getattr(self, "error_label", None)
        if error is not None:
            error.setAlignment(align)

    def _sync_open_icon(self) -> None:
        """Flèche du bouton « Ouvrir », orientée selon le sens de lecture."""
        if not hasattr(self, "open_button"):
            return
        rtl = self.layoutDirection() == Qt.LayoutDirection.RightToLeft
        name = "arrow-left" if rtl else self.ARROW_ICON
        enabled = self.open_button.isEnabled()
        color = token(self.ICON_TOKEN if enabled else "muted")
        key = (name, color, self._arrow_px)
        if key == self._arrow_key:
            return
        self._arrow_key = key
        self.open_button.setIcon(icons.icon(name, color, self._arrow_px,
                                            disabled_color=token("muted")))
        self.open_button.setIconSize(QSize(self._arrow_px, self._arrow_px))

    def changeEvent(self, event) -> None:  # noqa: N802 - API Qt
        super().changeEvent(event)
        if event.type() == QEvent.Type.LayoutDirectionChange:
            self._sync_header_alignment()
            self._sync_open_icon()

    # ── état ──
    def is_failed(self) -> bool:
        return bool(self._error)

    def set_error(self, message: str) -> None:
        """Désactive la carte et affiche l'erreur."""
        self._error = message or self.tr("erreur inconnue")
        short = self._error if len(self._error) <= 240 else self._error[:237] + "…"
        self.error_label.setText(short)
        self.error_label.setToolTip(plain_tooltip(self._error))
        self.error_label.show()
        if "__error__" not in self.chips:
            chip = StatusChip(self.tr("✖ indisponible"), "err")
            chip.setProperty("quiet", True)
            chip.setToolTip(plain_tooltip(self._error))
            self.chips["__error__"] = chip
            self.chips_layout.insertWidget(0, chip, 0, Qt.AlignmentFlag.AlignVCenter)
        self.open_button.setEnabled(False)
        self.setAcceptDrops(False)
        self._set_drag_over(False)
        self._stop_icon_loop()
        self.restyle()

    def refresh_binaries(self) -> None:
        for name, chip in self.chips.items():
            if name == "__error__":
                continue
            info = safe_resolve(name)
            if info is not None and info.available:
                chip.set_state(f"✔ {name}", "ok")
                chip.setToolTip(plain_tooltip(f"{name} {info.version}".strip() + f"\n{info.path}"))
            else:
                chip.set_state(f"✖ {name}", "err")
                chip.setToolTip(self.tr("Introuvable : voir « Préférences… » ou le dossier bin/."))

    def _apply_icon(self) -> None:
        """Pictogramme SVG sur une tuile teintée ; un texte (ou emoji) sans SVG correspondant sert de repli."""
        running = self._icon_anim.state() == self._icon_anim.State.Running
        progress = self._icon_progress if running else 0.0
        self._icon_anim.stop()
        self._icon_anim.setLoopCount(1)
        self._icon_progress = 0.0
        self._icon_frame = None
        self._icon_clock.invalidate()
        if icons.available(self.spec.icon):
            self._icon_base = icons.pixmap(self.spec.icon, self._icon_px,
                                           token(self.ICON_TOKEN))
            self.icon_label.setText("")
            self.icon_label.setPixmap(self._icon_base)
            self.icon_label.setStyleSheet("background: transparent;")
        else:
            self._icon_base = QPixmap()
            self.icon_label.setPixmap(QPixmap())
            self.icon_label.setText(self.spec.icon)
            self.icon_label.setStyleSheet(f"font-size: {self._icon_px}px; background: transparent; color: "
                                         f"{token(self.ICON_TOKEN)};")
        # Un redimensionnement ou un changement de thème pendant le survol ne coupe
        # pas le mouvement de l'icône : la boucle reprend à la même phase.
        if running and not self._icon_base.isNull() and icons.motion_enabled():
            self._start_icon_loop()
            if progress > 0.001:
                self._icon_anim.setCurrentTime(
                    round(progress * self._icon_anim.duration()))

    def enterEvent(self, event) -> None:  # noqa: N802 - API Qt
        super().enterEvent(event)
        if not self._icon_base.isNull() and icons.motion_enabled():
            self._start_icon_loop()

    def leaveEvent(self, event) -> None:  # noqa: N802 - API Qt
        super().leaveEvent(event)
        self._stop_icon_loop()

    def hideEvent(self, event) -> None:  # noqa: N802 - API Qt
        """Une carte cachée ne continue pas à animer en arrière-plan."""
        self._icon_anim.stop()
        self._icon_anim.setLoopCount(1)
        self._icon_progress = 0.0
        if not self._icon_base.isNull():
            self._icon_frame = None
            self.icon_label.setPixmap(self._icon_base)
        super().hideEvent(event)

    def _start_icon_loop(self) -> None:
        """Rejoue le mouvement de l'icône tant que la carte reste survolée."""
        self._icon_anim.stop()
        # La carte suit la durée propre à l'icône : à 180 ms fixes, les tracés
        # élaborés (sparkles, search…) défilaient trop vite pour être perçus.
        self._icon_anim.setDuration(
            round(icons.hover_duration(self.spec.icon) * self.ICON_LOOP_FACTOR))
        self._icon_clock.start()
        self._icon_anim.setLoopCount(-1)
        self._icon_anim.setStartValue(0.0)
        self._icon_anim.setEndValue(1.0)
        self._icon_anim.start()

    def _stop_icon_loop(self) -> None:
        """Interrompt la boucle et ramène l'icône au repos sans à-coup."""
        self._icon_anim.stop()
        self._icon_anim.setLoopCount(1)
        if self._icon_progress <= 0.001:
            return
        self._icon_anim.setDuration(180)
        self._icon_anim.setStartValue(self._icon_progress)
        self._icon_anim.setEndValue(0.0)
        self._icon_anim.start()

    def _on_icon_frame(self, value: object) -> None:
        try:
            self._icon_progress = max(0.0, min(1.0, float(value)))
        except (TypeError, ValueError):
            return
        if self._icon_base.isNull():
            return
        if (0.001 < self._icon_progress < 0.999 and self._icon_clock.isValid()
                and self._icon_clock.elapsed() < self.ICON_FRAME_MS):
            return
        self._icon_clock.restart()
        # Le libellé offre une marge transparente autour de l'icône : composer dans
        # cette boîte garde le saut de l'épingle Takeout dans ses bords.
        base_side = round(self._icon_base.width() / max(1.0, self._icon_base.devicePixelRatio()))
        padding = max(0.0, (self.icon_label.width() - base_side) / 2.0)
        pixmap = icons.hovered_pixmap(self._icon_base, self.spec.icon, self._icon_progress,
                                     padding=padding)
        # Beaucoup d'images intermédiaires sont identiques à 20 px : ne pas les reposer
        # évite un repaint du verre pour rien.
        frame = bytes(pixmap.toImage().constBits())
        if frame == self._icon_frame:
            return
        self._icon_frame = frame
        self.icon_label.setPixmap(pixmap)


    @staticmethod
    def _frame_factor(zoom: float) -> float:
        """Échelle des marges, de la tuile et des interlignes.

        En dessous de 100 %, elle suit le zoom pour que la carte reste compacte.
        Au-dessus, elle croît moins vite que le texte (racine carrée du zoom) : à
        150 %, les marges et la tuile ne prennent pas assez de place pour repousser
        la carte hors de son format doré.
        """
        zoom = max(0.01, float(zoom))
        return zoom if zoom <= 1.0 else zoom ** 0.5

    def _visible_chips(self) -> list[QWidget]:
        chips: list[QWidget] = []
        for index in range(self.chips_layout.count()):
            widget = self.chips_layout.itemAt(index).widget()
            if widget is not None and not widget.isHidden():
                chips.append(widget)
        return chips

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - API Qt
        """Largeur plancher utile, indépendante de la taille affichée de la carte.

        La largeur d'une rangée unique pastilles + bouton ne doit pas devenir le
        plancher de la carte, sinon la grille perd une colonne sur un écran moyen
        alors que le pied sait se replier.
        """
        base = super().minimumSizeHint()
        manager = ThemeManager.instance()
        zoom = max(0.01, float(manager.zoom()))
        frame = self._frame_factor(zoom)
        body_pt = max(point_size_floor(manager.base_point_size()),
                      manager.base_point_size() * zoom)
        title_font = QFont(self.font())
        title_font.setPointSizeF(max(point_size_floor(manager.base_point_size()),
                                     round(body_pt * TITLE_SIZE_RATIO, 1)))
        title_font.setWeight(QFont.Weight.DemiBold)
        name_w = QFontMetrics(title_font).horizontalAdvance(self.name_label.text()) + 2
        head = max(1, round(self.TILE_SIZE * frame)) + max(2, round(12 * frame)) + name_w
        tag_font = QFont(self.font())
        tag_font.setPointSizeF(round(body_pt, 1))
        tag_fm = QFontMetrics(tag_font)
        words = self.tagline_label.text().split()
        tagline = max((tag_fm.horizontalAdvance(word) for word in words), default=0) + 2
        error_words = self.error_label.text().split() if not self.error_label.isHidden() else []
        error_min = max((tag_fm.horizontalAdvance(word) for word in error_words), default=0) + 2
        self.open_button.ensurePolished()
        button = self.open_button.minimumSizeHint().width()
        chips = 0
        for chip in self._visible_chips():
            chip.ensurePolished()
            chips = max(chips, chip.minimumSizeHint().width())
        margin_x = max(1, round(18 * frame))
        width = max(head, tagline, error_min, button, chips) + 2 * margin_x
        return QSize(width, base.height())

    def _footer_sizes(self, gap: int, arrow: int) -> tuple[int, int, int, int]:
        """Largeur et hauteur des pastilles et du bouton pour le pied de carte.

        Les pastilles et le bouton ne dépendent que du zoom, du thème et de la
        langue : pour une même échelle, seule la taille de la flèche peut changer.
        """
        chips = self._visible_chips()
        for chip in chips:
            chip.ensurePolished()
        chips_width = 0
        chips_height = 0
        if chips:
            chips_width = (sum(chip.sizeHint().width() for chip in chips)
                           + gap * (len(chips) - 1))
            chips_height = max(chip.sizeHint().height() for chip in chips)
        self.open_button.ensurePolished()
        hint = self.open_button.sizeHint()
        button_width = hint.width()
        if not self.open_button.icon().isNull():
            # La largeur du bouton inclut la flèche : on remplace sa taille actuelle
            # par celle des métriques visées.
            button_width += arrow - self.open_button.iconSize().width()
        return chips_width, chips_height, button_width, hint.height()

    def _metrics_for(self, width: int) -> _CardMetrics:
        """Calcule les métriques sans modifier la carte (fonction pure de zoom, largeur)."""
        manager = ThemeManager.instance()
        zoom = max(0.01, float(manager.zoom()))
        base_width = max(1.0, self.BASE_WIDTH * zoom)
        measure_width = int(width) if width > 0 else max(1, round(base_width))
        card_scale = max(1.0, min(self.MAX_CONTENT_SCALE, measure_width / base_width))
        boost = (card_scale - 1.0) / (self.MAX_CONTENT_SCALE - 1.0)
        frame = self._frame_factor(zoom)

        def px(base: float) -> int:
            return max(1, round(base * frame * card_scale))

        margin_x, margin_y = px(18), px(12)
        tile, icon_box, icon_px = px(self.TILE_SIZE), px(28), px(20)
        gap, head_gap = max(2, px(8)), max(2, px(12))
        arrow = max(8, round(14 * frame))
        floor = point_size_floor(manager.base_point_size())
        body_pt = max(floor, manager.base_point_size() * zoom)
        title_pt = max(floor, round(body_pt * TITLE_SIZE_RATIO * (1.0 + 0.16 * boost), 1))
        tagline_pt = max(floor, round(body_pt * (1.0 + 0.08 * boost), 1))
        # Mesure de lecture : sur une grande carte, la tagline se replie avant de
        # traverser toute la largeur et reste lisible d'un seul coup d'œil.
        font = QFont(self.font())
        font.setPointSizeF(tagline_pt)
        measure = max(1, round(QFontMetrics(font).averageCharWidth() * 40))
        inner = max(1, measure_width - 2 * margin_x)
        chips_w, chips_h, btn_w, _btn_h = self._footer_sizes(gap, arrow)
        wrap = chips_h > 0 and chips_w + gap + btn_w > inner
        return _CardMetrics(card_scale, margin_x, margin_y, tile, icon_box, icon_px,
                            gap, head_gap, arrow, body_pt, title_pt, tagline_pt,
                            measure, wrap)

    @staticmethod
    def _wrapped_text_height(text: str, font: QFont, width: int) -> int:
        """Hauteur d'un texte replié à cette largeur ; même mesure que QLabel."""
        if not text:
            return 0
        rect = QFontMetrics(font).boundingRect(
            QRect(0, 0, max(1, int(width)), 1_000_000),
            int(Qt.TextFlag.TextWordWrap), text)
        return rect.height()

    def _height_for(self, width: int, metrics: _CardMetrics) -> int:
        """Hauteur réclamée par le contenu à cette largeur, sans modifier la carte."""
        zoom = max(0.01, float(ThemeManager.instance().zoom()))
        measure_width = int(width) if width > 0 else max(1, round(self.BASE_WIDTH * zoom))
        inner = max(1, measure_width - 2 * metrics.margin_x)
        base_font = QFont(self.font())
        title_font = QFont(base_font)
        title_font.setPointSizeF(metrics.title_pt)
        title_font.setWeight(QFont.Weight.DemiBold)
        head_h = max(metrics.tile, QFontMetrics(title_font).height())
        tag_font = QFont(base_font)
        tag_font.setPointSizeF(metrics.tagline_pt)
        tag_w = max(1, min(inner, metrics.measure))
        tag_h = self._wrapped_text_height(self.tagline_label.text(), tag_font, tag_w)
        visible_items = 3          # en-tête, tagline, pied
        error_h = 0
        if not self.error_label.isHidden():
            error_font = QFont(base_font)
            error_font.setPointSizeF(metrics.body_pt)
            error_h = self._wrapped_text_height(self.error_label.text(), error_font, inner)
            visible_items += 1
        _chips_w, chips_h, _btn_w, btn_h = self._footer_sizes(metrics.gap, metrics.arrow)
        if metrics.wrap:
            footer_h = btn_h + metrics.gap + chips_h
        else:
            footer_h = max(btn_h, chips_h)
        return (2 * metrics.margin_y + head_h + tag_h + error_h + footer_h
                + (visible_items - 1) * metrics.gap)

    def _apply_metrics(self, metrics: _CardMetrics, *, force: bool = False,
                       refresh_icon: bool = False) -> None:
        """Applique les métriques calculées : seule fonction qui modifie la carte."""
        changed = force or metrics != self._metrics
        if not changed:
            return
        old_icon_px = self._icon_px
        self._metrics = metrics
        self._arrow_px = metrics.arrow
        self.layout().setContentsMargins(metrics.margin_x, metrics.margin_y,
                                         metrics.margin_x, metrics.margin_y)
        self.layout().setSpacing(metrics.gap)
        self.body_layout.setSpacing(metrics.gap)
        self._head_layout.setSpacing(metrics.head_gap)
        self.chips_layout.setSpacing(metrics.gap)
        self._footer_row.setSpacing(metrics.gap)
        self._footer_stack.setSpacing(metrics.gap)
        self._set_footer_wrapped(metrics.wrap)
        self.footer_layout.setSpacing(metrics.gap if metrics.wrap else 0)
        if self.icon_tile.width() != metrics.tile or self.icon_tile.height() != metrics.tile:
            self.icon_tile.setFixedSize(metrics.tile, metrics.tile)
        self._tile_side = metrics.tile
        if self.icon_label.width() != metrics.icon_box or self.icon_label.height() != metrics.icon_box:
            self.icon_label.setFixedSize(metrics.icon_box, metrics.icon_box)
        self._icon_box = metrics.icon_box
        self._icon_px = metrics.icon_px
        self._style_icon_tile()
        self.name_label.setStyleSheet(
            f"font-size: {metrics.title_pt:g}pt; font-weight: 600;")
        self.tagline_label.setStyleSheet(
            f"color: {token('muted')}; font-size: {metrics.tagline_pt:g}pt;")
        self.tagline_label.setMaximumWidth(metrics.measure)
        self._sync_open_icon()
        if refresh_icon or metrics.icon_px != old_icon_px:
            self._apply_icon()
        self.layout().invalidate()

    def _style_icon_tile(self) -> None:
        radius = max(2, round(self._tile_side * 0.30))
        self.icon_tile.setStyleSheet(
            f"background-color: {token(self.TILE_BG_TOKEN)}; border-radius: {radius}px;")

    def _set_footer_wrapped(self, wrapped: bool) -> None:
        wrapped = bool(wrapped)
        if wrapped == self._footer_wrapped:
            return
        if wrapped:
            self._footer_row.removeWidget(self.open_button)
            self._footer_stack.addWidget(self.open_button)
            self.footer_layout.addLayout(self._footer_stack)
        else:
            self._footer_stack.removeWidget(self.open_button)
            self._footer_row.addWidget(self.open_button)
            self.footer_layout.removeItem(self._footer_stack)
        self._footer_wrapped = wrapped
        self.footer_layout.setSpacing(self._footer_row.spacing() if wrapped else 0)
        self.footer_layout.invalidate()
        self.updateGeometry()

    def set_card_geometry(self, width: int, height: int) -> None:
        """Applique la taille au nombre d'or calculée par la page des outils.

        La carte ne descend jamais sous la hauteur que son contenu réclame : si la police
        du thème, une traduction ou le zoom ont agrandi le texte après le calcul, mieux
        vaut une rangée plus haute (et une page qui défile) qu'un bouton rogné.
        """
        width = max(1, int(width))
        metrics = self._metrics_for(width)
        # Aucune tolérance retirée : la marge de 4 px se prenait sur la tagline repliée,
        # qui perdait sa dernière ligne (29 px pour 32 requis à 100 %).
        roomy = self._height_for(width, metrics)
        self._apply_metrics(metrics)
        self._card_size = (width, max(1, int(height), roomy))
        self.setFixedSize(*self._card_size)

    def content_height(self, width: int) -> int:
        """Hauteur réclamée par le contenu à cette largeur ; ne modifie pas la carte."""
        width = int(width)
        if width <= 0:
            return 0
        metrics = self._metrics_for(width)
        return max(0, self._height_for(width, metrics))

    def restyle(self, _name: str = "") -> None:
        width = self._card_size[0] if self._card_size else 0
        metrics = self._metrics_for(width)
        self._apply_metrics(metrics, force=True, refresh_icon=True)
        if self._card_size is None:
            self.setMinimumHeight(scaled(self.CARD_MIN_HEIGHT))
        else:
            self.setFixedSize(*self._card_size)
        self._sync_header_alignment()
        self.error_label.setStyleSheet(f"color: {token('err_txt')};")

    # ── ouverture (souris, clavier) ──
    def eventFilter(self, watched: object, event: QEvent) -> bool:  # noqa: N802
        """Retient le Ctrl du clic sur « Ouvrir » : `clicked` ne transporte pas les modificateurs."""
        if watched is self.open_button:
            if event.type() == QEvent.Type.MouseButtonPress:
                self._button_ctrl = False
            elif event.type() == QEvent.Type.MouseButtonRelease:
                inside = self.open_button.rect().contains(event.position().toPoint())
                self._button_ctrl = inside and bool(
                    event.modifiers() & Qt.KeyboardModifier.ControlModifier)
        return super().eventFilter(watched, event)

    def _on_open_button_clicked(self) -> None:
        if self._button_ctrl:
            self._button_ctrl = False
            self.backgroundOpenRequested.emit(self.spec.id)
        else:
            self.openRequested.emit(self.spec.id)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and not self.is_failed():
            if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                # Ctrl+clic : charger l'outil sans quitter l'onglet courant.
                self.backgroundOpenRequested.emit(self.spec.id)
            else:
                self.openRequested.emit(self.spec.id)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if not self.is_failed() and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.openRequested.emit(self.spec.id)
            event.accept()
            return
        super().keyPressEvent(event)

    # ── glisser-déposer ──
    @staticmethod
    def _local_drop_paths(mime) -> list[str]:
        """Chemins locaux du glisser-déposer ; ignore les URL distantes."""
        if mime is None or not mime.hasUrls():
            return []
        return [url.toLocalFile() for url in mime.urls() if url.isLocalFile()]

    def _set_drag_over(self, on: bool) -> None:
        changed = bool(self.property("dragOver")) != bool(on)
        super()._set_drag_over(on)
        if not changed:
            return
        if on:
            if (not ThemeManager.instance().reduce_motion() and not self._icon_base.isNull()
                    and icons.motion_enabled()):
                self._start_icon_loop()
        else:
            self._stop_icon_loop()

    def _on_accessibility_changed(self) -> None:
        super()._on_accessibility_changed()
        if not bool(self.property("dragOver")):
            return
        if ThemeManager.instance().reduce_motion() or not icons.motion_enabled():
            self._stop_icon_loop()
        elif not self._icon_base.isNull():
            self._start_icon_loop()

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if not self.is_failed() and self._local_drop_paths(event.mimeData()):
            self._set_drag_over(True)
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        if bool(self.property("dragOver")):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragLeaveEvent(self, event) -> None:  # noqa: N802
        self._set_drag_over(False)
        event.accept()

    def dropEvent(self, event) -> None:  # noqa: N802
        self._set_drag_over(False)
        paths = self._local_drop_paths(event.mimeData())
        if paths:
            event.acceptProposedAction()
            self.pathsDropped.emit(self.spec.id, paths)


class _ToolsTabBar(GlassTabBar):
    """Onglets ajustés au libellé, à l'icône et à la croix de fermeture.

    La largeur calculée par Qt ajoutait une centaine de pixels par onglet : « Tags »
    occupait 216 px pour 113 px de texte. On la calcule ici à partir du contenu réel, ce qui
    garde des onglets proportionnés à leur nom et à la croix. Le libellé est aligné sur le
    padding de départ de l'onglet ; la croix réserve sa place à l'opposé (à droite en
    lecture gauche-droite, à gauche en lecture droite-gauche), au même retrait.
    """

    PAD = 14            # respiration du libellé quand l'onglet n'a pas de croix
    ICON_GAP = 6
    CROSS_GAP = 12      # entre la fin du libellé et la croix
    EDGE = 11           # retrait horizontal de l'onglet : $p10 + bordure 1 px
    MIN_WIDTH = 72
    SELECT_DURATION = 180
    # Durée du glissement des onglets déplacés en groupe : même ordre de grandeur que
    # l'animation native d'un onglet seul (250 ms), un peu plus vive car répétée.
    MOVE_DURATION = 200

    selectionChanged = Signal()
    closeSelectedRequested = Signal()
    closeCurrentRequested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        # Un onglet d'outil ouvert garde son icône fixe : seule la carte de la page
        # d'accueil anime le pictogramme au survol.
        super().__init__(parent, animate_icons=False)
        self._apply_native_style_workaround()
        # La barre reçoit le focus au clic : Suppr ferme alors l'onglet actif
        # ou les onglets sélectionnés, sans dépendre de la page affichée.
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._placing_close_buttons = False
        self._pressed_tab = -1
        self._home_is_pressed = False
        self._selected_ids: set[str] = set()
        self._anchor_id: str | None = None
        self._selection_rect = QRectF()
        self._selection_from = QRectF()
        self._selection_to = QRectF()
        self._selection_progress = 1.0
        self._selection_animating = False
        self._selection_animation = QVariantAnimation(self)
        self._selection_animation.setDuration(self.SELECT_DURATION)
        self._selection_animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._selection_animation.setStartValue(0.0)
        self._selection_animation.setEndValue(1.0)
        self._selection_animation.valueChanged.connect(self._on_selection_frame)
        self._selection_animation.finished.connect(self._on_selection_finished)
        # Qt n'anime que le déplacement d'un onglet glissé seul (décalage privé). Pour
        # un groupe, on peint les onglets à des positions interpolées le temps du trajet.
        self._move_from: dict[str, QRectF] = {}
        self._move_to: dict[str, QRectF] = {}
        self._move_shots: dict[str, QPixmap] = {}
        self._suppress_band = False       # capture des onglets : ni bandeau ni capsule
        self._move_progress = 1.0
        self._move_animating = False
        self._move_animation = QVariantAnimation(self)
        self._move_animation.setDuration(self.MOVE_DURATION)
        self._move_animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._move_animation.setStartValue(0.0)
        self._move_animation.setEndValue(1.0)
        self._move_animation.valueChanged.connect(self._on_move_frame)
        self._move_animation.finished.connect(self._on_move_finished)
        self._shift_selecting = False
        self._group_drag_pending = False
        self._group_drag_moved = False
        self._group_drag_current_id: str | None = None
        self._group_drag_start = QPointF()
        self._group_drop_index = -1
        self._group_order: list[str] = []
        self._collapse_selection_on_release = False
        self._arranging_group = False
        self.tabMoved.connect(self._note_group_drag)

    def _rtl(self) -> bool:
        """Vrai quand la barre suit une lecture droite-gauche (arabe, hébreu)."""
        return self.layoutDirection() == Qt.LayoutDirection.RightToLeft

    def _apply_native_style_workaround(self) -> None:
        """Rend la barre d'onglets indépendante du style natif de macOS.

        Le style natif place les croix de fermeture **à gauche**
        (``SH_TabBar_CloseButtonPosition`` = ``LeftSide``) et rogne le libellé pour leur
        faire de la place. Toute la géométrie calculée ici — largeur au contenu, croix
        réservée à droite au même retrait que le texte, pas de croix sur « Tous les
        outils » — suppose au contraire la disposition de Fusion, déjà utilisée hors
        macOS. Sans cela, sur macOS : croix à gauche, noms coupés à droite et croix en
        trop sur l'onglet d'accueil.

        Seule cette barre passe en Fusion : le reste de l'interface garde le style natif,
        et la feuille de style Qt continue de dessiner les onglets.
        """
        if sys.platform != "darwin":
            return
        style = QStyleFactory.create("Fusion")
        if style is None:                      # style absent de cette installation Qt
            return
        self._fusion_style = style             # ``setStyle`` ne prend pas possession de l'objet
        self.setStyle(style)

    # ── sélection multiple ──
    def _tab_id(self, index: int) -> str:
        """Identifiant stable d'un onglet ; vide pour « Tous les outils »."""
        if not 0 <= index < self.count():
            return ""
        data = self.tabData(index)
        return data if isinstance(data, str) else ""

    def _index_of_id(self, tab_id: str) -> int:
        for index in range(1, self.count()):
            if self._tab_id(index) == tab_id:
                return index
        return -1

    def selected_ids(self) -> list[str]:
        ids = [(index, self._tab_id(index)) for index in range(1, self.count())]
        return [tab_id for index, tab_id in ids if tab_id in self._selected_ids]

    def is_selected(self, index: int) -> bool:
        return index > 0 and self._tab_id(index) in self._selected_ids

    def selection_count(self) -> int:
        return len(self.selected_ids())

    def _selection_target(self) -> QRectF:
        indexes = [index for index in range(1, self.count()) if self.is_selected(index)]
        if not indexes:
            return QRectF()
        target = self._tab_rect(indexes[0]).united(self._tab_rect(indexes[-1]))
        return target.adjusted(0.0, 0.0, 0.0, 0.5)

    def _snap_selection(self, rect: QRectF) -> None:
        self._selection_animation.stop()
        self._selection_animating = False
        self._selection_progress = 1.0
        self._selection_rect = QRectF(rect)
        self._selection_from = QRectF(rect)
        self._selection_to = QRectF(rect)
        self.update()

    def _glide_selection(self, before: QRectF, target: QRectF) -> None:
        """Amène le bandeau de sélection à sa nouvelle place en glissant."""
        if (before.isNull() or target.isNull()
                or ThemeManager.instance().reduce_motion() or not self.isVisible()):
            self._snap_selection(target)
            return
        self._selection_from = QRectF(before)
        self._selection_to = QRectF(target)
        self._selection_progress = 0.0
        self._selection_animating = True
        self._selection_animation.stop()
        self._selection_animation.start()
        self.update()

    def _set_selected_ids(self, ids: set[str], *, origin: int = -1,
                          animate: bool = True) -> None:
        ids = {tab_id for tab_id in ids if tab_id}
        changed = ids != self._selected_ids
        self._selected_ids = ids
        target = self._selection_target()
        if target.isNull():
            self._selection_animation.stop()
            self._selection_animating = False
            self._selection_rect = QRectF()
            self._selection_from = QRectF()
            self._selection_to = QRectF()
            self.update()
        elif (animate and changed and not self._selection_animating
              and not ThemeManager.instance().reduce_motion() and self.isVisible()):
            start = QRectF(self._selection_rect)
            if start.isNull() and origin > 0:
                start = self._tab_rect(origin)
            if start.isNull():
                self._snap_selection(target)
            else:
                self._selection_from = start
                self._selection_to = target
                self._selection_progress = 0.0
                self._selection_animating = True
                self._selection_animation.stop()
                self._selection_animation.start()
                self.update()
        elif not self._selection_animating:
            self._snap_selection(target)
        else:
            self._selection_to = target
        if changed:
            self.selectionChanged.emit()

    def _select_range_to(self, index: int) -> None:
        if index <= 0:
            self.clear_selection()
            return
        anchor_id = self._anchor_id
        if anchor_id is None:
            anchor_id = self._tab_id(self.currentIndex())
            if not anchor_id:
                anchor_id = self._tab_id(index)
        anchor_index = self._index_of_id(anchor_id)
        if anchor_index < 0:
            anchor_index = index
            anchor_id = self._tab_id(index)
        self._anchor_id = anchor_id
        first, last = sorted((anchor_index, index))
        ids = {self._tab_id(tab) for tab in range(first, last + 1)}
        ids.discard("")
        self._set_selected_ids(ids, origin=index)

    def clear_selection(self) -> None:
        """Retire la sélection multiple ; l'onglet actif n'est pas modifié."""
        self._anchor_id = None
        if self._selected_ids:
            self._set_selected_ids(set(), animate=False)
        else:
            self._snap_selection(QRectF())

    def prune_selection(self) -> None:
        """Oublie les onglets fermés et garde la sélection sur les autres."""
        existing = {self._tab_id(index) for index in range(1, self.count())}
        kept = self._selected_ids & existing
        if self._anchor_id and self._anchor_id not in existing:
            self._anchor_id = None
        if kept != self._selected_ids:
            self._set_selected_ids(kept, animate=False)
        elif kept:
            # Les index ont pu glisser : la croix et le bandeau doivent suivre.
            self.selectionChanged.emit()
            self._snap_selection(self._selection_target())

    def _on_selection_frame(self, value: object) -> None:
        progress = float(value)
        self._selection_progress = max(0.0, min(1.0, progress))
        self._selection_rect = QRectF(
            self._selection_from.x() + (self._selection_to.x() - self._selection_from.x()) * progress,
            self._selection_from.y() + (self._selection_to.y() - self._selection_from.y()) * progress,
            self._selection_from.width()
            + (self._selection_to.width() - self._selection_from.width()) * progress,
            self._selection_from.height()
            + (self._selection_to.height() - self._selection_from.height()) * progress,
        )
        self.update()

    def _on_selection_finished(self) -> None:
        self._selection_animating = False
        self._selection_progress = 1.0
        self._selection_rect = QRectF(self._selection_to)
        self.update()

    def _sync_selection_rect(self) -> None:
        if self._selection_animating or not self._selected_ids:
            return
        target = self._selection_target()
        if not target.isNull() and target != self._selection_rect:
            self._selection_rect = target
            self._selection_from = QRectF(target)
            self._selection_to = QRectF(target)

    # ── animation du déplacement groupé ──
    def _tab_cells(self) -> dict[str, QRectF]:
        """Cellule de chaque onglet, indexée par identifiant stable (« » pour l'accueil)."""
        return {self._tab_id(index): QRectF(self.tabRect(index))
                for index in range(self.count())}

    def _displayed_cells(self) -> dict[str, QRectF]:
        """Position visible de chaque onglet : cible finale, ou point du trajet en cours."""
        if not self._move_animating:
            return self._tab_cells()
        progress = self._move_progress
        cells: dict[str, QRectF] = {}
        for tab_id, target in self._move_to.items():
            start = self._move_from.get(tab_id, target)
            cells[tab_id] = QRectF(
                start.x() + (target.x() - start.x()) * progress,
                start.y() + (target.y() - start.y()) * progress,
                start.width() + (target.width() - start.width()) * progress,
                start.height() + (target.height() - start.height()) * progress,
            )
        return cells

    def _tab_shots(self) -> dict[str, QPixmap]:
        """Image de chaque onglet, sans le bandeau ni la capsule.

        Le style Qt repeint le libellé à la case réelle de l'onglet, même quand on lui
        donne un rectangle décalé : pour animer, on dessine donc l'instantané de l'onglet
        à la position voulue.
        """
        band, indicator = self._selection_rect, self._indicator
        selection_animating, move_animating = self._selection_animating, self._move_animating
        self._selection_rect, self._indicator = QRectF(), QRectF()
        self._selection_animating = self._move_animating = False
        self._suppress_band = True
        try:
            snapshot = self.grab()          # un seul rendu, puis découpe par onglet
            return {self._tab_id(index): snapshot.copy(self.tabRect(index))
                    for index in range(self.count())}
        finally:
            self._suppress_band = False
            self._selection_rect, self._indicator = band, indicator
            self._selection_animating, self._move_animating = selection_animating, move_animating

    def _start_move_animation(self, before: dict[str, QRectF], after: dict[str, QRectF],
                              shots: dict[str, QPixmap]) -> None:
        """Fait glisser les onglets de leur ancienne position vers la nouvelle."""
        if (before == after or not shots or ThemeManager.instance().reduce_motion()
                or not self.isVisible()):
            self._snap_move(after)
            return
        self._move_shots = shots
        self._move_from = {tab_id: QRectF(before.get(tab_id, rect))
                           for tab_id, rect in after.items()}
        self._move_to = {tab_id: QRectF(rect) for tab_id, rect in after.items()}
        self._move_progress = 0.0
        self._move_animating = True
        for index in range(1, self.count()):        # les croix sont dans les instantanés
            button = self.tabButton(index, QTabBar.ButtonPosition.RightSide)
            if button is not None:
                button.setVisible(False)
        self._move_animation.stop()
        self._move_animation.start()
        self.update()

    def _snap_move(self, cells: dict[str, QRectF]) -> None:
        self._move_animation.stop()
        self._move_animating = False
        self._move_progress = 1.0
        self._move_shots = {}
        self._move_from = {tab_id: QRectF(rect) for tab_id, rect in cells.items()}
        self._move_to = {tab_id: QRectF(rect) for tab_id, rect in cells.items()}
        for index in range(1, self.count()):
            button = self.tabButton(index, QTabBar.ButtonPosition.RightSide)
            if button is not None and button.isHidden():
                button.setVisible(True)
        self.place_close_buttons()

    def _on_move_frame(self, value: object) -> None:
        self._move_progress = max(0.0, min(1.0, float(value)))
        self.place_close_buttons()          # les croix suivent leur onglet
        self.update()

    def _on_move_finished(self) -> None:
        self._move_animating = False
        self._move_progress = 1.0
        self._move_shots = {}
        for index in range(1, self.count()):
            button = self.tabButton(index, QTabBar.ButtonPosition.RightSide)
            if button is not None and button.isHidden():
                button.setVisible(True)
        self.place_close_buttons()
        self.update()

    def _paint_tabs(self) -> None:
        """Peint les onglets à leur position animée, d'après leurs instantanés."""
        cells = self._displayed_cells()
        group = self._selected_ids
        order = [tab_id for tab_id in cells if tab_id not in group]
        order += [tab_id for tab_id in cells if tab_id in group]   # le bloc passe au-dessus
        painter = QPainter(self)
        painter.setClipRect(self.rect())
        for tab_id in order:
            shot = self._move_shots.get(tab_id)
            if shot is None or shot.isNull():
                continue
            cell = cells[tab_id]
            painter.drawPixmap(QPoint(round(cell.x()), round(cell.y())), shot)
        painter.end()

    def _note_group_drag(self, _from: int, _to: int) -> None:
        """Marque le groupe comme déplacé dès qu'un onglet change de place."""
        if self._group_drag_pending:
            self._group_drag_moved = True

    def _begin_group_drag(self) -> None:
        """Démarre le glisser du bloc après le seuil de déplacement de Qt."""
        self._group_drag_moved = True
        self._group_drop_index = -1
        # La capsule de l'onglet actif donnerait l'impression qu'un seul onglet
        # glisse : on la masque au profit du bandeau orange du groupe.
        self._start_timer.stop()
        self._animation.stop()
        self._animating = False
        self._indicator = QRectF()

    def _group_drop_slot(self, x: float, direction: int) -> int:
        """Nombre d'onglets non sélectionnés à laisser avant le groupe.

        En lecture gauche-droite, un onglet dont le centre est dépassé vers la droite
        passe avant le groupe ; en lecture droite-gauche, c'est l'inverse. Ce sens évite
        qu'un dépôt au centre du dernier onglet place le groupe avant lui.
        """
        group = set(self._group_order)
        slot = 0
        rtl = self._rtl()
        for index in range(1, self.count()):
            tab_id = self._tab_id(index)
            if tab_id in group:
                continue
            center = self.tabRect(index).center().x()
            if rtl:
                if center > x or (direction < 0 and center == x):
                    slot += 1
            elif center < x or (direction > 0 and center == x):
                slot += 1
        return slot

    def _on_tab_moved(self, _from: int, _to: int) -> None:
        """Ne fait pas réapparaître la capsule active pendant le glisser groupé."""
        if self._group_drag_pending and self._group_drag_moved:
            return
        super()._on_tab_moved(_from, _to)

    def _sync_indicator(self) -> None:
        """Gèle la capsule active le temps du déplacement du groupe."""
        if (self._group_drag_pending and self._group_drag_moved) or self._move_animating:
            return
        super()._sync_indicator()

    def _move_group_to(self, slot: int) -> None:
        """Place le bloc sélectionné après les ``slot`` premiers onglets libres."""
        group = [tab_id for tab_id in self._group_order if self._index_of_id(tab_id) > 0]
        if not group:
            return
        selected = set(group)
        rest = [self._tab_id(index) for index in range(1, self.count())
                if self._tab_id(index) not in selected]
        slot = max(0, min(len(rest), slot))
        desired = [""] + rest[:slot] + group + rest[slot:]
        before = self._displayed_cells()
        band_before = QRectF(self._selection_rect)
        # Les onglets ne changent pas d'apparence pendant le geste : leurs instantanés
        # sont réutilisés d'un franchissement à l'autre.
        shots = (self._move_shots if self._move_animating
                 else self._tab_shots() if self.isVisible() else {})
        self._arranging_group = True
        try:
            for target, tab_id in enumerate(desired):
                current = self._index_of_id(tab_id) if tab_id else 0
                if current >= 0 and current != target:
                    self.moveTab(current, target)
        finally:
            self._arranging_group = False
        # Qt décale l'index courant quand on déplace des onglets : on remet la page
        # affichée sur le module d'origine pour que le glisser ne change pas d'outil.
        if self._group_drag_current_id:
            current = self._index_of_id(self._group_drag_current_id)
            if current > 0 and current != self.currentIndex():
                self.setCurrentIndex(current)
        # Le bandeau et les onglets rejoignent leur nouvelle place en glissant, au lieu
        # de sauter d'un coup comme le faisait `moveTab` seul.
        self._glide_selection(band_before, self._selection_target())
        self._start_move_animation(before, self._tab_cells(), shots)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() == Qt.Key.Key_Delete:
            if self._selected_ids:
                self.closeSelectedRequested.emit()
            elif self.currentIndex() > 0:
                self.closeCurrentRequested.emit()
            event.accept()
            return
        if (event.key() in (Qt.Key.Key_Left, Qt.Key.Key_Right)
                and event.modifiers() & Qt.KeyboardModifier.ShiftModifier
                and self.count() > 1):
            # Maj+flèches étend la sélection depuis l'onglet d'ancrage, comme
            # Maj+clic, pour pouvoir fermer plusieurs onglets sans souris. En RTL,
            # l'ordre visuel est inversé : la flèche gauche avance dans les index.
            if self._rtl():
                step = 1 if event.key() == Qt.Key.Key_Left else -1
            else:
                step = -1 if event.key() == Qt.Key.Key_Left else 1
            target = max(1, min(self.count() - 1, self.currentIndex() + step))
            if target != self.currentIndex():
                self._select_range_to(target)
                self.setCurrentIndex(target)
            event.accept()
            return
        if event.key() == Qt.Key.Key_Escape and self._selected_ids:
            self.clear_selection()
            event.accept()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        """Mémorise l'onglet saisi : le premier onglet ne doit jamais être déplacé."""
        if event.button() == Qt.MouseButton.LeftButton and (
                event.modifiers() & Qt.KeyboardModifier.ShiftModifier):
            index = self.tabAt(event.position().toPoint())
            if index > 0:
                # Maj+clic sélectionne sans changer l'onglet actif : on peut préparer
                # un groupe sans quitter la page en cours.
                self._select_range_to(index)
                self.setFocus(Qt.FocusReason.MouseFocusReason)
                self._shift_selecting = True
                event.accept()
                return
            self.clear_selection()
            self._shift_selecting = False
            super().mousePressEvent(event)
            return

        self._shift_selecting = False
        self._pressed_tab = self.tabAt(event.position().toPoint())
        self._home_is_pressed = (
            event.button() == Qt.MouseButton.LeftButton and self._pressed_tab == 0)
        self._collapse_selection_on_release = False
        self._group_drag_moved = False
        self._group_drag_pending = (
            event.button() == Qt.MouseButton.LeftButton
            and self._pressed_tab > 0
            and self.is_selected(self._pressed_tab)
            and self.selection_count() > 1)
        self._group_drag_start = QPointF(event.position()) if self._group_drag_pending else QPointF()
        self._group_order = self.selected_ids() if self._group_drag_pending else []
        if event.button() == Qt.MouseButton.LeftButton:
            if self._pressed_tab <= 0 or not self.is_selected(self._pressed_tab):
                self.clear_selection()
                self._anchor_id = self._tab_id(self._pressed_tab) or None
            else:
                # Un clic simple sur un onglet déjà sélectionné referme le groupe ;
                # on attend le relâchement pour laisser le glisser-déposer groupé agir.
                self._collapse_selection_on_release = True
        super().mousePressEvent(event)
        if event.button() == Qt.MouseButton.LeftButton:
            # Sans cela, le focus restait sur la page et la touche Suppr n'atteignait
            # jamais la barre d'onglets après un clic simple.
            self.setFocus(Qt.FocusReason.MouseFocusReason)
            # Mémorisé après le clic : Qt a pu faire de l'onglet saisi l'onglet actif.
            self._group_drag_current_id = (
                self._tab_id(self.currentIndex()) or None) if self._group_drag_pending else None

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        """Déplace le bloc sélectionné d'un seul tenant, sans fantôme d'onglet."""
        if self._group_drag_pending and event.buttons() & Qt.MouseButton.LeftButton:
            if not self._group_drag_moved:
                if (event.position() - self._group_drag_start).manhattanLength() \
                        < QApplication.startDragDistance():
                    event.accept()
                    return
                self._begin_group_drag()
            direction = 1 if event.position().x() >= self._group_drag_start.x() else -1
            slot = self._group_drop_slot(event.position().x(), direction)
            if slot != self._group_drop_index:
                self._group_drop_index = slot
                self._move_group_to(slot)
            event.accept()
            return
        if self._home_is_pressed:
            event.accept()
            return
        if self._pressed_tab > 0 and event.buttons() & Qt.MouseButton.LeftButton:
            home = self.tabRect(0)
            if home.isValid():
                # On garde le curseur juste après l'onglet fixe dans le sens de
                # lecture : un module peut être réordonné après lui, jamais avant.
                if self._rtl():
                    clamped = event.position().x() >= home.left() - scaled(3)
                    point = QPointF(home.left() - scaled(4), event.position().y())
                else:
                    clamped = event.position().x() <= home.right() + scaled(3)
                    point = QPointF(home.right() + scaled(4), event.position().y())
                if clamped:
                    event = QMouseEvent(
                        event.type(), point, QPointF(self.mapToGlobal(point.toPoint())),
                        event.button(), event.buttons(), event.modifiers())
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self._shift_selecting:
            self._shift_selecting = False
            event.accept()
            return
        if self._group_drag_pending and self._group_drag_moved:
            super().mouseReleaseEvent(event)
            direction = 1 if event.position().x() >= self._group_drag_start.x() else -1
            slot = self._group_drop_slot(event.position().x(), direction)
            self._group_drop_index = slot
            self._move_group_to(slot)
            self._pressed_tab = -1
            self._home_is_pressed = False
            self._group_drag_pending = False
            self._collapse_selection_on_release = False
            self._group_drag_current_id = None
            self._group_drag_start = QPointF()
            self._group_drop_index = -1
            self._group_order = []
            self.update()
            event.accept()
            return
        self._pressed_tab = -1
        self._home_is_pressed = False
        super().mouseReleaseEvent(event)
        if self._collapse_selection_on_release:
            self.clear_selection()
        self._group_drag_pending = False
        self._collapse_selection_on_release = False
        self._group_drag_current_id = None
        self._group_drag_start = QPointF()
        self._group_drop_index = -1
        self._group_order = []
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        """Peint le bandeau de sélection multiple sous les onglets et leur texte."""
        if self._suppress_band:                 # capture d'un onglet pour l'animation
            super().paintEvent(event)
            return
        self._sync_selection_rect()
        if self._group_drag_pending and self._group_drag_moved:
            # La capsule active est masquée pendant le glisser groupé (voir
            # _sync_indicator) : on efface aussi son ancienne géométrie.
            self._indicator = QRectF()
        if not self._selection_rect.isNull():
            rect = QRectF(self._selection_rect)
            if self._selection_animating:
                energy = math.sin(math.pi * self._selection_progress)
                stretch = energy * min(8.0, rect.width() * 0.06)
                rect = rect.adjusted(-stretch / 2.0, 0.0, stretch / 2.0, 0.0)
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setClipRect(self.rect())
            accent = QColor(token("accent"))
            fill = QColor(accent)
            fill.setAlpha(66 if ThemeManager.instance().theme() == "dark" else 50)
            stroke = QColor(accent)
            stroke.setAlpha(140 if ThemeManager.instance().theme() == "dark" else 120)
            painter.setBrush(fill)
            painter.setPen(QPen(stroke, 1.0))
            painter.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), 9.0, 9.0)
            painter.end()
        if self._move_animating:
            # Pendant le trajet, les onglets sont peints à leur position interpolée.
            self._paint_tabs()
        else:
            super().paintEvent(event)
        if self._group_drag_pending and self._group_drag_moved and not self._selection_rect.isNull():
            # Contour net autour du bloc en cours de déplacement : le groupe reste
            # lisible même lorsque la souris est sur un de ses onglets.
            rect = QRectF(self._selection_rect).adjusted(0.5, 0.5, -0.5, -0.5)
            accent = QColor(token("accent"))
            glow = QColor(accent)
            glow.setAlpha(60)
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setClipRect(self.rect())
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(glow, 5.0))
            painter.drawRoundedRect(rect.adjusted(-1.0, -1.0, 1.0, 1.0), 10.0, 10.0)
            painter.setPen(QPen(accent, 1.5))
            painter.drawRoundedRect(rect, 9.0, 9.0)
            painter.end()

    def tabSizeHint(self, index: int) -> QSize:  # noqa: N802
        base = super().tabSizeHint(index)
        width = self.fontMetrics().horizontalAdvance(self.tabText(index))
        if not self.tabIcon(index).isNull():
            width += self.iconSize().width() + scaled(self.ICON_GAP)
        btn = self.tabButton(index, QTabBar.ButtonPosition.RightSide)
        if index > 0 and btn is not None:
            # Largeur = retrait du libellé + libellé + écart + croix + même retrait :
            # la croix tombe ainsi exactement à l'aplomb du padding du texte.
            width += 2 * scaled(self.EDGE) + scaled(self.CROSS_GAP) + btn.width()
        else:
            width += 2 * scaled(self.PAD)
        return QSize(max(scaled(self.MIN_WIDTH), width), base.height())

    def _close_button_spot(self, index: int, button: QWidget,
                           cell: QRectF | None = None) -> QPoint | None:
        """Position voulue d'une croix : même retrait que le libellé, axe de la capsule.

        En lecture droite-gauche, la croix passe à gauche de l'onglet pour rester du
        côté opposé au libellé.
        """
        if cell is None:
            cell = QRectF(self.tabRect(index))
        capsule = self._capsule_rect(cell)
        if cell.isEmpty() or capsule.isNull():
            return None
        if self._rtl():
            x = round(cell.left()) + scaled(self.EDGE)
        else:
            x = round(cell.right()) - scaled(self.EDGE) - button.width()
        return QPoint(x, round(capsule.center().y() - button.height() / 2))

    def place_close_buttons(self) -> None:
        """Aligne les croix sur le retrait du libellé et sur l'axe de la capsule.

        Qt colle les boutons de côté au bord de l'onglet et les centre sur la case brute,
        alors que le libellé respire après le padding et que la capsule est décalée vers le
        bas : on replace chaque croix une fois la mise en page terminée. Un changement
        d'onglet fait aussi recalculer les boutons par Qt sans passer par
        ``tabLayoutChange`` ; la croix rappelle alors cette méthode (voir ``moveEvent``).
        """
        if self._placing_close_buttons:
            return
        self._placing_close_buttons = True
        try:
            cells = self._displayed_cells()
            for index in range(1, self.count()):
                button = self.tabButton(index, QTabBar.ButtonPosition.RightSide)
                if button is None:
                    continue
                spot = self._close_button_spot(index, button, cells.get(self._tab_id(index)))
                if spot is not None and button.pos() != spot:
                    button.move(spot)
        finally:
            self._placing_close_buttons = False

    def tabLayoutChange(self) -> None:  # noqa: N802
        """Recale les croix après chaque réorganisation des onglets."""
        super().tabLayoutChange()
        self.place_close_buttons()
        if not self._selection_animating:
            self._sync_selection_rect()

    def changeEvent(self, event) -> None:  # noqa: N802
        """Recale les croix et la sélection quand la lecture change (RTL ↔ LTR)."""
        super().changeEvent(event)
        if event.type() == QEvent.Type.LayoutDirectionChange:
            self.place_close_buttons()
            if not self._selection_animating:
                self._sync_selection_rect()
            self.update()

    def minimumTabSizeHint(self, index: int) -> QSize:  # noqa: N802
        return self.tabSizeHint(index)


class _TabCloseButton(QToolButton):
    """Croix de fermeture discrète, révélée au survol de son onglet.

    Le bouton reste dans la mise en page (largeur réservée) mais devient transparent et
    insensible aux clics tant qu'il est masqué : les onglets ne sautent donc pas quand la croix
    apparaît. La zone cliquable est tout le bouton (22 px) et la croix y est centrée : cliquer
    sur le fond rond qui s'allume au survol ferme bien l'onglet.
    """

    SIZE = 22

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("TabCloseButton")
        self.setFixedSize(scaled(self.SIZE), scaled(self.SIZE))
        self.setIconSize(QSize(scaled(12), scaled(12)))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip(self.tr("Fermer l'onglet"))
        self.setAutoRaise(True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._opacity = QGraphicsOpacityEffect(self)
        self._opacity.setOpacity(0.0)
        self.setGraphicsEffect(self._opacity)
        self._icon_hover = HoverIcon(self, self.icon, self.setIcon)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

    def moveEvent(self, event) -> None:  # noqa: N802
        """Se recale si Qt replace le bouton à sa convenance (changement d'onglet)."""
        super().moveEvent(event)
        place = getattr(self.parentWidget(), "place_close_buttons", None)
        if callable(place):
            place()

    def set_active(self, active: bool) -> None:
        """Affiche ou masque la croix sans modifier l'empreinte de l'onglet."""
        active = bool(active)
        self._opacity.setOpacity(1.0 if active else 0.0)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, not active)

    def is_active(self) -> bool:
        return self._opacity.opacity() > 0.0


def _placeholder_spec(module_id: str) -> ModuleSpec:
    """Spec factice pour afficher un module dont l'import a échoué."""
    return ModuleSpec(id=module_id, name=module_id.capitalize(),
                      tagline=QCoreApplication.translate("AtlasWindow", "Ce module n'a pas pu être chargé."), icon="alert-triangle",
                      entry="", order=1000)


class _CardsColumn(QWidget):
    """Colonne des cartes : le bloc au nombre d'or, au plus les trois quarts de la page.

    La largeur vient de la page des outils (largeur du bloc de cartes) ; à défaut, la
    colonne occupe les trois quarts de la page. Elle est recentrée par le parent, ce qui
    laisse respirer les cartes au lieu de les étirer jusqu'aux bords.
    """

    WIDTH_RATIO = 0.75

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self._watching: QWidget | None = None
        self._preferred_width: int | None = None

    def showEvent(self, event) -> None:  # noqa: N802 - API Qt
        super().showEvent(event)
        parent = self.parentWidget()
        if parent is not None and parent is not self._watching:
            if self._watching is not None:
                self._watching.removeEventFilter(self)
            parent.installEventFilter(self)
            self._watching = parent
        self._fit_to_parent()

    def eventFilter(self, watched: object, event: QEvent) -> bool:  # noqa: N802 - API Qt
        if watched is self._watching and event.type() == QEvent.Type.Resize:
            self._fit_to_parent()
        return super().eventFilter(watched, event)

    def _fit_to_parent(self) -> None:
        parent = self.parentWidget()
        if parent is None:
            return
        width = max(1, round(parent.width() * self.WIDTH_RATIO))
        if self._preferred_width is not None:
            width = min(width, self._preferred_width)
        if self.width() != width or self.minimumWidth() != width:
            self.setFixedWidth(width)

    def set_preferred_width(self, width: int) -> None:
        """Rétrécit la colonne au bloc de cartes, sans jamais dépasser les trois quarts."""
        width = max(1, int(width))
        if width == self._preferred_width:
            return
        self._preferred_width = width
        self._fit_to_parent()


class _HeaderDetailLabel(QLabel):
    """Détail de l'en-tête : largeur naturelle, sans largeur minimale imposée.

    Une politique horizontale « Ignored » seule laissait la barre réduire le libellé à
    la largeur du titre « Azimut » : le sous-titre était coupé au milieu d'un mot même
    quand la place ne manquait pas. La politique « Preferred » rend au libellé sa
    largeur utile ; la largeur minimale ramenée à zéro permet à la fenêtre de rétrécir
    et au masquage automatique des détails de s'appliquer.
    """

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - API Qt
        hint = super().minimumSizeHint()
        return QSize(0, hint.height())

    def sizeHint(self) -> QSize:  # noqa: N802 - API Qt
        """Largeur naturelle du texte, sans la sous-estimation du calcul par rectangle.

        ``QLabel.sizeHint`` mesure le rectangle du texte ; pour certaines polices, il
        rend quelques pixels de moins que l'avance réelle et le libellé finissait rogné
        (« …vos médi ») alors que la barre avait la place.
        """
        hint = super().sizeHint()
        if self.wordWrap() or not self.text():
            return hint
        margins = self.contentsMargins()
        width = (self.fontMetrics().horizontalAdvance(self.text())
                 + margins.left() + margins.right() + 2 * self.margin())
        return QSize(max(hint.width(), width), hint.height())


class _BrandLogo(QLabel):
    """Emblème dont le couple d'aiguilles pivote avant l'ouverture de la note.

    Seules les deux aiguilles tournent, autour du moyeu : le cadran, les graduations
    et le circuit restent immobiles. Un disque central les faisait auparavant pivoter
    avec elles, ce qui déformait le dessin au passage.
    """

    TURN_MS = 300
    TURNED_ANGLE = 108.0

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._angle = 0.0
        self._turning = False
        self._needle_source: QPixmap | None = None
        self._turn = QVariantAnimation(self)
        self._turn.setDuration(self.TURN_MS)
        self._turn.setEasingCurve(QEasingCurve.Type.InOutCubic)
        self._turn.valueChanged.connect(lambda value: self._set_angle(float(value)))
        self._turn.finished.connect(self._on_turn_finished)

    def angle(self) -> float:
        return self._angle

    def is_turning(self) -> bool:
        return self._turning

    def set_emblem(self, base: QPixmap, needles: QPixmap | None = None) -> None:
        """Affiche l'emblème, et le rendu des aiguilles qui en tournent.

        ``needles`` vaut None quand le dessin ne s'y prête pas (icône de l'application
        de l'en-tête compact) : la rotation est alors sautée et l'aiguille revient au
        repos, sinon elle réapparaîtrait inclinée au retour de l'emblème.
        """
        super().setPixmap(base)
        self._needle_source = needles if needles is not None and not needles.isNull() else None
        if self._needle_source is None and (self._turning or abs(self._angle) > 1e-6):
            self._turn.stop()
            self._turning = False
            self._set_angle(0.0)

    def turn_to(self, angle: float) -> None:
        """Fait pivoter les aiguilles autour du moyeu."""
        self._turn.stop()
        self._turning = False
        target = float(angle)
        if self._needle_source is None:
            self._set_angle(0.0)
            return
        if (ThemeManager.instance().reduce_motion()
                or abs(target - self._angle) < 0.05):
            self._set_angle(target)
            return
        self._turn.setStartValue(self._angle)
        self._turn.setEndValue(target)
        self._turning = True
        self._turn.start()

    def _set_angle(self, angle: float) -> None:
        self._angle = angle
        self.update()

    def _on_turn_finished(self) -> None:
        self._turning = False

    def paintEvent(self, event) -> None:  # noqa: N802 - API Qt
        """Peint l'emblème immobile, puis les deux aiguilles tournées sur le moyeu.

        Le détourage ne couvre que les aiguilles : le cadran garde son orientation,
        au lieu du disque central qui faisait pivoter le circuit avec elles.
        """
        pixmap = self.pixmap()
        needles_pixmap = self._needle_source
        if (abs(self._angle) < 0.05 or needles_pixmap is None
                or pixmap is None or pixmap.isNull()):
            super().paintEvent(event)
            return
        dpr = pixmap.devicePixelRatio() or 1.0
        width = pixmap.width() / dpr
        height = pixmap.height() / dpr
        rect = QRectF((self.width() - width) / 2.0, (self.height() - height) / 2.0,
                      width, height)
        source = QRectF(pixmap.rect())
        needles, hub = icons.emblem_needles(rect)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        # Tout ce qui n'est pas aiguille est peint à sa place habituelle.
        whole = QPainterPath()
        whole.addRect(rect)
        painter.save()
        painter.setClipPath(whole.subtracted(needles))
        painter.drawPixmap(rect, pixmap, source)
        painter.restore()
        # Les aiguilles, elles, tournent d'un bloc autour du moyeu : le détourage
        # suit la rotation, si bien que seuls leurs pixels se déplacent.
        painter.save()
        painter.translate(hub)
        painter.rotate(self._angle)
        painter.translate(-hub)
        painter.setClipPath(needles)
        painter.drawPixmap(rect, needles_pixmap, QRectF(needles_pixmap.rect()))
        painter.restore()
        painter.end()


