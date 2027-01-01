"""Régressions du lot S9 : interface exposée (aperçus, PDF, mises à jour)."""
from __future__ import annotations

import os
import stat
import subprocess
import sys
import threading
import time
import textwrap
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QMessageBox, QWidget

from azimut.core.prefs import Preferences
from azimut.ui import media_preview, updates_ui
from azimut.ui.media_preview import (
    ImagePreview,
    MediaPreview,
    OpenFileButton,
    VideoPreview,
    _PreviewSignals,
    _PreviewTask,
    _unavailable,
)
from azimut.ui.theme import ThemeManager


@pytest.fixture(autouse=True)
def _isolated_theme(qapp, tmp_path, monkeypatch):
    manager = ThemeManager(Preferences(tmp_path / "prefs.json"))
    monkeypatch.setattr(ThemeManager, "_instance", manager)
    return manager


def _process_alive(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace").split()[2]
    except (OSError, IndexError):
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True
    return state != "Z"


def _wait_until(cond, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QCoreApplication.processEvents()
        if cond():
            return True
        time.sleep(0.02)
    return bool(cond())


# ── F1/F2 : ouverture et révélation de fichiers ──────────────────────────
def test_open_button_refuses_symlink_to_disallowed_target(qapp, tmp_path):
    script = tmp_path / "outil.command"
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    link = tmp_path / "vacances.jpg"
    link.symlink_to(script)
    resolved = OpenFileButton._resolve(link)
    assert resolved not in (link, script)
    assert resolved == tmp_path
    button = OpenFileButton()
    button.set_path(link)
    assert button.text() == "Afficher le dossier"


def test_open_button_accepts_symlink_to_allowed_target(qapp, tmp_path):
    image = tmp_path / "photo.png"
    image.write_bytes(b"x")
    link = tmp_path / "vacances.jpg"
    link.symlink_to(image)
    resolved = OpenFileButton._resolve(link)
    assert resolved == image.resolve()
    button = OpenFileButton()
    button.set_path(link)
    assert button.text() == "Ouvrir dans une application"


def test_open_button_rechecks_target_before_opening(qapp, tmp_path, monkeypatch):
    script = tmp_path / "outil.command"
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    file = tmp_path / "vacances.jpg"
    file.write_bytes(b"image")
    button = OpenFileButton()
    button.set_path(file)
    opened: list[str] = []
    monkeypatch.setattr(media_preview.QDesktopServices, "openUrl",
                        lambda url: opened.append(url.toLocalFile()) or True)
    file.unlink()
    file.symlink_to(script)
    button._open()
    assert str(file) not in opened and str(script) not in opened
    assert len(opened) <= 1


def test_macos_reveal_uses_open_R_and_not_bundle_parent(qapp, tmp_path, monkeypatch):
    bundle = tmp_path / "Photos.app"
    bundle.mkdir()
    file = bundle / "image.jxl"
    file.write_bytes(b"x")
    opened: list[str] = []
    commands: list[list[str]] = []
    monkeypatch.setattr(media_preview.sys, "platform", "darwin")
    monkeypatch.setattr(media_preview.QDesktopServices, "openUrl",
                        lambda url: opened.append(url.toLocalFile()) or True)
    monkeypatch.setattr(media_preview, "find_system_tool",
                        lambda name, **_kw: "/usr/bin/open" if name == "open" else None)
    monkeypatch.setattr(media_preview.subprocess, "run",
                        lambda args, **kwargs: commands.append(list(args))
                        or subprocess.CompletedProcess(args, 0))
    button = OpenFileButton()
    button.set_path(file)
    button._open()
    assert opened == []
    assert commands and "-R" in commands[0]
    assert str(file) in commands[0]


# ── F3 : PDF réel et outils bornés ───────────────────────────────────────
def test_fake_pdf_svg_never_launches_external_tool(tmp_path, monkeypatch):
    fake_pdf = tmp_path / "facture.pdf"
    fake_pdf.write_text("<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8")
    launched: list[list[str]] = []
    monkeypatch.setattr(media_preview, "_render_pdf_qtpdf",
                        lambda *_a, **_k: pytest.fail("QtPdf ne doit pas voir un faux PDF"))
    monkeypatch.setattr(media_preview, "find_system_tool",
                        lambda name, **_kw: "/usr/bin/tool")
    monkeypatch.setattr(media_preview, "_run_preview",
                        lambda cmd, **kwargs: launched.append(cmd) or True)
    assert media_preview._render_pdf_external(fake_pdf, 120) is None
    assert media_preview._load_pdf_page(fake_pdf, 120)[0] is None
    assert launched == []


def test_gs_pdf_command_is_bounded_and_magick_not_used_off_windows(tmp_path, monkeypatch):
    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.4\n")
    captured: dict[str, list[str]] = {}
    searched: list[str] = []

    def fake_find(name, **_kwargs):
        searched.append(name)
        return f"/usr/bin/{name}" if name in ("gs", "magick") else None

    def fake_run(cmd, **kwargs):
        captured[cmd[0]] = list(cmd)
        return False

    monkeypatch.setattr(media_preview, "user_cache_dir", lambda: tmp_path)
    monkeypatch.setattr(media_preview.sys, "platform", "linux")
    monkeypatch.setattr(media_preview, "find_system_tool", fake_find)
    monkeypatch.setattr(media_preview, "_run_preview", fake_run)
    assert media_preview._render_pdf_external(pdf, 120) is None
    assert "magick" not in searched
    command = captured["/usr/bin/gs"]
    assert "-g120x120" in command and "-dFIXEDMEDIA" in command
    assert "-dPDFFitPage" in command


def test_windows_pdf_commands_try_gswin64c_without_magick(tmp_path, monkeypatch):
    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.4\n")
    captured: dict[str, list[str]] = {}
    searched: list[str] = []

    def fake_find(name, **_kwargs):
        searched.append(name)
        return f"C:/Tools/{name}" if name == "gswin64c" else None

    def fake_run(cmd, **kwargs):
        captured[cmd[0]] = list(cmd)
        return False

    monkeypatch.setattr(media_preview, "user_cache_dir", lambda: tmp_path)
    monkeypatch.setattr(media_preview.sys, "platform", "win32")
    monkeypatch.setattr(media_preview, "find_system_tool", fake_find)
    monkeypatch.setattr(media_preview, "_run_preview", fake_run)
    assert media_preview._render_pdf_external(pdf, 120) is None
    assert "gswin64c" in searched and "magick" not in searched
    gs_command = captured["C:/Tools/gswin64c"]
    assert "-g120x120" in gs_command and "-dFIXEDMEDIA" in gs_command
    assert "-dPDFFitPage" in gs_command


# ── F4 : JSON très imbriqué et tâche qui échoue ──────────────────────────
def test_deep_json_preview_does_not_raise(tmp_path):
    path = tmp_path / "deep.json"
    path.write_text("[" * 2000 + "]" * 2000, encoding="utf-8")
    image, text = media_preview.load_preview(path, 120)
    assert image is None
    assert "[" in text


def test_json_recursion_error_falls_back_to_raw_text(tmp_path, monkeypatch):
    import json

    path = tmp_path / "doc.json"
    path.write_text('{"clé": "valeur"}', encoding="utf-8")

    def boom(_text):
        raise RecursionError("trop profond")

    monkeypatch.setattr(json, "loads", boom)
    image, text = media_preview.load_preview(path, 120)
    assert image is None
    assert media_preview.TEXT_PREVIEW_MARK in text and '"clé"' in text


def test_preview_task_emits_done_when_load_preview_raises(qapp, tmp_path, monkeypatch):
    signals = _PreviewSignals()
    received: list[tuple[int, object, str]] = []
    signals.done.connect(lambda token, image, text: received.append((token, image, text)),
                         Qt.ConnectionType.DirectConnection)

    def boom(*_args, **_kwargs):
        raise RuntimeError("chargement cassé")

    monkeypatch.setattr(media_preview, "load_preview", boom)
    task = _PreviewTask(7, tmp_path / "x.jpg", 120, signals, lambda: True)
    task.run()
    assert task.finished.is_set()
    assert received == [(7, None, _unavailable())]


# ── F5 : messages de mise à jour en texte littéral ──────────────────────
def test_apply_finished_failure_box_is_plain_text(qapp, monkeypatch):
    seen: list[tuple[Qt.TextFormat, str]] = []

    def fake_exec(box):
        seen.append((box.textFormat(), box.text()))
        return QMessageBox.StandardButton.Ok

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)

    class Button:
        def setEnabled(self, _enabled):
            pass

        def hide(self):
            pass

        def show(self):
            pass

    class Label:
        def hide(self):
            pass

    class FakeDialog(QWidget):
        _applying = True
        _auto_apply = False
        check_result = None
        close_button = Button()
        status_label = Label()
        install_button = Button()
        install_close_button = Button()
        later_button = Button()

        def tr(self, text):
            return text

        def _update_install_availability(self):
            pass

    dialog = FakeDialog()
    try:
        updates_ui.UpdateDialog._on_apply_finished(
            dialog, False, "<a href='file:///x'>ici</a>")
    finally:
        dialog.deleteLater()
    assert seen and seen[0][0] == Qt.TextFormat.PlainText
    assert "<a href='file:///x'>ici</a>" in seen[0][1]


# ── P1 : cadence vidéo bornée, image en pause affichée ───────────────────
def test_video_frames_are_throttled_and_paused_frame_is_shown(qapp, monkeypatch):
    video = VideoPreview(size=120)
    playing = [True]
    monkeypatch.setattr(video, "is_playing", lambda: playing[0])
    now = [0.0]
    monkeypatch.setattr(media_preview.time, "perf_counter", lambda: now[0])
    conversions = [0]
    modes: list[Qt.TransformationMode] = []

    class SpyImage:
        def isNull(self):
            return False

        def scaled(self, _width, _height, _aspect, mode):
            modes.append(mode)
            image = QImage(20, 20, QImage.Format.Format_RGB32)
            image.fill(QColor("red"))
            return image

    class Frame:
        def toImage(self):
            conversions[0] += 1
            return SpyImage()

    for _ in range(100):
        video._on_frame(Frame())
    assert conversions[0] == 1
    assert modes == [Qt.TransformationMode.FastTransformation]

    now[0] = 0.010                                   # dans la fenêtre de 33 ms : ignorée
    video._on_frame(Frame())
    assert conversions[0] == 1

    video._seek(100)                                 # déplacement : l'image suivante est acceptée
    video._on_frame(Frame())
    assert conversions[0] == 2

    video._drag_start()                              # glissement : l'image suivante est acceptée
    now[0] = 0.020
    video._on_frame(Frame())
    assert conversions[0] == 3
    video._drag_end()
    now[0] = 0.021
    video._on_frame(Frame())
    assert conversions[0] == 4

    playing[0] = False                               # en pause, toujours traitée et lissée
    now[0] = 0.022
    video._on_frame(Frame())
    assert conversions[0] == 5
    assert modes[-1] == Qt.TransformationMode.SmoothTransformation
    assert not video.view.pixmap().isNull()


# ── P2 : release() attend la fin des tâches, destruction invalide ────────
def test_release_kills_preview_process_and_waits(qapp, tmp_path, monkeypatch):
    if sys.platform == "win32":
        pytest.skip("script à shebang POSIX")
    pid_file = tmp_path / "tool.pid"
    tool = tmp_path / "pdftoppm"
    tool.write_text("#!/usr/bin/env python3\n" + textwrap.dedent(f"""\
        import os, pathlib, time
        pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))
        time.sleep(60)
    """), encoding="utf-8")
    tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.4\n")
    monkeypatch.setattr(media_preview, "_render_pdf_qtpdf", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(media_preview, "find_system_tool",
                        lambda name, **_kw: str(tool) if name == "pdftoppm" else None)
    preview = MediaPreview(size=120)
    try:
        preview.show_file(pdf)
        assert _wait_until(pid_file.exists), "l'outil d'aperçu n'a pas démarré"
        pid = int(pid_file.read_text(encoding="utf-8"))
        assert _process_alive(pid)
        preview.release()
        assert not _process_alive(pid), "le processus d'aperçu survit au retour de release()"
    finally:
        preview.release()


def test_release_waits_only_started_tasks_not_queued_ones(qapp, tmp_path, monkeypatch):
    started = threading.Event()
    allow_finish = threading.Event()
    tasks: list[_PreviewTask] = []

    def slow_load(_path, _size, _is_current):
        started.set()
        allow_finish.wait(2.0)
        return None, "fin"

    class Pool:
        def start(self, task):
            tasks.append(task)
            if len(tasks) == 1:
                threading.Thread(target=task.run, daemon=True).start()

    monkeypatch.setattr(media_preview, "load_preview", slow_load)
    monkeypatch.setattr(media_preview, "_pool", lambda: Pool())
    first = tmp_path / "a.png"
    second = tmp_path / "b.png"
    first.write_bytes(b"a")
    second.write_bytes(b"b")
    preview = MediaPreview(size=80)
    try:
        preview.show_file(first)
        assert started.wait(1.0), "la première tâche n'a pas démarré"
        preview.show_file(second)                 # reste en file : ne doit pas retarder release
        assert len(tasks) == 2 and not tasks[1].started.is_set()
        start = time.monotonic()
        release_thread = threading.Thread(target=preview.release, daemon=True)
        release_thread.start()
        time.sleep(0.1)
        allow_finish.set()
        release_thread.join(1.0)
        assert not release_thread.is_alive(), "release attend une tâche encore en file"
        assert time.monotonic() - start < 1.0
        assert tasks[0].finished.is_set()
    finally:
        allow_finish.set()
        preview.deleteLater()


def test_media_preview_does_not_recompute_unchanged_image(qapp, tmp_path, monkeypatch):
    tasks: list[_PreviewTask] = []

    class Pool:
        def start(self, task):
            tasks.append(task)

    monkeypatch.setattr(media_preview, "_pool", lambda: Pool())
    image = tmp_path / "photo.png"
    image.write_bytes(b"x")
    preview = MediaPreview(size=120)
    try:
        preview.show_file(image)
        preview.show_file(image)
        assert len(tasks) == 1
        image.write_bytes(b"yy")                    # signature (taille/mtime) changée
        preview.show_file(image)
        assert len(tasks) == 2
        preview.release()
        preview.show_file(image)
        assert len(tasks) == 3
    finally:
        preview.deleteLater()


def test_destroying_widget_invalidates_task_current(qapp, tmp_path, monkeypatch):
    tasks: list[_PreviewTask] = []

    class Pool:
        def start(self, task):
            tasks.append(task)

    monkeypatch.setattr(media_preview, "_pool", lambda: Pool())
    image_path = tmp_path / "photo.png"
    image_path.write_bytes(b"x")
    preview = ImagePreview(size=80)
    preview.show_image(image_path)
    assert tasks
    is_current = tasks[-1]._is_current
    assert is_current()
    preview.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QCoreApplication.processEvents()
    assert not is_current()
