# Publier Azimut (GitHub Actions)

Une release se fabrique toute seule : on pousse un tag `vX.Y.Z`, GitHub compile sur Linux, Windows (x64 et ARM64) et macOS,
teste chaque paquet, puis joint les fichiers à la page « Releases ». Tout est gratuit (voir « Coût » plus bas).

| Plateforme | Fichier produit | Contenu |
|---|---|---|
| Linux — Debian, Ubuntu, Mint | `Azimut-X.Y.Z-linux-x86_64.deb` | application + Qt + FFmpeg + ExifTool + Perl portable, installée dans `/opt/azimut` avec entrée de menu |
| Linux — Fedora, RHEL 10+, openSUSE | `Azimut-X.Y.Z-linux-x86_64.rpm` | idem, au format RPM |
| Linux — portable (Arch, Gentoo…) | `Azimut-X.Y.Z-linux-x86_64.tar.gz` | idem, à extraire et lancer sans installation |
| Linux — toutes distributions | `Azimut-X.Y.Z-linux-x86_64.AppImage` | idem, exécutable unique sans installation |
| Windows (x64) | `Azimut-X.Y.Z-windows-x64-setup.exe` (installeur) et `…-windows-x64-portable.zip` | application + Qt + FFmpeg + ExifTool |
| Windows 11 ARM64 | `Azimut-X.Y.Z-windows-arm64-setup.exe` (installeur) et `…-windows-arm64-portable.zip` | application + Qt + FFmpeg/FFprobe natifs ARM64 ; ExifTool (Perl x64) émulé ; optionnel pour l'instant |
| macOS | `Azimut-X.Y.Z-macos-arm64.dmg` (Apple Silicon) et `…-macos-x64.dmg` (Intel) | application + Qt + FFmpeg + ExifTool + Perl portable |

**Systèmes minimaux** : macOS 14.4 (Sonoma) ou plus récent (limite de Qt 6.12, déclarée dans `LSMinimumSystemVersion`), Windows 10 1809 ou plus récent (x64), Windows 11 ARM64 (paquets natifs ARM64, optionnels pour l'instant ; le paquet x64 reste utilisable par émulation), Linux x86_64 avec glibc ≥ 2.35. Linux ARM64 : pas de paquet ; l'application détecte l'architecture et utilise alors FFmpeg et ExifTool du système.

L'utilisateur final n'a **rien** à installer : FFmpeg, FFprobe, ExifTool (et le Perl dont ExifTool a besoin sous
Linux/macOS), HEIC, AVIF et la corbeille système sont dans le paquet.

## Mise en place (une seule fois)

Tous les fichiers nécessaires (workflow `.github/workflows/build.yml`, `packaging/`, `azimut/core/updates/`,
`requirements-build.txt`, tests associés) sont déjà dans le dépôt, et `.gitignore` ignore déjà `release/`,
`selftest*.json` et `.secrets/`. Rien à recopier.

1. **Dépôt public** recommandé : les minutes GitHub Actions y sont illimitées (voir « Coût »).
   Le workflow demande lui-même le droit d'écrire la release, mais la clé de signature est un
   secret : voir l'étape suivante.

2. **Clé de signature des mises à jour** (une seule fois) :

   ```bash
   python packaging/update_signing_key.py
   ```

   Le script écrit `.secrets/update-signing.key` en 0600, ignoré par Git, et affiche
   `key_id` / `public_key` à recopier dans `azimut/core/updates/keys.py`. **Sauvegardez la clé
   privée hors du dépôt et hors de la machine de build** (gestionnaire de secrets ou support
   chiffré) : sans elle, plus aucune release ne peut être signée ; les versions installées
   refuseront un manifeste signé par une autre clé. **Rotation de clé en deux temps** :
   1. ajoutez la nouvelle clé publique dans `keys.py` et publiez une version intermédiaire
      (les clients déjà installés ne connaissent encore que l'ancienne clé) ;
   2. créez le secret d'environnement `AZIMUT_UPDATE_PREVIOUS_SIGNING_KEY` avec l'ancienne
      clé, remplacez `AZIMUT_UPDATE_SIGNING_KEY` par la nouvelle, puis alignez `--key-id`
      dans `build.yml`. Le manifeste garde les champs historiques `key_id`/`signature` à la
      racine (lus par les clients ≤ 0.3.3, qui ignorent les champs inconnus) et ajoute la
      nouvelle signature dans `signatures` (4 au total) : les anciens clients valident
      l'ancienne clé, les nouveaux la nouvelle ;
   3. politique de retrait : **hors compromission**, gardez l'ancienne clé publique dans
      `keys.py` et la double signature tant que des versions antérieures restent proposées
      au retour arrière (sinon elles deviennent invérifiables et un client resté sur
      l'ancienne version ne peut plus se mettre à jour seul). **En cas de compromission**,
      retirez l'ancien secret et l'ancienne clé, puis fixez `MIN_ROLLBACK_VERSION` dans
      `keys.py` à la version de rotation : les versions antérieures ne sont plus listées
      ni proposées au retour arrière.

   Dans GitHub : *Settings → Environments → New environment* → `release`, ajoutez une règle
   d'approbation manuelle et, dans *Deployment branches and tags*, n'autorisez que la branche
   `main` et les tags `v*` (sinon un workflow d'une autre branche pourrait demander le secret).
   Puis *Environment secrets → New secret*, nom
   **`AZIMUT_UPDATE_SIGNING_KEY`**, valeur = la ligne base64 du fichier (sans le commentaire
   `#`). Ajoutez aussi la variable d'environnement **`AZIMUT_RELEASE_GATE=1`** : c'est un
   rappel de configuration, pas une preuve d'approbation (une variable de dépôt la satisferait
   aussi). La barrière réelle est la règle de **reviewers obligatoires** de l'environnement.
   Sur ce dépôt, les releases immuables sont **activées** (Settings → Releases → « Enable
   release immutability ») : les fichiers d'une release publiée ne peuvent plus être remplacés
   ni supprimés un par un, et son tag ne peut plus être déplacé. L'option ne s'applique qu'aux
   releases publiées **après** son activation ; la 0.2.3 déjà publiée reste modifiable. La
   protection des tags `v*` est **active** : un ruleset « Tags de version (v*) » réserve la
   création, le déplacement et la suppression de ces tags à l'administration du dépôt.
   GitHub crée automatiquement un environnement référencé s'il n'existe pas, sans
   aucune règle : configurez donc `release` **avant** la première release. Supprimez le secret
   de dépôt du même nom après l'avoir déplacé : un secret de dépôt resterait lisible par tous
   les jobs. La CI échoue volontairement si le secret manque : elle ne publie jamais un
   manifeste non signé. Le workflow vérifie aussi que l'identifiant de la clé est bien
   `dd676563a2dbf3d3` (la clé historique des releases dans `keys.py`).

   Le job `release` déclare cet environnement et ne reçoit la clé que dans l'étape de signature,
   après l'installation des dépendances et la génération du manifeste ; les scripts de release
   sont lus depuis la branche par défaut, pas depuis le tag. Protégez malgré tout les tags (`v*`) :
   les releases immuables empêchent déjà qu'un asset publié soit remplacé. Le job `release`
   vérifie en outre que le commit du tag est un ancêtre de `main` et refuse la publication sinon.

   **Catalogue de fraîcheur** : le client exige un catalogue signé de moins de 24 h ; comme
   les releases sont immuables, le job `release` pousse immédiatement le catalogue signé
   sur la branche `update-catalog-data` (script `packaging/publish_update_catalog.py`),
   puis le workflow planifié `refresh-update-catalog` le re-signe toutes les douze heures à
   partir du dernier `update.json` publié et met à jour la même branche, servie par
   `raw.githubusercontent.com`. Créez un second environnement `release-catalog` (sans
   approbation manuelle, restreint à `main`) avec son secret `AZIMUT_UPDATE_SIGNING_KEY` :
   il contient la clé désignée par `CATALOG_SIGNING_KEY_ID` dans `keys.py` (avec, pendant
   une rotation, le secret précédent optionnel). Cette clé peut différer de la clé
   historique des releases ; les deux figurent dans `PUBLIC_KEYS`, donc les clients
   acceptent indifféremment une signature de l'une ou de l'autre. Sans ce dispositif, les
   nouveaux clients refusent la vérification (`catalog_missing`, `catalog_stale` ou
   `catalog_manifest_mismatch` après une release).

3. **Essai à blanc** : onglet *Actions* → *build* → *Run workflow*. Vous obtenez les paquets dans les
   *Artifacts* de l'exécution (conservés 14 jours), sans rien publier. Faites-le avant la première vraie release.

## Publier une version

1. Mettez à jour `__version__` dans `azimut/__init__.py` (ex. `"0.4.1"`) et committez.
2. Créez le tag **identique, préfixé de `v`** et poussez-le :

   ```bash
   git tag v0.4.1
   git push origin v0.4.1
   ```

   Le tag `v*` est protégé : seul un administrateur du dépôt peut le créer, le déplacer ou
   le supprimer. Un collaborateur avec un rôle inférieur doit passer par un administrateur.

   Le build du tag vérifie aussi que chaque chaîne du code est présente et que l'anglais
   (repli) est complet (`python tools/update_translations.py --missing --fallback`) : sinon
   la CI s'arrête avant les paquets.

   **Ne publiez pas la release depuis l'interface GitHub** (*Releases* → *Draft a new release*
   → *Publish*) : le workflow la trouverait déjà publiée, refuserait d'y toucher et la release
   resterait vide. Poussez uniquement le tag ; le workflow crée, remplit et publie la release.

3. **Approuvez le déploiement** : le job `release` déclare l'environnement protégé
   `release`, GitHub le met donc en attente. Ouvrez l'exécution, cliquez sur
   *Review deployments*, cochez `release`, puis *Approve and deploy*. Sans cette
   approbation, le job reste bloqué et finit par expirer (30 jours).

4. Patientez environ 20 à 40 minutes. Les fichiers, `update.json`, `update.json.sig` et
   `SHA256SUMS.txt` apparaissent sur la page de la release. Le workflow crée d'abord un
   **brouillon**, y dépose les paquets et les sommes, puis la signature, puis le manifeste, et
   ne publie qu'à la fin : un client qui interroge `latest` ne peut jamais voir `update.json`
   sans sa signature.

Le workflow refuse de publier si le tag ne correspond pas à `__version__` (message explicite dans les logs).
Un tag contenant un tiret (`v1.0.0-rc1`) crée une « pré-release ».

## Compléter les manifestes des anciennes releases

Les releases **0.1.0, 0.2.0 et 0.2.1** ont été publiées avant le manifeste signé : elles n'ont
ni `update.json` ni `update.json.sig`. Le workflow manuel **`backfill-update-manifests`**
(onglet *Actions*) ajoute uniquement ces deux fichiers internes aux releases publiées qui en
manquent. Il ne modifie aucun paquet, aucune somme de contrôle et aucune note de version.

Chaque manifeste est construit avec la taille et l'empreinte SHA-256 déjà publiées (API GitHub
et `SHA256SUMS.txt`, qui doivent concorder), signé par la clé de release, puis relu par
`parse_manifest` avant tout téléversement. La signature est publiée avant le manifeste.

Par défaut le workflow ne publie rien : il vérifie et prépare. Pour publier, lancez-le depuis
`main` avec l'option `publish` cochée ; l'environnement protégé `release` demande l'approbation
et fournit `AZIMUT_UPDATE_SIGNING_KEY`. La préparation et la signature se font dans un job qui
n'a aucun droit d'écriture ; un second job, sans clé de signature, téléverse ensuite la
signature puis le manifeste. En local, la préparation à blanc s'utilise ainsi :

```bash
python packaging/backfill_update_manifests.py --output-dir build/manifests v0.1.0 v0.2.0 v0.2.1
```

Une release marquée immuable ne peut pas recevoir de nouveaux fichiers : le script s'arrête
avec une erreur explicite. Les releases 0.2.2 et suivantes possèdent déjà leur manifeste.

Ce complément ne modifie pas le code des binaires déjà publiés. Il permet à la **0.5.0** de
proposer ces versions dans « Choisir une ancienne version… », avec le paquet adapté au type
d'installation quand il existe pour cette release (par exemple, la 0.1.0 ne publie ni `.deb`,
ni `.rpm`, ni `.tar.gz`). Pour l'installation automatique et le sélecteur d'anciennes
versions dans une application déjà installée, voir la section suivante.

## Migration depuis les versions ≤ 0.2.1

Les versions publiées **0.2.1 et antérieures** ne contiennent pas le vérificateur de mises à
jour (`azimut/core/updates/`) : leurs binaires déjà publiés ne peuvent pas recevoir cette
fonctionnalité après coup. Elles ne reçoivent aucune notification et ne peuvent pas se mettre
à jour seules ; ajouter un `update.json` à l'une de ces releases ne change pas leur code,
puisque leur binaire ne le lit pas. Ce manifeste sert uniquement à la 0.5.0 pour proposer ces
anciennes versions en retour arrière.

Une **réinstallation manuelle unique** est donc nécessaire : téléchargez l'installeur ou le
paquet de la **0.2.2** (ou d'une version ultérieure) depuis la page *Releases*, puis installez-le
par-dessus l'ancienne version, ou remplacez l'application ou le paquet, selon votre
plateforme. **La 0.2.2 est la première version capable de se mettre à jour elle-même**, via le
notifieur : à partir de là, celui-ci signale les versions suivantes, télécharge le fichier
vérifié (signature Ed25519 et SHA-256) puis ouvre l'installeur, le DMG, le paquet ou le dossier
selon la plateforme.

| Version | Vérificateur intégré | Mise à jour vers la version suivante |
|---|---|---|
| ≤ 0.2.1 | non | réinstallation manuelle unique |
| 0.2.2 – 0.3.0 | oui, sans repli vers les certificats système | peut afficher « Le serveur de mises à jour est injoignable » (constaté sur macOS et sur l'AppImage Linux) : réinstallation manuelle unique |
| 0.3.3 – 0.3.4 | oui | téléchargement vérifié puis ouverture seulement : dossier (AppImage/TAR, portable Windows), centre de logiciels (`.deb`/`.rpm`), DMG (macOS), installeur Inno (Windows) ; un lancement manuel de la 0.5.0 suffit ensuite |
| 0.4.x | oui | « Installer et redémarrer » pour AppImage, TAR, DMG et portable ; `.deb`/`.rpm` ouverts dans le centre de logiciels ; installeur Windows ouvert |
| ≥ 0.5.0 | oui | installation automatique aussi pour `.deb`/`.rpm` (gestionnaire de paquets et polkit) ; installeur Windows ouvert |

> Les releases **0.3.3 et 0.3.4 sont immuables** sur GitHub : leurs fichiers ne peuvent plus
> être remplacés. Leur code ne contient pas l'installation automatique, arrivée avec la
> **0.4.0** : on ne peut pas leur ajouter « Installer et redémarrer » après coup.

> Les **0.3.1** et **0.3.2** n'ont jamais été publiées : l'attestation SLSA Intel a échoué, puis
> l'archive FFmpeg « latest » a changé avant la publication ; la **0.3.3** les remplace.

> **macOS : 0.2.2 et 0.3.0 affichent « Le serveur de mises à jour est injoignable ».**
> Le paquet ne trouve aucun certificat : l'OpenSSL embarqué a été compilé avec un chemin qui
> n'existe pas sur macOS, donc `create_default_context()` ne charge aucune autorité. Le réseau
> et le serveur fonctionnent. Depuis la **0.3.3**, `_ssl_context()` charge `/etc/ssl/cert.pem`
> quand le magasin par défaut est vide. Installez **une fois** le DMG de la **0.3.3** depuis
> la page *Releases* : elle charge automatiquement `/etc/ssl/cert.pem`. Pour débloquer une
> 0.2.2 ou une 0.3.0 sans réinstallation, lancez-la depuis le Terminal avec
> `SSL_CERT_FILE=/etc/ssl/cert.pem /Applications/Azimut.app/Contents/MacOS/Azimut`.

## Ce que voit l'utilisateur à la première ouverture

Les applications ne sont pas signées par un certificat payant (c'est ce qui permet le « 100 % gratuit »).
Elles fonctionnent, mais le système demande une confirmation :

- **Windows** : SmartScreen affiche « Windows a protégé votre ordinateur » → *Informations complémentaires* → *Exécuter quand même*.
- **macOS** : le message dit que l'app ne peut pas être vérifiée. Ouvrez *Réglages Système → Confidentialité et sécurité*,
  descendez jusqu'à « Azimut a été bloqué » → *Ouvrir quand même*. Alternative en terminal :
  `xattr -dr com.apple.quarantine /Applications/Azimut.app`.
- **Linux** :
  - Debian/Ubuntu/Mint : `sudo apt install ./Azimut-*.deb` ;
  - Fedora/RHEL 10+/openSUSE : `sudo dnf install ./Azimut-*.rpm` ;
  - Arch/Gentoo ou autre : extraire `Azimut-*.tar.gz` et lancer `./Azimut/Azimut` (ou suivre `LISEZMOI.txt`) ;
  - AppImage : `chmod +x Azimut-*.AppImage`, puis double-clic. Si rien ne se passe, installer FUSE
    (`sudo apt install libfuse2` ; paquet `libfuse2t64` sur Ubuntu 24.04) ou lancer
    `./Azimut-*.AppImage --appimage-extract-and-run`.

  Prérequis commun : glibc ≥ 2.35 (Ubuntu 22.04+, Debian 12+, Fedora 36+). Les paquets `.deb`,
  `.rpm` et `.tar.gz` n'ont pas besoin de FUSE.

Supprimer ces avertissements suppose un certificat Windows (≈ 100–300 €/an ou service de signature) et un compte
Apple Developer (99 $/an, signature + notarisation) : ce n'est pas gratuit, donc hors de ce dispositif.

## Ce que fait le workflow

1. **test** : `pytest` sous Ubuntu (Python 3.11 et 3.12), Windows x64, Windows 11 ARM64 et macOS (Python 3.12).
2. **lint** : `ruff check` sur `main.py`, `azimut`, `tests`, `tools` et `packaging` ; il est
   bloquant pour `package`.
3. **audit** : `pip-audit` sur les dépendances distribuées ; il est bloquant pour `package`. Tant que
   Pillow 13.0.0 n'a pas de version corrigée pour CVE-2026-137940 (`ImageMath`, inutilisé par
   Azimut, risque R-02 dans `docs/AUDIT/SECURITE.md`), la CI passe `--ignore-vuln CVE-2026-137940` ;
   retirez cette exception et relevez le plancher dès la sortie de Pillow 13.1.
4. **package** (en parallèle pour chaque plateforme) :
   télécharge les binaires (`fetch_binaries.py`, qui exige `packaging/binaries.lock.json` et vérifie chaque
   empreinte) → construit avec PyInstaller (`build.py`, qui échoue si les
   binaires manquent) → lance `Azimut --selftest` sur le paquet → fabrique AppImage, `.deb`, `.rpm`,
   `.tar.gz` / installeur / DMG → **retest du livrable final** (AppImage exécutée, `.deb` installé via
   `apt`, `.rpm` installé via `rpm`, archive extraite, installeur installé en silencieux puis lancé,
   DMG monté puis lancé).
   `check_selftest.py` exige que FFmpeg, FFprobe et ExifTool viennent du paquet et s'exécutent, et que HEIC,
   AVIF et la corbeille soient présents. Un paquet incomplet fait échouer le job : il n'est jamais publié.
5. **release** (tags `v*` seulement) : réunit les fichiers, génère `update.json` et le
   catalogue de fraîcheur, les signe avec `AZIMUT_UPDATE_SIGNING_KEY` (étape isolée,
   environnement protégé et restreint à `main` et aux tags `v*`, déploiement à approuver
   dans GitHub), calcule `SHA256SUMS.txt`, crée un brouillon, y dépose les paquets puis
   les signatures puis les fichiers JSON, publie, met à jour la branche
   `update-catalog-data` et vérifie que le flux Atom public reste sous la limite des
   anciens clients (512 Kio). Un contrôle préalable estime le flux avant de rendre la
   release publique. Le workflow planifié `refresh-update-catalog` re-signe ensuite le
   catalogue toutes les douze heures sur la même branche.
   Sans secret, le job échoue avant toute publication ; l'outil de signature est épinglé à
   `cryptography==51.0.1`, installé avec `--require-hashes` depuis
   `packaging/requirements-signing.txt` (cryptography, cffi et pycparser).

Si un build de release échoue après avoir créé le brouillon, relancez le workflow du même tag :
le brouillon existant est supprimé et recréé proprement. Une release **déjà publiée** n'est
jamais modifiée par ce workflow : pour corriger une release publique, incrémentez la version
(le manifeste et les assets publiés ne doivent pas être remplacés sous les clients).

La version Intel de macOS et les paquets Windows ARM64 sont marqués « optionnels » : si leur
construction ou leur test échoue, la release peut partir sans eux (Apple a abandonné Intel et GitHub
retirera ses runners Intel en 2027 ; Windows ARM64 démarre et deviendra obligatoire une fois son job
stable) ; vérifiez la liste des artefacts avant d'approuver. En revanche, une **panne de l'attestation
SLSA** ne supprime plus un paquet : l'upload est conservé dès que le test du paquet a réussi, et le
paquet est alors publié sans attestation. `SHA256SUMS.txt` et la signature du manifeste restent la
référence d'intégrité. Pour supprimer Intel, effacez sa ligne dans la matrice de `build.yml`.

Les paquets Windows ARM64 (`windows-arm64-installer`, `windows-arm64-portable`) sont optionnels
dans `packaging/make_update_manifest.py` tant que leur job n'est pas déclaré stable : une release
sans eux reste valide. Un binaire ARM64 natif demande ces clés ; le paquet x64 (y compris émulé sur
ARM64) continue de demander `windows-x64-installer` / `windows-x64-portable`. Le choix repose sur
l'architecture du **processus** (`azimut/core/arch.py` : `sysconfig.get_platform()`, puis
`PROCESSOR_ARCHITECTURE`), jamais sur `platform.machine()` qui interroge WMI et renvoie l'hôte
ARM64 même dans un processus x64 émulé.

## Réglages

| Besoin | Où |
|---|---|
| Changer de version de FFmpeg (`master` = plus récent) | `python packaging/fetch_binaries.py --update-lock --ffmpeg-branch master`, relire le diff, committer le verrou |
| Forcer une version d'ExifTool | `python packaging/fetch_binaries.py --update-lock --exiftool-version 13.59`, relire le diff, committer le verrou |
| Votre vrai logo | committez `azimut/resources/azimut.png` (1024×1024, fond transparent) : `packaging/azimut.png`, l'`.ico` Windows (15 crans cibles, 16 → 256 px), l'`.icns` macOS (10 emplacements : 16 et 32 px en ARGB, 128 → 1024 px et crans 2× en PNG, marge du gabarit Apple) et les 13 PNG hicolor Linux (16 → 512 px) en sont déduits. `build.py` les régénère à chaque build. Un `azimut/resources/azimut.svg` éventuel part en plus dans `hicolor/scalable`. Sans logo, une boussole de substitution est dessinée. |
| Nom de l'éditeur dans l'installeur | `AppPublisher` dans `packaging/azimut.iss` |
| Clé de signature des mises à jour | Clés publiques dans `azimut/core/updates/keys.py`. Releases : secret d'environnement GitHub `release` `AZIMUT_UPDATE_SIGNING_KEY` (et `AZIMUT_UPDATE_PREVIOUS_SIGNING_KEY` pendant une rotation). Catalogue de fraîcheur : secret d'environnement `release-catalog` `AZIMUT_UPDATE_SIGNING_KEY`, clé `CATALOG_SIGNING_KEY_ID` (`.secrets/update-signing.key` en local). Sauvegardez chaque clé privée hors du dépôt |
| Version client minimale | variable de dépôt GitHub `AZIMUT_MIN_CLIENT` (ex. `0.3.3`) : le workflow la passe à `--min-client` ; les clients plus anciens reçoivent une demande de mise à jour manuelle. La CI refuse une valeur supérieure à la version publiée |
| Protéger les tags de version | déjà actif : *Settings → Rules → Rulesets*, « Tags de version (v*) » couvre `refs/tags/v*` ; seule l'administration du dépôt peut créer, déplacer ou supprimer un tel tag |
| Vérifier un manifeste local | voir « Vérifier un manifeste local » ci-dessous |

**Vérifier un manifeste local.** `python main.py --check-updates` interroge **toujours** le
manifeste public `https://github.com/Baptousensible/Azimut/releases/latest/download/update.json` :
il ne lit pas un fichier local. Si la dernière release **stable** ne contient pas encore
`update.json` (brouillon ou pré-release), il renvoie `HTTP 404`, ce qui est normal. Pour vérifier un manifeste déjà signé, sans réseau ni modification de la signature :

```bash
python - <<'PY'
from pathlib import Path
from azimut.core.updates.manifest import parse_manifest

manifest = Path("release/update.json").read_bytes()
signature = Path("release/update.json.sig").read_bytes()
print("Manifeste valide :", parse_manifest(manifest, signature).version_text)
PY
```

`parse_manifest` vérifie la signature Ed25519 avec la clé publique de `azimut/core/updates/keys.py`,
puis valide tous les champs (version, tag, dates, assets).

Pour signer un manifeste local, utilisez `--output build/update.json.sig` : sans cela, le script
écrase `release/update.json.sig` et vous ne vérifieriez plus la signature produite par la CI.

`AZIMUT_FFMPEG_BRANCH` et `AZIMUT_EXIFTOOL_VERSION` restent lues par le script, mais **seulement** avec
`--update-lock` : le mode utilisé par la CI s'appuie sur `packaging/binaries.lock.json`. Une variable qui
contredit le verrou fait échouer le job (code 2). Un changement de version amont se fait donc en trois temps :
régénérer le verrou, en relire le diff, le committer — puis pousser le tag.

Essai local (sur la plateforme visée). La CI installe les versions exactes et vérifiées par
empreinte de `requirements-build.lock.txt` (Python 3.12) ; pour reproduire ce verrou :

```bash
pip install --require-hashes --only-binary=:all: -r requirements-build.lock.txt
```

Installation non verrouillée (développement) :

```bash
pip install -r requirements-build.txt
python packaging/fetch_binaries.py && python packaging/make_icons.py
AZIMUT_REQUIRE_BINARIES=1 python packaging/build.py
dist/Azimut/Azimut --selftest rapport.json && python packaging/check_selftest.py rapport.json
```

## Licences à respecter

- **Azimut** est distribué sous **GPL-3.0-or-later** : le texte intégral est dans `LICENSE`, joint au dépôt,
  aux roues Python et à chaque paquet (`.deb`, `.rpm`, archive portable, AppImage, DMG, installeur Windows,
  dossier PyInstaller).
- Les builds FFmpeg embarqués sont de variante **GPL** (indispensable : x264 pour H.264, plus AV1, MP3, Opus, WebP).
  Azimut les lance comme programmes séparés, mais redistribuer ces binaires impose de pouvoir fournir leurs
  sources : `bin/<plateforme>/BINARIES-SOURCES.txt`, joint au paquet, indique l'origine exacte (URL + empreinte).
- PySide6 / Qt : LGPL v3. ExifTool et Perl : licence Perl / Artistic.
- Icônes : Papicons (MIT) et lucide-animated (MIT), Solar (CC BY 4.0, attribution obligatoire) et
  Vadivam (MIT). Les textes sont livrés dans `azimut/resources/icons_animated/`,
  `azimut/resources/icons_solar/` (avec l'attribution dans son `README.md`) et
  `azimut/resources/icons_vadivam/` ; les paquets PyInstaller contiennent aussi `LICENSE` et
  `THIRD_PARTY_NOTICES.md` à leur racine (ou dans `Contents/Resources` du bundle macOS).
- `THIRD_PARTY_NOTICES.md`, finalisé, récapitule tous les composants tiers (FFmpeg GPL, PySide6 LGPL, polices
  OFL, icônes MIT et CC BY 4.0) ; `packaging/build.py` et les scripts de paquet refusent un paquet sans
  `LICENSE` ni notice.

(Je ne suis pas juriste : en cas de doute pour une diffusion large ou commerciale, faites valider ce point.)

## Coût

- **Dépôt public** : gratuit, minutes illimitées.
- **Dépôt privé** (offre gratuite : 2 000 min/mois) : les minutes macOS comptent ×10 et Windows ×2. Une release
  complète consomme plusieurs centaines de minutes facturables : privilégiez un dépôt public pour les builds, ou
  supprimez la ligne macOS Intel.

## Traductions des nouvelles chaînes

Les chaînes ajoutées depuis la dernière campagne sont dans les 27 catalogues. Le catalogue
anglais (repli) doit être complet (`python tools/update_translations.py --missing --fallback`,
exigé par la CI) ; `--strict` exige en plus les 100 % partout (`--missing --strict`).
La liste par langue est dans `docs/traductions/` (régénérée par
`python tools/update_translations.py --lists`). Traduisez dans Qt Linguist ou directement
dans le `.ts`, puis recompilez avec `python tools/update_translations.py --release`. Les
catalogues concurrents ne doivent pas être écrasés par un `lupdate` global.

Un tag `v*` lance `python tools/update_translations.py --missing --fallback` avant les
paquets : une chaîne absente ou une entrée anglaise sans traduction bloque la release.
Les autres langues peuvent rester partielles (elles affichent l'anglais) ;
`--missing --strict` exige les 100 % partout et sert quand toutes les langues sont prêtes.
Le build des paquets recompile aussi les `.qm` depuis les `.ts` du commit (`--release`) : un
`.qm` oublié ne peut pas partir dans un paquet.

## Poids et limites connus

- Les paquets sont lourds (compter 150 à 300 Mo) à cause des FFmpeg statiques complets ; c'est le prix du « tout inclus ».
- Les paquets Linux sont construits sur Ubuntu 22.04 : ils exigent glibc ≥ 2.35 (Ubuntu 22.04+, Debian 12+,
  Fedora 36+). Ils ne couvrent ni RHEL 9 (glibc 2.34) ni Linux ARM64 tant que la CI ne produit pas ces builds.
- Les paquets `.deb` et `.rpm` installent dans `/opt/azimut` et ne remplacent aucune bibliothèque système.
- **Notifieur de mise à jour** (et non auto-update silencieux) : Azimut vérifie au plus une fois
  par 24 h, au démarrage puis périodiquement, vérifie une signature Ed25519, télécharge avec
  reprise et SHA-256, puis ouvre l'installeur ou le dossier. Sur Linux, un paquet `.deb` ou
  `.rpm` vérifié est proposé au centre de logiciels après confirmation (repli : chemin affiché
  et dossier ouvert). L'installeur Windows met à jour sur place (même `AppId`,
  `CloseApplications=yes`) ; Linux et macOS restent installés par le gestionnaire de paquets
  ou par glisser-déposer. Rien n'est exécuté sans confirmation et `sudo` n'est jamais lancé.
- **MSIX / Microsoft Store** : non implémenté. Un paquet Store serait mis à jour par le Store,
  mais la virtualisation AppData peut gêner `Preferences` et `HistoryStore`, et `ERROR_PACKAGES_IN_USE`
  peut interrompre une conversion longue ; c'est un chantier séparé.

## Si un build échoue

| Symptôme dans les logs | Cause probable |
|---|---|
| `Le tag … ne correspond pas à __version__` | mettez `__version__` à jour avant de taguer |
| `fetch_binaries` : « verrou absent » ou « couverture … incomplète » (code 2) | `packaging/binaries.lock.json` n'est pas committé ou ne couvre pas la plateforme : `python packaging/fetch_binaries.py --update-lock`, relisez le diff, committez. `--allow-unpinned` dépanne localement mais ne doit jamais servir en CI |
| `fetch_binaries` : « empreinte SHA-256 différente » (code 3) | les octets téléchargés ne sont plus ceux relus (nouvelle version amont, archive régénérée, miroir) : vérifiez la cause, puis `--update-lock` et relisez le diff. Ne committez pas un verrou dont vous n'avez pas lu le diff |
| `fetch_binaries` : HTTP 404 sur l'URL épinglée (code 4) | la release amont a disparu (rétention BtbN, miroir SourceForge…) : `python packaging/fetch_binaries.py --update-lock`, relisez le diff, committez |
| `check_selftest` : « ne s'exécute pas » | binaire d'une autre architecture ou bibliothèque système manquante : lisez `selftest*.json` dans l'artefact `rapports-<plateforme>` |
| Avertissement « Encodeurs FFmpeg absents » | le build FFmpeg choisi n'a pas un codec utilisé par Convert ; Azimut le signalera à l'utilisateur, pas bloquant |
| macOS : `codesign` avertit | normal sans certificat Apple ; seul l'auto-test du DMG fait foi |
