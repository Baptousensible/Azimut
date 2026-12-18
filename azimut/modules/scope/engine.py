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

import errno
import hashlib
import os
import platform
import re
import stat
import unicodedata
import urllib.parse
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from azimut.core import native
from azimut.core.csvutil import csv_safe
from azimut.core.fsutil import file_suffix
from azimut.core.imagehash import dhash_file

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
# Un dossier absent d'un côté est signalé comme une différence : rouge, au même titre qu'un écart.
STATE_TAGS = {STATE_EQUAL: "ok", STATE_DIFF: "err", STATE_ONLY_A: "err", STATE_ONLY_B: "err"}


def clean_path(raw: str) -> str:
    """Nettoie un chemin glissé-déposé : accolades, guillemets, file:// (avec %XX).

    Le décodage des pourcentages n'est appliqué **qu'aux URL** ``file://`` : un dossier nommé « 100%20Mix »
    doit rester « 100%20Mix », sinon l'analyse porte sur un autre chemin (AZ-013).
    """
    p = raw.strip()
    if p.startswith("{") and p.endswith("}"):
        p = p[1:-1].strip()
    p = p.strip('"').strip("'")
    if p.lower().startswith("file://"):
        p = urllib.parse.unquote(p[7:])
        if platform.system() == "Windows" and len(p) > 2 and p[0] == "/" and p[2] == ":":
            p = p[1:]
    return p.strip()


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
    return tuple((1, int(part)) if part.isdigit() else (0, part)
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

    def __post_init__(self) -> None:
        if self.counts is None:
            self.counts = {}
        if self.kinds is None:
            self.kinds = {}
        if self.file_names is None:
            self.file_names = {}


def scan_structure(root: Path | str, cancel: Callable[[], bool] | None = None,
                   file_kind: str = FILE_KIND_DEFAULT, *,
                   file_kinds: Iterable[str] | None = None) -> Structure:
    """Parcourt une arborescence et compte, par dossier, les fichiers des filtres demandés."""
    kinds = normalize_file_kinds(file_kinds if file_kinds is not None else file_kind)
    base = Path(clean_path(str(root)))
    if not base.exists():
        raise ValueError(f"Dossier introuvable : {base}")
    if not base.is_dir():
        raise ValueError(f"Ce n'est pas un dossier : {base}")
    result = Structure(root=base)
    for current, dirs, files in os.walk(base, followlinks=False, onerror=lambda _e: None):
        if cancel is not None and cancel():
            break
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        try:
            rel = Path(current).relative_to(base).as_posix()
        except ValueError:
            continue
        names_by_kind: dict[str, list[str]] = {}
        for name in files:
            if _matches_kinds(name, kinds):
                category = file_category(name)
                names_by_kind.setdefault(category, []).append(name)
        by_kind = {category: len(names) for category, names in names_by_kind.items()}
        valid = sum(by_kind.values())
        result.counts[rel] = valid
        result.kinds[rel] = by_kind
        result.file_names[rel] = {
            category: tuple(sorted(names, key=_natural_key))
            for category, names in names_by_kind.items()
        }
        result.files += valid
        if rel != ".":
            result.folders += 1
    return result


CONTENT_BLOCK = 1024 * 1024

# Un dHash de 64 bits supporte quelques bits de bruit de compression. La valeur
# 3 est celle que Dedup utilise par défaut pour « images similaires » : assez
# large pour un réencodage AVIF/WebP, assez étroit pour ne pas confondre deux
# photos différentes. Un recadrage ou une rotation changent davantage la
# signature et ne sont volontairement pas reconnus.
VISUAL_HASH_TOLERANCE = 3
VISUAL_ASPECT_TOLERANCE = 0.01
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


def image_signature(path: Path | str) -> ImageSignature:
    """Calcule l'empreinte visuelle d'une image, ou lève OSError si elle est illisible."""
    try:
        dhash, width, height = dhash_file(path)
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
    return (a.dhash ^ b.dhash).bit_count() <= VISUAL_HASH_TOLERANCE


def full_digest(path: Path | str, cancel: Callable[[], bool] | None = None) -> str | None:
    """Empreinte BLAKE2b-256 du contenu d'un fichier, en lecture seule.

    Même algorithme que Dedup (BLAKE2b, 32 octets). ``None`` si l'annulation est
    demandée pendant la lecture ; les erreurs d'accès sont laissées à l'appelant.
    Un objet qui n'est pas un fichier régulier (tube nommé, périphérique) est refusé au lieu
    d'être ouvert : ``open()`` sur un tube nommé bloque tant qu'aucun écrivain n'écrit, ce qui
    figerait l'audit sans annulation possible.
    """
    try:
        initial = os.lstat(path)
    except OSError:
        initial = None                   # laisse l'ouverture produire l'erreur système exacte
    if initial is not None:
        if stat.S_ISLNK(initial.st_mode):
            raise OSError(f"lien symbolique refusé : {path}")
        if not stat.S_ISREG(initial.st_mode):
            raise OSError(f"n'est pas un fichier régulier : {path}")
    elif os.path.islink(path):
        raise OSError(f"lien symbolique refusé : {path}")
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
                     | getattr(os, "O_BINARY", 0) | nofollow)
    except OSError as exc:
        if exc.errno == errno.ELOOP:                # lien apparu entre le contrôle et l'ouverture
            raise OSError(f"lien symbolique refusé : {path}") from exc
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"n'est pas un fichier régulier : {path}")
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "rb") as f:
        accelerator = native.load()
        if accelerator is not None:
            return accelerator.blake2b_file(f, cancel)
        h = hashlib.blake2b(digest_size=32)
        while True:
            if cancel is not None and cancel():
                return None
            block = f.read(CONTENT_BLOCK)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


_DEFAULT_FULL_DIGEST = full_digest         # un wrapper remplacé impose le repli fichier par fichier


def file_path(structure: Structure, folder: str, name: str) -> Path:
    """Chemin absolu d'un fichier relevé dans une structure."""
    return structure.root / name if folder == "." else structure.root / folder / name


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


@dataclass(frozen=True)
class Row:
    """Effectifs d'un dossier de chaque côté (le contenu est vérifié à part)."""
    folder: str
    count_a: int | None
    count_b: int | None

    @property
    def state(self) -> str:
        if self.count_a is None:
            return STATE_ONLY_B
        if self.count_b is None:
            return STATE_ONLY_A
        if self.count_a != self.count_b:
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
        if not self.present_a:
            return STATE_ONLY_B
        if not self.present_b:
            return STATE_ONLY_A
        if self.content and (self.unverified or not self.same_content):
            return STATE_DIFF
        return STATE_EQUAL

    @property
    def renamed(self) -> bool:
        """Deux fichiers présents, même contenu vérifié, mais des noms différents."""
        return bool(self.content and not self.unverified and self.present_a and self.present_b
                    and self.name_a != self.name_b)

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

    @property
    def folder_delta(self) -> int:
        return self.b.folders - self.a.folders

    @property
    def file_delta(self) -> int:
        return self.b.files - self.a.files

    @property
    def has_videos(self) -> bool:
        """Vrai si au moins une vidéo figure dans l'une des deux structures."""
        return any(counts.get(FILE_KIND_VIDEOS, 0)
                   for structure in (self.a, self.b)
                   for counts in (structure.kinds or {}).values())

    @property
    def identical(self) -> bool:
        return (self.folder_delta == 0 and self.file_delta == 0
                and all(not row_has_differences(self, row) for row in self.rows))

    def differences(self) -> list[Row]:
        return [row for row in self.rows if row_has_differences(self, row)]


def compare(a: Structure, b: Structure, *, compare_content: bool = False) -> Comparison:
    """Compare deux structures ; l'audit du contenu exige des empreintes déjà calculées."""
    if compare_content and (a.digests is None or b.digests is None):
        raise ValueError("Empreintes absentes : relancez l'analyse avec « Vérifier le contenu ».")
    keys = sorted(set(a.counts) | set(b.counts))
    rows = [Row(k, a.counts.get(k), b.counts.get(k)) for k in keys]
    return Comparison(a, b, rows, compare_content)


def _maximum_visual_pairs(adj: dict[str, list[str]]) -> dict[str, str]:
    """Appariement biparti maximal (chemins augmentants, sans récursion).

    Un simple glouton par image A peut laisser une image A2 sans partenaire
    alors qu'une permutation A1–B2 / A2–B1 existe. Les listes de candidats sont
    triées par distance avant la recherche, qui reste linéaire en pratique.
    """
    pair_a: dict[str, str] = {}
    pair_b: dict[str, str] = {}
    while True:
        progress = False
        for start in sorted(adj, key=_natural_key):
            if start in pair_a:
                continue
            parent_b: dict[str, str] = {}
            queue: deque[str] = deque([start])
            queued_a = {start}
            target: str | None = None
            while queue and target is None:
                name_a = queue.popleft()
                for name_b in adj[name_a]:
                    if name_b in parent_b:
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
                continue
            name_b: str | None = target
            while name_b is not None:
                name_a = parent_b[name_b]
                previous = pair_a.get(name_a)
                pair_a[name_a] = name_b
                pair_b[name_b] = name_a
                name_b = previous
            progress = True
        if not progress:
            return pair_a


def _visual_pairs_python(sigs_a: dict[str, ImageSignature],
                         sigs_b: dict[str, ImageSignature]) -> dict[str, str]:
    """Repli Python de l'appariement visuel : mêmes candidats, tri et affectation globale."""
    by_byte: dict[tuple[int, int], list[str]] = {}
    for name, sig in sigs_b.items():
        for chunk in range(8):
            by_byte.setdefault((chunk, (sig.dhash >> (8 * chunk)) & 0xFF), []).append(name)
    adjacency: dict[str, list[str]] = {}
    for name_a, sig_a in sigs_a.items():
        candidates: set[str] = set()
        for chunk in range(8):
            candidates.update(by_byte.get((chunk, (sig_a.dhash >> (8 * chunk)) & 0xFF), ()))
        edges = [
            ((sig_a.dhash ^ sigs_b[name_b].dhash).bit_count(),
             abs(sig_a.aspect - sigs_b[name_b].aspect), _natural_key(name_b), name_b)
            for name_b in candidates if visual_similar(sig_a, sigs_b[name_b])
        ]
        if edges:
            edges.sort()
            adjacency[name_a] = [edge[-1] for edge in edges]
    return _maximum_visual_pairs(adjacency)


def _visual_pairs(sigs_a: dict[str, ImageSignature],
                  sigs_b: dict[str, ImageSignature]) -> dict[str, str]:
    """Appariement visuel global : extension Rust si disponible, sinon repli Python."""
    accelerator = native.load()
    if accelerator is None:
        return _visual_pairs_python(sigs_a, sigs_b)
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
        return _visual_pairs_python(sigs_a, sigs_b)
    order_a = sorted(range(len(names_a)), key=lambda idx: _natural_key(names_a[idx]))
    order_b = sorted(range(len(names_b)), key=lambda idx: (_natural_key(names_b[idx]), names_b[idx]))
    try:
        pairs = accelerator.pair_visual_images(
            [sig.dhash for sig in values_a], [sig.width for sig in values_a],
            [sig.height for sig in values_a],
            [sig.dhash for sig in values_b], [sig.width for sig in values_b],
            [sig.height for sig in values_b], order_a, order_b,
            VISUAL_HASH_TOLERANCE, VISUAL_ASPECT_TOLERANCE)
    except (TypeError, OverflowError):
        return _visual_pairs_python(sigs_a, sigs_b)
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
    matching = _visual_pairs(sigs_a, sigs_b)
    for name_a, name_b in sorted(matching.items(), key=lambda pair: _natural_key(pair[0])):
        display = name_a if name_a == name_b else f"{name_a} → {name_b}"
        rows.append(FileRow(folder, kind, display, True, True, name_a, name_b,
                            content=True, visual=True))
        used_a.add(name_a)
        used_b.add(name_b)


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
    rows: list[FileRow] = []
    common = set(names_a) & set(names_b)
    used_a: set[str] = set()
    used_b: set[str] = set()

    # 1. Même contenu : le nom n'est qu'une préférence d'affichage.
    for name in sorted(common, key=_natural_key):
        if digest_a[name] != digest_b[name]:
            continue
        rows.append(FileRow(folder, kind, name, True, True, name, name, content=True,
                            unverified=_unverified(digest_a[name], digest_b[name])))
        used_a.add(name)
        used_b.add(name)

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
            rows.append(FileRow(folder, kind, f"{name_a} → {name_b}", True, True,
                                name_a, name_b, content=True,
                                unverified=_unverified(digest)))
            used_a.add(name_a)
            used_b.add(name_b)

    # 3. Images réencodées : mêmes pixels, octets différents (JPEG → AVIF…).
    _pair_visual_images(cmp, folder, kind, names_a, names_b, used_a, used_b, rows)

    # 4. Même nom restant, contenu différent : une modification sur place.
    left_a = [name for name in names_a if name not in used_a]
    left_b = [name for name in names_b if name not in used_b]
    for name in sorted(set(left_a) & set(left_b), key=_natural_key):
        rows.append(FileRow(folder, kind, name, True, True, name, name, content=True,
                            same_content=False,
                            unverified=_unverified(digest_a[name], digest_b[name])))
        used_a.add(name)
        used_b.add(name)

    # 5. Contenus sans équivalent de l'autre côté.
    for name in names_a:
        if name not in used_a:
            rows.append(FileRow(folder, kind, name, True, False, name, None, content=True,
                                unverified=_unverified(digest_a[name])))
    for name in names_b:
        if name not in used_b:
            rows.append(FileRow(folder, kind, name, False, True, None, name, content=True,
                                unverified=_unverified(digest_b[name])))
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
        if content and folder_row.count_a is not None and folder_row.count_b is not None:
            content_equal = all(row.state == STATE_EQUAL
                                for row in _content_pairs(cmp, folder, kind))
        row = KindRow(folder, kind, count_a, count_b,
                      folder_row.count_a is not None, folder_row.count_b is not None,
                      content, content_equal)
        if only_differences and row.state == STATE_EQUAL:
            continue
        rows.append(row)
    return rows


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
        names_a = set(cmp.a.file_names.get(folder, {}).get(kind, ()))
        names_b = set(cmp.b.file_names.get(folder, {}).get(kind, ()))
        result = [
            FileRow(folder, kind, name, name in names_a, name in names_b,
                    name if name in names_a else None,
                    name if name in names_b else None)
            for name in sorted(names_a | names_b, key=_natural_key)
        ]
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

    @property
    def verified_differences(self) -> int:
        return self.different_files - self.unverified_files


def content_summaries(cmp: Comparison) -> dict[str, ContentSummary]:
    """Bilan du contenu de chaque dossier, calculé une fois pour tous ses fichiers."""
    if cmp._summary_cache is not None:
        return cmp._summary_cache
    counts = {row.folder: [0, 0] for row in cmp.rows}
    if cmp.compare_content:
        for row in cmp.rows:
            different, unverified = counts[row.folder]
            for kind in kind_rows(cmp, row.folder, folder_row=row):
                if not kind.content:
                    continue                        # vidéos : contenu non vérifié
                for file in file_rows(cmp, row.folder, kind.kind):
                    if file.state == STATE_EQUAL:
                        continue
                    different += 1
                    if file.unverified:
                        unverified += 1
            counts[row.folder] = [different, unverified]
    cmp._summary_cache = {folder: ContentSummary(different, unverified)
                          for folder, (different, unverified) in counts.items()}
    return cmp._summary_cache


def content_summary(cmp: Comparison) -> ContentSummary:
    """Bilan du contenu de toute la comparaison."""
    summaries = content_summaries(cmp)
    return ContentSummary(
        different_files=sum(summary.different_files for summary in summaries.values()),
        unverified_files=sum(summary.unverified_files for summary in summaries.values()),
    )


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
                    node = _parent_of(node)
        if not keep:
            return []
        by_folder = {k: v for k, v in by_folder.items() if k in keep}
    children: dict[str, list[str]] = {k: [] for k in by_folder}
    roots: list[str] = []
    for key in sorted(by_folder, key=lambda k: (0 if k == "." else 1, len(Path(k).parts), k.lower())):
        parent = _parent_of(key)
        if parent is not None and parent in children:
            children[parent].append(key)
        else:
            roots.append(key)          # « . », ou dossier dont le parent n'est pas listé
    for kids in children.values():
        kids.sort(key=lambda k: (Path(k).name.lower(), k.lower()))
    rows: list[TreeRow] = []

    def walk(key: str, depth: int, bars: str, is_last: bool | None) -> None:
        prefix = "" if is_last is None else bars + ("└─ " if is_last else "├─ ")
        name = "." if key == "." else Path(key).name
        rows.append(TreeRow(key, name, prefix, depth, by_folder[key]))
        kids = children[key]
        child_bars = "" if is_last is None else bars + ("   " if is_last else "│  ")
        for i, kid in enumerate(kids):
            walk(kid, depth + 1, child_bars, i == len(kids) - 1)

    for root in roots:
        walk(root, 0, "", None)
    return rows


def tree_label(folder: str) -> str:
    if folder == ".":
        return "."
    p = Path(folder)
    return "  " * (len(p.parts) - 1) + "└── " + p.name


def fr_count(n: int, singular: str, plural: str) -> str:
    """Petit accord français pour les rapports et les résumés."""
    return f"{n} {singular if n == 1 else plural}"


def _report_state(cmp: Comparison, state: str) -> str:
    """État lisible, sans laisser croire que le contenu vidéo a été vérifié."""
    if cmp.compare_content and cmp.has_videos and state == STATE_EQUAL:
        return f"{state} (vidéos non comparées)"
    return state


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
    for r in cmp.rows:
        state = row_state(cmp, r)
        if only_differences and state == STATE_EQUAL:
            continue
        line = [csv_safe(r.folder), "" if r.count_a is None else r.count_a,
                "" if r.count_b is None else r.count_b, _report_state(cmp, state)]
        if cmp.compare_content:
            line.append(summaries.get(r.folder, ContentSummary()).unverified_files)
        writer.writerow(line)
    if cmp.compare_content and cmp.has_videos:
        writer.writerow(["# Vidéos non comparées — vérification manuelle (double-clic dans Scope)."])
    return "\ufeff" + buffer.getvalue()


def report_html(cmp: Comparison, only_differences: bool = False) -> str:
    """Rapport HTML autonome, sans ressource externe, pour archiver une comparaison."""
    import html

    classes = {STATE_EQUAL: "equal", STATE_DIFF: "diff", STATE_ONLY_A: "only_a", STATE_ONLY_B: "only_b"}
    summaries = content_summaries(cmp) if cmp.compare_content else {}
    summary = ContentSummary(
        sum(item.different_files for item in summaries.values()),
        sum(item.unverified_files for item in summaries.values()))
    rows = []
    columns = 5 if cmp.compare_content else 4
    for r in cmp.rows:
        state = row_state(cmp, r)
        if only_differences and state == STATE_EQUAL:
            continue
        unverified = (summaries.get(r.folder, ContentSummary()).unverified_files
                      if cmp.compare_content else None)
        rows.append(
            "<tr class=\"{css}\"><td>{folder}</td><td>{a}</td><td>{b}</td><td>{state}</td>{extra}</tr>".format(
                css=classes.get(state, "diff"), state=html.escape(_report_state(cmp, state)),
                folder=html.escape(tree_label(r.folder)),
                a="—" if r.count_a is None else r.count_a,
                b="—" if r.count_b is None else r.count_b,
                extra=f"<td>{unverified}</td>" if unverified is not None else ""))
    empty = ("Aucune différence vérifiée (vidéos non comparées)."
             if cmp.compare_content and cmp.has_videos else "Aucune différence.")
    body = "\n".join(rows) or f'<tr><td colspan="{columns}">{empty}</td></tr>'
    head_extra = "<th>Non vérifiés</th>" if cmp.compare_content else ""
    audit = (f"<p><strong>Contenu non vérifié :</strong> "
             f"{fr_count(summary.unverified_files, 'fichier illisible', 'fichiers illisibles')}.</p>"
             if summary.unverified_files else "")
    if summary.unverified_files and cmp.compare_content and cmp.has_videos:
        audit += "\n"
    if cmp.compare_content and cmp.has_videos:
        audit += "<p><strong>Vidéos non comparées</strong> — vérification manuelle (double-clic dans Scope).</p>"
    return f"""<!doctype html>
<html lang="fr"><head><meta charset="utf-8">
<title>Comparaison de dossiers — Azimut Scope</title>
<style>
body{{font-family:system-ui,sans-serif;margin:2rem;color:#17202a}}
table{{border-collapse:collapse;width:100%}}
th,td{{border:1px solid #ccd;padding:.4rem .6rem;text-align:left}}
th{{background:#eef2f7}}
tr.equal{{color:#566573}} tr.diff{{background:#fff7e6}} tr.only_a,tr.only_b{{background:#fdecea}}
</style></head><body>
<h1>Comparaison de dossiers</h1>
<p>Mère : {fr_count(cmp.a.folders, 'sous-dossier', 'sous-dossiers')}, {fr_count(cmp.a.files, 'fichier', 'fichiers')} — Fille : {fr_count(cmp.b.folders, 'sous-dossier', 'sous-dossiers')}, {fr_count(cmp.b.files, 'fichier', 'fichiers')}.</p>
{audit}
<table><thead><tr><th>Dossier</th><th>Mère</th><th>Fille</th><th>État</th>{head_extra}</tr></thead>
<tbody>{body}</tbody></table></body></html>
"""


def report_text(cmp: Comparison, only_differences: bool = False) -> str:
    """Rapport texte (copie / export)."""
    sep = "═" * 96
    summaries = content_summaries(cmp) if cmp.compare_content else {}
    summary = ContentSummary(
        sum(item.different_files for item in summaries.values()),
        sum(item.unverified_files for item in summaries.values()))
    lines = [sep, "  RÉSUMÉ GLOBAL", sep,
             f"  MÈRE   →  {fr_count(cmp.a.folders, 'sous-dossier', 'sous-dossiers')}  |  "
             f"{fr_count(cmp.a.files, 'fichier valide', 'fichiers valides')}",
             f"  FILLE  →  {fr_count(cmp.b.folders, 'sous-dossier', 'sous-dossiers')}  |  "
             f"{fr_count(cmp.b.files, 'fichier valide', 'fichiers valides')}",
             f"  ÉCART  →  {cmp.folder_delta:+d} sous-dossiers  |  {cmp.file_delta:+d} fichiers"]
    if summary.unverified_files:
        unreadable = fr_count(summary.unverified_files, "fichier illisible", "fichiers illisibles")
        lines.append(f"  NON VÉRIFIÉ  →  {unreadable}")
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
        label = tree_label(r.folder)
        left = f"{label} ({r.count_a} fich.)" if r.count_a is not None else f"⚠  ABSENT  {label}"
        right = f"{label} ({r.count_b} fich.)" if r.count_b is not None else f"⚠  ABSENT  {label}"
        note = ""
        if cmp.compare_content:
            folder_summary = summaries.get(r.folder, ContentSummary())
            if folder_summary.unverified_files and not folder_summary.verified_differences:
                note = "  ⚠ contenu non vérifié"
            elif state == STATE_DIFF and r.count_a == r.count_b:
                note = ("  ⚠ répartition par type différente"
                        if not folder_summary.different_files
                        else "  ⚠ contenus différents")
                if folder_summary.unverified_files:
                    note += " · " + fr_count(folder_summary.unverified_files, "non vérifié", "non vérifiés")
        elif state == STATE_DIFF and r.count_a == r.count_b:
            note = "  ⚠ fichiers différents"
        lines.append(f"  {left.ljust(58)} │  {right}{note}")
        shown += 1
    if only_differences and not shown:
        contents = ("contenus vérifiés (vidéos non comparées)."
                    if cmp.compare_content and cmp.has_videos
                    else ("contenus." if cmp.compare_content else "effectifs."))
        lines.append("  ✔ Aucune différence : les deux arborescences contiennent les mêmes dossiers et "
                     + contents)
    return "\n".join(lines) + "\n"
