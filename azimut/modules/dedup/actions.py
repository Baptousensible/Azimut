"""Application des suppressions d'Azimut Dedup : quarantaine, journal, annulation, rapport (sans Qt)."""
from __future__ import annotations

import csv
import errno
import hashlib
import hmac
import io
import json
import os
import stat
import subprocess
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath

from azimut.core import native
from azimut.core.csvutil import csv_safe, csv_unescape
from azimut.core.fsutil import (
    MoveCancelled,
    atomic_write_text,
    deferred_dir_sync,
    document_lock,
    folder_lock,
    move_no_replace,
    open_regular_fd,
    unique_path,
)
from azimut.core.logs import get_logger
from azimut.core.paths import user_data_dir
from azimut.core.system_tools import find_system_tool
from azimut.modules.dedup.engine import MAX_TOLERANCE, Hooks, full_digest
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
JOURNAL_COLUMNS = ("chemin_original", "chemin_quarantaine", "cote", "taille", "empreinte", "chemin_relatif",
                   "signature")
MAX_JOURNAL_BYTES = 64 * 1024 * 1024        # un journal de quarantaine tient largement en dessous
MAX_JOURNAL_ROWS = 200_000
MAX_JOURNAL_META_BYTES = 64 * 1024            # journal.meta.json : quelques centaines d'octets
MAX_JOURNAL_FIELDS = 1024                   # virgules tolérées sur une ligne physique (noms avec virgules)
MAX_JOURNAL_LINE_CHARS = 64 * 1024          # caractères d'une ligne logique, bornés avant csv
JOURNAL_META_VERSION = 3                    # 3 = racines, identifiant et lignes signés par une clé locale
JOURNAL_KEY_NAME = "dedup_journal.key"      # clé HMAC, dans les données utilisateur uniquement
REPORT_COLUMNS = ("groupe", "type", "cote", "chemin", "taille", "date", "dimensions", "empreinte", "action")
MTIME_TOLERANCE = 2.0   # secondes
QUARANTINE_PREHASH_FILES = 32
QUARANTINE_PREHASH_BYTES = 64 * 1024 * 1024
_DEFAULT_FULL_DIGEST = full_digest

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
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        out: list[str] = []
        for char in value:
            code = ord(char)
            if 0xD800 <= code <= 0xDFFF:
                out.append(bytes([code - 0xDC00]).decode("utf-8", "replace")
                           if 0xDC80 <= code <= 0xDCFF else "\ufffd")
            else:
                out.append(char)
        return "".join(out)
    return value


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
    icacls = find_system_tool("icacls")
    if icacls is None:
        _log.debug("ACL de quarantaine non restreinte : icacls introuvable (%s)", qdir)
        return
    try:
        result = subprocess.run(
            [icacls, str(qdir), "/inheritance:r", "/grant:r", f"{user}:(OI)(CI)F", "/Q"],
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
    quarantine_dirs: list[Path] = field(default_factory=list)   # un dossier par journal (lot très long)
    journals: list[Path] = field(default_factory=list)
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
    """Descripteur d'un fichier régulier borné, sans lien suivi ni blocage sur un tube."""
    return open_regular_fd(path, max_bytes=limit)


def _read_journal_key(path: Path) -> bytes | None:
    try:
        fd = _open_regular(path, 64)
        try:
            key = os.read(fd, 64)
        finally:
            os.close(fd)
    except OSError:
        return None
    return key[:32] if len(key) >= 32 else None


def _journal_key() -> bytes | None:
    """Clé locale qui authentifie les journaux de quarantaine.

    Le journal et ``journal.meta.json`` vivent dans le même dossier : un dossier reçu (archive,
    clé USB, partage) peut fournir les deux. La clé, elle, reste dans les données utilisateur :
    les racines annoncées et les lignes ne sont crues que si la signature HMAC correspond.
    Une clé absente ou tronquée (disque plein, arrêt brutal) est recréée par publication atomique.
    """
    path = user_data_dir() / JOURNAL_KEY_NAME
    with document_lock(path):
        key = _read_journal_key(path)
        if key is not None:
            return key
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            st = None                          # clé absente : à créer
        except OSError as exc:
            _log.debug("Clé du journal inaccessible (%s) : %s", path, exc)
            return None
        if st is not None:
            if not stat.S_ISREG(st.st_mode) or st.st_size >= 32:
                # Lecture impossible alors que le fichier semble valide : ne jamais le détruire
                # sur une erreur transitoire (droits, verrou, E/S).
                _log.debug("Clé du journal illisible ou invalide, non remplacée : %s", path)
                return None
            try:
                os.unlink(path)            # clé vide ou tronquée : remplacée sous verrou
            except OSError as exc:
                _log.debug("Ancienne clé non supprimée (%s) : %s", path, exc)
                return None
        tmp: Path | None = None
        try:
            fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
            tmp = Path(tmp_name)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fd = -1
                    fh.write(os.urandom(32))
                    fh.flush()
                    os.fsync(fh.fileno())
            except BaseException:
                if fd >= 0:
                    os.close(fd)
                raise
            if os.name == "posix":
                os.chmod(tmp, 0o600)
            try:
                move_no_replace(tmp, path)
                tmp = None
            except FileExistsError:
                _log.debug("Clé créée par un autre processus : %s", path)
        except OSError as exc:
            _log.debug("Clé du journal de quarantaine indisponible : %s", exc)
            return None
        finally:
            if tmp is not None:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError as exc:
                    _log.debug("Temporaire de clé non supprimé (%s) : %s", tmp, exc)
        key = _read_journal_key(path)
        if key is None:
            _log.debug("Clé du journal de quarantaine invalide : %s", path)
        return key


def _meta_signature(key: bytes, roots: Iterable[str], journal_id: str) -> str:
    """Signature stable des racines, de leur ordre et de l'identifiant du journal."""
    payload = json.dumps({"journal_id": journal_id, "roots": sorted(roots)}, ensure_ascii=False,
                         sort_keys=True, separators=(",", ":")).encode("utf-8", "surrogatepass")
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


def _row_signature(key: bytes, journal_id: str, values: Iterable[str]) -> str:
    """Signature d'une ligne du journal, liée à l'identifiant signé du journal."""
    payload = json.dumps([journal_id, list(values)], ensure_ascii=False,
                         separators=(",", ":")).encode("utf-8", "surrogatepass")
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


def _write_journal_meta(qdir: Path, items: Iterable[FileItem], journal_id: str | None = None) -> str:
    """Enregistre les dossiers analysés et l'identifiant du journal (base du confinement)."""
    resolved: dict[str, str] = {}
    for it in items:
        root = str(it.root)
        if root not in resolved:
            resolved[root] = str(Path(it.root).resolve())   # une résolution par racine, pas par fichier
    roots = sorted(set(resolved.values()))
    journal_id = journal_id or os.urandom(16).hex()
    meta: dict = {"version": JOURNAL_META_VERSION, "roots": roots, "journal_id": journal_id}
    key = _journal_key()
    if key is not None:
        meta["signature"] = _meta_signature(key, roots, journal_id)
    try:
        atomic_write_text(qdir / JOURNAL_META_NAME, json.dumps(meta, indent=2))
    except OSError as exc:
        _log.debug("Métadonnées du journal non écrites : %s", exc)
    return journal_id


def _journal_meta(journal: Path, key: bytes | None = None) -> tuple[list[Path], str] | None:
    """Racines analysées et identifiant du journal, ou None si les métadonnées ne sont pas vérifiables.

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
    journal_id = data.get("journal_id")
    if (not isinstance(roots, list) or not isinstance(signature, str)
            or not isinstance(journal_id, str) or not journal_id):
        return None
    values = [value for value in roots if isinstance(value, str) and value]
    if len(values) != len(roots) or not values:
        return None
    entry_key = _journal_key() if key is None else key
    if entry_key is None or not hmac.compare_digest(
            _meta_signature(entry_key, values, journal_id), signature):
        return None
    found: list[Path] = []
    for value in values:
        try:
            found.append(Path(value).resolve())
        except (OSError, RuntimeError, ValueError):
            continue
    return (found, journal_id) if found else None


def _journal_roots(journal: Path) -> list[Path] | None:
    """Racines analysées authentiques, ou None si le journal n'est pas vérifiable."""
    meta = _journal_meta(journal)
    return meta[0] if meta is not None else None


def journal_is_trusted(journal: Path) -> bool:
    """Vrai si les métadonnées et toutes les lignes de ce journal sont authentiques.

    Un ``journal.meta.json`` recopié à côté d'un autre journal.csv ne suffit donc pas :
    chaque ligne doit porter la signature HMAC de l'identifiant signé dans les métadonnées.
    """
    path = Path(journal)
    key = _journal_key()
    if key is None:
        return False
    meta = _journal_meta(path, key)
    if meta is None:
        return False
    _roots, journal_id = meta
    try:
        rows = _read_journal_rows(path)
    except ValueError:
        return False
    return bool(rows) and all(_row_signature_valid(row, journal_id, key) for row in rows)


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


def _is_unc(path: Path | str) -> bool:
    """Chemin UNC ou lecteur réseau, à ne jamais sonder sans confinement préalable."""
    text = os.fspath(path)
    return text.startswith(("\\\\", "//"))


def _undo_refusal_reason(stored: Path | None, dest: Path, quarantine_root: Path, roots: list[Path] | None,
                         expected_size: int | None = None, expected_digest: str | None = None,
                         cancel: Callable[[], bool] | None = None,
                         quarantine_dir: Path | None = None) -> str | None:
    """Pourquoi refuser cette ligne de journal (None si la restauration est acceptable).

    Le journal est une entrée non fiable : la source doit être un fichier régulier **dans** le dossier de
    quarantaine du journal, et la destination doit rester dans un dossier réellement analysé.
    Aucun chemin hors de la quarantaine n'est sondé ; une destination réseau hors racines est refusée
    avant toute résolution. L'empreinte n'est vérifiée qu'après le confinement.
    """
    if stored is None:
        return "source hors du dossier de quarantaine"
    if not Path(dest).is_absolute():
        return "destination non absolue"
    try:
        stored_abs = Path(os.path.abspath(str(stored)))
        lexical_root = Path(os.path.abspath(str(quarantine_dir if quarantine_dir is not None
                                                  else quarantine_root)))
        if not stored_abs.is_relative_to(lexical_root):
            return "source hors du dossier de quarantaine"
    except (OSError, ValueError):
        return "chemin invalide"
    try:
        st = os.lstat(stored_abs)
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
        inside = stored_abs.resolve().is_relative_to(quarantine_root)
    except (OSError, RuntimeError, ValueError):
        inside = False
    if not inside:
        return "source hors du dossier de quarantaine"
    try:
        dest_abs = Path(os.path.abspath(str(dest)))
    except (OSError, ValueError):
        return "destination non résolvable"
    # Refuse une destination réseau qui n'est pas explicitement sous une racine autorisée
    # avant de la résoudre : resolve() contacterait le serveur (fuite d'identifiants Windows).
    if _is_unc(dest_abs) and (roots is None
                              or not any(dest_abs.is_relative_to(root) for root in roots)):
        return "destination hors des dossiers analysés"
    try:
        dest = dest_abs.resolve()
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
            current = full_digest(stored_abs, cancel) if cancel is not None else full_digest(stored_abs)
        except OSError:
            return "fichier illisible en quarantaine"
        if current is None:
            return "vérification annulée"
        if current != expected_digest:
            return "contenu modifié en quarantaine"
    return None


def _digest_matches(path: Path, digest: str,
                    cancel: Callable[[], bool] | None) -> bool | None:
    """Contenu actuel conforme à l'empreinte complète ; None si la vérification est annulée."""
    current = full_digest(path, cancel) if cancel is not None else full_digest(path)
    if current is None:
        return None
    return current == digest


def _has_full_digest(item: FileItem) -> bool:
    """Vrai si l'élément porte une empreinte complète utilisable comme preuve."""
    return bool(item.digest) and item.digest_full


def _same_file_state(before: os.stat_result, after: os.stat_result) -> bool:
    """Même fichier et mêmes métadonnées de version entre deux relevés POSIX."""
    return (before.st_dev == after.st_dev and before.st_ino == after.st_ino
            and before.st_size == after.st_size
            and before.st_mtime_ns == after.st_mtime_ns
            and before.st_ctime_ns == after.st_ctime_ns)


def check_item(group: Group, item: FileItem, tolerance: int = MAX_TOLERANCE, *,
               verify_content: bool = False, cancel: Callable[[], bool] | None = None,
               allow_keeperless: bool = False, kept_items: list[FileItem] | None = None) -> str | None:
    """Raison de ne pas toucher `item` (None si tout est en ordre).

    `verify_content` revérifie le contenu de l'exemplaire à supprimer et de son gardien avant chaque
    suppression : indispensable en suppression définitive, où une réécriture à taille et date identiques
    ferait perdre le seul exemplaire d'origine ou une modification récente. Une empreinte complète est
    alors obligatoire pour l'élément supprimé comme pour le gardien ; sans elle, l'opération est refusée.
    Les fichiers illisibles ou annulés sont écartés. `allow_keeperless` autorise un groupe dont tous les
    fichiers sont supprimés.
    """
    if item.protected:
        return "dossier protégé"
    st = _regular_stat(item.path)
    if st is None:
        return "fichier introuvable"
    if st.st_size != item.size or abs(st.st_mtime - item.mtime) > MTIME_TOLERANCE:
        return "modifié depuis l'analyse"
    if verify_content:
        if not _has_full_digest(item):
            return "empreinte complète absente"
        try:
            matches = _digest_matches(item.path, item.digest, cancel)
        except OSError:
            return "fichier illisible"
        if matches is None:
            return "vérification annulée"
        if not matches:
            return "contenu modifié depuis l'analyse"
    for kept in (group.kept() if kept_items is None else kept_items):
        if kept is item or kept.path == item.path:
            continue
        kst = _regular_stat(kept.path)
        if kst is None or kst.st_size != kept.size or abs(kst.st_mtime - kept.mtime) > MTIME_TOLERANCE:
            continue                              # exemplaire disparu ou réécrit depuis l'analyse : plus fiable
        if os.path.samestat(kst, st):
            continue                              # même fichier que l'élément (lien, jonction, double montage)
        if group.kind == KIND_EXACT and kst.st_size != item.size:
            continue
        if (group.kind == KIND_SIMILAR and item.similar_hash is not None
                and kept.similar_hash is not None
                and (item.similar_hash ^ kept.similar_hash).bit_count() > tolerance):
            continue
        if verify_content:
            if not _has_full_digest(kept):
                continue                          # gardien sans preuve complète : inutilisable
            try:
                matches = _digest_matches(kept.path, kept.digest, cancel)
            except OSError:
                matches = False
            if matches is None:
                return "vérification annulée"
            if matches is not True:
                continue                          # contenu réécrit (même taille et date) : plus fiable
        return None
    return None if allow_keeperless else "aucun exemplaire conservé valide"


def _guard_identity_conflict(group: Group, item: FileItem,
                             kept_items: list[FileItem] | None) -> str | None:
    """F6 : deux montages d'un même fichier peuvent avoir des ``st_dev`` différents.

    Si le gardien et l'élément partagent un numéro d'inode sans partager ``st_dev``, on
    renomme brièvement l'élément puis on vérifie que le gardien subsiste avec les mêmes
    inode, taille et date. Un même fichier vu par deux montages disparaît sous le gardien
    au renommage : l'élément est alors restitué et refusé. Un vrai doublon reste intact.
    """
    try:
        item_stat = _regular_stat(item.path)
    except OSError:
        return None
    if item_stat is None or not item_stat.st_ino:
        return None
    keepers = group.kept() if kept_items is None else kept_items
    suspects: list[tuple[FileItem, os.stat_result]] = []
    for keeper in keepers:
        if keeper is item or keeper.path == item.path:
            continue
        try:
            kst = _regular_stat(keeper.path)
        except OSError:
            kst = None
        if (kst is not None and kst.st_ino == item_stat.st_ino
                and kst.st_dev != item_stat.st_dev):
            suspects.append((keeper, kst))
    if not suspects:
        return None
    temp = unique_path(Path(item.path).parent
                       / f".azimut-ident-{os.getpid():x}-{id(item):x}.tmp")
    try:
        os.rename(item.path, temp)
    except OSError as exc:
        _log.debug("Renommage de contrôle impossible (%s) : %s", item.path, exc)
        return "contrôle du gardien impossible"
    restored = False
    try:
        surviving = False
        for keeper, kst in suspects:
            current = _regular_stat(keeper.path)
            if current is None:
                continue
            if (current.st_dev == kst.st_dev and current.st_ino == kst.st_ino
                    and current.st_size == kst.st_size
                    and abs(current.st_mtime - kst.st_mtime) <= MTIME_TOLERANCE):
                surviving = True
                break
        reason = None if surviving else "gardien identique à l'élément"
        os.rename(temp, item.path)
        restored = True
        return reason
    finally:
        if not restored:
            try:
                if os.path.lexists(temp) and not os.path.lexists(item.path):
                    os.rename(temp, item.path)
            except OSError as exc:
                _log.error("Élément non restitué après contrôle (%s) : %s", temp, exc)


def _fsync(fh) -> None:
    """Synchronise le journal ; seules les erreurs « non prises en charge » sont tolérées."""
    fh.flush()
    try:
        os.fsync(fh.fileno())
    except OSError as exc:
        unsupported = {errno.EINVAL, getattr(errno, "ENOTSUP", errno.EINVAL),
                       getattr(errno, "EOPNOTSUPP", errno.EINVAL),
                       getattr(errno, "ENOSYS", errno.EINVAL)}
        if exc.errno in unsupported:
            _log.debug("fsync du journal non pris en charge : %s", exc)
            return
        _log.debug("fsync du journal impossible : %s", exc)
        raise


def _csv_line(values: Iterable[object]) -> str:
    """Sérialise une ligne CSV exactement comme le journal (pour mesurer sa taille)."""
    buffer = io.StringIO(newline="")
    csv.writer(buffer).writerow(values)
    return buffer.getvalue()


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
    """Applique les suppressions sous un verrou unique par utilisateur (F10).

    Le verrou couvre toute l'application : deux instances qui analysent des dossiers
    différents ne peuvent pas supprimer chacune la copie que l'autre garde.
    """
    with folder_lock(user_data_dir() / "dedup-apply"):
        with deferred_dir_sync():
            return _apply_groups_unlocked(groups, options, hooks)


def _apply_groups_unlocked(groups: Iterable[Group], options: ApplyOptions,
                           hooks: Hooks | None = None) -> ApplyReport:
    """Retire les fichiers « Supprimer » selon le mode. Chaque fichier est revérifié juste avant.
    Un groupe sans exemplaire gardé est ignoré sauf si `options.allow_keeperless` est demandé.
    En quarantaine, un fichier situé dans un emplacement d'exécution automatique est ignoré
    (l'annulation le refuserait) et le lot s'arrête avant les bornes du journal en comptant
    le reste comme ignoré.
    Annulation : arrêt entre deux fichiers ou pendant une copie (`report.cancelled`)."""
    hooks = hooks or Hooks()
    report = ApplyReport(mode=options.mode)
    if options.mode not in (MODE_QUARANTINE, MODE_TRASH, MODE_DELETE):
        raise ValueError(f"Mode inconnu : {options.mode}")
    if options.mode == MODE_TRASH and not trash_available():
        raise RuntimeError("Le mode Corbeille nécessite le module send2trash.")

    todo: list[tuple[Group, FileItem]] = []
    kept_by_group: dict[int, list[FileItem]] = {}
    keeperless_by_group: dict[int, bool] = {}
    for g in groups:
        pending = [i for i in g.items if i.action == ACTION_DELETE]
        kept = g.kept()
        keeperless = not kept
        if pending and keeperless and not options.allow_keeperless:
            hooks.log("ERR", f"Groupe {g.id} sans exemplaire gardé : {len(pending)} fichier(s) ignoré(s).")
            report.skipped.extend(pending)
            continue
        if pending:
            kept_by_group[id(g)] = kept
            keeperless_by_group[id(g)] = keeperless
        todo.extend((g, i) for i in pending)
    total = len(todo)
    if total == 0:
        hooks.log("INFO", "Aucun fichier à traiter.")
        return report

    fh = None
    writer = None
    qdir: Path | None = None
    journal_key: bytes | None = None
    journal_id: str | None = None
    journal_rows = 0
    journal_bytes = 0
    moved_from: set[Path] = set()
    if options.mode == MODE_QUARANTINE:
        if options.quarantine_parent is None:
            raise ValueError("Dossier de quarantaine non défini.")
        journal_key = _journal_key()

    def open_quarantine() -> None:
        nonlocal fh, writer, qdir, journal_id, journal_rows, journal_bytes
        if fh is not None:
            fh.close()
            fh = None
            writer = None
        if options.quarantine_parent is None:
            raise ValueError("Dossier de quarantaine non défini.")
        qdir = unique_path(Path(options.quarantine_parent).absolute() / quarantine_dir_name())
        # Quarantaine privée : elle contient les fichiers personnels retirés du lot. Un mode
        # 0755 laisserait un autre compte local les lire si le dossier parent est partagé.
        qdir.mkdir(parents=True, exist_ok=False, mode=0o700)
        if os.name == "posix":
            os.chmod(qdir, 0o700)
        _restrict_windows_acl(qdir)
        report.quarantine_dir = qdir
        report.journal = qdir / JOURNAL_NAME
        report.quarantine_dirs.append(qdir)
        report.journals.append(report.journal)
        journal_id = _write_journal_meta(qdir, [it for _g, it in todo], None)
        fh = open(report.journal, "w", newline="", encoding="utf-8", errors="surrogatepass")
        writer = csv.writer(fh)
        writer.writerow(JOURNAL_COLUMNS)
        _fsync(fh)
        journal_rows = 0
        journal_bytes = len(_csv_line(JOURNAL_COLUMNS).encode("utf-8", "surrogatepass"))
        hooks.log("INFO", f"Quarantaine : {qdir}")

    if options.mode == MODE_QUARANTINE:
        try:
            open_quarantine()
        except OSError as exc:
            if fh is not None:
                fh.close()
                fh = None
                writer = None
            report.errors += 1
            hooks.log("ERR", f"Journal de quarantaine impossible : {exc}")
            return report

    # En quarantaine POSIX, l'empreinte peut être préhachée par petits lots parallèles.
    # Le relevé d'état est fait avant le lot, puis comparé après les contrôles de sécurité :
    # toute modification (ou renommage du contrôle F6) retombe sur le hachage séquentiel actuel.
    prehash_enabled = (options.mode == MODE_QUARANTINE and os.name == "posix"
                       and full_digest is _DEFAULT_FULL_DIGEST and native.load() is not None)
    prehash_cache: dict[int, tuple[os.stat_result, str]] = {}
    next_prehash = 0 if prehash_enabled else total
    prehash_cancel_errors: list[BaseException] = []

    def tracked_prehash_cancel() -> bool:
        try:
            return bool(hooks.cancel())
        except BaseException as exc:
            if not prehash_cancel_errors:
                prehash_cancel_errors.append(exc)
            raise

    def prehash_chunk(start_index: int) -> None:
        nonlocal next_prehash
        prehash_cache.clear()
        end = start_index
        records: list[tuple[int, os.stat_result]] = []
        paths: list[Path] = []
        total_bytes = 0
        while end < total:
            if end - start_index >= QUARANTINE_PREHASH_FILES:
                break
            _group, entry = todo[end]
            if entry.protected:
                end += 1
                continue
            try:
                declared_size = max(0, int(entry.size))
            except (TypeError, ValueError):
                declared_size = 0
            if total_bytes + declared_size > QUARANTINE_PREHASH_BYTES:
                if end == start_index:
                    end += 1        # fichier géant : laissé au hachage séquentiel
                break
            end += 1
            try:
                raw_path = os.fspath(entry.path)
                if isinstance(raw_path, bytes):
                    raw_path = os.fsdecode(raw_path)
                raw_path.encode("utf-8")
                if "\x00" in raw_path:
                    continue
            except (TypeError, UnicodeEncodeError):
                continue
            try:
                state = os.lstat(entry.path)
            except OSError:
                continue
            if not stat.S_ISREG(state.st_mode) or state.st_size != declared_size:
                continue
            records.append((end - 1, state))
            paths.append(entry.path)
            total_bytes += state.st_size
        next_prehash = end
        if not paths:
            return
        hooks.memory_gate()
        workers = hooks.workers if hooks.workers is not None else min(4, len(paths), os.cpu_count() or 1)
        workers = max(1, int(workers))
        try:
            results = native.digest_batch(paths, "full", workers=workers,
                                          cancel=tracked_prehash_cancel)
        except Exception as exc:
            if prehash_cancel_errors:
                raise
            if hooks.cancel():
                return
            next_prehash = total
            hooks.log("WARN", f"Préhachage natif en échec : repli séquentiel ({exc}).")
            return
        if results is None:
            if prehash_cancel_errors:
                raise prehash_cancel_errors[0]
            if hooks.cancel():
                return
            next_prehash = total
            hooks.log("WARN", "Préhachage natif incomplet : repli séquentiel.")
            return
        if len(results) != len(paths):
            next_prehash = total
            hooks.log("WARN", "Préhachage natif incomplet : repli séquentiel.")
            return
        for (index, state), (digest, full, error) in zip(records, results, strict=True):
            if error is None and digest is not None and full:
                prehash_cache[index] = (state, digest)

    try:
        for n, (group, item) in enumerate(todo, start=1):
            index = n - 1
            if hooks.cancel():
                report.cancelled = True
                hooks.log("WARN", "Application annulée : les fichiers restants n'ont pas été touchés.")
                break
            hooks.progress(n - 1, total, item.path.name)
            if index == next_prehash:
                prehash_chunk(index)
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
                                allow_keeperless=(options.allow_keeperless
                                                  and keeperless_by_group.get(id(group), False)),
                                kept_items=kept_by_group.get(id(group)))
            if reason is None and options.mode == MODE_QUARANTINE:
                # Même contrôle que l'annulation (chemin résolu) : tout ce qui part en
                # quarantaine doit pouvoir en revenir, y compris via un lien vers Startup.
                try:
                    resolved_item = Path(item.path).resolve()
                except (OSError, RuntimeError, ValueError):
                    reason = "destination non résolvable"
                else:
                    if _is_sensitive_target(item.path) or _is_sensitive_target(resolved_item):
                        reason = "emplacement d'exécution automatique"
            if reason is None:
                try:
                    reason = _guard_identity_conflict(group, item, kept_by_group.get(id(group)))
                except OSError as exc:
                    hooks.log("WARN", f"Contrôle du gardien impossible sur {item.path} : {exc}")
                    reason = "contrôle du gardien impossible"
            if reason:
                report.skipped.append(item)
                hooks.log("WARN", f"Ignoré ({reason}) : {item.path}")
                if reason == "vérification annulée" or hooks.cancel():
                    report.cancelled = True
                    hooks.log("WARN", "Application annulée : les fichiers restants n'ont pas été touchés.")
                    break
            else:
                pending_row_bytes = 0
                try:
                    if options.mode == MODE_QUARANTINE:
                        if qdir is None or writer is None or fh is None:
                            raise RuntimeError("Quarantaine non initialisée : fichier non déplacé.")
                        # État relevé avant l'empreinte (F8) : move_no_replace refusera
                        # toute modification de la source avant de la retirer. Le préhachage
                        # n'est réutilisé que si l'état n'a pas changé depuis son relevé.
                        cached = prehash_cache.get(index)
                        try:
                            source_state = os.lstat(item.path)
                        except OSError:
                            source_state = None
                        digest = ""
                        computed = None
                        if (cached is not None and source_state is not None
                                and _same_file_state(cached[0], source_state)):
                            source_state = cached[0]
                            computed = cached[1]
                        else:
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

                        def prepare_destination(current_qdir: Path, side_name: str, file_item: FileItem,
                                                file_digest: str, jkey: bytes | None,
                                                jid: str | None, file_size: int) -> tuple[Path, list[str], str, int]:
                            target = unique_path(current_qdir / side_name / file_item.relative_path)
                            try:
                                rel_name = target.relative_to(current_qdir).as_posix()
                            except ValueError:
                                target = unique_path(current_qdir / side_name / file_item.name)
                                rel_name = target.relative_to(current_qdir).as_posix()
                            original_path = os.path.abspath(os.fspath(file_item.path))
                            values = [csv_safe(original_path), csv_safe(str(target)), side_name,
                                      str(file_size), file_digest, csv_safe(rel_name)]
                            sig = ("" if jkey is None or jid is None
                                   else _row_signature(jkey, jid, values))
                            line = _csv_line([*values, sig])
                            return target, values, sig, len(line.encode("utf-8", "surrogatepass"))

                        assert qdir is not None
                        dest, row_values, signature, row_bytes = prepare_destination(
                            qdir, side, item, digest, journal_key, journal_id,
                            source_state.st_size if source_state is not None else item.size)
                        if (journal_rows >= MAX_JOURNAL_ROWS
                                or journal_bytes + row_bytes > MAX_JOURNAL_BYTES):
                            remaining_items = [remaining for _g, remaining in todo[n - 1:]]
                            report.skipped.extend(remaining_items)
                            hooks.log("WARN", "Limite du journal de quarantaine atteinte : "
                                              f"{len(remaining_items)} fichier(s) laissé(s) en place.")
                            break
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        writer.writerow([*row_values, signature])
                        _fsync(fh)   # le journal est sur disque AVANT le déplacement
                        journal_rows += 1
                        journal_bytes += row_bytes
                        pending_row_bytes = row_bytes
                        move_no_replace(item.path, dest, expected_stat=source_state,
                                        cancel=hooks.cancel)
                    elif options.mode == MODE_TRASH:
                        from send2trash import send2trash
                        send2trash(str(item.path))
                    else:
                        os.remove(item.path)
                    report.done.append(item)
                    moved_from.add(item.path.parent)
                    if options.mode == MODE_DELETE:
                        report.freed += item.size
                    else:
                        report.quarantined += item.size
                except MoveCancelled:
                    if pending_row_bytes and fh is not None:
                        try:
                            fh.flush()
                            os.ftruncate(fh.fileno(), journal_bytes - pending_row_bytes)
                            fh.seek(0, os.SEEK_END)
                            _fsync(fh)
                            journal_rows -= 1
                            journal_bytes -= pending_row_bytes
                        except OSError as rollback_exc:
                            hooks.log("WARN", "Ligne de journal non retirée après annulation : "
                                              f"{rollback_exc}")
                    report.cancelled = True
                    hooks.log("WARN", "Application annulée pendant le déplacement : "
                                      "les fichiers restants n'ont pas été touchés.")
                    break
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


def _probe_below(qdir: Path, parts: tuple[str, ...]) -> Path | None:
    """Sonde un candidat strictement sous ``qdir`` (aucun « .. », aucun chemin absolu)."""
    if not parts or any(part in ("", ".", "..") for part in parts):
        return None
    candidate = qdir.joinpath(*parts)
    try:
        if not candidate.is_relative_to(qdir):
            return None
        if os.path.lexists(candidate):
            return candidate
    except (OSError, ValueError):
        return None
    return None


def _locate_in_quarantine(stored: str, journal: Path, relative: str | None = None,
                          side: str | None = None) -> Path | None:
    """Chemin de quarantaine, toujours lexicalement sous le dossier du journal.

    Un dossier déplacé, copié ou renommé est retrouvé près du journal via ``chemin_relatif``
    ou la partie du chemin située sous la quarantaine. Un chemin fourni par le journal qui
    sortirait du dossier du journal n'est ni sondé ni renvoyé : aucune requête réseau ou
    accès hors quarantaine avant le refus de confinement.
    """
    try:
        qdir = Path(os.path.abspath(str(journal.parent)))
    except (OSError, ValueError):
        return None
    rel = _safe_relative(relative) if relative else None
    if rel is not None:
        candidate = qdir / rel
        if os.path.lexists(candidate):
            return candidate
    if not stored:
        return None
    stored_abs: Path | None = None
    try:
        candidate_abs = Path(os.path.abspath(stored))
        if candidate_abs.is_relative_to(qdir):
            stored_abs = candidate_abs
            if os.path.lexists(candidate_abs):
                return candidate_abs
    except (OSError, ValueError) as exc:
        _log.debug("Chemin de quarantaine non sondé (%s) : %s", stored, exc)
    try:
        parts = Path(stored).parts
    except (OSError, ValueError):
        parts = ()
    name = qdir.name
    if name in parts:
        idx = len(parts) - 1 - parts[::-1].index(name)
        moved = _probe_below(qdir, parts[idx + 1:])
        if moved is not None:
            return moved
    for idx, part in enumerate(parts):
        if part.startswith("Quarantaine_"):
            moved = _probe_below(qdir, parts[idx + 1:])
            if moved is not None:
                return moved
    if side in ("A", "B"):
        for idx in range(len(parts) - 1, 0, -1):
            if parts[idx] == side:
                moved = _probe_below(qdir, parts[idx:])
                if moved is not None:
                    return moved
    if stored_abs is None:
        return None
    if rel is not None:
        return qdir / rel
    return stored_abs


def _row_text(row: dict, key: str) -> str | None:
    """Valeur texte exploitable d'une colonne de journal, ou None (absente, vide, octet nul)."""
    value = row.get(key)
    if not isinstance(value, str) or not value or "\x00" in value:
        return None
    return csv_unescape(value)


def _row_signature_valid(row: dict, journal_id: str, key: bytes | None = None) -> bool:
    """Vrai si la ligne porte la signature HMAC de ce journal (tous les champs couverts).

    ``key`` permet de charger la clé HMAC une seule fois pour tout le journal.
    """
    signature = row.get("signature")
    values = [row.get(column) for column in JOURNAL_COLUMNS[:-1]]
    if not isinstance(signature, str) or not signature or not all(isinstance(v, str) for v in values):
        return False
    entry_key = _journal_key() if key is None else key
    if entry_key is None:
        return False
    return hmac.compare_digest(_row_signature(entry_key, journal_id, values), signature)


def _bounded_journal_lines(fh: Iterable[str]) -> Iterable[str]:
    """Refuse une ligne logique trop longue ou trop virgulée avant que csv ne construise ses champs.

    Les guillemets CSV sont suivis pour qu'une ligne logique coupée par des retours à la ligne
    dans un champ cité soit comptée en entier ; la limite s'applique avant le prochain ``yield``
    consommé par ``csv``.
    """
    chars = 0
    commas = 0
    in_quotes = False
    for line in fh:
        chars += len(line)
        if '"' in line:
            parts = line.split('"')
            commas += sum(part.count(",") for part in parts[int(in_quotes)::2])
            in_quotes ^= bool((len(parts) - 1) & 1)
        elif not in_quotes:
            commas += line.count(",")
        if chars > MAX_JOURNAL_LINE_CHARS:
            raise ValueError("Journal invalide : ligne trop longue.")
        if commas >= MAX_JOURNAL_FIELDS:
            raise ValueError("Journal invalide : trop de champs sur une ligne.")
        if not in_quotes:
            chars = 0
            commas = 0
        yield line


def _read_journal_rows(journal: Path) -> list[dict]:
    """Lit et borne le journal CSV (fichier régulier, colonnes obligatoires, nombre de lignes)."""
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
            reader = csv.DictReader(_bounded_journal_lines(fh))
            if not reader.fieldnames or not {"chemin_original", "chemin_quarantaine"} <= set(reader.fieldnames):
                raise ValueError("Journal invalide : colonnes attendues absentes.")
            rows: list[dict] = []
            for row in reader:
                rows.append(row)
                if len(rows) > MAX_JOURNAL_ROWS:
                    raise ValueError("Journal trop long : restauration refusée.")
            return rows
        except ValueError:
            raise
        except (UnicodeError, csv.Error) as exc:
            raise ValueError(f"Journal illisible : {exc}") from exc


def undo_journal(journal: Path, hooks: Hooks | None = None, *, roots: Iterable[Path] | None = None,
                 allow_foreign: bool = False) -> UndoReport:
    """Restaure un journal sous le verrou unique d'application/annulation (F10)."""
    with folder_lock(user_data_dir() / "dedup-apply"):
        with deferred_dir_sync():
            return _undo_journal_unlocked(journal, hooks, roots=roots, allow_foreign=allow_foreign)


def _undo_journal_unlocked(journal: Path, hooks: Hooks | None = None, *,
                           roots: Iterable[Path] | None = None,
                           allow_foreign: bool = False) -> UndoReport:
    """Remet chaque fichier du journal à sa place. Ne remplace jamais un fichier existant.

    Un journal peut venir d'une archive décompressée : il est traité comme une **entrée non fiable**. La source
    est confinée au dossier de quarantaine du journal ; la destination doit être sous l'une des racines
    analysées, enregistrées et **signées** à la création du journal (`journal.meta.json`), et chaque ligne
    doit porter la signature de son journal. Un journal dont les métadonnées ne sont pas authentiques
    (`allow_foreign=False`) est refusé : l'appelant peut demander une confirmation explicite puis passer
    `allow_foreign=True` avec le dossier de destination choisi dans `roots`.
    """
    hooks = hooks or Hooks()
    journal = Path(journal)
    rows = _read_journal_rows(journal)
    report = UndoReport()
    total = len(rows)
    try:
        quarantine_root = journal.parent.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"Journal illisible : {exc}") from exc
    allowed: list[Path] | None
    journal_id: str | None = None
    journal_key: bytes | None = None
    explicit_roots = roots is not None
    journal_key = _journal_key()
    meta = _journal_meta(journal, journal_key)
    if explicit_roots:
        allowed = []
        for root in roots:
            try:
                allowed.append(Path(root).resolve())
            except (OSError, RuntimeError):
                continue
        if meta is not None:
            journal_id = meta[1]               # journal signé : les lignes restent vérifiées
    else:
        if meta is None:
            allowed = None
        else:
            allowed, journal_id = meta
    touched: set[Path] = set()
    if allowed is None and not allow_foreign:
        hooks.log("ERR", "Journal sans liste de dossiers d'origine : restauration refusée par sécurité "
                          "(journal importé ou antérieur à cette version).")
        report.skipped = total
        return report
    if allowed is None and not explicit_roots:
        hooks.log("ERR", "Journal non vérifiable : choisissez un dossier de destination pour la restauration.")
        report.skipped = total
        return report
    if not allowed:
        hooks.log("ERR", "Aucun dossier de destination valide : restauration refusée.")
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
            original = Path(original_text) if original_text is not None else None
            if journal_id is not None and (journal_key is None
                                          or not _row_signature_valid(row, journal_id, journal_key)):
                report.skipped += 1
                hooks.log("ERR", f"Ligne {n} refusée : signature absente ou invalide.")
            elif original is None or stored_text is None:
                report.skipped += 1
                hooks.log("ERR", f"Ligne {n} ignorée : chemin manquant ou invalide.")
            elif not original.is_absolute():
                report.skipped += 1
                hooks.log("ERR", f"Ligne {n} refusée : chemin d'origine non absolu.")
            else:
                dest = Path(os.path.abspath(str(original)))
                label = dest.name or label
                relative_raw = row.get("chemin_relatif")
                relative = (csv_unescape(relative_raw) if isinstance(relative_raw, str)
                            and "\x00" not in relative_raw else None)
                side_raw = row.get("cote")
                side = side_raw if isinstance(side_raw, str) and side_raw in ("A", "B") else None
                stored = _locate_in_quarantine(stored_text, journal, relative, side)
                stored_state = _regular_stat(stored) if stored is not None else None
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
                hooks.progress(n - 1, total, label)
                reason = _undo_refusal_reason(stored, dest, quarantine_root, allowed,
                                              expected_size, expected_digest, hooks.cancel,
                                              quarantine_dir=journal.parent)
                if reason:
                    if hooks.cancel():
                        report.cancelled = True
                        hooks.log("WARN", "Annulation interrompue.")
                        break
                    report.skipped += 1
                    hooks.log("ERR", f"Refusé ({reason}) : {dest}")
                elif stored is None or not os.path.lexists(stored):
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
                        move_no_replace(stored, dest, expected_stat=stored_state,
                                        cancel=hooks.cancel)
                        report.restored += 1
                        touched.add(Path(stored).parent)
                    except MoveCancelled:
                        report.cancelled = True
                        hooks.log("WARN", "Restauration annulée pendant le déplacement.")
                        break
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
        # Rapport créé par mkstemp en 0600 : il reste privé (pas de chmod pour l'ouvrir aux autres).
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError as exc:
            _log.debug("Fichier temporaire non supprimé (%s) : %s", tmp_name, exc)
        raise
    return rows
