"""Manifeste des polices embarquées d'Azimut (stdlib uniquement).

Partagé par le runtime (``azimut.ui.fonts``), les tests et les scripts de construction
(``packaging/azimut.spec``, ``packaging/build.py``) : une seule liste fait foi.

Les TTF sont des dérivés renommés de fichiers amont sous SIL OFL 1.1 (sans *Reserved Font
Name*) : seuls les noms internes de famille et de style changent, les glyphes, les métriques,
les versions et ``fsType`` restent ceux de l'amont. Le renommage garantit que Qt rend toujours
le fichier embarqué, même si une police Noto ou Montserrat est installée sur le système.
"""
from __future__ import annotations

from pathlib import Path

BRAND_FONT_FAMILY = "Azimut Brand"
BRAND_FONT_FILE = "AzimutBrand-ExtraBold.ttf"

UI_FONT_FAMILY = "Azimut Sans"
UI_FONT_FILES = (
    "AzimutSans-Regular.ttf",
    "AzimutSans-Medium.ttf",
    "AzimutSans-SemiBold.ttf",
    "AzimutSans-Bold.ttf",
)

FIXED_FONT_FAMILY = "Azimut Mono"
FIXED_FONT_FILE = "AzimutMono-Regular.ttf"

# (fichier TTF, famille attendue)
SCRIPT_FONTS = (
    ("AzimutSansArabic-Regular.ttf", "Azimut Sans Arabic"),
    ("AzimutSansHebrew-Regular.ttf", "Azimut Sans Hebrew"),
    ("AzimutSansDevanagari-Regular.ttf", "Azimut Sans Devanagari"),
)

#: Fichier TTF -> licence OFL qui doit l'accompagner (garde-fous et tests).
FONT_LICENSES = {
    BRAND_FONT_FILE: "OFL.txt",
    "AzimutSans-Regular.ttf": "OFL-NotoSans.txt",
    "AzimutSans-Medium.ttf": "OFL-NotoSans.txt",
    "AzimutSans-SemiBold.ttf": "OFL-NotoSans.txt",
    "AzimutSans-Bold.ttf": "OFL-NotoSans.txt",
    FIXED_FONT_FILE: "OFL-NotoSansMono.txt",
    "AzimutSansArabic-Regular.ttf": "OFL-NotoSansArabic.txt",
    "AzimutSansHebrew-Regular.ttf": "OFL-NotoSansHebrew.txt",
    "AzimutSansDevanagari-Regular.ttf": "OFL-NotoSansDevanagari.txt",
}

#: Version amont conservée dans la table de noms (ID 5) de chaque fichier renommé.
UPSTREAM_VERSIONS = {
    BRAND_FONT_FILE: "Version 9.000",
    "AzimutSans-Regular.ttf": "Version 2.008",
    "AzimutSans-Medium.ttf": "Version 2.008",
    "AzimutSans-SemiBold.ttf": "Version 2.008",
    "AzimutSans-Bold.ttf": "Version 2.008",
    FIXED_FONT_FILE: "Version 2.007",
    "AzimutSansArabic-Regular.ttf": "Version 2.009",
    "AzimutSansHebrew-Regular.ttf": "Version 3.000",
    "AzimutSansDevanagari-Regular.ttf": "Version 2.002",
}

# Repli après Azimut Sans : écritures embarquées, puis CJK servi par le système. Une famille
# absente est ignorée par Qt, qui bascule ensuite sur les polices du système glyphe par glyphe.
UI_FALLBACK_FAMILIES = (
    "Azimut Sans Arabic",
    "Azimut Sans Hebrew",
    "Azimut Sans Devanagari",
    "Noto Sans CJK SC",
    "Noto Sans CJK JP",
    "Noto Sans CJK KR",
    "Noto Sans CJK TC",
)

FONT_MAGIC = (b"\x00\x01\x00\x00", b"OTTO", b"true", b"ttcf")
MIN_FONT_BYTES = 10_000
OFL_MARKER = "SIL OPEN FONT LICENSE Version 1.1"


def validate_fonts(font_dir: Path) -> list[str]:
    """Vérifie que chaque police déclarée et sa licence OFL sont présentes et valides.

    Renvoie la liste des erreurs (vide si le dossier est conforme).
    """
    errors: list[str] = []
    if not font_dir.is_dir():
        return [f"dossier de polices introuvable : {font_dir}"]
    for filename, license_name in sorted(FONT_LICENSES.items()):
        font_path = font_dir / filename
        license_path = font_dir / license_name
        if not font_path.is_file():
            errors.append(f"police manquante : {filename}")
        else:
            try:
                size = font_path.stat().st_size
                with font_path.open("rb") as handle:
                    head = handle.read(4)
            except OSError as exc:
                errors.append(f"police illisible : {filename} ({exc})")
            else:
                if size < MIN_FONT_BYTES or head not in FONT_MAGIC:
                    errors.append(f"police invalide ou tronquée : {filename} ({size} octets)")
        if not license_path.is_file():
            errors.append(f"licence manquante pour {filename} : {license_name}")
        else:
            try:
                text = license_path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                errors.append(f"licence illisible : {license_name} ({exc})")
            else:
                if OFL_MARKER not in text or "Copyright" not in text:
                    errors.append(f"licence OFL 1.1 absente ou illisible : {license_name}")
    extras = sorted(p.name for p in font_dir.glob("*.ttf") if p.name not in FONT_LICENSES)
    if extras:
        errors.append("police non déclarée dans FONT_LICENSES : " + ", ".join(extras))
    return errors
