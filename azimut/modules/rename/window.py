"""Fenêtre d'Azimut Rename : propose, vérifie puis applique des noms contenant la date de prise de vue."""
from __future__ import annotations

import csv
import io
import os
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import (QAbstractTableModel, QCoreApplication, QItemSelectionModel, QModelIndex,
                            QT_TRANSLATE_NOOP, Qt, QTimer, QUrl)
from PySide6.QtGui import QCloseEvent, QDesktopServices
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QDialogButtonBox, QFrame, QHeaderView,
                               QLabel, QLineEdit, QMessageBox, QPushButton, QScrollArea, QTableView, QVBoxLayout,
                               QWidget)

from azimut.core import binaries
from azimut.core.binaries import BinaryNotFoundError
from azimut.core.fsutil import atomic_write_text, path_key
from azimut.core.logs import get_logger
from azimut.core.module_spec import ModuleSpec
from azimut.core.prefs import Preferences
from azimut.core.screenfit import fit_to_screen
from azimut.core.storage import get_storage
from azimut.modules.rename import MODULE, engine as eng
from azimut.modules.rename.workers import ApplyWorker, ScanResult, ScanWorker, UndoWorker
from azimut.ui.controls import (CheckBox, HoldConfirmButton, NoWheelComboBox, fit_combo_to_panel,
                                 set_action_available)
from azimut.ui.file_dialog import choose_directory, choose_files, choose_save_file, media_filter
from azimut.ui.flow_layout import FlowLayout
from azimut.ui.module_window import ModuleWindow
from azimut.ui.widgets import Card, Column, DataTable, DropZone, MediaPreview, plain_message

_log = get_logger("rename.window")

COLUMNS = [
    Column("check", QT_TRANSLATE_NOOP("RenameWindow", "Sél."), width=56, align="center"),
    Column("before_dir", QT_TRANSLATE_NOOP("RenameWindow", "Dossier avant"), width=114),
    Column("before_name", QT_TRANSLATE_NOOP("RenameWindow", "Nom avant"), width=250, stretch=True),
    Column("after_dir", QT_TRANSLATE_NOOP("RenameWindow", "Dossier après"), width=114),
    Column("after_name", QT_TRANSLATE_NOOP("RenameWindow", "Nom après"), width=250, stretch=True),
    Column("date", QT_TRANSLATE_NOOP("RenameWindow", "Date retenue"), width=150),
    Column("status", QT_TRANSLATE_NOOP("RenameWindow", "Statut"), width=150),
]
FILTERS = (
    QT_TRANSLATE_NOOP("RenameWindow", "À renommer"),
    QT_TRANSLATE_NOOP("RenameWindow", "Tout"),
    QT_TRANSLATE_NOOP("RenameWindow", "Déjà conformes"),
    QT_TRANSLATE_NOOP("RenameWindow", "Ignorés (décochés)"),
    QT_TRANSLATE_NOOP("RenameWindow", "Sans date"),
    QT_TRANSLATE_NOOP("RenameWindow", "Date de modification (à vérifier)"),
    QT_TRANSLATE_NOOP("RenameWindow", "Nom invalide"),
)
_Yes, _No = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
STATUS_TEXT = {
    eng.STATUS_RENAME: QT_TRANSLATE_NOOP("RenameWindow", "À renommer"),
    eng.STATUS_OK: QT_TRANSLATE_NOOP("RenameWindow", "Déjà conforme"),
    eng.STATUS_SKIPPED: QT_TRANSLATE_NOOP("RenameWindow", "Ignoré (décoché)"),
    eng.STATUS_NO_DATE: QT_TRANSLATE_NOOP("RenameWindow", "Sans date — ignoré"),
    eng.STATUS_INVALID: QT_TRANSLATE_NOOP("RenameWindow", "Nom invalide — ignoré"),
}
SOURCE_TEXT = {
    eng.SOURCE_META: QT_TRANSLATE_NOOP("RenameWindow", "métadonnées"),
    eng.SOURCE_MTIME: QT_TRANSLATE_NOOP("RenameWindow", "date de modification (à vérifier)"),
}


def _translate_label(text: str) -> str:
    """Traduit un libellé extrait par ``QT_TRANSLATE_NOOP`` au moment de l'affichage."""
    return QCoreApplication.translate("RenameWindow", text)


def _columns() -> list[Column]:
    return [replace(column, title=_translate_label(column.title)) for column in COLUMNS]


def _passes(row: eng.RenameRow, index: int) -> bool:
    return [row.status == eng.STATUS_RENAME, True, row.status == eng.STATUS_OK,
            row.status == eng.STATUS_SKIPPED, row.status == eng.STATUS_NO_DATE,
            row.source == eng.SOURCE_MTIME, row.status == eng.STATUS_INVALID][index]


class _ConfirmModel(QAbstractTableModel):
    """Modèle léger de la confirmation : affiche un grand lot sans construire tout le texte d'un coup."""

    def __init__(self, rows: list[eng.RenameRow], display, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._rows = rows
        self._display = display

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else 2

    def headerData(self, section: int, orientation: Qt.Orientation,
                   role: int = Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            return (QCoreApplication.translate("RenameWindow", "Avant") if section == 0
                    else QCoreApplication.translate("RenameWindow", "Après"))
        return None

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        if role != Qt.ItemDataRole.DisplayRole or not index.isValid():
            return None
        r = self._rows[index.row()]
        return self._display(r.path if index.column() == 0 else r.new_path)


class RenameWindow(ModuleWindow):
    """Renommage par lots selon la date de prise de vue, avec confirmation détaillée et annulation."""

    def __init__(self, spec: ModuleSpec = MODULE, parent: QWidget | None = None) -> None:
        super().__init__(spec, parent)
        self._rows: list[eng.RenameRow] = []
        self._entries: dict[str, dict[str, int]] = {}
        self._visible: list[int] = []
        self._base_dir: Path | None = None
        self._folder: Path | None = None
        self._scan_paths: list[Path] = []
        self._exiftool: Path | None = None
        self._applied: dict[int, eng.RenameRow] = {}
        self._preview_path: Path | None = None
        self._restoring_view = False
        self._pending_prefs: dict[str, object] = {}
        self._prefs_timer = QTimer(self)
        self._prefs_timer.setSingleShot(True)
        self._prefs_timer.setInterval(300)
        self._prefs_timer.timeout.connect(self._flush_pending_prefs)
        self._recalc_timer = QTimer(self)
        self._recalc_timer.setSingleShot(True)
        self._recalc_timer.setInterval(180)
        self._recalc_timer.timeout.connect(self._recompute)
        self._rescan_after_undo = False
        self.set_run_label(self.tr("Démarrer le renommage"))
        self._build_ui()
        self._undo_btn = self.add_action_button(
            self.tr("Annuler le dernier renommage"), self._undo_last, kind="secondary",
            tooltip=self.tr("Rend leur ancien nom aux fichiers du dernier renommage"),
            button_class=HoldConfirmButton)
        self._undo_btn.set_action_icon("arrow-left")
        self.add_action_button(self.tr("Exporter le plan (CSV)…"), self._export_plan, kind="secondary")
        self.show_binary_status(("exiftool", "ffmpeg"))
        self._ensure_exiftool(quiet=False)
        self._refresh_undo_button()
        self._refresh_run_state()
        self._install_basic_focus_shortcut()
        self._resize_base = (1250, 800)
        self._apply_window_limits()
        self.resize(*fit_to_screen(*self._resize_base, self._available_screen()))

    # ── Interface ───────────────────────────────────────────────────────────
    def _build_ui(self) -> None:
        central = QWidget()
        lay = QVBoxLayout(central)
        self.drop = DropZone(self.tr("Glissez ici des fichiers ou un dossier de photos, vidéos ou fichiers audio à renommer"),
                             accept_dirs=True, accept_files=True, extensions=eng.SUPPORTED_EXTS)
        self.drop.pathsDropped.connect(self.open_paths)
        lay.addWidget(self.drop)

        # En flux : les trois boutons passent à la ligne plutôt que d'être rognés
        # quand le panneau latéral et le zoom réduisent la place disponible.
        bar = FlowLayout(h_spacing=8, v_spacing=6)
        bar.addWidget(QLabel(self.tr("Afficher :")))
        self.cmb_filter = NoWheelComboBox()
        self.cmb_filter.addItems([_translate_label(label) for label in FILTERS])
        self.cmb_filter.currentIndexChanged.connect(self._on_filter_changed)
        bar.addWidget(self.cmb_filter)
        self.btn_all = QPushButton(self.tr("Cocher la sélection"))
        self.btn_none = QPushButton(self.tr("Décocher la sélection"))
        # Uniquement les lignes surlignées dans le tableau, jamais toutes les lignes visibles.
        self.btn_all.clicked.connect(lambda: self._set_checked(self.table.selected_rows(), True))
        self.btn_none.clicked.connect(lambda: self._set_checked(self.table.selected_rows(), False))
        self.btn_clear = QPushButton(self.tr("Vider la liste"))
        self.btn_clear.clicked.connect(self._clear_list)
        bar.addWidget(self.btn_all)
        bar.addWidget(self.btn_none)
        bar.addWidget(self.btn_clear)
        lay.addLayout(bar)

        self.table = DataTable(_columns())
        self.table.set_empty_text(self.tr("Aucun fichier : ouvrez des photos, vidéos ou fichiers audio."))
        self.table.rowActivated.connect(lambda r: self._set_checked([r], None))
        self.table.selectionRowsChanged.connect(lambda _rows: self._on_selection())
        lay.addWidget(self.table, 1)
        self._refresh_check_buttons()
        self.lbl_summary = QLabel(self.tr("Aucun dossier analysé."))
        self.lbl_summary.setWordWrap(True)
        lay.addWidget(self.lbl_summary)
        lay.addWidget(self.action_bar)
        self.set_content(central)

        side = QWidget()
        sl = QVBoxLayout(side)
        p = self.prefs

        card = Card(self.tr("Nom proposé"))
        card.body_layout.addWidget(QLabel(self.tr("Format de la date")))
        self.cmb_format = NoWheelComboBox()
        date_labels = {
            "full": self.tr("AAAA-MM-JJ_HH-MM-SS   (2008-06-15_14-30-00)"),
            "compact": self.tr("AAAAMMJJ_HHMMSS   (20080615_143000)"),
            "day": self.tr("AAAA-MM-JJ   (jour seul, 2008-06-15)"),
        }
        self._date_examples: dict[str, str] = {}
        for fid in eng.DATE_FORMATS:
            full = date_labels.get(fid, fid)
            pattern, separator, example = full.partition("   (")
            if separator:
                example = example[:-1] if example.endswith(")") else example
            else:
                pattern, example = full, ""
            index = self.cmb_format.count()
            self.cmb_format.addItem(pattern, fid)
            self.cmb_format.setItemData(index, full, Qt.ItemDataRole.ToolTipRole)
            self._date_examples[fid] = example
        custom_index = self.cmb_format.count()
        self.cmb_format.addItem(self.tr("Personnalisé (ex. 2008.06.15)"), eng.DATE_FORMAT_CUSTOM)
        self.cmb_format.setItemData(custom_index,
                                    self.tr("Format personnalisé : écrivez les jetons dans le champ ci-dessous."),
                                    Qt.ItemDataRole.ToolTipRole)
        self.cmb_format.setCurrentIndex(max(0, self.cmb_format.findData(p.get("format", eng.DEFAULT_FORMAT))))
        # Les libellés de format sont longs : la liste ne doit pas élargir le panneau.
        fit_combo_to_panel(self.cmb_format)
        self.cmb_format.setToolTip(self.cmb_format.currentText())
        self.cmb_format.setAccessibleDescription(self.cmb_format.currentText())
        self.cmb_format.currentIndexChanged.connect(lambda _i: self._on_option("format", self.cmb_format.currentData()))
        self.cmb_format.currentIndexChanged.connect(self._sync_format_tooltip)
        self.date_example = QLabel()
        self.date_example.setProperty("role", "muted")
        self.date_example.setWordWrap(True)
        card.body_layout.addWidget(self.cmb_format)
        self.custom_format_label = QLabel(self.tr("Format personnalisé (jetons : %Y, %m, %d, %H, %M, %S)"))
        self.custom_format_label.setWordWrap(True)
        self.edit_date_format = QLineEdit()
        self.edit_date_format.setMaxLength(eng.CUSTOM_PATTERN_LIMIT)
        self.edit_date_format.setPlaceholderText(self.tr("%d.%m.%Y"))
        self.edit_date_format.setText(str(p.get("date_pattern", "") or eng.DEFAULT_DATE_PATTERN))
        self.edit_date_format.setToolTip(self.tr(
            "Jetons : %Y année, %m mois, %d jour, %H heure, %M minute, %S seconde. "
            "Exemple : %d.%m.%Y. Les caractères interdits dans un nom de fichier deviennent « _ »."))
        self.edit_date_format.textChanged.connect(self._on_date_pattern_changed)
        for widget in (self.custom_format_label, self.edit_date_format, self.date_example):
            card.body_layout.addWidget(widget)
        self._sync_format_tooltip()
        card.body_layout.addWidget(QLabel(self.tr("Modèle personnalisé (facultatif)")))
        self.edit_template = QLineEdit()
        self.edit_template.setPlaceholderText(self.tr("{type}_{prefix}_{date}_{index}"))
        self.edit_template.setToolTip(self.tr(
            "Remplace le format de date. Jetons : {date}, {prefix}, {type}, {index}. "
            "L'index est numéroté par dossier, dans l'ordre des dates."))
        self.edit_template.setText(str(p.get("template", "") or ""))
        self.edit_template.textChanged.connect(self._on_template_changed)
        card.body_layout.addWidget(self.edit_template)
        self.template_example = QLabel()
        self.template_example.setProperty("role", "muted")
        self.template_example.setWordWrap(True)
        card.body_layout.addWidget(self.template_example)
        self.cmb_format.currentIndexChanged.connect(self._sync_template_example)
        self._sync_template_example()
        self.chk_prefix = CheckBox(self.tr("Conserver le préfixe personnalisé"))
        self.chk_type = CheckBox(self.tr("Ajouter IMG / VID / AUD au début"))
        self.chk_mtime = CheckBox(self.tr("Sans métadonnées : utiliser la date de modification"))
        self.chk_recursive = CheckBox(self.tr("Inclure les sous-dossiers"))
        for chk, key, default in ((self.chk_prefix, "keep_prefix", True), (self.chk_type, "add_type", True),
                                  (self.chk_mtime, "use_mtime", False), (self.chk_recursive, "recursive", True)):
            chk.setChecked(bool(p.get(key, default)))
            chk.toggled.connect(lambda v, k=key: self._on_option(k, bool(v)))
            card.body_layout.addWidget(chk)
        sl.addWidget(card)

        card_p = Card(self.tr("Préfixe personnalisé"))
        self.edit_prefix = QLineEdit()
        self.edit_prefix.setPlaceholderText(self.tr("(aucun) — ex. Vacances Corse"))
        self.edit_prefix.returnPressed.connect(self._apply_prefix)
        self.btn_set_prefix = QPushButton(self.tr("Appliquer à la sélection"))
        self.btn_set_prefix.clicked.connect(self._apply_prefix)
        self.btn_auto_prefix = QPushButton(self.tr("Rétablir le préfixe automatique"))
        self.btn_auto_prefix.clicked.connect(self._reset_prefix)
        for w in (self.edit_prefix, self.btn_set_prefix, self.btn_auto_prefix):
            card_p.body_layout.addWidget(w)
        sl.addWidget(card_p)

        card_s = Card(self.tr("Sélection"))
        # Plus de boutons « Cocher / Décocher la sélection » ici : la barre au-dessus du tableau
        # porte déjà ces actions. La zone ne garde que l'aperçu (lecteur pour l'audio et la vidéo)
        # et les informations du fichier sélectionné.
        self.preview = MediaPreview(size=190, volume_controls=True)
        self.preview.open_btn.failed.connect(lambda msg: self.log_panel.append_log("WARN", msg))
        card_s.body_layout.addWidget(self.preview)
        self.lbl_info = QLabel()
        self.lbl_info.setTextFormat(Qt.TextFormat.PlainText)
        self.lbl_info.setWordWrap(True)
        card_s.body_layout.addWidget(self.lbl_info)
        hint = QLabel(self.tr("Entrée ou double-clic : cocher / décocher la ligne. Le contenu, les métadonnées et la date "
                      "de modification ne sont jamais touchés."))
        hint.setWordWrap(True)
        card_s.body_layout.addWidget(hint)
        sl.addWidget(card_s)
        sl.addStretch(1)
        scroll = QScrollArea()                                  # le panneau défile si la fenêtre est basse
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(side)
        self.set_side_panel(scroll, self.tr("Réglages"))
        self._lockables = [self.drop, self.cmb_format, self.edit_date_format, self.edit_template, self.chk_prefix,
                           self.chk_type, self.chk_mtime, self.chk_recursive, self.cmb_filter, self.edit_prefix,
                           self.btn_set_prefix, self.btn_auto_prefix, self.btn_clear, self.table]
        self.busyChanged.connect(lambda _busy: self._refresh_check_buttons())
        self._refresh_check_buttons()

    def _options(self) -> eng.Options:
        return eng.Options(fmt=str(self.cmb_format.currentData()), keep_prefix=self.chk_prefix.isChecked(),
                           add_type=self.chk_type.isChecked(), use_mtime=self.chk_mtime.isChecked(),
                           template=self.edit_template.text().strip(),
                           date_pattern=self.edit_date_format.text().strip())

    def _sync_format_tooltip(self, _index: int = 0) -> None:
        """Sépare le format de son exemple : la liste fermée reste lisible à 80 %."""
        fid = str(self.cmb_format.currentData())
        custom = fid == eng.DATE_FORMAT_CUSTOM
        self.custom_format_label.setVisible(custom)
        self.edit_date_format.setVisible(custom)
        if custom:
            pattern = self.edit_date_format.text()
            example = eng.format_date(datetime(2008, 6, 15, 14, 30, 0),
                                      eng.resolve_date_format(fid, pattern))
            if eng.is_valid_date_pattern(pattern):
                self.date_example.setText(example)
            else:
                self.date_example.setText(self.tr("Non valide — repli sur le format complet : {example}")
                                          .format(example=example))
        else:
            example = self._date_examples.get(fid, "")
            self.date_example.setText(str(example))
        full = (self.cmb_format.itemData(self.cmb_format.currentIndex(), Qt.ItemDataRole.ToolTipRole)
                or self.cmb_format.currentText())
        self.cmb_format.setToolTip(str(full))
        self.cmb_format.setAccessibleDescription(str(full))
        self.date_example.setVisible(bool(self.date_example.text()))

    def _queue_pref(self, key: str, value: object) -> None:
        """Retient une préférence saisie au clavier et reporte l'écriture disque."""
        self._pending_prefs[key] = value
        self._prefs_timer.start()

    def _flush_pending_prefs(self) -> None:
        """Écrit en une fois les préférences saisies depuis le dernier report."""
        if self._prefs_timer.isActive():
            self._prefs_timer.stop()
        if not self._pending_prefs:
            return
        pending, self._pending_prefs = self._pending_prefs, {}
        self.prefs.update(pending)

    def _schedule_recompute(self) -> None:
        """Reporte le recalcul d'une saisie en cours (une seule reconstruction après la frappe)."""
        if not self._rows:
            return
        self._recalc_timer.start()

    def _flush_recalc(self) -> None:
        """Applique tout de suite un recalcul encore reporté (avant d'agir sur les noms affichés)."""
        if self._recalc_timer.isActive():
            self._recalc_timer.stop()
            self._recompute()

    def _on_date_pattern_changed(self, text: str) -> None:
        """Un format personnalisé se voit tout de suite, sans attendre « Renommer »."""
        self._queue_pref("date_pattern", text)
        self._sync_format_tooltip()
        self._sync_template_example()
        if self.cmb_format.currentData() == eng.DATE_FORMAT_CUSTOM:
            self._schedule_recompute()

    def _on_template_changed(self, text: str) -> None:
        self._queue_pref("template", text)
        self._sync_template_example()
        self._schedule_recompute()

    def _sync_template_example(self, _index: int = 0) -> None:
        template = self.edit_template.text().strip()
        if not template:
            self.template_example.setText(self.tr(
                "Facultatif : {type}_{prefix}_{date}_{index} ; sans modèle, le format choisi s'applique."))
            return
        fid = str(self.cmb_format.currentData())
        fmt = eng.resolve_date_format(fid, self.edit_date_format.text())
        example = eng.render_template(template, datetime(2008, 6, 15, 14, 30, 0),
                                      prefix="Vacances", acronym="IMG", index=1, fmt=fmt)
        self.template_example.setText(self.tr("Exemple : {name}.jpg").format(name=example))

    def _on_option(self, key: str, value: object) -> None:
        self.prefs.set(key, value)
        if key == "use_mtime":
            for r in self._rows:
                if r.date_meta is None and r.date_mtime is not None:
                    r.checked = bool(value)
        if key != "recursive":
            self._recompute()

    # ── Binaire ─────────────────────────────────────────────────────────────
    def _ensure_exiftool(self, quiet: bool = True) -> Path | None:
        try:
            self._exiftool = binaries.require("exiftool")
        except BinaryNotFoundError as exc:
            self._exiftool = None
            if not quiet:
                self.log_panel.append_log("ERR", str(exc))
                self.log_panel.append_log("WARN", "Sans ExifTool, seule la date de modification des fichiers peut "
                                                  "servir (case « Sans métadonnées »). Indiquez son chemin dans "
                                                  "les Préférences.")
        return self._exiftool

    # ── Analyse ─────────────────────────────────────────────────────────────
    def on_open(self) -> None:
        self._flush_pending_prefs()
        prefs = Preferences.instance()
        start = str(prefs.get("last_dir", "") or "")
        patterns = " ".join(f"*{ext}" for ext in sorted(eng.SUPPORTED_EXTS))
        files = choose_files(self, self.tr("Importer des fichiers"), start,
                             media_filter(patterns))
        if files:
            prefs.set("last_dir", str(Path(files[0]).parent))
            self.open_paths(files)

    def on_open_folder(self) -> None:
        self._flush_pending_prefs()
        start = str(Preferences.instance().get("last_dir", "") or "")
        folder = choose_directory(self, self.tr("Importer un dossier"), start)
        if folder:
            Preferences.instance().set("last_dir", folder)
            self.open_paths([folder])

    def _normalize_targets(self, paths: list[str]) -> tuple[list[Path], list[str]]:
        """Chemins absolus existants, sans doublon, et chemins refusés (absents ou type spécial)."""
        targets: list[Path] = []
        rejected: list[str] = []
        seen: set[str] = set()
        for raw in paths:
            try:
                p = Path(os.path.abspath(os.path.expanduser(os.fspath(raw))))
            except (TypeError, ValueError, OSError):
                rejected.append(str(raw))
                continue
            if not (p.is_dir() or p.is_file()):
                rejected.append(str(p))
                continue
            key = path_key(p)
            if key in seen:
                continue
            seen.add(key)
            targets.append(p)
        return targets, rejected

    def open_paths(self, paths: list[str]) -> None:
        self._flush_pending_prefs()
        if not paths:
            return
        if self.is_busy():
            self.log_panel.append_log("WARN", "Un traitement est en cours : réessayez dans un instant.")
            return
        targets, rejected = self._normalize_targets(paths)
        if rejected:
            shown = ", ".join(rejected[:3]) + ("…" if len(rejected) > 3 else "")
            self.log_panel.append_log("WARN", f"Chemin(s) introuvable(s) ou ignoré(s) : {shown}")
        if not targets:
            self.log_panel.append_log("ERR", "Aucun chemin valide à analyser.")
            return
        first = targets[0]
        folder = first if first.is_dir() else first.parent
        self._scan_paths = list(targets)
        self._folder = folder
        self._ensure_exiftool(quiet=False)
        self._rows, self._entries, self._visible = [], {}, []
        self._base_dir = None
        self._applied = {}
        self._recalc_timer.stop()
        self._render()
        label = (str(folder) if len(targets) == 1 and first.is_dir()
                 else "; ".join(str(p) for p in targets[:3]) + ("…" if len(targets) > 3 else ""))
        self.log_panel.append_log("INFO", f"Analyse — {label}")
        self.run_worker(ScanWorker(folder, self.chk_recursive.isChecked(), self._exiftool, paths=targets),
                        on_completed=self._on_scanned, lock_widgets=self._lockables,
                        import_progress=self.drop.import_progress)

    def _on_scanned(self, result: object) -> None:
        if not isinstance(result, ScanResult):
            return
        self._rows, self._entries, self._base_dir = result.rows, result.entries, result.base_dir
        use = self.chk_mtime.isChecked()
        for r in self._rows:
            if r.date_meta is None and r.date_mtime is not None:
                r.checked = use
        self._recompute()
        if any(r.status == eng.STATUS_RENAME for r in self._rows):
            self.cmb_filter.setCurrentIndex(0)
            self.log_panel.append_log("INFO", "Vérifiez la colonne « Après », décochez ce que vous ne voulez pas "
                                              "modifier, puis « Renommer… » (confirmation détaillée demandée).")
        elif self._rows:
            self.cmb_filter.setCurrentIndex(1)

    # ── Calcul et affichage ─────────────────────────────────────────────────
    def _recompute(self) -> None:
        self._recalc_timer.stop()
        eng.compute_names(self._rows, self._entries, self._options())
        self._render()

    def _display(self, path: Path) -> str:
        if self._base_dir:
            try:
                return str(path.relative_to(self._base_dir))
            except ValueError as exc:
                _log.debug("Chemin hors du dossier de base (%s) : %s", path, exc)
        return str(path)

    def _location_name(self, path: Path) -> tuple[str, str]:
        """Dossier et nom affichés (chemins relatifs à la racine analysée quand c'est possible)."""
        shown = Path(self._display(path))
        location = shown.parent.as_posix()
        return ("." if location in ("", ".") else location), shown.name

    def _render(self) -> None:
        # La reconstruction du modèle ne doit ni perdre la sélection, ni recharger
        # l'aperçu, ni ramener le tableau en haut : on note l'état avant le reset.
        selected_before = self._selected_row_objects()
        current_before = self._current_row_object()
        scroll_before = self.table.verticalScrollBar().value()
        hscroll_before = self.table.horizontalScrollBar().value()
        mode = self.cmb_filter.currentIndex()
        self._visible = [i for i, r in enumerate(self._rows) if _passes(r, mode)]
        rows = []
        for i in self._visible:
            r = self._rows[i]
            selectable = r.status not in (eng.STATUS_NO_DATE, eng.STATUS_OK, eng.STATUS_INVALID)
            box = "" if selectable else "—"                 # case cochée = icône « check » (voir « _icon_check »)
            before_dir, before_name = self._location_name(r.path)
            show_after = r.status in (eng.STATUS_RENAME, eng.STATUS_INVALID)
            after_dir, after_name = self._location_name(r.new_path if show_after else r.path)
            tag = "warn" if r.status == eng.STATUS_RENAME and r.source == eng.SOURCE_MTIME \
                else eng.TAG_BY_STATUS.get(r.status, "")
            status_label = _translate_label(STATUS_TEXT.get(r.status, r.status))
            rows.append({"check": box, "_icon_check": "check" if selectable and r.checked else None,
                         "before_dir": before_dir, "before_name": before_name,
                         "after_dir": after_dir, "after_name": after_name,
                         "date": r.date.strftime("%Y-%m-%d %H:%M:%S") if r.date else "—",
                         "status": status_label, "_tip_status": r.issue or status_label,
                         "_tag": tag})
        self._restoring_view = True
        try:
            self.table.data_model.set_rows(rows)
            self._restore_table_view(selected_before, current_before, scroll_before, hscroll_before)
        finally:
            self._restoring_view = False
        self._update_summary()
        self._on_selection()
        self._refresh_run_state()

    def _selected_row_objects(self) -> list[eng.RenameRow]:
        """Lignes métier actuellement sélectionnées (avant reconstruction)."""
        out: list[eng.RenameRow] = []
        for i in self.table.selected_rows():
            if 0 <= i < len(self._visible):
                source_row = self._visible[i]
                if 0 <= source_row < len(self._rows):
                    out.append(self._rows[source_row])
        return out

    def _current_row_object(self) -> eng.RenameRow | None:
        """Ligne portant le curseur, ou None."""
        current = self.table.currentIndex()
        if not current.isValid():
            return None
        proxy = self.table.model()
        source = proxy.mapToSource(current) if proxy is not None else current
        if source.isValid() and 0 <= source.row() < len(self._visible):
            source_row = self._visible[source.row()]
            if 0 <= source_row < len(self._rows):
                return self._rows[source_row]
        return None

    def _restore_table_view(self, selected: list[eng.RenameRow], current: eng.RenameRow | None,
                            scroll: int, hscroll: int = 0) -> None:
        """Réapplique sélection, curseur et défilement sur les lignes encore visibles."""
        model = self.table.data_model
        proxy = self.table.model()
        selection = self.table.selectionModel()
        if proxy is None or selection is None:
            return
        chosen = {id(row) for row in selected}
        targets: list[int] = []
        current_target: int | None = None
        for view_row, source_row in enumerate(self._visible):
            row = self._rows[source_row]
            if id(row) in chosen:
                targets.append(view_row)
            if current is not None and row is current:
                current_target = view_row
        flags = QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows
        selection.clearSelection()
        first_proxy = None
        for view_row in targets:
            proxy_index = proxy.mapFromSource(model.index(view_row, 0))
            if not proxy_index.isValid():
                continue
            if first_proxy is None:
                first_proxy = proxy_index
            selection.select(proxy_index, flags)
        if current_target is not None:
            current_proxy = proxy.mapFromSource(model.index(current_target, 0))
            if current_proxy.isValid():
                first_proxy = current_proxy
        if first_proxy is not None:
            selection.setCurrentIndex(first_proxy, QItemSelectionModel.SelectionFlag.NoUpdate)
        bar = self.table.verticalScrollBar()
        bar.setValue(min(max(scroll, bar.minimum()), bar.maximum()))
        hbar = self.table.horizontalScrollBar()
        hbar.setValue(min(max(hscroll, hbar.minimum()), hbar.maximum()))

    def _on_filter_changed(self, _index: int = 0) -> None:
        if self._recalc_timer.isActive():
            self._recalc_timer.stop()
            eng.compute_names(self._rows, self._entries, self._options())
        self._render()

    def _update_summary(self) -> None:
        if not self._rows:
            self.lbl_summary.setText(self.tr("Aucun fichier à afficher.") if self._scan_paths
                                     else self.tr("Aucun dossier analysé."))
            return
        count = lambda s: sum(1 for r in self._rows if r.status == s)       # noqa: E731
        text = self.tr(
            "{shown} affiché(s) / {total} fichiers · à renommer {rename} · conformes {ok} · "
            "décochés {skipped} · sans date {nodate}").format(
                shown=len(self._visible), total=len(self._rows), rename=count(eng.STATUS_RENAME),
                ok=count(eng.STATUS_OK), skipped=count(eng.STATUS_SKIPPED), nodate=count(eng.STATUS_NO_DATE))
        invalid = count(eng.STATUS_INVALID)
        if invalid:
            text += self.tr(" · noms invalides {invalid}").format(invalid=invalid)
        self.lbl_summary.setText(text)

    def _selected(self) -> list[eng.RenameRow]:
        return [self._rows[self._visible[i]] for i in self.table.selected_rows() if 0 <= i < len(self._visible)]

    def _set_preview(self, path: Path | None) -> None:
        """N'ouvre l'aperçu que si le fichier affiché change vraiment."""
        if path is None:
            if self._preview_path is not None:
                self.preview.clear()
                self._preview_path = None
            return
        if path != self._preview_path:
            self._preview_path = path
            self.preview.set_path(path)

    def _release_preview(self) -> None:
        """Lâche le fichier affiché (Windows refuse de renommer un média encore ouvert)."""
        self._preview_path = None
        try:
            self.preview.release()
        except RuntimeError as exc:                      # aperçu déjà détruit
            _log.debug("Libération de l'aperçu ignorée : %s", exc)

    def _on_selection(self) -> None:
        if self._restoring_view:
            return
        sel = self._selected()
        self._refresh_check_buttons()
        if len(sel) != 1:
            self._set_preview(None)
            self.lbl_info.setText(self.tr("{count} fichiers sélectionnés").format(count=len(sel)) if sel else "")
            return
        r = sel[0]
        self._set_preview(r.path)
        after = r.new_name if r.status in (eng.STATUS_RENAME, eng.STATUS_INVALID) else self.tr("(inchangé)")
        info = self.tr("Avant : {before}\nAprès : {after}\nDate : {date}\n"
                       "Source : {source}\nStatut : {status}").format(
            before=r.old_name, after=after,
            date=r.date.strftime("%Y-%m-%d %H:%M:%S") if r.date else "—",
            source=_translate_label(SOURCE_TEXT.get(r.source, r.source or "—")),
            status=_translate_label(STATUS_TEXT.get(r.status, r.status)))
        if r.issue:
            info += "\n" + self.tr("Problème : {issue}").format(issue=r.issue)
        self.lbl_info.setText(info)
        if not self.edit_prefix.hasFocus():
            self.edit_prefix.setText(r.prefix)

    def _clear_list(self) -> None:
        """Vide le tableau et l'analyse en cours ; aucun fichier n'est touché sur le disque."""
        if self.is_busy() or not self._rows:
            return
        if not self.confirm_clear_list():
            return
        self._recalc_timer.stop()
        self._rows, self._entries, self._visible = [], {}, []
        self._base_dir = self._folder = None
        self._scan_paths = []
        self._applied = {}
        self._render()

    # ── Cases à cocher et préfixe ───────────────────────────────────────────
    def _refresh_check_buttons(self) -> None:
        """Les actions de coche suivent la sélection ; « Vider » suit le contenu du tableau."""
        busy = self.is_busy()
        enabled = bool(self.table.selected_rows()) and not busy
        set_action_available(self.btn_all, enabled)
        set_action_available(self.btn_none, enabled)
        set_action_available(self.btn_clear, bool(self._rows) and not busy)

    def _refresh_run_state(self) -> None:
        """« Démarrer le renommage » n'est actif que s'il reste des fichiers à renommer."""
        self.set_run_enabled(any(row.status == eng.STATUS_RENAME for row in self._rows))

    def _set_checked(self, view_rows: list[int], value: bool | None) -> None:
        """value=None : inverse chaque ligne. Seules les lignes datées et non conformes sont concernées.

        view_rows : indices du modèle source, c'est-à-dire les lignes surlignées dans le tableau.
        """
        if self.is_busy():
            return
        for i in view_rows:
            if not 0 <= i < len(self._visible):
                continue
            r = self._rows[self._visible[i]]
            if r.status in (eng.STATUS_NO_DATE, eng.STATUS_OK, eng.STATUS_INVALID):
                continue
            r.checked = (not r.checked) if value is None else value
        self._recompute()

    def _apply_prefix(self) -> None:
        sel = self._selected()
        if self.is_busy() or not sel:
            return
        prefix = eng.sanitize_prefix(self.edit_prefix.text())
        for r in sel:
            r.prefix = prefix
        if not self.chk_prefix.isChecked():
            self.chk_prefix.setChecked(True)                 # déclenche le recalcul
        else:
            self._recompute()
        self.log_panel.append_log("INFO", f"Préfixe « {prefix or '(aucun)'} » défini pour {len(sel)} fichier(s).")

    def _reset_prefix(self) -> None:
        if self.is_busy():
            return
        for r in self._selected():
            r.prefix = r.auto_prefix
        self._recompute()

    def _open_file(self) -> None:
        sel = self._selected()
        if not sel:
            return
        path = sel[0].path
        # Seuls les médias sont ouverts ; tout le reste est simplement montré dans son dossier (AZ-006).
        # La cible réelle est revalidée après résolution des liens.
        try:
            real = path.resolve(strict=True)
        except (OSError, RuntimeError):
            real = None
        target = (real if real is not None and real.is_file()
                  and real.suffix.lower() in eng.SUPPORTED_EXTS else path.parent)
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(target))):
            self.log_panel.append_log("WARN", f"Impossible d'ouvrir : {target}")

    # ── Application ─────────────────────────────────────────────────────────
    def on_run(self) -> None:
        if self.is_busy():
            return
        self._flush_pending_prefs()
        self._flush_recalc()
        todo = [r for r in self._rows if r.status == eng.STATUS_RENAME]
        if not todo:
            plain_message(self, QMessageBox.Icon.Information, self.tr("Rien à renommer"),
                          self.tr("Aucun fichier coché à renommer."))
            return
        if not self._confirm(todo):
            return
        pairs = [(i, r.path, r.new_path) for i, r in enumerate(todo)]
        self._applied = dict(enumerate(todo))
        worker = ApplyWorker(pairs)
        self._release_preview()
        self.run_worker(worker, on_completed=self._on_applied,
                        on_cancelled=lambda: self._on_applied(worker.result),
                        on_failed=self._on_apply_failed,
                        lock_widgets=self._lockables, history_action="Renommage par date")

    def _confirm(self, todo: list[eng.RenameRow]) -> bool:
        """Liste complète avant → après, avant toute action."""
        dlg = QDialog(self)
        dlg.setWindowTitle(self.tr("Confirmer le renommage"))
        dlg.resize(1000, 640)
        lay = QVBoxLayout(dlg)
        n_mtime = sum(1 for r in todo if r.source == eng.SOURCE_MTIME)
        n_pref = sum(1 for r in todo if r.prefix and self.chk_prefix.isChecked())
        text = self.tr("{count} fichier(s) vont être renommés ({prefixed} avec préfixe conservé).\n"
                       "Aucun contenu ni métadonnée n'est modifié ; l'annulation du dernier renommage reste possible.").format(
                           count=len(todo), prefixed=n_pref)
        if n_mtime:
            text += "\n" + self.tr("Attention : {count} nom(s) basé(s) sur la date de modification "
                                   "(pas sur les métadonnées).").format(count=n_mtime)
        label = QLabel(text)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        lay.addWidget(label)
        view = QTableView()
        view.setModel(_ConfirmModel(todo, self._display, view))
        view.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        view.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        view.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        view.setAlternatingRowColors(True)
        view.verticalHeader().setVisible(False)
        header = view.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        view.setColumnWidth(0, 450)
        lay.addWidget(view, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        cancel_button = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        cancel_button.setText(self.tr("Annuler"))
        cancel_button.setDefault(True)                   # Entrée annule : un lot de renommages est irréversible
        cancel_button.setAutoDefault(True)
        ok = buttons.addButton(self.tr("Renommer {count} fichier(s)").format(count=len(todo)),
                               QDialogButtonBox.ButtonRole.AcceptRole)
        ok.setDefault(False)
        ok.setAutoDefault(False)
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        lay.addWidget(buttons)
        try:
            return dlg.exec() == QDialog.DialogCode.Accepted
        finally:
            dlg.deleteLater()

    def _refresh_entries(self, folders: set[Path]) -> None:
        """Relit les noms réellement présents dans les dossiers touchés (succès, échec, annulation)."""
        for folder in folders:
            counts: dict[str, int] = {}
            try:
                for name in os.listdir(folder):
                    low = name.lower()
                    counts[low] = counts.get(low, 0) + 1
            except OSError as exc:
                _log.debug("Noms du dossier non listés (%s) : %s", folder, exc)
            self._entries[str(folder)] = counts

    def _on_applied(self, result: object) -> None:
        res = result if isinstance(result, dict) else {}
        affected: set[Path] = {row.folder for row in self._applied.values()}
        for idx, (ok, _err) in (res.get("results") or {}).items():
            row = self._applied.get(idx)
            if not ok or row is None:
                continue
            row.path, row.old_name, row.checked = row.new_path, row.new_name, False
        if self._applied:
            self._refresh_entries(affected)
        self._applied = {}
        self._recompute()
        QTimer.singleShot(0, self._refresh_undo_button)

    def _on_apply_failed(self, _message: str) -> None:
        """Le lot n'a pas démarré (stockage ou verrouillage) : on remet l'affichage à jour."""
        affected = {row.folder for row in self._applied.values()}
        if affected:
            self._refresh_entries(affected)
        self._applied = {}
        self._recompute()
        QTimer.singleShot(0, self._refresh_undo_button)

    # ── Annulation ──────────────────────────────────────────────────────────
    def undo_label(self) -> str | None:
        """Le menu Édition suit l'état réel du bouton d'annulation."""
        button = getattr(self, "_undo_btn", None)
        return self.tr("Annuler le dernier renommage") if button is not None and button.isEnabled() else None

    def undo_last(self) -> None:
        self._undo_last()

    def _refresh_undo_button(self) -> None:
        try:
            keys = get_storage().list_keys(eng.UNDO_COLLECTION)
        except Exception:                                     # noqa: BLE001
            keys = []
        self._undo_btn.setEnabled(bool(keys))

    def _last_usable_undo(self, storage: object) -> tuple[str | None, dict | None, int, int]:
        """Enregistrement le plus récent contenant au moins un fichier restaurable.

        Un enregistrement dont tous les fichiers ont disparu ne doit pas bloquer les lots
        précédents. Retourne (clé, enregistrement, paires restaurables, paires ignorées).
        """
        try:
            keys = sorted(storage.list_keys(eng.UNDO_COLLECTION), reverse=True)
        except Exception as exc:                              # noqa: BLE001
            _log.debug("Liste des annulations impossible : %s", exc)
            return None, None, 0, 0
        stale = 0
        for key in keys:
            rec = storage.load(eng.UNDO_COLLECTION, key)
            if not isinstance(rec, dict):
                stale += 1
                continue
            plan, skipped = eng.plan_undo(rec)
            if plan:
                return key, rec, len(plan), len(skipped)
            stale += 1
        return None, None, 0, stale

    def _undo_touches_current(self, record: dict) -> bool:
        """Vrai si les fichiers à restaurer font partie de la liste actuellement affichée."""
        folders: set[str] = set()
        for entry in eng.undo_entries(record):
            for value in (entry["old"], entry["new"]):
                try:
                    folders.add(path_key(Path(value).parent))
                except (OSError, ValueError):
                    continue
        if not folders:
            return False
        row_folders = {path_key(r.folder) for r in self._rows}
        if folders & row_folders:
            return True
        for scan in self._scan_paths:
            try:
                if scan.is_dir():
                    base = path_key(scan)
                    prefix = base.rstrip(os.sep) + os.sep
                    if any(folder == base or folder.startswith(prefix) for folder in folders):
                        return True
                else:
                    parent = path_key(scan.parent)
                    if parent in folders:
                        return True
            except OSError:
                continue
        return False

    def _undo_last(self) -> None:
        if self.is_busy():
            return
        key, rec, count, skipped_count = self._last_usable_undo(get_storage())
        if not key or not isinstance(rec, dict):
            message = (self.tr("Aucun fichier à restaurer : les fichiers du dernier renommage sont introuvables.")
                       if skipped_count else self.tr("Aucun renommage à annuler."))
            plain_message(self, QMessageBox.Icon.Information, self.tr("Rien à annuler"), message)
            self._refresh_undo_button()
            return
        when = str(rec.get("timestamp", "")).replace("T", " ")
        text = self.tr("Rendre leur ancien nom aux {count} fichier(s) renommés le {date} ?").format(
            count=count, date=when)
        if skipped_count:
            text += "\n" + self.tr("{count} fichier(s) introuvable(s) seront ignorés et conservés pour plus tard.").format(
                count=skipped_count)
        if plain_message(
                self, QMessageBox.Icon.Question, self.tr("Annuler le dernier renommage"), text,
                _Yes | _No, _No) not in (_Yes, int(_Yes)):
            return
        self._rescan_after_undo = self._undo_touches_current(rec)
        self._release_preview()
        self.run_worker(UndoWorker(key), on_completed=self._on_undone,
                        on_cancelled=lambda: self._on_undone(None), on_failed=self._on_undo_failed,
                        lock_widgets=self._lockables, history_action="Annulation du renommage")

    def _rescan_current(self) -> None:
        if self.is_busy():
            return
        paths = [str(p) for p in self._scan_paths if p.exists()]
        if paths:
            self.open_paths(paths)

    def _on_undone(self, _result: object) -> None:
        QTimer.singleShot(0, self._refresh_undo_button)
        if self._rescan_after_undo:
            QTimer.singleShot(0, self._rescan_current)
        self._rescan_after_undo = False

    def _on_undo_failed(self, _message: str) -> None:
        self._rescan_after_undo = False
        QTimer.singleShot(0, self._refresh_undo_button)

    # ── Export ──────────────────────────────────────────────────────────────
    def _export_plan(self) -> None:
        self._flush_pending_prefs()
        self._flush_recalc()
        if not self._rows:
            plain_message(self, QMessageBox.Icon.Information, self.tr("Rien à exporter"),
                          self.tr("Aucun résultat d'analyse."))
            return
        default = f"plan_renommage_{datetime.now():%Y-%m-%d_%H-%M-%S}.csv"
        path = choose_save_file(self, self.tr("Exporter le plan"), default, self.tr("CSV (*.csv)"))
        if not path:
            return
        try:
            buffer = io.StringIO(newline="")
            csv.writer(buffer).writerows(eng.plan_csv_lines(self._rows))
            atomic_write_text(Path(path), buffer.getvalue(), encoding="utf-8-sig")
        except (OSError, UnicodeError, csv.Error) as exc:
            plain_message(self, QMessageBox.Icon.Critical, self.tr("Erreur"), str(exc))
            return
        try:                       # export choisi par l'utilisateur : droits d'un fichier ordinaire
            os.chmod(path, 0o644)
        except OSError as exc:
            _log.debug("Droits du plan exporté non modifiés (%s) : %s", path, exc)
        self.log_panel.append_log("OK", f"Plan exporté : {path}")

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - API Qt
        # Une destruction par Qt peut vider les attributs Python avant closeEvent.
        if hasattr(self, "_prefs_timer"):
            self._flush_pending_prefs()
        if hasattr(self, "_recalc_timer"):
            self._recalc_timer.stop()
        super().closeEvent(event)
        if event.isAccepted() and hasattr(self, "preview"):
            self._release_preview()
