"""Tests : préparation et exécution de la désinstallation d'Azimut."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from azimut.core.updates import install as install_mod
from azimut.core.updates import uninstall as mod
from azimut.core.updates.apply import UpdateApplyError
from azimut.core.updates.install import InstallKind, InstallTarget
from azimut.core.updates.uninstall import (
    UninstallError,
    UninstallPlan,
    prepare_uninstall,
    removal_command,
    remove_system_package_plan,
)


def _executable(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"#!/bin/sh\n")
    path.chmod(0o755)
    return path


def test_prepare_uninstall_rejects_unsupported_kinds():
    with pytest.raises(UninstallError) as error:
        prepare_uninstall(InstallTarget(InstallKind.UNKNOWN, None))
    assert error.value.code == "uninstall_unsupported"


def test_prepare_uninstall_store_points_to_windows_settings():
    with pytest.raises(UninstallError) as error:
        prepare_uninstall(InstallTarget(InstallKind.STORE, None))
    assert error.value.code == "uninstall_store_managed"
    assert "Microsoft Store" in str(error.value)
    assert "Paramètres" in str(error.value)


@pytest.mark.skipif(os.name != "posix", reason="Permissions POSIX et script shell")
def test_prepare_uninstall_appimage_accepts_regular_executable(tmp_path):
    appimage = _executable(tmp_path / "Mon Azimut (test).AppImage")
    plan = prepare_uninstall(InstallTarget(InstallKind.APPIMAGE, "linux-x64-appimage",
                                            install_path=appimage))
    assert plan.kind is InstallKind.APPIMAGE
    assert plan.method == "appimage"
    assert plan.path == appimage.resolve()
    program, args = removal_command(plan, pid=os.getpid())
    assert program == "/bin/sh"
    assert args[0] == "-c"
    assert args[-1] == str(appimage.resolve())
    assert str(appimage.resolve()) not in args[1]
    assert "rm -f --" in args[1]


@pytest.mark.skipif(os.name != "posix", reason="Permissions POSIX")
def test_prepare_uninstall_appimage_rejects_non_executable_and_directory(tmp_path):
    plain = tmp_path / "Azimut.AppImage"
    plain.write_bytes(b"x")
    plain.chmod(0o644)
    with pytest.raises(UninstallError) as error:
        prepare_uninstall(InstallTarget(InstallKind.APPIMAGE, None, install_path=plain))
    assert error.value.code == "uninstall_target_invalid"

    folder = tmp_path / "Dossier.AppImage"
    folder.mkdir()
    with pytest.raises(UninstallError) as error:
        prepare_uninstall(InstallTarget(InstallKind.APPIMAGE, None, install_path=folder))
    assert error.value.code == "uninstall_target_invalid"

    dangling = tmp_path / "Casse.AppImage"
    dangling.symlink_to("absent.AppImage")
    with pytest.raises(UninstallError) as error:
        prepare_uninstall(InstallTarget(InstallKind.APPIMAGE, None, install_path=dangling))
    assert error.value.code == "uninstall_target_invalid"

    not_executable = tmp_path / "PasExecutable.AppImage"
    not_executable.write_bytes(b"x")
    not_executable.chmod(0o644)
    link = tmp_path / "Lien.AppImage"
    link.symlink_to(not_executable)
    with pytest.raises(UninstallError) as error:
        prepare_uninstall(InstallTarget(InstallKind.APPIMAGE, None, install_path=link))
    assert error.value.code == "uninstall_target_invalid"

    with pytest.raises(UninstallError) as error:
        prepare_uninstall(InstallTarget(InstallKind.APPIMAGE, None,
                                        install_path=Path("relatif.AppImage")))
    assert error.value.code == "uninstall_target_invalid"
    with pytest.raises(UninstallError) as error:
        prepare_uninstall(InstallTarget(InstallKind.APPIMAGE, None))
    assert error.value.code == "uninstall_target_invalid"


@pytest.mark.skipif(os.name != "posix", reason="Liens symboliques POSIX")
def test_prepare_uninstall_appimage_accepts_fixed_alias_and_removes_it(tmp_path):
    real = _executable(tmp_path / "Azimut-0.6.0-linux-x86_64.AppImage")
    alias = tmp_path / "Azimut.AppImage"
    alias.symlink_to(real.name)

    plan = prepare_uninstall(InstallTarget(InstallKind.APPIMAGE, "linux-x64-appimage",
                                            install_path=real))
    assert plan.path == real.resolve()
    assert plan.aliases == (alias,)
    program, args = removal_command(plan, pid=2**31 - 1)
    result = subprocess.run([program, *args], capture_output=True, text=True,
                            timeout=5, check=False)
    assert result.returncode == 0, result.stderr
    assert not real.exists()
    assert not alias.exists()
    assert not alias.is_symlink()

    real2 = _executable(tmp_path / "Azimut-0.7.0-linux-x86_64.AppImage")
    alias2 = tmp_path / "Azimut.AppImage"
    alias2.symlink_to(real2.name)
    plan_from_alias = prepare_uninstall(InstallTarget(
        InstallKind.APPIMAGE, None, install_path=alias2))
    assert plan_from_alias.path == real2.resolve()
    assert plan_from_alias.aliases == (alias2,)


@pytest.mark.skipif(os.name != "posix", reason="Liens symboliques POSIX")
def test_appimage_removal_never_deletes_regular_file_at_alias_name(tmp_path):
    real = _executable(tmp_path / "Azimut-0.6.0-linux-x86_64.AppImage")
    alias = tmp_path / "Azimut.AppImage"
    alias.symlink_to(real.name)
    plan = prepare_uninstall(InstallTarget(InstallKind.APPIMAGE, None, install_path=real))
    alias.unlink()
    alias.write_bytes(b"fichier utilisateur")
    program, args = removal_command(plan, pid=2**31 - 1)
    result = subprocess.run([program, *args], capture_output=True, text=True,
                            timeout=5, check=False)
    assert result.returncode == 0, result.stderr
    assert not real.exists()
    assert alias.read_bytes() == b"fichier utilisateur"


@pytest.mark.skipif(os.name != "posix", reason="Liens et scripts POSIX")
def test_prepare_uninstall_appimage_removes_managed_shortcut_and_icon(tmp_path, monkeypatch):
    from azimut.core.updates import launchers

    monkeypatch.setenv("XDG_DATA_DIRS", str(tmp_path / "system-share"))
    source = _executable(tmp_path / "Azimut-0.6.0-linux-x86_64.AppImage")
    icon = tmp_path / "azimut.png"
    icon.write_bytes(b"\x89PNG icone")
    setup = launchers.install_appimage(source, icon_source=icon)
    assert setup.desktop_shortcut is not None
    copied_icon = setup.path.parent / launchers.MANAGED_ICON_NAME
    assert copied_icon.is_file()
    application_entry = launchers.user_applications_dir() / launchers.DESKTOP_ENTRY_NAME
    assert application_entry.is_file()
    custom_icon = launchers.user_icon_theme_dir() / "48x48" / "apps" / "azimut.png"
    custom_icon.parent.mkdir(parents=True)
    custom_icon.write_bytes(b"icone personnelle")

    plan = prepare_uninstall(InstallTarget(
        InstallKind.APPIMAGE, "linux-x64-appimage", install_path=setup.path))
    assert plan.cleanup == (setup.desktop_shortcut, copied_icon, application_entry)
    program, args = removal_command(plan, pid=2**31 - 1)
    result = subprocess.run([program, *args], capture_output=True, text=True,
                            timeout=5, check=False)
    assert result.returncode == 0, result.stderr
    assert not setup.path.exists()
    assert not setup.stable.exists() and not setup.stable.is_symlink()
    assert not setup.desktop_shortcut.exists()
    assert not copied_icon.exists()
    assert not application_entry.exists()
    assert custom_icon.read_bytes() == b"icone personnelle"


@pytest.mark.skipif(os.name != "posix", reason="Liens et scripts POSIX")
def test_prepare_uninstall_appimage_without_alias_still_removes_launchers(tmp_path, monkeypatch):
    import struct
    import zlib

    from azimut.core.updates import launchers

    monkeypatch.setenv("XDG_DATA_DIRS", str(tmp_path / "system-share"))

    def png(size: int) -> bytes:
        def chunk(kind: bytes, data: bytes) -> bytes:
            return (struct.pack(">I", len(data)) + kind + data
                    + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))

        raw = b"".join(b"\x00" + b"\x10\x20\x30\xff" * size for _ in range(size))
        return (b"\x89PNG\r\n\x1a\n"
                + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(raw))
                + chunk(b"IEND", b""))

    source = _executable(tmp_path / "Downloads" / "Azimut-0.9.0-linux-x86_64.AppImage")
    hicolor = tmp_path / "mount" / "hicolor"
    for size in (48, 256):
        path = hicolor / f"{size}x{size}" / "apps" / "azimut.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(png(size))
    setup = launchers.install_appimage(source, icon_source=hicolor)
    assert setup.desktop_shortcut is not None
    entry = launchers.user_applications_dir() / launchers.DESKTOP_ENTRY_NAME
    icons = launchers.managed_theme_icons()
    assert len(icons) == 2
    # Le lien fixe est supprimé à la main avant la désinstallation.
    assert setup.stable.is_symlink()
    setup.stable.unlink()

    plan = prepare_uninstall(InstallTarget(
        InstallKind.APPIMAGE, "linux-x64-appimage", install_path=setup.path))
    assert set(plan.cleanup) == {setup.desktop_shortcut, entry, *icons}
    program, args = removal_command(plan, pid=2**31 - 1)
    result = subprocess.run([program, *args], capture_output=True, text=True,
                            timeout=5, check=False)
    assert result.returncode == 0, result.stderr
    assert not setup.path.exists()
    assert not setup.desktop_shortcut.exists()
    assert not entry.exists()
    assert all(not icon.exists() for icon in icons)


@pytest.mark.skipif(os.name != "posix", reason="Liens et scripts POSIX")
def test_prepare_uninstall_appimage_removes_theme_icons_and_application_entry(tmp_path, monkeypatch):
    import struct
    import zlib

    from azimut.core.updates import launchers

    monkeypatch.setenv("XDG_DATA_DIRS", str(tmp_path / "system-share"))

    def png(size: int) -> bytes:
        def chunk(kind: bytes, data: bytes) -> bytes:
            return (struct.pack(">I", len(data)) + kind + data
                    + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))

        raw = b"".join(b"\x00" + b"\x10\x20\x30\xff" * size for _ in range(size))
        return (b"\x89PNG\r\n\x1a\n"
                + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(raw))
                + chunk(b"IEND", b""))

    source = _executable(tmp_path / "Downloads" / "Azimut-0.9.0-linux-x86_64.AppImage")
    hicolor = tmp_path / "mount" / "hicolor"
    for size in (48, 256):
        path = hicolor / f"{size}x{size}" / "apps" / "azimut.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(png(size))
    setup = launchers.install_appimage(source, icon_source=hicolor)
    assert setup.desktop_shortcut is not None
    entry = launchers.user_applications_dir() / launchers.DESKTOP_ENTRY_NAME
    icons = launchers.managed_theme_icons()
    assert entry.is_file()
    assert len(icons) == 2

    plan = prepare_uninstall(InstallTarget(
        InstallKind.APPIMAGE, "linux-x64-appimage", install_path=setup.path))
    assert set(plan.cleanup) == {setup.desktop_shortcut, entry, *icons}
    program, args = removal_command(plan, pid=2**31 - 1)
    result = subprocess.run([program, *args], capture_output=True, text=True,
                            timeout=5, check=False)
    assert result.returncode == 0, result.stderr
    assert not setup.path.exists()
    assert not setup.desktop_shortcut.exists()
    assert not entry.exists()
    assert all(not icon.exists() for icon in icons)


@pytest.mark.skipif(os.name != "posix", reason="Liens et scripts POSIX")
def test_appimage_removal_preserves_unmanaged_shortcut_and_modified_file(tmp_path):
    from azimut.core.updates import launchers

    source = _executable(tmp_path / "Azimut-0.6.0-linux-x86_64.AppImage")
    setup = launchers.install_appimage(source)
    assert setup.desktop_shortcut is not None
    desktop = setup.desktop_shortcut.parent
    custom = desktop / "mon-azimut.desktop"
    custom.write_text(
        f"[Desktop Entry]\nType=Application\nName=Azimut\nExec={setup.stable}\n",
        encoding="utf-8")

    plan = prepare_uninstall(InstallTarget(
        InstallKind.APPIMAGE, None, install_path=setup.path))
    assert custom not in plan.cleanup
    # Le raccourci géré est remplacé par un fichier utilisateur après la préparation :
    # le script ne doit pas le supprimer sans le marqueur Azimut.
    setup.desktop_shortcut.write_text("fichier utilisateur\n", encoding="utf-8")
    program, args = removal_command(plan, pid=2**31 - 1)
    result = subprocess.run([program, *args], capture_output=True, text=True,
                            timeout=5, check=False)
    assert result.returncode == 0, result.stderr
    assert not setup.path.exists()
    assert custom.read_text(encoding="utf-8").startswith("[Desktop Entry]")
    assert setup.desktop_shortcut.read_text(encoding="utf-8") == "fichier utilisateur\n"


@pytest.mark.skipif(os.name != "posix", reason="Permissions POSIX")
def test_prepare_uninstall_appimage_refuses_read_only_parent(tmp_path, monkeypatch):
    appimage = _executable(tmp_path / "Azimut.AppImage")
    resolved = appimage.resolve()

    def fake_access(path, mode):
        return Path(path) == resolved and mode == os.X_OK

    monkeypatch.setattr(mod.os, "access", fake_access)
    with pytest.raises(UninstallError) as error:
        prepare_uninstall(InstallTarget(InstallKind.APPIMAGE, None, install_path=appimage))
    assert error.value.code == "uninstall_read_only"


def test_prepare_uninstall_tar_accepts_official_archive_and_folder_layouts(tmp_path):
    root = tmp_path / "Azimut-0.5.0-linux-x86_64"
    exe = _executable(root / "Azimut" / "Azimut")
    (root / "LISEZMOI.txt").write_text("notice", encoding="utf-8")
    plan = prepare_uninstall(InstallTarget(InstallKind.TAR, "linux-x64-tar",
                                           install_path=exe, install_root=root))
    assert plan.kind is InstallKind.TAR
    assert plan.method == "tar"
    assert plan.path == root.resolve()

    folder = tmp_path / "Azimut"
    exe2 = _executable(folder / "Azimut")
    plan2 = prepare_uninstall(InstallTarget(InstallKind.TAR, None,
                                            install_path=exe2, install_root=folder))
    assert plan2.path == folder.resolve()


def test_prepare_uninstall_tar_refuses_user_files_in_root_and_app_folder(tmp_path):
    root = tmp_path / "Azimut-0.5.0-linux-x86_64"
    exe = _executable(root / "Azimut" / "Azimut")
    (root / "LISEZMOI.txt").write_text("notice", encoding="utf-8")
    photo = root / "photo.jpg"
    photo.write_bytes(b"photo perso")
    with pytest.raises(UninstallError) as error:
        prepare_uninstall(InstallTarget(InstallKind.TAR, None,
                                        install_path=exe, install_root=root))
    assert error.value.code == "uninstall_target_invalid"
    assert photo.read_bytes() == b"photo perso"
    photo.unlink()
    plan = prepare_uninstall(InstallTarget(InstallKind.TAR, None,
                                           install_path=exe, install_root=root))
    assert plan.method == "tar"

    folder = tmp_path / "Azimut"
    exe2 = _executable(folder / "Azimut")
    (folder / "_internal").mkdir()
    (folder / "LICENSE").write_text("licence", encoding="utf-8")
    (folder / "notes.txt").write_text("perso", encoding="utf-8")
    with pytest.raises(UninstallError) as error:
        prepare_uninstall(InstallTarget(InstallKind.TAR, None,
                                        install_path=exe2, install_root=folder))
    assert error.value.code == "uninstall_target_invalid"
    (folder / "notes.txt").unlink()
    plan2 = prepare_uninstall(InstallTarget(InstallKind.TAR, None,
                                             install_path=exe2, install_root=folder))
    assert plan2.method == "tar"


def test_prepare_uninstall_tar_rejects_unrelated_directories(tmp_path):
    root = tmp_path / "Azimut-0.5.0-linux-x86_64"
    exe = _executable(root / "Azimut" / "Azimut")
    with pytest.raises(UninstallError) as error:
        prepare_uninstall(InstallTarget(InstallKind.TAR, None, install_path=exe, install_root=root))
    assert error.value.code == "uninstall_target_invalid"

    other = tmp_path / "Documents"
    exe_other = _executable(other / "Azimut" / "Azimut")
    (other / "LISEZMOI.txt").write_text("notice", encoding="utf-8")
    with pytest.raises(UninstallError) as error:
        prepare_uninstall(InstallTarget(InstallKind.TAR, None,
                                        install_path=exe_other, install_root=other))
    assert error.value.code == "uninstall_target_invalid"

    (root / "LISEZMOI.txt").write_text("notice", encoding="utf-8")
    outside = _executable(tmp_path / "ailleurs")
    with pytest.raises(UninstallError) as error:
        prepare_uninstall(InstallTarget(InstallKind.TAR, None,
                                        install_path=outside, install_root=root))
    assert error.value.code == "uninstall_target_invalid"
    with pytest.raises(UninstallError) as error:
        prepare_uninstall(InstallTarget(InstallKind.TAR, None, install_root=root))
    assert error.value.code == "uninstall_target_invalid"


@pytest.mark.skipif(os.name != "posix", reason="Permissions POSIX")
def test_prepare_uninstall_tar_refuses_read_only_parent(tmp_path, monkeypatch):
    root = tmp_path / "Azimut-0.5.0-linux-x86_64"
    exe = _executable(root / "Azimut" / "Azimut")
    (root / "LISEZMOI.txt").write_text("notice", encoding="utf-8")
    monkeypatch.setattr(mod.os, "access", lambda *_args: False)
    with pytest.raises(UninstallError) as error:
        prepare_uninstall(InstallTarget(InstallKind.TAR, None,
                                        install_path=exe, install_root=root))
    assert error.value.code == "uninstall_read_only"


@pytest.mark.skipif(os.name != "posix", reason="Script shell POSIX")
def test_removal_command_runs_after_process_exit_for_appimage_and_tar(tmp_path):
    appimage = _executable(tmp_path / "Azimut test's.AppImage")
    plan = prepare_uninstall(InstallTarget(InstallKind.APPIMAGE, None, install_path=appimage))
    program, args = removal_command(plan, pid=2**31 - 1)
    result = subprocess.run([program, *args], capture_output=True, text=True,
                            timeout=5, check=False)
    assert result.returncode == 0, result.stderr
    assert not appimage.exists()

    root = tmp_path / "Azimut-0.5.0-linux-x86_64"
    exe = _executable(root / "Azimut" / "Azimut")
    (root / "LISEZMOI.txt").write_text("notice", encoding="utf-8")
    plan_tar = prepare_uninstall(InstallTarget(InstallKind.TAR, None,
                                               install_path=exe, install_root=root))
    program, args = removal_command(plan_tar, pid=2**31 - 1)
    assert "rm -rf --" in args[1]
    result = subprocess.run([program, *args], capture_output=True, text=True,
                            timeout=5, check=False)
    assert result.returncode == 0, result.stderr
    assert not root.exists()


@pytest.mark.skipif(os.name != "posix", reason="Script shell POSIX")
def test_removal_command_aborts_when_process_is_still_running(tmp_path):
    appimage = _executable(tmp_path / "Azimut.AppImage")
    plan = prepare_uninstall(InstallTarget(InstallKind.APPIMAGE, None, install_path=appimage))
    program, args = removal_command(plan, pid=2**31 - 1)
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        shortened = list(args)
        shortened[1] = shortened[1].replace('"$i" -lt 600', '"$i" -lt 1')
        shortened[3] = str(sleeper.pid)
        result = subprocess.run([program, *shortened], capture_output=True, text=True,
                                timeout=5, check=False)
        assert result.returncode == 1
        assert appimage.exists()
    finally:
        sleeper.terminate()
        sleeper.wait(timeout=5)


def test_clear_update_downloads_removes_packages_without_raising(tmp_path):
    cache = tmp_path / "cache"
    (cache / "0.6.0").mkdir(parents=True)
    (cache / "0.6.0" / "Azimut-0.6.0-linux-x86_64.rpm").write_bytes(b"paquet")
    mod.clear_update_downloads(cache)
    assert list(cache.iterdir()) == []
    mod.clear_update_downloads(tmp_path / "absent")


def test_remove_system_package_plan_calls_package_removal_and_wraps_error(monkeypatch):
    plan = UninstallPlan(InstallKind.RPM, "package", package_name="azimut")
    calls: list[tuple[object, object]] = []
    monkeypatch.setattr(mod, "remove_system_package",
                        lambda kind, name, runner=None: calls.append((kind, name)))
    remove_system_package_plan(plan)
    assert calls == [(InstallKind.RPM, "azimut")]

    def refuse(_kind, _name, runner=None):
        raise UpdateApplyError("refus", code="uninstall_package_auth_cancelled")

    monkeypatch.setattr(mod, "remove_system_package", refuse)
    with pytest.raises(UninstallError) as error:
        remove_system_package_plan(plan)
    assert error.value.code == "uninstall_package_auth_cancelled"

    with pytest.raises(UninstallError) as error:
        remove_system_package_plan(UninstallPlan(InstallKind.APPIMAGE, "appimage",
                                                 path=Path("/tmp/Azimut.AppImage")))
    assert error.value.code == "uninstall_unsupported"


def test_prepare_package_uninstall_checks_support_and_owner(monkeypatch, tmp_path):
    executable = tmp_path / "Azimut"
    executable.write_bytes(b"x")
    target = InstallTarget(InstallKind.DEB, "linux-x64-deb", install_path=executable)

    monkeypatch.setattr(mod, "can_remove_package", lambda _kind: False)
    with pytest.raises(UninstallError) as error:
        prepare_uninstall(target)
    assert error.value.code == "uninstall_package_tool_missing"

    monkeypatch.setattr(mod, "can_remove_package", lambda _kind: True)
    monkeypatch.setattr(mod, "linux_package_name", lambda _kind, _path: None)
    with pytest.raises(UninstallError) as error:
        prepare_uninstall(target)
    assert error.value.code == "uninstall_package_unknown"

    seen: list[tuple[object, object]] = []
    monkeypatch.setattr(mod, "linux_package_name",
                        lambda kind, path: (seen.append((kind, path)), "azimut")[1])
    plan = prepare_uninstall(target)
    assert plan.kind is InstallKind.DEB
    assert plan.method == "package"
    assert plan.package_name == "azimut"
    assert seen == [(InstallKind.DEB, executable)]

    with pytest.raises(UninstallError) as error:
        prepare_uninstall(InstallTarget(InstallKind.RPM, None))
    assert error.value.code == "uninstall_target_invalid"


def test_linux_package_name_parses_rpm_and_dpkg(monkeypatch, tmp_path):
    executable = tmp_path / "Azimut"
    executable.write_bytes(b"x")
    commands: list[list[str]] = []

    def runner_for(stdout: str, returncode: int = 0):
        def runner(command, **_kwargs):
            commands.append(list(command))
            return SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")
        return runner

    monkeypatch.setattr(install_mod, "_find_package_tool",
                        lambda name: {"rpm": "/usr/bin/rpm", "dpkg-query": "/usr/bin/dpkg-query",
                                      "dpkg": None}.get(name))
    assert install_mod.linux_package_name(InstallKind.RPM, executable,
                                          runner=runner_for("azimut\n")) == "azimut"
    assert any("--qf" in command for command in commands)
    assert commands[0][-1] == str(executable)

    commands.clear()
    monkeypatch.setattr(install_mod, "_find_package_tool",
                        lambda name: "/usr/bin/dpkg-query" if name == "dpkg-query" else None)
    assert install_mod.linux_package_name(
        InstallKind.DEB, executable,
        runner=runner_for("azimut:amd64: /opt/azimut/Azimut\n")) == "azimut"
    assert commands[0][:2] == ["/usr/bin/dpkg-query", "-S"]

    assert install_mod.linux_package_name(
        InstallKind.DEB, executable,
        runner=runner_for("python3: /opt/azimut/Azimut\n")) is None
    assert install_mod.linux_package_name(
        InstallKind.RPM, executable, runner=runner_for("azimut\n", returncode=1)) is None
    assert install_mod.linux_package_name(InstallKind.APPIMAGE, executable) is None
