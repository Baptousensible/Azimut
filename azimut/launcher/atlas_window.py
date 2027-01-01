"""Fenêtre principale d'Azimut : page des outils et page des journaux."""

from __future__ import annotations

import html
import math
from functools import partial
from PySide6.QtCore import QCoreApplication, QEasingCurve, QEvent, QPoint, QSize, Qt, QTimer, QVariantAnimation
from PySide6.QtGui import QAction, QColor, QGuiApplication, QKeySequence, QPalette, QShortcut
from PySide6.QtWidgets import QApplication, QButtonGroup, QGridLayout, QHBoxLayout, QLabel, QMainWindow, QMessageBox, QPushButton, QScrollArea, QSizePolicy, QTabBar, QTabWidget, QVBoxLayout, QWidget
from azimut import __version__
from azimut.core import power
from azimut.core.history import HistoryStore
from azimut.core.logs import get_logger
from azimut.core.module_spec import ModuleSpec, load_window_class
from azimut.core.screenfit import fit_to_screen
from azimut.launcher.dashboard import Dashboard, safe_resolve
from azimut.launcher.personal_note import personal_note_text
from azimut.launcher.registry import discover_with_errors
from azimut.launcher.tips_dialog import TipsPage
from azimut.ui import icons
from azimut.ui.about import about_html
from azimut.ui.app import restart_application
from azimut.ui.fonts import brand_font
from azimut.ui.glass import AuroraPanel, AuroraWindowMixin, GlassFrame, GlassSegmentedBar, GlassTabBar, LiquidButton
from azimut.ui.page_stack import SlidingPageStack
from azimut.ui.notification import PersistentNotification, SleepGuardNotification, notify_persistent
from azimut.ui.preferences_dialog import PreferencesPage
from azimut.ui.updates_ui import UpdateController, run_pending_update_on_close
from azimut.ui.theme import ThemeManager, caption_point_size, connect_theme, repolish, scaled, system_text_scale, token
from azimut.ui.widgets import GOLDEN_RATIO, IconLabel

from azimut.launcher.atlas_widgets import (  # noqa: F401 - API historique
    ModuleCard, _ToolsTabBar, _TabCloseButton, _placeholder_spec, _CardsColumn, _HeaderDetailLabel, _BrandLogo,
)

log = get_logger(__name__)

class AtlasWindow(AuroraWindowMixin, QMainWindow):
    """Azimut — le couteau suisse pour convertir, dédoublonner et ranger vos médias."""

    COLUMNS = 2
    MAX_COLUMNS = 3                    # au-delà, les cartes ne tiennent plus leur contenu
    HEADER_WORDMARK = 80
    HEADER_COMPACT = 36
    HEADER_VPAD = 21                  # marge verticale utile au repos (12 + 9 du layout)
    HEADER_VPAD_COMPACT = 13          # barre compacte : 36 + 2 × 13 = 62 px, soit −1/5
    HEADER_TITLE = 22
    HEADER_TITLE_COMPACT = 18
    # Même fin que la capsule d'onglet : 240 ms de glissement + 40 ms de stabilisation.
    HEADER_ANIMATION_MS = GlassTabBar.DURATION + GlassTabBar.PAGE_SETTLE_MS
    # Largeur d'ouverture : à 1200 px, le sélecteur Outils / Journaux
    # dispose encore de 26 px à gauche de la barre compacte « Azimut ».
    DEFAULT_WIDTH = 1200
    # 900 px : les trois rangées de cartes disposent de leur hauteur confortable
    # dès l'ouverture, avant le plafonnement éventuel à la taille de l'écran.
    DEFAULT_HEIGHT = 900
    # La carte s'envole avant que l'aiguille n'ait fini sa rotation : l'ouverture garde
    # l'élan de la fermeture au lieu d'attendre l'immobilisation du logo.
    NOTE_LEAD_MS = 150
    TAB_ICON_SIZE = 16
    TAB_ZOOM_INTERVAL_MS = 90
    TAB_ZOOM_STEPS = 8
    TAB_ZOOM_MIN = 0.70
    PAGE_TOOLS = 0
    PAGE_ACTIVITY = 1
    PAGE_TIPS = 2
    PAGE_PREFERENCES = 3

    def __init__(self, specs: list[ModuleSpec] | None = None, errors: dict[str, str] | None = None,
                 *, history_store: HistoryStore | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        if specs is None:
            specs, found = discover_with_errors()
            if errors is None:
                errors = found
        self._specs = sorted(specs, key=lambda s: (s.order, s.id))
        self._spec_by_id = {s.id: s for s in self._specs}
        self._errors = dict(errors or {})
        self._windows: dict[str, QMainWindow] = {}
        self._shutting_down = False
        self._sleep_guard_active = False
        self._sleep_guard_notification: SleepGuardNotification | None = None
        self._sleep_guard_timer = QTimer(self)
        self._sleep_guard_timer.setInterval(300)
        self._sleep_guard_timer.timeout.connect(self._sync_sleep_guard)
        self._tab_busy: set[str] = set()
        self._note_opening = False
        self._note_open_timer = QTimer(self)
        self._note_open_timer.setSingleShot(True)
        self._note_open_timer.timeout.connect(self._open_personal_note)
        self._hovered_tab = -1
        self._hover_tab_inside = False
        self._hover_tab_pos: QPoint | None = None
        self._pointer_window_pos: QPoint | None = None
        self._restoring_tab_order = False
        self._tab_zoom_step = 0
        self._tab_icon_timer = QTimer(self)
        self._tab_icon_timer.setInterval(self.TAB_ZOOM_INTERVAL_MS)
        self._tab_icon_timer.timeout.connect(self._animate_busy_tabs)
        self._header_progress = 0.0
        self._header_compact = False
        self._header_animation = QVariantAnimation(self)
        self._header_animation.setDuration(self.HEADER_ANIMATION_MS)
        self._header_animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._header_animation.valueChanged.connect(
            lambda value: self._apply_header_progress(float(value)))
        self._title_size = 0
        # Le logotype fait partie du bloc d'en-tête : il suit le zoom comme le reste.
        self._logo_size = scaled(self.HEADER_WORDMARK)
        self.cards: dict[str, ModuleCard] = {}
        self.page_buttons: dict[int, QPushButton] = {}

        self.setWindowTitle(self.tr("Azimut"))
        self.setWindowIcon(icons.app_icon())
        screen = self.screen() or QGuiApplication.primaryScreen()        # AZ-C03 : jamais plus grande que l'écran
        area = screen.availableGeometry() if screen is not None else None
        target = fit_to_screen(self.DEFAULT_WIDTH, self.DEFAULT_HEIGHT,
                               (area.width(), area.height()) if area is not None else None)
        self.resize(*target)

        self.pages = SlidingPageStack()
        self._build_pages(history_store)

        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(24, 20, 24, 16)
        # Espacement explicite : la barre d'onglets doit toucher la barre de pages. Avec
        # l'espacement global, la bande de fond entre les deux ressemblait à une barre noire
        # au-dessus des onglets dès qu'un module était ouvert en arrière-plan.
        root.setSpacing(0)
        # Barre de navigation en verre : le fond coloré se lit à travers, les commandes
        # restent nettes. Les marges donnent au bloc la respiration d'une barre flottante.
        self.header_bar = GlassFrame(radius=8)
        self.header_bar.setContentsMargins(16, self.HEADER_VPAD, 16, self.HEADER_VPAD)
        self.header_bar.setLayout(self._build_header())
        # Hôte transparent : ses marges latérales animent la largeur du bloc d'en-tête,
        # sans toucher à celle de la barre d'onglets ni de la page des outils.
        self.header_host = QWidget()
        self._header_host_layout = QHBoxLayout(self.header_host)
        self._header_host_layout.setContentsMargins(0, 0, 0, 0)
        self._header_host_layout.setSpacing(0)
        self._header_host_layout.addWidget(self.header_bar)
        self._track_pointer(self.header_host)
        root.addWidget(self.header_host)
        root.addSpacing(12)
        self._build_page_bar()

        self.warning_banner = IconLabel("", "alert-triangle", "warn_txt")
        self.warning_banner.setWordWrap(True)
        self.warning_banner.hide()
        self.warning_host = QWidget()
        warning_layout = QVBoxLayout(self.warning_host)
        warning_layout.setContentsMargins(0, 12, 0, 12)
        warning_layout.setSpacing(0)
        warning_layout.addWidget(self.warning_banner)
        self.warning_host.hide()
        root.addWidget(self.warning_host)

        root.addWidget(self.pages, 1)
        self.setCentralWidget(central)

        self._restyle()
        connect_theme(self, self._restyle)
        connect_theme(self, self._on_accessibility_changed, "accessibility_changed")
        self._update_banner()
        self._sync_header(animate=False)
        self._install_module_shortcuts()
        self._fullscreen_shortcut = QShortcut(QKeySequence("F11"), self)
        self._fullscreen_shortcut.activated.connect(self._toggle_fullscreen)
        self._build_menu()
        self._update_check_scheduled = False
        self._update_install_checked = False
        self._skip_update_on_close = False
        self._update_controller = UpdateController(self, busy_provider=lambda: bool(self._tab_busy))

    def event(self, event: QEvent) -> bool:  # noqa: N802 - API Qt
        """Le zoom suit l'écran : Qt prévient à l'affichage et à chaque changement d'écran."""
        if event.type() in (QEvent.Type.Show, QEvent.Type.ScreenChangeInternal):
            self._follow_screen(self.screen())
        return super().event(event)

    def _follow_screen(self, screen) -> None:
        """Reprend le zoom mémorisé par l'écran où la fenêtre se trouve."""
        if screen is not None:
            ThemeManager.instance().activate_screen(screen)

    def _toggle_fullscreen(self) -> None:
        """Bascule le plein écran de la fenêtre d'Azimut (F11)."""
        if self.isFullScreen():
            self.showNormal()
        else:
            self.showFullScreen()

    def _build_pages(self, history_store: HistoryStore | None) -> None:
        """Prépare la page des outils et celle de l'activité."""
        tools_content = AuroraPanel()
        tools_layout = QVBoxLayout(tools_content)
        # Même retrait horizontal que le contenu d'un module embarqué (16 px) : la grille
        # ne colle plus au bord de l'onglet. Le retrait supérieur évite que le contour
        # arrondi de la première carte ne touche le bas de l'onglet actif.
        tools_layout.setContentsMargins(16, 10, 16, 10)
        # Une seule consigne pour toute la page (elle était répétée sur les six cartes).
        self.tools_hint = QLabel(self.tr(
            "Ouvrez un module, ou déposez-y des fichiers ou des dossiers."))
        self.tools_hint.setWordWrap(True)
        self.tools_hint.setProperty("role", "muted")
        self.tools_hint.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        # La consigne occupe toute la colonne centrée : son texte ne se coupe plus
        # quand la colonne est réduite, et reste centré au-dessus des cartes.
        self.tools_hint.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        # Colonne centrale : 3/4 de la largeur, gouttière élargie entre les deux
        # colonnes, puis centrage vertical dans l'espace restant.
        cards = self._build_cards()
        self._cards_center = _CardsColumn()
        center_layout = QVBoxLayout(self._cards_center)
        center_layout.setContentsMargins(0, 0, 0, 0)
        center_layout.setSpacing(10)
        center_layout.addWidget(self.tools_hint)
        center_layout.addLayout(cards)
        centered = QHBoxLayout()
        centered.setContentsMargins(0, 0, 0, 0)
        centered.setSpacing(0)
        centered.addStretch(1)
        centered.addWidget(self._cards_center, 6)
        centered.addStretch(1)
        tools_layout.addStretch(1)
        tools_layout.addLayout(centered)
        tools_layout.addStretch(1)

        self.tools_home = QScrollArea()
        self.tools_home.setWidgetResizable(True)
        self.tools_home.setFrameShape(QScrollArea.Shape.NoFrame)
        self.tools_home.setWidget(tools_content)
        self.tools_home.viewport().installEventFilter(self)
        # Une carte peut glisser sous un curseur immobile : le halo doit suivre.
        self.tools_home.verticalScrollBar().valueChanged.connect(self._resync_card_hover)
        self.tools_home.horizontalScrollBar().valueChanged.connect(self._resync_card_hover)
        self._paint_tools_surface()
        QTimer.singleShot(0, self._fit_tools_cards)

        self.tools_page = QTabWidget()
        self.tools_page.setObjectName("ToolsTabs")
        self.tools_page.setTabBar(_ToolsTabBar(self.tools_page))   # barre dimensionnée au contenu
        self.tools_page.setTabsClosable(True)
        self.tools_page.setMovable(True)                          # glisser un onglet pour le réordonner
        tab_bar = self.tools_page.tabBar()
        tab_bar.tabMoved.connect(self._on_tools_tab_moved)
        tab_bar.selectionChanged.connect(self._on_tab_selection_changed)
        tab_bar.closeSelectedRequested.connect(self._close_selected_tabs)
        tab_bar.closeCurrentRequested.connect(self._close_current_tab)
        self.tools_page.currentChanged.connect(self._on_tools_current_changed)
        # Le style dessine une ligne claire au-dessus de la barre quand plusieurs onglets
        # sont ouverts ; elle est visible dès qu'un module est ouvert en arrière-plan.
        tab_bar.setDrawBase(False)
        tab_bar.setMouseTracking(True)
        tab_bar.setToolTip(self.tr(
            "Maj+clic ou Maj+flèches : sélectionner plusieurs onglets. "
            "Suppr : fermer l'onglet actif ou la sélection. "
            "Glissez un onglet sélectionné pour déplacer le groupe."))
        tab_bar.installEventFilter(self)
        # Suit la position locale du pointeur sur les cartes (recalage du halo au défilement,
        # sans position globale) : installé une fois la page d'onglets prête.
        self._track_pointer(self.tools_home)
        self.tools_page.addTab(self.tools_home, self.tr("Tous les outils"))
        tab_bar.setTabButton(0, QTabBar.ButtonPosition.RightSide, None)
        self.tools_page.tabCloseRequested.connect(self._close_module_tab)
        self.pages.addWidget(self.tools_page)

        # Les trois pages secondaires ne sont construites qu'à leur première visite :
        # au démarrage, elles ne coûtent ni widgets ni mise en page (~0,25 s gagnées).
        # Une page vide garde leur place dans la pile jusqu'à leur remplacement.
        self._history_store = history_store
        self._dashboard: Dashboard | None = None
        self._tips_page: TipsPage | None = None
        self._preferences_page: PreferencesPage | None = None
        for _index in (self.PAGE_ACTIVITY, self.PAGE_TIPS, self.PAGE_PREFERENCES):
            self.pages.addWidget(QWidget())

    # ── pages secondaires (construites à la demande) ─────────────────────────
    @property
    def dashboard(self) -> Dashboard:
        """Page « Journaux et historique », construite à sa première ouverture."""
        if self._dashboard is None:
            page = Dashboard(self._specs, self._history_store)
            page.binariesRefreshed.connect(self._refresh_binary_state)
            self._dashboard = page
            self.pages.replaceWidget(self.PAGE_ACTIVITY, page)
        return self._dashboard

    @property
    def tips_page(self) -> TipsPage:
        """Page « Conseils », construite à sa première ouverture."""
        if self._tips_page is None:
            page = TipsPage(self._specs)
            self._tips_page = page
            self.pages.replaceWidget(self.PAGE_TIPS, page)
        return self._tips_page

    @property
    def preferences_page(self) -> PreferencesPage:
        """Page « Préférences », construite à sa première ouverture."""
        if self._preferences_page is None:
            page = PreferencesPage(allow_restart=True)
            page.saved.connect(self._on_preferences_saved)
            page.restartRequested.connect(self.restart)
            self._preferences_page = page
            self.pages.replaceWidget(self.PAGE_PREFERENCES, page)
        return self._preferences_page

    def _ensure_page(self, index: int) -> None:
        """Construit la page secondaire demandée avant de l'afficher."""
        if index == self.PAGE_ACTIVITY:
            _page = self.dashboard
        elif index == self.PAGE_TIPS:
            _page = self.tips_page
        elif index == self.PAGE_PREFERENCES:
            _page = self.preferences_page
        else:
            _page = None
        del _page

    # ── construction ──
    def _build_header(self) -> QHBoxLayout:
        self.logo_label = _BrandLogo()
        self.logo_label.setObjectName("AtlasWordmark")
        self.logo_label.setFixedSize(self._logo_size, self._logo_size)
        self.logo_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._apply_wordmark()
        self.title_label = QLabel(self.tr("Azimut"))
        self.title_label.setObjectName("AtlasTitle")
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self._set_title_font(scaled(self.HEADER_TITLE))
        self.title_label.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        for label in (self.logo_label, self.title_label):
            label.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            label.installEventFilter(self)
        self.subtitle_label = _HeaderDetailLabel(
            self.tr("Le couteau suisse pour convertir, dédoublonner et ranger vos médias"))
        self.version_label = _HeaderDetailLabel(
            self.tr("Version {version}").format(version=__version__))
        # Les détails gardent leur largeur naturelle sans imposer de largeur minimale :
        # la fenêtre peut rétrécir assez pour déclencher leur masquage automatique, mais
        # la barre leur donne toute leur place quand elle existe.
        for label in (self.subtitle_label, self.version_label):
            label.setMinimumWidth(0)
            label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self.titles_widget = QWidget()
        self._titles_layout = QVBoxLayout(self.titles_widget)
        self._titles_layout.setContentsMargins(0, 0, 0, 0)
        self._titles_layout.setSpacing(2)
        self._titles_layout.addWidget(self.title_label)
        self._titles_layout.addWidget(self.subtitle_label)
        self._titles_layout.addWidget(self.version_label)

        # Emplacement du sélecteur de pages : dans l'en-tête quand l'agencement est
        # regroupé, vide et masqué dans l'agencement classique.
        self.header_nav_host = QWidget()
        self._header_nav_layout = QHBoxLayout(self.header_nav_host)
        self._header_nav_layout.setContentsMargins(0, 0, 0, 0)
        self._header_nav_layout.setSpacing(0)

        # Zone centrale laissée libre entre le nom et la navigation. Les notifications
        # y naissent en capsule compacte au lieu de flotter au-dessus de l'en-tête ;
        # au repos elle est transparente et ne prend aucun relief.
        self.notification_lane = QWidget()
        self.notification_lane.setObjectName("AtlasNotificationLane")
        self.notification_lane.setMinimumSize(0, 0)
        self.notification_lane.setSizePolicy(QSizePolicy.Policy.Ignored,
                                             QSizePolicy.Policy.Expanding)
        self.notification_lane.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        header = QHBoxLayout()
        header.setContentsMargins(9, 0, 9, 0)
        header.addWidget(self.titles_widget, 0, Qt.AlignmentFlag.AlignTop)
        header.addWidget(self.notification_lane, 1)
        header.addWidget(self.header_nav_host, 0, Qt.AlignmentFlag.AlignTop)
        header.insertWidget(0, self.logo_label, 0, Qt.AlignmentFlag.AlignTop)
        header.insertSpacing(1, 4)
        return header

    def _build_menu(self) -> None:
        """Menu d'application : les commandes d'Atlas ne vivent pas seulement dans l'en-tête."""
        bar = self.menuBar()
        app_menu = bar.addMenu(self.tr("Azimut"))
        about = app_menu.addAction(self.tr("À propos d'Azimut"))
        about.setMenuRole(QAction.MenuRole.AboutRole)
        about.triggered.connect(self._show_about)
        prefs = app_menu.addAction(self.tr("Préférences…"))
        prefs.setMenuRole(QAction.MenuRole.PreferencesRole)
        prefs.setShortcut("Ctrl+,")
        prefs.triggered.connect(self._on_preferences)
        app_menu.addSeparator()
        quit_action = app_menu.addAction(self.tr("Quitter"))
        quit_action.setMenuRole(QAction.MenuRole.QuitRole)
        quit_action.setShortcut(QKeySequence.StandardKey.Quit)
        quit_action.triggered.connect(self.close)

        file_menu = bar.addMenu(self.tr("Fichier"))
        close_action = file_menu.addAction(self.tr("Fermer la fenêtre"))
        close_action.setShortcut(QKeySequence.StandardKey.Close)
        close_action.triggered.connect(self.close)

        view_menu = bar.addMenu(self.tr("Présentation"))
        tools = view_menu.addAction(self.tr("Tous les outils"))
        tools.triggered.connect(lambda: self.show_page(self.PAGE_TOOLS))
        activity = view_menu.addAction(self.tr("Journaux et historique"))
        activity.triggered.connect(lambda: self.show_page(self.PAGE_ACTIVITY))
        view_menu.addSeparator()
        tips = view_menu.addAction(self.tr("Conseils de démarrage…"))
        tips.triggered.connect(self._on_tips)
        theme = view_menu.addAction(self.tr("Basculer entre thème sombre et clair"))
        theme.setShortcut(QKeySequence("Ctrl+T"))
        theme.triggered.connect(lambda: ThemeManager.instance().toggle())
        view_menu.addSeparator()
        zoom_in = view_menu.addAction(self.tr("Agrandir le texte"))
        zoom_in.setShortcut(QKeySequence("Ctrl++"))
        zoom_in.triggered.connect(lambda: ThemeManager.instance().set_zoom(ThemeManager.instance().zoom() + 0.1))
        zoom_out = view_menu.addAction(self.tr("Réduire le texte"))
        zoom_out.setShortcut(QKeySequence("Ctrl+-"))
        zoom_out.triggered.connect(lambda: ThemeManager.instance().set_zoom(ThemeManager.instance().zoom() - 0.1))

        window_menu = bar.addMenu(self.tr("Fenêtre"))
        minimize = window_menu.addAction(self.tr("Réduire"))
        minimize.setShortcut(QKeySequence("Ctrl+M"))
        minimize.triggered.connect(self.showMinimized)
        zoom_window = window_menu.addAction(self.tr("Zoom"))
        zoom_window.triggered.connect(
            lambda: self.showNormal() if self.isMaximized() else self.showMaximized())

        help_menu = bar.addMenu(self.tr("Aide"))
        updates = help_menu.addAction(self.tr("Vérifier les mises à jour…"))
        updates.triggered.connect(self._check_updates)
        help_menu.addSeparator()
        help_action = help_menu.addAction(self.tr("Conseils de démarrage"))
        help_action.triggered.connect(self._on_tips)

    def _check_updates_quietly(self) -> None:
        """Vérification différée après l'accueil ; silencieuse en cas d'échec."""
        if self._shutting_down or not self.isVisible():
            return
        self._update_controller.check(manual=False)

    def _check_updates(self) -> None:
        """Vérification demandée par le menu : le résultat est toujours expliqué."""
        self._update_controller.check(manual=True)

    def _show_about(self) -> None:
        QMessageBox.about(self, self.tr("À propos d'Azimut"), about_html())

    def _install_module_shortcuts(self) -> None:
        """Ctrl+1…9 ouvre le n-ième module ; Ctrl+Maj+1…9 l'ouvre en arrière-plan."""
        for position, spec in enumerate(self._specs[:9], start=1):
            QShortcut(QKeySequence(f"Ctrl+{position}"), self,
                      activated=lambda sid=spec.id: self.open_module(sid))
            QShortcut(QKeySequence(f"Ctrl+Shift+{position}"), self,
                      activated=lambda sid=spec.id: self.open_module(sid, background=True))

    def _apply_wordmark(self) -> None:
        """Affiche l'emblème seul ; le nom est porté par le titre à côté."""
        if self._header_progress >= 0.5:
            # En-tête compact : l'emblème linéaire est trop fin, on garde le pictogramme historique.
            self.logo_label.set_emblem(icons.app_icon().pixmap(self._logo_size, self._logo_size))
            return
        # Hauteur logique : brand_emblem applique déjà la densité de l'écran.
        pixmap, needles = icons.brand_emblem(self._logo_size, ThemeManager.instance().theme())
        if pixmap.isNull():
            self.logo_label.set_emblem(icons.pixmap("globe", min(34, self._logo_size), "primary"))
            return
        self.logo_label.set_emblem(pixmap, needles)

    def _set_title_font(self, size: int) -> None:
        """Applique le lettrage du logotype au titre, à la taille courante.

        La taille est en pixels : elle suit donc aussi la taille de texte du système,
        sans quoi « Azimut » restait figé quand le reste de l'interface grandissait.
        """
        size = max(1, round(size * system_text_scale()))
        font = brand_font(size)
        current = self.title_label.font()
        if (size == self._title_size and current.family() == font.family()
                and current.pixelSize() == font.pixelSize() and current.weight() == font.weight()):
            return
        self._title_size = size
        # Une repose de la feuille de style rend parfois au libellé la police de sa
        # construction : comparer la police réelle, pas seulement la taille voulue.
        self.title_label.setFont(font)
        # Sans ce minimum, la politique « Maximum » du libellé le laisse à son ancienne
        # largeur et « Azimut » est rogné après une augmentation du zoom.
        # Le minimum est remis à zéro avant d'être relu : Qt élargit le sizeHint de la
        # largeur minimale courante, si bien qu'une simple relecture figeait le libellé
        # au plus grand cran visité — à 80 % après 150 %, le titre gardait 127 px pour
        # 69 px de texte et l'en-tête réservait la place du cran supérieur (AZ-C10).
        self.title_label.setMinimumWidth(0)
        self.title_label.setMinimumWidth(self.title_label.sizeHint().width())

    def _apply_header_progress(self, progress: float) -> None:
        """Applique la taille compacte du logo et du titre pour une valeur de 0 à 1."""
        self._header_progress = max(0.0, min(1.0, progress))
        # Le padding vertical diminue avec la barre : la hauteur compacte perd
        # exactement un cinquième de sa hauteur, sans toucher au contenu.
        # Les métriques du bloc (marges, logo, titre) sont mises à l'échelle du zoom :
        # sinon l'en-tête gardait exactement la même hauteur à 80 % et à 125 %.
        pad = round(scaled(self.HEADER_VPAD
                           + (self.HEADER_VPAD_COMPACT - self.HEADER_VPAD) * self._header_progress))
        if self.header_bar.contentsMargins().top() != pad:
            self.header_bar.setContentsMargins(16, pad, 16, pad)
        # Le nom reste « Azimut » : seule sa taille suit le compactage de l'en-tête.
        size = round(scaled(self.HEADER_WORDMARK
                            + (self.HEADER_COMPACT - self.HEADER_WORDMARK) * self._header_progress))
        if size != self._logo_size:
            self._logo_size = size
            self.logo_label.setFixedSize(size, size)
            self._apply_wordmark()
        self._set_title_font(round(scaled(self.HEADER_TITLE
                                         + (self.HEADER_TITLE_COMPACT - self.HEADER_TITLE) * self._header_progress)))
        # En-tête compact : « Azimut » se cale sur l'axe du logo réduit. Le retrait suit
        # la taille du logo, donc le titre glisse au lieu de sauter quand l'animation part.
        gap = max(0.0, (size - self.title_label.sizeHint().height()) / 2.0)
        self._titles_layout.setContentsMargins(0, round(gap * self._header_progress), 0, 0)
        show_details = self._header_progress <= 0.1 and self._header_details_fit()
        for label in (self.subtitle_label, self.version_label):
            if label.isHidden() == show_details:
                label.setVisible(show_details)
        notice = getattr(self, "_sleep_guard_notification", None)
        if notice is not None:
            notice.reposition()

    def _header_details_fit(self) -> bool:
        """Le sous-titre et la version tiennent-ils à côté de la navigation ?"""
        layout = self.header_bar.layout()
        if layout is None:
            return False
        bar_margins = self.header_bar.contentsMargins()
        layout_margins = layout.contentsMargins()
        chrome = (bar_margins.left() + bar_margins.right()
                  + layout_margins.left() + layout_margins.right()
                  + layout.spacing() * 3 + scaled(4) + scaled(8))
        switch = self.page_switch.sizeHint().width()
        labels = max(self.title_label.sizeHint().width(),
                     self.subtitle_label.sizeHint().width(),
                     self.version_label.sizeHint().width())
        needed = self.logo_label.width() + labels + switch + chrome
        return self.header_bar.width() >= needed
    def _sync_header(self, animate: bool = True) -> None:
        """Compacte l'en-tête dès qu'un onglet de module est ouvert.

        Le sélecteur de pages reste dans l'en-tête : seul le bloc rétrécit, sans
        changement de parent ni saut de mise en page.
        """
        animate = animate and not ThemeManager.instance().reduce_motion()
        compact = self.tools_page.count() > 1
        target = 1.0 if compact else 0.0
        if compact == self._header_compact:
            if not animate:
                self._apply_header_progress(target)
            return
        self._header_compact = compact
        animation = self._header_animation
        animation.stop()
        if not animate:
            self._apply_header_progress(target)
            return
        animation.setStartValue(self._header_progress)
        animation.setEndValue(target)
        animation.start()

    def _build_page_bar(self) -> None:
        """Crée les boutons de navigation et les place dans l'en-tête."""
        self.page_group = QButtonGroup(self)
        self.page_group.setExclusive(True)
        self.page_switch = GlassSegmentedBar()
        self.page_switch.setAccessibleName(self.tr("Navigation d'Azimut"))
        self._page_icons = {
            self.PAGE_TOOLS: "grid",
            self.PAGE_ACTIVITY: "list",
            self.PAGE_TIPS: "info",
            self.PAGE_PREFERENCES: "gears",
        }
        # Le catalogue existant connaît « Préférences… » (menu) ; pour l'onglet, on
        # retire l'ellipse afin de garder le libellé court et traduit.
        prefs_label = self.tr("Préférences…").removesuffix("…")
        for index, text, tip in (
            (self.PAGE_TOOLS, self.tr("Outils"), self.tr("Afficher les outils Azimut")),
            (self.PAGE_ACTIVITY, self.tr("Journaux et historique"),
             self.tr("Afficher l'historique, le journal et les binaires")),
            (self.PAGE_TIPS, self.tr("Conseils"),
             self.tr("Afficher l'ordre conseillé pour traiter un export Google Photos")),
            (self.PAGE_PREFERENCES, prefs_label,
             self.tr("Apparence, langue et outils externes")),
        ):
            button = LiquidButton(text)
            button.setObjectName("AtlasPageButton")
            button.setCheckable(True)
            button.setProperty("kind", "secondary")
            button.setToolTip(tip)
            button.clicked.connect(lambda _checked=False, i=index: self.show_page(i))
            self.page_group.addButton(button, index)
            self.page_buttons[index] = button
            self.page_switch.add_button(button)
        self._header_nav_layout.addWidget(self.page_switch, 0, Qt.AlignmentFlag.AlignTop)
        self.show_page(self.PAGE_TOOLS)

    def show_page(self, index: int) -> None:
        """Affiche l'une des quatre pages d'Azimut."""
        if not 0 <= index < self.pages.count():
            return
        self._ensure_page(index)
        self.pages.setCurrentIndex(index)
        if index == self.PAGE_PREFERENCES:
            self.preferences_page.refresh()
        self._refresh_page_buttons()

    def show_tips(self, section: int | None = None) -> None:
        """Affiche la page Conseils, sur la section demandée si elle est précisée."""
        self.show_page(self.PAGE_TIPS)
        if section is not None:
            self.tips_page.show_section(section)

    def _refresh_page_buttons(self) -> None:
        """Synchronise l'état visuel des boutons avec la page affichée."""
        current = self.pages.currentIndex()
        for index, button in self.page_buttons.items():
            active = index == current
            button.setChecked(active)
            button.setProperty("kind", "primary" if active else "secondary")
            name = self._page_icons.get(index, "grid")
            button.setIcon(icons.icon(name, "text" if active else "muted", scaled(18)))
            repolish(button)
        switch = getattr(self, "page_switch", None)
        if switch is not None:
            switch.set_current(current)

    def _build_cards(self) -> QGridLayout:
        grid = QGridLayout()
        grid.setHorizontalSpacing(28)
        grid.setVerticalSpacing(12)
        self._cards_grid = grid
        self._card_order: list[ModuleCard] = []
        entries: list[tuple[ModuleSpec, str]] = [(s, "") for s in self._specs]
        entries += [(_placeholder_spec(mid), msg) for mid, msg in self._errors.items()
                    if mid not in self._spec_by_id]
        if not entries:
            grid.addWidget(QLabel(self.tr("Aucun module disponible.")), 0, 0)
        for spec, error in entries:
            card = ModuleCard(spec)
            if error:
                card.set_error(error)
            card.openRequested.connect(self.open_module)
            card.backgroundOpenRequested.connect(partial(self.open_module, background=True))
            card.pathsDropped.connect(self.open_module)
            self.cards[spec.id] = card
            self._card_order.append(card)
        self._card_columns = 0
        self._card_row_minimums = 0
        self._place_cards(self.COLUMNS)
        return grid

    def _place_cards(self, columns: int) -> None:
        """Range les cartes en `columns` colonnes, sans toucher à leur ordre."""
        grid = getattr(self, "_cards_grid", None)
        if grid is None or columns == self._card_columns:
            return
        while grid.count():
            grid.takeAt(0)
        for index, card in enumerate(self._card_order):
            # Pas d'alignement vertical : la hauteur de rangée vaut celle des cartes
            # (voir `_card_row_minimums`), sinon Qt centre sur un indice de taille
            # différent de la taille figée et décale les cartes de quelques pixels.
            grid.addWidget(card, index // columns, index % columns,
                           Qt.AlignmentFlag.AlignHCenter)
        # Aucune colonne ne s'étire : la largeur vient du format au nombre d'or.
        for column in range(max(columns, self._card_columns)):
            grid.setColumnStretch(column, 0)
        self._card_columns = columns

    # ── style ──
    def _paint_tools_surface(self) -> None:
        """Peint la page des outils avec la surface de l'onglet actif.

        Le contenu du défilement repeint sa propre palette par-dessus le viewport : on
        applique donc la surface aux deux, ce qui couvre aussi la bande de la barre de
        défilement et fait disparaître la rupture sous l'onglet.
        """
        tools_home = getattr(self, "tools_home", None)
        if tools_home is None:
            return
        surface = QColor(token("surface"))
        for target in (tools_home, tools_home.viewport(), tools_home.widget()):
            if target is None:
                continue
            target.setBackgroundRole(QPalette.ColorRole.Base)
            target.setAutoFillBackground(True)
            palette = target.palette()
            palette.setColor(QPalette.ColorRole.Base, surface)
            palette.setColor(QPalette.ColorRole.Window, surface)
            target.setPalette(palette)

    def _on_accessibility_changed(self) -> None:
        """Le verre et les animations changent sans changement de thème : on recale tout."""
        if ThemeManager.instance().reduce_motion():
            self._stop_tab_icon_timer()
            for module_id in list(self._tab_busy):
                self._set_tab_icon(module_id)          # icône à taille normale, sans respiration
        self._restyle()
        self._sync_header(animate=False)

    def _restyle(self, _name: str = "") -> None:
        self._apply_wordmark()
        self._paint_tools_surface()
        self._refresh_page_buttons()
        self._refresh_module_tab_icons()
        self._refresh_tab_close_icons()
        bar = self.tools_page.tabBar()
        for i in range(bar.count()):                 # le zoom change la largeur des onglets
            bar.setTabText(i, bar.tabText(i))
        self._refresh_tab_selection_text()
        muted = f"color: {token('muted')};"
        self.subtitle_label.setStyleSheet(muted)
        self.version_label.setStyleSheet(muted + f" font-size: {caption_point_size():g}pt;")
        self.warning_banner.setStyleSheet(
            f"background: {token('warn_bg')}; color: {token('warn_txt')}; "
            "border-radius: 8px; padding: 8px 12px;")
        self._apply_header_progress(self._header_progress)   # le zoom change la place disponible
        QTimer.singleShot(0, self._fit_tools_cards)

    def _fit_tools_cards(self) -> None:
        """Donne aux cartes le format au nombre d'or qui tient dans la page.

        La hauteur suit l'espace vertical disponible et la largeur en découle
        (largeur / φ) : les cartes ne s'aplatissent plus en bandeau sur un grand écran
        et ne se tassent plus sur un écran court. Le nombre de colonnes augmente tant
        que la carte reste au-dessus de la largeur que réclame son contenu : six outils
        passent ainsi de trois rangées de deux à deux rangées de trois sur un grand écran.
        """
        # L'appel est différé : la fenêtre ou une carte peut avoir été détruite entre
        # l'émission du signal et l'exécution du callback (fermeture, changement de test).
        from shiboken6 import isValid

        tools_home = getattr(self, "tools_home", None)
        grid = getattr(self, "_cards_grid", None)
        center = getattr(self, "_cards_center", None)
        cards = getattr(self, "_card_order", None)
        if (not isValid(self) or tools_home is None or grid is None or center is None
                or not cards or not isinstance(cards, list)
                or not isValid(tools_home) or not isValid(grid) or not isValid(center)):
            return
        viewport_height = tools_home.viewport().height()
        page = tools_home.widget()
        if viewport_height <= 0 or page is None or page.width() <= 0:
            return
        margins = page.layout().contentsMargins()
        # La hauteur allouée comprend le padding du style, contrairement à
        # heightForWidth : on prend la hauteur réelle une fois la page posée.
        # Hauteur utile de la consigne : celle que le texte réclame, jamais un étirement.
        # Tant que la grille n'est pas posée, l'étiquette peut s'étirer et annoncer 250 px,
        # ce qui rétrécissait toutes les cartes (bouton « Ouvrir » rogné). Mais elle peut
        # aussi garder la hauteur de son texte mis en page avant un rétrécissement : on
        # borne donc la valeur lue par ce que le texte et sa largeur autorisent.
        hint_height = max(self.tools_hint.heightForWidth(self.tools_hint.width()),
                          self.tools_hint.sizeHint().height())
        space = (viewport_height - margins.top() - margins.bottom()
                 - hint_height - center.layout().spacing())
        geometry = self._golden_grid(len(cards), round(page.width() * _CardsColumn.WIDTH_RATIO), space)
        # Le bloc suit le zoom : à 90 %, les cartes perdent 10 % de leur largeur. Le nombre
        # d'or reste la cible, mais la hauteur ne peut pas descendre sous ce que le contenu
        # réclame à cette largeur (textes repliés, pastilles, bouton « Ouvrir ») : sous
        # 100 %, c'est cette borne qui l'emporte et le format s'écarte un peu de l'or.
        # Au-delà de 100 %, les cartes remplissent déjà la page ; grandir n'ajouterait que
        # du défilement.
        scale = min(1.0, ThemeManager.instance().zoom())
        signature = (geometry, scale)
        if geometry is None or signature == getattr(self, "_fitted_cards", None):
            return
        self._fitted_cards = signature
        columns, width, height = geometry
        if scale < 1.0:
            width = max(1, round(width * scale))
            needed = max((card.content_height(width) for card in cards), default=0)
            height = max(round(height * scale), needed)
        self._place_cards(columns)
        center.set_preferred_width(columns * width + grid.horizontalSpacing() * (columns - 1))
        for card in cards:
            if isValid(card):
                card.set_card_geometry(width, height)
        # La grille est un layout imbriqué : sans hauteur de rangée explicite, la colonne
        # reçoit parfois moins que la hauteur des cartes (indice de taille périmé) et les
        # rangées se chevauchent, rognant le bouton « Ouvrir ». On fige donc les rangées à
        # la hauteur des cartes et on réserve la hauteur du bloc ; si elle dépasse la page,
        # le défilement prend le relais.
        rows = math.ceil(len(cards) / columns)
        for row in range(self._card_row_minimums):
            grid.setRowMinimumHeight(row, 0)             # colonnes changées : pas de rangée fantôme
        for row in range(rows):
            grid.setRowMinimumHeight(row, height)
        self._card_row_minimums = rows
        center.setMinimumHeight(hint_height + center.layout().spacing()
                                + rows * height + grid.verticalSpacing() * (rows - 1))
        center.layout().invalidate()
        center.layout().activate()
        # La largeur préférée du bloc vient de changer : sans relancer aussi le layout de la
        # page, le centrage n'est appliqué qu'au tour suivant de la boucle d'événements (le
        # bloc s'affiche un instant décalé d'un pixel, et les mesures de géométrie varient
        # selon le moment où on les prend).
        page.layout().activate()
        self._resync_card_hover()

    def _resync_card_hover(self) -> None:
        """Recale le halo des cartes après un défilement ou une remise en page.

        Le curseur peut rester immobile pendant que la grille bouge : ni Enter ni Leave
        n'est alors envoyé, et une carte qui n'est plus dessous garderait son halo.
        """
        cards = getattr(self, "cards", None)
        if not cards:
            return
        under = self._widget_under_pointer() if getattr(self, "_pointer_window_pos", None) is not None else None
        for card in cards.values():
            card.sync_hover(under)

    def _track_pointer(self, root: QWidget) -> None:
        """Suit la position locale du pointeur dans tout un sous-arbre (sans position globale)."""
        try:
            widgets = [root, *root.findChildren(QWidget)]
        except RuntimeError:
            return
        for widget in widgets:
            try:
                widget.installEventFilter(self)
                widget.setMouseTracking(True)
            except RuntimeError:
                continue

    def _widget_under_pointer(self) -> QWidget | None:
        """Widget sous la dernière position locale connue du pointeur (sans position globale)."""
        pos = getattr(self, "_pointer_window_pos", None)
        root = self.centralWidget()
        if pos is None or root is None:
            return None
        local = root.mapFrom(self, pos)
        if not root.rect().contains(local):
            return None
        widget: QWidget = root
        while True:
            child = widget.childAt(local)
            if child is None or child is widget:
                return widget
            local = child.mapFrom(widget, local)
            widget = child

    def _remember_pointer(self, watched: object, event: QEvent) -> None:
        """Mémorise la position du pointeur dans la fenêtre (Wayland : pas de position globale)."""
        if not isinstance(watched, QWidget):
            return
        local = self._event_point(event)
        if local is None:
            return
        try:
            if watched is self:
                self._pointer_window_pos = local
            elif self.isAncestorOf(watched):
                self._pointer_window_pos = watched.mapTo(self, local)
        except RuntimeError:
            return

    def _golden_grid(self, count: int, cap: int, space: int) -> tuple[int, int, int] | None:
        """Choisit (colonnes, largeur, hauteur) au nombre d'or pour `count` cartes.

        La hauteur de chaque carte vient de l'espace vertical, sa largeur en découle :
        le format reste doré quelle que soit la fenêtre. Parmi les dispositions qui
        laissent les cartes au-dessus de leur largeur et de leur hauteur minimales, on
        garde celle qui remplit le plus la largeur, à condition qu'elle occupe au moins
        la moitié de la hauteur — sinon le bloc flotte au milieu d'une page vide. Si
        aucune ne tient (fenêtre courte, zoom élevé), on retombe sur les deux colonnes
        d'autrefois remplies par la hauteur : la page défile alors comme avant.
        """
        if count <= 0 or cap <= 0 or space <= 0:
            return None
        grid = self._cards_grid
        gap = grid.horizontalSpacing()
        row_gap = grid.verticalSpacing()
        max_width = scaled(ModuleCard.CARD_MAX_WIDTH)
        min_height = scaled(ModuleCard.CARD_MIN_HEIGHT)
        max_height = scaled(ModuleCard.CARD_MAX_HEIGHT)
        # Largeur plancher : le contenu de la carte la plus large, plus ses marges. Elle
        # suit le zoom et les textes traduits, sans figer un seuil arbitraire.
        content = max((card.minimumSizeHint().width() for card in self._card_order), default=0)
        min_width = max(scaled(ModuleCard.CARD_MIN_WIDTH), content + scaled(32))
        candidates: list[tuple[int, int, int, float]] = []
        for columns in range(1, min(self.MAX_COLUMNS, count) + 1):
            rows = math.ceil(count / columns)
            cell_height = (space - row_gap * (rows - 1)) // rows
            cell_width = (cap - gap * (columns - 1)) // columns
            width = min(cell_width, max_width, round(cell_height * GOLDEN_RATIO))
            height = min(cell_height, max_height, round(width / GOLDEN_RATIO))
            if height < min_height:
                # La carte ne descend jamais sous sa hauteur minimale : quitte à
                # déborder un peu la page (qui défile), le format doré est conservé.
                # Si la largeur disponible ne permet pas ce format à cette hauteur,
                # cette disposition est écartée au profit d'une autre.
                golden_width = round(min_height * GOLDEN_RATIO)
                if golden_width <= min(cell_width, max_width):
                    width = golden_width
                else:
                    # Colonne plus étroite que le format minimal : on ne l'accepte
                    # que si le contenu dépasse vraiment la hauteur dorée (zoom
                    # élevé). Sinon, inutile de casser le nombre d'or.
                    narrow_width = min(cell_width, max_width)
                    narrow_needed = max((card.content_height(narrow_width)
                                         for card in self._card_order), default=0)
                    if narrow_needed <= height:
                        continue
                    width = narrow_width
                height = min_height
            # Hauteur réellement réclamée par le contenu à cette largeur (les taglines
            # se replient) : elle grandit avec le zoom, contrairement à un seuil figé.
            needed = max((card.content_height(width) for card in self._card_order), default=0)
            if width < min_width:
                continue
            if height < needed:
                # Un zoom élevé peut demander quelques pixels de plus que le format
                # doré sans pour autant justifier de perdre une colonne : si la rangée
                # disponible les offre, la carte s'allonge un peu et garde sa colonne.
                if needed > cell_height:
                    continue
                height = needed
            block_height = rows * height + row_gap * (rows - 1)
            candidates.append((columns, width, height, block_height / space))
        if candidates:
            # Une grille large ne doit pas laisser la page à moitié vide en hauteur.
            dense = [candidate for candidate in candidates if candidate[3] >= 0.5]
            if dense:
                columns, width, height, _fill = max(dense, key=lambda c: c[0])
                return columns, width, height
            columns, width, height, _fill = max(candidates, key=lambda c: c[3])
            return columns, width, height
        columns = min(self.COLUMNS, count)
        rows = math.ceil(count / columns)
        width = max(1, min(max_width, (cap - gap * (columns - 1)) // columns))
        needed = max((card.content_height(width) for card in self._card_order), default=0)
        # Le repli ne comprime pas la carte sous ce que son contenu réclame : c'est la
        # page qui défile, jamais le texte qui se coupe.
        height = max(min_height, min(max_height,
                                    max(needed, (space - row_gap * (rows - 1)) // rows)))
        return columns, width, height

    # ── binaires ──
    def _update_banner(self) -> None:
        """Avertissement non bloquant si un binaire requis est absent."""
        missing: dict[str, list[str]] = {}
        for spec in self._specs:
            for name in spec.requires:
                info = safe_resolve(name)
                if info is None or not info.available:
                    missing.setdefault(name, []).append(spec.name)
        if not missing:
            self.warning_banner.hide()
            self.warning_host.hide()
            return
        parts = [f"{name} ({', '.join(users)})" for name, users in missing.items()]
        self.warning_banner.setText(self.tr(
            "Binaire(s) requis introuvable(s) : {list}. Indiquez leur chemin dans « Préférences… » "
            "ou déposez-les dans le dossier bin/.").format(list=" · ".join(parts)))
        self.warning_banner.show()
        self.warning_host.show()

    def _refresh_binary_state(self) -> None:
        for card in self.cards.values():
            card.refresh_binaries()
        self._update_banner()

    def _on_tips(self) -> None:
        """Affiche le guide de démarrage dans la navigation principale."""
        self.show_tips()

    def _show_personal_note(self) -> None:
        """Ouvre ou referme la note personnelle depuis le titre ou le logo.

        Le texte est long : il apparaît dans une notification permanente, dans le style
        des toasts d'Azimut. Un nouveau clic sur le titre ou le logo la referme ; la
        croix de la carte fait la même chose. À l'ouverture, les aiguilles de l'emblème
        pivotent vers le bas et le splash sort du logo sans attendre qu'elles
        s'immobilisent ; à la fermeture, la carte se referme puis elles reviennent.
        """
        card = getattr(self, "_azimut_persistent_notification", None)
        if isinstance(card, PersistentNotification):
            if card.is_open():
                card.close_persistent()
            return
        if self._note_opening:
            return
        text = personal_note_text()
        if not text:
            return
        self._note_opening = True
        self.logo_label.turn_to(self.logo_label.TURNED_ANGLE)
        if ThemeManager.instance().reduce_motion():
            self._open_personal_note()
            return
        # La carte décolle pendant que l'aiguille achève sa rotation : l'ouverture
        # garde l'élan de la fermeture au lieu d'attendre la fin du geste.
        self._note_open_timer.start(self.NOTE_LEAD_MS)

    def _open_personal_note(self) -> None:
        self._note_opening = False
        if isinstance(getattr(self, "_azimut_persistent_notification", None),
                      PersistentNotification):
            return
        card = notify_persistent(self, self.tr("Merci !"), personal_note_text(),
                                 anchor=self.logo_label)
        if isinstance(card, PersistentNotification):
            card.closed.connect(self._return_personal_note_logo)

    def _return_personal_note_logo(self) -> None:
        """Ramène l'aiguille en place une fois la carte refermée."""
        self._note_opening = False
        self.logo_label.turn_to(0.0)

    def _on_preferences(self) -> None:
        """Affiche les préférences dans la navigation principale."""
        self.show_page(self.PAGE_PREFERENCES)

    def _on_preferences_saved(self) -> None:
        """Une sauvegarde dans l'onglet Préférences rafraîchit les états de binaires."""
        if self._dashboard is not None:
            self._dashboard.binaries_tab.reload()
        self._refresh_binary_state()

    # ── ouverture des modules ──
    def _module_tab_index(self, window: QWidget) -> int:
        """Index de l'onglet d'un module, ou -1 si la fenêtre n'est plus dans Azimut."""
        try:
            return self.tools_page.indexOf(window)
        except RuntimeError:                   # objet C++ déjà détruit
            return -1

    def _set_tab_icon(self, module_id: str, scale: float = 1.0) -> None:
        """Pose le pictogramme du module : orange sur l'onglet actif, gris en arrière-plan."""
        spec = self._spec_by_id.get(module_id)
        window = self._windows.get(module_id)
        if spec is None or window is None or not icons.available(spec.icon):
            return
        index = self._module_tab_index(window)
        if index < 0:
            return
        active = index == self.tools_page.currentIndex()
        color = "accent" if active or module_id in self._tab_busy else "muted"
        self.tools_page.setTabIcon(
            index, icons.icon(spec.icon, token(color), scaled(self.TAB_ICON_SIZE), scale=scale))

    def _on_module_busy(self, module_id: str, busy: bool) -> None:
        """Anime l'icône de l'onglet pendant l'exécution d'un traitement."""
        if self._shutting_down:
            return
        if busy:
            if module_id not in self._windows:
                return
            self._tab_busy.add(module_id)
            self._tab_zoom_step = 0
            self._set_tab_icon(module_id)
            if not ThemeManager.instance().reduce_motion() and not self._tab_icon_timer.isActive():
                self._tab_icon_timer.start()
        else:
            self._tab_busy.discard(module_id)
            self._set_tab_icon(module_id)
            if not self._tab_busy:
                self._stop_tab_icon_timer()

    def _animate_busy_tabs(self) -> None:
        """Fait respirer la taille des icônes des modules occupés, sans déplacer les onglets."""
        if not self._tab_busy:
            self._stop_tab_icon_timer()
            return
        self._tab_zoom_step = (self._tab_zoom_step + 1) % (self.TAB_ZOOM_STEPS + 1)
        half = self.TAB_ZOOM_STEPS / 2
        amount = 1.0 - abs(self._tab_zoom_step - half) / half
        scale = 1.0 - (1.0 - self.TAB_ZOOM_MIN) * amount
        for module_id in list(self._tab_busy):
            self._set_tab_icon(module_id, scale)

    def _forget_module_busy(self, module_id: str) -> None:
        """Oublie l'état d'animation d'un onglet retiré."""
        self._tab_busy.discard(module_id)
        if self._shutting_down:
            # Pendant la fermeture, le minuteur peut déjà être détruit par Qt.
            return
        if not self._tab_busy:
            self._stop_tab_icon_timer()

    def _stop_tab_icon_timer(self) -> None:
        """Arrête l'animation des onglets, même si Qt a déjà détruit le minuteur.

        À la fermeture, ``closeEvent`` laisse Qt détruire les enfants C++ avant
        certains signaux différés : ``stop()`` levait alors ``RuntimeError``
        (« Internal C++ object (QTimer) already deleted »).
        """
        try:
            self._tab_icon_timer.stop()
        except RuntimeError as exc:                   # minuteur déjà détruit par Qt
            log.debug("Arrêt du minuteur d'onglets ignoré : %s", exc)

    def _refresh_module_tab_icons(self) -> None:
        """Réapplique l'icône du thème aux onglets ouverts."""
        for module_id in self._windows:
            self._set_tab_icon(module_id)

    def _set_tab_close_icon(self, button: _TabCloseButton) -> None:
        """Croix Papicons rouge du thème ; repli texte si l'icône manque."""
        button.setIcon(icons.icon("cross", "muted", scaled(12)))
        button.setText("" if icons.available("cross") else "×")

    def _install_tab_close_button(self, index: int) -> None:
        """Remplace la croix native de Qt par la croix thémée, masquée hors survol."""
        if index <= 0:
            return
        button = _TabCloseButton(self.tools_page.tabBar())
        self._set_tab_close_icon(button)
        button.installEventFilter(self)
        button.clicked.connect(partial(self._close_tab_from_button, button))
        bar = self.tools_page.tabBar()
        bar.setTabButton(index, QTabBar.ButtonPosition.RightSide, button)
        if isinstance(bar, _ToolsTabBar):
            bar.place_close_buttons()
        selected = isinstance(bar, _ToolsTabBar) and bar.is_selected(index)
        button.set_active(index == self._hovered_tab or selected)
        self._update_tab_close_tooltip(button, index)

    def _refresh_tab_close_icons(self) -> None:
        """Réapplique la teinte rouge aux boutons de fermeture après un changement de thème."""
        bar = self.tools_page.tabBar()
        for index in range(1, bar.count()):
            button = bar.tabButton(index, QTabBar.ButtonPosition.RightSide)
            if isinstance(button, _TabCloseButton):
                button.setFixedSize(scaled(_TabCloseButton.SIZE), scaled(_TabCloseButton.SIZE))
                button.setIconSize(QSize(scaled(12), scaled(12)))
                self._set_tab_close_icon(button)
        if isinstance(bar, _ToolsTabBar):
            bar.place_close_buttons()
        self._refresh_tab_selection_text()

    def _tab_button_index(self, button: _TabCloseButton) -> int:
        bar = self.tools_page.tabBar()
        for index in range(bar.count()):
            if bar.tabButton(index, QTabBar.ButtonPosition.RightSide) is button:
                return index
        return -1

    def _close_tab_from_button(self, button: _TabCloseButton, *_checked: object) -> None:
        index = self._tab_button_index(button)
        if index > 0:
            bar = self.tools_page.tabBar()
            if isinstance(bar, _ToolsTabBar) and bar.is_selected(index) and bar.selection_count() > 1:
                self._close_selected_tabs()
            else:
                self._close_module_tab(index)

    def _on_tools_current_changed(self, _index: int) -> None:
        """Teinte l'icône de l'onglet actif et rend les autres à leur gris."""
        self._refresh_module_tab_icons()

    def _on_tools_tab_moved(self, _from: int, _to: int) -> None:
        """Garde « Tous les outils » en tête, même si un module est déposé avant lui."""
        if self._restoring_tab_order:
            return
        self._set_hovered_tab(-1)
        bar = self.tools_page.tabBar()
        home = self.tools_page.indexOf(self.tools_home)
        if home <= 0:
            return
        self._restoring_tab_order = True
        try:
            bar.moveTab(home, 0)
        finally:
            self._restoring_tab_order = False

    def _set_hovered_tab(self, index: int, *, force: bool = False) -> None:
        """Affiche la croix de l'onglet survolé et masque les autres."""
        bar = self.tools_page.tabBar()
        if index < 0 or index >= bar.count():
            index = -1
        if index == self._hovered_tab and not force:
            # Chaque micro-mouvement du trackpad passe ici : ne rien refaire tant que
            # l'onglet survolé ne change pas (les infobulles seraient retouchées aussi).
            return
        self._hovered_tab = index
        for tab_index in range(bar.count()):
            button = bar.tabButton(tab_index, QTabBar.ButtonPosition.RightSide)
            if isinstance(button, _TabCloseButton):
                selected = isinstance(bar, _ToolsTabBar) and bar.is_selected(tab_index)
                button.set_active(tab_index > 0 and (tab_index == index or selected))
                self._update_tab_close_tooltip(button, tab_index)

    def _update_tab_close_tooltip(self, button: _TabCloseButton, index: int) -> None:
        """Annonce la fermeture groupée quand l'onglet fait partie d'une sélection."""
        bar = self.tools_page.tabBar()
        count = bar.selection_count() if isinstance(bar, _ToolsTabBar) else 0
        if isinstance(bar, _ToolsTabBar) and count > 1 and bar.is_selected(index):
            button.setToolTip(self.tr("Fermer les {count} onglets sélectionnés").format(count=count))
        else:
            button.setToolTip(self.tr("Fermer l'onglet"))

    def _on_tab_selection_changed(self) -> None:
        """Synchronise les croix et donne le mode d'emploi du groupe sélectionné."""
        self._set_hovered_tab(self._hovered_tab, force=True)
        self._refresh_tab_selection_text()
        bar = self.tools_page.tabBar()
        count = bar.selection_count() if isinstance(bar, _ToolsTabBar) else 0
        if count > 1:
            self.statusBar().showMessage(
                self.tr("{count} onglets sélectionnés — glissez pour les déplacer, Suppr pour les fermer.")
                .format(count=count), 4000)

    def _refresh_tab_selection_text(self) -> None:
        """Donne aux onglets sélectionnés l'encre des onglets actifs."""
        bar = self.tools_page.tabBar()
        for index in range(1, bar.count()):
            selected = isinstance(bar, _ToolsTabBar) and bar.is_selected(index)
            bar.setTabTextColor(index, QColor(token("text")) if selected else QColor())

    def _refresh_hover_from_cursor(self) -> None:
        """Recalcule l'onglet survolé d'après le dernier Enter/MouseMove local (AZ-C15).

        Aucune position globale n'est lue : sous Wayland, la position du pointeur peut être périmée
        ou rester à (0, 0). Le minuteur différé laisse d'abord arriver l'Enter du bouton voisin ou
        le Leave final, puis applique le dernier état connu.
        """
        if self._shutting_down:
            return
        bar = self.tools_page.tabBar()
        local = getattr(self, "_hover_tab_pos", None)
        if (not getattr(self, "_hover_tab_inside", False) or local is None
                or not bar.rect().contains(local)):
            self._set_hovered_tab(-1)
            return
        self._set_hovered_tab(bar.tabAt(local))

    def showEvent(self, event) -> None:  # noqa: N802 - API Qt
        """Démarre la garde de veille et la vérification différée des mises à jour."""
        super().showEvent(event)
        self._sync_sleep_guard()
        self._sleep_guard_timer.start()
        if not self._update_check_scheduled:
            self._update_check_scheduled = True
            QTimer.singleShot(10_000, self._check_updates_quietly)
        # La police du thème et la hauteur du défilement se stabilisent juste après
        # l'affichage : une passe différée évite de figer une géométrie calculée trop tôt.
        QTimer.singleShot(120, self._fit_tools_cards)

    def _sync_sleep_guard(self) -> None:
        """Suit l'état du garde-fou de veille et met le témoin flottant à jour."""
        active = power.is_active()
        if active == self._sleep_guard_active:
            return
        self._sleep_guard_active = active
        if active:
            if self._sleep_guard_notification is None:
                self._sleep_guard_notification = SleepGuardNotification(self.centralWidget())
                self._sleep_guard_notification.set_anchor(self.page_buttons[self.PAGE_TOOLS])
            self._sleep_guard_notification.show_active()
        elif self._sleep_guard_notification is not None:
            self._sleep_guard_notification.show_inactive()

    @property
    def sleep_guard_notification(self) -> SleepGuardNotification | None:
        """Témoin de veille courant, créé à la première activation du garde-fou."""
        return self._sleep_guard_notification

    @staticmethod
    def _event_point(event: QEvent) -> QPoint | None:
        """Position locale d'un événement (QEnterEvent, QMouseEvent), ou None s'il n'en porte pas."""
        try:
            return event.position().toPoint()
        except (AttributeError, TypeError):
            return None

    def eventFilter(self, watched: object, event: QEvent) -> bool:  # noqa: N802
        """Suit le survol des onglets et recale la barre compacte au redimensionnement."""
        if event.type() in (QEvent.Type.MouseMove, QEvent.Type.Enter) and isinstance(watched, QWidget):
            self._remember_pointer(watched, event)
        if watched is getattr(self, "logo_label", None) or watched is getattr(self, "title_label", None):
            if (event.type() == QEvent.Type.MouseButtonRelease
                    and event.button() == Qt.MouseButton.LeftButton
                    and watched.rect().contains(event.position().toPoint())):
                self._show_personal_note()
                return True
            return super().eventFilter(watched, event)
        host = getattr(self, "header_host", None)
        if host is not None and watched is host:
            if event.type() == QEvent.Type.Resize:
                self._apply_header_progress(self._header_progress)
            return super().eventFilter(watched, event)
        tools_home = getattr(self, "tools_home", None)
        if tools_home is not None and watched is tools_home.viewport():
            if event.type() == QEvent.Type.Resize:
                QTimer.singleShot(0, self._fit_tools_cards)
            return super().eventFilter(watched, event)
        tools_page = getattr(self, "tools_page", None)
        if tools_page is None:
            return super().eventFilter(watched, event)
        bar = tools_page.tabBar()
        if watched is bar:
            if event.type() == QEvent.Type.MouseMove:
                point = self._event_point(event)
                if point is not None:
                    self._hover_tab_inside = True
                    self._hover_tab_pos = point
                    self._set_hovered_tab(bar.tabAt(point))
            elif event.type() == QEvent.Type.Enter:
                self._hover_tab_inside = True
                point = self._event_point(event)
                if point is not None:
                    self._hover_tab_pos = point
                QTimer.singleShot(0, self._refresh_hover_from_cursor)
            elif event.type() == QEvent.Type.Leave:
                self._hover_tab_inside = False
                QTimer.singleShot(0, self._refresh_hover_from_cursor)
        elif isinstance(watched, _TabCloseButton) and event.type() in (QEvent.Type.Enter, QEvent.Type.Leave):
            if event.type() == QEvent.Type.Enter:
                point = self._event_point(event)
                try:
                    local = watched.mapTo(bar, point if point is not None else watched.rect().center())
                except RuntimeError:
                    local = None
                if local is not None:
                    self._hover_tab_inside = True
                    self._hover_tab_pos = local
            else:
                self._hover_tab_inside = False
            QTimer.singleShot(0, self._refresh_hover_from_cursor)
        return super().eventFilter(watched, event)

    def open_module(self, module_id: str, paths: list[str] | None = None, *,
                    background: bool = False) -> QMainWindow | None:
        """Ouvre le module dans un onglet d'Azimut (ou l'active) ; transmet les chemins.

        Avec ``background=True``, l'onglet est créé sans devenir courant : le module se charge
        pendant que l'utilisateur reste sur son onglet, sans changer de page ni de focus.
        """
        spec = self._spec_by_id.get(module_id)
        card = self.cards.get(module_id)
        if spec is None or card is None or card.is_failed():
            return None
        window = self._windows.get(module_id)
        if window is not None and self._module_tab_index(window) < 0:
            self._windows.pop(module_id, None)
            window = None
        if window is None:
            try:
                window = load_window_class(spec)(spec)
            except Exception as exc:
                message = f"{type(exc).__name__} : {exc}"
                log.exception("Ouverture de %s impossible", spec.name)
                card.set_error(message)
                self._update_banner()
                # Le test de fumée d'Azimut remplace QMessageBox par un double qui n'expose que
                # warning() : on garde cette API et on rend le texte littéral par échappement.
                text = self.tr("Impossible d'ouvrir {name}.\n\n{message}").format(
                    name=spec.name, message=message)
                QMessageBox.warning(self, spec.name,
                                    f"<qt>{html.escape(text).replace(chr(10), '<br>')}</qt>")
                return None
            set_embedded = getattr(window, "set_embedded", None)
            if callable(set_embedded):
                set_embedded(True)
            window.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
            window.destroyed.connect(partial(self._on_module_closed, module_id, id(window)))
            self._windows[module_id] = window
            index = self.tools_page.addTab(window, spec.name)
            self.tools_page.tabBar().setTabData(index, module_id)
            self.tools_page.setTabToolTip(index, QCoreApplication.translate("Modules", spec.tagline))
            self._install_tab_close_button(index)
            self._set_tab_icon(module_id)
            busy_changed = getattr(window, "busyChanged", None)
            if busy_changed is not None:
                busy_changed.connect(partial(self._on_module_busy, module_id))
        if not background:
            focused = QApplication.focusWidget()
            focus_was_on_card = focused is card or (focused is not None and card.isAncestorOf(focused))
            self.show_page(self.PAGE_TOOLS)
            self.tools_page.setCurrentWidget(window)
            if focus_was_on_card:
                # Le clic vient de la carte : sans ce déplacement, le focus restait sur un contrôle
                # devenu caché et son contour orange réapparaissait au retour sur les outils.
                self.tools_page.tabBar().setFocus(Qt.FocusReason.OtherFocusReason)
        self._sync_header()
        if paths:
            try:
                window.open_paths(list(paths))
            except Exception:
                log.exception("Transmission des chemins à %s impossible", spec.name)
                self.statusBar().showMessage(
                    self.tr("Les fichiers n'ont pas pu être transmis au module."), 5000)
        return window

    def _on_module_closed(self, module_id: str, window_token: int | None = None, *_: object) -> None:
        """Un module a été fermé : retirer son onglet et rafraîchir l'historique."""
        current = self._windows.get(module_id)
        if window_token is None or current is None or id(current) == window_token:
            self._windows.pop(module_id, None)
            if current is not None:
                self._remove_module_tab(current)
            self._forget_module_busy(module_id)
        if self._shutting_down:
            if not self._windows:
                QTimer.singleShot(0, self._finish_shutdown)
            return
        self._refresh_after_module_close()

    def _refresh_after_module_close(self) -> None:
        """Met à jour l'en-tête et l'historique après la fermeture d'un onglet."""
        if self._shutting_down:
            return
        self._sync_header()
        if self._dashboard is not None:
            try:
                self._dashboard.refresh_history()
            except RuntimeError as exc:
                log.debug("Rafraîchissement de l'historique ignoré : %s", exc)

    def _finish_shutdown(self) -> None:
        """Dernier module fermé pendant l'arrêt : terminer la fermeture d'Azimut."""
        try:
            if self.isVisible():
                self.close()
        except RuntimeError as exc:
            log.debug("Fermeture finale ignorée : %s", exc)

    def _remove_module_tab(self, window: QWidget) -> None:
        index = self._module_tab_index(window)
        if index > 0:
            self.tools_page.removeTab(index)
            self._set_hovered_tab(-1)
            bar = self.tools_page.tabBar()
            if isinstance(bar, _ToolsTabBar):
                bar.prune_selection()

    def _close_module_tab(self, index: int) -> None:
        """Ferme l'onglet d'un module et libère sa fenêtre."""
        if index <= 0:
            return
        bar = self.tools_page.tabBar()
        if isinstance(bar, _ToolsTabBar) and bar.is_selected(index) and bar.selection_count() > 1:
            self._close_selected_tabs()
            return
        window = self.tools_page.widget(index)
        if window is None:
            return
        module_id = next((mid for mid, win in self._windows.items() if win is window), "")
        if module_id and module_id in self._tab_busy:
            if not self._confirm_close_with_busy({module_id}, closing_tab=True):
                return
        try:
            closed = bool(window.close())
        except RuntimeError as exc:
            log.debug("Fermeture de fenêtre ignorée : %s", exc)
            closed = True
        if not closed:
            # Traitement en cours : la fenêtre reste ouverte et se fermera elle-même à la
            # fin du worker ; son signal destroyed retirera l'onglet (_on_module_closed).
            return
        self._remove_module_tab(window)
        self._set_hovered_tab(-1)
        if isinstance(bar, _ToolsTabBar):
            bar.prune_selection()
        if module_id and self._windows.get(module_id) is window:
            self._windows.pop(module_id, None)
            self._forget_module_busy(module_id)
        self._refresh_after_module_close()

    def _close_current_tab(self) -> None:
        """Ferme l'onglet actif depuis la barre avec la touche Suppr."""
        self._close_module_tab(self.tools_page.currentIndex())

    def _close_selected_tabs(self) -> None:
        """Ferme d'un coup les onglets sélectionnés avec Maj+clic."""
        bar = self.tools_page.tabBar()
        if not isinstance(bar, _ToolsTabBar):
            return
        module_ids = bar.selected_ids()
        if not module_ids:
            return
        busy = set(module_ids) & self._tab_busy
        if busy and not self._confirm_close_with_busy(
                busy, closing_tab=True, closing_tabs=len(module_ids)):
            return
        bar.clear_selection()
        for module_id in module_ids:
            window = self._windows.get(module_id)
            if window is None:
                continue
            try:
                closed = bool(window.close())
            except RuntimeError as exc:
                log.debug("Fermeture de fenêtre ignorée : %s", exc)
                closed = True
            if not closed:
                continue                # reste dans _windows et son onglet ; fermeture différée
            if self._windows.get(module_id) is window:
                self._windows.pop(module_id, None)
                index = self._module_tab_index(window)
                if index > 0:
                    self.tools_page.removeTab(index)
            self._forget_module_busy(module_id)
        self._set_hovered_tab(-1)
        self._refresh_after_module_close()

    def restart(self) -> bool:
        """Relance Azimut dans une nouvelle instance (préférences déjà enregistrées)."""
        if self._tab_busy and not self._confirm_close_with_busy():
            return False
        if not restart_application():
            QMessageBox.warning(
                self, self.tr("Relance impossible"),
                self.tr("Azimut n'a pas pu être relancé automatiquement. Fermez puis rouvrez l'application."))
            return False
        self._shutdown_skip_update_install()
        self.close()
        return True

    def _busy_module_names(self, module_ids: set[str] | None = None) -> list[str]:
        """Noms des modules dont un traitement tourne encore (tous, ou une sélection)."""
        ids = self._tab_busy if module_ids is None else self._tab_busy & set(module_ids)
        return [self._spec_by_id[module_id].name for module_id in sorted(ids)
                if module_id in self._spec_by_id]

    def _confirm_close_with_busy(self, module_ids: set[str] | None = None, *,
                                 closing_tab: bool = False, closing_tabs: int = 1) -> bool:
        """Demande confirmation avant d'interrompre les traitements en cours."""
        names = self._busy_module_names(module_ids)
        if not names:
            return True
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(self.tr("Traitements en cours"))
        box.setText(self.tr("Traitement en cours dans :\n{modules}")
                    .format(modules="\n".join(f"• {name}" for name in names)))
        if closing_tab and closing_tabs > 1:
            warning = self.tr("Fermer ces onglets interrompra les traitements en cours.")
        elif closing_tab:
            warning = self.tr("Fermer cet onglet interrompra le traitement en cours.")
        else:
            warning = self.tr("Fermer Azimut interrompra les traitements en cours.")
        box.setInformativeText(warning)
        close_button = box.addButton(self.tr("Fermer quand même"), QMessageBox.ButtonRole.DestructiveRole)
        cancel_button = box.addButton(self.tr("Annuler"), QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel_button)
        box.setEscapeButton(cancel_button)
        box.exec()
        accepted = box.clickedButton() is close_button
        box.deleteLater()
        return accepted

    def _shutdown_skip_update_install(self) -> None:
        """Prépare une fermeture qui ne doit pas installer la mise à jour programmée."""
        self._shutting_down = True
        self._skip_update_on_close = True

    def closeEvent(self, event) -> None:  # noqa: N802
        # Ne pas interrompre un traitement sans accord (une fermeture programmée pendant
        # l'arrêt de l'application concerne une fenêtre déjà cachée : pas de dialogue).
        if not self._shutting_down and self.isVisible() and self._tab_busy:
            if not self._confirm_close_with_busy():
                event.ignore()
                return
        self._shutting_down = True
        if not self._skip_update_on_close and not self._update_install_checked:
            # Une mise à jour programmée à la fermeture s'installe maintenant, avec
            # progression ; un échec garde Azimut ouvert (modules compris) pour montrer
            # la raison. L'installation passe avant la fermeture des modules pour ne rien
            # perdre si elle échoue.
            if not run_pending_update_on_close(self, self._update_controller.service):
                self._shutting_down = False
                event.ignore()
                return
            self._update_install_checked = True
        self._stop_tab_icon_timer()
        self._tab_busy.clear()
        pending = False
        for window in list(self._windows.values()):
            try:
                if not window.close():
                    pending = True
            except RuntimeError as exc:
                log.debug("Fermeture de fenêtre ignorée à l'arrêt : %s", exc)
        if pending:
            # Un module occupé termine son annulation : on attend sa destruction réelle
            # avant de détruire Azimut (sinon son QThread serait détruit en plein vol).
            event.ignore()
            return
        self._windows.clear()
        if self._dashboard is not None:
            self._dashboard.shutdown()
        super().closeEvent(event)
