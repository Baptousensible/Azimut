"""Configuration pytest commune : Qt hors écran, isolation des dossiers utilisateur, fixtures."""
from __future__ import annotations

import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# Aucun test ne contacte GitHub : la vérification automatique est désactivée ; les tests
# du service utilisent un opener simulé.
os.environ["AZIMUT_NO_UPDATE_CHECK"] = "1"

import pytest


@pytest.fixture(autouse=True)
def _isolate_user_dirs(tmp_path_factory, monkeypatch):
    """Aucun test n'écrit dans les vrais dossiers utilisateur ; le singleton Preferences est remis à zéro."""
    home = tmp_path_factory.mktemp("home")
    for var, sub in (("HOME", ""), ("USERPROFILE", ""), ("APPDATA", "AppData/Roaming"),
                     ("XDG_DATA_HOME", ".local/share"), ("XDG_CONFIG_HOME", ".config"),
                     ("XDG_DATA_DIRS", "xdg-data-dirs")):
        monkeypatch.setenv(var, str(home / sub))
    from azimut.core.prefs import Preferences
    monkeypatch.setattr(Preferences, "_instance", None)
    # Le gestionnaire de thème garde un singleton et ses préférences : sans remise à zéro,
    # un test hérite du zoom/style de la machine ou d'un test précédent (couleurs, tailles).
    import contextlib

    with contextlib.suppress(ImportError):
        from azimut.ui.theme import ThemeManager
        monkeypatch.setattr(ThemeManager, "_instance", None)


@pytest.fixture(autouse=True)
def _neutral_system_accessibility(monkeypatch):
    """Les tests ne dépendent pas des réglages d'accessibilité de la machine hôte."""
    from azimut.core import system_accessibility
    for name in ("reduce_motion", "reduce_transparency", "high_contrast", "color_scheme"):
        monkeypatch.setattr(system_accessibility, name, lambda: None)


@pytest.fixture(autouse=True)
def _neutralize_memory_guard(monkeypatch):
    """Les tests ne dépendent pas de la RAM réelle de la machine hôte : garde mémoire inactive par défaut."""
    from azimut.core import sysinfo
    monkeypatch.setattr(sysinfo, "memory_status", lambda: None)


@pytest.fixture(autouse=True)
def _disable_sleep_guard(monkeypatch):
    """Les tests ne doivent jamais retenir la machine éveillée."""
    from azimut.core import power
    monkeypatch.setattr(power, "_guard", power._SleepGuard(factory=lambda: None))


@pytest.fixture(autouse=True)
def _silence_notification_sound(monkeypatch):
    """Aucun test n'ouvre de sortie audio ; les tests du son appellent le module directement."""
    from azimut.ui import notification
    monkeypatch.setattr(notification, "play_notification_sound", lambda: None)


@pytest.fixture(autouse=True)
def _reset_translators():
    """Aucun test n'hérite d'un traducteur installé par create_app() (état global de l'application)."""
    from PySide6.QtCore import QCoreApplication

    from azimut.core import i18n
    app = QCoreApplication.instance()
    if app is not None:
        i18n.uninstall(app)
    yield
    app = QCoreApplication.instance()
    if app is not None:
        i18n.uninstall(app)


@pytest.fixture(autouse=True)
def _destroy_leftover_windows():
    """Ferme les fenêtres laissées par le test, avant que Python ne les libère plus tard.

    Un QWidget encore vivant est détruit par le ramasse-miettes de Python au milieu d'un
    appel Qt d'un autre test ; sous Linux (plateforme offscreen), cette libération
    tardive corrompt la liste des fenêtres de Qt et fait planter
    ``QGuiApplication.topLevelWindows()``. On supprime donc les fenêtres ici, en fin de
    test, quand l'état Qt est encore maîtrisé.
    """
    yield
    from PySide6.QtCore import QCoreApplication, QEvent
    app = QCoreApplication.instance()
    if app is None or not hasattr(app, "topLevelWidgets"):
        return
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    for widget in app.topLevelWidgets():
        try:
            widget.close()
            widget.deleteLater()
        except RuntimeError:                    # objet C++ déjà détruit
            continue
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


@pytest.fixture(scope="session")
def qapp():
    """Application Qt unique (QApplication si QtWidgets est disponible, sinon QCoreApplication)."""
    from PySide6.QtCore import QCoreApplication
    app = QCoreApplication.instance()
    if app is None:
        try:
            from PySide6.QtWidgets import QApplication
            app = QApplication([])
        except ImportError:
            app = QCoreApplication([])
    yield app


@pytest.fixture
def tmp_prefs(qapp, tmp_path_factory):
    """Preferences sur un fichier temporaire."""
    from azimut.core.prefs import Preferences
    return Preferences(tmp_path_factory.mktemp("prefs") / "preferences.json")


_exit_status = 0


def pytest_sessionfinish(session, exitstatus):
    global _exit_status
    _exit_status = int(exitstatus)


def _hard_exit(code: int) -> None:
    """Termine le processus sans laisser Qt détruire ses DLL (plantage à la sortie sous Windows).

    Choix assumé : le code de sortie de pytest est conservé, mais rien après ne s'exécute
    (les greffons qui écrivent au teardown, couverture comprise, ne finalisent pas leur rapport).
    """
    sys.stdout.flush()
    sys.stderr.flush()
    if sys.platform == "win32":
        import ctypes
        kernel32 = ctypes.windll.kernel32
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        kernel32.TerminateProcess.argtypes = (ctypes.c_void_p, ctypes.c_uint)
        kernel32.TerminateProcess(kernel32.GetCurrentProcess(), code)
    os._exit(code)


def pytest_unconfigure(config):
    """S'exécute après le résumé de pytest : Qt peut planter à la destruction de l'interpréteur."""
    if "PySide6.QtWidgets" in sys.modules:
        _hard_exit(_exit_status)
