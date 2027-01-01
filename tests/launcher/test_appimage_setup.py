"""Tests : proposition d'installation de l'AppImage et bouton des préférences."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import QMessageBox

from azimut.core.updates.launchers import AppImageSetup
from azimut.launcher import appimage_setup


class _FakeMessageBox:
    """Boîte de message minimale : simule le bouton choisi et note les messages."""

    Icon = QMessageBox.Icon
    ButtonRole = QMessageBox.ButtonRole
    choice = "Installer"
    information_messages: list[str] = []
    warning_messages: list[str] = []

    def __init__(self, parent=None):
        self.buttons: dict[str, object] = {}
        self.default = None
        self.escape = None

    def setIcon(self, *_args):
        pass

    def setWindowTitle(self, *_args):
        pass

    def setText(self, *_args):
        pass

    def setInformativeText(self, *_args):
        pass

    def addButton(self, text, role):
        button = {"text": text, "role": role}
        self.buttons[text] = button
        return button

    def setDefaultButton(self, button):
        self.default = button

    def setEscapeButton(self, button):
        self.escape = button

    def exec(self):
        return 0

    def clickedButton(self):
        return self.buttons[self.choice]

    @classmethod
    def information(cls, _parent, _title, message):
        cls.information_messages.append(message)

    @classmethod
    def warning(cls, _parent, _title, message):
        cls.warning_messages.append(message)


def _reset_fake():
    _FakeMessageBox.choice = "Installer"
    _FakeMessageBox.information_messages = []
    _FakeMessageBox.warning_messages = []


def _result(home: Path, *, moved: bool = True, created: bool = True) -> AppImageSetup:
    folder = home / "Applications"
    return AppImageSetup(
        path=folder / "Azimut-0.8.1-linux-x86_64.AppImage",
        stable=folder / "Azimut.AppImage",
        moved=moved,
        desktop_shortcut=home / "Desktop" / "azimut.desktop",
        created_shortcut=created,
    )


def test_proposal_installs_and_remembers_the_answer(qapp, tmp_prefs, tmp_path, monkeypatch):
    _reset_fake()
    monkeypatch.setattr(appimage_setup, "QMessageBox", _FakeMessageBox)
    monkeypatch.setattr(appimage_setup, "setup_needed_now", lambda: True)
    calls: list[str] = []

    def fake_install(_parent=None, *, home=None, announce=True):
        calls.append("install")
        return _result(tmp_path)

    monkeypatch.setattr(appimage_setup, "install_current_appimage", fake_install)
    _FakeMessageBox.choice = "Installer"

    assert appimage_setup.propose_appimage_setup(tmp_prefs) is True
    assert calls == ["install"]
    assert tmp_prefs.get(appimage_setup.APPIMAGE_SETUP_KEY) is True
    assert appimage_setup.proposal_needed(tmp_prefs) is False


def test_proposal_declined_is_not_shown_again(qapp, tmp_prefs, monkeypatch):
    _reset_fake()
    monkeypatch.setattr(appimage_setup, "QMessageBox", _FakeMessageBox)
    monkeypatch.setattr(appimage_setup, "setup_needed_now", lambda: True)
    monkeypatch.setattr(appimage_setup, "install_current_appimage",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(
                            AssertionError("installation inattendue")))
    _FakeMessageBox.choice = "Non merci"

    assert appimage_setup.propose_appimage_setup(tmp_prefs) is False
    assert tmp_prefs.get(appimage_setup.APPIMAGE_SETUP_KEY) is True
    assert appimage_setup.proposal_needed(tmp_prefs) is False


def test_install_current_appimage_announces_success_and_failure(qapp, tmp_path, monkeypatch):
    _reset_fake()
    monkeypatch.setattr(appimage_setup, "QMessageBox", _FakeMessageBox)
    resolution = tmp_path / "Azimut-0.8.1-linux-x86_64.AppImage"
    monkeypatch.setattr(appimage_setup, "current_appimage_file", lambda: resolution)
    monkeypatch.setattr(appimage_setup, "install_appimage",
                        lambda *_args, **_kwargs: _result(tmp_path))

    result = appimage_setup.install_current_appimage()

    assert result is not None
    assert _FakeMessageBox.information_messages == [
        "Azimut a été déplacé dans « {} » et un raccourci a été créé sur le Bureau.".format(
            tmp_path / "Applications")]

    def fail(*_args, **_kwargs):
        raise appimage_setup.AppImageSetupError("disque plein", code="move_failed")

    monkeypatch.setattr(appimage_setup, "install_appimage", fail)

    assert appimage_setup.install_current_appimage() is None
    assert _FakeMessageBox.warning_messages == [
        "L'installation de l'AppImage a échoué : disque plein"]

    partial = AppImageSetup(
        path=tmp_path / "Applications" / "Azimut-0.8.1-linux-x86_64.AppImage",
        stable=tmp_path / "Applications" / "Azimut.AppImage",
        moved=True,
        desktop_shortcut=None,
        created_shortcut=False,
        desktop_error="dossier non modifiable")
    monkeypatch.setattr(appimage_setup, "install_appimage",
                        lambda *_args, **_kwargs: partial)

    assert appimage_setup.install_current_appimage() is partial
    assert _FakeMessageBox.warning_messages[-1] == (
        "Azimut est installé dans « {} », mais le raccourci du Bureau n'a pas pu être créé : "
        "dossier non modifiable".format(tmp_path / "Applications"))


def test_run_atlas_proposes_appimage_setup_after_welcome_and_before_window(
        qapp, monkeypatch):
    from azimut.launcher import atlas_window, cli, welcome_dialog
    from azimut.ui import app as app_module

    events: list[str] = []

    class FakeApp:
        def exec(self):
            return 0

    class FakeWindow:
        def show(self):
            events.append("window")

    monkeypatch.setattr(app_module, "create_app", lambda _argv: FakeApp())
    monkeypatch.setattr(app_module, "shutdown_ui", lambda *_args: None)
    monkeypatch.setattr(welcome_dialog, "show_welcome_if_needed",
                        lambda _prefs, *, force=False: welcome_dialog.WelcomeOutcome.START)
    monkeypatch.setattr(appimage_setup, "propose_appimage_setup",
                        lambda _prefs: events.append("proposal") or False)
    monkeypatch.setattr(atlas_window, "AtlasWindow", FakeWindow)

    assert cli._run_atlas() == 0
    assert events == ["proposal", "window"]


def test_run_atlas_ignores_a_proposal_failure(qapp, monkeypatch):
    from azimut.launcher import atlas_window, cli, welcome_dialog
    from azimut.ui import app as app_module

    events: list[str] = []

    class FakeApp:
        def exec(self):
            return 0

    class FakeWindow:
        def show(self):
            events.append("window")

    def fail_proposal(_prefs):
        raise RuntimeError("dialogue impossible")

    monkeypatch.setattr(app_module, "create_app", lambda _argv: FakeApp())
    monkeypatch.setattr(app_module, "shutdown_ui", lambda *_args: None)
    monkeypatch.setattr(welcome_dialog, "show_welcome_if_needed",
                        lambda _prefs, *, force=False: welcome_dialog.WelcomeOutcome.START)
    monkeypatch.setattr(appimage_setup, "propose_appimage_setup", fail_proposal)
    monkeypatch.setattr(atlas_window, "AtlasWindow", FakeWindow)

    assert cli._run_atlas() == 0
    assert events == ["window"]


def test_preferences_shows_appimage_button_only_when_needed(qapp, monkeypatch):
    from azimut.ui.preferences_dialog import PreferencesPage

    monkeypatch.setattr(appimage_setup, "setup_needed_now", lambda: True)
    page = PreferencesPage()
    assert not page.appimage_install_button.isHidden()
    assert page.appimage_install_button.toolTip()

    monkeypatch.setattr(appimage_setup, "setup_needed_now", lambda: False)
    page = PreferencesPage()
    assert page.appimage_install_button.isHidden()


def test_icon_source_prefers_bundled_hicolor_theme(tmp_path, monkeypatch):
    import struct

    mount = tmp_path / "mount"
    hicolor = mount / "usr" / "share" / "icons" / "hicolor"
    icon = hicolor / "48x48" / "apps" / "azimut.png"
    icon.parent.mkdir(parents=True)
    icon.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR"
                     + struct.pack(">II", 48, 48) + b"\x08\x06\x00\x00\x00")
    legacy = mount / "azimut.png"
    legacy.write_bytes(b"png")
    monkeypatch.setenv("APPDIR", str(mount))
    assert appimage_setup._appimage_icon_source() == hicolor

    # Un dossier hicolor sans icône 48 px valide laisse la place à l'icône racine.
    icon.unlink()
    assert appimage_setup._appimage_icon_source() == legacy
    legacy.unlink()
    assert appimage_setup._appimage_icon_source() is None
    monkeypatch.setenv("APPDIR", "relatif")
    assert appimage_setup._appimage_icon_source() is None
