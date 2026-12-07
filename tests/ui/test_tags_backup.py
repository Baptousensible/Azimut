"""Tags : l'option de copie « _original » est exposée et mémorisée."""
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
