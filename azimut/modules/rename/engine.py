"""Moteur d'Azimut Rename : date de prise de vue → nom de fichier (logique pure, sans Qt).

Nom final : ``<IMG|VID|AUD>_<préfixe personnalisé>_<date>.<ext>``, par exemple
« IMG_Vacances Corse_2008-06-15_14-30-00.jpg » (sans préfixe : « IMG_2008-06-15_14-30-00.jpg »).
L'acronyme dépend du type réel du fichier ; les noms d'extension collés à l'ancien nom (« _jpg », « .mp4 »)
sont retirés et jamais gardés en préfixe. Un renommage ne modifie ni le contenu, ni les métadonnées, ni la date
de modification du fichier.
"""
from __future__ import annotations

import json
import os
import re
import stat
import unicodedata
import uuid
from collections import defaultdict, deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from azimut.core.csvutil import csv_safe
from azimut.core.fsutil import (deferred_dir_sync, file_suffix, fold_path_case, iter_files,
                                move_no_replace, path_key)
from azimut.core.logs import get_logger

_log = get_logger("rename.engine")

UNDO_COLLECTION = "rename_undo"

IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".jpe", ".jfif", ".png", ".heic", ".heif", ".avif", ".jxl", ".tif", ".tiff",
                        ".webp", ".bmp", ".jp2", ".j2k", ".qoi", ".tga", ".psd", ".mpo", ".gif", ".raw",
                        ".cr2", ".cr3", ".nef", ".nrw", ".arw", ".dng", ".orf", ".rw2", ".raf", ".pef", ".srw",
                        ".x3f", ".3fr", ".mef", ".rwl", ".iiq"})
VIDEO_EXTS = frozenset({".mp4", ".mov", ".avi", ".mkv", ".webm", ".3gp", ".3g2", ".m4v", ".mts", ".m2ts", ".vob",
                        ".vro", ".mpg", ".mpeg", ".m2v", ".flv", ".f4v", ".wmv", ".ts", ".mxf", ".asf", ".ogv"})
AUDIO_EXTS = frozenset({".mp3", ".m4a", ".aac", ".wav", ".flac", ".ogg", ".opus", ".amr", ".wma", ".mka", ".aiff", ".aif", ".ac3", ".mp2", ".wv"})
SUPPORTED_EXTS = IMAGE_EXTS | VIDEO_EXTS | AUDIO_EXTS

ACRONYM_IMAGE, ACRONYM_VIDEO, ACRONYM_AUDIO = "IMG", "VID", "AUD"

# Tags de date lus, par ordre de priorité (le premier valide fait foi)
DATE_TAGS = ("DateTimeOriginal", "CreateDate", "MediaCreateDate", "TrackCreateDate", "DateUTC")
_EXIF_DATE_RE = re.compile(r"(\d{4}):(\d{2}):(\d{2})[ T](\d{2}):(\d{2}):(\d{2})")
FAKE_DATES = frozenset({date(1970, 1, 1), date(1969, 12, 31), date(1904, 1, 1)})
READ_CHUNK = 100

DATE_FORMATS: dict[str, tuple[str, str]] = {
    "full": ("AAAA-MM-JJ_HH-MM-SS   (2008-06-15_14-30-00)", "%Y-%m-%d_%H-%M-%S"),
    "compact": ("AAAAMMJJ_HHMMSS   (20080615_143000)", "%Y%m%d_%H%M%S"),
    "day": ("AAAA-MM-JJ   (jour seul, 2008-06-15)", "%Y-%m-%d"),
}
DEFAULT_FORMAT = "full"
DATE_FORMAT_CUSTOM = "custom"
DEFAULT_DATE_PATTERN = "%d.%m.%Y"
CUSTOM_PATTERN_LIMIT = 80                 # motif strftime personnalisé, en caractères

STATUS_RENAME = "À renommer"
STATUS_OK = "Déjà conforme"
STATUS_SKIPPED = "Ignoré (décoché)"
STATUS_NO_DATE = "Sans date — ignoré"
STATUS_INVALID = "Nom invalide — ignoré"
SOURCE_META = "métadonnées"
SOURCE_MTIME = "date de modification (à vérifier)"
TAG_BY_STATUS = {STATUS_RENAME: "ok", STATUS_OK: "info", STATUS_SKIPPED: "", STATUS_NO_DATE: "err",
                 STATUS_INVALID: "err"}

TEMP_PREFIX = ".azimut_tmp_"
RECOVERY_PREFIX = "azimut_recupere_"
_PARASITE_PREFIXES = ("._", TEMP_PREFIX)
MAX_FILENAME_BYTES = 255
_WINDOWS_RESERVED_RE = re.compile(
    r"^(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³]|CONIN\$|CONOUT\$)$", re.IGNORECASE)


# ── Lecture des dates (ExifTool) ──────────────────────────────────────

def read_command(exiftool: str | Path, argfile: str | Path) -> list[str]:
    """Commande de lecture des seuls tags de date, pour une liste de fichiers (fichier d'arguments UTF-8)."""
    return [str(exiftool), "-json", "-m", "-q", "-charset", "filename=utf8", "-charset", "exiftool=utf8",
            *[f"-{t}" for t in DATE_TAGS], "-@", str(argfile)]


def parse_json_records(text: str) -> list[dict] | None:
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return None
    return data if isinstance(data, list) and all(isinstance(r, dict) for r in data) else None


def date_from_record(record: dict[str, Any]) -> datetime | None:
    """Première date valide parmi DATE_TAGS ; None si absente, illisible ou factice (1970, 1904…)."""
    for tag in DATE_TAGS:
        value = record.get(tag)
        if not value:
            continue
        m = _EXIF_DATE_RE.search(str(value))
        if not m:
            continue
        try:
            d = datetime(*(int(x) for x in m.groups()))
        except ValueError:
            continue
        if d.year < 1900 or d.date() in FAKE_DATES:
            continue
        return d
    return None


# ── Préfixe personnalisé ──────────────────────────────────────────────

# Fin de nom déjà au format produit par Azimut (idempotence, compteur _2 inclus)
_NAME_END = re.compile(r"[\s_\-]*(?:\d{4}-\d{2}-\d{2}(?:_\d{2}-\d{2}-\d{2})?|\d{8}_\d{6})(?:_\d{1,3})?$")
_EXT_NAMES = sorted((e[1:] for e in SUPPORTED_EXTS), key=len, reverse=True)
# Nom d'extension resté collé à la fin d'un ancien nom : « …_jpg », « … mp4 », « photo.jpeg »
_TRAILING_EXT = re.compile(r"[\s_.\-]+(?:" + "|".join(_EXT_NAMES) + r")$", re.IGNORECASE)
_TOKENS = [
    re.compile(r"(?<!\d)\d{4}[-_.]\d{2}[-_.]\d{2}[ _T-]\d{2}[-_.:]\d{2}[-_.:]\d{2}(?!\d)"),
    re.compile(r"(?<!\d)\d{2}[-_.]\d{2}[-_.]\d{4}(?!\d)"),
    re.compile(r"(?<!\d)\d{4}[-_.]\d{2}[-_.]\d{2}(?!\d)"),
    re.compile(r"(?<!\d)\d{2}[.:]\d{2}[.:]\d{2}(?!\d)"),
    re.compile(r"(?<![A-Za-z])WA\d+", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z])Screenshot(?:\s+at)?(?![A-Za-z])", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z])Capture\s+d[’']?[ée]cran(?:\s+à)?(?![A-Za-z])", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z])(?:FB_IMG|IMGP|IMG|VID|MOV|MVI|AUD|PTT|DSCN|DSCF|DSC|PXL|PANO|MVIMG|BURST|signal)"
               r"(?![A-Za-z])", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z])P(?=\d{6,7}(?!\d))"),
    re.compile(r"\d{4,}"),                      # compteurs d'appareil, epoch, années isolées…
    re.compile(r"\(\d+\)"),                     # « (1) » des doublons
]
_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _already_conforming(old_name: str, base: str, ext: str) -> bool:
    """Nom déjà au format produit : ``base + ext`` ou ``base_N.ext`` (N de 1 à 3 chiffres)."""
    if not old_name.startswith(base):
        return False
    rest = old_name[len(base):]
    if ext:
        if not rest.endswith(ext):
            return False
        rest = rest[:-len(ext)]
    return rest == "" or (rest.startswith("_") and rest[1:].isdecimal()
                          and 1 <= len(rest) - 1 <= 3)


def sanitize_prefix(text: str) -> str:
    """Rend un préfixe utilisable comme début de nom de fichier (tous systèmes)."""
    s = _ILLEGAL.sub("_", text or "")
    s = re.sub(r"\s{2,}", " ", s).strip(" _-.,")
    if not any(c.isalnum() for c in s):
        return ""
    return s[:100].rstrip(" .")


def extract_prefix(stem: str) -> str:
    """Partie « personnalisée » d'un nom : ce qui reste une fois retirés dates et noms génériques d'appareils."""
    s = stem
    while True:                                   # retire dates déjà posées et noms d'extension en fin de nom
        new = _TRAILING_EXT.sub("", _NAME_END.sub("", s))
        if new == s:
            break
        s = new
    if s.lower() in _EXT_NAMES:
        return ""
    for rx in _TOKENS:
        s = rx.sub(" ", s)
    s = re.sub(r"_{2,}", "_", s)
    if re.fullmatch(r"[\d\s_\-.]*", s):          # il ne reste qu'un compteur (« IMG_12 », « IMG_001 »)
        return ""
    return sanitize_prefix(s)


def type_acronym(ext: str) -> str:
    """IMG / VID / AUD selon l'extension réelle du fichier."""
    ext = ext.lower()
    if ext in VIDEO_EXTS:
        return ACRONYM_VIDEO
    if ext in AUDIO_EXTS:
        return ACRONYM_AUDIO
    return ACRONYM_IMAGE


def build_base(prefix: str, when: datetime, fmt: str, acronym: str = "") -> str:
    """[ACRONYME_][préfixe_]date"""
    return "_".join(p for p in (acronym, prefix, format_date(when, fmt)) if p)


# ── Lignes et calcul des nouveaux noms ────────────────────────────────

@dataclass
class RenameRow:
    path: Path
    old_name: str
    date_meta: datetime | None = None
    date_mtime: datetime | None = None
    auto_prefix: str = ""
    prefix: str = ""
    checked: bool = True
    date: datetime | None = None
    source: str = ""
    new_name: str = ""
    status: str = ""
    issue: str = ""                         # raison d'un statut « Nom invalide »
    base: str = field(default="", repr=False)
    ext: str = field(default="", repr=False)

    @property
    def folder(self) -> Path:
        return self.path.parent

    @property
    def new_path(self) -> Path:
        return self.folder / (self.new_name or self.old_name)


@dataclass(frozen=True)
class Options:
    fmt: str = DEFAULT_FORMAT
    keep_prefix: bool = True
    add_type: bool = True
    use_mtime: bool = False
    template: str = ""                       # modèle libre ; vide = comportement historique
    date_pattern: str = ""                   # format personnalisé (strftime) quand fmt == "custom"


_INVALID_FILENAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
# Directives strftime acceptées : communes à tous les systèmes (le nom reste le même partout).
_ALLOWED_DIRECTIVES = frozenset("aAbBdHIjmMpSUwWyYzZf")
_TEMPLATE_TOKEN = re.compile(r"\{(date|prefix|type|index)\}")


def is_valid_date_pattern(pattern: str) -> bool:
    """Vrai si le format personnalisé n'utilise que des jetons connus et donne une date lisible."""
    pat = (pattern or "").strip()
    if not pat or len(pat) > CUSTOM_PATTERN_LIMIT:
        return False
    has_date = False
    i = 0
    while i < len(pat):
        if pat[i] != "%":
            i += 1
            continue
        if i + 1 >= len(pat):
            return False
        directive = pat[i + 1]
        if directive == "%":
            i += 2
            continue
        if directive not in _ALLOWED_DIRECTIVES:
            return False
        has_date = True
        i += 2
    if not has_date:
        return False
    try:
        sample = datetime(2008, 6, 15, 14, 30, 0).strftime(pat)
    except (ValueError, OSError):
        return False
    return bool(sample.strip())


def resolve_date_format(fid: str, pattern: str = "") -> str:
    """Motif strftime retenu : format personnalisé s'il est valide, sinon format par défaut."""
    if fid == DATE_FORMAT_CUSTOM and is_valid_date_pattern(pattern):
        return pattern.strip()
    return DATE_FORMATS.get(fid, DATE_FORMATS[DEFAULT_FORMAT])[1]


def format_date(when: datetime, fmt: str) -> str:
    """Rend la date pour un nom de fichier, sans caractère interdit (ex. « / » devient « _ »)."""
    try:
        text = when.strftime(fmt)
    except (ValueError, OSError, UnicodeError):
        text = ""
    text = _INVALID_FILENAME.sub("_", text).strip(" .")
    if not text:                                  # format vide ou réduit à des séparateurs
        try:
            text = when.strftime(DATE_FORMATS[DEFAULT_FORMAT][1])
        except (ValueError, OSError, UnicodeError):
            text = ""
        text = _INVALID_FILENAME.sub("_", text).strip(" .") or "date"
    return text


def render_template(template: str, when: datetime, *, prefix: str = "", acronym: str = "",
                    index: int = 1, fmt: str = "%Y-%m-%d") -> str:
    """Rend un modèle de nom : {date}, {prefix}, {type}, {index}.

    Les jetons sont remplacés en une seule passe : un préfixe contenant « {type} » reste
    littéral au lieu d'être réinterprété. Les caractères interdits deviennent « _ », les
    séparateurs « _ » doublés sont fusionnés (préfixe vide), et un modèle vide ou réduit à
    des séparateurs retombe sur le nom historique.
    """
    values = {"date": format_date(when, fmt), "prefix": str(prefix or ""),
              "type": str(acronym or ""), "index": f"{index:03d}"}
    text = _TEMPLATE_TOKEN.sub(lambda m: values[m.group(1)], str(template or ""))
    text = _INVALID_FILENAME.sub("_", text)
    text = re.sub(r"_{2,}", "_", text).strip(" .")
    return text or build_base(prefix, when, fmt, acronym)


def filename_problem(name: str) -> str | None:
    """Raison pour laquelle ``name`` n'est pas un nom de fichier sûr, ou None s'il convient."""
    if not isinstance(name, str) or not name:
        return "nom vide"
    if name in (".", ".."):
        return "nom réservé par le système"
    if name.startswith("."):
        return "nom commençant par un point (fichier caché)"
    if name.endswith((" ", ".")):
        return "nom terminé par un espace ou un point (interdit sous Windows)"
    if _INVALID_FILENAME.search(name):
        return "caractère interdit dans un nom de fichier"
    try:
        size = len(name.encode("utf-8"))
    except UnicodeEncodeError:
        return "caractères non encodables en UTF-8"
    if size > MAX_FILENAME_BYTES:
        return f"nom trop long ({size} octets, maximum {MAX_FILENAME_BYTES})"
    stem = name.split(".", 1)[0].rstrip(" .")
    if _WINDOWS_RESERVED_RE.match(stem):
        return f"nom réservé sous Windows (« {stem} »)"
    return None


def _effective_prefix(r: RenameRow, fmt: str, cache: dict[str, str]) -> str:
    """Préfixe automatique, sans la date déjà rendue par le format courant (idempotence)."""
    source = r.prefix
    if source == r.auto_prefix and r.date and r.ext:
        stem = r.old_name[:-len(r.ext)]
        date_text = format_date(r.date, fmt)
        if date_text and stem.lower().endswith(date_text.lower()):
            source = extract_prefix(stem[:-len(date_text)])
    if source not in cache:
        cache[source] = sanitize_prefix(source)
    return cache[source]


def _entry_counts(raw: object, folder: str) -> dict[str, int]:
    """Noms présents dans un dossier, en minuscules, avec leur multiplicité.

    Accepte l'ancien format ``set`` (minuscules) et le nouveau ``dict`` nom → nombre.
    Pour un ancien ensemble, un homonyme différant seulement par la casse aurait été
    fusionné : on relit alors le dossier réel pour retrouver le compte exact.
    """
    counts: dict[str, int] = {}
    if isinstance(raw, dict):
        for name, count in raw.items():
            if isinstance(count, int) and not isinstance(count, bool) and count > 0:
                key = str(name).lower()
                counts[key] = counts.get(key, 0) + count
        return counts
    for name in raw or ():
        key = str(name).lower()
        counts[key] = counts.get(key, 0) + 1
    try:
        actual: dict[str, int] = {}
        for disk_name in os.listdir(folder):
            key = disk_name.lower()
            actual[key] = actual.get(key, 0) + 1
        for key in list(counts):
            if actual.get(key, 0) > counts[key]:
                counts[key] = actual[key]
    except OSError as exc:
        _log.debug("Noms du dossier non relus (%s) : %s", folder, exc)
    return counts


def compute_names(rows: Sequence[RenameRow], entries: dict[str, Any], options: Options) -> None:
    """Met à jour en place date, source, new_name et status de chaque ligne.

    Les collisions (même nom dans le même dossier) reçoivent un compteur _2, _3… ; un nom déjà pris par un
    fichier qui ne bouge pas n'est jamais écrasé. ``entries`` : noms (en minuscules) présents par dossier.
    """
    fmt = resolve_date_format(options.fmt, options.date_pattern)
    template = options.template.strip()
    by_folder: dict[str, list[RenameRow]] = defaultdict(list)
    prefix_cache: dict[str, str] = {}
    date_cache: dict[datetime, str] = {}
    for r in rows:
        r.new_name = r.old_name
        r.issue = ""
        if r.date_meta:
            r.date, r.source = r.date_meta, SOURCE_META
        elif options.use_mtime and r.date_mtime:
            r.date, r.source = r.date_mtime, SOURCE_MTIME
        else:
            r.date, r.source, r.status = None, "", STATUS_NO_DATE
            continue
        r.ext = file_suffix(r.old_name)
        prefix = _effective_prefix(r, fmt, prefix_cache) if options.keep_prefix else ""
        acronym = type_acronym(r.ext) if options.add_type else ""
        if template:
            # Le numéro d'ordre n'est connu qu'après le tri du dossier : on planifie
            # toutes les lignes cochées, puis on rend le modèle dans la seconde passe.
            if not r.checked:
                r.status = STATUS_SKIPPED
            else:
                r.status = STATUS_RENAME
                by_folder[str(r.path.parent)].append(r)
            continue
        if r.date not in date_cache:
            date_cache[r.date] = format_date(r.date, fmt)
        r.base = "_".join(p for p in (acronym, prefix, date_cache[r.date]) if p)
        if _already_conforming(r.old_name, r.base, r.ext):
            r.status = STATUS_OK                    # déjà conforme : nom identique, ou identique + compteur _N
        elif not r.checked:
            r.status = STATUS_SKIPPED
        else:
            r.status = STATUS_RENAME
            by_folder[str(r.path.parent)].append(r)

    for folder, todo in by_folder.items():
        taken = _entry_counts(entries.get(folder, ()), folder)
        for r in todo:                              # ces fichiers vont libérer leur nom
            old_key = r.old_name.lower()
            count = taken.get(old_key, 0)
            if count > 1:
                taken[old_key] = count - 1          # un homonyme immobile (casse) garde le nom
            elif count == 1:
                del taken[old_key]
        ordered = sorted(todo, key=lambda x: (x.date or datetime.min, x.old_name.lower()))
        next_suffix: dict[tuple[str, str], int] = {}
        for position, r in enumerate(ordered, 1):
            if template:
                prefix = _effective_prefix(r, fmt, prefix_cache) if options.keep_prefix else ""
                acronym = type_acronym(r.ext) if options.add_type else ""
                r.base = render_template(template, r.date, prefix=prefix, acronym=acronym,
                                         index=position, fmt=fmt)
            # Le prochain compteur libre est mémorisé par radical : sans lui, chaque
            # ligne repartait de 1 et un lot au même horodatage devenait quadratique.
            key = (r.base, r.ext)
            n = next_suffix.get(key, 1)
            name = r.base + r.ext if n == 1 else f"{r.base}_{n}{r.ext}"
            while taken.get(name.lower(), 0) > 0:
                n += 1
                name = f"{r.base}_{n}{r.ext}"
            next_suffix[key] = n + 1
            r.new_name = name
            problem = filename_problem(name)
            if problem:
                r.status, r.issue = STATUS_INVALID, problem
                continue
            lower_name = name.lower()
            taken[lower_name] = taken.get(lower_name, 0) + 1
            if name == r.old_name:
                r.status = STATUS_OK


# ── Inventaire ────────────────────────────────────────────────────────

@dataclass
class Inventory:
    files: list[Path] = field(default_factory=list)
    ignored: dict[str, int] = field(default_factory=dict)        # extension → nombre
    parasites: int = 0
    unreadable: list[Path] = field(default_factory=list)
    missing: list[Path] = field(default_factory=list)


def list_files(folder: Path, recursive: bool = True, cancel: Callable[[], bool] | None = None) -> Inventory:
    """Inventaire d'un dossier ; les fichiers et dossiers cachés (nom en « . ») sont ignorés."""
    inv = Inventory()
    folder = Path(os.path.abspath(os.path.expanduser(os.fspath(folder))))
    for path in iter_files(folder, recursive=recursive, extensions=None, skip_hidden=True, cancel=cancel,
                           on_error=lambda directory, _exc: inv.unreadable.append(directory)):
        if path.name.startswith(_PARASITE_PREFIXES):
            inv.parasites += 1
        elif path.suffix.lower() in SUPPORTED_EXTS:
            inv.files.append(path)
        else:
            key = path.suffix.lower() or "(sans extension)"
            inv.ignored[key] = inv.ignored.get(key, 0) + 1
    inv.files.sort()
    return inv


def _absolute(value: object) -> Path | None:
    """Chemin absolu développé, ou None si la valeur n'en est pas un."""
    try:
        text = os.fspath(value)                       # type: ignore[arg-type]
    except TypeError:
        return None
    if not isinstance(text, str):
        try:
            text = os.fsdecode(text)
        except (TypeError, ValueError):
            return None
    try:
        return Path(os.path.abspath(os.path.expanduser(text)))
    except (OSError, ValueError):
        return None


def _within(path: Path, root: Path) -> bool:
    """Vrai si ``path`` est ``root`` ou se trouve dedans (casse ignorée sous Windows et macOS)."""
    p = path_key(path)
    r = path_key(root)
    return p == r or p.startswith(r.rstrip(os.sep) + os.sep)


def list_paths(paths: Iterable[Path | str], recursive: bool = True,
               cancel: Callable[[], bool] | None = None) -> Inventory:
    """Inventaire de chemins choisis : fichiers précis et/ou dossiers, sans doublon.

    Un fichier sélectionné explicitement est traité seul (ses voisins ne sont pas ajoutés).
    Les dossiers sont parcourus comme ``list_files`` ; un chemin absent est signalé dans
    ``missing`` au lieu de basculer sur son dossier parent.
    """
    inv = Inventory()
    targets: list[Path] = []
    seen_targets: set[str] = set()
    for raw in paths:
        if cancel and cancel():
            return inv
        p = _absolute(raw)
        if p is None:
            continue
        key = path_key(p)
        if key in seen_targets:
            continue
        seen_targets.add(key)
        targets.append(p)

    dirs: list[Path] = []
    explicit_files: list[Path] = []
    for p in targets:
        if p.is_dir():
            dirs.append(p)
        elif p.is_file():
            explicit_files.append(p)
        else:
            inv.missing.append(p)

    if recursive and len(dirs) > 1:                   # un sous-dossier déjà parcouru par un parent est redondant
        kept: list[Path] = []
        for folder in sorted(dirs, key=lambda d: len(str(d))):
            covered = False
            for parent in kept:
                if not _within(folder, parent):
                    continue
                try:
                    rel = folder.relative_to(parent)
                except ValueError:
                    continue
                if not any(part.startswith(".") for part in rel.parts):
                    covered = True                    # les dossiers cachés ne sont pas parcourus par le parent
                    break
            if covered:
                continue
            kept.append(folder)
        dirs = kept

    seen_files: set[str] = set()

    real_dirs: dict[str, str] = {}

    def file_key(path: Path) -> str:
        # Les liens sont exclus du parcours : seul le dossier parent peut être un lien.
        # Mettre son realpath en cache évite un realpath par fichier (PERF-101).
        absolute = os.path.abspath(str(path))
        parent = os.path.dirname(absolute)
        real_parent = real_dirs.get(parent)
        if real_parent is None:
            try:
                real_parent = os.path.realpath(parent)
            except OSError:
                real_parent = parent
            real_dirs[parent] = real_parent
        try:
            return fold_path_case(os.path.join(real_parent, os.path.basename(absolute)))
        except (OSError, ValueError):
            return fold_path_case(absolute)

    def add_explicit(path: Path) -> None:
        if path.is_symlink():                         # renommer un lien n'est pas géré par le moteur
            return
        key = file_key(path)
        if key in seen_files:
            return
        seen_files.add(key)
        if path.name.startswith(_PARASITE_PREFIXES):
            inv.parasites += 1
        elif path.suffix.lower() in SUPPORTED_EXTS:
            inv.files.append(path)
        else:
            ext = path.suffix.lower() or "(sans extension)"
            inv.ignored[ext] = inv.ignored.get(ext, 0) + 1

    def scanned_by_folder(path: Path, folder: Path) -> bool:
        """Vrai si le parcours du dossier a déjà vu ce fichier (hors cachés et liens)."""
        if not _within(path, folder) or (not recursive and path.parent != folder):
            return False
        if path.is_symlink():
            return False
        try:
            rel = path.relative_to(folder)
        except ValueError:
            return False
        return not any(part.startswith(".") for part in rel.parts)

    for folder in dirs:
        if cancel and cancel():
            break
        sub = list_files(folder, recursive=recursive, cancel=cancel)
        for path in sub.files:
            key = file_key(path)
            if key not in seen_files:
                seen_files.add(key)
                inv.files.append(path)
        for ext, count in sub.ignored.items():
            inv.ignored[ext] = inv.ignored.get(ext, 0) + count
        inv.parasites += sub.parasites
        inv.unreadable.extend(sub.unreadable)
    for path in explicit_files:
        if cancel and cancel():
            break
        # Un fichier déjà couvert par un dossier choisi (y compris ignoré par extension) n'est pas recompté.
        if any(scanned_by_folder(path, folder) for folder in dirs):
            continue
        add_explicit(path)
    inv.files.sort()
    return inv


def common_base(paths: Iterable[Path | str]) -> Path | None:
    """Dossier de base commun aux chemins choisis (pour afficher des chemins relatifs)."""
    bases: list[str] = []
    for raw in paths:
        p = _absolute(raw)
        if p is None:
            continue
        try:
            bases.append(str(p if p.is_dir() else p.parent))
        except OSError:
            continue
    if not bases:
        return None
    if len(bases) == 1:
        return Path(bases[0])
    try:
        return Path(os.path.commonpath(bases))
    except (ValueError, OSError):
        return None


def folder_entries(rows: Iterable[RenameRow]) -> dict[str, dict[str, int]]:
    """Noms (minuscules) présents dans chaque dossier, avec leur nombre, tous types confondus."""
    entries: dict[str, dict[str, int]] = {}
    for r in rows:
        key = str(r.folder)
        if key not in entries:
            counts: dict[str, int] = {}
            try:
                for name in os.listdir(r.folder):
                    low = name.lower()
                    counts[low] = counts.get(low, 0) + 1
            except OSError as exc:
                _log.debug("Noms du dossier non listés (%s) : %s", r.folder, exc)
            entries[key] = counts
    return entries


def make_row(path: Path, meta: datetime | None) -> RenameRow:
    try:
        mtime = datetime.fromtimestamp(path.stat().st_mtime).replace(microsecond=0)
    except (OSError, OverflowError, ValueError):
        mtime = None
    prefix = extract_prefix(path.stem)
    return RenameRow(path=path, old_name=path.name, date_meta=meta, date_mtime=mtime, auto_prefix=prefix,
                     prefix=prefix, checked=meta is not None, new_name=path.name)


# ── Exécution sûre des renommages ─────────────────────────────────────

def resolve_path(path: Path) -> Path | None:
    """Le chemin s'il existe (essai NFC/NFD pour les accents), sinon None."""
    if path.exists():
        return path
    for form in ("NFC", "NFD"):
        alt = Path(unicodedata.normalize(form, str(path)))
        if alt != path and alt.exists():
            return alt
    return None


def _noop_log(_level: str, _text: str) -> None: ...

def _noop_progress(_done: int, _total: int, _name: str) -> None: ...


def _short_suffix(path: Path, limit: int = 48) -> str:
    """Extension conservée pour un nom temporaire ou de récupération, si elle tient dans la limite."""
    suffix = path.suffix
    try:
        if len(os.fsencode(suffix)) <= limit:
            return suffix
    except (OSError, UnicodeError) as exc:
        _log.debug("Extension non conservée pour %s : %s", path, exc)
    return ""


def _recovery_path(original: Path) -> Path | None:
    """Nom visible et libre pour un fichier dont le nom d'origine n'a pas pu être rétabli."""
    suffix = _short_suffix(original)
    for _ in range(8):
        candidate = original.with_name(f"{RECOVERY_PREFIX}{uuid.uuid4().hex[:12]}{suffix}")
        if not os.path.lexists(candidate):
            return candidate
    return None


def _relocate_name(src: Path, original: Path) -> tuple[Path | None, str]:
    """Remet ``src`` sous ``original`` ou sous un nom de récupération ; renvoie son emplacement réel."""
    try:
        move_no_replace(src, original)
        return original, ""
    except OSError as exc:
        detail = str(exc)
        recovery = _recovery_path(original)
        if recovery is not None:
            try:
                move_no_replace(src, recovery)
            except OSError as exc2:
                detail = str(exc2)
            else:
                return recovery, f"nom d'origine non rétabli ({detail}) ; fichier conservé sous « {recovery.name} »"
        return (src if os.path.lexists(src) else None,
                f"nom d'origine non rétabli ({detail}) ; fichier laissé sous « {src.name} »")


def execute_renames(pairs: Sequence[tuple[int, Path, Path]], *, cancel: Callable[[], bool] = lambda: False,
                    log: Callable[[str, str], None] = _noop_log,
                    progress: Callable[[int, int, str], None] = _noop_progress,
                    restore: bool = False,
                    locations: dict[int, Path] | None = None) -> dict[int, tuple[bool, str]]:
    """Renomme sans jamais écraser. ``pairs`` : (id, source, destination), destination dans le même dossier.

    Si la destination est occupée par un fichier qui doit lui-même être renommé (chaîne, permutation), on passe
    par un nom temporaire ; une situation sans issue remet les noms d'origine. ``restore=True`` (annulation)
    saute les règles de portabilité pour rendre un nom d'origine pourtant valide sur ce système.
    Retourne {id: (ok, erreur)}.
    """
    with deferred_dir_sync():
        return _execute_renames(pairs, cancel=cancel, log=log, progress=progress,
                                restore=restore, locations=locations)


def _execute_renames(pairs: Sequence[tuple[int, Path, Path]], *, cancel: Callable[[], bool] = lambda: False,
                     log: Callable[[str, str], None] = _noop_log,
                     progress: Callable[[int, int, str], None] = _noop_progress,
                     restore: bool = False,
                     locations: dict[int, Path] | None = None) -> dict[int, tuple[bool, str]]:
    results: dict[int, tuple[bool, str]] = {}
    items: list[list] = []                        # [id, source, destination, passé par un temporaire ?, origine]
    cancelled_validation = False

    def clear_locations() -> None:
        # Validation ou prépasses interrompues : aucun déplacement n'a eu lieu, les
        # chemins résolus ne doivent pas être pris pour des emplacements de reprise.
        if locations is not None:
            for idx, _src, _dst in pairs:
                locations.pop(idx, None)
    for position, (idx, src, dst) in enumerate(pairs):
        if position % 64 == 0 and cancel():
            cancelled_validation = True
            break
        # Cas nominal : un seul stat remplace exists + is_file ; le repli NFC/NFD reste inchangé.
        try:
            regular = stat.S_ISREG(os.stat(src).st_mode)
        except (OSError, ValueError):
            regular = False
        if regular:
            resolved: Path | None = src
        else:
            resolved = resolve_path(src)
            if resolved is None or not resolved.is_file():
                resolved = None
        if resolved is None:
            results[idx] = (False, "fichier introuvable")
            log("ERR", f"Introuvable : {src}")
            continue
        try:
            dst = Path(dst)
            dst_parent = path_key(dst.parent)
            src_parent = path_key(resolved.parent)
            name = dst.name
        except (OSError, TypeError, ValueError) as exc:
            results[idx] = (False, f"destination invalide : {exc}")
            log("ERR", f"Destination invalide pour {src} : {exc}")
            continue
        if restore:
            problem = ("nom de destination invalide"
                       if not name or name in (".", "..") or "\x00" in name else None)
        else:
            problem = filename_problem(name)
        if problem:
            results[idx] = (False, f"destination invalide : {problem}")
            log("ERR", f"Destination invalide pour {src} : {problem}")
            continue
        if dst_parent != src_parent:
            message = "destination hors du dossier source"
            results[idx] = (False, message)
            log("ERR", f"{src.name} : {message}")
            continue
        items.append([idx, resolved, dst, False, resolved])
        if locations is not None:
            locations[idx] = resolved
    if cancelled_validation:
        clear_locations()
        for idx, _src, _dst in pairs:
            results.setdefault(idx, (False, "annulé"))
        return results
    total, done = len(items), 0
    pending: set[int] = set(range(total))
    finished: set[int] = set()

    def finish_slot(slot: int, ok: bool, err: str, name: str) -> None:
        nonlocal done
        if slot in finished:
            return
        finished.add(slot)
        pending.discard(slot)
        results[items[slot][0]] = (ok, err)
        if ok and locations is not None:
            locations[items[slot][0]] = items[slot][2]
        done += 1
        progress(done, total, name)

    def move_to_temp(item: list) -> tuple[Path | None, str | None]:
        src = item[1]
        suffix = _short_suffix(src)
        for _attempt in range(6):
            trial = src.with_name(f"{TEMP_PREFIX}{uuid.uuid4().hex[:12]}{suffix}")
            if os.path.lexists(trial):
                continue
            try:
                move_no_replace(src, trial)
            except FileExistsError:            # nom temporaire apparu entre-temps : on réessaie
                continue
            except OSError as exc:
                return None, str(exc)
            if locations is not None:
                locations[item[0]] = trial
            return trial, None
        return None, "impossible de créer un nom temporaire"

    queue: deque[int] = deque(range(total))
    in_queue: set[int] = set(queue)
    waiters: dict[str, set[int]] = defaultdict(set)

    def enqueue(slot: int) -> None:
        if slot in pending and slot not in finished and slot not in in_queue:
            queue.append(slot)
            in_queue.add(slot)

    def wake(path: Path) -> None:
        for slot in sorted(waiters.pop(path_key(path), set())):
            enqueue(slot)

    def restore_after_temp(slot: int, src: Path, origin: Path, exc: OSError) -> None:
        final, detail = _relocate_name(src, origin)
        if locations is not None and final is not None:
            locations[items[slot][0]] = final
        message = str(exc) + (f" — {detail}" if detail else "")
        log("ERR", f"{origin.name} : {message}")
        finish_slot(slot, False, message, origin.name)

    def case_only(slot: int) -> None:
        it = items[slot]
        src, dst, origin = it[1], it[2], it[4]
        if os.path.lexists(dst):
            try:
                same = os.path.samefile(src, dst)
            except OSError:
                same = False
            if not same:
                waiters[path_key(dst)].add(slot)
                return
        tmp, error = move_to_temp(it)
        if tmp is None:
            message = error or "impossible de créer un nom temporaire"
            log("ERR", f"{origin.name} : {message}")
            finish_slot(slot, False, message, origin.name)
            return
        it[1], it[3] = tmp, True
        try:
            move_no_replace(tmp, dst)
        except OSError as exc:
            restore_after_temp(slot, tmp, origin, exc)
            return
        log("OK", f"{origin.name}  →  {dst.name}")
        finish_slot(slot, True, "", dst.name)
        wake(src)

    def cancel_before_moves() -> dict[int, tuple[bool, str]]:
        clear_locations()
        for idx, _src, _dst in pairs:
            results.setdefault(idx, (False, "annulé"))
        return results

    # Un maillon dont la destination est tenue par un fichier hors lot ne doit pas partir
    # en temporaire : le reste de la chaîne bloquée derrière lui serait perdu.
    source_slots: dict[str, int] = {}
    for slot, it in enumerate(items):
        if slot % 64 == 0 and cancel():
            return cancel_before_moves()
        source_slots.setdefault(path_key(it[1]), slot)
    blocked_slots: set[int] = set()
    dependencies: dict[int, int] = {}
    for slot, it in enumerate(items):
        if slot % 64 == 0 and cancel():
            return cancel_before_moves()
        dst = it[2]
        if not os.path.lexists(dst):
            continue
        holder = source_slots.get(path_key(dst))
        if holder is None:
            try:
                same = os.path.samefile(it[1], dst)
            except OSError:
                same = False
            if not same:                 # un changement de casse sur FS insensible reste traité
                blocked_slots.add(slot)
        elif holder != slot:
            dependencies[slot] = holder
    reverse_dependencies: dict[int, list[int]] = defaultdict(list)
    for slot, holder in dependencies.items():
        reverse_dependencies[holder].append(slot)
    blocked_queue = deque(blocked_slots)
    while blocked_queue:
        holder = blocked_queue.popleft()
        for slot in reverse_dependencies.get(holder, ()):
            if slot not in blocked_slots:
                blocked_slots.add(slot)
                blocked_queue.append(slot)
    for slot in sorted(blocked_slots):
        it = items[slot]
        message = "destination déjà occupée"
        log("ERR", f"{it[4].name} : {message}")
        finish_slot(slot, False, message, it[4].name)

    candidate_cursor = 0
    while pending and not cancel():
        while queue and not cancel():
            slot = queue.popleft()
            in_queue.discard(slot)
            if slot not in pending or slot in finished:
                continue
            it = items[slot]
            src, dst, used_temp, origin = it[1], it[2], it[3], it[4]
            if (not used_temp and str(src) != str(dst)
                    and str(src).lower() == str(dst).lower()):
                case_only(slot)
                continue
            if os.path.lexists(dst):
                waiters[path_key(dst)].add(slot)
                continue
            try:
                move_no_replace(src, dst)       # os.rename écraserait sous POSIX (AZ-010)
            except FileExistsError:
                waiters[path_key(dst)].add(slot)
                continue
            except OSError as exc:
                if used_temp:
                    restore_after_temp(slot, src, origin, exc)
                else:
                    log("ERR", f"{origin.name} : {exc}")
                    finish_slot(slot, False, str(exc), origin.name)
                continue
            log("OK", f"{origin.name}  →  {dst.name}")
            finish_slot(slot, True, "", dst.name)
            wake(src)
        if not pending or cancel():
            break
        # File vide mais éléments bloqués : on dégage le premier maillon non temporaire.
        candidate = None
        while candidate_cursor < total:
            slot = candidate_cursor
            if slot in pending and not items[slot][3]:
                candidate = slot
                break
            candidate_cursor += 1
        if candidate is None:                  # tout est déjà passé par un temporaire : situation bloquée
            for slot in sorted(pending):
                it = items[slot]
                origin = it[4]
                if it[3] and not os.path.lexists(it[2]):
                    try:
                        move_no_replace(it[1], it[2])
                    except OSError as exc:
                        _log.debug("Dernier déplacement impossible (%s → %s) : %s",
                                   it[1], it[2], exc)
                    else:
                        log("OK", f"{origin.name}  →  {it[2].name}")
                        finish_slot(slot, True, "", it[2].name)
                        continue
                if it[3]:
                    final, detail = _relocate_name(it[1], origin)
                    if locations is not None and final is not None:
                        locations[it[0]] = final
                else:
                    detail = ""
                message = "destination déjà occupée" + (f" — {detail}" if detail else "")
                log("ERR", f"{origin.name} : {message}")
                finish_slot(slot, False, message, origin.name)
            break
        it = items[candidate]
        old_src = it[1]
        tmp, error = move_to_temp(it)
        if tmp is None:
            message = error or "impossible de créer un nom temporaire"
            log("ERR", f"{it[4].name} : {message}")
            finish_slot(candidate, False, message, it[4].name)
            continue
        it[1], it[3] = tmp, True
        wake(old_src)
        enqueue(candidate)
    # Arrêt demandé : terminer un temporaire vers sa destination si elle est libre, sinon le restaurer.
    for slot in sorted(pending):
        it = items[slot]
        if not it[3]:
            finish_slot(slot, False, "annulé", it[4].name)
            continue
        origin, dst = it[4], it[2]
        if not os.path.lexists(dst):
            try:
                move_no_replace(it[1], dst)
            except OSError as exc:
                restore_after_temp(slot, it[1], origin, exc)
                continue
            log("OK", f"{origin.name}  →  {dst.name}")
            finish_slot(slot, True, "", dst.name)
            continue
        final, detail = _relocate_name(it[1], origin)
        if locations is not None and final is not None:
            locations[it[0]] = final
        if detail:
            log("ERR", f"{origin.name} : {detail}")
            finish_slot(slot, False, detail, origin.name)
        else:
            finish_slot(slot, False, "annulé", origin.name)
    return results

# ── Journal d'annulation ──────────────────────────────────────────────

def _file_identity(path: Path) -> dict[str, int] | None:
    """Taille et date de modification d'un fichier, pour vérifier une paire au moment d'annuler."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return {"size": int(st.st_size), "mtime_ns": int(st.st_mtime_ns)}


def undo_record(pairs: Sequence[tuple[Path, Path]], timestamp: str, *, after: bool = False) -> dict:
    """Enregistrement stockable : (ancien chemin, nouveau chemin) et identité du fichier renommé.

    ``after=False`` (journal écrit avant le renommage) lit l'identité de l'ancien chemin ;
    ``after=True`` (journal final après renommage) lit celle du nouveau chemin.
    """
    entries: list[dict] = []
    for old, new in pairs:
        entry: dict[str, object] = {"old": str(old), "new": str(new)}
        primary, fallback = (new, old) if after else (old, new)
        identity = _file_identity(primary)
        if identity is None and fallback != primary:
            identity = _file_identity(fallback)
        if identity is not None:
            entry.update(identity)
        entries.append(entry)
    return {"timestamp": timestamp, "pairs": entries}


def undo_entries(record: object) -> list[dict]:
    """Paires valides d'un enregistrement d'annulation (tolérant aux documents mal formés)."""
    if not isinstance(record, dict):
        return []
    pairs = record.get("pairs")
    if not isinstance(pairs, list):
        return []
    out: list[dict] = []
    for entry in pairs:
        if not isinstance(entry, dict):
            continue
        old, new = entry.get("old"), entry.get("new")
        if not isinstance(old, str) or not isinstance(new, str) or not old or not new:
            continue
        if old == new or "\x00" in old or "\x00" in new:
            continue
        out.append(entry)
    return out


def undo_remaining_entries(record: object, restored_ids: Iterable[int],
                           locations: dict[int, Path] | None = None) -> list[dict]:
    """Paires de l'enregistrement dont l'annulation n'a pas encore réussi (ordre d'origine)."""
    entries = undo_entries(record)
    restored = set(restored_ids)
    remaining: list[dict] = []
    for i, entry in enumerate(reversed(entries)):
        if i in restored:
            continue
        if locations is not None and i in locations:
            actual = Path(locations[i])
            if str(actual) != entry.get("new") and os.path.lexists(actual):
                entry = dict(entry)
                entry["new"] = str(actual)
        remaining.append(entry)
    remaining.reverse()
    return remaining


def _index_temporaries(folder: Path, check: Callable[[], bool] | None = None
                       ) -> dict[tuple[int, int], list[Path]] | None:
    """Indexe les temporaires cachés d'un dossier par (taille, mtime_ns).

    ``check`` est consulté tous les 256 fichiers parcourus ; s'il renvoie vrai,
    l'indexation s'arrête et renvoie None (plan annulé sans rien renommer).
    """
    index: dict[tuple[int, int], list[Path]] = {}
    try:
        with os.scandir(folder) as entries:
            for position, entry in enumerate(entries):
                if check is not None and position % 256 == 0 and check():
                    return None
                if not entry.name.startswith(TEMP_PREFIX):
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                index.setdefault((st.st_size, st.st_mtime_ns), []).append(Path(entry.path))
    except OSError:
        return {}
    return index


def plan_undo(record: object, check: Callable[[], bool] | None = None
              ) -> tuple[list[tuple[int, Path, Path]], list[str]]:
    """Renommages inverses (id, nouveau → ancien), du dernier au premier, et liste des paires ignorées.

    Une paire est ignorée quand le « nouveau » fichier n'existe pas (le renommage n'a pas eu lieu, ou le fichier
    a été déplacé depuis) : on ne touche jamais à ce qui n'est pas là. Si un temporaire caché porte
    l'identité enregistrée du fichier et que son ancien nom est libre, il est remis à sa place.
    Un document mal formé ne lève pas. ``check`` est consulté toutes les 64 entrées ; s'il lève
    CancelledError, l'exception remonte sans rien renommer ; s'il renvoie vrai, le plan est abandonné.
    """
    plan: list[tuple[int, Path, Path]] = []
    skipped: list[str] = []
    temp_index: dict[Path, dict[tuple[int, int], list[Path]]] = {}
    for i, entry in enumerate(reversed(undo_entries(record))):
        if check is not None and i % 64 == 0 and check():
            return [], []
        try:
            old, new = Path(entry["old"]), Path(entry["new"])
            valid_identity = ("size" in entry or "mtime_ns" in entry)
            size, mtime_ns = entry.get("size"), entry.get("mtime_ns")
            if valid_identity:
                valid_identity = (isinstance(size, int) and not isinstance(size, bool)
                                  and isinstance(mtime_ns, int) and not isinstance(mtime_ns, bool))
            resolved = resolve_path(new)
            valid = (resolved is not None and resolved.is_file() and old.is_absolute() and new.is_absolute()
                     and path_key(old.parent) == path_key(new.parent))
            if valid and valid_identity:
                st = os.stat(resolved)
                valid = st.st_size == size and st.st_mtime_ns == mtime_ns
            if not valid and valid_identity and old.is_absolute() and new.is_absolute() \
                    and path_key(old.parent) == path_key(new.parent) \
                    and not os.path.lexists(old):
                folder = old.parent
                if folder not in temp_index:
                    index = _index_temporaries(folder, check)
                    if index is None:
                        return [], []
                    temp_index[folder] = index
                candidates = temp_index[folder].get((size, mtime_ns), [])
                temp = resolve_path(candidates[0]) if len(candidates) == 1 else None
                if temp is not None:
                    plan.append((i, temp, old))
                    continue
        except (OSError, ValueError):
            skipped.append(str(entry.get("new", ""))[:200])
            continue
        if not valid:
            skipped.append(new.name or str(new))
            continue
        plan.append((i, new, old))
    return plan, skipped


def plan_csv_lines(rows: Iterable[RenameRow]) -> list[list[str]]:
    header = ["chemin", "ancien_nom", "nouveau_nom", "date", "source", "statut"]
    out = [header]
    for r in rows:
        out.append([csv_safe(str(r.path)), csv_safe(r.old_name), csv_safe(r.new_name),
                    r.date.isoformat(sep=" ") if r.date else "", r.source, r.status])
    return out
