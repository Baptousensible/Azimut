"""Façade publique du module Takeout pour les autres modules."""
from __future__ import annotations

import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from azimut.core.logs import get_logger
from azimut.modules.tags import api as tags
from azimut.modules.takeout.engine import (
    DirIndex,
    Options,
    Plan,
    Sidecar,
    TZ_UTC,
    build_plan,
    load_sidecar,
)

_log = get_logger("takeout.api")


@dataclass(frozen=True)
class Injection:
    """Modifications Takeout prêtes à écrire dans un fichier produit par un autre module."""

    plan: Plan
    args: list[str]


class WriteResult(Protocol):
    """Résultat minimal d'une commande ExifTool exécutée par l'appelant."""

    returncode: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class InjectionOutcome:
    """Bilan d'une injection Takeout : ce qui a été écrit et pourquoi sinon."""

    injection: Injection | None = None
    written: bool = False
    unavailable: bool = False        # format non modifiable : seule la date a été alignée
    missing_tool: bool = False       # ExifTool absent
    failed: bool = False             # JSON invalide, argfile ou ExifTool en échec


def prepare_injection(path: str | Path, sidecar: Sidecar | None, *, tz: str = TZ_UTC,
                      overwrite: bool = True,
                      entries: Iterable[tags.TagEntry] | None = None) -> Injection | None:
    """Prépare les arguments ExifTool d'injection date/GPS dans un fichier produit.

    Renvoie None sans JSON compagnon. Sinon, le plan donne la date de modification à aligner
    et les notes de l'écriture, et `args` contient les arguments ExifTool adaptés au format réel
    de `path` (image ou vidéo). `entries` sont les tags déjà présents dans ce fichier produit :
    ils permettent de supprimer les anciennes positions XMP/IPTC lors d'un écrasement GPS.
    Lève ValueError si les données du JSON sont invalides ; le fichier source n'est jamais modifié
    par cet appel.
    """
    if sidecar is None:
        return None
    target = Path(path)
    plan = build_plan(target, sidecar, [], Options(overwrite=overwrite, tz=tz))
    args = tags.change_args(tags.resolve_changes(target, plan.changes, entries=entries))
    return Injection(plan=plan, args=args)


def inject_sidecar(path: str | Path, sidecar: Sidecar | None, *,
                   tz: str = TZ_UTC, overwrite: bool = True,
                   entries: Iterable[tags.TagEntry] | None = None,
                   exiftool: Path | None,
                   run: Callable[[list[str]], WriteResult],
                   log: Callable[[str, str], None]) -> InjectionOutcome:
    """Écrit les données Takeout dans un fichier produit, puis aligne sa date de modification.

    `run` exécute la commande ExifTool fournie par le worker appelant ; `log(level, text)` reçoit
    les avertissements. Aucune exception d'écriture ne remonte : le JSON Takeout reste copié.
    """
    target = Path(path)
    name = target.name
    try:
        injection = prepare_injection(target, sidecar, tz=tz, overwrite=overwrite, entries=entries)
    except ValueError as exc:
        log("WARN", f"{name} : métadonnées Takeout ignorées ({exc}).")
        return InjectionOutcome(failed=True)
    if injection is None:
        return InjectionOutcome()
    plan, args = injection.plan, injection.args
    written = unavailable = missing_tool = failed = False
    if args:
        if exiftool is None:
            log("WARN", f"{name} : ExifTool introuvable, métadonnées Takeout ignorées.")
            missing_tool = True
        else:
            session_run = getattr(run, "session", None)
            if callable(session_run):
                try:
                    lines = tags.session_command_lines(target, args)
                    res = session_run(lines)
                except ValueError as exc:
                    log("WARN", f"{name} : métadonnées Takeout ignorées ({exc}).")
                    failed = True
                except OSError as exc:
                    log("WARN", f"{name} : métadonnées Takeout ignorées ({exc}).")
                    failed = True
                else:
                    ok, msg = tags.parse_write_result(res.returncode, res.stdout, res.stderr)
                    if ok:
                        written = True
                    else:
                        log("WARN", f"{name} : ExifTool a échoué ({msg}).")
                        failed = True
            else:
                argfile = None
                try:
                    argfile = tags.write_argfile([*args, str(target.absolute())])
                except (OSError, ValueError) as exc:
                    log("WARN", f"{name} : métadonnées Takeout ignorées ({exc}).")
                    failed = True
                if argfile is not None:
                    try:
                        res = run(tags.write_command(exiftool, argfile))
                    finally:
                        try:
                            argfile.unlink(missing_ok=True)
                        except OSError as exc:
                            _log.debug("Fichier temporaire non supprimé (%s) : %s", argfile, exc)
                    ok, msg = tags.parse_write_result(res.returncode, res.stdout, res.stderr)
                    if ok:
                        written = True
                    else:
                        log("WARN", f"{name} : ExifTool a échoué ({msg}).")
                        failed = True
    elif tags.write_refusal(target) is not None:
        unavailable = True
        note = " ".join(plan.notes)
        log("WARN", f"{name} : métadonnées Takeout non inscriptibles"
                    + (f" ({note})." if note else " (format non modifiable)."))
    if plan.mtime is not None:
        try:
            ts = plan.mtime.timestamp()
            os.utime(target, (ts, ts))
        except (OSError, OverflowError, ValueError) as exc:
            _log.debug("Date non appliquée à %s : %s", target, exc)
    return InjectionOutcome(injection=injection, written=written, unavailable=unavailable,
                            missing_tool=missing_tool, failed=failed)


__all__ = [
    "DirIndex",
    "Injection",
    "InjectionOutcome",
    "Options",
    "Plan",
    "Sidecar",
    "TZ_UTC",
    "build_plan",
    "inject_sidecar",
    "load_sidecar",
    "prepare_injection",
]
