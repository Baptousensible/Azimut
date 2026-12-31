"""Progression de l'analyse Dedup : une seule barre, jamais remise à zéro."""
from __future__ import annotations

from pathlib import Path

from azimut.modules.dedup.engine import (
    PHASE_DIGESTS,
    PHASE_DIMENSIONS,
    PHASE_DURATIONS,
    PHASE_FULL,
    PHASE_INVENTORY,
    PHASE_QUICK,
    PHASE_VISUAL,
    ScanOptions,
)
from azimut.modules.dedup.workers import ScanWorker, phase_progress

PHASES = (PHASE_DURATIONS, PHASE_QUICK, PHASE_FULL, PHASE_VISUAL, PHASE_DIGESTS, PHASE_DIMENSIONS)


def test_phases_follow_each_other_without_restarting_at_zero():
    """La fin d'une phase est exactement le début de la suivante : la barre ne recule pas."""
    for current, following in zip(PHASES[:-1], PHASES[1:], strict=True):
        end = phase_progress(current, 10, 10)
        start = phase_progress(following, 0, 10)
        assert end is not None and start is not None
        assert start[0] == end[0]
        assert end[1] == start[1] == 100


def test_progress_stays_monotonic_inside_a_phase():
    values = [phase_progress(PHASE_VISUAL, done, 200)[0] for done in (0, 50, 100, 150, 200)]
    assert values == sorted(values)
    assert values[0] < values[-1]


def test_unknown_phase_keeps_its_own_scale():
    """Un worker qui publie déjà une progression globale ne doit pas être recalé."""
    assert phase_progress("Autre travail", 3, 10) is None


def test_scan_announces_the_inventory_before_any_total(qapp, tmp_path, monkeypatch):
    """L'inventaire s'annonce sans total : la fenêtre affiche alors une bande animée."""
    monkeypatch.setattr("azimut.core.workers._PROGRESS_INTERVAL", 0)
    (tmp_path / "a.bin").write_bytes(b"x" * 16)
    (tmp_path / "b.bin").write_bytes(b"x" * 16)
    worker = ScanWorker(ScanOptions(folder_a=tmp_path))
    seen: list[tuple[int, int, str]] = []
    worker.progress.connect(lambda done, total, label: seen.append((done, total, label)))
    worker.do_work()
    assert seen[0] == (0, 0, PHASE_INVENTORY)
    assert seen[-1] == (100, 100, "")          # une analyse terminée remplit la barre


def test_phase_boundaries_survive_the_progress_rate_limiter(qapp):
    """La fin d'une phase est un jalon, même quand sa valeur globale reste sous 100."""
    worker = ScanWorker(ScanOptions(folder_a=Path(".")))
    seen: list[tuple[int, int]] = []
    worker.progress.connect(lambda done, total, _label: seen.append((done, total)))
    worker.emit_progress(1, 100, PHASE_QUICK)     # une émission intermédiaire proche
    worker.emit_progress(100, 100, PHASE_QUICK)   # fin immédiate : 35 % global
    worker.emit_progress(100, 100, PHASE_FULL)    # fin suivante : 65 % global
    assert seen[-2:] == [(35, 100), (65, 100)]


def test_the_last_phase_brings_the_global_bar_to_100():
    assert phase_progress(PHASE_DIMENSIONS, 1, 1) == (100, 100)


def test_scan_worker_emits_one_global_scale(qapp, tmp_path, monkeypatch):
    # Le limiteur de BaseWorker (10 émissions/s) masquerait les fins de phase rapprochées.
    monkeypatch.setattr("azimut.core.workers._PROGRESS_INTERVAL", 0)
    worker = ScanWorker(ScanOptions(folder_a=tmp_path))
    seen: list[tuple[int, int]] = []
    worker.progress.connect(lambda done, total, _label: seen.append((done, total)))
    for phase in (PHASE_QUICK, PHASE_FULL, PHASE_VISUAL):
        worker.emit_progress(10, 10, phase)          # fin de phase : toujours émise
    assert seen == [(35, 100), (65, 100), (90, 100)]


def test_enter_folder_locks_deduplique_avant_path_key(monkeypatch):
    import contextlib
    from contextlib import ExitStack

    from azimut.modules.dedup import workers as dedup_workers

    calls: list[tuple[str, bool]] = []
    locked: list[Path] = []

    def fake_path_key(path, resolve=False):
        calls.append((str(path), resolve))
        return f"key-{path}"

    @contextlib.contextmanager
    def fake_lock(path):
        locked.append(Path(path))
        yield

    monkeypatch.setattr(dedup_workers, "path_key", fake_path_key)
    monkeypatch.setattr(dedup_workers, "folder_lock", fake_lock)
    roots = [Path("/b"), Path("/a"), *([Path("/a")] * 10_000)]
    with ExitStack() as stack:
        dedup_workers._enter_folder_locks(stack, roots)
    assert len(calls) == 2
    assert locked == [Path("/a"), Path("/b")]
