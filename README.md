# Azimut

**Azimut** est une suite d'applications de bureau (Python, PySide6 / Qt) pour traiter des
fichiers photo, vidéo et audio. Le nom vient de l'angle de visée en topographie :
la précision des outils, la direction donnée aux fichiers.

Tous les traitements lourds s'exécutent en arrière-plan : l'interface ne se fige jamais et
chaque opération peut être annulée proprement.

## Aperçu

Les captures ci-dessous montrent l'interface réelle, en français, en thème clair et en thème
sombre, avec les cinq kits de couleurs et les deux styles de surfaces.

**Les cinq kits de couleurs — accueil (Atlas), style Neumorphism :**

![Azimut — accueil Atlas avec les cinq kits de couleurs, en clair et en sombre](screenshots/apercu-atlas-kits.png)

**Les cinq kits de couleurs — Préférences (page Apparence) :**

![Azimut — Préférences, page Apparence avec les cinq kits de couleurs, en clair et en sombre](screenshots/apercu-preferences-kits.png)

**Les deux styles de surfaces — Basic et Neumorphism, kit Azimut :**

![Azimut — accueil Atlas en styles Basic et Neumorphism, en clair et en sombre](screenshots/apercu-styles.png)

Les planches sont générées hors écran à partir de l'interface réelle par
`python tools/make_screenshots.py`.

## Azimut, le lanceur

**Azimut** est le couteau suisse pour convertir, dédoublonner et ranger vos médias. Sa première page regroupe une carte par module, avec son état
(binaires requis détectés ou non) et un bouton « Ouvrir » ; on peut aussi **glisser-déposer** des fichiers
ou un dossier sur une carte pour ouvrir le module avec ces éléments. Le bouton « Journaux et historique »
ouvre la seconde page, qui rassemble l'historique des traitements, le journal de l'application et l'état
des binaires.

## Les modules

| Module | Rôle |
|---|---|
| **Dedup** (`dedup`) | Détection et suppression des doublons : hachage du contenu, similarité visuelle, Live Photos (photo + courte vidéo), fichiers modifiés entre deux dossiers, comparaison par prévisualisation avec **lecteur audio et vidéo intégré** (lecture, déplacement, volume, sans ouvrir d'application externe). Un mode plein écran (F11) replie l'en-tête, les dossiers et le sélecteur : l'arbre, l'aperçu et les corrections prennent tout l'écran. |
| **Takeout** (`takeout`) | Réinjecte dates et positions GPS d'un export Google Photos (JSON compagnons) dans les photos et vidéos, avec annulation. |
| **Convert** (`convert`) | Conversion audio, vidéo et images via FFmpeg, par lots. L'extension d'origine reste ajoutée au nouveau nom par défaut (« photo_jpg.avif ») ; une option permet de l'omettre (« photo.avif ») pour garder des noms alignés dans Scope. Format de sortie au choix par famille (AVIF, WebP, H.264, Opus, FLAC…), qualité réglée à la main par curseurs (CRF, preset, débit). Dans « Réglages > Vidéos », les listes « Vidéo » et « Audio » proposent aussi « Original » pour garder le codec d'origine : on peut ne réencoder que l'audio ou que la vidéo (la vidéo d'origine est copiée sans réencodage dans le conteneur choisi : MKV, MP4, MOV ou WebM ; il doit accepter le codec vidéo d'origine). Les listes « Images » et « Audio » proposent aussi « Copie telle quelle » : ces fichiers sont recopiés à l'identique dans le dossier de sortie (métadonnées comprises), par exemple pour ne convertir que les vidéos d'un dossier mixte. Chaque fichier produit est contrôlé (une sortie vide n'est jamais comptée comme réussie) ; les autres fichiers (PDF, documents…) sont copiés par défaut et les JSON Takeout déjà réinjectés ne sont pas recopiés par défaut. Les vidéos entrelacées (VRO de camescope, DVD, DV) sont désentrelacées automatiquement en double rythme, ce qui supprime les hachures horizontales des mouvements rapides ; une vidéo de ces formats déjà convertie par Azimut est refaite une fois au passage suivant, pour perdre ses hachures. Une sortie plus ancienne que le journal de reprise du dossier reste « Déjà convertie » : pour la refaire, choisissez un autre dossier de sortie ou supprimez l'ancienne sortie. La position GPS des vidéos MP4/QuickTime est recopiée de la source via ExifTool, sauf avec « Retirer les métadonnées ». Les profils matériels couvrent NVENC, QSV, VA-API, VideoToolbox et AMD AMF (H.264/H.265). Pour les vidéos et audios à piste stéréo unique dont le son n'est que d'un côté (en tout ou par passages, comme une compilation de camescope), le bouton « Passer en mono » analyse le son de la file, marque les fichiers concernés (« Mono ») et convertit toute leur piste audio en mono (un seul canal, ou deux canaux portant le même signal mono pour les sorties WebM) ; un fichier est retenu si un passage unilatéral dure au moins la moitié de sa durée audible (hors silences), borné entre 10 s et 20 s sans jamais dépasser cette durée audible (un fichier de moins de 10 s audibles doit donc être unilatéral sur toute sa durée), et si ces passages couvrent au moins la moitié de la durée audible. Un passage d'au moins 2 min est retenu même s'il est minoritaire : une vieille cassette avec des séquences de 10 min d'un seul côté séparées par du stéréo est donc détectée, tandis qu'une longue vidéo stéréo avec un court passage panné reste intacte. Le côté faible peut contenir un bruit de fond jusqu'à -35 dBFS et rester 20 dB sous l'autre voie, celle-ci devant rester audible ; des passages séparés par du vrai stéréo ne se cumulent pas. Le mélange en mono est pondéré selon l'énergie mesurée de chaque voie : un fichier entièrement ou très majoritairement unilatéral garde le niveau de sa voie active ; un fichier mixte répartit le mélange entre cette voie et le stéréo (stéréo équilibré : 0,5 / 0,5), donc de brefs déséquilibres au milieu d'un vrai stéréo restent intacts ; les fichiers sans anomalie ne sont pas modifiés (un second clic annule). Sans dossier de sortie choisi, « Démarrer la conversion » affiche une zone interactive qui propose d'en choisir un ou d'utiliser « `<source>_Converted` » à côté des dossiers ajoutés. |
| **Scope** (`scope`) | Compare deux dossiers (arborescence et effectifs par type), en lecture seule : compare la structure et les effectifs d'une copie ou d'une conversion. Les noms restent listés à l'ouverture des familles ; l'audit optionnel « Vérifier le contenu » compare les empreintes BLAKE2b des images, des fichiers audio, des documents et des autres fichiers dans chaque dossier et signale les contenus manquants ou modifiés. Un contenu identique retrouvé sous un autre nom n'est pas compté ; un même nom dont le contenu change n'est pas automatiquement une différence, le contenu étant d'abord recherché ailleurs. L'audit compare les octets exacts ; pour les images lisibles par Pillow, un dHash complète l'empreinte et reconnaît un réencodage (JPEG → AVIF ou WebP) dans un même dossier et une même famille. Les vidéos ne sont pas vérifiées : leurs noms et effectifs restent listés, et un double-clic ouvre le fichier dans l'application associée pour une comparaison manuelle. Pendant l'audit, la barre de progression est découpée en deux phases légendées : empreintes exactes (rapide), puis analyse visuelle des images (plus lente). Les fichiers audio, les documents et les autres fichiers restent comparés octet par octet. Un JSON Takeout reste un document : avec « Tous les types », son absence est signalée séparément du média ; décochez « Documents et code » pour ne comparer que les médias. Le mode « Plein écran » (F11) replie la préparation et donne tout l'écran à l'arborescence et aux options de tri ; les actions et la progression restent accessibles, Échap en sort. |
| **Rename** (`rename`) | Inscrit la date de prise de vue (lue dans les métadonnées) dans le nom des photos, vidéos et fichiers audio, avec confirmation détaillée et annulation. |
| **Tags** (`tags`) | Lecture, modification et suppression des métadonnées (EXIF, IPTC, XMP) via ExifTool. La date des vidéos WebM/MKV (`Info:DateTimeOriginal`) est modifiable sur place, avec sauvegarde `_original` optionnelle et annulation. Un mode « Plein écran » (F11) replie l'en-tête, la barre d'outils et la zone de dépôt pour donner la place aux tableaux, à l'aperçu et aux préréglages ; F11, Échap ou le bouton en sortent. |

Dans les barres d'actions, « Démarrer » et « Annuler » forment une capsule animée pendant le compte à rebours, puis la capsule se sépare en traitement (« Conversion en cours… » dans Convert, avec « Pause » entre le traitement et « Annuler ») ; « Annuler » reste masqué au repos. Dans Convert, l'analyse du son affiche « Annuler l'analyse du son » près de la barre de progression. Dans *Préférences → Outils externes*, un seul bouton « Détecter » vérifie les trois binaires.

Dans *Préférences → Apparence* (et dans l'accueil), le thème, le kit de couleurs, le style des surfaces (**Basic** ou **Neumorphism** par défaut, reliefs doux à ombres claires et sombres), la taille du texte, le pack d'icônes (**Papicons**, **Solar** plein style Bold sous licence CC BY 4.0, **Vadivam** au trait sous licence MIT, ou **Lucide Animées** animées au survol) et la sélection de ligne se règlent avec un aperçu en direct ; « Réduire les animations », « Réduire la transparence » et « Contraste élevé » complètent ces réglages.

L'interface est livrée en 27 langues (catalogues Qt, français = langue source ; voir `tools/update_translations.py`). Les 27 langues sont complètes et traduites ; le catalogue anglais sert de repli et la liste par langue est dans `docs/traductions/`.

Chaque module fonctionne seul (`python -m azimut.modules.<id>`) ou depuis Azimut.

## Manuel utilisateur

Le [manuel utilisateur](MANUEL.md) décrit le lancement, les modules et les trois modes de
suppression de Dedup (quarantaine, corbeille, suppression définitive).

## Installation (développement)

Prérequis : Python ≥ 3.11.

```bash
python -m venv .venv
source .venv/bin/activate          # Windows : .venv\Scripts\Activate.ps1
pip install -r requirements.txt    # dépendances de l'application
pip install -r requirements-dev.txt  # outils de test (pytest)
```

`requirements.txt` installe aussi `pillow-heif` (HEIC/HEIF), `rawpy` (RAW), `send2trash`
(corbeille système pour Dedup) et `psutil` (garde-fou mémoire de Convert) : l'installation depuis
les sources a les mêmes fonctions que le paquet.

L'accélérateur Rust optionnel `azimut._native` (hachage BLAKE2b par lots, regroupement et
appariement des images similaires de Dedup/Scope, lecture par lot des dimensions d'images et de
la durée des médias, inventaire Dedup) s'active avec `python native/build.py`
(Rust stable requis) ; sans lui, Azimut utilise automatiquement son repli Python (Pillow,
ffprobe, os.scandir). Les paquets officiels l'incluent (voir [BUILD.md](BUILD.md)).

**FFmpeg, FFprobe et ExifTool** sont localisés automatiquement : dossier `bin/<plateforme>/`,
puis chemin défini dans « Préférences… », puis `PATH` du système (voir `bin/README.md`).

## Distributions toutes prêtes

Les paquets Windows existent en x64 (`Azimut-…-windows-x64-setup.exe` ou `…-windows-x64-portable.zip`) et, depuis la 0.6.0, en ARM64 natif pour Windows 11 ARM64 (`Azimut-…-windows-arm64-setup.exe` ou `…-windows-arm64-portable.zip`, optionnels pour l'instant).

Les releases GitHub proposent, en plus des paquets Windows et macOS :

- **Linux — AppImage** : `Azimut-…-linux-x86_64.AppImage`, sans installation ;
- **Linux — Debian/Ubuntu/Mint** : `Azimut-…-linux-x86_64.deb`
  (`sudo apt install ./Azimut-*.deb`) ;
- **Linux — Fedora/RHEL 10+/openSUSE** : `Azimut-…-linux-x86_64.rpm`
  (`sudo dnf install ./Azimut-*.rpm`) ;
- **Linux — portable** : `Azimut-…-linux-x86_64.tar.gz`, pour les autres distributions.

Au lancement d'une AppImage, Azimut propose une fois de déplacer l'AppImage et son lien
fixe `Azimut.AppImage` dans `~/Applications` (créé si besoin) et de créer un raccourci sur
le Bureau. Un raccourci Azimut déjà présent sur le Bureau est mis à jour vers ce lien au
lieu d'être dupliqué. Azimut installe aussi ses icônes dans le thème du compte (hicolor)
et son entrée d'application dans `~/.local/share/applications/azimut.desktop`, avec la
classe de fenêtre `StartupWMClass=Azimut` qui rattache la fenêtre à cette entrée, pour un
affichage net dans Plank et les menus. L'action reste disponible dans
*Préférences → Mises à jour*.

FFmpeg, FFprobe et ExifTool sont inclus dans tous ces paquets. La construction est décrite dans
[BUILD.md](BUILD.md) et la publication dans [RELEASING.md](RELEASING.md).

### Installer un paquet local et désinstaller Azimut

Pour installer un paquet téléchargé à la main, ouvrir le fichier avec Discover peut ne rien
faire pour un RPM local (limite de Discover/PackageKit) : passez par la ligne de commande.

```bash
sudo apt install ./Azimut-…-linux-x86_64.deb        # Debian/Ubuntu/Mint
sudo dnf install ./Azimut-…-linux-x86_64.rpm        # Fedora/RHEL/openSUSE avec dnf
sudo rpm -Uvh --replacepkgs --nosignature Azimut-…-linux-x86_64.rpm   # paquet non signé, sans dnf
```

Quand ce bouton rouge est présent, *Préférences → Mises à jour → « Désinstaller Azimut… »* retire
l'application de cet ordinateur : paquet `.deb`/`.rpm` via le gestionnaire de la
distribution (`apt-get`, `dnf`, `zypper` ou `rpm` avec la fenêtre polkit), AppImage (avec
son lien fixe `Azimut.AppImage`, ainsi que le raccourci du Bureau, l'entrée d'application
et les icônes du thème au nom d'Azimut), dossier `.tar.gz`, installeur Windows (lance
`unins000.exe` en mode silencieux), dossier portable Windows ou application macOS
(déplacée dans la Corbeille). Les préférences, l'historique, les journaux et vos fichiers
ne sont pas supprimés ; les paquets de mise à jour téléchargés sont retirés du cache. Une
installation Microsoft Store se désinstalle dans *Paramètres → Applications*. Sur une
version antérieure ou en cas de souci :

| Format | Désinstallation |
|---|---|
| Debian / Ubuntu / Mint | `sudo apt remove azimut` |
| Fedora / RHEL | `sudo dnf remove azimut` (repli : `sudo rpm -e azimut`) |
| openSUSE | `sudo zypper remove azimut` |
| AppImage | supprimer le fichier `.AppImage` et le lien `Azimut.AppImage` s'il existe |
| Archive portable | supprimer le dossier extrait |
| Windows (installeur Inno ou Microsoft Store) | *Paramètres → Applications → Azimut → Désinstaller* |
| Windows portable | supprimer le dossier extrait |
| macOS | glisser `Azimut.app` dans la Corbeille |

Les paquets `.deb`, `.rpm`, l'archive portable et l'AppImage embarquent les métadonnées
AppStream (`org.azimut.suite.metainfo.xml`) pour l'icône et la description dans les centres de
logiciels ; la désinstallation d'un paquet local depuis Discover dépend de Discover et n'est
pas garantie, d'où le bouton intégré et les commandes ci-dessus.

## Mises à jour

Azimut vérifie les releases **au plus une fois par 24 h** : au démarrage, puis
périodiquement tant que l'application reste ouverte. La vérification lit sur GitHub le
manifeste `update.json`. Le **catalogue signé de fraîcheur** `update-catalog.json` est
obligatoire : il lie le manifeste à son SHA-256 exact, à sa version et à son tag, et borne
son âge à 24 h. Il est publié sur la branche `update-catalog-data` dès la release, puis
re-signé toutes les douze heures par une tâche planifiée ; un catalogue ou une signature
absents (`catalog_missing`), un
catalogue périmé ou daté du futur (`catalog_stale`/`catalog_future`), ou une signature ou
liaison invalide font échouer la vérification : il n'y a plus de repli sur le flux GitHub
non signé. Définir `AZIMUT_UPDATE_CATALOG_URL` (ou `catalog_url` en Python) impose une URL
précise, tout aussi stricte ; une valeur vide désactive le catalogue. Aucune télémétrie, aucune donnée
d'utilisation et aucun identifiant de suivi ne sont envoyés. GitHub voit l'adresse IP et
l'agent utilisateur `Azimut/<version>`, comme pour tout accès HTTPS. La vérification peut être désactivée dans
*Préférences → Mises à jour* ; « Vérifier maintenant » reste alors disponible. Le bouton
« Choisir une ancienne version… » liste les versions antérieures publiées et vérifie leur
manifeste signé avant de proposer le paquet adapté au type d'installation ; l'installation
remplace la version courante de la même façon qu'une mise à jour.

Le manifeste est **signé Ed25519** (`.sig`), ainsi que le catalogue lorsqu'il est consulté ;
l'application vérifie la signature avant d'en lire le moindre champ. Le type de paquet correspond toujours à
l'installation détectée (RPM pour une installation RPM, `.deb` pour Debian/Ubuntu,
AppImage pour une AppImage, installeur Windows, DMG macOS, archive portable). La boîte de
mise à jour propose « Télécharger maintenant », « Plus tard » et « Ignorer cette version ».
Le téléchargement :

- reprend après une coupure (`Range`) ;
- affiche sa progression et peut être annulé ;
- vérifie la taille et le SHA-256 annoncés dans le manifeste ;
- écrit dans un fichier `.part`, puis renomme atomiquement après vérification ;
- est retiré du cache après une installation réussie.

**Après le téléchargement vérifié, l'installation propose « Installer maintenant » ou
« Installer à la fermeture d'Azimut »** pour l'AppImage, l'archive `.tar.gz`, le DMG, les
paquets `.rpm`/`.deb` et le dossier portable Windows ; les autres formes d'installation gardent
leur action manuelle avec confirmation. « Installer à la fermeture d'Azimut » enregistre le
paquet vérifié et l'installe au moment où Azimut se ferme ; une vérification automatique ne
repropose pas cette version, *Préférences → Mises à jour* permet d'annuler ce plan, et un
échec laisse Azimut ouvert avec un message (pour le dossier portable, un échec après la
fermeture est signalé au lancement suivant). Après une installation à la fermeture, Azimut se
ferme sans se relancer ; la nouvelle version signale au lancement suivant qu'elle est maintenant
utilisée. « Installer maintenant » remplace l'ancienne version immédiatement :

- **Linux — `.rpm` / `.deb`** : le paquet vérifié est confié au gestionnaire de la distribution
  (`dnf`, `zypper` ou `rpm` ; `apt-get`), avec la fenêtre d'autorisation administrateur de
  polkit (`pkexec`). Le processus élevé copie d'abord le paquet dans un dossier privé et
  revérifie sa taille et son SHA-256 avant de lancer le gestionnaire. Azimut reste ouvert
  pendant l'installation et affiche la progression, puis la nouvelle version démarre ;
  programmée à la fermeture, l'installation se fait pendant qu'Azimut se ferme, sans relance.
  Si `pkexec` ou le gestionnaire manque (ou sur un système immuable rpm-ostree), le centre de
  logiciels ou le dossier reste proposé.
- **Linux — AppImage / `.tar.gz`** : remplacement transactionnel du fichier ou du dossier
  (sauvegarde et retour arrière en cas d'échec) quand le dossier est accessible en écriture ;
  l'AppImage prend le nom de la nouvelle version. Quand ce nom est libre, un lien fixe
  `Azimut.AppImage`, dans le même dossier, suit la version installée ; les raccourcis
  `.desktop` du compte qui visaient l'ancien fichier sont redirigés vers ce lien (ou vers le
  nouveau fichier s'il est déjà occupé, sans jamais l'écraser), puis Azimut redémarre (ou se
  ferme sans se relancer si l'installation était programmée à la fermeture). Sinon le dossier
  est ouvert avec les instructions. Une AppImage rangée dans `~/Applications` conserve ce lien
  fixe et le raccourci du Bureau après chaque mise à jour.
- **Windows** : l'installeur Inno s'ouvre après confirmation, Azimut se ferme pour le laisser
  travailler ; il n'est pas proposé à la fermeture. L'archive portable est remplacée par un
  processus d'aide après fermeture, avec relance, ou sans relance si l'installation était
  programmée à la fermeture.
- **macOS** : le DMG vérifié est monté et le bundle est remplacé dans *Applications* s'il est
  accessible en écriture ; sinon le DMG est ouvert. Une installation programmée à la fermeture
  se termine pendant la fermeture d'Azimut, sans relance.

Azimut ne lance jamais `sudo` lui-même. Les fichiers téléchargés portent la marque « venant
d'Internet » (SmartScreen/Gatekeeper) lorsque le système le permet.

Une version ignorée ne réapparaît pas automatiquement ; « Vérifier maintenant » la montre à
nouveau. Les releases Windows Store (MSIX) ne sont pas couvertes par ce notifieur : le Store
les met à jour lui-même.

> **macOS 0.2.2 et 0.3.0** : ces paquets ne trouvent pas les certificats HTTPS et affichent
> « Le serveur de mises à jour est injoignable » même avec Internet. Installez **une fois** le
> DMG de la 0.3.3 (ou d'une version ultérieure) depuis les *Releases* ; les mises à jour
> suivantes fonctionnent normalement.

Vérification en ligne de commande, utile pour un serveur ou un script :

```bash
python main.py --check-updates   # 0 = à jour, 10 = mise à jour disponible, 1 = erreur
```

## Lancement

```bash
python main.py                        # ouvre Azimut
python main.py --welcome              # rouvre l'accueil du premier lancement
python main.py convert photo.heic     # lance directement un module avec des chemins
python main.py --list                 # liste les modules (id, nom, binaires requis)
python main.py --version              # affiche la version
python main.py --check-updates        # vérifie les mises à jour (code 10 si disponible)
python main.py --selftest [rapport]   # vérifie l'installation (code 0 si tout est en ordre)
python -m azimut                      # équivalent de python main.py
python -m azimut.modules.tags         # un module seul
```

## Tests

```bash
pytest -q
```

Les tests s'exécutent sans interface visible (`QT_QPA_PLATFORM=offscreen`) et sans réseau. Sans FFmpeg
ni ExifTool, les tests de bout en bout qui en ont besoin sont ignorés ; installez-les pour tout exécuter.

## Structure du dépôt

```
main.py                    point d'entrée (Azimut)
MANUEL.md                  manuel utilisateur
azimut/
  core/                    socle : chemins, préférences, journaux, binaires, historique, workers
  core/updates/            manifeste signé, téléchargement vérifié, détection d'installation
  ui/                      thème, widgets, fenêtre de module, préférences, dialogue de mise à jour
  launcher/                Azimut : registry, cli, atlas_window, dashboard
  modules/                 dedup, takeout, convert, scope, rename, tags
  resources/               ressources embarquées
bin/                       binaires par plateforme (README.md seulement dans le dépôt)
native/                    extension Rust optionnelle (PyO3) et son script de build
packaging/                 spec PyInstaller, build, manifeste et signature des mises à jour
tests/                     tests par composant (core, ui, launcher, modules)
```

Les préférences, l'historique et les journaux sont écrits dans les dossiers utilisateur
(jamais à côté de l'exécutable).

## Compatibilité

Windows, macOS et Linux (Wayland et Xorg, environnements de bureau) : la matrice de support,
les limites connues et le protocole de vérification sont dans [COMPATIBILITE.md](COMPATIBILITE.md).

## Construire une distribution

Voir [BUILD.md](BUILD.md) (PyInstaller, tailles, licences).

## Crédits

Les icônes de l'interface viennent de [Papicons](https://github.com/PapillonApp/Papicons)
(Association Papillon, licence MIT), de [lucide-animated](https://github.com/pqoqubbw/icons)
(licence MIT), de [Solar](https://www.figma.com/community/file/1166831539721848736) par 480 Design
(style Bold, via [icons-d2](https://github.com/godwin159/icons-d2), licence CC BY 4.0, attribution
obligatoire) et de [Vadivam](https://github.com/praveenjuge/vadivam) par Praveen Juge (via icons-d2,
licence MIT) ; voir `azimut/resources/icons/`, `azimut/resources/icons_animated/`,
`azimut/resources/icons_solar/` et `azimut/resources/icons_vadivam/`.

## Licence

Azimut est distribué sous **GNU General Public License v3.0 ou ultérieure** (GPL-3.0-or-later) :
texte intégral dans [LICENSE](LICENSE). Les composants tiers (PySide6, FFmpeg, ExifTool, polices,
icônes) et leurs licences sont récapitulés dans [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
