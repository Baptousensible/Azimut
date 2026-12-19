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
import unicodedata
import uuid
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from azimut.core.csvutil import csv_safe
from azimut.core.fsutil import file_suffix, iter_files, move_no_replace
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


def compute_names(rows: Sequence[RenameRow], entries: dict[str, set[str]], options: Options) -> None:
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
        taken = set(entries.get(folder, ()))
        for r in todo:                              # ces fichiers vont libérer leur nom
            taken.discard(r.old_name.lower())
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
            while name.lower() in taken:
                n += 1
                name = f"{r.base}_{n}{r.ext}"
            next_suffix[key] = n + 1
            r.new_name = name
            problem = filename_problem(name)
            if problem:
                r.status, r.issue = STATUS_INVALID, problem
                continue
            taken.add(name.lower())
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
    """Vrai si ``path`` est ``root`` ou se trouve dedans (comparaison insensible à la casse sous Windows)."""
    p = os.path.normcase(os.path.abspath(str(path)))
    r = os.path.normcase(os.path.abspath(str(root)))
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
        key = os.path.normcase(str(p))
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
            return os.path.normcase(os.path.join(real_parent, os.path.basename(absolute)))
        except (OSError, ValueError):
            return os.path.normcase(absolute)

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


def folder_entries(rows: Iterable[RenameRow]) -> dict[str, set[str]]:
    """Noms (minuscules) présents dans chaque dossier concerné, tous types de fichiers confondus."""
    entries: dict[str, set[str]] = {}
    for r in rows:
        key = str(r.folder)
        if key not in entries:
            try:
                entries[key] = {n.lower() for n in os.listdir(r.folder)}
            except OSError:
                entries[key] = set()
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


def _restore_name(src: Path, original: Path) -> str:
    """Remet ``src`` sous ``original`` ; en cas d'échec, le place sous un nom de récupération visible.

    Retourne une chaîne vide si le nom d'origine est rétabli, sinon un message qui indique où
    se trouve désormais le fichier (jamais un fichier caché introuvable).
    """
    try:
        move_no_replace(src, original)
        return ""
    except OSError as exc:
        detail = str(exc)
        recovery = _recovery_path(original)
        if recovery is not None:
            try:
                move_no_replace(src, recovery)
            except OSError as exc2:
                detail = str(exc2)
            else:
                return f"nom d'origine non rétabli ({detail}) ; fichier conservé sous « {recovery.name} »"
        return f"nom d'origine non rétabli ({detail}) ; fichier laissé sous « {src.name} »"


def execute_renames(pairs: Sequence[tuple[int, Path, Path]], *, cancel: Callable[[], bool] = lambda: False,
                    log: Callable[[str, str], None] = _noop_log,
                    progress: Callable[[int, int, str], None] = _noop_progress) -> dict[int, tuple[bool, str]]:
    """Renomme sans jamais écraser. ``pairs`` : (id, source, destination), destination dans le même dossier.

    Si la destination est occupée par un fichier qui doit lui-même être renommé (chaîne, permutation), on passe
    par un nom temporaire ; une situation sans issue remet les noms d'origine. Retourne {id: (ok, erreur)}.
    """
    results: dict[int, tuple[bool, str]] = {}
    waiting: list[list] = []                       # [id, source, destination, passé par un temporaire ?, origine]
    for idx, src, dst in pairs:
        resolved = resolve_path(src)
        if resolved is None or not resolved.is_file():
            results[idx] = (False, "fichier introuvable")
            log("ERR", f"Introuvable : {src}")
            continue
        try:
            dst = Path(dst)
            dst_parent = os.path.normcase(os.path.abspath(str(dst.parent)))
            src_parent = os.path.normcase(os.path.abspath(str(resolved.parent)))
        except (OSError, TypeError, ValueError) as exc:
            results[idx] = (False, f"destination invalide : {exc}")
            log("ERR", f"Destination invalide pour {src} : {exc}")
            continue
        problem = filename_problem(str(dst.name))
        if problem:
            results[idx] = (False, f"destination invalide : {problem}")
            log("ERR", f"Destination invalide pour {src} : {problem}")
            continue
        if dst_parent != src_parent:
            message = "destination hors du dossier source"
            results[idx] = (False, message)
            log("ERR", f"{src.name} : {message}")
            continue
        waiting.append([idx, resolved, dst, False, resolved])
    total, done = len(waiting), 0

    def finish(idx: int, ok: bool, err: str, name: str) -> None:
        nonlocal done
        results[idx] = (ok, err)
        done += 1
        progress(done, total, name)

    while waiting and not cancel():
        remaining, advanced = [], False
        for it in waiting:
            if cancel():
                remaining.append(it)
                continue
            idx, src, dst = it[0], it[1], it[2]
            if os.path.lexists(dst) or str(src).lower() == str(dst).lower():
                remaining.append(it)               # destination occupée / simple changement de casse
                continue
            try:
                move_no_replace(src, dst)       # os.rename écraserait sous POSIX (AZ-010)
                log("OK", f"{it[4].name}  →  {dst.name}")
                finish(idx, True, "", dst.name)
            except OSError as exc:
                log("ERR", f"{it[4].name} : {exc}")
                finish(idx, False, str(exc), it[4].name)
            advanced = True
        waiting = remaining
        if waiting and not advanced and not cancel():
            candidate = next((it for it in waiting if not it[3]), None)
            if candidate is None:                  # tout est déjà passé par un temporaire : situation bloquée
                for it in waiting:
                    detail = _restore_name(it[1], it[4])    # on remet le nom d'origine
                    message = "destination déjà occupée" + (f" — {detail}" if detail else "")
                    log("ERR", f"{it[4].name} : {message}")
                    finish(it[0], False, message, it[4].name)
                waiting = []
                break
            suffix = _short_suffix(candidate[1])
            tmp = None
            failed = False
            for _attempt in range(6):
                trial = candidate[1].with_name(f"{TEMP_PREFIX}{uuid.uuid4().hex[:12]}{suffix}")
                if os.path.lexists(trial):
                    continue
                try:
                    move_no_replace(candidate[1], trial)
                except FileExistsError:            # nom temporaire apparu entre-temps : on réessaie
                    continue
                except OSError as exc:
                    waiting.remove(candidate)
                    log("ERR", f"{candidate[4].name} : {exc}")
                    finish(candidate[0], False, str(exc), candidate[4].name)
                    failed = True
                    break
                tmp = trial
                break
            if tmp is None:
                if not failed and candidate in waiting:
                    waiting.remove(candidate)
                    message = "impossible de créer un nom temporaire"
                    log("ERR", f"{candidate[4].name} : {message}")
                    finish(candidate[0], False, message, candidate[4].name)
                continue
            candidate[1], candidate[3] = tmp, True
    for it in waiting:                             # arrêt demandé ou sortie : on remet les temporaires
        if it[3]:
            detail = _restore_name(it[1], it[4])
            if detail:
                log("ERR", f"{it[4].name} : {detail}")
                results[it[0]] = (False, detail)
    return results


# ── Journal d'annulation ──────────────────────────────────────────────

def undo_record(pairs: Sequence[tuple[Path, Path]], timestamp: str) -> dict:
    """Enregistrement stockable : (ancien chemin, nouveau chemin) de chaque renommage prévu ou effectué."""
    return {"timestamp": timestamp, "pairs": [{"old": str(o), "new": str(n)} for o, n in pairs]}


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


def undo_remaining_entries(record: object, restored_ids: Iterable[int]) -> list[dict]:
    """Paires de l'enregistrement dont l'annulation n'a pas encore réussi (ordre d'origine)."""
    entries = undo_entries(record)
    restored = set(restored_ids)
    remaining = [entry for i, entry in enumerate(reversed(entries)) if i not in restored]
    remaining.reverse()
    return remaining


def plan_undo(record: object) -> tuple[list[tuple[int, Path, Path]], list[str]]:
    """Renommages inverses (id, nouveau → ancien), du dernier au premier, et liste des paires ignorées.

    Une paire est ignorée quand le « nouveau » fichier n'existe pas (le renommage n'a pas eu lieu, ou le fichier
    a été déplacé depuis) : on ne touche jamais à ce qui n'est pas là. Un document mal formé ne lève pas.
    """
    plan: list[tuple[int, Path, Path]] = []
    skipped: list[str] = []
    for i, entry in enumerate(reversed(undo_entries(record))):
        try:
            old, new = Path(entry["old"]), Path(entry["new"])
            resolved = resolve_path(new)
            valid = (resolved is not None and resolved.is_file() and old.is_absolute() and new.is_absolute()
                     and os.path.normcase(str(old.parent)) == os.path.normcase(str(new.parent)))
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
