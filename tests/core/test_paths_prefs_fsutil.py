"""Tests : paths, prefs, logs, fsutil, module_spec."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import collections
import dataclasses
import errno
import json
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
from types import SimpleNamespace

import pytest

from PySide6.QtCore import QLocale

from azimut.core import fsutil, i18n, paths
from azimut.core.i18n import AUTO
from azimut.core.fsutil import (atomic_write_text, format_duration, format_size, folder_lock,
                                iter_files, safe_relative, unique_path)
from azimut.core.logs import get_logger, setup_logging
from azimut.core.module_spec import MODULE_IDS, ModuleSpec, load_window_class
from azimut.core.prefs import Preferences


# ── verrou de dossier ──────────────────────────────────────────────────
def test_folder_lock_uses_a_private_cache_dir(monkeypatch, tmp_path):
    """Le verrou vit dans le cache de l'utilisateur, pas dans le dossier temporaire partagé."""
    cache = tmp_path / "cache"
    monkeypatch.setattr(fsutil, "user_cache_dir", lambda: cache)
    folder = tmp_path / "export"
    folder.mkdir()
    with folder_lock(folder):
        locks = cache / "locks"
        assert locks.is_dir()
        assert list(locks.glob("*.lock"))
        if os.name == "posix":
            assert (locks.stat().st_mode & 0o777) == 0o700
    if os.name == "posix":
        assert all((p.stat().st_mode & 0o777) == 0o600 for p in locks.glob("*.lock"))


@pytest.mark.skipif(os.name == "nt", reason="liens symboliques non privilégiés sous Windows")
def test_folder_lock_does_not_follow_a_planted_symlink(monkeypatch, tmp_path):
    """Un lien au nom du verrou ne doit jamais faire écrire dans un autre fichier (CWE-59)."""
    cache = tmp_path / "cache"
    monkeypatch.setattr(fsutil, "user_cache_dir", lambda: cache)
    folder = tmp_path / "export"
    folder.mkdir()
    victim = tmp_path / "victim.bin"
    victim.write_bytes(b"")
    lock = fsutil._lock_path(folder)
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.symlink_to(victim)
    with folder_lock(folder):
        pass
    assert victim.read_bytes() == b""


# ── paths ────────────────────────────────────────────────────────────────
def test_user_dirs_created_and_nested():
    data = paths.user_data_dir()
    assert data.is_dir() and paths.user_config_dir().is_dir()
    assert paths.user_log_dir() == data / "logs" and paths.user_log_dir().is_dir()
    assert paths.user_cache_dir() == data / "cache" and paths.user_cache_dir().is_dir()
    if os.name == "posix":
        assert (paths.user_cache_dir().stat().st_mode & 0o777) == 0o700


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Spécifique à Linux (XDG)")
def test_linux_xdg(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "d"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "c"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "k"))
    assert paths.user_data_dir() == tmp_path / "d" / "azimut"
    assert paths.user_config_dir() == tmp_path / "c" / "azimut"
    assert paths.update_cache_dir() == tmp_path / "k" / "azimut" / "updates"
    assert paths.update_cache_dir().is_dir()
    monkeypatch.delenv("XDG_DATA_HOME")
    assert paths.user_data_dir() == Path.home() / ".local" / "share" / "azimut"


def test_app_root_dev_and_resources():
    assert not paths.is_frozen()
    assert (paths.app_root() / "azimut" / "core" / "paths.py").is_file()
    assert paths.resource_path("x.png") == paths.app_root() / "azimut" / "resources" / "x.png"


def test_frozen_mode(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    assert paths.is_frozen()
    assert paths.app_root() == tmp_path
    assert paths.resource_path("a") == tmp_path / "azimut" / "resources" / "a"
    monkeypatch.delattr(sys, "_MEIPASS")
    assert paths.app_root() == Path(sys.executable).resolve().parent


# ── prefs ────────────────────────────────────────────────────────────────
def test_prefs_defaults(tmp_prefs):
    assert tmp_prefs.get("language") == AUTO
    assert not tmp_prefs.contains("language")
    tmp_prefs.set("language", "fr")
    assert tmp_prefs.contains("language")
    assert tmp_prefs.get("zoom") == 1.0
    assert tmp_prefs.get("theme") == "system"          # l'apparence suit le bureau par défaut
    assert not tmp_prefs.contains("theme")
    assert tmp_prefs.get("icon_theme") == "papicons"
    assert not tmp_prefs.contains("icon_theme")       # rien n'est écrit avant le choix
    assert tmp_prefs.get("binaries.ffmpeg") == ""
    assert tmp_prefs.get("inconnue") is None
    assert tmp_prefs.get("inconnue", 42) == 42


def test_prefs_set_get_and_signal(tmp_prefs):
    got: list = []
    tmp_prefs.changed.connect(lambda k, v: got.append((k, v)))
    tmp_prefs.set("language", "fr")
    tmp_prefs.set("last_dir", "/tmp/x")
    assert tmp_prefs.get("language") == "fr"
    assert got == [("language", "fr"), ("last_dir", "/tmp/x")]
    assert Preferences(tmp_prefs.path).get("language") == "fr"      # relecture depuis le disque


def test_prefs_validation(tmp_prefs):
    tmp_prefs.set("language", "zz")
    assert tmp_prefs.get("language") == AUTO
    tmp_prefs.set("zoom", 5)
    assert tmp_prefs.get("zoom") == 1.6
    tmp_prefs.set("zoom", 0.1)
    assert tmp_prefs.get("zoom") == 0.8
    tmp_prefs.set("zoom", "abc")
    assert tmp_prefs.get("zoom") == 1.0
    tmp_prefs.set("binaries.ffmpeg", 12)
    assert tmp_prefs.get("binaries.ffmpeg") == ""
    tmp_prefs.set("theme", "sepia")
    assert tmp_prefs.get("theme") == "system"
    tmp_prefs.set("theme", "Light")
    assert tmp_prefs.get("theme") == "light"


def test_prefs_corrupt_file_tolerated(qapp, tmp_path):
    f = tmp_path / "p.json"
    f.write_text("{pas du json", encoding="utf-8")
    p = Preferences(f)
    assert p.get("language") == AUTO and p.get("zoom") == 1.0
    p.set("language", "fr")                                          # réécrit un fichier valide
    assert json.loads(f.read_text(encoding="utf-8"))["language"] == "fr"
    f.write_text("[1, 2]", encoding="utf-8")                         # JSON valide mais pas un objet
    assert Preferences(f).get("language") == AUTO


def test_module_prefs_prefix(tmp_prefs):
    mp = tmp_prefs.module("convert")
    assert mp.get("quality", 7) == 7
    mp.set("quality", 5)
    assert mp.get("quality") == 5
    assert tmp_prefs.get("modules.convert.quality") == 5
    assert "modules.convert.quality" in json.loads(tmp_prefs.path.read_text(encoding="utf-8"))
    assert tmp_prefs.module("tags").get("quality") is None


def test_prefs_singleton(qapp):
    assert Preferences.instance() is Preferences.instance()


# ── logs ─────────────────────────────────────────────────────────────────
def test_get_logger_names():
    assert get_logger("binaries").name == "azimut.binaries"
    assert get_logger("azimut.core.x").name == "azimut.core.x"


def test_setup_logging_idempotent():
    logger = logging.getLogger("azimut")
    try:
        p1, p2 = setup_logging(), setup_logging()
        assert p1 == p2 == paths.user_log_dir() / "azimut.log"
        handlers = [h for h in logger.handlers if isinstance(h, RotatingFileHandler)]
        assert len(handlers) == 1
        get_logger("test").info("bonjour le journal")
        for h in handlers:
            h.flush()
        assert "bonjour le journal" in p1.read_text(encoding="utf-8")
    finally:
        for h in list(logger.handlers):
            logger.removeHandler(h)
            h.close()


# ── fsutil ───────────────────────────────────────────────────────────────
def test_format_size(qapp):
    """Unités traduites et séparateur décimal de la langue active."""
    i18n.install(qapp, "fr")
    try:
        QLocale.setDefault(QLocale("fr_FR"))               # « fr » est la langue source, sans catalogue
        assert format_size(0) == "0 o"
        assert format_size(512) == "512 o"
        assert format_size(1536) == "1,5 Ko"
        assert format_size(1024 * 1024) == "1,0 Mo"
        assert format_size(1024 ** 3 * 2.5) == "2,5 Go"
        assert format_size(1024 ** 2 - 1) == "1,0 Mo"      # pas de « 1024,0 Ko »
    finally:
        i18n.uninstall(qapp)

    i18n.install(qapp, "en")                               # catalogue : unités et point décimal
    try:
        assert format_size(512) == "512 B"
        assert format_size(1536) == "1.5 KB"
        assert format_size(1024 * 1024) == "1.0 MB"
    finally:
        i18n.uninstall(qapp)


def test_format_duration():
    assert format_duration(12) == "12 s"
    assert format_duration(60) == "1 min 00 s"
    assert format_duration(185) == "3 min 05 s"
    assert format_duration(3723) == "1 h 02 min 03 s"
    assert format_duration(-5) == "0 s"


def test_atomic_write_text(tmp_path):
    f = tmp_path / "sous" / "a.txt"
    atomic_write_text(f, "é\nligne")
    assert f.read_text(encoding="utf-8") == "é\nligne"
    atomic_write_text(f, "nouveau")
    assert f.read_text(encoding="utf-8") == "nouveau"
    assert [p.name for p in f.parent.iterdir()] == ["a.txt"]         # aucun temporaire résiduel


def test_unique_path(tmp_path):
    dest = tmp_path / "nom.ext"
    assert unique_path(dest) == dest
    dest.write_text("x")
    assert unique_path(dest) == tmp_path / "nom__1.ext"
    (tmp_path / "nom__1.ext").write_text("x")
    assert unique_path(dest) == tmp_path / "nom__2.ext"


def test_safe_relative(tmp_path):
    assert safe_relative(tmp_path / "a" / "b.txt", tmp_path) == Path("a") / "b.txt"
    with pytest.raises(ValueError):
        safe_relative(tmp_path.parent / "ailleurs.txt", tmp_path)
    with pytest.raises(ValueError):
        safe_relative(tmp_path / ".." / "x", tmp_path)


def _tree(root: Path) -> None:
    for rel in ("a.jpg", "B.PNG", ".hidden.jpg", "sub/c.jpg", "sub/e.txt", "sub/.dot/d.jpg"):
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")


def test_iter_files_options(tmp_path):
    _tree(tmp_path)
    names = lambda it: sorted(p.name for p in it)
    assert names(iter_files(tmp_path)) == ["B.PNG", "a.jpg", "c.jpg", "e.txt"]
    assert names(iter_files(tmp_path, extensions=[".jpg"])) == ["a.jpg", "c.jpg"]
    assert names(iter_files(tmp_path, extensions={".png", ".txt"})) == ["B.PNG", "e.txt"]
    assert names(iter_files(tmp_path, extensions=[".jpg"], skip_hidden=False)) == [
        ".hidden.jpg", "a.jpg", "c.jpg", "d.jpg"]
    assert names(iter_files(tmp_path, recursive=False, extensions=[".jpg"])) == ["a.jpg"]


def test_iter_files_cancel(tmp_path):
    _tree(tmp_path)
    flag = {"stop": False}
    out = []
    for p in iter_files(tmp_path, cancel=lambda: flag["stop"]):
        out.append(p)
        flag["stop"] = True
    assert len(out) == 1
    assert list(iter_files(tmp_path, cancel=lambda: True)) == []


def test_iter_files_missing_root(tmp_path):
    assert list(iter_files(tmp_path / "absent")) == []


def test_blake2b_and_open_regular_helpers(tmp_path):
    path = tmp_path / "data.bin"
    path.write_bytes(b"abc" * 1000)
    assert fsutil.blake2b_file(path) == fsutil.hashlib.blake2b(b"abc" * 1000, digest_size=32).hexdigest()
    assert fsutil.blake2b_file(path, lambda: True) is None
    with pytest.raises(OSError):
        fsutil.open_regular_fd(path, max_bytes=10)
    with fsutil.open_regular(path) as handle:
        assert handle.read() == b"abc" * 1000
    if os.name != "nt":
        link = tmp_path / "link.bin"
        link.symlink_to(path)
        with pytest.raises(fsutil.NonRegularFileError, match="lien symbolique"):
            fsutil.open_regular_fd(link)
        with pytest.raises(fsutil.NonRegularFileError):
            fsutil.open_regular_fd(link)
        fifo = tmp_path / "fifo"
        os.mkfifo(fifo)
        with pytest.raises(fsutil.NonRegularFileError, match="pas un fichier régulier"):
            fsutil.open_regular_fd(fifo)


def test_path_matches_stat_fallback_without_inode(tmp_path):
    path = tmp_path / "token.bin"
    path.write_bytes(b"0123456789abcdef")
    st = path.stat()
    same = SimpleNamespace(st_ino=0, st_dev=0, st_size=st.st_size,
                           st_mtime_ns=st.st_mtime_ns, st_ctime_ns=st.st_ctime_ns)
    assert fsutil._path_matches_stat(path, same)
    wrong_size = SimpleNamespace(**{**same.__dict__, "st_size": 0})
    assert not fsutil._path_matches_stat(path, wrong_size)
    wrong_time = SimpleNamespace(**{**same.__dict__, "st_mtime_ns": st.st_mtime_ns + 1})
    assert not fsutil._path_matches_stat(path, wrong_time)


def test_move_no_replace_same_and_existing(tmp_path):
    src = tmp_path / "a.bin"
    src.write_bytes(b"payload")
    st = src.stat()
    dst = tmp_path / "b.bin"
    fsutil.move_no_replace(src, dst)
    assert not src.exists() and dst.read_bytes() == b"payload"
    assert dst.stat().st_mtime_ns == st.st_mtime_ns
    other = tmp_path / "c.bin"
    other.write_bytes(b"other")
    with pytest.raises(FileExistsError):
        fsutil.move_no_replace(other, dst)
    assert other.read_bytes() == b"other" and dst.read_bytes() == b"payload"


def test_move_no_replace_fallback_without_links(tmp_path, monkeypatch):
    src = tmp_path / "a.bin"
    src.write_bytes(b"payload")
    dst = tmp_path / "sub" / "b.bin"
    dst.parent.mkdir()
    real_link = os.link

    def no_link(a, b, *args, **kwargs):
        raise OSError(errno.EPERM, "liens indisponibles")

    monkeypatch.setattr(fsutil.os, "link", no_link)
    try:
        fsutil.move_no_replace(src, dst)
    finally:
        monkeypatch.setattr(fsutil.os, "link", real_link)
    assert not src.exists() and dst.read_bytes() == b"payload"
    assert not [p for p in dst.parent.iterdir() if p.name != "b.bin"]


def test_move_no_replace_cross_volume_copies_and_cleans_up(tmp_path, monkeypatch):
    src = tmp_path / "a.bin"
    src.write_bytes(b"payload")
    st = src.stat()
    dst = tmp_path / "b.bin"
    real_link, real_replace = os.link, os.replace

    def no_link(a, b, *args, **kwargs):
        raise OSError(errno.EXDEV, "volumes différents")

    def exdev_src(a, b, *args, **kwargs):
        if Path(a) == src:
            raise OSError(errno.EXDEV, "volumes différents")
        return real_replace(a, b, *args, **kwargs)

    monkeypatch.setattr(fsutil.os, "link", no_link)
    monkeypatch.setattr(fsutil.os, "replace", exdev_src)
    fsutil.move_no_replace(src, dst)
    monkeypatch.setattr(fsutil.os, "link", real_link)
    monkeypatch.setattr(fsutil.os, "replace", real_replace)
    assert not src.exists() and dst.read_bytes() == b"payload"
    assert dst.stat().st_mtime_ns == st.st_mtime_ns
    assert not [p for p in tmp_path.iterdir() if p.name != "b.bin"]


def test_move_no_replace_cross_volume_failure_leaves_source_intact(tmp_path, monkeypatch):
    src = tmp_path / "a.bin"
    src.write_bytes(b"payload")
    dst = tmp_path / "b.bin"
    real_link, real_replace = os.link, os.replace

    def no_link(a, b, *args, **kwargs):
        raise OSError(errno.EXDEV, "volumes différents")

    def exdev_src(a, b, *args, **kwargs):
        if Path(a) == src:
            raise OSError(errno.EXDEV, "volumes différents")
        return real_replace(a, b, *args, **kwargs)

    def fail_copy(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "disque plein")

    monkeypatch.setattr(fsutil.os, "link", no_link)
    monkeypatch.setattr(fsutil.os, "replace", exdev_src)
    monkeypatch.setattr(fsutil.shutil, "copyfileobj", fail_copy)
    with pytest.raises(OSError):
        fsutil.move_no_replace(src, dst)
    monkeypatch.setattr(fsutil.os, "link", real_link)
    monkeypatch.setattr(fsutil.os, "replace", real_replace)
    assert src.read_bytes() == b"payload" and not dst.exists()
    assert not [p for p in tmp_path.iterdir() if p.name != "a.bin"]


def test_move_no_replace_cross_volume_unlink_failure_rolls_back(tmp_path, monkeypatch):
    src = tmp_path / "a.bin"
    src.write_bytes(b"payload")
    dst = tmp_path / "b.bin"
    real_link, real_replace, real_unlink = os.link, os.replace, os.unlink

    def no_link(a, b, *args, **kwargs):
        raise OSError(errno.EXDEV, "volumes différents")

    def exdev_src(a, b, *args, **kwargs):
        if Path(a) == src:
            raise OSError(errno.EXDEV, "volumes différents")
        return real_replace(a, b, *args, **kwargs)

    def fail_unlink(path, *args, **kwargs):
        if Path(path) == src:
            raise OSError(errno.EACCES, "refus supprimé")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(fsutil.os, "link", no_link)
    monkeypatch.setattr(fsutil.os, "replace", exdev_src)
    monkeypatch.setattr(fsutil.os, "unlink", fail_unlink)
    with pytest.raises(OSError):
        fsutil.move_no_replace(src, dst)
    monkeypatch.setattr(fsutil.os, "link", real_link)
    monkeypatch.setattr(fsutil.os, "replace", real_replace)
    monkeypatch.setattr(fsutil.os, "unlink", real_unlink)
    assert src.read_bytes() == b"payload" and not dst.exists()
    assert not [p for p in tmp_path.iterdir() if p.name != "a.bin"]


def test_move_no_replace_cross_volume_detects_source_change(tmp_path, monkeypatch):
    """F8 : une source modifiée pendant la copie est conservée et la copie retirée."""
    src = tmp_path / "a.bin"
    src.write_bytes(b"payload")
    dst = tmp_path / "b.bin"
    real_link, real_replace = os.link, os.replace

    def no_link(a, b, *args, **kwargs):
        raise OSError(errno.EXDEV, "volumes différents")

    def exdev_src(a, b, *args, **kwargs):
        if Path(a) == src:
            raise OSError(errno.EXDEV, "volumes différents")
        return real_replace(a, b, *args, **kwargs)

    real_copy = fsutil._copy_to_claimed

    def copy_then_change(source, target, marker):
        copied = real_copy(source, target, marker)
        source.write_bytes(b"nouvelle version")
        return copied

    monkeypatch.setattr(fsutil.os, "link", no_link)
    monkeypatch.setattr(fsutil.os, "replace", exdev_src)
    monkeypatch.setattr(fsutil, "_copy_to_claimed", copy_then_change)
    with pytest.raises(OSError):
        fsutil.move_no_replace(src, dst)
    monkeypatch.setattr(fsutil.os, "link", real_link)
    monkeypatch.setattr(fsutil.os, "replace", real_replace)
    assert src.read_bytes() == b"nouvelle version" and not dst.exists()
    assert not [p for p in tmp_path.iterdir() if p.name != "a.bin"]


def test_move_no_replace_does_not_expose_destination_during_cross_volume_copy(tmp_path, monkeypatch):
    """F9 : la destination n'existe pas pendant la copie ; elle est publiée à la fin."""
    src = tmp_path / "a.bin"
    src.write_bytes(b"payload")
    dst = tmp_path / "b.bin"
    real_link, real_replace = os.link, os.replace
    real_copy = fsutil.shutil.copyfileobj
    during: list[bool] = []

    def no_link(_a, _b, *args, **kwargs):
        raise OSError(errno.EXDEV, "volumes différents")

    def exdev_src(a, b, *args, **kwargs):
        if Path(a) == src:
            raise OSError(errno.EXDEV, "volumes différents")
        return real_replace(a, b, *args, **kwargs)

    def spy(src_handle, dst_handle, length=0):
        during.append(os.path.lexists(dst))
        return real_copy(src_handle, dst_handle, length)

    monkeypatch.setattr(fsutil.os, "link", no_link)
    monkeypatch.setattr(fsutil.os, "replace", exdev_src)
    monkeypatch.setattr(fsutil.shutil, "copyfileobj", spy)
    fsutil.move_no_replace(src, dst)
    monkeypatch.setattr(fsutil.os, "link", real_link)
    monkeypatch.setattr(fsutil.os, "replace", real_replace)
    monkeypatch.setattr(fsutil.shutil, "copyfileobj", real_copy)
    assert during and not any(during)
    assert not src.exists() and dst.read_bytes() == b"payload"
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".azimut-part-")]


def test_move_no_replace_fsyncs_destination_before_unlink(tmp_path, monkeypatch):
    """P3 : la synchronisation de la destination précède le retrait de la source."""
    src = tmp_path / "a.bin"
    src.write_bytes(b"payload")
    dst = tmp_path / "b.bin"
    events: list[tuple[str, Path]] = []
    real_fsync = fsutil._fsync_dir
    real_unlink = fsutil.os.unlink

    def fsync_spy(directory):
        events.append(("fsync", Path(directory)))
        real_fsync(directory)

    def unlink_spy(path, *args, **kwargs):
        if Path(path) == src:
            events.append(("unlink", Path(path)))
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(fsutil, "_fsync_dir", fsync_spy)
    monkeypatch.setattr(fsutil.os, "unlink", unlink_spy)
    fsutil.move_no_replace(src, dst)
    assert events
    assert any(kind == "fsync" and path == dst.parent for kind, path in events)
    assert any(kind == "unlink" for kind, _ in events)
    fsync_index = next(index for index, (kind, path) in enumerate(events)
                       if kind == "fsync" and path == dst.parent)
    unlink_index = next(index for index, (kind, _) in enumerate(events) if kind == "unlink")
    assert fsync_index < unlink_index


def test_move_no_replace_cancel_stops_cross_volume_copy(tmp_path, monkeypatch):
    """P5 : l'annulation après le premier bloc laisse source intacte et aucun temporaire."""
    src = tmp_path / "a.bin"
    src.write_bytes(b"payload" * 100)
    dst = tmp_path / "b.bin"
    real_link, real_replace = os.link, os.replace
    real_copy = fsutil.shutil.copyfileobj
    state = {"cancel": False}

    def no_link(_a, _b, *args, **kwargs):
        raise OSError(errno.EXDEV, "volumes différents")

    def exdev_src(a, b, *args, **kwargs):
        if Path(a) == src:
            raise OSError(errno.EXDEV, "volumes différents")
        return real_replace(a, b, *args, **kwargs)

    def cancel_after_copy(src_handle, dst_handle, length=0):
        real_copy(src_handle, dst_handle, length)
        state["cancel"] = True

    monkeypatch.setattr(fsutil.os, "link", no_link)
    monkeypatch.setattr(fsutil.os, "replace", exdev_src)
    monkeypatch.setattr(fsutil.shutil, "copyfileobj", cancel_after_copy)
    with pytest.raises(fsutil.MoveCancelled):
        fsutil.move_no_replace(src, dst, cancel=lambda: state["cancel"])
    monkeypatch.setattr(fsutil.os, "link", real_link)
    monkeypatch.setattr(fsutil.os, "replace", real_replace)
    monkeypatch.setattr(fsutil.shutil, "copyfileobj", real_copy)
    assert src.read_bytes() == b"payload" * 100
    assert not os.path.lexists(dst)
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".azimut-part-")]


def test_move_and_publish_refuse_symlinks_and_specials(tmp_path, monkeypatch):
    real = tmp_path / "a.bin"
    real.write_bytes(b"payload")
    link = tmp_path / "l.bin"
    link.symlink_to(real)
    with pytest.raises(fsutil.NonRegularFileError):
        fsutil.move_no_replace(link, tmp_path / "dst.bin")
    assert real.exists() and link.exists()
    with pytest.raises(fsutil.NonRegularFileError):
        fsutil.publish_no_replace(link, tmp_path / "dst.bin")
    if hasattr(os, "mkfifo"):
        fifo = tmp_path / "fifo"
        os.mkfifo(fifo)
        with pytest.raises(fsutil.NonRegularFileError):
            fsutil.move_no_replace(fifo, tmp_path / "dst.bin")
        with pytest.raises(fsutil.NonRegularFileError):
            fsutil.publish_no_replace(fifo, tmp_path / "dst.bin")
    dst = tmp_path / "exists.bin"
    dst.write_bytes(b"keep")
    with pytest.raises(FileExistsError):
        fsutil.move_no_replace(real, dst)
    assert dst.read_bytes() == b"keep" and real.read_bytes() == b"payload"


def test_publish_no_replace_same_volume_and_cross_volume_fallback(tmp_path, monkeypatch):
    part = tmp_path / "part.bin"
    part.write_bytes(b"payload")
    target = tmp_path / "out.bin"
    fsutil.publish_no_replace(part, target)
    assert not part.exists() and target.read_bytes() == b"payload"

    part2 = tmp_path / "part2.bin"
    part2.write_bytes(b"payload2")
    published = fsutil.publish_no_replace(part2, target)
    assert published == tmp_path / "out__1.bin" and published.read_bytes() == b"payload2"
    assert target.read_bytes() == b"payload"

    part3 = tmp_path / "part3.bin"
    part3.write_bytes(b"payload3")
    dst3 = tmp_path / "out3.bin"
    real_link, real_replace = os.link, os.replace

    def no_link(a, b, *args, **kwargs):
        raise OSError(errno.EPERM, "liens indisponibles")

    def exdev_part(a, b, *args, **kwargs):
        if Path(a) == part3:
            raise OSError(errno.EXDEV, "volumes différents")
        return real_replace(a, b, *args, **kwargs)

    monkeypatch.setattr(fsutil.os, "link", no_link)
    monkeypatch.setattr(fsutil.os, "replace", exdev_part)
    fsutil.publish_no_replace(part3, dst3)
    monkeypatch.setattr(fsutil.os, "link", real_link)
    monkeypatch.setattr(fsutil.os, "replace", real_replace)
    assert not part3.exists() and dst3.read_bytes() == b"payload3"
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".azimut-part-")]


def test_publish_no_replace_copy_failure_cleans_marker_and_temp(tmp_path, monkeypatch):
    part = tmp_path / "part.bin"
    part.write_bytes(b"payload")
    part2 = tmp_path / "part2.bin"
    part2.write_bytes(b"payload2")
    target = tmp_path / "out.bin"
    fsutil.publish_no_replace(part, target)
    real_link, real_replace = os.link, os.replace

    def no_link(a, b, *args, **kwargs):
        raise OSError(errno.EPERM, "liens indisponibles")

    def exdev_part(a, b, *args, **kwargs):
        if Path(a) == part2:
            raise OSError(errno.EXDEV, "volumes différents")
        return real_replace(a, b, *args, **kwargs)

    def fail_copy(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "disque plein")

    monkeypatch.setattr(fsutil.os, "link", no_link)
    monkeypatch.setattr(fsutil.os, "replace", exdev_part)
    monkeypatch.setattr(fsutil.shutil, "copyfileobj", fail_copy)
    with pytest.raises(OSError):
        fsutil.publish_no_replace(part2, tmp_path / "out2.bin")
    monkeypatch.setattr(fsutil.os, "link", real_link)
    monkeypatch.setattr(fsutil.os, "replace", real_replace)
    assert part2.read_bytes() == b"payload2"
    assert not (tmp_path / "out2.bin").exists()
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".azimut-part-")]


# ── module_spec ──────────────────────────────────────────────────────────
def test_module_spec_and_loader():
    assert MODULE_IDS == ("dedup", "takeout", "convert", "scope", "rename", "tags")
    spec = ModuleSpec(id="x", name="Azimut X", tagline="Test.", icon="🧪", entry="collections:OrderedDict")
    assert spec.requires == () and spec.optional == () and spec.order == 100
    assert load_window_class(spec) is collections.OrderedDict
    with pytest.raises(dataclasses.FrozenInstanceError):
        spec.id = "y"                                                 # type: ignore[misc]
    for bad in ("azimut.inexistant:Foo", "collections:Nope", "sansdeuxpoints", ":Classe"):
        with pytest.raises(ImportError):
            load_window_class(dataclasses.replace(spec, entry=bad))


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO POSIX")
def test_prefs_refuses_fifo_symlink_oversized_and_deep_files(tmp_path):
    import time

    fifo = tmp_path / "fifo.json"
    os.mkfifo(fifo)
    started = time.monotonic()
    assert Preferences(fifo).get("zoom") == 1.0
    assert time.monotonic() - started < 1.0

    victim = tmp_path / "victim.json"
    victim.write_text('{"zoom": 1.5}', encoding="utf-8")
    link = tmp_path / "link.json"
    try:
        link.symlink_to(victim)
    except OSError:
        linked = False
    else:
        linked = True
    if linked:
        assert Preferences(link).get("zoom") == 1.0

    big = tmp_path / "big.json"
    big.write_bytes(b'{"zoom": 1.5}' + b" " * (1024 * 1024))
    assert Preferences(big).get("zoom") == 1.0

    deep = tmp_path / "deep.json"
    deep.write_text('{"zoom":' + "[" * 1500 + "]" * 1500 + "}", encoding="utf-8")
    assert Preferences(deep).get("zoom") == 1.0
