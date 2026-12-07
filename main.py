"""Point d'entrée d'Azimut : le lanceur de la suite."""
from __future__ import annotations

import sys

from azimut.core.crash import install_exception_hook
from azimut.launcher.cli import main

install_exception_hook()

if __name__ == "__main__":
    sys.exit(main())
