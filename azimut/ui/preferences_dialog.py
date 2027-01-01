"""Boîte de préférences : langue, thème, taille du texte, chemins personnalisés des binaires."""
from __future__ import annotations

import os
import sys
import threading
import time
from contextlib import nullcontext
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QElapsedTimer, QProcess, QTimer, Qt, Signal
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from azimut.core import binaries, i18n
from azimut.core.binaries import BinaryInfo
from azimut.core.logs import get_logger
from azimut.core.prefs import KITS, STYLES, Preferences
from azimut.ui.appearance_preview import AppearancePreview
from azimut.ui.controls import HoldConfirmButton, NoWheelComboBox, SegmentedControl, SwitchRow
from azimut.ui.glass import GlassDialog, GlassTabBar
from azimut.ui.theme import (ZOOM_STEPS, ThemeManager, busy_cursor, connect_weak, kit_display_name,
                             repolish, scaled, style_display_name)
from azimut.ui.widgets import Card, DialogHeader, PathField, StatusChip, plain_tooltip

log = get_logger(__name__)

# Crans partagés avec le calibrage du premier lancement (theme.ZOOM_STEPS).
ZOOM_CHOICES: tuple[float, ...] = ZOOM_STEPS
_DETECT_TIMEOUT_MS = 35_000        # 3 sondes de 10 s au pire, puis une marge de sécurité
_TYPED_PROBE_TIMEOUT = 15.0        # sonde d'un chemin saisi : 10 s côté binaire, plus la lecture


# Clés stables des origines de binaires ; les libellés sont traduits à l'affichage.
SOURCE_KEYS: tuple[str, ...] = ("bundled", "custom", "system", "missing")


def pending_suffix() -> str:
    """Mention ajoutée aux langues dont le catalogue n'existe pas encore."""
    return QCoreApplication.translate("PreferencesDialog", " — traduction à venir")


def source_labels() -> dict[str, str]:
    """Libellés traduits des origines de binaires (embarqué, personnalisé, système, introuvable)."""
    return {
        "bundled": QCoreApplication.translate("PreferencesDialog", "embarqué"),
        "custom": QCoreApplication.translate("PreferencesDialog", "personnalisé"),
        "system": QCoreApplication.translate("PreferencesDialog", "système"),
        "missing": QCoreApplication.translate("PreferencesDialog", "introuvable"),
    }


class _TypedProbe:
    """État d'un champ dont le chemin saisi n'est pas encore enregistré.

    ``result`` porte la sonde en cours (dict rempli par le fil), ou None une fois le
    résultat publié ou avant toute sonde. ``started`` borne l'attente d'une sonde.
    """

    __slots__ = ("value", "result", "started")

    def __init__(self, value: str, *, result: dict | None = None, started: float = 0.0) -> None:
        self.value = value
        self.result = result
        self.started = started


def describe_binary(info: BinaryInfo) -> tuple[str, str, str]:
    """(texte de pastille, niveau, infobulle) pour un binaire détecté, obsolète ou manquant."""
    if not info.available:
        return (QCoreApplication.translate("PreferencesDialog", "✖ introuvable"), "err",
                QCoreApplication.translate("PreferencesDialog", "{name} est introuvable : indiquez son chemin ou installez-le.").format(name=info.name))
    label = source_labels().get(info.source, info.source)
    if info.outdated:
        minimum = ".".join(str(x) for x in binaries.MIN_VERSIONS.get(info.name, ()))
        text = QCoreApplication.translate("PreferencesDialog", "⚠ {source} · {version}").format(source=label, version=info.version or "?")
        tip = QCoreApplication.translate(
            "PreferencesDialog",
            "Version {version} antérieure au minimum recommandé ({minimum}) ; mettez-le à jour. "
            "Chemin : {path}").format(version=info.version or "?", minimum=minimum, path=info.path)
        return text, "warn", tip
    text = QCoreApplication.translate("PreferencesDialog", "✔ {source}").format(source=label) + (f" · {info.version}" if info.version else "")
    return text, "ok", str(info.path)


class PreferencesPage(QWidget):
    """Langue, thème, taille du texte et chemins de ffmpeg / ffprobe / exiftool."""

    # Même largeur de lecture que la page Conseils : les cartes ne s'étirent pas sur
    # toute la largeur d'un grand écran quand leur contenu reste compact.
    CONTENT_MAX_WIDTH = 760

    APPEARANCE = 0
    ACCESSIBILITY = 1
    NOTIFICATIONS = 2
    UPDATES = 3
    LANGUAGE = 4
    TOOLS = 5

    saved = Signal()
    restartRequested = Signal()
    accepted = Signal()
    cancelled = Signal()

    def __init__(self, parent: QWidget | None = None, *, allow_restart: bool = False,
                 dialog_mode: bool = False) -> None:
        super().__init__(parent)
        self._dialog_mode = bool(dialog_mode)
        self._prefs = Preferences.instance()
        self._save_failed = False
        self._save_error = ""
        self._theme = ThemeManager.instance()
        self.restart_requested = False
        self._restart_allowed = bool(allow_restart)
        self._initial_language = (i18n.normalize_language(
            self._prefs.get("language", i18n.AUTO)) or i18n.AUTO)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 10, 16, 12)
        root.setSpacing(12)
        self.header = DialogHeader(
            self.tr("Préférences"),
            self.tr("Apparence, langue et outils externes."),
            "gears")
        root.addWidget(self.header)

        # Même barre à capsule glissante que « Journaux et historique » et « Conseils ».
        self.tab_switch = GlassTabBar(animate_icons=False)
        self.tab_switch.setObjectName("PreferencesTabs")
        self.tab_switch.setAccessibleName(self.tr("Sections des préférences"))
        self.tab_switch.setDrawBase(False)
        self.tab_switch.setExpanding(False)
        self.tab_switch.setUsesScrollButtons(True)
        self.tab_switch.setElideMode(Qt.TextElideMode.ElideNone)
        root.addWidget(self.tab_switch)

        self.content_stack = QStackedWidget()
        self.content_stack.setObjectName("PreferencesStack")
        self.content_stack.setFrameShape(QFrame.Shape.NoFrame)
        self.content_stack.setMaximumWidth(self.CONTENT_MAX_WIDTH)
        self.content_stack.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

        # ── Apparence ────────────────────────────────────────────────────────
        appearance_page, appearance_layout = self._section_page()
        card = Card(self.tr("Apparence"))
        appearance = QVBoxLayout()
        appearance.setSpacing(8)

        def add_choice(label_text: str, control: QWidget) -> None:
            """Ajoute un sélecteur : libellé au-dessus, boutons en dessous, même bord gauche."""
            label = QLabel(label_text)
            label.setBuddy(control)
            control.setAccessibleName(label_text)
            appearance.addWidget(label)
            appearance.addWidget(control)

        self.theme_combo = SegmentedControl()
        self.theme_combo.addItem(self.tr("Système"), "system")
        self.theme_combo.addItem(self.tr("Sombre"), "dark")
        self.theme_combo.addItem(self.tr("Clair"), "light")
        self.theme_combo.setCurrentIndex(max(0, self.theme_combo.findData(self._theme.appearance())))
        add_choice(self.tr("Thème"), self.theme_combo)

        self.kit_combo = SegmentedControl(fit_width=True)
        for kit in KITS:
            self.kit_combo.addItem(kit_display_name(kit), kit)
        self.kit_combo.setCurrentIndex(max(0, self.kit_combo.findData(self._theme.kit())))
        self.kit_combo.setToolTip(self.tr(
            "Kit de couleurs de l'interface. Le mode clair ou sombre reste réglé par « Thème »."))
        add_choice(self.tr("Kit de couleurs"), self.kit_combo)

        self.style_combo = SegmentedControl(fit_width=True)
        for style in STYLES:
            self.style_combo.addItem(style_display_name(style), style)
        self.style_combo.setCurrentIndex(max(0, self.style_combo.findData(self._theme.style())))
        self.style_combo.setToolTip(self.tr(
            "Style de l'interface : Basic garde les surfaces actuelles ; Neumorphism sculpte les "
            "contrôles dans des reliefs doux, à ombres claires et sombres."))
        add_choice(self.tr("Style"), self.style_combo)

        self.zoom_combo = SegmentedControl(fit_width=True)
        for z in ZOOM_CHOICES:
            self.zoom_combo.addItem(f"{round(z * 100)} %", z)
        current = self._theme.zoom()
        self.zoom_combo.setCurrentIndex(
            min(range(len(ZOOM_CHOICES)), key=lambda i: abs(ZOOM_CHOICES[i] - current)))
        add_choice(self.tr("Taille du texte"), self.zoom_combo)

        self.icon_combo = SegmentedControl(fit_width=True)
        self.icon_combo.addItem(self.tr("Papicons"), "papicons")
        self.icon_combo.addItem(self.tr("Solar"), "solar")
        self.icon_combo.addItem(self.tr("Vadivam"), "vadivam")
        self.icon_combo.addItem(self.tr("Lucide Animées"), "animated")
        self.icon_combo.setCurrentIndex(max(0, self.icon_combo.findData(self._theme.icon_theme())))
        self.icon_combo.setToolTip(self.tr(
            "Papicons : icônes pleines historiques. Lucide Animées : icônes au trait, animées au "
            "survol (sans animation si « Réduire les animations » est actif).")
            + " " + self.tr(
                "Solar : icônes pleines modernes (style Bold). Vadivam : icônes au trait."))
        add_choice(self.tr("Icônes"), self.icon_combo)

        self.selection_combo = SegmentedControl()
        self.selection_combo.addItem(self.tr("Barre"), "bar")
        self.selection_combo.addItem(self.tr("Encadré"), "outline")
        self.selection_combo.setCurrentIndex(
            max(0, self.selection_combo.findData(self._theme.selection_style())))
        self.selection_combo.setToolTip(self.tr(
            "Marque la ligne choisie dans les tableaux et les arbres : barre orange à gauche, "
            "ou fin encadrement orange."))
        add_choice(self.tr("Sélection de ligne"), self.selection_combo)

        card.body_layout.addLayout(appearance)
        # L'aperçu reste dans la carte Apparence : il montre les choix avant
        # « Enregistrer », sans les appliquer, et évite une carte séparée.
        preview_label = QLabel(self.tr("Aperçu en direct"))
        preview_label.setProperty("role", "muted")
        card.body_layout.addWidget(preview_label)
        self.appearance_preview = AppearancePreview()
        card.body_layout.addWidget(self.appearance_preview)
        appearance_layout.addWidget(card)
        appearance_layout.addStretch(1)
        self.content_stack.addWidget(appearance_page)
        self.tab_switch.addTab(self.tr("Apparence"))

        # Réglages d'accessibilité : ils pilotent le verre et les animations de toute l'app.
        accessibility_page, accessibility_layout = self._section_page()
        accessibility_card = Card(self.tr("Accessibilité"))
        accessibility = QVBoxLayout()
        accessibility.setSpacing(4)
        self.reduce_motion = SwitchRow(self.tr("Réduire les animations"), align_right=True)
        self.reduce_motion.setToolTip(self.tr(
            "Coupe les animations de capsule, d'en-tête et les icônes d'onglet animées."))
        self.reduce_transparency = SwitchRow(self.tr("Réduire la transparence"), align_right=True)
        self.reduce_transparency.setToolTip(self.tr(
            "Rend opaques les surfaces en verre : barres, cartes et dialogues restent nets."))
        self.high_contrast = SwitchRow(self.tr("Contraste élevé"), align_right=True)
        self.high_contrast.setToolTip(self.tr(
            "Renforce les liserés et l'anneau de focus pour les personnes à basse vision."))
        self._initial_flags: dict[str, bool] = {}
        for check, name in ((self.reduce_motion, "reduce_motion"),
                            (self.reduce_transparency, "reduce_transparency"),
                            (self.high_contrast, "high_contrast")):
            self._initial_flags[name] = bool(getattr(self._theme, name)())
            check.setChecked(self._initial_flags[name])
            accessibility.addWidget(check)
        accessibility_hint = QLabel(self.tr(
            "Tant qu'une option n'est pas modifiée ici, elle suit le réglage d'accessibilité "
            "du système lorsqu'il est disponible."))
        accessibility_hint.setWordWrap(True)
        accessibility_hint.setProperty("role", "muted")
        accessibility.addWidget(accessibility_hint)
        accessibility_card.body_layout.addLayout(accessibility)
        accessibility_layout.addWidget(accessibility_card)
        accessibility_layout.addStretch(1)
        self.content_stack.addWidget(accessibility_page)
        self.tab_switch.addTab(self.tr("Accessibilité"))

        # ── Notifications ────────────────────────────────────────────────────
        notifications_page, notifications_layout = self._section_page()
        notifications_card = Card(self.tr("Notifications"))
        self.notification_sound = SwitchRow(self.tr("Son des notifications"), align_right=True)
        self.notification_sound.setToolTip(self.tr(
            "Joue un son court lorsqu'un traitement se termine."))
        self._initial_sound = bool(self._prefs.get("notification_sound", True))
        self.notification_sound.setChecked(self._initial_sound)
        notifications_card.body_layout.addWidget(self.notification_sound)
        notifications_layout.addWidget(notifications_card)
        notifications_layout.addStretch(1)
        self.content_stack.addWidget(notifications_page)
        self.tab_switch.addTab(self.tr("Notifications"))

        # ── Mises à jour ─────────────────────────────────────────────────────
        updates_page, updates_layout = self._section_page()
        updates_card = Card(self.tr("Mises à jour"))
        self.updates_check = SwitchRow(self.tr("Rechercher les mises à jour automatiquement"),
                                       align_right=True)
        self.updates_check.setToolTip(self.tr(
            "Azimut vérifie au plus une fois par jour, sans envoyer de données personnelles."))
        self._initial_updates = bool(self._prefs.get("updates.check", True))
        self.updates_check.setChecked(self._initial_updates)
        updates_card.body_layout.addWidget(self.updates_check)
        updates_hint = QLabel(self.tr(
            "La vérification contacte GitHub et ne télécharge rien sans votre accord. "
            "Aucune donnée d'utilisation n'est envoyée."))
        updates_hint.setWordWrap(True)
        updates_hint.setProperty("role", "muted")
        updates_card.body_layout.addWidget(updates_hint)
        self.check_updates_button = QPushButton(self.tr("Vérifier maintenant"))
        self.check_updates_button.setProperty("kind", "secondary")
        self.check_updates_button.clicked.connect(self._check_updates_now)
        updates_card.body_layout.addWidget(self.check_updates_button, 0, Qt.AlignmentFlag.AlignLeft)
        self.pending_update_label = QLabel("")
        self.pending_update_label.setWordWrap(True)
        self.pending_update_label.setProperty("role", "muted")
        self.pending_update_label.hide()
        updates_card.body_layout.addWidget(self.pending_update_label, 0, Qt.AlignmentFlag.AlignLeft)
        self.cancel_pending_button = QPushButton(QCoreApplication.translate(
            "UpdateDialog", "Annuler l'installation à la fermeture"))
        self.cancel_pending_button.setProperty("kind", "secondary")
        self.cancel_pending_button.clicked.connect(self._cancel_pending_update)
        self.cancel_pending_button.hide()
        updates_card.body_layout.addWidget(
            self.cancel_pending_button, 0, Qt.AlignmentFlag.AlignLeft)
        self._refresh_pending_update()
        self.old_version_button = QPushButton(self.tr("Choisir une ancienne version…"))
        self.old_version_button.setProperty("kind", "secondary")
        self.old_version_button.clicked.connect(self._choose_old_version)
        updates_card.body_layout.addWidget(self.old_version_button, 0, Qt.AlignmentFlag.AlignLeft)
        self.appimage_install_button = QPushButton(
            self.tr("Installer l'AppImage et créer un raccourci…"))
        self.appimage_install_button.setProperty("kind", "secondary")
        self.appimage_install_button.setToolTip(self.tr(
            "Déplace l'AppImage et son lien fixe dans ~/Applications, puis crée ou met à "
            "jour le raccourci du Bureau."))
        self.appimage_install_button.clicked.connect(self._install_appimage)
        updates_card.body_layout.addWidget(
            self.appimage_install_button, 0, Qt.AlignmentFlag.AlignLeft)
        try:
            from azimut.launcher.appimage_setup import setup_needed_now
            self.appimage_install_button.setVisible(setup_needed_now())
        except Exception:
            self.appimage_install_button.hide()
        # Action destructive : bouton rouge (kind « danger ») et maintien complet pour
        # confirmer, comme les autres actions d'annulation. Un clic bref ne fait rien.
        self.uninstall_button = HoldConfirmButton(self.tr("Désinstaller Azimut…"))
        self.uninstall_button.setProperty("kind", "danger")
        self.uninstall_button.clicked.connect(self._uninstall_azimut)
        updates_card.body_layout.addWidget(self.uninstall_button, 0, Qt.AlignmentFlag.AlignLeft)
        uninstall_hint = QLabel(self.tr(
            "Retire Azimut de cet ordinateur (paquet, AppImage, archive, Windows, macOS ou "
            "Microsoft Store). Vos préférences, votre historique et vos fichiers ne sont pas "
            "supprimés."))
        uninstall_hint.setWordWrap(True)
        uninstall_hint.setProperty("role", "muted")
        updates_card.body_layout.addWidget(uninstall_hint)
        updates_layout.addWidget(updates_card)
        updates_layout.addStretch(1)
        self.content_stack.addWidget(updates_page)
        self.tab_switch.addTab(self.tr("Mises à jour"))

        # ── Langue ───────────────────────────────────────────────────────────
        language_page, language_layout = self._section_page()
        language_card = Card(self.tr("Langue"))
        language_row = QHBoxLayout()
        language_row.setSpacing(10)
        self.language_combo = NoWheelComboBox()
        self._fill_languages()
        self.language_combo.currentIndexChanged.connect(self._on_language_changed)
        language_row.addWidget(QLabel(self.tr("Langue de l'interface")))
        self.language_combo.setMaximumWidth(320)
        language_row.addWidget(self.language_combo, 0)
        language_row.addStretch(1)
        language_card.body_layout.addLayout(language_row)
        language_hint = QLabel(self.tr(
            "« Automatique » suit la langue du système. Les langues marquées « traduction à "
            "venir » n'ont pas encore de catalogue : l'anglais, puis le français, sont utilisés. "
            "Le changement prend effet au prochain démarrage d'Azimut."))
        language_hint.setWordWrap(True)
        language_hint.setProperty("role", "muted")
        language_card.body_layout.addWidget(language_hint)
        language_layout.addWidget(language_card)
        language_layout.addStretch(1)
        self.content_stack.addWidget(language_page)
        self.tab_switch.addTab(self.tr("Langue"))

        # ── Outils externes ──────────────────────────────────────────────────
        tools_page, tools_layout = self._section_page()
        tools = Card(self.tr("Outils externes"))
        hint = QLabel(self.tr(
            "Un exemplaire embarqué est utilisé en priorité ; sinon le chemin saisi, puis le PATH "
            "du système. Les changements sont enregistrés avec « Enregistrer »."))
        hint.setWordWrap(True)
        hint.setProperty("role", "muted")
        self.fields: dict[str, PathField] = {}
        self.chips: dict[str, StatusChip] = {}
        # Un clic relançait déjà la détection des trois binaires : un seul bouton suffit,
        # posé en tête de carte. Chaque ligne n'a donc plus son propre « Détecter ».
        self.detect_button = QPushButton(self.tr("Détecter"))
        self.detect_button.setProperty("kind", "secondary")
        self.detect_button.clicked.connect(lambda _checked=False: self._detect())
        hint_row = QHBoxLayout()
        hint_row.setSpacing(8)
        hint_row.addWidget(hint, 1)
        hint_row.addWidget(self.detect_button, 0, Qt.AlignmentFlag.AlignTop)
        tools.body_layout.addLayout(hint_row)
        for name in binaries.KNOWN_BINARIES:
            field = PathField(name, mode="file", filter=self.tr("Tous les fichiers (*)"))
            field.label_widget.setMinimumWidth(scaled(70))
            field.set_path(str(self._prefs.get(f"binaries.{name}", "") or ""))
            chip = StatusChip("…", "neutre")
            chip.setMinimumWidth(scaled(190))
            # Le chemin occupe sa propre ligne : à 150 %, l'état reste lisible au lieu
            # de comprimer le champ jusqu'à un fragment de texte.
            row = QVBoxLayout()
            row.setSpacing(4)
            row.addWidget(field)
            chip_row = QHBoxLayout()
            chip_row.setSpacing(8)
            chip_row.addWidget(chip)
            chip_row.addStretch(1)
            row.addLayout(chip_row)
            tools.body_layout.addLayout(row)
            self.fields[name], self.chips[name] = field, chip
        # Détection asynchrone : la localisation est publiée tout de suite, les versions arrivent
        # par le fil de ``binaries.refresh(background=True)``. Un chemin saisi est vérifié dans
        # son propre fil, jamais sur le fil de l'interface.
        self._detect_timer = QTimer(self)
        self._detect_timer.setInterval(160)
        self._detect_timer.timeout.connect(self._poll_detection)
        self._detect_started = QElapsedTimer()
        self._detecting = False
        self._typed: dict[str, _TypedProbe] = {}         # pastilles pilotées par le champ, pas par le cache
        for name, field in self.fields.items():
            field.pathChanged.connect(lambda text, n=name: self._on_path_changed(n, text))
            # Le texte tapé compte avant la validation du champ (Entrée ou perte de focus) :
            # sinon « Enregistrer » resterait inactif alors qu'un chemin vient d'être saisi.
            # Il neutralise aussi la pastille tant que le nouveau chemin n'est pas validé.
            field.edit.textChanged.connect(
                lambda text="", n=name: self._on_field_text_changed(n, text))
        tools_layout.addWidget(tools)
        tools_layout.addStretch(1)                 # les cartes gardent leur hauteur naturelle
        self.content_stack.addWidget(tools_page)
        self.tab_switch.addTab(self.tr("Outils externes"))

        # Contenu défilant : à 150 % la page dépasse la hauteur d'un écran de portable.
        self.scroll_content = QWidget()
        self.scroll_content.setObjectName("PreferencesScrollContent")
        self.scroll_content.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
        scroll_layout = QHBoxLayout(self.scroll_content)
        scroll_layout.setContentsMargins(0, 0, 0, 0)
        scroll_layout.setSpacing(0)
        scroll_layout.addWidget(self.content_stack, 1)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.scroll.setWidget(self.scroll_content)
        # Comme « Journaux et historique » : le fond de la fenêtre reste visible ;
        # seules les cartes portent la couleur de zone (surface).
        for target in (self, self.scroll, self.scroll.viewport(), self.scroll_content,
                       self.content_stack):
            target.setAutoFillBackground(False)
        root.addWidget(self.scroll, 1)
        self.tab_switch.currentChanged.connect(self._show_section)
        self._show_section(self.APPEARANCE)
        self._refresh_tab_widths()
        connect_weak(self._theme.changed, self, self._refresh_tab_widths)

        # Actions alignées à droite, validation en dernier (convention des boîtes de dialogue).
        buttons_widget = QWidget()
        buttons_widget.setMaximumWidth(self.CONTENT_MAX_WIDTH)
        buttons_widget.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
        buttons = QHBoxLayout(buttons_widget)
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(8)
        self.saved_note = QLabel(self.tr("Préférences enregistrées."))
        self.saved_note.setProperty("role", "muted")
        self.saved_note.hide()
        buttons.addWidget(self.saved_note)
        buttons.addStretch(1)
        cancel = QPushButton(self.tr("Annuler"))
        cancel.setProperty("kind", "secondary")
        cancel.clicked.connect(self._on_cancel_clicked)
        buttons.addWidget(cancel)
        self.save_button = QPushButton(self.tr("Enregistrer"))
        self.save_button.setProperty("kind", "primary")
        self.save_button.setDefault(True)
        self.save_button.clicked.connect(self._save_clicked)
        buttons.addWidget(self.save_button)
        root.addWidget(buttons_widget)

        self._initial_theme = str(self.theme_combo.currentData())
        self._initial_kit = str(self.kit_combo.currentData())
        self._initial_style = str(self.style_combo.currentData())
        self._initial_zoom = float(self.zoom_combo.currentData())
        self._initial_icon_theme = str(self.icon_combo.currentData())
        self._initial_selection_style = str(self.selection_combo.currentData())
        self._initial_paths = {name: field.path() for name, field in self.fields.items()}
        # Tout réglage modifié active « Enregistrer » ; revenir à l'état enregistré le désactive.
        self.theme_combo.currentIndexChanged.connect(lambda _index=0: self._update_save_button())
        self.kit_combo.currentIndexChanged.connect(lambda _index=0: self._update_save_button())
        self.style_combo.currentIndexChanged.connect(lambda _index=0: self._update_save_button())
        self.zoom_combo.currentIndexChanged.connect(lambda _index=0: self._update_save_button())
        self.icon_combo.currentIndexChanged.connect(lambda _index=0: self._update_save_button())
        self.selection_combo.currentIndexChanged.connect(lambda _index=0: self._update_save_button())
        for combo in (self.theme_combo, self.kit_combo, self.style_combo, self.zoom_combo,
                      self.icon_combo, self.selection_combo):
            combo.currentIndexChanged.connect(
                lambda _index=0: self._refresh_appearance_preview())
        self.high_contrast.toggled.connect(
            lambda _checked=False: self._refresh_appearance_preview())
        for check in (self.reduce_motion, self.reduce_transparency, self.high_contrast,
                      self.notification_sound, self.updates_check):
            check.toggled.connect(lambda _checked=False: self._update_save_button())
        self._saved_timer = QTimer(self)
        self._saved_timer.setSingleShot(True)
        self._saved_timer.timeout.connect(self.saved_note.hide)
        self._prefs.saveFailed.connect(self._on_pref_save_failed)

        self._refresh_chips(None)
        self._refresh_appearance_preview()
        self._update_save_button()
        if binaries.refresh_in_progress():          # sonde lancée au démarrage : suivre ses versions
            self._detect_timer.start()

    @staticmethod
    def _section_page() -> tuple[QWidget, QVBoxLayout]:
        """Page transparente d'une section, dont la carte garde sa hauteur naturelle."""
        page = QWidget()
        page.setObjectName("PreferencesSection")
        page.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
        page.setAutoFillBackground(False)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        return page, layout

    def _show_section(self, index: int) -> None:
        """Affiche la section choisie par les onglets et revient en haut de son contenu."""
        if not 0 <= index < self.content_stack.count():
            return
        if self.tab_switch.currentIndex() != index:
            self.tab_switch.setCurrentIndex(index)
        self.content_stack.setCurrentIndex(index)
        self.content_stack.setAccessibleName(self.tab_switch.tabText(index))
        if hasattr(self, "scroll"):
            self.scroll.verticalScrollBar().setValue(0)

    def _tabs_width(self) -> int:
        return sum(self.tab_switch.tabSizeHint(i).width()
                   for i in range(self.tab_switch.count()))

    def _set_tab_style(self, compact: bool, dense: bool) -> None:
        bar = self.tab_switch
        if bool(bar.property("compact")) == compact and bool(bar.property("dense")) == dense:
            return
        bar.setProperty("compact", compact)
        bar.setProperty("dense", dense)
        repolish(bar)
        bar.updateGeometry()

    def _refresh_tab_widths(self, *_args: object) -> None:
        """Re-mesure les onglets après un changement de thème, de police ou de zoom."""
        if not hasattr(self, "tab_switch"):
            return
        self._measuring_tabs = True
        try:
            self._set_tab_style(False, False)
            self._tabs_full_width = self._tabs_width()
            self._set_tab_style(True, False)
            self._tabs_compact_width = self._tabs_width()
            self._set_tab_style(False, True)
            self._tabs_dense_width = self._tabs_width()
            self._set_tab_style(False, False)
        finally:
            self._measuring_tabs = False
        self._center_column()

    def _tab_style_for_width(self, width: int) -> tuple[str, int]:
        """Palier d'onglets et marge adaptés à la largeur disponible."""
        available = max(0, width - 32)
        if self._tabs_full_width <= available:
            return "full", 16
        if self._tabs_compact_width <= available:
            return "compact", 16
        if self._tabs_dense_width <= max(0, width - 16):
            return "dense", 8
        return "dense", 8

    def _center_column(self, *_args: object) -> None:
        """Garde une colonne de lecture centrée, assez large pour les onglets."""
        layout = self.layout()
        if layout is None or not hasattr(self, "_tabs_full_width"):
            return
        mode, edge = self._tab_style_for_width(self.width())
        self._set_tab_style(mode in ("compact", "dense"), mode == "dense")
        if mode == "full":
            tabs_width = self._tabs_full_width
        elif mode == "compact":
            tabs_width = self._tabs_compact_width
        else:
            tabs_width = self._tabs_dense_width
            # Les métriques de police peuvent rendre les onglets resserrés un peu plus
            # larges que la marge habituelle : on réduit la marge extérieure plutôt
            # que de laisser déborder le dernier onglet.
            edge = min(edge, max(0, (self.width() - tabs_width) // 2))
        width = max(self.CONTENT_MAX_WIDTH, tabs_width)
        side = max(edge, (self.width() - width) // 2)
        margins = layout.contentsMargins()
        if margins.left() != side or margins.right() != side:
            layout.setContentsMargins(side, margins.top(), side, margins.bottom())

    def resizeEvent(self, event) -> None:  # noqa: N802 - API Qt
        super().resizeEvent(event)
        if not getattr(self, "_measuring_tabs", False):
            self._center_column()

    # ── Langue ───────────────────────────────────────────────────────────────
    def _fill_languages(self) -> None:
        """« Automatique » puis les langues du registre ; les catalogues absents sont signalés."""
        self.language_combo.addItem(self.tr("Automatique (système)"), i18n.AUTO)
        self.language_combo.setItemData(0, self.tr("Suit la langue de l'interface du système."),
                                        Qt.ItemDataRole.ToolTipRole)
        for entry in i18n.LANGUAGES:
            ready = i18n.is_available(entry.code)
            label = entry.native_name if ready else entry.native_name + pending_suffix()
            self.language_combo.addItem(label, entry.code)
            index = self.language_combo.count() - 1
            tip = entry.english_name if ready else (
                self.tr("{language} : catalogue à venir, repli sur l'anglais puis le français.")
                .format(language=entry.english_name))
            self.language_combo.setItemData(index, tip, Qt.ItemDataRole.ToolTipRole)
        position = self.language_combo.findData(self._initial_language)
        self.language_combo.setCurrentIndex(max(0, position))

    def _selected_language(self) -> str:
        return str(self.language_combo.currentData() or i18n.AUTO)

    def _language_changed(self) -> bool:
        """Vrai si la langue choisie diffère de celle enregistrée à l'ouverture."""
        return self._selected_language() != self._initial_language

    def _on_language_changed(self, _index: int = 0) -> None:
        self._update_save_button()

    def _appearance_changed(self) -> bool:
        """Vrai si un réglage d'apparence diffère du dernier état enregistré."""
        if (str(self.theme_combo.currentData()) != self._initial_theme
                or str(self.kit_combo.currentData()) != self._initial_kit
                or str(self.style_combo.currentData()) != self._initial_style
                or abs(float(self.zoom_combo.currentData()) - self._initial_zoom) > 1e-9
                or str(self.icon_combo.currentData()) != self._initial_icon_theme
                or str(self.selection_combo.currentData()) != self._initial_selection_style):
            return True
        return any(check.isChecked() != self._initial_flags[name]
                   for check, name in ((self.reduce_motion, "reduce_motion"),
                                       (self.reduce_transparency, "reduce_transparency"),
                                       (self.high_contrast, "high_contrast")))

    def _has_changes(self) -> bool:
        """Vrai si au moins un réglage diffère du dernier état enregistré."""
        if str(self.theme_combo.currentData()) != self._initial_theme:
            return True
        if str(self.kit_combo.currentData()) != self._initial_kit:
            return True
        if str(self.style_combo.currentData()) != self._initial_style:
            return True
        if abs(float(self.zoom_combo.currentData()) - self._initial_zoom) > 1e-9:
            return True
        if str(self.icon_combo.currentData()) != self._initial_icon_theme:
            return True
        if str(self.selection_combo.currentData()) != self._initial_selection_style:
            return True
        if self._language_changed():
            return True
        for check, name in ((self.reduce_motion, "reduce_motion"),
                            (self.reduce_transparency, "reduce_transparency"),
                            (self.high_contrast, "high_contrast")):
            if check.isChecked() != self._initial_flags[name]:
                return True
        if self.notification_sound.isChecked() != self._initial_sound:
            return True
        if self.updates_check.isChecked() != self._initial_updates:
            return True
        return any(field.path() != self._initial_paths.get(name, "")
                   for name, field in self.fields.items())

    def _update_save_button(self) -> None:
        """« Enregistrer et relancer » seulement quand la langue change."""
        restart = self._restart_allowed and self._language_changed()
        self.save_button.setText(
            self.tr("Enregistrer et relancer") if restart else self.tr("Enregistrer"))
        self.save_button.setEnabled(self._has_changes())
        self.save_button.setToolTip(
            self.tr("Enregistre les préférences et redémarre Azimut pour les appliquer.")
            if restart else "")

    # ── Détection ────────────────────────────────────────────────────────────
    def _info_for(self, name: str, infos: dict[str, BinaryInfo] | None) -> BinaryInfo:
        if infos and name in infos:
            return infos[name]
        try:
            return binaries.resolve(name)
        except Exception as exc:                       # détection défaillante : on l'affiche comme manquant
            log.warning("Détection de %s impossible : %s", name, exc)
            return BinaryInfo(name, None, "missing", "")

    def _refresh_chips(self, infos: dict[str, BinaryInfo] | None) -> None:
        from azimut.ui.theme import repolish  # import local : évite de charger le QSS plus tôt que nécessaire
        for name, chip in self.chips.items():
            if name in self._typed:
                continue                            # pastille du chemin saisi : gérée par sa vérification
            text, level, tip = describe_binary(self._info_for(name, infos))
            chip.set_state(text, level)
            chip.setToolTip(plain_tooltip(tip))
            repolish(chip)

    def _on_field_text_changed(self, name: str, text: str) -> None:
        """Texte non validé : la pastille ne décrit plus l'ancien chemin."""
        self._update_save_button()
        value = text.strip()
        if self._is_typed(name, text):
            entry = self._typed.get(name)
            if entry is None or entry.value != value:
                self._mark_unverified(name, value)
            return
        if name in self._typed:
            self._forget_typed(name)
            self._refresh_chips(None)

    def _on_path_changed(self, name: str, text: str) -> None:
        """Vérifie un chemin dès sa validation ; un champ vidé reprend l'état enregistré."""
        if self._is_typed(name, text):
            self._start_typed_probe(name)
        else:
            self._forget_typed(name)
            self._refresh_chips(None)
        self._update_save_button()

    def _is_typed(self, name: str, text: str) -> bool:
        """Vrai si le champ porte un chemin non enregistré, donc à vérifier."""
        value = (text or "").strip()
        saved = str(self._prefs.get(f"binaries.{name}", "") or "").strip()
        return bool(value) and value != saved

    def _mark_unverified(self, name: str, value: str) -> None:
        """Chemin en cours de saisie : la pastille attend la validation du champ."""
        self._typed[name] = _TypedProbe(value)
        chip = self.chips.get(name)
        if chip is not None:
            chip.set_state(self.tr("… non vérifié"), "neutre")
            chip.setToolTip("")

    def _forget_typed(self, name: str) -> None:
        """Abandonne la vérification d'un chemin : vidé, revenu à l'enregistré ou enregistré."""
        self._typed.pop(name, None)                # une sonde en cours ne pilote plus cette pastille

    def _has_pending_typed(self) -> bool:
        """Vrai si au moins une sonde de chemin saisi attend encore son résultat."""
        return any(entry.result is not None for entry in self._typed.values())

    def _start_typed_probe(self, name: str) -> None:
        """Vérifie le chemin saisi d'une ligne dans son propre fil, sans bloquer l'interface."""
        field = self.fields.get(name)
        if field is None:
            return
        value = field.path()
        target = binaries.custom_path(value)
        if target is None:
            self._typed[name] = _TypedProbe(value)
            self._set_typed_chip(name, "", usable=False)
            return
        chip = self.chips[name]
        chip.set_state(self.tr("… vérification"), "neutre")
        chip.setToolTip(plain_tooltip(self.tr("Exécution du binaire saisi pour lire sa version.")))
        result: dict = {}
        self._typed[name] = _TypedProbe(value, result=result, started=time.monotonic())
        threading.Thread(target=self._probe_typed, args=(name, target, result),
                         name="azimut-typed-probe", daemon=True).start()
        if not self._detect_timer.isActive():
            self._detect_timer.start()

    def _detect(self) -> None:
        """Relance la détection des trois binaires sans bloquer l'interface.

        La localisation (rapide) est publiée immédiatement ; les versions sont sondées dans le
        fil d'arrière-plan de ``binaries.refresh(background=True)`` et les pastilles se mettent
        à jour au fil de l'eau. Chaque chemin saisi non enregistré est vérifié dans son propre
        fil, avec les mêmes règles que le résolveur.
        """
        if self._detecting:
            return
        self._detect_started.restart()
        # Le bouton reste actif : le désactiver ferait passer le focus Qt au premier
        # champ suivant (ffmpeg), dont le contour de focus restait affiché.
        self._set_detecting(True)

        # Tous les chemins saisis sont revérifiés : un seul bouton ne doit pas en oublier.
        for name, field in self.fields.items():
            if self._is_typed(name, field.path()):
                self._start_typed_probe(name)
            else:
                self._forget_typed(name)

        try:
            infos = binaries.refresh(background=True)
        except Exception:
            log.exception("Détection des outils externes impossible")
            self._show_detection_failure()
            self._finish_detection()
            return
        self._refresh_chips(infos)
        if binaries.refresh_in_progress() or self._has_pending_typed():
            self._detect_timer.start()
        else:
            self._finish_detection()

    def _set_typed_chip(self, name: str, version: str = "", *, usable: bool = False) -> None:
        """Pastille du chemin saisi : vérifié (version lue) ou inutilisable."""
        chip = self.chips.get(name)
        if chip is None:
            return
        if usable:
            chip.set_state(self.tr("✔ saisi") + f" · {version}", "info")
            chip.setToolTip(plain_tooltip(self.tr("Chemin saisi, pas encore enregistré.")))
        else:
            chip.set_state(self.tr("✖ chemin saisi inutilisable"), "warn")
            chip.setToolTip(plain_tooltip(self.tr("Le fichier saisi n'a pas pu être exécuté.")))

    @staticmethod
    def _probe_typed(name: str, path: Path, result: dict) -> None:
        """Sonde de version du chemin saisi, hors du fil de l'interface."""
        try:
            result["version"] = binaries.probe_version(name, path)
        except Exception:                          # noqa: BLE001 - sonde best-effort
            log.exception("Sonde de version impossible pour %s", path)
            result["version"] = ""

    def _poll_detection(self) -> None:
        """Met les pastilles à jour tant que les sondes tournent, puis rend le bouton."""
        self._collect_typed_results()
        self._expire_typed_probes()
        self._refresh_chips(None)
        if not self._detecting:                    # sonde du démarrage : simple suivi des versions
            if not binaries.refresh_in_progress() and not self._has_pending_typed():
                self._detect_timer.stop()
            return
        timed_out = self._detect_started.elapsed() > _DETECT_TIMEOUT_MS
        if (not binaries.refresh_in_progress() and not self._has_pending_typed()) or timed_out:
            self._refresh_chips(None)
            self._finish_detection()

    def _collect_typed_results(self) -> None:
        """Publie les versions lues par les sondes de chemins saisis, une fois prêtes."""
        for name, entry in self._typed.items():
            if entry.result is None or "version" not in entry.result:
                continue
            version = str(entry.result.get("version") or "")
            self._set_typed_chip(name, version, usable=bool(version))
            entry.result = None
            entry.started = 0.0

    def _expire_typed_probes(self) -> None:
        """Borne l'attente : une pastille ne reste pas indéfiniment sur « vérification »."""
        now = time.monotonic()
        for name, entry in self._typed.items():
            if entry.result is None or now - entry.started < _TYPED_PROBE_TIMEOUT:
                continue
            entry.result = None
            entry.started = 0.0
            self._set_typed_chip(name, "", usable=False)

    def _set_detecting(self, active: bool) -> None:
        """Montre l'attente par le texte, sans désactiver le bouton (qui garde le focus)."""
        self._detecting = active
        if active:
            self.detect_button.setText(self.tr("Détection en cours…"))
        else:
            self.detect_button.setText(self.tr("Détecter"))

    def _finish_detection(self) -> None:
        self._set_detecting(False)
        if not self._has_pending_typed() and not binaries.refresh_in_progress():
            self._detect_timer.stop()

    def _show_detection_failure(self) -> None:
        """Échec de la détection : un état explicite plutôt que des pastilles figées sur « … »."""
        for chip in self.chips.values():
            chip.set_state(self.tr("✖ détection impossible"), "err")
            chip.setToolTip(plain_tooltip(self.tr("La détection a échoué (voir le journal).")))

    # ── Validation ───────────────────────────────────────────────────────────
    def _on_cancel_clicked(self) -> None:
        """Annule les modifications en cours (ou ferme l'enveloppe de dialogue)."""
        if self._dialog_mode:
            self.cancelled.emit()
            return
        self.reset()

    def reset(self) -> None:
        """Rétablit les valeurs présentes à l'ouverture (ou au dernier enregistrement)."""
        theme = self.theme_combo.findData(self._initial_theme)
        self.theme_combo.setCurrentIndex(max(0, theme))
        self.kit_combo.setCurrentIndex(max(0, self.kit_combo.findData(self._initial_kit)))
        self.style_combo.setCurrentIndex(max(0, self.style_combo.findData(self._initial_style)))
        self.zoom_combo.setCurrentIndex(
            min(range(self.zoom_combo.count()),
                key=lambda i: abs(float(self.zoom_combo.itemData(i)) - self._initial_zoom)))
        self.icon_combo.setCurrentIndex(max(0, self.icon_combo.findData(self._initial_icon_theme)))
        self.selection_combo.setCurrentIndex(
            max(0, self.selection_combo.findData(self._initial_selection_style)))
        language = self.language_combo.findData(self._initial_language)
        self.language_combo.setCurrentIndex(max(0, language))
        for check, name in ((self.reduce_motion, "reduce_motion"),
                            (self.reduce_transparency, "reduce_transparency"),
                            (self.high_contrast, "high_contrast")):
            check.setChecked(self._initial_flags[name])
        self.notification_sound.setChecked(self._initial_sound)
        self.updates_check.setChecked(self._initial_updates)
        for name, field in self.fields.items():
            field.set_path(self._initial_paths.get(name, ""))
        self.saved_note.hide()
        self._saved_timer.stop()
        self._refresh_appearance_preview()
        self._update_save_button()

    def refresh(self) -> None:
        """Relit l'état appliqué et les outils externes quand la page redevient visible."""
        self._sync_controls()
        self._refresh_pending_update()
        self._refresh_chips(None)
        self._update_save_button()
        if binaries.refresh_in_progress() and not self._detect_timer.isActive():
            self._detect_timer.start()

    def _sync_controls(self) -> None:
        """Recale les réglages sur l'état appliqué, sauf modification en cours (AZ-C11).

        La taille du texte et l'apparence changent aussi hors de cette page : menu
        Présentation, Ctrl+T, zoom propre à chaque écran. Sans ce recalage, la page
        affichait — puis réenregistrait — la valeur figée à sa construction : ouvrir les
        Préférences après un changement de taille ramenait l'application à l'ancienne
        valeur dès « Enregistrer », et le bouton restait actif sans rien à changer.
        """
        if self._has_changes():
            return                       # modifications non enregistrées : on les conserve
        self.theme_combo.setCurrentIndex(
            max(0, self.theme_combo.findData(self._theme.appearance())))
        self.kit_combo.setCurrentIndex(max(0, self.kit_combo.findData(self._theme.kit())))
        self.style_combo.setCurrentIndex(max(0, self.style_combo.findData(self._theme.style())))
        zoom = float(self._theme.zoom())
        self.zoom_combo.setCurrentIndex(
            min(range(self.zoom_combo.count()),
                key=lambda i: abs(float(self.zoom_combo.itemData(i)) - zoom)))
        self.icon_combo.setCurrentIndex(max(0, self.icon_combo.findData(self._theme.icon_theme())))
        self.selection_combo.setCurrentIndex(
            max(0, self.selection_combo.findData(self._theme.selection_style())))
        for check, current in ((self.reduce_motion, self._theme.reduce_motion),
                               (self.reduce_transparency, self._theme.reduce_transparency),
                               (self.high_contrast, self._theme.high_contrast)):
            check.setChecked(bool(current()))
        self.notification_sound.setChecked(bool(self._prefs.get("notification_sound", True)))
        self.updates_check.setChecked(bool(self._prefs.get("updates.check", True)))
        self._remember_current()
        self._refresh_appearance_preview()

    def _refresh_appearance_preview(self) -> None:
        """Montre les choix d'apparence, sans toucher à l'application."""
        if not hasattr(self, "appearance_preview"):
            return
        self.appearance_preview.set_state(
            str(self.theme_combo.currentData()),
            float(self.zoom_combo.currentData()),
            str(self.icon_combo.currentData()),
            str(self.selection_combo.currentData()),
            self.high_contrast.isChecked(),
            str(self.kit_combo.currentData()),
            str(self.style_combo.currentData()))

    def _remember_current(self) -> None:
        """Fige les valeurs enregistrées : une annulation ultérieure revient à cet état."""
        self._initial_theme = str(self.theme_combo.currentData())
        self._initial_kit = str(self.kit_combo.currentData())
        self._initial_style = str(self.style_combo.currentData())
        self._initial_zoom = float(self.zoom_combo.currentData())
        self._initial_icon_theme = str(self.icon_combo.currentData())
        self._initial_selection_style = str(self.selection_combo.currentData())
        self._initial_language = self._selected_language()
        for check, name in ((self.reduce_motion, "reduce_motion"),
                            (self.reduce_transparency, "reduce_transparency"),
                            (self.high_contrast, "high_contrast")):
            self._initial_flags[name] = check.isChecked()
        self._initial_sound = self.notification_sound.isChecked()
        self._initial_updates = self.updates_check.isChecked()
        self._initial_paths = {name: field.path() for name, field in self.fields.items()}
        # Les chemins sont désormais enregistrés : leurs pastilles reprennent l'état du cache,
        # et une sonde encore en cours ne doit plus les marquer « saisi ».
        self._typed.clear()
        self._refresh_chips(None)
        if binaries.refresh_in_progress() and not self._detect_timer.isActive():
            self._detect_timer.start()

    def _update_service(self):
        """Service de mise à jour partagé s'il existe, sinon service local de lecture."""
        node = self.parentWidget()
        seen: set[int] = set()
        while node is not None and id(node) not in seen:
            seen.add(id(node))
            controller = getattr(node, "_update_controller", None)
            service = getattr(controller, "service", None)
            if service is not None:
                return service
            node = node.parentWidget()
        controller = getattr(self, "_update_controller", None)
        service = getattr(controller, "service", None)
        if service is not None:
            return service
        try:
            from azimut.core.updates import UpdateService

            return UpdateService(self._prefs)
        except Exception:
            log.debug("Service de mise à jour indisponible pour le plan", exc_info=True)
            return None

    def _pending_install(self):
        """Mise à jour programmée à la fermeture encore applicable, ou None."""
        service = self._update_service()
        lookup = getattr(service, "pending_install", None)
        if callable(lookup):
            try:
                return lookup()
            except Exception:
                log.debug("Mise à jour programmée illisible", exc_info=True)
                return None
        from azimut.core.updates import read_pending_install

        return read_pending_install()

    def _refresh_pending_update(self, *_args: object) -> None:
        """Montre la mise à jour programmée à la fermeture et son annulation."""
        pending = self._pending_install()
        if pending is None:
            self.pending_update_label.hide()
            self.cancel_pending_button.hide()
            return
        self.pending_update_label.setText(QCoreApplication.translate(
            "UpdateDialog",
            "La version {version} sera installée à la fermeture d'Azimut."
        ).format(version=pending.version_text))
        self.pending_update_label.show()
        self.cancel_pending_button.show()

    def _cancel_pending_update(self) -> None:
        """Retire la mise à jour programmée à la fermeture d'Azimut."""
        service = self._update_service()
        cancel = getattr(service, "cancel_pending_install", None)
        if callable(cancel):
            try:
                cancel()
            except Exception:
                log.debug("Mise à jour programmée non annulée", exc_info=True)
        else:
            from azimut.core.updates import clear_pending_install

            clear_pending_install()
        self._refresh_pending_update()

    def _check_updates_now(self) -> None:
        """Vérifie les mises à jour depuis les préférences, sans bloquer l'interface."""
        from azimut.ui.updates_ui import ensure_update_controller

        # Les Préférences sont un dialogue éphémère : le contrôleur doit vivre sur
        # Atlas ou sur le module propriétaire, jamais sur cette page.
        controller = ensure_update_controller(self)
        self._update_controller = controller
        if getattr(self, "_pending_watch_controller", None) is not controller:
            for signal_name in ("checked", "failed"):
                signal = getattr(controller, signal_name, None)
                connect = getattr(signal, "connect", None)
                if callable(connect):
                    connect(self._refresh_pending_update)
            self._pending_watch_controller = controller
        controller.check(manual=True)

    def _choose_old_version(self) -> None:
        """Laisse choisir une version antérieure publiée et ouvre son installation."""
        from azimut.ui.updates_ui import (
            OlderVersionsDialog,
            UpdateDialog,
            ensure_update_controller,
        )

        controller = ensure_update_controller(self)
        self._update_controller = controller
        target = getattr(controller.service, "target", None)
        if target is not None and (getattr(target, "is_store", False)
                                   or getattr(target, "asset_key", None) is None):
            QMessageBox.information(
                self, self.tr("Mises à jour"),
                self.tr("Les anciennes versions ne sont pas proposées pour cette installation."))
            return
        busy_provider = getattr(controller, "_busy_provider", None)
        chooser = OlderVersionsDialog(self, controller.service)
        try:
            if chooser.exec() != QDialog.DialogCode.Accepted or chooser.selected_result is None:
                return
            result = chooser.selected_result
        finally:
            chooser.deleteLater()
        dialog = UpdateDialog(self, controller.service, result, busy_provider=busy_provider)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()
            self._refresh_pending_update()

    def _uninstall_error_text(self, exc: object) -> str:
        """Message affichable d'une erreur de désinstallation, traduit par code stable."""
        code = getattr(exc, "code", "")
        tool_message = self.tr(
            "Le gestionnaire de paquets requis ou l'autorisation administrateur est indisponible. "
            "Désinstallez Azimut avec votre gestionnaire de paquets.")
        failed_message = self.tr("Le gestionnaire de paquets n'a pas pu désinstaller Azimut.")
        messages = {
            "uninstall_unsupported": self.tr(
                "La désinstallation automatique n'est pas disponible pour cette installation. "
                "Supprimez Azimut avec l'outil prévu par votre système ou manuellement."),
            "uninstall_target_invalid": self.tr(
                "L'emplacement de l'installation n'a pas pu être vérifié. Supprimez Azimut manuellement."),
            "uninstall_read_only": self.tr(
                "Azimut se trouve dans un dossier non modifiable par votre compte. Supprimez-le avec "
                "les droits administrateur."),
            "uninstall_package_unknown": self.tr(
                "Le paquet système de cette installation n'a pas pu être identifié. Désinstallez Azimut "
                "avec votre gestionnaire de paquets."),
            "uninstall_package_tool_missing": tool_message,
            "uninstall_package_auth_unavailable": tool_message,
            "uninstall_package_auth_cancelled": self.tr(
                "L'autorisation administrateur a été refusée ou annulée."),
            "uninstall_package_timeout": self.tr(
                "La désinstallation a dépassé le délai imparti."),
            "uninstall_package_failed": failed_message,
            "uninstall_package_invalid": failed_message,
            "uninstall_store_managed": self.tr(
                "Azimut est installé depuis le Microsoft Store : désinstallez-le dans "
                "Paramètres → Applications."),
        }
        known = messages.get(code) if isinstance(code, str) else None
        if known:
            return known
        fallback = str(exc)
        return fallback or self.tr("La désinstallation a échoué.")

    def _uninstall_blocked_by_busy(self) -> bool:
        """Vrai si la fenêtre hôte signale un traitement en cours."""
        widget: QWidget | None = self
        seen: set[int] = set()
        while widget is not None and id(widget) not in seen:
            seen.add(id(widget))
            controller = getattr(widget, "_update_controller", None)
            provider = getattr(controller, "_busy_provider", None)
            if callable(provider) and provider():
                return True
            busy = getattr(widget, "is_busy", None)
            if callable(busy) and busy():
                return True
            tab_busy = getattr(widget, "_tab_busy", None)
            if isinstance(tab_busy, set) and tab_busy:
                return True
            widget = widget.parentWidget()
        return False

    def _install_appimage(self) -> None:
        """Range l'AppImage dans ~/Applications et crée ou met à jour le raccourci du Bureau."""
        from azimut.launcher.appimage_setup import install_current_appimage
        result = install_current_appimage(self)
        if result is not None and result.desktop_error is None:
            self.appimage_install_button.hide()

    def _uninstall_azimut(self) -> None:
        """Désinstalle l'installation courante (paquet, archive, Windows ou macOS)."""
        if self._uninstall_blocked_by_busy():
            QMessageBox.warning(
                self, self.tr("Désinstaller Azimut"),
                self.tr("Un traitement est en cours. Terminez-le avant de désinstaller Azimut."))
            return
        from azimut.core.updates.install import detect_install_target
        from azimut.core.updates.uninstall import (
            UninstallError,
            clear_update_downloads,
            prepare_uninstall,
            remove_system_package_plan,
        )

        try:
            with busy_cursor():
                plan = prepare_uninstall(detect_install_target())
        except UninstallError as exc:
            QMessageBox.information(
                self, self.tr("Désinstaller Azimut"), self._uninstall_error_text(exc))
            return
        if plan.method == "package":
            question = self.tr(
                "Désinstaller le paquet « {package} » avec le gestionnaire de paquets de votre "
                "système ? Une autorisation administrateur sera demandée. Vos préférences et vos "
                "fichiers ne seront pas supprimés.").format(package=plan.package_name or "azimut")
        elif plan.method == "appimage":
            question = self.tr(
                "Supprimer le fichier AppImage « {path} » ? "
                "Vos préférences et vos fichiers ne seront pas supprimés.").format(path=plan.path)
        elif plan.method == "inno":
            question = self.tr(
                "Lancer le désinstalleur Windows d'Azimut ? Azimut va se fermer. "
                "Vos préférences et vos fichiers ne seront pas supprimés.")
        elif plan.method == "dmg":
            question = self.tr(
                "Déplacer « {path} » dans la Corbeille ? "
                "Vos préférences et vos fichiers ne seront pas supprimés.").format(path=plan.path)
        else:
            question = self.tr(
                "Supprimer le dossier d'installation « {path} » ? "
                "Vos préférences et vos fichiers ne seront pas supprimés.").format(path=plan.path)
        answer = QMessageBox.question(
            self, self.tr("Désinstaller Azimut"), question,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            return
        if plan.method == "package":
            try:
                with busy_cursor():
                    remove_system_package_plan(plan)
            except UninstallError as exc:
                QMessageBox.warning(
                    self, self.tr("Désinstaller Azimut"),
                    self.tr("La désinstallation a échoué : {message}").format(
                        message=self._uninstall_error_text(exc)))
                return
            with busy_cursor():
                clear_update_downloads()
            QMessageBox.information(
                self, self.tr("Désinstaller Azimut"),
                self.tr("Azimut a été désinstallé. Vos préférences et vos fichiers sont conservés."))
            QApplication.quit()
            return
        if not self._start_uninstall_helper(plan):
            QMessageBox.warning(
                self, self.tr("Désinstaller Azimut"),
                self.tr("La suppression n'a pas pu être lancée. Supprimez Azimut manuellement : {path}")
                .format(path=plan.path))
            return
        with busy_cursor():
            clear_update_downloads()
        QApplication.quit()

    def _start_uninstall_helper(self, plan) -> bool:
        """Lance le processus détaché de désinstallation et retourne vrai s'il a démarré."""
        from azimut.core.updates.uninstall import (
            UninstallError,
            removal_command,
            windows_portable_removal_command,
        )
        try:
            if plan.method == "inno":
                argv = [sys.executable]
                if not getattr(sys, "frozen", False):
                    argv.append(str(Path(sys.argv[0]).resolve()))
                argv += ["--apply-uninstall-inno", str(os.getpid()),
                         str(plan.path), str(plan.executable)]
                program, args = argv[0], argv[1:]
            elif plan.method == "portable":
                program, args = windows_portable_removal_command(plan, pid=os.getpid())
            else:
                program, args = removal_command(plan, pid=os.getpid())
            detached = QProcess.startDetached(program, args)
            return detached[0] if isinstance(detached, tuple) else bool(detached)
        except (OSError, RuntimeError, UninstallError):
            return False

    def _on_pref_save_failed(self, reason: str) -> None:
        """Une écriture de préférence a échoué : ne jamais annoncer un faux succès."""
        self._save_failed = True
        self._save_error = reason

    def _show_save_failure(self) -> None:
        """Affiche l'échec dans la note du dialogue, sans fermer ni prétendre avoir enregistré."""
        self._saved_timer.stop()
        self.saved_note.setText(self.tr("Enregistrement impossible : {reason}").format(
            reason=self._save_error or self.tr("erreur d'écriture")))
        self.saved_note.show()

    def _save_clicked(self) -> None:
        """Enregistre les préférences ; relance seulement si la langue a changé."""
        restart = self._restart_allowed and self._language_changed()
        self._save_failed = False
        self._save_error = ""
        self._save()
        if self._save_failed:
            self._show_save_failure()
            return
        self._remember_current()
        self.restart_requested = restart
        self._update_save_button()
        if self._dialog_mode:
            self.accepted.emit()
            return
        if restart:
            self.restartRequested.emit()
        else:
            self.saved_note.setText(self.tr("Préférences enregistrées."))
            self.saved_note.show()
            self._saved_timer.start(3500)
        self.saved.emit()

    def _save(self) -> None:
        guard = busy_cursor() if self._appearance_changed() else nullcontext()
        with guard:
            self._theme.set_style(str(self.style_combo.currentData()))
            self._theme.set_kit(str(self.kit_combo.currentData()))
            self._theme.set_theme(str(self.theme_combo.currentData()))
            self._theme.set_zoom(float(self.zoom_combo.currentData()))
            self._theme.set_icon_theme(str(self.icon_combo.currentData()))
            self._theme.set_selection_style(str(self.selection_combo.currentData()))
            # On ne fige que ce que l'utilisateur a réellement changé : laisser une option
            # intacte continue de suivre le réglage du système au prochain démarrage.
            for check, name in ((self.reduce_motion, "reduce_motion"),
                                (self.reduce_transparency, "reduce_transparency"),
                                (self.high_contrast, "high_contrast")):
                if check.isChecked() != self._initial_flags[name]:
                    getattr(self._theme, f"set_{name}")(check.isChecked())
            if self.notification_sound.isChecked() != self._initial_sound:
                self._prefs.set("notification_sound", self.notification_sound.isChecked())
            if self.updates_check.isChecked() != self._initial_updates:
                self._prefs.set("updates.check", self.updates_check.isChecked())
            language = str(self.language_combo.currentData() or i18n.AUTO)
            if language != self._prefs.get("language", i18n.AUTO):
                self._prefs.set("language", language)
            changed = False
            for name, field in self.fields.items():
                key = f"binaries.{name}"
                new = field.path()
                if new != str(self._prefs.get(key, "") or ""):
                    self._prefs.set(key, new)
                    changed = True
            if changed:
                binaries.refresh(background=True)     # ne pas bloquer la fermeture sur les sondes de version


class PreferencesDialog(GlassDialog):
    """Enveloppe de dialogue historique autour de :class:`PreferencesPage`.

    Azimut affiche désormais les préférences dans un onglet ; cette enveloppe reste
    disponible pour les usages autonomes et les tests existants.
    """

    def __init__(self, parent: QWidget | None = None, *, allow_restart: bool = False) -> None:
        super().__init__(parent)
        self.setWindowTitle(self.tr("Préférences"))
        self.setModal(True)
        self.restart_requested = False
        self.page = PreferencesPage(self, allow_restart=allow_restart, dialog_mode=True)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(self.page, 1)

        self.page.accepted.connect(self._on_page_accepted)
        self.page.cancelled.connect(self.reject)
        # Attributs historiques utilisés par les tests et les appelants existants.
        for name in ("theme_combo", "kit_combo", "style_combo", "zoom_combo", "icon_combo",
                     "selection_combo", "appearance_preview", "language_combo", "save_button",
                     "fields", "chips", "detect_button", "reduce_motion",
                     "reduce_transparency", "high_contrast", "notification_sound",
                     "updates_check", "check_updates_button", "old_version_button",
                     "appimage_install_button", "uninstall_button"):
            setattr(self, name, getattr(self.page, name))
        self.fit_to_content(self.page.scroll, min_width=680)

    def _on_page_accepted(self) -> None:
        """La page a déjà enregistré : fermer sans relancer une seconde sauvegarde."""
        self.restart_requested = self.page.restart_requested
        QDialog.accept(self)

    def accept(self) -> None:
        """Validation directe (raccourci Entrée, appelant autonome)."""
        self.page._save_failed = False
        self.page._save_error = ""
        self.page._save()
        if self.page._save_failed:
            self.page._show_save_failure()
            return
        self.page._remember_current()
        QDialog.accept(self)

    def reject(self) -> None:
        QDialog.reject(self)
