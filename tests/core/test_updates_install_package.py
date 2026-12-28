"""Tests : installation automatique des paquets système .deb et .rpm."""
from __future__ import annotations

import hashlib
import os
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
    mapping = {name: f"/usr/bin/{name}"
               for name in [*names, "mktemp", "cp", "wc", "sha256sum", "rm"]}
    monkeypatch.setattr(pkg, "_find_tool", lambda name: mapping.get(name))
    monkeypatch.setattr(pkg, "_immutable_ostree", lambda: False)
    monkeypatch.setattr(pkg.os, "geteuid", lambda: 0 if root else 1000, raising=False)


def _expected(package: Path) -> dict[str, object]:
    return {
        "expected_size": package.stat().st_size,
        "expected_sha256": hashlib.sha256(package.read_bytes()).hexdigest(),
    }


def _assert_wrapped(command: list[str], executable: str, package: Path, *,
                    kind: InstallKind, prefix: list[str], manager_tail: list[str]) -> None:
    assert command[:len(prefix)] == prefix
    assert command[len(prefix):len(prefix) + 2] == ["/bin/sh", "-c"]
    index = command.index(executable)
    assert command[index - 5:index] == [
        "azimut-update", kind.value, str(package), str(package.stat().st_size),
        hashlib.sha256(package.read_bytes()).hexdigest()]
    assert command[index:] == manager_tail


def test_rpm_uses_dnf_with_pkexec(monkeypatch, tmp_path):
    _tools(monkeypatch, ["pkexec", "dnf", "rpm"])
    package = tmp_path / "Azimut-0.3.0-linux-x86_64.rpm"
    package.write_bytes(b"rpm")
    assert pkg.can_install_package(InstallKind.RPM) is True
    _assert_wrapped(
        pkg.package_install_command(InstallKind.RPM, package, **_expected(package)),
        "/usr/bin/dnf", package, kind=InstallKind.RPM, prefix=["/usr/bin/pkexec"],
        manager_tail=["/usr/bin/dnf", "install", "-y"])


def test_rpm_falls_back_to_zypper_then_rpm(monkeypatch, tmp_path):
    package = tmp_path / "Azimut-0.3.0-linux-x86_64.rpm"
    package.write_bytes(b"rpm")
    _tools(monkeypatch, ["pkexec", "zypper", "rpm"])
    _assert_wrapped(
        pkg.package_install_command(InstallKind.RPM, package, **_expected(package)),
        "/usr/bin/zypper", package, kind=InstallKind.RPM, prefix=["/usr/bin/pkexec"],
        manager_tail=["/usr/bin/zypper", "--non-interactive", "install",
                      "--allow-unsigned-rpm"])
    _tools(monkeypatch, ["pkexec", "rpm"])
    _assert_wrapped(
        pkg.package_install_command(InstallKind.RPM, package, **_expected(package)),
        "/usr/bin/rpm", package, kind=InstallKind.RPM, prefix=["/usr/bin/pkexec"],
        manager_tail=["/usr/bin/rpm", "-U", "--replacepkgs"])


def test_deb_uses_apt_get_with_lock_wait_and_pkexec(monkeypatch, tmp_path):
    _tools(monkeypatch, ["pkexec", "apt-get"])
    package = tmp_path / "Azimut-0.3.0-linux-x86_64.deb"
    package.write_bytes(b"deb")
    assert pkg.can_install_package(InstallKind.DEB) is True
    _assert_wrapped(
        pkg.package_install_command(InstallKind.DEB, package, **_expected(package)),
        "/usr/bin/apt-get", package, kind=InstallKind.DEB, prefix=["/usr/bin/pkexec"],
        manager_tail=["/usr/bin/apt-get", "-o", "DPkg::Lock::Timeout=60",
                      "install", "-y"])


def test_downgrade_commands_use_explicit_rollback_flags(monkeypatch, tmp_path):
    package = tmp_path / "Azimut-0.3.0-linux-x86_64.rpm"
    package.write_bytes(b"rpm")
    _tools(monkeypatch, ["pkexec", "dnf", "zypper", "rpm"])
    _assert_wrapped(
        pkg.package_install_command(InstallKind.RPM, package, downgrade=True,
                                    **_expected(package)),
        "/usr/bin/dnf", package, kind=InstallKind.RPM, prefix=["/usr/bin/pkexec"],
        manager_tail=["/usr/bin/dnf", "downgrade", "-y"])
    _tools(monkeypatch, ["pkexec", "zypper", "rpm"])
    _assert_wrapped(
        pkg.package_install_command(InstallKind.RPM, package, downgrade=True,
                                    **_expected(package)),
        "/usr/bin/zypper", package, kind=InstallKind.RPM, prefix=["/usr/bin/pkexec"],
        manager_tail=["/usr/bin/zypper", "--non-interactive", "install",
                      "--allow-unsigned-rpm", "--oldpackage"])
    _tools(monkeypatch, ["pkexec", "rpm"])
    _assert_wrapped(
        pkg.package_install_command(InstallKind.RPM, package, downgrade=True,
                                    **_expected(package)),
        "/usr/bin/rpm", package, kind=InstallKind.RPM, prefix=["/usr/bin/pkexec"],
        manager_tail=["/usr/bin/rpm", "-U", "--replacepkgs", "--oldpackage"])
    deb = tmp_path / "Azimut-0.3.0-linux-x86_64.deb"
    deb.write_bytes(b"deb")
    _tools(monkeypatch, ["pkexec", "apt-get"])
    _assert_wrapped(
        pkg.package_install_command(InstallKind.DEB, deb, downgrade=True,
                                    **_expected(deb)),
        "/usr/bin/apt-get", deb, kind=InstallKind.DEB, prefix=["/usr/bin/pkexec"],
        manager_tail=["/usr/bin/apt-get", "-o", "DPkg::Lock::Timeout=60",
                      "install", "-y", "--allow-downgrades"])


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
    assert len(seen) == 1
    command = seen[0]
    assert command[:2] == ["/usr/bin/pkexec", "/bin/sh"]
    assert "/usr/bin/dnf" in command
    assert command[command.index("/usr/bin/dnf"):][:2] == ["/usr/bin/dnf", "downgrade"]
    assert str(package) in command and command[-1] != str(package)


def test_root_installs_without_pkexec(monkeypatch, tmp_path):
    _tools(monkeypatch, ["dnf"], root=True)
    package = tmp_path / "Azimut-0.3.0-linux-x86_64.rpm"
    package.write_bytes(b"rpm")
    _assert_wrapped(
        pkg.package_install_command(InstallKind.RPM, package, **_expected(package)),
        "/usr/bin/dnf", package, kind=InstallKind.RPM, prefix=[],
        manager_tail=["/usr/bin/dnf", "install", "-y"])


def test_missing_pkexec_or_manager_disables_auto_install(monkeypatch, tmp_path):
    package = tmp_path / "Azimut-0.3.0-linux-x86_64.rpm"
    package.write_bytes(b"rpm")
    _tools(monkeypatch, ["dnf"])
    assert pkg.can_install_package(InstallKind.RPM) is False
    with pytest.raises(UpdateApplyError) as error:
        pkg.package_install_command(InstallKind.RPM, package, **_expected(package))
    assert error.value.code == "apply_package_auth_unavailable"
    _tools(monkeypatch, ["pkexec"])
    assert pkg.can_install_package(InstallKind.RPM) is False
    with pytest.raises(UpdateApplyError) as error:
        pkg.package_install_command(InstallKind.RPM, package, **_expected(package))
    assert error.value.code == "apply_package_tool_missing"


def test_immutable_ostree_disables_auto_install(monkeypatch, tmp_path):
    _tools(monkeypatch, ["pkexec", "dnf"])
    monkeypatch.setattr(pkg, "_immutable_ostree", lambda: True)
    package = tmp_path / "Azimut-0.3.0-linux-x86_64.rpm"
    package.write_bytes(b"rpm")
    assert pkg.can_install_package(InstallKind.RPM) is False
    with pytest.raises(UpdateApplyError) as error:
        pkg.package_install_command(InstallKind.RPM, package, **_expected(package))
    assert error.value.code == "apply_package_tool_missing"


def test_package_command_rejects_other_kind_and_relative_path(monkeypatch, tmp_path):
    _tools(monkeypatch, ["pkexec", "dnf", "apt-get"])
    wrong = tmp_path / "Azimut-0.3.0-linux-x86_64.deb"
    wrong.write_bytes(b"deb")
    with pytest.raises(UpdateApplyError) as error:
        pkg.package_install_command(InstallKind.RPM, wrong, **_expected(wrong))
    assert error.value.code == "apply_source_invalid"
    with pytest.raises(UpdateApplyError) as error:
        pkg.package_install_command(InstallKind.RPM, Path("Azimut.rpm"),
                                    expected_size=1, expected_sha256="0" * 64)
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
    assert len(seen) == 1 and seen[0][:2] == ["/usr/bin/pkexec", "/bin/sh"]
    assert seen[0][seen[0].index("/usr/bin/dnf"):] == ["/usr/bin/dnf", "install", "-y"]

    with pytest.raises(UpdateApplyError) as error:
        pkg.install_system_package(package, InstallKind.RPM, expected_size=1,
                                   expected_sha256=digest, runner=success)
    assert error.value.code == "apply_source_invalid"

    def run_with(code: int):
        return lambda command, **_kwargs: SimpleNamespace(returncode=code, stdout="", stderr="")

    for code, expected in ((123, "apply_source_invalid"),
                           (125, "apply_package_failed"),
                           (126, "apply_package_auth_cancelled"),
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


def test_verified_wrapper_copies_and_checks_before_running_manager(tmp_path):
    """Le gestionnaire reçoit une copie privée vérifiée, jamais le fichier du cache."""
    package = tmp_path / "Azimut-0.3.0-linux-x86_64.rpm"
    package.write_bytes(b"paquet verifie")
    digest = hashlib.sha256(package.read_bytes()).hexdigest()
    tools = {name: pkg._find_tool(name) for name in ("mktemp", "cp", "wc", "sha256sum", "rm")}
    assert all(tools.values())
    script = pkg._verified_install_script(tools)
    manager = tmp_path / "manager.py"
    marker = tmp_path / "manager-called.json"
    manager.write_text(
        "import json, os, stat, sys\n"
        "target = sys.argv[-1]\n"
        "with open(sys.argv[1], 'w', encoding='utf-8') as handle:\n"
        "    json.dump({'path': target, 'mode': stat.S_IMODE(os.stat(target).st_mode),\n"
        "               'dir_mode': stat.S_IMODE(os.stat(os.path.dirname(target)).st_mode),\n"
        "               'content': open(target, 'rb').read().decode('utf-8')}, handle)\n",
        encoding="utf-8")

    def run(expected_sha: str):
        command = ["/bin/sh", "-c", script, "azimut-update", "rpm", str(package),
                   str(package.stat().st_size), expected_sha,
                   sys.executable, str(manager), str(marker)]
        return subprocess.run(command, capture_output=True, text=True, timeout=30)

    result = run(digest)
    assert result.returncode == 0, result.stderr
    import json
    seen = json.loads(marker.read_text(encoding="utf-8"))
    assert seen["content"] == "paquet verifie"
    assert seen["path"] != str(package) and seen["path"].endswith("/azimut.rpm")
    assert seen["mode"] == 0o600 and seen["dir_mode"] == 0o700
    assert not Path(seen["path"]).exists()             # dossier temporaire supprimé

    marker.unlink()
    failed = run("0" * 64)
    assert failed.returncode == 123
    assert not marker.exists()                          # gestionnaire jamais lancé


def test_find_tool_ignores_a_hijacked_path(tmp_path, monkeypatch):
    fake_dir = tmp_path / "faux-bin"
    fake_dir.mkdir()
    fake = fake_dir / "pkexec"
    fake.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    found = pkg._find_tool("pkexec")
    assert found != str(fake)
    if found is not None:
        assert Path(found).resolve() != fake.resolve()
        assert str(Path(found)).startswith(("/usr/", "/bin/", "/sbin/"))


def test_remove_commands_prefer_dnf_zypper_rpm_and_apt_get(monkeypatch):
    _tools(monkeypatch, ["pkexec", "dnf", "zypper", "rpm", "apt-get"])
    assert pkg.package_remove_command(InstallKind.RPM, "azimut") == [
        "/usr/bin/pkexec", "/usr/bin/dnf", "remove", "-y", "azimut"]
    _tools(monkeypatch, ["pkexec", "zypper", "rpm", "apt-get"])
    assert pkg.package_remove_command(InstallKind.RPM, "azimut") == [
        "/usr/bin/pkexec", "/usr/bin/zypper", "--non-interactive", "remove", "azimut"]
    _tools(monkeypatch, ["pkexec", "rpm", "apt-get"])
    assert pkg.package_remove_command(InstallKind.RPM, "azimut") == [
        "/usr/bin/pkexec", "/usr/bin/rpm", "-e", "azimut"]
    _tools(monkeypatch, ["pkexec", "apt-get"])
    assert pkg.package_remove_command(InstallKind.DEB, "azimut") == [
        "/usr/bin/pkexec", "/usr/bin/apt-get", "-o", "DPkg::Lock::Timeout=60",
        "remove", "-y", "azimut"]
    _tools(monkeypatch, ["dnf"], root=True)
    assert pkg.package_remove_command(InstallKind.RPM, "azimut") == [
        "/usr/bin/dnf", "remove", "-y", "azimut"]


def test_remove_command_rejects_bad_names_and_unavailable_tools(monkeypatch):
    _tools(monkeypatch, ["pkexec", "dnf"])
    for bad in ("", "--all", "azimut;rm", "a b", "../azimut", "azimut\n"):
        with pytest.raises(UpdateApplyError) as error:
            pkg.package_remove_command(InstallKind.RPM, bad)
        assert error.value.code == "uninstall_package_invalid"
    assert pkg.can_remove_package(InstallKind.RPM) is True
    assert pkg.can_remove_package(InstallKind.APPIMAGE) is False

    _tools(monkeypatch, ["dnf"])
    assert pkg.can_remove_package(InstallKind.RPM) is False
    with pytest.raises(UpdateApplyError) as error:
        pkg.package_remove_command(InstallKind.RPM, "azimut")
    assert error.value.code == "uninstall_package_auth_unavailable"

    _tools(monkeypatch, ["pkexec"])
    assert pkg.can_remove_package(InstallKind.RPM) is False
    with pytest.raises(UpdateApplyError) as error:
        pkg.package_remove_command(InstallKind.RPM, "azimut")
    assert error.value.code == "uninstall_package_tool_missing"

    _tools(monkeypatch, ["pkexec", "dnf"])
    monkeypatch.setattr(pkg, "_immutable_ostree", lambda: True)
    assert pkg.can_remove_package(InstallKind.RPM) is False
    with pytest.raises(UpdateApplyError) as error:
        pkg.package_remove_command(InstallKind.RPM, "azimut")
    assert error.value.code == "uninstall_package_tool_missing"


def test_remove_system_package_maps_exit_codes_and_timeout(monkeypatch):
    _tools(monkeypatch, ["pkexec", "dnf"])
    seen: list[list[str]] = []

    def success(command, **_kwargs):
        seen.append(list(command))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    pkg.remove_system_package(InstallKind.RPM, "azimut", runner=success)
    assert seen == [pkg.package_remove_command(InstallKind.RPM, "azimut")]

    def run_with(code: int):
        return lambda command, **_kwargs: SimpleNamespace(returncode=code, stdout="", stderr="")

    for code, expected in ((126, "uninstall_package_auth_cancelled"),
                           (127, "uninstall_package_auth_cancelled"),
                           (1, "uninstall_package_failed")):
        with pytest.raises(UpdateApplyError) as error:
            pkg.remove_system_package(InstallKind.RPM, "azimut", runner=run_with(code))
        assert error.value.code == expected

    def timeout(command, **_kwargs):
        raise subprocess.TimeoutExpired(command, 1)

    with pytest.raises(UpdateApplyError) as error:
        pkg.remove_system_package(InstallKind.RPM, "azimut", runner=timeout)
    assert error.value.code == "uninstall_package_timeout"


def test_system_package_command_does_not_inherit_bundled_libraries(monkeypatch, tmp_path):
    """dnf/rpm doivent utiliser les bibliothèques du système, pas celles de l'application."""
    package = tmp_path / "Azimut-0.4.1-linux-x86_64.rpm"
    package.write_bytes(b"paquet rpm")
    digest = hashlib.sha256(package.read_bytes()).hexdigest()
    _tools(monkeypatch, ["pkexec", "dnf"])
    monkeypatch.setattr(pkg.sys, "_MEIPASS", "/opt/azimut/_internal", raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/opt/azimut/_internal")
    monkeypatch.delenv("LD_LIBRARY_PATH_ORIG", raising=False)
    seen: list[dict[str, object]] = []

    def fake_popen(command, **kwargs):
        seen.append(dict(kwargs))
        return SimpleNamespace(pid=4321, returncode=0,
                               communicate=lambda timeout=None: ("", ""))

    monkeypatch.setattr(pkg.subprocess, "Popen", fake_popen)
    pkg.install_system_package(package, InstallKind.RPM, expected_size=package.stat().st_size,
                               expected_sha256=digest)
    assert seen
    assert "LD_LIBRARY_PATH" not in seen[0]["env"]
    assert "LD_LIBRARY_PATH_ORIG" not in seen[0]["env"]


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


def test_timeout_waits_for_an_unsignalable_root_transaction(monkeypatch, tmp_path):
    package = tmp_path / "Azimut-0.3.0-linux-x86_64.rpm"
    package.write_bytes(b"paquet rpm")
    digest = hashlib.sha256(package.read_bytes()).hexdigest()
    _tools(monkeypatch, ["pkexec", "dnf"])
    calls: list[str] = []

    class FakeProcess:
        pid = 4321
        returncode = 0

        def poll(self):
            return None

        def communicate(self, timeout=None):
            calls.append("timeout" if timeout is not None else "wait")
            if timeout is not None:
                raise subprocess.TimeoutExpired("commande", timeout)
            return ("", "")

        def kill(self):
            calls.append("kill")
            raise PermissionError("processus root")

    monkeypatch.setattr(pkg.subprocess, "Popen", lambda *_a, **_k: FakeProcess())

    def refuse_killpg(_pid, _sig):
        calls.append("killpg")
        raise PermissionError("processus root")

    monkeypatch.setattr(pkg.os, "killpg", refuse_killpg)
    pkg.install_system_package(package, InstallKind.RPM,
                               expected_size=package.stat().st_size,
                               expected_sha256=digest)
    assert calls == ["timeout", "killpg", "kill", "timeout", "wait"]


def test_timeout_waits_after_a_second_expired_communicate(monkeypatch, tmp_path):
    package = tmp_path / "Azimut-0.3.0-linux-x86_64.rpm"
    package.write_bytes(b"paquet rpm")
    digest = hashlib.sha256(package.read_bytes()).hexdigest()
    _tools(monkeypatch, ["pkexec", "dnf"])
    calls: list[str] = []

    class FakeProcess:
        pid = 4321
        returncode = 0

        def poll(self):
            return None

        def communicate(self, timeout=None):
            calls.append("timeout" if timeout is not None else "wait")
            if timeout is not None:
                raise subprocess.TimeoutExpired("commande", timeout)
            return ("", "")

        def kill(self):
            calls.append("kill")
            raise PermissionError("processus root")

    monkeypatch.setattr(pkg.subprocess, "Popen", lambda *_a, **_k: FakeProcess())

    def refuse_killpg(_pid, _sig):
        calls.append("killpg")
        raise PermissionError("processus root")

    monkeypatch.setattr(pkg.os, "killpg", refuse_killpg)
    pkg.install_system_package(package, InstallKind.RPM,
                               expected_size=package.stat().st_size,
                               expected_sha256=digest)
    assert calls == ["timeout", "killpg", "kill", "timeout", "wait"]


def test_installed_package_version_queries_dpkg_and_rpm(monkeypatch):
    _tools(monkeypatch, ["dpkg-query", "rpm"])
    seen: list[list[str]] = []

    def runner(command, **_kwargs):
        seen.append(list(command))
        version = "0.3.0" if command[0].endswith("dpkg-query") else "0.3.0-1"
        return SimpleNamespace(returncode=0, stdout=version + "\n", stderr="")

    assert pkg.installed_package_version(InstallKind.DEB, runner=runner) == "0.3.0"
    assert pkg.installed_package_version(InstallKind.RPM, runner=runner) == "0.3.0-1"
    assert seen[0][1:3] == ["-W", "-f=${Version}\n"]
    assert seen[1][1:4] == ["-q", "--qf", "%{VERSION}-%{RELEASE}\n"]
    assert pkg.installed_package_version(InstallKind.APPIMAGE, runner=runner) is None
    assert pkg.installed_package_version(InstallKind.DEB, "../azimut", runner=runner) is None
    failed = lambda command, **_kwargs: SimpleNamespace(returncode=1, stdout="", stderr="")
    assert pkg.installed_package_version(InstallKind.RPM, runner=failed) is None


def test_zypper_informational_codes_count_as_success(monkeypatch, tmp_path):
    package = tmp_path / "Azimut-0.3.0-linux-x86_64.rpm"
    package.write_bytes(b"paquet rpm")
    digest = hashlib.sha256(package.read_bytes()).hexdigest()
    _tools(monkeypatch, ["pkexec", "zypper"])
    for code in (102, 103, 106):
        pkg.install_system_package(
            package, InstallKind.RPM, expected_size=package.stat().st_size,
            expected_sha256=digest,
            runner=lambda *_a, _c=code, **_k: SimpleNamespace(
                returncode=_c, stdout="", stderr=""))
        pkg.remove_system_package(
            InstallKind.RPM, "azimut",
            runner=lambda *_a, _c=code, **_k: SimpleNamespace(
                returncode=_c, stdout="", stderr=""))
    with pytest.raises(UpdateApplyError) as error:
        pkg.install_system_package(
            package, InstallKind.RPM, expected_size=package.stat().st_size,
            expected_sha256=digest,
            runner=lambda *_a, **_k: SimpleNamespace(
                returncode=104, stdout="", stderr=""))
    assert error.value.code == "apply_package_failed"
    _tools(monkeypatch, ["pkexec", "dnf"])
    with pytest.raises(UpdateApplyError) as error:
        pkg.install_system_package(
            package, InstallKind.RPM, expected_size=package.stat().st_size,
            expected_sha256=digest,
            runner=lambda *_a, **_k: SimpleNamespace(
                returncode=102, stdout="", stderr=""))
    assert error.value.code == "apply_package_failed"
