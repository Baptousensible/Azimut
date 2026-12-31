"""Tests : localisation des binaires (système de fichiers simulé, aucun vrai binaire requis)."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import dataclasses
import io
import logging
import subprocess
import sys
import sysconfig
import threading
import time
import tracemalloc
from pathlib import Path

import pytest

from azimut.core import binaries
from azimut.core.binaries import (KNOWN_BINARIES, BinaryInfo, BinaryNotFoundError, bundled_dir, custom_path,
                                  is_outdated, platform_tag, probe_version, refresh, refresh_in_progress,
                                  require, resolve)

EXE = ".exe" if sys.platform == "win32" else ""


@pytest.fixture(autouse=True)
def _clean_cache():
    binaries._cache.clear()
    yield
    binaries._cache.clear()
    thread = getattr(binaries, "_refresh_thread", None)
    if thread is not None:
        thread.join(10)                                  # aucune sonde d'arrière-plan ne fuit d'un test à l'autre
    inflight = getattr(binaries, "_inflight", None)
    if inflight is not None:
        inflight.clear()


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Racine d'application factice, version simulée, binaires système posés par ``env.register``."""
    root = tmp_path / "app"
    sysbin = tmp_path / "system-bin"
    sysbin.mkdir()
    monkeypatch.setattr(binaries, "app_root", lambda: root)
    monkeypatch.setattr(binaries, "probe_version", lambda name, path: "9.9")

    class Env:
        system: dict[str, Path] = {}
        bundled = bundled_dir()
        sysbin: Path

        def register(self, name: str) -> Path:
            """Installe un faux binaire système, visible par le PATH simulé."""
            path = make_exe(self.sysbin / f"{name}{EXE}")
            self.system[name] = path
            return path

        def remove(self, name: str) -> None:
            self.system.pop(name).unlink()

    state = Env()
    state.system = {}
    state.sysbin = sysbin
    monkeypatch.setattr(binaries.shutil, "which",
                        lambda name, *a, **k: str(state.system[name]) if name in state.system else None)
    if binaries._is_windows_platform():
        # Sous Windows, `_system_candidate` parcourt directement les dossiers absolus du PATH.
        monkeypatch.setenv("PATH", str(sysbin))
    return state


def make_exe(path: Path, mode: int = 0o755) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    path.chmod(mode)
    return path


def test_platform_tag_and_bundled_dir(monkeypatch, tmp_path):
    assert platform_tag() in ("windows-x64", "linux-x64", "macos-arm64", "macos-x64",
                              "windows-arm64", "linux-arm64")
    cases = [("win32", "AMD64", "windows-x64"), ("linux", "x86_64", "linux-x64"),
             ("darwin", "arm64", "macos-arm64"), ("darwin", "x86_64", "macos-x64"),
             ("win32", "ARM64", "windows-arm64"), ("linux", "aarch64", "linux-arm64")]   # AZ-C04
    for plat, machine, tag in cases:
        with monkeypatch.context() as m:
            m.setattr(sys, "platform", plat)
            m.setattr(binaries.platform, "machine", lambda mach=machine: mach)
            m.setattr(binaries, "windows_process_arch",
                      lambda t=tag: "arm64" if t.endswith("arm64") else "x64")
            assert platform_tag() == tag
    monkeypatch.setattr(binaries, "app_root", lambda: tmp_path)
    assert bundled_dir() == tmp_path / "bin" / platform_tag()


def test_windows_process_arch_follows_process_not_host(monkeypatch):
    """Sur ARM64, platform.machine() (WMI) dit ARM64 même dans un Python x64 émulé."""
    monkeypatch.setattr(binaries.platform, "machine", lambda: "ARM64")
    monkeypatch.setattr(sysconfig, "get_platform", lambda: "win-amd64")
    assert binaries.windows_process_arch() == "x64"
    monkeypatch.setattr(sysconfig, "get_platform", lambda: "win-arm64")
    assert binaries.windows_process_arch() == "arm64"
    # Repli sans sysconfig : sys.version, puis PROCESSOR_ARCHITECTURE, puis platform.machine().
    monkeypatch.setattr(sysconfig, "get_platform", lambda: "")
    monkeypatch.setattr(binaries.sys, "version", "3.12.10 [MSC v.1942 64 bit (AMD64)]")
    assert binaries.windows_process_arch() == "x64"
    monkeypatch.setattr(binaries.sys, "version", "3.12.10 [MSC v.1942 64 bit (ARM64)]")
    assert binaries.windows_process_arch() == "arm64"
    monkeypatch.setattr(binaries.sys, "version", "3.12.10 (unknown)")
    monkeypatch.setenv("PROCESSOR_ARCHITECTURE", "AMD64")
    assert binaries.windows_process_arch() == "x64"
    monkeypatch.setenv("PROCESSOR_ARCHITECTURE", "ARM64")
    assert binaries.windows_process_arch() == "arm64"
    monkeypatch.delenv("PROCESSOR_ARCHITECTURE", raising=False)
    assert binaries.windows_process_arch() == "arm64"


def test_binary_versions_outdated():
    """ExifTool < 12.24 (CVE-2021-22204) et FFmpeg < 6 sont signalés (AZ-009)."""
    assert is_outdated("exiftool", "12.20") is True
    assert is_outdated("exiftool", "12.76") is False
    assert is_outdated("ffmpeg", "5.1.2") is True
    assert is_outdated("ffmpeg", "n6.0-12-gabc") is False
    assert is_outdated("ffmpeg", "") is False and is_outdated("inconnu", "1.0") is False
    assert BinaryInfo("x", Path("/a"), "system", "1", outdated=True).outdated


def test_binary_info_available_and_frozen():
    assert BinaryInfo("x", Path("/a"), "system", "1").available
    missing = BinaryInfo("x", None, "missing", "")
    assert not missing.available
    with pytest.raises(dataclasses.FrozenInstanceError):
        missing.name = "y"                                            # type: ignore[misc]
    assert KNOWN_BINARIES == ("ffmpeg", "ffprobe", "exiftool")


def test_resolution_order(env, tmp_prefs, tmp_path):
    # ffmpeg : embarqué + personnalisé + système → embarqué
    bundled = make_exe(env.bundled / f"ffmpeg{EXE}")
    custom_ffmpeg = make_exe(tmp_path / "perso" / "ffmpeg-perso")
    tmp_prefs.set("binaries.ffmpeg", str(custom_ffmpeg))
    env.register("ffmpeg")
    # ffprobe : personnalisé + système → personnalisé
    custom_probe = make_exe(tmp_path / "perso" / "ffprobe-perso")
    tmp_prefs.set("binaries.ffprobe", str(custom_probe))
    env.register("ffprobe")
    # exiftool : système seul
    system_exiftool = env.register("exiftool")

    a = resolve("ffmpeg", tmp_prefs)
    assert (a.source, a.path, a.version, a.available) == ("bundled", bundled, "9.9", True)
    b = resolve("ffprobe", tmp_prefs)
    assert (b.source, b.path) == ("custom", custom_probe)
    c = resolve("exiftool", tmp_prefs)
    assert (c.source, c.path) == ("system", system_exiftool)


def test_custom_path_rules(tmp_path, monkeypatch):
    """Chemin saisi utilisable : ~ développé, absolu et exécutable ; relatif ou absent refusé."""
    exe = make_exe(tmp_path / "mon-ffmpeg")
    assert custom_path(str(exe)) == exe
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert custom_path(f"~{os.sep}{exe.name}") == exe
    assert custom_path(f"~/{exe.name}") == exe
    assert custom_path(exe.name) is None
    assert custom_path(str(tmp_path / "n-existe-pas")) is None
    assert custom_path("") is None and custom_path("   ") is None


def test_missing(env, tmp_prefs):
    info = resolve("ffmpeg", tmp_prefs)
    assert info.source == "missing" and info.path is None and info.version == "" and not info.available


def test_invalid_custom_path_ignored(env, tmp_prefs, tmp_path, caplog):
    tmp_prefs.set("binaries.ffmpeg", str(tmp_path / "n-existe-pas"))
    env.register("ffmpeg")
    with caplog.at_level(logging.WARNING, logger="azimut"):
        info = resolve("ffmpeg", tmp_prefs)
    assert info.source == "system"
    assert any(r.levelno == logging.WARNING and "ffmpeg" in r.getMessage() for r in caplog.records)


def test_relative_custom_path_is_not_resolved_against_cwd(env, tmp_prefs, tmp_path, monkeypatch, caplog):
    """Un chemin personnalisé relatif dépend du dossier courant : il ne doit pas être retenu (CORE-2),
    comme ``_system_path()`` écarte déjà les entrées relatives du PATH."""
    folder = tmp_path / "dossier-courant"
    make_exe(folder / f"ffmpeg{EXE}")
    monkeypatch.chdir(folder)
    tmp_prefs.set("binaries.ffmpeg", f"ffmpeg{EXE}")
    system_ffmpeg = env.register("ffmpeg")
    with caplog.at_level(logging.WARNING, logger="azimut"):
        info = resolve("ffmpeg", tmp_prefs)
    assert (info.source, info.path) == ("system", system_ffmpeg)
    assert any(r.levelno == logging.WARNING and "relatif" in r.getMessage() for r in caplog.records)


@pytest.mark.skipif(sys.platform == "win32", reason="Bit d'exécution inexistant sous Windows")
def test_bundled_not_executable_is_fixed_or_skipped(env, tmp_prefs, monkeypatch):
    path = make_exe(env.bundled / "ffmpeg", mode=0o644)
    assert resolve("ffmpeg", tmp_prefs).source == "bundled"           # chmod u+x réussi
    assert os.access(path, os.X_OK)

    make_exe(env.bundled / "ffprobe", mode=0o644)
    env.register("ffprobe")

    def boom(*args, **kwargs):
        raise OSError("lecture seule")

    monkeypatch.setattr(binaries.os, "chmod", boom)
    info = resolve("ffprobe", tmp_prefs)
    assert info.source == "system"                                    # embarqué ignoré, candidat suivant


def test_bundled_binary_without_readable_version_falls_back(env, tmp_prefs, monkeypatch, caplog):
    """Un binaire embarqué qui ne répond pas à sa sonde est invalide : le candidat suivant
    prend sa place (CORE-3)."""
    broken = make_exe(env.bundled / f"ffmpeg{EXE}")
    system_ffmpeg = env.register("ffmpeg")
    monkeypatch.setattr(binaries, "probe_version", lambda name, path: "" if Path(path) == broken else "9.9")
    with caplog.at_level(logging.WARNING, logger="azimut"):
        info = resolve("ffmpeg", tmp_prefs)
    assert (info.source, info.path, info.version) == ("system", system_ffmpeg, "9.9")
    assert any(r.levelno == logging.WARNING and "embarqué" in r.getMessage() for r in caplog.records)


def test_custom_binary_without_readable_version_is_kept(env, tmp_prefs, tmp_path, monkeypatch):
    """Un chemin fourni par l'utilisateur peut être un script sans version lisible : il reste
    retenu (CORE-3, contrairement à l'embarqué)."""
    custom = make_exe(tmp_path / f"mon-ffmpeg{EXE}")
    monkeypatch.setattr(binaries, "probe_version", lambda name, path: "")
    tmp_prefs.set("binaries.ffmpeg", str(custom))
    info = resolve("ffmpeg", tmp_prefs)
    assert (info.source, info.path, info.version) == ("custom", custom, "")


def test_background_refresh_publishes_locations_then_versions(env, tmp_prefs, monkeypatch):
    """``refresh(background=True)`` rend la main sans sonde ; les versions arrivent ensuite (CORE-6)."""
    caller = threading.get_ident()
    calls: list[tuple[str, int]] = []

    def slow_probe(name, path):
        calls.append((name, threading.get_ident()))
        time.sleep(0.2)
        return "9.9"

    monkeypatch.setattr(binaries, "probe_version", slow_probe)
    for name in KNOWN_BINARIES:
        env.register(name)
    t0 = time.monotonic()
    located = refresh(tmp_prefs, background=True)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.2, f"refresh(background=True) a duré {elapsed:.2f} s"
    assert refresh_in_progress(), "la sonde d'arrière-plan n'est pas signalée comme active"
    assert located["ffmpeg"].available and located["ffmpeg"].version == ""
    assert all(ident != caller for _name, ident in calls), "une sonde a tourné sur le fil appelant"
    thread = binaries._refresh_thread
    assert thread is not None
    thread.join(10)
    assert not thread.is_alive()
    assert not refresh_in_progress()
    assert sorted(name for name, _ident in calls) == sorted(KNOWN_BINARIES)
    assert resolve("ffmpeg", tmp_prefs).version == "9.9"


def test_require(env, tmp_prefs):
    system_ffmpeg = env.register("ffmpeg")
    assert require("ffmpeg", tmp_prefs) == system_ffmpeg
    with pytest.raises(BinaryNotFoundError) as exc:
        require("exiftool", tmp_prefs)
    assert "exiftool" in str(exc.value) and "introuvable" in str(exc.value)
    assert isinstance(exc.value, RuntimeError)


def test_require_refuses_outdated_binary(env, tmp_prefs, monkeypatch):
    """Un ExifTool sous la version de sécurité connue ne doit pas être exécuté sur des fichiers reçus."""
    monkeypatch.setattr(binaries, "probe_version", lambda name, path: "12.20")
    env.register("exiftool")
    with pytest.raises(BinaryNotFoundError) as exc:
        require("exiftool", tmp_prefs)
    assert "trop ancien" in str(exc.value) and "12.20" in str(exc.value)


def test_windows_system_lookup_ignores_current_directory(env, tmp_prefs, tmp_path, monkeypatch):
    """Sous Windows, shutil.which chercherait aussi dans le dossier courant malgré path=."""
    cwd = tmp_path / "courant"
    cwd.mkdir()
    make_exe(cwd / "ffmpeg.exe")
    empty = tmp_path / "vide"
    empty.mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.setattr(sys, "platform", "win32")
    # Même si shutil.which renvoyait le faux binaire du dossier courant, il ne doit pas servir.
    monkeypatch.setattr(binaries.shutil, "which", lambda name, *a, **k: str(cwd / "ffmpeg.exe"))
    assert binaries._locate("ffmpeg", tmp_prefs, skip_bundled=True) == (None, "missing")

    bin_dir = tmp_path / "bin"
    make_exe(bin_dir / "ffmpeg.exe")
    monkeypatch.setenv("PATH", str(bin_dir))
    assert binaries._locate("ffmpeg", tmp_prefs, skip_bundled=True) == (bin_dir / "ffmpeg.exe", "system")


def test_windows_system_lookup_honors_the_cached_platform_flag(env, tmp_prefs, tmp_path, monkeypatch):
    """Un test hors Windows peut simuler la plateforme via ``_IS_WINDOWS`` sans shutil.which."""
    cwd = tmp_path / "courant"
    cwd.mkdir()
    (cwd / "ffmpeg.exe").write_bytes(b"fake")
    empty = tmp_path / "vide"
    empty.mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.setattr(binaries, "_IS_WINDOWS", True)
    monkeypatch.setattr(binaries.shutil, "which", lambda name, *a, **k: str(cwd / "ffmpeg.exe"))
    assert binaries._locate("ffmpeg", tmp_prefs, skip_bundled=True) == (None, "missing")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "ffmpeg.exe").write_bytes(b"fake")       # pas besoin du bit exécutable ici
    monkeypatch.setenv("PATH", str(bin_dir))
    assert binaries._locate("ffmpeg", tmp_prefs, skip_bundled=True) == (bin_dir / "ffmpeg.exe", "system")


def test_cache_and_refresh(env, tmp_prefs, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(binaries, "probe_version", lambda name, path: calls.append(name) or "1.0")
    env.register("ffmpeg")
    first = resolve("ffmpeg", tmp_prefs)
    assert resolve("ffmpeg", tmp_prefs) is first and calls == ["ffmpeg"]   # un seul sondage
    env.remove("ffmpeg")
    assert resolve("ffmpeg", tmp_prefs).source == "system"                 # toujours en cache
    result = refresh(tmp_prefs)
    assert set(result) == set(KNOWN_BINARIES)
    assert result["ffmpeg"].source == "missing"                            # cache vidé puis re-détecté
    assert resolve("ffmpeg", tmp_prefs) is result["ffmpeg"]


def test_refresh_logs(env, tmp_prefs, caplog):
    make_exe(env.bundled / f"ffmpeg{EXE}")
    env.register("exiftool")
    with caplog.at_level(logging.INFO, logger="azimut"):
        refresh(tmp_prefs)
    infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    warns = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("ffmpeg 9.9" in m and "embarqué" in m for m in infos)
    assert any("exiftool 9.9" in m and "système" in m for m in infos)
    assert any("ffprobe introuvable" in m for m in warns)


# ── probe_version ────────────────────────────────────────────────────────
class _FakeProc:
    """Processus simulé : stdout lisible, attente programmée."""

    pid = 12345

    def __init__(self, owner: "FakePopen") -> None:
        self.owner = owner
        self.returncode = owner.returncode
        self.stdout = io.BytesIO(owner.stdout.encode("utf-8"))

    def wait(self, timeout=None):
        self.owner.wait_timeout = timeout
        if self.owner.timeout and not self.owner.killed:
            raise subprocess.TimeoutExpired(self.owner.calls[-1][0], timeout)
        return self.returncode

    def poll(self):
        return None if self.owner.timeout and not self.owner.killed else self.returncode

    def kill(self):
        self.owner.killed = True
        self.returncode = -9


class FakePopen:
    """Double de Popen : enregistre la commande et le délai, sert une sortie programmée."""

    def __init__(self, stdout: str = "", returncode: int = 0, exc: Exception | None = None,
                 timeout: bool = False) -> None:
        self.stdout, self.returncode, self.exc, self.timeout = stdout, returncode, exc, timeout
        self.calls: list[tuple[list[str], dict]] = []
        self.wait_timeout: float | None = None
        self.killed = False

    def __call__(self, args, **kwargs):
        self.calls.append((args, kwargs))
        if self.exc is not None:
            raise self.exc
        return _FakeProc(self)


def test_probe_version_parsing(monkeypatch):
    fake = FakePopen("ffmpeg version 7.1 Copyright (c) 2000-2024\nbuilt with gcc\n")
    monkeypatch.setattr(binaries.subprocess, "Popen", fake)
    assert probe_version("ffmpeg", Path("/x/ffmpeg")) == "7.1"
    args, kwargs = fake.calls[0]
    assert args == [str(Path("/x/ffmpeg")), "-version"]
    assert fake.wait_timeout == 10
    assert kwargs["start_new_session"] == (sys.platform != "win32")

    monkeypatch.setattr(binaries.subprocess, "Popen", FakePopen("ffprobe version n6.0-12-gabc Copyright\n"))
    assert probe_version("ffprobe", Path("/x/ffprobe")) == "n6.0-12-gabc"

    fake = FakePopen("12.76\n")
    monkeypatch.setattr(binaries.subprocess, "Popen", fake)
    assert probe_version("exiftool", Path("/x/exiftool")) == "12.76"
    assert fake.calls[0][0][-1] == "-ver"


def _no_group(pid: int) -> int:
    """Aucun vrai groupe : un test de timeout ne doit jamais envoyer de signal système."""
    raise OSError(f"PID factice {pid} : aucun groupe")


def test_probe_version_failures(monkeypatch):
    monkeypatch.setattr(binaries.os, "getpgid", _no_group, raising=False)
    # Windows : _kill_probe lance taskkill par subprocess.run. Sans ce double, l'appel
    # atteindrait le faux Popen (sans communicate) et le repli kill() ne serait pas vérifié.
    monkeypatch.setattr(binaries.subprocess, "run",
                        lambda args, **kwargs: subprocess.CompletedProcess(args, 1), raising=False)
    fake = FakePopen(timeout=True)
    monkeypatch.setattr(binaries.subprocess, "Popen", fake)
    assert probe_version("ffmpeg", Path("/x")) == ""
    assert fake.killed

    monkeypatch.setattr(binaries.subprocess, "Popen", FakePopen(exc=OSError("illisible")))
    assert probe_version("exiftool", Path("/x")) == ""
    monkeypatch.setattr(binaries.subprocess, "Popen", FakePopen("ffmpeg version 7.1\n", returncode=1))
    assert probe_version("ffmpeg", Path("/x")) == ""
    monkeypatch.setattr(binaries.subprocess, "Popen", FakePopen("n'importe quoi\n"))
    assert probe_version("ffmpeg", Path("/x")) == ""
    assert probe_version("inconnu", Path("/x")) == ""


@pytest.mark.skipif(sys.platform == "win32", reason="groupes de processus POSIX")
def test_probe_version_timeout_kills_the_grandchild(tmp_path, monkeypatch):
    """Le timeout de la sonde tue le sous-arbre, pas seulement le script wrapper (SUBPROC-001)."""
    marker = tmp_path / "petit-fils.txt"
    child_code = f"import time, pathlib; time.sleep(2); pathlib.Path({str(marker)!r}).write_text('vivant')"
    wrapper = tmp_path / "ffmpeg-lent"
    wrapper.write_text(
        "#!/usr/bin/env python3\n"
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {child_code!r}])\n"
        "time.sleep(60)\n",
        encoding="utf-8")
    wrapper.chmod(0o755)
    monkeypatch.setattr(binaries, "_VERSION_TIMEOUT", 1.0)
    start = time.monotonic()
    assert probe_version("ffmpeg", wrapper) == ""
    assert time.monotonic() - start < 5
    time.sleep(3)
    assert not marker.exists(), "le petit-fils a survécu au timeout de la sonde"


@pytest.mark.skipif(sys.platform == "win32", reason="script à shebang")
def test_probe_version_bounds_a_talkative_output(tmp_path):
    """50 Mo écrits par un faux binaire ne sont pas chargés en mémoire (SUBPROC-002)."""
    flood = tmp_path / "ffmpeg-bavard"
    flood.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "sys.stdout.write('ffmpeg version 7.1\\n')\n"
        "sys.stdout.write('x' * (50 * 1024 * 1024))\n",
        encoding="utf-8")
    flood.chmod(0o755)
    tracemalloc.start()
    try:
        assert probe_version("ffmpeg", flood) == "7.1"
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 8 * 1024 * 1024, f"pic mémoire {peak / 1024 / 1024:.1f} Mio"


# ── Sondes parallèles et regroupement des demandes (R4) ──────────────────────
def test_background_refresh_probes_binaries_in_parallel(env, tmp_prefs, monkeypatch):
    for name in KNOWN_BINARIES:
        env.register(name)
    barrier = threading.Barrier(len(KNOWN_BINARIES))

    def slow_probe(name, path):
        barrier.wait(timeout=5)
        time.sleep(1.0)
        return "9.9"

    monkeypatch.setattr(binaries, "probe_version", slow_probe)
    started = time.monotonic()
    refresh(tmp_prefs, background=True)
    thread = binaries._refresh_thread
    assert thread is not None
    thread.join(10)
    elapsed = time.monotonic() - started
    assert not thread.is_alive()
    assert elapsed < 1.8, f"sondes en série ? {elapsed:.2f} s"
    assert all(resolve(name, tmp_prefs).version == "9.9" for name in KNOWN_BINARIES)


def test_sync_refresh_probes_binaries_in_parallel(env, tmp_prefs, monkeypatch):
    for name in KNOWN_BINARIES:
        env.register(name)

    def slow_probe(name, path):
        time.sleep(0.5)
        return "9.9"

    monkeypatch.setattr(binaries, "probe_version", slow_probe)
    started = time.monotonic()
    result = refresh(tmp_prefs)
    elapsed = time.monotonic() - started
    assert elapsed < 1.2, f"sondes synchrones en série ? {elapsed:.2f} s"
    assert all(result[name].version == "9.9" for name in KNOWN_BINARIES)


def test_resolve_deduplicates_concurrent_calls(env, tmp_prefs, monkeypatch):
    env.register("ffmpeg")
    calls = 0
    lock = threading.Lock()

    def slow_probe(name, path):
        nonlocal calls
        with lock:
            calls += 1
        time.sleep(0.2)
        return "9.9"

    monkeypatch.setattr(binaries, "probe_version", slow_probe)
    barrier = threading.Barrier(8)
    results: list[BinaryInfo] = []
    results_lock = threading.Lock()

    def worker():
        barrier.wait(timeout=5)
        info = resolve("ffmpeg", tmp_prefs)
        with results_lock:
            results.append(info)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
    assert all(not thread.is_alive() for thread in threads)
    assert calls == 1
    assert len(results) == 8 and all(info.version == "9.9" for info in results)


def test_refresh_locates_each_binary_once_when_probe_succeeds(env, tmp_prefs, monkeypatch):
    for name in KNOWN_BINARIES:
        env.register(name)
    counts: dict[str, int] = {}
    real_locate = binaries._locate

    def counting(name, prefs, *, skip_bundled=False):
        counts[name] = counts.get(name, 0) + 1
        return real_locate(name, prefs, skip_bundled=skip_bundled)

    monkeypatch.setattr(binaries, "_locate", counting)
    result = refresh(tmp_prefs)
    assert all(result[name].version == "9.9" for name in KNOWN_BINARIES)
    assert counts == {name: 1 for name in KNOWN_BINARIES}


def test_slow_refresh_location_does_not_block_cached_resolve(env, tmp_prefs, monkeypatch):
    env.register("ffmpeg")
    first = resolve("ffmpeg", tmp_prefs)
    started = threading.Event()
    release = threading.Event()
    real_locate = binaries._locate

    def slow_locate(name, prefs, *, skip_bundled=False):
        started.set()
        release.wait(2)
        return real_locate(name, prefs, skip_bundled=skip_bundled)

    monkeypatch.setattr(binaries, "_locate", slow_locate)
    done: list[dict[str, BinaryInfo]] = []
    refresher = threading.Thread(target=lambda: done.append(refresh(tmp_prefs, background=True)), daemon=True)
    refresher.start()
    try:
        assert started.wait(2)
        t0 = time.monotonic()
        info = resolve("ffmpeg", tmp_prefs)
        elapsed = time.monotonic() - t0
        assert info is first and elapsed < 0.3
    finally:
        release.set()
        refresher.join(5)
    assert not refresher.is_alive() and done
    thread = binaries._refresh_thread
    if thread is not None:
        thread.join(5)
    assert resolve("ffmpeg", tmp_prefs).version == "9.9"
