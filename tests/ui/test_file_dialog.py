from __future__ import annotations

import os
import time
import xml.etree.ElementTree as ET

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEventLoop, QSize, QTimer
from PySide6.QtGui import QIcon, QImage
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QListView,
    QSplitter,
    QToolButton,
    QTreeView,
)

from azimut.core import i18n
from azimut.ui.file_dialog import (
    _BUTTON_ICONS,
    _NAME_MAX_LINES,
    _NAME_MAX_SHARE,
    _OTHER_MAX_LINES,
    _OTHER_MAX_SHARE,
    _SIDEBAR_MAX_LINES,
    _SIDEBAR_MAX_SHARE,
    FileDialog,
    FolderDialog,
    _column_widths,
    _themed_icon,
    choose_directory,
    choose_file,
    choose_files,
    choose_save_file,
    media_filter,
)


FILE_DIALOG_SOURCES = {
    "Emplacement :",
    "Nom du fichier :",
    "Types de fichiers :",
    "Dossier :",
    "Ouvrir",
    "Enregistrer",
    "Choisir",
    "Annuler",
    "Dossiers",
    "Tous les fichiers (*)",
    "Médias ({patterns});;Tous les fichiers (*)",
    "Retour",
    "Avancer",
    "Dossier parent",
    "Nouveau dossier",
    "Vue en liste",
    "Vue détaillée",
}

CALLER_SOURCES = {
    "TakeoutWindow": ("Importer des fichiers", "Importer le dossier de l'export Google Photos"),
    "ConvertWindow": ("Importer des fichiers", "Importer un dossier"),
    "RenameWindow": ("Importer des fichiers", "Importer un dossier", "Exporter le plan", "CSV (*.csv)"),
    "TagsWindow": ("Importer des fichiers", "Importer un dossier"),
    "ScopeWindow": ("Importer des fichiers", "Importer un dossier", "Exporter les résultats", "Texte (*.txt)"),
    "DedupWindow": ("Importer un dossier", "Exporter le rapport", "Fichiers CSV (*.csv)"),
}


def _has_visible_pixels(image: QImage) -> bool:
    return any(image.pixelColor(x, y).alpha() for y in range(image.height()) for x in range(image.width()))


def test_folder_dialog_uses_themed_toolbar_icons(qapp, tmp_path):
    dialog = FolderDialog(None, "Choisir un dossier", str(tmp_path))
    assert dialog.testOption(QFileDialog.Option.DontUseNativeDialog)
    assert dialog.fileMode() == QFileDialog.FileMode.Directory
    assert dialog.testOption(QFileDialog.Option.ShowDirsOnly)
    dialog.show()
    qapp.processEvents()
    try:
        buttons = {button.objectName(): button for button in dialog.findChildren(QToolButton)}
        for object_name, icon_name in _BUTTON_ICONS.items():
            button = buttons[object_name]
            normal = button.icon().pixmap(QSize(16, 16))
            disabled = button.icon().pixmap(QSize(16, 16), QIcon.Mode.Disabled)
            assert _has_visible_pixels(normal.toImage())
            assert _has_visible_pixels(disabled.toImage())
            assert normal.toImage() == _themed_icon(icon_name).pixmap(QSize(16, 16)).toImage()
        assert buttons["backButton"].toolTip() == "Retour"
        assert buttons["newFolderButton"].toolTip() == "Nouveau dossier"
    finally:
        dialog.close()


def test_file_dialog_translates_its_internal_labels(qapp):
    dialog = FileDialog(None, "Choisir un fichier")
    try:
        assert dialog.labelText(QFileDialog.DialogLabel.LookIn) == "Emplacement :"
        assert dialog.labelText(QFileDialog.DialogLabel.FileName) == "Nom du fichier :"
        assert dialog.labelText(QFileDialog.DialogLabel.FileType) == "Types de fichiers :"
        assert dialog.labelText(QFileDialog.DialogLabel.Accept) == "Ouvrir"
        assert dialog.labelText(QFileDialog.DialogLabel.Reject) == "Annuler"
        assert dialog.nameFilters() == ["Tous les fichiers (*)"]
    finally:
        dialog.close()

    folder = FolderDialog(None, "Choisir un dossier")
    try:
        assert folder.labelText(QFileDialog.DialogLabel.FileName) == "Dossier :"
        assert folder.labelText(QFileDialog.DialogLabel.Accept) == "Choisir"
        assert folder.nameFilters() == ["Dossiers"]
    finally:
        folder.close()

    save = FileDialog(None, "Enregistrer un fichier",
                      file_mode=QFileDialog.FileMode.AnyFile,
                      accept_mode=QFileDialog.AcceptMode.AcceptSave)
    try:
        assert save.labelText(QFileDialog.DialogLabel.Accept) == "Enregistrer"
    finally:
        save.close()


def test_file_dialog_labels_follow_the_selected_language(qapp):
    i18n.install(qapp, "en")
    try:
        dialog = FileDialog(None, "Choose a file")
        try:
            assert dialog.labelText(QFileDialog.DialogLabel.LookIn) == "Location:"
            assert dialog.labelText(QFileDialog.DialogLabel.FileName) == "File name:"
            assert dialog.labelText(QFileDialog.DialogLabel.FileType) == "Files of type:"
            assert dialog.labelText(QFileDialog.DialogLabel.Accept) == "Open"
            assert dialog.labelText(QFileDialog.DialogLabel.Reject) == "Cancel"
            assert dialog.nameFilters() == ["All files (*)"]
            dialog.show()
            qapp.processEvents()
            buttons = {button.objectName(): button for button in dialog.findChildren(QToolButton)}
            assert buttons["backButton"].toolTip() == "Back"
            assert buttons["detailModeButton"].toolTip() == "Details view"
        finally:
            dialog.close()

        folder = FolderDialog(None, "Choose a folder")
        try:
            assert folder.labelText(QFileDialog.DialogLabel.FileName) == "Folder:"
            assert folder.labelText(QFileDialog.DialogLabel.Accept) == "Choose"
            assert folder.nameFilters() == ["Folders"]
        finally:
            folder.close()

        save = FileDialog(None, "Save a file",
                          file_mode=QFileDialog.FileMode.AnyFile,
                          accept_mode=QFileDialog.AcceptMode.AcceptSave)
        try:
            assert save.labelText(QFileDialog.DialogLabel.Accept) == "Save"
        finally:
            save.close()
        assert media_filter("*.jpg") == "Media (*.jpg);;All files (*)"
        assert QCoreApplication.translate("TakeoutWindow", "Importer des fichiers") == "Import files"
        assert QCoreApplication.translate("ScopeWindow", "Exporter les résultats") == "Export results"
        assert QCoreApplication.translate("RenameWindow", "CSV (*.csv)") == "CSV (*.csv)"
    finally:
        i18n.uninstall(qapp)


def test_file_dialog_sources_are_translated_in_every_catalog():
    """Chaque libellé interne existe et est traduit dans les 27 catalogues."""
    for path in sorted(i18n.translations_dir().glob("azimut_*.ts")):
        root = ET.parse(path).getroot()
        context = next((ctx for ctx in root.findall("context")
                        if ctx.findtext("name") == "FileDialog"), None)
        assert context is not None, path.name
        messages = {msg.findtext("source"): msg.find("translation")
                    for msg in context.findall("message")}
        for source in FILE_DIALOG_SOURCES:
            translation = messages.get(source)
            assert translation is not None, f"{path.name}: {source!r} manque"
            assert translation.text and translation.text.strip(), f"{path.name}: {source!r} vide"
            assert translation.get("type") != "unfinished", f"{path.name}: {source!r} inachevé"
        assert "{patterns}" in messages["Médias ({patterns});;Tous les fichiers (*)"].text

        for context_name, sources in CALLER_SOURCES.items():
            context = next((ctx for ctx in root.findall("context")
                            if ctx.findtext("name") == context_name), None)
            assert context is not None, f"{path.name}: contexte {context_name} absent"
            messages = {msg.findtext("source"): msg.find("translation")
                        for msg in context.findall("message")}
            for source in sources:
                translation = messages.get(source)
                assert translation is not None, f"{path.name}: {context_name}/{source!r} manque"
                assert translation.text and translation.text.strip(), f"{path.name}: {context_name}/{source!r} vide"
                assert translation.get("type") != "unfinished", f"{path.name}: {context_name}/{source!r} inachevé"


def test_choose_directory_returns_the_selected_folder(monkeypatch, tmp_path):
    monkeypatch.setattr(FolderDialog, "exec", lambda self: QDialog.DialogCode.Accepted)
    monkeypatch.setattr(FolderDialog, "selectedFiles", lambda self: [str(tmp_path)])
    assert choose_directory(None, "Choisir un dossier", str(tmp_path)) == str(tmp_path)


def test_choose_directory_returns_empty_on_cancel(monkeypatch):
    monkeypatch.setattr(FolderDialog, "exec", lambda self: QDialog.DialogCode.Rejected)
    assert choose_directory(None, "Choisir un dossier") == ""


def test_choose_files_returns_all_selected_paths(monkeypatch, tmp_path):
    first, second = tmp_path / "a.jpg", tmp_path / "b.jpg"
    monkeypatch.setattr(FileDialog, "exec", lambda self: QDialog.DialogCode.Accepted)
    monkeypatch.setattr(FileDialog, "selectedFiles", lambda self: [str(first), str(second)])
    assert choose_files(None, "Choisir des fichiers", str(tmp_path)) == [str(first), str(second)]


def test_choose_file_and_save_file_handle_cancel(monkeypatch):
    monkeypatch.setattr(FileDialog, "exec", lambda self: QDialog.DialogCode.Rejected)
    assert choose_file(None, "Choisir un fichier") == ""
    assert choose_save_file(None, "Enregistrer") == ""


def test_choose_file_and_save_file_return_first_selection(monkeypatch, tmp_path):
    target = tmp_path / "rapport.csv"
    monkeypatch.setattr(FileDialog, "exec", lambda self: QDialog.DialogCode.Accepted)
    monkeypatch.setattr(FileDialog, "selectedFiles", lambda self: [str(target)])
    assert choose_file(None, "Choisir un fichier") == str(target)
    assert choose_save_file(None, "Enregistrer", str(target)) == str(target)


# ── Largeurs adaptatives ────────────────────────────────────────────────────
def _pump(qapp, milliseconds: int = 120) -> None:
    loop = QEventLoop()
    QTimer.singleShot(milliseconds, loop.quit)
    loop.exec()
    qapp.processEvents()


def _wait_for_rows(qapp, dialog, expected: int, timeout: float = 5.0) -> QTreeView:
    tree = dialog.findChild(QTreeView, "treeView")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if tree is not None and tree.model() is not None:
            if tree.model().rowCount(tree.rootIndex()) >= expected:
                _pump(qapp, 120)
                return tree
        _pump(qapp, 20)
    raise AssertionError("le modèle du sélecteur ne s'est pas chargé")


def test_column_widths_follow_content_with_caps_and_no_needless_overflow():
    line = 17
    ideals = [466, 60, 80, 120]
    minimums = [82, 52, 57, 112]
    widths = _column_widths(ideals, minimums, 600, line)
    assert sum(widths) == 600
    assert widths[0] <= min(round(600 * _NAME_MAX_SHARE), line * _NAME_MAX_LINES)
    assert widths[0] > 300

    wide = _column_widths([5000, 60, 80, 120], minimums, 2000, line)
    assert wide[0] == line * _NAME_MAX_LINES          # plafond du nom
    assert wide[-1] == 120                            # la dernière colonne ne gonfle pas
    assert sum(wide) <= 2000

    narrow = _column_widths([5000, 60, 80, 120], minimums, 200, line)
    assert narrow == minimums                         # jamais moins que les en-têtes lisibles

    larger = _column_widths([5000, 60, 80, 120], [120, 70, 80, 150], 2000, 30)
    assert larger[0] == 30 * _NAME_MAX_LINES          # le plafond suit la taille de police


def test_detail_columns_fit_names_without_overflow(qapp, tmp_path):
    for folder_mode in (False, True):
        work = tmp_path / ("dossiers" if folder_mode else "fichiers")
        work.mkdir()
        if folder_mode:
            long_name = "dossier_" + "nom_tres_long_" * 10
            (work / long_name).mkdir()
        else:
            long_name = "fichier_" + "nom_tres_long_" * 10 + ".txt"
            (work / long_name).write_text("x")
        (work / "court.txt").write_text("x")
        dialog_cls = FolderDialog if folder_mode else FileDialog
        dialog = dialog_cls(None, "Choisir", str(work))
        dialog.resize(900, 520)
        dialog.show()
        dialog.setViewMode(QFileDialog.ViewMode.Detail)
        try:
            tree = _wait_for_rows(qapp, dialog, 1 if folder_mode else 2)
            _pump(qapp, 120)
            header = tree.header()
            widths = [header.sectionSize(i) for i in range(header.count())]
            view_width = tree.viewport().width()
            line = tree.fontMetrics().height()
            cap = min(round(view_width * _NAME_MAX_SHARE), line * _NAME_MAX_LINES)
            other_cap = min(round(view_width * _OTHER_MAX_SHARE),
                            line * _OTHER_MAX_LINES)
            assert len(widths) == 4
            assert tree.horizontalScrollBar().maximum() == 0
            assert sum(widths) <= view_width
            assert widths[0] <= max(cap, header.sectionSizeHint(0))
            assert widths[0] > 350              # mieux que la largeur fixe de 245 px
            assert all(width <= max(other_cap, header.sectionSizeHint(i))
                       for i, width in enumerate(widths[1:], start=1))

            dialog.resize(1500, 600)
            _pump(qapp, 150)
            wide_widths = [header.sectionSize(i) for i in range(header.count())]
            wide_view = tree.viewport().width()
            wide_cap = min(round(wide_view * _NAME_MAX_SHARE), line * _NAME_MAX_LINES)
            wide_other_cap = min(round(wide_view * _OTHER_MAX_SHARE),
                                 line * _OTHER_MAX_LINES)
            assert wide_widths[0] == wide_cap
            assert wide_widths[-1] <= max(wide_other_cap, header.sectionSizeHint(3))
            assert tree.horizontalScrollBar().maximum() == 0
            assert sum(wide_widths) <= wide_view
        finally:
            dialog.close()


def test_detail_columns_keep_a_medium_name_fully_visible(qapp, tmp_path):
    medium = "compte_rendu_reunion_trimestrielle_2026.pdf"
    (tmp_path / medium).write_text("x")
    dialog = FileDialog(None, "Choisir un fichier", str(tmp_path))
    dialog.resize(1000, 520)
    dialog.show()
    dialog.setViewMode(QFileDialog.ViewMode.Detail)
    try:
        tree = _wait_for_rows(qapp, dialog, 1)
        _pump(qapp, 120)
        header = tree.header()
        name_width = header.sectionSize(0)
        text_width = tree.fontMetrics().horizontalAdvance(medium)
        line = tree.fontMetrics().height()
        cap = min(round(tree.viewport().width() * _NAME_MAX_SHARE),
                  line * _NAME_MAX_LINES)
        assert name_width >= text_width
        assert name_width < cap             # un nom moyen ne fait pas grossir jusqu'au plafond
        assert tree.horizontalScrollBar().maximum() == 0
    finally:
        dialog.close()


def test_list_and_sidebar_fit_names_with_caps(qapp, tmp_path):
    very_long = "fichier_" + "tres_long_nom_" * 12 + ".txt"
    (tmp_path / very_long).write_text("x")
    (tmp_path / "court.txt").write_text("x")
    dialog = FileDialog(None, "Choisir un fichier", str(tmp_path))
    dialog.resize(800, 480)
    dialog.show()
    dialog.setViewMode(QFileDialog.ViewMode.List)
    try:
        _wait_for_rows(qapp, dialog, 2)
        _pump(qapp, 150)
        sidebar = dialog.findChild(QListView, "sidebar")
        splitter = dialog.findChild(QSplitter, "splitter")
        assert sidebar is not None and splitter is not None
        sizes = splitter.sizes()
        line = sidebar.fontMetrics().height()
        cap = min(round(splitter.width() * _SIDEBAR_MAX_SHARE),
                  line * _SIDEBAR_MAX_LINES)
        ideal = sidebar.sizeHintForColumn(0)
        assert sizes[0] <= cap + 2
        assert sizes[0] >= min(ideal, cap)

        view = dialog.findChild(QListView, "listView")
        assert view is not None and view.isVisible()
        view_width = view.viewport().width()
        assert view.gridSize().width() == view_width
        assert 0 < view.gridSize().height() <= 80
        model = view.model()
        for row in range(model.rowCount(view.rootIndex())):
            rect = view.visualRect(model.index(row, 0, view.rootIndex()))
            assert rect.width() <= view_width
        assert view.horizontalScrollBar().maximum() == 0

        dialog.resize(520, 400)
        _pump(qapp, 150)
        assert view.gridSize().width() == view.viewport().width()

        dialog.setViewMode(QFileDialog.ViewMode.Detail)
        _pump(qapp, 150)
        tree = dialog.findChild(QTreeView, "treeView")
        assert tree is not None and tree.isVisible()
        header = tree.header()
        assert sum(header.sectionSize(i) for i in range(header.count())) <= tree.viewport().width()
        assert tree.horizontalScrollBar().maximum() == 0
    finally:
        dialog.close()


def test_splitter_drag_refits_columns_list_and_keeps_sidebar(qapp, tmp_path):
    very_long = "fichier_" + "tres_long_nom_" * 12 + ".txt"
    (tmp_path / very_long).write_text("x")
    (tmp_path / "court.txt").write_text("x")
    dialog = FileDialog(None, "Choisir un fichier", str(tmp_path))
    dialog.resize(900, 520)
    dialog.show()
    dialog.setViewMode(QFileDialog.ViewMode.Detail)
    try:
        tree = _wait_for_rows(qapp, dialog, 2)
        _pump(qapp, 120)
        splitter = dialog.findChild(QSplitter, "splitter")
        header = tree.header()
        before = splitter.sizes()[0]
        splitter.moveSplitter(before + 70, 1)
        _pump(qapp, 150)
        assert splitter.sizes()[0] >= before + 40
        assert sum(header.sectionSize(i) for i in range(header.count())) <= tree.viewport().width()
        assert tree.horizontalScrollBar().maximum() == 0

        dialog.setViewMode(QFileDialog.ViewMode.List)
        _pump(qapp, 150)
        view = dialog.findChild(QListView, "listView")
        assert view is not None and view.gridSize().width() == view.viewport().width()
        pulled = splitter.sizes()[0]
        splitter.moveSplitter(max(10, pulled - 90), 1)
        _pump(qapp, 150)
        assert splitter.sizes()[0] < pulled - 40
        assert view.gridSize().width() == view.viewport().width()

        kept = splitter.sizes()[0]
        dialog.resize(1050, 520)
        _pump(qapp, 150)
        assert abs(splitter.sizes()[0] - kept) <= 2
        assert view.gridSize().width() == view.viewport().width()
    finally:
        dialog.close()
