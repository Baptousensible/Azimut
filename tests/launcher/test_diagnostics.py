"""Diagnostic du lanceur : archive complète et préférences sans chemins personnels."""
from __future__ import annotations

import json
import zipfile

from azimut.launcher import diagnostics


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
    (logs / "azimut.log").write_text("ligne de journal\n", encoding="utf-8")
    prefs = tmp_path / "preferences.json"
    prefs.write_text(json.dumps({"last_dir": "/home/alice/Photos", "theme": "clair"}), encoding="utf-8")
    monkeypatch.setattr(diagnostics.binaries, "resolve", lambda _name: None)
    destination = diagnostics.build_diagnostic(tmp_path / "diag.zip", logs_dir=logs, prefs_path=prefs)
    with zipfile.ZipFile(destination) as archive:
        names = set(archive.namelist())
        assert {"systeme.txt", "binaires.txt", "preferences.json", "journaux/azimut.log"} <= names
        assert "/home/alice" not in archive.read("preferences.json").decode()
        assert "Azimut" in archive.read("systeme.txt").decode()
