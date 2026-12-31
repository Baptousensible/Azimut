from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import json
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

from azimut.core.fsutil import unique_path
from azimut.modules.convert import advanced, engine, profiles
from azimut.modules.convert.engine import Job, SourceItem
from azimut.modules.convert.probe import MediaProbe
from azimut.modules.convert.workers import conversion_notification

ALL_ENC = frozenset({"libsvtav1", "libaom-av1", "libx264", "libx265", "libvpx-vp9", "mpeg4",
                     "mpeg2video", "libtheora", "prores_ks", "mjpeg", "libwebp", "png", "libjxl",
                     "libopenjpeg", "tiff", "bmp", "qoi", "h264_nvenc", "hevc_nvenc", "h264_qsv",
                     "hevc_qsv", "h264_vaapi", "hevc_vaapi", "av1_nvenc", "av1_qsv", "av1_vaapi",
                     "libmp3lame", "aac", "libopus", "flac",
                     "libvorbis", "alac", "pcm_s16le", "pcm_s16be", "pcm_s24le", "ac3", "mp2",
                     "h264_videotoolbox", "hevc_videotoolbox", "h264_amf", "hevc_amf"})

ENCODERS_TEXT = """Encoders:
 V..... = Video
 A..... = Audio
 S..... = Subtitle
 .F.... = Frame-level multithreading
 ..S... = Slice-level multithreading
 ...X.. = Codec is experimental
 ....B. = Supports draw_horiz_band
 .....D = Supports direct rendering method 1
 ------
 V....D libx264              libx264 H.264 / AVC / MPEG-4 AVC / MPEG-4 part 10 (codec h264)
 V....D libsvtav1            SVT-AV1(Scalable Video Technology for AV1) encoder (codec av1)
 V....D libaom-av1           libaom AV1 (codec av1)
 VF...D mjpeg                MJPEG (Motion JPEG)
 V.S... libwebp              libwebp WebP image (codec webp)
 A....D aac                  AAC (Advanced Audio Coding)
 A....D libmp3lame           libmp3lame MP3 (MPEG audio layer 3) (codec mp3)
 A....D libopus              libopus Opus (codec opus)
 A....D flac                 FLAC (Free Lossless Audio Codec)
"""

BY_KIND = {k: profiles.default_profile(k) for k in profiles.KINDS}


def value(cmd: list[str], flag: str) -> str:
    return cmd[cmd.index(flag) + 1]


def build(pid: str, enc=ALL_ENC, overrides=None):
    p = profiles.get_profile(pid)
    if overrides is not None:
        p = advanced.apply_overrides(p, overrides, 0, enc)
    tmp = engine.part_path(Path("/out") / ("photo" + p.out_ext))
    return p, tmp, engine.build_command(p, Path("/in/photo.src"), tmp, ffmpeg="ffmpeg", encoders=enc)


def test_conversion_notification_is_short_and_informative():
    assert conversion_notification(ok=3, errors=0) == "3 fichier(s) traité(s) · 0 erreur(s)"
    text = conversion_notification(ok=2, errors=1, skipped=2, unsupported=1, missing=1, gain=4096)
    assert text == ("2 fichier(s) traité(s) · 1 erreur(s) · 3 ignoré(s) · "
                    "1 sortie(s) manquante(s)")
    assert "gain" in conversion_notification(ok=3, errors=0, gain=4096)


def test_convert_worker_fills_its_short_notification(qapp):
    from azimut.modules.convert.workers import ConvertWorker

    worker = ConvertWorker([], BY_KIND, None, Path("ffmpeg"), Path("ffprobe"), ALL_ENC)
    worker.do_work()
    assert worker.notification_summary == "0 fichier(s) traité(s) · 0 erreur(s)"


# ── build_command par profil ────────────────────────────────────────────────
@pytest.mark.parametrize("overrides,crf,preset", [(None, "39", "4"), (advanced.Overrides(crf=25), "25", "4"),
                                                  (advanced.Overrides(crf=30, preset="2"), "30", "2")])
def test_image_avif(overrides, crf, preset):
    ext = ".avif"
    p, tmp, cmd = build("image_avif", overrides=overrides)
    assert value(cmd, "-c:v") == "libsvtav1" and value(cmd, "-crf") == crf and value(cmd, "-preset") == preset
    assert value(cmd, "-frames:v") == "1" and "trunc(iw/2)*2" in value(cmd, "-vf")
    assert value(cmd, "-map_metadata") == "0" and "-vn" not in cmd
    assert cmd[-1] == str(tmp) and tmp.name.startswith(".photo.") and tmp.name.endswith(".part" + ext)
    assert tmp.suffix == ext
    assert cmd[0] == "ffmpeg" and value(cmd, "-progress") == "pipe:1"


def test_image_avif_fallback_libaom():
    enc = ALL_ENC - {"libsvtav1"}
    _, _, cmd = build("image_avif", enc)
    assert value(cmd, "-c:v") == "libaom-av1" and value(cmd, "-cpu-used") == "4" and value(cmd, "-crf") == "39"


def test_av1_small_media_encoder_prefers_libaom_under_64():
    p = profiles.get_profile("image_avif")
    assert engine.av1_small_media_encoder(p, ALL_ENC, 48, 48) == "libaom-av1"
    assert engine.av1_small_media_encoder(p, ALL_ENC, 63, 128) == "libaom-av1"
    assert engine.av1_small_media_encoder(p, ALL_ENC, 64, 64) is None
    assert engine.av1_small_media_encoder(p, ALL_ENC, 128, 64) is None
    assert engine.av1_small_media_encoder(p, ALL_ENC - {"libaom-av1"}, 48, 48) is None
    assert engine.av1_small_media_encoder(p, None, 48, 48) == "libaom-av1"
    assert engine.av1_small_media_encoder(p, frozenset(), 48, 48) is None
    assert engine.av1_small_media_encoder(profiles.get_profile("image_jpeg"), ALL_ENC, 48, 48) is None
    assert engine.av1_small_media_encoder(p, ALL_ENC, 0, 0) is None
    assert engine.av1_small_media_encoder(profiles.get_profile("video_webm_av1"), ALL_ENC, 32, 32) == "libaom-av1"


def test_image_jpeg_and_webp():
    p, tmp, cmd = build("image_jpeg")
    assert value(cmd, "-c:v") == "mjpeg" and value(cmd, "-q:v") == "3" and "-vf" not in cmd
    assert tmp.name.startswith(".photo.") and tmp.name.endswith(".part.jpg")
    assert value(cmd, "-map_metadata") == "0"
    p, tmp, cmd = build("image_webp")
    assert value(cmd, "-c:v") == "libwebp" and value(cmd, "-quality") == "80"
    assert tmp.name.startswith(".photo.") and tmp.name.endswith(".part.webp")


def test_video_webm():
    p, tmp, cmd = build("video_webm_av1")
    assert value(cmd, "-c:v") == "libsvtav1" and value(cmd, "-crf") == "40" and value(cmd, "-preset") == "4"
    assert value(cmd, "-c:a") == "libopus" and value(cmd, "-b:a") == "128k"
    assert value(cmd, "-map") == "0:V:0" and "0:a?" in cmd and value(cmd, "-map_metadata") == "0"
    assert tmp.name.startswith(".photo.") and tmp.name.endswith(".part.webm")
    assert cmd[-1] == str(tmp)


def test_video_mp4():
    p, tmp, cmd = build("video_mp4_h264")
    assert value(cmd, "-c:v") == "libx264" and value(cmd, "-crf") == "23" and value(cmd, "-preset") == "medium"
    assert value(cmd, "-c:a") == "aac" and value(cmd, "-b:a") == "160k"
    assert value(cmd, "-movflags") == "+faststart"
    assert tmp.name.startswith(".photo.") and tmp.name.endswith(".part.mp4")


def _video_cmd(pid: str, **kw) -> list[str]:
    p = profiles.get_profile(pid)
    return engine.build_command(p, Path("/in/a.vob"), Path("/out/a" + p.out_ext), ffmpeg="ffmpeg",
                                encoders=ALL_ENC, **kw)


def test_video_deinterlacing_is_on_by_default_and_comes_first():
    """Sans sonde, bwdif protège quand même la chaîne, en tête : avant l'échelle et le format."""
    vf = value(_video_cmd("video_webm_av1"), "-vf")
    assert vf.startswith(engine.DEINTERLACE_FRAME + ",")
    assert "trunc(iw/2)*2" in vf and vf.endswith("format=yuv420p")


def test_deinterlacing_can_be_disabled_and_never_touches_images():
    assert "bwdif" not in value(_video_cmd("video_mkv_h264", deinterlace=False), "-vf")
    assert "bwdif" not in value(_video_cmd("image_avif"), "-vf")        # une image : rien à désentrelacer


def test_deinterlacing_stays_before_gpu_upload(monkeypatch):
    monkeypatch.setattr(engine, "find_vaapi_device", lambda: "/dev/dri/renderD128")
    vf = value(_video_cmd("video_mp4_h264_vaapi"), "-vf")
    assert vf.startswith("bwdif=") and vf.endswith(",format=nv12,hwupload")


def test_deinterlacing_invalidates_previous_outputs_of_interlaced_formats_only():
    """Un VRO/VOB déjà converti garde ses hachures : son empreinte change, pas celle d'un MP4 progressif."""
    video = profiles.get_profile("video_webm_av1")

    def fingerprint(name: str, deinterlace: bool = True) -> str:
        return engine.fingerprint_for(engine.Job(0, SourceItem(Path("/x") / name, None, "video", 10), video),
                                      deinterlace)

    assert fingerprint("clip.vro") != fingerprint("clip.vro", deinterlace=False)
    assert fingerprint("clip.VOB") != fingerprint("clip.VOB", deinterlace=False)     # casse ignorée
    assert fingerprint("clip.mp4") == fingerprint("clip.mp4", deinterlace=False)     # progressif : rien à refaire
    image = engine.Job(0, SourceItem(Path("/x/a.jpg"), None, "image", 10), profiles.get_profile("image_avif"))
    assert engine.fingerprint_for(image) == engine.fingerprint_for(image, deinterlace=False)


def test_new_image_codec_flags():
    _, tmp, cmd = build("image_png")
    assert value(cmd, "-c:v") == "png" and value(cmd, "-compression_level") == "6" and tmp.suffix == ".png"
    _, _, cmd = build("image_jxl")
    assert value(cmd, "-c:v") == "libjxl" and value(cmd, "-distance") == "1" and value(cmd, "-effort") == "7"
    _, _, cmd = build("image_tiff")
    assert value(cmd, "-compression_algo") == "deflate"
    _, _, cmd = build("image_jp2")
    assert value(cmd, "-c:v") == "libopenjpeg" and "-q:v" not in cmd
    _, _, cmd = build("image_bmp")
    assert value(cmd, "-c:v") == "bmp" and "-vf" not in cmd


def test_new_video_codecs_and_their_audio():
    _, tmp, cmd = build("video_mp4_h265")
    assert value(cmd, "-c:v") == "libx265" and value(cmd, "-tag:v") == "hvc1" and tmp.suffix == ".mp4"
    _, _, cmd = build("video_webm_vp9")
    assert value(cmd, "-c:v") == "libvpx-vp9" and value(cmd, "-b:v") == "0"
    assert value(cmd, "-cpu-used") == "2" and "-row-mt" in cmd and value(cmd, "-c:a") == "libopus"
    _, tmp, cmd = build("video_mpg_mpeg2")
    assert value(cmd, "-c:v") == "mpeg2video" and value(cmd, "-q:v") == "4"
    assert value(cmd, "-c:a") == "mp2" and tmp.suffix == ".mpg"
    _, _, cmd = build("video_ogv_theora")
    assert value(cmd, "-c:v") == "libtheora" and value(cmd, "-c:a") == "libvorbis"
    _, tmp, cmd = build("video_mov_prores")
    assert value(cmd, "-c:v") == "prores_ks" and value(cmd, "-profile:v") == "hq" and tmp.suffix == ".mov"


def test_video_mp4_av1_and_mkv():
    _, tmp, cmd = build("video_mp4_av1")
    assert value(cmd, "-c:v") == "libsvtav1" and value(cmd, "-crf") == "40"
    assert value(cmd, "-c:a") == "aac" and value(cmd, "-movflags") == "+faststart"
    assert tmp.suffix == ".mp4"
    _, tmp, cmd = build("video_mkv_h264")
    assert value(cmd, "-c:v") == "libx264" and value(cmd, "-crf") == "23"
    assert value(cmd, "-c:a") == "aac" and tmp.suffix == ".mkv" and "-sn" in cmd


def test_hardware_video_encoders(monkeypatch):
    monkeypatch.setattr(engine, "find_vaapi_device", lambda: "/dev/dri/renderD128")
    _, _, cmd = build("video_mp4_h264_nvenc")
    assert value(cmd, "-c:v") == "h264_nvenc" and value(cmd, "-rc") == "vbr"
    assert value(cmd, "-cq") == "23" and value(cmd, "-preset") == "p4"
    _, _, cmd = build("video_mp4_h265_qsv")
    assert value(cmd, "-c:v") == "hevc_qsv" and value(cmd, "-init_hw_device") == "qsv=hw"
    assert value(cmd, "-global_quality") == "26" and "hwupload" in value(cmd, "-vf")
    _, _, cmd = build("video_mp4_h264_vaapi")
    assert value(cmd, "-c:v") == "h264_vaapi" and value(cmd, "-vaapi_device") == "/dev/dri/renderD128"
    assert value(cmd, "-qp") == "23" and value(cmd, "-vf").endswith(",format=nv12,hwupload")
    _, _, cmd = build("video_mp4_h264_amf")
    assert value(cmd, "-c:v") == "h264_amf" and value(cmd, "-rc") == "cqp"
    assert value(cmd, "-qp_i") == "23" and value(cmd, "-qp_p") == "23" and value(cmd, "-quality") == "balanced"
    _, _, cmd = build("video_mp4_h265_amf")
    assert value(cmd, "-c:v") == "hevc_amf" and value(cmd, "-qp_i") == "26"
    assert value(cmd, "-tag:v") == "hvc1" and value(cmd, "-quality") == "balanced"


def test_heic_profile_uses_pillow():
    p = profiles.get_profile("image_heic")
    assert p.out_ext == ".heic" and advanced.quality_range(p) == (0, 100)
    with pytest.raises(ValueError, match="Pillow"):
        engine.build_command(p, Path("a.jpg"), Path("o.heic"), encoders=ALL_ENC)


def test_passthrough_does_not_require_an_encoder():
    heic = SourceItem(Path("/x/a.heic"), None, "image", 10)
    assert engine.initial_state(heic, profiles.get_profile("image_heic"), frozenset()) == engine.STATE_PENDING
    avif = SourceItem(Path("/x/a.avif"), None, "image", 10)
    assert engine.initial_state(avif, profiles.get_profile("image_avif"), frozenset()) == engine.STATE_PENDING


def test_heic_and_vaapi_availability(monkeypatch):
    heic = profiles.get_profile("image_heic")
    monkeypatch.setattr(engine.imaging, "heif_available", lambda: False)
    assert "pillow-heif" in (engine.missing_encoder_message(heic, ALL_ENC) or "")
    item = SourceItem(Path("/x/a.jpg"), None, "image", 10)
    assert engine.initial_state(item, heic, ALL_ENC) == engine.STATE_NO_ENCODER
    vaapi = profiles.get_profile("video_mp4_h264_vaapi")
    monkeypatch.setattr(engine, "find_vaapi_device", lambda: None)
    assert "VA-API" in (engine.missing_encoder_message(vaapi, ALL_ENC) or "")


def test_video_audio_codec_composition():
    video = profiles.get_profile("video_mp4_h264")
    audio = profiles.get_profile("audio_mp3")
    eff = profiles.compose_video(video, audio)
    assert eff.label == "H.264 (MP4) + MP3" and eff.audio_encoders == ("libmp3lame",)
    cmd = engine.build_command(eff, Path("/in/a.mkv"), Path("/out/.a.part.mp4"), encoders=ALL_ENC)
    assert value(cmd, "-c:v") == "libx264" and value(cmd, "-c:a") == "libmp3lame"
    assert value(cmd, "-b:a") == "192k"


def test_video_original_copies_video_and_encodes_audio():
    video = profiles.get_profile("video_mkv_original")
    eff = profiles.compose_video(video, profiles.get_profile("audio_mp3"))
    info = MediaProbe(hdr_trc="smpte2084", field_order="tt",
                      audio=[{"index": 1, "codec_name": "aac", "channels": 2}])
    cmd = engine.build_command(eff, Path("/in/a.mkv"), Path("/out/.a.part.mkv"), ffmpeg="ffmpeg",
                               encoders=ALL_ENC, probe=info, hdr_filter="zscale=X")
    assert eff.video_copy and not eff.audio_copy and eff.out_ext == ".mkv"
    assert value(cmd, "-c:v") == "copy" and value(cmd, "-c:a") == "libmp3lame"
    assert value(cmd, "-b:a") == "192k"
    assert "-vf" not in cmd and "-color_trc" not in cmd and "-crf" not in cmd and "-preset" not in cmd
    assert "-af" not in cmd and "-/filter_complex" not in cmd and "asetnsamples" not in " ".join(cmd)
    repaired = engine.build_command(eff, Path("/in/a.mkv"), Path("/out/.a.part.mkv"), ffmpeg="ffmpeg",
                                    encoders=ALL_ENC, probe=info, mono_intervals=[(0.0, 2.0)])
    assert value(repaired, "-c:v") == "copy" and "asetnsamples" in value(repaired, "-af")
    bare = engine.build_command(video, Path("/in/a.mp4"), Path("/out/.a.part.mkv"), ffmpeg="ffmpeg",
                                encoders=ALL_ENC)
    assert value(bare, "-c:v") == "copy" and "-vf" not in bare and value(bare, "-c:a") == "aac"


def test_original_containers_copy_video_and_adapt_audio():
    """MP4, MOV et WebM : même copie du flux vidéo, dans le conteneur demandé, avec l'audio du conteneur."""
    info = MediaProbe(audio=[{"index": 1, "codec_name": "aac", "channels": 2}],
                      subs=[{"index": 2, "codec_name": "subrip"}], video_codec="h264")
    for pid, aid, ext, aenc, subs in (
            ("video_mp4_original", "audio_mp3", ".mp4", "libmp3lame", "mov_text"),
            ("video_mov_original", "audio_aac", ".mov", "aac", "mov_text"),
            ("video_webm_original", "audio_opus", ".webm", "libopus", "webvtt")):
        eff = profiles.compose_video(profiles.get_profile(pid), profiles.get_profile(aid))
        cmd = engine.build_command(eff, Path("/in/a.mkv"), engine.part_path(Path("/out/a" + ext)),
                                   ffmpeg="ffmpeg", encoders=ALL_ENC, probe=info)
        assert eff.video_copy and not eff.audio_copy and eff.out_ext == ext and eff.sub_codec == subs
        assert value(cmd, "-c:v") == "copy" and value(cmd, "-c:a") == aenc and value(cmd, "-c:s") == subs
        assert "-vf" not in cmd and "-crf" not in cmd
        if ext in (".mp4", ".mov"):
            assert value(cmd, "-movflags") == "+faststart"
        else:
            assert "-movflags" not in cmd
        assert profiles.audio_fits(profiles.get_profile(pid), aid)
        assert profiles.audio_fits(profiles.get_profile(pid), "audio_copy")
    # HEVC copié dans MP4/MOV : étiquette Apple hvc1 ; jamais sur un autre codec (FFmpeg refuserait).
    hevc = MediaProbe(audio=[{"index": 1, "codec_name": "aac", "channels": 2}], video_codec="hevc")
    mp4 = profiles.compose_video(profiles.get_profile("video_mp4_original"), profiles.AUDIO_COPY)
    cmd = engine.build_command(mp4, Path("/in/a.mkv"), engine.part_path(Path("/out/a.mp4")),
                               ffmpeg="ffmpeg", encoders=ALL_ENC, probe=hevc)
    assert value(cmd, "-c:v") == "copy" and value(cmd, "-c:a") == "copy"
    assert value(cmd, "-tag:v") == "hvc1"
    cmd = engine.build_command(mp4, Path("/in/a.mkv"), engine.part_path(Path("/out/a.mp4")),
                               ffmpeg="ffmpeg", encoders=ALL_ENC, probe=info)
    assert "-tag:v" not in cmd
    mov = profiles.compose_video(profiles.get_profile("video_mov_original"), profiles.AUDIO_COPY)
    cmd = engine.build_command(mov, Path("/in/a.mkv"), engine.part_path(Path("/out/a.mov")),
                               ffmpeg="ffmpeg", encoders=ALL_ENC, probe=hevc)
    assert value(cmd, "-tag:v") == "hvc1"
    # WebM avec l'audio d'origine : le conteneur ne l'accepte pas, la copie passe en MKV.
    webm = profiles.compose_video(profiles.get_profile("video_webm_original"), profiles.AUDIO_COPY)
    assert webm.video_copy and webm.audio_copy and webm.out_ext == ".mkv" and webm.sub_codec == "copy"
    assert webm.label == "Original (MKV) + Original (copie)" and webm.extra_out == ()


def test_copy_container_guard_rejects_mislabeled_codecs():
    """MPEG-2 dans MP4, PCM ou Vorbis dans MP4 : refusés avant FFmpeg (sinon étiquette trompeuse)."""
    aac = [{"index": 1, "codec_name": "aac", "channels": 2}]
    pcm = [{"index": 1, "codec_name": "pcm_s16le", "channels": 2}]

    def check(pid, aid, **fields):
        eff = profiles.compose_video(profiles.get_profile(pid), profiles.get_profile(aid))
        return engine.copy_incompatibility(eff, MediaProbe(audio=fields.pop("audio", aac), **fields))

    assert check("video_mp4_original", "audio_aac", video_codec="h264") is None
    assert check("video_mkv_original", "audio_copy", video_codec="mpeg2video") is None
    reason = check("video_mp4_original", "audio_aac", video_codec="mpeg2video") or ""
    assert "mpeg2video" in reason and "MKV" in reason
    assert check("video_mp4_original", "audio_aac", video_codec="prores")
    assert check("video_mov_original", "audio_aac", video_codec="mpeg2video") is None
    assert check("video_mov_original", "audio_aac", video_codec="prores") is None
    assert check("video_mp4_original", "audio_aac", video_codec="vp9") is None
    assert check("video_mov_original", "audio_aac", video_codec="vp9")
    assert check("video_webm_original", "audio_opus", video_codec="vp9") is None
    assert check("video_webm_original", "audio_opus", video_codec="h264")
    # Audio copié : PCM et Vorbis ne sont pas du MP4 ; PCM est accepté dans MOV ; réencodé, tout passe.
    assert "pcm_s16le" in (check("video_mp4_original", "audio_copy", video_codec="h264", audio=pcm) or "")
    assert check("video_mov_original", "audio_copy", video_codec="h264", audio=pcm) is None
    assert check("video_mp4_original", "audio_copy", video_codec="h264",
                 audio=[{"index": 1, "codec_name": "vorbis", "channels": 2}])
    assert check("video_mp4_original", "audio_aac", video_codec="h264", audio=pcm) is None
    # Même garde pour la copie audio d'un profil qui réencode la vidéo.
    assert check("video_mp4_h264", "audio_copy", video_codec="h264", audio=pcm)
    assert check("video_mp4_h264", "audio_copy", video_codec="h264") is None


def test_audio_original_keeps_audio_stream_and_encodes_video():
    video = profiles.compose_video(profiles.get_profile("video_mp4_h264"), profiles.AUDIO_COPY)
    info = MediaProbe(audio=[{"index": 1, "codec_name": "aac", "channels": 1}])
    cmd = engine.build_command(video, Path("/in/a.mkv"), Path("/out/.a.part.mp4"), ffmpeg="ffmpeg",
                               encoders=ALL_ENC, probe=info, mono_intervals=[(0.0, 2.0)])
    assert video.audio_copy and not video.video_copy and video.audio_encoders == ()
    assert value(cmd, "-c:v") == "libx264" and value(cmd, "-c:a") == "copy"
    assert "-b:a" not in cmd and "-af" not in cmd and "-filter:a" not in cmd
    assert "asetnsamples" not in " ".join(cmd) and "[az_mono]" not in " ".join(cmd)
    assert "0:1" in cmd                                                     # piste audio copiée mappée
    both = profiles.compose_video(profiles.get_profile("video_mkv_original"), profiles.AUDIO_COPY)
    cmd = engine.build_command(both, Path("/in/a.mkv"), Path("/out/.a.part.mkv"), ffmpeg="ffmpeg",
                               encoders=frozenset(), probe=info)
    assert value(cmd, "-c:v") == "copy" and value(cmd, "-c:a") == "copy"
    assert "-vf" not in cmd and "-af" not in cmd and "-b:a" not in cmd
    assert engine.profile_unavailable_reason(both, frozenset()) is None
    # WebM, OGV et MPG n'acceptent qu'une petite liste de codecs audio : la copie passe en MKV.
    for pid, label in (("video_webm_av1", "AV1 (MKV)"), ("video_webm_vp9", "VP9 (MKV)"),
                       ("video_ogv_theora", "Theora (MKV)"), ("video_mpg_mpeg2", "MPEG-2 (MKV)")):
        restricted = profiles.compose_video(profiles.get_profile(pid), profiles.AUDIO_COPY)
        assert restricted.audio_copy and restricted.out_ext == ".mkv"
        assert restricted.sub_codec == "copy" and restricted.label == f"{label} + Original (copie)"
        cmd = engine.build_command(restricted, Path("/in/a.webm"), Path("/out/.a.part.mkv"),
                                   ffmpeg="ffmpeg", encoders=ALL_ENC, probe=info)
        assert value(cmd, "-c:a") == "copy" and value(cmd, "-c:v") != "copy"


def test_container_refusal_hint_wins_over_empty_output():
    webm = ("Could not find tag for codec aac in stream #1, codec not currently supported in container\n"
            "Could not write header for output file #0\nNothing was written into output file, because at "
            "least one of its streams received no packets.")
    assert engine.container_refusal(webm)
    hint = engine.failure_hint(webm) or ""
    assert "conteneur" in hint and "source vide" not in hint
    for text in ("Unsupported audio codec. Must be one of mp1, mp2, mp3, ac3.",
                 "Unsupported codec id in stream 1"):
        assert engine.container_refusal(text) and "conteneur" in (engine.failure_hint(text) or "")


def test_original_choices_are_not_passthrough_and_change_fingerprint():
    video = profiles.get_profile("video_mp4_h264")
    default = profiles.compose_video(video, profiles.get_profile("audio_aac"))
    copied = profiles.compose_video(video, profiles.AUDIO_COPY)
    assert advanced.settings_are_default(default)
    assert not advanced.settings_are_default(copied)
    assert engine.profile_fingerprint(default) == engine.profile_fingerprint(video)
    assert engine.profile_fingerprint(copied) != engine.profile_fingerprint(video)
    item = SourceItem(Path("/in/a.mp4"), None, "video", 10)
    assert not engine.is_passthrough(item, copied)
    original = profiles.compose_video(profiles.get_profile("video_mkv_original"), profiles.AUDIO_COPY)
    assert not engine.is_passthrough(item, original)
    by_kind = {k: profiles.default_profile(k) for k in profiles.KINDS}
    by_kind["video"] = copied
    jobs = engine.plan_jobs([item], by_kind, Path("/out"), ALL_ENC, check_disk=False,
                            mono_repair={engine.path_key(item.path)})
    assert not jobs[0].mono_repair and not jobs[0].passthrough
    assert all(p.id != "audio_copy" for p in profiles.profiles_for("audio"))
    assert profiles.get_profile("audio_copy") is profiles.AUDIO_COPY
    assert profiles.audio_fits(video, "audio_copy")


def test_passthrough_respects_changed_quality():
    """Un AVIF réglé sur un autre CRF doit être ré-encodé, pas recopié (CVT-06)."""
    avif = profiles.get_profile("image_avif")
    changed = replace(avif, crf=20)
    item = SourceItem(Path("/x/a.avif"), None, "image", 10)
    assert engine.plan_jobs([item], {"image": avif}, Path("/o"), ALL_ENC, check_disk=False)[0].passthrough
    assert not engine.plan_jobs([item], {"image": changed}, Path("/o"), ALL_ENC, check_disk=False)[0].passthrough
    # L'état initial suit la même règle : sans encodeur, le fichier est annoncé « Encodeur manquant ».
    assert engine.initial_state(item, changed, frozenset()) == engine.STATE_NO_ENCODER
    # Les threads ne changent pas le fichier : ils ne doivent pas forcer un ré-encodage.
    assert advanced.settings_are_default(replace(avif, threads=2))


def test_video_passthrough_only_with_opus_audio():
    by_kind = {k: profiles.default_profile(k) for k in profiles.KINDS}
    it = SourceItem(Path("/src/y.webm"), Path("/src"), "video", 10)
    assert engine.plan_jobs([it], by_kind, Path("/out"), ALL_ENC, check_disk=False)[0].passthrough
    vorbis = {**by_kind, "video": profiles.compose_video(profiles.get_profile("video_webm_av1"),
                                                         profiles.get_profile("audio_vorbis"))}
    assert not engine.plan_jobs([it], vorbis, Path("/out"), ALL_ENC, check_disk=False)[0].passthrough


@pytest.mark.parametrize("pid,codec,rate,ext", [
    ("audio_mp3", "libmp3lame", "192k", ".mp3"), ("audio_aac", "aac", "160k", ".m4a"),
    ("audio_opus", "libopus", "128k", ".opus"), ("audio_flac", "flac", None, ".flac"),
    ("audio_vorbis", "libvorbis", "160k", ".ogg"), ("audio_alac", "alac", None, ".m4a"),
    ("audio_wav", "pcm_s16le", None, ".wav"), ("audio_ac3", "ac3", "192k", ".ac3"),
    ("audio_mp2", "mp2", "192k", ".mp2"), ("audio_aiff", "pcm_s16be", None, ".aiff"),
    ("audio_pcm24", "pcm_s24le", None, ".wav")])
def test_audio(pid, codec, rate, ext):
    p, tmp, cmd = build(pid)
    assert "-vn" in cmd and value(cmd, "-c:a") == codec and value(cmd, "-map_metadata") == "0"
    assert (value(cmd, "-b:a") == rate) if rate else ("-b:a" not in cmd)
    assert tmp.name.startswith(".photo.") and tmp.name.endswith(".part" + ext)


def test_audio_bitrate_and_flac_level_follow_the_sliders():
    _, _, cmd = build("audio_mp3", overrides=advanced.Overrides(bitrate=256))
    assert value(cmd, "-b:a") == "256k"
    _, _, cmd = build("audio_flac")
    assert value(cmd, "-compression_level") == "5" and "-b:a" not in cmd
    _, _, cmd = build("audio_flac", overrides=advanced.Overrides(preset="12"))
    assert value(cmd, "-compression_level") == "12"
    _, _, cmd = build("audio_mp3")
    assert "-compression_level" not in cmd                       # réservé à FLAC


def test_every_profile_has_a_build():
    for p in profiles.PROFILES:
        if p.id == "image_heic" or p.file_copy:
            continue                                        # HEIC : Pillow ; copie : aucun FFmpeg
        cmd = engine.build_command(p, Path("a.src"), engine.part_path(Path("o") / ("a" + p.out_ext)), encoders=ALL_ENC)
        assert cmd[-1].endswith(p.out_ext) and "-map_metadata" in cmd


def test_image_and_audio_copy_profiles_keep_files_as_is(tmp_path, monkeypatch):
    """« Copie telle quelle » (Image, Audio) : fichier recopié sous son nom, sans encodeur ni sonde."""
    monkeypatch.setattr(engine.imaging, "raw_available", lambda: False)   # même un RAW passe sans rawpy
    copy_image = profiles.get_profile("image_copy")
    copy_audio = profiles.get_profile("audio_file_copy")
    assert copy_image.label == copy_audio.label == "Copie telle quelle"
    assert copy_image.file_copy and copy_audio.file_copy
    assert copy_image.out_ext == copy_audio.out_ext == ""
    assert (copy_image.kind, copy_audio.kind) == ("image", "audio")
    assert copy_image in profiles.IMAGE_CODECS and copy_audio in profiles.AUDIO_CODECS
    assert advanced.describe(copy_image) == "" and advanced.describe(copy_audio) == ""
    assert advanced.settings_are_default(copy_image) and advanced.settings_are_default(copy_audio)
    # Jamais proposés comme piste audio d'une vidéo (la copie de fichier sauterait la conversion vidéo).
    video = profiles.get_profile("video_mp4_h264")
    assert all(p.id != "audio_file_copy" for p in profiles.audio_codecs_for(video))
    assert not profiles.audio_fits(video, "audio_file_copy")
    assert not profiles.audio_fits(profiles.get_profile("video_mkv_h264"), "audio_file_copy")
    for kind, profile, name in (("image", copy_image, "photo.nef"), ("audio", copy_audio, "son.flac")):
        src = tmp_path / name
        src.write_bytes(b"x" * 10)
        item = SourceItem(src, tmp_path, kind, 10)
        assert engine.is_passthrough(item, profile)
        assert engine.is_passthrough(item, profile, strip_metadata=True)     # copie pure, même avec l'option
        assert engine.initial_state(item, profile, frozenset()) == engine.STATE_PENDING   # aucun encodeur requis
        assert engine.profile_unavailable_reason(profile, frozenset()) is None
        assert engine._estimate_output_size(item, profile) == 10
        assert engine._temp_estimate(item, profile) == 0
        assert not engine.guards_growth(profile)
        jobs = engine.plan_jobs([item], {kind: profile}, tmp_path / "out", frozenset(), check_disk=False)
        assert len(jobs) == 1 and jobs[0].passthrough and jobs[0].dest == tmp_path / "out" / name
        assert engine.profile_fingerprint(profile) != engine.profile_fingerprint(replace(profile, file_copy=False))


def test_videotoolbox_uses_bitrate_from_probe():
    from azimut.modules.convert.probe import MediaProbe
    p = profiles.get_profile("video_mp4_h264_videotoolbox")
    info = MediaProbe(width=1920, height=1080, fps=30.0)
    cmd = engine.build_command(p, Path("/in/a.mp4"), Path("/out/a.mp4"), encoders=ALL_ENC, probe=info)
    assert value(cmd, "-c:v") == "h264_videotoolbox"
    assert int(value(cmd, "-b:v")) > 1_000_000
    assert "-crf" not in cmd and "-q:v" not in cmd
    assert advanced.family(p) == "videotoolbox" and advanced.quality_range(p) == (0, 100)


def test_composed_video_keeps_passthrough_when_audio_is_default():
    """`compose_video` change le libellé : cela ne doit pas forcer un ré-encodage."""
    video = profiles.get_profile("video_webm_av1")
    composed = profiles.compose_video(video, profiles.get_profile("audio_opus"))
    assert composed.label != video.label
    assert advanced.settings_are_default(composed)
    item = SourceItem(Path("/x/a.webm"), None, "video", 10)
    assert engine.is_passthrough(item, composed)
    other = profiles.compose_video(video, profiles.get_profile("audio_vorbis"))
    assert not advanced.settings_are_default(other)


def test_videotoolbox_bitrate_scales_with_resolution():
    assert engine.videotoolbox_bitrate(65, 640, 480, 30) == engine.VT_MIN_BITRATE
    hd = engine.videotoolbox_bitrate(65, 1920, 1080, 30)
    uhd = engine.videotoolbox_bitrate(65, 3840, 2160, 30)
    assert 5_000_000 < hd < 7_000_000 and uhd > 20_000_000


def test_strip_metadata_removes_maps_and_creation_time():
    cmd = engine.build_command(profiles.get_profile("video_mp4_h264"), Path("/in/a.mp4"),
                               Path("/out/a.mp4"), encoders=ALL_ENC, strip_metadata=True,
                               creation_time="2020-09-13T12:26:40Z")
    assert value(cmd, "-map_metadata") == "-1" and "-metadata" not in cmd


def test_audio_maps_all_tracks_only_in_multi_track_containers():
    m4a = engine.build_command(profiles.get_profile("audio_aac"), Path("/in/a.mka"),
                               Path("/out/a.m4a"), encoders=ALL_ENC)
    mp3 = engine.build_command(profiles.get_profile("audio_mp3"), Path("/in/a.mka"),
                               Path("/out/a.mp3"), encoders=ALL_ENC)
    assert value(m4a, "-map") == "0:a" and value(mp3, "-map") == "0:a:0"


def test_audio_maps_only_decodable_track_indices():
    probe = MediaProbe(duration=1.0, audio_total=3, audio=[
        {"index": 1, "codec_name": "aac", "channels": 2},
        {"index": 4, "codec_name": "aac", "channels": 2}])
    m4a = engine.build_command(profiles.get_profile("audio_aac"), Path("/in/a.mka"),
                               Path("/out/a.m4a"), encoders=ALL_ENC, probe=probe)
    maps = [m4a[i + 1] for i, a in enumerate(m4a) if a == "-map"]
    assert maps == ["0:1", "0:4"]
    mp3 = engine.build_command(profiles.get_profile("audio_mp3"), Path("/in/a.mka"),
                               Path("/out/a.mp3"), encoders=ALL_ENC, probe=probe)
    assert value(mp3, "-map") == "0:1"


def test_strip_metadata_invalidates_the_manifest(tmp_path):
    src = tmp_path / "a.jpg"
    src.write_bytes(b"source")
    out = tmp_path / "out"
    out.mkdir()
    dest = out / "a.avif"
    dest.write_bytes(b"done")
    item = SourceItem(src, tmp_path, "image", src.stat().st_size)
    profile = profiles.get_profile("image_avif")
    job = engine.Job(0, item, profile)
    job.dest = dest
    rec = {"profile": engine.fingerprint_for(job), "source": str(src),
           "source_size": item.size, "source_mtime": item.mtime, "dest_size": dest.stat().st_size,
           "dest_mtime_ns": dest.stat().st_mtime_ns}
    manifest = {engine.manifest_key(dest, out): rec}
    profiles_by_kind = {"image": profile}
    kept = engine.plan_jobs([item], profiles_by_kind, out, check_disk=True, manifests={out: manifest})
    assert kept[0].state == engine.STATE_SKIPPED
    assert engine.fingerprint_for(job) != engine.fingerprint_for(job, strip_metadata=True)
    redone = engine.plan_jobs([item], profiles_by_kind, out, check_disk=True,
                              manifests={out: manifest}, strip_metadata=True)
    assert redone[0].state == engine.STATE_PENDING and redone[0].replace_existing


def test_path_key_folds_case_on_case_insensitive_systems():
    same = engine.path_key(Path("/x/Photo.JPG")) == engine.path_key(Path("/x/photo.jpg"))
    assert same == (sys.platform in ("darwin", "win32"))


def test_output_inside_source_detects_nested_output():
    item = SourceItem(Path("/src/Album/a.jpg"), Path("/src/Album"), "image", 1)
    assert engine.output_inside_source(Path("/src/Album/out"), [item]) == Path("/src/Album")
    assert engine.output_inside_source(Path("/src/Other"), [item]) is None


def test_output_inside_source_resolves_each_root_once(tmp_path, monkeypatch):
    root = tmp_path / "Album"
    root.mkdir()
    items = [SourceItem(root / f"a{i}.jpg", root, "image", 1) for i in range(1000)]
    calls: list[Path] = []
    real = engine._resolved_key

    def counting(path: Path) -> str:
        calls.append(path)
        return real(path)

    monkeypatch.setattr(engine, "_resolved_key", counting)
    assert engine.output_inside_source(tmp_path / "out", items) is None
    assert len(calls) == 2                                  # la sortie et la racine, une seule fois
    calls.clear()
    assert engine.output_inside_source(root / "out", items) == root
    assert len(calls) == 2


def test_publish_replacing_only_replaces_expected_size(tmp_path):
    from azimut.core.fsutil import publish_replacing
    part, dest = tmp_path / "part", tmp_path / "dest"
    part.write_bytes(b"new")
    dest.write_bytes(b"old")
    assert publish_replacing(part, dest, 3) == dest and dest.read_bytes() == b"new"
    part2 = tmp_path / "part2"
    part2.write_bytes(b"new2")
    out = publish_replacing(part2, dest, 999)
    assert out.name == "dest__1" and dest.read_bytes() == b"new"


def test_h264_video_lets_ffmpeg_choose_threads():
    from azimut.modules.convert.workers import ConvertWorker
    profs = {k: profiles.default_profile(k) for k in profiles.KINDS}
    profs["video"] = profiles.get_profile("video_mp4_h264")
    w = ConvertWorker([], profs, None, Path("ffmpeg"), Path("ffprobe"), ALL_ENC)
    assert w._profiles["video"].threads == 0


def test_metadata_copy_args_excludes_geometry_and_orientation():
    source, target = Path("/in/photo.heic"), Path("/out/photo.avif")
    args = engine.metadata_copy_args(source, target)
    # Les séparateurs suivent la plateforme : on compare au chemin rendu par pathlib.
    assert "-TagsFromFile" in args and args[args.index("-TagsFromFile") + 1] == str(source)
    assert "--Orientation" in args and "--ImageWidth" in args and "--ThumbnailImage" in args
    assert args[-1] == str(target)


def test_exiftool_args_never_receive_a_percent_source(tmp_path):
    """ExifTool développe %d, %f, %e dans -TagsFromFile : la source doit être un alias neutre."""
    source, target = tmp_path / "100%fun.jpg", tmp_path / "out.avif"
    source.write_bytes(b"x")
    with pytest.raises(ValueError):
        engine.metadata_copy_args(source, target)
    with pytest.raises(ValueError):
        engine.location_copy_args(source, target)
    alias, scratch = engine.neutral_input(source)
    try:
        for args in (engine.metadata_copy_args(alias, target), engine.location_copy_args(alias, target)):
            assert "%" not in args[args.index("-TagsFromFile") + 1]
    finally:
        engine.drop_neutral_input(scratch)


@pytest.mark.parametrize("pid", ["image_png", "image_jpeg"])
def test_image_commands_overwrite_a_single_file(pid):
    _, _, cmd = build(pid)
    assert value(cmd, "-update") == "1"


def test_location_copy_args_and_noop_detection():
    source, target = Path("/in/clip.mp4"), Path("/out/.clip.part.mp4")
    args = engine.location_copy_args(source, target)
    assert args[:5] == ["-overwrite_original", "-m", "-TagsFromFile", str(source), "-QuickTime:GPSCoordinates"]
    assert "-Keys:GPSCoordinates" in args and "-UserData:LocationInformation" in args
    assert args[-1] == str(target)
    assert engine.carries_location(target) and engine.carries_location("x.mov") and engine.carries_location("x.m4a")
    assert not engine.carries_location("x.mkv") and not engine.carries_location("x.webm")
    assert engine.location_unchanged("    0 image files updated\n    1 image files unchanged\n")
    assert not engine.location_unchanged("    1 image files updated\n")


def test_manifest_detects_changed_profile_and_allows_safe_replacement(tmp_path):
    src = tmp_path / "S"
    src.mkdir()
    (src / "a.jpg").write_bytes(b"source")
    item = engine.scan_inputs([str(src)]).items[0]
    job = engine.plan_jobs([item], BY_KIND, None, ALL_ENC)[0]
    assert job.dest is not None
    job.dest.parent.mkdir(parents=True)
    job.dest.write_bytes(b"old")
    base = job.dest.parent
    st = job.dest.stat()
    rec = {"profile": engine.profile_fingerprint(profiles.get_profile("image_jpeg")),
           "source_size": item.size, "source_mtime": item.mtime, "dest_size": 3,
           "dest_mtime_ns": st.st_mtime_ns}
    changed = engine.plan_jobs([item], BY_KIND, None, ALL_ENC,
                               manifests={base: {job.dest.name: rec}})[0]
    assert changed.state == engine.STATE_PENDING and changed.replace_existing
    assert changed.replace_size == 3
    rec["profile"] = engine.profile_fingerprint(job.profile)
    same = engine.plan_jobs([item], BY_KIND, None, ALL_ENC,
                            manifests={base: {job.dest.name: rec}})[0]
    assert same.state == engine.STATE_SKIPPED


def test_manifest_replace_requires_same_destination_mtime(tmp_path):
    """Retoucher une sortie sans changer sa taille doit empêcher son remplacement."""
    src = tmp_path / "S"; src.mkdir()
    (src / "a.jpg").write_bytes(b"source")
    item = engine.scan_inputs([str(src)]).items[0]
    job = engine.plan_jobs([item], BY_KIND, None, ALL_ENC)[0]
    assert job.dest is not None
    job.dest.parent.mkdir(parents=True)
    job.dest.write_bytes(b"old")
    base = job.dest.parent
    st = job.dest.stat()
    rec = {"profile": "autre-profil", "source_size": item.size, "source_mtime": item.mtime,
           "dest_size": 3, "dest_mtime_ns": st.st_mtime_ns + 1_000_000}
    changed = engine.plan_jobs([item], BY_KIND, None, ALL_ENC,
                               manifests={base: {job.dest.name: rec}})[0]
    assert changed.state == engine.STATE_PENDING and not changed.replace_existing
    assert changed.dest is not None and changed.dest != job.dest and changed.dest.name == "a__1.avif"

    rec["dest_mtime_ns"] = st.st_mtime_ns
    allowed = engine.plan_jobs([item], BY_KIND, None, ALL_ENC,
                               manifests={base: {job.dest.name: rec}})[0]
    assert allowed.state == engine.STATE_PENDING and allowed.replace_existing
    assert allowed.replace_size == 3


def test_manifest_infinite_dest_size_is_ignored(tmp_path):
    """Un manifeste forgé avec 1e999 ne doit pas interrompre la planification du lot."""
    src = tmp_path / "S"; src.mkdir()
    (src / "a.jpg").write_bytes(b"source")
    item = engine.scan_inputs([str(src)]).items[0]
    job = engine.plan_jobs([item], BY_KIND, None, ALL_ENC)[0]
    assert job.dest is not None
    job.dest.parent.mkdir(parents=True)
    job.dest.write_bytes(b"old")
    base = job.dest.parent
    rec = {"profile": "x", "source_size": item.size, "source_mtime": item.mtime,
           "dest_size": float("inf")}
    planned = engine.plan_jobs([item], BY_KIND, None, ALL_ENC,
                               manifests={base: {job.dest.name: rec}})[0]
    assert planned.state == engine.STATE_PENDING and not planned.replace_existing
    assert planned.dest is not None and planned.dest.name == "a__1.avif"

    rec = {"profile": "x", "source_size": item.size, "source_mtime": item.mtime,
           "dest_size": json.loads("1e999")}
    planned = engine.plan_jobs([item], BY_KIND, None, ALL_ENC,
                               manifests={base: {job.dest.name: rec}})[0]
    assert planned.state == engine.STATE_PENDING and not planned.replace_existing
    assert planned.dest is not None and planned.dest.name == "a__1.avif"

    rec = {"profile": "x", "source_size": item.size, "source_mtime": 10**400, "dest_size": 3}
    planned = engine.plan_jobs([item], BY_KIND, None, ALL_ENC,
                               manifests={base: {job.dest.name: rec}})[0]
    assert planned.state == engine.STATE_PENDING and not planned.replace_existing
    assert planned.dest is not None and planned.dest.name == "a__1.avif"


def test_old_video_outputs_are_redone_for_deinterlacing(tmp_path):
    """Une vidéo produite avant le correctif ne doit pas rester « Déjà converti » : elle garde ses hachures."""
    src = tmp_path / "S"; src.mkdir()
    (src / "a.vro").write_bytes(b"source")
    auto = engine.scan_inputs([str(src)]).items[0]
    by_kind = {**BY_KIND, "video": profiles.get_profile("video_webm_av1")}
    job = engine.plan_jobs([auto], by_kind, None, ALL_ENC)[0]
    job.dest.parent.mkdir(parents=True, exist_ok=True)
    job.dest.write_bytes(b"old")
    base = job.dest.parent
    before = {"profile": engine.fingerprint_for(job, deinterlace=False),
              "source_size": auto.size, "source_mtime": auto.mtime, "dest_size": 3,
              "dest_mtime_ns": job.dest.stat().st_mtime_ns}
    again = engine.plan_jobs([auto], by_kind, None, ALL_ENC,
                             manifests={base: {job.dest.name: before}})[0]
    assert again.state == engine.STATE_PENDING and again.replace_existing

    # Contrôle : la sortie d'un .mp4 progressif reste « Déjà converti » (pas de réencodage en masse).
    (src / "b.mp4").write_bytes(b"source")
    progressif = [i for i in engine.scan_inputs([str(src)]).items if i.path.name == "b.mp4"][0]
    job_b = engine.plan_jobs([progressif], by_kind, None, ALL_ENC)[0]
    job_b.dest.write_bytes(b"old")
    rec_b = {"profile": engine.fingerprint_for(job_b, deinterlace=False), "source_size": progressif.size,
             "source_mtime": progressif.mtime, "dest_size": 3,
             "dest_mtime_ns": job_b.dest.stat().st_mtime_ns}
    stayed = engine.plan_jobs([progressif], by_kind, None, ALL_ENC,
                              manifests={base: {job_b.dest.name: rec_b}})[0]
    assert stayed.state == engine.STATE_SKIPPED


def test_part_path():
    part = engine.part_path(Path("/o/x.avif"))
    assert part.parent == Path("/o") and part.suffix == ".avif"
    assert part.name.startswith(".x.") and part.name.endswith(".part.avif")
    assert engine.part_path(Path("/o/x.avif")) != part          # nom imprévisible (AZ-010)
    assert engine.part_path(Path("/o/a.b.webm")).name.endswith(".part.webm")


def test_every_ffmpeg_command_has_protocol_whitelist():
    """Aucune commande ne doit ouvrir un média sans liste blanche de protocoles (AZ-004)."""
    for p in profiles.PROFILES:
        if p.id == "image_heic" or p.file_copy:
            continue                                        # copie : aucun FFmpeg à lancer
        cmd = engine.build_command(p, Path("/in/a.mp4"), Path("/out/a" + p.out_ext), encoders=ALL_ENC)
        assert "-protocol_whitelist" in cmd
        assert cmd.index("-protocol_whitelist") < cmd.index("-i")
        assert cmd[cmd.index("-i") + 1].startswith("file:")
    probe = engine.build_probe_command("ffprobe", Path("/in/a.mp4"))
    assert "-protocol_whitelist" in probe and probe[-1].startswith("file:")


# ── Chemins de sortie ───────────────────────────────────────────────────────
def test_output_mapping_keeps_tree(tmp_path):
    src = tmp_path / "Photos"
    (src / "a" / "b").mkdir(parents=True)
    (src / "top.png").write_bytes(b"1")
    (src / "a" / "b" / "x.jpg").write_bytes(b"22")
    res = engine.scan_inputs([str(src)], recursive=True)
    jobs = {j.item.path.name: j for j in engine.plan_jobs(res.items, BY_KIND, None, ALL_ENC)}
    out = tmp_path / "Photos_Converted"
    assert jobs["x.jpg"].dest == out / "a" / "b" / "x.avif"
    assert jobs["top.png"].dest == out / "top.avif"
    assert engine.default_output_dir(src) == out


def test_explicit_output_and_isolated_file(tmp_path):
    (tmp_path / "A").mkdir(); (tmp_path / "B").mkdir()
    (tmp_path / "A" / "f.jpg").write_bytes(b"1"); (tmp_path / "B" / "g.jpg").write_bytes(b"1")
    solo = tmp_path / "solo.png"; solo.write_bytes(b"1")
    out = tmp_path / "out"
    res = engine.scan_inputs([str(tmp_path / "A"), str(tmp_path / "B"), str(solo)])
    d = {j.item.path.name: j.dest for j in engine.plan_jobs(res.items, BY_KIND, out, ALL_ENC)}
    assert d == {"f.jpg": out / "A" / "f.avif", "g.jpg": out / "B" / "g.avif", "solo.png": out / "solo.avif"}
    only = engine.scan_inputs([str(solo)]).items
    job = engine.plan_jobs(only, BY_KIND, None, ALL_ENC)[0]
    assert job.dest is None and job.state == engine.STATE_PENDING


def test_collision_unique_naming_and_rerun(tmp_path):
    src = tmp_path / "S"; src.mkdir()
    (src / "a.jpg").write_bytes(b"1"); (src / "a.png").write_bytes(b"2")
    items = engine.scan_inputs([str(src)]).items
    out = tmp_path / "S_Converted"
    jobs = {j.item.path.name: j for j in engine.plan_jobs(items, BY_KIND, None, ALL_ENC)}
    assert jobs["a.jpg"].dest == out / "a.avif" and jobs["a.png"].dest == out / "a__1.avif"
    out.mkdir()
    (out / "a.avif").write_bytes(b"x")
    assert unique_path(out / "a.avif").name == "a__1.avif"          # même schéma que unique_path
    (out / "a__1.avif").write_bytes(b"x")
    again = engine.plan_jobs(items, BY_KIND, None, ALL_ENC)
    # Sorties sans manifeste : inconnues, jamais « Déjà converti » ni écrasées ; noms libres suivants.
    assert [j.state for j in again] == [engine.STATE_PENDING, engine.STATE_PENDING]
    assert [j.dest.name for j in again] == ["a__2.avif", "a__3.avif"]
    assert (out / "a.avif").read_bytes() == b"x" and (out / "a__1.avif").read_bytes() == b"x"
    # Avec les manifestes correspondants, le passage suivant reconnaît ses propres sorties.
    manifests = {}
    for job in again:
        rec = {"profile": engine.fingerprint_for(job), "source": str(job.item.path),
               "source_size": job.item.size, "source_mtime": job.item.mtime, "dest_size": 1}
        manifests.setdefault(out, {})[job.dest.name] = rec
        job.dest.write_bytes(b"y")
    skipped = engine.plan_jobs(items, BY_KIND, None, ALL_ENC, manifests=manifests)
    assert [j.state for j in skipped] == [engine.STATE_SKIPPED, engine.STATE_SKIPPED]
    assert [j.dest.name for j in skipped] == ["a__2.avif", "a__3.avif"]


def test_source_copy_counts_as_done(tmp_path):
    src = tmp_path / "S"; src.mkdir()
    (src / "top.png").write_bytes(b"12345")
    out = tmp_path / "S_Converted"; out.mkdir()
    (out / "top.png").write_bytes(b"abcde")                          # copie conservée au passage précédent
    items = engine.scan_inputs([str(src)]).items
    # Sans manifeste, une copie homonyme inconnue n'est jamais prise pour « fait ».
    pending = engine.plan_jobs(items, BY_KIND, None, ALL_ENC)[0]
    assert pending.state == engine.STATE_PENDING and not pending.final
    rec = {"profile": engine.fingerprint_for(pending), "source": str(items[0].path),
           "source_size": items[0].size, "source_mtime": items[0].mtime, "dest_size": 5}
    done = engine.plan_jobs(items, BY_KIND, None, ALL_ENC,
                            manifests={out: {"top.png": rec}})[0]
    assert done.state == engine.STATE_SKIPPED and done.final == out / "top.png"


def test_scan_inputs_options(tmp_path):
    d = tmp_path / "D"; (d / "sub").mkdir(parents=True)
    (d / "a.jpg").write_bytes(b"1"); (d / "sub" / "b.mp3").write_bytes(b"1")
    (d / ".hidden.jpg").write_bytes(b"1"); (d / "notes.txt").write_text("x")
    rec = engine.scan_inputs([str(d)], recursive=True)
    assert sorted(i.path.name for i in rec.items) == ["a.jpg", "b.mp3"]
    assert {i.kind for i in rec.items} == {"image", "audio"}
    assert [i.path.name for i in engine.scan_inputs([str(d)], recursive=False).items] == ["a.jpg"]
    res = engine.scan_inputs([str(d / "notes.txt"), str(d / "a.jpg"), str(d)])
    assert len(res.ignored) == 1 and "notes.txt" in res.ignored[0] and len(res.items) == 2   # dédoublonné


def test_scan_inputs_matches_iter_files_sizes_with_links_and_duplicates(tmp_path):
    d = tmp_path / "D"
    (d / "sub").mkdir(parents=True)
    (d / "a.jpg").write_bytes(b"12")
    (d / "sub" / "b.png").write_bytes(b"123")
    (d / ".hidden.jpg").write_bytes(b"x")
    link = d / "lien.jpg"
    try:
        link.symlink_to(d / "a.jpg")
    except OSError:
        linked = False
    else:
        linked = True
    res = engine.scan_inputs([str(d), str(d / "a.jpg"), str(d)])
    sizes: dict[Path, int | None] = {}
    walked = list(engine.iter_files(d, recursive=True, extensions=profiles.ALL_EXTS, sizes=sizes))
    assert set(sizes) == set(walked)
    assert sizes == {path: path.stat().st_size for path in walked}
    assert {item.path for item in res.items} == set(walked)
    assert {item.path: item.size for item in res.items} == sizes
    if linked:
        assert link not in set(walked) and all(item.path != link for item in res.items)


# ── États ───────────────────────────────────────────────────────────────────
def test_missing_encoder_state():
    enc = ALL_ENC - {"libsvtav1", "libaom-av1"}
    it = SourceItem(Path("/x/a.jpg"), None, "image", 10)
    job = engine.plan_jobs([it], BY_KIND, Path("/o"), enc)[0]
    assert job.state == engine.STATE_NO_ENCODER and "libsvtav1 ou libaom-av1" in job.message
    webp = engine.plan_jobs([it], {**BY_KIND, "image": profiles.get_profile("image_webp")}, Path("/o"), enc)[0]
    assert webp.state == engine.STATE_PENDING
    with pytest.raises(engine.EncoderMissingError):
        engine.build_command(BY_KIND["image"], Path("a.jpg"), Path("o.avif"), encoders=enc)


def test_unsupported_raw_and_failure_classification(monkeypatch):
    from azimut.modules.convert import imaging
    monkeypatch.setattr(imaging, "raw_available", lambda: False)
    it = SourceItem(Path("/x/DSC.NEF"), None, "image", 10)
    assert engine.plan_jobs([it], BY_KIND, Path("/o"), ALL_ENC)[0].state == engine.STATE_UNSUPPORTED
    assert engine.classify_failure("Invalid data found when processing input", ".jpg") == engine.STATE_UNSUPPORTED
    assert engine.classify_failure("anything", ".HEIC") == engine.STATE_UNSUPPORTED
    assert engine.classify_failure("Unknown encoder 'libsvtav1'", ".jpg") == engine.STATE_NO_ENCODER
    assert engine.classify_failure("Conversion failed!", ".mp4") == engine.STATE_ERROR


# ── Encodeurs matériels ─────────────────────────────────────────────────────
def test_hardware_backends_lists_only_available_encoders(monkeypatch):
    monkeypatch.setattr(engine, "find_vaapi_device", lambda: "/dev/dri/renderD128")
    enc = {"h264_nvenc", "hevc_nvenc", "h264_qsv", "hevc_qsv", "h264_vaapi", "libx264"}
    assert engine.hardware_backends(enc) == [
        ("nvenc", ["H.264", "H.265"]), ("qsv", ["H.264", "H.265"]), ("vaapi", ["H.264"])]
    monkeypatch.setattr(engine, "find_vaapi_device", lambda: None)
    assert [backend for backend, _codecs in engine.hardware_backends(enc)] == ["nvenc", "qsv"]
    assert engine.hardware_backends(frozenset()) == [] and engine.hardware_backends(None) == []


def test_hardware_backends_reports_av1_when_exposed(monkeypatch):
    monkeypatch.setattr(engine, "find_vaapi_device", lambda: None)
    assert engine.hardware_backends({"av1_nvenc"}) == [("nvenc", ["AV1"])]
    assert engine.hardware_backends({"av1_qsv", "av1_vaapi"}) == [("qsv", ["AV1"])]
    assert engine.hardware_backends({"h264_amf", "hevc_amf"}) == [("amf", ["H.264", "H.265"])]


def test_fingerprint_ignores_display_only_flags():
    from dataclasses import replace
    profile = profiles.get_profile("video_mp4_av1")
    tagged = replace(profile, only_if_encoder=True)
    assert engine.profile_fingerprint(tagged) == engine.profile_fingerprint(profile)
    assert engine.profile_fingerprint(profile) != engine.profile_fingerprint(
        replace(profile, crf=(profile.crf or 0) + 1))


def test_av1_hardware_profiles_only_when_exposed():
    nvenc = profiles.get_profile("video_mp4_av1_nvenc")
    assert nvenc.only_if_encoder and advanced.family(nvenc) == "av1"
    assert "av1_nvenc" in nvenc.video_encoders
    assert not profiles.get_profile("video_mp4_av1").only_if_encoder


def test_hardware_probe_command_really_encodes_a_frame(monkeypatch):
    cmd = engine.build_hardware_probe_command("ffmpeg", "h264_nvenc")
    assert cmd[0] == "ffmpeg" and "lavfi" in cmd and "h264_nvenc" in cmd
    assert cmd[-2:] == ["null", "-"] and "hwupload" not in cmd      # aucun fichier, aucune conversion GPU requise
    qsv = engine.build_hardware_probe_command("ffmpeg", "hevc_qsv")
    assert "qsv=hw" in qsv and "format=nv12,hwupload=extra_hw_frames=64" in qsv
    monkeypatch.setattr(engine, "find_vaapi_device", lambda: "/dev/dri/renderD128")
    vaapi = engine.build_hardware_probe_command("ffmpeg", "h264_vaapi")
    assert "/dev/dri/renderD128" in vaapi and "format=nv12,hwupload" in vaapi
    amf = engine.build_hardware_probe_command("ffmpeg", "hevc_amf")
    assert "hevc_amf" in amf and "hwupload" not in amf and "-f" in amf
    assert {"h264_amf", "hevc_amf"} <= set(engine.HARDWARE_PROBE_ENCODERS)


def test_driver_failure_marks_profile_unavailable_before_start():
    profile = profiles.get_profile("video_mp4_h265_nvenc")
    encoders = {"h264_nvenc", "hevc_nvenc", "libx264", "aac"}
    assert engine.profile_unavailable_reason(profile, encoders) is None
    assert engine.profile_unavailable_reason(profile, encoders, {"hevc_nvenc"}) == \
        "pilote ou GPU ne répond pas"
    message = engine.missing_encoder_message(profile, encoders, {"hevc_nvenc"}) or ""
    assert "pilote graphique ou le GPU ne répond pas" in message and "hevc_nvenc" in message
    item = SourceItem(Path("film.mkv"), None, "video", 10)
    assert engine.initial_state(item, profile, encoders, {"hevc_nvenc"}) == engine.STATE_NO_ENCODER
    assert engine.initial_state(item, profile, encoders, {"h264_nvenc"}) == engine.STATE_PENDING


# ── Encodeurs ───────────────────────────────────────────────────────────────
def test_parse_encoders():
    enc = engine.parse_encoders(ENCODERS_TEXT)
    assert {"libsvtav1", "libaom-av1", "libx264", "mjpeg", "libwebp", "libopus", "flac", "aac"} <= enc
    assert "=" not in enc and "Encoders:" not in enc
    assert engine.pick_encoder(profiles.AV1_ENCODERS, enc) == "libsvtav1"
    sans = engine.parse_encoders("\n".join(l for l in ENCODERS_TEXT.splitlines() if "libsvtav1" not in l))
    assert engine.pick_encoder(profiles.AV1_ENCODERS, sans) == "libaom-av1"
    none = engine.parse_encoders("\n".join(l for l in ENCODERS_TEXT.splitlines() if "av1" not in l))
    with pytest.raises(engine.EncoderMissingError):
        engine.pick_encoder(profiles.AV1_ENCODERS, none)
    assert engine.pick_encoder(profiles.AV1_ENCODERS, None) == "libsvtav1"


# ── Progression, durée, anti-grossissement ──────────────────────────────────
def test_progress_parsing():
    assert engine.parse_progress_line("out_time_ms=5000000", 10.0) == 50
    assert engine.parse_progress_line("out_time_us=2500000\n", 10.0) == 25
    assert engine.parse_progress_line("out_time_ms=99000000", 10.0) == 99
    assert engine.parse_progress_line("out_time_ms=N/A", 10.0) is None
    assert engine.parse_progress_line("out_time_ms=-9223372036854775807", 10.0) is None
    assert engine.parse_progress_line("out_time_ms=5000000", None) is None
    assert engine.parse_progress_line("frame=12", 10.0) is None
    assert engine.parse_progress_line("progress=end", None) == 100


def test_duration_and_probe_command():
    assert engine.parse_duration("12.480000\n") == 12.48
    assert engine.parse_duration("N/A\n") is None and engine.parse_duration("") is None
    cmd = engine.build_probe_command("ffprobe", Path("v.mp4"))
    assert cmd[0] == "ffprobe" and "format=duration" in cmd
    assert cmd[cmd.index("-i") if "-i" in cmd else -1] in (cmd[-1],), cmd
    assert cmd[-1].startswith("file:") and cmd[-1].endswith("v.mp4")
    assert cmd[cmd.index("-protocol_whitelist") + 1] == "file"


def test_growth_guard():
    assert engine.grew(100, 101) and not engine.grew(100, 100) and not engine.grew(100, 40)
    assert not engine.grew(0, 10)
    # Les formats sans perte et ProRes grossissent presque toujours : le garde les annulerait.
    lossless = {"image_png", "image_tiff", "image_bmp", "image_qoi", "image_jp2", "video_mov_prores"}
    assert all(p.guard_growth for p in profiles.PROFILES
               if p.kind in ("image", "video") and p.id not in lossless and not p.video_copy
               and not p.file_copy)
    assert not any(p.guard_growth for p in profiles.PROFILES if p.id in lossless)
    copy_ids = {p.id for p in profiles.PROFILES if p.file_copy}
    assert copy_ids == {"image_copy", "audio_file_copy"}          # fichier recopié : ni perte ni gain à garder
    assert not any(p.guard_growth for p in profiles.PROFILES if p.file_copy)
    originals = {p.id for p in profiles.VIDEO_CODECS if p.video_copy}
    assert originals == {"video_mkv_original", "video_mp4_original", "video_mov_original", "video_webm_original"}
    assert not any(p.guard_growth for p in profiles.VIDEO_CODECS if p.video_copy)
    assert not any(p.guard_growth for p in profiles.PROFILES if p.kind == "audio")
    # JPEG XL à distance 0 : sans perte, donc exempté même si le profil garde le garde par défaut.
    jxl = profiles.get_profile("image_jxl")
    assert engine.guards_growth(jxl)
    assert not engine.guards_growth(replace(jxl, quality=0))
    assert not engine.guards_growth(profiles.get_profile("image_png"))


# ── Import léger ────────────────────────────────────────────────────────────
def test_module_import_is_light():
    root = Path(__file__).resolve().parents[2]
    code = ("import sys; from azimut.modules.convert import MODULE; "
            "assert MODULE.id == 'convert' and MODULE.requires == ('ffmpeg', 'ffprobe'); "
            "assert 'PySide6.QtWidgets' not in sys.modules")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True,
                       env={**os.environ, "PYTHONPATH": str(root)})
    assert r.returncode == 0, r.stderr


# ── Performance de la planification (R4) ────────────────────────────────────
def test_plan_jobs_caches_resolve_per_base_and_parent(tmp_path, monkeypatch):
    src = tmp_path / "S"
    (src / "sub").mkdir(parents=True)
    for i in range(4):
        (src / f"top{i}.jpg").write_bytes(b"1")
        (src / "sub" / f"deep{i}.jpg").write_bytes(b"1")
    items = engine.scan_inputs([src]).items
    out = tmp_path / "out"
    calls: list[Path] = []
    real_resolve = Path.resolve

    def counting(self, *args, **kwargs):
        calls.append(self)
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", counting)
    jobs = engine.plan_jobs(items, {"image": profiles.get_profile("image_avif")}, out, ALL_ENC)
    bases = {job.output_base for job in jobs}
    parents = {job.dest.parent for job in jobs}
    assert all(job.state == engine.STATE_PENDING for job in jobs)
    assert {job.dest for job in jobs} == {
        *(out / f"top{i}.avif" for i in range(4)),
        *(out / "sub" / f"deep{i}.avif" for i in range(4)),
    }
    assert len(calls) <= len(bases) + len(parents)


def test_plan_jobs_rejects_output_subfolder_linked_outside(tmp_path):
    src = tmp_path / "S"
    (src / "sub").mkdir(parents=True)
    (src / "sub" / "a.jpg").write_bytes(b"1")
    out = tmp_path / "out"
    out.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (out / "sub").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("liens symboliques indisponibles")
    items = engine.scan_inputs([src]).items
    job = engine.plan_jobs(items, {"image": profiles.get_profile("image_avif")}, out, ALL_ENC)[0]
    assert job.state == engine.STATE_ERROR and job.dest is None
    assert "lien symbolique" in job.message


def test_collisions_resolve_names_linearly(tmp_path, monkeypatch):
    calls = 0
    real_numbered = engine.numbered_path

    def counting(dest, index):
        nonlocal calls
        calls += 1
        return real_numbered(dest, index)

    monkeypatch.setattr(engine, "numbered_path", counting)
    items = [SourceItem(tmp_path / "src" / str(i) / "photo.jpg", None, "image", 10)
             for i in range(1000)]
    out = tmp_path / "out"
    jobs = engine.plan_jobs(items, {"image": profiles.get_profile("image_avif")}, out, ALL_ENC)
    assert all(job.state == engine.STATE_PENDING and job.dest is not None for job in jobs)
    assert len({job.dest for job in jobs}) == 1000
    desired = out / "photo.avif"
    expected = {desired} | {real_numbered(desired, i) for i in range(1, 1000)}
    assert {job.dest for job in jobs} == expected
    assert calls <= 1100


def test_collisions_with_foreign_and_done_outputs_match_naive_order(tmp_path):
    profile = profiles.get_profile("image_avif")
    src = tmp_path / "in"
    out = tmp_path / "out"
    out.mkdir()
    items: list[SourceItem] = []
    for i in range(6):
        path = src / str(i) / "photo.jpg"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"source")
        items.append(SourceItem(path, None, "image", path.stat().st_size))
    order = sorted(range(len(items)), key=lambda k: str(items[k].path).lower())
    foreign = out / "photo__1.avif"
    foreign.write_bytes(b"foreign")
    done_job_index = order[-1]
    done_item = items[done_job_index]
    done_path = out / "photo__4.avif"
    done_path.write_bytes(b"out")
    rec = {"profile": engine.fingerprint_for(Job(0, done_item, profile)),
           "source": str(done_item.path), "source_size": done_item.size,
           "source_mtime": done_item.mtime, "dest_size": 3,
           "dest_mtime_ns": done_path.stat().st_mtime_ns}
    manifests = {out: {"photo__4.avif": rec}}
    taken = {engine.path_key(item.path) for item in items}
    desired = out / "photo.avif"
    expected: dict[int, tuple[Path, str]] = {}
    for n in order:
        job = Job(n, items[n], profile)
        for attempt in range(1, 100_000):
            cand = desired if attempt == 1 else engine.numbered_path(desired, attempt - 1)
            if engine.path_key(cand) in taken:
                continue
            status, _size = engine._classify_existing(job, out, manifests[out], cand,
                                                      deinterlace=True, strip_metadata=False)
            if status == "blocked":
                continue
            taken.add(engine.path_key(cand))
            expected[n] = (cand, status)
            break
    jobs = engine.plan_jobs(items, {"image": profile}, out, ALL_ENC, manifests=manifests)
    for job in jobs:
        dest, status = expected[job.index]
        assert job.dest == dest
        if status == "done":
            assert job.state == engine.STATE_SKIPPED and job.final == dest
        else:
            assert job.state == engine.STATE_PENDING
    assert foreign.read_bytes() == b"foreign" and done_path.read_bytes() == b"out"
    assert not any(job.replace_existing for job in jobs)


def test_manifest_source_stat_failure_is_error_without_new_dest(tmp_path, monkeypatch):
    src = tmp_path / "src" / "a.jpg"
    src.parent.mkdir()
    src.write_bytes(b"source")
    out = tmp_path / "out"
    out.mkdir()
    dest = out / "a.avif"
    dest.write_bytes(b"out")
    profile = profiles.get_profile("image_avif")
    item = SourceItem(src, None, "image", src.stat().st_size)
    rec = {"profile": engine.fingerprint_for(Job(0, item, profile)),
           "source": str(src), "source_size": item.size, "source_mtime": src.stat().st_mtime,
           "dest_size": 3, "dest_mtime_ns": dest.stat().st_mtime_ns}
    real_stat = Path.stat

    def failing(self, *args, **kwargs):
        if self == src:
            raise OSError("partage momentanément indisponible")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", failing)
    job = engine.plan_jobs([item], {"image": profile}, out, ALL_ENC,
                           manifests={out: {"a.avif": rec}})[0]
    assert job.state == engine.STATE_ERROR
    assert job.dest is None and job.final is None and not job.replace_existing
    assert "illisible" in job.message.lower()


def test_plan_jobs_skips_lstat_under_absent_output_parent(tmp_path, monkeypatch):
    src = tmp_path / "S"
    src.mkdir()
    items = []
    for i in range(10):
        path = src / f"img{i}.jpg"
        path.write_bytes(b"1")
        items.append(SourceItem(path, src, "image", 1))
    out = tmp_path / "absent_out"
    lstat_paths: list[Path] = []
    real_lstat = Path.lstat

    def counting(self, *args, **kwargs):
        if self == out or out in self.parents:
            lstat_paths.append(self)
        return real_lstat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", counting)
    jobs = engine.plan_jobs(items, {"image": profiles.get_profile("image_avif")}, out, ALL_ENC)
    assert all(job.state == engine.STATE_PENDING for job in jobs)
    assert {job.dest.name for job in jobs} == {f"img{i}.avif" for i in range(10)}
    assert lstat_paths == []


def test_plan_jobs_honors_cancel_and_returns_empty(tmp_path):
    items = [SourceItem(tmp_path / "src" / f"{i:05d}" / "a.jpg", None, "image", 10)
             for i in range(200)]
    out = tmp_path / "out"
    profile = profiles.get_profile("image_avif")
    seen = 0

    def cancel():
        nonlocal seen
        seen += 1
        return seen > 3

    started = time.monotonic()
    assert engine.plan_jobs(items, {"image": profile}, out, ALL_ENC, cancel=cancel) == []
    assert time.monotonic() - started < 0.1
    assert engine.plan_jobs(items, {"image": profile}, out, ALL_ENC, cancel=lambda: True) == []


def test_plan_jobs_caches_profile_checks_per_plan(tmp_path, monkeypatch):
    profile = profiles.get_profile("video_mp4_h264_vaapi")
    vaapi_calls = 0

    def find_device():
        nonlocal vaapi_calls
        vaapi_calls += 1
        return "/dev/dri/renderD128"

    monkeypatch.setattr(engine, "find_vaapi_device", find_device)
    items = [SourceItem(tmp_path / "src" / f"img{i}.mp4", None, "video", 10) for i in range(20)]
    out = tmp_path / "out"
    jobs = engine.plan_jobs(items, {"video": profile}, out, ALL_ENC)
    assert all(job.state == engine.STATE_PENDING for job in jobs)
    assert vaapi_calls == 1


def test_plan_jobs_caches_fingerprints_for_done_outputs(tmp_path, monkeypatch):
    profile = profiles.get_profile("image_avif")
    src = tmp_path / "src"
    src.mkdir()
    out = tmp_path / "out"
    out.mkdir()
    items: list[SourceItem] = []
    manifests: dict[Path, dict] = {out: {}}
    for i in range(10):
        source = src / f"img{i}.jpg"
        source.write_bytes(b"source")
        item = SourceItem(source, None, "image", source.stat().st_size)
        items.append(item)
        dest = out / f"img{i}.avif"
        dest.write_bytes(b"output")
        rec = {"profile": engine.fingerprint_for(Job(0, item, profile)),
               "source": str(source), "source_size": item.size, "source_mtime": source.stat().st_mtime,
               "dest_size": 6, "dest_mtime_ns": dest.stat().st_mtime_ns}
        manifests[out][dest.name] = rec
    calls = 0
    real_fingerprint = engine.profile_fingerprint

    def counting(profile_arg, *, deinterlace=False):
        nonlocal calls
        calls += 1
        return real_fingerprint(profile_arg, deinterlace=deinterlace)

    monkeypatch.setattr(engine, "profile_fingerprint", counting)
    jobs = engine.plan_jobs(items, {"image": profile}, out, ALL_ENC, manifests=manifests)
    assert all(job.state == engine.STATE_SKIPPED for job in jobs)
    assert calls == 1
