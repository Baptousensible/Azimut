"""Gestionnaire global : journalisation et délégation de Ctrl+C."""
from __future__ import annotations

import sys

from azimut.core import crash


def test_hook_logs_and_does_not_raise(monkeypatch, caplog):
    previous = sys.excepthook
    monkeypatch.setattr(crash.QApplication, "instance", staticmethod(lambda: None))
    try:
        hook = crash.install_exception_hook()
        try:
            raise RuntimeError("boum")
        except RuntimeError:
            hook(*sys.exc_info())
        assert any("Exception non gérée" in record.message for record in caplog.records)
    finally:
        sys.excepthook = previous


def test_keyboard_interrupt_uses_previous_hook(monkeypatch):
    calls = []
    monkeypatch.setattr(sys, "excepthook", lambda *args: calls.append(args))
    hook = crash.install_exception_hook()
    try:
        raise KeyboardInterrupt
    except KeyboardInterrupt:
        hook(*sys.exc_info())
    assert calls and calls[0][0] is KeyboardInterrupt
    sys.excepthook = sys.__excepthook__
