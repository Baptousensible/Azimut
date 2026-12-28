"""Réglages d'accessibilité du système, lus sans dépendance obligatoire à Qt.

Les trois fonctions publiques renvoient ``True``/``False`` quand le système expose
le réglage, ``None`` sinon. L'appelant garde la main : une préférence explicite
d'Azimut doit toujours primer sur la valeur du système.
"""
from __future__ import annotations

import configparser
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from azimut.core.logs import get_logger
from azimut.core.system_tools import find_system_tool

log = get_logger(__name__)

_GSETTINGS_TIMEOUT = 0.8
# La même lecture sert souvent au thème, au contraste et aux animations dans la même seconde :
# un cacheévite de relancer quatre processus gsettings au retour dans Azimut. Sa durée couvre
# aussi le préchargement asynchrone fait au démarrage (voir ``prefetch_async``).
_GSETTINGS_TTL = 15.0
_GSETTINGS_CACHE: dict[tuple[str, str], tuple[float, str | None]] = {}
_GSETTINGS_CACHE_LOCK = threading.Lock()
_GSETTINGS_PENDING: dict[tuple[str, str], threading.Event] = {}
_PREFETCH_STARTED = False
_LINUX_KEYS: tuple[tuple[str, str], ...] = (
    ("org.gnome.desktop.interface", "enable-animations"),
    ("org.gnome.desktop.interface", "color-scheme"),
    ("org.gnome.desktop.interface", "gtk-theme"),
    ("org.gnome.desktop.a11y.interface", "high-contrast"),
)


def _cached_gsettings(key: tuple[str, str]) -> tuple[bool, str | None]:
    """(valide, valeur) d'une clé en cache ; ``valide`` est faux une fois le délai écoulé."""
    now = time.monotonic()
    with _GSETTINGS_CACHE_LOCK:
        cached = _GSETTINGS_CACHE.get(key)
    if cached is not None and now - cached[0] < _GSETTINGS_TTL:
        return True, cached[1]
    return False, None


def _store_gsettings(key: tuple[str, str], value: str | None) -> None:
    with _GSETTINGS_CACHE_LOCK:
        _GSETTINGS_CACHE[key] = (time.monotonic(), value)


def _run_gsettings(schema: str, key: str) -> str | None:
    """Lance ``gsettings get`` une fois ; la valeur brute ou None s'il est indisponible."""
    value: str | None = None
    executable = find_system_tool("gsettings", allow_local=True)
    if executable is not None:
        try:
            result = subprocess.run(
                [executable, "get", schema, key],
                capture_output=True, text=True, timeout=_GSETTINGS_TIMEOUT, check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            log.debug("gsettings %s %s indisponible : %s", schema, key, exc)
        else:
            if result.returncode == 0:
                value = result.stdout.strip().strip("'\"")
    return value


def prefetch_async() -> None:
    """Préchauffe en arrière-plan les lectures système coûteuses (gsettings, defaults).

    Le premier thème, contraste ou réglage d'animations ne bloque plus l'interface : les
    processus externes (jusqu'à 0,8 s chacun) tournent en parallèle pendant l'initialisation
    de Qt. L'appel est idempotent et sans effet hors Linux/macOS.
    """
    global _PREFETCH_STARTED
    if sys.platform == "darwin":
        _prefetch_macos()
        return
    if not sys.platform.startswith("linux"):
        return
    with _GSETTINGS_CACHE_LOCK:
        if _PREFETCH_STARTED:
            return
        _PREFETCH_STARTED = True
        pending: list[tuple[tuple[str, str], threading.Event]] = []
        for schema, key in _LINUX_KEYS:
            cache_key = (schema, key)
            cached = _GSETTINGS_CACHE.get(cache_key)
            if cached is not None and time.monotonic() - cached[0] < _GSETTINGS_TTL:
                continue
            event = threading.Event()
            _GSETTINGS_PENDING[cache_key] = event
            pending.append((cache_key, event))

    def worker(cache_key: tuple[str, str], event: threading.Event) -> None:
        try:
            value = _run_gsettings(*cache_key)
            _store_gsettings(cache_key, value)
        finally:
            with _GSETTINGS_CACHE_LOCK:
                _GSETTINGS_PENDING.pop(cache_key, None)
            event.set()

    for cache_key, event in pending:
        threading.Thread(target=worker, args=(cache_key, event), name="azimut-gsettings",
                         daemon=True).start()


def clear_cache() -> None:
    """Oublie les valeurs mémorisées (au retour dans l'application, pour relire le système)."""
    with _GSETTINGS_CACHE_LOCK:
        _GSETTINGS_CACHE.clear()
    _MACOS_CACHE.clear()


def _parse_bool(value: Any) -> bool | None:
    """Convertit les formes renvoyées par gsettings / QSettings / winreg."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return bool(value)
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    if isinstance(value, str):
        text = value.strip().strip("'\"").lower()
        if text in ("true", "yes", "on", "1"):
            return True
        if text in ("false", "no", "off", "0"):
            return False
    return None


def _gsettings_text(schema: str, key: str) -> str | None:
    """Lit la valeur brute d'une clé GSettings ; None si indisponible."""
    cache_key = (schema, key)
    valid, cached = _cached_gsettings(cache_key)
    if valid:
        return cached
    with _GSETTINGS_CACHE_LOCK:
        event = _GSETTINGS_PENDING.get(cache_key)
    if event is not None:
        # Un préchargement est déjà en route : on attend sa valeur au lieu de lancer un
        # second processus. Le délai est borné pour ne jamais figer l'interface indéfiniment.
        event.wait(timeout=_GSETTINGS_TIMEOUT + 0.2)
        valid, cached = _cached_gsettings(cache_key)
        if valid:
            return cached
    value = _run_gsettings(schema, key)
    _store_gsettings(cache_key, value)
    return value


def _gsettings(schema: str, key: str) -> bool | None:
    """Lit une clé GSettings booléenne ; None si gsettings ou la clé n'existe pas."""
    return _parse_bool(_gsettings_text(schema, key))


def _kde_animations_disabled() -> bool | None:
    """KDE : AnimationDurationFactor=0 désactive les animations du bureau."""
    parser = configparser.ConfigParser(interpolation=None)
    try:
        with open(Path.home() / ".config" / "kdeglobals", "r", encoding="utf-8") as handle:
            parser.read_file(handle)
        factor = float(parser.get("KDE", "AnimationDurationFactor"))
    except (OSError, configparser.Error, ValueError):
        return None
    return factor <= 0.0


def _linux_reduce_motion() -> bool | None:
    animations = _gsettings("org.gnome.desktop.interface", "enable-animations")
    if animations is not None:
        return not animations
    return _kde_animations_disabled()


def _kde_color_scheme() -> str | None:
    """KDE : déduit le thème du nom du jeu de couleurs, puis de la luminance du fond."""
    parser = configparser.ConfigParser(interpolation=None)
    try:
        with open(Path.home() / ".config" / "kdeglobals", "r", encoding="utf-8") as handle:
            parser.read_file(handle)
    except (OSError, configparser.Error, UnicodeDecodeError):
        return None
    scheme = parser.get("General", "ColorScheme", fallback="").replace(" ", "").lower()
    if "dark" in scheme:
        return "dark"
    if "light" in scheme:
        return "light"
    try:
        raw = parser.get("Colors:Window", "BackgroundNormal")
        red, green, blue = (float(part.strip()) for part in raw.split(",")[:3])
    except (configparser.Error, ValueError):
        return None
    return "dark" if 0.2126 * red + 0.7152 * green + 0.0722 * blue < 128.0 else "light"


def _linux_color_scheme() -> str | None:
    """KDE puis GNOME/Freedesktop : None si le bureau n'expose rien d'exploitable."""
    desktop = os.environ.get("XDG_CURRENT_DESKTOP", "").lower()
    if "kde" in desktop or "plasma" in desktop:
        kde = _kde_color_scheme()
        if kde is not None:
            return kde
    scheme = (_gsettings_text("org.gnome.desktop.interface", "color-scheme") or "").lower()
    if "dark" in scheme:
        return "dark"
    if "light" in scheme:
        return "light"
    gtk_theme = (_gsettings_text("org.gnome.desktop.interface", "gtk-theme") or "").lower()
    if "dark" in gtk_theme:
        return "dark"
    if gtk_theme:
        return "light"                              # thème GTK clair sans marqueur « light »
    return _kde_color_scheme()


def _kde_high_contrast() -> bool | None:
    """KDE : le nom du jeu de couleurs signale le variant contrasté."""
    parser = configparser.ConfigParser(interpolation=None)
    try:
        with open(Path.home() / ".config" / "kdeglobals", "r", encoding="utf-8") as handle:
            parser.read_file(handle)
        scheme = parser.get("General", "ColorScheme")
    except (OSError, configparser.Error, UnicodeDecodeError):
        return None
    normalized = scheme.replace(" ", "").lower()
    return "highcontrast" in normalized if normalized else None


def _linux_high_contrast() -> bool | None:
    value = _gsettings("org.gnome.desktop.a11y.interface", "high-contrast")
    return value if value is not None else _kde_high_contrast()


def _macos_value(key: str) -> bool | None:
    if sys.platform != "darwin":
        return None
    try:
        from PySide6.QtCore import QSettings
        settings = QSettings("com.apple.universalAccess", QSettings.Format.NativeFormat)
        if settings.contains(key):
            return _parse_bool(settings.value(key))
    except (ImportError, OSError, RuntimeError, TypeError) as exc:
        log.debug("QSettings macOS %s indisponible : %s", key, exc)
    return _macos_defaults(key)


_MACOS_CACHE: dict[str, tuple[float, str | None]] = {}


def _macos_read(key: str) -> str | None:
    """Valeur brute de ``defaults`` (domaine universalAccess, ou ``-g`` pour l'apparence)."""
    cache_key = key
    now = time.monotonic()
    cached = _MACOS_CACHE.get(cache_key)
    if cached is not None and now - cached[0] < _GSETTINGS_TTL:
        return cached[1]
    executable = find_system_tool("defaults", allow_local=True)
    value: str | None = None
    if executable is not None:
        args = ([executable, "read", "-g", "AppleInterfaceStyle"] if key == "__appearance__"
                else [executable, "read", "com.apple.universalAccess", key])
        try:
            result = subprocess.run(args, capture_output=True, text=True,
                                    timeout=_GSETTINGS_TIMEOUT, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            log.debug("defaults macOS %s indisponible : %s", key, exc)
        else:
            if result.returncode == 0:
                value = result.stdout.strip()
            elif key == "__appearance__" and "does not exist" in result.stderr.lower():
                value = "Light"                       # clé absente = apparence claire
    _MACOS_CACHE[cache_key] = (now, value)
    return value


_MACOS_PREFETCHED = False


def _prefetch_macos() -> None:
    """Préchauffe les lectures ``defaults`` de macOS en parallèle."""
    global _MACOS_PREFETCHED
    if _MACOS_PREFETCHED:
        return
    _MACOS_PREFETCHED = True
    for key in ("reduceMotion", "reduceTransparency", "increaseContrast", "__appearance__"):
        threading.Thread(target=_macos_read, args=(key,), name="azimut-defaults",
                         daemon=True).start()


def _macos_defaults(key: str) -> bool | None:
    """Repli sur « defaults read » quand QSettings ne voit pas le domaine global."""
    raw = _macos_read(key)
    return None if raw is None else _parse_bool(raw)


def _windows_reduce_motion() -> bool | None:
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes
        enabled = wintypes.BOOL()
        ok = ctypes.windll.user32.SystemParametersInfoW(   # type: ignore[attr-defined]
            0x1042, 0, ctypes.byref(enabled), 0)            # SPI_GETCLIENTAREAANIMATION
    except (AttributeError, OSError):
        return None
    return (not bool(enabled.value)) if ok else None


def _windows_high_contrast() -> bool | None:
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class HighContrast(ctypes.Structure):
            _fields_ = (("cbSize", wintypes.UINT),
                        ("dwFlags", wintypes.DWORD),
                        ("lpszDefaultScheme", wintypes.LPWSTR))

        state = HighContrast()
        state.cbSize = ctypes.sizeof(state)
        ok = ctypes.windll.user32.SystemParametersInfoW(   # type: ignore[attr-defined]
            0x0042, state.cbSize, ctypes.byref(state), 0)  # SPI_GETHIGHCONTRAST
    except (AttributeError, OSError):
        return None
    return bool(state.dwFlags & 0x00000001) if ok else None   # HCF_HIGHCONTRASTON


def _windows_reduce_transparency() -> bool | None:
    if sys.platform != "win32":
        return None
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as key:
            value, _kind = winreg.QueryValueEx(key, "EnableTransparency")
    except (ImportError, OSError):
        return None
    return not bool(value)


def color_scheme() -> str | None:
    """Thème clair/sombre du système, quand le bureau l'expose."""
    if sys.platform == "darwin":
        raw = _macos_read("__appearance__")
        if raw is None:
            return None
        return "dark" if "dark" in raw.lower() else "light"
    if sys.platform == "win32":
        try:
            import winreg
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
            ) as key:
                value, _kind = winreg.QueryValueEx(key, "AppsUseLightTheme")
        except (ImportError, OSError):
            return None
        return "light" if value else "dark"
    return _linux_color_scheme()


def reduce_motion() -> bool | None:
    """Animations réduites dans les réglages du système ?"""
    if sys.platform == "darwin":
        return _macos_value("reduceMotion")
    if sys.platform == "win32":
        return _windows_reduce_motion()
    return _linux_reduce_motion()


def reduce_transparency() -> bool | None:
    """Transparence réduite dans les réglages du système ?"""
    if sys.platform == "darwin":
        return _macos_value("reduceTransparency")
    if sys.platform == "win32":
        return _windows_reduce_transparency()
    return None                                  # pas de réglage GNOME/KDE équivalent


def high_contrast() -> bool | None:
    """Contraste élevé activé dans les réglages du système ?"""
    if sys.platform == "darwin":
        return _macos_value("increaseContrast")
    if sys.platform == "win32":
        return _windows_high_contrast()
    return _linux_high_contrast()
