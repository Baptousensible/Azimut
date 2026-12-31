"""Fenêtre d'Azimut Takeout : analyse d'un export Google Photos, puis écriture des dates et positions."""
from __future__ import annotations

import os
from collections import Counter
from pathlib import Path

from PySide6.QtCore import (QCoreApplication, QEvent, QItemSelection, QItemSelectionModel,
                            QT_TRANSLATE_NOOP, QTimer)
from PySide6.QtWidgets import (QComboBox, QFrame, QGridLayout, QLabel, QMessageBox,
                               QPushButton, QScrollArea, QVBoxLayout, QWidget)

from azimut.core import binaries
from azimut.core.binaries import BinaryNotFoundError
from azimut.core.fsutil import path_key
from azimut.core.module_spec import ModuleSpec
from azimut.core.prefs import Preferences
from azimut.core.storage import get_storage
from azimut.modules.tags import api as tags
from azimut.modules.takeout import MODULE, engine as eng
from azimut.modules.takeout.workers import AnalyzeWorker, ApplyWorker, TakeoutUndoWorker
from azimut.ui.controls import (CheckBox, HoldConfirmButton, NoWheelComboBox, fit_combo_to_panel,
                                 set_action_available)
from azimut.ui.file_dialog import choose_directory, choose_files, media_filter
from azimut.ui.flow_layout import FlowLayout
from azimut.ui.module_window import ModuleWindow
from azimut.ui.theme import ThemeManager, scaled
from azimut.ui.widgets import Card, Column, DataTable, DropZone, plain_message

STATE_TEXT = {
    eng.STATE_READY: QT_TRANSLATE_NOOP("TakeoutWindow", "Prêt"),
    eng.STATE_NO_JSON: QT_TRANSLATE_NOOP("TakeoutWindow", "Sans JSON"),
    eng.STATE_NO_DATA: QT_TRANSLATE_NOOP("TakeoutWindow", "JSON sans date ni GPS"),
    eng.STATE_ILLEGIBLE: QT_TRANSLATE_NOOP("TakeoutWindow", "JSON illisible"),
    eng.STATE_DONE: QT_TRANSLATE_NOOP("TakeoutWindow", "Mis à jour"),
    eng.STATE_UNCHANGED: QT_TRANSLATE_NOOP("TakeoutWindow", "Déjà renseigné"),
    eng.STATE_MTIME_ONLY: QT_TRANSLATE_NOOP("TakeoutWindow", "Date du fichier seule"),
    eng.STATE_ERROR: QT_TRANSLATE_NOOP("TakeoutWindow", "Erreur"),
}


def _translate_state(text: str) -> str:
    """Traduit un état extrait par ``QT_TRANSLATE_NOOP`` au moment de l'affichage."""
    return QCoreApplication.translate("TakeoutWindow", text)
_Yes, _No = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
FILTER_ALL = "all"
FILTER_READY = "ready"
FILTER_NOJSON = "nojson"
FILTER_ERRORS = "errors"
FILTER_REMOVED = "removed"
_FILTER_PREDICATES = {
    FILTER_READY: lambda state: state == eng.STATE_READY,
    FILTER_NOJSON: lambda state: state == eng.STATE_NO_JSON,
    FILTER_ERRORS: lambda state: state in (eng.STATE_ERROR, eng.STATE_ILLEGIBLE),
}


class TakeoutWindow(ModuleWindow):
    """Réinjecte les dates et positions des JSON Google Photos dans les médias."""

    def __init__(self, spec: ModuleSpec = MODULE, parent: QWidget | None = None) -> None:
        super().__init__(spec, parent)
        self._roots: list[Path] = []
        self._files: list[Path] = []              # fichiers choisis explicitement (import de fichiers)
        self._items: list[eng.TakeoutItem] = []
        self._removed: list[eng.TakeoutItem] = []
        self._visible: list[int] = []
        self._orphans = 0
        self._exiftool: Path | None = None
        self._pending_selection: tuple[list[Path], list[Path]] | None = None
        self._rendered_keys: list[Path] = []     # chemin de chaque ligne affichée (sélection conservée)
        self._row_cache: dict[Path, tuple[tuple, dict]] = {}
        self._build_ui()
        self._undo_btn = self.add_action_button(
            self.tr("Annuler la dernière application"), self._undo_last, kind="secondary",
            tooltip=self.tr("Rétablit les valeurs d'avant la dernière application de Takeout"),
            button_class=HoldConfirmButton)
        self._undo_btn.set_action_icon("arrow-left")
        self.show_binary_status(("exiftool",))
        self._ensure_exiftool(quiet=False)
        self._refresh_undo_button()
        self._install_basic_focus_shortcut()

    # ── Interface ───────────────────────────────────────────────────────────
    def _build_ui(self) -> None:
        central = QWidget()
        grid = QGridLayout(central)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(12)
        self.drop = DropZone(self.tr("Glissez ici le dossier de l'export Google Photos\n(les médias et leurs fichiers .json)"),
                             accept_files=False)
        self.drop.pathsDropped.connect(self.open_paths)
        grid.addWidget(self.drop, 0, 0, 1, 2)

        bar = FlowLayout(h_spacing=8, v_spacing=6)
        bar.addWidget(QLabel(self.tr("Afficher :")))
        self.cmb_filter = NoWheelComboBox()
        for label, data in ((self.tr("Tout"), FILTER_ALL),
                            (self.tr("Fichiers prêts"), FILTER_READY),
                            (self.tr("Fichiers sans JSON"), FILTER_NOJSON),
                            (self.tr("Fichiers en erreur"), FILTER_ERRORS),
                            (self.tr("Fichiers retirés"), FILTER_REMOVED)):
            self.cmb_filter.addItem(label, data)
        self.cmb_filter.currentIndexChanged.connect(lambda _i: self._render())
        bar.addWidget(self.cmb_filter)
        self.btn_remove = QPushButton(self.tr("Retirer la sélection"))
        self.btn_remove.setToolTip(self.tr("Retire les lignes sélectionnées de la liste, sans modifier les fichiers."))
        self.btn_remove.setEnabled(False)
        self.btn_remove.clicked.connect(self._remove_selected)
        bar.addWidget(self.btn_remove)
        self.btn_clear = QPushButton(self.tr("Vider la liste"))
        self.btn_clear.setToolTip(self.tr("Vide la liste et les dossiers analysés, sans modifier les fichiers."))
        self.btn_clear.clicked.connect(self._on_clear)
        bar.addWidget(self.btn_clear)
        grid.addLayout(bar, 1, 0)

        self.table = DataTable(self._columns())
        self.table.set_empty_text(self.tr("Aucun fichier : déposez un export Google Photos."))
        self.table.selectionRowsChanged.connect(lambda _rows: self._refresh_remove_button())
        grid.addWidget(self.table, 2, 0)
        grid.addWidget(self.action_bar, 3, 0)
        self.lbl_summary = QLabel(self.tr("Aucun dossier analysé."))
        self.lbl_summary.setWordWrap(True)
        grid.addWidget(self.lbl_summary, 4, 0)
        self._refresh_remove_button()

        side = QWidget()
        sl = QVBoxLayout(side)
        sl.setContentsMargins(0, 0, 0, 0)
        sl.setSpacing(8)
        sl.addWidget(self._side_title_bar(self.tr("Réglages")))
        card = Card(self.tr("Écrire dans les fichiers"))
        p = self.prefs
        self.chk_dates = CheckBox(self.tr("Date de prise de vue"))
        self.chk_gps = CheckBox(self.tr("Position GPS"))
        self.chk_overwrite = CheckBox(self.tr("Écraser les valeurs déjà présentes"))
        self.chk_overwrite.setToolTip(self.tr("Décoché : un fichier qui a déjà une date (ou une position) la garde."))
        self.chk_mtime = CheckBox(self.tr("Aligner la date de modification du fichier"))
        self.chk_backup = CheckBox(self.tr("Conserver une copie binaire de l'original"))
        self.chk_backup.setToolTip(self.tr("ExifTool conserve le fichier tel quel sous « nom.ext_original » avant "
                                   "modification. Une copie déjà présente n'est pas remplacée. "
                                   "Cette copie n'est pas supprimée par l'annulation."))
        self.chk_recursive = CheckBox(self.tr("Inclure les sous-dossiers"))
        for chk, key, default in ((self.chk_dates, "write_dates", True), (self.chk_gps, "write_gps", True),
                                  (self.chk_overwrite, "overwrite", False), (self.chk_mtime, "align_mtime", True),
                                  (self.chk_backup, "backup", False), (self.chk_recursive, "recursive", True)):
            chk.setChecked(bool(p.get(key, default)))
            chk.toggled.connect(lambda v, k=key: self._on_option_changed(k, bool(v)))
            card.body_layout.addWidget(chk)
        card.body_layout.addWidget(QLabel(self.tr("Fuseau des dates des images")))
        self.cmb_tz = NoWheelComboBox()
        self.cmb_tz.addItem(self.tr("UTC (recommandé, identique à Google)"), eng.TZ_UTC)
        self.cmb_tz.addItem(self.tr("Heure locale de cet ordinateur"), eng.TZ_LOCAL)
        self.cmb_tz.setToolTip(self.tr("Google enregistre l'heure en UTC. Le fuseau est aussi écrit dans le fichier "
                               "(OffsetTime), donc la date reste exacte pour les logiciels qui le lisent. "
                               "Les vidéos QuickTime sont toujours écrites en UTC."))
        idx = self.cmb_tz.findData(p.get("tz", eng.TZ_UTC))
        self.cmb_tz.setCurrentIndex(max(0, idx))
        # Le libellé du fuseau est long : la liste ne doit pas élargir le panneau.
        fit_combo_to_panel(self.cmb_tz)
        self.cmb_tz.setToolTip(self.cmb_tz.currentText())
        self.cmb_tz.setAccessibleDescription(self.cmb_tz.currentText())
        self.cmb_tz.currentIndexChanged.connect(lambda _i: self._on_option_changed("tz", self.cmb_tz.currentData()))
        self.cmb_tz.currentIndexChanged.connect(
            lambda _i: (self.cmb_tz.setToolTip(self.cmb_tz.currentText()),
                        self.cmb_tz.setAccessibleDescription(self.cmb_tz.currentText())))
        card.body_layout.addWidget(self.cmb_tz)
        sl.addWidget(card)
        sl.addStretch(1)
        # Le panneau défile quand la fenêtre est basse ou la police agrandie : les
        # options du bas restent accessibles à 150 % comme sur un petit écran.
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(side)
        side.setAutoFillBackground(False)
        grid.addWidget(scroll, 1, 1, 4, 1)
        grid.setColumnStretch(0, 1)
        grid.setRowStretch(2, 1)
        self._side = side
        self._side_scroll = scroll
        self._side_timer = QTimer(self)
        self._side_timer.setSingleShot(True)
        self._side_timer.timeout.connect(self._sync_side_width)
        scroll.verticalScrollBar().rangeChanged.connect(self._queue_side_width)
        ThemeManager.instance().changed.connect(self._queue_side_width)
        self.set_content(central)
        self._queue_side_width()
        self._lockables = [self.drop, self.chk_dates, self.chk_gps, self.chk_overwrite, self.chk_mtime,
                           self.chk_backup, self.chk_recursive, self.cmb_tz, self.cmb_filter, self.btn_clear]
        self.busyChanged.connect(lambda _busy: self._refresh_remove_button())

    def _columns(self) -> list[Column]:
        """Colonnes du tableau ; la largeur d'état suit la langue et la police actives.

        Les largeurs minimales gardent les noms, les dates et les états lisibles à la
        taille d'ouverture (1180 px) ; plus étroit, le tableau défile horizontalement
        au lieu d'écraser chaque colonne en « … ». La largeur d'état est mesurée dans
        la langue courante puis ramenée à l'échelle 100 % (DataTable applique le zoom).
        """
        zoom = ThemeManager.instance().zoom() or 1.0
        metrics = self.fontMetrics()
        state = max((metrics.horizontalAdvance(text) for text in STATE_TEXT.values()), default=0)
        state_min = max(1, round((state + 2 * scaled(8)) / zoom))
        return [
            Column("file", self.tr("Fichier"), width=320, stretch=True, min_width=160),
            Column("json", self.tr("JSON"), width=190, min_width=80),
            Column("date", self.tr("Date de prise de vue"), width=150),
            Column("gps", self.tr("Position"), width=150, min_width=100),
            Column("state", self.tr("État"), width=160, min_width=state_min),
            Column("detail", self.tr("Détail"), width=260, min_width=115),
        ]

    def _queue_side_width(self, *_args: object) -> None:
        """Recale la largeur du panneau après un changement de zoom, de thème ou de barre."""
        self._side_timer.start(0)

    def showEvent(self, event) -> None:  # noqa: N802 - API Qt
        super().showEvent(event)
        self._queue_side_width()

    def changeEvent(self, event) -> None:  # noqa: N802 - API Qt
        super().changeEvent(event)
        if event.type() == QEvent.Type.LanguageChange:
            self._row_cache.clear()
            if hasattr(self, "table"):
                self._render()

    def _sync_side_width(self) -> None:
        """Donne au panneau de réglages la largeur de son contenu réel.

        Sans minimum explicite, la colonne restait à la largeur mesurée à 100 % :
        à 125 % ou 150 %, les libellés et la liste de fuseau étaient rognés et une
        barre horizontale apparaissait dans le panneau. La liste de fuseau garde
        aussi tout son libellé au lieu d'un « Googl… » à la taille d'ouverture.
        """
        scroll = getattr(self, "_side_scroll", None)
        side = getattr(self, "_side", None)
        if scroll is None or side is None:
            return
        layout = side.layout()
        if layout is not None:
            layout.activate()
        width = side.minimumSizeHint().width()
        combo = getattr(self, "cmb_tz", None)
        card = combo.parentWidget() if combo is not None else None
        if combo is not None and card is not None and card.layout() is not None:
            # Largeur nécessaire au libellé complet du fuseau : on interroge la liste
            # avec sa politique « au contenu », puis on remet celle du panneau.
            policy = combo.sizeAdjustPolicy()
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
            needed = combo.sizeHint().width()
            combo.setSizeAdjustPolicy(policy)
            margins = card.layout().contentsMargins()
            width = max(width, needed + margins.left() + margins.right() + 2)
        bar = scroll.verticalScrollBar()
        if bar.isVisible():
            width += bar.sizeHint().width()
        if scroll.minimumWidth() != width:
            scroll.setMinimumWidth(width)

    def _options(self) -> eng.Options:
        return eng.Options(write_dates=self.chk_dates.isChecked(), write_gps=self.chk_gps.isChecked(),
                           overwrite=self.chk_overwrite.isChecked(), align_mtime=self.chk_mtime.isChecked(),
                           backup=self.chk_backup.isChecked(), tz=str(self.cmb_tz.currentData()))

    def _on_option_changed(self, key: str, value: object) -> None:
        self.prefs.set(key, value)
        if key == "tz":
            self._render()                     # les dates affichées changent de fuseau
        else:
            self._refresh_run_state()          # pas de reconstruction de tout le tableau

    # ── Binaire ─────────────────────────────────────────────────────────────
    def _ensure_exiftool(self, quiet: bool = True) -> Path | None:
        try:
            self._exiftool = binaries.require("exiftool")
        except BinaryNotFoundError as exc:
            self._exiftool = None
            if not quiet:
                self.log_panel.append_log("ERR", str(exc))
                self.log_panel.append_log("ERR", self.tr(
                "ExifTool est introuvable : « Démarrer » est désactivé. "
                "Indiquez son chemin dans les Préférences."))
        self._refresh_run_state()
        return self._exiftool

    # ── Ajout de dossiers et analyse ────────────────────────────────────────
    def on_open(self) -> None:
        prefs = Preferences.instance()
        start = str(prefs.get("last_dir", "") or "")
        patterns = " ".join(f"*{ext}" for ext in sorted(eng.MEDIA_EXTS))
        files = choose_files(self, self.tr("Importer des fichiers"), start,
                             media_filter(patterns))
        if files:
            prefs.set("last_dir", str(Path(files[0]).parent))
            self.open_paths(files)

    def on_open_folder(self) -> None:
        start = str(Preferences.instance().get("last_dir", "") or "")
        folder = choose_directory(self, self.tr("Importer le dossier de l'export Google Photos"), start)
        if folder:
            Preferences.instance().set("last_dir", folder)
            self.open_paths([folder])

    @staticmethod
    def _norm_path(raw: str | Path) -> Path:
        return Path(os.path.abspath(os.path.expanduser(str(raw))))

    @staticmethod
    def _path_key(path: Path) -> str:
        return path_key(path, resolve=True)

    @staticmethod
    def _is_under_keys(real_path: str, real_folder: str) -> bool:
        try:
            return os.path.commonpath([real_path, real_folder]) == real_folder
        except ValueError:
            return False

    @staticmethod
    def _is_under(path: Path, folder: Path) -> bool:
        return TakeoutWindow._is_under_keys(path_key(path, resolve=True),
                                            path_key(folder, resolve=True))

    def open_paths(self, paths: list[str]) -> None:
        if self.is_busy():
            self.log_panel.append_log("WARN", self.tr("Un traitement est en cours : réessayez dans un instant."))
            return
        dirs: list[Path] = []
        files: list[Path] = []
        for raw in paths:
            if not raw:
                continue
            path = self._norm_path(raw)
            if path.is_dir():
                dirs.append(path)
            elif path.is_file():
                if eng.is_media(path):
                    files.append(path)
                else:
                    self.log_panel.append_log(
                        "WARN", self.tr("Fichier ignoré (format non pris en charge) : {name}").format(name=path.name))
            elif eng.is_media(path):
                files.append(path)             # fichier disparu : signalé par l'analyse
            else:
                dirs.append(path)              # dossier introuvable : signalé par l'analyse
        if not dirs and not files:
            return
        root_pairs = [(root, self._path_key(root)) for root in self._roots]
        for folder in dirs:
            folder_key = self._path_key(folder)
            if any(self._is_under_keys(folder_key, existing_key) for _root, existing_key in root_pairs):
                continue                       # déjà couvert par un dossier analysé
            # Un nouveau dossier parent remplace les racines qu'il contient (pas de doublon).
            root_pairs = [(root, key) for root, key in root_pairs
                          if not self._is_under_keys(key, folder_key)]
            if all(key != folder_key for _root, key in root_pairs):
                root_pairs.append((folder, folder_key))
        roots = [root for root, _key in root_pairs]
        root_keys = [key for _root, key in root_pairs]
        selected: list[Path] = []
        file_keys: set[str] = set()
        for existing in self._files:
            key = self._path_key(existing)
            if not any(self._is_under_keys(key, root_key) for root_key in root_keys):
                selected.append(existing)
                file_keys.add(key)
        for path in files:
            key = self._path_key(path)
            if any(self._is_under_keys(key, root_key) for root_key in root_keys):
                continue                       # déjà couvert par un dossier analysé
            if key not in file_keys:
                selected.append(path)
                file_keys.add(key)
        self._pending_selection = (roots, selected)
        worker = AnalyzeWorker(roots, self.chk_recursive.isChecked(), files=selected)
        self.run_worker(worker, on_completed=self._on_analyzed,
                        on_cancelled=self._on_analysis_cancelled,
                        on_failed=self._on_analysis_failed,
                        lock_widgets=self._lockables, import_progress=self.drop.import_progress)

    def _on_analysis_cancelled(self) -> None:
        self._pending_selection = None

    def _on_analysis_failed(self, _message: str) -> None:
        self._pending_selection = None

    def _on_analyzed(self, result: object) -> None:
        if isinstance(result, eng.Analysis):
            if self._pending_selection is not None:
                self._roots, self._files = self._pending_selection
                self._pending_selection = None
            if self._removed:
                keyed = [(self._path_key(item.path), item) for item in result.items]
                fresh_keys = {key for key, _item in keyed}
                # Les lignes retirées par l'utilisateur restent retirées après une nouvelle analyse.
                removed_keyed = [(self._path_key(item.path), item) for item in self._removed]
                self._removed = [item for key, item in removed_keyed if key in fresh_keys]
                removed_keys = {key for key, _item in removed_keyed if key in fresh_keys}
                self._items = [item for key, item in keyed if key not in removed_keys]
            else:
                self._items = list(result.items)
            self._orphans = result.orphan_json
        self._row_cache.clear()
        self._render()

    def _reanalyze(self) -> None:
        paths = [*(str(r) for r in self._roots), *(str(f) for f in self._files)]
        if paths:
            self.open_paths(paths)

    def _on_clear(self) -> None:
        if self.is_busy() or not (self._items or self._removed or self._roots or self._files):
            return
        if not self.confirm_clear_list():
            return
        self._roots, self._files, self._items, self._removed, self._orphans = [], [], [], [], 0
        self._pending_selection = None
        self._row_cache.clear()
        self._render()

    def _display_name(self, path: Path) -> str:
        """Chemin relatif à la racine la plus proche (les sous-dossiers restent distincts)."""
        best: tuple[Path, Path] | None = None
        for root in self._roots:
            try:
                rel = path.relative_to(root)
            except ValueError:
                continue
            if rel != Path(".") and (best is None or len(str(root)) > len(str(best[0]))):
                best = (root, rel)
        return tags.safe_text(str(best[1]) if best else path.name)

    def _render(self) -> None:
        self._refresh_run_state()
        opts = self._options()
        mode = self.cmb_filter.currentData() or FILTER_ALL
        source = self._removed if mode == FILTER_REMOVED else self._items
        predicate = _FILTER_PREDICATES.get(str(mode))
        if predicate is None:
            self._visible = list(range(len(source)))
        else:
            self._visible = [i for i, it in enumerate(source) if predicate(it.state)]
        # Mémorise la sélection par identité de fichier et la position de défilement :
        # une application, un filtre ou un réaffichage ne doivent pas faire perdre la ligne.
        selected_keys = {self._rendered_keys[r] for r in self.table.selected_rows()
                         if 0 <= r < len(self._rendered_keys)}
        scroll = self.table.verticalScrollBar().value()
        rows = []
        keys = []
        cache = self._row_cache
        for i in self._visible:
            it = source[i]
            validity = (it.state, it.message, opts, it.sidecar)
            cached = cache.get(it.path)
            if cached is not None and cached[0] == validity:
                row = dict(cached[1])
            else:
                date, gps = eng.describe(it.sidecar, opts)
                state_text = _translate_state(STATE_TEXT.get(it.state, it.state))
                message = self._detail_text(it)
                row = {"file": self._display_name(it.path),
                       "json": tags.safe_text(it.sidecar.path.name) if it.sidecar else "",
                       "date": date, "gps": gps, "state": state_text, "detail": message,
                       "_tag": eng.state_tag(it.state),
                       "_tip_file": str(it.path),
                       "_tip_json": str(it.sidecar.path) if it.sidecar else "",
                       "_tip_state": message or state_text,
                       "_tip_detail": message or ""}
                cache[it.path] = (validity, row)
            keys.append(it.path)
            rows.append(row)
        self.table.data_model.set_rows(rows)
        self._rendered_keys = keys
        self._restore_view(selected_keys, scroll)
        if mode == FILTER_REMOVED:
            self.table.set_empty_text(self.tr("Aucun fichier retiré."))
        elif mode == FILTER_NOJSON:
            self.table.set_empty_text(self.tr("Aucun fichier sans JSON."))
        elif mode == FILTER_READY:
            self.table.set_empty_text(self.tr("Aucun fichier prêt."))
        elif mode == FILTER_ERRORS:
            self.table.set_empty_text(self.tr("Aucun fichier en erreur."))
        else:
            self.table.set_empty_text(self.tr("Aucun fichier : déposez un export Google Photos."))
        self._refresh_remove_button()
        if not self._items:
            if self._removed:
                self.lbl_summary.setText(self.tr("{n} fichier(s) retiré(s) de la liste.").format(n=len(self._removed)))
            else:
                self.lbl_summary.setText(self.tr("Aucun dossier analysé."))
            return
        counts = Counter(item.state for item in self._items)
        self.lbl_summary.setText(self.tr(
            "{total} média(s) · {ready} prêt(s) · {done} mis à jour · {unchanged} déjà renseigné(s) · "
            "{mtime} date du fichier seule · {nodata} sans date ni position · {nojson} sans JSON · "
            "{illisible} JSON illisible · {errors} erreur(s) · {orphans} JSON sans média."
        ).format(
            total=len(self._items), ready=counts[eng.STATE_READY], done=counts[eng.STATE_DONE],
            unchanged=counts[eng.STATE_UNCHANGED], mtime=counts[eng.STATE_MTIME_ONLY],
            nodata=counts[eng.STATE_NO_DATA], nojson=counts[eng.STATE_NO_JSON],
            illisible=counts[eng.STATE_ILLEGIBLE], errors=counts[eng.STATE_ERROR],
            orphans=self._orphans))

    def _detail_text(self, item: eng.TakeoutItem) -> str:
        """Traduit à l'affichage les messages d'analyse (stockés en français par le moteur)."""
        message = item.message or ""
        if message == "Aucun JSON compagnon trouvé.":
            return self.tr("Aucun JSON compagnon trouvé.")
        if message == "Le JSON ne contient ni date ni position.":
            return self.tr("Le JSON ne contient ni date ni position.")
        prefix = "JSON illisible : "
        if message.startswith(prefix):
            return self.tr("JSON illisible : {name}").format(name=message[len(prefix):])
        return message

    def _restore_view(self, selected_keys: set[Path], scroll: int) -> None:
        """Rétablit la sélection (mêmes fichiers) et le défilement après un reset du modèle."""
        model = self.table.data_model
        proxy = self.table.model()
        selection = self.table.selectionModel()
        if selection is not None and selected_keys and proxy is not None:
            flags = (QItemSelectionModel.SelectionFlag.Select
                     | QItemSelectionModel.SelectionFlag.Rows)
            picked = []
            for row, key in enumerate(self._rendered_keys):
                if key not in selected_keys:
                    continue
                proxy_index = proxy.mapFromSource(model.index(row, 0))
                if proxy_index.isValid():
                    picked.append(proxy_index)
            if picked:
                lines = sorted({index.row() for index in picked})
                ranges = QItemSelection()
                start = prev = lines[0]
                for line in lines[1:]:
                    if line != prev + 1:
                        ranges.select(proxy.index(start, 0), proxy.index(prev, 0))
                        start = line
                    prev = line
                ranges.select(proxy.index(start, 0), proxy.index(prev, 0))
                selection.select(ranges, flags)
                if not selection.currentIndex().isValid():
                    selection.setCurrentIndex(picked[0], QItemSelectionModel.SelectionFlag.NoUpdate)
        bar = self.table.verticalScrollBar()
        bar.setValue(max(bar.minimum(), min(scroll, bar.maximum())))

    def _confirm(self, title: str, text: str, *, warning: bool = False) -> bool:
        """Confirmation en texte brut : un nom de fichier n'est jamais relu comme du HTML."""
        icon = QMessageBox.Icon.Warning if warning else QMessageBox.Icon.Question
        answer = plain_message(self, icon, title, text, _Yes | _No, _No)
        return answer in (_Yes, int(_Yes))

    def _notice(self, icon: QMessageBox.Icon, title: str, text: str) -> None:
        plain_message(self, icon, title, text)

    def _remove_selected(self) -> None:
        """Retire de la liste les lignes sélectionnées ; les fichiers ne sont jamais touchés."""
        if self.is_busy() or self.cmb_filter.currentData() == FILTER_REMOVED:
            return
        selected = self.table.selected_rows()
        if not selected:
            return
        indices = {self._visible[i] for i in selected if 0 <= i < len(self._visible)}
        if not indices:
            return
        kept: list[eng.TakeoutItem] = []
        dropped: list[eng.TakeoutItem] = []
        for i, it in enumerate(self._items):
            (dropped if i in indices else kept).append(it)
        self._items = kept
        self._removed.extend(dropped)
        self._render()

    def _refresh_remove_button(self) -> None:
        """Le retrait suit la sélection ; « Vider » n'est actif que si la liste contient des lignes."""
        if getattr(self, "btn_remove", None) is None:
            return
        busy = self.is_busy()
        selection = self.table.selectionModel()
        set_action_available(self.btn_remove,
                             self.cmb_filter.currentData() != FILTER_REMOVED
                             and selection is not None and selection.hasSelection() and not busy)
        set_action_available(self.btn_clear,
                             bool(self._items or self._removed or self._roots or self._files) and not busy)

    def _refresh_run_state(self) -> None:
        """« Démarrer » exige ExifTool, une option d'écriture et au moins un média prêt."""
        if not hasattr(self, "chk_dates"):
            return
        opts = self._options()
        writes = opts.write_dates or opts.write_gps or opts.align_mtime
        ready = any(item.state == eng.STATE_READY for item in self._items)
        self.set_run_enabled(self._exiftool is not None and writes and ready)

    # ── Application ─────────────────────────────────────────────────────────
    def on_run(self) -> None:
        if self.is_busy():
            return
        exiftool = self._ensure_exiftool(quiet=False)
        if exiftool is None:
            self._notice(QMessageBox.Icon.Warning, self.tr("ExifTool introuvable"),
                         self.tr("Impossible d'appliquer sans ExifTool."))
            return
        opts = self._options()
        if not (opts.write_dates or opts.write_gps or opts.align_mtime):
            self._notice(QMessageBox.Icon.Information, self.tr("Rien à écrire"),
                         self.tr("Cochez au moins une option d'écriture."))
            return
        ready = [i for i in self._items if i.state == eng.STATE_READY]
        if not ready:
            self._notice(QMessageBox.Icon.Information, self.tr("Rien à appliquer"),
                         self.tr("Aucun média prêt : ajoutez un dossier d'export."))
            return
        msg = self.tr(
            "Les dates et positions de {count} fichier(s) vont être écrites dans les fichiers eux-mêmes.\n\n"
            "L'état précédent est enregistré pour permettre l'annulation.").format(count=len(ready))
        if opts.backup:
            msg += "\n" + self.tr(
                "Une copie binaire de chaque original sera conservée à côté du fichier.")
        raw_count = sum(1 for item in ready if eng.is_raw(item.path))
        if raw_count and not opts.backup:
            msg += "\n\n" + self.tr(
                "Attention : {count} fichier(s) RAW seront modifiés sur place sans copie binaire. "
                "Cochez « Conserver une copie binaire de l'original » pour garder l'original.").format(
                    count=raw_count)
        msg += "\n\n" + self.tr("Continuer ?")
        if not self._confirm(self.tr("Confirmer l'application"), msg, warning=True):
            return
        roots: list[Path] = []
        seen_roots: set[str] = set()
        for root in [*self._roots, *sorted({f.parent for f in self._files}, key=lambda p: str(p).lower())]:
            key = self._path_key(root)
            if key not in seen_roots:
                seen_roots.add(key)
                roots.append(root)
        worker = ApplyWorker(exiftool, self._items, opts, roots=roots)
        self.run_worker(worker, on_completed=self._on_applied,
                        on_cancelled=lambda: self._on_applied(worker.result),
                        on_failed=lambda _msg: self._on_applied(worker.result),
                        lock_widgets=self._lockables, history_action="Réinjection Takeout")

    def _on_applied(self, result: object) -> None:
        res = result if isinstance(result, dict) else {}
        for idx, (state, message) in (res.get("states") or {}).items():
            if 0 <= idx < len(self._items):
                self._items[idx].state, self._items[idx].message = state, message
        self._render()
        QTimer.singleShot(0, self._refresh_undo_button)

    # ── Annulation ──────────────────────────────────────────────────────────
    def _refresh_undo_button(self) -> None:
        keys = tags.list_undo_keys(get_storage(), eng.UNDO_COLLECTION)
        self._undo_btn.setEnabled(bool(keys))

    def _undo_last(self) -> None:
        if self.is_busy():
            return
        exiftool = self._ensure_exiftool(quiet=False)
        if exiftool is None:
            self._notice(QMessageBox.Icon.Warning, self.tr("ExifTool introuvable"),
                         self.tr("Impossible d'annuler sans ExifTool."))
            return
        storage = get_storage()
        found = tags.next_undo_batch(storage, eng.UNDO_COLLECTION)
        if found is None:
            self._notice(QMessageBox.Icon.Information, self.tr("Rien à annuler"),
                         self.tr("Aucune application à annuler."))
            self._refresh_undo_button()
            return
        key, rec = found
        quand = str(rec.get("timestamp", "")).replace("T", " ")
        if not self._confirm(
                self.tr("Annuler la dernière application"),
                self.tr("Rétablir l'état d'avant l'application du {date} sur {count} fichier(s) ?")
                .format(date=quand, count=len(rec.get('files', [])))):
            return
        self._undo_key = key
        self.run_worker(TakeoutUndoWorker(exiftool, key), on_completed=self._on_undone,
                        on_cancelled=lambda: self._on_undone(None),
                        on_failed=lambda _msg: self._on_undone(None),
                        lock_widgets=self._lockables, history_action="Annulation Takeout")

    def _on_undone(self, result: object) -> None:
        res = result if isinstance(result, dict) else {}
        failed = res.get("failed")
        remaining = res.get("remaining")
        key = getattr(self, "_undo_key", None)
        self._undo_key = None
        if (key and isinstance(failed, int) and failed > 0
                and isinstance(remaining, int) and remaining > 0
                and self._confirm(
                    self.tr("Annuler la dernière application"),
                    self.tr("La sauvegarde d'annulation de ce lot est conservée pour réessayer plus tard. "
                            "Voulez-vous l'abandonner pour permettre d'annuler les applications précédentes ? "
                            "Les fichiers non restaurés ne seront pas remis dans leur état antérieur."),
                    warning=True)):
            try:
                tags.abandon_undo_batch(get_storage(), eng.UNDO_COLLECTION, key)
            except Exception as exc:
                self._notice(QMessageBox.Icon.Warning, self.tr("Abandon impossible"),
                             self.tr("Abandon de la sauvegarde impossible : {error}").format(error=exc))
        QTimer.singleShot(0, self._refresh_undo_button)
        if self._roots or self._files:
            QTimer.singleShot(0, self._reanalyze)
