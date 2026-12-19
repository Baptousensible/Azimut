"""Livraison des icônes animées et de leur licence dans les paquets.

Les chemins sont vérifiés dans la configuration setuptools et dans le script PyInstaller :
un SVG ajouté au thème doit partir dans le wheel, la sdist et les distributions de bureau.
"""
from __future__ import annotations

import importlib.util
import shutil
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ANIMATED = ROOT / "azimut" / "resources" / "icons_animated"


def load_build_module():
    """Charge packaging/build.py sans dépendre du paquet PyPI « packaging »."""
    name = "azimut_packaging_build"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, ROOT / "packaging" / "build.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_animated_assets_are_declared_in_package_data():
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    setuptools = config["tool"]["setuptools"]
    patterns = setuptools["package-data"]["azimut"]

    assert setuptools["include-package-data"] is True
    assert "resources/icons_animated/*.svg" in patterns
    assert "resources/icons_animated/*.txt" in patterns
    assert "resources/icons_animated/*.md" in patterns
    assert setuptools["data-files"]["share/doc/azimut"] == [
        "README.md",
        "THIRD_PARTY_NOTICES.md",
        "LICENSE",
    ]


def test_project_metadata_declares_license_and_runtime_dependencies():
    """Publication : licence SPDX, README, URLs et mêmes dépendances que requirements.txt."""
    import re

    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = config["project"]
    assert project["license"] == "GPL-3.0-or-later"
    assert project["license-files"] == ["LICENSE"]
    assert project["readme"] == "README.md"
    assert {"Homepage", "Repository", "Issues", "Releases"} <= set(project["urls"])
    assert (ROOT / "LICENSE").read_text(encoding="utf-8").startswith(
        "                    GNU GENERAL PUBLIC LICENSE\n")
    assert "GNU General Public License" in (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    notices = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    assert "ébauche" not in notices.lower()
    assert "azimut._native" in notices and "Cargo.lock" in notices
    cargo = (ROOT / "native" / "azimut_core" / "Cargo.toml").read_text(encoding="utf-8")
    assert 'license = "GPL-3.0-or-later"' in cargo

    def name(spec: str) -> str:
        return re.split(r"[<>=!~;\s\[]", spec.strip(), maxsplit=1)[0].lower().replace("_", "-").replace(".", "-")

    required = set()
    for raw in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line and not line.startswith("-"):
            required.add(name(line))
    declared = {name(spec) for spec in project["dependencies"]}
    assert declared == required


def test_animated_sources_and_mit_license_are_present():
    svgs = sorted(ANIMATED.glob("*.svg"))
    assert len(svgs) == 33
    readme = (ANIMATED / "README.md").read_text(encoding="utf-8")
    assert "lucide-animated" in readme and "MIT" in readme
    license_text = (ANIMATED / "LICENSE-lucide-animated.txt").read_text(encoding="utf-8")
    assert license_text.startswith("MIT License")
    assert "pqoqubbw" in license_text
    assert "Permission is hereby granted" in license_text


def test_pyinstaller_spec_declares_animated_guard_and_notice():
    spec = (ROOT / "packaging" / "azimut.spec").read_text(encoding="utf-8")
    assert "ANIMATED_SVGS" in spec
    assert "LICENSE-lucide-animated.txt" in spec
    assert "THIRD_PARTY_NOTICES.md" in spec
    assert "LICENSE_FILE" in spec


def test_build_publishes_notice_at_distribution_root(tmp_path):
    module = load_build_module()
    output = tmp_path / "dist"
    output.mkdir()

    assert module.publish_notice(output)
    for name in (module.THIRD_PARTY_NOTICES, module.LICENSE):
        assert (output / name).read_text(encoding="utf-8") == (ROOT / name).read_text(encoding="utf-8")


def test_build_publishes_notice_in_macos_bundle_and_onefile_archive(tmp_path):
    module = load_build_module()
    bundle = tmp_path / "Azimut.app"
    bundle.mkdir()
    assert module.publish_notice(bundle)
    for name in (module.THIRD_PARTY_NOTICES, module.LICENSE):
        assert (bundle / "Contents" / "Resources" / name).read_text(encoding="utf-8") == (
            (ROOT / name).read_text(encoding="utf-8"))

    onefile = tmp_path / "onefile" / "Azimut"
    onefile.parent.mkdir()
    onefile.write_bytes(b"exe")
    assert module.publish_notice(onefile)
    for name in (module.THIRD_PARTY_NOTICES, module.LICENSE):
        assert (onefile.parent / name).read_text(encoding="utf-8") == (
            (ROOT / name).read_text(encoding="utf-8"))


def test_windows_and_linux_packages_declare_the_license_file():
    iss = (ROOT / "packaging" / "azimut.iss").read_text(encoding="utf-8")
    assert "\nLicenseFile=..\\LICENSE\n" in iss
    assert "#ifexist" not in iss
    for script in ("make_deb.sh", "make_rpm.sh", "make_tarball.sh", "make_appimage.sh"):
        text = (ROOT / "packaging" / script).read_text(encoding="utf-8")
        assert "LICENSE" in text, script
    deb = (ROOT / "packaging" / "make_deb.sh").read_text(encoding="utf-8")
    assert "License: GPL-3.0-or-later" in deb
    rpm = (ROOT / "packaging" / "make_rpm.sh").read_text(encoding="utf-8")
    assert "License:        GPL-3.0-or-later" in rpm


def _complete_distribution(module, tmp_path: Path) -> Path:
    output = tmp_path / "dist"
    shutil.copytree(module.ANIMATED_SOURCE, output / "azimut" / "resources" / "icons_animated")
    shutil.copytree(module.FONTS_SOURCE, output / "azimut" / "resources" / "fonts")
    (output / module.THIRD_PARTY_NOTICES).write_text("notices", encoding="utf-8")
    (output / module.LICENSE).write_text("licence", encoding="utf-8")
    return output


def test_build_checker_accepts_a_complete_distribution(tmp_path):
    module = load_build_module()
    output = _complete_distribution(module, tmp_path)

    assert module.check_packaged_assets(output)


def test_build_checker_rejects_a_distribution_without_animated_icons(tmp_path):
    module = load_build_module()
    output = tmp_path / "dist"
    output.mkdir()
    (output / module.THIRD_PARTY_NOTICES).write_text("notices", encoding="utf-8")
    (output / module.LICENSE).write_text("licence", encoding="utf-8")

    assert not module.check_packaged_assets(output)


def test_build_checker_rejects_a_distribution_without_license(tmp_path):
    module = load_build_module()
    output = _complete_distribution(module, tmp_path)
    (output / module.LICENSE).unlink()

    assert not module.check_packaged_assets(output)


def test_build_checker_rejects_a_distribution_without_fonts(tmp_path):
    module = load_build_module()
    output = _complete_distribution(module, tmp_path)
    shutil.rmtree(output / "azimut" / "resources" / "fonts")

    assert not module.check_packaged_assets(output)


def test_build_checker_rejects_a_distribution_with_a_missing_font_license(tmp_path):
    module = load_build_module()
    output = _complete_distribution(module, tmp_path)
    (output / "azimut" / "resources" / "fonts" / "OFL-NotoSans.txt").unlink()

    assert not module.check_packaged_assets(output)
