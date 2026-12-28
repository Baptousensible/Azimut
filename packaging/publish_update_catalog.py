"""Publie le catalogue signé sur la branche mutable ``update-catalog-data``.

Les releases GitHub étant immuables, le catalogue de fraîcheur est poussé sur une branche
orpheline dédiée, servie par raw.githubusercontent.com. Le script travaille dans un dépôt
temporaire : il ne modifie ni l'arbre de travail ni les fichiers de release. Il est appelé
par le job de publication d'une release et par le workflow planifié de re-signature.

Usage :
    GH_TOKEN=... python packaging/publish_update_catalog.py \\
        --source-dir release --repository owner/repo
"""
from __future__ import annotations

import argparse
import base64
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

CATALOG_BRANCH = "update-catalog-data"
CATALOG_FILES = ("update-catalog.json", "update-catalog.json.sig")
_REPOSITORY_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_GIT_USER = "github-actions[bot]"
_GIT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"


def _run_git(args: list[str], *, cwd: Path, env: dict[str, str]) -> None:
    result = subprocess.run(
        ["git", *args], cwd=cwd, env=env, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(f"git {' '.join(args[:2])} a échoué : {detail}")


def _git_environment(token: str | None) -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_AUTHOR_NAME"] = _GIT_USER
    env["GIT_AUTHOR_EMAIL"] = _GIT_EMAIL
    env["GIT_COMMITTER_NAME"] = _GIT_USER
    env["GIT_COMMITTER_EMAIL"] = _GIT_EMAIL
    if token:
        # Le jeton n'apparaît pas dans les arguments du processus git.
        credentials = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = "http.https://github.com/.extraheader"
        env["GIT_CONFIG_VALUE_0"] = f"AUTHORIZATION: basic {credentials}"
    return env


def github_remote(repository: str, token: str | None) -> str:
    """Construit l'URL HTTPS GitHub et exige un jeton pour l'authentification."""
    if not _REPOSITORY_RE.fullmatch(repository):
        raise ValueError("Nom de dépôt invalide.")
    if not token:
        raise ValueError("Jeton GH_TOKEN absent.")
    return f"https://github.com/{repository}.git"


def publish_catalog(source_dir: Path, *, branch: str = CATALOG_BRANCH,
                    remote_url: str, token: str | None = None) -> None:
    """Force la branche orpheline ``branch`` à ne contenir que les deux fichiers signés."""
    source = Path(source_dir)
    for name in CATALOG_FILES:
        candidate = source / name
        if not candidate.is_file():
            raise FileNotFoundError(f"Fichier de catalogue manquant : {candidate}")
    env = _git_environment(token)
    with tempfile.TemporaryDirectory(prefix="azimut-catalog-") as temporary:
        repo = Path(temporary) / "repo"
        repo.mkdir()
        _run_git(["init", "--quiet", "--initial-branch", branch], cwd=repo, env=env)
        for name in CATALOG_FILES:
            shutil.copyfile(source / name, repo / name)
        _run_git(["add", "--", *CATALOG_FILES], cwd=repo, env=env)
        _run_git(["commit", "--quiet", "-m", "Rafraîchit le catalogue signé de fraîcheur"],
                 cwd=repo, env=env)
        _run_git(["push", "--quiet", "--force", remote_url,
                  f"HEAD:refs/heads/{branch}"], cwd=repo, env=env)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source-dir", required=True, type=Path)
    parser.add_argument("--repository")
    parser.add_argument("--remote-url", help="Dépôt distant explicite (tests locaux).")
    parser.add_argument("--branch", default=CATALOG_BRANCH)
    args = parser.parse_args(argv)
    if bool(args.repository) == bool(args.remote_url):
        print("Erreur : indiquez --repository ou --remote-url (exclusivement).", file=sys.stderr)
        return 1
    try:
        if args.repository:
            remote = github_remote(args.repository, os.environ.get("GH_TOKEN"))
            token = os.environ.get("GH_TOKEN")
        else:
            remote = args.remote_url
            token = None
        publish_catalog(args.source_dir, branch=args.branch, remote_url=remote, token=token)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"Erreur : {exc}", file=sys.stderr)
        return 1
    print(f"Catalogue publié sur la branche {args.branch}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
