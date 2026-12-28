"""Tests : helper --apply-uninstall-inno (aucun processus Windows réel)."""
from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from azimut.core.updates import uninstall as uninstall_mod
from azimut.launcher import cli


@pytest.fixture(autouse=True)
def update_cache(tmp_path, monkeypatch):
    cache = tmp_path / "update-cache"
    cache.mkdir()
    monkeypatch.setattr("azimut.core.paths.update_cache_dir", lambda: cache)
    return cache


def _inno_layout(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "Azimut"
    root.mkdir()
    exe = root / "Azimut.exe"
    exe.write_bytes(b"MZ")
    (root / "unins000.exe").write_bytes(b"MZ")
    return root, exe


def test_apply_uninstall_inno_rejects_invalid_arguments(tmp_path, monkeypatch):
    waited: list[int] = []

    def wait(pid):
        waited.append(pid)
        return True

    monkeypatch.setattr(cli, "_wait_for_process_exit", wait)
    root, exe = _inno_layout(tmp_path)
    assert cli.main(["--apply-uninstall-inno"]) == 2
    assert cli.main(["--apply-uninstall-inno", "abc", str(root), str(exe)]) == 2
    assert cli.main(["--apply-uninstall-inno", "0", str(root), str(exe)]) == 2
    assert cli.main(["--apply-uninstall-inno", "42", "relatif", str(exe)]) == 2
    assert cli.main(["--apply-uninstall-inno", "42", str(root)]) == 2
    assert waited == []

    missing = tmp_path / "Azimut2"
    missing.mkdir()
    (missing / "Azimut.exe").write_bytes(b"MZ")
    assert cli.main(["--apply-uninstall-inno", "42",
                     str(missing), str(missing / "Azimut.exe")]) == 2
    assert waited == []


def test_apply_uninstall_inno_waits_then_launches_uninstaller(tmp_path, monkeypatch,
                                                             update_cache):
    root, exe = _inno_layout(tmp_path)
    (update_cache / "0.6.0").mkdir()
    (update_cache / "0.6.0" / "Azimut-0.6.0-windows-x64-setup.exe").write_bytes(b"paquet")
    order: list[tuple[str, object]] = []

    def wait(pid):
        order.append(("wait", pid))
        return True

    monkeypatch.setattr(cli, "_wait_for_process_exit", wait)
    monkeypatch.setattr(uninstall_mod, "launch_inno_uninstaller",
                        lambda plan: order.append(("launch", plan)))
    rc = cli.main(["--apply-uninstall-inno", "4321", str(root), str(exe)])
    assert rc == 0
    assert order[0] == ("wait", 4321)
    plan = order[1][1]
    assert order[1][0] == "launch"
    assert plan.method == "inno"
    assert plan.path == root.resolve()
    assert plan.executable == exe.resolve()
    assert list(update_cache.iterdir()) == []


def test_apply_uninstall_inno_revalidates_after_exit(tmp_path, monkeypatch, capsys):
    root, exe = _inno_layout(tmp_path)
    launches: list[object] = []
    monkeypatch.setattr(uninstall_mod, "launch_inno_uninstaller",
                        lambda plan: launches.append(plan))

    def wait_then_remove(_pid):
        (root / "unins000.exe").unlink()
        return True

    monkeypatch.setattr(cli, "_wait_for_process_exit", wait_then_remove)
    rc = cli.main(["--apply-uninstall-inno", "4321", str(root), str(exe)])
    assert rc == 1
    assert launches == []
    assert "impossible" in capsys.readouterr().err


def test_apply_uninstall_inno_aborts_when_azimut_does_not_exit(tmp_path, monkeypatch, capsys):
    root, exe = _inno_layout(tmp_path)
    launches: list[object] = []
    monkeypatch.setattr(cli, "_wait_for_process_exit", lambda _pid: False)
    monkeypatch.setattr(uninstall_mod, "launch_inno_uninstaller",
                        lambda plan: launches.append(plan))
    rc = cli.main(["--apply-uninstall-inno", "4321", str(root), str(exe)])
    assert rc == 1
    assert launches == []
    assert "fermé" in capsys.readouterr().err


def test_apply_uninstall_inno_reports_launch_error(tmp_path, monkeypatch, capsys):
    root, exe = _inno_layout(tmp_path)
    monkeypatch.setattr(cli, "_wait_for_process_exit", lambda _pid: True)

    def fail(_plan):
        raise uninstall_mod.UninstallError("échec", code="uninstall_remove_failed")

    monkeypatch.setattr(uninstall_mod, "launch_inno_uninstaller", fail)
    rc = cli.main(["--apply-uninstall-inno", "4321", str(root), str(exe)])
    assert rc == 1
    assert "impossible" in capsys.readouterr().err
    assert os.getpid() > 0
