#!/usr/bin/env python3
"""Construit l'extension Rust optionnelle ``azimut._native`` (PyO3, ABI stable Python 3.11+).

Usage : python native/build.py

Prérequis : Rust stable (cargo). L'extension est copiée dans ``azimut/`` ; elle se charge
automatiquement si elle est présente, sinon Dedup et Scope utilisent leur repli Python.

Variables d'environnement :
  AZIMUT_CARGO       chemin de cargo (par défaut celui du PATH)
  CARGO_TARGET_DIR   dossier cible (par défaut build/rust, ignoré par Git)
  PYO3_PYTHON        interpréteur vu par PyO3 (par défaut sys.executable)
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CRATE_DIR = ROOT / "native" / "azimut_core"
TARGET_DIR = ROOT / "build" / "rust"
PACKAGE_DIR = ROOT / "azimut"


def _platform() -> str:
    """Plateforme logique (testable sans modifier os.name, dont dépend Path)."""
    return "win32" if os.name == "nt" else sys.platform


def extension_suffix() -> str:
    """Nom du fichier importable par Python (ABI stable 3.11+)."""
    return ".pyd" if _platform() == "win32" else ".abi3.so"


def library_name() -> str:
    """Nom de la bibliothèque produite par cargo pour la plateforme courante."""
    platform_name = _platform()
    if platform_name == "win32":
        return "_native.dll"
    if platform_name == "darwin":
        return "lib_native.dylib"
    return "lib_native.so"


def find_cargo() -> str | None:
    return os.environ.get("AZIMUT_CARGO") or shutil.which("cargo")


def remove_old_extensions() -> None:
    for pattern in ("_native*.so", "_native*.pyd"):
        for old in PACKAGE_DIR.glob(pattern):
            old.unlink()


def main() -> int:
    manifest = CRATE_DIR / "Cargo.toml"
    if not manifest.is_file():
        print(f"ERREUR : {manifest} introuvable.")
        return 1
    cargo = find_cargo()
    if cargo is None:
        print("ERREUR : cargo introuvable (installez Rust stable : https://rustup.rs).")
        print("  Pour un build de développement sans extension : AZIMUT_SKIP_NATIVE=1 python packaging/build.py")
        return 1
    target_dir = Path(os.environ.get("CARGO_TARGET_DIR") or TARGET_DIR)
    env = os.environ.copy()
    env.setdefault("PYO3_PYTHON", sys.executable)
    # PyO3 0.30 : l'extension distribuée ne lie pas libpython (résolution à l'exécution par
    # Python) ; `cargo test` lancé sans cette variable se lie normalement à libpython.
    env["PYO3_BUILD_EXTENSION_MODULE"] = "1"
    cmd = [cargo, "build", "--release", "--locked", "--manifest-path", str(manifest),
           "--target-dir", str(target_dir)]
    print("Commande :", " ".join(cmd))
    result = subprocess.run(cmd, env=env, check=False)
    if result.returncode != 0:
        print(f"ERREUR : compilation Rust échouée (code {result.returncode}).")
        return result.returncode
    built = target_dir / "release" / library_name()
    if not built.is_file():
        print(f"ERREUR : bibliothèque compilée introuvable : {built}")
        return 1
    target = PACKAGE_DIR / f"_native{extension_suffix()}"
    remove_old_extensions()
    shutil.copy2(built, target)
    print(f"Extension Rust : {target.relative_to(ROOT).as_posix()} ({target.stat().st_size // 1024} Kio)")
    smoke = (
        "import hashlib, io\n"
        "from azimut import _native\n"
        "from azimut.core import native as registry\n"
        "assert registry.load() is not None, 'fonctions requises manquantes'\n"
        "data = b'azimut'\n"
        "digest, full = _native.quick_digest(io.BytesIO(data), len(data), 128, 64)\n"
        "assert full and digest == hashlib.blake2b(data, digest_size=32).hexdigest()\n"
        "print('Auto-test Rust : OK')\n"
    )
    smoke_env = env.copy()
    smoke_env.pop("AZIMUT_SANS_NATIVE", None)
    check = subprocess.run([sys.executable, "-c", smoke], cwd=ROOT, env=smoke_env,
                           check=False)
    if check.returncode != 0:
        print("ERREUR : l'extension compilée ne se charge pas depuis azimut/.")
        target.unlink(missing_ok=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
