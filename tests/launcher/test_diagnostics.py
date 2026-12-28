"""Diagnostic du lanceur : archive complète et préférences sans chemins personnels."""
from __future__ import annotations

import json
import os
import time
import zipfile

import pytest

from azimut.launcher import dashboard, diagnostics


def test_sanitize_redacts_paths():
    data = {"theme": "sombre", "last_dir": "/home/alice/Photos",
            "recent": ["/home/alice/a.jpg", "relative.jpg"], "nested": {"output": "C:\\Users\\alice"}}
    clean = diagnostics.sanitize(data)
    assert clean["theme"] == "sombre"
    assert clean["last_dir"] == "<expurgé>"
    assert clean["recent"] == ["<expurgé>", "relative.jpg"]
    assert clean["nested"]["output"] == "<expurgé>"


def test_build_diagnostic_contains_logs_and_versions(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "azimut.log").write_text(
        "ligne de journal /home/alice/Photos/secret.jpg\nC:\\Users\\alice\\secret.jpg\n",
        encoding="utf-8")
    prefs = tmp_path / "preferences.json"
    prefs.write_text(json.dumps({"last_dir": "/home/alice/Photos", "theme": "clair"}), encoding="utf-8")
    monkeypatch.setattr(diagnostics.binaries, "resolve", lambda _name: None)
    destination = diagnostics.build_diagnostic(tmp_path / "diag.zip", logs_dir=logs, prefs_path=prefs)
    with zipfile.ZipFile(destination) as archive:
        names = set(archive.namelist())
        assert {"systeme.txt", "binaires.txt", "preferences.json", "journaux/azimut.log"} <= names
        assert "/home/alice" not in archive.read("preferences.json").decode()
        log_text = archive.read("journaux/azimut.log").decode()
        assert "/home/alice" not in log_text
        assert "C:\\Users\\alice" not in log_text
        assert "ligne de journal" in log_text
        assert "Azimut" in archive.read("systeme.txt").decode()


def test_redact_log_keeps_urls_and_hides_paths_with_spaces():
    text = ("ligne /home/alice/My Photos/secret file.jpg\n"
            "C:\\Users\\alice\\My Photos\\secret.jpg\n"
            "~/Documents/secret.txt\n"
            "voir https://example.com/docs/page et http://localhost:8080/a?x=1\n"
            "un / seul slash et/ou fin")
    clean = diagnostics.redact_log(text)
    assert "/home/alice" not in clean
    assert "C:\\Users\\alice" not in clean
    assert "My Photos" not in clean
    assert "secret" not in clean
    assert "https://example.com/docs/page" in clean
    assert "http://localhost:8080/a?x=1" in clean
    assert "un / seul slash et/ou fin" in clean
    assert clean.count("<chemin>") == 3


def test_binaries_report_redacts_paths(tmp_path, monkeypatch):
    info = diagnostics.binaries.BinaryInfo(
        "ffmpeg", tmp_path / "My Photos" / "ffmpeg", "custom", "7.1")
    monkeypatch.setattr(diagnostics.binaries, "resolve",
                        lambda name: info if name == "ffmpeg" else None)
    logs = tmp_path / "logs"
    logs.mkdir()
    destination = diagnostics.build_diagnostic(
        tmp_path / "diag.zip", logs_dir=logs, prefs_path=tmp_path / "absent.json")
    with zipfile.ZipFile(destination) as archive:
        binaries_text = archive.read("binaires.txt").decode()
    assert str(tmp_path) not in binaries_text
    assert "<chemin>" in binaries_text


def test_build_diagnostic_replaces_symlink_without_following(tmp_path, monkeypatch):
    monkeypatch.setattr(diagnostics.binaries, "resolve", lambda _name: None)
    victim = tmp_path / "victim.txt"
    victim.write_text("intact", encoding="utf-8")
    target = tmp_path / "diag.zip"
    try:
        target.symlink_to(victim)
    except OSError:
        pytest.skip("liens symboliques indisponibles")
    logs = tmp_path / "logs"
    logs.mkdir()
    destination = diagnostics.build_diagnostic(
        target, logs_dir=logs, prefs_path=tmp_path / "absent.json")
    assert destination == target
    assert victim.read_text(encoding="utf-8") == "intact"
    assert not target.is_symlink() and zipfile.is_zipfile(target)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO POSIX")
def test_tail_lines_refuses_fifo(tmp_path):
    fifo = tmp_path / "azimut.log"
    os.mkfifo(fifo)
    started = time.monotonic()
    assert dashboard.tail_lines(fifo) == []
    assert time.monotonic() - started < 1.0
