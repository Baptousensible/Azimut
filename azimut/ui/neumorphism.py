"""Style « Neumorphism » : surfaces douces, doubles ombres et biseaux.

Les widgets peints (cartes, sélecteurs, interrupteurs, notifications…) appellent ces
aides pour dessiner un relief doux : lumière en haut à gauche, ombre en bas à droite,
puis biseau clair/foncé sur le contour. Les sélecteurs segmentés utilisent un relief
vertical (``paint_well``, ``paint_pill``) dont le liseré garde la même épaisseur de
chaque côté. Le style Basic n'emprunte jamais ces chemins.
"""
from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QBrush, QColor, QLinearGradient, QPainter, QPainterPath, QPen

from azimut.ui.motion import mix, rounded_path, soft_rrect
from azimut.ui.theme import ThemeManager, neu_style


def is_active() -> bool:
    """Vrai quand le style d'interface appliqué est « neumorphism »."""
    return ThemeManager.instance().style() == "neumorphism"


def tokens() -> dict[str, str]:
    """Jetons neumorphes du thème, du kit et du contraste courants."""
    manager = ThemeManager.instance()
    return neu_style(manager.theme(), manager.high_contrast(), manager.kit())


def tokens_for(theme: str, kit: str = "azimut", high_contrast: bool = False) -> dict[str, str]:
    """Jetons neumorphes d'un thème, d'un kit et d'un contraste donnés (aperçus)."""
    return neu_style(theme, high_contrast, kit)


def is_dark(t: dict[str, str]) -> bool:
    """Vrai si les jetons décrivent une surface sombre."""
    return QColor(t["neu_base"]).lightnessF() < 0.5


def edge_pen(t: dict[str, str], start: QPointF, end: QPointF, width: float = 1.2,
             *, reverse: bool = False) -> QPen:
    """Plume dégradée : lumière en haut à gauche, ombre en bas à droite (ou l'inverse)."""
    light = QColor(t["neu_edge_light"])
    dark = QColor(t["neu_edge_dark"])
    if reverse:
        light, dark = dark, light
    gradient = QLinearGradient(start, end)
    gradient.setColorAt(0.0, light)
    gradient.setColorAt(0.46, QColor(light.red(), light.green(), light.blue(), 110))
    gradient.setColorAt(0.54, QColor(dark.red(), dark.green(), dark.blue(), 110))
    gradient.setColorAt(1.0, dark)
    pen = QPen(QBrush(gradient), width)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    return pen


def paint_shadows(painter: QPainter, rect: QRectF, radius: float, *, t: dict[str, str] | None = None,
                  strength: float = 1.0, offset: float | None = None,
                  blur: float | None = None) -> None:
    """Double ombre douce autour de ``rect`` : ombre bas-droite et lumière haut-gauche."""
    tok = t if t is not None else tokens()
    dark = is_dark(tok)
    limit = min(rect.width(), rect.height()) / 2.0
    r = max(0.0, min(radius, limit))
    off = max(1.0, min(rect.width(), rect.height()) * 0.035) if offset is None else offset
    softness = max(2.0, min(rect.width(), rect.height()) * 0.09) if blur is None else blur
    painter.save()
    painter.setPen(Qt.PenStyle.NoPen)
    shadow = QColor(tok["neu_shadow"])
    shadow.setAlpha(round((205 if dark else 112) * max(0.0, min(1.0, strength))))
    soft_rrect(painter, rect.x(), rect.y(), rect.width(), rect.height(), r, shadow,
               softness, dx=off * 1.4, dy=off * 1.6, layers=9)
    light = QColor(tok["neu_light"])
    light.setAlpha(round((46 if dark else 205) * max(0.0, min(1.0, strength))))
    soft_rrect(painter, rect.x(), rect.y(), rect.width(), rect.height(), r, light,
               softness, dx=-off, dy=-off, layers=8)
    painter.restore()


def _fitted_shadow(band: float) -> tuple[float, float]:
    """Flou et décalage d'ombre qui tiennent dans la marge ``band`` sans rognage.

    L'ombre visible s'étend d'environ ``0.85 * blur`` autour de la forme, plus
    ``1.6 * offset`` vers le bas et la droite (et ``offset`` vers le haut et la gauche
    pour la lumière). On borne donc le flou et le décalage pour que la double ombre
    reste lisible dans la bande réservée autour de la face, sans rognage aux bords.
    """
    usable = max(0.8, band - 1.0)
    softness = max(0.6, usable / 1.55)
    return softness, softness * 0.30


def paint_focus_ring(painter: QPainter, rect: QRectF, radius: float, *,
                     ink: str | QColor) -> None:
    """Anneau de focus clavier commun : 2 pixels, sans fond, dans la couleur donnée."""
    if rect.width() <= 1.0 or rect.height() <= 1.0:
        return
    painter.save()
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setPen(QPen(QColor(ink), 2.0))
    r = max(0.0, min(radius, min(rect.width(), rect.height()) / 2.0))
    painter.drawPath(rounded_path(rect, r))
    painter.restore()


def _paint_inner_shading(painter: QPainter, face: QRectF, path: QPainterPath, *,
                         top_left: QColor, bottom_right: QColor) -> None:
    """Pose deux dégradés diagonaux dans la face : haut-gauche et bas-droite.

    Le premier part de ``top_left`` au coin haut-gauche et s'éteint vers le centre ;
    le second s'allume de ``bottom_right`` vers le coin bas-droite. Le tracé est borné
    à ``path`` pour ne jamais déborder de la face.
    """
    painter.save()
    painter.setClipPath(path)
    first = QLinearGradient(face.topLeft(), face.center())
    first.setColorAt(0.0, top_left)
    first.setColorAt(0.55, QColor(top_left.red(), top_left.green(), top_left.blue(), 0))
    first.setColorAt(1.0, QColor(top_left.red(), top_left.green(), top_left.blue(), 0))
    painter.fillRect(face, QBrush(first))
    second = QLinearGradient(face.center(), face.bottomRight())
    second.setColorAt(0.0, QColor(bottom_right.red(), bottom_right.green(), bottom_right.blue(), 0))
    second.setColorAt(0.55, QColor(bottom_right.red(), bottom_right.green(), bottom_right.blue(), 0))
    second.setColorAt(1.0, bottom_right)
    painter.fillRect(face, QBrush(second))
    painter.restore()


def paint_raised(painter: QPainter, rect: QRectF, radius: float, *, t: dict[str, str] | None = None,
                 band: float | None = None, face: QRectF | None = None, strength: float = 1.0,
                 colors: tuple[str | QColor, str | QColor, str | QColor] | None = None,
                 shadows: bool = True, inner_shade: float = 0.0) -> QRectF:
    """Peint une surface en relief (ombre double, dégradé et biseau) et renvoie sa face.

    ``band`` réserve la marge des ombres autour de la face ; ``face`` permet de fixer
    directement le rectangle de la face (pastille, bouton). ``colors`` remplace le
    dégradé neutre par un triplet (haut, milieu, bas), par exemple pour un aplat d'accent.
    ``inner_shade`` ajoute une lumière en haut à gauche et une ombre en bas à droite à
    l'intérieur de la face (0 : aucune, 1 : pleine) : une surface qui occupe tout son
    widget garde ainsi son relief sans bande d'ombre qui la rétrécirait. Pour une face
    qui occupe déjà tout le rectangle, ``face=rect`` et ``band`` donnent la place des
    ombres externes réservée par le conteneur, comme la notification.
    """
    tok = t if t is not None else tokens()
    if face is None:
        if band is None:
            band = min(6.0, min(rect.width(), rect.height()) * 0.20)
        band = max(0.0, min(band, rect.width() / 2.0 - 0.5, rect.height() / 2.0 - 0.5))
        face = rect.adjusted(band, band, -band, -band)
    else:
        if band is None:
            band = max(1.2, min(4.0, min(face.width(), face.height()) * 0.12))
    limit = min(face.width(), face.height()) / 2.0
    r = max(0.0, min(radius, limit))
    if r <= 0.0 or face.width() <= 0.0 or face.height() <= 0.0:
        return face
    room = max(0.0, min(float(band), rect.width() / 2.0 - 0.5, rect.height() / 2.0 - 0.5))
    if shadows and room >= 0.8:
        blur, offset = _fitted_shadow(room)
        paint_shadows(painter, face, r, t=tok, strength=strength,
                      offset=offset, blur=blur)
    top, mid, bottom = colors if colors is not None else (tok["neu_top"], tok["neu_base"], tok["neu_bottom"])
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    gradient = QLinearGradient(face.topLeft(), face.bottomRight())
    gradient.setColorAt(0.0, QColor(top))
    gradient.setColorAt(0.52, QColor(mid))
    gradient.setColorAt(1.0, QColor(bottom))
    path = rounded_path(face, r)
    painter.fillPath(path, QBrush(gradient))
    shade = max(0.0, min(1.0, inner_shade))
    if shade > 0.004:
        # Relief intérieur : lumière en haut à gauche, ombre en bas à droite, sans
        # dépasser la face pour ne jamais empiéter sur le contenu. Les alphas sont
        # bornés pour que le texte atténué (muted) garde 4,5:1 sur toute la face : en
        # clair, seul l'éclaircissement haut-gauche est franc ; en sombre, seul
        # l'assombrissement bas-droite l'est.
        dark_face = is_dark(tok)
        light_peak = round((9 if dark_face else 78) * shade)
        dark_peak = round((54 if dark_face else 3) * shade)
        _paint_inner_shading(painter, face, path,
                             top_left=QColor(255, 255, 255, light_peak),
                             bottom_right=QColor(0, 0, 0, dark_peak))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setPen(edge_pen(tok, face.topLeft(), face.bottomRight(), 1.15))
    inset = 0.55
    painter.drawPath(rounded_path(face.adjusted(inset, inset, -inset, -inset),
                                  max(0.0, r - inset)))
    painter.restore()
    return face


def paint_inset(painter: QPainter, rect: QRectF, radius: float, *, t: dict[str, str] | None = None,
                strength: float = 1.0,
                colors: tuple[str | QColor, str | QColor, str | QColor] | None = None,
                depth: float = 1.0) -> QRectF:
    """Peint une surface creusée (dégradé inversé, ombre interne, biseau inversé).

    ``depth`` règle la profondeur du creux, de 0 (dégradé presque à plat, ombre légère)
    à 1 (creux complet) : le dégradé se rapproche de ``neu_base`` et l'ombre interne
    s'atténue ; le biseau garde sa finesse. Les grandes surfaces comme les zones de
    dépôt restent à fleur de la carte : un creux complet les ferait paraître plus
    épaisses que leur gabarit. ``colors`` remplace le dégradé, mais ``depth`` continue
    de régler l'ombre interne et le rebond de lumière.
    """
    tok = t if t is not None else tokens()
    dark = is_dark(tok)
    face = rect
    limit = min(face.width(), face.height()) / 2.0
    r = max(0.0, min(radius, limit))
    if r <= 0.0 or face.width() <= 0.0 or face.height() <= 0.0:
        return face
    level = max(0.0, min(1.0, depth))
    if colors is not None:
        top, mid, bottom = colors
    else:
        top = mix(tok["neu_base"], tok["neu_inset_top"], level)
        mid = mix(tok["neu_base"], tok["neu_inset"], level)
        bottom = mix(tok["neu_base"], tok["neu_inset_bottom"], level)
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    gradient = QLinearGradient(face.topLeft(), face.bottomRight())
    gradient.setColorAt(0.0, QColor(top))
    gradient.setColorAt(0.55, QColor(mid))
    gradient.setColorAt(1.0, QColor(bottom))
    path = rounded_path(face, r)
    painter.fillPath(path, QBrush(gradient))
    # Ombre interne en haut à gauche, rebond de lumière en bas à droite.
    step = max(0.0, min(1.0, strength)) * (0.40 + 0.60 * level)
    _paint_inner_shading(painter, face, path,
                         top_left=QColor(0, 0, 0, round((86 if dark else 46) * step)),
                         bottom_right=QColor(255, 255, 255, round((36 if dark else 58) * step)))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setPen(edge_pen(tok, face.topLeft(), face.bottomRight(), 1.15, reverse=True))
    inset = 0.55
    painter.drawPath(rounded_path(face.adjusted(inset, inset, -inset, -inset),
                                  max(0.0, r - inset)))
    painter.restore()
    return face


def paint_filled(painter: QPainter, rect: QRectF, radius: float, fill: QBrush | QColor, *,
                 t: dict[str, str] | None = None, gloss: float = 0.0,
                 alpha: float = 1.0) -> None:
    """Peint une surface levée colorée (bouton plein, capsule) : aplat ou dégradé, biseau doux.

    Contrairement à ``paint_raised``, aucune ombre n'est posée autour : comme les boutons
    pleins du QSS, le relief vient du liseré clair/foncé. ``gloss`` ajoute un léger modelé
    mat (lumière en haut, ombre en bas), sans reflet de verre.
    """
    tok = t if t is not None else tokens()
    if rect.width() < 1.0 or rect.height() < 1.0:
        return
    limit = min(rect.width(), rect.height()) / 2.0
    r = max(0.0, min(radius, limit))
    if r <= 0.0:
        return
    painter.save()
    if alpha < 0.999:
        painter.setOpacity(painter.opacity() * max(0.0, min(1.0, alpha)))
    path = rounded_path(rect, r)
    painter.fillPath(path, fill if isinstance(fill, QBrush) else QBrush(fill))
    if gloss > 0.004:
        painter.save()
        painter.setClipPath(path, Qt.ClipOperation.IntersectClip)
        sheen = QLinearGradient(rect.left(), rect.top(), rect.left(), rect.bottom())
        sheen.setColorAt(0.0, QColor(255, 255, 255, int(30 * gloss)))
        sheen.setColorAt(0.45, QColor(255, 255, 255, 0))
        sheen.setColorAt(1.0, QColor(0, 0, 0, int(22 * gloss)))
        painter.fillRect(rect, QBrush(sheen))
        painter.restore()
    inset = 0.55
    inner = rect.adjusted(inset, inset, -inset, -inset)
    if inner.width() > 1.0 and inner.height() > 1.0:
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(edge_pen(tok, rect.topLeft(), rect.bottomRight(), 1.15))
        painter.drawPath(rounded_path(inner, max(0.0, r - inset)))
    painter.restore()


# ─────────────────────────────────────────────────────────────────────────────
# Sélecteurs segmentés : piste et pouce éclairés à la verticale, bords identiques
# ─────────────────────────────────────────────────────────────────────────────
def _segment_edge(tok: dict[str, str], *, strong: bool) -> QColor:
    """Liseré uniforme d'un sélecteur segmenté (piste ou pouce).

    Le ton est plus sombre que la surface en thème clair et plus clair qu'elle en thème
    sombre : le contour reste lisible sur la piste comme sur le pouce, sur tout le tour.
    """
    if is_dark(tok):
        return mix(tok["neu_edge_light"], tok["neu_base"], 0.25 if strong else 0.42)
    return mix(tok["neu_edge_dark"], tok["neu_base"], 0.05 if strong else 0.15)


def _stroke_segment_edge(painter: QPainter, face: QRectF, r: float, tok: dict[str, str], *,
                         strong: bool, width: float, inset: float) -> None:
    """Trace le liseré d'épaisseur égale d'une piste ou d'un pouce de sélecteur."""
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setPen(QPen(_segment_edge(tok, strong=strong), width, Qt.PenStyle.SolidLine,
                        Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
    painter.drawPath(rounded_path(face.adjusted(inset, inset, -inset, -inset),
                                  max(0.0, r - inset)))


def paint_well(painter: QPainter, rect: QRectF, radius: float, *,
               t: dict[str, str] | None = None) -> QRectF:
    """Piste creusée d'un sélecteur segmenté, de relief symétrique gauche-droite.

    Le dégradé descend du haut vers le bas ; l'ombre longe le haut et la lumière longe
    le bas sur la même épaisseur, et le liseré fait le tour avec une épaisseur égale.
    Les deux extrémités de la capsule ont donc la même hauteur apparente, contrairement
    à ``paint_inset`` dont l'éclairage diagonal épaissit le côté gauche.
    """
    tok = t if t is not None else tokens()
    face = rect
    limit = min(face.width(), face.height()) / 2.0
    r = max(0.0, min(radius, limit))
    if r <= 0.0 or face.width() <= 0.0 or face.height() <= 0.0:
        return face
    dark = is_dark(tok)
    path = rounded_path(face, r)
    mid = mix(tok["neu_base"], tok["neu_inset"], 0.72)
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setPen(Qt.PenStyle.NoPen)
    gradient = QLinearGradient(face.topLeft(), face.bottomLeft())
    gradient.setColorAt(0.0, mix(mid, tok["neu_inset_top"], 0.45))
    gradient.setColorAt(0.5, mid)
    gradient.setColorAt(1.0, mix(mid, tok["neu_inset_bottom"], 0.55))
    painter.fillPath(path, QBrush(gradient))
    # Ombre haute et lumière basse de même épaisseur, identiques sur toute la largeur.
    rim = max(2.4, min(4.2, face.height() * 0.13))
    painter.save()
    painter.setClipPath(path)
    shade = QLinearGradient(face.left(), face.top(), face.left(), face.top() + rim)
    shade.setColorAt(0.0, QColor(0, 0, 0, 96 if dark else 54))
    shade.setColorAt(0.55, QColor(0, 0, 0, 28 if dark else 16))
    shade.setColorAt(1.0, QColor(0, 0, 0, 0))
    painter.fillRect(QRectF(face.left(), face.top(), face.width(), rim), QBrush(shade))
    bounce = QLinearGradient(face.left(), face.bottom(), face.left(), face.bottom() - rim)
    bounce.setColorAt(0.0, QColor(255, 255, 255, 46 if dark else 96))
    bounce.setColorAt(0.55, QColor(255, 255, 255, 18 if dark else 40))
    bounce.setColorAt(1.0, QColor(255, 255, 255, 0))
    painter.fillRect(QRectF(face.left(), face.bottom() - rim, face.width(), rim),
                     QBrush(bounce))
    painter.restore()
    _stroke_segment_edge(painter, face, r, tok, strong=False, width=1.0, inset=0.5)
    painter.restore()
    return face


def paint_pill(painter: QPainter, rect: QRectF, radius: float, *,
               t: dict[str, str] | None = None, band: float = 2.0) -> QRectF:
    """Pouce levé d'un sélecteur segmenté, de relief symétrique gauche-droite.

    ``band`` réserve la marge de l'ombre courte sous la face et du halo au-dessus ; le
    dégradé vertical et le liseré d'épaisseur égale ne dépendent pas du côté.
    """
    tok = t if t is not None else tokens()
    band = max(0.0, min(band, rect.width() / 2.0 - 0.5, rect.height() / 2.0 - 0.5))
    face = rect.adjusted(band, band, -band, -band)
    limit = min(face.width(), face.height()) / 2.0
    r = max(0.0, min(radius, limit))
    if r <= 0.0 or face.width() <= 0.0 or face.height() <= 0.0:
        return face
    dark = is_dark(tok)
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    if band >= 0.8:
        painter.setPen(Qt.PenStyle.NoPen)
        shadow = QColor(tok["neu_shadow"])
        shadow.setAlpha(170 if dark else 92)
        soft_rrect(painter, face.x(), face.y(), face.width(), face.height(), r, shadow,
                   max(1.2, band * 0.75), dx=0.0, dy=max(0.6, band * 0.55), layers=7)
        light = QColor(tok["neu_light"])
        light.setAlpha(36 if dark else 150)
        soft_rrect(painter, face.x(), face.y(), face.width(), face.height(), r, light,
                   max(1.1, band * 0.70), dx=0.0, dy=-max(0.5, band * 0.45), layers=6)
    gradient = QLinearGradient(face.topLeft(), face.bottomLeft())
    gradient.setColorAt(0.0, QColor(tok["neu_top"]))
    gradient.setColorAt(0.52, QColor(tok["neu_base"]))
    gradient.setColorAt(1.0, QColor(tok["neu_bottom"]))
    painter.fillPath(rounded_path(face, r), QBrush(gradient))
    _stroke_segment_edge(painter, face, r, tok, strong=True, width=1.15, inset=0.55)
    painter.restore()
    return face


__all__ = [
    "edge_pen", "is_active", "is_dark", "paint_filled", "paint_focus_ring", "paint_inset",
    "paint_pill", "paint_raised", "paint_shadows", "paint_well", "tokens", "tokens_for",
]
