"""Ajoute ``update.json`` et sa signature aux releases déjà publiées qui en manquent.

Les binaires publiés ne sont jamais modifiés ni remplacés. Le script lit les fichiers
déjà présents dans une release (nom, taille, SHA-256), construit le manifeste au format
courant, le signe avec la clé Ed25519 de release, vérifie la signature, puis téléverse
``update.json.sig`` avant ``update.json``. Par défaut il ne publie rien (simulation).

Usage :
    python packaging/backfill_update_manifests.py --output-dir build/manifests
    python packaging/backfill_update_manifests.py --publish v0.1.0 v0.2.0 v0.2.1
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from azimut.core.updates.manifest import (  # noqa: E402 - racine ajoutée avant
    ASSET_SUFFIXES,
    MANIFEST_SCHEMA,
    MAX_ASSET_BYTES,
    MAX_MANIFEST_BYTES,
    MAX_SIGNATURE_BYTES,
    NOTES_URL_PREFIX,
    REPOSITORY,
    UpdateError,
    is_valid_asset_name,
    is_valid_tag,
    parse_manifest,
)

API_URL = "https://api.github.com"
UPLOAD_URL = "https://uploads.github.com"
API_VERSION = "2022-11-28"
USER_AGENT = "Azimut-release-backfill"
MAX_RELEASES_PAGES = 20
MAX_SUMS_BYTES = 128 * 1024
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class BackfillError(Exception):
    """Erreur de complément d'une release (message lisible, sans secret)."""


def _load_sibling(name: str):
    """Charge un script voisin de ``packaging/`` sans dépendre de ``sys.path``."""
    path = Path(__file__).with_name(f"{name}.py")
    spec = importlib.util.spec_from_file_location(f"_azimut_packaging_{name}", path)
    if spec is None or spec.loader is None:
        raise BackfillError(f"Script introuvable : {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sign = _load_sibling("sign_update_manifest")
make_manifest = _load_sibling("make_update_manifest")


@dataclass(frozen=True)
class PreparedManifest:
    """Manifeste signé prêt à être publié pour une release existante."""

    release_id: int
    tag: str
    manifest_bytes: bytes
    signature_bytes: bytes
    needs_signature_upload: bool
    asset_count: int


def parse_checksums(raw: bytes) -> dict[str, str]:
    """Lit un ``SHA256SUMS.txt`` (format ``sha256sum``) sans accepter de doublon."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BackfillError("SHA256SUMS.txt illisible.") from exc
    checksums: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split(None, 1)
        if len(parts) != 2:
            raise BackfillError("SHA256SUMS.txt illisible.")
        digest, name = parts[0].lower(), parts[1].lstrip("*")
        if not _SHA256_RE.fullmatch(digest) or not is_valid_asset_name(name):
            raise BackfillError("SHA256SUMS.txt illisible.")
        if name in checksums and checksums[name] != digest:
            raise BackfillError(f"SHA256SUMS.txt contient deux empreintes pour {name}.")
        checksums[name] = digest
    if not checksums:
        raise BackfillError("SHA256SUMS.txt est vide.")
    return checksums


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse les redirections hors HTTPS et retire le jeton vers un autre hôte."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: N802 - API urllib
        old = urllib.parse.urlsplit(req.full_url)
        new = urllib.parse.urlsplit(newurl)
        if new.scheme.lower() != "https":
            raise urllib.error.HTTPError(newurl, code, "Redirection non HTTPS refusée",
                                         headers, fp)
        same_origin = ((old.scheme.lower(), (old.hostname or "").lower(), old.port)
                       == (new.scheme.lower(), (new.hostname or "").lower(), new.port))
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None and not same_origin:
            redirected.remove_header("Authorization")
        return redirected


def _default_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_SafeRedirectHandler())


class GitHubClient:
    """Accès minimal à l'API GitHub Releases (lecture, téléchargement, téléversement)."""

    def __init__(self, repository: str = REPOSITORY, *, token: str | None = None,
                 opener=None) -> None:
        self.repository = repository
        self.token = token
        self._opener = opener or _default_opener()

    def _headers(self, accept: str) -> dict[str, str]:
        headers = {
            "Accept": accept,
            "User-Agent": USER_AGENT,
            "X-GitHub-Api-Version": API_VERSION,
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def _open(self, request: urllib.request.Request, timeout: float = 30.0):
        try:
            return self._opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                payload = json.loads(exc.read(4096).decode("utf-8"))
            except (OSError, UnicodeDecodeError, ValueError, RecursionError):
                payload = None
            if isinstance(payload, dict) and isinstance(payload.get("message"), str):
                detail = " : " + payload["message"][:200]
            raise BackfillError(
                f"GitHub a répondu HTTP {exc.code} pour {request.full_url}{detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise BackfillError(f"GitHub injoignable : {exc}") from exc

    def list_releases(self) -> list[dict]:
        releases: list[dict] = []
        for page in range(1, MAX_RELEASES_PAGES + 1):
            url = (f"{API_URL}/repos/{self.repository}/releases"
                   f"?per_page=100&page={page}")
            request = urllib.request.Request(
                url, headers=self._headers("application/vnd.github+json"), method="GET")
            with self._open(request) as response:
                raw = response.read(4 * 1024 * 1024)
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, RecursionError) as exc:
                raise BackfillError("Réponse de l'API GitHub illisible.") from exc
            if not isinstance(data, list):
                raise BackfillError("Réponse de l'API GitHub illisible.")
            releases.extend(item for item in data if isinstance(item, dict))
            if len(data) < 100:
                break
        return releases

    def asset_bytes(self, asset: dict, limit: int) -> bytes:
        asset_id = asset.get("id")
        if not isinstance(asset_id, int) or isinstance(asset_id, bool):
            raise BackfillError("Identifiant de fichier GitHub absent.")
        url = f"{API_URL}/repos/{self.repository}/releases/assets/{asset_id}"
        request = urllib.request.Request(
            url, headers=self._headers("application/octet-stream"), method="GET")
        with self._open(request) as response:
            data = response.read(limit + 1)
        if not isinstance(data, bytes):
            raise BackfillError("Fichier GitHub illisible.")
        if len(data) > limit:
            raise BackfillError("Fichier GitHub trop volumineux.")
        return data

    def upload_asset(self, release_id: int, name: str, data: bytes) -> dict:
        if not self.token:
            raise BackfillError(
                "Jeton GitHub absent : définissez GH_TOKEN ou GITHUB_TOKEN pour publier.")
        query = urllib.parse.urlencode({"name": name})
        url = f"{UPLOAD_URL}/repos/{self.repository}/releases/{release_id}/assets?{query}"
        headers = self._headers("application/vnd.github+json")
        headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method="POST")
        with self._open(request) as response:
            status = getattr(response, "status", None)
            raw = response.read(1024 * 1024)
        if status not in (None, 201):
            raise BackfillError(f"Téléversement de {name} refusé (HTTP {status}).")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise BackfillError(f"Réponse de téléversement illisible pour {name}.") from exc
        if not isinstance(payload, dict) or payload.get("name") != name:
            raise BackfillError(f"Réponse de téléversement inattendue pour {name}.")
        expected_digest = "sha256:" + hashlib.sha256(data).hexdigest()
        digest = payload.get("digest")
        if isinstance(digest, str) and digest and digest != expected_digest:
            raise BackfillError(f"Empreinte GitHub inattendue après téléversement de {name}.")
        return payload


def _prepare_release(client: GitHubClient, release: dict, keys: list,
                     expected_key_id: str | None) -> PreparedManifest | None:
    tag = release.get("tag_name")
    if not is_valid_tag(tag):
        raise BackfillError(f"Tag de release invalide : {tag!r}")
    version = tag[1:]
    assets = release.get("assets")
    if not isinstance(assets, list):
        raise BackfillError(f"{tag} : liste de fichiers absente.")
    by_name = {asset.get("name"): asset for asset in assets
               if isinstance(asset, dict) and isinstance(asset.get("name"), str)}
    has_manifest = "update.json" in by_name
    has_signature = "update.json.sig" in by_name
    if has_manifest and has_signature:
        try:
            existing_manifest = client.asset_bytes(by_name["update.json"], MAX_MANIFEST_BYTES)
            existing_signature = client.asset_bytes(
                by_name["update.json.sig"], MAX_SIGNATURE_BYTES)
            parsed = parse_manifest(existing_manifest, existing_signature)
        except (BackfillError, UpdateError) as exc:
            raise BackfillError(
                f"{tag} : manifeste existant refusé par la vérification : {exc}") from exc
        if parsed.version_text != version or parsed.tag != tag:
            raise BackfillError(f"{tag} : manifeste existant incohérent avec la release.")
        return None
    if has_manifest and not has_signature:
        raise BackfillError(
            f"{tag} : update.json existe sans update.json.sig ; correction manuelle requise.")
    if release.get("immutable") is True:
        raise BackfillError(
            f"{tag} : release immuable, impossible d'y ajouter un manifeste.")
    release_id = release.get("id")
    if not isinstance(release_id, int) or isinstance(release_id, bool):
        raise BackfillError(f"{tag} : identifiant de release absent.")

    sums_asset = by_name.get("SHA256SUMS.txt")
    checksums = parse_checksums(client.asset_bytes(sums_asset, MAX_SUMS_BYTES)) \
        if sums_asset is not None else {}
    manifest_assets: dict[str, dict[str, object]] = {}
    for key, suffix in ASSET_SUFFIXES.items():
        name = f"Azimut-{version}-{suffix}"
        asset = by_name.get(name)
        if asset is None:
            continue
        size = asset.get("size")
        if not isinstance(size, int) or isinstance(size, bool) \
                or not 1 <= size <= MAX_ASSET_BYTES:
            raise BackfillError(f"{tag} : taille invalide pour {name}.")
        api_digest = asset.get("digest")
        digest: str | None = None
        if api_digest is not None:
            if not isinstance(api_digest, str) \
                    or not re.fullmatch(r"sha256:[0-9a-f]{64}", api_digest):
                raise BackfillError(f"{tag} : empreinte GitHub invalide pour {name}.")
            digest = api_digest[7:]
        listed = checksums.get(name)
        if checksums and listed is None:
            raise BackfillError(f"{tag} : {name} absent de SHA256SUMS.txt.")
        if listed is not None:
            if digest is not None and digest != listed:
                raise BackfillError(
                    f"{tag} : SHA256SUMS.txt et GitHub diffèrent pour {name}.")
            digest = listed if digest is None else digest
        if digest is None:
            raise BackfillError(
                f"{tag} : aucune empreinte SHA-256 disponible pour {name}.")
        manifest_assets[key] = {"name": name, "sha256": digest, "size": size}
    if not manifest_assets:
        raise BackfillError(f"{tag} : aucun paquet Azimut-{version}-* reconnu.")

    try:
        published_at = make_manifest.normalize_published_at(release.get("published_at"))
    except make_manifest.ManifestBuildError as exc:
        raise BackfillError(f"{tag} : {exc}") from exc
    data = {
        "schema": MANIFEST_SCHEMA,
        "version": version,
        "tag": tag,
        "published_at": published_at,
        "notes_url": NOTES_URL_PREFIX + tag,
        "assets": manifest_assets,
    }
    manifest_bytes = make_manifest.serialize_manifest(data)
    if len(manifest_bytes) > MAX_MANIFEST_BYTES:
        raise BackfillError(f"{tag} : manifeste trop volumineux.")
    try:
        payload = sign.sign_manifest_many(
            manifest_bytes, keys, expected_key_id=expected_key_id)
    except sign.SigningError as exc:
        raise BackfillError(f"{tag} : {exc}") from exc
    signature_bytes = (json.dumps(
        payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    try:
        parsed = parse_manifest(manifest_bytes, signature_bytes)
    except UpdateError as exc:
        raise BackfillError(
            f"{tag} : manifeste signé refusé par la vérification : {exc}") from exc
    if parsed.version_text != version or parsed.tag != tag:
        raise BackfillError(f"{tag} : manifeste incohérent avec la release.")

    needs_signature_upload = True
    if has_signature:
        existing = client.asset_bytes(by_name["update.json.sig"], MAX_SIGNATURE_BYTES)
        if existing != signature_bytes:
            raise BackfillError(
                f"{tag} : update.json.sig partiel ne correspond pas à la signature attendue.")
        needs_signature_upload = False
    return PreparedManifest(
        release_id=release_id, tag=tag, manifest_bytes=manifest_bytes,
        signature_bytes=signature_bytes,
        needs_signature_upload=needs_signature_upload,
        asset_count=len(manifest_assets))


def backfill(tags: list[str], *, client: GitHubClient, keys: list,
             expected_key_id: str | None = None, publish: bool = False,
             output_dir: Path | None = None, out=print) -> int:
    """Prépare les manifestes manquants, puis les écrit ou les publie."""
    releases = client.list_releases()
    published = [release for release in releases if release.get("draft") is False]
    if tags:
        requested = list(dict.fromkeys(tags))
        by_tag = {release.get("tag_name"): release for release in published}
        missing = [tag for tag in requested if tag not in by_tag]
        if missing:
            raise BackfillError("Release publiée introuvable : " + ", ".join(missing))
        selected = [by_tag[tag] for tag in requested]
    else:
        selected = published
    if not selected:
        raise BackfillError("Aucune release publiée à compléter.")

    prepared: list[PreparedManifest] = []
    for release in selected:
        item = _prepare_release(client, release, keys, expected_key_id)
        if item is None:
            out(f"{release.get('tag_name')} : manifeste déjà présent et valide, ignoré.")
        else:
            prepared.append(item)
    if not prepared:
        out("Aucune release à compléter.")
        return 0

    if output_dir is not None:
        destination = Path(output_dir)
        for item in prepared:
            folder = destination / item.tag
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "update.json").write_bytes(item.manifest_bytes)
            (folder / "update.json.sig").write_bytes(item.signature_bytes)
            out(f"{item.tag} : fichiers écrits dans {folder}.")
    if publish:
        for item in prepared:
            if item.needs_signature_upload:
                client.upload_asset(item.release_id, "update.json.sig", item.signature_bytes)
            client.upload_asset(item.release_id, "update.json", item.manifest_bytes)
            out(f"{item.tag} : manifeste signé publié ({item.asset_count} fichier(s)).")
    else:
        for item in prepared:
            out(f"[simulation] {item.tag} : manifeste prêt "
                f"({item.asset_count} fichier(s), publication non demandée).")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("tags", nargs="*", help="tags à compléter (défaut : toutes les "
                        "releases publiées sans manifeste)")
    parser.add_argument("--repository", default=REPOSITORY, help="dépôt GitHub officiel")
    parser.add_argument("--key", type=Path, action="append", default=None,
                        help="fichier de clé privée Ed25519 (répétable)")
    parser.add_argument("--key-env", action="append", default=None,
                        help="nom du secret contenant la clé (défaut : "
                             f"{sign.DEFAULT_ENV}, répétable)")
    parser.add_argument("--key-id", default=None,
                        help="identifiant attendu de la clé active dans keys.py (garde-fou)")
    parser.add_argument("--output-dir", type=Path, default=None,
                        help="écrit update.json et sa signature dans ce dossier")
    parser.add_argument("--publish", action="store_true",
                        help="téléverse signature puis manifeste (sinon simulation)")
    args = parser.parse_args(argv)
    try:
        keys = []
        for path in args.key or []:
            keys.append(sign.load_private_key(path))
        env_names = list(args.key_env or [])
        if not args.key and not env_names:
            env_names = [sign.DEFAULT_ENV]
        for name in env_names:
            keys.append(sign.load_private_from_env(name))
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or None
        client = GitHubClient(args.repository, token=token)
        return backfill(args.tags, client=client, keys=keys,
                        expected_key_id=args.key_id, publish=args.publish,
                        output_dir=args.output_dir)
    except (BackfillError, sign.SigningError, UpdateError, OSError) as exc:
        print(f"Erreur : {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
