"""Tests : génération du catalogue signé de fraîcheur."""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from azimut.core.updates import catalog as catalog_mod
from azimut.core.updates import manifest as manifest_mod
from azimut.core.updates.catalog import parse_catalog
from azimut.core.updates.manifest import REPOSITORY, UpdateError, key_id_for
from azimut.core.updates.service import LATEST_MANIFEST_URL

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "packaging" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


make_manifest = _load("make_update_manifest")
make_catalog = _load("make_update_catalog")
VERSION = "0.3.0"
REQUIRED = ("windows-x64-installer", "windows-x64-portable", "macos-arm64-dmg",
            "linux-x64-appimage", "linux-x64-deb", "linux-x64-rpm", "linux-x64-tar")
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def signed_manifest(tmp_path):
    release = tmp_path / "release"
    release.mkdir()
    for key in REQUIRED:
        suffix = make_manifest.ASSET_SUFFIXES[key]
        (release / f"Azimut-{VERSION}-{suffix}").write_bytes(f"payload-{key}".encode())
    data = make_manifest.build_manifest(release, VERSION,
                                        published_at="2026-12-06T12:00:00Z")
    manifest_path = release / "update.json"
    make_manifest.write_manifest(data, manifest_path)
    return manifest_path


def _sign(key: Ed25519PrivateKey, raw: bytes) -> bytes:
    public = base64.b64encode(key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode("ascii")
    return json.dumps({
        "key_id": key_id_for(public),
        "signature": base64.b64encode(key.sign(raw)).decode("ascii"),
    }).encode("utf-8")


def test_catalog_cli_writes_signed_fresh_catalog(signed_manifest, tmp_path, monkeypatch):
    output = signed_manifest.with_name("update-catalog.json")
    code = make_catalog.main([
        "--manifest", str(signed_manifest), "--output", str(output),
        "--generated-at", "2026-12-06T13:00:00+01:00",
    ])
    assert code == 0
    data = json.loads(output.read_text(encoding="utf-8"))
    assert data["schema"] == 1
    assert data["version"] == VERSION
    assert data["tag"] == f"v{VERSION}"
    assert data["repository"] == REPOSITORY
    assert data["manifest_url"] == LATEST_MANIFEST_URL
    assert data["generated_at"] == "2026-12-06T12:00:00Z"
    assert data["manifest_sha256"] == hashlib.sha256(signed_manifest.read_bytes()).hexdigest()

    key = Ed25519PrivateKey.generate()
    public = base64.b64encode(key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode("ascii")
    monkeypatch.setitem(manifest_mod.PUBLIC_KEYS, key_id_for(public), public)
    catalog = parse_catalog(output.read_bytes(), _sign(key, output.read_bytes()),
                            now=NOW, expected_manifest_url=LATEST_MANIFEST_URL)
    assert catalog.version == VERSION
    catalog_mod.verify_catalog_manifest(catalog, signed_manifest.read_bytes())


def test_catalog_cli_refuses_invalid_manifest_and_limits(signed_manifest, tmp_path, capsys):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"version": "0.3.0", "tag": "v0.3.1"}), encoding="utf-8")
    assert make_catalog.main(["--manifest", str(bad), "--output", str(tmp_path / "out.json")]) == 1
    assert "Erreur" in capsys.readouterr().err
    assert make_catalog.main([
        "--manifest", str(signed_manifest), "--output", str(tmp_path / "out.json"),
        "--max-age-seconds", "10",
    ]) == 1
    empty = tmp_path / "empty.json"
    empty.write_bytes(b"")
    assert make_catalog.main(["--manifest", str(empty), "--output", str(tmp_path / "out.json")]) == 1


def test_build_catalog_requires_exact_version_tag_and_manifest(signed_manifest):
    raw = signed_manifest.read_bytes()
    data = json.loads(raw.decode("utf-8"))
    valid = catalog_mod.build_catalog(raw, data, generated_at="2026-12-06T12:00:00Z",
                                      manifest_url=LATEST_MANIFEST_URL)
    assert valid["manifest_sha256"] == hashlib.sha256(raw).hexdigest()
    with pytest.raises(UpdateError):
        catalog_mod.build_catalog(raw, {**data, "tag": "v9.9.9"},
                                  generated_at="2026-12-06T12:00:00Z",
                                  manifest_url=LATEST_MANIFEST_URL)
    with pytest.raises(UpdateError):
        catalog_mod.build_catalog(raw, data, generated_at="2026-12-06T12:00:00Z",
                                  manifest_url=LATEST_MANIFEST_URL,
                                  max_age_seconds=90000)
