"""Application des suppressions d'Azimut Dedup : quarantaine, journal, annulation, rapport (sans Qt)."""
from __future__ import annotations

import csv
import hashlib
import hmac
import json
import os
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath

from azimut.core.csvutil import csv_safe, csv_unescape
from azimut.core.fsutil import atomic_write_text, move_no_replace, unique_path
from azimut.core.logs import get_logger
from azimut.core.paths import user_data_dir
from azimut.modules.dedup.engine import MAX_TOLERANCE, Hooks, full_digest, quick_digest
from azimut.modules.dedup.model import (
    ACTION_DELETE,
    KIND_EXACT,
    KIND_SIMILAR,
    FileItem,
    Group,
)

_log = get_logger("dedup.actions")

MODE_QUARANTINE = "quarantine"
MODE_TRASH = "trash"
MODE_DELETE = "delete"

JOURNAL_NAME = "journal.csv"
JOURNAL_META_NAME = "journal.meta.json"      # dossiers réellement analysés (confiance à la restauration)
JOURNAL_COLUMNS = ("chemin_original", "chemin_quarantaine", "cote", "taille", "empreinte", "chemin_relatif")
MAX_JOURNAL_BYTES = 64 * 1024 * 1024        # un journal de quarantaine tient largement en dessous
MAX_JOURNAL_ROWS = 200_000
MAX_JOURNAL_META_BYTES = 64 * 1024            # journal.meta.json : quelques centaines d'octets
JOURNAL_META_VERSION = 2                    # 2 = racines signées par une clé locale
JOURNAL_KEY_NAME = "dedup_journal.key"      # clé HMAC, dans les données utilisateur uniquement
REPORT_COLUMNS = ("groupe", "type", "cote", "chemin", "taille", "date", "dimensions", "empreinte", "action")
MTIME_TOLERANCE = 2.0   # secondes

# Emplacements dont un fichier est exécuté automatiquement à la session suivante (liste noire de dernier
# recours à la restauration : elle ne remplace pas le confinement par les racines analysées).
_SENSITIVE_DIRS = frozenset({
    "autostart", "startup", "launchagents", "launchdaemons", "startupitems",
    "systemd", "init.d", "profile.d", "cron.d", "cron.daily", "cron.hourly", "cron.weekly", "cron.monthly",
    "ld.so.conf.d", "sudoers.d", ".ssh",
})
_SENSITIVE_NAMES = frozenset({
    ".bashrc", ".bash_profile", ".bash_login", ".bash_logout", ".bash_aliases", ".profile",
    ".zshrc", ".zprofile", ".zlogin", ".zlogout", ".zshenv", ".login",
    ".xprofile", ".xsession", ".xsessionrc", ".gitconfig", "authorized_keys", "config.fish", "profile.ps1",
})


# ── Utilitaires ───────────────────────────────────────────────────────

def trash_available() -> bool:
    """True si `send2trash` est installé (le mode Corbeille est masqué sinon)."""
    try:
        import send2trash  # noqa: F401
    except ImportError:
        return False
    return True


def default_quarantine_parent(folder_a: Path) -> Path:
    """Emplacement par défaut de la quarantaine : le dossier parent de A."""
    return Path(folder_a).absolute().parent


def quarantine_dir_name(now: datetime | None = None) -> str:
    return "Quarantaine_" + (now or datetime.now()).strftime("%Y%m%d_%H%M%S")


def format_timestamp(value: float, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    """Date lisible ; vide si l'horodatage est hors limites (fichier d'archive, valeur absurde)."""
    try:
        return datetime.fromtimestamp(value).strftime(fmt)
    except (OSError, OverflowError, ValueError):
        return ""


def _clean_text(value: str) -> str:
    """Texte UTF-8 valide : un nom de fichier non décodable ne fait jamais échouer l'export."""
    if not any(0xD800 <= ord(char) <= 0xDFFF for char in value):
        return value
    out: list[str] = []
    for char in value:
        code = ord(char)
        if 0xD800 <= code <= 0xDFFF:
            out.append(bytes([code - 0xDC00]).decode("utf-8", "replace")
                       if 0xDC80 <= code <= 0xDCFF else "\ufffd")
        else:
            out.append(char)
    return "".join(out)


def _safe_relative(relative: str) -> Path | None:
    """Chemin relatif sûr (pas de racine, de lecteur ni de « .. ») ; None sinon."""
    if not relative or "\x00" in relative:
        return None
    if "\\" in relative or ":" in relative:
        return None                                  # séparateurs Windows ou flux NTFS déguisés
    candidate = PurePosixPath(relative)
    if candidate.is_absolute() or not candidate.parts:
        return None
    if any(part in ("", ".", "..") for part in candidate.parts):
        return None
    return Path(*candidate.parts)


def _restrict_windows_acl(qdir: Path) -> None:
    """Sous Windows, retire les droits hérités de la quarantaine et n'accorde que l'utilisateur courant."""
    if os.name != "nt":
        return
    user = os.environ.get("USERNAME")
    if not user:
        _log.debug("ACL de quarantaine non restreinte : utilisateur courant inconnu (%s)", qdir)
        return
    try:
        result = subprocess.run(
            ["icacls", str(qdir), "/inheritance:r", "/grant:r", f"{user}:(OI)(CI)F", "/Q"],
            check=False, capture_output=True, timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode != 0:
            _log.debug("ACL de quarantaine non restreinte (%s) : icacls code %s", qdir, result.returncode)
    except (OSError, subprocess.SubprocessError) as exc:
        _log.debug("ACL de quarantaine non restreinte (%s) : %s", qdir, exc)


def plan_deletions(groups: Iterable[Group]) -> list[tuple[Group, FileItem]]:
    """Fichiers qui seraient touchés : toutes les propositions de suppression, hors protégés.
    Un groupe peut être entièrement vide ; l'appelant doit alors demander une confirmation."""
    plan: list[tuple[Group, FileItem]] = []
    for g in groups:
        plan.extend((g, i) for i in g.to_delete() if not i.protected)
    return plan


# ── Application ───────────────────────────────────────────────────────

@dataclass
class ApplyOptions:
    mode: str = MODE_QUARANTINE
    quarantine_parent: Path | None = None   # le dossier Quarantaine_<horodatage> y est créé
    remove_empty_dirs: bool = False
    tolerance: int = MAX_TOLERANCE          # écart dHash maximal entre un supprimé et son gardien
    allow_keeperless: bool = False          # l'utilisateur a accepté un groupe sans fichier conservé


@dataclass
class ApplyReport:
    mode: str = MODE_QUARANTINE
    done: list[FileItem] = field(default_factory=list)      # fichiers retirés de leur place
    skipped: list[FileItem] = field(default_factory=list)   # ignorés par sécurité
    errors: int = 0
    freed: int = 0              # octets réellement supprimés du disque (mode définitif uniquement)
    quarantined: int = 0        # octets déplacés en quarantaine ou à la corbeille : pas encore libérés
    removed_dirs: int = 0
    quarantine_dir: Path | None = None
    journal: Path | None = None
    cancelled: bool = False

    @property
    def moved(self) -> int:
        return len(self.done)


def _regular_stat(path: Path) -> os.stat_result | None:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return st if stat.S_ISREG(st.st_mode) else None


def _open_regular(path: Path, limit: int) -> int:
    """Descripteur d'un fichier régulier, sans suivre de lien et sans bloquer sur un tube.

    Le journal et ses métadonnées viennent d'un dossier reçu : un FIFO (taille 0 pour `stat`) ou un
    lien vers `/dev/zero` ne doit ni figer le fil appelant ni faire lire un flux sans fin.
    """
    # O_BINARY explicite : sous Windows, os.open ouvre sinon en mode texte et
    # os.read s'arrête sur un octet 0x1A ou convertit les fins de ligne (clé et
    # journal lus de travers).
    flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
             | getattr(os, "O_BINARY", 0))
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"n'est pas un fichier régulier : {path}")
        if st.st_size > limit:
            raise OSError(f"trop volumineux : {path}")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _journal_key() -> bytes | None:
    """Clé locale qui authentifie les racines d'un journal de quarantaine.

    Le journal et ``journal.meta.json`` vivent dans le même dossier : un dossier reçu (archive,
    clé USB, partage) peut fournir les deux. La clé, elle, reste dans les données utilisateur :
    les racines annoncées ne sont crues que si la signature HMAC correspond. Un dossier déplacé
    sur la même machine reste donc vérifiable ; un dossier venu d'ailleurs demande confirmation.
    """
    path = user_data_dir() / JOURNAL_KEY_NAME
    try:
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                         0o600)
        except FileExistsError:
            _log.debug("Clé du journal déjà créée : %s", path)
        else:
            try:
                os.write(fd, os.urandom(32))
                os.fsync(fd)
            finally:
                os.close(fd)
        fd = _open_regular(path, 64)
        try:
            key = os.read(fd, 64)
        finally:
            os.close(fd)
    except OSError as exc:
        _log.debug("Clé du journal de quarantaine indisponible : %s", exc)
        return None
    return key[:32] if len(key) >= 32 else None


def _meta_signature(key: bytes, roots: Iterable[str]) -> str:
    """Signature stable des racines (même liste, même ordre, même encodage)."""
    payload = json.dumps(sorted(roots), ensure_ascii=False,
                         separators=(",", ":")).encode("utf-8", "surrogatepass")
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


def _write_journal_meta(qdir: Path, items: Iterable[FileItem]) -> None:
    """Enregistre les dossiers analysés à côté du journal (base du confinement à la restauration)."""
    resolved: dict[str, str] = {}
    for it in items:
        root = str(it.root)
        if root not in resolved:
            resolved[root] = str(Path(it.root).resolve())   # une résolution par racine, pas par fichier
    roots = sorted(set(resolved.values()))
    meta: dict = {"version": JOURNAL_META_VERSION, "roots": roots}
    key = _journal_key()
    if key is not None:
        meta["signature"] = _meta_signature(key, roots)
    try:
        atomic_write_text(qdir / JOURNAL_META_NAME, json.dumps(meta, indent=2))
    except OSError as exc:
        _log.debug("Métadonnées du journal non écrites : %s", exc)


def _journal_roots(journal: Path) -> list[Path] | None:
    """Racines analysées authentiques, ou None si le journal n'est pas vérifiable.

    Le fichier de métadonnées est une entrée non fiable au même titre que le journal : il n'est
    accepté que si sa signature correspond à la clé locale. Un journal d'une autre machine, ou
    fabriqué pour élargir les destinations, retourne None : l'appelant demande alors une
    confirmation explicite (``allow_foreign``).
    """
    path = journal.parent / JOURNAL_META_NAME
    try:
        fd = _open_regular(path, MAX_JOURNAL_META_BYTES)
        try:
            raw = os.read(fd, MAX_JOURNAL_META_BYTES + 1)
        finally:
            os.close(fd)
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or data.get("version") != JOURNAL_META_VERSION:
        return None
    roots = data.get("roots")
    signature = data.get("signature")
    if not isinstance(roots, list) or not isinstance(signature, str):
        return None
    values = [value for value in roots if isinstance(value, str) and value]
    if len(values) != len(roots) or not values:
        return None
    key = _journal_key()
    if key is None or not hmac.compare_digest(_meta_signature(key, values), signature):
        return None
    found: list[Path] = []
    for value in values:
        try:
            found.append(Path(value).resolve())
        except (OSError, RuntimeError, ValueError):
            continue
    return found or None


def journal_is_trusted(journal: Path) -> bool:
    """Vrai si les métadonnées de ce journal sont authentiques sur cette machine."""
    return _journal_roots(Path(journal)) is not None


def journal_roots(journal: Path) -> list[Path] | None:
    """Racines analysées authentiques d'un journal, ou None s'il n'est pas vérifiable."""
    return _journal_roots(Path(journal))


def _is_sensitive_target(path: Path) -> bool:
    """Vrai si le chemin mène à un emplacement d'exécution automatique ou à un fichier de démarrage."""
    lowered = [part.lower() for part in Path(path).parts]
    parts = set(lowered)
    if parts & _SENSITIVE_DIRS or Path(path).name.lower() in _SENSITIVE_NAMES:
        return True
    # Configuration Fish : ~/.config/fish/config.fish est exécuté à l'ouverture du shell.
    return any(lowered[index] == ".config" and lowered[index + 1] == "fish"
               for index in range(len(lowered) - 1))


def _undo_refusal_reason(stored: Path, dest: Path, quarantine_root: Path, roots: list[Path] | None,
                         expected_size: int | None = None, expected_digest: str | None = None,
                         cancel: Callable[[], bool] | None = None) -> str | None:
    """Pourquoi refuser cette ligne de journal (None si la restauration est acceptable).

    Le journal est une entrée non fiable : la source doit être un fichier régulier **dans** le dossier de
    quarantaine du journal, et la destination doit rester dans un dossier réellement analysé.
    L'empreinte n'est vérifiée qu'après le confinement : un chemin hors quarantaine n'est jamais lu.
    """
    try:
        st = os.lstat(stored)
    except OSError:
        st = None
    except ValueError:
        return "chemin invalide"
    if st is not None:
        if stat.S_ISLNK(st.st_mode):
            return "lien symbolique"
        if not stat.S_ISREG(st.st_mode):
            return "source qui n'est pas un fichier"
        if expected_size is not None and st.st_size != expected_size:
            return "taille différente de celle du journal"
    try:
        inside = Path(stored).resolve().is_relative_to(quarantine_root)
    except (OSError, RuntimeError, ValueError):
        inside = False
    if not inside:
        return "source hors du dossier de quarantaine"
    try:
        dest = Path(dest).resolve()
    except (OSError, RuntimeError, ValueError):
        return "destination non résolvable"
    if roots is not None and not any(dest.is_relative_to(root) for root in roots):
        return "destination hors des dossiers analysés"
    if _is_sensitive_target(dest):
        return "destination dans un emplacement d'exécution automatique"
    if expected_digest and st is not None:
        if cancel is not None and cancel():
            return "vérification annulée"
        try:
            current = full_digest(stored, cancel) if cancel is not None else full_digest(stored)
        except OSError:
            return "fichier illisible en quarantaine"
        if current is None:
            return "vérification annulée"
        if current != expected_digest:
            return "contenu modifié en quarantaine"
    return None


def _digest_matches(path: Path, size: int, digest: str, full: bool,
                    cancel: Callable[[], bool] | None) -> bool | None:
    """Contenu actuel conforme à l'empreinte enregistrée ; None si la vérification est annulée."""
    if full:
        current = full_digest(path, cancel) if cancel is not None else full_digest(path)
        if current is None:
            return None
        return current == digest
    quick, _is_full = quick_digest(path, size)
    return quick == digest


def check_item(group: Group, item: FileItem, tolerance: int = MAX_TOLERANCE, *,
               verify_content: bool = False, cancel: Callable[[], bool] | None = None,
               allow_keeperless: bool = False) -> str | None:
    """Raison de ne pas toucher `item` (None si tout est en ordre).

    `verify_content` revérifie le contenu de l'exemplaire à supprimer et de son gardien avant chaque
    suppression : indispensable en suppression définitive, où une réécriture à taille et date identiques
    ferait perdre le seul exemplaire d'origine ou une modification récente. Les fichiers illisibles ou
    annulés sont écartés. `allow_keeperless` autorise un groupe dont tous les fichiers sont supprimés.
    """
    if item.protected:
        return "dossier protégé"
    st = _regular_stat(item.path)
    if st is None:
        return "fichier introuvable"
    if st.st_size != item.size or abs(st.st_mtime - item.mtime) > MTIME_TOLERANCE:
        return "modifié depuis l'analyse"
    if verify_content and item.digest:
        try:
            matches = _digest_matches(item.path, st.st_size, item.digest, item.digest_full, cancel)
        except OSError:
            return "fichier illisible"
        if matches is None:
            return "vérification annulée"
        if not matches:
            return "contenu modifié depuis l'analyse"
    for kept in group.kept():
        if kept is item or kept.path == item.path:
            continue
        kst = _regular_stat(kept.path)
        if kst is None or kst.st_size != kept.size or abs(kst.st_mtime - kept.mtime) > MTIME_TOLERANCE:
            continue                              # exemplaire disparu ou réécrit depuis l'analyse : plus fiable
        if group.kind == KIND_EXACT and kst.st_size != item.size:
            continue
        if (group.kind == KIND_SIMILAR and item.similar_hash is not None
                and kept.similar_hash is not None
                and (item.similar_hash ^ kept.similar_hash).bit_count() > tolerance):
            continue
        if verify_content and kept.digest:
            try:
                matches = _digest_matches(kept.path, kst.st_size, kept.digest, kept.digest_full, cancel)
            except OSError:
                matches = False
            if matches is not True:
                continue                          # contenu réécrit (même taille et date) : plus fiable
        return None
    return None if allow_keeperless else "aucun exemplaire conservé valide"


def _fsync(fh) -> None:
    fh.flush()
    try:
        os.fsync(fh.fileno())
    except OSError as exc:
        _log.debug("fsync du journal ignoré : %s", exc)


def _remove_empty_dirs(parents: Iterable[Path], roots: Iterable[Path]) -> int:
    """Supprime uniquement les dossiers vidés par l'opération (parents des fichiers retirés).

    Un dossier vide qui existait avant l'opération, hors du chemin d'un fichier supprimé, est conservé.
    """
    root_list = [Path(r) for r in roots]
    candidates: set[Path] = set()
    for parent in parents:
        parent = Path(parent)
        root = max((r for r in root_list if parent.is_relative_to(r)), key=lambda p: len(p.parts), default=None)
        if root is None:
            continue
        directory = parent
        while directory != root and directory != directory.parent:
            candidates.add(directory)
            directory = directory.parent
    removed = 0
    for directory in sorted(candidates, key=lambda p: len(p.parts), reverse=True):
        try:
            if directory.is_dir() and not directory.is_symlink():
                os.rmdir(directory)
                removed += 1
        except OSError as exc:
            _log.debug("Dossier non supprimé (%s) : %s", directory, exc)   # non vide : on laisse
    return removed


def apply_groups(groups: Iterable[Group], options: ApplyOptions, hooks: Hooks | None = None) -> ApplyReport:
    """Retire les fichiers « Supprimer » selon le mode. Chaque fichier est revérifié juste avant.
    Un groupe sans exemplaire gardé est ignoré sauf si `options.allow_keeperless` est demandé.
    Annulation : arrêt entre deux fichiers (`report.cancelled`), rien d'autre n'est touché."""
    hooks = hooks or Hooks()
    report = ApplyReport(mode=options.mode)
    if options.mode not in (MODE_QUARANTINE, MODE_TRASH, MODE_DELETE):
        raise ValueError(f"Mode inconnu : {options.mode}")
    if options.mode == MODE_TRASH and not trash_available():
        raise RuntimeError("Le mode Corbeille nécessite le module send2trash.")

    todo: list[tuple[Group, FileItem]] = []
    for g in groups:
        pending = [i for i in g.items if i.action == ACTION_DELETE]
        if pending and not g.kept() and not options.allow_keeperless:
            hooks.log("ERR", f"Groupe {g.id} sans exemplaire gardé : {len(pending)} fichier(s) ignoré(s).")
            report.skipped.extend(pending)
            continue
        todo.extend((g, i) for i in pending)
    total = len(todo)
    if total == 0:
        hooks.log("INFO", "Aucun fichier à traiter.")
        return report

    fh = None
    writer = None
    qdir: Path | None = None
    moved_from: list[Path] = []
    if options.mode == MODE_QUARANTINE:
        if options.quarantine_parent is None:
            raise ValueError("Dossier de quarantaine non défini.")
        qdir = unique_path(Path(options.quarantine_parent) / quarantine_dir_name())
        # Quarantaine privée : elle contient les fichiers personnels retirés du lot. Un mode
        # 0755 laisserait un autre compte local les lire si le dossier parent est partagé.
        qdir.mkdir(parents=True, exist_ok=False, mode=0o700)
        if os.name == "posix":
            os.chmod(qdir, 0o700)
        _restrict_windows_acl(qdir)
        report.quarantine_dir = qdir
        report.journal = qdir / JOURNAL_NAME
        _write_journal_meta(qdir, [item for _group, item in todo])
        fh = open(report.journal, "w", newline="", encoding="utf-8", errors="surrogatepass")
        writer = csv.writer(fh)
        writer.writerow(JOURNAL_COLUMNS)
        _fsync(fh)
        hooks.log("INFO", f"Quarantaine : {qdir}")

    try:
        for n, (group, item) in enumerate(todo, start=1):
            if hooks.cancel():
                report.cancelled = True
                hooks.log("WARN", "Application annulée : les fichiers restants n'ont pas été touchés.")
                break
            # L'autorisation « groupe sans exemplaire gardé » ne vaut que pour le groupe
            # concerné : l'accorder à tout le lot laisserait supprimer la dernière copie
            # d'un autre groupe dont le gardien a disparu depuis l'analyse.
            reason = check_item(group, item, options.tolerance,
                                verify_content=options.mode == MODE_DELETE,
                                cancel=hooks.cancel,
                                allow_keeperless=options.allow_keeperless and not group.kept())
            if reason:
                report.skipped.append(item)
                hooks.log("WARN", f"Ignoré ({reason}) : {item.path}")
            else:
                try:
                    if options.mode == MODE_QUARANTINE:
                        if qdir is None or writer is None or fh is None:
                            raise RuntimeError("Quarantaine non initialisée : fichier non déplacé.")
                        digest = ""
                        try:
                            computed = full_digest(item.path, hooks.cancel)
                        except OSError as exc:
                            hooks.log("WARN", f"Empreinte illisible, journal sans empreinte : {item.path} ({exc})")
                            computed = None
                        if computed is None:
                            if hooks.cancel():
                                report.cancelled = True
                                hooks.log("WARN", "Application annulée : les fichiers restants n'ont pas été touchés.")
                                break
                            hooks.log("WARN", f"Empreinte indisponible, journal sans empreinte : {item.path}")
                        else:
                            digest = computed
                        side = item.side if item.side in ("A", "B") else "A"
                        dest = unique_path(qdir / side / item.relative_path)
                        try:
                            relative = dest.relative_to(qdir).as_posix()
                        except ValueError:
                            dest = unique_path(qdir / side / item.name)
                            relative = dest.relative_to(qdir).as_posix()
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        writer.writerow([csv_safe(str(item.path)), csv_safe(str(dest)), side,
                                         item.size, digest, csv_safe(relative)])
                        _fsync(fh)   # le journal est sur disque AVANT le déplacement
                        try:
                            move_no_replace(item.path, dest)
                        except FileExistsError:
                            raise
                        except OSError:
                            # Système sans liens physiques ou changement de volume : repli vérifié.
                            if os.path.lexists(dest):
                                raise FileExistsError(f"« {dest} » existe déjà.") from None
                            shutil.move(str(item.path), str(dest))
                    elif options.mode == MODE_TRASH:
                        from send2trash import send2trash
                        send2trash(str(item.path))
                    else:
                        os.remove(item.path)
                    report.done.append(item)
                    moved_from.append(item.path.parent)
                    if options.mode == MODE_DELETE:
                        report.freed += item.size
                    else:
                        report.quarantined += item.size
                except Exception as exc:  # noqa: BLE001 - un échec n'arrête pas le lot
                    report.errors += 1
                    hooks.log("ERR", f"Échec sur {item.path} : {exc}")
            hooks.progress(n, total, item.path.name)
    finally:
        if fh is not None:
            fh.close()

    if options.remove_empty_dirs and report.done:
        report.removed_dirs = _remove_empty_dirs(
            moved_from, {Path(it.root) for _group, it in todo})
    hooks.log("OK" if not report.errors else "WARN",
              f"{report.moved} fichier(s) traité(s), {len(report.skipped)} ignoré(s), {report.errors} erreur(s).")
    return report


# ── Annulation d'une application ──────────────────────────────────────

@dataclass
class UndoReport:
    restored: int = 0
    skipped: int = 0
    errors: int = 0
    cancelled: bool = False


def _locate_in_quarantine(stored: str, journal: Path, relative: str | None = None,
                          side: str | None = None) -> Path:
    """Chemin de quarantaine ; dossier déplacé, copié ou renommé : on le retrouve près du journal."""
    qdir = journal.parent
    rel = _safe_relative(relative) if relative else None
    if rel is not None:
        candidate = qdir / rel
        if os.path.lexists(candidate):
            return candidate
    path = Path(stored)
    if stored and os.path.lexists(path):
        return path
    parts = path.parts
    name = qdir.name
    if name in parts:
        idx = len(parts) - 1 - parts[::-1].index(name)
        moved = qdir.joinpath(*parts[idx + 1:])
        if os.path.lexists(moved):
            return moved
    for idx, part in enumerate(parts):
        if part.startswith("Quarantaine_"):
            moved = qdir.joinpath(*parts[idx + 1:])
            if os.path.lexists(moved):
                return moved
    if side in ("A", "B"):
        for idx in range(len(parts) - 1, 0, -1):
            if parts[idx] == side:
                moved = qdir.joinpath(*parts[idx:])
                if os.path.lexists(moved):
                    return moved
    if rel is not None:
        return qdir / rel
    return path


def _row_text(row: dict, key: str) -> str | None:
    """Valeur texte exploitable d'une colonne de journal, ou None (absente, vide, octet nul)."""
    value = row.get(key)
    if not isinstance(value, str) or not value or "\x00" in value:
        return None
    return csv_unescape(value)


def undo_journal(journal: Path, hooks: Hooks | None = None, *, roots: Iterable[Path] | None = None,
                 allow_foreign: bool = False) -> UndoReport:
    """Remet chaque fichier du journal à sa place. Ne remplace jamais un fichier existant.

    Un journal peut venir d'une archive décompressée : il est traité comme une **entrée non fiable**. La source
    est confinée au dossier de quarantaine du journal ; la destination doit être sous l'une des racines
    analysées, enregistrées et **signées** à la création du journal (`journal.meta.json`). Un journal dont les
    métadonnées ne sont pas authentiques (`allow_foreign=False`) est refusé : l'appelant peut demander une
    confirmation explicite puis passer `allow_foreign=True`.
    """
    hooks = hooks or Hooks()
    journal = Path(journal)
    try:
        fd = _open_regular(journal, MAX_JOURNAL_BYTES)
    except OSError as exc:
        raise ValueError(f"Journal illisible : {exc}") from exc
    try:
        fh = os.fdopen(fd, newline="", encoding="utf-8-sig", errors="surrogatepass")
    except BaseException:
        os.close(fd)
        raise
    with fh:
        try:
            reader = csv.DictReader(fh)
            if not reader.fieldnames or not {"chemin_original", "chemin_quarantaine"} <= set(reader.fieldnames):
                raise ValueError("Journal invalide : colonnes attendues absentes.")
            rows: list[dict] = []
            for row in reader:
                rows.append(row)
                if len(rows) > MAX_JOURNAL_ROWS:
                    raise ValueError("Journal trop long : restauration refusée.")
        except ValueError:
            raise
        except (UnicodeError, csv.Error) as exc:
            raise ValueError(f"Journal illisible : {exc}") from exc
    report = UndoReport()
    total = len(rows)
    try:
        quarantine_root = journal.parent.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"Journal illisible : {exc}") from exc
    allowed: list[Path] | None
    if roots is not None:
        allowed = []
        for root in roots:
            try:
                allowed.append(Path(root).resolve())
            except (OSError, RuntimeError):
                continue
    else:
        allowed = _journal_roots(journal)
    touched: set[Path] = set()
    if allowed is None and not allow_foreign:
        hooks.log("ERR", "Journal sans liste de dossiers d'origine : restauration refusée par sécurité "
                          "(journal importé ou antérieur à cette version).")
        report.skipped = total
        return report
    for n, row in enumerate(rows, start=1):
        if hooks.cancel():
            report.cancelled = True
            hooks.log("WARN", "Annulation interrompue.")
            break
        label = f"Ligne {n}"
        try:
            original_text = _row_text(row, "chemin_original")
            stored_text = _row_text(row, "chemin_quarantaine")
            if original_text is None or stored_text is None:
                report.skipped += 1
                hooks.log("ERR", f"Ligne {n} ignorée : chemin manquant ou invalide.")
            else:
                original = Path(original_text)
                dest = Path(os.path.abspath(str(original)))
                label = dest.name or label
                relative_raw = row.get("chemin_relatif")
                relative = (csv_unescape(relative_raw) if isinstance(relative_raw, str)
                            and "\x00" not in relative_raw else None)
                side_raw = row.get("cote")
                side = side_raw if isinstance(side_raw, str) and side_raw in ("A", "B") else None
                stored = _locate_in_quarantine(stored_text, journal, relative, side)
                raw_size = row.get("taille")
                expected_size: int | None = None
                if isinstance(raw_size, str) and raw_size.strip():
                    try:
                        parsed = int(raw_size.strip())
                    except ValueError:
                        parsed = None
                    if parsed is not None and parsed >= 0:
                        expected_size = parsed
                raw_digest = row.get("empreinte")
                expected_digest: str | None = None
                if isinstance(raw_digest, str):
                    stripped = raw_digest.strip()
                    if stripped and "\x00" not in stripped:
                        expected_digest = stripped
                reason = _undo_refusal_reason(stored, dest, quarantine_root, allowed,
                                              expected_size, expected_digest, hooks.cancel)
                if reason:
                    if hooks.cancel():
                        report.cancelled = True
                        hooks.log("WARN", "Annulation interrompue.")
                        break
                    report.skipped += 1
                    hooks.log("ERR", f"Refusé ({reason}) : {dest}")
                elif not os.path.lexists(stored):
                    report.skipped += 1
                    if os.path.lexists(dest):
                        hooks.log("INFO", f"Déjà en place : {dest}")
                    else:
                        hooks.log("WARN", f"Introuvable en quarantaine : {stored}")
                elif os.path.lexists(dest):
                    report.errors += 1
                    hooks.log("ERR", f"Existe déjà, non remplacé : {dest}")
                else:
                    try:
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        try:
                            move_no_replace(stored, dest)
                        except FileExistsError:
                            raise
                        except OSError:
                            if os.path.lexists(dest):
                                raise FileExistsError(f"« {dest} » existe déjà.") from None
                            shutil.move(str(stored), str(dest))
                        report.restored += 1
                        touched.add(Path(stored).parent)
                    except OSError as exc:
                        report.errors += 1
                        hooks.log("ERR", f"Échec de la restauration de {dest} : {exc}")
        except Exception as exc:  # noqa: BLE001 - une ligne tordue n'arrête jamais la restauration
            report.errors += 1
            hooks.log("ERR", f"Ligne {n} ignorée : {exc}")
        hooks.progress(n, total, label)

    # Nettoie seulement les dossiers vidés par cette restauration (le journal reste). Balayer tout
    # le dossier du journal supprimait aussi des dossiers vides sans rapport, quand le journal avait
    # été copié dans un dossier existant.
    for base in sorted(touched, key=lambda p: len(p.parts), reverse=True):
        current = base
        while current != journal.parent and current.is_relative_to(journal.parent):
            try:
                os.rmdir(current)
            except OSError as exc:
                _log.debug("Sous-dossier de quarantaine non supprimé (%s) : %s", current, exc)
                break
            current = current.parent
    hooks.log("OK" if not report.errors else "WARN",
              f"{report.restored} fichier(s) restauré(s), {report.skipped} ignoré(s), {report.errors} erreur(s).")
    return report


# ── Rapport CSV ───────────────────────────────────────────────────────

def export_report(groups: Iterable[Group], path: Path) -> int:
    """Écrit le rapport complet en flux (UTF-8 avec BOM, lisible par Excel). Renvoie le nombre de lignes.

    Le fichier est écrit dans un temporaire voisin puis publié atomiquement : un échec (disque
    plein, nom non encodable) ne laisse jamais un rapport à moitié écrit.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=target.name + ".", suffix=".tmp")
    rows = 0
    try:
        try:
            fh = os.fdopen(fd, "w", newline="", encoding="utf-8-sig")
        except BaseException:
            os.close(fd)
            raise
        with fh:
            writer = csv.writer(fh)
            writer.writerow(REPORT_COLUMNS)
            for g in groups:
                for i in g.items:
                    writer.writerow([g.id, g.kind, i.side, csv_safe(_clean_text(str(i.path))), i.size,
                                     format_timestamp(i.mtime), _clean_text(i.dimensions_text),
                                     i.digest, i.action])
                    rows += 1
            fh.flush()
            os.fsync(fh.fileno())
        try:                       # export choisi par l'utilisateur : droits d'un fichier ordinaire
            os.chmod(tmp_name, 0o644)
        except OSError as exc:
            _log.debug("Droits du rapport exporté non modifiés (%s) : %s", tmp_name, exc)
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError as exc:
            _log.debug("Fichier temporaire non supprimé (%s) : %s", tmp_name, exc)
        raise
    return rows
