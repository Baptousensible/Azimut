# Manuel utilisateur d'Azimut

Azimut est une suite d'applications de bureau pour traiter des fichiers photo, vidéo et audio.
Les traitements lourds s'exécutent en arrière-plan : l'interface reste réactive et les opérations
longues peuvent être annulées proprement.

Ce manuel décrit le lancement, les modules et les trois modes de suppression de Dedup.
L'installation, la construction et la compatibilité sont traitées dans le
[README](README.md), [BUILD.md](BUILD.md) et [COMPATIBILITE.md](COMPATIBILITE.md).

## Sommaire

- [Lancer Azimut](#lancer-azimut)
- [Mises à jour](#mises-à-jour)
- [Désinstaller Azimut](#désinstaller-azimut)
- [Les modules](#les-modules)
- [Camescopes DVD : VRO, IFO et BUP](#camescopes-dvd--vro-ifo-et-bup)
- [Dedup : lecteur intégré, quarantaine, corbeille et suppression définitive](#dedup--lecteur-intégré-quarantaine-corbeille-et-suppression-définitive)
- [Où aller plus loin](#où-aller-plus-loin)

## Lancer Azimut

`python main.py` ouvre **Azimut**, le lanceur. Sa première page présente une carte par module avec
l'état des binaires requis et un bouton « Ouvrir » ; on peut aussi glisser-déposer des fichiers ou
un dossier sur une carte. La page « Journaux et historique » rassemble l'historique des
traitements, le journal de l'application et l'état des binaires.

Un module peut être lancé directement :

```bash
python main.py --welcome                    # rouvre l'accueil du premier lancement
python main.py convert photo.heic          # Azimut transmet les chemins au module
python -m azimut.modules.tags              # un module seul
python main.py --list                      # modules disponibles
python main.py --version
python main.py --check-updates             # 0 = à jour, 10 = mise à jour disponible
python main.py --selftest [rapport]        # vérifie l'installation
```

## Apparence

*Préférences → Apparence* (ces choix figurent aussi dans l'accueil) règle le thème (système,
sombre ou clair), le kit de couleurs, le style des surfaces (**Basic**, rendu historique, ou
**Neumorphism**, reliefs doux à ombres claires et sombres, par défaut), la taille du texte, les icônes
(**Papicons**, **Solar** plein style Bold sous licence CC BY 4.0, **Vadivam** au trait sous
licence MIT, ou **Lucide Animées** animées au survol) et la sélection de ligne (barre ou
encadré). L'aperçu en direct montre ces choix avant « Enregistrer ». « Réduire les
animations », « Réduire la transparence » et « Contraste élevé » complètent ces réglages.

## Mises à jour

Azimut cherche une nouvelle version au plus une fois par 24 h : au démarrage, puis
périodiquement tant que l'application reste ouverte. La recherche se désactive dans
*Préférences → Mises à jour* ; le bouton « Vérifier maintenant » reste utilisable à tout
moment. Le bouton « Choisir une ancienne version… » permet de revenir à une version
antérieure publiée : Azimut lit la liste publique des releases, vérifie la signature Ed25519
du manifeste de la version choisie, puis propose le paquet correspondant au type
d'installation. Un retour arrière utilise le même téléchargement vérifié et la même
installation que la mise à jour (dans le gestionnaire de paquets, un downgrade explicite est
demandé pour `.rpm` et `.deb`). Aucune donnée d'utilisation n'est transmise : la requête se
limite au manifeste public `update.json`, à la liste des releases et au catalogue signé de
fraîcheur `update-catalog.json`, publié sur la branche `update-catalog-data` dès la
release puis re-signé toutes les douze heures. Le catalogue est obligatoire : il lie le
manifeste à son empreinte
exacte et borne son âge à 24 h ; un catalogue ou une signature absents, un catalogue
périmé ou daté du futur, ou une signature ou liaison invalide font échouer la vérification
(il n'y a plus de repli sur le flux GitHub non signé). Définir
`AZIMUT_UPDATE_CATALOG_URL` impose une URL précise, également stricte ; une valeur vide
désactive le catalogue. Le paquet
proposé est toujours celui du type d'installation détecté : un paquet RPM pour une
installation RPM, un `.deb` pour Debian/Ubuntu, l'AppImage pour une AppImage, etc.

Lorsqu'une version est disponible (détection automatique ou « Vérifier maintenant »), une boîte
indique la version, la taille et la date, avec un lien vers les notes. Elle propose
« Télécharger maintenant », « Plus tard » et « Ignorer cette version ». « Plus tard » ferme la
boîte ; « Ignorer cette version » évite qu'elle soit reproposée automatiquement (le bouton
« Vérifier maintenant » la montre toujours). « Télécharger maintenant » affiche la progression ;
le fichier est vérifié (taille et SHA-256) avant d'être proposé, puis retiré du cache après une
installation réussie. Un téléchargement interrompu reprend à l'endroit atteint ; si le fichier
partiel est corrompu, il est effacé et retéléchargé depuis le début. Le bouton « Annuler »
reste disponible pendant tout le téléchargement ; un maintien d'une seconde évite de
l'interrompre par erreur.

Quand le paquet est téléchargé et vérifié, Azimut propose « Installer maintenant » et, si le type
d'installation s'y prête (AppImage, `.tar.gz`, DMG, `.deb`, `.rpm`, dossier portable),
« Installer à la fermeture d'Azimut » ; « Plus tard » ferme la boîte sans rien programmer.
« Installer maintenant » installe tout de suite ; pour l'AppImage, le `.tar.gz`, le DMG et les
paquets `.deb` / `.rpm`, la boîte affiche l'étape en cours et sa progression (copie, extraction,
synchronisation, installation), puis reste ouverte jusqu'à ce que la nouvelle version affiche sa
fenêtre. Pour le dossier portable Windows, un processus d'aide remplace le dossier après la
fermeture d'Azimut, puis relance la nouvelle version. « Installer à la fermeture d'Azimut »
enregistre le paquet vérifié : il est installé au moment où vous quittez Azimut (menu Quitter ou
fermeture de la fenêtre), avec la même progression pour l'AppImage, le `.tar.gz`, le DMG et les
paquets `.deb` / `.rpm` ; le dossier portable est remplacé après la fermeture par le processus
d'aide, sans relance. Une vérification automatique ne repropose pas cette version ; « Vérifier
maintenant » et « Choisir une ancienne version… » restent disponibles. *Préférences → Mises à
jour* affiche la version programmée et permet d'annuler avec « Annuler l'installation à la
fermeture » ; le plan est effacé une fois la version installée ou remplacée par une plus
récente. Une fois l'installation terminée à la fermeture, Azimut se ferme sans se relancer ; au
prochain lancement, la nouvelle version affiche « Azimut utilise maintenant la version … ». Si
l'installation échoue, un message explique pourquoi et Azimut reste ouvert ; pour le dossier
portable, un échec survenu après la fermeture d'Azimut est signalé au lancement suivant. Pour un
paquet Linux (`.rpm` ou `.deb`), le processus administrateur copie le paquet dans un dossier
privé et le revérifie avant de lancer le gestionnaire. Les installations sans mise à jour
automatique (installeur Windows Inno, centre de logiciels, ouverture du dossier) conservent
leur confirmation et leurs actions manuelles.

### macOS : versions 0.2.2 et 0.3.0

Ces deux versions ne trouvent pas les certificats HTTPS dans le paquet officiel. La
vérification affiche « Le serveur de mises à jour est injoignable » même quand Internet
fonctionne. Installez **une fois** le DMG de la 0.3.3 ou d'une version ultérieure depuis la
page *Releases* : elle charge automatiquement `/etc/ssl/cert.pem`, puis les mises à jour
suivantes fonctionnent normalement. Pour débloquer une 0.2.2 ou une 0.3.0 sans réinstallation,
lancez-la depuis le Terminal avec `SSL_CERT_FILE=/etc/ssl/cert.pem` en préfixe.

« Installer maintenant » ou « Installer à la fermeture d'Azimut » remplace l'ancienne version :

- **Linux — `.deb` / `.rpm`** : le paquet vérifié est installé par le gestionnaire de la
  distribution (`apt-get` pour `.deb` ; `dnf`, `zypper` ou `rpm` pour `.rpm`) avec la
  progression affichée. Une fenêtre d'autorisation
  administrateur (polkit) peut demander votre mot de passe ; Azimut ne le lit ni ne le
  stocke, et n'utilise jamais `sudo`. Le gestionnaire remplace l'ancienne version installée,
  puis la nouvelle version démarre et affiche sa fenêtre avant que l'ancienne ne se ferme
  (pour une installation programmée à la fermeture, Azimut se ferme sans se relancer). Si
  l'autorisation manque ou si le gestionnaire n'est pas disponible, le paquet reste téléchargé
  et le centre de logiciels ou son dossier est proposé.
- **Windows** : l'installeur Inno s'ouvre après confirmation, puis Azimut se ferme pour le
  laisser travailler ; il n'est pas proposé à la fermeture d'Azimut. Windows peut afficher SmartScreen car l'application n'a pas de certificat
  commercial ; la signature Ed25519 du manifeste et le SHA-256 protègent le fichier téléchargé.
- **macOS** : le DMG vérifié est monté et le bundle remplace l'ancienne application dans
  *Applications* s'il est accessible en écriture, puis Azimut redémarre (sans se relancer si
  l'installation était programmée à la fermeture) ; sinon le DMG s'ouvre et vous faites
  glisser Azimut dans *Applications*. Gatekeeper peut demander une confirmation,
  l'application étant signée localement (ad hoc), pas notariée.
- **Linux — AppImage / `.tar.gz`** : si le dossier est accessible en écriture, Azimut remplace
  l'ancien fichier ou dossier (avec sauvegarde et retour arrière en cas d'échec), en affichant
  la progression, puis redémarre ; l'ancienne fenêtre reste ouverte jusqu'à l'affichage de la
  nouvelle. Si l'installation était programmée à la fermeture, Azimut se ferme sans se
  relancer et la nouvelle version s'ouvre au lancement suivant. L'AppImage prend le nom de la nouvelle version (par exemple
  `Azimut-0.8.6-linux-x86_64.AppImage`). Quand ce nom est libre, un lien fixe
  `Azimut.AppImage`, dans le même dossier, pointe vers la version installée ; les raccourcis
  `.desktop` de votre compte qui visaient l'ancien fichier sont redirigés vers ce lien (ou vers
  le nouveau fichier s'il est déjà occupé par autre chose, ce qui n'est jamais écrasé). Pour
  un lanceur personnel, utilisez donc `Azimut.AppImage` : il reste valable après chaque mise à
  jour. Sinon il ouvre le dossier : remplacez l'ancienne version, puis relancez Azimut.
  L'AppImage téléchargée est rendue exécutable automatiquement. Au lancement d'une AppImage,
  Azimut propose une fois de déplacer le fichier et son lien `Azimut.AppImage` dans
  `~/Applications` (créé si besoin) et de créer un raccourci sur le Bureau ; un raccourci
  Azimut déjà présent est mis à jour, pas dupliqué. Azimut installe aussi ses icônes dans le
  thème du compte (hicolor) et son entrée d'application dans
  `~/.local/share/applications/azimut.desktop` (avec la classe de fenêtre
  `StartupWMClass=Azimut` qui rattache la fenêtre à cette entrée), pour un affichage net
  dans Plank et les menus. L'action reste dans *Préférences → Mises à jour*.
- **Windows portable** : Azimut remplace le dossier portable par un processus d'aide après
  fermeture et le relance ; si l'installation était programmée à la fermeture, Azimut se ferme
  sans se relancer. En cas d'échec, le dossier est ouvert pour un remplacement manuel.

Les versions installées depuis le Microsoft Store sont mises à jour par le Store : Azimut ne
propose pas de téléchargement dans ce cas.

## Désinstaller Azimut

Quand ce bouton rouge est présent, *Préférences → Mises à jour → « Désinstaller Azimut… »* retire
l'application de cet ordinateur : paquet `.deb`/`.rpm` via le gestionnaire de la distribution
(`apt-get`, `dnf`, `zypper` ou `rpm`, avec la fenêtre d'autorisation polkit), fichier AppImage
ou dossier `.tar.gz`, installeur Windows (désinstalleur `unins000.exe`), dossier portable
Windows ou application macOS (déplacée dans la Corbeille). Les préférences, l'historique, les
journaux et vos fichiers ne sont pas supprimés ; les paquets de mise à jour téléchargés sont
retirés du cache. Pour une AppImage, le lien fixe `Azimut.AppImage` est retiré avec le
fichier, ainsi que le raccourci du Bureau, l'entrée d'application et les icônes du thème
créés par Azimut (les fichiers `azimut.png` et `azimut.svg` du thème hicolor sont ceux
d'Azimut ; vos autres raccourcis et icônes sont conservés). Une installation Microsoft
Store se désinstalle dans *Paramètres → Applications*. Pour une version antérieure ou
manuellement :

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

Pour installer un paquet local, Discover peut ne rien faire en ouvrant un RPM local (limite de
Discover/PackageKit) : utilisez `sudo dnf install ./Azimut-…-linux-x86_64.rpm` (ou
`sudo rpm -Uvh --replacepkgs --nosignature` pour un paquet non signé), et
`sudo apt install ./Azimut-…-linux-x86_64.deb` pour un `.deb`.

Les préférences, l'historique et les journaux restent dans les dossiers utilisateur après la
désinstallation ; supprimez-les seulement si vous voulez aussi effacer ces traces.

## Les modules

| Module | Rôle |
|---|---|
| **Dedup** (`dedup`) | Détection et suppression des doublons : hachage du contenu, similarité visuelle, Live Photos (photo + courte vidéo), fichiers modifiés entre deux dossiers, comparaison par prévisualisation avec **lecteur audio et vidéo intégré** (lecture, déplacement, volume, sans ouvrir d'application externe). Un mode plein écran (F11) replie l'en-tête, les dossiers et le sélecteur : l'arbre, l'aperçu et les corrections prennent tout l'écran. |
| **Takeout** (`takeout`) | Réinjecte dates et positions GPS d'un export Google Photos (JSON compagnons) dans les photos et vidéos, avec annulation. |
| **Convert** (`convert`) | Conversion audio, vidéo et images via FFmpeg, par lots. L'extension d'origine reste ajoutée au nouveau nom par défaut (« photo_jpg.avif ») ; une option permet de l'omettre (« photo.avif ») pour garder des noms alignés dans Scope. Format de sortie au choix par famille (AVIF, WebP, H.264, Opus, FLAC…), qualité réglée à la main par curseurs (CRF, preset, débit). Dans « Réglages > Vidéos », les listes « Vidéo » et « Audio » proposent aussi « Original » pour garder le codec d'origine : on peut ne réencoder que l'audio ou que la vidéo (la vidéo d'origine est copiée sans réencodage dans le conteneur choisi : MKV, MP4, MOV ou WebM ; il doit accepter le codec vidéo d'origine). Les listes « Images » et « Audio » proposent aussi « Copie telle quelle » : ces fichiers sont recopiés à l'identique dans le dossier de sortie (métadonnées comprises), par exemple pour ne convertir que les vidéos d'un dossier mixte. Chaque fichier produit est contrôlé (une sortie vide n'est jamais comptée comme réussie) ; les autres fichiers (PDF, documents…) sont copiés par défaut et les JSON Takeout déjà réinjectés ne sont pas recopiés par défaut. Le parallélisme est réglable par famille (images, audios, vidéos, copies) ou automatique à partir des cœurs et du réglage Threads ; en automatique, les curseurs par famille et leur texte d'aide sont masqués et réapparaissent quand on décoche « Parallélisme automatique (recommandé) » ; en automatique, deux vidéos avancent ensemble si le codec choisi est accéléré par le GPU (NVENC, QSV, VA-API, VideoToolbox, AMF), une seule avec un encodeur processeur. À qualité visuelle égale, les profils GPU sont plus rapides et laissent le processeur libre, mais produisent souvent des fichiers plus volumineux que les profils CPU, plus lents et plus compacts. Les profils AV1 matériels (NVENC, QSV, VA-API) n'apparaissent que si FFmpeg expose l'encodeur correspondant. Au démarrage, chaque encodeur GPU listé par FFmpeg est testé par un petit encodage à vide : si le pilote ou le GPU ne répond pas, le profil est marqué indisponible avant le lancement au lieu d'échouer en cours de conversion. La progression est globale (0 à 100 % une seule fois pour tout le lot, les copies puis les images, les audios et les vidéos) : chaque fichier compte pour la même part, et la barre est découpée en segments colorés proportionnels au nombre d'images, d'audios, de vidéos et de copies à traiter. Le libellé indique l'étape en cours avec un temps restant estimé tenant compte de la taille et du type des fichiers, pour que les longues vidéos ne soient pas comptées comme des copies instantanées. Après un arrêt forcé ou un plantage, « Vérifier la sortie… » recherche les fichiers incomplets ou corrompus du dossier de sortie (temporaires d'encodage, tailles anormales, médias illisibles) et propose de les supprimer pour qu'une nouvelle conversion les recrée ; les originaux ne sont jamais touchés. Les vidéos entrelacées (VRO de camescope, DVD, DV) sont désentrelacées automatiquement : une image par demi-image, le rythme double (25 → 50 i/s) et les hachures horizontales des mouvements rapides disparaissent ; la case « Désentrelacer les vidéos entrelacées » de la carte « Sortie » permet de conserver l'entrelacement d'origine. Une vidéo de ces formats déjà convertie par Azimut est refaite une fois au passage suivant, pour perdre ses hachures. Le journal de reprise (`.azimut_convert_state.json`) est la seule preuve qu'une sortie existante vient d'Azimut avec les mêmes réglages : un fichier homonyme sans entrée correspondante n'est jamais écrasé ni déclaré « Déjà converti », et Convert choisit un nom libre (`__1`, `__2`…). Les noms de sortie restent sous 255 octets UTF-8, même avec des caractères accentués. Les copies « déjà au format » (AVIF, WebM AV1, HEIC) sont vérifiées sur leur contenu réel avant d'être copiées ; sinon elles sont réencodées. « Vérifier la sortie… » contrôle aussi les images, et pas seulement les vidéos et les audios. L'option JSON Takeout ne laisse un JSON hors de la sortie que si la date et la position ont été réellement écrites dans un fichier modifiable ; en cas d'échec, de source conservée, de retrait des métadonnées ou de format non inscriptible, le JSON est recopié. La détection des encodeurs au démarrage ne bloque pas l'interface et est annulée proprement à la fermeture ou au lancement d'une conversion. L'aperçu et le lancement tiennent compte du format de sortie pour l'espace disque, et une sortie placée dans un dossier source demande confirmation. La position GPS des vidéos MP4/QuickTime est recopiée de la source via ExifTool quand elle existe (balises QuickTime, Keys, UserData ou XMP), sauf avec « Retirer les métadonnées » ; MKV et WebM ne sont pas concernés. Au plus deux opérations Pillow simultanées limitent la mémoire des images lourdes. Les profils matériels H.264/H.265 incluent AMD AMF, testé au démarrage comme les autres encodeurs GPU. Pour les vidéos et audios à piste stéréo unique dont le son n'est que d'un côté (en tout ou par passages, comme une compilation de camescope), le bouton « Passer en mono » analyse le son de la file, marque les fichiers concernés (« Mono ») et convertit toute leur piste audio en mono (un seul canal, ou deux canaux portant le même signal mono pour les sorties WebM) ; un fichier est retenu si un passage unilatéral dure au moins la moitié de sa durée audible (hors silences), borné entre 10 s et 20 s sans jamais dépasser cette durée audible (un fichier de moins de 10 s audibles doit donc être unilatéral sur toute sa durée), et si ces passages couvrent au moins la moitié de la durée audible. Un passage d'au moins 2 min est retenu même s'il est minoritaire : une vieille cassette avec des séquences de 10 min d'un seul côté séparées par du stéréo est donc détectée, tandis qu'une longue vidéo stéréo avec un court passage panné reste intacte. Le côté faible peut contenir un bruit de fond jusqu'à -35 dBFS et rester 20 dB sous l'autre voie, celle-ci devant rester audible ; des passages séparés par du vrai stéréo ne se cumulent pas. Le mélange en mono est pondéré selon l'énergie mesurée de chaque voie : un fichier entièrement ou très majoritairement unilatéral garde le niveau de sa voie active ; un fichier mixte répartit le mélange entre cette voie et le stéréo (stéréo équilibré : 0,5 / 0,5), donc de brefs déséquilibres au milieu d'un vrai stéréo restent intacts ; les fichiers sans anomalie ne sont pas modifiés (un second clic annule). Sans dossier de sortie choisi, « Démarrer la conversion » affiche une zone interactive qui propose d'en choisir un ou d'utiliser « `<source>_Converted` » à côté des dossiers ajoutés. |
| **Scope** (`scope`) | Compare deux dossiers (arborescence et effectifs par type), en lecture seule : compare la structure et les effectifs d'une copie ou d'une conversion. Les noms restent listés à l'ouverture des familles ; l'audit optionnel « Vérifier le contenu » compare les empreintes BLAKE2b des images, des fichiers audio, des documents et des autres fichiers dans chaque dossier et signale les contenus manquants ou modifiés. Un contenu identique retrouvé sous un autre nom n'est pas compté ; un même nom dont le contenu change n'est pas automatiquement une différence, le contenu étant d'abord recherché ailleurs. L'audit compare les octets exacts ; pour les images lisibles par Pillow, un dHash complète l'empreinte et reconnaît un réencodage (JPEG → AVIF ou WebP) dans un même dossier et une même famille. Les vidéos ne sont pas vérifiées : leurs noms et effectifs restent listés, et un double-clic ouvre le fichier dans l'application associée pour une comparaison manuelle. Pendant l'audit, la barre de progression est découpée en deux phases légendées : empreintes exactes (rapide), puis analyse visuelle des images (plus lente). Les fichiers audio, les documents et les autres fichiers restent comparés octet par octet. Un JSON Takeout reste un document : avec « Tous les types », son absence est signalée séparément du média ; décochez « Documents et code » pour ne comparer que les médias. Le mode « Plein écran » (F11) replie la préparation et donne tout l'écran à l'arborescence et aux options de tri ; les actions et la progression restent accessibles, Échap en sort. La recherche (Ctrl+F) ne garde que les dossiers et fichiers concernés, ouvre le chemin jusqu'à eux et masque le reste ; elle porte sur toute la comparaison, même avec « Seulement les différences », et l'effacer rend l'arborescence d'avant la recherche. |
| **Rename** (`rename`) | Inscrit la date de prise de vue (lue dans les métadonnées) dans le nom des photos, vidéos et fichiers audio, avec confirmation détaillée et annulation. Trois formats de date sont prêts à l'emploi ; « Personnalisé » accepte un motif libre (par exemple `%d.%m.%Y`). |
| **Tags** (`tags`) | Lecture, modification et suppression des métadonnées (EXIF, IPTC, XMP) via ExifTool. La date des vidéos WebM/MKV (`Info:DateTimeOriginal`) est modifiable sur place, avec sauvegarde `_original` optionnelle et annulation. Quand la date de prise de vue change, la date de modification du fichier est alignée dessus par défaut ; l'option reste décochable. Un mode « Plein écran » (F11) replie l'en-tête, la barre d'outils et la zone de dépôt pour donner la place aux tableaux, à l'aperçu et aux préréglages ; F11, Échap ou le bouton en sortent. |

### Barre d'actions et outils externes

Dans chaque module, « Démarrer » arme un compte à rebours de 10 secondes. Pendant ce
décompte, le bouton et « Annuler » forment une capsule qui annule le lancement d'un clic ;
au départ du traitement, elle se sépare en « Traitement en cours… » et « Annuler » (dans
Convert, « Pause » s'intercale et devient « Reprendre » pendant la pause). « Annuler » reste
masqué au repos. Pendant l'analyse du son de Convert (« Passer en mono »), « Annuler l'analyse
du son » s'affiche à droite de la barre de progression et Échap annule aussi l'analyse ;
l'analyse des fichiers ajoutés garde « Annuler » dans la barre d'actions. Ces transitions
suivent « Réduire les animations ».

Dans *Préférences → Outils externes*, un seul bouton « Détecter » relance la vérification des
trois binaires ; un chemin saisi est vérifié séparément dès sa validation, puis enregistré avec
« Enregistrer ».

## Camescopes DVD : VRO, IFO et BUP

Un disque de camescope DVD en mode VR range dans `DVD_RTAV` un seul `VR_MOVIE.VRO` (tout le flux
MPEG-2 du disque), son index `VR_MANGR.IFO` (programmes, durées, date et heure d'enregistrement,
marques de chapitre) et sa copie de secours `VR_MANGR.BUP`.

**Convertir un VRO tel quel ne demande pas l'IFO** : FFmpeg le décode seul. L'IFO sert à retrouver
les dates quand une copie a écrasé celles des fichiers, à découper le VRO en séquences, et à savoir
ce qui reste lisible après des suppressions sur le camescope — une séquence supprimée reste dans le
VRO jusqu'à réécriture de sa zone, et un programme peut être fait de morceaux disjoints.

Azimut ne le lit pas. Convert ne le propose donc pas dans la file (sauf avec « Copier aussi les
autres fichiers (PDF, documents…) », où il est recopié tel quel) ; Scope le range dans « Vidéos »
et ne compare pas son contenu (un double-clic l'ouvre pour une vérification manuelle) ; Rename
laisse un VRO sans date lisible en « Sans date — ignoré », sauf si la case « Sans métadonnées :
utiliser la date de modification » est cochée.

Gardez l'IFO et le BUP avec leurs VRO. `dvd-vr` (0.9.7, github.com/pixelb/dvd-vr, à compiler avec
gcc et make ; aussi dans nixpkgs et Homebrew, absent des dépôts Fedora et Debian) lit cet index :
`dvd-vr VR_MANGR.IFO` liste les programmes avec date et taille, `dvd-vr VR_MANGR.IFO VR_MOVIE.VRO`
les extrait en respectant coupes et suppressions ; il ignore listes de lecture et chapitres.
Certains camescopes écrivent un index propriétaire (Samsung) qu'il refuse avec « invalid DVD-VR IFO
identifier » : aucune date n'en sort. VLC n'aide pas : ouvert sur `VR_MANGR.IFO`, il joue
`VR_MOVIE.VRO` d'un bout à l'autre sans lire la table des programmes.

## Dedup : lecteur intégré, quarantaine, corbeille et suppression définitive

**Lecteur intégré.** Sélectionner un fichier audio ou vidéo (ou deux, pour les comparer) ouvre un lecteur dans le
panneau de droite : lecture/pause, curseur de position (un clic saute à l'endroit voulu), volume et sourdine.
Le double-clic lance ou met en pause la lecture au lieu d'ouvrir une application. Un seul des deux aperçus joue à la
fois. Les fichiers sont lâchés avant toute suppression, déplacement ou fermeture de la fenêtre. Si un codec n'est
pas lisible, le bouton « Ouvrir dans le lecteur du système » reste disponible. Le lecteur demande le module
PySide6-Addons (installé avec Azimut) ; sans lui, l'aperçu image habituel est utilisé.

**Raccourcis.** La main droite garde les flèches pour naviguer ; la main gauche agit sur la sélection :
**G** Garder, **S** Supprimer, **T** Tout supprimer, **C** Garder uniquement celui-ci et **A** Proposition auto.
Chaque bouton des corrections manuelles écrit son raccourci, et l'aide (F1) les rappelle. Ces lettres sont
fixes, quelle que soit la langue de l'interface. Elles agissent quand la liste des résultats a le focus et
qu'une ligne est sélectionnée ; sans sélection, dans la recherche ou dans les listes déroulantes, elles
restent des lettres. Espace bascule Garder / Supprimer et Suppr propose la suppression. Sur un clavier non
latin (cyrillique, grec, hébreu, arabe, devanagari), la touche physique qui porte la lettre agit de la même
façon. Un clavier à composition (japonais, coréen, chinois) demande de saisir en mode latin.
La ligne choisie garde son vert ou son rouge : une barre orange, au début de la ligne, marque la
sélection, et le survol ne repeint plus la ligne. Préférences → Apparence, « Sélection de ligne »
remplace cette barre par un fin encadrement orange ; l'aperçu montre le choix en direct. Ce réglage
s'applique aux tableaux et aux arbres de tous les modules.

**Plein écran.** Le bouton « Plein écran » de la barre des résultats (F11) replie l'en-tête, les dossiers
et le sélecteur Options/Résultats : l'arbre, l'aperçu et les corrections prennent tout l'écran, et les
actions restent accessibles. Échap quitte le mode (dans la recherche, il efface d'abord le texte ;
pendant un traitement, il demande d'abord son annulation) ; « Quitter le plein écran » en sort
toujours. Dans un onglet Azimut, seule la place de l'onglet est utilisée et la fenêtre d'Azimut ne
change pas.

Le mode se choisit dans « Mode de suppression ». Les trois modes retirent de leur emplacement les
fichiers marqués « Supprimer », mais ne laissent pas les mêmes possibilités de retour :

| Mode | Sort du fichier | Retour possible | Contrôle avant retrait |
|---|---|---|---|
| **Quarantaine** | Dossier `Quarantaine_<date>` | Oui, via le `journal.csv` | Taille, date et gardien |
| **Corbeille** | Corbeille du système | Oui, tant qu'elle n'est pas vidée | Taille, date et gardien |
| **Définitive** | Retiré du disque | Non | Taille, date et BLAKE2b complet |

La corbeille système n'est proposée que si le module `send2trash` est installé.

**Quarantaine.** Les fichiers sont déplacés dans un dossier `Quarantaine_<horodatage>` créé à
l'emplacement indiqué (par défaut, le dossier parent de A), en conservant leur côté (A ou B) et
leur chemin relatif. Le `journal.csv` est écrit et synchronisé avant chaque déplacement ;
`journal.meta.json` enregistre les dossiers analysés. « Annuler une application… » demande ce
journal puis remet les fichiers à leur place, sans jamais écraser un fichier existant. La
restauration refuse une source hors du dossier de quarantaine, une destination hors des dossiers
analysés, un emplacement d'exécution automatique ou une taille différente de celle du journal. Un
journal importé ou antérieur, sans liste de dossiers, déclenche un avertissement et une
confirmation explicite. Un fichier dont l'emplacement d'origine est déjà occupé reste en
quarantaine et est signalé comme erreur.

**Corbeille système.** Les fichiers partent dans la corbeille du système, sans journal dans
l'application. On peut les récupérer tant que la corbeille n'a pas été vidée, avec le
gestionnaire de fichiers du système ; Azimut ne propose pas cette restauration. Si `send2trash`
est absent, ce mode n'apparaît pas.

**Suppression définitive.** Aucune copie ni journal n'est conservé : le fichier est retiré du
disque et l'opération ne peut pas être annulée. Deux confirmations sont demandées, avec « Non »
par défaut. Avant chaque retrait, pour les doublons exacts, Azimut relit l'empreinte BLAKE2b
complète du fichier à supprimer et celle de l'exemplaire conservé, et les compare aux empreintes
de l'analyse. L'exemplaire est revérifié avant chaque suppression d'un même groupe. Si un contenu
a été réécrit avec la même taille et la même date, si l'exemplaire a disparu ou ne correspond
plus, le fichier est ignoré et le lot continue ; le compte rendu affiche par exemple
« Ignoré (contenu modifié depuis l'analyse) » ou « Ignoré (aucun exemplaire conservé valide) ».

La revérification relit entièrement les fichiers : sur un gros groupe, elle peut prendre plusieurs
minutes. Il n'existe volontairement pas d'option pour la désactiver, car elle est la seule
protection contre la perte d'un contenu modifié depuis l'analyse. Elle a lieu juste avant le
retrait ; une modification faite par un autre programme pendant l'opération peut toutefois
échapper au contrôle. Pour les images « similaires », le contenu n'est pas identique : le
contrôle reste la taille, la date et la distance perceptuelle (dHash), et la suppression n'est
appliquée qu'après validation.

Dans tous les modes, un fichier d'un dossier protégé n'est jamais proposé ; un groupe sans
exemplaire conservé est ignoré ; une erreur sur un fichier est signalée sans interrompre les
autres. L'application peut être annulée entre deux fichiers : les fichiers déjà traités le
restent, les suivants ne sont pas touchés. L'option « Dossiers vides » supprime les dossiers
devenus vides après l'opération. En cas de doute, préférez la quarantaine ou la corbeille.

## Où aller plus loin

- [README](README.md) : présentation, installation de développement, lancement et tests.
- [COMPATIBILITE.md](COMPATIBILITE.md) : systèmes supportés et limites connues.
- [BUILD.md](BUILD.md) : construction des paquets.
- [RELEASING.md](RELEASING.md) : publication d'une version.
