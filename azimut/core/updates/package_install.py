"""Installation automatique des paquets système Linux (.deb et .rpm), sans Qt.

Le paquet téléchargé a déjà été vérifié (taille et SHA-256 issus du manifeste signé). Ce
module construit la commande du gestionnaire de paquets de la distribution et l'exécute avec
l'autorisation administrateur de polkit (``pkexec``) : le mot de passe est demandé par la
fenêtre système, jamais écrit ni stocké par Azimut. Sans ``pkexec`` ou sans gestionnaire
adapté, aucune commande n'est lancée et l'interface propose le repli manuel.

L'interface des mises à jour lance l'installation pendant qu'Azimut reste ouvert et affiche
la progression ; l'ancienne fenêtre n'est fermée qu'une fois la nouvelle version affichée.
Le processus d'aide de la ligne de commande (``--apply-package-update``) reste disponible
pour lancer l'installation après la fermeture d'Azimut. La désinstallation du paquet
(``package_remove_command``) est elle aussi lancée pendant que l'application tourne encore ;
sous Linux, le gestionnaire remplace le paquet et l'exécutable en cours n'est réellement
effacé qu'à la fermeture du processus.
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
_PACKAGE_QUERY_TIMEOUT = 10.0
_OSTREE_MARKERS = (Path("/run/ostree-booted"), Path("/usr/lib/ostree-booted"))
_APT_LOCK_TIMEOUT = "DPkg::Lock::Timeout=60"
_PACKAGE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9+.-]*\Z")
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_VERIFY_FAILED = 123          # le paquet copié ne correspond plus à l'empreinte attendue
_SETUP_FAILED = 125           # copie ou vérification impossible
# zypper renvoie ces codes informatifs après une installation réussie.
_ZYPPER_INFORMATIONAL_CODES = frozenset({102, 103, 106})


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
        manager = [apt_get, "-o", _APT_LOCK_TIMEOUT, "install", "-y"]
        if downgrade:
            manager.append("--allow-downgrades")
        return manager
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
    (``apt-get --allow-downgrades``, ``dnf downgrade``, ``zypper --oldpackage``,
    ``rpm --oldpackage``). Lève :class:`UpdateApplyError` avec un code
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


def _kill_process_group(process: subprocess.Popen[str]) -> bool:
    """Tue le gestionnaire et ses enfants ; False si le processus n'est pas signalable."""
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGKILL)
            return True
        except (OSError, AttributeError) as exc:
            log.debug("Arrêt du groupe de processus impossible : %s", exc)
    try:
        process.kill()
        return True
    except OSError as exc:
        log.debug("Arrêt du gestionnaire de paquets impossible : %s", exc)
        return False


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
        poll = getattr(process, "poll", None)
        already = poll() if callable(poll) else None
        stopped = _kill_process_group(process)
        if already is not None:
            # Le processus venait de se terminer juste avant l'arrêt : son code fait foi.
            try:
                stdout, stderr = process.communicate(timeout=5)
            except (OSError, ValueError, subprocess.TimeoutExpired):
                raise
            return subprocess.CompletedProcess(command, process.returncode,
                                               stdout, stderr)
        try:
            stdout, stderr = process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            # Transaction élevée non signalable : après la seconde attente, on attend
            # sa fin réelle sans délai et son code fait foi, pour ne pas relancer
            # Azimut pendant le remplacement de ses fichiers.
            if not callable(poll) or poll() is None:
                log.warning("Gestionnaire de paquets toujours en cours après le délai ; "
                            "attente de sa fin réelle (processus non signalable).")
                try:
                    stdout, stderr = process.communicate()
                except (OSError, ValueError) as exc:
                    log.debug("Lecture de la sortie du gestionnaire interrompue : %s", exc)
                    raise
                return subprocess.CompletedProcess(command, process.returncode,
                                                   stdout, stderr)
            raise
        except (OSError, ValueError) as exc:
            log.debug("Lecture de la sortie du gestionnaire interrompue : %s", exc)
            raise
        if not stopped:
            # Le processus s'est terminé pendant la seconde attente : son code fait foi.
            return subprocess.CompletedProcess(command, process.returncode,
                                               stdout, stderr)
        raise
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def _succeeded(command: list[str], returncode: int) -> bool:
    """Vrai si la commande a réussi ; zypper signale 102/103/106 en succès informatif."""
    if returncode == 0:
        return True
    return (returncode in _ZYPPER_INFORMATIONAL_CODES
            and any(Path(part).name == "zypper" for part in command))


def installed_package_version(kind: InstallKind, package_name: str = "azimut", *,
                              runner=None) -> str | None:
    """Version installée du paquet système, ou None si elle n'a pas pu être lue."""
    if kind not in (InstallKind.DEB, InstallKind.RPM):
        return None
    if not isinstance(package_name, str) or not _PACKAGE_NAME_RE.fullmatch(package_name):
        return None
    if kind is InstallKind.DEB:
        tool = _find_tool("dpkg-query")
        if tool is None:
            return None
        command = [tool, "-W", "-f=${Version}\n", package_name]
    else:
        tool = _find_tool("rpm")
        if tool is None:
            return None
        command = [tool, "-q", "--qf", "%{VERSION}-%{RELEASE}\n", package_name]
    try:
        if runner is None:
            result = subprocess.run(command, capture_output=True, text=True,
                                    timeout=_PACKAGE_QUERY_TIMEOUT, check=False,
                                    env=system_tool_env())
        else:
            result = runner(command, capture_output=True, text=True,
                            timeout=_PACKAGE_QUERY_TIMEOUT, check=False,
                            env=system_tool_env())
    except (OSError, subprocess.SubprocessError):
        return None
    if getattr(result, "returncode", 1) != 0:
        return None
    output = str(getattr(result, "stdout", "") or "").strip()
    return output or None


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
    if _succeeded(command, returncode):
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
    if _succeeded(command, returncode):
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
    "installed_package_version",
    "package_install_command",
    "package_remove_command",
    "remove_system_package",
)
