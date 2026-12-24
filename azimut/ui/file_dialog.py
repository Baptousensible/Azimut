"""Sélecteurs de fichiers et de dossiers alignés sur le thème Azimut."""
from __future__ import annotations

from contextlib import suppress

from PySide6.QtCore import QCoreApplication, QEvent, QSize, QTimer
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QListView,
    QSplitter,
    QStackedWidget,
    QToolButton,
    QTreeView,
    QWidget,
)

from azimut.ui import icons

# Les icônes standard de QFileDialog ne suivent pas la palette claire/sombre :
# le retour et l'avance désactivés, notamment, deviennent presque invisibles en
# thème clair. On remplace les pictogrammes de la barre d'outils par ceux de la
# bibliothèque Papicons, qui reçoivent une couleur lisible dans chaque thème.
_BUTTON_ICONS: dict[str, str] = {
    "backButton": "arrow-left",
    "forwardButton": "arrow-right",
    "toParentButton": "arrow-up",
    "newFolderButton": "folder",
    "listModeButton": "list",
    "detailModeButton": "grid",
}

_ICON_SIZE = 16

# Largeurs adaptatives : parts de la zone visible et plafonds en hauteurs de ligne. Les
# fractions s'adaptent à la taille de la fenêtre et de l'écran ; les hauteurs de ligne
# suivent la police système, le zoom, le DPI et la définition de l'écran.
_NAME_MAX_SHARE = 0.62
_NAME_MAX_LINES = 30
_OTHER_MAX_SHARE = 0.25
_OTHER_MAX_LINES = 16
_SIDEBAR_MAX_SHARE = 0.32
_SIDEBAR_MAX_LINES = 18


def _column_widths(ideals: tuple[int, ...] | list[int], minimums: tuple[int, ...] | list[int],
                   view_width: int, line_height: int) -> list[int]:
    """Largeurs des colonnes : ajustées au contenu, plafonnées, sans déborder si possible.

    La colonne 0 (nom) reçoit la plus grande part ; les autres colonnes gardent au moins la
    largeur de leur en-tête. Chaque colonne est plafonnée, même dans une très grande
    fenêtre ; l'espace restant à droite demeure vide. Si la zone est trop étroite, les
    colonnes se resserrent jusqu'à leurs en-têtes avant de laisser apparaître une barre de
    défilement horizontale.
    """
    count = len(ideals)
    if count == 0 or view_width <= 0:
        return []
    pixels = max(1, int(view_width))
    line = max(1, int(line_height))
    name_cap = max(1, min(round(pixels * _NAME_MAX_SHARE), line * _NAME_MAX_LINES))
    other_cap = max(1, min(round(pixels * _OTHER_MAX_SHARE), line * _OTHER_MAX_LINES))
    floors = [max(0, int(minimums[i])) if i < len(minimums) else 0 for i in range(count)]
    widths: list[int] = []
    for index, ideal in enumerate(ideals):
        cap = name_cap if index == 0 else other_cap
        widths.append(max(floors[index], min(int(ideal), cap)))
    excess = sum(widths) - pixels
    if excess > 0:
        for index in range(count - 1, 0, -1):
            cut = min(widths[index] - floors[index], excess)
            if cut > 0:
                widths[index] -= cut
                excess -= cut
            if excess <= 0:
                break
    if excess > 0:
        cut = min(widths[0] - floors[0], excess)
        widths[0] -= cut
    return widths


def _themed_icon(name: str):
    return icons.icon(name, "text", _ICON_SIZE, disabled_color="muted")


class FileDialog(QFileDialog):
    """Sélecteur Qt non natif dont les libellés suivent les catalogues Azimut.

    Les méthodes statiques de ``QFileDialog`` utilisent un dialogue natif dont les
    libellés ne peuvent pas être traduits par l'application. Ce dialogue est donc
    non natif et reçoit explicitement tous ses libellés, y compris ceux que Qt
    affiche en anglais par défaut.
    """

    def __init__(self, parent: QWidget | None = None, caption: str = "", directory: str = "",
                 *, file_mode: QFileDialog.FileMode = QFileDialog.FileMode.ExistingFile,
                 accept_mode: QFileDialog.AcceptMode = QFileDialog.AcceptMode.AcceptOpen,
                 file_filter: str = "") -> None:
        super().__init__(parent, caption, directory)
        self._tracked = False
        self._columns_dirty = True
        self._column_ideals: tuple[int, ...] = ()
        self._column_minimums: tuple[int, ...] = ()
        self._sidebar_user_resized = False
        self._applying_layout = False
        self._fit_timer = QTimer(self)
        self._fit_timer.setSingleShot(True)
        self._fit_timer.timeout.connect(self._fit_views)
        self.setOption(QFileDialog.Option.DontUseNativeDialog, True)
        self.setOption(QFileDialog.Option.ShowDirsOnly,
                       file_mode == QFileDialog.FileMode.Directory)
        self.setFileMode(file_mode)
        self.setAcceptMode(accept_mode)
        self._apply_labels()
        if file_mode != QFileDialog.FileMode.Directory:
            self.setNameFilter(file_filter or _default_filter())

    def _apply_labels(self) -> None:
        """Traduit les libellés internes et le filtre du mode dossier."""
        self.setLabelText(QFileDialog.DialogLabel.LookIn, self.tr("Emplacement :"))
        self.setLabelText(QFileDialog.DialogLabel.FileType, self.tr("Types de fichiers :"))
        if self.fileMode() == QFileDialog.FileMode.Directory:
            self.setLabelText(QFileDialog.DialogLabel.FileName, self.tr("Dossier :"))
            self.setLabelText(QFileDialog.DialogLabel.Accept, self.tr("Choisir"))
            self.setNameFilter(self.tr("Dossiers"))
        else:
            self.setLabelText(QFileDialog.DialogLabel.FileName, self.tr("Nom du fichier :"))
            if self.acceptMode() == QFileDialog.AcceptMode.AcceptSave:
                self.setLabelText(QFileDialog.DialogLabel.Accept, self.tr("Enregistrer"))
            else:
                self.setLabelText(QFileDialog.DialogLabel.Accept, self.tr("Ouvrir"))
        self.setLabelText(QFileDialog.DialogLabel.Reject, self.tr("Annuler"))

    def showEvent(self, event) -> None:  # noqa: N802 - nom hérité de Qt
        super().showEvent(event)
        self._refresh_icons()
        self._ensure_tracking()
        self._columns_dirty = True
        self._schedule_fit()

    def resizeEvent(self, event) -> None:  # noqa: N802 - nom hérité de Qt
        super().resizeEvent(event)
        self._schedule_fit()

    def changeEvent(self, event) -> None:  # noqa: N802 - nom hérité de Qt
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self._columns_dirty = True
            self._schedule_fit()

    # ── Largeurs adaptatives ────────────────────────────────────────────────
    def _schedule_fit(self, delay_ms: int = 0) -> None:
        """Regroupe les demandes d'ajustement (signaux du modèle, redimensionnements…)."""
        timer = getattr(self, "_fit_timer", None)
        if timer is not None:
            timer.start(max(0, int(delay_ms)))

    def _on_contents_changed(self, *_args: object) -> None:
        self._columns_dirty = True
        self._schedule_fit(60)

    def _on_directory_loaded(self, *_args: object) -> None:
        self._columns_dirty = True
        self._schedule_fit()

    def _on_sidebar_changed(self, *_args: object) -> None:
        self._schedule_fit(60)

    def _on_splitter_moved(self, *_args: object) -> None:
        if not self._applying_layout:
            self._sidebar_user_resized = True
            self._schedule_fit()

    def _ensure_tracking(self) -> None:
        """Écoute le modèle et les vues internes de QFileDialog (une seule fois)."""
        if self._tracked:
            return
        self._tracked = True
        tree = self._tree_view()
        if tree is not None and tree.model() is not None:
            model = tree.model()
            for name in ("rowsInserted", "rowsRemoved", "modelReset", "layoutChanged", "dataChanged"):
                signal = getattr(model, name, None)
                if signal is not None:
                    with suppress(TypeError, RuntimeError):
                        signal.connect(self._on_contents_changed)
            directory_loaded = getattr(model, "directoryLoaded", None)
            if directory_loaded is not None:
                directory_loaded.connect(self._on_directory_loaded)
            root_changed = getattr(model, "rootPathChanged", None)
            if root_changed is not None:
                root_changed.connect(self._on_contents_changed)
        sidebar = self.findChild(QListView, "sidebar")
        if sidebar is not None and sidebar.model() is not None:
            for name in ("rowsInserted", "rowsRemoved", "modelReset"):
                signal = getattr(sidebar.model(), name, None)
                if signal is not None:
                    with suppress(TypeError, RuntimeError):
                        signal.connect(self._on_sidebar_changed)
        stack = self.findChild(QStackedWidget, "stackedWidget")
        if stack is not None:
            stack.currentChanged.connect(self._fit_views)
        splitter = self.findChild(QSplitter, "splitter")
        if splitter is not None:
            splitter.splitterMoved.connect(self._on_splitter_moved)

    def _tree_view(self) -> QTreeView | None:
        return self.findChild(QTreeView, "treeView") or self.findChild(QTreeView)

    def _fit_views(self, *_args: object) -> None:
        """Ajuste les colonnes, la liste et la barre latérale à la taille courante."""
        if not self.isVisible():
            return
        # La barre latérale d'abord : l'ajuster change la largeur visible de l'arbre,
        # et les colonnes doivent être calculées sur cette largeur définitive.
        self._fit_sidebar()
        self._fit_columns()
        self._fit_list()

    def _measure_columns(self, tree: QTreeView) -> bool:
        """Calcule une fois les largeurs idéales des colonnes (contenu + en-têtes)."""
        header = tree.header()
        model = tree.model()
        if header is None or model is None:
            return False
        count = header.count()
        if count <= 0:
            return False
        cushion = max(4, round(tree.fontMetrics().height() * 0.3))
        ideals: list[int] = []
        minimums: list[int] = []
        for index in range(count):
            header_hint = max(0, int(header.sectionSizeHint(index)))
            content = max(0, int(tree.sizeHintForColumn(index)))
            ideals.append(max(header_hint, content + cushion))
            minimums.append(header_hint)
        self._column_ideals = tuple(ideals)
        self._column_minimums = tuple(minimums)
        self._columns_dirty = False
        return True

    def _fit_columns(self) -> None:
        tree = self._tree_view()
        if tree is None or not tree.isVisible():
            return
        header = tree.header()
        if header is None or header.count() <= 0:
            return
        if self._columns_dirty or len(self._column_ideals) != header.count():
            if not self._measure_columns(tree):
                return
        widths = _column_widths(self._column_ideals, self._column_minimums,
                                tree.viewport().width(), tree.fontMetrics().height())
        header.setStretchLastSection(False)
        self._applying_layout = True
        try:
            for index, width in enumerate(widths):
                if header.sectionSize(index) != width:
                    header.resizeSection(index, width)
        finally:
            self._applying_layout = False

    def _fit_list(self) -> None:
        """Une ligne de liste occupe toute la largeur visible ; un nom trop long est tronqué."""
        view = self.findChild(QListView, "listView")
        if view is None or not view.isVisible():
            return
        width = view.viewport().width()
        if width <= 0:
            return
        row_height = view.sizeHintForRow(0) if view.model() is not None else 0
        if row_height <= 0:
            row_height = max(20, round(view.fontMetrics().height() * 1.5))
        grid = QSize(width, row_height)
        if view.gridSize() != grid:
            self._applying_layout = True
            try:
                view.setGridSize(grid)
            finally:
                self._applying_layout = False

    def _fit_sidebar(self) -> None:
        """Ajuste la largeur de l'emplacement (barre latérale) aux noms des favoris."""
        if self._sidebar_user_resized:
            return
        sidebar = self.findChild(QListView, "sidebar")
        splitter = self.findChild(QSplitter, "splitter")
        if sidebar is None or splitter is None or splitter.count() != 2:
            return
        if not sidebar.isVisible() or not splitter.isVisible():
            return
        sizes = splitter.sizes()
        total = sum(sizes)
        if total <= 0:
            total = splitter.width()
        if total <= 0:
            return
        line_height = sidebar.fontMetrics().height()
        ideal = max(0, int(sidebar.sizeHintForColumn(0))) + max(4, round(line_height * 0.25))
        if ideal <= 0:
            return
        cap = max(1, min(round(total * _SIDEBAR_MAX_SHARE), line_height * _SIDEBAR_MAX_LINES))
        width = max(1, min(ideal, cap))
        if sizes and sizes[0] == width and sizes[1] == total - width:
            return
        self._applying_layout = True
        try:
            splitter.setSizes([width, max(1, total - width)])
        finally:
            self._applying_layout = False

    def _button_text(self, object_name: str) -> str:
        """Infobulle traduite d'un bouton de navigation, ou chaîne vide."""
        if object_name == "backButton":
            return self.tr("Retour")
        if object_name == "forwardButton":
            return self.tr("Avancer")
        if object_name == "toParentButton":
            return self.tr("Dossier parent")
        if object_name == "newFolderButton":
            return self.tr("Nouveau dossier")
        if object_name == "listModeButton":
            return self.tr("Vue en liste")
        if object_name == "detailModeButton":
            return self.tr("Vue détaillée")
        return ""

    def _refresh_icons(self) -> None:
        """Applique les icônes Papicons et les infobulles traduites aux boutons de Qt."""
        for button in self.findChildren(QToolButton):
            object_name = button.objectName()
            name = _BUTTON_ICONS.get(object_name)
            if not name:
                continue
            button.setIcon(_themed_icon(name))
            text = self._button_text(object_name)
            if text:
                button.setToolTip(text)
                button.setAccessibleName(text)


class FolderDialog(FileDialog):
    """Sélecteur de dossier Qt, rendu cohérent avec les deux thèmes d'Azimut."""

    def __init__(self, parent: QWidget | None = None, caption: str = "", directory: str = "") -> None:
        super().__init__(parent, caption, directory,
                         file_mode=QFileDialog.FileMode.Directory,
                         accept_mode=QFileDialog.AcceptMode.AcceptOpen)
        self.setOption(QFileDialog.Option.ShowDirsOnly, True)


def _default_filter() -> str:
    return QCoreApplication.translate("FileDialog", "Tous les fichiers (*)")


def media_filter(patterns: str) -> str:
    """Filtre des médias, avec le libellé « Tous les fichiers » traduit."""
    return QCoreApplication.translate(
        "FileDialog", "Médias ({patterns});;Tous les fichiers (*)").format(patterns=patterns)


def _run(dialog: QFileDialog) -> list[str]:
    if dialog.exec() != QDialog.DialogCode.Accepted:
        return []
    return dialog.selectedFiles()


def choose_directory(parent: QWidget | None, caption: str, directory: str = "") -> str:
    """Ouvre le sélecteur de dossier et renvoie le chemin choisi, ou une chaîne vide."""
    selected = _run(FolderDialog(parent, caption, directory))
    return selected[0] if selected else ""


def choose_file(parent: QWidget | None, caption: str, directory: str = "",
                file_filter: str = "") -> str:
    """Ouvre le sélecteur d'un fichier existant et renvoie son chemin, ou une chaîne vide."""
    selected = _run(FileDialog(parent, caption, directory,
                               file_mode=QFileDialog.FileMode.ExistingFile,
                               accept_mode=QFileDialog.AcceptMode.AcceptOpen,
                               file_filter=file_filter))
    return selected[0] if selected else ""


def choose_files(parent: QWidget | None, caption: str, directory: str = "",
                 file_filter: str = "") -> list[str]:
    """Ouvre le sélecteur de plusieurs fichiers existants et renvoie les chemins choisis."""
    return _run(FileDialog(parent, caption, directory,
                           file_mode=QFileDialog.FileMode.ExistingFiles,
                           accept_mode=QFileDialog.AcceptMode.AcceptOpen,
                           file_filter=file_filter))


def choose_save_file(parent: QWidget | None, caption: str, path: str = "",
                     file_filter: str = "") -> str:
    """Ouvre le sélecteur d'enregistrement et renvoie le chemin choisi, ou une chaîne vide."""
    selected = _run(FileDialog(parent, caption, path,
                               file_mode=QFileDialog.FileMode.AnyFile,
                               accept_mode=QFileDialog.AcceptMode.AcceptSave,
                               file_filter=file_filter))
    return selected[0] if selected else ""
