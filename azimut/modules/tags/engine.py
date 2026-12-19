"""Logique pure d'Azimut Tags (sans Qt) : analyse ExifTool, arguments, préréglages, annulation."""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

from PySide6.QtCore import QCoreApplication, QT_TRANSLATE_NOOP

from azimut.core.logs import get_logger

_log = get_logger("tags.engine")

# ── Constantes ───────────────────────────────────────────────────────────────
READ_CHUNK = 200                                   # fichiers par appel ExifTool (lecture)
EXIF_DATE_FORMAT = "%Y:%m:%d %H:%M:%S"
INPUT_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
QT_EXTENSIONS = frozenset({".mp4", ".mov", ".m4v", ".3gp", ".3g2"})
MATROSKA_EXTENSIONS = frozenset({".mkv", ".webm"})
DATE_TAGS = ("DateTimeOriginal", "CreateDate", "ModifyDate", "MediaCreateDate",
             "MediaModifyDate", "TrackCreateDate", "TrackModifyDate")
WRITE_OPTIONS = ("-m", "-overwrite_original", "-P")
UNDO_COLLECTION = "tags_undo"
UNDO_KEEP = 20                                     # applications annulables conservées
UNDO_VERSION = 2
UNDO_PARTS_COLLECTION = "tags_undo_parts"
FINGERPRINT_KEYS = ("dev", "ino", "size", "mtime_ns", "ctime_ns")
BINARY_PREFIX = "(Binary data"
SUPPORTED_EXTENSIONS = frozenset({
    ".jpg", ".jpeg", ".png", ".gif", ".tif", ".tiff", ".bmp", ".webp", ".heic", ".heif", ".avif",
    ".jp2", ".jxl", ".nef", ".cr2", ".cr3", ".dng", ".arw", ".orf", ".raf", ".rw2", ".pef", ".srw",
    ".mp4", ".mov", ".m4v", ".3gp", ".3g2", ".avi", ".mkv", ".webm", ".mts", ".m2ts", ".mpg",
    ".mpeg", ".wmv", ".flv", ".mp3", ".m4a", ".aac", ".flac", ".wav", ".ogg", ".opus", ".wma",
    ".aiff", ".pdf",
})

_SNAPSHOT_SKIP = frozenset({"file", "system", "composite", "exiftool"})
_SNAPSHOT_EXTRA_GROUPS = frozenset({"itemlist", "keys", "userdata"})  # métadonnées MP4/MOV effacées par -All=
_EDITABLE_GROUP_RE = re.compile(
    r"^(?:exif|exififd|gps|interopifd|ifd\d+|subifd\d*|iptc\w*|xmp(?:-[\w\-]+)?)$", re.I)
_TAG_RE = re.compile(r"^(?!-)(?:[\w\-]+:)?[\w\-\.]+$")   # un nom de tag ne commence jamais par « - »
_DUP_SUFFIX = re.compile(r"\s*\(\d+\)$")
_DT_RE = re.compile(r"^\s*(\d{4})[-:](\d{2})[-:](\d{2})[ T](\d{2}):(\d{2}):(\d{2})\s*$")
_WRITE_OK_RE = re.compile(r"\b[1-9]\d*\s+(?:image\s+)?files?\s+(?:updated|unchanged)", re.I)


# ── Modèle ───────────────────────────────────────────────────────────────────
@dataclass(frozen=True, slots=True)
class TagEntry:
    """Un tag lu dans un fichier (valeur lisible par l'humain)."""
    group: str
    name: str
    value: str
    writable: bool = True
    items: tuple[str, ...] = field(default=(), compare=False)   # éléments si le tag est une liste

    @property
    def full_name(self) -> str:
        return f"{self.group}:{self.name}" if self.group else self.name


@dataclass(frozen=True, slots=True)
class TagChange:
    """Une modification en attente : op « set » ou « delete »."""
    op: str
    tag: str
    value: str = ""


@dataclass
class FileTags:
    path: Path
    size: int = 0
    entries: list[TagEntry] = field(default_factory=list)
    error: str = ""


# ── Utilitaires ──────────────────────────────────────────────────────────────
def _ext(path: str | Path) -> str:
    """Extension en minuscules ; accepte « .jpg » comme « photo.jpg »."""
    p = str(path)
    suffix = Path(p).suffix.lower()
    return suffix or (p.lower() if p.startswith(".") else "")


def path_key(path: str | Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def chunks(seq: Sequence[Any], size: int = READ_CHUNK) -> Iterator[Sequence[Any]]:
    for i in range(0, len(seq), size):
        yield seq[i:i + size]


def value_text(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, list):
        return ", ".join(value_text(x) for x in v)
    if isinstance(v, dict):
        return json.dumps(v, ensure_ascii=False)
    return str(v)


def format_number(x: float) -> str:
    """48.85 → « 48.85 », 35.0 → « 35 »."""
    s = f"{float(x):.10f}".rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s


def _one_line(value: str) -> str:
    """Un fichier d'arguments ExifTool est une valeur par ligne : les retours à la ligne deviennent des espaces."""
    return " ".join(str(value).splitlines())


def safe_text(text: str) -> str:
    """Texte affichable même si ``text`` contient un nom de fichier non UTF-8 (octets remplacés)."""
    return str(text).encode("utf-8", "replace").decode("utf-8")


# ── Groupes modifiables / formats ────────────────────────────────────────────
def is_group_editable(group: str) -> bool:
    return bool(_EDITABLE_GROUP_RE.match(group.strip()))


def is_supported_format(path: str | Path) -> bool:
    return _ext(path) in SUPPORTED_EXTENSIONS


def group_refusal(group: str) -> str | None:
    if is_group_editable(group):
        return None
    return QCoreApplication.translate(
        "TagsEngine",
        "Le groupe « {group} » est en lecture seule : seules les familles EXIF, IPTC et XMP sont modifiables."
    ).format(group=group)


def entry_refusal(entry: TagEntry) -> str | None:
    r = group_refusal(entry.group)
    if r:
        return r
    if entry.value.startswith(BINARY_PREFIX):
        return QCoreApplication.translate("TagsEngine", "Valeur binaire : non modifiable ici.")
    return None


def has_gps_data(entries: Iterable[TagEntry]) -> bool:
    """Vrai si le fichier contient au moins une coordonnée GPS lisible."""
    return any(e.group.lower().startswith("gps") or e.name.lower().startswith("gps")
               for e in entries)


def has_editable_metadata(entries: Iterable[TagEntry]) -> bool:
    """Vrai si au moins une métadonnée peut être supprimée par « Tout supprimer »."""
    return any(entry_refusal(e) is None for e in entries)


def write_refusal(path: str | Path) -> str | None:
    ext = _ext(path)
    if ext in MATROSKA_EXTENSIONS:
        nom = Path(str(path)).name
        prefixe = f"{nom} : " if nom and not str(path).startswith(".") else ""
        return prefixe + QCoreApplication.translate("TagsEngine", "format non modifiable ici (WebM / Matroska).")
    if ext not in SUPPORTED_EXTENSIONS:
        nom = Path(str(path)).name
        prefixe = f"{nom} : " if nom and not str(path).startswith(".") else ""
        return prefixe + QCoreApplication.translate("TagsEngine", "format non pris en charge par Tags.")
    return None


_EXT_ALIASES = {
    "jpeg": "jpg", "jpe": "jpg", "tiff": "tif", "heif": "heic",
    "mif1": "heic", "msf1": "heic", "qt": "mov", "m4b": "m4a",
    "aif": "aiff", "aifc": "aiff", "m2t": "mts",
}


def record_error(path: str | Path, record: dict) -> str | None:
    """Erreur de lecture exploitable par l'interface, ou None si le fichier est lisible."""
    err = record.get("ExifTool:Error") or record.get("Error")
    if err:
        return str(err)
    if not is_supported_format(path):
        return QCoreApplication.translate("TagsEngine", "format non pris en charge par Tags.")
    ftype = str(record.get("File:FileType") or "").strip().lower()
    fext = str(record.get("File:FileTypeExtension") or "").strip().lower().lstrip(".")
    if ftype in ("", "unknown"):
        return QCoreApplication.translate("TagsEngine", "format inconnu ou contenu illisible.")
    ext = _ext(path).lstrip(".").lower()
    aliases = _EXT_ALIASES
    if fext:
        real = aliases.get(fext, fext)
        wanted = aliases.get(ext, ext)
        if real == wanted:
            return None
        # Un export mal étiqueté (JPEG nommé .heic) reste utile : l'écriture sait le corriger.
        sniffed = sniff_extension(path)
        if sniffed is not None and sniffed in SUPPORTED_EXTENSIONS:
            return None
        return QCoreApplication.translate(
            "TagsEngine", "format du contenu incohérent ou non pris en charge ({ftype})."
        ).format(ftype=ftype or fext)
    return None


# ── Formats mal étiquetés ────────────────────────────────────────────────────
# ExifTool choisit son écrivain d'après l'extension : un export dont le contenu ne correspond pas au nom
# (JPEG nommé « .HEIC », cas fréquent des exports Google Photos) est refusé. On reconnaît le vrai format
# à ses premiers octets pour écrire via une copie portant la bonne extension.
_IMAGE_MAGIC = (
    (b"\xff\xd8\xff", ".jpg"),
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"GIF87a", ".gif"),
    (b"GIF89a", ".gif"),
    (b"II*\x00", ".tif"),
    (b"MM\x00*", ".tif"),
)
_HEIF_BRANDS = frozenset({b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1"})
_AVIF_BRANDS = frozenset({b"avif", b"avis"})


def sniff_extension(path: str | Path) -> str | None:
    """Extension réelle d'après les premiers octets, ou None si le format n'est pas reconnu."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(16)
    except OSError:
        return None
    for magic, ext in _IMAGE_MAGIC:
        if head.startswith(magic):
            return ext
    if len(head) >= 12 and head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return ".webp"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in _HEIF_BRANDS:
            return ".heic"
        if brand in _AVIF_BRANDS:
            return ".avif"
    return None


def is_type_mismatch(message: str) -> bool:
    """ExifTool a refusé d'écrire parce que l'extension ne correspond pas au contenu."""
    text = (message or "").lower()
    return "not a valid" in text and "looks more like" in text


# ── Lecture ──────────────────────────────────────────────────────────────────
def parse_entries(record: dict) -> list[TagEntry]:
    """Transforme un enregistrement JSON d'ExifTool (-G1) en liste de TagEntry."""
    out: list[TagEntry] = []
    for key, val in record.items():
        if key == "SourceFile":
            continue
        group, _, name = str(key).partition(":")
        if not name:
            group, name = "", group
        name = _DUP_SUFFIX.sub("", name)
        text = value_text(val)
        items = tuple(value_text(x) for x in val) if isinstance(val, list) else ()
        writable = is_group_editable(group) and not text.startswith(BINARY_PREFIX)
        out.append(TagEntry(group, name, text, writable, items))
    return out


def parse_json_output(text: str) -> list[dict] | None:
    """Sortie `-json` d'ExifTool → liste d'enregistrements, ou None si inexploitable."""
    try:
        data = json.loads((text or "").strip())
    except (ValueError, RecursionError):
        return None
    if isinstance(data, list) and all(isinstance(r, dict) for r in data):
        return data
    return None


def match_records(paths: Sequence[Path], records: list[dict]) -> list[dict]:
    """Aligne les enregistrements sur `paths` (par ordre, sinon par SourceFile)."""
    if len(records) == len(paths):
        return list(records)
    index = {path_key(r.get("SourceFile", "")): r for r in records}
    return [index.get(path_key(p), {}) for p in paths]


def path_problem(path: str | Path) -> str | None:
    """Raison courte qui empêche de passer ``path`` à ExifTool, ou None s'il est utilisable.

    Un saut de ligne couperait le fichier d'arguments, un chemin relatif pourrait être pris pour
    une option (AZ-012) et un nom non UTF-8 ne peut pas être transmis avec ``filename=utf8``.
    """
    text = str(path)
    if "\n" in text or "\r" in text:
        return QCoreApplication.translate("TagsEngine", "Nom de fichier avec retour à la ligne : non pris en charge.")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return QCoreApplication.translate("TagsEngine", "Nom de fichier non UTF-8 : non pris en charge.")
    if not os.path.isabs(text):
        return QCoreApplication.translate("TagsEngine", "Chemin relatif refusé par ExifTool.")
    return None


def validate_arg_lines(lines: Iterable[str]) -> list[str]:
    """Valide des lignes avant écriture dans un fichier d'arguments (ou envoi à ExifTool)."""
    prepared = list(lines)
    expect_value = False
    for line in prepared:
        if "\n" in line or "\r" in line:
            raise ValueError(QCoreApplication.translate(
                "TagsEngine", "Fichier d'arguments ExifTool : séparateur de ligne interdit."))
        try:
            line.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError(QCoreApplication.translate(
                "TagsEngine", "Fichier d'arguments ExifTool : texte non encodable en UTF-8.")) from None
        if expect_value:
            expect_value = False
            if not line:
                raise ValueError(QCoreApplication.translate(
                    "TagsEngine", "Fichier d'arguments ExifTool : valeur d'option vide."))
            continue
        if line.startswith("-"):
            # Option ou affectation de tag (« -Tag=valeur »). Seules nos options à valeur séparée
            # (« -charset exiftool=utf8 ») attendent la ligne suivante.
            if line in ("-charset", "-api", "-config"):
                expect_value = True
            continue
        if not os.path.isabs(line):
            raise ValueError(QCoreApplication.translate(
                "TagsEngine", "Fichier d'arguments ExifTool : chemin non absolu refusé (« {line} »)."
            ).format(line=line))
    if expect_value:
        raise ValueError(QCoreApplication.translate("TagsEngine", "Fichier d'arguments ExifTool : option sans valeur."))
    return prepared


def validate_session_lines(lines: Iterable[str]) -> list[str]:
    """Valide les lignes envoyées à ExifTool en mode ``-stay_open`` (options et arguments)."""
    prepared = list(lines)
    for line in prepared:
        if "\n" in line or "\r" in line:
            raise ValueError(QCoreApplication.translate("TagsEngine", "Commande ExifTool : séparateur de ligne interdit."))
        try:
            line.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError(QCoreApplication.translate("TagsEngine", "Commande ExifTool : texte non encodable en UTF-8.")) from None
        if line.startswith("-") or line in ("exiftool=utf8", "filename=utf8"):
            continue
        if not os.path.isabs(line):
            raise ValueError(QCoreApplication.translate(
                "TagsEngine", "Commande ExifTool : argument non absolu refusé (« {line} »)."
            ).format(line=line))
    return prepared


def write_argfile(lines: Iterable[str]) -> Path:
    """Fichier d'arguments `-@` en UTF-8 (l'appelant le supprime).

    Dans un fichier d'arguments ExifTool, une ligne commençant par « - » est une option et une ligne
    commençant par « # » un commentaire : les chemins doivent donc être absolus et ne jamais pouvoir être
    relus comme une option (AZ-012).
    """
    prepared = validate_arg_lines(lines)
    fd, name = tempfile.mkstemp(suffix=".args", prefix="azimut_tags_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            for line in prepared:
                f.write(line + "\n")
    except BaseException:
        try:
            os.unlink(name)
        except OSError as exc:
            _log.debug("Fichier temporaire non supprimé (%s) : %s", name, exc)
        raise
    return Path(name)


def copy_backup_exclusive(source: Path, target: Path) -> None:
    """Copie ``source`` vers ``target`` créé en exclusivité, sans suivre un lien symbolique.

    ExifTool écrit lui-même sa copie « nom.ext_original » ; pour un fichier mal étiqueté,
    Azimut écrit la copie. Un lien planté à cet emplacement ne doit jamais faire écrire
    ailleurs, dans un dossier de médias partagé (CWE-59).
    """
    with open(target, "xb") as dst, open(source, "rb") as src:
        shutil.copyfileobj(src, dst)
    shutil.copystat(source, target)


def read_args(*, numeric: bool = False) -> list[str]:
    """Options ExifTool de lecture (sans le binaire ni le fichier d'arguments)."""
    args = ["-json", "-G1", "-a", "-s", "-charset", "exiftool=utf8",
            "-charset", "filename=utf8", "-m", "-q"]
    if numeric:                                   # valeurs brutes : instantané fidèle pour l'annulation
        args.append("-n")
    return args


def write_args(*, numeric: bool = False, backup: bool = False) -> list[str]:
    """Options ExifTool d'écriture (sans le binaire ni le fichier d'arguments)."""
    # Sans -overwrite_original, ExifTool conserve l'original sous « nom.ext_original ».
    options = WRITE_OPTIONS if not backup else tuple(
        option for option in WRITE_OPTIONS if option != "-overwrite_original")
    args = ["-charset", "exiftool=utf8", "-charset", "filename=utf8", *options]
    if numeric:
        args.append("-n")
    return args


def read_command(exiftool: str | Path, argfile: str | Path, *, numeric: bool = False) -> list[str]:
    return [str(exiftool), *read_args(numeric=numeric), "-@", str(argfile)]


def write_command(exiftool: str | Path, argfile: str | Path, *, numeric: bool = False,
                  backup: bool = False) -> list[str]:
    return [str(exiftool), *write_args(numeric=numeric, backup=backup), "-@", str(argfile)]


def session_command_lines(path: str | Path, tag_args: Iterable[str], *, numeric: bool = False,
                          backup: bool = False) -> list[str]:
    """Arguments d'une commande d'écriture envoyée à ExifTool en mode ``-stay_open``."""
    options = WRITE_OPTIONS if not backup else tuple(
        option for option in WRITE_OPTIONS if option != "-overwrite_original")
    lines = ["-charset", "exiftool=utf8", "-charset", "filename=utf8", *options]
    if numeric:
        lines.append("-n")
    lines.extend(tag_args)
    lines.append(str(path))
    return validate_session_lines(lines)


# ── Écriture ─────────────────────────────────────────────────────────────────
def change_args(changes: Iterable[TagChange]) -> list[str]:
    """`-Tag=valeur` pour « set », `-Tag=` pour « delete »."""
    out: list[str] = []
    for ch in changes:
        if not _TAG_RE.match(ch.tag):
            raise ValueError(QCoreApplication.translate(
                "TagsEngine", "Nom de tag invalide : {tag}.").format(tag=repr(ch.tag)))
        if ch.op == "delete":
            out.append(f"-{ch.tag}=")
        elif ch.op == "set":
            out.append(f"-{ch.tag}={_one_line(ch.value)}")
        else:
            raise ValueError(QCoreApplication.translate(
                "TagsEngine", "Opération inconnue : {op}").format(op=ch.op))
    return out


def _write_value_file(value: str) -> Path:
    """Valeur exacte dans un fichier privé (retours à la ligne et espaces conservés, option `-Tag<=`)."""
    fd, name = tempfile.mkstemp(suffix=".txt", prefix="azimut_tags_value_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(value)
    except BaseException:
        try:
            os.unlink(name)
        except OSError as exc:
            _log.debug("Fichier de valeur non supprimé (%s) : %s", name, exc)
        raise
    return Path(name)


def change_args_exact(changes: Iterable[TagChange], temp_files: list[Path]) -> list[str]:
    """Comme `change_args`, mais conserve exactement les valeurs multilignes et les espaces.

    ExifTool lit la valeur depuis un fichier avec `-Tag<=fichier`. Les fichiers indiqués dans
    `temp_files` sont à supprimer par l'appelant.
    """
    out: list[str] = []
    for ch in changes:
        if not _TAG_RE.match(ch.tag):
            raise ValueError(QCoreApplication.translate(
                "TagsEngine", "Nom de tag invalide : {tag}.").format(tag=repr(ch.tag)))
        if ch.op == "delete":
            out.append(f"-{ch.tag}=")
        elif ch.op == "set":
            value = str(ch.value)
            if "\n" in value or "\r" in value or value != value.strip():
                path = _write_value_file(value)
                temp_files.append(path)
                out.append(f"-{ch.tag}<={path}")
            else:
                out.append(f"-{ch.tag}={value}")
        else:
            raise ValueError(QCoreApplication.translate(
                "TagsEngine", "Opération inconnue : {op}.").format(op=ch.op))
    return out


def gps_image_changes(lat: float, lon: float, alt: float) -> list[TagChange]:
    return [
        TagChange("set", "GPSLatitude", format_number(abs(lat))),
        TagChange("set", "GPSLatitudeRef", "N" if lat >= 0 else "S"),
        TagChange("set", "GPSLongitude", format_number(abs(lon))),
        TagChange("set", "GPSLongitudeRef", "E" if lon >= 0 else "W"),
        TagChange("set", "GPSAltitude", format_number(abs(alt))),
        TagChange("set", "GPSAltitudeRef", "0" if alt >= 0 else "1"),
    ]


def _gps_entry_is_real(entry: TagEntry) -> bool:
    group = entry.group.lower()
    if group in _SNAPSHOT_SKIP:
        return False
    return group.startswith("gps") or entry.name.lower().startswith("gps")


def _gps_extra_deletes(entries: Iterable[TagEntry] | None, qt: bool) -> list[TagChange]:
    """Suppressions GPS complémentaires (XMP, QuickTime, etc.) hors groupe EXIF GPS déjà couvert."""
    if entries is None:
        return []
    out: list[TagChange] = []
    seen: set[str] = set()

    def add(tag: str) -> None:
        key = tag.lower()
        if key not in seen:
            seen.add(key)
            out.append(TagChange("delete", tag))

    for e in entries:
        if not _gps_entry_is_real(e):
            continue
        group = e.group.lower()
        name = e.name.lower()
        if group == "gps" and not qt:
            continue                               # couvert par GPS:All
        if name == "gpscoordinates":
            if not qt:
                add("GPSCoordinates")
            continue                               # couvert par GPSCoordinates (QuickTime)
        if group.startswith("gps") and not qt:
            continue
        if ":" in e.full_name and _TAG_RE.match(e.full_name):
            add(e.full_name)
    return out


def resolve_changes(path_or_ext: str | Path, changes: Iterable[TagChange],
                    entries: Iterable[TagEntry] | None = None) -> list[TagChange]:
    """Adapte les modifications « virtuelles » au format du fichier (GPS image ou QuickTime)."""
    changes = list(changes)
    qt = _ext(path_or_ext) in QT_EXTENSIONS
    out: list[TagChange] = []
    for ch in changes:
        low = ch.tag.lower()
        if ch.op == "delete" and low == "gps:all":
            out.append(TagChange("delete", "GPSCoordinates" if qt else "GPS:All"))
            out.extend(_gps_extra_deletes(entries, qt))
        elif ch.op == "set" and low == "gpscoordinates":
            # Retire les anciennes positions des autres familles (XMP, etc.) pour éviter un mélange.
            out.extend(_gps_extra_deletes(entries, qt))
            if qt:
                out.append(ch)
            else:
                out.extend(gps_image_changes(*parse_coordinates_text(ch.value)))
        else:
            out.append(ch)
    # Dédoublonne sans changer l'ordre (une suppression et une écriture du même tag restent distinctes).
    seen: set[tuple[str, str]] = set()
    unique: list[TagChange] = []
    for c in out:
        key = (c.op, c.tag.lower())
        if key not in seen:
            seen.add(key)
            unique.append(c)
    return unique


def build_tag_args(path_or_ext: str | Path, changes: Iterable[TagChange]) -> list[str]:
    return change_args(resolve_changes(path_or_ext, changes))


def parse_write_result(returncode: int, stdout: str, stderr: str) -> tuple[bool, str]:
    """Analyse la sortie ExifTool d'une écriture (succès éventuel avec avertissements)."""
    text = f"{stdout}\n{stderr}"
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    errors = [ln for ln in lines if ln.lower().startswith("error")]
    warnings = [ln for ln in lines if ln.lower().startswith("warning")]
    if errors:
        return False, errors[0][:300]
    if re.search(r"weren't updated due to errors", text, re.I):
        return False, (warnings[0] if warnings else QCoreApplication.translate(
            "TagsEngine", "écriture refusée par ExifTool"))[:300]
    if _WRITE_OK_RE.search(text):
        return True, "; ".join(warnings)[:300]
    if warnings:
        return False, warnings[0][:300]
    if returncode:
        return False, QCoreApplication.translate(
            "TagsEngine", "aucune écriture (code de sortie {returncode})").format(returncode=returncode)
    return False, QCoreApplication.translate("TagsEngine", "aucune écriture effectuée")


def validate_changes(changes: Iterable[TagChange]) -> list[str]:
    """Messages de refus (liste vide si tout est acceptable)."""
    msgs: list[str] = []
    for ch in changes:
        if ch.op not in ("set", "delete"):
            msgs.append(QCoreApplication.translate(
                "TagsEngine", "Opération inconnue : {op}.").format(op=ch.op))
        elif not _TAG_RE.match(ch.tag):
            msgs.append(QCoreApplication.translate(
                "TagsEngine", "Nom de tag invalide : {tag}.").format(tag=repr(ch.tag)))
        elif ":" in ch.tag:
            r = group_refusal(ch.tag.split(":", 1)[0])
            if r:
                msgs.append(r)
    return list(dict.fromkeys(msgs))


# ── Date et GPS ──────────────────────────────────────────────────────────────
def parse_datetime(text: str, now: datetime | None = None) -> datetime:
    m = _DT_RE.match(text or "")
    if not m:
        raise ValueError(QCoreApplication.translate(
            "TagsEngine", "Date invalide : utilisez le format AAAA-MM-JJ HH:MM:SS."))
    try:
        dt = datetime(*(int(x) for x in m.groups()))
    except ValueError:
        raise ValueError(QCoreApplication.translate(
            "TagsEngine", "Date invalide : ce jour ou cette heure n'existe pas.")) from None
    if dt.year < 1900 or dt > (now or datetime.now()) + timedelta(days=2):
        raise ValueError(QCoreApplication.translate(
            "TagsEngine", "Date invalide : elle doit être comprise entre 1900 et aujourd'hui."))
    return dt


def _to_float(v: Any, message: str) -> float:
    if isinstance(v, str):
        v = v.strip().replace(",", ".")
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ValueError(QCoreApplication.translate("TagsEngine", message)) from None
    if not math.isfinite(f):
        raise ValueError(QCoreApplication.translate("TagsEngine", message))
    return f


def validate_gps(lat: Any, lon: Any, alt: Any = None) -> tuple[float, float, float]:
    la = _to_float(lat, QT_TRANSLATE_NOOP("TagsEngine", "Latitude invalide."))
    lo = _to_float(lon, QT_TRANSLATE_NOOP("TagsEngine", "Longitude invalide."))
    al = (0.0 if alt is None or str(alt).strip() == ""
          else _to_float(alt, QT_TRANSLATE_NOOP("TagsEngine", "Altitude invalide.")))
    if abs(la) > 90:
        raise ValueError(QCoreApplication.translate(
            "TagsEngine", "La latitude doit être comprise entre -90 et 90."))
    if abs(lo) > 180:
        raise ValueError(QCoreApplication.translate(
            "TagsEngine", "La longitude doit être comprise entre -180 et 180."))
    if not -12000.0 <= al <= 100000.0:
        raise ValueError(QCoreApplication.translate(
            "TagsEngine", "L'altitude doit être comprise entre -12000 et 100000 mètres."))
    if la == 0.0 and lo == 0.0:
        raise ValueError(QCoreApplication.translate(
            "TagsEngine", "La position 0, 0 est refusée (valeur factice)."))
    return la, lo, al


def parse_coordinates_text(text: str) -> tuple[float, float, float]:
    """« lat, lon[, alt] » → (lat, lon, alt) validés."""
    parts = [p for p in re.split(r"[,\s]+", (text or "").strip()) if p]
    if len(parts) not in (2, 3):
        raise ValueError(QCoreApplication.translate(
            "TagsEngine", "Coordonnées invalides : attendu « latitude, longitude[, altitude] »."))
    return validate_gps(*parts)


def preset_delete_gps() -> list[TagChange]:
    return [TagChange("delete", "GPS:All")]            # résolu par fichier (image / QuickTime)


def preset_delete_all() -> list[TagChange]:
    return [TagChange("delete", "All")]


def preset_set_date(text: str) -> list[TagChange]:
    value = parse_datetime(text).strftime(EXIF_DATE_FORMAT)
    return [TagChange("set", tag, value) for tag in DATE_TAGS]


def preset_set_gps(lat: Any, lon: Any, alt: Any = None) -> list[TagChange]:
    la, lo, al = validate_gps(lat, lon, alt)
    return [TagChange("set", "GPSCoordinates", f"{format_number(la)}, {format_number(lo)}, {format_number(al)}")]


def date_from_changes(changes: Iterable[TagChange]) -> datetime | None:
    """Date de prise de vue écrite par les modifications (pour aligner la date du fichier)."""
    for ch in changes:
        if ch.op == "set" and ch.tag.rsplit(":", 1)[-1].lower() == "datetimeoriginal":
            try:
                return datetime.strptime(ch.value, EXIF_DATE_FORMAT)
            except ValueError:
                return None
    return None


def merge_pending(pending: Sequence[TagChange], new: Iterable[TagChange]) -> list[TagChange]:
    """Ajoute `new` ; une nouvelle modification remplace les anciennes portant sur le même tag."""
    new = list(new)
    tags = {c.tag.lower() for c in new}
    return [c for c in pending if c.tag.lower() not in tags] + new


# ── Instantané et annulation ─────────────────────────────────────────────────
def entry_matches(entry: TagEntry, tag: str) -> bool:
    t = tag.lower()
    if t == "all":
        return is_group_editable(entry.group) or entry.group.lower() in _SNAPSHOT_EXTRA_GROUPS
    group, sep, name = t.partition(":")
    if not sep:
        return entry.name.lower() == t and entry.group.lower() not in _SNAPSHOT_SKIP
    if name == "all":
        return entry.group.lower() == group
    return entry.group.lower() == group and entry.name.lower() == name


def _is_wildcard(tag: str) -> bool:
    t = tag.lower()
    return t == "all" or t.endswith(":all")


def snapshot_before(entries: Sequence[TagEntry], changes: Sequence[TagChange]) -> tuple[dict, list[str]]:
    """État précédent des tags concernés : {« Groupe:Nom » : valeur | liste | None (absent)}.

    `entries` doit provenir d'une lecture `-n` (valeurs brutes). Retourne aussi les tags non restaurables (binaires).
    """
    before: dict[str, Any] = {}
    unrestorable: list[str] = []
    for ch in changes:
        matched = [e for e in entries if entry_matches(e, ch.tag)]
        for e in matched:
            spec = e.full_name
            if spec in before or spec in unrestorable:
                continue
            if e.value.startswith(BINARY_PREFIX):
                unrestorable.append(spec)
            else:
                before[spec] = list(e.items) if e.items else e.value
        if not matched and ch.op == "set" and not _is_wildcard(ch.tag):
            before.setdefault(ch.tag, None)           # absent à l'origine : sera supprimé à l'annulation
    return before, unrestorable


def restoration_changes(before: dict) -> list[TagChange]:
    out: list[TagChange] = []
    for tag, val in before.items():
        if val is None or val == []:
            out.append(TagChange("delete", tag))
        elif isinstance(val, list):
            out.extend(TagChange("set", tag, str(v)) for v in val)
        else:
            out.append(TagChange("set", tag, str(val)))
    return out


def fingerprint_from_stat(st: os.stat_result) -> dict[str, int]:
    return {"dev": int(st.st_dev), "ino": int(st.st_ino), "size": int(st.st_size),
            "mtime_ns": int(st.st_mtime_ns), "ctime_ns": int(st.st_ctime_ns)}


def file_fingerprint(path: str | Path) -> dict[str, int] | None:
    """Empreinte légère du fichier (identité + taille + dates), ou None s'il est inaccessible."""
    try:
        return fingerprint_from_stat(os.stat(path))
    except OSError:
        return None


def fingerprint_matches(expected: dict | None, actual: dict | None) -> bool:
    if not isinstance(expected, dict) or not isinstance(actual, dict):
        return False
    if not all(k in expected for k in FINGERPRINT_KEYS):
        return False
    return all(expected.get(k) == actual.get(k) for k in FINGERPRINT_KEYS)


def snapshot_record(path: Path, mtime: float | None, before: dict, unrestorable: list[str],
                    atime: float | None = None, post: dict | None = None,
                    pre: dict | None = None) -> dict:
    record = {"path": str(path), "mtime": mtime, "before": before, "unrestorable": unrestorable}
    if atime is not None:                       # absent des enregistrements antérieurs à TAKEOUT-004
        record["atime"] = atime
    if post is not None:
        record["post"] = post
    if pre is not None:
        record["pre"] = pre
    return record


def undo_record(files: list[dict], changes: Sequence[TagChange], now: datetime | None = None,
                *, roots: Sequence[str | Path] | None = None, complete: bool = True) -> dict:
    record = {"version": UNDO_VERSION, "complete": bool(complete),
              "timestamp": (now or datetime.now()).isoformat(timespec="seconds"),
              "changes": [{"op": c.op, "tag": c.tag, "value": c.value} for c in changes],
              "files": files}
    if roots is not None:
        record["roots"] = [str(root) for root in roots]
    return record


def undo_parts_collection(collection: str = UNDO_COLLECTION) -> str:
    if collection == UNDO_COLLECTION:
        return UNDO_PARTS_COLLECTION
    return f"{collection}_parts"


def undo_part_key(batch_key: str, index: int) -> str:
    return f"{batch_key}__part_{index:05d}"


def undo_part_prefix(batch_key: str) -> str:
    return f"{batch_key}__part_"


def load_undo_record(storage: Any, collection: str, key: str) -> dict | None:
    """Charge un lot d'annulation, en récupérant les parties d'un lot interrompu."""
    raw = storage.load(collection, key)
    synthetic = raw is None
    if synthetic:
        # Document principal perdu ou illisible (suppression interrompue) : les parties
        # peuvent encore contenir les seules sauvegardes exploitables du lot.
        rec = {"version": UNDO_VERSION, "complete": False, "timestamp": "", "changes": [], "files": []}
    elif isinstance(raw, dict):
        rec = raw
    else:
        return None
    parts_coll = undo_parts_collection(collection)
    if rec.get("complete") is not False and rec.get("files"):
        return rec
    files = list(rec.get("files") or [])
    seen: set[tuple[Any, Any]] = set()
    for idx, f in enumerate(files):
        if isinstance(f, dict):
            seen.add((f.get("path"), f.get("index", idx)))
    prefix = undo_part_prefix(key)
    try:
        part_keys = sorted(k for k in storage.list_keys(parts_coll) if k.startswith(prefix))
    except Exception as exc:                                   # stockage indisponible
        _log.debug("Liste des parties d'annulation impossible : %s", exc)
        part_keys = []
    for pk in part_keys:
        doc = storage.load(parts_coll, pk)
        if not isinstance(doc, dict):
            continue
        item = doc.get("file") if isinstance(doc.get("file"), dict) else doc
        if not isinstance(item, dict):
            continue
        marker = (item.get("path"), item.get("index"))
        if marker in seen:
            continue
        seen.add(marker)
        files.append(item)
    if synthetic and not files:
        return None
    return {**rec, "files": files}


def delete_undo_batch(storage: Any, collection: str, key: str) -> None:
    """Supprime le document principal après ses parties, pour ne jamais perdre un lot.

    Les parties sont supprimées d'abord et vérifiées : si l'une reste présente, le document
    principal est conservé, et un nouvel essai pourra reprendre le nettoyage.
    """
    parts_coll = undo_parts_collection(collection)
    prefix = undo_part_prefix(key)
    try:
        keys = storage.list_keys(parts_coll)
    except Exception as exc:
        _log.debug("Liste des parties d'annulation impossible : %s", exc)
        keys = None
    if keys is None:
        return                                            # état incertain : garder le lot
    intact = True
    for pk in keys:
        if not pk.startswith(prefix):
            continue
        try:
            storage.delete(parts_coll, pk)
            if storage.load(parts_coll, pk) is not None:
                intact = False
        except Exception as exc:
            intact = False
            _log.debug("Partie d'annulation non supprimée (%s) : %s", pk, exc)
    if intact:
        storage.delete(collection, key)


def new_undo_key(now: datetime | None = None) -> str:
    return (now or datetime.now()).strftime("%Y%m%d-%H%M%S-%f")


def latest_undo_key(keys: Iterable[str]) -> str | None:
    keys = sorted(keys)
    return keys[-1] if keys else None


def keys_to_prune(keys: Iterable[str], keep: int = UNDO_KEEP) -> list[str]:
    keys = sorted(keys)
    return keys[:-keep] if len(keys) > keep else []
