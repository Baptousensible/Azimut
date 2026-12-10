"""Tailles d'icônes attendues par chaque système d'exploitation.

Source unique, sans Qt : ``packaging/make_icons.py`` (fichiers .ico, .icns et hicolor),
``azimut/ui/icons.py`` (icône de fenêtre QIcon) et les tests lisent les mêmes listes.

Chaque liste suit les recommandations de l'éditeur :

- Windows attend les crans cibles de la barre des tâches, du menu Démarrer et des
  résultats de recherche (100 % → 16 px, 125 % → 20 px, 150 % → 24 px, 200 % → 32 px…),
  jusqu'au cran 256 px, le plus grand accepté par le format ICO. Sans ces crans exacts,
  Windows réduit le voisin, ce qui rend l'icône floue.
- macOS attend les emplacements du gabarit Big Sur et suivants : 16 et 32 px en ARGB
  (comme ``iconutil``), puis 128 → 1024 px en PNG, avec leurs crans 2×.
- Linux suit la liste de tailles du thème hicolor freedesktop (16 → 512 px, ``scalable``
  en plus), utilisée par GNOME, KDE et les bureaux HiDPI.
"""
from __future__ import annotations

import sys

# Crans cibles Windows (AppList) : contexte, barre des tâches et épingles du menu Démarrer.
# 128 est ajouté : courant dans la coquille pour les vues « grande icône ».
WINDOWS_SHELL_SIZES: tuple[int, ...] = (
    16, 20, 24, 30, 32, 36, 40, 48, 60, 64, 72, 80, 96, 128, 256)

# Emplacements ICNS : identifiant du bloc, taille du PNG ou du dessin en pixels, encodage.
# C'est la disposition exacte produite par `iconutil -c icns` sur macOS 14+ : les crans
# 16 et 32 px sont des plans ARGB compressés (ic04/ic05), pas des PNG ; les tailles
# supérieures et les crans 2× sont des PNG. Les types PNG 16/32 px (icp4/icp5/icp6)
# ne sont pas utilisés : AppKit les rend mal dans le Finder et le Dock.
MACOS_ICNS_SLOTS: tuple[tuple[str, int, str], ...] = (
    ("ic04", 16, "argb"),    # 16 pt, 1×
    ("ic05", 32, "argb"),    # 32 pt, 1× (aussi 16 pt, 2× côté Finder)
    ("ic07", 128, "png"),    # 128 pt, 1×
    ("ic08", 256, "png"),    # 128 pt, 2×
    ("ic09", 512, "png"),    # 256 pt, 2× / 512 pt, 1×
    ("ic10", 1024, "png"),   # 512 pt, 2×
    ("ic11", 32, "png"),     # 16 pt, 2×
    ("ic12", 64, "png"),     # 32 pt, 2×
    ("ic13", 256, "png"),    # 128 pt, 2×
    ("ic14", 512, "png"),    # 256 pt, 2×
)

# Crans utiles à l'icône de fenêtre macOS : tous les emplacements jusqu'à 512 px.
# Le Dock lit l'ICNS, pas ce QIcon : le cran 1024 n'a pas à être rastérisé en mémoire.
MACOS_RUNTIME_SIZES: tuple[int, ...] = tuple(
    sorted({size for _kind, size, _encoding in MACOS_ICNS_SLOTS if size <= 512}))

# Thème hicolor freedesktop : tous les crans PNG standard, du menu au dock HiDPI.
LINUX_HICOLOR_SIZES: tuple[int, ...] = (16, 22, 24, 32, 36, 48, 64, 72, 96, 128, 192, 256, 512)

# Icône de fenêtre : mêmes crans que les fichiers, pour que Qt prenne le cran exact
# (par exemple 72 px pour un pictogramme de 48 px à 150 % de mise à l'échelle).
RUNTIME_SIZES: dict[str, tuple[int, ...]] = {
    "win32": WINDOWS_SHELL_SIZES,
    "darwin": MACOS_RUNTIME_SIZES,
    "linux": LINUX_HICOLOR_SIZES,
}


def runtime_sizes(platform: str | None = None) -> tuple[int, ...]:
    """Crans de l'icône de fenêtre pour une plateforme (Linux par défaut)."""
    return RUNTIME_SIZES.get(platform or sys.platform, LINUX_HICOLOR_SIZES)
