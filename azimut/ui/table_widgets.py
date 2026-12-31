"""Tableau réutilisable d'Azimut : colonnes, modèle de lignes et vue triable."""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import (
    QAbstractTableModel,
    QCoreApplication,
    QEvent,
    QModelIndex,
    QObject,
    QPoint,
    QRect,
    QRectF,
    QSortFilterProxyModel,
    Qt,
    Signal,
)
from PySide6.QtGui import QBrush, QColor, QFontMetrics, QKeyEvent, QPainter, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QHeaderView,
    QLabel,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableView,
    QWidget,
)

from azimut.ui import icons, neumorphism as neu
from azimut.ui.widget_common import plain_tooltip
from azimut.ui.selection import attach_row_marker, paint_row_markers
from azimut.ui.theme import connect_theme, hover_veil, scaled, token
from azimut.ui.widget_common import _themed


@dataclass
class Column:
    key: str
    title: str
    width: int = 120
    stretch: bool = False
    align: str = "left"                         # "left" | "center" | "right"
    min_width: int = 0                          # largeur minimale lisible, à 100 % (0 : en-tête seul)


_ALIGN = {
    "left": Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
    "center": Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter,
    "right": Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
}


class RowTableModel(QAbstractTableModel):
    """Modèle de lignes (dict {clé de colonne: valeur}).

    « _tag » colore la ligne, « _sort_<clé> » fournit la valeur brute de tri,
    « _icon_<clé> » / « _icon_token_<clé> » dessinent une icône éventuellement colorée
    et « _fg_<clé> » colore une cellule précise.
    """

    def __init__(self, columns: list[Column], parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._columns = list(columns)
        self._rows: list[dict] = []

    # ── API ──────────────────────────────────────────────────────────────────
    def set_rows(self, rows: list[dict]) -> None:
        self.beginResetModel()
        self._rows = [dict(r) for r in rows]
        self.endResetModel()

    def rows(self) -> list[dict]:
        return list(self._rows)

    def append_row(self, row: dict) -> int:
        index = len(self._rows)
        self.beginInsertRows(QModelIndex(), index, index)
        self._rows.append(dict(row))
        self.endInsertRows()
        return index

    def update_row(self, index: int, **values: Any) -> None:
        if not 0 <= index < len(self._rows):
            raise IndexError(f"Ligne inexistante : {index}")
        self._rows[index].update(values)
        if self._columns:
            self.dataChanged.emit(self.index(index, 0), self.index(index, len(self._columns) - 1))

    def clear(self) -> None:
        self.beginResetModel()
        self._rows = []
        self.endResetModel()

    def refresh_colors(self) -> None:
        """Notifie la vue que les couleurs de fond doivent être relues (changement de thème)."""
        if self._rows and self._columns:
            self.dataChanged.emit(self.index(0, 0),
                                  self.index(len(self._rows) - 1, len(self._columns) - 1),
                                  [Qt.ItemDataRole.BackgroundRole])

    # ── QAbstractTableModel ──────────────────────────────────────────────────
    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._columns)

    def headerData(self, section: int, orientation: Qt.Orientation,
                   role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if role == Qt.ItemDataRole.DisplayRole or (
                role == Qt.ItemDataRole.ToolTipRole and orientation == Qt.Orientation.Horizontal):
            if orientation == Qt.Orientation.Horizontal and 0 <= section < len(self._columns):
                # Le titre complet reste lisible en infobulle quand la colonne est
                # resserrée et que son en-tête est ellipsé ; le texte y reste littéral.
                title = self._columns[section].title
                return plain_tooltip(str(title)) if role == Qt.ItemDataRole.ToolTipRole else title
            if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Vertical:
                return section + 1
        return None

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or not (0 <= index.row() < len(self._rows)) \
                or not (0 <= index.column() < len(self._columns)):
            return None
        row = self._rows[index.row()]
        col = self._columns[index.column()]
        value = row.get(col.key)
        if role == Qt.ItemDataRole.DisplayRole:
            return "" if value is None else str(value)
        if role == Qt.ItemDataRole.ToolTipRole:
            tip = row.get(f"_tip_{col.key}", value)
            return "" if tip is None else plain_tooltip(str(tip))
        if role == Qt.ItemDataRole.UserRole:         # valeur brute : tri numérique correct
            raw = row.get(f"_sort_{col.key}", value)
            if raw is None:
                return ""
            if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                return raw
            return str(raw)
        if role == Qt.ItemDataRole.DecorationRole:   # icône de cellule : clé « _icon_<colonne> » = nom d'icône
            name = row.get(f"_icon_{col.key}")
            token_name = str(row.get(f"_icon_token_{col.key}", "text"))
            return icons.icon(str(name), token_name, 16) if name else None
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return _ALIGN.get(col.align, _ALIGN["left"])
        if role == Qt.ItemDataRole.ForegroundRole:
            color = row.get(f"_fg_{col.key}", row.get("_fg"))
            return QBrush(QColor(_themed(str(color)))) if color else None
        if role == Qt.ItemDataRole.BackgroundRole:
            tag = row.get("_tag")
            if tag in ("ok", "warn", "err", "info"):
                return QBrush(QColor(token(f"{tag}_bg")))
            return None
        return None

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        return Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable


class _ColoredRowDelegate(QStyledItemDelegate):
    """Garde le fond et le texte d'origine d'une ligne sélectionnée ou survolée."""

    @staticmethod
    def _row_background(index) -> QBrush:
        """Fond sémantique de la ligne, ou bande alternée quand elle n'en a pas."""
        background = index.data(Qt.ItemDataRole.BackgroundRole)
        if isinstance(background, QBrush) and background.style() != Qt.BrushStyle.NoBrush:
            return background
        # Qt perd la bande alternee d'une ligne selectionnee et la repeint
        # avec le fond de base, plus clair. On repose la couleur de la ligne.
        if neu.is_active():
            tok = neu.tokens()
            return QBrush(QColor(tok["neu_base" if index.row() % 2 else "neu_inset"]))
        return QBrush(QColor(token("surface_alt" if index.row() % 2 else "surface")))

    def paint(self, painter, option, index) -> None:  # noqa: N802 - API Qt
        if option.state & QStyle.StateFlag.State_Selected:
            painter.fillRect(option.rect, self._row_background(index))
            foreground = index.data(Qt.ItemDataRole.ForegroundRole)
            if isinstance(foreground, QBrush):
                option.palette.setBrush(QPalette.ColorRole.Text, foreground)
                option.palette.setBrush(QPalette.ColorRole.HighlightedText, foreground)
            quiet = QStyleOptionViewItem(option)
            quiet.state &= ~(QStyle.StateFlag.State_Selected
                             | QStyle.StateFlag.State_MouseOver)
            super().paint(painter, quiet, index)
            return
        if option.state & QStyle.StateFlag.State_MouseOver:
            # La règle de survol de DataTable est transparente (la vue peint sa
            # pastille sur toute la ligne) : sans reposer le fond de la ligne, la
            # cellule survolée retomberait sur le fond de la vue et perdrait sa
            # couleur verte, rouge ou ambre.
            painter.fillRect(option.rect, self._row_background(index))
        super().paint(painter, option, index)


class DataTable(QTableView):
    """Tableau triable, à sélection étendue ; tous les indices exposés sont ceux du modèle source."""

    rowActivated = Signal(int)
    selectionRowsChanged = Signal(list)

    data_model: RowTableModel

    # Pastille de survol : même retrait et même arrondi qu'un choix de menu déroulant.
    HOVER_INSET = 5
    HOVER_RADIUS = 6

    def __init__(self, columns: list[Column], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("DataTable")
        self.data_model = RowTableModel(columns, self)
        self._columns = list(columns)
        self._proxy = QSortFilterProxyModel(self)
        self._proxy.setSourceModel(self.data_model)
        self._proxy.setSortRole(Qt.ItemDataRole.UserRole)
        self._proxy.setFilterCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self._proxy.setFilterKeyColumn(-1)             # toutes les colonnes
        self.setModel(self._proxy)
        self.setItemDelegate(_ColoredRowDelegate(self))
        attach_row_marker(self)

        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setAlternatingRowColors(True)
        self.setShowGrid(False)
        self.setWordWrap(False)
        self.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.verticalHeader().setVisible(False)
        self.verticalHeader().setDefaultSectionSize(scaled(28))

        header = self.horizontalHeader()
        header.setStretchLastSection(False)
        # Une colonne peut descendre jusqu'à 28 px : de quoi faire tenir toutes les
        # colonnes d'un tableau étroit sans barre de défilement horizontale. Cette
        # largeur et la hauteur des lignes suivent le zoom, sinon le texte de 150 %
        # restait tassé dans une grille de 100 %.
        header.setMinimumSectionSize(max(28, scaled(28)))
        header.setTextElideMode(Qt.TextElideMode.ElideRight)        # en-tête tronqué avec « … »
        header.setSortIndicator(-1, Qt.SortOrder.AscendingOrder)   # pas de tri initial
        # Toutes les colonnes sont pilotées par `_fit_columns` : le mode Stretch de Qt
        # ignorait les largeurs calculées et laissait la 1re colonne s'effondrer.
        for i, col in enumerate(columns):
            header.setSectionResizeMode(i, QHeaderView.ResizeMode.Interactive)
            self.setColumnWidth(i, scaled(col.width))
        self.setSortingEnabled(True)

        self.selectionModel().selectionChanged.connect(
            lambda *_: self.selectionRowsChanged.emit(self.selected_rows()))
        self.doubleClicked.connect(self._on_double_clicked)
        self._hover_row = -1
        self._hover_pos: QPoint | None = None
        self.data_model.modelReset.connect(self._sync_hover)
        self._proxy.layoutChanged.connect(self._sync_hover)
        for bar in (self.verticalScrollBar(), self.horizontalScrollBar()):
            bar.valueChanged.connect(self._sync_hover)
        connect_theme(self, self._on_theme_changed)

        self._empty_text = QCoreApplication.translate("Widgets", "Aucun élément")
        self._empty_label = QLabel(self.viewport())
        self._empty_label.setObjectName("EmptyState")
        self._empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_label.setWordWrap(True)
        self._empty_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._empty_label.setText(self._empty_text)
        self._empty_label.hide()
        for sig in (self.data_model.modelReset, self.data_model.rowsInserted,
                    self.data_model.rowsRemoved, self._proxy.layoutChanged):
            sig.connect(self._sync_empty_state)
        self._fit_columns()

    # ── API ──────────────────────────────────────────────────────────────────
    def selected_rows(self) -> list[int]:
        """Indices (modèle source, croissants) des lignes sélectionnées, quel que soit le tri."""
        sel = self.selectionModel()
        if sel is None:
            return []
        return sorted({self._proxy.mapToSource(i).row() for i in sel.selectedRows()})

    def set_filter_text(self, text: str) -> None:
        self._proxy.setFilterFixedString(text)
        self._sync_empty_state()

    def set_empty_text(self, text: str) -> None:
        """Texte affiché au centre quand le tableau n'a aucune ligne."""
        self._empty_text = text or ""
        self._empty_label.setText(self._empty_text)
        self._sync_empty_state()

    # ── Survol ────────────────────────────────────────────────────────────────
    def hovered_row(self) -> int:
        """Ligne affichée sous la souris, ou -1 hors des lignes."""
        return self._hover_row

    def _set_hover_row(self, row: int) -> None:
        if row == self._hover_row:
            return
        previous, self._hover_row = self._hover_row, row
        for candidate in (previous, row):
            if 0 <= candidate < self._proxy.rowCount():
                rect = self.visualRect(self._proxy.index(candidate, 0))
                if rect.isValid():
                    self.viewport().update(
                        QRect(0, rect.y(), self.viewport().width(), rect.height()))

    def _reset_hover(self, *_args: object) -> None:
        self._hover_pos = None
        self._set_hover_row(-1)

    def _sync_hover(self, *_args: object) -> None:
        if self._hover_pos is None:
            return
        index = self.indexAt(self._hover_pos)
        self._set_hover_row(index.row() if index.isValid() else -1)

    # ── Mise en page ──────────────────────────────────────────────────────────
    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        self._paint_hover_pill(event)
        paint_row_markers(self, event)

    def _paint_hover_pill(self, event) -> None:
        """Pastille arrondie sur toute la ligne survolée, par-dessus la surface native.

        Le voile translucide laisse lire la couleur d'état ; la ligne choisie n'en
        reçoit pas (sa marque orange suffit). Le texte reste celui peint par Qt.
        """
        row = self._hover_row
        if row < 0 or row >= self._proxy.rowCount():
            return
        selection = self.selectionModel()
        if selection is not None and selection.isSelected(self._proxy.index(row, 0)):
            return
        rect = self.visualRect(self._proxy.index(row, 0))
        if not rect.isValid() or not rect.intersects(event.rect()):
            return
        inset_x, inset_y = scaled(self.HOVER_INSET), scaled(1)
        pill = QRectF(0, rect.y(), self.viewport().width(), rect.height()).adjusted(
            inset_x, inset_y, -inset_x, -inset_y)
        if pill.width() <= 0 or pill.height() <= 0:
            return
        painter = QPainter(self.viewport())
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setClipRect(event.rect())
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(hover_veil()))
        radius = scaled(self.HOVER_RADIUS)
        painter.drawRoundedRect(pill, radius, radius)
        painter.end()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if not hasattr(self, "_empty_label"):       # événement reçu pendant la construction
            return
        self._fit_columns()
        self._sync_empty_state()

    def viewportEvent(self, event) -> bool:  # noqa: N802 - API Qt
        """Recale les colonnes quand le viewport change de largeur sans la table.

        L'apparition d'une barre, un changement de marge ou de style peut rétrécir la
        zone visible d'un ou plusieurs pixels sans déclencher ``resizeEvent`` sur la
        table : les largeurs calculées pour l'ancienne largeur laissaient alors une
        barre horizontale de 1 px.
        """
        result = super().viewportEvent(event)
        if event.type() == QEvent.Type.Leave and hasattr(self, "_hover_row"):
            self._reset_hover()
        if event.type() == QEvent.Type.Resize and hasattr(self, "_empty_label"):
            self._fit_columns()
            self._sync_empty_state()
        return result

    def _sync_empty_state(self, *_args: object) -> None:
        """Affiche le texte d'attente tant que la vue est vide (filtre compris)."""
        empty = self._proxy.rowCount() == 0
        self._empty_label.setVisible(empty and bool(self._empty_text))
        if empty:
            self._empty_label.setGeometry(self.viewport().rect())
            self._empty_label.raise_()

    def _fit_columns(self) -> None:
        """Répartit la largeur disponible sans jamais réduire les en-têtes à « … ».

        Les largeurs déclarées servent de proportions ; la colonne marquée `stretch`
        absorbe le surplus. Quand la largeur manque, les colonnes se resserrent tant que
        leurs en-têtes entiers tiennent ; au-delà, elles gardent une largeur lisible et
        une barre horizontale apparaît dans le tableau.
        """
        model = self.model()
        if model is None or model.columnCount() == 0:
            return
        available = self.viewport().width()
        if available <= 0:
            return
        header = self.horizontalHeader()
        minimum = max(1, header.minimumSectionSize())
        count = model.columnCount()
        # Les largeurs déclarées sont des largeurs de référence à 100 % : elles suivent
        # le zoom comme le reste de la grille. Les en-têtes, eux, ont aussi besoin de
        # leur padding horizontal ($p8 de chaque côté) pour ne pas finir en « Réus… ».
        bases = [max(minimum, scaled(self._columns[i].width)) for i in range(count)]
        metrics = header.fontMetrics()
        # La police des en-têtes suit déjà le zoom (app.setFont) : mesurer le texte
        # avec ses métriques réelles évite de doubler l'échelle à 125–150 %, où la
        # colonne « Date de prise de vue » devenait deux fois plus large que son texte.
        # Si une plateforme ne transmet pas le zoom à l'en-tête, la police de
        # l'application sert de repli (elle est toujours mise à l'échelle par le thème).
        app_metrics = QFontMetrics(QApplication.font())
        floors = []
        for i in range(count):
            text = self._proxy.headerData(i, Qt.Orientation.Horizontal,
                                          Qt.ItemDataRole.DisplayRole)
            if text:
                label = str(text)
                advance = max(metrics.horizontalAdvance(label), app_metrics.horizontalAdvance(label))
                needed = math.ceil(advance)
            else:
                needed = 0
            floor = max(minimum, needed + 2 * scaled(8))
            min_width = int(self._columns[i].min_width or 0)
            if min_width > 0:
                floor = max(floor, scaled(min_width))
            floors.append(floor)
        preferred = [max(base, floor) for base, floor in zip(bases, floors, strict=False)]
        total = sum(preferred)
        if total <= available:
            widths = preferred
            stretch = [i for i in range(count) if self._columns[i].stretch]
            if stretch:
                share, remainder = divmod(available - total, len(stretch))
                for i in stretch:
                    widths[i] += share
                widths[stretch[-1]] += remainder
            else:
                widths[-1] += available - total
        else:
            # Rétrécissement : chaque colonne garde d'abord de quoi lire son en-tête,
            # le reste est réparti au prorata des largeurs déclarées. Si les en-têtes
            # ne tiennent plus, un défilement horizontal apparaît plutôt que de les
            # couper au milieu d'un mot.
            extra = available - sum(floors)
            if extra > 0:
                widths = [floor + int(extra * base / total)
                          for floor, base in zip(floors, bases, strict=False)]
                widths[-1] += available - sum(widths)
            else:
                # Même les en-têtes entiers ne tiennent pas : ils gardent leur largeur
                # lisible et la vue ajoute une barre horizontale. Les réduire encore
                # transformait chaque titre en « … » (Tags et Rename à 150 %).
                widths = floors
        for i, width in enumerate(widths):
            if self.columnWidth(i) != width:
                self.setColumnWidth(i, width)

    # ── Interne ──────────────────────────────────────────────────────────────
    def _on_double_clicked(self, index: QModelIndex) -> None:
        if index.isValid():
            self.rowActivated.emit(self._proxy.mapToSource(index).row())

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 - API Qt
        super().mouseMoveEvent(event)
        self._hover_pos = event.position().toPoint()
        self._sync_hover()

    def leaveEvent(self, event) -> None:  # noqa: N802 - API Qt
        if hasattr(self, "_hover_row"):
            self._reset_hover()
        super().leaveEvent(event)

    def hideEvent(self, event) -> None:  # noqa: N802 - API Qt
        if hasattr(self, "_hover_row"):
            self._reset_hover()
        super().hideEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            current = self.currentIndex()
            if current.isValid():
                self.rowActivated.emit(self._proxy.mapToSource(current).row())
                event.accept()
                return
        super().keyPressEvent(event)

    def _on_theme_changed(self, _theme: str) -> None:
        self.data_model.refresh_colors()
        self.verticalHeader().setDefaultSectionSize(scaled(28))
        self.horizontalHeader().setMinimumSectionSize(max(28, scaled(28)))
        self._fit_columns()
        self._sync_hover()                     # les lignes ont changé de hauteur au zoom
        self.viewport().update()
