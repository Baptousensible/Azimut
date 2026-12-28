"""Tests : génération et signature du manifeste de release."""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import os
import stat
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "packaging" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


make = _load("make_update_manifest")
sign = _load("sign_update_manifest")
keys = _load("update_signing_key")
VERSION = "0.3.0"
REQUIRED = ("windows-x64-installer", "windows-x64-portable", "macos-arm64-dmg",
            "linux-x64-appimage", "linux-x64-deb", "linux-x64-rpm", "linux-x64-tar")


def _register_key(monkeypatch, key: Ed25519PrivateKey) -> None:
    public = sign.public_b64(key)
    monkeypatch.setitem(sign.PUBLIC_KEYS, sign.key_id(public), public)


@pytest.fixture
def release_dir(tmp_path):
    for key in REQUIRED:
        suffix = make.ASSET_SUFFIXES[key]
        (tmp_path / f"Azimut-{VERSION}-{suffix}").write_bytes(f"payload-{key}".encode())
    return tmp_path


def test_build_manifest_hashes_every_required_asset(release_dir):
    data = make.build_manifest(release_dir, VERSION)
    assert data["version"] == VERSION
    assert data["tag"] == f"v{VERSION}"
    assert data["notes_url"].endswith(f"/tag/v{VERSION}")
    assert set(data["assets"]) == set(REQUIRED)
    for key in REQUIRED:
        asset = data["assets"][key]
        path = release_dir / asset["name"]
        assert asset["size"] == path.stat().st_size
        assert asset["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()


def test_optional_macos_x64_is_accepted_when_present(release_dir):
    path = release_dir / f"Azimut-{VERSION}-macos-x64.dmg"
    path.write_bytes(b"payload-macos-x64-dmg")
    data = make.build_manifest(release_dir, VERSION)
    assert data["assets"]["macos-x64-dmg"]["name"] == path.name


def test_optional_windows_arm64_is_accepted_when_present(release_dir):
    for suffix in ("windows-arm64-setup.exe", "windows-arm64-portable.zip"):
        (release_dir / f"Azimut-{VERSION}-{suffix}").write_bytes(b"payload-arm64")
    data = make.build_manifest(release_dir, VERSION)
    assert data["assets"]["windows-arm64-installer"]["name"] == f"Azimut-{VERSION}-windows-arm64-setup.exe"
    assert data["assets"]["windows-arm64-portable"]["name"] == f"Azimut-{VERSION}-windows-arm64-portable.zip"
    # Absents, ils ne bloquent pas la release (job ARM64 optionnel).
    for suffix in ("windows-arm64-setup.exe", "windows-arm64-portable.zip"):
        (release_dir / f"Azimut-{VERSION}-{suffix}").unlink()
    assert make.build_manifest(release_dir, VERSION)["assets"].keys() == set(REQUIRED)


def test_missing_required_asset_fails(release_dir):
    (release_dir / f"Azimut-{VERSION}-linux-x86_64.rpm").unlink()
    with pytest.raises(make.ManifestBuildError, match="linux-x64-rpm"):
        make.build_manifest(release_dir, VERSION)


def test_allow_missing_is_only_for_local_tests(release_dir):
    (release_dir / f"Azimut-{VERSION}-linux-x86_64.rpm").unlink()
    data = make.build_manifest(release_dir, VERSION, require_all=False)
    assert "linux-x64-rpm" not in data["assets"]


def test_write_manifest_is_stable_json(release_dir, tmp_path):
    data = make.build_manifest(release_dir, VERSION, published_at="2026-12-06T12:00:00Z")
    output = tmp_path / "update.json"
    make.write_manifest(data, output)
    parsed = json.loads(output.read_text(encoding="utf-8"))
    assert parsed["published_at"] == "2026-12-06T12:00:00Z"
    assert output.read_text(encoding="utf-8").endswith("\n")


def test_signing_key_is_private_from_its_creation(tmp_path):
    if os.name != "posix":
        pytest.skip("modes POSIX")
    path = tmp_path / "secrets" / "update-signing.key"
    key = keys.write_key(path, force=False)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert keys.public_key_b64(keys.load_private(path)) == keys.public_key_b64(key)
    assert [entry.name for entry in path.parent.iterdir()] == ["update-signing.key"]


def test_sign_manifest_produces_a_verifiable_detached_signature(release_dir, monkeypatch):
    data = make.build_manifest(release_dir, VERSION)
    raw = json.dumps(data, sort_keys=True).encode()
    key = Ed25519PrivateKey.generate()
    _register_key(monkeypatch, key)
    payload = sign.sign_manifest(raw, key)
    public = base64.b64decode(sign.public_b64(key))
    Ed25519PublicKey.from_public_bytes(public).verify(
        base64.b64decode(payload["signature"]), raw)
    assert payload["key_id"] == sign.key_id(sign.public_b64(key))


def test_sign_manifest_refuses_a_different_expected_key_id(monkeypatch):
    key = Ed25519PrivateKey.generate()
    _register_key(monkeypatch, key)
    with pytest.raises(sign.SigningError):
        sign.sign_manifest(b"{}", key, expected_key_id="0000000000000000")


def test_env_secret_accepts_base64_seed(monkeypatch):
    key = Ed25519PrivateKey.generate()
    seed = key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                             serialization.NoEncryption())
    monkeypatch.setenv("AZIMUT_TEST_UPDATE_KEY", base64.b64encode(seed).decode())
    loaded = sign.load_private_from_env("AZIMUT_TEST_UPDATE_KEY")
    assert sign.public_b64(loaded) == sign.public_b64(key)


def test_env_secret_absent_is_an_error(monkeypatch):
    monkeypatch.delenv("AZIMUT_TEST_UPDATE_KEY", raising=False)
    with pytest.raises(sign.SigningError):
        sign.load_private_from_env("AZIMUT_TEST_UPDATE_KEY")


def test_build_manifest_requires_and_normalizes_the_publication_date(release_dir):
    with pytest.raises(make.ManifestBuildError, match="publication"):
        make.build_manifest(release_dir, VERSION, published_at="pas-une-date")
    data = make.build_manifest(release_dir, VERSION, published_at="2026-12-06T13:00:00+01:00")
    assert data["published_at"] == "2026-12-06T12:00:00Z"


def test_min_client_cannot_exceed_the_release_version(release_dir):
    with pytest.raises(make.ManifestBuildError, match="minimale"):
        make.build_manifest(release_dir, VERSION, min_client="0.4.0")
    data = make.build_manifest(release_dir, VERSION, min_client=VERSION)
    assert data["min_client"] == VERSION


def test_sign_manifest_many_keeps_the_legacy_fields_for_old_clients(release_dir, monkeypatch):
    raw = json.dumps(make.build_manifest(release_dir, VERSION), sort_keys=True).encode()
    old_key = Ed25519PrivateKey.generate()
    new_key = Ed25519PrivateKey.generate()
    _register_key(monkeypatch, old_key)
    _register_key(monkeypatch, new_key)
    payload = sign.sign_manifest_many(raw, [old_key, new_key])
    # Les clients ≤ 0.3.3 ne lisent que key_id/signature à la racine.
    assert payload["key_id"] == sign.key_id(sign.public_b64(old_key))
    Ed25519PublicKey.from_public_bytes(base64.b64decode(sign.public_b64(old_key))).verify(
        base64.b64decode(payload["signature"]), raw)
    assert "signatures" in payload
    assert [entry["key_id"] for entry in payload["signatures"]] == [
        sign.key_id(sign.public_b64(new_key))]
    for entry, key in zip(payload["signatures"], (new_key,), strict=True):
        Ed25519PublicKey.from_public_bytes(base64.b64decode(sign.public_b64(key))).verify(
            base64.b64decode(entry["signature"]), raw)


def test_sign_manifest_many_requires_a_known_key_id_and_unique_keys(monkeypatch):
    raw = b"{}"
    primary = Ed25519PrivateKey.generate()
    other = Ed25519PrivateKey.generate()
    _register_key(monkeypatch, primary)
    _register_key(monkeypatch, other)
    with pytest.raises(sign.SigningError):
        sign.sign_manifest_many(raw, [primary, other], expected_key_id="0000000000000000")
    # Le garde-fou accepte la clé primaire même si elle est en second (rotation).
    payload = sign.sign_manifest_many(
        raw, [primary, other], expected_key_id=sign.key_id(sign.public_b64(other)))
    assert payload["key_id"] == sign.key_id(sign.public_b64(primary))
    with pytest.raises(sign.SigningError):
        sign.sign_manifest_many(raw, [primary, primary])
    with pytest.raises(sign.SigningError):
        sign.sign_manifest_many(raw, [])


def test_cli_signs_with_two_environment_keys(tmp_path, monkeypatch):
    manifest = tmp_path / "update.json"
    manifest.write_bytes(b'{"schema": 1}')
    output = tmp_path / "update.json.sig"
    first = Ed25519PrivateKey.generate()
    second = Ed25519PrivateKey.generate()
    _register_key(monkeypatch, first)
    _register_key(monkeypatch, second)
    for name, key in (("AZIMUT_PRIMARY", first), ("AZIMUT_PREVIOUS", second)):
        seed = key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                                 serialization.NoEncryption())
        monkeypatch.setenv(name, base64.b64encode(seed).decode("ascii"))
    assert sign.main(["--manifest", str(manifest), "--output", str(output),
                      "--key-env", "AZIMUT_PRIMARY", "--key-env", "AZIMUT_PREVIOUS"]) == 0
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["key_id"] == sign.key_id(sign.public_b64(first))
    assert [entry["key_id"] for entry in payload["signatures"]] == [
        sign.key_id(sign.public_b64(second))]


def test_cli_refuses_a_key_that_clients_do_not_know(tmp_path, monkeypatch, capsys):
    manifest = tmp_path / "update.json"
    manifest.write_bytes(b'{"schema": 1}')
    output = tmp_path / "update.json.sig"
    key = Ed25519PrivateKey.generate()
    seed = key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                             serialization.NoEncryption())
    monkeypatch.setenv("AZIMUT_UNKNOWN_KEY", base64.b64encode(seed).decode("ascii"))
    assert sign.main(["--manifest", str(manifest), "--output", str(output),
                      "--key-env", "AZIMUT_UNKNOWN_KEY"]) == 1
    assert "keys.py" in capsys.readouterr().err
    assert not output.exists()


def test_build_manifest_refuses_an_asset_above_the_client_limit(release_dir, monkeypatch):
    monkeypatch.setattr(make, "MAX_ASSET_BYTES", 4)
    with pytest.raises(make.ManifestBuildError, match="trop volumineux"):
        make.build_manifest(release_dir, VERSION)
