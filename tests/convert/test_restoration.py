"""Fonctions restaurées de Convert : sonde, HDR, audio, sous-titres, Pillow, nommage, passthrough, Takeout."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import json
import shutil
import subprocess
import sys
import time
import types
from dataclasses import replace
from pathlib import Path

import pytest

from azimut.modules.convert import advanced, engine, imaging, probe, profiles
from azimut.modules.convert.engine import SourceItem

ALL_ENC = frozenset({"libsvtav1", "libaom-av1", "libx264", "mjpeg", "libwebp",
                     "libmp3lame", "aac", "libopus", "libvorbis", "flac",
                     "h264_videotoolbox", "hevc_videotoolbox", "h264_amf", "hevc_amf"})


def val(cmd, flag):
    return cmd[cmd.index(flag) + 1]


def build(pid, info, **kw):
    p = kw.pop("profile", None) or profiles.get_profile(pid)
    return engine.build_command(p, Path("/in/a.mkv"), Path("/out/.a.part" + p.out_ext), ffmpeg="ffmpeg",
                                encoders=ALL_ENC, probe=info, **kw)


def build_without_probe(pid):
    p = profiles.get_profile(pid)
    return engine.build_command(p, Path("/in/a.webm"), Path("/out/.a.part.webm"), ffmpeg="ffmpeg",
                                encoders=ALL_ENC)


def ffprobe_json(**over):
    streams = [{"index": 0, "codec_type": "video", "codec_name": "h264", "color_transfer": "bt709"},
               {"index": 1, "codec_type": "audio", "codec_name": "aac", "channels": 2, "codec_tag_string": "mp4a"}]
    data = {"streams": over.get("streams", streams), "format": {"duration": "12.5"}}
    return json.dumps(data)


# ── Sonde ─────────────────────────────────────────────────────────────────────
def test_parse_probe_audio_subs_hdr():
    streams = [
        {"index": 0, "codec_type": "video", "codec_name": "hevc", "color_transfer": "smpte2084"},
        {"index": 1, "codec_type": "video", "codec_name": "mjpeg", "color_transfer": "bt709"},     # vignette
        {"index": 2, "codec_type": "audio", "codec_name": "aac", "channels": 1, "codec_tag_string": "mp4a"},
        {"index": 3, "codec_type": "audio", "codec_name": "", "channels": 2, "codec_tag_string": "apac"},
        {"index": 4, "codec_type": "subtitle", "codec_name": "subrip"},
        {"index": 5, "codec_type": "subtitle", "codec_name": "hdmv_pgs_subtitle"},
    ]
    info = probe.parse_media_probe(ffprobe_json(streams=streams))
    assert info.duration == 12.5 and info.hdr_trc == "smpte2084"
    assert [s["index"] for s in info.audio] == [2] and info.unusable_audio == 1 and info.max_channels == 1
    assert [s["index"] for s in info.subs] == [4]
    assert probe.parse_media_probe("nope") is None and probe.parse_media_probe("[]") is None


def test_parse_probe_keeps_first_video_dimensions():
    info = probe.parse_media_probe(ffprobe_json(streams=[
        {"index": 0, "codec_type": "video", "codec_name": "h264", "width": 48, "height": 32},
        {"index": 1, "codec_type": "video", "codec_name": "mjpeg", "width": 320, "height": 240},
    ]))
    assert (info.width, info.height) == (48, 32)
    missing = probe.parse_media_probe(ffprobe_json(streams=[
        {"index": 0, "codec_type": "video", "codec_name": "h264"}]))
    assert (missing.width, missing.height) == (0, 0)


def test_parse_probe_field_order_detects_interlacing():
    tff = probe.parse_media_probe(ffprobe_json(streams=[
        {"index": 0, "codec_type": "video", "codec_name": "mpeg2video", "field_order": "tt"}]))
    assert tff.field_order == "tt" and tff.interlaced
    bff = probe.parse_media_probe(ffprobe_json(streams=[
        {"index": 0, "codec_type": "video", "codec_name": "dvvideo", "field_order": "bb"}]))
    assert bff.interlaced
    progressive = probe.parse_media_probe(ffprobe_json())        # H.264 progressif : champ absent
    assert progressive.field_order == "" and not progressive.interlaced
    assert any("field_order" in arg for arg in probe.build_media_probe_command("ffprobe", "a.vob"))


def test_probed_interlaced_source_doubles_the_rate_unless_disabled():
    info = probe.parse_media_probe(ffprobe_json(streams=[
        {"index": 0, "codec_type": "video", "codec_name": "mpeg2video", "field_order": "tt"},
        {"index": 1, "codec_type": "audio", "codec_name": "mp2", "channels": 2}]))
    vf = val(build("video_webm_av1", info), "-vf")
    assert vf.startswith(engine.DEINTERLACE_FIELD + ",") and "send_frame" not in vf
    assert "bwdif" not in val(build("video_webm_av1", info, deinterlace=False), "-vf")


def test_probed_progressive_source_keeps_its_frame_rate():
    """Sonde muette sur l'entrelacement : filet send_frame, aucun doublement du rythme."""
    vf = val(build("video_webm_av1", probe.parse_media_probe(ffprobe_json())), "-vf")
    assert vf.startswith(engine.DEINTERLACE_FRAME + ",") and "send_field" not in vf


def test_hlg_detected_and_filters():
    info = probe.parse_media_probe(ffprobe_json(streams=[
        {"index": 0, "codec_type": "video", "codec_name": "hevc", "color_transfer": "arib-std-b67"}]))
    assert info.hdr_trc == "arib-std-b67"
    text = " T.. = Timeline support\n ---\n .S. tonemap           V->V       Conversion\n .SC zscale            V->V       Apply\n"
    names = probe.parse_filters(text)
    assert {"tonemap", "zscale"} <= names
    assert "zscale=tin=arib-std-b67" in probe.hdr_to_sdr_filter("arib-std-b67", names)
    assert probe.hdr_to_sdr_filter("smpte2084", frozenset()).startswith("colorspace=")


def test_parse_filters_accepts_two_letter_flags():
    """FFmpeg 7/8 écrit «  TS bwdif » : deux caractères de drapeaux, pas trois."""
    text = "  T.. = Timeline support\n  TS. bwdif            V->V       Deinterlace\n   T. colorspace       V->V       Convert\n"
    names = probe.parse_filters(text)
    assert {"bwdif", "colorspace"} <= names
    assert "TS." not in names and "T.." not in names


def test_real_ffmpeg_filter_list_is_parsed():
    """Garde-fou : la vraie sortie de `ffmpeg -filters` doit donner une liste non vide."""
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg requis")
    out = subprocess.run(["ffmpeg", "-hide_banner", "-filters"], check=False,
                         capture_output=True, text=True).stdout
    assert len(probe.parse_filters(out)) > 50


def test_input_flags_strategies_and_avchd():
    assert probe.input_flags(0, "a.mp4") == ["-protocol_whitelist", "file"]   # liste blanche toujours là
    assert "+genpts+igndts" in probe.input_flags(1, "a.mp4")
    assert probe.input_flags(2, "a.mp4")[-2:] == ["-err_detect", "ignore_err"]
    assert "-analyzeduration" in probe.input_flags(0, "a.MTS") and "100M" in probe.input_flags(0, "a.MTS")


# ── Commandes ─────────────────────────────────────────────────────────────────
def test_mono_opus_becomes_stereo_and_explicit_maps():
    info = probe.parse_media_probe(ffprobe_json(streams=[
        {"index": 0, "codec_type": "video", "codec_name": "h264"},
        {"index": 3, "codec_type": "audio", "codec_name": "aac", "channels": 1, "codec_tag_string": "mp4a"}]))
    cmd = build("video_webm_av1", info)
    assert "0:a?" not in cmd and cmd.count("-map") == 2 and "0:3" in cmd
    assert val(cmd, "-af") == "pan=stereo|c0=c0|c1=c0" and val(cmd, "-c:a") == "libopus"


def test_multichannel_filter_and_opus_copy():
    info = probe.parse_media_probe(ffprobe_json())
    assert val(build("video_webm_av1", info), "-af").startswith("aformat=channel_layouts=7.1|5.1|quad|stereo")
    opus = probe.parse_media_probe(ffprobe_json(streams=[
        {"index": 0, "codec_type": "video", "codec_name": "vp9"},
        {"index": 1, "codec_type": "audio", "codec_name": "opus", "channels": 2}]))
    cmd = build("video_webm_av1", opus)
    assert val(cmd, "-c:a") == "copy" and "-af" not in cmd


def test_no_decodable_audio_means_no_audio_map():
    info = probe.parse_media_probe(ffprobe_json(streams=[
        {"index": 0, "codec_type": "video", "codec_name": "h264"},
        {"index": 1, "codec_type": "audio", "codec_name": "", "channels": 2, "codec_tag_string": "apac"}]))
    cmd = build("video_webm_av1", info)
    assert "-c:a" not in cmd and cmd.count("-map") == 1


def test_first_audio_only_fallback():
    info = probe.parse_media_probe(ffprobe_json(streams=[
        {"index": 0, "codec_type": "video", "codec_name": "h264"},
        {"index": 1, "codec_type": "audio", "codec_name": "aac", "channels": 2},
        {"index": 2, "codec_type": "audio", "codec_name": "aac", "channels": 2}]))
    assert "0:2" in build("video_webm_av1", info) and "0:2" not in build("video_webm_av1", info, first_audio_only=True)


def test_text_subtitles_kept_per_container_bitmap_dropped():
    info = probe.parse_media_probe(ffprobe_json(streams=[
        {"index": 0, "codec_type": "video", "codec_name": "h264"},
        {"index": 4, "codec_type": "subtitle", "codec_name": "subrip"},
        {"index": 5, "codec_type": "subtitle", "codec_name": "dvd_subtitle"}]))
    webm, mp4 = build("video_webm_av1", info), build("video_mp4_h264", info)
    assert val(webm, "-c:s") == "webvtt" and "0:4" in webm and "0:5" not in webm and "-sn" not in webm
    assert val(mp4, "-c:s") == "mov_text"
    assert "-sn" in build("video_webm_av1", probe.parse_media_probe(ffprobe_json()))


def test_strip_metadata_drops_text_subtitles():
    """« Retirer les métadonnées » doit aussi retirer les sous-titres, qui peuvent porter une position."""
    info = probe.parse_media_probe(ffprobe_json(streams=[
        {"index": 0, "codec_type": "video", "codec_name": "h264"},
        {"index": 4, "codec_type": "subtitle", "codec_name": "subrip"}]))
    cmd = build("video_mp4_h264", info, strip_metadata=True)
    assert "-sn" in cmd and "0:4" not in cmd and "-c:s" not in cmd
    assert "0:4" in build("video_mp4_h264", info)               # sans l'option, les sous-titres restent


def test_mkv_transcodes_mov_text_subtitles():
    """Matroska refuse mov_text : le convertir en SRT, garder les autres en copie."""
    info = probe.parse_media_probe(ffprobe_json(streams=[
        {"index": 0, "codec_type": "video", "codec_name": "h264"},
        {"index": 4, "codec_type": "subtitle", "codec_name": "mov_text"},
        {"index": 5, "codec_type": "subtitle", "codec_name": "subrip"}]))
    mkv = build("video_mkv_h264", info)
    assert val(mkv, "-c:s:0") == "srt" and val(mkv, "-c:s:1") == "copy"
    assert val(build("video_mp4_h264", info), "-c:s") == "mov_text"


def test_hdr_tonemap_and_native():
    info = probe.parse_media_probe(ffprobe_json(streams=[
        {"index": 0, "codec_type": "video", "codec_name": "hevc", "color_transfer": "smpte2084"}]))
    tm = build("video_webm_av1", info, hdr_filter="zscale=X,format=yuv420p")
    vf = val(tm, "-vf")
    assert "scale=trunc(iw/2)*2" in vf and vf.index("scale=trunc") < vf.index("zscale=X")
    assert val(tm, "-color_trc") == "bt709" and "-pix_fmt" not in tm
    native = build("video_webm_av1", info, profile=__import__("dataclasses").replace(
        profiles.get_profile("video_webm_av1"), hdr_mode="H"))
    assert val(native, "-pix_fmt") == "yuv420p10le" and val(native, "-color_trc") == "smpte2084"
    h264 = build("video_mp4_h264", info, profile=__import__("dataclasses").replace(
        profiles.get_profile("video_mp4_h264"), hdr_mode="H"), hdr_filter="zscale=X,format=yuv420p")
    assert val(h264, "-color_trc") == "bt709"          # H.264 : toujours SDR


def test_hdr_native_stays_software_av1_only(monkeypatch):
    """hdr_mode « H » : AV1 logiciel = 10 bits natif ; AV1 matériel = tone-mapping SDR (aucun GPU requis)."""
    monkeypatch.setattr(engine, "find_vaapi_device", lambda: "/dev/dri/renderD128")
    info = probe.parse_media_probe(ffprobe_json(streams=[
        {"index": 0, "codec_type": "video", "codec_name": "hevc", "color_transfer": "smpte2084"}]))
    encoders = ALL_ENC | {"av1_nvenc", "av1_qsv", "av1_vaapi"}

    def command(pid: str) -> list[str]:
        profile = replace(profiles.get_profile(pid), hdr_mode="H")
        return engine.build_command(profile, Path("/in/a.mkv"), Path("/out/a.mp4"), ffmpeg="ffmpeg",
                                    encoders=encoders, probe=info, hdr_filter="zscale=X,format=yuv420p")

    native = command("video_mp4_av1")
    assert val(native, "-pix_fmt") == "yuv420p10le" and val(native, "-color_trc") == "smpte2084"
    for pid in ("video_mp4_av1_nvenc", "video_mp4_av1_qsv", "video_mp4_av1_vaapi"):
        tone_mapped = command(pid)
        assert "-pix_fmt" not in tone_mapped
        assert val(tone_mapped, "-color_trc") == "bt709" and val(tone_mapped, "-color_primaries") == "bt709"
        assert "zscale=X" in val(tone_mapped, "-vf")


def test_creation_time_attempts_and_lp_fallback():
    info = probe.parse_media_probe(ffprobe_json())
    p = advanced.apply_overrides(profiles.get_profile("video_webm_av1"), None, threads=3)
    cmd = build("", info, profile=p, creation_time="2020-09-13T12:26:40Z", attempt=2)
    assert val(cmd, "-metadata") == "creation_time=2020-09-13T12:26:40Z" and "-err_detect" in cmd
    assert val(cmd, "-svtav1-params") == "lp=3"
    assert "-svtav1-params" not in build("", info, profile=p, lp_ok=False)


def test_webm_mono_opus_is_reencoded_to_stereo():
    info = probe.parse_media_probe(ffprobe_json(streams=[
        {"index": 0, "codec_type": "video", "codec_name": "av1"},
        {"index": 1, "codec_type": "audio", "codec_name": "opus", "channels": 1}]))
    cmd = build("video_webm_av1", info)
    assert val(cmd, "-c:a") == "libopus" and "copy" not in cmd
    assert val(cmd, "-af") == "pan=stereo|c0=c0|c1=c0"


def test_webm_mixed_audio_only_duplicates_mono_tracks():
    info = probe.parse_media_probe(ffprobe_json(streams=[
        {"index": 0, "codec_type": "video", "codec_name": "av1"},
        {"index": 1, "codec_type": "audio", "codec_name": "opus", "channels": 1},
        {"index": 2, "codec_type": "audio", "codec_name": "opus", "channels": 2}]))
    cmd = build("video_webm_av1", info)
    assert val(cmd, "-c:a:0") == "libopus"
    assert val(cmd, "-filter:a:0") == "pan=stereo|c0=c0|c1=c0"
    assert val(cmd, "-c:a:1") == "copy"


def test_webm_mono_vorbis_is_also_made_stereo():
    info = probe.parse_media_probe(ffprobe_json(streams=[
        {"index": 0, "codec_type": "video", "codec_name": "av1"},
        {"index": 1, "codec_type": "audio", "codec_name": "aac", "channels": 1}]))
    profile = profiles.compose_video(profiles.get_profile("video_webm_av1"),
                                     profiles.get_profile("audio_vorbis"))
    cmd = build("", info, profile=profile)
    assert val(cmd, "-c:a") == "libvorbis"
    assert val(cmd, "-af") == "pan=stereo|c0=c0|c1=c0"


def test_webm_without_probe_encodes_the_video():
    """Sans sonde exploitable, le WebM reste un encodage normal (pas de copie de vidéo)."""
    cmd = build_without_probe("video_webm_av1")
    assert val(cmd, "-c:v") == "libsvtav1"
    assert "-vf" in cmd


# ── Noms et plan ──────────────────────────────────────────────────────────────
def item(name, size=10):
    return SourceItem(Path("/src/Album") / name, Path("/src"), "image" if name.endswith(
        (".jpg", ".png", ".avif", ".heic")) else "video", size)


def test_name_ext_avoids_collisions_and_keeps_extension():
    by_kind = {k: profiles.default_profile(k) for k in profiles.KINDS}
    jobs = engine.plan_jobs([item("a.jpg"), item("a.png")], by_kind, Path("/o"), ALL_ENC, check_disk=False,
                            name_ext=True)
    assert [j.dest.name for j in jobs] == ["a_jpg.avif", "a_png.avif"]
    plain = engine.plan_jobs([item("a.jpg"), item("a.png")], by_kind, Path("/o"), ALL_ENC, check_disk=False)
    assert sorted(j.dest.name for j in plain) == ["a.avif", "a__1.avif"]


def test_passthrough_for_already_final_format():
    by_kind = {k: profiles.default_profile(k) for k in profiles.KINDS}
    jobs = engine.plan_jobs([item("x.avif"), item("y.webm"), item("z.jpg")], by_kind, Path("/o"), ALL_ENC,
                            check_disk=False, name_ext=True)
    assert [(j.passthrough, j.dest.name) for j in jobs] == [(True, "x.avif"), (True, "y.webm"), (False, "z_jpg.avif")]
    jpeg = {**by_kind, "image": profiles.get_profile("image_jpeg")}
    assert not engine.plan_jobs([item("q.jpg")], jpeg, Path("/o"), ALL_ENC, check_disk=False)[0].passthrough


def test_raw_supported_only_with_rawpy(monkeypatch):
    raw = SourceItem(Path("/x/a.NEF"), None, "image", 1)
    monkeypatch.setattr(imaging, "raw_available", lambda: True)
    assert engine.initial_state(raw, profiles.default_profile("image"), ALL_ENC) == engine.STATE_PENDING
    monkeypatch.setattr(imaging, "raw_available", lambda: False)
    assert engine.initial_state(raw, profiles.default_profile("image"), ALL_ENC) == engine.STATE_UNSUPPORTED


# ── Pillow ────────────────────────────────────────────────────────────────────
PIL = pytest.importorskip("PIL")


def make_jpeg(path: Path, orientation: int, size=(64, 32)):
    from PIL import Image
    im = Image.new("RGB", size, (200, 30, 30))
    exif = Image.Exif()
    exif[0x0112] = orientation
    im.save(path, exif=exif)


def test_orientation_detected_and_png_is_rotated(tmp_path):
    from PIL import Image
    plain, rotated = tmp_path / "p.jpg", tmp_path / "r.jpg"
    make_jpeg(plain, 1)
    make_jpeg(rotated, 6)
    assert not imaging.needs_pillow(plain) and imaging.needs_pillow(rotated)
    assert imaging.image_info(plain) == ((64, 32), False)
    assert imaging.image_info(rotated) == ((64, 32), True)
    png = imaging.prepare_png(rotated, tmp_path)
    try:
        with Image.open(png) as im:
            assert im.size == (32, 64)                  # tournée de 90° : la largeur devient la hauteur
    finally:
        png.unlink()


def test_multiframe_gif_detected(tmp_path):
    from PIL import Image
    gif = tmp_path / "a.gif"
    frames = [Image.new("RGB", (8, 8), c) for c in ((255, 0, 0), (0, 0, 255))]
    frames[0].save(gif, save_all=True, append_images=frames[1:], duration=50)
    single = tmp_path / "b.gif"
    frames[0].save(single)
    assert imaging.is_multiframe(gif) and not imaging.is_multiframe(single)


def test_multiframe_apng_and_animated_webp_detected(tmp_path):
    from PIL import Image
    frames = [Image.new("RGB", (8, 8), c) for c in ((255, 0, 0), (0, 0, 255))]
    still = tmp_path / "still.png"
    frames[0].save(still, format="PNG")
    apng = tmp_path / "anim.png"
    frames[0].save(apng, save_all=True, append_images=frames[1:], format="PNG")
    webp = tmp_path / "anim.webp"
    try:
        frames[0].save(webp, save_all=True, append_images=frames[1:], format="WEBP")
    except OSError as exc:                                  # Pillow sans WebP
        pytest.skip(f"Pillow ne sait pas écrire le WebP : {exc}")
    assert imaging.is_multiframe(apng) and imaging.is_multiframe(webp)
    assert not imaging.is_multiframe(still)


def test_verify_image_rejects_truncated_file(tmp_path):
    from PIL import Image
    good = tmp_path / "a.png"
    Image.new("RGB", (8, 8)).save(good)
    assert imaging.verify_image(good) is None
    bad = tmp_path / "b.png"
    bad.write_bytes(good.read_bytes()[:20])
    assert imaging.verify_image(bad) is not None


def test_heic_through_pillow_heif(tmp_path):
    pytest.importorskip("pillow_heif")
    from PIL import Image
    import pillow_heif
    pillow_heif.register_heif_opener()
    src = tmp_path / "a.heic"
    Image.new("RGB", (16, 16), (10, 200, 10)).save(src, format="HEIF")
    assert imaging.needs_pillow(src)
    png = imaging.prepare_png(src, tmp_path)
    assert png.stat().st_size > 0
    png.unlink()


def test_prepare_png_reports_missing_support(tmp_path, monkeypatch):
    monkeypatch.setattr(imaging, "raw_available", lambda: False)
    f = tmp_path / "a.nef"
    f.write_bytes(b"x")
    with pytest.raises(RuntimeError, match="rawpy"):
        imaging.prepare_png(f)


# ── Conversion réelle (ffmpeg, ffprobe, ExifTool) ────────────────────────────
needs_ffmpeg = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
                                  reason="ffmpeg et ffprobe requis")


def ffmpeg_encoders() -> frozenset[str]:
    if not shutil.which("ffmpeg"):
        return frozenset()
    out = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    return frozenset(engine.parse_encoders(out))


def has_av1_encoder() -> bool:
    return bool(ffmpeg_encoders() & {"libsvtav1", "libaom-av1"})


def has_avif_muxer() -> bool:
    if not shutil.which("ffmpeg"):
        return False
    out = subprocess.run(["ffmpeg", "-hide_banner", "-muxers"], capture_output=True, text=True).stdout
    return " avif" in out


needs_av1 = pytest.mark.skipif(not has_av1_encoder(), reason="aucun encodeur AV1 dans ce FFmpeg")
needs_libaom = pytest.mark.skipif("libaom-av1" not in ffmpeg_encoders(), reason="libaom-av1 requis")
needs_svtav1 = pytest.mark.skipif("libsvtav1" not in ffmpeg_encoders(), reason="libsvtav1 requis")
needs_avif = pytest.mark.skipif(not has_avif_muxer(), reason="ce FFmpeg ne sait pas écrire l'AVIF")


def run_worker(worker):
    from PySide6.QtCore import QCoreApplication
    app = QCoreApplication.instance() or QCoreApplication([])
    out = {}
    worker.completed.connect(lambda r: (out.setdefault("r", r), app.quit()))
    worker.failed.connect(lambda m: (out.setdefault("err", m), app.quit()))
    worker.start()
    app.exec()
    worker.wait()
    assert "err" not in out, out.get("err")
    return out["r"]


def ff(*args):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)


def stream_info(path: Path, entries="stream=codec_type,codec_name,channels,color_transfer,width,height") -> list[dict]:
    res = subprocess.run(["ffprobe", "-v", "error", "-show_entries", entries, "-of", "json", str(path)],
                         capture_output=True, text=True)
    return json.loads(res.stdout)["streams"]


def convert(tmp_path, files, profile_ids, qapp, profile_map=None, **opts):
    from azimut.modules.convert.workers import ConvertOptions, ConvertWorker
    src = tmp_path / "in"
    out = tmp_path / "out"
    include_others = bool(opts.pop("include_others", False))
    items = engine.scan_inputs([src], include_others=include_others).items
    by_kind = {k: profiles.default_profile(k) for k in profiles.KINDS}
    for pid in profile_ids:
        p = profiles.get_profile(pid)
        by_kind[p.kind] = p
    if profile_map:
        by_kind.update(profile_map)
    worker = ConvertWorker(items, by_kind, out, Path(shutil.which("ffmpeg")), Path(shutil.which("ffprobe")),
                           None, options=ConvertOptions(**opts), exiftool=(
                               Path(shutil.which("exiftool")) if shutil.which("exiftool") else None))
    run_worker(worker)
    return out, worker


def stream_hash(path: Path, selector: str) -> str:
    """Empreinte des paquets d'un flux, sans réencodage : identique si le flux est copié tel quel."""
    res = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", selector, "-c", "copy",
                          "-f", "streamhash", "-hash", "sha256", "-"], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    return res.stdout.strip().rsplit("=", 1)[-1].strip()


@needs_ffmpeg
@pytest.mark.parametrize("video_id,audio_id,out_name,video_codec,audio_codec,same_video,same_audio", [
    ("video_mkv_original", "audio_mp3", "clip.mkv", "h264", "mp3", True, False),
    ("video_mp4_h264", "audio_copy", "clip.mp4", "h264", "aac", False, True),
    ("video_mkv_original", "audio_copy", "clip.mkv", "h264", "aac", True, True),
    ("video_mp4_original", "audio_mp3", "clip.mp4", "h264", "mp3", True, False),
    ("video_mp4_original", "audio_copy", "clip.mp4", "h264", "aac", True, True),
    ("video_mov_original", "audio_copy", "clip.mov", "h264", "aac", True, True),
    ("video_webm_vp9", "audio_copy", "clip.mkv", "vp9", "aac", False, True),
    ("video_ogv_theora", "audio_copy", "clip.mkv", "theora", "aac", False, True),
    ("video_mpg_mpeg2", "audio_copy", "clip.mkv", "mpeg2video", "aac", False, True),
])
def test_e2e_keep_original_video_or_audio(tmp_path, qapp, video_id, audio_id, out_name,
                                          video_codec, audio_codec, same_video, same_audio):
    """Sans réencodage, le flux garde exactement ses paquets ; l'autre flux est bien traité."""
    needed = {"video_webm_vp9": "libvpx-vp9", "video_ogv_theora": "libtheora"}.get(video_id)
    if needed and needed not in ffmpeg_encoders():
        pytest.skip(f"{needed} requis")
    src = tmp_path / "in"
    src.mkdir()
    source = src / "clip.mkv"
    ff("-f", "lavfi", "-i", "testsrc=size=160x96:rate=10:duration=1", "-f", "lavfi",
       "-i", "sine=frequency=440:duration=1", "-c:v", "libx264", "-c:a", "aac", "-shortest", str(source))
    original_video, original_audio = stream_hash(source, "0:v:0"), stream_hash(source, "0:a:0")
    eff = replace(profiles.compose_video(profiles.get_profile(video_id), profiles.get_profile(audio_id)),
                  guard_growth=False)                    # échantillon minuscule : l'anti-grossissement garderait la source
    out, worker = convert(tmp_path, ["clip.mkv"], [], qapp, profile_map={"video": eff}, memory_guard=False)
    dest = out / out_name
    assert dest.exists(), worker.summary
    kinds = {s["codec_type"]: s for s in stream_info(dest)}
    assert kinds["video"]["codec_name"] == video_codec and kinds["audio"]["codec_name"] == audio_codec
    assert (stream_hash(dest, "0:v:0") == original_video) is same_video
    assert (stream_hash(dest, "0:a:0") == original_audio) is same_audio


@needs_ffmpeg
def test_e2e_original_mp4_refuses_mpeg2_video(tmp_path, qapp):
    """MPEG-2 copié dans MP4 recevrait l'étiquette mp4v : refusé avant FFmpeg, aucun fichier publié."""
    src = tmp_path / "in"
    src.mkdir()
    ff("-f", "lavfi", "-i", "testsrc=size=160x96:rate=10:duration=1", "-f", "lavfi",
       "-i", "sine=frequency=440:duration=1", "-c:v", "mpeg2video", "-q:v", "5", "-c:a", "aac",
       "-shortest", str(src / "clip.mkv"))
    eff = profiles.compose_video(profiles.get_profile("video_mp4_original"),
                                 profiles.get_profile("audio_aac"))
    out, worker = convert(tmp_path, ["clip.mkv"], [], qapp, profile_map={"video": eff},
                          memory_guard=False)
    assert not (out / "clip.mp4").exists() and not list(out.glob("*.part*"))
    assert worker.error_count == 1


@needs_ffmpeg
def test_e2e_mixed_folder_copies_images_and_audio_while_converting_videos(tmp_path, qapp):
    """Dossier mixte : Image et Audio en « Copie telle quelle », seules les vidéos sont converties."""
    if not {"libx264", "aac"} <= ffmpeg_encoders():
        pytest.skip("libx264 et aac requis")
    src = tmp_path / "in"
    src.mkdir()
    ff("-f", "lavfi", "-i", "testsrc=size=32x24", "-frames:v", "1", str(src / "photo.jpg"))
    ff("-f", "lavfi", "-i", "sine=frequency=440:duration=0.5", str(src / "son.wav"))
    ff("-f", "lavfi", "-i", "testsrc=size=160x96:rate=10:duration=1", "-f", "lavfi",
       "-i", "sine=frequency=440:duration=1", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
       "-shortest", str(src / "clip.mkv"))
    originals = {name: (src / name).read_bytes() for name in ("photo.jpg", "son.wav", "clip.mkv")}
    prof = {"image": profiles.get_profile("image_copy"),
            "audio": profiles.get_profile("audio_file_copy"),
            "video": replace(profiles.compose_video(profiles.get_profile("video_mp4_h264"),
                                                   profiles.get_profile("audio_aac")),
                             guard_growth=False)}       # échantillon minuscule : pas d'anti-grossissement
    out, worker = convert(tmp_path, [], [], qapp, profile_map=prof, name_ext=True, memory_guard=False)
    def outputs() -> list[str]:
        return sorted(p.name for p in out.iterdir() if not p.name.startswith("."))   # hors manifeste

    # Les copies gardent leur nom d'origine (même avec « extension d'origine »), seule la vidéo est nommée.
    assert outputs() == ["clip_mkv.mp4", "photo.jpg", "son.wav"], worker.summary
    assert (out / "photo.jpg").read_bytes() == originals["photo.jpg"]      # octet pour octet
    assert (out / "son.wav").read_bytes() == originals["son.wav"]
    kinds = {s["codec_type"]: s for s in stream_info(out / "clip_mkv.mp4")}
    assert kinds["video"]["codec_name"] == "h264" and kinds["audio"]["codec_name"] == "aac"
    assert "3 converti(s)" in worker.summary and "2 copié(s)" in worker.summary, worker.summary
    assert "0 source(s) conservée(s)" in worker.summary, worker.summary
    assert not list(out.glob(".*.part*"))
    # Deuxième passage : tout est reconnu, rien n'est recopié ni reconverti en double.
    out2, worker2 = convert(tmp_path, [], [], qapp, profile_map=prof, name_ext=True, memory_guard=False)
    assert out2 == out and outputs() == ["clip_mkv.mp4", "photo.jpg", "son.wav"]
    assert "0 converti(s)" in worker2.summary and "3 déjà converti(s)" in worker2.summary, worker2.summary
    assert (out / "photo.jpg").read_bytes() == originals["photo.jpg"]


@needs_ffmpeg
@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("exiftool")), reason="ffmpeg et ExifTool requis")
def test_e2e_copy_profiles_stay_intact_with_takeout(tmp_path, qapp):
    """« Copie telle quelle » avec Takeout : aucun octet ne change, date, GPS et JSON compris."""
    src = tmp_path / "in"
    src.mkdir()
    photo = src / "photo.jpg"
    make_jpeg(photo, 1, (64, 48))
    exiftool = shutil.which("exiftool")
    subprocess.run([exiftool, "-overwrite_original",
                    "-XMP-exif:GPSLatitude=1.0", "-XMP-exif:GPSLongitude=2.0",
                    "-XMP-exif:GPSLatitudeRef=N", "-XMP-exif:GPSLongitudeRef=E", str(photo)],
                   check=True, capture_output=True)
    sidecar = src / "photo.jpg.supplemental-metadata.json"
    sidecar.write_text(json.dumps({
        "title": "photo.jpg", "photoTakenTime": {"timestamp": "1600000000"},
        "geoData": {"latitude": 48.8584, "longitude": 2.2945, "altitude": 35.0}}), encoding="utf-8")
    before = photo.read_bytes()
    out, worker = convert(tmp_path, [], ["image_copy"], qapp, takeout=True, skip_takeout_json=True,
                          include_others=True, name_ext=True, memory_guard=False)
    dest = out / "photo.jpg"
    assert dest.read_bytes() == before                               # ni réinjecté, ni réécrit
    assert dest.stat().st_mtime == pytest.approx(photo.stat().st_mtime)
    assert (out / sidecar.name).read_bytes() == sidecar.read_bytes()  # JSON recopié, pas consommé
    assert worker.error_count == 0 and "JSON Takeout non recopiés" not in worker.summary, worker.summary
    res = subprocess.run([exiftool, "-json", "-n", "-G1", str(dest)], capture_output=True, text=True)
    tags = json.loads(res.stdout)[0]
    assert round(float(tags["XMP-exif:GPSLatitude"]), 4) == 1.0     # position d'origine, pas celle du JSON
    assert round(float(tags["XMP-exif:GPSLongitude"]), 4) == 2.0
    assert "ExifIFD:DateTimeOriginal" not in tags                   # ni date ni position du JSON injectées


@needs_ffmpeg
def test_e2e_copy_profiles_copy_raw_without_rawpy(tmp_path, qapp, monkeypatch):
    """« Copie telle quelle » ne dépend ni de rawpy ni d'un encodeur : un RAW est recopié tel quel."""
    src = tmp_path / "in"
    src.mkdir()
    raw = src / "photo.cr2"
    raw.write_bytes(b"RAW-DATA" * 16)
    song = src / "son.ogg"
    song.write_bytes(b"OggS-DATA" * 16)
    monkeypatch.setattr(imaging, "raw_available", lambda: False)
    out, worker = convert(tmp_path, [], ["image_copy", "audio_file_copy"], qapp,
                          name_ext=True, memory_guard=False)
    assert (out / "photo.cr2").read_bytes() == raw.read_bytes()
    assert (out / "son.ogg").read_bytes() == song.read_bytes()
    assert worker.error_count == 0 and "2 copié(s)" in worker.summary, worker.summary
    assert "0 source(s) conservée(s)" in worker.summary, worker.summary


@needs_ffmpeg
@needs_av1
def test_e2e_video_mono_audio_and_subtitles(tmp_path, qapp):
    src = tmp_path / "in"
    src.mkdir()
    (src / "s.srt").write_text("1\n00:00:00,000 --> 00:00:00,800\nBonjour\n", encoding="utf-8")
    ff("-f", "lavfi", "-i", "testsrc=size=320x240:rate=10:duration=3", "-f", "lavfi",
       "-i", "sine=frequency=440:duration=3", "-ac", "1", "-i", str(src / "s.srt"),
       "-c:v", "libx264", "-crf", "0", "-c:a", "aac", "-c:s", "srt", str(src / "clip.mkv"))
    (src / "s.srt").unlink()
    out, worker = convert(tmp_path, ["clip.mkv"], ["video_webm_av1"], qapp, name_ext=True, memory_guard=False)
    dest = out / "clip_mkv.webm"
    assert dest.exists(), worker.summary
    kinds = {s["codec_type"]: s for s in stream_info(dest)}
    assert kinds["audio"]["channels"] == 2 and kinds["audio"]["codec_name"] == "opus"
    assert "subtitle" in kinds                                   # sous-titres texte conservés (WebVTT)
    assert not list(out.glob("*problemes.txt"))


@needs_ffmpeg
def test_e2e_hdr_tonemapped_to_sdr(tmp_path, qapp):
    src = tmp_path / "in"
    src.mkdir()
    ff("-f", "lavfi", "-i", "testsrc=size=320x240:rate=10:duration=2", "-pix_fmt", "yuv420p10le", "-c:v", "libx265",
       "-x265-params", "crf=8:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc:log-level=error",
       str(src / "hdr.mp4"))
    assert stream_info(src / "hdr.mp4")[0]["color_transfer"] == "smpte2084"
    out, worker = convert(tmp_path, [], ["video_mp4_h264"], qapp, memory_guard=False)
    dest = out / "hdr.mp4"
    assert dest.exists(), worker.summary
    assert stream_info(dest)[0]["color_transfer"] == "bt709"


@needs_ffmpeg
@needs_av1
@needs_avif
def test_e2e_orientation_gif_and_passthrough(tmp_path, qapp):
    from PIL import Image
    src = tmp_path / "in"
    src.mkdir()
    make_jpeg(src / "rot.jpg", 6, (160, 80))
    frames = [Image.new("RGB", (8, 8), c) for c in ((255, 0, 0), (0, 0, 255))]
    frames[0].save(src / "anim.gif", save_all=True, append_images=frames[1:], duration=50)
    try:                                              # AVIF « déjà final » : Pillow (ffmpeg n'écrit pas toujours l'AVIF)
        Image.new("RGB", (160, 96), (30, 90, 160)).save(src / "done.avif", format="AVIF")
    except Exception as exc:                          # noqa: BLE001 - Pillow sans AVIF
        pytest.skip(f"Pillow ne sait pas écrire l'AVIF : {exc}")
    out, worker = convert(tmp_path, [], ["image_avif"], qapp, name_ext=True, memory_guard=False)
    rot = out / "rot_jpg.avif"
    assert rot.exists(), worker.summary
    info = stream_info(rot)[0]
    assert (info["width"], info["height"]) == (80, 160)           # orientation EXIF appliquée
    assert (out / "anim.gif").read_bytes() == (src / "anim.gif").read_bytes()      # GIF animé copié tel quel
    assert (out / "done.avif").read_bytes() == (src / "done.avif").read_bytes()    # AVIF déjà au bon format
    assert not list(out.glob("*problemes.txt"))


@needs_ffmpeg
@needs_avif
def test_e2e_jpeg_metadata_survives_avif(tmp_path, qapp):
    """FFmpeg ne recopie pas l'EXIF dans AVIF : ExifTool doit le faire (CVT-01)."""
    exiftool = shutil.which("exiftool")
    if not exiftool:
        pytest.skip("ExifTool requis")
    from PIL import Image
    src = tmp_path / "in"
    src.mkdir()
    photo = src / "geo.jpg"
    Image.new("RGB", (64, 48), (120, 80, 40)).save(photo, quality=90)
    subprocess.run([exiftool, "-overwrite_original", "-Model=Pixel Test",
                    "-DateTimeOriginal=2024:05:06 07:08:09", "-GPSLatitude=48.8566",
                    "-GPSLongitude=2.3522", "-GPSLatitudeRef=N", "-GPSLongitudeRef=E", str(photo)],
                   check=True, capture_output=True)
    out, worker = convert(tmp_path, [], ["image_avif"], qapp, name_ext=True, memory_guard=False)
    dest = out / "geo_jpg.avif"
    assert dest.exists(), worker.summary
    res = subprocess.run([exiftool, "-n", "-s", "-s", "-s", "-GPSLatitude", "-GPSLongitude",
                          "-DateTimeOriginal", "-Model", str(dest)], capture_output=True, text=True)
    assert "48.8566" in res.stdout and "2024:05:06" in res.stdout and "Pixel Test" in res.stdout, res.stdout


@needs_ffmpeg
def test_e2e_jpeg_metadata_survives_tiff(tmp_path, qapp):
    """Le TIFF est une sortie d'archive : l'EXIF doit y être recopié lui aussi (CVT-01)."""
    exiftool = shutil.which("exiftool")
    if not exiftool:
        pytest.skip("ExifTool requis")
    from PIL import Image
    src = tmp_path / "in"
    src.mkdir()
    photo = src / "geo.jpg"
    Image.new("RGB", (64, 48), (120, 80, 40)).save(photo, quality=90)
    subprocess.run([exiftool, "-overwrite_original", "-Model=Pixel Test",
                    "-DateTimeOriginal=2024:05:06 07:08:09", "-GPSLatitude=48.8566",
                    "-GPSLongitude=2.3522", "-GPSLatitudeRef=N", "-GPSLongitudeRef=E", str(photo)],
                   check=True, capture_output=True)
    out, worker = convert(tmp_path, [], ["image_tiff"], qapp, name_ext=True, memory_guard=False)
    dest = out / "geo_jpg.tiff"
    assert dest.exists(), worker.summary
    res = subprocess.run([exiftool, "-n", "-s", "-s", "-s", "-GPSLatitude", "-GPSLongitude",
                          "-DateTimeOriginal", "-Model", str(dest)], capture_output=True, text=True)
    assert "48.8566" in res.stdout and "2024:05:06" in res.stdout and "Pixel Test" in res.stdout, res.stdout


@needs_ffmpeg
def test_e2e_mov_text_subtitles_become_mkv_srt(tmp_path, qapp):
    """Un MP4 à sous-titres mov_text doit sortir en MKV, pas échouer (CVT-02)."""
    src = tmp_path / "in"
    src.mkdir()
    srt = src / "s.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:00,500\nBonjour\n", encoding="utf-8")
    ff("-f", "lavfi", "-i", "testsrc=size=160x96:rate=10:duration=1", "-f", "lavfi",
       "-i", "sine=frequency=440:duration=1", "-i", str(srt), "-map", "0:v", "-map", "1:a",
       "-map", "2:s", "-c:v", "libx264", "-crf", "0", "-c:a", "aac", "-c:s", "mov_text",
       str(src / "clip.mp4"))
    srt.unlink()
    out, worker = convert(tmp_path, [], ["video_mkv_h264"], qapp, memory_guard=False)
    dest = out / "clip.mkv"
    assert dest.exists(), worker.summary
    subs = [s for s in stream_info(dest) if s["codec_type"] == "subtitle"]
    assert subs and subs[0]["codec_name"] == "subrip"


@needs_ffmpeg
def test_e2e_audio_keeps_first_track_and_reports_the_rest(tmp_path, qapp):
    """Deux pistes audio : la seconde est perdue, mais le résumé doit le dire (CVT-16)."""
    src = tmp_path / "in"
    src.mkdir()
    ff("-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-f", "lavfi",
       "-i", "sine=frequency=880:duration=1", "-map", "0:a", "-map", "1:a", "-c:a", "aac",
       str(src / "two.mka"))
    out, worker = convert(tmp_path, [], ["audio_mp3"], qapp, memory_guard=False)
    assert (out / "two.mp3").exists(), worker.summary
    assert "pistes audio ignorées : 1" in worker.summary


@needs_ffmpeg
@needs_avif
def test_e2e_metadata_strip_removes_gps(tmp_path, qapp):
    exiftool = shutil.which("exiftool")
    if not exiftool:
        pytest.skip("ExifTool requis")
    from PIL import Image
    src = tmp_path / "in"
    src.mkdir()
    photo = src / "geo.jpg"
    Image.new("RGB", (64, 48), (120, 80, 40)).save(photo, quality=90)
    subprocess.run([exiftool, "-overwrite_original", "-GPSLatitude=48.8566", "-GPSLatitudeRef=N",
                    "-GPSLongitude=2.3522", "-GPSLongitudeRef=E", str(photo)], check=True, capture_output=True)
    out, worker = convert(tmp_path, [], ["image_avif"], qapp, name_ext=True, memory_guard=False,
                          strip_metadata=True)
    dest = out / "geo_jpg.avif"
    assert dest.exists(), worker.summary
    res = subprocess.run([exiftool, "-n", "-s", "-s", "-s", "-GPSLatitude", "-GPSLongitude", str(dest)],
                         capture_output=True, text=True)
    assert "48.8566" not in res.stdout and "2.3522" not in res.stdout, res.stdout


@needs_ffmpeg
@needs_avif
def test_e2e_strip_metadata_reconverts_existing_output(tmp_path, qapp):
    """Cocher « Retirer les métadonnées » doit refaire une sortie déjà convertie."""
    exiftool = shutil.which("exiftool")
    if not exiftool:
        pytest.skip("ExifTool requis")
    from PIL import Image
    src = tmp_path / "in"
    src.mkdir()
    photo = src / "geo.jpg"
    Image.new("RGB", (64, 48), (120, 80, 40)).save(photo, quality=90)
    subprocess.run([exiftool, "-overwrite_original", "-GPSLatitude=48.8566", "-GPSLatitudeRef=N",
                    "-GPSLongitude=2.3522", "-GPSLongitudeRef=E", str(photo)], check=True, capture_output=True)
    out, first = convert(tmp_path, [], ["image_avif"], qapp, name_ext=True, memory_guard=False)
    dest = out / "geo_jpg.avif"
    assert dest.exists(), first.summary
    out2, second = convert(tmp_path, [], ["image_avif"], qapp, name_ext=True, memory_guard=False,
                           strip_metadata=True)
    assert out2 == out and dest.exists(), second.summary
    assert "1 converti(s)" in second.summary, second.summary
    res = subprocess.run([exiftool, "-n", "-s", "-s", "-s", "-GPSLatitude", "-GPSLongitude", str(dest)],
                         capture_output=True, text=True)
    assert "48.8566" not in res.stdout and "2.3522" not in res.stdout, res.stdout


@needs_ffmpeg
def test_e2e_audio_multi_track_m4a(tmp_path, qapp):
    src = tmp_path / "in"
    src.mkdir()
    ff("-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-f", "lavfi",
       "-i", "sine=frequency=880:duration=1", "-map", "0:a", "-map", "1:a", "-c:a", "aac",
       str(src / "two.mka"))
    out, worker = convert(tmp_path, [], ["audio_aac"], qapp, memory_guard=False)
    dest = out / "two.m4a"
    assert dest.exists(), worker.summary
    assert len([s for s in stream_info(dest) if s["codec_type"] == "audio"]) == 2
    assert "pistes audio ignorées" not in worker.summary


@needs_ffmpeg
def test_e2e_videotoolbox(tmp_path, qapp):
    if "h264_videotoolbox" not in ffmpeg_encoders():
        pytest.skip("h264_videotoolbox absent")
    src = tmp_path / "in"
    src.mkdir()
    ff("-f", "lavfi", "-i", "testsrc=size=640x480:rate=10:duration=1", "-c:v", "libx264", "-crf", "0",
       str(src / "clip.mkv"))
    out, worker = convert(tmp_path, [], ["video_mp4_h264_videotoolbox"], qapp, memory_guard=False)
    dest = out / "clip.mp4"
    assert dest.exists(), worker.summary
    assert stream_info(dest)[0]["codec_name"] == "h264"


@needs_ffmpeg
@needs_av1
def test_e2e_av1_mp4(tmp_path, qapp):
    src = tmp_path / "in"
    src.mkdir()
    ff("-f", "lavfi", "-i", "testsrc=size=160x96:rate=5:duration=1", "-c:v", "libx264", "-pix_fmt", "yuv420p",
       str(src / "clip.mkv"))
    out, worker = convert(tmp_path, [], ["video_mp4_av1"], qapp, memory_guard=False)
    dest = out / "clip.mp4"
    assert dest.exists(), worker.summary
    assert stream_info(dest)[0]["codec_name"] == "av1"


@needs_ffmpeg
@needs_libaom
@needs_avif
def test_e2e_small_avif_uses_libaom(tmp_path, qapp, monkeypatch):
    """LOG-002 : une image AV1 de 48×48 px est confiée à libaom-av1 (SVT-AV1 échoue sur FFmpeg 6.x)."""
    from PIL import Image
    src = tmp_path / "in"
    src.mkdir()
    Image.effect_noise((48, 48), 40).convert("RGB").save(src / "small.png")
    seen: list[tuple[str, ...]] = []
    real_build = engine.build_command

    def spy(profile, *args, **kwargs):
        seen.append(profile.video_encoders)
        return real_build(profile, *args, **kwargs)

    monkeypatch.setattr(engine, "build_command", spy)
    out, worker = convert(tmp_path, [], ["image_avif"], qapp, memory_guard=False)
    dest = out / "small.avif"
    assert dest.exists(), worker.summary
    assert seen and all(encs == ("libaom-av1",) for encs in seen), seen
    info = stream_info(dest)[0]
    assert (info["width"], info["height"]) == (48, 48)
    assert not list(out.glob("*problemes.txt"))


@needs_ffmpeg
@needs_libaom
def test_e2e_small_av1_video_uses_libaom(tmp_path, qapp, monkeypatch):
    """LOG-002 : une vidéo AV1 de 48×48 px est confiée à libaom-av1 (SVT-AV1 échoue sur FFmpeg 6.x)."""
    src = tmp_path / "in"
    src.mkdir()
    ff("-f", "lavfi", "-i", "testsrc2=size=48x48:rate=10:duration=1", "-f", "lavfi", "-i", "sine=duration=1",
       "-c:v", "libx264", "-crf", "0", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
       str(src / "small.mkv"))
    seen: list[tuple[str, ...]] = []
    real_build = engine.build_command

    def spy(profile, *args, **kwargs):
        seen.append(profile.video_encoders)
        return real_build(profile, *args, **kwargs)

    monkeypatch.setattr(engine, "build_command", spy)
    # L'anti-grossissement garderait la source sur un 48×48 : ce test porte sur le choix de l'encodeur.
    profile = replace(profiles.get_profile("video_webm_av1"), guard_growth=False)
    out, worker = convert(tmp_path, [], ["video_webm_av1"], qapp, profile_map={"video": profile},
                          memory_guard=False)
    dest = out / "small.webm"
    assert dest.exists(), worker.summary
    assert seen and all(encs == ("libaom-av1",) for encs in seen), seen
    kinds = {s["codec_type"]: s for s in stream_info(dest)}
    assert kinds["video"]["codec_name"] == "av1"
    assert (kinds["video"]["width"], kinds["video"]["height"]) == (48, 48)
    assert kinds["audio"]["codec_name"] == "opus"
    assert not list(out.glob("*problemes.txt"))


@needs_ffmpeg
@needs_libaom
@needs_avif
def test_e2e_16px_avif_avoids_svt_hang(tmp_path, qapp, monkeypatch):
    """LOG-002 : à 16×16 px, SVT-AV1 se bloque (même SIGTERM l'ignore) ; le worker doit prendre libaom-av1."""
    from PIL import Image
    src = tmp_path / "in"
    src.mkdir()
    Image.effect_noise((16, 16), 40).convert("RGB").save(src / "tiny.png")
    seen: list[tuple[str, ...]] = []
    real_build = engine.build_command

    def spy(profile, *args, **kwargs):
        seen.append(profile.video_encoders)
        return real_build(profile, *args, **kwargs)

    monkeypatch.setattr(engine, "build_command", spy)
    # Une AVIF de 16×16 px pèse plus que le PNG de bruit : ce test porte sur le choix de l'encodeur.
    profile = replace(profiles.get_profile("image_avif"), guard_growth=False)
    out, worker = convert(tmp_path, [], ["image_avif"], qapp, profile_map={"image": profile},
                          memory_guard=False)
    dest = out / "tiny.avif"
    assert dest.exists(), worker.summary
    assert seen and all(encs == ("libaom-av1",) for encs in seen), seen
    info = stream_info(dest)[0]
    assert info["codec_name"] == "av1" and (info["width"], info["height"]) == (16, 16)
    assert not list(out.glob("*problemes.txt"))


@needs_ffmpeg
def test_e2e_frozen_image_encoder_is_stopped(tmp_path, qapp, monkeypatch):
    """Un encodeur d'image figé est arrêté après la fenêtre d'inactivité, pas après les 600 s du délai global."""
    from azimut.modules.convert import workers as convert_workers
    from PIL import Image
    src = tmp_path / "in"
    src.mkdir()
    Image.new("RGB", (32, 32), (10, 20, 30)).save(src / "a.png")
    monkeypatch.setattr(convert_workers, "IMAGE_STALL_FLOOR", 1.0)      # fenêtre courte : le test reste rapide
    monkeypatch.setattr(engine, "build_command",
                        lambda *args, **kwargs: [sys.executable, "-c", "import time; time.sleep(600)"])
    t0 = time.monotonic()
    out, worker = convert(tmp_path, [], ["image_avif"], qapp, memory_guard=False)
    ecoule = time.monotonic() - t0
    assert ecoule < 20, f"l'encodeur figé n'a pas été arrêté ({ecoule:.0f} s)"
    assert not list(out.glob("*.avif"))
    assert worker.error_count == 1 and "1 erreur(s)" in worker.summary


def _stall_first_calls(monkeypatch, convert_workers, count: int) -> list[str]:
    """`engine.build_command` : les `count` premiers appels simulent un encodeur figé, les suivants sont réels."""
    real_build = engine.build_command
    calls: list[str] = []

    def fake(profile, source, output, **kwargs):
        calls.append(profile.preset)
        if len(calls) <= count:
            return [sys.executable, "-c", "import time; time.sleep(600)"]
        return real_build(profile, source, output, **kwargs)

    monkeypatch.setattr(engine, "build_command", fake)
    monkeypatch.setattr(convert_workers, "IMAGE_STALL_FLOOR", 1.0)
    return calls


@needs_ffmpeg
@needs_svtav1
@needs_avif
def test_e2e_stalled_image_retries_faster_preset(tmp_path, qapp, monkeypatch):
    """LOG-013 : un blocage au preset courant est réessayé une fois avec le preset suivant, qui aboutit."""
    from azimut.modules.convert import workers as convert_workers
    from PIL import Image
    src = tmp_path / "in"
    src.mkdir()
    Image.effect_noise((64, 64), 40).convert("RGB").save(src / "a.png")
    calls = _stall_first_calls(monkeypatch, convert_workers, 1)
    profile = replace(profiles.get_profile("image_avif"), guard_growth=False)
    out, worker = convert(tmp_path, [], ["image_avif"], qapp, profile_map={"image": profile},
                          memory_guard=False)
    assert calls[:2] == ["4", "5"], calls                       # preset du profil, puis le suivant plus rapide
    assert (out / "a.avif").exists(), worker.summary
    assert worker.error_count == 0


@needs_ffmpeg
@needs_svtav1
@needs_avif
def test_e2e_stalled_image_stops_after_one_retry(tmp_path, qapp, monkeypatch):
    """LOG-013 : un second blocage n'est pas réessayé — deux presets essayés, puis erreur."""
    from azimut.modules.convert import workers as convert_workers
    from PIL import Image
    src = tmp_path / "in"
    src.mkdir()
    Image.effect_noise((64, 64), 40).convert("RGB").save(src / "a.png")
    calls = _stall_first_calls(monkeypatch, convert_workers, 2)
    profile = replace(profiles.get_profile("image_avif"), guard_growth=False)
    out, worker = convert(tmp_path, [], ["image_avif"], qapp, profile_map={"image": profile},
                          memory_guard=False)
    assert calls == ["4", "5"], calls
    assert not list(out.glob("*.avif"))
    assert worker.error_count == 1


@needs_ffmpeg
def test_e2e_mkv_h264_and_audio(tmp_path, qapp):
    src = tmp_path / "in"
    src.mkdir()
    ff("-f", "lavfi", "-i", "testsrc=size=160x96:rate=5:duration=1", "-f", "lavfi", "-i", "sine=duration=1",
       "-c:v", "libx264", "-c:a", "aac", "-shortest", str(src / "clip.mp4"))
    profile = replace(profiles.get_profile("video_mkv_h264"), guard_growth=False)
    out, worker = convert(tmp_path, [], ["video_mkv_h264"], qapp, profile_map={"video": profile},
                          memory_guard=False)
    dest = out / "clip.mkv"
    assert dest.exists(), worker.summary
    kinds = {s["codec_type"]: s for s in stream_info(dest)}
    assert kinds["video"]["codec_name"] == "h264" and kinds["audio"]["codec_name"] == "aac"


@needs_ffmpeg
def test_e2e_heic_output(tmp_path, qapp):
    pytest.importorskip("pillow_heif")
    from PIL import Image
    import pillow_heif
    pillow_heif.register_heif_opener()
    src = tmp_path / "in"
    src.mkdir()
    Image.new("RGB", (64, 48), (30, 120, 200)).save(src / "a.jpg", quality=95)
    profile = replace(profiles.get_profile("image_heic"), guard_growth=False)
    out, worker = convert(tmp_path, [], ["image_heic"], qapp, profile_map={"image": profile}, memory_guard=False)
    dest = out / "a.heic"
    assert dest.exists(), worker.summary
    with Image.open(dest) as im:
        assert im.format == "HEIF" and im.size == (64, 48)
    assert not list(out.glob("*problemes.txt"))


@needs_ffmpeg
@pytest.mark.parametrize("pid,codec,ext", [("audio_aiff", "pcm_s16be", ".aiff"),
                                             ("audio_pcm24", "pcm_s24le", ".wav")])
def test_e2e_lossless_audio(tmp_path, qapp, pid, codec, ext):
    src = tmp_path / "in"
    src.mkdir()
    ff("-f", "lavfi", "-i", "sine=duration=0.2", "-c:a", "pcm_s16le", str(src / "a.wav"))
    out, worker = convert(tmp_path, [], [pid], qapp, memory_guard=False)
    dest = out / ("a" + ext)
    assert dest.exists(), worker.summary
    assert stream_info(dest)[0]["codec_name"] == codec


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("exiftool")), reason="ffmpeg et ExifTool requis")
def test_e2e_takeout_injection_and_missing_json_report(tmp_path, qapp):
    src = tmp_path / "in"
    src.mkdir()
    make_jpeg(src / "a.jpg", 1, (64, 48))
    make_jpeg(src / "b.jpg", 1, (64, 48))
    exiftool = shutil.which("exiftool")
    subprocess.run([exiftool, "-overwrite_original",
                    "-XMP-exif:GPSLatitude=1.0", "-XMP-exif:GPSLongitude=2.0",
                    "-XMP-exif:GPSLatitudeRef=N", "-XMP-exif:GPSLongitudeRef=E", str(src / "a.jpg")],
                   check=True, capture_output=True)
    (src / "a.jpg.supplemental-metadata.json").write_text(json.dumps({
        "title": "a.jpg", "photoTakenTime": {"timestamp": "1600000000"},
        "geoData": {"latitude": 48.8584, "longitude": 2.2945, "altitude": 35.0}}), encoding="utf-8")
    out, worker = convert(tmp_path, [], ["image_jpeg"], qapp, takeout=True, name_ext=True, memory_guard=False)
    res = subprocess.run(["exiftool", "-json", "-n", "-G1", str(out / "a_jpg.jpg")], capture_output=True, text=True)
    tags = json.loads(res.stdout)[0]
    assert tags["ExifIFD:DateTimeOriginal"] == "2020:09:13 12:26:40"
    assert round(tags["GPS:GPSLatitude"], 4) == 48.8584
    assert not any(key.startswith("XMP-exif:GPS") for key in tags), tags
    assert abs((out / "a_jpg.jpg").stat().st_mtime - 1_600_000_000) < 2
    problems = next(out.glob("*problemes.txt")).read_text(encoding="utf-8")
    assert "SANS_JSON\tb.jpg" in problems and "a.jpg" not in problems.split("\n", 1)[1].replace("SANS_JSON\tb.jpg", "")


def test_read_entries_falls_back_on_exiftool_failure_and_propagates_cancel(tmp_path):
    from azimut.core.workers import CancelledError, ProcessResult
    from azimut.modules.convert.workers import ConvertWorker

    final = tmp_path / "final.jpg"
    tool = Path("/faux/exiftool")

    class Stub:
        _exiftool = tool

        def __init__(self, result):
            self.result = result
            self.discarded: list[Path] = []

        def run_process(self, cmd, timeout):
            assert cmd[0] == str(tool) and "-json" in cmd
            return self.result

        def _discard(self, path):
            self.discarded.append(Path(path))
            Path(path).unlink(missing_ok=True)

        def is_cancelled(self):
            return False

    for result in (ProcessResult(1, "", "erreur"),
                   ProcessResult(0, "pas du json", ""),
                   ProcessResult(0, "[]", "")):
        stub = Stub(result)
        assert ConvertWorker._read_entries(stub, final) is None
        assert stub.discarded and not stub.discarded[0].exists()
    good = ProcessResult(0, json.dumps([{"SourceFile": str(final),
                                         "XMP-exif:GPSLatitude": "1"}]), "")
    entries = ConvertWorker._read_entries(Stub(good), final)
    assert entries and any(entry.full_name == "XMP-exif:GPSLatitude" for entry in entries)
    with pytest.raises(CancelledError):
        ConvertWorker._read_entries(Stub(ProcessResult(0, "", "", cancelled=True)), final)


def test_parse_probe_rejects_non_finite_duration_and_fps():
    for bad in ("inf", "nan", "1e999"):
        raw = json.dumps({"format": {"duration": bad}, "streams": [
            {"index": 0, "codec_type": "video", "codec_name": "h264",
             "avg_frame_rate": f"{bad}/25"}]})
        info = probe.parse_media_probe(raw)
        assert info is not None and info.duration is None and info.fps == 0.0
    assert engine.parse_duration("inf\n") is None
    assert engine.parse_duration("nan") is None
    assert engine.parse_duration("1e999") is None
    assert engine.parse_duration("12.5\n") == 12.5


def test_raw_too_large_is_refused_before_postprocess(tmp_path, monkeypatch):
    raw_file = tmp_path / "big.cr2"
    raw_file.write_bytes(b"x")
    called = {"post": False}

    class FakeRaw:
        class sizes:
            width = 20000
            height = 20000

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def postprocess(self, **kwargs):
            called["post"] = True
            raise AssertionError("postprocess ne doit pas être appelé")

    fake_rawpy = types.SimpleNamespace(
        imread=lambda path: FakeRaw(),
        ColorSpace=types.SimpleNamespace(sRGB=1))
    monkeypatch.setitem(sys.modules, "rawpy", fake_rawpy)
    monkeypatch.setattr(imaging, "raw_available", lambda: True)
    with pytest.raises(RuntimeError, match="trop grande"):
        imaging.prepare_png(raw_file, tmp_path)
    assert called["post"] is False and not list(tmp_path.glob(".azimut-png-*"))


# ── Lot S4b : métadonnées, formats Pillow, bornes et modes ──────────────────
def _write_png_with_dimensions(path: Path, width: int, height: int) -> None:
    import io
    import struct
    import zlib
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (1, 1), (1, 2, 3)).save(buf, format="PNG")
    data = bytearray(buf.getvalue())
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    chunk = struct.pack(">I", len(ihdr)) + b"IHDR" + ihdr + struct.pack(">I", zlib.crc32(b"IHDR" + ihdr))
    data[8:33] = chunk
    path.write_bytes(bytes(data))


def test_image_size_rejects_oversized_png_before_ffmpeg(tmp_path):
    from azimut.core.workers import ProcessResult
    from azimut.modules.convert.workers import ConvertWorker

    src = tmp_path / "big.png"
    out = tmp_path / "out"
    out.mkdir()
    profile = profiles.get_profile("image_jpeg")
    item = SourceItem(src, tmp_path, "image", 100)
    job = engine.Job(0, item, profile, dest=out / "big.jpg", output_base=out)
    calls: list[list[str]] = []

    class Fake(ConvertWorker):
        def __init__(self):
            super().__init__([], {}, out, Path("ffmpeg"), Path("ffprobe"), ALL_ENC)

        def run_process(self, cmd, **kwargs):
            calls.append(cmd)
            return ProcessResult(0, "", "")

    worker = Fake()
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        from PIL import Image
        for width, height in ((10_001, 10_001), (30_000, 30_000)):
            _write_png_with_dimensions(src, width, height)
            with pytest.raises(Image.DecompressionBombError):
                imaging.image_size(src)
            job.state = engine.STATE_PENDING
            job.final = None
            assert worker._convert_image(job, None) == "error"
            assert job.state == engine.STATE_ERROR
    assert calls == [] and not list(out.iterdir())


def test_image_without_pillow_size_is_refused_when_probe_reports_too_many_pixels(tmp_path, monkeypatch):
    from azimut.core.workers import ProcessResult
    from azimut.modules.convert import probe as probe_module
    from azimut.modules.convert.workers import ConvertWorker

    src = tmp_path / "photo.jxl"
    src.write_bytes(b"fake")
    out = tmp_path / "out"
    out.mkdir()
    profile = profiles.get_profile("image_jpeg")
    item = SourceItem(src, tmp_path, "image", src.stat().st_size)
    job = engine.Job(0, item, profile, dest=out / "photo.jpg", output_base=out)
    calls: list[list[str]] = []

    class Fake(ConvertWorker):
        def __init__(self):
            super().__init__([], {}, out, Path("ffmpeg"), Path("ffprobe"), ALL_ENC)

        def run_process(self, cmd, **kwargs):
            calls.append(cmd)
            return ProcessResult(0, "", "")

    worker = Fake()
    monkeypatch.setattr(imaging, "image_size", lambda path: None)
    monkeypatch.setattr(worker, "_media_probe",
                        lambda path: probe_module.MediaProbe(width=30_000, height=30_000))
    assert worker._convert_image(job, None) == "error"
    assert job.state == engine.STATE_ERROR
    assert calls == [] and not list(out.iterdir())


def test_needs_pillow_checks_pixel_bound_before_decoding(tmp_path, monkeypatch):
    from PIL import Image

    src = tmp_path / "big.png"
    _write_png_with_dimensions(src, 10_001, 10_001)
    loaded: list[int] = []
    original_load = Image.Image.load

    def counting_load(self):
        loaded.append(1)
        return original_load(self)

    monkeypatch.setattr(Image.Image, "load", counting_load)
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        assert imaging.needs_pillow(src) is False
    assert loaded == []


def test_eps_renamed_tif_is_refused_without_ghostscript(tmp_path, monkeypatch):
    from azimut.core.workers import ProcessResult
    from azimut.modules.convert.workers import ConvertWorker

    eps = tmp_path / "photo.tif"
    eps.write_text("%!PS-Adobe-3.0 EPSF-3.0\n%%BoundingBox: 0 0 10 10\nshowpage\n", encoding="ascii")
    launched: list[object] = []

    def forbidden_popen(*args, **kwargs):
        launched.append(args)
        raise AssertionError("aucun sous-processus ne doit être lancé pour un faux TIFF")

    monkeypatch.setattr(subprocess, "Popen", forbidden_popen)
    assert imaging.image_size(eps) is None
    assert imaging.is_multiframe(eps) is False
    assert imaging.verify_image(eps) is not None
    with pytest.raises(OSError):
        imaging.prepare_png(eps, tmp_path)

    out = tmp_path / "out"
    out.mkdir()
    profile = profiles.get_profile("image_jpeg")
    item = SourceItem(eps, tmp_path, "image", eps.stat().st_size)
    job = engine.Job(0, item, profile, dest=out / "photo.jpg", output_base=out)
    calls: list[list[str]] = []

    class Fake(ConvertWorker):
        def __init__(self):
            super().__init__([], {}, out, Path("ffmpeg"), Path("ffprobe"), ALL_ENC)

        def run_process(self, cmd, **kwargs):
            calls.append(cmd)
            return ProcessResult(0, "", "")

    worker = Fake()
    assert worker._convert_image(job, None) == "error" and job.state == engine.STATE_ERROR
    assert launched == [] and calls == [] and not list(out.iterdir())
    assert subprocess.Popen is forbidden_popen


def test_prepare_png_uses_fast_compression_and_keeps_pixels(tmp_path, monkeypatch):
    from PIL import Image

    src = tmp_path / "plain.png"
    Image.new("RGB", (16, 12), (10, 20, 30)).save(src)
    calls: list[dict] = []
    original_save = Image.Image.save

    def spy_save(self, fp, format=None, **kwargs):
        calls.append({"format": format, **kwargs})
        return original_save(self, fp, format=format, **kwargs)

    monkeypatch.setattr(Image.Image, "save", spy_save)
    produced = imaging.prepare_png(src, tmp_path)
    try:
        assert calls and calls[-1].get("format") == "PNG" and calls[-1].get("compress_level") == 1
        with Image.open(produced) as im:
            assert im.getpixel((0, 0)) == (10, 20, 30)
    finally:
        produced.unlink(missing_ok=True)


def test_prepare_png_strips_exif_xmp_but_keeps_icc(tmp_path):
    from PIL import Image

    exiftool = shutil.which("exiftool")
    if exiftool is None:
        pytest.skip("ExifTool requis")
    src = tmp_path / "geo.jpg"
    Image.new("RGB", (32, 24), (120, 80, 40)).save(src, quality=95, icc_profile=b"fake-icc-profile")
    subprocess.run([exiftool, "-overwrite_original", "-GPSLatitude=48.8566", "-GPSLatitudeRef=N",
                    "-GPSLongitude=2.3522", "-GPSLongitudeRef=E", "-Make=Canon", "-XMP:Creator=Secret",
                    str(src)], check=True, capture_output=True)
    png = imaging.prepare_png(src, tmp_path, strip_metadata=True)
    try:
        res = subprocess.run([exiftool, "-json", "-G1", "-n", str(png)], capture_output=True, text=True, check=True)
        tags = json.loads(res.stdout)[0]
        assert not any(key.startswith(("GPS:", "XMP", "EXIF:", "ExifIFD:")) for key in tags), tags
        with Image.open(png) as im:
            assert im.info.get("icc_profile") == b"fake-icc-profile"
    finally:
        png.unlink(missing_ok=True)


def test_strip_pillow_metadata_removes_private_tags_and_keeps_icc():
    from PIL import Image

    exif = Image.Exif()
    exif[0x0112] = 6
    im = Image.new("RGB", (8, 12), (120, 80, 40))
    im.info.update({"exif": exif.tobytes(), "xmp": b"<x:xmpmeta/>", "icc_profile": b"fake-icc-profile",
                    "XML:com.adobe.xmp": "<x:xmpmeta/>"})
    im._exif = exif
    imaging._strip_pillow_metadata(im)
    assert im.info == {"icc_profile": b"fake-icc-profile"}
    assert getattr(im, "_exif", None) is None


def test_save_heic_strips_metadata_when_available(tmp_path):
    pytest.importorskip("pillow_heif")
    from PIL import Image, ImageCms
    import pillow_heif

    pillow_heif.register_heif_opener()
    exiftool = shutil.which("exiftool")
    if exiftool is None:
        pytest.skip("ExifTool requis")
    icc = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    src = tmp_path / "geo.jpg"
    exif = Image.Exif()
    exif[0x0112] = 6                                       # portrait : orientation à appliquer
    Image.new("RGB", (32, 24), (120, 80, 40)).save(src, quality=95, icc_profile=icc, exif=exif)
    subprocess.run([exiftool, "-overwrite_original", "-GPSLatitude=48.8566", "-GPSLatitudeRef=N",
                    "-GPSLongitude=2.3522", "-GPSLongitudeRef=E", "-Make=Canon", "-XMP:Creator=Secret",
                    str(src)], check=True, capture_output=True)
    out = tmp_path / "stripped.heic"
    imaging.save_heic(src, out, 80, strip_metadata=True)
    res = subprocess.run([exiftool, "-json", "-G1", "-n", str(out)], capture_output=True, text=True, check=True)
    tags = json.loads(res.stdout)[0]
    assert not any(key.startswith(("GPS:", "XMP", "EXIF:", "ExifIFD:")) for key in tags), tags
    assert not any(key.lower().endswith("orientation") for key in tags), tags
    with Image.open(out) as im:
        assert im.size == (24, 32)                         # orientation EXIF appliquée
        assert not im.getexif()
        assert im.info.get("icc_profile") == icc


def test_convert_heic_passes_strip_metadata(tmp_path, monkeypatch):
    from azimut.core.workers import ProcessResult
    from azimut.modules.convert import workers as workers_module

    src = tmp_path / "a.heic"
    src.write_bytes(b"fake-heic-source")
    out = tmp_path / "out"
    out.mkdir()
    profile = profiles.get_profile("image_heic")
    item = SourceItem(src, tmp_path, "image", src.stat().st_size)
    job = engine.Job(0, item, profile, dest=out / "a.heic", output_base=out)
    calls: list[tuple[str, dict]] = []

    def fake_develop(path, *, strip_metadata=False, for_png=True):
        calls.append(("develop", {"strip_metadata": strip_metadata, "for_png": for_png}))
        return object()

    def fake_save_image(source, target, quality=80, *, strip_metadata=False):
        calls.append(("save", {"strip_metadata": strip_metadata}))
        Path(target).write_bytes(b"heic-output")

    def forbidden_prepare(*args, **kwargs):
        pytest.fail("la sortie HEIC ne doit pas passer par un PNG temporaire")

    monkeypatch.setattr(imaging, "heif_available", lambda: True)
    monkeypatch.setattr(imaging, "prepare_png", forbidden_prepare)
    monkeypatch.setattr(imaging, "develop_image", fake_develop)
    monkeypatch.setattr(imaging, "save_heic_image", fake_save_image)
    monkeypatch.setattr(imaging, "verify_image", lambda *a, **k: None)
    monkeypatch.setattr(imaging, "is_multiframe", lambda path: False)

    class Fake(workers_module.ConvertWorker):
        def __init__(self):
            super().__init__([], {"image": profile}, out, Path("ffmpeg"), Path("ffprobe"), ALL_ENC,
                             options=workers_module.ConvertOptions(strip_metadata=True, memory_guard=False))

        def run_process(self, cmd, **kwargs):
            return ProcessResult(0, "", "")

    worker = Fake()
    assert worker._convert_image(job, None) == "ok"
    assert ("develop", {"strip_metadata": True, "for_png": False}) in calls
    assert ("save", {"strip_metadata": True}) in calls
    assert job.final == out / "a.heic" and job.final.exists()


def test_prepare_png_preserves_transparency_and_16bit(tmp_path):
    import struct
    from PIL import Image

    pal = Image.new("P", (8, 8), 0)
    pal.putpalette([0, 0, 0, 255, 0, 0] + [0] * 762)
    pal.putpixel((1, 1), 1)
    pal.info["transparency"] = 0
    src = tmp_path / "pal.png"
    pal.save(src)
    produced = imaging.prepare_png(src, tmp_path)
    try:
        with Image.open(produced) as im:
            assert im.mode == "RGBA"
            assert im.getchannel("A").getextrema() == (0, 255)
    finally:
        produced.unlink(missing_ok=True)

    values = (0, 1024, 65535, 32768, 12345, 54321, 40000, 50000)
    raw = b"".join(struct.pack("<H", v) for v in values) + b"\0\0" * 56
    gray = Image.frombytes("I;16", (8, 8), raw, "raw", "I;16")
    tif = tmp_path / "gray16.tif"
    gray.save(tif)
    produced16 = imaging.prepare_png(tif, tmp_path)
    try:
        with Image.open(produced16) as im:
            assert im.mode in ("I;16", "I;16L", "I;16B")
            assert im.getextrema()[1] == 65535
    finally:
        produced16.unlink(missing_ok=True)


@needs_ffmpeg
def test_strip_metadata_ignores_growth_guard_and_removes_gps(tmp_path, qapp, monkeypatch):
    from PIL import Image

    exiftool = shutil.which("exiftool")
    if exiftool is None:
        pytest.skip("ExifTool requis")
    src = tmp_path / "in"
    src.mkdir()
    photo = src / "geo.jpg"
    Image.new("RGB", (64, 48), (120, 80, 40)).save(photo, quality=90)
    subprocess.run([exiftool, "-overwrite_original", "-GPSLatitude=48.8566", "-GPSLatitudeRef=N",
                    "-GPSLongitude=2.3522", "-GPSLongitudeRef=E", str(photo)], check=True,
                   capture_output=True)
    monkeypatch.setattr(engine, "grew", lambda _a, _b: True)
    out, worker = convert(tmp_path, [], ["image_jpeg"], qapp, name_ext=True, strip_metadata=True,
                          memory_guard=False)
    dest = out / "geo_jpg.jpg"
    assert dest.exists() and worker.error_count == 0, worker.summary
    res = subprocess.run([exiftool, "-n", "-s", "-s", "-s", "-GPSLatitude", "-GPSLongitude", str(dest)],
                         capture_output=True, text=True)
    assert "48.8566" not in res.stdout and "2.3522" not in res.stdout, res.stdout


@needs_ffmpeg
def test_strip_metadata_refuses_multiframe_image_without_copy(tmp_path, qapp):
    from PIL import Image

    exiftool = shutil.which("exiftool")
    if exiftool is None:
        pytest.skip("ExifTool requis")
    src = tmp_path / "in"
    src.mkdir()
    multi = src / "album.tif"
    frames = [Image.new("RGB", (16, 16), color) for color in ((255, 0, 0), (0, 0, 255))]
    frames[0].save(multi, save_all=True, append_images=frames[1:])
    subprocess.run([exiftool, "-overwrite_original", "-GPSLatitude=48.8566", "-GPSLatitudeRef=N",
                    "-GPSLongitude=2.3522", "-GPSLongitudeRef=E", str(multi)], check=True,
                   capture_output=True)
    out, worker = convert(tmp_path, [], ["image_jpeg"], qapp, name_ext=True, strip_metadata=True,
                          memory_guard=False)
    dest = out / "album_tif.jpg"
    assert not dest.exists() and worker.error_count == 1, worker.summary
    problems = next(out.glob("*problemes.txt")).read_text(encoding="utf-8")
    assert "ERREUR\talbum.tif" in problems
