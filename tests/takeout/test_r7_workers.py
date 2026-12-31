"""Takeout R7 : finalisation d'annulation et annulation de l'analyse des fichiers."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path

import pytest

from azimut.core.workers import CancelledError
from azimut.modules.takeout import engine as eng
from azimut.modules.takeout import workers as tw


def test_apply_worker_emits_saving_status_before_undo_save(qapp):
    events: list[object] = []

    class RecordingApplyWorker(tw.ApplyWorker):
        def _save_undo(self, records, roots=None):
            events.append("save")
            return None

    worker = RecordingApplyWorker(Path("/usr/bin/exiftool"), [], eng.Options())
    worker.status.connect(lambda text: events.append(("status", text)))
    try:
        result = worker.do_work()
    finally:
        worker._cleanup()
    assert result == {"states": {}, "key": None}
    assert events and events[0][0] == "status"
    assert "Enregistrement de l'annulation" in events[0][1]
    assert events[1] == "save"


def test_analyze_worker_checks_cancellation_in_single_exists_pass():
    class FakePath:
        def __init__(self, index: int) -> None:
            self.index = index
            self.exists_calls = 0

        def exists(self) -> bool:
            self.exists_calls += 1
            if fake_paths.index(self) == 9:
                worker.cancel()
            return True

        def __str__(self) -> str:
            return f"/tmp/r7-missing/f{self.index}.jpg"

    worker = tw.AnalyzeWorker([], True)
    fake_paths = [FakePath(i) for i in range(20)]
    worker._files = fake_paths
    with pytest.raises(CancelledError):
        worker.do_work()
    assert sum(path.exists_calls for path in fake_paths) == 10
    assert fake_paths[10].exists_calls == 0
