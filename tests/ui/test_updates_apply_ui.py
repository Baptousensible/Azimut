"""Tests : résultat de mise à jour affiché et application automatique depuis l'UI."""
from __future__ import annotations

import hashlib
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path

import pytest
from packaging.version import Version

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from azimut.core.updates import (
    Asset,
    CheckResult,
    InstallKind,
    InstallTarget,
    Manifest,
    UpdateService,
    read_pending_install,
    read_update_outcome,
    write_update_outcome,
)
from azimut.core.updates.apply import UpdateApplyError
from azimut.core.updates.manifest import build_asset_url
from azimut.ui import updates_ui
from azimut.ui.updates_ui import (
    ScheduledInstallDialog,
    UpdateController,
    UpdateDialog,
    run_pending_update_on_close,
)

BODY = b"nouvelle version appimage" * 512
OLD_BODY = b"ancienne version appimage"


def _wait_for(predicate, timeout: float = 3.0) -> bool:
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def _service(tmp_prefs, tmp_path: Path, *, current: str = "0.2.1",
             target: InstallTarget | None = None) -> UpdateService:
    return UpdateService(
        tmp_prefs,
        target=target or InstallTarget(InstallKind.PORTABLE, "windows-x64-portable"),
        cache_dir=tmp_path / "cache",
        current_version=current,
        opener=lambda *_args: None,
    )


def _appimage_result(tmp_path: Path, target_path: Path) -> tuple[CheckResult, Manifest]:
    asset = Asset(name="Azimut-0.3.0-linux-x86_64.AppImage", size=len(BODY),
                  sha256=hashlib.sha256(BODY).hexdigest())
    manifest = Manifest(
        schema=1, version=Version("0.3.0"), version_text="0.3.0", tag="v0.3.0",
        published_at="2026-12-06T12:00:00Z",
        notes_url="https://github.com/Baptousensible/Azimut/releases/tag/v0.3.0",
        assets={"linux-x64-appimage": asset})
    target = InstallTarget(InstallKind.APPIMAGE, "linux-x64-appimage",
                           install_path=target_path)
    result = CheckResult(
        manifest=manifest, target=target, asset=asset,
        url=build_asset_url(manifest.tag, asset.name), current_version="0.2.1")
    return result, manifest


def test_controller_shows_done_outcome_once_and_clears(tmp_path, tmp_prefs, monkeypatch):
    shown: list[tuple[str, str]] = []
    monkeypatch.setattr(QMessageBox, "information",
                        lambda _parent, title, text: shown.append((title, text)))
    service = _service(tmp_prefs, tmp_path)
    write_update_outcome(tmp_path / "cache", "0.3.0", "done",
                         now=__import__("datetime").datetime.now(__import__("datetime").timezone.utc))
    controller = UpdateController(None, service=service)
    try:
        controller.show_pending_outcome()
        assert len(shown) == 1
        assert "0.3.0" in shown[0][1] and "maintenant" in shown[0][1]
        assert read_update_outcome(tmp_path / "cache") is None
        controller.show_pending_outcome()
        assert len(shown) == 1
    finally:
        controller.deleteLater()


def test_controller_detects_updated_version_after_started_outcome(tmp_path, tmp_prefs, monkeypatch):
    shown: list[str] = []
    monkeypatch.setattr(QMessageBox, "information",
                        lambda _parent, _title, text: shown.append(text))
    service = _service(tmp_prefs, tmp_path, current="0.3.0")
    write_update_outcome(tmp_path / "cache", "0.3.0", "started",
                         now=__import__("datetime").datetime.now(__import__("datetime").timezone.utc))
    controller = UpdateController(None, service=service)
    try:
        controller.show_pending_outcome()
        assert shown and "maintenant" in shown[0]
        assert "lancée" not in shown[0]
    finally:
        controller.deleteLater()


def test_controller_shows_failure_outcome_with_detail(qapp, tmp_path, tmp_prefs, monkeypatch):
    shown: list[tuple[Qt.TextFormat, str]] = []

    def fake_exec(box):
        shown.append((box.textFormat(), box.text()))
        return QMessageBox.StandardButton.Ok

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    service = _service(tmp_prefs, tmp_path)
    write_update_outcome(tmp_path / "cache", "0.3.0", "failed",
                         "disque plein <a href='file:///x'>ici</a>",
                         now=__import__("datetime").datetime.now(__import__("datetime").timezone.utc))
    controller = UpdateController(None, service=service)
    try:
        controller.show_pending_outcome()
        assert shown and shown[0][0] == Qt.TextFormat.PlainText
        assert "0.3.0" in shown[0][1] and "disque plein" in shown[0][1]
        assert "<a href='file:///x'>ici</a>" in shown[0][1]
        assert read_update_outcome(tmp_path / "cache") is None
    finally:
        controller.deleteLater()


def test_controller_translates_error_code_from_outcome(qapp, tmp_path, tmp_prefs, monkeypatch):
    shown: list[str] = []

    def fake_exec(box):
        assert box.textFormat() == Qt.TextFormat.PlainText
        shown.append(box.text())
        return QMessageBox.StandardButton.Ok

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    service = _service(tmp_prefs, tmp_path)
    write_update_outcome(tmp_path / "cache", "0.3.0", "failed", "apply_replace_failed",
                         now=__import__("datetime").datetime.now(__import__("datetime").timezone.utc))
    controller = UpdateController(None, service=service)
    try:
        controller.show_pending_outcome()
        assert shown and "apply_replace_failed" not in shown[0]
    finally:
        controller.deleteLater()


def test_dialog_auto_handoff_for_windows_portable(tmp_path, tmp_prefs, monkeypatch):
    install_root = tmp_path / "Azimut"
    install_root.mkdir()
    target = install_root / "Azimut.exe"
    target.write_bytes(b"old")
    downloaded = tmp_path / "update.zip"
    downloaded.write_bytes(b"zip")
    asset = Asset(name="Azimut-0.3.0-windows-x64-portable.zip", size=3,
                  sha256="0" * 64)
    manifest = Manifest(
        schema=1, version=Version("0.3.0"), version_text="0.3.0", tag="v0.3.0",
        published_at="2026-12-06T12:00:00Z",
        notes_url="https://github.com/Baptousensible/Azimut/releases/tag/v0.3.0",
        assets={"windows-x64-portable": asset})
    result = CheckResult(
        manifest=manifest,
        target=InstallTarget(InstallKind.PORTABLE, "windows-x64-portable",
                             install_path=target, install_root=install_root),
        asset=asset, url=build_asset_url(manifest.tag, asset.name), current_version="0.2.1")
    monkeypatch.setattr(updates_ui.sys, "platform", "win32")
    monkeypatch.setattr(QMessageBox, "question",
                        lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes)
    launched: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(
        updates_ui.QProcess, "startDetached",
        lambda program, args: (launched.append((program, list(args))) or True, 1))
    monkeypatch.setattr(updates_ui.QApplication, "quit", lambda: None)
    dialog = UpdateDialog(None, _service(tmp_prefs, tmp_path), result)
    try:
        assert dialog._auto_apply is True
        dialog._downloaded = downloaded
        dialog._handoff()
        assert launched
        args = launched[0][1]
        assert "--apply-portable-update" in args
        assert str(target) in args and str(install_root) in args
        outcome = read_update_outcome(tmp_path / "cache")
        assert outcome is not None and outcome["status"] == "started"
    finally:
        dialog.deleteLater()


def test_dialog_auto_applies_appimage_and_records_done(tmp_path, tmp_prefs, monkeypatch):
    target_path = tmp_path / "Azimut.AppImage"
    target_path.write_bytes(OLD_BODY)
    launched: list[tuple[str, list[str]]] = []

    def fake_start(path, args):
        launched.append((path, list(args)))
        return (True, 1)

    monkeypatch.setattr(updates_ui.QProcess, "startDetached", fake_start)
    quit_calls: list[bool] = []
    monkeypatch.setattr(updates_ui.QApplication, "quit", lambda: quit_calls.append(True))
    downloaded = tmp_path / "cache" / "0.3.0" / "Azimut-0.3.0-linux-x86_64.AppImage"
    downloaded.parent.mkdir(parents=True)
    downloaded.write_bytes(BODY)
    result, _manifest = _appimage_result(tmp_path, target_path)
    service = _service(tmp_prefs, tmp_path)
    dialog = UpdateDialog(None, service, result)
    try:
        assert dialog._auto_apply is True
        assert dialog.install_button.text() == "Installer maintenant"
        dialog._downloaded = downloaded
        dialog._start_apply()
        assert _wait_for(lambda: dialog._restarting)
        renamed = tmp_path / "Azimut-0.3.0-linux-x86_64.AppImage"
        assert renamed.read_bytes() == BODY
        assert os.access(renamed, os.X_OK)
        if os.name == "posix":
            # L'ancien nom fixe devient un lien vers la nouvelle version.
            assert target_path.is_symlink()
            assert target_path.resolve() == renamed.resolve()
        else:
            assert not target_path.exists()
        assert len(launched) == 1
        program, args = launched[0]
        assert program == str(renamed.resolve())
        assert args and args[0] == "--update-ready" and len(args) == 2
        ready = Path(args[1])
        assert ready.is_absolute() and ready.parent.name.startswith("azimut-update-ready-")
        assert not downloaded.parent.exists()
        outcome = read_update_outcome(tmp_path / "cache")
        assert outcome is not None and outcome["status"] == "done"
        # L'ancienne fenêtre reste ouverte tant que la nouvelle n'a pas affiché la sienne.
        assert not quit_calls and dialog._restarting
        dialog.reject()
        assert dialog._restarting and not dialog._closing
        ready.write_bytes(b"ready")
        assert _wait_for(lambda: bool(quit_calls))
        assert not ready.parent.exists()
    finally:
        if dialog._ready_path is not None:
            import shutil
            shutil.rmtree(dialog._ready_path.parent, ignore_errors=True)
        dialog.deleteLater()


@pytest.mark.skipif(os.name != "posix", reason="script POSIX")
def test_dialog_restart_waits_for_a_real_child_ready_marker(tmp_path, tmp_prefs, monkeypatch):
    script = tmp_path / "nouvelle-version.sh"
    script.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--update-ready" ]; then printf ready > "$2"; fi\n',
        encoding="utf-8")
    script.chmod(0o755)
    target_path = tmp_path / "Azimut.AppImage"
    target_path.write_bytes(OLD_BODY)
    result, _manifest = _appimage_result(tmp_path, target_path)
    dialog = UpdateDialog(None, _service(tmp_prefs, tmp_path), result)
    quits: list[bool] = []
    monkeypatch.setattr(updates_ui.QApplication, "quit", lambda: quits.append(True))
    try:
        dialog._restart_after_update(str(script))
        ready = dialog._ready_path
        assert ready is not None and dialog._restarting
        assert _wait_for(lambda: bool(quits), timeout=5.0)
        assert not ready.parent.exists()
    finally:
        if dialog._ready_path is not None:
            import shutil
            shutil.rmtree(dialog._ready_path.parent, ignore_errors=True)
        dialog.deleteLater()


@pytest.mark.skipif(os.name != "posix", reason="script POSIX")
def test_dialog_restart_accepts_modal_dialog_and_stops_blocking_close(
        qapp, tmp_path, tmp_prefs, monkeypatch):
    script = tmp_path / "nouvelle-version.sh"
    script.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--update-ready" ]; then printf ready > "$2"; fi\n',
        encoding="utf-8")
    script.chmod(0o755)
    target_path = tmp_path / "Azimut.AppImage"
    target_path.write_bytes(OLD_BODY)
    result, _manifest = _appimage_result(tmp_path, target_path)
    dialog = UpdateDialog(None, _service(tmp_prefs, tmp_path), result)
    quits: list[bool] = []
    info: list[str] = []
    timed_out: list[bool] = []
    monkeypatch.setattr(updates_ui.QApplication, "quit", lambda: quits.append(True))
    monkeypatch.setattr(updates_ui.QMessageBox, "information",
                        lambda _parent, _title, text: info.append(text))
    watchdog = QTimer()
    watchdog.setSingleShot(True)

    def bail():
        timed_out.append(True)
        QApplication.exit(1)

    watchdog.timeout.connect(bail)
    watchdog.start(3000)
    try:
        def launch():
            dialog._restart_after_update(str(script))
            assert dialog._restarting
            dialog.reject()
            assert dialog._restarting and not dialog._closing

        QTimer.singleShot(0, launch)
        code = dialog.exec()
        watchdog.stop()
        assert not timed_out
        assert not info
        assert code == QDialog.DialogCode.Accepted
        assert quits == [True]
        assert not dialog._restarting and dialog._closing
        assert dialog.result() == QDialog.DialogCode.Accepted
    finally:
        watchdog.stop()
        if dialog._ready_path is not None:
            import shutil
            shutil.rmtree(dialog._ready_path.parent, ignore_errors=True)
        dialog.deleteLater()


def test_dialog_restart_of_an_older_version_skips_the_ready_option(
        qapp, tmp_path, tmp_prefs, monkeypatch):
    target_path = tmp_path / "Azimut.AppImage"
    target_path.write_bytes(OLD_BODY)
    result, _manifest = _appimage_result(tmp_path, target_path)
    dialog = UpdateDialog(None, _service(tmp_prefs, tmp_path), result)
    dialog.is_downgrade = True
    launched: list[tuple[str, list[str]]] = []
    quits: list[bool] = []

    def fake_start(path, args):
        launched.append((path, list(args)))
        return (True, 1)

    monkeypatch.setattr(updates_ui.QProcess, "startDetached", fake_start)
    monkeypatch.setattr(updates_ui.QApplication, "quit", lambda: quits.append(True))
    try:
        dialog._restart_after_update(str(target_path))
        assert launched == [(str(target_path), [])]
        assert quits == [True]
        assert dialog._ready_path is None
        assert not dialog._restart_timer
    finally:
        dialog.deleteLater()


def test_appimage_install_skips_the_redundant_preverification(
        qapp, tmp_path, tmp_prefs, monkeypatch):
    target_path = tmp_path / "Azimut.AppImage"
    target_path.write_bytes(OLD_BODY)
    result, _manifest = _appimage_result(tmp_path, target_path)
    dialog = UpdateDialog(None, _service(tmp_prefs, tmp_path), result)
    handed: list[bool] = []
    monkeypatch.setattr(updates_ui, "verify_file",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(
                            AssertionError("relecture redondante")))
    try:
        dialog._downloaded = tmp_path / "paquet.AppImage"
        monkeypatch.setattr(dialog, "_handoff", lambda: handed.append(True))
        dialog._install()
        assert handed == [True]
        assert not dialog._verifying
    finally:
        dialog.deleteLater()


def test_dialog_apply_progress_updates_status_and_bar(qapp, tmp_path, tmp_prefs):
    target_path = tmp_path / "Azimut.AppImage"
    target_path.write_bytes(OLD_BODY)
    result, _manifest = _appimage_result(tmp_path, target_path)
    dialog = UpdateDialog(None, _service(tmp_prefs, tmp_path), result)
    try:
        dialog._applying = True
        dialog.progress.show()
        dialog._on_apply_progress("verify", 50, 100)
        assert "Vérification" in dialog.status_label.text()
        assert dialog.progress.maximum() == 100 and dialog.progress.value() == 50
        dialog._on_apply_progress("copy", 50, 100)
        assert "Copie des fichiers" in dialog.status_label.text()
        assert 0 < dialog.progress.value() <= 85
        dialog._on_apply_progress("extract", 100, 100)
        assert "Extraction des fichiers" in dialog.status_label.text()
        assert dialog.progress.value() == 88
        dialog._on_apply_progress("sync", 0, 0)
        assert dialog.progress.minimum() == 0 and dialog.progress.maximum() == 0
        # Un retour en arrière d'étape ne fait jamais reculer la barre.
        dialog._on_apply_progress("copy", 10, 100)
        assert dialog.progress.maximum() == 100 and dialog.progress.value() == 88
        dialog._on_apply_progress("verify_installed", 100, 100)
        assert dialog.progress.value() == 100
    finally:
        dialog.deleteLater()


def test_dialog_restart_failed_marker_allows_closing(qapp, tmp_path, tmp_prefs, monkeypatch):
    target_path = tmp_path / "Azimut.AppImage"
    target_path.write_bytes(OLD_BODY)
    result, _manifest = _appimage_result(tmp_path, target_path)
    dialog = UpdateDialog(None, _service(tmp_prefs, tmp_path), result)
    info: list[str] = []
    quits: list[bool] = []
    reacquired: list[bool] = []
    monkeypatch.setattr(updates_ui.QProcess, "startDetached", lambda *_a: (True, 1))
    monkeypatch.setattr(updates_ui.QApplication, "quit", lambda: quits.append(True))
    monkeypatch.setattr(updates_ui.QMessageBox, "information",
                        lambda _parent, _title, text: info.append(text))
    monkeypatch.setattr(updates_ui.launcher_cli, "release_current_instance_lock",
                        lambda: True)
    monkeypatch.setattr(updates_ui.launcher_cli, "reacquire_current_instance_lock",
                        lambda: reacquired.append(True) or True)
    try:
        dialog._restart_after_update(str(target_path))
        assert dialog._restarting and dialog._ready_path is not None
        ready = dialog._ready_path
        assert ready.parent.is_dir()
        ready.write_bytes(b"failed")
        dialog._poll_restart_ready()
        assert not dialog._restarting
        assert not ready.parent.exists()
        assert quits == []
        assert info and "Redémarrez Azimut" in info[0]
        assert reacquired == [True]
        assert dialog.close_button.isEnabled()
        dialog.reject()
        assert dialog._closing
    finally:
        if dialog._ready_path is not None:
            import shutil
            shutil.rmtree(dialog._ready_path.parent, ignore_errors=True)
        dialog.deleteLater()


def test_dialog_restart_detects_an_exited_new_process(qapp, tmp_path, tmp_prefs, monkeypatch):
    target_path = tmp_path / "Azimut.AppImage"
    target_path.write_bytes(OLD_BODY)
    result, _manifest = _appimage_result(tmp_path, target_path)
    dialog = UpdateDialog(None, _service(tmp_prefs, tmp_path), result)
    info: list[str] = []
    quits: list[bool] = []
    monkeypatch.setattr(updates_ui.QApplication, "quit", lambda: quits.append(True))
    monkeypatch.setattr(updates_ui.QMessageBox, "information",
                        lambda _parent, _title, text: info.append(text))
    monkeypatch.setattr(updates_ui.os, "waitpid",
                        lambda pid, _flags: (pid, 0), raising=False)
    try:
        dialog._restarting = True
        dialog._restart_pid = 123456
        dialog._restart_started = __import__("time").monotonic()
        dialog._poll_restart_ready()
        assert not dialog._restarting and dialog._restart_pid == 0
        assert quits == []
        assert info and "Redémarrez Azimut" in info[0]
    finally:
        dialog.deleteLater()


def test_dialog_restart_launch_failure_shows_manual_message(qapp, tmp_path, tmp_prefs, monkeypatch):
    target_path = tmp_path / "Azimut.AppImage"
    target_path.write_bytes(OLD_BODY)
    result, _manifest = _appimage_result(tmp_path, target_path)
    dialog = UpdateDialog(None, _service(tmp_prefs, tmp_path), result)
    info: list[str] = []
    quits: list[bool] = []
    monkeypatch.setattr(updates_ui.QProcess, "startDetached", lambda *_a: (False, 0))
    monkeypatch.setattr(updates_ui.QApplication, "quit", lambda: quits.append(True))
    monkeypatch.setattr(updates_ui.QMessageBox, "information",
                        lambda _parent, _title, text: info.append(text))
    try:
        dialog._restart_after_update(str(target_path))
        assert not dialog._restarting
        assert quits == []
        assert info and "Redémarrez Azimut" in info[0]
        assert not dialog.close_button.isHidden() and dialog.close_button.isEnabled()
    finally:
        dialog.deleteLater()


def test_dialog_failed_apply_keeps_old_file_and_records_failure(qapp, tmp_path, tmp_prefs, monkeypatch):
    target_path = tmp_path / "Azimut.AppImage"
    target_path.write_bytes(OLD_BODY)
    warnings: list[str] = []

    def fake_exec(box):
        assert box.textFormat() == Qt.TextFormat.PlainText
        warnings.append(box.text())
        return QMessageBox.StandardButton.Ok

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)

    def fail(*_args, **_kwargs):
        raise UpdateApplyError("Remplacement impossible.", code="apply_replace_failed")

    monkeypatch.setattr(updates_ui, "apply_appimage_update", fail)
    downloaded = tmp_path / "cache" / "0.3.0" / "Azimut-0.3.0-linux-x86_64.AppImage"
    downloaded.parent.mkdir(parents=True)
    downloaded.write_bytes(BODY)
    result, _manifest = _appimage_result(tmp_path, target_path)
    service = _service(tmp_prefs, tmp_path)
    dialog = UpdateDialog(None, service, result)
    try:
        dialog._downloaded = downloaded
        dialog._start_apply()
        assert _wait_for(lambda: not dialog._applying)
        assert target_path.read_bytes() == OLD_BODY
        assert warnings
        assert dialog._auto_apply is False
        assert "Ouvrir" in dialog.install_button.text()
        assert downloaded.is_file()
        outcome = read_update_outcome(tmp_path / "cache")
        assert outcome is not None and outcome["status"] == "failed"
    finally:
        dialog.deleteLater()


# ── Installation programmée à la fermeture ───────────────────────────────
def _schedule_appimage(tmp_path, tmp_prefs):
    target_path = tmp_path / "Azimut.AppImage"
    target_path.write_bytes(OLD_BODY)
    result, _manifest = _appimage_result(tmp_path, target_path)
    service = _service(tmp_prefs, tmp_path, target=result.target)
    downloaded = tmp_path / "cache" / "0.3.0" / result.asset.name
    downloaded.parent.mkdir(parents=True, exist_ok=True)
    downloaded.write_bytes(BODY)
    assert service.schedule_install_at_close(result) is True
    return service, result, downloaded


def test_run_pending_update_on_close_installs_appimage_without_restart(
        qapp, tmp_path, tmp_prefs, monkeypatch):
    service, result, _downloaded = _schedule_appimage(tmp_path, tmp_prefs)
    target_path = result.target.install_path
    launched: list[bool] = []
    monkeypatch.setattr(updates_ui.QProcess, "startDetached",
                        lambda *_args: launched.append(True) or (True, 1))

    assert run_pending_update_on_close(None, service) is True

    renamed = tmp_path / "Azimut-0.3.0-linux-x86_64.AppImage"
    assert renamed.read_bytes() == BODY
    if os.name == "posix":
        assert target_path.is_symlink() and target_path.resolve() == renamed.resolve()
    assert launched == []
    assert read_pending_install(tmp_path / "cache") is None
    outcome = read_update_outcome(tmp_path / "cache")
    assert outcome is not None and outcome["status"] == "done"


def test_run_pending_update_on_close_refuses_a_missing_package(
        qapp, tmp_path, tmp_prefs, monkeypatch):
    service, _result, downloaded = _schedule_appimage(tmp_path, tmp_prefs)
    downloaded.unlink()
    warnings: list[str] = []
    monkeypatch.setattr(updates_ui, "plain_message",
                        lambda _parent, _icon, _title, text: warnings.append(text))

    assert run_pending_update_on_close(None, service) is False
    assert warnings and "introuvable" in warnings[0]
    assert read_pending_install(tmp_path / "cache") is None
    # Une fois le plan effacé, la fermeture suivante se fait sans bloquer.
    assert run_pending_update_on_close(None, service) is True


def test_run_pending_update_on_close_refuses_another_installation_kind(
        qapp, tmp_path, tmp_prefs, monkeypatch):
    service, _result, _downloaded = _schedule_appimage(tmp_path, tmp_prefs)
    service._target = InstallTarget(InstallKind.PORTABLE, "windows-x64-portable")
    warnings: list[str] = []
    monkeypatch.setattr(updates_ui, "plain_message",
                        lambda _parent, _icon, _title, text: warnings.append(text))

    assert run_pending_update_on_close(None, service) is False
    assert warnings and "ne correspond pas" in warnings[0]
    assert read_pending_install(tmp_path / "cache") is None


def test_scheduled_install_dialog_reports_failure_and_keeps_azimut_open(
        qapp, tmp_path, tmp_prefs, monkeypatch):
    service, result, _downloaded = _schedule_appimage(tmp_path, tmp_prefs)
    pending = service.pending_install()
    assert pending is not None

    def fail(*_args, **_kwargs):
        raise UpdateApplyError("Remplacement impossible.", code="apply_replace_failed")

    monkeypatch.setattr(updates_ui, "_apply_downloaded_package", fail)
    dialog = ScheduledInstallDialog(None, service, pending, result.target)
    try:
        dialog._running = True
        dialog.reject()
        assert dialog._closing is False          # fermeture refusée pendant l'installation
        dialog._running = False
        dialog.start()
        assert _wait_for(lambda: not dialog._running)
        assert dialog.succeeded is False
        assert dialog.error_label.isHidden() is False
        assert "L'installation n'a pas pu être terminée" in dialog.error_label.text()
        assert "ne peut pas être installé" in dialog.error_label.text()
        assert dialog.close_button.isHidden() is False and dialog.close_button.isEnabled()
        assert dialog.progress.isHidden() is True
        outcome = read_update_outcome(tmp_path / "cache")
        assert outcome is not None and outcome["status"] == "failed"
        assert outcome["message"] == "apply_replace_failed"
        assert read_pending_install(tmp_path / "cache") is None
        dialog.reject()
        assert dialog._closing is True
    finally:
        dialog.deleteLater()


def _scheduled_portable(tmp_path, tmp_prefs):
    body = b"zip portable"
    install_root = tmp_path / "Azimut"
    install_root.mkdir()
    target_exe = install_root / "Azimut.exe"
    target_exe.write_bytes(b"ancien")
    asset = Asset(name="Azimut-0.3.0-windows-x64-portable.zip", size=len(body),
                  sha256=hashlib.sha256(body).hexdigest())
    manifest = Manifest(
        schema=1, version=Version("0.3.0"), version_text="0.3.0", tag="v0.3.0",
        published_at="2026-12-06T12:00:00Z",
        notes_url="https://github.com/Baptousensible/Azimut/releases/tag/v0.3.0",
        assets={"windows-x64-portable": asset})
    target = InstallTarget(InstallKind.PORTABLE, "windows-x64-portable",
                           install_path=target_exe, install_root=install_root)
    result = CheckResult(manifest=manifest, target=target, asset=asset,
                         url=build_asset_url(manifest.tag, asset.name),
                         current_version="0.2.1")
    service = _service(tmp_prefs, tmp_path, target=target)
    downloaded = tmp_path / "cache" / "0.3.0" / asset.name
    downloaded.parent.mkdir(parents=True, exist_ok=True)
    downloaded.write_bytes(body)
    assert service.schedule_install_at_close(result) is True
    return service, downloaded


def test_run_pending_update_on_close_hands_portable_to_helper_without_restart(
        qapp, tmp_path, tmp_prefs, monkeypatch):
    service, downloaded = _scheduled_portable(tmp_path, tmp_prefs)
    launched: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(
        updates_ui.QProcess, "startDetached",
        lambda program, args: launched.append((program, list(args))) or (True, 1))

    assert run_pending_update_on_close(None, service) is True

    assert len(launched) == 1
    args = launched[0][1]
    assert "--apply-portable-update" in args
    assert str(downloaded) in args
    assert args[-1] == "norestart"
    outcome = read_update_outcome(tmp_path / "cache")
    assert outcome is not None and outcome["status"] == "started"
    assert read_pending_install(tmp_path / "cache") is None


def test_run_pending_update_on_close_reports_a_portable_launch_failure(
        qapp, tmp_path, tmp_prefs, monkeypatch):
    service, _downloaded = _scheduled_portable(tmp_path, tmp_prefs)
    monkeypatch.setattr(updates_ui.QProcess, "startDetached", lambda *_args: (False, 0))
    warnings: list[str] = []
    monkeypatch.setattr(updates_ui, "plain_message",
                        lambda _parent, _icon, _title, text: warnings.append(text))

    assert run_pending_update_on_close(None, service) is False
    assert warnings and "L'installation n'a pas pu être terminée" in warnings[0]
    outcome = read_update_outcome(tmp_path / "cache")
    assert outcome is not None and outcome["status"] == "failed"
    assert outcome["message"] == "handoff_installer_failed"
    assert read_pending_install(tmp_path / "cache") is None
