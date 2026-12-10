"""Police de marque embarquée : face réellement rendue, couverture et licence.

Les caractères sont écrits en échappements pour que la forme précomposée reste celle des
catalogues Qt, même si un éditeur normalise le source en NFD (macOS).
"""
from __future__ import annotations

import os
import xml.etree.ElementTree as ET
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QFont, QFontDatabase, QRawFont

from azimut.core.paths import resource_path
from azimut.ui.fonts import BRAND_FONT_FILE, brand_family, brand_font

FRENCH = ("\u00e9\u00e8\u00ea\u00eb\u00e0\u00e2\u00e7\u00f9\u00fb\u00fc\u00ee\u00ef"
          "\u00f4\u00f6\u0153\u00e6\u20ac\u2019\u00ab\u00bb\u2026")
CYRILLIC = "\u0410\u0437\u0438\u043c\u0443\u0442 \u0406\u0457\u0454\u0491"
WORDMARK = "Azimut AZIMUT 0123456789"


def _missing(raw: QRawFont, text: str) -> list[str]:
    """Caractères sans glyphe (index 0) dans la police donnée."""
    return [ch for ch, index in zip(text, raw.glyphIndexesForString(text), strict=True) if index == 0]


def test_brand_font_is_the_embedded_montserrat(qapp):
    family = brand_family()
    assert family == "Montserrat"
    assert family in QFontDatabase.families()

    font = brand_font(22)
    assert font.family() == "Montserrat"
    assert font.pixelSize() == 22
    assert font.weight() == QFont.Weight.ExtraBold


def test_the_face_actually_rendered_is_montserrat_extrabold(qapp):
    """Qt peut substituer une famille absente : on vérifie la face rendue, pas le nom demandé."""
    raw = QRawFont.fromFont(brand_font(22))
    assert raw.isValid()
    assert raw.familyName() == "Montserrat"
    assert int(raw.weight()) >= int(QFont.Weight.ExtraBold)
    assert _missing(raw, WORDMARK) == []


def test_the_file_covers_the_wordmark_french_and_cyrillic(qapp):
    """Lecture directe du fichier : indépendant des polices installées sur la machine."""
    raw = QRawFont(str(resource_path("fonts", BRAND_FONT_FILE)), 22)
    assert raw.isValid()
    assert _missing(raw, WORDMARK) == []
    assert _missing(raw, FRENCH) == []
    assert _missing(raw, CYRILLIC) == []


def test_font_license_ships_next_to_the_font():
    """OFL 1.1 : la licence doit accompagner le fichier distribué (wheel, PyInstaller)."""
    font_path = resource_path("fonts", BRAND_FONT_FILE)
    license_path = resource_path("fonts", "OFL.txt")
    assert font_path.is_file() and font_path.stat().st_size > 10_000
    assert license_path.is_file()
    text = license_path.read_text(encoding="utf-8")
    assert "SIL OPEN FONT LICENSE Version 1.1" in text
    assert "Montserrat" in text


def test_the_header_wordmark_stays_ascii_in_every_catalog():
    """Le lettrage ne doit jamais être traduit : la police n'a ni grec, ni arabe, ni CJK."""
    catalogs = sorted(Path(resource_path("translations")).glob("*.ts"))
    assert catalogs, "aucun catalogue de traduction"
    seen = 0
    for catalog in catalogs:
        root = ET.parse(catalog).getroot()
        for context in root.iter("context"):
            if context.findtext("name") != "AtlasWindow":
                continue
            for message in context.iter("message"):
                if (message.findtext("source") or "") != "Azimut":
                    continue
                # Une traduction vide (non finie) laisse Qt afficher la source « Azimut ».
                shown = (message.findtext("translation") or "").strip() or "Azimut"
                assert shown == "Azimut", f"{catalog.name} traduit le logotype : {shown!r}"
                seen += 1
    assert seen >= len(catalogs), "catalogue sans entrée AtlasWindow / Azimut"
