"""Moteur d'Azimut Scope : comparaison de deux arborescences, dossier par dossier (lecture seule, sans Qt).

Pour chaque dossier (chemin relatif à la racine), on relève les fichiers retenus par le filtre choisi. Par défaut,
on compare leurs effectifs par type, sans lire leur contenu : c'est le contrôle de la structure et des effectifs
après Convert, qui change volontairement les noms et les formats. L'audit optionnel du contenu calcule une empreinte
BLAKE2b des octets exacts de chaque fichier vérifié et apparie les contenus identiques au sein d'un même dossier, même
lorsqu'ils portent des noms différents : un renommage ne crée donc pas de différence. Pour les images lisibles par
Pillow, un dHash (empreinte perceptuelle) complète l'empreinte exacte et reconnaît un réencodage — un JPEG et son
AVIF ou WebP dans un même dossier et une même famille ne sont pas un écart. Les fichiers audio, les documents et
les autres fichiers restent comparés octet par octet. Les vidéos, elles, ne sont pas vérifiées : leurs noms et
effectifs restent listés, et un double-clic ouvre le fichier pour une comparaison manuelle. Un JSON Takeout reste
un document : s'il est inclus dans le filtre, son absence est signalée séparément de l'image. Seuls les contenus absents, modifiés ou non vérifiés comptent comme différences ;
les vidéos, jamais vérifiées, n'en créent pas.
Le filtre historique ignore les fichiers texte, JSON, scripts et sous-titres ;
l'interface peut aussi compter tous les types de fichiers ou seulement une famille (images, vidéos, audio,
documents). Les éléments cachés et les fichiers système restent toujours écartés. On compare ainsi la structure et
les effectifs, sans rien modifier.
"""
from __future__ import annotations

import os
import platform
import re
import unicodedata
import urllib.parse
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path

from azimut.core import native
from azimut.core.csvutil import csv_safe
from azimut.core.fsutil import blake2b_file, file_suffix, is_junction, open_regular
from azimut.core.imagehash import MAX_VISUAL_PIXELS, dhash_file

EXCLUDED_EXTS = frozenset({
    ".txt", ".md", ".log", ".csv", ".ini", ".json", ".xml", ".yaml", ".yml", ".cfg", ".conf", ".bak", ".html",
    ".css", ".js", ".sh", ".py", ".rst", ".toml", ".nfo", ".srt", ".vtt", ".sub", ".tex",
})
SYSTEM_FILES = frozenset({"thumbs.db", "desktop.ini", ".ds_store", ".localized"})

# Filtres de fichiers proposés dans la fenêtre. La valeur « default » conserve le comportement historique
# du moteur (tous les fichiers sauf documents, code, sous-titres et fichiers système).
FILE_KIND_DEFAULT = "default"
FILE_KIND_ALL = "all"
FILE_KIND_MEDIA = "media"
FILE_KIND_IMAGES = "images"
FILE_KIND_VIDEOS = "videos"
FILE_KIND_AUDIO = "audio"
FILE_KIND_DOCUMENTS = "documents"
FILE_KIND_OTHER = "other"                 # extensions inconnues, fichiers sans suffixe
FILE_KINDS = frozenset({
    FILE_KIND_DEFAULT, FILE_KIND_ALL, FILE_KIND_MEDIA, FILE_KIND_IMAGES,
    FILE_KIND_VIDEOS, FILE_KIND_AUDIO, FILE_KIND_DOCUMENTS, FILE_KIND_OTHER,
})

IMAGE_EXTS = frozenset({
    ".jpg", ".jpeg", ".jpe", ".jfif", ".png", ".gif", ".tif", ".tiff", ".bmp", ".webp", ".svg",
    ".heic", ".heif", ".avif", ".jxl", ".jp2", ".j2k", ".qoi", ".tga", ".psd", ".mpo", ".raw",
    ".cr2", ".cr3", ".nef", ".nrw", ".arw", ".dng", ".orf", ".rw2", ".raf", ".pef", ".srw",
    ".x3f", ".3fr", ".mef", ".rwl", ".iiq",
})
VIDEO_EXTS = frozenset({
    ".mp4", ".mov", ".avi", ".mkv", ".webm", ".3gp", ".3g2", ".m4v", ".mts", ".m2ts", ".vob",
    ".vro", ".mpg", ".mpeg", ".m2v", ".flv", ".f4v", ".wmv", ".ts", ".mxf", ".asf", ".ogv",
})
AUDIO_EXTS = frozenset({
    ".mp3", ".m4a", ".aac", ".wav", ".flac", ".ogg", ".opus", ".amr", ".wma", ".mka", ".aiff",
    ".aif", ".ac3", ".mp2", ".wv",
})
DOCUMENT_EXTS = EXCLUDED_EXTS | frozenset({
    ".pdf", ".doc", ".docx", ".odt", ".rtf", ".xls", ".xlsx", ".ods", ".ppt", ".pptx", ".odp",
    ".epub", ".mobi", ".azw3",
})

KIND_ORDER: tuple[str, ...] = (FILE_KIND_IMAGES, FILE_KIND_VIDEOS, FILE_KIND_AUDIO,
                               FILE_KIND_DOCUMENTS, FILE_KIND_OTHER)

STATE_EQUAL = "Identique"
STATE_DIFF = "Différent"
STATE_ONLY_A = "Absent de la fille"
STATE_ONLY_B = "Absent de la mère"
# Un dossier présent mais illisible n'est ni absent ni identique : son contenu n'est pas vérifié.
STATE_INACCESSIBLE = "Inaccessible"
# Un dossier absent d'un côté est signalé comme une différence : rouge, au même titre qu'un écart.
STATE_TAGS = {STATE_EQUAL: "ok", STATE_DIFF: "err", STATE_ONLY_A: "err", STATE_ONLY_B: "err",
              STATE_INACCESSIBLE: "err"}


def clean_path(raw: str) -> str:
    """Nettoie un chemin glissé-déposé : accolades, guillemets, file:// (avec %XX).

    Le décodage des pourcentages n'est appliqué **qu'aux URL** ``file://`` : un dossier nommé « 100%20Mix »
    doit rester « 100%20Mix », sinon l'analyse porte sur un autre chemin (AZ-013).
    """
    p = raw.strip()
    if p.startswith("{") and p.endswith("}"):
        p = p[1:-1].strip()
    quoted = False
    if len(p) >= 2 and p[0] == p[-1] and p[0] in ("'", '"'):
        p = p[1:-1]
        quoted = True
    else:
        p = p.strip('"').strip("'")
    if p.lower().startswith("file://"):
        p = urllib.parse.unquote(p[7:])
        if platform.system() == "Windows" and len(p) > 2 and p[0] == "/" and p[2] == ":":
            p = p[1:]
        return p
    # Un espace final entre guillemets ou dans une URL file:// est significatif.
    return p if quoted else p.strip()


def normalize_file_kinds(file_kind: str | Iterable[str]) -> frozenset[str]:
    """Normalise un filtre unique ou un ensemble de filtres, en refusant les valeurs inconnues."""
    kinds = frozenset({file_kind}) if isinstance(file_kind, str) else frozenset(file_kind)
    unknown = kinds - FILE_KINDS
    if unknown:
        raise ValueError(f"Filtre de fichiers inconnu : {sorted(unknown)!r}")
    return kinds


def _matches_kinds(name: str, kinds: frozenset[str]) -> bool:
    """Vrai si le fichier correspond à au moins un des filtres déjà normalisés."""
    if name.startswith(".") or name.lower() in SYSTEM_FILES:
        return False
    if not kinds:
        return False
    if FILE_KIND_ALL in kinds:
        return True
    suffix = file_suffix(name).lower()
    if FILE_KIND_DEFAULT in kinds and suffix not in EXCLUDED_EXTS:
        return True
    if FILE_KIND_MEDIA in kinds and (
            suffix in IMAGE_EXTS or suffix in VIDEO_EXTS or suffix in AUDIO_EXTS):
        return True
    if FILE_KIND_IMAGES in kinds and suffix in IMAGE_EXTS:
        return True
    if FILE_KIND_VIDEOS in kinds and suffix in VIDEO_EXTS:
        return True
    if FILE_KIND_AUDIO in kinds and suffix in AUDIO_EXTS:
        return True
    if FILE_KIND_DOCUMENTS in kinds and suffix in DOCUMENT_EXTS:
        return True
    if FILE_KIND_OTHER in kinds:
        known = IMAGE_EXTS | VIDEO_EXTS | AUDIO_EXTS | DOCUMENT_EXTS
        return suffix not in known
    return False


def is_counted_kinds(name: str, file_kinds: str | Iterable[str]) -> bool:
    """Vrai si le fichier correspond à au moins un des filtres demandés."""
    return _matches_kinds(name, normalize_file_kinds(file_kinds))


def is_counted_file(name: str, file_kind: str = FILE_KIND_DEFAULT) -> bool:
    """Vrai si le fichier entre dans le filtre demandé.

    Les fichiers cachés et les fichiers système sont toujours ignorés, quel que soit le filtre.
    """
    return is_counted_kinds(name, file_kind)


def is_valid_file(name: str) -> bool:
    """Filtre historique : tous les fichiers sauf textes, code, sous-titres et système."""
    return is_counted_file(name, FILE_KIND_DEFAULT)


def file_category(name: str) -> str:
    """Famille d'un fichier déjà retenu par le filtre : images, vidéos, audio, documents ou autres."""
    suffix = file_suffix(name).lower()
    if suffix in IMAGE_EXTS:
        return FILE_KIND_IMAGES
    if suffix in VIDEO_EXTS:
        return FILE_KIND_VIDEOS
    if suffix in AUDIO_EXTS:
        return FILE_KIND_AUDIO
    if suffix in DOCUMENT_EXTS:
        return FILE_KIND_DOCUMENTS
    return FILE_KIND_OTHER


def content_audited(kind: str) -> bool:
    """Vrai si le contenu de cette famille est vérifié par l'audit.

    Les vidéos en sont exclues : leur analyse perceptuelle n'était pas fiable et
    décodait chaque fichier. Elles restent listées par nom et s'ouvrent au
    double-clic pour une comparaison manuelle.
    """
    return kind != FILE_KIND_VIDEOS


_DIGITS = re.compile(r"(\d+)")


def _natural_key(name: str) -> tuple:
    """Tri naturel et insensible aux accents, indépendant de Qt."""
    if name.isascii():                              # cas courant : ni normalisation ni repli d'accents
        folded = name.lower()
    else:
        folded = "".join(char for char in unicodedata.normalize("NFKD", name)
                         if not unicodedata.combining(char)).lower()
    return tuple((1, int(part)) if part.isdecimal() else (0, part)
                 for part in _DIGITS.split(folded) if part)


@dataclass
class Structure:
    """Nombre de fichiers valides par dossier (clé = chemin relatif POSIX, « . » pour la racine)."""
    root: Path
    folders: int = 0
    files: int = 0
    counts: dict[str, int] | None = None
    # Même clé que counts, puis une entrée par famille présente : « images », « videos »…
    kinds: dict[str, dict[str, int]] | None = None
    # Même clé, puis le nom de chaque fichier retenu, classé par famille. Ces noms
    # servent à l'affichage et à l'appariement par contenu ; sans audit, ils ne
    # sont jamais comparés.
    file_names: dict[str, dict[str, tuple[str, ...]]] | None = None
    # Empreintes BLAKE2b du contenu, uniquement lorsque l'audit du contenu est
    # demandé : même clé que counts, puis famille, puis nom. None = contenu non lu.
    digests: dict[str, dict[str, dict[str, str]]] | None = None
    # Empreintes visuelles des images : elles complètent l'empreinte exacte
    # pour reconnaître un réencodage (JPEG → AVIF, WebP…). Sans audit, ou pour
    # une image illisible, elles restent absentes.
    visuals: dict[str, dict[str, dict[str, "ImageSignature"]]] | None = None
    # Dossiers listés mais illisibles : clé -> message d'erreur. Un tel dossier
    # n'est jamais compté comme vide ni déclaré identique.
    inaccessible: dict[str, str] | None = None
    # Clé d'affichage (chemin normalisé NFC) -> chemin relatif réel sur le disque.
    # Absent pour les structures construites à la main : la clé sert alors de chemin.
    paths: dict[str, str] | None = None
    # Clé d'affichage -> clé du dossier parent (None pour la racine).
    parents: dict[str, str | None] | None = None
    # Liens symboliques (fichiers ou dossiers) rencontrés, par dossier : jamais suivis
    # ni comptés comme fichiers, mais signalés comme non vérifiés.
    links: dict[str, tuple[str, ...]] | None = None

    def __post_init__(self) -> None:
        if self.counts is None:
            self.counts = {}
        if self.kinds is None:
            self.kinds = {}
        if self.file_names is None:
            self.file_names = {}
        if self.links is None:
            self.links = {}


def scan_structure(root: Path | str, cancel: Callable[[], bool] | None = None,
                   file_kind: str = FILE_KIND_DEFAULT, *,
                   file_kinds: Iterable[str] | None = None) -> Structure:
    """Parcourt une arborescence et compte, par dossier, les fichiers des filtres demandés.

    Les clés sont normalisées en NFC : un dossier « Été » copié entre macOS (NFD) et
    Linux (NFC) reste le même dossier. Le chemin réel est conservé dans ``paths``
    pour lire les fichiers. Deux dossiers distincts qui ne diffèrent que par leur
    forme Unicode reçoivent des clés distinctes et ne sont jamais fusionnés.
    Un dossier illisible est enregistré dans ``inaccessible`` avec son erreur : il
    n'est jamais compté comme vide.
    """
    kinds = normalize_file_kinds(file_kinds if file_kinds is not None else file_kind)
    raw_root = str(root)
    candidate = Path(raw_root)
    try:
        base = candidate if candidate.is_dir() else Path(clean_path(raw_root))
    except OSError:
        base = Path(clean_path(raw_root))
    if not base.exists():
        raise ValueError(f"Dossier introuvable : {base}")
    if not base.is_dir():
        raise ValueError(f"Ce n'est pas un dossier : {base}")
    result = Structure(root=base)
    used: dict[str, str] = {}
    raw_to_key: dict[str, str] = {}
    parents: dict[str, str | None] = {}
    paths: dict[str, str] = {}
    errors: dict[str, str] = {}
    links: dict[str, tuple[str, ...]] = {}

    def _relative(filename: object) -> str | None:
        if not filename:
            return None
        try:
            return Path(filename).relative_to(base).as_posix()
        except (ValueError, TypeError):
            try:
                return Path(os.path.abspath(os.fspath(filename))).relative_to(
                    Path(os.path.abspath(base))).as_posix()
            except (OSError, TypeError, ValueError):
                return None

    def _parent_raw(rel: str) -> str | None:
        if rel == ".":
            return None
        parent = Path(rel).parent.as_posix()
        return parent if parent not in ("", ".") else "."

    def _register(rel: str) -> str:
        existing = raw_to_key.get(rel)
        if existing is not None:
            return existing
        parent_raw = _parent_raw(rel)
        parent_key = raw_to_key.get(parent_raw) if parent_raw is not None else None
        if rel == ".":
            key = "."
        else:
            # La clé du parent fait partie de la clé : un dossier enfant d'un homonyme
            # Unicode conservé à part ne peut pas être rattaché au dossier canonique.
            name_norm = unicodedata.normalize("NFC", Path(rel).name)
            if parent_key is None:
                normalized = unicodedata.normalize("NFC", rel)
            elif parent_key == ".":
                normalized = name_norm
            else:
                normalized = f"{parent_key}/{name_norm}"
            key = normalized
            if key in used and used[key] != rel:
                key = rel
                if key in used and used[key] != rel:
                    suffix = 2
                    while f"{normalized} ({suffix})" in used:
                        suffix += 1
                    key = f"{normalized} ({suffix})"
        used[key] = rel
        raw_to_key[rel] = key
        paths[key] = rel
        parents[key] = parent_key if parent_raw is not None else None
        return key

    def _on_error(error: OSError) -> None:
        rel = _relative(getattr(error, "filename", None)) or "."
        key = _register(rel)
        detail = getattr(error, "strerror", None) or str(error)
        errors.setdefault(key, detail)

    for current, dirs, files in os.walk(base, followlinks=False, onerror=_on_error):
        if cancel is not None and cancel():
            break
        # Les liens de dossier ne sont jamais parcourus : ils sont signalés à part.
        real_dirs: list[str] = []
        link_names: list[str] = []
        for d in dirs:
            if d.startswith("."):
                continue
            if os.path.islink(os.path.join(current, d)) or is_junction(os.path.join(current, d)):
                link_names.append(d)
            else:
                real_dirs.append(d)
        # La forme NFC passe avant la forme décomposée (NFD) : en cas de collision,
        # le dossier canonique garde la clé normalisée et le doublon reçoit sa propre clé.
        dirs[:] = sorted(real_dirs,
                         key=lambda d: (unicodedata.normalize("NFC", d) != d, d))
        try:
            rel = Path(current).relative_to(base).as_posix()
        except ValueError:
            continue
        names_by_kind: dict[str, list[str]] = {}
        cancelled_inside = False
        for position, name in enumerate(sorted(files)):
            if position % 256 == 0 and cancel is not None and cancel():
                cancelled_inside = True
                break
            if name.startswith(".") or name.lower() in SYSTEM_FILES:
                continue
            full = os.path.join(current, name)
            if os.path.islink(full):
                link_names.append(name)
                continue
            if _matches_kinds(name, kinds):
                category = file_category(name)
                names_by_kind.setdefault(category, []).append(name)
        if cancelled_inside:
            break
        key = _register(rel)
        if link_names:
            links[key] = tuple(sorted(link_names, key=_natural_key))
        by_kind = {category: len(names) for category, names in names_by_kind.items()}
        valid = sum(by_kind.values())
        result.counts[key] = valid
        result.kinds[key] = by_kind
        result.file_names[key] = {
            category: tuple(sorted(names, key=_natural_key))
            for category, names in names_by_kind.items()
        }
        result.files += valid
        if key != ".":
            result.folders += 1
    result.inaccessible = errors
    result.paths = paths
    result.parents = parents
    result.links = links
    return result



# Un dHash de 64 bits supporte quelques bits de bruit de compression. La valeur
# 3 est celle que Dedup utilise par défaut pour « images similaires » : assez
# large pour un réencodage AVIF/WebP, assez étroit pour ne pas confondre deux
# photos différentes. Un recadrage ou une rotation changent davantage la
# signature et ne sont volontairement pas reconnus.
VISUAL_HASH_TOLERANCE = 3
VISUAL_ASPECT_TOLERANCE = 0.01
VISUAL_PIXEL_TOLERANCE = 0.02          # écart relatif maximal du nombre de pixels
_VISUAL_DENSE_THRESHOLD = 200_000      # au-delà : seuil minimal avant d'estimer le volume réel
_VISUAL_CANDIDATE_BUDGET = 2_000_000   # au-delà : appariement borné, sans graphe complet
_VISUAL_CANDIDATE_LIMIT = 32           # candidats examinés par image en mode dense
_FULL64 = (1 << 64) - 1


@dataclass(frozen=True)
class ImageSignature:
    """Empreinte perceptuelle d'une image : dHash 64 bits et dimensions orientées."""
    dhash: int
    width: int
    height: int

    @property
    def aspect(self) -> float:
        return self.width / self.height if self.height else 0.0


# Plafond de pixels décodés pour une empreinte visuelle : au-delà, seule l'empreinte
# exacte fait foi. Le JPEG reste accepté au-delà si son décodage réduit (draft) tient
# dans ce budget ; les formats sans décodage réduit (PNG, WebP, TIFF…) sont refusés.
VISUAL_MAX_PIXELS = MAX_VISUAL_PIXELS


def image_signature(path: Path | str) -> ImageSignature:
    """Calcule l'empreinte visuelle d'une image, ou lève OSError si elle est illisible.

    L'ouverture utilise O_NOFOLLOW et vérifie le type de fichier avant de laisser
    Pillow décoder : un lien symbolique ne peut pas être suivi, même s'il remplace
    le fichier entre le contrôle et la lecture.
    """
    try:
        with open_regular(path) as handle:
            dhash, width, height = dhash_file(handle, max_pixels=VISUAL_MAX_PIXELS)
    except OSError:
        raise
    except Exception as exc:  # noqa: BLE001 - Pillow lève des types variés
        raise OSError(str(exc)) from exc
    return ImageSignature(dhash, width, height)


def visual_similar(a: ImageSignature | None, b: ImageSignature | None) -> bool:
    """Vrai si deux images ont la même empreinte perceptuelle à la tolérance près."""
    if a is None or b is None:
        return False
    # Une image uniforme (ciel, fond noir…) donne un hash sans information :
    # la comparer à une autre image uniforme créerait de faux identiques.
    if a.dhash in (0, _FULL64) or b.dhash in (0, _FULL64):
        return False
    if not a.height or not b.height:
        return False
    tolerance = VISUAL_ASPECT_TOLERANCE * max(a.aspect, b.aspect)
    if abs(a.aspect - b.aspect) > tolerance:
        return False
    pixels_a, pixels_b = a.width * a.height, b.width * b.height
    if abs(pixels_a - pixels_b) > VISUAL_PIXEL_TOLERANCE * max(pixels_a, pixels_b):
        return False
    return (a.dhash ^ b.dhash).bit_count() <= VISUAL_HASH_TOLERANCE


def full_digest(path: Path | str, cancel: Callable[[], bool] | None = None) -> str | None:
    """Empreinte BLAKE2b-256 du contenu d'un fichier, en lecture seule.

    Même algorithme que Dedup (BLAKE2b, 32 octets). ``None`` si l'annulation est
    demandée pendant la lecture ; les erreurs d'accès sont laissées à l'appelant.
    Un objet qui n'est pas un fichier régulier (tube nommé, périphérique) est refusé au lieu
    d'être ouvert : ``open()`` sur un tube nommé bloque tant qu'aucun écrivain n'écrit, ce qui
    figerait l'audit sans annulation possible.
    """
    return blake2b_file(path, cancel)


_DEFAULT_FULL_DIGEST = full_digest         # un wrapper remplacé impose le repli fichier par fichier


def folder_path(structure: Structure, folder: str) -> Path:
    """Chemin absolu réel d'un dossier (clé NFC -> chemin relatif d'origine)."""
    rel = (structure.paths or {}).get(folder, folder)
    return structure.root if rel == "." else structure.root / rel


def file_path(structure: Structure, folder: str, name: str) -> Path:
    """Chemin absolu d'un fichier relevé dans une structure."""
    return folder_path(structure, folder) / name


def iter_files(structure: Structure) -> Iterator[tuple[str, str, str]]:
    """Parcourt les fichiers retenus d'une structure : (dossier, famille, nom)."""
    for folder, kinds in structure.file_names.items():
        for kind, names in kinds.items():
            for name in names:
                yield folder, kind, name


def record_digest(structure: Structure, folder: str, kind: str, name: str, digest: str) -> None:
    """Enregistre une empreinte dans la structure (allouée par l'audit du contenu)."""
    if structure.digests is None:
        structure.digests = {}
    structure.digests.setdefault(folder, {}).setdefault(kind, {})[name] = digest


def record_visual(structure: Structure, folder: str, kind: str, name: str,
                  signature: ImageSignature) -> None:
    """Enregistre l'empreinte visuelle d'une image (audit du contenu uniquement)."""
    if structure.visuals is None:
        structure.visuals = {}
    structure.visuals.setdefault(folder, {}).setdefault(kind, {})[name] = signature


def visual_for(structure: Structure, folder: str, kind: str, name: str) -> ImageSignature | None:
    """Empreinte visuelle d'un fichier, si elle a pu être calculée."""
    return (structure.visuals or {}).get(folder, {}).get(kind, {}).get(name)


def _content_key(structure: Structure, folder: str, kind: str, name: str) -> str:
    """Empreinte d'un fichier, ou sentinelle unique si elle manque (fichier illisible)."""
    digest = (structure.digests or {}).get(folder, {}).get(kind, {}).get(name)
    if digest is not None:
        return digest
    return f"\x00{structure.root}\x00{folder}\x00{kind}\x00{name}"


def _unverified(*digests: str) -> bool:
    """Vrai si une empreinte manque ou est la sentinelle d'un fichier illisible."""
    return any(digest.startswith("\x00") for digest in digests)


def _folder_inaccessible(cmp: Comparison, folder: str) -> bool:
    """Vrai si le dossier n'a pas pu être lu d'un côté au moins."""
    return folder in (cmp.a.inaccessible or {}) or folder in (cmp.b.inaccessible or {})


@dataclass(frozen=True)
class Row:
    """Effectifs d'un dossier de chaque côté (le contenu est vérifié à part)."""
    folder: str
    count_a: int | None
    count_b: int | None
    inaccessible_a: bool = False
    inaccessible_b: bool = False
    links_a: tuple[str, ...] = ()
    links_b: tuple[str, ...] = ()

    @property
    def has_links(self) -> bool:
        return bool(self.links_a or self.links_b)

    @property
    def state(self) -> str:
        if self.inaccessible_a or self.inaccessible_b:
            return STATE_INACCESSIBLE
        if self.count_a is None:
            return STATE_ONLY_B
        if self.count_b is None:
            return STATE_ONLY_A
        if self.count_a != self.count_b:
            return STATE_DIFF
        if self.has_links:
            return STATE_DIFF
        return STATE_EQUAL

    @property
    def delta(self) -> int:
        return (self.count_b or 0) - (self.count_a or 0)


@dataclass(frozen=True)
class KindRow:
    """Effectif d'une famille de fichiers dans un dossier, des deux côtés."""
    folder: str
    kind: str
    count_a: int
    count_b: int
    present_a: bool
    present_b: bool
    content: bool = False
    content_equal: bool = True

    @property
    def state(self) -> str:
        if not self.present_a:
            return STATE_ONLY_B
        if not self.present_b:
            return STATE_ONLY_A
        if self.count_a != self.count_b:
            return STATE_DIFF
        if self.content and not self.content_equal:
            return STATE_DIFF
        return STATE_EQUAL

    @property
    def delta(self) -> int:
        return self.count_b - self.count_a


@dataclass(frozen=True)
class FileRow:
    """Un fichier d'une famille, avec les noms appariés et l'état de son contenu.

    En audit du contenu, ``name_a`` et ``name_b`` portent les noms réellement
    appariés : deux contenus identiques portant des noms différents forment une
    seule ligne neutre « ancien → nouveau ». Sans audit, les deux valent le nom
    affiché du côté où le fichier existe.
    """
    folder: str
    kind: str
    name: str
    present_a: bool
    present_b: bool
    name_a: str | None = None
    name_b: str | None = None
    content: bool = False
    same_content: bool = True
    unverified: bool = False
    visual: bool = False                # appariement par dHash, pas par octets exacts

    @property
    def state(self) -> str:
        if self.content and self.unverified:
            return STATE_DIFF                     # jamais « absent » ni « identique » sans lecture
        if not self.present_a:
            return STATE_ONLY_B
        if not self.present_b:
            return STATE_ONLY_A
        if self.content and not self.same_content:
            return STATE_DIFF
        return STATE_EQUAL

    @property
    def renamed(self) -> bool:
        """Deux fichiers présents, même contenu vérifié, mais des noms différents."""
        return bool(self.content and not self.unverified and self.present_a and self.present_b
                    and _nfc_name(self.name_a or "") != _nfc_name(self.name_b or ""))

    @property
    def count_a(self) -> int | None:
        return 1 if self.present_a else None

    @property
    def count_b(self) -> int | None:
        return 1 if self.present_b else None


@dataclass
class Comparison:
    a: Structure
    b: Structure
    rows: list[Row]
    # L'audit du contenu est optionnel : il lit les fichiers et compare leurs
    # empreintes. Sans lui, seuls les effectifs par type sont comparés.
    compare_content: bool = False
    # Appariements et états calculés à la demande : la peinture Qt redemande
    # souvent le même état, et le contenu d'une famille ne change pas après
    # l'analyse. Ces caches restent internes et n'affectent pas l'égalité.
    _pairs_cache: dict[tuple[str, str], list[FileRow]] = field(
        default_factory=dict, init=False, repr=False, compare=False)
    _state_cache: dict[str, str] = field(
        default_factory=dict, init=False, repr=False, compare=False)
    _summary_cache: dict[str, ContentSummary] | None = field(
        default=None, init=False, repr=False, compare=False)
    _total_summary_cache: ContentSummary | None = field(
        default=None, init=False, repr=False, compare=False)
    # Familles par dossier : la reconstruction d'un modèle ou une recherche les
    # redemande souvent pour les mêmes dossiers ; elles ne changent pas après l'analyse.
    _kind_cache: dict[tuple[str, bool, bool, bool], list["KindRow"]] = field(
        default_factory=dict, init=False, repr=False, compare=False)
    _cancel: Callable[[], bool] | None = field(default=None, init=False, repr=False, compare=False)

    @property
    def folder_delta(self) -> int:
        return self.b.folders - self.a.folders

    @property
    def file_delta(self) -> int:
        return self.b.files - self.a.files

    @cached_property
    def has_videos(self) -> bool:
        """Vrai si au moins une vidéo figure dans l'une des deux structures."""
        return any(counts.get(FILE_KIND_VIDEOS, 0)
                   for structure in (self.a, self.b)
                   for counts in (structure.kinds or {}).values())

    @property
    def links_total(self) -> int:
        """Nombre total de liens symboliques rencontrés des deux côtés."""
        return sum(len(names) for structure in (self.a, self.b)
                   for names in (structure.links or {}).values())

    @property
    def identical(self) -> bool:
        return (self.folder_delta == 0 and self.file_delta == 0
                and all(not row_has_differences(self, row) for row in self.rows))

    @property
    def inaccessible_folders(self) -> list[str]:
        """Dossiers qui existent mais n'ont pas pu être lus, d'un côté ou de l'autre."""
        return [row.folder for row in self.rows if row.state == STATE_INACCESSIBLE]

    def folder_parent(self, folder: str) -> str | None:
        """Clé du dossier parent, issue du parcours réel quand elle est connue."""
        for structure in (self.a, self.b):
            parents = structure.parents
            if parents is not None and folder in parents:
                return parents[folder]
        return _parent_of(folder)

    def differences(self) -> list[Row]:
        return [row for row in self.rows if row_has_differences(self, row)]


def compare(a: Structure, b: Structure, *, compare_content: bool = False,
            cancel: Callable[[], bool] | None = None) -> Comparison:
    """Compare deux structures ; l'audit du contenu exige des empreintes déjà calculées."""
    if compare_content and (a.digests is None or b.digests is None):
        raise ValueError("Empreintes absentes : relancez l'analyse avec « Vérifier le contenu ».")
    inaccessible_a = a.inaccessible or {}
    inaccessible_b = b.inaccessible or {}
    links_a = a.links or {}
    links_b = b.links or {}
    keys = sorted(set(a.counts) | set(b.counts) | set(inaccessible_a) | set(inaccessible_b)
                  | set(links_a) | set(links_b))
    rows = [Row(k, a.counts.get(k), b.counts.get(k), k in inaccessible_a, k in inaccessible_b,
                tuple(links_a.get(k, ())), tuple(links_b.get(k, ())))
            for k in keys]
    comparison = Comparison(a, b, rows, compare_content)
    comparison._cancel = cancel
    return comparison


def _check_cancel(cancel: Callable[[], bool] | None) -> None:
    if cancel is not None and cancel():
        from azimut.core.workers import CancelledError
        raise CancelledError()


def _maximum_visual_pairs(adj: dict[str, list[str]],
                          cancel: Callable[[], bool] | None = None) -> dict[str, str]:
    """Appariement biparti maximal (chemins augmentants, sans récursion).

    Un simple glouton par image A peut laisser une image A2 sans partenaire
    alors qu'une permutation A1–B2 / A2–B1 existe. Les listes de candidats sont
    triées par distance avant la recherche. Les sommets B visités par une
    recherche infructueuse sont réutilisés tant que l'appariement ne change pas.
    """
    pair_a: dict[str, str] = {}
    pair_b: dict[str, str] = {}
    starts = sorted(adj, key=_natural_key)
    dead_b: set[str] = set()
    while True:
        progress = False
        for start in starts:
            _check_cancel(cancel)
            if start in pair_a:
                continue
            parent_b: dict[str, str] = {}
            queue: deque[str] = deque([start])
            queued_a = {start}
            target: str | None = None
            steps = 0
            while queue and target is None:
                name_a = queue.popleft()
                steps += 1
                if steps % 32 == 0:
                    _check_cancel(cancel)
                for name_b in adj[name_a]:
                    if name_b in parent_b or name_b in dead_b:
                        continue
                    parent_b[name_b] = name_a
                    other_a = pair_b.get(name_b)
                    if other_a is None:
                        target = name_b
                        break
                    if other_a not in queued_a:
                        queued_a.add(other_a)
                        queue.append(other_a)
            if target is None:
                dead_b.update(parent_b)
                continue
            name_b = target
            while name_b is not None:
                name_a = parent_b[name_b]
                previous = pair_a.get(name_a)
                pair_a[name_a] = name_b
                pair_b[name_b] = name_a
                name_b = previous
            dead_b.clear()
            progress = True
        if not progress:
            return pair_a


def _visual_pairs_dense(sigs_a: dict[str, ImageSignature],
                        sigs_b: dict[str, ImageSignature],
                        cancel: Callable[[], bool] | None = None) -> dict[str, str]:
    """Appariement borné pour les grands ensembles d'images proches.

    Apparie d'abord les dHash identiques, puis n'examine qu'un nombre borné de
    candidats par image, répartis circulairement dans les groupes d'octets.
    """
    def sort_key(name: str) -> tuple:
        return (_natural_key(name), name)

    by_hash_b: dict[int, deque[str]] = {}
    for name in sorted(sigs_b, key=sort_key):
        by_hash_b.setdefault(sigs_b[name].dhash, deque()).append(name)
    pairs: dict[str, str] = {}
    used_b: set[str] = set()
    remaining_a: list[str] = []
    for name_a in sorted(sigs_a, key=sort_key):
        _check_cancel(cancel)
        sig_a = sigs_a[name_a]
        group = by_hash_b.get(sig_a.dhash)
        chosen: str | None = None
        if group:
            # Groupe borné : au-delà de quelques essais, la différence vient des
            # dimensions et non du dHash ; la phase de candidats prend le relais.
            for _ in range(min(len(group), 8)):
                candidate = group.popleft()
                if visual_similar(sig_a, sigs_b[candidate]):
                    chosen = candidate
                    break
                group.append(candidate)
        if chosen is None:
            remaining_a.append(name_a)
        else:
            pairs[name_a] = chosen
            used_b.add(chosen)
    remaining_b = [name for name in sorted(sigs_b, key=sort_key) if name not in used_b]
    if not remaining_a or not remaining_b:
        return pairs
    by_byte: dict[tuple[int, int], list[str]] = {}
    for name in remaining_b:
        sig = sigs_b[name]
        for chunk in range(8):
            by_byte.setdefault((chunk, (sig.dhash >> (8 * chunk)) & 0xFF), []).append(name)
    for rank, name_a in enumerate(remaining_a):
        _check_cancel(cancel)
        sig_a = sigs_a[name_a]
        seen: set[str] = set()
        edges: list[tuple[int, float, tuple, str]] = []
        examined = 0
        for chunk in range(8):
            bucket = by_byte.get((chunk, (sig_a.dhash >> (8 * chunk)) & 0xFF))
            if not bucket:
                continue
            start = (rank * 7 + chunk * 3) % len(bucket)
            for offset in range(min(len(bucket), 8)):
                if examined >= _VISUAL_CANDIDATE_LIMIT:
                    break
                candidate = bucket[(start + offset) % len(bucket)]
                examined += 1
                if candidate in seen or candidate in used_b:
                    continue
                seen.add(candidate)
                if examined % 8 == 0:
                    _check_cancel(cancel)
                sig_b = sigs_b[candidate]
                if visual_similar(sig_a, sig_b):
                    edges.append(((sig_a.dhash ^ sig_b.dhash).bit_count(),
                                  abs(sig_a.aspect - sig_b.aspect),
                                  sort_key(candidate), candidate))
            if examined >= _VISUAL_CANDIDATE_LIMIT:
                break
        if edges:
            edges.sort()
            for edge in edges:
                candidate = edge[-1]
                if candidate not in used_b:
                    pairs[name_a] = candidate
                    used_b.add(candidate)
                    break
    return pairs


def _visual_chunks() -> tuple[tuple[int, int], ...]:
    """Découpage du dHash : 4 mots de 16 bits suffisent pour une tolérance ≤ 3."""
    if VISUAL_HASH_TOLERANCE <= 3:
        return ((0, 0xFFFF), (16, 0xFFFF), (32, 0xFFFF), (48, 0xFFFF))
    return tuple((8 * index, 0xFF) for index in range(8))


def _visual_candidate_volume(sigs_a: dict[str, ImageSignature], sigs_b: dict[str, ImageSignature],
                             chunks: Sequence[tuple[int, int]]) -> int:
    """Nombre de candidats indexés entre A et B, sans construire les paires."""
    histograms: list[dict[int, int]] = []
    for shift, mask in chunks:
        counts: dict[int, int] = {}
        for sig in sigs_b.values():
            value = (sig.dhash >> shift) & mask
            counts[value] = counts.get(value, 0) + 1
        histograms.append(counts)
    return sum(counts.get((sig.dhash >> shift) & mask, 0)
               for sig in sigs_a.values()
               for (shift, mask), counts in zip(chunks, histograms, strict=True))


def _visual_use_dense(sigs_a: dict[str, ImageSignature], sigs_b: dict[str, ImageSignature]) -> bool:
    """Choisit le mode borné sur le volume réel de candidats, pas sur |A|×|B|."""
    if len(sigs_a) * len(sigs_b) <= _VISUAL_DENSE_THRESHOLD:
        return False
    return _visual_candidate_volume(sigs_a, sigs_b, _visual_chunks()) > _VISUAL_CANDIDATE_BUDGET


def _visual_pairs_python(sigs_a: dict[str, ImageSignature],
                         sigs_b: dict[str, ImageSignature],
                         cancel: Callable[[], bool] | None = None) -> dict[str, str]:
    """Repli Python de l'appariement visuel : mêmes candidats, tri et affectation globale."""
    _check_cancel(cancel)
    if _visual_use_dense(sigs_a, sigs_b):
        return _visual_pairs_dense(sigs_a, sigs_b, cancel=cancel)
    chunks = _visual_chunks()
    by_bucket: dict[tuple[int, int], list[str]] = {}
    for name, sig in sigs_b.items():
        for chunk_index, (shift, mask) in enumerate(chunks):
            by_bucket.setdefault((chunk_index, (sig.dhash >> shift) & mask), []).append(name)
    natural_b = {name: _natural_key(name) for name in sigs_b}
    adjacency: dict[str, list[str]] = {}
    for position, (name_a, sig_a) in enumerate(sigs_a.items()):
        if position % 32 == 0:
            _check_cancel(cancel)
        candidates: set[str] = set()
        for chunk_index, (shift, mask) in enumerate(chunks):
            candidates.update(by_bucket.get((chunk_index, (sig_a.dhash >> shift) & mask), ()))
        edges = [
            ((sig_a.dhash ^ sigs_b[name_b].dhash).bit_count(),
             abs(sig_a.aspect - sigs_b[name_b].aspect), natural_b[name_b], name_b)
            for name_b in candidates if visual_similar(sig_a, sigs_b[name_b])
        ]
        if edges:
            edges.sort()
            adjacency[name_a] = [edge[-1] for edge in edges]
    return _maximum_visual_pairs(adjacency, cancel=cancel)


def _visual_pairs(sigs_a: dict[str, ImageSignature],
                  sigs_b: dict[str, ImageSignature],
                  cancel: Callable[[], bool] | None = None) -> dict[str, str]:
    """Appariement visuel global : extension Rust si disponible, sinon repli Python."""
    _check_cancel(cancel)
    if _visual_use_dense(sigs_a, sigs_b):
        return _visual_pairs_dense(sigs_a, sigs_b, cancel=cancel)
    accelerator = native.load()
    if accelerator is None:
        return _visual_pairs_python(sigs_a, sigs_b, cancel=cancel)
    names_a = list(sigs_a)
    names_b = list(sigs_b)
    values_a = [sigs_a[name] for name in names_a]
    values_b = [sigs_b[name] for name in names_b]
    # Signature inhabituelle (dimension négative ou hors 64 bits) : le repli Python garde
    # exactement la sémantique d'origine au lieu de convertir des entiers non représentables.
    limit = (1 << 64) - 1
    if any(not isinstance(sig.width, int) or not isinstance(sig.height, int)
           or not isinstance(sig.dhash, int)
           or not 0 <= sig.width <= limit or not 0 <= sig.height <= limit
           or not 0 <= sig.dhash <= limit for sig in (*values_a, *values_b)):
        return _visual_pairs_python(sigs_a, sigs_b, cancel=cancel)
    order_a = sorted(range(len(names_a)), key=lambda idx: _natural_key(names_a[idx]))
    order_b = sorted(range(len(names_b)), key=lambda idx: (_natural_key(names_b[idx]), names_b[idx]))
    options: dict = {}
    if cancel is not None:
        def rust_check() -> None:
            _check_cancel(cancel)
        options["check"] = rust_check
    try:
        pairs = accelerator.pair_visual_images(
            [sig.dhash for sig in values_a], [sig.width for sig in values_a],
            [sig.height for sig in values_a],
            [sig.dhash for sig in values_b], [sig.width for sig in values_b],
            [sig.height for sig in values_b], order_a, order_b,
            VISUAL_HASH_TOLERANCE, VISUAL_ASPECT_TOLERANCE,
            pixel_tolerance=VISUAL_PIXEL_TOLERANCE, **options)
    except (TypeError, OverflowError, ValueError):
        # Plafond d'arêtes ou validation native : le repli Python garde le résultat exact.
        return _visual_pairs_python(sigs_a, sigs_b, cancel=cancel)
    return {names_a[idx_a]: names_b[idx_b] for idx_a, idx_b in pairs}


def _pair_visual_images(cmp: Comparison, folder: str, kind: str, names_a: list[str], names_b: list[str],
                        used_a: set[str], used_b: set[str], rows: list[FileRow]) -> None:
    """Apparie les images réencodées dont les octets diffèrent mais le dHash est proche.

    L'index par octet de dHash évite de comparer toutes les paires : si deux
    empreintes sont à une distance ≤ 3, elles partagent forcément au moins un
    de leurs huit octets. Les candidats sont ensuite vérifiés par la distance
    complète et par le rapport d'aspect. L'affectation est globale : une image
    A ne prend pas le partenaire dont une autre A a besoin.
    """
    if kind != FILE_KIND_IMAGES:
        return
    sigs_a = {name: visual_for(cmp.a, folder, kind, name)
              for name in names_a if name not in used_a}
    sigs_b = {name: visual_for(cmp.b, folder, kind, name)
              for name in names_b if name not in used_b}
    sigs_a = {name: sig for name, sig in sigs_a.items() if sig is not None}
    sigs_b = {name: sig for name, sig in sigs_b.items() if sig is not None}
    if not sigs_a or not sigs_b:
        return
    matching = _visual_pairs(sigs_a, sigs_b, cancel=cmp._cancel)
    for name_a, name_b in sorted(matching.items(), key=lambda pair: _natural_key(pair[0])):
        display = _display_pair(name_a, name_b)
        rows.append(FileRow(folder, kind, display, True, True, name_a, name_b,
                            content=True, visual=True))
        used_a.add(name_a)
        used_b.add(name_b)


def _nfc_name(name: str) -> str:
    """Forme canonique d'un nom de fichier, pour apparier NFC et NFD sans changer le disque."""
    return unicodedata.normalize("NFC", name)


def _name_groups(names: Iterable[str]) -> dict[str, list[str]]:
    groups: dict[str, list[str]] = {}
    for name in names:
        groups.setdefault(_nfc_name(name), []).append(name)
    return groups


def _pair_name_lists(names_a: Sequence[str], names_b: Sequence[str]) -> tuple[list[tuple[str, str]], list[str], list[str]]:
    """Apparie les noms d'un même dossier : forme brute identique d'abord, puis NFC/NFD."""
    remaining_b = list(names_b)
    pairs: list[tuple[str, str]] = []
    unmatched_a: list[str] = []
    for name_a in names_a:
        if name_a in remaining_b:
            remaining_b.remove(name_a)
            pairs.append((name_a, name_a))
        else:
            unmatched_a.append(name_a)
    count = min(len(unmatched_a), len(remaining_b))
    pairs.extend(zip(unmatched_a[:count], remaining_b[:count], strict=False))
    pairs.sort(key=lambda pair: (_natural_key(_nfc_name(pair[0])), pair[0], pair[1]))
    return pairs, unmatched_a[count:], remaining_b[count:]


def _canonical_name_pairs(names_a: Sequence[str], names_b: Sequence[str]) -> list[tuple[str, str]]:
    groups_a, groups_b = _name_groups(names_a), _name_groups(names_b)
    pairs: list[tuple[str, str]] = []
    for key in sorted(set(groups_a) | set(groups_b), key=_natural_key):
        matched, _only_a, _only_b = _pair_name_lists(groups_a.get(key, ()), groups_b.get(key, ()))
        pairs.extend(matched)
    return pairs


def _display_pair(name_a: str, name_b: str) -> str:
    if name_a == name_b:
        return name_a
    if _nfc_name(name_a) == _nfc_name(name_b):
        return _nfc_name(name_a)
    return f"{name_a} → {name_b}"


def _content_pairs(cmp: Comparison, folder: str, kind: str) -> list[FileRow]:
    """Apparie les fichiers d'une famille par contenu, puis par nom restant.

    Le contenu identique prime : un fichier dont le contenu se retrouve sous un
    autre nom n'est pas un écart, même si son propre nom a changé de contenu.
    Le nom ne sert qu'à préférer un libellé lisible et, en dernier recours, à
    signaler une modification sur place (un même nom, un contenu nouveau). Les
    contenus sans équivalent restent absents d'un côté. Le résultat est mis en
    cache : l'analyse ne modifie plus les structures ensuite.
    """
    cached = cmp._pairs_cache.get((folder, kind))
    if cached is not None:
        return cached
    names_a = list(cmp.a.file_names.get(folder, {}).get(kind, ()))
    names_b = list(cmp.b.file_names.get(folder, {}).get(kind, ()))
    digest_a = {name: _content_key(cmp.a, folder, kind, name) for name in names_a}
    digest_b = {name: _content_key(cmp.b, folder, kind, name) for name in names_b}
    # Un dossier illisible d'un côté ne permet de vérifier aucun de ses fichiers :
    # ceux de l'autre côté sont comptés comme non vérifiés, jamais comme écarts prouvés.
    blocked = _folder_inaccessible(cmp, folder)
    rows: list[FileRow] = []
    used_a: set[str] = set()
    used_b: set[str] = set()

    # 1. Même contenu : le nom n'est qu'une préférence d'affichage (NFC/NFD appariés).
    for name_a, name_b in _canonical_name_pairs(names_a, names_b):
        if digest_a[name_a] != digest_b[name_b]:
            continue
        rows.append(FileRow(folder, kind, _display_pair(name_a, name_b), True, True,
                            name_a, name_b, content=True,
                            unverified=blocked or _unverified(digest_a[name_a], digest_b[name_b])))
        used_a.add(name_a)
        used_b.add(name_b)

    # 2. Même contenu sous des noms différents : un renommage n'est pas un écart.
    # Des deques gardent l'appariement linéaire, même avec des milliers de
    # doublons de même contenu.
    by_digest_a: dict[str, deque[str]] = {}
    by_digest_b: dict[str, deque[str]] = {}
    for name in names_a:
        if name not in used_a:
            by_digest_a.setdefault(digest_a[name], deque()).append(name)
    for name in names_b:
        if name not in used_b:
            by_digest_b.setdefault(digest_b[name], deque()).append(name)
    for digest, candidates_a in by_digest_a.items():
        candidates_b = by_digest_b.get(digest)
        if not candidates_b:
            continue
        while candidates_a and candidates_b:
            name_a = candidates_a.popleft()
            name_b = candidates_b.popleft()
            rows.append(FileRow(folder, kind, _display_pair(name_a, name_b), True, True,
                                name_a, name_b, content=True,
                                unverified=blocked or _unverified(digest)))
            used_a.add(name_a)
            used_b.add(name_b)

    # 3. Images réencodées : mêmes pixels, octets différents (JPEG → AVIF…).
    _pair_visual_images(cmp, folder, kind, names_a, names_b, used_a, used_b, rows)

    # 4. Même nom restant, contenu différent : une modification sur place.
    left_a = [name for name in names_a if name not in used_a]
    left_b = [name for name in names_b if name not in used_b]
    for name_a, name_b in _canonical_name_pairs(left_a, left_b):
        rows.append(FileRow(folder, kind, _display_pair(name_a, name_b), True, True,
                            name_a, name_b, content=True, same_content=False,
                            unverified=blocked or _unverified(digest_a[name_a], digest_b[name_b])))
        used_a.add(name_a)
        used_b.add(name_b)

    # 5. Contenus sans équivalent de l'autre côté.
    for name in names_a:
        if name not in used_a:
            rows.append(FileRow(folder, kind, name, True, False, name, None, content=True,
                                unverified=blocked or _unverified(digest_a[name])))
    for name in names_b:
        if name not in used_b:
            rows.append(FileRow(folder, kind, name, False, True, None, name, content=True,
                                unverified=blocked or _unverified(digest_b[name])))
    rows.sort(key=lambda row: _natural_key(row.name_a or row.name_b or row.name))
    cmp._pairs_cache[(folder, kind)] = rows
    return rows


def kind_rows(cmp: Comparison, folder: str, only_differences: bool = False,
              folder_row: Row | None = None) -> list[KindRow]:
    """Familles de fichiers présentes dans un dossier, dans l'ordre d'affichage.

    Une famille n'apparaît que si au moins un fichier existe d'un côté. En audit
    du contenu, elle est différente dès qu'un contenu manque ou a changé, même si
    les deux côtés ont le même effectif ; par défaut, seuls les effectifs par type
    sont comparés. Avec ``only_differences``, seules les familles différentes sont
    gardées ; une famille d'un dossier absent d'un côté reste visible.
    ``folder_row`` évite une recherche linéaire quand l'appelant construit un arbre.
    """
    if folder_row is None:
        folder_row = next((row for row in cmp.rows if row.folder == folder), None)
    if folder_row is None:
        return []
    present_a = folder_row.count_a is not None
    present_b = folder_row.count_b is not None
    cache_key = (folder, bool(only_differences), present_a, present_b)
    cached = cmp._kind_cache.get(cache_key)
    if cached is not None:
        return list(cached)
    kinds_a = cmp.a.kinds.get(folder, {})
    kinds_b = cmp.b.kinds.get(folder, {})
    rows: list[KindRow] = []
    for kind in KIND_ORDER:
        count_a = kinds_a.get(kind, 0)
        count_b = kinds_b.get(kind, 0)
        if not count_a and not count_b:
            continue
        content = cmp.compare_content and content_audited(kind)
        content_equal = True
        if content and present_a and present_b:
            content_equal = all(row.state == STATE_EQUAL
                                for row in _content_pairs(cmp, folder, kind))
        row = KindRow(folder, kind, count_a, count_b,
                      present_a, present_b,
                      content, content_equal)
        if only_differences and row.state == STATE_EQUAL:
            continue
        rows.append(row)
    cmp._kind_cache[cache_key] = rows
    return list(rows)


def file_rows(cmp: Comparison, folder: str, kind: str,
              only_differences: bool = False) -> list[FileRow]:
    """Fichiers d'une famille, dans l'ordre naturel, avec leur présence de chaque côté.

    Sans audit du contenu, l'identité d'un fichier est son nom relatif ; les noms
    sont toujours listés, mais aucun écart n'est compté. En audit du contenu, les
    fichiers sont appariés par contenu, puis par nom restant : un fichier identique
    renommé reste neutre. Les vidéos ne sont jamais vérifiées : elles restent
    listées par nom, pour une comparaison manuelle. ``only_differences`` ne retire
    les lignes égales que pour les familles réellement auditées.
    """
    audited = cmp.compare_content and content_audited(kind)
    if audited:
        result = _content_pairs(cmp, folder, kind)
    else:
        names_a = list(cmp.a.file_names.get(folder, {}).get(kind, ()))
        names_b = list(cmp.b.file_names.get(folder, {}).get(kind, ()))
        groups_a, groups_b = _name_groups(names_a), _name_groups(names_b)
        result: list[FileRow] = []
        for key in sorted(set(groups_a) | set(groups_b), key=_natural_key):
            pairs, only_a, only_b = _pair_name_lists(groups_a.get(key, ()), groups_b.get(key, ()))
            for name_a, name_b in pairs:
                result.append(FileRow(folder, kind, _display_pair(name_a, name_b), True, True,
                                      name_a, name_b))
            for name in only_a:
                result.append(FileRow(folder, kind, name, True, False, name, None))
            for name in only_b:
                result.append(FileRow(folder, kind, name, False, True, None, name))
    if only_differences and audited:
        result = [row for row in result if row.state != STATE_EQUAL]
    return result


@dataclass(frozen=True)
class ContentSummary:
    """Bilan du contenu : fichiers à traiter et fichiers dont la lecture a échoué.

    Un fichier non vérifié est toujours compté comme différent : on ne peut pas
    affirmer qu'il est identique. Il reste distinct pour que l'interface et les
    rapports ne le présentent pas comme une modification prouvée.
    """
    different_files: int = 0
    unverified_files: int = 0
    visual_pairs: int = 0
    links: int = 0

    @property
    def verified_differences(self) -> int:
        return self.different_files - self.unverified_files


def content_summaries(cmp: Comparison) -> dict[str, ContentSummary]:
    """Bilan du contenu de chaque dossier, calculé une fois pour tous ses fichiers."""
    if cmp._summary_cache is not None:
        return cmp._summary_cache
    counts = {row.folder: [0, 0, 0, len(row.links_a) + len(row.links_b)] for row in cmp.rows}
    if cmp.compare_content:
        for row in cmp.rows:
            different, unverified, visual, _links = counts[row.folder]
            for kind in kind_rows(cmp, row.folder, folder_row=row):
                if not kind.content:
                    continue                        # vidéos : contenu non vérifié
                for file in file_rows(cmp, row.folder, kind.kind):
                    if file.visual:
                        visual += 1
                    if file.state == STATE_EQUAL:
                        continue
                    different += 1
                    if file.unverified:
                        unverified += 1
            counts[row.folder] = [different, unverified, visual, _links]
    cmp._summary_cache = {folder: ContentSummary(different, unverified, visual, links)
                          for folder, (different, unverified, visual, links) in counts.items()}
    return cmp._summary_cache


def _sum_summaries(summaries: dict[str, ContentSummary]) -> ContentSummary:
    return ContentSummary(
        different_files=sum(item.different_files for item in summaries.values()),
        unverified_files=sum(item.unverified_files for item in summaries.values()),
        visual_pairs=sum(item.visual_pairs for item in summaries.values()),
        links=sum(item.links for item in summaries.values()),
    )


def content_summary(cmp: Comparison) -> ContentSummary:
    """Bilan du contenu de toute la comparaison, mis en cache."""
    if cmp._total_summary_cache is None:
        cmp._total_summary_cache = _sum_summaries(content_summaries(cmp))
    return cmp._total_summary_cache


def file_differences(cmp: Comparison) -> int:
    """Nombre de fichiers dont le contenu manque, diffère ou n'a pas pu être vérifié.

    Un fichier identique renommé ne compte pas. Le contenu est recherché d'abord
    sous les autres noms ; seuls les contenus sans équivalent sont comptés, et un
    même nom modifié n'est pas compté deux fois.
    """
    return content_summary(cmp).different_files


def row_state(cmp: Comparison, row: Row) -> str:
    """État complet d'un dossier : effectifs, répartition par type et contenu."""
    cached = cmp._state_cache.get(row.folder)
    if cached is not None:
        return cached
    if row.state != STATE_EQUAL:
        state = row.state
    elif any(kind.state != STATE_EQUAL
             for kind in kind_rows(cmp, row.folder, folder_row=row)):
        state = STATE_DIFF
    else:
        state = STATE_EQUAL
    cmp._state_cache[row.folder] = state
    return state


def row_has_differences(cmp: Comparison, row: Row) -> bool:
    """Vrai si le dossier diffère, même lorsque ses effectifs se compensent par type."""
    return row_state(cmp, row) != STATE_EQUAL


@dataclass(frozen=True)
class TreeRow:
    """Une ligne d'arborescence : dossier, préfixe de connecteurs déjà calculé, effectifs."""
    folder: str
    name: str
    prefix: str          # « │  ├─ », « └─ »… ; vide pour une racine
    depth: int
    row: Row


def _parent_of(folder: str) -> str | None:
    if folder == ".":
        return None
    parent = Path(folder).parent.as_posix()
    return parent if parent not in ("", ".") else "."


def tree_rows(cmp: Comparison, only_differences: bool = False) -> list[TreeRow]:
    """Lignes de l'arborescence, dans l'ordre d'affichage (profondeur d'abord, comme « tree »).

    Chaque ligne porte son préfixe de connecteurs (« │  », « ├─ », « └─ »), calculé à partir des frères et
    sœurs : la sortie reste lisible même sur une grande arborescence, sans disposition en largeur. Les
    dossiers sont triés par nom ; un dossier dont le parent n'est pas listé (filtre « différences ») devient
    une racine. Avec `only_differences`, seuls les dossiers différents et leurs ancêtres sont gardés.
    """
    by_folder = {r.folder: r for r in cmp.rows}
    if not by_folder:
        return []
    if only_differences:
        keep: set[str] = set()
        for r in cmp.rows:
            if row_has_differences(cmp, r):
                node: str | None = r.folder
                while node is not None and node not in keep:
                    keep.add(node)
                    node = cmp.folder_parent(node)
        if not keep:
            return []
        by_folder = {k: v for k, v in by_folder.items() if k in keep}
    children: dict[str, list[str]] = {k: [] for k in by_folder}
    roots: list[str] = []
    for key in sorted(by_folder, key=lambda k: (0 if k == "." else 1, len(Path(k).parts), k.lower())):
        parent = cmp.folder_parent(key)
        if parent is not None and parent in children:
            children[parent].append(key)
        else:
            roots.append(key)          # « . », ou dossier dont le parent n'est pas listé
    for kids in children.values():
        kids.sort(key=lambda k: (Path(k).name.lower(), k.lower()))
    rows: list[TreeRow] = []
    # Parcours itératif : une arborescence très profonde ne doit pas dépasser la
    # limite de récursion de Python et faire échouer l'affichage.
    stack: list[tuple[str, int, str, bool | None]] = [
        (root, 0, "", None) for root in reversed(roots)]
    while stack:
        key, depth, bars, is_last = stack.pop()
        prefix = "" if is_last is None else bars + ("└─ " if is_last else "├─ ")
        name = "." if key == "." else Path(key).name
        rows.append(TreeRow(key, name, prefix, depth, by_folder[key]))
        kids = children[key]
        child_bars = "" if is_last is None else bars + ("   " if is_last else "│  ")
        for i in range(len(kids) - 1, -1, -1):
            kid = kids[i]
            stack.append((kid, depth + 1, child_bars, i == len(kids) - 1))
    return rows


_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


def _one_line_display(text: str) -> str:
    """Neutralise les caractères de contrôle : un nom ne forge jamais de ligne."""
    return _CONTROL_CHARS_RE.sub(" ", text)


def tree_label(folder: str) -> str:
    if folder == ".":
        return "."
    p = Path(folder)
    return "  " * (len(p.parts) - 1) + "└── " + _one_line_display(p.name)


def fr_count(n: int, singular: str, plural: str) -> str:
    """Petit accord français pour les rapports et les résumés."""
    return f"{n} {singular if n == 1 else plural}"


def _links_total(cmp: Comparison) -> int:
    """Nombre total de liens symboliques rencontrés des deux côtés."""
    return cmp.links_total


def _report_state(cmp: Comparison, state: str, row: Row | None = None,
                  visual: int = 0) -> str:
    """État lisible, sans laisser croire que vidéos, liens ou images ont été vérifiés."""
    if state == STATE_INACCESSIBLE:
        return STATE_INACCESSIBLE
    suffixes: list[str] = []
    if cmp.compare_content and cmp.has_videos and state == STATE_EQUAL:
        suffixes.append("vidéos non comparées")
    if row is not None and row.has_links:
        suffixes.append("liens symboliques non vérifiés")
    if visual and state == STATE_EQUAL:
        suffixes.append("appariement visuel")
    return f"{state} ({', '.join(suffixes)})" if suffixes else state


def _report_one_line(text: str) -> str:
    """Un libellé de dossier ne doit jamais forger de ligne dans le rapport texte."""
    return _one_line_display(text)


def _export_safe(text: str) -> str:
    """Remplace les caractères non encodables en UTF-8 (noms de fichiers non UTF-8).

    Sous Linux, un dossier nommé avec des octets invalides arrive en chaîne avec des
    substituts (surrogates) : l'écrire en UTF-8 lèverait une UnicodeEncodeError.
    """
    if not any(0xD800 <= ord(char) <= 0xDFFF for char in text):
        return text
    return "".join("\ufffd" if 0xD800 <= ord(char) <= 0xDFFF else char for char in text)


def report_csv(cmp: Comparison, only_differences: bool = False) -> str:
    """Rapport CSV (séparateur « ; », BOM pour Excel) : une ligne par dossier."""
    import csv
    import io

    summaries = content_summaries(cmp) if cmp.compare_content else {}
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";", lineterminator="\n")
    header = ["Dossier", "Mère", "Fille", "État"]
    if cmp.compare_content:
        header.append("Non vérifiés")
    writer.writerow(header)
    links_total = _links_total(cmp)
    for r in cmp.rows:
        state = row_state(cmp, r)
        if only_differences and state == STATE_EQUAL:
            continue
        folder_summary = summaries.get(r.folder, ContentSummary())
        line = [csv_safe(_one_line_display(r.folder)), "" if r.count_a is None else r.count_a,
                "" if r.count_b is None else r.count_b,
                _report_state(cmp, state, r, folder_summary.visual_pairs)]
        if cmp.compare_content:
            line.append(folder_summary.unverified_files)
        writer.writerow(line)
    if links_total:
        writer.writerow([f"# Liens symboliques non vérifiés (non comptés) : {links_total}."])
    if cmp.compare_content and (summary_visual := content_summary(cmp).visual_pairs):
        writer.writerow([f"# Appariement visuel (dHash, résolution vérifiée) : "
                         f"{fr_count(summary_visual, 'paire', 'paires')}."])
    if cmp.compare_content and cmp.has_videos:
        writer.writerow(["# Vidéos non comparées — vérification manuelle (double-clic dans Scope)."])
    return "\ufeff" + _export_safe(buffer.getvalue())


def report_html(cmp: Comparison, only_differences: bool = False) -> str:
    """Rapport HTML autonome, sans ressource externe, pour archiver une comparaison."""
    import html

    classes = {STATE_EQUAL: "equal", STATE_DIFF: "diff", STATE_ONLY_A: "only_a", STATE_ONLY_B: "only_b",
               STATE_INACCESSIBLE: "only_a"}
    inaccessible = cmp.inaccessible_folders
    partial_a = " (hors dossiers inaccessibles)" if cmp.a.inaccessible else ""
    partial_b = " (hors dossiers inaccessibles)" if cmp.b.inaccessible else ""
    summaries = content_summaries(cmp) if cmp.compare_content else {}
    summary = _sum_summaries(summaries)
    rows = []
    columns = 5 if cmp.compare_content else 4
    for r in cmp.rows:
        state = row_state(cmp, r)
        if only_differences and state == STATE_EQUAL:
            continue
        folder_summary = summaries.get(r.folder, ContentSummary())
        unverified = folder_summary.unverified_files if cmp.compare_content else None
        rows.append(
            "<tr class=\"{css}\"><td class=\"folder\">{folder}</td><td>{a}</td><td>{b}</td><td>{state}</td>{extra}</tr>".format(
                css=classes.get(state, "diff"),
                state=html.escape(_report_state(cmp, state, r, folder_summary.visual_pairs)),
                folder=html.escape(tree_label(r.folder)),
                a="—" if r.count_a is None else r.count_a,
                b="—" if r.count_b is None else r.count_b,
                extra=f"<td>{unverified}</td>" if unverified is not None else ""))
    empty = ("Aucune différence vérifiée (vidéos non comparées)."
             if cmp.compare_content and cmp.has_videos else "Aucune différence.")
    body = "\n".join(rows) or f'<tr><td colspan="{columns}">{empty}</td></tr>'
    head_extra = "<th>Non vérifiés</th>" if cmp.compare_content else ""
    audit = ""
    if inaccessible:
        audit += (f"<p><strong>Dossiers inaccessibles :</strong> "
                  f"{fr_count(len(inaccessible), 'dossier inaccessible', 'dossiers inaccessibles')} "
                  "— leur contenu n'est ni vérifié ni compté dans les effectifs et l'écart.</p>\n")
    if summary.unverified_files:
        audit += (f"<p><strong>Contenu non vérifié :</strong> "
                  f"{fr_count(summary.unverified_files, 'fichier illisible', 'fichiers illisibles')}.</p>\n")
    links_total = _links_total(cmp)
    if links_total:
        audit += (f"<p><strong>Liens symboliques non vérifiés (non comptés) :</strong> "
                  f"{fr_count(links_total, 'lien', 'liens')}.</p>\n")
    if summary.visual_pairs:
        audit += (f"<p><strong>Appariement visuel :</strong> "
                  f"{fr_count(summary.visual_pairs, 'paire', 'paires')} "
                  "(dHash proche, résolution vérifiée).</p>\n")
    if cmp.compare_content and cmp.has_videos:
        audit += "<p><strong>Vidéos non comparées</strong> — vérification manuelle (double-clic dans Scope).</p>"
    return _export_safe(f"""<!doctype html>
<html lang="fr"><head><meta charset="utf-8">
<title>Comparaison de dossiers — Azimut Scope</title>
<style>
body{{font-family:system-ui,sans-serif;margin:2rem;color:#17202a}}
table{{border-collapse:collapse;width:100%}}
th,td{{border:1px solid #ccd;padding:.4rem .6rem;text-align:left}}
td.folder{{white-space:pre}}
th{{background:#eef2f7}}
tr.equal{{color:#566573}} tr.diff{{background:#fff7e6}} tr.only_a,tr.only_b{{background:#fdecea}}
</style></head><body>
<h1>Comparaison de dossiers</h1>
<p>Mère : {fr_count(cmp.a.folders, 'sous-dossier', 'sous-dossiers')}, {fr_count(cmp.a.files, 'fichier', 'fichiers')}{partial_a} — Fille : {fr_count(cmp.b.folders, 'sous-dossier', 'sous-dossiers')}, {fr_count(cmp.b.files, 'fichier', 'fichiers')}{partial_b}.</p>
{audit}
<table><thead><tr><th>Dossier</th><th>Mère</th><th>Fille</th><th>État</th>{head_extra}</tr></thead>
<tbody>{body}</tbody></table></body></html>
""")


def report_text(cmp: Comparison, only_differences: bool = False) -> str:
    """Rapport texte (copie / export)."""
    sep = "═" * 96
    summaries = content_summaries(cmp) if cmp.compare_content else {}
    summary = _sum_summaries(summaries)
    inaccessible = cmp.inaccessible_folders
    partial_a = "  (hors dossiers inaccessibles)" if cmp.a.inaccessible else ""
    partial_b = "  (hors dossiers inaccessibles)" if cmp.b.inaccessible else ""
    lines = [sep, "  RÉSUMÉ GLOBAL", sep,
             f"  MÈRE   →  {fr_count(cmp.a.folders, 'sous-dossier', 'sous-dossiers')}  |  "
             f"{fr_count(cmp.a.files, 'fichier valide', 'fichiers valides')}{partial_a}",
             f"  FILLE  →  {fr_count(cmp.b.folders, 'sous-dossier', 'sous-dossiers')}  |  "
             f"{fr_count(cmp.b.files, 'fichier valide', 'fichiers valides')}{partial_b}"]
    if inaccessible:
        lines.append("  ÉCART  →  non calculable tant que des dossiers sont inaccessibles")
        lines.append(f"  INACCESSIBLE  →  "
                     f"{fr_count(len(inaccessible), 'dossier inaccessible', 'dossiers inaccessibles')}")
    else:
        lines.append(
            f"  ÉCART  →  {cmp.folder_delta:+d} sous-dossiers  |  {cmp.file_delta:+d} fichiers")
    if summary.unverified_files:
        unreadable = fr_count(summary.unverified_files, "fichier illisible", "fichiers illisibles")
        lines.append(f"  NON VÉRIFIÉ  →  {unreadable}")
    links_total = _links_total(cmp)
    if links_total:
        lines.append(f"  LIENS SYMBOLIQUES  →  {fr_count(links_total, 'lien non vérifié', 'liens non vérifiés')}"
                     " (hors effectifs)")
    if summary.visual_pairs:
        lines.append(f"  APPARIEMENT VISUEL  →  {fr_count(summary.visual_pairs, 'paire', 'paires')}"
                     " (dHash proche, résolution vérifiée)")
    if cmp.compare_content and cmp.has_videos:
        lines.append("  VIDÉOS  →  non comparées, vérification manuelle (double-clic dans Scope)")
    lines += ["", sep, ""]
    lines.append(f"{'  STRUCTURE MÈRE'.ljust(60)} │  STRUCTURE FILLE")
    lines.append("─" * 120)
    shown = 0
    for r in cmp.rows:
        state = row_state(cmp, r)
        if only_differences and state == STATE_EQUAL:
            continue
        label = _report_one_line(tree_label(r.folder))
        if r.count_a is not None:
            left = f"{label} ({r.count_a} fich.)"
        elif r.inaccessible_a:
            left = f"⚠  INACCESSIBLE  {label}"
        else:
            left = f"⚠  ABSENT  {label}"
        if r.count_b is not None:
            right = f"{label} ({r.count_b} fich.)"
        elif r.inaccessible_b:
            right = f"⚠  INACCESSIBLE  {label}"
        else:
            right = f"⚠  ABSENT  {label}"
        notes: list[str] = []
        folder_summary = summaries.get(r.folder, ContentSummary())
        if state == STATE_INACCESSIBLE:
            notes.append("  ⚠ dossier inaccessible")
        elif cmp.compare_content:
            if folder_summary.unverified_files and not folder_summary.verified_differences:
                notes.append("  ⚠ contenu non vérifié")
            elif state == STATE_DIFF and r.count_a == r.count_b and not r.has_links:
                notes.append("  ⚠ répartition par type différente"
                             if not folder_summary.different_files
                             else "  ⚠ contenus différents")
                if folder_summary.unverified_files:
                    notes.append(" · " + fr_count(folder_summary.unverified_files,
                                                  "non vérifié", "non vérifiés"))
        elif state == STATE_DIFF and r.count_a == r.count_b and not r.has_links:
            notes.append("  ⚠ fichiers différents")
        if r.has_links:
            notes.append("  ⚠ liens symboliques non vérifiés")
        if (state == STATE_EQUAL and folder_summary.visual_pairs):
            notes.append("  appariement visuel")
        lines.append(f"  {left.ljust(58)} │  {right}{''.join(notes)}")
        shown += 1
    if only_differences and not shown:
        contents = ("contenus vérifiés (vidéos non comparées)."
                    if cmp.compare_content and cmp.has_videos
                    else ("contenus." if cmp.compare_content else "effectifs."))
        lines.append("  ✔ Aucune différence : les deux arborescences contiennent les mêmes dossiers et "
                     + contents)
    return _export_safe("\n".join(lines) + "\n")
