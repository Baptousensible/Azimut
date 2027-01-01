"""Tests : durcissement du manifeste, du cache, du catalogue et de l'application."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tarfile
import time
import urllib.error
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from azimut.core.updates import apply as apply_mod
from azimut.core.updates import manifest as manifest_mod
from azimut.core.updates import service as service_mod
from azimut.core.updates.apply import (
    UpdateApplyError,
    apply_appimage_update,
    apply_tar_update,
    apply_zip_update,
    recover_interrupted_replace,
    replace_file_transactionally,
    safe_extract_tar,
    safe_extract_zip,
    swap_directory_transactionally,
    verify_macos_bundle,
)
from azimut.core.updates.catalog import (
    LATEST_CATALOG_URL,
    build_catalog,
    parse_catalog,
    verify_catalog_manifest,
)
from azimut.core.updates.install import InstallKind, InstallTarget, detect_install_target
from azimut.core.updates.manifest import (
    REPOSITORY,
    Asset,
    ManifestError,
    UpdateError,
    build_asset_url,
    is_valid_asset_name,
    key_id_for,
    parse_manifest,
    verify_signature,
)
from azimut.core.updates.service import (
    LATEST_MANIFEST_URL,
    CheckResult,
    DownloadError,
    NetworkError,
    UpdateService,
    clear_update_cache,
    read_update_outcome,
    remove_cached_version,
    verify_file,
    write_update_outcome,
)

POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="liens et scripts POSIX")
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
BODY = b"azimut-package-payload-" * 128
ASSET_NAME = "Azimut-0.3.0-linux-x86_64.AppImage"
CATALOG_URL = "https://github.com/Baptousensible/Azimut/releases/latest/download/update-catalog.json"
FEED_URL = service_mod.RELEASES_FEED_URL


class Prefs:
    def __init__(self, values: dict[str, object] | None = None) -> None:
        self.values = dict(values or {})

    def get(self, key: str, default: object = None) -> object:
        return self.values.get(key, default)

    def set(self, key: str, value: object) -> None:
        self.values[key] = value


def _public_b64(key: Ed25519PrivateKey) -> str:
    return base64.b64encode(key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode("ascii")


def _signature(key: Ed25519PrivateKey, raw: bytes, *, key_id: str | None = None) -> bytes:
    return json.dumps({
        "key_id": key_id or key_id_for(_public_b64(key)),
        "signature": base64.b64encode(key.sign(raw)).decode("ascii"),
    }).encode("utf-8")


@pytest.fixture
def signing_key(monkeypatch):
    key = Ed25519PrivateKey.generate()
    public = _public_b64(key)
    monkeypatch.setitem(manifest_mod.PUBLIC_KEYS, key_id_for(public), public)
    return key


def _manifest_data(version: str = "0.3.0", *, asset_name: str = ASSET_NAME,
                   asset_key: str = "linux-x64-appimage",
                   body: bytes = BODY, published_at: str | None = "2026-12-06T12:00:00Z",
                   extra_assets: dict[str, dict[str, object]] | None = None) -> dict[str, object]:
    tag = f"v{version}"
    assets = {asset_key: {"name": asset_name, "size": len(body),
                          "sha256": hashlib.sha256(body).hexdigest()}}
    if extra_assets:
        assets.update(extra_assets)
    data = {
        "schema": 1,
        "version": version,
        "tag": tag,
        "notes_url": f"https://github.com/Baptousensible/Azimut/releases/tag/{tag}",
        "assets": assets,
    }
    if published_at is not None:
        data["published_at"] = published_at
    return data


def _manifest_bytes(**kwargs) -> bytes:
    return json.dumps(_manifest_data(**kwargs), ensure_ascii=False).encode("utf-8")


def _signed_manifest(key: Ed25519PrivateKey, **kwargs) -> tuple[bytes, bytes]:
    raw = _manifest_bytes(**kwargs)
    return raw, _signature(key, raw)


class FakeResponse:
    def __init__(self, body: bytes = b"", url: str = LATEST_MANIFEST_URL, *,
                 status: int = 200, headers: dict[str, str] | None = None) -> None:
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


def _service(tmp_path: Path, opener, *, cache: Path | None = None,
             retry_delays: tuple[float, ...] = (0.0,), sleep=None,
             catalog_url: str | None = "", target: InstallTarget | None = None,
             prefs: Prefs | None = None) -> UpdateService:
    return UpdateService(
        prefs or Prefs(),
        manifest_url=LATEST_MANIFEST_URL,
        current_version="0.2.1",
        target=target or InstallTarget(InstallKind.APPIMAGE, "linux-x64-appimage"),
        cache_dir=cache or (tmp_path / "cache"),
        opener=opener,
        now=lambda: NOW,
        retry_delays=retry_delays,
        sleep=sleep or (lambda _delay: None),
        catalog_url=catalog_url,
    )


def _result(tmp_path: Path, key: Ed25519PrivateKey, *,
            asset: Asset | None = None) -> tuple[CheckResult, Asset]:
    raw, signature = _signed_manifest(key)
    manifest = parse_manifest(raw, signature)
    expected = asset or manifest.assets["linux-x64-appimage"]
    result = CheckResult(
        manifest=manifest,
        target=InstallTarget(InstallKind.APPIMAGE, "linux-x64-appimage"),
        asset=expected,
        url=build_asset_url(manifest.tag, expected.name),
        current_version="0.2.1",
    )
    return result, manifest.assets["linux-x64-appimage"]


# ── Manifeste ──────────────────────────────────────────────────────────────
def test_known_asset_must_match_its_platform_name_and_version(signing_key):
    raw, signature = _signed_manifest(
        signing_key, asset_name="Azimut-0.9.9-linux-x86_64.AppImage")
    with pytest.raises(ManifestError) as error:
        parse_manifest(raw, signature)
    assert error.value.code == "manifest_asset_name_mismatch"


@pytest.mark.parametrize("name", [
    "CON", "con.txt", "NUL.exe", "COM1", "lpt9.bin", "fichier.", "a/b", "../x", "",
])
def test_asset_names_reject_windows_reserved_and_traversal(name):
    assert not is_valid_asset_name(name)


def test_asset_names_accept_normal_release_names():
    assert is_valid_asset_name(ASSET_NAME)
    assert is_valid_asset_name("Azimut-0.3.0-windows-x64-portable.zip")


def test_duplicate_asset_names_are_rejected_case_insensitively(signing_key):
    raw, signature = _signed_manifest(signing_key, extra_assets={
        "autre": {"name": ASSET_NAME.upper(), "size": len(BODY),
                  "sha256": hashlib.sha256(BODY).hexdigest()},
    })
    with pytest.raises(ManifestError) as error:
        parse_manifest(raw, signature)
    assert error.value.code == "manifest_asset_duplicate"


def test_manifest_rejects_naive_publication_date(signing_key):
    raw, signature = _signed_manifest(signing_key, published_at="2026-12-06T12:00:00")
    with pytest.raises(ManifestError) as error:
        parse_manifest(raw, signature)
    assert error.value.code == "manifest_published_invalid"


def test_malformed_known_signature_does_not_hide_another_valid_signature(signing_key, monkeypatch):
    raw, _ = _signed_manifest(signing_key)
    other_id = "bbbbbbbbbbbbbbbb"
    monkeypatch.setitem(manifest_mod.PUBLIC_KEYS, other_id,
                        base64.b64encode(b"\x02" * 32).decode("ascii"))
    payload = json.loads(_signature(signing_key, raw))
    payload["signatures"] = [{"key_id": payload["key_id"], "signature": payload["signature"]}]
    payload["key_id"] = other_id
    payload["signature"] = "!!!pas-base64!!!"
    assert verify_signature(raw, json.dumps(payload).encode()) == payload["signatures"][0]["key_id"]


# ── Catalogue signé ────────────────────────────────────────────────────────
def _catalog_data(manifest_bytes: bytes, *, generated_at: str = "2026-12-06T12:00:00Z",
                  manifest_url: str = LATEST_MANIFEST_URL, **overrides) -> dict[str, object]:
    data = build_catalog(
        manifest_bytes, json.loads(manifest_bytes),
        generated_at=generated_at, manifest_url=manifest_url)
    data.update(overrides)
    return data


def _signed_catalog(key: Ed25519PrivateKey, manifest_bytes: bytes, **kwargs) -> tuple[bytes, bytes]:
    raw = json.dumps(_catalog_data(manifest_bytes, **kwargs), sort_keys=True).encode("utf-8")
    return raw, _signature(key, raw)


def _feed_bytes(*tags: str) -> bytes:
    entries = "".join(
        "<entry><updated>2026-12-06T12:00:00Z</updated>"
        f'<link rel="alternate" type="text/html" '
        f'href="https://github.com/{REPOSITORY}/releases/tag/{tag}" /></entry>'
        for tag in tags)
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<feed xmlns="http://www.w3.org/2005/Atom">' + entries + '</feed>').encode("utf-8")


def test_catalog_parses_a_valid_signed_fresh_catalog(signing_key):
    manifest_bytes, _ = _signed_manifest(signing_key)
    raw, signature = _signed_catalog(signing_key, manifest_bytes)
    catalog = parse_catalog(raw, signature, now=NOW, expected_manifest_url=LATEST_MANIFEST_URL)
    assert catalog.version == "0.3.0"
    assert catalog.manifest_sha256 == hashlib.sha256(manifest_bytes).hexdigest()


@pytest.mark.parametrize(("generated_at", "code"), [
    ("2026-12-05T11:59:00Z", "catalog_stale"),
    ("2026-12-06T12:10:00Z", "catalog_future"),
])
def test_catalog_rejects_stale_or_future_catalog(signing_key, generated_at, code):
    manifest_bytes, _ = _signed_manifest(signing_key)
    raw, signature = _signed_catalog(signing_key, manifest_bytes, generated_at=generated_at)
    with pytest.raises(UpdateError) as error:
        parse_catalog(raw, signature, now=NOW, expected_manifest_url=LATEST_MANIFEST_URL)
    assert error.value.code == code


def test_catalog_manifest_hash_and_repository_are_bound(signing_key):
    manifest_bytes, _ = _signed_manifest(signing_key)
    raw, signature = _signed_catalog(signing_key, manifest_bytes)
    catalog = parse_catalog(raw, signature, now=NOW, expected_manifest_url=LATEST_MANIFEST_URL)
    with pytest.raises(ManifestError) as error:
        verify_catalog_manifest(catalog, manifest_bytes + b" ")
    assert error.value.code == "catalog_manifest_mismatch"
    bad = _catalog_data(manifest_bytes, repository="autre/depot")
    bad_raw = json.dumps(bad, sort_keys=True).encode()
    with pytest.raises(ManifestError) as error:
        parse_catalog(bad_raw, _signature(signing_key, bad_raw), now=NOW,
                      expected_manifest_url=LATEST_MANIFEST_URL)
    assert error.value.code == "catalog_repository_mismatch"


def test_catalog_rejects_invalid_limits_url_and_tag(signing_key):
    manifest_bytes, _ = _signed_manifest(signing_key)
    for override, code in [
        ({"max_age_seconds": 90000}, "catalog_max_age_invalid"),
        ({"manifest_url": "https://example.invalid/update.json"}, "catalog_manifest_url_mismatch"),
        ({"tag": "v0.3.1"}, "catalog_tag_mismatch"),
    ]:
        bad = _catalog_data(manifest_bytes, **override)
        raw = json.dumps(bad, sort_keys=True).encode()
        with pytest.raises(UpdateError) as error:
            parse_catalog(raw, _signature(signing_key, raw), now=NOW,
                          expected_manifest_url=LATEST_MANIFEST_URL)
        assert error.value.code == code


def test_service_uses_signed_catalog_when_configured(tmp_path, signing_key):
    manifest_bytes, signature = _signed_manifest(signing_key)
    catalog_raw, catalog_sig = _signed_catalog(signing_key, manifest_bytes)
    routes = Routes({
        LATEST_MANIFEST_URL: manifest_bytes,
        LATEST_MANIFEST_URL + ".sig": signature,
        CATALOG_URL: catalog_raw,
        CATALOG_URL + ".sig": catalog_sig,
    })
    service = _service(tmp_path, routes, catalog_url=CATALOG_URL)
    result = service.check(manual=True)
    assert result is not None and result.manifest.version_text == "0.3.0"
    assert [url for url, _headers in routes.requests] == [
        CATALOG_URL, CATALOG_URL + ".sig", LATEST_MANIFEST_URL, LATEST_MANIFEST_URL + ".sig"]


def test_service_fails_closed_when_configured_catalog_is_stale(tmp_path, signing_key):
    manifest_bytes, signature = _signed_manifest(signing_key)
    stale_raw, stale_sig = _signed_catalog(
        signing_key, manifest_bytes, generated_at="2026-12-04T12:00:00Z")
    routes = Routes({
        LATEST_MANIFEST_URL: manifest_bytes,
        LATEST_MANIFEST_URL + ".sig": signature,
        CATALOG_URL: stale_raw,
        CATALOG_URL + ".sig": stale_sig,
    })
    service = _service(tmp_path, routes, catalog_url=CATALOG_URL)
    with pytest.raises(UpdateError) as error:
        service.check(manual=True)
    assert error.value.code == "catalog_stale"


def test_service_does_not_request_catalog_when_disabled(tmp_path, signing_key):
    manifest_bytes, signature = _signed_manifest(signing_key)
    routes = Routes({
        LATEST_MANIFEST_URL: manifest_bytes,
        LATEST_MANIFEST_URL + ".sig": signature,
    })
    service = _service(tmp_path, routes)
    assert service.catalog_url is None
    assert service.check(manual=True) is not None
    assert [url for url, _headers in routes.requests] == [
        LATEST_MANIFEST_URL, LATEST_MANIFEST_URL + ".sig"]


def test_service_uses_catalog_configured_by_environment(tmp_path, signing_key, monkeypatch):
    manifest_bytes, signature = _signed_manifest(signing_key)
    catalog_raw, catalog_sig = _signed_catalog(signing_key, manifest_bytes)
    routes = Routes({
        LATEST_MANIFEST_URL: manifest_bytes,
        LATEST_MANIFEST_URL + ".sig": signature,
        CATALOG_URL: catalog_raw,
        CATALOG_URL + ".sig": catalog_sig,
    })
    monkeypatch.setenv(service_mod.CATALOG_URL_ENV, CATALOG_URL)
    service = _service(tmp_path, routes, catalog_url=None)
    result = service.check(manual=True)
    assert result is not None and result.manifest.version_text == "0.3.0"
    assert [url for url, _headers in routes.requests] == [
        CATALOG_URL, CATALOG_URL + ".sig", LATEST_MANIFEST_URL, LATEST_MANIFEST_URL + ".sig"]


def test_service_requests_default_catalog_without_env(tmp_path, signing_key, monkeypatch):
    monkeypatch.delenv(service_mod.CATALOG_URL_ENV, raising=False)
    manifest_bytes, signature = _signed_manifest(signing_key)
    catalog_raw, catalog_sig = _signed_catalog(signing_key, manifest_bytes)
    routes = Routes({
        LATEST_MANIFEST_URL: manifest_bytes,
        LATEST_MANIFEST_URL + ".sig": signature,
        LATEST_CATALOG_URL: catalog_raw,
        LATEST_CATALOG_URL + ".sig": catalog_sig,
    })
    service = _service(tmp_path, routes, catalog_url=None)
    assert service.catalog_url == LATEST_CATALOG_URL
    result = service.check(manual=True)
    assert result is not None and result.manifest.version_text == "0.3.0"
    assert [url for url, _headers in routes.requests] == [
        LATEST_CATALOG_URL, LATEST_CATALOG_URL + ".sig",
        LATEST_MANIFEST_URL, LATEST_MANIFEST_URL + ".sig"]


def test_service_rejects_a_stale_default_catalog(tmp_path, signing_key, monkeypatch):
    monkeypatch.delenv(service_mod.CATALOG_URL_ENV, raising=False)
    manifest_bytes, signature = _signed_manifest(signing_key)
    stale_raw, stale_sig = _signed_catalog(
        signing_key, manifest_bytes, generated_at="2026-12-04T12:00:00Z")
    routes = Routes({
        LATEST_MANIFEST_URL: manifest_bytes,
        LATEST_MANIFEST_URL + ".sig": signature,
        LATEST_CATALOG_URL: stale_raw,
        LATEST_CATALOG_URL + ".sig": stale_sig,
        FEED_URL: _feed_bytes("v0.3.0"),
    })
    service = _service(tmp_path, routes, catalog_url=None)
    with pytest.raises(UpdateError) as error:
        service.check(manual=True)
    assert error.value.code == "catalog_stale"
    assert [url for url, _headers in routes.requests] == [
        LATEST_CATALOG_URL, LATEST_CATALOG_URL + ".sig"]


def test_service_rejects_a_future_default_catalog(tmp_path, signing_key, monkeypatch):
    monkeypatch.delenv(service_mod.CATALOG_URL_ENV, raising=False)
    manifest_bytes, signature = _signed_manifest(signing_key)
    future_raw, future_sig = _signed_catalog(
        signing_key, manifest_bytes, generated_at="2026-12-06T12:10:00Z")
    routes = Routes({
        LATEST_MANIFEST_URL: manifest_bytes,
        LATEST_MANIFEST_URL + ".sig": signature,
        LATEST_CATALOG_URL: future_raw,
        LATEST_CATALOG_URL + ".sig": future_sig,
        FEED_URL: _feed_bytes("v0.3.0"),
    })
    service = _service(tmp_path, routes, catalog_url=None)
    with pytest.raises(UpdateError) as error:
        service.check(manual=True)
    assert error.value.code == "catalog_future"


@pytest.mark.parametrize("missing", ["catalog", "signature"])
def test_service_rejects_a_missing_default_catalog(
        tmp_path, signing_key, monkeypatch, missing):
    monkeypatch.delenv(service_mod.CATALOG_URL_ENV, raising=False)
    manifest_bytes, signature = _signed_manifest(signing_key)
    routes = Routes({
        LATEST_MANIFEST_URL: manifest_bytes,
        LATEST_MANIFEST_URL + ".sig": signature,
        FEED_URL: _feed_bytes("v0.3.0"),
    })
    if missing == "signature":
        raw, _sig = _signed_catalog(signing_key, manifest_bytes)
        routes.routes[LATEST_CATALOG_URL] = raw
    service = _service(tmp_path, routes, catalog_url=None)
    with pytest.raises(UpdateError) as error:
        service.check(manual=True)
    assert error.value.code == "catalog_missing"
    requested = [url for url, _headers in routes.requests]
    expected_prefix = [LATEST_CATALOG_URL]
    if missing == "signature":
        expected_prefix.append(LATEST_CATALOG_URL + ".sig")
    assert requested == expected_prefix


def test_service_rejects_an_old_manifest_when_default_catalog_is_missing(
        tmp_path, signing_key, monkeypatch):
    monkeypatch.delenv(service_mod.CATALOG_URL_ENV, raising=False)
    manifest_bytes, signature = _signed_manifest(signing_key)
    routes = Routes({
        LATEST_MANIFEST_URL: manifest_bytes,
        LATEST_MANIFEST_URL + ".sig": signature,
        FEED_URL: _feed_bytes("v0.4.0", "v0.3.0"),
    })
    prefs = Prefs()
    service = _service(tmp_path, routes, catalog_url=None, prefs=prefs)
    with pytest.raises(UpdateError) as error:
        service.check(manual=True)
    assert error.value.code == "catalog_missing"
    assert "updates.highest_seen" not in prefs.values
    assert "updates.highest_published_at" not in prefs.values


def test_service_reports_an_unreadable_release_feed_without_hiding_it(
        tmp_path, signing_key, monkeypatch):
    monkeypatch.delenv(service_mod.CATALOG_URL_ENV, raising=False)
    manifest_bytes, signature = _signed_manifest(signing_key)
    stale_raw, stale_sig = _signed_catalog(
        signing_key, manifest_bytes, generated_at="2026-12-04T12:00:00Z")
    routes = Routes({
        LATEST_MANIFEST_URL: manifest_bytes,
        LATEST_MANIFEST_URL + ".sig": signature,
        LATEST_CATALOG_URL: stale_raw,
        LATEST_CATALOG_URL + ".sig": stale_sig,
        FEED_URL: b"<html>pas un flux</html>",
    })
    service = _service(tmp_path, routes, catalog_url=None)
    manifest = parse_manifest(manifest_bytes, signature)
    with pytest.raises(UpdateError) as error:
        service._verify_manifest_is_latest(
            manifest, UpdateError("catalogue manquant", code="catalog_missing"))
    assert error.value.code == "releases_feed_invalid"


def test_service_rejects_a_stale_manifest_when_default_catalog_is_stale(
        tmp_path, signing_key, monkeypatch):
    """Profil vierge : un ancien couple catalogue + manifeste rejoué est refusé."""
    monkeypatch.delenv(service_mod.CATALOG_URL_ENV, raising=False)
    manifest_bytes, signature = _signed_manifest(signing_key)
    stale_raw, stale_sig = _signed_catalog(
        signing_key, manifest_bytes, generated_at="2026-12-04T12:00:00Z")
    routes = Routes({
        LATEST_MANIFEST_URL: manifest_bytes,
        LATEST_MANIFEST_URL + ".sig": signature,
        LATEST_CATALOG_URL: stale_raw,
        LATEST_CATALOG_URL + ".sig": stale_sig,
        FEED_URL: _feed_bytes("v0.4.0", "v0.3.0"),
    })
    prefs = Prefs()
    service = _service(tmp_path, routes, catalog_url=None, prefs=prefs)
    with pytest.raises(UpdateError) as error:
        service.check(manual=True)
    assert error.value.code == "catalog_stale"
    assert "updates.highest_seen" not in prefs.values
    assert "updates.highest_published_at" not in prefs.values


def test_service_auto_catalog_still_rejects_invalid_signature(tmp_path, signing_key, monkeypatch):
    monkeypatch.delenv(service_mod.CATALOG_URL_ENV, raising=False)
    manifest_bytes, signature = _signed_manifest(signing_key)
    stale_raw, _stale_sig = _signed_catalog(
        signing_key, manifest_bytes, generated_at="2026-12-04T12:00:00Z")
    other_key = Ed25519PrivateKey.generate()
    _bad_sig = _signature(other_key, stale_raw)
    routes = Routes({
        LATEST_MANIFEST_URL: manifest_bytes,
        LATEST_MANIFEST_URL + ".sig": signature,
        LATEST_CATALOG_URL: stale_raw,
        LATEST_CATALOG_URL + ".sig": _bad_sig,
    })
    service = _service(tmp_path, routes, catalog_url=None)
    with pytest.raises(UpdateError):
        service.check(manual=True)
    assert not any(url.startswith(LATEST_MANIFEST_URL) for url, _headers in routes.requests)


def test_service_auto_catalog_still_rejects_manifest_binding_mismatch(tmp_path, signing_key,
                                                                     monkeypatch):
    monkeypatch.delenv(service_mod.CATALOG_URL_ENV, raising=False)
    manifest_bytes, signature = _signed_manifest(signing_key)
    other_manifest, other_signature = _signed_manifest(signing_key, version="0.4.0")
    stale_raw, stale_sig = _signed_catalog(
        signing_key, other_manifest, generated_at="2026-12-06T12:00:00Z")
    routes = Routes({
        LATEST_MANIFEST_URL: manifest_bytes,
        LATEST_MANIFEST_URL + ".sig": signature,
        LATEST_CATALOG_URL: stale_raw,
        LATEST_CATALOG_URL + ".sig": stale_sig,
    })
    service = _service(tmp_path, routes, catalog_url=None)
    with pytest.raises(ManifestError) as error:
        service.check(manual=True)
    assert error.value.code == "catalog_manifest_mismatch"


def test_service_fails_closed_when_explicit_catalog_signature_is_missing(tmp_path, signing_key):
    manifest_bytes, signature = _signed_manifest(signing_key)
    catalog_raw, _catalog_sig = _signed_catalog(signing_key, manifest_bytes)
    routes = Routes({
        LATEST_MANIFEST_URL: manifest_bytes,
        LATEST_MANIFEST_URL + ".sig": signature,
        CATALOG_URL: catalog_raw,
    })
    service = _service(tmp_path, routes, catalog_url=CATALOG_URL)
    with pytest.raises(UpdateError) as error:
        service.check(manual=True)
    assert error.value.code == "catalog_missing"
    assert not any(url.startswith(LATEST_MANIFEST_URL) for url, _headers in routes.requests)


def test_service_empty_env_disables_catalog(tmp_path, signing_key, monkeypatch):
    monkeypatch.setenv(service_mod.CATALOG_URL_ENV, "   ")
    manifest_bytes, signature = _signed_manifest(signing_key)
    routes = Routes({
        LATEST_MANIFEST_URL: manifest_bytes,
        LATEST_MANIFEST_URL + ".sig": signature,
    })
    service = _service(tmp_path, routes, catalog_url=None)
    assert service.catalog_url is None
    assert service.check(manual=True) is not None
    assert [url for url, _headers in routes.requests] == [
        LATEST_MANIFEST_URL, LATEST_MANIFEST_URL + ".sig"]


def test_service_fails_closed_when_the_configured_catalog_is_missing(tmp_path, signing_key):
    manifest_bytes, signature = _signed_manifest(signing_key)
    routes = Routes({
        LATEST_MANIFEST_URL: manifest_bytes,
        LATEST_MANIFEST_URL + ".sig": signature,
    })
    service = _service(tmp_path, routes, catalog_url=CATALOG_URL)
    with pytest.raises(UpdateError) as error:
        service.check(manual=True)
    assert error.value.code == "catalog_missing"
    assert not any(url.startswith(LATEST_MANIFEST_URL) for url, _headers in routes.requests)


def test_check_refuses_an_asset_key_of_another_install_kind(tmp_path, signing_key):
    manifest_bytes, signature = _signed_manifest(signing_key)
    routes = Routes({
        LATEST_MANIFEST_URL: manifest_bytes,
        LATEST_MANIFEST_URL + ".sig": signature,
    })
    service = _service(tmp_path, routes,
                       target=InstallTarget(InstallKind.RPM, "linux-x64-appimage"))
    result = service.check(manual=True)
    assert result is not None and result.asset is None and result.url is None


def test_download_refuses_a_target_kind_incompatible_with_the_asset(tmp_path, signing_key):
    result, asset = _result(tmp_path, signing_key)
    target = InstallTarget(InstallKind.RPM, "linux-x64-appimage")
    wrong = CheckResult(manifest=result.manifest, target=target, asset=asset,
                        url=result.url, current_version="0.2.1")
    service = _service(tmp_path, Routes({}))
    with pytest.raises(DownloadError) as error:
        service.download(wrong)
    assert error.value.code == "download_asset_mismatch"


# ── Résultat et cache privé ────────────────────────────────────────────────
def test_outcome_roundtrip_private_permissions_and_clear(tmp_path):
    cache = tmp_path / "cache"
    write_update_outcome(cache, "0.3.0", "failed", "disque plein", now=NOW)
    outcome = read_update_outcome(cache)
    assert outcome is not None
    assert outcome["status"] == "failed" and outcome["message"] == "disque plein"
    if os.name == "posix":
        assert stat.S_IMODE((cache / "last-result.json").stat().st_mode) == 0o600
        assert stat.S_IMODE(cache.stat().st_mode) == 0o700
    (cache / "last-result.json").unlink()
    assert read_update_outcome(cache) is None


@POSIX_ONLY
def test_outcome_rejects_symlink_file_and_symlink_cache(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir(mode=0o700)
    victim = tmp_path / "victim.json"
    victim.write_text("pas touche", encoding="utf-8")
    (cache / "last-result.json").symlink_to(victim)
    assert read_update_outcome(cache) is None
    write_update_outcome(cache, "0.3.0", "done", now=NOW)
    assert victim.read_text(encoding="utf-8") == "pas touche"
    assert not (cache / "last-result.json").is_symlink()

    link_root = tmp_path / "link-cache"
    link_root.symlink_to(cache, target_is_directory=True)
    with pytest.raises(OSError):
        write_update_outcome(link_root, "0.3.1", "done", now=NOW)


def test_outcome_ignores_invalid_version_or_status(tmp_path):
    cache = tmp_path / "cache"
    write_update_outcome(cache, "../0.3.0", "done")
    write_update_outcome(cache, "0.3.0", "peut-etre")
    assert read_update_outcome(cache) is None


@POSIX_ONLY
def test_clear_update_cache_removes_all_entries_without_following_symlinks(tmp_path):
    cache = tmp_path / "cache"
    version = cache / "0.6.0"
    version.mkdir(parents=True)
    (version / "paquet").write_bytes(b"x")
    (version / "paquet.part").write_bytes(b"y")
    (cache / ".0.6.0.lock").write_bytes(b"0")
    write_update_outcome(cache, "0.6.0", "started", now=NOW)
    victim_dir = tmp_path / "victime"
    victim_dir.mkdir()
    (victim_dir / "garde.txt").write_text("intact", encoding="utf-8")
    (cache / "lien-dossier").symlink_to(victim_dir, target_is_directory=True)
    victim_file = tmp_path / "victime.txt"
    victim_file.write_text("intact", encoding="utf-8")
    (cache / "lien-fichier").symlink_to(victim_file)

    clear_update_cache(cache)

    assert list(cache.iterdir()) == []
    assert (victim_dir / "garde.txt").read_text(encoding="utf-8") == "intact"
    assert victim_file.read_text(encoding="utf-8") == "intact"
    clear_update_cache(tmp_path / "absent")
    link_root = tmp_path / "lien-cache"
    link_root.symlink_to(cache, target_is_directory=True)
    (cache / "temoin").write_text("x", encoding="utf-8")
    clear_update_cache(link_root)
    assert (cache / "temoin").is_file()


@POSIX_ONLY
def test_remove_cached_version_only_removes_that_version_and_keeps_outcome(tmp_path):
    cache = tmp_path / "cache"
    version_dir = cache / "0.6.0"
    version_dir.mkdir(parents=True)
    (version_dir / "Azimut-0.6.0-linux-x86_64.rpm").write_bytes(b"x")
    (version_dir / "reste.part").write_bytes(b"y")
    (cache / ".0.6.0.lock").write_bytes(b"0")
    future = cache / "0.7.0"
    future.mkdir()
    (future / "paquet").write_bytes(b"z")
    write_update_outcome(cache, "0.6.0", "done", now=NOW)

    remove_cached_version(cache, "0.6.0")

    assert not version_dir.exists()
    assert (cache / ".0.6.0.lock").is_file()
    assert (future / "paquet").is_file()
    assert read_update_outcome(cache) is not None
    remove_cached_version(cache, "../0.7.0")
    remove_cached_version(cache, "0.7.0/..")
    assert (future / "paquet").is_file()
    remove_cached_version(tmp_path / "absent", "0.6.0")


def test_service_startup_prunes_package_of_installed_version(tmp_path):
    cache = tmp_path / "cache"
    installed = cache / "0.2.1"
    installed.mkdir(parents=True)
    (installed / "paquet").write_bytes(b"x")
    future = cache / "0.3.0"
    future.mkdir()
    (future / "paquet").write_bytes(b"x")

    _service(tmp_path, Routes({}))

    assert not installed.exists()
    assert (future / "paquet").is_file()


@POSIX_ONLY
def test_verify_file_refuses_symlinks(tmp_path):
    target = tmp_path / "real.bin"
    target.write_bytes(BODY)
    link = tmp_path / "link.bin"
    link.symlink_to(target)
    digest = hashlib.sha256(BODY).hexdigest()
    assert verify_file(target, len(BODY), digest) is True
    assert verify_file(link, len(BODY), digest) is False


@POSIX_ONLY
def test_download_refuses_symlinked_cache_root(tmp_path, signing_key):
    result, asset = _result(tmp_path, signing_key)
    real = tmp_path / "real-cache"
    real.mkdir()
    link = tmp_path / "cache-link"
    link.symlink_to(real, target_is_directory=True)
    service = _service(tmp_path, Routes({}), cache=link)
    with pytest.raises(DownloadError) as error:
        service.download(result)
    assert error.value.code in ("download_lock_inaccessible", "download_dir_inaccessible")
    assert list(real.iterdir()) == []


@POSIX_ONLY
def test_download_removes_symlink_part_and_dest_without_touching_victims(tmp_path, signing_key):
    result, asset = _result(tmp_path, signing_key)
    cache = tmp_path / "cache"
    version_dir = cache / "0.3.0"
    version_dir.mkdir(parents=True)
    victim = tmp_path / "victime.txt"
    victim.write_text("intact", encoding="utf-8")
    part = version_dir / (asset.name + ".part")
    part.symlink_to(victim)
    dest = version_dir / asset.name
    dest.symlink_to(victim)
    url = build_asset_url(result.manifest.tag, asset.name)
    routes = Routes({url: lambda _headers: FakeResponse(BODY, url, headers={
        "Content-Length": str(len(BODY))})})
    service = _service(tmp_path, routes, cache=cache)
    downloaded = service.download(result)
    assert downloaded.read_bytes() == BODY
    assert victim.read_text(encoding="utf-8") == "intact"
    assert not part.is_symlink() and not dest.is_symlink()


# ── Réseau et téléchargement ───────────────────────────────────────────────
def test_fetch_rejects_unexpected_content_encoding(tmp_path):
    routes = Routes({LATEST_MANIFEST_URL: lambda _headers: FakeResponse(
        b"{}", LATEST_MANIFEST_URL, headers={"Content-Encoding": "gzip"})})
    service = _service(tmp_path, routes)
    with pytest.raises(NetworkError) as error:
        service._fetch(LATEST_MANIFEST_URL, 1024)
    assert error.value.code == "net_content_encoding"


def test_fetch_maps_incomplete_read_and_http_exception(tmp_path):
    import http.client

    class IncompleteResponse(FakeResponse):
        def read(self, amount: int = -1) -> bytes:
            raise http.client.IncompleteRead(b"", 10)

    class BrokenResponse(FakeResponse):
        def read(self, amount: int = -1) -> bytes:
            raise http.client.BadStatusLine("x")

    for response, code in [(IncompleteResponse(url=LATEST_MANIFEST_URL),
                            "net_response_incomplete"),
                           (BrokenResponse(url=LATEST_MANIFEST_URL),
                            "net_response_unreadable")]:
        service = _service(tmp_path, Routes({LATEST_MANIFEST_URL: lambda _h, r=response: r}))
        with pytest.raises(NetworkError) as error:
            service._fetch(LATEST_MANIFEST_URL, 1024)
        assert error.value.code == code


def test_download_resumes_after_incomplete_read_and_saves_partial(tmp_path, signing_key):
    result, asset = _result(tmp_path, signing_key)
    url = build_asset_url(result.manifest.tag, asset.name)
    calls: list[dict[str, str]] = []

    class PartialResponse(FakeResponse):
        def read(self, amount: int = -1) -> bytes:
            self.close()
            raise __import__("http.client").client.IncompleteRead(BODY[:17], len(BODY) - 17)

    def handler(headers: dict[str, str]):
        calls.append(dict(headers))
        if len(calls) == 1:
            return PartialResponse(url=url, status=200,
                                   headers={"Content-Length": str(len(BODY))})
        assert headers.get("Range") == f"bytes={17}-"
        start = 17
        return FakeResponse(BODY[start:], url, status=206, headers={
            "Content-Range": f"bytes {start}-{len(BODY) - 1}/{len(BODY)}",
            "Content-Length": str(len(BODY) - start),
        })

    service = _service(tmp_path, Routes({url: handler}), retry_delays=(0.0,))
    downloaded = service.download(result)
    assert downloaded.read_bytes() == BODY
    assert len(calls) == 2
    assert calls[0].get("Accept-Encoding") == "identity"
    assert calls[1].get("Accept-Encoding") == "identity"


def test_download_accepts_incomplete_read_that_completes_the_file(tmp_path, signing_key):
    import http.client

    result, asset = _result(tmp_path, signing_key)
    url = build_asset_url(result.manifest.tag, asset.name)
    calls: list[dict[str, str]] = []

    class ExactPartialResponse(FakeResponse):
        def read(self, amount: int = -1) -> bytes:
            raise http.client.IncompleteRead(BODY, 0)

    def handler(headers: dict[str, str]):
        calls.append(dict(headers))
        return ExactPartialResponse(url=url, status=200,
                                    headers={"Content-Length": str(len(BODY))})

    service = _service(tmp_path, Routes({url: handler}), retry_delays=(0.0,))
    downloaded = service.download(result)
    assert downloaded.read_bytes() == BODY
    assert len(calls) == 1
    assert "Range" not in calls[0]


def test_download_pauses_after_repeated_network_failures(tmp_path, signing_key):
    result, _asset = _result(tmp_path, signing_key)
    attempts = 0

    def failing(_url: str, _headers: dict[str, str], _timeout: float):
        nonlocal attempts
        attempts += 1
        raise urllib.error.URLError("coupure")

    service = _service(tmp_path, failing, retry_delays=(0.0,) * 7)
    with pytest.raises(DownloadError) as error:
        service.download(result)
    assert error.value.code == "download_paused"
    assert attempts == 8


def test_download_pauses_when_the_server_only_adds_tiny_progress(tmp_path, signing_key):
    body = b"x" * 64
    raw, signature = _signed_manifest(signing_key, body=body)
    manifest = parse_manifest(raw, signature)
    asset = manifest.assets["linux-x64-appimage"]
    result = CheckResult(
        manifest=manifest,
        target=InstallTarget(InstallKind.APPIMAGE, "linux-x64-appimage"),
        asset=asset, url=build_asset_url(manifest.tag, asset.name), current_version="0.2.1")
    calls = 0

    def handler(_headers):
        nonlocal calls
        calls += 1
        # Une réponse 200 sans Content-Length : le serveur ignore Range et livre un octet
        # de plus à chaque tentative, sans jamais terminer.
        return FakeResponse(body[:min(calls, len(body))], result.url, status=200)

    service = _service(tmp_path, Routes({result.url: handler}), retry_delays=(0.0,) * 100)
    with pytest.raises(DownloadError) as error:
        service.download(result)
    assert error.value.code == "download_paused"
    assert calls == 8


def test_download_cancel_during_retry_wait(tmp_path, signing_key):
    import threading

    result, _asset = _result(tmp_path, signing_key)
    cancel = threading.Event()

    def failing(_url: str, _headers: dict[str, str], _timeout: float):
        raise NetworkError("coupure", code="download_network_interrupted")

    service = _service(tmp_path, failing, retry_delays=(5.0,))
    threading.Timer(0.05, cancel.set).start()
    started = time.monotonic()
    with pytest.raises(service_mod.CancelledError) as error:
        service.download(result, cancel=cancel)
    assert error.value.code == "download_cancelled"
    assert time.monotonic() - started < 2.0


def test_validated_download_rejects_asset_and_url_mismatch(tmp_path, signing_key):
    result, asset = _result(tmp_path, signing_key)
    service = _service(tmp_path, Routes({}))
    bad_url = CheckResult(manifest=result.manifest, target=result.target, asset=asset,
                          url="https://example.invalid/file", current_version="0.2.1")
    with pytest.raises(DownloadError) as error:
        service.download(bad_url)
    assert error.value.code == "download_url_mismatch"
    other = Asset(name=asset.name, size=asset.size + 1, sha256=asset.sha256)
    bad_asset = CheckResult(manifest=result.manifest, target=result.target, asset=other,
                            url=result.url, current_version="0.2.1")
    with pytest.raises(DownloadError) as error:
        service.download(bad_asset)
    assert error.value.code == "download_asset_mismatch"


# ── Application transactionnelle ──────────────────────────────────────────
def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@POSIX_ONLY
def test_replace_file_transactionally_keeps_backup_until_verified(tmp_path):
    target = tmp_path / "Azimut.AppImage"
    target.write_bytes(b"ancienne version")
    target.chmod(0o755)
    source = tmp_path / "new.AppImage"
    source.write_bytes(BODY)
    result = replace_file_transactionally(
        source, target, expected_size=len(BODY), expected_sha256=_digest(BODY))
    assert result == target.resolve()
    assert target.read_bytes() == BODY
    assert os.access(target, os.X_OK)
    assert not list(tmp_path.glob("Azimut.AppImage.bak-*"))


def test_replace_file_keeps_target_present_during_atomic_swap(tmp_path, monkeypatch):
    target = tmp_path / "Azimut.AppImage"
    target.write_bytes(b"ancienne version")
    source = tmp_path / "new.AppImage"
    source.write_bytes(BODY)
    seen: list[bool] = []

    def observe_replace(src, dst):
        seen.append(dst.exists())
        os.replace(src, dst)

    monkeypatch.setattr(apply_mod, "_replace_with_retry", observe_replace)
    replace_file_transactionally(source, target, expected_size=len(BODY),
                                 expected_sha256=_digest(BODY))
    assert seen == [True]
    assert target.read_bytes() == BODY


@POSIX_ONLY
def test_apply_appimage_update_renames_to_new_version(tmp_path):
    old = tmp_path / "Azimut-0.5.0-linux-x86_64.AppImage"
    old.write_bytes(b"ancienne version")
    old.chmod(0o755)
    source = tmp_path / "cache" / "Azimut-0.6.0-linux-x86_64.AppImage"
    source.parent.mkdir()
    source.write_bytes(BODY)
    new = tmp_path / "Azimut-0.6.0-linux-x86_64.AppImage"
    result = apply_appimage_update(
        source, old, expected_size=len(BODY), expected_sha256=_digest(BODY),
        new_name=new.name)
    assert result == new.resolve()
    assert new.read_bytes() == BODY
    assert os.access(new, os.X_OK)
    assert not old.exists()
    assert not list(tmp_path.glob(".*.new-*"))
    assert not list(tmp_path.glob("*.bak-*"))


@POSIX_ONLY
def test_apply_appimage_update_keeps_name_when_unchanged(tmp_path):
    target = tmp_path / "Azimut-0.6.0-linux-x86_64.AppImage"
    target.write_bytes(b"ancienne version")
    source = tmp_path / "cache" / "Azimut-0.6.0-linux-x86_64.AppImage"
    source.parent.mkdir()
    source.write_bytes(BODY)
    result = apply_appimage_update(
        source, target, expected_size=len(BODY), expected_sha256=_digest(BODY),
        new_name=target.name)
    assert result == target.resolve()
    assert target.read_bytes() == BODY
    assert not list(tmp_path.glob("*.bak-*"))


@POSIX_ONLY
def test_apply_appimage_update_rejects_unsafe_new_name(tmp_path):
    target = tmp_path / "Azimut.AppImage"
    target.write_bytes(b"ancienne version")
    source = tmp_path / "new.AppImage"
    source.write_bytes(BODY)
    for bad in ("../evasion.AppImage", "sous/dossier.AppImage", "..", ""):
        with pytest.raises(UpdateApplyError) as error:
            apply_appimage_update(source, target, expected_size=len(BODY),
                                  expected_sha256=_digest(BODY), new_name=bad)
        assert error.value.code == "apply_source_invalid"
    assert target.read_bytes() == b"ancienne version"
    assert not (tmp_path.parent / "evasion.AppImage").exists()


@POSIX_ONLY
def test_apply_appimage_update_maintains_alias_and_rewrites_shortcuts(tmp_path):
    apps = tmp_path / "Mes Applications"
    old = apps / "Azimut-0.5.0-linux-x86_64.AppImage"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"ancienne version")
    old.chmod(0o755)
    source = tmp_path / "cache" / "Azimut-0.6.0-linux-x86_64.AppImage"
    source.parent.mkdir()
    source.write_bytes(BODY)
    new = apps / "Azimut-0.6.0-linux-x86_64.AppImage"
    alias = apps / "Azimut.AppImage"
    home = Path.home()
    desktop = home / "Desktop"
    desktop.mkdir(parents=True)
    entry = desktop / "azimut.desktop"
    entry.write_text(
        "[Desktop Entry]\nType=Application\nName=Azimut\n"
        f'Exec="{old}" %F\nTryExec={old}\nIcon=azimut\n', encoding="utf-8")
    menu_dir = home / ".local" / "share" / "applications"
    menu_dir.mkdir(parents=True)
    menu = menu_dir / "azimut-menu.desktop"
    menu.write_text(
        f'[Desktop Entry]\nExec=env FOO=1 "{old}" --flag\n', encoding="utf-8")
    other = menu_dir / "autre.desktop"
    other.write_text("[Desktop Entry]\nExec=/usr/bin/autre\n", encoding="utf-8")

    result = apply_appimage_update(
        source, old, expected_size=len(BODY), expected_sha256=_digest(BODY),
        new_name=new.name)

    assert result == new.resolve()
    assert alias.is_symlink()
    assert os.readlink(alias) == new.name
    assert alias.resolve() == new.resolve()
    assert entry.read_text(encoding="utf-8") == (
        "[Desktop Entry]\nType=Application\nName=Azimut\n"
        f'Exec="{alias}" %F\nTryExec={alias}\nIcon=azimut\n')
    assert menu.read_text(encoding="utf-8") == (
        f'[Desktop Entry]\nExec=env FOO=1 "{alias}" --flag\n')
    assert other.read_text(encoding="utf-8") == (
        "[Desktop Entry]\nExec=/usr/bin/autre\n")
    assert not list(apps.glob(".*.tmp"))


@POSIX_ONLY
def test_apply_appimage_update_keeps_foreign_alias_and_uses_real_path(tmp_path):
    apps = tmp_path / "apps"
    old = apps / "Azimut-0.5.0-linux-x86_64.AppImage"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"ancienne version")
    old.chmod(0o755)
    alias = apps / "Azimut.AppImage"
    alias.write_bytes(b"fichier perso")
    source = tmp_path / "cache" / "Azimut-0.6.0-linux-x86_64.AppImage"
    source.parent.mkdir()
    source.write_bytes(BODY)
    new = apps / "Azimut-0.6.0-linux-x86_64.AppImage"
    desktop = Path.home() / "Desktop"
    desktop.mkdir(parents=True)
    entry = desktop / "azimut.desktop"
    entry.write_text(f"[Desktop Entry]\nExec={old}\n", encoding="utf-8")

    result = apply_appimage_update(
        source, old, expected_size=len(BODY), expected_sha256=_digest(BODY),
        new_name=new.name)

    assert result == new.resolve()
    assert alias.is_file() and not alias.is_symlink()
    assert alias.read_bytes() == b"fichier perso"
    assert entry.read_text(encoding="utf-8") == f"[Desktop Entry]\nExec={new}\n"


@POSIX_ONLY
def test_apply_appimage_update_repoints_existing_alias(tmp_path):
    apps = tmp_path / "apps"
    old = apps / "Azimut-0.5.0-linux-x86_64.AppImage"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"ancienne version")
    old.chmod(0o755)
    alias = apps / "Azimut.AppImage"
    alias.symlink_to(old.name)
    desktop = Path.home() / "Desktop"
    desktop.mkdir(parents=True)
    entry = desktop / "azimut.desktop"
    entry.write_text(f"[Desktop Entry]\nExec={old}\n", encoding="utf-8")
    source = tmp_path / "cache" / "Azimut-0.6.0-linux-x86_64.AppImage"
    source.parent.mkdir()
    source.write_bytes(BODY)
    new = apps / "Azimut-0.6.0-linux-x86_64.AppImage"

    result = apply_appimage_update(
        source, old, expected_size=len(BODY), expected_sha256=_digest(BODY),
        new_name=new.name)

    assert result == new.resolve()
    assert alias.is_symlink() and alias.resolve() == new.resolve()
    assert os.readlink(alias) == new.name
    assert entry.read_text(encoding="utf-8") == f"[Desktop Entry]\nExec={alias}\n"


@POSIX_ONLY
def test_apply_appimage_update_overwrites_existing_new_name(tmp_path):
    old = tmp_path / "Azimut-0.5.0-linux-x86_64.AppImage"
    old.write_bytes(b"ancienne version")
    new = tmp_path / "Azimut-0.6.0-linux-x86_64.AppImage"
    new.write_bytes(b"copie precedente")
    source = tmp_path / "new.AppImage"
    source.write_bytes(BODY)
    result = apply_appimage_update(
        source, old, expected_size=len(BODY), expected_sha256=_digest(BODY),
        new_name=new.name)
    assert result == new.resolve()
    assert new.read_bytes() == BODY
    assert not old.exists()
    assert not list(tmp_path.glob("*.bak-*"))


@POSIX_ONLY
def test_apply_appimage_update_restores_files_when_removing_old_name_fails(tmp_path, monkeypatch):
    old = tmp_path / "Azimut-0.5.0-linux-x86_64.AppImage"
    old.write_bytes(b"ancienne version")
    new = tmp_path / "Azimut-0.6.0-linux-x86_64.AppImage"
    new.write_bytes(b"copie precedente")
    alias = tmp_path / "Azimut.AppImage"
    alias.symlink_to(old.name)
    desktop = Path.home() / "Desktop"
    desktop.mkdir(parents=True)
    entry = desktop / "azimut.desktop"
    entry.write_text(f"[Desktop Entry]\nExec={old}\n", encoding="utf-8")
    source = tmp_path / "new.AppImage"
    source.write_bytes(BODY)
    original_unlink = Path.unlink

    def refuse_old(self, *args, **kwargs):
        if self == old.resolve():
            raise OSError("fichier verrouillé")
        return original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", refuse_old)
    with pytest.raises(UpdateApplyError) as error:
        apply_appimage_update(source, old, expected_size=len(BODY),
                              expected_sha256=_digest(BODY), new_name=new.name)
    assert error.value.code == "apply_replace_failed"
    assert old.read_bytes() == b"ancienne version"
    assert new.read_bytes() == b"copie precedente"
    assert alias.is_symlink() and alias.resolve() == old.resolve()
    assert entry.read_text(encoding="utf-8") == f"[Desktop Entry]\nExec={old}\n"
    assert not list(tmp_path.glob(".*.new-*"))
    assert not list(tmp_path.glob("*.bak-*"))


@POSIX_ONLY
def test_apply_appimage_update_refuses_directory_at_new_name(tmp_path):
    old = tmp_path / "Azimut-0.5.0-linux-x86_64.AppImage"
    old.write_bytes(b"ancienne version")
    new = tmp_path / "Azimut-0.6.0-linux-x86_64.AppImage"
    new.mkdir()
    source = tmp_path / "new.AppImage"
    source.write_bytes(BODY)
    with pytest.raises(UpdateApplyError) as error:
        apply_appimage_update(source, old, expected_size=len(BODY),
                              expected_sha256=_digest(BODY), new_name=new.name)
    assert error.value.code == "apply_replace_failed"
    assert old.read_bytes() == b"ancienne version"
    assert new.is_dir()


def test_replace_file_rolls_back_if_install_fails(tmp_path, monkeypatch):
    target = tmp_path / "Azimut.AppImage"
    target.write_bytes(b"ancienne version")
    source = tmp_path / "new.AppImage"
    source.write_bytes(BODY)

    def fail_replace(_source, _destination):
        raise OSError("disque verrouillé")

    monkeypatch.setattr(apply_mod, "_replace_with_retry", fail_replace)
    with pytest.raises(UpdateApplyError) as error:
        apply_appimage_update(source, target, expected_size=len(BODY),
                              expected_sha256=_digest(BODY))
    assert error.value.code == "apply_replace_failed"
    assert target.read_bytes() == b"ancienne version"


def test_replace_file_rejects_corrupt_source_and_target_directory(tmp_path):
    target = tmp_path / "Azimut.AppImage"
    target.write_bytes(b"ancienne")
    source = tmp_path / "new.AppImage"
    source.write_bytes(BODY)
    with pytest.raises(UpdateApplyError) as error:
        replace_file_transactionally(source, target, expected_size=len(BODY),
                                     expected_sha256="0" * 64)
    assert error.value.code == "apply_source_invalid"
    assert target.read_bytes() == b"ancienne"
    (tmp_path / "dossier").mkdir()
    good_source = tmp_path / "good.AppImage"
    good_source.write_bytes(BODY)
    with pytest.raises(UpdateApplyError) as error:
        replace_file_transactionally(good_source, tmp_path / "dossier",
                                     expected_size=len(BODY),
                                     expected_sha256=_digest(BODY))
    assert error.value.code == "apply_target_invalid"


def test_recover_interrupted_replace_restores_newest_backup(tmp_path):
    target = tmp_path / "Azimut.AppImage"
    old = tmp_path / ".Azimut.AppImage.bak-1"
    newer = tmp_path / ".Azimut.AppImage.bak-2"
    old.write_bytes(b"plus ancienne")
    newer.write_bytes(b"plus recente")
    os.utime(old, (1000, 1000))
    os.utime(newer, (2000, 2000))
    recover_interrupted_replace(target)
    assert target.read_bytes() == b"plus recente"


def test_apply_appimage_update_verifies_source_and_final_file_only(tmp_path, monkeypatch):
    old = tmp_path / "Azimut-0.5.0-linux-x86_64.AppImage"
    old.write_bytes(b"ancienne version")
    source = tmp_path / "new.AppImage"
    source.write_bytes(BODY)
    calls: list[Path] = []
    original = apply_mod.verify_file

    def counting(path, size, digest, **kwargs):
        calls.append(Path(path))
        return original(path, size, digest, **kwargs)

    monkeypatch.setattr(apply_mod, "verify_file", counting)
    apply_appimage_update(source, old, expected_size=len(BODY),
                          expected_sha256=_digest(BODY))
    # Le paquet source n'est plus relu avant la copie : la copie vérifie taille et
    # empreinte, puis seul le fichier réellement installé est relu.
    assert calls == [old.resolve()]


@POSIX_ONLY
def test_apply_appimage_update_reports_copy_then_verified_progress(tmp_path):
    old = tmp_path / "Azimut-0.5.0-linux-x86_64.AppImage"
    old.write_bytes(b"ancienne version")
    old.chmod(0o755)
    source = tmp_path / "new.AppImage"
    source.write_bytes(BODY)
    events: list[tuple[str, int, int]] = []
    apply_appimage_update(source, old, expected_size=len(BODY),
                          expected_sha256=_digest(BODY),
                          progress=lambda stage, done, total: events.append((stage, done, total)))
    copy = [(done, total) for stage, done, total in events if stage == "copy"]
    verify = [(done, total) for stage, done, total in events if stage == "verify_installed"]
    assert copy and copy[-1] == (len(BODY), len(BODY))
    assert verify and verify[-1] == (len(BODY), len(BODY))
    stages = [stage for stage, _done, _total in events]
    assert stages.index("copy") < stages.index("verify_installed")


def _make_tar(path: Path, entries: list[tuple[str, bytes | None, str | None]]) -> None:
    with tarfile.open(path, "w:gz") as tar:
        for name, content, link in entries:
            info = tarfile.TarInfo(name)
            if link is not None:
                info.type = tarfile.SYMTYPE
                info.linkname = link
                tar.addfile(info)
            elif content is None:
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            else:
                info.type = tarfile.REGTYPE
                info.size = len(content)
                info.mode = 0o755 if name.endswith("/Azimut") else 0o644
                tar.addfile(info, io.BytesIO(content))


@POSIX_ONLY
def test_safe_extract_tar_accepts_internal_links_and_rejects_escapes(tmp_path):
    ok = tmp_path / "ok.tar.gz"
    _make_tar(ok, [
        ("root", None, None),
        ("root/file.txt", b"contenu", None),
        ("root/lien", None, "file.txt"),
        ("root/hard", None, None),
    ])
    # Remplace l'entrée hard par un vrai lien physique vers root/file.txt.
    with tarfile.open(ok, "w:gz") as tar:
        for name, content, link in [
            ("root", None, None), ("root/file.txt", b"contenu", None),
            ("root/lien", None, "file.txt"),
        ]:
            info = tarfile.TarInfo(name)
            if link is not None:
                info.type = tarfile.SYMTYPE
                info.linkname = link
                tar.addfile(info)
            elif content is None:
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            else:
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))
        info = tarfile.TarInfo("root/hard")
        info.type = tarfile.LNKTYPE
        info.linkname = "root/file.txt"
        tar.addfile(info)
    destination = tmp_path / "out"
    safe_extract_tar(ok, destination)
    assert (destination / "root" / "file.txt").read_bytes() == b"contenu"
    assert (destination / "root" / "lien").is_symlink()
    assert (destination / "root" / "hard").read_bytes() == b"contenu"

    for index, entries in enumerate([
        [("../evade.txt", b"x", None)],
        [("/abs.txt", b"x", None)],
        [("root/lien", None, "../../evade.txt")],
        [("root/lien", None, "/etc/passwd")],
    ]):
        bad = tmp_path / f"bad-{index}.tar.gz"
        _make_tar(bad, entries)
        with pytest.raises(UpdateApplyError) as error:
            safe_extract_tar(bad, tmp_path / f"out-{index}")
        assert error.value.code == "apply_archive_invalid"


@POSIX_ONLY
def test_safe_extract_tar_rejects_symlink_chain_escape(tmp_path):
    for index, entries in enumerate((
            [("a", None, "."), ("b", None, "a/..")],
            [("b", None, "a/.."), ("a", None, ".")])):
        bad = tmp_path / f"chain-{index}.tar.gz"
        _make_tar(bad, entries)
        out = tmp_path / f"out-chain-{index}"
        with pytest.raises(UpdateApplyError) as error:
            safe_extract_tar(bad, out)
        assert error.value.code == "apply_archive_invalid"
        assert not any(entry.is_symlink() for entry in out.rglob("*"))


@POSIX_ONLY
def test_swap_directory_fallback_writes_recovery_note_on_interruption(tmp_path, monkeypatch):
    target = tmp_path / "Azimut.app"
    target.mkdir()
    (target / "marqueur").write_text("ancien", encoding="utf-8")
    staged = tmp_path / ".staged"
    staged.mkdir()
    (staged / "marqueur").write_text("nouveau", encoding="utf-8")
    monkeypatch.setattr(apply_mod, "_exchange_paths", lambda *_a, **_k: False)
    original_replace = apply_mod.os.replace
    calls: list[int] = []

    def interrupt_second_replace(source, destination):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("coupure simulée")
        return original_replace(source, destination)

    monkeypatch.setattr(apply_mod.os, "replace", interrupt_second_replace)
    with pytest.raises(RuntimeError):
        swap_directory_transactionally(staged, target)
    note = tmp_path / f"{target.name}.RECUPERATION.txt"
    backups = list(tmp_path.glob(f"{target.name}.bak-*"))
    assert note.is_file() and len(backups) == 1
    assert str(backups[0]) in note.read_text(encoding="utf-8")


@POSIX_ONLY
def test_swap_directory_fallback_cleans_recovery_note_after_restore(tmp_path, monkeypatch):
    target = tmp_path / "Azimut.app"
    target.mkdir()
    (target / "marqueur").write_text("ancien", encoding="utf-8")
    staged = tmp_path / ".staged"
    staged.mkdir()
    (staged / "marqueur").write_text("nouveau", encoding="utf-8")
    monkeypatch.setattr(apply_mod, "_exchange_paths", lambda *_a, **_k: False)
    original_replace = apply_mod.os.replace
    calls: list[int] = []

    def fail_second_replace(source, destination):
        calls.append(1)
        if len(calls) == 2:
            raise OSError("bascule refusée")
        return original_replace(source, destination)

    monkeypatch.setattr(apply_mod.os, "replace", fail_second_replace)
    with pytest.raises(UpdateApplyError) as error:
        swap_directory_transactionally(staged, target)
    assert error.value.code == "apply_replace_failed"
    assert (target / "marqueur").read_text(encoding="utf-8") == "ancien"
    assert not (tmp_path / f"{target.name}.RECUPERATION.txt").exists()


def test_macos_bundle_passes_team_requirement_to_codesign(tmp_path, monkeypatch):
    import plistlib

    bundle = tmp_path / "Azimut.app"
    contents = bundle / "Contents"
    contents.mkdir(parents=True)
    with open(contents / "Info.plist", "wb") as handle:
        plistlib.dump({"CFBundleShortVersionString": "0.3.0"}, handle)
    calls: list[list[str]] = []

    def fake_run(command, **_kwargs):
        calls.append(list(command))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(apply_mod, "find_system_tool", lambda _name, **_kwargs: "/usr/bin/codesign")
    monkeypatch.setattr(apply_mod.subprocess, "run", fake_run)
    verify_macos_bundle(bundle, expected_version="0.3.0", expected_team_id="TEAMID1234")
    assert len(calls) == 1
    command = calls[0]
    assert command[:6] == ["/usr/bin/codesign", "--verify", "--deep", "--strict", "-R",
                           command[5]]
    requirement = command[5]
    assert 'certificate leaf[subject.OU] = "TEAMID1234"' in requirement
    assert "certificate leaf[field.1.2.840.113635.100.6.1.13] exists" in requirement
    assert command[-1] == str(bundle)
    with pytest.raises(UpdateApplyError) as error:
        verify_macos_bundle(bundle, expected_version="0.3.0",
                            expected_team_id='TEAM" or true')
    assert error.value.code == "apply_signature_invalid"
    assert len(calls) == 1

    def forged_signature(_command, **_kwargs):
        return SimpleNamespace(returncode=1, stdout="", stderr="adhoc")

    monkeypatch.setattr(apply_mod.subprocess, "run", forged_signature)
    with pytest.raises(UpdateApplyError) as error:
        verify_macos_bundle(bundle, expected_version="0.3.0", expected_team_id="TEAMID1234")
    assert error.value.code == "apply_signature_invalid"


def _fake_app_tar(path: Path, version: str, *, fail_version: bool = False,
                  script: bytes | None = None) -> None:
    if script is None:
        script = (
            "#!/bin/sh\n"
            f"if [ \"$1\" = '--version' ]; then echo 'Azimut {version}'; exit 0; fi\n"
            "exit 1\n"
        ).encode()
        if fail_version:
            script = script.replace(version.encode(), b"9.9.9", 1)
    with tarfile.open(path, "w:gz") as tar:
        root = tarfile.TarInfo("Azimut-0.3.0-linux-x86_64")
        root.type = tarfile.DIRTYPE
        root.mode = 0o755
        tar.addfile(root)
        folder = tarfile.TarInfo("Azimut-0.3.0-linux-x86_64/Azimut")
        folder.type = tarfile.DIRTYPE
        folder.mode = 0o755
        tar.addfile(folder)
        info = tarfile.TarInfo("Azimut-0.3.0-linux-x86_64/Azimut/Azimut")
        info.size = len(script)
        info.mode = 0o755
        tar.addfile(info, io.BytesIO(script))
        readme = tarfile.TarInfo("Azimut-0.3.0-linux-x86_64/LISEZMOI.txt")
        payload = b"lisez-moi"
        readme.size = len(payload)
        readme.mode = 0o644
        tar.addfile(readme, io.BytesIO(payload))


@POSIX_ONLY
def test_apply_tar_update_replaces_install_and_checks_version(tmp_path):
    install_root = tmp_path / "Azimut-0.2.1-linux-x86_64"
    old_dir = install_root / "Azimut"
    old_dir.mkdir(parents=True)
    old_exe = old_dir / "Azimut"
    old_exe.write_text("#!/bin/sh\necho ancien\n", encoding="utf-8")
    old_exe.chmod(0o755)
    (install_root / "LISEZMOI.txt").write_text("ancien", encoding="utf-8")
    archive = tmp_path / "update.tar.gz"
    _fake_app_tar(archive, "0.3.0")
    new_exe = apply_tar_update(
        archive, old_exe, install_root,
        expected_size=archive.stat().st_size,
        expected_sha256=_digest(archive.read_bytes()),
        expected_version="0.3.0")
    assert new_exe == install_root.resolve() / "Azimut" / "Azimut"
    assert "Azimut 0.3.0" in subprocess.run([str(new_exe), "--version"],
                                            capture_output=True, text=True).stdout
    assert (install_root / "LISEZMOI.txt").read_text(encoding="utf-8") == "lisez-moi"
    assert not list(tmp_path.glob("Azimut-0.2.1-linux-x86_64.bak-*"))


@POSIX_ONLY
def test_apply_tar_update_checks_version_once_and_reports_progress(tmp_path):
    install_root = tmp_path / "Azimut-0.2.1-linux-x86_64"
    old_dir = install_root / "Azimut"
    old_dir.mkdir(parents=True)
    old_exe = old_dir / "Azimut"
    old_exe.write_text("#!/bin/sh\necho ancien\n", encoding="utf-8")
    old_exe.chmod(0o755)
    counter = tmp_path / "version-appels"
    script = (
        "#!/bin/sh\n"
        f"if [ \"$1\" = '--version' ]; then echo x >> '{counter}'; "
        "echo 'Azimut 0.3.0'; exit 0; fi\n"
        "exit 1\n"
    ).encode()
    archive = tmp_path / "update.tar.gz"
    _fake_app_tar(archive, "0.3.0", script=script)
    events: list[tuple[str, int, int]] = []
    apply_tar_update(
        archive, old_exe, install_root,
        expected_size=archive.stat().st_size,
        expected_sha256=_digest(archive.read_bytes()),
        expected_version="0.3.0",
        progress=lambda stage, done, total: events.append((stage, done, total)))
    # Le nouvel exécutable n'est interrogé qu'une fois (avant l'échange atomique).
    assert counter.read_text(encoding="utf-8").splitlines() == ["x"]
    stages = [stage for stage, _done, _total in events]
    for expected in ("extract", "sync", "check", "install"):
        assert expected in stages
    extract = [(done, total) for stage, done, total in events
               if stage == "extract" and total > 0]
    assert extract and extract[-1][1] == archive.stat().st_size
    assert extract[-1][0] == extract[-1][1]
    assert [done for done, _total in extract] == sorted(done for done, _total in extract)


@POSIX_ONLY
def test_apply_tar_update_rejects_changed_archive_without_rereading(tmp_path, monkeypatch):
    install_root = tmp_path / "Azimut-0.2.1-linux-x86_64"
    old_dir = install_root / "Azimut"
    old_dir.mkdir(parents=True)
    old_exe = old_dir / "Azimut"
    old_exe.write_text("#!/bin/sh\necho ancien\n", encoding="utf-8")
    old_exe.chmod(0o755)
    archive = tmp_path / "update.tar.gz"
    _fake_app_tar(archive, "0.3.0")

    def forbidden(*_args, **_kwargs):
        raise AssertionError("verify_file ne doit pas relire l'archive TAR")

    monkeypatch.setattr(apply_mod, "verify_file", forbidden)
    with pytest.raises(UpdateApplyError) as error:
        apply_tar_update(
            archive, old_exe, install_root,
            expected_size=archive.stat().st_size,
            expected_sha256="0" * 64,
            expected_version="0.3.0")
    assert error.value.code == "apply_source_invalid"
    assert old_exe.read_text(encoding="utf-8").endswith("ancien\n")


@POSIX_ONLY
def test_apply_tar_update_handles_install_root_equal_to_app_folder(tmp_path):
    install_root = tmp_path / "Azimut"
    install_root.mkdir()
    old_exe = install_root / "Azimut"
    old_exe.write_text("#!/bin/sh\necho ancien\n", encoding="utf-8")
    old_exe.chmod(0o755)
    archive = tmp_path / "update.tar.gz"
    _fake_app_tar(archive, "0.3.0")
    new_exe = apply_tar_update(
        archive, old_exe, install_root,
        expected_size=archive.stat().st_size,
        expected_sha256=_digest(archive.read_bytes()),
        expected_version="0.3.0")
    assert new_exe == install_root.resolve() / "Azimut"
    assert new_exe.is_file() and os.access(new_exe, os.X_OK)
    assert "Azimut 0.3.0" in subprocess.run([str(new_exe), "--version"],
                                            capture_output=True, text=True).stdout


@POSIX_ONLY
def test_apply_tar_update_refuses_wrong_version_without_touching_old(tmp_path):
    install_root = tmp_path / "Azimut-0.2.1-linux-x86_64"
    old_dir = install_root / "Azimut"
    old_dir.mkdir(parents=True)
    old_exe = old_dir / "Azimut"
    old_exe.write_text("#!/bin/sh\necho ancien\n", encoding="utf-8")
    old_exe.chmod(0o755)
    archive = tmp_path / "update.tar.gz"
    _fake_app_tar(archive, "0.3.0", fail_version=True)
    with pytest.raises(UpdateApplyError) as error:
        apply_tar_update(
            archive, old_exe, install_root,
            expected_size=archive.stat().st_size,
            expected_sha256=_digest(archive.read_bytes()),
            expected_version="0.3.0")
    assert error.value.code == "apply_version_mismatch"
    assert old_exe.read_text(encoding="utf-8").endswith("ancien\n")


@POSIX_ONLY
def test_apply_tar_update_allows_a_known_old_name_absent_from_the_new_archive(tmp_path):
    install_root = tmp_path / "Azimut-0.2.1-linux-x86_64"
    old_dir = install_root / "Azimut"
    old_dir.mkdir(parents=True)
    old_exe = old_dir / "Azimut"
    old_exe.write_text("#!/bin/sh\necho ancien\n", encoding="utf-8")
    old_exe.chmod(0o755)
    (install_root / "LISEZMOI.txt").write_text("ancien", encoding="utf-8")
    old_known = install_root / "azimut.desktop"
    old_known.write_text("[Desktop Entry]\n", encoding="utf-8")
    archive = tmp_path / "update.tar.gz"
    _fake_app_tar(archive, "0.3.0")
    new_exe = apply_tar_update(
        archive, old_exe, install_root,
        expected_size=archive.stat().st_size,
        expected_sha256=_digest(archive.read_bytes()),
        expected_version="0.3.0")
    assert new_exe == install_root.resolve() / "Azimut" / "Azimut"
    assert not old_known.exists()


@POSIX_ONLY
def test_apply_tar_update_refuses_foreign_files_in_install_root(tmp_path):
    install_root = tmp_path / "Azimut-0.2.1-linux-x86_64"
    old_dir = install_root / "Azimut"
    old_dir.mkdir(parents=True)
    old_exe = old_dir / "Azimut"
    old_exe.write_text("#!/bin/sh\necho ancien\n", encoding="utf-8")
    old_exe.chmod(0o755)
    (install_root / "LISEZMOI.txt").write_text("ancien", encoding="utf-8")
    notes = install_root / "notes.txt"
    notes.write_text("perso", encoding="utf-8")
    archive = tmp_path / "update.tar.gz"
    _fake_app_tar(archive, "0.3.0")
    with pytest.raises(UpdateApplyError) as error:
        apply_tar_update(
            archive, old_exe, install_root,
            expected_size=archive.stat().st_size,
            expected_sha256=_digest(archive.read_bytes()),
            expected_version="0.3.0")
    assert error.value.code == "apply_target_invalid"
    assert notes.read_text(encoding="utf-8") == "perso"
    assert old_exe.read_text(encoding="utf-8").endswith("ancien\n")

    notes.unlink()
    nested = old_dir / "notes.txt"
    nested.write_text("perso", encoding="utf-8")
    with pytest.raises(UpdateApplyError) as error:
        apply_tar_update(
            archive, old_exe, install_root,
            expected_size=archive.stat().st_size,
            expected_sha256=_digest(archive.read_bytes()),
            expected_version="0.3.0")
    assert error.value.code == "apply_target_invalid"
    assert nested.exists() and old_exe.exists()


@POSIX_ONLY
def test_apply_tar_update_recovers_interrupted_swap_before_checking_root(tmp_path):
    install_root = tmp_path / "Azimut-0.2.1-linux-x86_64"
    old_dir = install_root / "Azimut"
    old_dir.mkdir(parents=True)
    old_exe = old_dir / "Azimut"
    old_exe.write_text("#!/bin/sh\necho ancien\n", encoding="utf-8")
    old_exe.chmod(0o755)
    (install_root / "LISEZMOI.txt").write_text("ancien", encoding="utf-8")
    backup = tmp_path / f"{install_root.name}.bak-1234"
    install_root.rename(backup)
    archive = tmp_path / "update.tar.gz"
    _fake_app_tar(archive, "0.3.0")
    new_exe = apply_tar_update(
        archive, install_root / "Azimut" / "Azimut", install_root,
        expected_size=archive.stat().st_size,
        expected_sha256=_digest(archive.read_bytes()),
        expected_version="0.3.0")
    assert new_exe == install_root.resolve() / "Azimut" / "Azimut"
    assert (install_root / "LISEZMOI.txt").read_text(encoding="utf-8") == "lisez-moi"
    assert not backup.exists()


def test_swap_directory_rolls_back_on_verification_failure(tmp_path):
    target = tmp_path / "Azimut.app"
    target.mkdir()
    (target / "marqueur").write_text("ancien", encoding="utf-8")
    staged = tmp_path / ".staged"
    staged.mkdir()
    (staged / "marqueur").write_text("nouveau", encoding="utf-8")
    with pytest.raises(UpdateApplyError) as error:
        swap_directory_transactionally(staged, target, verify=lambda _root: False)
    assert error.value.code == "apply_verify_failed"
    assert (target / "marqueur").read_text(encoding="utf-8") == "ancien"


@POSIX_ONLY
def test_detect_install_ignores_an_invalid_appimage_path(tmp_path):
    missing = tmp_path / "absent.AppImage"
    target = detect_install_target(system="linux", executable=tmp_path / "Azimut",
                                   env={"APPIMAGE": str(missing), "APPDIR": str(tmp_path)})
    assert target.kind is InstallKind.TAR
    not_executable = tmp_path / "Azimut.AppImage"
    not_executable.write_bytes(b"x")
    not_executable.chmod(0o644)
    target = detect_install_target(system="linux", executable=tmp_path / "Azimut",
                                   env={"APPIMAGE": str(not_executable), "APPDIR": str(tmp_path)})
    assert target.kind is InstallKind.TAR


def _fake_app_zip(path: Path, version: str, *, fail_version: bool = False) -> None:
    script = (
        "#!/bin/sh\n"
        f"if [ \"$1\" = '--version' ]; then echo 'Azimut {version}'; exit 0; fi\n"
        "exit 1\n"
    ).encode()
    if fail_version:
        script = script.replace(version.encode(), b"9.9.9", 1)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        info = zipfile.ZipInfo("Azimut/Azimut.exe")
        info.external_attr = 0o100755 << 16
        bundle.writestr(info, script)
        readme = zipfile.ZipInfo("Azimut/LISEZMOI.txt")
        readme.external_attr = 0o100644 << 16
        bundle.writestr(readme, b"lisez-moi")


@POSIX_ONLY
def test_apply_zip_update_replaces_install_and_checks_version(tmp_path):
    install_root = tmp_path / "Azimut"
    install_root.mkdir()
    old_exe = install_root / "Azimut.exe"
    old_exe.write_text("#!/bin/sh\necho ancien\n", encoding="utf-8")
    old_exe.chmod(0o755)
    archive = tmp_path / "update.zip"
    _fake_app_zip(archive, "0.3.0")
    new_exe = apply_zip_update(
        archive, old_exe, install_root,
        expected_size=archive.stat().st_size,
        expected_sha256=_digest(archive.read_bytes()),
        expected_version="0.3.0")
    assert new_exe == install_root.resolve() / "Azimut.exe"
    assert "Azimut 0.3.0" in subprocess.run([str(new_exe), "--version"],
                                            capture_output=True, text=True).stdout
    assert (install_root / "LISEZMOI.txt").read_text(encoding="utf-8") == "lisez-moi"


@POSIX_ONLY
@POSIX_ONLY
def test_apply_zip_update_refuses_foreign_files_in_install_root(tmp_path):
    install_root = tmp_path / "Azimut"
    install_root.mkdir()
    old_exe = install_root / "Azimut.exe"
    old_exe.write_text("#!/bin/sh\necho ancien\n", encoding="utf-8")
    old_exe.chmod(0o755)
    notes = install_root / "notes.txt"
    notes.write_text("perso", encoding="utf-8")
    archive = tmp_path / "update.zip"
    _fake_app_zip(archive, "0.3.0")
    with pytest.raises(UpdateApplyError) as error:
        apply_zip_update(
            archive, old_exe, install_root,
            expected_size=archive.stat().st_size,
            expected_sha256=_digest(archive.read_bytes()),
            expected_version="0.3.0")
    assert error.value.code == "apply_target_invalid"
    assert notes.read_text(encoding="utf-8") == "perso"
    assert old_exe.read_text(encoding="utf-8").endswith("ancien\n")


@POSIX_ONLY
def test_apply_zip_update_recovers_interrupted_swap_before_checking_root(tmp_path):
    install_root = tmp_path / "Azimut"
    install_root.mkdir()
    old_exe = install_root / "Azimut.exe"
    old_exe.write_text("#!/bin/sh\necho ancien\n", encoding="utf-8")
    old_exe.chmod(0o755)
    backup = tmp_path / "Azimut.bak-1234"
    install_root.rename(backup)
    archive = tmp_path / "update.zip"
    _fake_app_zip(archive, "0.3.0")
    new_exe = apply_zip_update(
        archive, install_root / "Azimut.exe", install_root,
        expected_size=archive.stat().st_size,
        expected_sha256=_digest(archive.read_bytes()),
        expected_version="0.3.0")
    assert new_exe == install_root.resolve() / "Azimut.exe"
    assert "Azimut 0.3.0" in new_exe.read_text(encoding="utf-8")
    assert not backup.exists()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="os.sync Linux")
def test_extraction_does_not_fsync_each_file_on_linux(tmp_path, monkeypatch):
    calls: list[int] = []
    monkeypatch.setattr(apply_mod.os, "fsync", lambda _fd: calls.append(_fd))
    archive = tmp_path / "multi.tar.gz"
    _make_tar(archive, [
        ("root", None, None),
        ("root/a.txt", b"a", None),
        ("root/b.txt", b"b", None),
        ("root/c.txt", b"c", None),
    ])
    safe_extract_tar(archive, tmp_path / "out")
    assert calls == []
    bundle = tmp_path / "multi.zip"
    with zipfile.ZipFile(bundle, "w") as zip_handle:
        for name in ("a.txt", "b.txt", "c.txt"):
            zip_handle.writestr(name, b"x")
    safe_extract_zip(bundle, tmp_path / "out-zip")
    assert calls == []


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="os.sync Linux")
def test_apply_tar_update_syncs_once_before_swap(tmp_path, monkeypatch):
    install_root = tmp_path / "Azimut-0.2.1-linux-x86_64"
    old_dir = install_root / "Azimut"
    old_dir.mkdir(parents=True)
    old_exe = old_dir / "Azimut"
    old_exe.write_text("#!/bin/sh\necho ancien\n", encoding="utf-8")
    old_exe.chmod(0o755)
    (install_root / "LISEZMOI.txt").write_text("ancien", encoding="utf-8")
    archive = tmp_path / "update.tar.gz"
    _fake_app_tar(archive, "0.3.0")
    events: list[str] = []
    monkeypatch.setattr(apply_mod, "_sync_filesystem",
                        lambda _path: events.append("sync"))
    original_swap = apply_mod.swap_directory_transactionally

    def swap(*args, **kwargs):
        events.append("swap")
        return original_swap(*args, **kwargs)

    monkeypatch.setattr(apply_mod, "swap_directory_transactionally", swap)
    apply_tar_update(
        archive, old_exe, install_root,
        expected_size=archive.stat().st_size,
        expected_sha256=_digest(archive.read_bytes()),
        expected_version="0.3.0")
    assert events == ["sync", "swap"]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="syncfs Linux")
def test_sync_filesystem_uses_syncfs_and_falls_back_to_sync(tmp_path, monkeypatch):
    opened: list[int] = []
    calls: list[str] = []

    class FakeLib:
        def __init__(self):
            def syncfs(fd):
                opened.append(fd)
                return 0
            self.syncfs = syncfs

    monkeypatch.setattr(apply_mod.ctypes, "CDLL", lambda *_a, **_k: FakeLib())
    monkeypatch.setattr(apply_mod.os, "sync", lambda: calls.append("sync"))
    apply_mod._sync_filesystem(tmp_path)
    assert len(opened) == 1
    assert calls == []

    def no_cdll(*_args, **_kwargs):
        raise OSError("libc indisponible")

    monkeypatch.setattr(apply_mod.ctypes, "CDLL", no_cdll)
    apply_mod._sync_filesystem(tmp_path)
    assert calls == ["sync"]


def test_safe_extract_zip_rejects_traversal_and_symlink(tmp_path):
    bad = tmp_path / "bad.zip"
    with zipfile.ZipFile(bad, "w") as bundle:
        bundle.writestr("../evade.txt", b"x")
    with pytest.raises(UpdateApplyError) as error:
        safe_extract_zip(bad, tmp_path / "out")
    assert error.value.code == "apply_archive_invalid"
    link = tmp_path / "link.zip"
    with zipfile.ZipFile(link, "w") as bundle:
        info = zipfile.ZipInfo("lien")
        info.external_attr = 0o120777 << 16
        bundle.writestr(info, "/etc/passwd")
    with pytest.raises(UpdateApplyError) as error:
        safe_extract_zip(link, tmp_path / "out2")
    assert error.value.code == "apply_archive_invalid"


def test_macos_bundle_checks_plist_and_codesign(tmp_path, monkeypatch):
    bundle = tmp_path / "Azimut.app"
    contents = bundle / "Contents"
    contents.mkdir(parents=True)
    import plistlib
    with open(contents / "Info.plist", "wb") as handle:
        plistlib.dump({"CFBundleShortVersionString": "0.3.0"}, handle)
    monkeypatch.setattr(apply_mod, "find_system_tool", lambda _name, **_kwargs: None)
    with pytest.raises(UpdateApplyError) as error:
        verify_macos_bundle(bundle, expected_version="0.3.0")
    assert error.value.code == "apply_tool_missing"
    with pytest.raises(UpdateApplyError) as error:
        verify_macos_bundle(bundle, expected_version="0.3.1")
    assert error.value.code == "apply_version_mismatch"


def test_catalog_build_is_deterministic_and_normalizes_date():
    manifest_bytes = b'{"schema": 1, "version": "0.3.0", "tag": "v0.3.0"}'
    data = build_catalog(manifest_bytes, json.loads(manifest_bytes),
                         generated_at="2026-12-06T13:00:00+01:00",
                         manifest_url=LATEST_MANIFEST_URL)
    assert data["generated_at"] == "2026-12-06T12:00:00Z"
    assert data["manifest_sha256"] == hashlib.sha256(manifest_bytes).hexdigest()
    assert data["repository"] == REPOSITORY


@POSIX_ONLY
def test_safe_extract_tar_rejects_case_collision(tmp_path):
    archive = tmp_path / "case.tar.gz"
    _make_tar(archive, [("root", None, None), ("root/File.txt", b"a", None),
                        ("root/file.txt", b"b", None)])
    with pytest.raises(UpdateApplyError) as error:
        safe_extract_tar(archive, tmp_path / "out")
    assert error.value.code == "apply_archive_invalid"


# ── Anti-rejeu, flux, réponses hostiles, lecture par blocs ─────────────────
def test_parse_latest_release_tag_keeps_the_highest_stable_version(tmp_path):
    service = _service(tmp_path, Routes({}))
    payload = _feed_bytes("v0.3.5", "v0.5.0-rc.1", "v0.4.0")
    assert service._parse_latest_release_tag(payload) == "v0.4.0"


def test_service_rejects_an_old_manifest_when_the_feed_lists_it_first(
        tmp_path, signing_key, monkeypatch):
    monkeypatch.delenv(service_mod.CATALOG_URL_ENV, raising=False)
    name = "Azimut-0.3.5-linux-x86_64.AppImage"
    manifest_bytes, signature = _signed_manifest(
        signing_key, version="0.3.5", asset_name=name)
    routes = Routes({
        LATEST_MANIFEST_URL: manifest_bytes,
        LATEST_MANIFEST_URL + ".sig": signature,
        FEED_URL: _feed_bytes("v0.3.5", "v0.4.0"),
    })
    prefs = Prefs()
    service = _service(tmp_path, routes, catalog_url=None, prefs=prefs)
    with pytest.raises(UpdateError) as error:
        service.check(manual=True)
    assert error.value.code == "catalog_missing"
    assert "updates.highest_seen" not in prefs.values


def test_parse_utc_ignores_a_date_outside_the_supported_range():
    assert service_mod._parse_utc("0001-01-01T00:00:00+14:00") is None


def test_feed_tags_ignore_an_oversized_version_tag(tmp_path):
    service = _service(tmp_path, Routes({}))
    huge = "v" + "9" * 4400
    versions = service._parse_release_feed(_feed_bytes(huge, "v0.2.0"))
    assert [item.version_text for item in versions] == ["0.2.0"]


def test_service_reports_an_oversized_release_tag_as_an_invalid_feed(
        tmp_path, signing_key, monkeypatch):
    monkeypatch.delenv(service_mod.CATALOG_URL_ENV, raising=False)
    manifest_bytes, signature = _signed_manifest(signing_key)
    huge = "v" + "9" * 4400
    routes = Routes({FEED_URL: _feed_bytes(huge)})
    service = _service(tmp_path, routes, catalog_url=None)
    manifest = parse_manifest(manifest_bytes, signature)
    with pytest.raises(UpdateError) as error:
        service._verify_manifest_is_latest(
            manifest, UpdateError("catalogue manquant", code="catalog_missing"))
    assert error.value.code == "releases_feed_invalid"


def test_feed_rejects_an_unknown_xml_encoding_as_a_feed_error(tmp_path):
    service = _service(tmp_path, Routes({}))
    payload = b'<?xml version="1.0" encoding="x-inconnu"?><feed/>'
    with pytest.raises(UpdateError) as error:
        service._feed_tags(payload, "flux illisible")
    assert error.value.code == "releases_feed_invalid"


@pytest.mark.parametrize("kind", ["range", "total"])
def test_download_rejects_an_oversized_content_range_number(tmp_path, signing_key, kind):
    result, asset = _result(tmp_path, signing_key)
    url = build_asset_url(result.manifest.tag, asset.name)
    huge = "9" * 4400
    value = (f"bytes 0-{huge}/{len(BODY)}" if kind == "range"
             else f"bytes 0-{len(BODY) - 1}/{huge}")

    def handler(_headers):
        return FakeResponse(BODY, url, status=206, headers={
            "Content-Range": value, "Content-Length": str(len(BODY)),
        })

    service = _service(tmp_path, Routes({url: handler}), retry_delays=())
    with pytest.raises(DownloadError) as error:
        service.download(result)
    assert error.value.code == "download_resume_failed"


def test_download_reads_small_chunks_so_cancellation_keeps_partial_data(
        tmp_path, signing_key):
    import threading

    body = b"x" * (512 * 1024)
    raw, signature = _signed_manifest(signing_key, body=body)
    manifest = parse_manifest(raw, signature)
    asset = manifest.assets["linux-x64-appimage"]
    url = build_asset_url(manifest.tag, asset.name)
    result = CheckResult(
        manifest=manifest,
        target=InstallTarget(InstallKind.APPIMAGE, "linux-x64-appimage"),
        asset=asset, url=url, current_version="0.2.1")

    class ChunkedResponse(FakeResponse):
        def __init__(self) -> None:
            super().__init__(body, url, headers={"Content-Length": str(len(body))})
            self.amounts: list[int] = []

        def read1(self, amount: int = -1) -> bytes:
            self.amounts.append(amount)
            step = min(16 * 1024, amount if amount > 0 else len(body) - self._position)
            chunk = body[self._position:self._position + step]
            self._position += len(chunk)
            return chunk

    response = ChunkedResponse()
    service = _service(tmp_path, Routes({url: lambda _headers: response}), retry_delays=())
    cancel = threading.Event()

    def progress(done: int, _total: int) -> None:
        if done:
            cancel.set()

    with pytest.raises(service_mod.CancelledError):
        service.download(result, progress=progress, cancel=cancel)
    assert response.amounts and max(response.amounts) <= 64 * 1024
    part = service.download_path(result).with_name(service.download_path(result).name + ".part")
    assert part.stat().st_size == 16 * 1024


def test_download_keeps_received_chunks_when_connection_resets(tmp_path, signing_key):
    body = b"y" * (256 * 1024)
    raw, signature = _signed_manifest(signing_key, body=body)
    manifest = parse_manifest(raw, signature)
    asset = manifest.assets["linux-x64-appimage"]
    url = build_asset_url(manifest.tag, asset.name)
    result = CheckResult(
        manifest=manifest,
        target=InstallTarget(InstallKind.APPIMAGE, "linux-x64-appimage"),
        asset=asset, url=url, current_version="0.2.1")

    class ResettingResponse(FakeResponse):
        def __init__(self) -> None:
            super().__init__(b"", url, headers={"Content-Length": str(len(body))})
            self._sent = 0

        def read1(self, amount: int = -1) -> bytes:
            if self._sent >= 192 * 1024:
                raise ConnectionResetError("coupure")
            chunk = body[self._sent:self._sent + 16 * 1024]
            self._sent += len(chunk)
            return chunk

    service = _service(tmp_path, Routes({url: lambda _headers: ResettingResponse()}),
                       retry_delays=())
    with pytest.raises(NetworkError) as error:
        service.download(result)
    assert error.value.code == "download_network_interrupted"
    part = service.download_path(result).with_name(service.download_path(result).name + ".part")
    assert part.stat().st_size == 192 * 1024


@pytest.mark.parametrize("value", [None, ""])
def test_fetch_reports_a_non_bytes_response_even_when_empty(tmp_path, value):
    class WeirdResponse(FakeResponse):
        def read1(self, amount: int = -1):
            return value

    response = WeirdResponse(b"", LATEST_MANIFEST_URL)
    service = _service(tmp_path, Routes({LATEST_MANIFEST_URL: lambda _headers: response}))
    with pytest.raises(NetworkError) as error:
        service._fetch(LATEST_MANIFEST_URL, 1024)
    assert error.value.code == "net_response_unreadable"


def test_fetch_stops_a_slow_drip_response_at_the_deadline(tmp_path, monkeypatch):
    class DripResponse(FakeResponse):
        def read1(self, amount: int = -1) -> bytes:
            return b"x"

    response = DripResponse(b"", LATEST_MANIFEST_URL)
    service = _service(tmp_path, Routes({LATEST_MANIFEST_URL: lambda _headers: response}))
    clock = {"now": 0.0}

    def monotonic() -> float:
        value = clock["now"]
        clock["now"] += 19.0
        return value

    monkeypatch.setattr(service_mod.time, "monotonic", monotonic)
    with pytest.raises(NetworkError) as error:
        service._fetch(LATEST_MANIFEST_URL, 1024)
    assert error.value.code == "net_timeout"


@POSIX_ONLY
def test_prune_keeps_a_version_whose_lock_is_held(tmp_path):
    import fcntl

    cache = tmp_path / "cache"
    old = cache / "0.2.0"
    old.mkdir(parents=True)
    package = old / "paquet"
    package.write_bytes(b"x")
    lock_path = cache / ".0.2.0.lock"
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    old_time = time.time() - 8 * 24 * 3600
    os.utime(package, (old_time, old_time))
    os.utime(lock_path, (old_time, old_time))
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        _service(tmp_path, Routes({}), cache=cache)
        assert (old / "paquet").is_file()
        assert lock_path.is_file()
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    _service(tmp_path, Routes({}), cache=cache)
    assert not old.exists()
    assert lock_path.exists()                          # le verrou n'est jamais supprimé
