"""Tests : métadonnées AppStream d'Azimut embarquées dans tous les paquets Linux."""
from __future__ import annotations

import shutil
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
METAINFO = ROOT / "packaging" / "org.azimut.suite.metainfo.xml"


def test_metainfo_describes_azimut_desktop_app():
    root = ET.parse(METAINFO).getroot()
    assert root.tag == "component"
    assert root.attrib.get("type") == "desktop-application"
    assert root.findtext("id") == "org.azimut.suite"
    assert root.findtext("name") == "Azimut"
    assert root.findtext("pkgname") == "azimut"
    assert root.findtext("metadata_license") == "CC0-1.0"
    assert root.findtext("project_license") == "GPL-3.0-or-later"
    assert root.findtext("summary")
    assert root.findtext("developer/name")
    assert root.find("description/p") is not None
    launchable = root.find("launchable")
    assert launchable is not None
    assert launchable.attrib.get("type") == "desktop-id"
    assert launchable.text == "azimut.desktop"
    binaries = {node.text for node in root.findall("provides/binary")}
    assert binaries == {"Azimut", "azimut"}


def test_descriptions_follow_the_recommended_module_order():
    """La description AppStream et celle des paquets citent les modules dans l'ordre conseillé."""
    expected_fr = "Dedup, Takeout, Convert, Scope, Rename et Tags"
    expected_en = "Dedup, Takeout, Convert, Scope, Rename and Tags"
    root = ET.parse(METAINFO).getroot()
    paragraphs = root.findall("description/p")
    xml_lang = "{http://www.w3.org/XML/1998/namespace}lang"
    french = next(p.text or "" for p in paragraphs if xml_lang not in p.attrib)
    english = next(p.text or "" for p in paragraphs if p.attrib.get(xml_lang) == "en")
    assert expected_fr in french
    assert expected_en in english
    for script in ("make_deb.sh", "make_rpm.sh"):
        text = (ROOT / "packaging" / script).read_text(encoding="utf-8")
        assert expected_fr in text, script


def test_linux_packages_install_appstream_metadata():
    for script in ("make_rpm.sh", "make_deb.sh", "make_tarball.sh", "make_appimage.sh"):
        text = (ROOT / "packaging" / script).read_text(encoding="utf-8")
        assert "org.azimut.suite.metainfo.xml" in text, script
        assert "/usr/share/metainfo" in text, script


def test_metainfo_is_valid_appstream():
    validator = shutil.which("appstreamcli")
    if validator is None:
        pytest.skip("appstreamcli absent sur cette machine")
    result = subprocess.run([validator, "validate", str(METAINFO)],
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
