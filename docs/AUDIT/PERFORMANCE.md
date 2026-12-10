# Audit de performance — Azimut

**Date :** 9 décembre 2026
**Périmètre :** arborescence complète — `azimut/`, `packaging/`, `.github/workflows/`, `tests/`
**Version auditée :** arborescence de travail, sans dépôt Git (pas d'empreinte de commit disponible)
**Résultat :** 5 constats corrigés (2 élevés, 2 moyens, 1 faible), 1 constat documenté (élevé),
5 risques résiduels ; 4 améliorations supplémentaires après l'audit (§9)
**Machine de mesure :** macOS 14.8.7, Intel Core i5-8210Y à 1,60 GHz, 8 Gio de RAM, APFS,
Python 3.12.14, PySide6 6.12.1, Pillow 13.0.0

> **Méthode.** Revue statique de tous les moteurs, des workers et des modèles Qt, puis profilage
> (`cProfile`) des chemins signalés par la revue. Chaque constat a été mesuré sur un jeu de données
> synthétique avant correction, puis remesuré avec le même jeu et la même machine. Les temps sont
> des mesures uniques ou des plages quand la charge de la machine variait ; ils donnent un ordre de
> grandeur, pas une garantie au centième. Les tests de régression cités protègent le comportement
> fonctionnel, pas le temps lui-même.

---

## 1. Périmètre et modèle de charge

Azimut est une application de bureau hors ligne : aucun serveur, aucune API. Le temps d'utilisation
se répartit entre cinq sources :

| Source | Où elle domine |
|---|---|
| Parcours de dossiers et lecture de fichiers | Dedup (inventaire, empreintes), Scope (audit du contenu) |
| Outils externes | Convert (FFmpeg/FFprobe), Tags et Takeout (ExifTool) |
| Analyse de fichiers texte | Takeout (JSON compagnons), Convert (manifeste de reprise) |
| Construction de l'interface | Listes de résultats Dedup, arborescence Scope |
| Démarrage | Imports PySide6, fenêtre du lanceur, détection des binaires |

Les jeux de mesure sont synthétiques et reproductibles par construction :

| Jeu | Contenu |
|---|---|
| Dedup | 12 000 fichiers de 0,9 à 1,1 Kio, 120 dossiers, 3 000 doublons exacts, threads selon la taille |
| Takeout | 3 000 médias et 3 000 JSON, titres longs tronqués à 46 caractères comme Google Takeout |
| Rename | 8 000 lignes, même préfixe, 60 horodatages distincts |
| Scope | 12 000 fichiers dans 60 dossiers, deux structures identiques |
| Interface Dedup | 1 500 groupes de 2 fichiers (3 000 lignes), hors écran |
| Interface Scope | 5 000 dossiers d'un fichier, hors écran |
| ExifTool | 10 démarrages de `exiftool -ver` |

Le disque est un SSD APFS avec 14 Gio libres. Le cache du système peut garder les petits fichiers
entre deux mesures ; les chiffres « avant » et « après » ont donc été relevés dans des conditions
comparables, mais restent sensibles à la charge de fond. Le script
`docs/AUDIT/outils/bench_perf.py` reconstruit les jeux Dedup, Takeout, Rename et Scope ;
l'interface a été mesurée par une sonde hors écran non scriptée.

---

## 2. Résumé des constats

| ID | Constat | Gravité | État |
|---|---|---|---|
| PERF-101 | Dedup résolvait le chemin réel de chaque fichier | Élevée | Corrigé |
| PERF-102 | Takeout parcourait tous les titres du dossier pour chaque média | Élevée | Corrigé |
| PERF-103 | Rename : collisions quadratiques et expressions régulières par ligne | Moyenne | Corrigé |
| PERF-104 | Scope construisait un `Path` et normalisait chaque nom de fichier | Faible | Corrigé |
| PERF-105 | Dedup construisait toutes les lignes de fichiers dans l'interface | Moyenne | Corrigé |
| PERF-106 | Un processus ExifTool par fichier écrit (Tags, Takeout) | Élevée | Documenté (R-03) |

Gravités : **Élevée** = l'utilisateur attend plusieurs minutes, ou l'application gèle plusieurs
secondes, dans un usage courant (milliers de photos) ; **Moyenne** = attente perceptible ou coût qui
croît mal avec le volume ; **Faible** = optimisation locale, sans gêne visible sur un lot courant.

---

## 3. Constats détaillés

### PERF-101 — Dedup résolvait le chemin réel de chaque fichier

**Constat.** `build_inventory()` appelait `os.path.realpath()` sur chaque fichier pour reconnaître
un même fichier atteint par deux racines (dossier choisi et son lien symbolique, par exemple). Sur
macOS, `realpath` vérifie chaque composant du chemin : 168 000 appels `lstat` pour 12 000 fichiers,
soit 12,9 s des 19,6 s de l'inventaire profilé.

**Impact.** L'inventaire durait 12,29 s pour 12 000 fichiers et représentait la majorité d'une
analyse exacte (20,29 s). Sur une photothèque de 100 000 fichiers, l'attente avant la première
empreinte se compte en minutes, sans aucun octet de contenu lu.

**Correctif.** `azimut/modules/dedup/engine.py` : le couple `(st_dev, st_ino)` déjà lu par `lstat`
reconnaît le même fichier. Deux noms d'un même inode (lien physique, racine symbolique, alias du
système de fichiers) restent comptés une seule fois. `realpath` ne sert plus que de repli quand le
système de fichiers ne fournit pas d'inode stable (`st_ino == 0`).

**Mesure.** Inventaire : **12,29 s → 2,11–2,20 s** (environ 5,8 fois moins). Analyse exacte
complète : **20,29 s → 10,75–11,00 s**. Le reste est la lecture réelle des 12 000 fichiers (4,0 s en
série sur ce disque) et l'ordonnancement des threads (voir R-05).

**Tests.** `tests/dedup/test_engine.py` : les deux tests de liens physiques existants passent, et
`test_a_symlinked_root_does_not_recount_the_same_files` couvre la racine symbolique.

### PERF-102 — Takeout parcourait tous les titres du dossier pour chaque média

**Constat.** Quand Google tronque le nom d'un JSON à 46 caractères, `DirIndex.find()` cherchait le
titre complet en parcourant **tous** les titres du dossier, pour chaque candidat de chaque média :
4 540 542 appels `startswith` pour 3 000 paires. Le titre était ensuite relu depuis le JSON par
`_belongs_to_sibling()`, puis le même JSON était encore lu par `analyze()`.

**Impact.** 13,55 s pour 3 000 paires. Le coût était quadratique : 10 000 paires auraient demandé
plusieurs minutes, pour une simple analyse en lecture seule.

**Correctif.** `azimut/modules/takeout/engine.py` :
- le nom recherché est découpé en préfixes (au plus sa longueur) et chaque préfixe est cherché dans
  l'index `by_title` ; le coût ne dépend plus du nombre de JSON du dossier ;
- les préfixes trouvés sont triés avant l'appariement, ce qui conserve l'ordre de l'ancienne
  boucle sur `self.titles` ;
- `DirIndex.sidecar()` lit chaque JSON une seule fois ; le titre et l'analyse partagent la lecture.

**Mesure.** **13,55 s → 7,64–9,11 s** (environ 1,5 à 1,8 fois moins). Le temps restant est
linéaire : parcours des 6 000 fichiers, ouverture et analyse des 3 000 JSON.

**Tests.** `tests/takeout/test_truncated_titles.py` et `tests/takeout/test_unicode_names.py`
couvrent les titres tronqués, les formes NFC/NFD, les fichiers renommés, les JSON corrompus et les
voisins homonymes. `tests/takeout` et `tests/rename` : 108 tests passent.

### PERF-103 — Rename : collisions quadratiques et expressions régulières par ligne

**Constat.** Pour chaque ligne, `compute_names()` repartait de `n = 1` et testait
`nom_1`, `nom_2`, `nom_3`… jusqu'au premier nom libre. Avec 8 000 fichiers partageant 60
horodatages, cela produisait 569 340 appels à `str.lower()`. La conformité du nom était vérifiée par
une expression régulière compilée pour chaque ligne, et le préfixe était nettoyé à chaque ligne.

**Impact.** 4,00 s de calcul pour 8 000 lignes, sur le fil de l'interface après la lecture ExifTool.
Un lot plus grand ou des rafales au même horodatage pouvaient figer la fenêtre plusieurs secondes.

**Correctif.** `azimut/modules/rename/engine.py` :
- le prochain compteur libre est mémorisé par couple `(radical, extension)` ; chaque ligne reprend
  au-delà du dernier nom attribué au lieu de repartir de 1 ;
- `_already_conforming()` remplace l'expression régulière par des tests de chaîne équivalents ;
- le préfixe nettoyé et la date formatée sont mis en cache pour le lot ;
- le chemin du dossier n'est construit qu'une fois par ligne.

**Mesure.** **4,00 s → 0,47–0,69 s** (environ 6 à 8 fois moins) pour 8 000 lignes.

**Tests.** `test_many_files_in_the_same_second_get_distinct_linear_counters` (300 lignes, noms
uniques de `…jpg` à `…_300.jpg`) et `test_same_base_with_two_extensions_keeps_both_names` (`.jpg`
et `.MOV` ne se décalent pas). Les tests de collisions, d'idempotence et de noms libérés passent.

### PERF-104 — Scope construisait un `Path` et normalisait chaque nom de fichier

**Constat.** `_matches_kinds()` et `file_category()` appelaient `Path(name).suffix.lower()` pour
chaque fichier, et `_natural_key()` appliquait une normalisation NFKD même aux noms ASCII. Le
profilage de 12 000 fichiers montrait la construction de `Path` et la normalisation comme premier
coût du parcours (5,3 s profilés, 1,6 s réels).

**Impact.** 1,60 s pour scanner 12 000 fichiers, avant même de lire le moindre contenu. Sur une
arborescence de 100 000 fichiers, le parcours seul approchait les 13 s.

**Correctif.** `azimut/modules/scope/engine.py` :
- `_suffix()` applique la même règle que `Path.suffix` (point initial, point final, extension
  absente) sans construire d'objet `Path` ;
- `_natural_key()` ne normalise que les noms non ASCII ; les noms ASCII passent directement en
  minuscules.

**Mesure.** **1,60 s → 0,48–0,72 s** (environ 2 à 3 fois moins) pour 12 000 fichiers.

**Tests.** Les tests de familles, de filtres, de noms et de rapports de `tests/scope/test_scope.py`
passent (101 tests ciblés avec Dedup, Takeout et Rename).

### PERF-105 — Dedup construisait toutes les lignes de fichiers dans l'interface

**Constat.** `_populate()` créait six `QStandardItem` par groupe et six par fichier, sur le fil de
l'interface, puis appelait `viewport().update()` pour chaque groupe. Pour 1 500 groupes de 2
fichiers (3 000 lignes), la construction demandait 3,61 s, et jusqu'à 5,94 s lors d'une seconde
mesure sur la même machine. Un résultat de 300 groupes de 20 fichiers (6 000 lignes) demandait
encore 3,79 s.

**Impact.** Gel de plusieurs secondes après chaque analyse, avant que l'utilisateur puisse voir ou
filtrer les résultats. Une photothèque de 12 000 fichiers pouvait dépasser la dizaine de secondes.

**Correctif.** `azimut/modules/dedup/window.py` :
- au-delà de 500 groupes **ou de 1 000 fichiers**, seules la ligne du groupe et une ligne de repère
  sont créées ; les fichiers sont ajoutés à la première ouverture du groupe. Le seuil porte sur les
  deux dimensions : un résultat de 300 groupes de 20 fichiers est aussi lent qu'un résultat de
  1 500 groupes de 2 fichiers ;
- la ligne d'un groupe n'utilise qu'une cellule ; les autres colonnes restent vides ;
- le rafraîchissement des couleurs ne redessine plus la vue une fois par groupe pendant la
  construction : un seul rafraîchissement à la fin.

Les petits résultats (≤ 500 groupes et ≤ 1 000 fichiers) gardent le comportement d'avant : tout est
construit et déplié d'office.

**Mesure.** 1 500 groupes / 3 000 fichiers : **3,61–5,94 s → 1,69 s**. 300 groupes / 6 000
fichiers : **3,79 s → 0,10 s**. 600 groupes / 1 200 fichiers : **0,77 s → 0,20 s**. Ouverture d'un
groupe : 0,10 s. « Tout déplier » reste une action explicite ; depuis le suivi (§9.4), elle
travaille par tranches de 30 ms au lieu d'un bloc synchrone de 8,31 s : 12,28 s au total pour
1 500 groupes, plus longue tranche 0,08 s.

**Tests.** `tests/ui/test_dedup_groups.py` : nouveau
`test_a_large_result_builds_a_group_only_when_it_opens` (seuil de fichiers abaissé par
`monkeypatch`, deux groupes de trois fichiers), et les 39 autres tests du fichier passent (40 au
total).

### PERF-106 — Un processus ExifTool par fichier écrit (documenté)

**Constat.** `WriteWorker` (Tags) lit les tags d'un fichier avant de l'écrire : un appel ExifTool
pour la lecture, un autre pour l'écriture, soit deux démarrages de processus par fichier. Takeout
lit par lots de 50 mais écrit encore fichier par fichier. Sur cette machine, dix démarrages de
`exiftool -ver` prennent 8,50 s, soit **850 ms par démarrage**.

**Impact.** Pour 1 000 fichiers, le seul coût de démarrage approche 28 minutes avec deux appels par
fichier ; pour 10 000 fichiers, environ 4,7 heures. Les écritures réelles s'y ajoutent. Sur un
ordinateur plus rapide ou avec l'exécutable Windows embarqué, le coût unitaire est plus faible,
mais le nombre d'appels reste le même.

**Pourquoi non corrigé ici.** Regrouper les écritures change trois propriétés : l'instantané
d'annulation doit rester pris **avant** chaque écriture, l'attribution d'une erreur à un fichier
précis doit être conservée, et une annulation au milieu d'un lot doit laisser un état cohérent. Un
regroupement demanderait aussi d'analyser les résultats par fichier d'ExifTool. C'est un chantier de
conception, pas une optimisation locale ; le documenter est plus honnête que de le simuler.

**Recommandation.** Deux voies, à évaluer avec les tests de Tags et de Takeout :
1. regrouper les écritures par lots (les mêmes changements s'appliquent à plusieurs fichiers) et
   lire les résultats par fichier ;
2. ou utiliser le mode `-stay_open` d'ExifTool, avec un processus persistant, un protocole de fin
   explicite et un délai d'expiration.

Dans les deux cas, mesurer d'abord sur Windows avec le binaire embarqué : le coût de démarrage y
est probablement très différent de celui du script Perl de cette machine.

---

## 4. Ce qui a été vérifié et jugé solide

**Dedup — lecture bornée.** L'inventaire filtre taille, liens et fichiers vides avant toute
lecture. Les empreintes rapides lisent au plus 128 Kio (fichier entier en dessous, sinon trois
échantillons début/milieu/fin) ; l'empreinte complète ne couvre que les candidats de même taille et
même empreinte rapide. Le dHash ne décode des images que si « Similaires » est demandé, et les
dimensions ne sont relues que pour les groupes constitués. L'annulation est testée à chaque bloc de
1 Mio.

**Dedup — parallélisme et mémoire.** Les empreintes et les dHash utilisent un à quatre threads
selon la taille médiane des fichiers (un seul pour des milliers de petits fichiers, quatre pour les
gros médias) ; la progression est limitée à environ dix émissions par seconde ; les erreurs d'un
fichier ne bloquent jamais le lot. L'application et l'annulation écrivent un journal avant de déplacer, et les tailles
de journal sont plafonnées (64 Kio pour les métadonnées, 64 Mio pour le journal).

**Scope.** L'audit du contenu lit par blocs de 1 Mio, ne lit jamais les vidéos, et ne calcule le
dHash que pour les images sans équivalent exact en face. Les appariements et les bilans sont mis en
cache dans `Comparison` ; une arborescence identique ne décode donc aucune image. Les noms de
fichiers ne sont construits qu'au dépliage d'une famille, ce qui garde un grand dossier réactif.

**Rename.** Les dates sont lues par lots de 100 fichiers dans un seul appel ExifTool ; l'écriture
reste fichier par fichier pour préserver l'annulation, mais le calcul des noms ne bloque plus
l'interface.

**Takeout.** Les tags sont lus par lots de 50 fichiers, plafonnés à 256 Mio par lot ; l'écriture
reste fichier par fichier pour l'instantané d'annulation. L'analyse des JSON est linéaire après
PERF-102.

**Convert.** Le coût est dominé par FFmpeg, pas par Python. Les entrées sont confinées, les sorties
sont écrites dans des temporaires puis publiées, et le manifeste est borné à 8 Mio. Aucun tampon
Python non borné n'a été trouvé sur le chemin des médias.

**Interface.** Les traitements longs restent dans des `QThread` ; les journaux sont limités à 500
lignes ; les aperçus ne sont chargés que pour l'élément sélectionné ; les lignes de fichiers de
Scope et, depuis cet audit, de Dedup sont construites à la demande au-delà des seuils (500 groupes
ou 1 000 fichiers pour Dedup). Les modèles Qt sont vidés et remplis avec
`setUpdatesEnabled(False)`.

**Démarrage.** Les fenêtres des modules sont importées à la demande
(`load_window_class`), et la détection des binaires se fait en arrière-plan. L'import de
`azimut.launcher.atlas_window` prend 3,5 s sur cette machine, dont environ 1,3 s pour PySide6 et
0,6 s pour le chargeur de signatures de shiboken : le coût est surtout celui des dépendances, pas
du code Azimut (voir R-04).

---

## 5. Risques résiduels

| ID | Risque | Recommandation |
|---|---|---|
| R-01 | Scope construit toute l'arborescence Qt d'un coup : 5 000 dossiers demandent 3,91 s sur le fil de l'interface (mesuré hors écran). | Construire les sous-dossiers à l'ouverture, ou remplir le modèle par tranches avec `QTimer`. |
| R-02 | Dedup : le regroupement « similaire » découpe chaque composante en étoiles. Un cas fabriqué de milliers d'empreintes en chaîne peut devenir quadratique. | **Réduit (§9.1)** : plus de plafond par paquet, empreintes identiques regroupées d'emblée et index adapté à la tolérance. Le cas de chaîne reste quadratique. |
| R-03 | Un processus ExifTool par fichier écrit (PERF-106) : plusieurs heures pour 10 000 fichiers sur cette machine. | Lots d'écriture ou `-stay_open`, avec tests d'annulation et d'attribution d'erreur. |
| R-04 | Démarrage : 3,5 s d'import pour la fenêtre du lanceur, dont l'essentiel vient de PySide6 et de shiboken. | Mesurer le démarrage complet sur la cible ; différer les imports d'écrans secondaires seulement si la mesure le justifie. |
| R-05 | Dedup : sur des milliers de tout petits fichiers, quatre threads sont plus lents que la lecture en série (5,55 s contre 4,04 s pour 12 000 empreintes rapides). | **Corrigé (§9.2)** : un à quatre threads selon la taille médiane ; analyse exacte de 12 000 petits fichiers : 9,64 s contre 10,75–11,00 s. Reste à mesurer sur disque froid et sur réseau. |

---

## 6. Limites de l'audit

- Mesures sur macOS uniquement. Les chemins Windows (ExifTool embarqué, `taskkill`, chemins UNC) et
  Linux n'ont pas été exécutés.
- Jeux de données synthétiques : les temps réels dépendent du type de média, de la taille des
  fichiers, du cache du système et du disque. Les fichiers de 1 Kio surestiment le coût relatif de
  l'ouverture par rapport à de vraies photos.
- Interface mesurée hors écran (`QT_QPA_PLATFORM=offscreen`) : le rendu réel, les polices et le
  compositeur de fenêtre peuvent changer les temps.
- Pas de profilage mémoire, pas de recherche de fuite, pas de test de plusieurs heures.
- FFmpeg, FFprobe et ExifTool n'ont pas été profilés de bout en bout : seul le coût de démarrage
  d'ExifTool a été mesuré.
- La suite complète n'a pas été relancée en un processus : les tests Qt hors écran deviennent très
  lents après 50 % (même limite que l'audit de sécurité). Les sous-ensembles du §7 couvrent les
  fichiers modifiés.
- La CI et le chemin Windows n'ont pas été exécutés.

---

## 7. Vérifications exécutées

| Commande | Résultat |
|---|---|
| `ruff check` sur les fichiers modifiés et les tests ajoutés | All checks passed |
| `pytest tests/dedup/test_engine.py tests/dedup/test_min_size.py tests/dedup/test_actions.py` | 36 passed |
| `pytest tests/takeout tests/rename` | 108 passed |
| `pytest tests/ui/test_dedup_groups.py` | 40 passed |
| `pytest tests/dedup tests/takeout tests/rename tests/scope/test_scope.py -k "…"` (moteurs Scope, CSV, contenu, visuel, workers) | 101 passed, 180 deselected |
| `python docs/AUDIT/outils/bench_perf.py dedup 12000 3000` (et `takeout`, `rename`, `scope`) | même protocole que les mesures ci-dessous |
| Profilage `cProfile` de l'inventaire Dedup | 168 000 `lstat` pour 12 000 fichiers, 12,9 s dans `realpath` (avant) |
| Mesure Dedup, 12 000 fichiers / 3 000 doublons | inventaire 12,29 s → 2,11–2,20 s ; analyse exacte 20,29 s → 10,75–11,00 s |
| Mesure Takeout, 3 000 paires | 13,55 s → 7,64–9,11 s ; 4 540 542 `startswith` supprimés |
| Mesure Rename, 8 000 lignes | 4,00 s → 0,47–0,69 s |
| Mesure Scope, 12 000 fichiers | 1,60 s → 0,48–0,72 s |
| Mesure interface Dedup, 1 500 groupes / 3 000 fichiers | 3,61–5,94 s → 1,69 s ; 300 groupes / 6 000 fichiers : 3,79 s → 0,10 s ; ouverture d'un groupe 0,10 s |
| Mesure interface Scope, 5 000 dossiers | 3,91 s (risque R-01, non corrigé) |
| Démarrages ExifTool | 10 × `exiftool -ver` = 8,50 s, soit 850 ms par appel |
| Import de `azimut.launcher.atlas_window` | 3,5 s (dont PySide6/QtCore ≈ 1,3 s, shiboken 0,6 s) |

---

## 8. Fichiers modifiés

| Fichier | Changement |
|---|---|
| `azimut/modules/dedup/engine.py` | PERF-101 : reconnaissance par inode, repli `realpath` ; lecture exacte de la taille pour les petits fichiers |
| `azimut/modules/dedup/window.py` | PERF-105 : lignes de fichiers chargées à l'ouverture au-delà de 500 groupes ; un seul rafraîchissement de vue |
| `azimut/modules/takeout/engine.py` | PERF-102 : recherche par préfixes, cache des JSON compagnons |
| `azimut/modules/rename/engine.py` | PERF-103 : compteur par couple radical/extension, contrôle de conformité sans regex, caches |
| `azimut/core/fsutil.py` | `file_suffix()` partagé par Rename et Scope (même règle que `Path.suffix`) |
| `azimut/modules/scope/engine.py` | PERF-104 : extension sans `Path`, tri naturel sans normalisation pour l'ASCII |
| `tests/dedup/test_engine.py` | Test de racine symbolique |
| `tests/rename/test_rename.py` | Tests de 300 collisions et de deux extensions |
| `tests/ui/test_dedup_groups.py` | Test de chargement des lignes à l'ouverture |
| `docs/AUDIT/outils/bench_perf.py` | Jeux de mesure reproductibles pour Dedup, Takeout, Rename et Scope |

Aucun fichier utilisateur, aucune préférence et aucune donnée de traitement n'ont été modifiés
pendant l'audit. Les mesures et les tests travaillent dans des dossiers temporaires.

---

## 9. Suivi des améliorations (9 décembre 2026)

Quatre améliorations demandées après la remise de l'audit. Même machine et mêmes jeux
synthétiques ; les mesures et les tests restent dans des dossiers temporaires.

### 9.1 Regroupement visuel sans plafond

**Constat.** `find_similar_groups()` abandonnait tout paquet de plus de 3 000 empreintes
(8 tranches de 8 bits). Une sonde de 3 001 images au même dHash donnait
`buckets_skipped=8, similar=0` : aucun groupe, alors que toutes les images sont visuellement
identiques. L'index comparait aussi chaque paire dans les huit paquets.

**Correctif.** `azimut/modules/dedup/engine.py` :
- les empreintes identiques sont regroupées avant les paquets : un seul représentant par
dHash, et 3 001 images au même dHash forment un groupe sans comparaisons deux à deux ;
- plus de plafond `MAX_BUCKET` : un paquet volumineux est signalé (`LARGE_BUCKET`) puis
comparé en entier ;
- l'index découpe les 64 bits en `tolérance + 1` tranches (4 tranches de 16 bits à la
tolérance 3, 8 tranches de 8 bits à la tolérance 7) au lieu de toujours 8 tranches ;
- la distance est calculée avant l'union ; une paire proche n'est traitée que dans la
première tranche où elle est égale, sans ensemble de paires en mémoire ; les paires
lointaines ne paient pas deux parcours d'ensemble ;
- la phase en étoiles vérifie l'annulation à chaque ancre, donc « Annuler » arrête aussi
une grande grappe.

**Mesure.**

| Cas | Avant | Après |
|---|---|---|
| 3 001 empreintes identiques | 8 paquets écartés, 0 groupe | 1 groupe de 3 001 images, 0,16–0,23 s |
| 12 000 empreintes distinctes, tolérance 3 | 16,31 s (index 8 × 8 bits) | 1,40–1,55 s |
| 12 000 empreintes distinctes, tolérance 7 | 13,28 s | 2,54–2,61 s |

Les deux valeurs « avant » de similarité viennent de l'index 8 × 8 bits utilisé avant ce
suivi (variante intermédiaire mesurée), pas du code remis lors de l'audit initial, qui n'avait
pas été mesuré sur ce jeu.

**Tests.** `test_thousands_of_identical_hashes_form_one_group` (3 001 empreintes identiques,
un seul groupe), `test_a_large_distinct_bucket_is_compared_not_abandoned` (au-dessus du seuil
de signalement, le paquet reste comparé) et
`test_similar_groups_are_star_clusters_around_the_keeper` (chaîne A≈B≈C) passent.

### 9.2 Nombre de threads adapté à la taille des fichiers

**Constat.** `ScanWorker._pmap()` imposait quatre threads. Sur 12 000 fichiers de 1 Kio,
quatre threads étaient plus lents que la série (5,55 s contre 4,04 s pour les empreintes
rapides, R-05).

**Correctif.** `engine.worker_count()` choisit 1 thread en dessous de 256 Kio de taille
médiane, 2 jusqu'à 4 Mio, 4 au-delà. `ScanWorker` et le pool local de `Hooks` l'utilisent ;
un nombre explicite reste possible.

**Mesure.** `bench_perf.py dedup 12000 3000` : inventaire 2,09 s, analyse exacte **9,64 s**
contre **10,75–11,00 s** avant. La médiane de 1 Kio choisit bien un seul thread.

**Tests.** `test_worker_count_adapts_to_the_size_of_the_files` couvre les trois seuils et
une liste vide.

### 9.3 Racines du journal de quarantaine

**Constat.** `_write_journal_meta()` appelait `Path.resolve()` pour chaque fichier du lot,
alors que tous partagent quelques racines. Pour 10 000 fichiers d'une même racine, la
résolution seule demandait **5,900 s** avant l'écriture du journal.

**Correctif.** `azimut/modules/dedup/actions.py` : chaque racine distincte n'est résolue
qu'une fois, puis les valeurs sont triées et dédupliquées.

**Mesure.** 10 000 fichiers, une racine : **5,900 s → 0,005 s** pour la résolution ;
écriture réelle du fichier de métadonnées : 0,014 s. La signature HMAC et les racines
enregistrées sont inchangées.

**Tests.** `test_journal_meta_resolves_each_root_once` compte les appels à `Path.resolve` ;
les tests de signature et d'élargissement du journal passent.

### 9.4 Interface Dedup : dépliage et recherche

**Constat.** « Tout déplier » appelait `expandAll()` d'un bloc : **8,31 s** de gel pour
1 500 groupes, car chaque groupe charge ses lignes à l'ouverture. La recherche filtrait
tous les chemins à chaque frappe.

**Correctif.** `azimut/modules/dedup/window.py` :
- « Tout déplier » travaille par tranches visant 30 ms (64 groupes au plus), puis rend la
main à la boucle Qt ; un nouveau clic ou « Tout replier » arrête la série ;
- les fichiers d'un même groupe sont ajoutés par tranches de 32 lignes, avec le même budget :
un groupe de 3 000 fichiers ne construit plus ses 3 000 lignes d'un bloc ;
- au-delà de 500 groupes, la recherche attend 150 ms après la dernière frappe ; en dessous,
elle reste immédiate.

**Mesure.** 1 500 groupes / 3 000 fichiers, hors écran : **12,28 s au total, 344 tranches,
plus longue tranche 0,078 s** (contre 8,31 s en un seul bloc). Un groupe de 3 000 fichiers :
**1,96 s au total, 94 tranches, plus longue 0,127 s** (contre 1,76 s d'un bloc). Le total
augmente légèrement parce que Qt remet la vue en page entre les tranches ; les gels les plus
longs passent de 8,31 s à 0,08 s, et de 1,76 s à 0,13 s. Un filtre complet de 1 500 groupes
demande 0,027–0,035 s ; la pause de 150 ms évite de le refaire à chaque lettre.

**Tests.** `test_expand_all_builds_the_tree_in_slices` (tranches de 2 groupes),
`test_a_group_with_hundreds_of_files_loads_in_slices` (400 fichiers) et
`test_search_waits_before_filtering_a_large_tree` (501 groupes) ; le filtrage immédiat des
petites listes reste couvert par le test existant.

### 9.5 Vérifications

| Commande | Résultat |
|---|---|
| `ruff check azimut tests/dedup tests/ui` | All checks passed |
| `pytest tests/dedup tests/ui/test_dedup_groups.py tests/core/test_workers.py` | 169 passed |
| `pytest tests/ui/test_dedup_groups.py tests/dedup/test_engine.py tests/dedup/test_actions.py` | 81 passed |
| `bench_perf.py dedup 12000 3000` | inventaire 2,09 s ; analyse exacte 9,64 s |
| Sonde similarité, 3 001 empreintes identiques | 1 groupe de 3 001 images, 0,16–0,23 s |
| Sonde similarité, 12 000 empreintes distinctes | 1,40–1,55 s (tolérance 3) ; 2,54–2,61 s (tolérance 7) |
| Sonde journal, 10 000 fichiers / une racine | résolution 5,900 s → 0,005 s |
| Sonde interface, 1 500 groupes | 12,28 s par tranches, plus longue 0,078 s |
| Sonde interface, un groupe de 3 000 fichiers | 1,96 s par tranches, plus longue 0,127 s |

Fichiers modifiés par ce suivi : `azimut/modules/dedup/engine.py`,
`azimut/modules/dedup/workers.py`, `azimut/modules/dedup/actions.py`,
`azimut/modules/dedup/window.py`, `tests/dedup/test_engine.py`,
`tests/dedup/test_actions.py`, `tests/ui/test_dedup_groups.py` et ce rapport.
