"""Sonde ffprobe d'Azimut Convert (logique pure) : HDR, pistes audio utilisables, sous-titres texte, durée."""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Collection

from azimut.core.ffmpeg_args import SAFE_INPUT_FLAGS, input_spec
from azimut.core.logs import get_logger

_log = get_logger("convert.probe")

UNUSABLE_AUDIO = frozenset({"", "none", "unknown", "apac"})           # pistes que ffmpeg ne sait pas décoder
BITMAP_SUBS = frozenset({"hdmv_pgs_subtitle", "pgssub", "dvd_subtitle", "dvdsub", "dvb_subtitle",
                         "dvb_teletext", "xsub", "vobsub", "arib_caption"})
HDR_TRANSFERS = {"smpte2084": "smpte2084", "arib-std-b67": "arib-std-b67"}
AVCHD_EXTS = frozenset({".mts", ".m2ts"})
#: Valeurs de `field_order` qui annoncent deux demi-images par image (« tt » = top field first).
INTERLACED_FIELD_ORDERS = frozenset({"tt", "bb", "tb", "bt"})

# Stratégies de lecture successives pour les sources abîmées (la première est la lecture normale).
READ_STRATEGIES: tuple[tuple[str, ...], ...] = (
    (),
    ("-fflags", "+genpts+igndts", "-avoid_negative_ts", "make_zero"),
    ("-fflags", "+genpts+igndts", "-avoid_negative_ts", "make_zero", "-err_detect", "ignore_err"),
    # Dernier recours (audio) : une liste d'édition MP4/M4A incohérente peut masquer tout le média et
    # laisser l'encodeur sans aucun échantillon (« Could not open encoder before EOF »).
    ("-fflags", "+genpts+igndts", "-err_detect", "ignore_err", "-ignore_editlist", "1"),
)
VIDEO_ATTEMPTS = 3                                # la vidéo est lourde : lecture normale + 2 reprises
EDITLIST_FLAG = "-ignore_editlist"                # option du démuxeur MOV/MP4 uniquement : ailleurs, ffmpeg refuse net
MOV_EXTS = frozenset({".m4a", ".m4b", ".m4p", ".m4r", ".mp4", ".mov", ".m4v", ".3gp", ".3g2", ".qt", ".f4v"})
AVCHD_PREFIX = ("-analyzeduration", "100M", "-probesize", "100M")


@dataclass
class MediaProbe:
    duration: float | None = None
    hdr_trc: str | None = None                          # « smpte2084 » (HDR10) ou « arib-std-b67 » (HLG)
    audio: list[dict] = field(default_factory=list)     # pistes audio décodables
    subs: list[dict] = field(default_factory=list)      # sous-titres texte (hors images)
    audio_total: int = 0                                # pistes audio, décodables ou non
    video_streams: int = 0
    video_codec: str = ""                              # codec de la première piste vidéo (av1, vp9, h264…)
    format_name: str = ""                               # conteneur ffprobe (matroska,webm ; avif ; mov,mp4…)
    subs_total: int = 0                                 # toutes les pistes de sous-titres, texte ou image
    bitmap_subs: int = 0                                # sous-titres image (PGS, DVD, DVB…), non convertibles en texte
    width: int = 0                                      # première piste vidéo (0 si inconnu)
    height: int = 0
    fps: float = 0.0                                    # images par seconde de la première piste vidéo
    field_order: str = ""                               # « tt », « bb », « progressive », « unknown »…

    @property
    def interlaced(self) -> bool:
        """Vrai si la première piste vidéo annonce deux demi-images par image (VRO, DVD, DV…)."""
        return self.field_order in INTERLACED_FIELD_ORDERS

    @property
    def max_channels(self) -> int:
        return max((int(s.get("channels") or 0) for s in self.audio), default=0)

    @property
    def unusable_audio(self) -> int:
        return self.audio_total - len(self.audio)


def build_media_probe_command(ffprobe: str | Path, source: str | Path) -> list[str]:
    return [str(ffprobe), *SAFE_INPUT_FLAGS, "-v", "error", "-show_entries",
            "stream=index,codec_type,codec_name,codec_tag_string,channels,color_transfer,width,height,"
            "avg_frame_rate,r_frame_rate,field_order:format=duration,format_name",
            "-of", "json", input_spec(source)]


def parse_media_probe(text: str) -> MediaProbe | None:
    """MediaProbe d'après la sortie JSON de ffprobe ; None si elle est inexploitable."""
    try:
        data = json.loads(text or "")
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    probe = MediaProbe()
    fmt = data.get("format") or {}
    if isinstance(fmt, dict):
        probe.format_name = str(fmt.get("format_name") or "").lower()
    try:
        d = float(fmt.get("duration"))
        probe.duration = d if math.isfinite(d) and d > 0 else None
    except (TypeError, ValueError, AttributeError, OverflowError) as exc:
        _log.debug("Durée illisible dans la sonde : %s", exc)
    first_video = True
    for s in data.get("streams") or []:
        if not isinstance(s, dict):
            continue
        kind = s.get("codec_type")
        name = str(s.get("codec_name") or "").lower()
        if kind == "video":
            probe.video_streams += 1
            if first_video:
                first_video = False
                probe.video_codec = name
                trc = str(s.get("color_transfer") or "").lower()
                probe.hdr_trc = HDR_TRANSFERS.get(trc)
                try:
                    probe.width = int(s.get("width") or 0)
                    probe.height = int(s.get("height") or 0)
                except (TypeError, ValueError):
                    probe.width = probe.height = 0
                rate = str(s.get("avg_frame_rate") or s.get("r_frame_rate") or "")
                try:
                    num, _, den = rate.partition("/")
                    denominator = float(den or 1)
                    fps = float(num) / denominator if denominator else 0.0
                    probe.fps = fps if math.isfinite(fps) and fps > 0 else 0.0
                except (TypeError, ValueError, OverflowError, ZeroDivisionError):
                    probe.fps = 0.0
                probe.field_order = str(s.get("field_order") or "").lower()
        elif kind == "audio":
            probe.audio_total += 1
            tag = str(s.get("codec_tag_string") or "").lower()
            if name not in UNUSABLE_AUDIO and tag != "apac":
                probe.audio.append(s)
        elif kind == "subtitle":
            probe.subs_total += 1
            if name in BITMAP_SUBS:
                probe.bitmap_subs += 1
            else:
                probe.subs.append(s)
    return probe


# ── Analyse des canaux : repérer un son présent d'un seul côté ───────────────
# Le son est rééchantillonné à 8 kHz et découpé en fenêtres de 0,25 s ; `astats` mesure le niveau RMS
# de chaque voie. Un côté est considéré comme muet quand il est très bas (< -45 dBFS) et au moins 25 dB
# sous l'autre voie : un simple déséquilibre de balance stéréo ne déclenche donc rien.
CHANNEL_SCAN_RATE = 8000
CHANNEL_SCAN_FRAME_SAMPLES = 2000
CHANNEL_SCAN_FRAME_SECONDS = 0.25
ONE_SIDED_QUIET_DB = -45.0
ONE_SIDED_GAP_DB = 25.0
#: Durée minimale d'un passage sur un côté pour être recentré : de brefs déséquilibres dans un vrai stéréo
#: (instrument isolé, réplique pannée) restent donc intacts.
ONE_SIDED_MIN_SECONDS = 2.0
#: Silence maximal à l'intérieur d'un passage : au-delà, deux fragments courts séparés par une longue pause
#: ne se cumulent pas pour atteindre la durée minimale.
ONE_SIDED_MAX_GAP_SECONDS = 0.75
CHANNEL_SCAN_FILTER = (
    f"aresample={CHANNEL_SCAN_RATE},asetnsamples=n={CHANNEL_SCAN_FRAME_SAMPLES}:p=0,"
    "astats=metadata=1:reset=1:measure_perchannel=RMS_level:measure_overall=none,"
    "ametadata=mode=print:file=-"
)
_CHANNEL_PTS_RE = re.compile(r"pts_time:([^\s]+)")
_CHANNEL_LEVEL_RE = re.compile(r"^lavfi\.astats\.(\d+)\.RMS_level=(.*)$")


@dataclass(frozen=True)
class ChannelAnalysis:
    """Résultat de l'analyse des deux voies : passages retenus (≥ 2 s sur un côté) et leur durée cumulée."""
    intervals: tuple[tuple[float, float], ...] = ()
    one_sided_seconds: float = 0.0
    duration: float = 0.0

    @property
    def has_issue(self) -> bool:
        return bool(self.intervals)


def build_channel_scan_command(ffmpeg: str | Path, source: str | Path, *,
                               audio_index: int | None = None) -> list[str]:
    """Commande ffmpeg qui mesure le niveau RMS de chaque voie sans écrire de fichier.

    `audio_index` cible la piste audio choisie par la sonde (index de flux ffprobe) ; sans lui, la première.
    """
    target = f"0:{int(audio_index)}" if audio_index is not None else "0:a:0"
    return [str(ffmpeg), "-hide_banner", "-nostdin", "-v", "error", *input_flags(0, source),
            "-i", input_spec(source), "-map", target, "-vn", "-sn", "-dn",
            "-af", CHANNEL_SCAN_FILTER, "-f", "null", "-"]


class ChannelLevelMeter:
    """Analyse incrémentale de la sortie ``ametadata`` d'``astats`` (une instance par fichier)."""

    def __init__(self) -> None:
        self._pts: float | None = None
        self._levels: dict[int, float] = {}
        self._index = 0
        self._last_start: float | None = None
        self._frames = 0
        self._channels: set[int] = set()
        self._duration = 0.0
        self._active_seconds = 0.0
        self._intervals: list[tuple[float, float]] = []
        self._open_start: float | None = None
        self._open_end: float | None = None
        self._open_active = 0.0

        self._closed = False
        self._result: ChannelAnalysis | None = None

    @staticmethod
    def _parse_db(raw: str) -> float | None:
        value = raw.strip().lower()
        if value == "-inf":
            return -300.0
        if value in ("inf", "+inf"):
            return 300.0
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if math.isnan(number):
            return None
        if number == float("-inf"):
            return -300.0
        if number == float("inf"):
            return 300.0
        return number

    def feed(self, line: str) -> None:
        """Consomme une ligne de métadonnées ; une nouvelle frame finalise la précédente."""
        if self._closed:
            return
        text = str(line).strip()
        if not text:
            return
        if text.startswith("frame:"):
            self._finish_frame()
            match = _CHANNEL_PTS_RE.search(text)
            self._pts = None
            if match:
                try:
                    value = float(match.group(1))
                except (TypeError, ValueError, OverflowError):
                    value = None
                if value is not None and math.isfinite(value):
                    self._pts = value
            self._levels = {}
            return
        match = _CHANNEL_LEVEL_RE.match(text)
        if not match:
            return
        try:
            channel = int(match.group(1))
        except (TypeError, ValueError):
            return
        level = self._parse_db(match.group(2))
        if level is not None:
            self._levels[channel] = level

    def _close_open(self) -> None:
        if (self._open_start is not None and self._open_end is not None
                and self._open_end > self._open_start
                and self._open_active >= ONE_SIDED_MIN_SECONDS):
            self._intervals.append((self._open_start, self._open_end))
            self._active_seconds += self._open_active
        self._open_start = self._open_end = None
        self._open_active = 0.0

    def _finish_frame(self) -> None:
        if not self._levels:
            return
        index = self._index
        self._index += 1
        start = self._pts
        if start is None or not math.isfinite(start) or start < 0:
            start = index * CHANNEL_SCAN_FRAME_SECONDS
        if self._last_start is not None and start < self._last_start:
            start = self._last_start + CHANNEL_SCAN_FRAME_SECONDS
        self._last_start = start
        if 1 in self._levels:
            self._channels.add(1)
        if 2 in self._levels:
            self._channels.add(2)
        if 1 not in self._levels or 2 not in self._levels:
            return
        left, right = self._levels[1], self._levels[2]
        end = start + CHANNEL_SCAN_FRAME_SECONDS
        self._frames += 1
        self._duration = max(self._duration, end)
        loud = max(left, right)
        quiet = min(left, right)
        one_sided = (quiet <= ONE_SIDED_QUIET_DB and loud >= ONE_SIDED_QUIET_DB
                     and loud - quiet >= ONE_SIDED_GAP_DB)
        if one_sided:
            if (self._open_start is not None and self._open_end is not None
                    and start - self._open_end > ONE_SIDED_MAX_GAP_SECONDS + 1e-6):
                self._close_open()       # silence trop long : le passage précédent est terminé
            if self._open_start is None:
                self._open_start = start
                self._open_active = 0.0
            self._open_active += CHANNEL_SCAN_FRAME_SECONDS
            self._open_end = end
            return
        if loud < ONE_SIDED_QUIET_DB:
            return                         # silence des deux côtés : prolonge brièvement le passage en cours
        self._close_open()

    def close(self) -> ChannelAnalysis | None:
        """Termine l'analyse ; None si la piste n'a pas livré deux voies exploitables."""
        if self._closed:
            return self._result
        self._closed = True
        self._finish_frame()
        self._close_open()
        self._levels = {}
        if self._frames == 0 or self._channels != {1, 2}:
            self._result = None
        else:
            self._result = ChannelAnalysis(tuple(self._intervals), round(self._active_seconds, 3),
                                           round(self._duration, 3))
        return self._result


def hdr_to_sdr_filter(trc: str | None, filters: Collection[str] | None) -> str:
    """Tone-mapping HDR → SDR BT.709 (zscale + Hable) ; repli `colorspace` si zscale/tonemap manquent."""
    trc = trc or "arib-std-b67"
    if filters is not None and "zscale" in filters and "tonemap" in filters:
        return (f"zscale=tin={trc}:pin=bt2020:min=bt2020nc:rin=tv:t=linear:p=bt2020:npl=100,"
                "format=gbrpf32le,zscale=p=bt709,tonemap=tonemap=hable:desat=0,"
                "zscale=t=bt709:m=bt709:r=tv,format=yuv420p")
    return "colorspace=all=bt709:iall=bt2020,format=yuv420p"



def parse_filters(text: str) -> frozenset[str]:
    """Noms de filtres d'après `ffmpeg -filters` (lignes « TSC name  V->V  description »).

    FFmpeg 7 et 8 écrivent des drapeaux sur deux caractères («  TS bwdif ») au lieu de trois :
    accepter les deux largeurs, sinon la liste sort vide et le tone-mapping perd zscale/tonemap.
    """
    names: set[str] = set()
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) >= 3 and len(parts[0]) in (2, 3) and "->" in parts[2]:
            names.add(parts[1])
    return frozenset(names)


def audio_attempts(source: Path | str) -> int:
    """Nombre de tentatives de lecture pour un audio : la dernière (liste d'édition ignorée) n'existe que
    pour les conteneurs MP4/M4A, les autres démuxeurs rejetant l'option."""
    mov = Path(str(source)).suffix.lower() in MOV_EXTS
    return len(READ_STRATEGIES) if mov else len(READ_STRATEGIES) - 1


def input_flags(attempt: int, source: Path | str) -> list[str]:
    """Options d'entrée de la tentative n° `attempt` (0, 1, 2, 3) ; AVCHD : analyse plus longue.

    La liste blanche de protocoles est toujours présente : aucun média non fiable ne doit pouvoir faire
    sortir FFmpeg sur le réseau ni lire un fichier arbitraire (voir `azimut.core.ffmpeg_args`).
    `-ignore_editlist` n'est jamais émis hors des conteneurs MP4 : sur un MP3 ou un WAV, ffmpeg répond
    « Option not found » et abandonne.
    """
    suffix = Path(str(source)).suffix.lower()
    flags = list(READ_STRATEGIES[min(max(attempt, 0), len(READ_STRATEGIES) - 1)])
    if EDITLIST_FLAG in flags and suffix not in MOV_EXTS:
        i = flags.index(EDITLIST_FLAG)
        del flags[i:i + 2]
    if suffix in AVCHD_EXTS:
        flags = [*AVCHD_PREFIX, *flags]
    return [*SAFE_INPUT_FLAGS, *flags]
