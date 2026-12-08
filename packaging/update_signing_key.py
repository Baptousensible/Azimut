"""Génère (ou relit) la clé Ed25519 qui signe le manifeste de mise à jour.

La clé privée ne doit jamais être versionnée ni publiée. Le script l'écrit dans
``.secrets/`` (ignoré par Git) avec les droits du propriétaire seulement, puis affiche
la clé publique et son identifiant à recopier dans ``azimut/core/updates/keys.py``.

Usage :
    python packaging/update_signing_key.py
    python packaging/update_signing_key.py --check
    python packaging/update_signing_key.py --force --out /chemin/secret.key
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import os
import tempfile
from contextlib import suppress
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

HEADER = "Azimut update signing key (Ed25519 seed, base64)"


def public_key_b64(key: Ed25519PrivateKey) -> str:
    """Clé publique brute encodée en base64 (format embarqué par l'application)."""
    raw = key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return base64.b64encode(raw).decode("ascii")


def key_id(public_b64: str) -> str:
    """Identifiant court et stable de la clé publique (pas un secret)."""
    return hashlib.sha256(base64.b64decode(public_b64)).hexdigest()[:16]


def load_private(path: Path) -> Ed25519PrivateKey:
    """Relit une graine Ed25519 encodée en base64, avec ou sans commentaire d'en-tête."""
    lines = [line.strip() for line in path.read_text(encoding="ascii").splitlines()
             if line.strip() and not line.strip().startswith("#")]
    if len(lines) != 1:
        raise SystemExit(f"Clé invalide : {path} doit contenir une seule ligne base64.")
    try:
        seed = base64.b64decode(lines[0], validate=True)
    except (ValueError, TypeError) as exc:
        raise SystemExit(f"Clé invalide : {path} n'est pas du base64.") from exc
    if len(seed) != 32:
        raise SystemExit(f"Clé invalide : {path} doit contenir 32 octets (Ed25519).")
    return Ed25519PrivateKey.from_private_bytes(seed)


def describe(path: Path, key: Ed25519PrivateKey) -> None:
    """Affiche les informations publiques, jamais la graine privée."""
    public = public_key_b64(key)
    print(f"private_key={path}")
    print(f"key_id={key_id(public)}")
    print(f"public_key={public}")


def _write_private_text(path: Path, text: str) -> None:
    """Écrit ``text`` en une fois, sans jamais exposer un fichier lisible par d'autres.

    ``mkstemp`` crée le fichier temporaire en 0600 dès l'ouverture : la graine n'existe
    jamais en 0644, même pendant l'écriture. Le renommage final est atomique, donc une
    interruption ne laisse pas de clé partielle à la place de la bonne.
    """
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name == "posix":
        with suppress(OSError):
            os.chmod(path.parent, 0o700)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    tmp = Path(temporary)
    try:
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            handle = os.fdopen(fd, "w", encoding="ascii", newline="\n")
        except BaseException:
            os.close(fd)
            raise
        with handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        if os.name == "posix":
            with suppress(OSError):
                os.chmod(path, 0o600)
    except BaseException:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def write_key(path: Path, *, force: bool) -> Ed25519PrivateKey:
    """Écrit une nouvelle clé en 0600, sans écraser une clé existante par accident."""
    if path.exists() and not force:
        raise SystemExit(f"{path} existe déjà ; utilisez --force pour la remplacer.")
    key = Ed25519PrivateKey.generate()
    seed = key.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    _write_private_text(path, f"# {HEADER}\n{base64.b64encode(seed).decode('ascii')}\n")
    return key


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path,
                        default=Path(__file__).resolve().parents[1] / ".secrets" / "update-signing.key",
                        help="chemin de la clé privée (défaut : .secrets/update-signing.key)")
    parser.add_argument("--force", action="store_true",
                        help="remplacer une clé existante (conservez l'ancienne clé publique dans keys.py "
                             "pour continuer à vérifier les anciennes releases)")
    parser.add_argument("--check", action="store_true",
                        help="relire la clé existante et afficher sa clé publique")
    args = parser.parse_args()

    path: Path = args.out
    if args.check:
        if not path.is_file():
            raise SystemExit(f"Clé introuvable : {path}")
        describe(path, load_private(path))
        return 0
    describe(path, write_key(path, force=args.force))
    print("Conservez cette clé hors du dépôt et sauvegardez-la : sans elle, aucune "
          "nouvelle release ne peut être signée.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
