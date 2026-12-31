"""Comparaison d'arborescences d'Azimut Scope : deux vues arbre, la mère et la fille côte à côte.

La vue par défaut est un explorateur : dossiers dépliables, puis familles de fichiers présentes
(images, vidéos, audio, documents, autres) avec leur icône, puis chaque fichier avec sa présence
de chaque côté. La vue détaillée affiche les dossiers, familles et fichiers face à face : mère à
gauche, fille à droite, avec les mêmes lignes de chaque côté et un tiret lorsqu'un fichier manque.
Dans les deux, les lignes se colorient selon l'état — ambre pour un dossier différent, rouge pour
une famille ou un fichier différent — et une pastille nomme l'état sans dépendre de la couleur seule.
Sans « Vérifier le contenu », les noms restent listés à l'ouverture des familles pour inspection,
mais aucun écart de contenu n'est affirmé : seuls les effectifs font foi. Avec l'audit du contenu,
un fichier identique renommé reste neutre ; seuls les contenus absents ou modifiés sont signalés.
Les vidéos ne sont jamais vérifiées : un double-clic sur un fichier l'ouvre dans l'application
associée, pour comparer manuellement la mère et la fille.
Les fichiers d'une famille ne sont construits qu'à son dépliage, pour garder un grand dossier réactif.
La recherche (Ctrl+F) ne garde que les dossiers et fichiers concernés, ouvre le chemin jusqu'à eux
et masque les familles sans résultat ; l'effacer rend l'arborescence d'avant la recherche. Après une comparaison,
l'arborescence s'ouvre d'emblée jusqu'aux fichiers différents ; les dossiers et familles identiques
restent repliés.

Ergonomie : en-tête des deux sources (nom, totaux), compteurs cliquables d'un coup d'œil, filtre « différences »
(géré par la fenêtre), recherche par nom (Ctrl+F), boutons « Tout déplier / replier », navigation d'une différence
à l'autre (F7 / Maj+F7), tri naturel de l'arborescence, infobulles détaillées et navigation clavier native de QTreeView.
"""
from __future__ import annotations

from pathlib import Path
from PySide6.QtCore import QCoreApplication, QEvent, QModelIndex, QRect, QRectF, QSize, Qt, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QFont, QFontMetrics, QKeySequence, QPainter, QShortcut, QStandardItem, QStandardItemModel
from PySide6.QtWidgets import QAbstractItemView, QFrame, QHBoxLayout, QHeaderView, QLabel, QPushButton, QSizePolicy, QStackedWidget, QStyledItemDelegate, QStyleOptionViewItem, QTreeView, QVBoxLayout, QWidget
from azimut.modules.scope import engine as eng
from azimut.ui import icons
from azimut.ui.fonts import ui_font
from azimut.ui.theme import connect_theme, scaled, token
from azimut.ui.widgets import OPENABLE_EXTS, StatusChip, plain_tooltip
from azimut.modules.scope.tree_model import (  # noqa: F401 - API historique
    _signed, COL_NAME, COL_A, COL_B, COL_DELTA, COL_STATE, STATE_ROLE, FOLDER_ROLE, IS_FOLDER_ROLE, KIND_ROLE, COUNTS_ROLE, PRESENT_ROLE, COUNT_ROLE, IS_CATEGORY_ROLE, FILE_ROLE, ITEM_KEY_ROLE, AUDITED_ROLE, FILES_LOADED_ROLE, PLACEHOLDER_ROLE, FILE_PATH_ROLE, NAV_KEY_ROLE, DisplayRole, _STATE_STYLE, _STATE_HINT, _STATE_TEXT, _KIND_META, _kind_label, _kind_icon, _num, _fold, _sort_key, _plural, _folders, _files, _side_detail, _kind_side_detail, _side_tooltip, _delta, _mix, _line_is_flagged, _difference_paths, _nav_folder_key, _nav_kind_key, _nav_file_key, _folder_ancestors, _placeholder_item, _hover_veil, _AUTO_FILE_BUDGET, _Node, _NavTarget, _build_nodes, _sort_children, _file_matches, _folder_has_file_match, _kind_has_file_match, _file_row_matches, _visible_kind_rows, _visible_file_rows, _node_matches, _filter_nodes, _renumber, _walk, _KindModel, _delegate_rtl, _KindDelegate, _ActivatableTreeView, _KindTreeView,
)

# ─────────────────────────────────────────────────────────────────────────────
# En-tête des deux sources et état vide
# ─────────────────────────────────────────────────────────────────────────────
class _SideModel(QStandardItemModel):
    """Modèle d'un côté du face-à-face : dossiers, familles et fichiers."""

    def __init__(self, side: str, cmp: eng.Comparison, roots: list[_Node],
                 only_differences: bool = False, parent: QWidget | None = None,
                 needle: str = "",
                 file_rows_cache: dict | None = None,
                 kind_rows_cache: dict | None = None,
                 category_tips: dict | None = None) -> None:
        super().__init__(parent)
        self._side = side
        self._cmp = cmp
        self._only_differences = bool(only_differences)
        self._needle = needle
        self._file_rows_cache = file_rows_cache if file_rows_cache is not None else {}
        self._kind_rows_cache = kind_rows_cache if kind_rows_cache is not None else {}
        self._category_tips = category_tips if category_tips is not None else {}
        self._folder_items: dict[str, QStandardItem] = {}
        self._category_items: dict[str, QStandardItem] = {}
        self._items: dict[str, QStandardItem] = {}
        self._nav_items: dict[str, QStandardItem] = {}
        for node in roots:
            self._append(self.invisibleRootItem(), node)

    @staticmethod
    def _category_key(folder: str, kind: str) -> str:
        return f"kind\x1f{folder}\x1f{kind}"

    @staticmethod
    def _file_key(folder: str, kind: str, name: str) -> str:
        return f"file\x1f{folder}\x1f{kind}\x1f{name}"

    def _append(self, parent: QStandardItem, node: _Node) -> None:
        # Parcours itératif : une arborescence très profonde ne dépasse pas la
        # limite de récursion de Python.
        stack: list[tuple[QStandardItem, _Node, bool]] = [(parent, node, True)]
        while stack:
            container, current, create = stack.pop()
            if create:
                item = self._folder_item(current)
                container.appendRow(item)
                self._folder_items[current.folder] = item
                self._items[current.folder] = item
                container = item
            # Même ordre que l'explorateur : familles et fichiers avant les sous-dossiers.
            categories: list[QStandardItem] = []
            for kind_row in _visible_kind_rows(self._cmp, current.folder, self._only_differences,
                                               self._needle, current.row,
                                               cache=self._kind_rows_cache):
                category = self._category_item(kind_row)
                categories.append(category)
                key = self._category_key(current.folder, kind_row.kind)
                self._items[key] = category
                self._category_items[key] = category
            if categories:
                container.appendRows(categories)
            for child in reversed(current.children):
                stack.append((container, child, True))

    def _folder_item(self, node: _Node) -> QStandardItem:
        structure = self._cmp.a if self._side == "a" else self._cmp.b
        count = node.row.count_a if self._side == "a" else node.row.count_b
        inaccessible = node.folder in (structure.inaccessible or {})
        present = count is not None or inaccessible
        if not present:
            label = "—"
        elif node.folder == ".":
            label = QCoreApplication.translate("ScopeTree", "Racine")
        else:
            label = node.name
        state = eng.row_state(self._cmp, node.row)
        item = QStandardItem(label)
        item.setEditable(False)
        item.setData(node.folder, FOLDER_ROLE)
        item.setData(node.folder, ITEM_KEY_ROLE)
        item.setData(True, IS_FOLDER_ROLE)
        item.setData(False, IS_CATEGORY_ROLE)
        item.setData(False, FILE_ROLE)
        item.setData(state, STATE_ROLE)
        item.setData(present, PRESENT_ROLE)
        key = _nav_folder_key(node.folder)
        item.setData(key, NAV_KEY_ROLE)
        self._nav_items[key] = item
        item.setData(count, COUNT_ROLE)
        item.setToolTip(plain_tooltip(_side_tooltip(self._cmp, node, self._side)))
        if node.folder == ".":
            font = ui_font()
            font.setBold(True)
            item.setFont(font)
        return item

    def _category_item(self, row: eng.KindRow) -> QStandardItem:
        present = bool(row.present_a if self._side == "a" else row.present_b)
        count = row.count_a if self._side == "a" else row.count_b
        present = present and count > 0
        label = _kind_label(row.kind) if present else "—"
        item = QStandardItem(label)
        item.setEditable(False)
        item.setData(row.folder, FOLDER_ROLE)
        item.setData(self._category_key(row.folder, row.kind), ITEM_KEY_ROLE)
        item.setData(False, IS_FOLDER_ROLE)
        item.setData(True, IS_CATEGORY_ROLE)
        item.setData(False, FILE_ROLE)
        item.setData(row.kind, KIND_ROLE)
        item.setData(row.state, STATE_ROLE)
        item.setData(present, PRESENT_ROLE)
        item.setData(count if present else None, COUNT_ROLE)
        key = _nav_kind_key(row.folder, row.kind)
        item.setData(key, NAV_KEY_ROLE)
        self._nav_items[key] = item
        tip_key = (row.folder, row.kind)
        tip = self._category_tips.get(tip_key)
        if tip is None:
            details_a = _kind_side_detail(self._cmp.a, row.folder, row.present_a, row.count_a)
            details_b = _kind_side_detail(self._cmp.b, row.folder, row.present_b, row.count_b)
            tip = plain_tooltip(
                QCoreApplication.translate("ScopeTree", "MÈRE : {details}\nFILLE : {details2}")
                .format(details=details_a, details2=details_b))
            self._category_tips[tip_key] = tip
        item.setToolTip(tip)
        # Les noms sont construits au premier dépliage de la famille (voir load_files).
        has_files = bool(self._cmp.a.file_names.get(row.folder, {}).get(row.kind)
                         or self._cmp.b.file_names.get(row.folder, {}).get(row.kind))
        item.setData(not has_files, FILES_LOADED_ROLE)
        if has_files:
            item.appendRow(_placeholder_item())
        return item

    def _file_item(self, row: eng.FileRow) -> QStandardItem:
        name = row.name_a if self._side == "a" else row.name_b
        present = bool(name is not None
                       and (row.present_a if self._side == "a" else row.present_b))
        item = QStandardItem(name if present and name else "—")
        item.setEditable(False)
        item.setData(row.folder, FOLDER_ROLE)
        if present and name:
            item.setData(self._file_key(row.folder, row.kind, name), ITEM_KEY_ROLE)
        item.setData(False, IS_FOLDER_ROLE)
        item.setData(False, IS_CATEGORY_ROLE)
        item.setData(True, FILE_ROLE)
        item.setData(row.kind, KIND_ROLE)
        item.setData(row.state, STATE_ROLE)
        key = _nav_file_key(row.folder, row.kind, row.name)
        item.setData(key, NAV_KEY_ROLE)
        self._nav_items[key] = item
        # Les vidéos ne portent jamais d'écart de contenu : leur contenu n'est pas vérifié.
        item.setData(bool(self._cmp.compare_content and eng.content_audited(row.kind)),
                     AUDITED_ROLE)
        item.setData(present, PRESENT_ROLE)
        item.setData(1 if present else None, COUNT_ROLE)
        if present and name:
            structure = self._cmp.a if self._side == "a" else self._cmp.b
            path = eng.file_path(structure, row.folder, name)
            item.setData(str(path), FILE_PATH_ROLE)
            tip = str(path)
            if row.unverified:
                tip += "\n" + QCoreApplication.translate(
                    "ScopeTree", "Contenu non vérifié (fichier illisible).")
            elif row.content and row.present_a and row.present_b:
                if row.renamed:
                    tip += "\n" + QCoreApplication.translate(
                        "ScopeTree", "Empreinte perceptuelle identique sous un autre nom (média réencodé)."
                        if row.visual else "Contenu identique sous un autre nom.")
                elif row.visual:
                    tip += "\n" + QCoreApplication.translate(
                        "ScopeTree", "Empreinte perceptuelle identique (média réencodé).")
                elif not row.same_content:
                    tip += "\n" + QCoreApplication.translate("ScopeTree", "Contenu différent.")
            else:
                tip += "\n" + QCoreApplication.translate("ScopeTree", "Présent")
                if self._cmp.compare_content and row.kind == eng.FILE_KIND_VIDEOS:
                    tip += "\n" + QCoreApplication.translate(
                        "ScopeTree", "Contenu vidéo non vérifié : comparez les fichiers à la main.")
            tip += "\n" + QCoreApplication.translate(
                "ScopeTree", "Double-cliquez pour ouvrir le fichier ; un type non lançable affiche son dossier.")
        else:
            tip = QCoreApplication.translate("ScopeTree", "Absent de ce côté")
        item.setToolTip(plain_tooltip(tip))
        return item

    def load_files(self, index: QModelIndex) -> None:
        """Construit les fichiers d'une famille à son premier dépliage."""
        if not index.isValid() or not index.data(IS_CATEGORY_ROLE):
            return
        item = self.itemFromIndex(index)
        if item is None or bool(item.data(FILES_LOADED_ROLE)):
            return
        item.setData(True, FILES_LOADED_ROLE)
        if item.rowCount() and item.child(0).data(PLACEHOLDER_ROLE):
            item.removeRow(0)
        folder = str(item.data(FOLDER_ROLE) or "")
        kind = str(item.data(KIND_ROLE) or "")
        children: list[QStandardItem] = []
        for file_row in _visible_file_rows(self._cmp, folder, kind,
                                           self._only_differences, self._needle,
                                           cache=self._file_rows_cache):
            child = self._file_item(file_row)
            children.append(child)
            name = file_row.name_a if self._side == "a" else file_row.name_b
            if name:
                self._items[self._file_key(folder, kind, name)] = child
        if children:
            item.appendRows(children)

    def bounded_categories(self, wanted: set[tuple[str, str]] | None = None,
                           budget: int = _AUTO_FILE_BUDGET) -> list[tuple[str, str]]:
        """Familles dont l'ouverture automatique tient dans le budget de fichiers."""
        chosen: list[tuple[str, str]] = []
        for item in self._category_items.values():
            folder = str(item.data(FOLDER_ROLE) or "")
            kind = str(item.data(KIND_ROLE) or "")
            if wanted is not None and (folder, kind) not in wanted:
                continue
            rows = _visible_file_rows(self._cmp, folder, kind, self._only_differences,
                                      self._needle, cache=self._file_rows_cache)
            if len(rows) <= budget:
                budget -= len(rows)
                chosen.append((folder, kind))
                if budget <= 0:
                    break
        return chosen

    def folder_index(self, folder: str) -> QModelIndex:
        item = self._folder_items.get(folder)
        return item.index() if item is not None else QModelIndex()

    def item_index(self, key: str) -> QModelIndex:
        item = self._items.get(key)
        return item.index() if item is not None else QModelIndex()

    def nav_index(self, key: str) -> QModelIndex:
        item = self._nav_items.get(key)
        return item.index() if item is not None else QModelIndex()

    def folder_keys(self) -> list[str]:
        return list(self._folder_items)

    def category_items(self) -> dict[str, QStandardItem]:
        return self._category_items

    def comparison(self) -> eng.Comparison:
        return self._cmp

    def headerData(self, section: int, orientation: Qt.Orientation,  # noqa: N802
                   role: int = DisplayRole):
        if (orientation == Qt.Orientation.Horizontal and section == 0
                and role == DisplayRole):
            return QCoreApplication.translate("ScopeTree", "Mère" if self._side == "a" else "Fille")
        if (orientation == Qt.Orientation.Horizontal and section == 0
                and role == Qt.ItemDataRole.ToolTipRole):
            root = self._cmp.a.root if self._side == "a" else self._cmp.b.root
            return plain_tooltip(str(root))
        return super().headerData(section, orientation, role)


class _SideDelegate(QStyledItemDelegate):
    """Peint le nom, l'effectif et le chevron d'état d'un côté du face-à-face."""

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        if index.data(PLACEHOLDER_ROLE):
            return
        is_folder = bool(index.data(IS_FOLDER_ROLE))
        category = bool(index.data(IS_CATEGORY_ROLE))
        is_file = bool(index.data(FILE_ROLE))
        present = bool(index.data(PRESENT_ROLE))
        count = index.data(COUNT_ROLE)
        state = str(index.data(STATE_ROLE) or eng.STATE_EQUAL)
        audited = bool(index.data(AUDITED_ROLE))
        view = self.parent()
        # Dossiers et familles portent les écarts d'effectifs ; un fichier ne porte
        # un écart que si son contenu a été vérifié. La ligne courante garde ces
        # couleurs : la barre ou le cadre orange signale la sélection.
        flagged = _line_is_flagged(state, folder=is_folder, category=category, audited=audited)
        if not present:
            # Le tiret d'un nom absent reste neutre hors audit du contenu.
            color = QColor(token("muted" if is_folder or not flagged else "err_txt"))
        elif flagged:
            color = QColor(token("warn_txt" if is_folder else "err_txt"))
        else:
            color = QColor(token("text"))

        font = QFont(option.font)
        font.setBold(is_folder or category)
        metrics = QFontMetrics(font)
        counts_text = (("✓" if present else "—") if is_file
                       else (_num(int(count)) if present and count is not None else "—"))
        counts_width = max(scaled(42), metrics.horizontalAdvance("888 888") + scaled(8))
        has_children = index.model().rowCount(index) > 0
        # Un vrai chevron de divulgation devant le nom, dans une gouttière réservée
        # à toutes les lignes pour que les noms restent alignés entre frères.
        indicator_slot = scaled(19)
        indicator_gap = scaled(5)
        icon_size = scaled(16)
        icon_gap = scaled(6)
        rtl = _delegate_rtl(self, option)
        if rtl:
            rect = QRectF(option.rect).adjusted(scaled(8), 0, -scaled(6), 0)
            text_left = rect.left() + counts_width + scaled(8)
            text_right = rect.right() - indicator_slot - indicator_gap
        else:
            rect = QRectF(option.rect).adjusted(scaled(6), 0, -scaled(8), 0)
            text_left = rect.left() + indicator_slot + indicator_gap
            text_right = rect.right() - counts_width - scaled(8)
        text_width = max(1.0, text_right - text_left)
        shown = metrics.elidedText(str(index.data(DisplayRole) or "—"),
                                   Qt.TextElideMode.ElideMiddle, int(text_width))

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        icon_name = "folder" if is_folder else _kind_icon(str(index.data(KIND_ROLE) or ""))
        icon_color = QColor(
            token("warn_txt" if state == eng.STATE_DIFF else "err_txt")
            if not is_folder and flagged
            else token("accent" if is_folder else "muted"))
        pixmap = icons.pixmap(icon_name, icon_size, icon_color)
        if not pixmap.isNull():
            if rtl:
                icon_x = text_right - icon_size
                text_right -= icon_size + icon_gap
            else:
                icon_x = text_left
                text_left += icon_size + icon_gap
            painter.drawPixmap(int(round(icon_x)), int(round(rect.center().y() - icon_size / 2)),
                               pixmap)
            text_width = max(1.0, text_right - text_left)
            shown = metrics.elidedText(str(index.data(DisplayRole) or "—"),
                                       Qt.TextElideMode.ElideMiddle, int(text_width))
        painter.setFont(font)
        painter.setPen(color)
        label_align = (Qt.AlignmentFlag.AlignRight if rtl else Qt.AlignmentFlag.AlignLeft)
        painter.drawText(QRectF(text_left, rect.top(), text_width, rect.height()),
                         int(label_align | Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignAbsolute),
                         shown)
        counts_color = color if flagged else QColor(token("muted"))
        if not present:
            counts_color = color
        painter.setPen(counts_color)
        if rtl:
            counts_rect = QRectF(rect.left(), rect.top(), counts_width, rect.height())
            counts_align = Qt.AlignmentFlag.AlignLeft
        else:
            counts_rect = QRectF(rect.right() - counts_width, rect.top(), counts_width, rect.height())
            counts_align = Qt.AlignmentFlag.AlignRight
        painter.drawText(counts_rect,
                         int(counts_align | Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignAbsolute),
                         counts_text)
        if has_children:
            expanded = bool(view is not None and view.isExpanded(index))
            if not present:
                icon_color = QColor(token("muted"))
            else:
                icon_color = QColor(token("accent") if expanded else token("text"))
            chevron_name = "chevron-down" if expanded else ("chevron-left" if rtl else "chevron-right")
            pixmap = icons.pixmap(chevron_name, scaled(16), icon_color)
            if not pixmap.isNull():
                painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
                dpr = pixmap.devicePixelRatio() or 1.0
                icon_width, icon_height = pixmap.width() / dpr, pixmap.height() / dpr
                if rtl:
                    chevron_x = (rect.right() + 1 - indicator_slot
                                 + (indicator_slot - icon_width) / 2.0)
                else:
                    chevron_x = rect.left() + (indicator_slot - icon_width) / 2.0
                icon_rect = QRectF(chevron_x, rect.center().y() - icon_height / 2.0,
                                   icon_width, icon_height)
                painter.drawPixmap(icon_rect, pixmap, QRectF(pixmap.rect()))
        painter.restore()

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:  # noqa: N802
        return QSize(scaled(180), max(scaled(30), option.fontMetrics.height() + scaled(12)))


class _SideTreeView(_ActivatableTreeView):
    """Un des deux arbres synchronisés du face-à-face."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ScopeTree")
        self.setUniformRowHeights(True)
        self.setRootIsDecorated(True)
        self.setIndentation(scaled(18))
        self.setAllColumnsShowFocus(True)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setExpandsOnDoubleClick(True)
        self.setAlternatingRowColors(False)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.setItemDelegate(_SideDelegate(self))
        self.expanded.connect(self._load_files)
        header = self.header()
        header.setSectionsClickable(False)
        header.setHighlightSections(False)
        header.setStretchLastSection(True)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        connect_theme(self, self._on_theme_changed)

    def folder_index(self, folder: str) -> QModelIndex:
        model = self.model()
        return model.folder_index(folder) if isinstance(model, _SideModel) else QModelIndex()

    def item_index(self, key: str) -> QModelIndex:
        model = self.model()
        return model.item_index(key) if isinstance(model, _SideModel) else QModelIndex()

    def _load_files(self, index: QModelIndex) -> None:
        model = self.model()
        if isinstance(model, _SideModel):
            model.load_files(index)

    def expanded_categories(self) -> set[str]:
        """Familles dépliées, pour les retrouver après une reconstruction du modèle."""
        model = self.model()
        if not isinstance(model, _SideModel):
            return set()
        return {key for key, item in model.category_items().items()
                if self.isExpanded(item.index())}

    def restore_expanded_categories(self, categories: set[str]) -> None:
        model = self.model()
        if not isinstance(model, _SideModel):
            return
        for key in categories:
            item = model.category_items().get(key)
            if item is not None:
                self.expand(item.index())

    def drawRow(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:  # noqa: N802
        state = str(index.data(STATE_ROLE) or eng.STATE_EQUAL)
        is_folder = bool(index.data(IS_FOLDER_ROLE))
        is_category = bool(index.data(IS_CATEGORY_ROLE))
        audited = bool(index.data(AUDITED_ROLE))
        # Hors audit du contenu, un fichier présent d'un seul côté n'est pas une différence affirmée.
        flagged = _line_is_flagged(state, folder=is_folder, category=is_category, audited=audited)
        base = QColor(token("surface_alt"))
        if flagged:
            # Dossier : ambre. Famille ou fichier vérifié : rouge, le niveau prioritaire.
            base = _mix(base, QColor(token("warn_bg" if is_folder else "err_bg")), 0.72)
        painter.fillRect(option.rect, base)
        if flagged:
            color = token("warn_txt" if is_folder else "err_txt")
            rail = max(3, scaled(3))
            rail_x = (option.rect.right() - rail + 1
                      if self.layoutDirection() == Qt.LayoutDirection.RightToLeft
                      else option.rect.left())
            painter.fillRect(QRect(rail_x, option.rect.top(), rail,
                                   option.rect.height()), QColor(color))
        super().drawRow(painter, option, index)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        index = self.indexAt(event.position().toPoint())
        if index.isValid():
            self.setCurrentIndex(index)
            # Le chevron est peint par le délégué : un clic dans sa gouttière
            # déplie/replie la ligne, comme une flèche de divulgation native.
            rect = self.visualRect(index)
            if self.layoutDirection() == Qt.LayoutDirection.RightToLeft:
                on_chevron = event.position().x() >= rect.right() - scaled(27)
            else:
                on_chevron = event.position().x() <= rect.left() + scaled(27)
            if (self.model() is not None and self.model().rowCount(index) > 0
                    and on_chevron):
                self.setFocus(Qt.FocusReason.MouseFocusReason)
                self.setExpanded(index, not self.isExpanded(index))
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        """Double-clic : ouvre un fichier, ou déplie/replie un dossier des deux côtés."""
        index = self.indexAt(event.position().toPoint())
        if self._activate_file(index):
            event.accept()
            return
        if index.isValid() and self.model() is not None and self.model().rowCount(index) > 0:
            self.setCurrentIndex(index)
            self.setFocus(Qt.FocusReason.MouseFocusReason)
            self.setExpanded(index, not self.isExpanded(index))
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def _on_theme_changed(self, _theme: str = "") -> None:
        self.viewport().update()


class _FaceToFaceView(QWidget):
    """Deux arbres parallèles : mère à gauche, fille à droite, ligne par ligne."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._cmp: eng.Comparison | None = None
        self._syncing = False
        self.left_view = _SideTreeView()
        self.right_view = _SideTreeView()
        self.right_view.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(scaled(8))
        layout.addWidget(self.left_view, 1)
        layout.addWidget(self.right_view, 1)
        self.setFocusProxy(self.left_view)

        for source, target in ((self.left_view, self.right_view),
                               (self.right_view, self.left_view)):
            source.expanded.connect(
                lambda index, s=source, t=target: self._sync_expansion(s, t, index))
            source.collapsed.connect(
                lambda index, s=source, t=target: self._sync_expansion(s, t, index))
            source.verticalScrollBar().valueChanged.connect(
                lambda value, t=target: self._sync_scroll(t, value))

    def set_comparison(self, cmp: eng.Comparison | None, roots: list[_Node],
                       only_differences: bool = False, needle: str = "",
                       file_rows_cache: dict | None = None) -> None:
        self._cmp = cmp
        old_models = [self.left_view.model(), self.right_view.model()]
        if cmp is None:
            self.left_view.setModel(None)
            self.right_view.setModel(None)
        else:
            shared_files = file_rows_cache if file_rows_cache is not None else {}
            shared_kinds: dict = {}
            shared_tips: dict = {}
            left_model = _SideModel("a", cmp, roots, only_differences, self, needle,
                                    file_rows_cache=shared_files,
                                    kind_rows_cache=shared_kinds,
                                    category_tips=shared_tips)
            right_model = _SideModel("b", cmp, roots, only_differences, self, needle,
                                     file_rows_cache=shared_files,
                                     kind_rows_cache=shared_kinds,
                                     category_tips=shared_tips)
            self.left_view.setModel(left_model)
            self.right_view.setModel(right_model)
            for view in (self.left_view, self.right_view):
                view.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
                view.header().setStretchLastSection(True)
            self._connect_current()
        for model in old_models:
            if isinstance(model, _SideModel):
                model._cmp = None
                model.deleteLater()

    def _connect_current(self) -> None:
        for source, target in ((self.left_view, self.right_view),
                               (self.right_view, self.left_view)):
            selection = source.selectionModel()
            if selection is not None:
                selection.currentChanged.connect(
                    lambda current, _previous, s=source, t=target:
                    self._sync_current(s, t, current))

    def _sync_expansion(self, source: QTreeView, target: QTreeView, index: QModelIndex) -> None:
        if self._syncing or not index.isValid():
            return
        key = str(index.data(ITEM_KEY_ROLE) or "")
        target_index = target.item_index(key) if key else QModelIndex()
        if target_index.isValid():
            self._syncing = True
            target.setExpanded(target_index, source.isExpanded(index))
            self._syncing = False

    def _sync_current(self, source: QTreeView, target: QTreeView, index: QModelIndex) -> None:
        if self._syncing or not index.isValid():
            return
        key = str(index.data(ITEM_KEY_ROLE) or "")
        target_index = target.item_index(key) if key else QModelIndex()
        if target_index.isValid():
            self._syncing = True
            target.setCurrentIndex(target_index)
            target.scrollTo(target_index)
            self._syncing = False

    def _sync_scroll(self, target: QTreeView, value: int) -> None:
        if self._syncing:
            return
        self._syncing = True
        target.verticalScrollBar().setValue(value)
        self._syncing = False

    def expanded_folders(self) -> set[str]:
        model = self.left_view.model()
        if not isinstance(model, _SideModel):
            return set()
        return {folder for folder in model.folder_keys()
                if (self.left_view.isExpanded(index := model.folder_index(folder))
                    and model.rowCount(index) > 0)}

    def restore_expanded(self, folders: set[str], collapse: bool = True) -> None:
        self._syncing = True
        try:
            if collapse:
                self.left_view.collapseAll()
                self.right_view.collapseAll()
            for folder in folders:
                left = self.left_view.folder_index(folder)
                right = self.right_view.folder_index(folder)
                if left.isValid():
                    self.left_view.setExpanded(left, True)
                if right.isValid():
                    self.right_view.setExpanded(right, True)
        finally:
            self._syncing = False

    def expanded_categories(self) -> set[str]:
        return self.left_view.expanded_categories()

    def restore_expanded_categories(self, categories: set[str]) -> None:
        if not categories:
            return
        self._syncing = True
        self.left_view.restore_expanded_categories(categories)
        self.right_view.restore_expanded_categories(categories)
        self._syncing = False

    def expand_folders_only(self, collapse: bool = True) -> None:
        """Déplie les dossiers des deux côtés, familles repliées : noms à la demande."""
        self._syncing = True
        try:
            for view in (self.left_view, self.right_view):
                if collapse:
                    view.collapseAll()
                model = view.model()
                if isinstance(model, _SideModel):
                    for folder in model.folder_keys():
                        index = model.folder_index(folder)
                        if index.isValid():
                            view.expand(index)
        finally:
            self._syncing = False

    def expand_differences(self) -> bool:
        """Ouvre des deux côtés les seuls chemins qui mènent à un écart.

        Comme dans l'explorateur par type, les familles concernées sont dépliées
        dans la limite du budget de fichiers pour charger leurs noms ; les dossiers
        et familles identiques restent repliés. Renvoie faux sans écart.
        """
        model = self.left_view.model()
        if not isinstance(model, _SideModel):
            return False
        folders, categories = _difference_paths(model.comparison())
        if not folders:
            return False
        self._syncing = True
        try:
            chosen = model.bounded_categories(categories)
            for view in (self.left_view, self.right_view):
                for folder in model.folder_keys():
                    if folder not in folders:
                        continue
                    index = view.folder_index(folder)
                    if index.isValid():
                        view.setExpanded(index, True)
                for folder, kind in chosen:
                    index = view.item_index(_SideModel._category_key(folder, kind))
                    if index.isValid():
                        view.setExpanded(index, True)
        finally:
            self._syncing = False
        return True

    def expand_search(self, collapse: bool = True) -> None:
        """Déplie des deux côtés les seuls chemins et familles qui mènent à un résultat."""
        model = self.left_view.model()
        if not isinstance(model, _SideModel):
            return
        chosen = model.bounded_categories()
        self._syncing = True
        try:
            if collapse:
                self.left_view.collapseAll()
                self.right_view.collapseAll()
            for view in (self.left_view, self.right_view):
                view_model = view.model()
                if not isinstance(view_model, _SideModel):
                    continue
                for folder in view_model.folder_keys():
                    index = view_model.folder_index(folder)
                    if index.isValid():
                        view.setExpanded(index, True)
                for folder, kind in chosen:
                    index = view.item_index(_SideModel._category_key(folder, kind))
                    if index.isValid():
                        view.setExpanded(index, True)
        finally:
            self._syncing = False

    def expand_all(self) -> None:
        """Déplie tous les dossiers des deux côtés, sans charger les familles."""
        self._syncing = True
        try:
            for view in (self.left_view, self.right_view):
                model = view.model()
                if not isinstance(model, _SideModel):
                    continue
                for folder in model.folder_keys():
                    index = model.folder_index(folder)
                    if index.isValid():
                        view.setExpanded(index, True)
        finally:
            self._syncing = False

    def collapse_all(self) -> None:
        self._syncing = True
        self.left_view.collapseAll()
        self.right_view.collapseAll()
        self._syncing = False

    def select_folder(self, folder: str) -> None:
        self._syncing = True
        for view in (self.left_view, self.right_view):
            index = view.folder_index(folder)
            if index.isValid():
                view.setCurrentIndex(index)
                view.scrollTo(index)
        self._syncing = False

    def select_nav_key(self, key: str) -> bool:
        """Sélectionne la même cible des deux côtés, même si un fichier manque."""
        self._syncing = True
        found: list[tuple[QTreeView, QModelIndex]] = []
        try:
            for view in (self.left_view, self.right_view):
                model = view.model()
                if isinstance(model, _SideModel):
                    index = model.nav_index(key)
                    if index.isValid():
                        view.setCurrentIndex(index)
                        found.append((view, index))
        finally:
            self._syncing = False
        if not found:
            return False
        for view, index in found:
            view.scrollTo(index, QAbstractItemView.ScrollHint.PositionAtCenter)
        self.left_view.setFocus(Qt.FocusReason.OtherFocusReason)
        return True

    def expand_folder_path(self, folder: str) -> None:
        """Déplie le chemin du dossier des deux côtés."""
        self._syncing = True
        try:
            for view in (self.left_view, self.right_view):
                model = view.model()
                if isinstance(model, _SideModel):
                    for name in _folder_ancestors(folder, model.comparison()):
                        index = model.folder_index(name)
                        if index.isValid():
                            view.setExpanded(index, True)
        finally:
            self._syncing = False

    def expand_category(self, folder: str, kind: str) -> None:
        """Ouvre la famille des deux côtés pour charger les fichiers."""
        key = _SideModel._category_key(folder, kind)
        self._syncing = True
        try:
            for view in (self.left_view, self.right_view):
                index = view.item_index(key)
                if index.isValid():
                    view.setExpanded(index, True)
        finally:
            self._syncing = False

    def current_folder(self) -> str:
        index = self.left_view.currentIndex()
        return str(index.data(FOLDER_ROLE) or "") if index.isValid() else ""

    def folder_index(self, folder: str) -> QModelIndex:
        return self.left_view.folder_index(folder)

    def currentIndex(self) -> QModelIndex:  # noqa: N802
        return self.left_view.currentIndex()

    def header(self) -> QHeaderView:
        return self.left_view.header()

    def sizeHintForRow(self, row: int) -> int:  # noqa: N802
        return self.left_view.sizeHintForRow(row)

    def row_count(self, limit: int | None = None) -> int:
        """Nombre de lignes visibles (dépliées) ; s'arrête dès ``limit`` atteint."""
        if limit is not None and limit <= 0:
            return 0
        model = self.left_view.model()
        if model is None:
            return 0
        count = 0
        stack = [QModelIndex()]
        while stack:
            parent = stack.pop()
            for row in range(model.rowCount(parent)):
                index = model.index(row, 0, parent)
                count += 1
                if limit is not None and count >= limit:
                    return count
                if self.left_view.isExpanded(index):
                    stack.append(index)
        return count

    def apply_columns(self) -> None:
        for view in (self.left_view, self.right_view):
            view.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
            view.header().setStretchLastSection(True)


class _ElidedLabel(QLabel):
    """Libellé sur une ligne, élidé au milieu (les fins de noms restent lisibles)."""

    def __init__(self, mode: Qt.TextElideMode = Qt.TextElideMode.ElideMiddle,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self._mode = mode
        self._full_text = ""
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

    def set_full_text(self, text: str) -> None:
        self._full_text = text
        self.setToolTip(plain_tooltip(text))
        self._refresh()

    def full_text(self) -> str:
        return self._full_text

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._refresh()

    def _refresh(self) -> None:
        width = max(20, self.contentsRect().width())
        text = self.fontMetrics().elidedText(self._full_text or "—", self._mode, width)
        if text != super().text():
            super().setText(text)


class _SourcePanel(QWidget):
    """Une source : pictogramme, rôle (mère / fille), nom du dossier et totaux."""

    def __init__(self, title: str, icon_color: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._icon_color = icon_color
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        self._icon = QLabel()
        self._icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self._icon, 0, Qt.AlignmentFlag.AlignTop)
        texts = QVBoxLayout()
        texts.setContentsMargins(0, 0, 0, 0)
        texts.setSpacing(1)
        heading = QHBoxLayout()
        heading.setContentsMargins(0, 0, 0, 0)
        heading.setSpacing(6)
        self.title = QLabel(title)
        self.title.setObjectName("SourceTitle")
        self.name = _ElidedLabel()
        self.name.setObjectName("SourceName")
        self.name.set_full_text("—")
        heading.addWidget(self.title)
        heading.addWidget(self.name, 1)
        self.totals = QLabel("—")
        self.totals.setProperty("role", "muted")
        texts.addLayout(heading)
        texts.addWidget(self.totals)
        lay.addLayout(texts, 1)
        self._sync_direction()
        self.refresh_theme()

    def _sync_direction(self) -> None:
        align = (Qt.AlignmentFlag.AlignRight
                 if self.layoutDirection() == Qt.LayoutDirection.RightToLeft
                 else Qt.AlignmentFlag.AlignLeft)
        # AlignAbsolute fige le côté physique : sinon Qt retourne l'alignement
        # d'un texte arabe/hébreu et le label repart du côté opposé.
        flags = align | Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignAbsolute
        self.name.setAlignment(flags)
        self.totals.setAlignment(flags)

    def changeEvent(self, event) -> None:  # noqa: N802 - API Qt
        super().changeEvent(event)
        if event.type() == QEvent.Type.LayoutDirectionChange:
            self._sync_direction()

    def refresh_theme(self, _theme: str = "") -> None:
        size = scaled(24)
        self._icon.setFixedSize(size, size)
        pixmap = icons.pixmap("folder", scaled(21), self._icon_color)
        self._icon.setPixmap(pixmap)

    def set_structure(self, structure: eng.Structure | None) -> None:
        if structure is None:
            self.name.set_full_text("—")
            self.totals.setText("—")
            self.totals.setToolTip("")
            return
        self.name.set_full_text(structure.root.name or str(structure.root))
        self.name.setToolTip(plain_tooltip(str(structure.root)))
        totals = f"{_folders(structure.folders)} · {_files(structure.files)}"
        if structure.inaccessible:
            count = len(structure.inaccessible)
            noun = QCoreApplication.translate(
                "ScopeTree", "dossier inaccessible" if count == 1 else "dossiers inaccessibles")
            totals += f" · {count} {noun}"
        self.totals.setText(totals)
        self.totals.setToolTip(totals)


class _EmptyState(QFrame):
    """État vide de l'arbre : comparer pour afficher, ou aucune différence trouvée."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ScopeEmpty")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 18, 20, 18)
        lay.setSpacing(8)
        self._lay = lay
        self.icon = QLabel()
        self.icon.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        lay.addWidget(self.icon, 0, Qt.AlignmentFlag.AlignLeft)
        self.title = QLabel()
        self.title.setTextFormat(Qt.TextFormat.PlainText)
        self.title.setProperty("role", "title")
        self.title.setAlignment(Qt.AlignmentFlag.AlignLeft)
        self.detail = QLabel()
        self.detail.setTextFormat(Qt.TextFormat.PlainText)
        self.detail.setProperty("role", "muted")
        self.detail.setAlignment(Qt.AlignmentFlag.AlignLeft)
        self.detail.setWordWrap(True)
        self.detail.setFixedWidth(scaled(560))
        lay.addWidget(self.title, 0, Qt.AlignmentFlag.AlignLeft)
        lay.addWidget(self.detail, 0, Qt.AlignmentFlag.AlignLeft)
        lay.addStretch(1)
        self._sync_direction()
        self.refresh_theme()

    def _sync_direction(self) -> None:
        rtl = self.layoutDirection() == Qt.LayoutDirection.RightToLeft
        side = Qt.AlignmentFlag.AlignRight if rtl else Qt.AlignmentFlag.AlignLeft
        align = side | Qt.AlignmentFlag.AlignAbsolute
        self.icon.setAlignment(align | Qt.AlignmentFlag.AlignVCenter)
        self.title.setAlignment(align | Qt.AlignmentFlag.AlignVCenter)
        self.detail.setAlignment(align | Qt.AlignmentFlag.AlignVCenter)
        for widget in (self.icon, self.title, self.detail):
            self._lay.setAlignment(widget, align)

    def changeEvent(self, event) -> None:  # noqa: N802 - API Qt
        super().changeEvent(event)
        if event.type() == QEvent.Type.LayoutDirectionChange:
            self._sync_direction()

    def refresh_theme(self, _theme: str = "") -> None:
        self.icon.setPixmap(icons.pixmap("search", scaled(28), "muted"))

    def set_message(self, title: str, detail: str) -> None:
        self.title.setText(title)
        self.detail.setText(detail)
        # QLabel centré avec un texte enroulé : sans hauteur explicite, la dernière ligne est rognée.
        self.detail.setMinimumHeight(self.detail.heightForWidth(self.detail.width() or scaled(560)))


# ─────────────────────────────────────────────────────────────────────────────
# Panneau complet
# ─────────────────────────────────────────────────────────────────────────────
class ComparisonTree(QWidget):
    """Mère et fille face à face : deux arbres parallèles, couleurs d'état, navigation."""

    # Un double-clic sur un fichier échoue si le système n'a aucune application associée.
    file_open_failed = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._cmp: eng.Comparison | None = None
        self._flat_nodes: list[_Node] = []
        self._kind_model: _KindModel | None = None
        self._tree_mode = "kinds"
        self._only_differences = False
        self._search_text = ""
        self._search_folded = ""
        self._search_matches = 0
        self._search_no_match = False
        self._expanded_before_search: set[str] | None = None
        self._current_before_search = ""
        self._kind_categories_before_search: set[tuple[str, str]] = set()
        self._face_categories_before_search: set[str] = set()
        self._nav_targets_cache: list[_NavTarget] | None = None
        self._nav_positions_cache: dict[str, int] | None = None
        # Lignes visibles partagées entre les vues et la navigation F7.
        self._file_rows_cache: dict = {}
        self._counts_cmp: eng.Comparison | None = None
        self._counts_cache: dict[str, int] | None = None
        self._summary_cmp: eng.Comparison | None = None
        self._summary_result: object | None = None
        # Nœuds de la comparaison, mis en cache par variante (tous / différences
        # seules) : une recherche ne les reconstruit pas et ne les modifie pas.
        self._nodes_cache: dict[bool, list[_Node]] = {}
        self._nodes_cmp: eng.Comparison | None = None
        self._roots: list[_Node] = []
        # La vue masquée n'est construite qu'au moment où elle devient active.
        self._face_built = False
        self._pending_kind: dict | None = None
        self._pending_face: dict | None = None
        self._pre_search_kind: tuple[set[str], set[tuple[str, str]]] | None = None
        self._pre_search_face: tuple[set[str], set[str]] | None = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(10)

        # ── En-tête des deux sources ──
        self.sources = QFrame()
        self.sources.setObjectName("ScopeSources")
        sources_lay = QVBoxLayout(self.sources)
        sources_lay.setContentsMargins(14, 10, 14, 10)
        sources_lay.setSpacing(8)
        sources_row = QHBoxLayout()
        sources_row.setSpacing(12)
        self.mother = _SourcePanel(QCoreApplication.translate("ScopeTree", "Mère · référence"), "muted")
        self.daughter = _SourcePanel(QCoreApplication.translate("ScopeTree", "Fille · copie"), "muted")
        self._arrow = QLabel()
        self._arrow.setAlignment(Qt.AlignmentFlag.AlignCenter)
        sources_row.addWidget(self.mother, 1)
        sources_row.addWidget(self._arrow)
        sources_row.addWidget(self.daughter, 1)
        sources_lay.addLayout(sources_row)
        self.gap = StatusChip("", "neutre")
        self.gap.setToolTip(QCoreApplication.translate(
            "ScopeTree", "Écart global calculé comme fille − mère.\nUn nombre négatif signale des "
            "éléments manquants dans la fille."))
        self.gap.hide()
        gap_row = QHBoxLayout()
        gap_row.addStretch(1)
        gap_row.addWidget(self.gap)
        gap_row.addStretch(1)
        # Le résumé s'étire en plein écran : les deux sources restent en haut,
        # alignées sur le titre des filtres, et l'écart global descend au bas de
        # la zone au lieu de flotter au milieu d'un vide.
        sources_lay.addStretch(1)
        sources_lay.addLayout(gap_row)

        # Le résumé mère/fille peut être déplacé à côté de la barre d'actions en
        # plein écran ; hors de ce mode, il reste au-dessus de l'arbre.
        self.header_area = QWidget()
        header_row = QHBoxLayout(self.header_area)
        header_row.setContentsMargins(0, 0, 0, 0)
        header_row.setSpacing(10)
        header_row.addWidget(self.sources, 1)
        outer.addWidget(self.header_area)

        # ── Bandeau des états et des outils ──
        self.stats = QWidget()
        stats_lay = QHBoxLayout(self.stats)
        stats_lay.setContentsMargins(2, 0, 2, 0)
        stats_lay.setSpacing(6)
        self.chip_equal = StatusChip("", "neutre")
        self.chip_diff = StatusChip("", "neutre")
        self.chip_absent = StatusChip("", "neutre")
        self.chip_files = StatusChip("", "neutre")
        self.chip_equal.setToolTip(QCoreApplication.translate("ScopeTree", "Dossiers présents des deux côtés, sans écart détecté."))
        self.chip_diff.setToolTip(QCoreApplication.translate("ScopeTree", "Dossiers présents des deux côtés, mais différents."))
        self.chip_absent.setToolTip(QCoreApplication.translate("ScopeTree", "Dossiers présents dans un seul des deux dossiers."))
        self.chip_files.setToolTip(QCoreApplication.translate(
            "ScopeTree", "Fichiers dont le contenu manque, diffère ou n'a pas pu être vérifié. "
            "Les fichiers identiques renommés ne sont pas comptés."))
        for chip in (self.chip_equal, self.chip_diff, self.chip_absent, self.chip_files):
            stats_lay.addWidget(chip)
        stats_lay.addStretch(1)
        # Les deux axes d'affichage (disposition et style) sont pilotés par ScopeWindow.
        self.btn_previous = self._nav_button("arrow-left", QCoreApplication.translate("ScopeTree", "Différence précédente (Maj+F7)"),
                                             self.select_previous_difference)
        self.btn_next = self._nav_button("arrow-right", QCoreApplication.translate("ScopeTree", "Différence suivante (F7)"),
                                         self.select_next_difference)
        stats_lay.addWidget(self.btn_previous)
        stats_lay.addWidget(self.btn_next)
        stats_lay.addSpacing(6)
        self.btn_expand = QPushButton(QCoreApplication.translate("ScopeTree", "Tout déplier"))
        self.btn_expand.setProperty("kind", "secondary")
        self.btn_expand.setToolTip(QCoreApplication.translate("ScopeTree", "Déplier tous les dossiers de l'arbre."))
        self.btn_expand.clicked.connect(self.expand_all)
        self.btn_collapse = QPushButton(QCoreApplication.translate("ScopeTree", "Tout replier"))
        self.btn_collapse.setProperty("kind", "secondary")
        self.btn_collapse.setToolTip(QCoreApplication.translate("ScopeTree", "Replier tous les dossiers : seules les racines restent visibles."))
        self.btn_collapse.clicked.connect(self.collapse_all)
        stats_lay.addWidget(self.btn_expand)
        stats_lay.addWidget(self.btn_collapse)
        outer.addWidget(self.stats)

        # ── Arbre par type, arbre détaillé ou état vide ──
        self.kind_view = _KindTreeView()
        self.view = _FaceToFaceView()
        self.empty = _EmptyState()
        self.stack = QStackedWidget()
        self.stack.addWidget(self.kind_view)          # 0 : explorateur par type (vue par défaut)
        self.stack.addWidget(self.view)                # 1 : mère à gauche, fille à droite, face à face
        self.stack.addWidget(self.empty)
        outer.addWidget(self.stack, 1)
        self.setFocusProxy(self.kind_view)
        for view in (self.kind_view, self.view.left_view, self.view.right_view):
            view.fileActivated.connect(self._open_file)

        self._shortcuts = []
        for sequence, slot in (("F7", self.select_next_difference), ("Shift+F7", self.select_previous_difference)):
            shortcut = QShortcut(QKeySequence(sequence), self)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(slot)
            self._shortcuts.append(shortcut)

        connect_theme(self, self._on_theme_changed)
        self._refresh_icons()
        self._set_empty_message()
        self.sources.setVisible(False)
        self.stats.setVisible(False)
        self.stack.setCurrentWidget(self.empty)

    # ── Résumé mère/fille ────────────────────────────────────────────────────
    def release_summary(self) -> QWidget:
        """Détache le résumé pour le placer à côté des actions (plein écran)."""
        layout = self.header_area.layout()
        if layout is not None:
            layout.removeWidget(self.sources)
        self.sources.setParent(None)
        self.header_area.hide()
        return self.sources

    def restore_summary(self) -> None:
        """Remet le résumé au-dessus de l'arbre, hors du plein écran."""
        if self.sources.parent() is not self.header_area:
            self.sources.setParent(self.header_area)
        layout = self.header_area.layout()
        if layout is not None and layout.indexOf(self.sources) < 0:
            layout.addWidget(self.sources, 1)
        self.sources.show()
        self.header_area.show()

    # ── Construction d'outils ────────────────────────────────────────────────
    def add_tool_button(self, button: QPushButton) -> None:
        """Ajoute une commande à la rangée d'outils qui surplombe l'arbre."""
        layout = self.stats.layout()
        if layout is not None:
            layout.addSpacing(6)
            layout.addWidget(button)

    def _nav_button(self, icon_name: str, tooltip: str, slot) -> QPushButton:
        button = QPushButton()
        button.setProperty("kind", "secondary")
        button.setToolTip(tooltip)
        button.setAccessibleName(tooltip)
        button.setIconSize(QSize(scaled(16), scaled(16)))
        button.clicked.connect(slot)
        button.setProperty("iconName", icon_name)
        return button

    def _refresh_icons(self) -> None:
        rtl = self.layoutDirection() == Qt.LayoutDirection.RightToLeft
        swap = {"arrow-left": "arrow-right", "arrow-right": "arrow-left"}
        for button in (self.btn_previous, self.btn_next):
            name = str(button.property("iconName") or "")
            if rtl:
                name = swap.get(name, name)
            button.setIcon(icons.icon(name, "text", scaled(16)))
        self._arrow.setPixmap(icons.pixmap("arrow-left" if rtl else "arrow-right", scaled(18), "muted"))

    def changeEvent(self, event) -> None:  # noqa: N802 - API Qt
        super().changeEvent(event)
        if event.type() == QEvent.Type.LayoutDirectionChange:
            self._refresh_icons()
            for view in (self.kind_view, self.view.left_view, self.view.right_view):
                view.viewport().update()

    def set_tree_mode(self, mode: str) -> None:
        """Choisit la disposition interne de l'arbre : « kinds » ou « folders »."""
        if mode not in ("kinds", "folders") or mode == self._tree_mode:
            return
        self._tree_mode = mode
        self.setFocusProxy(self.kind_view if mode == "kinds" else self.view.left_view)
        if self._cmp is not None:
            if mode == "kinds":
                if self._pending_kind is not None or self._kind_model is None:
                    meta = self._pending_kind or self._default_meta()
                    self._build_kind_view()
                    self._apply_kind_expansion(meta)
                elif self._search_folded:
                    self.kind_view.expand_search()
            else:
                if self._pending_face is not None or not self._face_built:
                    meta = self._pending_face or self._default_meta()
                    self._build_face_view()
                    self._apply_face_expansion(meta)
                elif self._search_folded:
                    self.view.expand_search()
            if self._flat_nodes:
                self.stack.setCurrentWidget(self.kind_view if mode == "kinds" else self.view)
        self._update_stats()
        if mode == "kinds":
            self.kind_view.viewport().update()

    @staticmethod
    def _default_meta() -> dict:
        return {"expanded": set(), "categories": set(), "had_model": False,
                "default_expand": False, "restore_exact": False}


    def _toggle_tree_mode(self) -> None:
        """Compatibilité interne : bascule la disposition de l'arbre."""
        self.set_tree_mode("folders" if self._tree_mode == "kinds" else "kinds")

    def _on_theme_changed(self, _theme: str = "") -> None:
        self._refresh_icons()
        for widget in (self.mother, self.daughter, self.empty):
            widget.refresh_theme()
        for view in (self.kind_view, self.view.left_view, self.view.right_view):
            view.viewport().update()
        self.empty.detail.setFixedWidth(scaled(560))
        self.empty.detail.setMinimumHeight(
            self.empty.detail.heightForWidth(self.empty.detail.width() or scaled(560)))

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._sync_compact()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self.view.apply_columns()

    def _sync_compact(self) -> None:
        """Fenêtre basse : l'en-tête des sources est un rappel, l'arbre passe en premier."""
        if self._cmp is not None:
            self.sources.setVisible(self.height() >= scaled(270))

    # ── API ──────────────────────────────────────────────────────────────────
    def set_comparison(self, cmp: eng.Comparison | None, only_differences: bool = False, *,
                       reset_search: bool = False) -> None:
        new_comparison = cmp is not self._cmp
        expanded = self._expanded_folders()
        current = self._current_folder()
        had_model = self._cmp is not None
        kind_state = face_state = None
        if reset_search and self._cmp is not None and self._search_folded:
            expanded = self._expanded_before_search or set()
            current = self._current_before_search
            kind_state = self._pre_search_kind
            face_state = self._pre_search_face
        if reset_search:
            self._clear_search_state()
        self._cmp = cmp
        self._only_differences = bool(only_differences)
        self.sources.setVisible(cmp is not None)
        self.stats.setVisible(cmp is not None)
        self._sync_compact()
        self.mother.set_structure(cmp.a if cmp is not None else None)
        self.daughter.set_structure(cmp.b if cmp is not None else None)
        self._rebuild(expanded, current, had_model, default_expand=new_comparison,
                      kind_state=kind_state, face_state=face_state,
                      release_hidden=new_comparison)

    def _clear_search_state(self) -> None:
        self._search_text = ""
        self._search_folded = ""
        self._expanded_before_search = None
        self._current_before_search = ""
        self._kind_categories_before_search = set()
        self._face_categories_before_search = set()
        self._pre_search_kind = self._pre_search_face = None

    def discard(self) -> None:
        """Efface la comparaison sans reconstruire l'ancien arbre pour une recherche effacée."""
        self._clear_search_state()
        self.set_comparison(None, False)

    def _base_nodes(self, only_differences: bool) -> list[_Node]:
        """Arbre de nœuds de la comparaison, construit une seule fois par variante."""
        if self._cmp is None:
            return []
        if self._nodes_cmp is not self._cmp:
            self._nodes_cache = {}
            self._nodes_cmp = self._cmp
        cached = self._nodes_cache.get(only_differences)
        if cached is None:
            cached = _build_nodes(self._cmp, only_differences)
            self._nodes_cache[only_differences] = cached
        return cached

    def _build_kind_view(self) -> None:
        """Construit (ou reconstruit) le modèle de l'explorateur par type."""
        if self._cmp is None:
            return
        old = self._kind_model
        model = _KindModel(self._cmp, self._roots, self._only_differences, self,
                           needle=self._search_folded, file_rows_cache=self._file_rows_cache)
        self._kind_model = model
        self.kind_view.setModel(model)
        # Un modèle neuf laisse Qt sélectionner la première ligne : l'explorateur doit
        # s'ouvrir neutre, sans faire passer la racine pour une différence.
        self.kind_view.setCurrentIndex(QModelIndex())
        self._pending_kind = None
        if old is not None and old is not model:
            old._cmp = None
            old.deleteLater()

    def _build_face_view(self) -> None:
        """Construit (ou reconstruit) les deux modèles du face-à-face."""
        if self._cmp is None:
            return
        self.view.set_comparison(self._cmp, self._roots, self._only_differences,
                                 needle=self._search_folded,
                                 file_rows_cache=self._file_rows_cache)
        self._face_built = True
        self._pending_face = None

    def _apply_kind_expansion(self, meta: dict) -> None:
        """Applique à l'explorateur l'état de dépliage prévu par la reconstruction."""
        if not self._roots:
            return
        if self._search_folded:
            if self._tree_mode == "kinds":
                self.kind_view.expand_search(collapse=False)
            return
        if meta.get("restore_exact"):
            self.kind_view.restore_expanded(meta["expanded"], collapse=False)
            self.kind_view.restore_expanded_categories(meta["categories"])
            return
        # Une nouvelle comparaison ouvre d'emblée le chemin de ses écarts, puis
        # laisse les dossiers et familles identiques repliés. Sans écart, seuls les
        # dossiers s'ouvrent : les noms des familles se chargent au dépliage, même
        # avec l'audit du contenu, pour qu'un grand dossier reste réactif.
        opened = meta.get("default_expand") and self.kind_view.expand_differences()
        if not opened:
            if self._only_differences or not meta.get("had_model"):
                self.kind_view.expand_folders_only(collapse=False)
            else:
                self.kind_view.restore_expanded(meta["expanded"], collapse=False)
                self.kind_view.restore_expanded_categories(meta["categories"])

    def _apply_face_expansion(self, meta: dict) -> None:
        """Applique au face-à-face l'état de dépliage prévu par la reconstruction."""
        if not self._roots:
            return
        if self._search_folded:
            if self._tree_mode == "folders":
                self.view.expand_search(collapse=False)
            return
        if meta.get("restore_exact"):
            self.view.restore_expanded(meta["expanded"], collapse=False)
            self.view.restore_expanded_categories(meta["categories"])
            return
        opened = meta.get("default_expand") and self.view.expand_differences()
        if not opened:
            if self._only_differences or not meta.get("had_model") or not meta["expanded"]:
                self.view.expand_folders_only(collapse=False)
            else:
                self.view.restore_expanded(meta["expanded"], collapse=False)
                self.view.restore_expanded_categories(meta["categories"])

    def _rebuild(self, expanded: set[str] | None = None, current: str = "",
                 had_model: bool = False, restore_exact: bool = False,
                 default_expand: bool = False,
                 kind_state: tuple[set[str], set[tuple[str, str]]] | None = None,
                 face_state: tuple[set[str], set[str]] | None = None,
                 release_hidden: bool = False) -> None:
        """Reconstruit la vue active ; l'autre vue n'est construite qu'à son affichage."""
        self._nav_targets_cache = None
        self._nav_positions_cache = None
        self._file_rows_cache = {}
        old_kind = self._kind_model
        kind_had_model = (old_kind is not None
                          or bool(self._pending_kind and self._pending_kind.get("had_model")))
        face_had_model = (self._face_built
                          or bool(self._pending_face and self._pending_face.get("had_model")))
        # Les anciens modèles sont parents de ce widget : setModel() ne les détruit pas.
        # Sans cette libération, chaque recherche ou bascule laisse un modèle complet en mémoire.
        if self._cmp is None:
            self._clear_search_state()
            self._kind_model = None
            self.view.set_comparison(None, [])
            self.kind_view.setModel(None)
            self._face_built = False
            self._flat_nodes = []
            self._roots = []
            self._pending_kind = self._pending_face = None
            self._nodes_cache = {}
            self._nodes_cmp = None
            self._counts_cmp = None
            self._counts_cache = None
            self._summary_cmp = None
            self._summary_result = None
            if old_kind is not None:
                old_kind._cmp = None
                old_kind.deleteLater()
            self._search_matches, self._search_no_match = 0, False
            self._set_empty_message()
            self.stack.setCurrentWidget(self.empty)
            self._update_stats()
            return

        # La recherche couvre toute la comparaison : sinon un fichier pourtant présent
        # dans un dossier identique serait annoncé introuvable quand « Seulement les
        # différences » est coché.
        all_roots = self._base_nodes(self._only_differences and not self._search_folded)
        if self._search_folded:
            roots, matches = _filter_nodes(all_roots, self._search_folded, self._cmp)
        else:
            roots, matches = all_roots, 0
        self._roots = roots
        self._flat_nodes = list(_walk(roots))
        self._search_matches = matches
        self._search_no_match = bool(self._search_folded and all_roots and not roots)

        active = self._tree_mode
        if self._search_folded:
            # Pendant une recherche, la vue masquée retrouve l'état d'avant la
            # recherche ; quand elle deviendra visible, elle s'ouvrira elle-même sur
            # les résultats. Une seule vue est reconstruite maintenant, et les
            # captures d'état ne sont faites que si l'état d'avant manque.
            pre_k = self._pre_search_kind
            if pre_k is None:
                pre_k = (self.kind_view.expanded_folders(), self.kind_view.expanded_categories())
            pre_f = self._pre_search_face
            if pre_f is None:
                pre_f = (self.view.expanded_folders(), self.view.expanded_categories())
            kind_meta = {"expanded": pre_k[0], "categories": pre_k[1],
                         "had_model": kind_had_model, "default_expand": False,
                         "restore_exact": False}
            face_meta = {"expanded": pre_f[0], "categories": pre_f[1],
                         "had_model": face_had_model, "default_expand": False,
                         "restore_exact": False}
        elif restore_exact and expanded is not None:
            # Retour à l'état d'avant la recherche : chaque vue retrouve son propre
            # dépliage et ses familles ouvertes (pas ceux de la vue active).
            pre_k = self._pre_search_kind
            if pre_k is None:
                pre_k = (expanded, self._kind_categories_before_search)
            pre_f = self._pre_search_face
            if pre_f is None:
                face_folders = expanded if active == "folders" else self.view.expanded_folders()
                pre_f = (face_folders, self._face_categories_before_search)
            kind_meta = {"expanded": pre_k[0], "categories": pre_k[1], "had_model": True,
                         "default_expand": False, "restore_exact": True}
            face_meta = {"expanded": pre_f[0], "categories": pre_f[1], "had_model": True,
                         "default_expand": False, "restore_exact": True}
        else:
            if kind_state is not None:
                kind_expanded, kind_categories = kind_state
            elif active == "kinds" or self._kind_model is not None:
                kind_expanded = self.kind_view.expanded_folders()
                kind_categories = self.kind_view.expanded_categories()
            elif self._pending_kind is not None:
                kind_expanded = self._pending_kind["expanded"]
                kind_categories = self._pending_kind["categories"]
            else:
                kind_expanded, kind_categories = set(), set()
            if face_state is not None:
                face_expanded, face_categories = face_state
            elif active == "folders" or self._face_built:
                face_expanded = self.view.expanded_folders()
                face_categories = self.view.expanded_categories()
            elif self._pending_face is not None:
                face_expanded = self._pending_face["expanded"]
                face_categories = self._pending_face["categories"]
            else:
                face_expanded, face_categories = set(), set()
            kind_meta = {"expanded": kind_expanded, "categories": kind_categories,
                         "had_model": kind_had_model, "default_expand": default_expand,
                         "restore_exact": False}
            face_meta = {"expanded": face_expanded, "categories": face_categories,
                         "had_model": face_had_model, "default_expand": default_expand,
                         "restore_exact": False}

        if active == "kinds":
            self._build_kind_view()
            self._apply_kind_expansion(kind_meta)
            self._pending_face = face_meta
            if release_hidden and (self._face_built or self.view.left_view.model() is not None):
                self.view.set_comparison(None, [])
                self._face_built = False
        else:
            self._build_face_view()
            self._apply_face_expansion(face_meta)
            self._pending_kind = kind_meta
            if release_hidden and self._kind_model is not None:
                old_released = self._kind_model
                self._kind_model = None
                self.kind_view.setModel(None)
                old_released._cmp = None
                old_released.deleteLater()
        self._update_stats()

        if not roots:
            if self._search_no_match:
                self._set_empty_message(search_no_match=True)
            else:
                self._set_empty_message(nothing=bool(self._only_differences and not all_roots))
            self.stack.setCurrentWidget(self.empty)
            return

        self.stack.setCurrentWidget(self.kind_view if active == "kinds" else self.view)
        if current:
            if active == "kinds":
                index = self.kind_view.folder_index(current)
                if index.isValid():
                    self.kind_view.setCurrentIndex(index)
                    self.kind_view.scrollTo(index)
            else:
                self.view.select_folder(current)

    def set_search(self, text: str) -> None:
        """Filtre par nom de dossier ou de fichier et ouvre le chemin des seuls résultats."""
        raw = (text or "").strip()
        folded = _fold(raw)
        if raw == self._search_text and folded == self._search_folded:
            return
        entering = not self._search_folded and bool(folded)
        if entering and self._cmp is not None:
            self._expanded_before_search = self._expanded_folders()
            self._current_before_search = self._current_folder()
            self._kind_categories_before_search = self.kind_view.expanded_categories()
            self._face_categories_before_search = self.view.expanded_categories()
            self._pre_search_kind = (self.kind_view.expanded_folders(),
                                     self._kind_categories_before_search)
            self._pre_search_face = (self.view.expanded_folders(),
                                     self._face_categories_before_search)
        self._search_text, self._search_folded = raw, folded
        if self._cmp is None:
            return
        if not folded and self._expanded_before_search is not None:
            expanded, current = self._expanded_before_search, self._current_before_search
            self._expanded_before_search, self._current_before_search = None, ""
            self._rebuild(expanded, current, had_model=True, restore_exact=True)
            self._pre_search_kind = self._pre_search_face = None
            self._kind_categories_before_search = set()
            self._face_categories_before_search = set()
        else:
            # Garder la sélection courante si elle survit au filtre : F7 repart de là
            # au lieu de revenir au début de l'arbre à chaque frappe.
            self._rebuild(current=self._current_folder(), had_model=True)

    def search_result_count(self) -> int:
        """Nombre de dossiers dont le nom ou un fichier correspond à la recherche (hors contexte)."""
        return self._search_matches

    def search_no_match(self) -> bool:
        """Vrai si la recherche est active et ne trouve aucun dossier ni fichier dans toute la comparaison."""
        return self._search_no_match

    def row_count(self, limit: int | None = None) -> int:
        """Lignes visibles dans la vue arbre active (les types compris)."""
        if self._tree_mode == "kinds":
            return self.kind_view.row_count(limit)
        return self.view.row_count(limit)

    def has_rows(self) -> bool:
        """Vrai si la vue active porte au moins une ligne (test O(1) pour le défilement)."""
        if self._tree_mode == "kinds":
            models = (self.kind_view.model(),)
        else:
            models = (self.view.left_view.model(), self.view.right_view.model())
        return any(model is not None and model.rowCount() > 0 for model in models)

    def active_view(self) -> QWidget:
        """Vue actuellement affichée : explorateur par type ou face-à-face complet."""
        return self.kind_view if self._tree_mode == "kinds" else self.view

    def tree_mode(self) -> str:
        """Mode de la vue arbre : « kinds » (défaut) ou « folders »."""
        return self._tree_mode

    def folders(self) -> list[str]:
        """Clés des dossiers affichés, dans l'ordre de l'arbre."""
        return [node.folder for node in self._flat_nodes]

    def counts(self) -> dict[str, int]:
        """Nombre de dossiers par état, sur toute la comparaison (mis en cache par cmp)."""
        if self._cmp is None:
            return {state: 0 for state in _STATE_STYLE}
        if self._counts_cmp is not self._cmp or self._counts_cache is None:
            result = {state: 0 for state in _STATE_STYLE}
            for row in self._cmp.rows:
                state = eng.row_state(self._cmp, row)
                if state == eng.STATE_INACCESSIBLE:
                    state = eng.STATE_DIFF             # un dossier illisible compte comme différent
                result[state] = result.get(state, 0) + 1
            self._counts_cmp = self._cmp
            self._counts_cache = result
        return dict(self._counts_cache)

    def _content_summary(self) -> eng.ContentSummary | None:
        """Résumé du contenu mis en cache pour la comparaison courante."""
        cmp = self._cmp
        if cmp is None:
            self._summary_cmp = None
            self._summary_result = None
            return None
        if self._summary_cmp is not cmp or self._summary_result is None:
            self._summary_result = eng.content_summary(cmp)
            self._summary_cmp = cmp
        return self._summary_result  # type: ignore[return-value]

    def expand_all(self) -> None:
        """Déplie tous les dossiers de la vue active sans ouvrir les familles."""
        if self._tree_mode == "kinds":
            self.kind_view.expand_all_folders()
        else:
            self.view.expand_all()

    def collapse_all(self) -> None:
        if self._tree_mode == "kinds":
            self.kind_view.collapseAll()
        else:
            self.view.collapse_all()

    def select_next_difference(self) -> None:
        self._select_difference(forward=True)

    def select_previous_difference(self) -> None:
        self._select_difference(forward=False)

    # ── Interne ──────────────────────────────────────────────────────────────
    def _open_file(self, path: str) -> None:
        """Ouvre un fichier dans l'application associée, sans jamais lancer un exécutable.

        Les médias de Scope (images, vidéos, audio) et les types connus de
        :data:`OPENABLE_EXTS` s'ouvrent directement ; pour les autres, le dossier
        est affiché, comme dans Dedup et Rename (AZ-006).
        """
        original = Path(path)
        target = original.parent
        try:
            real = original.resolve(strict=True)
        except (OSError, RuntimeError):
            real = None
        if real is not None and real.is_file():
            media = eng.file_category(real.name) in (eng.FILE_KIND_IMAGES, eng.FILE_KIND_VIDEOS,
                                                     eng.FILE_KIND_AUDIO)
            if media or real.suffix.lower() in OPENABLE_EXTS:
                target = real
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(target))):
            self.file_open_failed.emit(str(target))

    def _update_gap(self) -> None:
        """Résume l'écart global sous les deux sources, hors des filtres."""
        if self._cmp is None:
            self.gap.hide()
            return
        cmp = self._cmp
        has_missing = any(r.state in (eng.STATE_ONLY_A, eng.STATE_ONLY_B) for r in cmp.rows)
        inaccessible = len(cmp.inaccessible_folders)
        level = "ok" if cmp.identical else ("err" if has_missing or inaccessible else "warn")
        dossiers = QCoreApplication.translate("ScopeTree", "dossier") if abs(cmp.folder_delta) == 1 \
            else QCoreApplication.translate("ScopeTree", "dossiers")
        fichiers = QCoreApplication.translate("ScopeTree", "fichier") if abs(cmp.file_delta) == 1 \
            else QCoreApplication.translate("ScopeTree", "fichiers")
        summary = self._content_summary()
        file_diffs = summary.different_files if cmp.compare_content and summary is not None else 0
        unverified = summary.unverified_files if cmp.compare_content and summary is not None else 0
        links = summary.links if summary is not None else 0
        link_text = _plural(links, QCoreApplication.translate("ScopeTree", "lien symbolique non vérifié"),
                            QCoreApplication.translate("ScopeTree", "liens symboliques non vérifiés")) \
            if links else ""
        if cmp.identical:
            if cmp.compare_content:
                text = (QCoreApplication.translate(
                    "ScopeTree", "Écart : 0 — aucun écart vérifié (vidéos non comparées)")
                    if cmp.has_videos
                    else QCoreApplication.translate("ScopeTree", "Écart : 0 — contenus identiques"))
            else:
                text = QCoreApplication.translate("ScopeTree", "Écart : 0 — mêmes effectifs")
        elif inaccessible:
            noun = (QCoreApplication.translate("ScopeTree", "dossier inaccessible")
                    if inaccessible == 1 else
                    QCoreApplication.translate("ScopeTree", "dossiers inaccessibles"))
            text = QCoreApplication.translate("ScopeTree", "Écart : {count} {noun}").format(
                count=inaccessible, noun=noun)
            if unverified:
                text += " · " + _plural(
                    unverified, QCoreApplication.translate("ScopeTree", "non vérifié"),
                    QCoreApplication.translate("ScopeTree", "non vérifiés"))
        elif cmp.folder_delta == 0 and cmp.file_delta == 0:
            if cmp.compare_content:
                if file_diffs and unverified == file_diffs:
                    noun = (QCoreApplication.translate("ScopeTree", "fichier non vérifié")
                            if file_diffs == 1
                            else QCoreApplication.translate("ScopeTree", "fichiers non vérifiés"))
                    text = QCoreApplication.translate("ScopeTree", "Écart : {count} {noun}").format(
                        count=file_diffs, noun=noun)
                elif file_diffs:
                    noun = (QCoreApplication.translate("ScopeTree", "fichier différent")
                            if file_diffs == 1
                            else QCoreApplication.translate("ScopeTree", "fichiers différents"))
                    text = QCoreApplication.translate("ScopeTree", "Écart : {count} {noun}").format(
                        count=file_diffs, noun=noun)
                    if unverified:
                        text += " · " + _plural(
                            unverified, QCoreApplication.translate("ScopeTree", "non vérifié"),
                            QCoreApplication.translate("ScopeTree", "non vérifiés"))
                else:
                    text = QCoreApplication.translate("ScopeTree", "Écart : répartition par type différente")
            else:
                text = QCoreApplication.translate("ScopeTree", "Écart : répartition par type différente")
        else:
            text = QCoreApplication.translate("ScopeTree", "Écart : {folders} {dossiers} · {files} {fichiers}").format(
                folders=_signed(cmp.folder_delta), dossiers=dossiers,
                files=_signed(cmp.file_delta), fichiers=fichiers)
            if unverified:
                text += " · " + _plural(
                    unverified, QCoreApplication.translate("ScopeTree", "non vérifié"),
                    QCoreApplication.translate("ScopeTree", "non vérifiés"))
        if links and "lien symbolique" not in text:
            if cmp.folder_delta == 0 and cmp.file_delta == 0 and not file_diffs:
                text = QCoreApplication.translate("ScopeTree", "Écart : {links}").format(links=link_text)
            else:
                text += " · " + link_text
        self.gap.set_state(text, level)
        self.gap.show()

    def _update_stats(self) -> None:
        stats = self.counts()
        equal, different = stats[eng.STATE_EQUAL], stats[eng.STATE_DIFF]
        absent = stats[eng.STATE_ONLY_A] + stats[eng.STATE_ONLY_B]
        content = self._cmp is not None and self._cmp.compare_content
        videos = bool(self._cmp is not None and self._cmp.has_videos)
        if content and videos:
            equal_label = _plural(equal, QCoreApplication.translate(
                "ScopeTree", "contenu vérifié identique"),
                QCoreApplication.translate("ScopeTree", "contenus vérifiés identiques"))
        elif content:
            equal_label = _plural(equal, QCoreApplication.translate("ScopeTree", "contenu identique"),
                                  QCoreApplication.translate("ScopeTree", "contenus identiques"))
        elif self._cmp is not None:
            equal_label = _plural(equal, QCoreApplication.translate("ScopeTree", "effectif identique"),
                                  QCoreApplication.translate("ScopeTree", "effectifs identiques"))
        else:
            equal_label = _plural(equal, QCoreApplication.translate("ScopeTree", "identique"),
                                  QCoreApplication.translate("ScopeTree", "identiques"))
        self.chip_equal.set_state(equal_label, "ok" if equal else "neutre")
        self.chip_diff.set_state(_plural(different, QCoreApplication.translate("ScopeTree", "différent"), QCoreApplication.translate("ScopeTree", "différents")),
                                 "warn" if different else "neutre")
        self.chip_absent.set_state(_plural(absent, QCoreApplication.translate("ScopeTree", "absent"), QCoreApplication.translate("ScopeTree", "absents")),
                                   "err" if absent else "neutre")
        summary = self._content_summary()
        files = summary.different_files if content and summary is not None else 0
        unverified = summary.unverified_files if content and summary is not None else 0
        links = summary.links if summary is not None else 0
        if content and files and unverified == files:
            chip_text = _plural(files, QCoreApplication.translate("ScopeTree", "fichier non vérifié"),
                                QCoreApplication.translate("ScopeTree", "fichiers non vérifiés"))
            level = "warn"
        elif links and not files:
            chip_text = _plural(links, QCoreApplication.translate("ScopeTree", "lien symbolique non vérifié"),
                                QCoreApplication.translate("ScopeTree", "liens symboliques non vérifiés"))
            level = "warn"
        else:
            file_label = (QCoreApplication.translate("ScopeTree", "fichier différent")
                          if files == 1 else QCoreApplication.translate("ScopeTree", "fichiers différents"))
            chip_text = f"{_num(files)} {file_label}"
            level = "err" if files else "neutre"
        self.chip_files.set_state(chip_text, level)
        self.chip_files.setVisible(content or bool(links))
        equal_tip = (QCoreApplication.translate(
            "ScopeTree",
            "Dossiers présents des deux côtés dont les fichiers vérifiés ont le même contenu ; "
            "les noms peuvent différer."
        ) if content else QCoreApplication.translate(
            "ScopeTree", "Dossiers présents des deux côtés avec les mêmes effectifs par type."))
        if content and videos:
            equal_tip += " " + QCoreApplication.translate("ScopeTree", "Les vidéos ne sont pas comparées.")
        self.chip_equal.setToolTip(equal_tip)
        diff_tip = (QCoreApplication.translate(
            "ScopeTree", "Dossiers présents des deux côtés, mais dont le contenu vérifié ou la "
                         "répartition par type diffèrent, ou dont un fichier n'a pas pu être vérifié."
        ) if content else QCoreApplication.translate(
            "ScopeTree", "Dossiers présents des deux côtés, mais avec une répartition par type différente."))
        if content and videos:
            diff_tip += " " + QCoreApplication.translate("ScopeTree", "Les vidéos ne sont pas comparées.")
        if links:
            diff_tip += " " + QCoreApplication.translate(
                "ScopeTree", "Les liens symboliques ne sont pas suivis et restent non vérifiés.")
        self.chip_diff.setToolTip(diff_tip)
        tip_files = QCoreApplication.translate(
            "ScopeTree",
            "Fichiers dont le contenu manque, diffère ou n'a pas pu être vérifié. "
            "Les fichiers identiques renommés ne sont pas comptés.")
        if content and videos:
            tip_files += "\n" + QCoreApplication.translate(
                "ScopeTree", "Les vidéos ne sont pas vérifiées : leur contenu n'entre pas dans ce total.")
        if 0 < unverified < files:
            tip_files += "\n" + _plural(
                unverified, QCoreApplication.translate("ScopeTree", "fichier non vérifié"),
                QCoreApplication.translate("ScopeTree", "fichiers non vérifiés")) + "."
        if links:
            tip_files += "\n" + _plural(
                links, QCoreApplication.translate("ScopeTree", "lien symbolique non vérifié"),
                QCoreApplication.translate("ScopeTree", "liens symboliques non vérifiés")) + "."
        self.chip_files.setToolTip(tip_files)
        visible = self._flat_nodes
        has_differences = any(
            eng.row_has_differences(self._cmp, node.row) if self._cmp is not None
            else node.row.state != eng.STATE_EQUAL
            for node in visible)
        for button in (self.btn_previous, self.btn_next):
            button.setEnabled(has_differences)
        self.btn_expand.setEnabled(bool(visible))
        self.btn_collapse.setEnabled(bool(visible))
        self._update_gap()

    def _set_empty_message(self, nothing: bool = False, search_no_match: bool = False) -> None:
        if self._cmp is None:
            self.empty.set_message(
                QCoreApplication.translate("ScopeTree", "Aucune comparaison"),
                QCoreApplication.translate("ScopeTree", "Choisissez le dossier mère et le dossier fille, puis lancez la comparaison. "
                    "Les dossiers apparaîtront ici, avec l'effectif de chaque côté et une couleur par état."))
        elif search_no_match:
            detail = QCoreApplication.translate(
                "ScopeTree", "Aucun dossier ni fichier ne correspond à « {query} ». ")
            self.empty.set_message(
                QCoreApplication.translate("ScopeTree", "Aucun résultat"),
                (detail + QCoreApplication.translate(
                    "ScopeTree", "Effacez la recherche (Échap) ou essayez un autre terme.")).format(query=self._search_text))
        elif nothing:
            if self._cmp is not None and self._cmp.compare_content:
                detail = (QCoreApplication.translate(
                    "ScopeTree", "Les deux arborescences contiennent les mêmes dossiers et les mêmes "
                                 "contenus vérifiés (vidéos non comparées).")
                    if self._cmp.has_videos else
                    QCoreApplication.translate(
                        "ScopeTree", "Les deux arborescences contiennent les mêmes dossiers et les mêmes contenus."))
            else:
                detail = QCoreApplication.translate(
                    "ScopeTree", "Les deux arborescences contiennent les mêmes dossiers et les mêmes "
                                 "effectifs par type.")
            self.empty.set_message(QCoreApplication.translate("ScopeTree", "Aucune différence"), detail)
        else:
            self.empty.set_message(QCoreApplication.translate("ScopeTree", "Arborescence vide"), QCoreApplication.translate("ScopeTree", "Les dossiers analysés ne contiennent aucun dossier."))

    def _expanded_folders(self) -> set[str]:
        if self._tree_mode == "kinds":
            return self.kind_view.expanded_folders()
        return self.view.expanded_folders()

    def _current_folder(self) -> str:
        if self._tree_mode == "kinds":
            index = self.kind_view.currentIndex()
            return str(index.data(FOLDER_ROLE) or "") if index.isValid() else ""
        return self.view.current_folder()

    def _nav_targets(self) -> list[_NavTarget]:
        """Cibles des flèches : chaque fichier en écart, ou le dossier absent d'un côté.

        Un dossier présent des deux côtés n'est pas une cible pour lui-même : ses
        fichiers différents le sont. Un dossier absent garde une seule cible, le
        dossier, et ses descendants sont ignorés pour ne pas multiplier les arrêts
        dans un sous-arbre entièrement absent.
        """
        if self._nav_targets_cache is not None:
            return self._nav_targets_cache
        if self._cmp is None or not self._flat_nodes:
            return []
        targets: list[_NavTarget] = []
        hidden: set[str] = set()
        for order, node in enumerate(self._flat_nodes):
            if node.parent is not None and node.parent.folder in hidden:
                hidden.add(node.folder)
                continue
            row = node.row
            if row.count_a is None or row.count_b is None:
                targets.append(_NavTarget(_nav_folder_key(node.folder), node.folder,
                                          node_order=order))
                hidden.add(node.folder)
                continue
            if not eng.row_has_differences(self._cmp, row):
                continue
            added = False
            for kind_row in eng.kind_rows(self._cmp, node.folder, folder_row=row):
                if kind_row.state == eng.STATE_EQUAL:
                    continue
                for file_row in _visible_file_rows(self._cmp, node.folder, kind_row.kind,
                                                   True, "", cache=self._file_rows_cache):
                    if file_row.state == eng.STATE_EQUAL:
                        continue
                    if self._search_folded and not _file_row_matches(file_row, self._search_folded):
                        continue
                    targets.append(_NavTarget(
                        _nav_file_key(node.folder, kind_row.kind, file_row.name),
                        node.folder, kind_row.kind, order))
                    added = True
            if not added and not self._search_folded:
                # Effectifs différents sans nom de fichier à cibler : le dossier
                # reste la seule cible possible (structures sans familles, par ex.).
                targets.append(_NavTarget(_nav_folder_key(node.folder), node.folder,
                                          node_order=order))
        self._nav_targets_cache = targets
        self._nav_positions_cache = {target.key: position for position, target in enumerate(targets)}
        return targets

    def _current_nav_key(self) -> str:
        """Identité de la ligne courante, indépendante du côté mère/fille."""
        if self._tree_mode == "kinds":
            index = self.kind_view.currentIndex()
            return str(index.data(NAV_KEY_ROLE) or "") if index.isValid() else ""
        right_focus = (self.view.right_view.hasFocus()
                       or self.view.right_view.viewport().hasFocus())
        views = ((self.view.right_view, self.view.left_view) if right_focus
                 else (self.view.left_view, self.view.right_view))
        for view in views:
            index = view.currentIndex()
            if index.isValid() and index.data(NAV_KEY_ROLE):
                return str(index.data(NAV_KEY_ROLE))
        return ""

    def _current_nav_folder(self) -> str:
        """Dossier de la vue qui a le focus, pour repartir du bon endroit dans l'arbre."""
        if self._tree_mode == "kinds":
            return self._current_folder()
        right_focus = (self.view.right_view.hasFocus()
                       or self.view.right_view.viewport().hasFocus())
        if right_focus:
            index = self.view.right_view.currentIndex()
            folder = str(index.data(FOLDER_ROLE) or "") if index.isValid() else ""
            if folder:
                return folder
        return self.view.current_folder()

    def _current_nav_node_order(self) -> int | None:
        folder = self._current_nav_folder()
        if not folder or not self._flat_nodes:
            return None
        for order, node in enumerate(self._flat_nodes):
            if node.folder == folder:
                return order
        return None

    def _reveal_nav_target(self, target: _NavTarget) -> None:
        """Déplie le chemin et sélectionne le fichier ou le dossier cible."""
        if self._tree_mode == "kinds":
            self.kind_view.expand_folder_path(target.folder)
            if target.kind is None:
                index = self.kind_view.folder_index(target.folder)
                if index.isValid():
                    self.kind_view.setCurrentIndex(index)
                    self.kind_view.scrollTo(index, QAbstractItemView.ScrollHint.PositionAtCenter)
                    self.kind_view.setFocus(Qt.FocusReason.OtherFocusReason)
                return
            self.kind_view.expand_category(target.folder, target.kind)
            if self.kind_view.select_nav_key(target.key):
                return
            index = self.kind_view.folder_index(target.folder)
            if index.isValid():
                self.kind_view.setCurrentIndex(index)
                self.kind_view.scrollTo(index, QAbstractItemView.ScrollHint.PositionAtCenter)
                self.kind_view.setFocus(Qt.FocusReason.OtherFocusReason)
            return

        self.view.expand_folder_path(target.folder)
        if target.kind is None:
            self.view.select_folder(target.folder)
            left = self.view.left_view.folder_index(target.folder)
            if left.isValid():
                self.view.left_view.scrollTo(left, QAbstractItemView.ScrollHint.PositionAtCenter)
            self.view.left_view.setFocus(Qt.FocusReason.OtherFocusReason)
            return
        self.view.expand_category(target.folder, target.kind)
        if self.view.select_nav_key(target.key):
            return
        self.view.select_folder(target.folder)
        left = self.view.left_view.folder_index(target.folder)
        if left.isValid():
            self.view.left_view.scrollTo(left, QAbstractItemView.ScrollHint.PositionAtCenter)
        self.view.left_view.setFocus(Qt.FocusReason.OtherFocusReason)

    def _select_difference(self, forward: bool) -> None:
        targets = self._nav_targets()
        if not targets:
            return
        key = self._current_nav_key()
        positions = self._nav_positions_cache
        if positions is not None:
            position = positions.get(key)
        else:
            position = next((i for i, target in enumerate(targets) if target.key == key), None)
        if position is not None:
            index = position + 1 if forward else position - 1
        else:
            order = self._current_nav_node_order()
            if order is None:
                index = 0 if forward else len(targets) - 1
            elif forward:
                index = next((i for i, target in enumerate(targets)
                              if target.node_order >= order), -1)
            else:
                index = next((i for i in range(len(targets) - 1, -1, -1)
                              if targets[i].node_order <= order), -1)
        if not 0 <= index < len(targets):
            return
        self._reveal_nav_target(targets[index])
