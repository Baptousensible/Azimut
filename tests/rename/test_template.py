"""Rename : modèle libre, jetons et numérotation par dossier."""
from __future__ import annotations

from datetime import datetime

from azimut.modules.rename import engine as eng


def test_render_template_replaces_tokens_and_sanitizes(tmp_path):
    when = datetime(2020, 1, 2, 3, 4, 5)
    assert eng.render_template("{type}_{prefix}_{date}_{index}", when, prefix="X", acronym="IMG",
                               index=7, fmt="%Y%m%d") == "IMG_X_20200102_007"
    assert eng.render_template("a/b:{date}", when, fmt="%Y") == "a_b_2020"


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
