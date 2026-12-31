"""Logique pure d'Azimut Tags (sans Qt) : analyse ExifTool, arguments, préréglages, annulation."""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import stat
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Sequence

from PySide6.QtCore import QCoreApplication, QT_TRANSLATE_NOOP

from azimut.core import fsutil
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
TAKEOUT_UNDO_COLLECTION = "takeout_undo"       # contrat partagé avec le module Takeout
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
_PSEUDO_FILE_TAGS = frozenset({"filename", "directory", "hardlink", "symlink", "sourcefile"})
_UNQUALIFIED_DEFAULT_GROUPS = {
    "datetimeoriginal": "ExifIFD", "createdate": "ExifIFD", "datetimedigitized": "ExifIFD",
    "modifydate": "IFD0", "datetime": "IFD0", "offsettime": "IFD0",
    "offsettimeoriginal": "ExifIFD", "offsettimedigitized": "ExifIFD",
    "make": "IFD0", "model": "IFD0", "artist": "IFD0", "copyright": "IFD0",
    "software": "IFD0", "imagedescription": "IFD0", "orientation": "IFD0",
    "exposuretime": "ExifIFD", "fnumber": "ExifIFD", "isospeedratings": "ExifIFD",
    "lensmodel": "ExifIFD",
}
_DUP_SUFFIX = re.compile(r"\s*\(\d+\)$")
_DT_RE = re.compile(r"^\s*(\d{4})[-:](\d{2})[-:](\d{2})[ T](\d{2}):(\d{2}):(\d{2})\s*$")
_WRITE_OK_RE = re.compile(r"\b[1-9]\d*\s+(?:image\s+)?files?\s+updated\b", re.I)
_WRITE_UNCHANGED_RE = re.compile(r"\b[1-9]\d*\s+(?:image\s+)?files?\s+unchanged\b", re.I)


# ── Modèle ───────────────────────────────────────────────────────────────────
@dataclass(frozen=True, slots=True)
class TagEntry:
    """Un tag lu dans un fichier (valeur lisible par l'humain)."""
    group: str
    name: str
    value: str
    writable: bool = True
    items: tuple[str, ...] = field(default=(), compare=False)   # éléments si le tag est une liste
    structured: Any = field(default=None, compare=False)      # valeur brute d'une structure XMP (lecture -struct)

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
    return fsutil.path_key(path)


def chunks(seq: Sequence[Any], size: int = READ_CHUNK) -> Iterator[Sequence[Any]]:
    for i in range(0, len(seq), size):
        yield seq[i:i + size]


def value_text(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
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
@lru_cache(maxsize=512)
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


def _write_refusal_message(path: str | Path, message: str) -> str:
    nom = Path(str(path)).name
    prefixe = f"{nom} : " if nom and not str(path).startswith(".") else ""
    return prefixe + message


def write_refusal(path: str | Path) -> str | None:
    ext = _ext(path)
    if ext not in SUPPORTED_EXTENSIONS:
        return _write_refusal_message(
            path, QCoreApplication.translate("TagsEngine", "format non pris en charge par Tags."))
    real = effective_extension(path)
    if real in MATROSKA_EXTENSIONS:
        # Un contenu d'un autre format (JPEG nommé « .mkv ») reste modifiable via une copie
        # portant la bonne extension ; seul un vrai WebM/Matroska est refusé ici.
        return _write_refusal_message(
            path, QCoreApplication.translate("TagsEngine", "format non modifiable ici (WebM / Matroska)."))
    if real not in SUPPORTED_EXTENSIONS:
        return _write_refusal_message(
            path, QCoreApplication.translate("TagsEngine", "format non pris en charge par Tags."))
    return None


_EXT_ALIASES = {
    "jpeg": "jpg", "jpe": "jpg", "tiff": "tif", "heif": "heic",
    "mif1": "heic", "msf1": "heic", "qt": "mov", "m4b": "m4a",
    "aif": "aiff", "aifc": "aiff", "m2t": "mts",
}


def _is_forbidden_tag(tag: str) -> bool:
    return ":" not in tag and tag.strip().lower() in _PSEUDO_FILE_TAGS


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
        # Un export mal étiqueté (JPEG nommé .heic, MP4 nommé .mov…) reste utile :
        # l'écriture sait le corriger via une copie portant la vraie extension.
        sniffed = sniff_extension(path)
        if sniffed is not None and sniffed in SUPPORTED_EXTENSIONS:
            if sniffed in MATROSKA_EXTENSIONS:
                return QCoreApplication.translate("TagsEngine", "format non modifiable ici (WebM / Matroska).")
            return None
        return QCoreApplication.translate(
            "TagsEngine", "format du contenu incohérent ou non pris en charge ({ftype})."
        ).format(ftype=ftype or fext)
    return None


# ── Formats mal étiquetés ────────────────────────────────────────────────────
# ExifTool choisit son écrivain d'après l'extension : un export dont le contenu ne correspond pas au nom
# (JPEG nommé « .HEIC », MP4 nommé « .mov », etc.) est refusé. On reconnaît le vrai format à ses
# premiers octets pour écrire via une copie portant la bonne extension.
_HEAD_BYTES = 4096
_IMAGE_MAGIC = (
    (b"\xff\xd8\xff", ".jpg"),
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"GIF87a", ".gif"),
    (b"GIF89a", ".gif"),
    (b"II*\x00", ".tif"),
    (b"MM\x00*", ".tif"),
    (b"IIRO\x08\x00\x00\x00", ".orf"),
    (b"IIRS\x08\x00\x00\x00", ".orf"),
    (b"MMOR", ".orf"),
    (b"IIU\x00", ".rw2"),
    (b"FUJIFILMCCD-RAW ", ".raf"),
    (b"\x00\x00\x00\x0cjP  \r\n\x87\n", ".jp2"),
    (b"\x00\x00\x00\x0cJXL \r\n\x87\n", ".jxl"),
    (b"\xff\x0a", ".jxl"),
)
_HEIF_BRANDS = frozenset({b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis",
                          b"hevm", b"hevs", b"mif1", b"msf1"})
_AVIF_BRANDS = frozenset({b"avif", b"avis"})
_MP4_BRANDS = frozenset({
    b"isom", b"iso2", b"iso3", b"iso4", b"iso5", b"iso6", b"iso7", b"iso8", b"iso9",
    b"mp41", b"mp42", b"mp71", b"avc1", b"dash", b"msnv", b"f4v ", b"f4p ", b"mmp4",
    b"ndas", b"ndsc", b"ndsh", b"ndsm", b"ndsp", b"ndss", b"ndxc", b"ndxh", b"ndxm",
    b"ndxp", b"ndxs",
})
_ASF_GUID = b"0&\xb2u\x8ef\xcf\x11\xa6\xd9\x00\xaa\x00b\xcel"
_ASF_VIDEO = b"\xc0\xef\x19\xbcM[\xcf\x11\xa8\xfd\x00\x80_\\D+"
_ASF_AUDIO = b"@\x9ei\xf8M[\xcf\x11\xa8\xfd\x00\x80_\\D+"


def _is_bmp(head: bytes) -> bool:
    """En-tête BMP strict : évite de prendre un texte commençant par « BM » pour une image."""
    if len(head) < 18 or head[:2] != b"BM" or head[6:10] != b"\x00\x00\x00\x00":
        return False
    return int.from_bytes(head[14:18], "little") in (12, 40, 52, 56, 64, 108, 124)


def _sniff_ftyp(head: bytes) -> str | None:
    """Sous-type ISO BMFF (MP4, MOV, M4A, 3GP, HEIC/AVIF, CR3) d'après la boîte ftyp."""
    major = head[8:12]
    size = int.from_bytes(head[0:4], "big")
    end = min(len(head), size) if 16 <= size <= len(head) else len(head)
    compat = [head[pos:pos + 4] for pos in range(16, end - 3, 4)]
    low = major.lower()
    if low in _AVIF_BRANDS:
        return ".avif"
    if low in _HEIF_BRANDS:
        if low in (b"mif1", b"msf1") and any(brand.lower() in _AVIF_BRANDS for brand in compat):
            return ".avif"
        return ".heic"
    if low == b"qt  ":
        return ".mov"
    if low in (b"m4a ", b"m4b "):
        return ".m4a"
    if low in (b"m4v ", b"m4vh", b"m4vp"):
        return ".m4v"
    if low.startswith(b"3gp"):
        return ".3gp"
    if low.startswith(b"3g2"):
        return ".3g2"
    if low == b"crx ":
        return ".cr3"
    if low in _MP4_BRANDS:
        return ".mp4"
    return None


def _is_id3(head: bytes) -> bool:
    """En-tête ID3v2 valide (version 2 à 4, taille syncsafe) : évite un faux MP3 sur du texte."""
    return (len(head) >= 10 and head[:3] == b"ID3" and head[3] in (2, 3, 4)
            and all(byte < 0x80 for byte in head[6:10]))


def _is_mpeg_transport_stream(head: bytes) -> bool:
    """Paquets M2TS (192 octets, en-tête de 4 octets) ou TS (188 octets) réguliers."""
    if len(head) >= 389 and all(head[4 + i * 192] == 0x47 for i in range(3)):
        return True
    return len(head) >= 377 and all(head[i * 188] == 0x47 for i in range(3))


@lru_cache(maxsize=1024)
def _sniff_cached(path: str, _dev: int, _ino: int, _size: int, _mtime_ns: int,
                  _ctime_ns: int) -> str | None:
    # La clé d'état (identité, taille, dates) invalide le cache dès que le fichier change.
    return _sniff_path(path)


def _sniff_path(path: str) -> str | None:
    try:
        with open(path, "rb") as fh:
            head = fh.read(_HEAD_BYTES)
    except (OSError, ValueError):
        return None
    for magic, ext in _IMAGE_MAGIC:
        if head.startswith(magic):
            return ext
    if _is_bmp(head):
        return ".bmp"
    if len(head) >= 12 and head[:4] == b"RIFF":
        form = head[8:12]
        if form == b"WEBP":
            return ".webp"
        if form == b"AVI ":
            return ".avi"
        if form == b"WAVE":
            return ".wav"
    if len(head) >= 12 and head[:4] == b"FORM" and head[8:12] in (b"AIFF", b"AIFC"):
        return ".aiff"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        return _sniff_ftyp(head)
    if len(head) >= 28 and head[:4] == b"OggS" and head[4] == 0:
        return ".opus" if b"OpusHead" in head[:128] else ".ogg"
    if head.startswith(b"fLaC"):
        return ".flac"
    if head.startswith(b"%PDF-"):
        return ".pdf"
    if head.startswith(b"FLV\x01"):
        return ".flv"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return ".webm" if b"webm" in head[:64].lower() else ".mkv"
    if head.startswith(b"\x00\x00\x01\xba") or head.startswith(b"\x00\x00\x01\xb3"):
        return ".mpg"
    if _is_id3(head):
        return ".mp3"
    if len(head) >= 2 and head[0] == 0xFF:
        b1 = head[1]
        if b1 & 0xF6 == 0xF0:
            return ".aac"
        if b1 & 0xE0 == 0xE0 and b1 & 0x06 and (b1 & 0x18) != 0x08:
            return ".mp3"
    if head.startswith(_ASF_GUID):
        if _ASF_VIDEO in head:
            return ".wmv"
        if _ASF_AUDIO in head:
            return ".wma"
        return None
    if _is_mpeg_transport_stream(head):
        return ".mts"
    return None


def sniff_extension(path: str | Path) -> str | None:
    """Extension réelle d'après les premiers octets, ou None si le format n'est pas reconnu."""
    try:
        raw = os.fspath(path)
        st = os.stat(raw)
    except (OSError, TypeError, ValueError):
        return None
    if not stat.S_ISREG(st.st_mode):
        return None                                  # répertoire, FIFO ou périphérique : pas de lecture
    return _sniff_cached(raw, int(st.st_dev), int(st.st_ino), int(st.st_size),
                         int(st.st_mtime_ns), int(st.st_ctime_ns))


def effective_extension(path_or_ext: str | Path) -> str:
    """Extension décrivant le contenu réel : format reconnu aux octets, sinon extension du nom.

    Une chaîne d'extension seule (« .mp4 ») est rendue telle quelle sans accès disque.
    """
    if (isinstance(path_or_ext, str) and path_or_ext.startswith(".")
            and path_or_ext.count(".") == 1 and "/" not in path_or_ext and "\\" not in path_or_ext):
        return path_or_ext.lower()
    sniffed = sniff_extension(path_or_ext)
    if sniffed is not None and sniffed in SUPPORTED_EXTENSIONS:
        return sniffed
    return _ext(path_or_ext)


def is_type_mismatch(message: str) -> bool:
    """ExifTool a refusé d'écrire parce que l'extension ne correspond pas au contenu."""
    text = (message or "").lower()
    return "not a valid" in text and "looks more like" in text


# ── Lecture ──────────────────────────────────────────────────────────────────
_ENTRY_CACHE_MAX_VALUE = 256


def parse_entries(record: dict, *, cache: dict[tuple[str, str, str, tuple[str, ...]], TagEntry] | None = None
                  ) -> list[TagEntry]:
    """Transforme un enregistrement JSON d'ExifTool (-G1) en liste de TagEntry.

    ``cache`` (facultatif, propre à une exécution) partage les TagEntry gelées identiques
    sans conserver les valeurs longues ni les groupes File/System propres à chaque fichier.
    """
    out: list[TagEntry] = []
    for key, val in record.items():
        if key == "SourceFile":
            continue
        group, _, name = str(key).partition(":")
        if not name:
            group, name = "", group
        group = sys.intern(group)
        if name.endswith(")"):
            name = _DUP_SUFFIX.sub("", name)
        name = sys.intern(name)
        text = value_text(val)
        items = tuple(value_text(x) for x in val) if isinstance(val, list) else ()
        writable = is_group_editable(group) and not text.startswith(BINARY_PREFIX)
        structured = val if is_structured_value(val) else None
        cache_key = None
        if (cache is not None and structured is None
                and group.lower() not in ("file", "system")
                and len(text) <= _ENTRY_CACHE_MAX_VALUE and len(items) <= 32):
            cache_key = (group, name, text, items)
            cached = cache.get(cache_key)
            if cached is not None:
                out.append(cached)
                continue
        entry = TagEntry(group, name, text, writable, items, structured)
        if cache_key is not None:
            cache[cache_key] = entry
        out.append(entry)
    return out


def parse_json_output(text: str) -> list[dict] | None:
    """Sortie `-json` d'ExifTool → liste d'enregistrements, ou None si inexploitable."""
    try:
        # Conserver le texte exact des nombres (1.50 ne devient pas 1.5) pour l'instantané.
        data = json.loads((text or "").strip(), parse_float=str, parse_int=str)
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


class _CheckedReader:
    """Lecteur par blocs de 1 Mio qui appelle ``check`` (annulation) avant chaque bloc."""

    def __init__(self, stream, check: Callable[[], None] | None = None) -> None:
        self._stream = stream
        self._check = check

    def read(self, _size: int = -1) -> bytes:
        if self._check is not None:
            self._check()
        return self._stream.read(1024 * 1024)


def checked_reader(stream, check: Callable[[], None] | None = None):
    """Lecteur par blocs de 1 Mio qui vérifie l'annulation avant chaque bloc."""
    return _CheckedReader(stream, check)


def copy_backup_exclusive(source: Path, target: Path, *,
                          check: Callable[[], None] | None = None) -> None:
    """Copie ``source`` vers ``target`` créé en exclusivité, sans suivre un lien symbolique.

    ExifTool écrit lui-même sa copie « nom.ext_original » ; pour un fichier mal étiqueté,
    Azimut écrit la copie. Un lien planté à cet emplacement ne doit jamais faire écrire
    ailleurs, dans un dossier de médias partagé (CWE-59). Une copie interrompue est retirée.
    """
    created = False
    try:
        with open(target, "xb") as dst:
            created = True
            with open(source, "rb") as src:
                shutil.copyfileobj(_CheckedReader(src, check), dst)
        shutil.copystat(source, target)
    except BaseException:
        if created:
            try:
                target.unlink()
            except OSError as exc:
                _log.debug("Copie « _original » partielle non supprimée (%s) : %s", target, exc)
        raise


def backup_exclusive(source: Path, target: Path, *,
                     check: Callable[[], None] | None = None) -> bool:
    """Sauvegarde exclusive : lien physique si possible, sinon copie par blocs.

    Renvoie True si un lien physique a été créé, False si une copie a été faite. FileExistsError
    conserve la sémantique exclusive : un « _original » existant n'est jamais écrasé.
    """
    try:
        os.link(source, target)
        return True
    except FileExistsError:
        raise
    except (OSError, NotImplementedError):
        copy_backup_exclusive(source, target, check=check)
        return False


def read_args(*, numeric: bool = False, struct: bool = False) -> list[str]:
    """Options ExifTool de lecture (sans le binaire ni le fichier d'arguments)."""
    args = ["-json", "-G1", "-a", "-s", "-charset", "exiftool=utf8",
            "-charset", "filename=utf8", "-m", "-q"]
    if numeric:                                   # valeurs brutes : instantané fidèle pour l'annulation
        args.append("-n")
    if struct:                                    # structures XMP complètes (instantané fidèle)
        args.append("-struct")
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


def read_command(exiftool: str | Path, argfile: str | Path, *, numeric: bool = False,
                 struct: bool = False) -> list[str]:
    return [str(exiftool), *read_args(numeric=numeric, struct=struct), "-@", str(argfile)]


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
        if _is_forbidden_tag(ch.tag) or not _TAG_RE.match(ch.tag):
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
        if _is_forbidden_tag(ch.tag) or not _TAG_RE.match(ch.tag):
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
    # Groupe EXIF explicite : sans « GPS: », ExifTool écrit aussi dans XMP-exif (qui recrée
    # les anciennes balises GPS XMP qu'on vient de supprimer) quand le fichier en contenait.
    return [
        TagChange("set", "GPS:GPSLatitude", format_number(abs(lat))),
        TagChange("set", "GPS:GPSLatitudeRef", "N" if lat >= 0 else "S"),
        TagChange("set", "GPS:GPSLongitude", format_number(abs(lon))),
        TagChange("set", "GPS:GPSLongitudeRef", "E" if lon >= 0 else "W"),
        TagChange("set", "GPS:GPSAltitude", format_number(abs(alt))),
        TagChange("set", "GPS:GPSAltitudeRef", "0" if alt >= 0 else "1"),
    ]


_GPS_LOCATION_NAMES = frozenset({"locationinformation"})      # QuickTime/UserData ISO 6709


def _gps_entry_is_real(entry: TagEntry) -> bool:
    group = entry.group.lower()
    if group in _SNAPSHOT_SKIP:
        return False
    name = entry.name.lower()
    return group.startswith("gps") or name.startswith("gps") or name in _GPS_LOCATION_NAMES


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
        if name in _GPS_LOCATION_NAMES:
            # Tag non préfixé « GPS » (UserData:LocationInformation) : le nom non qualifié
            # évite un avertissement ExifTool si le conteneur le range dans un autre groupe.
            add("LocationInformation")
            continue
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
    qt = effective_extension(path_or_ext) in QT_EXTENSIONS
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
                out.append(TagChange("delete", "GPS:All"))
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


def parse_write_result(returncode: int, stdout: str, stderr: str, *,
                       unchanged_ok: bool = False) -> tuple[bool, str]:
    """Analyse la sortie ExifTool d'une écriture (succès éventuel avec avertissements).

    « unchanged » est un échec par défaut : une écriture qui n'altère pas le fichier masque
    souvent des tags inadaptés au format. L'annulation passe ``unchanged_ok=True`` : atteindre
    un état déjà restauré est alors un succès.
    """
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
    if _WRITE_UNCHANGED_RE.search(text):
        if unchanged_ok:
            return True, ""
        return False, QCoreApplication.translate("TagsEngine", "aucune écriture effectuée")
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
        elif _is_forbidden_tag(ch.tag):
            msgs.append(QCoreApplication.translate(
                "TagsEngine", "Nom de tag interdit : {tag}.").format(tag=repr(ch.tag)))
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


def deletes_all(changes: Iterable[TagChange]) -> bool:
    """Vrai si les modifications incluent « Tout supprimer » (-All=)."""
    return any(c.op == "delete" and c.tag.strip().lower() == "all" for c in changes)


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
def _group_matches(entry_group: str, wanted: str) -> bool:
    """Famille de groupes ExifTool : « XMP » couvre « XMP-dc », « XMP-mwg-rs », etc."""
    group_low = entry_group.strip().lower()
    wanted_low = wanted.strip().lower()
    return group_low == wanted_low or group_low.startswith(wanted_low + "-")


def entry_matches(entry: TagEntry, tag: str) -> bool:
    t = tag.strip().lower()
    if t == "all":
        return is_group_editable(entry.group) or entry.group.lower() in _SNAPSHOT_EXTRA_GROUPS
    group, sep, name = t.partition(":")
    if not sep:
        return entry.name.lower() == t and entry.group.lower() not in _SNAPSHOT_SKIP
    if name == "all":
        return _group_matches(entry.group, group)
    return entry.group.lower() == group and entry.name.lower() == name


def _entry_matcher(entries: Iterable[TagEntry]):
    """Liste d'entrées et recherche indexée par nom, ou par (groupe, nom), pour les instantanés."""
    items = list(entries)
    by_name: dict[str, list[TagEntry]] = {}
    by_group_name: dict[tuple[str, str], list[TagEntry]] = {}
    for entry in items:
        group_low = entry.group.lower()
        name_low = entry.name.lower()
        by_group_name.setdefault((group_low, name_low), []).append(entry)
        if group_low not in _SNAPSHOT_SKIP:
            by_name.setdefault(name_low, []).append(entry)

    def match(tag: str) -> list[TagEntry]:
        text = tag.strip().lower()
        if text == "all":
            return [entry for entry in items if entry_matches(entry, "all")]
        group, sep, name = text.partition(":")
        if not sep:
            return list(by_name.get(text, ()))
        if name == "all":
            return [entry for entry in items if _group_matches(entry.group, group)]
        return list(by_group_name.get((group, name), ()))

    return items, match


def _is_wildcard(tag: str) -> bool:
    t = tag.lower()
    return t == "all" or t.endswith(":all")


def is_structured_value(value: Any) -> bool:
    """Vrai pour une structure XMP lue avec ``-struct`` (objet ou liste contenant des objets)."""
    if isinstance(value, dict):
        return True
    return isinstance(value, list) and any(isinstance(item, (dict, list)) for item in value)


def _struct_escape(text: str) -> str:
    """Échappe une chaîne pour la sérialisation des structures ExifTool (pipe devant le caractère)."""
    out: list[str] = []
    for index, char in enumerate(text):
        if char in "|,{}[]" or char in "\r\n" or (index == 0 and char in " \t"):
            out.append("|")
        out.append(char)
    return "".join(out)


def serialize_structured(value: Any) -> str:
    """Sérialise une structure XMP au format texte attendu par ExifTool (« {Champ=valeur,...} »)."""
    if isinstance(value, dict):
        return "{" + ",".join(f"{key}={serialize_structured(item)}" for key, item in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ",".join(serialize_structured(item) for item in value) + "]"
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return _struct_escape(str(value))


def _structured_xmp_entries(entries: Sequence[TagEntry]) -> list[TagEntry]:
    return [entry for entry in entries
            if entry.group.lower().startswith("xmp") and is_structured_value(entry.structured)]


def _tag_touches_group(tag: str, group: str) -> bool:
    """Vrai si un changement peut viser ce groupe : joker, famille XMP ou tag sans groupe."""
    text = tag.strip().lower()
    if text == "all":
        return True
    wanted, sep, _name = text.partition(":")
    if not sep:
        # Un tag sans groupe (ex. -Title, -RegionAreaX) peut être écrit dans un groupe XMP.
        return True
    return _group_matches(group, wanted)


def touched_structured_xmp(entries: Sequence[TagEntry], changes: Sequence[TagChange]) -> list[TagEntry]:
    """Structures XMP présentes qu'un ensemble de modifications peut altérer (set ou delete)."""
    return [entry for entry in _structured_xmp_entries(entries)
            if any(_tag_touches_group(ch.tag, entry.group) for ch in changes)]


def deletes_structured_xmp(entries: Sequence[TagEntry], changes: Sequence[TagChange]) -> bool:
    """Vrai si une suppression touche une structure XMP présente dans le fichier."""
    deletions = [ch for ch in changes if ch.op == "delete"]
    return bool(deletions and touched_structured_xmp(entries, deletions))


def changes_may_touch_xmp(changes: Sequence[TagChange]) -> bool:
    """Faux seulement pour les changements qui ne peuvent pas atteindre un groupe XMP."""
    safe_unqualified = {name.lower() for name in DATE_TAGS} | {
        "gpscoordinates", "gpslatitude", "gpslongitude", "gpsaltitude",
    }
    safe_unqualified.update(_UNQUALIFIED_DEFAULT_GROUPS)
    for ch in changes:
        text = ch.tag.strip().lower()
        if text == "all":
            return True
        group, sep, _name = text.partition(":")
        if not sep:
            if text not in safe_unqualified:
                return True
            continue
        if group == "xmp" or group.startswith("xmp-"):
            return True
    return False


def snapshot_before(entries: Sequence[TagEntry], changes: Sequence[TagChange]) -> tuple[dict, list[str]]:
    """État précédent des tags concernés : {« Groupe:Nom » : valeur | liste | None (absent)}.

    `entries` doit provenir d'une lecture `-n` (valeurs brutes). Retourne aussi les tags non restaurables (binaires
    ou groupes effacés par « Tout supprimer » et absents de l'instantané).
    """
    entries, match = _entry_matcher(entries)
    before: dict[str, Any] = {}
    unrestorable: list[str] = []
    unrestorable_set: set[str] = set()
    delete_all = deletes_all(changes)
    for ch in changes:
        matched = match(ch.tag)
        for e in matched:
            spec = e.full_name
            if spec in before or spec in unrestorable_set:
                continue
            if e.value.startswith(BINARY_PREFIX):
                unrestorable.append(spec)
                unrestorable_set.add(spec)
            elif is_structured_value(e.structured):
                before[spec] = e.structured
            else:
                before[spec] = list(e.items) if e.items else e.value
        if not matched and ch.op == "set" and not _is_wildcard(ch.tag):
            before.setdefault(ch.tag, None)           # absent à l'origine : sera supprimé à l'annulation
        if ch.op == "set" and ":" not in ch.tag:      # ExifTool écrit aussi dans le groupe EXIF implicite
            default_group = _UNQUALIFIED_DEFAULT_GROUPS.get(ch.tag.strip().lower())
            if default_group:
                spec = f"{default_group}:{ch.tag}"
                if not any(e.full_name.lower() == spec.lower() for e in entries):
                    before.setdefault(spec, None)
    for e in touched_structured_xmp(entries, changes):
        before.setdefault(e.full_name, e.structured)
    structured_groups = {tag.partition(":")[0].lower() for tag, value in before.items()
                         if is_structured_value(value)}
    if structured_groups:
        # La structure complète remplace ses sous-champs plats : ne pas les restaurer à part.
        for tag in list(before):
            if before[tag] is None and tag.partition(":")[0].lower() in structured_groups:
                del before[tag]
    if delete_all:
        for e in entries:
            if e.group.lower() in _SNAPSHOT_SKIP:
                continue
            spec = e.full_name
            if spec not in before and spec not in unrestorable_set:
                unrestorable.append(spec)
                unrestorable_set.add(spec)
    return before, unrestorable


def restoration_changes(before: dict) -> list[TagChange]:
    out: list[TagChange] = []
    for tag, val in before.items():
        if val is None or val == []:
            out.append(TagChange("delete", tag))
        elif is_structured_value(val):
            out.append(TagChange("set", tag, serialize_structured(val)))
        elif isinstance(val, list):
            out.extend(TagChange("set", tag, str(v)) for v in val)
        else:
            out.append(TagChange("set", tag, str(val)))
    return out


def restoration_mismatches(before: dict, entries: Sequence[TagEntry]) -> list[str]:
    """Tags de `before` qui ne correspondent pas à l'état relu après restauration."""
    entries, match = _entry_matcher(entries)
    bad: list[str] = []
    for tag, expected in before.items():
        matched = match(tag)
        if expected is None or expected == []:
            if matched:
                bad.append(tag)
            continue
        if not matched:
            bad.append(tag)
            continue
        if is_structured_value(expected):
            ok = any(e.structured is not None and e.structured == expected for e in matched)
        elif isinstance(expected, list):
            expected_items = [str(v) for v in expected]
            ok = any((list(e.items) == expected_items if e.items
                      else e.value == ", ".join(expected_items)) for e in matched)
        else:
            ok = any(e.value == str(expected) for e in matched)
        if not ok:
            bad.append(tag)
    return bad


def fingerprint_from_stat(st: os.stat_result) -> dict[str, int]:
    return {"dev": int(st.st_dev), "ino": int(st.st_ino), "size": int(st.st_size),
            "mtime_ns": int(st.st_mtime_ns), "ctime_ns": int(st.st_ctime_ns)}


def file_fingerprint(path: str | Path) -> dict[str, int] | None:
    """Empreinte légère du fichier (identité + taille + dates), ou None s'il est inaccessible."""
    try:
        return fingerprint_from_stat(os.stat(path))
    except OSError:
        return None


def fingerprint_matches(expected: dict | None, actual: dict | None, *,
                        ignore_ctime: bool = False) -> bool:
    if not isinstance(expected, dict) or not isinstance(actual, dict):
        return False
    keys = FINGERPRINT_KEYS
    if ignore_ctime:
        keys = tuple(k for k in FINGERPRINT_KEYS if k != "ctime_ns")
    if not all(k in expected for k in keys):
        return False
    return all(expected.get(k) == actual.get(k) for k in keys)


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


def undo_part_keys(storage: Any, collection: str, key: str) -> list[str]:
    """Clés des parties d'un lot, triées ; liste vide si le stockage est indisponible."""
    parts_coll = undo_parts_collection(collection)
    prefix = undo_part_prefix(key)
    try:
        return sorted(k for k in (storage.list_keys(parts_coll) or ())
                      if isinstance(k, str) and k.startswith(prefix))
    except Exception:
        return []


def undo_unreadable_parts(storage: Any, collection: str, key: str) -> list[str]:
    """Parties présentes mais illisibles ou mal formées, à ne jamais supprimer à l'aveugle."""
    parts_coll = undo_parts_collection(collection)
    bad: list[str] = []
    for part_key in undo_part_keys(storage, collection, key):
        try:
            doc = storage.load(parts_coll, part_key)
        except Exception:
            bad.append(part_key)
            continue
        if not isinstance(doc, dict):
            bad.append(part_key)
            continue
        item = doc.get("file") if isinstance(doc.get("file"), dict) else doc
        if not isinstance(item, dict) or not isinstance(item.get("path"), str) or not item.get("path"):
            bad.append(part_key)
    return bad


def undo_batch_key_from_part(part_key: str) -> str | None:
    """Clé du lot dont ``part_key`` est une partie (« lot__part_00001 »), ou None."""
    if not isinstance(part_key, str):
        return None
    batch, sep, index = part_key.rpartition("__part_")
    if not sep or not batch or not (index.isascii() and index.isdigit()):
        return None
    return batch


_UNDO_KEY_RE = re.compile(r"^(\d{8})-(\d{6})-\d{6}$")


def undo_key_timestamp(key: str) -> str:
    """Horodatage ISO d'une clé de lot (« 20260101-101500-000001 »), ou « » si inconnu."""
    match = _UNDO_KEY_RE.match(str(key or ""))
    if not match:
        return ""
    try:
        moment = datetime.strptime(f"{match.group(1)}{match.group(2)}", "%Y%m%d%H%M%S")
    except ValueError:
        return ""
    return moment.isoformat(timespec="seconds")


def list_undo_keys(storage: Any, collection: str = UNDO_COLLECTION) -> list[str]:
    """Clés des lots d'annulation, documents principaux et parties orphelines confondus.

    Le document principal peut manquer après une suppression interrompue ou une finalisation
    incomplète : les parties « lot__part_NNNNN » permettent encore de reconstruire le lot.
    """
    keys: set[str] = set()
    try:
        for key in storage.list_keys(collection) or ():
            if isinstance(key, str) and key:
                keys.add(key)
    except Exception as exc:
        _log.warning("Liste des lots d'annulation impossible : %s", exc)
    parts_coll = undo_parts_collection(collection)
    try:
        parts = storage.list_keys(parts_coll) or ()
    except Exception as exc:
        _log.warning("Liste des parties d'annulation impossible : %s", exc)
        parts = ()
    for part_key in parts:
        batch = undo_batch_key_from_part(part_key)
        if batch is not None:
            keys.add(batch)
    return sorted(keys)


def load_undo_record(storage: Any, collection: str, key: str) -> dict | None:
    """Charge un lot d'annulation, en récupérant les parties d'un lot interrompu."""
    raw = storage.load(collection, key)
    synthetic = raw is None
    if synthetic:
        # Document principal perdu ou illisible (suppression interrompue) : les parties
        # peuvent encore contenir les seules sauvegardes exploitables du lot.
        rec = {"version": UNDO_VERSION, "complete": False,
               "timestamp": undo_key_timestamp(key), "changes": [], "files": []}
    elif isinstance(raw, dict):
        rec = raw
    else:
        return None
    parts_coll = undo_parts_collection(collection)
    raw_files = rec.get("files")
    if rec.get("complete") is not False and isinstance(raw_files, list) and raw_files:
        return rec
    files = list(raw_files) if isinstance(raw_files, list) else []
    seen: set[tuple[Any, Any]] = set()
    for idx, f in enumerate(files):
        if isinstance(f, dict):
            seen.add((f.get("path"), f.get("index", idx)))
    prefix = undo_part_prefix(key)
    try:
        part_keys = sorted(k for k in (storage.list_keys(parts_coll) or ())
                           if isinstance(k, str) and k.startswith(prefix))
    except Exception as exc:                                   # stockage indisponible
        _log.debug("Liste des parties d'annulation impossible : %s", exc)
        part_keys = []
    for pk in part_keys:
        try:
            doc = storage.load(parts_coll, pk)
        except Exception as exc:
            _log.debug("Partie d'annulation illisible (%s) : %s", pk, exc)
            continue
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


def _undo_batch_unreadable(storage: Any, collection: str, key: str) -> bool:
    """Vrai si le lot ne contient aucun document ni partie exploitable, avec preuve matérielle.

    Une absence ou une erreur de stockage sans partie listée reste considérée comme incertaine :
    un lot valide momentanément inaccessible ne doit jamais être supprimé à l'aveugle.
    """
    try:
        raw = storage.load(collection, key)
    except Exception:
        return False
    if isinstance(raw, dict):
        if raw.get("preserved_parts"):
            return False
        if raw.get("files") or raw.get("complete") is not False:
            return False
        incomplete_empty_main = True
        main_invalid = False
    else:
        incomplete_empty_main = False
        main_invalid = raw is not None
    parts_coll = undo_parts_collection(collection)
    prefix = undo_part_prefix(key)
    try:
        part_keys = [k for k in (storage.list_keys(parts_coll) or ())
                     if isinstance(k, str) and k.startswith(prefix)]
    except Exception:
        return False
    for pk in part_keys:
        try:
            doc = storage.load(parts_coll, pk)
        except Exception:
            return False
        if isinstance(doc, dict):
            item = doc.get("file") if isinstance(doc.get("file"), dict) else doc
            if isinstance(item, dict):
                return False
    return main_invalid or incomplete_empty_main or bool(part_keys)


def next_undo_batch(storage: Any, collection: str = UNDO_COLLECTION) -> tuple[str, dict] | None:
    """Lot d'annulation le plus récent exploitable, en nettoyant les lots vides ou illisibles.

    Un lot vide laissé par un plantage avant écriture est supprimé. Un lot dont il ne reste
    que des parties illisibles est aussi nettoyé pour ne pas bloquer le bouton « Annuler ».
    """
    for candidate in reversed(list_undo_keys(storage, collection)):
        try:
            loaded = load_undo_record(storage, collection, candidate)
        except Exception as exc:
            _log.warning("Lot d'annulation illisible (%s) : %s", candidate, exc)
            continue
        if loaded and isinstance(loaded.get("files"), list) and loaded["files"]:
            return candidate, loaded
        empty_complete = (isinstance(loaded, dict) and not loaded.get("files")
                          and loaded.get("complete") is not False)
        empty_incomplete = (isinstance(loaded, dict) and not loaded.get("files")
                            and loaded.get("complete") is False)
        if (empty_complete
                or ((loaded is None or empty_incomplete)
                    and _undo_batch_unreadable(storage, collection, candidate))):
            try:
                delete_undo_batch(storage, collection, candidate)
            except Exception as exc:
                _log.warning("Lot d'annulation vide ou illisible non supprimé (%s) : %s", candidate, exc)
    return None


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


def abandon_undo_batch(storage: Any, key: str, collection: str = UNDO_COLLECTION) -> None:
    """Abandonne explicitement un lot d'annulation bloqué, sans restaurer ses fichiers.

    Supprime les parties puis le document principal (comme ``delete_undo_batch``) pour que
    les lots antérieurs redeviennent accessibles dans l'interface.
    """
    delete_undo_batch(storage, collection, key)


def new_undo_key(now: datetime | None = None) -> str:
    return (now or datetime.now()).strftime("%Y%m%d-%H%M%S-%f")


def latest_undo_key(keys: Iterable[str]) -> str | None:
    keys = sorted(keys)
    return keys[-1] if keys else None


def keys_to_prune(keys: Iterable[str], keep: int = UNDO_KEEP) -> list[str]:
    keys = sorted(keys)
    return keys[:-keep] if len(keys) > keep else []
