"""Régressions de la relance d'audit S1 : catalogue, cache, réseau, annulation, rotation."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
import threading
import time
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from azimut.core.updates import keys as keys_mod
from azimut.core.updates import manifest as manifest_mod
from azimut.core.updates import service as service_mod
from azimut.core.updates.catalog import LATEST_CATALOG_URL
from azimut.core.updates.install import InstallKind, InstallTarget
from azimut.core.updates.manifest import (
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
    CheckResult,
    DownloadError,
    NetworkError,
    UpdateService,
    is_allowed_url,
    remove_cached_version,
)

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
BODY = b"azimut-package-" * 512
ASSET_NAME = "Azimut-0.3.0-linux-x86_64.AppImage"
POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="flock POSIX")


class Prefs:
    def __init__(self) -> None:
        self.values: dict[str, object] = {}

    def get(self, key: str, default: object = None) -> object:
        return self.values.get(key, default)

    def set(self, key: str, value: object) -> None:
        self.values[key] = value


class FakeResponse:
    def __init__(self, body: bytes, url: str, *, status: object = 200,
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
    def __init__(self, routes: dict[str, object]) -> None:
        self.routes = routes
        self.requests: list[str] = []

    def __call__(self, url: str, headers: dict[str, str], _timeout: float):
        self.requests.append(url)
        value = self.routes.get(url)
        if value is None:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        if callable(value):
            return value(headers)
        if isinstance(value, bytes):
            return FakeResponse(value, url)
        return value


def _public(key: Ed25519PrivateKey) -> str:
    return base64.b64encode(key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode("ascii")


def _sign(key: Ed25519PrivateKey, raw: bytes) -> bytes:
    return json.dumps({
        "key_id": key_id_for(_public(key)),
        "signature": base64.b64encode(key.sign(raw)).decode("ascii"),
    }).encode("utf-8")


def _manifest(version: str = "0.3.0", *, body: bytes = BODY) -> bytes:
    tag = f"v{version}"
    return json.dumps({
        "schema": 1,
        "version": version,
        "tag": tag,
        "published_at": "2026-12-06T12:00:00Z",
        "notes_url": f"https://github.com/Baptousensible/Azimut/releases/tag/{tag}",
        "assets": {
            "linux-x64-appimage": {
                "name": f"Azimut-{version}-linux-x86_64.AppImage",
                "size": len(body),
                "sha256": hashlib.sha256(body).hexdigest(),
            },
        },
    }).encode("utf-8")


@pytest.fixture
def signing_key(monkeypatch):
    key = Ed25519PrivateKey.generate()
    monkeypatch.setitem(manifest_mod.PUBLIC_KEYS, key_id_for(_public(key)), _public(key))
    return key


def _service(tmp_path: Path, routes, *, current: str = "0.2.1",
             catalog_url: str = "", cache: Path | None = None,
             retry_delays: tuple[float, ...] = ()) -> UpdateService:
    return UpdateService(
        Prefs(),
        manifest_url=LATEST_MANIFEST_URL,
        current_version=current,
        target=InstallTarget(InstallKind.APPIMAGE, "linux-x64-appimage"),
        cache_dir=cache or (tmp_path / "cache"),
        opener=routes,
        now=lambda: NOW,
        retry_delays=retry_delays,
        sleep=lambda _delay: None,
        catalog_url=catalog_url,
    )


def _result(key: Ed25519PrivateKey, *, version: str = "0.3.0",
            body: bytes = BODY) -> CheckResult:
    raw = _manifest(version, body=body)
    manifest = parse_manifest(raw, _sign(key, raw))
    asset = manifest.assets["linux-x64-appimage"]
    return CheckResult(
        manifest=manifest,
        target=InstallTarget(InstallKind.APPIMAGE, "linux-x64-appimage"),
        asset=asset,
        url=build_asset_url(manifest.tag, asset.name),
        current_version="0.2.1",
    )


# ── F1/F2/N1 : catalogue et flux ──────────────────────────────────────────
def test_default_catalog_url_is_allowed_and_served_by_mutable_branch():
    assert LATEST_CATALOG_URL == (
        "https://raw.githubusercontent.com/Baptousensible/Azimut/"
        "update-catalog-data/update-catalog.json")
    assert is_allowed_url(LATEST_CATALOG_URL)


def test_older_version_listing_uses_the_enlarged_feed_limit(tmp_path, signing_key,
                                                            monkeypatch):
    assert service_mod.MAX_FEED_BYTES == 4 * 1024 * 1024
    api_url = f"{RELEASES_API_URL}?per_page=100&page=1"

    def limited(_headers):
        raise urllib.error.HTTPError(api_url, 403, "rate limit", {}, None)

    padding = "x" * (600 * 1024)
    feed = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<feed xmlns="http://www.w3.org/2005/Atom"><!--{padding}-->'
        '<entry><updated>2026-12-05T12:00:00Z</updated>'
        '<link rel="alternate" href="https://github.com/Baptousensible/Azimut/'
        'releases/tag/v0.3.0"/></entry></feed>'
    ).encode("utf-8")
    assert len(feed) > 600 * 1024
    routes = Routes({api_url: limited, RELEASES_FEED_URL: feed})
    service = _service(tmp_path, routes, current="0.4.0")
    versions = service.list_older_versions()
    assert [item.version_text for item in versions] == ["0.3.0"]


# ── F3/F3b : rétention et verrous du cache ────────────────────────────────
def test_prune_keeps_any_recent_file_for_other_versions(tmp_path):
    cache = tmp_path / "cache"
    recent_old = cache / "0.3.0"
    recent_old.mkdir(parents=True)
    (recent_old / "paquet").write_bytes(b"recent")
    future = cache / "0.5.0"
    future.mkdir(parents=True)
    (future / "paquet").write_bytes(b"future")
    current = cache / "0.4.0"
    current.mkdir(parents=True)
    (current / "paquet").write_bytes(b"installe")
    old = cache / "0.2.0"
    old.mkdir(parents=True)
    old_file = old / "paquet"
    old_file.write_bytes(b"ancien")
    old_time = time.time() - 8 * 24 * 3600
    os.utime(old_file, (old_time, old_time))

    _service(tmp_path, Routes({}), current="0.4.0")

    assert (recent_old / "paquet").is_file()
    assert (future / "paquet").is_file()
    assert not current.exists()                      # la version courante est retirée
    assert not old.exists()                          # ancien paquet sans fichier récent


@POSIX_ONLY
def test_prune_never_removes_a_held_old_lock_and_keeps_the_directory(tmp_path):
    import fcntl

    cache = tmp_path / "cache"
    old = cache / "0.2.0"
    old.mkdir(parents=True)
    package = old / "paquet"
    package.write_bytes(b"x")
    old_time = time.time() - 8 * 24 * 3600
    os.utime(package, (old_time, old_time))
    lock_path = cache / ".0.2.0.lock"
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    os.utime(lock_path, (old_time, old_time))
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        _service(tmp_path, Routes({}), cache=cache, current="0.4.0")
        assert old.is_dir()
        assert lock_path.is_file()
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    _service(tmp_path, Routes({}), cache=cache, current="0.4.0")
    assert not old.exists()
    assert lock_path.is_file()


@POSIX_ONLY
def test_remove_cached_version_keeps_its_lock(tmp_path):
    import fcntl

    cache = tmp_path / "cache"
    version = cache / "0.6.0"
    version.mkdir(parents=True)
    (version / "paquet").write_bytes(b"x")
    lock_path = cache / ".0.6.0.lock"
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        remove_cached_version(cache, "0.6.0")
        assert version.is_dir()
        assert lock_path.is_file()
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    remove_cached_version(cache, "0.6.0")
    assert not version.exists()
    assert lock_path.is_file()


# ── F6/P2 : conversions et échéance réseau ────────────────────────────────
def test_parse_utc_overflow_returns_none():
    assert service_mod._parse_utc("0001-01-01T00:00:00+14:00") is None


def test_download_rejects_an_unparseable_http_status(tmp_path, signing_key):
    result = _result(signing_key)
    response = FakeResponse(BODY, result.url, status="9" * 5000)
    service = _service(tmp_path, Routes({result.url: response}), retry_delays=())
    with pytest.raises(DownloadError) as error:
        service.download(result)
    assert error.value.code == "download_content_unreadable"


def test_fetch_bounds_slow_headers_with_the_global_deadline(tmp_path, monkeypatch):
    clock = {"now": 0.0}
    monkeypatch.setattr(service_mod.time, "monotonic", lambda: clock["now"])

    def slow_headers(_headers):
        clock["now"] += 61.0
        return FakeResponse(b"corps", LATEST_MANIFEST_URL)

    service = _service(tmp_path, Routes({LATEST_MANIFEST_URL: slow_headers}))
    with pytest.raises(NetworkError) as error:
        service._fetch(LATEST_MANIFEST_URL, 1024)
    assert error.value.code == "net_timeout"


# ── P1/N2 : annulation pendant la réception et le hachage ────────────────
def test_download_cancellation_stops_after_first_chunk_and_keeps_part(tmp_path,
                                                                      signing_key):
    body = b"x" * (2 * 1024 * 1024)
    result = _result(signing_key, body=body)
    cancel = threading.Event()

    class CancellingResponse(FakeResponse):
        def __init__(self) -> None:
            super().__init__(body, result.url, headers={"Content-Length": str(len(body))})
            self.reads = 0
            self.bytes_read = 0

        def read1(self, amount: int = -1) -> bytes:
            self.reads += 1
            chunk = body[self._position:self._position + min(amount, 64 * 1024)]
            self._position += len(chunk)
            self.bytes_read += len(chunk)
            cancel.set()
            return chunk

    response = CancellingResponse()
    service = _service(tmp_path, Routes({result.url: lambda _h: response}),
                       retry_delays=())
    with pytest.raises(CancelledError):
        service.download(result, cancel=cancel)
    assert response.reads == 1
    assert response.bytes_read <= 64 * 1024
    dest = service.download_path(result)
    assert not dest.exists()
    assert dest.with_name(dest.name + ".part").read_bytes() == body[:64 * 1024]


def test_cancellation_during_final_hash_keeps_part(tmp_path, signing_key, monkeypatch):
    result = _result(signing_key)
    service = _service(tmp_path, Routes({
        result.url: FakeResponse(BODY, result.url, headers={"Content-Length": str(len(BODY))}),
    }))
    cancel = threading.Event()
    original = service_mod._sha256_file

    def hash_then_cancel(path, *, cancel=None):
        assert cancel is not None
        cancel.set()
        return original(path, cancel=cancel)

    monkeypatch.setattr(service_mod, "_sha256_file", hash_then_cancel)
    with pytest.raises(CancelledError):
        service.download(result, cancel=cancel)
    dest = service.download_path(result)
    assert not dest.exists()
    part = dest.with_name(dest.name + ".part")
    assert part.read_bytes() == BODY


# ── N3 : rotation de clé et retour arrière ───────────────────────────────
def test_rotation_policies_keep_only_verifiable_older_versions(tmp_path, monkeypatch):
    old_key = Ed25519PrivateKey.generate()
    new_key = Ed25519PrivateKey.generate()
    old_id = key_id_for(_public(old_key))
    new_id = key_id_for(_public(new_key))
    monkeypatch.setitem(manifest_mod.PUBLIC_KEYS, old_id, _public(old_key))
    monkeypatch.setitem(manifest_mod.PUBLIC_KEYS, new_id, _public(new_key))
    old_manifest = _manifest("0.2.1")
    old_url = ("https://github.com/Baptousensible/Azimut/releases/download/"
               "v0.2.1/update.json")
    new_manifest = _manifest("0.3.0")
    new_url = ("https://github.com/Baptousensible/Azimut/releases/download/"
               "v0.3.0/update.json")
    api_url = f"{RELEASES_API_URL}?per_page=100&page=1"
    routes = Routes({
        api_url: json.dumps([
            {"tag_name": "v0.3.0", "published_at": "2026-12-05T12:00:00Z", "draft": False},
            {"tag_name": "v0.2.1", "published_at": "2026-12-04T12:00:00Z", "draft": False},
        ]).encode("utf-8"),
        old_url: old_manifest,
        old_url + ".sig": _sign(old_key, old_manifest),
        new_url: new_manifest,
        new_url + ".sig": _sign(new_key, new_manifest),
    })
    service = _service(tmp_path, routes, current="0.4.0")

    # Politique normale : l'ancienne clé est conservée, les anciennes releases restent
    # vérifiables et listées.
    assert [item.version_text for item in service.list_older_versions()] == ["0.3.0", "0.2.1"]
    assert service.check_older_version("0.2.1").manifest.version_text == "0.2.1"

    # Politique compromission : le plancher bloque le retour arrière dès la sélection,
    # même si l'ancienne clé est encore présente dans le client, puis reste appliqué
    # après son retrait.
    monkeypatch.setattr(keys_mod, "MIN_ROLLBACK_VERSION", "0.3.0")
    versions = service.list_older_versions()
    assert [item.version_text for item in versions] == ["0.3.0"]
    with pytest.raises(UpdateError) as blocked:
        service.check_older_version("0.2.1")
    assert blocked.value.code == "release_rollback_blocked"
    assert service.check_older_version("0.3.0").manifest.version_text == "0.3.0"

    monkeypatch.delitem(manifest_mod.PUBLIC_KEYS, old_id)
    assert [item.version_text for item in service.list_older_versions()] == ["0.3.0"]
    assert service.check_older_version("0.3.0").manifest.version_text == "0.3.0"
    with pytest.raises(UpdateError) as blocked_without_old_key:
        service.check_older_version("0.2.1")
    assert blocked_without_old_key.value.code == "release_rollback_blocked"

    # Sans plancher mais avec l'ancienne clé retirée, le manifeste est bien refusé par
    # la vérification de signature (défense en profondeur).
    monkeypatch.setattr(keys_mod, "MIN_ROLLBACK_VERSION", None)
    with pytest.raises(SignatureError) as error:
        service.check_older_version("0.2.1")
    assert error.value.code == "signature_unknown_key"


def test_download_does_not_retry_a_permanent_http_error(tmp_path, signing_key):
    result = _result(signing_key)
    routes = Routes({})
    service = _service(tmp_path, routes, retry_delays=(1.0,) * 7)
    with pytest.raises(NetworkError) as error:
        service.download(result)
    assert error.value.code == "download_http_status" and error.value.params.get("status") == 404
    assert len(routes.requests) == 1


def test_download_retries_a_transient_http_error(tmp_path, signing_key):
    result = _result(signing_key)

    def unavailable(_headers):
        raise urllib.error.HTTPError(result.url, 503, "Down", {}, None)

    routes = Routes({result.url: unavailable})
    service = _service(tmp_path, routes, retry_delays=(0.0,) * 7)
    with pytest.raises(UpdateError):
        service.download(result)
    assert len(routes.requests) > 1
