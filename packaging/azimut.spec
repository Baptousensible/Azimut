# -*- mode: python ; coding: utf-8 -*-
"""Spécification PyInstaller d'Azimut (mode dossier par défaut).

Utilisation : python -m PyInstaller packaging/azimut.spec --noconfirm --clean
(ou simplement `python packaging/build.py`).
Variante fichier unique : variable d'environnement AZIMUT_ONEFILE=1.
Garde-fou de distribution : AZIMUT_REQUIRE_BINARIES=1 fait échouer le build si bin/<plateforme>/ est
absent ou vide (utilisé par la CI : on ne publie jamais un paquet sans FFmpeg / ExifTool embarqués).
Aucun chemin absolu : tout est calculé à partir de l'emplacement de ce fichier.
"""
from __future__ import annotations

import importlib.util
import os
import re
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_submodules

# SPECPATH est fourni par PyInstaller (dossier du .spec) ; repli sur __file__.
ROOT = Path(globals().get("SPECPATH") or Path(__file__).resolve().parent).resolve().parent
sys.path.insert(0, str(ROOT))

from azimut.core.font_manifest import FONT_LICENSES, validate_fonts

APP_NAME = "Azimut"
ONEFILE = os.environ.get("AZIMUT_ONEFILE", "").strip() == "1"
REQUIRE_BINARIES = os.environ.get("AZIMUT_REQUIRE_BINARIES", "").strip() == "1"


def _version() -> str:
    """Lit __version__ sans importer le paquet (accepte `__version__ = "x"` et `__version__: str = "x"`)."""
    text = (ROOT / "azimut" / "__init__.py").read_text(encoding="utf-8")
    found = re.search(r"""__version__\s*(?::[^=\n]+)?=\s*["']([^"']+)["']""", text)
    return found.group(1) if found else "0.0.0"


def _platform_tag() -> str:
    """Tag de la plateforme du processus (voir azimut.core.arch.platform_tag)."""
    from azimut.core.arch import platform_tag
    return platform_tag()


TAG = _platform_tag()
VERSION = _version()

# Les packs d'icônes sont des données d'exécution : un build incomplet ne doit pas partir.
ANIMATED_DIR = ROOT / "azimut" / "resources" / "icons_animated"
ANIMATED_SVGS = sorted(ANIMATED_DIR.glob("*.svg"))
ANIMATED_LICENSE = ANIMATED_DIR / "LICENSE-lucide-animated.txt"
SOLAR_DIR = ROOT / "azimut" / "resources" / "icons_solar"
SOLAR_SVGS = sorted(SOLAR_DIR.glob("*.svg"))
SOLAR_LICENSE = SOLAR_DIR / "LICENSE-CC-BY-4.0.txt"
VADIVAM_DIR = ROOT / "azimut" / "resources" / "icons_vadivam"
VADIVAM_SVGS = sorted(VADIVAM_DIR.glob("*.svg"))
VADIVAM_LICENSE = VADIVAM_DIR / "LICENSE-Vadivam.txt"
THIRD_PARTY_NOTICE = ROOT / "THIRD_PARTY_NOTICES.md"
LICENSE_FILE = ROOT / "LICENSE"
if (not ANIMATED_SVGS or not ANIMATED_LICENSE.is_file()
        or not SOLAR_SVGS or not SOLAR_LICENSE.is_file()
        or not VADIVAM_SVGS or not VADIVAM_LICENSE.is_file()
        or not THIRD_PARTY_NOTICE.is_file() or not LICENSE_FILE.is_file()):
    raise SystemExit(
        "[azimut.spec] ERREUR : packs d'icônes, licences, THIRD_PARTY_NOTICES.md ou LICENSE manquants. "
        "Vérifiez azimut/resources/ (icons_animated, icons_solar, icons_vadivam) et la racine du "
        "dépôt avant de construire le paquet."
    )
print(f"[azimut.spec] {len(ANIMATED_SVGS)} icônes animées, {len(SOLAR_SVGS)} icônes Solar et "
      f"{len(VADIVAM_SVGS)} icônes Vadivam embarquées avec leurs licences.")

# Les polices sont des données d'exécution : l'interface, la marque et la chasse fixe ne
# dépendent plus des polices du système. Le manifeste partagé (azimut/core/font_manifest.py)
# fait foi : chaque TTF doit être présent, valide (vrai fichier, pas un pointeur Git LFS) et
# accompagné de sa licence OFL 1.1 (obligation de la SIL OFL).
FONT_DIR = ROOT / "azimut" / "resources" / "fonts"
_font_errors = validate_fonts(FONT_DIR)
if _font_errors:
    raise SystemExit(
        "[azimut.spec] ERREUR : polices embarquées ou licences OFL manquantes ou invalides :\n  - "
        + "\n  - ".join(_font_errors)
        + "\nVérifiez azimut/resources/fonts/ avant de construire le paquet."
    )
_font_total = sum((FONT_DIR / _name).stat().st_size for _name in FONT_LICENSES)
print(f"[azimut.spec] {len(FONT_LICENSES)} polices embarquées et leurs licences OFL vérifiées "
      f"({round(_font_total / 1024)} Kio).")


def _icon() -> str | None:
    """Icône multi-tailles de la plateforme ; échoue si elle manque (pas d'icône générique)."""
    name = {"win32": "azimut.ico", "darwin": "azimut.icns"}.get(sys.platform)
    if name is None:
        return None
    path = ROOT / "packaging" / name
    if not path.is_file():
        raise SystemExit(f"[azimut.spec] ERREUR : packaging/{name} manquant. "
                         "Lancez : python packaging/make_icons.py")
    return str(path)


def _bundled_binaries() -> list[tuple[str, str]]:
    """bin/<tag>/ → bin/<tag>/ dans le paquet (rien si absent ou vide, sauf AZIMUT_REQUIRE_BINARIES=1)."""
    src = ROOT / "bin" / TAG
    files = [p for p in src.rglob("*") if p.is_file() and p.name not in (".gitkeep", "README.md")] if src.is_dir() else []
    if not files:
        reason = "absent" if not src.is_dir() else "vide"
        if REQUIRE_BINARIES:
            raise SystemExit(f"[azimut.spec] ERREUR : bin/{TAG}/ est {reason} alors que AZIMUT_REQUIRE_BINARIES=1. "
                             "Lancez d'abord : python packaging/fetch_binaries.py")
        print(f"[azimut.spec] bin/{TAG}/ {reason} : aucun binaire embarqué "
              "(Azimut utilisera les préférences ou le PATH).")
        return []
    print(f"[azimut.spec] {len(files)} fichier(s) de bin/{TAG}/ embarqué(s).")
    return [(str(src), f"bin/{TAG}")]


def _optional(package: str) -> tuple[list, list, list]:
    """(datas, binaries, hiddenimports) d'un paquet facultatif (HEIC, corbeille…) ; vide s'il est absent.

    Garantit que ses bibliothèques natives (libheif, etc.) sont bien embarquées.
    """
    if importlib.util.find_spec(package) is None:
        print(f"[azimut.spec] paquet facultatif « {package} » non installé : ignoré.")
        return [], [], []
    try:
        return collect_all(package)
    except Exception as exc:  # noqa: BLE001
        print(f"[azimut.spec] collecte de « {package} » impossible ({exc}) : ignoré.")
        return [], [], []


# Modules Qt inutilisés (PySide6.<nom>) : gain de taille important.
_QT_UNUSED = [
    "QtWebEngineCore", "QtWebEngineWidgets", "QtWebEngineQuick",
    "Qt3DCore", "Qt3DRender", "Qt3DInput", "Qt3DLogic", "Qt3DAnimation", "Qt3DExtras",
    "QtQml", "QtQuick", "QtQuickWidgets", "QtQuickControls2", "QtQuick3D",
    # « QtMultimedia » et « QtMultimediaWidgets » sont conservés : aperçu vidéo intégré de Tags.
    "QtCharts", "QtDataVisualization", "QtBluetooth", "QtNfc", "QtSensors", "QtSerialPort",
    "QtPdf", "QtPdfWidgets", "QtDesigner", "QtHelp", "QtTest", "QtSql",
    "QtLocation", "QtPositioning", "QtRemoteObjects", "QtScxml", "QtSpatialAudio",
    "QtTextToSpeech", "QtWebChannel", "QtWebSockets",
]
EXCLUDES = [f"PySide6.{name}" for name in _QT_UNUSED]
# Évite le conflit si d'autres liaisons Qt sont installées dans l'environnement.
EXCLUDES += ["PyQt5", "PyQt6", "PySide2"]

# Les fenêtres des modules sont importées par chaîne (load_window_class).
HIDDEN_IMPORTS = collect_submodules("azimut")
# Vérification Ed25519 des mises à jour : PyInstaller ne voit pas les modules chargés par
# les hooks de cryptography s'ils ne sont pas explicitement listés.
HIDDEN_IMPORTS += [
    "cryptography.hazmat.primitives.asymmetric.ed25519",
    "cryptography.hazmat.primitives.serialization",
    "packaging.version",
]
# Accélérateur Rust compilé par native/build.py (azimut/_native.abi3.so ou _native.pyd) :
# sans hiddenimport, PyInstaller ne voit pas ce module d'extension.
_NATIVE_FILES = [path for pattern in ("_native*.so", "_native*.pyd")
                 for path in sorted((ROOT / "azimut").glob(pattern))]
if _NATIVE_FILES:
    HIDDEN_IMPORTS += ["azimut._native"]
    print(f"[azimut.spec] accélérateur Rust embarqué : {_NATIVE_FILES[0].name}")
else:
    print("[azimut.spec] accélérateur Rust absent : repli Python "
          "(python native/build.py pour le compiler).")

EXTRA_DATAS: list = []
EXTRA_BINARIES: list = []
for _pkg in ("pillow_heif", "send2trash", "rawpy", "psutil"):
    _d, _b, _h = _optional(_pkg)
    EXTRA_DATAS += _d
    EXTRA_BINARIES += _b
    HIDDEN_IMPORTS += _h

# `resources` couvre Papicons, icons_animated, icons_solar et icons_vadivam avec leurs
# licences, ainsi que les polices embarquées avec leurs licences OFL, toutes vérifiées plus haut.
DATAS = [
    (str(ROOT / "azimut" / "resources"), "azimut/resources"),
    # Visibles dans toutes les distributions PyInstaller (Windows, macOS, AppImage…).
    (str(THIRD_PARTY_NOTICE), "."),
    (str(LICENSE_FILE), "."),
] + _bundled_binaries() + EXTRA_DATAS
ICON = _icon()

a = Analysis(
    [str(ROOT / "main.py")],
    pathex=[str(ROOT)],
    binaries=EXTRA_BINARIES,
    datas=DATAS,
    hiddenimports=HIDDEN_IMPORTS,
    hookspath=[],
    runtime_hooks=[],
    excludes=EXCLUDES,
    noarchive=False,
)
pyz = PYZ(a.pure)

if ONEFILE:
    exe = EXE(
        pyz, a.scripts, a.binaries, a.datas, [],
        name=APP_NAME,
        debug=False,
        strip=False,
        upx=False,
        runtime_tmpdir=None,
        console=False,
        icon=ICON,
    )
    target = exe
else:
    exe = EXE(
        pyz, a.scripts, [],
        exclude_binaries=True,
        name=APP_NAME,
        debug=False,
        strip=False,
        upx=False,
        console=False,
        icon=ICON,
    )
    coll = COLLECT(
        exe, a.binaries, a.datas,
        strip=False,
        upx=False,
        name=APP_NAME,
    )
    target = coll

if sys.platform == "darwin":
    app = BUNDLE(
        target,
        name=f"{APP_NAME}.app",
        icon=ICON,
        bundle_identifier="org.azimut.suite",
        version=VERSION,
        info_plist={
            "CFBundleName": APP_NAME,
            "CFBundleDisplayName": APP_NAME,
            "CFBundleShortVersionString": VERSION,
            "CFBundleVersion": VERSION,
            "LSApplicationCategoryType": "public.app-category.utilities",
            # AZ-C01 : la roue PySide6 6.12 est taguée macOS 14.0+ et Qt 6.12 cible 14.4. Annoncer 12.0 laissait
            # installer l'application sur un système où elle ne s'ouvre pas, sans message.
            "LSMinimumSystemVersion": "14.4",
            "NSHighResolutionCapable": True,
        },
    )
