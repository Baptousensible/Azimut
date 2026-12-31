"""Historique des actions des modules, stocké via ``StorageBackend``."""
from __future__ import annotations

import json
import os
import re
import threading
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QT_TRANSLATE_NOOP

from contextlib import nullcontext
from contextvars import ContextVar
from azimut.core.fsutil import atomic_write_text, document_lock
from azimut.core.i18n import active_language, translation_generation
from azimut.core.logs import get_logger
from azimut.core.storage import StorageBackend, get_storage

_log = get_logger("history")

_COLLECTION = "history"
_KEY = "entries"

# Actions enregistrées par les modules : la source française sert de clé stable et
# l'affichage la traduit dans la langue active, même pour une entrée ancienne.
_ACTION_SOURCES = (
    QT_TRANSLATE_NOOP("History", "Conversion"),
    QT_TRANSLATE_NOOP("History", "Vérification"),
    QT_TRANSLATE_NOOP("History", "Analyse"),
    QT_TRANSLATE_NOOP("History", "Application"),
    QT_TRANSLATE_NOOP("History", "Annulation"),
    QT_TRANSLATE_NOOP("History", "Réinjection Takeout"),
    QT_TRANSLATE_NOOP("History", "Annulation Takeout"),
    QT_TRANSLATE_NOOP("History", "Modification des métadonnées"),
    QT_TRANSLATE_NOOP("History", "Annulation des métadonnées"),
    QT_TRANSLATE_NOOP("History", "Comparaison de dossiers"),
    QT_TRANSLATE_NOOP("History", "Renommage par date"),
    QT_TRANSLATE_NOOP("History", "Annulation du renommage"),
)

# Anciens résumés enregistrés en clair (déjà traduits dans la langue d'alors). Ceux
# dont le texte est resté une source française connue sont retraduits à l'affichage.
_LEGACY_TEMPLATES: tuple[tuple[str, str], ...] = (
    ("ModuleWindow", QT_TRANSLATE_NOOP("ModuleWindow", "Traitement annulé.")),
    ("ModuleWindow", QT_TRANSLATE_NOOP("ModuleWindow", "Échec : {reason}")),
    ("VerifyWorker", QT_TRANSLATE_NOOP("VerifyWorker", "Aucun dossier de sortie à vérifier.")),
    ("VerifyWorker", QT_TRANSLATE_NOOP(
        "VerifyWorker", "Aucun dossier de sortie vérifiable (déjà en cours de traitement).")),
    ("VerifyWorker", QT_TRANSLATE_NOOP("VerifyWorker", "{checked} fichier(s) contrôlé(s), {bad} suspect(s).")),
    ("ConvertWorker", QT_TRANSLATE_NOOP("ConvertWorker", "Conversion impossible : {reason}")),
    ("ConvertWorker", QT_TRANSLATE_NOOP(
        "ConvertWorker",
        "{ok} converti(s), {copied} copié(s), {kept} source(s) conservée(s), {skipped} déjà "
        "converti(s), {unsupported} non pris en charge, {errors} erreur(s) ; gain : {gain}")),
    ("ConvertWorker", QT_TRANSLATE_NOOP(
        "ConvertWorker", " ; métadonnées Takeout : {ok}, sans JSON : {missing}")),
    ("ConvertWorker", QT_TRANSLATE_NOOP("ConvertWorker", " ; JSON Takeout non recopiés : {count}")),
    ("ConvertWorker", QT_TRANSLATE_NOOP("ConvertWorker", " ; métadonnées d'origine recopiées : {count}")),
    ("ConvertWorker", QT_TRANSLATE_NOOP("ConvertWorker", " ; métadonnées non recopiées : {count}")),
    ("ConvertWorker", QT_TRANSLATE_NOOP("ConvertWorker", " ; pistes audio ignorées : {count}")),
    ("ConvertWorker", QT_TRANSLATE_NOOP("ConvertWorker", " ; sous-titres ignorés : {count}")),
    ("ConvertWorker", QT_TRANSLATE_NOOP("ConvertWorker", " ; champs Takeout non inscriptibles : {count}")),
    ("DedupStats", QT_TRANSLATE_NOOP("DedupStats", "{count} identique(s)")),
    ("DedupStats", QT_TRANSLATE_NOOP("DedupStats", "{count} similaire(s)")),
    ("DedupStats", QT_TRANSLATE_NOOP("DedupStats", "{count} ignoré(s) (taille)")),
    ("DedupStats", QT_TRANSLATE_NOOP("DedupStats", "{count} Live Photo(s)")),
    ("DedupStats", QT_TRANSLATE_NOOP("DedupStats", "{count} modifié(s)")),
    ("DedupStats", QT_TRANSLATE_NOOP("DedupStats", "{count} dossier(s) illisible(s)")),
    ("DedupStats", QT_TRANSLATE_NOOP(
        "DedupStats",
        "{scanned} fichier(s) analysé(s), {groups} groupe(s) ({kinds}), gain libérable : {gain}")),
    ("ApplyWorker", QT_TRANSLATE_NOOP(
        "ApplyWorker", "{moved} fichier(s) traité(s), {skipped} ignoré(s), {errors} erreur(s)")),
    ("ApplyWorker", QT_TRANSLATE_NOOP("ApplyWorker", "{ok} fichier(s) renommé(s), {errors} erreur(s)")),
    ("ApplyWorker", QT_TRANSLATE_NOOP("ApplyWorker", "{ok} fichier(s) mis à jour, {errors} erreur(s)")),
    ("UndoWorker", QT_TRANSLATE_NOOP(
        "UndoWorker", "{restored} fichier(s) restauré(s), {skipped} ignoré(s), {errors} erreur(s)")),
    ("UndoWorker", QT_TRANSLATE_NOOP("UndoWorker", "{ok} fichier(s) restauré(s), {errors} erreur(s)")),
    ("UndoWorker", QT_TRANSLATE_NOOP("UndoWorker", "Aucune sauvegarde d'annulation exploitable")),
    ("ScanWorker", QT_TRANSLATE_NOOP("ScanWorker", "{dated} avec date de métadonnées, {undated} sans")),
    ("CompareWorker", QT_TRANSLATE_NOOP(
        "CompareWorker", "mère {a_files} / {a_folders} · fille {b_files} / {b_folders} · {diffs}{audit}")),
    ("CompareWorker", QT_TRANSLATE_NOOP(
        "CompareWorker",
        "mère {a_files} fichier(s) / {a_folders} dossier(s) · fille {b_files} fichier(s) / "
        "{b_folders} dossier(s) · {diffs} dossier(s) différent(s){audit}")),
    ("CompareWorker", QT_TRANSLATE_NOOP(
        "CompareWorker", " · contenu non vérifié pour {count} fichier(s)")),
    ("CompareWorker", QT_TRANSLATE_NOOP("CompareWorker", " · contenu non vérifié pour {count}")),
    ("CompareWorker", QT_TRANSLATE_NOOP("CompareWorker", " · contenu vérifié (hors vidéos)")),
    ("CompareWorker", QT_TRANSLATE_NOOP("CompareWorker", " · contenu vérifié")),
    ("ReadWorker", QT_TRANSLATE_NOOP("ReadWorker", "{ok} fichier(s) lu(s), {errors} erreur(s)")),
    ("WriteWorker", QT_TRANSLATE_NOOP("WriteWorker", "Modifications refusées : {reason}")),
    ("WriteWorker", QT_TRANSLATE_NOOP("WriteWorker", "{ok} fichier(s) modifié(s), {errors} erreur(s)")),
    ("AnalyzeWorker", QT_TRANSLATE_NOOP(
        "AnalyzeWorker",
        "{media} média(s) : {ready} prêt(s), {no_json} sans JSON, {no_data} sans données ; "
        "{orphans} JSON sans média")),
)

_COMPARE_OLD_TEMPLATE = "mère {a_files} / {a_folders} · fille {b_files} / {b_folders} · {diffs}{audit}"
_COMPARE_CURRENT_TEMPLATE = (
    "mère {a_files} fichier(s) / {a_folders} dossier(s) · fille {b_files} fichier(s) / "
    "{b_folders} dossier(s) · {diffs} dossier(s) différent(s){audit}")
_COMPARE_OLD_AUDIT_TEMPLATE = " · contenu non vérifié pour {count}"
_COMPARE_CURRENT_AUDIT_TEMPLATE = " · contenu non vérifié pour {count} fichier(s)"


def translate_action(action: str) -> str:
    """Traduit une action d'historique ; une action inconnue reste telle quelle."""
    if action in _ACTION_SOURCES:
        return QCoreApplication.translate("History", action)
    return action


@lru_cache(maxsize=None)
def _template_pattern(template: str) -> re.Pattern[str]:
    """Expression régulière d'un ancien modèle : chaque ``{nom}`` capture une valeur."""
    chunks = re.split(r"\{(\w+)\}", template)
    parts: list[str] = []
    for index, chunk in enumerate(chunks):
        if index % 2 == 0:
            parts.append(re.escape(chunk))
        elif chunk == "audit":
            # Le suffixe d'audit est facultatif et commence toujours par « · ».
            parts.append(f"(?P<{chunk}>(?: · .*)?)")
        elif chunk == "reason":
            parts.append(f"(?P<{chunk}>.*?)")
        else:
            parts.append(f"(?P<{chunk}>.+?)")
    return re.compile("".join(parts), re.DOTALL)


def render_summary_spec(spec: object, _depth: int = 0,
                        _seen: frozenset[int] | None = None) -> str:
    """Rend un résumé structuré (contexte + fragments) dans la langue active.

    Les valeurs d'un fragment peuvent être un autre résumé structuré (par exemple la
    répartition par type du résumé Dedup), pour que toutes ses parties suivent la langue.
    """
    if _depth > 8 or not isinstance(spec, dict):
        return ""
    seen = (_seen or frozenset()) | {id(spec)}
    context = str(spec.get("context") or "")
    parts = spec.get("parts")
    if not isinstance(parts, list):
        return ""
    chunks: list[str] = []
    for part in parts:
        if not isinstance(part, (list, tuple)) or len(part) != 2:
            continue
        if not isinstance(part[0], str) or not part[0]:
            continue
        template = part[0]
        raw = part[1] if isinstance(part[1], dict) else {}
        params: dict[str, object] = {}
        nested_broken = False
        for key, value in raw.items():
            if isinstance(value, dict) and "parts" in value:
                if id(value) in seen:
                    nested_broken = True
                    break
                rendered = render_summary_spec(value, _depth + 1, seen)
                if not rendered and value.get("parts"):
                    nested_broken = True
                    break
                params[str(key)] = rendered
            else:
                params[str(key)] = value
        if nested_broken:
            continue
        text = QCoreApplication.translate(context, template)
        if params:
            try:
                text = text.format(**params)
            except (KeyError, IndexError, ValueError, AttributeError, TypeError):
                try:
                    text = template.format(**params)
                except (KeyError, IndexError, ValueError, AttributeError, TypeError):
                    continue
        if not params and re.search(r"\{[^{}]*\}", text):
            continue
        chunks.append(text)
    return str(spec.get("join") or "").join(chunks)


_CLAUSE_TEMPLATES: tuple[tuple[str, str], ...] = tuple(
    (context, template) for context, template in _LEGACY_TEMPLATES
    if template.startswith((" ; ", " · "))
)


@lru_cache(maxsize=None)
def _suffix_pattern(template: str) -> re.Pattern[str]:
    """Expression régulière d'une clause finale (`` ; …`` ou `` · …``)."""
    return re.compile(_template_pattern(template).pattern + r"\Z", re.DOTALL)


_COUNT_FRAGMENT_RE = re.compile(
    r"^(?P<number>\d+)\s+(?P<noun>fichier|fichiers|dossier|dossiers)"
    r"(?:\s+(?P<diff>différent|différents))?$")


def _source_mode() -> bool:
    """Vrai si aucune traduction n'est active (le français source est affiché tel quel)."""
    return (QCoreApplication.translate("ScopeTree", "fichier") == "fichier"
            and QCoreApplication.translate("ScopeTree", "dossier") == "dossier")


def _diff_count_phrase() -> str:
    """Locution localisée d'« {n} dossier(s) différent(s) », prise dans le modèle courant."""
    template = QCoreApplication.translate("CompareWorker", _COMPARE_CURRENT_TEMPLATE)
    if "{diffs}" in template:
        tail = template.split("{diffs}", 1)[1]
        if "{audit}" in tail:
            tail = tail.split("{audit}", 1)[0]
        if tail.strip():
            return tail if tail[:1].isspace() else " " + tail
    return " dossier(s) différent(s)"


def _translate_count_fragment(value: str) -> str | None:
    """Traduit un compte produit par l'ancien ``fr_count()`` (« 3 fichiers », « 1 dossier différent »)."""
    match = _COUNT_FRAGMENT_RE.fullmatch(value)
    if match is None:
        stripped = value.strip()
        if stripped and stripped != value:
            translated = _translate_count_fragment(stripped)
            if translated is not None:
                lead = value[:len(value) - len(value.lstrip())]
                tail = value[len(value.rstrip()):]
                return lead + translated + tail
        return None
    if _source_mode():
        return value
    number = match.group("number")
    noun = match.group("noun")
    if match.group("diff"):
        return number + _diff_count_phrase()
    if noun.startswith("fichier"):
        return f"{number} {QCoreApplication.translate('ScopeTree', noun)}"
    singular = noun == "dossier"
    template = QCoreApplication.translate("ScopeWindow", "{count} dossier" if singular
                                          else "{count} dossiers")
    try:
        return template.format(count=number)
    except (KeyError, IndexError, ValueError):
        return f"{number} {QCoreApplication.translate('ScopeTree', noun)}"


def _rightmost_clause_match(pattern: re.Pattern[str], text: str,
                            leading: str) -> re.Match[str] | None:
    """Cherche la clause finale la plus à droite, même si son préfixe apparaît plusieurs fois."""
    if not leading:
        matches = list(pattern.finditer(text))
        return matches[-1] if matches else None
    best: re.Match[str] | None = None
    start = 1
    while True:
        position = text.find(leading, start)
        if position < 0:
            break
        match = pattern.fullmatch(text, position)
        if match is not None:
            best = match
        start = position + 1
    return best


def _reverse_template(localized: str, source: str) -> tuple[re.Pattern[str], int] | None:
    """Motif de lecture d'une traduction ancienne, avec ses paramètres nommés."""
    source_names = re.findall(r"\{(\w+)\}", source)
    localized_names = re.findall(r"\{(\w+)\}", localized)
    if (len(source_names) != len(set(source_names))
            or len(localized_names) != len(set(localized_names))
            or set(source_names) != set(localized_names)):
        return None
    chunks = re.split(r"\{(\w+)\}", localized)
    parts: list[str] = []
    literals = 0
    for index, chunk in enumerate(chunks):
        if index % 2 == 0:
            parts.append(re.escape(chunk))
            literals += len(chunk.strip())
        elif chunk == "audit":
            parts.append(f"(?P<{chunk}>(?: · .*)?)")
        elif chunk == "reason":
            parts.append(f"(?P<{chunk}>.*?)")
        else:
            parts.append(f"(?P<{chunk}>.+?)")
    try:
        return re.compile("".join(parts), re.DOTALL), literals
    except re.error:
        return None


_LEGACY_BUNDLE_NAME = "legacy_templates.json"


def _legacy_translations_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "resources" / "translations"


def _variants_from_ts(directory: Path, needed: set[tuple[str, str]]) -> dict[tuple[str, str], list[str]]:
    """Traductions des modèles d'historique lues dans les catalogues sources ``.ts``."""
    variants: dict[tuple[str, str], list[str]] = {}
    for path in sorted(directory.glob("azimut_*.ts")):
        try:
            root = ET.parse(path).getroot()
        except (OSError, ET.ParseError):
            continue
        for context_node in root.findall("context"):
            context_name = context_node.findtext("name") or ""
            for message in context_node.findall("message"):
                source = message.findtext("source") or ""
                key = (context_name, source)
                if key not in needed:
                    continue
                translation = message.findtext("translation") or ""
                if translation and translation.strip() and translation != source:
                    bucket = variants.setdefault(key, [])
                    if translation not in bucket:
                        bucket.append(translation)
    return variants


def _variants_from_bundle(path: Path, needed: set[tuple[str, str]]) -> dict[tuple[str, str], list[str]] | None:
    """Traductions pré-extraites (paquets sans ``.ts``) ; None si le fichier manque ou est illisible."""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, RecursionError):
        return None
    rows = data.get("translations") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return None
    variants: dict[tuple[str, str], list[str]] = {}
    for row in rows:
        if not isinstance(row, list) or len(row) != 3:
            continue
        context, source, translation = row
        if not all(isinstance(part, str) for part in (context, source, translation)):
            continue
        key = (context, source)
        if key not in needed or not translation.strip() or translation == source:
            continue
        bucket = variants.setdefault(key, [])
        if translation not in bucket:
            bucket.append(translation)
    return variants


def write_legacy_templates(directory: Path | None = None) -> Path:
    """Écrit le bundle des traductions d'historique à partir des ``.ts`` (outil de release)."""
    directory = Path(directory) if directory is not None else _legacy_translations_dir()
    needed = set(_LEGACY_TEMPLATES)
    variants = _variants_from_ts(directory, needed)
    rows: list[list[str]] = []
    for context, source in _LEGACY_TEMPLATES:
        for translation in variants.get((context, source), ()):
            rows.append([context, source, translation])
    target = directory / _LEGACY_BUNDLE_NAME
    atomic_write_text(target, json.dumps({"version": 1, "translations": rows},
                                         ensure_ascii=False, separators=(",", ":")))
    return target


@lru_cache(maxsize=1)
def _localized_templates() -> tuple[
        tuple[re.Pattern[str], re.Pattern[str], int, int, str, str, str], ...]:
    """Modèles de lecture de toutes les traductions connues des anciens résumés.

    Le bundle ``legacy_templates.json`` fournit les traductions même dans un paquet qui
    n'embarque pas les sources ``.ts`` ; à défaut (développement, bundle absent), les
    catalogues ``.ts`` sont relus. Les traductions permettent de reconnaître une entrée
    ancienne enregistrée dans une autre langue que le français et de la réafficher dans
    la langue active.
    """
    needed = set(_LEGACY_TEMPLATES)
    directory = _legacy_translations_dir()
    # En présence des sources .ts (développement), elles font foi : le bundle peut être en
    # retard tant que la release ne l'a pas régénéré. Le bundle sert quand les .ts manquent.
    variants: dict[tuple[str, str], list[str]] = {}
    if any(directory.glob("azimut_*.ts")):
        variants = _variants_from_ts(directory, needed)
    if not variants:
        bundled = _variants_from_bundle(directory / _LEGACY_BUNDLE_NAME, needed)
        if bundled is not None:
            variants = bundled
    entries = []
    order = 0
    for context, source in _LEGACY_TEMPLATES:
        for localized in variants.get((context, source), ()):
            built = _reverse_template(localized, source)
            if built is None:
                continue
            full_pattern, literal_score = built
            suffix_pattern = re.compile(full_pattern.pattern + r"\Z", re.DOTALL)
            leading = localized.split("{", 1)[0]
            entries.append((full_pattern, suffix_pattern, literal_score, order, context, source,
                            leading))
            order += 1
    return tuple(entries)


def _format_source_template(context: str, template: str, raw_params: dict[str, str | None],
                            depth: int) -> str:
    """Traduit un modèle source dans la langue active avec ses paramètres déjà traduits."""
    raw = {name: (value or "") for name, value in raw_params.items()}
    params = {name: _translate_fragment(value, depth + 1) for name, value in raw.items()}
    if context == "CompareWorker" and template == _COMPARE_OLD_TEMPLATE:
        counts: dict[str, str] = {}
        for name, expected in (("a_files", "fichier"), ("a_folders", "dossier"),
                               ("b_files", "fichier"), ("b_folders", "dossier")):
            match = _COUNT_FRAGMENT_RE.fullmatch(raw.get(name, "").strip())
            if (match is None or match.group("diff")
                    or not match.group("noun").startswith(expected)):
                break
            counts[name] = match.group("number")
        else:
            match = _COUNT_FRAGMENT_RE.fullmatch(raw.get("diffs", "").strip())
            if match is not None and match.group("diff"):
                counts["diffs"] = match.group("number")
                counts["audit"] = params.get("audit", "")
                current = QCoreApplication.translate("CompareWorker", _COMPARE_CURRENT_TEMPLATE)
                try:
                    return current.format(**counts)
                except (KeyError, IndexError, ValueError):  # noqa: S110 - modèle sans paramètres
                    pass
    if context == "CompareWorker" and template == _COMPARE_OLD_AUDIT_TEMPLATE:
        match = _COUNT_FRAGMENT_RE.fullmatch(raw.get("count", "").strip())
        if match is not None and match.group("noun").startswith("fichier"):
            current = QCoreApplication.translate("CompareWorker",
                                                 _COMPARE_CURRENT_AUDIT_TEMPLATE)
            try:
                return current.format(count=match.group("number"))
            except (KeyError, IndexError, ValueError):  # noqa: S110 - modèle sans paramètres
                pass
    translated = QCoreApplication.translate(context, template)
    try:
        return translated.format(**params)
    except (KeyError, IndexError, ValueError):
        try:
            return template.format(**params)
        except (KeyError, IndexError, ValueError):
            return template


def _translate_template_full(text: str, depth: int) -> str | None:
    """Traduit ``text`` s'il correspond exactement à un modèle source connu."""
    for context, template in _LEGACY_TEMPLATES:
        if "{" not in template and text == template:
            return QCoreApplication.translate(context, template)
    for context, template in _LEGACY_TEMPLATES:
        if "{" not in template:
            continue
        match = _template_pattern(template).fullmatch(text)
        if match is None:
            continue
        return _format_source_template(context, template, match.groupdict(), depth)
    return None


def _translate_exact_list(text: str, depth: int) -> str | None:
    """Traduit ``text`` si chaque morceau séparé par « , » est un modèle complet."""
    if ", " not in text:
        return None
    pieces = text.split(", ")
    translated: list[str] = []
    for piece in pieces:
        result = _translate_template_full(piece, depth)
        if result is None:
            return None
        translated.append(result)
    return ", ".join(translated)


def _match_localized_template(text: str) -> tuple[str, str, dict[str, str | None]] | None:
    best = None
    for full_pattern, _suffix, score, order, context, source, _leading in _localized_templates():
        match = full_pattern.fullmatch(text)
        if match is None:
            continue
        key = (score, -order)
        if best is None or key > best[0]:
            best = (key, context, source, match.groupdict())
    return None if best is None else (best[1], best[2], best[3])


def _translate_localized_exact_list(text: str, depth: int) -> str | None:
    if ", " not in text:
        return None
    translated: list[str] = []
    for piece in text.split(", "):
        matched = _match_localized_template(piece)
        if matched is None:
            return None
        context, source, raw = matched
        translated.append(_format_source_template(context, source, raw, depth))
    return ", ".join(translated)


_TRANSLATION_MEMO: ContextVar[dict[str, str] | None] = ContextVar(
    "azimut_history_memo", default=None)


def _translate_localized_text_cached(text: str, depth: int) -> str:
    """Mémorise les traductions locales d'un même appel par texte (préfixes réévalués)."""
    memo = _TRANSLATION_MEMO.get()
    if memo is None:
        return _translate_localized_text(text, depth)
    cached = memo.get(text)
    if cached is not None:
        return cached
    result = _translate_localized_text(text, depth)
    memo[text] = result
    return result


def _translate_localized_text(text: str, depth: int) -> str:
    """Retraduit un ancien résumé enregistré dans une autre langue que le français."""
    if depth > 16 or not text:
        return text
    listed = _translate_localized_exact_list(text, depth)
    if listed is not None:
        return listed
    best = None
    for _full, _suffix, score, order, context, source, leading in _localized_templates():
        if not source.startswith((" ; ", " · ")):
            continue
        match = _rightmost_clause_match(_full, text, leading)
        if match is None or match.start() <= 0:
            continue
        key = (match.start(), score, -order)
        if best is None or key > best[0]:
            best = (key, context, source, match.groupdict())
    for index, (context, source) in enumerate(_CLAUSE_TEMPLATES):
        match = _rightmost_clause_match(_suffix_pattern(source), text,
                                        source.split("{", 1)[0])
        if match is None or match.start() <= 0:
            continue
        key = (match.start(), len(source), -index)
        if best is None or key > best[0]:
            best = (key, context, source, match.groupdict())
    if best is not None:
        key, context, source, raw = best
        start = key[0]
        translated = _format_source_template(context, source, raw, depth)
        prefix = _translate_any_text(text[:start], depth + 1)
        return prefix + translated
    matched = _match_localized_template(text)
    if matched is not None:
        context, source, raw = matched
        return _format_source_template(context, source, raw, depth)
    return text


def _translate_any_text(text: str, depth: int) -> str:
    french = _translate_legacy_text(text, depth)
    if french != text:
        return french
    return _translate_localized_text_cached(text, depth)


def _translate_fragment(value: str, depth: int) -> str:
    """Traduit une valeur de paramètre : compte français, opérande ou fragment imbriqué."""
    if depth > 16:
        return value
    counted = _translate_count_fragment(value)
    if counted is not None:
        return counted
    listed = _translate_exact_list(value, depth)
    if listed is not None:
        return listed
    french = _translate_legacy_text(value, depth)
    if french != value:
        return french
    return _translate_localized_text_cached(value, depth)


def _translate_legacy_text(text: str, depth: int) -> str:
    if depth > 16 or not text:
        return text
    listed = _translate_exact_list(text, depth)
    if listed is not None:
        return listed
    full = _translate_template_full(text, depth)
    if full is not None:
        return full
    # Un ancien résumé peut être suivi de clauses ajoutées (conversion, audit…).
    # On retire la clause la plus à droite d'abord : une valeur de paramètre peut
    # elle-même contenir un séparateur « ; » sans avaler les clauses suivantes.
    best = None
    for index, (context, template) in enumerate(_CLAUSE_TEMPLATES):
        match = _rightmost_clause_match(_suffix_pattern(template), text,
                                        template.split("{", 1)[0])
        if match is None or match.start() <= 0:
            continue
        key = (match.start(), -index)
        if best is None or key > best[0]:
            best = (key, context, template, match)
    if best is not None:
        _key, context, template, match = best
        start = match.start()
        raw = match.groupdict()
        if raw:
            translated = _format_source_template(context, template, raw, depth)
        else:
            translated = QCoreApplication.translate(context, template)
        prefix = _translate_any_text(text[:start], depth + 1)
        return prefix + translated
    return text


@lru_cache(maxsize=512)
def _translate_legacy_cached(language: str, generation: int, raw: str) -> str:
    """Traduction d'un ancien résumé, mémorisée par langue et génération de traduction.

    Le rendu de l'historique rappelle souvent les mêmes textes (filtres, rafraîchissements) :
    sans ce cache, chaque appel relançait les motifs et les traductions Qt (~1 s pour 200 entrées).
    La génération invalide le cache dès qu'un traducteur est réinstallé ou retiré.
    """
    del language, generation                       # clés de cache uniquement
    token = _TRANSLATION_MEMO.set({})
    try:
        stripped = raw.strip()
        if stripped:
            translated = _translate_any_text(stripped, 0)
            if translated != stripped:
                lead = raw[:len(raw) - len(raw.lstrip())]
                tail = raw[len(raw.rstrip()):]
                return lead + translated + tail
            if raw == stripped:
                return raw
        direct = _translate_any_text(raw, 0)
        return direct if direct != raw else raw
    finally:
        _TRANSLATION_MEMO.reset(token)


def translate_legacy_summary(summary: str) -> str:
    """Retraduit un ancien résumé texte, dans n'importe quelle langue d'enregistrement."""
    if summary is None:
        return ""
    raw = summary if isinstance(summary, str) else str(summary)
    if not raw.strip():
        return raw
    return _translate_legacy_cached(active_language(), translation_generation(), raw)


def history_texts(entry: "HistoryEntry") -> tuple[str, str]:
    """(action, résumé) traduits dans la langue active, y compris pour une ancienne entrée."""
    action = translate_action(entry.action)
    spec = entry.details.get("summary") if isinstance(entry.details, dict) else None
    if isinstance(spec, dict):
        rendered = render_summary_spec(spec)
        return action, rendered or translate_legacy_summary(entry.summary)
    return action, translate_legacy_summary(entry.summary)


@dataclass
class HistoryEntry:
    module: str                  # id du module
    action: str                  # « Conversion », « Analyse »…
    summary: str                 # une phrase pour l'utilisateur
    ok: int = 0
    errors: int = 0
    timestamp: str = ""          # ISO 8601 local ; rempli par add() s'il est vide
    details: dict = field(default_factory=dict)


def _entry_from_dict(raw: object) -> HistoryEntry | None:
    """Reconstruit une entrée ; ``None`` si le document est inexploitable."""
    if not isinstance(raw, dict):
        return None
    try:
        details = raw.get("details")
        return HistoryEntry(
            module=str(raw["module"]),
            action=str(raw.get("action", "")),
            summary=str(raw.get("summary", "")),
            ok=int(raw.get("ok", 0)),
            errors=int(raw.get("errors", 0)),
            timestamp=str(raw.get("timestamp", "")),
            details=details if isinstance(details, dict) else {},
        )
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


class HistoryStore:
    """Un unique document ``{"entries": [...]}`` dans la collection « history » (plus récent en dernier)."""

    def __init__(self, storage: StorageBackend | None = None, max_entries: int = 500) -> None:
        self._storage = storage
        self._max = max(1, int(max_entries))
        self._lock = threading.RLock()

    @property
    def storage(self) -> StorageBackend:
        """Backend explicite, sinon le singleton courant (suit donc ``set_storage``)."""
        return self._storage if self._storage is not None else get_storage()

    def _read_raw(self) -> list:
        doc = self.storage.load(_COLLECTION, _KEY)
        raw = doc.get("entries") if doc else None
        return list(raw) if isinstance(raw, list) else []

    def _write_raw(self, raw: list) -> None:
        self.storage.save(_COLLECTION, _KEY, {"entries": raw})

    def _document_present(self) -> bool:
        """Vrai si le backend expose un document existant, même illisible (corrompu, trop grand…)."""
        path_for = getattr(self.storage, "path_for", None)
        if not callable(path_for):
            return False
        try:
            path = path_for(_COLLECTION, _KEY)
        except (OSError, TypeError, ValueError):
            return False
        if path is None:
            return False
        candidate = Path(path)
        try:
            return candidate.exists() or candidate.is_symlink()
        except OSError:
            return True

    def _quarantine_unreadable(self) -> bool:
        """Met de côté le document illisible en ``.corrupt`` sans écraser une sauvegarde.

        Retourne False si le fichier ne peut pas être déplacé : l'écriture doit alors être
        abandonnée pour ne jamais perdre les octets d'origine. Un backend sans chemin
        local (mémoire) n'a pas de fichier à préserver et peut repartir d'une liste saine.
        """
        path_for = getattr(self.storage, "path_for", None)
        if not callable(path_for):
            return True
        try:
            raw_path = path_for(_COLLECTION, _KEY)
        except (OSError, TypeError, ValueError):
            return False
        if raw_path is None:
            return False
        candidate = Path(raw_path)
        backup = candidate.with_name(candidate.name + ".corrupt")
        index = 1
        while backup.exists() or backup.is_symlink():
            backup = candidate.with_name(f"{candidate.name}.corrupt.{index}")
            index += 1
        try:
            os.replace(candidate, backup)
        except OSError as exc:
            _log.warning("Historique illisible non mis de côté (%s) : %s", candidate, exc)
            return False
        _log.warning("Historique illisible : document mis de côté dans %s", backup)
        return True

    def _read_for_write(self) -> list | None:
        """Liste à modifier, ou ``None`` si un document existant est illisible et non déplaçable."""
        doc = self.storage.load(_COLLECTION, _KEY)
        if doc is None:
            if self._document_present():
                if not self._quarantine_unreadable():
                    return None
                return []
            return []
        raw = doc.get("entries")
        if not isinstance(raw, list):
            # JSON valide mais schéma inattendu : le traiter comme vide écraserait
            # silencieusement le document. On le met de côté avant toute écriture.
            if not self._quarantine_unreadable():
                return None
            return []
        return list(raw)

    def _io_lock(self):
        """Verrou inter-processus du document, quand le backend en expose un chemin."""
        path_for = getattr(self.storage, "path_for", None)
        if callable(path_for):
            try:
                path = path_for(_COLLECTION, _KEY)
            except (OSError, TypeError, ValueError) as exc:
                _log.debug("Chemin de verrou de l'historique indisponible : %s", exc)
                return nullcontext()
            if path is not None:
                return document_lock(Path(path))
        return nullcontext()

    def add(self, entry: HistoryEntry) -> None:
        """Ajoute une entrée (horodatée si besoin) et tronque aux ``max_entries`` plus récentes."""
        if not entry.timestamp:
            entry.timestamp = datetime.now().isoformat(timespec="seconds")
        # Verrou inter-processus d'abord : une attente dans un autre processus ne
        # doit pas bloquer recent() derrière HistoryStore._lock.
        with self._io_lock():
            with self._lock:
                raw = self._read_for_write()
                if raw is None:
                    return
                raw.append(asdict(entry))
                try:
                    self._write_raw(raw[-self._max:])
                except OSError as e:
                    _log.warning("Historique non enregistré : %s", e)

    def recent(self, limit: int = 100, module: str | None = None) -> list[HistoryEntry]:
        """Entrées les plus récentes d'abord, éventuellement filtrées par module."""
        if limit <= 0:
            return []
        with self._lock:
            raw = self._read_raw()
        result: list[HistoryEntry] = []
        for item in reversed(raw):
            entry = _entry_from_dict(item)
            if entry is None or (module is not None and entry.module != module):
                continue
            result.append(entry)
            if len(result) >= limit:
                break
        return result

    def clear(self, module: str | None = None) -> None:
        """Efface tout l'historique, ou seulement celui d'un module."""
        with self._io_lock():
            with self._lock:
                existing = self._read_for_write()
                if existing is None:
                    return
                if module is None:
                    kept: list = []
                else:
                    kept = [r for r in existing
                            if not (isinstance(r, dict) and r.get("module") == module)]
                try:
                    self._write_raw(kept)
                except OSError as e:
                    _log.warning("Historique non effacé : %s", e)
