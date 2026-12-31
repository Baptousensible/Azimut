"""Logique pure d'Azimut Takeout (sans Qt) : JSON compagnons de Google Photos, appariement, modifications.

Un export Google Takeout contient, à côté de chaque média, un fichier JSON (« photo.jpg.json » ou
« photo.jpg.supplemental-metadata.json », parfois tronqué) avec la date de prise de vue (``photoTakenTime``,
en UTC) et la position (``geoData``). Ce module apparie médias et JSON, puis prépare les modifications
ExifTool à écrire (réutilise les types d'Azimut Tags).
"""
from __future__ import annotations

import bisect
import json
from concurrent.futures import ThreadPoolExecutor
import math
import os
import re
import shutil
import stat
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable, Sequence

from PySide6.QtCore import QCoreApplication

from azimut.core.fsutil import iter_files, path_key
from azimut.modules.tags import api as tags

UNDO_COLLECTION = tags.TAKEOUT_UNDO_COLLECTION

IMAGE_EXTS = frozenset({
    ".jpg", ".jpeg", ".png", ".gif", ".tif", ".tiff", ".bmp", ".webp", ".heic", ".heif", ".avif", ".jxl",
    ".dng", ".nef", ".cr2", ".cr3", ".arw", ".orf", ".raf", ".rw2", ".pef", ".srw",
})
VIDEO_EXTS = frozenset({
    ".mp4", ".mov", ".m4v", ".3gp", ".3g2", ".avi", ".mkv", ".webm", ".mts", ".m2ts", ".mpg", ".mpeg",
    ".wmv", ".flv",
})
MEDIA_EXTS = IMAGE_EXTS | VIDEO_EXTS
RAW_EXTENSIONS = frozenset({".dng", ".nef", ".cr2", ".cr3", ".arw", ".orf", ".raf", ".rw2", ".pef", ".srw"})
MAX_SIDECAR_BYTES = 8 * 1024 * 1024       # un JSON Takeout normal fait quelques Kio ; au-delà : illisible
MAX_TITLE_CHARS = 1024                    # un titre plus long est une entrée hostile : ne pas le retenir

# États du tableau
STATE_READY = "Prêt"
STATE_NO_JSON = "Sans JSON"
STATE_NO_DATA = "JSON sans date ni GPS"
STATE_ILLEGIBLE = "JSON illisible"
STATE_DONE = "Mis à jour"
STATE_UNCHANGED = "Déjà renseigné"
STATE_MTIME_ONLY = "Date du fichier seule"
STATE_ERROR = "Erreur"
STATE_TAGS = {STATE_READY: "info", STATE_NO_JSON: "warn", STATE_NO_DATA: "warn", STATE_ILLEGIBLE: "err",
              STATE_DONE: "ok", STATE_UNCHANGED: "neutre", STATE_MTIME_ONLY: "ok", STATE_ERROR: "err"}

TZ_LOCAL, TZ_UTC = "local", "utc"
_OFFSET_TAGS = ("OffsetTime", "OffsetTimeOriginal", "OffsetTimeDigitized")

_EDITED_RE = re.compile(r"-(?:edited|modifié|modifie|bearbeitet|editado|modificato|bewerkt)$", re.I)
_DUP_RE = re.compile(r"^(?P<base>.*?)(?P<dup>\(\d+\))$")
_CONVERTED_RE = re.compile(r"^(?P<base>.+)_(?P<ext>[A-Za-z0-9]{2,5})$")
_SUPP = ".supplemental-metadata"
_MIN_TRUNCATED_TITLE = 30        # un titre tronqué par Google est long ; évite les faux appariements courts


def state_tag(state: str) -> str:
    return STATE_TAGS.get(state, "neutre")


def is_media(path: Path | str) -> bool:
    return Path(path).suffix.lower() in MEDIA_EXTS


def is_raw(path: Path | str) -> bool:
    return Path(path).suffix.lower() in RAW_EXTENSIONS


# ── JSON compagnon ───────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Sidecar:
    path: Path
    title: str = ""
    taken: datetime | None = None          # aware, UTC
    lat: float | None = None
    lon: float | None = None
    alt: float | None = None

    @property
    def has_gps(self) -> bool:
        return self.lat is not None and self.lon is not None


def _timestamp(block: object) -> datetime | None:
    if not isinstance(block, dict):
        return None
    try:
        ts = int(float(block.get("timestamp")))                # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    # Google peut fournir un timestamp négatif (photo scannée avant 1970) ; seul 0 est le marqueur « inconnu ».
    if ts == 0:
        return None
    try:
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    if dt.year < 1000:                                 # date EXIF à quatre chiffres, sinon invalide
        return None
    if dt > datetime.now(timezone.utc) + timedelta(days=2):
        return None                                    # date future aberrante (ex. an 9999)
    return dt


def _gps(block: object) -> tuple[float, float, float | None] | None:
    if not isinstance(block, dict):
        return None
    try:
        lat, lon = float(block.get("latitude")), float(block.get("longitude"))       # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    if not (math.isfinite(lat) and math.isfinite(lon)):
        return None
    if lat == 0.0 and lon == 0.0:                       # Google écrit 0,0 quand la position est inconnue
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    try:
        alt: float | None = float(block.get("altitude"))                              # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        alt = None
    if alt is not None and (not math.isfinite(alt) or not -12000.0 <= alt <= 100000.0):
        alt = None                                      # altitude aberrante : ignorer sans perdre la date
    return lat, lon, alt


def parse_sidecar(data: object, path: Path) -> Sidecar | None:
    """Sidecar d'après le contenu JSON ; None si le document n'est pas un JSON Google Photos."""
    if not isinstance(data, dict):
        return None
    taken = _timestamp(data.get("photoTakenTime")) or _timestamp(data.get("creationTime"))
    gps = _gps(data.get("geoData")) or _gps(data.get("geoDataExif"))
    title = data.get("title")
    if not isinstance(title, str) or len(title) > MAX_TITLE_CHARS:
        title = ""
    return Sidecar(path=path, title=title, taken=taken,
                   lat=gps[0] if gps else None, lon=gps[1] if gps else None, alt=gps[2] if gps else None)


def load_sidecar(path: Path) -> Sidecar | None:
    # Ouverture non bloquante et sans suivre de lien, puis contrôle sur le descripteur
    # réellement ouvert : le fichier ne peut pas être remplacé entre le contrôle et la
    # lecture par un FIFO (blocage) ou un lien détourné (REV-S3).
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    flags = (os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0)
             | getattr(os, "O_BINARY", 0))
    fd = -1
    try:
        if not nofollow:
            # Windows ne connaît pas O_NOFOLLOW : refuser soi-même liens et fichiers spéciaux.
            before = os.lstat(path)
            if not stat.S_ISREG(before.st_mode):
                return None
        fd = os.open(path, flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        if not nofollow:
            # Le chemin n'a pas été remplacé par un lien entre le contrôle et l'ouverture.
            after = os.lstat(path)
            if not stat.S_ISREG(after.st_mode):
                return None
            if (after.st_ino and st.st_ino
                    and (after.st_dev, after.st_ino) != (st.st_dev, st.st_ino)):
                return None
        if st.st_size > MAX_SIDECAR_BYTES:
            return None
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read(MAX_SIDECAR_BYTES + 1)
        if len(raw) > MAX_SIDECAR_BYTES:
            return None
        return parse_sidecar(json.loads(raw.decode("utf-8-sig")), path)
    except (OSError, ValueError, UnicodeError, RecursionError):  # JSON trop imbriqué : illisible
        return None
    finally:
        if fd >= 0:
            os.close(fd)


# ── Appariement ──────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class _JsonName:
    path: Path
    title: str          # nom du média d'origine (éventuellement tronqué)
    dup: str            # « (1) » ou ""


def _json_name(path: Path) -> _JsonName | None:
    name = path.name
    if not name.lower().endswith(".json"):
        return None
    stem = name[:-5]
    dup = ""
    m = re.search(r"(\(\d+\))$", stem)
    if m:
        dup, stem = m.group(1), stem[:m.start()]
    # suffixe « .supplemental-metadata » complet ou tronqué par Google
    m = re.search(r"\.(s[a-z\-]*)$", stem, re.I)
    if m and _SUPP[1:].lower().startswith(m.group(1).lower()):
        stem = stem[:m.start()]
    if not stem:
        return None
    return _JsonName(path, stem, dup)


def _nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def name_key(text: str) -> str:
    """Clé de comparaison d'un nom : Unicode NFC puis minuscules (AZ-C10).

    Un « é » s'écrit en un caractère (NFC, Google Takeout, Windows) ou en deux, « e » + accent combinant (NFD,
    HFS+ et certains outils d'extraction sous macOS et Linux). Deux fichiers qui s'affichent à l'identique
    peuvent donc porter des noms différents octet pour octet : sans normalisation, le JSON d'une photo « été.jpg »
    n'était pas trouvé.
    """
    return _nfc(text).lower()


class DirIndex:
    """JSON d'un dossier, indexés par titre (nom d'origine) et par « radical » (titre sans extension)."""

    def __init__(self, folder: Path, names: Iterable[str] | None = None,
                 media_names: Iterable[str] | None = None) -> None:
        self.by_title: dict[str, list[_JsonName]] = {}
        self.by_stem: dict[str, list[_JsonName]] = {}
        # Index sensibles à la casse : sur un FS POSIX, « Photo.jpg » et « photo.jpg » sont deux fichiers distincts.
        self.by_title_exact: dict[str, list[_JsonName]] = {}
        self.by_stem_exact: dict[str, list[_JsonName]] = {}
        self.used: set[Path] = set()
        self._uncertain: set[Path] = set()
        self._content_titles: dict[Path, str] = {}
        if names is None:
            listing = _listdir(folder)                      # un seul parcours : JSON et médias du dossier
            entries = [n for n in listing if n.lower().endswith(".json")]
            media_names = [n for n in listing if is_media(n)]
        else:
            entries = names
        self._media_names = {_nfc(n) for n in (media_names or ())}
        self._media_keys = {name_key(n) for n in (media_names or ())}
        # Propriétaires exacts (casse sensible) pour chaque clé de titre, de radical et de préfixe.
        self._exact_titles: dict[tuple[str, str], set[str]] = {}
        self._exact_stems: dict[tuple[str, str], set[str]] = {}
        candidate_titles: list[tuple[str, str]] = []
        for media_name in self._media_names:
            for title, dup in candidates(media_name):
                normalized = _nfc(title)
                self._exact_titles.setdefault((normalized, dup), set()).add(media_name)
                candidate_titles.append((normalized, media_name))
            for base, dup in _stem_variants(Path(media_name).stem):
                self._exact_stems.setdefault((_nfc(base), dup), set()).add(media_name)
        # Titres candidats triés (titre normalisé, propriétaire) : la recherche de préfixe
        # tronqué se fait en O(log n) au lieu de parcourir tous les médias pour chaque JSON (REV-P1).
        self._candidate_titles: list[tuple[str, str]] = sorted(candidate_titles)
        self._sidecars: dict[Path, Sidecar | None] = {}
        self._all_jsons: set[Path] = set()
        for n in entries:
            jn = _json_name(folder / n)
            if jn is None:
                continue
            self._all_jsons.add(jn.path)
            self.by_title.setdefault(name_key(jn.title), []).append(jn)
            self.by_stem.setdefault(name_key(Path(jn.title).stem), []).append(jn)
            self.by_title_exact.setdefault(_nfc(jn.title), []).append(jn)
            self.by_stem_exact.setdefault(_nfc(Path(jn.title).stem), []).append(jn)
        # Longueurs de préfixes réellement présentes : évite d'essayer toutes les longueurs.
        self._title_cuts = tuple(sorted(
            {len(key) for key in self.by_title if len(key) >= _MIN_TRUNCATED_TITLE}, reverse=True))

    def _pick(self, exact_index: dict[str, list[_JsonName]], folded_index: dict[str, list[_JsonName]],
              exact_key: str, folded_key: str, dup: str, media_name: str,
              *, truncated: bool = False) -> Path | None:
        """Meilleur JSON : casse exacte d'abord, repli insensible à la casse seulement s'il est sûr."""
        exact = {jn.path for jn in exact_index.get(exact_key, ()) if jn.dup == dup}
        if len(exact) == 1:
            return next(iter(exact))
        if len(exact) > 1:
            return None
        found = {jn.path: jn for jn in folded_index.get(folded_key, ()) if jn.dup == dup}
        if len(found) != 1:
            return None
        jn = next(iter(found.values()))
        if self._belongs_to_exact_sibling(jn, media_name, truncated=truncated):
            return None
        return jn.path

    def _belongs_to_exact_sibling(self, jn: _JsonName, media_name: str, *, truncated: bool = False) -> bool:
        """Vrai si ce JSON appartient à la casse près à un AUTRE média du dossier.

        Couvre les noms exacts, les noms dérivés (``-edited``, ``(1)``, extension convertie
        ``photo.jpg`` pour ``photo.avif``) et les préfixes tronqués : un repli insensible à la
        casse ne doit jamais donner à ``Photo.avif`` le JSON de ``photo.avif``.
        """
        if not self._media_names or not jn.title:
            return False
        own = _nfc(media_name)
        title_key = (_nfc(jn.title), jn.dup)
        if self._exact_titles.get(title_key, set()) - {own}:
            return True
        stem_key = (_nfc(Path(jn.title).stem), jn.dup)
        if self._exact_stems.get(stem_key, set()) - {own}:
            return True
        if truncated:
            return self._has_other_media_prefix(_nfc(jn.title), own)
        return False

    def _has_other_media_prefix(self, prefix: str, own: str) -> bool:
        """Un autre média que ``own`` a-t-il un titre candidat qui commence par ``prefix`` ?"""
        if not prefix or not self._candidate_titles:
            return False
        titles = self._candidate_titles
        index = bisect.bisect_left(titles, (prefix, ""))
        while index < len(titles):
            title, owner = titles[index]
            if not title.startswith(prefix):
                break
            if owner != own:
                return True
            index += 1
        return False

    def sidecar(self, js: Path) -> Sidecar | None:
        """Sidecar d'un JSON, lu une seule fois : le titre et l'analyse partagent la lecture."""
        if js not in self._sidecars:
            self._sidecars[js] = load_sidecar(js)
        return self._sidecars[js]

    def preload_sidecars(self, executor: ThreadPoolExecutor, *,
                         cancel: Callable[[], bool] | None = None) -> None:
        """Lit les JSON du dossier par paquets, pour un seul parcours parallèle de l'analyse."""
        pending = sorted((js for js in self._all_jsons if js not in self._sidecars),
                         key=lambda p: str(p).lower())
        for offset in range(0, len(pending), 256):
            if cancel is not None and cancel():
                return
            batch = pending[offset:offset + 256]
            for js, sidecar in zip(batch, executor.map(load_sidecar, batch), strict=True):
                self._sidecars[js] = sidecar

    def _content_title(self, js: Path) -> str:
        """Titre écrit DANS le JSON (nom d'origine complet du média), lu une seule fois ; « » s'il manque."""
        if js not in self._content_titles:
            sc = self.sidecar(js)
            self._content_titles[js] = sc.title if sc is not None else ""
        return self._content_titles[js]

    def is_uncertain(self, js: Path) -> bool:
        """Vrai si ce JSON a été apparié par préfixe tronqué sans que son titre confirme le média."""
        return js in self._uncertain

    def _title_differs_from_candidates(self, js: Path, media_name: str) -> bool:
        title = self._content_title(js)
        if not title:
            return False
        own = {name_key(t) for t, _dup in candidates(media_name)}
        return name_key(title) not in own

    def _belongs_to_sibling(self, js: Path, media_name: str) -> bool:
        """Vrai si le titre complet écrit dans `js` désigne un AUTRE média du dossier que `media_name`.

        Google tronque le nom du JSON à 46 caractères : deux médias dont le nom commence pareil visent le même JSON
        tronqué. Le titre complet, lui, est dans le contenu : s'il nomme exactement un voisin, le JSON est le sien et
        ne doit pas donner sa date et sa position à celui-ci (LOG-008). Sans titre, ou si le titre ne nomme aucun
        média présent (fichier renommé, déplacé), l'appariement par préfixe reste celui d'origine.
        """
        if not self._media_keys:
            return False
        title = self._content_title(js)
        if not title:
            return False
        key = name_key(title)
        own = {name_key(t) for t, _dup in candidates(media_name)}
        return key not in own and key in self._media_keys

    def find(self, media: Path) -> Path | None:
        """Meilleur JSON pour `media`, ou None. Voir `candidates` pour les noms essayés."""
        for title, dup in candidates(media.name):
            hit = self._pick(self.by_title_exact, self.by_title, _nfc(title), name_key(title), dup, media.name)
            if hit:
                return hit
        # Titre tronqué par Google : le nom du JSON est un préfixe long du titre recherché.
        # On teste les préfixes du nom (au plus sa longueur) au lieu de parcourir tous les
        # titres du dossier pour chaque média : le coût ne dépend plus du nombre de JSON.
        for title, dup in candidates(media.name):
            low = name_key(title)
            if len(low) <= _MIN_TRUNCATED_TITLE:
                continue
            exact_title = _nfc(title)
            prefixes = []
            for cut in self._title_cuts:
                if cut >= len(low):
                    continue
                folded = low[:cut]
                if folded in self.by_title:
                    prefixes.append((folded, exact_title[:cut]))
            for folded, exact in prefixes:
                hit = self._pick(self.by_title_exact, self.by_title, exact, folded, dup, media.name,
                                 truncated=True)
                if hit and not self._belongs_to_sibling(hit, media.name):
                    if self._title_differs_from_candidates(hit, media.name):
                        self._uncertain.add(hit)
                    return hit
        # fichier converti sans extension d'origine (« photo.avif », « clip.webm »)
        stem = media.stem
        for base, dup in _stem_variants(stem):
            hit = self._pick(self.by_stem_exact, self.by_stem, _nfc(base), name_key(base), dup, media.name)
            if hit:
                return hit
        return None


def _listdir(folder: Path) -> list[str]:
    try:
        return os.listdir(folder)
    except OSError:
        return []


def _stem_variants(stem: str) -> list[tuple[str, str]]:
    """(radical, doublon) possibles pour un nom sans extension : « IMG(1) » → (« IMG », « (1) »)."""
    out = [(stem, "")]
    m = _DUP_RE.match(stem)
    if m and m.group("base"):
        out.insert(0, (m.group("base"), m.group("dup")))
    return out


def candidates(media_name: str) -> list[tuple[str, str]]:
    """Titres d'origine plausibles (titre, doublon) pour un nom de média, du plus au moins probable.

    Gère « photo-edited.jpg », « photo(1).jpg » (JSON « photo.jpg(1).json ») et le nommage de conversion
    « photo_jpg.avif » → « photo.jpg ».
    """
    p = Path(media_name)
    stem, ext = p.stem, p.suffix
    out: list[tuple[str, str]] = []

    def add(title: str, dup: str = "") -> None:
        if (title, dup) not in out:
            out.append((title, dup))

    bases: list[tuple[str, str, str]] = []                  # (radical, extension, doublon)
    m = _DUP_RE.match(stem)
    if m and m.group("base"):
        bases.append((m.group("base"), ext, m.group("dup")))
    bases.append((stem, ext, ""))
    for base, e, dup in list(bases):
        stripped = _EDITED_RE.sub("", base)
        if stripped != base:
            bases.insert(0, (stripped, e, dup))
    for base, e, dup in bases:
        add(base + e, dup)
        conv = _CONVERTED_RE.match(base)
        if conv and f".{conv.group('ext').lower()}" in MEDIA_EXTS:
            add(f"{conv.group('base')}.{conv.group('ext')}", dup)
    return out


# ── Analyse d'un dossier ─────────────────────────────────────────────────────
@dataclass
class TakeoutItem:
    path: Path
    sidecar: Sidecar | None = None
    state: str = STATE_NO_JSON
    message: str = ""
    uncertain: bool = False


@dataclass
class Analysis:
    items: list[TakeoutItem] = field(default_factory=list)
    orphan_json: int = 0

    def count(self, state: str) -> int:
        return sum(1 for i in self.items if i.state == state)


def _describe_media(index: DirIndex, media: Path) -> tuple[TakeoutItem, Path | None]:
    """Item d'analyse d'un média et JSON apparié (None si absent)."""
    item = TakeoutItem(media)
    js = index.find(media)
    if js is None:
        item.message = QCoreApplication.translate("TakeoutEngine", "Aucun JSON compagnon trouvé.")
        return item, None
    sc = index.sidecar(js)
    if sc is None:
        item.state = STATE_ILLEGIBLE
        item.message = QCoreApplication.translate(
            "TakeoutEngine", "JSON illisible : {name}").format(name=js.name)
    elif sc.taken is None and not sc.has_gps:
        item.sidecar = sc
        item.state = STATE_NO_DATA
        item.message = QCoreApplication.translate(
            "TakeoutEngine", "Le JSON ne contient ni date ni position.")
    else:
        item.sidecar, item.state = sc, STATE_READY
        if index.is_uncertain(js):
            item.uncertain = True
            item.message = QCoreApplication.translate(
                "TakeoutEngine", "Appariement incertain : le titre du JSON ne correspond pas au média.")
    return item, js


def analyze(folder: Path, *, recursive: bool = True, cancel: Callable[[], bool] | None = None,
            progress: Callable[[int, int, str], None] | None = None,
            on_error: Callable[[Path, OSError], None] | None = None) -> Analysis:
    """Parcourt `folder`, apparie chaque média à son JSON et lit celui-ci (aucune écriture)."""
    folder = Path(folder)
    result = Analysis()
    by_dir: dict[Path, list[Path]] = {}
    total_json = 0
    for f in iter_files(folder, recursive=recursive, extensions=MEDIA_EXTS | {".json"}, skip_hidden=True,
                        cancel=cancel, on_error=on_error):
        if f.suffix.lower() == ".json":
            total_json += 1                       # seuls les JSON non cachés du parcours (LOG-009)
        else:
            by_dir.setdefault(f.parent, []).append(f)
    used: set[Path] = set()
    total = sum(len(v) for v in by_dir.values())
    done = 0
    if progress is not None:
        progress(0, total, "")
    executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="azimut-takeout-json")
    try:
        for d in sorted(by_dir, key=lambda x: str(x).lower()):
            if cancel is not None and cancel():
                break
            index = DirIndex(d)
            index.preload_sidecars(executor, cancel=cancel)
            for media in sorted(by_dir[d], key=lambda x: x.name.lower()):
                if cancel is not None and cancel():
                    break
                item, js = _describe_media(index, media)
                if js is not None:
                    used.add(js)
                result.items.append(item)
                done += 1
                if progress is not None:
                    progress(done, total, media.name)
    finally:
        executor.shutdown(wait=True, cancel_futures=True)
    result.orphan_json = max(0, total_json - len(used))
    return result


def analyze_selected(files: Iterable[Path | str], *, cancel: Callable[[], bool] | None = None,
                     progress: Callable[[int, int, str], None] | None = None) -> Analysis:
    """Analyse uniquement les fichiers choisis (import de fichiers, pas tout le dossier parent)."""
    result = Analysis()
    by_dir: dict[Path, list[Path]] = {}
    seen: set[str] = set()
    for raw in files:
        path = Path(raw)
        if not is_media(path):
            continue
        key = path_key(path)
        if key in seen:
            continue
        seen.add(key)
        by_dir.setdefault(path.parent, []).append(path)
    total = sum(len(v) for v in by_dir.values())
    done = 0
    if progress is not None:
        progress(0, total, "")
    for d in sorted(by_dir, key=lambda x: str(x).lower()):
        if cancel is not None and cancel():
            break
        index = DirIndex(d)
        for media in sorted(by_dir[d], key=lambda x: x.name.lower()):
            if cancel is not None and cancel():
                break
            item, _js = _describe_media(index, media)
            result.items.append(item)
            done += 1
            if progress is not None:
                progress(done, total, media.name)
    return result


# ── Modifications à écrire ───────────────────────────────────────────────────
_DISK_MARGIN = 16 * 1024 * 1024      # espace libre exigé en plus de la taille du fichier


def write_space_problem(path: Path) -> str | None:
    """Raison courte qui empêche la réécriture de `path`, ou None si elle est possible.

    ExifTool réécrit le fichier via une copie temporaire dans le même dossier : sans cet espace,
    l'échec tombe au milieu du lot avec un message opaque. Un dossier non inscriptible est refusé
    d'emblée, avant toute écriture. Un lien symbolique ou un fichier spécial est refusé : le
    remplacer entre l'analyse et l'écriture ne doit pas détourner l'écriture ailleurs.
    """
    try:
        st = path.lstat()
    except OSError:
        return QCoreApplication.translate("TakeoutEngine", "Fichier introuvable.")
    if not stat.S_ISREG(st.st_mode):
        return QCoreApplication.translate(
            "TakeoutEngine", "Lien symbolique ou fichier spécial refusé : aucune écriture.")
    size = st.st_size
    if not os.access(path.parent, os.W_OK):
        return QCoreApplication.translate("TakeoutEngine", "Dossier en lecture seule : aucune écriture.")
    try:
        free = shutil.disk_usage(path.parent).free
    except OSError:
        return None                     # non mesurable : ExifTool tranchera
    if free < size + _DISK_MARGIN:
        return QCoreApplication.translate("TakeoutEngine", "Espace disque insuffisant pour réécrire le fichier.")
    return None


@dataclass(frozen=True)
class Options:
    write_dates: bool = True
    write_gps: bool = True
    overwrite: bool = False             # écraser les valeurs déjà présentes dans le fichier
    align_mtime: bool = True            # date de modification du fichier = date de prise de vue
    tz: str = TZ_UTC                    # fuseau des dates EXIF des images : UTC (reproductible) ou heure locale
    backup: bool = False                # conserver l'original sous « nom.ext_original » avant écriture


@dataclass
class Plan:
    changes: list[tags.TagChange] = field(default_factory=list)
    mtime: datetime | None = None       # date absolue à donner au fichier (aware)
    notes: list[str] = field(default_factory=list)

    @property
    def is_empty(self) -> bool:
        return not self.changes and self.mtime is None


_ZERO_DATE_RE = re.compile(r"^[0:\-\s T]*$")
_IMAGE_DATE_TAGS = ("DateTimeOriginal", "CreateDate", "ModifyDate")
_VIDEO_DATE_TAGS = ("CreateDate", "ModifyDate", "TrackCreateDate", "TrackModifyDate",
                    "MediaCreateDate", "MediaModifyDate")


# Familles de groupes ExifTool où Takeout lit réellement les valeurs qu'il écrit (préfixes).
_DATE_GROUPS_IMAGE = ("exif", "ifd", "xmp")
_DATE_GROUPS_VIDEO = ("quicktime", "track", "itemlist", "keys", "xmp")
_GPS_GROUPS = ("gps", "exif", "ifd", "xmp", "quicktime", "track", "itemlist")


def _has(entries: Iterable[tags.TagEntry], names: Iterable[str], *,
         groups: Iterable[str] | None = None) -> bool:
    """Vrai si une des métadonnées ``names`` est déjà renseignée dans les groupes autorisés.

    Le groupe compte : un tag dérivé (``Composite``) ou rangé dans un autre conteneur ne
    prouve pas que la valeur que Takeout s'apprête à écrire soit déjà présente.
    """
    wanted = {n.lower() for n in names}
    allowed = None if groups is None else tuple(g.strip().lower() for g in groups)
    for e in entries:
        if allowed is not None:
            group = e.group.strip().lower()
            if not any(group == prefix or group.startswith(prefix) for prefix in allowed):
                continue
        if e.name.lower() in wanted and e.value.strip() and not _ZERO_DATE_RE.match(e.value):
            return True
    return False


def local_naive(dt: datetime) -> datetime:
    """Heure locale du système, sans fuseau."""
    return dt.astimezone().replace(tzinfo=None)


def utc_offset_text(dt: datetime, tz: str) -> str:
    """Décalage « +HH:MM » écrit dans OffsetTime* : « +00:00 » en UTC, décalage du système en heure locale."""
    if tz == TZ_UTC:
        return "+00:00"
    off = dt.astimezone().utcoffset()
    minutes = int(off.total_seconds() // 60) if off is not None else 0
    sign = "+" if minutes >= 0 else "-"
    return f"{sign}{abs(minutes) // 60:02d}:{abs(minutes) % 60:02d}"


def build_plan(path: Path, sidecar: Sidecar, entries: Sequence[tags.TagEntry], options: Options) -> Plan:
    """Ce qu'il faut écrire dans `path` d'après son JSON, ses tags actuels (`entries`) et les options."""
    plan = Plan()
    ext = tags.effective_extension(path)
    writable = tags.write_refusal(path) is None
    is_qt = ext in tags.QT_EXTENSIONS
    if options.align_mtime and sidecar.taken is not None:
        plan.mtime = sidecar.taken
    if not writable:
        if plan.mtime is not None:
            plan.notes.append(QCoreApplication.translate(
                "TakeoutEngine", "Format non modifiable ici : seule la date du fichier est mise à jour."))
        return plan
    need_dates = options.write_dates and sidecar.taken is not None
    need_gps = options.write_gps and sidecar.has_gps
    date_groups = _DATE_GROUPS_VIDEO if is_qt else _DATE_GROUPS_IMAGE
    date_filled: set[str] = set()
    gps_filled: set[str] = set()
    if need_dates or need_gps:
        for e in entries:
            value = e.value
            if not value.strip() or _ZERO_DATE_RE.match(value):
                continue
            group = e.group.strip().lower()
            name = e.name.lower()
            if need_dates and any(group == p or group.startswith(p) for p in date_groups):
                date_filled.add(name)
            if need_gps and any(group == p or group.startswith(p) for p in _GPS_GROUPS):
                gps_filled.add(name)
    if need_dates:
        if is_qt:
            present = bool(date_filled & {"createdate", "mediacreatedate", "trackcreatedate"})
            moment = sidecar.taken.astimezone(timezone.utc).replace(tzinfo=None)      # QuickTime = UTC
            names = _VIDEO_DATE_TAGS
        else:
            present = "datetimeoriginal" in date_filled
            moment = (sidecar.taken.astimezone(timezone.utc).replace(tzinfo=None) if options.tz == TZ_UTC
                      else local_naive(sidecar.taken))
            names = _IMAGE_DATE_TAGS
        offset = None if is_qt else utc_offset_text(sidecar.taken, options.tz)
        if present and not options.overwrite:
            plan.notes.append(QCoreApplication.translate("TakeoutEngine", "Date déjà présente : conservée."))
        else:
            value = exif_date_text(moment)
            missing = (names if options.overwrite else
                       tuple(n for n in names if n.lower() not in date_filled))
            plan.changes += [tags.TagChange("set", n, value) for n in missing]
            if len(missing) < len(names):
                plan.notes.append(QCoreApplication.translate(
                    "TakeoutEngine", "Certaines dates déjà présentes : conservées."))
            if offset:      # le fuseau est écrit explicitement : la date reste exacte quel que soit l'ordinateur
                offsets = (tuple(n for n in _OFFSET_TAGS if n.lower() not in date_filled)
                           if not options.overwrite else _OFFSET_TAGS)
                plan.changes += [tags.TagChange("set", n, offset) for n in offsets]
    if need_gps:
        present = bool(gps_filled & {"gpslatitude", "gpscoordinates"})
        if present and not options.overwrite:
            plan.notes.append(QCoreApplication.translate("TakeoutEngine", "Position déjà présente : conservée."))
        else:
            la, lo, al = tags.validate_gps(sidecar.lat, sidecar.lon, sidecar.alt)
            plan.changes += tags.preset_set_gps(la, lo, al)
    return plan


def exif_date_text(moment: datetime) -> str:
    """Date EXIF à quatre chiffres, indépendante du formatage %Y de la plateforme."""
    return (f"{moment.year:04d}:{moment.month:02d}:{moment.day:02d} "
            f"{moment.hour:02d}:{moment.minute:02d}:{moment.second:02d}")


def describe(sidecar: Sidecar | None, options: Options) -> tuple[str, str]:
    """(texte date, texte GPS) affichés dans le tableau."""
    if sidecar is None:
        return "", ""
    date = ""
    if sidecar.taken is not None:
        moment = (sidecar.taken.astimezone(timezone.utc).replace(tzinfo=None) if options.tz == TZ_UTC
                  else local_naive(sidecar.taken))
        date = (f"{moment.year:04d}-{moment.month:02d}-{moment.day:02d} "
                f"{moment.hour:02d}:{moment.minute:02d}:{moment.second:02d}")
    gps = f"{sidecar.lat:.5f}, {sidecar.lon:.5f}" if sidecar.has_gps else ""
    return date, gps
