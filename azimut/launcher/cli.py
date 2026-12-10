"""Analyse de la ligne de commande d'Azimut (aucun import Qt au niveau du module)."""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

from azimut import APP_NAME, __version__
from azimut.core.logs import get_logger
from azimut.launcher import registry

log = get_logger(__name__)

_PROG = "azimut-launcher"  # argv[0] factice : jamais un chemin existant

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
    from azimut.core.updates import ManualUpdateRequired, UpdateError, UpdateService

    try:
        result = UpdateService(Preferences.instance()).check(manual=True)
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
        _write(sys.stdout, f"{APP_NAME} {__version__} est à jour.")
        return 0
    _write(sys.stdout, f"Mise à jour disponible : {result.manifest.version_text} "
                       f"(version installée : {result.current_version}).")
    if result.asset is not None:
        _write(sys.stdout, f"Paquet : {result.asset.name} ({format_size(result.asset.size)})")
    _write(sys.stdout, result.manifest.notes_url)
    return 10


def _wait_for_process_exit(pid: int, timeout: float = 30.0) -> None:
    """Attend la fin du processus parent, sans jamais bloquer indéfiniment."""
    if sys.platform == "win32":
        try:
            import ctypes

            handle = ctypes.windll.kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        except Exception:                                # API indisponible
            return
        if handle:
            try:
                ctypes.windll.kernel32.WaitForSingleObject(handle, int(timeout * 1000))
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        return
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except OSError:
            return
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
        _windows_message("Le fichier de mise à jour est incomplet ou a changé. "
                         "Relancez Azimut et téléchargez à nouveau la mise à jour.")
        return 2
    starter = getattr(os, "startfile", None)
    if starter is None:
        return 2
    _wait_for_process_exit(pid)
    # L'attente peut durer 30 s : on revérifie l'empreinte une dernière fois pour fermer la
    # fenêtre entre le contrôle et le lancement.
    if not verify_file(installer, size, sha256):
        _write(sys.stderr, "Erreur : installeur de mise à jour modifié pendant la fermeture d'Azimut.")
        _windows_message("Le fichier de mise à jour a changé pendant la fermeture d'Azimut. "
                         "Relancez Azimut et téléchargez à nouveau la mise à jour.")
        return 2
    try:
        starter(str(installer))
    except OSError:
        _windows_message("L'installeur de mise à jour n'a pas pu être lancé. "
                         "Ouvrez le dossier de téléchargement et lancez-le manuellement.")
        return 1
    return 0


def _run_atlas(*, force_welcome: bool = False) -> int:
    try:
        from azimut.core.prefs import Preferences
        from azimut.launcher.atlas_window import AtlasWindow
        from azimut.ui.app import create_app, shutdown_ui

        app = create_app([_PROG])
        # Avant la fenêtre principale : la langue et l'apparence choisies s'appliquent
        # déjà à l'Atlas, et un échec de l'accueil (même à l'import) ne bloque jamais
        # le démarrage.
        try:
            from azimut.launcher.welcome_dialog import WelcomeOutcome, show_welcome_if_needed
            if show_welcome_if_needed(Preferences.instance(),
                                      force=force_welcome) is WelcomeOutcome.QUIT:
                # Croix de la fenêtre sur l'accueil : l'utilisateur quitte Azimut.
                return 0
        except Exception:
            log.exception("Écran d'accueil impossible ; démarrage normal")
        window = AtlasWindow()
        window.show()
        code = int(app.exec())
        shutdown_ui(app, window)     # détruit réellement la fenêtre avant la fin de Python
        return code
    except Exception:
        log.exception("Échec du démarrage d'Azimut")
        _write(sys.stderr, "Erreur : Azimut n'a pas pu démarrer (voir le journal).")
        return 1


def _run_module(module_id: str, paths: list[str]) -> int:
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
    from azimut.ui.app import run_module

    return int(run_module(spec, [_PROG, *paths]))


def main(argv: list[str] | None = None) -> int:
    """Point d'entrée commun à `main.py` et `python -m azimut`."""
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        return _run_atlas()
    first = args[0]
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
    if first == "--selftest":
        from azimut.launcher import selftest

        return int(selftest.run(args[1:]))
    if first.startswith("-"):
        _write(sys.stderr, f"Erreur : option inconnue « {first} ».\n{AIDE}")
        return 2
    return _run_module(first, args[1:])
