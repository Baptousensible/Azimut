"""Scope : exports CSV et HTML, avec ou sans les dossiers identiques."""
from __future__ import annotations

from pathlib import Path

from azimut.modules.scope import engine as eng


def _comparison() -> eng.Comparison:
    return eng.Comparison(
        eng.Structure(Path("/mere"), folders=2, files=5),
        eng.Structure(Path("/fille"), folders=2, files=6),
        [eng.Row(".", 5, 6), eng.Row("photos", 2, 2)],
    )


def test_csv_has_header_and_differences_only():
    data = eng.report_csv(_comparison(), only_differences=True)
    assert data.startswith("\ufeff")
    assert "Dossier;Mère;Fille;État" in data
    assert "photos" not in data
    assert "5;6" in data


def test_html_is_autonomous_and_escapes_names():
    cmp = _comparison()
    cmp.rows.append(eng.Row("<script>", 1, None))
    data = eng.report_html(cmp)
    assert data.startswith("<!doctype html>")
    assert "&lt;script&gt;" in data
    assert "<script>" not in data
    assert "Mère : 2 sous-dossiers, 5 fichiers" in data
