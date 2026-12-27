# Construire Azimut

## Prérequis

- Python ≥ 3.11 et les dépendances de l'application (`pip install -r requirements.txt`) :
  `PySide6-Essentials` et `PySide6-Addons` (≥ 6.12.1 et < 6.13 pour Python ≥ 3.12 ;
  ≥ 6.11.3 et < 6.12 pour Python 3.11), `Pillow` ≥ 13, `cryptography` ≥ 50, `packaging` ≥ 24,
  `pillow-heif` ≥ 1.8, `rawpy` ≥ 0.19, `send2trash` ≥ 1.8, `psutil` ≥ 5.9.
- **PyInstaller** ≥ 6 : `pip install pyinstaller`.
- Les binaires de la plateforme visée dans `bin/<plateforme>/` (voir `bin/README.md`), téléchargés
  automatiquement par `python packaging/build.py` et vérifiés contre `packaging/binaries.lock.json`
  (voir plus bas). Le build échoue si le téléchargement est impossible : jamais de paquet incomplet.
  Pour un build de développement sans binaires : `AZIMUT_SKIP_BINARIES=1`.
- Le build se fait **sur la plateforme visée** : PyInstaller ne compile pas en croisé.
  Sous macOS, les builds `arm64` et `x64` sont distincts. Sous Windows aussi : le paquet ARM64
  se construit sur Windows 11 ARM64 avec un Python ARM64 (`platform.machine()` vaut `ARM64`),
  et l'ExifTool embarqué (Perl x64) y tourne par émulation x64.
- Pour les paquets Linux : `dpkg-deb` (paquet `dpkg` sous Debian/Ubuntu, `dnf install dpkg` sous Fedora)
  et `rpmbuild` (paquet `rpm-build` sous Fedora/RHEL, `apt-get install rpm` sous Debian/Ubuntu).

## Commandes

Windows (PowerShell) :

```powershell
py -3 -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt pyinstaller
python packaging/build.py
```

Linux / macOS :

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt pyinstaller
python packaging/build.py
```

Fichier unique (déconseillé, voir plus bas) : `AZIMUT_ONEFILE=1 python packaging/build.py`
(PowerShell : `$env:AZIMUT_ONEFILE = "1"`).

Pour ne pas télécharger les binaires (build de développement seulement) :
`AZIMUT_SKIP_BINARIES=1 python packaging/build.py`. Le paquet dépend alors du `PATH` ou des
préférences, et n'est pas « clé en main ».

Équivalent direct : `python -m PyInstaller packaging/azimut.spec --noconfirm --clean`
(mais il faut avoir lancé `python packaging/fetch_binaries.py` avant).

## Accélérateur Rust (inclus dans les paquets officiels)

Azimut embarque une extension Rust optionnelle, `azimut._native` (PyO3, ABI stable Python 3.11+),
qui accélère les traitements lourds de Dedup, Scope, Convert et Live Photos :

- empreintes BLAKE2b des fichiers (audit du contenu Scope, empreintes Dedup) : hachage SIMD, GIL
  libéré pendant le calcul ;
- hachage par lots multi-thread des phases Dedup et Scope (ouverture sans suivre un lien
  symbolique et sans bloquer sur un tube nommé), avec gros fichiers isolés et annulables ;
- empreinte rapide Dedup (échantillons début, milieu, fin) ;
- regroupement des images similaires par dHash 64 bits (composantes proches, puis grappes en étoile) ;
- appariement visuel global de Scope (mêmes candidats, tri et affectation que le repli Python) ;
- lecture des en-têtes d'images (dimensions, orientation EXIF, caractère multi-images) pour JPEG,
  PNG, GIF, BMP, WebP et TIFF, avec repli Pillow pour les autres formats et les conteneurs
  incomplets ou douteux (IEND, image APNG, structure WebP/GIF, IFD TIFF suivante) ;
- sondes d'images et de durées par lot sur plusieurs threads, hors GIL, avec repli fichier par
  fichier si une ancienne extension sans ces fonctions est chargée ;
- durée des conteneurs MP4/MOV/3GP, WebM/MKV, AVI et WAV sans lancer ffprobe pour les cas courants
  (piste ou flux présent), avec repli ffprobe pour les formats, les fichiers sans piste et les
  en-têtes douteux ;
- inventaire Dedup en un passage (parcours, `lstat` pendant l'itération du dossier, filtres,
  déduplication par inode) sur Unix.

Sous Windows, l'ouverture refuse les points de réanalyse (`FILE_FLAG_OPEN_REPARSE_POINT`) puis
contrôle l'attribut `FILE_ATTRIBUTE_REPARSE_POINT` : un lien ou une jonction créé entre le
contrôle et l'ouverture ne peut pas être suivi. Sous Unix, `O_NOFOLLOW` et `O_NONBLOCK` jouent le
même rôle.

Les résultats sont identiques au repli Python pour les cas pris en charge ; les cas limites et
les en-têtes douteux reviennent automatiquement au repli Python, qui reste utilisé si l'extension
est absente, ne se charge pas ou si `AZIMUT_SANS_NATIVE=1`. Les paquets officiels l'incluent :
`packaging/build.py` la compile avant PyInstaller (`AZIMUT_REQUIRE_NATIVE=1` fait échouer le build
si elle manque), `packaging/azimut.spec` l'ajoute au paquet et `packaging/check_selftest.py` refuse
un paquet où `azimut._native` manque. `--selftest` la signale dans le rapport (clé `native`).

Prérequis pour compiler l'extension : Rust stable (`cargo`, par exemple via rustup). PyO3 en ABI
stable n'a pas besoin des en-têtes Python ni de compilation croisée : la même commande est prévue
pour Linux, macOS et Windows. Elle est vérifiée par la CI (`build` et `tests-branches`, cargo
préinstallé), y compris sous Windows et macOS. La CI Linux exécute aussi `cargo fmt --check`
et `cargo clippy --locked --all-targets -- -D warnings` ; les tests unitaires Rust (`cargo test
--locked`, parseurs, ouverture sûre et aides d'inventaire) tournent sous Linux, Windows et macOS.
`native/build.py` définit `PYO3_BUILD_EXTENSION_MODULE=1` pour l'extension distribuée (sans
lier libpython) ; les tests lancés sans cette variable se lient normalement à libpython, qui
doit donc être disponible pour `cargo test` (pas pour `python native/build.py`).

```bash
python native/build.py                            # → azimut/_native.abi3.so (Linux/macOS) ou _native.pyd (Windows)
AZIMUT_SKIP_NATIVE=1 python packaging/build.py    # build de développement sans Rust (repli Python)
AZIMUT_REQUIRE_NATIVE=1 python packaging/build.py # build officiel : échoue si l'extension manque
```

Le dossier cible de Cargo est `build/rust/` (ignoré par Git) et les versions des crates sont
figées dans `native/azimut_core/Cargo.lock` (`cargo build --locked`). `tools/bench_native.py`
compare l'extension au repli Python. Mesures relevées le 18 décembre 2026 sur Linux x86_64
(AMD Ryzen 5 5500U, Python 3.15) ; elles varient selon la machine :

| Tâche | Repli Python | Extension Rust | Gain |
|---|---|---|---|
| BLAKE2b-256 d'un fichier de 256 Mio (blocs de 1 Mio) | 0,444 s (605 Mo/s) | 0,236 s (1136 Mo/s) | ×1,9 |
| Regroupement de 10 000 dHash (tolérance 3) | 56,5 ms | 5,1 ms | ×11,0 |
| Appariement visuel de 400 × 400 images proches (Scope) | 450,6 ms | 9,9 ms | ×45,5 |
| Dimensions de 400 JPEG 640×480 | 17,7 ms (Pillow) | 1,9 ms par lot (6,6 ms unitaire) | ×9,1 |
| Durée d'un MOV de 1,6 s | 147,6 ms (lancement ffprobe) | 0,003 ms par lot (0,010 ms unitaire) | sans processus |
| Inventaire Dedup de 3 000 fichiers | 58,5 ms | 45,3 ms | ×1,3 |

Sur un audit Scope de 480 Mio en 4 threads (120 fichiers de 4 Mio, comme `CompareWorker`), le
hachage passe de 0,40 s avec le repli Python à 0,22 s avec l'extension (×1,8), empreintes
identiques. Un scan Dedup de 100 JPEG réels reste limité par le décodage Pillow (≈0,26 s dans les
deux modes, mêmes 50 groupes).

Sous Windows et macOS, la compilation et l'inclusion dans les paquets sont prises en charge par la
CI (job `test` et job `package`). `tests/core/test_native.py` y vérifie les sondes natives
(unitaire et par lot), les refus de dossiers et de liens, les noms de sortie `.pyd`/`.dll` et
`.abi3.so`/`.dylib`, et le repli Python de l'inventaire quand `os.name != "posix"` (simulé
aussi sous Linux). La CI exécute ce fichier sur `windows-latest`, `macos-15` et Linux avant la
suite complète. En mode fichier unique, `packaging/build.py` n'inspecte pas l'archive mais
l'auto-test du binaire vérifie que `azimut._native` se charge bien.

## Paquets Linux (.deb, .rpm, archive portable)

Une fois `dist/Azimut/` construit (mode dossier) :

```bash
bash packaging/make_deb.sh       # Azimut-<version>-linux-<arch>.deb
bash packaging/make_rpm.sh       # Azimut-<version>-linux-<arch>.rpm
bash packaging/make_tarball.sh   # Azimut-<version>-linux-<arch>.tar.gz
```

Les trois paquets partagent la même disposition : application dans `/opt/azimut`, lanceur
`/usr/bin/azimut`, entrée de menu `azimut.desktop`, métadonnées AppStream
`/usr/share/metainfo/org.azimut.suite.metainfo.xml` et jeu d'icônes hicolor (13 crans,
16 → 512 px ; voir « Icônes » plus bas), pour que chaque bureau prenne le cran exact. L'archive
portable se lance directement depuis son dossier (`./Azimut/Azimut`) et contient les instructions
d'intégration. L'AppImage embarque la même métadonnée sous `usr/share/metainfo/` et reste produite
par `packaging/make_appimage.sh`. Les scripts adaptent l'architecture (`x86_64`/`amd64` ou
`aarch64`/`arm64`) à partir de `uname -m`.

## Icônes : une variante par taille et par système

`python packaging/make_icons.py` déduit toutes les variantes de `azimut/resources/azimut.png`
(1024 × 1024, fond transparent). `python packaging/build.py` le lance à chaque build, juste avant
PyInstaller : un logo remplacé ne peut pas laisser un ancien `.ico` ou `.icns`. La génération est
idempotente. `--check` vérifie qu'un jeu existant est complet et bien encodé, sans rien écrire
(il ne détecte pas un logo plus récent : c'est le rôle de `build.py`).

| Système | Fichiers produits | Variantes de taille |
|---|---|---|
| Windows | `packaging/azimut.ico` (exécutable, installeur, barre des tâches) | 16, 20, 24, 30, 32, 36, 40, 48, 60, 64, 72, 80, 96, 128, 256 px — les crans cibles Win32, pour un rendu net de 100 % à 400 % |
| macOS | `packaging/azimut.icns` (bundle, Dock, Finder) | 10 emplacements, comme `iconutil` : `ic04`/`ic05` en ARGB (16 et 32 px), `ic07` → `ic14` en PNG (128, 256, 512, 1024 px et crans 2× 32, 64, 256, 512) ; dessin de 824 px dans un canevas de 1024 (marge Apple) |
| Linux | `packaging/icons/hicolor/<taille>x<taille>/apps/azimut.png` (.deb, .rpm, AppImage, tar.gz) | 16, 22, 24, 32, 36, 48, 64, 72, 96, 128, 192, 256, 512 px — les 13 crans freedesktop |

L'icône de fenêtre (`QIcon`) reprend les crans de chaque OS : les tailles sont définies
une seule fois dans `azimut/core/icon_sizes.py`, lue par `make_icons.py` et par `azimut/ui/icons.py`.
Un cran ajouté dans une liste part dans le format de cet OS ; le QIcon reprend les valeurs de la table.

Les paquets Linux n'ont pas de dossier `scalable` : le logo source est un PNG. Si un jour
`azimut/resources/azimut.svg` existe, `make_icons.py` l'installe dans
`hicolor/scalable/apps/azimut.svg` et tous les paquets le reprennent automatiquement. Le spec
PyInstaller refuse désormais de construire Windows ou macOS sans `.ico`/`.icns` : jamais d'icône
générique dans un paquet.

## Binaires tiers : le verrou `packaging/binaries.lock.json`

`python packaging/fetch_binaries.py` n'installe plus un fichier qu'il n'a pas relu : le dépôt contient
`packaging/binaries.lock.json`, qui fige pour les cinq plateformes (`linux-x64`, `macos-arm64`,
`macos-x64`, `windows-arm64`, `windows-x64`) l'URL exacte, la taille et l'empreinte SHA-256 de
chaque archive téléchargée (15 archives, une par téléchargement réellement effectué : FFmpeg
System233 ARM64 pour `windows-arm64`, même archive ExifTool que `windows-x64`).

Sans option, le script :

1. lit le verrou **avant tout réseau** ;
2. refuse de continuer si le fichier manque, est illisible, porte un `schema` inconnu ou ne couvre pas
   exactement la plateforme courante — code de sortie **2** ;
3. télécharge **une seule** URL par entrée, compare la taille (`Content-Length`) puis le SHA-256, et n'extrait
   qu'en cas de succès — code **3** si l'un des deux diffère, **4** si l'URL épinglée est injoignable,
   **1** si les binaires installés ne s'exécutent pas ;
4. ne réessaie aucune autre source : un repli contournerait l'épinglage.

En cas d'échec, rien n'est installé et `bin/<plateforme>/` est supprimé ; le message donne la commande de
mise à jour. `BINARIES-SOURCES.txt`, joint au paquet, consigne l'URL, l'empreinte et la mention du verrou.

### Mettre à jour le verrou (mainteneur)

À faire sur une machine connectée, puis **relire le diff** : c'est cette relecture qui vaut validation,
le verrou n'est pas une signature.

```bash
# les cinq plateformes (15 archives)
python packaging/fetch_binaries.py --update-lock

# une seule plateforme (diff qu'on peut tester localement)
python packaging/fetch_binaries.py --update-lock --platform macos-x64

# forcer une branche ou une version
python packaging/fetch_binaries.py --update-lock --ffmpeg-branch master
python packaging/fetch_binaries.py --update-lock --exiftool-version 13.59
```

La commande utilise les sources de découverte habituelles (BtbN, System233 pour Windows ARM64,
Martin Riedl, SourceForge/GitHub, relocatable-perl), recoupe les listes de sommes amont quand elles
existent (checksums BtbN/ExifTool, digest SHA-256 de l'API GitHub pour System233), affiche un diff
par entrée et réécrit le fichier trié par `platform` puis `asset`. Sans changement, elle n'écrit rien. Une URL sans chemin
versionné (`/download/latest/`, `/redirect/latest/`, `/releases/latest/`) est consignée avec
`url_immutable: false` et une `note` : l'empreinte reste alors la seule garantie d'identité.

### Dérogations et options

| Option | Effet |
|---|---|
| `--force` | retélécharge et revérifie même si `bin/<plateforme>/` est complet |
| `--no-selftest` | n'exécute pas les binaires après installation ; **les empreintes sont vérifiées** (`--no-verify` reste accepté comme alias déprécié) |
| `--allow-unpinned` | ignore le verrou et retrouve les anciens replis de source : **aucune garantie d'identité**, jamais en CI ; `BINARIES-SOURCES.txt` porte alors `verrou : IGNORÉ` |
| `--update-lock` | réservé au mainteneur ; seul écrivain du verrou, incompatible avec `--allow-unpinned` |

`AZIMUT_FFMPEG_BRANCH` et `AZIMUT_EXIFTOOL_VERSION` ne sont plus lues qu'avec `--update-lock` : en mode
verrouillé, une valeur différente du verrou fait échouer le script (code 2) au lieu d'être ignorée en silence.

## Manifeste et signature des mises à jour

Le manifeste `update.json` est produit à partir des fichiers de `release/`, puis signé par
`AZIMUT_UPDATE_SIGNING_KEY` en CI (voir [RELEASING.md](RELEASING.md)). En local :

```bash
python packaging/update_signing_key.py          # une fois : .secrets/update-signing.key
python packaging/make_update_manifest.py --release-dir release --version 0.3.0
python packaging/sign_update_manifest.py --manifest release/update.json \
  --key .secrets/update-signing.key
```

La clé privée doit rester hors du dépôt. La clé publique correspondante est dans
`azimut/core/updates/keys.py` ; sans elle, l'application refuse le manifeste. Le module
`azimut/core/updates/` ne dépend pas de Qt et n'exécute jamais un fichier téléchargé.

## Résultat

| Plateforme | Produit |
|---|---|
| Windows (x64 ou ARM64 natif) | `dist/Azimut/Azimut.exe` (dossier) ou `dist/Azimut.exe` (fichier unique) |
| Linux | `dist/Azimut/Azimut` (dossier) ou `dist/Azimut` (fichier unique) |
| macOS | `dist/Azimut.app` |

`build.py` affiche la taille totale et celle des binaires embarqués, avec un avertissement
au-delà de **300 Mo**. Les paquets Linux sont écrits dans `release/` (voir « Paquets Linux »).

Le paquet est une application à fenêtres (sans console) : `Azimut --list` n'affiche rien
dans un terminal sous Windows. Pour vérifier la liste des modules, utiliser
`python main.py --list` depuis les sources, ou lancer l'application et regarder les cartes d'Azimut.
Pour une automatisation sous Windows, `Azimut.exe --selftest rapport.json` reste utilisable :
l'auto-test écrit son rapport JSON dans le fichier demandé, indépendamment de la console.

## Chemins longs sous Windows

Windows n'accepte les chemins de plus de 260 caractères que si deux conditions sont réunies :
la stratégie `LongPathsEnabled` vaut `1` (`HKLM\SYSTEM\CurrentControlSet\Control\FileSystem`,
Windows 10 1607+ et Windows 11) et l'exécutable est déclaré `longPathAware` dans son manifeste.
PyInstaller ≥ 6.6 (épinglé dans `requirements-build.txt`) ajoute `longPathAware` par défaut au
manifeste généré ; `packaging/azimut.spec` ne le remplace pas. Pour les exports Takeout profonds,
activer la clé sur les postes concernés. `tests/core/test_long_paths.py` vérifie un chemin de plus
de 320 caractères et s'ignore proprement si Windows refuse la création (stratégie désactivée).

## Points de vigilance : la taille

Ordres de grandeur **à vérifier sur les builds retenus** (ils varient selon la version et la plateforme) :

- builds FFmpeg statiques complets : typiquement de plusieurs dizaines à plus d'une centaine de Mo par plateforme ;
- PySide6 : environ une centaine de Mo après exclusion des modules inutiles ;
- ExifTool : quelques dizaines de Mo selon la plateforme (Perl embarqué sous Windows) ;
- `rawpy` (libraw) et `pillow-heif` (libheif) : quelques dizaines de Mo à eux deux. Ils sont
  inclus par défaut via `requirements.txt` ; les retirer supprimerait la lecture des RAW et des HEIC.

La taille n'est plus un critère de conception : le paquet doit être complet. `packaging/check_selftest.py`
échoue maintenant si un encodeur FFmpeg utilisé par les profils de Convert manque. Un build FFmpeg
« essentials » n'est donc plus accepté : il faut `libx264`, `libx265`, `libsvtav1` ou `libaom-av1`,
`libvpx-vp9`, `libtheora`, `prores_ks`, `libwebp`, `libjxl`, `libopenjpeg`, `qoi` et les encodeurs audio.
Les encodeurs matériels restent facultatifs : ils dépendent de la machine, pas du paquet.

Exception macOS : aucun build public complet ne fournit `libjxl` pour macOS Intel. Son absence est
donc un avertissement sur macOS, pas un échec. Les autres encodeurs restent obligatoires. Pour
supprimer cette exception, il faut produire un FFmpeg macOS avec `--enable-libjxl`.

Exception Windows ARM64 : la roue officielle Pillow `win_arm64` n'embarque pas `_avif.pyd`
(vérifié avec Pillow 13.0.0). `check_selftest.py` émet un avertissement pour l'écriture AVIF par
Pillow sur `windows-arm64` ; Convert encode l'AVIF avec FFmpeg, et `libvpx-vp9` reste obligatoire.
Le FFmpeg ARM64 vient de System233 (`ffmpeg-msvc-prebuilt`, build MSVC statique GPL 9.1), car BtbN
désactive `libvpx` sur `winarm64` ; il fournit `libvpx-vp9`, `libjxl` et `libsvtav1`.

Pistes de réduction de la taille, sans retirer de codec :

- compléter la liste d'exclusions Qt dans `packaging/azimut.spec` si de nouveaux modules Qt ne sont pas utilisés ;
- préférer `onedir` à `onefile` : démarrage plus rapide (pas d'extraction à chaque lancement)
  et permissions d'exécution des binaires embarqués préservées plus sûrement.
  En `onefile`, vérifier que `ffmpeg`, `ffprobe` et `exiftool` restent exécutables après extraction ;
- UPX est volontairement désactivé (faux positifs antivirus, gain incertain).

## Vérifications après un build

1. Lancer l'application, ouvrir « Binaires » dans Azimut puis « Détecter » : la source doit être « Embarqué ».
2. Ouvrir chaque module depuis Azimut : un module absent du paquet apparaît avec une carte désactivée.
3. Sous macOS, vérifier que les binaires sont retrouvés dans le bundle (`app_root()` = `sys._MEIPASS`).
4. Vérifier que `azimut/resources/icons_animated/` contient les 33 SVG et
   `LICENSE-lucide-animated.txt`, que `azimut/resources/icons_solar/` et
   `azimut/resources/icons_vadivam/` contiennent chacun les 106 SVG avec leur licence
   (`LICENSE-CC-BY-4.0.txt`, `LICENSE-Vadivam.txt`) et leur README, et que
   `THIRD_PARTY_NOTICES.md` et `LICENSE` sont présents à la racine du produit (ou dans
   `Contents/Resources` du bundle macOS) ; `packaging/build.py` le contrôle et échoue si un
   élément manque.
5. Aucune écriture à côté de l'exécutable : préférences, historique et journaux sont dans les dossiers utilisateur.

## Licences

Azimut est distribué sous **GNU General Public License v3.0 ou ultérieure** (GPL-3.0-or-later) ; le
texte intégral est dans `LICENSE`, joint au dépôt, aux roues Python et à chaque paquet
(PyInstaller, Debian, RPM, archive portable, AppImage, DMG, installeur Windows). Le récapitulatif
complet des composants tiers est dans `THIRD_PARTY_NOTICES.md`, copié ou installé avec `LICENSE`
par `packaging/build.py` et les scripts de paquet.

- **FFmpeg** (binaire embarqué) : **GPL** — les builds épinglés (BtbN, System233, Martin Riedl)
  compilent des composants GPL (x264, x265, etc.) ; sources et empreintes dans `BINARIES-SOURCES.txt` ;
- **PySide6 / Qt** : LGPL v3 (respecter les obligations de relink et d'information) ;
- **ExifTool** et **Perl portable** : licence Perl / Artistic ;
- **Papicons** : MIT (thème d'icônes historique) et **lucide-animated** : MIT (thème « Lucide Animées ») ;
  **Solar** (480 Design, via icons-d2) : **CC BY 4.0**, attribution obligatoire (voir
  `azimut/resources/icons_solar/README.md`) ; **Vadivam** (Praveen Juge, via icons-d2) : MIT ;
  les textes intégraux sont dans `azimut/resources/icons_animated/LICENSE-lucide-animated.txt`,
  `azimut/resources/icons_solar/LICENSE-CC-BY-4.0.txt` et
  `azimut/resources/icons_vadivam/LICENSE-Vadivam.txt`, embarqués dans les distributions
  PyInstaller et dans les données du paquet Python ;
- **Polices** dérivées de Noto Sans / Noto Sans Mono / Noto Sans Arabic / Hebrew / Devanagari :
  SIL Open Font License 1.1 (`OFL*.txt` dans `azimut/resources/fonts/`).

Avant toute redistribution, vérifiez que `LICENSE`, `THIRD_PARTY_NOTICES.md` et les textes de licence
embarqués (icônes, polices) accompagnent bien l'archive.

## Hors périmètre

La signature de code et la notarisation (macOS : certificat développeur Apple + notarisation ;
Windows : certificat de signature, sans quoi SmartScreen avertit l'utilisateur) restent
optionnelles : les scripts acceptent une identité Developer ID/notarisation macOS
(`AZIMUT_MACOS_SIGN_IDENTITY`, `AZIMUT_MACOS_NOTARY_PROFILE`) et une commande SignTool Windows
(`AZIMUT_WINDOWS_SIGN_COMMAND`), sans certificat fourni par le dépôt. La mise à jour silencieuse (sans confirmation) non plus : Azimut se
contente d'un notifieur signé qui télécharge le paquet vérifié et ouvre l'installeur après
accord de l'utilisateur (voir `RELEASING.md`). Les paquets Linux (.deb, .rpm, .tar.gz)
et l'AppImage sont décrits ci-dessus ; les installateurs Windows et macOS sont décrits dans
`RELEASING.md`. Pour un essai Nuitka, voir `packaging/nuitka_notes.md` (non testé).
