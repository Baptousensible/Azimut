"""Tests : lien fixe de l'AppImage et redirection des raccourcis ``.desktop``."""
from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest

from azimut.core.updates import launchers

POSIX_ONLY = pytest.mark.skipif(os.name != "posix", reason="Liens symboliques POSIX")


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


@POSIX_ONLY
def test_rewrite_uses_user_dirs_desktop_folder_and_preserves_formatting(tmp_path):
    home = tmp_path / "home"
    _write(home / ".config" / "user-dirs.dirs",
           'XDG_DESKTOP_DIR="$HOME/Bureau Perso"\n')
    old = "/srv/old/Azimut-0.5.0-linux-x86_64.AppImage"
    new = "/srv/stable/Azimut.AppImage"
    desktop = _write(
        home / "Bureau Perso" / "azimut.desktop",
        "[Desktop Entry]\r\nType=Application\r\n"
        f'Exec="{old}" %U\r\nTryExec={old}\r\nName=Azimut\r\n')
    menu = _write(
        home / ".local" / "share" / "applications" / "menu.desktop",
        f'[Desktop Entry]\nExec=sh -c "{old}" --flag %F\n')
    default_desktop = _write(
        home / "Desktop" / "autre.desktop", f"[Desktop Entry]\nExec={old}\n")

    changed = launchers.rewrite_appimage_shortcuts(Path(old), Path(new), home=home)

    assert set(changed) == {desktop, menu, default_desktop}
    assert desktop.read_bytes() == (
        "[Desktop Entry]\r\nType=Application\r\n"
        "Exec=/srv/stable/Azimut.AppImage %U\r\n"
        "TryExec=/srv/stable/Azimut.AppImage\r\nName=Azimut\r\n").encode("utf-8")
    assert menu.read_text(encoding="utf-8") == (
        "[Desktop Entry]\nExec=sh -c /srv/stable/Azimut.AppImage --flag %F\n")
    assert default_desktop.read_text(encoding="utf-8") == (
        "[Desktop Entry]\nExec=/srv/stable/Azimut.AppImage\n")
    assert launchers.rewrite_appimage_shortcuts(Path(old), Path(new), home=home) == []


@POSIX_ONLY
def test_rewrite_quotes_paths_with_spaces_and_shell_characters(tmp_path):
    home = tmp_path / "home"
    old = tmp_path / "old" / "Azimut-0.5.0-linux-x86_64.AppImage"
    new = tmp_path / "Mes $Apps 100%" / "Azimut.AppImage"
    entry = _write(home / "Desktop" / "azimut.desktop",
                   f"[Desktop Entry]\nExec={old} %F\n")

    changed = launchers.rewrite_appimage_shortcuts(old, new, home=home)

    assert changed == [entry]
    escaped = str(new).replace("$", r"\$").replace("%", "%%")
    assert entry.read_text(encoding="utf-8") == (
        f'[Desktop Entry]\nExec="{escaped}" %F\n')


@POSIX_ONLY
def test_rewrite_matches_percent_escaped_like_desktop_spec(tmp_path):
    home = tmp_path / "home"
    old = tmp_path / "100%" / "Azimut-0.5.0-linux-x86_64.AppImage"
    new = tmp_path / "100%" / "Azimut.AppImage"
    encoded_old = str(old).replace("%", "%%")
    entry = _write(home / "Desktop" / "azimut.desktop",
                   f'[Desktop Entry]\nExec="{encoded_old}" %F\n')

    assert launchers.rewrite_appimage_shortcuts(old, new, home=home) == [entry]
    assert entry.read_text(encoding="utf-8") == (
        f"[Desktop Entry]\nExec={str(new).replace('%', '%%')} %F\n")


@POSIX_ONLY
def test_rewrite_preserves_quoted_tryexec_style(tmp_path):
    home = tmp_path / "home"
    old = "/srv/old/Azimut.AppImage"
    new = "/srv/new path/Azimut.AppImage"
    entry = _write(home / "Desktop" / "a.desktop",
                   f'[Desktop Entry]\nTryExec="{old}"\n')

    assert launchers.rewrite_appimage_shortcuts(Path(old), Path(new), home=home) == [entry]
    assert entry.read_text(encoding="utf-8") == (
        f'[Desktop Entry]\nTryExec="{new}"\n')


@POSIX_ONLY
def test_rewrite_ignores_symlinks_unrelated_files_and_invalid_text(tmp_path):
    home = tmp_path / "home"
    old = "/srv/old/Azimut.AppImage"
    new = "/srv/new/Azimut.AppImage"
    target = _write(tmp_path / "outside.desktop",
                    f"[Desktop Entry]\nExec={old}\n")
    apps = home / ".local" / "share" / "applications"
    apps.mkdir(parents=True)
    link = apps / "lien.desktop"
    link.symlink_to(target)
    unrelated = _write(apps / "autre.desktop", "[Desktop Entry]\nExec=/usr/bin/x\n")
    invalid = apps / "invalide.desktop"
    invalid.write_bytes(b"\xff\xfeExec=" + old.encode("utf-8"))
    text = _write(apps / "notes.txt", f"Exec={old}\n")

    assert launchers.rewrite_appimage_shortcuts(Path(old), Path(new), home=home) == []

    assert target.read_text(encoding="utf-8") == f"[Desktop Entry]\nExec={old}\n"
    assert link.is_symlink()
    assert unrelated.read_text(encoding="utf-8") == "[Desktop Entry]\nExec=/usr/bin/x\n"
    assert text.read_text(encoding="utf-8") == f"Exec={old}\n"


@POSIX_ONLY
def test_rewrite_rejects_a_new_path_with_a_newline(tmp_path):
    home = tmp_path / "home"
    old = "/srv/old/Azimut.AppImage"
    new = "/srv/new\n[Desktop Action]\nName=Injection/Azimut.AppImage"
    entry = _write(home / "Desktop" / "azimut.desktop",
                   f"[Desktop Entry]\nExec={old} %F\nTryExec={old}\n")
    assert launchers.rewrite_appimage_shortcuts(Path(old), Path(new), home=home) == []
    assert entry.read_text(encoding="utf-8") == (
        f"[Desktop Entry]\nExec={old} %F\nTryExec={old}\n")


def test_rewrite_is_a_noop_without_shortcut_folder_or_same_path(tmp_path):
    home = tmp_path / "vide"
    home.mkdir()
    assert launchers.rewrite_appimage_shortcuts(
        "/srv/a/Azimut.AppImage", "/srv/a/Azimut.AppImage", home=home) == []
    assert launchers.rewrite_appimage_shortcuts(
        "/srv/old/Azimut.AppImage", "/srv/new/Azimut.AppImage", home=home) == []


@POSIX_ONLY
def test_repair_redirects_shortcuts_to_a_missing_previous_sibling(tmp_path):
    home = tmp_path / "home"
    apps = tmp_path / "apps"
    apps.mkdir()
    current = apps / "Azimut-0.6.0-linux-x86_64.AppImage"
    current.write_bytes(b"new")
    missing_old = apps / "Azimut-0.5.0-linux-x86_64.AppImage"
    alias = apps / launchers.APPIMAGE_ALIAS_NAME
    entry = _write(home / "Desktop" / "azimut.desktop",
                   f"[Desktop Entry]\nExec={missing_old} %U\n")
    other = _write(home / "Desktop" / "autre.desktop",
                   "[Desktop Entry]\nExec=/usr/bin/autre\n")
    kept_old = apps / "Azimut-0.4.0-linux-x86_64.AppImage"
    kept_old.write_bytes(b"ancienne copie")
    kept_entry = _write(home / "Desktop" / "ancienne.desktop",
                        f"[Desktop Entry]\nExec={kept_old}\n")
    elsewhere = tmp_path / "ailleurs" / "Azimut-0.5.0-linux-x86_64.AppImage"
    elsewhere_entry = _write(home / "Desktop" / "ailleurs.desktop",
                             f"[Desktop Entry]\nExec={elsewhere}\n")

    changed = launchers.repair_stale_appimage_shortcuts(current, alias, home=home)

    assert changed == [entry]
    assert entry.read_text(encoding="utf-8") == (
        f"[Desktop Entry]\nExec={alias} %U\n")
    assert other.read_text(encoding="utf-8") == "[Desktop Entry]\nExec=/usr/bin/autre\n"
    assert kept_entry.read_text(encoding="utf-8") == (
        f"[Desktop Entry]\nExec={kept_old}\n")
    assert elsewhere_entry.read_text(encoding="utf-8") == (
        f"[Desktop Entry]\nExec={elsewhere}\n")


def test_appimage_alias_for_ignores_a_regular_file_with_the_alias_name(tmp_path):
    target = tmp_path / launchers.APPIMAGE_ALIAS_NAME
    target.write_bytes(b"appimage")
    assert launchers.appimage_alias_for(target) is None


@POSIX_ONLY
def test_replace_symlink_uses_real_parent_directory(tmp_path):
    real_dir = tmp_path / "opt" / "bin"
    real_dir.mkdir(parents=True)
    apps = tmp_path / "opt" / "apps"
    apps.mkdir()
    target = apps / "Azimut-0.6.0-linux-x86_64.AppImage"
    target.write_bytes(b"x")
    linked_dir = tmp_path / "home" / "bin"
    linked_dir.parent.mkdir()
    linked_dir.symlink_to(real_dir)
    link = linked_dir / "azimut"

    assert launchers._replace_symlink(link, target)

    assert os.readlink(link) == os.path.relpath(target, real_dir)
    assert link.resolve() == target.resolve()


@POSIX_ONLY
def test_ensure_appimage_launcher_creates_alias_at_startup(tmp_path, monkeypatch):
    real = tmp_path / "Azimut-0.6.0-linux-x86_64.AppImage"
    real.write_bytes(b"appimage")
    real.chmod(0o755)
    alias = tmp_path / launchers.APPIMAGE_ALIAS_NAME

    assert launchers.ensure_appimage_launcher(str(real)) == alias
    assert alias.is_symlink() and alias.resolve() == real.resolve()

    alias.unlink()
    monkeypatch.setenv("APPIMAGE", str(real))
    monkeypatch.setenv("APPDIR", str(tmp_path))
    monkeypatch.setattr(launchers.sys, "executable", str(real))
    assert launchers.ensure_appimage_launcher() == alias
    assert alias.is_symlink() and alias.resolve() == real.resolve()


@POSIX_ONLY
def test_ensure_appimage_launcher_ignores_an_inherited_appimage(tmp_path, monkeypatch):
    other = tmp_path / "Autre.AppImage"
    other.write_bytes(b"appimage")
    other.chmod(0o755)
    monkeypatch.setenv("APPIMAGE", str(other))
    monkeypatch.delenv("APPDIR", raising=False)
    monkeypatch.setattr(launchers.sys, "executable",
                        str(tmp_path / "opt" / "azimut" / "Azimut"))
    assert launchers.ensure_appimage_launcher() is None
    mount = tmp_path / ".mount_Autre"
    mount.mkdir()
    monkeypatch.setenv("APPDIR", str(mount))
    assert launchers.ensure_appimage_launcher() is None


@POSIX_ONLY
def test_ensure_appimage_launcher_repairs_a_stale_shortcut(tmp_path, monkeypatch):
    real = tmp_path / "Azimut-0.6.0-linux-x86_64.AppImage"
    real.write_bytes(b"appimage")
    real.chmod(0o755)
    old = tmp_path / "Azimut-0.5.0-linux-x86_64.AppImage"
    entry = _write(Path.home() / "Desktop" / "azimut.desktop",
                   f"[Desktop Entry]\nExec={old}\n")

    assert launchers.ensure_appimage_launcher(str(real)) == (tmp_path
                                                             / launchers.APPIMAGE_ALIAS_NAME)
    assert entry.read_text(encoding="utf-8") == (
        f"[Desktop Entry]\nExec={tmp_path / launchers.APPIMAGE_ALIAS_NAME}\n")


@POSIX_ONLY
def test_ensure_appimage_launcher_follows_an_alias_and_ignores_invalid_paths(tmp_path, monkeypatch):
    real = tmp_path / "Azimut-0.6.0-linux-x86_64.AppImage"
    real.write_bytes(b"appimage")
    real.chmod(0o755)
    alias = tmp_path / launchers.APPIMAGE_ALIAS_NAME
    alias.symlink_to(real.name)

    assert launchers.ensure_appimage_launcher(str(alias)) == alias
    assert alias.is_symlink() and alias.resolve() == real.resolve()

    monkeypatch.delenv("APPIMAGE", raising=False)
    assert launchers.ensure_appimage_launcher() is None
    assert launchers.ensure_appimage_launcher("relatif.AppImage") is None
    assert launchers.ensure_appimage_launcher(str(tmp_path / "absent.AppImage")) is None
    folder = tmp_path / "dossier.AppImage"
    folder.mkdir()
    assert launchers.ensure_appimage_launcher(str(folder)) is None


@POSIX_ONLY
def test_ensure_appimage_alias_creates_relative_link(tmp_path):
    old = tmp_path / "Azimut-0.5.0-linux-x86_64.AppImage"
    old.write_bytes(b"old")
    new = tmp_path / "Azimut-0.6.0-linux-x86_64.AppImage"
    new.write_bytes(b"new")

    stable = launchers.ensure_appimage_alias(old, new)

    alias = tmp_path / launchers.APPIMAGE_ALIAS_NAME
    assert stable == alias
    assert alias.is_symlink()
    assert os.readlink(alias) == new.name
    assert alias.resolve() == new.resolve()


@POSIX_ONLY
def test_ensure_appimage_alias_repoints_link_after_old_file_removed(tmp_path):
    old = tmp_path / "Azimut-0.5.0-linux-x86_64.AppImage"
    old.write_bytes(b"old")
    alias = tmp_path / launchers.APPIMAGE_ALIAS_NAME
    alias.symlink_to(old.name)
    old.unlink()
    new = tmp_path / "Azimut-0.6.0-linux-x86_64.AppImage"
    new.write_bytes(b"new")

    assert launchers.ensure_appimage_alias(old, new) == alias
    assert alias.is_symlink()
    assert alias.resolve() == new.resolve()


@POSIX_ONLY
def test_ensure_appimage_alias_repoints_old_stale_link(tmp_path):
    old = tmp_path / "Azimut-0.5.0-linux-x86_64.AppImage"
    old.write_bytes(b"old")
    alias = tmp_path / launchers.APPIMAGE_ALIAS_NAME
    alias.symlink_to("Azimut-0.4.0-linux-x86_64.AppImage")
    new = tmp_path / "Azimut-0.6.0-linux-x86_64.AppImage"
    new.write_bytes(b"new")

    assert launchers.ensure_appimage_alias(old, new) == alias
    assert alias.resolve() == new.resolve()


@POSIX_ONLY
def test_ensure_appimage_alias_never_replaces_a_regular_file(tmp_path):
    old = tmp_path / "Azimut-0.5.0-linux-x86_64.AppImage"
    old.write_bytes(b"old")
    new = tmp_path / "Azimut-0.6.0-linux-x86_64.AppImage"
    new.write_bytes(b"new")
    alias = tmp_path / launchers.APPIMAGE_ALIAS_NAME
    alias.write_bytes(b"fichier perso")

    assert launchers.ensure_appimage_alias(old, new) == new.resolve()
    assert alias.is_file() and not alias.is_symlink()
    assert alias.read_bytes() == b"fichier perso"


@POSIX_ONLY
def test_ensure_appimage_alias_leaves_link_to_another_file_intact(tmp_path):
    old = tmp_path / "Azimut-0.5.0-linux-x86_64.AppImage"
    old.write_bytes(b"old")
    new = tmp_path / "Azimut-0.6.0-linux-x86_64.AppImage"
    new.write_bytes(b"new")
    other = tmp_path / "Autre.AppImage"
    other.write_bytes(b"autre")
    alias = tmp_path / launchers.APPIMAGE_ALIAS_NAME
    alias.symlink_to(other.name)

    assert launchers.ensure_appimage_alias(old, new) == new.resolve()
    assert alias.is_symlink()
    assert alias.resolve() == other.resolve()


@POSIX_ONLY
def test_ensure_appimage_alias_leaves_a_dangling_foreign_link_intact(tmp_path):
    old = tmp_path / "Azimut-0.5.0-linux-x86_64.AppImage"
    old.write_bytes(b"old")
    new = tmp_path / "Azimut-0.6.0-linux-x86_64.AppImage"
    new.write_bytes(b"new")
    alias = tmp_path / launchers.APPIMAGE_ALIAS_NAME
    alias.symlink_to("Autre-fichier.AppImage")

    assert launchers.ensure_appimage_alias(old, new) == new.resolve()
    assert alias.is_symlink()
    assert os.readlink(alias) == "Autre-fichier.AppImage"


@POSIX_ONLY
def test_rewrite_redirects_a_shortcut_through_a_symlinked_folder(tmp_path):
    home = tmp_path / "home"
    real_dir = tmp_path / "mnt" / "apps"
    real_dir.mkdir(parents=True)
    linked_dir = tmp_path / "home" / "Apps"
    linked_dir.parent.mkdir(parents=True)
    linked_dir.symlink_to(real_dir)
    old = real_dir / "Azimut-0.5.0-linux-x86_64.AppImage"
    new = real_dir / "Azimut-0.6.0-linux-x86_64.AppImage"
    new.write_bytes(b"new")
    entry = _write(home / "Desktop" / "azimut.desktop",
                   f"[Desktop Entry]\nExec={linked_dir / old.name} %U\n")

    changed = launchers.rewrite_appimage_shortcuts(old, new, home=home)

    assert changed == [entry]
    assert entry.read_text(encoding="utf-8") == (
        f"[Desktop Entry]\nExec={new} %U\n")


@POSIX_ONLY
def test_install_appimage_moves_files_and_creates_desktop_shortcut(tmp_path):
    home = tmp_path / "home"
    _write(home / ".config" / "user-dirs.dirs",
           'XDG_DESKTOP_DIR="$HOME/Bureau Perso"\n')
    source_dir = tmp_path / "downloads"
    source = source_dir / "Azimut-0.8.1-linux-x86_64.AppImage"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"appimage")
    source.chmod(0o755)
    old_alias = source_dir / launchers.APPIMAGE_ALIAS_NAME
    old_alias.symlink_to(source.name)

    result = launchers.install_appimage(source, home=home)

    applications = home / "Applications"
    assert result.moved is True
    assert result.path == applications / source.name
    assert result.path.read_bytes() == b"appimage"
    assert result.stable == applications / launchers.APPIMAGE_ALIAS_NAME
    assert result.stable.is_symlink()
    assert os.readlink(result.stable) == source.name
    assert result.stable.resolve() == result.path.resolve()
    assert not source.exists()
    assert not old_alias.exists() and not old_alias.is_symlink()
    assert launchers.appimage_alias_for(result.path) == result.stable

    desktop = home / "Bureau Perso"
    assert result.created_shortcut is True
    assert result.desktop_shortcut == desktop / "azimut.desktop"
    assert result.desktop_shortcut.stat().st_mode & 0o111
    content = result.desktop_shortcut.read_text(encoding="utf-8")
    assert "Name=Azimut\n" in content
    assert f"Exec={result.stable} %U\n" in content
    assert f"TryExec={result.stable}\n" in content
    assert "Icon=azimut\n" in content
    assert launchers.appimage_setup_needed(result.path, home=home) is False


@POSIX_ONLY
def test_install_appimage_updates_existing_desktop_shortcut_without_duplicate(tmp_path):
    home = tmp_path / "home"
    source = tmp_path / "downloads" / "Azimut-0.8.1-linux-x86_64.AppImage"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"appimage")
    source.chmod(0o755)
    desktop = home / "Desktop"
    existing = _write(
        desktop / "mon-azimut.desktop",
        f"[Desktop Entry]\nType=Application\nName=Azimut\nExec={source} %U\n"
        f"TryExec={source}\nIcon=azimut\n")
    menu = _write(
        home / ".local" / "share" / "applications" / "azimut.desktop",
        f'[Desktop Entry]\nExec=env FOO=1 "{source}" --flag\n')
    older = _write(
        desktop / "ancien-azimut.desktop",
        "[Desktop Entry]\nExec=/opt/old/Azimut-0.7.0-linux-x86_64.AppImage\n")

    result = launchers.install_appimage(source, home=home)

    shortcut = home / "Applications" / launchers.APPIMAGE_ALIAS_NAME
    assert result.moved is True
    assert result.created_shortcut is False
    assert result.desktop_shortcut == existing
    assert sorted(path.name for path in desktop.glob("*.desktop")) == [
        "ancien-azimut.desktop", "mon-azimut.desktop"]
    assert existing.read_text(encoding="utf-8") == (
        "[Desktop Entry]\nType=Application\nName=Azimut\n"
        f"Exec={shortcut} %U\nTryExec={shortcut}\nIcon=azimut\n")
    assert menu.read_text(encoding="utf-8") == (
        f"[Desktop Entry]\nExec=env FOO=1 {shortcut} --flag\n")
    assert older.read_text(encoding="utf-8") == (
        f"[Desktop Entry]\nExec={shortcut}\n")


@POSIX_ONLY
def test_install_appimage_without_existing_shortcut_creates_missing_desktop_folder(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    source = tmp_path / "Azimut-0.8.1-linux-x86_64.AppImage"
    source.write_bytes(b"appimage")
    source.chmod(0o755)

    result = launchers.install_appimage(source, home=home)

    assert result.created_shortcut is True
    assert result.desktop_shortcut == home / "Desktop" / "azimut.desktop"
    assert result.desktop_shortcut.is_file()


@POSIX_ONLY
def test_install_appimage_quotes_spaces_and_percent_in_desktop_entry(tmp_path):
    home = tmp_path / "Mon Home 100% $x"
    home.mkdir()
    source = tmp_path / "Azimut-0.8.1-linux-x86_64.AppImage"
    source.write_bytes(b"appimage")
    source.chmod(0o755)

    result = launchers.install_appimage(source, home=home)

    assert result.stable == home / "Applications" / launchers.APPIMAGE_ALIAS_NAME
    content = result.desktop_shortcut.read_text(encoding="utf-8")
    encoded_exec = str(result.stable).replace("$", r"\$").replace("%", "%%")
    assert f'Exec="{encoded_exec}" %U\n' in content
    # TryExec est un chemin brut : ni %% ni échappement de $.
    assert f"TryExec={result.stable}\n" in content
    assert "TryExec=\"" not in content
    arguments = launchers._desktop_entry_arguments(result.desktop_shortcut)
    assert str(result.stable) in arguments


@POSIX_ONLY
def test_install_appimage_reuses_an_old_azimut_desktop_without_appimage_path(tmp_path):
    home = tmp_path / "home"
    entry = _write(
        home / "Desktop" / "azimut.desktop",
        "[Desktop Entry]\nType=Application\nName=Azimut\n"
        "Exec=Azimut %U\nTryExec=Azimut\nIcon=azimut\n")
    source = tmp_path / "downloads" / "Azimut-0.8.1-linux-x86_64.AppImage"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"appimage")
    source.chmod(0o755)

    result = launchers.install_appimage(source, home=home)

    shortcut = home / "Applications" / launchers.APPIMAGE_ALIAS_NAME
    assert result.created_shortcut is False
    assert result.desktop_shortcut == entry
    assert sorted(path.name for path in (home / "Desktop").glob("*.desktop")) == [
        "azimut.desktop"]
    assert entry.read_text(encoding="utf-8") == (
        "[Desktop Entry]\nType=Application\nName=Azimut\n"
        f"Exec={shortcut} %U\nTryExec={shortcut}\nIcon=azimut\n")


@POSIX_ONLY
def test_install_appimage_marks_the_shortcut_trusted_with_gio(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    source = tmp_path / "Azimut-0.8.1-linux-x86_64.AppImage"
    source.write_bytes(b"appimage")
    source.chmod(0o755)
    calls: list[list[str]] = []

    def fake_run(command, **_kwargs):
        calls.append(list(command))
        return launchers.subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(launchers, "find_system_tool",
                        lambda name, **kwargs: "/usr/bin/gio" if name == "gio" else None)
    monkeypatch.setattr(launchers.subprocess, "run", fake_run)

    result = launchers.install_appimage(source, home=home)

    assert calls == [["/usr/bin/gio", "set", "-t", "string",
                      str(result.desktop_shortcut), "metadata::trusted", "true"]]


@POSIX_ONLY
def test_install_appimage_copies_embedded_icon_for_the_shortcut(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    source = tmp_path / "Azimut-0.8.1-linux-x86_64.AppImage"
    source.write_bytes(b"appimage")
    source.chmod(0o755)
    icon = tmp_path / "azimut.png"
    icon.write_bytes(b"\x89PNG icone")

    result = launchers.install_appimage(source, home=home, icon_source=icon)

    copied = home / "Applications" / ".azimut.png"
    assert copied.read_bytes() == b"\x89PNG icone"
    assert f"Icon={copied}\n" in result.desktop_shortcut.read_text(encoding="utf-8")


@POSIX_ONLY
def test_install_appimage_repairs_a_stale_desktop_shortcut_when_already_in_applications(tmp_path):
    home = tmp_path / "home"
    applications = home / "Applications"
    applications.mkdir(parents=True)
    source = applications / "Azimut-0.8.1-linux-x86_64.AppImage"
    source.write_bytes(b"appimage")
    source.chmod(0o755)
    alias = applications / launchers.APPIMAGE_ALIAS_NAME
    alias.symlink_to(source.name)
    desktop = home / "Desktop"
    old_target = tmp_path / "Azimut-0.7.0-linux-x86_64.AppImage"
    entry = _write(desktop / "azimut.desktop",
                   f"[Desktop Entry]\nExec={old_target}\n")
    assert launchers.appimage_setup_needed(source, home=home) is True

    result = launchers.install_appimage(source, home=home)

    assert result.moved is False
    assert result.stable == alias
    assert result.created_shortcut is False
    assert result.desktop_shortcut == entry
    assert entry.read_text(encoding="utf-8") == (
        f"[Desktop Entry]\nExec={alias}\n")
    assert launchers.appimage_setup_needed(source, home=home) is False


@POSIX_ONLY
def test_install_appimage_repoints_alias_from_an_older_version_in_applications(tmp_path):
    home = tmp_path / "home"
    applications = home / "Applications"
    applications.mkdir(parents=True)
    older = applications / "Azimut-0.7.0-linux-x86_64.AppImage"
    older.write_bytes(b"old")
    older.chmod(0o755)
    alias = applications / launchers.APPIMAGE_ALIAS_NAME
    alias.symlink_to(older.name)
    source = tmp_path / "Azimut-0.8.1-linux-x86_64.AppImage"
    source.write_bytes(b"new")
    source.chmod(0o755)

    result = launchers.install_appimage(source, home=home)

    assert result.moved is True
    assert result.stable == alias
    assert os.readlink(alias) == source.name
    assert alias.resolve() == (applications / source.name).resolve()
    assert older.read_bytes() == b"old"


@POSIX_ONLY
def test_install_appimage_refuses_existing_destination_without_touching_source(tmp_path):
    home = tmp_path / "home"
    source = tmp_path / "downloads" / "Azimut-0.8.1-linux-x86_64.AppImage"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"nouvelle")
    source.chmod(0o755)
    alias = source.parent / launchers.APPIMAGE_ALIAS_NAME
    alias.symlink_to(source.name)
    destination = home / "Applications" / source.name
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"deja la")

    with pytest.raises(launchers.AppImageSetupError) as error:
        launchers.install_appimage(source, home=home)

    assert error.value.code == "destination_exists"
    assert source.read_bytes() == b"nouvelle"
    assert alias.is_symlink() and alias.resolve() == source.resolve()
    assert destination.read_bytes() == b"deja la"
    assert not (home / "Desktop").exists()


@POSIX_ONLY
def test_install_appimage_accepts_a_fixed_name_as_the_real_file(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    source = tmp_path / launchers.APPIMAGE_ALIAS_NAME
    source.write_bytes(b"appimage")
    source.chmod(0o755)

    result = launchers.install_appimage(source, home=home)

    assert result.moved is True
    assert result.path == home / "Applications" / launchers.APPIMAGE_ALIAS_NAME
    assert result.stable == result.path
    assert not result.path.is_symlink()
    assert result.desktop_shortcut.is_file()


@POSIX_ONLY
def test_install_appimage_falls_back_to_copy_across_filesystems(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    source = tmp_path / "Azimut-0.8.1-linux-x86_64.AppImage"
    source.write_bytes(b"appimage")
    source.chmod(0o751)

    def no_cross_device_link(_source, _destination):
        raise OSError(errno.EXDEV, "cross-device")

    monkeypatch.setattr(launchers.os, "link", no_cross_device_link)
    result = launchers.install_appimage(source, home=home)

    assert result.moved is True
    assert result.path.read_bytes() == b"appimage"
    assert result.path.stat().st_mode & 0o777 == 0o751
    assert not source.exists()
    assert not list(result.path.parent.glob(".*.part"))


@POSIX_ONLY
def test_install_appimage_updates_the_current_process_appimage_variable(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    source = tmp_path / "Azimut-0.8.1-linux-x86_64.AppImage"
    source.write_bytes(b"appimage")
    source.chmod(0o755)
    mount = tmp_path / "mount"
    mount.mkdir()
    executable = mount / "Azimut"
    executable.write_bytes(b"")
    monkeypatch.setenv("APPIMAGE", str(source))
    monkeypatch.setenv("APPDIR", str(mount))
    monkeypatch.setattr(launchers.sys, "executable", str(executable))

    result = launchers.install_appimage(source, home=home)

    assert result.moved is True
    assert os.environ["APPIMAGE"] == str(result.stable)
    assert launchers.current_appimage_file() == result.path.resolve()
    from azimut.core.updates import InstallKind, detect_install_target
    target = detect_install_target(system="linux", executable=executable, env=os.environ)
    assert target.kind is InstallKind.APPIMAGE
    assert target.install_path == result.path.resolve()
