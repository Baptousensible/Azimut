"""Tests : bouton « Désinstaller Azimut » des préférences (sans suppression réelle)."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox

from azimut.core.prefs import Preferences
from azimut.core.updates import install as install_mod
from azimut.core.updates import uninstall as uninstall_mod
from azimut.core.updates.install import InstallKind, InstallTarget
from azimut.core.updates.uninstall import UninstallError, UninstallPlan
from azimut.ui import preferences_dialog
from azimut.ui.controls import HoldConfirmButton
from azimut.ui.preferences_dialog import PreferencesPage


@pytest.fixture
def update_cache(tmp_path):
    cache = tmp_path / "update-cache"
    cache.mkdir()
    return cache


@pytest.fixture
def page(qapp, tmp_prefs, monkeypatch, update_cache):
    monkeypatch.setattr(Preferences, "instance", classmethod(lambda cls: tmp_prefs))
    monkeypatch.setattr("azimut.core.paths.update_cache_dir", lambda: update_cache)
    widget = PreferencesPage()
    yield widget
    widget.deleteLater()


class FakeApp:
    quits: list[str] = []

    @staticmethod
    def quit() -> None:
        FakeApp.quits.append("quit")


def test_updates_card_has_uninstall_button(page):
    assert isinstance(page.uninstall_button, HoldConfirmButton)
    assert page.uninstall_button.text() == "Désinstaller Azimut…"
    assert page.uninstall_button.property("kind") == "danger"  # action destructive : rouge
    assert page.uninstall_button.toolTip() == "Maintenez le bouton appuyé pour confirmer."
    assert page.uninstall_button.accessibleDescription() == page.uninstall_button.toolTip()


def test_uninstall_button_requires_a_hold(qapp, tmp_prefs, monkeypatch, update_cache):
    monkeypatch.setattr(Preferences, "instance", classmethod(lambda cls: tmp_prefs))
    monkeypatch.setattr("azimut.core.paths.update_cache_dir", lambda: update_cache)
    calls: list[bool] = []
    monkeypatch.setattr(PreferencesPage, "_uninstall_azimut", lambda _self: calls.append(True))
    widget = PreferencesPage()
    try:
        widget.show()
        qapp.processEvents()
        button = widget.uninstall_button
        button._hold_ms = 120  # durée courte pour le test
        centre = button.rect().center()
        QTest.mouseClick(button, Qt.MouseButton.LeftButton, pos=centre)
        qapp.processEvents()
        assert calls == []  # un clic bref ne désinstalle rien
        QTest.mousePress(button, Qt.MouseButton.LeftButton, pos=centre)
        QTest.qWait(220)
        QTest.mouseRelease(button, Qt.MouseButton.LeftButton, pos=centre)
        qapp.processEvents()
        assert calls == [True]  # un maintien complet déclenche l'action
    finally:
        widget.close()
        widget.deleteLater()


def test_uninstall_unsupported_only_informs(page, monkeypatch):
    messages: list[str] = []
    quit_calls: list[str] = []
    monkeypatch.setattr(uninstall_mod, "prepare_uninstall",
                        lambda _target: (_ for _ in ()).throw(
                            UninstallError("indisponible", code="uninstall_unsupported")))
    monkeypatch.setattr(QMessageBox, "information",
                        lambda _parent, _title, text: messages.append(text))
    monkeypatch.setattr(preferences_dialog, "QApplication", FakeApp)
    FakeApp.quits = quit_calls
    page._uninstall_azimut()
    assert messages and "pas disponible" in messages[0]
    assert quit_calls == []


@pytest.mark.skipif(os.name != "posix", reason="Script de suppression POSIX")
def test_uninstall_appimage_confirms_spawns_removal_and_quits(page, monkeypatch, tmp_path,
                                                               update_cache):
    appimage = tmp_path / "Azimut.AppImage"
    appimage.write_bytes(b"x")
    appimage.chmod(0o755)
    (update_cache / "0.6.0").mkdir()
    (update_cache / "0.6.0" / "Azimut-0.6.0-linux-x86_64.AppImage").write_bytes(b"paquet")
    (update_cache / "last-result.json").write_text("{}", encoding="utf-8")
    target = InstallTarget(InstallKind.APPIMAGE, "linux-x64-appimage", install_path=appimage)
    monkeypatch.setattr(install_mod, "detect_install_target", lambda: target)
    questions: list[str] = []
    monkeypatch.setattr(QMessageBox, "question",
                        lambda _parent, _title, text, *_args: (
                            questions.append(text), QMessageBox.StandardButton.Yes)[1])
    started: list[tuple[str, list[str]]] = []

    class FakeProcess:
        @staticmethod
        def startDetached(program, args):
            started.append((program, args))
            return True, 4321

    quit_calls: list[str] = []
    FakeApp.quits = quit_calls
    monkeypatch.setattr(preferences_dialog, "QProcess", FakeProcess)
    monkeypatch.setattr(preferences_dialog, "QApplication", FakeApp)
    page._uninstall_azimut()
    assert questions and "AppImage" in questions[0]
    assert len(started) == 1
    program, args = started[0]
    assert program == "/bin/sh"
    assert args[-1] == str(appimage.resolve())
    assert list(update_cache.iterdir()) == []
    assert quit_calls == ["quit"]


@pytest.mark.skipif(os.name != "posix", reason="Liens symboliques POSIX")
def test_uninstall_appimage_removes_fixed_alias_link(page, monkeypatch, tmp_path,
                                                     update_cache):
    real = tmp_path / "Azimut-0.6.0-linux-x86_64.AppImage"
    real.write_bytes(b"x")
    real.chmod(0o755)
    alias = tmp_path / "Azimut.AppImage"
    alias.symlink_to(real.name)
    target = InstallTarget(InstallKind.APPIMAGE, "linux-x64-appimage",
                           install_path=real)
    monkeypatch.setattr(install_mod, "detect_install_target", lambda: target)
    monkeypatch.setattr(QMessageBox, "question",
                        lambda *_args: QMessageBox.StandardButton.Yes)
    started: list[tuple[str, list[str]]] = []

    class FakeProcess:
        @staticmethod
        def startDetached(program, args):
            started.append((program, args))
            return True, 4321

    quit_calls: list[str] = []
    FakeApp.quits = quit_calls
    monkeypatch.setattr(preferences_dialog, "QProcess", FakeProcess)
    monkeypatch.setattr(preferences_dialog, "QApplication", FakeApp)
    page._uninstall_azimut()
    assert len(started) == 1
    program, args = started[0]
    assert program == "/bin/sh"
    assert args[-2] == str(real.resolve())
    assert args[-1] == str(alias)
    assert "-L" in args[1]
    assert quit_calls == ["quit"]


def test_uninstall_refuses_while_a_task_is_running(page, monkeypatch):
    prepared: list[object] = []
    monkeypatch.setattr(page, "is_busy", lambda: True, raising=False)
    monkeypatch.setattr(uninstall_mod, "prepare_uninstall", lambda target: prepared.append(target))
    warnings: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning",
                        lambda _parent, _title, text: warnings.append(text))
    quit_calls: list[str] = []
    FakeApp.quits = quit_calls
    monkeypatch.setattr(preferences_dialog, "QApplication", FakeApp)
    page._uninstall_azimut()
    assert warnings and "traitement est en cours" in warnings[0]
    assert prepared == []
    assert quit_calls == []


def test_uninstall_package_success_quits_after_confirmation(page, monkeypatch, update_cache):
    plan = UninstallPlan(InstallKind.RPM, "package", package_name="azimut")
    (update_cache / "0.6.0").mkdir()
    (update_cache / "0.6.0" / "Azimut-0.6.0-linux-x86_64.rpm").write_bytes(b"paquet")
    monkeypatch.setattr(install_mod, "detect_install_target",
                        lambda: InstallTarget(InstallKind.RPM, None))
    monkeypatch.setattr(uninstall_mod, "prepare_uninstall", lambda _target: plan)
    removed: list[UninstallPlan] = []
    monkeypatch.setattr(uninstall_mod, "remove_system_package_plan",
                        lambda p: removed.append(p))
    monkeypatch.setattr(QMessageBox, "question",
                        lambda *_args: QMessageBox.StandardButton.Yes)
    messages: list[str] = []
    monkeypatch.setattr(QMessageBox, "information",
                        lambda _parent, _title, text: messages.append(text))
    quit_calls: list[str] = []
    FakeApp.quits = quit_calls
    monkeypatch.setattr(preferences_dialog, "QApplication", FakeApp)
    page._uninstall_azimut()
    assert removed == [plan]
    assert messages and "désinstallé" in messages[0]
    assert list(update_cache.iterdir()) == []
    assert quit_calls == ["quit"]


def test_uninstall_package_failure_keeps_application_open(page, monkeypatch, update_cache):
    plan = UninstallPlan(InstallKind.DEB, "package", package_name="azimut")
    (update_cache / "0.6.0").mkdir()
    (update_cache / "0.6.0" / "Azimut-0.6.0-linux-x86_64.deb").write_bytes(b"paquet")
    monkeypatch.setattr(install_mod, "detect_install_target",
                        lambda: InstallTarget(InstallKind.DEB, None))
    monkeypatch.setattr(uninstall_mod, "prepare_uninstall", lambda _target: plan)

    def fail(_plan):
        raise UninstallError("refus", code="uninstall_package_auth_cancelled")

    monkeypatch.setattr(uninstall_mod, "remove_system_package_plan", fail)
    monkeypatch.setattr(QMessageBox, "question",
                        lambda *_args: QMessageBox.StandardButton.Yes)
    warnings: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning",
                        lambda _parent, _title, text: warnings.append(text))
    quit_calls: list[str] = []
    FakeApp.quits = quit_calls
    monkeypatch.setattr(preferences_dialog, "QApplication", FakeApp)
    page._uninstall_azimut()
    assert warnings and "refusée ou annulée" in warnings[0]
    assert (update_cache / "0.6.0" / "Azimut-0.6.0-linux-x86_64.deb").is_file()
    assert quit_calls == []


def test_uninstall_store_informs_windows_settings(page, monkeypatch):
    messages: list[str] = []
    monkeypatch.setattr(install_mod, "detect_install_target",
                        lambda: InstallTarget(InstallKind.STORE, None))
    monkeypatch.setattr(QMessageBox, "information",
                        lambda _parent, _title, text: messages.append(text))
    quit_calls: list[str] = []
    FakeApp.quits = quit_calls
    monkeypatch.setattr(preferences_dialog, "QApplication", FakeApp)
    page._uninstall_azimut()
    assert messages and "Microsoft Store" in messages[0]
    assert "Paramètres" in messages[0]
    assert quit_calls == []


def test_uninstall_inno_confirms_and_runs_helper(page, monkeypatch, tmp_path):
    root = tmp_path / "Azimut"
    exe = root / "Azimut.exe"
    plan = UninstallPlan(InstallKind.INNO, "inno", path=root, executable=exe)
    monkeypatch.setattr(install_mod, "detect_install_target",
                        lambda: InstallTarget(InstallKind.INNO, None))
    monkeypatch.setattr(uninstall_mod, "prepare_uninstall", lambda _target: plan)
    questions: list[str] = []
    monkeypatch.setattr(QMessageBox, "question",
                        lambda _parent, _title, text, *_args: (
                            questions.append(text), QMessageBox.StandardButton.Yes)[1])
    started: list[tuple[str, list[str]]] = []

    class FakeProcess:
        @staticmethod
        def startDetached(program, args):
            started.append((program, args))
            return True, 4321

    quit_calls: list[str] = []
    FakeApp.quits = quit_calls
    monkeypatch.setattr(preferences_dialog, "QProcess", FakeProcess)
    monkeypatch.setattr(preferences_dialog, "QApplication", FakeApp)
    page._uninstall_azimut()
    assert questions and "désinstalleur Windows" in questions[0]
    assert len(started) == 1
    program, args = started[0]
    assert program == preferences_dialog.sys.executable
    marker = args.index("--apply-uninstall-inno")
    assert args[marker + 1] == str(os.getpid())
    assert args[marker + 2] == str(root)
    assert args[marker + 3] == str(exe)
    assert quit_calls == ["quit"]


@pytest.mark.skipif(os.name != "posix", reason="Script POSIX")
def test_uninstall_dmg_confirms_and_moves_to_trash(page, monkeypatch, tmp_path):
    root = tmp_path / "Azimut.app"
    plan = UninstallPlan(InstallKind.DMG, "dmg", path=root)
    monkeypatch.setattr(install_mod, "detect_install_target",
                        lambda: InstallTarget(InstallKind.DMG, None))
    monkeypatch.setattr(uninstall_mod, "prepare_uninstall", lambda _target: plan)
    questions: list[str] = []
    monkeypatch.setattr(QMessageBox, "question",
                        lambda _parent, _title, text, *_args: (
                            questions.append(text), QMessageBox.StandardButton.Yes)[1])
    started: list[tuple[str, list[str]]] = []

    class FakeProcess:
        @staticmethod
        def startDetached(program, args):
            started.append((program, args))
            return True, 4321

    quit_calls: list[str] = []
    FakeApp.quits = quit_calls
    monkeypatch.setattr(preferences_dialog, "QProcess", FakeProcess)
    monkeypatch.setattr(preferences_dialog, "QApplication", FakeApp)
    page._uninstall_azimut()
    assert questions and "Corbeille" in questions[0]
    assert len(started) == 1
    program, args = started[0]
    assert program == "/bin/sh"
    assert args[-2] == str(root)
    assert quit_calls == ["quit"]


def test_uninstall_portable_confirms_and_uses_powershell(page, monkeypatch, tmp_path,
                                                         update_cache):
    monkeypatch.setattr(uninstall_mod, "_windows_system32", lambda: tmp_path / "System32")
    root = tmp_path / "Azimut"
    plan = UninstallPlan(InstallKind.PORTABLE, "portable", path=root,
                         executable=root / "Azimut.exe")
    (update_cache / "0.6.0").mkdir()
    (update_cache / "0.6.0" / "Azimut-0.6.0-windows-x64-portable.zip").write_bytes(b"paquet")
    monkeypatch.setattr(install_mod, "detect_install_target",
                        lambda: InstallTarget(InstallKind.PORTABLE, None))
    monkeypatch.setattr(uninstall_mod, "prepare_uninstall", lambda _target: plan)
    questions: list[str] = []
    monkeypatch.setattr(QMessageBox, "question",
                        lambda _parent, _title, text, *_args: (
                            questions.append(text), QMessageBox.StandardButton.Yes)[1])
    started: list[tuple[str, list[str]]] = []

    class FakeProcess:
        @staticmethod
        def startDetached(program, args):
            started.append((program, args))
            return True, 4321

    quit_calls: list[str] = []
    FakeApp.quits = quit_calls
    monkeypatch.setattr(preferences_dialog, "QProcess", FakeProcess)
    monkeypatch.setattr(preferences_dialog, "QApplication", FakeApp)
    page._uninstall_azimut()
    assert questions and "dossier d'installation" in questions[0]
    assert len(started) == 1
    program, args = started[0]
    expected = str(tmp_path / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")
    assert program == expected
    assert os.path.isabs(program)
    assert "-EncodedCommand" in args
    assert list(update_cache.iterdir()) == []
    assert quit_calls == ["quit"]


def test_uninstall_removal_spawn_failure_warns_without_quitting(page, monkeypatch, tmp_path,
                                                               update_cache):
    plan = UninstallPlan(InstallKind.TAR, "tar", path=tmp_path / "Azimut-0.5.0-linux-x86_64")
    (update_cache / "0.6.0").mkdir()
    (update_cache / "0.6.0" / "Azimut-0.6.0-linux-x86_64.tar.gz").write_bytes(b"paquet")
    monkeypatch.setattr(install_mod, "detect_install_target",
                        lambda: InstallTarget(InstallKind.TAR, None))
    monkeypatch.setattr(uninstall_mod, "prepare_uninstall", lambda _target: plan)
    monkeypatch.setattr(QMessageBox, "question",
                        lambda *_args: QMessageBox.StandardButton.Yes)

    class FakeProcess:
        @staticmethod
        def startDetached(program, args):
            return False, 0

    warnings: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning",
                        lambda _parent, _title, text: warnings.append(text))
    quit_calls: list[str] = []
    FakeApp.quits = quit_calls
    monkeypatch.setattr(preferences_dialog, "QProcess", FakeProcess)
    monkeypatch.setattr(preferences_dialog, "QApplication", FakeApp)
    page._uninstall_azimut()
    assert warnings and "manuellement" in warnings[0]
    assert (update_cache / "0.6.0" / "Azimut-0.6.0-linux-x86_64.tar.gz").is_file()
    assert quit_calls == []
