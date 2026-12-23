"""Vérifications natives des parcours de mise à jour macOS et Windows.

Ces tests ne s'exécutent que sur leur système cible. Ils utilisent les vrais outils du
système (hdiutil, codesign, ditto, système de fichiers et lanceur Windows) au lieu de
simuler les appels.
"""
from __future__ import annotations

import hashlib
import os
import plistlib
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest

from azimut.core.updates import apply as apply_mod
from azimut.core.updates.apply import (
    UpdateApplyError,
    apply_macos_dmg_update,
    apply_zip_update,
    swap_directory_transactionally,
    verify_macos_bundle,
)
from azimut.core.updates.service import read_update_outcome, write_update_outcome

REPO_ROOT = Path(__file__).resolve().parents[2]
MACOS = pytest.mark.skipif(
    sys.platform != "darwin"
    or not all(shutil.which(tool) for tool in ("clang", "codesign", "hdiutil", "ditto")),
    reason="outils natifs macOS indisponibles",
)
WINDOWS = pytest.mark.skipif(sys.platform != "win32", reason="réservé à Windows")


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_macos_bundle(bundle: Path, version: str, *, sign: bool = True) -> Path:
    contents = bundle / "Contents"
    executable = contents / "MacOS" / "Azimut"
    executable.parent.mkdir(parents=True, exist_ok=True)
    with open(contents / "Info.plist", "wb") as handle:
        plistlib.dump({
            "CFBundleIdentifier": "com.azimut.native-test",
            "CFBundleExecutable": "Azimut",
            "CFBundleShortVersionString": version,
        }, handle)
    source = bundle.parent / f"{bundle.name}-{version}.c"
    source.write_text(
        "#include <stdio.h>\n"
        "#include <string.h>\n"
        "int main(int argc, char **argv) {\n"
        "  if (argc > 1 && strcmp(argv[1], \"--version\") == 0) {\n"
        f"    puts(\"Azimut {version}\");\n"
        "    return 0;\n"
        "  }\n"
        "  if (argc > 2 && strcmp(argv[1], \"--selftest\") == 0) {\n"
        "    FILE *report = fopen(argv[2], \"w\");\n"
        "    if (!report) return 2;\n"
        "    fputs(\"{}\", report);\n"
        "    fclose(report);\n"
        "    return 0;\n"
        "  }\n"
        "  return 1;\n"
        "}\n",
        encoding="utf-8")
    subprocess.run(["clang", "-O0", "-o", str(executable), str(source)],
                   check=True, capture_output=True, text=True, timeout=120)
    if sign:
        subprocess.run(["codesign", "--force", "--deep", "--sign", "-", str(bundle)],
                       check=True, capture_output=True, text=True, timeout=60)
    return executable


def _create_dmg(source_app: Path, output: Path) -> Path:
    stage = output.parent / "dmg-stage"
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir()
    shutil.copytree(source_app, stage / source_app.name, symlinks=True)
    last = None
    for _attempt in range(3):
        if output.exists():
            output.unlink()
        result = subprocess.run(
            ["hdiutil", "create", "-volname", f"AzimutNative{os.getpid()}",
             "-srcfolder", str(stage), "-ov", "-format", "UDZO", str(output)],
            capture_output=True, text=True, timeout=180)
        if result.returncode == 0:
            shutil.rmtree(stage, ignore_errors=True)
            return output
        last = result
        time.sleep(1)
    shutil.rmtree(stage, ignore_errors=True)
    raise AssertionError(f"hdiutil create a échoué : {last.stderr or last.stdout}")


@MACOS
def test_native_macos_codesign_conditional_verification(tmp_path):
    bundle = tmp_path / "Azimut.app"
    _make_macos_bundle(bundle, "0.3.0")
    # Signature ad hoc : acceptée quand aucune équipe n'est exigée.
    verify_macos_bundle(bundle, expected_version="0.3.0")
    # Une équipe Developer ID exigée refuse une signature ad hoc.
    with pytest.raises(UpdateApplyError) as error:
        verify_macos_bundle(bundle, expected_version="0.3.0",
                            expected_team_id="0000000000")
    assert error.value.code == "apply_signature_invalid"
    with pytest.raises(UpdateApplyError) as error:
        verify_macos_bundle(bundle, expected_version="0.3.1")
    assert error.value.code == "apply_version_mismatch"
    # Le bundle reste vérifiable strictement par l'outil système.
    subprocess.run(["codesign", "--verify", "--deep", "--strict", str(bundle)],
                   check=True, capture_output=True, text=True, timeout=60)


@MACOS
def test_native_macos_dmg_apply_replaces_bundle(tmp_path):
    install_root = tmp_path / "Applications" / "Azimut.app"
    old_executable = _make_macos_bundle(install_root, "0.2.1")
    source_app = tmp_path / "source" / "Azimut.app"
    _make_macos_bundle(source_app, "0.3.0")
    dmg = _create_dmg(source_app, tmp_path / "update-0.3.0.dmg")

    new_executable = apply_macos_dmg_update(
        dmg, old_executable, install_root,
        expected_size=dmg.stat().st_size, expected_sha256=_digest(dmg),
        expected_version="0.3.0")
    assert new_executable == install_root.resolve() / "Contents" / "MacOS" / "Azimut"
    assert new_executable.is_file() and os.access(new_executable, os.X_OK)
    result = subprocess.run([str(new_executable), "--version"],
                            capture_output=True, text=True, check=True, timeout=30)
    assert "Azimut 0.3.0" in result.stdout
    with open(install_root / "Contents" / "Info.plist", "rb") as handle:
        assert plistlib.load(handle)["CFBundleShortVersionString"] == "0.3.0"
    assert not list(install_root.parent.glob(".Azimut.app.bak-*"))
    verify_macos_bundle(install_root, expected_version="0.3.0")


@MACOS
def test_native_macos_dmg_rejects_unsigned_bundle_without_touching_old(tmp_path):
    install_root = tmp_path / "Applications" / "Azimut.app"
    old_executable = _make_macos_bundle(install_root, "0.2.1")
    source_app = tmp_path / "source" / "Azimut.app"
    _make_macos_bundle(source_app, "0.3.0", sign=False)
    dmg = _create_dmg(source_app, tmp_path / "update-unsigned.dmg")
    with pytest.raises(UpdateApplyError) as error:
        apply_macos_dmg_update(
            dmg, old_executable, install_root,
            expected_size=dmg.stat().st_size, expected_sha256=_digest(dmg),
            expected_version="0.3.0")
    assert error.value.code == "apply_signature_invalid"
    result = subprocess.run([str(old_executable), "--version"],
                            capture_output=True, text=True, check=True, timeout=30)
    assert "Azimut 0.2.1" in result.stdout
    with open(install_root / "Contents" / "Info.plist", "rb") as handle:
        assert plistlib.load(handle)["CFBundleShortVersionString"] == "0.2.1"


@MACOS
def test_native_macos_make_dmg_conditional_signing_and_notarization(tmp_path):
    root = tmp_path / "repo-root"
    (root / "packaging").mkdir(parents=True)
    (root / "azimut").mkdir()
    shutil.copy2(REPO_ROOT / "packaging" / "make_dmg.sh", root / "packaging" / "make_dmg.sh")
    shutil.copy2(REPO_ROOT / "packaging" / "print_version.py",
                 root / "packaging" / "print_version.py")
    (root / "azimut" / "__init__.py").write_text('__version__ = "0.3.0"\n',
                                                   encoding="utf-8")
    _make_macos_bundle(root / "dist" / "Azimut.app", "0.3.0", sign=False)

    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    log = tmp_path / "fake-tools.log"
    codesign = fakebin / "codesign"
    codesign.write_text(
        "#!/usr/bin/env python3\n"
        "import os, subprocess, sys\n"
        "args = sys.argv[1:]\n"
        "with open(os.environ['AZIMUT_FAKE_LOG'], 'a', encoding='utf-8') as handle:\n"
        "    handle.write('codesign ' + ' '.join(args) + '\\n')\n"
        "if '--sign' in args:\n"
        "    args[args.index('--sign') + 1] = '-'\n"
        "    args = [arg for arg in args if arg != '--timestamp']\n"
        "    while '--options' in args:\n"
        "        index = args.index('--options')\n"
        "        del args[index:index + 2]\n"
        "raise SystemExit(subprocess.run(['/usr/bin/codesign', *args]).returncode)\n",
        encoding="utf-8")
    codesign.chmod(0o755)
    xcrun = fakebin / "xcrun"
    xcrun.write_text(
        "#!/bin/sh\n"
        "printf 'xcrun %s\\n' \"$*\" >> \"$AZIMUT_FAKE_LOG\"\n"
        "exit 0\n", encoding="utf-8")
    xcrun.chmod(0o755)

    env = os.environ.copy()
    env["PATH"] = f"{fakebin}{os.pathsep}{env.get('PATH', '')}"
    env["AZIMUT_FAKE_LOG"] = str(log)
    env["AZIMUT_MACOS_SIGN_IDENTITY"] = "Test Developer ID"
    env["AZIMUT_MACOS_NOTARY_PROFILE"] = "test-notary-profile"
    result = subprocess.run(["bash", str(root / "packaging" / "make_dmg.sh")],
                            cwd=root, env=env, capture_output=True, text=True, timeout=300)
    assert result.returncode == 0, result.stdout + result.stderr
    dmgs = list((root / "release").glob("Azimut-0.3.0-macos-*.dmg"))
    assert len(dmgs) == 1 and dmgs[0].stat().st_size > 0
    assert (root / "selftest-dmg.json").is_file()
    calls = log.read_text(encoding="utf-8")
    assert "--options runtime --timestamp --sign Test Developer ID" in calls
    assert "xcrun notarytool submit" in calls
    assert "xcrun stapler staple" in calls


def _windows_portable_zip(path: Path, *, executable_bytes: bytes) -> None:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr("Azimut/Azimut.exe", executable_bytes)
        bundle.writestr("Azimut/LISEZMOI.txt", b"lisez-moi Windows")


def _compile_windows_exe(directory: Path, version: str, *, exit_code: int = 0,
                         to_stderr: bool = False) -> Path:
    """Compile un vrai PE Windows qui affiche son numéro de version pour --version."""
    windir = Path(os.environ.get("WINDIR", r"C:\Windows"))
    csc = None
    for framework in ("Framework64", "Framework"):
        candidate = windir / "Microsoft.NET" / framework / "v4.0.30319" / "csc.exe"
        if candidate.is_file():
            csc = str(candidate)
            break
    csc = csc or shutil.which("csc.exe") or shutil.which("csc")
    assert csc is not None, "csc.exe (.NET Framework) introuvable sur ce runner Windows"
    directory.mkdir(parents=True, exist_ok=True)
    source = directory / f"azimut-{version}.cs"
    writer = "Console.Error.WriteLine" if to_stderr else "Console.WriteLine"
    source.write_text(
        "using System;\n"
        "internal static class Program {\n"
        "    private static int Main(string[] args) {\n"
        "        if (args.Length > 0 && args[0] == \"--version\") {\n"
        f"            {writer}(\"Azimut {version}\");\n"
        f"            return {exit_code};\n"
        "        }\n"
        "        return 1;\n"
        "    }\n"
        "}\n",
        encoding="utf-8")
    executable = directory / "Azimut.exe"
    result = subprocess.run(
        [csc, "/nologo", "/target:exe", f"/out:{executable}", str(source)],
        capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    assert executable.is_file()
    return executable


@pytest.fixture(scope="session")
def windows_exe_builder(tmp_path_factory):
    built: dict[tuple[str, int, bool], Path] = {}

    def build(version: str, *, exit_code: int = 0, to_stderr: bool = False) -> Path:
        key = (version, exit_code, to_stderr)
        if key not in built:
            built[key] = _compile_windows_exe(
                tmp_path_factory.mktemp(f"exe-{version}-{exit_code}-{int(to_stderr)}"),
                version, exit_code=exit_code, to_stderr=to_stderr)
        return built[key]

    return build


@WINDOWS
def test_native_windows_real_executable_version_check_and_rejection(
        tmp_path, windows_exe_builder):
    executable = windows_exe_builder("0.3.0")
    probe = subprocess.run([str(executable), "--version"],
                           capture_output=True, text=True, timeout=30)
    assert probe.returncode == 0
    assert "0.3.0" in probe.stdout.split()
    apply_mod._check_executable_version(executable, "0.3.0")
    with pytest.raises(UpdateApplyError) as error:
        apply_mod._check_executable_version(executable, "0.4.0")
    assert error.value.code == "apply_version_mismatch"
    assert apply_mod._version_matches(executable, "0.3.0") is True
    assert apply_mod._version_matches(executable, "0.4.0") is False
    stderr_executable = windows_exe_builder("0.3.0", to_stderr=True)
    apply_mod._check_executable_version(stderr_executable, "0.3.0")
    failing_executable = windows_exe_builder("0.3.0", exit_code=1)
    with pytest.raises(UpdateApplyError) as error:
        apply_mod._check_executable_version(failing_executable, "0.3.0")
    assert error.value.code == "apply_version_mismatch"
    assert apply_mod._version_matches(failing_executable, "0.3.0") is False

    install_root = tmp_path / "Azimut"
    install_root.mkdir()
    target = install_root / "Azimut.exe"
    old_bytes = windows_exe_builder("0.2.1").read_bytes()
    target.write_bytes(old_bytes)
    archive = tmp_path / "Azimut-0.3.0-windows-x64-portable.zip"
    _windows_portable_zip(archive, executable_bytes=executable.read_bytes())
    with pytest.raises(UpdateApplyError) as error:
        apply_zip_update(
            archive, target, install_root,
            expected_size=archive.stat().st_size, expected_sha256=_digest(archive),
            expected_version="0.4.0")
    assert error.value.code == "apply_version_mismatch"
    assert target.read_bytes() == old_bytes
    old_probe = subprocess.run([str(target), "--version"],
                               capture_output=True, text=True, timeout=30)
    assert old_probe.returncode == 0 and "0.2.1" in old_probe.stdout.split()
    assert not list(tmp_path.glob(".Azimut.bak-*"))


@WINDOWS
def test_native_windows_portable_zip_apply_replaces_directory(tmp_path, windows_exe_builder):
    new_bytes = windows_exe_builder("0.3.0").read_bytes()
    old_bytes = windows_exe_builder("0.2.1").read_bytes()
    install_root = tmp_path / "Azimut"
    install_root.mkdir()
    old_executable = install_root / "Azimut.exe"
    old_executable.write_bytes(old_bytes)
    (install_root / "LISEZMOI.txt").write_text("ancien", encoding="utf-8")
    archive = tmp_path / "Azimut-0.3.0-windows-x64-portable.zip"
    _windows_portable_zip(archive, executable_bytes=new_bytes)
    new_executable = apply_zip_update(
        archive, old_executable, install_root,
        expected_size=archive.stat().st_size, expected_sha256=_digest(archive),
        expected_version="0.3.0")
    assert new_executable == install_root.resolve() / "Azimut.exe"
    assert new_executable.read_bytes() == new_bytes
    probe = subprocess.run([str(new_executable), "--version"],
                           capture_output=True, text=True, timeout=30)
    assert probe.returncode == 0 and "0.3.0" in probe.stdout.split()
    assert (install_root / "LISEZMOI.txt").read_text(encoding="utf-8") == "lisez-moi Windows"
    assert not list(tmp_path.glob(".Azimut.bak-*"))


@WINDOWS
def test_native_windows_swap_directory_rolls_back(tmp_path):
    target = tmp_path / "Azimut"
    target.mkdir()
    (target / "marqueur.txt").write_text("ancien", encoding="utf-8")
    staged = tmp_path / ".staged"
    staged.mkdir()
    (staged / "marqueur.txt").write_text("nouveau", encoding="utf-8")
    with pytest.raises(UpdateApplyError) as error:
        swap_directory_transactionally(staged, target, verify=lambda _root: False)
    assert error.value.code == "apply_verify_failed"
    assert (target / "marqueur.txt").read_text(encoding="utf-8") == "ancien"
    assert not list(tmp_path.glob(".Azimut.bak-*"))


@WINDOWS
def test_native_windows_portable_cli_helper_and_outcome(tmp_path, monkeypatch, windows_exe_builder):
    from azimut.launcher import cli

    new_bytes = windows_exe_builder("0.3.0").read_bytes()
    cache = tmp_path / "cache"
    archive = cache / "0.3.0" / "Azimut-0.3.0-windows-x64-portable.zip"
    archive.parent.mkdir(parents=True)
    _windows_portable_zip(archive, executable_bytes=new_bytes)
    install_root = tmp_path / "Azimut"
    install_root.mkdir()
    target = install_root / "Azimut.exe"
    target.write_bytes(windows_exe_builder("0.2.1").read_bytes())
    size = archive.stat().st_size
    digest = _digest(archive)
    monkeypatch.setattr("azimut.core.paths.update_cache_dir", lambda: cache)
    monkeypatch.setattr(cli, "_wait_for_process_exit", lambda _pid: None)
    write_update_outcome(cache, "0.3.0", "started")
    launched: list[str] = []
    monkeypatch.setattr(os, "startfile", lambda path: launched.append(path), raising=False)
    code = cli.main([
        "--apply-portable-update", str(archive), str(os.getpid()), str(size), digest,
        "0.3.0", str(target), str(install_root),
    ])
    assert code == 0
    assert target.read_bytes() == new_bytes
    probe = subprocess.run([str(target), "--version"],
                           capture_output=True, text=True, timeout=30)
    assert probe.returncode == 0 and "0.3.0" in probe.stdout.split()
    assert launched == [str(target.resolve())]
    outcome = read_update_outcome(cache)
    assert outcome is not None and outcome["status"] == "done"
    assert outcome["version"] == "0.3.0"


@WINDOWS
def test_native_windows_inno_signing_directive_is_scoped():
    script = (REPO_ROOT / "packaging" / "azimut.iss").read_text(encoding="utf-8")
    lines = script.splitlines()
    start = lines.index("#ifdef AppSignTool")
    end = lines.index("#endif", start + 1)
    block = "\n".join(lines[start + 1:end])
    outside = "\n".join(lines[:start] + lines[end + 1:])
    assert "SignTool=azimut" in block
    assert "SignedUninstaller=yes" in block
    assert "SignTool=azimut" not in outside
    assert "SignedUninstaller=yes" not in outside


@WINDOWS
def test_native_windows_inno_builds_real_script_unsigned_and_signed(tmp_path):
    iscc = shutil.which("ISCC")
    if iscc is None:
        candidates = [
            Path(os.environ.get("ProgramFiles(x86)", "")) / "Inno Setup 6" / "ISCC.exe",
            Path(os.environ.get("ProgramFiles", "")) / "Inno Setup 6" / "ISCC.exe",
        ]
        iscc = next((str(path) for path in candidates if path.is_file()), None)
    if iscc is None:
        pytest.skip("Inno Setup n'est pas installé sur ce runner")
    powershell = shutil.which("powershell.exe") or shutil.which("powershell")
    if powershell is None:
        pytest.skip("PowerShell n'est pas disponible sur ce runner")

    project_dir = tmp_path / "packaging"
    payload_dir = tmp_path / "dist" / "Azimut"
    project_dir.mkdir(parents=True)
    payload_dir.mkdir(parents=True)
    shutil.copy2(REPO_ROOT / "packaging" / "azimut.iss", project_dir / "azimut.iss")
    shutil.copy2(REPO_ROOT / "packaging" / "azimut.ico", project_dir / "azimut.ico")
    shutil.copy2(REPO_ROOT / "LICENSE", tmp_path / "LICENSE")     # page de licence (..\LICENSE)
    (payload_dir / "Azimut.exe").write_bytes(b"MZ" + b"\x00" * 1024)
    project = project_dir / "azimut.iss"
    output = tmp_path / "release" / "Azimut-0.3.0-windows-x64-setup.exe"

    unsigned = subprocess.run(
        [iscc, "/DAppVersion=0.3.0", str(project)],
        cwd=tmp_path, capture_output=True, text=True, timeout=120)
    assert unsigned.returncode == 0, unsigned.stdout + unsigned.stderr
    assert output.is_file() and output.stat().st_size > 0
    unsigned_bytes = output.read_bytes()

    pfx = tmp_path / "test-signing.pfx"
    make_cert = tmp_path / "make-cert.ps1"
    pfx_text = str(pfx).replace("'", "''")
    make_cert.write_text(
        "$ErrorActionPreference = 'Stop'\n"
        "$rsa = [System.Security.Cryptography.RSA]::Create(2048)\n"
        "$req = [System.Security.Cryptography.X509Certificates.CertificateRequest]::new("
        "'CN=Azimut Native Test', $rsa, "
        "[System.Security.Cryptography.HashAlgorithmName]::SHA256, "
        "[System.Security.Cryptography.RSASignaturePadding]::Pkcs1)\n"
        "$oids = [System.Security.Cryptography.OidCollection]::new()\n"
        "$oids.Add([System.Security.Cryptography.Oid]::new('1.3.6.1.5.5.7.3.3')) | Out-Null\n"
        "$req.CertificateExtensions.Add("
        "[System.Security.Cryptography.X509Certificates.X509EnhancedKeyUsageExtension]::new("
        "$oids, $false))\n"
        "$req.CertificateExtensions.Add("
        "[System.Security.Cryptography.X509Certificates.X509KeyUsageExtension]::new("
        "[System.Security.Cryptography.X509Certificates.X509KeyUsageFlags]::DigitalSignature, $true))\n"
        "$cert = $req.CreateSelfSigned([DateTimeOffset]::UtcNow.AddDays(-1), "
        "[DateTimeOffset]::UtcNow.AddDays(2))\n"
        f"[System.IO.File]::WriteAllBytes('{pfx_text}', "
        "$cert.Export([System.Security.Cryptography.X509Certificates.X509ContentType]::Pfx, "
        "'azimut-test'))\n",
        encoding="utf-8")
    cert_result = subprocess.run(
        [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(make_cert)],
        capture_output=True, text=True, timeout=60)
    assert cert_result.returncode == 0, cert_result.stdout + cert_result.stderr
    assert pfx.is_file()

    signtool = shutil.which("signtool.exe") or shutil.which("signtool")
    if signtool is None:
        kits = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) \
            / "Windows Kits" / "10" / "bin"
        for pattern in ("*/x64/signtool.exe", "*/x86/signtool.exe"):
            matches = sorted(kits.glob(pattern), reverse=True)
            if matches:
                signtool = str(matches[0])
                break
    if signtool is None:
        pytest.skip("signtool.exe n'est pas disponible sur ce runner")
    sign_command = f'$q{signtool}$q sign /fd sha256 /f $q{pfx}$q /p azimut-test $f'
    signed = subprocess.run(
        [iscc, "/DAppVersion=0.3.0", "/DAppSignTool=1",
         f"/Sazimut={sign_command}", str(project)],
        cwd=tmp_path, capture_output=True, text=True, timeout=180)
    assert signed.returncode == 0, signed.stdout + signed.stderr
    signed_bytes = output.read_bytes()
    assert signed_bytes != unsigned_bytes
    assert len(signed_bytes) > len(unsigned_bytes)

    # Même script, cible ARM64 : l'installeur ARM64 porte son propre nom et n'écrase pas le x64.
    arm_output = tmp_path / "release" / "Azimut-0.3.0-windows-arm64-setup.exe"
    arm = subprocess.run(
        [iscc, "/DAppVersion=0.3.0", "/DAzimutArm64=1", str(project)],
        cwd=tmp_path, capture_output=True, text=True, timeout=120)
    assert arm.returncode == 0, arm.stdout + arm.stderr
    assert arm_output.is_file() and arm_output.stat().st_size > 0
    assert output.read_bytes() == signed_bytes
