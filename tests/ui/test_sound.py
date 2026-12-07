"""Son de notification : actif portable, préférence et lecture tolérante."""
from __future__ import annotations

import wave

from azimut.core.paths import resource_path
from azimut.core.prefs import DEFAULTS
from azimut.ui import sound


def test_notification_sound_is_a_portable_wav():
    """WAV PCM mono 44,1 kHz : le seul format que QSoundEffect lit partout."""
    path = resource_path("sounds", "notification.wav")
    assert path.is_file()
    with wave.open(str(path), "rb") as wav:
        assert wav.getnchannels() == 1
        assert wav.getsampwidth() == 2
        assert wav.getframerate() == 44100
        duration = wav.getnframes() / wav.getframerate()
    assert 0.5 <= duration <= 3.0, "un son de notification doit rester bref"


def test_notification_sound_is_enabled_by_default():
    assert DEFAULTS["notification_sound"] is True


class _FakeEffect:
    def __init__(self) -> None:
        self.plays = 0

    def play(self) -> None:
        self.plays += 1


def _with_preference(monkeypatch, enabled: bool) -> _FakeEffect:
    """Remplace la préférence et l'effet Qt ; renvoie l'effet observé."""
    class _Prefs:
        def get(self, key, default=None):
            return enabled if key == "notification_sound" else default

    monkeypatch.setattr(sound.Preferences, "instance", staticmethod(lambda: _Prefs()))
    monkeypatch.setattr(sound, "_unavailable", False)
    effect = _FakeEffect()
    monkeypatch.setattr(sound, "_effect", effect)
    return effect


def test_notification_sound_can_be_disabled(monkeypatch):
    effect = _with_preference(monkeypatch, False)
    sound.play_notification_sound()
    assert effect.plays == 0


def test_notification_sound_plays_when_enabled(monkeypatch):
    effect = _with_preference(monkeypatch, True)
    sound.play_notification_sound()
    assert effect.plays == 1


def test_notification_toast_requests_the_sound(qapp, monkeypatch):
    """Un toast de fin de traitement déclenche le son une seule fois."""
    from PySide6.QtWidgets import QWidget

    from azimut.ui import notification

    calls = []
    monkeypatch.setattr(notification, "play_notification_sound", lambda: calls.append(True))
    notification.notify_window(QWidget(), "Convert", "Traitement terminé.")
    assert calls == [True]
