"""Génère ``update.json`` à partir des fichiers d'une release Azimut.

Le manifeste ne contient aucune URL : seuls le tag, le nom exact du fichier, sa taille
et son SHA-256 sont inscrits. L'application reconstruit l'URL GitHub et vérifie la
signature détachée avant de lire quoi que ce soit.

Usage :
    python packaging/make_update_manifest.py --release-dir release --version 0.3.0
    python packaging/make_update_manifest.py --release-dir release --version 0.3.0 \
        --tag v0.3.0 --output release/update.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from packaging.version import InvalidVersion, Version

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from azimut.core.updates.manifest import ASSET_SUFFIXES, MAX_ASSET_BYTES  # noqa: E402 - racine ajoutée avant

REPOSITORY = "Baptousensible/Azimut"
NOTES_URL = f"https://github.com/{REPOSITORY}/releases/tag/"
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z][0-9A-Za-z.-]*)?$")
TAG_RE = re.compile(r"^v\d+\.\d+\.\d+(?:-[0-9A-Za-z][0-9A-Za-z.-]*)?$")
# macOS Intel et Windows ARM64 sont construits quand le runner le permet ; les autres
# plateformes sont exigées. Les paquets ARM64 deviendront obligatoires une fois le job stable.
OPTIONAL_ASSETS = frozenset({"macos-x64-dmg", "windows-arm64-installer", "windows-arm64-portable"})


class ManifestBuildError(Exception):
    """Erreur de génération du manifeste."""


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def default_version() -> str:
    """Version courante lue dans ``azimut/__init__.py`` sans importer le paquet."""
    text = (ROOT / "azimut" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r"""__version__\s*(?::[^=\n]+)?=\s*["']([^"']+)["']""", text)
    return match.group(1) if match else "0.0.0"


def _version_order(text: str) -> Version:
    """Ordre PEP 440 complet (alpha.10 > alpha.2, pré-version < version finale)."""
    if not isinstance(text, str) or not VERSION_RE.fullmatch(text):
        raise ManifestBuildError(f"Version invalide : {text!r}")
    try:
        return Version(text)
    except InvalidVersion as exc:
        raise ManifestBuildError(f"Version invalide : {text!r}") from exc


def normalize_published_at(published_at: object) -> str:
    """Date ISO UTC normalisée, ou maintenant si ``published_at`` est None."""
    if published_at is None:
        return datetime.now(timezone.utc).replace(
            microsecond=0).isoformat().replace("+00:00", "Z")
    if not isinstance(published_at, str) or not published_at or len(published_at) > 64:
        raise ManifestBuildError("Date de publication invalide.")
    try:
        parsed_published = datetime.fromisoformat(published_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ManifestBuildError(f"Date de publication invalide : {published_at!r}") from exc
    if parsed_published.tzinfo is None:
        parsed_published = parsed_published.replace(tzinfo=timezone.utc)
    return parsed_published.astimezone(timezone.utc).replace(
        microsecond=0).isoformat().replace("+00:00", "Z")


def build_manifest(release_dir: Path, version: str, *, tag: str | None = None,
                   published_at: str | None = None, require_all: bool = True,
                   min_client: str | None = None) -> dict:
    """Construit le dictionnaire du manifeste à partir des fichiers présents."""
    parsed_version = _version_order(version)
    tag = tag or f"v{version}"
    if not TAG_RE.fullmatch(tag) or tag != f"v{version}":
        raise ManifestBuildError("Le tag doit être « v » suivi exactement de la version.")
    release_dir = Path(release_dir)
    if not release_dir.is_dir():
        raise ManifestBuildError(f"Dossier de release introuvable : {release_dir}")
    published = normalize_published_at(published_at)
    assets: dict[str, dict[str, object]] = {}
    missing: list[str] = []
    for key, suffix in ASSET_SUFFIXES.items():
        name = f"Azimut-{version}-{suffix}"
        path = release_dir / name
        if not path.is_file():
            if key in OPTIONAL_ASSETS:
                continue
            missing.append(key)
            continue
        size = path.stat().st_size
        if size <= 0:
            raise ManifestBuildError(f"Fichier vide : {path}")
        if size > MAX_ASSET_BYTES:
            raise ManifestBuildError(
                f"Fichier trop volumineux pour le client (limite {MAX_ASSET_BYTES} octets) : {path}")
        assets[key] = {
            "name": name,
            "size": size,
            "sha256": _file_sha256(path),
        }
    if require_all and missing:
        raise ManifestBuildError(
            "Fichiers obligatoires absents : " + ", ".join(missing))
    if not assets:
        raise ManifestBuildError("Aucun fichier de release reconnu.")
    data = {
        "schema": 1,
        "version": version,
        "tag": tag,
        "published_at": published,
        "notes_url": NOTES_URL + tag,
        "assets": assets,
    }
    if min_client:
        try:
            minimum = _version_order(min_client)
        except ManifestBuildError as exc:
            raise ManifestBuildError(
                f"Version client minimale invalide : {min_client!r}") from exc
        if minimum > parsed_version:
            raise ManifestBuildError(
                "La version client minimale dépasse la version publiée.")
        data["min_client"] = min_client
    return data


def serialize_manifest(data: dict) -> bytes:
    """Octets JSON stables du manifeste, signés tels quels."""
    return (json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True)
            + "\n").encode("utf-8")


def write_manifest(data: dict, output: Path) -> None:
    """Écrit un JSON stable, sans secret et sans URL de téléchargement."""
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(serialize_manifest(data))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--release-dir", type=Path, required=True,
                        help="dossier contenant les fichiers produits par la CI")
    parser.add_argument("--version", default=default_version(),
                        help="version sans « v » (défaut : version du paquet)")
    parser.add_argument("--tag", default=None, help="tag de release (défaut : v<version>)")
    parser.add_argument("--output", type=Path, default=None,
                        help="fichier de sortie (défaut : <release-dir>/update.json)")
    parser.add_argument("--published-at", default=None,
                        help="date ISO UTC (défaut : maintenant)")
    parser.add_argument("--min-client", default=None,
                        help="version minimale encore capable de se mettre à jour")
    parser.add_argument("--allow-missing", action="store_true",
                        help="ne pas exiger toutes les plateformes (tests locaux)")
    args = parser.parse_args(argv)
    output = args.output or (args.release_dir / "update.json")
    try:
        data = build_manifest(args.release_dir, args.version, tag=args.tag,
                              published_at=args.published_at,
                              require_all=not args.allow_missing,
                              min_client=args.min_client)
        write_manifest(data, output)
    except (ManifestBuildError, OSError) as exc:
        print(f"Erreur : {exc}", file=sys.stderr)
        return 1
    print(f"{len(data['assets'])} fichier(s) inscrit(s) dans {output}")
    print(f"Version {data['version']} · tag {data['tag']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
