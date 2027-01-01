"""Préférences utilisateur : un dictionnaire plat à clés pointées, enregistré en JSON."""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, Signal

from azimut.core.fsutil import atomic_write_text, document_lock, open_regular
from azimut.core.i18n import AUTO, normalize_language
from azimut.core.logs import get_logger
from azimut.core.paths import user_config_dir

_log = get_logger("prefs")

ZOOM_MIN, ZOOM_MAX = 0.8, 1.6
MAX_PREFS_BYTES = 1_048_576
_APPEARANCES = ("system", "dark", "light")
# Kits de couleurs : « azimut » est la palette d'origine ; les autres déclinent la même
# architecture en clair et en sombre. Les identifiants gardent leurs anciens noms de
# couleur pour relire les préférences ; les noms affichés suivent la couleur d'accent
# (voir kit_display_name dans theme.py). Toute valeur inconnue retombe sur « azimut ».
KITS: tuple[str, ...] = ("azimut", "dune", "boreale", "graphite", "amethyste")
# Styles d'interface : « neumorphism » sculpte les surfaces en relief doux (ombres claires
# et sombres) et s'applique par défaut ; « basic » est le rendu historique.
# Toute valeur inconnue revient au style par défaut.
STYLES: tuple[str, ...] = ("basic", "neumorphism")
DEFAULT_STYLE = "neumorphism"
_BOOL_KEYS = ("reduce_motion", "reduce_transparency", "high_contrast", "notification_sound",
              "welcome_seen", "updates.check", "appimage_setup_offered")
_STR_KEYS = ("binaries.ffmpeg", "binaries.ffprobe", "binaries.exiftool", "last_dir",
             "updates.last_check", "updates.skipped_version", "updates.highest_seen",
             "updates.highest_published_at")
DEFAULTS: dict[str, Any] = {
    # Apparence retenue d'un lancement à l'autre ; « system » suit le réglage du bureau.
    "theme": "system",
    # Kit de couleurs, indépendant du mode clair/sombre ; « azimut » est l'original.
    "kit": "azimut",
    # Style des surfaces, indépendant du thème et du kit ; Neumorphism est le défaut.
    "style": DEFAULT_STYLE,
    "zoom": 1.0,
    "reduce_motion": False,
    "reduce_transparency": False,
    "high_contrast": False,
    "notification_sound": True,
    "welcome_seen": False,
    # AppImage : la proposition de déplacer l'AppImage dans ~/Applications et de créer un
    # raccourci sur le Bureau n'est faite qu'une fois au démarrage.
    "appimage_setup_offered": False,
    # Mises à jour : vérification automatique au démarrage (opt-out), au plus une fois/24 h.
    "updates.check": True,
    "updates.last_check": "",
    "updates.skipped_version": "",
    "updates.highest_seen": "",
    "updates.highest_published_at": "",
    # Papicons reste le thème d'icônes par défaut ; Solar, Vadivam et « animated » ne sont
    # appliqués que lorsqu'ils ont été choisis explicitement dans les Préférences.
    "icon_theme": "papicons",
    # Marquage de la ligne sélectionnée dans toute l'application (barre ou encadrement).
    "selection_style": "bar",
    "language": AUTO,
    "binaries.ffmpeg": "",
    "binaries.ffprobe": "",
    "binaries.exiftool": "",
    "last_dir": "",
}


def normalize_kit(value: Any) -> str:
    """Kit de couleurs valide ; toute valeur absente ou inconnue revient à « azimut »."""
    name = str(value or "").strip().lower()
    return name if name in KITS else "azimut"


def normalize_style(value: Any) -> str:
    """Style d'interface valide ; toute valeur absente ou inconnue revient au style par défaut."""
    name = str(value or "").strip().lower()
    return name if name in STYLES else DEFAULT_STYLE


def _normalize(key: str, value: Any) -> Any:
    """Valide les clés standard à la lecture ; les autres clés sont renvoyées telles quelles."""
    if key in _BOOL_KEYS:
        return bool(value)
    if key == "language":
        return normalize_language(value) or DEFAULTS["language"]
    if key == "theme":
        name = str(value or "system").strip().lower()
        return name if name in _APPEARANCES else DEFAULTS["theme"]
    if key == "kit":
        return normalize_kit(value)
    if key == "style":
        return normalize_style(value)
    if key == "zoom":
        try:
            z = float(value)
        except (TypeError, ValueError):
            return DEFAULTS["zoom"]
        if z != z:                                   # NaN
            return DEFAULTS["zoom"]
        return min(ZOOM_MAX, max(ZOOM_MIN, z))
    if key in _STR_KEYS:
        return value if isinstance(value, str) else ""
    return value


class Preferences(QObject):
    """Préférences globales. Signal ``changed(clé, nouvelle valeur)``."""

    changed = Signal(str, object)
    saveFailed = Signal(str)                  # écriture impossible : rien n'a changé en mémoire

    _instance: "Preferences | None" = None
    _instance_lock = threading.Lock()

    def __init__(self, path: Path | None = None, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._path = Path(path) if path is not None else user_config_dir() / "preferences.json"
        self._lock = threading.RLock()
        self._data: dict[str, Any] = self._load()

    @classmethod
    def instance(cls) -> "Preferences":
        """Singleton paresseux."""
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    @property
    def path(self) -> Path:
        return self._path

    def _read_disk(self) -> dict[str, Any] | None:
        """Contenu du fichier, ou ``None`` s'il est absent, illisible ou mal formé."""
        try:
            with open_regular(self._path, max_bytes=MAX_PREFS_BYTES) as f:
                raw = json.load(f)
        except (OSError, ValueError, UnicodeError, RecursionError):
            return None
        return dict(raw) if isinstance(raw, dict) else None

    def _load(self) -> dict[str, Any]:
        """Lecture tolérante : absent, illisible ou mal formé → dictionnaire vide."""
        return self._read_disk() or {}

    def contains(self, key: str) -> bool:
        """Vrai si la clé a été écrite explicitement (par opposition au défaut)."""
        with self._lock:
            return key in self._data

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            if key in self._data:
                return _normalize(key, self._data[key])
        return default if default is not None else DEFAULTS.get(key)

    def set(self, key: str, value: Any) -> None:
        """Enregistre (écriture atomique) puis émet ``changed``."""
        self.update({key: value})

    def update(self, values: dict[str, Any]) -> None:
        """Enregistre plusieurs clés en une écriture atomique, puis émet ``changed`` pour chacune.

        Un verrou inter-processus protège la lecture-fusion-écriture : deux instances qui
        modifient des clés différentes ne s'effacent plus mutuellement. L'écriture a lieu
        avant toute mutation en mémoire : si elle échoue, la mémoire reste alignée sur le
        disque, aucun signal ``changed`` n'est émis et ``saveFailed`` prévient l'appelant.
        """
        if not values:
            return
        failure: str | None = None
        with self._lock:
            with document_lock(self._path):
                disk = self._read_disk()
                base = dict(self._data) if disk is None else disk
                snapshot = {**base, **values}
                text = json.dumps(snapshot, indent=2, ensure_ascii=False, sort_keys=True)   # TypeError avant toute mutation
                try:
                    atomic_write_text(self._path, text)
                except OSError as e:
                    _log.error("Préférences non enregistrées (%s) : %s", self._path, e)
                    failure = str(e) or type(e).__name__
                else:
                    self._data = snapshot
            stored = ([(key, _normalize(key, value)) for key, value in values.items()]
                      if failure is None else [])
        if failure is not None:
            self.saveFailed.emit(failure)
            return
        for key, value in stored:
            self.changed.emit(key, value)

    def module(self, module_id: str) -> "ModulePrefs":
        return ModulePrefs(self, module_id)


class ModulePrefs:
    """Préférences d'un module : clés stockées sous « modules.<id>.<clé> »."""

    def __init__(self, prefs: Preferences, module_id: str) -> None:
        self._prefs = prefs
        self._id = module_id

    def _key(self, key: str) -> str:
        return f"modules.{self._id}.{key}"

    def get(self, key: str, default: Any = None) -> Any:
        return self._prefs.get(self._key(key), default)

    def set(self, key: str, value: Any) -> None:
        self._prefs.set(self._key(key), value)

    def update(self, values: dict[str, Any]) -> None:
        """Enregistre plusieurs clés du module en une seule écriture."""
        self._prefs.update({self._key(key): value for key, value in values.items()})
