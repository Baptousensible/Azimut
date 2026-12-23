"""Son présent d'un seul côté : analyse des canaux et recentrage en mono des passages concernés."""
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


def test_meter_merges_silences_but_not_stereo_passages():
    frames = []
    frames += [(i * 0.25, -80, -20) for i in range(0, 8)]      # 0–2 s : droite seule
    frames += [(i * 0.25, -80, -80) for i in range(8, 10)]     # 2–2,5 s : silence (prolonge)
    frames += [(i * 0.25, -20, -80) for i in range(10, 16)]    # 2,5–4 s : gauche seule
    frames += [(i * 0.25, -20, -20) for i in range(16, 24)]    # 4–6 s : vrai stéréo
    frames += [(24 * 0.25, -20, -80)]                          # 6–6,25 s : gauche seule
    frames += [(i * 0.25, -20, -20) for i in range(25, 28)]    # 6,25–7 s : stéréo
    analysis = _analyze(frames)
    assert analysis is not None and analysis.has_issue
    assert analysis.intervals == ((0.0, 4.0),)                 # le bref passage de 0,25 s est ignoré
    assert analysis.one_sided_seconds == pytest.approx(3.5)
    assert analysis.duration == pytest.approx(7.0)


def test_meter_ignores_short_blip_and_handles_minus_inf():
    short = _analyze([(i * 0.25, -80, -20) for i in range(4)])
    assert short is not None and not short.has_issue
    assert short.intervals == ()
    assert short.one_sided_seconds == pytest.approx(0.0)
    silent_left = _analyze([(i * 0.25, "-inf", -20) for i in range(10)])
    assert silent_left is not None and silent_left.has_issue
    assert silent_left.intervals == ((0.0, 2.5),)
    assert silent_left.one_sided_seconds == pytest.approx(2.5)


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
    # Un passage d'au moins 2 s reste réparé, même suivi d'un court fragment.
    long_then_short = _analyze([(i * 0.25, -80, -20) for i in range(8)]
                               + [(2.0 + i * 0.25, -20, -20) for i in range(2)]
                               + [(2.5, -80, -20)])
    assert long_then_short is not None and long_then_short.has_issue
    assert long_then_short.intervals == ((0.0, 2.0),)
    assert long_then_short.one_sided_seconds == pytest.approx(2.0)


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


def test_mono_filter_cleans_intervals_and_only_centers_them():
    chain = engine.mono_repair_filter([
        (2.0, 4.0), (0.0, 1.0), (1.0, 1.5), (3.0, 4.5), ("bad", 2), (5, 5),
        (float("nan"), 1), (-3.0, 0.5),
    ])
    assert chain.startswith("asetnsamples=n=128:p=0,asplit=2[s0_orig_in][s0_center_in];")
    assert engine.MONO_CENTER in chain
    assert "clip((t+0.020)/0.020,0,1)*clip((1.520-t)/0.020,0,1)" in chain
    assert "clip((t-1.980)/0.020,0,1)*clip((4.520-t)/0.020,0,1)" in chain
    assert "+clip(" in chain and "volume=volume='1-(" in chain and "volume=volume='(" in chain
    assert "amix=inputs=2:normalize=0:duration=first" in chain
    assert chain.endswith("aformat=channel_layouts=stereo")
    assert "pan=mono" not in chain
    assert engine.mono_repair_filter([]) == "anull"
    many = [(i * 2.0, i * 2.0 + 0.5) for i in range(301)]
    many_chain = engine.mono_repair_filter(many)
    assert "pan=stereo|c0=0.5" not in many_chain            # aucun repli tout-en-mono
    assert engine.MONO_CENTER in many_chain and many_chain.count("clip(") >= 301 * 4
    # Reprise sans filtre de canaux : le `aformat` final disparaît, le recentrage reste.
    plain_chain = engine.mono_repair_filter([(0.0, 1.0)], layout=False)
    assert engine.MONO_CENTER in plain_chain
    assert "aformat=channel_layouts=stereo" not in plain_chain
    # Nettoyage défensif des valeurs venues d'un appel direct.
    assert engine.clean_mono_intervals("bad") == []
    assert engine.clean_mono_intervals(None) == []
    assert engine.clean_mono_intervals({0: (1.0, 2.0)}) == []
    assert engine.clean_mono_intervals([(0.0, 1.0), ("bad", 2), (float("inf"), 3), (2.0, 2.0)]) == [(0.0, 1.0)]
    assert engine.clean_mono_intervals([(0.0, 1.0), (1.02, 2.0)]) == [(0.0, 2.0)]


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


def test_build_command_keeps_stereo_outside_flagged_intervals(tmp_path):
    source = tmp_path / "clip.mkv"
    output = tmp_path / "out.mp4"
    cmd = engine.build_command(profiles.get_profile("video_mp4_h264"), source, output, ffmpeg="ffmpeg",
                               encoders=ALL_ENC, probe=_video_probe(), mono_intervals=[(0.0, 2.0)])
    audio_filter = cmd[cmd.index("-af") + 1]
    assert engine.MONO_CENTER in audio_filter
    assert "clip((t+0.020)/0.020,0,1)*clip((2.020-t)/0.020,0,1)" in audio_filter
    assert "pan=mono" not in audio_filter
    assert audio_filter.endswith("aformat=channel_layouts=stereo")
    assert cmd[cmd.index("-c:a") + 1] == "aac"
    assert "copy" not in cmd

    webm = tmp_path / "out.webm"
    webm_cmd = engine.build_command(profiles.get_profile("video_webm_av1"), source, webm, ffmpeg="ffmpeg",
                                    encoders=ALL_ENC, probe=_video_probe(codec_name="opus"),
                                    mono_intervals=[(0.0, 2.0)])
    webm_filter = webm_cmd[webm_cmd.index("-af") + 1]
    assert engine.MONO_CENTER in webm_filter
    assert "pan=mono" not in webm_filter
    assert webm_cmd[webm_cmd.index("-c:a") + 1] == "libopus"

    multi = _video_probe()
    multi.audio.append({"index": 2, "codec_name": "aac", "channels": 2})
    multi.audio_total = 2
    plain = engine.build_command(profiles.get_profile("video_mp4_h264"), source, output, ffmpeg="ffmpeg",
                                 encoders=ALL_ENC, probe=multi, mono_intervals=[(0.0, 2.0)])
    assert engine.MONO_CENTER not in " ".join(plain)
    assert "asplit=2[orig_in]" not in " ".join(plain)

    # Reprise sans filtre de canaux : le filtre mono ne remet pas de `aformat`.
    plain_audio = engine.build_command(profiles.get_profile("video_mp4_h264"), source, output,
                                       ffmpeg="ffmpeg", encoders=ALL_ENC, probe=_video_probe(),
                                       mono_intervals=[(0.0, 2.0)], plain_audio=True)
    plain_filter = plain_audio[plain_audio.index("-af") + 1]
    assert engine.MONO_CENTER in plain_filter
    assert "aformat=channel_layouts=stereo" not in plain_filter

    empty = engine.build_command(profiles.get_profile("video_mp4_h264"), source, output,
                                 ffmpeg="ffmpeg", encoders=ALL_ENC, probe=_video_probe(),
                                 mono_intervals=[])
    assert "-af" not in empty and engine.MONO_CENTER not in " ".join(empty)

    # Graphe long : lu depuis un fichier, mappé sur sa sortie dédiée, sans `-af`.
    script = tmp_path / "mono_filter.txt"
    scripted = engine.build_command(profiles.get_profile("video_mp4_h264"), source, output,
                                    ffmpeg="ffmpeg", encoders=ALL_ENC, probe=_video_probe(),
                                    mono_intervals=[(0.0, 2.0)], mono_script_path=script,
                                    mono_script_option="-filter_complex_script")
    assert "-af" not in scripted
    assert scripted[scripted.index("-filter_complex_script") + 1] == str(script)
    assert scripted[scripted.index("[az_mono]") - 1] == "-map"
    assert engine.build_command(profiles.get_profile("video_mp4_h264"), source, output,
                                ffmpeg="ffmpeg", encoders=ALL_ENC, probe=_video_probe(),
                                mono_intervals=[(0.0, 2.0)], mono_script_path=script,
                                mono_script_option="--option-inconnue").count("-/filter_complex") == 1

    graph = engine.mono_filter_graph([(0.0, 2.0)], 3)
    assert graph.startswith("[0:3]asetnsamples=n=128:p=0,asplit=2[s0_orig_in][s0_center_in];")
    assert graph.endswith(",aformat=channel_layouts=stereo[az_mono]")
    assert "aformat=channel_layouts=stereo" not in engine.mono_filter_graph([(0.0, 2.0)], 3, layout=False)
    probe_cmd = engine.build_filter_script_probe_command("ffmpeg", "-/filter_complex", script)
    assert "-/filter_complex" in probe_cmd and str(script) in probe_cmd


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
    assert engine.fingerprint_for(repaired[0]) == engine.fingerprint_for(plain[0]) + "-mono3"
    no_encoder = engine.plan_jobs([item], by_kind, out, frozenset(), check_disk=False,
                                  mono_repair={engine.path_key(source)})
    assert no_encoder[0].state == engine.STATE_NO_ENCODER


def _make_clip(tmp_path: Path) -> Path:
    """Vidéo de 5 s : son droite seule de 0 à 3 s, puis vrai stéréo de 3 à 5 s."""
    wav = tmp_path / "sound.wav"
    rate = 48000
    samples = array.array("h")
    for i in range(rate * 5):
        t = i / rate
        right = int(0.4 * math.sin(2 * math.pi * 440 * t) * 32767)
        left = int(0.4 * math.sin(2 * math.pi * 660 * t) * 32767) if t >= 3.0 else 0
        samples.extend((left, right))
    with wave.open(str(wav), "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(samples.tobytes())
    clip = tmp_path / "clip.mkv"
    res = subprocess.run([FFMPEG, "-y", "-v", "error", "-f", "lavfi",
                          "-i", "testsrc2=s=64x48:d=5:r=5", "-i", str(wav),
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
def test_real_scan_and_worker_center_one_sided_passages_only(qapp, tmp_path):
    from azimut.modules.convert.workers import ChannelScanWorker, ConvertOptions, ConvertWorker

    clip = _make_clip(tmp_path)
    item = SourceItem(clip, None, "video", clip.stat().st_size)
    key = engine.path_key(clip)
    worker = ChannelScanWorker([item], Path(FFMPEG), Path(FFPROBE))
    result = worker.do_work()
    assert result.checked == 1 and result.failed == 0
    assert key in result.flagged
    analysis = result.flagged[key]
    assert analysis.has_issue and analysis.one_sided_seconds >= 2.0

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
                                                     mono_repair={key: analysis.intervals}))
    logs: list[tuple[str, str]] = []
    converter.log.connect(lambda level, text: logs.append((level, text)))
    converter.do_work()
    produced = list(out.glob("*.mp4"))
    assert len(produced) == 1, logs
    audio = [s for s in _streams(produced[0]) if s["codec_type"] == "audio"]
    assert [s["channels"] for s in audio] == [2]           # la piste reste stéréo pour les passages stéréo
    rate = int(audio[0].get("sample_rate") or 48000)
    raw = subprocess.run([FFMPEG, "-v", "error", "-i", str(produced[0]), "-vn", "-f", "s16le", "-"],
                         capture_output=True, timeout=60).stdout
    assert _rms(raw) > 1000                                 # le son n'a pas été perdu
    l_one, r_one, diff_one = _channel_rms_and_diff(raw, rate, 0.5, 2.5)
    assert l_one > 6500 and r_one > 6500                    # 0–3 s : droite recentrée, volume d'origine gardé
    assert diff_one < 0.05 * l_one                          # et les deux voies sont identiques (mono centré)
    l_stereo, r_stereo, diff_stereo = _channel_rms_and_diff(raw, rate, 3.5, 4.5)
    assert l_stereo > 3000 and r_stereo > 3000              # 3–5 s : le vrai stéréo est conservé
    assert diff_stereo > 0.5 * l_stereo                     # voies gauche et droite toujours distinctes
    assert any("recentrés en mono" in text for _level, text in logs)


@NEEDS_FFMPEG
def test_real_short_one_sided_fragment_in_stereo_stays_untouched(qapp, tmp_path):
    from azimut.modules.convert.workers import ChannelScanWorker, ConvertOptions, ConvertWorker

    wav = tmp_path / "mixed.wav"
    rate = 48000
    samples = array.array("h")
    for i in range(rate * 6):
        t = i / rate
        right = int(0.4 * math.sin(2 * math.pi * 440 * t) * 32767)
        stereo = t >= 3.0 and not (4.5 <= t < 5.0)       # 0–3 s : droite seule ; 4,5–5 s : bref fragment droite seule
        left = int(0.4 * math.sin(2 * math.pi * 660 * t) * 32767) if stereo else 0
        samples.extend((left, right))
    with wave.open(str(wav), "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(samples.tobytes())
    clip = tmp_path / "mixed.mkv"
    res = subprocess.run([FFMPEG, "-y", "-v", "error", "-f", "lavfi",
                          "-i", "testsrc2=s=64x48:d=6:r=5", "-i", str(wav),
                          "-c:v", "libx264", "-crf", "0", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                          "-c:a", "aac", "-b:a", "256k", "-shortest", str(clip)],
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stderr
    item = SourceItem(clip, None, "video", clip.stat().st_size)
    key = engine.path_key(clip)
    scan = ChannelScanWorker([item], Path(FFMPEG), Path(FFPROBE)).do_work()
    assert scan.checked == 1 and scan.failed == 0
    analysis = scan.flagged[key]
    assert analysis.intervals == ((0.0, 3.0),)            # le fragment de 0,5 s dans le stéréo est ignoré
    assert analysis.one_sided_seconds == pytest.approx(3.0)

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
                                                     mono_repair={key: analysis.intervals}))
    converter.do_work()
    produced = list(out.glob("*.mp4"))
    assert len(produced) == 1
    raw = subprocess.run([FFMPEG, "-v", "error", "-i", str(produced[0]), "-vn", "-f", "s16le", "-"],
                         capture_output=True, timeout=60).stdout
    l_one, r_one, diff_one = _channel_rms_and_diff(raw, rate, 0.5, 2.5)
    assert l_one > 6500 and r_one > 6500 and diff_one < 0.05 * l_one
    l_st, r_st, diff_st = _channel_rms_and_diff(raw, rate, 3.2, 4.3)
    assert l_st > 3000 and r_st > 3000 and diff_st > 0.5 * l_st
    l_frag, r_frag, _diff_frag = _channel_rms_and_diff(raw, rate, 4.6, 4.9)
    assert r_frag > 6500 and l_frag < 0.1 * r_frag         # fragment droite seule laissé tel quel
    l_st2, r_st2, diff_st2 = _channel_rms_and_diff(raw, rate, 5.2, 5.8)
    assert diff_st2 > 0.5 * l_st2                          # le stéréo qui suit reste stéréo


@NEEDS_FFMPEG
def test_real_mono_filter_handles_several_intervals_and_keeps_stereo_gaps(tmp_path):
    wav = tmp_path / "in.wav"
    rate = 48000
    samples = array.array("h")
    for i in range(rate * 4):
        t = i / rate
        right = int(0.4 * math.sin(2 * math.pi * 440 * t) * 32767) if t < 2.0 or t >= 3.0 else 0
        left = int(0.4 * math.sin(2 * math.pi * 660 * t) * 32767) if t >= 1.0 else 0
        samples.extend((left, right))
    with wave.open(str(wav), "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(samples.tobytes())
    out = tmp_path / "out.wav"
    res = subprocess.run([FFMPEG, "-y", "-v", "error", "-i", str(wav), "-af",
                          engine.mono_repair_filter([(0.0, 1.0), (2.0, 3.0)]),
                          "-c:a", "pcm_s16le", str(out)], capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    with wave.open(str(out), "rb") as handle:
        assert handle.getnchannels() == 2 and handle.getnframes() == rate * 4
        raw = handle.readframes(handle.getnframes())
    for start, end in ((0.3, 0.7), (2.3, 2.7)):           # passages sur un côté : mono centré
        left, right, diff = _channel_rms_and_diff(raw, rate, start, end)
        assert left > 6500 and right > 6500 and diff < 0.05 * left
    for start, end in ((1.3, 1.7), (3.3, 3.7)):           # vrais passages stéréo : inchangés
        left, right, diff = _channel_rms_and_diff(raw, rate, start, end)
        assert left > 3000 and right > 3000 and diff > 0.5 * left


@NEEDS_FFMPEG
def test_real_mono_filter_accepts_many_intervals(tmp_path):
    wav = tmp_path / "in.wav"
    rate = 48000
    samples = array.array("h")
    for i in range(rate):
        t = i / rate
        samples.extend((int(0.4 * math.sin(2 * math.pi * 660 * t) * 32767), 0))
    with wave.open(str(wav), "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(samples.tobytes())
    many = [(i * 1.0, i * 1.0 + 0.5) for i in range(301)]
    res = subprocess.run([FFMPEG, "-y", "-v", "error", "-i", str(wav), "-af",
                          engine.mono_repair_filter(many), "-f", "null", "-"],
                         capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr


@NEEDS_FFMPEG
def test_real_mono_filter_without_channel_layout_still_centers(tmp_path):
    wav = tmp_path / "in.wav"
    rate = 48000
    samples = array.array("h")
    for i in range(rate):
        t = i / rate
        samples.extend((0, int(0.4 * math.sin(2 * math.pi * 440 * t) * 32767)))
    with wave.open(str(wav), "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(samples.tobytes())
    out = tmp_path / "out.wav"
    res = subprocess.run([FFMPEG, "-y", "-v", "error", "-i", str(wav), "-af",
                          engine.mono_repair_filter([(0.0, 1.0)], layout=False),
                          "-c:a", "pcm_s16le", str(out)], capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    with wave.open(str(out), "rb") as handle:
        raw = handle.readframes(handle.getnframes())
    left, right, diff = _channel_rms_and_diff(raw, rate, 0.2, 0.8)
    assert left > 6500 and right > 6500 and diff < 0.05 * left


def _tagged_clip(tmp_path: Path) -> Path:
    """Clip de `_make_clip` dont la piste audio porte une langue et un titre."""
    clip = _make_clip(tmp_path)
    tagged = tmp_path / "tagged.mkv"
    res = subprocess.run([FFMPEG, "-y", "-v", "error", "-i", str(clip), "-map", "0", "-c", "copy",
                          "-metadata:s:a:0", "language=fra", "-metadata:s:a:0", "title=French track",
                          str(tagged)], capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    return tagged


def _audio_stream_tags(path: Path) -> dict:
    import json
    res = subprocess.run([FFPROBE, "-v", "error", "-select_streams", "a:0", "-show_entries",
                          "stream_tags", "-of", "json", str(path)],
                         capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    streams = json.loads(res.stdout).get("streams") or []
    return (streams[0].get("tags") or {}) if streams else {}


@NEEDS_FFMPEG
def test_real_long_mono_filter_is_read_from_a_temporary_script(qapp, tmp_path, monkeypatch):
    from azimut.modules.convert.workers import ConvertOptions, ConvertWorker

    clip = _tagged_clip(tmp_path)
    item = SourceItem(clip, None, "video", clip.stat().st_size)
    key = engine.path_key(clip)
    intervals = tuple((i * 0.06, i * 0.06 + 0.01) for i in range(76))
    assert len(engine.clean_mono_intervals(intervals)) == 76
    assert len(engine.mono_repair_filter(intervals)) > engine.MONO_FILTER_INLINE_LIMIT
    profile = profiles.get_profile("video_mp4_h264")
    encoders = engine.parse_encoders(subprocess.run(
        [FFMPEG, "-hide_banner", "-encoders"], capture_output=True, text=True).stdout)
    if engine.profile_unavailable_reason(profile, encoders):
        pytest.skip("libx264 ou aac absent")
    by_kind = {kind: profiles.default_profile(kind) for kind in profiles.KINDS}
    by_kind["video"] = profile
    out = tmp_path / "out"
    real_build = engine.build_command
    seen: dict = {}

    def recording_build(*args, **kwargs):
        seen["script"] = kwargs.get("mono_script_path")
        return real_build(*args, **kwargs)

    monkeypatch.setattr(engine, "build_command", recording_build)
    converter = ConvertWorker([item], by_kind, out, Path(FFMPEG), Path(FFPROBE), encoders,
                              options=ConvertOptions(memory_guard=False, deinterlace=False,
                                                     mono_repair={key: intervals}))
    logs: list[tuple[str, str]] = []
    converter.log.connect(lambda level, text: logs.append((level, text)))
    converter.do_work()
    produced = list(out.glob("*.mp4"))
    assert len(produced) == 1, logs
    assert seen.get("script") is not None
    assert not Path(seen["script"]).exists()          # fichier temporaire supprimé après le travail
    audio = [s for s in _streams(produced[0]) if s["codec_type"] == "audio"]
    assert [s["channels"] for s in audio] == [2]
    tags = _audio_stream_tags(produced[0])
    assert tags.get("language") == "fra"                         # balises de la piste source gardées
    assert (tags.get("title") or tags.get("name")) == "French track"

    out_strip = tmp_path / "out_strip"
    stripped = ConvertWorker([item], by_kind, out_strip, Path(FFMPEG), Path(FFPROBE), encoders,
                             options=ConvertOptions(memory_guard=False, deinterlace=False,
                                                    strip_metadata=True, mono_repair={key: intervals}))
    stripped.do_work()
    produced_strip = list(out_strip.glob("*.mp4"))
    assert len(produced_strip) == 1
    strip_tags = _audio_stream_tags(produced_strip[0])
    assert strip_tags.get("language") != "fra"
    assert (strip_tags.get("title") or strip_tags.get("name")) != "French track"


@NEEDS_FFMPEG
def test_real_worker_does_not_repair_when_intervals_are_empty(qapp, tmp_path):
    from azimut.modules.convert.workers import ConvertOptions, ConvertWorker

    clip = _make_clip(tmp_path)
    item = SourceItem(clip, None, "video", clip.stat().st_size)
    key = engine.path_key(clip)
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
                                                     mono_repair={key: ()}))
    converter.log.connect(lambda level, text: logs.append((level, text)))
    converter.do_work()
    produced = list(out.glob("*.mp4"))
    assert len(produced) == 1, logs
    assert not any("recentrés en mono" in text for _level, text in logs)
    audio = [s for s in _streams(produced[0]) if s["codec_type"] == "audio"]
    rate = int(audio[0].get("sample_rate") or 48000)
    raw = subprocess.run([FFMPEG, "-v", "error", "-i", str(produced[0]), "-vn", "-f", "s16le", "-"],
                         capture_output=True, timeout=60).stdout
    left, right, _diff = _channel_rms_and_diff(raw, rate, 0.5, 2.5)
    assert right > 6500 and left < 0.1 * right             # droite seule d'origine, non recentrée


def test_mono_script_probe_falls_back_to_old_option(qapp, tmp_path, monkeypatch):
    from azimut.core.workers import ProcessResult
    from azimut.modules.convert.workers import ConvertWorker

    worker = ConvertWorker([], {}, tmp_path, Path("ffmpeg"), Path("ffprobe"))
    calls: list[list[str]] = []
    probe_paths: set[Path] = set()

    def fake_run_process(cmd, **kwargs):
        calls.append(list(cmd))
        option = "-/filter_complex" if "-/filter_complex" in cmd else "-filter_complex_script"
        probe_paths.add(Path(cmd[cmd.index(option) + 1]))
        return ProcessResult(returncode=0 if option == "-filter_complex_script" else 1, stdout="", stderr="")

    monkeypatch.setattr(worker, "run_process", fake_run_process)
    assert worker._mono_script_option() == "-filter_complex_script"
    assert len(calls) == 2
    assert all(not path.exists() for path in probe_paths)      # sonde temporaire supprimée
    assert worker._mono_script_option() == "-filter_complex_script"
    assert len(calls) == 2                                     # résultat gardé pour ce lot


def test_channel_worker_logs_and_records_skipped_videos(qapp, monkeypatch):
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
        assert win._convert_options().mono_repair == {}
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
        reopened._on_scanned([SourceItem(Path("/tmp/a.mkv"), None, "video", 1000)])
        qapp.processEvents()
        assert not captured                           # option décochée : aucun scan lancé
        reopened.chk_mono.setChecked(True)
        assert reopened.prefs.get("mono_repair") is True
        assert isinstance(captured["worker"], convert_window.ChannelScanWorker)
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
        analysis = probing.ChannelAnalysis(intervals=((0.0, 2.5),), one_sided_seconds=2.5, duration=10.0)
        captured["on_completed"](ChannelScanResult(
            flagged={key_a: analysis}, analyzed=frozenset({key_a}), checked=1, skipped=1,
            skipped_keys=frozenset({key_b})))
        assert win._mono_repair == {key_a: ((0.0, 2.5),)}
        assert win._mono_cache[key_b][1] is None          # vidéo ignorée mémorisée, pas réanalysée

        file_a.write_bytes(b"1" * 1500)
        win._items[0] = SourceItem(file_a, None, "video", 1500)
        win._refresh_mono_repair()
        assert win._mono_repair == {}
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
        assert win._mono_repair == {}
        assert any("seront réessayées" in text for _level, text in logged)
        assert not any("Aucune vidéo avec un son uniquement" in text for _level, text in logged)
        captured.clear()
        win.chk_mono.setChecked(False)
        win.chk_mono.setChecked(True)
        assert [engine.path_key(it.path) for it in captured["worker"]._items] == [key]
    finally:
        win.close()
        win.deleteLater()
        qapp.processEvents()


def test_window_switch_marks_and_unmarks_videos(qapp, monkeypatch, tmp_path):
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
        image = SourceItem(tmp_path / "c.jpg", None, "image", 500)
        captured: dict = {}
        monkeypatch.setattr(win, "run_worker", lambda worker, **kwargs: captured.update(worker=worker, **kwargs))
        win._on_scanned([video_a, video_b, image])
        qapp.processEvents()
        assert win.chk_mono.isChecked() and win.chk_mono.isEnabled()
        assert isinstance(captured["worker"], convert_window.ChannelScanWorker)
        assert [engine.path_key(it.path) for it in captured["worker"]._items] == [
            engine.path_key(video_a.path), engine.path_key(video_b.path)]

        key_a, key_b = engine.path_key(video_a.path), engine.path_key(video_b.path)
        analysis = probing.ChannelAnalysis(intervals=((0.0, 2.5),), one_sided_seconds=2.5, duration=10.0)
        captured["on_completed"](ChannelScanResult(flagged={key_a: analysis},
                                                  analyzed=frozenset({key_a, key_b}), checked=2))
        assert win._mono_repair == {key_a: ((0.0, 2.5),)}
        rows = {row["file"]: row for row in win.table.data_model.rows()}
        assert "Mono" in rows["a.mkv"]["profile"] and "Mono" not in rows["b.mkv"]["profile"]
        assert win._convert_options().mono_repair == {key_a: ((0.0, 2.5),)}

        # Décoché, le passage en mono laisse le son d'origine.
        win.chk_mono.setChecked(False)
        assert win._mono_repair == {}
        rows = {row["file"]: row for row in win.table.data_model.rows()}
        assert "Mono" not in rows["a.mkv"]["profile"]
        assert win._convert_options().mono_repair == {}
        assert win.chk_mono.isEnabled()

        # Réactivé, il retrouve l'analyse en cache sans relancer de scan.
        captured.clear()
        win.chk_mono.setChecked(True)
        assert not captured
        assert win._mono_repair == {key_a: ((0.0, 2.5),)}
        rows = {row["file"]: row for row in win.table.data_model.rows()}
        assert "Mono" in rows["a.mkv"]["profile"]
    finally:
        win.close()
        win.deleteLater()
        qapp.processEvents()
