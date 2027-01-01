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
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox, QWidget

from azimut.core.prefs import Preferences
from azimut.core.updates import (
    Asset,
    AvailableVersion,
    CheckResult,
    InstallKind,
    InstallTarget,
    Manifest,
    UpdateError,
    UpdateService,
    build_asset_url,
    read_pending_install,
    read_update_outcome,
    write_pending_install,
)
from azimut.ui.controls import HoldConfirmButton
from azimut.ui.preferences_dialog import PreferencesPage
from azimut.ui.widgets import LiquidProgressBar
from azimut.ui.updates_ui import (
    OlderVersionsDialog,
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
        cache_dir=tmp_path / "cache", current_version="0.2.1",
        opener=lambda *_args: None)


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
        assert dialog.download_button.text() == "Télécharger maintenant"
        assert dialog.later_button.text() == "Plus tard"
        assert dialog.install_button.isHidden() is True
        assert dialog.install_close_button.isHidden() is True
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


def test_download_progress_has_rounded_ends_at_the_start(qapp, tmp_path, tmp_prefs, monkeypatch):
    """À 2 %, avec le thème, le coin de la piste reste la gouttière : le départ est arrondi.

    La barre native peint un pavé à coins carrés tant que le remplissage est plus
    étroit que deux fois son rayon ; la barre Azimut est découpée par la piste.
    """
    from azimut.ui.theme import ThemeManager, token

    font, sheet, pal = qapp.font(), qapp.styleSheet(), qapp.palette()
    manager = ThemeManager(tmp_prefs)
    monkeypatch.setattr(ThemeManager, "_instance", manager)
    manager.set_style("basic")
    try:
        for theme in ("light", "dark"):
            manager.set_theme(theme)
            manager.apply(qapp)
            dialog = UpdateDialog(None, _service(tmp_prefs, tmp_path), _result(tmp_path))
            try:
                assert isinstance(dialog.progress, LiquidProgressBar)
                dialog.progress.setRange(0, 100)
                dialog.progress.setValue(2)
                dialog.progress.show()
                dialog.show()
                qapp.processEvents()
                image = dialog.progress.grab().toImage()
                corner = image.pixelColor(1, 1)
                fill = image.pixelColor(6, dialog.progress.height() // 2)
                assert corner.name() == token("surface_sunken")
                assert fill.name() != corner.name()
            finally:
                dialog.close()
                dialog.deleteLater()
    finally:
        qapp.setFont(font)
        qapp.setPalette(pal)
        qapp.setStyleSheet(sheet)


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
                        lambda *_args, **_kwargs: release.wait(2) and True)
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
    assert updates_ui._install_label(InstallKind.RPM, auto_apply=True) == "Installer maintenant"
    assert updates_ui._install_label(InstallKind.DEB, auto_apply=True) == "Installer maintenant"
    assert updates_ui._install_label(InstallKind.TAR) == "Ouvrir le dossier"


def _rpm_result(tmp_path: Path, package: Path, *, install_path: Path | None) -> CheckResult:
    body = package.read_bytes() if package.exists() else b"rpm"
    asset = Asset(name=package.name, size=len(body),
                  sha256=hashlib.sha256(body).hexdigest())
    manifest = Manifest(
        schema=1, version=Version("0.3.0"), version_text="0.3.0", tag="v0.3.0",
        published_at="2026-12-06T12:00:00Z",
        notes_url="https://github.com/Baptousensible/Azimut/releases/tag/v0.3.0",
        assets={"linux-x64-rpm": asset})
    return CheckResult(
        manifest=manifest,
        target=InstallTarget(InstallKind.RPM, "linux-x64-rpm",
                             install_path=install_path),
        asset=asset,
        url=build_asset_url(manifest.tag, asset.name),
        current_version="0.2.1")


def test_rpm_auto_handoff_installs_in_app_and_waits_for_new_window(
        qapp, tmp_path, tmp_prefs, monkeypatch):
    import azimut.ui.updates_ui as updates_ui

    package = tmp_path / "Azimut-0.3.0-linux-x86_64.rpm"
    package.write_bytes(b"rpm")
    executable = tmp_path / "Azimut"
    executable.write_bytes(b"binaire")
    result = _rpm_result(tmp_path, package, install_path=executable)
    monkeypatch.setattr(updates_ui, "can_install_package", lambda kind: kind is InstallKind.RPM)

    def no_question(*_args, **_kwargs):
        raise AssertionError("aucune confirmation redondante attendue")

    monkeypatch.setattr(updates_ui.QMessageBox, "question", no_question)
    installed: list[tuple[object, object, bool]] = []

    def fake_install(path, kind, *, expected_size, expected_sha256, downgrade=False):
        installed.append((path, kind, downgrade))

    monkeypatch.setattr(updates_ui, "install_system_package", fake_install)
    monkeypatch.setattr(updates_ui, "installed_package_version", lambda _kind: "0.3.0")
    calls: dict[str, object] = {}

    def fake_start(program, args):
        calls["program"] = program
        calls["args"] = list(args)
        return (True, 4321)

    monkeypatch.setattr(updates_ui.QProcess, "startDetached", fake_start)
    monkeypatch.setattr(updates_ui.QApplication, "quit", lambda: calls.setdefault("quit", True))
    dialog = UpdateDialog(None, _service(tmp_prefs, tmp_path), result)
    try:
        assert dialog._auto_apply is True
        assert dialog.install_button.text() == "Installer maintenant"
        dialog._downloaded = package
        dialog._handoff()
        assert read_update_outcome(tmp_path / "cache")["status"] == "started"
        assert _wait_for(lambda: dialog._restarting)
        assert installed == [(package, InstallKind.RPM, False)]
        assert calls.get("program") == str(executable)
        args = calls["args"]
        assert args and args[0] == "--update-ready" and len(args) == 2
        ready = Path(args[1])
        assert ready.is_absolute() and ready.parent.name.startswith("azimut-update-ready-")
        assert not ready.exists()
        assert not calls.get("quit")
        dialog.reject()
        assert dialog._restarting and not dialog._closing
        ready.write_bytes(b"ready")
        assert _wait_for(lambda: bool(calls.get("quit")))
        assert not ready.parent.exists()
        outcome = read_update_outcome(tmp_path / "cache")
        assert outcome is not None and outcome["status"] == "done"
    finally:
        if dialog._ready_path is not None:
            ready = dialog._ready_path
            import shutil
            shutil.rmtree(ready.parent, ignore_errors=True)
        dialog.deleteLater()


def test_rpm_install_wrong_version_reports_failure_without_restart(
        qapp, tmp_path, tmp_prefs, monkeypatch):
    import azimut.ui.updates_ui as updates_ui

    package = tmp_path / "Azimut-0.3.0-linux-x86_64.rpm"
    package.write_bytes(b"rpm")
    executable = tmp_path / "Azimut"
    executable.write_bytes(b"binaire")
    result = _rpm_result(tmp_path, package, install_path=executable)
    monkeypatch.setattr(updates_ui, "can_install_package", lambda _kind: True)
    monkeypatch.setattr(updates_ui.QMessageBox, "question",
                        lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(updates_ui, "install_system_package", lambda *a, **k: None)
    monkeypatch.setattr(updates_ui, "installed_package_version", lambda _kind: "9.9.9")
    warnings: list[str] = []
    monkeypatch.setattr(updates_ui, "plain_message",
                        lambda *_args: warnings.append(_args[-1]))
    launched: list[object] = []
    monkeypatch.setattr(updates_ui.QProcess, "startDetached",
                        lambda *_args: launched.append(True) or (True, 1))
    dialog = UpdateDialog(None, _service(tmp_prefs, tmp_path), result)
    try:
        dialog._downloaded = package
        dialog._handoff()
        assert _wait_for(lambda: not dialog._applying and bool(warnings))
        assert launched == [] and not dialog._restarting
        assert warnings and "ne correspond pas" in warnings[0]
        outcome = read_update_outcome(tmp_path / "cache")
        assert outcome is not None and outcome["status"] == "failed"
        assert outcome["message"] == "apply_version_mismatch"
    finally:
        dialog.deleteLater()


def test_rpm_auto_handoff_falls_back_to_software_center_without_install_path(
        qapp, tmp_path, tmp_prefs, monkeypatch):
    import azimut.ui.updates_ui as updates_ui

    package = tmp_path / "Azimut-0.3.0-linux-x86_64.rpm"
    package.write_bytes(b"rpm")
    result = _rpm_result(tmp_path, package, install_path=None)
    monkeypatch.setattr(updates_ui.QMessageBox, "question",
                        lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes)
    opened: list[str] = []
    monkeypatch.setattr(updates_ui.QDesktopServices, "openUrl",
                        lambda url: opened.append(url.toLocalFile()) or True)
    dialog = UpdateDialog(None, _service(tmp_prefs, tmp_path), result)
    try:
        dialog._auto_apply = True
        dialog._downloaded = package
        dialog._handoff()
        assert len(opened) == 1 and Path(opened[0]) == package
        outcome = read_update_outcome(tmp_path / "cache")
        assert outcome is not None and outcome["status"] == "started"
    finally:
        dialog.deleteLater()


def test_deb_download_offers_install_now_or_at_close_without_auto_start(
        qapp, tmp_path, tmp_prefs, monkeypatch):
    import azimut.ui.updates_ui as updates_ui

    package = tmp_path / "Azimut-0.3.0-linux-amd64.deb"
    package.write_bytes(b"deb")
    asset = Asset(name=package.name, size=3, sha256=hashlib.sha256(b"deb").hexdigest())
    manifest = Manifest(
        schema=1, version=Version("0.3.0"), version_text="0.3.0", tag="v0.3.0",
        published_at="2026-12-06T12:00:00Z",
        notes_url="https://github.com/Baptousensible/Azimut/releases/tag/v0.3.0",
        assets={"linux-x64-deb": asset})
    result = CheckResult(
        manifest=manifest,
        target=InstallTarget(InstallKind.DEB, "linux-x64-deb", install_path=Path("/usr/bin/azimut")),
        asset=asset,
        url=build_asset_url(manifest.tag, asset.name),
        current_version="0.2.1")
    monkeypatch.setattr(updates_ui, "can_install_package", lambda _kind: True)
    service = _service(tmp_prefs, tmp_path)
    cached = tmp_path / "cache" / "0.3.0" / package.name
    cached.parent.mkdir(parents=True)
    cached.write_bytes(b"deb")
    dialog = UpdateDialog(None, service, result)
    try:
        started: list[bool] = []
        monkeypatch.setattr(dialog, "_install", lambda: started.append(True))
        monkeypatch.setattr(dialog, "_handoff", lambda: started.append(True))
        dialog._on_download_finished(str(cached))
        for _ in range(3):
            QApplication.processEvents()
        assert started == []
        assert dialog.install_button.text() == "Installer maintenant"
        assert dialog.install_close_button.isHidden() is False
        assert dialog.later_button.isHidden() is False and dialog.later_button.isEnabled()
        assert dialog.close_button.isHidden() is True
        # Choisir l'installation à la fermeture programme le paquet vérifié.
        dialog._schedule_at_close()
        pending = service.pending_install()
        assert pending is not None
        assert pending.version_text == "0.3.0" and pending.kind is InstallKind.DEB
        assert pending.path == cached
        assert "fermeture" in dialog.status_label.text()
        assert dialog.close_button.isHidden() is False
        assert dialog.install_button.isHidden() and dialog.install_close_button.isHidden()
    finally:
        dialog.deleteLater()


def test_download_worker_does_not_announce_finished_after_cancel(
        qapp, tmp_path, tmp_prefs, monkeypatch):
    import azimut.ui.updates_ui as updates_ui

    package = tmp_path / "Azimut-0.3.0-linux-amd64.deb"
    package.write_bytes(b"deb")
    service = _service(tmp_prefs, tmp_path)
    monkeypatch.setattr(service, "download", lambda *_args, **_kwargs: package)
    dialog = UpdateDialog(None, service, _result(tmp_path))
    events: list[tuple[str, object]] = []

    def mark_and_cancel(_path: Path) -> None:
        events.append(("marked", None))
        dialog._cancel.set()

    monkeypatch.setattr(updates_ui, "mark_downloaded", mark_and_cancel)
    dialog.downloadFinished.connect(lambda path: events.append(("finished", path)))
    dialog.downloadCancelled.connect(lambda: events.append(("cancelled", None)))
    try:
        dialog._download_worker()
        assert events == [("marked", None), ("cancelled", None)]
    finally:
        dialog.deleteLater()


def test_rpm_without_package_manager_stays_manual(qapp, tmp_path, tmp_prefs, monkeypatch):
    import azimut.ui.updates_ui as updates_ui

    package = tmp_path / "Azimut-0.3.0-linux-x86_64.rpm"
    package.write_bytes(b"rpm")
    result = _rpm_result(tmp_path, package, install_path=Path("/opt/azimut/Azimut"))
    monkeypatch.setattr(updates_ui, "can_install_package", lambda _kind: False)
    dialog = UpdateDialog(None, _service(tmp_prefs, tmp_path), result)
    try:
        assert dialog._auto_apply is False
        assert dialog.install_button.text() == "Ouvrir dans le centre de logiciels"
        assert dialog._can_install_at_close() is False
        dialog._on_download_finished(str(package))
        assert dialog.install_close_button.isHidden() is True
    finally:
        dialog.deleteLater()


def test_manual_check_does_not_say_up_to_date_when_a_release_was_ignored(
        qapp, tmp_path, tmp_prefs, monkeypatch):
    shown: list[str] = []
    monkeypatch.setattr(QMessageBox, "information",
                        lambda _parent, _title, text: shown.append(text))
    service = _service(tmp_prefs, tmp_path)
    service._last_check_status = "ignored_replay"
    controller = UpdateController(None, service=service)
    try:
        controller._on_checked(None, True)
        assert shown and "ignorée" in shown[0] and "est à jour" not in shown[0]
    finally:
        controller.deleteLater()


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


# ── Choix d'une ancienne version ──────────────────────────────────────────
class _OldVersionsService:
    def __init__(self) -> None:
        self.versions: list[AvailableVersion] = []
        self.list_error: Exception | None = None
        self.result: CheckResult | None = None
        self.check_error: Exception | None = None
        self.checked: list[str] = []

    def list_older_versions(self) -> list[AvailableVersion]:
        if self.list_error is not None:
            raise self.list_error
        return list(self.versions)

    def check_older_version(self, version_text: str) -> CheckResult | None:
        self.checked.append(version_text)
        if self.check_error is not None:
            raise self.check_error
        return self.result


def test_older_versions_dialog_lists_and_selects_a_version(qapp, tmp_path):
    service = _OldVersionsService()
    service.versions = [AvailableVersion(Version("0.3.0"), "0.3.0", "v0.3.0",
                                         "2026-12-06T12:00:00Z")]
    result = _result(tmp_path)
    service.result = result
    dialog = OlderVersionsDialog(None, service)
    try:
        assert _wait_for(lambda: dialog.version_combo.count() == 1)
        assert dialog.version_combo.isEnabled()
        assert "0.3.0" in dialog.version_combo.itemText(0)
        assert not dialog.install_button.isHidden()
        assert dialog.install_button.isEnabled()
        dialog._install_selected()
        assert _wait_for(lambda: dialog.selected_result is result)
        assert service.checked == ["0.3.0"]
        assert dialog.result() == QDialog.DialogCode.Accepted
    finally:
        dialog.deleteLater()


def test_older_versions_dialog_handles_network_failure_and_retry(qapp):
    service = _OldVersionsService()
    service.list_error = UpdateError("injoignable", code="net_dns")
    dialog = OlderVersionsDialog(None, service)
    try:
        assert _wait_for(lambda: not dialog.retry_button.isHidden())
        assert "Impossible de charger" in dialog.status_label.text()
        assert "DNS" in dialog.status_label.text()
        assert dialog.install_button.isHidden()
        assert dialog.version_combo.isEnabled() is False
        service.list_error = None
        service.versions = [AvailableVersion(Version("0.3.0"), "0.3.0", "v0.3.0")]
        dialog.retry_button.click()
        assert _wait_for(lambda: dialog.version_combo.count() == 1)
        assert dialog.retry_button.isHidden()
        assert dialog.version_combo.isEnabled()
    finally:
        dialog.deleteLater()


def test_older_versions_dialog_reports_an_empty_list(qapp):
    dialog = OlderVersionsDialog(None, _OldVersionsService())
    try:
        assert _wait_for(lambda: "Aucune version plus ancienne" in dialog.status_label.text())
        assert dialog.install_button.isHidden()
        assert dialog.version_combo.isEnabled() is False
    finally:
        dialog.deleteLater()


def test_older_versions_dialog_reports_a_verification_failure(qapp):
    service = _OldVersionsService()
    service.versions = [AvailableVersion(Version("0.3.0"), "0.3.0", "v0.3.0")]
    service.check_error = UpdateError("aucun paquet", code="release_asset_unavailable")
    dialog = OlderVersionsDialog(None, service)
    try:
        assert _wait_for(lambda: dialog.version_combo.count() == 1)
        dialog._install_selected()
        assert _wait_for(lambda: "Impossible de vérifier" in dialog.status_label.text())
        assert "Aucun paquet" in dialog.status_label.text()
        assert dialog.selected_result is None
        assert dialog.version_combo.isEnabled()
        assert dialog.install_button.isEnabled()
    finally:
        dialog.deleteLater()


def test_preferences_offers_the_old_version_chooser(qapp, tmp_prefs, monkeypatch):
    import azimut.ui.updates_ui as updates_ui
    from types import SimpleNamespace

    monkeypatch.setattr(Preferences, "instance", classmethod(lambda cls: tmp_prefs))
    events: list[object] = []
    service = SimpleNamespace(target=SimpleNamespace(is_store=False,
                                                     asset_key="windows-x64-portable"))
    sentinel = object()

    class FakeController:
        def __init__(self) -> None:
            self.service = service
            self._busy_provider = lambda: False

    class FakeChooser:
        def __init__(self, _parent, svc):
            events.append(("chooser", svc))
            self.selected_result = sentinel

        def exec(self):
            events.append("chooser-exec")
            return QDialog.DialogCode.Accepted

        def deleteLater(self):
            events.append("chooser-delete")

    class FakeDialog:
        def __init__(self, _parent, svc, result, *, busy_provider=None):
            events.append(("update", svc, result, busy_provider))

        def exec(self):
            events.append("update-exec")
            return 0

        def deleteLater(self):
            events.append("update-delete")

    controller = FakeController()
    monkeypatch.setattr(updates_ui, "ensure_update_controller", lambda _widget: controller)
    monkeypatch.setattr(updates_ui, "OlderVersionsDialog", FakeChooser)
    monkeypatch.setattr(updates_ui, "UpdateDialog", FakeDialog)
    owner = QWidget()
    page = PreferencesPage(owner)
    try:
        assert page.old_version_button.text() == "Choisir une ancienne version…"
        page._choose_old_version()
        assert events[0] == ("chooser", service)
        assert ("update", service, sentinel, controller._busy_provider) in events
        assert events[-1] == "update-delete"
    finally:
        page.deleteLater()
        owner.deleteLater()


def test_preferences_explains_when_old_versions_are_unsupported(qapp, tmp_prefs, monkeypatch):
    import azimut.ui.updates_ui as updates_ui
    from types import SimpleNamespace

    monkeypatch.setattr(Preferences, "instance", classmethod(lambda cls: tmp_prefs))
    events: list[object] = []
    messages: list[str] = []
    service = SimpleNamespace(target=SimpleNamespace(is_store=True, asset_key=None))

    class FakeController:
        def __init__(self) -> None:
            self.service = service
            self._busy_provider = None

    class FakeChooser:
        def __init__(self, *_args, **_kwargs):
            events.append("chooser")

    monkeypatch.setattr(updates_ui, "ensure_update_controller", lambda _widget: FakeController())
    monkeypatch.setattr(updates_ui, "OlderVersionsDialog", FakeChooser)
    monkeypatch.setattr(QMessageBox, "information",
                        lambda _parent, _title, text: messages.append(text))
    owner = QWidget()
    page = PreferencesPage(owner)
    try:
        page._choose_old_version()
        assert messages == ["Les anciennes versions ne sont pas proposées pour cette installation."]
        assert events == []
    finally:
        page.deleteLater()
        owner.deleteLater()


def test_downgrade_dialog_explains_it_installs_an_older_version(tmp_path, tmp_prefs):
    old_asset = Asset(name="Azimut-0.2.0-windows-x64-portable.zip", size=ASSET.size,
                      sha256=ASSET.sha256)
    manifest = Manifest(
        schema=1, version=Version("0.2.0"), version_text="0.2.0", tag="v0.2.0",
        published_at="2026-12-01T12:00:00Z",
        notes_url="https://github.com/Baptousensible/Azimut/releases/tag/v0.2.0",
        assets={"windows-x64-portable": old_asset})
    result = CheckResult(
        manifest=manifest,
        target=InstallTarget(InstallKind.PORTABLE, "windows-x64-portable"),
        asset=old_asset,
        url="https://github.com/Baptousensible/Azimut/releases/download/v0.2.0/x.zip",
        current_version="0.4.1")
    dialog = UpdateDialog(None, _service(tmp_prefs, tmp_path), result)
    try:
        assert dialog.is_downgrade is True
        assert "ancienne version" in dialog.windowTitle()
        assert "antérieure" in dialog.header.subtitle_label.text()
        assert dialog.skip_button.isHidden() is True
    finally:
        dialog.deleteLater()


def test_rpm_downgrade_handoff_asks_the_package_manager_to_downgrade(
        qapp, tmp_path, tmp_prefs, monkeypatch):
    import azimut.ui.updates_ui as updates_ui

    package = tmp_path / "Azimut-0.2.0-linux-x86_64.rpm"
    package.write_bytes(b"rpm")
    asset = Asset(name=package.name, size=3, sha256="0" * 64)
    manifest = Manifest(
        schema=1, version=Version("0.2.0"), version_text="0.2.0", tag="v0.2.0",
        published_at="2026-12-01T12:00:00Z",
        notes_url="https://github.com/Baptousensible/Azimut/releases/tag/v0.2.0",
        assets={"linux-x64-rpm": asset})
    executable = tmp_path / "Azimut"
    executable.write_bytes(b"binaire")
    result = CheckResult(
        manifest=manifest,
        target=InstallTarget(InstallKind.RPM, "linux-x64-rpm", install_path=executable),
        asset=asset,
        url="https://github.com/Baptousensible/Azimut/releases/download/v0.2.0/x.rpm",
        current_version="0.4.1")
    monkeypatch.setattr(updates_ui, "can_install_package", lambda _kind: True)
    monkeypatch.setattr(updates_ui.QMessageBox, "question",
                        lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes)
    opened: list[str] = []
    monkeypatch.setattr(updates_ui.QDesktopServices, "openUrl",
                        lambda url: opened.append(url.toLocalFile()) or True)
    downgrades: list[bool] = []

    def fake_install(path, kind, *, expected_size, expected_sha256, downgrade=False):
        downgrades.append(downgrade)

    monkeypatch.setattr(updates_ui, "install_system_package", fake_install)
    monkeypatch.setattr(updates_ui, "installed_package_version", lambda _kind: "0.2.0")
    calls: dict[str, object] = {}

    def fake_start(program, args):
        calls["argv"] = [program, *args]
        return (True, 4321)

    monkeypatch.setattr(updates_ui.QProcess, "startDetached", fake_start)
    monkeypatch.setattr(updates_ui.QApplication, "quit", lambda: calls.setdefault("quit", True))
    dialog = UpdateDialog(None, _service(tmp_prefs, tmp_path), result)
    try:
        assert dialog.is_downgrade is True
        dialog._downloaded = package
        dialog._handoff()
        assert _wait_for(lambda: bool(calls.get("quit")))
        assert downgrades == [True]
        assert opened == []
        # Ancienne version : pas d'option --update-ready (elle la refuserait).
        assert calls["argv"] == [str(executable)]
        assert dialog._ready_path is None
        assert not dialog._restarting and dialog._closing
        assert dialog.result() == QDialog.DialogCode.Accepted
        outcome = read_update_outcome(tmp_path / "cache")
        assert outcome is not None and outcome["status"] == "done"
    finally:
        if dialog._ready_path is not None:
            import shutil
            shutil.rmtree(dialog._ready_path.parent, ignore_errors=True)
        dialog.deleteLater()


def test_new_old_version_error_codes_are_translated(qapp):
    import azimut.ui.updates_ui as updates_ui

    feed = UpdateError("", code="releases_feed_invalid")
    assert updates_ui._translated_error(feed) == "La liste des anciennes versions est illisible."
    asset = UpdateError("", code="release_asset_unavailable")
    assert "Aucun paquet" in updates_ui._translated_error(asset)
    older = UpdateError("", code="release_not_older")
    assert "plus ancienne" in updates_ui._translated_error(older)


# ── Installation programmée à la fermeture ───────────────────────────────
def _small_portable_result(body: bytes = b"zip") -> CheckResult:
    asset = Asset(name="Azimut-0.3.0-windows-x64-portable.zip", size=len(body),
                  sha256=hashlib.sha256(body).hexdigest())
    manifest = Manifest(
        schema=1, version=Version("0.3.0"), version_text="0.3.0", tag="v0.3.0",
        published_at="2026-12-06T12:00:00Z",
        notes_url="https://github.com/Baptousensible/Azimut/releases/tag/v0.3.0",
        assets={"windows-x64-portable": asset})
    target = InstallTarget(InstallKind.PORTABLE, "windows-x64-portable")
    return CheckResult(manifest=manifest, target=target, asset=asset,
                       url=build_asset_url(manifest.tag, asset.name), current_version="0.2.1")


def test_preferences_shows_and_cancels_a_scheduled_install(qapp, tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    cache.mkdir()
    monkeypatch.setattr("azimut.core.paths.update_cache_dir", lambda: cache)
    monkeypatch.setattr("azimut.core.updates.service.update_cache_dir", lambda: cache)
    asset = Asset(name="Azimut-999.0.0-linux-x86_64.rpm", size=3,
                  sha256=hashlib.sha256(b"rpm").hexdigest())
    assert write_pending_install(cache, "999.0.0", asset, InstallKind.RPM,
                                 "linux-x64-rpm", False)
    owner = QWidget()
    page = PreferencesPage(owner)
    try:
        assert page.pending_update_label.isHidden() is False
        assert "999.0.0" in page.pending_update_label.text()
        assert "fermeture" in page.pending_update_label.text()
        assert page.cancel_pending_button.isHidden() is False
        assert page.cancel_pending_button.text() == "Annuler l'installation à la fermeture"
        page._cancel_pending_update()
        assert page.pending_update_label.isHidden() is True
        assert page.cancel_pending_button.isHidden() is True
        assert read_pending_install(cache) is None
        # Un plan créé pendant que la page était ailleurs réapparaît au retour.
        assert write_pending_install(cache, "999.0.0", asset, InstallKind.RPM,
                                     "linux-x64-rpm", False)
        page.refresh()
        assert page.pending_update_label.isHidden() is False
        assert "999.0.0" in page.pending_update_label.text()
        page._cancel_pending_update()
        assert read_pending_install(cache) is None
    finally:
        page.deleteLater()
        owner.deleteLater()


def test_preferences_hides_and_clears_a_stale_scheduled_install(
        qapp, tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    cache.mkdir()
    monkeypatch.setattr("azimut.core.paths.update_cache_dir", lambda: cache)
    monkeypatch.setattr("azimut.core.updates.service.update_cache_dir", lambda: cache)
    asset = Asset(name="Azimut-0.0.1-linux-x86_64.rpm", size=3,
                  sha256=hashlib.sha256(b"rpm").hexdigest())
    # Version antérieure à la version courante : ce plan n'est plus applicable.
    assert write_pending_install(cache, "0.0.1", asset, InstallKind.RPM,
                                 "linux-x64-rpm", False)
    owner = QWidget()
    page = PreferencesPage(owner)
    try:
        assert page.pending_update_label.isHidden() is True
        assert page.cancel_pending_button.isHidden() is True
        assert read_pending_install(cache) is None
    finally:
        page.deleteLater()
        owner.deleteLater()


def test_automatic_check_keeps_a_deferred_manual_notification_when_version_is_scheduled(
        qapp, tmp_path, tmp_prefs):
    service = _service(tmp_prefs, tmp_path)
    result = _small_portable_result()
    cached = tmp_path / "cache" / "0.3.0" / result.asset.name
    cached.parent.mkdir(parents=True)
    cached.write_bytes(b"zip")
    assert service.schedule_install_at_close(result) is True
    controller = UpdateController(None, service=service)
    try:
        controller._deferred = ("manual", result.manifest, True)
        controller._on_checked(result, False)
        assert controller._deferred is not None
        assert controller._deferred[0] == "manual"
        # Une vérification différée de la même version est bien retirée.
        controller._deferred = ("check", result, False)
        controller._on_checked(result, False)
        assert controller._deferred is None
    finally:
        controller.deleteLater()


def test_automatic_check_skips_a_version_scheduled_at_close(
        qapp, tmp_path, tmp_prefs, monkeypatch):
    import azimut.ui.updates_ui as updates_ui

    service = _service(tmp_prefs, tmp_path)
    result = _small_portable_result()
    cached = tmp_path / "cache" / "0.3.0" / result.asset.name
    cached.parent.mkdir(parents=True)
    cached.write_bytes(b"zip")
    assert service.schedule_install_at_close(result) is True
    opened: list[bool] = []

    class FakeDialog:
        def __init__(self, *_args, **_kwargs):
            opened.append(True)

        def exec(self):
            return 0

        def deleteLater(self):
            pass

    monkeypatch.setattr(updates_ui, "UpdateDialog", FakeDialog)
    controller = UpdateController(None, service=service)
    try:
        controller._on_checked(result, False)
        assert opened == []
        controller._on_checked(result, False)
        assert opened == []
        # La vérification manuelle montre toujours la version programmée.
        controller._on_checked(result, True)
        assert opened == [True]
    finally:
        controller.deleteLater()
