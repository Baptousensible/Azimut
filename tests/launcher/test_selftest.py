"""Auto-test d'Azimut : contrôles Qt et HEIC exacts (jamais de valeur toujours vraie)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_check_qt_reports_the_real_application_state():
    """Sans QApplication, le rapport dit « app » faux (avant : « ... or True » toujours vrai)."""
    code = (
        "from azimut.launcher import selftest\n"
        "r = selftest._check_qt()\n"
        "assert r['ok'] is True and r['app'] is False, r\n"
    )
    env = {**os.environ, "QT_QPA_PLATFORM": "offscreen"}
    env.pop("PYTHONPATH", None)
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=60, check=False)
    assert done.returncode == 0, done.stderr or done.stdout


def test_check_pillow_uses_the_convert_heif_probe(monkeypatch):
    from azimut.launcher import selftest
    from azimut.modules.convert import imaging

    monkeypatch.setattr(imaging, "heif_available", lambda: True)
    assert selftest._check_pillow()["heif"] is True
    monkeypatch.setattr(imaging, "heif_available", lambda: False)
    assert selftest._check_pillow()["heif"] is False


def test_heif_fallback_fails_cleanly_without_pillow_heif(monkeypatch):
    from azimut.launcher import selftest
    from azimut.modules.convert import imaging

    def broken():
        raise RuntimeError("module indisponible")

    monkeypatch.setattr(imaging, "heif_available", broken)
    monkeypatch.setitem(sys.modules, "pillow_heif", None)     # import → ImportError
    assert selftest._heif_available() is False


def test_selftest_report_write_does_not_follow_symlink(tmp_path, monkeypatch):
    from azimut.launcher import selftest

    monkeypatch.setattr(selftest, "collect", lambda: ({"ok": True}, []))
    victim = tmp_path / "victim.txt"
    victim.write_text("intact", encoding="utf-8")
    target = tmp_path / "report.json"
    try:
        target.symlink_to(victim)
    except OSError:
        pytest.skip("liens symboliques indisponibles")
    assert selftest.run([str(target)]) == 0
    assert victim.read_text(encoding="utf-8") == "intact"
    assert not target.is_symlink()
    assert json.loads(target.read_text(encoding="utf-8"))["problems"] == []
