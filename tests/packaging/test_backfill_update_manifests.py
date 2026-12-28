"""Tests : complément des manifestes signés des anciennes releases."""
from __future__ import annotations

import base64
import hashlib
import importlib
import importlib.util
import sys
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str):
    module_name = f"_azimut_test_{name}"
    spec = importlib.util.spec_from_file_location(
        module_name, ROOT / "packaging" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclasses (Python ≤ 3.12) relit sys.modules[cls.__module__] pendant le décorateur.
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


backfill = _load("backfill_update_manifests")
manifest_mod = importlib.import_module("azimut.core.updates.manifest")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _public_b64(key: Ed25519PrivateKey) -> str:
    raw = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return base64.b64encode(raw).decode("ascii")


def _register_key(monkeypatch, key: Ed25519PrivateKey) -> str:
    public = _public_b64(key)
    identifier = backfill.sign.key_id(public)
    monkeypatch.setitem(manifest_mod.PUBLIC_KEYS, identifier, public)
    return identifier


@pytest.fixture
def key() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


def _files(version: str = "0.2.1") -> dict[str, bytes]:
    return {
        f"Azimut-{version}-linux-x86_64.rpm": b"rpm-payload",
        f"Azimut-{version}-linux-x86_64.deb": b"deb-payload",
        f"Azimut-{version}-linux-x86_64.AppImage": b"appimage-payload",
        f"Azimut-{version}-linux-x86_64.tar.gz": b"tar-payload",
        f"Azimut-{version}-windows-x64-setup.exe": b"setup-payload",
        f"Azimut-{version}-windows-x64-portable.zip": b"portable-payload",
        f"Azimut-{version}-macos-arm64.dmg": b"dmg-payload",
    }


def _build_release(tag: str, files: dict[str, bytes] | None = None, *,
                   release_id: int = 42, immutable: bool = False,
                   draft: bool = False,
                   published_at: object = "2026-11-24T02:07:51Z",
                   digest: bool = True, extra_assets: dict[str, bytes] | None = None,
                   omit_sums: bool = False) -> tuple[dict, dict[int, bytes]]:
    version = tag.removeprefix("v")
    all_files = dict(files if files is not None else _files(version))
    if not omit_sums and "SHA256SUMS.txt" not in all_files and all_files:
        all_files["SHA256SUMS.txt"] = "".join(
            f"{_sha256(data)}  {name}\n" for name, data in all_files.items()
        ).encode("utf-8")
    if extra_assets:
        all_files.update(extra_assets)
    assets: list[dict] = []
    blobs: dict[int, bytes] = {}
    for index, (name, data) in enumerate(all_files.items(), start=1):
        asset_id = release_id * 100 + index
        entry: dict[str, object] = {
            "id": asset_id, "name": name, "size": len(data),
        }
        if digest:
            entry["digest"] = "sha256:" + _sha256(data)
        assets.append(entry)
        blobs[asset_id] = data
    release = {
        "id": release_id,
        "tag_name": tag,
        "draft": draft,
        "immutable": immutable,
        "published_at": published_at,
        "assets": assets,
    }
    return release, blobs


class FakeGitHubClient:
    def __init__(self, releases: list[dict], blobs: dict[int, bytes]) -> None:
        self.releases = releases
        self.blobs = blobs
        self.uploads: list[tuple[int, str, bytes]] = []

    def list_releases(self) -> list[dict]:
        return self.releases

    def asset_bytes(self, asset: dict, limit: int) -> bytes:
        data = self.blobs[asset["id"]]
        if len(data) > limit:
            raise AssertionError("limite dépassée")
        return data

    def upload_asset(self, release_id: int, name: str, data: bytes) -> dict:
        self.uploads.append((release_id, name, data))
        return {"name": name, "digest": "sha256:" + _sha256(data)}


def _fake_client(*built: tuple[dict, dict[int, bytes]]) -> FakeGitHubClient:
    blobs: dict[int, bytes] = {}
    for _release, items in built:
        blobs.update(items)
    return FakeGitHubClient([release for release, _items in built], blobs)


def test_parse_checksums_reads_sha256sum_and_rejects_duplicates():
    digest = "a" * 64
    assert backfill.parse_checksums(
        f"{digest}  Azimut-0.2.0-linux-x86_64.rpm\r\n"
        f"{digest} *Azimut-0.2.0-linux-x86_64.deb\n".encode()
    ) == {
        "Azimut-0.2.0-linux-x86_64.rpm": digest,
        "Azimut-0.2.0-linux-x86_64.deb": digest,
    }
    with pytest.raises(backfill.BackfillError, match="illisible"):
        backfill.parse_checksums(b"pas une somme\n")
    with pytest.raises(backfill.BackfillError, match="vide"):
        backfill.parse_checksums(b"\n")
    with pytest.raises(backfill.BackfillError, match="deux empreintes"):
        backfill.parse_checksums(
            f"{digest}  fichier\n{'b' * 64}  fichier\n".encode())
    with pytest.raises(backfill.BackfillError, match="illisible"):
        backfill.parse_checksums(b"\xff")


def test_backfill_prepares_and_writes_a_signed_manifest(tmp_path, key, monkeypatch):
    _register_key(monkeypatch, key)
    release, blobs = _build_release("v0.2.1")
    client = _fake_client((release, blobs))
    lines: list[str] = []

    code = backfill.backfill(
        ["v0.2.1"], client=client, keys=[key], output_dir=tmp_path, out=lines.append)

    assert code == 0
    folder = tmp_path / "v0.2.1"
    manifest_bytes = (folder / "update.json").read_bytes()
    signature_bytes = (folder / "update.json.sig").read_bytes()
    manifest = manifest_mod.parse_manifest(manifest_bytes, signature_bytes)
    assert manifest.version_text == "0.2.1"
    assert manifest.tag == "v0.2.1"
    assert manifest.published_at == "2026-11-24T02:07:51Z"
    assert manifest.notes_url == manifest_mod.NOTES_URL_PREFIX + "v0.2.1"
    files = _files("0.2.1")
    assert manifest.assets["linux-x64-rpm"].name == "Azimut-0.2.1-linux-x86_64.rpm"
    assert manifest.assets["linux-x64-rpm"].size == len(files["Azimut-0.2.1-linux-x86_64.rpm"])
    assert manifest.assets["linux-x64-rpm"].sha256 == _sha256(files["Azimut-0.2.1-linux-x86_64.rpm"])
    assert set(manifest.assets) == {
        "linux-x64-rpm", "linux-x64-deb", "linux-x64-appimage", "linux-x64-tar",
        "windows-x64-installer", "windows-x64-portable", "macos-arm64-dmg",
    }
    assert "SHA256SUMS.txt" not in manifest_bytes.decode("utf-8")
    assert any("fichiers écrits" in line for line in lines)
    assert any("[simulation]" in line for line in lines)
    assert client.uploads == []


def test_backfill_publishes_signature_before_manifest(key, monkeypatch):
    _register_key(monkeypatch, key)
    release, blobs = _build_release("v0.2.1", release_id=77)
    client = _fake_client((release, blobs))
    lines: list[str] = []

    assert backfill.backfill(
        ["v0.2.1"], client=client, keys=[key], publish=True, out=lines.append) == 0

    assert [(release_id, name) for release_id, name, _data in client.uploads] == [
        (77, "update.json.sig"), (77, "update.json"),
    ]
    uploaded_sig = client.uploads[0][2]
    uploaded_manifest = client.uploads[1][2]
    assert manifest_mod.parse_manifest(uploaded_manifest, uploaded_sig).version_text == "0.2.1"
    assert any("publié" in line for line in lines)


def test_backfill_uses_github_digest_when_checksums_file_is_absent(key, monkeypatch):
    _register_key(monkeypatch, key)
    release, blobs = _build_release("v0.2.0", omit_sums=True)
    client = _fake_client((release, blobs))

    assert backfill.backfill(
        ["v0.2.0"], client=client, keys=[key], output_dir=None, out=lambda _line: None) == 0

    # Aucun fichier n'est écrit ni publié sans --output-dir ni --publish.
    assert client.uploads == []


def test_backfill_skips_valid_existing_manifest_releases(key, monkeypatch):
    _register_key(monkeypatch, key)
    release, blobs = _build_release("v0.4.1")
    prepared = backfill._prepare_release(_fake_client((release, blobs)), release, [key], None)
    assert prepared is not None
    signed_release, signed_blobs = _build_release("v0.4.1", extra_assets={
        "update.json": prepared.manifest_bytes,
        "update.json.sig": prepared.signature_bytes,
    })
    client = _fake_client((signed_release, signed_blobs))
    lines: list[str] = []

    assert backfill.backfill(
        [], client=client, keys=[key], out=lines.append) == 0

    assert lines == [
        "v0.4.1 : manifeste déjà présent et valide, ignoré.",
        "Aucune release à compléter.",
    ]
    assert client.uploads == []


def test_backfill_rejects_an_invalid_existing_manifest(key, monkeypatch):
    _register_key(monkeypatch, key)
    release, blobs = _build_release(
        "v0.4.1", extra_assets={"update.json": b"{}", "update.json.sig": b"{}"})
    with pytest.raises(backfill.BackfillError, match="manifeste existant refusé"):
        backfill.backfill(
            ["v0.4.1"], client=_fake_client((release, blobs)), keys=[key],
            out=lambda _line: None)


def test_backfill_reuses_a_matching_partial_signature(key, monkeypatch):
    _register_key(monkeypatch, key)
    base, base_blobs = _build_release("v0.2.1")
    prepared = backfill._prepare_release(
        _fake_client((base, base_blobs)), base, [key], None)
    assert prepared is not None
    release, blobs = _build_release(
        "v0.2.1", extra_assets={"update.json.sig": prepared.signature_bytes})
    client = _fake_client((release, blobs))

    assert backfill.backfill(
        ["v0.2.1"], client=client, keys=[key], publish=True,
        out=lambda _line: None) == 0
    assert [(release_id, name) for release_id, name, _data in client.uploads] == [
        (42, "update.json"),
    ]
    assert manifest_mod.parse_manifest(
        client.uploads[0][2], prepared.signature_bytes).version_text == "0.2.1"


def test_backfill_refuses_a_mismatched_partial_signature(key, monkeypatch):
    _register_key(monkeypatch, key)
    release, blobs = _build_release(
        "v0.2.1", extra_assets={"update.json.sig": b"{\"signature\": \"fausse\"}"})
    with pytest.raises(backfill.BackfillError, match="ne correspond pas"):
        backfill.backfill(
            ["v0.2.1"], client=_fake_client((release, blobs)), keys=[key],
            out=lambda _line: None)


def test_backfill_refuses_immutable_release_and_partial_manifest(key, monkeypatch):
    immutable, immutable_blobs = _build_release("v0.3.0", immutable=True)
    with pytest.raises(backfill.BackfillError, match="immuable"):
        backfill.backfill(
            ["v0.3.0"], client=_fake_client((immutable, immutable_blobs)),
            keys=[key], out=lambda _line: None)

    partial, partial_blobs = _build_release(
        "v0.2.1", extra_assets={"update.json": b"{}"})
    with pytest.raises(backfill.BackfillError, match="update.json.sig"):
        backfill.backfill(
            ["v0.2.1"], client=_fake_client((partial, partial_blobs)),
            keys=[key], out=lambda _line: None)


def test_backfill_rejects_checksum_mismatch_and_missing_digest(key, monkeypatch):
    _register_key(monkeypatch, key)
    release, blobs = _build_release("v0.2.1")
    rpm = _files("0.2.1")["Azimut-0.2.1-linux-x86_64.rpm"]
    old_line = f"{_sha256(rpm)}  Azimut-0.2.1-linux-x86_64.rpm".encode()
    new_line = f"{'0' * 64}  Azimut-0.2.1-linux-x86_64.rpm".encode()
    for asset in release["assets"]:
        if asset["name"] == "SHA256SUMS.txt":
            assert old_line in blobs[asset["id"]]
            blobs[asset["id"]] = blobs[asset["id"]].replace(old_line, new_line)
    with pytest.raises(backfill.BackfillError, match="diffèrent"):
        backfill.backfill(
            ["v0.2.1"], client=_fake_client((release, blobs)),
            keys=[key], out=lambda _line: None)

    no_digest, no_digest_blobs = _build_release(
        "v0.2.1", digest=False, omit_sums=True)
    with pytest.raises(backfill.BackfillError, match="aucune empreinte"):
        backfill.backfill(
            ["v0.2.1"], client=_fake_client((no_digest, no_digest_blobs)),
            keys=[key], out=lambda _line: None)


def test_backfill_ignores_drafts_and_reports_unknown_tags(key, monkeypatch):
    _register_key(monkeypatch, key)
    published, published_blobs = _build_release("v0.2.0", release_id=1)
    draft, draft_blobs = _build_release("v0.9.9", release_id=2, draft=True)
    client = _fake_client((published, published_blobs), (draft, draft_blobs))
    lines: list[str] = []

    assert backfill.backfill(
        [], client=client, keys=[key], out=lines.append) == 0
    assert lines == [
        "[simulation] v0.2.0 : manifeste prêt (7 fichier(s), publication non demandée)."]

    with pytest.raises(backfill.BackfillError, match="introuvable"):
        backfill.backfill(
            ["v0.9.9"], client=client, keys=[key], out=lambda _line: None)
    with pytest.raises(backfill.BackfillError, match="Aucune release publiée"):
        backfill.backfill(
            [], client=_fake_client(), keys=[key], out=lambda _line: None)


def test_backfill_checks_the_expected_primary_key(key, monkeypatch):
    release, blobs = _build_release("v0.2.1")
    with pytest.raises(backfill.BackfillError, match="clé attendue"):
        backfill.backfill(
            ["v0.2.1"], client=_fake_client((release, blobs)), keys=[key],
            expected_key_id="0" * 16, out=lambda _line: None)


def test_cli_uses_the_environment_key_and_simulates_by_default(
        tmp_path, key, monkeypatch):
    release, blobs = _build_release("v0.2.0")
    client = _fake_client((release, blobs))
    seed = key.private_bytes(
        serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
        serialization.NoEncryption())
    monkeypatch.setenv("AZIMUT_UPDATE_SIGNING_KEY",
                       base64.b64encode(seed).decode("ascii"))
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    seen: dict[str, object] = {}

    def factory(repository: str, *, token: str | None = None):
        seen["repository"] = repository
        seen["token"] = token
        return client

    monkeypatch.setattr(backfill, "GitHubClient", factory)
    identifier = _register_key(monkeypatch, key)
    output = tmp_path / "manifests"

    assert backfill.main([
        "--key-id", identifier, "--output-dir", str(output), "v0.2.0",
    ]) == 0
    assert seen == {"repository": manifest_mod.REPOSITORY, "token": None}
    assert (output / "v0.2.0" / "update.json").is_file()
    assert client.uploads == []


def test_cli_refuses_to_run_without_any_signing_key(monkeypatch, capsys):
    monkeypatch.delenv("AZIMUT_UPDATE_SIGNING_KEY", raising=False)
    assert backfill.main(["v0.2.0"]) == 1
    assert "Secret AZIMUT_UPDATE_SIGNING_KEY absent" in capsys.readouterr().err


def test_redirect_handler_strips_authorization_cross_origin_and_refuses_http():
    import urllib.error
    import urllib.request

    request = urllib.request.Request(
        "https://api.github.com/repos/x", headers={"Authorization": "Bearer secret"})
    handler = backfill._SafeRedirectHandler()
    same = handler.redirect_request(
        request, None, 302, "Found", {}, "https://api.github.com/other")
    assert same.get_header("Authorization") == "Bearer secret"
    other = handler.redirect_request(
        request, None, 302, "Found", {}, "https://uploads.github.com/asset")
    assert other.get_header("Authorization") is None
    with pytest.raises(urllib.error.HTTPError):
        handler.redirect_request(
            request, None, 302, "Found", {}, "http://api.github.com/insecure")
