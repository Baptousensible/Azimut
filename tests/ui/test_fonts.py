"""Polices embarquées : faces rendues, couverture, licences et politique unique.

Tous les textes de l'interface sont rendus avec des polices libres livrées dans
``azimut/resources/fonts`` (SIL OFL 1.1), renommées « Azimut … » pour que Qt choisisse
toujours le fichier embarqué même si Noto Sans ou Montserrat sont installés. Aucun module
hors de ``azimut.ui.fonts`` ne nomme une famille ; le rapport HTML de Scope garde seulement
``system-ui`` du navigateur.

Les caractères sont écrits en échappements pour que la forme précomposée reste celle des
catalogues Qt, même si un éditeur normalise le source en NFD (macOS).
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import struct
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtGui import QFont, QFontDatabase, QFontMetricsF, QRawFont, QTextLayout
from PySide6.QtWidgets import QLabel

from azimut.core.font_manifest import UPSTREAM_VERSIONS, validate_fonts
from azimut.core.paths import resource_path
from azimut.ui import fonts as font_module
from azimut.ui.fonts import (
    BRAND_FONT_FAMILY,
    BRAND_FONT_FILE,
    FIXED_FONT_FILE,
    FIXED_FONT_FAMILY,
    FONT_LICENSES,
    SCRIPT_FONTS,
    UI_FONT_FAMILY,
    brand_family,
    brand_font,
    fixed_family,
    fixed_font,
    ui_base_font,
    ui_font,
)

FRENCH = ("\u00e9\u00e8\u00ea\u00eb\u00e0\u00e2\u00e7\u00f9\u00fb\u00fc\u00ee\u00ef"
          "\u00f4\u00f6\u0153\u00e6\u20ac\u2019\u00ab\u00bb\u2026")
CYRILLIC = ("\u0410\u0417\u0418\u041c\u0423\u0422 \u0406\u0457\u0454\u0491 "
            "\u0410\u0411\u0412\u0413\u0414\u0415\u0416\u0417\u0418\u0419\u041a\u041b\u041c\u041d\u041e\u041f"
            "\u0420\u0421\u0422\u0423\u0424\u0425\u0426\u0427\u0428\u0429\u042a\u042b\u042c\u042d\u042e\u042f"
            "\u0430\u0431\u0432\u0433\u0434\u0435\u0436\u0437\u0438\u0439\u043a\u043b\u043c\u043d\u043e\u043f"
            "\u0440\u0441\u0442\u0443\u0444\u0445\u0446\u0447\u0448\u0449\u044a\u044b\u044c\u044d\u044e\u044f"
            "\u0401\u0451")
GREEK = ("\u0391\u0392\u0393\u0394\u0395\u0396\u0397\u0398\u0399\u039a\u039b\u039c\u039d\u039e\u039f\u03a0"
         "\u03a1\u03a3\u03a4\u03a5\u03a6\u03a7\u03a8\u03a9\u03b1\u03b2\u03b3\u03b4\u03b5\u03b6\u03b7\u03b8"
         "\u03b9\u03ba\u03bb\u03bc\u03bd\u03be\u03bf\u03c0\u03c1\u03c3\u03c4\u03c5\u03c6\u03c7\u03c8\u03c9"
         "\u03ac\u03ad\u03ae\u03af\u03cc\u03cd\u03ce\u03ca\u03cb\u0390\u03b0")
LATIN_EXTENDED = "\u0219\u021b\u0105\u0142\u0159\u1ebf\u1ed9\u0111\u0110\u0141\u0158"
WORDMARK = "Azimut AZIMUT 0123456789"

PROPRIETARY_FAMILIES = (
    "Segoe UI Variable Display", "Segoe UI", "SF Pro Text", "SF Pro Display", "SF Pro",
    "San Francisco", "Helvetica Neue", "Helvetica", "Arial", "Times New Roman",
    "Courier New", "Menlo", "Monaco", "Consolas", "Calibri", "Tahoma", "Verdana",
)


def _missing(raw: QRawFont, text: str) -> list[str]:
    """Caractères sans glyphe (index 0) dans la police donnée."""
    return [ch for ch, index in zip(text, raw.glyphIndexesForString(text), strict=True) if index == 0]


def _name_string(raw: QRawFont, name_id: int) -> str:
    """Chaîne d'un enregistrement de la table ``name`` d'une police rendue (version, famille…)."""
    data = bytes(raw.fontTable("name"))
    if len(data) < 6:
        return ""
    _fmt, count, stroff = struct.unpack(">HHH", data[:6])
    fallback = ""
    for index in range(count):
        pid, _eid, lid, nid, length, offset = struct.unpack(
            ">HHHHHH", data[6 + index * 12:18 + index * 12])
        if nid != name_id:
            continue
        chunk = data[stroff + offset:stroff + offset + length]
        try:
            text = chunk.decode("utf-16-be") if pid in (0, 3) else chunk.decode("latin-1")
        except UnicodeDecodeError:
            continue
        if pid == 3 and lid == 0x409:
            return text
        if not fallback:
            fallback = text
    return fallback


# ── Marque ───────────────────────────────────────────────────────────────────
def test_brand_font_is_the_embedded_montserrat(qapp):
    family = brand_family()
    assert family == BRAND_FONT_FAMILY == "Azimut Brand"
    assert family in QFontDatabase.families()

    font = brand_font(22)
    assert font.family() == "Azimut Brand"
    assert font.pixelSize() == 22
    assert font.weight() == QFont.Weight.ExtraBold


def test_the_face_actually_rendered_is_the_embedded_brand_face(qapp):
    """Qt peut substituer une famille absente : on vérifie la face rendue et sa version amont."""
    raw = QRawFont.fromFont(brand_font(22))
    assert raw.isValid()
    assert raw.familyName() == "Azimut Brand"
    assert int(raw.weight()) >= int(QFont.Weight.ExtraBold)
    assert _name_string(raw, 5).startswith(UPSTREAM_VERSIONS[BRAND_FONT_FILE])
    assert _missing(raw, WORDMARK) == []


def test_the_file_covers_the_wordmark_french_and_cyrillic(qapp):
    """Lecture directe du fichier : indépendant des polices installées sur la machine."""
    raw = QRawFont(str(resource_path("fonts", BRAND_FONT_FILE)), 22)
    assert raw.isValid()
    assert _missing(raw, WORDMARK) == []
    assert _missing(raw, FRENCH) == []
    assert _missing(raw, CYRILLIC) == []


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


# ── Fichiers, manifeste et licences ──────────────────────────────────────────
def test_every_shipped_font_file_is_declared_with_its_license():
    shipped = {p.name for p in resource_path("fonts").glob("*.ttf")}
    licences = {p.name for p in resource_path("fonts").glob("*.txt")}
    assert shipped == set(FONT_LICENSES)
    assert licences == set(FONT_LICENSES.values())
    assert set(UPSTREAM_VERSIONS) == set(FONT_LICENSES)


def test_manifest_validation_accepts_the_shipped_fonts():
    assert validate_fonts(resource_path("fonts")) == []
    assert {filename for filename, _family in SCRIPT_FONTS} <= set(FONT_LICENSES)


def test_documented_hashes_match_the_shipped_fonts_and_licenses():
    doc = (Path(__file__).resolve().parents[2] / "COMPATIBILITE.md").read_text(encoding="utf-8")
    names = set(FONT_LICENSES) | set(FONT_LICENSES.values())
    for name in sorted(names):
        data = resource_path("fonts", name).read_bytes()
        if name.endswith(".txt"):
            # Git checkout peut convertir les fins de ligne des licences en CRLF (Windows).
            data = data.replace(b"\r\n", b"\n")
        digest = hashlib.sha256(data).hexdigest()
        assert re.search(rf"^{re.escape(name)}\s+{digest}$", doc, re.MULTILINE), name


def test_manifest_validation_rejects_a_truncated_font_and_missing_license(tmp_path):
    fonts = tmp_path / "fonts"
    shutil.copytree(resource_path("fonts"), fonts)
    (fonts / BRAND_FONT_FILE).write_bytes(b"not a font")
    (fonts / "OFL-NotoSans.txt").unlink()

    errors = validate_fonts(fonts)
    assert any("police invalide ou tronquée" in error and BRAND_FONT_FILE in error
               for error in errors)
    assert any("licence manquante" in error and "OFL-NotoSans.txt" in error
               for error in errors)


@pytest.mark.parametrize(("filename", "license_name"), sorted(FONT_LICENSES.items()))
def test_every_embedded_font_is_a_valid_ttf_with_an_ofl_license(filename, license_name):
    path = resource_path("fonts", filename)
    license_path = resource_path("fonts", license_name)
    assert path.is_file() and path.stat().st_size > 10_000
    assert path.read_bytes()[:4] in (b"\x00\x01\x00\x00", b"OTTO", b"true", b"ttcf")
    assert license_path.is_file()
    text = license_path.read_text(encoding="utf-8")
    assert "SIL OPEN FONT LICENSE Version 1.1" in text
    assert "Copyright" in text


# ── Azimut Sans (Noto Sans renommé) : interface ──────────────────────────────
@pytest.mark.parametrize(("filename", "style_name"), [
    ("AzimutSans-Regular.ttf", "Regular"),
    ("AzimutSans-Medium.ttf", "Medium"),
    ("AzimutSans-SemiBold.ttf", "SemiBold"),
    ("AzimutSans-Bold.ttf", "Bold"),
])
def test_azimut_sans_files_cover_the_european_catalogs(qapp, filename, style_name):
    raw = QRawFont(str(resource_path("fonts", filename)), 22)
    assert raw.isValid()
    # Noms canoniques lus dans la table name : QRawFont sur fichier direct expose les
    # noms hérités (legacy) sous Windows DirectWrite, pas la famille typographique.
    assert _name_string(raw, 16) == UI_FONT_FAMILY == "Azimut Sans"
    assert _name_string(raw, 17) == style_name
    assert _name_string(raw, 1) in {UI_FONT_FAMILY, f"{UI_FONT_FAMILY} {style_name}"}
    assert _name_string(raw, 2) in {"Regular", "Bold"}
    assert _name_string(raw, 5).startswith(UPSTREAM_VERSIONS[filename])
    # STAT est retirée des Azimut Sans : DirectWrite dérive sinon « Thin Condensed ».
    assert bytes(raw.fontTable("STAT")) == b""
    for text in (WORDMARK, FRENCH, GREEK, CYRILLIC, LATIN_EXTENDED):
        assert _missing(raw, text) == [], filename


def test_ui_font_uses_embedded_azimut_sans_and_its_fallbacks(qapp):
    font = ui_font()
    assert font.family() == UI_FONT_FAMILY == "Azimut Sans"
    families = list(font.families())
    assert families[0] == UI_FONT_FAMILY
    for name in ("Azimut Sans Arabic", "Azimut Sans Hebrew", "Azimut Sans Devanagari"):
        assert name in families
    assert font.styleHint() == QFont.StyleHint.SansSerif


def test_ui_font_resolves_each_embedded_weight_from_the_bundled_file(qapp):
    """La version amont rendue prouve que le fichier embarqué gagne sur une Noto système."""
    version = UPSTREAM_VERSIONS["AzimutSans-Regular.ttf"]
    for weight, expected, style in ((QFont.Weight.Normal, 400, "Regular"),
                                    (QFont.Weight.Medium, 500, "Medium"),
                                    (QFont.Weight.DemiBold, 600, "SemiBold"),
                                    (QFont.Weight.Bold, 700, "Bold")):
        raw = QRawFont.fromFont(ui_font(weight=weight))
        assert raw.isValid()
        assert raw.familyName() == UI_FONT_FAMILY
        assert int(raw.weight()) == expected
        assert raw.styleName() == style
        assert _name_string(raw, 5).startswith(version)


# ── Écritures non latines embarquées ─────────────────────────────────────────
@pytest.mark.parametrize(("filename", "family", "sample"), [
    ("AzimutSansArabic-Regular.ttf", "Azimut Sans Arabic",
     "\u0627\u0644\u0633\u0645\u062a \u0639\u0631\u0628\u064a"),
    ("AzimutSansHebrew-Regular.ttf", "Azimut Sans Hebrew",
     "\u05d0\u05d6\u05d9\u05de\u05d5\u05d8 \u05e9\u05dc\u05d5\u05dd"),
    ("AzimutSansDevanagari-Regular.ttf", "Azimut Sans Devanagari",
     "\u090f\u091c\u093c\u093f\u092e\u0941\u091f \u0928\u092e\u0938\u094d\u0924\u0947"),
])
def test_embedded_script_fonts_cover_their_script(qapp, filename, family, sample):
    raw = QRawFont(str(resource_path("fonts", filename)), 22)
    assert raw.isValid()
    assert raw.familyName() == family
    assert _name_string(raw, 5).startswith(UPSTREAM_VERSIONS[filename])
    assert _missing(raw, sample) == []
    assert family in QFontDatabase.families()


@pytest.mark.parametrize(("text", "expected_family"), [
    ("\u0627\u0644\u0633\u0645\u062a", "Azimut Sans Arabic"),
    ("\u05d0\u05d6\u05d9\u05de\u05d5\u05d8", "Azimut Sans Hebrew"),
    ("\u090f\u091c\u093c\u093f\u092e\u0941\u091f", "Azimut Sans Devanagari"),
])
def test_ui_font_falls_back_to_the_embedded_script_faces(qapp, text, expected_family):
    layout = QTextLayout(text, ui_font(point_size=14))
    layout.beginLayout()
    line = layout.createLine()
    assert line.isValid()
    line.setLineWidth(1000)
    layout.endLayout()
    families = {run.rawFont().familyName() for run in layout.glyphRuns()}
    assert expected_family in families


# ── Chasse fixe ──────────────────────────────────────────────────────────────
@pytest.mark.parametrize(("name", "make_font"), [
    ("ui-regular", lambda: ui_font(point_size=14)),
    ("ui-medium", lambda: ui_font(point_size=14, weight=QFont.Weight.Medium)),
    ("brand", lambda: brand_font(24)),
    ("fixed", lambda: fixed_font(point_size=12)),
])
def test_windows_requests_symmetric_unhinted_rendering(qapp, monkeypatch, name, make_font):
    """Sous Windows, DirectWrite doit lisser les polices non hintées sans les casser."""
    monkeypatch.setattr(font_module, "_IS_WINDOWS", True)
    font = make_font()
    assert font.hintingPreference() == QFont.HintingPreference.PreferNoHinting, name
    assert QRawFont.fromFont(font).isValid(), name


def test_windows_base_font_and_stylesheet_keep_no_hinting(qapp, monkeypatch):
    monkeypatch.setattr(font_module, "_IS_WINDOWS", True)
    base = ui_base_font(QFont(qapp.font()))
    assert base.hintingPreference() == QFont.HintingPreference.PreferNoHinting
    label = QLabel("Titre")
    label.setFont(ui_font(point_size=9, weight=QFont.Weight.Medium))
    label.setStyleSheet("QLabel { font-weight: 600; }")
    label.ensurePolished()
    styled = label.font()
    assert styled.hintingPreference() == QFont.HintingPreference.PreferNoHinting
    assert int(styled.weight()) == 600
    assert styled.families()[0] == UI_FONT_FAMILY
    assert int(QRawFont.fromFont(styled).weight()) == 600


def test_other_platforms_keep_the_system_hinting(qapp, monkeypatch):
    monkeypatch.setattr(font_module, "_IS_WINDOWS", False)
    # Un test précédent a pu appliquer le thème (donc le hinting Windows) à la police
    # de l'application : repartir d'une police système par défaut pour simuler une
    # autre plateforme, puis rendre la police initiale.
    original = QFont(qapp.font())
    system_font = QFont(original)
    system_font.setHintingPreference(QFont.HintingPreference.PreferDefaultHinting)
    qapp.setFont(system_font)
    try:
        for font in (ui_font(point_size=14), ui_base_font(QFont(qapp.font())),
                     brand_font(24), fixed_font(point_size=12)):
            assert font.hintingPreference() == QFont.HintingPreference.PreferDefaultHinting
    finally:
        qapp.setFont(original)


def test_fixed_font_is_embedded_azimut_mono(qapp):
    assert fixed_family() == FIXED_FONT_FAMILY == "Azimut Mono"
    font = fixed_font(point_size=11)
    assert font.family() == FIXED_FONT_FAMILY
    assert font.pointSizeF() == pytest.approx(11.0)
    assert font.styleHint() == QFont.StyleHint.Monospace
    assert font.fixedPitch()
    raw = QRawFont.fromFont(font)
    assert raw.isValid()
    assert raw.familyName() == FIXED_FONT_FAMILY
    assert _name_string(raw, 5).startswith(UPSTREAM_VERSIONS[FIXED_FONT_FILE])
    assert _missing(raw, WORDMARK + " " + FRENCH) == []
    metrics = QFontMetricsF(font)
    assert metrics.horizontalAdvance("i") == pytest.approx(metrics.horizontalAdvance("W"), abs=0.01)


# ── Dimensions et replis ─────────────────────────────────────────────────────
def test_ui_and_fixed_fonts_follow_the_application_font_size(qapp):
    original = QFont(qapp.font())
    try:
        zoomed = QFont(original)
        zoomed.setPointSizeF(15.5)
        qapp.setFont(zoomed)
        assert ui_font().pointSizeF() == pytest.approx(15.5)
        assert ui_font().family() == UI_FONT_FAMILY
        assert fixed_font().pointSizeF() == pytest.approx(15.5)
        assert fixed_font().family() == FIXED_FONT_FAMILY
    finally:
        qapp.setFont(original)
    assert ui_font(point_size=12.0).pointSizeF() == pytest.approx(12.0)
    assert ui_font(pixel_size=18).pixelSize() == 18
    assert fixed_font(pixel_size=14).pixelSize() == 14
    assert ui_font(weight=450).weight() == 450       # Qt 6 conserve les poids intermédiaires


def test_missing_bundled_fonts_fall_back_to_the_system_without_crashing(qapp, monkeypatch):
    """Un dossier de polices incomplet ne bloque pas l'application : repli sur le système."""
    fallback = font_module._LoadedFonts(None, None, None, ())
    with monkeypatch.context() as patch:
        patch.setattr(font_module, "_loaded", lambda: fallback)
        system_ui = QFont(qapp.font()).family()
        assert font_module.ui_family() == system_ui
        assert font_module.ui_families()[0] == system_ui
        assert font_module.ui_font().family() == system_ui
        assert font_module.brand_family() == BRAND_FONT_FAMILY
        assert font_module.brand_font(18).family() == BRAND_FONT_FAMILY
        system_fixed = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont).family()
        assert font_module.fixed_family() == system_fixed
        assert font_module.fixed_font().family() == system_fixed


def test_register_file_returns_none_when_the_file_is_missing(monkeypatch):
    monkeypatch.setattr(font_module, "resource_path",
                        lambda *parts: Path("/nonexistent/azimut/fonts") / Path(*parts))
    assert font_module._register_file(FIXED_FONT_FILE, FIXED_FONT_FAMILY) is None


# ── Politique : aucune police propriétaire, un seul module décide ────────────
def test_no_proprietary_font_family_is_named_in_the_code():
    root = Path(__file__).resolve().parents[2] / "azimut"
    offenders: list[str] = []
    for path in sorted(root.rglob("*.py")):
        text = path.read_text(encoding="utf-8", errors="replace")
        for name in PROPRIETARY_FAMILIES:
            if re.search(rf"(?<![A-Za-z]){re.escape(name)}(?![A-Za-z])", text, re.IGNORECASE):
                offenders.append(f"{path.relative_to(root)} : {name}")
    assert offenders == []


def test_only_the_fonts_module_manages_font_families():
    root = Path(__file__).resolve().parents[2] / "azimut"
    fonts_module = root / "ui" / "fonts.py"
    manifest_module = root / "core" / "font_manifest.py"
    offenders: list[str] = []
    pattern = re.compile(r"\.setFamily(?:ies)?\(|QFontDatabase\.systemFont\(")
    css_ok = re.compile(r"font-family\s*:\s*system-ui\s*,\s*sans-serif\s*;")
    for path in sorted(root.rglob("*.py")):
        if path in (fonts_module, manifest_module):
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if pattern.search(text):
            offenders.append(str(path.relative_to(root)))
        for number, line in enumerate(text.splitlines(), 1):
            if "font-family" in line and not css_ok.search(line):
                offenders.append(f"{path.relative_to(root)}:{number} : {line.strip()}")
    assert offenders == []


def test_packaging_scripts_share_the_font_manifest():
    root = Path(__file__).resolve().parents[2]
    spec = (root / "packaging" / "azimut.spec").read_text(encoding="utf-8")
    build = (root / "packaging" / "build.py").read_text(encoding="utf-8")
    assert "from azimut.core.font_manifest import FONT_LICENSES, validate_fonts" in spec
    assert "validate_fonts(FONT_DIR)" in spec
    assert "from azimut.core.font_manifest import FONT_LICENSES, validate_fonts" in build
    assert "validate_fonts(folder)" in build


def test_fonts_are_declared_in_package_data():
    root = Path(__file__).resolve().parents[2]
    patterns = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["tool"][
        "setuptools"]["package-data"]["azimut"]
    assert "resources/fonts/*.ttf" in patterns
    assert "resources/fonts/*.txt" in patterns
