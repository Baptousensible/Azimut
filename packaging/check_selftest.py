#!/usr/bin/env python3
"""Vérifie qu'un paquet Azimut est réellement « clé en main » à partir du rapport `--selftest`.

Usage : python packaging/check_selftest.py selftest.json

Échec (code 1) si :
  - l'auto-test signale un problème ou n'a pas été lancé depuis un paquet figé ;
  - FFmpeg, FFprobe ou ExifTool ne viennent pas du paquet (source ≠ « bundled ») ou ne s'exécutent pas ;
  - HEIC (pillow-heif), AVIF (écriture), RAW (rawpy), le garde-fou mémoire (psutil),
    la corbeille (send2trash) ou l'accélérateur Rust (azimut._native) manquent ;
  - un encodeur FFmpeg utilisé par les profils de Convert manque.

Un encodeur absent n'est plus une simple annotation : le paquet n'est pas « clé en main », donc le
contrôle échoue. Les encodeurs matériels (NVENC, QSV, VA-API, VideoToolbox) restent facultatifs :
ils dépendent de la machine, pas du paquet. Exception : sur macOS, `libjxl` manque dans tous les
builds publics (Intel comme Apple Silicon) ; son absence est un avertissement, pas un échec.
Exception Windows ARM64 : la roue officielle Pillow `win_arm64` n'embarque pas `_avif.pyd`
(vérifié avec Pillow 13.0.0) ; l'écriture AVIF par Pillow y est un avertissement, car Convert
encode l'AVIF avec FFmpeg.
"""
from __future__ import annotations

import json
import logging
import subprocess
import sys
from pathlib import Path

# Encodeurs logiciels cités par azimut/modules/convert/profiles.py (AV1 : l'un OU l'autre).
# Un paquet qui en omet un n'est pas complet : l'utilisateur verrait « encodeur manquant ».
REQUIRED_ENCODERS = (
    "libx264", "libx265", "libvpx-vp9", "mpeg4", "mpeg2video", "libtheora", "prores_ks",
    "mjpeg", "libwebp", "libjxl", "libopenjpeg", "png", "tiff", "bmp", "qoi",
    "aac", "libmp3lame", "libopus", "libvorbis", "flac", "alac",
    "pcm_s16le", "pcm_s16be", "pcm_s24le", "ac3", "mp2",
)
AV1_ENCODERS = ("libsvtav1", "libaom-av1")
# Aucun build macOS public ne fournit libjxl : ne pas bloquer la sortie macOS pour ce seul codec.
MACOS_SOFT_ENCODERS = frozenset({"libjxl"})

_log = logging.getLogger("check_selftest")


def annotate(level: str, message: str) -> None:
    print(f"::{level}::{message}")          # annotation GitHub Actions (simple texte ailleurs)


def main(argv: list[str]) -> int:
    for stream in (sys.stdout, sys.stderr):      # console Windows en cp1252 : on force l'UTF-8
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError) as exc:
            _log.debug("Reconfiguration de la console ignorée : %s", exc)
    if len(argv) != 2:
        print(__doc__)
        return 2
    report = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
    errors: list[str] = []

    if not report.get("ok"):
        errors += [f"auto-test : {p}" for p in report.get("problems", ["échec sans détail"])]
    if not report.get("frozen"):
        errors.append("l'auto-test n'a pas été exécuté depuis un paquet figé")

    binaries = report.get("binaries", {})
    items = binaries.get("items", {})
    for name in ("ffmpeg", "ffprobe", "exiftool"):
        item = items.get(name)
        if not item or not item.get("available"):
            errors.append(f"{name} : introuvable")
        elif item.get("source") != "bundled":
            errors.append(f"{name} : vient de « {item.get('source')} » et non du paquet")
        elif not item.get("runs"):
            errors.append(f"{name} : présent mais ne s'exécute pas ({item.get('path')})")
        else:
            print(f"OK  {name} {item.get('version')} (embarqué)")

    pillow = report.get("pillow", {})
    if not pillow.get("heif"):
        errors.append("HEIC/HEIF indisponible (pillow-heif absent du paquet)")
    if not pillow.get("avif_save"):
        if binaries.get("tag") == "windows-arm64":
            # Roue officielle win_arm64 sans _avif.pyd : Convert encode l'AVIF avec FFmpeg.
            annotate("warning", "écriture AVIF par Pillow indisponible sur windows-arm64 "
                                "(roue officielle sans _avif.pyd) ; Convert encode l'AVIF avec FFmpeg")
        else:
            errors.append("écriture AVIF indisponible (Pillow ≥ 11.3 requis)")
    if not report.get("send2trash", {}).get("ok"):
        errors.append("send2trash absent du paquet (corbeille système)")
    extras = report.get("extras", {})
    if not extras.get("rawpy"):
        errors.append("rawpy absent du paquet (lecture RAW)")
    if not extras.get("psutil"):
        errors.append("psutil absent du paquet (garde-fou mémoire)")
    native = report.get("native", {})
    if not native.get("available"):
        errors.append("accélérateur Rust absent du paquet (azimut._native)")
    else:
        print(f"OK  accélérateur Rust ({native.get('file') or 'chargé'})")
    for module_id, entry in report.get("modules", {}).get("modules", {}).items():
        print(f"{'OK ' if entry.get('ok') else 'KO '} module {module_id}")

    ffmpeg = items.get("ffmpeg", {})
    if ffmpeg.get("runs"):
        # Le rapport d'un DMG contient un chemin dans le volume monté, qui n'existe plus
        # au moment du contrôle : la liste enregistrée par l'auto-test fait foi.
        reported = ffmpeg.get("encoders")
        have: set[str] | None = set(reported) if isinstance(reported, list) and reported else None
        if have is None:
            path = ffmpeg.get("path")
            if not path:
                errors.append("liste des encodeurs FFmpeg absente du rapport et binaire introuvable")
            else:
                try:
                    out = subprocess.run([path, "-hide_banner", "-encoders"],
                                         capture_output=True, text=True, timeout=60, check=False).stdout
                    have = {line.split()[1] for line in out.splitlines() if len(line.split()) > 1}
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"liste des encodeurs FFmpeg illisible : {exc}")
        if have is not None:
            missing = [e for e in REQUIRED_ENCODERS if e not in have]
            if not any(e in have for e in AV1_ENCODERS):
                missing.append(" ou ".join(AV1_ENCODERS))
            soft = [e for e in missing if sys.platform == "darwin" and e in MACOS_SOFT_ENCODERS]
            hard = [e for e in missing if e not in soft]
            if soft:
                annotate("warning", "encodeurs FFmpeg absents du build macOS (aucun binaire public "
                                    "complet) : " + ", ".join(soft))
            if hard:
                errors.append("encodeurs FFmpeg absents du paquet : " + ", ".join(hard))
            if not missing:
                print("OK  encodeurs FFmpeg attendus par les profils de Convert")

    if errors:
        for message in errors:
            annotate("error", message)
        print(f"\n{len(errors)} problème(s) : le paquet n'est pas clé en main.")
        return 1
    print("\nPaquet conforme : tout est embarqué et s'exécute.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
