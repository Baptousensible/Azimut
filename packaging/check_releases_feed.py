"""Contrôle à la publication : le flux Atom public reste lisible par les anciens clients.

Les clients déjà installés avant l'élargissement de ``MAX_FEED_BYTES`` gardent la limite
historique de 512 Kio. Ce script vérifie le flux public après publication et, avec
``--preflight-notes``, estime la taille du prochain flux avant de rendre la release
publique. Il vérifie aussi que la réponse est bien un document Atom.

Usage :
    python packaging/check_releases_feed.py
    python packaging/check_releases_feed.py --preflight-notes notes.md
"""
from __future__ import annotations

import argparse
import sys
import urllib.request
import xml.etree.ElementTree as ElementTree
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from azimut.core.updates.service import (  # noqa: E402 - racine ajoutée avant
    RELEASES_FEED_URL,
    USER_AGENT,
)

LEGACY_MAX_FEED_BYTES = 512 * 1024
# Marge pour l'enveloppe XML/HTML de la nouvelle entrée du flux.
FEED_ENTRY_OVERHEAD = 4096


def _validate_atom(data: bytes) -> None:
    try:
        root = ElementTree.fromstring(data)
    except (ElementTree.ParseError, ValueError, LookupError) as exc:
        raise ValueError("Flux des releases invalide (XML illisible).") from exc
    tag = root.tag.rsplit("}", 1)[-1]
    if tag != "feed":
        raise ValueError("Flux des releases invalide (Atom attendu).")


def check_feed(url: str, max_bytes: int = LEGACY_MAX_FEED_BYTES,
               opener=urllib.request.urlopen) -> bytes:
    """Télécharge le flux Atom et refuse une réponse plus grosse que ``max_bytes``."""
    if max_bytes <= 0:
        raise ValueError("La limite doit être positive.")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with opener(request, timeout=20) as response:
        data = response.read(max_bytes + 1)
    if not isinstance(data, bytes):
        raise ValueError("Flux des releases illisible.")
    if len(data) > max_bytes:
        raise ValueError(
            f"Le flux des releases dépasse {max_bytes} octets ({len(data)} octets lus).")
    _validate_atom(data)
    return data


def check_projected_feed(current_feed: bytes, notes_bytes: bytes,
                         max_bytes: int = LEGACY_MAX_FEED_BYTES) -> int:
    """Estime le flux après ajout de la release et refuse s'il dépasse ``max_bytes``."""
    if not isinstance(notes_bytes, bytes):
        raise ValueError("Notes de version illisibles.")
    estimate = len(current_feed) + len(notes_bytes) + FEED_ENTRY_OVERHEAD
    if estimate > max_bytes:
        raise ValueError(
            f"La publication dépasserait la limite du flux ({estimate} octets estimés, "
            f"limite {max_bytes}) ; raccourcissez les notes de version.")
    return estimate


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", default=RELEASES_FEED_URL)
    parser.add_argument("--max-bytes", type=int, default=LEGACY_MAX_FEED_BYTES)
    parser.add_argument("--preflight-notes", type=Path,
                        help="Estime le flux avant publication à partir de ces notes.")
    args = parser.parse_args(argv)
    if args.max_bytes <= 0:
        print("Erreur : --max-bytes doit être positif.", file=sys.stderr)
        return 1
    try:
        current = check_feed(args.url, args.max_bytes)
        if args.preflight_notes is not None:
            notes = args.preflight_notes.read_bytes()
            estimate = check_projected_feed(current, notes, args.max_bytes)
            print(f"Flux projeté valide : {estimate} octets estimés "
                  f"(limite {args.max_bytes}).")
            return 0
    except (OSError, ValueError) as exc:
        print(f"Erreur : {exc}", file=sys.stderr)
        return 1
    print(f"Flux des releases valide : {len(current)} octets (limite {args.max_bytes}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
