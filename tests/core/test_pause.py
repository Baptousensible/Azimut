"""Pause/reprise générique des workers : aucun nouvel élément ne démarre pendant la pause."""
from __future__ import annotations

import time

from azimut.core.workers import BaseWorker


class GateWorker(BaseWorker):
    def do_work(self) -> str:
        self.wait_if_paused()
        return "ok"


def test_pause_blocks_until_resume(qapp):
    worker = GateWorker()
    worker.pause()
    worker.start()
    try:
        time.sleep(0.15)
        assert worker.isRunning() and not worker.isFinished()
        assert worker.is_paused()
        worker.resume()
        assert worker.wait(2000)
        assert not worker.is_paused()
    finally:
        worker.cancel()
        worker.wait(2000)


def test_cancel_releases_a_paused_worker(qapp):
    worker = GateWorker()
    worker.pause()
    worker.start()
    try:
        time.sleep(0.1)
        worker.cancel()
        assert worker.wait(2000)
    finally:
        worker.wait(2000)
