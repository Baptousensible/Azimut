"""Réglages de qualité d'Azimut Convert : CRF, preset, qualité, débit audio, threads, parallélisme."""
from __future__ import annotations

import os
import random
from datetime import datetime

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path

import pytest

from azimut.modules.convert import advanced, engine, profiles
from azimut.modules.convert.advanced import Overrides, apply_overrides

ALL_ENC = frozenset({"libsvtav1", "libaom-av1", "libx264", "mjpeg", "libwebp",
                     "h264_nvenc", "hevc_nvenc", "h264_qsv", "hevc_qsv", "h264_vaapi", "hevc_vaapi",
                     "h264_amf", "hevc_amf",
                     "libmp3lame", "aac", "libopus", "flac", "pcm_s16be", "pcm_s24le"})


@pytest.fixture(autouse=True)
def _dispose_convert_windows():
    """Détruit les fenêtres Convert après chaque test.

    Les widgets se connectent au ThemeManager, un singleton : une fenêtre seulement
    fermée reste retenue et les tests de thème suivants restylent des fenêtres fantômes.
    """
    yield
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtWidgets import QApplication

    from azimut.modules.convert.window import ConvertWindow

    app = QApplication.instance()
    if app is None:
        return
    for widget in app.topLevelWidgets():
        if isinstance(widget, ConvertWindow):
            widget.close()
            widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


def _forbid_memory_wait(monkeypatch):
    """Échoue vite si la garde mémoire s'active alors que la case est décochée."""
    from azimut.core.workers import BaseWorker

    def forbid(_self):
        raise AssertionError("La garde mémoire ne doit pas être appelée quand l'option est désactivée.")

    monkeypatch.setattr(BaseWorker, "wait_for_memory", forbid)


def _wait_until_idle(win, timeout=180.0):
    """Attend la fin du worker en traitant les événements Qt ; échoue avec le journal."""
    import time

    from PySide6.QtTest import QTest

    deadline = time.monotonic() + timeout
    while win.is_busy() and time.monotonic() < deadline:
        QTest.qWait(20)
    if win.is_busy():
        try:
            logs = win.log_panel.toPlainText()
        except Exception:  # noqa: BLE001 - diagnostic seulement
            logs = ""
        pytest.fail(f"Traitement toujours en cours après {timeout:.0f} s.\nJournal :\n{logs}")


def probe_result(encoders, failed=frozenset()):
    """Résultat de détection simulé, sans lancer FFmpeg ni toucher au matériel."""
    from azimut.modules.convert.workers import EncoderProbe
    return EncoderProbe(frozenset(encoders), frozenset(failed))


def cmd_for(profile, enc=ALL_ENC):
    return engine.build_command(profile, Path("/in/a.src"), Path("/out/.a.part" + profile.out_ext),
                                ffmpeg="ffmpeg", encoders=enc)


def val(cmd, flag):
    return cmd[cmd.index(flag) + 1]


def test_defaults_unchanged_without_overrides():
    p = profiles.get_profile("video_webm_av1")
    assert apply_overrides(p) is p
    cmd = cmd_for(p)
    assert "-svtav1-params" not in cmd and "-threads" not in cmd


def test_custom_crf_and_preset_svtav1():
    p = apply_overrides(profiles.get_profile("video_webm_av1"), Overrides(crf=30, preset="6"))
    cmd = cmd_for(p)
    assert val(cmd, "-crf") == "30" and val(cmd, "-preset") == "6"
    assert advanced.describe(p) == "CRF 30 · preset 6 · 128 kbit/s"


def test_threads_per_encoder():
    av1 = apply_overrides(profiles.get_profile("video_webm_av1"), None, threads=4)
    assert val(cmd_for(av1), "-svtav1-params") == "lp=4"
    assert val(cmd_for(av1, frozenset({"libaom-av1", "libopus"})), "-threads") == "4"
    h264 = apply_overrides(profiles.get_profile("video_mp4_h264"), None, threads=2)
    assert val(cmd_for(h264), "-threads") == "2"
    assert advanced.describe(av1) == advanced.describe(profiles.get_profile("video_webm_av1"))   # threads : pas de qualité


def test_threads_ignored_for_audio():
    p = apply_overrides(profiles.get_profile("audio_mp3"), None, threads=8)
    assert p.threads == 0


def test_values_are_clamped_and_invalid_preset_ignored():
    p = apply_overrides(profiles.get_profile("video_mp4_h264"), Overrides(crf=99, preset="nope"))
    assert p.crf == 51 and p.preset == "medium"
    p = apply_overrides(profiles.get_profile("image_avif"), Overrides(crf=-5))
    assert p.crf == 0
    p = apply_overrides(profiles.get_profile("image_jpeg"), Overrides(quality=1))
    assert p.quality == 2 and val(cmd_for(p), "-q:v") == "2"
    p = apply_overrides(profiles.get_profile("image_webp"), Overrides(quality=95))
    assert val(cmd_for(p), "-quality") == "95"


def test_presets_follow_available_encoder():
    p = profiles.get_profile("video_webm_av1")
    assert advanced.preset_choices(p, ALL_ENC)[-1] == "13"
    assert advanced.preset_choices(p, frozenset({"libaom-av1"}))[-1] == "8"
    assert "ultrafast" in advanced.preset_choices(profiles.get_profile("video_mp4_h264"))
    assert advanced.preset_choices(profiles.get_profile("audio_mp3")) == ()
    assert advanced.preset_choices(profiles.get_profile("video_mp4_h264_nvenc")) == advanced.NVENC_PRESETS
    assert advanced.preset_choices(profiles.get_profile("video_mp4_h265_qsv")) == advanced.QSV_PRESETS
    assert advanced.preset_choices(profiles.get_profile("video_mp4_h264_vaapi")) == ()
    assert advanced.preset_choices(profiles.get_profile("video_mp4_h264_amf")) == advanced.AMF_PRESETS
    assert advanced.preset_choices(profiles.get_profile("video_mp4_h265_amf")) == advanced.AMF_PRESETS


def test_overrides_roundtrip_and_tolerance():
    ov = Overrides(crf=33, preset="5")
    assert Overrides.from_dict(ov.to_dict()) == ov
    assert Overrides.from_dict("garbage") == Overrides()
    assert Overrides.from_dict({"crf": "abc", "quality": True}) == Overrides()
    assert Overrides().is_empty()


def test_clamps_and_auto_threads():
    assert advanced.clamp_threads("x") == 0 and advanced.clamp_threads(999) == advanced.MAX_THREADS
    assert advanced.clamp_parallel(0) == 1 and advanced.clamp_parallel(99) == advanced.MAX_PARALLEL
    assert advanced.auto_threads(4, cpu_count=16) == 4
    assert advanced.auto_threads(8, cpu_count=4) == 1


# ── Fenêtre ───────────────────────────────────────────────────────────────────
@pytest.fixture
def window(qapp):
    from azimut.modules.convert.window import ConvertWindow
    w = ConvertWindow()
    yield w
    w.close()


def test_window_applies_and_persists_overrides(window):
    w = window
    tree = w.codec_tree
    tree.set_selected("video", "video_webm_av1")
    tree.rows("video_webm_av1")["crf"].slider.setValue(                       # valeur plus basse = meilleure qualité
        tree.rows("video_webm_av1")["crf"]._values.index(28))
    tree.rows("video_webm_av1")["preset"].set_value("8")
    tree.rows("video_webm_av1")["preset"].valueChanged.emit("8")
    tree.slider_threads.slider.setValue(3)
    eff = w._profile("video")
    assert (eff.crf, eff.preset, eff.threads) == (28, "8", 3)
    assert w.prefs.get("advanced")["video_webm_av1"] == {"crf": 28, "preset": "8"}
    # un autre codec n'est pas touché
    assert advanced.apply_overrides(profiles.get_profile("video_mp4_h264")).crf == 23
    # rétablir
    tree.reset_button("video_webm_av1").click()
    assert w._profile("video").crf == 40 and "video_webm_av1" not in w.prefs.get("advanced")
    assert tree.rows("video_webm_av1")["crf"].value() == 40
    assert w._profile("video").threads == 3     # les threads sont globaux


def test_slider_values_order_and_tooltips(window):
    tree = window.codec_tree
    crf = tree.rows("image_avif")["crf"]
    assert crf.value() == 39 and crf._values[0] == 63 and crf._values[-1] == 0
    tip = crf.toolTip()
    assert "Qualité de compression" in tip and "droite" not in tip.lower()
    assert "0 = qualité maximale" in tip and "Constant Rate Factor" not in tip
    jpeg = tree.rows("image_jpeg")["quality"]
    assert jpeg._values[0] == 31 and jpeg._values[-1] == 2 and jpeg.value() == 3
    webp = tree.rows("image_webp")["quality"]
    assert webp._values[0] == 0 and webp._values[-1] == 100 and webp.value() == 80
    heic = tree.rows("image_heic")["quality"]
    assert heic._values[0] == 0 and heic._values[-1] == 100 and heic.value() == 80
    preset = tree.rows("image_avif")["preset"]
    assert preset._values[0] == "13" and preset._values[-1] == "0" and preset.value() == "4"   # 0 = lent en dernier
    x264 = tree.rows("video_mp4_h264")["preset"]
    assert x264._values[0] == "ultrafast" and x264._values[-1] == "veryslow"


def test_slider_tooltips_explain_values_not_direction(window):
    tree = window.codec_tree
    rows = [row for group in (*tree._rows.values(), *tree._video_audio_rows.values())
            for row in group.values()]
    rows += [tree.slider_threads, *tree.parallel_rows.values()]
    tips = [row.toolTip() for row in rows]
    assert all(tip for tip in tips)
    assert all("droite" not in tip.lower() and "gauche" not in tip.lower() for tip in tips)
    assert "0 = qualité maximale" in tree.rows("image_avif")["crf"].toolTip()
    # Presets : chaque famille affiche ses propres bornes et ses propres valeurs.
    flac_tip = tree.rows("audio_flac")["preset"].toolTip()
    assert f"FLAC ({advanced.FLAC_LEVELS[0]}–{advanced.FLAC_LEVELS[-1]})" in flac_tip
    assert f"{advanced.FLAC_LEVELS[0]} = le plus rapide" in flac_tip
    assert f"{advanced.FLAC_LEVELS[-1]} = le fichier le plus petit" in flac_tip
    png_tip = tree.rows("image_png")["preset"].toolTip()
    assert f"PNG ({advanced.PNG_LEVELS[0]}–{advanced.PNG_LEVELS[-1]})" in png_tip
    assert f"{advanced.PNG_LEVELS[0]} = le plus rapide" in png_tip
    assert f"{advanced.PNG_LEVELS[-1]} = le fichier le plus petit" in png_tip
    jxl_effort = tree.rows("image_jxl")["preset"].toolTip()
    assert f"Effort JPEG XL ({advanced.JXL_EFFORT[0]}–{advanced.JXL_EFFORT[-1]})" in jxl_effort
    assert f"{advanced.JXL_EFFORT[0]} = encodage le plus rapide" in jxl_effort
    assert f"{advanced.JXL_EFFORT[-1]} = fichier le plus petit" in jxl_effort
    assert "0 = le plus lent" in tree.rows("image_avif")["preset"].toolTip()
    h264_tip = tree.rows("video_mp4_h264")["preset"].toolTip()
    assert f"{advanced.H264_PRESETS[0]} = le plus rapide" in h264_tip
    assert f"{advanced.H264_PRESETS[-1]} = le plus lent" in h264_tip
    vp9_tip = tree.rows("video_webm_vp9")["preset"].toolTip()
    assert f"VP9 (cpu-used, {advanced.VP9_PRESETS[0]}–{advanced.VP9_PRESETS[-1]})" in vp9_tip
    assert f"{advanced.VP9_PRESETS[-1]} = le plus rapide" in vp9_tip
    assert f"{advanced.VP9_PRESETS[0]} = le plus lent" in vp9_tip
    speed, balanced, quality = advanced.AMF_PRESETS
    amf_tip = tree.rows("video_mp4_h264_amf")["preset"].toolTip()
    assert f"Preset AMF : {speed} (le plus rapide), {balanced} (équilibré), {quality}" in amf_tip
    assert "Preset NVENC" in tree.rows("video_mp4_h264_nvenc")["preset"].toolTip()
    assert "Preset Quick Sync" in tree.rows("video_mp4_h264_qsv")["preset"].toolTip()
    # Qualité / Distance : bornes et extrémités dérivées de advanced pour tous les profils.
    assert "Qualité de compression" in tree.rows("image_avif")["crf"].toolTip()
    for profile in profiles.PROFILES:
        sliders = tree.rows(profile.id)
        if "quality" not in sliders:
            continue
        fam = advanced.family(profile)
        lo, hi = advanced.quality_range(profile)
        tip = sliders["quality"].toolTip()
        assert f"{lo}–{hi}" in tip, (profile.id, tip)
        if fam == "jxl":
            assert f"Distance JPEG XL ({lo}–{hi})" in tip and f"{lo} = sans perte" in tip
        else:
            best, worst = (lo, hi) if fam in advanced.REVERSED_QUALITY else (hi, lo)
            assert f"{best} = meilleure qualité" in tip, (profile.id, tip)
            assert f"{worst} = qualité la plus basse" in tip, (profile.id, tip)
    jpeg_tip = tree.rows("image_jpeg")["quality"].toolTip()
    assert "Qualité JPEG (-q:v, 2–31)" in jpeg_tip
    assert "2 = meilleure qualité" in jpeg_tip and "31 = qualité la plus basse" in jpeg_tip
    webp_tip = tree.rows("image_webp")["quality"].toolTip()
    assert "Qualité WebP (0–100)" in webp_tip and "100 = meilleure qualité" in webp_tip
    assert "0 = qualité la plus basse" in webp_tip
    assert "Qualité HEIC (0–100)" in tree.rows("image_heic")["quality"].toolTip()
    theora_tip = tree.rows("video_ogv_theora")["quality"].toolTip()
    assert "Qualité Theora (-q:v, 0–10)" in theora_tip and "10 = meilleure qualité" in theora_tip
    for pid in ("video_mp4_mpeg4", "video_mpg_mpeg2"):
        mpeg_tip = tree.rows(pid)["quality"].toolTip()
        assert "Qualité MPEG (-q:v, 1–31)" in mpeg_tip and "1 = meilleure qualité" in mpeg_tip
    vt_tip = tree.rows("video_mp4_h264_videotoolbox")["quality"].toolTip()
    assert "Qualité VideoToolbox (0–100)" in vt_tip and "100 = meilleure qualité" in vt_tip
    # Débit audio.
    assert "plus la valeur est haute" in tree.rows("audio_mp3")["bitrate"].toolTip()
    # Les 27 catalogues conservent les placeholders des gabarits d'infobulle.
    placeholders = {
        "Qualité {name} ({detail}) : {best} = meilleure qualité et fichier plus gros, "
        "{worst} = qualité la plus basse et fichier plus léger.": {"name", "detail", "best", "worst"},
        "Distance JPEG XL ({detail}) : {lo} = sans perte ; plus la valeur est basse, meilleure est la qualité.":
            {"detail", "lo"},
        "{value} = meilleur compromis.": {"value"},
    }
    import xml.etree.ElementTree as ET
    from pathlib import Path
    root = Path(__file__).resolve().parents[2] / "azimut" / "resources" / "translations"
    catalogs = sorted(root.glob("azimut_*.ts"))
    assert len(catalogs) == 27
    for catalog in catalogs:
        codec = next(ctx for ctx in ET.parse(catalog).getroot().findall("context")
                     if ctx.findtext("name") == "CodecPanel")
        messages = {m.findtext("source"): (m.findtext("translation") or "").strip()
                    for m in codec.findall("message")}
        for src, names in placeholders.items():
            text = messages[src]
            assert all("{" + n + "}" in text for n in names), (catalog.name, src, text)


def test_slider_tooltips_recommend_best_compromise(window):
    """Chaque curseur CRF, preset, qualité et débit annonce son meilleur compromis, dans ses bornes."""
    tree = window.codec_tree
    for profile in profiles.PROFILES:
        sliders = tree.rows(profile.id)
        if "crf" in sliders:
            lo, hi = advanced.crf_range(profile)
            assert lo <= profile.crf <= hi
            assert f"{profile.crf} = meilleur compromis" in sliders["crf"].toolTip()
        if "preset" in sliders:
            rec = advanced.PRESET_COMPROMISE.get(advanced.family(profile), profile.preset)
            assert rec and rec in advanced.preset_choices(profile), (profile.id, rec)
            assert f"{rec} = meilleur compromis" in sliders["preset"].toolTip()
        if "quality" in sliders:
            lo, hi = advanced.quality_range(profile)
            assert lo <= profile.quality <= hi
            assert f"{profile.quality} = meilleur compromis" in sliders["quality"].toolTip()
        if "bitrate" in sliders:
            kbps = advanced.bitrate_kbps(profile)
            lo, hi = advanced.bitrate_range(profile)
            assert kbps in advanced.BITRATE_STEPS and lo <= kbps <= hi
            assert f"{advanced.format_bitrate(kbps)} = meilleur compromis" in sliders["bitrate"].toolTip()
        video_audio = tree.video_audio_rows(profile.id)
        if "bitrate" in video_audio:
            kbps = advanced.bitrate_kbps(profile)
            assert f"{advanced.format_bitrate(kbps)} = meilleur compromis" in video_audio["bitrate"].toolTip()
    # TIFF : LZW est le compromis équilibré annoncé, pas Deflate (le plus petit mais le plus lent).
    tiff_tip = tree.rows("image_tiff")["preset"].toolTip()
    assert "lzw = meilleur compromis" in tiff_tip
    assert "deflate = meilleur compromis" not in tiff_tip
    # Les curseurs de performance ne portent pas de recommandation de qualité.
    for row in (tree.slider_threads, *tree.parallel_rows.values()):
        assert "meilleur compromis" not in row.toolTip()


def test_codec_combos_and_sliders_ignore_wheel_events(window):
    from PySide6.QtCore import QPoint, QPointF, Qt
    from PySide6.QtGui import QWheelEvent
    from PySide6.QtWidgets import QApplication

    tree = window.codec_tree
    combo = tree._combos["image"]
    before_combo = combo.currentIndex()
    row = tree.rows("image_avif")["crf"]
    before_crf = row.value()
    for delta in (120, -120):
        for widget in (combo, row.slider):
            event = QWheelEvent(QPointF(5, 5), QPointF(5, 5), QPoint(0, 0), QPoint(0, delta),
                                Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                                Qt.ScrollPhase.NoScrollPhase, False)
            QApplication.sendEvent(widget, event)
            assert not event.isAccepted()
    assert combo.currentIndex() == before_combo
    assert row.value() == before_crf


def test_every_codec_gets_the_right_sliders(window):
    tree = window.codec_tree
    names = {p.id: set(tree.rows(p.id)) for p in profiles.PROFILES}
    assert names["image_avif"] == {"crf", "preset"}
    assert names["image_heic"] == {"quality"}
    assert names["image_jpeg"] == names["image_webp"] == {"quality"}
    assert names["image_png"] == names["image_tiff"] == {"preset"}
    assert names["image_jxl"] == {"preset", "quality"}
    assert names["image_jp2"] == names["image_bmp"] == names["image_qoi"] == set()
    assert names["video_webm_av1"] == names["video_mp4_av1"] == names["video_mp4_h264"] == names["video_mp4_h265"] == {"crf", "preset"}
    assert names["video_mkv_h264"] == {"crf", "preset"}
    assert names["video_mp4_h264_nvenc"] == names["video_mp4_h265_nvenc"] == {"crf", "preset"}
    assert names["video_mp4_h264_qsv"] == names["video_mp4_h265_qsv"] == {"crf", "preset"}
    assert names["video_mp4_av1_nvenc"] == names["video_mp4_av1_qsv"] == {"crf", "preset"}
    assert names["video_mp4_h264_vaapi"] == names["video_mp4_h265_vaapi"] == {"crf"}
    assert names["video_mp4_av1_vaapi"] == {"crf"}
    assert names["video_mp4_h264_amf"] == names["video_mp4_h265_amf"] == {"crf", "preset"}
    assert names["video_webm_vp9"] == {"crf", "preset"}
    assert names["video_mp4_mpeg4"] == names["video_mpg_mpeg2"] == names["video_ogv_theora"] == {"quality"}
    assert names["video_mov_prores"] == {"preset"}
    assert all(names[pid] == set() for pid in (                # flux vidéo copié : aucun réglage vidéo
        "video_mkv_original", "video_mp4_original", "video_mov_original", "video_webm_original"))
    assert names["audio_mp3"] == names["audio_aac"] == names["audio_opus"] == {"bitrate"}
    assert names["audio_vorbis"] == names["audio_ac3"] == names["audio_mp2"] == {"bitrate"}
    assert names["audio_flac"] == {"preset"}                      # niveau de compression
    assert names["audio_alac"] == names["audio_wav"] == names["audio_aiff"] == names["audio_pcm24"] == set()
    assert names["image_copy"] == names["audio_file_copy"] == set()      # copie telle quelle : aucun réglage
    # sous la liste vidéo, seuls les réglages du codec audio choisi sont dupliqués
    assert set(tree.video_audio_rows("audio_opus")) == {"bitrate"}
    assert set(tree.video_audio_rows("audio_flac")) == {"preset"}


def test_audio_sliders_change_the_effective_profile(window):
    w, tree = window, window.codec_tree
    tree.set_selected("audio", "audio_mp3")
    row = tree.rows("audio_mp3")["bitrate"]
    row.slider.setValue(row._values.index(256))
    assert w._profile("audio").audio_bitrate == "256k"
    assert w.prefs.get("advanced")["audio_mp3"] == {"bitrate": 256}
    tree.set_selected("audio", "audio_flac")
    flac = tree.rows("audio_flac")["preset"]
    flac.slider.setValue(flac._values.index("8"))
    assert w._profile("audio").preset == "8"


def test_choosing_a_codec_persists_and_selects_exclusively(window):
    w, tree = window, window.codec_tree
    tree.choose("image", "image_webp")
    assert tree.selected("image") == "image_webp" and w.prefs.get("profile_image") == "image_webp"
    assert w._profile("image").out_ext == ".webp"
    assert tree.selected("video") == "video_webm_av1"            # les familles sont indépendantes


def test_video_and_audio_codecs_are_chosen_in_two_lists(window):
    w, tree = window, window.codec_tree
    assert tree.selected("video") == "video_webm_av1" and tree.selected("video_audio") == "audio_opus"
    tree.choose("video", "video_mp4_h264")                      # MP4 n'accepte pas Opus : AAC par défaut
    assert tree.selected("video_audio") == "audio_aac"
    assert w._profile("video").audio_encoders == ("aac",)
    tree._audio_combo.setCurrentIndex(tree._audio_combo.findData("audio_mp3"))
    assert w.prefs.get("profile_video_audio") == "audio_mp3"
    assert w._profile("video").audio_encoders == ("libmp3lame",)
    row = tree.video_audio_rows("audio_mp3")["bitrate"]
    row.slider.setValue(row._values.index(256))
    assert w._profile("video").audio_bitrate == "256k"
    assert tree.rows("audio_mp3")["bitrate"].value() == 192      # réglage vidéo indépendant de l'audio seul
    assert w._profile("audio").audio_bitrate == "192k"
    assert w.prefs.get("advanced")[advanced.video_audio_key("audio_mp3")] == {"bitrate": 256}
    tree.choose("video", "video_webm_vp9")                      # MP3 incompatible WebM → Opus
    assert tree.selected("video_audio") == "audio_opus"
    assert w.prefs.get("profile_video_audio") == "audio_opus"
    assert tree._audio_combo.isEnabled()
    assert w._profile("video").audio_encoders == ("libopus",)


def test_audio_choices_are_curated_per_video_codec(window):
    tree = window.codec_tree

    def audio_ids() -> list[str]:
        return [str(tree._audio_combo.itemData(i)) for i in range(tree._audio_combo.count())]

    tree.choose("video", "video_mp4_av1")
    assert audio_ids() == ["audio_aac", "audio_opus", "audio_mp3", "audio_copy"]
    tree.choose("video", "video_mp4_mpeg4")
    assert audio_ids() == ["audio_aac", "audio_mp3", "audio_copy"]
    tree.choose("video", "video_ogv_theora")                    # Theora : Vorbis, comme décrit dans le profil
    assert audio_ids() == ["audio_vorbis", "audio_copy"]
    assert tree.selected("video_audio") == "audio_vorbis"
    tree.choose("video", "video_mov_prores")                    # montage : PCM 24 bits par défaut
    assert audio_ids() == ["audio_pcm24", "audio_wav", "audio_aac", "audio_alac", "audio_copy"]
    assert tree.selected("video_audio") == "audio_pcm24"


def test_original_choices_keep_streams(window):
    w, tree = window, window.codec_tree
    video_ids = [str(tree._combos["video"].itemData(i)) for i in range(tree._combos["video"].count())]
    assert {"video_mkv_original", "video_mp4_original", "video_mov_original",
            "video_webm_original"} <= set(video_ids)
    tree.choose("video", "video_mkv_original")
    assert tree.selected("video_audio") == "audio_opus"           # conservé : compatible MKV
    tree._audio_combo.setCurrentIndex(tree._audio_combo.findData("audio_copy"))
    assert w.prefs.get("profile_video_audio") == "audio_copy"
    eff = w._profile("video")
    assert eff.video_copy and eff.audio_copy and eff.audio_encoders == () and eff.audio_bitrate == ""
    assert eff.out_ext == ".mkv" and eff.label == "Original (MKV) + Original (copie)"
    assert tree.hdr.isHidden()                                # le HDR d'origine est conservé tel quel
    tree.choose("video", "video_mp4_h264")
    assert tree.selected("video_audio") == "audio_copy"          # l'original reste proposé avec MP4
    assert not w._profile("video").video_copy and w._profile("video").audio_copy
    assert not tree.hdr.isHidden()
    tree._audio_combo.setCurrentIndex(tree._audio_combo.findData("audio_aac"))
    eff = w._profile("video")
    assert not eff.audio_copy and eff.audio_encoders == ("aac",) and eff.audio_bitrate == "160k"
    # Même copie vidéo dans les autres conteneurs ; l'audio proposé suit le conteneur.
    tree.choose("video", "video_mp4_original")
    assert tree.selected("video_audio") == "audio_aac"
    assert [str(tree._audio_combo.itemData(i)) for i in range(tree._audio_combo.count())] == [
        "audio_aac", "audio_mp3", "audio_ac3", "audio_alac", "audio_copy"]
    tree._audio_combo.setCurrentIndex(tree._audio_combo.findData("audio_mp3"))
    eff = w._profile("video")
    assert eff.video_copy and not eff.audio_copy and eff.out_ext == ".mp4"
    assert eff.audio_encoders == ("libmp3lame",) and eff.label == "Original (MP4) + MP3"
    assert tree.hdr.isHidden()
    tree._audio_combo.setCurrentIndex(tree._audio_combo.findData("audio_copy"))
    eff = w._profile("video")
    assert eff.video_copy and eff.audio_copy and eff.out_ext == ".mp4" and eff.sub_codec == "mov_text"
    tree.choose("video", "video_mov_original")
    eff = w._profile("video")
    assert eff.video_copy and eff.audio_copy and eff.out_ext == ".mov"
    assert eff.label == "Original (MOV) + Original (copie)"
    tree.choose("video", "video_webm_original")
    eff = w._profile("video")                                # audio copié : WebM ne l'accepte pas → MKV
    assert eff.video_copy and eff.audio_copy and eff.out_ext == ".mkv"
    assert eff.label == "Original (MKV) + Original (copie)"
    tree._audio_combo.setCurrentIndex(tree._audio_combo.findData("audio_opus"))
    eff = w._profile("video")
    assert eff.video_copy and not eff.audio_copy and eff.out_ext == ".webm"
    assert eff.audio_encoders == ("libopus",) and eff.label == "Original (WebM) + Opus"


def test_video_audio_slider_does_not_change_standalone_audio(window):
    w, tree = window, window.codec_tree
    tree.set_selected("audio", "audio_mp3")
    row = tree.rows("audio_mp3")["bitrate"]
    row.slider.setValue(row._values.index(320))
    assert w._profile("audio").audio_bitrate == "320k"
    assert w.prefs.get("advanced")["audio_mp3"] == {"bitrate": 320}
    tree.choose("video", "video_mp4_h264")
    tree._audio_combo.setCurrentIndex(tree._audio_combo.findData("audio_mp3"))
    video_row = tree.video_audio_rows("audio_mp3")["bitrate"]
    video_row.slider.setValue(video_row._values.index(128))
    assert w._profile("video").audio_bitrate == "128k"
    assert tree.rows("audio_mp3")["bitrate"].value() == 320
    assert w._profile("audio").audio_bitrate == "320k"


def test_new_codecs_are_listed(window):
    tree = window.codec_tree

    def ids(kind: str) -> set[str]:
        combo = tree._combos[kind]
        return {str(combo.itemData(i)) for i in range(combo.count())}

    assert {"image_png", "image_jxl", "image_tiff", "image_jp2", "image_bmp", "image_qoi"} <= ids("image")
    assert {"video_mp4_h265", "video_webm_vp9", "video_mp4_mpeg4", "video_mpg_mpeg2",
            "video_ogv_theora", "video_mov_prores"} <= ids("video")
    assert {"audio_vorbis", "audio_alac", "audio_wav", "audio_ac3", "audio_mp2"} <= ids("audio")
    assert {"image_copy"} <= ids("image") and {"audio_file_copy"} <= ids("audio")


def test_image_and_audio_copy_choices_keep_files(window):
    """« Copie telle quelle » dans Image et Audio : même nom, aucun réglage, listes indépendantes."""
    from azimut.modules.convert.window import _format_text

    w, tree = window, window.codec_tree
    for kind, pid in (("image", "image_copy"), ("audio", "audio_file_copy")):
        tree.choose(kind, pid)
        assert w.prefs.get(f"profile_{kind}") == pid
        eff = w._profile(kind)
        assert eff.id == pid and eff.file_copy and eff.kind == kind and eff.out_ext == ""
        assert eff.label == "Copie telle quelle" and set(tree.rows(pid)) == set()
        assert _format_text(eff) == "Copie telle quelle"              # aucun détail de réglage dans la file
    # L'audio d'une vidéo ne propose jamais la copie de fichier entier : seulement « Original (copie) ».
    tree.choose("video", "video_mp4_h264")
    audio_ids = [str(tree._audio_combo.itemData(i)) for i in range(tree._audio_combo.count())]
    assert "audio_copy" in audio_ids and "audio_file_copy" not in audio_ids
    # Choisir la copie pour l'image laisse la vidéo et l'audio intacts.
    assert w._profile("video").kind == "video" and not w._profile("video").file_copy
    w.close()
    w.deleteLater()


def test_copy_choice_is_remembered_on_reload(qapp):
    """Le choix « Copie telle quelle » survit à la réouverture de la fenêtre."""
    from azimut.modules.convert.window import ConvertWindow

    w = ConvertWindow()
    w._probe_timer.stop()
    try:
        w.codec_tree.choose("image", "image_copy")
        w.codec_tree.choose("audio", "audio_file_copy")
    finally:
        w.close()
        w.deleteLater()
        qapp.processEvents()
    w2 = ConvertWindow()
    w2._probe_timer.stop()
    try:
        assert w2.codec_tree.selected("image") == "image_copy"
        assert w2.codec_tree.selected("audio") == "audio_file_copy"
        assert w2._profile("image").file_copy and w2._profile("audio").file_copy
    finally:
        w2.close()
        w2.deleteLater()
        qapp.processEvents()


def test_convert_help_offers_the_quality_tips_section(window):
    """La fenêtre Aide de Convert contient un bouton vers Conseils > Qualité et CRF."""
    from PySide6.QtWidgets import QPushButton
    from azimut.launcher.tips_dialog import TipsPage

    w = window
    section, title = w._help_tips_target()
    assert section == TipsPage.QUALITY and title == "Qualité et CRF"
    dlg = w._build_help_popover()
    button = dlg.findChild(QPushButton, "HelpTipsButton")
    assert button is not None and button.text() == "Ouvrir les conseils : Qualité et CRF"
    calls: list[int] = []
    w._open_tips_section = calls.append
    button.click()
    assert calls == [TipsPage.QUALITY]
    dlg.close()


def test_window_reload_uses_saved_values(qapp):
    from azimut.modules.convert.window import ConvertWindow
    w = ConvertWindow()
    crf = w.codec_tree.rows("image_avif")["crf"]
    crf.slider.setValue(crf._values.index(31))
    w.codec_tree.chk_parallel_auto.setChecked(False)              # réglage manuel par famille
    w.codec_tree.parallel_rows["image"].slider.setValue(2)        # 3 = index 2
    w.close()
    w2 = ConvertWindow()
    assert w2._profile("image").crf == 31
    assert w2.codec_tree.parallel_mode() == "manual"
    assert w2.codec_tree.parallel_values()["image"] == 3
    assert w2.codec_tree.rows("image_avif")["crf"].value() == 31
    w2.close()


def test_name_ext_is_an_option_defaulting_on(qapp):
    """L'ancienne extension reste dans le nom par défaut, mais reste débrayable."""
    from azimut.modules.convert.window import ConvertWindow

    w = ConvertWindow()
    assert w.chk_name_ext.isChecked()
    assert "extension d'origine" in w.chk_name_ext.text()
    assert "photo_jpg.avif" in w.chk_name_ext.toolTip()
    assert w._convert_options().name_ext is True
    w.chk_name_ext.setChecked(False)
    assert w.prefs.get("name_ext") is False
    assert w._convert_options().name_ext is False
    w.close()

    w2 = ConvertWindow()
    assert not w2.chk_name_ext.isChecked()
    assert w2._convert_options().name_ext is False
    w2.close()


def test_subfolders_option_explains_its_role_in_tooltip(qapp):
    """Le survol de « Sous-dossiers » explique brièvement son rôle."""
    from azimut.modules.convert.window import ConvertWindow

    w = ConvertWindow()
    w._probe_timer.stop()
    try:
        assert w.chk_recursive.isChecked()
        tip = w.chk_recursive.toolTip()
        assert "sous-dossiers" in tip and "décoché" in tip
        assert w.chk_recursive.label.toolTip() == tip
        assert w.chk_recursive.switch.toolTip() == tip
    finally:
        w.close()
        w.deleteLater()
        qapp.processEvents()


def test_documents_copy_and_skip_injected_json_default_on(qapp):
    """« Copier aussi les autres fichiers » et « Ne pas recopier les JSON… » sont actifs par défaut."""
    from azimut.modules.convert.window import ConvertWindow

    w = ConvertWindow()
    w._probe_timer.stop()
    try:
        assert w.chk_copy_others.isChecked()
        assert w.chk_skip_json.isChecked() and w.chk_skip_json.isEnabled()
        assert w._convert_options().skip_takeout_json is True
        w.chk_copy_others.setChecked(False)
        assert w.prefs.get("copy_others") is False
        assert not w.chk_skip_json.isEnabled() and w.chk_skip_json.isChecked()
        assert w._convert_options().skip_takeout_json is False
        w.chk_copy_others.setChecked(True)
        assert w.chk_skip_json.isEnabled() and w._convert_options().skip_takeout_json is True
    finally:
        w.close()
        w.deleteLater()
        qapp.processEvents()


def test_deinterlace_is_an_option_defaulting_on(qapp):
    """Les vidéos entrelacées (VRO, DVD) sont corrigées par défaut, et restent débrayables."""
    from azimut.modules.convert.window import ConvertWindow

    w = ConvertWindow()
    w.prefs.set("deinterlace", True)
    w.chk_deinterlace.setChecked(True)
    assert w._convert_options().deinterlace is True
    assert "VRO" in w.chk_deinterlace.text() and "hachures" in w.chk_deinterlace.toolTip()
    w.chk_deinterlace.setChecked(False)
    assert w.prefs.get("deinterlace") is False
    assert w._convert_options().deinterlace is False
    w.close()

    w2 = ConvertWindow()
    assert not w2.chk_deinterlace.isChecked()
    assert w2._convert_options().deinterlace is False
    w2.prefs.set("deinterlace", True)          # ne pas laisser ce réglage aux tests suivants
    w2.close()


@pytest.mark.parametrize("deinterlace, expected_rate", [(True, "50/1"), (False, "25/1")])
def test_on_run_applies_the_deinterlace_option(qapp, tmp_path, monkeypatch, deinterlace, expected_rate):
    """Chemin réel fenêtre → worker → sortie : une source entrelacée passe à 50 i/s, ou reste à 25 i/s."""
    import shutil
    import subprocess

    from azimut.modules.convert import engine
    from azimut.modules.convert.window import ConvertWindow

    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("FFmpeg et FFprobe requis")
    src = tmp_path / "clip.vro"
    made = subprocess.run([ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=360x288:d=1:r=50",
                           "-vf", "tinterlace=interleave_top", "-c:v", "mpeg2video",
                           "-flags", "+ilme+ildct", "-q:v", "3", "-an", "-f", "vob", str(src)],
                          capture_output=True, text=True)
    assert made.returncode == 0, made.stderr
    out = tmp_path / "out"
    win = ConvertWindow()
    try:
        win.codec_tree.choose("video", "video_webm_av1")
        win._items = [engine.SourceItem(path=src, root=None, kind="video", size=src.stat().st_size)]
        win._out_dir = str(out)
        win._ffmpeg = Path(ffmpeg)
        win._ffprobe = Path(ffprobe)
        win._locate_binaries = lambda log=True: True
        # Encodeurs déjà connus : pas de détection ni de test de pilote GPU au démarrage du worker.
        win._encoders = engine.parse_encoders(subprocess.run([ffmpeg, "-hide_banner", "-encoders"],
                                                             capture_output=True, text=True).stdout)
        win._encoders_for = Path(ffmpeg)
        win._hardware_failed = frozenset()
        monkeypatch.setattr(engine, "disk_shortfalls", lambda *args, **kwargs: [])
        win.chk_takeout.setChecked(False)              # pas de JSON compagnon à chercher
        win.codec_tree.chk_memory.setChecked(False)    # la garde mémoire dépend de la RAM libre de l'hôte
        assert win._convert_options().memory_guard is False
        _forbid_memory_wait(monkeypatch)
        win.chk_deinterlace.setChecked(deinterlace)
        win.on_run()
        _wait_until_idle(win)
        assert not win.is_busy()
        produced = list(out.glob("*.webm"))
        assert len(produced) == 1, produced
        rate = subprocess.run([ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
                               "stream=r_frame_rate", "-of", "csv=p=0", str(produced[0])],
                              capture_output=True, text=True).stdout.strip()
        assert rate == expected_rate
    finally:
        win.prefs.set("deinterlace", True)            # ne pas laisser ce réglage aux tests suivants
        win.prefs.set("takeout", True)
        win.close()
        win.deleteLater()
        qapp.processEvents()


@pytest.mark.parametrize("keep_ext, expected", [(True, "photo_jpg.png"), (False, "photo.png")])
def test_on_run_applies_the_name_ext_option(qapp, tmp_path, monkeypatch, keep_ext, expected):
    """Le chemin réel fenêtre → worker → sortie suit l'option, dans les deux états."""
    import shutil

    from PIL import Image

    from azimut.modules.convert import engine
    from azimut.modules.convert.window import ConvertWindow

    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("FFmpeg et FFprobe requis")
    src = tmp_path / "photo.jpg"
    # Bruit : le PNG produit est plus gros que le JPEG, ce qui vérifie aussi que l'anti-grossissement
    # n'annule plus un format sans perte.
    rng = random.Random(7)
    pixels = [(rng.randrange(256), rng.randrange(256), rng.randrange(256)) for _ in range(120 * 90)]
    image = Image.new("RGB", (120, 90))
    image.putdata(pixels)
    image.save(src, format="JPEG", quality=95)
    out = tmp_path / "out"
    win = ConvertWindow()
    try:
        win.codec_tree.choose("image", "image_png")
        win._items = [engine.SourceItem(path=src, root=None, kind="image", size=src.stat().st_size)]
        win._out_dir = str(out)
        win._ffmpeg = Path(ffmpeg)
        win._ffprobe = Path(ffprobe)
        win._locate_binaries = lambda log=True: True
        # La fenêtre réelle reçoit la liste d'encodeurs de sa sonde de démarrage ; sans
        # elle, le worker teste tous les pilotes matériels (lent et inutile sous Windows CI).
        win._encoders = frozenset({"png"})
        win._encoders_for = Path(ffmpeg)
        win._hardware_failed = frozenset()
        monkeypatch.setattr(engine, "disk_shortfalls", lambda *args, **kwargs: [])
        if keep_ext:
            assert win.chk_name_ext.isChecked()
        else:
            win.chk_name_ext.setChecked(False)
        win.chk_takeout.setChecked(False)              # pas de rapport SANS_JSON parasite
        win.codec_tree.chk_memory.setChecked(False)    # la garde mémoire dépend de la RAM libre de l'hôte
        assert win._convert_options().memory_guard is False
        _forbid_memory_wait(monkeypatch)
        win.on_run()
        _wait_until_idle(win)
        assert not win.is_busy()
        assert (out / expected).is_file()
        assert not (out / ("photo.png" if keep_ext else "photo_jpg.png")).exists()
        assert not list(out.glob("*problemes.txt"))
    finally:
        win.close()
        win.deleteLater()
        qapp.processEvents()


def test_on_run_refuses_a_codec_that_cannot_work_here(qapp, monkeypatch):
    """Un codec indisponible doit bloquer le départ, pas faire échouer chaque fichier."""
    from PySide6.QtWidgets import QMessageBox

    from azimut.modules.convert.window import ConvertWindow

    w = ConvertWindow()
    try:
        w._ffmpeg, w._ffprobe = Path("ffmpeg"), Path("ffprobe")
        w._locate_binaries = lambda log=True: True
        w._on_encoders(probe_result({"libx264", "aac"}))
        w.codec_tree.choose("video", "video_mp4_h265_nvenc")
        w._items = [engine.SourceItem(path=Path("film.mkv"), root=None, kind="video", size=10)]
        shown: list[str] = []
        monkeypatch.setattr(QMessageBox, "warning",
                            lambda *_args, **_kwargs: shown.append(_args[2]))
        w.on_run()
        assert shown and "H.265 NVIDIA" in shown[0]
        assert not w.is_busy()
    finally:
        w.close()
        w.deleteLater()
        qapp.processEvents()


def test_stale_encoder_list_does_not_block_a_new_ffmpeg(qapp, tmp_path, monkeypatch):
    """Après un changement de FFmpeg, l'ancienne détection ne doit pas refuser le départ."""
    from PySide6.QtWidgets import QMessageBox

    from azimut.modules.convert.window import ConvertWindow

    w = ConvertWindow()
    try:
        w._ffmpeg, w._ffprobe = Path("new-ffmpeg"), Path("ffprobe")
        w._encoders, w._encoders_for = frozenset({"h264_nvenc", "aac"}), Path("old-ffmpeg")
        w._hardware_failed = frozenset({"h264_nvenc"})
        w._locate_binaries = lambda log=True: True
        w.codec_tree.choose("video", "video_mp4_h264")
        w._items = [engine.SourceItem(path=Path("film.mkv"), root=None, kind="video", size=10)]
        w._out_dir = str(tmp_path)
        shown: list[str] = []
        started: list[object] = []
        monkeypatch.setattr(QMessageBox, "warning", lambda *_args, **_kwargs: shown.append(_args[2]))
        monkeypatch.setattr(engine, "disk_shortfalls", lambda *_args, **_kwargs: [])
        monkeypatch.setattr(w, "run_worker", lambda worker, **_kwargs: started.append(worker))
        w.on_run()
        assert not shown and started
    finally:
        w.close()
        w.deleteLater()
        qapp.processEvents()


def test_video_list_marks_gpu_profiles_and_names_detected_hardware(qapp, monkeypatch):
    from azimut.modules.convert import engine
    from azimut.modules.convert.window import ConvertWindow
    monkeypatch.setattr(engine, "find_vaapi_device", lambda: None)
    w = ConvertWindow()
    combo = w.codec_tree._combos["video"]
    gpu_item = combo.itemText(combo.findData("video_mp4_h264_nvenc"))
    cpu_item = combo.itemText(combo.findData("video_mp4_h264"))
    assert "GPU" in gpu_item and "GPU" not in cpu_item
    w._on_encoders(probe_result({"h264_nvenc", "hevc_nvenc", "libx264", "aac", "libopus", "libsvtav1"}))
    text = w.codec_tree.hardware_label.text()
    assert "NVIDIA NVENC" in text and "H.264" in text and "H.265" in text
    w.close()


def test_no_gpu_is_reported_plainly(qapp, monkeypatch):
    from azimut.modules.convert import engine
    from azimut.modules.convert.window import ConvertWindow
    monkeypatch.setattr(engine, "find_vaapi_device", lambda: None)
    w = ConvertWindow()
    w._on_encoders(probe_result({"libx264", "libx265", "aac", "libopus", "libsvtav1"}))
    assert "Aucune accélération" in w.codec_tree.hardware_label.text()
    w.close()


def test_av1_hardware_profiles_use_backend_presets_and_quality_flags(monkeypatch):
    nvenc = profiles.get_profile("video_mp4_av1_nvenc")
    qsv = profiles.get_profile("video_mp4_av1_qsv")
    vaapi = profiles.get_profile("video_mp4_av1_vaapi")
    assert advanced.family(nvenc) == advanced.family(qsv) == advanced.family(vaapi) == "av1"
    assert advanced.preset_choices(nvenc) == advanced.NVENC_PRESETS
    assert advanced.preset_choices(qsv) == advanced.QSV_PRESETS
    assert advanced.preset_choices(vaapi) == ()
    assert advanced.crf_range(nvenc) == (0, 63)
    enc = frozenset({"av1_nvenc", "av1_qsv", "av1_vaapi", "aac"})
    nv = cmd_for(nvenc, enc)
    assert val(nv, "-c:v") == "av1_nvenc" and val(nv, "-rc") == "vbr"
    assert val(nv, "-cq") == "32" and val(nv, "-preset") == "p4" and val(nv, "-tag:v") == "av01"
    qs = cmd_for(qsv, enc)
    assert val(qs, "-c:v") == "av1_qsv" and val(qs, "-global_quality") == "32"
    assert val(qs, "-preset") == "medium" and "qsv=hw" in qs
    monkeypatch.setattr(engine, "find_vaapi_device", lambda: "/dev/dri/renderD128")
    va = cmd_for(vaapi, enc)
    assert val(va, "-c:v") == "av1_vaapi" and val(va, "-qp") == "32"
    assert val(va, "-vaapi_device") == "/dev/dri/renderD128"


def test_cpu_vs_gpu_quality_hint_appears_with_hardware(qapp):
    from azimut.modules.convert.window import ConvertWindow
    w = ConvertWindow()
    assert not w.codec_tree.quality_hint.isVisibleTo(w)
    w._on_encoders(probe_result({"h264_nvenc", "libx264", "aac"}))
    hint = w.codec_tree.quality_hint
    assert hint.isVisibleTo(w) and "CPU" in hint.text() and "plus gros" in hint.text()
    w._on_encoders(probe_result({"libx264", "aac"}))
    assert not hint.isVisibleTo(w)
    w.close()


def test_encoder_probe_is_a_quiet_startup_worker():
    """La détection d'encodeurs ne doit pas ressembler à une conversion en cours."""
    from azimut.modules.convert.workers import ProbeWorker
    assert ProbeWorker.keeps_awake is False
    assert ProbeWorker.announces_busy is False


def test_probe_failure_reports_unknown_hardware(qapp):
    from azimut.modules.convert.window import ConvertWindow
    w = ConvertWindow()
    w._on_probe_failed("échec simulé")
    assert "indéterminé" in w.codec_tree.hardware_label.text()
    assert not w.codec_tree.quality_hint.isVisibleTo(w)
    w.close()


def test_gpu_profiles_explain_the_quality_tradeoff(qapp):
    from azimut.modules.convert.window import ConvertWindow
    w = ConvertWindow()
    tree = w.codec_tree
    gpu = tree._description(profiles.get_profile("video_mp4_av1_nvenc"))
    cpu = tree._description(profiles.get_profile("video_mp4_av1"))
    assert "plus rapide" in gpu and "encodeur CPU" in gpu
    assert "Conversion GPU" not in cpu
    w.close()


def test_encoder_refresh_keeps_the_video_choice(qapp):
    from azimut.modules.convert.window import ConvertWindow
    w = ConvertWindow()
    tree = w.codec_tree
    encoders = frozenset({"av1_nvenc", "libx264", "aac"})
    w._on_encoders(probe_result(encoders))
    tree.choose("video", "video_mp4_av1_nvenc")
    w._on_encoders(probe_result(encoders))            # même liste : le choix ne bouge pas
    assert tree.selected("video") == "video_mp4_av1_nvenc"
    w._on_encoders(probe_result({"libx264", "aac"}))    # l'encodeur disparaît : repli sur un profil visible
    assert tree.selected("video") != "video_mp4_av1_nvenc"
    w.close()


def test_av1_hardware_profiles_are_listed_only_when_ffmpeg_exposes_them(qapp):
    from azimut.modules.convert.window import ConvertWindow
    w = ConvertWindow()
    combo = w.codec_tree._combos["video"]
    assert combo.findData("video_mp4_av1_nvenc") == -1
    w._on_encoders(probe_result({"av1_nvenc", "av1_qsv", "libx264", "aac", "libopus"}))
    assert combo.findData("video_mp4_av1_nvenc") >= 0 and combo.findData("video_mp4_av1_qsv") >= 0
    assert combo.findData("video_mp4_av1_vaapi") == -1
    label = combo.itemText(combo.findData("video_mp4_av1_nvenc"))
    assert "GPU" in label and "AV1" in label
    w._on_encoders(probe_result({"libx264", "aac", "libopus"}))
    assert combo.findData("video_mp4_av1_nvenc") == -1
    w.close()


def test_probe_hardware_only_tests_listed_hardware_encoders(qapp, monkeypatch):
    from azimut.core.workers import BaseWorker, ProcessResult
    from azimut.modules.convert import workers

    class FakeWorker(BaseWorker):
        pass

    w = FakeWorker()
    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        encoder = cmd[cmd.index("-c:v") + 1]
        return ProcessResult(0 if encoder == "h264_nvenc" else -1, "", "no device")

    monkeypatch.setattr(w, "run_process", fake_run)
    monkeypatch.setattr(w, "emit_log", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(engine, "find_vaapi_device", lambda: "/dev/dri/renderD128")
    failed = workers.probe_hardware(w, Path("ffmpeg"),
                                   {"h264_nvenc", "hevc_nvenc", "h264_qsv", "h264_vaapi", "libx264"})
    assert failed == frozenset({"hevc_nvenc", "h264_qsv", "h264_vaapi"})
    assert len(calls) == 4 and all(cmd[0] == "ffmpeg" for cmd in calls)


def test_probe_hardware_tests_amf_like_other_drivers(qapp, monkeypatch):
    from azimut.core.workers import BaseWorker, ProcessResult
    from azimut.modules.convert import workers

    class FakeWorker(BaseWorker):
        pass

    w = FakeWorker()
    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        encoder = cmd[cmd.index("-c:v") + 1]
        return ProcessResult(0 if encoder == "h264_amf" else -1, "", "AMF failed")

    monkeypatch.setattr(w, "run_process", fake_run)
    monkeypatch.setattr(w, "emit_log", lambda *_args, **_kwargs: None)
    failed = workers.probe_hardware(w, Path("ffmpeg"), {"h264_amf", "hevc_amf", "libx264"})
    assert failed == frozenset({"hevc_amf"})
    assert [cmd[cmd.index("-c:v") + 1] for cmd in calls] == ["h264_amf", "hevc_amf"]


def test_probe_hardware_skips_vaapi_without_a_device(qapp, monkeypatch):
    """Sans /dev/dri/renderD*, tester VA-API ne prouverait rien et retarderait le démarrage."""
    from azimut.core.workers import BaseWorker
    from azimut.modules.convert import workers

    class FakeWorker(BaseWorker):
        pass

    w = FakeWorker()
    calls: list[list[str]] = []
    monkeypatch.setattr(w, "run_process", lambda cmd, **_kwargs: calls.append(cmd))
    monkeypatch.setattr(w, "emit_log", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(engine, "find_vaapi_device", lambda: None)
    assert workers.probe_hardware(w, Path("ffmpeg"), {"h264_vaapi", "libx264"}) == frozenset()
    assert calls == []


def test_closing_window_cancels_the_pending_encoder_probe(qapp):
    """Une fenêtre fermée ne doit pas lancer sa sonde FFmpeg pendant un autre test."""
    from azimut.modules.convert.window import ConvertWindow

    w = ConvertWindow()
    assert w._probe_timer.isActive()
    w.close()
    assert not w._probe_timer.isActive()


def test_probe_worker_returns_encoders_and_driver_failures(monkeypatch):
    from azimut.modules.convert import workers
    monkeypatch.setattr(workers, "detect_encoders", lambda _w, _f: frozenset({"h264_nvenc"}))
    monkeypatch.setattr(workers, "probe_hardware", lambda _w, _f, _e: frozenset({"h264_nvenc"}))
    result = workers.ProbeWorker(Path("ffmpeg")).do_work()
    assert result == workers.EncoderProbe(frozenset({"h264_nvenc"}), frozenset({"h264_nvenc"}))


def test_driver_failure_marks_video_profiles_unavailable(qapp, monkeypatch):
    from azimut.modules.convert.window import ConvertWindow
    monkeypatch.setattr(engine, "find_vaapi_device", lambda: None)
    w = ConvertWindow()
    w._on_encoders(probe_result({"h264_nvenc", "hevc_nvenc", "libx264", "aac"}, {"hevc_nvenc"}))
    combo = w.codec_tree._combos["video"]
    working = combo.itemText(combo.findData("video_mp4_h264_nvenc"))
    broken = combo.itemText(combo.findData("video_mp4_h265_nvenc"))
    assert "pilote ou GPU ne répond pas" in broken
    assert "pilote ou GPU ne répond pas" not in working
    assert "ne répond pas" in w.codec_tree.hardware_label.text()
    tree = w.codec_tree
    tree.choose("video", "video_mp4_h264_nvenc")
    assert tree.parallel_values()["video"] == 2          # encodeur testé et fonctionnel
    tree.choose("video", "video_mp4_h265_nvenc")
    assert tree.parallel_values()["video"] == 1          # pilote muet : profil indisponible
    w.close()


def test_window_auto_parallel_tracks_hardware_video_profile(qapp):
    from azimut.modules.convert.window import ConvertWindow
    w = ConvertWindow()
    tree = w.codec_tree
    assert tree.parallel_mode() == "auto"
    tree.choose("video", "video_mp4_h264_nvenc")
    assert tree.parallel_values()["video"] == 2 and tree.parallel_rows["video"].value() == 2
    tree.choose("video", "video_mp4_h264")
    assert tree.parallel_values()["video"] == 1 and tree.parallel_rows["video"].value() == 1
    tree.chk_parallel_auto.setChecked(False)
    tree.choose("video", "video_mp4_h265_nvenc")
    assert tree.parallel_values()["video"] == 1          # en manuel, le choix reste respecté
    w.close()


def test_window_defaults_to_automatic_parallelism(qapp):
    from azimut.modules.convert.window import ConvertWindow
    w = ConvertWindow()
    tree = w.codec_tree
    assert tree.parallel_mode() == "auto"
    assert tree.parallel_values()["video"] == 1
    assert not tree.parallel_rows["image"].slider.isEnabled()            # valeurs calculées
    assert all(row.isHidden() for row in tree.parallel_rows.values())   # réglages masqués en auto
    assert tree.parallel_hint.isHidden()
    tree.chk_parallel_auto.setChecked(False)                             # manuel : ils réapparaissent
    assert all(not row.isHidden() for row in tree.parallel_rows.values())
    assert not tree.parallel_hint.isHidden()
    tree.chk_parallel_auto.setChecked(True)
    assert all(row.isHidden() for row in tree.parallel_rows.values())
    assert tree.parallel_hint.isHidden()
    w.close()


def test_window_migrates_the_old_single_parallel_setting(qapp):
    from azimut.core.prefs import Preferences
    from azimut.modules.convert.window import ConvertWindow
    Preferences.instance().module("convert").set("parallel", 4)
    w = ConvertWindow()
    assert w.codec_tree.parallel_mode() == "manual"
    assert w.codec_tree.parallel_values() == {"copy": 4, "image": 4, "audio": 4, "video": 4}
    assert all(not row.isHidden() for row in w.codec_tree.parallel_rows.values())
    assert not w.codec_tree.parallel_hint.isHidden()
    w.close()


def test_window_migrates_legacy_profiles(qapp):
    from azimut.core.prefs import Preferences
    from azimut.modules.convert.window import ConvertWindow
    prefs = Preferences.instance().module("convert")
    prefs.set("profile_image", "image_avif_hq")
    prefs.set("profile_video", "video_webm_max")
    prefs.set("advanced", {"image_avif_hq": {"crf": 20}, "audio_mp3": {"bitrate": 256}})
    w = ConvertWindow()
    assert w.codec_tree.selected("image") == "image_avif" and w.codec_tree.selected("video") == "video_webm_av1"
    assert (w._profile("image").crf, w._profile("image").preset) == (20, "4")      # réglage perso conservé
    assert (w._profile("video").crf, w._profile("video").preset) == (40, "2")      # « max » = preset 2
    assert w._profile("audio").audio_bitrate == "256k"                              # réglage d'un profil inchangé
    assert not any(k in w.prefs.get("advanced") for k in ("image_avif_hq", "video_webm_max"))
    w.close()


def test_mono_repair_has_no_dedicated_option(window):
    tree = window.codec_tree
    assert not hasattr(tree, "chk_repair_mono")
    assert not hasattr(tree, "repair_mono")
    assert window._profile("video").id == "video_webm_av1"


def test_existing_fix_mono_selection_becomes_a_webm_profile(qapp):
    from azimut.core.prefs import Preferences
    from azimut.modules.convert.window import ConvertWindow
    prefs = Preferences.instance().module("convert")
    prefs.set("profile_video", "video_fix_mono")
    prefs.set("repair_mono", True)
    w = ConvertWindow()
    assert w.codec_tree.selected("video") == "video_webm_av1"
    assert w.prefs.get("profile_video") == "video_webm_av1"
    assert w.prefs.get("repair_mono") is False
    assert w._profile("video").id == "video_webm_av1"
    w.close()


def test_window_queue_filter_layout_and_labels(window):
    """Barre d'actions sous la liste, filtre à la Rename et carte « File d'attente » supprimée."""
    from pathlib import Path

    from PySide6.QtWidgets import QLabel

    from azimut.modules.convert.engine import SourceItem
    from azimut.modules.convert.window import FILTERS

    format_card = window.codec_tree.parentWidget()
    assert format_card.title_label is None
    assert format_card.body_layout.indexOf(window.codec_tree) == 0
    assert format_card.body_layout.count() == 1
    assert not any("compression plus poussée" in label.text() for label in format_card.findChildren(QLabel))
    assert window.run_button.text() == "Démarrer la conversion"
    assert [window.cmb_filter.itemText(i) for i in range(window.cmb_filter.count())] == list(FILTERS)
    assert "Autres" not in FILTERS
    layout = window._content_widget.layout()
    assert layout.indexOf(window.action_bar) > layout.indexOf(window.table)
    assert window.btn_out.text() == "Sortie…"
    assert window.action_layout.indexOf(window.btn_out) == 0
    assert window.action_layout.indexOf(window.btn_out) < window.action_layout.indexOf(window.run_button)
    assert window.btn_out.sizeHint().width() <= 140
    assert not window.btn_out.icon().isNull()
    assert "Laisser vide" in window.btn_out.toolTip()
    assert "Laisser vide" not in [label.text() for label in window.findChildren(QLabel)]
    assert window.btn_remove.text() == "Retirer la sélection"
    assert window.btn_clear.text() == "Vider la liste"
    assert not window.btn_remove.isEnabled() and not window.btn_clear.isEnabled()
    assert window.btn_remove.property("kind") == "ghost"
    assert "File d'attente" not in [label.text() for label in window.findChildren(QLabel)]

    window._items = [SourceItem(Path("/tmp/a.jpg"), None, "image", 1_000),
                     SourceItem(Path("/tmp/b.mp4"), None, "video", 2 * 1024 * 1024),
                     SourceItem(Path("/tmp/c.pdf"), None, "other", 3_000)]
    window._set_large_threshold(50)
    window.cmb_filter.setCurrentIndex(1)
    assert window._visible == [0]
    assert window.btn_clear.isEnabled() and window.btn_clear.property("kind") == "secondary"
    assert not window.btn_remove.isEnabled()
    window.table.selectRow(0)
    assert window.btn_remove.isEnabled() and window.btn_remove.property("kind") == "secondary"
    assert window.btn_large.isHidden()
    window.cmb_filter.setCurrentIndex(4)
    assert not window.btn_large.isHidden()
    assert window.btn_large.text() == "≥ 50 Mo"
    assert window._large_actions[2][1].isChecked()
    window._set_large_threshold(1)
    assert window.btn_large.text() == "≥ 1 Mo"
    assert window.prefs.get("large_mb") == 1
    assert window._visible == [1]
    window.cmb_filter.setCurrentIndex(0)
    assert window._visible == [0, 1, 2]
    assert window.btn_large.isHidden()


def test_clear_queue_asks_for_confirmation(window, monkeypatch):
    """« Vider la liste » attend la confirmation ; Annuler laisse la file intacte."""
    from azimut.modules.convert.engine import SourceItem, path_key

    window._items = [SourceItem(Path("/tmp/a.jpg"), None, "image", 1_000)]
    window._keys = {path_key(window._items[0].path)}
    window._render_queue()
    assert window.btn_clear.isEnabled()
    monkeypatch.setattr(window, "confirm_clear_list", lambda: False)
    window.btn_clear.click()
    assert window._items and window._keys
    monkeypatch.setattr(window, "confirm_clear_list", lambda: True)
    window.btn_clear.click()
    assert window._items == [] and window._keys == set() and window._visible == []


def test_convert_process_buttons_use_the_countdown_guard(window):
    from azimut.ui.controls import CountdownButton
    from azimut.ui.glass import LiquidButton

    assert isinstance(window.run_button, CountdownButton)
    assert isinstance(window.btn_verify, LiquidButton)
    assert not isinstance(window.btn_verify, CountdownButton)
    assert "10 secondes" in window.run_button.toolTip()
    assert "10 secondes" not in window.btn_verify.toolTip()


def test_run_button_waits_for_queue_and_binaries(window, tmp_path):
    """« Démarrer la conversion » reste inactif sans file ou sans FFmpeg ; sans sortie, il reste cliquable."""
    from azimut.modules.convert.engine import SourceItem, path_key

    window._bins_ok = True
    window._refresh_run_state()
    assert not window.run_button.isEnabled()
    item = SourceItem(Path("/tmp/a.jpg"), None, "image", 1_000)
    window._items = [item]
    window._keys = {path_key(item.path)}
    window._out_dir = ""
    window._render_queue()
    assert window.run_button.isEnabled()               # le clic proposera de choisir une sortie
    window._set_output_dir(str(tmp_path))
    assert window.run_button.isEnabled()
    window._bins_ok = False
    window._refresh_run_state()
    assert not window.run_button.isEnabled()          # FFmpeg manquant
    window._bins_ok = True
    window._items, window._keys = [], set()
    window._render_queue()
    assert not window.run_button.isEnabled()


def test_run_without_output_shows_interactive_output_prompt(window, monkeypatch, tmp_path):
    """Sans sortie choisie, « Démarrer » montre la zone avant le décompte ; choisir un dossier arme le décompte."""
    from azimut.modules.convert.engine import SourceItem, path_key

    window._probe_timer.stop()
    window._bins_ok = True
    window._ffmpeg, window._ffprobe = Path("ffmpeg"), Path("ffprobe")
    window._locate_binaries = lambda log=True: True
    window._out_dir = ""
    item = SourceItem(Path("/tmp/a.jpg"), None, "image", 1_000)
    window._items = [item]
    window._keys = {path_key(item.path)}
    window._render_queue()
    started: list[object] = []
    monkeypatch.setattr(window, "run_worker", lambda worker, **_k: started.append(worker))
    monkeypatch.setattr(engine, "disk_shortfalls", lambda *a, **k: [])
    assert window.output_prompt.isHidden()
    assert window._action_morph._running_text == "Conversion en cours…"

    window.run_button.click()
    assert not started and not window.run_button.is_counting_down()
    assert not window.output_prompt.isHidden()
    assert window.output_prompt_title.text() == "Choisir une destination de sortie"
    assert window.output_prompt_choose.text() == "Choisir un dossier…"
    assert window.output_prompt_default.isHidden()     # fichier isolé : pas de dossier par défaut

    # Annuler le sélecteur laisse la zone ouverte et ne démarre rien.
    monkeypatch.setattr("azimut.modules.convert.window.choose_directory", lambda *a, **k: "")
    window.output_prompt_choose.click()
    assert not started and not window.run_button.is_counting_down()
    assert not window.output_prompt.isHidden()

    # La croix referme la zone ; un nouveau clic sur Démarrer la rouvre sans décompte.
    window.output_prompt_close.click()
    assert window.output_prompt.isHidden() and not started
    window.run_button.click()
    assert not window.run_button.is_counting_down()
    assert not window.output_prompt.isHidden()

    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setattr("azimut.modules.convert.window.choose_directory", lambda *a, **k: str(out))
    window.output_prompt_choose.click()
    assert not started and window._out_dir == str(out)
    assert window.output_prompt.isHidden()
    assert window.run_button.is_counting_down()
    window.run_button._finish_countdown()
    assert started and started[0]._out_dir == out


def test_output_prompt_offers_the_default_folder_for_folder_sources(window, monkeypatch, tmp_path):
    """Pour des dossiers ajoutés, la zone propose le dossier par défaut puis arme le décompte."""
    from azimut.modules.convert.engine import SourceItem, path_key

    window._probe_timer.stop()
    window._bins_ok = True
    window._ffmpeg, window._ffprobe = Path("ffmpeg"), Path("ffprobe")
    window._locate_binaries = lambda log=True: True
    window._out_dir = ""
    src = tmp_path / "Album"
    src.mkdir()
    item = SourceItem(src / "photo.jpg", src, "image", 1_000)
    window._items = [item]
    window._keys = {path_key(item.path)}
    window._render_queue()
    started: list[object] = []
    monkeypatch.setattr(window, "run_worker", lambda worker, **_k: started.append(worker))
    monkeypatch.setattr(engine, "disk_shortfalls", lambda *a, **k: [])
    window.run_button.click()
    assert not started and not window.run_button.is_counting_down()
    assert not window.output_prompt.isHidden()
    assert not window.output_prompt_default.isHidden()
    assert window.output_prompt_default.text() == "Utiliser le dossier par défaut"
    window.output_prompt_default.click()
    assert not started and window.run_button.is_counting_down()
    assert window.output_prompt.isHidden()
    window.run_button._finish_countdown()
    assert started and window.output_prompt.isHidden()
    assert started[0]._out_dir is None                  # moteur : <source>_Converted à côté du dossier


@pytest.mark.parametrize("width", [960, 1000, 1050, 1100, 1200])
def test_action_morph_start_and_cancel_stay_together_at_any_width(window, qapp, width):
    """Annuler est masqué au repos ; sa place réservée pour la capsule tient sur une ligne."""
    from PySide6.QtTest import QTest

    window._probe_timer.stop()
    window.resize(width, 700)
    window.show()
    qapp.processEvents()
    QTest.qWait(30)
    qapp.processEvents()
    run, cancel = window.run_button, window.cancel_button
    assert cancel.isHidden()
    assert window._action_morph._buttons_aligned()
    cancel.show()
    window.action_layout.activate()
    qapp.processEvents()
    assert abs(run.geometry().center().y() - cancel.geometry().center().y()) <= 2
    assert cancel.geometry().left() > run.geometry().right()
    cancel.hide()
    window.action_layout.activate()
    qapp.processEvents()


def test_convert_window_animates_running_and_cancel_through_real_run_worker(window, qapp, monkeypatch, tmp_path):
    """La vraie fenêtre Convert affiche « Conversion en cours… », garde Annuler rouge et anime l'annulation."""
    import threading
    import time

    from PySide6.QtCore import Signal
    from PySide6.QtTest import QTest

    from azimut.core.workers import BaseWorker
    import azimut.modules.convert.window as convert_window_mod
    from azimut.modules.convert.engine import SourceItem, path_key

    class BlockingConvertWorker(BaseWorker):
        job_updated = Signal(int, dict)
        status = Signal(str)
        steps_planned = Signal(list)

        def __init__(self, *_args, **_kwargs):
            super().__init__()
            self.started = threading.Event()
            self.release = threading.Event()

        def do_work(self):
            self.started.set()
            while not self.release.wait(0.02):
                self.check_cancelled()
            self.summary = "1 fichier traité"
            return None

    monkeypatch.setattr(convert_window_mod, "ConvertWorker", BlockingConvertWorker)
    window._probe_timer.stop()
    src = tmp_path / "photo.jpg"
    src.write_bytes(b"x")
    out = tmp_path / "out"
    out.mkdir()
    item = SourceItem(src, None, "image", 1)
    window.codec_tree.choose("image", "image_png")
    window._items = [item]
    window._keys = {path_key(item.path)}
    window._out_dir = str(out)
    window._ffmpeg, window._ffprobe = Path("ffmpeg"), Path("ffprobe")
    window._locate_binaries = lambda log=True: True
    window._bins_ok = True
    window._encoders = frozenset({"png"})
    window._encoders_for = Path("ffmpeg")
    window._hardware_failed = frozenset()
    window.chk_takeout.setChecked(False)
    window.codec_tree.chk_memory.setChecked(False)
    monkeypatch.setattr(engine, "disk_shortfalls", lambda *a, **k: [])
    monkeypatch.setattr(engine, "output_inside_source", lambda *a, **k: None)
    window._render_queue()
    morph = window._action_morph
    for name in ("DURATION_INTRO", "DURATION_SPLIT", "DURATION_CANCEL_MERGE",
                 "DURATION_CANCEL_EXIT", "DURATION_FADE", "FRAME_MS"):
        setattr(morph, name, 20)
    morph.CANCEL_MIN_MS = 300
    idle_description = window.run_button.accessibleDescription()
    window.resize(1200, 700)
    window.show()
    qapp.processEvents()
    QTest.qWait(30)
    worker = None
    try:
        window.run_button._countdown_ms = 40
        window.run_button.click()
        deadline = time.monotonic() + 5
        while window._worker is None and time.monotonic() < deadline:
            QTest.qWait(10)
        worker = window._worker
        assert isinstance(worker, BlockingConvertWorker)
        assert worker.started.wait(5)
        deadline = time.monotonic() + 5
        while morph.state() != "running" and time.monotonic() < deadline:
            QTest.qWait(10)
        assert morph.state() == "running" and window.is_busy()
        assert morph._running_text == "Conversion en cours…"
        assert window.run_button.text() == "Démarrer la conversion"
        assert window.run_button.accessibleName() == "Conversion en cours…"
        assert window.run_button.accessibleDescription() == "Conversion en cours…"
        assert not window.run_button.isEnabled() and window.cancel_button.isEnabled()
        assert window.cancel_button.property("kind") == "danger"
        pause = window.pause_button
        assert pause.property("kind") == "pause"
        assert pause.isVisible() and pause.graphicsEffect() is None
        assert pause.text() == "Pause" and not pause.icon().isNull()
        assert window._action_morph._buttons_aligned()
        assert window.action_layout.indexOf(pause) < window.action_layout.indexOf(window.cancel_button)
        assert (window.run_button.geometry().right() < pause.geometry().left()
                and pause.geometry().right() < window.cancel_button.geometry().left())

        window.cancel_current()
        assert worker.is_cancelled()
        assert morph.state() in ("cancel_merge", "cancelling")
        deadline = time.monotonic() + 5
        while morph.state() != "idle" and time.monotonic() < deadline:
            QTest.qWait(10)
        assert morph.state() == "idle" and not window.is_busy()
        assert window.run_button.isEnabled() and not window.cancel_button.isEnabled()
        assert window.cancel_button.property("kind") == "secondary"
        assert window.run_button.accessibleName() == ""
        assert window.run_button.accessibleDescription() == idle_description
        assert window.pause_button.isHidden() and window.pause_button.graphicsEffect() is None
        assert window.pause_button.text() == "Pause"
        assert "annulé" in window.log_panel.toPlainText().lower()
    finally:
        if worker is not None and worker.isRunning():
            worker.release.set()
            worker.wait(3000)


def test_import_scan_uses_action_bar_cancel_and_has_no_dedicated_button(
        window, qapp, monkeypatch, tmp_path):
    """L'analyse des fichiers n'a pas de bouton dédié : Annuler reste dans la barre d'actions."""
    import threading
    import time

    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    from azimut.core.workers import BaseWorker
    import azimut.modules.convert.window as convert_window_mod
    from azimut.ui.controls import HoldConfirmButton

    class BlockingScanWorker(BaseWorker):
        def __init__(self, *_args, **_kwargs):
            super().__init__()
            self.started = threading.Event()
            self.release = threading.Event()

        def do_work(self):
            self.started.set()
            while not self.release.wait(0.02):
                self.check_cancelled()
            return []

    monkeypatch.setattr(convert_window_mod, "ScanWorker", BlockingScanWorker)
    window._probe_timer.stop()
    window.resize(1100, 700)
    window.show()
    qapp.processEvents()
    source = tmp_path / "photo.jpg"
    source.write_bytes(b"x")
    progress = window.drop.import_progress
    progress.entry_ms = progress.morph_ms = progress.restore_ms = 20
    worker = None
    try:
        window.open_paths([str(source)])
        worker = window._worker
        assert isinstance(worker, BlockingScanWorker)
        assert worker.started.wait(3)
        QTest.qWait(10)
        assert window._analysis_mode == "scan" and progress.is_importing()
        assert not hasattr(window, "_scan_cancel_button")
        assert not window.drop.findChildren(HoldConfirmButton)
        assert progress.bar.isVisible()
        assert progress.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        cancel = window.cancel_button
        assert cancel.isVisible() and not cancel.isHidden() and cancel.isEnabled()
        assert cancel.text() == "Annuler"
        cancel._hold_ms = 60
        centre = cancel.rect().center()
        QTest.mousePress(cancel, Qt.MouseButton.LeftButton, pos=centre)
        QTest.qWait(180)
        QTest.mouseRelease(cancel, Qt.MouseButton.LeftButton, pos=centre)
        deadline = time.monotonic() + 3
        while window.is_busy() and time.monotonic() < deadline:
            QTest.qWait(10)
        assert not window.is_busy() and worker.is_cancelled()
        # L'annulation hors décompte rejoue la capsule « Annulation demandée… ».
        morph = window._action_morph
        assert morph.state() in ("cancel_merge", "cancelling")
        deadline = time.monotonic() + 5
        while morph.state() != "idle" and time.monotonic() < deadline:
            QTest.qWait(10)
        assert morph.state() == "idle"
        assert window._analysis_mode is None
        assert not progress.is_importing() and not progress.is_completed()
        assert progress.isHidden() and progress.done_label.isHidden()
        assert cancel.isHidden() and not cancel.isEnabled()
        assert cancel.property("kind") == "secondary"
        assert "Importation terminée" not in window.log_panel.toPlainText()
    finally:
        if worker is not None and worker.isRunning():
            worker.release.set()
            worker.wait(3000)


def test_import_scan_escape_cancels_with_action_bar_cancel(window, qapp, monkeypatch, tmp_path):
    """Échap annule aussi le parcours, avec le bouton Annuler standard dans la barre."""
    import threading
    import time

    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    from azimut.core.workers import BaseWorker
    import azimut.modules.convert.window as convert_window_mod

    class BlockingScanWorker(BaseWorker):
        def __init__(self, *_args, **_kwargs):
            super().__init__()
            self.started = threading.Event()
            self.release = threading.Event()

        def do_work(self):
            self.started.set()
            while not self.release.wait(0.02):
                self.check_cancelled()
            return []

    monkeypatch.setattr(convert_window_mod, "ScanWorker", BlockingScanWorker)
    window._probe_timer.stop()
    window.resize(1100, 700)
    window.show()
    qapp.processEvents()
    source = tmp_path / "photo.jpg"
    source.write_bytes(b"x")
    progress = window.drop.import_progress
    progress.entry_ms = progress.morph_ms = progress.restore_ms = 20
    worker = None
    try:
        window.open_paths([str(source)])
        worker = window._worker
        assert isinstance(worker, BlockingScanWorker)
        assert worker.started.wait(3)
        QTest.qWait(10)
        assert window._analysis_mode == "scan" and progress.is_importing()
        assert window.cancel_button.isVisible() and window.cancel_button.isEnabled()
        window.table.setFocus()
        QTest.keyClick(window, Qt.Key.Key_Escape)
        deadline = time.monotonic() + 3
        while window.is_busy() and time.monotonic() < deadline:
            QTest.qWait(10)
        assert not window.is_busy() and worker.is_cancelled()
        # L'annulation hors décompte rejoue la capsule « Annulation demandée… ».
        morph = window._action_morph
        assert morph.state() in ("cancel_merge", "cancelling")
        deadline = time.monotonic() + 5
        while morph.state() != "idle" and time.monotonic() < deadline:
            QTest.qWait(10)
        assert morph.state() == "idle"
        assert window._analysis_mode is None
        assert not progress.is_importing() and not progress.is_completed()
        assert progress.isHidden() and progress.done_label.isHidden()
        assert window.cancel_button.isHidden() and not window.cancel_button.isEnabled()
        assert window.cancel_button.property("kind") == "secondary"
        assert "Importation terminée" not in window.log_panel.toPlainText()
    finally:
        if worker is not None and worker.isRunning():
            worker.release.set()
            worker.wait(3000)


def test_audio_analysis_cancel_button_sits_beside_progress_bar(window, qapp, monkeypatch, tmp_path):
    """Pendant l'analyse du son, « Annuler l'analyse du son » remplace Annuler à droite de la barre."""
    import threading
    import time

    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    from azimut.core.workers import BaseWorker
    import azimut.modules.convert.window as convert_window_mod
    from azimut.modules.convert.engine import SourceItem, path_key
    from azimut.ui.controls import HoldConfirmButton

    class BlockingChannelWorker(BaseWorker):
        def __init__(self, *_args, **_kwargs):
            super().__init__()
            self.started = threading.Event()
            self.release = threading.Event()

        def do_work(self):
            self.progress.emit(1, 3, "video.mkv")
            self.started.set()
            while not self.release.wait(0.02):
                self.check_cancelled()
            return None

    monkeypatch.setattr(convert_window_mod, "ChannelScanWorker", BlockingChannelWorker)
    window._probe_timer.stop()
    window.resize(1100, 700)
    window.show()
    qapp.processEvents()
    window._bins_ok = True
    window._ffmpeg, window._ffprobe = Path("ffmpeg"), Path("ffprobe")
    source = tmp_path / "video.mkv"
    source.write_bytes(b"0" * 1000)
    item = SourceItem(source, None, "video", 1000)
    window._items = [item]
    window._keys = {path_key(item.path)}
    if not window.chk_mono.isChecked():
        window.chk_mono.blockSignals(True)
        window.chk_mono.setChecked(True)
        window.chk_mono.blockSignals(False)
    window._render_queue()
    window._mono_cancel_button.REVEAL_MS = 20
    worker = None
    try:
        window._start_mono_scan()
        worker = window._worker
        assert isinstance(worker, BlockingChannelWorker)
        assert worker.started.wait(3)
        button = window._mono_cancel_button
        deadline = time.monotonic() + 2
        while (window.progress_bar.isHidden() or button.isHidden()
               or button.width() < button.sizeHint().width()) and time.monotonic() < deadline:
            QTest.qWait(10)
        assert window._analysis_mode == "mono"
        assert window.cancel_button.isHidden()
        assert isinstance(button, HoldConfirmButton)
        assert button.text() == "Annuler l'analyse du son"
        assert button.property("kind") == "danger"
        assert button.accessibleName() == "Annuler l'analyse du son"
        assert "Maintenez" in button.toolTip()
        assert button.isVisible() and button.isEnabled() and button.parent() is window.action_bar
        assert window.progress_bar.isVisible()
        assert (window.progress_bar.value(), window.progress_bar.maximum()) == (1, 3)
        assert button.x() >= window.progress_bar.geometry().right() + 1
        assert abs(button.geometry().center().y() - window.progress_bar.geometry().center().y()) <= 2
        button._hold_ms = 60
        QTest.mousePress(button, Qt.MouseButton.LeftButton, pos=button.rect().center())
        QTest.qWait(180)
        QTest.mouseRelease(button, Qt.MouseButton.LeftButton, pos=button.rect().center())
        deadline = time.monotonic() + 3
        while window.is_busy() and time.monotonic() < deadline:
            QTest.qWait(10)
        assert not window.is_busy() and worker.is_cancelled()
        assert window._analysis_mode is None
        assert button.isHidden() and window.progress_bar.isHidden()
        assert window.cancel_button.isHidden() and not window.cancel_button.isEnabled()
        assert "annulé" in window.log_panel.toPlainText().lower()
    finally:
        if worker is not None and worker.isRunning():
            worker.release.set()
            worker.wait(3000)


def test_pause_button_uses_pause_colour_and_toggles_icon(window):
    """Pause garde sa couleur dédiée ; le libellé et l'icône passent à Reprendre/Lecture."""
    from azimut.ui import icons

    pause = window.pause_button
    assert pause.property("kind") == "pause"
    assert not pause.icon().isNull() and icons.icon_name(pause.icon()) == "pause"
    # L'ordre de tabulation suit l'ordre visuel : Démarrer → Pause → Annuler.
    chain, widget = [], window.run_button.nextInFocusChain()
    while widget is not window.run_button and len(chain) < 300:
        chain.append(widget)
        widget = widget.nextInFocusChain()
    assert chain.index(pause) < chain.index(window.cancel_button)

    class PauseProbe:
        paused = False

        def is_paused(self) -> bool:
            return self.paused

        def pause(self) -> None:
            self.paused = True

        def resume(self) -> None:
            self.paused = False

    probe = PauseProbe()
    window._worker = probe
    try:
        window._toggle_pause()
        assert probe.is_paused()
        assert pause.text() == "Reprendre" and pause.property("kind") == "pause"
        assert icons.icon_name(pause.icon()) == "play"
        window._toggle_pause()
        assert not probe.is_paused()
        assert pause.text() == "Pause" and pause.property("kind") == "pause"
        assert icons.icon_name(pause.icon()) == "pause"
    finally:
        window._worker = None


def test_output_prompt_follows_queue_changes(window, tmp_path):
    """La zone ouverte suit la file : option par défaut masquée en file mixte, zone fermée si vidée."""
    from azimut.modules.convert.engine import SourceItem, path_key

    window._probe_timer.stop()
    window._out_dir = ""
    album = tmp_path / "Album"
    album.mkdir()
    folder_item = SourceItem(album / "photo.jpg", album, "image", 1_000)
    window._items = [folder_item]
    window._keys = {path_key(folder_item.path)}
    window._render_queue()
    window._show_output_prompt()
    assert not window.output_prompt.isHidden() and not window.output_prompt_default.isHidden()

    isolated = SourceItem(tmp_path / "seul.jpg", None, "image", 1_000)
    window._items = [folder_item, isolated]
    window._keys = {path_key(folder_item.path), path_key(isolated.path)}
    window._render_queue()
    assert not window.output_prompt.isHidden() and window.output_prompt_default.isHidden()

    window._items, window._keys = [], set()
    window._render_queue()
    assert window.output_prompt.isHidden()


def test_adding_folder_and_file_keeps_output_empty(window, tmp_path, monkeypatch):
    """Un ancien dossier mémorisé ne doit pas préremplir la sortie après un ajout."""
    old = tmp_path / "Ancien"
    old.mkdir()
    window.prefs.set("output_dir", str(old))
    window._out_dir = ""
    window._refresh_out_button()
    folder = tmp_path / "Album"
    folder.mkdir()
    (folder / "photo.jpg").write_bytes(b"x")
    single = tmp_path / "seul.jpg"
    single.write_bytes(b"x")
    for path in (folder, single):
        items = engine.scan_inputs([str(path)]).items
        assert items
        window._on_scanned(items)
        assert window._out_dir == ""
        assert window.btn_out.text() == "Sortie…"
    assert window.prefs.get("output_dir") == str(old)
    # Un choix explicite ne reste pas après un vidage complet de la file.
    chosen = tmp_path / "Choisi"
    chosen.mkdir()
    window._set_output_dir(str(chosen))
    monkeypatch.setattr(window, "confirm_clear_list", lambda: True)
    window._on_clear()
    assert window._items == []
    assert window._out_dir == "" and window.btn_out.text() == "Sortie…"
    assert window.prefs.get("output_dir") == ""
    window._on_scanned(engine.scan_inputs([str(folder)]).items)
    assert window._out_dir == "" and window.btn_out.text() == "Sortie…"
    # Retirer le dernier élément vide aussi la sortie.
    window._set_output_dir(str(chosen))
    window.table.selectRow(0)
    window._on_remove()
    assert window._items == []
    assert window._out_dir == "" and window.btn_out.text() == "Sortie…"
    # Décocher « Copier aussi les autres fichiers » peut aussi vider la file.
    window._set_output_dir(str(chosen))
    other = folder / "notes.pdf"
    other.write_bytes(b"x")
    window._items = [engine.SourceItem(other, folder, engine.OTHER_KIND, 1)]
    window._keys = {engine.path_key(other)}
    window._render_queue()
    window._on_copy_others_toggled(False)
    assert window._items == []
    assert window._out_dir == "" and window.btn_out.text() == "Sortie…"


def test_output_dir_button_sets_and_resets_path(window, monkeypatch, tmp_path):
    out = tmp_path / "Dossier de Sortie"
    out.mkdir()
    monkeypatch.setattr("azimut.modules.convert.window.choose_directory", lambda *args, **kwargs: str(out))
    window._choose_output_dir()
    assert window._out_dir == str(out)
    assert window.prefs.get("output_dir") == str(out)
    assert str(out) in window.btn_out.toolTip()
    # Le libellé est volontairement élidé au milieu (180 px, _refresh_out_button) : la coupure
    # dépend des métriques de police de l'OS. On vérifie donc le préfixe et la fin du nom.
    assert window.btn_out.text().startswith("Sortie : ")
    assert window.btn_out.text().endswith("Sortie")
    window._set_output_dir("")
    assert window._out_dir == ""
    assert window.prefs.get("output_dir") == ""
    assert "dossier par défaut" in window.btn_out.toolTip()
    assert window.btn_out.text() == "Sortie…"


def test_large_threshold_menu_and_labels(window):
    from azimut.modules.convert.window import LARGE_MB_PRESETS, _threshold_label

    assert [mb for mb, _action in window._large_actions] == list(LARGE_MB_PRESETS)
    assert _threshold_label(50) == "50 Mo"
    assert _threshold_label(1024) == "1 Go"
    assert _threshold_label(1536) == "1536 Mo"
    window.cmb_filter.setCurrentIndex(4)
    window._large_actions[3][1].trigger()          # 100 Mo
    assert window._large_mb == 100 and window.btn_large.text() == "≥ 100 Mo"
    window._large_actions[6][1].trigger()          # 1 Go
    assert window.btn_large.text() == "≥ 1 Go"


def test_queue_column_shows_format_and_quality(window):
    from azimut.modules.convert.window import _format_text
    assert _format_text(window._profile("image")) == "AVIF — CRF 39 · preset 4"
    assert _format_text(window._profile("audio")) == "MP3 — 192 kbit/s"


# ── Débit audio, FLAC, résumé, migration ─────────────────────────────────────
def test_audio_bitrate_override_is_clamped():
    mp3 = profiles.get_profile("audio_mp3")
    assert apply_overrides(mp3, Overrides(bitrate=256)).audio_bitrate == "256k"
    assert apply_overrides(mp3, Overrides(bitrate=999)).audio_bitrate == "320k"
    assert apply_overrides(mp3, Overrides(bitrate=1)).audio_bitrate == "32k"
    assert apply_overrides(profiles.get_profile("audio_opus"), Overrides(bitrate=16)).audio_bitrate == "16k"
    # vidéo : le débit concerne la piste audio
    assert apply_overrides(profiles.get_profile("video_mp4_h264"), Overrides(bitrate=96)).audio_bitrate == "96k"
    assert advanced.bitrate_range(profiles.get_profile("audio_flac")) is None


def test_flac_preset_is_the_compression_level():
    flac = profiles.get_profile("audio_flac")
    assert advanced.preset_choices(flac) == advanced.FLAC_LEVELS
    assert apply_overrides(flac, Overrides(preset="12")).preset == "12"
    assert apply_overrides(flac, Overrides(preset="99")).preset == "5"        # invalide : ignoré
    assert advanced.crf_range(flac) is None and advanced.quality_range(flac) is None


def test_describe_and_overrides_diff():
    assert advanced.describe(profiles.get_profile("image_jpeg")) == "qualité 3"
    assert advanced.describe(profiles.get_profile("audio_flac")) == "niveau 5"
    base = profiles.get_profile("video_webm_av1")
    assert advanced.overrides_diff(base, Overrides(crf=40, preset="4", bitrate=128)) == {}
    assert advanced.overrides_diff(base, Overrides(crf=30, preset="4", bitrate=160)) == {"crf": 30, "bitrate": 160}


def test_overrides_bitrate_roundtrip():
    ov = Overrides(crf=33, bitrate=192)
    assert Overrides.from_dict(ov.to_dict()) == ov and not ov.is_empty()
    assert not Overrides(bitrate=96).is_empty()


def test_legacy_profiles_are_gone_and_mapped():
    ids = {p.id for p in profiles.PROFILES}
    assert len(ids) == len(profiles.PROFILES)
    for old, (new, implied) in profiles.LEGACY_PROFILES.items():
        assert old not in ids and new in ids
        assert set(implied) <= {"crf", "preset", "quality", "bitrate"}


def test_migrate_legacy_keeps_choice_and_custom_values():
    sel, store = advanced.migrate_legacy(
        {"image": "image_avif_hq", "video": "video_webm_max", "audio": "audio_mp3"},
        {"image_avif_hq": {"crf": 20}, "image_avif_small": {"crf": 10}, "audio_mp3": {"bitrate": 256}})
    assert sel == {"image": "image_avif", "video": "video_webm_av1", "audio": "audio_mp3"}
    assert store == {"image_avif": {"crf": 20}, "video_webm_av1": {"preset": "2"}, "audio_mp3": {"bitrate": 256}}
    sel, store = advanced.migrate_legacy({"image": "image_avif_hq"}, {})
    assert sel == {"image": "image_avif"} and store == {"image_avif": {"crf": 25}}      # valeur implicite du HQ
    sel, store = advanced.migrate_legacy({"image": "image_webp"}, {"image_webp": {"quality": 90}})
    assert sel == {"image": "image_webp"} and store == {"image_webp": {"quality": 90}}   # rien à migrer


def test_auto_parallel_follows_cores_and_threads():
    assert advanced.auto_parallel("video", 0, cpu_count=32) == 1        # l'encodeur vidéo utilise déjà tout
    assert advanced.auto_parallel("copy", 0, cpu_count=8) == 4
    assert advanced.auto_parallel("copy", 0, cpu_count=2) == 2
    assert advanced.auto_parallel("audio", 0, cpu_count=8) == 4
    assert advanced.auto_parallel("audio", 0, cpu_count=2) == 1
    assert advanced.auto_parallel("image", 0, cpu_count=8) == 4
    assert advanced.auto_parallel("image", 0, cpu_count=4) == 2
    assert advanced.auto_parallel("image", 4, cpu_count=8) == 2         # threads manuels : cœurs partagés
    assert advanced.auto_parallel("image", 8, cpu_count=8) == 1
    assert advanced.auto_parallel("image", 64, cpu_count=8) == 1
    assert advanced.auto_parallel("image", 0, cpu_count=1) == 1
    assert advanced.clamp_parallel(9, "video") == advanced.MAX_PARALLEL_VIDEO
    assert advanced.clamp_parallel(9) == 9                              # hors vidéo : plafond global


def test_auto_parallel_allows_two_videos_only_with_hardware_encoder():
    assert advanced.auto_parallel("video", 0, cpu_count=32) == 1
    assert advanced.auto_parallel("video", 0, cpu_count=32, hardware_video=True) == 2
    assert advanced.parallel_counts("auto", None, threads=0, cpu_count=8)["video"] == 1
    assert advanced.parallel_counts("auto", None, threads=0, cpu_count=8,
                                    hardware_video=True)["video"] == 2
    # Le mode manuel garde le choix de l'utilisateur, même avec un encodeur matériel.
    assert advanced.parallel_counts("manual", {"video": 1}, cpu_count=8,
                                    hardware_video=True)["video"] == 1


def test_parallel_counts_auto_and_manual():
    assert advanced.parallel_counts("auto", None, threads=2, cpu_count=8) == {
        "copy": 4, "image": 4, "audio": 4, "video": 1}
    manual = advanced.parallel_counts("manual", {"image": 3, "video": 99}, cpu_count=8)
    assert manual == {"copy": 1, "image": 3, "audio": 1, "video": advanced.MAX_PARALLEL_VIDEO}


def test_worker_shares_cores_per_family():
    from azimut.modules.convert.workers import ConvertWorker
    profs = {k: profiles.default_profile(k) for k in profiles.KINDS}
    w = ConvertWorker([], profs, None, Path("ffmpeg"), Path("ffprobe"), ALL_ENC,
                      parallel_by_kind={"image": 4, "video": 1})
    assert w._parallel_by_kind == {"copy": 1, "image": 4, "audio": 1, "video": 1}
    assert w._profiles["image"].threads == advanced.auto_threads(4)
    assert w._profiles["video"].threads == advanced.default_video_threads()
    assert w._profiles["audio"].threads == 0


def test_worker_shares_cores_when_parallel():
    from azimut.modules.convert.workers import ConvertWorker
    profs = {k: profiles.default_profile(k) for k in profiles.KINDS}
    w = ConvertWorker([], profs, None, Path("ffmpeg"), Path("ffprobe"), ALL_ENC, parallel=2)
    assert w._profiles["video"].threads >= 1 and w._profiles["audio"].threads == 0
    w1 = ConvertWorker([], profs, None, Path("ffmpeg"), Path("ffprobe"), ALL_ENC)
    # un seul fichier à la fois : « Auto » = threads vidéo bornés (la RAM d'un encodeur AV1 croît avec eux)
    assert w1._profiles["video"].threads == advanced.default_video_threads()
    assert w1._profiles["image"].threads == 0 and w1._profiles["audio"].threads == 0
    fixed = {k: advanced.apply_overrides(p, None, threads=5) for k, p in profs.items()}
    assert ConvertWorker([], fixed, None, Path("ffmpeg"), Path("ffprobe"), ALL_ENC)._profiles["video"].threads == 5


def test_default_video_threads_bounds():
    assert advanced.default_video_threads(1) == 2 and advanced.default_video_threads(8) == 4
    assert advanced.default_video_threads(64) == 6


def test_convert_table_shows_file_date_and_size_after(tmp_path, qapp):
    """La file affiche la date du fichier et la taille de sortie, juste après la taille source."""
    from azimut.modules.convert.engine import SourceItem
    from azimut.modules.convert.window import COLUMNS, ConvertWindow

    keys = [column.key for column in COLUMNS]
    assert "date" in keys
    assert keys.index("size_out") == keys.index("size") + 1
    win = ConvertWindow()
    win._probe_timer.stop()
    try:
        source = tmp_path / "photo.jpg"
        source.write_bytes(b"x" * 128)
        item = SourceItem(source, None, "image", 128)
        win._items = [item]
        win._render_queue()
        row = win.table.data_model.rows()[0]
        assert row["date"] == datetime.fromtimestamp(source.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
        assert row["size_out"] == ""
        win._on_job_updated(0, {"size_out": 64})
        row = win.table.data_model.rows()[0]
        assert row["_sort_size_out"] == 64 and row["size_out"]
        # Un changement de filtre reconstruit les lignes : la taille finale reste connue.
        win._render_queue()
        assert win.table.data_model.rows()[0]["_sort_size_out"] == 64
    finally:
        win.close()
        win.deleteLater()


def test_worker_announces_size_for_a_skipped_kept_source(tmp_path):
    """Une source conservée d'un passage précédent a une copie, pas de destination : sa taille compte."""
    from azimut.modules.convert.engine import Job, SourceItem
    from azimut.modules.convert.workers import ConvertOptions, ConvertWorker

    source = tmp_path / "photo.jpg"
    source.write_bytes(b"1234567")
    copy_dest = tmp_path / "out" / source.name
    copy_dest.parent.mkdir()
    copy_dest.write_bytes(b"1234567")
    item = SourceItem(source, None, "image", 7)
    profs = {k: profiles.default_profile(k) for k in profiles.KINDS}
    worker = ConvertWorker([item], profs, tmp_path / "out", Path("ffmpeg"), Path("ffprobe"),
                           ALL_ENC, options=ConvertOptions(memory_guard=False))
    job = Job(0, item, profs["image"], dest=tmp_path / "out" / "photo_avif.avif", copy_dest=copy_dest)
    seen: list[tuple[int, dict]] = []
    worker.job_updated.connect(lambda index, values: seen.append((index, dict(values))))
    worker._publish_output_size(job)
    assert seen == [(0, {"size_out": 7})]


def test_worker_announces_output_size_after_a_copy(tmp_path):
    """La colonne « Taille après » reçoit la taille réelle, même pour un fichier simplement copié."""
    from azimut.modules.convert.engine import OTHER_KIND, Job, SourceItem
    from azimut.modules.convert.workers import ConvertOptions, ConvertWorker

    source = tmp_path / "document.pdf"
    source.write_bytes(b"hello")
    target = tmp_path / "out" / "document.pdf"
    item = SourceItem(source, None, OTHER_KIND, 5)
    profs = {k: profiles.default_profile(k) for k in profiles.KINDS}
    profs[OTHER_KIND] = profiles.COPY_PROFILE
    worker = ConvertWorker([item], profs, tmp_path / "out", Path("ffmpeg"), Path("ffprobe"),
                           ALL_ENC, options=ConvertOptions(memory_guard=False))
    job = Job(0, item, profiles.COPY_PROFILE, dest=target, copy_dest=target)
    seen: list[tuple[int, dict]] = []
    worker.job_updated.connect(lambda index, values: seen.append((index, dict(values))))
    assert worker._convert_one(job) == "copied"
    assert target.read_bytes() == b"hello"
    assert any(values.get("size_out") == 5 for _index, values in seen)


def test_settings_panel_retracts_to_a_rail_and_returns_on_click(qapp):
    """Pendant la conversion, le panneau se replie ; un clic sur le rail le rouvre."""
    from azimut.modules.convert.window import ConvertWindow

    win = ConvertWindow()
    win._probe_timer.stop()
    try:
        win.resize(1180, 780)
        win.show()
        qapp.processEvents()
        win._conversion_active = True
        win._retract_settings_panel()
        assert win.side_dock is not None and win.side_dock.isHidden()
        assert win._rail_dock is not None and not win._rail_dock.isHidden()
        assert win._collapse_settings.isHidden()
        win._settings_rail.click()
        assert not win.side_dock.isHidden()
        assert win._rail_dock.isHidden()
        assert not win._collapse_settings.isHidden()
        assert win._collapse_settings.hasFocus()
        win._collapse_settings.click()
        assert win.side_dock.isHidden()
        assert not win._rail_dock.isHidden()
        assert win._collapse_settings.isHidden()
        win._settings_rail.click()
        assert not win.side_dock.isHidden()
        win._after_worker()
        assert not win.side_dock.isHidden()
        assert win._rail_dock.isHidden()
        assert win._collapse_settings.isHidden()
    finally:
        win.close()
        win.deleteLater()


def test_convert_queue_bar_wraps_instead_of_clipping_labels(qapp):
    """À 150 %, la barre de la file passe à la ligne : aucun libellé n'est coupé à droite."""
    from PySide6.QtTest import QTest

    from azimut.modules.convert.window import ConvertWindow
    from azimut.ui.theme import ThemeManager

    manager = ThemeManager.instance()
    previous_zoom, previous_theme = manager.zoom(), manager.theme()
    win = ConvertWindow()
    win._probe_timer.stop()
    try:
        manager.set_zoom(1.5)
        win.resize(1250, 800)
        win.show()
        qapp.processEvents()
        QTest.qWait(30)
        qapp.processEvents()
        controls = (win.cmb_filter, win.btn_large, win.btn_remove, win.btn_clear, win.btn_focus)
        for control in controls:
            assert control.width() >= control.sizeHint().width(), control.objectName()

        # Le libellé de Plein écran change en cours de route : la barre lui fait place.
        hinted = win.btn_focus.sizeHint().width()
        win.btn_focus.setText("Quitter le plein écran")
        win.btn_focus.updateGeometry()
        qapp.processEvents()
        assert win.btn_focus.width() >= win.btn_focus.sizeHint().width() > hinted
    finally:
        win.close()
        manager.set_theme(previous_theme)
        manager.set_zoom(previous_zoom)


def test_convert_fullscreen_folds_the_header_and_drop_zone(tmp_path, qapp):
    """« Plein écran » replie la préparation et le panneau ; Échap les rend."""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    from azimut.modules.convert.engine import SourceItem
    from azimut.modules.convert.window import ConvertWindow

    win = ConvertWindow()
    win._probe_timer.stop()
    try:
        source = tmp_path / "photo.jpg"
        source.write_bytes(b"x" * 32)
        win._items = [SourceItem(source, None, "image", 32)]
        win._render_queue()
        win.resize(1180, 780)
        win.show()
        qapp.processEvents()
        assert win.btn_focus.isEnabled()

        win._set_focus_mode(True)
        assert win._focus_mode and win.isFullScreen()
        assert win.header.isHidden() and win.drop.isHidden()
        assert win.side_dock is not None and win.side_dock.isHidden()
        assert win._rail_dock is not None and not win._rail_dock.isHidden()
        assert win.btn_focus.text() == "Quitter le plein écran"

        QTest.keyClick(win, Qt.Key.Key_Escape)
        qapp.processEvents()
        QTest.qWait(30)
        assert not win._focus_mode and not win.isFullScreen()
        assert not win.header.isHidden() and not win.drop.isHidden()
        assert not win.side_dock.isHidden() and win._rail_dock.isHidden()
        assert win.btn_focus.text() == "Plein écran"
    finally:
        win.close()
        win.deleteLater()


def test_convert_f11_and_the_button_toggle_fullscreen(tmp_path, qapp):
    """F11 entre dans le mode ; le bouton en sort."""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    from azimut.modules.convert.engine import SourceItem
    from azimut.modules.convert.window import ConvertWindow

    win = ConvertWindow()
    win._probe_timer.stop()
    try:
        source = tmp_path / "photo.png"
        source.write_bytes(b"x" * 32)
        win._items = [SourceItem(source, None, "image", 32)]
        win._render_queue()
        win.resize(1180, 780)
        win.show()
        qapp.processEvents()
        win.table.setFocus()
        QTest.keyClick(win, Qt.Key.Key_F11)
        qapp.processEvents()
        QTest.qWait(30)
        assert win._focus_mode and win.isFullScreen()
        assert "F11" in win.btn_focus.toolTip()
        assert any("F11" in shortcut for shortcut, _label in win._help_shortcuts())

        win.btn_focus.click()
        qapp.processEvents()
        QTest.qWait(30)
        assert not win._focus_mode and not win.isFullScreen()
        assert not win.header.isHidden()
    finally:
        win.close()
        win.deleteLater()


def test_convert_escape_leaves_fullscreen_without_cancelling(tmp_path, qapp):
    """Échap quitte le plein écran, même pendant une conversion : Annuler reste le seul arrêt."""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    from azimut.modules.convert.engine import SourceItem
    from azimut.modules.convert.window import ConvertWindow

    win = ConvertWindow()
    win._probe_timer.stop()
    cancelled: list[bool] = []
    try:
        source = tmp_path / "photo.jpg"
        source.write_bytes(b"x" * 32)
        win._items = [SourceItem(source, None, "image", 32)]
        win._render_queue()
        win.resize(1180, 780)
        win.show()
        qapp.processEvents()
        win._set_focus_mode(True)
        assert win._focus_mode
        win.is_busy = lambda: True                 # simule un lot en cours
        win.cancel_current = lambda: cancelled.append(True)
        QTest.keyClick(win, Qt.Key.Key_Escape)
        qapp.processEvents()
        QTest.qWait(30)
        assert not win._focus_mode
        assert cancelled == []
    finally:
        win.close()
        win.deleteLater()


def test_convert_empty_queue_keeps_fullscreen_disabled(qapp):
    """Sans fichier, le bouton Plein écran reste inactif et le mode ne s'ouvre pas."""
    from azimut.modules.convert.window import ConvertWindow

    win = ConvertWindow()
    win._probe_timer.stop()
    try:
        win.show()
        qapp.processEvents()
        assert not win.btn_focus.isEnabled()
        win._set_focus_mode(True)
        assert not win._focus_mode
    finally:
        win.close()
        win.deleteLater()


def test_convert_fullscreen_keeps_the_rail_until_the_batch_ends(tmp_path, qapp):
    """Sortir du plein écran pendant un lot laisse le rail ; la fin du lot rend le panneau."""
    from azimut.modules.convert.engine import SourceItem
    from azimut.modules.convert.window import ConvertWindow

    win = ConvertWindow()
    win._probe_timer.stop()
    try:
        source = tmp_path / "photo.jpg"
        source.write_bytes(b"x" * 32)
        win._items = [SourceItem(source, None, "image", 32)]
        win._render_queue()
        win.resize(1180, 780)
        win.show()
        qapp.processEvents()
        win._conversion_active = True
        win._set_focus_mode(True)
        assert win.side_dock is not None and win.side_dock.isHidden()
        win._set_focus_mode(False)
        assert win.side_dock.isHidden()
        assert win._rail_dock is not None and not win._rail_dock.isHidden()
        win._after_worker()
        assert not win.side_dock.isHidden()
        assert win._rail_dock.isHidden()
    finally:
        win.close()
        win.deleteLater()
