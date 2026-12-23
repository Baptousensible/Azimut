"""Le contrôle de paquet doit refuser un FFmpeg incomplet : un paquet doit être clé en main."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _load():
    spec = importlib.util.spec_from_file_location("check_selftest", ROOT / "packaging" / "check_selftest.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _report(tmp_path: Path) -> Path:
    items = {name: {"available": True, "source": "bundled", "runs": True,
                    "path": "/bin/true", "version": "9.1"}
             for name in ("ffmpeg", "ffprobe", "exiftool")}
    report = {"ok": True, "frozen": True, "binaries": {"items": items},
              "pillow": {"heif": True, "avif_save": True},
              "send2trash": {"ok": True}, "extras": {"rawpy": True, "psutil": True},
              "native": {"available": True, "file": "/tmp/_native.abi3.so"},
              "modules": {"modules": {}}}
    path = tmp_path / "selftest.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    return path


def _fake_run(output: str):
    class Result:
        returncode = 0
        stdout = output
        stderr = ""

    return lambda *_args, **_kwargs: Result()


def test_reported_encoders_pass_after_dmg_unmount(tmp_path):
    """Le chemin du DMG n'existe plus : la liste enregistrée dans le rapport suffit."""
    module = _load()
    report = json.loads(_report(tmp_path).read_text(encoding="utf-8"))
    report["binaries"]["items"]["ffmpeg"]["path"] = "/Volumes/Azimut/absent/ffmpeg"
    report["binaries"]["items"]["ffmpeg"]["encoders"] = [
        *module.REQUIRED_ENCODERS, "libsvtav1",
    ]
    path = tmp_path / "selftest-dmg.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    assert module.main(["check_selftest", str(path)]) == 0


def test_complete_ffmpeg_passes(tmp_path, monkeypatch):
    module = _load()
    encoders = (*module.REQUIRED_ENCODERS, "libsvtav1")
    monkeypatch.setattr(module.subprocess, "run",
                        _fake_run("\n".join(f" V....D {name} x" for name in encoders)))
    assert module.main(["check_selftest", str(_report(tmp_path))]) == 0


def test_missing_encoder_fails(tmp_path, monkeypatch, capsys):
    module = _load()
    encoders = [name for name in (*module.REQUIRED_ENCODERS, "libsvtav1") if name != "libwebp"]
    monkeypatch.setattr(module.subprocess, "run",
                        _fake_run("\n".join(f" V....D {name} x" for name in encoders)))
    assert module.main(["check_selftest", str(_report(tmp_path))]) == 1
    assert "libwebp" in capsys.readouterr().out


def test_missing_native_accelerator_fails(tmp_path, monkeypatch, capsys):
    """Un paquet officiel doit contenir l'extension Rust (le repli Python reste un secours)."""
    module = _load()
    report = json.loads(_report(tmp_path).read_text(encoding="utf-8"))
    report["native"] = {"available": False, "file": None}
    path = tmp_path / "selftest-no-native.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    encoders = (*module.REQUIRED_ENCODERS, "libsvtav1")
    monkeypatch.setattr(module.subprocess, "run",
                        _fake_run("\n".join(f" V....D {name} x" for name in encoders)))
    assert module.main(["check_selftest", str(path)]) == 1
    assert "Rust" in capsys.readouterr().out


def test_missing_rawpy_fails(tmp_path, monkeypatch, capsys):
    module = _load()
    report = json.loads(_report(tmp_path).read_text(encoding="utf-8"))
    report["extras"]["rawpy"] = False
    path = tmp_path / "selftest-no-rawpy.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    encoders = (*module.REQUIRED_ENCODERS, "libsvtav1")
    monkeypatch.setattr(module.subprocess, "run",
                        _fake_run("\n".join(f" V....D {name} x" for name in encoders)))
    assert module.main(["check_selftest", str(path)]) == 1
    assert "rawpy" in capsys.readouterr().out


def test_windows_arm64_without_pillow_avif_is_only_a_warning(tmp_path, monkeypatch, capsys):
    """La roue Pillow win_arm64 n'a pas _avif.pyd : Convert encode l'AVIF via FFmpeg."""
    module = _load()
    report = json.loads(_report(tmp_path).read_text(encoding="utf-8"))
    report["binaries"]["tag"] = "windows-arm64"
    report["pillow"]["avif_save"] = False
    path = tmp_path / "selftest-arm64.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    encoders = (*module.REQUIRED_ENCODERS, "libsvtav1")
    monkeypatch.setattr(module.subprocess, "run",
                        _fake_run("\n".join(f" V....D {name} x" for name in encoders)))
    assert module.main(["check_selftest", str(path)]) == 0
    out = capsys.readouterr().out
    assert "AVIF" in out and "windows-arm64" in out


def test_missing_pillow_avif_fails_on_other_windows(tmp_path, monkeypatch, capsys):
    module = _load()
    report = json.loads(_report(tmp_path).read_text(encoding="utf-8"))
    report["binaries"]["tag"] = "windows-x64"
    report["pillow"]["avif_save"] = False
    path = tmp_path / "selftest-x64.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    encoders = (*module.REQUIRED_ENCODERS, "libsvtav1")
    monkeypatch.setattr(module.subprocess, "run",
                        _fake_run("\n".join(f" V....D {name} x" for name in encoders)))
    assert module.main(["check_selftest", str(path)]) == 1
    assert "écriture AVIF indisponible" in capsys.readouterr().out


def test_macos_missing_jxl_is_only_a_warning(tmp_path, monkeypatch, capsys):
    """Aucun build macOS public ne fournit libjxl : la sortie macOS ne doit pas être bloquée."""
    module = _load()
    monkeypatch.setattr(module.sys, "platform", "darwin")
    encoders = [name for name in (*module.REQUIRED_ENCODERS, "libsvtav1") if name != "libjxl"]
    monkeypatch.setattr(module.subprocess, "run",
                        _fake_run("\n".join(f" V....D {name} x" for name in encoders)))
    assert module.main(["check_selftest", str(_report(tmp_path))]) == 0
    assert "libjxl" in capsys.readouterr().out
