"""Son présent d'un seul côté : analyse des canaux et passage de toute la piste en mono."""
from __future__ import annotations

import array
import math
import os
import shutil
import subprocess
import wave
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from azimut.modules.convert import engine, profiles, probe as probing
from azimut.modules.convert.engine import SourceItem

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
NEEDS_FFMPEG = pytest.mark.skipif(not (FFMPEG and FFPROBE), reason="ffmpeg et ffprobe requis")
ALL_ENC = frozenset({"libsvtav1", "libaom-av1", "libx264", "libx265", "libvpx-vp9", "mjpeg", "libwebp",
                     "libmp3lame", "aac", "libopus", "libvorbis", "flac", "pcm_s16le"})


def _lines(frames):
    """Lignes de métadonnées comparables à la sortie ``ametadata`` d'``astats``."""
    lines = []
    for start, left, right in frames:
        lines += [f"frame:0    pts:{int(start * probing.CHANNEL_SCAN_RATE)}       pts_time:{start}",
                  f"lavfi.astats.1.RMS_level={left}", f"lavfi.astats.2.RMS_level={right}"]
    return lines


def _analyze(frames):
    meter = probing.ChannelLevelMeter()
    for line in _lines(frames):
        meter.feed(line)
    return meter.close()


def test_one_sided_threshold_scales_with_duration():
    assert probing.ONE_SIDED_MIN_SECONDS == 10.0
    assert probing.ONE_SIDED_MAX_SECONDS == 20.0
    assert probing.one_sided_threshold(5.0) == 5.0          # clip court : seuil = sa durée
    assert probing.one_sided_threshold(10.0) == 10.0
    assert probing.one_sided_threshold(15.0) == 10.0
    assert probing.one_sided_threshold(30.0) == 15.0
    assert probing.one_sided_threshold(40.0) == 20.0
    assert probing.one_sided_threshold(3600.0) == 20.0
    assert probing.one_sided_threshold(0.0) == 10.0


def test_meter_merges_silences_but_not_stereo_passages():
    frames = []
    frames += [(i * 0.25, -80, -20) for i in range(0, 60)]      # 0–15 s : droite seule
    frames += [(i * 0.25, -80, -80) for i in range(60, 62)]     # 15–15,5 s : silence (prolonge)
    frames += [(i * 0.25, -20, -80) for i in range(62, 124)]    # 15,5–31 s : gauche seule
    frames += [(i * 0.25, -20, -20) for i in range(124, 140)]   # 31–35 s : vrai stéréo
    frames += [(35.0, -20, -80)]                               # 35–35,25 s : gauche seule
    frames += [(i * 0.25, -20, -20) for i in range(141, 200)]   # 35,25–50 s : stéréo
    analysis = _analyze(frames)
    assert analysis is not None and analysis.has_issue
    assert analysis.intervals == ((0.0, 31.0),)                # 30,5 s retenus ; le bref passage est ignoré
    assert analysis.one_sided_seconds == pytest.approx(30.5)
    assert analysis.duration == pytest.approx(50.0)


def test_meter_ignores_short_blip_and_handles_minus_inf():
    short = _analyze([(i * 0.25, -80, -20) for i in range(4)]
                     + [(i * 0.25, -20, -20) for i in range(4, 40)])
    assert short is not None and not short.has_issue
    assert short.intervals == ()
    assert short.one_sided_seconds == pytest.approx(0.0)
    two_seconds = _analyze([(i * 0.25, -80, -20) for i in range(8)]
                           + [(i * 0.25, -20, -20) for i in range(8, 40)])
    assert two_seconds is not None and not two_seconds.has_issue   # 2 s sur 10 s ne suffit pas
    silent_left = _analyze([(i * 0.25, "-inf", -20) for i in range(40)])
    assert silent_left is not None and silent_left.has_issue       # clip de 10 s tout unilatéral
    assert silent_left.intervals == ((0.0, 10.0),)
    assert silent_left.one_sided_seconds == pytest.approx(10.0)


def test_meter_does_not_add_up_passages_separated_by_stereo():
    frames = []
    frames += [(i * 0.25, -80, -20) for i in range(0, 60)]      # 0–15 s : droite seule
    frames += [(i * 0.25, -20, -20) for i in range(60, 64)]     # 15–16 s : vrai stéréo
    frames += [(i * 0.25, -20, -80) for i in range(64, 124)]    # 16–31 s : gauche seule
    frames += [(i * 0.25, -20, -20) for i in range(124, 180)]   # 31–45 s : vrai stéréo
    analysis = _analyze(frames)
    assert analysis is not None and not analysis.has_issue   # 2 × 15 s < seuil de 20 s pour 45 s
    assert analysis.intervals == ()
    assert analysis.one_sided_seconds == pytest.approx(0.0)


def test_meter_requires_half_of_file_one_sided():
    isolated = _analyze([(i * 0.25, -80, -20) for i in range(120)]        # 0–30 s : droite seule
                         + [(i * 0.25, -20, -20) for i in range(120, 400)])  # 30–100 s : vrai stéréo
    assert isolated is not None and not isolated.has_issue             # 30 % de la durée : insuffisant
    assert isolated.intervals == ()
    assert isolated.one_sided_seconds == pytest.approx(0.0)
    half = _analyze([(i * 0.25, -80, -20) for i in range(80)]           # 0–20 s : droite seule
                    + [(i * 0.25, -20, -20) for i in range(80, 160)])   # 20–40 s : vrai stéréo
    assert half is not None and half.has_issue                         # 50 % pile : retenu
    assert half.intervals == ((0.0, 20.0),)
    assert half.one_sided_seconds == pytest.approx(20.0)


def test_meter_accepts_long_minority_passages_like_a_cassette():
    frames = []
    frames += [(i * 0.25, -80, -20) for i in range(0, 520)]       # 0–130 s : droite seule
    frames += [(i * 0.25, -20, -20) for i in range(520, 960)]     # 130–240 s : vrai stéréo
    frames += [(i * 0.25, -80, -20) for i in range(960, 1480)]    # 240–370 s : droite seule
    frames += [(i * 0.25, -20, -20) for i in range(1480, 2400)]   # 370–600 s : vrai stéréo
    analysis = _analyze(frames)
    assert analysis is not None and analysis.has_issue            # 260 s sur 600 s (43 %) : retenu
    assert analysis.intervals == ((0.0, 130.0), (240.0, 370.0))
    assert analysis.one_sided_seconds == pytest.approx(260.0)
    assert analysis.duration == pytest.approx(600.0)
    short_minority = _analyze([(i * 0.25, -80, -20) for i in range(479)]  # 119,75 s : sous 2 min
                              + [(i * 0.25, -20, -20) for i in range(479, 960)])
    assert short_minority is not None and not short_minority.has_issue    # scène pannée courte : ignorée
    boundary = _analyze([(i * 0.25, -80, -20) for i in range(480)]        # 120 s pile : 40 % du fichier
                        + [(i * 0.25, -20, -20) for i in range(480, 1200)])
    assert boundary is not None and boundary.has_issue
    assert boundary.intervals == ((0.0, 120.0),)


def test_meter_ignores_silence_for_threshold_and_share():
    frames = [(i * 0.25, -80, -20) for i in range(80)]          # 0–20 s : droite seule
    frames += [(i * 0.25, -80, -80) for i in range(80, 240)]    # 20–60 s : silence total
    analysis = _analyze(frames)
    assert analysis is not None and analysis.has_issue         # 100 % de la partie audible
    assert analysis.intervals == ((0.0, 20.0),)
    assert analysis.one_sided_seconds == pytest.approx(20.0)
    assert analysis.duration == pytest.approx(60.0)


def test_meter_downmix_weights_follow_channel_energy():
    mixed = _analyze([(i * 0.25, -80, -20) for i in range(80)]         # 0–20 s : droite seule
                       + [(i * 0.25, -20, -20) for i in range(80, 160)])  # 20–40 s : stéréo équilibré
    assert mixed is not None and mixed.has_issue
    assert mixed.intervals == ((0.0, 20.0),)
    assert mixed.downmix_weights == (0.3333, 0.6667)          # énergie : gauche 20 s, droite 40 s
    bilateral = _analyze([(i * 0.25, -80, -20) for i in range(100)]       # 0–25 s : droite seule
                         + [(i * 0.25, -20, -80) for i in range(100, 200)]  # 25–50 s : gauche seule
                         + [(i * 0.25, -20, -20) for i in range(200, 240)])  # 50–60 s : stéréo
    assert bilateral is not None and bilateral.has_issue
    assert bilateral.intervals == ((0.0, 50.0),)
    assert bilateral.downmix_weights == (0.5, 0.5)            # les deux côtés se neutralisent


def test_meter_detects_noisy_quiet_side_and_quiet_program():
    noisy = _analyze([(i * 0.25, -40, -15) for i in range(48)])        # bruit -40 dB, programme -15 dB
    assert noisy is not None and noisy.has_issue
    assert noisy.intervals == ((0.0, 12.0),)
    assert noisy.downmix_weights[1] > 0.99                             # la voie droite porte tout le son
    assert noisy.downmix_weights[0] > 0.0
    assert sum(noisy.downmix_weights) == pytest.approx(1.0)
    low_gap = _analyze([(i * 0.25, -36, -18) for i in range(48)])      # 18 dB d'écart : pas un côté absent
    assert low_gap is not None and not low_gap.has_issue
    no_floor = _analyze([(i * 0.25, -34, -14) for i in range(48)])     # -34 dB : au-dessus du plancher
    assert no_floor is not None and not no_floor.has_issue
    quiet_program = _analyze([(i * 0.25, "-inf", -42) for i in range(48)])
    assert quiet_program is not None and quiet_program.has_issue       # programme faible mais audible


def test_meter_ignores_fragments_inside_stereo_even_if_total_is_long():
    frames = []
    for block in range(8):                                      # 8 fragments de 0,25 s dans du vrai stéréo
        t = block * 0.75
        frames += [(t, -80, -20)]
        frames += [(t + 0.25, -20, -20), (t + 0.5, -20, -20)]
    analysis = _analyze(frames)
    assert analysis is not None and not analysis.has_issue
    assert analysis.intervals == ()
    assert analysis.one_sided_seconds == pytest.approx(0.0)
    # Deux fragments d'une seconde séparés par une longue pause ne se cumulent pas.
    separate = [(i * 0.25, -80, -20) for i in range(4)]
    separate += [(1.0 + i * 0.25, -80, -80) for i in range(4)]
    separate += [(2.0 + i * 0.25, -80, -20) for i in range(4)]
    separate += [(3.0, -20, -20)]
    gapped = _analyze(separate)
    assert gapped is not None and not gapped.has_issue
    assert gapped.intervals == ()
    assert gapped.one_sided_seconds == pytest.approx(0.0)
    # Un passage d'au moins 10 s reste signalé, même suivi d'un court fragment.
    long_then_short = _analyze([(i * 0.25, -80, -20) for i in range(40)]
                               + [(10.0 + i * 0.25, -20, -20) for i in range(4)]
                               + [(11.0, -80, -20)]
                               + [(11.25 + i * 0.25, -20, -20) for i in range(7)])
    assert long_then_short is not None and long_then_short.has_issue
    assert long_then_short.intervals == ((0.0, 10.0),)
    assert long_then_short.one_sided_seconds == pytest.approx(10.0)


def test_meter_rejects_mono_and_garbage():
    meter = probing.ChannelLevelMeter()
    for i in range(8):
        meter.feed(f"frame:0 pts_time:{i * 0.25}")
        meter.feed(f"lavfi.astats.1.RMS_level={-20 if i % 2 else -80}")
    assert meter.close() is None
    empty = probing.ChannelLevelMeter()
    for line in ("frame:0 pts_time:bad", "lavfi.astats.1.RMS_level=nan", "autre ligne"):
        empty.feed(line)
    assert empty.close() is None
    assert empty.close() is None


def test_mono_downmix_filter_uses_standard_level_and_webm_stays_stereo():
    assert engine.MONO_DOWNMIX == "pan=mono|c0=0.5*c0+0.5*c1"
    assert engine.mono_downmix_filter(profiles.get_profile("video_mp4_h264")) == engine.MONO_DOWNMIX
    assert engine.mono_downmix_filter(profiles.get_profile("audio_opus")) == engine.MONO_DOWNMIX
    assert engine.mono_downmix_filter(profiles.get_profile("video_webm_av1")) == (
        f"{engine.MONO_DOWNMIX},{engine.MONO_TO_STEREO}")
    assert engine.mono_downmix((0.0, 1.0)) == "pan=mono|c0=0.0000*c0+1.0000*c1"
    assert engine.mono_downmix((0.2, 0.8)) == "pan=mono|c0=0.2000*c0+0.8000*c1"
    assert engine.mono_downmix((0.0, 0.0)) == engine.MONO_DOWNMIX
    assert engine.mono_downmix((float("nan"), 0.5)) == engine.MONO_DOWNMIX
    assert engine.mono_downmix((2.0, 2.0)) == engine.MONO_DOWNMIX   # poids normalisés à 0,5 / 0,5
    assert engine.mono_downmix_filter(profiles.get_profile("video_webm_av1"), (0.0, 1.0)) == (
        f"pan=mono|c0=0.0000*c0+1.0000*c1,{engine.MONO_TO_STEREO}")


def test_channel_scan_command_targets_probed_audio_index(tmp_path):
    source = tmp_path / "clip.mkv"
    default = probing.build_channel_scan_command("ffmpeg", source)
    assert default[default.index("-map") + 1] == "0:a:0"
    targeted = probing.build_channel_scan_command("ffmpeg", source, audio_index=3)
    assert targeted[targeted.index("-map") + 1] == "0:3"


def _video_probe(**audio_kwargs) -> probing.MediaProbe:
    track = {"index": 1, "codec_name": "aac", "channels": 2}
    track.update(audio_kwargs)
    return probing.MediaProbe(duration=10.0, audio=[track], audio_total=1, video_streams=1,
                              video_codec="h264", format_name="matroska,webm", width=320, height=240,
                              fps=25.0, field_order="progressive")


def test_build_command_downmixes_whole_track_to_mono(tmp_path):
    source = tmp_path / "clip.mkv"
    output = tmp_path / "out.mp4"
    video = profiles.get_profile("video_mp4_h264")
    cmd = engine.build_command(video, source, output, ffmpeg="ffmpeg", encoders=ALL_ENC,
                               probe=_video_probe(), mono=True)
    assert cmd[cmd.index("-af") + 1] == engine.MONO_DOWNMIX
    assert cmd[cmd.index("-c:a") + 1] == "aac"
    assert "copy" not in cmd

    webm = tmp_path / "out.webm"
    webm_cmd = engine.build_command(profiles.get_profile("video_webm_av1"), source, webm, ffmpeg="ffmpeg",
                                    encoders=ALL_ENC, probe=_video_probe(codec_name="opus"), mono=True)
    assert webm_cmd[webm_cmd.index("-af") + 1] == f"{engine.MONO_DOWNMIX},{engine.MONO_TO_STEREO}"
    assert webm_cmd[webm_cmd.index("-c:a") + 1] == "libopus"

    multi = _video_probe()
    multi.audio.append({"index": 2, "codec_name": "aac", "channels": 2})
    multi.audio_total = 2
    plain = engine.build_command(video, source, output, ffmpeg="ffmpeg", encoders=ALL_ENC,
                                 probe=multi, mono=True)
    assert "-af" not in plain

    mono_source = engine.build_command(video, source, output, ffmpeg="ffmpeg", encoders=ALL_ENC,
                                       probe=_video_probe(channels=1), mono=True)
    assert "-af" not in mono_source                        # déjà mono : rien à faire

    copied = profiles.compose_video(video, profiles.AUDIO_COPY)
    copied_cmd = engine.build_command(copied, source, output, ffmpeg="ffmpeg", encoders=ALL_ENC,
                                      probe=_video_probe(), mono=True)
    assert copied_cmd[copied_cmd.index("-c:a") + 1] == "copy" and "-af" not in copied_cmd

    # Reprise sans filtre de canaux : le downmix reste appliqué.
    plain_audio = engine.build_command(video, source, output, ffmpeg="ffmpeg", encoders=ALL_ENC,
                                       probe=_video_probe(), mono=True, plain_audio=True)
    assert plain_audio[plain_audio.index("-af") + 1] == engine.MONO_DOWNMIX

    # Audio seul : toute la piste passe aussi en mono.
    audio_cmd = engine.build_command(profiles.get_profile("audio_mp3"), source, tmp_path / "out.mp3",
                                     ffmpeg="ffmpeg", encoders=ALL_ENC, probe=_video_probe(), mono=True)
    assert audio_cmd[audio_cmd.index("-af") + 1] == engine.MONO_DOWNMIX
    assert audio_cmd[audio_cmd.index("-c:a") + 1] == "libmp3lame"

    weighted = engine.build_command(video, source, output, ffmpeg="ffmpeg", encoders=ALL_ENC,
                                    probe=_video_probe(), mono=True, mono_weights=(0.0, 1.0))
    assert weighted[weighted.index("-af") + 1] == "pan=mono|c0=0.0000*c0+1.0000*c1"

    untouched = engine.build_command(video, source, output, ffmpeg="ffmpeg", encoders=ALL_ENC,
                                     probe=_video_probe())
    assert "-af" not in untouched


def test_plan_jobs_disables_passthrough_and_changes_fingerprint(tmp_path):
    source = tmp_path / "clip.webm"
    item = SourceItem(source, None, "video", 1234)
    profile = profiles.get_profile("video_webm_av1")
    by_kind = {k: profiles.default_profile(k) for k in profiles.KINDS}
    by_kind["video"] = profile
    out = tmp_path / "out"
    plain = engine.plan_jobs([item], by_kind, out, ALL_ENC, check_disk=False)
    repaired = engine.plan_jobs([item], by_kind, out, ALL_ENC, check_disk=False,
                                mono_repair={engine.path_key(source)})
    assert plain[0].passthrough and not plain[0].mono_repair
    assert repaired[0].mono_repair and not repaired[0].passthrough
    assert engine.fingerprint_for(plain[0]) != engine.fingerprint_for(repaired[0])
    assert engine.fingerprint_for(repaired[0]) == engine.fingerprint_for(plain[0]) + "-mono5"
    no_encoder = engine.plan_jobs([item], by_kind, out, frozenset(), check_disk=False,
                                  mono_repair={engine.path_key(source)})
    assert no_encoder[0].state == engine.STATE_NO_ENCODER
    weighted = engine.plan_jobs([item], by_kind, out, ALL_ENC, check_disk=False,
                                mono_repair={engine.path_key(source)},
                                mono_downmix={engine.path_key(source): (0.1, 0.9)})
    assert weighted[0].mono_weights == (0.1, 0.9)

    # Fichiers audio : signalés pareil ; « Copie telle quelle » n'est jamais modifiée.
    song = tmp_path / "song.opus"
    audio_item = SourceItem(song, None, "audio", 1234)
    audio_by_kind = {k: profiles.default_profile(k) for k in profiles.KINDS}
    audio_jobs = engine.plan_jobs([audio_item], audio_by_kind, out, ALL_ENC, check_disk=False,
                                  mono_repair={engine.path_key(song)})
    assert audio_jobs[0].mono_repair
    copy_by_kind = dict(audio_by_kind)
    copy_by_kind["audio"] = profiles.get_profile("audio_file_copy")
    copy_jobs = engine.plan_jobs([audio_item], copy_by_kind, out, ALL_ENC, check_disk=False,
                                 mono_repair={engine.path_key(song)},
                                 mono_downmix={engine.path_key(song): (0.0, 1.0)})
    assert not copy_jobs[0].mono_repair and copy_jobs[0].mono_weights is None


def _make_clip(tmp_path: Path) -> Path:
    """Vidéo de 13 s : son droite seule de 0 à 11 s, puis vrai stéréo de 11 à 13 s."""
    wav = tmp_path / "sound.wav"
    rate = 48000
    samples = array.array("h")
    for i in range(rate * 13):
        t = i / rate
        right = int(0.4 * math.sin(2 * math.pi * 440 * t) * 32767)
        left = int(0.4 * math.sin(2 * math.pi * 660 * t) * 32767) if t >= 11.0 else 0
        samples.extend((left, right))
    with wave.open(str(wav), "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(samples.tobytes())
    clip = tmp_path / "clip.mkv"
    res = subprocess.run([FFMPEG, "-y", "-v", "error", "-f", "lavfi",
                          "-i", "testsrc2=s=64x48:d=13:r=5", "-i", str(wav),
                          "-c:v", "libx264", "-crf", "0", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                          "-c:a", "aac", "-b:a", "256k", "-shortest", str(clip)],
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stderr
    wav.unlink()
    return clip


def _streams(path: Path) -> list[dict]:
    res = subprocess.run([FFPROBE, "-v", "error", "-show_entries", "stream=codec_type,channels,sample_rate",
                          "-of", "json", str(path)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    import json
    return json.loads(res.stdout)["streams"]


def _rms(data: bytes) -> float:
    values = array.array("h")
    values.frombytes(data[:len(data) - len(data) % 2])
    if not values:
        return 0.0
    return math.sqrt(sum(float(v) * v for v in values) / len(values))


def _mono_rms(data: bytes, rate: int, start: float, end: float) -> float:
    """RMS d'une plage de temps sur du PCM 16 bits mono."""
    values = array.array("h")
    values.frombytes(data[:len(data) - len(data) % 2])
    segment = values[max(0, int(start * rate)):min(len(values), int(end * rate))]
    if not segment:
        return 0.0
    return math.sqrt(sum(float(v) * v for v in segment) / len(segment))


def _channel_rms_and_diff(data: bytes, rate: int, start: float, end: float) -> tuple[float, float, float]:
    """RMS gauche, RMS droite et écart RMS entre voies sur une plage de temps (PCM 16 bits stéréo)."""
    values = array.array("h")
    values.frombytes(data[:len(data) - len(data) % 4])
    left, right = values[0::2], values[1::2]
    a = max(0, int(start * rate))
    b = min(len(left), int(end * rate))
    seg_l, seg_r = left[a:b], right[a:b]
    if not seg_l:
        return 0.0, 0.0, 0.0
    rms_l = math.sqrt(sum(float(v) * v for v in seg_l) / len(seg_l))
    rms_r = math.sqrt(sum(float(v) * v for v in seg_r) / len(seg_r))
    diff = math.sqrt(sum(float(x - y) ** 2 for x, y in zip(seg_l, seg_r, strict=False)) / len(seg_l))
    return rms_l, rms_r, diff


@NEEDS_FFMPEG
def test_real_scan_and_worker_turn_whole_track_to_mono(qapp, tmp_path):
    from azimut.modules.convert.workers import ChannelScanWorker, ConvertOptions, ConvertWorker

    clip = _make_clip(tmp_path)
    item = SourceItem(clip, None, "video", clip.stat().st_size)
    key = engine.path_key(clip)
    worker = ChannelScanWorker([item], Path(FFMPEG), Path(FFPROBE))
    result = worker.do_work()
    assert result.checked == 1 and result.failed == 0
    assert key in result.flagged
    analysis = result.flagged[key]
    assert analysis.has_issue and analysis.one_sided_seconds >= 11.0

    profile = profiles.get_profile("video_mp4_h264")
    encoders = engine.parse_encoders(subprocess.run(
        [FFMPEG, "-hide_banner", "-encoders"], capture_output=True, text=True).stdout)
    if engine.profile_unavailable_reason(profile, encoders):
        pytest.skip("libx264 ou aac absent")
    by_kind = {kind: profiles.default_profile(kind) for kind in profiles.KINDS}
    by_kind["video"] = profile
    out = tmp_path / "out"
    converter = ConvertWorker([item], by_kind, out, Path(FFMPEG), Path(FFPROBE), encoders,
                              options=ConvertOptions(memory_guard=False, deinterlace=False,
                                                     mono_repair={key},
                                                     mono_downmix={key: analysis.downmix_weights}))
    logs: list[tuple[str, str]] = []
    converter.log.connect(lambda level, text: logs.append((level, text)))
    converter.do_work()
    produced = list(out.glob("*.mp4"))
    assert len(produced) == 1, logs
    audio = [s for s in _streams(produced[0]) if s["codec_type"] == "audio"]
    assert [s["channels"] for s in audio] == [1]           # toute la piste passe en mono
    rate = int(audio[0].get("sample_rate") or 48000)
    raw = subprocess.run([FFMPEG, "-v", "error", "-i", str(produced[0]), "-vn", "-f", "s16le", "-"],
                         capture_output=True, timeout=60).stdout
    assert _rms(raw) > 1000                                 # le son n'a pas été perdu
    full_level = 0.4 * 32767 / math.sqrt(2)
    assert _mono_rms(raw, rate, 0.5, 10.5) > 0.75 * full_level   # droite seule : niveau préservé
    assert _mono_rms(raw, rate, 11.5, 12.5) > 3000          # 11–13 s : le stéréo reste audible, en mono
    assert analysis.downmix_weights[1] > 0.75
    assert any("passe en mono" in text for _level, text in logs)


@NEEDS_FFMPEG
def test_real_scan_ignores_one_sided_passage_just_below_threshold(tmp_path):
    from azimut.modules.convert.workers import ChannelScanWorker

    wav = tmp_path / "short.wav"
    rate = 48000
    samples = array.array("h")
    for i in range(rate * 30):
        t = i / rate
        right = int(0.4 * math.sin(2 * math.pi * 440 * t) * 32767)
        left = int(0.4 * math.sin(2 * math.pi * 660 * t) * 32767) if t >= 14.5 else 0
        samples.extend((left, right))
    with wave.open(str(wav), "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(samples.tobytes())
    clip = tmp_path / "short.mkv"
    res = subprocess.run([FFMPEG, "-y", "-v", "error", "-f", "lavfi",
                          "-i", "testsrc2=s=64x48:d=30:r=5", "-i", str(wav),
                          "-c:v", "libx264", "-crf", "0", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                          "-c:a", "aac", "-b:a", "256k", "-shortest", str(clip)],
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stderr
    item = SourceItem(clip, None, "video", clip.stat().st_size)
    result = ChannelScanWorker([item], Path(FFMPEG), Path(FFPROBE)).do_work()
    assert result.checked == 1 and result.failed == 0
    assert result.flagged == {}                            # 14,5 s droite seule sur 30 s : seuil à 15 s


@NEEDS_FFMPEG
def test_real_scan_long_file_applies_cap_and_share(tmp_path):
    from azimut.modules.convert.workers import ChannelScanWorker

    rate = 8000

    def make_wav(name: str, one_sided: tuple[tuple[float, float], ...]) -> Path:
        wav = tmp_path / name
        samples = array.array("h")
        for i in range(rate * 45):
            t = i / rate
            right = int(0.4 * math.sin(2 * math.pi * 440 * t) * 32767)
            left_on = any(start <= t < end for start, end in one_sided)
            left = 0 if left_on else int(0.4 * math.sin(2 * math.pi * 660 * t) * 32767)
            samples.extend((left, right))
        with wave.open(str(wav), "wb") as handle:
            handle.setnchannels(2)
            handle.setsampwidth(2)
            handle.setframerate(rate)
            handle.writeframes(samples.tobytes())
        return wav

    split = make_wav("split.wav", ((0.0, 15.0), (16.0, 31.0)))     # 2 × 15 s séparées : non cumulées
    isolated = make_wav("isolated.wav", ((0.0, 21.0),))           # 21 s sur 45 s = 47 % : trop minoritaire
    whole = make_wav("whole.wav", ((0.0, 25.0),))                 # 25 s sur 45 s : dépasse le seuil et la part
    items = [SourceItem(path, None, "audio", path.stat().st_size) for path in (split, isolated, whole)]
    result = ChannelScanWorker(items, Path(FFMPEG), Path(FFPROBE)).do_work()
    assert result.checked == 3 and result.failed == 0
    assert engine.path_key(split) not in result.flagged
    assert engine.path_key(isolated) not in result.flagged
    assert engine.path_key(whole) in result.flagged


@NEEDS_FFMPEG
def test_real_scan_keeps_long_one_sided_passage_even_if_minority(tmp_path):
    from azimut.modules.convert.workers import ChannelScanWorker

    wav = tmp_path / "cassette.wav"
    rate = 8000
    samples = array.array("h")
    for i in range(rate * 300):
        t = i / rate
        right = int(0.4 * math.sin(2 * math.pi * 440 * t) * 32767)
        left = 0 if t < 130.0 else int(0.4 * math.sin(2 * math.pi * 660 * t) * 32767)
        samples.extend((left, right))
    with wave.open(str(wav), "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(samples.tobytes())
    item = SourceItem(wav, None, "audio", wav.stat().st_size)
    key = engine.path_key(wav)
    result = ChannelScanWorker([item], Path(FFMPEG), Path(FFPROBE)).do_work()
    assert result.checked == 1 and result.failed == 0
    analysis = result.flagged[key]                          # 130 s sur 300 s (43 %) : retenu quand même
    assert analysis.intervals == ((0.0, 130.0),)
    assert analysis.one_sided_seconds == pytest.approx(130.0)


@NEEDS_FFMPEG
def test_real_scan_short_partial_clip_is_not_flagged(tmp_path):
    from azimut.modules.convert.workers import ChannelScanWorker

    wav = tmp_path / "partial.wav"
    rate = 8000
    samples = array.array("h")
    for i in range(rate * 5):
        t = i / rate
        right = int(0.4 * math.sin(2 * math.pi * 440 * t) * 32767)
        left = int(0.4 * math.sin(2 * math.pi * 660 * t) * 32767) if t >= 4.75 else 0
        samples.extend((left, right))
    with wave.open(str(wav), "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(samples.tobytes())
    item = SourceItem(wav, None, "audio", wav.stat().st_size)
    result = ChannelScanWorker([item], Path(FFMPEG), Path(FFPROBE)).do_work()
    assert result.checked == 1 and result.failed == 0
    assert result.flagged == {}                            # 4,75 s sur 5 s : seuil = 5 s, non signalé


@NEEDS_FFMPEG
def test_real_scan_detects_noisy_quiet_side(tmp_path):
    from azimut.modules.convert.workers import ChannelScanWorker

    wav = tmp_path / "noisy.wav"
    rate = 8000
    samples = array.array("h")
    for i in range(rate * 12):
        t = i / rate
        right = int(0.2 * math.sin(2 * math.pi * 440 * t) * 32767)
        left = int(0.018 * math.sin(2 * math.pi * 660 * t) * 32767)    # bruit de fond à -38 dBFS
        samples.extend((left, right))
    with wave.open(str(wav), "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(samples.tobytes())
    item = SourceItem(wav, None, "audio", wav.stat().st_size)
    key = engine.path_key(wav)
    result = ChannelScanWorker([item], Path(FFMPEG), Path(FFPROBE)).do_work()
    assert result.checked == 1 and result.failed == 0
    analysis = result.flagged[key]
    assert analysis.intervals == ((0.0, 12.0),)            # 21 dB d'écart avec un bruit à -38 dBFS
    assert analysis.downmix_weights[1] > 0.99


@NEEDS_FFMPEG
def test_real_webm_mono_output_stays_dual_mono_stereo(qapp, tmp_path):
    from azimut.modules.convert.workers import ConvertOptions, ConvertWorker

    clip = _make_clip(tmp_path)
    item = SourceItem(clip, None, "video", clip.stat().st_size)
    key = engine.path_key(clip)
    profile = profiles.get_profile("video_webm_av1")
    encoders = engine.parse_encoders(subprocess.run(
        [FFMPEG, "-hide_banner", "-encoders"], capture_output=True, text=True).stdout)
    if engine.profile_unavailable_reason(profile, encoders):
        pytest.skip("libsvtav1 ou libopus absent")
    by_kind = {kind: profiles.default_profile(kind) for kind in profiles.KINDS}
    by_kind["video"] = profile
    out = tmp_path / "out_webm"
    converter = ConvertWorker([item], by_kind, out, Path(FFMPEG), Path(FFPROBE), encoders,
                              options=ConvertOptions(memory_guard=False, deinterlace=False,
                                                     mono_repair={key},
                                                     mono_downmix={key: (0.15, 0.85)}))
    logs: list[tuple[str, str]] = []
    converter.log.connect(lambda level, text: logs.append((level, text)))
    converter.do_work()
    produced = list(out.glob("*.webm"))
    assert len(produced) == 1, logs
    audio = [s for s in _streams(produced[0]) if s["codec_type"] == "audio"]
    assert [s["channels"] for s in audio] == [2]           # WebM reste dual-mono stéréo
    rate = int(audio[0].get("sample_rate") or 48000)
    raw = subprocess.run([FFMPEG, "-v", "error", "-i", str(produced[0]), "-vn", "-f", "s16le", "-"],
                         capture_output=True, timeout=60).stdout
    for start, end in ((0.5, 10.5), (11.5, 12.5)):
        left, right, diff = _channel_rms_and_diff(raw, rate, start, end)
        assert left > 1000 and right > 1000
        assert diff < 0.15 * max(left, right)              # même signal mono sur les deux canaux
    assert any("dual-mono" in text for _level, text in logs)


@NEEDS_FFMPEG
def test_real_file_with_short_one_sided_fragment_goes_fully_mono(qapp, tmp_path):
    from azimut.modules.convert.workers import ChannelScanWorker, ConvertOptions, ConvertWorker

    wav = tmp_path / "mixed.wav"
    rate = 48000
    samples = array.array("h")
    for i in range(rate * 15):
        t = i / rate
        right = int(0.4 * math.sin(2 * math.pi * 440 * t) * 32767)
        stereo = t >= 12.0 and not (14.0 <= t < 14.5)     # 0–12 s : droite seule ; 14–14,5 s : bref fragment droite seule
        left = int(0.4 * math.sin(2 * math.pi * 660 * t) * 32767) if stereo else 0
        samples.extend((left, right))
    with wave.open(str(wav), "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(samples.tobytes())
    clip = tmp_path / "mixed.mkv"
    res = subprocess.run([FFMPEG, "-y", "-v", "error", "-f", "lavfi",
                          "-i", "testsrc2=s=64x48:d=15:r=5", "-i", str(wav),
                          "-c:v", "libx264", "-crf", "0", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                          "-c:a", "aac", "-b:a", "256k", "-shortest", str(clip)],
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stderr
    item = SourceItem(clip, None, "video", clip.stat().st_size)
    key = engine.path_key(clip)
    scan = ChannelScanWorker([item], Path(FFMPEG), Path(FFPROBE)).do_work()
    assert scan.checked == 1 and scan.failed == 0
    analysis = scan.flagged[key]
    assert analysis.intervals == ((0.0, 12.0),)           # le fragment de 0,5 s dans le stéréo est ignoré
    assert analysis.one_sided_seconds == pytest.approx(12.0)

    profile = profiles.get_profile("video_mp4_h264")
    encoders = engine.parse_encoders(subprocess.run(
        [FFMPEG, "-hide_banner", "-encoders"], capture_output=True, text=True).stdout)
    if engine.profile_unavailable_reason(profile, encoders):
        pytest.skip("libx264 ou aac absent")
    by_kind = {kind: profiles.default_profile(kind) for kind in profiles.KINDS}
    by_kind["video"] = profile
    out = tmp_path / "out"
    converter = ConvertWorker([item], by_kind, out, Path(FFMPEG), Path(FFPROBE), encoders,
                              options=ConvertOptions(memory_guard=False, deinterlace=False,
                                                     mono_repair={key},
                                                     mono_downmix={key: analysis.downmix_weights}))
    converter.do_work()
    produced = list(out.glob("*.mp4"))
    assert len(produced) == 1
    audio = [s for s in _streams(produced[0]) if s["codec_type"] == "audio"]
    assert [s["channels"] for s in audio] == [1]
    raw = subprocess.run([FFMPEG, "-v", "error", "-i", str(produced[0]), "-vn", "-f", "s16le", "-"],
                         capture_output=True, timeout=60).stdout
    assert _mono_rms(raw, rate, 0.5, 11.5) > 3000          # 0–12 s : droite seule
    assert _mono_rms(raw, rate, 12.2, 13.8) > 3000         # 12–14 s : stéréo, désormais mono
    assert _mono_rms(raw, rate, 14.1, 14.4) > 3000         # 14–14,5 s : fragment droite seule
    assert _mono_rms(raw, rate, 14.6, 14.9) > 3000         # 14,5–15 s : stéréo, désormais mono


@NEEDS_FFMPEG
def test_real_mono_downmix_keeps_standard_level_and_single_channel(tmp_path):
    wav = tmp_path / "in.wav"
    rate = 48000
    samples = array.array("h")
    for i in range(rate * 2):
        t = i / rate
        right = int(0.4 * math.sin(2 * math.pi * 440 * t) * 32767)
        left = int(0.4 * math.sin(2 * math.pi * 660 * t) * 32767) if t >= 1.0 else 0
        samples.extend((left, right))
    with wave.open(str(wav), "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(samples.tobytes())
    out = tmp_path / "out.wav"
    res = subprocess.run([FFMPEG, "-y", "-v", "error", "-i", str(wav), "-af",
                          engine.MONO_DOWNMIX, "-c:a", "pcm_s16le", str(out)],
                         capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    with wave.open(str(out), "rb") as handle:
        assert handle.getnchannels() == 1 and handle.getnframes() == rate * 2
        raw = handle.readframes(handle.getnframes())
    expected = 0.5 * 0.4 * 32767 / math.sqrt(2)          # 0,5 × le côté droit seul
    assert _mono_rms(raw, rate, 0.2, 0.8) == pytest.approx(expected, rel=0.02)
    assert _mono_rms(raw, rate, 1.2, 1.8) > expected     # le stéréo reste présent


@NEEDS_FFMPEG
def test_real_audio_file_is_flagged_and_converted_to_mono(qapp, tmp_path):
    from azimut.modules.convert.workers import ChannelScanWorker, ConvertOptions, ConvertWorker

    wav = tmp_path / "song.wav"
    rate = 48000
    samples = array.array("h")
    for i in range(rate * 4):
        t = i / rate
        samples.extend((0, int(0.4 * math.sin(2 * math.pi * 440 * t) * 32767)))
    with wave.open(str(wav), "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(samples.tobytes())
    item = SourceItem(wav, None, "audio", wav.stat().st_size)
    key = engine.path_key(wav)
    scan = ChannelScanWorker([item], Path(FFMPEG), Path(FFPROBE)).do_work()
    assert scan.checked == 1 and scan.failed == 0 and key in scan.flagged

    encoders = engine.parse_encoders(subprocess.run(
        [FFMPEG, "-hide_banner", "-encoders"], capture_output=True, text=True).stdout)
    analysis = scan.flagged[key]
    assert analysis.downmix_weights == (0.0, 1.0)          # voie gauche quasi silencieuse : droite seule
    assert analysis.downmix_weights[1] == pytest.approx(1.0, abs=0.001)
    expected = 0.4 * 32767 / math.sqrt(2)                 # niveau d'origine de la voie droite
    tested = 0
    for pid, ext, tolerance in (("audio_wav", "wav", 0.02), ("audio_aac", "m4a", 0.05)):
        profile = profiles.get_profile(pid)
        if engine.profile_unavailable_reason(profile, encoders):
            continue
        tested += 1
        by_kind = {kind: profiles.default_profile(kind) for kind in profiles.KINDS}
        by_kind["audio"] = profile
        out = tmp_path / f"out_{ext}"
        converter = ConvertWorker([item], by_kind, out, Path(FFMPEG), Path(FFPROBE), encoders,
                                  options=ConvertOptions(memory_guard=False, deinterlace=False,
                                                         mono_repair={key},
                                                         mono_downmix={key: analysis.downmix_weights}))
        converter.do_work()
        produced = list(out.glob(f"*.{ext}"))
        assert len(produced) == 1
        audio = [s for s in _streams(produced[0]) if s["codec_type"] == "audio"]
        assert [s["channels"] for s in audio] == [1]   # une seule piste mono, même en M4A
        raw = subprocess.run([FFMPEG, "-v", "error", "-i", str(produced[0]), "-f", "s16le", "-"],
                             capture_output=True, timeout=60).stdout
        assert _mono_rms(raw, rate, 0.5, 3.5) == pytest.approx(expected, rel=tolerance)
    if not tested:
        pytest.skip("encodeurs audio absents")


@NEEDS_FFMPEG
def test_real_mixed_file_uses_weighted_downmix(qapp, tmp_path):
    from azimut.modules.convert.workers import ChannelScanWorker, ConvertOptions, ConvertWorker

    wav = tmp_path / "mixed.wav"
    rate = 8000
    samples = array.array("h")
    for i in range(rate * 40):
        t = i / rate
        right = int(0.4 * math.sin(2 * math.pi * 440 * t) * 32767)
        left = 0 if t < 20.0 else int(0.4 * math.sin(2 * math.pi * 660 * t) * 32767)
        samples.extend((left, right))
    with wave.open(str(wav), "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(samples.tobytes())
    item = SourceItem(wav, None, "audio", wav.stat().st_size)
    key = engine.path_key(wav)
    scan = ChannelScanWorker([item], Path(FFMPEG), Path(FFPROBE)).do_work()
    analysis = scan.flagged[key]
    assert analysis.downmix_weights == (0.3333, 0.6667)

    profile = profiles.get_profile("audio_wav")
    encoders = engine.parse_encoders(subprocess.run(
        [FFMPEG, "-hide_banner", "-encoders"], capture_output=True, text=True).stdout)
    if engine.profile_unavailable_reason(profile, encoders):
        pytest.skip("pcm_s16le absent")
    by_kind = {kind: profiles.default_profile(kind) for kind in profiles.KINDS}
    by_kind["audio"] = profile
    out = tmp_path / "out_mixed"
    converter = ConvertWorker([item], by_kind, out, Path(FFMPEG), Path(FFPROBE), encoders,
                              options=ConvertOptions(memory_guard=False, deinterlace=False,
                                                     mono_repair={key},
                                                     mono_downmix={key: analysis.downmix_weights}))
    converter.do_work()
    produced = list(out.glob("*.wav"))
    assert len(produced) == 1
    raw = subprocess.run([FFMPEG, "-v", "error", "-i", str(produced[0]), "-f", "s16le", "-"],
                         capture_output=True, timeout=60).stdout
    full_level = 0.4 * 32767 / math.sqrt(2)
    assert _mono_rms(raw, rate, 0.5, 19.5) == pytest.approx(full_level * 0.6667, rel=0.03)
    assert _mono_rms(raw, rate, 20.5, 39.5) > 3000         # stéréo mixé avec les mêmes poids


@NEEDS_FFMPEG
def test_real_worker_leaves_unflagged_file_stereo(qapp, tmp_path):
    from azimut.modules.convert.workers import ConvertOptions, ConvertWorker

    clip = _make_clip(tmp_path)
    item = SourceItem(clip, None, "video", clip.stat().st_size)
    profile = profiles.get_profile("video_mp4_h264")
    encoders = engine.parse_encoders(subprocess.run(
        [FFMPEG, "-hide_banner", "-encoders"], capture_output=True, text=True).stdout)
    if engine.profile_unavailable_reason(profile, encoders):
        pytest.skip("libx264 ou aac absent")
    by_kind = {kind: profiles.default_profile(kind) for kind in profiles.KINDS}
    by_kind["video"] = profile
    out = tmp_path / "out"
    logs: list[tuple[str, str]] = []
    converter = ConvertWorker([item], by_kind, out, Path(FFMPEG), Path(FFPROBE), encoders,
                              options=ConvertOptions(memory_guard=False, deinterlace=False,
                                                     mono_repair=frozenset()))
    converter.log.connect(lambda level, text: logs.append((level, text)))
    converter.do_work()
    produced = list(out.glob("*.mp4"))
    assert len(produced) == 1, logs
    assert not any("passe en mono" in text for _level, text in logs)
    audio = [s for s in _streams(produced[0]) if s["codec_type"] == "audio"]
    assert [s["channels"] for s in audio] == [2]
    rate = int(audio[0].get("sample_rate") or 48000)
    raw = subprocess.run([FFMPEG, "-v", "error", "-i", str(produced[0]), "-vn", "-f", "s16le", "-"],
                         capture_output=True, timeout=60).stdout
    left, right, _diff = _channel_rms_and_diff(raw, rate, 0.5, 2.5)
    assert right > 6500 and left < 0.1 * right             # droite seule d'origine, inchangée


def test_channel_worker_only_scans_video_and_audio(tmp_path):
    from azimut.modules.convert.workers import ChannelScanWorker

    items = [SourceItem(tmp_path / "a.mkv", None, "video", 10),
             SourceItem(tmp_path / "b.opus", None, "audio", 10),
             SourceItem(tmp_path / "c.jpg", None, "image", 10)]
    worker = ChannelScanWorker(items, Path("ffmpeg"), Path("ffprobe"))
    assert [it.kind for it in worker._items] == ["video", "audio"]


def test_channel_worker_logs_and_records_skipped_media(qapp, monkeypatch):
    import json
    from types import SimpleNamespace

    from azimut.modules.convert.workers import ChannelScanWorker

    def run(streams, expected):
        source = Path("/tmp/clip.mkv")
        worker = ChannelScanWorker([SourceItem(source, None, "video", 10)], Path("ffmpeg"), Path("ffprobe"))

        def fake_run_process(cmd, **kwargs):
            return SimpleNamespace(
                returncode=0, stderr="", cancelled=False, timed_out=False, stalled=False,
                stdout=json.dumps({"format": {"duration": "10"},
                                   "streams": [{"codec_type": "video", "codec_name": "h264"}, *streams]}))

        monkeypatch.setattr(worker, "run_process", fake_run_process)
        logs: list[tuple[str, str]] = []
        worker.log.connect(lambda level, text: logs.append((level, text)))
        result = worker.do_work()
        assert result.skipped == 1 and result.checked == 0 and not result.flagged
        assert result.skipped_keys == {engine.path_key(source)}
        assert any(expected in text for _level, text in logs)

    run([{"index": 1, "codec_type": "audio", "codec_name": "aac", "channels": 1}], "stéréo 2 canaux")
    run([{"index": 1, "codec_type": "audio", "codec_name": "aac", "channels": 2},
         {"index": 2, "codec_type": "audio", "codec_name": "aac", "channels": 2}], "2 pistes audio")


def test_mono_option_is_a_switch_in_output_card_enabled_by_default(qapp, monkeypatch):
    from azimut.modules.convert import window as convert_window
    from azimut.ui.controls import SwitchRow
    from azimut.ui.widgets import Card

    win = convert_window.ConvertWindow()
    win._probe_timer.stop()
    try:
        assert not hasattr(win, "btn_mono")
        assert isinstance(win.chk_mono, SwitchRow)
        assert win.chk_mono.text() == "Passer en mono"
        assert win.chk_mono.isChecked() and win.chk_mono.isEnabled()
        card = win.chk_mono.parentWidget()
        assert isinstance(card, Card)
        assert card.title_label is not None and card.title_label.text() == "Sortie"
        assert win.chk_mono.switch is not None
        assert "toute sa piste audio passe en mono" in win.chk_mono.toolTip()
        assert win._convert_options().mono_repair == frozenset()
        win.chk_mono.setChecked(False)
        assert win.prefs.get("mono_repair") is False
    finally:
        win.close()
        win.deleteLater()
        qapp.processEvents()

    reopened = convert_window.ConvertWindow()
    reopened._probe_timer.stop()
    try:
        assert not reopened.chk_mono.isChecked() and reopened.chk_mono.isEnabled()
        assert reopened.prefs.get("mono_repair") is False
        reopened._bins_ok = True
        reopened._ffmpeg = Path("ffmpeg")
        reopened._ffprobe = Path("ffprobe")
        captured: dict = {}
        monkeypatch.setattr(reopened, "run_worker",
                            lambda worker, **kwargs: captured.update(worker=worker, **kwargs))
        reopened._on_scanned([SourceItem(Path("/tmp/a.mkv"), None, "video", 1000),
                              SourceItem(Path("/tmp/b.opus"), None, "audio", 1000)])
        qapp.processEvents()
        assert not captured                           # option décochée : aucun scan lancé
        reopened.chk_mono.setChecked(True)
        assert reopened.prefs.get("mono_repair") is True
        assert isinstance(captured["worker"], convert_window.ChannelScanWorker)
        assert [it.kind for it in captured["worker"]._items] == ["video", "audio"]
    finally:
        reopened.close()
        reopened.deleteLater()
        qapp.processEvents()


def test_pending_mono_scan_resumes_when_binaries_return(qapp, monkeypatch):
    from azimut.core.binaries import BinaryNotFoundError
    from azimut.modules.convert import window as convert_window

    win = convert_window.ConvertWindow()
    win._probe_timer.stop()
    try:
        video = SourceItem(Path("/tmp/a.mkv"), None, "video", 1000)
        win._items = [video]
        win._keys = {engine.path_key(video.path)}
        win._bins_ok = False
        win._ffmpeg = win._ffprobe = None
        win._render_queue()

        def missing(name: str):
            raise BinaryNotFoundError(name)

        monkeypatch.setattr(convert_window.binaries, "require", missing)
        captured: dict = {}
        monkeypatch.setattr(win, "run_worker",
                            lambda worker, **kwargs: captured.update(worker=worker, **kwargs))
        win._start_mono_scan()
        assert not captured and win._mono_scan_pending

        monkeypatch.setattr(convert_window.binaries, "require", lambda name: Path(name))
        assert win._locate_binaries(log=False)
        qapp.processEvents()
        assert not win._mono_scan_pending
        assert isinstance(captured.get("worker"), convert_window.ChannelScanWorker)
    finally:
        win.close()
        win.deleteLater()
        qapp.processEvents()


def test_mono_switch_is_locked_during_a_worker_and_restored(qapp):
    import threading
    import time

    from azimut.core.workers import BaseWorker
    from azimut.modules.convert import window as convert_window

    class BlockingWorker(BaseWorker):
        def __init__(self) -> None:
            super().__init__()
            self.started = threading.Event()
            self.release = threading.Event()

        def do_work(self):
            self.started.set()
            while not self.release.wait(0.02):
                self.check_cancelled()
            self.summary = "terminé"
            return None

    win = convert_window.ConvertWindow()
    win._probe_timer.stop()
    worker = BlockingWorker()
    try:
        win.run_worker(worker, lock_widgets=win._lockables)
        assert worker.started.wait(2)
        assert win.is_busy()
        assert not win.chk_mono.isEnabled() and not win.chk_mono.switch.isEnabled()
        worker.release.set()
        deadline = time.monotonic() + 2.0
        while win.is_busy() and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.01)
        assert not win.is_busy()
        assert win.chk_mono.isEnabled() and win.chk_mono.switch.isEnabled()
    finally:
        worker.release.set()
        win.close()
        win.deleteLater()
        qapp.processEvents()


def test_window_mono_cache_revalidates_and_remembers_skipped(qapp, monkeypatch, tmp_path):
    from azimut.modules.convert import window as convert_window
    from azimut.modules.convert.workers import ChannelScanResult

    win = convert_window.ConvertWindow()
    win._probe_timer.stop()
    try:
        win._bins_ok = True
        win._ffmpeg = Path("ffmpeg")
        win._ffprobe = Path("ffprobe")
        file_a = tmp_path / "a.mkv"
        file_b = tmp_path / "b.mkv"
        file_a.write_bytes(b"0" * 1000)
        file_b.write_bytes(b"0" * 2000)
        video_a = SourceItem(file_a, None, "video", 1000)
        video_b = SourceItem(file_b, None, "video", 2000)
        win._items = [video_a, video_b]
        win._keys = {engine.path_key(it.path) for it in win._items}
        win._render_queue()
        captured: dict = {}
        monkeypatch.setattr(win, "run_worker", lambda worker, **kwargs: captured.update(worker=worker, **kwargs))
        win.chk_mono.setChecked(False)
        win.chk_mono.setChecked(True)
        assert isinstance(captured["worker"], convert_window.ChannelScanWorker)
        key_a, key_b = engine.path_key(video_a.path), engine.path_key(video_b.path)
        analysis = probing.ChannelAnalysis(intervals=((0.0, 16.0),), one_sided_seconds=16.0, duration=30.0,
                                           downmix_weights=(0.2, 0.8))
        captured["on_completed"](ChannelScanResult(
            flagged={key_a: analysis}, analyzed=frozenset({key_a}), checked=1, skipped=1,
            skipped_keys=frozenset({key_b})))
        assert win._mono_repair == {key_a}
        assert win._convert_options().mono_downmix == {key_a: (0.2, 0.8)}
        assert win._mono_cache[key_b][1] is None          # vidéo ignorée mémorisée, pas réanalysée

        file_a.write_bytes(b"1" * 1500)
        win._items[0] = SourceItem(file_a, None, "video", 1500)
        win._refresh_mono_repair()
        assert win._mono_repair == set()
        assert win._convert_options().mono_downmix == {}
        assert win.chk_mono.isChecked()
        captured.clear()
        win.chk_mono.setChecked(False)
        win.chk_mono.setChecked(True)
        assert [it.size for it in captured["worker"]._items] == [1500]
    finally:
        win.close()
        win.deleteLater()
        qapp.processEvents()


def test_window_failed_mono_analysis_is_retried(qapp, monkeypatch, tmp_path):
    from azimut.modules.convert import window as convert_window
    from azimut.modules.convert.workers import ChannelScanResult

    win = convert_window.ConvertWindow()
    win._probe_timer.stop()
    try:
        win._bins_ok = True
        win._ffmpeg = Path("ffmpeg")
        win._ffprobe = Path("ffprobe")
        file_a = tmp_path / "a.mkv"
        file_a.write_bytes(b"0" * 1000)
        video_a = SourceItem(file_a, None, "video", 1000)
        win._items = [video_a]
        win._keys = {engine.path_key(file_a)}
        win._render_queue()
        captured: dict = {}
        logged: list[tuple[str, str]] = []
        original_log = win.log_panel.append_log
        monkeypatch.setattr(win.log_panel, "append_log",
                            lambda level, text: (logged.append((level, text)), original_log(level, text)))
        monkeypatch.setattr(win, "run_worker", lambda worker, **kwargs: captured.update(worker=worker, **kwargs))
        win.chk_mono.setChecked(False)
        win.chk_mono.setChecked(True)
        key = engine.path_key(file_a)
        captured["on_completed"](ChannelScanResult(
            flagged={}, analyzed=frozenset(), checked=0, failed=1, failed_keys=frozenset({key})))
        assert key not in win._mono_cache               # échec non mémorisé : il sera retenté
        assert win._mono_repair == set()
        assert any("seront réessayés" in text for _level, text in logged)
        assert not any("Aucun fichier avec un son uniquement" in text for _level, text in logged)
        captured.clear()
        win.chk_mono.setChecked(False)
        win.chk_mono.setChecked(True)
        assert [engine.path_key(it.path) for it in captured["worker"]._items] == [key]
    finally:
        win.close()
        win.deleteLater()
        qapp.processEvents()


def test_window_switch_marks_and_unmarks_media(qapp, monkeypatch, tmp_path):
    from azimut.modules.convert import window as convert_window
    from azimut.modules.convert.workers import ChannelScanResult

    win = convert_window.ConvertWindow()
    win._probe_timer.stop()
    try:
        win._bins_ok = True
        win._ffmpeg = Path("ffmpeg")
        win._ffprobe = Path("ffprobe")
        file_a = tmp_path / "a.mkv"
        file_b = tmp_path / "b.mkv"
        file_c = tmp_path / "sound.opus"
        file_a.write_bytes(b"0" * 1000)
        file_b.write_bytes(b"0" * 2000)
        file_c.write_bytes(b"0" * 700)
        video_a = SourceItem(file_a, None, "video", 1000)
        video_b = SourceItem(file_b, None, "video", 2000)
        song = SourceItem(file_c, None, "audio", 700)
        image = SourceItem(tmp_path / "d.jpg", None, "image", 500)
        captured: dict = {}
        monkeypatch.setattr(win, "run_worker", lambda worker, **kwargs: captured.update(worker=worker, **kwargs))
        win._on_scanned([video_a, video_b, song, image])
        qapp.processEvents()
        assert win.chk_mono.isChecked() and win.chk_mono.isEnabled()
        assert isinstance(captured["worker"], convert_window.ChannelScanWorker)
        assert [engine.path_key(it.path) for it in captured["worker"]._items] == [
            engine.path_key(video_a.path), engine.path_key(video_b.path), engine.path_key(song.path)]

        key_a, key_b, key_c = (engine.path_key(video_a.path), engine.path_key(video_b.path),
                               engine.path_key(song.path))
        analysis = probing.ChannelAnalysis(intervals=((0.0, 16.0),), one_sided_seconds=16.0, duration=30.0)
        captured["on_completed"](ChannelScanResult(flagged={key_a: analysis, key_c: analysis},
                                                  analyzed=frozenset({key_a, key_b, key_c}), checked=3))
        assert win._mono_repair == {key_a, key_c}
        rows = {row["file"]: row for row in win.table.data_model.rows()}
        assert "Mono" in rows["a.mkv"]["profile"] and "Mono" not in rows["b.mkv"]["profile"]
        assert "Mono" in rows["sound.opus"]["profile"]
        options = win._convert_options()
        assert options.mono_repair == {key_a, key_c}
        assert options.mono_downmix == {key_a: (0.5, 0.5), key_c: (0.5, 0.5)}

        # Décoché, le passage en mono laisse le son d'origine.
        win.chk_mono.setChecked(False)
        assert win._mono_repair == set()
        rows = {row["file"]: row for row in win.table.data_model.rows()}
        assert "Mono" not in rows["a.mkv"]["profile"] and "Mono" not in rows["sound.opus"]["profile"]
        assert win._convert_options().mono_repair == frozenset()
        assert win._convert_options().mono_downmix == {}
        assert win.chk_mono.isEnabled()

        # Réactivé, il retrouve l'analyse en cache sans relancer de scan.
        captured.clear()
        win.chk_mono.setChecked(True)
        assert not captured
        assert win._mono_repair == {key_a, key_c}
        rows = {row["file"]: row for row in win.table.data_model.rows()}
        assert "Mono" in rows["a.mkv"]["profile"] and "Mono" in rows["sound.opus"]["profile"]

        # Copie telle quelle (audio ou piste audio vidéo) : aucun passage en mono possible, marque cachée.
        win.codec_tree.set_selected("audio", "audio_file_copy")
        win.codec_tree.set_video_audio("audio_copy")
        win._render_queue()
        rows = {row["file"]: row for row in win.table.data_model.rows()}
        assert "Mono" not in rows["sound.opus"]["profile"]
        assert "Mono" not in rows["a.mkv"]["profile"]
    finally:
        win.close()
        win.deleteLater()
        qapp.processEvents()
