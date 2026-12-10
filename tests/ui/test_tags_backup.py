"""Tags : options de copie « _original » et d'alignement de la date de modification."""
from __future__ import annotations

from azimut.modules.tags import MODULE
from azimut.modules.tags.window import TagsWindow


def test_backup_checkbox_is_persisted(qapp):
    win = TagsWindow(MODULE)
    try:
        assert not win._backup.isChecked()
        win._backup.setChecked(True)
        assert win.prefs.get("tags_backup") is True
    finally:
        win.close()


def test_align_mtime_is_on_by_default_and_persisted(qapp):
    win = TagsWindow(MODULE)
    try:
        assert win._align.isChecked()
        win._align.setChecked(False)
        assert win.prefs.get("tags_align_mtime") is False
    finally:
        win.close()
    again = TagsWindow(MODULE)
    try:
        assert not again._align.isChecked()
    finally:
        again.close()
