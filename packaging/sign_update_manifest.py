"""Signe ``update.json`` avec la clé Ed25519 de release (signature détachée).

La clé privée est lue depuis un fichier (``--key``) ou, en CI, depuis la variable
``AZIMUT_UPDATE_SIGNING_KEY`` qui contient la graine Ed25519 en base64. Le script ne
l'affiche jamais et vérifie sa propre signature avant de quitter.

Usage :
    python packaging/sign_update_manifest.py --manifest release/update.json
    python packaging/sign_update_manifest.py --manifest release/update.json \
        --key .secrets/update-signing.key --output release/update.json.sig
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sys
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

MAX_MANIFEST_BYTES = 64 * 1024
DEFAULT_ENV = "AZIMUT_UPDATE_SIGNING_KEY"


class SigningError(Exception):
    """Erreur de lecture de clé ou de signature."""


def _decode_seed(value: str) -> bytes:
    lines = [line.strip() for line in value.splitlines()
             if line.strip() and not line.strip().startswith("#")]
    if len(lines) != 1:
        raise SigningError("La clé doit contenir une seule ligne base64.")
    try:
        seed = base64.b64decode(lines[0], validate=True)
    except (ValueError, TypeError) as exc:
        raise SigningError("La clé n'est pas du base64 valide.") from exc
    if len(seed) != 32:
        raise SigningError("La clé doit contenir 32 octets (graine Ed25519).")
    return seed


def load_private_key(path: Path) -> Ed25519PrivateKey:
    """Clé depuis un fichier 0600, avec commentaire d'en-tête toléré."""
    try:
        value = path.read_text(encoding="ascii")
    except OSError as exc:
        raise SigningError(f"Clé introuvable ou illisible : {path}") from exc
    return Ed25519PrivateKey.from_private_bytes(_decode_seed(value))


def load_private_from_env(name: str) -> Ed25519PrivateKey:
    """Clé depuis un secret CI : chemin de fichier ou graine base64."""
    value = os.environ.get(name, "")
    if not value:
        raise SigningError(f"Secret {name} absent : signature refusée.")
    candidate = Path(value)
    if "\n" not in value and candidate.is_file():
        return load_private_key(candidate)
    return Ed25519PrivateKey.from_private_bytes(_decode_seed(value))


def public_b64(key: Ed25519PrivateKey) -> str:
    raw = key.public_key().public_bytes(serialization.Encoding.Raw,
                                        serialization.PublicFormat.Raw)
    return base64.b64encode(raw).decode("ascii")


def key_id(public: str) -> str:
    return hashlib.sha256(base64.b64decode(public)).hexdigest()[:16]


def sign_manifest(manifest: bytes, key: Ed25519PrivateKey, *, expected_key_id: str | None = None) -> dict:
    """Retourne la signature détachée, après avoir vérifié la clé et les limites."""
    if not manifest or len(manifest) > MAX_MANIFEST_BYTES:
        raise SigningError("Taille de manifeste invalide.")
    public = public_b64(key)
    identifier = key_id(public)
    if expected_key_id and expected_key_id != identifier:
        raise SigningError(
            f"La clé fournie a l'identifiant {identifier}, pas {expected_key_id}.")
    signature = key.sign(manifest)
    try:
        Ed25519PublicKey.from_public_bytes(base64.b64decode(public)).verify(signature, manifest)
    except (InvalidSignature, ValueError) as exc:
        raise SigningError("La signature produite ne se vérifie pas.") from exc
    return {
        "key_id": identifier,
        "signature": base64.b64encode(signature).decode("ascii"),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=None,
                        help="signature (défaut : <manifest>.sig)")
    parser.add_argument("--key", type=Path, default=None,
                        help="fichier de clé privée (sinon variable d'environnement)")
    parser.add_argument("--key-env", default=DEFAULT_ENV,
                        help=f"nom du secret CI (défaut : {DEFAULT_ENV})")
    parser.add_argument("--key-id", default=None,
                        help="identifiant attendu dans keys.py (garde-fou)")
    args = parser.parse_args(argv)
    try:
        manifest = args.manifest.read_bytes()
        key = load_private_key(args.key) if args.key else load_private_from_env(args.key_env)
        payload = sign_manifest(manifest, key, expected_key_id=args.key_id)
    except (SigningError, OSError) as exc:
        print(f"Erreur : {exc}", file=sys.stderr)
        return 1
    output = args.output or args.manifest.with_name(args.manifest.name + ".sig")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                      encoding="utf-8", newline="\n")
    print(f"Signature écrite dans {output}")
    print(f"key_id={payload['key_id']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
