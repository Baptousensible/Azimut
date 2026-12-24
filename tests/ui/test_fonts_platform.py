"""Validation multiplateforme de la pile de polices Azimut.

Exécuté sur Linux, Windows et macOS en CI, ce module vérifie que les familles renommées
sont celles réellement rendues, que les écritures absentes d'Azimut Sans basculent sur
les polices embarquées, que le CJK utilise le repli système hors Linux et que le rendu
réel produit des pixels pour chaque face. Un rapport JSON est écrit quand la variable
``AZIMUT_FONT_REPORT`` est définie.

Les caractères non latins sont écrits en échappements pour rester identiques même si un
éditeur normalise le source en NFD (macOS).
"""
from __future__ import annotations

import json
import os
import platform
import struct
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QRectF, Qt, qVersion
from PySide6.QtGui import (
    QFont,
    QFontDatabase,
    QFontMetricsF,
    QGuiApplication,
    QImage,
    QPainter,
    QRawFont,
    QTextLayout,
)

from azimut.core.font_manifest import UPSTREAM_VERSIONS
from azimut.ui import fonts as font_module
from azimut.ui.fonts import (
    BRAND_FONT_FAMILY,
    BRAND_FONT_FILE,
    FIXED_FONT_FAMILY,
    FIXED_FONT_FILE,
    SCRIPT_FONTS,
    UI_FONT_FAMILY,
    brand_font,
    fixed_font,
    ui_font,
)

WORDMARK = "Azimut AZIMUT 0123456789"
LATIN = (WORDMARK + " " + "\u00e9\u00e8\u00ea\u00eb\u00e0\u00e2\u00e7\u00f9\u00fb\u00fc"
         "\u00ee\u00ef\u00f4\u00f6\u0153\u00e6\u20ac\u2019\u00ab\u00bb\u2026")
FRENCH = ("\u00e9\u00e8\u00ea\u00eb\u00e0\u00e2\u00e7\u00f9\u00fb\u00fc\u00ee\u00ef"
          "\u00f4\u00f6\u0153\u00e6\u20ac\u2019\u00ab\u00bb\u2026")

# (fichier TTF, famille attendue, texte d'essai)
SCRIPT_SAMPLES = (
    ("AzimutSansArabic-Regular.ttf", "Azimut Sans Arabic",
     "\u0627\u0644\u0633\u0645\u062a \u0639\u0631\u0628\u064a"),
    ("AzimutSansHebrew-Regular.ttf", "Azimut Sans Hebrew",
     "\u05d0\u05d6\u05d9\u05de\u05d5\u05d8 \u05e9\u05dc\u05d5\u05dd"),
    ("AzimutSansDevanagari-Regular.ttf", "Azimut Sans Devanagari",
     "\u090f\u091c\u093c\u093f\u092e\u0941\u091f \u0928\u092e\u0938\u094d\u0924\u0947"),
)

CJK_SAMPLES = (
    ("zh-Hans", "\u65b9\u4f4d\u89d2"),
    ("zh-Hant", "\u65b9\u4f4d\u89d2\u5ea6"),
    ("ja", "\u65b9\u4f4d\u89d2\u5ea6"),
    ("ko", "\ubc29\uc704\uac01"),
)

# (nom, construction du QFont, famille, fichier TTF, poids attendu)
BUNDLED_FACES = (
    ("brand", lambda: brand_font(24), BRAND_FONT_FAMILY, BRAND_FONT_FILE, 800),
    ("ui-regular", lambda: ui_font(point_size=16, weight=QFont.Weight.Normal),
     UI_FONT_FAMILY, "AzimutSans-Regular.ttf", 400),
    ("ui-medium", lambda: ui_font(point_size=16, weight=QFont.Weight.Medium),
     UI_FONT_FAMILY, "AzimutSans-Medium.ttf", 500),
    ("ui-semibold", lambda: ui_font(point_size=16, weight=QFont.Weight.DemiBold),
     UI_FONT_FAMILY, "AzimutSans-SemiBold.ttf", 600),
    ("ui-bold", lambda: ui_font(point_size=16, weight=QFont.Weight.Bold),
     UI_FONT_FAMILY, "AzimutSans-Bold.ttf", 700),
    ("fixed", lambda: fixed_font(point_size=12), FIXED_FONT_FAMILY, FIXED_FONT_FILE, 400),
)

EMBEDDED_FAMILIES = frozenset(
    {BRAND_FONT_FAMILY, UI_FONT_FAMILY, FIXED_FONT_FAMILY}
    | {family for _filename, family in SCRIPT_FONTS}
)


def _name_string(raw: QRawFont, name_id: int) -> str:
    """Chaîne d'un enregistrement de la table ``name`` d'une police rendue."""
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


def _layout_runs(text: str, font: QFont) -> list[dict[str, object]]:
    """Exécute une mise en page Qt réelle et décrit chaque groupe de glyphes rendu."""
    layout = QTextLayout(text, font)
    layout.beginLayout()
    line = layout.createLine()
    assert line.isValid()
    line.setLineWidth(4000)
    layout.endLayout()
    runs: list[dict[str, object]] = []
    for run in layout.glyphRuns():
        raw = run.rawFont()
        indexes = [int(index) for index in run.glyphIndexes()]
        runs.append({
            "family": raw.familyName(),
            "style": raw.styleName(),
            "version": _name_string(raw, 5),
            "weight": int(raw.weight()),
            "valid": raw.isValid(),
            "glyphs": len(indexes),
            "zero_glyphs": sum(1 for index in indexes if index == 0),
        })
    return runs


def _render_pixels(text: str, font: QFont, width: int = 360, height: int = 72) -> int:
    """Dessine le texte dans une QImage et compte les pixels opaques produits."""
    image = QImage(width, height, QImage.Format.Format_RGBA8888)
    image.fill(0)
    painter = QPainter(image)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        painter.setFont(font)
        painter.setPen(Qt.GlobalColor.white)
        painter.drawText(
            QRectF(4, 4, width - 8, height - 8),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            text,
        )
    finally:
        painter.end()
    # RGBA8888 : octet d'alpha en position 3 de chaque pixel, quel que soit l'endianness.
    alpha = bytes(image.constBits())[3::4]
    return sum(1 for value in alpha if value)


def _face_description(make_font, family: str, filename: str, expected_weight: int) -> dict[str, object]:
    font = make_font()
    raw = QRawFont.fromFont(font)
    version = _name_string(raw, 5)
    return {
        "family_expected": family,
        "filename": filename,
        "family_raw": raw.familyName(),
        "style_raw": raw.styleName(),
        "version_raw": version,
        "version_expected": UPSTREAM_VERSIONS[filename],
        "weight_raw": int(raw.weight()),
        "weight_expected": expected_weight,
        "hinting": font.hintingPreference().name,
        "valid": raw.isValid(),
        "pixels": _render_pixels(LATIN if filename != BRAND_FONT_FILE else WORDMARK, font),
        "advance": QFontMetricsF(font).horizontalAdvance(LATIN),
    }


def _script_fallback_description(filename: str, family: str, sample: str) -> dict[str, object]:
    runs = _layout_runs(sample, ui_font(point_size=18))
    expected_script_version = UPSTREAM_VERSIONS[filename]
    ui_version = UPSTREAM_VERSIONS["AzimutSans-Regular.ttf"]
    families = sorted({str(run["family"]) for run in runs})
    versions_ok = all(
        str(run["version"]).startswith(
            expected_script_version if run["family"] == family else ui_version)
        and run["family"] in {family, UI_FONT_FAMILY}
        for run in runs
    )
    return {
        "expected_family": family,
        "file": filename,
        "runs": runs,
        "families": families,
        "versions_ok": versions_ok,
        "embedded_family_used": family in families,
        "zero_glyphs": sum(int(run["zero_glyphs"]) for run in runs),
        "pixels": _render_pixels(sample, ui_font(point_size=18)),
    }


def _script_problems(script: dict[str, object]) -> list[str]:
    problems: list[str] = []
    if not script["embedded_family_used"] or not script["versions_ok"]:
        problems.append(f"repli d'écriture incorrect ({script['families']})")
    if int(script["zero_glyphs"]) != 0:
        problems.append("glyphes manquants")
    if int(script["pixels"]) <= 0:
        problems.append("rendu vide")
    return problems


def _face_problems(face: dict[str, object], *, brand: bool = False) -> list[str]:
    problems: list[str] = []
    if not face["valid"]:
        problems.append("QRawFont invalide")
    if face["family_raw"] != face["family_expected"]:
        problems.append(f"famille rendue {face['family_raw']!r}")
    if not str(face["version_raw"]).startswith(str(face["version_expected"])):
        problems.append(f"version rendue {face['version_raw']!r}")
    weight_ok = (int(face["weight_raw"]) >= int(face["weight_expected"]) if brand
                 else int(face["weight_raw"]) == int(face["weight_expected"]))
    if not weight_ok:
        problems.append(f"poids rendu {face['weight_raw']!r}")
    if int(face["pixels"]) <= 0:
        problems.append("rendu vide")
    return problems


def _cjk_description(language: str, sample: str) -> dict[str, object]:
    runs = _layout_runs(sample, ui_font(point_size=18))
    pixels = _render_pixels(sample, ui_font(point_size=18))
    ok = (bool(runs) and pixels > 0
          and all(run["valid"] and run["zero_glyphs"] == 0 for run in runs))
    return {
        "language": language,
        "sample": sample,
        "runs": runs,
        "families": sorted({str(run["family"]) for run in runs}),
        "pixels": pixels,
        "ok": ok,
    }


def _cjk_requirement() -> tuple[bool, str]:
    """Le repli CJK système est obligatoire sur un bureau Qt natif Windows/macOS.

    Les plugins ``offscreen``/``minimal`` de Windows n'énumèrent aucune police système :
    l'absence de repli y est un manque du plugin de test, pas de l'application. On exige
    donc le repli seulement quand Qt utilise DirectWrite/CoreText avec une base système.
    """
    ui_font()
    if QGuiApplication.instance() is None:
        return False, "aucune QGuiApplication"
    platform_name = QGuiApplication.platformName()
    if platform_name not in ("windows", "cocoa"):
        return False, f"plateforme Qt {platform_name!r} sans base de polices système garantie"
    if not (set(QFontDatabase.families()) - EMBEDDED_FAMILIES):
        return False, "aucune police système énumérée"
    return True, ""


def _build_report() -> dict[str, object]:
    faces = {
        name: _face_description(make_font, family, filename, weight)
        for name, make_font, family, filename, weight in BUNDLED_FACES
    }
    scripts = {
        filename: _script_fallback_description(filename, family, sample)
        for filename, family, sample in SCRIPT_SAMPLES
    }
    cjk_required, cjk_reason = _cjk_requirement()
    cjk = {
        "required": cjk_required,
        "reason": cjk_reason,
        "results": [_cjk_description(language, sample) for language, sample in CJK_SAMPLES],
    }
    failures: list[str] = []
    for name, face in faces.items():
        failures.extend(f"{name}: {problem}" for problem in _face_problems(face, brand=name == "brand"))
    for name, script in scripts.items():
        failures.extend(f"{name}: {problem}" for problem in _script_problems(script))
    if cjk_required:
        for result in cjk["results"]:
            if not result["ok"]:
                failures.append(f"CJK {result['language']}: repli système absent")
    return {
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "python": sys.version.split()[0],
            "qt": qVersion(),
            "qpa": QGuiApplication.platformName()
            if QGuiApplication.instance() is not None else "",
        },
        "embedded_families": sorted(EMBEDDED_FAMILIES),
        "registered_families": sorted(QFontDatabase.families()),
        "faces": faces,
        "script_fallbacks": scripts,
        "cjk": cjk,
        "failures": failures,
    }


# ── Familles et faces embarquées ─────────────────────────────────────────────
def test_platform_bundled_families_are_registered(qapp):
    # Le premier appel charge les TTF pour le processus ; QFontDatabase les expose ensuite.
    ui_font()
    brand_font(12)
    fixed_font()
    families = set(QFontDatabase.families())
    missing = sorted(EMBEDDED_FAMILIES - families)
    assert missing == [], f"familles embarquées non enregistrées : {missing}"
    assert ui_font().families()[0] == UI_FONT_FAMILY


def test_platform_rendered_faces_come_from_bundled_files(qapp):
    for name, make_font, family, filename, expected_weight in BUNDLED_FACES:
        face = _face_description(make_font, family, filename, expected_weight)
        problems = _face_problems(face, brand=name == "brand")
        assert problems == [], (name, problems)


def test_platform_windows_rendering_uses_no_hinting(qapp):
    """Hors Windows, le hinting reste celui du système ; sous Windows, il est explicitement nul.

    Qt 6.12 / DirectWrite abîme les traits des graisses moyennes et grasses des polices non
    hintées (Azimut Sans) avec son rendu asymétrique ; PreferNoHinting force le lissage
    symétrique. macOS l'ignore (CoreText ne hinte pas), Linux garde son réglage.
    """
    expected = (QFont.HintingPreference.PreferNoHinting if sys.platform == "win32"
                else QFont.HintingPreference.PreferDefaultHinting)
    for font in (ui_font(point_size=16, weight=QFont.Weight.Medium),
                 brand_font(24), fixed_font(point_size=12)):
        assert font.hintingPreference() == expected


def test_platform_each_bundled_face_rasterizes(qapp):
    for name, make_font, _family, filename, _weight in BUNDLED_FACES:
        font = make_font()
        text = WORDMARK if filename == BRAND_FONT_FILE else LATIN
        assert QFontMetricsF(font).horizontalAdvance(text) > 0, name
        assert _render_pixels(text, font) > 0, f"rendu vide pour {name}"
    assert _render_pixels(FRENCH, ui_font(point_size=18)) > 0


# ── Replis embarqués pour les écritures non latines ──────────────────────────
@pytest.mark.parametrize(("filename", "family", "sample"), SCRIPT_SAMPLES)
def test_platform_script_fallbacks_use_embedded_faces_and_render(qapp, filename, family, sample):
    layout = QTextLayout(sample, ui_font(point_size=18))
    layout.beginLayout()
    line = layout.createLine()
    assert line.isValid()
    line.setLineWidth(2000)
    layout.endLayout()
    runs = layout.glyphRuns()
    assert runs, f"aucun glyphe rendu pour {family}"
    families = {run.rawFont().familyName() for run in runs}
    assert family in families, (family, families)
    allowed = {family, UI_FONT_FAMILY}
    assert families <= allowed, (family, families)
    expected_script = UPSTREAM_VERSIONS[filename]
    expected_ui = UPSTREAM_VERSIONS["AzimutSans-Regular.ttf"]
    for run in runs:
        raw = run.rawFont()
        version = _name_string(raw, 5)
        if raw.familyName() == family:
            assert version.startswith(expected_script), (family, version)
        else:
            assert version.startswith(expected_ui), (raw.familyName(), version)
        assert all(index != 0 for index in run.glyphIndexes()), (family, "glyphe .notdef")
    assert _render_pixels(sample, ui_font(point_size=18)) > 0, family


# ── Repli CJK servi par le système ───────────────────────────────────────────
def test_platform_cjk_fallback_uses_system_font(qapp):
    required, reason = _cjk_requirement()
    results = [_cjk_description(language, sample) for language, sample in CJK_SAMPLES]
    if not required and not all(result["ok"] for result in results):
        unavailable = [result["language"] for result in results if not result["ok"]]
        pytest.skip(f"repli CJK non applicable ({reason}) : {unavailable}")
    failures = [result for result in results if not result["ok"]]
    assert failures == [], f"repli CJK système absent : {failures}"
    for result in results:
        families = set(result["families"])
        assert families, result["language"]
        assert not (families <= EMBEDDED_FAMILIES), (result["language"], families)


# ── Repli ultime : polices embarquées absentes ───────────────────────────────
def test_platform_missing_bundles_fall_back_to_system_rendering(qapp, monkeypatch):
    fallback = font_module._LoadedFonts(None, None, None, ())
    with monkeypatch.context() as patch:
        patch.setattr(font_module, "_loaded", lambda: fallback)
        system_ui = font_module.ui_family()
        assert system_ui == QFont(qapp.font()).family()
        assert font_module.ui_font(point_size=16).family() == system_ui
        assert font_module.brand_family() == BRAND_FONT_FAMILY
        assert font_module.fixed_family()
        assert _render_pixels(LATIN, font_module.ui_font(point_size=16)) > 0
        assert _render_pixels(WORDMARK, font_module.brand_font(24)) > 0
        assert _render_pixels(LATIN, font_module.fixed_font(point_size=12)) > 0
        for _filename, _family, sample in SCRIPT_SAMPLES:
            assert _render_pixels(sample, font_module.ui_font(point_size=16)) > 0, sample


# ── Rapport JSON pour la CI ──────────────────────────────────────────────────
def test_platform_validation_report(qapp, tmp_path):
    report = _build_report()
    destination = os.environ.get("AZIMUT_FONT_REPORT")
    if destination:
        path = Path(destination)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    else:
        (tmp_path / "fonts-report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    assert report["failures"] == [], report["failures"]
    assert report["platform"]["qpa"]
    assert report["platform"]["qt"]
