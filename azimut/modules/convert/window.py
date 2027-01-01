"""Fenêtre d'Azimut Convert."""
from __future__ import annotations

import os
import shutil
from contextlib import suppress
from datetime import datetime
from pathlib import Path

from dataclasses import replace

from PySide6.QtCore import (QCoreApplication, QEvent, QItemSelectionModel, QPoint, QRect, QSize, QT_TRANSLATE_NOOP,
                            Qt, QTimer)
from PySide6.QtGui import QAction, QCloseEvent, QColor, QKeySequence, QPainter, QShortcut
from PySide6.QtWidgets import (
    QAbstractButton, QApplication, QDockWidget, QFrame, QHBoxLayout, QInputDialog, QLabel, QMenu,
    QMessageBox, QPushButton, QScrollArea, QSizePolicy, QToolButton, QVBoxLayout, QWidget,
)

from azimut.core import binaries
from azimut.core.binaries import BinaryNotFoundError
from azimut.core.fsutil import format_size
from azimut.core.module_spec import ModuleSpec
from azimut.core.prefs import Preferences
from azimut.modules.convert import MODULE, advanced, engine
from azimut.modules.convert.engine import (
    STATE_CANCELLED, STATE_COPIED, STATE_DONE, STATE_ERROR, STATE_JSON_OMITTED, STATE_KEPT, STATE_NO_ENCODER,
    STATE_PENDING, STATE_RUNNING, STATE_SKIPPED, STATE_UNSUPPORTED, SourceItem, initial_state, path_key,
    profile_unavailable_reason, state_tag,
)
from azimut.modules.convert.codec_tree import CodecPanel
from azimut.modules.convert.profiles import (
    ALL_EXTS, COPY_PROFILE, KIND_LABELS, KINDS, LEGACY_PROFILES, OTHER_KIND, PROFILES, Profile,
    audio_codecs_for, audio_fits,
    compose_video, default_profile, get_profile,
)
from azimut.modules.convert.probe import ChannelAnalysis
from azimut.modules.convert.workers import (
    ChannelScanResult, ChannelScanWorker, ConvertOptions, ConvertWorker, EncoderProbe, ProbeWorker,
    ScanWorker, VerifyResult, VerifyWorker,
)
from azimut.ui import icons
from azimut.ui.controls import ContextCancelButton, NoWheelComboBox, SwitchRow, set_action_available
from azimut.ui.file_dialog import choose_directory, choose_files, media_filter
from azimut.ui.flow_layout import FlowLayout
from azimut.ui.module_window import ModuleWindow
from azimut.ui.theme import connect_theme, ink_on, scaled, token
from azimut.ui.widgets import Card, Column, DataTable, DropZone, SegmentLegend, plain_message, plain_tooltip

COLUMNS = [
    Column("file", QT_TRANSLATE_NOOP("ConvertWindow", "Fichier"), width=250, stretch=True),
    Column("kind", QT_TRANSLATE_NOOP("ConvertWindow", "Type"), width=70),
    Column("date", QT_TRANSLATE_NOOP("ModuleWindow", "Date"), width=150),
    Column("size", QT_TRANSLATE_NOOP("ConvertWindow", "Taille avant"), width=90, align="right"),
    Column("size_out", QT_TRANSLATE_NOOP("ConvertWindow", "Taille après"), width=90, align="right"),
    Column("profile", QT_TRANSLATE_NOOP("ConvertWindow", "Format et qualité"), width=210),
    Column("state", QT_TRANSLATE_NOOP("ConvertWindow", "État"), width=120),
    Column("progress", QT_TRANSLATE_NOOP("ConvertWindow", "Progression"), width=80, align="center"),
]

FILTERS = (
    QT_TRANSLATE_NOOP("ConvertWindow", "Tous"),
    QT_TRANSLATE_NOOP("ConvertWindow", "Images"),
    QT_TRANSLATE_NOOP("ConvertWindow", "Vidéos"),
    QT_TRANSLATE_NOOP("ConvertWindow", "Audios"),
    QT_TRANSLATE_NOOP("ConvertWindow", "Fichiers volumineux"),
)
FILTER_LARGE = 4
FILTER_KINDS = {1: "image", 2: "video", 3: "audio"}
STEP_LEGEND = {
    "copy": ("seg_copy", QT_TRANSLATE_NOOP("ConvertWindow", "gris")),
    "image": ("seg_image", QT_TRANSLATE_NOOP("ConvertWindow", "bleu")),
    "audio": ("seg_audio", QT_TRANSLATE_NOOP("ConvertWindow", "violet")),
    "video": ("seg_video", QT_TRANSLATE_NOOP("ConvertWindow", "orange")),
}
LARGE_MB_DEFAULT = 50
HARDWARE_NAMES = {"nvenc": "NVIDIA NVENC", "qsv": "Intel Quick Sync", "vaapi": "VA-API",
                  "videotoolbox": "Apple VideoToolbox", "amf": "AMD AMF"}
LARGE_MB_PRESETS = (10, 25, 50, 100, 250, 500, 1024, 5120)


def _threshold_label(mb: int) -> str:
    """Libellé compact du seuil : « 50 Mo », ou « 1 Go » pour les valeurs rondes en Go."""
    if mb >= 1024 and mb % 1024 == 0:
        return f"{mb // 1024} {QCoreApplication.translate('Units', 'Go')}"
    return f"{mb} {QCoreApplication.translate('Units', 'Mo')}"


KIND_TEXT = {
    "image": QT_TRANSLATE_NOOP("ConvertWindow", "Image"),
    "video": QT_TRANSLATE_NOOP("ConvertWindow", "Vidéo"),
    "audio": QT_TRANSLATE_NOOP("ConvertWindow", "Audio"),
    OTHER_KIND: QT_TRANSLATE_NOOP("ConvertWindow", "Autre"),
}
STATE_TEXT = {
    STATE_PENDING: QT_TRANSLATE_NOOP("ConvertWindow", "En attente"),
    STATE_RUNNING: QT_TRANSLATE_NOOP("ConvertWindow", "En cours"),
    STATE_DONE: QT_TRANSLATE_NOOP("ConvertWindow", "Terminé"),
    STATE_SKIPPED: QT_TRANSLATE_NOOP("ConvertWindow", "Déjà converti"),
    STATE_NO_ENCODER: QT_TRANSLATE_NOOP("ConvertWindow", "Encodeur manquant"),
    STATE_UNSUPPORTED: QT_TRANSLATE_NOOP("ConvertWindow", "Non pris en charge"),
    STATE_ERROR: QT_TRANSLATE_NOOP("ConvertWindow", "Erreur"),
    STATE_CANCELLED: QT_TRANSLATE_NOOP("ConvertWindow", "Annulé"),
    STATE_KEPT: QT_TRANSLATE_NOOP("ConvertWindow", "Source conservée"),
    STATE_COPIED: QT_TRANSLATE_NOOP("ConvertWindow", "Copié"),
    STATE_JSON_OMITTED: QT_TRANSLATE_NOOP("ConvertWindow", "JSON non copié"),
}


def _translate_in(context: str, text: str) -> str:
    """Traduit un libellé extrait par ``QT_TRANSLATE_NOOP`` au moment de l'affichage."""
    return QCoreApplication.translate(context, text)


def _columns() -> list[Column]:
    """Colonnes traduites dans la langue active ; ``COLUMNS`` garde les libellés sources."""
    return [replace(column, title=_translate_in(
        "ModuleWindow" if column.key == "date" else "ConvertWindow", column.title))
        for column in COLUMNS]


def _translate(text: str) -> str:
    """Traduit les mots de réglage que ``advanced.describe`` transmet à l'affichage."""
    texts = {
        "Niveau": QCoreApplication.translate("ConvertWindow", "Niveau"),
        "Effort": QCoreApplication.translate("ConvertWindow", "Effort"),
        "Compression": QCoreApplication.translate("ConvertWindow", "Compression"),
        "Profil": QCoreApplication.translate("ConvertWindow", "Profil"),
        "Preset": QCoreApplication.translate("ConvertWindow", "Preset"),
        "Distance": QCoreApplication.translate("ConvertWindow", "Distance"),
        "Qualité": QCoreApplication.translate("ConvertWindow", "Qualité"),
        "Threads": QCoreApplication.translate("ConvertWindow", "Threads"),
    }
    return texts.get(text, text)


def _translate_detail(text: str) -> str:
    """Traduit un mot de réglage ; en français seulement, le met en minuscule (preset 4)."""
    word = _translate(text)
    if not word:
        return word
    app = QCoreApplication.instance()
    language = app.property("azimut.language") if app is not None else None
    if language in (None, ""):
        try:
            from azimut.core.i18n import active_language
            language = active_language()
        except Exception:                                # application absente ou fermée
            language = None
    if language not in (None, "", "fr"):
        return word
    if word != text:
        return word                                     # traducteur actif sans propriété de langue
    return word[:1].lower() + word[1:]


def _profile_label(label: str) -> str:
    """Traduit un libellé de profil ; un profil vidéo composé garde « vidéo + audio »."""
    return " + ".join(QCoreApplication.translate("Profiles", part) for part in label.split(" + "))


def _format_text(profile: Profile, translate=None) -> str:
    """Colonne « Format et qualité » de la file : « AVIF — CRF 39 · preset 4 »."""
    detail = advanced.describe(profile, translate=translate or _translate_detail)
    label = _profile_label(profile.label)
    return f"{label} — {detail}" if detail else label


def _format_file_date(timestamp: float) -> str:
    """Date de modification locale de la source, telle que Takeout peut la réaligner."""
    if timestamp <= 0:
        return "—"
    try:
        return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M")
    except (ValueError, OverflowError, OSError):
        return "—"


class SettingsRail(QAbstractButton):
    """Onglet vertical du panneau Réglages, laissé visible quand le panneau est replié."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("SettingsRail")
        self._text = QCoreApplication.translate("ConvertWindow", "Réglages")
        self.setText(self._text)                 # rôle d'accessibilité « bouton » et nom lisible
        self.setAccessibleName(self._text)
        self.setToolTip(self._text)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        # Sans politique verticale extensible, le dock se réduit à une hauteur nulle.
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        self.setMinimumHeight(1)
        self._sync_width()
        connect_theme(self, self._sync_width)
        connect_theme(self, self.update)

    def _sync_width(self, *_args: object) -> None:
        self.setFixedWidth(scaled(30))

    def focusInEvent(self, event: QEvent) -> None:  # noqa: N802 - API Qt
        self.update()
        super().focusInEvent(event)

    def focusOutEvent(self, event: QEvent) -> None:  # noqa: N802 - API Qt
        self.update()
        super().focusOutEvent(event)

    def paintEvent(self, _event) -> None:  # noqa: N802 - API Qt
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            border = QColor(token("focus") if self.hasFocus() else token("border"))
            painter.setPen(border)
            painter.setBrush(QColor(token("surface_alt")))
            radius = scaled(8)
            painter.drawRoundedRect(self.rect().adjusted(0, 0, -1, -1), radius, radius)
            chevron = icons.pixmap("chevron-left", scaled(14), "muted")
            chevron_size = chevron.deviceIndependentSize()
            painter.drawPixmap(round((self.width() - chevron_size.width()) / 2), scaled(10), chevron)
            painter.setPen(QColor(token("muted")))
            painter.setFont(self.font())
            # Texte vertical : le panneau replié garde une largeur de 30 px seulement.
            painter.translate(self.width() / 2, self.height() / 2)
            painter.rotate(-90)
            painter.drawText(QRect(-self.height() // 2, -self.width() // 2,
                                   self.height(), self.width()),
                             int(Qt.AlignmentFlag.AlignCenter), self._text)
        finally:
            painter.end()


class ConvertWindow(ModuleWindow):
    """File d'attente de conversion : format de sortie et qualité réglés par famille de fichiers."""

    _BUTTON_ICONS = ModuleWindow._BUTTON_ICONS + (
        ("_mono_cancel_button", "cross", "text"),
    )

    def _help_tips_target(self) -> tuple[int, str] | None:
        """L'aide de Convert propose d'ouvrir Conseils sur « Qualité et CRF »."""
        from azimut.launcher.tips_dialog import TipsPage
        return (TipsPage.QUALITY, TipsPage.section_title(TipsPage.QUALITY))

    def __init__(self, spec: ModuleSpec = MODULE, parent: QWidget | None = None) -> None:
        super().__init__(spec, parent)
        self._items: list[SourceItem] = []
        self._keys: set[str] = set()
        self._encoders: frozenset[str] | None = None
        self._hardware_failed: frozenset[str] = frozenset()
        self._encoders_for: Path | None = None
        # La détection est terminée (réussie ou non). Distinct de `_encoders_for` : celui-ci
        # reste None quand FFmpeg est introuvable, ce qui laisserait « détection en cours » à vie.
        self._probe_done = False
        self._probe_worker: ProbeWorker | None = None
        self._retired_probes: list[ProbeWorker] = []
        self._close_waiting_probe = False
        self._probe_result: EncoderProbe | None = None
        self._probe_for: Path | None = None
        self._probe_pending = False
        self._probe_generation = 0
        self._closing = False
        self._ffmpeg: Path | None = None
        self._ffprobe: Path | None = None
        self._bins_ok = False
        self._pending: list[list[str]] = []
        self._visible: list[int] = []
        self._visible_rows: dict[int, int] = {}
        self._segment_bounds: list[float] = []
        self._sizes_out: dict[str, int] = {}
        # Dernier état connu de chaque fichier (clé path_key), conservé à travers les
        # changements de filtre ou de réglage : un fichier terminé reste terminé.
        self._row_states: dict[str, str] = {}
        self._row_progress: dict[str, int] = {}
        # Son sur un seul côté : clés des vidéos et audios à passer en mono et cache d'analyse par fichier.
        self._mono_repair: set[str] = set()
        self._mono_cache: dict[str, tuple[tuple[int, int, int, int] | None, ChannelAnalysis | None]] = {}
        self._mono_scan_pending = False                   # analyse reportée faute de FFmpeg
        # Sélection et ligne courante mémorisées par identité de fichier : un rendu
        # (filtre, réglage, ajout, conversion) ne les perd pas, même si le filtre masque
        # temporairement certaines lignes.
        self._selection_keys: list[str] = []
        self._current_key: str | None = None
        self._restoring_view = False
        self._pending_prefs: dict[str, object] = {}
        self._pending_render = False
        self._prefs_timer = QTimer(self)
        self._prefs_timer.setSingleShot(True)
        self._prefs_timer.setInterval(300)
        self._prefs_timer.timeout.connect(self._on_prefs_timer)
        # Pendant une conversion, les réglages se replient dans un rail de 30 px ;
        # un clic sur le rail rouvre le panneau, un clic sur son chevron le replie.
        self._conversion_active = False
        self._analysis_mode: str | None = None
        self._settings_retracted = False
        self._focus_mode = False
        self._focus_switching = False
        self._focus_target: QWidget | None = None
        self._focus_prev_state = Qt.WindowState.WindowNoState
        self._focus_prev_geometry = None
        self._focus_prev_normal_geometry = None
        self._focus_log_was_visible = False
        self.set_run_label(self.tr("Démarrer la conversion"))
        self.set_run_running_label(self.tr("Conversion en cours…"))
        self._use_default_output_armed = False
        self.run_button.countdownCancelled.connect(self._reset_default_output_flag)
        self._migrate_legacy_prefs()
        self._migrate_parallel_prefs()
        self._build_ui()
        self._focus_shortcut = QShortcut(QKeySequence("F11"), self)
        self._focus_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._focus_shortcut.activated.connect(self._toggle_focus_mode)
        self._locate_binaries(log=True)
        self.show_binary_status(("ffmpeg", "ffprobe"))
        # Timer possédé par la fenêtre (et non un singleShot détaché) : une fenêtre fermée
        # avant le tour de boucle ne lance pas une sonde FFmpeg dans le vide.
        self._probe_timer = QTimer(self)
        self._probe_timer.setSingleShot(True)
        self._probe_timer.timeout.connect(self._probe_encoders)
        self._probe_timer.start(0)

    # ── Interface ───────────────────────────────────────────────────────────
    def _build_ui(self) -> None:
        central = QWidget()
        lay = QVBoxLayout(central)
        self.drop = DropZone(self.tr("Glissez ici des fichiers ou des dossiers à convertir\n(ou cliquez pour parcourir)"))
        self.drop.pathsDropped.connect(self.open_paths)
        lay.addWidget(self.drop)
        self._mono_cancel_button = self._make_analysis_cancel_button(
            self.tr("Annuler l'analyse du son"),
            self.tr("Annuler l'analyse du son en cours"))
        self._mono_cancel_button.hide()
        self._progress_layout.addWidget(self._mono_cancel_button, 0)
        self._refresh_button_icons()

        # En flux comme Rename/Takeout : filtre d'affichage, seuil des fichiers volumineux,
        # actions sur la liste et plein écran passent à la ligne plutôt que d'être rognés.
        bar = FlowLayout(h_spacing=8, v_spacing=6)
        bar.addWidget(QLabel(self.tr("Afficher :")))
        self.cmb_filter = NoWheelComboBox()
        self.cmb_filter.addItems([_translate_in("ConvertWindow", label) for label in FILTERS])
        index = int(self.prefs.get("filter_index", 0) or 0)
        self.cmb_filter.setCurrentIndex(index if 0 <= index < len(FILTERS) else 0)
        self.cmb_filter.currentIndexChanged.connect(self._on_filter_changed)
        bar.addWidget(self.cmb_filter)
        raw_mb = self.prefs.get("large_mb", LARGE_MB_DEFAULT)
        try:
            self._large_mb = max(1, min(1_000_000, int(raw_mb or LARGE_MB_DEFAULT)))
        except (TypeError, ValueError):
            self._large_mb = LARGE_MB_DEFAULT
        self.btn_large = QPushButton()
        self.btn_large.setProperty("kind", "secondary")
        self.btn_large.setProperty("hasMenu", True)
        self.btn_large.setMinimumWidth(scaled(112))
        self.btn_large.setAccessibleName(self.tr("Taille minimale des fichiers affichés"))
        self._large_menu = QMenu(self.btn_large)
        self._large_actions: list[tuple[int, QAction]] = []
        for mb in LARGE_MB_PRESETS:
            action = self._large_menu.addAction(_threshold_label(mb))
            action.setCheckable(True)
            action.triggered.connect(lambda _checked=False, value=mb: self._set_large_threshold(value))
            self._large_actions.append((mb, action))
        self._large_menu.addSeparator()
        custom = self._large_menu.addAction(self.tr("Taille personnalisée…"))
        custom.triggered.connect(lambda _checked=False: self._choose_large_threshold())
        self.btn_large.setMenu(self._large_menu)
        self._refresh_large_button()
        bar.addWidget(self.btn_large)
        self.btn_remove = QPushButton(self.tr("Retirer la sélection"))
        self.btn_clear = QPushButton(self.tr("Vider la liste"))
        self.btn_remove.clicked.connect(self._on_remove)
        self.btn_clear.clicked.connect(self._on_clear)
        bar.addWidget(self.btn_remove)
        bar.addWidget(self.btn_clear)
        self.btn_focus = QPushButton(self.tr("Plein écran"))
        self.btn_focus.setProperty("kind", "secondary")
        self.btn_focus.setAccessibleName(self.tr("Plein écran"))
        self.btn_focus.setEnabled(False)
        self.btn_focus.clicked.connect(self._toggle_focus_mode)
        bar.addWidget(self.btn_focus)
        lay.addLayout(bar)

        self.table = DataTable(_columns())
        self.table.set_empty_text(self.tr("La file est vide : déposez des fichiers ou un dossier ci-dessus."))
        self.table.selectionRowsChanged.connect(self._on_table_selection_changed)
        self.table.selectionModel().currentChanged.connect(self._on_table_current_changed)
        lay.addWidget(self.table, 1)
        # Étape en cours et temps restant : sous le tableau, au-dessus de la barre de progression
        # globale qui reste unique pour tout le lot.
        self.stage_label = QLabel()
        self.stage_label.setProperty("role", "muted")
        self.stage_label.setWordWrap(True)
        self.stage_label.hide()
        lay.addWidget(self.stage_label)
        # Légende visible pendant la conversion : les couleurs de la barre ne sont plus
        # réservées à une infobulle, et la famille en cours y est mise en gras.
        self.progress_legend = SegmentLegend()
        lay.addWidget(self.progress_legend)
        self.progress_bar.valueChanged.connect(self._sync_legend_active)
        lay.addWidget(self.action_bar)
        self._build_output_prompt()
        self.pause_button = self._make_button(self.tr("Pause"), self._toggle_pause, "pause",
                                              tooltip=self.tr("Suspendre le lancement des prochains fichiers"))
        self.pause_button.setProperty("paused", False)
        # Entre « Conversion en cours… » et « Annuler » : la capsule se sépare en trois.
        self.pause_button.setProperty("keep_with_next", True)
        self.pause_button.hide()
        self.action_layout.insertWidget(1, self.pause_button)
        # L'ordre de tabulation suit l'ordre visuel : Démarrer → Pause → Annuler.
        QWidget.setTabOrder(self.run_button, self.pause_button)
        QWidget.setTabOrder(self.pause_button, self.cancel_button)
        self._action_morph.set_pause_button(self.pause_button)
        self._refresh_pause_icon()
        connect_theme(self, self._refresh_pause_icon)
        self.set_content(central)

        side = QWidget()
        sl = QVBoxLayout(side)
        # Le nommage reste visible dès l'ouverture du panneau, avant les réglages de format.
        naming = Card()
        self.chk_name_ext = SwitchRow(self.tr("Garder l'extension d'origine dans le nom"))
        self.chk_name_ext.setToolTip(self.tr("« photo_jpg.avif » au lieu de « photo.avif » : évite les collisions "
                                     "photo.jpg / photo.png et permet de retrouver le JSON Takeout."))
        self.chk_name_ext.setChecked(bool(self.prefs.get("name_ext", True)))
        self.chk_name_ext.toggled.connect(lambda v: self.prefs.set("name_ext", bool(v)))
        naming.body_layout.addWidget(self.chk_name_ext)
        sl.addWidget(naming)
        sl.addWidget(self._build_format_card())

        card_o = Card(self.tr("Sortie"))
        self.chk_recursive = SwitchRow(self.tr("Sous-dossiers"))
        self.chk_recursive.setToolTip(self.tr(
            "Inclut aussi les fichiers des sous-dossiers quand vous ajoutez un dossier ; décoché, "
            "seuls les fichiers directement dans le dossier sont analysés."))
        self.chk_recursive.setChecked(bool(self.prefs.get("recursive", True)))
        self.chk_recursive.toggled.connect(lambda v: self.prefs.set("recursive", bool(v)))
        self._out_dir = ""
        self.btn_out = QPushButton(self.tr("Sortie…"))
        self.btn_out.setObjectName("OutputButton")
        self.btn_out.setProperty("kind", "secondary")
        self.btn_out.setIconSize(QSize(scaled(16), scaled(16)))
        self.btn_out.setAccessibleName(self.tr("Dossier de sortie"))
        self.btn_out.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.btn_out.clicked.connect(lambda _checked=False: self._choose_output_dir())
        self.btn_out.customContextMenuRequested.connect(self._show_output_menu)
        self._refresh_out_button()
        self.action_layout.insertWidget(0, self.btn_out)
        self.btn_verify = self._make_button(
            self.tr("Vérifier la sortie…"), self._on_verify, "secondary",
            tooltip=self.tr("Après un arrêt forcé ou un plantage : cherche les fichiers incomplets ou corrompus "
                            "du dossier de sortie et propose de les supprimer pour les reconvertir."))
        self.action_layout.insertWidget(1, self.btn_verify)
        self.btn_preview = self._make_button(
            self.tr("Aperçu…"), self._on_preview, "secondary",
            tooltip=self.tr("Voir les sorties prévues, la taille des sources et l'espace libre, sans rien écrire."))
        self.action_layout.insertWidget(2, self.btn_preview)
        connect_theme(self, self._refresh_out_button)
        self.chk_deinterlace = SwitchRow(self.tr("Désentrelacer les vidéos entrelacées (VRO, DVD, DV)"))
        self.chk_deinterlace.setToolTip(self.tr(
            "Un camescope ou un DVD enregistre deux demi-images par image. AV1, VP9 et le WebM ne savent pas "
            "transporter l'entrelacement : sans désentrelacement, les mouvements rapides montrent des hachures "
            "horizontales. Azimut reconstruit une image par demi-image (bwdif) et double le rythme "
            "(25 → 50 images/s) pour garder un mouvement fluide ; les vidéos progressives ne sont pas "
            "modifiées. Décochez pour conserver l'entrelacement d'origine."))
        self.chk_deinterlace.setChecked(bool(self.prefs.get("deinterlace", True)))
        self.chk_deinterlace.toggled.connect(lambda v: self.prefs.set("deinterlace", bool(v)))
        self.chk_mono = SwitchRow(self.tr("Passer en mono"))
        self.chk_mono.setToolTip(self.tr(
            "Analyse le son des vidéos et audios de la file : si un fichier a un son uniquement d'un côté "
            "(droite ou gauche), toute sa piste audio passe en mono ; un second clic annule."))
        self.chk_mono.setChecked(bool(self.prefs.get("mono_repair", True)))
        self.chk_mono.toggled.connect(self._on_mono_toggled)
        self.chk_takeout = SwitchRow(self.tr("Réinjecter date et GPS des JSON Google Takeout"))
        self.chk_takeout.setToolTip(self.tr("Si un JSON compagnon est trouvé à côté du fichier, sa date de prise de vue et "
                                    "sa position sont écrites dans le fichier converti (ExifTool)."))
        self.chk_takeout.setChecked(bool(self.prefs.get("takeout", True)))
        self.chk_takeout.toggled.connect(lambda v: self.prefs.set("takeout", bool(v)))
        self.chk_strip_metadata = SwitchRow(self.tr("Retirer les métadonnées (date, GPS, appareil)"))
        self.chk_strip_metadata.setToolTip(self.tr(
            "Les fichiers produits ne gardent ni date de prise de vue, ni position GPS, ni modèle d'appareil. "
            "Utile avant de partager des photos. Une sortie déjà convertie est refaite pour les retirer."))
        self.chk_strip_metadata.setChecked(bool(self.prefs.get("strip_metadata", False)))
        self.chk_strip_metadata.toggled.connect(lambda v: self.prefs.set("strip_metadata", bool(v)))
        card_o.body_layout.addWidget(self.chk_recursive)
        card_o.body_layout.addWidget(self.chk_deinterlace)
        card_o.body_layout.addWidget(self.chk_mono)
        self.chk_copy_others = SwitchRow(self.tr("Copier aussi les autres fichiers (PDF, documents…)"))
        self.chk_copy_others.setToolTip(self.tr("Les fichiers qui ne sont ni des images, ni des audios, ni des vidéos sont "
                                        "copiés tels quels dans le dossier de sortie, à la même place que dans la "
                                        "source. Sans cette case, ils sont ignorés."))
        self.chk_copy_others.setChecked(bool(self.prefs.get("copy_others", True)))
        self.chk_copy_others.toggled.connect(self._on_copy_others_toggled)
        self.chk_skip_json = SwitchRow(self.tr("Ne pas recopier les JSON Takeout déjà réinjectés"))
        self.chk_skip_json.setToolTip(self._skip_json_base_tooltip())
        self.chk_skip_json.setChecked(bool(self.prefs.get("skip_takeout_json", True)))
        self.chk_skip_json.toggled.connect(lambda v: self.prefs.set("skip_takeout_json", bool(v)))
        self.chk_takeout.toggled.connect(self._sync_skip_json_enabled)
        self.chk_copy_others.toggled.connect(self._sync_skip_json_enabled)
        self.chk_strip_metadata.toggled.connect(self._sync_skip_json_enabled)
        card_o.body_layout.addWidget(self.chk_takeout)
        card_o.body_layout.addWidget(self.chk_strip_metadata)
        card_o.body_layout.addWidget(self.chk_copy_others)
        card_o.body_layout.addWidget(self.chk_skip_json)
        sl.addWidget(card_o)

        sl.addStretch(1)
        scroll = QScrollArea()                       # le panneau de réglages peut dépasser la hauteur de la fenêtre
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setWidget(side)
        # La largeur vient de ModuleWindow : elle est commune à tous les panneaux de réglages.
        self.set_side_panel(scroll, self.tr("Réglages"))
        self._build_settings_rail()
        self._lockables: list[QWidget] = [self.codec_tree, self.chk_recursive, self.btn_out, self.btn_verify,
                                          self.btn_preview, self.output_prompt,
                                          self.cmb_filter, self.btn_large, self.btn_remove, self.btn_clear,
                                          self.chk_name_ext, self.chk_deinterlace, self.chk_mono, self.chk_takeout,
                                          self.chk_strip_metadata, self.chk_copy_others, self.chk_skip_json]
        self._sync_skip_json_enabled()
        self._update_large_filter()
        self._annotate_profiles()
        self._load_advanced()
        self._refresh_queue_actions()
        self._refresh_hardware_status()

    def _make_analysis_cancel_button(self, text: str, tooltip: str) -> ContextCancelButton:
        button = self._make_button(text, self.cancel_current, "danger", tooltip=tooltip,
                                   button_class=ContextCancelButton)
        button.setAccessibleName(text)
        return button

    def _build_output_prompt(self) -> None:
        """Zone interactive proposée au démarrage quand aucun dossier de sortie n'est choisi."""
        prompt = self.output_prompt = QFrame()
        prompt.setObjectName("OutputPrompt")
        prompt.setAccessibleName(self.tr("Choisir une destination de sortie"))
        prompt.setVisible(False)
        layout = QVBoxLayout(prompt)
        layout.setContentsMargins(scaled(12), scaled(8), scaled(12), scaled(10))
        layout.setSpacing(scaled(6))
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(scaled(6))
        title = self.output_prompt_title = QLabel(self.tr("Choisir une destination de sortie"))
        title.setProperty("role", "title")
        title.setWordWrap(True)
        header.addWidget(title, 1)
        close = self.output_prompt_close = QToolButton()
        close.setObjectName("OutputPromptClose")
        close.setAutoRaise(True)
        close.setCursor(Qt.CursorShape.PointingHandCursor)
        close.setIcon(icons.icon("cross", "muted", scaled(14)))
        close.setIconSize(QSize(scaled(14), scaled(14)))
        close.setToolTip(self.tr("Fermer"))
        close.setAccessibleName(self.tr("Fermer"))
        close.clicked.connect(self._dismiss_output_prompt)
        header.addWidget(close)
        layout.addLayout(header)
        text = self.output_prompt_text = QLabel(self.tr(
            "Aucun dossier de sortie n'est choisi. Choisissez un dossier, ou utilisez le dossier par défaut "
            "« <source>_Converted » à côté de chaque dossier ajouté. Un dossier est obligatoire pour les "
            "fichiers ajoutés isolément."))
        text.setWordWrap(True)
        text.setProperty("role", "muted")
        layout.addWidget(text)
        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(scaled(8))
        choose = self.output_prompt_choose = QPushButton(self.tr("Choisir un dossier…"))
        choose.setProperty("kind", "primary")
        choose.clicked.connect(self._choose_output_from_prompt)
        buttons.addWidget(choose)
        default = self.output_prompt_default = QPushButton(self.tr("Utiliser le dossier par défaut"))
        default.setProperty("kind", "secondary")
        default.clicked.connect(self._use_default_output)
        buttons.addWidget(default)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        self.action_bar.layout().insertWidget(0, prompt)

    # ── Format et qualité ───────────────────────────────────────────────────
    def _build_format_card(self) -> QWidget:
        """Panneau unique, sans titre de carte : les sections Images / Vidéos / Audio portent la hiérarchie."""
        card = Card()
        # L'en-tête retiré laisse toute la place au panneau : marges égales pour qu'il respire.
        card.layout().setContentsMargins(16, 16, 16, 16)
        tree = self.codec_tree = CodecPanel()
        card.body_layout.addWidget(tree)
        for kind in KINDS:
            tree.set_selected(kind, str(self.prefs.get(f"profile_{kind}", "")))
        tree.set_video_audio(str(self.prefs.get("profile_video_audio", "")))
        tree.set_hdr_mode(str(self.prefs.get("hdr_mode", "T")))
        tree.slider_threads.set_value(advanced.clamp_threads(self.prefs.get("threads", 0)))
        tree.set_parallel(str(self.prefs.get("parallel_mode", "auto")),
                          {kind: self.prefs.get(f"parallel_{kind}", 1) for kind in advanced.PARALLEL_KINDS})
        tree.chk_low_priority.setChecked(bool(self.prefs.get("low_priority", True)))
        tree.chk_memory.setChecked(bool(self.prefs.get("memory_guard", True)))
        tree.codecChanged.connect(self._on_codec_changed)
        tree.videoAudioChanged.connect(self._on_video_audio_changed)
        tree.qualityEdited.connect(self._on_quality_edited)
        tree.resetRequested.connect(self._reset_quality)
        tree.hdrChanged.connect(self._on_hdr_changed)
        tree.performanceChanged.connect(self._on_perf_changed)
        return card

    # ── Panneau de réglages repliable ───────────────────────────────────────
    def _build_settings_rail(self) -> None:
        """Rail vertical affiché quand le panneau est replié : un clic le déroule."""
        rail = self._settings_rail = SettingsRail()
        rail.clicked.connect(lambda _checked=False: self._open_settings_panel())
        dock = self._rail_dock = QDockWidget(self)
        dock.setObjectName("SideRailDock")
        dock.setFeatures(QDockWidget.DockWidgetFeature.NoDockWidgetFeatures)
        dock.setAllowedAreas(Qt.DockWidgetArea.RightDockWidgetArea)
        title = QWidget()
        title.setFixedHeight(0)
        dock.setTitleBarWidget(title)
        dock.setWidget(rail)
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, dock)
        dock.hide()

        self._collapse_settings = QToolButton()
        button = self._collapse_settings
        button.setAutoRaise(True)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setFixedSize(scaled(28), scaled(28))
        button.setIconSize(QSize(scaled(16), scaled(16)))
        button.setToolTip(self.tr("Réglages"))
        button.setAccessibleName(self.tr("Réglages"))
        button.clicked.connect(self._collapse_settings_panel)
        button.hide()
        if self.side_dock is not None:
            title_bar = self.side_dock.titleBarWidget()
            if title_bar is not None and title_bar.layout() is not None:
                title_bar.layout().addWidget(button)
        connect_theme(self, self._refresh_collapse_icon)
        self._refresh_collapse_icon()
        connect_theme(self, self._sync_settings_rail)
        self._sync_settings_rail()

    def _sync_settings_rail(self, *_args: object) -> None:
        dock = getattr(self, "_rail_dock", None)
        if dock is None:
            return
        width = scaled(30)
        dock.setMinimumSize(width, 0)
        dock.setMaximumWidth(width)

    def _refresh_collapse_icon(self, *_args: object) -> None:
        button = getattr(self, "_collapse_settings", None)
        if button is not None:
            button.setIcon(icons.icon("chevron-right", "text", scaled(16)))
            button.setIconSize(QSize(scaled(16), scaled(16)))

    def _retract_settings_panel(self) -> None:
        """Le panneau laisse toute la largeur au tableau ; le rail permet de le rouvrir."""
        self._settings_retracted = True
        if self._collapse_settings is not None:
            self._collapse_settings.hide()
        if self.side_dock is not None:
            focus = QApplication.focusWidget()
            if focus is not None and (focus is self.side_dock or self.side_dock.isAncestorOf(focus)):
                self.table.setFocus()
            self.side_dock.hide()
        if self._rail_dock is not None:
            self._rail_dock.show()

    def _restore_settings_panel(self) -> None:
        """Le panneau complet reprend sa place."""
        self._settings_retracted = False
        if self._collapse_settings is not None:
            self._collapse_settings.hide()
        if self._rail_dock is not None:
            self._rail_dock.hide()
        if self.side_dock is not None:
            self.side_dock.show()
            self._sync_side_panel_width()

    def _open_settings_panel(self) -> None:
        """Clic sur le rail : le panneau complet s'ouvre et reste ouvert."""
        if not self._settings_retracted:
            return
        if self._rail_dock is not None:
            self._rail_dock.hide()          # une seule barre latérale : le panneau prend toute la hauteur
        if self.side_dock is not None:
            if self.side_dock.isHidden():
                self.side_dock.show()
                self._sync_side_panel_width()
        if self._collapse_settings is not None:
            self._collapse_settings.show()
            self._collapse_settings.setFocus(Qt.FocusReason.OtherFocusReason)

    def _collapse_settings_panel(self) -> None:
        """Clic sur le chevron du panneau : il se replie dans le rail."""
        if not self._settings_retracted:
            return
        if self.side_dock is not None:
            self.side_dock.hide()
        if self._rail_dock is not None:
            self._rail_dock.show()
        if self._collapse_settings is not None:
            self._collapse_settings.hide()
        self.table.setFocus(Qt.FocusReason.OtherFocusReason)

    # ── Plein écran ─────────────────────────────────────────────────────────
    def _toggle_focus_mode(self) -> None:
        """Bascule entre la fenêtre complète et la liste en plein écran."""
        self._set_focus_mode(not self._focus_mode)

    def _set_focus_mode(self, enabled: bool, *, restore_window: bool = True) -> None:
        """Donne tout l'écran à la liste et à ses actions.

        L'en-tête, la barre d'outils, le menu et la zone de dépôt se replient. Le
        panneau Réglages se replie aussi dans son rail : un clic le rouvre. Dans
        Azimut, seule la place de l'onglet est donnée à la liste.
        """
        enabled = bool(enabled)
        if enabled and not self._items:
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
                self.drop.hide()
                if self._focus_log_was_visible:
                    self.log_dock.hide()
                self._retract_settings_panel()
                self._apply_window_limits()
                if not self._embedded:
                    self._focus_prev_state = self.windowState()
                    self._focus_prev_geometry = self.geometry()
                    self._focus_prev_normal_geometry = self.normalGeometry()
                    self.showFullScreen()
                self.table.setFocus(Qt.FocusReason.OtherFocusReason)
            else:
                self.header.show()
                self.drop.show()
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
                if not self._conversion_active:
                    self._restore_settings_panel()
            self._sync_focus_controls()
        finally:
            self._focus_switching = False

    def _sync_focus_controls(self) -> None:
        """Le bouton nomme exactement ce que fera le prochain clic."""
        button = getattr(self, "btn_focus", None)
        if button is None:
            return
        button.setText(self.tr("Quitter le plein écran") if self._focus_mode
                       else self.tr("Plein écran"))
        button.setAccessibleName(button.text())
        button.setToolTip(f"{button.text()} (F11)")
        button.setEnabled(bool(self._items) or self._focus_mode)

    def _focus_minimum_size(self) -> tuple[int, int]:
        """Minimum du plein écran : le tableau et les actions restent utiles."""
        return scaled(720), scaled(400)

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
        """Échap quitte le plein écran ou annule l'analyse en cours."""
        if event.key() == Qt.Key.Key_Escape:
            if self._focus_mode:
                self._set_focus_mode(False)
                event.accept()
                return
            if self._analysis_mode and self.is_busy():
                self.cancel_current()
                event.accept()
                return
        super().keyPressEvent(event)

    def _help_shortcuts(self) -> list[tuple[str, str]]:
        """Ajoute F11 à l'aide commune de l'ossature."""
        entries = super()._help_shortcuts()
        entries.append((self._shortcut_text("F11"), self.tr("Plein écran")))
        return entries

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802 - API Qt
        """Une sortie de plein écran venue de l'extérieur replie le mode aussi."""
        super().changeEvent(event)
        if (event.type() == QEvent.Type.WindowStateChange and self._focus_mode
                and not self._focus_switching and not self._embedded):
            QTimer.singleShot(0, self._check_focus_fullscreen)

    def _migrate_legacy_prefs(self) -> None:
        """Reprend le choix et les réglages enregistrés avec les anciens profils (AVIF « HQ », WebM « max »…)."""
        if self.prefs.get("repair_mono"):
            self.prefs.set("repair_mono", False)          # ancienne option supprimée
        selected = {k: str(self.prefs.get(f"profile_{k}", "") or "") for k in KINDS}
        store = self._overrides_store()
        if not any(pid in LEGACY_PROFILES for pid in (*selected.values(), *store)):
            self._migrate_video_audio_overrides(store)
            self._migrate_video_bitrate(store)
            self.prefs.set("advanced", store)
            return
        new_sel, new_store = advanced.migrate_legacy(selected, store)
        for kind, pid in new_sel.items():
            if pid != selected[kind]:
                self.prefs.set(f"profile_{kind}", pid)
        self._migrate_video_audio_overrides(new_store)
        self._migrate_video_bitrate(new_store)
        self.prefs.set("advanced", new_store)

    def _migrate_parallel_prefs(self) -> None:
        """Reprend l'ancien réglage unique « En parallèle » : au-delà de 1, il devient manuel pour les quatre familles."""
        if self.prefs.get("parallel_mode") is not None:
            return
        self.prefs.set("parallel_mode", "auto")
        legacy = self.prefs.get("parallel", None)
        if legacy is None:
            return
        count = advanced.clamp_parallel(legacy)
        if count <= 1:
            return
        self.prefs.set("parallel_mode", "manual")
        for kind in advanced.PARALLEL_KINDS:
            self.prefs.set(f"parallel_{kind}", advanced.clamp_parallel(count, kind))

    def _migrate_video_audio_overrides(self, store: dict) -> None:
        """Sépare les réglages historiquement partagés : la vidéo garde une copie de la famille Audio."""
        if bool(self.prefs.get("video_audio_split", False)):
            return
        for profile in PROFILES:
            key = advanced.video_audio_key(profile.id)
            if profile.kind == "audio" and key not in store and isinstance(store.get(profile.id), dict):
                store[key] = dict(store[profile.id])
        self.prefs.set("video_audio_split", True)

    def _migrate_video_bitrate(self, store: dict) -> None:
        """Le débit audio était réglé sur le profil vidéo : il appartient maintenant au codec audio choisi."""
        try:
            video = get_profile(str(self.prefs.get("profile_video", "") or ""))
        except KeyError:
            return
        saved = store.get(video.id)
        if not isinstance(saved, dict) or "bitrate" not in saved:
            return
        audio = audio_codecs_for(video)[0]
        value = saved.pop("bitrate")
        key = advanced.video_audio_key(audio.id)
        if value is not None:
            store[key] = {**dict(store.get(key) or {}), "bitrate": value}
        if not saved:
            store.pop(video.id, None)
        self.prefs.set("profile_video_audio", audio.id)

    def _profile(self, kind: str) -> Profile:
        """Profil effectif : codec choisi + curseurs de qualité + threads (vidéo : codec image + codec audio)."""
        self._flush_pending_prefs()
        base = self._base_profile(kind)
        store = self._overrides_store()
        threads = advanced.clamp_threads(self.prefs.get("threads", 0))
        eff = advanced.apply_overrides(base, advanced.Overrides.from_dict(store.get(base.id)), threads,
                                       self._encoders)
        if kind == "video":
            audio = self._base_audio_for_video()
            audio = advanced.apply_overrides(audio, advanced.Overrides.from_dict(
                store.get(advanced.video_audio_key(audio.id))), 0,
                                             self._encoders)
            eff = compose_video(eff, audio)
        if eff.kind == "video":
            eff = replace(eff, hdr_mode=str(self.prefs.get("hdr_mode", "T")))
        return eff

    def _base_audio_for_video(self) -> Profile:
        """Codec audio choisi pour la vidéo, ou le premier compatible avec ce codec."""
        video = self._base_profile("video")
        pid = self.codec_tree.selected("video_audio")
        if pid:
            try:
                audio = get_profile(pid)
            except KeyError:
                audio = None
            if audio is not None and audio.kind == "audio" and audio_fits(video, pid):
                return audio
        return audio_codecs_for(video)[0]

    def _profiles(self) -> dict[str, Profile]:
        profiles = {k: self._profile(k) for k in KINDS}
        profiles[OTHER_KIND] = COPY_PROFILE
        return profiles

    def _reason_text(self, reason: str) -> str:
        """Traduit les raisons internes du moteur pour les messages visibles."""
        texts = {
            "pillow-heif manquant": self.tr("pillow-heif manquant"),
            "périphérique VA-API absent": self.tr("périphérique VA-API absent"),
            "pilote ou GPU ne répond pas": self.tr("pilote ou GPU ne répond pas"),
            "encodeur manquant": self.tr("encodeur manquant"),
        }
        return texts.get(reason, reason)

    def _annotate_profiles(self) -> None:
        """Marque dans les listes les codecs impossibles avec ce ffmpeg."""
        for p in PROFILES:
            # L'audio a sa propre liste : ne pas le compter pour la disponibilité du codec vidéo.
            check = replace(p, audio_encoders=()) if p.kind == "video" else p
            reason = profile_unavailable_reason(check, self._encoders, self._hardware_failed)
            self.codec_tree.set_codec_available(p.id, reason is None,
                                               reason or self.tr("encodeur manquant"))

    def _overrides_store(self) -> dict:
        # Un glissement de curseur pas encore écrit reste la source la plus récente.
        data = self._pending_prefs.get("advanced", self.prefs.get("advanced", {}))
        return dict(data) if isinstance(data, dict) else {}

    # ── Écriture groupée des préférences ────────────────────────────────────
    def _queue_prefs(self, values: dict[str, object], *, render: bool = False) -> None:
        """Reporte l'écriture disque : un glissement de curseur ne sauvegarde qu'une fois."""
        self._pending_prefs.update(values)
        if render:
            self._pending_render = True
        self._prefs_timer.start()

    def _flush_pending_prefs(self) -> bool:
        """Écrit les réglages en attente en une seule fois ; vrai si un rendu reste à faire."""
        self._prefs_timer.stop()
        values, render = self._pending_prefs, self._pending_render
        self._pending_prefs = {}
        self._pending_render = False
        if values:
            self.prefs.update(values)
        return render

    def _on_prefs_timer(self) -> None:
        render = self._flush_pending_prefs()
        if render and not self.is_busy():
            self._refresh_states()

    def _base_profile(self, kind: str) -> Profile:
        try:
            return get_profile(self.codec_tree.selected(kind))
        except KeyError:
            return default_profile(kind)

    def _load_advanced(self) -> None:
        """Remplit les curseurs de chaque codec avec ses valeurs d'origine ou personnalisées."""
        store = self._overrides_store()
        for base in PROFILES:
            ov = advanced.Overrides.from_dict(store.get(base.id))
            eff = advanced.apply_overrides(base, ov, 0, self._encoders)
            video_audio_eff = None
            if base.kind == "audio":
                video_audio_eff = advanced.apply_overrides(
                    base, advanced.Overrides.from_dict(store.get(advanced.video_audio_key(base.id))),
                    0, self._encoders)
            self.codec_tree.configure(base, eff, self._encoders, video_audio_eff)

    def _on_quality_edited(self, profile_id: str) -> None:
        if profile_id.startswith(advanced.VIDEO_AUDIO_PREFIX):
            base = get_profile(profile_id[len(advanced.VIDEO_AUDIO_PREFIX):])
            overrides = self.codec_tree.read_video_audio_overrides(base.id)
        else:
            base = get_profile(profile_id)
            overrides = self.codec_tree.read_overrides(profile_id)
        diff = advanced.overrides_diff(base, overrides)
        store = self._overrides_store()
        if diff:
            store[profile_id] = diff
        else:
            store.pop(profile_id, None)
        self._queue_prefs({"advanced": store}, render=True)

    def _reset_quality(self, profile_id: str) -> None:
        self._flush_pending_prefs()
        store = self._overrides_store()
        store.pop(profile_id, None)
        self.prefs.set("advanced", store)
        self._load_advanced()
        self._refresh_states()

    def _on_codec_changed(self, kind: str, profile_id: str) -> None:
        self._flush_pending_prefs()
        self.prefs.set(f"profile_{kind}", profile_id)
        if kind == "video":
            self.prefs.set("profile_video_audio", self.codec_tree.selected("video_audio"))
        self._refresh_states()

    def _on_video_audio_changed(self, profile_id: str) -> None:
        if profile_id:
            self._flush_pending_prefs()
            self.prefs.set("profile_video_audio", profile_id)
            self._refresh_states()

    def _on_hdr_changed(self, mode: str) -> None:
        self._flush_pending_prefs()
        self.prefs.set("hdr_mode", mode)
        self._refresh_states()

    def _on_perf_changed(self) -> None:
        tree = self.codec_tree
        values: dict[str, object] = {
            "threads": int(tree.slider_threads.value()),
            "parallel_mode": tree.parallel_mode(),
            "low_priority": bool(tree.chk_low_priority.isChecked()),
            "memory_guard": bool(tree.chk_memory.isChecked()),
        }
        for kind, value in tree.parallel_values().items():
            values[f"parallel_{kind}"] = int(value)
        self._queue_prefs(values, render=True)

    # ── Binaires et encodeurs ───────────────────────────────────────────────
    def _locate_binaries(self, *, log: bool) -> bool:
        found: dict[str, Path] = {}
        for name in ("ffmpeg", "ffprobe"):
            try:
                found[name] = binaries.require(name)
            except BinaryNotFoundError as exc:
                if log:
                    self.log_panel.append_log("ERR", str(exc))
        self._ffmpeg, self._ffprobe = found.get("ffmpeg"), found.get("ffprobe")
        self._bins_ok = len(found) == 2
        if not self._bins_ok and log:
            self.log_panel.append_log("WARN", "La conversion est désactivée tant que FFmpeg est introuvable "
                                              "(Préférences… pour indiquer son chemin).")
        if hasattr(self, "codec_tree"):
            if self._bins_ok:
                self._refresh_hardware_status()
            else:
                self.codec_tree.set_hardware_status(
                    self.tr("FFmpeg introuvable : matériel GPU indéterminable."))
        self._refresh_run_state()
        if self._bins_ok and self._mono_scan_pending:
            self._mono_scan_pending = False
            QTimer.singleShot(0, self._resume_mono_scan)
        return self._bins_ok

    def _available_backends(self) -> list[tuple[str, list[str]]]:
        if not self._encoders:
            return []
        return engine.hardware_backends(self._encoders - self._hardware_failed)

    def _hardware_text(self) -> str:
        """Matériel détecté et codecs disponibles, affiché au-dessus de la liste des codecs vidéo."""
        if self._encoders is None:
            if not self._probe_done:
                return self.tr("Matériel : détection en cours…")
            return self.tr("Matériel : indéterminé (FFmpeg n'a pas listé ses encodeurs).")

        def describe(backends: list[tuple[str, list[str]]]) -> str:
            return " · ".join(f"{HARDWARE_NAMES.get(backend, backend)} ({', '.join(codecs)})"
                             for backend, codecs in backends)

        available = self._available_backends()
        failed = engine.hardware_backends(self._hardware_failed)
        if failed:
            if available:
                return self.tr("GPU : {backends} · pilote ou GPU ne répond pas : {failed}").format(
                    backends=describe(available), failed=describe(failed))
            return self.tr("GPU détecté mais le pilote ou le GPU ne répond pas : {failed} ; les profils "
                           "marqués GPU resteront indisponibles.").format(failed=describe(failed))
        if not available:
            return self.tr("Aucune accélération GPU détectée : les profils marqués GPU resteront "
                           "indisponibles, la conversion se fait par le processeur.")
        return self.tr("GPU : {backends}").format(backends=describe(available))

    def _has_gpu_hardware(self) -> bool:
        return bool(self._available_backends())

    def _refresh_hardware_status(self) -> None:
        tree = getattr(self, "codec_tree", None)
        if tree is not None:
            tree.set_hardware_status(self._hardware_text())
            tree.set_quality_hint_visible(self._has_gpu_hardware())

    def _probe_encoders(self) -> None:
        if self._closing or not self._bins_ok or self._ffmpeg is None:
            return
        if self.is_busy():
            self._probe_timer.start(100)     # un autre traitement tourne : ne pas lancer FFmpeg en parallèle
            return
        if self._probe_worker is not None:
            self._probe_pending = True
            return
        self._probe_done = False
        self._probe_result = None
        self._probe_generation += 1
        generation = self._probe_generation
        worker = ProbeWorker(self._ffmpeg, self)
        self._probe_worker = worker
        self._probe_for = self._ffmpeg
        worker.log.connect(self.log_panel.append_log)
        worker.completed.connect(lambda result, g=generation: self._on_probe_completed(result, g))
        worker.failed.connect(lambda message, g=generation: self._on_probe_failed(message, g))
        worker.finished.connect(lambda g=generation: self._on_probe_finished(g))
        worker.start()

    def _on_probe_completed(self, result: object, generation: int | None = None) -> None:
        if self._closing:
            return
        if generation is not None and generation != self._probe_generation:
            return
        if not isinstance(result, EncoderProbe):
            return
        self._probe_result = result
        self._apply_deferred_probe()

    def _apply_deferred_probe(self) -> None:
        """Applique le résultat de la sonde dès qu'aucun autre traitement ne tourne."""
        result = self._probe_result
        if result is None or self._closing:
            return
        if self.is_busy():
            return                                          # résultat différé : les réglages ne bougent pas en plein lot
        self._probe_result = None
        if self._probe_for != self._ffmpeg:
            self._probe_timer.start(0)                      # sonde d'un ancien FFmpeg : relancer pour le nouveau
            return
        self._apply_encoders(result)

    def _on_probe_finished(self, generation: int | None = None) -> None:
        if generation is not None and generation != self._probe_generation:
            return                                          # fin d'une sonde annulée ou remplacée
        worker = self._probe_worker
        if worker is not None:
            self._probe_worker = None
            worker.deleteLater()
        if self._probe_pending and not self._closing:
            self._probe_pending = False
            self._probe_timer.start(0)
        self._apply_deferred_probe()

    def _on_probe_failed(self, _message: str = "", generation: int | None = None) -> None:
        """Détection impossible : le matériel reste indéterminé au lieu d'afficher « en cours » à vie."""
        if self._closing:
            return
        if generation is not None and generation != self._probe_generation:
            return
        if self._probe_worker is not None and self._probe_for != self._ffmpeg:
            return                                          # échec d'un ancien FFmpeg : résultat ignoré
        self._encoders = None
        self._hardware_failed = frozenset()
        self._encoders_for = self._ffmpeg
        self._probe_done = True
        self._refresh_hardware_status()
        if not self.is_busy():
            self._after_worker()

    def _apply_encoders(self, result: EncoderProbe) -> None:
        self._encoders, self._hardware_failed = result.encoders, result.hardware_failed
        self._encoders_for = self._ffmpeg
        self._probe_done = True
        self.codec_tree.set_visible_encoders(self._encoders)
        self._annotate_profiles()
        self._load_advanced()
        self._refresh_states()
        self._refresh_hardware_status()
        if self._encoders is not None:
            bad = [_profile_label(p.label) for p in PROFILES
                   if self.codec_tree.profile_is_visible(p)
                   and profile_unavailable_reason(p, self._encoders, self._hardware_failed)]
            if bad:
                self.log_panel.append_log("WARN", "Formats indisponibles avec ce FFmpeg : " + " ; ".join(bad) + ".")
            else:
                self.log_panel.append_log("INFO", f"{len(self._encoders)} encodeurs détectés : tous les formats sont disponibles.")

    def _on_encoders(self, result: EncoderProbe) -> None:
        self._apply_encoders(result)
        if not self.is_busy():
            self._after_worker()

    def _probe_alive(self) -> bool:
        """Vrai si une sonde (active ou annulée) n'a pas encore signalé sa fin."""
        return self._probe_worker is not None or bool(self._retired_probes)

    def _on_retired_probe_finished(self, worker: ProbeWorker) -> None:
        """Nettoie une sonde annulée quand son fil se termine, sans attente bloquante."""
        if worker not in self._retired_probes:
            return
        self._retired_probes.remove(worker)
        with suppress(RuntimeError):                     # objet déjà détruit
            worker.deleteLater()
        if self._close_waiting_probe and not self._probe_alive():
            self._close_waiting_probe = False
            QTimer.singleShot(0, self.close)

    def _cancel_probe(self) -> None:
        """Annule la sonde d'encodeurs sans jamais bloquer le fil graphique.

        Le worker quitte la liste active tout de suite (une nouvelle sonde ou un lot
        peut partir) ; son fil se termine en arrière-plan et sa référence est libérée
        au signal ``finished``. La fermeture est reportée tant qu'un fil vit encore.
        """
        self._probe_pending = False
        self._probe_result = None
        self._probe_generation += 1
        worker = self._probe_worker
        if worker is None:
            return
        self._probe_worker = None
        self._retired_probes.append(worker)
        worker.finished.connect(lambda w=worker: self._on_retired_probe_finished(w))
        worker.cancel()
        if worker.isFinished():                          # fini entre-temps : le signal est déjà passé
            self._on_retired_probe_finished(worker)

    # ── Gestion de la file ──────────────────────────────────────────────────
    def _matches_filter(self, item: SourceItem) -> bool:
        index = self.cmb_filter.currentIndex()
        if index == FILTER_LARGE:
            return item.size >= self._large_mb * 1024 * 1024
        return item.kind == FILTER_KINDS.get(index, item.kind)

    def _selected_visible_keys(self) -> list[str]:
        """Clés path_key des lignes sélectionnées dans la vue, dans l'ordre d'affichage."""
        keys: list[str] = []
        for row in self.table.selected_rows():
            if 0 <= row < len(self._visible):
                key = path_key(self._items[self._visible[row]].path)
                if key not in keys:
                    keys.append(key)
        return keys

    def _current_item_key(self) -> str | None:
        """Clé path_key de la ligne courante, ou None si elle est invalide."""
        index = self.table.currentIndex()
        if not index.isValid():
            return None
        proxy = getattr(self.table, "_proxy", None)
        source_row = proxy.mapToSource(index).row() if proxy is not None else index.row()
        if 0 <= source_row < len(self._visible):
            return path_key(self._items[self._visible[source_row]].path)
        return None

    def _on_table_selection_changed(self, _rows: list[int]) -> None:
        """Mémorise la sélection par fichier ; les lignes masquées gardent leur marque."""
        if self._restoring_view:
            return
        self._selection_keys = self._selected_visible_keys()
        if not self._selection_keys:
            self._current_key = None
        else:
            current = self._current_item_key()
            if current is not None:
                self._current_key = current
        self._refresh_queue_actions()

    def _on_table_current_changed(self, _current: object, _previous: object) -> None:
        """Suit la ligne courante quand le clavier la déplace sans changer la sélection."""
        if self._restoring_view:
            return
        key = self._current_item_key()
        if key is not None:
            self._current_key = key

    def _restore_table_view(self) -> None:
        """Réapplique sélection et ligne courante après un set_rows, par identité de fichier."""
        proxy = getattr(self.table, "_proxy", None)
        if proxy is None:
            return
        model = self.table.data_model
        by_key = {path_key(self._items[i].path): row for row, i in enumerate(self._visible)}
        selection = self.table.selectionModel()
        if selection is None:
            return
        flags = (QItemSelectionModel.SelectionFlag.Select
                 | QItemSelectionModel.SelectionFlag.Rows)
        selection.clearSelection()
        for key in self._selection_keys:
            row = by_key.get(key)
            if row is None:
                continue
            proxy_index = proxy.mapFromSource(model.index(row, 0))
            if proxy_index.isValid():
                selection.select(proxy_index, flags)
        current_row = by_key.get(self._current_key) if self._current_key else None
        if current_row is None:
            current_row = next((by_key[key] for key in self._selection_keys if key in by_key), None)
        if current_row is not None:
            proxy_index = proxy.mapFromSource(model.index(current_row, 0))
            if proxy_index.isValid():
                selection.setCurrentIndex(proxy_index, QItemSelectionModel.SelectionFlag.NoUpdate)
        else:
            selection.clearCurrentIndex()

    def _apply_scroll(self, value: int) -> None:
        """Replace le défilement vertical sans dépasser la nouvelle hauteur."""
        with suppress(RuntimeError):                        # fenêtre détruite entre-temps
            bar = self.table.verticalScrollBar()
            bar.setValue(min(max(0, value), bar.maximum()))

    def _prune_tracking(self) -> None:
        """Oublie l'état, la progression et la sélection des fichiers retirés de la file."""
        keys = {path_key(item.path) for item in self._items}
        for mapping in (self._row_states, self._row_progress, self._sizes_out, self._mono_cache):
            for key in list(mapping):
                if key not in keys:
                    mapping.pop(key, None)
        self._mono_repair = {key for key in self._mono_repair if key in keys}
        self._selection_keys = [key for key in self._selection_keys if key in keys]
        if self._current_key not in keys:
            self._current_key = None

    def _render_queue(self) -> None:
        """Applique le filtre d'affichage et reconstruit les lignes sans perdre la vue."""
        all_keys = {path_key(item.path) for item in self._items}
        self._selection_keys = [key for key in self._selection_keys if key in all_keys]
        if self._current_key not in all_keys:
            self._current_key = None
        self._visible = [i for i, item in enumerate(self._items) if self._matches_filter(item)]
        self._visible_rows = {item_index: row for row, item_index in enumerate(self._visible)}
        profiles = self._profiles()
        rows = []
        for i in self._visible:
            item = self._items[i]
            key = path_key(item.path)
            state = self._row_states.get(key)
            if state is None:
                state = initial_state(item, profiles[item.kind], self._encoders, self._hardware_failed)
            rows.append(self._row_for(item, profiles, state))
        scroll = self.table.verticalScrollBar().value()
        self._restoring_view = True
        try:
            self.table.data_model.set_rows(rows)
            self._restore_table_view()
        finally:
            self._restoring_view = False
        self._apply_scroll(scroll)
        QTimer.singleShot(0, lambda value=scroll: self._apply_scroll(value))
        self._refresh_queue_actions()

    def _refresh_queue_actions(self) -> None:
        """« Retirer » suit la sélection ; « Vider » n'est actif que si la file contient quelque chose."""
        if getattr(self, "btn_remove", None) is None:
            return
        busy = self.is_busy()
        set_action_available(self.btn_remove, bool(self.table.selected_rows()) and not busy)
        set_action_available(self.btn_clear, bool(self._items) and not busy)
        self._sync_focus_controls()
        self._refresh_run_state()
        self._sync_output_prompt()

    def _refresh_run_state(self) -> None:
        """« Démarrer la conversion » reste actif dès que la file et FFmpeg sont prêts."""
        self.set_run_enabled(bool(self._items) and self._bins_ok)

    def _shows_action_bar_cancel(self) -> bool:
        """Pendant l'analyse du son, Annuler vit près de la barre de progression."""
        return getattr(self, "_analysis_mode", None) != "mono"

    def _update_buttons(self) -> None:
        super()._update_buttons()
        self._sync_context_cancel_controls()

    def _sync_context_cancel_controls(self) -> None:
        """Pendant l'analyse du son, le bouton contextuel remplace Annuler dans la barre."""
        if not hasattr(self, "cancel_button"):
            return
        busy = self.is_busy()
        mode = getattr(self, "_analysis_mode", None) if busy else None
        mono_button = getattr(self, "_mono_cancel_button", None)
        if mono_button is not None:
            show_mono = mode == "mono" and not self.progress_bar.isHidden()
            if show_mono:
                mono_button.setEnabled(not self._cancel_requested)
                if mono_button.isHidden():
                    mono_button.reveal()
            elif not mono_button.isHidden():
                mono_button.hide()

    def _on_worker_progress(self, done: int, total: int, _label: str = "") -> None:
        super()._on_worker_progress(done, total, _label)
        self._sync_context_cancel_controls()

    def _view_row(self, item_index: int) -> int | None:
        """Ligne affichée pour un fichier de la file, ou None s'il est masqué par le filtre."""
        return self._visible_rows.get(item_index)

    def _on_filter_changed(self, _index: int) -> None:
        self.prefs.set("filter_index", self.cmb_filter.currentIndex())
        self._update_large_filter()
        self._render_queue()

    def _update_large_filter(self) -> None:
        active = self.cmb_filter.currentIndex() == FILTER_LARGE
        self.btn_large.setVisible(active)
        self.btn_large.setEnabled(active and not self.is_busy())

    def _refresh_large_button(self) -> None:
        size = _threshold_label(self._large_mb)
        self.btn_large.setText(self.tr("≥ {size}").format(size=size))
        self.btn_large.setToolTip(self.tr(
            "Afficher les fichiers d'au moins {size}. Cliquez pour choisir un autre seuil.").format(size=size))
        for mb, action in self._large_actions:
            action.setChecked(mb == self._large_mb)

    def _set_large_threshold(self, value: int) -> None:
        self._large_mb = max(1, min(1_000_000, int(value)))
        self.prefs.set("large_mb", self._large_mb)
        self._refresh_large_button()
        if self.cmb_filter.currentIndex() == FILTER_LARGE:
            self._render_queue()

    def _choose_large_threshold(self) -> None:
        value, ok = QInputDialog.getInt(
            self, self.tr("Taille minimale"), self.tr("Afficher les fichiers d'au moins (en Mo) :"),
            self._large_mb, 1, 1_000_000, 1)
        if ok:
            self._set_large_threshold(value)

    def _row_for(self, item: SourceItem, profiles: dict[str, Profile], state: str) -> dict:
        shown = item.path.name if item.root is None else f"{item.root.name}/{item.rel.as_posix()}"
        key = path_key(item.path)
        size_out = self._sizes_out.get(key)
        progress = self._row_progress.get(key)
        profile_text = _format_text(profiles[item.kind])
        selected = profiles[item.kind]
        if key in self._mono_repair and engine.mono_repair_allowed(selected):
            mono_marker = self.tr("Mono")
            profile_text = f"{profile_text} · {mono_marker}"
        return {"file": shown, "kind": _translate_in("ConvertWindow", KIND_TEXT.get(item.kind, KIND_LABELS[item.kind])),
                "date": _format_file_date(item.mtime), "_sort_date": item.mtime,
                "size": format_size(item.size), "_sort_size": item.size,
                "size_out": format_size(size_out) if size_out else "", "_sort_size_out": size_out or 0,
                "profile": profile_text,
                "state": _translate_in("ConvertWindow", STATE_TEXT.get(state, state)),
                "progress": "" if progress is None else f"{progress} %", "_tag": state_tag(state)}

    def _refresh_states(self) -> None:
        if self.is_busy():
            return
        self._render_queue()

    def open_paths(self, paths: list[str]) -> None:
        paths = [str(p) for p in paths if p]
        if not paths:
            return
        if self.is_busy():
            self._pending.append(paths)
            self.log_panel.append_log("INFO", "Traitement en cours : l'ajout sera effectué ensuite.")
            return
        self._start_scan(paths)

    def _start_scan(self, paths: list[str]) -> None:
        self._analysis_mode = "scan"
        worker = ScanWorker(paths, self.chk_recursive.isChecked(),
                            include_others=self.chk_copy_others.isChecked())
        self.run_worker(worker, on_completed=self._on_scanned,
                        on_failed=lambda _m: self._after_worker(), on_cancelled=self._after_worker,
                        import_progress=self.drop.import_progress)

    # ── Son sur un seul côté : passage en mono ────────────────────────────
    def _mono_enabled(self) -> bool:
        """Vrai si le passage automatique en mono est activé dans la carte Sortie."""
        return bool(self.chk_mono.isChecked())

    @staticmethod
    def _mono_signature(path: Path) -> tuple[int, int, int, int] | None:
        """Empreinte légère d'un fichier (taille, dates et inode), ou None s'il est illisible."""
        try:
            st = path.stat()
        except OSError:
            return None
        return (st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino)

    def _mono_cache_lookup(self, item: SourceItem) -> tuple[bool, ChannelAnalysis | None]:
        entry = self._mono_cache.get(path_key(item.path))
        if entry is None:
            return False, None
        signature, analysis = entry
        if signature is None or self._mono_signature(item.path) != signature:
            return False, None
        return True, analysis

    def _apply_mono_from_cache(self) -> None:
        """Marque les vidéos et audios dont l'analyse en cache signale un son sur un seul côté."""
        mapping: set[str] = set()
        if self._mono_enabled():
            for item in self._items:
                if item.kind not in engine.MONO_KINDS:
                    continue
                cached, analysis = self._mono_cache_lookup(item)
                if cached and analysis is not None and analysis.has_issue:
                    mapping.add(path_key(item.path))
        self._mono_repair = mapping

    def _mono_weights_for(self) -> dict[str, tuple[float, float]]:
        """Poids de downmix des fichiers marqués, relus depuis le cache d'analyse (source unique)."""
        weights: dict[str, tuple[float, float]] = {}
        for item in self._items:
            key = path_key(item.path)
            if key not in self._mono_repair:
                continue
            cached, analysis = self._mono_cache_lookup(item)
            if cached and analysis is not None and analysis.has_issue:
                weights[key] = analysis.downmix_weights
        return weights

    def _on_mono_toggled(self, checked: bool) -> None:
        """Active ou coupe le passage en mono depuis la carte Sortie."""
        if self.is_busy():
            self.chk_mono.blockSignals(True)
            try:
                self.chk_mono.setChecked(not checked)
            finally:
                self.chk_mono.blockSignals(False)
            return
        self.prefs.set("mono_repair", bool(checked))
        self._mono_scan_pending = False
        if not checked:
            had_repair = bool(self._mono_repair)
            self._mono_repair = set()
            self._render_queue()
            if had_repair:
                self.log_panel.append_log(
                    "INFO", "Passage en mono désactivé : les fichiers gardent leur son d'origine.")
            return
        self._start_mono_scan()

    def _start_mono_scan(self) -> None:
        """Analyse le son des vidéos et audios de la file (cache d'abord, puis FFmpeg en fond)."""
        if self.is_busy() or not self._mono_enabled():
            return
        if not self._bins_ok:
            self._mono_scan_pending = False
            if not self._locate_binaries(log=True):
                self._mono_scan_pending = True
                return
        if self._ffmpeg is None or self._ffprobe is None:
            self._mono_scan_pending = True
            return
        self._mono_scan_pending = False
        targets = [item for item in self._items if item.kind in engine.MONO_KINDS]
        if not targets:
            self.log_panel.append_log("INFO", "Aucune vidéo ni audio dans la file : ajoutez des vidéos ou des audios à analyser.")
            return
        pending: list[SourceItem] = []
        for item in targets:
            cached, _analysis = self._mono_cache_lookup(item)
            if not cached:
                pending.append(item)
        if not pending:
            self._apply_mono_from_cache()
            self._log_mono_summary(0, had_analysis=True)
            self._render_queue()
            return
        self.log_panel.append_log("INFO", f"Analyse du son de {len(pending)} fichier(s)…")
        snapshot = {path_key(item.path): self._mono_signature(item.path) for item in pending}
        self._analysis_mode = "mono"
        worker = ChannelScanWorker(pending, self._ffmpeg, self._ffprobe)
        self.run_worker(worker,
                        on_completed=lambda result: self._on_mono_scanned(result, snapshot),
                        on_failed=self._on_mono_scan_ended,
                        on_cancelled=self._on_mono_scan_ended,
                        lock_widgets=self._lockables)

    def _on_mono_scanned(self, result: object,
                         snapshot: dict[str, tuple[int, int, int, int] | None]) -> None:
        if isinstance(result, ChannelScanResult):
            for key in result.analyzed:
                signature = snapshot.get(key)
                if signature is not None:
                    self._mono_cache[key] = (signature, result.flagged.get(key))
            for key in result.skipped_keys:
                signature = snapshot.get(key)
                if signature is not None:
                    self._mono_cache[key] = (signature, None)
            # Un échec d'analyse (délai, erreur FFmpeg) n'est pas mis en cache : il sera retenté.
            self._apply_mono_from_cache()
            self._log_mono_summary(result.checked, had_analysis=True, failed=result.failed)
        self._render_queue()
        self._after_worker()

    def _on_mono_scan_ended(self, _value: object = None) -> None:
        self._render_queue()
        self._after_worker()

    def _log_mono_summary(self, checked: int, *, had_analysis: bool, failed: int = 0) -> None:
        if not self._mono_enabled():
            return
        if self._mono_repair:
            self.log_panel.append_log(
                "INFO", f"{len(self._mono_repair)} fichier(s) avec un son uniquement d'un côté à passer en mono.")
        elif not failed and (checked or had_analysis):
            self.log_panel.append_log(
                "INFO", "Aucun fichier avec un son uniquement d'un côté n'a été trouvé.")
        if failed:
            self.log_panel.append_log(
                "WARN", f"{failed} fichier(s) : analyse du son impossible ; ils seront réessayés.")

    def _refresh_mono_repair(self) -> None:
        """Retire les vidéos dont le fichier a changé depuis l'analyse (taille, dates ou inode)."""
        if not self._mono_enabled():
            self._mono_repair = set()
            return
        if not self._mono_repair:
            return
        before = set(self._mono_repair)
        self._apply_mono_from_cache()
        if self._mono_repair != before:
            self._render_queue()

    def _resume_mono_scan(self) -> None:
        if self.is_busy() or not self._mono_enabled():
            return
        self._start_mono_scan()

    def _on_scanned(self, result: object) -> None:
        new: list[SourceItem] = []
        dup = 0
        for it in result if isinstance(result, list) else []:
            key = path_key(it.path)
            if key in self._keys:
                dup += 1
                continue
            self._keys.add(key)
            new.append(it)
        if new:
            self._items.extend(new)
            self._render_queue()
        self.log_panel.append_log("INFO", f"{len(new)} fichier(s) ajouté(s) à la file"
                                          + (f" ({dup} déjà présent(s))." if dup else "."))
        rescan_mono = self._mono_enabled() and any(it.kind in engine.MONO_KINDS for it in new)
        self._after_worker()
        if rescan_mono:
            QTimer.singleShot(0, self._resume_mono_scan)

    def _skip_json_base_tooltip(self) -> str:
        return self.tr("Les JSON dont la date et la position sont écrites dans le fichier converti "
                       "ne sont pas copiés dans le dossier de sortie. Rien n'est supprimé : "
                       "les JSON restent dans le dossier source. Les autres JSON sont copiés.")

    def _sync_skip_json_enabled(self, *_args: object) -> None:
        """La case « ne pas recopier les JSON » n'a de sens que si les JSON sont lus et réinjectables."""
        if self.is_busy():
            return
        strip = self.chk_strip_metadata.isChecked()
        if strip:
            self.chk_skip_json.setToolTip(self.tr(
                "Indisponible quand « Retirer les métadonnées » est coché : les JSON Takeout sont alors "
                "toujours recopiés."))
        elif not self.chk_takeout.isChecked():
            self.chk_skip_json.setToolTip(self.tr(
                "Indisponible quand « Réinjecter date et GPS des JSON Google Takeout » est décoché : "
                "aucun JSON n'est réinjecté."))
        elif not self.chk_copy_others.isChecked():
            self.chk_skip_json.setToolTip(self.tr(
                "Indisponible quand « Copier aussi les autres fichiers » est décoché : les JSON ne sont "
                "pas copiés dans la sortie."))
        else:
            self.chk_skip_json.setToolTip(self._skip_json_base_tooltip())
        enabled = self.chk_takeout.isChecked() and self.chk_copy_others.isChecked() and not strip
        if strip and self.chk_skip_json.isChecked():
            self.chk_skip_json.setChecked(False)      # conflit avec le retrait des métadonnées : ne s'applique pas
        # Pour les autres dépendances, l'état coché est conservé : il revient dès que le prérequis est réactivé.
        self.chk_skip_json.setEnabled(enabled)

    def _on_copy_others_toggled(self, checked: bool) -> None:
        """Décochée : retire de la file les fichiers « autres » ; cochée : les ajoute depuis les dossiers déjà ajoutés."""
        self.prefs.set("copy_others", bool(checked))
        if self.is_busy():
            return
        if checked:
            roots = sorted({str(i.root) for i in self._items if i.root is not None})
            if roots:
                self._start_scan(roots)
            return
        keep = [n for n, it in enumerate(self._items) if it.kind != OTHER_KIND]
        if len(keep) == len(self._items):
            return
        self._items = [self._items[n] for n in keep]
        self._keys = {path_key(i.path) for i in self._items}
        self._prune_tracking()
        self._render_queue()
        self._clear_output_if_empty()

    def _on_remove(self) -> None:
        if self.is_busy():
            return
        sel = set(self.table.selected_rows())
        if not sel:
            return
        drop = {self._visible[i] for i in sel if 0 <= i < len(self._visible)}
        self._items = [it for i, it in enumerate(self._items) if i not in drop]
        self._keys = {path_key(i.path) for i in self._items}
        self._prune_tracking()
        self._render_queue()
        self._clear_output_if_empty()
        if self._focus_mode and not self._items:
            self._set_focus_mode(False)

    def _on_clear(self) -> None:
        if self.is_busy() or not self._items:
            return
        if not self.confirm_clear_list():
            return
        self._hide_output_prompt()
        self._items.clear()
        self._keys.clear()
        self._visible.clear()
        self._visible_rows.clear()
        self._sizes_out.clear()
        self._row_states.clear()
        self._row_progress.clear()
        self._mono_repair.clear()
        self._mono_cache.clear()
        self._selection_keys.clear()
        self._current_key = None
        self.table.data_model.clear()
        self._refresh_queue_actions()
        self._clear_output_if_empty()
        if self._focus_mode:
            self._set_focus_mode(False)

    # ── Zone de choix du dossier de sortie ────────────────────────────────
    def _show_output_prompt(self) -> None:
        """Affiche la zone interactive qui propose de choisir une destination de sortie."""
        prompt = getattr(self, "output_prompt", None)
        if prompt is None:
            return
        has_default = bool(self._items) and not any(item.root is None for item in self._items)
        self.output_prompt_default.setVisible(has_default)
        prompt.setVisible(True)
        prompt.raise_()
        self.output_prompt_choose.setFocus(Qt.FocusReason.OtherFocusReason)

    def _hide_output_prompt(self, *, restore_focus: bool = False) -> None:
        prompt = getattr(self, "output_prompt", None)
        if prompt is None:
            return
        was_visible = not prompt.isHidden()
        prompt.hide()
        if restore_focus and was_visible and not self.is_busy():
            self.btn_out.setFocus(Qt.FocusReason.OtherFocusReason)

    def _dismiss_output_prompt(self, _checked: bool = False) -> None:
        self._hide_output_prompt(restore_focus=True)

    def _sync_output_prompt(self) -> None:
        """Met la zone à jour quand la file change pendant qu'elle est affichée."""
        prompt = getattr(self, "output_prompt", None)
        if prompt is None or prompt.isHidden():
            return
        if not self._items:
            self._hide_output_prompt()
            return
        self.output_prompt_default.setVisible(not any(item.root is None for item in self._items))

    def _choose_output_from_prompt(self, _checked: bool = False) -> None:
        """Choisit un dossier depuis la zone, puis arme le compte à rebours."""
        if self._choose_output_dir():
            self.run_button.start_countdown()

    def _use_default_output(self, _checked: bool = False) -> None:
        """Continue avec « <source>_Converted » à côté des dossiers ajoutés."""
        if self.is_busy() or not self._items or any(item.root is None for item in self._items):
            return
        self._hide_output_prompt()
        self._use_default_output_armed = True
        self.run_button.start_countdown()

    def _reset_default_output_flag(self) -> None:
        self._use_default_output_armed = False

    def _choose_output_dir(self) -> str:
        """Choisit le dossier de sortie ; renvoie le chemin choisi, ou vide si annulé."""
        if self.is_busy():
            return ""
        start = self._out_dir or str(self.prefs.get("output_dir", "") or "")
        chosen = choose_directory(self, self.tr("Choisir le dossier de sortie"), start)
        if chosen:
            self._set_output_dir(chosen)
            return str(chosen)
        return ""

    def _set_output_dir(self, path: str) -> None:
        self._out_dir = str(path or "").strip()
        self.prefs.set("output_dir", self._out_dir)
        if self._out_dir:
            self._hide_output_prompt()
        self._refresh_out_button()
        self._refresh_run_state()

    def _clear_output_if_empty(self) -> None:
        """File vidée : oublie la sortie choisie pour que le prochain ajout reparte vide."""
        if not self._items and self._out_dir:
            self._set_output_dir("")

    def _refresh_out_button(self, _theme: str = "") -> None:
        hint = self.tr("Laisser vide : « <source>_Converted » à côté de chaque dossier ajouté. "
                       "Obligatoire pour les fichiers ajoutés isolément.")
        current = self._out_dir or self.tr("dossier par défaut")
        tip = self.tr("{hint}\n\nDossier de sortie : {path}\n\n"
                      "Cliquez pour choisir un dossier ; clic droit pour revenir au dossier par défaut."
                      ).format(hint=hint, path=current)
        self.btn_out.setToolTip(plain_tooltip(tip))
        self.btn_out.setAccessibleName(self.tr("Dossier de sortie : {path}").format(path=current))
        self.btn_out.setIconSize(QSize(scaled(16), scaled(16)))
        self.btn_out.setIcon(icons.icon("folder", "text", scaled(16)))
        if self._out_dir:
            folder = Path(self._out_dir).name or self._out_dir
            shown = self.btn_out.fontMetrics().elidedText(
                folder, Qt.TextElideMode.ElideMiddle, scaled(180))
            self.btn_out.setText(self.tr("Sortie : {folder}").format(folder=shown))
        else:
            self.btn_out.setText(self.tr("Sortie…"))

    def _show_output_menu(self, pos: QPoint) -> None:
        menu = QMenu(self)
        if self._out_dir:
            shown = self.btn_out.fontMetrics().elidedText(
                self._out_dir, Qt.TextElideMode.ElideMiddle, scaled(320))
            current = menu.addAction(shown)
            current.setEnabled(False)
            current.setToolTip(plain_tooltip(self._out_dir))
            menu.addSeparator()
        choose = menu.addAction(self.tr("Choisir un dossier…"))
        choose.triggered.connect(lambda _checked=False: self._choose_output_dir())
        reset = menu.addAction(self.tr("Utiliser le dossier par défaut"))
        reset.setEnabled(bool(self._out_dir))
        reset.triggered.connect(lambda _checked=False: self._set_output_dir(""))
        menu.exec(self.btn_out.mapToGlobal(pos))

    # ── Import ──────────────────────────────────────────────────────────────
    def on_open(self) -> None:
        prefs = Preferences.instance()
        start = str(prefs.get("last_dir", "") or "")
        patterns = " ".join(f"*{e}" for e in sorted(ALL_EXTS))
        chosen = choose_files(self, self.tr("Importer des fichiers"), start,
                              media_filter(patterns))
        if chosen:
            prefs.set("last_dir", str(Path(chosen[0]).parent))
            self.open_paths(chosen)

    def on_open_folder(self) -> None:
        prefs = Preferences.instance()
        start = str(prefs.get("last_dir", "") or "")
        folder = choose_directory(self, self.tr("Importer un dossier"), start)
        if folder:
            prefs.set("last_dir", folder)
            self.open_paths([folder])

    # ── Conversion ──────────────────────────────────────────────────────────
    def _convert_options(self) -> ConvertOptions:
        """Options hors profil, construites depuis les réglages visibles."""
        self._refresh_mono_repair()
        tree = self.codec_tree
        strip = self.chk_strip_metadata.isChecked()
        return ConvertOptions(name_ext=self.chk_name_ext.isChecked(), takeout=self.chk_takeout.isChecked(),
                              skip_takeout_json=(self.chk_skip_json.isChecked() and self.chk_skip_json.isEnabled()
                                                 and not strip),
                              deinterlace=self.chk_deinterlace.isChecked(),
                              strip_metadata=strip,
                              low_priority=tree.chk_low_priority.isChecked(),
                              memory_guard=tree.chk_memory.isChecked(),
                              mono_repair=frozenset(self._mono_repair),
                              mono_downmix=self._mono_weights_for())

    def _on_preview(self) -> None:
        """Aperçu sans écriture : sorties prévues, taille des sources, espace libre."""
        if not self._items:
            self.log_panel.append_log("WARN", "La file est vide : ajoutez des fichiers ou des dossiers.")
            return
        self._refresh_mono_repair()
        profiles = self._profiles()
        txt = self._out_dir.strip()
        out_dir = Path(os.path.abspath(os.path.expanduser(txt))) if txt else None
        multi = len({str(i.root) for i in self._items if i.root is not None}) > 1
        bases = {engine._output_base(i, out_dir, multi) for i in self._items}
        bases.discard(None)
        manifests = {base: engine.load_manifest(base) for base in bases}
        jobs = engine.plan_jobs(self._items, profiles, out_dir, self._encoders,
                                check_disk=True, name_ext=self.chk_name_ext.isChecked(),
                                manifests=manifests, hardware_failed=self._hardware_failed,
                                deinterlace=self.chk_deinterlace.isChecked(),
                                strip_metadata=self.chk_strip_metadata.isChecked(),
                                mono_repair=set(self._mono_repair))
        todo = [j for j in jobs if j.state == STATE_PENDING and j.dest is not None]
        total = sum(j.item.size for j in todo)
        lines = [self.tr("{count} fichier(s) à convertir, {size} de sources.").format(
            count=len(todo), size=format_size(total))]
        ignored = len(jobs) - len(todo)
        if ignored:
            lines.append(self.tr("{count} fichier(s) ignoré(s) : déjà convertis, sans encodeur ou non "
                                 "pris en charge.").format(count=ignored))
        if out_dir is not None:
            probe = out_dir
            while not probe.exists() and probe.parent != probe:
                probe = probe.parent
            try:
                lines.append(self.tr("Espace libre : {size}.").format(
                    size=format_size(shutil.disk_usage(probe).free)))
            except OSError:
                lines.append(self.tr("Espace libre : inconnu."))
        lines.append("")
        for job in todo[:40]:
            lines.append(f"{job.item.path.name} → {job.dest.name}")
        if len(todo) > 40:
            lines.append(self.tr("… et {count} autre(s).").format(count=len(todo) - 40))
        plain_message(self, QMessageBox.Icon.Information, self.tr("Aperçu"), "\n".join(lines))

    def before_run(self) -> bool:
        """Vérifie le dossier de sortie avant d'armer le compte à rebours."""
        if self.is_busy():
            return False
        self._flush_pending_prefs()
        if not self._items:
            self._hide_output_prompt()
            self._use_default_output_armed = False
            self.log_panel.append_log("WARN", "La file est vide : ajoutez des fichiers ou des dossiers.")
            return False
        txt = self._out_dir.strip()
        if not txt:
            has_default = not any(item.root is None for item in self._items)
            if not (self._use_default_output_armed and has_default):
                self._use_default_output_armed = False
                self._show_output_prompt()
                return False
        else:
            self._use_default_output_armed = False
        self._hide_output_prompt()
        return True

    def on_run(self, *, use_default_output: bool = False) -> None:
        if self.is_busy():
            return
        if self._use_default_output_armed:
            use_default_output = True
        self._use_default_output_armed = False
        self._flush_pending_prefs()
        if not self._items:
            self._hide_output_prompt()
            self.log_panel.append_log("WARN", "La file est vide : ajoutez des fichiers ou des dossiers.")
            return
        if not self._locate_binaries(log=True) or self._ffmpeg is None or self._ffprobe is None:
            return
        # Une seule décision pour le contrôle et pour le worker : une liste de détection qui
        # appartient à un autre FFmpeg ne doit ni bloquer le départ ni filtrer les profils.
        # Le contrôle est fait avant d'arrêter la sonde : un simple rappel de dossier de sortie
        # ne doit pas l'interrompre.
        was_probing = self._probe_worker is not None
        encoders = self._encoders if not was_probing and self._encoders_for == self._ffmpeg else None
        hardware_failed = self._hardware_failed if encoders is not None else frozenset()
        profiles = self._profiles()
        present = {item.kind for item in self._items}
        blocked: list[tuple[Profile, str]] = []
        for kind in KINDS:
            if kind not in present:
                continue
            reason = profile_unavailable_reason(profiles[kind], encoders, hardware_failed)
            if reason:
                blocked.append((profiles[kind], reason))
        if blocked:
            self._probe_timer.stop()
            if was_probing:
                self._cancel_probe()
            details = "\n".join(f"• {_profile_label(profile.label)} — {self._reason_text(reason)}"
                               for profile, reason in blocked)
            # Contenu constant (libellés de profils et raisons internes, jamais de nom de fichier) :
            # le message standard reste utilisé, comme avant, sans risque d'interprétation HTML.
            QMessageBox.warning(
                self, self.tr("Codec indisponible"),
                self.tr("Impossible de démarrer : le codec choisi ne peut pas fonctionner ici.\n\n"
                        "{details}\n\nChoisissez un autre codec, ou vérifiez FFmpeg dans les Préférences.")
                .format(details=details))
            return
        txt = self._out_dir.strip()
        if not txt:
            has_default = not any(item.root is None for item in self._items)
            if not (use_default_output and has_default):
                self._show_output_prompt()
                return
        self._hide_output_prompt()
        self._probe_timer.stop()              # une sonde en attente ne doit pas partir pendant le lot
        if was_probing:
            self._cancel_probe()
        # Si une sonde était en cours, le worker sonde lui-même : aucune liste partielle ou périmée.
        # Un chemin relatif saisi à la main serait refusé par les fichiers d'arguments ExifTool :
        # on le fixe ici, une fois pour toutes, avant de lancer le worker.
        out_dir = Path(os.path.abspath(os.path.expanduser(txt))) if txt else None
        if out_dir is not None and out_dir.exists() and not out_dir.is_dir():
            self.log_panel.append_log("ERR", f"Le dossier de sortie est un fichier : {out_dir}")
            return
        inside = engine.output_inside_source(out_dir, self._items)
        if inside is not None:
            answer = plain_message(
                self, QMessageBox.Icon.Question, self.tr("Sortie dans le dossier source"),
                self.tr("Le dossier de sortie est placé dans le dossier source :\n{source}\n\n"
                        "Les fichiers produits seront ajoutés à la file lors d'un prochain scan et "
                        "pourront être reconvertis.\n\nContinuer quand même ?").format(source=inside),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                return
            self.log_panel.append_log(
                "WARN", f"Le dossier de sortie est dans le dossier source ({inside}) : les fichiers "
                        "produits seront ajoutés à la file lors d'un prochain scan.")
        shortfalls = engine.disk_shortfalls(self._items, out_dir, profiles=profiles)
        if shortfalls:
            details = "\n".join(
                self.tr("{base} : {needed} requis, {free} libres").format(
                    base=base, needed=format_size(needed), free=format_size(free))
                for base, needed, free in shortfalls)
            answer = plain_message(
                self, QMessageBox.Icon.Question, self.tr("Espace disque faible"),
                self.tr("L'espace libre du dossier de sortie semble insuffisant :\n\n{details}\n\n"
                        "La conversion peut échouer ou laisser des fichiers incomplets. Continuer ?")
                .format(details=details),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                return
        try:
            exiftool = binaries.require("exiftool")
        except BinaryNotFoundError:
            exiftool = None
        options = self._convert_options()
        # Nouveau passage : la sortie et l'état du passage précédent ne restent pas affichés.
        self._sizes_out.clear()
        self._row_states.clear()
        self._row_progress.clear()
        self._render_queue()
        worker = ConvertWorker(self._items, profiles, out_dir, self._ffmpeg, self._ffprobe, encoders,
                               parallel_by_kind=self.codec_tree.parallel_values(), options=options,
                               exiftool=exiftool,
                               hardware_failed=hardware_failed)
        worker.job_updated.connect(self._on_job_updated)
        worker.status.connect(self._on_stage)
        worker.steps_planned.connect(self._on_segments)
        self.stage_label.setText(self.tr("Préparation de la conversion…"))
        self.stage_label.show()
        self._conversion_active = True
        # Le bouton Pause doit occuper sa place avant la séparation de la capsule :
        # la superposition le révèle entre « Conversion en cours… » et « Annuler ».
        self.pause_button.setProperty("paused", False)
        self.pause_button.setText(self.tr("Pause"))
        self._refresh_pause_icon()
        self.pause_button.show()
        self.action_layout.activate()
        self.run_worker(worker, on_completed=lambda _r: self._after_worker(),
                        on_failed=lambda _m: self._after_worker(), on_cancelled=self._on_cancelled,
                        lock_widgets=self._lockables, determinate_start=True, history_action="Conversion")
        self._retract_settings_panel()

    def _on_job_updated(self, index: int, values: object) -> None:
        if not isinstance(values, dict) or not 0 <= index < len(self._items):
            return
        key = path_key(self._items[index].path)
        upd: dict = {}
        if "size_out" in values:
            try:
                size_out = max(0, int(values["size_out"]))
            except (TypeError, ValueError):
                size_out = 0
            if size_out:
                self._sizes_out[key] = size_out
            else:
                self._sizes_out.pop(key, None)
            upd["size_out"] = format_size(size_out) if size_out else ""
            upd["_sort_size_out"] = size_out
        if "state" in values:
            # L'état est retenu même si la ligne est masquée par le filtre : un changement
            # de filtre ou de réglage ne l'efface plus.
            self._row_states[key] = str(values["state"])
        if "progress" in values:
            progress = values["progress"]
            # Le tableau garde l'avancement du fichier ; la barre de la barre d'actions, elle, suit
            # la progression globale du lot (0 à 100 % une seule fois) et n'est plus pilotée ici.
            if progress is None:
                self._row_progress.pop(key, None)
            else:
                try:
                    self._row_progress[key] = max(0, min(100, int(progress)))
                except (TypeError, ValueError):
                    self._row_progress.pop(key, None)
        row = self._view_row(index)
        if row is None:
            return                                      # ligne masquée par le filtre : rien à peindre
        if "state" in values:
            state = self._row_states.get(key, str(values["state"]))
            upd["state"] = _translate_in("ConvertWindow", STATE_TEXT.get(state, state))
            upd["_tag"] = state_tag(state)
        if "progress" in values:
            progress = self._row_progress.get(key)
            upd["progress"] = "" if progress is None else f"{progress} %"
        if upd:
            self.table.data_model.update_row(row, **upd)

    def _on_stage(self, text: str) -> None:
        """Affiche l'étape en cours et le temps restant estimé (fournis par le worker)."""
        # À fort zoom, « 20 s » ne doit pas se couper entre le nombre et l'unité :
        # l'espace insécable garde la durée lisible quand le libellé passe à la ligne.
        for unit in (" s", " min", " h"):
            text = text.replace(unit, "\u00a0" + unit[1:])
        self.stage_label.setText(text)
        self.stage_label.setVisible(bool(text))

    def _on_segments(self, segments: list[tuple[str, str, int]]) -> None:
        """Découpe la barre selon le nombre de fichiers de chaque famille.

        Les largeurs suivent exactement les effectifs (3 images, 1 audio, 5 vidéos, 1 copie
        donnent 30 %, 10 %, 50 % et 10 %), et non la taille des fichiers.
        """
        if not segments:
            self.progress_bar.clear_segments()
            self.progress_bar.setToolTip("")
            self.progress_legend.clear_entries()
            self._segment_bounds = []
            return
        self.progress_bar.set_segments([(count, STEP_LEGEND[key][0]) for key, _label, count in segments])
        self.progress_legend.set_entries([(label, STEP_LEGEND[key][0], count) for key, label, count in segments])
        total = sum(count for _key, _label, count in segments) or 1
        running = 0.0
        self._segment_bounds = []
        for _key, _label, count in segments:
            running += count
            self._segment_bounds.append(running / total)
        lines = "\n".join(
            f"{label} ({_translate_in('ConvertWindow', STEP_LEGEND[key][1])}) : {count}"
            for key, label, count in segments)
        self.progress_bar.setToolTip(self.tr(
            "Légende des couleurs :\n{lines}\n\n"
            "Chaque segment est proportionnel au nombre de fichiers à traiter.").format(lines=lines))
        self.progress_legend.setToolTip(self.progress_bar.toolTip())
        self._sync_legend_active(self.progress_bar.value())

    def _sync_legend_active(self, value: int) -> None:
        """Suit la famille sous le front de la barre pour la mettre en avant dans la légende."""
        if not self._segment_bounds:
            return
        span = self.progress_bar.maximum() - self.progress_bar.minimum()
        if span <= 0:
            return
        ratio = (float(value) - self.progress_bar.minimum()) / span
        active = next((n for n, end in enumerate(self._segment_bounds) if ratio < end),
                      len(self._segment_bounds) - 1)
        self.progress_legend.set_active(active)


    def _normalize_running(self, replacement: str) -> None:
        """Aucun fichier ne doit rester « en cours » une fois le lot arrêté."""
        changed = False
        for key, state in list(self._row_states.items()):
            if state == STATE_RUNNING:
                self._row_states[key] = replacement
                self._row_progress.pop(key, None)
                changed = True
        if not changed:
            return
        rows = self.table.data_model.rows()
        running_text = _translate_in("ConvertWindow", STATE_TEXT.get(STATE_RUNNING, STATE_RUNNING))
        for row_index, item_index in enumerate(self._visible):
            if not 0 <= item_index < len(self._items) or row_index >= len(rows):
                continue
            key = path_key(self._items[item_index].path)
            if self._row_states.get(key) == replacement and rows[row_index].get("state") == running_text:
                self.table.data_model.update_row(
                    row_index, state=_translate_in("ConvertWindow", STATE_TEXT.get(replacement, replacement)),
                    _tag=state_tag(replacement), progress="")

    def _on_cancelled(self) -> None:
        self._normalize_running(STATE_CANCELLED)
        self._after_worker()

    # ── Vérification de la sortie (arrêt forcé, plantage) ───────────────────
    def _output_bases(self) -> list[Path]:
        """Dossiers de sortie de la file, calculés comme le fait le worker de conversion."""
        txt = self._out_dir.strip()
        out_dir = Path(os.path.abspath(os.path.expanduser(txt))) if txt else None
        multi = len({str(i.root) for i in self._items if i.root is not None}) > 1
        bases = {engine._output_base(i, out_dir, multi) for i in self._items}
        bases.discard(None)
        if not bases and out_dir is not None:
            bases.add(out_dir)
        return sorted(bases)

    def _on_verify(self) -> None:
        """Contrôle la sortie : temporaires interrompus, tailles anormales, médias illisibles."""
        if self.is_busy():
            return
        self._locate_binaries(log=False)
        bases = self._output_bases()
        if not bases:
            folder = choose_directory(self, self.tr("Dossier de sortie à vérifier"),
                                      str(self.prefs.get("output_dir", "") or ""))
            if not folder:
                return
            bases = [Path(folder)]
        if self._ffprobe is None:
            self.log_panel.append_log("WARN", self.tr(
                "FFprobe introuvable : les vidéos et les audios ne seront pas contrôlés ; les images le "
                "seront toujours quand Pillow sait les ouvrir."))
        self.log_panel.append_log("INFO", self.tr("Vérification de la sortie : {paths}").format(
            paths=" ; ".join(str(b) for b in bases)))
        worker = VerifyWorker(bases, self._ffprobe)
        self.run_worker(worker, on_completed=self._on_verified,
                        on_failed=lambda _m: self._after_worker(), on_cancelled=self._after_worker,
                        lock_widgets=self._lockables, history_action="Vérification")

    def _on_verified(self, result: object) -> None:
        if isinstance(result, VerifyResult):
            self._report_verification(result)
        self._after_worker()

    def _report_verification(self, result: VerifyResult) -> None:
        """Résume le contrôle, puis propose de supprimer les fichiers suspects (jamais les originaux)."""
        damaged = result.damaged
        paths = "\n".join(str(b) for b in result.bases)
        if result.status in ("missing", "locked"):
            message = (self.tr("Aucun dossier de sortie à vérifier.") if result.status == "missing"
                       else self.tr("Aucun dossier de sortie vérifiable (déjà en cours de traitement)."))
            plain_message(self, QMessageBox.Icon.Information, self.tr("Vérifier la sortie"), message)
            return
        media_unverified = getattr(result, "unverified_media", 0)
        if media_unverified and result.unverified == media_unverified:
            unverified = (self.tr("\n\n{count} média(s) non contrôlé(s) : FFprobe n'a pas pu les analyser.")
                          .format(count=result.unverified) if result.unverified else "")
        elif media_unverified:
            images_unverified = result.unverified - media_unverified
            unverified = (self.tr("\n\n{count} fichier(s) non contrôlé(s) : {images} image(s) non lisible(s) "
                                  "par Pillow et {media} média(s) non analysé(s) par FFprobe.")
                          .format(count=result.unverified, images=images_unverified, media=media_unverified))
        else:
            unverified = (self.tr("\n\n{count} image(s) non contrôlée(s) : format non lisible par Pillow.")
                          .format(count=result.unverified) if result.unverified else "")
        if not damaged:
            if result.checked == 0 and result.unverified:
                if media_unverified and result.unverified == media_unverified:
                    log = self.tr("Vérification : aucun fichier contrôlé ; {count} média(s) non contrôlé(s)."
                                  ).format(count=result.unverified)
                elif media_unverified:
                    log = self.tr("Vérification : aucun fichier contrôlé ; {count} fichier(s) non contrôlé(s) "
                                  "({images} image(s), {media} média(s)).").format(
                                      count=result.unverified, images=result.unverified - media_unverified,
                                      media=media_unverified)
                else:
                    log = self.tr("Vérification : aucun fichier contrôlé ; {count} image(s) non contrôlée(s)."
                                  ).format(count=result.unverified)
                self.log_panel.append_log("WARN", log)
                plain_message(
                    self, QMessageBox.Icon.Warning, self.tr("Vérifier la sortie"),
                    self.tr("Aucun fichier n'a pu être contrôlé.") + unverified
                    + self.tr("\n\nDossier(s) :\n{paths}").format(paths=paths))
                return
            if result.checked == 0 and result.unverified == 0:
                self.log_panel.append_log("INFO", self.tr(
                    "Vérification : aucun fichier à contrôler dans : {paths}").format(paths=paths))
                plain_message(
                    self, QMessageBox.Icon.Information, self.tr("Vérifier la sortie"),
                    self.tr("Aucun fichier à vérifier.\n\nDossier(s) :\n{paths}").format(paths=paths))
                return
            self.log_panel.append_log("OK", self.tr(
                "Vérification : {count} fichier(s) contrôlé(s), aucun fichier incomplet ou illisible."
            ).format(count=result.checked))
            plain_message(
                self, QMessageBox.Icon.Information, self.tr("Vérifier la sortie"),
                self.tr("Aucun fichier incomplet ou corrompu n'a été trouvé.\n\n"
                        "{count} fichier(s) contrôlé(s) dans :\n{paths}")
                .format(count=result.checked, paths=paths) + unverified)
            return
        self.log_panel.append_log("WARN", self.tr(
            "Vérification : {bad} fichier(s) suspect(s) sur {count} contrôlé(s) ; ne supprimez pas vos originaux."
        ).format(bad=len(damaged), count=result.checked))
        reasons = {"partiel": self.tr("conversion interrompue (fichier temporaire)"),
                   "taille": self.tr("taille inattendue : fichier tronqué ?"),
                   "illisible": self.tr("illisible ou corrompu")}
        for item in damaged[:20]:
            self.log_panel.append_log("WARN", f"{item.path} — {reasons.get(item.reason, item.reason)}"
                                              + (f" ({item.detail})" if item.detail else ""))
        if len(damaged) > 20:
            self.log_panel.append_log("WARN", self.tr("… et {count} autre(s) fichier(s) suspect(s).")
                                      .format(count=len(damaged) - 20))
        answer = plain_message(
            self, QMessageBox.Icon.Question, self.tr("Fichiers à vérifier"),
            self.tr("{bad} fichier(s) de la sortie peuvent être incomplets ou corrompus.\n\n"
                    "Les supprimer ? Ils seront recréés à la prochaine conversion ; aucun autre fichier "
                    "n'est touché et les originaux ne sont jamais concernés.").format(bad=len(damaged)) + unverified,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if answer == QMessageBox.StandardButton.Yes:
            self._delete_damaged(damaged)

    def _delete_damaged(self, damaged: list[engine.DamagedFile]) -> None:
        """Supprime les fichiers signalés par la vérification, une seule fois par chemin."""
        removed = failed = 0
        seen: set[str] = set()
        for item in damaged:
            key = path_key(item.path)
            if key in seen:
                continue
            seen.add(key)
            try:
                item.path.unlink(missing_ok=True)
                removed += 1
            except OSError as exc:
                failed += 1
                self.log_panel.append_log("WARN", self.tr("{path} : suppression impossible ({error}).")
                                          .format(path=item.path, error=exc))
        self.log_panel.append_log("OK" if not failed else "WARN", self.tr(
            "{count} fichier(s) supprimé(s) ; relancez la conversion pour les recréer.").format(count=removed))

    # ── Fin de traitement ───────────────────────────────────────────────────
    def closeEvent(self, event: QCloseEvent) -> None:
        """Écrit les réglages en attente, quitte le plein écran et arrête la sonde détachée."""
        self._closing = True
        if hasattr(self, "_pending_prefs"):
            self._flush_pending_prefs()
        if getattr(self, "_focus_mode", False):
            self._set_focus_mode(False)
        probe_timer = getattr(self, "_probe_timer", None)
        if probe_timer is not None:
            probe_timer.stop()
        self._cancel_probe()
        if self._probe_alive():
            self._close_waiting_probe = True
            event.ignore()
            return
        super().closeEvent(event)

    def hideEvent(self, event) -> None:  # noqa: N802 - API Qt
        """Change d'onglet ou fenêtre masquée : les réglages en attente partent sur le disque."""
        if hasattr(self, "_pending_prefs"):
            self._flush_pending_prefs()
        super().hideEvent(event)

    def event(self, event: QEvent) -> bool:  # noqa: N802 - API Qt
        """La fenêtre perd le focus (autre application) : on enregistre les réglages en attente."""
        if (event.type() in (QEvent.Type.WindowDeactivate, QEvent.Type.ApplicationDeactivate)
                and hasattr(self, "_pending_prefs")):
            self._flush_pending_prefs()
        return super().event(event)

    def _refresh_pause_icon(self, *_args: object) -> None:
        """Icône lisible sur l'aplat Pause : deux barres, ou lecture pendant la reprise."""
        if not hasattr(self, "pause_button"):
            return
        paused = bool(self.pause_button.property("paused"))
        self.pause_button.setIcon(icons.icon("play" if paused else "pause",
                                            ink_on(token("pause")), scaled(18)))

    def _toggle_pause(self) -> None:
        """Pause entre deux fichiers : ce qui encode déjà n'est pas interrompu."""
        worker = self._worker
        if worker is None:
            return
        if worker.is_paused():
            worker.resume()
            self.pause_button.setProperty("paused", False)
            self.pause_button.setText(self.tr("Pause"))
            self._refresh_pause_icon()
            self.log_panel.append_log("INFO", self.tr("Reprise de la conversion."))
        else:
            worker.pause()
            self.pause_button.setProperty("paused", True)
            self.pause_button.setText(self.tr("Reprendre"))
            self._refresh_pause_icon()
            self.log_panel.append_log("INFO", self.tr(
                "Pause demandée : les fichiers en cours se terminent, puis le lot attend."))

    def _after_worker(self) -> None:
        self._analysis_mode = None
        self._sync_context_cancel_controls()
        # Seule la fin de la conversion rend le panneau complet ; une sonde ou une
        # vérification ne doit pas toucher à la mise en page choisie pour la conversion.
        if self._conversion_active:
            # Filet de sécurité : un état « en cours » ne doit jamais survivre à la fin du lot.
            self._normalize_running(STATE_ERROR)
            self._conversion_active = False
            if not self._focus_mode:
                self._restore_settings_panel()
        self.pause_button.hide()
        self.pause_button.setProperty("paused", False)
        self.pause_button.setText(self.tr("Pause"))
        self._refresh_pause_icon()
        self.stage_label.clear()
        self.stage_label.hide()
        self.progress_bar.clear_segments()
        self.progress_bar.setToolTip("")
        self.progress_legend.clear_entries()
        self._segment_bounds = []
        self._sync_focus_controls()
        QTimer.singleShot(0, self._drain_pending)

    def _drain_pending(self) -> None:
        if self.is_busy():
            QTimer.singleShot(100, self._drain_pending)
            return
        self._apply_deferred_probe()
        self._refresh_run_state()
        self._sync_skip_json_enabled()               # le verrouillage a tout réactivé : on rétablit la dépendance
        if self._pending:
            paths = [p for lst in self._pending for p in lst]
            self._pending.clear()
            self._start_scan(paths)
