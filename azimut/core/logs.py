"""Journalisation : fichier tournant dans le dossier de journaux utilisateur."""
from __future__ import annotations

import logging
import os
import re
import sys
import tempfile
from logging.handlers import RotatingFileHandler
from pathlib import Path

from azimut.core.paths import user_log_dir

_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"
_MARK = "_azimut_file_handler"
_ROOT_NAME = "azimut"

_log = logging.getLogger("azimut.logs")


def _prepare_private_dir(directory: Path) -> None:
    """Crée un dossier privé 0700 ; refuse un lien symbolique à sa place."""
    if directory.is_symlink():
        raise OSError(f"dossier de journaux qui est un lien symbolique : {directory}")
    directory.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(directory, 0o700)


def _fallback_log_path() -> Path | None:
    """Journal de secours dans le dossier temporaire privé de l'utilisateur (si le principal échoue)."""
    try:
        if os.name == "posix":
            token = str(os.getuid())
        else:
            raw = os.environ.get("USERNAME") or os.environ.get("USER") or "user"
            token = re.sub(r"[^A-Za-z0-9._-]", "_", raw) or "user"
        directory = Path(tempfile.gettempdir()) / f"azimut-{token}"
        _prepare_private_dir(directory)
        return directory / "azimut.log"
    except OSError:
        return None


def _make_file_handler(path: Path) -> logging.Handler:
    """Handler tournant 0600 sur ``path`` ; lève ``OSError`` si le fichier est inutilisable."""
    handler = RotatingFileHandler(path, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    try:
        os.chmod(path, 0o600)                    # lisible par le seul utilisateur (AZ-011)
    except OSError as exc:
        _log.debug("Permissions du journal non posées (%s) : %s", path, exc)
    handler.setFormatter(logging.Formatter(_FORMAT))
    return handler


def setup_logging(level: int = logging.INFO) -> Path:
    """Configure le journal ``azimut.log`` (idempotent, permissions 0600). Renvoie le chemin du fichier.

    Si le dossier principal est en lecture seule ou que le fichier ne peut pas être ouvert,
    un journal de secours est ouvert dans le dossier temporaire privé de l'utilisateur, puis
    la console stand, si la journalisation restait autrement muette : aucune erreur d'Azimut
    ne disparaît sans trace.
    """
    path = user_log_dir() / "azimut.log"
    logger = logging.getLogger(_ROOT_NAME)
    logger.setLevel(level)
    target = os.path.abspath(str(path))
    for handler in list(logger.handlers):
        if getattr(handler, _MARK, False):
            if getattr(handler, "_azimut_target", "") == target:
                return path                      # déjà configuré (même cible)
            logger.removeHandler(handler)        # autre cible (ex. dossiers changés) : on remplace
            handler.close()
    handler: logging.Handler | None = None
    try:
        _prepare_private_dir(path.parent)        # dossier privé (chemins et noms de fichiers personnels)
        handler = _make_file_handler(path)
    except OSError as exc:
        _log.debug("Journal principal indisponible (%s) : %s", path, exc)
    if handler is None:
        fallback = _fallback_log_path()
        if fallback is not None:
            try:
                handler = _make_file_handler(fallback)
            except OSError as exc:
                _log.debug("Journal de secours indisponible (%s) : %s", fallback, exc)
    if handler is None:
        stream = sys.stderr if sys.stderr is not None else None
        if stream is not None:
            candidate = logging.StreamHandler(stream)
            candidate.setFormatter(logging.Formatter(_FORMAT))
            handler = candidate
    if handler is None:
        handler = logging.NullHandler()          # ni fichier ni console : au moins aucun plantage
    setattr(handler, _MARK, True)
    handler._azimut_target = target
    logger.addHandler(handler)
    return path


def get_logger(name: str) -> logging.Logger:
    """Logger « azimut.<name> » (le préfixe n'est pas doublé si ``name`` le contient déjà)."""
    if name == _ROOT_NAME or name.startswith(_ROOT_NAME + "."):
        return logging.getLogger(name)
    return logging.getLogger(f"{_ROOT_NAME}.{name}")
