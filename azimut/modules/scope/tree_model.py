"""Modèles, nœuds et délégués de l'arborescence Scope (sans vues)."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator
from PySide6.QtCore import QAbstractItemModel, QCoreApplication, QModelIndex, QPoint, QRect, QRectF, QSize, QT_TRANSLATE_NOOP, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QStandardItem, QStandardItemModel
from PySide6.QtWidgets import QAbstractItemView, QStyledItemDelegate, QStyleOptionViewItem, QTreeView, QWidget
from azimut.modules.scope import engine as eng
from azimut.ui import icons
from azimut.ui.fonts import ui_font
from azimut.ui.selection import attach_row_marker, paint_row_markers
from azimut.ui.theme import ThemeManager, connect_theme, scaled, token
from azimut.ui.widgets import plain_tooltip

def _signed(value: int) -> str:
    """Écart signé avec le vrai signe moins typographique."""
    return ("+" if value > 0 else "−") + str(abs(value)) if value else "0"


COL_NAME, COL_A, COL_B, COL_DELTA, COL_STATE = range(5)
STATE_ROLE = int(Qt.ItemDataRole.UserRole) + 1
FOLDER_ROLE = int(Qt.ItemDataRole.UserRole) + 2
IS_FOLDER_ROLE = int(Qt.ItemDataRole.UserRole) + 3
KIND_ROLE = int(Qt.ItemDataRole.UserRole) + 4
COUNTS_ROLE = int(Qt.ItemDataRole.UserRole) + 5
PRESENT_ROLE = int(Qt.ItemDataRole.UserRole) + 6
COUNT_ROLE = int(Qt.ItemDataRole.UserRole) + 7
IS_CATEGORY_ROLE = int(Qt.ItemDataRole.UserRole) + 8
FILE_ROLE = int(Qt.ItemDataRole.UserRole) + 9
ITEM_KEY_ROLE = int(Qt.ItemDataRole.UserRole) + 10
# Un écart de contenu n'est réellement vérifié que si l'audit est actif : sans lui,
# les noms restent listés pour inspection, mais aucune différence n'est affirmée.
AUDITED_ROLE = int(Qt.ItemDataRole.UserRole) + 11
# Les fichiers d'une famille ne sont construits qu'à son ouverture : un grand
# dossier reste réactif tant que l'utilisateur n'a pas demandé les noms.
FILES_LOADED_ROLE = int(Qt.ItemDataRole.UserRole) + 12
PLACEHOLDER_ROLE = int(Qt.ItemDataRole.UserRole) + 13
# Chemin absolu de la copie à ouvrir au double-clic, absent d'un dossier ou d'une
# famille. Dans la vue mélangée, la copie de la mère est préférée.
FILE_PATH_ROLE = int(Qt.ItemDataRole.UserRole) + 14
# Identité logique d'un dossier, d'une famille ou d'un fichier, indépendante du côté
# mère/fille : elle permet de suivre le même fichier dans les deux vues.
NAV_KEY_ROLE = int(Qt.ItemDataRole.UserRole) + 15
DisplayRole = Qt.ItemDataRole.DisplayRole

_STATE_STYLE = {
    eng.STATE_EQUAL: ("ok_bg", "ok_txt", "check"),
    eng.STATE_DIFF: ("warn_bg", "warn_txt", "alert-triangle"),
    eng.STATE_ONLY_A: ("err_bg", "err_txt", "cross"),
    eng.STATE_ONLY_B: ("err_bg", "err_txt", "cross"),
}
# Libellés marqués pour l'extraction ; la traduction se fait à l'affichage, une fois la langue
# installée (un appel translate() au chargement du module figerait la langue de l'import).
_STATE_HINT = {
    eng.STATE_EQUAL: QT_TRANSLATE_NOOP("ScopeTree", "Aucun écart d'effectif, de type ou de contenu détecté."),
    eng.STATE_DIFF: QT_TRANSLATE_NOOP("ScopeTree", "Les effectifs, la répartition par type ou le contenu diffèrent."),
    eng.STATE_ONLY_A: QT_TRANSLATE_NOOP("ScopeTree", "Ce dossier existe dans la mère, mais pas dans la fille."),
    eng.STATE_ONLY_B: QT_TRANSLATE_NOOP("ScopeTree", "Ce dossier existe dans la fille, mais pas dans la mère."),
    eng.STATE_INACCESSIBLE: QT_TRANSLATE_NOOP(
        "ScopeTree", "Ce dossier existe mais n'a pas pu être lu : son contenu n'est pas vérifié."),
}
_STATE_TEXT = {
    eng.STATE_EQUAL: QT_TRANSLATE_NOOP("ScopeTree", "Identique"),
    eng.STATE_DIFF: QT_TRANSLATE_NOOP("ScopeTree", "Différent"),
    eng.STATE_ONLY_A: QT_TRANSLATE_NOOP("ScopeTree", "Absent de la fille"),
    eng.STATE_ONLY_B: QT_TRANSLATE_NOOP("ScopeTree", "Absent de la mère"),
    eng.STATE_INACCESSIBLE: QT_TRANSLATE_NOOP("ScopeTree", "Inaccessible"),
}
# Les libellés existent déjà dans ScopeWindow : les réutiliser garde les catalogues à jour.
_KIND_META = {
    eng.FILE_KIND_IMAGES: ("Images", "gallery"),
    eng.FILE_KIND_VIDEOS: ("Vidéos", "play"),
    eng.FILE_KIND_AUDIO: ("Audio", "volume"),
    eng.FILE_KIND_DOCUMENTS: ("Documents et code", "paper"),
    eng.FILE_KIND_OTHER: ("Autres fichiers", "archive"),
}


def _kind_label(kind: str) -> str:
    source, _icon = _KIND_META.get(kind, (kind, "placeholder"))
    return QCoreApplication.translate("ScopeWindow", source)


def _kind_icon(kind: str) -> str:
    return _KIND_META.get(kind, (kind, "placeholder"))[1]


def _num(value: int) -> str:
    """Nombre lisible : espace fine insécable comme séparateur de milliers."""
    return f"{value:,}".replace(",", "\u202f")


def _fold(text: str) -> str:
    """Minuscules sans accents, pour comparer et trier les noms de dossiers."""
    base = unicodedata.normalize("NFKD", text)
    return "".join(char for char in base if not unicodedata.combining(char)).lower()


def _sort_key(name: str) -> tuple:
    """Tri naturel et insensible aux accents : « Été » avant « Hiver », « Jour 2 » avant « Jour 10 »."""
    return tuple((1, int(part)) if part.isdigit() else (0, part)
                 for part in re.split(r"(\d+)", _fold(name)) if part)


def _plural(n: int, singular: str, plural: str) -> str:
    return f"{_num(n)} {singular if n == 1 else plural}"


def _folders(n: int) -> str:
    return _plural(n, QCoreApplication.translate("ScopeTree", "sous-dossier"), QCoreApplication.translate("ScopeTree", "sous-dossiers"))


def _files(n: int) -> str:
    return _plural(n, QCoreApplication.translate("ScopeTree", "fichier"), QCoreApplication.translate("ScopeTree", "fichiers"))


def _side_detail(structure: eng.Structure, folder: str, count: int | None) -> str:
    """Chemin réel et effectif, ou raison de l'absence ou de l'inaccessibilité."""
    path = str(eng.folder_path(structure, folder))
    if count is not None:
        return f"{path}\n{_files(count)}"
    error = (structure.inaccessible or {}).get(folder)
    if error:
        return QCoreApplication.translate("ScopeTree", "{path}\nDossier inaccessible ({error})").format(
            path=path, error=error)
    return QCoreApplication.translate("ScopeTree", "{path}\nDossier absent").format(path=path)


def _kind_side_detail(structure: eng.Structure, folder: str, present: bool, count: int) -> str:
    """Effectif d'une famille, ou raison de l'absence / de l'inaccessibilité du dossier."""
    if present:
        return _files(count)
    error = (structure.inaccessible or {}).get(folder)
    if error:
        return QCoreApplication.translate("ScopeTree", "Dossier inaccessible")
    return QCoreApplication.translate("ScopeTree", "Dossier absent")


def _side_tooltip(cmp: eng.Comparison, node: "_Node", side: str) -> str:
    """Infobulle d'un côté du face-à-face : chemin et effectif, ou absence."""
    structure = cmp.a if side == "a" else cmp.b
    count = node.row.count_a if side == "a" else node.row.count_b
    label = QCoreApplication.translate("ScopeTree", "MÈRE : {details}") if side == "a" \
        else QCoreApplication.translate("ScopeTree", "FILLE : {details}")
    return label.format(details=_side_detail(structure, node.folder, count))


def _delta(value: int) -> str:
    if value == 0:
        return "0"
    return ("+" if value > 0 else "−") + _num(abs(value))


def _mix(first: QColor, second: QColor, weight: float) -> QColor:
    """Mélange deux couleurs (poids 0 → first, 1 → second)."""
    w = max(0.0, min(1.0, weight))
    return QColor(
        round(first.red() * (1 - w) + second.red() * w),
        round(first.green() * (1 - w) + second.green() * w),
        round(first.blue() * (1 - w) + second.blue() * w),
    )


def _line_is_flagged(state: str, *, folder: bool = False, category: bool = False,
                     audited: bool = False) -> bool:
    """Vrai si la ligne porte un écart affiché.

    Un dossier ou une famille porte toujours l'écart d'effectif ; un fichier ne porte
    un écart de contenu que si l'audit est actif. Hors audit, ses noms restent neutres.
    """
    return state != eng.STATE_EQUAL and (folder or category or audited)


def _difference_paths(cmp: eng.Comparison) -> tuple[set[str], set[tuple[str, str]]]:
    """Dossiers (ancêtres compris) et familles qui mènent à un écart affiché.

    Un dossier est retenu dès que son état complet diffère — effectifs, répartition
    par type ou contenu vérifié — et ses ancêtres restent ouverts pour rendre le
    chemin visible. Une famille n'est retenue que si son propre état diffère : les
    familles identiques d'un dossier différent restent repliées, et leurs noms ne
    sont pas chargés inutilement.
    """
    folders: set[str] = set()
    categories: set[tuple[str, str]] = set()

    def add_path(folder: str) -> None:
        node: str | None = folder
        while node is not None and node != "." and node not in folders:
            folders.add(node)
            parent = cmp.folder_parent(node)
            node = parent if parent not in ("", ".") else "."
        if node == ".":
            folders.add(".")

    for row in cmp.rows:
        if eng.row_has_differences(cmp, row):
            add_path(row.folder)
        for kind_row in eng.kind_rows(cmp, row.folder, folder_row=row):
            if kind_row.state == eng.STATE_EQUAL:
                continue
            categories.add((row.folder, kind_row.kind))
            add_path(row.folder)
    return folders, categories


def _nav_folder_key(folder: str) -> str:
    return f"folder\x1f{folder}"


def _nav_kind_key(folder: str, kind: str) -> str:
    return f"kind\x1f{folder}\x1f{kind}"


def _nav_file_key(folder: str, kind: str, name: str) -> str:
    """Clé commune aux deux côtés : le nom affiché, identique dans la mère et la fille."""
    return f"file\x1f{folder}\x1f{kind}\x1f{name}"


def _folder_ancestors(folder: str, cmp: eng.Comparison | None = None) -> list[str]:
    """Chemins du plus haut au dossier demandé, pour déplier tout son chemin."""
    chain = [folder]
    while chain[-1] != ".":
        if cmp is not None:
            parent = cmp.folder_parent(chain[-1])
        elif chain[-1] == ".":
            parent = None
        else:
            raw = Path(chain[-1]).parent.as_posix()
            parent = raw if raw not in ("", ".") else "."
        if parent is None or parent == chain[-1]:
            break
        chain.append(parent)
    return list(reversed(chain))


def _placeholder_item() -> QStandardItem:
    """Enfant provisoire d'une famille repliée : donne le chevron sans construire les noms."""
    item = QStandardItem("")
    item.setEditable(False)
    item.setData(True, PLACEHOLDER_ROLE)
    item.setData(False, IS_FOLDER_ROLE)
    item.setData(False, IS_CATEGORY_ROLE)
    item.setData(False, FILE_ROLE)
    return item


def _hover_veil() -> QColor:
    """Voile de survol neutre et translucide, qui ne remplace pas la couleur d'état.

    En sombre, un blanc très peu opaque éclaircit la ligne ; en clair, un noir très
    peu opaque l'assombrit. L'orange et le rouge restent donc lisibles au survol.
    """
    if ThemeManager.instance().theme() == "dark":
        return QColor(255, 255, 255, 18)
    return QColor(0, 0, 0, 10)


# ─────────────────────────────────────────────────────────────────────────────
# Données de l'arbre
# ─────────────────────────────────────────────────────────────────────────────
@dataclass
class _Node:
    folder: str
    name: str
    row: eng.Row
    depth: int
    parent: "_Node | None" = None
    position: int = 0
    children: list["_Node"] = field(default_factory=list)


@dataclass(frozen=True)
class _NavTarget:
    """Cible des flèches de différence : un fichier, ou un dossier absent d'un côté."""
    key: str
    folder: str
    kind: str | None = None
    node_order: int = 0


def _build_nodes(cmp: eng.Comparison, only_differences: bool) -> list[_Node]:
    """Reconstruit la hiérarchie à partir des lignes d'engine.tree_rows (ordre profondeur d'abord)."""
    roots: list[_Node] = []
    stack: list[_Node] = []
    for tree_row in eng.tree_rows(cmp, only_differences):
        node = _Node(tree_row.folder, tree_row.name, tree_row.row, tree_row.depth)
        while stack and stack[-1].depth >= tree_row.depth:
            stack.pop()
        if stack:
            node.parent = stack[-1]
            node.position = len(stack[-1].children)
            stack[-1].children.append(node)
        else:
            node.position = len(roots)
            roots.append(node)
        stack.append(node)
    _sort_children(roots)
    return roots


def _sort_children(nodes: list[_Node]) -> None:
    stack = list(nodes)
    while stack:
        node = stack.pop()
        node.children.sort(key=lambda child: _sort_key(child.name))
        for position, child in enumerate(node.children):
            child.position = position
        stack.extend(node.children)


def _file_matches(name: str, needle: str) -> bool:
    """Vrai si un nom contient la recherche, casse et accents ignorés."""
    return needle in _fold(name)


def _folder_has_file_match(cmp: eng.Comparison, folder: str, needle: str) -> bool:
    """Vrai si un fichier du dossier, d'un côté ou de l'autre, correspond à la recherche."""
    for structure in (cmp.a, cmp.b):
        for names in structure.file_names.get(folder, {}).values():
            if any(_file_matches(name, needle) for name in names):
                return True
    return False


def _kind_has_file_match(cmp: eng.Comparison, folder: str, kind: str, needle: str) -> bool:
    """Vrai si la famille contient au moins un résultat, d'un côté ou de l'autre."""
    for structure in (cmp.a, cmp.b):
        if any(_file_matches(name, needle)
               for name in structure.file_names.get(folder, {}).get(kind, ())):
            return True
    return False


def _file_row_matches(row: eng.FileRow, needle: str) -> bool:
    """Vrai si une face du fichier correspond ; les deux vues gardent ainsi les mêmes lignes."""
    return any(_file_matches(name, needle)
               for name in (row.name, row.name_a, row.name_b) if name)


def _visible_kind_rows(cmp: eng.Comparison, folder: str, only_differences: bool,
                       needle: str, folder_row: eng.Row | None = None) -> list[eng.KindRow]:
    """Familles à afficher : avec une recherche, seules celles qui contiennent un résultat.

    Le filtre « différences » est ignoré pendant la recherche : masquer une famille
    identique cacherait le fichier que l'utilisateur vient justement de demander.
    """
    rows = eng.kind_rows(cmp, folder, only_differences and not needle, folder_row)
    if not needle:
        return rows
    return [row for row in rows
            if _kind_has_file_match(cmp, row.folder, row.kind, needle)]


def _visible_file_rows(cmp: eng.Comparison, folder: str, kind: str,
                       only_differences: bool, needle: str) -> list[eng.FileRow]:
    """Fichiers à afficher : avec une recherche, les seuls noms concernés."""
    rows = eng.file_rows(cmp, folder, kind, only_differences and not needle)
    if not needle:
        return rows
    return [row for row in rows if _file_row_matches(row, needle)]


def _node_matches(cmp: eng.Comparison, node: _Node, needle: str) -> bool:
    """Vrai si le dossier lui-même répond : son nom, ou un fichier qu'il contient."""
    return ((node.folder != "." and _file_matches(node.name, needle))
            or _folder_has_file_match(cmp, node.folder, needle))


def _filter_nodes(nodes: list[_Node], needle: str,
                  cmp: eng.Comparison) -> tuple[list[_Node], int]:
    """Copie les seuls dossiers concernés, leurs descendants concernés et leurs ancêtres.

    L'arbre d'origine n'est jamais modifié : il reste en cache pour la recherche
    suivante (effacer la recherche n'a donc pas à le reconstruire). Le sous-arbre d'un
    dossier trouvé n'est plus conservé en bloc : un dossier n'y reste que s'il répond
    lui aussi à la recherche. Les ancêtres gardent le chemin visible ; le nombre
    renvoyé ne compte que les dossiers concernés eux-mêmes. Parcours itératif : une
    arborescence très profonde ne dépasse pas la limite de récursion de Python.
    """
    matches = 0
    keep: dict[int, bool] = {}
    kept_children: dict[int, list[_Node]] = {}
    stack: list[tuple[_Node, bool]] = [(node, False) for node in reversed(nodes)]
    while stack:
        node, processed = stack.pop()
        if not processed:
            stack.append((node, True))
            for child in reversed(node.children):
                stack.append((child, False))
            continue
        own_match = _node_matches(cmp, node, needle)
        if own_match:
            matches += 1
        children = [child for child in node.children if keep.get(id(child), False)]
        if own_match or children:
            keep[id(node)] = True
            kept_children[id(node)] = children
        else:
            keep[id(node)] = False
    roots: list[_Node] = []
    stack_copy: list[tuple[_Node, _Node | None]] = [
        (node, None) for node in reversed([node for node in nodes if keep.get(id(node), False)])]
    while stack_copy:
        old, parent_new = stack_copy.pop()
        new = _Node(old.folder, old.name, old.row, old.depth)
        new.parent = parent_new
        if parent_new is not None:
            new.position = len(parent_new.children)
            parent_new.children.append(new)
        else:
            new.position = len(roots)
            roots.append(new)
        for child in reversed(kept_children.get(id(old), ())):
            stack_copy.append((child, new))
    return roots, matches


def _renumber(nodes: list[_Node]) -> None:
    """Réattribue les positions après un filtrage : le modèle s'appuie sur elles."""
    for position, node in enumerate(nodes):
        node.position = position
    stack = list(nodes)
    while stack:
        node = stack.pop()
        for position, child in enumerate(node.children):
            child.position = position
        stack.extend(node.children)


def _walk(nodes: list[_Node]) -> Iterator[_Node]:
    stack = list(reversed(nodes))
    while stack:
        node = stack.pop()
        yield node
        stack.extend(reversed(node.children))


class _CompareModel(QAbstractItemModel):
    """Modèle de l'arbre comparatif : une ligne par dossier, cinq colonnes alignées."""

    HEADERS = (
        QT_TRANSLATE_NOOP("ScopeTree", "Dossier"),
        QT_TRANSLATE_NOOP("ScopeTree", "Mère"),
        QT_TRANSLATE_NOOP("ScopeTree", "Fille"),
        QT_TRANSLATE_NOOP("ScopeTree", "Écart"),
        QT_TRANSLATE_NOOP("ScopeTree", "État"),
    )

    def __init__(self, roots: list[_Node], cmp: eng.Comparison | None, parent=None) -> None:
        super().__init__(parent)
        self._roots = roots
        self._cmp = cmp
        self._flat = list(_walk(roots))
        self._by_folder = {node.folder: node for node in self._flat}

    # ── API ──────────────────────────────────────────────────────────────────
    def nodes(self) -> list[_Node]:
        return self._flat

    def node_index(self, node: _Node) -> QModelIndex:
        return self.createIndex(node.position, COL_NAME, node)

    def folder_index(self, folder: str) -> QModelIndex:
        node = self._by_folder.get(folder)
        return self.node_index(node) if node is not None else QModelIndex()

    # ── QAbstractItemModel ───────────────────────────────────────────────────
    def index(self, row: int, column: int, parent: QModelIndex = QModelIndex()) -> QModelIndex:
        if not self.hasIndex(row, column, parent):
            return QModelIndex()
        parent_node = parent.internalPointer() if parent.isValid() else None
        children = parent_node.children if parent_node is not None else self._roots
        return self.createIndex(row, column, children[row])

    def parent(self, index: QModelIndex = QModelIndex()) -> QModelIndex:  # type: ignore[override]
        if not index.isValid():
            return QModelIndex()
        node = index.internalPointer()
        if node is None or node.parent is None:
            return QModelIndex()
        return self.createIndex(node.parent.position, COL_NAME, node.parent)

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        if parent.column() > 0:
            return 0
        node = parent.internalPointer() if parent.isValid() else None
        return len(node.children if node is not None else self._roots)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() and parent.column() > 0 else len(self.HEADERS)

    def headerData(self, section: int, orientation: Qt.Orientation,  # noqa: N802
                   role: int = Qt.ItemDataRole.DisplayRole):
        if orientation != Qt.Orientation.Horizontal or not 0 <= section < len(self.HEADERS):
            return None
        if role == Qt.ItemDataRole.DisplayRole:
            return QCoreApplication.translate("ScopeTree", self.HEADERS[section])
        if role == Qt.ItemDataRole.ToolTipRole:
            return (
                QCoreApplication.translate("ScopeTree", "Dossier et effectif du dossier lui-même (hors sous-dossiers)."),
                QCoreApplication.translate("ScopeTree", "Fichiers valides dans la mère, pour ce dossier."),
                QCoreApplication.translate("ScopeTree", "Fichiers valides dans la fille, pour ce dossier."),
                QCoreApplication.translate("ScopeTree", "Fille − mère : nombre de fichiers manquants (négatif) ou en plus (positif)."),
                QCoreApplication.translate("ScopeTree", "Identique, différent, ou présent d'un seul côté."),
            )[section]
        if role == Qt.ItemDataRole.TextAlignmentRole:
            if section in (COL_A, COL_B, COL_DELTA):
                return Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
            return Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        return None

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):  # noqa: C901
        if not index.isValid():
            return None
        node: _Node = index.internalPointer()
        row, col = node.row, index.column()
        state = eng.row_state(self._cmp, row) if self._cmp is not None else row.state

        if role == DisplayRole:
            if col == COL_NAME:
                return QCoreApplication.translate("ScopeTree", "Racine") if node.folder == "." else node.name
            if col == COL_A:
                return "—" if row.count_a is None else _num(row.count_a)
            if col == COL_B:
                return "—" if row.count_b is None else _num(row.count_b)
            if col == COL_DELTA:
                return _delta(row.delta)
            return state

        if role == STATE_ROLE:
            return state
        if role == FOLDER_ROLE:
            return node.folder

        if role == Qt.ItemDataRole.ForegroundRole:
            if col == COL_NAME:
                return QColor(token("err_txt" if state in (
                    eng.STATE_ONLY_A, eng.STATE_ONLY_B, eng.STATE_INACCESSIBLE) else "text"))
            if col == COL_STATE:
                return None                                  # peint par la pastille
            if col in (COL_A, COL_B):
                value = row.count_a if col == COL_A else row.count_b
                if value is None:
                    return QColor(token("err_txt"))
                if state == eng.STATE_DIFF:
                    return QColor(token("warn_txt"))
                return QColor(token("text"))
            if state == eng.STATE_EQUAL:
                return QColor(token("muted"))
            if state == eng.STATE_DIFF:
                return QColor(token("warn_txt"))
            return QColor(token("err_txt"))

        if role == Qt.ItemDataRole.FontRole:
            if (col == COL_NAME and node.folder == ".") or (col == COL_DELTA and row.delta != 0):
                font = ui_font()
                font.setBold(True)
                return font
            return None

        if role == Qt.ItemDataRole.TextAlignmentRole:
            if col in (COL_A, COL_B, COL_DELTA):
                return Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
            return Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter

        if role == Qt.ItemDataRole.ToolTipRole:
            return self._tooltip(node, col)
        return None

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        return Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable

    # ── Interne ──────────────────────────────────────────────────────────────
    def _tooltip(self, node: _Node, column: int) -> str:
        if self._cmp is None:
            return ""
        row = node.row
        side_a = _side_detail(self._cmp.a, node.folder, row.count_a)
        side_b = _side_detail(self._cmp.b, node.folder, row.count_b)
        if column == COL_A:
            return plain_tooltip(
                QCoreApplication.translate("ScopeTree", "MÈRE : {details}").format(details=side_a))
        if column == COL_B:
            return plain_tooltip(
                QCoreApplication.translate("ScopeTree", "FILLE : {details}").format(details=side_b))
        state_name = eng.row_state(self._cmp, row)
        state = QCoreApplication.translate("ScopeTree", _STATE_TEXT.get(state_name, state_name))
        if column == COL_DELTA:
            return plain_tooltip(
                QCoreApplication.translate("ScopeTree", "Écart (fille − mère) : {delta} fichier(s)\n{state}").format(
                    delta=f"{row.delta:+d}", state=state))
        hint = QCoreApplication.translate("ScopeTree", _STATE_HINT.get(state_name, ""))
        if (self._cmp.compare_content and self._cmp.has_videos
                and state_name in (eng.STATE_EQUAL, eng.STATE_DIFF)):
            hint += " " + QCoreApplication.translate(
                "ScopeTree", "Les vidéos ne sont pas comparées.")
        return plain_tooltip(
            QCoreApplication.translate("ScopeTree", "MÈRE : {a}\n\nFILLE : {b}\n\n{state} — {hint}")
            .format(a=side_a, b=side_b, state=state, hint=hint))


class _KindModel(QStandardItemModel):
    """Arbre « explorateur » : dossiers, puis familles de fichiers avec leur icône."""

    def __init__(self, cmp: eng.Comparison, roots: list[_Node], only_differences: bool,
                 parent: QWidget | None = None, needle: str = "") -> None:
        super().__init__(parent)
        self._cmp = cmp
        self._only_differences = bool(only_differences)
        self._needle = needle
        self._folder_items: dict[str, QStandardItem] = {}
        self._category_items: dict[tuple[str, str], QStandardItem] = {}
        self._nav_items: dict[str, QStandardItem] = {}
        self._folder_rows = {row.folder: row for row in cmp.rows}
        for node in roots:
            item = self._folder_item(node)
            self.appendRow(item)
            self._folder_items[node.folder] = item
            self._fill_folder(item, node, only_differences)

    def _folder_item(self, node: _Node) -> QStandardItem:
        # À la racine, reprendre le nom réel du dossier mère : l'explorateur ressemble
        # alors à un arbre de fichiers ordinaire, pas à une racine abstraite.
        label = ((self._cmp.a.root.name or QCoreApplication.translate("ScopeTree", "Racine"))
                 if node.folder == "." else node.name)
        item = QStandardItem(label)
        item.setEditable(False)
        item.setData(node.folder, FOLDER_ROLE)
        state = eng.row_state(self._cmp, node.row)
        item.setData(True, IS_FOLDER_ROLE)
        item.setData(False, IS_CATEGORY_ROLE)
        item.setData(False, FILE_ROLE)
        item.setData(state, STATE_ROLE)
        item.setData((node.row.count_a, node.row.count_b), COUNTS_ROLE)
        key = _nav_folder_key(node.folder)
        item.setData(key, NAV_KEY_ROLE)
        self._nav_items[key] = item
        item.setToolTip(plain_tooltip(self._folder_tooltip(node)))
        return item

    def _folder_tooltip(self, node: _Node) -> str:
        side_a = _side_detail(self._cmp.a, node.folder, node.row.count_a)
        side_b = _side_detail(self._cmp.b, node.folder, node.row.count_b)
        return QCoreApplication.translate("ScopeTree", "MÈRE : {details}").format(details=side_a) + "\n\n" + \
            QCoreApplication.translate("ScopeTree", "FILLE : {details}").format(details=side_b)

    def _fill_folder(self, parent: QStandardItem, node: _Node, only_differences: bool) -> None:
        # Les fichiers passent avant les sous-dossiers : c'est le niveau que
        # l'utilisateur doit traiter en priorité dans une comparaison.
        # Parcours itératif : une arborescence très profonde ne dépasse pas la
        # limite de récursion de Python.
        stack: list[tuple[QStandardItem, _Node, bool]] = [(parent, node, False)]
        while stack:
            container, current, create = stack.pop()
            if create:
                item = self._folder_item(current)
                container.appendRow(item)
                self._folder_items[current.folder] = item
                container = item
            for kind_row in _visible_kind_rows(self._cmp, current.folder, only_differences,
                                               self._needle,
                                               self._folder_rows.get(current.folder)):
                kind_item = self._kind_item(kind_row, only_differences)
                container.appendRow(kind_item)
                self._category_items[(kind_row.folder, kind_row.kind)] = kind_item
            for child in reversed(current.children):
                stack.append((container, child, True))

    def _kind_item(self, row: eng.KindRow, only_differences: bool) -> QStandardItem:
        item = QStandardItem(_kind_label(row.kind))
        item.setEditable(False)
        item.setData(row.folder, FOLDER_ROLE)
        item.setData(False, IS_FOLDER_ROLE)
        item.setData(True, IS_CATEGORY_ROLE)
        item.setData(False, FILE_ROLE)
        item.setData(row.kind, KIND_ROLE)
        item.setData(row.state, STATE_ROLE)
        item.setData((row.count_a if row.present_a else None,
                      row.count_b if row.present_b else None), COUNTS_ROLE)
        key = _nav_kind_key(row.folder, row.kind)
        item.setData(key, NAV_KEY_ROLE)
        self._nav_items[key] = item
        left = _kind_side_detail(self._cmp.a, row.folder, row.present_a, row.count_a)
        right = _kind_side_detail(self._cmp.b, row.folder, row.present_b, row.count_b)
        item.setToolTip(plain_tooltip(
            QCoreApplication.translate("ScopeTree", "MÈRE : {details}").format(details=left) + "\n" +
            QCoreApplication.translate("ScopeTree", "FILLE : {details}").format(details=right)))
        # Les noms sont chargés à l'ouverture de la famille : un grand dossier
        # n'impose pas de construire des milliers de lignes tant qu'il est replié.
        has_files = bool(self._cmp.a.file_names.get(row.folder, {}).get(row.kind)
                         or self._cmp.b.file_names.get(row.folder, {}).get(row.kind))
        item.setData(not has_files, FILES_LOADED_ROLE)
        if has_files:
            item.appendRow(_placeholder_item())
        return item

    def _file_item(self, row: eng.FileRow) -> QStandardItem:
        item = QStandardItem(row.name)
        item.setEditable(False)
        item.setData(row.folder, FOLDER_ROLE)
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
        item.setData((row.count_a, row.count_b), COUNTS_ROLE)
        path = self._file_path(row)
        if path is not None:
            item.setData(str(path), FILE_PATH_ROLE)
        if row.content:
            left = row.name_a or QCoreApplication.translate("ScopeTree", "Absent")
            right = row.name_b or QCoreApplication.translate("ScopeTree", "Absent")
            tip = QCoreApplication.translate("ScopeTree", "MÈRE : {name}\nFILLE : {name2}").format(
                name=left, name2=right)
            if row.unverified:
                tip += "\n" + QCoreApplication.translate(
                    "ScopeTree", "Contenu non vérifié (fichier illisible).")
            elif row.renamed:
                tip += "\n" + QCoreApplication.translate(
                    "ScopeTree", "Empreinte perceptuelle identique (média réencodé), nom différent."
                    if row.visual else "Contenu identique, nom différent.")
            elif row.visual:
                tip += "\n" + QCoreApplication.translate(
                    "ScopeTree", "Empreinte perceptuelle identique (média réencodé).")
            elif row.present_a and row.present_b and not row.same_content:
                tip += "\n" + QCoreApplication.translate("ScopeTree", "Contenu différent.")
        else:
            left = (QCoreApplication.translate("ScopeTree", "Présent") if row.present_a
                    else QCoreApplication.translate("ScopeTree", "Absent"))
            right = (QCoreApplication.translate("ScopeTree", "Présent") if row.present_b
                     else QCoreApplication.translate("ScopeTree", "Absent"))
            tip = QCoreApplication.translate(
                "ScopeTree", "MÈRE : {state}\nFILLE : {state2}").format(state=left, state2=right)
            if self._cmp.compare_content and row.kind == eng.FILE_KIND_VIDEOS:
                tip += "\n" + QCoreApplication.translate(
                    "ScopeTree", "Contenu vidéo non vérifié : comparez les fichiers à la main.")
        tip += "\n" + QCoreApplication.translate(
            "ScopeTree", "Double-cliquez pour ouvrir le fichier ; un type non lançable affiche son dossier.")
        item.setToolTip(plain_tooltip(tip))
        return item

    def _file_path(self, row: eng.FileRow) -> Path | None:
        """Fichier à ouvrir depuis cette ligne : copie de la mère, sinon de la fille."""
        if row.present_a and row.name_a:
            structure, name = self._cmp.a, row.name_a
        elif row.present_b and row.name_b:
            structure, name = self._cmp.b, row.name_b
        else:
            return None
        return eng.file_path(structure, row.folder, name)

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
        for file_row in _visible_file_rows(self._cmp, folder, kind,
                                           self._only_differences, self._needle):
            item.appendRow(self._file_item(file_row))

    def folder_index(self, folder: str) -> QModelIndex:
        item = self._folder_items.get(folder)
        return item.index() if item is not None else QModelIndex()

    def folder_states(self) -> list[tuple[str, str]]:
        return [(folder, str(item.data(STATE_ROLE))) for folder, item in self._folder_items.items()]

    def category_items(self) -> dict[tuple[str, str], QStandardItem]:
        return self._category_items

    def nav_index(self, key: str) -> QModelIndex:
        item = self._nav_items.get(key)
        return item.index() if item is not None else QModelIndex()

    def comparison(self) -> eng.Comparison:
        return self._cmp

    def row_count(self) -> int:
        total = 0
        stack = [self.item(row) for row in range(self.rowCount())]
        while stack:
            item = stack.pop()
            if item is None:
                continue
            total += 1
            for row in range(item.rowCount()):
                child = item.child(row)
                if child is not None:
                    stack.append(child)
        return total


def _delegate_rtl(delegate: QStyledItemDelegate, option: QStyleOptionViewItem) -> bool:
    """Sens de lecture de la vue qui porte le délégué (un délégué n'est pas un widget)."""
    for widget in (delegate.parent(), getattr(option, "widget", None)):
        if widget is not None and hasattr(widget, "layoutDirection"):
            return widget.layoutDirection() == Qt.LayoutDirection.RightToLeft
    return getattr(option, "direction", Qt.LayoutDirection.LeftToRight) == Qt.LayoutDirection.RightToLeft


class _KindDelegate(QStyledItemDelegate):
    """Peint une ligne d'explorateur : icône, nom, puis effectifs mère / fille à droite."""

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        if index.data(PLACEHOLDER_ROLE):
            return
        folder = bool(index.data(IS_FOLDER_ROLE))
        category = bool(index.data(IS_CATEGORY_ROLE))
        is_file = bool(index.data(FILE_ROLE))
        state = str(index.data(STATE_ROLE) or eng.STATE_EQUAL)
        audited = bool(index.data(AUDITED_ROLE))
        counts = index.data(COUNTS_ROLE)
        count_a, count_b = counts if isinstance(counts, (tuple, list)) and len(counts) == 2 else (None, None)
        # Dossiers et familles portent les écarts d'effectifs ; un fichier ne porte
        # un écart que si son contenu a été vérifié. La ligne courante garde ces
        # couleurs : la barre ou le cadre orange signale la sélection.
        flagged = _line_is_flagged(state, folder=folder, category=category, audited=audited)
        if not flagged:
            color = QColor(token("text"))
        elif folder:
            color = QColor(token("warn_txt"))       # dossier : ambre
        else:
            color = QColor(token("err_txt"))        # famille ou fichier vérifié : rouge

        rtl = _delegate_rtl(self, option)
        if rtl:
            rect = QRectF(option.rect).adjusted(scaled(8), 0, -scaled(4), 0)
        else:
            rect = QRectF(option.rect).adjusted(scaled(4), 0, -scaled(8), 0)
        icon_size = scaled(18) if folder else scaled(16)
        icon_token = (("warn_txt" if flagged else "accent") if folder
                      else ("err_txt" if flagged else "muted"))
        icon_name = "folder" if folder else _kind_icon(str(index.data(KIND_ROLE) or ""))
        pixmap = icons.pixmap(icon_name, icon_size, token(icon_token))

        font = QFont(option.font)
        # Dossiers et familles structurent l'arbre ; un fichier n'est gras que
        # lorsque son nom est vérifié comme manquant d'un côté.
        font.setBold(folder or category or (is_file and flagged))
        metrics = QFontMetrics(font)
        if is_file:
            counts_text = (f"{'✓' if count_a is not None else '—'} / "
                           f"{'✓' if count_b is not None else '—'}")
            counts_width = max(scaled(64), metrics.horizontalAdvance("✓ / ✓") + scaled(8))
        else:
            counts_text = (f"{_num(count_a) if count_a is not None else '—'} / "
                           f"{_num(count_b) if count_b is not None else '—'}")
            counts_width = max(scaled(64), metrics.horizontalAdvance("888 / 888") + scaled(8))
        if rtl:
            text_left = rect.left() + counts_width + scaled(8)
            text_width = max(1.0, rect.right() - icon_size - scaled(7) - text_left)
            icon_x = rect.right() - icon_size
            counts_x = rect.left()
            label_align = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignAbsolute
            counts_align = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignAbsolute
        else:
            text_left = rect.left() + icon_size + scaled(7)
            text_width = max(1.0, rect.right() - counts_width - scaled(8) - text_left)
            icon_x = rect.left()
            counts_x = rect.right() - counts_width
            label_align = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignAbsolute
            counts_align = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignAbsolute

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        if not pixmap.isNull():
            painter.drawPixmap(int(round(icon_x)),
                               int(round(rect.center().y() - icon_size / 2)), pixmap)
        painter.setFont(font)
        painter.setPen(color)
        text = metrics.elidedText(str(index.data(DisplayRole) or ""),
                                  Qt.TextElideMode.ElideMiddle, int(text_width))
        painter.drawText(QRectF(text_left, rect.top(), text_width, rect.height()),
                         int(label_align), text)
        counts_color = color if flagged else QColor(token("muted"))
        painter.setPen(counts_color)
        painter.drawText(QRectF(counts_x, rect.top(), counts_width, rect.height()),
                         int(counts_align), counts_text)
        painter.restore()

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:  # noqa: N802
        return QSize(option.fontMetrics.horizontalAdvance("Documents et code") + scaled(180),
                     max(scaled(28), option.fontMetrics.height() + scaled(10)))


class _ActivatableTreeView(QTreeView):
    """Base des vues de Scope : un fichier s'ouvre au double-clic, un dossier se déplie."""

    fileActivated = Signal(str)

    def setModel(self, model) -> None:  # noqa: N802 - API Qt
        super().setModel(model)
        attach_row_marker(self, use_current=True)

    def paintEvent(self, event) -> None:  # noqa: N802 - API Qt
        super().paintEvent(event)
        paint_row_markers(self, event)

    def _activate_file(self, index: QModelIndex) -> bool:
        """Ouvre la ligne si c'est un fichier ; renvoie False pour un dossier ou une famille."""
        path = str(index.data(FILE_PATH_ROLE) or "") if index.isValid() else ""
        if not path:
            return False
        self.setCurrentIndex(index)
        self.setFocus(Qt.FocusReason.MouseFocusReason)
        self.fileActivated.emit(path)
        return True


class _KindTreeView(_ActivatableTreeView):
    """Arbre par type : dossiers dépliables et familles de fichiers, sans colonnes."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ScopeKindTree")
        self.setUniformRowHeights(True)
        self.setRootIsDecorated(True)
        self.setIndentation(scaled(18))
        self.setHeaderHidden(True)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setExpandsOnDoubleClick(True)
        self.setMouseTracking(True)
        self.setAlternatingRowColors(False)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setItemDelegate(_KindDelegate(self))
        self._hover = ""
        self.expanded.connect(self._load_files)
        connect_theme(self, self._on_theme_changed)

    def folder_index(self, folder: str) -> QModelIndex:
        model = self.model()
        return model.folder_index(folder) if isinstance(model, _KindModel) else QModelIndex()

    def row_count(self) -> int:
        model = self.model()
        return model.row_count() if isinstance(model, _KindModel) else 0

    def expanded_folders(self) -> set[str]:
        model = self.model()
        if not isinstance(model, _KindModel):
            return set()
        return {folder for folder, _state in model.folder_states()
                if self.isExpanded(model.folder_index(folder))}

    def restore_expanded(self, folders: set[str]) -> None:
        self.collapseAll()
        model = self.model()
        if isinstance(model, _KindModel):
            for folder in folders:
                index = model.folder_index(folder)
                if index.isValid():
                    self.expand(index)

    def expand_folders_only(self) -> None:
        """Déplie les dossiers mais laisse les familles repliées : noms à la demande."""
        self.collapseAll()
        model = self.model()
        if isinstance(model, _KindModel):
            for folder, _state in model.folder_states():
                index = model.folder_index(folder)
                if index.isValid():
                    self.expand(index)

    def expand_differences(self) -> bool:
        """Ouvre les seuls chemins qui mènent à un écart ; faux s'il n'y en a aucun.

        Les familles concernées sont dépliées, ce qui charge leurs noms et rend les
        fichiers différents visibles d'emblée ; les dossiers et familles identiques
        restent repliés.
        """
        model = self.model()
        if not isinstance(model, _KindModel):
            return False
        folders, categories = _difference_paths(model.comparison())
        if not folders:
            return False
        for folder in folders:
            index = model.folder_index(folder)
            if index.isValid():
                self.expand(index)
        for key in categories:
            item = model.category_items().get(key)
            if item is not None:
                self.expand(item.index())
        return True

    def nav_index(self, key: str) -> QModelIndex:
        model = self.model()
        return model.nav_index(key) if isinstance(model, _KindModel) else QModelIndex()

    def select_nav_key(self, key: str) -> bool:
        """Sélectionne un dossier, une famille ou un fichier par son identité logique."""
        index = self.nav_index(key)
        if not index.isValid():
            return False
        self.setCurrentIndex(index)
        self.scrollTo(index, QAbstractItemView.ScrollHint.PositionAtCenter)
        self.setFocus(Qt.FocusReason.OtherFocusReason)
        return True

    def expand_folder_path(self, folder: str) -> None:
        """Déplie tous les ancêtres du dossier demandé, racine comprise."""
        model = self.model()
        if not isinstance(model, _KindModel):
            return
        for name in _folder_ancestors(folder, model.comparison()):
            index = model.folder_index(name)
            if index.isValid():
                self.expand(index)

    def expand_category(self, folder: str, kind: str) -> None:
        """Ouvre une famille pour charger ses fichiers avant de les sélectionner."""
        model = self.model()
        if isinstance(model, _KindModel):
            item = model.category_items().get((folder, kind))
            if item is not None:
                self.expand(item.index())

    def expand_search(self) -> None:
        """Déplie les seuls chemins et familles qui mènent à un résultat de recherche."""
        self.collapseAll()
        model = self.model()
        if not isinstance(model, _KindModel):
            return
        for folder, _state in model.folder_states():
            index = model.folder_index(folder)
            if index.isValid():
                self.expand(index)
        # Le modèle ne garde que les familles qui contiennent un résultat : les ouvrir
        # charge leurs seuls fichiers concernés et rend le résultat visible d'emblée.
        for item in model.category_items().values():
            self.expand(item.index())

    def _load_files(self, index: QModelIndex) -> None:
        model = self.model()
        if isinstance(model, _KindModel):
            model.load_files(index)

    def expanded_categories(self) -> set[tuple[str, str]]:
        """Familles dépliées, pour les retrouver après une reconstruction du modèle."""
        model = self.model()
        if not isinstance(model, _KindModel):
            return set()
        return {key for key, item in model.category_items().items()
                if self.isExpanded(item.index())}

    def restore_expanded_categories(self, categories: set[tuple[str, str]]) -> None:
        model = self.model()
        if not isinstance(model, _KindModel):
            return
        for key in categories:
            item = model.category_items().get(key)
            if item is not None:
                self.expand(item.index())

    def drawRow(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:  # noqa: N802
        state = str(index.data(STATE_ROLE) or eng.STATE_EQUAL)
        folder = str(index.data(FOLDER_ROLE) or "")
        is_folder = bool(index.data(IS_FOLDER_ROLE))
        is_category = bool(index.data(IS_CATEGORY_ROLE))
        audited = bool(index.data(AUDITED_ROLE))
        # Hors audit, un nom présent d'un seul côté n'est pas une différence affirmée :
        # la ligne reste neutre et seule la présence ✓/— le signale.
        flagged = _line_is_flagged(state, folder=is_folder, category=is_category, audited=audited)
        current = self.currentIndex()
        selected = bool(current.isValid() and current == index)
        base = QColor(token("surface_alt"))
        if flagged:
            # Dossier : ambre discret. Famille de fichiers : rouge plus soutenu,
            # pour que l'œil aille d'abord vers les fichiers concernés.
            if is_folder:
                base = _mix(base, QColor(token("warn_bg")), 0.46)
            else:
                base = _mix(base, QColor(token("err_bg")), 0.76)
        painter.fillRect(option.rect, base)
        if folder == self._hover and not selected:
            painter.fillRect(option.rect, _hover_veil())
        if flagged:
            color = token("warn_txt" if is_folder else "err_txt")
            rail = max(4, scaled(4)) if not is_folder else max(3, scaled(3))
            rail_x = (option.rect.right() - rail + 1
                      if self.layoutDirection() == Qt.LayoutDirection.RightToLeft
                      else option.rect.left())
            painter.fillRect(QRect(rail_x, option.rect.top(), rail,
                                   option.rect.height()), QColor(color))
        super().drawRow(painter, option, index)

    def paintEvent(self, event) -> None:  # noqa: N802 - API Qt
        super().paintEvent(event)
        self._paint_branch_chevrons(event)

    def _paint_branch_chevrons(self, event) -> None:
        """Peint les chevrons de divulgation dans le sens de lecture.

        La feuille de style ne sait pas retourner l'image d'une branche repliée : en
        RTL, le chevron fermé doit pointer vers la gauche. On masque donc l'image QSS
        et on la dessine ici, centrée dans la gouttière d'indentation.
        """
        model = self.model()
        if model is None:
            return
        width = self.viewport().width()
        if width <= 0:
            return
        rtl = self.layoutDirection() == Qt.LayoutDirection.RightToLeft
        probe_x = width // 2
        area = event.rect()
        index = self.indexAt(QPoint(probe_x, max(0, area.top())))
        if not index.isValid():
            index = self.indexAt(QPoint(probe_x, 0))
        if not index.isValid():
            index = QModelIndex()
        indent = max(1, self.indentation())
        chevron_size = max(8, scaled(12))
        expanded_pixmap = icons.pixmap("chevron-down", chevron_size, token("muted"))
        closed_pixmap = icons.pixmap("chevron-left" if rtl else "chevron-right",
                                     chevron_size, token("muted"))
        painter = QPainter(self.viewport())
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        try:
            while index.isValid():
                rect = self.visualRect(index)
                if rect.top() > area.bottom():
                    break
                if (rect.top() <= area.bottom() and rect.bottom() >= area.top()
                        and not index.data(PLACEHOLDER_ROLE)
                        and model.rowCount(index) > 0):
                    pixmap = expanded_pixmap if self.isExpanded(index) else closed_pixmap
                    if not pixmap.isNull():
                        dpr = pixmap.devicePixelRatio() or 1.0
                        icon_width = pixmap.width() / dpr
                        icon_height = pixmap.height() / dpr
                        if rtl:
                            center_x = rect.right() + 1 + indent / 2.0
                        else:
                            center_x = rect.left() - indent / 2.0
                        top_y = rect.y() + (rect.height() - icon_height) / 2.0
                        painter.drawPixmap(
                            QRectF(center_x - icon_width / 2.0, top_y, icon_width, icon_height),
                            pixmap, QRectF(pixmap.rect()))
                index = self.indexBelow(index)
        finally:
            painter.end()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        index = self.indexAt(event.position().toPoint())
        if index.isValid():
            self.setCurrentIndex(index)
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        """Double-clic sur un fichier : l'ouvre sans passer par une sélection préalable."""
        if self._activate_file(self.indexAt(event.position().toPoint())):
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        index = self.indexAt(event.position().toPoint())
        folder = str(index.data(FOLDER_ROLE) or "") if index.isValid() else ""
        if folder != self._hover:
            self._hover = folder
            self.viewport().update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        if self._hover:
            self._hover = ""
            self.viewport().update()
        super().leaveEvent(event)

    def _on_theme_changed(self, _theme: str = "") -> None:
        self.viewport().update()


