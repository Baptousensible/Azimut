# Compatibilité d'Azimut — Windows, macOS et Linux

Audit de la version **0.2.0** du dépôt, réalisé le 6 novembre 2026.

Objet : vérifier ce qu'Azimut peut réellement promettre sur chaque système, repérer les
incompatibilités concrètes dans le code et dans la chaîne de fabrication, et proposer un
protocole de vérification reproductible. Le périmètre est l'ordinateur de bureau ; le mobile
est traité en fin de document.

| Légende | Signification |
|---|---|
| **Vérifié** | exécuté sur la machine d'audit ou mesuré dans le code |
| **Attendu** | déduit du comportement documenté de Qt et du code, non exécuté ici |
| **À corriger** | défaut identifié, avec référence de fichier |
| **Non supporté** | ne peut pas fonctionner sans travail supplémentaire |

---

## 1. Synthèse

| Plateforme | Base technique | Paquet livré | Verdict |
|---|---|---|---|
| Windows 10 1809 → 22H2 (x64) | Qt 6.12 : **dernière version supportant Windows 10** | `setup.exe` + `portable.zip` x64 | Fonctionne ; PySide6 borné < 6.13 (AZ-C02) |
| Windows 11 (x64) | Qt 6.12 | idem | Fonctionne |
| Windows 11 ARM64 | Qt 6.12 ARM64, PyInstaller et Rust ARM64 | `setup.exe` + `portable.zip` x64 et ARM64 (paquets ARM64 optionnels) | Fonctionne nativement depuis la 0.6.0 ; ExifTool (Perl x64) reste émulé ; tests natifs `windows-11-arm` |
| macOS 14.4+ Apple Silicon | PySide6 6.12 : roue `macOS 14.0+` | DMG `arm64` | Fonctionne |
| macOS 14.4+ Intel | idem | DMG `x64` (optionnel) | Fonctionne ; runners Intel retirés en 2027 |
| macOS 12 / 13 | **non supporté par PySide6 6.12** | bundle déclaré `14.4` | **Non supporté** ; cible déclarée conforme (AZ-C01) |
| Linux x86_64, glibc ≥ 2.35 | PySide6 x86_64 : glibc ≥ 2.34 | AppImage | Fonctionne |
| Linux x86_64, glibc 2.34 (RHEL 9) | roue PySide6 compatible | AppImage | **Échoue** : l'AppImage est construite sur Ubuntu 22.04 (plancher 2.35) |
| Linux ARM64 | roue PySide6 ARM64 : glibc ≥ **2.39** | aucun paquet | **Non supporté** (pas de build ; tags ARM64 détectés, AZ-C04) |
| Linux musl (Alpine) | pas de roue PySide6 | aucun paquet | Non supporté |
| Wayland (KDE, GNOME, wlroots…) | plugin `libqwayland.so` présent | — | Fonctionne ; survol et menus sans position globale (AZ-C15/16) |
| Xorg / XWayland | plugin `libqxcb.so` | — | Fonctionne ; dépend de `libxcb-cursor0` (embarquée par l'AppImage) |

### Les cinq points à traiter en premier

1. **macOS** : `LSMinimumSystemVersion` vaut `12.0` alors que le PySide6 utilisé exige macOS 14.
   C'est une promesse fausse : l'application se lance puis échoue au chargement des bibliothèques Qt.
2. **Windows 10** : la contrainte `PySide6>=6.6` laisse une reconstruction future passer à Qt 6.13,
   qui abandonne Windows 10. Il faut épingler la borne haute tant que Windows 10 est supporté.
3. **Fenêtres** : la fenêtre de module impose `960 × 640` ; sur un 1366 × 768 à 125 % (1093 × 614
   logiques) ou un 1920 × 1080 à 175 % (1097 × 617), elle est plus haute que l'écran.
4. **Aperçu PDF** : `PySide6-Essentials` ne contient pas QtPdf, et `packaging/azimut.spec` exclut QtPdf.
   L'aperçu PDF passe donc par un moteur système (poppler, Ghostscript ou ImageMagick) ; sans aucun
   de ces outils il affiche un repli explicite, et le test reste vert là où ils sont présents.
5. **Linux hors Ubuntu récent** : l'AppImage exclut RHEL 9 et Debian 11, et aucun paquet ARM64
   n'existe. La promesse « Linux » est plus étroite que ce que les utilisateurs entendent.

**État au 19 décembre 2026** : les cinq points sont traités — macOS 14.4 (AZ-C01), PySide6
borné < 6.13 (AZ-C02), fenêtres adaptées à `availableGeometry()` (AZ-C03/C14), aperçu PDF par
moteur externe avec repli (AZ-C06), plancher glibc 2.35 assumé avec `.deb`/`.rpm` (AZ-C05/C17).
Voir §8 et §11.

**Ajout 0.6.0 — Windows 11 ARM64** : paquets natifs ARM64 (installeur et archive portable),
tests sur le runner natif `windows-11-arm`, clés `windows-arm64-installer`/`windows-arm64-portable`
dans le manifeste signé et choix des paquets selon l'architecture du binaire installé. ExifTool
(Perl x64) reste exécuté par émulation x64. Les paquets ARM64 restent optionnels. FFmpeg ARM64 vient du build MSVC statique GPL System233 (BtbN désactive `libvpx` sur
`winarm64`) ; le wheel Pillow ARM64 n'embarque pas le greffon AVIF (`_avif.pyd`), sans conséquence
sur Convert qui encode l'AVIF avec FFmpeg.

---

## 2. Méthode et limites

### Ce qui a été vérifié ici

Machine d'audit : **Fedora Linux 44 (KDE Plasma Desktop)**, session **Wayland**, noyau
`7.2.11`, Python **3.14.8**, PySide6 **6.12.0**, Qt **6.12.0**, x86_64, glibc **2.43**.

- `pytest -q` : **472 réussis, 1 échec, 1 ignoré** en 29 s (mesure d'origine, antérieure à l'audit de
  `docs/AUDIT/`). L'échec était `tests/ui/test_polish.py::test_preview_pdf_renders_page` (`QtPdf` absent de
  `PySide6-Essentials`) : il est corrigé depuis (AZ-C06, § 8).
- Les deux plateformes Qt démarrent réellement : `wayland` **et** `xcb` (XWayland) chargent,
  avec un écran 1920 × 1080, `devicePixelRatio = 1.0`, DPI logique 96.
- Le plugin Wayland est bien présent dans la roue PySide6
  (`PySide6/Qt/plugins/platforms/libqwayland.so`), comme le plugin `xcb`.
- Mesures hors écran : le plugin `offscreen` déclare un écran 800 × 800 ; Azimut n'a pas de taille
  minimale (0 × 0) ; la fenêtre de module impose 960 × 640 et demande 1180 × 780.
- Lecture statique de toutes les branches `sys.platform` : chemins, binaires, workers, fichiers,
  renommage, Takeout, Live Photos, packaging PyInstaller, AppImage, DMG, installeur Windows, CI.

### Ce qui n'a pas pu être exécuté

- Aucun lancement réel sous Windows ni macOS : les conclusions Windows/macOS viennent du code,
  des métadonnées de paquet et de la documentation officielle Qt/PySide6.
- La matrice des environnements de bureau est **raisonnée** (comportement Qt documenté + code),
  pas mesurée : seul KDE Plasma 6 Wayland et XWayland ont été exécutés ici.
- Aucun test sur écran HiDPI réel, sur second écran, ni sur lecteur réseau.

---

## 3. Socle technique : ce que Qt 6.12 / PySide6 6.12 supportent

| Élément | Support officiel 6.12 | Conséquence pour Azimut |
|---|---|---|
| Windows | 10 (1809+) x64, 11 x64, ARM64. **6.12 est la dernière version supportant Windows 10** | Ne pas dépasser Qt 6.12 tant que Windows 10 reste cible |
| macOS | Cible 14.4+ (y compris macOS 26) ; roue PyPI `macosx_14_0_universal2` | Relever la version minimale du bundle |
| Linux x86_64 | glibc 2.34+ | Cohérent avec un build sur Ubuntu 22.04 (2.35) |
| Linux ARM64 | roue PyPI `manylinux_2_39_aarch64` | Exige Ubuntu 24.04+, Debian 13+, Fedora 40+ |
| Python | Roues `abi3` CPython 3.10+ | Python 3.11+ déclaré ; 3.12 testé en CI ; 3.14 vérifié ici |
| Modules Qt | `PySide6-Essentials` exclut QtPdf, QtMultimedia, QtWebEngine… | QtMultimedia vient de `PySide6-Addons` (aperçu vidéo) ; l'aperçu PDF dépend d'un moteur système |

> Le paquet `pyproject.toml` déclare `PySide6>=6.6` (roue complète), tandis que
> `requirements.txt` déclare `PySide6-Essentials>=6.6`. Les deux chemins n'embarquent pas les
> mêmes modules Qt : toute fonctionnalité reposant sur un module « Addons » doit être soit
> ajoutée explicitement, soit retirée de l'interface.

---

## 4. Windows

### 4.1 Versions et architectures

| Système | Statut | Remarque |
|---|---|---|
| Windows 11 21H2 → 25H2 x64 | Supporté | Cible principale |
| Windows 10 1809 → 22H2 x64 | Supporté par Qt 6.12 | Fin du support Microsoft le 14 octobre 2025 ; dernière version Qt compatible |
| Windows 10 LTSC 2019 / 2021 | Supporté | Même base 1809 / 21H2 |
| Windows 11 ARM64 | Par émulation x64 | Pas de paquet natif ; encodage vidéo plus lent |
| Windows Server 2022 | Attendu | Non testé ; pas de support Qt officiel « desktop » |
| Windows 8.1 et antérieurs | Non supporté | Qt 6 exige Windows 10 |

### 4.2 Points de compatibilité

**W1 — Fin de Windows 10 avec Qt 6.13 (priorité haute).**
`requirements.txt` et `pyproject.toml` imposent seulement `PySide6>=6.6`. Une reconstruction
après la sortie de Qt 6.13 retirerait Windows 10 sans qu'aucun test ne le signale. Épingler
`PySide6>=6.6,<6.13` (et documenter la décision) tant que Windows 10 est supporté.

**W2 — Chemins longs (priorité haute).**
Les exports Google Takeout produisent des chemins profonds, souvent au-delà de 260 caractères.
Windows ne les accepte que si **deux** conditions sont réunies : la stratégie
`LongPathsEnabled` est active et l'exécutable est déclaré `longPathAware` dans son manifeste.
Les PyInstaller récents activent `longPathAware` dans le manifeste généré ; il faut le vérifier
pour la version utilisée (`pyinstaller>=6.6`) et documenter la clé de registre. Un test avec un
chemin de 300 caractères est indispensable : c'est un cas d'usage central (Takeout), pas un cas
limite théorique.

**Corrigé (AZ-C07).** `packaging/azimut.spec` ne surcharge pas le manifeste ; PyInstaller
≥ 6.6 (`requirements-build.txt`, lock 6.22.3) déclare `longPathAware` par défaut. La stratégie
(clé `LongPathsEnabled` + manifeste) est documentée dans `BUILD.md`, et
`tests/core/test_long_paths.py` parcourt et renomme un chemin de plus de 320 caractères
(ignoré proprement sous Windows si `LongPathsEnabled` est désactivé).



**W3 — ARM64 (priorité moyenne).**
`platform_tag()` renvoie toujours `windows-x64` (`azimut/core/binaries.py:73`) : même si un
dossier `bin/windows-arm64` existait, il ne serait jamais consulté. Le paquet x64 fonctionne
sur Windows 11 ARM64 par émulation, FFmpeg compris, avec une perte de performance à l'encodage.

**W4 — SmartScreen et antivirus (priorité support).**
Le paquet n'est pas signé et l'UPX est désactivé (bon choix). SmartScreen affiche donc
« Windows a protégé votre ordinateur », et certains antivirus peuvent mettre en quarantaine un
exécutable PyInstaller non signé. C'est documenté dans `RELEASING.md` ; un certificat de
signature reste la seule correction durable.

**W5 — Écrans à échelle différente (corrigé).**
`azimut/ui/icons.py` prenait le facteur HiDPI sur `QGuiApplication.primaryScreen()` uniquement,
résultat mis en cache. Désormais `_active_screen()` lit l'écran de la fenêtre active (la primaire
ne sert que de repli), le cache de rendu est indexé par densité, et un objet Qt déjà détruit est
ignoré. Sur un portable 150 % relié à un écran 100 %, chaque écran est donc rendu à sa propre
échelle. Le zoom suit le même principe : mémorisé par écran (nom + facteur d'échelle, clé
`zoom_by_screen`), il est réévalué quand la fenêtre change d'écran.

**W6 — CLI silencieuse dans le paquet (priorité moyenne).**
`console=False` dans `packaging/azimut.spec` : `Azimut.exe --list`, `--version` et `--help` n'écrivent
rien, même avec une redirection. C'est cohérent avec une application à fenêtres, mais cela
interdit toute automatisation sur Windows. `--selftest` contourne le problème en écrivant un
JSON ; documenter cette voie ou produire une variante console.

**Documenté (AZ-C12).** `BUILD.md` documente les deux voies : `python main.py --list` depuis les
sources et `Azimut.exe --selftest rapport.json`, qui écrit le rapport JSON sans console.

**W7 — OneDrive et points d'analyse (priorité moyenne).**
Les fichiers « à la demande » de OneDrive ont une taille apparente nulle et sont hydratés à la
lecture. Dedup peut donc télécharger toute une bibliothèque cloud en croyant calculer des
hashes locaux. Détecter `FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS` (ou au minimum prévenir dans
l'interface) éviterait une surprise coûteuse.

**Corrigé (AZ-C13).** `fsutil.is_cloud_only()` reconnaît `FILE_ATTRIBUTE_OFFLINE`,
`RECALL_ON_OPEN` et `RECALL_ON_DATA_ACCESS`. Dedup passe `skip_cloud_only=True` à
`iter_files` (les fichiers ne sont jamais ouverts) : le parcours Python est celui utilisé sous
Windows, l'inventaire natif étant réservé à Unix ; `ScanStats.cloud_skipped` compte les ignorés
et un avertissement WARN le signale
(« uniquement dans le cloud ou hors ligne (OneDrive, iCloud Drive…) ignoré(s) »). Test :
`tests/dedup/test_cloud.py` (attributs simulés, parcours Python). Les attributs réels ne sont
pas exerçables sur Linux/macOS.

**W8 — Ce qui est déjà correct.**
`CREATE_NO_WINDOW` est appliqué à tous les sous-processus (`binaries.py`, `workers.py`,
`azimut/ui/widgets.py`, `azimut/modules/dedup/livephoto.py`) : aucune fenêtre noire ne clignote. Les collisions de noms sont
comparées en minuscules dans Rename (`taken`, `entries`), ce qui correspond au système de
fichiers insensible à la casse. Les caractères interdits sont neutralisés
(`sanitize_prefix`, `_ILLEGAL`), et les noms finissant par un point ou une espace sont nettoyés.
L'installeur Inno installe par utilisateur (`PrivilegesRequired=lowest`), ce qui évite UAC.

**W9 — Verrous et partages réseau (priorité basse).**
Un fichier ouvert dans l'Explorateur ou analysé par l'antivirus peut provoquer une erreur de
partage lors du renommage ou de la conversion. Les erreurs sont déjà remontées fichier par
fichier ; rien de bloquant.

### 4.3 Protocole de test Windows

1. Machine virtuelle Windows 10 22H2 **et** Windows 11 x64, écran 1366 × 768 à 125 %.
2. Installer en silencieux, lancer `--selftest`, vérifier `rapport.json`.
3. Ouvrir Azimut, chaque module, redimensionner la fenêtre à la taille minimale : aucun contrôle
   ne doit sortir de l'écran.
4. Créer une arborescence Takeout de plus de 300 caractères, lancer Takeout puis Rename.
5. Brancher un second écran à une autre échelle et déplacer la fenêtre.
6. Convertir une vidéo en H.264 ; vérifier qu'aucune console ne s'ouvre.
7. Vérifier le comportement d'un fichier OneDrive « à la demande » dans Dedup.

---

## 5. macOS

### 5.1 Versions et architectures

| Système | Statut | Remarque |
|---|---|---|
| macOS 26 (Tahoe) | Attendu | Qt 6.12 le cite explicitement |
| macOS 15 (Sequoia) | Attendu | Base des runners `macos-15` |
| macOS 14.4+ (Sonoma) | Supporté | Cible minimale de Qt 6.12 |
| macOS 14.0 → 14.3 | Limite | Roue taguée 14.0, cible Qt 14.4 : déclarer 14.4 |
| macOS 13 Ventura | **Non supporté** | Exigerait d'épingler une version antérieure de PySide6 |
| macOS 12 Monterey | **Non supporté** | idem |
| Intel x64 | Supporté | DMG séparé ; runners Intel retirés en 2027 |
| Apple Silicon | Supporté | DMG `arm64` |

### 5.2 Points de compatibilité

**M1 — Version minimale annoncée fausse (priorité haute).**
`packaging/azimut.spec:180` déclare `LSMinimumSystemVersion = 12.0`. Or la roue PySide6 6.12
est taguée `macOS 14.0+` et Qt 6.12 cible 14.4. Sur macOS 12 ou 13, le bundle peut être copié
et lancé, puis échouer au chargement de `QtCore` : l'utilisateur voit une application qui
« ne s'ouvre pas », sans message utile. Relever la valeur à `14.4` (ou `14.0` au minimum) et
l'indiquer dans `RELEASING.md`. Si le support de macOS 12/13 est un objectif, il faut au
contraire épingler PySide6 6.6–6.8 et le tester réellement.

**M2 — Signature ad hoc, pas de notarisation (priorité support).**
`make_dmg.sh` signe chaque binaire Mach-O en ad hoc, ce qui est indispensable sur Apple
Silicon et suffisant pour exécuter l'application, mais Gatekeeper affiche « Azimut ne peut pas
être vérifié ». La parade est documentée (`xattr -dr com.apple.quarantine`). La notarisation
Apple reste payante et hors périmètre.

**M3 — Autorisations TCC (priorité haute pour l'usage réel).**
Une application non sandboxée déclenche quand même les demandes macOS lors du premier accès
aux dossiers **Bureau**, **Documents**, **Téléchargements**, aux volumes amovibles et aux
dossiers réseau. Un refus se traduit par `PermissionError`/`OSError` dans les modules. Il faut
tester ce parcours et afficher un message explicite (« Autorisez Azimut dans Réglages Système →
Confidentialité et sécurité → Accès aux fichiers »), sinon l'utilisateur conclut à un bug.

**M4 — Unicode NFC/NFD (priorité moyenne).**
macOS stocke historiquement les noms en forme décomposée (NFD). `Rename` gère explicitement
NFC **et** NFD (`resolve_path`), et les Live Photos normalisent en NFC (`livephoto._fold`).
En revanche, Takeout indexe les JSON avec `title.lower()` sans normalisation
(`azimut/modules/takeout/engine.py`, `DirIndex`) et la recherche de doublons compare des
chaînes brutes. Un média copié depuis un volume exFAT (NFC) à côté d'un JSON extrait sur APFS
(NFD) peut donc être classé « Sans JSON », avec un accent pour seule différence.

**Corrigé (AZ-C10).** `name_key()` (NFC + minuscules) est utilisé dans `DirIndex` et les
comparaisons de noms, ce qui aligne les médias et JSON quelle que soit leur forme Unicode.

**M5 — Système de fichiers insensible à la casse (priorité moyenne).**
APFS est insensible à la casse par défaut, mais `os.path.normcase` est une identité sous POSIX.
Dans `azimut/modules/convert/engine.py`, `path_key` ne distingue donc pas `IMG.JPG` et `img.jpg`, qui sont
pourtant le même fichier. Dedup peut traiter deux fois le même média ou manquer une paire.
Normaliser en `casefold()` sur `darwin` (et Windows) corrigerait le cas.

**Corrigé (AZ-C11).** `fsutil.fold_path_case()` applique `normcase` sous Windows et
NFC + `casefold()` sous macOS (identité ailleurs) ; `fsutil.path_key()` s'en sert, et Dedup,
Convert, Rename, Tags et Takeout passent par ce helper pour leurs comparaisons et verrous.
Compromis : un volume APFS sensible à la casse confondrait deux noms qui ne diffèrent que par la
casse. Test : `tests/core/test_case_cloud.py`.

**M6 — Barre de menus et raccourcis (priorité basse).**
L'application ne crée pas de `QMenuBar`. Qt fournit donc le menu applicatif minimal (Quitter),
mais pas d'entrée « Préférences… » ni « À propos ». Les raccourcis `Ctrl+,`, `Ctrl+T`,
`Ctrl+Entrée` sont traduits en ⌘ par Qt et fonctionnent dans la fenêtre. À vérifier tout de
même : `⌘Q` pendant un traitement doit passer par la confirmation « traitements en cours ».

**Corrigé (AZ-C18).** `atlas_window._build_menu()` crée un `QMenuBar` : menu « Azimut »
(« À propos d'Azimut », « Préférences… », « Quitter ») avec les rôles macOS `AboutRole`,
`PreferencesRole` et `QuitRole`, puis Fichier, Présentation, Fenêtre et Aide. Le menu est
exercé par les tests de fumée Atlas ; le comportement réel de `⌘Q` pendant un traitement
reste à vérifier sur macOS.

**M7 — Chemins dans le bundle (déjà correct).**
`app_root()` utilise `sys._MEIPASS` (dossier `Contents/Frameworks` pour un `.app`), et le spec
embarque `bin/<tag>` au même niveau. `make_dmg.sh` exécute l'auto-test depuis le DMG monté :
c'est la bonne vérification. ExifTool et Perl portables sont inclus ; les binaires téléchargés
par `fetch_binaries.py` n'ont pas l'attribut de quarantaine (téléchargement direct).

**M8 — Fin des runners Intel (planification).**
Apple abandonne Intel et GitHub retirera ses runners en 2027. La version Intel est déjà
marquée optionnelle dans la CI ; il faudra décider explicitement de l'arrêter, pas la laisser
casser silencieusement.

### 5.3 Protocole de test macOS

1. macOS 14.4 et 15 (Apple Silicon), plus un Mac Intel si le DMG est conservé.
2. Monter le DMG, copier dans `/Applications`, lancer par double-clic (Gatekeeper), puis
   `xattr -dr com.apple.quarantine` et relancer.
3. Ouvrir un dossier du Bureau, des Documents et un volume externe : vérifier les demandes TCC.
4. Prendre des photos au nom accentué (`Café.jpg`) et vérifier Takeout, Rename, Dedup.
5. Vérifier `⌘Q` pendant un traitement et `⌘,`.
6. Vérifier l'aperçu des formats HEIC, AVIF, RAW et PDF.

---

## 6. Linux

### 6.1 Distributions et plancher glibc

Les paquets Linux (AppImage, .deb, .rpm, .tar.gz) sont construits sur **Ubuntu 22.04** (glibc 2.35).
C'est le plancher réel des paquets, pas celui de PySide6 (2.34).

| Distribution | glibc | Paquets x86_64 | Remarque |
|---|---|---|---|
| Ubuntu 24.04 / 24.10 / 25.04 | 2.39+ | Oui | |
| Ubuntu 22.04 | 2.35 | Oui | Base de construction |
| Ubuntu 20.04 | 2.31 | **Non** | Fin de vie ; roue PySide6 elle-même trop récente |
| Debian 13 | 2.41 | Oui | |
| Debian 12 | 2.36 | Oui | |
| Debian 11 | 2.31 | **Non** | |
| Linux Mint 22 | 2.39 | Oui | |
| Linux Mint 21 | 2.35 | Oui | |
| Linux Mint 20 | 2.31 | **Non** | |
| RHEL 9 / AlmaLinux 9 / Rocky 9 | 2.34 | **Non** | 0.01 sous le plancher : frustrant, et corrigeable |
| RHEL 8 | 2.28 | Non | |
| RHEL 10 | 2.39 | Oui | |
| Fedora 40 → 44 | 2.39+ | Oui | 2.43 vérifié ici |
| Fedora 36 → 39 | 2.35+ | Oui | |
| openSUSE Leap 15.6 | 2.38 | Oui | |
| openSUSE Tumbleweed | récent | Oui | |
| Arch / Manjaro | récent | Oui | |
| Alpine (musl) | — | **Non** | Aucune roue musl |
| Raspberry Pi OS 64 bits (bookworm) | 2.36 | **Non** | Pas de paquet ARM64, et roue ARM64 exigeant 2.39 |

**Conséquence pratique.** « Linux » signifie aujourd'hui : x86_64, glibc ≥ 2.35. FUSE 2 n'est
nécessaire que pour l'AppImage (ou `--appimage-extract-and-run`) ; les paquets `.deb`, `.rpm` et
`.tar.gz` n'en dépendent pas. C'est une part importante du parc, mais pas RHEL 9, pas Debian 11,
pas ARM64. Deux options :

- construire dans un conteneur `manylinux_2_34` pour descendre à 2.34 et couvrir RHEL 9 ;
- ou assumer le plancher 2.35 et publier en plus un Flatpak (qui embarque son runtime et règle
  à la fois glibc, FUSE et l'intégration bureau).

**Décision (AZ-C05/C17).** Pour la version 0.5, le plancher **glibc 2.35** est assumé : les
paquets `.deb` et `.rpm` sont fournis (sans dépendance FUSE), l'AppImage reste pour les
distributions avec FUSE 2, et le `.tar.gz` couvre le reste. RHEL 9 / Debian 11 (glibc 2.31–2.34)
et ARM64 restent hors paquets officiels. Le Flatpak n'est pas produit et reste une idée
(`docs/IDEES.md`) à planifier si la demande existe.

### 6.2 Wayland et Xorg

Azimut est dans la meilleure catégorie possible pour Wayland : **pas d'icône de zone de
notification, pas de raccourci global, pas de capture d'écran, pas de positionnement de fenêtre
au démarrage**. Ce sont les quatre sources classiques d'incompatibilité. Le reste est géré par
Qt.

| Sujet | Wayland | Xorg / XWayland |
|---|---|---|
| Plugin | `libqwayland.so` (présent) | `libqxcb.so` (présent) |
| Décorations | Client-side (Qt) ; GNOME ne fait pas de SSD | Serveur (KWin, Xfwm, Muffin…) |
| Identité de fenêtre | `setDesktopFileName("azimut")` + `azimut.desktop` de l'AppImage → icône correcte | `WM_CLASS` |
| Positionnement | Impossible par l'application ; Azimut ne le fait pas | Libre |
| Menus contextuels | Ancrés au widget (`mapToGlobal` relatif au widget, AZ-C16) | Position respectée |
| Pointeur global | Plus aucun `QCursor.pos()` ni `widgetAt()` dans `azimut` (AZ-C15) | Fiable |
| Échelle fractionnaire | Appliquée (Qt 6.12) ; forcer `QT_SCALE_FACTOR_ROUNDING_POLICY=PassThrough` si arrondi | Souvent flou sans `QT_SCALE_FACTOR` |
| Glisser-déposer | Standard entre applications natives ; passe par le portail pour les apps sandboxées | Standard |
| Boîtes de dialogue | Portail XDG (GNOME/KDE) ou dialogue Qt | Dialogue Qt |
| Presse-papiers | Géré par Qt | Géré par Qt |
| `QT_QPA_PLATFORM=xcb` | Fonctionne via XWayland (vérifié) | — |
| `QT_QPA_PLATFORM=wayland` | Vérifié | — |

Deux points de code ont été retouchés (AZ-C15, AZ-C16) :

- **Survol des onglets et des cartes** : `atlas_window.py` n'utilise plus `QCursor.pos()` ni
  `QApplication.widgetAt()`. Le survol d'onglet suit `Enter`/`MouseMove`/`Leave` avec la
  position locale de l'événement ; les cartes mémorisent la dernière position locale du
  pointeur et recalent leur halo au défilement. `GlassFrame.sync_hover` utilise `underMouse()`,
  `icon_motion.py` la position de l'événement, `DropZone` `underMouse()`. Vérifié par
  `tests/ui/test_wayland_hover.py` et les tests de survol d'Atlas ; le ressenti sur un vrai
  compositeur Wayland reste à contrôler manuellement.
- **Menus contextuels** : les menus sont ancrés au widget avec
  `self.mapToGlobal(self.rect().center())` (`azimut/ui/widgets.py`) et
  `self.btn_out.mapToGlobal(pos)` (`azimut/modules/convert/window.py`), sans lecture du pointeur
  global.

### 6.3 Environnements de bureau

Statut « Attendu » = déduit du comportement Qt et du code, non exécuté pendant cet audit.
Seul **KDE Plasma 6 Wayland + XWayland** a été exécuté.

| Environnement | Session | Décorations / dialogues | Statut |
|---|---|---|---|
| KDE Plasma 6 | Wayland (défaut) | SSD KWin, portail KDE | **Vérifié** (Fedora 44) |
| KDE Plasma 5.27 | X11 (défaut) | SSD KWin | Attendu |
| GNOME 45 → 49 | Wayland (défaut) | CSD Qt, portail GNOME, pas de SSD | Attendu ; tester le thème sombre |
| XFCE 4.18 / 4.20 | X11 | Xfwm, dialogues Qt (pas de portail) | Attendu |
| Cinnamon 6 | X11 | Muffin | Attendu |
| MATE 1.28 | X11 | Marco | Attendu |
| Budgie 10.9 | Wayland | Magpie | Attendu |
| LXQt 2.x | X11 / Wayland (labwc) | Openbox/labwc | Attendu |
| Deepin 23 | Wayland / X11 | DDE, thème Qt maison | À tester : risque de conflit de thème de plateforme |
| Pantheon 8 (elementary) | Wayland | GTK, portail | Attendu |
| COSMIC (Epoch 1) | Wayland | smithay | Attendu |
| i3 / Sway / Hyprland / river / niri | X11 / Wayland | Tuilage, pas de décoration | Voir 6.4 |
| WSLg (Windows 11) | Wayland + XWayland | — | Attendu ; accès `/mnt/c` lent |
| ChromeOS Crostini | Wayland | — | Attendu ; FUSE disponible |

Aucun de ces environnements ne nécessite de code spécifique : le style `Fusion`
(`azimut/ui/app.py:29`), la palette Qt complète et les icônes SVG embarquées garantissent un
rendu identique, indépendamment du thème GTK/Qt du système. C'est un choix robuste : les icônes
ne dépendent pas d'une police d'emoji ni d'un thème d'icônes installé.

### 6.4 Fenêtres et gestionnaires de tuilage

Le vrai risque Linux n'est pas le serveur graphique, c'est la **taille minimale** :

- `ModuleWindow.setMinimumSize(960, 640)` (`azimut/ui/module_window.py:126`) ;
- `PreferencesDialog` et `TipsDialog` se dimensionnent sur leur contenu, puis sont plafonnés à la
  zone utile de l'écran (`GlassDialog.fit_to_content`, `azimut/ui/glass.py`) ; plus de largeur
  minimale figée à 760 px.

Sur un 1366 × 768 à 125 %, l'espace logique est 1093 × 614, moins le panneau : la fenêtre de
module ne tient pas en hauteur. Sur un 1920 × 1080 à 175 %, 1097 × 617 : même problème. Sous
i3/Sway/Hyprland, la fenêtre est tuilée et la barre d'actions peut être repoussée hors de
l'écran ; les dialogues flottants de 760 px débordent d'un écran 1024 × 600.

Correctif appliqué : `azimut/core/screenfit.py` plafonne les fenêtres de module et Atlas à la
zone utile de l'écran ; `GlassDialog.fit_to_content` dimensionne les boîtes Préférences et
Conseils sur leur contenu affiché, en recalculant la hauteur à la largeur retenue, puis les
plafonne de la même façon.

### 6.5 Packaging et intégration

- **FUSE 2** : l'AppImage en a besoin. Ubuntu 24.04 fournit `libfuse2t64`, Fedora fournit
  `libfuse.so.2` (vérifié ici), mais certaines distributions minimales ne l'ont pas. Le repli
  `--appimage-extract-and-run` est documenté ; un lanceur qui teste FUSE et affiche la marche
  à suivre serait plus clément.
- **Montages `noexec`** (`/tmp`, clés USB) : l'AppImage doit alors être copiée dans le dossier
  personnel ou extraite.
- **SELinux** (Fedora, RHEL) : exécuter depuis `~/Téléchargements` fonctionne ; les contextes
  restrictive sur certains montages réseau peuvent bloquer l'exécution.
- **Flatpak** : absent, alors qu'il réglerait glibc, FUSE et l'intégration des menus. C'est le
  format attendu sur Fedora Silverblue/Kinoite et de plus en plus sur les distributions
  immuables.
- **Snap** : absent ; moins prioritaire si Flatpak est fait.
- **Paquets `.deb`/`.rpm`** : fournis pour Debian/Ubuntu/Mint et Fedora/RHEL 10+/openSUSE ; ils
  installent dans `/opt/azimut` et restent soumis au plancher glibc 2.35 (donc pas RHEL 9).

### 6.6 Protocole de test Linux

1. Ubuntu 24.04 (GNOME Wayland), Fedora 44 KDE (Wayland), Debian 12 XFCE (X11).
2. Installer le `.deb` (Debian/Ubuntu) ou le `.rpm` (Fedora), ou lancer l'AppImage, avec
   `QT_QPA_PLATFORM=wayland`, puis `xcb`, puis sans variable.
3. Vérifier l'icône dans la barre des tâches et le lanceur (app_id `azimut`).
4. Tester un écran 1366 × 768 à 125 % et un 1920 × 1080 à 175 % : toutes les commandes doivent
   rester accessibles.
5. Glisser-déposer depuis Nautilus, Dolphin et Thunar.
6. Vérifier le menu « Choisir des fichiers / un dossier » et les dialogues natifs.
7. Tester RHEL 9 : l'AppImage doit échouer proprement (message compréhensible), pas planter.
8. Tester un Raspberry Pi 5 : vérifier que l'absence de paquet ARM64 est annoncée, pas subie.

---

## 7. Polices et rendu du texte

### Inventaire

Toutes les polices de l'application sont **libres (SIL OFL 1.1), embarquées** dans
`azimut/resources/fonts/` et enregistrées pour le processus seulement
(`QFontDatabase.addApplicationFont`) : rien n'est installé sur le système, aucun droit
administrateur n'est demandé, et aucune famille propriétaire n'est nommée dans le code.
`azimut/ui/fonts.py` est le seul module qui décide des familles ; le manifeste
`azimut/core/font_manifest.py` (stdlib) est partagé par le runtime, les tests, le spec PyInstaller
et `packaging/build.py`. Seul le rapport HTML exporté par Scope garde `system-ui, sans-serif`
(tableau ci-dessous), résolu par le navigateur.

| Police | Rôle | Fichier(s) | Licence | Taille |
|---|---|---|---|---|
| Azimut Brand (Montserrat ExtraBold 9.000 renommée) | Lettrage « Azimut » de l'en-tête | `AzimutBrand-ExtraBold.ttf` | SIL OFL 1.1 (`OFL.txt`) | 445 Kio |
| Azimut Sans (Noto Sans 2.008 renommée : Regular, Medium, SemiBold, Bold) | Police d'interface par défaut (tout le texte Qt) | `AzimutSans-Regular.ttf`, `-Medium.ttf`, `-SemiBold.ttf`, `-Bold.ttf` | SIL OFL 1.1 (`OFL-NotoSans.txt`) | 1 537 Kio |
| Azimut Mono (Noto Sans Mono 2.007 renommée, Regular) | Journaux, diagnostics, aperçus texte et blocs de code | `AzimutMono-Regular.ttf` | SIL OFL 1.1 (`OFL-NotoSansMono.txt`) | 335 Kio |
| Azimut Sans Arabic (Noto Sans Arabic 2.009), Azimut Sans Hebrew (Noto Sans Hebrew 3.000), Azimut Sans Devanagari (Noto Sans Devanagari 2.002) | Repli des écritures absentes de Noto Sans | `AzimutSansArabic-Regular.ttf`, `AzimutSansHebrew-Regular.ttf`, `AzimutSansDevanagari-Regular.ttf` | SIL OFL 1.1 (un `OFL-*.txt` par famille) | 336 Kio |
| Polices CJK du système | Repli pour le chinois, le japonais et le coréen (non embarqués) | aucune | celle du système | 0 |
| `system-ui` | Rapport HTML exporté par Scope | aucune | — | 0 |

Les TTF sont des **dérivés renommés** des fichiers amont : la table `name` change (IDs 1, 2, 3,
4, 6, 16, 17) pour donner des familles uniques « Azimut … ». Pour les quatre Azimut Sans, la
table `STAT` de Noto Sans (prévue pour la police variable) est en plus retirée : DirectWrite sur
Windows en déduisait sinon une famille « Azimut Sans Thin Condensed » et un poids 100 au lieu
des quatre graisses. Les noms typographiques (IDs 16/17) et hérités (IDs 1/2) suffisent à Qt sur
Windows, macOS et Linux. Les glyphes, les métriques, les autres tables OpenType, `fsType = 0`
(incorporation permise) et les versions amont (ID 5) sont inchangés ; les sommes de contrôle et
l'horodatage `head` sont recalculés à l'enregistrement. Sous Windows, `azimut/ui/fonts.py`
demande explicitement `QFont.PreferNoHinting` pour toutes les polices embarquées : les fichiers
amont sont non hintés et Qt 6.12 laisse sinon DirectWrite choisir un rendu asymétrique (ou le
moteur GDI à 100 %), ce qui peut casser les traits des graisses Medium, SemiBold et Bold en
petits points sur les écrans mis à l'échelle. Sans hinting explicite, DirectWrite utilise son
lissage symétrique ; le repli CJK du système suit la même préférence, et Linux (FreeType) et
macOS (CoreText) gardent leur réglage système. Le renommage est autorisé par la SIL OFL 1.1
(aucun copyright amont ne déclare de *Reserved Font Name*) et les fichiers `OFL*.txt` sont
conservés à l'identique. Il garantit que Qt rend toujours le fichier embarqué : une Noto Sans ou
une Montserrat installée sur le système ne peut plus être choisie à la place. Total embarqué :
**≈ 2,6 Mio pour neuf fichiers TTF** (dont ≈ 2,2 Mio de Noto). Les fichiers amont viennent de
`notofonts/noto-fonts` (`unhinted/ttf/…`) et du dépôt Montserrat ; les licences de `google/fonts`
(`ofl/<famille>/OFL.txt`). Vérification du 8 décembre 2026 pour Montserrat (version 9.000, glyphes
dessinés sur macOS 14.8.7 avec Qt 6.12) ; les familles renommées sont vérifiées sur Linux, Windows
(DirectWrite natif) et macOS (CoreText natif) par `QRawFont`, `tests/ui/test_fonts.py`,
`tests/ui/test_fonts_platform.py` et le workflow `fonts-platform` (version rendue lue dans la
table `name`).

```
AzimutBrand-ExtraBold.ttf      6c4f87a6ae8e7feec1d5670ebea4074a799e086a58bc811bd7d1ee2b023b36f4
AzimutSans-Regular.ttf         d45036522d6b0697d438a9792c8c1ddca588362f2be8aaf9fd74fcd1bad8e2a6
AzimutSans-Medium.ttf          f04fa2bc3e7032904ec7822196a9580a9d3dc49e8ec5f9e409dfa098a3cfe829
AzimutSans-SemiBold.ttf        6772abb1d3d717e4e31396db87dab2b4feaf98628d69bf508bbedf68de22f6a9
AzimutSans-Bold.ttf            222e16fd784a87b29779d6efe5d0b8cb6141f31456bb017503818d96a78f0279
AzimutMono-Regular.ttf         cc8497a6003dd5f037e70d4d6fe774db9c7da3f2f635a95540f42189284e21ba
AzimutSansArabic-Regular.ttf   b6d6c91930797d68261c319cf263471b024ee5759701232f6e5d6e41001f05dd
AzimutSansHebrew-Regular.ttf   275a2e3a8f254e3dc1a882f4c045ca6e27bbc7ba9792056ea75e1a085e8252cf
AzimutSansDevanagari-Regular.ttf 231205b2a5b08c6a711cd3c16117c5189126599523919241d2177ea0e6551ac0
OFL.txt                        8b7141c03fa4f8d44e6345d5d4931709290f0f67875e452e95ac1fd3a027802e
OFL-NotoSans.txt               cee9892f9f0cc8fe882c9e9537ee6a89621d86ee7ceaf70b02e2b2b1c25c061a
OFL-NotoSansMono.txt           cee9892f9f0cc8fe882c9e9537ee6a89621d86ee7ceaf70b02e2b2b1c25c061a
OFL-NotoSansArabic.txt         07fc70bfeb985cc1a87a8587d0a0c80bab11c86c9dc3fd95b6f0cb332f983e96
OFL-NotoSansHebrew.txt         9b9fe028b5ba74d231659a1bbaf0ed09b11e759d1ca6a070999e16d151616b47
OFL-NotoSansDevanagari.txt     a216f6f8d85c7228093e0ee5e258d9d377e6671f68acb4db1930b29583d0f331
```

### Couverture réelle

Mesurée sur chaque fichier avec `QRawFont.glyphIndexesForString()` (index 0 = glyphe absent) :

| Police | Couverture |
|---|---|
| Azimut Brand (2 747 glyphes, 1 312 points de code) | Latin de base, français, latin étendu, cyrillique **complets** ; grec : 8 points de code sur 144 (Δ Λ Χ Ω λ μ π χ) ; arabe, hébreu, devanagari, CJK, emoji absents |
| Azimut Sans (3 748 glyphes ; les 4 graisses) | Latin de base, français, latin étendu (tr, pl, cs, ro, hu, vi), grec complet (accents et polytonique), cyrillique (ru, uk) **complets** |
| Azimut Mono (3 787 glyphes) | Même couverture européenne qu'Azimut Sans |
| Azimut Sans Arabic (1 661 glyphes) | Arabe |
| Azimut Sans Hebrew (149 glyphes) | Hébreu |
| Azimut Sans Devanagari (954 glyphes) | Devanagari (hindi) |
| Polices système | CJK (ja, ko, zh_Hans, zh_Hant) et emojis ; les icônes de l'interface sont des SVG, jamais des emojis |

La couverture limitée d'Azimut Brand ne crée pas de « tofu » sur la marque, parce que **le
lettrage reste `Azimut` en ASCII dans les 27 catalogues** (contexte `AtlasWindow` des fichiers
`.ts`). Les entrées `Azimut` traduites (« السمت », « 方位角 », « Αζιμούθιο ») appartiennent au
contexte `ModuleWindow` : c'est le libellé du menu, dessiné avec Azimut Sans ou la police
d'écriture embarquée, où Qt applique son repli par glyphe. Aucune surface de marque n'emploie
le grec, l'arabe, l'hébreu ou le CJK.

### Compatibilité par système

| Système | Moteur de rendu | Comportement | Statut |
|---|---|---|---|
| Windows 10 1809–22H2, 11 x64 et ARM64 émulé | DirectWrite | Familles uniques Azimut Brand / Azimut Sans / Azimut Mono / écritures : Qt rend toujours le fichier embarqué, aucune police système ne peut le remplacer ; `STAT` retirée des Azimut Sans (sinon DirectWrite dérive « Thin Condensed » et le poids 100) ; `fsType = 0` accepté ; CJK servi par les polices système (YaHei, SimSun, Yu Gothic, Malgun Gothic…) | **Vérifié** (workflow `fonts-platform`, Qt 6.12.1 natif/DirectWrite sur `windows-latest` — Windows Server 2025 x64 : 4 graisses 400/500/600/700, versions 2.008/2.007/9.000, replis embarqués et CJK MS UI Gothic/Gulim rendus en pixels ; Windows 10/11 et ARM64 émulé attendus, même moteur DirectWrite) |
| macOS 14.4+ (Apple Silicon, Intel) | CoreText | Enregistrement privé sans droit ; familles uniques ; `STAT` retirée des Azimut Sans ; CJK servi par PingFang / Hiragino / Apple SD Gothic Neo | **Vérifié** (workflow `fonts-platform`, Qt 6.12.1 natif/CoreText sur `macos-15` arm64 : 4 graisses 400/500/600/700, versions 2.008/2.007/9.000, replis embarqués et CJK PingFang SC/Apple SD Gothic Neo rendus en pixels ; glyphes Montserrat aussi vérifiés sur macOS 14.8.7 ; macOS 14.x et Intel attendus, même moteur CoreText) |
| Linux x86_64, glibc ≥ 2.35 | FreeType | Polices embarquées indépendantes de fontconfig ; fontconfig sert à l'énumération et au repli CJK ; Wayland et X11 identiques. Mesuré avec Noto Sans 2.015 système installée : les rendus 400/500/600/700, la chasse fixe et les trois écritures viennent tous des fichiers embarqués (versions 2.008, 2.007, 2.009, 3.000, 2.002 lues dans la table `name` rendue) | **Vérifié** (workflow `fonts-platform` et suites locales : fichiers, glyphes, graisses, versions rendues, rendu pixel et replis ; Qt hors écran ; CJK système non requis sur Linux) |
| Linux ARM64 | FreeType | Mêmes fichiers, aucune dépendance d'architecture | Attendu (aucun paquet ARM64, cf. § 6) |

Les lignes Windows et macOS sont **vérifiées en CI** par le workflow dédié `fonts-platform`
(`.github/workflows/fonts-platform.yml`) sur `windows-latest` (Windows Server 2025 x64, Qt
natif DirectWrite) et `macos-15` (arm64, Qt natif CoreText), avec
`tests/ui/test_fonts_platform.py` : familles, styles, poids et versions embarqués réellement
rendus, rendu pixel de chaque face, replis embarqués arabe/hébreu/devanagari avec leur version,
repli CJK système obligatoire sur Windows et macOS natifs, et repli sur les polices système
quand les fichiers embarqués manquent. Le workflow rejoue aussi ces tests en mode hors écran
sous Windows et macOS (celui de `build.yml` et `tests-branches.yml`) : le repli CJK y est ignoré
quand le plugin n'énumère pas les polices système. Chaque job publie un rapport JSON. La
matrice complète `build.yml` exécute aussi `tests/ui/test_fonts.py` et
`tests/ui/test_fonts_platform.py` sur les trois systèmes.

Points de mise à l'échelle :

- le titre est en pixels, multiplié par le zoom de l'application (`scaled()`) puis par l'écart
  entre la taille de texte du système et le corps de référence (`system_text_scale()`) ; il suit
  donc le zoom et les tailles système supérieures à 13 pt. En dessous, le facteur est plancher à
  1 (`max(1.0, …)`) : le logotype n'est jamais rapetissé sous sa taille de dessin ;
- le reste de l'interface est en points : `ThemeManager.apply()` garde la **taille en points du
  système** (`QGuiApplication.font()`) et remplace la famille par Azimut Sans embarquée ; le zoom
  s'applique ensuite comme avant ;
- la chasse fixe (journaux, diagnostics, aperçus texte) suit la même taille applicative avec
  Azimut Mono embarquée ;
- aucune police n'est installée ni mise en cache sur le système.

### Limites

1. **Une seule graisse pour la marque.** Azimut Brand est ExtraBold (poids 800) : une demande de
   graisse plus légère reçoit la même face. Azimut Sans fournit Regular, Medium, SemiBold et Bold.
2. **Renommage et mises à jour.** Les noms uniques éliminent la collision avec une Noto Sans ou
   une Montserrat système. Pour mettre à jour une police, repartir du TTF amont, réappliquer le
   renommage de la table `name` (IDs 1, 2, 3, 4, 6, 16, 17) et retirer `STAT` des Azimut Sans
   (sinon DirectWrite dérive « Thin Condensed » et le poids 100), puis actualiser l'empreinte et
   la version dans `azimut/core/font_manifest.py` ; les tests échouent si la version rendue ne
   correspond plus. Les noms système « Noto Sans CJK … » restent volontairement dans la pile de
   repli CJK. Le workflow `fonts-platform.yml` rejoue la validation sur Linux, Windows (Qt
   natif/DirectWrite) et macOS (Qt natif/CoreText), avec un rapport JSON par système.
3. **CJK non embarqué.** Le chinois, le japonais et le coréen dépendent des polices du système.
   Windows et macOS en fournissent ; une installation Linux minimale sans Noto CJK affiche des
   carrés vides pour ces langues. Le `.deb` recommande `fonts-noto-cjk` et le `.rpm`
   `google-noto-sans-cjk-fonts` ; les 23 catalogues non CJK (anglais, européens, arabe,
   hébreu et hindi) sont couverts par les polices embarquées.
4. **Poids.** 2,6 Mio pour neuf fichiers TTF ; le CJK complet (≈ 16–30 Mo) est volontairement
   exclu. Les dérivés renommés sont documentés dans `THIRD_PARTY_NOTICES.md`, avec leurs licences.
5. **OFL.** Chaque licence accompagne ses polices dans le wheel (`resources/fonts/*.txt`), dans
   le paquet PyInstaller, donc dans l'AppImage, le `.deb`, le `.rpm` et le DMG. Aucun copyright
   ne déclare de *Reserved Font Name* ; les fichiers `OFL*.txt` restent à l'identique.
6. **Fichier absent ou illisible.** `azimut/ui/fonts.py` journalise un avertissement et se
   replie sur la police du système (interface et chasse fixe) ou « Azimut Brand » (marque, que Qt
   substitue) sans bloquer le démarrage. Le manifeste `azimut/core/font_manifest.py` et sa
   fonction `validate_fonts()` sont partagés par le spec PyInstaller et `packaging/build.py` :
   tous deux refusent un paquet si un TTF manque, est tronqué, n'a pas sa licence OFL, ou si un
   TTF non déclaré est ajouté au dossier.

`tests/ui/test_fonts.py` vérifie les faces réellement rendues (`QRawFont`) et leur version
embarquée lue dans la table `name` (preuve qu'une Noto système ne les remplace pas), les quatre
graisses, la couverture européenne, arabe, hébraïque et devanagari, le repli réel de `QTextLayout`
vers les polices d'écriture embarquées, la chasse fixe, les replis en cas de fichier manquant, la
présence et la validation des licences OFL, l'absence de toute famille propriétaire dans le code,
l'unicité de `azimut/ui/fonts.py` comme gestionnaire des familles, le manifeste partagé et les
garde-fous de `packaging/azimut.spec` et `packaging/build.py`. `tests/ui/test_fonts_platform.py`
vérifie en plus, sur les trois systèmes, le rendu pixel réel de chaque face, les replis
d'écriture embarqués avec leur version, le repli CJK système (obligatoire sous Windows et macOS)
et le repli sur les polices système quand les fichiers embarqués manquent ; il écrit le rapport
JSON de la CI.

---

## 8. Défauts transverses, par priorité

| ID | Priorité | Défaut | Preuve | Correction |
|---|---|---|---|---|
| AZ-C01 | **P0** | macOS minimal annoncé 12.0, réel 14.0/14.4 | `packaging/azimut.spec:180` | Relever à 14.4 et documenter, ou épingler une ancienne PySide6 — **Corrigé : `LSMinimumSystemVersion` = 14.4** |
| AZ-C02 | **P0** | Windows 10 perdu à la prochaine version de Qt | `requirements.txt`, `pyproject.toml` | **Corrigé : `PySide6-Essentials/Addons` ≥ 6.12.1,<6.13 (Python ≥ 3.12) et ≥ 6.11.3,<6.12 (Python < 3.12)** |
| AZ-C03 | P1 | Fenêtre de module 960 × 640 plus grande que l'écran | `azimut/ui/module_window.py:126` | Taille adaptée à `availableGeometry()` — **Corrigé : `azimut/core/screenfit.py`** |
| AZ-C04 | P1 | ARM64 Linux/Windows non détecté | `azimut/core/binaries.py:73` | Lire `platform.machine()` ; tags `linux-arm64`, `windows-arm64` — **Corrigé : tags `windows-arm64` et `linux-arm64` (repli sur les binaires du système)** |
| AZ-C05 | P1 | AppImage exclut RHEL 9 / Debian 11 | CI `ubuntu-22.04` | **Assumé : plancher glibc 2.35 documenté (§6.1) ; `.deb`/`.rpm` fournis** |
| AZ-C06 | ~~P1~~ | Aperçu PDF : QtPdf absent du paquet, rendu assuré par poppler/Ghostscript/ImageMagick | `azimut/ui/widgets.py` (`_render_pdf_external`) | Corrigé ; déclarer un moteur système dans les dépendances du paquet |
| AZ-C07 | P1 | Chemins > 260 caractères sous Windows | `packaging/azimut.spec` (manifeste) | **Corrigé : PyInstaller ≥ 6.6 `longPathAware`, stratégie dans `BUILD.md`, test 320+ caractères (`test_long_paths.py`)** |
| AZ-C08 | P2 | Icônes HiDPI calculées sur l'écran principal seulement | `azimut/ui/icons.py` (`_device_pixel_ratio`) | Facteur de l'écran du widget, ou maximum des écrans — **Corrigé : `_active_screen()`, écran de la fenêtre active, primaire en repli** |
| AZ-C09 | P2 | Taille de police fixe 10 pt, ignore l'échelle système | `azimut/ui/theme.py:20,350` | Partir de `app.font().pointSizeF()` et appliquer le zoom — **Corrigé : `ThemeManager.apply()` mémorise `app.font()` et applique le zoom ; `tests/ui/test_theme.py` le vérifie** |
| AZ-C10 | P2 | NFC/NFD non normalisé dans Takeout/Dedup | `azimut/modules/takeout/engine.py` (`DirIndex`) | Normaliser en NFC toutes les clés de noms — **Corrigé : `name_key()` (NFC + minuscules) dans `DirIndex`** |
| AZ-C11 | P2 | Casse ignorée à tort sous macOS | `azimut/modules/convert/engine.py` (`path_key`) | **Corrigé : `fsutil.fold_path_case()`/`path_key()`, utilisé par Dedup, Convert, Rename, Tags, Takeout ; `tests/core/test_case_cloud.py`** |
| AZ-C12 | P2 | CLI muette dans le paquet Windows | `packaging/azimut.spec` (`console=False`) | **Corrigé (documentation) : `--selftest rapport.json` et `--list` depuis les sources, dans `BUILD.md`** |
| AZ-C13 | P2 | OneDrive « à la demande » hydraté par Dedup | `fsutil.iter_files` | **Corrigé : `fsutil.is_cloud_only()`, `iter_files(skip_cloud_only=True)`, Dedup `cloud_skipped` + WARN ; `tests/dedup/test_cloud.py`** |
| AZ-C14 | P2 | Dialogues de 680–760 px sur petits écrans | `azimut/ui/preferences_dialog.py`, `azimut/launcher/tips_dialog.py` | Taille dérivée du contenu et plafonnée à l'écran — **Corrigé : `GlassDialog.fit_to_content`** |
| AZ-C15 | P3 | Hover d'onglet via `QCursor.pos()` sous Wayland | `azimut/launcher/atlas_window.py:663` | **Corrigé : plus aucun `QCursor.pos()`/`widgetAt()` ; événements locaux + position mémorisée ; `tests/ui/test_wayland_hover.py`** |
| AZ-C16 | P3 | Menu contextuel positionné globalement | `azimut/ui/widgets.py:465` | **Corrigé : menus ancrés au widget (`mapToGlobal` depuis le widget)** |
| AZ-C17 | P3 | Pas de Flatpak/Snap, pas de `.deb`/`.rpm` | packaging | **Partiel : `.deb`/`.rpm` fournis ; pas de Flatpak/Snap (Flatpak noté dans `docs/IDEES.md`)** |
| AZ-C18 | P3 | Menu macOS sans « Préférences… » / « À propos » | absence de `QMenuBar` | **Corrigé : `_build_menu()` crée un `QMenuBar` (À propos, Préférences…, Quitter, rôles macOS) ; exercé par `tests/launcher/test_atlas_smoke.py`** |
| AZ-C19 | P3 | Police de marque : ni garde-fou de construction ni test des glyphes réels et de la licence | `packaging/azimut.spec`, `tests/ui/test_fonts.py` | Garde-fou (police + OFL) et vérification par `QRawFont` — **Corrigé** |

### Ce qui est déjà solide

- Répertoires utilisateur corrects : `%APPDATA%\Azimut`, `~/Library/Application Support/Azimut`,
  XDG (`XDG_CONFIG_HOME`, `XDG_DATA_HOME`) — `azimut/core/paths.py`.
- Aucune écriture à côté de l'exécutable ; écritures atomiques (`atomic_write_text`) ;
  publication sans écrasement (`publish_no_replace`), avec repli pour FAT/exFAT et partages
  réseau.
- Tous les sous-processus sont lancés sans console sous Windows et avec une liste blanche de
  protocoles FFmpeg (`-protocol_whitelist file` + préfixe `file:`).
- Icônes SVG embarquées : aucun « tofu » si la police d'emoji manque, cas fréquent sous
  Fedora/KDE.
- Police de marque embarquée : Azimut Brand, dérivé renommé de Montserrat ExtraBold 9.000
  (OFL 1.1, glyphes et version inchangés), enregistrée pour l'application seule.
- Corbeille optionnelle (`send2trash`), avec repli explicite ; le mode est masqué si le module
  est absent.
- Aucune icône de zone de notification, aucun raccourci global : les deux plus gros pièges
  Wayland sont évités par conception.
- Auto-test `--selftest` déjà branché sur les trois systèmes dans la CI.

---

## 9. Angles morts de la CI

La CI actuelle teste **Ubuntu 22.04, Windows et macOS**, toujours avec
`QT_QPA_PLATFORM=offscreen`. Elle ne teste donc jamais un vrai serveur d'affichage, ni un
environnement de bureau, ni une architecture ARM.

| Manque | Proposition |
|---|---|
| Wayland | Job Ubuntu avec un compositeur sans écran (`weston --backend=headless` ou `sway` avec `WLR_BACKENDS=headless`), puis lancement de l'application avec `QT_QPA_PLATFORM=wayland` et sortie automatique après 3 s |
| Xorg | `xvfb-run` + `QT_QPA_PLATFORM=xcb`, même test de démarrage |
| GNOME / KDE / XFCE | Un job par environnement (conteneurs ou `xvfb` + thème), au minimum un démarrage et un rendu de fenêtre |
| Linux ARM64 | Runner `ubuntu-24.04-arm` : build PyInstaller + `--selftest` |
| Windows 10 | Pas de runner GitHub disponible : VM auto-hébergée ou test manuel obligatoire |
| Écrans HiDPI / petits | Le plugin `offscreen` ne simule qu'un 800 × 800 ; tester la fonction de dimensionnement sans écran |
| Chemins longs | Test unitaire Windows créant un chemin de 300 caractères |
| NFD / casse | Test macOS créant un fichier accentué puis un JSON en forme opposée |
| PDF | Le test doit être soit vert (QtPdf présent), soit explicitement ignoré si le module manque |

Ajouter au `--selftest` quatre mesures rendrait les rapports exploitables :
`QGuiApplication.platformName()`, type de session (`XDG_SESSION_TYPE`), environnement de
bureau (`XDG_CURRENT_DESKTOP`), géométrie et `devicePixelRatio` de chaque écran. Sur Windows et
macOS, ajouter la version exacte du système et le résultat d'un test de chemin long.

---

## 10. Application mobile

### 10.1 Ce que Qt permet aujourd'hui

- **Android** : PySide6 déploie depuis Qt 6.5 (`pyside6-android-deploy`).
- **iOS** : support ajouté dans Qt 6.12 (octobre 2026), via `pyside6-ios-deploy` et un projet
  Xcode généré.

### 10.2 Pourquoi Azimut n'est pas portable en l'état

| Obstacle | Android | iOS |
|---|---|---|
| Pillow, pillow-heif, rawpy (extensions C) | Roues mobiles absentes de PyPI | **Interdites** : aucune roue iOS, et Qt 6.12 ne supporte pas les paquets tiers à extension C |
| FFmpeg / FFprobe | Cross-compilation possible mais lourde | Cross-compilation + règles App Store |
| ExifTool | Dépend de **Perl** : irréaliste sur Android/iOS | idem |
| Accès aux dossiers | Scoped storage, SAF | Bac à sable, sélecteur de documents uniquement |
| Traitements longs | Service de premier plan | Temps d'exécution en arrière-plan très limité |

Autrement dit : les trois quarts de la valeur d'Azimut reposent sur des binaires externes
(FFmpeg, ExifTool, Perl) et sur des bibliothèques natives (libraw, libheif). Ce n'est pas un
portage d'interface, c'est un changement de moteur.

### 10.3 Options réalistes

1. **Application compagne (recommandé pour commencer)** : une app mobile qui pilote Azimut sur
   l'ordinateur (file d'attente, progression, transfert) ou qui sert de simple visionneuse.
   Coût faible, aucune duplication des moteurs, pas de contrainte App Store sur FFmpeg.
2. **Android autonome, périmètre restreint** : Takeout, Rename et Tags reposent sur
   métadonnées et JSON, pas sur FFmpeg. Une UI Kotlin/Compose + Exiv2 (ou ExifTool compilé
   avec un Perl embarqué) couvrirait ces trois modules. Convert et Dedup resteraient au bureau.
3. **Réécriture native complète** : Kotlin/Swift + libraw/libheif/FFmpeg/Exiv2. C'est un
   second produit, avec son propre cycle de test et ses propres binaires.
4. **PySide6 mobile tel quel** : à écarter pour iOS (pas de Pillow) et risqué sur Android
   (pas de roues Pillow/rawpy).

### 10.4 Ce qu'il faut préserver dès maintenant

Les moteurs sont déjà majoritairement sans Qt : `takeout`, `rename`, `dedup`, `scope`,
`convert/engine`, `tags`. Deux exceptions à isoler :

- `azimut/core/workers.py` importe `QThread` et `Signal` : séparer l'exécution de processus
  (`run_process`, `map_parallel`) de la classe Qt permettrait de la réutiliser sur mobile ou
  dans un service.
- `azimut/ui/widgets.py` mélange aperçu et UI : `load_preview` dépend de `QImage`, donc de Qt
  GUI, et ne peut pas tourner dans un service sans interface.

Un contrat JSON (entrée : chemins et options, sortie : événements de progression et rapport)
au-dessus de ces moteurs rendrait possible n'importe quelle interface future — mobile, web ou
ligne de commande — sans réécrire la logique. C'est le seul investissement d'architecture qui
ait un sens aujourd'hui.

---

## 11. Plan d'action

### Avant la prochaine version (P0)

1. ~~Relever `LSMinimumSystemVersion` à `14.4` et l'écrire dans `RELEASING.md`.~~ **Fait (AZ-C01).**
2. ~~Épingler `PySide6>=6.6,<6.13` tant que Windows 10 est supporté ; ajouter une note dans
   `BUILD.md`.~~ **Fait (AZ-C02) : bornes `≥ 6.12.1,<6.13` (≥ 3.12) et `≥ 6.11.3,<6.12` (< 3.12).**
3. Trancher le PDF : ajouter QtPdf (roue complète ou `PySide6-Addons`) ou retirer l'aperçu PDF
   de l'interface et marquer le test `skipif` quand QtPdf manque. *(Rendu externe corrigé,
   AZ-C06.)*

### Court terme (P1)

4. ~~Dimensionner les fenêtres et dialogues selon `availableGeometry()`.~~ **Fait (AZ-C03, AZ-C14).**
5. ~~Corriger `platform_tag()` (ARM64 Linux/Windows) et décider du support ARM64.~~
   **Fait (AZ-C04) : tags `windows-arm64`/`linux-arm64` ; paquets natifs Windows ARM64 ajoutés en 0.6.0 ; Linux ARM64 sans paquet.**
6. ~~Décider du plancher Linux : build `manylinux_2_34` ou Flatpak.~~ **Décidé (AZ-C05) :
   plancher glibc 2.35 assumé, `.deb`/`.rpm` fournis, Flatpak en idée.**
7. ~~Vérifier et tester les chemins longs Windows.~~ **Fait (AZ-C07).**
8. Ajouter les jobs CI Wayland, X11 et ARM64. **Windows ARM64 fait en 0.6.0 (tests `windows-11-arm` + paquets natifs) ; Wayland, X11 et Linux ARM64 restent à faire.**

### Moyen terme (P2)

9. ~~Facteur HiDPI par écran.~~ **Fait (AZ-C08).**
10. ~~Normalisation NFC et casse macOS dans Takeout/Dedup.~~ **Fait (AZ-C10, AZ-C11).**
11. ~~CLI Windows et documentation OneDrive.~~ **Fait (AZ-C12, AZ-C13).**
12. ~~Ajustement des largeurs minimales des dialogues.~~ **Fait (AZ-C14).**

### Plus tard (P3)

14. ~~Flatpak, puis éventuellement `.deb`/`.rpm`.~~ **Partiel (AZ-C17) : `.deb`/`.rpm` fournis ;
    Flatpak non fait (`docs/IDEES.md`).**
15. ~~Menu macOS natif.~~ **Fait (AZ-C18).**
16. Signature Windows / notarisation Apple si le budget le permet. *Ouvert.*
17. Application compagne mobile. *Idée.*

---

## Annexe A — Commandes de diagnostic

```bash
# Plateforme Qt réellement utilisée
python -c "from PySide6.QtWidgets import QApplication; import sys; a=QApplication(sys.argv); \
from PySide6.QtGui import QGuiApplication; print(QGuiApplication.platformName())"

# Forcer Wayland / Xorg
QT_QPA_PLATFORM=wayland python main.py
QT_QPA_PLATFORM=xcb     python main.py

# Vérifier les plugins disponibles
python -c "import PySide6, pathlib; p=pathlib.Path(PySide6.__file__).parent/'Qt'/'plugins'/'platforms'; \
print([x.name for x in p.glob('*')])"

# glibc et FUSE
ldd --version | head -1
ls /usr/lib*/libfuse.so.2 2>/dev/null || echo "FUSE 2 absent"

# Session et bureau
echo "$XDG_SESSION_TYPE / $XDG_CURRENT_DESKTOP"

# Écrans et échelle
python - <<'PY'
from PySide6.QtWidgets import QApplication
from PySide6.QtGui import QGuiApplication
import sys
a = QApplication(sys.argv)
for s in QGuiApplication.screens():
    print(s.name(), s.geometry().size(), s.availableGeometry().size(), s.devicePixelRatio())
PY
```

## Annexe B — Checklist manuelle minimale par plateforme

| # | Vérification | Windows | macOS | Linux |
|---|---|---|---|---|
| 1 | Démarrage d'Azimut et des six modules | ☐ | ☐ | ☐ |
| 2 | Fenêtre à la taille minimale, petit écran | ☐ | ☐ | ☐ |
| 3 | Binaires détectés « embarqué » (FFmpeg, FFprobe, ExifTool) | ☐ | ☐ | ☐ |
| 4 | Takeout sur une arborescence profonde | ☐ | ☐ | ☐ |
| 5 | Rename avec accents et casse | ☐ | ☐ | ☐ |
| 6 | Dedup, mode corbeille | ☐ | ☐ | ☐ |
| 7 | Convert H.264 + HEIC + AVIF | ☐ | ☐ | ☐ |
| 8 | Aperçu image, vidéo, PDF, RAW | ☐ | ☐ | ☐ |
| 9 | Glisser-déposer depuis le gestionnaire de fichiers | ☐ | ☐ | ☐ |
| 10 | Thème clair/sombre et zoom 80–160 % | ☐ | ☐ | ☐ |
| 11 | Deuxième écran à une autre échelle | ☐ | ☐ | ☐ |
| 12 | Fermeture pendant un traitement (confirmation) | ☐ | ☐ | ☐ |
| 13 | Aucune écriture à côté de l'exécutable | ☐ | ☐ | ☐ |
| 14 | `--selftest` vert sur le paquet installé | ☐ | ☐ | ☐ |
| 15 | Logotype net et textes de l'interface dans la langue choisie (arabe, chinois, grec) sans carré vide | ☐ | ☐ | ☐ |
