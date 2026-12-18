"""Tests : option --check-updates de la ligne de commande (aucun réseau réel)."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import hashlib
import sys
import zipfile
from types import SimpleNamespace

import pytest

from azimut.core import updates
from azimut.core.prefs import Preferences
from azimut.core.updates import ManualUpdateRequired, UpdateError, read_update_outcome
from azimut.launcher import cli


def _result():
    manifest = SimpleNamespace(version_text="0.3.0", notes_url="https://example.invalid/notes")
    asset = SimpleNamespace(name="Azimut-0.3.0-linux-x86_64.AppImage", size=1024)
    return SimpleNamespace(manifest=manifest, current_version="0.2.1", asset=asset)


@pytest.fixture
def no_prefs(monkeypatch):
    monkeypatch.setattr(Preferences, "instance", classmethod(lambda cls: None))


def test_check_updates_reports_an_available_version(monkeypatch, no_prefs, capsys):
    class FakeService:
        def __init__(self, _prefs):
            pass

        def check(self, manual=False):
            assert manual is True
            return _result()

    monkeypatch.setattr(updates, "UpdateService", FakeService)
    assert cli.main(["--check-updates"]) == 10
    output = capsys.readouterr().out
    assert "0.3.0" in output and "Azimut-0.3.0" in output


def test_check_updates_reports_up_to_date(monkeypatch, no_prefs, capsys):
    class FakeService:
        def __init__(self, _prefs):
            pass

        def check(self, manual=False):
            return None

    monkeypatch.setattr(updates, "UpdateService", FakeService)
    assert cli.main(["--check-updates"]) == 0
    assert "à jour" in capsys.readouterr().out


def test_check_updates_reports_a_manual_requirement(monkeypatch, no_prefs, capsys):
    class FakeService:
        def __init__(self, _prefs):
            pass

        def check(self, manual=False):
            raise ManualUpdateRequired(SimpleNamespace(
                version_text="0.3.0", notes_url="https://example.invalid/notes"))

    monkeypatch.setattr(updates, "UpdateService", FakeService)
    assert cli.main(["--check-updates"]) == 10
    assert "manuelle" in capsys.readouterr().out


def test_apply_update_rejects_a_file_outside_the_update_cache(tmp_path, capsys):
    assert cli.main(["--apply-update", str(tmp_path / "evil.exe"), str(os.getpid()),
                     "1", "0" * 64]) == 2
    assert "refusé" in capsys.readouterr().err


def test_apply_update_requires_all_arguments():
    assert cli.main(["--apply-update", "seul"]) == 2
    assert cli.main(["--apply-update", "chemin", "1", "2"]) == 2


def test_apply_update_refuses_a_corrupted_installer(tmp_path, monkeypatch, capsys):
    cache = tmp_path / "cache updates"
    installer = cache / "0.3.0" / "setup.exe"
    installer.parent.mkdir(parents=True)
    installer.write_bytes(b"pas le bon installeur")
    monkeypatch.setattr("azimut.core.paths.update_cache_dir", lambda: cache)
    assert cli.main(["--apply-update", str(installer), str(os.getpid()),
                     str(installer.stat().st_size), "0" * 64]) == 2
    assert "corrompu" in capsys.readouterr().err


def test_apply_update_rechecks_the_installer_after_the_wait(tmp_path, monkeypatch, capsys):
    """Un installeur remplacé pendant la fermeture d'Azimut n'est pas lancé (SEC-115)."""
    cache = tmp_path / "cache updates"
    installer = cache / "0.3.0" / "setup.exe"
    installer.parent.mkdir(parents=True)
    installer.write_bytes(b"bon installeur")
    monkeypatch.setattr("azimut.core.paths.update_cache_dir", lambda: cache)
    size = installer.stat().st_size
    digest = hashlib.sha256(installer.read_bytes()).hexdigest()
    launched: list[str] = []

    def replace_during_wait(_pid):
        installer.write_bytes(b"replace pendant la fermeture")

    monkeypatch.setattr(cli, "_wait_for_process_exit", replace_during_wait)
    monkeypatch.setattr(os, "startfile", lambda path: launched.append(path), raising=False)
    assert cli.main(["--apply-update", str(installer), str(os.getpid()), str(size), digest]) == 2
    assert launched == []
    assert "modifié" in capsys.readouterr().err


@pytest.mark.skipif(sys.platform == "win32", reason="script POSIX")
def test_apply_portable_update_replaces_after_wait(tmp_path, monkeypatch):
    cache = tmp_path / "cache updates"
    archive = cache / "0.3.0" / "update.zip"
    archive.parent.mkdir(parents=True)
    script = ("#!/bin/sh\n"
              "if [ \"$1\" = '--version' ]; then echo 'Azimut 0.3.0'; exit 0; fi\n"
              "exit 1\n").encode()
    with zipfile.ZipFile(archive, "w") as bundle:
        info = zipfile.ZipInfo("Azimut/Azimut.exe")
        info.external_attr = 0o100755 << 16
        bundle.writestr(info, script)
    install_root = tmp_path / "Azimut-portable"
    install_root.mkdir()
    target = install_root / "Azimut.exe"
    target.write_text("#!/bin/sh\necho ancien\n", encoding="utf-8")
    target.chmod(0o755)
    size = archive.stat().st_size
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    monkeypatch.setattr("azimut.core.paths.update_cache_dir", lambda: cache)
    monkeypatch.setattr(cli, "_wait_for_process_exit", lambda _pid: None)
    launched: list[str] = []
    monkeypatch.setattr(os, "startfile", lambda path: launched.append(path), raising=False)
    assert cli.main([
        "--apply-portable-update", str(archive), str(os.getpid()), str(size), digest,
        "0.3.0", str(target), str(install_root),
    ]) == 0
    assert target.is_file() and "Azimut 0.3.0" in target.read_text(encoding="utf-8")
    assert launched == [str(target.resolve())]
    outcome = read_update_outcome(cache)
    assert outcome is not None and outcome["status"] == "done"


def test_check_updates_returns_one_on_error(monkeypatch, no_prefs, capsys):
    class FakeService:
        def __init__(self, _prefs):
            pass

        def check(self, manual=False):
            raise UpdateError("réseau indisponible")

    monkeypatch.setattr(updates, "UpdateService", FakeService)
    assert cli.main(["--check-updates"]) == 1
    assert "réseau" in capsys.readouterr().err
