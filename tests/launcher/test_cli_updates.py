"""Tests : option --check-updates de la ligne de commande (aucun réseau réel)."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import hashlib
import sys
import zipfile
from pathlib import Path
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
        return True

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
    monkeypatch.setattr(cli, "_wait_for_process_exit", lambda _pid: True)
    launched: list[str] = []
    monkeypatch.setattr(os, "startfile", lambda path: launched.append(path), raising=False)
    assert cli.main([
        "--apply-portable-update", str(archive), str(os.getpid()), str(size), digest,
        "0.3.0", str(target), str(install_root),
    ]) == 0
    assert target.is_file() and "Azimut 0.3.0" in target.read_text(encoding="utf-8")
    assert launched == [str(target.resolve())]
    assert not archive.parent.exists()
    outcome = read_update_outcome(cache)
    assert outcome is not None and outcome["status"] == "done"


@pytest.mark.skipif(sys.platform == "win32", reason="script POSIX")
def test_apply_portable_update_norestart_does_not_relaunch(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    archive = cache / "0.3.0" / "Azimut-0.3.0-windows-x64-portable.zip"
    archive.parent.mkdir(parents=True)
    script = ("#!/bin/sh\n"
              "if [ \"$1\" = '--version' ]; then echo 'Azimut 0.3.0'; exit 0; fi\n"
              "exit 1\n").encode()
    with zipfile.ZipFile(archive, "w") as bundle:
        info = zipfile.ZipInfo("Azimut/Azimut.exe")
        info.external_attr = 0o100755 << 16
        bundle.writestr(info, script)
    install_root = tmp_path / "Azimut"
    install_root.mkdir()
    target = install_root / "Azimut.exe"
    target.write_text("#!/bin/sh\necho ancien\n", encoding="utf-8")
    target.chmod(0o755)
    size = archive.stat().st_size
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    monkeypatch.setattr("azimut.core.paths.update_cache_dir", lambda: cache)
    monkeypatch.setattr(cli, "_wait_for_process_exit", lambda _pid: True)
    launched: list[str] = []
    monkeypatch.setattr(os, "startfile", lambda path: launched.append(path), raising=False)
    assert cli.main([
        "--apply-portable-update", str(archive), str(os.getpid()), str(size), digest,
        "0.3.0", str(target), str(install_root), "norestart",
    ]) == 0
    assert target.is_file() and "Azimut 0.3.0" in target.read_text(encoding="utf-8")
    assert launched == []
    assert not archive.parent.exists()
    outcome = read_update_outcome(cache)
    assert outcome is not None and outcome["status"] == "done"
    # Un drapeau final inconnu reste refusé.
    assert cli.main([
        "--apply-portable-update", str(archive), str(os.getpid()), str(size), digest,
        "0.3.0", str(target), str(install_root), "inconnu",
    ]) == 2


def test_apply_portable_update_aborts_when_azimut_does_not_exit(tmp_path, monkeypatch):
    cache = tmp_path / "cache updates"
    archive = cache / "0.3.0" / "update.zip"
    archive.parent.mkdir(parents=True)
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("Azimut/Azimut.exe", b"x")
    install_root = tmp_path / "Azimut"
    install_root.mkdir()
    target = install_root / "Azimut.exe"
    target.write_bytes(b"ancien")
    size = archive.stat().st_size
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    monkeypatch.setattr("azimut.core.paths.update_cache_dir", lambda: cache)
    monkeypatch.setattr(cli, "_wait_for_process_exit", lambda _pid: False)
    calls: list[object] = []
    monkeypatch.setattr(updates, "apply_zip_update", lambda *a, **k: calls.append(a))
    assert cli.main([
        "--apply-portable-update", str(archive), str(os.getpid()), str(size), digest,
        "0.3.0", str(target), str(install_root),
    ]) == 1
    assert calls == []
    assert archive.is_file() and target.read_bytes() == b"ancien"


def test_apply_package_update_aborts_when_azimut_does_not_exit(tmp_path, monkeypatch):
    cache, package, args, launched, executable = _package_update_args(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, "_wait_for_process_exit", lambda _pid: False)
    called: list[object] = []
    monkeypatch.setattr(updates, "install_system_package", lambda *a, **k: called.append(a))
    assert cli.main(args) == 1
    assert called == []
    assert launched == []
    assert package.is_file()


def test_apply_package_update_does_not_relaunch_before_wait_returns(tmp_path, monkeypatch):
    cache, package, args, launched, executable = _package_update_args(tmp_path, monkeypatch)
    package.write_bytes(b"paquet altere")
    events: list[str] = []

    def wait_then_return(_pid):
        assert launched == []
        events.append("wait")
        return True

    monkeypatch.setattr(cli, "_wait_for_process_exit", wait_then_return)
    assert cli.main(args) == 2
    assert events == ["wait"]
    assert launched == [executable]


def test_apply_package_update_abandons_when_instance_lock_is_held(tmp_path, monkeypatch):
    from PySide6.QtCore import QLockFile

    from azimut.core.paths import user_cache_dir

    cache, package, args, launched, executable = _package_update_args(tmp_path, monkeypatch)
    lock = QLockFile(str(user_cache_dir() / "azimut.lock"))
    assert lock.tryLock(100)
    called: list[object] = []
    monkeypatch.setattr(updates, "install_system_package", lambda *a, **k: called.append(a))
    try:
        assert cli.main(args) == 1
    finally:
        lock.unlock()
    assert called == []
    assert launched == []
    assert package.is_file()


def test_apply_package_update_releases_instance_lock_before_relaunch(tmp_path, monkeypatch):
    from PySide6.QtCore import QLockFile

    from azimut.core.paths import user_cache_dir

    cache, package, args, launched, executable = _package_update_args(tmp_path, monkeypatch)
    available: list[bool] = []

    def launch(path):
        probe = QLockFile(str(user_cache_dir() / "azimut.lock"))
        got = probe.tryLock(100)
        available.append(got)
        if got:
            probe.unlock()
        launched.append(Path(path))
        return True

    monkeypatch.setattr(cli, "_launch_detached", launch)
    monkeypatch.setattr(updates, "install_system_package", lambda *a, **k: None)
    assert cli.main(args) == 0
    assert available == [True]
    assert launched == [executable]


def test_apply_package_update_releases_instance_lock_before_relaunch_on_failure(
        tmp_path, monkeypatch):
    from PySide6.QtCore import QLockFile

    from azimut.core.paths import user_cache_dir

    cache, package, args, launched, executable = _package_update_args(tmp_path, monkeypatch)
    package.write_bytes(b"paquet altere")
    available: list[bool] = []

    def launch(path):
        probe = QLockFile(str(user_cache_dir() / "azimut.lock"))
        got = probe.tryLock(100)
        available.append(got)
        if got:
            probe.unlock()
        launched.append(Path(path))
        return True

    monkeypatch.setattr(cli, "_launch_detached", launch)
    assert cli.main(args) == 2
    assert available == [True]
    assert launched == [executable]


def test_run_module_is_refused_while_another_instance_holds_the_lock(monkeypatch):
    from PySide6.QtCore import QLockFile

    from azimut.core.paths import user_cache_dir
    from azimut.ui import app as app_module

    lock = QLockFile(str(user_cache_dir() / "azimut.lock"))
    assert lock.tryLock(100)
    called: list[object] = []
    monkeypatch.setattr(app_module, "run_module", lambda *a: called.append(a) or 0)
    try:
        assert cli._run_module("convert", []) == 0
    finally:
        lock.unlock()
    assert called == []


def test_wait_for_process_exit_windows_uses_wait_object_result(monkeypatch):
    import ctypes

    class FakeKernel:
        @staticmethod
        def OpenProcess(_access, _inherit, _pid):
            return 7

        @staticmethod
        def WaitForSingleObject(_handle, _milliseconds):
            return 0x102                                 # WAIT_TIMEOUT

        @staticmethod
        def CloseHandle(_handle):
            return 1

    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=FakeKernel),
                        raising=False)
    monkeypatch.setattr(cli.sys, "platform", "win32")
    assert cli._wait_for_process_exit(42, timeout=0.01) is False
    monkeypatch.setattr(FakeKernel, "WaitForSingleObject", staticmethod(lambda _h, _ms: 0))
    assert cli._wait_for_process_exit(42, timeout=0.01) is True


def test_wait_for_process_exit_reports_a_live_process():
    assert cli._wait_for_process_exit(os.getpid(), timeout=0.05) is False


def test_check_updates_does_not_claim_up_to_date_for_an_ignored_release(
        monkeypatch, no_prefs, capsys):
    class FakeService:
        last_check_status = "ignored_replay"

        def __init__(self, _prefs):
            pass

        def check(self, manual=False):
            return None

    monkeypatch.setattr(updates, "UpdateService", FakeService)
    assert cli.main(["--check-updates"]) == 0
    output = capsys.readouterr().out
    assert "ignorée" in output and "est à jour" not in output


def _package_update_args(tmp_path, monkeypatch, kind: str = "rpm", *, downgrade: bool = False):
    cache = tmp_path / "cache updates"
    package = cache / "0.3.0" / f"Azimut-0.3.0-linux-x86_64.{kind}"
    package.parent.mkdir(parents=True)
    package.write_bytes(b"paquet systeme")
    executable = tmp_path / "Azimut"
    executable.write_bytes(b"binaire")
    monkeypatch.setattr("azimut.core.paths.update_cache_dir", lambda: cache)
    monkeypatch.setattr(cli, "_wait_for_process_exit", lambda _pid: True)
    monkeypatch.setattr(updates, "installed_package_version", lambda _kind: None)
    launched: list[Path] = []
    monkeypatch.setattr(cli, "_launch_detached",
                        lambda path: launched.append(Path(path)) or True)
    size = package.stat().st_size
    digest = hashlib.sha256(package.read_bytes()).hexdigest()
    args = ["--apply-package-update", str(package), str(os.getpid()), str(size), digest,
            "0.3.0", kind, str(executable)]
    if downgrade:
        args.append("downgrade")
    return cache, package, args, launched, executable


def test_apply_package_update_installs_then_restarts(tmp_path, monkeypatch, capsys):
    cache, package, args, launched, executable = _package_update_args(tmp_path, monkeypatch)
    calls: list[tuple[str, str]] = []

    def fake_install(path, kind, *, expected_size, expected_sha256, downgrade=False):
        calls.append((str(path), kind.value))
        assert expected_size == package.stat().st_size
        assert downgrade is False

    monkeypatch.setattr(updates, "install_system_package", fake_install)
    assert cli.main(args) == 0
    assert calls == [(str(package.resolve()), "rpm")]
    assert launched == [executable]
    assert not package.parent.exists()
    outcome = read_update_outcome(cache)
    assert outcome is not None and outcome["status"] == "done"


def test_apply_package_update_passes_the_downgrade_flag(tmp_path, monkeypatch, capsys):
    cache, package, args, launched, executable = _package_update_args(
        tmp_path, monkeypatch, downgrade=True)
    calls: list[bool] = []

    def fake_install(path, kind, *, expected_size, expected_sha256, downgrade=False):
        calls.append(downgrade)

    monkeypatch.setattr(updates, "install_system_package", fake_install)
    assert cli.main(args) == 0
    assert calls == [True]
    assert launched == [executable]
    outcome = read_update_outcome(cache)
    assert outcome is not None and outcome["status"] == "done"


def test_apply_package_update_verifies_package_once(tmp_path, monkeypatch):
    cache, package, args, launched, executable = _package_update_args(tmp_path, monkeypatch)
    calls: list[Path] = []
    original = updates.verify_file

    def counting(path, size, digest):
        calls.append(Path(path))
        return original(path, size, digest)

    monkeypatch.setattr(updates, "verify_file", counting)
    monkeypatch.setattr(updates, "install_system_package", lambda *a, **k: None)
    assert cli.main(args) == 0
    assert calls == [package.resolve()]


def test_apply_portable_update_verifies_archive_once(tmp_path, monkeypatch):
    cache = tmp_path / "cache updates"
    archive = cache / "0.3.0" / "update.zip"
    archive.parent.mkdir(parents=True)
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("Azimut/Azimut.exe", b"x")
    install_root = tmp_path / "Azimut"
    install_root.mkdir()
    target = install_root / "Azimut.exe"
    target.write_bytes(b"ancien")
    size = archive.stat().st_size
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    monkeypatch.setattr("azimut.core.paths.update_cache_dir", lambda: cache)
    monkeypatch.setattr(cli, "_wait_for_process_exit", lambda _pid: True)
    calls: list[Path] = []
    original = updates.verify_file

    def counting(path, size, digest):
        calls.append(Path(path))
        return original(path, size, digest)

    monkeypatch.setattr(updates, "verify_file", counting)
    monkeypatch.setattr(updates, "apply_zip_update",
                        lambda *a, **k: install_root / "Azimut.exe")
    monkeypatch.setattr(os, "startfile", lambda _path: None, raising=False)
    assert cli.main([
        "--apply-portable-update", str(archive), str(os.getpid()), str(size), digest,
        "0.3.0", str(target), str(install_root),
    ]) == 0
    assert calls == [archive.resolve()]


def test_apply_package_update_rejects_an_unexpected_installed_version(tmp_path, monkeypatch):
    cache, package, args, launched, executable = _package_update_args(tmp_path, monkeypatch)
    monkeypatch.setattr(updates, "installed_package_version", lambda _kind: "9.9.9")
    monkeypatch.setattr(updates, "install_system_package", lambda *a, **k: None)
    from azimut.core.updates import write_update_outcome

    write_update_outcome(cache, "0.3.0", "started")
    assert cli.main(args) == 1
    assert launched == [executable]
    outcome = read_update_outcome(cache)
    assert outcome is not None and outcome["status"] == "failed"
    assert outcome["message"] == "apply_version_mismatch"


def test_apply_package_update_rejects_an_unknown_trailing_flag(tmp_path, monkeypatch, capsys):
    _cache, _package, args, launched, _executable = _package_update_args(tmp_path, monkeypatch)
    assert cli.main([*args, "inconnu"]) == 2
    assert launched == []


def test_apply_package_update_records_failure_and_restarts_old_version(
        tmp_path, monkeypatch, capsys):
    cache, package, args, launched, executable = _package_update_args(tmp_path, monkeypatch)
    from azimut.core.updates import write_update_outcome

    write_update_outcome(cache, "0.3.0", "started")

    def fail(*_args, **_kwargs):
        raise UpdateError("refus", code="apply_package_auth_cancelled")


    monkeypatch.setattr(updates, "install_system_package", fail)
    assert cli.main(args) == 1
    assert launched == [executable]
    assert package.is_file()
    outcome = read_update_outcome(cache)
    assert outcome is not None and outcome["status"] == "failed"
    assert outcome["message"] == "apply_package_auth_cancelled"


def test_apply_package_update_rejects_other_kind_or_outside_cache(tmp_path, monkeypatch,
                                                                   capsys):
    cache, package, args, _launched, _exe = _package_update_args(tmp_path, monkeypatch)
    wrong_kind = list(args)
    wrong_kind[-2] = "deb"
    assert cli.main(wrong_kind) == 2
    outside = list(args)
    outside[1] = str(tmp_path / "hors-cache.rpm")
    assert cli.main(outside) == 2


def test_check_updates_returns_one_on_error(monkeypatch, no_prefs, capsys):
    class FakeService:
        def __init__(self, _prefs):
            pass

        def check(self, manual=False):
            raise UpdateError("réseau indisponible")

    monkeypatch.setattr(updates, "UpdateService", FakeService)
    assert cli.main(["--check-updates"]) == 1
    assert "réseau" in capsys.readouterr().err


def test_notify_update_ready_is_exclusive_and_refuses_links(tmp_path):
    marker = tmp_path / "ready"
    cli._notify_update_ready(marker)
    assert marker.read_bytes() == b"ready"
    assert cli.read_update_ready_marker(marker) == "ready"
    # Un marqueur existant n'est jamais écrasé, même avec un autre état.
    cli._notify_update_ready(marker, "failed")
    assert marker.read_bytes() == b"ready"
    failed = tmp_path / "failed"
    cli._notify_update_ready(failed, "failed")
    assert failed.read_bytes() == b"failed"
    assert cli.read_update_ready_marker(failed) == "failed"
    assert cli.read_update_ready_marker(tmp_path / "absent") is None
    assert cli.read_update_ready_marker(None) is None
    # Chemin relatif refusé, et lien symbolique jamais suivi.
    cli._notify_update_ready(Path("relatif"))
    assert not Path("relatif").exists()
    target = tmp_path / "cible"
    target.write_bytes(b"intact")
    link = tmp_path / "lien"
    link.symlink_to(target)
    cli._notify_update_ready(link)
    assert target.read_bytes() == b"intact" and link.is_symlink()
    assert cli.read_update_ready_marker(link) is None


def test_update_ready_option_requires_one_absolute_path(tmp_path):
    assert cli.main(["--update-ready"]) == 2
    assert cli.main(["--update-ready", "relatif"]) == 2
    assert cli.main(["--update-ready", str(tmp_path / "a"), "extra"]) == 2


def test_run_atlas_writes_ready_marker_after_showing_window(monkeypatch, tmp_path):
    from azimut.launcher import atlas_window, welcome_dialog
    from azimut.ui import app as app_module

    ready_dir = tmp_path / "azimut-update-ready-test"
    ready_dir.mkdir(mode=0o700)
    marker = ready_dir / "ready"
    events: list[str] = []

    class FakeApp:
        def exec(self):
            events.append("exec")
            return 0

    class FakeWindow:
        def show(self):
            assert not marker.exists()
            events.append("window-show")

    monkeypatch.setattr(app_module, "create_app", lambda argv: FakeApp())
    monkeypatch.setattr(app_module, "shutdown_ui", lambda *_args: None)
    monkeypatch.setattr(
        welcome_dialog, "show_welcome_if_needed",
        lambda _prefs, *, force=False: welcome_dialog.WelcomeOutcome.START)
    monkeypatch.setattr(atlas_window, "AtlasWindow", FakeWindow)

    assert cli._run_atlas(ready_file=marker) == 0
    assert events == ["window-show", "exec"]
    assert marker.read_bytes() == b"ready"
    assert cli._current_lock is None


def test_run_atlas_reports_failure_in_ready_marker(monkeypatch, tmp_path):
    from azimut.ui import app as app_module

    marker = tmp_path / "ready"

    def fail_create_app(_argv):
        raise RuntimeError("démarrage impossible")

    monkeypatch.setattr(app_module, "create_app", fail_create_app)
    assert cli._run_atlas(ready_file=marker) == 1
    assert marker.read_bytes() == b"failed"


def test_run_atlas_update_ready_marks_failure_when_another_instance_runs(
        monkeypatch, tmp_path):
    marker = tmp_path / "ready"
    sleeps: list[float] = []
    ticks = iter([0.0, 4.0, 6.0])
    monkeypatch.setattr(cli, "_acquire_instance_lock", lambda: (None, False))
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: sleeps.append(seconds))
    monkeypatch.setattr(cli.time, "monotonic", lambda: next(ticks, 6.0))
    monkeypatch.setattr(cli, "_report_already_running", lambda: None)

    assert cli._run_atlas(ready_file=marker) == 0
    assert marker.read_bytes() == b"failed"
    assert sleeps == [0.1]


def test_run_atlas_update_ready_retries_the_instance_lock(monkeypatch, tmp_path):
    from azimut.launcher import atlas_window, welcome_dialog
    from azimut.ui import app as app_module

    marker = tmp_path / "ready"

    class FakeLock:
        def __init__(self):
            self.released = False

        def unlock(self):
            self.released = True

    lock = FakeLock()
    attempts = iter([(None, False), (None, False), (lock, True)])
    sleeps: list[float] = []

    class FakeApp:
        def exec(self):
            return 0

    class FakeWindow:
        def show(self):
            pass

    monkeypatch.setattr(cli, "_acquire_instance_lock", lambda: next(attempts))
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: sleeps.append(seconds))
    monkeypatch.setattr(app_module, "create_app", lambda _argv: FakeApp())
    monkeypatch.setattr(app_module, "shutdown_ui", lambda *_args: None)
    monkeypatch.setattr(
        welcome_dialog, "show_welcome_if_needed",
        lambda _prefs, *, force=False: welcome_dialog.WelcomeOutcome.START)
    monkeypatch.setattr(atlas_window, "AtlasWindow", FakeWindow)

    assert cli._run_atlas(ready_file=marker) == 0
    assert sleeps == [0.1, 0.1]
    assert lock.released is True
    assert marker.read_bytes() == b"ready"


def test_release_current_instance_lock_frees_the_lock_for_relaunch():
    from PySide6.QtCore import QLockFile

    from azimut.core.paths import user_cache_dir

    cli.release_current_instance_lock()
    lock, acquired = cli._acquire_instance_lock()
    assert acquired and lock is not None
    try:
        probe = QLockFile(str(user_cache_dir() / "azimut.lock"))
        assert probe.tryLock(100) is False
        assert cli.release_current_instance_lock() is True
        assert probe.tryLock(100) is True
        probe.unlock()
        assert cli.release_current_instance_lock() is False
    finally:
        cli.release_current_instance_lock()
