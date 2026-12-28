"""Icônes d'Azimut : quatre thèmes SVG embarqués, recolorés à la volée selon le thème.

- « Papicons » (MIT) : le thème historique, dans ``azimut/resources/icons`` ;
- « Solar » (CC BY 4.0) : le style Bold de Solar (icons-d2 / 480 Design), dans
  ``azimut/resources/icons_solar`` ;
- « Vadivam » (MIT) : les icônes de Vadivam (Praveen Juge, via icons-d2), dans
  ``azimut/resources/icons_vadivam`` ;
- « Lucide Animées » (MIT) : les icônes de lucide-animated (https://github.com/pqoqubbw/icons), dans
  ``azimut/resources/icons_animated``, dont les widgets animent le survol
  (voir ``motion_enabled``).

Pourquoi pas des emojis ? Ils dépendent d'une police d'emojis installée sur le système : présente sur
Linux Mint, souvent absente d'une session Fedora/KDE (les cartes s'affichent alors vides ou en
« tofu »). Les SVG sont embarqués et rendus par Qt : le résultat est identique partout.

Les quatre familles sont monochromes : Papicons remplit les formes en noir, Solar, Vadivam et les
icônes animées dessinent avec ``currentColor``. `color` accepte un code hexadécimal (« #aabbcc ») ou
le nom d'un token du thème (« muted », « ok_txt »…).

À l'affichage, Solar et Vadivam sont légèrement réduits dans leur case (voir
``_PACK_DRAW_SCALE``) : leurs SVG occupent presque toute la grille 24 × 24 et paraîtraient plus
gros que Papicons à côté du texte.
"""
from __future__ import annotations

import math
import re
import sys
from functools import lru_cache

from PySide6.QtCore import QByteArray, QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor, QGuiApplication, QIcon, QImage, QPainter, QPainterPath, QPainterPathStroker, QPixmap,
    QScreen, QTransform)
from PySide6.QtSvg import QSvgRenderer

from azimut.core.icon_sizes import runtime_sizes
from azimut.core.logs import get_logger
from azimut.core.paths import resource_path
from azimut.ui.icon_animation import ANIMATIONS, State

log = get_logger(__name__)

# Glyphes texte historiques → nom d'icône (voir StatusChip et ModuleWindow).
GLYPH_ICONS: dict[str, str] = {"✔": "check", "✖": "cross", "⚠": "alert-triangle"}

_FILL = re.compile(r'fill="(?:black|#000(?:000)?)"', re.IGNORECASE)

# Même à l'échelle 1×, les petits SVG perdent leurs traits fins s'ils sont rasterisés
# exactement à leur taille logique. On les rend donc au moins deux fois plus grands,
# puis Qt les ramène à leur dimension d'affichage : la taille ne change pas, les
# contours sont simplement plus nets.
_MIN_RENDER_DPR = 2.0

# Facteur de dessin de chaque icône animée, calibré sur son équivalent Papicons.
#
# Mesure, faite sur les SVG livrés dans ce dépôt :
#   1. rendre chaque icône seule, en blanc, sur une toile de 64 × 64 px et sans
#      réduction de dessin — ``_render(nom, "#ffffff", 64, 1.0, 1.0)`` ;
#   2. relever la boîte englobante des pixels d'alpha non nul, largeur × hauteur ;
#   3. facteur = racine carrée de (largeur Papicons / largeur animée) ×
#      (hauteur Papicons / hauteur animée), arrondi au centième.
#
# La moyenne géométrique égalise l'aire, pas chaque dimension. Quand les deux dessins
# n'ont pas le même rapport d'aspect (list : lignes nues contre carré plein), aucune
# mise à l'échelle ne peut superposer les deux boîtes sans déformer le tracé ; l'aire
# est le meilleur compromis optique. Un facteur unique laissait les unes trop grosses
# (pen-alt, gallery, info) et les autres trop fines (chevrons, croix).
#
# Les facteurs supérieurs à 1 sont normaux : ``_render`` ne doit donc pas plafonner
# l'échelle. Leur encombrement calibré reste dans la case, rien n'est rogné.
#
# À refaire si un SVG animé change de dessin. Le test
# ``test_all_animated_icons_match_papicons_footprint`` rend les 33 icônes à 32 px
# (64 px physiques) et échoue si leur aire s'écarte de plus de 2 px de celle de leur
# homologue Papicons.
_PAPICON_MATCH: dict[str, float] = {
    "alert-triangle": 0.86,
    "archive": 0.77,
    "arrow-left": 0.99,
    "arrow-right": 0.99,
    "arrow-up": 0.97,
    "bookmark": 0.87,
    "check": 1.12,
    "chevron-down": 1.16,
    "chevron-right": 1.16,
    "chevron-up": 1.16,
    "cross": 1.16,
    "folder": 0.86,
    "gallery": 0.80,
    "gears": 0.83,
    "ghost": 0.89,
    "globe": 0.90,
    "grid": 0.89,
    "info": 0.80,
    "list": 1.06,
    "lock": 0.83,
    "map-pin": 0.87,
    "pause": 0.92,
    "pen-alt": 0.72,
    "pie": 0.78,
    "play": 0.84,
    "search": 0.88,
    "sparkles": 0.77,
    "swap-horizontal": 0.92,
    "tasks": 0.98,
    "trash": 0.86,
    "volume": 0.92,
    "volume-cross": 0.91,
    "volume-half": 0.90,
}

# Repli pour une icône animée sans équivalent Papicons (nouvelle icône du thème).
_ANIMATED_DRAW_SCALE = 0.9

# Respiration appliquée aux rares pictogrammes sans mouvement propre.
_BREATHE_SCALE = 0.06
_AVAILABLE_CACHE: dict[tuple[str, str], bool] = {}
_ICON_NAMES: dict[int, str] = {}
_ICON_NAMES_LIMIT = 256

# Couches d'un pictogramme animé, mémorisées par nom, taille et couleur du tracé.
# La clé interne d'un QPixmap ne convient pas : QIcon.pixmap() renvoie un pixmap
# recopié, dont la clé diffère de celle du rendu d'origine.
_ELEMENT_ID = re.compile(r'\sid="([^"]+)"')
_ELEMENT_TAG = re.compile(
    r'<(?:path|circle|rect|line|polyline|polygon|ellipse)\b[^>]*\sid="([^"]+)"[^>]*/>')
_LAYER_CACHE: dict[tuple[str, int, str], dict[str, QPixmap]] = {}
_LAYER_LIMIT = 192
_INK_CACHE: dict[int, str] = {}
_INK_LIMIT = 256


def hover_duration(name: str, default: int = 260) -> int:
    """Durée du survol propre à l'icône (les composants Motion vont de 320 à 1000 ms)."""
    animation = ANIMATIONS.get(name)
    return animation.duration_ms if animation is not None else default


# Dossier de chaque thème d'icônes ; Papicons sert de repli pour un nom absent d'un autre thème.
_THEME_FOLDERS: dict[str, str] = {
    "papicons": "icons",
    "solar": "icons_solar",
    "vadivam": "icons_vadivam",
    "animated": "icons_animated",
}

# Calibrage d'encombrement des packs Solar et Vadivam sur Papicons.
#
# Dans leur grille 24 × 24, les dessins occupent presque toute la case : en médiane,
# 20 unités de large pour Solar Bold et 22 pour Vadivam (trait de 2 px compris),
# contre 18 pour Papicons. Sans correction, ils paraissent 10 à 15 % plus gros que
# le texte et les icônes historiques. Un facteur unique par pack — médiane des 106
# rapports d'encombrement face à Papicons — ramène le dessin à la même place dans
# la case, sans rogner ni changer son aspect. Il ne s'applique qu'aux SVG du pack :
# une icône absente, repliée sur Papicons, garde l'échelle 1.0.
_PACK_DRAW_SCALE: dict[str, float] = {
    "solar": 0.91,
    "vadivam": 0.86,
}

# Dossier → thème d'icônes, pour retrouver le facteur d'un pack depuis son dossier.
_FOLDER_THEMES: dict[str, str] = {folder: theme for theme, folder in _THEME_FOLDERS.items()}


def _current_theme() -> str:
    """Thème d'icônes choisi (« papicons », « solar », « vadivam » ou « animated »), sans cycle d'import."""
    try:
        from azimut.ui.theme import ThemeManager
        return ThemeManager.instance().icon_theme()
    except Exception:                                   # avant l'application : repli historique
        return "papicons"


def _source_path_for(name: str, theme: str):
    """Fichier SVG du thème demandé, ou repli Papicons s'il ne couvre pas ce nom."""
    folder = _THEME_FOLDERS.get(theme)
    if folder and folder != "icons":
        themed = resource_path(folder, f"{name}.svg")
        if themed.is_file():
            return themed
    papicons = resource_path("icons", f"{name}.svg")
    return papicons if papicons.is_file() else None


def _source_path(name: str):
    """Fichier SVG du thème courant."""
    return _source_path_for(name, _current_theme())


def available(name: str) -> bool:
    """Vrai si une icône SVG porte ce nom dans le thème courant (emoji ou texte : False)."""
    if not name or not name.replace("-", "").isalnum():
        return False
    theme = _current_theme()
    key = (theme, name)
    known = _AVAILABLE_CACHE.get(key)
    if known is None:
        known = _source_path_for(name, theme) is not None
        _AVAILABLE_CACHE[key] = known
    return known


def motion_enabled() -> bool:
    """Vrai si le thème animé est actif et que les animations ne sont pas réduites."""
    try:
        from azimut.ui.theme import ThemeManager
        manager = ThemeManager.instance()
        return manager.icon_theme() == "animated" and not manager.reduce_motion()
    except Exception:
        return False


def _folder_scale(name: str, folder: str, scale: float = 1.0) -> float:
    """Échelle de dessin d'un SVG selon son dossier source.

    Papicons garde l'échelle demandée ; chaque icône animée a son propre facteur,
    Solar et Vadivam un facteur unique par pack.
    """
    if folder == "icons_animated":
        return scale * _PAPICON_MATCH.get(name, _ANIMATED_DRAW_SCALE)
    return scale * _PACK_DRAW_SCALE.get(_FOLDER_THEMES.get(folder, ""), 1.0)


def _draw_scale(name: str, scale: float) -> float:
    """Échelle de dessin effective du thème courant, calée sur l'encombrement Papicons.

    Le repli Papicons d'une icône absente d'un pack garde l'échelle demandée : son dessin
    a déjà l'encombrement historique.
    """
    path = _source_path(name)
    if path is None:
        return scale
    return _folder_scale(name, path.parent.name, scale)


def _resolve_color(color: str | QColor | None) -> str:
    """Token du thème, code hexadécimal ou QColor → « #rrggbb » ; défaut : couleur de texte du thème."""
    if isinstance(color, QColor):
        return color.name()
    from azimut.ui.theme import palette, ThemeManager   # import tardif : theme n'importe pas icons
    manager = ThemeManager.instance()
    pal = palette(manager.theme(), kit=manager.kit())
    if not color:
        return pal["text"]
    return pal.get(color, color)


@lru_cache(maxsize=96)
def _svg_source(name: str) -> str:
    """Source SVG du thème courant (le cache est vidé quand le thème d'icônes change)."""
    path = _source_path(name)
    return path.read_text(encoding="utf-8") if path is not None else ""


def _colored_svg(name: str, color_hex: str) -> str:
    """SVG prêt à rendre : Papicons remplit en noir, les autres thèmes dessinent avec currentColor."""
    svg = _svg_source(name)
    if "currentColor" in svg:
        return svg.replace("currentColor", color_hex)
    return _FILL.sub(f'fill="{color_hex}"', svg)


def _element_ids(svg: str) -> tuple[str, ...]:
    """Identifiants des tracés du SVG (p1, p2…), dans l'ordre du document."""
    return tuple(_ELEMENT_ID.findall(svg))


def _element_svg(svg: str, element: str) -> str:
    """SVG réduit à un seul tracé : Qt n'expose pas la visibilité par élément."""
    return _ELEMENT_TAG.sub(lambda match: match.group(0) if match.group(1) == element else "", svg)


def _layer_pixmaps(svg: str, side: int, inner: int, offset: float, dpr: float) -> dict[str, QPixmap]:
    """Rend chaque tracé séparément, à la même échelle que le pixmap complet."""
    layers: dict[str, QPixmap] = {}
    for element in _element_ids(svg):
        renderer = QSvgRenderer(QByteArray(_element_svg(svg, element).encode("utf-8")))
        if not renderer.isValid():
            continue
        image = QImage(side, side, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        renderer.render(painter, QRectF(offset, offset, inner, inner))
        painter.end()
        layer = QPixmap.fromImage(image)
        layer.setDevicePixelRatio(dpr)
        layers[element] = layer
    return layers


def _ink_color(pixmap: QPixmap) -> str:
    """Couleur du trait d'une icône monochrome (pixel le plus opaque du rendu)."""
    key = pixmap.cacheKey()
    known = _INK_CACHE.get(key)
    if known is not None:
        return known
    image = pixmap.toImage().convertToFormat(QImage.Format.Format_ARGB32)
    alpha, color = 0, "#ffffff"
    for y in range(image.height()):
        for x in range(image.width()):
            rgba = QColor.fromRgba(image.pixel(x, y))
            if rgba.alpha() > alpha:
                alpha, color = rgba.alpha(), rgba.name()
                if alpha == 255:
                    break
        if alpha == 255:
            break
    _INK_CACHE[key] = color
    while len(_INK_CACHE) > _INK_LIMIT:
        _INK_CACHE.pop(next(iter(_INK_CACHE)))
    return color


def _layers_for(name: str, pixmap: QPixmap) -> dict[str, QPixmap]:
    """Couches d'un pictogramme animé, rendues à la taille et à la couleur du pixmap."""
    side = pixmap.width()
    color = _ink_color(pixmap)
    key = (name, side, color)
    layers = _LAYER_CACHE.get(key)
    if layers is not None:
        return layers
    distance = _draw_scale(name, 1.0)
    inner = max(1, round(side * distance))
    offset = (side - inner) / 2.0
    layers = _layer_pixmaps(_colored_svg(name, color), side, inner, offset,
                            pixmap.devicePixelRatio())
    _LAYER_CACHE[key] = layers
    while len(_LAYER_CACHE) > _LAYER_LIMIT:
        _LAYER_CACHE.pop(next(iter(_LAYER_CACHE)))
    return layers


def _screen_alive(screen: QScreen | None) -> bool:
    """Vrai si le QScreen est encore utilisable (AZ-C09).

    macOS détruit et recrée ses objets QScreen à l'affichage d'une fenêtre et à chaque
    reconfiguration d'écran : le pointeur rendu par ``QWindow.screen()`` désigne alors
    parfois un objet C++ déjà détruit, dont le wrapper shiboken lève RuntimeError. Lire
    cet écran faisait retomber ``_device_pixel_ratio()`` à 1 et l'emblème était rendu à
    demi-résolution sur le Retina, à tous les crans de zoom.
    """
    return _screen_pixel_ratio(screen) is not None


def _screen_pixel_ratio(screen: QScreen | None) -> float | None:
    """Densité d'un écran, None si Qt a détruit l'objet entre-temps."""
    if screen is None:
        return None
    try:
        return float(screen.devicePixelRatio())
    except RuntimeError:                     # wrapper d'un objet C++ déjà détruit
        return None


def _live_screen(window) -> QScreen | None:
    """Écran vivant d'une fenêtre, même si Qt a remplacé l'objet depuis ``screen()``."""
    try:
        screen = window.screen()
    except RuntimeError:                     # fenêtre détruite entre-temps (shiboken)
        return None
    if _screen_alive(screen):
        return screen
    if screen is None:
        return None
    # L'écran de la fenêtre a été recréé par Qt : on le retrouve par sa géométrie, puis
    # par la liste des écrans vivants. C'est la sélection qu'on corrige, pas le rendu.
    try:
        candidate = QGuiApplication.screenAt(window.geometry().center())
    except RuntimeError:                     # fenêtre détruite pendant la lecture
        return None
    if _screen_alive(candidate):
        return candidate
    primary = QGuiApplication.primaryScreen()
    if _screen_alive(primary):
        return primary
    for live in QGuiApplication.screens():
        if _screen_alive(live):
            return live
    return None


def _active_screen() -> QScreen | None:
    """Écran de la fenêtre active : jamais seulement l'écran principal (AZ-C08).

    Une fenêtre affichée sur un second moniteur de densité différente doit être dessinée à
    la densité de *cet* écran : lire la primaire y donnait des icônes floues ou trop
    grandes. La primaire ne reste qu'un repli quand aucune fenêtre n'est affichée.
    """
    for window in _active_windows():
        screen = _live_screen(window)
        if screen is not None:
            return screen
    primary = QGuiApplication.primaryScreen()
    if _screen_alive(primary):
        return primary
    for screen in QGuiApplication.screens():
        if _screen_alive(screen):
            return screen
    return None


def _active_windows() -> list:
    """Fenêtres affichées, la fenêtre au focus d'abord."""
    try:
        focus = QGuiApplication.focusWindow()
        windows = [focus] if focus is not None else []
        windows.extend(QGuiApplication.topLevelWindows())
    except RuntimeError:                     # fenêtre détruite entre-temps (shiboken)
        return []
    active = []
    for window in windows:
        try:
            if window is not focus and not window.isVisible():
                continue
        except RuntimeError:                 # objet C++ déjà supprimé : on passe au suivant
            continue
        active.append(window)
    return active


def _window_pixel_ratio() -> float | None:
    """Densité à laquelle Qt peint la fenêtre active, None si aucune fenêtre."""
    for window in _active_windows():
        try:
            ratio = float(window.devicePixelRatio())
        except RuntimeError:                 # fenêtre détruite pendant la lecture
            continue
        if ratio > 0:
            return ratio
    return None


def _device_pixel_ratio() -> float:
    """Facteur HiDPI de l'écran où les icônes sont réellement affichées.

    On garde le plus grand des deux facteurs connus, celui de l'écran et celui de la
    fenêtre. macOS recrée ses objets QScreen pendant un changement de style ou d'écran :
    l'écran annonce alors brièvement 1.0 alors que la fenêtre est déjà peinte en 2×, et
    l'emblème restait rastérisé en 1× jusqu'au changement de zoom suivant (AZ-C09).
    """
    ratios = [1.0]
    for ratio in (_window_pixel_ratio(), _screen_pixel_ratio(_active_screen())):
        if ratio is not None:
            ratios.append(ratio)
    return max(ratios)


def _render_scale() -> float:
    """Densité de rendu des pictogrammes, au moins 2× pour les petits SVG."""
    return max(_MIN_RENDER_DPR, _device_pixel_ratio())


def _paint_svg(svg: str, size: int, dpr: float, scale: float) -> QPixmap:
    """Peint un SVG coloré dans une case nette, au facteur d'écran demandé."""
    side = max(1, round(size * dpr))
    # Pas de plafond à 1 : le calibrage Papicons agrandit certaines icônes animées
    # (croix, coche, chevrons). Leur encombrement calibré reste dans la case.
    inner = max(1, round(side * max(0.0, scale)))
    offset = (side - inner) / 2
    image = QImage(side, side, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
    if renderer.isValid():
        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        renderer.render(painter, QRectF(offset, offset, inner, inner))
        painter.end()
    pixmap = QPixmap.fromImage(image)
    pixmap.setDevicePixelRatio(dpr)
    return pixmap


@lru_cache(maxsize=512)
def _render(name: str, color_hex: str, size: int, dpr: float, scale: float = 1.0) -> QPixmap:
    return _paint_svg(_colored_svg(name, color_hex), size, dpr, scale)


def pixmap(name: str, size: int = 20, color: str | QColor | None = None,
          scale: float = 1.0) -> QPixmap:
    """Pixmap net (écrans HiDPI inclus) ; `scale` ajuste encore le dessin.

    Le rendu est suréchantillonné au moins 2× puis remis à sa taille logique par
    ``devicePixelRatio`` ; chaque SVG animé et les packs Solar et Vadivam sont
    calibrés sur l'encombrement Papicons. Un pixmap vide est renvoyé si l'icône
    n'existe pas.
    """
    if not available(name):
        log.debug("Icône introuvable : %s", name)
        return QPixmap()
    return _render(name, _resolve_color(color), int(size), _render_scale(),
                   _draw_scale(name, scale))


def preview_pixmap(name: str, size: int = 20, color: str | QColor | None = None,
                   icon_theme: str = "papicons") -> QPixmap:
    """Icône d'un thème choisi, sans changer le thème actif (aperçu des préférences)."""
    from azimut.ui.theme import normalize_icon_theme
    theme = normalize_icon_theme(icon_theme)
    path = _source_path_for(name, theme)
    if path is None:
        return QPixmap()
    return _render_preview(name, _resolve_color(color), max(1, int(size)),
                           _render_scale(), theme, str(path))


@lru_cache(maxsize=64)
def _render_preview(name: str, color_hex: str, size: int, dpr: float, theme: str,
                    path_text: str) -> QPixmap:
    """Rendu d'aperçu : même géométrie que le thème actif, sans toucher ses caches."""
    with open(path_text, "r", encoding="utf-8") as handle:
        svg = handle.read()
    if "currentColor" in svg:
        svg = svg.replace("currentColor", color_hex)
    else:
        svg = _FILL.sub(f'fill="{color_hex}"', svg)
    folder = path_text.replace("\\", "/").split("/")[-2]
    return _paint_svg(svg, size, dpr, _folder_scale(name, folder))


def _draw_state(painter: QPainter, image: QImage, state: State, side: float,
                offset: int = 0) -> None:
    """Peint une couche avec sa translation, sa rotation, son échelle et son opacité.

    ``side`` reste la taille du pictogramme (les déplacements sont exprimés dans son
    viewBox 24×24) et ``offset`` la marge transparente ajoutée autour de lui.
    """
    if state.identity:
        painter.drawImage(offset, offset, image)
        return
    centre = offset + side / 2.0
    unit = side / 24.0                              # déplacements exprimés dans le viewBox 24×24
    painter.save()
    painter.setOpacity(max(0.0, min(1.0, state.opacity)))
    painter.translate(centre + state.x * unit, centre + state.y * unit)
    painter.rotate(state.rotate)
    painter.scale(state.scale_x, state.scale_y)
    painter.translate(-centre, -centre)
    painter.drawImage(offset, offset, image)
    painter.restore()


def _breathing_pixmap(pixmap: QPixmap, progress: float, *,
                      padding: float = 0.0) -> QPixmap:
    """Respiration discrète des pictogrammes sans mouvement propre."""
    scale = 1.0 + _BREATHE_SCALE * math.sin(math.pi * progress)
    dpr = pixmap.devicePixelRatio() or 1.0
    pad = max(0, round(float(padding) * dpr))
    image = QImage(pixmap.width() + 2 * pad, pixmap.height() + 2 * pad,
                   QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    source = pixmap.toImage()
    # Composition en pixels physiques : sinon une source 2× est dessinée à moitié taille.
    source.setDevicePixelRatio(1.0)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    side = float(pixmap.width())
    painter.translate(pad + side / 2.0, pad + side / 2.0)
    painter.scale(scale, scale)
    painter.translate(-side / 2.0, -side / 2.0)
    painter.drawImage(pad, pad, source)
    painter.end()
    result = QPixmap.fromImage(image)
    result.setDevicePixelRatio(dpr)
    return result


def hovered_pixmap(pixmap: QPixmap, name: str, progress: float, *,
                   padding: float = 0.0) -> QPixmap:
    """Pixmap avec le mouvement de survol de l'icône à la progression donnée.

    Le dessin reste dans la même case : les widgets n'ont donc pas à recalculer
    leur mise en page pendant l'animation. ``progress`` vaut 0 au repos et 1 en
    fin de survol ; le mouvement reprend les variantes Motion de lucide-animated
    (rotation du pictogramme, déplacement d'un tracé, scale, opacité) et retombe
    sur une respiration discrète pour les icônes sans mouvement propre.

    ``padding`` ajoute une marge transparente (en pixels logiques) autour du
    pictogramme, sans changer sa taille ni son centre. Les sauts qui dépassent
    la case d'origine — l'épingle de map-pin monte de 5 unités — restent ainsi
    entiers quand le widget offre une boîte plus grande que l'icône.
    """
    if pixmap.isNull() or progress <= 0.0:
        return pixmap
    t = max(0.0, min(1.0, float(progress)))
    animation = ANIMATIONS.get(name)
    if animation is None:
        return _breathing_pixmap(pixmap, t, padding=padding)
    global_state = State()
    specific: dict[str, State] = {}
    for part in animation.parts:
        state = part.state(t)
        if part.element == "*":
            global_state = global_state.combine(state)
        else:
            specific[part.element] = specific.get(part.element, State()).combine(state)
    layers = _layers_for(name, pixmap) if specific else {}
    side = pixmap.width()
    dpr = pixmap.devicePixelRatio() or 1.0
    pad = max(0, round(float(padding) * dpr))
    image = QImage(pixmap.width() + 2 * pad, pixmap.height() + 2 * pad,
                   QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    # Toutes les images de couche gardent leur DPR (2× sur écran HiDPI) : on les
    # ramène en pixels physiques pour que translations et échelles restent justes.
    if not specific or not layers:
        source = pixmap.toImage()
        source.setDevicePixelRatio(1.0)
        _draw_state(painter, source, global_state, float(side), pad)
    else:
        for element, layer in layers.items():
            state = global_state.combine(specific.get(element, State()))
            source = layer.toImage()
            source.setDevicePixelRatio(1.0)
            _draw_state(painter, source, state, float(side), pad)
    painter.end()
    result = QPixmap.fromImage(image)
    result.setDevicePixelRatio(dpr)
    return result


def icon_name(icon: QIcon) -> str:
    """Nom Azimut d'un QIcon créé par :func:`icon` (vide si l'icône est étrangère)."""
    return _ICON_NAMES.get(icon.cacheKey(), "")


def icon(name: str, color: str | QColor | None = None, size: int = 24,
         scale: float = 1.0, disabled_color: str | QColor = "muted") -> QIcon:
    """QIcon (état normal + désactivé) ; `scale` réduit le dessin dans une case constante.

    `disabled_color` vaut « muted » par défaut ; une couleur explicite garde le
    pictogramme lisible quand le bouton est désactivé, sans dépendre du gris Qt.
    """
    result = QIcon()
    if not available(name):
        return result
    result.addPixmap(pixmap(name, size, color, scale), QIcon.Mode.Normal)
    result.addPixmap(pixmap(name, size, disabled_color, scale), QIcon.Mode.Disabled)
    _ICON_NAMES[result.cacheKey()] = name
    while len(_ICON_NAMES) > _ICON_NAMES_LIMIT:
        _ICON_NAMES.pop(next(iter(_ICON_NAMES)))
    return result


def tile_icon(name: str, background: str = "#003c6c", foreground: str = "#ffffff", size: int = 256) -> QIcon:
    """Icône d'application : pictogramme blanc sur tuile arrondie colorée (fenêtre, barre des tâches)."""
    if not available(name):
        return QIcon()
    image = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(background))
    painter.drawRoundedRect(QRectF(0, 0, size, size), size * 0.22, size * 0.22)
    path = _source_path(name)
    folder = path.parent.name if path is not None else ""
    inner = size * 0.58 * _folder_scale(name, folder)
    offset = (size - inner) / 2
    svg = _colored_svg(name, foreground)
    renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
    if renderer.isValid():
        renderer.render(painter, QRectF(offset, offset, inner, inner))
    painter.end()
    return QIcon(QPixmap.fromImage(image))


# Gabarit Apple : le dessin occupe 824 des 1024 px du canevas, comme les autres apps du Dock.
_MACOS_ICON_CONTENT = 824 / 1024


def _app_icon_sizes(platform: str | None = None) -> tuple[int, ...]:
    """Crans que Qt décline dans le QIcon, identiques aux fichiers de chaque OS.

    La liste vient de ``azimut/core/icon_sizes.py``, partagée avec les paquets : une
    taille ajoutée pour le .ico, le .icns ou hicolor est donc aussi offerte à la fenêtre.
    """
    return runtime_sizes(platform)


def _app_icon_pixmap(source: QPixmap, size: int, *, macos: bool | None = None) -> QPixmap:
    """Rend le logo à une taille standard, avec la marge du gabarit macOS sur macOS."""
    if macos is None:
        macos = sys.platform == "darwin"
    if not macos:
        return source.scaled(size, size, Qt.AspectRatioMode.KeepAspectRatio,
                             Qt.TransformationMode.SmoothTransformation)
    content = max(1, round(size * _MACOS_ICON_CONTENT))
    image = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    scaled = source.scaled(content, content, Qt.AspectRatioMode.KeepAspectRatio,
                           Qt.TransformationMode.SmoothTransformation)
    offset = (size - content) // 2
    painter.drawPixmap(offset, offset, scaled)
    painter.end()
    return QPixmap.fromImage(image)


@lru_cache(maxsize=1)
def app_icon() -> QIcon:
    """Icône de l'application : PNG embarqué décliné aux tailles standard de l'OS."""
    path = resource_path("azimut.png")
    if path.is_file():
        source = QPixmap(str(path))
        if not source.isNull():
            icon = QIcon()
            for size in _app_icon_sizes():
                icon.addPixmap(_app_icon_pixmap(source, size))
            return icon
    return tile_icon("globe")


def brand_pixmap(name: str, height: int, variant: str = "") -> QPixmap:
    """Logo PNG pour une hauteur logique, rendu à la densité de l'écran.

    ``variant`` choisit ``<name>_<variant>.png``, avec repli sur l'asset d'origine.
    """
    return _brand_pixmap(name, max(1, int(height)), variant, _device_pixel_ratio())


@lru_cache(maxsize=32)
def _brand_pixmap(name: str, height: int, variant: str, dpr: float) -> QPixmap:
    """Rendu mémorisé par taille logique et densité d'écran."""
    path = resource_path(f"{name}_{variant}.png") if variant else None
    if path is None or not path.is_file():
        path = resource_path(f"{name}.png")
    if not path.is_file():
        return QPixmap()
    source = QPixmap(str(path))
    if source.isNull():
        return source
    target = max(1, round(height * dpr))
    pixmap = source.scaled(target, target, Qt.AspectRatioMode.KeepAspectRatio,
                           Qt.TransformationMode.SmoothTransformation)
    pixmap.setDevicePixelRatio(dpr)
    return pixmap


# Les aiguilles de l'emblème tournent : elles sont peintes depuis un rendu plus fin que
# l'affichage, sinon leurs traits se brouillent dans le petit logo de l'en-tête.
BRAND_NEEDLE_SUPERSAMPLE = 2


# ── Découpe de l'aiguille de l'emblème ──────────────────────────────────────
# Seules les deux aiguilles tournent, autour du moyeu : le cadran, les graduations et
# le circuit restent immobiles. Le tracé reprend la silhouette exacte de l'aiguille
# dans ``azimut_emblem*.png`` (288 × 258) : pointe nord-est, coin droit de la base,
# pointe sud-ouest, coin gauche, plus le moyeu dont le liseré tourne avec elles.
_EMBLEM_SIZE = (288.0, 258.0)
_NEEDLE_KITE = ((209.5, 68.5), (160.5, 154.5), (77.0, 205.0), (126.5, 120.0))
_NEEDLE_HUB = QPointF(143.5, 136.5)
_NEEDLE_HUB_RADIUS = 10.5
_NEEDLE_STROKE = 3.0        # trait du détourage : couvre l'antialiasing de l'asset


@lru_cache(maxsize=1)
def _needle_path() -> QPainterPath:
    """Silhouette des deux aiguilles, dans les coordonnées de l'emblème source."""
    kite = QPainterPath()
    kite.moveTo(*_NEEDLE_KITE[0])
    for point in _NEEDLE_KITE[1:]:
        kite.lineTo(*point)
    kite.closeSubpath()
    stroker = QPainterPathStroker()
    stroker.setWidth(_NEEDLE_STROKE)
    stroker.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    stroker.setCapStyle(Qt.PenCapStyle.RoundCap)
    hub = QPainterPath()
    hub.addEllipse(_NEEDLE_HUB, _NEEDLE_HUB_RADIUS, _NEEDLE_HUB_RADIUS)
    return kite.united(stroker.createStroke(kite)).united(hub)


def brand_emblem(height: int, variant: str = "") -> tuple[QPixmap, QPixmap | None]:
    """Emblème et rendu de ses aiguilles, pour une hauteur logique et un thème.

    Les deux images viennent du même fichier ; seul le rendu des aiguilles est plus
    fin, car c'est lui qui tourne. Les aiguilles valent None si l'asset manque.
    """
    base = brand_pixmap("azimut_emblem", height, variant)
    if base.isNull():
        return base, None
    return base, brand_pixmap("azimut_emblem", height * BRAND_NEEDLE_SUPERSAMPLE, variant)


def emblem_needles(rect: QRectF) -> tuple[QPainterPath, QPointF]:
    """Détourage des aiguilles pour un emblème peint dans ``rect``, et son moyeu."""
    transform = QTransform()
    transform.translate(rect.left(), rect.top())
    transform.scale(rect.width() / _EMBLEM_SIZE[0], rect.height() / _EMBLEM_SIZE[1])
    return transform.map(_needle_path()), transform.map(_NEEDLE_HUB)


def split_glyph(text: str) -> tuple[str, str]:
    """« ✔ ffmpeg » → (« check », « ffmpeg ») ; texte sans glyphe connu → (« », texte inchangé)."""
    if text and text[0] in GLYPH_ICONS:
        return GLYPH_ICONS[text[0]], text[1:].lstrip()
    return "", text


def clear_cache() -> None:
    """Vide les rendus mémorisés après un changement de thème d'icônes ou de couleurs."""
    _AVAILABLE_CACHE.clear()
    _ICON_NAMES.clear()
    _svg_source.cache_clear()
    _render.cache_clear()
    _LAYER_CACHE.clear()
    _INK_CACHE.clear()
    app_icon.cache_clear()
    _brand_pixmap.cache_clear()
