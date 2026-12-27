"""Tests : résolution des outils système dans des dossiers de confiance, hors PATH."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from azimut.core import system_tools

POSIX_ONLY = pytest.mark.skipif(os.name != "posix", reason="permissions POSIX")


def _tool(path: Path, *, mode: int = 0o755) -> Path:
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(mode)
    return path


@POSIX_ONLY
def test_le_path_detourne_est_ignore_et_le_dossier_de_confiance_est_utilise(tmp_path, monkeypatch):
    trusted = tmp_path / "trusted"
    trusted.mkdir(mode=0o755)
    tool = _tool(trusted / "pkexec")
    hijack = tmp_path / "hijack"
    hijack.mkdir()
    _tool(hijack / "pkexec")
    monkeypatch.setattr(system_tools.sys, "platform", "linux")
    monkeypatch.setenv("PATH", f"{hijack}{os.pathsep}/usr/bin")
    monkeypatch.setattr(system_tools, "_SYSTEM_DIRS", ())
    monkeypatch.setattr(system_tools, "_LOCAL_DIRS", ())
    assert system_tools.find_system_tool("pkexec") is None

    monkeypatch.setattr(system_tools, "_SYSTEM_DIRS", (str(trusted),))
    # allow_local=True accepte le dossier du compte courant (ou root), jamais le PATH.
    assert system_tools.find_system_tool("pkexec", allow_local=True) == str(tool)


@POSIX_ONLY
def test_allow_local_accepte_localement_et_refuse_sans_l_option(tmp_path, monkeypatch):
    local = tmp_path / "local"
    local.mkdir(mode=0o755)
    tool = _tool(local / "pdftoppm")
    monkeypatch.setattr(system_tools.sys, "platform", "linux")
    monkeypatch.setattr(system_tools, "_SYSTEM_DIRS", ())
    monkeypatch.setattr(system_tools, "_LOCAL_DIRS", (str(local),))
    monkeypatch.setattr(system_tools.os, "geteuid", lambda: local.stat().st_uid)
    assert system_tools.find_system_tool("pdftoppm") is None
    assert system_tools.find_system_tool("pdftoppm", allow_local=True) == str(tool)


@POSIX_ONLY
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0,
                    reason="un dossier temporaire appartiendrait à root")
def test_un_dossier_d_un_autre_compte_est_refuse(tmp_path, monkeypatch):
    trusted = tmp_path / "trusted"
    trusted.mkdir()
    _tool(trusted / "pkexec")
    monkeypatch.setattr(system_tools.sys, "platform", "linux")
    monkeypatch.setattr(system_tools, "_SYSTEM_DIRS", (str(trusted),))
    monkeypatch.setattr(system_tools, "_LOCAL_DIRS", ())
    monkeypatch.setattr(system_tools.os, "geteuid", lambda: trusted.stat().st_uid + 1)
    assert system_tools.find_system_tool("pkexec", allow_local=True) is None


@POSIX_ONLY
def test_un_dossier_inscriptible_par_le_groupe_ou_un_tiers_est_refuse(tmp_path, monkeypatch):
    shared = tmp_path / "shared"
    shared.mkdir()
    _tool(shared / "pdftoppm")
    shared.chmod(0o777)
    monkeypatch.setattr(system_tools.sys, "platform", "linux")
    monkeypatch.setattr(system_tools, "_SYSTEM_DIRS", ())
    monkeypatch.setattr(system_tools, "_LOCAL_DIRS", (str(shared),))
    assert system_tools.find_system_tool("pdftoppm", allow_local=True) is None


@POSIX_ONLY
def test_un_outil_non_executable_ou_un_dossier_est_refuse(tmp_path, monkeypatch):
    trusted = tmp_path / "trusted"
    trusted.mkdir()
    _tool(trusted / "sans-execution", mode=0o644)
    (trusted / "dossier").mkdir()
    monkeypatch.setattr(system_tools.sys, "platform", "linux")
    monkeypatch.setattr(system_tools, "_SYSTEM_DIRS", (str(trusted),))
    monkeypatch.setattr(system_tools, "_LOCAL_DIRS", ())
    assert system_tools.find_system_tool("sans-execution", allow_local=True) is None
    assert system_tools.find_system_tool("dossier", allow_local=True) is None


@pytest.mark.parametrize("name", ["", "../pkexec", "/usr/bin/pkexec", "a/b", "a\\b",
                                  "-option", ".cache"])
def test_les_noms_de_chemin_sont_refuses(name, monkeypatch):
    monkeypatch.setattr(system_tools, "_SYSTEM_DIRS", ())
    monkeypatch.setattr(system_tools, "_LOCAL_DIRS", ())
    assert system_tools.find_system_tool(name) is None


def test_windows_utilise_system32(tmp_path, monkeypatch):
    system32 = tmp_path / "System32"
    system32.mkdir()
    tool = system32 / "pkexec.exe"
    _tool(tool)
    monkeypatch.setattr(system_tools.sys, "platform", "win32")
    monkeypatch.setattr(system_tools, "_windows_system32", lambda: system32)
    assert system_tools.find_system_tool("pkexec") == str(tool)
    assert system_tools.find_system_tool("absent") is None
