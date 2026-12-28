"""Tests : résultat de mise à jour affiché et application automatique depuis l'UI."""
from __future__ import annotations

import hashlib
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path

from packaging.version import Version

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from azimut.core.updates import (
    Asset,
    CheckResult,
    InstallKind,
    InstallTarget,
    Manifest,
    UpdateService,
    read_update_outcome,
    write_update_outcome,
)
from azimut.core.updates.apply import UpdateApplyError
from azimut.core.updates.manifest import build_asset_url
from azimut.ui import updates_ui
from azimut.ui.updates_ui import UpdateController, UpdateDialog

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


def _service(tmp_prefs, tmp_path: Path, *, current: str = "0.2.1") -> UpdateService:
    return UpdateService(
        tmp_prefs,
        target=InstallTarget(InstallKind.PORTABLE, "windows-x64-portable"),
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
    launched: list[str] = []
    monkeypatch.setattr(updates_ui.QProcess, "startDetached",
                        lambda path, _args: (launched.append(path) or True, 1))
    monkeypatch.setattr(updates_ui.QApplication, "quit", lambda: None)
    downloaded = tmp_path / "cache" / "0.3.0" / "Azimut-0.3.0-linux-x86_64.AppImage"
    downloaded.parent.mkdir(parents=True)
    downloaded.write_bytes(BODY)
    result, _manifest = _appimage_result(tmp_path, target_path)
    service = _service(tmp_prefs, tmp_path)
    dialog = UpdateDialog(None, service, result)
    try:
        assert dialog._auto_apply is True
        assert "redémarrer" in dialog.install_button.text()
        dialog._downloaded = downloaded
        dialog._start_apply()
        assert _wait_for(lambda: not dialog._applying)
        renamed = tmp_path / "Azimut-0.3.0-linux-x86_64.AppImage"
        assert renamed.read_bytes() == BODY
        assert os.access(renamed, os.X_OK)
        if os.name == "posix":
            # L'ancien nom fixe devient un lien vers la nouvelle version.
            assert target_path.is_symlink()
            assert target_path.resolve() == renamed.resolve()
        else:
            assert not target_path.exists()
        assert launched == [str(renamed.resolve())]
        assert not downloaded.parent.exists()
        outcome = read_update_outcome(tmp_path / "cache")
        assert outcome is not None and outcome["status"] == "done"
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
