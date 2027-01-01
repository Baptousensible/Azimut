"""Analyse de la ligne de commande d'Azimut (aucun import Qt au niveau du module)."""
from __future__ import annotations

import os
import re
import sys
import time
from contextlib import suppress
from pathlib import Path

from azimut import APP_NAME, __version__
from azimut.core.logs import get_logger
from azimut.launcher import registry

log = get_logger(__name__)

_PROG = "azimut-launcher"  # argv[0] factice : jamais un chemin existant

# Verrou d'instance tenu par ce processus (Atlas ou module), pour pouvoir le libérer
# avant de lancer une nouvelle version lors d'une mise à jour.
_current_lock = None

_UPDATE_READY_OK = b"ready"
_UPDATE_READY_FAILED = b"failed"

AIDE = """Usage :
  python main.py                       ouvre Azimut
  python main.py --welcome             ouvre Azimut en réaffichant l'accueil
  python main.py <module> [chemins…]   lance directement un module
  python main.py --list                liste les modules disponibles
  python main.py --version             affiche la version
  python main.py --check-updates       vérifie les mises à jour (code 10 si disponible)
  python main.py --selftest [rapport]  vérifie l'installation (code 0 si tout est en ordre)
  python main.py --help                affiche cette aide
"""


def _write(stream, text: str) -> None:
    """Écrit une ligne ; tolère l'absence de console (exécutable sans fenêtre)."""
    if stream is None:
        return
    try:
        stream.write(text + "\n")
        stream.flush()
    except UnicodeEncodeError:
        try:
            stream.write(text.encode("ascii", "replace").decode("ascii") + "\n")
        except (OSError, ValueError) as exc:
            log.debug("Écriture de secours ignorée : %s", exc)
    except (OSError, ValueError) as exc:
        log.debug("Écriture console ignorée : %s", exc)


def _cmd_list() -> int:
    specs, errors = registry.discover_with_errors()
    if not specs and not errors:
        _write(sys.stdout, "Aucun module disponible.")
        return 0
    _write(sys.stdout, "Modules Azimut :")
    for spec in specs:
        requis = ", ".join(spec.requires) or "aucun"
        _write(sys.stdout, f"  {spec.id:<10}{spec.name:<18}binaires requis : {requis}")
    for module_id, message in errors.items():
        _write(sys.stdout, f"  {module_id:<10}(indisponible : {message})")
    return 0


def _cmd_check_updates() -> int:
    """Vérifie les mises à jour sans interface ; code 10 quand une version est disponible."""
    from azimut.core.fsutil import format_size
    from azimut.core.prefs import Preferences
    from azimut.core.updates import (
        IGNORED_CHECK_STATUSES,
        ManualUpdateRequired,
        UpdateError,
        UpdateService,
    )

    try:
        service = UpdateService(Preferences.instance())
        result = service.check(manual=True)
    except ManualUpdateRequired as exc:
        _write(sys.stdout, f"Mise à jour manuelle nécessaire : {exc.manifest.version_text}")
        _write(sys.stdout, exc.manifest.notes_url)
        return 10
    except UpdateError as exc:
        _write(sys.stderr, f"Erreur : {exc}")
        return 1
    except Exception:
        log.exception("Vérification de mise à jour impossible")
        _write(sys.stderr, "Erreur : la vérification des mises à jour a échoué (voir le journal).")
        return 1
    if result is None:
        status = getattr(service, "last_check_status", None)
        if status in IGNORED_CHECK_STATUSES:
            _write(sys.stdout, "Aucune mise à jour retenue : la release publiée a été "
                               "ignorée (date ou version incohérente).")
        else:
            _write(sys.stdout, f"{APP_NAME} {__version__} est à jour.")
        return 0
    _write(sys.stdout, f"Mise à jour disponible : {result.manifest.version_text} "
                       f"(version installée : {result.current_version}).")
    if result.asset is not None:
        _write(sys.stdout, f"Paquet : {result.asset.name} ({format_size(result.asset.size)})")
    _write(sys.stdout, result.manifest.notes_url)
    return 10


def _wait_for_process_exit(pid: int, timeout: float = 30.0) -> bool:
    """Attend la fin du processus parent ; True s'il a disparu, False après le délai."""
    if sys.platform == "win32":
        try:
            import ctypes

            handle = ctypes.windll.kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        except Exception:                                # API indisponible
            return True
        if not handle:
            return True                                  # processus déjà terminé
        try:
            result = ctypes.windll.kernel32.WaitForSingleObject(handle, int(timeout * 1000))
            return result == 0                            # WAIT_OBJECT_0
        except Exception:
            return True
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    deadline = time.monotonic() + timeout
    while True:
        try:
            os.kill(pid, 0)
        except OSError as exc:
            # PermissionError : processus présent mais rattaché à un autre compte.
            if not isinstance(exc, PermissionError):
                return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)


def _windows_message(message: str) -> None:
    """Affiche une erreur native quand Windows n'a plus de fenêtre pour la montrer."""
    if sys.platform != "win32":
        return
    # Une console, même redirigée, a déjà reçu le texte : une boîte modale y bloquerait
    # un processus sans utilisateur pour la fermer (tests, CI, lancement scripté).
    if sys.stderr is not None:
        return
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, message, "Azimut", 0x10)
    except Exception:                                # API indisponible
        log.debug("MessageBoxW indisponible", exc_info=True)


def _record_outcome_status(version: str, status: str, message: str = "") -> None:
    """Écrit le résultat d'une installation sans jamais bloquer le lanceur."""
    try:
        from azimut.core.paths import update_cache_dir
        from azimut.core.updates import write_update_outcome

        write_update_outcome(update_cache_dir(), version, status, message)
    except Exception:                                # le diagnostic ne doit jamais bloquer
        log.debug("Résultat d'installation non enregistré", exc_info=True)


def _record_apply_failure(message: str) -> None:
    """Marque comme échouée une installation qui venait de démarrer, sans jamais bloquer."""
    try:
        from azimut.core.paths import update_cache_dir
        from azimut.core.updates import read_update_outcome, write_update_outcome

        cache = update_cache_dir()
        outcome = read_update_outcome(cache)
        if (outcome and outcome.get("status") == "started"
                and isinstance(outcome.get("version"), str)):
            write_update_outcome(cache, outcome["version"], "failed", message)
    except Exception:                                # le diagnostic ne doit jamais bloquer
        log.debug("Résultat d'installation non mis à jour", exc_info=True)


def _cmd_apply_update(args: list[str]) -> int:
    """Lance l'installeur vérifié après la fermeture d'Azimut (interne Windows)."""
    if len(args) != 4:
        return 2
    try:
        pid = int(args[1])
        size = int(args[2])
        sha256 = args[3].lower()
    except ValueError:
        return 2
    if pid <= 0:
        return 2
    if size <= 0 or len(sha256) != 64 or any(char not in "0123456789abcdef"
                                             for char in sha256):
        return 2
    try:
        from azimut.core.paths import update_cache_dir
        from azimut.core.updates import verify_file

        installer = Path(args[0]).resolve()
        allowed = update_cache_dir().resolve()
        if (not installer.is_file() or installer.suffix.lower() != ".exe"
                or not installer.is_relative_to(allowed)):
            _write(sys.stderr, "Erreur : installeur de mise à jour refusé.")
            return 2
    except OSError:
        return 2
    # Le fichier peut avoir changé depuis le téléchargement : on revérifie son empreinte
    # juste avant de le confier au système.
    if not verify_file(installer, size, sha256):
        _write(sys.stderr, "Erreur : installeur de mise à jour corrompu.")
        _record_apply_failure("apply_source_invalid")
        _windows_message("Le fichier de mise à jour est incomplet ou a changé. "
                         "Relancez Azimut et téléchargez à nouveau la mise à jour.")
        return 2
    starter = getattr(os, "startfile", None)
    if starter is None:
        _record_apply_failure("apply_tool_missing")
        return 2
    if not _wait_for_process_exit(pid):
        _write(sys.stderr, "Erreur : Azimut ne s'est pas fermé ; mise à jour annulée.")
        _record_apply_failure("apply_wait_timeout")
        _windows_message("Azimut ne s'est pas fermé à temps. La mise à jour n'a pas été "
                         "lancée. Fermez Azimut puis relancez la mise à jour.")
        return 1
    lock = None
    try:
        lock, acquired = _acquire_instance_lock()
        if not acquired:
            _write(sys.stderr, "Erreur : Azimut a été relancé pendant l'attente ; "
                               "mise à jour abandonnée.")
            _record_apply_failure("apply_instance_running")
            _windows_message("Azimut a été relancé pendant l'attente. La mise à jour n'a "
                             "pas été lancée.")
            return 1
        # L'attente peut durer 30 s : on revérifie l'empreinte une dernière fois pour fermer la
        # fenêtre entre le contrôle et le lancement.
        if not verify_file(installer, size, sha256):
            _write(sys.stderr, "Erreur : installeur de mise à jour modifié pendant la fermeture d'Azimut.")
            _record_apply_failure("apply_source_invalid")
            _windows_message("Le fichier de mise à jour a changé pendant la fermeture d'Azimut. "
                             "Relancez Azimut et téléchargez à nouveau la mise à jour.")
            return 2
        _release_instance_lock(lock)
        lock = None
        try:
            starter(str(installer))
        except OSError:
            _record_apply_failure("apply_tool_missing")
            _windows_message("L'installeur de mise à jour n'a pas pu être lancé. "
                             "Ouvrez le dossier de téléchargement et lancez-le manuellement.")
            return 1
        return 0
    finally:
        if lock is not None:
            _release_instance_lock(lock)


def _cmd_apply_portable_update(args: list[str]) -> int:
    """Installe une archive portable Windows après la fermeture d'Azimut (interne)."""
    if len(args) not in (7, 8):
        return 2
    no_restart = len(args) == 8
    if no_restart and args[7] != "norestart":
        return 2
    try:
        pid = int(args[1])
        size = int(args[2])
        sha256 = args[3].lower()
        version = args[4]
        target_executable = Path(args[5]).resolve()
        install_root = Path(args[6]).resolve()
    except (ValueError, OSError):
        return 2
    if (pid <= 0 or size <= 0 or len(sha256) != 64
            or any(char not in "0123456789abcdef" for char in sha256)
            or re.fullmatch(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z][0-9A-Za-z.-]*)?", version) is None):
        return 2
    if (target_executable.name.lower() != "azimut.exe"
            or target_executable.parent != install_root
            or not install_root.is_dir() or not target_executable.is_file()):
        return 2
    try:
        from azimut.core.paths import update_cache_dir
        from azimut.core.updates import (
            UpdateError, apply_zip_update, remove_cached_version, verify_file,
        )

        archive = Path(args[0]).resolve()
        cache_root = update_cache_dir()
        allowed = cache_root.resolve()
        if (not archive.is_file() or archive.suffix.lower() != ".zip"
                or not archive.is_relative_to(allowed)):
            _write(sys.stderr, "Erreur : archive portable de mise à jour refusée.")
            return 2
    except OSError:
        return 2
    if not _wait_for_process_exit(pid):
        _write(sys.stderr, "Erreur : Azimut ne s'est pas fermé ; mise à jour annulée.")
        _record_apply_failure("apply_wait_timeout")
        _windows_message("Azimut ne s'est pas fermé à temps. La mise à jour portable n'a "
                         "pas été installée. Fermez Azimut puis relancez la mise à jour.")
        return 1
    lock = None
    try:
        lock, acquired = _acquire_instance_lock()
        if not acquired:
            _write(sys.stderr, "Erreur : Azimut a été relancé pendant l'attente ; "
                               "mise à jour abandonnée.")
            _record_apply_failure("apply_instance_running")
            _windows_message("Azimut a été relancé pendant l'attente. La mise à jour "
                             "portable n'a pas été installée.")
            return 1
        if not verify_file(archive, size, sha256):
            _write(sys.stderr, "Erreur : archive portable modifiée pendant la fermeture d'Azimut.")
            _record_apply_failure("apply_source_invalid")
            return 2
        try:
            new_executable = apply_zip_update(
                archive, target_executable, install_root,
                expected_size=size, expected_sha256=sha256, expected_version=version)
        except UpdateError as exc:
            _write(sys.stderr, f"Erreur : mise à jour portable impossible ({exc.code}).")
            _record_apply_failure(exc.code)
            _windows_message("La mise à jour portable n'a pas pu être installée. "
                             "Ouvrez le dossier et remplacez-le manuellement.")
            return 1
        except Exception:
            log.exception("Mise à jour portable impossible")
            _record_apply_failure("apply_replace_failed")
            return 1
        _record_outcome_status(version, "done")
        remove_cached_version(cache_root, version)
        _release_instance_lock(lock)
        lock = None
        if no_restart:
            # Installation demandée pour la fermeture : Azimut ne se rouvre pas tout seul.
            return 0
        starter = getattr(os, "startfile", None)
        try:
            if starter is not None:
                starter(str(new_executable))
            else:
                import subprocess

                subprocess.Popen([str(new_executable)], close_fds=True)
        except OSError:
            log.exception("Nouvelle version portable non relancée")
        return 0
    finally:
        if lock is not None:
            _release_instance_lock(lock)


def _launch_detached(executable: Path) -> bool:
    """Relance Azimut sans hériter des descripteurs du processus d'aide."""
    import subprocess

    kwargs: dict[str, object] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
        "cwd": str(Path.home()),
    }
    if os.name == "posix":
        kwargs["start_new_session"] = True
    try:
        subprocess.Popen([str(executable)], **kwargs)  # type: ignore[arg-type]
        return True
    except (OSError, ValueError):
        log.exception("Azimut n'a pas pu être relancé : %s", executable)
        return False


def _acquire_instance_lock():
    """Prend le verrou d'instance unique ``azimut.lock`` (Atlas, modules, assistants).

    Retourne ``(verrou, True)`` si le verrou est pris ou indisponible sans bloquer,
    ``(None, False)`` si une autre instance d'Azimut le tient déjà.
    """
    global _current_lock
    try:
        from PySide6.QtCore import QLockFile
        from azimut.core.paths import user_cache_dir

        lock = QLockFile(str(user_cache_dir() / "azimut.lock"))
        if not lock.tryLock(100):
            return None, False
        _current_lock = lock
        return lock, True
    except Exception:
        log.exception("Verrou d'instance indisponible ; poursuite sans verrou")
        return None, True


def _release_instance_lock(lock) -> None:
    global _current_lock
    if lock is None:
        return
    if lock is _current_lock:
        _current_lock = None
    try:
        lock.unlock()
    except Exception:
        log.debug("Verrou d'instance non libéré", exc_info=True)


def release_current_instance_lock() -> bool:
    """Libère le verrou d'instance de ce processus avant de lancer une nouvelle version.

    Retourne True si un verrou a été libéré, False s'il n'y avait rien à libérer.
    """
    global _current_lock
    lock = _current_lock
    _current_lock = None
    if lock is None:
        return False
    try:
        lock.unlock()
        return True
    except Exception:
        log.debug("Verrou d'instance non libéré avant la relance", exc_info=True)
        return False


def _notify_update_ready(path: Path | None, status: str = "ready") -> None:
    """Écrit le marqueur qui permet à l'ancienne fenêtre de se fermer.

    Création exclusive : jamais d'écrasement d'un fichier existant, même si l'option
    interne ``--update-ready`` est lancée à la main. Un échec reste sans conséquence.
    """
    if path is None:
        return
    try:
        marker = Path(path)
        if not marker.is_absolute() or "\x00" in str(marker):
            return
    except (TypeError, ValueError):
        return
    payload = _UPDATE_READY_FAILED if status != "ready" else _UPDATE_READY_OK
    flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL
             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    try:
        fd = os.open(marker, flags, 0o600)
    except OSError:
        return
    try:
        with suppress(OSError):
            os.write(fd, payload)
    finally:
        os.close(fd)


def reacquire_current_instance_lock() -> bool:
    """Reprend le verrou d'instance après l'échec du lancement d'une nouvelle version."""
    if _current_lock is not None:
        return True
    lock, acquired = _acquire_instance_lock()
    return bool(acquired and lock is not None)


def read_update_ready_marker(path: Path | None) -> str | None:
    """Lit le marqueur de la nouvelle version : « ready », « failed » ou None.

    Même contrat que ``_notify_update_ready`` : le marqueur est un petit fichier créé
    dans un dossier privé ; un lien symbolique ou un contenu inattendu est ignoré.
    """
    if path is None:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(Path(path), flags)
    except (OSError, TypeError, ValueError):
        return None
    try:
        data = os.read(fd, 16)
    except OSError:
        return None
    finally:
        os.close(fd)
    if data.startswith(_UPDATE_READY_OK):
        return "ready"
    if data.startswith(_UPDATE_READY_FAILED):
        return "failed"
    return None


def _cmd_apply_package_update(args: list[str]) -> int:
    """Installe un paquet .deb/.rpm vérifié après la fermeture d'Azimut (interne Linux)."""
    if len(args) not in (7, 8):
        return 2
    if len(args) == 8 and args[7] != "downgrade":
        return 2
    downgrade = len(args) == 8
    try:
        pid = int(args[1])
        size = int(args[2])
        sha256 = args[3].lower()
        version = args[4]
        kind = args[5]
        executable = Path(args[6])
    except ValueError:
        return 2
    if (pid <= 0 or size <= 0 or len(sha256) != 64
            or any(char not in "0123456789abcdef" for char in sha256)
            or re.fullmatch(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z][0-9A-Za-z.-]*)?", version) is None
            or kind not in ("deb", "rpm")
            or not executable.is_absolute()):
        return 2
    try:
        from azimut.core.paths import update_cache_dir
        from azimut.core.updates import (
            InstallKind, UpdateError, install_system_package, installed_package_version,
            remove_cached_version, verify_file,
        )

        package = Path(args[0]).resolve()
        cache_root = update_cache_dir()
        allowed = cache_root.resolve()
        if (not package.is_file() or package.suffix.lower() != f".{kind}"
                or not package.is_relative_to(allowed)):
            _write(sys.stderr, "Erreur : paquet de mise à jour refusé.")
            return 2
    except OSError:
        return 2
    if not _wait_for_process_exit(pid):
        _write(sys.stderr, "Erreur : Azimut ne s'est pas fermé ; mise à jour annulée.")
        _record_apply_failure("apply_wait_timeout")
        return 1
    lock = None
    try:
        lock, acquired = _acquire_instance_lock()
        if not acquired:
            _write(sys.stderr, "Erreur : Azimut a été relancé pendant l'attente ; "
                               "mise à jour abandonnée.")
            _record_apply_failure("apply_instance_running")
            return 1

        def relaunch() -> bool:
            nonlocal lock
            _release_instance_lock(lock)
            lock = None
            return _launch_detached(executable)

        # Le fichier peut avoir changé pendant la fermeture d'Azimut : dernière vérification
        # avant de le confier au gestionnaire de paquets.
        if not verify_file(package, size, sha256):
            _write(sys.stderr, "Erreur : paquet de mise à jour modifié pendant la fermeture d'Azimut.")
            _record_apply_failure("apply_source_invalid")
            relaunch()
            return 2
        try:
            install_system_package(package, InstallKind(kind), expected_size=size,
                                   expected_sha256=sha256, downgrade=downgrade)
        except UpdateError as exc:
            _write(sys.stderr, f"Erreur : installation du paquet impossible ({exc.code}).")
            _record_apply_failure(exc.code)
            relaunch()
            return 1
        except Exception:
            log.exception("Installation du paquet de mise à jour impossible")
            _record_apply_failure("apply_package_failed")
            relaunch()
            return 1
        installed = installed_package_version(InstallKind(kind))
        if (installed is not None and installed != version
                and not installed.startswith(f"{version}-")):
            _write(sys.stderr, f"Erreur : version installée inattendue ({installed}).")
            _record_apply_failure("apply_version_mismatch")
            relaunch()
            return 1
        _record_outcome_status(version, "done")
        remove_cached_version(cache_root, version)
        if not relaunch():
            try:
                from azimut.core.paths import update_cache_dir
                from azimut.core.updates import write_update_outcome

                write_update_outcome(update_cache_dir(), version, "failed", "apply_relaunch_failed")
            except Exception:
                log.debug("Résultat de relance non enregistré", exc_info=True)
            return 1
        return 0
    finally:
        if lock is not None:
            _release_instance_lock(lock)


def _cmd_apply_uninstall_inno(args: list[str]) -> int:
    """Lance le désinstalleur Inno après la fermeture d'Azimut (interne Windows)."""
    if len(args) != 3:
        return 2
    try:
        pid = int(args[0])
        root = Path(args[1])
        executable = Path(args[2])
    except (ValueError, OSError):
        return 2
    if pid <= 0 or not root.is_absolute() or not executable.is_absolute():
        return 2
    from azimut.core.updates import InstallKind, InstallTarget
    from azimut.core.updates.uninstall import (
        UninstallError,
        clear_update_downloads,
        launch_inno_uninstaller,
        prepare_uninstall,
    )

    def make_target() -> InstallTarget:
        return InstallTarget(InstallKind.INNO, None, install_path=executable,
                             install_root=root)

    try:
        plan = prepare_uninstall(make_target())
        if plan.method != "inno":
            return 2
    except UninstallError as exc:
        _write(sys.stderr, f"Erreur : désinstallation refusée ({exc.code}).")
        _windows_message("La désinstallation d'Azimut n'a pas pu démarrer. "
                         "Utilisez Paramètres → Applications pour désinstaller Azimut.")
        return 2
    if not _wait_for_process_exit(pid):
        _write(sys.stderr, "Erreur : Azimut ne s'est pas fermé ; désinstallation annulée.")
        _windows_message("Azimut ne s'est pas fermé à temps. La désinstallation n'a pas "
                         "été lancée.")
        return 1
    lock = None
    try:
        lock, acquired = _acquire_instance_lock()
        if not acquired:
            _write(sys.stderr, "Erreur : Azimut a été relancé pendant l'attente ; "
                               "désinstallation abandonnée.")
            _windows_message("Azimut a été relancé pendant l'attente. La désinstallation "
                             "n'a pas été lancée.")
            return 1
        # Les fichiers ont pu changer pendant la fermeture : on revérifie la cible.
        try:
            plan = prepare_uninstall(make_target())
            launch_inno_uninstaller(plan)
        except UninstallError as exc:
            _write(sys.stderr, f"Erreur : désinstallation impossible ({exc.code}).")
            _windows_message("La désinstallation d'Azimut n'a pas pu démarrer. "
                             "Utilisez Paramètres → Applications pour désinstaller Azimut.")
            return 1
        except Exception:
            log.exception("Désinstallation Windows impossible")
            _windows_message("La désinstallation d'Azimut n'a pas pu démarrer. "
                             "Utilisez Paramètres → Applications pour désinstaller Azimut.")
            return 1
        clear_update_downloads()
        return 0
    finally:
        if lock is not None:
            _release_instance_lock(lock)


def _report_already_running() -> None:
    """Signale qu'une instance tourne déjà, même sans console (exécutable fenêtré Windows)."""
    _write(sys.stderr, "Azimut est déjà ouvert.")
    if sys.stderr is not None:
        return
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(None, "Azimut est déjà ouvert.", "Azimut", 0x40)
        except Exception as exc:                      # interface indisponible : le journal reste
            log.debug("Message « déjà ouvert » non affiché : %s", exc)


def _run_atlas(*, force_welcome: bool = False, ready_file: Path | None = None) -> int:
    lock = None
    try:
        from azimut.core.prefs import Preferences
        from azimut.ui.app import create_app, shutdown_ui

        # Une seule instance principale : deux fenêtres écrivent les mêmes préférences,
        # l'historique et les journaux, et peuvent se détruire mutuellement leurs fichiers.
        lock, acquired = _acquire_instance_lock()
        if not acquired and ready_file is not None:
            # Relance après mise à jour : l'ancien processus libère son verrou au moment
            # de nous lancer ; on lui laisse le temps de le faire avant d'abandonner.
            deadline = time.monotonic() + 5.0
            while not acquired and time.monotonic() < deadline:
                time.sleep(0.1)
                lock, acquired = _acquire_instance_lock()
        if not acquired:
            log.warning("Azimut est déjà ouvert : nouveau lancement ignoré")
            _report_already_running()
            _notify_update_ready(ready_file, "failed")
            return 0
        app = create_app([_PROG])
        # Avant la fenêtre principale : la langue et l'apparence choisies s'appliquent
        # déjà à l'Atlas, et un échec de l'accueil (même à l'import) ne bloque jamais
        # le démarrage.
        try:
            from azimut.launcher.welcome_dialog import WelcomeOutcome, show_welcome_if_needed
            if show_welcome_if_needed(Preferences.instance(),
                                      force=force_welcome) is WelcomeOutcome.QUIT:
                # Croix de la fenêtre sur l'accueil : l'utilisateur quitte Azimut.
                _notify_update_ready(ready_file)
                return 0
        except Exception:
            log.exception("Écran d'accueil impossible ; démarrage normal")
        try:
            from azimut.launcher.appimage_setup import propose_appimage_setup
            propose_appimage_setup(Preferences.instance())
        except Exception:
            log.debug("Proposition d'installation de l'AppImage ignorée", exc_info=True)
        # Après create_app() et l'accueil : la langue définitive est installée avant
        # d'importer l'Atlas et les modules (les constantes traduites à l'import en dépendent).
        from azimut.launcher.atlas_window import AtlasWindow
        window = AtlasWindow()
        window.show()
        _notify_update_ready(ready_file)
        code = int(app.exec())
        shutdown_ui(app, window)     # détruit réellement la fenêtre avant la fin de Python
        return code
    except Exception:
        log.exception("Échec du démarrage d'Azimut")
        _notify_update_ready(ready_file, "failed")
        _write(sys.stderr, "Erreur : Azimut n'a pas pu démarrer (voir le journal).")
        return 1
    finally:
        if lock is not None:
            _release_instance_lock(lock)
        release_current_instance_lock()


def _run_module(module_id: str, paths: list[str]) -> int:
    lock = None
    try:
        lock, acquired = _acquire_instance_lock()
        if not acquired:
            log.warning("Azimut est déjà ouvert : lancement du module %s ignoré", module_id)
            _report_already_running()
            return 0
        specs, errors = registry.discover_with_errors()
        spec = next((s for s in specs if s.id == module_id), None)
        if spec is None:
            if module_id in errors:
                _write(sys.stderr, f"Erreur : le module « {module_id} » est indisponible : {errors[module_id]}")
                return 1
            connus = ", ".join(s.id for s in specs) or "aucun"
            _write(sys.stderr, f"Erreur : module inconnu « {module_id} ». "
                               f"Modules disponibles : {connus}. Utilisez --list pour le détail.")
            return 2
        try:
            from azimut.ui.app import run_module

            return int(run_module(spec, [_PROG, *paths]))
        except Exception:
            log.exception("Échec du démarrage du module %s", module_id)
            _write(sys.stderr, f"Erreur : le module « {module_id} » n'a pas pu démarrer (voir le journal).")
            return 1
    finally:
        if lock is not None:
            _release_instance_lock(lock)


def main(argv: list[str] | None = None) -> int:
    """Point d'entrée commun à `main.py` et `python -m azimut`."""
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        return _run_atlas()
    first = args[0]
    if first == "--update-ready":
        if len(args) != 2:
            return 2
        ready = Path(args[1])
        if not ready.is_absolute():
            return 2
        return _run_atlas(ready_file=ready)
    if first == "--welcome":
        return _run_atlas(force_welcome=True)
    if first in ("-h", "--help"):
        _write(sys.stdout, AIDE)
        return 0
    if first == "--version":
        _write(sys.stdout, f"{APP_NAME} {__version__}")
        return 0
    if first == "--list":
        return _cmd_list()
    if first == "--check-updates":
        return _cmd_check_updates()
    if first == "--apply-update":
        return _cmd_apply_update(args[1:])
    if first == "--apply-portable-update":
        return _cmd_apply_portable_update(args[1:])
    if first == "--apply-package-update":
        return _cmd_apply_package_update(args[1:])
    if first == "--apply-uninstall-inno":
        return _cmd_apply_uninstall_inno(args[1:])
    if first == "--selftest":
        from azimut.launcher import selftest

        return int(selftest.run(args[1:]))
    if first.startswith("-"):
        _write(sys.stderr, f"Erreur : option inconnue « {first} ».\n{AIDE}")
        return 2
    return _run_module(first, args[1:])
