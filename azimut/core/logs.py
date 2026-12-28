"""Journalisation : fichier tournant dans le dossier de journaux utilisateur."""
from __future__ import annotations

import logging
import os
import re
import stat
import sys
import tempfile
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from azimut.core.paths import user_log_dir

_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"


class _SafeRotatingHandler(RotatingFileHandler):
    """Rotation qui ne décale les sauvegardes que si le journal peut être renommé.

    Sous Windows, un autre processus peut tenir ``azimut.log`` ouvert : la rotation
    échouerait après avoir déjà décalé les sauvegardes. On sonde d'abord le renommage
    aller-retour ; s'il échoue, le fichier reste en place et la ligne est ajoutée.

    L'ouverture réelle du flux est faite sans suivre de lien puis vérifiée sur le descripteur :
    un fichier remplacé par un lien ou un FIFO entre le contrôle et l'ouverture est refusé.
    """

    def _open(self):
        flags = os.O_WRONLY | os.O_CREAT
        flags |= os.O_APPEND if "a" in self.mode else os.O_TRUNC
        flags |= (getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                  | getattr(os, "O_BINARY", 0))
        fd = os.open(self.baseFilename, flags, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError(f"journal non régulier : {self.baseFilename}")
            return os.fdopen(fd, self.mode, encoding=self.encoding, errors=self.errors)
        except BaseException:
            os.close(fd)
            raise

    def doRollover(self) -> None:
        if self.stream:
            self.stream.close()
            self.stream = None
        # Sonde chaque fichier que la rotation devra déplacer : si un journal secondaire
        # (.1, .2…) est verrouillé, on abandonne avant que super() ne décale ou ne
        # supprime aucune sauvegarde. Un jeton unique évite un .probe résiduel après crash.
        targets = [self.baseFilename]
        if self.backupCount > 0:
            for index in range(1, self.backupCount + 1):
                name = f"{self.baseFilename}.{index}"
                try:
                    targets.append(self.rotation_filename(name))
                except Exception:  # noqa: BLE001 - un namer défaillant ne doit pas bloquer le journal
                    targets.append(name)
        token = f".azimut-probe-{os.getpid()}-{time.time_ns()}"
        for target in targets:
            if not os.path.lexists(target):
                continue
            probe = target + token
            try:
                os.rename(target, probe)
                os.rename(probe, target)
            except OSError as exc:
                _log.debug("Rotation du journal impossible (%s) : %s", target, exc)
                try:
                    if os.path.lexists(probe) and not os.path.lexists(target):
                        os.replace(probe, target)
                except OSError as restore_exc:
                    _log.debug("Restauration du journal impossible (%s) : %s", probe, restore_exc)
                if self.stream is None:
                    self.stream = self._open()
                return
        super().doRollover()


class _SingleLineFormatter(logging.Formatter):
    """Une entrée journalisée reste sur une ligne, trace d'exception comprise."""

    @staticmethod
    def _escape(text: str) -> str:
        return text.replace("\r\n", "\\n").replace("\r", "\\n").replace("\n", "\\n")

    def formatMessage(self, record: logging.LogRecord) -> str:
        return self._escape(super().formatMessage(record))

    def format(self, record: logging.LogRecord) -> str:
        return self._escape(super().format(record))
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
    try:
        existing = path.lstat()
    except FileNotFoundError:
        existing = None
    if existing is not None and (stat.S_ISLNK(existing.st_mode) or not stat.S_ISREG(existing.st_mode)):
        raise OSError(f"journal non régulier ou lien refusé : {path}")
    handler = _SafeRotatingHandler(path, maxBytes=1_000_000, backupCount=3, encoding="utf-8",
                                   errors="backslashreplace")
    try:
        os.chmod(path, 0o600)                    # lisible par le seul utilisateur (AZ-011)
    except OSError as exc:
        _log.debug("Permissions du journal non posées (%s) : %s", path, exc)
    handler.setFormatter(_SingleLineFormatter(_FORMAT))
    return handler


def setup_logging(level: int = logging.INFO) -> Path:
    """Configure le journal ``azimut.log`` (idempotent, permissions 0600). Renvoie le chemin du fichier.

    Si le dossier principal est en lecture seule ou que le fichier ne peut pas être ouvert,
    un journal de secours est ouvert dans le dossier temporaire privé de l'utilisateur, puis
    la console stand, si la journalisation restait autrement muette : aucune erreur d'Azimut
    ne disparaît sans trace.
    """
    logger = logging.getLogger(_ROOT_NAME)
    logger.setLevel(level)
    try:
        primary: Path | None = user_log_dir() / "azimut.log"
    except OSError as exc:
        _log.debug("Dossier de journaux utilisateur indisponible : %s", exc)
        primary = None
    fallback_initial = _fallback_log_path() if primary is None else None
    initial = primary if primary is not None else fallback_initial
    target = os.path.abspath(str(initial)) if initial is not None else ""
    for handler in list(logger.handlers):
        if getattr(handler, _MARK, False):
            if target and getattr(handler, "_azimut_target", "") == target:
                return Path(getattr(handler, "_azimut_path", str(initial)))  # déjà configuré
            logger.removeHandler(handler)        # autre cible (ex. dossiers changés) : on remplace
            handler.close()
    handler: logging.Handler | None = None
    path: Path | None = None
    if primary is not None:
        try:
            _prepare_private_dir(primary.parent)  # dossier privé (chemins personnels)
            handler = _make_file_handler(primary)
        except OSError as exc:
            _log.debug("Journal principal indisponible (%s) : %s", primary, exc)
        else:
            path = primary
    if handler is None:
        # Le secours vit dans un dossier temporaire déjà préparé par _fallback_log_path :
        # ne jamais refaire un chmod 0700 sur le dossier parent d'un chemin fourni.
        fallback = fallback_initial if primary is None else _fallback_log_path()
        if fallback is not None:
            try:
                handler = _make_file_handler(fallback)
            except OSError as exc:
                _log.debug("Journal de secours indisponible (%s) : %s", fallback, exc)
            else:
                path = fallback
    if handler is None:
        stream = sys.stderr if sys.stderr is not None else None
        if stream is not None:
            candidate = logging.StreamHandler(stream)
            candidate.setFormatter(_SingleLineFormatter(_FORMAT))
            handler = candidate
    if handler is None:
        handler = logging.NullHandler()          # ni fichier ni console : au moins aucun plantage
    if path is None:
        path = primary if primary is not None else Path(os.devnull)
    setattr(handler, _MARK, True)
    handler._azimut_target = os.path.abspath(str(path))
    handler._azimut_path = str(path)
    logger.addHandler(handler)
    return path


def get_logger(name: str) -> logging.Logger:
    """Logger « azimut.<name> » (le préfixe n'est pas doublé si ``name`` le contient déjà)."""
    if name == _ROOT_NAME or name.startswith(_ROOT_NAME + "."):
        return logging.getLogger(name)
    return logging.getLogger(f"{_ROOT_NAME}.{name}")
