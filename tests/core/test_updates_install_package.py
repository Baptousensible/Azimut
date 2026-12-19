"""Tests : installation automatique des paquets système .deb et .rpm."""
from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from azimut.core.updates import package_install as pkg
from azimut.core.updates.apply import UpdateApplyError
from azimut.core.updates.install import InstallKind

pytestmark = pytest.mark.skipif(
    sys.platform != "linux",
    reason="Installation de paquets .deb/.rpm : gestionnaires Linux uniquement",
)


def _tools(monkeypatch, names: list[str], *, root: bool = False) -> None:
    mapping = {name: f"/usr/bin/{name}" for name in names}
    monkeypatch.setattr(pkg, "_find_tool", lambda name: mapping.get(name))
    monkeypatch.setattr(pkg, "_immutable_ostree", lambda: False)
    monkeypatch.setattr(pkg.os, "geteuid", lambda: 0 if root else 1000, raising=False)


def test_rpm_uses_dnf_with_pkexec(monkeypatch, tmp_path):
    _tools(monkeypatch, ["pkexec", "dnf", "rpm"])
    package = tmp_path / "Azimut-0.3.0-linux-x86_64.rpm"
    package.write_bytes(b"rpm")
    assert pkg.can_install_package(InstallKind.RPM) is True
    assert pkg.package_install_command(InstallKind.RPM, package) == [
        "/usr/bin/pkexec", "/usr/bin/dnf", "install", "-y", str(package)]


def test_rpm_falls_back_to_zypper_then_rpm(monkeypatch, tmp_path):
    package = tmp_path / "Azimut-0.3.0-linux-x86_64.rpm"
    package.write_bytes(b"rpm")
    _tools(monkeypatch, ["pkexec", "zypper", "rpm"])
    assert pkg.package_install_command(InstallKind.RPM, package) == [
        "/usr/bin/pkexec", "/usr/bin/zypper", "--non-interactive", "install",
        "--allow-unsigned-rpm", str(package)]
    _tools(monkeypatch, ["pkexec", "rpm"])
    assert pkg.package_install_command(InstallKind.RPM, package) == [
        "/usr/bin/pkexec", "/usr/bin/rpm", "-U", "--replacepkgs", str(package)]


def test_deb_uses_apt_get_with_lock_wait_and_pkexec(monkeypatch, tmp_path):
    _tools(monkeypatch, ["pkexec", "apt-get"])
    package = tmp_path / "Azimut-0.3.0-linux-x86_64.deb"
    package.write_bytes(b"deb")
    assert pkg.can_install_package(InstallKind.DEB) is True
    assert pkg.package_install_command(InstallKind.DEB, package) == [
        "/usr/bin/pkexec", "/usr/bin/apt-get", "-o", "DPkg::Lock::Timeout=60",
        "install", "-y", "--allow-downgrades", str(package)]


def test_downgrade_commands_use_explicit_rollback_flags(monkeypatch, tmp_path):
    package = tmp_path / "Azimut-0.3.0-linux-x86_64.rpm"
    package.write_bytes(b"rpm")
    _tools(monkeypatch, ["pkexec", "dnf", "zypper", "rpm"])
    assert pkg.package_install_command(InstallKind.RPM, package, downgrade=True) == [
        "/usr/bin/pkexec", "/usr/bin/dnf", "downgrade", "-y", str(package)]
    _tools(monkeypatch, ["pkexec", "zypper", "rpm"])
    assert pkg.package_install_command(InstallKind.RPM, package, downgrade=True) == [
        "/usr/bin/pkexec", "/usr/bin/zypper", "--non-interactive", "install",
        "--allow-unsigned-rpm", "--oldpackage", str(package)]
    _tools(monkeypatch, ["pkexec", "rpm"])
    assert pkg.package_install_command(InstallKind.RPM, package, downgrade=True) == [
        "/usr/bin/pkexec", "/usr/bin/rpm", "-U", "--replacepkgs", "--oldpackage",
        str(package)]
    deb = tmp_path / "Azimut-0.3.0-linux-x86_64.deb"
    deb.write_bytes(b"deb")
    _tools(monkeypatch, ["pkexec", "apt-get"])
    assert pkg.package_install_command(InstallKind.DEB, deb, downgrade=True) == [
        "/usr/bin/pkexec", "/usr/bin/apt-get", "-o", "DPkg::Lock::Timeout=60",
        "install", "-y", "--allow-downgrades", str(deb)]


def test_install_system_package_passes_the_downgrade_flag(tmp_path, monkeypatch):
    package = tmp_path / "Azimut-0.3.0-linux-x86_64.rpm"
    package.write_bytes(b"paquet rpm")
    digest = hashlib.sha256(package.read_bytes()).hexdigest()
    _tools(monkeypatch, ["pkexec", "dnf"])
    seen: list[list[str]] = []

    def success(command, **_kwargs):
        seen.append(list(command))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    pkg.install_system_package(package, InstallKind.RPM, expected_size=package.stat().st_size,
                               expected_sha256=digest, downgrade=True, runner=success)
    assert seen == [pkg.package_install_command(InstallKind.RPM, package, downgrade=True)]


def test_root_installs_without_pkexec(monkeypatch, tmp_path):
    _tools(monkeypatch, ["dnf"], root=True)
    package = tmp_path / "Azimut-0.3.0-linux-x86_64.rpm"
    package.write_bytes(b"rpm")
    assert pkg.package_install_command(InstallKind.RPM, package) == [
        "/usr/bin/dnf", "install", "-y", str(package)]


def test_missing_pkexec_or_manager_disables_auto_install(monkeypatch, tmp_path):
    package = tmp_path / "Azimut-0.3.0-linux-x86_64.rpm"
    package.write_bytes(b"rpm")
    _tools(monkeypatch, ["dnf"])
    assert pkg.can_install_package(InstallKind.RPM) is False
    with pytest.raises(UpdateApplyError) as error:
        pkg.package_install_command(InstallKind.RPM, package)
    assert error.value.code == "apply_package_auth_unavailable"
    _tools(monkeypatch, ["pkexec"])
    assert pkg.can_install_package(InstallKind.RPM) is False
    with pytest.raises(UpdateApplyError) as error:
        pkg.package_install_command(InstallKind.RPM, package)
    assert error.value.code == "apply_package_tool_missing"


def test_immutable_ostree_disables_auto_install(monkeypatch, tmp_path):
    _tools(monkeypatch, ["pkexec", "dnf"])
    monkeypatch.setattr(pkg, "_immutable_ostree", lambda: True)
    package = tmp_path / "Azimut-0.3.0-linux-x86_64.rpm"
    package.write_bytes(b"rpm")
    assert pkg.can_install_package(InstallKind.RPM) is False
    with pytest.raises(UpdateApplyError) as error:
        pkg.package_install_command(InstallKind.RPM, package)
    assert error.value.code == "apply_package_tool_missing"


def test_package_command_rejects_other_kind_and_relative_path(monkeypatch, tmp_path):
    _tools(monkeypatch, ["pkexec", "dnf", "apt-get"])
    wrong = tmp_path / "Azimut-0.3.0-linux-x86_64.deb"
    wrong.write_bytes(b"deb")
    with pytest.raises(UpdateApplyError) as error:
        pkg.package_install_command(InstallKind.RPM, wrong)
    assert error.value.code == "apply_source_invalid"
    with pytest.raises(UpdateApplyError) as error:
        pkg.package_install_command(InstallKind.RPM, Path("Azimut.rpm"))
    assert error.value.code == "apply_source_invalid"
    assert pkg.can_install_package(InstallKind.APPIMAGE) is False


def test_install_system_package_verifies_hash_and_maps_exit_codes(tmp_path, monkeypatch):
    package = tmp_path / "Azimut-0.3.0-linux-x86_64.rpm"
    package.write_bytes(b"paquet rpm")
    digest = hashlib.sha256(package.read_bytes()).hexdigest()
    _tools(monkeypatch, ["pkexec", "dnf"])
    seen: list[list[str]] = []

    def success(command, **_kwargs):
        seen.append(list(command))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    pkg.install_system_package(package, InstallKind.RPM, expected_size=package.stat().st_size,
                               expected_sha256=digest, runner=success)
    assert seen == [pkg.package_install_command(InstallKind.RPM, package)]

    with pytest.raises(UpdateApplyError) as error:
        pkg.install_system_package(package, InstallKind.RPM, expected_size=1,
                                   expected_sha256=digest, runner=success)
    assert error.value.code == "apply_source_invalid"

    def run_with(code: int):
        return lambda command, **_kwargs: SimpleNamespace(returncode=code, stdout="", stderr="")

    for code, expected in ((126, "apply_package_auth_cancelled"),
                           (127, "apply_package_auth_cancelled"),
                           (1, "apply_package_failed")):
        with pytest.raises(UpdateApplyError) as error:
            pkg.install_system_package(package, InstallKind.RPM,
                                       expected_size=package.stat().st_size,
                                       expected_sha256=digest, runner=run_with(code))
        assert error.value.code == expected

    def timeout(command, **_kwargs):
        raise subprocess.TimeoutExpired(command, 1)

    with pytest.raises(UpdateApplyError) as error:
        pkg.install_system_package(package, InstallKind.RPM,
                                   expected_size=package.stat().st_size,
                                   expected_sha256=digest, runner=timeout)
    assert error.value.code == "apply_package_timeout"


def test_timeout_kills_the_whole_process_group(monkeypatch, tmp_path):
    package = tmp_path / "Azimut-0.3.0-linux-x86_64.rpm"
    package.write_bytes(b"paquet rpm")
    digest = hashlib.sha256(package.read_bytes()).hexdigest()
    _tools(monkeypatch, ["pkexec", "dnf"])
    killed: list[object] = []

    class FakeProcess:
        pid = 4321

        def communicate(self, timeout=None):
            if not killed:
                raise subprocess.TimeoutExpired("commande", timeout)
            return ("", "")

        def kill(self):
            killed.append("kill")

    monkeypatch.setattr(pkg.subprocess, "Popen", lambda *_a, **_k: FakeProcess())
    monkeypatch.setattr(pkg.os, "killpg",
                        lambda pid, sig: killed.append(("killpg", pid, sig)))
    with pytest.raises(UpdateApplyError) as error:
        pkg.install_system_package(package, InstallKind.RPM,
                                   expected_size=package.stat().st_size,
                                   expected_sha256=digest)
    assert error.value.code == "apply_package_timeout"
    assert killed == [("killpg", 4321, pkg.signal.SIGKILL)]
