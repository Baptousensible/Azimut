"""Construit Azimut avec PyInstaller (multiplateforme) et affiche les tailles.

Les binaires de la plateforme sont téléchargés automatiquement s'ils manquent, puis
vérifiés avec le verrou. Le build échoue plutôt que de produire un paquet incomplet.

Usage : python packaging/build.py
        AZIMUT_ONEFILE=1 python packaging/build.py   (fichier unique)
        AZIMUT_SKIP_BINARIES=1 python packaging/build.py   (développement seulement)
"""
from __future__ import annotations

import importlib.util
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from azimut.core.font_manifest import FONT_LICENSES, validate_fonts  # noqa: E402 - ROOT doit être dans sys.path

SPEC = Path("packaging") / "azimut.spec"

_log = logging.getLogger("azimut.packaging.build")
OUTPUT_NAME = "Azimut"
WARN_LIMIT = 300 * 1024 * 1024  # 300 Mo
REQUIRED_BINARIES = ("ffmpeg", "ffprobe", "exiftool")
FETCH_BINARIES = Path("packaging") / "fetch_binaries.py"
ANIMATED_SOURCE = ROOT / "azimut" / "resources" / "icons_animated"
ANIMATED_LICENSE = "LICENSE-lucide-animated.txt"
SOLAR_SOURCE = ROOT / "azimut" / "resources" / "icons_solar"
SOLAR_LICENSE = "LICENSE-CC-BY-4.0.txt"
VADIVAM_SOURCE = ROOT / "azimut" / "resources" / "icons_vadivam"
VADIVAM_LICENSE = "LICENSE-Vadivam.txt"
ICON_PACKS = (
    ("Icônes animées", ANIMATED_SOURCE, ANIMATED_LICENSE),
    ("Icônes Solar", SOLAR_SOURCE, SOLAR_LICENSE),
    ("Icônes Vadivam", VADIVAM_SOURCE, VADIVAM_LICENSE),
)
FONTS_SOURCE = ROOT / "azimut" / "resources" / "fonts"
THIRD_PARTY_NOTICES = "THIRD_PARTY_NOTICES.md"
LICENSE = "LICENSE"
NATIVE_BUILD = ROOT / "native" / "build.py"
NATIVE_PATTERNS = ("_native*.so", "_native*.pyd")
REQUIRE_NATIVE = os.environ.get("AZIMUT_REQUIRE_NATIVE", "").strip() == "1"



def platform_tag() -> str:
    """Tag de la plateforme du processus (voir azimut.core.arch.platform_tag)."""
    from azimut.core.arch import platform_tag as process_tag
    return process_tag()


def format_size(n: float) -> str:
    """« 1,5 Mo » (base 1024, virgule décimale)."""
    for unit in ("o", "Ko", "Mo", "Go", "To"):
        if n < 1024 or unit == "To":
            return f"{int(n)} o" if unit == "o" else f"{n:.1f} {unit}".replace(".", ",")
        n /= 1024
    return ""


def path_size(path: Path) -> int:
    """Taille totale d'un fichier ou d'un dossier (liens symboliques ignorés)."""
    if path.is_file():
        return path.stat().st_size
    total = 0
    for dirpath, _dirs, files in os.walk(path):
        for name in files:
            full = os.path.join(dirpath, name)
            if os.path.islink(full):
                continue
            try:
                total += os.path.getsize(full)
            except OSError as exc:
                _log.debug("Taille illisible (%s) : %s", full, exc)
    return total


def required_binary_paths(tag: str) -> list[tuple[str, Path, bool]]:
    """Fichiers et dossiers exigés pour un paquet autonome, avec le libellé affiché."""
    folder = ROOT / "bin" / tag
    if tag.startswith("windows"):
        return [
            ("ffmpeg.exe", folder / "ffmpeg.exe", False),
            ("ffprobe.exe", folder / "ffprobe.exe", False),
            ("exiftool.exe", folder / "exiftool.exe", False),
            ("exiftool_files/", folder / "exiftool_files", True),
            ("BINARIES-SOURCES.txt", folder / "BINARIES-SOURCES.txt", False),
        ]
    return [
        ("ffmpeg", folder / "ffmpeg", False),
        ("ffprobe", folder / "ffprobe", False),
        ("exiftool", folder / "exiftool", False),
        ("exiftool-perl/exiftool", folder / "exiftool-perl" / "exiftool", False),
        ("exiftool-perl/lib/", folder / "exiftool-perl" / "lib", True),
        ("perl/bin/perl", folder / "perl" / "bin" / "perl", False),
        ("BINARIES-SOURCES.txt", folder / "BINARIES-SOURCES.txt", False),
    ]


def check_binaries(tag: str, *, warn: bool = True) -> bool:
    """Vérifie que tous les binaires et leurs fichiers voisins sont présents."""
    missing = [name for name, path, is_dir in required_binary_paths(tag)
               if not (path.is_dir() if is_dir else path.is_file())]
    if not missing:
        print(f"Binaires trouvés dans bin/{tag}/ : {', '.join(REQUIRED_BINARIES)}.")
        return True
    if warn:
        print(f"ATTENTION : élément(s) absent(s) de bin/{tag}/ : {', '.join(missing)}.")
        print("  Le paquet ne serait pas clé en main : Azimut chercherait dans les préférences, puis le PATH.")
        print("  Lancez « python packaging/fetch_binaries.py » ou consultez bin/README.md.")
    return False


def ensure_binaries(tag: str) -> bool:
    """Télécharge les binaires manquants ; échoue plutôt que de produire un paquet incomplet."""
    if check_binaries(tag):
        return True
    if os.environ.get("AZIMUT_SKIP_BINARIES", "").strip() == "1" \
            and os.environ.get("AZIMUT_REQUIRE_BINARIES", "").strip() != "1":
        print("AZIMUT_SKIP_BINARIES=1 : build de développement sans FFmpeg / ExifTool embarqués.")
        return True
    print("Téléchargement automatique de FFmpeg, FFprobe et ExifTool (verrou de packaging/binaries.lock.json)…")
    result = subprocess.run([sys.executable, str(FETCH_BINARIES)], cwd=ROOT, check=False)
    if result.returncode != 0:
        print("ERREUR : téléchargement des binaires impossible ; paquet clé en main refusé.")
        print("  Vérifiez le réseau et packaging/binaries.lock.json, ou utilisez AZIMUT_SKIP_BINARIES=1 "
              "pour un build de développement incomplet.")
        return False
    if not check_binaries(tag):
        print("ERREUR : les binaires restent incomplets après le téléchargement.")
        return False
    return True


def _load_make_icons():
    """Charge make_icons.py voisin (packaging/ n'est pas un paquet Python)."""
    path = Path(__file__).resolve().parent / "make_icons.py"
    spec = importlib.util.spec_from_file_location("azimut_make_icons", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def ensure_icons() -> bool:
    """Régénère les variantes d'icônes depuis le logo, puis vérifie le jeu complet.

    La génération est idempotente : le même logo donne les mêmes octets. On ne se fie
    donc pas aux dates de fichiers, qui ne survivent ni à une copie ni à une archive :
    un logo remplacé est toujours repris, même si les anciens fichiers semblent récents.
    """
    module = _load_make_icons()
    written = module.build_icons()
    problems = module.verify_icons()
    if problems:
        print("ERREUR : icônes incomplètes :")
        for problem in problems:
            print(f"  - {problem}")
        return False
    print(f"Icônes : {len(written)} fichier(s) régénéré(s) (ico, icns, hicolor).")
    return True


def find_output(dist: Path) -> Path | None:
    for name in (f"{OUTPUT_NAME}.app", OUTPUT_NAME, f"{OUTPUT_NAME}.exe"):
        candidate = dist / name
        if candidate.exists():
            return candidate
    return None


def publish_notice(output: Path) -> bool:
    """Copie les mentions tierces et la licence à la racine du produit, pas seulement dans `_internal`.

    PyInstaller range les données dans `_internal` en mode dossier ; les paquets Linux
    installent aussi les fichiers dans `/usr/share/doc`, mais Windows et macOS n'ont pas
    cette étape. On rend donc la notice et la licence visibles dans toutes les distributions.
    """
    names = (THIRD_PARTY_NOTICES, LICENSE)
    sources = [ROOT / name for name in names]
    for source, name in zip(sources, names, strict=True):
        if not source.is_file():
            print(f"ERREUR : {name} est absent du dépôt.")
            return False
    if output.is_file():
        targets = [output.parent / name for name in names]
    elif output.suffix == ".app":
        resources = output / "Contents" / "Resources"
        targets = [resources / name for name in names]
    else:
        targets = [output / name for name in names]
    try:
        for source, target in zip(sources, targets, strict=True):
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
    except OSError as exc:
        print(f"ERREUR : copie des mentions ou de la licence impossible : {exc}")
        return False
    return True


def check_packaged_assets(output: Path) -> bool:
    """Vérifie que les packs d'icônes, les polices, leurs licences et les mentions sont dans le produit.

    PyInstaller embarque tout `azimut/resources`, mais ce contrôle empêche qu'un build
    silencieusement incomplet (dossier déplacé, fichier oublié) parte en distribution.
    En mode fichier unique, le contenu est dans l'archive : on vérifie la source.
    """
    expected_packs: list[tuple[str, str, set[str], str]] = []
    for label, source, license_name in ICON_PACKS:
        names = {path.name for path in source.glob("*.svg")}
        if not names or not (source / license_name).is_file():
            print(f"ERREUR : {label.lower()} ou leur licence absentes de {source}.")
            return False
        expected_packs.append((label, source.name, names, license_name))
    font_errors = validate_fonts(FONTS_SOURCE)
    if font_errors:
        print("ERREUR : polices embarquées sources incomplètes ou invalides :")
        for error in font_errors:
            print(f"  - {error}")
        return False
    if output.is_file():
        if not (ROOT / LICENSE).is_file():
            print(f"ERREUR : {LICENSE} est absent du dépôt.")
            return False
        for label, _folder, names, _license in expected_packs:
            print(f"{label} : {len(names)} SVG et licence dans l'archive fichier unique.")
        print(f"Polices embarquées : {len(FONT_LICENSES)} TTF et licences OFL dans l'archive fichier unique.")
        return True

    summaries: list[str] = []
    for label, folder_name, expected, license_name in expected_packs:
        candidates = [folder for folder in output.rglob(folder_name) if folder.is_dir()]
        complete = next(
            (folder for folder in candidates
             if expected <= {path.name for path in folder.glob("*.svg")}
             and (folder / license_name).is_file()),
            None,
        )
        if complete is None:
            found = ", ".join(str(folder.relative_to(output)) for folder in candidates) or "aucun dossier"
            print(f"ERREUR : {label.lower()} ou leur licence ne sont pas dans le produit ({found}).")
            return False
        summaries.append(f"{label} : {len(expected)} SVG + licence dans "
                         f"{complete.relative_to(output).as_posix()}/.")
    for name in (THIRD_PARTY_NOTICES, LICENSE):
        if not any(path.name == name for path in output.rglob(name)):
            print(f"ERREUR : {name} n'est pas livré dans le produit.")
            return False
    font_folders = [folder for folder in output.rglob("fonts") if folder.is_dir()]
    fonts_complete = next(
        (folder for folder in font_folders if not validate_fonts(folder)),
        None,
    )
    if fonts_complete is None:
        found = ", ".join(str(folder.relative_to(output)) for folder in font_folders) or "aucun dossier"
        print("ERREUR : les polices embarquées ou leurs licences OFL ne sont pas dans le produit "
              f"({found}).")
        return False
    for summary in summaries:
        print(summary)
    print(f"Polices embarquées : {len(FONT_LICENSES)} TTF + licences OFL dans "
          f"{fonts_complete.relative_to(output).as_posix()}/.")
    return True


def native_extension_source() -> Path | None:
    """Extension Rust compilée présente dans azimut/ (``_native.abi3.so`` ou ``_native.pyd``)."""
    for pattern in NATIVE_PATTERNS:
        found = sorted((ROOT / "azimut").glob(pattern))
        if found:
            return found[0]
    return None


def ensure_native() -> bool:
    """Construit l'extension Rust avant PyInstaller ; échoue si elle est exigée et manque."""
    skip = os.environ.get("AZIMUT_SKIP_NATIVE", "").strip() == "1"
    if skip and not REQUIRE_NATIVE:
        print("AZIMUT_SKIP_NATIVE=1 : build sans accélérateur Rust (repli Python).")
        return True
    if not NATIVE_BUILD.is_file():
        if REQUIRE_NATIVE:
            print("ERREUR : native/build.py absent alors que AZIMUT_REQUIRE_NATIVE=1.")
            return False
        print("Accélérateur Rust : native/build.py absent, ignoré.")
        return True
    result = subprocess.run([sys.executable, str(NATIVE_BUILD)], cwd=ROOT, check=False)
    if result.returncode != 0:
        if REQUIRE_NATIVE:
            print("ERREUR : construction de l'extension Rust impossible ; paquet refusé.")
            return False
        print("ATTENTION : extension Rust non construite ; le paquet utilisera le repli Python.")
        return True
    return True


def check_packaged_native(output: Path) -> bool:
    """Vérifie que l'extension compilée est dans le produit ; en fichier unique, non inspecté."""
    source = native_extension_source()
    if source is None:
        if REQUIRE_NATIVE:
            print("ERREUR : extension Rust absente de azimut/ alors que AZIMUT_REQUIRE_NATIVE=1.")
            return False
        print("Accélérateur Rust : absent (repli Python dans le paquet).")
        return True
    if output.is_file():
        print(f"Accélérateur Rust : {source.name} compilé ; contenu en fichier unique non inspecté ici.")
        return True
    found = [path for path in output.rglob(source.name)
             if path.is_file() and path.parent.name == "azimut"]
    if not found:
        print(f"ERREUR : {source.name} est compilé mais absent du produit {output.name}.")
        return False
    print(f"Accélérateur Rust : {found[0].relative_to(output).as_posix()} dans le produit.")
    return True


def embedded_binaries_size(output: Path, tag: str) -> tuple[int, str]:
    """Taille des binaires embarqués : dans le paquet si possible, sinon dans bin/<tag>/."""
    if output.is_dir():
        for candidate in output.rglob(tag):
            if candidate.is_dir() and candidate.parent.name == "bin":
                return path_size(candidate), "dans le paquet"
    source = ROOT / "bin" / tag
    if source.is_dir():
        return path_size(source), "dossier source, paquet en fichier unique"
    return 0, "aucun"


def main() -> int:
    tag = platform_tag()
    onefile = os.environ.get("AZIMUT_ONEFILE", "").strip() == "1"
    print(f"Plateforme : {tag} — mode {'fichier unique' if onefile else 'dossier'}")
    if not ensure_binaries(tag):
        return 1

    if importlib.util.find_spec("PyInstaller") is None:
        print("ERREUR : PyInstaller n'est pas installé (pip install pyinstaller).")
        return 1
    if not ensure_icons():
        return 1
    if not ensure_native():
        return 1

    cmd = [sys.executable, "-m", "PyInstaller", SPEC.as_posix(), "--noconfirm", "--clean"]
    print("Commande :", " ".join(cmd))
    result = subprocess.run(cmd, cwd=ROOT, check=False)
    if result.returncode != 0:
        print(f"ERREUR : PyInstaller a échoué (code {result.returncode}).")
        return result.returncode

    output = find_output(ROOT / "dist")
    if output is None:
        print("ERREUR : aucun produit trouvé dans dist/.")
        return 1
    if not publish_notice(output) or not check_packaged_assets(output):
        return 1
    if not check_packaged_native(output):
        return 1
    total = path_size(output)
    bins, where = embedded_binaries_size(output, tag)
    print("-" * 60)
    print(f"Produit : {output.relative_to(ROOT).as_posix()}")
    print(f"Taille totale : {format_size(total)}")
    print(f"Binaires embarqués : {format_size(bins)} ({where})")
    if total > WARN_LIMIT:
        print(f"ATTENTION : le produit dépasse {format_size(WARN_LIMIT)}. "
              "Voir BUILD.md (pistes de réduction).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
