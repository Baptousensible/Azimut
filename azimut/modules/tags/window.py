"""Fenêtre d'Azimut Tags : liste de fichiers, tableau des métadonnées, modifications en attente."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QEvent, QT_TRANSLATE_NOOP, Qt, QTimer
from PySide6.QtGui import QCloseEvent, QKeySequence, QShortcut
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QFormLayout, QFrame,
                               QHBoxLayout, QInputDialog, QLabel, QLineEdit, QMessageBox, QPushButton,
                               QScrollArea, QSplitter, QStackedWidget, QVBoxLayout,
                               QWidget)

from azimut.core import binaries
from azimut.core.binaries import BinaryNotFoundError
from azimut.core.fsutil import format_size
from azimut.core.module_spec import ModuleSpec
from azimut.core.prefs import Preferences
from azimut.core.storage import get_storage
from azimut.modules.tags import engine as eng
from azimut.modules.tags.workers import ReadWorker, UndoWorker, WriteWorker
from azimut.ui.controls import (CheckBox, HoldConfirmButton, SearchField, SegmentedControl,
                                 set_action_available)
from azimut.ui.file_dialog import choose_directory, choose_files
from azimut.ui.flow_layout import FlowLayout
from azimut.ui.module_window import ModuleWindow
from azimut.ui.theme import ThemeManager, scaled, token
from azimut.ui.widgets import Card, Column, DataTable, DropZone, MediaPreview, plain_message


OP_LABELS = {"set": QT_TRANSLATE_NOOP("TagsWindow", "Définir"),
             "delete": QT_TRANSLATE_NOOP("TagsWindow", "Supprimer")}


def _translate_op(text: str) -> str:
    """Traduit un libellé d'opération extrait par ``QT_TRANSLATE_NOOP`` à l'affichage."""
    return QCoreApplication.translate("TagsWindow", text)
_Yes, _No = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No


class _GpsDialog(QDialog):
    """Saisie et validation d'une position GPS."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(self.tr("Définir la position GPS"))
        self.values: tuple[float, float, float] | None = None
        form = QFormLayout(self)
        self._lat, self._lon, self._alt = QLineEdit(), QLineEdit(), QLineEdit()
        self._lat.setPlaceholderText(self.tr("ex. 48.8584 (entre -90 et 90)"))
        self._lon.setPlaceholderText(self.tr("ex. 2.2945 (entre -180 et 180)"))
        self._alt.setPlaceholderText(self.tr("facultative, en mètres"))
        form.addRow(self.tr("Latitude :"), self._lat)
        form.addRow(self.tr("Longitude :"), self._lon)
        form.addRow(self.tr("Altitude :"), self._alt)
        self._error = QLabel("")
        self._error.setTextFormat(Qt.TextFormat.PlainText)
        self._error.setWordWrap(True)
        self._error.setStyleSheet(f"color: {token('err_txt')};")
        form.addRow(self._error)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText(self.tr("Ajouter"))
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(self.tr("Annuler"))
        buttons.accepted.connect(self._validate)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def _validate(self) -> None:
        try:
            self.values = eng.validate_gps(self._lat.text(), self._lon.text(), self._alt.text())
        except ValueError as exc:
            self._error.setText(str(exc))
            return
        self.accept()


def _same_text(candidate: str, reference: str) -> bool:
    """Vrai si deux textes sont égaux, aux fins de ligne près (normalisées par la saisie)."""
    return (candidate == reference
            or candidate.replace("\r\n", "\n").replace("\r", "\n")
            == reference.replace("\r\n", "\n").replace("\r", "\n"))


class TagsWindow(ModuleWindow):
    """Éditeur de métadonnées : rien n'est écrit avant « Appliquer les modifications »."""

    # Même sur un seul fichier, l'écriture est trop rapide pour que la barre liquide
    # ait le temps de se voir : on lui réserve une durée minimale d'affichage.
    APPLY_MIN_PROGRESS_MS = 350

    def __init__(self, spec: ModuleSpec, parent: QWidget | None = None) -> None:
        super().__init__(spec, parent)
        self.set_run_label(self.tr("Appliquer les modifications"))
        self.set_run_icon("check")
        self._files: list[eng.FileTags] = []
        self._index: dict[str, int] = {}
        self._current_index: int | None = None
        self._current_entries: list[eng.TagEntry] = []
        self._pending: list[eng.TagChange] = []
        self._pending_targets: tuple[Path, ...] = ()
        self._exiftool: Path | None = None
        self._lockables: list[QWidget] = []
        # Mode « plein écran » : l'en-tête et la zone de dépôt se replient.
        self._focus_mode = False
        self._focus_switching = False
        self._focus_prev_state = Qt.WindowState.WindowNoState
        self._focus_prev_geometry = None
        self._focus_prev_normal_geometry = None
        self._focus_target: QWidget | None = None
        self._focus_log_was_visible = False
        self._build_ui()
        self._focus_shortcut = QShortcut(QKeySequence("F11"), self)
        self._focus_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._focus_shortcut.activated.connect(self._toggle_focus_mode)
        # Action de vue : la barre d'actions reste visible en plein écran et passe à
        # la ligne quand la fenêtre est étroite, sans déborder du panneau.
        self.btn_focus = self.add_action_button(
            self.tr("Plein écran"), self._toggle_focus_mode, kind="secondary",
            tooltip=self.tr("Afficher les fichiers et les métadonnées en plein écran, ou revenir "
                            "à la fenêtre normale (F11)"))
        self.btn_focus.setAccessibleName(self.tr("Plein écran"))
        self.btn_focus.setEnabled(False)
        self.busyChanged.connect(self._on_busy_changed)
        self._refresh_files_actions()
        self._refresh_meta_actions()
        self._refresh_pending_actions()
        self._undo_btn = self.add_action_button(
            self.tr("Annuler la dernière application"), self._undo_last, kind="secondary",
            tooltip=self.tr("Rétablit les valeurs d'avant la dernière application"),
            button_class=HoldConfirmButton)
        self._undo_btn.set_action_icon("arrow-left")
        self._init_binary()
        self._refresh_undo_button()

    # ── Construction ─────────────────────────────────────────────────────
    def _build_ui(self) -> None:
        root = QWidget()
        outer = QVBoxLayout(root)
        outer.setContentsMargins(12, 12, 12, 12)
        outer.setSpacing(10)

        self._drop = DropZone(self.tr("Glissez des fichiers ou des dossiers ici (ou cliquez pour parcourir)"))
        self._drop.setMinimumHeight(scaled(64))
        # Le maximum suit le zoom : à 150 %, un minimum de 96 px dépassait un plafond
        # resté à 90 px, et Qt retenait la plus grande des deux contraintes.
        self._drop.setMaximumHeight(scaled(90))
        self._drop.pathsDropped.connect(self.open_paths)
        outer.addWidget(self._drop)

        split = QSplitter(Qt.Orientation.Horizontal)
        files_card = Card(self.tr("Fichiers"))
        self._files_table = DataTable([
            Column("name", self.tr("Nom"), 220, stretch=True), Column("type", self.tr("Type"), 60),
            Column("size", self.tr("Taille"), 80, align="right"), Column("tags", self.tr("Tags"), 55, align="right"),
            Column("state", self.tr("État"), 130)])
        self._files_table.set_empty_text(self.tr("Aucun fichier : ouvrez des fichiers pour lire leurs métadonnées."))
        self._files_table.selectionRowsChanged.connect(self._on_files_selected)
        self._sel_label = QLabel(self.tr("Aucun fichier."))
        files_card.body_layout.addWidget(self._files_table, 1)
        files_card.body_layout.addWidget(self._sel_label)
        split.addWidget(files_card)

        meta_card = Card(self.tr("Métadonnées"))
        self._meta_title = QLabel("")
        self._meta_title.setTextFormat(Qt.TextFormat.PlainText)
        self._meta_title.setVisible(False)
        # Replié en loupe, le champ n'impose plus la largeur de son texte d'invite
        # au panneau ; déplié, il reste borné pour laisser sa place au tableau.
        self._filter = SearchField(expanded_width=320, available_width=self._filter_room)
        self._filter.setPlaceholderText(self.tr("Filtrer les tags (groupe, nom ou valeur)…"))
        self._filter.setClearButtonEnabled(True)
        # La colonne « État » garde au minimum « En attente » entier ; « Lecture seule »,
        # plus long, tient dès que la table est un peu large ou sur grand écran. La largeur
        # minimale se mesure dans la langue courante avec la marge réelle d'une cellule
        # (padding horizontal 4 px de chaque côté + marge de texte de Qt et une réserve).
        zoom = ThemeManager.instance().zoom() or 1.0
        state_advance = self.fontMetrics().horizontalAdvance(self.tr("En attente"))
        state_min = max(1, round((state_advance + 2 * scaled(4) + scaled(8)) / zoom))
        # La table des métadonnées est plus étroite que la somme des colonnes : DataTable
        # répartit l'espace au prorata des largeurs déclarées. Les poids donnent la priorité
        # aux noms de balises (Tag) et aux valeurs pour que « GPSLongitude » et « Composite »
        # restent entiers, sans écraser les colonnes voisines à la taille d'ouverture.
        self._meta = DataTable([
            Column("group", self.tr("Groupe"), 120), Column("name", self.tr("Tag"), 390),
            Column("value", self.tr("Valeur"), 415, stretch=True),
            Column("state", self.tr("État"), 120, min_width=state_min)])
        self._filter.textChanged.connect(self._meta.set_filter_text)
        self._meta.rowActivated.connect(self._edit_tag)
        self._meta.selectionRowsChanged.connect(lambda _rows: self._refresh_meta_actions())
        meta_btns = FlowLayout(h_spacing=8, v_spacing=6)
        self._edit_btn = QPushButton(self.tr("Modifier la valeur…"))
        self._del_btn = HoldConfirmButton(self.tr("Supprimer le tag"))
        self._del_btn.setProperty("kind", "danger")      # action destructive
        self._del_btn.setToolTip(self.tr(
            "Maintenez le bouton appuyé pour supprimer le tag sélectionné."))
        self._edit_btn.clicked.connect(self._edit_selected)
        self._del_btn.clicked.connect(self._delete_selected_tags)
        meta_btns.addWidget(self._edit_btn)
        meta_btns.addWidget(self._del_btn)
        meta_card.body_layout.addWidget(self._meta_title)
        meta_card.body_layout.addWidget(self._filter, 0, Qt.AlignmentFlag.AlignLeft)
        meta_card.body_layout.addWidget(self._meta, 1)
        meta_card.body_layout.addLayout(meta_btns)
        split.addWidget(meta_card)
        # Les deux tableaux ont besoin de la même largeur : donner plus à Fichiers
        # réduisait Métadonnées à une bande de 200 px à 150 %.
        split.setStretchFactor(0, 1)
        split.setStretchFactor(1, 1)
        split.setSizes([1000, 1000])
        split.setChildrenCollapsible(False)
        self._split = split

        pend_card = Card(self.tr("Modifications en attente (rien n'est écrit avant « Appliquer les modifications »)"))
        self._pending_table = DataTable([
            Column("op", self.tr("Opération"), 100), Column("tag", self.tr("Tag"), 260),
            Column("value", self.tr("Valeur"), 300, stretch=True)])
        self._pending_table.selectionRowsChanged.connect(lambda _rows: self._refresh_pending_actions())
        self._pending_targets_label = QLabel("")
        self._pending_targets_label.setTextFormat(Qt.TextFormat.PlainText)
        self._pending_targets_label.setWordWrap(True)
        self._pending_targets_label.setVisible(False)
        pend_card.body_layout.addWidget(self._pending_targets_label)
        pend_btns = FlowLayout(h_spacing=8, v_spacing=6)
        self._pend_remove = QPushButton(self.tr("Retirer la sélection"))
        self._pend_clear = QPushButton(self.tr("Tout retirer"))
        self._pend_remove.clicked.connect(self._remove_pending)
        self._pend_clear.clicked.connect(self._clear_pending)
        pend_btns.addWidget(self._pend_remove)
        pend_btns.addWidget(self._pend_clear)
        pend_card.body_layout.addWidget(self._pending_table)
        pend_card.body_layout.addLayout(pend_btns)

        # Deux pages avec le même sélecteur à capsule glissante que les thèmes. Le
        # sélecteur garde sa largeur naturelle : quand la fenêtre est étroite, les
        # deux actions passent sur une seconde ligne au lieu de le chevaucher.
        self._nav = QWidget()
        self._nav.installEventFilter(self)
        nav_root = QVBoxLayout(self._nav)
        nav_root.setContentsMargins(0, 0, 0, 0)
        nav_root.setSpacing(4)
        self._nav_top = QHBoxLayout()
        self._nav_top.setContentsMargins(0, 0, 0, 0)
        self._nav_top.setSpacing(4)
        nav_root.addLayout(self._nav_top)
        self._nav_bottom = QWidget()
        self._nav_bottom_layout = QHBoxLayout(self._nav_bottom)
        self._nav_bottom_layout.setContentsMargins(0, 0, 0, 0)
        self._nav_bottom_layout.setSpacing(4)
        nav_root.addWidget(self._nav_bottom)
        self._nav_bottom.setVisible(False)
        self._nav_wide: bool | None = None
        self._subtab_strip = SegmentedControl()
        for label in (self.tr("Fichiers et métadonnées"), self.tr("Modifications en attente")):
            self._subtab_strip.addItem(label)
        self._subtab_strip.currentIndexChanged.connect(self._show_subtab)
        self._recursive = CheckBox(self.tr("Inclure les sous-dossiers"))
        self._recursive.setChecked(bool(self.prefs.get("recursive", True)))
        self._recursive.toggled.connect(lambda v: self.prefs.set("recursive", bool(v)))
        self._clear_btn = QPushButton(self.tr("Vider la liste"))
        self._clear_btn.clicked.connect(self._on_clear_files)
        self._arrange_nav(force=True)
        outer.addWidget(self._nav)

        self.subtabs = QStackedWidget()
        self.subtabs.addWidget(split)
        self.subtabs.addWidget(pend_card)
        outer.addWidget(self.subtabs, 1)
        outer.addWidget(self.action_bar)
        self._show_subtab(0)
        self.set_content(root)

        side = QWidget()
        sl = QVBoxLayout(side)
        # Un seul aperçu média : vignette pour les images, lecteur pour l'audio et la vidéo.
        # Son bouton « Ouvrir dans une application » est petit, juste sous la timeline.
        self._media = MediaPreview(260, volume_controls=True)
        self._media.open_btn.failed.connect(lambda msg: self.log_panel.append_log("WARN", msg))
        sl.addWidget(self._media)
        presets = Card(self.tr("Préréglages"))
        self._preset_btns = []
        for text, cb in ((self.tr("Supprimer le GPS"), self._preset_delete_gps),
                         (self.tr("Supprimer toutes les métadonnées…"), self._preset_delete_all),
                         (self.tr("Définir la date de prise de vue…"), self._preset_set_date),
                         (self.tr("Définir la position GPS…"), self._preset_set_gps)):
            b = QPushButton(text)
            b.clicked.connect(cb)
            presets.body_layout.addWidget(b)
            self._preset_btns.append(b)
        sl.addWidget(presets)
        options = Card(self.tr("Options"))
        self._align = CheckBox(self.tr("Aligner la date de modification du fichier"))
        self._align.setToolTip(self.tr("Après écriture de la date de prise de vue, la date de modification du fichier est alignée dessus."))
        self._align.setChecked(bool(self.prefs.get("tags_align_mtime", True)))
        self._align.toggled.connect(lambda value: self.prefs.set("tags_align_mtime", bool(value)))
        options.body_layout.addWidget(self._align)
        self._backup = CheckBox(self.tr("Conserver une copie de l'original"))
        self._backup.setToolTip(self.tr(
            "ExifTool laisse une copie « fichier.ext_original » à côté de chaque fichier modifié. "
            "Elle double temporairement l'espace occupé et n'est pas supprimée automatiquement."))
        self._backup.setChecked(bool(self.prefs.get("tags_backup", False)))
        self._backup.toggled.connect(lambda value: self.prefs.set("tags_backup", bool(value)))
        options.body_layout.addWidget(self._backup)
        sl.addWidget(options)
        sl.addStretch(1)
        # Comme pour Dedup, le panneau défile au lieu d'imposer sa hauteur totale à la
        # fenêtre : à 125 % ou 150 %, l'aperçu et les deux cartes dépassaient la hauteur
        # disponible sur un écran 1100 × 760.
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(side)
        side.setAutoFillBackground(False)
        scroll.viewport().setAutoFillBackground(False)
        self.set_side_panel(scroll, self.tr("Aperçu et préréglages"))

        self._lockables = [self._drop, self._edit_btn, self._del_btn, self._pend_remove, self._pend_clear,
                           self._clear_btn, self._align, self._backup, *self._preset_btns]
        self._arrange_split()

    def resizeEvent(self, event) -> None:  # noqa: N802 - API Qt
        super().resizeEvent(event)
        if hasattr(self, "_nav"):
            self._arrange_nav()
        self._arrange_split()

    def _arrange_split(self) -> None:
        """Empile Fichiers et Métadonnées quand côte à côte ils n'ont plus de place.

        À 150 %, le panneau d'aperçu et le zoom laissent ~700 px au contenu : deux
        tableaux de 5 et 4 colonnes y perdaient tous leurs en-têtes. En vertical, chaque
        tableau reprend toute la largeur et les cases restent lisibles.
        """
        if not hasattr(self, "_split") or not hasattr(self, "_content_widget"):
            return
        stacked = self._split.orientation() == Qt.Orientation.Vertical
        # Le seuil ne se déclenche que si les deux tableaux ne peuvent vraiment plus
        # tenir côte à côte ; à 150 %, la barre horizontale de chaque tableau est
        # préférable à un empilement qui masquerait le second tableau.
        wanted = self._content_widget.width() < scaled(300)
        if wanted == stacked:
            return
        self._split.setOrientation(Qt.Orientation.Vertical if wanted else Qt.Orientation.Horizontal)
        self._split.setSizes([1000, 1000])

    def eventFilter(self, watched, event) -> bool:  # noqa: N802 - API Qt
        if watched is self._nav and event.type() == QEvent.Type.Resize:
            self._arrange_nav()
        return super().eventFilter(watched, event)

    def _arrange_nav(self, *, force: bool = False) -> None:
        """Garde le sélecteur et ses actions sur une ou deux lignes selon la place."""
        if not hasattr(self, "_subtab_strip"):
            return
        spacing = 4
        required = (self._subtab_strip.width()
                    + self._recursive.sizeHint().width()
                    + self._clear_btn.sizeHint().width()
                    + 12 + spacing * 4 + 8)
        wide = self._nav.width() >= required
        if not force and wide == self._nav_wide:
            return
        self._nav_wide = wide
        for layout in (self._nav_top, self._nav_bottom_layout):
            while layout.count():
                layout.takeAt(0)
        self._nav_top.addWidget(self._subtab_strip)
        self._nav_top.addStretch(1)
        if wide:
            self._nav_top.addWidget(self._recursive)
            self._nav_top.addSpacing(12)
            self._nav_top.addWidget(self._clear_btn)
        else:
            self._nav_bottom_layout.addWidget(self._recursive)
            self._nav_bottom_layout.addSpacing(12)
            self._nav_bottom_layout.addWidget(self._clear_btn)
            self._nav_bottom_layout.addStretch(1)
        self._nav_bottom.setVisible(not wide)
        self._nav_top.invalidate()
        self._nav_bottom_layout.invalidate()

    # ── Plein écran ─────────────────────────────────────────────────────────
    def _toggle_focus_mode(self) -> None:
        """Bascule entre la fenêtre complète et les tableaux en plein écran."""
        self._set_focus_mode(not self._focus_mode)

    def _set_focus_mode(self, enabled: bool, *, restore_window: bool = True) -> None:
        """Donne tout l'écran aux fichiers et aux métadonnées.

        L'en-tête du module, la barre d'outils, le menu et la zone de dépôt se
        replient : le sélecteur, les deux tableaux, l'aperçu, les préréglages et
        la barre d'actions restent disponibles. Dans Azimut, seule la place de
        l'onglet revient au module ; la fenêtre hôte garde son état. F11 ou
        « Quitter le plein écran » sortent du mode, et Échap aussi.
        """
        enabled = bool(enabled)
        # Sans fichier, la zone de dépôt reste la seule chose utile à l'écran.
        if enabled and not self._files:
            return
        if enabled == self._focus_mode:
            self._sync_focus_controls()
            return

        self._focus_mode = enabled
        self._focus_switching = True
        try:
            if enabled:
                self._focus_target = self.window() if self._embedded else self
                self._focus_log_was_visible = not self.log_dock.isHidden()
                self.header.hide()
                self.toolbar.hide()
                self.menuBar().hide()
                self._drop.hide()
                if self._focus_log_was_visible:
                    self.log_dock.hide()
                self._apply_window_limits()
                if not self._embedded:
                    self._focus_prev_state = self.windowState()
                    self._focus_prev_geometry = self.geometry()
                    self._focus_prev_normal_geometry = self.normalGeometry()
                    self.showFullScreen()
                self._files_table.setFocus(Qt.FocusReason.OtherFocusReason)
            else:
                self.header.show()
                self._drop.show()
                if self._focus_log_was_visible:
                    self.log_dock.show()
                self._focus_log_was_visible = False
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
            self._sync_focus_controls()
        finally:
            self._focus_switching = False
        self._arrange_split()

    def _sync_focus_controls(self) -> None:
        """Le bouton nomme exactement ce que fera le prochain clic."""
        self.btn_focus.setText(self.tr("Quitter le plein écran") if self._focus_mode
                               else self.tr("Plein écran"))
        self.btn_focus.setAccessibleName(self.btn_focus.text())

    def _help_shortcuts(self) -> list[tuple[str, str]]:
        """Ajoute F11 à l'aide commune de l'ossature."""
        entries = super()._help_shortcuts()
        entries.append((self._shortcut_text("F11"), self.tr("Plein écran")))
        return entries

    def _focus_minimum_size(self) -> tuple[int, int]:
        """Minimum du plein écran : les deux tableaux et l'aperçu restent utiles."""
        return scaled(760), scaled(420)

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
        """Échap quitte le plein écran."""
        if event.key() == Qt.Key.Key_Escape and self._focus_mode:
            self._set_focus_mode(False)
            event.accept()
            return
        super().keyPressEvent(event)

    def changeEvent(self, event) -> None:  # noqa: N802 - API Qt
        """Une sortie de plein écran venue de l'extérieur replie le mode aussi."""
        super().changeEvent(event)
        if (event.type() == QEvent.Type.WindowStateChange and self._focus_mode
                and not self._focus_switching and not self._embedded):
            # L'état change avant la fin de showFullScreen : laisser la boucle se stabiliser.
            QTimer.singleShot(0, self._check_focus_fullscreen)

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - API Qt
        """Fermer l'onglet pendant le mode rend d'abord la fenêtre hôte à son état."""
        if self._focus_mode:
            self._set_focus_mode(False)
        super().closeEvent(event)

    def _show_subtab(self, index: int) -> None:
        """Affiche une des deux pages et synchronise le sélecteur."""
        if not 0 <= index < self.subtabs.count():
            return
        self.subtabs.setCurrentIndex(index)
        self._subtab_strip.setCurrentIndex(index)

    def _init_binary(self) -> None:
        self.show_binary_status(("exiftool",))
        self._ensure_exiftool(quiet=False)

    def _ensure_exiftool(self, quiet: bool = True) -> Path | None:
        try:
            self._exiftool = binaries.require("exiftool")
        except BinaryNotFoundError as exc:
            self._exiftool = None
            if not quiet:
                self.log_panel.append_log("ERR", str(exc))
                self.log_panel.append_log(
                    "ERR", "ExifTool est introuvable : la lecture et « Appliquer les modifications » "
                           "sont désactivés. Indiquez son chemin dans les Préférences.")
        self._refresh_run_state()
        self._refresh_preset_actions()
        return self._exiftool

    # ── Ouverture des fichiers ───────────────────────────────────────────
    def open_paths(self, paths: list[str]) -> None:
        if not paths:
            return
        if self.is_busy():
            self.log_panel.append_log("WARN", "Un traitement est en cours : réessayez dans un instant.")
            return
        exiftool = self._ensure_exiftool()
        if exiftool is None:
            QMessageBox.warning(self, self.tr("ExifTool introuvable"),
                                self.tr("ExifTool est nécessaire pour lire les métadonnées. "
                                "Installez-le ou indiquez son chemin dans les Préférences."))
            return
        worker = ReadWorker(exiftool, [Path(p) for p in paths], self._recursive.isChecked())
        # L'import a déjà sa barre dans la zone de dépôt : pas de second indicateur
        # dans la barre d'actions pendant la lecture des métadonnées.
        self.run_worker(worker, on_completed=self._on_files_read, lock_widgets=self._lockables,
                        import_progress=self._drop.import_progress, show_progress=False)

    def on_open(self) -> None:
        start = str(Preferences.instance().get("last_dir", "") or "")
        files = choose_files(self, self.tr("Importer des fichiers"), start)
        if files:
            Preferences.instance().set("last_dir", str(Path(files[0]).parent))
            self.open_paths(files)

    def on_open_folder(self) -> None:
        start = str(Preferences.instance().get("last_dir", "") or "")
        folder = choose_directory(self, self.tr("Importer un dossier"), start)
        if folder:
            Preferences.instance().set("last_dir", folder)
            self.open_paths([folder])

    def _on_clear_files(self) -> None:
        """« Vider la liste » : demande confirmation avant d'oublier les fichiers chargés."""
        if self.is_busy() or not self._files:
            return
        if self._pending:
            ok = plain_message(
                self, QMessageBox.Icon.Question, self.tr("Vider la liste"),
                self.tr("Voulez-vous vraiment vider la liste ?\n\nLes fichiers ne seront pas modifiés. "
                        "{count} modification(s) en attente seront également abandonnées.").format(
                            count=len(self._pending)),
                _Yes | _No, _No) in (_Yes, int(_Yes))
        else:
            ok = self.confirm_clear_list()
        if ok:
            self._clear_files()

    @property
    def _pending_targets(self) -> tuple[Path, ...]:
        return self._pending_target_values

    @_pending_targets.setter
    def _pending_targets(self, value: tuple[Path, ...]) -> None:
        self._pending_target_values = value
        self._pending_keys = frozenset(eng.path_key(p) for p in value)

    def _clear_files(self) -> None:
        if self.is_busy():
            return
        self._files, self._index, self._current_index = [], {}, None
        self._files_table.data_model.clear()
        self._pending = []
        self._pending_targets = ()
        self._show_preview(None)
        self._sel_label.setText(self.tr("Aucun fichier."))
        self._refresh_pending()
        self._refresh_files_actions()
        self._refresh_meta_actions()

    def _file_row(self, ft: eng.FileTags) -> dict:
        refus = eng.write_refusal(ft.path)
        if refus and eng.can_edit_matroska_dates(ft.path):
            refus = None
        row = {"name": ft.path.name, "type": ft.path.suffix.upper().lstrip(".") or "—",
               "size": format_size(ft.size), "_sort_size": ft.size,
               "tags": str(len(ft.entries)), "_sort_tags": len(ft.entries),
               "state": ft.error or (self.tr("Non modifiable ici") if refus else "")}
        row["_tag"] = "err" if ft.error else ("neutre" if refus else None)
        return row

    def _on_files_read(self, results: object) -> None:
        added = 0
        for ft in results or []:
            k = eng.path_key(ft.path)
            if k in self._index:
                i = self._index[k]
                self._files[i] = ft
                self._files_table.data_model.update_row(i, **self._file_row(ft))
            else:
                self._index[k] = len(self._files)
                self._files.append(ft)
                self._files_table.data_model.append_row(self._file_row(ft))
                added += 1
        if added:
            self.log_panel.append_log("INFO", f"{added} fichier(s) ajouté(s) à la liste.")
        self._refresh_files_actions()
        if self._current_index is None and self._files:
            self._files_table.selectRow(0)
        elif self._current_index is not None:
            self._render_meta()

    # ── Sélection et métadonnées ─────────────────────────────────────────
    def _on_files_selected(self, rows: list) -> None:
        rows = [r for r in rows if 0 <= r < len(self._files)]
        if not rows:
            self._sel_label.setText(self.tr("{count} fichier(s) dans la liste, aucun sélectionné.").format(
                count=len(self._files)))
            self._current_index = None
            self._show_preview(None)
            self._render_meta()
            self._refresh_files_actions()
            self._refresh_meta_actions()
            return
        n = len(rows)
        self._sel_label.setText(self.tr("{count} fichier(s) sélectionné(s)").format(count=n)
                                + (self.tr(" : édition par lot.") if n > 1 else "."))
        if rows[0] != self._current_index:
            self._current_index = rows[0]
            path = self._files[rows[0]].path
            self._show_preview(path)
            self._render_meta()
        self._refresh_files_actions()
        self._refresh_meta_actions()

    def _show_preview(self, path: Path | None) -> None:
        """Audio et vidéo → lecteur intégré ; image ou autre → vignette ; rien → case vide."""
        if not hasattr(self, "_media"):                # appelé avant la construction du panneau
            return
        self._media.set_path(path)

    def _render_meta(self) -> None:
        if self._current_index is None or self._current_index >= len(self._files):
            self._current_entries = []
            self._meta.data_model.set_rows([])
            self._meta_title.clear()
            self._meta_title.hide()
            self._refresh_meta_actions()
            return
        ft = self._files[self._current_index]
        entries = sorted(ft.entries, key=lambda e: (e.group.lower(), e.name.lower()))
        self._current_entries = entries
        show_pending = (not self._pending_targets
                        or eng.path_key(ft.path) in self._pending_keys)
        pending_tags = (list(dict.fromkeys(ch.tag for ch in self._pending))
                        if show_pending else [])
        rows = []
        for e in entries:
            pending = any(eng.entry_matches(e, tag) for tag in pending_tags)
            row = {"group": e.group, "name": e.name, "value": e.value,
                   "state": self.tr("En attente") if pending else ("" if e.writable else self.tr("Lecture seule"))}
            if pending:
                row["_tag"] = "warn"
            elif not e.writable:
                row["_tag"] = "neutre"
                row["_fg"] = "muted"              # métadonnée non modifiable : moins importante à l'œil
            rows.append(row)
        self._meta.data_model.set_rows(rows)
        self._meta_title.setText(self.tr("{name} — {count} tag(s)").format(name=ft.path.name, count=len(entries)))
        self._meta_title.show()
        self._refresh_meta_actions()

    def _refresh_files_actions(self) -> None:
        set_action_available(self._clear_btn, bool(self._files) and not self.is_busy())
        self.btn_focus.setEnabled(bool(self._files))
        if self._focus_mode and not self._files:
            self._set_focus_mode(False)
        self._refresh_preset_actions()
        self._refresh_run_state()

    def _selected_files(self) -> list[eng.FileTags]:
        """Fichiers sélectionnés dans la liste, dans l'ordre du tableau."""
        return [self._files[row] for row in self._files_table.selected_rows()
                if 0 <= row < len(self._files)]

    def _preset_targets(self, changes: list[eng.TagChange] | None = None) -> list[eng.FileTags]:
        """Fichiers sélectionnés que l'on peut réellement modifier pour ces changements."""
        selected = self._selected_files()
        if changes is None:
            return [ft for ft in selected
                    if not ft.error and (eng.write_refusal(ft.path) is None
                                         or eng.can_edit_matroska_dates(ft.path))]
        return [ft for ft in selected
                if not ft.error and eng.write_changes_refusal(ft.path, changes) is None]

    def _selection_matches_pending(self, targets: list[eng.FileTags] | None = None, *,
                                   cached_pending_keys: bool = False) -> bool:
        """Vrai si la sélection courante correspond aux fichiers ciblés par les changements en attente.

        Les gardes d'action recalculent les clés en direct ; seul l'état des boutons utilise
        le cache ``_pending_keys``.
        """
        if not self._pending or not self._pending_targets:
            return True
        if targets is None:
            targets = self._preset_targets()
        if not targets or len(targets) != len(self._pending_targets):
            return False
        expected = (self._pending_keys if cached_pending_keys
                    else {eng.path_key(path) for path in self._pending_targets})
        return {eng.path_key(ft.path) for ft in targets} == expected

    def _refuse_pending_mismatch(self) -> bool:
        if not self._pending or self._selection_matches_pending():
            return False
        msg = self.tr(
            "Des modifications sont en attente pour {count} fichier(s) cible(s). "
            "Appliquez-les ou retirez-les avant de modifier une autre sélection.").format(
                count=len(self._pending_targets))
        plain_message(self, QMessageBox.Icon.Warning, self.tr("Modifications en attente"), msg)
        self.log_panel.append_log("WARN", msg)
        return True

    def _refresh_preset_actions(self) -> None:
        """Active chaque préréglage seulement s'il a une cible et un effet possible."""
        if not self._preset_btns:
            return
        idle = self._exiftool is not None and not self.is_busy()
        targets = self._preset_targets() if idle else []
        if targets and not self._selection_matches_pending(targets, cached_pending_keys=True):
            targets = []
        normal = [ft for ft in targets if not eng.can_edit_matroska_dates(ft.path)]
        can_delete_gps = any(eng.has_gps_data(ft.entries) for ft in normal)
        can_delete_metadata = any(eng.has_editable_metadata(ft.entries) for ft in normal)
        for button, available in zip(
                self._preset_btns,
                (can_delete_gps, can_delete_metadata, bool(targets), bool(normal)), strict=False):
            set_action_available(button, available)

    def _on_busy_changed(self, busy: bool) -> None:
        """Réapplique les conditions après le verrouillage/déverrouillage d'un traitement."""
        if busy:
            self._refresh_preset_actions()
        else:
            QTimer.singleShot(0, self._refresh_preset_actions)
        self._refresh_run_state()

    def _refresh_meta_actions(self) -> None:
        """« Modifier » et « Supprimer le tag » exigent une métadonnée sélectionnée."""
        enabled = (bool(self._meta.selected_rows()) and not self.is_busy()
                   and self._selection_matches_pending(cached_pending_keys=True))
        set_action_available(self._edit_btn, enabled)
        set_action_available(self._del_btn, enabled, active="danger")

    def _refresh_pending_actions(self) -> None:
        busy = self.is_busy()
        set_action_available(self._pend_remove,
                             bool(self._pending_table.selected_rows()) and not busy)
        set_action_available(self._pend_clear, bool(self._pending) and not busy)

    def _refresh_run_state(self) -> None:
        """« Appliquer les modifications » exige ExifTool, une cible et des changements valides."""
        if not hasattr(self, "_files_table"):
            return
        ready = (getattr(self, "_exiftool", None) is not None and bool(self._pending)
                 and not eng.validate_changes(self._pending))
        if not ready:
            self.set_run_enabled(False)
            return

        def writable(path: Path) -> bool:
            if self._pending_targets:
                index = self._index.get(eng.path_key(path))
                if index is not None and self._files[index].error:
                    return False
            return eng.write_changes_refusal(path, self._pending) is None

        paths = self._pending_targets or (
            self._files[row].path for row in self._files_table.selected_rows()
            if 0 <= row < len(self._files))
        self.set_run_enabled(any(map(writable, paths)))

    def _current_refusal(self, changes: list[eng.TagChange] | None = None) -> str | None:
        if self._current_index is None:
            return self.tr("Aucun fichier sélectionné.")
        path = self._files[self._current_index].path
        if changes is None:
            return eng.write_refusal(path)
        return eng.write_changes_refusal(path, changes)

    # ── Édition d'un tag ─────────────────────────────────────────────────
    def _edit_selected(self) -> None:
        rows = self._meta.selected_rows()
        if rows:
            self._edit_tag(rows[0])

    def _filter_room(self) -> int | None:
        """Largeur intérieure de la carte des métadonnées pour le filtre déplié."""
        parent = self._filter.parentWidget()
        if parent is None or parent.width() <= 0:
            return None
        layout = parent.layout()
        if layout is None:
            return None
        margins = layout.contentsMargins()
        return parent.width() - margins.left() - margins.right()

    def _edit_tag(self, index: int) -> None:
        if self.is_busy() or not (0 <= index < len(self._current_entries)):
            return
        entry = self._current_entries[index]
        reason = (eng.entry_refusal(entry)
                  or self._current_refusal([eng.TagChange("set", entry.full_name, "")]))
        if reason:
            plain_message(self, QMessageBox.Icon.Warning, self.tr("Modification refusée"), reason)
            self.log_panel.append_log("WARN", f"{entry.full_name} : {reason}")
            return
        if self._refuse_pending_mismatch():
            return
        # Saisie multiligne : une valeur scalaire conserve ses retours à la ligne et ses espaces ;
        # un tag « liste » affiche un élément par ligne, afin que les virgules d'un élément
        # restent dans sa valeur au lieu de la découper.
        initial = "\n".join(entry.items) if entry.items else entry.value
        label = f"{entry.full_name} :"
        if entry.items:
            label += "\n" + self.tr("Un élément par ligne (les virgules sont conservées).")
        text, ok = QInputDialog.getMultiLineText(self, self.tr("Modifier la valeur"), label, initial)
        if not ok:
            return
        # Le champ multiligne normalise les fins de ligne : ne pas créer de modification
        # pour un texte inchangé qui ne différait que par « \r\n ».
        if entry.items:
            if _same_text(text, initial):
                return
            parts = [line.strip() for line in text.splitlines() if line.strip()]
            if not parts:
                self._add_pending([eng.TagChange("delete", entry.full_name)])
            else:
                self._add_pending([eng.TagChange("set", entry.full_name, p) for p in parts])
            return
        if _same_text(text, entry.value):
            return
        if text.strip() == "":
            self._add_pending([eng.TagChange("delete", entry.full_name)])
        else:
            self._add_pending([eng.TagChange("set", entry.full_name, text)])

    def _delete_selected_tags(self) -> None:
        if self.is_busy():
            return
        changes, refused = [], 0
        for i in self._meta.selected_rows():
            if not (0 <= i < len(self._current_entries)):
                continue
            e = self._current_entries[i]
            if eng.entry_refusal(e):
                refused += 1
            else:
                changes.append(eng.TagChange("delete", e.full_name))
        if changes:
            reason = self._current_refusal(changes)
            if reason:
                plain_message(self, QMessageBox.Icon.Warning, self.tr("Suppression refusée"), reason)
                return
        if self._refuse_pending_mismatch():
            return
        if refused:
            plain_message(
                self, QMessageBox.Icon.Warning, self.tr("Suppression refusée"),
                self.tr("{count} tag(s) en lecture seule ou binaires n'ont pas été retenus : "
                        "seuls les tags EXIF, IPTC et XMP sont modifiables.").format(count=refused))
        if changes:
            self._add_pending(changes)

    # ── Modifications en attente ─────────────────────────────────────────
    def _add_pending(self, changes: list[eng.TagChange]) -> None:
        changes = list(changes)
        if not changes:
            return
        if self._refuse_pending_mismatch():
            return
        targets = tuple(ft.path for ft in self._preset_targets(changes))
        if not targets:
            msg = self.tr("Aucun fichier modifiable sélectionné pour ces modifications.")
            plain_message(self, QMessageBox.Icon.Warning, self.tr("Aucun fichier cible"), msg)
            self.log_panel.append_log("WARN", msg)
            return
        if not self._pending:
            self._pending_targets = targets
        self._pending = eng.merge_pending(self._pending, changes)
        self._refresh_pending()

    def _refresh_pending(self) -> None:
        if not self._pending:
            self._pending_targets = ()
        rows = [{"op": _translate_op(OP_LABELS.get(c.op, c.op)), "tag": c.tag,
                 "value": (c.value[:200] if c.op == "set" else "—")} for c in self._pending]
        self._pending_table.data_model.set_rows(rows)
        if self._pending_targets:
            names = [p.name for p in self._pending_targets]
            if len(names) > 8:
                extra = len(names) - 8
                names = [*names[:8], self.tr("… et {count} autre(s)").format(count=extra)]
            self._pending_targets_label.setText(
                self.tr("Fichiers cibles ({count}) : {names}").format(
                    count=len(self._pending_targets), names=", ".join(names)))
            self._pending_targets_label.show()
        else:
            self._pending_targets_label.clear()
            self._pending_targets_label.hide()
        self._subtab_strip.setItemText(
            1, self.tr("Modifications en attente ({count})").format(count=len(rows))
            if rows else self.tr("Modifications en attente"))
        self._arrange_nav()
        self._refresh_pending_actions()
        self._refresh_run_state()
        self._refresh_preset_actions()
        self._refresh_meta_actions()
        self._render_meta()

    def _remove_pending(self) -> None:
        drop = set(self._pending_table.selected_rows())
        if drop:
            self._pending = [c for i, c in enumerate(self._pending) if i not in drop]
            self._refresh_pending()

    def _clear_pending(self) -> None:
        self._pending = []
        self._pending_targets = ()
        self._refresh_pending()

    # ── Préréglages ──────────────────────────────────────────────────────
    def _preset_delete_gps(self) -> None:
        if self._refuse_pending_mismatch():
            return
        self._add_pending(eng.preset_delete_gps())

    def _preset_delete_all(self) -> None:
        if self._refuse_pending_mismatch():
            return
        rep = plain_message(
            self, QMessageBox.Icon.Question, self.tr("Supprimer toutes les métadonnées"),
            self.tr("Cette modification supprimera TOUTES les métadonnées modifiables (EXIF, IPTC, XMP) des fichiers "
            "sélectionnés au moment de « Appliquer les modifications ».\n\nElle reste annulable avec "
            "« Annuler la dernière application » (hors valeurs binaires).\n\n"
            "Ajouter cette modification en attente ?"),
            _Yes | _No, _No)
        if rep in (_Yes, int(_Yes)):
            self._add_pending(eng.preset_delete_all())

    def _preset_set_date(self) -> None:
        if self._refuse_pending_mismatch():
            return
        text, ok = QInputDialog.getText(self, self.tr("Définir la date de prise de vue"), self.tr("Date (AAAA-MM-JJ HH:MM:SS) :"),
                                        QLineEdit.EchoMode.Normal, datetime.now().strftime(eng.INPUT_DATE_FORMAT))
        if not ok:
            return
        try:
            self._add_pending(eng.preset_set_date(text))
        except ValueError as exc:
            plain_message(self, QMessageBox.Icon.Warning, self.tr("Date invalide"), str(exc))

    def _preset_set_gps(self) -> None:
        if self._refuse_pending_mismatch():
            return
        dlg = _GpsDialog(self)
        try:
            accepted = dlg.exec() == QDialog.DialogCode.Accepted
            values = dlg.values if accepted else ()
        finally:
            dlg.deleteLater()
        if accepted and values:
            self._add_pending(eng.preset_set_gps(*values))

    # ── Application ──────────────────────────────────────────────────────
    def _targets_for_pending(self) -> tuple[list[Path], list[Path]]:
        """(cibles modifiables, cibles ignorées) pour les changements en attente."""
        if self._pending_targets:
            targets: list[Path] = []
            ignored: list[Path] = []
            for path in self._pending_targets:
                index = self._index.get(eng.path_key(path))
                ft = self._files[index] if index is not None else None
                if (ft is not None and ft.error) or eng.write_changes_refusal(path, self._pending) is not None:
                    ignored.append(path)
                else:
                    targets.append(path)
            return targets, ignored
        # État direct sans cibles associées (compatibilité avec les manipulations internes) :
        # on reprend la sélection courante et on la fige comme cible.
        selected = [self._files[row] for row in self._files_table.selected_rows()
                    if 0 <= row < len(self._files)]
        targets = [ft.path for ft in selected
                   if not ft.error and eng.write_changes_refusal(ft.path, self._pending) is None]
        ignored = [ft.path for ft in selected
                   if ft.error or eng.write_changes_refusal(ft.path, self._pending) is not None]
        return targets, ignored

    def on_run(self) -> None:
        if self.is_busy():
            return
        exiftool = self._ensure_exiftool()
        if exiftool is None:
            QMessageBox.warning(self, self.tr("ExifTool introuvable"), self.tr("Impossible d'appliquer sans ExifTool."))
            return
        if not self._pending:
            QMessageBox.information(self, self.tr("Rien à appliquer"), self.tr("Aucune modification en attente."))
            return
        problems = eng.validate_changes(self._pending)
        if problems:
            plain_message(self, QMessageBox.Icon.Warning, self.tr("Modifications refusées"),
                          "\n".join(problems))
            return
        targets, ignored = self._targets_for_pending()
        if not self._pending_targets and targets:
            self._pending_targets = tuple(targets)
        if not targets:
            detail = eng.write_changes_refusal(ignored[0], self._pending) if ignored else ""
            if not detail and ignored:
                index = self._index.get(eng.path_key(ignored[0]))
                ft = self._files[index] if index is not None else None
                detail = (ft.error if ft is not None else "") or self.tr(
                    "Aucun fichier modifiable sélectionné pour ces modifications.")
            if not detail:
                detail = self.tr("Sélectionnez au moins un fichier modifiable dans la liste.")
            plain_message(self, QMessageBox.Icon.Warning, self.tr("Aucun fichier"), detail)
            return
        names = [p.name for p in targets]
        if len(names) > 10:
            extra = len(names) - 10
            names = [*names[:10], self.tr("… et {count} autre(s)").format(count=extra)]
        msg = self.tr("{changes} modification(s) vont être écrites dans {files} fichier(s) :\n{names}").format(
            changes=len(self._pending), files=len(targets), names="\n".join(f"• {name}" for name in names))
        if any(c.op == "delete" and c.tag.lower() == "all" for c in self._pending):
            msg += "\n\n" + self.tr("Attention : TOUTES les métadonnées modifiables seront supprimées.")
        if ignored:
            msg += "\n\n" + self.tr("{count} fichier(s) non modifiable(s) seront ignorés.").format(count=len(ignored))
        msg += "\n\n" + self.tr("L'état précédent est enregistré pour permettre l'annulation.")
        if self._backup.isChecked():
            msg += "\n" + self.tr("Une copie « _original » de chaque fichier sera conservée.")
        msg += "\n\n" + self.tr("Continuer ?")
        if plain_message(self, QMessageBox.Icon.Question, self.tr("Confirmer l'application"),
                         msg, _Yes | _No, _No) not in (_Yes, int(_Yes)):
            return
        worker = WriteWorker(exiftool, targets, list(self._pending), self._align.isChecked(),
                             backup=self._backup.isChecked())
        min_ms = 0 if ThemeManager.instance().reduce_motion() else self.APPLY_MIN_PROGRESS_MS
        self.run_worker(worker, on_completed=self._on_write_done,
                        on_failed=lambda _msg: self._on_write_done(worker.result),
                        on_cancelled=lambda: self._on_write_done(worker.result),
                        lock_widgets=self._lockables, history_action="Modification des métadonnées",
                        min_progress_ms=min_ms)

    def _on_write_done(self, result: object) -> None:
        res = result if isinstance(result, dict) else {}
        written = [Path(p) for p in (res.get("written") or [])]
        written_keys = {eng.path_key(p) for p in written}
        remaining: list[Path] = []
        if self._pending:
            attempted = [Path(p) for p in (res.get("targets") or [])]
            targets = ([Path(p) for p in self._pending_targets]
                       if self._pending_targets
                       else attempted)
            if attempted:
                # Les fichiers écartés avant l'écriture (devenus illisibles ou non modifiables)
                # ne doivent pas rester ciblés : ils ont été annoncés comme ignorés.
                attempted_keys = {eng.path_key(p) for p in attempted}
                targets = [p for p in targets if eng.path_key(p) in attempted_keys]
            remaining = [p for p in targets if eng.path_key(p) not in written_keys]
            if remaining:
                self._pending_targets = tuple(remaining)
                if written:
                    self.log_panel.append_log(
                        "WARN", self.tr("Lot partiel : {done} / {total} fichier(s) modifié(s). "
                                       "Les modifications en attente restent liées aux {left} fichier(s) "
                                       "restant(s).").format(done=len(written), total=len(targets),
                                                             left=len(remaining)))
                self._refresh_pending()
            elif targets:
                self._pending = []
                self._pending_targets = ()
                self._refresh_pending()
        # En cas d'échec ou d'annulation, relire aussi les cibles restantes : l'une d'elles a pu
        # être altérée pendant une écriture interrompue ou être devenue illisible.
        reload_paths = list(written)
        for path in remaining:
            if eng.path_key(path) not in written_keys:
                reload_paths.append(path)
        if reload_paths:
            self._reload(reload_paths)
        QTimer.singleShot(0, self._refresh_undo_button)

    def _reload(self, paths: list[Path]) -> None:
        exiftool = self._ensure_exiftool()
        if exiftool is None or not paths:
            return
        # Le worker précédent est terminé : on relit les fichiers touchés.
        QTimer.singleShot(0, lambda: self.run_worker(
            ReadWorker(exiftool, paths, False), on_completed=self._on_files_read, lock_widgets=self._lockables))

    # ── Annulation ───────────────────────────────────────────────────────
    def _refresh_undo_button(self) -> None:
        keys = eng.list_undo_keys(get_storage(), eng.UNDO_COLLECTION)
        self._undo_btn.setEnabled(bool(keys))

    def _undo_last(self) -> None:
        if self.is_busy():
            return
        exiftool = self._ensure_exiftool()
        if exiftool is None:
            QMessageBox.warning(self, self.tr("ExifTool introuvable"), self.tr("Impossible d'annuler sans ExifTool."))
            return
        storage = get_storage()
        found = eng.next_undo_batch(storage, eng.UNDO_COLLECTION)
        if found is None:
            QMessageBox.information(self, self.tr("Rien à annuler"), self.tr("Aucune application à annuler."))
            self._refresh_undo_button()
            return
        key, rec = found
        n = len(rec.get("files", []))
        quand = str(rec.get("timestamp", "")).replace("T", " ")
        if plain_message(
                self, QMessageBox.Icon.Question, self.tr("Annuler la dernière application"),
                self.tr("Rétablir l'état d'avant l'application du {date} sur {count} fichier(s) ?")
                .format(date=quand, count=n), _Yes | _No, _No) not in (_Yes, int(_Yes)):
            return
        worker = UndoWorker(exiftool, key)
        self._undo_key = key
        self.run_worker(worker, on_completed=self._on_undo_done,
                        on_failed=lambda _msg: self._on_undo_done(worker.result),
                        on_cancelled=lambda: self._on_undo_done(worker.result),
                        lock_widgets=self._lockables, history_action="Annulation des métadonnées")

    def _on_undo_done(self, result: object) -> None:
        res = result if isinstance(result, dict) else {}
        restored = res.get("restored") or []
        if restored:
            self._reload(restored)
        failed = res.get("failed")
        remaining = res.get("remaining")
        key = getattr(self, "_undo_key", None)
        self._undo_key = None
        if isinstance(failed, int) and failed > 0:
            self.log_panel.append_log("WARN", self.tr("{count} fichier(s) non restauré(s) : voir le journal.").format(
                count=failed))
            if (key and isinstance(remaining, int) and remaining > 0
                    and plain_message(
                        self, QMessageBox.Icon.Question, self.tr("Annuler la dernière application"),
                        self.tr("La sauvegarde d'annulation de ce lot est conservée pour réessayer plus tard. "
                                "Voulez-vous l'abandonner pour permettre d'annuler les applications précédentes ? "
                                "Les fichiers non restaurés ne seront pas remis dans leur état antérieur."),
                        _Yes | _No, _No) in (_Yes, int(_Yes))):
                try:
                    eng.abandon_undo_batch(get_storage(), key)
                except Exception as exc:
                    self.log_panel.append_log("ERR", self.tr("Abandon de la sauvegarde impossible : {error}").format(
                        error=exc))
                else:
                    self.log_panel.append_log("WARN", self.tr("Sauvegarde d'annulation abandonnée."))
        QTimer.singleShot(0, self._refresh_undo_button)
