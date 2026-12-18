"""Tests : dialogue de mise à jour et contrôleur sans réseau réel."""
from __future__ import annotations

import hashlib
import os
import stat
import sys
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path

from packaging.version import Version

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QMessageBox, QWidget

from azimut.core.prefs import Preferences
from azimut.core.updates import (
    Asset,
    CheckResult,
    InstallKind,
    InstallTarget,
    Manifest,
    UpdateError,
    UpdateService,
)
from azimut.ui.controls import HoldConfirmButton
from azimut.ui.preferences_dialog import PreferencesPage
from azimut.ui.updates_ui import (
    UpdateController,
    UpdateDialog,
    ensure_update_controller,
)

ASSET = Asset(name="Azimut-0.3.0-windows-x64-portable.zip", size=12_345_678,
              sha256="0" * 64)
MANIFEST = Manifest(
    schema=1,
    version=Version("0.3.0"),
    version_text="0.3.0",
    tag="v0.3.0",
    published_at="2026-12-06T12:00:00Z",
    notes_url="https://github.com/Baptousensible/Azimut/releases/tag/v0.3.0",
    assets={"windows-x64-portable": ASSET},
)


def _result(tmp_path: Path, *, asset: Asset | None = ASSET) -> CheckResult:
    target = InstallTarget(InstallKind.PORTABLE, "windows-x64-portable")
    return CheckResult(manifest=MANIFEST, target=target, asset=asset,
                       url="https://github.com/Baptousensible/Azimut/releases/download/v0.3.0/x.zip",
                       current_version="0.2.1")


def _service(tmp_prefs, tmp_path: Path) -> UpdateService:
    return UpdateService(tmp_prefs, target=InstallTarget(
        InstallKind.PORTABLE, "windows-x64-portable"),
        cache_dir=tmp_path / "cache", opener=lambda *_args: None)


def _wait_for(predicate, timeout: float = 3.0) -> bool:
    """Laisse tourner la boucle Qt jusqu'à ce qu'un fil ait livré son signal."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def test_dialog_shows_version_size_and_download_action(tmp_path, tmp_prefs):
    dialog = UpdateDialog(None, _service(tmp_prefs, tmp_path), _result(tmp_path))
    try:
        assert "0.3.0" in dialog.header.subtitle_label.text()
        assert "0.2.1" in dialog.version_label.text()
        assert dialog.download_button.isHidden() is False
        assert dialog.install_button.isHidden() is True
        assert dialog.cancel_button.isHidden() is True
        assert isinstance(dialog.cancel_button, HoldConfirmButton)
        assert "Maintenez" in dialog.cancel_button.toolTip()
    finally:
        dialog.deleteLater()


def test_cancel_button_requires_a_full_hold_to_cancel_download(qapp, tmp_path, tmp_prefs):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    dialog = UpdateDialog(None, _service(tmp_prefs, tmp_path), _result(tmp_path))
    try:
        dialog.show()
        dialog.cancel_button.show()
        dialog.cancel_button._hold_ms = 120
        qapp.processEvents()
        centre = dialog.cancel_button.rect().center()

        QTest.mouseClick(dialog.cancel_button, Qt.MouseButton.LeftButton, pos=centre)
        QTest.qWait(50)
        qapp.processEvents()
        assert dialog.cancel_button.isEnabled()

        QTest.mousePress(dialog.cancel_button, Qt.MouseButton.LeftButton, pos=centre)
        QTest.qWait(260)
        QTest.mouseRelease(dialog.cancel_button, Qt.MouseButton.LeftButton, pos=centre)
        qapp.processEvents()
        assert not dialog.cancel_button.isEnabled()
    finally:
        dialog.close()


def test_dialog_without_a_package_offers_the_release_page(tmp_path, tmp_prefs):
    dialog = UpdateDialog(None, _service(tmp_prefs, tmp_path), _result(tmp_path, asset=None))
    try:
        assert dialog.download_button.isHidden() is True
        assert not dialog.notes_button.isHidden()
        assert "téléchargement" in dialog.notes_button.text()
    finally:
        dialog.deleteLater()


def test_manual_update_dialog_has_no_download_action(tmp_path, tmp_prefs):
    dialog = UpdateDialog(None, _service(tmp_prefs, tmp_path), None,
                          manifest=MANIFEST, manual_required=True)
    try:
        assert dialog.download_button.isHidden() is True
        assert dialog.close_button.isHidden() is False
    finally:
        dialog.deleteLater()


def test_skip_writes_the_preference_and_closes(tmp_path, tmp_prefs):
    dialog = UpdateDialog(None, _service(tmp_prefs, tmp_path), _result(tmp_path))
    try:
        dialog._skip()
        assert tmp_prefs.get("updates.skipped_version") == "0.3.0"
        assert dialog.result() == 0
    finally:
        dialog.deleteLater()


def test_progress_is_converted_to_percent(tmp_path, tmp_prefs):
    dialog = UpdateDialog(None, _service(tmp_prefs, tmp_path), _result(tmp_path))
    try:
        dialog.progress.setRange(0, 0)
        dialog._on_progress(5, 10)
        assert dialog.progress.maximum() == 100
        assert dialog.progress.value() == 50
    finally:
        dialog.deleteLater()


def test_busy_automatic_result_is_deferred_then_opened(qapp, tmp_path, tmp_prefs, monkeypatch):
    import azimut.ui.updates_ui as updates_ui

    shown = []

    class FakeDialog:
        def __init__(self, *_args, **_kwargs):
            shown.append(True)

        def exec(self):
            return 0

    monkeypatch.setattr(updates_ui, "UpdateDialog", FakeDialog)
    busy = [True]
    controller = UpdateController(None, service=_service(tmp_prefs, tmp_path),
                                  busy_provider=lambda: busy[0])
    try:
        controller._on_checked(_result(tmp_path), False)
        assert controller._deferred is not None
        assert controller._deferred_timer.isActive()
        busy[0] = False
        controller._retry_deferred()
        assert shown
    finally:
        controller.deleteLater()


def test_controller_has_a_periodic_check_and_one_priority_queue(qapp, tmp_path, tmp_prefs,
                                                                 monkeypatch):
    import azimut.ui.updates_ui as updates_ui

    shown = []

    class FakeDialog:
        def __init__(self, *_args, **kwargs):
            shown.append(kwargs)

        def exec(self):
            return 0

    monkeypatch.setattr(updates_ui, "UpdateDialog", FakeDialog)
    busy = [True]
    controller = UpdateController(None, service=_service(tmp_prefs, tmp_path),
                                  busy_provider=lambda: busy[0])
    try:
        assert controller._periodic.isActive()
        controller._on_checked(_result(tmp_path), False)
        assert controller._deferred is not None and controller._deferred[0] == "check"
        controller._on_manual(MANIFEST, False)
        assert controller._deferred is not None and controller._deferred[0] == "manual"
        controller._on_checked(_result(tmp_path), False)   # ne doit pas écraser le manuel
        assert controller._deferred is not None and controller._deferred[0] == "manual"
        busy[0] = False
        controller._retry_deferred()
        assert shown and shown[0].get("manual_required") is True
    finally:
        controller.deleteLater()


def test_appimage_download_is_made_executable(tmp_path, tmp_prefs):
    if sys.platform == "win32":
        import pytest

        pytest.skip("bits exécutables POSIX")
    appimage = tmp_path / "Azimut.AppImage"
    appimage.write_bytes(b"appimage")
    appimage.chmod(0o640)
    target = InstallTarget(InstallKind.APPIMAGE, "linux-x64-appimage")
    result = CheckResult(manifest=MANIFEST, target=target, asset=ASSET,
                         url="https://github.com/Baptousensible/Azimut/releases/download/v0.3.0/x.zip",
                         current_version="0.2.1")
    dialog = UpdateDialog(None, _service(tmp_prefs, tmp_path), result)
    try:
        dialog._on_download_finished(str(appimage))
        assert appimage.stat().st_mode & stat.S_IXUSR
    finally:
        dialog.deleteLater()


def test_check_failure_box_offers_retry_and_the_release_page(qapp):
    import azimut.ui.updates_ui as updates_ui

    box, retry, page = updates_ui._check_failure_box(None, "détail du problème")
    try:
        assert box.standardButton(retry) == QMessageBox.StandardButton.Retry
        assert page.text() == updates_ui.QCoreApplication.translate(
            "UpdateDialog", "Ouvrir la page de téléchargement")
        assert "détail du problème" in box.text()
    finally:
        box.deleteLater()


def test_real_failure_box_returns_the_clicked_retry_button(qapp):
    import azimut.ui.updates_ui as updates_ui

    box, retry, _page = updates_ui._check_failure_box(None, "détail du problème")
    try:
        QTimer.singleShot(0, retry.click)
        box.exec()
        assert box.clickedButton() is retry
    finally:
        box.deleteLater()


def test_failed_check_can_open_the_release_page(qapp, tmp_path, tmp_prefs, monkeypatch):
    import azimut.ui.updates_ui as updates_ui
    from azimut.core.updates.manifest import RELEASES_URL

    opened: list[str] = []
    retry, page = object(), object()

    class FakeBox:
        def exec(self) -> int:
            return 0

        def clickedButton(self) -> object:
            return page

        def deleteLater(self) -> None:
            pass

    monkeypatch.setattr(updates_ui, "_check_failure_box",
                        lambda *_args: (FakeBox(), retry, page))
    monkeypatch.setattr(updates_ui.QDesktopServices, "openUrl",
                        lambda url: opened.append(url.toString()))
    controller = UpdateController(None, service=_service(tmp_prefs, tmp_path))
    try:
        controller._on_failed("injoignable", True)
        assert opened == [RELEASES_URL]
    finally:
        controller.deleteLater()


def test_failed_check_can_retry(qapp, tmp_path, tmp_prefs, monkeypatch):
    import azimut.ui.updates_ui as updates_ui

    calls: list[bool] = []
    retry, page = object(), object()

    class FakeBox:
        def exec(self) -> int:
            return 0

        def clickedButton(self) -> object:
            return retry

        def deleteLater(self) -> None:
            pass

    monkeypatch.setattr(updates_ui, "_check_failure_box",
                        lambda *_args: (FakeBox(), retry, page))
    controller = UpdateController(None, service=_service(tmp_prefs, tmp_path))
    monkeypatch.setattr(controller, "check", lambda manual=False: calls.append(manual))
    try:
        controller._on_failed("injoignable", True)
        assert calls == [True]
    finally:
        controller.deleteLater()


def test_automatic_check_can_be_disabled_by_environment(tmp_path, tmp_prefs):
    service = _service(tmp_prefs, tmp_path)
    controller = UpdateController(None, service=service)
    try:
        assert controller.check(manual=False) is False
    finally:
        controller.deleteLater()


def test_automatic_check_does_not_start_when_the_welcome_has_not_been_seen(
        tmp_prefs, tmp_path, monkeypatch):
    monkeypatch.delenv("AZIMUT_NO_UPDATE_CHECK", raising=False)
    controller = UpdateController(None, service=_service(tmp_prefs, tmp_path))
    try:
        assert controller.check(manual=False) is False
    finally:
        controller.deleteLater()


def test_manual_check_during_a_running_check_is_not_lost(tmp_prefs, tmp_path):
    controller = UpdateController(None, service=_service(tmp_prefs, tmp_path))
    try:
        controller._running = True
        assert controller.check(manual=True) is False
        assert controller._take_pending_manual() is True
        assert controller._take_pending_manual() is False
    finally:
        controller.deleteLater()


def test_update_preference_is_saved_by_the_preferences_page(qapp, tmp_prefs, monkeypatch):
    monkeypatch.setattr(Preferences, "instance", classmethod(lambda cls: tmp_prefs))
    page = PreferencesPage()
    try:
        assert page.updates_check.isChecked() is True
        page.updates_check.setChecked(False)
        assert page._has_changes()
        page._save()
        assert tmp_prefs.get("updates.check") is False
    finally:
        page.deleteLater()


def test_install_button_is_reenabled_when_the_treatment_ends(qapp, tmp_path, tmp_prefs):
    busy = [True]
    dialog = UpdateDialog(None, _service(tmp_prefs, tmp_path), _result(tmp_path),
                          busy_provider=lambda: busy[0])
    try:
        dialog._downloaded = tmp_path / "paquet.zip"
        dialog.install_button.show()
        dialog._update_install_availability()
        assert dialog.install_button.isEnabled() is False
        assert dialog._availability_timer.isActive()
        busy[0] = False
        dialog._update_install_availability()
        assert dialog.install_button.isEnabled() is True
        assert not dialog._availability_timer.isActive()
    finally:
        dialog.deleteLater()


def test_install_refuses_a_file_that_changed_after_download(qapp, tmp_path, tmp_prefs,
                                                             monkeypatch):
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning",
                        lambda *_args, **_kwargs: warnings.append(True))
    dialog = UpdateDialog(None, _service(tmp_prefs, tmp_path), _result(tmp_path))
    try:
        changed = tmp_path / "paquet.zip"
        changed.write_bytes(b"pas le bon contenu")
        dialog._downloaded = changed
        dialog._install()
        assert _wait_for(lambda: dialog._downloaded is None)
        assert warnings
    finally:
        dialog.deleteLater()


def test_update_controller_lives_on_the_persistent_owner(qapp):
    owner = QWidget()
    page = QWidget(owner)
    try:
        controller = ensure_update_controller(page)
        assert owner._update_controller is controller
        assert page._update_controller is controller
        assert ensure_update_controller(page) is controller
    finally:
        page.deleteLater()
        owner.deleteLater()


def test_preferences_does_not_create_a_second_controller(qapp, tmp_prefs, monkeypatch):
    import azimut.ui.updates_ui as updates_ui

    created = []

    class FakeController:
        def __init__(self, parent, **_kwargs):
            created.append(parent)
            self.checks = []

        def check(self, manual=False):
            self.checks.append(manual)
            return True

    monkeypatch.setattr(updates_ui, "UpdateController", FakeController)
    monkeypatch.setattr(Preferences, "instance", classmethod(lambda cls: tmp_prefs))
    owner = QWidget()
    page = PreferencesPage(owner)
    try:
        page._check_updates_now()
        page._check_updates_now()
        assert len(created) == 1 and created[0] is owner
        assert owner._update_controller is page._update_controller
        assert page._update_controller.checks == [True, True]
    finally:
        page.deleteLater()
        owner.deleteLater()


def test_install_verifies_off_the_interface_thread(qapp, tmp_path, tmp_prefs, monkeypatch):
    import azimut.ui.updates_ui as updates_ui

    release = threading.Event()
    handed_off: list[bool] = []
    monkeypatch.setattr(updates_ui, "verify_file",
                        lambda *_args: release.wait(2) and True)
    dialog = UpdateDialog(None, _service(tmp_prefs, tmp_path), _result(tmp_path))
    try:
        dialog._downloaded = tmp_path / "paquet.zip"
        dialog.install_button.show()
        monkeypatch.setattr(dialog, "_handoff", lambda: handed_off.append(True))
        dialog._install()
        assert dialog._verifying
        assert not dialog.install_button.isEnabled()
        assert "Vérification" in dialog.status_label.text()
        release.set()
        assert _wait_for(lambda: bool(handed_off))
        assert not dialog._verifying
        assert dialog.install_button.isEnabled()
    finally:
        release.set()
        dialog.deleteLater()


def test_installer_handoff_gives_the_hash_to_the_cli(qapp, tmp_path, tmp_prefs, monkeypatch):
    import azimut.ui.updates_ui as updates_ui

    payload = b"installeur windows"
    asset = Asset(name="Azimut-0.3.0-windows-x64-setup.exe", size=len(payload),
                  sha256=hashlib.sha256(payload).hexdigest())
    manifest = Manifest(
        schema=1, version=Version("0.3.0"), version_text="0.3.0", tag="v0.3.0",
        published_at="2026-12-06T12:00:00Z",
        notes_url="https://github.com/Baptousensible/Azimut/releases/tag/v0.3.0",
        assets={"windows-x64-installer": asset})
    result = CheckResult(
        manifest=manifest,
        target=InstallTarget(InstallKind.INNO, "windows-x64-installer"),
        asset=asset,
        url="https://github.com/Baptousensible/Azimut/releases/download/v0.3.0/x.exe",
        current_version="0.2.1")
    installer = tmp_path / asset.name
    installer.write_bytes(payload)
    calls: dict[str, object] = {}

    def fake_start(program, args):
        calls["argv"] = [program, *args]
        return (True, 1234)

    monkeypatch.setattr(updates_ui.QProcess, "startDetached", fake_start)
    monkeypatch.setattr(updates_ui.QMessageBox, "question",
                        lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(updates_ui.QApplication, "quit", lambda: calls.setdefault("quit", True))
    dialog = UpdateDialog(None, _service(tmp_prefs, tmp_path), result)
    try:
        dialog._downloaded = installer
        dialog._install()
        assert _wait_for(lambda: bool(calls.get("quit")))
        argv = calls["argv"]
        assert argv[-5:] == ["--apply-update", str(installer), str(os.getpid()),
                             str(asset.size), asset.sha256]
    finally:
        dialog.deleteLater()


def test_cancel_button_is_reenabled_after_cancel_and_failure(qapp, tmp_path, tmp_prefs,
                                                            monkeypatch):
    dialog = UpdateDialog(None, _service(tmp_prefs, tmp_path), _result(tmp_path))
    try:
        dialog._cancel_download()
        assert dialog.cancel_button.isEnabled() is False
        dialog._on_download_cancelled()
        monkeypatch.setattr(dialog, "_download_worker", lambda: None)
        dialog._start_download()
        assert dialog.cancel_button.isEnabled() is True
        assert dialog.cancel_button.isHidden() is False
        dialog._thread = None
        dialog._on_download_failed("erreur")
        dialog._start_download()
        assert dialog.cancel_button.isEnabled() is True
    finally:
        dialog.deleteLater()


def test_download_worker_marks_the_file_as_downloaded(tmp_path, tmp_prefs, monkeypatch):
    import azimut.ui.updates_ui as updates_ui

    marked: list[Path] = []
    monkeypatch.setattr(updates_ui, "mark_downloaded", lambda path: marked.append(Path(path)))
    service = _service(tmp_prefs, tmp_path)
    path = tmp_path / "paquet.zip"
    path.write_bytes(b"x")
    monkeypatch.setattr(service, "download", lambda *_args, **_kwargs: path)
    dialog = UpdateDialog(None, service, _result(tmp_path))
    try:
        dialog._download_worker()
        assert marked == [path]
    finally:
        dialog.deleteLater()


def test_rpm_handoff_opens_the_package_in_the_software_center(qapp, tmp_path, tmp_prefs,
                                                              monkeypatch):
    import azimut.ui.updates_ui as updates_ui

    package = tmp_path / "Azimut-0.3.0-linux-x86_64.rpm"
    package.write_bytes(b"rpm")
    asset = Asset(name=package.name, size=3, sha256="0" * 64)
    result = CheckResult(
        manifest=MANIFEST,
        target=InstallTarget(InstallKind.RPM, "linux-x64-rpm"),
        asset=asset,
        url="https://github.com/Baptousensible/Azimut/releases/download/v0.3.0/x.rpm",
        current_version="0.2.1")
    opened: list[str] = []
    monkeypatch.setattr(updates_ui.QMessageBox, "question",
                        lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(updates_ui.QDesktopServices, "openUrl",
                        lambda url: opened.append(url.toLocalFile()) or True)
    dialog = UpdateDialog(None, _service(tmp_prefs, tmp_path), result)
    try:
        dialog._downloaded = package
        dialog._handoff()
        assert len(opened) == 1
        assert Path(opened[0]) == package
    finally:
        dialog.deleteLater()


def test_rpm_handoff_does_nothing_when_the_user_declines(qapp, tmp_path, tmp_prefs, monkeypatch):
    import azimut.ui.updates_ui as updates_ui

    package = tmp_path / "Azimut-0.3.0-linux-x86_64.rpm"
    package.write_bytes(b"rpm")
    asset = Asset(name=package.name, size=3, sha256="0" * 64)
    result = CheckResult(
        manifest=MANIFEST,
        target=InstallTarget(InstallKind.RPM, "linux-x64-rpm"),
        asset=asset,
        url="https://github.com/Baptousensible/Azimut/releases/download/v0.3.0/x.rpm",
        current_version="0.2.1")
    opened: list[str] = []
    monkeypatch.setattr(updates_ui.QMessageBox, "question",
                        lambda *_args, **_kwargs: QMessageBox.StandardButton.No)
    monkeypatch.setattr(updates_ui.QDesktopServices, "openUrl",
                        lambda url: opened.append(url.toLocalFile()) or True)
    dialog = UpdateDialog(None, _service(tmp_prefs, tmp_path), result)
    try:
        dialog._downloaded = package
        dialog._handoff()
        assert opened == []
    finally:
        dialog.deleteLater()


def test_already_skipped_version_does_not_offer_skip_again(tmp_path, tmp_prefs):
    tmp_prefs.set("updates.skipped_version", "0.3.0")
    dialog = UpdateDialog(None, _service(tmp_prefs, tmp_path), _result(tmp_path))
    try:
        assert dialog.skip_button.isHidden() is True
    finally:
        dialog.deleteLater()


def test_core_errors_are_shown_in_the_selected_language(qapp):
    import azimut.ui.updates_ui as updates_ui
    from azimut.core import i18n

    error = UpdateError("message français", code="net_dns")
    assert updates_ui._translated_error(error) == (
        "Le nom du serveur de mises à jour n'a pas pu être trouvé (DNS).")
    i18n.install(qapp, "en")
    try:
        assert updates_ui._translated_error(error) == (
            "The update server name could not be found (DNS).")
        http = UpdateError("x", code="download_http_status", params={"status": 503})
        assert "503" in updates_ui._translated_error(http)
    finally:
        i18n.uninstall(qapp)


def test_linux_package_button_offers_the_software_center(qapp):
    import azimut.ui.updates_ui as updates_ui

    assert updates_ui._install_label(InstallKind.DEB) == "Ouvrir dans le centre de logiciels"
    assert updates_ui._install_label(InstallKind.RPM) == "Ouvrir dans le centre de logiciels"
    assert updates_ui._install_label(InstallKind.TAR) == "Ouvrir le dossier"


def test_controller_deletes_the_dialog_after_closing(qapp, tmp_path, tmp_prefs, monkeypatch):
    import azimut.ui.updates_ui as updates_ui

    events: list[str] = []

    class FakeDialog:
        def __init__(self, *_args, **_kwargs):
            pass

        def exec(self):
            events.append("exec")
            return 0

        def deleteLater(self):
            events.append("delete")

    monkeypatch.setattr(updates_ui, "UpdateDialog", FakeDialog)
    controller = UpdateController(None, service=_service(tmp_prefs, tmp_path))
    try:
        controller._on_checked(_result(tmp_path), True)
        assert events == ["exec", "delete"]
    finally:
        controller.deleteLater()
