"""Tests : génération du catalogue signé de fraîcheur."""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import subprocess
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


def test_feed_publication_check_uses_the_legacy_client_limit_and_requires_atom():
    check_feed = _load("check_releases_feed")
    assert check_feed.LEGACY_MAX_FEED_BYTES == 512 * 1024
    feed = b'<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"></feed>'

    class Response:
        def __init__(self, data: bytes) -> None:
            self.data = data

        def read(self, amount: int) -> bytes:
            return self.data[:amount]

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            pass

    too_big = Response(feed + b" ")
    with pytest.raises(ValueError):
        check_feed.check_feed("https://example.invalid/feed", len(feed),
                              opener=lambda *_a, **_k: too_big)
    assert check_feed.check_feed(
        "https://example.invalid/feed", len(feed),
        opener=lambda *_a, **_k: Response(feed)) == feed
    with pytest.raises(ValueError):
        check_feed.check_feed(
            "https://example.invalid/feed", 1024,
            opener=lambda *_a, **_k: Response(b"<html></html>"))
    with pytest.raises(ValueError):
        check_feed.check_projected_feed(feed, b"x" * 10, len(feed) + 100)
    assert check_feed.check_projected_feed(feed, b"x" * 10, 100_000) == \
        len(feed) + 10 + check_feed.FEED_ENTRY_OVERHEAD


def test_publish_catalog_script_pushes_only_catalog_files_to_mutable_branch(tmp_path):
    publish = _load("publish_update_catalog")
    source = tmp_path / "release"
    source.mkdir()
    (source / "update-catalog.json").write_text('{"version":"0.3.0"}', encoding="utf-8")
    (source / "update-catalog.json.sig").write_bytes(b"signature")
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--quiet", "--bare", str(remote)], check=True)

    publish.publish_catalog(source, remote_url=str(remote))

    def show(name: str) -> bytes:
        return subprocess.run(
            ["git", "--git-dir", str(remote), "show",
             f"{publish.CATALOG_BRANCH}:{name}"],
            check=True, capture_output=True).stdout

    assert show("update-catalog.json") == b'{"version":"0.3.0"}'
    assert show("update-catalog.json.sig") == b"signature"
    listing = subprocess.run(
        ["git", "--git-dir", str(remote), "ls-tree", "--name-only",
         publish.CATALOG_BRANCH], check=True, capture_output=True, text=True).stdout.split()
    assert listing == ["update-catalog.json", "update-catalog.json.sig"]

    # Une nouvelle publication remplace la branche avec le même ensemble de fichiers.
    (source / "update-catalog.json").write_text('{"version":"0.4.0"}', encoding="utf-8")
    publish.publish_catalog(source, remote_url=str(remote))
    assert show("update-catalog.json") == b'{"version":"0.4.0"}'
    assert publish.github_remote("owner/repo", "token") == "https://github.com/owner/repo.git"
    with pytest.raises(ValueError):
        publish.github_remote("owner/repo", None)
    with pytest.raises(ValueError):
        publish.github_remote("owner/repo/extra", "token")


def test_catalog_signing_key_is_declared_and_release_key_stays_first():
    """La clé du catalogue est déclarée ; la clé historique reste en tête pour le backfill."""
    from azimut.core.updates import keys

    assert keys.CATALOG_SIGNING_KEY_ID in keys.PUBLIC_KEYS
    for identifier, public in keys.PUBLIC_KEYS.items():
        assert key_id_for(public) == identifier
    assert next(iter(keys.PUBLIC_KEYS)) == "dd676563a2dbf3d3"


def test_refresh_catalog_workflow_is_scheduled_and_uses_shared_publisher():
    workflow = (ROOT / ".github" / "workflows" / "refresh-update-catalog.yml").read_text(
        encoding="utf-8")
    assert "schedule:" in workflow and "*/12 * * *" in workflow
    assert "sign_update_manifest.py" in workflow
    assert "--key-id" in workflow
    assert "CATALOG_SIGNING_KEY_ID" in workflow
    assert "packaging/publish_update_catalog.py" in workflow
    assert "git push" not in workflow
    assert "AZIMUT_UPDATE_SIGNING_KEY" in workflow


def test_release_workflow_publishes_catalog_branch_and_guards_feed_size():
    workflow = (ROOT / ".github" / "workflows" / "build.yml").read_text(encoding="utf-8")
    assert workflow.count("--key-id dd676563a2dbf3d3") >= 2
    # En rotation, l'ancienne clé reste en tête des signatures pour les clients ≤ 0.3.3.
    assert workflow.index("--key-env AZIMUT_UPDATE_PREVIOUS_SIGNING_KEY") < \
        workflow.index("--key-env AZIMUT_UPDATE_SIGNING_KEY",
                       workflow.index("--key-env AZIMUT_UPDATE_PREVIOUS_SIGNING_KEY"))
    assert "--preflight-notes notes.md" in workflow
    assert "packaging/publish_update_catalog.py" in workflow
    assert workflow.index("gh release edit") < workflow.index("publish_update_catalog.py")
    assert "packaging/check_releases_feed.py" in workflow
    marker = "- name: Publier le catalogue sur la branche update-catalog-data"
    step = workflow[workflow.index(marker):workflow.index(marker) + 400]
    assert "if: ${{ !contains(github.ref_name, '-') }}" in step
