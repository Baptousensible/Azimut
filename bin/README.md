# Binaires embarqués

Azimut utilise **FFmpeg**, **FFprobe** et **ExifTool**. Ils sont cherchés dans cet ordre :

1. ce dossier (`bin/<plateforme>/`, ou `bin/<plateforme>/` à l'intérieur du paquet figé) ;
2. le chemin personnalisé défini dans « Préférences… » ;
3. le `PATH` du système.

Les binaires ne sont **pas** fournis avec le dépôt. `python packaging/build.py` les télécharge
automatiquement s'ils manquent, avec `packaging/fetch_binaries.py` et le verrou
`packaging/binaries.lock.json`. Le build échoue si le téléchargement est impossible : il ne
produit pas de paquet incomplet. Pour télécharger sans construire :

```bash
python packaging/fetch_binaries.py
```

Pour un build de développement sans binaires embarqués :

```bash
AZIMUT_SKIP_BINARIES=1 python packaging/build.py
```

Ce paquet n'est alors pas « clé en main » : il dépend du `PATH` ou des préférences.

## Arborescence attendue

```
bin/
├── README.md
├── windows-x64/               ← ffmpeg.exe, ffprobe.exe, exiftool.exe, exiftool_files/
├── windows-arm64/             ← FFmpeg/FFprobe ARM64 natifs + ExifTool x64 (émulé)
│   ├── ffmpeg.exe
│   ├── ffprobe.exe
│   ├── exiftool.exe
│   ├── exiftool_files/        ← dossier voisin d'exiftool.exe (obligatoire)
│   └── BINARIES-SOURCES.txt
├── linux-x64/
│   ├── ffmpeg
│   ├── ffprobe
│   ├── exiftool               ← lanceur fourni par Azimut
│   ├── exiftool-perl/
│   │   ├── exiftool           ← script Perl d'ExifTool
│   │   └── lib/               ← bibliothèques Perl d'ExifTool
│   ├── perl/bin/perl          ← Perl portable, aucun Perl système requis
│   └── BINARIES-SOURCES.txt
├── macos-arm64/               ← même structure que linux-x64
└── macos-x64/                 ← même structure que linux-x64
```

`BINARIES-SOURCES.txt` est écrit par le téléchargement : il donne l'URL et l'empreinte de chaque
archive. Il doit rester avec les binaires.

## Permissions (Linux / macOS)

```bash
chmod +x bin/macos-x64/ffmpeg bin/macos-x64/ffprobe bin/macos-x64/exiftool
chmod +x bin/macos-x64/perl/bin/perl
```

Sous macOS, un binaire téléchargé peut être mis en quarantaine par le système :

```bash
xattr -dr com.apple.quarantine bin/macos-x64
```

## Git

Le `.gitignore` ignore le contenu de `bin/*/` et ne conserve que ce fichier. Ne committez pas
ces archives : elles sont volumineuses et `packaging/fetch_binaries.py` les reconstruit à
l'identique grâce au verrou. Si vous devez vraiment les versionner, utilisez Git LFS ou un
stockage séparé.
