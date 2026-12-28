"""Tests : désinstallation Windows (Inno, portable), macOS (DMG) et Microsoft Store."""
from __future__ import annotations

import base64
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from azimut.core.updates import uninstall as mod
from azimut.core.updates.install import InstallKind, InstallTarget
from azimut.core.updates.uninstall import (
    UninstallError,
    UninstallPlan,
    inno_uninstaller_path,
    launch_inno_uninstaller,
    prepare_uninstall,
    removal_command,
    windows_portable_removal_command,
)


def _file(path: Path, content: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _inno_layout(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "Program Files" / "Azimut"
    root.mkdir(parents=True)
    exe = _file(root / "Azimut.exe")
    _file(root / "unins000.exe")
    return root, exe


def _portable_layout(tmp_path: Path, name: str = "Azimut-0.5.0-windows-x64-portable") -> tuple[Path, Path]:
    root = tmp_path / name
    root.mkdir(parents=True)
    exe = _file(root / "Azimut.exe")
    _file(root / "_internal" / "base_library.zip")
    return root, exe


def _dmg_layout(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "Applications" / "Azimut.app"
    root.mkdir(parents=True)
    _file(root / "Contents" / "Info.plist", b"plist")
    exe = _file(root / "Contents" / "MacOS" / "Azimut", b"#!/bin/sh\n")
    exe.chmod(0o755)
    return root, exe


def test_prepare_uninstall_inno_accepts_installer_layout(tmp_path):
    root, exe = _inno_layout(tmp_path)
    plan = prepare_uninstall(InstallTarget(InstallKind.INNO, "windows-x64-inno",
                                           install_path=exe, install_root=root))
    assert plan.kind is InstallKind.INNO
    assert plan.method == "inno"
    assert plan.path == root.resolve()
    assert plan.executable == exe.resolve()
    assert inno_uninstaller_path(plan) == root.resolve() / "unins000.exe"


def test_prepare_uninstall_inno_rejects_unverified_targets(tmp_path):
    root, exe = _inno_layout(tmp_path)
    (root / "unins000.exe").unlink()
    with pytest.raises(UninstallError) as error:
        prepare_uninstall(InstallTarget(InstallKind.INNO, None,
                                        install_path=exe, install_root=root))
    assert error.value.code == "uninstall_target_invalid"

    _file(root / "unins000.exe")
    wrong = _file(root / "Autre.exe")
    with pytest.raises(UninstallError) as error:
        prepare_uninstall(InstallTarget(InstallKind.INNO, None,
                                        install_path=wrong, install_root=root))
    assert error.value.code == "uninstall_target_invalid"

    other = _file(tmp_path / "ailleurs" / "Azimut.exe")
    with pytest.raises(UninstallError) as error:
        prepare_uninstall(InstallTarget(InstallKind.INNO, None,
                                        install_path=other, install_root=root))
    assert error.value.code == "uninstall_target_invalid"
    with pytest.raises(UninstallError) as error:
        prepare_uninstall(InstallTarget(InstallKind.INNO, None, install_root=root))
    assert error.value.code == "uninstall_target_invalid"
    with pytest.raises(UninstallError) as error:
        inno_uninstaller_path(UninstallPlan(InstallKind.INNO, "inno", path=tmp_path / "absent"))
    assert error.value.code == "uninstall_target_invalid"
    with pytest.raises(UninstallError) as error:
        inno_uninstaller_path(UninstallPlan(InstallKind.PORTABLE, "portable", path=root))
    assert error.value.code == "uninstall_unsupported"


def test_launch_inno_uninstaller_runs_silent_uninstaller(tmp_path, monkeypatch):
    root, exe = _inno_layout(tmp_path)
    plan = prepare_uninstall(InstallTarget(InstallKind.INNO, None,
                                           install_path=exe, install_root=root))
    calls: list[tuple[list[str], dict]] = []

    def fake_popen(command, **kwargs):
        calls.append((list(command), kwargs))
        return SimpleNamespace()

    monkeypatch.setattr(mod.subprocess, "Popen", fake_popen)
    launch_inno_uninstaller(plan)
    assert len(calls) == 1
    command, kwargs = calls[0]
    assert command == [str(root.resolve() / "unins000.exe"),
                       "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART"]
    assert kwargs["cwd"] == str(Path.home())
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["stdout"] is subprocess.DEVNULL
    assert kwargs["stderr"] is subprocess.DEVNULL


def test_launch_inno_uninstaller_wraps_start_failure(tmp_path, monkeypatch):
    root, exe = _inno_layout(tmp_path)
    plan = prepare_uninstall(InstallTarget(InstallKind.INNO, None,
                                           install_path=exe, install_root=root))

    def refuse(*_args, **_kwargs):
        raise OSError("refusé")

    monkeypatch.setattr(mod.subprocess, "Popen", refuse)
    with pytest.raises(UninstallError) as error:
        launch_inno_uninstaller(plan)
    assert error.value.code == "uninstall_remove_failed"


@pytest.mark.parametrize("name", ["Azimut", "Azimut-0.5.0-windows-x64-portable"])
def test_prepare_uninstall_portable_accepts_official_layouts(tmp_path, name):
    root, exe = _portable_layout(tmp_path, name)
    plan = prepare_uninstall(InstallTarget(InstallKind.PORTABLE, "windows-x64-portable",
                                           install_path=exe, install_root=root))
    assert plan.kind is InstallKind.PORTABLE
    assert plan.method == "portable"
    assert plan.path == root.resolve()
    assert plan.executable == exe.resolve()


def test_prepare_uninstall_portable_rejects_unrelated_folders(tmp_path, monkeypatch):
    desktop = tmp_path / "Bureau"
    desktop.mkdir()
    exe = _file(desktop / "Azimut.exe")
    with pytest.raises(UninstallError) as error:
        prepare_uninstall(InstallTarget(InstallKind.PORTABLE, None,
                                        install_path=exe, install_root=desktop))
    assert error.value.code == "uninstall_target_invalid"

    root, exe2 = _portable_layout(tmp_path)
    away = _file(tmp_path / "ailleurs" / "Azimut.exe")
    with pytest.raises(UninstallError) as error:
        prepare_uninstall(InstallTarget(InstallKind.PORTABLE, None,
                                        install_path=away, install_root=root))
    assert error.value.code == "uninstall_target_invalid"

    no_internal = tmp_path / "Azimut-copie"
    no_internal.mkdir()
    no_internal_exe = _file(no_internal / "Azimut.exe")
    with pytest.raises(UninstallError) as error:
        prepare_uninstall(InstallTarget(InstallKind.PORTABLE, None,
                                        install_path=no_internal_exe, install_root=no_internal))
    assert error.value.code == "uninstall_target_invalid"

    monkeypatch.setattr(mod.os, "access", lambda *_args: False)
    with pytest.raises(UninstallError) as error:
        prepare_uninstall(InstallTarget(InstallKind.PORTABLE, None,
                                        install_path=exe2, install_root=root))
    assert error.value.code == "uninstall_read_only"


def test_windows_portable_removal_command_waits_and_suppresses_path(tmp_path, monkeypatch):
    monkeypatch.setattr(mod, "_windows_system32", lambda: tmp_path / "System32")
    root, exe = _portable_layout(tmp_path, "Azimut's portable")
    plan = prepare_uninstall(InstallTarget(InstallKind.PORTABLE, None,
                                           install_path=exe, install_root=root))
    program, args = windows_portable_removal_command(plan, pid=4321)
    expected = str(tmp_path / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")
    assert program == expected
    assert os.path.isabs(program)
    assert args[:6] == ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                        "-WindowStyle", "Hidden"]
    assert args[-2] == "-EncodedCommand"
    script = base64.b64decode(args[-1]).decode("utf-16le")
    quoted = str(root.resolve()).replace("'", "''")
    assert f"$path = '{quoted}'" in script
    assert "Wait-Process -Id 4321 -ErrorAction SilentlyContinue" in script
    assert "Remove-Item -LiteralPath $path -Recurse -Force -ErrorAction Stop" in script
    assert "MessageBox" in script
    assert str(root.resolve()) not in args[-1]


def test_windows_portable_removal_command_doubles_typographic_apostrophes(tmp_path):
    root, exe = _portable_layout(tmp_path / "Photos d’André", "Azimut")
    plan = prepare_uninstall(InstallTarget(InstallKind.PORTABLE, None,
                                           install_path=exe, install_root=root))
    _program, args = windows_portable_removal_command(plan, pid=4321)
    script = base64.b64decode(args[-1]).decode("utf-16le")
    assert "Photos d’’André" in script
    assert "Photos d’André" not in script


@pytest.mark.parametrize("apostrophe", ["'", "\u2018", "\u2019", "\u201a", "\u201b"])
def test_windows_portable_removal_command_doubles_all_five_apostrophes(tmp_path, apostrophe):
    root, exe = _portable_layout(tmp_path / f"Photos{apostrophe}Andre", "Azimut")
    plan = prepare_uninstall(InstallTarget(InstallKind.PORTABLE, None,
                                           install_path=exe, install_root=root))
    _program, args = windows_portable_removal_command(plan, pid=4321)
    script = base64.b64decode(args[-1]).decode("utf-16le")
    assert f"Photos{apostrophe}{apostrophe}Andre" in script
    assert f"Photos{apostrophe}Andre" not in script


def test_prepare_uninstall_portable_refuses_a_user_file_in_the_folder(tmp_path):
    root, exe = _portable_layout(tmp_path)
    photo = root / "photo.jpg"
    photo.write_bytes(b"photo perso")
    with pytest.raises(UninstallError) as error:
        prepare_uninstall(InstallTarget(InstallKind.PORTABLE, None,
                                        install_path=exe, install_root=root))
    assert error.value.code == "uninstall_target_invalid"
    assert photo.read_bytes() == b"photo perso"
    photo.unlink()
    plan = prepare_uninstall(InstallTarget(InstallKind.PORTABLE, None,
                                           install_path=exe, install_root=root))
    assert plan.method == "portable"


def test_windows_portable_removal_command_rejects_invalid_plan():
    with pytest.raises(UninstallError) as error:
        windows_portable_removal_command(
            UninstallPlan(InstallKind.APPIMAGE, "appimage", path=Path("/tmp/Azimut")), pid=42)
    assert error.value.code == "uninstall_unsupported"
    with pytest.raises(UninstallError) as error:
        windows_portable_removal_command(
            UninstallPlan(InstallKind.PORTABLE, "portable", path=Path("/tmp/Azimut")), pid=0)
    assert error.value.code == "uninstall_target_invalid"


def test_prepare_uninstall_dmg_accepts_verified_bundle(tmp_path):
    root, exe = _dmg_layout(tmp_path)
    plan = prepare_uninstall(InstallTarget(InstallKind.DMG, "macos-universal-dmg",
                                           install_path=exe, install_root=root))
    assert plan.kind is InstallKind.DMG
    assert plan.method == "dmg"
    assert plan.path == root.resolve()
    assert plan.executable == exe.resolve()


def test_prepare_uninstall_dmg_rejects_unverified_bundles(tmp_path, monkeypatch):
    root, exe = _dmg_layout(tmp_path)
    (root / "Contents" / "Info.plist").unlink()
    with pytest.raises(UninstallError) as error:
        prepare_uninstall(InstallTarget(InstallKind.DMG, None,
                                        install_path=exe, install_root=root))
    assert error.value.code == "uninstall_target_invalid"

    _file(root / "Contents" / "Info.plist", b"plist")
    outside = _file(tmp_path / "ailleurs" / "Azimut", b"#!/bin/sh\n")
    with pytest.raises(UninstallError) as error:
        prepare_uninstall(InstallTarget(InstallKind.DMG, None,
                                        install_path=outside, install_root=root))
    assert error.value.code == "uninstall_target_invalid"

    not_app = tmp_path / "Azimut"
    not_app.mkdir()
    _file(not_app / "Contents" / "Info.plist", b"plist")
    bad_exe = _file(not_app / "Contents" / "MacOS" / "Azimut", b"#!/bin/sh\n")
    with pytest.raises(UninstallError) as error:
        prepare_uninstall(InstallTarget(InstallKind.DMG, None,
                                        install_path=bad_exe, install_root=not_app))
    assert error.value.code == "uninstall_target_invalid"

    monkeypatch.setattr(mod.os, "access", lambda *_args: False)
    with pytest.raises(UninstallError) as error:
        prepare_uninstall(InstallTarget(InstallKind.DMG, None,
                                        install_path=exe, install_root=root))
    assert error.value.code == "uninstall_read_only"


@pytest.mark.skipif(os.name != "posix", reason="Script shell POSIX")
def test_removal_command_moves_dmg_bundle_to_trash(tmp_path):
    root, exe = _dmg_layout(tmp_path)
    plan = prepare_uninstall(InstallTarget(InstallKind.DMG, None,
                                           install_path=exe, install_root=root))
    trash = tmp_path / "Trash"
    (trash / "Azimut.app").mkdir(parents=True)
    program, args = removal_command(plan, pid=2**31 - 1, trash_dir=trash)
    assert program == "/bin/sh"
    assert args[-2:] == [str(root.resolve()), str(trash)]
    assert str(root.resolve()) not in args[1]
    assert "alert='display alert" in args[1]
    assert 'if ! mkdir -p "$3"' in args[1]
    result = subprocess.run([program, *args], capture_output=True, text=True,
                            timeout=5, check=False)
    assert result.returncode == 0, result.stderr
    assert not root.exists()
    assert (trash / "Azimut.app-1").is_dir()
    assert (trash / "Azimut.app").is_dir()

    with pytest.raises(UninstallError) as error:
        removal_command(plan, pid=42, trash_dir=Path("relatif"))
    assert error.value.code == "uninstall_target_invalid"
    program, args = removal_command(plan, pid=42)
    assert args[-1] == str(Path.home() / ".Trash")
    assert program == "/bin/sh"


def test_prepare_uninstall_store_and_unknown_are_distinct():
    with pytest.raises(UninstallError) as error:
        prepare_uninstall(InstallTarget(InstallKind.STORE, None))
    assert error.value.code == "uninstall_store_managed"
    with pytest.raises(UninstallError) as error:
        prepare_uninstall(InstallTarget(InstallKind.UNKNOWN, None))
    assert error.value.code == "uninstall_unsupported"
