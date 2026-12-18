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

import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

from PySide6.QtCore import (
    QAbstractItemModel,
    QCoreApplication,
    QEvent,
    QModelIndex,
    QPoint,
    QRect,
    QRectF,
    QSize,
    QT_TRANSLATE_NOOP,
    Qt,
    QUrl,
    Signal,
)
from PySide6.QtGui import (
    QColor, QDesktopServices, QFont, QFontMetrics, QKeySequence, QPainter, QShortcut,
    QStandardItem, QStandardItemModel,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTreeView,
    QVBoxLayout,
    QWidget,
)

from azimut.modules.scope import engine as eng
from azimut.ui import icons
from azimut.ui.fonts import ui_font
from azimut.ui.selection import attach_row_marker, paint_row_markers
from azimut.ui.theme import ThemeManager, connect_theme, scaled, token
from azimut.ui.widgets import OPENABLE_EXTS, StatusChip, plain_tooltip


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


# ─────────────────────────────────────────────────────────────────────────────
# En-tête des deux sources et état vide
# ─────────────────────────────────────────────────────────────────────────────
class _SideModel(QStandardItemModel):
    """Modèle d'un côté du face-à-face : dossiers, familles et fichiers."""

    def __init__(self, side: str, cmp: eng.Comparison, roots: list[_Node],
                 only_differences: bool = False, parent: QWidget | None = None,
                 needle: str = "") -> None:
        super().__init__(parent)
        self._side = side
        self._cmp = cmp
        self._only_differences = bool(only_differences)
        self._needle = needle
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
            for kind_row in _visible_kind_rows(self._cmp, current.folder, self._only_differences,
                                               self._needle, current.row):
                category = self._category_item(kind_row)
                container.appendRow(category)
                key = self._category_key(current.folder, kind_row.kind)
                self._items[key] = category
                self._category_items[key] = category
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
        details_a = _kind_side_detail(self._cmp.a, row.folder, row.present_a, row.count_a)
        details_b = _kind_side_detail(self._cmp.b, row.folder, row.present_b, row.count_b)
        item.setToolTip(plain_tooltip(
            QCoreApplication.translate("ScopeTree", "MÈRE : {details}\nFILLE : {details2}")
            .format(details=details_a, details2=details_b)))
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
        for file_row in _visible_file_rows(self._cmp, folder, kind,
                                           self._only_differences, self._needle):
            child = self._file_item(file_row)
            item.appendRow(child)
            name = file_row.name_a if self._side == "a" else file_row.name_b
            if name:
                self._items[self._file_key(folder, kind, name)] = child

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
                icon_color = QColor(token("accent") if expanded else "text")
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
                       only_differences: bool = False, needle: str = "") -> None:
        self._cmp = cmp
        old_models = [self.left_view.model(), self.right_view.model()]
        if cmp is None:
            self.left_view.setModel(None)
            self.right_view.setModel(None)
        else:
            left_model = _SideModel("a", cmp, roots, only_differences, self, needle)
            right_model = _SideModel("b", cmp, roots, only_differences, self, needle)
            self.left_view.setModel(left_model)
            self.right_view.setModel(right_model)
            for view in (self.left_view, self.right_view):
                view.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
                view.header().setStretchLastSection(True)
            self._connect_current()
        for model in old_models:
            if isinstance(model, _SideModel):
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

    def restore_expanded(self, folders: set[str]) -> None:
        self._syncing = True
        self.left_view.collapseAll()
        self.right_view.collapseAll()
        for folder in folders:
            left = self.left_view.folder_index(folder)
            right = self.right_view.folder_index(folder)
            if left.isValid():
                self.left_view.setExpanded(left, True)
            if right.isValid():
                self.right_view.setExpanded(right, True)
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

    def expand_folders_only(self) -> None:
        """Déplie les dossiers des deux côtés, familles repliées : noms à la demande."""
        self._syncing = True
        for view in (self.left_view, self.right_view):
            view.collapseAll()
            model = view.model()
            if isinstance(model, _SideModel):
                for folder in model.folder_keys():
                    index = model.folder_index(folder)
                    if index.isValid():
                        view.expand(index)
        self._syncing = False

    def expand_differences(self) -> bool:
        """Ouvre des deux côtés les seuls chemins qui mènent à un écart.

        Comme dans l'explorateur par type, les familles concernées sont dépliées
        pour charger leurs noms ; les dossiers et familles identiques restent
        repliés. Renvoie faux quand la comparaison ne contient aucun écart.
        """
        model = self.left_view.model()
        if not isinstance(model, _SideModel):
            return False
        folders, categories = _difference_paths(model.comparison())
        if not folders:
            return False
        self._syncing = True
        try:
            for view in (self.left_view, self.right_view):
                for folder in folders:
                    index = view.folder_index(folder)
                    if index.isValid():
                        view.setExpanded(index, True)
                for folder, kind in categories:
                    index = view.item_index(_SideModel._category_key(folder, kind))
                    if index.isValid():
                        view.setExpanded(index, True)
        finally:
            self._syncing = False
        return True

    def expand_search(self) -> None:
        """Déplie des deux côtés les seuls chemins et familles qui mènent à un résultat."""
        self._syncing = True
        try:
            for view in (self.left_view, self.right_view):
                view.collapseAll()
                model = view.model()
                if not isinstance(model, _SideModel):
                    continue
                for folder in model.folder_keys():
                    index = model.folder_index(folder)
                    if index.isValid():
                        view.setExpanded(index, True)
                for item in model.category_items().values():
                    view.setExpanded(item.index(), True)
        finally:
            self._syncing = False

    def expand_all(self) -> None:
        self._syncing = True
        self.left_view.expandAll()
        self.right_view.expandAll()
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

    def row_count(self) -> int:
        """Nombre de lignes actuellement visibles (dépliées) dans l'arbre."""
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
        self._model: _CompareModel | None = None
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
        if self._cmp is not None and self._model is not None:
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
            if self._model.nodes():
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
    def set_comparison(self, cmp: eng.Comparison | None, only_differences: bool = False) -> None:
        expanded = self._expanded_folders()
        current = self._current_folder()
        had_model = self._model is not None
        new_comparison = cmp is not self._cmp

        self._cmp = cmp
        self._only_differences = bool(only_differences)
        self.sources.setVisible(cmp is not None)
        self.stats.setVisible(cmp is not None)
        self._sync_compact()
        self.mother.set_structure(cmp.a if cmp is not None else None)
        self.daughter.set_structure(cmp.b if cmp is not None else None)
        self._rebuild(expanded, current, had_model, default_expand=new_comparison)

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
                           needle=self._search_folded)
        self._kind_model = model
        self.kind_view.setModel(model)
        # Un modèle neuf laisse Qt sélectionner la première ligne : l'explorateur doit
        # s'ouvrir neutre, sans faire passer la racine pour une différence.
        self.kind_view.setCurrentIndex(QModelIndex())
        self._pending_kind = None
        if old is not None and old is not model:
            old.deleteLater()

    def _build_face_view(self) -> None:
        """Construit (ou reconstruit) les deux modèles du face-à-face."""
        if self._cmp is None:
            return
        self.view.set_comparison(self._cmp, self._roots, self._only_differences,
                                 needle=self._search_folded)
        self._face_built = True
        self._pending_face = None

    def _apply_kind_expansion(self, meta: dict) -> None:
        """Applique à l'explorateur l'état de dépliage prévu par la reconstruction."""
        if not self._roots:
            return
        if self._search_folded:
            if self._tree_mode == "kinds":
                self.kind_view.expand_search()
            return
        if meta.get("restore_exact"):
            self.kind_view.restore_expanded(meta["expanded"])
            self.kind_view.restore_expanded_categories(meta["categories"])
            return
        # Une nouvelle comparaison ouvre d'emblée le chemin de ses écarts, puis
        # laisse les dossiers et familles identiques repliés. Sans écart, seuls les
        # dossiers s'ouvrent : les noms des familles se chargent au dépliage, même
        # avec l'audit du contenu, pour qu'un grand dossier reste réactif.
        opened = meta.get("default_expand") and self.kind_view.expand_differences()
        if not opened:
            if self._only_differences or not meta.get("had_model"):
                self.kind_view.expand_folders_only()
            else:
                self.kind_view.restore_expanded(meta["expanded"])
                self.kind_view.restore_expanded_categories(meta["categories"])

    def _apply_face_expansion(self, meta: dict) -> None:
        """Applique au face-à-face l'état de dépliage prévu par la reconstruction."""
        if not self._roots:
            return
        if self._search_folded:
            if self._tree_mode == "folders":
                self.view.expand_search()
            return
        if meta.get("restore_exact"):
            self.view.restore_expanded(meta["expanded"])
            self.view.restore_expanded_categories(meta["categories"])
            return
        opened = meta.get("default_expand") and self.view.expand_differences()
        if not opened:
            if self._only_differences or not meta.get("had_model") or not meta["expanded"]:
                self.view.expand_folders_only()
            else:
                self.view.restore_expanded(meta["expanded"])
                self.view.restore_expanded_categories(meta["categories"])

    def _rebuild(self, expanded: set[str] | None = None, current: str = "",
                 had_model: bool = False, restore_exact: bool = False,
                 default_expand: bool = False) -> None:
        """Reconstruit la vue active ; l'autre vue n'est construite qu'à son affichage."""
        self._nav_targets_cache = None
        kind_expanded = self.kind_view.expanded_folders()
        kind_categories = self.kind_view.expanded_categories()
        kind_had_model = self._kind_model is not None
        face_expanded = self.view.expanded_folders()
        face_categories = self.view.expanded_categories()
        face_had_model = self._face_built
        # Les anciens modèles sont parents de ce widget : setModel() ne les détruit pas.
        # Sans cette libération, chaque recherche ou bascule laisse un modèle complet en mémoire.
        old_kind, old_model = self._kind_model, self._model
        if self._cmp is None:
            self._model = _CompareModel([], None, self)
            self._kind_model = None
            self.view.set_comparison(None, [])
            self.kind_view.setModel(None)
            self._face_built = False
            self._roots = []
            self._pending_kind = self._pending_face = None
            self._pre_search_kind = self._pre_search_face = None
            if old_kind is not None:
                old_kind.deleteLater()
            if old_model is not None:
                old_model.deleteLater()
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
        self._search_matches = matches
        self._search_no_match = bool(self._search_folded and all_roots and not roots)
        self._model = _CompareModel(roots, self._cmp, self)
        if old_model is not None and old_model is not self._model:
            old_model.deleteLater()

        active = self._tree_mode
        if self._search_folded:
            # Pendant une recherche, la vue masquée retrouve l'état d'avant la
            # recherche ; quand elle deviendra visible, elle s'ouvrira elle-même sur
            # les résultats. Une seule vue est reconstruite maintenant.
            pre_k = self._pre_search_kind or (kind_expanded, kind_categories)
            pre_f = self._pre_search_face or (face_expanded, face_categories)
            kind_meta = {"expanded": pre_k[0], "categories": pre_k[1],
                         "had_model": kind_had_model, "default_expand": False,
                         "restore_exact": False}
            face_meta = {"expanded": pre_f[0], "categories": pre_f[1],
                         "had_model": face_had_model, "default_expand": False,
                         "restore_exact": False}
        elif restore_exact and expanded is not None:
            # Retour à l'état d'avant la recherche : chaque vue retrouve son propre
            # dépliage et ses familles ouvertes (pas ceux de la vue active).
            pre_k = self._pre_search_kind or (expanded, self._kind_categories_before_search)
            pre_f = self._pre_search_face or (
                expanded if active == "folders" else face_expanded,
                self._face_categories_before_search)
            kind_meta = {"expanded": pre_k[0], "categories": pre_k[1], "had_model": True,
                         "default_expand": False, "restore_exact": True}
            face_meta = {"expanded": pre_f[0], "categories": pre_f[1], "had_model": True,
                         "default_expand": False, "restore_exact": True}
        else:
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
        else:
            self._build_face_view()
            self._apply_face_expansion(face_meta)
            self._pending_kind = kind_meta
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

    def row_count(self) -> int:
        """Lignes visibles dans la vue arbre active (les types compris)."""
        if self._tree_mode == "kinds":
            return self.kind_view.row_count()
        return self.view.row_count()

    def active_view(self) -> QWidget:
        """Vue actuellement affichée : explorateur par type ou face-à-face complet."""
        return self.kind_view if self._tree_mode == "kinds" else self.view

    def tree_mode(self) -> str:
        """Mode de la vue arbre : « kinds » (défaut) ou « folders »."""
        return self._tree_mode

    def folders(self) -> list[str]:
        """Clés des dossiers affichés, dans l'ordre de l'arbre."""
        return [node.folder for node in self._model.nodes()] if self._model is not None else []

    def counts(self) -> dict[str, int]:
        """Nombre de dossiers par état, sur toute la comparaison (indépendamment de la recherche)."""
        result = {state: 0 for state in _STATE_STYLE}
        if self._cmp is not None:
            for row in self._cmp.rows:
                state = eng.row_state(self._cmp, row)
                if state == eng.STATE_INACCESSIBLE:
                    state = eng.STATE_DIFF             # un dossier illisible compte comme différent
                result[state] = result.get(state, 0) + 1
        return result

    def expand_all(self) -> None:
        """Déplie la vue active seulement : la vue cachée reste légère."""
        if self._tree_mode == "kinds":
            self.kind_view.expandAll()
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
        target = Path(path)
        media = eng.file_category(target.name) in (eng.FILE_KIND_IMAGES, eng.FILE_KIND_VIDEOS,
                                                   eng.FILE_KIND_AUDIO)
        if not (target.is_file() and (media or target.suffix.lower() in OPENABLE_EXTS)):
            target = target.parent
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
        summary = eng.content_summary(cmp) if cmp.compare_content else None
        file_diffs = summary.different_files if summary is not None else 0
        unverified = summary.unverified_files if summary is not None else 0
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
        summary = eng.content_summary(self._cmp) if content else None
        files = summary.different_files if summary is not None else 0
        unverified = summary.unverified_files if summary is not None else 0
        if files and unverified == files:
            file_label = (QCoreApplication.translate("ScopeTree", "fichier non vérifié")
                          if files == 1 else QCoreApplication.translate("ScopeTree", "fichiers non vérifiés"))
            level = "warn"
        else:
            file_label = (QCoreApplication.translate("ScopeTree", "fichier différent")
                          if files == 1 else QCoreApplication.translate("ScopeTree", "fichiers différents"))
            level = "err" if files else "neutre"
        self.chip_files.set_state(f"{_num(files)} {file_label}", level)
        self.chip_files.setVisible(content)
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
        self.chip_files.setToolTip(tip_files)
        visible = self._model.nodes() if self._model is not None else []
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
        if self._cmp is None or self._model is None:
            return []
        targets: list[_NavTarget] = []
        hidden: set[str] = set()
        for order, node in enumerate(self._model.nodes()):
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
                for file_row in eng.file_rows(self._cmp, node.folder, kind_row.kind):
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
        if not folder or self._model is None:
            return None
        for order, node in enumerate(self._model.nodes()):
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
