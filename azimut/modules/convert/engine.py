"""Logique pure d'Azimut Convert (sans Qt) : travaux, commandes ffmpeg, progression."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import stat
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Collection, NamedTuple, Sequence

from azimut.core.ffmpeg_args import SAFE_INPUT_FLAGS, drop_neutral_input, neutral_input  # noqa: F401 - ré-exportés
from azimut.core.fsutil import (
    FolderLockError, NonRegularFileError, _is_junction, atomic_write_text, folder_lock, iter_files, open_regular,
    path_key as _fs_path_key, safe_relative,
)
from azimut.core.logs import get_logger
from azimut.modules.convert import imaging
from azimut.modules.convert.advanced import (
    AMF_PRESETS, audio_family, family, fingerprint_payload, hardware_kind, settings_are_default,
)
from azimut.modules.convert.probe import (
    MediaProbe, build_media_probe_command as probe_cmd, input_flags, input_spec,
)
from azimut.modules.convert.profiles import (
    ALL_EXTS, AUDIO_EXTS, COPY_PROFILE, IMAGE_EXTS, INTERLACED_PRONE_EXTS, OTHER_KIND, RAW_EXTS,
    VIDEO_EXTS, Profile,
)

_log = get_logger("convert.engine")

# ── États affichés dans le tableau ───────────────────────────────────────────
STATE_PENDING = "En attente"
STATE_RUNNING = "En cours"
STATE_DONE = "Terminé"
STATE_SKIPPED = "Déjà converti"
STATE_NO_ENCODER = "Encodeur manquant"
STATE_UNSUPPORTED = "Non pris en charge"
STATE_ERROR = "Erreur"
STATE_CANCELLED = "Annulé"
STATE_KEPT = "Source conservée"
STATE_COPIED = "Copié"
STATE_JSON_OMITTED = "JSON non copié"      # JSON Takeout déjà réinjecté : volontairement absent de la sortie
SOURCE_UNAVAILABLE_MESSAGE = "Source illisible : impossible de vérifier le manifeste de reprise."

STATE_TAGS = {
    STATE_PENDING: "neutre", STATE_RUNNING: "info", STATE_DONE: "ok", STATE_SKIPPED: "neutre",
    STATE_NO_ENCODER: "err", STATE_UNSUPPORTED: "warn", STATE_ERROR: "err",
    STATE_CANCELLED: "warn", STATE_KEPT: "warn", STATE_COPIED: "ok", STATE_JSON_OMITTED: "neutre",
}

MANIFEST_NAME = ".azimut_convert_state.json"   # état de reprise, à côté des sorties
MAX_MANIFEST_BYTES = 32 * 1024 * 1024          # un manifeste réel tient en quelques centaines de Ko
MANIFEST_MTIME_TOLERANCE = 2.0
# La géométrie et l'orientation du PNG préparé ne doivent pas écraser celles du fichier produit.
METADATA_EXCLUDED = (
    "Orientation", "ImageWidth", "ImageHeight", "ExifImageWidth", "ExifImageHeight",
    "ThumbnailImage", "PreviewImage", "ExifThumbnail",
    "FileName", "Directory", "FileSize", "FileType", "MIMEType",
)
# Sous-titres texte que Matroska sait contenir tels quels : mov_text doit être converti (CVT-02).
MATROSKA_TEXT_SUBS = frozenset({"subrip", "ass", "ssa", "webvtt"})
# Conteneurs audio qui acceptent plusieurs pistes : on les mappe toutes au lieu de perdre les suivantes.
MULTI_AUDIO_EXTS = frozenset({".mka", ".m4a", ".mp4"})
# Sorties d'image qui peuvent porter l'EXIF ; le PNG le garde déjà via FFmpeg, inutile d'y repasser.
EXIF_OUTPUT_EXTS = frozenset({".jpg", ".jpeg", ".avif", ".webp", ".jxl", ".jp2", ".tif", ".tiff"})


def profile_fingerprint(profile: Profile, *, deinterlace: bool = False) -> str:
    """Empreinte stable des réglages qui influencent le fichier produit.

    Le libellé, la description, les extensions d'entrée, le nombre de threads et
    `only_if_encoder` n'entrent pas dans le calcul : ils ne changent pas les octets produits.
    Aucun `frozenset` n'est sérialisé (son ordre dépend de ``PYTHONHASHSEED``) : l'empreinte est
    identique d'un processus à l'autre, donc « Déjà converti » reste fiable après redémarrage.
    `deinterlace` ajoute le désentrelacement à l'empreinte : voir `fingerprint_for`, qui décide pour quel
    fichier ce réglage compte vraiment.
    """
    payload = json.dumps(fingerprint_payload(profile, deinterlace=deinterlace), sort_keys=True,
                         ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def manifest_key(dest: Path, base: Path | None) -> str:
    """Clé du manifeste : chemin relatif au dossier de sortie si possible."""
    if base is None:
        return str(dest)
    try:
        return Path(dest).relative_to(base).as_posix()
    except ValueError:
        return str(dest)


def _read_regular_text_bounded(path: Path, max_bytes: int) -> str | None:
    """Lit un fichier régulier borné, sans jamais bloquer sur un FIFO ni suivre un lien.

    Renvoie None si le chemin n'est pas un fichier régulier, dépasse ``max_bytes`` ou est illisible.
    Le premier contrôle ``lstat`` évite d'ouvrir un FIFO ou un dossier ; l'ouverture avec
    ``O_NONBLOCK|O_NOFOLLOW`` et le ``fstat`` final ferment la course (remplacement par un lien ou
    un tube entre-temps). La lecture se fait par blocs : demander ``max_bytes + 1`` d'un coup
    ferait préallouer jusqu'à 32 Mio par le tampon de ``BufferedReader`` pour un petit manifeste.
    """
    try:
        handle = open_regular(path)
    except NonRegularFileError:
        _log.warning("Fichier ignoré (non régulier) : %s", path)
        return None
    except OSError:
        return None
    try:
        with handle:
            st = os.fstat(handle.fileno())
            if st.st_size > max_bytes:
                return None
            chunks: list[bytes] = []
            remaining = max_bytes + 1
            while remaining > 0:
                chunk = handle.read(min(64 * 1024, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            raw = b"".join(chunks)
            if len(raw) > max_bytes:
                return None
            return raw.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def load_manifest(base: Path) -> dict:
    """Contenu du manifeste de reprise d'un dossier de sortie (vide si absent/illisible).

    Le fichier vient du dossier de sortie, donc d'une entrée non fiable : refus des liens et des
    fichiers non réguliers (FIFO, dossier, périphérique), lecture plafonnée à ``MAX_MANIFEST_BYTES``
    et ``RecursionError`` traité comme une lecture impossible (même règle que les JSON Takeout).
    """
    path = Path(base) / MANIFEST_NAME
    text = _read_regular_text_bounded(path, MAX_MANIFEST_BYTES)
    if text is None:
        if os.path.lexists(path):
            _log.warning("Manifeste de reprise ignoré (non régulier, illisible ou trop volumineux) : %s", path)
        return {}
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


class ManifestTooLargeError(OSError):
    """Le manifeste dépasse ``MAX_MANIFEST_BYTES`` : l'écriture est refusée."""


def _encode_manifest_json(data: dict) -> str:
    """JSON compact et trié du manifeste, encodé par blocs pour borner le GIL.

    L'encodeur C de ``json`` (``separators=`` sans ``indent``) est beaucoup plus rapide que
    l'encodeur Python utilisé avec ``indent=2``. Le découpage en blocs de 1 000 entrées rend le
    GIL entre les encodages : sur un très gros manifeste, l'interface n'attend pas un seul appel
    de plusieurs centaines de millisecondes. Les clés doivent être des chaînes, comme dans un
    manifeste relu.
    """
    if not data:
        return "{}"
    encoder = json.JSONEncoder(sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    items = sorted(data.items())
    blocks = (encoder.encode(dict(items[i:i + 1000]))[1:-1]
              for i in range(0, len(items), 1000))
    return "{" + ",".join(blocks) + "}"


def save_manifest(base: Path, data: dict, *, locked: bool = False) -> None:
    """Écrit le manifeste atomiquement ; une erreur d'écriture ne doit pas invalider le lot.

    Sans ``locked``, le verrou du dossier est pris pendant l'écriture : une autre instance en
    conversion ne peut pas se retrouver avec un manifeste modifié sous elle. Si le dossier est
    occupé, l'écriture est ignorée (le lot en cours écrira son propre état).
    """
    # ensure_ascii=True : une clé issue d'un nom non UTF-8 (surrogate POSIX) reste sérialisable.
    text = _encode_manifest_json(data)
    if len(text) > MAX_MANIFEST_BYTES:
        raise ManifestTooLargeError("Manifeste de reprise trop volumineux : écriture refusée.")

    def write() -> None:
        atomic_write_text(Path(base) / MANIFEST_NAME, text)

    if locked:
        write()
        return
    try:
        with folder_lock(Path(base)):
            write()
    except FolderLockError as exc:
        _log.debug("Manifeste non écrit (dossier occupé) : %s", exc)


# ── Vérification de la sortie (arrêt forcé, plantage) ────────────────────────
#: Nom d'un temporaire de conversion : « .photo.a1b2c3d4e5f6.part.avif ». Il n'est jamais une
#: sortie : FFmpeg écrit dedans et il est supprimé dès la publication. Il ne reste donc sur le
#: disque que si le processus a été tué avant la fin — c'est le fichier corrompu typique.
_PART_FILE_RE = re.compile(r"^\..+\.[0-9a-f]{12}\.part(?:\..+)?$", re.IGNORECASE)


@dataclass(frozen=True)
class DamagedFile:
    """Fichier de sortie qu'un arrêt forcé a pu laisser incomplet ou corrompu."""
    path: Path
    reason: str                 # « partiel », « taille » ou « illisible »
    detail: str = ""


def is_partial_file(path: Path | str) -> bool:
    """Vrai pour un temporaire de conversion (`part_path`) resté sur le disque."""
    return bool(_PART_FILE_RE.match(Path(path).name))


def _is_stale_manifest_tmp(path: Path) -> bool:
    """Temporaire d'écriture du manifeste laissé par un arrêt pendant `save_manifest`."""
    return path.name.startswith(MANIFEST_NAME + ".") and path.name.endswith(".tmp")


def find_incomplete_files(base: Path, cancel: Callable[[], bool] | None = None, *,
                          locked: bool = False) -> list[Path]:
    """Temporaires laissés par une conversion interrompue, sous `base` (récursif).

    Leur nom commence par un point : `iter_files` les ignore et le manifeste n'en parle pas. On les
    parcourt donc directement. Les liens symboliques ne sont pas suivis (pas de boucle).
    Le verrou du dossier est tenu pendant le parcours ; s'il est déjà pris (conversion en cours
    dans une autre instance), aucun temporaire n'est proposé. ``locked`` sert à l'appelant qui
    tient déjà ce verrou.
    """
    def scan() -> list[Path]:
        found: list[Path] = []
        stack: list[Path] = [Path(base)]
        while stack:
            if cancel is not None and cancel():
                break
            folder = stack.pop()
            try:
                with os.scandir(folder) as it:
                    entries = list(it)
            except OSError:
                continue
            for entry in entries:
                if cancel is not None and cancel():
                    return sorted(found)
                try:
                    if entry.is_dir(follow_symlinks=False):
                        if _is_junction(entry):
                            continue                           # jonction NTFS : ne pas sortir de la sortie
                        stack.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False) and (
                            is_partial_file(entry.name) or _is_stale_manifest_tmp(Path(entry.name))):
                        found.append(Path(entry.path))
                except OSError:
                    continue
        return sorted(found)

    if locked:
        return scan()
    try:
        with folder_lock(Path(base)):
            return scan()
    except FolderLockError as exc:
        _log.debug("Temporaires non listés (dossier occupé) : %s", exc)
        return []


def _manifest_lexical_path(base: Path, key: str) -> Path | None:
    """Chemin d'une clé de manifeste après les seuls contrôles lexicaux, ou None."""
    if not key or "\x00" in key:
        return None
    try:
        relative = Path(key)
        if relative.is_absolute() or ".." in relative.parts or not relative.parts:
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    return Path(base) / key


def _manifest_entry_path(base: Path, key: str, *, base_resolved: Path | None = None) -> Path | None:
    """Chemin d'une entrée de manifeste, confiné au dossier de sortie, ou None.

    Le manifeste est un fichier du dossier de sortie : un dossier reçu ou extrait peut en fournir
    un. Une clé absolue (« /etc/… »), remontante (« ../… »), vide, « . » ou contenant un octet
    nul ferait proposer puis supprimer un fichier hors de la sortie ou lèverait une exception ;
    elle est donc ignorée, comme un lien qui en sort.
    """
    path = _manifest_lexical_path(base, key)
    if path is None:
        return None
    try:
        root = base_resolved if base_resolved is not None else Path(base).resolve()
        if not path.resolve().is_relative_to(root):
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    return path


def manifest_size_problems(base: Path, manifest: dict | None = None,
                           cancel: Callable[[], bool] | None = None) -> list[DamagedFile]:
    """Sorties dont la taille ne correspond plus à celle qu'avait enregistrée le manifeste.

    Un fichier tronqué (arrêt brutal, disque plein, copie interrompue) garde son nom mais plus son contenu.
    Une sortie absente n'est pas signalée ici : le contrôle final de la conversion s'en charge déjà.
    Seules les entrées réellement sous le dossier de sortie sont examinées ; les dossiers, liens et
    autres fichiers non réguliers sont ignorés. La base est résolue une seule fois pour tout le lot.
    """
    if cancel is not None and cancel():
        return []
    base_path = Path(base)
    try:
        base_resolved = base_path.resolve()
    except (OSError, RuntimeError, ValueError):
        return []
    data = load_manifest(base_path) if manifest is None else manifest
    problems: list[DamagedFile] = []
    for key, rec in data.items():
        if cancel is not None and cancel():
            break
        if not isinstance(key, str) or not isinstance(rec, dict):
            continue
        expected = rec.get("dest_size")
        if not isinstance(expected, int) or isinstance(expected, bool) or expected < 0:
            continue
        path = _manifest_lexical_path(base_path, key)
        if path is None:
            continue
        try:
            st = path.lstat()
        except (OSError, ValueError):
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        actual = st.st_size
        if actual == expected:
            continue
        # Le confinement (resolve des composants) n'est utile que pour une anomalie : un lot sain
        # ne doit pas payer un resolve par entrée du manifeste. Une clé sous un dossier lié vers
        # l'extérieur peut être lstatée ici, mais n'est jamais renvoyée si elle n'est pas confinée.
        if _manifest_entry_path(base_path, key, base_resolved=base_resolved) is None:
            continue
        problems.append(DamagedFile(path, "taille", f"{actual} ≠ {expected} octets"))
    return sorted(problems, key=lambda p: str(p.path).lower())


def output_parent_confined(base: Path | None, dest: Path) -> bool:
    """Vrai si le dossier parent de ``dest`` reste (liens résolus) dans ``base``.

    Refuse un sous-dossier de sortie remplacé par un lien vers l'extérieur : sans ce contrôle,
    une archive piégée ferait écrire hors du dossier de sortie.
    """
    if base is None:
        return True
    try:
        return Path(dest).parent.resolve().is_relative_to(Path(base).resolve())
    except (OSError, RuntimeError, ValueError):
        return False


def _tags_source_arg(source: Path) -> str:
    """Argument source d'ExifTool sans « % » (sinon ExifTool développe %d, %f, %e)."""
    text = str(source)
    if "%" in text:
        raise ValueError("chemin source contenant « % » : utiliser un alias sans « % » pour ExifTool")
    return text


def metadata_copy_args(source: Path, target: Path) -> list[str]:
    """Arguments ExifTool pour recopier les métadonnées de la source vers une sortie image.

    L'orientation et les dimensions sont exclues : les pixels ont déjà été mis dans le bon sens
    (Pillow) et FFmpeg a écrit la taille réelle du fichier produit. La source doit être un alias
    sans « % » (voir `neutral_input`) car ExifTool interprète les motifs %d, %f et %e.
    """
    return ["-overwrite_original", "-m", "-TagsFromFile", _tags_source_arg(source), "-all:all",
            *[f"--{tag}" for tag in METADATA_EXCLUDED], str(target)]


def carries_exif(path: Path) -> bool:
    """Vrai si cette sortie d'image peut recevoir l'EXIF de la source (FFmpeg ne le fait pas toujours)."""
    return Path(path).suffix.lower() in EXIF_OUTPUT_EXTS


# Conteneurs QuickTime/MP4 dont FFmpeg perd l'atome de position GPS (CVT-14).
LOCATION_OUTPUT_EXTS = frozenset({".mp4", ".m4v", ".mov", ".m4a", ".qt"})
LOCATION_COPY_TAGS = (
    "-QuickTime:GPSCoordinates", "-Keys:GPSCoordinates", "-UserData:LocationInformation",
    "-XMP:GPSLatitude", "-XMP:GPSLongitude", "-XMP:GPSAltitude",
    "-XMP:GPSLatitudeRef", "-XMP:GPSLongitudeRef",
)


def carries_location(path: Path | str) -> bool:
    """Vrai si la position GPS de ce conteneur doit être recopiée par ExifTool (CVT-14)."""
    return Path(path).suffix.lower() in LOCATION_OUTPUT_EXTS


def location_copy_args(source: Path, target: Path) -> list[str]:
    """Arguments ExifTool pour recopier la position GPS d'une source vers une vidéo produite.

    ExifTool lit les coordonnées QuickTime (ItemList), Keys ou UserData de la source et les
    réécrit dans le MP4/MOV cible avec la forme lisible par les lecteurs. Les autres balises
    (date, appareil) ne sont pas touchées : FFmpeg les a déjà recopiées. La source doit être un
    alias sans « % » (voir `neutral_input`) car ExifTool interprète les motifs %d, %f et %e.
    """
    return ["-overwrite_original", "-m", "-TagsFromFile", _tags_source_arg(source), *LOCATION_COPY_TAGS,
            str(target)]


def location_unchanged(stdout: str) -> bool:
    """Vrai si ExifTool n'a eu aucune balise à écrire (source sans position GPS)."""
    return "0 image files updated" in (stdout or "").lower()

EVEN_VF = "scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p"

# ── Désentrelacement ─────────────────────────────────────────────────────────
# Un camescope (VRO, DV, Hi8) et un DVD enregistrent des images entrelacées : deux demi-images prises à
# deux instants différents. AV1, VP9, H.264 progressif et le WebM n'ont aucun moyen de transporter
# l'entrelacement ; sans désentrelacement, les deux demi-images sont encodées l'une sur l'autre et un
# mouvement rapide montre des hachures horizontales (« peignage »). bwdif reconstruit une image pleine
# à partir de chaque demi-image.
#: Source annoncée entrelacée par la sonde : une image par demi-image, le rythme double (25i → 50p), ce
#: qui restitue le vrai mouvement (le camescope a bien pris 50 demi-images par seconde). Un film téléciné
#: (3:2) ressort lui aussi en 59,94 images/s, avec des images dupliquées : c'est correct à l'œil, et
#: `fieldmatch` + `decimate` n'ont pas leur place ici (ils casseraient le vrai entrelacé 50/60i).
DEINTERLACE_FIELD = "bwdif=mode=send_field:parity=auto:deint=all"
#: Source annoncée progressive, ou sonde absente : bwdif ne traite que les images que le décodeur
#: signale entrelacées et garde le rythme d'origine ; une source réellement progressive ressort
#: inchangée (mesuré : 75 images → 75 images, même horodatage).
DEINTERLACE_FRAME = "bwdif=mode=send_frame:parity=auto:deint=interlaced"


def deinterlace_prefix(probe: MediaProbe | None, deinterlace: bool) -> str:
    """Filtre à placer en tête de la chaîne vidéo (chaîne vide s'il est désactivé)."""
    if not deinterlace:
        return ""
    return (DEINTERLACE_FIELD if probe is not None and probe.interlaced else DEINTERLACE_FRAME) + ","


class EncoderMissingError(RuntimeError):
    """Aucun encodeur candidat n'est disponible dans ce ffmpeg."""


def state_tag(state: str) -> str:
    """Couleur de ligne (« _tag » du tableau) associée à un état."""
    return STATE_TAGS.get(state, "neutre")


# ── Entrées ──────────────────────────────────────────────────────────────────
def classify(path: Path | str) -> str | None:
    """Famille d'un fichier d'après son extension : image | video | audio | None."""
    ext = Path(path).suffix.lower()
    if ext in IMAGE_EXTS or ext in RAW_EXTS:
        return "image"
    if ext in VIDEO_EXTS:
        return "video"
    if ext in AUDIO_EXTS:
        return "audio"
    return None


def path_key(path: Path | str) -> str:
    """Clé de déduplication d'un chemin.

    Sous macOS, le système de fichiers par défaut (APFS) ignore la casse : « Photo.JPG » et
    « photo.jpg » sont le même fichier. On replie donc la casse, comme le fait déjà ``normcase``
    sous Windows. Sur un volume APFS sensible à la casse, deux fichiers distincts seraient alors
    confondus : c'est le compromis retenu, celui du cas courant.
    """
    return _fs_path_key(path)


@dataclass(frozen=True)
class SourceItem:
    """Un fichier à convertir. `root` : dossier ajouté (None pour un fichier isolé)."""
    path: Path
    root: Path | None
    kind: str
    size: int

    @property
    def rel(self) -> Path:
        return Path(self.path.name) if self.root is None else safe_relative(self.path, self.root)

    @property
    def mtime(self) -> float:
        """Date de modification de la source (0 si elle a disparu)."""
        try:
            return self.path.stat().st_mtime
        except OSError:
            return 0.0


class ScanResult(NamedTuple):
    items: list[SourceItem]
    ignored: list[str]


_UNSET_SIZE = object()


def scan_inputs(paths: Collection[str | Path], recursive: bool = True,
                cancel: Callable[[], bool] | None = None, *, include_others: bool = False) -> ScanResult:
    """Transforme fichiers et dossiers en liste de SourceItem (dédoublonnée, triée).

    `include_others` : garde aussi les fichiers qui ne sont ni images, ni vidéos, ni audios (kind « other »),
    destinés à être copiés tels quels.
    """
    items: list[SourceItem] = []
    ignored: list[str] = []
    seen: set[str] = set()

    def add(path: Path, root: Path | None, size: int | None | object = _UNSET_SIZE) -> None:
        kind = classify(path)
        if kind is None and include_others:
            kind = OTHER_KIND
        if kind is None:
            ignored.append(f"{path} (extension non gérée)")
            return
        key = path_key(path)
        if key in seen:
            return
        if size is _UNSET_SIZE:
            try:
                size = path.stat().st_size
            except OSError:
                ignored.append(f"{path} (illisible)")
                return
        elif size is None:
            ignored.append(f"{path} (illisible)")
            return
        seen.add(key)
        items.append(SourceItem(path, root, kind, int(size)))

    for raw in paths:
        if cancel is not None and cancel():
            break
        p = Path(raw)
        if p.is_dir():
            sizes: dict[Path, int | None] = {}
            for f in iter_files(p, recursive=recursive, extensions=None if include_others else ALL_EXTS,
                                cancel=cancel, sizes=sizes):
                add(f, p, sizes.get(f, _UNSET_SIZE))
        elif p.is_file():
            add(p, None)
        else:
            ignored.append(f"{p} (introuvable)")
    items.sort(key=lambda i: (str(i.root or "").lower(), str(i.path).lower()))
    return ScanResult(items, ignored)


# ── Encodeurs ────────────────────────────────────────────────────────────────
_ENC_RE = re.compile(r"^\s*[VAS][F.][S.][X.][B.][D.]\s+(\S+)")


def parse_encoders(text: str) -> frozenset[str]:
    """Noms d'encodeurs d'après la sortie de `ffmpeg -encoders`."""
    names: set[str] = set()
    has_sep = any(line.strip().startswith("---") for line in text.splitlines())
    started = not has_sep
    for line in text.splitlines():
        if not started:
            started = line.strip().startswith("---")
            continue
        m = _ENC_RE.match(line)
        if m and m.group(1) != "=":
            names.add(m.group(1))
    return frozenset(names)


def pick_encoder(candidates: tuple[str, ...], encoders: Collection[str] | None) -> str:
    """Premier encodeur candidat disponible (le premier si la liste est inconnue)."""
    if not candidates:
        return ""
    if encoders is None:
        return candidates[0]
    for c in candidates:
        if c in encoders:
            return c
    raise EncoderMissingError(" ou ".join(candidates))


AV1_SMALL_MEDIA_MAX_PX = 64


def av1_small_media_encoder(profile: Profile, encoders: Collection[str] | None,
                            width: int | None, height: int | None) -> str | None:
    """Encodeur AV1 de repli pour un média plus petit que 64 px, ou None.

    `libsvtav1` refuse ces dimensions sur FFmpeg 6.x et peut se bloquer à 16×16 avec SVT-AV1 3.1.2 ;
    `libaom-av1` les encode. Le choix est fait avant le premier essai pour ne pas attendre le délai
    d'expiration d'un blocage. None si le profil n'a pas libaom, si l'encodeur n'est pas disponible
    ou si les dimensions sont inconnues.
    """
    if profile.kind not in ("image", "video"):
        return None
    if family(profile) != "av1" or "libaom-av1" not in profile.video_encoders:
        return None
    if encoders is not None and "libaom-av1" not in encoders:
        return None
    if width is None or height is None or width <= 0 or height <= 0:
        return None
    if min(width, height) >= AV1_SMALL_MEDIA_MAX_PX:
        return None
    return "libaom-av1"


def find_vaapi_device() -> str | None:
    """Périphérique VA-API à utiliser, ou None si aucun n'est disponible."""
    override = os.environ.get("AZIMUT_VAAPI_DEVICE")
    if override:
        return override
    try:
        for path in sorted(Path("/dev/dri").glob("renderD*")):
            if path.exists():
                return str(path)
    except OSError as exc:
        _log.debug("Périphériques de rendu illisibles : %s", exc)
    return None


#: Encodeurs matériels exposés par les profils, par backend, avec le codec affiché à l'utilisateur.
HARDWARE_ENCODERS: dict[str, tuple[tuple[str, str], ...]] = {
    "nvenc": (("h264_nvenc", "H.264"), ("hevc_nvenc", "H.265"), ("av1_nvenc", "AV1")),
    "qsv": (("h264_qsv", "H.264"), ("hevc_qsv", "H.265"), ("av1_qsv", "AV1")),
    "vaapi": (("h264_vaapi", "H.264"), ("hevc_vaapi", "H.265"), ("av1_vaapi", "AV1")),
    "videotoolbox": (("h264_videotoolbox", "H.264"), ("hevc_videotoolbox", "H.265")),
    "amf": (("h264_amf", "H.264"), ("hevc_amf", "H.265")),
}


#: Encodeurs dont le pilote est réellement testé au démarrage (petit encodage à vide).
HARDWARE_PROBE_ENCODERS = tuple(
    encoder for entries in HARDWARE_ENCODERS.values() for encoder, _ in entries
    if encoder.endswith(("_nvenc", "_qsv", "_vaapi", "_videotoolbox", "_amf"))
)


def build_hardware_probe_command(ffmpeg: str | Path, encoder: str) -> list[str]:
    """Commande qui encode réellement une image de 256×256 avec un encodeur matériel.

    Aucun fichier n'est lu ni écrit (`lavfi` → `-f null -`) : seuls le pilote et le GPU sont sollicités.
    Un code retour 0 prouve que l'encodeur s'est ouvert, pas seulement que FFmpeg le liste. QSV reçoit
    la même initialisation que `build_command` (`qsv=hw` + upload GPU), et VA-API reçoit son périphérique
    de rendu avec le même upload, sinon le test ne représenterait pas la conversion réelle.
    """
    setup: list[str] = []
    filters: list[str] = []
    if encoder.endswith("_qsv"):
        setup = ["-init_hw_device", "qsv=hw", "-filter_hw_device", "hw"]
        filters = ["-vf", "format=nv12,hwupload=extra_hw_frames=64"]
    elif encoder.endswith("_vaapi"):
        device = find_vaapi_device()
        if device:
            setup = ["-vaapi_device", device]
        filters = ["-vf", "format=nv12,hwupload"]
    # VideoToolbox n'accepte pas -q:v : il lui faut un débit, même pour ce test à vide. Son encodeur
    # matériel refuse les petites images (moins de 512 px sur ce Mac) : le test utilise donc 512×512.
    vt = encoder.endswith("_videotoolbox")
    quality = ["-b:v", "1M", "-allow_sw", "1"] if vt else []
    size = "512x512" if vt else "256x256"
    return [str(ffmpeg), "-hide_banner", "-loglevel", "error", "-nostdin", *setup,
            "-f", "lavfi", "-i", f"color=c=black:s={size}:d=0.1:r=10", *filters,
            "-frames:v", "1", *quality, "-c:v", encoder, "-f", "null", "-"]


def hardware_backends(encoders: Collection[str] | None) -> list[tuple[str, list[str]]]:
    """Backends matériels utilisables et leurs codecs, d'après les encodeurs réellement testés.

    VA-API n'est retenu que si un périphérique de rendu existe : FFmpeg expose ses encodeurs même quand
    aucun GPU ne peut les exécuter. Pour NVENC et QSV, la liste reçue doit déjà exclure les encodeurs
    dont le pilote a échoué au test de démarrage (voir `workers.probe_hardware`).
    """
    if not encoders:
        return []
    found: list[tuple[str, list[str]]] = []
    for backend, entries in HARDWARE_ENCODERS.items():
        if backend == "vaapi" and find_vaapi_device() is None:
            continue
        codecs = [label for encoder, label in entries if encoder in encoders]
        if codecs:
            found.append((backend, codecs))
    return found


def _failed_hardware(profile: Profile, hardware_failed: Collection[str] | None) -> list[str]:
    """Encodeurs du profil dont le test de pilote a échoué."""
    return [e for e in profile.video_encoders if e in (hardware_failed or ())]


def profile_unavailable_reason(profile: Profile, encoders: Collection[str] | None,
                               hardware_failed: Collection[str] | None = None, *,
                               cache: dict | None = None) -> str | None:
    """Raison courte pour laquelle un profil ne peut pas tourner ici, ou None.

    `hardware_failed` contient les encodeurs matériels listés par FFmpeg mais dont le pilote ou le GPU
    n'a pas répondu au test de démarrage : le profil est marqué indisponible avant même le lancement.
    `cache` (facultatif) mémorise le verdict pour la durée d'un plan : la sonde VA-API n'est pas
    relancée pour chaque fichier, sans être gelée pour toute la session.
    """
    key = ("unavailable", profile)
    if cache is not None and key in cache:
        return cache[key]
    reason: str | None = None
    if profile.id == "image_heic" and not imaging.heif_available():
        reason = "pillow-heif manquant"
    elif hardware_kind(profile) == "vaapi" and find_vaapi_device() is None:
        reason = "périphérique VA-API absent"
    elif _failed_hardware(profile, hardware_failed):
        reason = "pilote ou GPU ne répond pas"
    elif encoders is not None:
        for candidates in (profile.video_encoders, profile.audio_encoders):
            if candidates and not any(e in encoders for e in candidates):
                reason = "encodeur manquant"
                break
    if cache is not None:
        cache[key] = reason
    return reason


def missing_encoder_message(profile: Profile, encoders: Collection[str] | None,
                            hardware_failed: Collection[str] | None = None, *,
                            cache: dict | None = None) -> str | None:
    """Message explicite si le profil est impossible avec ce ffmpeg, sinon None."""
    key = ("encoder_message", profile)
    if cache is not None and key in cache:
        return cache[key]
    reason = profile_unavailable_reason(profile, encoders, hardware_failed, cache=cache)
    message: str | None
    if reason is None:
        message = None
    elif reason == "pillow-heif manquant":
        message = (f"Profil « {profile.label} » impossible : pillow-heif non installé "
                   "(pip install pillow-heif).")
    elif reason == "périphérique VA-API absent":
        message = (f"Profil « {profile.label} » impossible : aucun périphérique VA-API "
                   "(/dev/dri/renderD*) détecté.")
    elif reason == "pilote ou GPU ne répond pas":
        failed = _failed_hardware(profile, hardware_failed)
        message = (f"Profil « {profile.label} » impossible : le pilote graphique ou le GPU ne répond pas "
                   f"({', '.join(failed) or 'test matériel'}). Vérifiez le pilote du GPU, "
                   "ou choisissez un profil processeur.")
    else:
        manque = [" ou ".join(c) for c in (profile.video_encoders, profile.audio_encoders)
                  if c and not any(e in encoders for e in c)]
        message = (f"Profil « {profile.label} » impossible avec ce FFmpeg : encodeur manquant "
                   f"({' ; '.join(manque)}).")
    if cache is not None:
        cache[key] = message
    return message


# ── Travaux et chemins de sortie ─────────────────────────────────────────────
@dataclass
class Job:
    index: int                      # indice dans la file (= ligne du tableau)
    item: SourceItem
    profile: Profile
    dest: Path | None = None        # None : dossier de sortie à choisir
    copy_dest: Path | None = None   # emplacement de la copie de la source (anti-grossissement)
    state: str = STATE_PENDING
    message: str = ""
    passthrough: bool = False       # déjà au format final (AVIF / WebM) : copié sans recompression
    mono_repair: bool = False       # vidéo à convertir avec les passages sur un côté recentrés en mono
    final: Path | None = None       # fichier réellement produit (dest, ou copie de la source)
    output_base: Path | None = None # dossier de sortie analysé (confinement des parents à la publication)
    replace_existing: bool = False  # sortie créée par un passage précédent : remplacement atomique permis
    replace_size: int | None = None # taille attendue de cette sortie avant remplacement


def fingerprint_for(job: Job, deinterlace: bool = True, strip_metadata: bool = False, *,
                    cache: dict | None = None) -> str:
    """Empreinte de la sortie de ce travail : le désentrelacement ne compte que là où il change les pixels.

    Une vidéo convertie avant ce correctif garde ses hachures : son empreinte doit donc changer pour
    qu'elle soit refaite au lieu de rester « Déjà converti ». La règle est limitée aux formats entrelacés
    par nature (VRO, VOB, MPEG-2, DV…) : refaire tout un fonds de vidéos progressives déjà converties
    coûterait des heures sans rien corriger. Un fichier d'un conteneur moderne réellement entrelacé garde
    son empreinte d'origine ; il reste convertible en le sortant dans un autre dossier.

    `strip_metadata` entre aussi dans l'empreinte : cocher l'option doit refaire une sortie déjà produite
    avec ses métadonnées, sinon le fichier resterait « Déjà converti » avec son GPS.
    `mono_repair` ajoute un suffixe : une sortie avec recentrage mono ne doit pas passer pour « Déjà
    convertie » si l'option est désactivée ensuite, et inversement. Le suffixe `-mono3` change par
    rapport aux sorties mono complètes de l'ancienne version et aux sorties du recentrage sélectif qui
    touchait aussi de brefs passages : elles sont refaites avec le recentrage des seuls passages d'au
    moins 2 s.
    """
    salt = (deinterlace and job.profile.kind == "video" and not job.profile.video_copy
            and job.item.path.suffix.lower() in INTERLACED_PRONE_EXTS)
    key = ("fingerprint", job.profile, salt, job.mono_repair, strip_metadata)
    if cache is not None and key in cache:
        return cache[key]
    fp = profile_fingerprint(job.profile, deinterlace=salt)
    if job.mono_repair:
        fp += "-mono3"
    result = f"{fp}-nomap" if strip_metadata else fp
    if cache is not None:
        cache[key] = result
    return result


def is_passthrough(item: SourceItem, profile: Profile, *, strip_metadata: bool = False,
                   cache: dict | None = None) -> bool:
    """Un AVIF vers un profil AVIF (ou un WebM vers un profil WebM AV1) est copié, pas ré-encodé.

    Pour la vidéo, la copie n'est proposée qu'avec l'audio Opus : c'est le codec audio habituel des WebM AV1
    et le seul que ce raccourci peut garantir sans analyser la source. `strip_metadata` interdit la copie :
    elle garderait justement les métadonnées que l'utilisateur veut retirer. Un profil « Copie telle
    quelle » (Image, Audio) copie au contraire toujours le fichier tel quel, même avec `strip_metadata`.
    """
    suffix = item.path.suffix.lower()
    key = ("passthrough", profile, strip_metadata, item.kind, suffix)
    if cache is not None and key in cache:
        return cache[key]

    def finish(value: bool) -> bool:
        if cache is not None:
            cache[key] = value
        return value

    if item.kind == OTHER_KIND:
        return finish(True)                                 # ni image, ni vidéo, ni audio : copie pure
    if profile.file_copy:
        return finish(True)                                 # « Copie telle quelle » : fichier recopié à l'identique
    if profile.video_copy or profile.audio_copy:
        return finish(False)                                # copie explicite d'un flux : jamais ce raccourci
    if strip_metadata:
        return finish(False)
    default_key = ("settings_default", profile)
    if cache is not None and default_key in cache:
        default = cache[default_key]
    else:
        default = settings_are_default(profile)
        if cache is not None:
            cache[default_key] = default
    if not default:
        return finish(False)                                # un réglage a changé : le fichier doit être refait
    if profile.id == "image_heic" and suffix in imaging.HEIF_EXTS:
        return finish(True)                                 # HEIC/HEIF déjà au format demandé
    if not (profile.kind in ("image", "video") and family(profile) == "av1"
            and suffix == profile.out_ext):
        return finish(False)
    return finish(profile.kind == "image" or profile.audio_encoders == ("libopus",))

def default_output_dir(root: Path) -> Path:
    """<source>_Converted, voisin de la source."""
    return root.parent / f"{root.name}_Converted"


MAX_NAME_BYTES = 255
MAX_PART_SUFFIX_BYTES = 64


def _encode_name(text: str) -> bytes:
    """Octets d'un nom de fichier : les octets non UTF-8 (surrogates POSIX) restent tels quels."""
    try:
        return os.fsencode(text)
    except (UnicodeEncodeError, TypeError):
        return text.encode("utf-8", errors="surrogatepass")


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """Tronque au plus long préfixe UTF-8 (ou octets bruts POSIX) tenant dans ``max_bytes`` octets."""
    if max_bytes <= 0:
        return ""
    if len(_encode_name(text)) <= max_bytes:
        return text
    kept: list[str] = []
    used = 0
    for char in text:
        size = len(_encode_name(char))
        if used + size > max_bytes:
            break
        kept.append(char)
        used += size
    return "".join(kept)


def fit_filename(stem: str, suffix: str, *, hash_source: str | None = None) -> str:
    """Nom ``stem + suffix`` tenant en 255 octets UTF-8, sans casser un caractère multi-octets.

    Si la troncature est nécessaire, un court condensat déterministe de ``hash_source`` (ou du nom
    d'origine) est inséré avant l'extension : deux noms longs qui ne diffèrent que par la fin ne
    deviennent pas une collision, et un second passage retrouve exactement le même nom.
    """
    suffix_bytes = len(_encode_name(suffix))
    if suffix_bytes > MAX_NAME_BYTES:
        suffix = _truncate_utf8(suffix, MAX_NAME_BYTES)
        suffix_bytes = len(_encode_name(suffix))
    budget = MAX_NAME_BYTES - suffix_bytes
    full = stem + suffix
    if len(_encode_name(full)) <= MAX_NAME_BYTES:
        return full
    source = stem if hash_source is None else hash_source
    digest = hashlib.sha256(_encode_name(source)).hexdigest()[:8]
    marker = f"~{digest}"
    keep = budget - len(marker)
    if keep < 1:
        # Extension démesurée : on garde le maximum d'extension utile et un condensat seul.
        marker = f"~{digest}"[:max(1, budget)]
        return marker
    head = _truncate_utf8(stem, keep)
    return f"{head}{marker}{suffix}"


def numbered_path(dest: Path, index: int) -> Path:
    """Chemin de collision ``nom__<index>.ext``, borné en octets comme les noms de sortie."""
    stem = f"{dest.stem}__{index}"
    return dest.with_name(fit_filename(stem, dest.suffix, hash_source=f"{dest.name}__{index}"))


def part_path(dest: Path) -> Path:
    """Fichier temporaire imprévisible `.<nom>.<aléa>.part.<ext>`.

    L'extension réelle permet à ffmpeg de choisir le format ; le suffixe aléatoire empêche un autre processus
    de préparer un lien symbolique à cet emplacement (voir AZ-010). Le nom complet reste sous 255 octets,
    même avec une extension source anormalement longue ou un nom à caractères multi-octets.
    """
    dest = Path(dest)
    # « % » : l'écriteur d'images de FFmpeg y lit un motif de séquence (« photo%03d.webp » → photo001.webp) et
    # le fichier temporaire serait introuvable. Le nom publié, lui, garde son « % » (il ne passe pas par FFmpeg).
    stem = dest.stem.replace("%", "_")
    suffix = dest.suffix
    if len(_encode_name(suffix)) > MAX_PART_SUFFIX_BYTES:
        suffix = _truncate_utf8(suffix, MAX_PART_SUFFIX_BYTES)
        if not suffix.startswith("."):
            suffix = "." + suffix
    marker = f".part{suffix}"
    fixed = 1 + 1 + 12 + len(_encode_name(marker))            # « . » + « . » + aléa + suffixe
    budget = MAX_NAME_BYTES - fixed
    if budget < 1:
        suffix = ""
        marker = ".part"
        budget = MAX_NAME_BYTES - (1 + 1 + 12 + len(_encode_name(marker)))
    stem = _truncate_utf8(stem, budget) or "_"
    return dest.with_name(f".{stem}.{uuid.uuid4().hex[:12]}{marker}")


def initial_state(item: SourceItem, profile: Profile, encoders: Collection[str] | None,
                  hardware_failed: Collection[str] | None = None, *,
                  strip_metadata: bool = False, cache: dict | None = None) -> str:
    """État prévisible sans toucher au disque."""
    if is_passthrough(item, profile, strip_metadata=strip_metadata, cache=cache):
        return STATE_PENDING                              # copie pure : aucun encodeur nécessaire
    if item.path.suffix.lower() in RAW_EXTS and not imaging.raw_available():
        return STATE_UNSUPPORTED
    if missing_encoder_message(profile, encoders, hardware_failed, cache=cache):
        return STATE_NO_ENCODER
    return STATE_PENDING


def _output_base(item: SourceItem, out_dir: Path | None, multi_roots: bool) -> Path | None:
    if item.root is None:
        return out_dir
    if out_dir is None:
        return default_output_dir(item.root)
    return out_dir / item.root.name if multi_roots else out_dir


DISK_MARGIN = 64 * 1024 * 1024          # marge de sécurité avant un lot de conversions
LOSSLESS_IMAGE_FAMILIES = frozenset({"png", "tiff", "bmp", "qoi", "jp2"})


def _resolved_key(path: Path) -> str:
    """Clé de chemin réelle (liens résolus), pour comparer deux dossiers sans se tromper sur un lien."""
    try:
        resolved = Path(path).expanduser().resolve(strict=False)
    except (OSError, RuntimeError):
        resolved = Path(os.path.abspath(os.path.expanduser(str(path))))
    return path_key(resolved)


def output_inside_source(out_dir: Path | None, items: list[SourceItem]) -> Path | None:
    """Dossier source qui contient ``out_dir``, ou None (liens symboliques résolus).

    Écrire les sorties dans un dossier déjà scanné fait grossir la file au prochain passage et peut
    produire des conversions en chaîne. L'interface demande confirmation quand ce cas se présente.
    """
    def contains(out_key: str, root: Path) -> bool:
        root_key = _resolved_key(root).rstrip(os.sep)
        if not root_key:
            return True                                   # racine POSIX : tout est dedans
        return out_key == root_key or out_key.startswith(root_key + os.sep)

    roots = list(dict.fromkeys(item.root for item in items if item.root is not None))
    if not roots:
        return None
    if out_dir is None:
        # Sortie par défaut : pour une racine de lecteur (D:\), « D:\_Converted » est dans la source.
        for root in roots:
            out_key = _resolved_key(default_output_dir(root)).rstrip(os.sep)
            if contains(out_key, root):
                return root
        return None
    out_key = _resolved_key(out_dir).rstrip(os.sep)
    for root in roots:
        if contains(out_key, root):
            return root
    return None


def _estimate_output_size(item: SourceItem, profile: Profile | None,
                          image_dims: Callable[[], tuple[int, int] | None] | None = None) -> int:
    """Estimation prudente de la taille produite pour un fichier (format, expansion, garde-fou)."""
    size = max(0, int(item.size))
    if profile is None or item.kind == OTHER_KIND or item.kind == "file" or profile.file_copy:
        return size
    if profile.kind == "image":
        fam = family(profile)
        if fam in ("png", "tiff", "bmp", "qoi", "jp2"):
            dims = image_dims() if image_dims is not None else imaging.image_size(item.path)
        else:
            dims = None
        if dims is not None:
            pixels = max(1, dims[0] * dims[1])
            return max(size, int(pixels * 4.5) + 1_048_576)
        if fam in ("png", "tiff", "bmp", "qoi", "jp2"):
            return max(size * 10, 1_048_576)
        return max(size, int(size * 2), 65_536) if not profile.guard_growth else max(size, 65_536)
    if profile.kind == "video":
        if profile.video_copy:
            return max(size, 1_048_576) if profile.audio_copy else max(size * 2, 1_048_576)
        fam = family(profile)
        if fam == "prores" or not profile.guard_growth:
            return max(size * 10, 64 * 1024 * 1024)
        return max(size * 2, 1_048_576)              # temporaire et pic d'encodage
    # Audio : un format sans perte peut dépasser largement une source compressée.
    fam = audio_family(profile)
    if fam == "pcm":
        return max(size * 8, 4 * 1024 * 1024)
    if fam in ("flac", "alac"):
        return max(size * 4, 1_048_576)
    return max(size * 2, 65_536)


def _temp_estimate(item: SourceItem, profile: Profile | None = None,
                   image_dims: Callable[[], tuple[int, int] | None] | None = None,
                   needs_pillow: Callable[[], bool] | None = None) -> int:
    """Pic du PNG temporaire de Pillow (RAW, HEIC, TIFF, orientation EXIF), en octets."""
    if item.kind != "image" or (profile is not None and profile.file_copy):
        return 0
    ext = item.path.suffix.lower()
    if ext not in (imaging.HEIF_EXTS | {".tif", ".tiff"}):
        required = needs_pillow() if needs_pillow is not None else imaging.needs_pillow(item.path)
        if not required:
            return 0
    dims = image_dims() if image_dims is not None else imaging.image_size(item.path)
    if dims is None:
        return 0
    return max(0, dims[0] * dims[1] * 4)


def disk_shortfalls(items: list[SourceItem], out_dir: Path | None,
                    profiles: dict[str, Profile] | None = None,
                    cancel: Callable[[], bool] | None = None) -> list[tuple[Path, int, int]]:
    """Dossiers de sortie où l'espace libre ne couvre pas les sorties estimées plus une marge.

    Retourne ``(dossier, espace requis, espace libre)``. Sans ``profiles``, l'ancienne estimation
    (taille des sources plus la marge) est conservée. Avec les profils, la taille tient compte du
    format de sortie (sans perte, PNG, ProRes, audio PCM…), du pic du temporaire PNG de Pillow pour
    les images développées et de quelques encodages simultanés. Le contrôle reste indicatif et ne
    bloque jamais.

    Pour une base sans aucune sortie image sans perte, les en-têtes ne sont lus que si l'espace
    libre ne couvre pas déjà la pire estimation du temporaire Pillow (4 images simultanées de
    ``MAX_IMAGE_PIXELS`` pixels à 4 octets par pixel, soit ``16 × MAX_IMAGE_PIXELS`` octets) :
    avec un disque confortable, un lot de JPEG vers AVIF ne lit aucun en-tête.
    """
    multi = len({str(item.root) for item in items if item.root is not None}) > 1

    def image_probes(item: SourceItem) -> tuple[Callable[[], tuple[int, int] | None], Callable[[], bool]]:
        cached_info: list[tuple[tuple[int, int] | None, bool]] = []

        def image_info() -> tuple[tuple[int, int] | None, bool]:
            if not cached_info:
                try:
                    cached_info.append(imaging.image_info(item.path))
                except Exception:  # noqa: BLE001 - image au-delà de la borne : estimation de repli
                    cached_info.append((None, False))
            return cached_info[0]

        return (lambda: image_info()[0]), (lambda: image_info()[1])

    base_items: dict[Path, list[tuple[SourceItem, Profile | None]]] = {}
    needs_headers: set[Path] = set()
    for item in items:
        base = _output_base(item, out_dir, multi)
        if base is None:
            continue
        profile = profiles.get(item.kind, COPY_PROFILE) if profiles is not None else None
        base_items.setdefault(base, []).append((item, profile))
        if (profiles is not None and item.kind == "image" and profile is not None
                and not profile.file_copy and family(profile) in LOSSLESS_IMAGE_FAMILIES):
            needs_headers.add(base)

    needed: dict[Path, int] = {}
    temp_peak: dict[Path, int] = {}
    for item in items:
        if cancel is not None and cancel():
            return []
        base = _output_base(item, out_dir, multi)
        if base is None:
            continue
        profile = profiles.get(item.kind, COPY_PROFILE) if profiles is not None else None
        if profiles is None:
            needed[base] = needed.get(base, 0) + _estimate_output_size(item, None)
            continue
        if base not in needs_headers:
            # Sortie avec perte : la taille estimée ne dépend pas des dimensions, et le pic
            # temporaire sera évalué après le contrôle d'espace libre.
            needed[base] = needed.get(base, 0) + _estimate_output_size(item, profile)
            continue
        image_dims, needs_pillow = image_probes(item)
        needed[base] = needed.get(base, 0) + _estimate_output_size(item, profile, image_dims=image_dims)
        temp_peak[base] = max(temp_peak.get(base, 0), _temp_estimate(
            item, profile, image_dims=image_dims, needs_pillow=needs_pillow))
    if cancel is not None and cancel():
        return []
    shortfalls: list[tuple[Path, int, int]] = []
    for base, size in needed.items():
        probe = base
        while not probe.exists() and probe.parent != probe:
            probe = probe.parent
        try:
            free = shutil.disk_usage(probe).free
        except OSError:
            continue
        required = size + DISK_MARGIN
        if profiles is not None:
            if base not in needs_headers:
                worst_temp = 16 * imaging.MAX_IMAGE_PIXELS
                if free >= required + worst_temp:
                    continue
                peak = 0
                for item, profile in base_items.get(base, ()):
                    if cancel is not None and cancel():
                        return []
                    image_dims, needs_pillow = image_probes(item)
                    peak = max(peak, _temp_estimate(
                        item, profile, image_dims=image_dims, needs_pillow=needs_pillow))
                temp_peak[base] = peak
            required += temp_peak.get(base, 0) * 4            # jusqu'à quatre PNG temporaires simultanés
        if free < required:
            shortfalls.append((base, required, free))
    return shortfalls


def _regular_size(path: Path) -> int | None:
    """Taille d'un fichier régulier existant (sans suivre un lien), ou None s'il n'existe pas."""
    try:
        st = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return -1                                        # existe mais n'est pas un fichier régulier
    return int(st.st_size)


def _manifest_verdict(job: Job, base: Path | None, manifest: dict | None, path: Path,
                      size: int, *, deinterlace: bool, strip_metadata: bool,
                      cache: dict | None = None) -> str | None:
    """Verdict du manifeste sur un fichier existant : « done », « replace », « unavailable » ou None.

    ``replace`` exige que la taille actuelle soit exactement celle enregistrée : on ne remplace
    jamais un fichier qui aurait été modifié depuis notre conversion. ``unavailable`` signale une
    source dont la date n'a pas pu être lue alors que le manifeste décrit bien cette source : sans
    ce verdict, une coupure réseau passagère ferait passer le fichier pour modifié et le ferait
    réencoder.
    """
    rec = manifest.get(manifest_key(path, base)) if manifest and base is not None else None
    if not isinstance(rec, dict):
        return None
    try:
        same_dest = int(rec.get("dest_size", -1)) == size
        recorded_mtime = float(rec.get("source_mtime", 0))
        source_size_matches = rec.get("source_size") == job.item.size
    except (TypeError, ValueError, OverflowError):
        return None
    if not same_dest:
        return None
    if source_size_matches:
        try:
            current_source_mtime = job.item.path.stat().st_mtime
        except OSError:
            return "unavailable"
        same_source = abs(recorded_mtime - current_source_mtime) <= MANIFEST_MTIME_TOLERANCE
    else:
        same_source = False
    if same_source and rec.get("profile") == fingerprint_for(
            job, deinterlace, strip_metadata, cache=cache):
        return "done"
    # Remplacer exige aussi que la sortie n'ait pas été retouchée depuis : une même taille ne
    # prouve rien (gain dans un WAV, pixels dans un BMP). Sans date enregistrée, on ne remplace pas.
    recorded_dest_mtime = rec.get("dest_mtime_ns")
    if not isinstance(recorded_dest_mtime, int) or isinstance(recorded_dest_mtime, bool):
        return None
    try:
        current = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(current.st_mode) or current.st_mtime_ns != recorded_dest_mtime:
        return None
    return "replace"


def _classify_existing(job: Job, base: Path | None, manifest: dict | None, path: Path, *,
                       deinterlace: bool, strip_metadata: bool,
                       cache: dict | None = None) -> tuple[str, int | None]:
    """État d'un chemin de sortie existant : free, done, replace, unavailable ou blocked.

    Une sortie sans entrée de manifeste est « inconnue » : on ne la déclare ni déjà convertie ni
    remplaçable, on choisit un autre nom libre (jamais d'écrasement silencieux).
    """
    size = _regular_size(path)
    if size is None:
        return "free", None
    if size <= 0:
        return "blocked", None                           # fichier vide, lien, dossier, FIFO…
    verdict = _manifest_verdict(job, base, manifest, path, size,
                                deinterlace=deinterlace, strip_metadata=strip_metadata, cache=cache)
    if verdict is not None:
        return verdict, size
    return "blocked", None


def output_name(item: SourceItem, profile: Profile, *, name_ext: bool, passthrough: bool) -> Path:
    """Chemin relatif de sortie. `name_ext` : « photo_jpg.avif » (l'extension d'origine reste lisible, ce qui
    évite les collisions photo.jpg / photo.png et permet de retrouver le JSON Takeout) ; sinon « photo.avif ».
    Un fichier copié (passthrough) garde son nom. Le nom final tient toujours en 255 octets UTF-8.
    """
    rel = item.rel
    if passthrough:
        return rel
    if name_ext and item.path.suffix:
        stem = f"{rel.stem}_{item.path.suffix.lstrip('.').lower()}"
    else:
        stem = rel.stem if rel.suffix else rel.name
    name = fit_filename(stem, profile.out_ext, hash_source=stem)
    return rel.with_name(name)


def plan_jobs(items: list[SourceItem], profiles: dict[str, Profile], out_dir: Path | None,
              encoders: Collection[str] | None = None, *, check_disk: bool = True,
              name_ext: bool = False, manifests: dict[Path, dict] | None = None,
              hardware_failed: Collection[str] | None = None,
              deinterlace: bool = True, strip_metadata: bool = False,
              mono_repair: Collection[str] = (), cancel: Callable[[], bool] | None = None) -> list[Job]:
    """Une liste de Job alignée sur `items` : chemins de sortie, collisions, états initiaux.

    Les collisions de noms dans un lot sont résolues de façon déterministe (ordre alphabétique des sources),
    donc un second passage retrouve les mêmes noms et reconnaît les fichiers « Déjà converti ».
    `mono_repair` contient les clés `path_key` des vidéos dont les passages sur un côté seront recentrés en mono : ces vidéos
    ne sont jamais copiées telles quelles et leur empreinte de manifeste change.
    `cancel` permet d'interrompre une planification longue ; la fonction rend alors une liste vide
    (l'appelant doit vérifier l'annulation avant d'utiliser le résultat).
    """
    if cancel is not None and cancel():
        return []
    multi = len({str(i.root) for i in items if i.root is not None}) > 1
    item_keys = [path_key(it.path) for it in items]
    taken: set[str] = set(item_keys)
    mono_keys = set(mono_repair)
    video_profile = profiles.get("video")
    audio_copy = bool(video_profile is not None and video_profile.audio_copy)
    jobs: list[Job] = [Job(n, it, profiles.get(it.kind, COPY_PROFILE),
                          mono_repair=(not audio_copy and it.kind == "video"
                                       and item_keys[n] in mono_keys))
                      for n, it in enumerate(items)]
    profile_cache: dict = {}
    base_reals: dict[str, Path | None] = {}
    confined_cache: dict[tuple[str, str], bool] = {}
    parent_present: dict[Path, bool] = {}
    attempt_starts: dict[str, int] = {}

    def base_real_for(base: Path) -> Path | None:
        key = str(base)
        if key not in base_reals:
            try:
                base_reals[key] = base.resolve()
            except (OSError, RuntimeError, ValueError):
                base_reals[key] = None
        return base_reals[key]

    def parent_confined(base_real: Path, parent: Path) -> bool:
        key = (str(base_real), str(parent))
        if key not in confined_cache:
            try:
                confined_cache[key] = parent.resolve().is_relative_to(base_real)
            except (OSError, RuntimeError, ValueError):
                confined_cache[key] = False
        return confined_cache[key]

    def parent_missing(parent: Path) -> bool:
        present = parent_present.get(parent)
        if present is None:
            try:
                present = parent.is_dir()
            except OSError:
                present = False
            parent_present[parent] = present
        return not present

    for n in sorted(range(len(items)), key=lambda k: str(items[k].path).lower()):
        if cancel is not None and cancel():
            return []
        job = jobs[n]
        state = initial_state(job.item, job.profile, encoders, hardware_failed,
                              strip_metadata=strip_metadata, cache=profile_cache)
        if job.mono_repair and state == STATE_PENDING and missing_encoder_message(
                job.profile, encoders, hardware_failed, cache=profile_cache):
            state = STATE_NO_ENCODER
        if state != STATE_PENDING:
            job.state = state
            if state == STATE_NO_ENCODER:
                job.message = missing_encoder_message(
                    job.profile, encoders, hardware_failed, cache=profile_cache) or ""
            else:
                job.message = "RAW : installez rawpy (pip install rawpy) pour le prendre en charge."
            continue
        base = _output_base(job.item, out_dir, multi)
        if base is None:
            continue
        job.output_base = base
        base_real = base_real_for(base)
        if base_real is None:
            job.state = STATE_ERROR
            job.message = "Dossier de sortie non résolvable."
            _log.warning("%s : %s", job.item.path, job.message)
            continue
        job.passthrough = (not job.mono_repair
                           and is_passthrough(job.item, job.profile, strip_metadata=strip_metadata,
                                              cache=profile_cache))
        desired = base / output_name(job.item, job.profile, name_ext=name_ext, passthrough=job.passthrough)
        if not parent_confined(base_real, desired.parent):
            job.state = STATE_ERROR
            job.message = "Dossier de sortie hors de la sortie (lien symbolique)."
            _log.warning("%s : %s (%s)", job.item.path, job.message, desired.parent)
            continue
        manifest = (manifests or {}).get(base) if check_disk else None
        chosen = False
        cursor_key = str(desired)
        prefix_continuous = True
        for attempt in range(attempt_starts.get(cursor_key, 1), 100_000):
            if cancel is not None and cancel():
                return []
            cand = desired if attempt == 1 else numbered_path(desired, attempt - 1)
            if path_key(cand) in taken:
                if prefix_continuous:
                    attempt_starts[cursor_key] = attempt + 1
                continue
            if parent_missing(cand.parent):
                status, size = "free", None
            else:
                status, size = _classify_existing(job, base, manifest, cand,
                                                  deinterlace=deinterlace,
                                                  strip_metadata=strip_metadata, cache=profile_cache)
            cp = cand.with_name(job.item.path.name)
            if (status == "free" and check_disk and not strip_metadata
                    and guards_growth(job.profile, cache=profile_cache) and cp != job.item.path):
                # La source a déjà été conservée dans la sortie (anti-grossissement) : le manifeste doit
                # décrire cette copie, sinon un fichier homonyme inconnu n'est jamais pris pour « fait ».
                cp_size = None if parent_missing(cp.parent) else _regular_size(cp)
                if cp_size is not None and cp_size > 0 and cp_size == job.item.size and manifest is not None:
                    cp_verdict = _manifest_verdict(job, base, manifest, cp, cp_size,
                                                   deinterlace=deinterlace,
                                                   strip_metadata=strip_metadata, cache=profile_cache)
                    if cp_verdict == "unavailable":
                        job.state = STATE_ERROR
                        job.message = SOURCE_UNAVAILABLE_MESSAGE
                        _log.warning("%s : %s", job.item.path, job.message)
                        break
                    if cp_verdict == "done":
                        job.dest = cand
                        job.copy_dest = cp
                        job.final = cp
                        job.state = STATE_SKIPPED
                        taken.add(path_key(cand))
                        if prefix_continuous:
                            attempt_starts[cursor_key] = attempt + 1
                        chosen = True
                        break
            if status == "unavailable":
                job.state = STATE_ERROR
                job.message = SOURCE_UNAVAILABLE_MESSAGE
                _log.warning("%s : %s", job.item.path, job.message)
                break
            if status == "blocked":
                # Ne pas avancer le curseur au-delà d'un nom bloqué : un autre travail
                # pourrait le reconnaître comme « déjà converti » ou « à remplacer ».
                prefix_continuous = False
                continue
            taken.add(path_key(cand))
            job.dest = cand
            job.copy_dest = cp
            if status == "done":
                job.final = cand
                job.state = STATE_SKIPPED
            elif status == "replace":
                job.replace_existing = True
                job.replace_size = size
            if prefix_continuous:
                attempt_starts[cursor_key] = attempt + 1
            chosen = True
            break
        if not chosen and job.state != STATE_ERROR:
            job.state = STATE_ERROR
            job.message = "Aucun nom de sortie libre dans le dossier (limite de collisions atteinte)."
            _log.warning("%s : %s", job.item.path, job.message)
    return jobs


# ── Commandes ffmpeg / ffprobe ───────────────────────────────────────────────
def build_encoders_command(ffmpeg: str | Path) -> list[str]:
    return [str(ffmpeg), "-hide_banner", "-encoders"]


def build_probe_command(ffprobe: str | Path, source: str | Path) -> list[str]:
    return [str(ffprobe), *SAFE_INPUT_FLAGS, "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", input_spec(source)]


def _hardware_setup_args(profile: Profile) -> list[str]:
    """Options globales d'initialisation du backend matériel."""
    hw = hardware_kind(profile)
    if hw == "qsv":
        return ["-init_hw_device", "qsv=hw", "-filter_hw_device", "hw"]
    if hw == "vaapi":
        device = find_vaapi_device()
        return ["-vaapi_device", device] if device else []
    return []


def _hardware_filter(profile: Profile, chain: str) -> str:
    """Ajoute l'upload GPU requis par QSV et VA-API à la chaîne de filtres logicielle."""
    hw = hardware_kind(profile)
    if hw == "qsv":
        return f"{chain},format=nv12,hwupload=extra_hw_frames=64"
    if hw == "vaapi":
        return f"{chain},format=nv12,hwupload"
    return chain


VT_BPP_BASE = 0.02                 # bits par pixel et par image à qualité 0
VT_BPP_PER_QUALITY = 0.0012        # ajout par point de qualité (qualité 65 → 0,098)
VT_MIN_BITRATE = 1_000_000         # plancher : 1 Mbit/s


def videotoolbox_bitrate(quality: int | None, width: int, height: int, fps: float) -> int:
    """Débit cible VideoToolbox : la qualité 0–100 devient des bits par pixel et par image."""
    q = 65 if quality is None else max(0, min(100, quality))
    bpp = VT_BPP_BASE + VT_BPP_PER_QUALITY * q
    return max(VT_MIN_BITRATE, int(width * height * fps * bpp))


def _video_quality_args(profile: Profile, venc: str, *, still: bool, lp_ok: bool = True,
                        probe: MediaProbe | None = None) -> list[str]:
    n = profile.threads if profile.threads > 0 else 0
    threads = ["-threads", str(n)] if n else []
    if venc.endswith("_videotoolbox"):
        # VideoToolbox n'a pas de CRF : la qualité 0–100 devient un débit cible (bits par pixel).
        width = probe.width if probe and probe.width else 1920
        height = probe.height if probe and probe.height else 1080
        fps = probe.fps if probe and probe.fps else 30.0
        # -allow_sw : les petites vidéos (moins de 512 px) ne sont pas acceptées par l'encodeur matériel.
        return ["-b:v", str(videotoolbox_bitrate(profile.quality, width, height, fps)),
                "-allow_sw", "1"]
    if venc.endswith("_nvenc"):
        args = ["-rc", "vbr", "-cq", str(profile.crf), "-b:v", "0"]
        return args + (["-preset", profile.preset] if profile.preset else [])
    if venc.endswith("_qsv"):
        args = ["-global_quality", str(profile.crf)]
        return args + (["-preset", profile.preset] if profile.preset else [])
    if venc.endswith("_vaapi"):
        return ["-qp", str(profile.crf)]
    if venc.endswith("_amf"):
        # AMF n'a pas de CRF : qualité constante par QP (même plage 0–51 que le CRF H.264/H.265).
        args = ["-rc", "cqp", "-qp_i", str(profile.crf), "-qp_p", str(profile.crf)]
        return args + (["-quality", profile.preset] if profile.preset in AMF_PRESETS else [])
    if venc == "libsvtav1":
        args = ["-crf", str(profile.crf), "-preset", profile.preset]
        if still:
            args += ["-b:v", "0"]
        return args + (["-svtav1-params", f"lp={n}"] if n and lp_ok else [])    # lp = niveau de parallélisme
    if venc == "libaom-av1":
        cpu = str(min(int(profile.preset or 4), 8))
        return (["-crf", str(profile.crf), "-b:v", "0", "-cpu-used", cpu] + ([] if still else ["-row-mt", "1"])
                + (["-threads", str(n)] if n else []))
    if venc in ("libx264", "libx265"):
        return ["-crf", str(profile.crf), "-preset", profile.preset] + threads
    if venc == "libvpx-vp9":
        return ["-crf", str(profile.crf), "-b:v", "0", "-row-mt", "1",
                "-cpu-used", profile.preset or "2"] + threads
    if venc in ("mpeg4", "mpeg2video"):
        return ["-q:v", str(profile.quality)] + threads
    if venc == "libtheora":
        return ["-q:v", str(profile.quality)]
    if venc == "prores_ks":
        return ["-profile:v", profile.preset or "hq"] + threads
    if venc == "mjpeg":
        return ["-q:v", str(profile.quality)]
    if venc == "libwebp":
        return ["-quality", str(profile.quality)]
    if venc == "png":
        return ["-compression_level", profile.preset or "6"]
    if venc == "libjxl":
        return ["-distance", str(profile.quality), "-effort", profile.preset or "7"]
    if venc == "tiff":
        return ["-compression_algo", profile.preset or "deflate"]
    return []


def _flac_level_args(profile: Profile, aenc: str) -> list[str]:
    """Niveau de compression FLAC (profil audio seul ou piste FLAC d'une vidéo)."""
    if aenc != "flac":
        return []
    level = profile.audio_preset or (profile.preset if profile.kind == "audio" else "")
    return ["-compression_level", level] if level.isdigit() else []


def _audio_args(profile: Profile, aenc: str, *, plain: bool = False) -> list[str]:
    if profile.audio_copy:
        return ["-c:a", "copy"]
    args = ["-c:a", aenc]
    if profile.audio_bitrate:
        args += ["-b:a", profile.audio_bitrate]
    args += _flac_level_args(profile, aenc)                    # FLAC : « preset » = niveau de compression
    if profile.audio_filter and not plain:
        args += ["-af", profile.audio_filter]
    return args


# Messages de FFmpeg qui désignent la liste de dispositions de canaux imposée par `aformat` : une piste AAC dont
# le conteneur ne dit que le nombre de canaux (disposition « unknown ») la fait échouer, alors que le même fichier
# passe très bien sans cette liste (FFmpeg devine alors la disposition ; ordre des canaux vérifié).
CHANNEL_LAYOUT_ERRORS = ("channel layout", "error while filtering", "failed to inject frame",
                         "impossible to convert between the formats")
ENCODER_OPEN_ERRORS = ("could not open encoder", "error while opening encoder")


def _stderr_error_lines(stderr: str) -> list[str]:
    """Lignes utiles de stderr, sans les chemins de fichiers qui pourraient contenir des mots-clés."""
    lines: list[str] = []
    for raw in (stderr or "").lower().splitlines():
        line = raw.strip()
        if not line or line.startswith(("input #", "output #", "stream mapping:")):
            continue
        if "error opening input" in line:
            continue                                # erreur d'ouverture : ni filtre ni paramètre en cause
        line = re.sub(r"'[^']*'|\"[^\"]*\"", " ", line)
        line = re.sub(r"(?<![\w:/])(?:[a-z]:\\|/)[^\s'\"]*", " ", line)
        line = re.sub(r"(?<!\S)\S+\.[a-z][a-z0-9]{0,4}\b\.?", " ", line)
        line = " ".join(line.split())
        if line:
            lines.append(line)
    return lines


def needs_plain_audio(stderr: str, *, audio_only: bool = False) -> bool:
    """Vrai si l'échec ressemble à un refus de la liste de dispositions de canaux (reprise sans filtre).

    « Could not open encoder » ne compte que pour un fichier audio ou une ligne qui vise un flux audio : sur une
    vidéo, c'est le plus souvent l'encodeur vidéo (résolution refusée) et retirer le filtre audio n'y changerait rien.
    Les échos de chemins (« Input #0, ... from '/tmp/...' ») sont ignorés : un nom de fichier ne doit pas
    déclencher une reprise sans filtre.
    """
    lines = _stderr_error_lines(stderr)
    if any(marker in line for line in lines for marker in CHANNEL_LAYOUT_ERRORS):
        return True
    for line in lines:
        if any(marker in line for marker in ENCODER_OPEN_ERRORS) and (audio_only or "aost" in line
                                                                       or "audio" in line):
            return True
    return False


def svt_lp_refused(stderr: str) -> bool:
    """Vrai si stderr signale un refus du paramètre SVT-AV1 « lp » (pas un simple nom de fichier)."""
    for line in _stderr_error_lines(stderr):
        if ("svt" in line and "param" in line
                and any(marker in line for marker in ("error", "failed", "invalid", "unknown",
                                                      "not found", "unrecognized", "unsupported", "option"))):
            return True
    return False


EVEN_SCALE = "scale=trunc(iw/2)*2:trunc(ih/2)*2"
MONO_TO_STEREO = "pan=stereo|c0=c0|c1=c0"                    # duplique une voie mono sur gauche et droite
MULTICHANNEL_FILTER = "aformat=channel_layouts=7.1|5.1|quad|stereo"
#: Centre mono avec +6 dB : c0+c1 = 2 × (0.5*c0 + 0.5*c1), le niveau d'un seul côté est conservé.
MONO_CENTER = "pan=stereo|c0=c0+c1|c1=c0+c1"
#: Fondu de 20 ms autour de chaque passage réparé pour éviter un clic au raccord.
MONO_FADE_SECONDS = 0.020
#: Intervalles traités par étage du graphe : garde les expressions volume courtes et rapides.
MONO_INTERVALS_PER_STAGE = 64
#: Taille maximale du filtre mono laissé sur la ligne de commande : Windows limite la ligne entière à
#: 32 767 caractères. Au-delà, le graphe est écrit dans un fichier temporaire lu par FFmpeg.
MONO_FILTER_INLINE_LIMIT = 8000
#: Nom de la sortie du graphe écrit dans un fichier, mappée par `-map [az_mono]`.
MONO_SCRIPT_OUTPUT = "az_mono"
#: Options FFmpeg qui lisent un graphe de filtre depuis un fichier : `-/filter_complex` (FFmpeg 7.2+ et 9),
#: `-filter_complex_script` (FFmpeg 6 et 7, retirée dans FFmpeg 9). Le support est testé à l'exécution.
FILTER_SCRIPT_OPTIONS: tuple[str, ...] = ("-/filter_complex", "-filter_complex_script")


def _mono_fade_mask(start: float, end: float) -> str:
    """Expression qui vaut 1 sur [start, end] et rejoint 0 en 20 ms avant et après."""
    fade = f"{MONO_FADE_SECONDS:.3f}"
    low = f"{start - MONO_FADE_SECONDS:.3f}"
    high = f"{end + MONO_FADE_SECONDS:.3f}"
    rise = f"(t+{low[1:]})" if low.startswith("-") else f"(t-{low})"
    return f"clip({rise}/{fade},0,1)*clip(({high}-t)/{fade},0,1)"


def clean_mono_intervals(intervals: object) -> list[tuple[float, float]]:
    """Intervalles exploitables : paires finies, début ≥ 0, fin > début, triés et fusionnés.

    Toute valeur non numérique ou non finie est écartée sans exception. Deux passages séparés par moins
    de deux fondus (40 ms) sont fusionnés pour que les fondus ne se chevauchent pas.
    """
    if not isinstance(intervals, (list, tuple)):
        return []
    clean: list[tuple[float, float]] = []
    for pair in intervals:
        try:
            start, end = float(pair[0]), float(pair[1])
        except (TypeError, ValueError, OverflowError, IndexError, KeyError):
            continue
        if not (math.isfinite(start) and math.isfinite(end)):
            continue
        start = max(0.0, start)
        if end <= start:
            continue
        clean.append((start, end))
    clean.sort()
    merged: list[tuple[float, float]] = []
    for start, end in clean:
        if merged and start <= merged[-1][1] + 2 * MONO_FADE_SECONDS:
            if end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return merged


def mono_repair_filter(intervals: Sequence[tuple[float, float]], *, layout: bool = True) -> str:
    """Graphe audio qui recentre en mono les passages sur un côté et laisse le reste en stéréo.

    Deux branches partent de la piste stéréo : l'originale, atténuée sur les intervalles repérés, et
    la version centrée `c0+c1` sur les deux voies, activée seulement sur ces intervalles. `c0+c1`
    vaut 2 × (0.5*c0 + 0.5*c1) : le downmix mono garde le niveau d'origine du côté qui porte le son.
    Le fondu de 20 ms évite les clics aux frontières ; `amix` sans normalisation additionne les deux
    branches, et le reste de la piste garde sa stéréo. Les trames de 128 échantillons rendent les
    transitions précises. `layout=False` retire le `aformat` final (reprise sans filtre de canaux pour
    une source dont la disposition est inconnue) : `pan=stereo` fixe déjà la disposition en sortie.
    """
    merged = clean_mono_intervals(intervals)
    if not merged:
        return "anull"
    parts: list[str] = []
    input_label = ""
    blocks = [merged[i:i + MONO_INTERVALS_PER_STAGE]
              for i in range(0, len(merged), MONO_INTERVALS_PER_STAGE)]
    for index, block in enumerate(blocks):
        mask = "clip(" + "+".join(_mono_fade_mask(start, end) for start, end in block) + ",0,1)"
        tag = f"s{index}"
        orig_in, center_in, orig, center = (f"{tag}_{name}" for name in
                                            ("orig_in", "center_in", "orig", "center"))
        output_label = f"[az_mono_{index}]" if index < len(blocks) - 1 else ""
        if index == 0:
            parts.append(f"asetnsamples=n=128:p=0,asplit=2[{orig_in}][{center_in}]")
        else:
            parts.append(f"{input_label}asplit=2[{orig_in}][{center_in}]")
        parts.append(f"[{orig_in}]volume=volume='1-({mask})':eval=frame[{orig}]")
        parts.append(f"[{center_in}]{MONO_CENTER},volume=volume='({mask})':eval=frame[{center}]")
        parts.append(f"[{orig}][{center}]amix=inputs=2:normalize=0:duration=first:dropout_transition=0"
                     f"{output_label}")
        input_label = output_label
    if layout:
        parts[-1] += ",aformat=channel_layouts=stereo"
    return ";".join(parts)


def mono_filter_graph(intervals: Sequence[tuple[float, float]], audio_index: int, *,
                      layout: bool = True) -> str:
    """Graphe complet à écrire dans un fichier : `[0:<index>]…[az_mono]`."""
    chain = mono_repair_filter(intervals, layout=layout)
    return f"[0:{int(audio_index)}]{chain}[{MONO_SCRIPT_OUTPUT}]"


def build_filter_script_probe_command(ffmpeg: str | Path, option: str, script: str | Path) -> list[str]:
    """Commande minuscule qui vérifie que ce FFmpeg lit un graphe depuis `script` avec `option`."""
    return [str(ffmpeg), "-hide_banner", "-loglevel", "error", "-nostdin",
            "-f", "lavfi", "-i", "anullsrc=r=8000:cl=stereo:d=0.05",
            option, str(script), "-map", "[a]", "-f", "null", "-"]


def _probed_audio_args(profile: Profile, aenc: str, audio: list[dict], *, plain: bool = False,
                       mono_filter: str | None = None,
                       mono_script: tuple[str, Path | str] | None = None) -> list[str]:
    """Pistes décodables mappées explicitement ; Opus copié ; mono des sorties WebM → stéréo.

    Les sorties WebM ne doivent jamais conserver une piste mono : chaque piste mono est
    dupliquée sur les deux voies, même lorsqu'une copie Opus serait normalement possible.
    `mono_filter` (piste unique à 2 canaux) force le ré-encodage audio avec ce filtre.
    `mono_script` (option, chemin) fait lire ce graphe depuis un fichier (`-map [az_mono]`), pour ne pas
    dépasser la taille maximale de la ligne de commande.
    """
    if not audio:
        return []
    args: list[str] = []
    for s in audio:
        args += ["-map", f"0:{s['index']}"]
    if profile.audio_copy:
        return args + ["-c:a", "copy"]                 # piste d'origine gardée telle quelle
    encode_args = ["-c:a", aenc]
    if profile.audio_bitrate:
        encode_args += ["-b:a", profile.audio_bitrate]
    encode_args += _flac_level_args(profile, aenc)
    if mono_filter and len(audio) == 1 and int(audio[0].get("channels") or 0) == 2:
        if mono_script is not None:
            option, script = mono_script
            return [option, str(script), "-map", f"[{MONO_SCRIPT_OUTPUT}]", *encode_args]
        return args + encode_args + ["-af", mono_filter]
    webm = profile.out_ext.lower() == ".webm"
    mono = [i for i, s in enumerate(audio) if int(s.get("channels") or 0) == 1]
    if webm and mono and len(mono) < len(audio):
        # Pistes mixtes : seules les mono sont ré-encodées, les autres gardent leur copie.
        for i, s in enumerate(audio):
            channels = int(s.get("channels") or 0)
            if channels == 1:
                args += [f"-c:a:{i}", aenc]
                if profile.audio_bitrate:
                    args += [f"-b:a:{i}", profile.audio_bitrate]
                args += [f"-filter:a:{i}", MONO_TO_STEREO]
            elif aenc == "libopus" and str(s.get("codec_name")) == "opus":
                args += [f"-c:a:{i}", "copy"]
            else:
                args += [f"-c:a:{i}", aenc]
                if profile.audio_bitrate:
                    args += [f"-b:a:{i}", profile.audio_bitrate]
                chain = MULTICHANNEL_FILTER if aenc == "libopus" and channels >= 2 \
                    else profile.audio_filter
                if chain and not plain:
                    args += [f"-filter:a:{i}", chain]
        return args
    if (aenc == "libopus" and all(str(s.get("codec_name")) == "opus" for s in audio)
            and not (webm and mono)):
        return args + ["-c:a", "copy"]
    args += encode_args
    channels = max((int(s.get("channels") or 0) for s in audio), default=0)
    if webm and mono:
        args += ["-af", MONO_TO_STEREO]
    elif aenc == "libopus" and channels == 1:
        args += ["-af", MONO_TO_STEREO]
    elif aenc == "libopus" and channels >= 2:
        if not plain:
            args += ["-af", MULTICHANNEL_FILTER]
    elif profile.audio_filter and not plain:
        args += ["-af", profile.audio_filter]
    return args


# Codecs que chaque conteneur accepte en copie de flux. Hors de ces listes, FFmpeg refuse le fichier
# ou l'écrit avec une étiquette trompeuse (MPEG-2 dans MP4 → `mp4v`, PCM dans MP4 → `ipcm`, Vorbis
# dans MP4 → `mp4a`) : mieux vaut refuser avant l'encodage que publier un fichier illisible ailleurs.
COPY_VIDEO_CODECS: dict[str, frozenset[str]] = {
    ".mp4": frozenset({"h264", "hevc", "av1", "vp9", "mpeg4"}),
    ".mov": frozenset({"h264", "hevc", "mpeg4", "prores", "mjpeg", "dvvideo", "mpeg2video"}),
    ".webm": frozenset({"vp8", "vp9", "av1"}),
}
COPY_AUDIO_CODECS: dict[str, frozenset[str]] = {
    ".mp4": frozenset({"aac", "mp3", "ac3", "eac3", "alac", "flac", "opus", "dts"}),
    ".mov": frozenset({"aac", "mp3", "mp2", "ac3", "eac3", "alac", "dts"}),
    ".webm": frozenset({"opus", "vorbis"}),
}


def copy_incompatibility(profile: Profile, probe: MediaProbe) -> str | None:
    """Motif si le conteneur de sortie refuse en copie un flux d'origine, sinon None.

    Contrôle préalable à FFmpeg : un conteneur peut refuser un codec ou, pire, l'accepter avec une
    étiquette fausse (voir ``COPY_VIDEO_CODECS``). Le flux audio n'est contrôlé que s'il est copié
    (``audio_copy``) ; en PCM, seul MOV est accepté (``pcm_*``).
    """
    if profile.kind != "video" or not (profile.video_copy or profile.audio_copy):
        return None
    ext = profile.out_ext.lower()
    name = ext.lstrip(".").upper()
    if profile.video_copy:
        allowed = COPY_VIDEO_CODECS.get(ext)
        codec = (probe.video_codec or "").lower()
        if allowed is not None and codec and codec not in allowed:
            return (f"La vidéo {codec} ne peut pas être copiée dans un conteneur {name} : "
                    "choisissez Original (MKV) ou un profil qui réencode la vidéo.")
    if profile.audio_copy:
        allowed_audio = COPY_AUDIO_CODECS.get(ext)
        if allowed_audio is not None:
            for track in probe.audio:
                codec = str(track.get("codec_name") or "").lower()
                if not codec or codec in allowed_audio:
                    continue
                if ext == ".mov" and codec.startswith("pcm_"):
                    continue
                return (f"L'audio {codec} ne peut pas être copié dans un conteneur {name} : "
                        "choisissez un autre codec audio, ou Original (MKV).")
    return None


def _probed_video_filter_args(profile: Profile, probe: MediaProbe, hdr_filter: str | None, *,
                              deinterlace: bool = True) -> list[str]:
    """Filtre et étiquettes de couleur ; HDR : tone-mapping vers SDR (« T ») ou 10 bits natif (« H », AV1 logiciel)."""
    even = EVEN_SCALE if profile.even_dims else None
    pre = deinterlace_prefix(probe, deinterlace)
    if probe.hdr_trc and profile.kind == "video":
        if profile.hdr_mode == "H" and family(profile) == "av1" and not hardware_kind(profile):
            vf = pre + (even or "null")
            return ["-vf", vf, "-pix_fmt", "yuv420p10le", "-color_primaries", "bt2020",
                    "-color_trc", probe.hdr_trc, "-colorspace", "bt2020nc"]
        from azimut.modules.convert.probe import hdr_to_sdr_filter
        chain = hdr_filter or hdr_to_sdr_filter(probe.hdr_trc, None)
        chain = f"{even},{chain}" if even else chain
        return ["-vf", _hardware_filter(profile, pre + chain),
                "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709"]
    chain = EVEN_VF if profile.even_dims else "format=yuv420p"
    return ["-vf", _hardware_filter(profile, pre + chain)]


def build_command(profile: Profile, source: Path, output: Path | str, *, ffmpeg: str | Path = "ffmpeg",
                  strip_metadata: bool = False,
                  encoders: Collection[str] | None = None, probe: MediaProbe | None = None,
                  attempt: int = 0, hdr_filter: str | None = None, creation_time: str | None = None,
                  lp_ok: bool = True, first_audio_only: bool = False, plain_audio: bool = False,
                  deinterlace: bool = True,
                  mono_intervals: Sequence[tuple[float, float]] | None = None,
                  mono_script_path: str | Path | None = None,
                  mono_script_option: str = FILTER_SCRIPT_OPTIONS[0]) -> list[str]:
    """Commande ffmpeg complète (progression sur stdout). `output` est normalement part_path(dest).

    Sans `probe` : comportement historique (`-map 0:a?`, `-sn`). Avec `probe` (sonde ffprobe) : pistes audio
    décodables mappées une à une, sous-titres texte conservés, HDR géré. `attempt` choisit les options de
    lecture pour les sources abîmées (0 = normale) ; `first_audio_only` : repli sur la première piste audio ;
    `plain_audio` : sans liste de dispositions de canaux (`aformat`), pour les pistes dont la disposition est inconnue.
    `mono_intervals` : passages où le son n'est que d'un côté ; ils sont recentrés en mono, le reste
    de la piste unique stéréo garde sa stéréo. `mono_script_path` (graphe déjà écrit par l'appelant) fait
    lire le filtre mono depuis ce fichier au lieu de `-af` ; `mono_script_option` choisit la syntaxe que
    ce FFmpeg accepte (`-/filter_complex` ou `-filter_complex_script`).
    """
    if profile.id == "image_heic":
        raise ValueError("HEIC est encodé par Pillow, pas par FFmpeg")
    venc = pick_encoder(profile.video_encoders, encoders)
    aenc = pick_encoder(profile.audio_encoders, encoders)
    cmd = [str(ffmpeg), "-y", "-hide_banner", "-loglevel", "error", "-nostdin",
           *_hardware_setup_args(profile), *input_flags(attempt, source), "-i", input_spec(source)]
    if profile.kind == "image":
        # -update 1 : sans lui, un dossier « lot%03d » du chemin est lu comme un motif de séquence.
        cmd += ["-map", "0:v:0", "-frames:v", "1", "-update", "1"]
        if profile.even_dims:
            cmd += ["-vf", EVEN_VF]
        cmd += ["-c:v", venc, *_video_quality_args(profile, venc, still=True, lp_ok=lp_ok)]
    elif profile.kind == "video" and probe is None:
        cmd += ["-map", "0:V:0", "-map", "0:a?"]
        if profile.video_copy:
            cmd += ["-c:v", "copy"]
        else:
            chain = deinterlace_prefix(None, deinterlace) + (EVEN_VF if profile.even_dims else "format=yuv420p")
            cmd += ["-vf", _hardware_filter(profile, chain), "-c:v", venc,
                    *_video_quality_args(profile, venc, still=False, lp_ok=lp_ok, probe=probe)]
        cmd += [*_audio_args(profile, aenc, plain=plain_audio), "-sn", "-dn"]
    elif profile.kind == "video":
        audio = probe.audio[:1] if first_audio_only else probe.audio
        cmd += ["-map", "0:V:0"]
        if profile.video_copy:
            cmd += ["-c:v", "copy"]                    # flux vidéo d'origine : ni filtre, ni qualité, ni HDR
            if (profile.out_ext.lower() in (".mp4", ".mov") and probe.video_codec in ("hevc", "h265")
                    and "-tag:v" not in profile.extra_out):
                cmd += ["-tag:v", "hvc1"]              # HEVC copié dans MP4/MOV : étiquette Apple (QuickTime)
        else:
            cmd += [*_probed_video_filter_args(profile, probe, hdr_filter, deinterlace=deinterlace), "-c:v", venc,
                    *_video_quality_args(profile, venc, still=False, lp_ok=lp_ok, probe=probe)]
        mono_filter = None
        mono_script = None
        mono_clean = clean_mono_intervals(mono_intervals) if mono_intervals is not None else []
        if (not profile.audio_copy and mono_clean and len(audio) == 1
                and int(audio[0].get("channels") or 0) == 2):
            mono_filter = mono_repair_filter(mono_clean, layout=not plain_audio)
            if mono_script_path is not None:
                option = (mono_script_option if mono_script_option in FILTER_SCRIPT_OPTIONS
                          else FILTER_SCRIPT_OPTIONS[0])
                mono_script = (option, mono_script_path)
        cmd += _probed_audio_args(profile, aenc, audio, plain=plain_audio, mono_filter=mono_filter,
                                  mono_script=mono_script)
        if mono_script is not None and not strip_metadata:
            # Flux filtré mappé par étiquette : ses balises source (langue, titre) ne suivent pas seules.
            # `0:s:<index>` vise la piste décodable choisie, même si une piste illisible la précède.
            cmd += ["-map_metadata:s:a:0", f"0:s:{int(audio[0]['index'])}"]
        if probe.subs and profile.sub_codec and not strip_metadata:
            for s in probe.subs:
                cmd += ["-map", f"0:{s['index']}"]
            if profile.sub_codec == "copy" and profile.out_ext.lower() == ".mkv":
                # Matroska n'accueille pas mov_text : le convertir, sinon tout le fichier échoue (CVT-02).
                for n, s in enumerate(probe.subs):
                    codec = str(s.get("codec_name") or "")
                    cmd += [f"-c:s:{n}", "copy" if codec in MATROSKA_TEXT_SUBS else "srt"]
            else:
                cmd += ["-c:s", profile.sub_codec]
        else:
            cmd += ["-sn"]
        cmd += ["-dn"]
    else:
        # Mapper les index réellement décodables (probe.audio), pas `0:a` : une piste annoncée mais
        # indécodable ferait échouer tout le fichier, alors que le journal dit qu'elle est ignorée.
        if probe is not None and probe.audio:
            tracks = probe.audio if profile.out_ext.lower() in MULTI_AUDIO_EXTS else probe.audio[:1]
            maps = [f"0:{s['index']}" for s in tracks]
        else:
            maps = ["0:a" if profile.out_ext.lower() in MULTI_AUDIO_EXTS else "0:a:0"]
        cmd += ["-vn", "-sn", "-dn"]
        for m in maps:
            cmd += ["-map", m]
        cmd += _audio_args(profile, aenc, plain=plain_audio)
    cmd += ["-map_metadata", "-1" if strip_metadata else "0"]
    if creation_time and not strip_metadata:
        cmd += ["-metadata", f"creation_time={creation_time}"]
    cmd += [*profile.extra_out, "-progress", "pipe:1", "-nostats", str(output)]
    return cmd


def build_media_probe_command(ffprobe: str | Path, source: str | Path) -> list[str]:
    return probe_cmd(ffprobe, source)


# ── Lecture des sorties ──────────────────────────────────────────────────────
def parse_duration(text: str) -> float | None:
    """Durée en secondes depuis la sortie de ffprobe, ou None."""
    from math import isfinite
    for line in (text or "").splitlines():
        try:
            d = float(line.strip())
        except (TypeError, ValueError, OverflowError):
            continue
        return d if isfinite(d) and d > 0 else None
    return None


def parse_progress_line(line: str, duration: float | None) -> int | None:
    """Pourcentage (0–100) depuis une ligne `-progress pipe:1`. out_time_ms est en réalité en microsecondes."""
    line = line.strip()
    if line == "progress=end":
        return 100
    for prefix in ("out_time_us=", "out_time_ms="):
        if line.startswith(prefix):
            try:
                us = int(line.split("=", 1)[1])
            except ValueError:
                return None
            if us < 0 or not duration or duration <= 0:
                return None
            return max(0, min(99, int(us / 1_000_000 / duration * 100)))
    return None


def grew(size_in: int, size_out: int) -> bool:
    """Vrai si le résultat est plus gros que la source (anti-grossissement)."""
    return size_in > 0 and size_out > size_in


def guards_growth(profile: Profile, *, cache: dict | None = None) -> bool:
    """Anti-grossissement actif, sauf pour un JPEG XL sans perte (distance 0).

    Un JPEG XL à distance 0 garde l'image sans perte : son fichier peut être plus gros que la source,
    comme pour PNG ou ProRes. Le garde ne doit pas annuler ce choix explicite.
    """
    key = ("guards_growth", profile)
    if cache is not None and key in cache:
        return cache[key]
    result = profile.guard_growth and not (family(profile) == "jxl" and profile.quality == 0)
    if cache is not None:
        cache[key] = result
    return result


def classify_failure(stderr: str, ext: str) -> str:
    """État à donner à un échec ffmpeg : encodeur manquant, format non pris en charge ou erreur."""
    low = (stderr or "").lower()
    if "unknown encoder" in low or "encoder not found" in low:
        return STATE_NO_ENCODER
    if ext.lower() in (".heic", ".heif"):
        return STATE_UNSUPPORTED
    if any(k in low for k in ("invalid data found when processing input", "no decoder", "decoder not found",
                              "unknown decoder", "unsupported codec", "could not find codec parameters")):
        return STATE_UNSUPPORTED
    return STATE_ERROR


_ADDR_RE = re.compile(r"0x[0-9a-fA-F]+")


def stderr_digest(text: str, limit: int = 700) -> str:
    """Résumé lisible d'une sortie d'erreur FFmpeg : début ET fin, lignes répétées regroupées.

    FFmpeg écrit la cause réelle d'un échec dans les premières lignes (décodeur, démuxeur) et sa conclusion
    dans les dernières. Ne garder que la fin cachait la cause : on garde donc les deux extrémités. Les adresses mémoire (« 0x55a47b2aa700 ») varient d'un appel à l'autre et rendaient les
    répétitions invisibles : elles sont neutralisées avant le regroupement.
    """
    if limit <= 0:
        return ""
    lines: list[str] = []
    counts: list[int] = []
    for raw in (text or "").splitlines():
        line = _ADDR_RE.sub("0x…", raw.strip())
        if not line:
            continue
        if lines and lines[-1] == line:
            counts[-1] += 1
        else:
            lines.append(line)
            counts.append(1)
    merged = [f"{ln} (×{n})" if n > 1 else ln for ln, n in zip(lines, counts, strict=True)]
    max_line = max(1, limit // 3)
    merged = [ln if len(ln) <= max_line else ln[:max_line - 1] + "…" for ln in merged]
    out = " | ".join(merged)
    if len(out) <= limit:
        return out
    if len(merged) == 1:
        return merged[0][:limit]
    sep = " | "
    placeholder = f"[… {len(merged)} ligne(s) omise(s) …]"

    def assemble(first: list[str], last: list[str], middle: str | None) -> str:
        parts = [*first]
        if middle is not None:
            parts.append(middle)
        parts.extend(last)
        return sep.join(parts)

    head = [merged[0]]
    tail = [merged[-1]]
    head_idx = 1
    while head_idx < len(merged) - 1:
        candidate = [*head, merged[head_idx]]
        if len(assemble(candidate, tail, placeholder)) > limit:
            break
        head = candidate
        head_idx += 1
    tail_idx = len(merged) - 2
    while tail_idx >= head_idx:
        candidate = [merged[tail_idx], *tail]
        if len(assemble(head, candidate, placeholder)) > limit:
            break
        tail = candidate
        tail_idx -= 1
    omitted = len(merged) - len(head) - len(tail)
    middle = f"[… {omitted} ligne(s) omise(s) …]" if omitted > 0 else None
    out = assemble(head, tail, middle)
    if len(out) <= limit:
        return out
    # Limite minuscule : garder au moins un début et une fin, bornés.
    tail_part = merged[-1][-(limit // 4):] if limit >= 4 else ""
    head_part = merged[0][:max(0, limit - len(tail_part) - 1)]
    return (head_part + "…" + tail_part)[:limit]


NO_FRAME_MARKERS = ("could not open encoder before eof", "nothing was written into output file",
                    "received no packets", "output file is empty")
# Refus d'en-tête par le muxeur : inutile de relancer la même commande, le conteneur n'accepte pas le flux.
CONTAINER_REFUSAL_MARKERS = ("could not find tag for codec", "codec not currently supported in container",
                             "only vp8 or vp9 or av1 video", "unsupported audio codec",
                             "unsupported codec id in stream")


def container_refusal(stderr: str) -> bool:
    """Vrai si FFmpeg refuse un flux parce que le conteneur de sortie ne l'accepte pas."""
    low = (stderr or "").lower()
    return any(k in low for k in CONTAINER_REFUSAL_MARKERS)


def failure_hint(stderr: str) -> str | None:
    """Explication en clair d'un échec FFmpeg courant, ou None si la cause n'est pas reconnue."""
    low = (stderr or "").lower()
    if container_refusal(stderr):
        # Testé avant « nothing was written » : un refus d'en-tête produit aussi cette ligne finale.
        return ("Le conteneur de sortie n'accepte pas cette piste : choisissez un autre codec audio, ou un "
                "profil vidéo au conteneur plus souple (MKV).")
    if any(k in low for k in NO_FRAME_MARKERS):
        return ("FFmpeg n'a reçu aucun échantillon décodé de ce fichier : il est vide, tronqué, ou son codec "
                "n'est pas décodé par ce FFmpeg. Vérifiez qu'il se lit ailleurs ; sinon conservez l'original.")
    if "decode error rate" in low or "error while decoding" in low:
        return "La source est endommagée (erreurs de décodage) : la conversion n'est pas fiable."
    if "no space left" in low:
        return "Disque plein : libérez de la place dans le dossier de sortie."
    if "permission denied" in low:
        return "Accès refusé : vérifiez les droits du dossier de sortie ou de la source."
    return None
