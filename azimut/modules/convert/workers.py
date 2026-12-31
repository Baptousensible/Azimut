"""Workers d'Azimut Convert : analyse des entrées, détection des encodeurs, conversion."""
from __future__ import annotations

import os
import stat
import tempfile
from collections.abc import Callable, Collection, Mapping
from contextlib import ExitStack, contextmanager
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QObject, QT_TRANSLATE_NOOP, Signal

from azimut.core.fsutil import (FolderLockError, MoveCancelled, atomic_write_text, deferred_dir_sync,
                                folder_lock, format_duration, format_size, iter_files, open_regular_fd,
                                publish_no_replace, publish_replacing)
from azimut.core.image_limits import pixels_exceed
from azimut.core.logs import get_logger
from azimut.core.workers import BaseWorker, CancelledError, ProcessResult
from azimut.modules.convert import advanced, engine, imaging, probe as probing
from azimut.modules.convert.engine import (
    STATE_CANCELLED, STATE_COPIED, STATE_DONE, STATE_ERROR, STATE_JSON_OMITTED, STATE_KEPT, STATE_NO_ENCODER,
    STATE_PENDING, STATE_RUNNING, STATE_SKIPPED, STATE_UNSUPPORTED, Job, SourceItem,
)

from azimut.modules.convert.profiles import (AUDIO_EXTS, OTHER_KIND, PROFILES, VIDEO_EXTS, Profile)
from azimut.modules.tags import api as tags
from azimut.modules.takeout import api as tk

_log = get_logger("convert.workers")


@contextmanager
def _exiftool_source(source: Path, cancel: Callable[[], bool] | None = None):
    """Alias sans « % » pour -TagsFromFile, supprimé ensuite (ExifTool développe %d, %f, %e)."""
    alias, scratch = engine.neutral_input(source, cancel=cancel)
    try:
        yield alias
    finally:
        engine.drop_neutral_input(scratch)

NICE_VALUE = 10                                    # priorité abaissée des ffmpeg lancés
IMAGE_PRESET_FALLBACKS = (5, 6, 8)                 # SVT-AV1 refuse les grandes images aux presets lents
RESOLUTION_ERRORS = ("resolution", "8k", "could not open encoder")
STALL_FLOOR_MIN = 5                                # minutes sans signe de vie avant d'arrêter un encodage
SLOW_PRESET_FLOOR = {0: 30, 1: 20, 2: 15}          # presets SVT-AV1 lents : blocage toléré plus longtemps (min)
IMAGE_STALL_FLOOR = 180                            # secondes sans signe de vie avant d'arrêter une image
HARDWARE_PROBE_TIMEOUT = 15.0                       # un pilote qui n'ouvre pas un encodeur en 15 s est considéré muet

# Progression globale : une seule barre de 0 à 100 % pour tout le lot. La file est regroupée par étape
# (copies, images, audios, vidéos) et chaque fichier compte pour la même part : la barre est ainsi
# découpée exactement comme le nombre de fichiers de chaque famille, sans dépendre de leur taille.
STEP_ORDER = ("copy", "image", "audio", "video")
# Poids servant uniquement au temps restant : une grosse vidéo dure bien plus qu'une copie ou une photo.
# Il ne pilote jamais la barre, qui reste proportionnelle aux effectifs.
STEP_WEIGHT = {"copy": 0.2, "image": 1.0, "audio": 1.0, "video": 3.0}
STATUS_INTERVAL = 1.0                              # secondes entre deux mises à jour du libellé d'étape


@dataclass(frozen=True)
class ConvertOptions:
    """Réglages hors profil : nommage, Takeout, ressources."""
    name_ext: bool = False             # « photo_jpg.avif » plutôt que « photo.avif »
    takeout: bool = False              # réinjecter date et GPS depuis les JSON Google Takeout trouvés
    skip_takeout_json: bool = False    # ne pas recopier dans la sortie les JSON Takeout dont les données sont réinjectées
    deinterlace: bool = True           # désentrelacer les vidéos entrelacées (VRO de camescope, DVD, DV)
    strip_metadata: bool = False       # retirer date, GPS et appareil des fichiers produits
    tz: str = tk.TZ_UTC           # fuseau des dates EXIF des images écrites
    low_priority: bool = True          # ffmpeg en priorité basse
    memory_guard: bool = True          # attendre si la mémoire est saturée avant le fichier suivant
    mono_repair: Mapping[str, tuple[tuple[float, float], ...]] = field(default_factory=dict)
    # vidéos à recentrer en mono par passages : clé path_key → intervalles où le son n'est que d'un côté


def conversion_notification(*, ok: int, errors: int, skipped: int = 0, unsupported: int = 0,
                            missing: int = 0, gain: int = 0) -> str:
    """Résumé d'une ligne pour la notification de fin de conversion (traduit)."""
    parts = [
        QCoreApplication.translate("ConvertNotification", "{count} fichier(s) traité(s)").format(count=ok),
        QCoreApplication.translate("ConvertNotification", "{count} erreur(s)").format(count=errors),
    ]
    ignored = skipped + unsupported
    if ignored:
        parts.append(QCoreApplication.translate("ConvertNotification", "{count} ignoré(s)")
                     .format(count=ignored))
    if missing:
        parts.append(QCoreApplication.translate("ConvertNotification", "{count} sortie(s) manquante(s)")
                     .format(count=missing))
    if gain > 0 and not errors and not missing:
        parts.append(QCoreApplication.translate("ConvertNotification", "gain {size}")
                     .format(size=format_size(gain)))
    return " · ".join(parts)


def detect_encoders(worker: BaseWorker, ffmpeg: Path) -> frozenset[str] | None:
    """Encodeurs de ce ffmpeg (None si la détection échoue : aucun contrôle préalable)."""
    res = worker.run_process(engine.build_encoders_command(ffmpeg), timeout=30)
    if res.returncode != 0 or not res.stdout:
        worker.emit_log("WARN", "Impossible de lister les encodeurs de FFmpeg ; aucun contrôle préalable.")
        return None
    names = engine.parse_encoders(res.stdout)
    return names or None


def probe_hardware(worker: BaseWorker, ffmpeg: Path, encoders: Collection[str]) -> frozenset[str]:
    """Encodeurs matériels listés par FFmpeg dont le pilote ou le GPU ne répond pas réellement.

    Un encodeur présent dans `ffmpeg -encoders` peut échouer au lancement (pilote absent, GPU occupé ou
    trop ancien). On encode ici une unique image de 256×256 à vide : le code retour prouve que le pilote
    s'est ouvert. Les profils concernés sont ensuite marqués indisponibles avant le démarrage.
    VA-API n'est testé que si un périphérique de rendu existe, comme pour la conversion réelle.
    """
    failed: set[str] = set()
    for encoder in engine.HARDWARE_PROBE_ENCODERS:
        if encoder not in encoders:
            continue
        if encoder.endswith("_vaapi") and engine.find_vaapi_device() is None:
            continue
        worker.check_cancelled()
        res = worker.run_process(engine.build_hardware_probe_command(ffmpeg, encoder),
                                 timeout=HARDWARE_PROBE_TIMEOUT, capture_stdout=False)
        if res.cancelled or worker.is_cancelled():
            raise CancelledError()
        if res.returncode != 0:
            failed.add(encoder)
            detail = engine.stderr_digest(res.stderr, 200) or "échec sans message"
            worker.emit_log("WARN", f"Test matériel : {encoder} ne répond pas — {detail}")
    return frozenset(failed)


@dataclass(frozen=True)
class EncoderProbe:
    """Détection terminée : encodeurs listés, et encodeurs matériels dont le test a échoué."""
    encoders: frozenset[str] | None
    hardware_failed: frozenset[str] = frozenset()


class ProbeWorker(BaseWorker):
    """Détecte les encodeurs et teste les pilotes matériels (résultat : EncoderProbe)."""

    # Détection de démarrage : elle lance bien FFmpeg, mais ce n'est pas une conversion.
    # Elle ne doit donc pas afficher « Veille suspendue » ni animer l'onglet du module.
    keeps_awake = False
    announces_busy = False

    def __init__(self, ffmpeg: Path, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._ffmpeg = ffmpeg
        self.ok_count = self.error_count = 0
        self.summary = ""

    def do_work(self) -> object:
        encoders = detect_encoders(self, self._ffmpeg)
        return EncoderProbe(encoders, probe_hardware(self, self._ffmpeg, encoders or ()))


class ScanWorker(BaseWorker):
    """Parcourt fichiers et dossiers et renvoie la liste de SourceItem."""

    def __init__(self, paths: list[str], recursive: bool, parent: QObject | None = None, *,
                 include_others: bool = False) -> None:
        super().__init__(parent)
        self._paths = list(paths)
        self._recursive = recursive
        self._include_others = include_others
        self.ok_count = self.error_count = 0
        self.summary = ""

    def do_work(self) -> object:
        self.emit_status(self.tr("Analyse des fichiers…"))
        result = engine.scan_inputs(self._paths, self._recursive, cancel=self.is_cancelled,
                                    include_others=self._include_others)
        self.check_cancelled()
        for msg in result.ignored[:20]:
            self.emit_log("WARN", f"Ignoré : {msg}")
        if len(result.ignored) > 20:
            self.emit_log("WARN", f"… et {len(result.ignored) - 20} autre(s) ignoré(s).")
        self.ok_count = len(result.items)
        self.emit_log("INFO", f"{len(result.items)} fichier(s) trouvé(s).")
        return result.items


@dataclass(frozen=True)
class ChannelScanResult:
    """Vidéos analysées : celles avec des passages à recentrer en mono et clés des vidéos contrôlées, ignorées ou en échec."""
    flagged: dict[str, probing.ChannelAnalysis]
    analyzed: frozenset[str]
    checked: int = 0
    skipped: int = 0
    failed: int = 0
    skipped_keys: frozenset[str] = frozenset()
    failed_keys: frozenset[str] = frozenset()


class ChannelScanWorker(BaseWorker):
    """Analyse le son des vidéos pour repérer les passages présents d'un seul côté."""

    def __init__(self, items: list[SourceItem], ffmpeg: Path, ffprobe: Path,
                 parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._items = [it for it in items if it.kind == "video"]
        self._ffmpeg = Path(ffmpeg)
        self._ffprobe = Path(ffprobe)
        self.ok_count = 0
        self.error_count = 0
        self.summary = ""

    def do_work(self) -> ChannelScanResult:
        flagged: dict[str, probing.ChannelAnalysis] = {}
        analyzed: set[str] = set()
        skipped_keys: set[str] = set()
        failed_keys: set[str] = set()
        checked = skipped = failed = 0
        total = len(self._items)

        def analyze_item(item: SourceItem) -> tuple[str, str, object]:
            self.wait_if_paused()
            self.check_cancelled()
            key = engine.path_key(item.path)
            res = self.run_process(probing.build_media_probe_command(self._ffprobe, item.path), timeout=60)
            if res.cancelled or self.is_cancelled():
                raise CancelledError()
            info = probing.parse_media_probe(res.stdout) if res.returncode == 0 else None
            if info is None:
                return "failed", key, f"{item.path.name} : sonde audio illisible, analyse ignorée."
            if not info.audio:
                return "skipped", key, f"{item.path.name} : aucune piste audio décodable ; ignorée."
            if len(info.audio) != 1:
                return ("skipped", key, f"{item.path.name} : {len(info.audio)} pistes audio décodables ; "
                        "ignorée (une seule piste stéréo requise).")
            channels = int(info.audio[0].get("channels") or 0)
            if channels != 2:
                return ("skipped", key, f"{item.path.name} : audio à {channels} canal(aux) ; "
                        "ignorée (stéréo 2 canaux requise).")
            meter = probing.ChannelLevelMeter()
            timeout = max(120.0, min(3600.0, (info.duration or 600.0) * 2.0))
            res = self.run_process(
                probing.build_channel_scan_command(
                    self._ffmpeg, item.path, audio_index=int(info.audio[0].get("index") or 0)),
                on_stdout_line=meter.feed, timeout=timeout, capture_stdout=False, nice=NICE_VALUE)
            if res.cancelled or self.is_cancelled():
                raise CancelledError()
            analysis = None if (res.returncode != 0 or res.timed_out) else meter.close()
            if analysis is None:
                detail = ("analyse trop longue" if res.timed_out
                          else engine.stderr_digest(res.stderr, 160))
                return ("failed", key, f"{item.path.name} : analyse du son impossible "
                        f"({detail or 'échec'}) ; ignorée.")
            return "checked", key, analysis

        unresolved = object()
        slots: list[object] = [unresolved] * total
        next_index = 0

        def apply_outcome(index: int, outcome: object) -> None:
            nonlocal next_index, checked, skipped, failed
            slots[index] = outcome
            while next_index < total and slots[next_index] is not unresolved:
                item = self._items[next_index]
                current = slots[next_index]
                self.check_cancelled()
                self.emit_progress(next_index, total, item.path.name)
                next_index += 1
                if current is None:
                    failed += 1
                    failed_keys.add(engine.path_key(item.path))
                    self.emit_log("WARN", f"{item.path.name} : analyse du son impossible (échec) ; ignorée.")
                    continue
                status, key, payload = current
                if status == "failed":
                    failed += 1
                    failed_keys.add(key)
                    self.emit_log("WARN", str(payload))
                elif status == "skipped":
                    skipped += 1
                    skipped_keys.add(key)
                    self.emit_log("INFO", str(payload))
                else:
                    checked += 1
                    analyzed.add(key)
                    analysis = payload
                    if analysis.has_issue:
                        flagged[key] = analysis
                        self.emit_log("INFO", f"{item.path.name} : son sur un seul côté pendant "
                                              f"{format_duration(analysis.one_sided_seconds)} ; passages recentrés "
                                              "en mono, le reste en stéréo.")

        outcomes = self.map_parallel(analyze_item, self._items, workers=2, report_progress=False,
                                     on_result=apply_outcome)
        for index in range(total):
            if slots[index] is unresolved:
                apply_outcome(index, outcomes[index])
        self.emit_progress(total, total, "")
        self.ok_count, self.error_count = checked, failed
        details = [f"{checked} vidéo(s) analysée(s)", f"{len(flagged)} à recentrer en mono"]
        if skipped:
            details.append(f"{skipped} ignorée(s)")
        if failed:
            details.append(f"{failed} échec(s)")
        self.emit_log("INFO", "Analyse du son : " + ", ".join(details) + ".")
        return ChannelScanResult(flagged, frozenset(analyzed), checked, skipped, failed,
                                 frozenset(skipped_keys), frozenset(failed_keys))


# Contrôle d'ouverture après un arrêt forcé : FFprobe lit vidéos et audios, Pillow vérifie les images
# (y compris HEIC/AVIF quand le plugin est là). Chacune des deux familles est contrôlée même si l'autre
# outil manque.
VERIFY_PROBE_EXTS = frozenset(VIDEO_EXTS | AUDIO_EXTS)
VERIFY_IMAGE_EXTS = frozenset(p.out_ext for p in PROFILES if p.kind == "image" and p.out_ext) | imaging.VERIFY_EXTS


@dataclass
class VerifyResult:
    """Résultat d'une vérification de sortie : dossiers contrôlés, fichiers lus et fichiers suspects."""
    bases: list[Path]
    checked: int
    damaged: list[engine.DamagedFile]
    unverified: int = 0                 # images non contrôlables ou médias non analysés par FFprobe
    status: str = "ok"                  # « ok », « missing » (dossier absent) ou « locked » (déjà traité)
    unverified_media: int = 0           # médias comptés dans ``unverified`` faute de FFprobe exploitable


class VerifyWorker(BaseWorker):
    """Cherche les fichiers incomplets ou corrompus d'un dossier de sortie, sans rien modifier.

    Quatre contrôles : temporaires `.part` laissés par une conversion interrompue (ou par une écriture de
    manifeste interrompue), sorties dont la taille ne correspond plus au manifeste de reprise, vidéos et
    audios que FFprobe n'arrive pas à ouvrir, et images décodées par Pillow (structure et pixels).
    Le dossier n'est pas inspecté si une autre instance le verrouille (conversion en cours).
    """

    def __init__(self, bases: list[Path], ffprobe: Path | None, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._bases = [Path(b) for b in bases]
        self._ffprobe = ffprobe
        self.summary_level = "OK"

    def do_work(self) -> object:
        existing: list[Path] = []
        for base in self._bases:
            if base.is_dir():
                existing.append(base)
            else:
                self.emit_log("WARN", self.tr("Dossier de sortie introuvable : {path}").format(path=base))
        damaged: list[engine.DamagedFile] = []
        if not existing:
            self.set_summary(QT_TRANSLATE_NOOP("VerifyWorker", "Aucun dossier de sortie à vérifier."))
            self.summary_level = "WARN"
            return VerifyResult([], 0, damaged, 0, "missing")

        with ExitStack() as locks:
            readable: list[Path] = []
            for base in existing:
                try:
                    locks.enter_context(folder_lock(base))
                    readable.append(base)
                except FolderLockError as exc:
                    self.emit_log("WARN", f"{base} : {exc}")
            if not readable:
                self.set_summary(QT_TRANSLATE_NOOP(
                    "VerifyWorker", "Aucun dossier de sortie vérifiable (déjà en cours de traitement)."))
                self.summary_level = "WARN"
                return VerifyResult([], 0, damaged, 0, "locked")
            existing = readable

            self.emit_status(self.tr("Recherche des conversions interrompues…"))
            for base in existing:
                self.check_cancelled()
                for path in engine.find_incomplete_files(base, cancel=self.is_cancelled, locked=True):
                    damaged.append(engine.DamagedFile(path, "partiel"))
                damaged.extend(engine.manifest_size_problems(base, cancel=self.is_cancelled))

            media: list[Path] = []
            images: list[Path] = []
            unverified_without_probe = 0
            skipped_images = 0
            all_exts = VERIFY_PROBE_EXTS | VERIFY_IMAGE_EXTS
            for base in existing:
                for path in iter_files(base, extensions=all_exts, cancel=self.is_cancelled):
                    ext = path.suffix.lower()
                    if ext in VERIFY_PROBE_EXTS:
                        if self._ffprobe is not None:
                            media.append(path)
                        else:
                            unverified_without_probe += 1
                        continue
                    if ext not in VERIFY_IMAGE_EXTS:
                        continue
                    if imaging.verifiable_image(path):
                        images.append(path)
                        continue
                    # Format que ce Pillow ne sait pas ouvrir (plugin absent) : jamais compté comme contrôlé,
                    # mais un fichier vide ou non régulier reste signalé.
                    try:
                        problem = imaging.verify_image(path, cancel=self.is_cancelled)
                    except InterruptedError as exc:
                        raise CancelledError() from exc
                    if problem is not None:
                        damaged.append(engine.DamagedFile(path, "illisible", problem))
                    else:
                        skipped_images += 1
            if self._ffprobe is None:
                self.emit_log("WARN", self.tr("FFprobe introuvable : le contenu des vidéos et des audios n'est "
                                              "pas contrôlé."))
            if skipped_images:
                self.emit_log("INFO", self.tr(
                    "{count} image(s) dans un format non contrôlable par Pillow : non vérifiée(s)."
                ).format(count=skipped_images))

            checked = 0
            unverified_media = unverified_without_probe
            total = len(media) + len(images)

            def probe_media(path: Path) -> tuple[str, str]:
                self.wait_if_paused()
                self.check_cancelled()
                try:
                    res = self.run_process(engine.build_probe_command(self._ffprobe, path), timeout=60)
                    if res.cancelled or self.is_cancelled():
                        raise CancelledError()
                    unlaunchable = (res.returncode != 0
                                    and (res.stderr or "").startswith("Impossible de lancer"))
                    if res.timed_out or res.stalled or unlaunchable:
                        detail = ("délai dépassé" if res.timed_out else
                                  "FFprobe n'a pas pu être lancé" if unlaunchable else "sonde interrompue")
                        return "unverified", detail
                    return ("damaged", "") if res.returncode != 0 else ("ok", "")
                except CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - une sonde en échec ne doit pas arrêter le lot
                    return "unverified", str(exc) or type(exc).__name__

            unresolved = object()
            media_slots: list[object] = [unresolved] * len(media)
            next_media = 0

            def apply_media(index: int, outcome: object) -> None:
                nonlocal next_media, checked, unverified_media
                media_slots[index] = outcome
                while next_media < len(media) and media_slots[next_media] is not unresolved:
                    path = media[next_media]
                    current = media_slots[next_media]
                    self.check_cancelled()
                    self.emit_progress(next_media + 1, total, path.name)
                    next_media += 1
                    status, detail = current if current is not None else ("unverified", "sonde interrompue")
                    if status == "unverified":
                        unverified_media += 1
                        self.emit_log("WARN", f"{path.name} : {detail} ; fichier non contrôlé "
                                              "(pas compté comme illisible).")
                        continue
                    checked += 1
                    if status == "damaged":
                        damaged.append(engine.DamagedFile(path, "illisible"))

            media_outcomes = self.map_parallel(probe_media, media, workers=4, report_progress=False,
                                               on_result=apply_media)
            for index in range(len(media)):
                if media_slots[index] is unresolved:
                    apply_media(index, media_outcomes[index])

            def verify_one(path: Path) -> str | None:
                self.wait_if_paused()
                self.check_cancelled()
                try:
                    return imaging.verify_image(path, deep=True, cancel=self.is_cancelled)
                except InterruptedError as exc:
                    raise CancelledError() from exc
                except CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - fichier illisible
                    return str(exc) or type(exc).__name__

            image_slots: list[object] = [unresolved] * len(images)
            next_image = 0

            def apply_image(index: int, problem: object) -> None:
                nonlocal next_image, checked
                image_slots[index] = problem
                while next_image < len(images) and image_slots[next_image] is not unresolved:
                    path = images[next_image]
                    current = image_slots[next_image]
                    self.check_cancelled()
                    self.emit_progress(len(media) + next_image + 1, total, path.name)
                    next_image += 1
                    checked += 1
                    if current is not None:
                        damaged.append(engine.DamagedFile(path, "illisible", current))

            image_problems = self.map_parallel(verify_one, images, workers=2, report_progress=False,
                                               on_result=apply_image)
            for index in range(len(images)):
                if image_slots[index] is unresolved:
                    apply_image(index, image_problems[index])

            unique: dict[str, engine.DamagedFile] = {}
            for item in damaged:                            # un fichier tronqué et illisible ne compte qu'une fois
                unique.setdefault(engine.path_key(item.path), item)
            damaged = list(unique.values())
            if unverified_media:
                self.emit_log("WARN", self.tr(
                    "{count} média(s) non contrôlé(s) : FFprobe n'a pas pu être lancé ou a dépassé le délai."
                ).format(count=unverified_media))
            self.ok_count = checked
            self.error_count = len(damaged)
            self.set_summary(QT_TRANSLATE_NOOP(
                "VerifyWorker", "{checked} fichier(s) contrôlé(s), {bad} suspect(s)."),
                checked=checked, bad=len(damaged))
            self.emit_progress(total, total, "")
            return VerifyResult(existing, checked, damaged, skipped_images + unverified_media,
                                unverified_media=unverified_media)


class ConvertWorker(BaseWorker):
    """Convertit la file. `job_updated(indice, {"state"?, "progress"?})` alimente le tableau."""

    job_updated = Signal(int, object)
    steps_planned = Signal(object)                 # [(clé, libellé, nombre de fichiers), …]

    def __init__(self, items: list[SourceItem], profiles: dict[str, Profile], out_dir: Path | None,
                 ffmpeg: Path, ffprobe: Path, encoders: frozenset[str] | None = None,
                 parent: QObject | None = None, *, parallel: int = 1,
                 parallel_by_kind: dict[str, int] | None = None,
                 options: ConvertOptions | None = None, exiftool: Path | None = None,
                 hardware_failed: Collection[str] | None = None) -> None:
        super().__init__(parent)
        self._items = list(items)
        self._parallel = advanced.clamp_parallel(parallel)          # valeur de repli pour les familles non réglées
        self._parallel_by_kind = {
            kind: advanced.clamp_parallel((parallel_by_kind or {}).get(kind, self._parallel), kind)
            for kind in advanced.PARALLEL_KINDS
        }
        self._profiles = self._share_cores(dict(profiles), self._parallel_by_kind)
        self._options = options or ConvertOptions()
        self._deinterlace = self._options.deinterlace
        self._exiftool = exiftool
        self._lock = threading.Lock()
        self._out_dir = Path(out_dir).expanduser().absolute() if out_dir is not None else None
        self._ffmpeg = ffmpeg
        self._ffprobe = ffprobe
        self._encoders = encoders
        self._hardware_failed = frozenset(hardware_failed or ())
        self._filters: frozenset[str] | None = None
        self._filters_loaded = False
        self._mono_script_lock = threading.Lock()  # option FFmpeg pour lire un graphe depuis un fichier
        self._mono_script_option_loaded = False
        self._mono_script_option_value: str | None = None
        self._lp_lock = threading.Lock()          # _lp_ok est lu/écrit par plusieurs fichiers en parallèle
        self._lp_ok = True
        self._indexes: dict[Path, tk.DirIndex] = {}
        self._index_guard = threading.Lock()
        self._index_locks: dict[Path, threading.Lock] = {}
        self._problems: list[tuple[str, str]] = []
        self._problem_set: set[tuple[str, str]] = set()
        self._sidecar_cache: dict[str, tk.Sidecar | None] = {}
        self._probe_cache_lock = threading.Lock()
        self._probe_cache: dict[str, tuple[int, int, probing.MediaProbe]] = {}
        self._step_lock = threading.Lock()
        self._exiftool_sessions_lock = threading.Lock()
        self._exiftool_sessions: dict[int, object] = {}
        self._exiftool_batch = False
        self._warned_exiftool = False
        self._bytes_in = 0
        self._bytes_out = 0
        self._meta_ok = 0
        self._no_json = 0
        self._metadata_copied = 0
        self._metadata_skipped = 0
        self._ignored_audio_tracks = 0
        self._ignored_sub_tracks = 0
        self._takeout_unwritable = 0
        self._json_omitted = 0
        self._takeout_injected: set[int] = set()
        self._manifest_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._manifest_pending = 0
        self._manifest_pending_jobs: list[Job] = []
        self._manifest_flush = 0.0
        self._manifest_full_bases: set[Path] = set()
        self._passthrough_lock = threading.Lock()
        self._passthrough_cache: dict[str, tuple[int, int, str | None]] = {}
        self.ok_count = 0
        self.error_count = 0
        self.summary = ""
        self.notification_summary = ""
        self._track_lock = threading.Lock()
        self._fractions: dict[int, float] = {}
        self._done_units = 0.0                    # avancement de la barre : un fichier = une part
        self._total_jobs = 1
        self._weights: dict[int, float] = {}       # coût estimé, pour le temps restant uniquement
        self._weighted = 0.0
        self._total_weight = 0.0
        self._last_pct = 0
        self._started = 0.0
        self._last_status = float("-inf")
        self._step: tuple[str, int, int, int, dict] = ("", 0, 0, 0, {"done": 0})

    def _cleanup(self) -> None:
        self._exiftool_batch = False
        self._close_exiftool_sessions()

    def _lp_ok_value(self) -> bool:
        """Valeur du drapeau ``lp`` SVT-AV1, lue sous verrou (fichiers traités en parallèle)."""
        with self._lp_lock:
            return self._lp_ok

    def _disable_lp(self) -> bool:
        """Désactive ``lp`` une seule fois ; True pour l'appel qui a effectué la bascule."""
        with self._lp_lock:
            if not self._lp_ok:
                return False
            self._lp_ok = False
            return True

    # ── Utilitaires ──
    @staticmethod
    def _share_cores(profiles: dict[str, Profile], parallel_by_kind: dict[str, int]) -> dict[str, Profile]:
        """Threads « Auto » : cœurs partagés entre les fichiers simultanés d'une même famille.

        Le partage est fait par famille (les étapes sont traitées l'une après l'autre) ; une vidéo seule garde
        des threads bornés pour limiter sa mémoire, même quand les images ou les copies sont en parallèle.
        """
        out: dict[str, Profile] = {}
        for k, p in profiles.items():
            if p.kind in ("image", "video") and p.threads == 0:
                count = parallel_by_kind.get(p.kind, 1)
                if count > 1:
                    p = replace(p, threads=advanced.auto_threads(count))
                elif p.kind == "video" and advanced.family(p) == "av1":
                    # AV1 logiciel : la RAM croît avec les threads, on garde une borne. Les autres
                    # encodeurs laissent FFmpeg choisir, plus rapide sur une vidéo seule.
                    p = replace(p, threads=advanced.default_video_threads())
            out[k] = p
        return out

    def _set_state(self, job: Job, state: str, progress: int | None = None) -> None:
        job.state = state
        self.job_updated.emit(job.index, {"state": state, "progress": progress})

    def _refuse_outside_output(self, job: Job, *targets: Path | None) -> bool:
        """Vrai (et job en erreur) si un dossier parent d'écriture sort de la sortie par un lien."""
        paths = [Path(target) for target in targets if target is not None]
        if not paths and job.dest is not None:
            paths = [job.dest]
        if all(engine.output_parent_confined(job.output_base, path) for path in paths):
            return False
        self.emit_log("ERR", f"{job.item.path.name} : dossier de sortie hors de la sortie "
                              "(lien symbolique), abandon.")
        self._set_state(job, STATE_ERROR)
        return True

    @staticmethod
    def _output_path(job: Job) -> Path | None:
        """Fichier de sortie existant : résultat, destination, ou copie de la source conservée."""
        for path in (job.final, job.dest, job.copy_dest):
            if path is not None and path.exists():
                return path
        return None

    def _output_size(self, job: Job) -> int | None:
        path = self._output_path(job)
        if path is None:
            return None
        try:
            size = path.stat().st_size
        except OSError as exc:
            _log.debug("Taille de sortie illisible (%s) : %s", path, exc)
            return None
        return int(size) if size > 0 else None

    def _publish_output_size(self, job: Job) -> None:
        """Taille finale de la sortie, après réinjection Takeout : colonne « Taille après »."""
        size = self._output_size(job)
        if size is not None:
            self.job_updated.emit(job.index, {"size_out": size})

    def _missing_encoder_message(self, profile: Profile) -> str:
        """Message quand aucun encodeur ne peut être choisi (encodeur absent ou pilote muet)."""
        return (engine.missing_encoder_message(profile, self._encoders or (), self._hardware_failed)
                or f"Encodeur manquant pour « {profile.label} ».")

    @staticmethod
    def _discard(path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            _log.debug("Fichier temporaire non supprimé (%s) : %s", path, exc)

    def _discard_new_output(self, job: Job) -> None:
        """Annulation autour de la réinjection : retire la sortie tout juste publiée, jamais la source."""
        final = job.final
        job.final = None
        if final is not None and engine.path_key(final) != engine.path_key(job.item.path):
            self._discard(final)
        if job.state in (STATE_DONE, STATE_KEPT, STATE_COPIED):
            self._set_state(job, STATE_CANCELLED)

    def _nice(self) -> int | None:
        return NICE_VALUE if self._options.low_priority else None

    def _add_bytes(self, size_in: int, size_out: int) -> None:
        with self._lock:
            self._bytes_in += size_in
            self._bytes_out += size_out

    def _problem(self, kind: str, item: SourceItem) -> None:
        entry = (kind, item.rel.as_posix())
        with self._lock:
            self._problems.append(entry)
            self._problem_set.add(entry)

    def _has_problem(self, kind: str, item: SourceItem) -> bool:
        with self._lock:
            return (kind, item.rel.as_posix()) in self._problem_set

    def _dir_index(self, folder: Path) -> tk.DirIndex:
        with self._index_guard:
            index = self._indexes.get(folder)
            lock = self._index_locks.setdefault(folder, threading.Lock())
        if index is not None:
            return index
        with lock:                                      # indexation lente hors du verrou global
            with self._index_guard:
                index = self._indexes.get(folder)
            if index is None:
                index = tk.DirIndex(folder)
                with self._index_guard:
                    self._indexes[folder] = index
        return index

    def _load_sidecar(self, js: Path) -> tk.Sidecar | None:
        key = engine.path_key(js)
        with self._lock:
            if key in self._sidecar_cache:
                return self._sidecar_cache[key]
        sidecar = tk.load_sidecar(js)
        with self._lock:
            self._sidecar_cache[key] = sidecar
        return sidecar

    def _media_probe(self, source: Path) -> probing.MediaProbe | None:
        """Sonde FFprobe, mémorisée par (chemin, taille, mtime) seulement si elle a réussi."""
        try:
            st = source.stat()
            key = engine.path_key(source)
            size, mtime_ns = int(st.st_size), int(st.st_mtime_ns)
        except OSError:
            key, size, mtime_ns = "", -1, -1
        if size >= 0:
            with self._probe_cache_lock:
                cached = self._probe_cache.get(key)
                if cached is not None and cached[0] == size and cached[1] == mtime_ns:
                    return cached[2]
        res = self.run_process(probing.build_media_probe_command(self._ffprobe, source), timeout=60)
        if res.cancelled or self.is_cancelled():
            raise CancelledError()
        if res.timed_out:
            return None
        info = probing.parse_media_probe(res.stdout) if res.returncode == 0 else None
        if info is not None and size >= 0:
            with self._probe_cache_lock:
                self._probe_cache[key] = (size, mtime_ns, info)
        return info

    def _available_filters(self) -> frozenset[str] | None:
        with self._lock:
            loaded = self._filters_loaded
        if not loaded:
            res = self.run_process([str(self._ffmpeg), "-hide_banner", "-filters"], timeout=30)
            names = probing.parse_filters(res.stdout) if res.returncode == 0 else None
            with self._lock:
                self._filters, self._filters_loaded = names or None, True
        return self._filters

    # ── Progression globale et étapes ──
    @staticmethod
    def _step_key(job: Job) -> str:
        """Étape d'un fichier : copie, ou famille de son profil d'encodage."""
        if job.passthrough or job.item.kind == OTHER_KIND:
            return "copy"
        return job.profile.kind

    def _plan_steps(self, jobs: list[Job]) -> list[tuple[str, str, list[Job]]]:
        """Répartit la file en étapes (clé, libellé, fichiers) et initialise les deux progressions.

        La barre compte les fichiers à parts égales : ses segments suivent exactement les effectifs.
        Le temps restant utilise en plus un coût pondéré par la taille et la famille (STEP_WEIGHT),
        pour qu'une longue vidéo ne soit pas estimée comme une copie instantanée.
        """
        labels = {"copy": self.tr("Copies"), "image": self.tr("Images"),
                  "audio": self.tr("Audios"), "video": self.tr("Vidéos")}
        grouped: dict[str, list[Job]] = {key: [] for key in STEP_ORDER}
        for job in jobs:
            grouped[self._step_key(job)].append(job)
        with self._track_lock:
            self._fractions = {job.index: 0.0 for job in jobs}
            self._done_units = 0.0
            self._total_jobs = len(jobs) or 1
            self._weights = {job.index: max(1.0, float(job.item.size)) * STEP_WEIGHT[self._step_key(job)]
                             for job in jobs}
            self._weighted = 0.0
            self._total_weight = sum(self._weights.values()) or 1.0
            self._last_pct = 0
        self._started = time.monotonic()
        self._last_status = float("-inf")
        steps = [(key, labels[key], grouped[key]) for key in STEP_ORDER if grouped[key]]
        self.steps_planned.emit([(key, label, len(group)) for key, label, group in steps])
        return steps

    def _publish_progress(self, job: Job, fraction: float, *, final: bool = False) -> None:
        """Avance la barre globale ; elle ne recule jamais et ne dépasse 99 % qu'à la toute fin."""
        fraction = max(0.0, min(1.0, float(fraction)))
        with self._track_lock:
            old = self._fractions.get(job.index, 0.0)
            if fraction <= old:
                return
            self._fractions[job.index] = fraction
            self._done_units += fraction - old
            self._weighted += (fraction - old) * self._weights.get(job.index, 0.0)
            previous_pct = self._last_pct
            pct = max(self._last_pct, min(99, int(self._done_units / self._total_jobs * 100)))
            self._last_pct = pct
        if pct != previous_pct:
            self.emit_progress(pct, 100, "")
        self._publish_status(force=final)

    def _finish_job(self, job: Job) -> None:
        """Fichier terminé (réussi ou non) : sa part compte entièrement dans la barre."""
        self._publish_progress(job, 1.0, final=True)

    def _publish_status(self, force: bool = False) -> None:
        """Libellé d'étape sous le tableau : « Étape 2/4 · Images — 12/340 · reste ~1 min 20 s »."""
        now = time.monotonic()
        if not force and now - self._last_status < STATUS_INTERVAL:
            return
        self._last_status = now
        label, number, steps, count, counter = self._step
        if not label:
            return
        with self._track_lock:
            # Le temps restant est pondéré par le coût des fichiers, pas par leur simple nombre.
            fraction = self._weighted / self._total_weight
        elapsed = max(0.0, now - self._started)
        parts = [self.tr("Étape {number}/{steps} · {label}").format(number=number, steps=steps, label=label),
                 f"{counter['done']}/{count}"]
        if fraction > 0.02 and elapsed > 2:
            remaining = elapsed * (1.0 - fraction) / fraction
            if remaining >= 1:
                parts.append(self.tr("reste ~{time}").format(time=format_duration(remaining)))
        self.emit_status(" — ".join(parts))

    # ── Traitement ──
    def _has_bwdif(self) -> bool:
        """Vrai si ce FFmpeg expose le filtre de désentrelacement (liste inconnue : on tente)."""
        filters = self._available_filters()
        return filters is None or "bwdif" in filters

    def _mono_script_option(self) -> str | None:
        """Option qui fait lire un graphe de filtre depuis un fichier, ou None si aucune ne marche.

        FFmpeg 6 et 7 acceptent `-filter_complex_script`, FFmpeg 9 l'a retirée au profit de
        `-/filter_complex`. Une sonde minuscule (0,05 s de silence) tranche pour ce binaire ; le résultat
        est gardé pour ce lot.
        """
        with self._mono_script_lock:
            if self._mono_script_option_loaded:
                return self._mono_script_option_value
            chosen: str | None = None
            probe: Path | None = None
            try:
                handle, name = tempfile.mkstemp(prefix="azimut_filter_probe_", suffix=".txt")
                os.close(handle)
                probe = Path(name)
                probe.write_text("[0:a]anull[a]", encoding="utf-8")
                for option in engine.FILTER_SCRIPT_OPTIONS:
                    self.check_cancelled()
                    res = self.run_process(
                        engine.build_filter_script_probe_command(self._ffmpeg, option, probe), timeout=30)
                    if res.cancelled or self.is_cancelled():
                        raise CancelledError()
                    if res.returncode == 0:
                        chosen = option
                        break
            except OSError as exc:
                _log.debug("Sonde du graphe de filtre impossible : %s", exc)
            finally:
                if probe is not None:
                    self._discard(probe)
            self._mono_script_option_loaded = True
            self._mono_script_option_value = chosen
            return chosen

    def do_work(self) -> object:
        """Verrouille les dossiers de sortie puis convertit ; un dossier occupé arrête le lot proprement."""
        multi = len({str(i.root) for i in self._items if i.root is not None}) > 1
        bases: set[Path] = set()
        for item in self._items:
            base = engine._output_base(item, self._out_dir, multi)
            if base is not None:
                bases.add(base)
        unique: list[Path] = []
        seen: set[str] = set()
        for base in sorted(bases, key=lambda p: str(p).lower()):
            key = engine._resolved_key(base)
            if key not in seen:
                seen.add(key)
                unique.append(base)
        with ExitStack() as stack:
            try:
                for base in unique:
                    stack.enter_context(folder_lock(base))
            except FolderLockError as exc:
                self.emit_log("ERR", f"{exc} Aucune conversion n'a été lancée.")
                self.error_count = max(1, len(self._items))
                self.set_summary(QT_TRANSLATE_NOOP(
                    "ConvertWorker", "Conversion impossible : {reason}"), reason=str(exc))
                self.notification_summary = conversion_notification(ok=0, errors=self.error_count)
                return {"skipped": 0, "unsupported": 0, "kept": 0, "copied": 0, "locked": True}
            return self._do_work_locked()

    def _do_work_locked(self) -> object:
        if self._encoders is None:
            self._encoders = detect_encoders(self, self._ffmpeg)
            self._hardware_failed = probe_hardware(self, self._ffmpeg, self._encoders or frozenset())
        self.check_cancelled()
        # Désentrelacement effectif : réglage demandé, et filtre réellement présent. La décision est prise
        # une seule fois pour tout le lot, afin que l'empreinte enregistrée dans le manifeste soit celle
        # que le prochain passage recalculera (sinon « Déjà converti » ne correspondrait jamais).
        if self._options.deinterlace and any(i.kind == "video" for i in self._items) and not self._has_bwdif():
            self._deinterlace = False
            self.emit_log("WARN", "Ce FFmpeg n'expose pas le filtre bwdif : les vidéos entrelacées garderont "
                                  "leurs hachures. Mettez FFmpeg à jour pour les désentrelacer.")
        multi = len({str(i.root) for i in self._items if i.root is not None}) > 1
        bases = {engine._output_base(i, self._out_dir, multi) for i in self._items}
        bases.discard(None)
        manifests = {base: engine.load_manifest(base) for base in bases}
        with self._pending_lock:
            self._manifest_pending = 0
            self._manifest_pending_jobs.clear()
            self._manifest_flush = time.monotonic()
        with self._manifest_lock:
            self._manifest_full_bases.clear()
        mono_map = self._options.mono_repair if isinstance(self._options.mono_repair, Mapping) else {}
        mono_keys = {key for key, intervals in mono_map.items() if engine.clean_mono_intervals(intervals)}
        video_profile = self._profiles.get("video")
        if video_profile is not None and video_profile.audio_copy:
            mono_keys = set()                          # piste copiée : aucun recentrage possible
        copied_families = [k for k in ("image", "audio") if self._profiles.get(k) is not None
                           and self._profiles[k].file_copy]
        if copied_families and self._options.strip_metadata:
            self.emit_log("WARN", "Retirer les métadonnées : les fichiers en « Copie telle quelle » sont "
                                  "recopiés tels quels, métadonnées comprises.")
        if copied_families and self._options.takeout:
            self.emit_log("INFO", "Fichiers en « Copie telle quelle » : les dates et positions Takeout ne sont pas "
                                   "réinjectées dans ces copies ; leurs JSON sont recopiés.")
        jobs = engine.plan_jobs(self._items, self._profiles, self._out_dir, self._encoders,
                                name_ext=self._options.name_ext, manifests=manifests,
                                hardware_failed=self._hardware_failed,
                                deinterlace=self._deinterlace,
                                strip_metadata=self._options.strip_metadata,
                                mono_repair=mono_keys, cancel=self.is_cancelled)
        self.check_cancelled()
        self._verify_passthrough_jobs(jobs)
        companions = self._json_companions(jobs)
        deferred_ids = set(companions)
        todo: list[Job] = []
        warned: set[str] = set()
        stats = {"skipped": 0, "unsupported": 0, "kept": 0, "copied": 0}
        for n, job in enumerate(jobs, 1):
            if n % 256 == 0:
                self.check_cancelled()
            if job.state == STATE_PENDING:
                todo.append(job)
                continue
            if job.state == STATE_SKIPPED:
                stats["skipped"] += 1
                values: dict = {"state": job.state}
                size = self._output_size(job)
                if size is not None:
                    values["size_out"] = size
                self.job_updated.emit(job.index, values)
                continue
            self._set_state(job, job.state)
            if job.state == STATE_JSON_OMITTED:
                continue                                    # volontaire : compté à part, jamais vérifié dans la sortie
            if job.state == STATE_UNSUPPORTED:
                stats["unsupported"] += 1
                self.emit_log("WARN", f"{job.item.path.name} : {job.message or 'format non pris en charge'}, ignoré.")
            elif job.state == STATE_NO_ENCODER:
                self.error_count += 1
                if job.profile.id not in warned:
                    warned.add(job.profile.id)
                    self.emit_log("ERR", job.message)
        total = len(todo)
        self._warn_manifest_capacity(todo, manifests)
        self.emit_log("INFO", f"{total} fichier(s) à convertir, {stats['skipped']} déjà converti(s).")
        if self._options.takeout and self._exiftool is None:
            self.emit_log("WARN", "ExifTool introuvable : les dates et positions Takeout ne seront pas écrites "
                                  "dans les fichiers (seule la date du fichier est réalignée).")
        steps = self._plan_steps(todo)
        self.emit_progress(0, 100, "")
        self.emit_status("")                           # chaque étape publiera son libellé
        stats_lock = threading.Lock()

        def process(job: Job) -> None:
            self.wait_if_paused()
            self.check_cancelled()
            if self._options.memory_guard:
                self.wait_for_memory()
            name = job.item.path.name
            self._set_state(job, STATE_RUNNING, 0)
            try:
                if job.output_base is not None and self._manifest_base_full(job.output_base):
                    raise RuntimeError("manifeste de reprise saturé : conversion arrêtée pour ne pas perdre la reprise.")
                outcome = self._convert_one(job)
            except CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — un fichier en échec ne doit pas arrêter le lot
                self.emit_log("ERR", f"{name} : {exc}")
                self._set_state(job, STATE_ERROR)
                outcome = "error"
            with stats_lock:
                if outcome == "ok":
                    self.ok_count += 1
                elif outcome == "kept":
                    self.ok_count += 1
                    stats["kept"] += 1
                elif outcome == "copied":
                    self.ok_count += 1
                    stats["copied"] += 1
                elif outcome == "unsupported":
                    stats["unsupported"] += 1
                else:
                    self.error_count += 1
                    if not self._has_problem("SONDE", job.item):
                        self._problem("ERREUR", job.item)
                with self._step_lock:
                    self._step[4]["done"] += 1
            if outcome in ("ok", "kept", "copied"):
                with self._pending_lock:
                    self._manifest_pending_jobs.append(job)
                    self._manifest_pending += 1
                    due = (self._manifest_pending >= 25
                           or time.monotonic() - self._manifest_flush >= 5.0)
                    if due:
                        pending = list(self._manifest_pending_jobs)
                        self._manifest_pending_jobs.clear()
                        self._manifest_pending = 0
                        self._manifest_flush = time.monotonic()
                if due:
                    self._save_manifests(jobs, manifests, only_job=pending)
            self._finish_job(job)

        if todo:
            self.emit_log("INFO", self.tr(
                "Parallélisme : copies {copy} · images {image} · audios {audio} · vidéos {video} "
                "fichier(s) à la fois.").format(**self._parallel_by_kind))
            cpus = os.cpu_count() or 1
            for kind, name in (("video", self.tr("vidéo")), ("image", self.tr("image"))):
                count = self._parallel_by_kind.get(kind, 1)
                per_file = getattr(self._profiles.get(kind), "threads", 0)
                if count > 1 and per_file and count * per_file > cpus:
                    self.emit_log("WARN", self.tr(
                        "Parallélisme {kind} : {count} × {threads} threads pour {cpus} cœur(s) ; réduisez le "
                        "nombre de fichiers simultanés ou le réglage Threads pour éviter la surcharge.")
                        .format(kind=name, count=count, threads=per_file, cpus=cpus))
        self._exiftool_batch = True
        try:
            with deferred_dir_sync():
                if todo:
                    for number, (key, label, step_jobs) in enumerate(steps, 1):
                        self.check_cancelled()
                        workers = self._parallel_by_kind.get(key, 1)
                        self._step = (label, number, len(steps), len(step_jobs), {"done": 0})
                        self._publish_status(force=True)
                        self.emit_log("INFO", self.tr(
                            "Étape {number}/{steps} : {label} ({count} fichier(s), {parallel} en parallèle).")
                            .format(number=number, steps=len(steps), label=label, count=len(step_jobs),
                                    parallel=workers))
                        if workers <= 1:
                            for job in step_jobs:
                                if job.index in deferred_ids:
                                    continue
                                process(job)
                        else:
                            # Le pool ne publie pas son propre compteur : la barre reste celle du lot entier.
                            self.map_parallel(process, [j for j in step_jobs if j.index not in deferred_ids],
                                              workers=workers, report_progress=False)
                        # Après chaque famille : un plantage ne perd pas l'état des sorties déjà produites.
                        self._save_pending_manifests(jobs, manifests)
                    if deferred_ids and not self.is_cancelled():
                        self._resolve_json_companions(jobs, companions, process)
                        self._save_pending_manifests(jobs, manifests)
                if todo:
                    self.emit_progress(100, 100, "")       # une seule traversée de 0 à 100 % pour tout le lot
            missing = self._verify(jobs)
        finally:
            self._exiftool_batch = False
            self._close_exiftool_sessions()
            self._write_problems(jobs)
            self._save_pending_manifests(jobs, manifests)
        gain = self._bytes_in - self._bytes_out
        omitted = self._json_omitted
        self.set_summary(
            QT_TRANSLATE_NOOP(
                "ConvertWorker",
                "{ok} converti(s), {copied} copié(s), {kept} source(s) conservée(s), {skipped} déjà "
                "converti(s), {unsupported} non pris en charge, {errors} erreur(s) ; gain : {gain}"),
            ok=self.ok_count, copied=stats["copied"], kept=stats["kept"],
            skipped=stats["skipped"], unsupported=stats["unsupported"],
            errors=self.error_count, gain=format_size(max(gain, 0)))
        if self._options.takeout:
            self.add_summary(QT_TRANSLATE_NOOP(
                "ConvertWorker", " ; métadonnées Takeout : {ok}, sans JSON : {missing}"),
                ok=self._meta_ok, missing=self._no_json)
        if omitted:
            self.add_summary(QT_TRANSLATE_NOOP(
                "ConvertWorker", " ; JSON Takeout non recopiés : {count}"), count=omitted)
        if self._metadata_copied:
            self.add_summary(QT_TRANSLATE_NOOP(
                "ConvertWorker", " ; métadonnées d'origine recopiées : {count}"),
                count=self._metadata_copied)
        if self._metadata_skipped:
            self.add_summary(QT_TRANSLATE_NOOP(
                "ConvertWorker", " ; métadonnées non recopiées : {count}"),
                count=self._metadata_skipped)
        if self._ignored_audio_tracks:
            self.add_summary(QT_TRANSLATE_NOOP(
                "ConvertWorker", " ; pistes audio ignorées : {count}"),
                count=self._ignored_audio_tracks)
        if self._ignored_sub_tracks:
            self.add_summary(QT_TRANSLATE_NOOP(
                "ConvertWorker", " ; sous-titres ignorés : {count}"),
                count=self._ignored_sub_tracks)
        if self._takeout_unwritable:
            self.add_summary(QT_TRANSLATE_NOOP(
                "ConvertWorker", " ; champs Takeout non inscriptibles : {count}"),
                count=self._takeout_unwritable)
        self.notification_summary = conversion_notification(
            ok=self.ok_count, errors=self.error_count, skipped=stats["skipped"],
            unsupported=stats["unsupported"], missing=missing, gain=max(gain, 0))
        self.emit_log("OK" if not self.error_count and not missing else "WARN", self.summary)
        stats["missing"] = missing
        return stats

    def _passthrough_problem(self, job: Job) -> str | None:
        """Vérifie le contenu réel d'une copie « déjà au format » ; None si la copie est sûre.

        Le suffixe ne prouve rien : un WebM VP9 nommé ``.webm`` ne doit pas être copié sous un profil
        AV1 + Opus, un HEIC factice ne doit pas être copié comme HEIC, ni un AVIF renommé. Le verdict
        est mémorisé avec la taille et le mtime : la première passe de contrôle et la conversion ne
        lancent qu'une seule sonde FFprobe par source inchangée.
        """
        src, profile = job.item.path, job.profile
        if job.item.kind == OTHER_KIND or profile.file_copy:
            return None
        try:
            st = src.stat()
            stamp = (int(st.st_size), int(st.st_mtime_ns))
        except OSError:
            stamp = (int(job.item.size), int(job.item.mtime * 1_000_000_000))
        cache_key = f"{profile.id}\0{engine.path_key(src)}"
        with self._passthrough_lock:
            cached = self._passthrough_cache.get(cache_key)
            if cached is not None and cached[0] == stamp[0] and cached[1] == stamp[1]:
                return cached[2]
        problem: str | None = None
        if profile.id == "image_heic":
            if not imaging.looks_like_heif(src):
                problem = "contenu HEIC non reconnu"
        elif profile.kind == "image" and advanced.family(profile) == "av1":
            info = self._media_probe(src)
            if info is None:
                problem = "contenu AVIF illisible"
            elif info.video_codec != "av1" or "avif" not in info.format_name:
                problem = (f"contenu réel {info.video_codec or 'inconnu'} "
                           f"({info.format_name or 'conteneur inconnu'}) au lieu d'AVIF")
            elif info.audio_total:
                problem = "pistes audio dans un fichier AVIF"
        elif profile.kind == "video" and profile.out_ext.lower() == ".webm":
            info = self._media_probe(src)
            if info is None:
                problem = "contenu WebM illisible"
            elif "webm" not in info.format_name:
                problem = f"conteneur réel {info.format_name or 'inconnu'} au lieu de WebM"
            elif info.video_codec != "av1":
                problem = f"vidéo {info.video_codec or 'inconnue'} au lieu d'AV1"
            elif info.audio_total > len(info.audio):
                problem = "piste audio illisible"
            else:
                for stream in info.audio:
                    codec = str(stream.get("codec_name") or "").lower()
                    if codec != "opus":
                        problem = f"audio {codec or 'inconnu'} au lieu d'Opus"
                        break
                    if int(stream.get("channels") or 0) == 1:
                        problem = "audio mono (WebM exige la stéréo)"
                        break
        with self._passthrough_lock:
            self._passthrough_cache[cache_key] = (stamp[0], stamp[1], problem)
        return problem

    def _verify_passthrough_jobs(self, jobs: list[Job]) -> None:
        """Transforme en réencodage toute copie « déjà au format » dont le contenu réel ne convient pas."""
        candidates = [job for job in jobs if job.state == STATE_PENDING and job.passthrough]
        if not candidates:
            return
        total = len(candidates)
        self.emit_status(self.tr("Vérification des fichiers déjà au format…"))

        def check_job(job: Job) -> str | None:
            self.wait_if_paused()
            self.check_cancelled()
            try:
                return self._passthrough_problem(job)
            except CancelledError:
                raise
            except InterruptedError as exc:
                raise CancelledError() from exc
            except Exception as exc:  # noqa: BLE001 - un contrôle impossible ne doit jamais autoriser la copie
                return f"contrôle du contenu impossible ({exc})"

        problems = self.map_parallel(check_job, candidates, workers=4, report_progress=False)
        for job, problem in zip(candidates, problems, strict=True):
            self.check_cancelled()
            if problem is None:
                continue
            job.passthrough = False
            self.emit_log("INFO", f"{job.item.path.name} : {problem} ; réencodage au lieu de la copie.")
        if total > 1 and not self.is_cancelled():
            self.emit_status(self.tr("Vérification des fichiers déjà au format : {done}/{total}")
                             .format(done=total, total=total))

    def _json_companions(self, jobs: list[Job]) -> dict[int, list[int]]:
        """JSON Takeout candidats à ne pas copier, associés aux médias dont l'injection décidera.

        Le JSON reste un travail de copie normal jusqu'à la fin : il n'est marqué « JSON non copié »
        qu'après une réinjection réussie dans un fichier produit modifiable. Un média déjà converti
        lors d'un passage précédent (``STATE_SKIPPED``) n'est jamais considéré comme consommé : la
        sortie existante n'est pas modifiée, donc son JSON est recopié. Tout échec, source conservée,
        retrait des métadonnées, profil « Copie telle quelle » ou format non inscriptible le laisse copié.
        """
        if not (self._options.takeout and self._options.skip_takeout_json) or self._options.strip_metadata:
            return {}
        if self._exiftool is None:
            # Sans ExifTool, date et position ne sont PAS écrites dans les fichiers : le JSON est alors la seule
            # trace de ces données dans la sortie, on ne l'écarte donc jamais.
            self.emit_log("WARN", "ExifTool introuvable : les JSON Takeout sont recopiés dans la sortie "
                                  "(leurs données n'étant pas écrites dans les fichiers).")
            return {}
        json_jobs = {engine.path_key(job.item.path): job for job in jobs
                     if job.item.kind == OTHER_KIND and job.state == STATE_PENDING}
        if not json_jobs:
            return {}
        companions: dict[int, list[int]] = {}
        self.emit_status(self.tr("Analyse des JSON Takeout…"))
        seen = 0
        for job in jobs:
            if job.item.kind == OTHER_KIND or job.state != STATE_PENDING or job.profile.file_copy:
                continue                                    # copie pure : le JSON reste copié tel quel
            self.check_cancelled()
            folder = job.item.path.parent
            index = self._dir_index(folder)
            js = index.find(job.item.path)
            if js is None:
                continue
            json_job = json_jobs.get(engine.path_key(js))
            if json_job is None:
                continue
            seen += 1
            if seen == 1 or seen % 100 == 0:
                self.emit_status(self.tr("Analyse des JSON Takeout : {done} JSON…").format(done=seen))
            sc = self._load_sidecar(js)
            if sc is not None and (sc.taken is not None or sc.has_gps):
                companions.setdefault(json_job.index, []).append(job.index)
        return companions

    def _companion_consumed(self, job: Job) -> bool:
        """Vrai si le compagnon média justifie de ne pas recopier son JSON."""
        if self._output_path(job) is None:
            return False
        if job.state in (STATE_DONE, STATE_COPIED) and not self._options.strip_metadata:
            with self._lock:
                return job.index in self._takeout_injected
        return False

    def _resolve_json_companions(self, jobs: list[Job], companions: dict[int, list[int]], process) -> None:
        """Après les médias, omet les JSON consommés et copie les autres (jamais de suppression)."""
        if not companions:
            return
        current = self._step
        self._step = (self.tr("JSON Takeout"),
                      current[1] if current[1] else 1,
                      current[2] if current[2] else 1,
                      len(companions), {"done": 0})
        self._publish_status(force=True)
        to_copy: list[Job] = []
        for json_index, media_indexes in companions.items():
            if self.is_cancelled():
                return
            job = jobs[json_index]
            if job.state != STATE_PENDING:
                continue
            if all(self._companion_consumed(jobs[m]) for m in media_indexes):
                job.state = STATE_JSON_OMITTED
                job.message = "Données déjà réinjectées dans le média converti ; JSON laissé dans la source."
                self.job_updated.emit(job.index, {"state": STATE_JSON_OMITTED})
                with self._lock:
                    self._json_omitted += 1
                with self._step_lock:
                    self._step[4]["done"] += 1
                self._finish_job(job)
            else:
                to_copy.append(job)
        if to_copy:
            workers = max(1, self._parallel_by_kind.get("copy", 1))
            if workers > 1:
                self.map_parallel(process, to_copy, workers=workers, report_progress=False)
            else:
                for job in to_copy:
                    process(job)

    # ── Contrôle final et liste des problèmes ──
    def _verify(self, jobs: list[Job]) -> int:
        """Chaque fichier traité doit avoir son équivalent dans la sortie."""
        checked = [j for j in jobs if j.state in (STATE_DONE, STATE_KEPT, STATE_COPIED, STATE_SKIPPED)]
        if self.is_cancelled() or not checked:
            return 0
        absent = [j for j in checked
                  if not any(p is not None and p.exists() for p in (j.final, j.dest, j.copy_dest))]
        if not absent:
            self.emit_log("OK", f"Contrôle final : {len(checked)} / {len(checked)} fichiers présents dans la sortie.")
            return 0
        self.emit_log("ERR", f"Contrôle final : {len(absent)} fichier(s) sur {len(checked)} absents de la sortie — "
                             "ne supprimez pas vos originaux.")
        for j in absent[:20]:
            self.emit_log("WARN", f"   absent : {j.item.rel.as_posix()}")
        for j in absent:
            self._problem("ABSENT", j.item)
        return len(absent)

    def _write_problems(self, jobs: list[Job]) -> None:
        if not self._problems:
            return
        first = next((j for j in jobs if j.dest is not None), None)
        if first is None:
            return
        base = self._out_dir or (engine.default_output_dir(first.item.root) if first.item.root else None)
        if base is None:
            return
        path = base / f"azimut_convert_{datetime.now():%Y-%m-%d_%H-%M-%S}_problemes.txt"

        def clean(value: str) -> str:
            return str(value).replace("\t", " ").replace("\r", " ").replace("\n", " ")

        text = ("TYPE\tFICHIER (relatif au dossier source)\n"
                + "".join(f"{clean(k)}\t{clean(rel)}\n" for k, rel in self._problems))
        try:
            base.mkdir(parents=True, exist_ok=True)
            # Écriture atomique par fichier temporaire (créé en 0600) puis remplacement : jamais de
            # droits ouverts aux autres comptes et jamais d'écriture à travers un lien substitué.
            atomic_write_text(path, text)
            self.emit_log("WARN", f"Fichiers à vérifier : {path}")
        except OSError as exc:
            self.emit_log("WARN", f"Liste des problèmes non enregistrée ({exc}).")

    def _manifest_base_full(self, base: Path) -> bool:
        with self._manifest_lock:
            return base in self._manifest_full_bases

    def _warn_manifest_capacity(self, todo: list[Job], manifests: dict[Path, dict]) -> None:
        """Avertit avant le lancement si le manifeste de reprise approche son plafond."""
        additions: dict[Path, int] = {}
        for job in todo:
            base = job.output_base
            if base is None or job.dest is None:
                continue
            current = manifests.get(base, {})
            key = engine.manifest_key(job.final or job.dest, base)
            if key in current:
                continue                                     # remplacement : pas de nouvelle entrée
            rec = {"profile": "0" * 16, "source": str(job.item.path),
                   "source_size": job.item.size, "source_mtime": 0.0,
                   "dest_size": 0, "dest_mtime_ns": 0}
            entry_bytes = len(engine._encode_manifest_json({key: rec})) - 2 + 1
            additions[base] = additions.get(base, 0) + entry_bytes
        for base, added in additions.items():
            current = manifests.get(base, {})
            current_bytes = len(engine._encode_manifest_json(current)) if current else 2
            estimated = current_bytes + added
            if estimated >= int(engine.MAX_MANIFEST_BYTES * 0.8):
                self.emit_log(
                    "WARN",
                    f"Manifeste de reprise volumineux ({base}) : environ {format_size(estimated)} "
                    f"pour une limite de {format_size(engine.MAX_MANIFEST_BYTES)} ; les sorties non "
                    "enregistrées pourraient être reconverties au prochain passage.")

    # ── Un fichier ──
    def _take_pending_manifest_jobs(self) -> list[Job]:
        with self._pending_lock:
            pending = list(self._manifest_pending_jobs)
            self._manifest_pending_jobs.clear()
            self._manifest_pending = 0
            self._manifest_flush = time.monotonic()
        return pending

    def _requeue_manifest_jobs(self, failed: list[Job]) -> None:
        if not failed:
            return
        with self._pending_lock:
            self._manifest_pending_jobs.extend(failed)
            self._manifest_pending += len(failed)

    def _save_pending_manifests(self, jobs: list[Job], manifests: dict[Path, dict]) -> None:
        """Rattrapage court : n'enregistre que les travaux encore en attente (fin de famille, finally)."""
        if not manifests:
            return
        pending = self._take_pending_manifest_jobs()
        if pending:
            self._save_manifests(jobs, manifests, only_job=pending)

    def _save_manifests(self, jobs: list[Job], manifests: dict[Path, dict], *,
                        only_job: Job | Collection[Job] | None = None) -> None:
        """Enregistre l'état des sorties réellement produites (profil, source, taille).

        Sans ``only_job``, traite tous les travaux fournis (contrat public). Les appels par lots
        passent ``only_job`` ; le rattrapage interne passe par ``_save_pending_manifests`` pour ne
        repasser que les travaux en attente. La file est protégée par ``_pending_lock``, distinct
        du verrou d'écriture ``_manifest_lock``.
        """
        if not manifests:
            return
        if only_job is None:
            targets = list(jobs)
        elif isinstance(only_job, Job):
            targets = [only_job]
        else:
            targets = list(only_job)
        eligible = [job for job in targets
                    if job.dest is not None and job.final is not None
                    and job.state in (STATE_DONE, STATE_KEPT, STATE_COPIED)
                    and engine.path_key(job.final) != engine.path_key(job.item.path)]
        if not eligible:
            return
        grouped: dict[Path, list[Job]] = {}
        for job in eligible:
            if job.output_base in manifests:
                grouped.setdefault(job.output_base, []).append(job)
                continue
            for base in manifests:                             # repli si output_base ne correspond pas
                try:
                    job.final.relative_to(base)
                except ValueError:
                    continue
                grouped.setdefault(base, []).append(job)
        failed: list[Job] = []
        with self._manifest_lock:
            for base, current in list(manifests.items()):
                base_targets = grouped.get(base)
                if not base_targets:
                    continue
                updated = dict(current)
                changed = False
                changed_jobs: list[Job] = []
                for job in base_targets:
                    try:
                        job.final.relative_to(base)
                    except ValueError:
                        continue
                    try:
                        st = job.final.stat()
                    except OSError:
                        continue
                    size = st.st_size
                    key = engine.manifest_key(job.final, base)
                    rec = {"profile": engine.fingerprint_for(job, self._deinterlace,
                                                             self._options.strip_metadata),
                           "source": str(job.item.path),
                           "source_size": job.item.size, "source_mtime": job.item.mtime,
                           "dest_size": size, "dest_mtime_ns": st.st_mtime_ns}
                    if updated.get(key) != rec:
                        updated[key] = rec
                        changed = True
                        changed_jobs.append(job)
                if not changed or base in self._manifest_full_bases:
                    continue
                try:
                    engine.save_manifest(base, updated, locked=True)
                    manifests[base] = updated
                except engine.ManifestTooLargeError as exc:
                    self._manifest_full_bases.add(base)
                    self.emit_log(
                        "ERR",
                        f"Manifeste de reprise saturé ({base}) : {exc} Les conversions suivantes "
                        "de ce dossier sont arrêtées pour ne pas perdre la reprise.")
                except OSError as exc:
                    failed.extend(changed_jobs)               # rattrapage en fin de famille / finally
                    self.emit_log("WARN", f"État de reprise non enregistré ({base}) : {exc}")
        self._requeue_manifest_jobs(failed)

    def _convert_one(self, job: Job) -> str:
        """Convertit un fichier. Renvoie « ok », « kept », « copied », « unsupported » ou « error »."""
        src, dest, profile = job.item.path, job.dest, job.profile
        if dest is None:
            self.emit_log("ERR", f"{src.name} : dossier de sortie non défini.")
            self._set_state(job, STATE_ERROR)
            return "error"
        if self._refuse_outside_output(job, dest):
            return "error"
        try:
            source_mode = os.lstat(src).st_mode
        except OSError as exc:
            self.emit_log("ERR", f"{src.name} : source illisible ({exc}).")
            self._set_state(job, STATE_ERROR)
            return "error"
        if not stat.S_ISREG(source_mode):
            # Un lien symbolique ou un objet spécial (FIFO, périphérique) n'est jamais converti.
            self.emit_log("ERR", f"{src.name} : lien symbolique ou fichier spécial refusé.")
            self._set_state(job, STATE_ERROR)
            return "error"
        dest.parent.mkdir(parents=True, exist_ok=True)
        is_other = job.item.kind == OTHER_KIND
        if not is_other and not job.passthrough and self._is_empty_file(src):
            self.emit_log("ERR", f"{src.name} : fichier vide (0 octet), rien à convertir. Original conservé.")
            self._set_state(job, STATE_ERROR)
            return "error"
        sidecar = (self._sidecar_for(job.item)
                   if self._options.takeout and not is_other and not profile.file_copy else None)
        if is_other:
            outcome = self._copy(job, dest, "ni image, ni vidéo, ni audio")
        elif profile.file_copy:
            outcome = self._copy(job, dest, "copie sans conversion")
        elif job.passthrough and not job.mono_repair:
            problem = self._passthrough_problem(job)
            if problem is not None:
                job.passthrough = False
                self.emit_log("INFO", f"{src.name} : {problem} ; réencodage au lieu de la copie.")
                outcome = (self._convert_image(job, sidecar) if profile.kind == "image"
                           else self._convert_stream(job, sidecar))
            else:
                outcome = self._copy(job, dest, f"déjà au format {profile.out_ext}")
        elif profile.kind == "image":
            outcome = self._convert_image(job, sidecar)
        else:
            outcome = self._convert_stream(job, sidecar)
        if outcome in ("ok", "kept", "copied") and job.final is not None:
            if (self._options.takeout and not is_other and not profile.file_copy
                    and not self._options.strip_metadata):
                if self._refuse_outside_output(job, job.final):
                    return "error"
                try:
                    injected = self._inject(job, sidecar)
                    self.check_cancelled()
                except CancelledError:
                    self._discard_new_output(job)
                    raise
                if injected:
                    with self._lock:
                        self._takeout_injected.add(job.index)
                elif job.state == STATE_ERROR:
                    return "error"
            # Après la réinjection : ExifTool peut changer la taille du fichier final.
            self._publish_output_size(job)
        return outcome

    @staticmethod
    def _is_empty_file(path: Path) -> bool:
        try:
            return path.lstat().st_size == 0
        except OSError:
            return False                                    # illisible : laisser FFmpeg donner le vrai diagnostic

    def _copy_file(self, src: Path, dst: Path, *, on_progress: Callable[[float], None] | None = None,
                   total: int | None = None) -> None:
        """Copie par blocs : « Annuler » répond et la progression avance même sur plusieurs Go.

        La source est ouverte comme fichier régulier (ni lien ni FIFO) et la lecture est bornée
        à la taille constatée à l'ouverture : une source qui grandit ou rétrécit est refusée.
        """
        fd = open_regular_fd(src)
        try:
            fin = os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise
        with fin, open(dst, "wb") as fout:
            st = os.fstat(fin.fileno())
            expected = st.st_size
            written = 0
            while written <= expected:
                self.check_cancelled()
                chunk = fin.read(min(1024 * 1024, expected - written + 1))
                if not chunk:
                    break
                fout.write(chunk)
                written += len(chunk)
                if written > expected:
                    raise OSError(f"fichier modifié pendant la copie : {src.name}")
                if on_progress is not None and total and total > 0:
                    on_progress(min(1.0, written / total))
            if written != expected:
                raise OSError(f"fichier tronqué pendant la copie : {src.name}")
        os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))
        try:
            # Droits ordinaires seulement : jamais setuid/setgid/sticky, et la copie reste modifiable
            # (ExifTool ou un remplacement doit pouvoir y écrire même si la source est en lecture seule).
            mode = (stat.S_IMODE(st.st_mode) & 0o777) | stat.S_IWUSR
            if stat.S_IMODE(os.stat(dst).st_mode) != mode:
                os.chmod(dst, mode)
        except OSError as exc:
            _log.debug("Droits de la copie non ajustés (%s) : %s", dst, exc)
        if on_progress is not None:
            on_progress(1.0)

    def _copy(self, job: Job, target: Path, why: str) -> str:
        """Copie la source telle quelle (déjà au bon format, multi-images…)."""
        src = job.item.path
        if self._refuse_outside_output(job, target):
            return "error"
        part = engine.part_path(target)
        last = [-1]

        def progress(fraction: float) -> None:
            pct = min(99, int(fraction * 100))
            if pct != last[0]:
                last[0] = pct
                self.job_updated.emit(job.index, {"progress": pct})
                self._publish_progress(job, fraction * 0.99)

        try:
            self._copy_file(src, part, on_progress=progress, total=job.item.size)
            final = self._publish(job, part, target)        # jamais d'écrasement, sauf notre propre sortie
        except CancelledError:
            self._discard(part)
            raise
        except OSError as exc:
            self._discard(part)
            self.emit_log("ERR", f"{src.name} : copie impossible ({exc}).")
            self._set_state(job, STATE_ERROR)
            return "error"
        job.final = final
        self._add_bytes(job.item.size, job.item.size)
        self._set_state(job, STATE_COPIED, 100)
        self.emit_log("INFO", f"{src.name} copié ({why}).")
        return "copied"

    # ── Images ──
    def _convert_image(self, job: Job, sidecar: tk.Sidecar | None) -> str:
        src, dest, profile = job.item.path, job.dest, job.profile
        if dest is None:
            raise RuntimeError(f"{src.name} : dossier de sortie non défini.")
        if self._refuse_outside_output(job, dest):
            return "error"
        try:
            try:
                multiframe = imaging.is_multiframe(src, cancel=self.is_cancelled)
            except TypeError as exc:                    # doublure de test sans paramètre cancel
                if "cancel" not in str(exc):
                    raise
                multiframe = imaging.is_multiframe(src)
        except InterruptedError as exc:
            raise CancelledError() from exc
        if multiframe:                                         # GIF animé / TIFF multi-pages : rien ne doit se perdre
            if self._options.strip_metadata:
                self.emit_log("ERR", f"{src.name} : image à plusieurs vues ; retrait des métadonnées "
                                     "impossible sans perte, fichier non copié.")
                self._set_state(job, STATE_ERROR)
                return "error"
            return self._copy(job, job.copy_dest or dest.with_name(src.name), "images multiples")
        if profile.id == "image_heic":
            return self._convert_heic(job)
        tmp = engine.part_path(dest)
        prepared: Path | None = None
        alias_dir: Path | None = None
        self.job_updated.emit(job.index, {"progress": 5})
        self._publish_progress(job, 0.05)
        try:
            inp = src
            ext = src.suffix.lower()
            special = (ext in imaging.RAW_EXTS or ext in imaging.HEIF_EXTS
                       or ext in {".tif", ".tiff"})
            size: tuple[int, int] | None = None
            needs = False
            try:
                if special:
                    needs = imaging.needs_pillow(src, cancel=self.is_cancelled)
                else:
                    size, needs = imaging.image_info(src, cancel=self.is_cancelled)
            except InterruptedError as exc:
                raise CancelledError() from exc
            except Exception as exc:  # noqa: BLE001 - DecompressionBombError ou en-tête refusé
                self.emit_log("ERR", f"{src.name} : image trop grande pour être convertie ({exc}).")
                self._set_state(job, STATE_ERROR)
                return "error"
            if needs:
                try:
                    prepared = imaging.prepare_png(src, tmp.parent,
                                                   strip_metadata=self._options.strip_metadata,
                                                   cancel=self.is_cancelled)
                    inp = prepared
                    self.job_updated.emit(job.index, {"progress": 20})
                    self._publish_progress(job, 0.20)
                except RuntimeError as exc:
                    if "trop grande" in str(exc):
                        self.emit_log("ERR", f"{src.name} : {exc}.")
                        self._set_state(job, STATE_ERROR)
                        return "error"
                    self.emit_log("WARN", f"{src.name} : {exc}.")
                    self._set_state(job, STATE_UNSUPPORTED)
                    return "unsupported"
                except CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - image corrompue ou trop grande pour Pillow
                    if isinstance(exc, InterruptedError):
                        raise CancelledError() from exc
                    self.emit_log("ERR", f"{src.name} : développement de l'image impossible ({exc}).")
                    self._set_state(job, STATE_ERROR)
                    return "error"
                if not special:
                    try:
                        oriented = imaging.image_size(inp, cancel=self.is_cancelled)
                    except InterruptedError as exc:
                        raise CancelledError() from exc
                    except Exception:  # noqa: BLE001 - dimensions d'en-tête suffisent
                        oriented = None
                    if oriented is not None:
                        size = oriented
            else:
                try:
                    inp, alias_dir = engine.neutral_input(src, cancel=self.is_cancelled)   # nom contenant « % »
                except InterruptedError as exc:
                    raise CancelledError() from exc
                except OSError as exc:
                    self.emit_log("ERR", f"{src.name} : lecture impossible ({exc}).")
                    self._set_state(job, STATE_ERROR)
                    return "error"
            self.job_updated.emit(job.index, {"progress": 25})
            self._publish_progress(job, 0.25)
            if special:
                try:
                    size = imaging.image_size(inp, cancel=self.is_cancelled)
                except InterruptedError as exc:
                    raise CancelledError() from exc
                except Exception as exc:  # noqa: BLE001 - image au-delà de la borne de décodage
                    self.emit_log("ERR", f"{src.name} : image trop grande pour être convertie ({exc}).")
                    self._set_state(job, STATE_ERROR)
                    return "error"
            if size is None:
                # Format que ce Pillow ne sait pas ouvrir (JXL, AVIF sans plugin…) : FFprobe lit encore
                # les dimensions d'en-tête sans décoder l'image, pour appliquer la même borne de pixels.
                try:
                    info_probe = self._media_probe(inp)
                except CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - sonde indisponible : FFmpeg reste seul juge
                    info_probe = None
                if info_probe is not None and info_probe.width > 0 and info_probe.height > 0:
                    size = (info_probe.width, info_probe.height)
            if size is not None and pixels_exceed(*size):
                self.emit_log("ERR", f"{src.name} : image trop grande pour être convertie "
                                     f"({size[0]}×{size[1]} pixels).")
                self._set_state(job, STATE_ERROR)
                return "error"
            if size is not None:
                small = engine.av1_small_media_encoder(profile, self._encoders, *size)
                if small:
                    profile = replace(profile, video_encoders=(small,))
                    self.emit_log("INFO", f"{src.name} : petit média AV1 ({size[0]}×{size[1]}), "
                                          f"repli sur {small}.")
            presets = [profile.preset]
            if (profile.preset.isdigit() and "libsvtav1" in profile.video_encoders
                    and "libsvtav1" in (self._encoders or ("libsvtav1",))):
                presets += [str(p) for p in IMAGE_PRESET_FALLBACKS if p > int(profile.preset)]
            res = None
            progress_key = {"v": None}
            stall_retries = 0
            # Dossier de sortie contenant « % » : l'écriteur d'images de FFmpeg y lirait un motif de séquence.
            # On lance alors FFmpeg DANS ce dossier avec un nom relatif (« ./ » évite d'y voir un protocole).
            pattern_safe = "%" in str(tmp.parent) and Path(str(self._ffmpeg)).is_absolute()
            out_arg: Path | str = f".{os.sep}{tmp.name}" if pattern_safe else tmp
            run_cwd = tmp.parent if pattern_safe else None

            def on_line(line: str) -> None:
                if line.startswith(("out_time_us=", "out_time_ms=")):
                    progress_key["v"] = line

            def activity() -> object:
                try:
                    size = tmp.stat().st_size
                except OSError:
                    size = -1
                return (progress_key["v"], size)

            for i, preset in enumerate(presets):
                self.check_cancelled()
                try:
                    cmd = engine.build_command(replace(profile, preset=preset), inp, out_arg, ffmpeg=self._ffmpeg,
                                               encoders=self._encoders, lp_ok=self._lp_ok_value(),
                                               strip_metadata=self._options.strip_metadata)
                except engine.EncoderMissingError:
                    self.emit_log("ERR", self._missing_encoder_message(profile))
                    self._set_state(job, STATE_NO_ENCODER)
                    return "error"
                t0 = time.monotonic()
                res = self.run_process(cmd, on_stdout_line=on_line, timeout=600.0, nice=self._nice(),
                                       stall_timeout=IMAGE_STALL_FLOOR, activity=activity,
                                       capture_stdout=False, cwd=run_cwd)
                if res.cancelled or self.is_cancelled():
                    self._discard(tmp)
                    self._set_state(job, STATE_CANCELLED)
                    raise CancelledError()
                if res.stalled:
                    self._discard(tmp)
                    faster = presets[i + 1] if i + 1 < len(presets) else None
                    if faster is not None and not stall_retries:
                        stall_retries += 1
                        self.emit_log("WARN", f"{src.name} : encodage bloqué (aucun signe de vie pendant "
                                              f"{format_duration(IMAGE_STALL_FLOOR)}) ; nouvelle tentative avec "
                                              f"le preset plus rapide « {faster} ».")
                        continue
                    self.emit_log("ERR", f"{src.name} : encodage d'image bloqué (aucun signe de vie pendant "
                                         f"{format_duration(IMAGE_STALL_FLOOR)}) et arrêté.")
                    self._set_state(job, STATE_ERROR)
                    return "error"
                if res.returncode == 0 and not res.timed_out:
                    # Avant la publication : la taille contrôlée et comptée inclut les métadonnées.
                    if not self._options.strip_metadata and (prepared is not None or engine.carries_exif(tmp)):
                        self._copy_metadata(src, tmp, job.dest.name if job.dest else None, job=job)
                    return self._finish(job, tmp, t0)
                self._discard(tmp)
                if not any(k in res.stderr.lower() for k in RESOLUTION_ERRORS):
                    break
            return self._fail(job, res)
        finally:
            engine.drop_neutral_input(alias_dir)
            if prepared is not None:
                self._discard(prepared)
            self._discard(tmp)

    def _convert_heic(self, job: Job) -> str:
        """HEIC n'a pas d'encodeur FFmpeg : Pillow développe la source puis écrit le HEIC."""
        src, dest, profile = job.item.path, job.dest, job.profile
        if dest is None:
            raise RuntimeError(f"{src.name} : dossier de sortie non défini.")
        if self._refuse_outside_output(job, dest):
            return "error"
        if not imaging.heif_available():
            message = engine.missing_encoder_message(profile, self._encoders or (), self._hardware_failed)
            self.emit_log("ERR", message or f"{src.name} : pillow-heif non installé.")
            self._set_state(job, STATE_NO_ENCODER)
            return "error"
        tmp = engine.part_path(dest)
        self.job_updated.emit(job.index, {"progress": 5})
        self._publish_progress(job, 0.05)
        try:
            self.check_cancelled()
            try:
                with imaging.pillow_slot(cancel=self.is_cancelled):
                    try:
                        im = imaging.develop_image(src,
                                                    strip_metadata=self._options.strip_metadata,
                                                    for_png=False)
                    except RuntimeError as exc:
                        if "trop grande" in str(exc):
                            self.emit_log("ERR", f"{src.name} : {exc}.")
                            self._set_state(job, STATE_ERROR)
                            return "error"
                        self.emit_log("WARN", f"{src.name} : {exc}.")
                        self._set_state(job, STATE_UNSUPPORTED)
                        return "unsupported"
                    except CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001 - image corrompue ou trop grande pour Pillow
                        self.emit_log("ERR", f"{src.name} : développement de l'image impossible ({exc}).")
                        self._set_state(job, STATE_ERROR)
                        return "error"
                    self.check_cancelled()
                    self.job_updated.emit(job.index, {"progress": 45})
                    self._publish_progress(job, 0.45)
                    t0 = time.monotonic()
                    try:
                        imaging.save_heic_image(
                            im, tmp, profile.quality if profile.quality is not None else 80,
                            strip_metadata=self._options.strip_metadata)
                    except CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001 - encodeur HEIC absent ou image refusée
                        self.emit_log("ERR", f"{src.name} : écriture HEIC impossible ({exc}).")
                        self._set_state(job, STATE_ERROR)
                        return "error"
                    del im                                 # libère les pixels avant les métadonnées
            except InterruptedError as exc:
                raise CancelledError() from exc
            self.job_updated.emit(job.index, {"progress": 90})
            self._publish_progress(job, 0.90)
            if not self._options.strip_metadata:
                self._copy_metadata(src, tmp, job.dest.name if job.dest else None, job=job)
            return self._finish(job, tmp, t0)
        finally:
            self._discard(tmp)

    # ── Vidéo et audio ──
    def _stall_seconds(self, job: Job) -> float:
        size_mb = job.item.size / (1024 * 1024)
        proc_timeout = max(300, int(size_mb * 2))
        slow = (SLOW_PRESET_FLOOR.get(int(job.profile.preset), 0)
                if job.profile.kind == "video" and job.profile.preset.isdigit() else 0)   # pas le niveau FLAC
        size_minutes = min(30, (proc_timeout + 59) // 60)
        return float(max(STALL_FLOOR_MIN, slow, size_minutes) * 60)

    def _convert_stream(self, job: Job, sidecar: tk.Sidecar | None) -> str:
        src, dest, profile = job.item.path, job.dest, job.profile
        if dest is None:
            raise RuntimeError(f"{src.name} : dossier de sortie non défini.")
        if self._refuse_outside_output(job, dest):
            return "error"
        tmp = engine.part_path(dest)
        is_video = profile.kind == "video"
        info = self._media_probe(src)
        if info is None:
            self._problem("SONDE", job.item)
            if profile.video_copy or profile.audio_copy:
                self.emit_log("WARN", f"{src.name} : sonde FFprobe en échec ; contrôles de compatibilité "
                                      "impossibles.")
                self.emit_log("ERR", f"{src.name} : copie de flux refusée sans sonde valide "
                                     "(compatibilité du conteneur impossible à vérifier) ; "
                                     "choisissez un profil qui réencode.")
                self._set_state(job, STATE_ERROR)
                return "error"
            self.emit_log("WARN", f"{src.name} : sonde FFprobe en échec ; contrôles HDR, audio et sous-titres "
                                  "ignorés, conversion poursuivie sans garantie.")
        if info is not None:
            problem = engine.copy_incompatibility(profile, info)
            if problem is not None:
                # Refus précoce : sinon FFmpeg écrit parfois une étiquette trompeuse (MPEG-2 → mp4v).
                self.emit_log("ERR", f"{src.name} : {problem}")
                self._set_state(job, STATE_ERROR)
                return "error"
        if info is not None and not profile.video_copy:
            small = engine.av1_small_media_encoder(profile, self._encoders, info.width, info.height)
            if small:
                profile = replace(profile, video_encoders=(small,))
                self.emit_log("INFO", f"{src.name} : petit média AV1 ({info.width}×{info.height}), "
                                      f"repli sur {small}.")
        duration = info.duration if info else self._probe_duration(src)
        hdr_filter = None
        first_audio_only = False
        plain_audio = False
        if info is not None:
            if info.hdr_trc and not profile.video_copy:
                native_hdr = (profile.hdr_mode == "H" and advanced.family(profile) == "av1"
                              and not advanced.hardware_kind(profile))
                mode = "HDR natif" if native_hdr else "tone-mapping SDR"
                self.emit_log("INFO", f"{src.name} : HDR détecté ({info.hdr_trc}) → {mode}.")
                hdr_filter = probing.hdr_to_sdr_filter(info.hdr_trc, self._available_filters())
            if info.unusable_audio:
                self.emit_log("WARN", f"{src.name} : {info.unusable_audio} piste(s) audio non décodable(s) ignorée(s).")
            if (not is_video and len(info.audio) > 1
                    and profile.out_ext.lower() not in engine.MULTI_AUDIO_EXTS):
                extra = len(info.audio) - 1
                with self._lock:
                    self._ignored_audio_tracks += extra
                self.emit_log("WARN", f"{src.name} : {extra} piste(s) audio ignorée(s) ; "
                                      "un profil audio ne garde que la première.")
            if is_video:
                ignored_text = (len(info.subs)
                                if (not profile.sub_codec or self._options.strip_metadata) else 0)
                ignored_subs = info.bitmap_subs + ignored_text
                if ignored_subs:
                    with self._lock:
                        self._ignored_sub_tracks += ignored_subs
                    details = []
                    if info.bitmap_subs:
                        details.append(f"{info.bitmap_subs} image(s) (PGS/DVD/DVB)")
                    if ignored_text:
                        details.append(f"{ignored_text} texte(s)")
                    self.emit_log("WARN", f"{src.name} : {ignored_subs} sous-titre(s) ignoré(s) "
                                          f"({', '.join(details)}) ; ils ne sont pas copiables dans "
                                          f"{profile.out_ext} avec ce réglage.")
            if info.interlaced and self._deinterlace and not profile.video_copy:
                self.emit_log("INFO", f"{src.name} : vidéo entrelacée ({info.field_order}) ; une image par "
                                      "demi-image (50/60 i/s) pour supprimer les hachures en mouvement.")
        mono_intervals: tuple[tuple[float, float], ...] | None = None
        mono_audio_index = 0
        if job.mono_repair and is_video:
            mono_map = self._options.mono_repair if isinstance(self._options.mono_repair, Mapping) else {}
            raw_intervals = mono_map.get(engine.path_key(src), ())
            cleaned = engine.clean_mono_intervals(raw_intervals)
            if (info is not None and len(info.audio) == 1
                    and int(info.audio[0].get("channels") or 0) == 2):
                if cleaned:
                    mono_intervals = tuple(cleaned)
                    mono_audio_index = int(info.audio[0].get("index") or 0)
                    self.emit_log("INFO", f"{src.name} : passages sur un côté recentrés en mono ; le reste reste en stéréo.")
                else:
                    self.emit_log("WARN", f"{src.name} : aucun passage valide à recentrer ; son d'origine conservé.")
            else:
                self.emit_log("WARN", f"{src.name} : piste audio inattendue ; recentrage en mono ignoré.")
        size_mb = job.item.size / (1024 * 1024)
        creation = sidecar.taken.strftime("%Y-%m-%dT%H:%M:%SZ") if sidecar and sidecar.taken else None
        attempts = probing.VIDEO_ATTEMPTS if is_video else probing.audio_attempts(src)
        res = None
        prev_res = None
        empty_output: str | None = None
        short_duration_failures = 0
        last_pct = {"v": -1, "key": None}

        def on_line(line: str) -> None:
            if line.startswith(("out_time_us=", "out_time_ms=")):
                last_pct["key"] = line
            pct = engine.parse_progress_line(line, duration)
            if pct is not None and pct != last_pct["v"]:
                last_pct["v"] = pct
                self.job_updated.emit(job.index, {"progress": pct})
                self._publish_progress(job, pct / 100)

        def activity() -> object:
            try:
                size = tmp.stat().st_size
            except OSError:
                size = -1
            return (last_pct["key"], size)

        mono_script: Path | None = None
        mono_script_text: str | None = None

        try:
            t0 = time.monotonic()
            for attempt in range(attempts):
                self.check_cancelled()
                mono_script_arg: Path | None = None
                mono_script_option = engine.FILTER_SCRIPT_OPTIONS[0]
                if mono_intervals is not None:
                    chain = engine.mono_repair_filter(mono_intervals, layout=not plain_audio)
                    if len(chain) > engine.MONO_FILTER_INLINE_LIMIT:
                        option = self._mono_script_option()
                        if option is not None:
                            graph = engine.mono_filter_graph(mono_intervals, mono_audio_index,
                                                             layout=not plain_audio)
                            try:
                                if mono_script is None:
                                    handle, name = tempfile.mkstemp(prefix="azimut_mono_", suffix=".txt")
                                    os.close(handle)
                                    mono_script = Path(name)
                                if mono_script_text != graph:
                                    mono_script.write_text(graph, encoding="utf-8")
                                    mono_script_text = graph
                                mono_script_arg = mono_script
                                mono_script_option = option
                            except OSError as exc:
                                self.emit_log("WARN", f"{src.name} : graphe mono en fichier impossible ({exc}) ; "
                                                      "filtre laissé sur la ligne de commande.")
                try:
                    cmd = engine.build_command(profile, src, tmp, ffmpeg=self._ffmpeg, encoders=self._encoders,
                                               probe=info, attempt=attempt, hdr_filter=hdr_filter,
                                               creation_time=creation, lp_ok=self._lp_ok_value(),
                                               first_audio_only=first_audio_only, plain_audio=plain_audio,
                                               deinterlace=self._deinterlace,
                                               strip_metadata=self._options.strip_metadata,
                                               mono_intervals=mono_intervals,
                                               mono_script_path=mono_script_arg,
                                               mono_script_option=mono_script_option)
                except engine.EncoderMissingError:
                    self.emit_log("ERR", self._missing_encoder_message(profile))
                    self._set_state(job, STATE_NO_ENCODER)
                    return "error"
                if is_video:
                    res = self.run_process(cmd, on_stdout_line=on_line, nice=self._nice(),
                                           stall_timeout=self._stall_seconds(job), activity=activity,
                                           capture_stdout=False)
                else:
                    res = self.run_process(cmd, on_stdout_line=on_line, nice=self._nice(),
                                           timeout=max(1800.0, size_mb * 10), capture_stdout=False)
                if res.cancelled or self.is_cancelled():
                    self._discard(tmp)
                    self._set_state(job, STATE_CANCELLED)
                    raise CancelledError()
                if res.stalled:
                    self._discard(tmp)
                    self.emit_log("ERR", f"{src.name} : encodage bloqué (aucun signe de vie) et arrêté. "
                                         "Essayez un preset plus rapide (5-6) ou fermez d'autres applications.")
                    self._set_state(job, STATE_ERROR)
                    return "error"
                if res.timed_out:
                    self._discard(tmp)
                    self.emit_log("ERR", f"{src.name} : délai dépassé.")
                    self._set_state(job, STATE_ERROR)
                    return "error"
                if res.returncode == 0:
                    verdict = self._check_output(src.name, tmp, duration, job=job)
                    if verdict is None:
                        if is_video and not self._options.strip_metadata:
                            # Avant la publication : la taille finale inclut la position GPS recopiée.
                            self._copy_location(src, tmp, job.dest.name if job.dest else None, job=job)
                        return self._finish(job, tmp, t0, attempt + 1 if attempts > 1 else None)
                    empty_output = verdict                  # code retour 0 mais fichier inutilisable
                    self._discard(tmp)
                    prev_res = res
                    if is_video and verdict.startswith("durée trop courte"):
                        short_duration_failures += 1
                        if short_duration_failures >= 2:
                            break                          # source tronquée ou durée annoncée fausse
                    if attempt + 1 < attempts:
                        self.emit_log("WARN", f"{src.name} : tentative {attempt + 1}/{attempts} sans contenu "
                                              f"exploitable ({verdict}) ; nouvelle tentative.")
                    continue
                self._discard(tmp)
                if prev_res is not None and "ignore_editlist not found" in res.stderr.lower():
                    res = prev_res           # extension MP4 mais contenu autre : l'option est refusée, on garde le vrai échec
                    break
                prev_res = res
                if res.returncode == -9:
                    self.emit_log("ERR", f"{src.name} : ffmpeg tué (manque de mémoire ?). Essayez un preset plus "
                                         "rapide, moins de fichiers en parallèle, ou fermez d'autres applications.")
                    self._set_state(job, STATE_ERROR)
                    return "error"
                low = res.stderr.lower()
                if (engine.classify_failure(res.stderr, src.suffix) in (STATE_NO_ENCODER, STATE_UNSUPPORTED)
                        or engine.container_refusal(res.stderr)
                        or any(token in low for token in (
                            "no space left on device", "not enough space", "disk full",
                            "permission denied", "read-only file system", "operation not permitted",
                            "access is denied"))):
                    break                                  # refus définitif : une seule tentative suffit
                if attempt + 1 < attempts:
                    self.emit_log("WARN", f"{src.name} : tentative {attempt + 1}/{attempts} échouée — "
                                          f"{engine.stderr_digest(res.stderr, 300)}")
                if (not plain_audio and engine.needs_plain_audio(res.stderr, audio_only=not is_video)):
                    plain_audio = True                         # disposition de canaux inconnue : reprise sans `aformat`
                    if attempt + 1 < attempts:
                        self.emit_log("INFO", f"{src.name} : disposition des canaux non reconnue ; nouvelle "
                                              "tentative sans filtre de canaux.")
                if engine.svt_lp_refused(res.stderr) and self._disable_lp():
                    self.emit_log("WARN", "Paramètre SVT-AV1 « lp » refusé par ce ffmpeg : désactivé.")
                if info is not None and len(info.audio) > 1 and (
                        "no decoder found" in low or "could not find codec parameters" in low):
                    first_audio_only = True                    # filet de sécurité : première piste audio seule
            if empty_output is not None and res is not None and res.returncode == 0:
                if short_duration_failures >= 2:
                    self.emit_log("ERR", f"{src.name} : sortie trop courte à deux reprises "
                                         f"({empty_output}) ; reprises arrêtées (source tronquée ou durée "
                                         "annoncée erronée). L'original est conservé, rien n'a été écrit.")
                else:
                    self.emit_log("ERR", f"{src.name} : FFmpeg n'a produit aucun contenu exploitable "
                                         f"({empty_output}) malgré {attempts} tentative(s) ; la source est peut-être "
                                         "vide, tronquée ou dans un codec que ce FFmpeg ne décode pas. "
                                         "L'original est conservé, rien n'a été écrit.")
                self._set_state(job, STATE_ERROR)
                return "error"
            return self._fail(job, res)
        finally:
            self._discard(tmp)
            if mono_script is not None:
                self._discard(mono_script)

    def _probe_duration(self, source: Path) -> float | None:
        res = self.run_process(engine.build_probe_command(self._ffprobe, source), timeout=30)
        if res.cancelled or self.is_cancelled():
            raise CancelledError()
        if res.timed_out:
            return None
        return engine.parse_duration(res.stdout) if res.returncode == 0 else None

    def _check_output(self, name: str, tmp: Path, src_duration: float | None,
                      job: Job | None = None) -> str | None:
        """Contrôle un fichier que ffmpeg dit avoir écrit. None = utilisable ; sinon, le motif du rejet.

        Un média dont la liste d'édition masque tous les échantillons peut ressortir en « succès » (code 0)
        avec un fichier de quelques centaines d'octets, sans aucun paquet : ffprobe ne sait même pas
        l'ouvrir. On ne se fie donc pas au seul code de retour. Si ffprobe est introuvable, on ne bloque rien.
        Une sortie acceptée dont la durée diffère de plus de max(2 s, 2 %) ou dont une durée est inconnue
        est signalée « à vérifier » dans la liste des problèmes.
        """
        res = self.run_process(engine.build_probe_command(self._ffprobe, tmp), timeout=60)
        if res.cancelled or self.is_cancelled():
            raise CancelledError()
        if res.returncode == -1 and (res.stderr or "").startswith("Impossible de lancer"):
            if job is not None:
                self._problem("DUREE_INCONNUE", job.item)
                self.emit_log("WARN", f"{name} : FFprobe introuvable, durée non contrôlée ; à vérifier.")
            return None                                           # pas de ffprobe : contrôle impossible, pas bloquant
        if res.returncode != 0:
            return "fichier de sortie illisible"
        out = engine.parse_duration(res.stdout)
        if out is not None and src_duration and src_duration > 0 and out < 0.5 * src_duration:
            return (f"durée trop courte ({format_duration(out)} pour une source de "
                    f"{format_duration(src_duration)})")
        if job is not None:
            if not src_duration or src_duration <= 0:
                self._problem("DUREE_INCONNUE", job.item)
                self.emit_log("WARN", f"{name} : durée de la source inconnue, sortie non vérifiable ; à vérifier.")
            elif out is None:
                self._problem("DUREE_INCONNUE", job.item)
                self.emit_log("WARN", f"{name} : durée de la sortie inconnue ; à vérifier.")
            elif src_duration - out > max(2.0, 0.02 * src_duration):
                self._problem("DUREE_COURTE", job.item)
                self.emit_log("WARN", f"{name} : sortie plus courte que la source "
                                      f"({format_duration(out)} pour {format_duration(src_duration)}) ; à vérifier.")
        return None

    # ── Fin d'un encodage ──
    def _fail(self, job: Job, res) -> str:
        src, profile = job.item.path, job.profile
        stderr = res.stderr if res is not None else ""
        state = engine.classify_failure(stderr, src.suffix)
        self._set_state(job, state)
        if state == STATE_UNSUPPORTED:
            self.emit_log("WARN", f"{src.name} : format non pris en charge par ce FFmpeg.")
            return "unsupported"
        if state == STATE_NO_ENCODER:
            self.emit_log("ERR", f"{src.name} : encodeur manquant dans ce FFmpeg. {engine.stderr_digest(stderr)}")
        else:
            self.emit_log("ERR", f"{src.name} : échec de FFmpeg ({profile.label}). {engine.stderr_digest(stderr)}")
            hint = engine.failure_hint(stderr)
            if hint:
                self.emit_log("WARN", f"{src.name} : {hint}")
            if advanced.hardware_kind(profile):
                self.emit_log("WARN", "L'encodeur matériel n'a pas pu démarrer. Vérifiez le pilote et le "
                                      "périphérique, ou choisissez un profil logiciel (H.264/H.265).")
            if "Unable to find a suitable output format" in (stderr or ""):
                self.emit_log("WARN", f"Ce FFmpeg ne sait pas écrire le format « {profile.out_ext} » (version trop "
                                      "ancienne ?). Installez un FFmpeg récent (6 ou plus) ou indiquez-le dans les "
                                      "Préférences.")
        return "error"

    def _publish(self, job: Job, part: Path, dest: Path) -> Path:
        """Publie un temporaire : remplace notre propre sortie, sinon ne l'écrase jamais.

        Le remplacement n'est permis que si la destination est encore exactement celle que le
        manifeste a décrite (même taille). Une copie obsolète peut ainsi être remplacée au lieu
        de produire un doublon « __1 » quand on revient aux réglages par défaut.
        """
        if not engine.output_parent_confined(job.output_base, dest):
            raise OSError("dossier de sortie hors de la sortie (lien symbolique)")
        same = job.dest is not None and engine.path_key(dest) == engine.path_key(job.dest)
        try:
            if same and job.replace_existing:
                return publish_replacing(part, dest, job.replace_size, cancel=self.is_cancelled)
            return publish_no_replace(part, dest, cancel=self.is_cancelled)
        except MoveCancelled as exc:
            raise CancelledError() from exc

    def _finish(self, job: Job, tmp: Path, t0: float, attempt: int | None = None) -> str:
        src, dest, profile = job.item.path, job.dest, job.profile
        if dest is None:
            raise RuntimeError(f"{src.name} : dossier de sortie non défini.")
        if self._refuse_outside_output(job, dest):
            self._discard(tmp)
            return "error"
        size_in = job.item.size
        size_out = tmp.stat().st_size if tmp.exists() else 0
        if size_out <= 0:
            self.emit_log("ERR", f"{src.name} : fichier de sortie vide.")
            self._set_state(job, STATE_ERROR)
            return "error"
        if (not self._options.strip_metadata and engine.guards_growth(profile)
                and engine.grew(size_in, size_out)):
            self._discard(tmp)
            self._add_bytes(size_in, size_in)
            self.emit_log("WARN", f"{src.name} : le résultat ({format_size(size_out)}) est plus gros que la "
                                  f"source ({format_size(size_in)}) → source conservée.")
            return self._keep_source(job)
        if tmp.is_symlink():                                      # emplacement préparé par un tiers
            self._discard(tmp)
            self.emit_log("ERR", f"{src.name} : fichier temporaire suspect (lien symbolique), abandon.")
            self._set_state(job, STATE_ERROR)
            return "error"
        if profile.kind == "image":
            try:
                problem = imaging.verify_image(tmp, cancel=self.is_cancelled)
            except InterruptedError as exc:
                raise CancelledError() from exc
            if problem is not None:
                self._discard(tmp)
                self.emit_log("ERR", f"{src.name} : image produite illisible ({problem}).")
                self._set_state(job, STATE_ERROR)
                return "error"
        try:
            final = self._publish(job, tmp, dest)                # jamais d'écrasement, sauf notre sortie
        except CancelledError:
            self._discard(tmp)
            raise
        job.final = final
        self._add_bytes(size_in, size_out)
        self._set_state(job, STATE_DONE, 100)
        extra = f", tentative {attempt}" if attempt and attempt > 1 else ""
        self.emit_log("OK", f"{src.name} → {final.name}  ({format_size(size_in)} → {format_size(size_out)}, "
                            f"{format_duration(time.monotonic() - t0)}{extra})")
        return "ok"

    def _keep_source(self, job: Job) -> str:
        """Anti-grossissement : copie la source à la place du résultat."""
        src = job.item.path
        target = job.copy_dest or job.dest.with_name(src.name)       # type: ignore[union-attr]
        if engine.path_key(target) == engine.path_key(src):
            job.final = src
            self._set_state(job, STATE_KEPT, 100)
            return "kept"
        target = Path(target)
        if self._refuse_outside_output(job, target):
            return "error"
        part = engine.part_path(target)
        last = [-1]

        def progress(fraction: float) -> None:
            pct = min(99, int(fraction * 100))
            if pct != last[0]:
                last[0] = pct
                self.job_updated.emit(job.index, {"progress": pct})

        try:
            self._copy_file(src, part, on_progress=progress, total=job.item.size)
            target = self._publish(job, part, target)
        except CancelledError:
            self._discard(part)
            raise
        except OSError as exc:
            self._discard(part)
            self.emit_log("ERR", f"{src.name} : copie de la source impossible ({exc}).")
            self._set_state(job, STATE_ERROR)
            return "error"
        job.final = target
        self._set_state(job, STATE_KEPT, 100)
        return "kept"

    # ── Takeout : dates et positions ──
    def _sidecar_for(self, item: SourceItem) -> tk.Sidecar | None:
        folder = item.path.parent
        index = self._dir_index(folder)
        js = index.find(item.path)
        if js is None:
            with self._lock:
                self._no_json += 1
            self._problem("SANS_JSON", item)
            return None
        sc = self._load_sidecar(js)
        if sc is None:
            self.emit_log("WARN", f"{item.path.name} : JSON illisible ({js.name}).")
            self._problem("JSON_ILLISIBLE", item)
        elif sc.taken is None:
            self._problem("SANS_DATE", item)
        return sc

    # ── Sessions ExifTool persistantes (une par thread de conversion) ──
    def _exiftool_session_mode(self) -> bool:
        """Vrai pour un vrai ConvertWorker ; les doublures qui surchargent run_process restent en legacy."""
        if self._exiftool is None:
            return False
        if "run_process" in getattr(self, "__dict__", {}):
            return False
        if getattr(type(self), "run_process", None) is not BaseWorker.run_process:
            return False
        return all(hasattr(self, name) for name in (
            "track_process", "untrack_process", "stop_process", "is_cancelled", "check_cancelled",
            "_exiftool_sessions_lock"))

    def _session_for_thread(self):
        key = threading.get_ident()
        with self._exiftool_sessions_lock:
            session = self._exiftool_sessions.get(key)
            if session is None:
                session = tags._ExifToolSession(self)
                self._exiftool_sessions[key] = session
            return key, session

    def _drop_session(self, key: int, session, *, force: bool = False) -> None:
        with self._exiftool_sessions_lock:
            if self._exiftool_sessions.get(key) is session:
                self._exiftool_sessions.pop(key, None)
        try:
            session.close(force=force)
        except Exception as exc:  # noqa: BLE001 - nettoyage au mieux
            _log.debug("Fermeture de la session ExifTool impossible : %s", exc)

    def _close_exiftool_sessions(self) -> None:
        with self._exiftool_sessions_lock:
            sessions = list(self._exiftool_sessions.values())
            self._exiftool_sessions.clear()
        for session in sessions:
            try:
                session.close()
            except Exception as exc:  # noqa: BLE001 - nettoyage au mieux
                _log.debug("Fermeture de la session ExifTool impossible : %s", exc)

    def _exiftool_execute_lines(self, lines: list[str], timeout: float, *,
                                target: Path | None = None) -> ProcessResult | None:
        """Exécute une commande sur la session du thread ; None en mode legacy (doublure de test)."""
        if not self._exiftool_session_mode():
            return None
        try:
            tags.validate_session_lines(lines)
        except ValueError as exc:
            return ProcessResult(-1, "", str(exc))
        self.check_cancelled()
        key, session = self._session_for_thread()
        try:
            res = session.execute(lines, timeout)
        except CancelledError:
            if target is not None:
                tags._cleanup_exiftool_temp(target)
            self._drop_session(key, session, force=True)
            raise
        except Exception as exc:  # noqa: BLE001 - panne de session : repli en échec propre
            if target is not None:
                tags._cleanup_exiftool_temp(target)
            self._drop_session(key, session, force=True)
            return ProcessResult(-1, "", str(exc) or type(exc).__name__)
        if res.timed_out:
            if target is not None:
                tags._cleanup_exiftool_temp(target)
            self._drop_session(key, session, force=True)
            return res
        if self.is_cancelled():
            if target is not None:
                tags._cleanup_exiftool_temp(target)
            self._drop_session(key, session, force=True)
            raise CancelledError()
        if not self._exiftool_batch:
            self._drop_session(key, session)
        return res

    @staticmethod
    def _write_timeout(target: Path) -> float:
        try:
            size = target.stat().st_size
        except OSError:
            size = 0
        return tags.write_timeout_for_size(size)

    @staticmethod
    def _session_tag_args(args: list[str], target: Path) -> list[str]:
        body = list(args)
        target_text = str(target)
        absolute = str(Path(target).absolute())
        if body and body[-1] in (target_text, absolute):
            body.pop()
        while body and body[0] in ("-overwrite_original", "-m", "-P"):
            body.pop(0)
        return body

    def _exiftool_write(self, target: Path, args: list[str], timeout: float) -> ProcessResult | None:
        if not self._exiftool_session_mode():
            return None
        try:
            lines = tags.session_command_lines(target, self._session_tag_args(args, target))
        except ValueError as exc:
            return ProcessResult(-1, "", str(exc))
        return self._exiftool_execute_lines(lines, timeout, target=target)

    def _exiftool_read_lines(self, path: Path, timeout: float) -> ProcessResult | None:
        if not self._exiftool_session_mode():
            return None
        options = [opt for opt in tags.read_args() if opt != "-q"]   # -q masque {ready}
        lines = [*options, str(Path(path).absolute())]
        return self._exiftool_execute_lines(lines, timeout)

    def _copy_metadata(self, source: Path, target: Path, label: str | None = None, *,
                       job: Job | None = None) -> None:
        """Recopie les métadonnées de la source sur une image produite (Pillow ou FFmpeg).

        `label` nomme la sortie dans les messages : la cible est souvent le fichier temporaire.
        """
        name = label or target.name
        if self._exiftool is None:
            with self._lock:
                self._metadata_skipped += 1
                warn = not self._warned_exiftool
                self._warned_exiftool = True
            if warn:
                self.emit_log("WARN", "ExifTool introuvable : les métadonnées des images (date, appareil, GPS) "
                                      "ne peuvent pas être recopiées.")
            return
        if job is not None and not engine.output_parent_confined(job.output_base, target):
            with self._lock:
                self._metadata_skipped += 1
            self.emit_log("ERR", f"{name} : dossier de sortie hors de la sortie (lien symbolique), "
                                  "métadonnées non recopiées.")
            return
        source, target = Path(source).absolute(), Path(target).absolute()
        try:
            with _exiftool_source(source, cancel=self.is_cancelled) as source_arg:
                args = engine.metadata_copy_args(source_arg, target)
                timeout = self._write_timeout(target)
                res = self._exiftool_write(target, args, timeout)
                if res is None:
                    try:
                        argfile = tags.write_argfile(args)
                    except (OSError, ValueError) as exc:
                        with self._lock:
                            self._metadata_skipped += 1
                        self.emit_log("WARN", f"{name} : copie des métadonnées impossible ({exc}).")
                        return
                    try:
                        res = self.run_process(tags.write_command(self._exiftool, argfile), timeout=timeout)
                    finally:
                        self._discard(argfile)
                    if res.timed_out or res.cancelled:
                        tags._cleanup_exiftool_temp(target)
        except ValueError as exc:
            with self._lock:
                self._metadata_skipped += 1
            self.emit_log("WARN", f"{name} : copie des métadonnées impossible ({exc}).")
            return
        except InterruptedError as exc:
            raise CancelledError() from exc
        except OSError as exc:
            with self._lock:
                self._metadata_skipped += 1
            self.emit_log("WARN", f"{name} : copie des métadonnées impossible ({exc}).")
            return
        if res.cancelled or self.is_cancelled():
            if res.cancelled:
                tags._cleanup_exiftool_temp(target)
            raise CancelledError()
        ok, msg = tags.parse_write_result(res.returncode, res.stdout, res.stderr)
        if ok:
            with self._lock:
                self._metadata_copied += 1
        else:
            with self._lock:
                self._metadata_skipped += 1
            self.emit_log("WARN", f"{name} : métadonnées d'origine non recopiées ({msg}).")

    def _copy_location(self, source: Path, target: Path, label: str | None = None, *,
                       job: Job | None = None) -> None:
        """Recopie la position GPS d'une vidéo produite (CVT-14), sans jamais bloquer la conversion.

        FFmpeg garde la date mais perd l'atome de position QuickTime en réencodant. ExifTool le
        relit de la source (ItemList, Keys, UserData ou XMP) et le réécrit dans le MP4/MOV cible.
        Une source sans position n'est pas une erreur : ExifTool répond « 0 image files updated ».
        """
        if self._exiftool is None or not engine.carries_location(target):
            return
        name = label or target.name
        if job is not None and not engine.output_parent_confined(job.output_base, target):
            with self._lock:
                self._metadata_skipped += 1
            self.emit_log("ERR", f"{name} : dossier de sortie hors de la sortie (lien symbolique), "
                                  "position GPS non recopiée.")
            return
        source, target = Path(source).absolute(), Path(target).absolute()
        try:
            with _exiftool_source(source, cancel=self.is_cancelled) as source_arg:
                args = engine.location_copy_args(source_arg, target)
                timeout = self._write_timeout(target)
                res = self._exiftool_write(target, args, timeout)
                if res is None:
                    try:
                        argfile = tags.write_argfile(args)
                    except (OSError, ValueError) as exc:
                        with self._lock:
                            self._metadata_skipped += 1
                        self.emit_log("WARN", f"{name} : position GPS non recopiée ({exc}).")
                        return
                    try:
                        res = self.run_process(tags.write_command(self._exiftool, argfile), timeout=timeout)
                    finally:
                        self._discard(argfile)
                    if res.timed_out or res.cancelled:
                        tags._cleanup_exiftool_temp(target)
        except ValueError as exc:
            with self._lock:
                self._metadata_skipped += 1
            self.emit_log("WARN", f"{name} : position GPS non recopiée ({exc}).")
            return
        except InterruptedError as exc:
            raise CancelledError() from exc
        except OSError as exc:
            with self._lock:
                self._metadata_skipped += 1
            self.emit_log("WARN", f"{name} : position GPS non recopiée ({exc}).")
            return
        if res.cancelled or self.is_cancelled():
            if res.cancelled:
                tags._cleanup_exiftool_temp(target)
            raise CancelledError()
        if res.returncode == 0 and engine.location_unchanged(res.stdout):
            return                                       # source sans position : rien à recopier
        ok, msg = tags.parse_write_result(res.returncode, res.stdout, res.stderr)
        if ok:
            with self._lock:
                self._metadata_copied += 1
        else:
            with self._lock:
                self._metadata_skipped += 1
            self.emit_log("WARN", f"{name} : position GPS d'origine non recopiée ({msg}).")

    def _read_entries(self, path: Path) -> list[tags.TagEntry] | None:
        """Lit les tags du fichier produit ; None si ExifTool échoue (aucune entrée inventée)."""
        if self._exiftool is None:
            return None
        read_lines = getattr(self, "_exiftool_read_lines", None)
        res = read_lines(Path(path), 120.0) if read_lines is not None else None
        if res is None:
            try:
                argfile = tags.write_argfile([str(Path(path).absolute())])
            except (OSError, ValueError) as exc:
                _log.debug("Lecture des tags de %s impossible (%s).", path, exc)
                return None
            try:
                res = self.run_process(tags.read_command(self._exiftool, argfile), timeout=120.0)
            finally:
                self._discard(argfile)
        if res.cancelled or self.is_cancelled():
            raise CancelledError()
        if res.timed_out or (res.returncode != 0 and not res.stdout.strip()):
            _log.debug("Lecture des tags de %s impossible (code %s).", path, res.returncode)
            return None
        records = tags.parse_json_output(res.stdout)
        if not records:
            _log.debug("Lecture des tags de %s : sortie inexploitable.", path)
            return None
        record = tags.match_records([Path(path)], records)[0]
        if not record:
            _log.debug("Lecture des tags de %s : aucun enregistrement.", path)
            return None
        return tags.parse_entries(record)

    def _inject(self, job: Job, sidecar: tk.Sidecar | None) -> bool:
        """Écrit date et GPS dans le fichier produit, aligne sa date de modification.

        Renvoie True seulement si les données ont réellement été écrites par ExifTool dans un fichier
        modifiable et distinct de la source : c'est la condition pour ne pas recopier le JSON Takeout.
        """
        final = job.final
        if sidecar is None or final is None:
            return False
        if not engine.output_parent_confined(job.output_base, final):
            self.emit_log("ERR", f"{final.name} : dossier de sortie hors de la sortie (lien symbolique), "
                                  "métadonnées Takeout non écrites.")
            self._set_state(job, STATE_ERROR)
            return False
        if engine.path_key(final) == engine.path_key(job.item.path):
            self.emit_log("INFO", f"{final.name} : source conservée, métadonnées Takeout non écrites dans l'original.")
            return False
        self.check_cancelled()
        entries = None
        if sidecar.has_gps and self._exiftool is not None:
            entries = self._read_entries(final)

        timeout = self._write_timeout(final)

        def run_inject(cmd: list[str]):
            res = self.run_process(cmd, timeout=timeout)
            if res.timed_out or res.cancelled:
                tags._cleanup_exiftool_temp(final)
            if res.cancelled or self.is_cancelled():
                raise CancelledError()
            return res

        def session_inject(lines: list[str]):
            res = self._exiftool_execute_lines(lines, timeout, target=final)
            if res is None:
                return ProcessResult(-1, "", "session ExifTool indisponible")
            if res.cancelled or self.is_cancelled():
                raise CancelledError()
            return res

        if self._exiftool_session_mode():
            run_inject.session = session_inject

        outcome = tk.inject_sidecar(
            final, sidecar, tz=self._options.tz, entries=entries, exiftool=self._exiftool,
            run=run_inject, log=self.emit_log)
        if self.is_cancelled():
            raise CancelledError()
        if outcome.written:
            with self._lock:
                self._meta_ok += 1
        elif outcome.unavailable:
            with self._lock:
                self._takeout_unwritable += 1
        return outcome.written
