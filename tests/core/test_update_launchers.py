"""Tests : lien fixe de l'AppImage et redirection des raccourcis ``.desktop``."""
from __future__ import annotations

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
