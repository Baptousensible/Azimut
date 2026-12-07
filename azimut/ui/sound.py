"""Son de notification, joué à la fin d'un traitement.

Le fichier livré est un WAV PCM 16 bits, mono, 44,1 kHz : c'est le format que
``QSoundEffect`` restitue de la même façon sous Windows, macOS et Linux, sans
dépendre d'un décodeur ou d'un greffon audio supplémentaire. Le son reste
facultatif : la préférence ``notification_sound`` le coupe, et toute absence de
Qt Multimedia ou de sortie audio se traduit par un silence, jamais par une erreur
visible.

Pour remplacer le son, déposer un autre WAV dans ``azimut/resources/sounds/``
sous le même nom : aucun autre fichier n'est à modifier.
"""
from __future__ import annotations

from PySide6.QtCore import QUrl

from azimut.core.logs import get_logger
from azimut.core.paths import resource_path
from azimut.core.prefs import Preferences

log = get_logger(__name__)

VOLUME = 0.6
_SOUND_FILE = ("sounds", "notification.wav")

_effect = None
_unavailable = False


def play_notification_sound() -> None:
    """Joue le son de notification si l'utilisateur l'a laissé activé.

    L'effet est créé au premier appel puis réutilisé : ``QSoundEffect`` garde le
    fichier en mémoire et rejoue sans latence. Un échec (module absent, pas de
    périphérique audio) désactive les tentatives suivantes pour la session.
    """
    global _effect, _unavailable
    if _unavailable or not Preferences.instance().get("notification_sound", True):
        return
    try:
        if _effect is None:
            from PySide6.QtMultimedia import QSoundEffect

            effect = QSoundEffect()
            effect.setSource(QUrl.fromLocalFile(str(resource_path(*_SOUND_FILE))))
            effect.setVolume(VOLUME)
            _effect = effect
        _effect.play()
    except Exception as exc:                             # audio absent : le silence suffit
        _unavailable = True
        log.debug("Son de notification indisponible : %s", exc)
