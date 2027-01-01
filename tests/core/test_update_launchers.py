"""Tests : lien fixe de l'AppImage et redirection des raccourcis ``.desktop``."""
from __future__ import annotations

import errno
import os
import struct
import zlib
from pathlib import Path

import pytest

from azimut.core.updates import launchers

POSIX_ONLY = pytest.mark.skipif(os.name != "posix", reason="Liens symboliques POSIX")


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def _png(size: int, color: bytes = b"\x10\x20\x30\xff") -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))

    raw = b"".join(b"\x00" + color * size for _ in range(size))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw))
            + chunk(b"IEND", b""))


def _hicolor_tree(root: Path, sizes: tuple[int, ...] = (16, 48, 256),
                  svg: bool = True) -> Path:
    hicolor = root / "hicolor"
    for size in sizes:
        path = hicolor / f"{size}x{size}" / "apps" / "azimut.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(_png(size))
    if svg:
        path = hicolor / "scalable" / "apps" / "azimut.svg"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('<svg xmlns="http://www.w3.org/2000/svg"/>', encoding="utf-8")
    return hicolor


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


@POSIX_ONLY
def test_appimage_icon_source_falls_back_when_hicolor_is_invalid(tmp_path, monkeypatch):
    mount = tmp_path / "mount"
    empty_hicolor = mount / "usr" / "share" / "icons" / "hicolor"
    empty_hicolor.mkdir(parents=True)
    legacy = mount / "azimut.png"
    legacy.write_bytes(_png(256))
    monkeypatch.setenv("APPDIR", str(mount))

    assert launchers.appimage_icon_source() == legacy

    bad = empty_hicolor / "48x48" / "apps" / "azimut.png"
    bad.parent.mkdir(parents=True)
    bad.write_bytes(_png(32))
    assert launchers.appimage_icon_source() == legacy

    bad.write_bytes(_png(48))
    assert launchers.appimage_icon_source() == empty_hicolor


@POSIX_ONLY
def test_install_appimage_uses_root_icon_when_hicolor_is_invalid(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    source = tmp_path / "Downloads" / "Azimut-0.9.0-linux-x86_64.AppImage"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"appimage")
    source.chmod(0o755)
    mount = tmp_path / "mount"
    empty_hicolor = mount / "usr" / "share" / "icons" / "hicolor"
    empty_hicolor.mkdir(parents=True)
    root_icon = mount / "azimut.png"
    root_icon.write_bytes(_png(256))

    result = launchers.install_appimage(source, home=home, icon_source=root_icon)

    assert (result.path.parent / launchers.MANAGED_ICON_NAME).read_bytes() == _png(256)
    content = result.desktop_shortcut.read_text(encoding="utf-8")
    assert f"Icon={result.path.parent / launchers.MANAGED_ICON_NAME}\n" in content
    theme = home / ".local" / "share" / "icons" / "hicolor"
    assert not (theme / "48x48" / "apps" / "azimut.png").exists()


@POSIX_ONLY
def test_install_appimage_installs_hicolor_theme_and_application_entry(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    source = tmp_path / "Downloads" / "Azimut-0.9.0-linux-x86_64.AppImage"
    source.parent.mkdir()
    source.write_bytes(b"appimage")
    source.chmod(0o755)
    hicolor = _hicolor_tree(tmp_path / "mount")

    result = launchers.install_appimage(source, home=home, icon_source=hicolor)

    theme = home / ".local" / "share" / "icons" / "hicolor"
    for size in (16, 48, 256):
        copied = theme / f"{size}x{size}" / "apps" / "azimut.png"
        assert copied.read_bytes() == _png(size)
    assert (theme / "scalable" / "apps" / "azimut.svg").is_file()
    content = result.desktop_shortcut.read_text(encoding="utf-8")
    assert "Icon=azimut\n" in content
    entry = home / ".local" / "share" / "applications" / "azimut.desktop"
    entry_text = entry.read_text(encoding="utf-8")
    assert f"Exec={result.stable} %U\n" in entry_text
    assert "TryExec=" in entry_text and "Icon=azimut\n" in entry_text
    assert "StartupWMClass=Azimut\n" in entry_text
    assert launchers.MANAGED_DESKTOP_MARKER in entry_text
    assert not (result.path.parent / launchers.MANAGED_ICON_NAME).exists()
    assert launchers.managed_application_entries(result.path, home=home) == [entry]
    assert set(launchers.managed_theme_icons(home=home)) == {
        theme / f"{size}x{size}" / "apps" / "azimut.png" for size in (16, 48, 256)
    } | {theme / "scalable" / "apps" / "azimut.svg"}


@POSIX_ONLY
def test_install_appimage_icon_theme_refuses_wrong_size_and_symlinks(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    source = tmp_path / "Downloads" / "Azimut-0.9.0-linux-x86_64.AppImage"
    source.parent.mkdir()
    source.write_bytes(b"appimage")
    source.chmod(0o755)
    hicolor = _hicolor_tree(tmp_path / "mount", sizes=(48,), svg=False)
    wrong = hicolor / "22x22" / "apps" / "azimut.png"
    wrong.parent.mkdir(parents=True)
    wrong.write_bytes(_png(32))
    outside = tmp_path / "outside.png"
    outside.write_bytes(_png(256))
    linked = hicolor / "256x256" / "apps" / "azimut.png"
    linked.parent.mkdir(parents=True)
    linked.symlink_to(outside)
    source64 = hicolor / "64x64" / "apps" / "azimut.png"
    source64.parent.mkdir(parents=True)
    source64.write_bytes(_png(64))
    victim = tmp_path / "victim.png"
    victim.write_bytes(b"a conserver")
    destination = home / ".local" / "share" / "icons" / "hicolor" / "64x64" / "apps"
    destination.mkdir(parents=True)
    (destination / "azimut.png").symlink_to(victim)

    result = launchers.install_appimage(source, home=home, icon_source=hicolor)

    theme = home / ".local" / "share" / "icons" / "hicolor"
    assert (theme / "48x48" / "apps" / "azimut.png").read_bytes() == _png(48)
    assert not (theme / "22x22" / "apps" / "azimut.png").exists()
    assert not (theme / "256x256" / "apps" / "azimut.png").exists()
    assert (theme / "64x64" / "apps" / "azimut.png").is_symlink()
    assert victim.read_bytes() == b"a conserver"
    assert "Icon=azimut\n" in result.desktop_shortcut.read_text(encoding="utf-8")


@POSIX_ONLY
def test_install_appimage_icon_theme_without_48_copies_nothing(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    source = tmp_path / "Downloads" / "Azimut-0.9.0-linux-x86_64.AppImage"
    source.parent.mkdir()
    source.write_bytes(b"appimage")
    source.chmod(0o755)
    hicolor = _hicolor_tree(tmp_path / "mount", sizes=(64, 256), svg=True)
    bad = hicolor / "48x48" / "apps" / "azimut.png"
    bad.parent.mkdir(parents=True)
    bad.write_bytes(_png(32))

    result = launchers.install_appimage(source, home=home, icon_source=hicolor)

    theme = home / ".local" / "share" / "icons" / "hicolor"
    assert not (theme / "48x48" / "apps" / "azimut.png").exists()
    assert not (theme / "64x64" / "apps" / "azimut.png").exists()
    assert not (theme / "256x256" / "apps" / "azimut.png").exists()
    assert not (theme / "scalable" / "apps" / "azimut.svg").exists()
    assert result.desktop_shortcut.is_file()


@POSIX_ONLY
def test_ensure_appimage_launcher_installs_theme_and_migrates_shortcut_icon(tmp_path, monkeypatch):
    mount = tmp_path / "mount"
    _hicolor_tree(mount / "usr" / "share" / "icons")
    source = mount / "Azimut-0.9.0-linux-x86_64.AppImage"
    source.write_bytes(b"appimage")
    source.chmod(0o755)
    legacy_icon = tmp_path / "old" / ".azimut.png"
    legacy_icon.parent.mkdir(parents=True)
    legacy_icon.write_bytes(_png(256))
    entry = _write(
        Path.home() / "Desktop" / "azimut.desktop",
        "[Desktop Entry]\nType=Application\nName=Azimut\n"
        f"Exec={source} %U\nTryExec={source}\nIcon={legacy_icon}\n"
        "StartupWMClass=azimut\n"
        f"{launchers.MANAGED_DESKTOP_MARKER}\n")
    unmanaged = _write(
        Path.home() / "Desktop" / "mon-azimut.desktop",
        "[Desktop Entry]\nType=Application\nName=Azimut\n"
        f"Exec={source} %U\nIcon={legacy_icon}\n"
        "StartupWMClass=azimut\n")
    monkeypatch.setenv("APPIMAGE", str(source))
    monkeypatch.setenv("APPDIR", str(mount))
    monkeypatch.setenv("XDG_DATA_DIRS", str(tmp_path / "system-share"))
    monkeypatch.setattr(launchers.sys, "executable", str(source))

    stable = launchers.ensure_appimage_launcher()

    assert stable == mount / launchers.APPIMAGE_ALIAS_NAME
    text = entry.read_text(encoding="utf-8")
    assert "Icon=azimut\n" in text and str(legacy_icon) not in text
    assert "StartupWMClass=Azimut\n" in text and "StartupWMClass=azimut\n" not in text
    assert f"Exec={source} %U\n" in text
    # Un raccourci non géré garde sa classe de fenêtre : seule son icône est migrée.
    unmanaged_text = unmanaged.read_text(encoding="utf-8")
    assert "Icon=azimut\n" in unmanaged_text and str(legacy_icon) not in unmanaged_text
    assert "StartupWMClass=azimut\n" in unmanaged_text
    theme = launchers.user_icon_theme_dir()
    assert (theme / "48x48" / "apps" / "azimut.png").read_bytes() == _png(48)
    application_entry = launchers.user_applications_dir() / launchers.DESKTOP_ENTRY_NAME
    application_text = application_entry.read_text(encoding="utf-8")
    assert "Icon=azimut\n" in application_text
    assert f"Exec={stable} %U\n" in application_text
    assert "StartupWMClass=Azimut\n" in application_text
    assert launchers.MANAGED_DESKTOP_MARKER in application_text


@POSIX_ONLY
def test_ensure_appimage_launcher_integrates_a_read_only_appimage_folder(tmp_path, monkeypatch):
    mount = tmp_path / "mount"
    _hicolor_tree(mount / "usr" / "share" / "icons")
    source = mount / "Azimut-0.9.0-linux-x86_64.AppImage"
    source.write_bytes(b"appimage")
    source.chmod(0o755)
    monkeypatch.setenv("APPIMAGE", str(source))
    monkeypatch.setenv("APPDIR", str(mount))
    monkeypatch.setattr(launchers.sys, "executable", str(source))
    original_access = launchers.os.access

    def fake_access(path, mode):
        try:
            target = Path(path).resolve()
        except OSError:
            return original_access(path, mode)
        if target == mount.resolve() and mode & os.W_OK:
            return False
        return original_access(path, mode)

    monkeypatch.setattr(launchers.os, "access", fake_access)

    assert launchers.ensure_appimage_launcher() == source
    assert (launchers.user_icon_theme_dir() / "48x48" / "apps" / "azimut.png").is_file()
    entry = launchers.user_applications_dir() / launchers.DESKTOP_ENTRY_NAME
    assert entry.is_file()
    assert "Icon=azimut\n" in entry.read_text(encoding="utf-8")


@POSIX_ONLY
def test_ensure_application_entry_updates_managed_entry_and_refuses_foreign_files(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    stable = tmp_path / "Applications" / "Azimut.AppImage"
    stable.parent.mkdir()
    stable.write_bytes(b"appimage")
    stable.chmod(0o755)

    entry = launchers.ensure_application_entry(stable, home=home)
    assert entry == home / ".local" / "share" / "applications" / "azimut.desktop"
    old_stable = tmp_path / "old" / "Azimut.AppImage"
    entry.write_text(
        "[Desktop Entry]\nType=Application\n"
        f"Exec={old_stable} %U\nIcon=/vieux/.azimut.png\n"
        "StartupWMClass=azimut\n"
        f"{launchers.MANAGED_DESKTOP_MARKER}\n", encoding="utf-8")

    assert launchers.ensure_application_entry(stable, home=home) == entry
    updated = entry.read_text(encoding="utf-8")
    assert f"Exec={stable} %U\n" in updated and "Icon=azimut\n" in updated
    assert "StartupWMClass=Azimut\n" in updated and "StartupWMClass=azimut\n" not in updated

    entry.write_text("fichier personnel\n", encoding="utf-8")
    assert launchers.ensure_application_entry(stable, home=home) is None
    assert entry.read_text(encoding="utf-8") == "fichier personnel\n"

    entry.unlink()
    victim = tmp_path / "victime.desktop"
    victim.write_text("victime\n", encoding="utf-8")
    entry.symlink_to(victim)
    assert launchers.ensure_application_entry(stable, home=home) is None
    assert victim.read_text(encoding="utf-8") == "victime\n"
    assert entry.is_symlink()


@POSIX_ONLY
def test_ensure_appimage_launcher_adds_missing_startup_wm_class_to_managed_shortcut(
        tmp_path, monkeypatch):
    mount = tmp_path / "mount"
    _hicolor_tree(mount / "usr" / "share" / "icons")
    source = mount / "Azimut-0.9.0-linux-x86_64.AppImage"
    source.write_bytes(b"appimage")
    source.chmod(0o755)
    entry = _write(
        Path.home() / "Desktop" / "azimut.desktop",
        "[Desktop Entry]\nType=Application\nName=Azimut\n"
        f"Exec={source} %U\nIcon=azimut\n"
        f"{launchers.MANAGED_DESKTOP_MARKER}\n")
    monkeypatch.setenv("APPIMAGE", str(source))
    monkeypatch.setenv("APPDIR", str(mount))
    monkeypatch.setattr(launchers.sys, "executable", str(source))

    launchers.ensure_appimage_launcher()

    text = entry.read_text(encoding="utf-8")
    assert text.count("StartupWMClass=Azimut\n") == 1
    assert text.index("StartupWMClass=Azimut\n") < text.index(launchers.MANAGED_DESKTOP_MARKER)
    assert f"Exec={source} %U\n" in text


@POSIX_ONLY
def test_ensure_appimage_launcher_repairs_a_085_install_in_one_pass(tmp_path, monkeypatch):
    mount = tmp_path / "mount"
    _hicolor_tree(mount / "usr" / "share" / "icons")
    source = mount / "Azimut-0.8.5-linux-x86_64.AppImage"
    source.write_bytes(b"appimage")
    source.chmod(0o755)
    stable = mount / launchers.APPIMAGE_ALIAS_NAME
    marker = launchers.MANAGED_DESKTOP_MARKER
    old_content = (
        "[Desktop Entry]\nType=Application\nVersion=1.0\nName=Azimut\n"
        "GenericName=Utilitaires pour fichiers\n"
        "Comment=Suite d'utilitaires pour fichiers photo, vidéo, audio et JSON\n"
        f"Exec={stable} %U\nTryExec={stable}\nIcon=azimut\n"
        "Terminal=false\nCategories=Utility;Graphics;AudioVideo;\n"
        "Keywords=photo;video;audio;convert;dedup;rename;tags;\n"
        "StartupNotify=true\nStartupWMClass=azimut\n"
        f"{marker}\n")
    shortcut = _write(Path.home() / "Desktop" / "azimut.desktop", old_content)
    entry = _write(
        launchers.user_applications_dir() / launchers.DESKTOP_ENTRY_NAME, old_content)
    monkeypatch.setenv("APPIMAGE", str(source))
    monkeypatch.setenv("APPDIR", str(mount))
    monkeypatch.setattr(launchers.sys, "executable", str(source))

    assert launchers.ensure_appimage_launcher() == stable

    preserved = (
        "GenericName=Utilitaires pour fichiers\n",
        "Comment=Suite d'utilitaires pour fichiers photo, vidéo, audio et JSON\n",
        f"TryExec={stable}\n",
        "Icon=azimut\n",
        "Terminal=false\n",
        "Categories=Utility;Graphics;AudioVideo;\n",
        "Keywords=photo;video;audio;convert;dedup;rename;tags;\n",
        "StartupNotify=true\n",
    )
    for path in (shortcut, entry):
        text = path.read_text(encoding="utf-8")
        assert "StartupWMClass=Azimut\n" in text
        assert "StartupWMClass=azimut\n" not in text
        assert f"Exec={stable} %U\n" in text
        for line in preserved:
            assert line in text
    assert (launchers.user_icon_theme_dir() / "48x48" / "apps" / "azimut.png").read_bytes() == _png(48)
    first_shortcut = shortcut.read_bytes()
    first_entry = entry.read_bytes()

    assert launchers.ensure_appimage_launcher() == stable
    assert shortcut.read_bytes() == first_shortcut
    assert entry.read_bytes() == first_entry


@POSIX_ONLY
def test_ensure_appimage_launcher_repairs_wm_class_without_hicolor_theme(tmp_path, monkeypatch):
    mount = tmp_path / "mount"
    mount.mkdir()
    source = mount / "Azimut-0.9.0-linux-x86_64.AppImage"
    source.write_bytes(b"appimage")
    source.chmod(0o755)
    legacy_icon = tmp_path / "old" / ".azimut.png"
    legacy_icon.parent.mkdir(parents=True)
    legacy_icon.write_bytes(_png(256))
    entry = _write(
        Path.home() / "Desktop" / "azimut.desktop",
        "[Desktop Entry]\nType=Application\nName=Azimut\n"
        f"Exec={source} %U\nIcon={legacy_icon}\n"
        "StartupWMClass=azimut\n"
        f"{launchers.MANAGED_DESKTOP_MARKER}\n")
    monkeypatch.setenv("APPIMAGE", str(source))
    monkeypatch.setenv("APPDIR", str(mount))
    monkeypatch.setenv("XDG_DATA_DIRS", str(tmp_path / "system-share"))
    monkeypatch.setattr(launchers.sys, "executable", str(source))

    assert launchers.ensure_appimage_launcher() == mount / launchers.APPIMAGE_ALIAS_NAME

    text = entry.read_text(encoding="utf-8")
    assert "StartupWMClass=Azimut\n" in text and "StartupWMClass=azimut\n" not in text
    # Sans thème hicolor installé, l'icône du raccourci reste celle d'avant.
    assert f"Icon={legacy_icon}\n" in text
    assert not (launchers.user_icon_theme_dir() / "48x48" / "apps" / "azimut.png").exists()
    assert not (launchers.user_applications_dir() / launchers.DESKTOP_ENTRY_NAME).exists()


def test_startup_wm_class_follows_application_name_and_linux_packaging():
    import azimut

    assert launchers.STARTUP_WM_CLASS == azimut.APP_NAME == "Azimut"
    root = Path(__file__).resolve().parents[2] / "packaging"
    for name in ("make_appimage.sh", "linux_common.sh"):
        text = (root / name).read_text(encoding="utf-8")
        assert f"\nStartupWMClass={launchers.STARTUP_WM_CLASS}\n" in text, name
