"""Tests : manifeste signé, vérification réseau, téléchargement et détection d'installation."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import ssl
import stat
import sys
import threading
import urllib.error
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from packaging.version import Version
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from azimut.core.updates import install as install_mod
from azimut.core.updates import manifest as manifest_mod
from azimut.core.updates import service as service_mod
from azimut.core.updates.install import (
    InstallKind,
    InstallTarget,
    asset_key_matches_kind,
    detect_install_target,
)
from azimut.core.updates.manifest import (
    MAX_MANIFEST_BYTES,
    Asset,
    Manifest,
    ManifestError,
    SignatureError,
    UpdateError,
    build_asset_url,
    key_id_for,
    parse_manifest,
)
from azimut.core.updates.service import (
    LATEST_MANIFEST_URL,
    RELEASES_API_URL,
    RELEASES_FEED_URL,
    CancelledError,
    DownloadError,
    ManualUpdateRequired,
    NetworkError,
    UpdateService,
    _network_error_text,
    is_allowed_url,
)

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
ASSET_BODY = b"azimut-update-payload" * 4096
ASSET_NAME = "Azimut-0.3.0-windows-x64-portable.zip"


def _public_b64(key: Ed25519PrivateKey) -> str:
    return base64.b64encode(key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode("ascii")


@pytest.fixture
def signing_key(monkeypatch):
    key = Ed25519PrivateKey.generate()
    public = _public_b64(key)
    monkeypatch.setitem(manifest_mod.PUBLIC_KEYS, key_id_for(public), public)
    return key


def _signature(key: Ed25519PrivateKey, raw: bytes, *, key_id: str | None = None) -> bytes:
    identifier = key_id or key_id_for(_public_b64(key))
    return json.dumps({
        "key_id": identifier,
        "signature": base64.b64encode(key.sign(raw)).decode("ascii"),
    }).encode("utf-8")


def _manifest_bytes(version: str = "0.3.0", *, size: int = len(ASSET_BODY),
                    digest: str | None = None, name: str | None = None,
                    min_client: str | None = None,
                    notes_url: str | None = None,
                    published_at: str | None = "2026-12-06T12:00:00Z") -> bytes:
    tag = f"v{version}"
    if name is None:
        name = f"Azimut-{version}-windows-x64-portable.zip"
    payload = {
        "schema": 1,
        "version": version,
        "tag": tag,
        "notes_url": notes_url or f"https://github.com/Baptousensible/Azimut/releases/tag/{tag}",
        "assets": {
            "windows-x64-portable": {
                "name": name,
                "size": size,
                "sha256": digest or hashlib.sha256(ASSET_BODY).hexdigest(),
            },
        },
    }
    if published_at is not None:
        payload["published_at"] = published_at
    if min_client is not None:
        payload["min_client"] = min_client
    return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")


def _signed(version: str = "0.3.0", key: Ed25519PrivateKey | None = None,
            **kwargs) -> tuple[bytes, bytes]:
    raw = _manifest_bytes(version, **kwargs)
    assert key is not None
    return raw, _signature(key, raw)


class FakeResponse:
    """Réponse HTTP minimale, avec le même contrat que urllib."""

    def __init__(self, body: bytes, url: str, *, status: int = 200,
                 headers: dict[str, str] | None = None) -> None:
        self._body = body
        self._url = url
        self._position = 0
        self.status = status
        self.headers = headers or {}

    def read(self, amount: int = -1) -> bytes:
        if amount is None or amount < 0:
            amount = len(self._body) - self._position
        chunk = self._body[self._position:self._position + amount]
        self._position += len(chunk)
        return chunk

    def geturl(self) -> str:
        return self._url

    def close(self) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


class Routes:
    """Ouvre des réponses par URL et enregistre les requêtes."""

    def __init__(self, routes: dict[str, object]) -> None:
        self.routes = routes
        self.requests: list[tuple[str, dict[str, str]]] = []

    def __call__(self, url: str, headers: dict[str, str], _timeout: float):
        self.requests.append((url, dict(headers)))
        value = self.routes.get(url)
        if value is None:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        if callable(value):
            return value(headers)
        return FakeResponse(value, url)  # type: ignore[arg-type]


def _service(tmp_prefs, tmp_path, opener, *, current: str = "0.2.1",
             target: InstallTarget | None = None, allow_loopback: bool = False,
             catalog_url: str = "") -> UpdateService:
    # Ces tests couvrent le manifeste seul ; le catalogue par défaut a ses propres tests
    # dans test_updates_hardening.py.
    return UpdateService(
        tmp_prefs,
        manifest_url="https://github.com/Baptousensible/Azimut/releases/latest/download/update.json",
        current_version=current,
        target=target or InstallTarget(InstallKind.PORTABLE, "windows-x64-portable"),
        cache_dir=tmp_path / "cache",
        opener=opener,
        allow_loopback=allow_loopback,
        now=lambda: NOW,
        catalog_url=catalog_url,
    )


# ── Manifeste et signature ────────────────────────────────────────────────
def test_parse_manifest_accepts_a_correctly_signed_manifest(signing_key):
    raw, signature = _signed(key=signing_key)
    manifest = parse_manifest(raw, signature)
    assert manifest.version_text == "0.3.0"
    assert str(manifest.version) == "0.3.0"
    assert manifest.tag == "v0.3.0"
    assert manifest.notes_url.endswith("/tag/v0.3.0")
    assert manifest.assets["windows-x64-portable"].size == len(ASSET_BODY)


def test_tampered_manifest_is_rejected(signing_key):
    raw, signature = _signed(key=signing_key)
    with pytest.raises(SignatureError):
        parse_manifest(raw.replace(b"0.3.0", b"0.3.1"), signature)


def test_a_nested_signature_is_refused_cleanly():
    # Le .sig n'est pas signé et vient du réseau : 4 Kio de « [ » ne doivent rien casser.
    nested = b"[" * 2000 + b"]" * 2000
    with pytest.raises(SignatureError):
        parse_manifest(_manifest_bytes(), nested)


def test_a_signature_parse_failure_is_reported_as_a_signature_error(monkeypatch):
    # SEC-110 : toute défaillance de json.loads sur le .sig, dont RecursionError, reste contrôlée.
    def recursive(*_args, **_kwargs):
        raise RecursionError("imbrication profonde")

    monkeypatch.setattr(manifest_mod.json, "loads", recursive)
    with pytest.raises(SignatureError):
        parse_manifest(_manifest_bytes(), b"{}")


def test_a_manifest_parse_failure_is_reported_as_a_manifest_error(signing_key, monkeypatch):
    # SEC-110 : la seconde analyse JSON du manifeste est couverte de la même façon.
    raw, signature = _signed(key=signing_key)
    real_loads = json.loads
    calls = {"count": 0}

    def guarded(data, *args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 2:  # 1 = .sig, 2 = manifeste
            raise RecursionError("imbrication profonde")
        return real_loads(data, *args, **kwargs)

    monkeypatch.setattr(manifest_mod.json, "loads", guarded)
    with pytest.raises(ManifestError):
        parse_manifest(raw, signature)


def test_signature_from_unknown_key_is_rejected(signing_key):
    raw = _manifest_bytes()
    signature = _signature(signing_key, raw, key_id="0000000000000000")
    with pytest.raises(SignatureError):
        parse_manifest(raw, signature)


def test_manifest_rejects_a_foreign_notes_url(signing_key):
    raw, signature = _signed(key=signing_key, notes_url="https://example.com/notes")
    with pytest.raises(UpdateError):
        parse_manifest(raw, signature)


def test_manifest_rejects_a_path_traversal_asset_name(signing_key):
    raw, signature = _signed(key=signing_key, name="../evil.zip")
    with pytest.raises(UpdateError):
        parse_manifest(raw, signature)


def test_manifest_rejects_an_invalid_hash(signing_key):
    raw, signature = _signed(key=signing_key, digest="0" * 63)
    with pytest.raises(UpdateError):
        parse_manifest(raw, signature)


def test_manifest_rejects_a_future_schema(signing_key):
    raw = _manifest_bytes().replace(b'"schema": 1', b'"schema": 2')
    signature = _signature(signing_key, raw)
    with pytest.raises(UpdateError):
        parse_manifest(raw, signature)


def test_manifest_rejects_a_tag_that_does_not_match_the_version(signing_key):
    raw = _manifest_bytes().replace(b'"tag": "v0.3.0"', b'"tag": "v0.3.1"')
    signature = _signature(signing_key, raw)
    with pytest.raises(UpdateError):
        parse_manifest(raw, signature)


def test_asset_url_is_rebuilt_and_cannot_be_arbitrary():
    assert build_asset_url("v0.3.0", "Azimut-file.zip") == (
        "https://github.com/Baptousensible/Azimut/releases/download/v0.3.0/Azimut-file.zip")
    with pytest.raises(UpdateError):
        build_asset_url("../../evil", "x.zip")
    with pytest.raises(UpdateError):
        build_asset_url("v0.3.0", "../x.zip")


def test_manifest_url_is_rebuilt_from_a_valid_tag():
    from azimut.core.updates.manifest import build_manifest_url

    assert build_manifest_url("v0.3.0") == (
        "https://github.com/Baptousensible/Azimut/releases/download/v0.3.0/update.json")
    with pytest.raises(UpdateError):
        build_manifest_url("../../evil")


# ── Politique d'URL ───────────────────────────────────────────────────────
@pytest.mark.parametrize("url,allowed", [
    ("https://github.com/Baptousensible/Azimut/releases/download/v1/x.zip", True),
    ("https://api.github.com/repos/Baptousensible/Azimut/releases", True),
    ("https://release-assets.githubusercontent.com/github-production-release-asset/1/x", True),
    ("https://objects.githubusercontent.com/x", True),
    ("https://github-production-release-asset-2e65be.s3.amazonaws.com/x", True),
    ("http://github.com/x", False),
    ("https://evil.example/x", False),
    ("https://github.com.evil.example/x", False),
    ("https://user:pass@github.com/x", False),
    ("https://github.com:8443/x", False),
])
def test_url_policy(url, allowed):
    assert is_allowed_url(url) is allowed


def test_network_error_text_names_the_real_cause():
    dns = urllib.error.URLError(socket.gaierror(-2, "Name or service not known"))
    assert "DNS" in _network_error_text(dns)
    certificate = urllib.error.URLError(
        ssl.SSLCertVerificationError(1, "certificate verify failed"))
    assert "certificat" in _network_error_text(certificate)
    assert "délai" in _network_error_text(urllib.error.URLError(TimeoutError()))
    refused = urllib.error.URLError(ConnectionRefusedError(61, "Connection refused"))
    assert "refusée" in _network_error_text(refused)


def test_ssl_context_loads_a_system_bundle_when_the_default_store_is_empty(monkeypatch,
                                                                          tmp_path):
    class FakeContext:
        def __init__(self) -> None:
            self.loaded: Path | None = None

        def cert_store_stats(self) -> dict[str, int]:
            return {"x509_ca": 1 if self.loaded is not None else 0}

        def load_verify_locations(self, cafile: str) -> None:
            self.loaded = Path(cafile)

    fake = FakeContext()
    bundle = tmp_path / "cert.pem"
    bundle.write_text("bundle", encoding="utf-8")
    monkeypatch.setattr(service_mod.ssl, "create_default_context", lambda: fake)
    monkeypatch.setattr(service_mod, "_CA_FALLBACKS", (bundle,))
    service_mod._ssl_context.cache_clear()
    try:
        assert service_mod._ssl_context() is fake
        assert fake.loaded == bundle
    finally:
        service_mod._ssl_context.cache_clear()


def test_ssl_context_keeps_the_default_store_when_it_has_authorities(monkeypatch):
    class FakeContext:
        def cert_store_stats(self) -> dict[str, int]:
            return {"x509_ca": 2}

        def load_verify_locations(self, cafile: str) -> None:
            raise AssertionError("aucun repli attendu")

    fake = FakeContext()
    monkeypatch.setattr(service_mod.ssl, "create_default_context", lambda: fake)
    service_mod._ssl_context.cache_clear()
    try:
        assert service_mod._ssl_context() is fake
    finally:
        service_mod._ssl_context.cache_clear()


def test_loopback_is_allowed_only_when_explicitly_enabled():
    assert not is_allowed_url("http://127.0.0.1:8765/update.json")
    assert is_allowed_url("http://127.0.0.1:8765/update.json", allow_loopback=True)
    assert not is_allowed_url("http://10.0.0.1:8765/update.json", allow_loopback=True)
    # La barrière de sécurité doit rester totale même avec un port malformé.
    for malformed in ("https://github.com:abc/x", "https://github.com:99999/x",
                      "https://github.com:0/x"):
        assert is_allowed_url(malformed) is False


# ── Vérification ──────────────────────────────────────────────────────────
def _routes_for(raw: bytes, signature: bytes, body: bytes = ASSET_BODY,
                version: str = "0.3.0", name: str = ASSET_NAME) -> Routes:
    return Routes({
        LATEST_MANIFEST_URL: raw,
        LATEST_MANIFEST_URL + ".sig": signature,
        build_asset_url(f"v{version}", name): body,
    })


def test_check_finds_a_new_version_and_builds_the_download_url(tmp_prefs, tmp_path, signing_key):
    raw, signature = _signed(key=signing_key)
    routes = _routes_for(raw, signature)
    result = _service(tmp_prefs, tmp_path, routes).check(manual=True)
    assert result is not None
    assert result.asset is not None and result.asset.name == ASSET_NAME
    assert result.url == build_asset_url("v0.3.0", ASSET_NAME)
    assert tmp_prefs.get("updates.last_check") == NOW.isoformat()
    assert [url for url, _headers in routes.requests] == [
        LATEST_MANIFEST_URL, LATEST_MANIFEST_URL + ".sig"]


def test_check_returns_none_when_up_to_date_and_records_the_check(tmp_prefs, tmp_path, signing_key):
    raw, signature = _signed(version="0.2.1", key=signing_key)
    routes = _routes_for(raw, signature, version="0.2.1")
    assert _service(tmp_prefs, tmp_path, routes).check(manual=False) is None
    assert tmp_prefs.get("updates.last_check") == NOW.isoformat()
    assert tmp_prefs.get("updates.highest_seen") == "0.2.1"
    assert tmp_prefs.get("updates.highest_published_at") == "2026-12-06T12:00:00Z"


def test_automatic_check_respects_opt_out_and_the_24_hour_delay(tmp_prefs, tmp_path, signing_key):
    raw, signature = _signed(key=signing_key)
    routes = _routes_for(raw, signature)
    service = _service(tmp_prefs, tmp_path, routes)
    tmp_prefs.set("updates.check", False)
    assert service.check(manual=False) is None
    assert routes.requests == []
    tmp_prefs.set("updates.check", True)
    tmp_prefs.set("updates.last_check", (NOW - timedelta(hours=23)).isoformat())
    assert service.check(manual=False) is None
    assert routes.requests == []
    tmp_prefs.set("updates.last_check", (NOW - timedelta(hours=25)).isoformat())
    assert service.check(manual=False) is not None


def test_manual_check_ignores_the_delay(tmp_prefs, tmp_path, signing_key):
    raw, signature = _signed(key=signing_key)
    routes = _routes_for(raw, signature)
    tmp_prefs.set("updates.last_check", NOW.isoformat())
    assert _service(tmp_prefs, tmp_path, routes).check(manual=True) is not None


def test_skipped_version_is_hidden_automatically_but_not_manually(tmp_prefs, tmp_path, signing_key):
    raw, signature = _signed(key=signing_key)
    routes = _routes_for(raw, signature)
    service = _service(tmp_prefs, tmp_path, routes)
    tmp_prefs.set("updates.skipped_version", "0.3.0")
    assert service.check(manual=False) is None
    assert service.check(manual=True) is not None


def test_a_version_older_than_the_high_water_mark_is_not_replayed(tmp_prefs, tmp_path, signing_key):
    raw, signature = _signed(version="0.3.0", key=signing_key)
    routes = _routes_for(raw, signature)
    tmp_prefs.set("updates.highest_seen", "0.4.0")
    assert _service(tmp_prefs, tmp_path, routes).check(manual=True) is None


def test_first_legitimate_check_pins_published_at_then_rejects_older_replay(
        tmp_prefs, tmp_path, signing_key):
    assert tmp_prefs.get("updates.highest_published_at") in ("", None)
    raw, signature = _signed(version="0.3.0", key=signing_key)
    routes = _routes_for(raw, signature)
    assert _service(tmp_prefs, tmp_path, routes).check(manual=True) is not None
    assert tmp_prefs.get("updates.highest_seen") == "0.3.0"
    assert tmp_prefs.get("updates.highest_published_at") == "2026-12-06T12:00:00Z"

    replay_raw, replay_signature = _signed(
        version="0.3.0", published_at="2026-12-05T12:00:00Z", key=signing_key)
    replay_routes = _routes_for(replay_raw, replay_signature)
    assert _service(tmp_prefs, tmp_path, replay_routes).check(manual=True) is None


def test_first_contact_accepts_the_first_signed_manifest_without_local_reference(
        tmp_prefs, tmp_path, signing_key):
    """Limite documentée : un profil vierge n'a aucun repère avant son premier contrôle."""
    raw, signature = _signed(
        version="0.3.0", published_at="2026-12-01T00:00:00Z", key=signing_key)
    routes = _routes_for(raw, signature)
    assert _service(tmp_prefs, tmp_path, routes).check(manual=True) is not None
    assert tmp_prefs.get("updates.highest_published_at") == "2026-12-01T00:00:00Z"


def test_an_older_published_at_is_ignored_even_with_a_higher_version(tmp_prefs, tmp_path,
                                                                  signing_key):
    tmp_prefs.set("updates.highest_published_at", "2026-12-06T12:00:00Z")
    raw, signature = _signed(
        version="0.3.1", published_at="2026-12-05T23:59:59Z", key=signing_key)
    routes = _routes_for(raw, signature, version="0.3.1")
    assert _service(tmp_prefs, tmp_path, routes).check(manual=True) is None
    assert tmp_prefs.get("updates.highest_seen") in ("", None)


def test_published_at_comparison_normalizes_timezones(tmp_prefs, tmp_path, signing_key):
    tmp_prefs.set("updates.highest_published_at", "2026-12-06T12:00:00Z")
    raw, signature = _signed(
        version="0.3.1", published_at="2026-12-06T13:00:00+01:00", key=signing_key)
    routes = _routes_for(raw, signature, version="0.3.1")
    assert _service(tmp_prefs, tmp_path, routes).check(manual=True) is not None
    assert tmp_prefs.get("updates.highest_published_at") == "2026-12-06T12:00:00Z"


def test_a_future_published_at_is_ignored_and_not_stored(tmp_prefs, tmp_path, signing_key):
    raw, signature = _signed(
        version="0.3.0", published_at="2026-12-08T12:00:00Z", key=signing_key)
    routes = _routes_for(raw, signature)
    assert _service(tmp_prefs, tmp_path, routes).check(manual=True) is None
    assert tmp_prefs.get("updates.highest_published_at") in ("", None)


def test_a_slightly_future_published_at_is_clamped_to_local_time(tmp_prefs, tmp_path,
                                                                 signing_key):
    raw, signature = _signed(
        version="0.3.0", published_at="2026-12-06T14:00:00Z", key=signing_key)
    routes = _routes_for(raw, signature)
    assert _service(tmp_prefs, tmp_path, routes).check(manual=True) is not None
    assert tmp_prefs.get("updates.highest_published_at") == "2026-12-06T12:00:00Z"


def test_a_corrupted_stored_published_at_fails_closed_and_is_repaired(tmp_prefs, tmp_path,
                                                                      signing_key):
    tmp_prefs.set("updates.highest_published_at", "date-invalide")
    raw, signature = _signed(version="0.3.0", key=signing_key)
    routes = _routes_for(raw, signature)
    service = _service(tmp_prefs, tmp_path, routes)
    assert service.check(manual=True) is None
    assert tmp_prefs.get("updates.highest_published_at") == "2026-12-06T12:00:00Z"
    assert service.check(manual=True) is not None


def test_skipped_version_still_pins_version_and_publication_date(tmp_prefs, tmp_path,
                                                               signing_key):
    tmp_prefs.set("updates.skipped_version", "0.3.0")
    raw, signature = _signed(version="0.3.0", key=signing_key)
    routes = _routes_for(raw, signature)
    assert _service(tmp_prefs, tmp_path, routes).check(manual=False) is None
    assert tmp_prefs.get("updates.highest_seen") == "0.3.0"
    assert tmp_prefs.get("updates.highest_published_at") == "2026-12-06T12:00:00Z"


@pytest.mark.parametrize("published_at", [None, "", "pas-une-date", "2026-13-40T99:00:00Z"])
def test_manifest_requires_a_valid_publication_date(signing_key, published_at):
    raw, signature = _signed(version="0.3.0", published_at=published_at, key=signing_key)
    with pytest.raises(ManifestError) as caught:
        parse_manifest(raw, signature)
    assert caught.value.code == "manifest_published_invalid"


def test_a_too_old_client_is_asked_to_update_manually(tmp_prefs, tmp_path, signing_key):
    raw, signature = _signed(key=signing_key, min_client="0.3.0")
    routes = _routes_for(raw, signature)
    with pytest.raises(ManualUpdateRequired) as caught:
        _service(tmp_prefs, tmp_path, routes).check(manual=True)
    assert caught.value.manifest.version_text == "0.3.0"


def test_a_missing_asset_still_returns_the_release_for_manual_download(tmp_prefs, tmp_path, signing_key):
    raw, signature = _signed(key=signing_key)
    routes = _routes_for(raw, signature)
    target = InstallTarget(InstallKind.DMG, "macos-arm64-dmg")
    result = _service(tmp_prefs, tmp_path, routes, target=target).check(manual=True)
    assert result is not None and result.asset is None and result.url is None


def test_store_builds_do_not_check_or_download(tmp_prefs, tmp_path, signing_key):
    raw, signature = _signed(key=signing_key)
    routes = _routes_for(raw, signature)
    target = InstallTarget(InstallKind.STORE, None)
    assert _service(tmp_prefs, tmp_path, routes, target=target).check(manual=False) is None
    assert routes.requests == []
    assert tmp_prefs.get("updates.last_check") == NOW.isoformat()


def test_check_retries_once_when_the_first_signature_is_stale(tmp_prefs, tmp_path, signing_key):
    raw, signature = _signed(key=signing_key)
    calls = {"count": 0}

    def signature_route(_headers):
        calls["count"] += 1
        return FakeResponse(signature if calls["count"] > 1 else b'{"key_id":"bad"}',
                            LATEST_MANIFEST_URL + ".sig")

    routes = Routes({
        LATEST_MANIFEST_URL: raw,
        LATEST_MANIFEST_URL + ".sig": signature_route,
    })
    assert _service(tmp_prefs, tmp_path, routes).check(manual=True) is not None
    assert calls["count"] == 2


def test_check_rejects_an_oversized_manifest(tmp_prefs, tmp_path, signing_key):
    raw = b"x" * (MAX_MANIFEST_BYTES + 1)
    signature = _signature(signing_key, raw)
    routes = Routes({LATEST_MANIFEST_URL: raw, LATEST_MANIFEST_URL + ".sig": signature})
    with pytest.raises(UpdateError):
        _service(tmp_prefs, tmp_path, routes).check(manual=True)


def test_check_reports_a_network_failure(tmp_prefs, tmp_path):
    class Offline:
        def __call__(self, url, headers, timeout):
            raise urllib.error.URLError("offline")

    with pytest.raises(NetworkError):
        _service(tmp_prefs, tmp_path, Offline()).check(manual=True)


# ── Téléchargement ────────────────────────────────────────────────────────
def _download_service(tmp_prefs, tmp_path, signing_key, body=ASSET_BODY,
                      digest: str | None = None) -> tuple[UpdateService, object]:
    raw, signature = _signed(key=signing_key, digest=digest)
    routes = _routes_for(raw, signature, body=body)
    service = _service(tmp_prefs, tmp_path, routes)
    result = service.check(manual=True)
    assert result is not None
    return service, result


def test_download_verifies_sha256_and_writes_atomically(tmp_prefs, tmp_path, signing_key):
    service, result = _download_service(tmp_prefs, tmp_path, signing_key)
    progress: list[tuple[int, int]] = []
    path = service.download(result, progress=lambda done, total: progress.append((done, total)))
    assert path.read_bytes() == ASSET_BODY
    assert not path.with_name(path.name + ".part").exists()
    assert progress[-1] == (len(ASSET_BODY), len(ASSET_BODY))


def test_download_prunes_old_versions_but_keeps_an_unfinished_download(tmp_prefs, tmp_path,
                                                                        signing_key):
    service, result = _download_service(tmp_prefs, tmp_path, signing_key)
    cache = service._cache_root  # noqa: SLF001 - contrat de rangement du cache
    old = cache / "0.2.0"
    old.mkdir(parents=True)
    old_file = old / "Azimut-0.2.0-old.zip"
    old_file.write_bytes(b"old")
    old_time = time.time() - 8 * 24 * 3600
    os.utime(old_file, (old_time, old_time))
    partial = cache / "0.1.0"
    partial.mkdir(parents=True)
    (partial / "Azimut-0.1.0-old.zip.part").write_bytes(b"partial")
    foreign = cache / "notes.txt"
    foreign.write_text("à conserver", encoding="utf-8")

    service.download(result)

    assert not old.exists()
    assert partial.is_dir()
    assert foreign.read_text(encoding="utf-8") == "à conserver"


def test_version_lock_wait_is_cancellable(tmp_prefs, tmp_path, signing_key):
    if sys.platform == "win32":
        pytest.skip("flock POSIX")
    import fcntl

    service, result = _download_service(tmp_prefs, tmp_path, signing_key)
    lock_path = service._cache_root / f".{result.manifest.version_text}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    cancel = threading.Event()
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            service.download(result, cancel=cancel)
        except BaseException as exc:  # noqa: BLE001 - le test inspecte l'exception du fil
            errors.append(exc)

    thread = threading.Thread(target=worker)
    try:
        thread.start()
        threading.Timer(0.3, cancel.set).start()
        thread.join(2)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    assert not thread.is_alive()
    assert errors and isinstance(errors[0], CancelledError)


def test_download_rejects_a_hash_mismatch_and_leaves_no_file(tmp_prefs, tmp_path, signing_key):
    service, result = _download_service(tmp_prefs, tmp_path, signing_key, digest="0" * 64)
    with pytest.raises(DownloadError):
        service.download(result)
    assert not service.download_path(result).exists()
    assert not service.download_path(result).with_name(
        service.download_path(result).name + ".part").exists()


def test_download_resumes_from_a_partial_file(tmp_prefs, tmp_path, signing_key):
    service, result = _download_service(tmp_prefs, tmp_path, signing_key)
    dest = service.download_path(result)
    dest.parent.mkdir(parents=True, exist_ok=True)
    half = len(ASSET_BODY) // 2
    (dest.with_name(dest.name + ".part")).write_bytes(ASSET_BODY[:half])

    def resuming_opener(url, headers, _timeout):
        start = 0
        if "Range" in headers:
            start = int(headers["Range"].removeprefix("bytes=").removesuffix("-"))
        return FakeResponse(ASSET_BODY[start:], url, status=206 if start else 200,
                            headers={"Content-Range": f"bytes {start}-{len(ASSET_BODY) - 1}/{len(ASSET_BODY)}"}
                            if start else {})

    service._opener = resuming_opener  # type: ignore[attr-defined]
    path = service.download(result)
    assert path.read_bytes() == ASSET_BODY
    assert not path.with_name(path.name + ".part").exists()


def test_download_path_rejects_a_non_string_version(tmp_prefs, tmp_path, signing_key):
    service, result = _download_service(tmp_prefs, tmp_path, signing_key)
    broken = SimpleNamespace(manifest=SimpleNamespace(version_text=None), asset=result.asset)
    with pytest.raises(DownloadError):
        service.download_path(broken)


def test_download_resumes_after_a_cleanly_truncated_response(tmp_prefs, tmp_path, signing_key):
    """Une fermeture propre avant la fin ne doit pas jeter le .part déjà reçu."""
    service, result = _download_service(tmp_prefs, tmp_path, signing_key)
    half = len(ASSET_BODY) // 2
    calls: list[int] = []

    def opener(url, headers, _timeout):
        start = 0
        if "Range" in headers:
            start = int(headers["Range"].removeprefix("bytes=").removesuffix("-"))
        calls.append(start)
        if start == 0:
            return FakeResponse(ASSET_BODY[:half], url, status=200)
        return FakeResponse(
            ASSET_BODY[start:], url, status=206,
            headers={"Content-Range":
                     f"bytes {start}-{len(ASSET_BODY) - 1}/{len(ASSET_BODY)}"})

    service._opener = opener  # type: ignore[attr-defined]
    path = service.download(result)
    assert path.read_bytes() == ASSET_BODY
    assert calls == [0, half]


def test_download_finishes_an_already_complete_part_without_network(tmp_prefs, tmp_path,
                                                                   signing_key):
    service, result = _download_service(tmp_prefs, tmp_path, signing_key)
    dest = service.download_path(result)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    part.write_bytes(ASSET_BODY)

    def forbidden(*_args):
        raise AssertionError("aucun accès réseau attendu")

    service._opener = forbidden  # type: ignore[attr-defined]
    assert service.download(result) == dest
    assert dest.read_bytes() == ASSET_BODY
    assert not part.exists()


def test_cancelled_download_keeps_the_part_for_next_time(tmp_prefs, tmp_path, signing_key):
    body = b"x" * (3 * 1024 * 1024)
    raw, signature = _signed(key=signing_key, size=len(body))
    routes = _routes_for(raw, signature, body=body)
    service = _service(tmp_prefs, tmp_path, routes)
    result = service.check(manual=True)
    assert result is not None
    cancel = threading.Event()

    def progress(done: int, _total: int) -> None:
        if done:
            cancel.set()

    with pytest.raises(CancelledError):
        service.download(result, progress=progress, cancel=cancel)
    part = service.download_path(result).with_name(service.download_path(result).name + ".part")
    assert part.is_file() and part.stat().st_size > 0


# ── Détection d'installation ──────────────────────────────────────────────
def test_windows_portable_and_inno_are_distinguished(tmp_path, monkeypatch):
    monkeypatch.setattr(install_mod, "_windows_package_full_name", lambda: "")
    monkeypatch.setattr(install_mod, "_windows_inno_location", lambda: None)
    # Python x64 émulé sur ARM64 : WMI (platform.machine) dit ARM64, mais le processus reste x64.
    monkeypatch.setattr(install_mod.platform, "machine", lambda: "ARM64")
    monkeypatch.setattr(install_mod, "windows_process_arch", lambda: "x64")
    portable = detect_install_target(system="win32", executable=tmp_path / "Azimut.exe")
    assert portable.kind is InstallKind.PORTABLE
    assert portable.asset_key == "windows-x64-portable"
    (tmp_path / "unins000.exe").write_bytes(b"uninstaller")
    inno = detect_install_target(system="win32", executable=tmp_path / "Azimut.exe")
    assert inno.kind is InstallKind.INNO
    assert inno.asset_key == "windows-x64-installer"


def test_windows_arm64_native_selects_arm64_packages(tmp_path, monkeypatch):
    """Un binaire ARM64 natif demande les paquets ARM64 ; les clés x64 ne sont pas admises."""
    monkeypatch.setattr(install_mod, "_windows_package_full_name", lambda: "")
    monkeypatch.setattr(install_mod, "_windows_inno_location", lambda: None)
    monkeypatch.setattr(install_mod.platform, "machine", lambda: "ARM64")
    monkeypatch.setattr(install_mod, "windows_process_arch", lambda: "arm64")
    portable = detect_install_target(system="win32", executable=tmp_path / "Azimut.exe")
    assert portable.kind is InstallKind.PORTABLE
    assert portable.asset_key == "windows-arm64-portable"
    assert asset_key_matches_kind(portable.kind, portable.asset_key)
    assert not asset_key_matches_kind(InstallKind.INNO, portable.asset_key)
    (tmp_path / "unins000.exe").write_bytes(b"uninstaller")
    inno = detect_install_target(system="win32", executable=tmp_path / "Azimut.exe")
    assert inno.kind is InstallKind.INNO
    assert inno.asset_key == "windows-arm64-installer"
    assert asset_key_matches_kind(inno.kind, inno.asset_key)
    assert not asset_key_matches_kind(InstallKind.PORTABLE, inno.asset_key)


def test_signed_manifest_accepts_windows_arm64_assets(signing_key):
    raw = json.dumps({
        "schema": 1,
        "version": "0.6.0",
        "tag": "v0.6.0",
        "published_at": "2026-12-23T12:00:00Z",
        "notes_url": "https://github.com/Baptousensible/Azimut/releases/tag/v0.6.0",
        "assets": {
            "windows-arm64-installer": {
                "name": "Azimut-0.6.0-windows-arm64-setup.exe",
                "size": 10,
                "sha256": "a" * 64,
            },
            "windows-arm64-portable": {
                "name": "Azimut-0.6.0-windows-arm64-portable.zip",
                "size": 10,
                "sha256": "b" * 64,
            },
        },
    }, ensure_ascii=False, indent=2).encode("utf-8")
    manifest = parse_manifest(raw, _signature(signing_key, raw))
    assert manifest.assets["windows-arm64-installer"].name == "Azimut-0.6.0-windows-arm64-setup.exe"
    assert manifest.assets["windows-arm64-portable"].name == "Azimut-0.6.0-windows-arm64-portable.zip"


def test_windows_store_is_detected_without_asset(tmp_path, monkeypatch):
    monkeypatch.setattr(install_mod, "_windows_package_full_name", lambda: "Azimut_1.0_x64__abc")
    target = detect_install_target(system="win32", executable=tmp_path / "Azimut.exe")
    assert target.kind is InstallKind.STORE and target.asset_key is None


def test_macos_bundle_selects_the_architecture(tmp_path, monkeypatch):
    monkeypatch.setattr(install_mod.platform, "machine", lambda: "arm64")
    executable = tmp_path / "Azimut.app" / "Contents" / "MacOS" / "Azimut"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"binary")
    target = detect_install_target(system="darwin", executable=executable)
    assert target.kind is InstallKind.DMG
    assert target.asset_key == "macos-arm64-dmg"


def test_linux_appimage_and_archive_are_distinguished(tmp_path, monkeypatch):
    monkeypatch.setattr(install_mod.platform, "machine", lambda: "x86_64")
    appimage = tmp_path / "Azimut.AppImage"
    appimage.write_bytes(b"appimage")
    appimage.chmod(0o755)
    image = detect_install_target(system="linux", executable=tmp_path / "Azimut",
                                  env={"APPIMAGE": str(appimage), "APPDIR": str(tmp_path)})
    assert image.kind is InstallKind.APPIMAGE
    assert image.asset_key == "linux-x64-appimage"
    archive = detect_install_target(system="linux", executable=tmp_path / "Azimut", env={})
    assert archive.kind is InstallKind.TAR
    assert archive.asset_key == "linux-x64-tar"


@pytest.mark.skipif(os.name != "posix", reason="Liens symboliques POSIX")
def test_linux_appimage_launched_through_fixed_alias_is_detected(tmp_path, monkeypatch):
    monkeypatch.setattr(install_mod.platform, "machine", lambda: "x86_64")
    real = tmp_path / "Azimut-0.6.0-linux-x86_64.AppImage"
    real.write_bytes(b"appimage")
    real.chmod(0o755)
    alias = tmp_path / "Azimut.AppImage"
    alias.symlink_to(real.name)
    target = detect_install_target(system="linux", executable=tmp_path / "Azimut",
                                   env={"APPIMAGE": str(alias), "APPDIR": str(tmp_path)})
    assert target.kind is InstallKind.APPIMAGE
    assert target.asset_key == "linux-x64-appimage"
    assert target.install_path == real.resolve()

    dangling = tmp_path / "casse.AppImage"
    dangling.symlink_to("absent.AppImage")
    fallback = detect_install_target(system="linux", executable=tmp_path / "Azimut",
                                     env={"APPIMAGE": str(dangling), "APPDIR": str(tmp_path)})
    assert fallback.kind is InstallKind.TAR


def test_linux_inherited_appimage_is_ignored_without_its_mount(tmp_path, monkeypatch):
    monkeypatch.setattr(install_mod.platform, "machine", lambda: "x86_64")
    other = tmp_path / "Autre.AppImage"
    other.write_bytes(b"appimage")
    other.chmod(0o755)
    executable = tmp_path / "opt" / "azimut" / "Azimut"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"binary")
    mount = tmp_path / ".mount_Autre"
    mount.mkdir()
    target = detect_install_target(
        system="linux", executable=executable,
        env={"APPIMAGE": str(other), "APPDIR": str(mount)})
    assert target.kind is not InstallKind.APPIMAGE
    without_appdir = detect_install_target(
        system="linux", executable=executable, env={"APPIMAGE": str(other)})
    assert without_appdir.kind is not InstallKind.APPIMAGE


def test_linux_documents_with_readme_is_not_taken_for_archive_root(tmp_path, monkeypatch):
    monkeypatch.setattr(install_mod.platform, "machine", lambda: "x86_64")
    documents = tmp_path / "Documents"
    app_dir = documents / "Azimut"
    app_dir.mkdir(parents=True)
    executable = app_dir / "Azimut"
    executable.write_bytes(b"binary")
    (documents / "LISEZMOI.txt").write_text("perso", encoding="utf-8")
    target = detect_install_target(system="linux", executable=executable, env={})
    assert target.kind is InstallKind.TAR
    assert target.install_root == app_dir.resolve()
    archive = tmp_path / "Azimut-0.5.0-linux-x86_64"
    (archive / "Azimut").mkdir(parents=True)
    archive_exe = archive / "Azimut" / "Azimut"
    archive_exe.write_bytes(b"binary")
    (archive / "LISEZMOI.txt").write_text("notice", encoding="utf-8")
    official = detect_install_target(system="linux", executable=archive_exe, env={})
    assert official.install_root == archive.resolve()


def test_linux_system_package_never_offers_a_direct_overwrite(tmp_path, monkeypatch):
    monkeypatch.setattr(install_mod.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(install_mod, "_linux_package_kind", lambda _path: InstallKind.DEB)
    target = detect_install_target(system="linux", executable=Path("/opt/azimut/Azimut"), env={})
    assert target.kind is InstallKind.DEB
    assert target.asset_key == "linux-x64-deb"


def test_linux_archive_in_opt_is_not_treated_as_a_system_package(monkeypatch):
    """dpkg/rpm présents mais aucun paquet propriétaire : archive extraite à la main."""
    # La machine hôte (macOS sur le runner) ne doit pas décider de l'architecture
    # d'une installation Linux simulée.
    monkeypatch.setattr(install_mod.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(install_mod, "_linux_package_kind", lambda _path: InstallKind.UNKNOWN)
    target = detect_install_target(system="linux", executable=Path("/opt/azimut/Azimut"), env={})
    assert target.kind is InstallKind.TAR
    assert target.asset_key == "linux-x64-tar"


def test_linux_package_kind_requires_actual_package_ownership(monkeypatch):
    monkeypatch.setattr(install_mod, "find_system_tool",
                        lambda name: "/usr/bin/dpkg" if name in ("dpkg-query", "dpkg") else None)
    monkeypatch.setattr(install_mod.subprocess, "run",
                        lambda *_args, **_kwargs: type("R", (), {"returncode": 1,
                                                                  "stdout": ""})())
    assert install_mod._linux_package_kind(Path("/opt/azimut/Azimut")) is InstallKind.UNKNOWN


def test_linux_package_kind_requires_the_exact_package_name(monkeypatch):
    monkeypatch.setattr(install_mod, "_find_package_tool",
                        lambda name: "/usr/bin/dpkg-query" if name == "dpkg-query" else None)
    output = ["autre: /opt/azimut/Azimut\n"]
    monkeypatch.setattr(install_mod.subprocess, "run",
                        lambda *_args, **_kwargs: type("R", (), {
                            "returncode": 0, "stdout": output[0]})())
    assert install_mod._linux_package_kind(Path("/opt/azimut/Azimut")) is InstallKind.UNKNOWN
    output[0] = "azimut: /opt/azimut/Azimut\n"
    assert install_mod._linux_package_kind(Path("/opt/azimut/Azimut")) is InstallKind.DEB


def test_system_tool_env_removes_bundled_libraries(monkeypatch):
    monkeypatch.setattr(install_mod.sys, "_MEIPASS", "/opt/azimut/_internal", raising=False)
    # Cas réel : l'utilisateur n'avait pas de LD_LIBRARY_PATH, donc pas de *_ORIG.
    monkeypatch.setenv("LD_LIBRARY_PATH", "/opt/azimut/_internal")
    monkeypatch.delenv("LD_LIBRARY_PATH_ORIG", raising=False)
    env = install_mod.system_tool_env()
    assert "LD_LIBRARY_PATH" not in env
    assert "LD_LIBRARY_PATH_ORIG" not in env


def test_system_tool_env_restores_the_library_path_of_the_user(monkeypatch):
    monkeypatch.setattr(install_mod.sys, "_MEIPASS", "/opt/azimut/_internal", raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/opt/azimut/_internal:/usr/local/lib")
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/usr/local/lib")
    env = install_mod.system_tool_env()
    assert env["LD_LIBRARY_PATH"] == "/usr/local/lib"
    assert "LD_LIBRARY_PATH_ORIG" not in env
    # Processus d'aide relancé depuis l'application : l'« origine » est le dossier embarqué.
    monkeypatch.setenv("LD_LIBRARY_PATH", "/opt/azimut/_internal")
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/opt/azimut/_internal")
    env = install_mod.system_tool_env()
    assert "LD_LIBRARY_PATH" not in env
    # Hors environnement PyInstaller, le chemin de l'utilisateur est conservé tel quel.
    monkeypatch.delenv("LD_LIBRARY_PATH_ORIG")
    monkeypatch.setenv("LD_LIBRARY_PATH", "/usr/local/lib")
    assert install_mod.system_tool_env()["LD_LIBRARY_PATH"] == "/usr/local/lib"


def test_package_ownership_query_does_not_inherit_bundled_libraries(monkeypatch):
    """PyInstaller met sa libstdc++ dans LD_LIBRARY_PATH ; rpm/dpkg doivent voir celle du système."""
    monkeypatch.setattr(install_mod.sys, "_MEIPASS", "/opt/azimut/_internal", raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/opt/azimut/_internal")
    monkeypatch.delenv("LD_LIBRARY_PATH_ORIG", raising=False)
    monkeypatch.setattr(install_mod, "_find_package_tool",
                        lambda name: "/usr/bin/rpm" if name == "rpm" else None)
    seen: list[dict[str, str]] = []

    class Result:
        returncode = 0
        stdout = "azimut\n"

    def fake_run(argv, **kwargs):
        seen.append(dict(kwargs["env"]))
        return Result()

    monkeypatch.setattr(install_mod.subprocess, "run", fake_run)
    assert install_mod._linux_package_kind(Path("/opt/azimut/Azimut")) is InstallKind.RPM
    assert seen and all("LD_LIBRARY_PATH" not in env for env in seen)
    assert all("LD_LIBRARY_PATH_ORIG" not in env for env in seen)


def test_is_under_accepts_equal_windows_paths_and_rejects_prefixes():
    root = Path("C:/Program Files/Azimut")
    assert install_mod._is_under(root, root, case_insensitive=True)
    assert install_mod._is_under(root / "Azimut.exe", root, case_insensitive=True)
    assert not install_mod._is_under(Path("C:/Program Files/Azimut2"), root,
                                     case_insensitive=True)
    assert not install_mod._is_under(Path("C:/Program Files/azimut/Azimut.exe"), root,
                                     case_insensitive=False)


def test_linux_arm64_has_no_package(tmp_path, monkeypatch):
    monkeypatch.setattr(install_mod.platform, "machine", lambda: "aarch64")
    target = detect_install_target(system="linux", executable=tmp_path / "Azimut", env={})
    assert target.asset_key is None


# ── Détection Linux robuste (RPM Fedora derrière /usr/bin/azimut) ─────────
def test_linux_symlink_launcher_resolves_to_rpm_installation(tmp_path, monkeypatch):
    """Un lancement par /usr/bin/azimut (lien) doit mener au paquet RPM de /opt/azimut."""
    install_dir = tmp_path / "opt" / "azimut"
    install_dir.mkdir(parents=True)
    real_binary = install_dir / "Azimut"
    real_binary.write_bytes(b"binary")
    bin_dir = tmp_path / "usr" / "bin"
    bin_dir.mkdir(parents=True)
    launcher = bin_dir / "azimut"
    launcher.symlink_to(real_binary)
    monkeypatch.setattr(install_mod, "LINUX_INSTALL_DIR", install_dir)
    monkeypatch.setattr(install_mod.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(install_mod, "_owns_package",
                        lambda tools, args, candidates: "rpm" in tools)
    target = detect_install_target(system="linux", executable=launcher, env={})
    assert target.kind is InstallKind.RPM
    assert target.asset_key == "linux-x64-rpm"


def test_linux_package_query_tries_the_resolved_path(tmp_path, monkeypatch):
    install_dir = tmp_path / "opt" / "azimut"
    install_dir.mkdir(parents=True)
    real = install_dir / "Azimut"
    real.write_bytes(b"x")
    link = tmp_path / "azimut"
    link.symlink_to(real)
    calls: list[list[str]] = []

    class Result:
        returncode = 0
        stdout = "azimut\n"

    def fake_run(argv, **_kwargs):
        calls.append(list(argv))
        if str(real) in argv:
            return Result()
        return type("R", (), {"returncode": 1, "stdout": "aucun"})()

    monkeypatch.setattr(install_mod, "_find_package_tool",
                        lambda name: "/usr/bin/rpm" if name == "rpm" else None)
    monkeypatch.setattr(install_mod.subprocess, "run", fake_run)
    assert install_mod._linux_package_kind(link) is InstallKind.RPM
    assert any(str(real) in argv for argv in calls)


def test_linux_package_tool_found_without_path(tmp_path, monkeypatch):
    fake = tmp_path / "rpm"
    fake.write_text("#!/bin/sh\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setattr(install_mod, "find_system_tool", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(install_mod, "_PACKAGE_TOOL_FALLBACKS", {"rpm": (str(fake),)})
    assert install_mod._find_package_tool("rpm") == str(fake)


def test_linux_package_query_survives_a_timeout(monkeypatch):
    monkeypatch.setattr(install_mod, "find_system_tool", lambda name: f"/usr/bin/{name}")

    def slow(*_args, **_kwargs):
        raise install_mod.subprocess.TimeoutExpired("rpm", 10)

    monkeypatch.setattr(install_mod.subprocess, "run", slow)
    assert install_mod._linux_package_kind(Path("/opt/azimut/Azimut")) is InstallKind.UNKNOWN


# ── Signature multiple (rotation de clé) ──────────────────────────────────
def _entry(key: Ed25519PrivateKey, raw: bytes, *, key_id: str | None = None) -> dict:
    identifier = key_id or key_id_for(_public_b64(key))
    return {"key_id": identifier,
            "signature": base64.b64encode(key.sign(raw)).decode("ascii")}


def _envelope(*entries: dict) -> bytes:
    return json.dumps({"signatures": list(entries)}).encode("utf-8")


def test_manifest_accepts_a_dual_signature_envelope(signing_key, monkeypatch):
    second = Ed25519PrivateKey.generate()
    monkeypatch.setitem(manifest_mod.PUBLIC_KEYS, key_id_for(_public_b64(second)),
                        _public_b64(second))
    raw = _manifest_bytes()
    signature = _envelope(_entry(second, raw), _entry(signing_key, raw))
    manifest = parse_manifest(raw, signature)
    assert manifest.version_text == "0.3.0"


def test_dual_signature_keeps_legacy_fields_readable_by_old_clients(signing_key, monkeypatch):
    new_key = Ed25519PrivateKey.generate()
    monkeypatch.setitem(manifest_mod.PUBLIC_KEYS, key_id_for(_public_b64(new_key)),
                        _public_b64(new_key))
    raw = _manifest_bytes()
    old_entry = _entry(signing_key, raw)
    payload = dict(old_entry, signatures=[_entry(new_key, raw)])
    signature = json.dumps(payload).encode("utf-8")
    assert parse_manifest(raw, signature).version_text == "0.3.0"
    # Simule le parseur 0.3.3 : uniquement key_id et signature à la racine.
    legacy = json.loads(signature.decode("utf-8"))
    assert legacy["key_id"] == old_entry["key_id"]
    Ed25519PublicKey.from_public_bytes(
        base64.b64decode(_public_b64(signing_key))).verify(
        base64.b64decode(legacy["signature"]), raw)


def test_combined_legacy_and_extra_signatures_are_bounded(signing_key):
    raw = _manifest_bytes()
    extras = [_entry(signing_key, raw, key_id=f"{index:016x}") for index in range(4)]
    signature = json.dumps(dict(_entry(signing_key, raw), signatures=extras)).encode("utf-8")
    with pytest.raises(SignatureError):
        parse_manifest(raw, signature)


def test_manifest_ignores_an_unknown_key_when_a_known_signature_is_valid(signing_key):
    unknown = Ed25519PrivateKey.generate()
    raw = _manifest_bytes()
    signature = _envelope(_entry(unknown, raw), _entry(signing_key, raw))
    assert parse_manifest(raw, signature).version_text == "0.3.0"


def test_tampered_manifest_with_a_dual_signature_is_rejected(signing_key):
    raw = _manifest_bytes()
    second = Ed25519PrivateKey.generate()
    signature = _envelope(_entry(second, raw), _entry(signing_key, raw))
    with pytest.raises(SignatureError):
        parse_manifest(raw.replace(b"0.3.0", b"0.3.1"), signature)


@pytest.mark.parametrize("entries", [
    [],
    [{"key_id": "pas-une-cle", "signature": "AAAA"}],
    [{"key_id": "00000000", "signature": "AAAA"},
     {"key_id": "00000000", "signature": "BBBB"}],
    [{"key_id": "00000000", "signature": ""}],
    ["texte"],
])
def test_invalid_signature_envelopes_are_refused(entries):
    raw = _manifest_bytes()
    with pytest.raises(SignatureError):
        parse_manifest(raw, json.dumps({"signatures": entries}).encode("utf-8"))


def test_signature_envelope_is_bounded_to_four_entries(signing_key):
    raw = _manifest_bytes()
    entries = [_entry(signing_key, raw, key_id=f"{index:016x}") for index in range(5)]
    with pytest.raises(SignatureError):
        parse_manifest(raw, _envelope(*entries))


# ── Codes d'erreur stables pour la traduction ─────────────────────────────
def test_network_failure_exposes_a_translatable_code(tmp_prefs, tmp_path):
    class Offline:
        def __call__(self, url, headers, timeout):
            raise urllib.error.URLError(socket.gaierror(-2, "Name or service not known"))

    with pytest.raises(NetworkError) as caught:
        _service(tmp_prefs, tmp_path, Offline()).check(manual=True)
    assert caught.value.code == "net_dns"


def test_manifest_errors_expose_stable_codes(signing_key):
    raw = _manifest_bytes().replace(b'"schema": 1', b'"schema": 2')
    with pytest.raises(ManifestError) as caught:
        parse_manifest(raw, _signature(signing_key, raw))
    assert caught.value.code == "manifest_schema_unsupported"
    raw = _manifest_bytes()
    with pytest.raises(SignatureError) as caught:
        parse_manifest(raw, _signature(signing_key, raw, key_id="0000000000000000"))
    assert caught.value.code == "signature_unknown_key"


# ── Reprise corrompue et nettoyage du cache ───────────────────────────────
def test_download_restarts_from_zero_after_a_corrupted_resume(tmp_prefs, tmp_path, signing_key):
    service, result = _download_service(tmp_prefs, tmp_path, signing_key)
    dest = service.download_path(result)
    dest.parent.mkdir(parents=True, exist_ok=True)
    half = len(ASSET_BODY) // 2
    (dest.with_name(dest.name + ".part")).write_bytes(b"X" * half)
    starts: list[int] = []

    def opener(url, headers, _timeout):
        start = 0
        if "Range" in headers:
            start = int(headers["Range"].removeprefix("bytes=").removesuffix("-"))
        starts.append(start)
        if start:
            return FakeResponse(
                ASSET_BODY[start:], url, status=206,
                headers={"Content-Range":
                         f"bytes {start}-{len(ASSET_BODY) - 1}/{len(ASSET_BODY)}"})
        return FakeResponse(ASSET_BODY, url, status=200)

    service._opener = opener  # type: ignore[attr-defined]
    path = service.download(result)
    assert path.read_bytes() == ASSET_BODY
    assert starts == [half, 0]


def test_download_hash_mismatch_on_a_fresh_download_exposes_its_code(tmp_prefs, tmp_path,
                                                                     signing_key):
    service, result = _download_service(tmp_prefs, tmp_path, signing_key, digest="0" * 64)
    with pytest.raises(DownloadError) as caught:
        service.download(result)
    assert caught.value.code == "download_hash_mismatch"


def test_check_prunes_installed_packages_but_keeps_locks_and_future(tmp_prefs, tmp_path,
                                                                     signing_key):
    raw, signature = _signed(version="0.3.0", key=signing_key)
    routes = _routes_for(raw, signature)
    service = _service(tmp_prefs, tmp_path, routes, current="0.2.1")
    cache = tmp_path / "cache"
    old_time = time.time() - 8 * 24 * 3600
    for version in ("0.2.0", "0.2.1", "0.3.0"):
        folder = cache / version
        folder.mkdir(parents=True)
        package = folder / "paquet"
        package.write_bytes(b"paquet")
        if version == "0.2.0":
            os.utime(package, (old_time, old_time))
    future = cache / "0.3.1"
    future.mkdir(parents=True)
    (future / "paquet").write_bytes(b"paquet")
    partial = cache / "0.4.0"
    partial.mkdir(parents=True)
    (partial / "paquet.part").write_bytes(b"x")
    old_lock = cache / ".0.2.1.lock"
    old_lock.write_bytes(b"0")
    os.utime(old_lock, (old_time, old_time))
    fresh_lock = cache / ".0.2.0.lock"
    fresh_lock.write_bytes(b"0")

    assert service.check(manual=True) is not None

    assert not (cache / "0.2.0").exists()
    assert not (cache / "0.2.1").exists()
    assert (cache / "0.3.0").is_dir()          # future : paquet en attente conservé
    assert future.is_dir()
    assert partial.is_dir()
    assert old_lock.exists()                          # les verrous ne sont plus supprimés
    assert fresh_lock.exists()

    # Une fois 0.3.0 installée, son paquet en cache est à son tour nettoyé.
    raw_same, signature_same = _signed(version="0.3.0", key=signing_key)
    routes_same = _routes_for(raw_same, signature_same)
    installed = _service(tmp_prefs, tmp_path, routes_same, current="0.3.0")
    assert installed.check(manual=True) is None
    assert not (cache / "0.3.0").exists()
    assert future.is_dir()


# ── Choix d'une ancienne version ──────────────────────────────────────────
def _feed(*entries: tuple[str, str]) -> bytes:
    body = "".join(
        f'<entry><updated>{date}</updated>'
        f'<link rel="alternate" href="https://github.com/Baptousensible/Azimut/releases/tag/{tag}"/>'
        f'</entry>'
        for tag, date in entries
    )
    return (f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<feed xmlns="http://www.w3.org/2005/Atom">{body}</feed>').encode("utf-8")


def _releases_api(*entries: tuple[str, str], draft: bool = False) -> bytes:
    return json.dumps([
        {"tag_name": tag, "published_at": date, "draft": draft}
        for tag, date in entries
    ]).encode("utf-8")


def test_list_older_versions_filters_and_sorts_official_tags(tmp_prefs, tmp_path):
    api = _releases_api(
        ("v0.4.0", "2026-12-06T12:00:00Z"),
        ("v0.3.0", "2026-12-05T12:00:00Z"),
        ("v0.2.1", "2026-12-04T12:00:00Z"),
        ("v0.3.0", "2026-12-05T12:00:00Z"),
        ("latest", "2026-12-01T12:00:00Z"),
        ("v0.1.0", "pas-une-date"),
    )
    draft = json.dumps([
        {"tag_name": "v0.5.0", "published_at": "2026-12-07T12:00:00Z", "draft": True},
    ]).encode("utf-8")
    api_url = f"{RELEASES_API_URL}?per_page=100&page=1"
    routes = Routes({api_url: json.dumps(json.loads(api) + json.loads(draft)).encode("utf-8")})
    service = _service(tmp_prefs, tmp_path, routes, current="0.4.0")
    versions = service.list_older_versions()
    assert [item.version_text for item in versions] == ["0.3.0", "0.2.1", "0.1.0"]
    assert versions[0].tag == "v0.3.0"
    assert versions[0].published_at == "2026-12-05T12:00:00Z"
    assert versions[-1].published_at == ""
    assert [url for url, _headers in routes.requests] == [api_url]


def test_list_older_versions_paginates_the_releases_api(tmp_prefs, tmp_path):
    # Les tags de la page 1 sont tous >= 0.4.1 : il faut lire la page 2.
    first = json.dumps([
        {"tag_name": f"v{tag}", "published_at": date, "draft": False}
        for tag, date in ((f"0.4.{index}", "2026-12-06T12:00:00Z")
                          for index in range(1, 101))
    ]).encode("utf-8")
    second = _releases_api(("v0.3.0", "2026-12-05T12:00:00Z"))
    routes = Routes({
        f"{RELEASES_API_URL}?per_page=100&page=1": first,
        f"{RELEASES_API_URL}?per_page=100&page=2": second,
    })
    versions = _service(tmp_prefs, tmp_path, routes, current="0.4.1").list_older_versions()
    assert [item.version_text for item in versions] == ["0.3.0"]
    assert [url for url, _headers in routes.requests] == [
        f"{RELEASES_API_URL}?per_page=100&page=1",
        f"{RELEASES_API_URL}?per_page=100&page=2",
    ]


def test_list_older_versions_falls_back_to_atom_feed_when_api_is_limited(tmp_prefs, tmp_path):
    api_url = f"{RELEASES_API_URL}?per_page=100&page=1"

    def limited(_headers):
        raise urllib.error.HTTPError(api_url, 403, "rate limit", {}, None)

    feed = _feed(("v0.3.0", "2026-12-05T12:00:00Z"))
    routes = Routes({api_url: limited, RELEASES_FEED_URL: feed})
    versions = _service(tmp_prefs, tmp_path, routes, current="0.4.0").list_older_versions()
    assert [item.version_text for item in versions] == ["0.3.0"]
    assert [url for url, _headers in routes.requests] == [api_url, RELEASES_FEED_URL]


def test_parse_release_feed_ignores_foreign_and_invalid_links(tmp_prefs, tmp_path):
    feed = _feed(("v0.3.0", "2026-12-05T12:00:00Z")).replace(b"</feed>", (
        b'<entry><link href="https://evil.example/Baptousensible/Azimut/releases/tag/v0.1.0"/></entry>'
        b'<entry><link href="https://github.com/Baptousensible/Azimut/releases/tag/../../evil"/></entry>'
        b'<entry><link href="https://github.com/Baptousensible/Azimut/releases/tag/latest"/></entry>'
        b"</feed>"
    ))
    service = _service(tmp_prefs, tmp_path, Routes({}), current="0.4.0")
    versions = service._parse_release_feed(feed)
    assert [item.version_text for item in versions] == ["0.3.0"]


def test_list_older_versions_rejects_an_unreadable_feed(tmp_prefs, tmp_path):
    api_url = f"{RELEASES_API_URL}?per_page=100&page=1"

    def limited(_headers):
        raise urllib.error.HTTPError(api_url, 429, "rate limit", {}, None)

    routes = Routes({api_url: limited, RELEASES_FEED_URL: b"<html>pas un flux</html>"})
    with pytest.raises(UpdateError) as caught:
        _service(tmp_prefs, tmp_path, routes, current="0.4.0").list_older_versions()
    assert caught.value.code == "releases_feed_invalid"


def test_check_older_version_fetches_and_verifies_its_signed_manifest(tmp_prefs, tmp_path,
                                                                     signing_key):
    name = "Azimut-0.2.1-windows-x64-portable.zip"
    raw, signature = _signed(version="0.2.1", key=signing_key, name=name)
    manifest_url = "https://github.com/Baptousensible/Azimut/releases/download/v0.2.1/update.json"
    routes = Routes({manifest_url: raw, manifest_url + ".sig": signature})
    service = _service(tmp_prefs, tmp_path, routes, current="0.4.1")
    result = service.check_older_version("0.2.1")
    assert result is not None
    assert result.manifest.version_text == "0.2.1"
    assert result.current_version == "0.4.1"
    assert result.asset is not None and result.asset.name == name
    assert result.url == build_asset_url("v0.2.1", name)
    assert [url for url, _headers in routes.requests] == [manifest_url, manifest_url + ".sig"]
    # Le choix manuel ne touche pas les repères anti-rejeu des vérifications normales.
    assert tmp_prefs.get("updates.last_check") in ("", None)
    assert tmp_prefs.get("updates.highest_seen") in ("", None)
    assert tmp_prefs.get("updates.highest_published_at") in ("", None)


def test_check_older_version_refuses_current_or_recent_versions(tmp_prefs, tmp_path):
    routes = Routes({})
    service = _service(tmp_prefs, tmp_path, routes, current="0.4.1")
    for version in ("0.4.1", "0.5.0"):
        with pytest.raises(UpdateError) as caught:
            service.check_older_version(version)
        assert caught.value.code == "release_not_older"
    with pytest.raises(UpdateError) as caught:
        service.check_older_version("latest")
    assert caught.value.code == "manifest_version_invalid"
    assert routes.requests == []


def test_check_older_version_requires_a_package_for_this_installation(tmp_prefs, tmp_path,
                                                                       signing_key):
    raw, signature = _signed(version="0.2.1", key=signing_key,
                             name="Azimut-0.2.1-windows-x64-portable.zip")
    manifest_url = "https://github.com/Baptousensible/Azimut/releases/download/v0.2.1/update.json"
    routes = Routes({manifest_url: raw, manifest_url + ".sig": signature})
    target = InstallTarget(InstallKind.DMG, "macos-arm64-dmg")
    service = _service(tmp_prefs, tmp_path, routes, current="0.4.1", target=target)
    with pytest.raises(UpdateError) as caught:
        service.check_older_version("0.2.1")
    assert caught.value.code == "release_asset_unavailable"


def test_check_older_version_rejects_a_tampered_manifest(tmp_prefs, tmp_path, signing_key):
    raw, signature = _signed(version="0.2.1", key=signing_key,
                             name="Azimut-0.2.1-windows-x64-portable.zip")
    manifest_url = "https://github.com/Baptousensible/Azimut/releases/download/v0.2.1/update.json"
    routes = Routes({manifest_url: raw.replace(b"0.2.1", b"0.2.2"),
                     manifest_url + ".sig": signature})
    service = _service(tmp_prefs, tmp_path, routes, current="0.4.1")
    with pytest.raises(SignatureError):
        service.check_older_version("0.2.1")


def test_downloading_an_older_version_keeps_a_pending_future_package(tmp_prefs, tmp_path,
                                                                     signing_key):
    raw, signature = _signed(version="0.3.0", key=signing_key)
    manifest_url = ("https://github.com/Baptousensible/Azimut/releases/download/"
                    "v0.3.0/update.json")
    routes = Routes({
        manifest_url: raw,
        manifest_url + ".sig": signature,
        build_asset_url("v0.3.0", ASSET_NAME): ASSET_BODY,
    })
    service = _service(tmp_prefs, tmp_path, routes, current="0.4.0")
    result = service.check_older_version("0.3.0")
    pending = tmp_path / "cache" / "0.5.0"
    pending.mkdir(parents=True)
    (pending / "paquet").write_bytes(b"en attente")

    path = service.download(result)

    assert path.read_bytes() == ASSET_BODY
    assert (pending / "paquet").read_bytes() == b"en attente"


# ── Mise à jour programmée à la fermeture ────────────────────────────────
def _portable_check_result(tmp_path: Path, *, version: str = "0.3.0",
                           body: bytes = ASSET_BODY) -> service_mod.CheckResult:
    name = f"Azimut-{version}-windows-x64-portable.zip"
    asset = Asset(name=name, size=len(body), sha256=hashlib.sha256(body).hexdigest())
    manifest = Manifest(
        schema=1, version=Version(version), version_text=version, tag=f"v{version}",
        published_at="2026-12-06T12:00:00Z",
        notes_url=f"https://github.com/Baptousensible/Azimut/releases/tag/v{version}",
        assets={"windows-x64-portable": asset})
    return service_mod.CheckResult(
        manifest=manifest,
        target=InstallTarget(InstallKind.PORTABLE, "windows-x64-portable",
                             install_path=tmp_path / "Azimut" / "Azimut.exe",
                             install_root=tmp_path / "Azimut"),
        asset=asset, url=build_asset_url(manifest.tag, name), current_version="0.2.1")


def _cache_package(tmp_path: Path, result: service_mod.CheckResult,
                   body: bytes = ASSET_BODY) -> Path:
    path = tmp_path / "cache" / result.manifest.version_text / result.asset.name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    return path


def test_schedule_install_at_close_persists_and_survives_restart(tmp_prefs, tmp_path):
    service = _service(tmp_prefs, tmp_path, lambda *_args: None)
    result = _portable_check_result(tmp_path)
    cached = _cache_package(tmp_path, result)

    assert service.schedule_install_at_close(result) is True

    pending_file = tmp_path / "cache" / service_mod.PENDING_FILE_NAME
    assert pending_file.is_file()
    if os.name == "posix":
        assert stat.S_IMODE(pending_file.stat().st_mode) == 0o600
    pending = service.pending_install()
    assert pending is not None
    assert pending.version_text == "0.3.0"
    assert pending.kind is InstallKind.PORTABLE
    assert pending.path == cached
    assert pending.asset == result.asset and pending.downgrade is False
    # Un nouveau service (redémarrage d'Azimut) relit le même plan.
    restarted = _service(tmp_prefs, tmp_path, lambda *_args: None)
    again = restarted.pending_install()
    assert again is not None and again.path == cached
    # Un résultat d'installation remplace le plan programmé.
    restarted.record_update_outcome("0.3.0", "started")
    assert service_mod.read_pending_install(tmp_path / "cache") is None


def test_pending_install_rejects_corrupt_state_and_clears_stale_plan(tmp_prefs, tmp_path):
    service = _service(tmp_prefs, tmp_path, lambda *_args: None)
    result = _portable_check_result(tmp_path)
    _cache_package(tmp_path, result)
    assert service.schedule_install_at_close(result) is True
    cache = tmp_path / "cache"
    pending_file = cache / service_mod.PENDING_FILE_NAME
    good = json.loads(pending_file.read_text(encoding="utf-8"))

    # JSON illisible ou champs invalides : refusés sans exception.
    pending_file.write_text("{", encoding="utf-8")
    assert service_mod.read_pending_install(cache) is None
    wrong_sha = json.loads(json.dumps(good))
    wrong_sha["asset"]["sha256"] = "0" * 63
    pending_file.write_text(json.dumps(wrong_sha), encoding="utf-8")
    assert service_mod.read_pending_install(cache) is None
    traversal = json.loads(json.dumps(good))
    traversal["asset"]["name"] = "../evil.zip"
    pending_file.write_text(json.dumps(traversal), encoding="utf-8")
    assert service_mod.read_pending_install(cache) is None
    wrong_kind = json.loads(json.dumps(good))
    wrong_kind["kind"] = "inno"
    pending_file.write_text(json.dumps(wrong_kind), encoding="utf-8")
    assert service_mod.read_pending_install(cache) is None

    # Un lien symbolique n'est jamais suivi.
    pending_file.unlink()
    elsewhere = tmp_path / "ailleurs.json"
    elsewhere.write_text(json.dumps(good), encoding="utf-8")
    pending_file.symlink_to(elsewhere)
    assert service_mod.read_pending_install(cache) is None
    pending_file.unlink()
    pending_file.write_text(json.dumps(good), encoding="utf-8")

    # Version déjà installée : le plan est effacé et la mise à jour n'est pas rejouée.
    installed = _service(tmp_prefs, tmp_path, lambda *_args: None, current="0.3.0")
    assert installed.pending_install() is None
    assert not pending_file.exists()
    # Mise à jour dépassée par une version plus récente : même chose.
    pending_file.write_text(json.dumps(good), encoding="utf-8")
    newer = _service(tmp_prefs, tmp_path, lambda *_args: None, current="0.4.0")
    assert newer.pending_install() is None
    assert not pending_file.exists()


def test_downgrade_scheduled_at_close_survives_until_installed(tmp_prefs, tmp_path):
    service = _service(tmp_prefs, tmp_path, lambda *_args: None, current="0.4.0")
    result = _portable_check_result(tmp_path, version="0.3.0")
    cached = _cache_package(tmp_path, result)

    assert service.schedule_install_at_close(result) is True
    pending = service.pending_install()
    assert pending is not None and pending.downgrade is True
    assert pending.version_text == "0.3.0" and pending.path == cached
    # Une fois la version antérieure installée, le plan ne reste pas armé.
    downgraded = _service(tmp_prefs, tmp_path, lambda *_args: None, current="0.3.0")
    assert downgraded.pending_install() is None


def test_schedule_install_at_close_refuses_unsupported_or_missing_package(
        tmp_prefs, tmp_path):
    service = _service(tmp_prefs, tmp_path, lambda *_args: None)
    result = _portable_check_result(tmp_path)

    # Aucun paquet en cache : rien à programmer.
    assert service.schedule_install_at_close(result) is False
    assert service_mod.read_pending_install(tmp_path / "cache") is None
    # Paquet tronqué : la taille annoncée ne correspond plus.
    cached = _cache_package(tmp_path, result, body=b"court")
    assert service.schedule_install_at_close(result) is False
    cached.unlink()
    _cache_package(tmp_path, result)
    assert service.schedule_install_at_close(result) is True
    # Type d'installation non programmable (installeur interactif).
    assert service_mod.write_pending_install(
        tmp_path / "cache", "0.3.0", result.asset, InstallKind.INNO,
        "windows-x64-installer", False) is False
