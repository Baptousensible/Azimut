#!/usr/bin/env python3
"""Banc de mesure d'Azimut Convert.

Génère des médias synthétiques dans un dossier temporaire, construit les commandes avec le vrai
moteur (`engine.build_command`) et mesure le temps et la taille. Aucun fichier n'est écrit dans le
dépôt.

    python tools/bench_convert.py            # jeu rapide (quelques dizaines de secondes)
    python tools/bench_convert.py --full     # jeu de l'audit (photo 6 Mpx, 1080p 10 s, audio 60 s)
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from azimut.modules.convert import engine, profiles  # noqa: E402


def ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)


def encoders() -> frozenset[str]:
    out = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], check=False,
                         capture_output=True, text=True).stdout
    return frozenset(engine.parse_encoders(out))


def make_media(base: Path, full: bool) -> tuple[Path, Path, Path, float, float]:
    photo, clip, audio = base / "photo.jpg", base / "clip.mp4", base / "audio.wav"
    size = "3000x2000" if full else "1600x1200"
    ffmpeg("-f", "lavfi", "-i", f"testsrc2=s={size}",
           "-vf", "noise=alls=12:allf=t+u,gblur=sigma=0.4", "-frames:v", "1", "-q:v", "2", str(photo))
    vdur = 10.0 if full else 3.0
    ffmpeg("-f", "lavfi", "-i", f"testsrc2=s=1920x1080:r=30:d={vdur:g}",
           "-f", "lavfi", "-i", f"sine=frequency=440:duration={vdur:g}",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-c:a", "aac", "-shortest", str(clip))
    adur = 60.0 if full else 10.0
    ffmpeg("-f", "lavfi", "-i", f"sine=frequency=220:duration={adur:g}:sample_rate=44100",
           "-ac", "2", "-c:a", "pcm_s16le", str(audio))
    return photo, clip, audio, vdur, adur


def measure(label: str, profile: profiles.Profile, source: Path, out_dir: Path,
            known: frozenset[str], duration: float | None = None) -> tuple[str, str, str, str, str]:
    out = out_dir / ("bench" + profile.out_ext)
    try:
        cmd = engine.build_command(profile, source, out, encoders=known)
    except engine.EncoderMissingError:
        return (label, "absent", "—", "—", "—")
    start = time.perf_counter()
    res = subprocess.run(cmd, check=False, capture_output=True, text=True)
    elapsed = time.perf_counter() - start
    if res.returncode != 0:
        return (label, f"échec {res.returncode}", "—", "—", "—")
    size_in = source.stat().st_size
    size_out = out.stat().st_size
    speed = f"{duration / elapsed:.2f}×" if duration else "—"
    return (label, f"{elapsed:.2f} s", f"{size_in / 1e6:.2f} Mo", f"{size_out / 1e6:.2f} Mo", speed)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--full", action="store_true", help="jeu de l'audit (plus long)")
    args = parser.parse_args()
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        print("ffmpeg et ffprobe sont requis.", file=sys.stderr)
        return 2
    known = encoders()
    with tempfile.TemporaryDirectory(prefix="azimut-bench-") as tmp:
        base = Path(tmp)
        photo, clip, audio, vdur, adur = make_media(base, args.full)
        out = base / "out"
        out.mkdir()
        av1 = replace(profiles.get_profile("video_webm_av1"), preset="8")
        rows = [
            measure("AVIF CRF 39", profiles.get_profile("image_avif"), photo, out, known),
            measure("JPEG qualité 3", profiles.get_profile("image_jpeg"), photo, out, known),
            measure("PNG niveau 6", profiles.get_profile("image_png"), photo, out, known),
            measure("H.264 CRF 23", profiles.get_profile("video_mp4_h264"), clip, out, known, vdur),
            measure("H.265 CRF 26", profiles.get_profile("video_mp4_h265"), clip, out, known, vdur),
            measure("AV1 preset 8", av1, clip, out, known, vdur),
            measure("FLAC niveau 5", profiles.get_profile("audio_flac"), audio, out, known, adur),
            measure("Opus 128k", profiles.get_profile("audio_opus"), audio, out, known, adur),
            measure("MP3 192k", profiles.get_profile("audio_mp3"), audio, out, known, adur),
        ]
    print("| Tâche | Temps | Entrée | Sortie | Rendement |")
    print("|---|---:|---:|---:|---:|")
    for row in rows:
        print("| " + " | ".join(row) + " |")
    print("\nRendement = secondes de média traitées par seconde réelle (1× = temps réel).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
