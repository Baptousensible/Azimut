"""Tests du téléchargement automatique des binaires de packaging/build.py."""
from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _load():
    spec = importlib.util.spec_from_file_location("azimut_build", ROOT / "packaging" / "build.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _write(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")


def test_binary_check_includes_portable_perl(tmp_path, monkeypatch):
    module = _load()
    monkeypatch.setattr(module, "ROOT", tmp_path)
    folder = tmp_path / "bin" / "macos-x64"
    for name in ("ffmpeg", "ffprobe", "exiftool"):
        _write(folder / name)
    (folder / "exiftool-perl" / "lib").mkdir(parents=True)
    _write(folder / "exiftool-perl" / "exiftool")
    _write(folder / "perl" / "bin" / "perl")
    _write(folder / "BINARIES-SOURCES.txt")

    assert module.check_binaries("macos-x64")
    names = [name for name, _path, _is_dir in module.required_binary_paths("macos-x64")]
    assert "exiftool-perl/exiftool" in names and "exiftool-perl/lib/" in names
    assert "perl/bin/perl" in names and "BINARIES-SOURCES.txt" in names


def test_missing_binaries_are_downloaded_before_build(monkeypatch):
    module = _load()
    answers = iter([False, True])
    calls: list[object] = []

    def fake_run(command, **_kwargs):
        calls.append(command)
        return type("Result", (), {"returncode": 0})()

    monkeypatch.setattr(module, "check_binaries",
                        lambda _tag, **_kwargs: calls.append("check") or next(answers))
    monkeypatch.setattr(module.subprocess, "run", fake_run)
    assert module.ensure_binaries("linux-x64")
    assert any("fetch_binaries.py" in str(part) for part in calls)
    assert calls.count("check") == 2


def test_skip_binaries_builds_with_a_warning(monkeypatch):
    module = _load()
    monkeypatch.setattr(module, "check_binaries", lambda _tag, **_kwargs: False)
    monkeypatch.setenv("AZIMUT_SKIP_BINARIES", "1")
    monkeypatch.delenv("AZIMUT_REQUIRE_BINARIES", raising=False)
    assert module.ensure_binaries("linux-x64")
