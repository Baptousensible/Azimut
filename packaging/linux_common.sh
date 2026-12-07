#!/usr/bin/env bash
# Fonctions communes aux paquets Linux d'Azimut (.deb, .rpm, archive portable).
# Ce fichier n'est pas exécuté seul : il est chargé par make_deb.sh, make_rpm.sh et make_tarball.sh.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PYTHON="${PYTHON:-python3}"
VERSION="$("$PYTHON" packaging/print_version.py)"
MACHINE="$(uname -m)"
case "$MACHINE" in
  x86_64|amd64)  ARCH="x86_64"  ; DEBARCH="amd64" ; RPMARCH="x86_64"  ;;
  aarch64|arm64) ARCH="aarch64" ; DEBARCH="arm64" ; RPMARCH="aarch64" ;;
  *)
    echo "ERREUR : architecture non prise en charge : $MACHINE (attendu : x86_64 ou aarch64)." >&2
    exit 1
    ;;
esac
DIST="dist/Azimut"


require_dist() {
  # Vérifie que le build PyInstaller (mode dossier) est présent.
  if [ ! -x "$DIST/Azimut" ]; then
    echo "ERREUR : $DIST/Azimut est introuvable. Lancez d'abord : python packaging/build.py" >&2
    exit 1
  fi
}


prepare_icons() {
  # Régénère les icônes si le PNG de référence manque ou est plus récent.
  local stamp=packaging/icons/hicolor/256x256/apps/azimut.png
  if [ ! -f "$stamp" ] || [ packaging/azimut.png -nt "$stamp" ]; then
    "$PYTHON" packaging/make_icons.py
  fi
}


write_icons() {
  # Installe toute l'arborescence hicolor (16 → 512 px) sous <racine>/usr/share/icons.
  local root="$1"
  prepare_icons
  install -d "$root/usr/share/icons"
  cp -a packaging/icons/hicolor "$root/usr/share/icons/"
}


write_icon() {
  # Écrit l'icône 256×256 d'Azimut à l'emplacement demandé (.DirIcon, racine d'archive…).
  local dest="$1"
  prepare_icons
  install -Dm644 packaging/icons/hicolor/256x256/apps/azimut.png "$dest"
}


write_desktop() {
  # Écrit l'entrée de menu commune (le binaire installé s'appelle « azimut »).
  local dest="$1"
  cat > "$dest" <<'EOF'
[Desktop Entry]
Type=Application
Name=Azimut
GenericName=Utilitaires pour fichiers
Comment=Suite d'utilitaires pour fichiers photo, vidéo, audio et JSON
Exec=azimut
TryExec=azimut
Icon=azimut
Terminal=false
Categories=Utility;Graphics;AudioVideo;
Keywords=photo;video;audio;convert;dedup;rename;tags;
StartupNotify=true
EOF
}
