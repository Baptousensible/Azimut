#!/usr/bin/env bash
# Construit release/Azimut-<version>-linux-x86_64.AppImage à partir de dist/Azimut (PyInstaller, mode dossier).
#
# Usage : bash packaging/make_appimage.sh [--appdir-only]
#   --appdir-only : prépare build/Azimut.AppDir sans télécharger appimagetool ni produire l'AppImage.
#
# Prérequis : python packaging/build.py déjà exécuté ; sur la machine de build, les bibliothèques
# listées dans EXTRA_LIBS (paquets libxcb-* et libxkbcommon-x11) pour les embarquer si PyInstaller les a manquées.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PYTHON="${PYTHON:-python3}"
ARCH="${ARCH:-x86_64}"
VERSION="$("$PYTHON" packaging/print_version.py)"
DIST="dist/Azimut"
APPDIR="build/Azimut.AppDir"
OUT_DIR="release"
OUT="$OUT_DIR/Azimut-$VERSION-linux-$ARCH.AppImage"

if [ ! -x "$DIST/Azimut" ]; then
  echo "ERREUR : $DIST/Azimut est introuvable. Lancez d'abord : python packaging/build.py" >&2
  exit 1
fi

echo "==> Préparation de $APPDIR"
rm -rf "$APPDIR"
mkdir -p "$APPDIR/usr/lib" "$APPDIR/usr/share/applications" \
  "$APPDIR/usr/share/metainfo" "$OUT_DIR"
cp -a "$DIST" "$APPDIR/usr/lib/azimut"
install -m 0644 LICENSE THIRD_PARTY_NOTICES.md "$APPDIR/"

# --- Bibliothèques de la plateforme Qt « xcb » (souvent absentes des systèmes légers) ---------------
# PyInstaller embarque normalement celles qu'il détecte ; on complète si l'une manque (sans jamais
# remplacer une bibliothèque déjà présente). Les pilotes graphiques (GL/EGL) restent ceux du système.
INTERNAL="$APPDIR/usr/lib/azimut/_internal"
[ -d "$INTERNAL" ] || INTERNAL="$APPDIR/usr/lib/azimut"
EXTRA_LIBS=(
  libxcb-cursor.so.0 libxcb-icccm.so.4 libxcb-image.so.0 libxcb-keysyms.so.1
  libxcb-render-util.so.0 libxcb-xkb.so.1 libxcb-xinerama.so.0 libxcb-shape.so.0
  libxcb-util.so.1 libxkbcommon-x11.so.0
)
case "$ARCH" in aarch64) LDARCH="AArch64" ;; *) LDARCH="x86-64" ;; esac
for lib in "${EXTRA_LIBS[@]}"; do
  if [ -n "$(find "$INTERNAL" -maxdepth 4 -name "$lib*" -print -quit 2>/dev/null)" ]; then
    continue
  fi
  src="$( (/sbin/ldconfig -p 2>/dev/null || ldconfig -p 2>/dev/null || true) \
          | awk -v l="$lib" -v a="$LDARCH" '$1 == l && index($0, a) {print $NF; exit}')"
  if [ -n "$src" ] && [ -f "$src" ]; then
    cp -L "$src" "$INTERNAL/$lib"
    echo "    + $lib (complété depuis $src)"
  else
    echo "    AVERTISSEMENT : $lib introuvable sur cette machine ; non embarqué." >&2
  fi
done

# --- Point d'entrée, entrée de menu et icônes --------------------------------------------------------
cat > "$APPDIR/AppRun" <<'EOF'
#!/bin/sh
HERE="$(dirname "$(readlink -f "$0")")"
exec "$HERE/usr/lib/azimut/Azimut" "$@"
EOF
chmod +x "$APPDIR/AppRun"

# Jeu hicolor complet (16 → 512 px), comme les paquets .deb/.rpm, et icône racine 256.
# Toujours régénéré depuis le logo : le script est idempotent et prend une seconde.
"$PYTHON" packaging/make_icons.py
mkdir -p "$APPDIR/usr/share/icons"
cp -a packaging/icons/hicolor "$APPDIR/usr/share/icons/"
install -Dm644 packaging/icons/hicolor/256x256/apps/azimut.png "$APPDIR/azimut.png"
ln -sf azimut.png "$APPDIR/.DirIcon"

cat > "$APPDIR/azimut.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Azimut
GenericName=Utilitaires pour fichiers
Comment=Suite d'utilitaires pour fichiers photo, vidéo, audio et JSON
Exec=Azimut
Icon=azimut
StartupWMClass=Azimut
Terminal=false
Categories=Utility;Graphics;AudioVideo;
X-AppImage-Version=$VERSION
EOF
cp "$APPDIR/azimut.desktop" "$APPDIR/usr/share/applications/azimut.desktop"
install -m 0644 packaging/org.azimut.suite.metainfo.xml \
  "$APPDIR/usr/share/metainfo/org.azimut.suite.metainfo.xml"

if [ "${1:-}" = "--appdir-only" ]; then
  echo "==> AppDir prête : $APPDIR (--appdir-only : AppImage non générée)"
  exit 0
fi

# --- Génération de l'AppImage -------------------------------------------------------------------------
TOOL="build/appimagetool-$ARCH.AppImage"
APPIMAGETOOL_VERSION="1.9.1"
case "$ARCH" in
  x86_64)  APPIMAGETOOL_SHA256="ed4ce84f0d9caff66f50bcca6ff6f35aae54ce8135408b3fa33abfc3cb384eb0" ;;
  aarch64) APPIMAGETOOL_SHA256="f0837e7448a0c1e4e650a93bb3e85802546e60654ef287576f46c71c126a9158" ;;
  *) echo "ERREUR : architecture sans appimagetool épinglé : $ARCH" >&2; exit 1 ;;
esac

sha256_file() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{print $1}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | awk '{print $1}'
  else
    echo "ERREUR : ni sha256sum ni shasum disponible pour vérifier appimagetool." >&2
    exit 1
  fi
}

verify_tool() {
  [ -f "$TOOL" ] && [ "$(sha256_file "$TOOL")" = "$APPIMAGETOOL_SHA256" ]
}

if [ -e "$TOOL" ] && ! verify_tool; then
  echo "AVERTISSEMENT : appimagetool en cache ne correspond pas à l'empreinte attendue ; retéléchargement." >&2
  rm -f "$TOOL"
fi
if [ ! -x "$TOOL" ]; then
  echo "==> Téléchargement d'appimagetool $APPIMAGETOOL_VERSION"
  TMP_TOOL="$TOOL.tmp.$$"
  rm -f "$TMP_TOOL"
  if ! curl -fL --retry 4 --retry-delay 3 -o "$TMP_TOOL" \
      "https://github.com/AppImage/appimagetool/releases/download/$APPIMAGETOOL_VERSION/appimagetool-$ARCH.AppImage"; then
    rm -f "$TMP_TOOL"
    echo "ERREUR : téléchargement d'appimagetool impossible." >&2
    exit 1
  fi
  ACTUAL_SHA256="$(sha256_file "$TMP_TOOL")"
  if [ "$ACTUAL_SHA256" != "$APPIMAGETOOL_SHA256" ]; then
    rm -f "$TMP_TOOL"
    echo "ERREUR : empreinte SHA-256 d'appimagetool incorrecte (attendu $APPIMAGETOOL_SHA256, obtenu $ACTUAL_SHA256)." >&2
    exit 1
  fi
  mv -f "$TMP_TOOL" "$TOOL"
  chmod 700 "$TOOL"
fi
if ! verify_tool; then
  echo "ERREUR : appimagetool présent mais empreinte SHA-256 invalide ; exécution refusée." >&2
  exit 1
fi

echo "==> Création de $OUT"
rm -f "$OUT"
# APPIMAGE_EXTRACT_AND_RUN=1 : fonctionne même sans FUSE (cas des conteneurs et de certains runners).
ARCH="$ARCH" APPIMAGE_EXTRACT_AND_RUN=1 "$TOOL" --no-appstream "$APPDIR" "$OUT"
chmod +x "$OUT"
ls -lh "$OUT"
