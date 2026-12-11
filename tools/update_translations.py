"""Met à jour les catalogues de traduction Qt (``.ts``) et les compile (``.qm``).

Usage :
    python tools/update_translations.py            # met à jour puis compile tous les catalogues
    python tools/update_translations.py --release  # compile seulement les .ts existants
    python tools/update_translations.py --check    # vérifie que les .ts sont à jour, sans les modifier
    python tools/update_translations.py --stats    # avancement des traductions, langue par langue
    python tools/update_translations.py --missing  # échoue si une chaîne du code manque aux catalogues
    python tools/update_translations.py --missing --strict  # exige aussi une traduction

Les chaînes source sont en français ; ``pyside6-lupdate`` extrait les appels ``tr()``,
``QCoreApplication.translate()`` et les marqueurs ``QT_TRANSLATE_NOOP()``. Après l'ajout de
texte, relancer ce script puis traduire les nouvelles entrées soit dans Qt Linguist, soit à la
main dans le ``.ts``. Qt retombe sur l'anglais (``azimut_en.qm``) quand une langue n'a pas la
chaîne ; une chaîne absente de *tous* les catalogues s'affiche en français. ``--missing`` bloque
un tag de release dans ce cas, pour qu'aucun paquet ne parte avec du texte français.
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TRANSLATIONS = ROOT / "azimut" / "resources" / "translations"
# Tout le paquet est scanné : plus aucune fenêtre, aucun noyau ni utilitaire n'échappe à
# l'extraction quand une chaîne visible y est ajoutée.
SOURCES = ("azimut/**/*.py",)


def _tool(name: str) -> str:
    """Chemin d'un outil PySide6 (PATH, puis ~/.local/bin, puis Scripts de l'interpréteur)."""
    found = shutil.which(name)
    if found:
        return found
    candidates = [Path.home() / ".local" / "bin" / name,
                  Path(sys.executable).parent / name]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    raise SystemExit(f"{name} introuvable : installez PySide6 (pip install PySide6).")


def _catalogs() -> list[Path]:
    """Catalogues ``.ts`` présents, triés par langue."""
    catalogs = sorted(TRANSLATIONS.glob("*.ts"))
    if not catalogs:
        raise SystemExit(f"Aucun catalogue dans {TRANSLATIONS}")
    return catalogs


def _source_files() -> list[str]:
    """Fichiers réels de ``SOURCES`` : lupdate n'étend pas les jokers lui-même."""
    files = sorted({str(path.relative_to(ROOT)) for pattern in SOURCES for path in ROOT.glob(pattern)})
    if not files:
        raise SystemExit(f"Aucune source dans {ROOT} pour {SOURCES}")
    return files


def update() -> None:
    """Extrait les chaînes du code vers chaque ``.ts`` existant.

    ``-no-obsolete`` supprime les entrées dont la chaîne a disparu du code : sans cela les
    catalogues gardent indéfiniment des traductions mortes et divergent les uns des autres.
    """
    catalogs = _catalogs()
    cmd = [_tool("pyside6-lupdate"), *_source_files(), "-no-obsolete", "-ts", *map(str, catalogs)]
    subprocess.run(cmd, cwd=ROOT, check=True)


def release() -> None:
    """Compile chaque ``.ts`` en ``.qm`` lisible par QTranslator."""
    catalogs = _catalogs()
    subprocess.run([_tool("pyside6-lrelease"), *map(str, catalogs)], cwd=ROOT, check=True)
    for qm in sorted(TRANSLATIONS.glob("*.qm")):
        print(f"  {qm.relative_to(ROOT)} ({qm.stat().st_size} octets)")


def _counts(catalog: Path) -> tuple[int, int]:
    """(chaînes actives, chaînes sans traduction) d'un catalogue.

    Les entrées « vanished » (texte disparu du code) ne sont pas comptées : elles ne partent
    pas dans le ``.qm`` et gonfleraient artificiellement la couverture.
    """
    root = ET.parse(catalog).getroot()
    total = unfinished = 0
    for message in root.iter("message"):
        translation = message.find("translation")
        if translation is not None and translation.get("type") == "vanished":
            continue
        total += 1
        if translation is None or translation.get("type") == "unfinished" \
                or not (translation.text or "").strip():
            unfinished += 1
    return total, unfinished


def stats() -> int:
    """Avancement des traductions par langue (0 = tout est traduit)."""
    total_ref = 0
    rows: list[tuple[str, int, int]] = []
    for catalog in _catalogs():
        total, unfinished = _counts(catalog)
        total_ref = max(total_ref, total)
        rows.append((catalog.stem.removeprefix("azimut_"), total, unfinished))
    print(f"{'langue':<8}{'messages':>10}{'à traduire':>12}{'couverture':>12}")
    for language, total, unfinished in rows:
        done = total - unfinished
        share = (100 * done / total) if total else 100.0
        print(f"{language:<8}{total:>10}{unfinished:>12}{share:>11.1f} %")
    return 0 if all(total == total_ref for _, total, _ in rows) else 1


def _active_messages(catalog: Path) -> set[tuple[str, str]]:
    """(contexte, source) des messages actifs d'un catalogue, entrées « vanished » exclues."""
    entries: set[tuple[str, str]] = set()
    for context in ET.parse(catalog).getroot().findall("context"):
        name = context.findtext("name") or ""
        for message in context.findall("message"):
            translation = message.find("translation")
            if translation is not None and translation.get("type") == "vanished":
                continue
            entries.add((name, message.findtext("source") or ""))
    return entries


def _missing_in_catalogs(fresh: set[tuple[str, str]],
                         catalogs: list[Path]) -> dict[str, set[tuple[str, str]]]:
    """Chaînes du code absentes de chaque catalogue, rangées par nom de fichier."""
    return {catalog.name: fresh - _active_messages(catalog) for catalog in catalogs}


def _unfinished_messages(catalog: Path) -> list[tuple[str, str]]:
    """Messages actifs sans traduction : absents, vides ou marqués « unfinished »."""
    pending: list[tuple[str, str]] = []
    for context in ET.parse(catalog).getroot().findall("context"):
        name = context.findtext("name") or ""
        for message in context.findall("message"):
            translation = message.find("translation")
            if translation is not None and translation.get("type") == "vanished":
                continue
            if translation is None or translation.get("type") == "unfinished" \
                    or not (translation.text or "").strip():
                pending.append((name, message.findtext("source") or ""))
    return pending


def missing(strict: bool = False) -> int:
    """Échoue si une chaîne du code manque d'un catalogue (0 = tout est présent).

    Sert de garde avant une release : une chaîne absente des catalogues s'affiche en
    français dans toutes les langues, ce qui ne doit pas partir dans un paquet.
    Avec ``strict``, une entrée encore marquée « unfinished » bloque aussi : la release
    ne doit contenir aucune traduction manquante.
    """
    catalogs = _catalogs()
    with tempfile.TemporaryDirectory(prefix="azimut-i18n-") as tmp:
        fresh_path = Path(tmp) / "fresh.ts"
        subprocess.run([_tool("pyside6-lupdate"), *_source_files(), "-no-obsolete",
                        "-ts", str(fresh_path)], cwd=ROOT, check=True, stdout=subprocess.DEVNULL)
        fresh = _active_messages(fresh_path)
    gaps = _missing_in_catalogs(fresh, catalogs)
    absent = set().union(*gaps.values())
    if absent:
        print(f"{len(absent)} chaîne(s) du code absente(s) des catalogues :")
        for context, source in sorted(absent)[:20]:
            print(f"  [{context}] {source}")
        if len(absent) > 20:
            print(f"  … et {len(absent) - 20} autres")
        for name, gap in sorted(gaps.items()):
            if gap:
                print(f"  {name} : {len(gap)} absente(s)")
        print("Lancez « python tools/update_translations.py », traduisez les nouvelles entrées, "
              "puis recompilez : une release ne doit pas afficher du français dans une autre langue.")
        return 1
    verb = "catalogue contient" if len(catalogs) == 1 else "catalogues contiennent"
    print(f"{len(catalogs)} {verb} les {len(fresh)} chaînes du code.")
    if strict:
        pending = {catalog.name: _unfinished_messages(catalog) for catalog in catalogs}
        total = sum(len(items) for items in pending.values())
        if total:
            print(f"{total} traduction(s) encore absente(s) :")
            for name, items in sorted(pending.items()):
                if items:
                    print(f"  {name} : {len(items)}")
            first = next(items[0] for items in pending.values() if items)
            print(f"  exemple : [{first[0]}] {first[1]}")
            print("Complétez les entrées « unfinished » des catalogues avant de taguer.")
            return 1
        print("Toutes les chaînes présentes sont traduites.")
    return 0


def check() -> int:
    """Vérifie que les ``.ts`` correspondent au code, sans les laisser modifiés."""
    catalogs = _catalogs()
    backups = {catalog: catalog.read_bytes() for catalog in catalogs}
    try:
        update()
        stale = [str(catalog.relative_to(ROOT)) for catalog in catalogs
                 if catalog.read_bytes() != backups[catalog]]
    finally:
        for catalog, content in backups.items():
            catalog.write_bytes(content)
    if stale:
        print("Catalogues périmés (relancer tools/update_translations.py) :")
        for name in stale:
            print(f"  {name}")
        return 1
    print(f"{len(catalogs)} catalogues à jour.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--release", action="store_true", help="ne pas lancer lupdate")
    parser.add_argument("--check", action="store_true",
                        help="vérifier que les .ts sont à jour (code retour 1 sinon)")
    parser.add_argument("--stats", action="store_true",
                        help="afficher l'avancement des traductions")
    parser.add_argument("--missing", action="store_true",
                        help="échouer si une chaîne du code manque à un catalogue")
    parser.add_argument("--strict", action="store_true",
                        help="avec --missing : exiger aussi une traduction pour chaque chaîne")
    args = parser.parse_args()
    if args.strict and not args.missing:
        parser.error("--strict s'utilise avec --missing")
    if args.missing:
        return missing(strict=args.strict)
    if args.stats:
        stats()
    if args.check:
        return check()
    if not args.release and not args.stats:
        update()
    if not args.stats:
        release()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
