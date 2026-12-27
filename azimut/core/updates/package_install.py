"""Installation automatique des paquets système Linux (.deb et .rpm), sans Qt.

Le paquet téléchargé a déjà été vérifié (taille et SHA-256 issus du manifeste signé). Ce
module construit la commande du gestionnaire de paquets de la distribution et l'exécute avec
l'autorisation administrateur de polkit (``pkexec``) : le mot de passe est demandé par la
fenêtre système, jamais écrit ni stocké par Azimut. Sans ``pkexec`` ou sans gestionnaire
adapté, aucune commande n'est lancée et l'interface propose le repli manuel.

Comme pour les autres remplacements, la commande d'installation n'est lancée qu'après la
fermeture d'Azimut (processus d'aide de la ligne de commande) : les fichiers de
l'application ne sont plus en cours d'utilisation quand le paquet est remplacé. En revanche,
la désinstallation du paquet (``package_remove_command``) est lancée pendant que
l'application tourne encore ; sous Linux, le gestionnaire remplace le paquet et l'exécutable
en cours n'est réellement effacé qu'à la fermeture du processus.
"""
from __future__ import annotations

import os
import re
import shlex
import signal
import subprocess
import sys
from pathlib import Path
from typing import Callable, Sequence

from azimut.core.logs import get_logger
from azimut.core.system_tools import find_system_tool
from azimut.core.updates.apply import UpdateApplyError
from azimut.core.updates.install import InstallKind, system_tool_env
from azimut.core.updates.service import verify_file

log = get_logger(__name__)

PACKAGE_INSTALL_TIMEOUT = 600.0
_OSTREE_MARKERS = (Path("/run/ostree-booted"), Path("/usr/lib/ostree-booted"))
_APT_LOCK_TIMEOUT = "DPkg::Lock::Timeout=60"
_PACKAGE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9+.-]*\Z")
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_VERIFY_FAILED = 123          # le paquet copié ne correspond plus à l'empreinte attendue
_SETUP_FAILED = 125           # copie ou vérification impossible


def _find_tool(name: str) -> str | None:
    """Outil système cherché uniquement dans les dossiers de confiance, jamais dans PATH."""
    return find_system_tool(name)


def _immutable_ostree() -> bool:
    """Vrai sur Fedora Atomic et dérivés : ``dnf install`` d'un paquet local y est refusé."""
    try:
        return any(marker.exists() for marker in _OSTREE_MARKERS)
    except OSError:
        return False


def _root_prefix() -> list[str] | None:
    """Préfixe d'élévation : rien en root, ``pkexec`` sinon ; None sans polkit."""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return []
    pkexec = _find_tool("pkexec")
    return [pkexec] if pkexec is not None else None


def _package_manager_argv(kind: InstallKind, *, downgrade: bool = False) -> list[str] | None:
    """Commande du gestionnaire de paquets (sans élévation ni chemin du paquet)."""
    if kind is InstallKind.DEB:
        apt_get = _find_tool("apt-get")
        if apt_get is None:
            return None
        return [apt_get, "-o", _APT_LOCK_TIMEOUT, "install", "-y", "--allow-downgrades"]
    if kind is InstallKind.RPM:
        dnf = _find_tool("dnf")
        if dnf is not None:
            return [dnf, "downgrade" if downgrade else "install", "-y"]
        zypper = _find_tool("zypper")
        if zypper is not None:
            manager = [zypper, "--non-interactive", "install", "--allow-unsigned-rpm"]
            if downgrade:
                manager.append("--oldpackage")
            return manager
        rpm = _find_tool("rpm")
        if rpm is not None:
            # Repli sans résolution de dépendances ; le paquet Azimut ne dépend que de
            # bibliothèques système déjà présentes puisque la version courante est installée.
            manager = [rpm, "-U", "--replacepkgs"]
            if downgrade:
                manager.append("--oldpackage")
            return manager
    return None


def can_install_package(kind: InstallKind) -> bool:
    """Vrai si ce type de paquet peut être installé automatiquement sur cette machine.

    Vérifie la plateforme, le gestionnaire de paquets, l'élévation polkit et l'absence de
    système immuable (rpm-ostree), pour que l'interface n'annonce pas une installation
    automatique qui échouerait ensuite.
    """
    if kind not in (InstallKind.DEB, InstallKind.RPM):
        return False
    if os.name != "posix" or not sys.platform.startswith("linux"):
        return False
    if _immutable_ostree():
        return False
    if _root_prefix() is None:
        return False
    return _package_manager_argv(kind) is not None


def _verified_install_script(tools: dict[str, str]) -> str:
    """Script racine qui copie le paquet dans un dossier privé et vérifie la copie.

    Le gestionnaire de paquets ne lit jamais le fichier du cache utilisateur : il reçoit
    une copie 0600 dans un dossier 0700 créé par ``mktemp``. La copie est vérifiée par
    son SHA-256 et sa taille après copie, puis le gestionnaire l'installe. Un fichier
    remplacé pendant la demande de mot de passe ou entre deux lectures est ainsi refusé.
    Les chemins d'outils sont absolus et proviennent des dossiers système de confiance.
    """
    mktemp = shlex.quote(tools["mktemp"])
    cp = shlex.quote(tools["cp"])
    wc = shlex.quote(tools["wc"])
    sha256sum = shlex.quote(tools["sha256sum"])
    rm = shlex.quote(tools["rm"])
    return (
        "umask 077\n"
        f"work=$({mktemp} -d /tmp/azimut-update.XXXXXX) || exit {_SETUP_FAILED}\n"
        "cleanup() {\n"
        f"    if [ -n \"${{work:-}}\" ]; then {rm} -rf -- \"$work\"; fi\n"
        "}\n"
        "trap cleanup EXIT\n"
        "kind=$1\n"
        "source=$2\n"
        "expected_size=$3\n"
        "expected_sha=$4\n"
        "shift 4\n"
        "target=\"$work/azimut.$kind\"\n"
        f"{cp} -- \"$source\" \"$target\" || exit {_SETUP_FAILED}\n"
        f"actual_sha=$({sha256sum} \"$target\") || exit {_SETUP_FAILED}\n"
        "actual_sha=${actual_sha%% *}\n"
        f"if [ \"$actual_sha\" != \"$expected_sha\" ]; then exit {_VERIFY_FAILED}; fi\n"
        f"actual_size=$({wc} -c < \"$target\") || exit {_SETUP_FAILED}\n"
        f"if [ \"$actual_size\" -ne \"$expected_size\" ]; then exit {_VERIFY_FAILED}; fi\n"
        "\"$@\" \"$target\"\n"
        "status=$?\n"
        "exit \"$status\"\n"
    )


def package_install_command(kind: InstallKind, package_path: Path, *,
                            expected_size: int, expected_sha256: str,
                            downgrade: bool = False) -> list[str]:
    """Commande complète pour installer le paquet (élévation comprise).

    Le paquet est copié par le processus élevé dans un dossier privé 0700, revérifié par
    sa taille et son SHA-256, puis seulement confié au gestionnaire : le fichier du cache
    ne peut pas être remplacé entre la vérification et l'installation.

    ``downgrade`` choisit la commande explicite de retour arrière du gestionnaire
    (``dnf downgrade``, ``zypper --oldpackage``, ``rpm --oldpackage`` ; ``apt-get``
    accepte déjà ``--allow-downgrades``). Lève :class:`UpdateApplyError` avec un code
    stable si le type, le suffixe, le gestionnaire ou l'outil d'élévation ne convient pas.
    """
    suffix = {InstallKind.DEB: ".deb", InstallKind.RPM: ".rpm"}.get(kind)
    if suffix is None:
        raise UpdateApplyError("Ce type de paquet n'est pas géré par le gestionnaire système.",
                               code="apply_target_invalid")
    path = Path(package_path)
    if not path.name.lower().endswith(suffix) or not path.is_absolute():
        raise UpdateApplyError("Le paquet de mise à jour ne correspond pas à cette installation.",
                               code="apply_source_invalid")
    digest = expected_sha256.lower() if isinstance(expected_sha256, str) else ""
    if (isinstance(expected_size, bool) or not isinstance(expected_size, int)
            or expected_size <= 0 or not _SHA256_RE.fullmatch(digest)):
        raise UpdateApplyError("Le paquet de mise à jour est invalide ou a changé.",
                               code="apply_source_invalid")
    if _immutable_ostree():
        raise UpdateApplyError("Le gestionnaire de paquets requis est introuvable.",
                               code="apply_package_tool_missing")
    manager = _package_manager_argv(kind, downgrade=downgrade)
    if manager is None:
        raise UpdateApplyError("Le gestionnaire de paquets requis est introuvable.",
                               code="apply_package_tool_missing")
    prefix = _root_prefix()
    if prefix is None:
        raise UpdateApplyError(
            "La demande d'autorisation administrateur n'a pas pu s'afficher.",
            code="apply_package_auth_unavailable")
    tools: dict[str, str] = {}
    for name in ("mktemp", "cp", "wc", "sha256sum", "rm"):
        found = _find_tool(name)
        if found is None:
            raise UpdateApplyError("Le gestionnaire de paquets requis est introuvable.",
                                   code="apply_package_tool_missing")
        tools[name] = found
    script = _verified_install_script(tools)
    return [*prefix, "/bin/sh", "-c", script, "azimut-update", kind.value, str(path),
            str(expected_size), digest, *manager]


def _package_remove_manager_argv(kind: InstallKind) -> list[str] | None:
    """Commande de désinstallation du paquet, sans élévation ni nom de paquet."""
    if kind is InstallKind.DEB:
        apt_get = _find_tool("apt-get")
        if apt_get is None:
            return None
        return [apt_get, "-o", _APT_LOCK_TIMEOUT, "remove", "-y"]
    if kind is InstallKind.RPM:
        dnf = _find_tool("dnf")
        if dnf is not None:
            return [dnf, "remove", "-y"]
        zypper = _find_tool("zypper")
        if zypper is not None:
            return [zypper, "--non-interactive", "remove"]
        rpm = _find_tool("rpm")
        if rpm is not None:
            return [rpm, "-e"]
    return None


def can_remove_package(kind: InstallKind) -> bool:
    """Vrai si le paquet de ce type peut être désinstallé automatiquement sur cette machine."""
    if kind not in (InstallKind.DEB, InstallKind.RPM):
        return False
    if os.name != "posix" or not sys.platform.startswith("linux"):
        return False
    if _immutable_ostree():
        return False
    if _root_prefix() is None:
        return False
    return _package_remove_manager_argv(kind) is not None


def package_remove_command(kind: InstallKind, package_name: str) -> list[str]:
    """Commande complète pour désinstaller le paquet (élévation comprise).

    Le nom du paquet est vérifié strictement : jamais d'option, d'espace ni de
    métacaractère. Lève :class:`UpdateApplyError` avec un code stable si le type,
    le nom, le gestionnaire ou l'outil d'élévation ne convient pas.
    """
    if not isinstance(package_name, str) or not _PACKAGE_NAME_RE.fullmatch(package_name):
        raise UpdateApplyError("Nom de paquet invalide.", code="uninstall_package_invalid")
    if _immutable_ostree():
        raise UpdateApplyError("Le gestionnaire de paquets requis est introuvable.",
                               code="uninstall_package_tool_missing")
    manager = _package_remove_manager_argv(kind)
    if manager is None:
        raise UpdateApplyError("Le gestionnaire de paquets requis est introuvable.",
                               code="uninstall_package_tool_missing")
    prefix = _root_prefix()
    if prefix is None:
        raise UpdateApplyError(
            "La demande d'autorisation administrateur n'a pas pu s'afficher.",
            code="uninstall_package_auth_unavailable")
    return [*prefix, *manager, package_name]


def _kill_process_group(process: subprocess.Popen[str]) -> None:
    """Tue le gestionnaire de paquets et ses enfants après un dépassement de délai."""
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGKILL)
            return
        except (OSError, AttributeError) as exc:
            log.debug("Arrêt du groupe de processus impossible : %s", exc)
    try:
        process.kill()
    except OSError as exc:
        log.debug("Arrêt du gestionnaire de paquets impossible : %s", exc)


def _run_system_command(command: list[str], *, timeout: float,
                        runner: Callable[..., subprocess.CompletedProcess[str]] | None
                        ) -> subprocess.CompletedProcess[str]:
    """Lance la commande dans son propre groupe pour pouvoir tout arrêter au délai.

    L'environnement est nettoyé du chemin de bibliothèques de l'application empaquetée :
    sans cela, ``dnf`` ou ``rpm`` chargeraient la bibliothèque C++ embarquée par
    PyInstaller, plus ancienne que celle du système, et échoueraient au démarrage.
    """
    env = system_tool_env()
    if runner is not None:
        return runner(command, capture_output=True, text=True, timeout=timeout,
                      check=False, env=env)
    process = subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        start_new_session=(os.name == "posix"), env=env)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_process_group(process)
        try:
            process.communicate(timeout=5)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            log.debug("Lecture de la sortie du gestionnaire interrompue : %s", exc)
        raise
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def install_system_package(downloaded: Path, kind: InstallKind, *,
                           expected_size: int, expected_sha256: str,
                           downgrade: bool = False,
                           runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
                           timeout: float = PACKAGE_INSTALL_TIMEOUT) -> None:
    """Installe le paquet système vérifié avec le gestionnaire de la distribution.

    Le fichier est revérifié juste avant le lancement. La sortie du gestionnaire reste dans
    le journal (tronquée) et n'est jamais renvoyée telle quelle dans l'interface.
    """
    package = Path(downloaded)
    if not verify_file(package, expected_size, expected_sha256):
        raise UpdateApplyError("Le paquet de mise à jour est invalide ou a changé.",
                               code="apply_source_invalid")
    command = package_install_command(kind, package, downgrade=downgrade,
                                      expected_size=expected_size,
                                      expected_sha256=expected_sha256)
    try:
        result = _run_system_command(command, timeout=timeout, runner=runner)
    except subprocess.TimeoutExpired as exc:
        raise UpdateApplyError("Le gestionnaire de paquets n'a pas terminé dans le délai imparti.",
                               code="apply_package_timeout") from exc
    except (OSError, ValueError) as exc:
        raise UpdateApplyError("Le gestionnaire de paquets n'a pas pu installer la mise à jour.",
                               code="apply_package_failed") from exc
    returncode = getattr(result, "returncode", 1)
    if returncode == 0:
        return
    stderr = str(getattr(result, "stderr", "") or "")
    stdout = str(getattr(result, "stdout", "") or "")
    log.warning("Installation du paquet %s : code %s, sortie : %s",
                package.name, returncode, (stderr or stdout).strip()[-500:])
    if returncode == _VERIFY_FAILED:
        raise UpdateApplyError("Le paquet de mise à jour a changé avant l'installation.",
                               code="apply_source_invalid")
    if returncode == _SETUP_FAILED:
        raise UpdateApplyError("Le gestionnaire de paquets n'a pas pu installer la mise à jour.",
                               code="apply_package_failed")
    if Path(command[0]).name == "pkexec" and returncode in (126, 127):
        raise UpdateApplyError("L'autorisation administrateur a été refusée ou annulée.",
                               code="apply_package_auth_cancelled")
    raise UpdateApplyError("Le gestionnaire de paquets n'a pas pu installer la mise à jour.",
                           code="apply_package_failed")


def remove_system_package(kind: InstallKind, package_name: str, *,
                          runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
                          timeout: float = PACKAGE_INSTALL_TIMEOUT) -> None:
    """Désinstalle le paquet système avec le gestionnaire de la distribution."""
    command = package_remove_command(kind, package_name)
    try:
        result = _run_system_command(command, timeout=timeout, runner=runner)
    except subprocess.TimeoutExpired as exc:
        raise UpdateApplyError("Le gestionnaire de paquets n'a pas terminé dans le délai imparti.",
                               code="uninstall_package_timeout") from exc
    except (OSError, ValueError) as exc:
        raise UpdateApplyError("Le gestionnaire de paquets n'a pas pu désinstaller Azimut.",
                               code="uninstall_package_failed") from exc
    returncode = getattr(result, "returncode", 1)
    if returncode == 0:
        return
    stderr = str(getattr(result, "stderr", "") or "")
    stdout = str(getattr(result, "stdout", "") or "")
    log.warning("Désinstallation du paquet %s : code %s, sortie : %s",
                package_name, returncode, (stderr or stdout).strip()[-500:])
    if Path(command[0]).name == "pkexec" and returncode in (126, 127):
        raise UpdateApplyError("L'autorisation administrateur a été refusée ou annulée.",
                               code="uninstall_package_auth_cancelled")
    raise UpdateApplyError("Le gestionnaire de paquets n'a pas pu désinstaller Azimut.",
                           code="uninstall_package_failed")


__all__: Sequence[str] = (
    "PACKAGE_INSTALL_TIMEOUT",
    "can_install_package",
    "can_remove_package",
    "install_system_package",
    "package_install_command",
    "package_remove_command",
    "remove_system_package",
)
