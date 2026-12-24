"""Page « Conseils » : parcours Google Photos, précautions, guide des outils et réglages de qualité."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
import re

from PySide6.QtCore import QCoreApplication, QT_TRANSLATE_NOOP, Qt
from PySide6.QtWidgets import (
    QDialogButtonBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QSizePolicy,
    QStackedLayout,
    QVBoxLayout,
    QWidget,
)

from azimut.core.module_spec import ModuleSpec
from azimut.ui import icons
from azimut.ui.glass import GlassDialog, GlassTabBar
from azimut.ui.theme import ThemeManager, connect_weak, scaled
from azimut.ui.widgets import Card, DialogHeader, IconLabel

#: Ordre conseillé des modules pour traiter un export Google Photos.
#: Les étapes affichées suivent toujours cet ordre.
RECOMMENDED_ORDER: tuple[str, ...] = ("dedup", "takeout", "convert", "scope", "rename", "tags")
_WRAP_CHUNK = 24
# Description Takeout réutilisée depuis le contexte « Modules » : sa traduction existe
# déjà dans les 27 catalogues (contrairement à une nouvelle chaîne dans « TipsPage »).
_TAKEOUT_STEP_DESCRIPTION = "Réinjecter dates et positions GPS d'un export Google Photos dans vos fichiers"


def _wrappable(text: str) -> str:
    """Ajoute des points de coupure discrets dans les mots trop longs pour être repliés.

    QLabel ne coupe pas un mot insécable : un nom de module très long ferait déborder la
    page horizontalement. Les espaces de largeur nulle laissent le texte inchangé à l'œil.
    """
    if not isinstance(text, str) or not text:
        return ""

    def split_token(match: re.Match[str]) -> str:
        token = match.group(0)
        if len(token) <= _WRAP_CHUNK:
            return token
        return "\u200b".join(token[start:start + _WRAP_CHUNK]
                             for start in range(0, len(token), _WRAP_CHUNK))

    return re.sub(r"\S+", split_token, text)


def _safe_attr(obj: object, name: str, default: object = None) -> object:
    """Attribut d'un objet externe sans laisser une propriété défaillante casser la page."""
    try:
        return getattr(obj, name, default)
    except Exception:
        return default


def _has_readable_name(spec: object) -> bool:
    name = _safe_attr(spec, "name")
    return isinstance(name, str) and bool(name.strip())


def _specs_by_id(specs: Iterable[ModuleSpec] | Mapping[str, ModuleSpec] | None
                 ) -> dict[str, ModuleSpec]:
    """Indexe les modules par identifiant, en ignorant les entrées inutilisables.

    Une liste vide, un itérable qui échoue en cours de route ou des entrées sans
    identifiant ne doivent jamais empêcher l'affichage du parcours conseillé. Un
    doublon ne remplace une entrée lisible que s'il porte lui-même un nom lisible.
    """
    if specs is None:
        return {}
    if isinstance(specs, Mapping):
        specs = specs.values()
    try:
        iterator = iter(specs)
    except TypeError:
        return {}
    by_id: dict[str, ModuleSpec] = {}
    while True:
        try:
            spec = next(iterator)
        except StopIteration:
            break
        except Exception:
            break
        if spec is None:
            continue
        module_id = _safe_attr(spec, "id")
        if not isinstance(module_id, str) or not module_id:
            continue
        existing = by_id.get(module_id)
        if existing is None or _has_readable_name(spec) or not _has_readable_name(existing):
            by_id[module_id] = spec
    return by_id


class _TipsStackLayout(QStackedLayout):
    """Mise en page de la pile : sa hauteur suit la page affichée seulement.

    ``QStackedLayout`` additionne volontairement la hauteur de toutes les pages ;
    dans un ``QScrollArea``, le guide des outils, plus long, imposerait alors sa
    hauteur aux autres onglets et ferait défiler ceux-ci inutilement.
    """

    def sizeHint(self):  # noqa: N802 - API Qt
        current = self.currentWidget()
        return current.sizeHint() if current is not None else super().sizeHint()

    def minimumSize(self):  # noqa: N802 - API Qt
        current = self.currentWidget()
        return current.minimumSizeHint() if current is not None else super().minimumSize()

    def heightForWidth(self, width: int) -> int:  # noqa: N802 - API Qt
        current = self.currentWidget()
        if current is not None and current.hasHeightForWidth():
            return current.heightForWidth(width)
        return super().heightForWidth(width)

    def hasHeightForWidth(self) -> bool:  # noqa: N802 - API Qt
        current = self.currentWidget()
        return bool(current is not None and current.hasHeightForWidth())


class _TipsStack(QFrame):
    """Pile de pages des conseils, pilotée par :class:`_TipsStackLayout`."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._stack = _TipsStackLayout(self)

    def addWidget(self, widget: QWidget) -> int:  # noqa: N802 - API Qt
        return self._stack.addWidget(widget)

    def setCurrentIndex(self, index: int) -> None:  # noqa: N802 - API Qt
        self._stack.setCurrentIndex(index)

    def currentIndex(self) -> int:  # noqa: N802 - API Qt
        return self._stack.currentIndex()

    def currentWidget(self) -> QWidget | None:  # noqa: N802 - API Qt
        return self._stack.currentWidget()

    def count(self) -> int:
        return self._stack.count()

    def widget(self, index: int) -> QWidget | None:  # noqa: N802 - API Qt
        return self._stack.widget(index)

    def updateGeometry(self) -> None:  # noqa: N802 - API Qt
        super().updateGeometry()
        self._stack.invalidate()


class _TipsTabBar(GlassTabBar):
    """Barre de sections de Conseils, avec la capsule glissante des autres onglets."""

    def current_index(self) -> int:
        """Compatibilité avec l'ancienne barre segmentée."""
        return self.currentIndex()

    def set_current(self, index: int, *, animate: bool = True) -> None:
        """Compatibilité : la capsule suit automatiquement le changement d'onglet."""
        del animate
        if 0 <= index < self.count() and self.currentIndex() != index:
            self.setCurrentIndex(index)


class TipsPage(QWidget):
    """Conseils d'export Google Photos, précautions, guide des outils et réglages de qualité."""

    TAKEOUT = 0
    PRECAUTIONS = 1
    TOOLS = 2
    QUALITY = 3
    # Titres sources (contexte « TipsPage ») et pictogrammes des sections : une seule liste pour
    # les onglets et pour les appelants qui ouvrent Conseils sur une section précise.
    SECTIONS: tuple[tuple[str, str], ...] = (
        (QT_TRANSLATE_NOOP("TipsPage", "Google Photos Takeout"), "gallery"),
        (QT_TRANSLATE_NOOP("TipsPage", "Précautions"), "lock"),
        (QT_TRANSLATE_NOOP("TipsPage", "Les outils"), "grid"),
        (QT_TRANSLATE_NOOP("TipsPage", "Qualité et CRF"), "star"),
    )
    # Largeur de lecture : la carte ne s'étire plus sur toute la page quand les lignes
    # de texte restent courtes, sans pour autant rétrécir dans une fenêtre étroite.
    CONTENT_MAX_WIDTH = 760

    def __init__(self, specs: Iterable[ModuleSpec] | Mapping[str, ModuleSpec] | None = None,
                 parent: QWidget | None = None, *, dialog_mode: bool = False) -> None:
        super().__init__(parent)
        self._dialog_mode = bool(dialog_mode)
        by_id = _specs_by_id(specs)

        self.steps: list[tuple[str, str, str]] = []
        self.precautions: list[tuple[str, str]] = []
        self.tools: list[tuple[str, str, str]] = []
        self.quality: list[tuple[str, str, str]] = []
        self._tab_icon_names: list[str] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 10, 16, 12)
        root.setSpacing(12)
        self.header = self._build_header()
        root.addWidget(self.header)
        root.addWidget(self._build_tabs())

        self.content_stack = _TipsStack()
        self.content_stack.setFrameShape(QFrame.Shape.NoFrame)
        self.content_stack.setMaximumWidth(self.CONTENT_MAX_WIDTH)
        self.content_stack.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.content_stack.addWidget(self._build_takeout_page(by_id))
        self.content_stack.addWidget(self._build_precautions_page())
        self.content_stack.addWidget(self._build_tools_page(by_id))
        self.content_stack.addWidget(self._build_quality_page())
        self.scroll = QScrollArea()
        self.scroll.setObjectName("TipsScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setWidget(self.content_stack)
        # Comme « Préférences » : la page laisse voir le fond de la fenêtre ;
        # seules les cartes portent la couleur de zone (surface).
        for target in (self, self.scroll, self.scroll.viewport(), self.content_stack):
            target.setAutoFillBackground(False)
        root.addWidget(self.scroll, 1)

        self._show_tab(self.TAKEOUT, animate=False)
        self._center_column()
        # Les pictogrammes sont des images teintées à la génération : une bascule de thème
        # (ou de zoom) doit les redessiner, comme le fait la barre des onglets d'outils.
        theme = ThemeManager.instance()
        connect_weak(theme.changed, self, self._refresh_tab_icons)
        connect_weak(theme.accessibility_changed, self, self._refresh_tab_icons)

    def _center_column(self, *_args: object) -> None:
        """Garde la même colonne de lecture centrée que la page Préférences."""
        layout = self.layout()
        if layout is None:
            return
        width = max(self.CONTENT_MAX_WIDTH, self.tab_switch.sizeHint().width())
        side = max(16, (self.width() - width) // 2)
        margins = layout.contentsMargins()
        if margins.left() != side or margins.right() != side:
            layout.setContentsMargins(side, margins.top(), side, margins.bottom())

    def resizeEvent(self, event) -> None:  # noqa: N802 - API Qt
        super().resizeEvent(event)
        self._center_column()

    # ── En-tête et navigation ─────────────────────────────────────────────
    def _build_header(self) -> DialogHeader:
        """Titre de la page, avec une icône discrète dans le langage d'Azimut."""
        return DialogHeader(
            self.tr("Conseils"),
            self.tr("Préparez, traitez et vérifiez vos photos sans perdre l'original."),
            "info")

    def _build_tabs(self) -> _TipsTabBar:
        """Quatre sections avec les mêmes onglets à capsule que les autres pages."""
        self.tab_switch = _TipsTabBar(animate_icons=False)
        self.tab_switch.setObjectName("TipsTabs")
        self.tab_switch.setAccessibleName(self.tr("Sections des conseils"))
        self.tab_switch.setDrawBase(False)
        self.tab_switch.setExpanding(False)
        self.tab_switch.setUsesScrollButtons(True)
        self.tab_switch.setElideMode(Qt.TextElideMode.ElideNone)
        for source, icon_name in self.SECTIONS:
            self.tab_switch.addTab(
                icons.icon(icon_name, "muted", scaled(16)),
                QCoreApplication.translate("TipsPage", source))
            self._tab_icon_names.append(icon_name)
        self.tab_switch.currentChanged.connect(self._show_tab)
        return self.tab_switch

    def _show_tab(self, index: int, *, animate: bool = True) -> None:
        """Affiche une section et synchronise la capsule et les icônes."""
        if self.tab_switch.count() == 0:
            return
        index = max(0, min(index, self.tab_switch.count() - 1))
        if self.tab_switch.currentIndex() != index:
            self.tab_switch.setCurrentIndex(index)
        changed = self.content_stack.currentIndex() != index
        self.content_stack.setCurrentIndex(index)
        if changed:
            self.scroll.verticalScrollBar().setValue(0)
        self.content_stack.updateGeometry()
        del animate
        self._refresh_tab_icons()

    def show_section(self, index: int) -> None:
        """Affiche une section (TAKEOUT, PRECAUTIONS, TOOLS ou QUALITY), en haut de page."""
        self._show_tab(index)
        self.scroll.verticalScrollBar().setValue(0)

    @classmethod
    def section_title(cls, index: int) -> str:
        """Titre traduit d'une section de Conseils (pour les boutons qui y mènent)."""
        index = max(0, min(index, len(cls.SECTIONS) - 1))
        return QCoreApplication.translate("TipsPage", cls.SECTIONS[index][0])

    def _refresh_tab_icons(self, _name: str = "") -> None:
        """Retinte les pictogrammes des sections selon le thème courant et l'onglet actif."""
        if self.tab_switch.count() == 0:
            return
        index = self.tab_switch.currentIndex()
        for tab_index, icon_name in enumerate(self._tab_icon_names):
            active = tab_index == index
            self.tab_switch.setTabIcon(
                tab_index, icons.icon(icon_name, "text" if active else "muted", scaled(16)))

    # ── Pages ─────────────────────────────────────────────────────────────
    @staticmethod
    def _step_name(module_id: str, spec: ModuleSpec | None) -> str:
        """Nom du module, ou nom de repli lisible si le module manque ou est invalide."""
        name = _safe_attr(spec, "name") if spec is not None else None
        if isinstance(name, str):
            name = name.strip()
            if name:
                return name
        return module_id[:1].upper() + module_id[1:] or "?"

    @staticmethod
    def _step_icon(spec: ModuleSpec | None) -> str:
        """Nom d'icône exploitable, ou chaîne vide si l'icône est absente ou invalide."""
        icon = _safe_attr(spec, "icon", "") if spec is not None else ""
        return icon.strip() if isinstance(icon, str) else ""

    def _build_takeout_page(self, by_id: dict[str, ModuleSpec]) -> QWidget:
        """Le parcours conseillé, dans l'ordre de :data:`RECOMMENDED_ORDER`."""
        page, layout = self._page()
        card = self._card(self.tr("De Google Photos à vos dossiers"))
        card.body_layout.addWidget(self._intro_label(
            self.tr("L'ordre recommandé pour traiter un export Google Photos :")))

        descriptions: dict[str, str] = {
            "dedup": self.tr("Écartez d'abord les doublons : les étapes suivantes seront plus rapides et plus sûres."),
            "takeout": QCoreApplication.translate("Modules", _TAKEOUT_STEP_DESCRIPTION),
            "convert": self.tr("Convertissez ensuite au format et à la qualité souhaités, par lots."),
            "scope": self.tr("Comparez les effectifs des dossiers. "
                             "« Vérifier le contenu » compare les octets et peut reconnaître les images "
                             "réencodées ; les vidéos se comparent à la main."),
            "rename": self.tr("Inscrivez la date de prise de vue dans les noms pour classer les fichiers chronologiquement."),
            "tags": self.tr("Terminez par les métadonnées : lecture, complément ou suppression des EXIF, IPTC et XMP."),
        }
        self.steps.clear()
        for number, module_id in enumerate(RECOMMENDED_ORDER, start=1):
            spec = by_id.get(module_id)
            description = descriptions[module_id]
            name = self._step_name(module_id, spec)
            icon = self._step_icon(spec)
            self.steps.append((module_id, name, description))
            if number > 1:
                card.body_layout.addWidget(self._divider())
            card.body_layout.addLayout(self._step_row(number, name, description, icon))

        layout.addWidget(card)
        layout.addStretch(1)
        return page

    def _build_precautions_page(self) -> QWidget:
        """Les gestes simples qui protègent les fichiers pendant un traitement."""
        page, layout = self._page()
        card = self._card(self.tr("Précautions"))
        card.body_layout.addWidget(self._intro_label(self.tr(
            "Quelques réflexes suffisent pour éviter la plupart des mauvaises surprises "
            "lors d'un traitement en lot.")))

        precautions: tuple[tuple[str, str, str], ...] = (
            (self.tr("Toujours garder une copie"),
             self.tr("Travaillez sur une copie et conservez l'original intact jusqu'à la "
                     "vérification finale. En cas d'erreur, il reste toujours récupérable."),
             "archive"),
            (self.tr("Vérifier l'espace disque"),
             self.tr("Un export, ses conversions et ses sauvegardes peuvent occuper beaucoup "
                     "de place. Libérez de l'espace avant de lancer un gros lot."),
             "pie"),
            (self.tr("Tester sur un petit lot"),
             self.tr("Commencez par quelques fichiers représentatifs, vérifiez le résultat, "
                     "puis traitez le reste de la bibliothèque."),
             "tasks"),
            (self.tr("Laisser la synchronisation tranquille"),
             self.tr("Évitez OneDrive, iCloud ou Dropbox pendant le traitement : une "
                     "synchronisation en cours peut verrouiller ou modifier des fichiers."),
             "globe"),
            (self.tr("Ne pas interrompre brutalement"),
             self.tr("Utilisez « Annuler » plutôt que de fermer l'application ou de "
                     "débrancher un disque pendant une écriture."),
             "pause"),
            (self.tr("Comparer source et destination"),
             self.tr("Après une copie, comparez le contenu. Pour une conversion d'image, activez "
                     "« Vérifier le contenu » : le dHash reconnaît le JPEG et son AVIF ou WebP. Pour les "
                     "vidéos, comparez la structure et les effectifs. Gardez le rapport jusqu'à validation."),
             "search"),
        )
        self.precautions.clear()
        for index, (title, description, icon_name) in enumerate(precautions):
            self.precautions.append((title, description))
            if index:
                card.body_layout.addWidget(self._divider())
            card.body_layout.addLayout(
                self._precaution_row(title, description, icon_name))

        layout.addWidget(card)
        layout.addStretch(1)
        return page

    def _build_tools_page(self, by_id: dict[str, ModuleSpec]) -> QWidget:
        """Guide des outils : rôle, traitement des fichiers et protections."""
        page, layout = self._page()
        card = self._card(self.tr("Les outils"))
        card.body_layout.addWidget(self._intro_label(self.tr(
            "Ce que fait chaque outil, comment il traite vos fichiers et ce qui protège "
            "vos originaux.")))

        descriptions: dict[str, str] = {
            "dedup": self.tr(
                "Repère les doublons exacts (empreinte BLAKE2b), les images similaires "
                "(dHash), les Live Photos et les fichiers modifiés entre deux dossiers A et B. "
                "Chaque groupe reste sous votre contrôle : quarantaine réversible par son "
                "journal, corbeille système ou suppression définitive, qui revérifie le contenu "
                "avant chaque retrait."),
            "takeout": self.tr(
                "Lit les fichiers JSON compagnons d'un export Google Photos pour rétablir la "
                "date de prise de vue et la position GPS dans les photos et vidéos, via "
                "ExifTool. L'analyse affiche l'état de chaque média avant toute écriture ; "
                "l'état précédent est enregistré pour permettre l'annulation et une copie "
                "binaire de l'original peut être conservée."),
            "convert": self.tr(
                "Convertit par lots images, vidéos et audio avec FFmpeg, au format et à la "
                "qualité choisis, avec profils processeur ou GPU et parallélisme réglable. "
                "Chaque sortie est contrôlée et le journal permet de reprendre après un arrêt ; "
                "options de nommage, réinjection des JSON Takeout, retrait des métadonnées, "
                "désentrelacement des vidéos anciennes et passage en mono des bandes-son d'un "
                "seul côté."),
            "scope": self.tr(
                "Compare deux dossiers en lecture seule : arborescence et effectifs par type de "
                "fichier, puis, en option, contenu par empreinte BLAKE2b et dHash pour les "
                "images. Les vidéos ne sont pas analysées et s'ouvrent au double-clic pour une "
                "vérification manuelle ; la recherche et l'export du rapport facilitent le "
                "contrôle."),
            "rename": self.tr(
                "Lit la date de prise de vue dans les métadonnées des photos, vidéos et fichiers "
                "audio, puis propose un nom (format prêt à l'emploi ou motif personnalisé avec "
                "préfixe, type et numéro) avant de l'appliquer. Le contenu et les métadonnées ne "
                "changent pas ; les conflits sont signalés, le plan s'exporte en CSV et le "
                "dernier renommage peut être annulé."),
            "tags": self.tr(
                "Affiche et modifie les métadonnées EXIF, IPTC et XMP des fichiers via ExifTool : "
                "ajout ou suppression de tags par lot, préréglages et aperçu ; les autres champs "
                "restent en lecture seule. Rien n'est écrit avant « Appliquer les modifications » ; "
                "l'état précédent est enregistré pour l'annulation et une copie « _original » peut "
                "être conservée par ExifTool."),
        }
        self.tools.clear()
        for index, module_id in enumerate(RECOMMENDED_ORDER):
            spec = by_id.get(module_id)
            name = self._step_name(module_id, spec)
            icon = self._step_icon(spec)
            description = descriptions[module_id]
            self.tools.append((module_id, name, description))
            if index:
                card.body_layout.addWidget(self._divider())
            card.body_layout.addLayout(
                self._text_block(name, description, icon, "TipsToolTitle"))

        layout.addWidget(card)
        layout.addStretch(1)
        return page

    def _build_quality_page(self) -> QWidget:
        """Comment lire et ajuster les réglages de qualité d'Azimut Convert."""
        page, layout = self._page()
        card = self._card(self.tr("Qualité et CRF"))
        card.body_layout.addWidget(self._intro_label(self.tr(
            "Comment lire les réglages de qualité de Convert. Gardez d'abord les valeurs de "
            "départ, changez un seul curseur à la fois, puis vérifiez le résultat sur quelques "
            "fichiers avant tout le lot.")))

        settings: tuple[tuple[str, str, str], ...] = (
            (self.tr("CRF : la qualité de compression"),
             self.tr(
                 "Le CRF (Constant Rate Factor) règle la qualité des vidéos AV1, H.264, H.265 et "
                 "VP9, et des images AVIF : plus le nombre est bas, meilleure est la qualité et plus "
                 "le fichier est gros. Valeurs de départ : AVIF 39, AV1 40, H.264 23, H.265 26, "
                 "VP9 32 (encodeurs processeur ; les profils AV1 accélérés par le GPU partent de "
                 "32). Plages : 0–51 pour H.264 et H.265, 0–63 pour AV1 et VP9. Baisser le CRF de "
                 "quelques points suffit souvent ; 0 est rarement utile."),
             "grades"),
            (self.tr("Preset : vitesse ou compression"),
             self.tr(
                 "Le preset (parfois nommé Niveau, Effort ou Compression selon le format) règle la "
                 "vitesse d'encodage : un encodage plus lent donne un fichier plus petit à qualité "
                 "égale. Les valeurs de départ (medium, 4, 2, 6, 7…) sont un bon équilibre ; "
                 "choisissez plus rapide pour gagner du temps. Exception : sur ProRes, le réglage "
                 "Profil va de proxy (léger) à 4444 (qualité maximale) ; plus le profil est haut, "
                 "meilleure est la qualité et plus le fichier est gros."),
             "clock"),
            (self.tr("Qualité ou Distance selon le format"),
             self.tr(
                 "WebP et HEIC se règlent de 0 à 100 : plus la valeur est haute, meilleure est la "
                 "qualité et plus le fichier est gros (80 par défaut). JPEG se règle aussi en qualité, "
                 "sur une échelle inversée : 2 donne la meilleure qualité et 31 le fichier le plus "
                 "léger, avec 3 par défaut. JPEG XL affiche une Distance : 0 signifie sans perte, et plus "
                 "la valeur est basse, meilleure est l'image (1 par défaut). Les profils "
                 "VideoToolbox (Mac) n'ont pas de CRF : leur Qualité va de 0 à 100 (65 par défaut). "
                 "MPEG-4, MPEG-2 et Theora ont leur propre Qualité (4, 4 et 6 par défaut)."),
             "gallery"),
            (self.tr("Débit audio"),
             self.tr(
                 "MP3, AAC, Opus, Vorbis, AC-3 et MP2 se règlent en débit : plus le débit est "
                 "élevé, meilleure est la qualité et plus le fichier est gros. Les valeurs de départ "
                 "(128 à 192 kbit/s) suffisent pour la plupart des écoutes ; choisissez plus haut "
                 "pour un enregistrement à garder. FLAC, ALAC, WAV et AIFF sont sans perte : pour "
                 "FLAC, le niveau ne change que la taille et la vitesse."),
             "volume"),
            (self.tr("GPU ou processeur"),
             self.tr(
                 "GPU : plus rapide et libère le processeur, mais à qualité égale le fichier est "
                 "souvent plus gros. CPU : plus lent, fichiers plus compacts."),
             "gears"),
            (self.tr("Sans perte et HDR"),
             self.tr(
                 "Pour garder une image intacte : PNG, TIFF, JPEG 2000, BMP, QOI ou JPEG XL avec "
                 "Distance 0. Pour l'audio : FLAC, ALAC, WAV ou AIFF. En vidéo, « Original » copie "
                 "le flux vidéo sans le réencoder ; l'audio se règle séparément. Vidéos HDR : "
                 "conversion vers le SDR (compatible partout) ou conservation du HDR (AV1 logiciel "
                 "uniquement : SVT-AV1 ou libaom ; les autres codecs passent toujours en SDR)."),
             "archive"),
        )
        self.quality.clear()
        for index, (title, description, icon_name) in enumerate(settings):
            self.quality.append((title, description, icon_name))
            if index:
                card.body_layout.addWidget(self._divider())
            card.body_layout.addLayout(
                self._precaution_row(title, description, icon_name, "TipsQualityTitle"))

        layout.addWidget(card)
        layout.addStretch(1)
        return page

    @staticmethod
    def _card(title: str) -> Card:
        """Carte de conseils : son titre garde sa hauteur naturelle."""
        card = Card(title)
        if card.title_label is not None:
            card.title_label.setSizePolicy(
                QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        return card

    @staticmethod
    def _page() -> tuple[QWidget, QVBoxLayout]:
        page = QWidget()
        page.setObjectName("TipsPage")
        page.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        return page, layout

    @staticmethod
    def _intro_label(text: str) -> QLabel:
        """Texte d'introduction discret, replié et en texte brut."""
        label = QLabel(_wrappable(text))
        label.setWordWrap(True)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setMinimumWidth(0)
        label.setProperty("role", "muted")
        return label

    # ── Lignes de contenu ─────────────────────────────────────────────────
    @staticmethod
    def _divider() -> QFrame:
        line = QFrame()
        line.setObjectName("TipsDivider")
        line.setFrameShape(QFrame.Shape.NoFrame)
        line.setFixedHeight(1)
        return line

    @staticmethod
    def _badge(number: int) -> QLabel:
        """Pastille numérotée du parcours."""
        badge = QLabel(str(number))
        badge.setObjectName("TipsBadge")
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        badge.setFixedSize(scaled(24), scaled(24))
        return badge

    @staticmethod
    def _text_block(name: str, description: str, icon: str,
                    object_name: str) -> QVBoxLayout:
        """Nom du module (avec son pictogramme) et explication, en texte brut."""
        # Pas d'animation du pictogramme de l'outil dans Conseils.
        display_name = _wrappable(name)
        title = (IconLabel(display_name, icon, "text", animate=False)
                 if icon and icons.available(icon) else QLabel(display_name))
        title.setObjectName(object_name)
        title.setWordWrap(True)
        title.setTextFormat(Qt.TextFormat.PlainText)
        title.setMinimumWidth(0)
        text = QVBoxLayout()
        text.setSpacing(2)
        label = QLabel(_wrappable(description))
        label.setWordWrap(True)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setMinimumWidth(0)
        label.setProperty("role", "muted")
        text.addWidget(title)
        text.addWidget(label)
        return text

    def _step_row(self, number: int, name: str, description: str, icon: str) -> QHBoxLayout:
        """Une étape : numéro, pictogramme du module, nom et explication courte."""
        row = QHBoxLayout()
        row.setSpacing(scaled(10))
        row.addWidget(self._badge(number), 0, Qt.AlignmentFlag.AlignTop)
        row.addLayout(self._text_block(name, description, icon, "TipsStepTitle"), 1)
        return row

    def _precaution_row(self, title: str, description: str, icon_name: str,
                        title_object_name: str = "TipsPrecautionTitle") -> QHBoxLayout:
        """Une précaution : pictogramme dans une pastille, titre et explication."""
        row = QHBoxLayout()
        row.setSpacing(scaled(10))
        marker = QLabel()
        marker.setObjectName("TipsMarker")
        marker.setFixedSize(scaled(26), scaled(26))
        marker.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon = icon_name if icons.available(icon_name) else "info"
        marker.setPixmap(icons.pixmap(icon, scaled(15), "accent"))
        row.addWidget(marker, 0, Qt.AlignmentFlag.AlignTop)

        text = QVBoxLayout()
        text.setSpacing(2)
        title_label = QLabel(_wrappable(title))
        title_label.setObjectName(title_object_name)
        title_label.setWordWrap(True)
        title_label.setTextFormat(Qt.TextFormat.PlainText)
        title_label.setMinimumWidth(0)
        label = QLabel(_wrappable(description))
        label.setWordWrap(True)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setMinimumWidth(0)
        label.setProperty("role", "muted")
        text.addWidget(title_label)
        text.addWidget(label)
        row.addLayout(text, 1)
        return row


class TipsDialog(GlassDialog):
    """Enveloppe de dialogue historique autour de :class:`TipsPage`.

    Azimut n'ouvre plus de fenêtre : la page est intégrée à la navigation principale.
    Cette enveloppe reste disponible pour les usages autonomes et les tests.
    """

    TAKEOUT = TipsPage.TAKEOUT
    PRECAUTIONS = TipsPage.PRECAUTIONS
    TOOLS = TipsPage.TOOLS
    QUALITY = TipsPage.QUALITY

    def __init__(self, specs: Iterable[ModuleSpec] | None = None,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(self.tr("Conseils"))
        self.setModal(True)
        self.page = TipsPage(specs, self, dialog_mode=True)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)
        root.addWidget(self.page, 1)

        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close = box.button(QDialogButtonBox.StandardButton.Close)
        close.setText(self.tr("Fermer"))
        close.setProperty("kind", "secondary")
        box.rejected.connect(self.reject)
        root.addWidget(box)

        # Attributs pratiques, utilisés par les tests et les appelants existants.
        self.steps = self.page.steps
        self.precautions = self.page.precautions
        self.tools = self.page.tools
        self.quality = self.page.quality
        self.content_stack = self.page.content_stack
        self.tab_switch = self.page.tab_switch
        self.fit_to_content(self.page.scroll, min_width=680)
