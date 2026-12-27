"""Génère ``update-catalog.json``, catalogue signé de fraîcheur du manifeste.

Le catalogue lie le manifeste publié par son SHA-256 exact, sa version, son tag et une
date de génération. Il est signé avec la même clé Ed25519 que ``update.json``. Le client
l'interroge par défaut sur la dernière release ; frais, il impose la liaison au manifeste
et son âge (24 h maximum). En mode automatique, un catalogue absent ou périmé (le
catalogue d'une release expire au bout de 24 h) fait poursuivre avec le manifeste signé
seulement si sa version n'est pas antérieure à la dernière release publiée lue sur le flux
GitHub ;
une signature ou une liaison invalide reste refusée. Une URL explicite
(``AZIMUT_UPDATE_CATALOG_URL`` ou ``catalog_url`` en Python) reste stricte : catalogue
absent, périmé ou futur refusé. Une valeur vide désactive le catalogue.

Usage :
    python packaging/make_update_catalog.py --manifest release/update.json \\
        --output release/update-catalog.json
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from azimut.core.updates.catalog import (  # noqa: E402 - chemin du dépôt ajouté avant
    MAX_CATALOG_AGE,
    build_catalog,
)
from azimut.core.updates.manifest import REPOSITORY, UpdateError  # noqa: E402
from azimut.core.updates.service import LATEST_MANIFEST_URL  # noqa: E402


class CatalogBuildError(Exception):
    """Erreur de génération du catalogue."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def write_catalog(data: dict[str, object], output: Path) -> None:
    """Écrit un catalogue stable, sans secret, sans URL de téléchargement."""
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8", newline="\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--manifest", type=Path, default=Path("release/update.json"),
                        help="manifeste signé (défaut : release/update.json)")
    parser.add_argument("--manifest-url", default=LATEST_MANIFEST_URL,
                        help="URL exacte attendue du manifeste")
    parser.add_argument("--output", type=Path, default=None,
                        help="catalogue de sortie (défaut : <manifest-dir>/update-catalog.json)")
    parser.add_argument("--generated-at", default=None,
                        help="date ISO UTC (défaut : maintenant)")
    parser.add_argument("--max-age-seconds", type=int, default=int(MAX_CATALOG_AGE.total_seconds()),
                        help="durée de validité du catalogue, 60 à 86400 secondes")
    parser.add_argument("--repository", default=REPOSITORY,
                        help="dépôt GitHub officiel")
    args = parser.parse_args(argv)
    manifest_path = Path(args.manifest)
    output = args.output or manifest_path.with_name("update-catalog.json")
    try:
        manifest_bytes = manifest_path.read_bytes()
        if not manifest_bytes:
            raise CatalogBuildError("Manifeste vide.")
        try:
            manifest = json.loads(manifest_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise CatalogBuildError("Manifeste illisible.") from exc
        if not isinstance(manifest, dict):
            raise CatalogBuildError("Manifeste illisible.")
        data = build_catalog(
            manifest_bytes, manifest,
            generated_at=args.generated_at or _utc_now(),
            max_age_seconds=args.max_age_seconds,
            manifest_url=args.manifest_url,
            repository=args.repository)
        write_catalog(data, output)
    except (CatalogBuildError, UpdateError, OSError) as exc:
        print(f"Erreur : {exc}", file=sys.stderr)
        return 1
    print(f"Catalogue écrit dans {output}")
    print(f"Version {data['version']} · manifeste {data['manifest_sha256'][:16]}…")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
