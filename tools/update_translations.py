"""Met à jour les catalogues de traduction Qt (``.ts``) et les compile (``.qm``).

Usage :
    python tools/update_translations.py            # met à jour puis compile tous les catalogues
    python tools/update_translations.py --release  # compile seulement les .ts existants
    python tools/update_translations.py --check    # vérifie que les .ts sont à jour, sans les modifier
    python tools/update_translations.py --stats    # avancement des traductions, langue par langue
    python tools/update_translations.py --missing  # échoue si une chaîne du code manque aux catalogues
    python tools/update_translations.py --missing --fallback  # exige l'anglais complet (repli)
    python tools/update_translations.py --missing --strict  # exige toutes les langues traduites
    python tools/update_translations.py --lists    # régénère docs/traductions/ (une liste par langue)

Les chaînes source sont en français ; ``pyside6-lupdate`` extrait les appels ``tr()``,
``QCoreApplication.translate()`` et les marqueurs ``QT_TRANSLATE_NOOP()``. Après l'ajout de
texte, relancer ce script puis traduire les nouvelles entrées soit dans Qt Linguist, soit à la
main dans le ``.ts``. Qt retombe sur l'anglais (``azimut_en.qm``) quand une langue n'a pas la
chaîne ; une chaîne absente de *tous* les catalogues s'affiche en français. ``--missing`` bloque
un tag de release dans ce cas, pour qu'aucun paquet ne parte avec du texte français.
``--fallback`` exige que le catalogue anglais soit entièrement traduit : c'est le repli
de toutes les langues, donc une entrée anglaise vide laisserait apparaître le français.
``--strict`` exige en plus que chaque langue soit traduite et validée : une proposition
reprise d'une autre occurrence reste marquée « unfinished » jusqu'à validation.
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
DOCS = ROOT / "docs" / "traductions"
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
    # Les résumés d'historique anciens sont retraduits depuis ce bundle compact : il doit
    # suivre les catalogues pour rester juste même dans un paquet sans fichiers .ts.
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from azimut.core.history import write_legacy_templates

    bundle = write_legacy_templates(TRANSLATIONS)
    print(f"  {bundle.relative_to(ROOT)} ({bundle.stat().st_size} octets)")


def _counts(catalog: Path) -> tuple[int, int]:
    """(chaînes actives, chaînes sans traduction validée) d'un catalogue.

    Les entrées « vanished » (texte disparu du code) ne sont pas comptées : elles ne partent
    pas dans le ``.qm`` et gonfleraient artificiellement la couverture.
    """
    return len(_active_messages(catalog)), len(_unfinished_messages(catalog))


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


def _unfinished_messages(catalog: Path) -> list[tuple[str, str, str, str]]:
    """Entrées actives sans traduction validée : (contexte, source, texte, emplacement).

    Une entrée « unfinished » peut déjà porter une proposition (reprise d'une autre
    occurrence par lupdate) : elle est rendue dans ``texte``, mais reste à valider.
    """
    pending: list[tuple[str, str, str, str]] = []
    for context in ET.parse(catalog).getroot().findall("context"):
        name = context.findtext("name") or ""
        for message in context.findall("message"):
            translation = message.find("translation")
            if translation is not None and translation.get("type") == "vanished":
                continue
            text = (translation.text or "").strip() if translation is not None else ""
            if translation is None or translation.get("type") == "unfinished" or not text:
                location = message.find("location")
                where = ""
                if location is not None:
                    raw = location.get("filename") or ""
                    try:
                        relative = (catalog.parent / raw).resolve().relative_to(ROOT).as_posix()
                    except (OSError, ValueError):
                        relative = raw
                    where = f"{relative}:{location.get('line')}"
                pending.append((name, message.findtext("source") or "", text, where))
    return pending


def missing(strict: bool = False, fallback: bool = False) -> int:
    """Échoue si une chaîne du code manque d'un catalogue (0 = tout est présent).

    Sert de garde avant une release : une chaîne absente des catalogues s'affiche en
    français dans toutes les langues, ce qui ne doit pas partir dans un paquet.
    Avec ``fallback``, l'anglais doit être complet : c'est le repli des autres langues.
    Avec ``strict``, toute entrée « unfinished » bloque aussi, dans toutes les langues.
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
    if fallback:
        english = next((catalog for catalog in catalogs if catalog.name == "azimut_en.ts"), None)
        if english is None:
            print("Catalogue anglais introuvable : impossible de vérifier le repli.")
            return 1
        pending = _unfinished_messages(english)
        if pending:
            print(f"{len(pending)} traduction(s) anglaise(s) manquante(s) (repli des langues) :")
            for context, source, _text, _where in pending[:10]:
                print(f"  [{context}] {source}")
            if len(pending) > 10:
                print(f"  … et {len(pending) - 10} autres")
            print("Complétez l'anglais : sans lui, ces chaînes s'affichent en français.")
            return 1
        print("Le catalogue anglais (repli) est complet.")
    if strict:
        pending = {catalog.name: _unfinished_messages(catalog) for catalog in catalogs}
        total = sum(len(items) for items in pending.values())
        if total:
            empty = sum(1 for items in pending.values() for item in items if not item[2])
            print(f"{empty} traduction(s) manquante(s) et {total - empty} proposition(s) "
                  "à valider :")
            for name, items in sorted(pending.items()):
                if items:
                    gaps = sum(1 for item in items if not item[2])
                    print(f"  {name} : {gaps} manquante(s), {len(items) - gaps} à valider")
            example = next((item for item in pending.values() for item in items if not item[2]),
                           None)
            if example is not None:
                print(f"  exemple : [{example[0]}] {example[1]}")
            print("Traduisez ou validez les entrées « unfinished » des catalogues avant de "
                  "taguer.")
            return 1
        print("Toutes les chaînes présentes sont traduites et validées.")
    return 0


def _list_cell(text: str) -> str:
    """Cellule Markdown : barre verticale échappée, sauts de ligne visibles en ``\\n``."""
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("\n", "\\n")


def lists() -> int:
    """Régénère ``docs/traductions/`` : une liste des entrées à traduire par langue."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    try:
        from azimut.core.i18n import LANGUAGES
        names = {entry.code: (entry.native_name, entry.english_name) for entry in LANGUAGES}
    except ImportError:  # PySide6 absent : les codes suffisent pour les listes
        names = {}
    catalogs = _catalogs()
    DOCS.mkdir(parents=True, exist_ok=True)
    total_entries = 0
    index_rows: list[str] = []
    for catalog in catalogs:
        code = catalog.stem.removeprefix("azimut_").replace("_", "-")
        native, english = names.get(code, (code, code))
        label = f"{native} ({code})" if native == english else f"{native} ({code}, {english})"
        entries = _unfinished_messages(catalog)
        total_entries += len(entries)
        index_rows.append(f"| {native} | `{code}` | {len(entries)} | [{code}.md]({code}.md) |")
        if not entries:
            lines = [f"# Traductions à faire — {label}", "",
                     "Toutes les entrées de ce catalogue sont traduites et validées.", ""]
        else:
            lines = [
                f"# Traductions à faire — {label}",
                "",
                f"{len(entries)} entrées du catalogue `{catalog.relative_to(ROOT)}` attendent une",
                "traduction. Ouvrez ce fichier `.ts` dans Qt Linguist : les entrées y sont déjà,",
                "marquées `unfinished`. Cette liste est un aide-mémoire (contexte, emplacement,",
                "texte).",
                "",
                "Les retours à la ligne sont écrits `\\n`. Une traduction en italique est une",
                "proposition reprise d'une autre occurrence : à valider ou à remplacer.",
                "",
                "| # | Contexte | Emplacement | Texte français | Traduction |",
                "|---|---|---|---|---|",
            ]
            for number, (context, source, proposal, where) in enumerate(entries, start=1):
                shown = f"*{_list_cell(proposal)}*" if proposal else ""
                lines.append(f"| {number} | {_list_cell(context)} |"
                             f" `{_list_cell(where)}` | {_list_cell(source)} | {shown} |")
            lines.append("")
        (DOCS / f"{code}.md").write_text("\n".join(lines), encoding="utf-8")
    pending_languages = sum(1 for catalog in catalogs if _unfinished_messages(catalog))
    english = next((catalog for catalog in catalogs if catalog.name == "azimut_en.ts"), None)
    english_done = english is not None and not _unfinished_messages(english)
    if total_entries == 0:
        index = [
            "# Traductions",
            "",
            f"Aucune traduction en attente : les {len(catalogs)} catalogues sont complets.",
            "",
            "Chaque catalogue contient les mêmes messages, traduits et validés. Les listes",
            "par langue restent disponibles ci-dessous pour consultation.",
            "La colonne « Entrées » compte les chaînes encore à traduire ; 0 signifie que le",
            "catalogue est complet.",
            "",
            "Un tag de release lance `python tools/update_translations.py --missing --fallback` :",
            "il vérifie que chaque chaîne du code est présente et que l'anglais (repli) est",
            "complet. `--missing --strict` exige en plus toutes les langues traduites et",
            "validées.",
            "",
            "| Langue | Code | Entrées | Liste |",
            "|---|---|---|---|",
            *index_rows,
            "",
            "Régénérez ces listes avec `python tools/update_translations.py --lists` après une",
            "mise à jour des catalogues.",
            "",
        ]
    else:
        index = [
            "# Traductions en attente",
            "",
            f"{pending_languages} langues à traduire, {total_entries} entrées.",
            ("L'anglais est complet ; les autres langues affichent l'anglais pour les entrées "
             "en attente." if english_done else
             "L'anglais n'est pas complet : les entrées sans traduction s'affichent en français."),
            "Chaque catalogue contient les mêmes entrées, marquées `unfinished` : celles qui",
            "portent une proposition l'affichent déjà.",
            "",
            "Un tag de release lance `python tools/update_translations.py --missing --fallback` :",
            "tant que l'anglais (repli) n'est pas complet, la CI refuse les paquets. Les autres",
            "langues peuvent rester partielles : elles affichent l'anglais pour ces entrées.",
            "",
            "| Langue | Code | Entrées | Liste |",
            "|---|---|---|---|",
            *index_rows,
            "",
            "Régénérez ces listes avec `python tools/update_translations.py --lists` après une",
            "mise à jour des catalogues.",
            "",
        ]
    (DOCS / "README.md").write_text("\n".join(index), encoding="utf-8")
    try:
        shown = DOCS.relative_to(ROOT)
    except ValueError:
        shown = DOCS
    print(f"{len(catalogs)} listes, {total_entries} entrées : {shown}")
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
    parser.add_argument("--fallback", action="store_true",
                        help="avec --missing : exiger que le catalogue anglais (repli) soit complet")
    parser.add_argument("--strict", action="store_true",
                        help="avec --missing : exiger toutes les langues traduites et validées")
    parser.add_argument("--lists", action="store_true",
                        help="régénérer docs/traductions/ (liste par langue)")
    args = parser.parse_args()
    if args.strict and not args.missing:
        parser.error("--strict s'utilise avec --missing")
    if args.fallback and not args.missing:
        parser.error("--fallback s'utilise avec --missing")
    if args.lists:
        return lists()
    if args.missing:
        return missing(strict=args.strict, fallback=args.fallback)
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
