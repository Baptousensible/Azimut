"""Rename : modèle libre, jetons et numérotation par dossier."""
from __future__ import annotations

from datetime import datetime

from azimut.modules.rename import engine as eng


def test_render_template_replaces_tokens_and_sanitizes(tmp_path):
    when = datetime(2020, 1, 2, 3, 4, 5)
    assert eng.render_template("{type}_{prefix}_{date}_{index}", when, prefix="X", acronym="IMG",
                               index=7, fmt="%Y%m%d") == "IMG_X_20200102_007"
    assert eng.render_template("a/b:{date}", when, fmt="%Y") == "a_b_2020"


def test_custom_date_format_is_validated_and_sanitized():
    when = datetime(2008, 6, 15, 14, 30, 0)
    assert eng.resolve_date_format("custom", "%d.%m.%Y") == "%d.%m.%Y"
    assert eng.resolve_date_format("custom", "") == eng.DATE_FORMATS[eng.DEFAULT_FORMAT][1]
    assert eng.resolve_date_format("custom", "sans jeton") == eng.DATE_FORMATS[eng.DEFAULT_FORMAT][1]
    assert eng.is_valid_date_pattern("%d.%m.%Y") and not eng.is_valid_date_pattern("")
    assert not eng.is_valid_date_pattern("%") and not eng.is_valid_date_pattern("%%")
    assert eng.format_date(when, "%d/%m/%Y") == "15_06_2008"
    assert eng.render_template(".", when, acronym="IMG", fmt="%d/%m/%Y") == "IMG_15_06_2008"


def test_compute_names_with_custom_date_format(tmp_path):
    row = eng.RenameRow(path=tmp_path / "a.jpg", old_name="a.jpg",
                        date_meta=datetime(2008, 6, 15, 14, 30, 0), checked=True)
    eng.compute_names([row], {}, eng.Options(fmt="custom", date_pattern="%d.%m.%Y"))
    assert row.new_name == "IMG_15.06.2008.jpg"
    eng.compute_names([row], {}, eng.Options(fmt="custom", date_pattern="%d/%m/%Y"))
    assert row.new_name == "IMG_15_06_2008.jpg"
    assert eng.render_template("{type}_{date}", row.date, acronym="IMG",
                               fmt=eng.resolve_date_format("custom", "%d.%m.%Y")) == "IMG_15.06.2008"


def test_custom_month_name_format_round_trips(tmp_path):
    """Un nom déjà écrit avec le format personnalisé reste « Déjà conforme »."""
    when = datetime(2008, 6, 15)
    date_text = when.strftime("%B %d %Y")
    auto = eng.extract_prefix(f"IMG_{date_text}")
    row = eng.RenameRow(path=tmp_path / f"IMG_{date_text}.jpg", old_name=f"IMG_{date_text}.jpg",
                        date_meta=when, auto_prefix=auto, prefix=auto, checked=True)
    eng.compute_names([row], {}, eng.Options(fmt="custom", date_pattern="%B %d %Y"))
    assert row.status == eng.STATUS_OK and row.new_name == row.old_name


def test_compute_names_numbers_files_per_folder(tmp_path):
    first = eng.RenameRow(path=tmp_path / "b.jpg", old_name="b.jpg",
                          date_meta=datetime(2020, 1, 2), prefix="X", checked=True)
    second = eng.RenameRow(path=tmp_path / "a.jpg", old_name="a.jpg",
                           date_meta=datetime(2020, 1, 1), prefix="X", checked=True)
    fmt = eng.DATE_FORMATS["day"][1]
    eng.compute_names([first, second], {str(tmp_path): {"a.jpg", "b.jpg"}},
                      eng.Options(fmt="day", template="{type}_{prefix}_{date}_{index}"))
    assert second.new_name == f"IMG_X_{second.date.strftime(fmt)}_001.jpg"
    assert first.new_name == f"IMG_X_{first.date.strftime(fmt)}_002.jpg"
    assert second.status == eng.STATUS_RENAME
    assert first.status == eng.STATUS_RENAME
