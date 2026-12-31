"""Fenêtre d'Azimut Scope : compare deux arborescences, familles et fichiers, en lecture seule."""
from __future__ import annotations

import math
from functools import partial
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QRect, QSize, QT_TRANSLATE_NOOP, Qt, QTimer
from PySide6.QtGui import QCloseEvent, QKeySequence, QShortcut
from PySide6.QtWidgets import (QApplication, QFrame, QGridLayout, QHBoxLayout, QLabel,
                               QMenu, QMessageBox, QPushButton, QScrollArea, QSizePolicy,
                               QVBoxLayout, QWidget, QWidgetAction)

from azimut.core.logs import get_logger
from azimut.core.module_spec import ModuleSpec
from azimut.modules.scope import MODULE, engine as eng
from azimut.modules.scope.treeview import ComparisonTree
from azimut.modules.scope.workers import (CompareWorker, PathImportWorker,
                                         RecompareWorker, ReportWorker)
from azimut.ui import icons
from azimut.ui.file_dialog import choose_directory, choose_files, choose_save_file
from azimut.ui.controls import (OPTION_GAP, CheckBox, CopyFeedbackButton, SearchField,
                                SegmentedControl, set_action_available)
from azimut.ui.module_window import ModuleWindow
from azimut.ui.theme import scaled
from azimut.ui.widgets import Card, PathDropZone, SegmentLegend, plain_message

_log = get_logger("scope.window")

DISPLAY_PARALLEL = "parallel"
DISPLAY_MIXED = "mixed"
_MAX_WIDGET_WIDTH = 16777215                 # QWIDGETSIZE_MAX, absent de PySide6.QtWidgets

TYPE_CHOICES: tuple[tuple[str, str], ...] = (
    (eng.FILE_KIND_IMAGES, QT_TRANSLATE_NOOP("ScopeWindow", "Images")),
    (eng.FILE_KIND_VIDEOS, QT_TRANSLATE_NOOP("ScopeWindow", "Vidéos")),
    (eng.FILE_KIND_AUDIO, QT_TRANSLATE_NOOP("ScopeWindow", "Audio")),
    (eng.FILE_KIND_DOCUMENTS, QT_TRANSLATE_NOOP("ScopeWindow", "Documents et code")),
    (eng.FILE_KIND_OTHER, QT_TRANSLATE_NOOP("ScopeWindow", "Autres fichiers")),
)
TYPE_LABELS = dict(TYPE_CHOICES)


def _translate_type(text: str) -> str:
    """Traduit un type de fichier extrait par ``QT_TRANSLATE_NOOP`` à l'affichage."""
    return QCoreApplication.translate("ScopeWindow", text)


def _same_folder(a: str, b: str) -> bool:
    """Vrai si les deux chemins désignent le même dossier (chemins résolus égaux)."""
    try:
        return Path(a).resolve() == Path(b).resolve()
    except (ValueError, OSError):
        return False

# Les phases de la barre : octets exacts, puis analyse visuelle des images.
PROGRESS_COLORS = {"hash": "seg_copy", "visual": "seg_image"}


class ScopeWindow(ModuleWindow):
    """Compare deux arborescences par effectifs, avec audit optionnel du contenu."""

    def __init__(self, spec: ModuleSpec = MODULE, parent: QWidget | None = None) -> None:
        super().__init__(spec, parent)
        self._cmp: eng.Comparison | None = None
        self._updating_types = False
        self._applied_type_kinds: tuple[str, ...] = ()
        self._segment_bounds: list[float] = []
        # Mode « plein écran » : l'arborescence et ses options prennent tout l'écran.
        self._focus_mode = False
        self._focus_switching = False
        self._focus_prev_state = Qt.WindowState.WindowNoState
        self._focus_prev_geometry: QRect | None = None
        self._focus_prev_normal_geometry: QRect | None = None
        self._focus_target: QWidget | None = None
        self._focus_viewport_height = 0
        self._focus_two_columns: bool | None = None
        self._focus_prev_minimum: QSize | None = None
        self._focus_log_was_visible = False
        # Une seule disposition : l'arbre est toujours utilisé, mélangé ou en parallèle.
        saved_layout = str(self.prefs.get("scope_layout", DISPLAY_MIXED))
        self._layout = saved_layout if saved_layout in (DISPLAY_PARALLEL, DISPLAY_MIXED) else DISPLAY_MIXED
        self.set_run_label(self.tr("Démarrer l'analyse"))
        self._build_ui()
        # La recherche attend une courte pause : une requête large ouvrirait des
        # milliers de lignes à chaque touche. Effacer reste immédiat.
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(180)
        self._search_timer.timeout.connect(self._apply_search)
        # Les recalculs différés passent par ce minuteur : il s'arrête à la fermeture
        # au lieu de toucher un arbre déjà détruit.
        self._focus_timer = QTimer(self)
        self._focus_timer.setSingleShot(True)
        self._focus_timer.timeout.connect(self._after_focus_change)
        self.copy_button = self.add_action_button(
            self.tr("Copier"), self._copy, kind="secondary",
            tooltip=self.tr("Copie le rapport texte"), button_class=CopyFeedbackButton)
        self.export_button = self.add_action_button(self.tr("Exporter…"), self._export, kind="secondary",
                                                    tooltip=self.tr("Enregistre le rapport texte"))
        self.copy_button.setEnabled(False)
        self.export_button.setEnabled(False)
        self._find_shortcut = QShortcut(QKeySequence.StandardKey.Find, self)
        self._find_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._find_shortcut.activated.connect(self._focus_search)
        self._focus_shortcut = QShortcut(QKeySequence("F11"), self)
        self._focus_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._focus_shortcut.activated.connect(self._toggle_focus_mode)
        self._clear_search_shortcut = QShortcut(QKeySequence("Esc"), self.search)
        self._clear_search_shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
        self._clear_search_shortcut.activated.connect(self._clear_search)
        self.resize(1100, 760)

    def _build_ui(self) -> None:
        central = QWidget()
        # Le conteneur défilant laisse voir la page Azimut derrière les cartes, au lieu
        # d'une plaque de surface propre à Scope (dans les deux thèmes).
        central.setObjectName("ScopeContent")
        lay = QVBoxLayout(central)
        self._scope_layout = lay
        card = Card(self.tr("Dossiers à comparer"))
        self.field_a = PathDropZone(self.tr("Dossier mère (référence) :"))
        self.field_b = PathDropZone(self.tr("Dossier fille (copie) :"))
        fields = QHBoxLayout()
        fields.setSpacing(10)
        fields.addWidget(self.field_a, 1)
        self.btn_swap = QPushButton()
        self.btn_swap.setObjectName("SwapButton")
        self.btn_swap.setProperty("kind", "secondary")
        self.btn_swap.setIcon(icons.icon("swap-horizontal", "text", scaled(18)))
        self.btn_swap.setIconSize(QSize(scaled(18), scaled(18)))
        self.btn_swap.setFixedSize(scaled(38), scaled(38))
        self.btn_swap.setToolTip(self.tr("Échange la mère et la fille"))
        self.btn_swap.setAccessibleName(self.tr("Inverser la mère et la fille"))
        self.btn_swap.clicked.connect(self._swap)
        fields.addWidget(self.btn_swap, 0, Qt.AlignmentFlag.AlignVCenter)
        fields.addWidget(self.field_b, 1)
        card.body_layout.addLayout(fields)
        # Les cartes de préparation sont repliées en mode plein écran : seules
        # l'arborescence et ses options y restent.
        self._folders_card = card
        lay.addWidget(card)
        # Légende visible des phases : elle explique la barre qui avance vite
        # pendant les empreintes exactes, puis lentement pendant l'analyse visuelle
        # des images.
        self.progress_legend = SegmentLegend()
        lay.addWidget(self.progress_legend)
        lay.addWidget(self.action_bar)
        # En plein écran, une grille répartit les trois zones : actions et
        # filtres dans la colonne de gauche, résumé mère/fille à droite sur
        # toute la hauteur. Le conteneur n'est inséré qu'en plein écran.
        self._focus_top = QWidget(central)
        self._focus_top.setObjectName("ScopeFocusTop")
        self._focus_top_layout = QGridLayout(self._focus_top)
        self._focus_top_layout.setContentsMargins(0, 0, 0, 0)
        self._focus_top_layout.setSpacing(scaled(8))
        self._focus_top.hide()
        self.progress_bar.valueChanged.connect(self._sync_legend_active)

        options = Card(self.tr("Filtres et affichage"))
        self._options_card = options
        self._options_title = options.title_label
        self._options_outer = options.layout()
        self.chk_diff = CheckBox(self.tr("Afficher seulement les différences"))
        self.chk_diff.setChecked(bool(self.prefs.get("only_differences", False)))
        self.chk_diff.toggled.connect(self._on_diff_toggled)
        self.chk_content = CheckBox(self.tr("Vérifier le contenu"))
        self.chk_content.setChecked(bool(self.prefs.get("scope_compare_content", False)))
        self.chk_content.setAccessibleName(self.tr("Vérifier le contenu des fichiers"))
        self.chk_content.setToolTip(self.tr(
            "Compare les octets exacts des fichiers image, audio, documents et autres par "
            "empreinte BLAKE2b, en lecture seule. Pour les images lisibles par Pillow, un dHash "
            "complète l'empreinte : un JPEG et son AVIF ou WebP, dans un même dossier et une même "
            "famille, sont reconnus comme la même image. Les vidéos ne sont pas analysées : leurs "
            "noms restent listés, et un double-clic les ouvre pour une vérification manuelle. "
            "Un JSON Takeout reste un document, compté si la famille Documents est active. "
            "Un renommage ne change pas le contenu."))
        self.chk_content.toggled.connect(self._on_content_toggled)
        self._build_type_menu()
        self.search = SearchField(expanded_width=300, available_width=self._search_room)
        self.search.setClearButtonEnabled(True)
        self.search.setEnabled(False)
        self.lbl_search = QLabel()
        self.lbl_search.setProperty("role", "muted")
        self.lbl_search.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self.lbl_search.setToolTip(self.tr(
            "Dossiers dont le nom ou un fichier correspond à la recherche, même hors "
            "du filtre « Seulement les différences »."))
        self.lbl_search.hide()
        self._refresh_search_ui()

        # Une seule commande d'affichage : l'arbre reste l'unique présentation.
        self._display_row = QWidget()
        display = QHBoxLayout(self._display_row)
        display.setContentsMargins(0, 0, 0, 0)
        display.setSpacing(8)
        lbl_layout = QLabel(self.tr("Disposition"))
        lbl_layout.setProperty("role", "muted")
        display.addWidget(lbl_layout)
        self.layout_control = SegmentedControl()
        self.layout_control.addItem(self.tr("Mélangée"), DISPLAY_MIXED)
        self.layout_control.addItem(self.tr("Parallèle"), DISPLAY_PARALLEL)
        self.layout_control.setAccessibleName(self.tr("Disposition de la comparaison"))
        self.layout_control.setToolTip(self.tr("Parallèle : mère à gauche, fille à droite. "
                                               "Mélangée : une seule série de dossiers."))
        layout_index = self.layout_control.findData(self._layout)
        self.layout_control.setCurrentIndex(max(0, layout_index), animate=False)
        display.addWidget(self.layout_control)
        display.addStretch(1)

        # Trois rangements, un seul visible : la ligne complète au repos, puis
        # deux ou trois rangées compactes quand le plein écran rétrécit la carte.
        self._filters_wide = QWidget()
        self._wide_box = QVBoxLayout(self._filters_wide)
        self._wide_box.setContentsMargins(0, 0, 0, 0)
        self._wide_box.setSpacing(8)
        self._wide_bar = QHBoxLayout()
        self._wide_bar.setContentsMargins(0, 0, 0, 0)
        self._wide_bar.setSpacing(scaled(OPTION_GAP))
        self._wide_bar.addStretch(1)
        self._wide_box.addLayout(self._wide_bar)
        self._wide_box.addWidget(self._display_row)

        self._filters_compact2 = QWidget()
        compact2 = QVBoxLayout(self._filters_compact2)
        compact2.setContentsMargins(0, 0, 0, 0)
        compact2.setSpacing(scaled(6))
        self._compact2_rows = [QHBoxLayout(), QHBoxLayout()]
        for row in self._compact2_rows:
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(scaled(OPTION_GAP))
            row.addStretch(1)
            compact2.addLayout(row)
        self._filters_compact2.hide()

        self._filters_compact3 = QWidget()
        compact3 = QVBoxLayout(self._filters_compact3)
        compact3.setContentsMargins(0, 0, 0, 0)
        compact3.setSpacing(scaled(6))
        self._compact3_rows = [QHBoxLayout(), QHBoxLayout(), QHBoxLayout()]
        for row in self._compact3_rows:
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(scaled(OPTION_GAP))
            row.addStretch(1)
            compact3.addLayout(row)
        self._filters_compact3.hide()

        # Variante d'une seule rangée : tous les filtres, recherche et disposition
        # compris, alignés côte à côte quand la largeur le permet.
        self._filters_single = QWidget()
        single = QHBoxLayout(self._filters_single)
        single.setContentsMargins(0, 0, 0, 0)
        single.setSpacing(scaled(OPTION_GAP))
        single.addStretch(1)
        self._single_row = single
        self._filters_single.hide()

        options.body_layout.addWidget(self._filters_wide)
        options.body_layout.addWidget(self._filters_compact2)
        options.body_layout.addWidget(self._filters_compact3)
        options.body_layout.addWidget(self._filters_single)
        self.lbl_content_note = QLabel()
        self.lbl_content_note.setProperty("role", "muted")
        self.lbl_content_note.setWordWrap(True)
        options.body_layout.addWidget(self.lbl_content_note)
        self._refresh_content_note()
        self._filter_mode = ""
        self._filter_title_inline = False
        self._apply_filter_layout("wide", inline_title=False)
        lay.addWidget(options)

        self.tree = ComparisonTree()
        self.tree.file_open_failed.connect(self._on_open_failed)
        # L'écart est un résumé de la comparaison : il vit désormais dans l'en-tête
        # mère/fille. L'alias garde l'API de la fenêtre et les tests existants.
        self.lbl_gap = self.tree.gap
        self.btn_focus = QPushButton(self.tr("Plein écran"))
        self.btn_focus.setProperty("kind", "secondary")
        self.btn_focus.setAccessibleName(self.tr("Plein écran"))
        self.btn_focus.setToolTip(self.tr(
            "Afficher l'arborescence et les options en plein écran, ou revenir à la "
            "fenêtre normale (F11)"))
        self.btn_focus.clicked.connect(self._toggle_focus_mode)
        self.tree.add_tool_button(self.btn_focus)
        self.search.textChanged.connect(self._on_search_changed)
        # La zone des résultats garde une hauteur exploitable même dans une fenêtre
        # basse : le défilement se fait alors sur l'onglet entier, pas en écrasant l'arbre.
        self.tree.setMinimumHeight(scaled(300))
        lay.addWidget(self.tree, 1)

        # L'onglet entier défile : les dossiers, les actions, les filtres et l'arbre
        # restent accessibles sans réduire la zone « Dossier » à quelques pixels.
        self.scroll = QScrollArea()
        self.scroll.setObjectName("ScopeScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setWidget(central)
        # QScrollArea active l'auto-remplissage de son contenu : sans cela, une plaque
        # opaque masque le fond d'Azimut derrière les cartes, dans les deux thèmes.
        central.setAutoFillBackground(False)
        self.scroll.viewport().setAutoFillBackground(False)
        self.set_content(self.scroll)
        self.field_a.pathChanged.connect(self._on_folder_changed)
        self.field_b.pathChanged.connect(self._on_folder_changed)
        self.busyChanged.connect(self._update_swap_enabled)
        self.layout_control.currentIndexChanged.connect(self._apply_display)
        self._apply_display()
        self._refresh_run_state()
        self._update_swap_enabled()
        self._lockables = [self.field_a, self.field_b, self.chk_diff, self.chk_content, self.type_button,
                          self.type_menu, self.btn_swap, self.search]
        self._preserve_search_once = False
        self._report_worker: ReportWorker | None = None
        self._recompare_worker: RecompareWorker | None = None
        self._recompare_generation = 0
        self._path_workers: set[PathImportWorker] = set()
        self._path_generation = 0
        self._imported_checks: dict[str, bool] = {}
        self._imported_paths: tuple[str, ...] = ()
        self._imported_same = False
        self._close_deferred = False

    # ── Plein écran ─────────────────────────────────────────────────────────
    def _toggle_focus_mode(self) -> None:
        """Bascule entre la fenêtre complète et l'aperçu plein écran."""
        self._set_focus_mode(not self._focus_mode)

    def _set_focus_mode(self, enabled: bool, *, restore_window: bool = True) -> None:
        """Donne tout l'écran à l'arborescence et aux options d'affichage.

        Le mode replie les cartes de préparation, l'en-tête du module et la barre
        d'outils : il ne reste que la barre d'actions, les filtres, la disposition
        et l'arbre, qui occupent alors la totalité de la fenêtre. Les actions et la
        progression restent donc joignables pendant une analyse. Dans Azimut, seule
        la place de l'onglet est donnée à l'arbre : la fenêtre de l'application garde
        son état, sans plein écran. F11 ou « Quitter le plein écran » rendent une
        fenêtre normale au module autonome, même si le plein écran était déjà actif
        avant le mode.
        """
        enabled = bool(enabled)
        # Sans comparaison, il n'y a rien à agrandir : les champs de dossiers
        # restent alors la seule chose utile à l'écran.
        if enabled and self._cmp is None:
            return
        if enabled == self._focus_mode:
            self._sync_focus_controls()
            return

        self._focus_mode = enabled
        self._focus_switching = True
        try:
            if enabled:
                target = self._focus_window()
                self._focus_target = target
                self._focus_viewport_height = 0
                self._focus_log_was_visible = not self.log_dock.isHidden()
                if self._focus_log_was_visible:
                    self.log_dock.hide()
                self._folders_card.hide()
                # La note détaillée tient sur quatre lignes et fixerait la hauteur du
                # bandeau : en plein écran, l'arbre primes, et son texte reste dans
                # l'infobulle de « Vérifier le contenu ».
                self.lbl_content_note.hide()
                self.header.hide()
                self.toolbar.hide()
                self.menuBar().hide()
                # Le minimum normal (960 px × zoom) empêcherait un petit écran de
                # replier le bandeau : le mode plein écran n'a plus besoin des cartes
                # de préparation, il peut donc s'adapter à la largeur disponible.
                self._focus_prev_minimum = self.minimumSize()
                self.setMinimumSize(*self._focus_minimum_size())
                # Fenêtre autonome seulement : elle passe en vrai plein écran. Dans
                # Azimut, la fenêtre de l'application garde son état ; seule la place
                # de l'onglet revient à l'arborescence.
                if target is self:
                    self._focus_prev_state = target.windowState()
                    self._focus_prev_geometry = target.geometry()
                    self._focus_prev_normal_geometry = target.normalGeometry()
                    # La barre d'actions reste visible : progression, annulation,
                    # copie et export doivent rester joignables pendant une analyse.
                    target.showFullScreen()
                # La barre d'actions perd sa largeur pleine page : le résumé
                # mère/fille vient à sa droite, les filtres restent dessous.
                self._install_focus_top()
                self._update_focus_options_width()
            else:
                self._restore_options_layout()
                self._folders_card.show()
                self.lbl_content_note.show()
                self.header.show()
                self.menuBar().setVisible(not self._embedded)
                self.toolbar.setVisible(not self._embedded)
                target = self._focus_target or self._focus_window()
                self._focus_target = None
                if restore_window and target is self:
                    # Quitter le mode est explicite : on revient à une vraie fenêtre,
                    # jamais à un plein écran antérieur que le bouton promet de quitter.
                    previous = self._focus_prev_state
                    if previous & Qt.WindowState.WindowFullScreen:
                        target.showNormal()
                        normal = self._focus_prev_normal_geometry
                        if normal is not None and normal.isValid():
                            target.setGeometry(normal)
                    elif previous & Qt.WindowState.WindowMaximized:
                        target.showMaximized()
                    else:
                        target.showNormal()
                        if self._focus_prev_geometry is not None:
                            target.setGeometry(self._focus_prev_geometry)
                if self._focus_log_was_visible:
                    self.log_dock.show()
                self._focus_log_was_visible = False
                self._focus_viewport_height = 0
                if self._focus_prev_minimum is not None:
                    self._focus_prev_minimum = None
                    # Recalcule le minimum normal : le zoom a pu changer pendant
                    # le plein écran, et l'ancienne valeur serait alors périmée.
                    self._apply_window_limits()
            self.tree.setMinimumHeight(scaled(300))
            self._sync_focus_controls()
        finally:
            self._focus_switching = False
        self._focus_timer.start(0)

    def _focus_window(self) -> QWidget:
        """Fenêtre de référence du mode : le module autonome, ou la fenêtre Azimut.

        Dans Azimut, elle sert à mesurer la place disponible sans changer son état.
        """
        return self.window() if self._embedded else self

    def _focus_minimum_size(self) -> tuple[int, int]:
        """Minimum du plein écran : la rangée des statistiques et la sortie restent visibles."""
        stats = self.tree.stats.minimumSizeHint().width() if hasattr(self, "tree") else 0
        return max(scaled(520), stats + scaled(32)), scaled(400)

    def _apply_window_limits(self) -> None:
        """En plein écran, le minimum compact remplace celui du module."""
        if getattr(self, "_focus_mode", False):
            self.setMinimumSize(*self._focus_minimum_size())
            return
        super()._apply_window_limits()

    def _apply_filter_layout(self, mode: str, *, inline_title: bool = False) -> None:
        """Range les filtres : ligne complète au repos, 2 ou 3 rangées en plein écran.

        En plein écran, le titre de la carte peut rejoindre la première rangée
        (``inline_title``) : il n'occupe alors plus une ligne à lui seul. La carte
        s'élargit de la largeur du titre, mais gagne une rangée en hauteur.
        """
        inline_title = mode == "single" or bool(inline_title and mode in ("compact2", "compact3"))
        if mode == self._filter_mode and inline_title == self._filter_title_inline:
            return
        title = self._options_title
        widgets = (self.chk_diff, self.chk_content, self.type_button,
                   self.search, self.lbl_search, self._display_row)
        if title is not None:
            self._options_outer.removeWidget(title)
            for row in (*self._compact2_rows, *self._compact3_rows, self._single_row):
                row.removeWidget(title)
        for widget in widgets:
            self._wide_bar.removeWidget(widget)
            self._wide_box.removeWidget(widget)
            for row in (*self._compact2_rows, *self._compact3_rows, self._single_row):
                row.removeWidget(widget)
        if mode == "single":
            for index, widget in enumerate((self.chk_diff, self.chk_content, self.type_button,
                                            self.search, self.lbl_search, self._display_row)):
                self._single_row.insertWidget(index, widget)
            if title is not None:
                self._single_row.insertWidget(0, title)
            active = self._filters_single
            hidden = (self._filters_wide, self._filters_compact2, self._filters_compact3)
        elif mode == "compact2":
            row0, row1 = self._compact2_rows
            for index, widget in enumerate((self.chk_diff, self.chk_content, self.type_button)):
                row0.insertWidget(index, widget)
            for index, widget in enumerate((self.search, self.lbl_search, self._display_row)):
                row1.insertWidget(index, widget)
            if inline_title and title is not None:
                row0.insertWidget(0, title)
            active = self._filters_compact2
            hidden = (self._filters_wide, self._filters_compact3, self._filters_single)
        elif mode == "compact3":
            row0, row1, row2 = self._compact3_rows
            for index, widget in enumerate((self.chk_diff, self.chk_content)):
                row0.insertWidget(index, widget)
            for index, widget in enumerate((self.type_button, self.search)):
                row1.insertWidget(index, widget)
            for index, widget in enumerate((self.lbl_search, self._display_row)):
                row2.insertWidget(index, widget)
            if inline_title and title is not None:
                row0.insertWidget(0, title)
            active = self._filters_compact3
            hidden = (self._filters_wide, self._filters_compact2, self._filters_single)
        else:
            for index, widget in enumerate((self.chk_diff, self.chk_content, self.type_button,
                                            self.search, self.lbl_search)):
                self._wide_bar.insertWidget(index, widget)
            self._wide_box.addWidget(self._display_row)
            active = self._filters_wide
            hidden = (self._filters_compact2, self._filters_compact3, self._filters_single)
        if not inline_title and title is not None:
            self._options_outer.insertWidget(0, title)
        active.show()
        for widget in hidden:
            widget.hide()
        self._filter_mode = mode
        self._filter_title_inline = inline_title
        self.search.refresh_width()

    def _install_focus_top(self) -> None:
        """Installe la grille du plein écran : actions et filtres à gauche, résumé à droite."""
        index = self._scope_layout.indexOf(self.action_bar)
        if index < 0:
            return
        self._scope_layout.removeWidget(self.action_bar)
        self._scope_layout.removeWidget(self._options_card)
        self._scope_layout.insertWidget(index, self._focus_top)
        self._focus_top.show()
        self._focus_top_layout.addWidget(self.action_bar, 0, 0)
        self._focus_top_layout.addWidget(self._options_card, 1, 0)
        summary = self.tree.release_summary()
        self._focus_top_layout.addWidget(summary, 0, 1, 2, 1)
        self._focus_top_layout.setColumnStretch(0, 0)
        self._focus_top_layout.setColumnStretch(1, 1)
        self._focus_two_columns = True
        self.action_bar.show()
        self._options_card.show()
        summary.show()

    def _remove_focus_top(self) -> None:
        """Rend actions et filtres à la colonne, et le résumé à l'arbre."""
        index = self._scope_layout.indexOf(self._focus_top)
        if index >= 0:
            self._focus_top_layout.removeWidget(self.action_bar)
            self._focus_top_layout.removeWidget(self._options_card)
            self._focus_top_layout.removeWidget(self.tree.sources)
            self._scope_layout.removeWidget(self._focus_top)
            self._scope_layout.insertWidget(index, self.action_bar)
            self._scope_layout.insertWidget(index + 1, self._options_card)
            self.action_bar.setMinimumWidth(0)
            self.action_bar.setMaximumWidth(_MAX_WIDGET_WIDTH)
            self._options_card.setMinimumWidth(0)
            self._options_card.setMaximumWidth(_MAX_WIDGET_WIDTH)
            self.action_bar.show()
            self._options_card.show()
        self._focus_top.hide()
        if self.tree.sources.parent() is self._focus_top:
            self.tree.restore_summary()
        self._focus_two_columns = None

    def _place_focus_top(self, two_columns: bool) -> None:
        """Répartit les trois zones, ou les empile quand la largeur manque."""
        if self._focus_two_columns == two_columns:
            return
        self._focus_two_columns = two_columns
        layout = self._focus_top_layout
        layout.removeWidget(self.action_bar)
        layout.removeWidget(self._options_card)
        layout.removeWidget(self.tree.sources)
        if two_columns:
            layout.addWidget(self.action_bar, 0, 0)
            layout.addWidget(self._options_card, 1, 0)
            layout.addWidget(self.tree.sources, 0, 1, 2, 1)
            layout.setColumnStretch(0, 0)
            layout.setColumnStretch(1, 1)
        else:
            layout.addWidget(self.action_bar, 0, 0, 1, 2)
            layout.addWidget(self._options_card, 1, 0, 1, 2)
            layout.addWidget(self.tree.sources, 2, 0, 1, 2)
            layout.setColumnStretch(0, 1)
            layout.setColumnStretch(1, 0)

    def _action_bar_required_width(self) -> int:
        """Largeur qui garde les quatre actions sur une seule ligne."""
        margins = self.action_bar.layout().contentsMargins()
        buttons = (self.run_button, self.cancel_button, self.copy_button, self.export_button)
        spacing = 8                              # FlowLayout de ModuleWindow
        return (margins.left() + margins.right()
                + sum(button.sizeHint().width() for button in buttons)
                + spacing * (len(buttons) - 1) + scaled(2))

    def _restore_options_layout(self) -> None:
        """Rend les filtres à la colonne principale, au-dessus de l'arbre."""
        self._remove_focus_top()
        self._apply_filter_layout("wide", inline_title=False)
        self._options_card.setMinimumWidth(0)
        self._options_card.setMaximumWidth(_MAX_WIDGET_WIDTH)
        self._options_card.show()

    def _search_room(self) -> int | None:
        """Largeur que la rangée active peut encore donner à la recherche dépliée."""
        rows = (self._wide_bar, self._compact2_rows[1], self._compact3_rows[1], self._single_row)
        row = next((candidate for candidate in rows if candidate.indexOf(self.search) >= 0), None)
        if row is None:
            return None
        parent = self.search.parentWidget()
        if parent is None or parent.width() <= 0:
            return None
        layout = parent.layout()
        margins = layout.contentsMargins() if layout is not None else None
        inner = parent.width() - ((margins.left() + margins.right()) if margins is not None else 0)
        used = 0
        others = 0
        for index in range(row.count()):
            item = row.itemAt(index)
            widget = item.widget() if item is not None else None
            if widget is None or widget is self.search or widget.isHidden():
                continue
            used += max(widget.sizeHint().width(), widget.minimumWidth())
            others += 1
        return max(0, inner - used - row.spacing() * (others + 1))

    def _filter_layout_options(self) -> list[tuple[str, bool, int]]:
        """Rangements des filtres, du plus bas au plus haut, avec leur largeur requise.

        Le titre en ligne sauve une rangée mais élargit la carte de sa propre largeur.
        Les rangements sont donnés dans l'ordre vertical souhaitable : une rangée avec
        tous les filtres, deux rangées avec titre en ligne, deux rangées avec titre
        au-dessus, trois rangées avec titre en ligne, puis trois rangées avec titre
        au-dessus. Les largeurs incluent les marges de la carte.
        """
        gap = scaled(OPTION_GAP)
        # Le titre prend la même place que deux réglages quand il rejoint leur rangée :
        # l'écart mesuré doit être celui que la ligne appliquera réellement.
        title_gap = gap
        visible_label = () if self.lbl_search.isHidden() else (self.lbl_search,)
        title = self._options_title
        title_w = title.sizeHint().width() if title is not None else 0

        def span(widget: QWidget) -> int:
            if isinstance(widget, SearchField):
                return widget.expanded_width()
            return max(widget.sizeHint().width(), widget.minimumWidth())

        def row(*widgets: QWidget) -> int:
            return (sum(span(widget) for widget in widgets)
                    + gap * max(0, len(widgets) - 1))

        margins = self._options_card.layout().contentsMargins()
        chrome = margins.left() + margins.right() + scaled(8)
        two = max(row(self.chk_diff, self.chk_content, self.type_button),
                  row(self.search, *visible_label, self._display_row)) + chrome
        three = max(row(self.chk_diff, self.chk_content),
                    row(self.type_button, self.search),
                    row(*visible_label, self._display_row)) + chrome
        two_inline = max(row(self.chk_diff, self.chk_content, self.type_button) + title_w + title_gap,
                         row(self.search, *visible_label, self._display_row)) + chrome
        three_inline = max(row(self.chk_diff, self.chk_content) + title_w + title_gap,
                           row(self.type_button, self.search),
                           row(*visible_label, self._display_row)) + chrome
        single = (title_w + title_gap
                  + row(self.chk_diff, self.chk_content, self.type_button, self.search,
                        *visible_label, self._display_row)
                  + chrome)
        return [
            ("single", True, single),
            ("compact2", True, two_inline),
            ("compact2", False, two),
            ("compact3", True, three_inline),
            ("compact3", False, three),
        ]

    def _focus_content_width(self) -> int:
        """Largeur utile du contenu, même si la page déborde déjà de l'hôte.

        Le viewport peut être plus large que la fenêtre hôte quand un bandeau trop
        large impose son minimum : on repart donc de la largeur de l'hôte pour
        décider du repli, sinon la mesure s'auto-entretient.
        """
        target = self._focus_target if self._focus_target is not None else self
        base = min(target.width(), self.width()) if self.width() > 0 else target.width()
        chrome = self.width() - self.tree.width() if self.tree.width() > 0 else 0
        if chrome <= 0:
            margins = self._scope_layout.contentsMargins()
            chrome = margins.left() + margins.right()
        return max(0, base - chrome)

    def _update_focus_options_width(self) -> None:
        """Colonne de gauche = actions + filtres, colonne de droite = résumé."""
        if not self._focus_mode:
            return
        available = self._focus_content_width()
        if available <= 0:
            return
        required = self._action_bar_required_width()
        sources_min = self.tree.sources.minimumSizeHint().width()
        gap = self._focus_top_layout.spacing()
        options = self._filter_layout_options()
        # Le rangement le plus bas qui laisse au résumé son minimum ; le résumé
        # reste alors à droite, sur toute la hauteur des deux zones de gauche.
        choice = next((item for item in options
                       if max(item[2], required) + gap + sources_min <= available), None)
        two_columns = choice is not None
        if choice is None:
            choice = next((item for item in options if item[2] <= available), options[-1])
        mode, inline_title, wanted = choice
        self._place_focus_top(two_columns)
        if two_columns:
            self._options_card.setFixedWidth(wanted)
            self.action_bar.setMinimumWidth(required)
            self.action_bar.setMaximumWidth(_MAX_WIDGET_WIDTH)
        else:
            # Repli : le résumé passe sous les filtres, faute de largeur.
            self._options_card.setMinimumWidth(0)
            self._options_card.setMaximumWidth(_MAX_WIDGET_WIDTH)
            self.action_bar.setMinimumWidth(0)
            self.action_bar.setMaximumWidth(_MAX_WIDGET_WIDTH)
        previous = (self._filter_mode, self._filter_title_inline)
        self._apply_filter_layout(mode, inline_title=inline_title)
        if (self._filter_mode, self._filter_title_inline) != previous:
            # La hauteur du bandeau a changé : l'arbre doit se recaler.
            self._focus_timer.start(0)

    def _sync_focus_controls(self) -> None:
        """Le bouton nomme exactement ce que fera le prochain clic."""
        self.btn_focus.setText(self.tr("Quitter le plein écran") if self._focus_mode
                               else self.tr("Plein écran"))
        self.btn_focus.setAccessibleName(self.btn_focus.text())

    def _after_focus_change(self) -> None:
        """Recale l'arbre sur l'espace disponible une fois la fenêtre redimensionnée."""
        if self._focus_mode:
            self._update_focus_options_width()
        self._fit_results_height()
        if self._focus_mode:
            self._reveal_results()                 # les options restent en tête du plein écran

    def keyPressEvent(self, event) -> None:  # noqa: N802 - API Qt
        """Échap quitte le plein écran, sauf dans la recherche où il l'efface."""
        if (event.key() == Qt.Key.Key_Escape and self._focus_mode
                and not self.search.hasFocus()):
            self._set_focus_mode(False)
            event.accept()
            return
        super().keyPressEvent(event)

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802 - API Qt
        """Si le gestionnaire de fenêtres sort du plein écran, replie le mode aussi.

        La sortie vient de l'extérieur : on ne remet pas la fenêtre dans l'état
        mémorisé, sinon un plein écran antérieur au mode serait réappliqué aussitôt.
        """
        super().changeEvent(event)
        if (event.type() == QEvent.Type.WindowStateChange and self._focus_mode
                and not self._focus_switching and not self._embedded):
            # Un changement d'état peut précéder la fin de showFullScreen : on laisse
            # la boucle d'événements se stabiliser avant de conclure à une sortie.
            QTimer.singleShot(0, self._check_focus_fullscreen)

    def _check_focus_fullscreen(self) -> None:
        """Replie le mode si la fenêtre qui le porte n'est plus en plein écran."""
        if not self._focus_mode or self._focus_switching:
            return
        target = self._focus_target
        if (target is None or not target.isVisible() or target.isMinimized()
                or target.isFullScreen()):
            return
        self._set_focus_mode(False, restore_window=False)

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - API Qt
        """Fermer l'onglet pendant le mode rend d'abord la fenêtre hôte à son état précédent."""
        if self._focus_mode:
            self._set_focus_mode(False)
        self._focus_timer.stop()
        self._search_timer.stop()
        pending = []
        report_worker = getattr(self, "_report_worker", None)
        if report_worker is not None and report_worker.isRunning():
            pending.append(report_worker)
        recompare_worker = getattr(self, "_recompare_worker", None)
        if recompare_worker is not None and recompare_worker.isRunning():
            pending.append(recompare_worker)
        pending.extend(worker for worker in getattr(self, "_path_workers", ()) if worker.isRunning())
        if pending:
            self._close_deferred = True
            for worker in pending:
                worker.cancel()
            event.ignore()
            return
        self._close_deferred = False
        super().closeEvent(event)

    def resizeEvent(self, event) -> None:  # noqa: N802 - API Qt
        """En plein écran, l'arbre suit la nouvelle hauteur disponible."""
        super().resizeEvent(event)
        if not (self._focus_mode and self._cmp is not None):
            return
        self._update_focus_options_width()
        viewport = self.scroll.viewport().height()
        if viewport > 0 and viewport != self._focus_viewport_height:
            self._fit_results_height()

    # ── Types de fichiers ────────────────────────────────────────────────────
    def _build_type_menu(self) -> None:
        """Menu de cases à cocher : le filtre peut combiner plusieurs familles."""
        self.type_menu = QMenu(self)
        self.type_checks: dict[str, CheckBox] = {}
        selected = set(self._initial_type_kinds())
        for kind, label in TYPE_CHOICES:
            label = _translate_type(label)
            check = CheckBox(label)
            check.setChecked(kind in selected)
            check.toggled.connect(partial(self._on_type_toggled, kind))
            holder = QWidget(self.type_menu)
            row = QHBoxLayout(holder)
            row.setContentsMargins(12, 4, 12, 4)
            row.addWidget(check)
            action = QWidgetAction(self.type_menu)
            action.setDefaultWidget(holder)
            self.type_menu.addAction(action)
            self.type_checks[kind] = check

        # Le menu prépare le choix : cocher une famille ne relance plus l'analyse.
        # « Valider » applique les cases et ne relance qu'une seule fois.
        self.type_menu.addSeparator()
        apply_holder = QWidget(self.type_menu)
        apply_row = QHBoxLayout(apply_holder)
        apply_row.setContentsMargins(12, 6, 12, 6)
        apply_row.addStretch(1)
        self.type_apply = QPushButton(self.tr("Valider"))
        self.type_apply.setProperty("kind", "primary")
        self.type_apply.setAccessibleName(self.tr("Valider les types de fichiers"))
        self.type_apply.setToolTip(self.tr(
            "Applique les familles cochées et relance la comparaison si elle est déjà affichée."))
        self.type_apply.clicked.connect(self._apply_type_selection)
        apply_row.addWidget(self.type_apply)
        apply_action = QWidgetAction(self.type_menu)
        apply_action.setDefaultWidget(apply_holder)
        self.type_menu.addAction(apply_action)

        self.type_button = QPushButton()
        self.type_button.setProperty("kind", "secondary")
        # Le chevron vient de la feuille de style, une seule fois : le libellé n'en
        # porte plus un second, et macOS n'ajoute pas son propre indicateur natif.
        self.type_button.setProperty("hasMenu", True)
        self.type_button.setMenu(self.type_menu)
        self.type_button.setMinimumWidth(scaled(170))
        self.type_button.setAccessibleName(self.tr("Types de fichiers comparés"))
        self._type_tooltip = self.tr("Choisit les familles de fichiers comptées dans chaque dossier.\n"
                                     "Toutes les cases sont cochées par défaut ; les fichiers cachés et "
                                     "système sont toujours ignorés. Les changements s'appliquent "
                                     "avec « Valider ».")
        self.type_button.setToolTip(self._type_tooltip)
        self._applied_type_kinds = self._selected_type_kinds()
        self._refresh_type_button()

    def _all_type_kinds(self) -> tuple[str, ...]:
        return tuple(kind for kind, _label in TYPE_CHOICES)

    def _initial_type_kinds(self) -> tuple[str, ...]:
        """Reprend le réglage multiple ; migre l'ancien choix unique au premier passage."""
        saved = self.prefs.get("file_kinds", None)
        if isinstance(saved, (list, tuple)):
            chosen = {str(kind) for kind in saved}
            selected = tuple(kind for kind, _label in TYPE_CHOICES if kind in chosen)
            return selected or self._all_type_kinds()        # tout est coché par défaut

        legacy = str(self.prefs.get("file_kind", eng.FILE_KIND_ALL))
        if legacy == eng.FILE_KIND_MEDIA:
            return (eng.FILE_KIND_IMAGES, eng.FILE_KIND_VIDEOS, eng.FILE_KIND_AUDIO)
        if legacy == eng.FILE_KIND_DEFAULT:
            return (eng.FILE_KIND_IMAGES, eng.FILE_KIND_VIDEOS, eng.FILE_KIND_AUDIO,
                    eng.FILE_KIND_OTHER)
        if legacy in TYPE_LABELS:
            return (legacy,)
        return self._all_type_kinds()

    def _selected_type_kinds(self) -> tuple[str, ...]:
        return tuple(kind for kind, _label in TYPE_CHOICES if self.type_checks[kind].isChecked())

    def _type_summary(self) -> str:
        selected = self._selected_type_kinds()
        if len(selected) == len(TYPE_CHOICES):
            return self.tr("Tous les types")
        if not selected:
            return self.tr("Aucun type")
        if len(selected) == 1:
            return _translate_type(TYPE_LABELS[selected[0]])
        return self.tr("{label} + {count}").format(
            label=_translate_type(TYPE_LABELS[selected[0]]), count=len(selected) - 1)

    def _refresh_type_button(self) -> None:
        """Le bouton annonce la sélection ; un point signale un choix non validé."""
        pending = self._selected_type_kinds() != self._applied_type_kinds
        prefix = "● " if pending else ""
        self.type_button.setText(f"{prefix}{self._type_summary()}")
        self.type_button.setToolTip(
            self.tr("Familles en attente : ouvrez le menu et cliquez sur « Valider » "
                    "pour les appliquer.") if pending else self._type_tooltip)

    def _on_type_toggled(self, kind: str, checked: bool) -> None:
        if self._updating_types:
            return
        # Une comparaison sans aucune famille ne dit rien : on conserve la dernière case.
        if not checked and not self._selected_type_kinds():
            self._updating_types = True
            self.type_checks[kind].setChecked(True)
            self._updating_types = False
            return
        # Le choix se prépare dans le menu : aucune analyse n'est relancée avant
        # « Valider ». Le bouton annonce la sélection en attente.
        self._refresh_type_button()
        self._refresh_run_state()

    def _apply_type_selection(self) -> None:
        """Valide les cases du menu : enregistre le choix et relance une seule fois."""
        chosen = self._selected_type_kinds()
        if not chosen:
            return
        self._applied_type_kinds = chosen
        self.prefs.set("file_kinds", list(chosen))
        self._refresh_type_button()
        self._refresh_run_state()
        self.type_menu.close()
        if (self._cmp is not None and not self.is_busy()
                and self.field_a.path().strip() and self.field_b.path().strip()):
            self.on_run()

    # ── Dossiers ────────────────────────────────────────────────────────────
    def open_paths(self, paths: list[str]) -> None:
        """Résout les dossiers déposés hors du fil UI (un accès disque par fichier)."""
        if not paths:
            return
        self._path_generation += 1
        generation = self._path_generation
        worker = PathImportWorker(list(paths), self)
        self._path_workers.add(worker)
        worker.completed.connect(
            lambda dirs, gen=generation, w=worker: self._on_paths_resolved(dirs, gen, w))
        worker.failed.connect(
            lambda message, w=worker: self._on_paths_failed(message))
        worker.finished.connect(lambda w=worker: self._on_path_worker_finished(w))
        worker.start()

    def _on_paths_resolved(self, dirs: object, generation: int,
                           worker: PathImportWorker) -> None:
        if generation != self._path_generation or not isinstance(dirs, list):
            return
        self._imported_checks = dict(getattr(worker, "directory_checks", {}) or {})
        self._imported_same = bool(getattr(worker, "same_folder", False))
        self._imported_paths = tuple(eng.clean_path(str(d)) for d in dirs[:2])
        if dirs:
            self.field_a.set_path(dirs[0])
        if len(dirs) > 1:
            self.field_b.set_path(dirs[1])

    def _on_paths_failed(self, message: str) -> None:
        self.log_panel.append_log("WARN", self.tr("Import impossible : {error}").format(error=message))

    def _on_path_worker_finished(self, worker: PathImportWorker) -> None:
        self._path_workers.discard(worker)
        worker.deleteLater()
        self._maybe_close_deferred()

    def _maybe_close_deferred(self) -> None:
        if not getattr(self, "_close_deferred", False):
            return
        if (self._report_worker is not None or self._recompare_worker is not None
                or any(worker.isRunning() for worker in self._path_workers)):
            return
        self._close_deferred = False
        if self.is_busy():
            # L'analyse en cours prend le relais : ModuleWindow relance close()
            # à la fin réelle du worker principal.
            self._close_pending = True
            return
        self.close()

    def on_open(self) -> None:
        start = str(self.prefs.get("last_dir", "") or "")
        files = choose_files(self, self.tr("Importer des fichiers"), start)
        if files:
            self.prefs.set("last_dir", str(Path(files[0]).parent))
            self.open_paths(files)

    def on_open_folder(self) -> None:
        start = str(self.prefs.get("last_dir", "") or "")
        folder = choose_directory(self, self.tr("Importer un dossier"), start)
        if not folder:
            return
        self.prefs.set("last_dir", folder)
        (self.field_a if not self.field_a.path().strip() else self.field_b).set_path(folder)

    def _swap(self) -> None:
        if self.is_busy():
            return
        if not (self.field_a.path().strip() and self.field_b.path().strip()):
            return
        self.field_a.animate_swap(self.field_b)

    def _on_folder_changed(self, _path: str = "") -> None:
        self._refresh_run_state()
        self._update_swap_enabled()

    def _update_swap_enabled(self, *_args: object) -> None:
        """Le symbole d'échange reste grisé tant que les deux dossiers sont inutilisables."""
        a_raw = self.field_a.path().strip()
        b_raw = self.field_b.path().strip()
        available = False
        if not self.is_busy() and a_raw and b_raw:
            a, b = eng.clean_path(a_raw), eng.clean_path(b_raw)
            if len(self._imported_paths) == 2 and {a, b} == set(self._imported_paths):
                available = not self._imported_same
            else:
                available = not _same_folder(a, b)
        set_action_available(self.btn_swap, available)

    def _dir_exists(self, path: str) -> bool:
        """Résultat déjà vérifié hors fil UI pour un dossier importé, sinon disque."""
        cached = self._imported_checks.get(path)
        return bool(cached) if cached is not None else Path(path).is_dir()

    def _refresh_run_state(self) -> None:
        """« Démarrer l'analyse » exige deux dossiers distincts et au moins un type."""
        a = eng.clean_path(self.field_a.path())
        b = eng.clean_path(self.field_b.path())
        if not a or not b:
            self.set_run_enabled(False)
            return
        if len(self._imported_paths) == 2 and {a, b} == set(self._imported_paths):
            same = self._imported_same
        else:
            same = _same_folder(a, b)
        self.set_run_enabled(not same and self._dir_exists(a) and self._dir_exists(b)
                             and bool(self._selected_type_kinds()))

    # ── Analyse ─────────────────────────────────────────────────────────────
    def on_run(self, *_args: object, preserve_search: bool = False) -> None:
        if self.is_busy():
            return
        a, b = eng.clean_path(self.field_a.path()), eng.clean_path(self.field_b.path())
        if not a or not b:
            QMessageBox.warning(self, self.tr("Champs vides"), self.tr("Renseignez les deux dossiers."))
            return
        try:
            if Path(a).resolve() == Path(b).resolve():
                QMessageBox.warning(self, self.tr("Même dossier"), self.tr("Les deux chemins sont identiques."))
                return
        except (ValueError, OSError) as exc:
            _log.debug("Comparaison de chemins impossible : %s", exc)
        file_kinds = self._selected_type_kinds()
        if not file_kinds:
            return
        # Une analyse lancée sans passer par « Valider » applique quand même la
        # sélection courante : le réglage enregistré reste celui qui a servi.
        self._applied_type_kinds = file_kinds
        self.prefs.set("file_kinds", list(file_kinds))
        self._refresh_type_button()
        self.copy_button.setEnabled(False)
        self.export_button.setEnabled(False)
        self._preserve_search_once = bool(preserve_search)
        self._recompare_generation += 1
        if self._recompare_worker is not None:
            self._recompare_worker.cancel()
        worker = CompareWorker(a, b, file_kinds=file_kinds,
                               compare_content=self.chk_content.isChecked())
        worker.steps_planned.connect(self._on_segments)
        self._reset_progress_legend()
        self.run_worker(worker,
                        on_completed=self._on_done,
                        on_cancelled=self._on_cancelled,
                        lock_widgets=self._lockables,
                        on_failed=self._on_failed,
                        import_progress=[self.field_a.import_progress, self.field_b.import_progress],
                        determinate_start=True,
                        history_action="Comparaison de dossiers")

    def _on_segments(self, segments: object) -> None:
        """Découpe la barre selon les phases annoncées par le worker.

        Deux segments au plus : les empreintes exactes couvrent les fichiers audités
        et sont rapides ; l'analyse visuelle ne couvre que les images, plus lentes.
        Leur largeur suit les unités de travail annoncées, comme dans Convert.
        """
        entries: list[tuple[str, str, int]] = []
        if isinstance(segments, (list, tuple)):
            for item in segments:
                if not isinstance(item, (list, tuple)) or len(item) != 3:
                    continue
                key, label, count = item
                try:
                    count = int(count)
                except (TypeError, ValueError):
                    continue
                if count > 0:
                    entries.append((str(label), PROGRESS_COLORS.get(str(key), "seg_copy"), count))
        if not entries:
            self._reset_progress_legend()
            return
        self.progress_bar.set_segments([(count, color) for _label, color, count in entries])
        self.progress_legend.set_entries(entries)
        total = sum(count for _label, _color, count in entries) or 1
        running = 0.0
        self._segment_bounds = []
        for _label, _color, count in entries:
            running += count
            self._segment_bounds.append(running / total)
        lines = "\n".join(f"{label} : {count}" for label, _color, count in entries)
        tooltip = self.tr(
            "Progression de l'analyse :\n{lines}\n\n"
            "Empreintes : lecture des octets exacts (rapide).\n"
            "Analyse visuelle : images (plus lente).\n"
            "Les effectifs portent sur les deux dossiers. Les vidéos ne sont pas vérifiées ; "
            "les liens symboliques ne sont pas suivis et restent non vérifiés ; "
            "les images sont déjà comptées dans les empreintes et comptent une seconde fois "
            "comme travail visuel.").format(lines=lines)
        self.progress_bar.setToolTip(tooltip)
        self.progress_legend.setToolTip(tooltip)
        self._sync_legend_active(self.progress_bar.value())

    def _on_worker_progress(self, done: int, total: int, _label: str = "") -> None:
        """Après un rebasage (même valeur, nouvelle échelle), recale la phase active."""
        super()._on_worker_progress(done, total, _label)
        self._sync_legend_active(self.progress_bar.value())

    def _sync_legend_active(self, value: int) -> None:
        """Met en gras la phase sous le front de la barre."""
        if not self._segment_bounds:
            return
        span = self.progress_bar.maximum() - self.progress_bar.minimum()
        if span <= 0:
            return
        ratio = (float(value) - self.progress_bar.minimum()) / span
        active = next((n for n, end in enumerate(self._segment_bounds) if ratio < end),
                      len(self._segment_bounds) - 1)
        self.progress_legend.set_active(active)

    def _reset_progress_legend(self) -> None:
        """Efface les segments et la légende (nouveau passage, fin ou annulation)."""
        self.progress_bar.clear_segments()
        self.progress_bar.setToolTip("")
        self.progress_legend.clear_entries()
        self._segment_bounds = []

    def _on_worker_finished(self) -> None:
        """La barre et sa légende disparaissent ensemble à la fin du worker."""
        super()._on_worker_finished()
        self._reset_progress_legend()

    def _on_open_failed(self, target: str) -> None:
        self.log_panel.append_log("WARN", self.tr("Impossible d'ouvrir : {path}").format(path=target))

    def _on_failed(self, message: str) -> None:
        self._discard_results()
        self.log_panel.append_log("ERR", f"Échec de l'analyse : {message}")

    def _on_cancelled(self) -> None:
        self._discard_results()

    def _discard_results(self) -> None:
        """Efface l'ancienne comparaison sans reconstruire son arbre pour la recherche."""
        self._preserve_search_once = False
        self._search_timer.stop()
        self._recompare_generation += 1
        if self._recompare_worker is not None:
            self._recompare_worker.cancel()
        if self._report_worker is not None:
            self._report_worker.cancel()
        self._cmp = None
        self.tree.discard()
        self.search.blockSignals(True)
        self.search.clear()
        self.search.blockSignals(False)
        self.search.setEnabled(False)
        self.lbl_search.hide()
        self.copy_button.setEnabled(False)
        self.export_button.setEnabled(False)

    def _on_done(self, result: object) -> None:
        if isinstance(result, eng.Comparison):
            reset_search = bool(self.search.text()) and not self._preserve_search_once
            self._preserve_search_once = False
            if reset_search:
                self._search_timer.stop()
                self.search.blockSignals(True)
                self.search.clear()
                self.search.blockSignals(False)
            self._cmp = result
            self._render(reset_search=reset_search)
            QTimer.singleShot(0, self._reveal_results)

    def _fit_results_height(self) -> None:
        """Donne aux résultats la hauteur de leur contenu, sans dépasser la fenêtre.

        Le nombre de lignes est plafonné à ce que le viewport peut afficher : au-delà,
        la hauteur finale vaut déjà ``cap`` et parcourir tout l'arbre est inutile.
        """
        if self._cmp is None:
            return
        row_h = self.tree.active_view().sizeHintForRow(0) or scaled(30)
        chrome = (self.tree.header_area.sizeHint().height()
                  + self.tree.stats.sizeHint().height()
                  + self.tree.kind_view.header().sizeHint().height() + scaled(32))
        content = self.scroll.widget()
        viewport = self.scroll.viewport().height()
        floor = scaled(300)
        if content is not None and viewport > 0:
            views_y = self.tree.mapTo(content, QPoint(0, 0)).y()
            if self._focus_mode:
                # Aucun chrome au-dessus des filtres : la mesure part du haut du
                # contenu, pour que le plein écran n'ajoute aucune barre extérieure.
                # La hauteur minimale peut descendre un peu sous 300 px logiques quand
                # la police ou le zoom agrandit les filtres : mieux vaut un arbre un
                # peu plus court qu'une barre de défilement extérieure.
                margin = content.layout().contentsMargins().bottom() if content.layout() else 0
                cap = max(0, viewport - views_y - margin)
                floor = scaled(240)
            else:
                filter_y = self.chk_diff.mapTo(content, QPoint(0, 0)).y()
                cap = max(scaled(300), viewport - (views_y - filter_y) + scaled(8))
        else:
            cap = scaled(520)
        limit = max(1, math.ceil(max(0, cap - chrome) / row_h) + 1)
        rows = self.tree.row_count(limit)
        if rows <= 0:
            self.tree.setMinimumHeight(scaled(300))
            return
        if self._focus_mode and content is not None and viewport > 0:
            self._focus_viewport_height = viewport
        desired = chrome + rows * row_h
        self.tree.setMinimumHeight(max(floor, min(cap, desired)))

    def _reveal_results(self) -> None:
        """Après l'analyse, place la barre de filtres en haut du défilement.

        Le déplacement s'arrête de lui-même si le contenu est plus court que la fenêtre :
        le filtre reste alors aussi haut que possible, sans créer de vide artificiel.
        """
        if self._cmp is None or self.scroll is None:
            return
        try:
            has_rows = self.tree.has_rows()
        except RuntimeError:                    # fenêtre déjà détruite avant le minuteur
            return
        if not has_rows:
            return
        content = self.scroll.widget()
        if content is None:
            return
        target = self.chk_diff.mapTo(content, QPoint(0, 0)).y() - scaled(8)
        bar = self.scroll.verticalScrollBar()
        bar.setValue(max(0, min(target, bar.maximum())))

    def _apply_display(self, *_args: object) -> None:
        """Applique la disposition : arbre mélangé ou deux arbres face à face."""
        layout = str(self.layout_control.currentData() or self._layout)
        self._layout = layout if layout in (DISPLAY_PARALLEL, DISPLAY_MIXED) else DISPLAY_MIXED
        self.prefs.set("scope_layout", self._layout)
        self.tree.set_tree_mode("kinds" if self._layout == DISPLAY_MIXED else "folders")
        self._update_search_label()
        if self._cmp is not None:
            self._fit_results_height()

    def _on_diff_toggled(self, value: bool) -> None:
        self.prefs.set("only_differences", bool(value))
        self._render()

    def _refresh_content_note(self) -> None:
        """Rappelle en permanence ce que couvre le mode de comparaison choisi."""
        if self.chk_content.isChecked():
            self.lbl_content_note.setText(self.tr(
                "Images lisibles par Pillow : octets exacts puis empreinte visuelle (dHash), pour "
                "reconnaître une conversion. Fichiers audio, documents et autres fichiers : octets "
                "exacts. Les vidéos ne sont pas vérifiées : leurs noms restent listés et un double-clic "
                "les ouvre pour une comparaison manuelle. Les liens symboliques ne sont pas suivis "
                "et restent non vérifiés. Un JSON Takeout reste un document à part, pas un média."))
        else:
            self.lbl_content_note.setText(self.tr(
                "Sans vérification du contenu, Scope compare la structure et les effectifs — "
                "pas l'identité des fichiers. Les liens symboliques ne sont pas suivis et restent "
                "non vérifiés."))

    def _on_content_toggled(self, value: bool) -> None:
        """Recalcule avec les empreintes déjà calculées, ou relance l'analyse pour les obtenir."""
        self.prefs.set("scope_compare_content", bool(value))
        self._refresh_content_note()
        if self._cmp is None or self.is_busy() or self._recompare_worker is not None:
            return
        ready = self._cmp.a.digests is not None and self._cmp.b.digests is not None
        if value and not ready:
            # Les empreintes n'ont pas été calculées lors de l'analyse : il faut relire
            # les fichiers. La case est déjà cochée, le worker lancé les calculera ;
            # la recherche en cours doit survivre à cette relance.
            self.on_run(preserve_search=True)
            return
        self._recompare_generation += 1
        generation = self._recompare_generation
        worker = RecompareWorker(self._cmp.a, self._cmp.b, bool(value), self)
        self._recompare_worker = worker
        self.chk_content.setEnabled(False)
        worker.completed.connect(
            lambda result, gen=generation: self._on_recompare_done(result, gen))
        worker.failed.connect(
            lambda message, gen=generation: self._on_recompare_failed(message, gen))
        worker.finished.connect(lambda w=worker: self._on_recompare_finished(w))
        worker.start()

    def _on_recompare_done(self, result: object, generation: int) -> None:
        if generation != self._recompare_generation or self.is_busy():
            return
        if isinstance(result, eng.Comparison) and self._cmp is not None:
            self._cmp = result
            self._render()
            self._fit_results_height()

    def _on_recompare_failed(self, message: str, generation: int) -> None:
        if generation == self._recompare_generation and message:
            self.log_panel.append_log("ERR", self.tr("Recalcul impossible : {error}").format(error=message))

    def _on_recompare_finished(self, worker: RecompareWorker) -> None:
        if self._recompare_worker is worker:
            self._recompare_worker = None
        worker.deleteLater()
        if not self.is_busy():
            self.chk_content.setEnabled(True)
        self._maybe_close_deferred()

    def _refresh_search_ui(self) -> None:
        """La recherche porte sur les dossiers et les fichiers, visibles sans audit."""
        self.search.setPlaceholderText(self.tr("Rechercher un dossier ou un fichier…"))
        self.search.setAccessibleName(self.tr("Rechercher un dossier ou un fichier"))
        self.search.setToolTip(self.tr(
            "Ne garde que les dossiers et fichiers concernés et ouvre le chemin jusqu'aux "
            "résultats, sans tenir compte des accents ni de la casse.\n"
            "La recherche porte sur toute la comparaison, même avec « Seulement les différences »."
            "\nCtrl+F pour y accéder, Échap pour effacer."))
        self.lbl_search.setToolTip(
            self.tr("Dossiers dont le nom ou un fichier correspond à la recherche, même hors "
                    "du filtre « Seulement les différences »."))

    def _on_search_changed(self, text: str) -> None:
        """Temporise la frappe ; un champ vidé s'applique tout de suite."""
        if not text.strip():
            self._search_timer.stop()
            self._apply_search()
            return
        self._search_timer.start()

    def _apply_search(self) -> None:
        self.tree.set_search(self.search.text())
        self._update_search_label()

    def _update_search_label(self) -> None:
        query = self.search.text().strip()
        if not query or self._cmp is None:
            self.lbl_search.hide()
            self.search.refresh_width()
            return
        count = self.tree.search_result_count()
        no_match = self.tree.search_no_match()
        if count:
            template = self.tr("{count} dossier") if count <= 1 else self.tr("{count} dossiers")
            self.lbl_search.setText(template.format(count=count))
            self.lbl_search.show()
            if self._focus_mode:
                # Le compteur peut allonger une rangée : la colonne s'ajuste.
                self._update_focus_options_width()
        elif no_match:
            self.lbl_search.setText(self.tr("Aucun résultat"))
            self.lbl_search.setToolTip(
                self.tr("Aucun dossier ni fichier ne correspond à la recherche."))
            self.lbl_search.show()
            if self._focus_mode:
                self._update_focus_options_width()
        else:
            self.lbl_search.hide()
            if self._focus_mode:
                self._update_focus_options_width()
        self.search.refresh_width()

    def _focus_search(self) -> None:
        """Ctrl+F : sélectionne le champ de recherche, quel que soit l'affichage actif."""
        if not self.search.isEnabled():
            return
        self.search.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self.search.selectAll()

    def _clear_search(self) -> None:
        if self.search.text():
            self.search.clear()
        target = self.tree.active_view()
        if target is not None:
            target.setFocus(Qt.FocusReason.OtherFocusReason)

    def _render(self, *, reset_search: bool = False) -> None:
        cmp = self._cmp
        if cmp is None:
            return
        self.search.setEnabled(True)
        self.tree.set_comparison(cmp, self.chk_diff.isChecked(), reset_search=reset_search)
        self._apply_display()
        self.copy_button.setEnabled(True)
        self.export_button.setEnabled(True)
        self._update_search_label()

    # ── Rapport ─────────────────────────────────────────────────────────────
    def _report(self) -> str | None:
        return eng.report_text(self._cmp, self.chk_diff.isChecked()) if self._cmp else None

    def _copy(self) -> None:
        if self._cmp is None or self._report_worker is not None:
            return
        worker = ReportWorker(self._cmp, self.chk_diff.isChecked(), "txt",
                              mode="copy", parent=self)
        self._report_worker = worker
        self.copy_button.setEnabled(False)
        self.export_button.setEnabled(False)
        worker.completed.connect(self._on_report_copied)
        worker.failed.connect(lambda message: self._on_report_failed(message, "copy"))
        worker.finished.connect(lambda w=worker: self._on_report_finished(w))
        worker.start()

    def _export(self) -> None:
        if self._cmp is None or self._report_worker is not None:
            return
        filters = ";;".join((self.tr("Texte (*.txt)"), self.tr("CSV (*.csv)"),
                              self.tr("HTML (*.html)")))
        path = choose_save_file(
            self, self.tr("Exporter les résultats"), "comparaison_dossiers.txt", filters)
        if not path:
            return
        suffix = Path(path).suffix.lower()
        fmt = "csv" if suffix == ".csv" else "html" if suffix in (".html", ".htm") else "txt"
        worker = ReportWorker(self._cmp, self.chk_diff.isChecked(), fmt,
                              path=path, mode="export", parent=self)
        self._report_worker = worker
        self.copy_button.setEnabled(False)
        self.export_button.setEnabled(False)
        worker.completed.connect(lambda _result, target=path: self._on_report_exported(target))
        worker.failed.connect(lambda message: self._on_report_failed(message, "export"))
        worker.finished.connect(lambda w=worker: self._on_report_finished(w))
        worker.start()

    def _on_report_copied(self, text: object) -> None:
        if isinstance(text, str) and text:
            QApplication.clipboard().setText(text)
            self.log_panel.append_log("OK", "Rapport copié dans le presse-papiers.")

    def _on_report_exported(self, path: str) -> None:
        self.log_panel.append_log("OK", f"Rapport exporté : {path}")

    def _on_report_failed(self, message: str, mode: str) -> None:
        if mode == "export":
            plain_message(self, QMessageBox.Icon.Critical, self.tr("Erreur"), message)
        else:
            self.log_panel.append_log("ERR", self.tr("Copie impossible : {error}").format(error=message))

    def _on_report_finished(self, worker: ReportWorker) -> None:
        if self._report_worker is worker:
            self._report_worker = None
        worker.deleteLater()
        if self._cmp is not None and not self.is_busy():
            self.copy_button.setEnabled(True)
            self.export_button.setEnabled(True)
        self._maybe_close_deferred()
