# Audit complet — Azimut Convert

**Date :** 14 décembre 2026
**Version auditée :** `azimut.__version__` = **0.3.3** (dépôt de travail, HEAD `5f23de9`)
**Périmètre :** `azimut/modules/convert/` (5 710 lignes), ses dépendances directes
(`core/workers.py`, `core/ffmpeg_args.py`, `core/fsutil.py`, `modules/tags/engine.py`,
`modules/takeout/engine.py`), la fenêtre `convert/window.py` et `tests/convert/`.
**Machine de mesure :** macOS 14.8.7, Intel Core i5-8210Y (2 cœurs / 4 threads, 1,60 GHz),
8 Gio de RAM, APFS, Python 3.12.14, PySide6 6.12.1, Pillow 13.0.0,
FFmpeg/FFprobe **8.1.1** (Homebrew), ExifTool 13.55.

> **Méthode.** Lecture intégrale du moteur, des workers, des profils, de la sonde et de la fenêtre ;
> puis exécution réelle : commandes FFmpeg construites par le moteur sur des médias synthétiques
> reproductibles, conversions complètes, mesures de temps et de taille, SSIM/PSNR, inspection
> ExifTool des sorties, cas limites (sous-titres, images animées, noms hostiles, manifeste).
> `pytest tests/convert -q` : **258 réussis, 11 ignorés** en 276 s ; `ruff check` sur
> `azimut/modules/convert` et `azimut/core` : **aucune erreur**.
> Les chiffres de temps sont des mesures uniques : ils donnent un ordre de grandeur, pas une
> garantie au centième. Ce qui n'a pas été exécuté est signalé comme tel.
>
> **Mise à jour du 14 décembre 2026.** Les constats CVT-01, CVT-02, CVT-03, CVT-06, CVT-07 et
> CVT-16 sont corrigés ; le détail et les preuves sont au §12. Une deuxième passe (§13) ajoute les
> profils VideoToolbox, les threads automatiques, le manifeste par famille, la casse macOS,
> l'annulation des copies, l'option « retirer les métadonnées », les pistes audio multiples,
> l'aperçu et le banc de mesure. Les sections 7 et 10 gardent l'état de l'audit initial et servent
> de référence pour reproduire les défauts ; le §9 liste les recommandations.

---

## Synthèse

- **Le module le plus sûr de la suite pour les fichiers** : jamais d'écrasement, sortie temporaire
  atomique, vérification finale, reprise après plantage, aucune écriture dans la source. Ces
  garanties sont réelles et testées.
- **Deux pertes silencieuses de données** : les métadonnées EXIF des JPEG et AVIF (date, appareil,
  GPS) et les pistes audio au-delà de la première dans un profil audio. L'état affiche « Terminé »
  dans les deux cas.
- **Un échec total récupérable** : un MP4 dont les sous-titres sont en `mov_text` ne peut pas
  devenir un MKV (`-c:s copy`), alors que le profil MP4 fonctionne.
- **Une régression avec FFmpeg 8.x** : `parse_filters` ne lit plus la liste des filtres ; le
  tone-mapping HDR prend toujours le repli `colorspace` et le garde `bwdif` ne peut plus avertir.
- **Performance** : AVIF est excellent (5 % de la taille, 45 dB) mais ~15× plus lent que JPEG ;
  AV1 par défaut est le profil le plus lent (~22,5× la durée) ; aucun encodeur matériel sur macOS ;
  les vidéos sont bridées à la moitié des cœurs.
- **Sécurité** : bonne base (pas de shell, liste blanche de protocoles, manifeste confiné,
  publication sans écrasement). Les risques restants sont ceux de tout convertisseur : décodeurs
  natifs et mémoire.

---

## 1. Ce que fait le module

Convert convertit par lots des images, des vidéos et des audios avec FFmpeg (et Pillow pour
HEIC, RAW, TIFF et l'orientation EXIF). Une file unique mélange les trois familles ; chaque famille
a son profil (codec, CRF/preset ou qualité/débit), réglable par curseurs.

| Élément | Contenu |
|---|---|
| Entrées | 17 extensions d'image + 16 de RAW, 31 de vidéo, 29 d'audio, plus « autres fichiers » copiés tels quels |
| Sorties | 10 profils image, 19 profils vidéo, 11 profils audio (`profiles.py`) |
| Accélération | NVENC, Intel QSV, VA-API (jamais VideoToolbox ni AMF, voir CVT-04) |
| Options | extension d'origine dans le nom, sous-dossiers, désentrelacement, Takeout (date/GPS), copie des « autres », JSON Takeout non recopiés, dossier de sortie, filtre d'affichage, seuil « fichiers volumineux » |
| Sécurité de données | sortie temporaire `.part` aléatoire, publication sans écrasement, anti-grossissement, contrôle de présence final, manifeste de reprise `.azimut_convert_state.json` |
| Après incident | bouton « Vérifier la sortie… » : temporaires, tailles anormales, vidéos/audios illisibles, suppression confirmée |
| Ergonomie | progression globale 0–100 % une seule fois, segments par famille, ETA pondérée, pause, annulation, plein écran (F11), rail de réglages repliable |

Les états par fichier sont explicites : `En attente`, `En cours`, `Terminé`, `Déjà converti`,
`Encodeur manquant`, `Non pris en charge`, `Erreur`, `Annulé`, `Source conservée`, `Copié`,
`JSON non copié`.

---

## 2. Architecture et flux

```
window.py (file, réglages, options)             codec_tree.py (profils, curseurs, parallélisme)
        │
        ├─ ScanWorker        → scan_inputs() : SourceItem (famille, taille, racine)
        ├─ ProbeWorker       → ffmpeg -encoders + test réel des encodeurs matériels
        └─ ConvertWorker ────→ plan_jobs() : destination, collisions, manifeste, état initial
                 │
                 ├─ étapes : Copies → Images → Audios → Vidéos (chacune parallélisable)
                 ├─ par fichier : sonde ffprobe → build_command() → .part → vérification → publication
                 ├─ fin de lot : manifeste, liste des problèmes, contrôle de présence
                 └─ VerifyWorker : reprise après arrêt forcé
```

Points de conception notables :

- **Une seule commande d'encodage par tentative**, entièrement construite en arguments séparés, sans shell ;
  la sonde FFprobe et les reprises ajoutent leurs propres appels.
- **Sonde préalable** (`probe.py`) : pistes audio décodables, sous-titres texte (les sous-titres
  image sont écartés), HDR (`smpte2084`, `arib-std-b67`), entrelacement (`field_order`), dimensions.
  Sans sonde, le chemin historique s'applique (`-map 0:V:0 -map 0:a?`).
- **Publication atomique** : FFmpeg écrit dans `.<nom>.<12 hex>.part.<ext>`, puis
  `publish_no_replace()` crée la destination par `os.link` (jamais d'écrasement), avec suffixe
  `__1`, `__2`… si le nom est pris.
- **Reprise** : le manifeste enregistre, par sortie, l'empreinte des réglages, la taille et la date
  de la source, et la taille de la sortie. Un profil différent, une source modifiée ou une taille
  inattendue déclenchent une reconversion (remplacement atomique seulement si la taille correspond
  encore à celle que le manifeste a écrite).
- **Annulation** : `BaseWorker.cancel()` termine le groupe de processus (SIGTERM, puis SIGKILL
  après 2 s ; `taskkill /T` sous Windows) et supprime le `.part`.

---

## 3. Performance : mesures réelles

Jeu synthétique : photo JPEG 3 000 × 2 000 (0,58 Mo, bruit + dégradé, 6,0 Mpx) ; clip H.264
1080p30 de 10 s (9,2 Mo, mire très détaillée : cas défavorable) ; audio PCM 60 s stéréo 44,1 kHz
(10,6 Mo). Réglages par défaut d'Azimut, FFmpeg 8.1.1. Les mesures AV1 ont été refaites seules,
sans autre travail sur la machine ; les autres mesures n'ont pas été répétées.

| Tâche | Temps | Entrée → sortie | Rendement | Remarque |
|---|---:|---|---:|---|
| Image → AVIF, CRF 39, preset 4 (défaut) | **9,04 s** | 0,58 → 0,03 Mo | — | SSIM 0,9815 ; PSNR 44,8 dB |
| Image → AVIF, CRF 25, preset 4 | 8,86 s | 0,58 → 0,06 Mo | — | SSIM 0,9856 ; PSNR 47,2 dB |
| Image → WebP, qualité 80 | échec | — | — | `libwebp` absent de ce FFmpeg (voir §8) |
| Image → JPEG, qualité 3 | 0,61 s | 0,58 → 0,45 Mo | — | |
| Image → PNG, niveau 6 | 3,37 s | 0,58 → 1,66 Mo | — | sans perte, donc plus gros |
| 4 AVIF séquentiels | 12,56 s | — | — | 3,1 s par image de 1,1 Mpx |
| 4 AVIF en parallèle (4) | **7,68 s** | — | — | **1,63×** sur 4 threads (30,3 s de CPU cumulé) |
| Vidéo 1080p30 10 s → H.264 CRF 23 medium | **38,5 s** | 9,2 → 6,7 Mo | 0,26× | |
| Vidéo → H.265 CRF 26 medium | 132,1 s | 9,2 → 6,7 Mo | 0,076× | |
| Vidéo → AV1 (WebM) preset 8 | 47,2 s | 9,2 → 4,0 Mo | 0,21× | |
| Vidéo → AV1 (WebM) preset 4 (défaut) | **225,2 s** | 9,2 → 3,0 Mo | 0,044× | |
| Audio → FLAC niveau 5 | 0,90 s | 10,6 → 0,74 Mo | 67× | |
| Audio → Opus 128 kbit/s | 3,41 s | 10,6 → 0,90 Mo | 17,6× | |
| Audio → MP3 192 kbit/s | 3,97 s | 10,6 → 1,44 Mo | 15,1× | |
| x264 720p medium, threads FFmpeg par défaut | 9,53 s | — | — | référence |
| x264 720p medium, `-threads 2` (réglage auto d'Azimut sur 4 threads) | **11,27 s** | — | — | **18 % plus lent** (voir CVT-05) |

*Rendement = secondes de média traitées par seconde réelle (1× = temps réel) ; « — » quand la
notion n'a pas de sens (image seule, référence).*

### Lecture

- **Les images sont le point fort** : à CRF 39, une photo de 6 Mpx passe de 0,58 à 0,03 Mo
  (5 % de la taille) avec SSIM 0,98 et PSNR 44,8 dB — une très bonne fidélité pour un facteur 19.
  Le coût est le temps : 15× plus lent que JPEG. Sur cette machine, 1 000 photos représentent
  ~2 h 30 en série, ~1 h 30 à 4 en parallèle (mesuré 1,63×) ; l'automatique n'en lance que 2 ici.
- **AV1 par défaut est très lent** : 225 s pour 10 s de vidéo. Une heure de vidéo demanderait
  ~22 h 30 sur ce processeur, contre ~3 h 50 en H.264 et ~13 h en H.265. Le preset 8 divise le temps
  par 4,8 pour un fichier 34 % plus gros. C'est un choix par défaut cohérent avec la qualité, mais
  il surprend sur une machine sans encodeur matériel.
- **L'audio est négligeable** dans un lot : 3 à 4 minutes pour une heure en Opus ou MP3, moins d'une
  minute en FLAC.
- **Le parallélisme des images est efficace** : 1,63× sur 4 threads ; le plafond vient des cœurs
  physiques. En mode auto, `auto_parallel` (2 images ici) vise juste, mais on reste sous le maximum.
- **Le bridage des threads vidéo** est mesurable (CVT-05) ; il devrait être plus pénalisant sur une
  machine à nombreux cœurs, le plafond étant fixé à 6 threads par fichier (non mesuré au-delà de
  4 threads).
- **Le temps restant** est pondéré par la taille et la famille (`STEP_WEIGHT`), pas par le codec :
  dans une famille donnée le profil est le même pour tous les fichiers, donc l'estimation reste
  cohérente. Un lot mixte (images + vidéos) est correctement segmenté.
- **Progression à parts égales** : chaque fichier compte pour la même part, quelle que soit sa
  taille. Une vidéo de 4 Go et une copie de 4 Ko avancent du même pas ; l'ETA compense par le poids,
  mais la barre peut rester longtemps sur un gros fichier. C'est un choix assumé (les segments
  suivent les effectifs), pas un défaut.
- **Démarrage** : `ProbeWorker` lance `ffmpeg -encoders`, puis teste un par un jusqu'à 9 encodeurs
  matériels, avec 15 s de délai chacun. Sur une machine dont le pilote est muet, le pire cas
  théorique est de 135 s avant une liste fiable ; l'interface reste réactive et le départ n'est pas
  bloqué (liste inconnue = aucun filtrage). Non mesuré ici : la machine n'a pas de GPU.

---

## 4. Fiabilité

### Ce qui est solide (vérifié)

| Mécanisme | Comportement observé |
|---|---|
| Écriture | Jamais dans la source ; `.part` aléatoire dans le dossier de sortie ; publication par lien exclusif (aucun écrasement, même en course) |
| Sortie vide | `_finish` refuse `size <= 0` ; pour une vidéo ou un audio, un code retour 0 avec fichier illisible est détecté par ffprobe (`_check_output`) et retenté (les images ne sont pas décodées, voir CVT-08) |
| Source illisible | Lectures progressives (lecture normale, genpts/igndts, err_detect, ignore_editlist réservé aux conteneurs MP4) : 3 essais pour une vidéo, 4 pour un audio MP4 |
| Audio multiple | Vidéo : toutes les pistes décodables sont mappées ; si plusieurs pistes et erreur de décodeur, repli sur la première. Audio : une seule piste (CVT-16) |
| Audio | Disposition de canaux inconnue : reprise sans `aformat` ; mono → stéréo forcé en WebM ; Opus copié seulement si toutes les pistes sont Opus |
| Encodeur figé | Vidéo : arrêt après 5 min sans signe de vie (davantage pour un gros fichier ou un preset lent, jusqu'à 2 s par Mo) ; image : 180 s, puis un seul réessai avec un preset plus rapide |
| Mémoire | Attente avant chaque fichier si la RAM utilisée atteint 75 % ou s'il reste moins de 20 % disponible (psutil, `/proc` ou API Windows) |
| Priorité | FFmpeg en priorité basse par défaut (nice 10 / BELOW_NORMAL) |
| Anti-grossissement | Un résultat plus gros que la source est remplacé par une copie de la source (« Source conservée »), sauf JPEG XL sans perte ; la sortie occupe alors la place de la source, sans gain ni perte |
| Arrêt brutal | `.part` retrouvés par « Vérifier la sortie… », tailles comparées au manifeste, médias testés par ffprobe ; suppression seulement après confirmation |
| Contrôle final | Chaque fichier traité doit être présent dans la sortie, sinon la liste des problèmes le note et le résumé alerte |
| Erreur par fichier | Une exception n'arrête pas le lot ; l'état et le journal restent exploitables |
| Annulation | Le groupe de processus est tué, le `.part` supprimé, les fichiers déjà finis restent valides |
| Manifeste | Taille bornée (8 Mo), `RecursionError` absorbée, clés confinées au dossier de sortie (SEC-107/109 déjà corrigés) |
| Takeout | Le JSON reste dans la source ; il n'est pas recopié seulement si date/GPS sont réinjectés et qu'ExifTool est présent. Sinon il est copié, pour ne pas perdre la seule trace des données |

### Ce qui reste fragile

Voir les constats CVT-01, CVT-02, CVT-07 à CVT-13. En résumé : la **fidélité des métadonnées
d'images**, les **sous-titres MP4 → MKV** et la **détection des filtres FFmpeg 8** sont les trois
points où un usage courant produit un résultat incomplet ou un échec.

---

## 5. Sécurité d'utilisation

### Modèle de menace

Les données non fiables sont les médias (décodeurs FFmpeg, Pillow, ExifTool), les noms de fichiers
et de dossiers, le manifeste de reprise présent dans un dossier de sortie, et les JSON Takeout.
L'attaquant type est un fichier reçu (archive, clé USB, export) ; il ne possède pas déjà le compte.

### Contrôles en place

| Contrôle | Détail | Vérification |
|---|---|---|
| Pas de shell | Toutes les commandes sont des listes d'arguments (`subprocess` sans `shell=True`) | Lecture + tests |
| Protocoles | `-protocol_whitelist file` **avant** chaque `-i`, chemin préfixé `file:` | `test_engine.py::test_every_ffmpeg_command_has_protocol_whitelist`, `test_diagnostics.py` |
| Protocoles réseau | Une playlist ou un conteneur ne peut pas ouvrir `http`, `tcp`, `udp`, `rtmp`… : seuls les fichiers locaux sont accessibles | Même test, toutes tentatives (0 à 3) |
| Noms piégeux | `%` neutralisé (lien dur temporaire ou `cwd` + nom relatif), tiret initial sans effet (préfixe `file:`) | `test_hostile_names.py` (7 tests) |
| ExifTool | Fichier d'arguments `-@` en UTF-8 ; chemins absolus obligatoires ; lignes commençant par `-` réservées aux options ; retours à la ligne interdits | `tags/engine.py::write_argfile`, SEC-001 |
| Temporaires | Nom `.nom.<12 hex>.part.ext` : imprévisible, caché, dans le dossier de sortie ; contrôle `is_symlink()` avant publication | Lecture + `test_verification.py` |
| Écrasement | `publish_no_replace` (lien exclusif) ; remplacement atomique seulement pour une sortie que le manifeste décrit à la même taille | Lecture + tests |
| Manifeste | 8 Mo max, JSON uniquement, clés relatives confinées, aucune suppression hors sortie | `test_verification.py` (8 tests) |
| Mémoire d'image | Borne Pillow 250 Mpx (« decompression bomb ») | `imaging.py:20`, AZ-004 |
| Privilèges | Aucun `sudo`, aucune installation système, aucun autostart, aucune télémétrie | Lecture |
| Réseau | Aucune requête hors vérification de mise à jour (module distinct) | Lecture |

### Risques résiduels

1. **Décodeurs FFmpeg** : un fichier malformé peut exploiter une faille du décodeur (mémoire) et
   compromettre le processus, donc le compte de l'utilisateur. Azimut ne peut pas s'en prémunir
   au-delà de la mise à jour de FFmpeg ; la liste blanche ferme le vecteur réseau, pas le vecteur
   corruption mémoire.
2. **Pression mémoire** : jusqu'à 250 Mpx par image Pillow, et jusqu'à 4 décodages simultanés
   (CVT-11) ; un fichier piégé peut provoquer un échange massif ou un arrêt du processus.
3. **Remplacement d'un fichier tiers de même taille** : si un autre programme remplace une sortie
   par un fichier de taille identique à celle du manifeste, le prochain passage peut l'écraser.
   Fenêtre étroite, conséquence limitée à la sortie (jamais la source).
4. **Métadonnées** : aucune option « retirer les métadonnées ». Le GPS est perdu pour les JPEG et
   AVIF (CVT-01) mais **réinjecté** depuis les JSON Takeout quand l'option est active, y compris
   dans un fichier destiné au partage. À signaler aux utilisateurs soucieux de confidentialité.
5. **Binaire FFmpeg choisi dans les Préférences** : un chemin arbitraire est exécuté. C'est un
   choix explicite de l'utilisateur, pas une entrée distante.

**Verdict sécurité** : la surface est correctement tenue pour un outil de bureau hors ligne. Les
contrôles les plus importants (liste blanche de protocoles, pas de shell, publication sans
écrasement, manifeste confiné) sont présents et testés. Le risque principal restant est celui de
tout outil de conversion : les décodeurs natifs et la consommation mémoire.

---

## 6. Forces

1. **Sécurité des données par conception** : jamais d'écrasement, jamais d'écriture dans la source,
   sortie temporaire atomique, anti-grossissement, source conservée en cas de doute.
2. **Reprise et réparation** : manifeste d'état, « Déjà converti » fondé sur les réglages et la
   source, bouton de vérification après plantage, liste des problèmes écrite dans la sortie.
3. **Robustesse des entrées** : sonde préalable, tentatives multiples, repli audio, désentrelacement
   automatique, HDR pris en compte, AV1 < 64 px confié à libaom.
4. **Contrôle réel de la sortie** : taille, ffprobe, présence finale ; une sortie vide n'est jamais
   comptée comme réussie.
5. **Ergonomie de lot** : progression globale, segments par famille, ETA pondérée, pause, annulation
   propre, filtre d'affichage, plein écran.
6. **Parallélisme réglé par famille** et test matériel au démarrage : un profil GPU qui ne répond
   pas est écarté avant le lancement.
7. **Sécurité des appels** : liste blanche de protocoles, préfixe `file:`, pas de shell, argfiles
   ExifTool.
8. **Dégradation explicite** : encodeur absent, pilote muet, FFprobe introuvable, disque plein,
   permission refusée, source endommagée → message et état, pas de plantage.
9. **Couverture de tests** : 283 tests Convert (après les correctifs du §12 et du §13), dont bout en bout avec
   vrai FFmpeg, noms hostiles, reprise, sous-titres, canaux, progression, disque, diagnostics ;
   `ruff` propre.

---

## 7. Constats

Gravités : **Élevée** = perte de données silencieuse, ou résultat inutilisable sans recours simple ;
**Moyenne** = échec total mais récupérable, résultat incomplet, ou performance sensiblement
dégradée ; **Faible** = gêne locale, sans perte de données ; **Information** = comportement à
connaître.

| ID | Constat | Gravité | Preuve |
|---|---|---|---|
| CVT-01 | JPEG et AVIF convertis perdent leurs métadonnées EXIF (PNG les garde) | Élevée | Exécuté |
| CVT-02 | Un MP4 sous-titré (mov_text) échoue entièrement en MKV | Moyenne | Exécuté |
| CVT-03 | `parse_filters` ne lit aucun filtre avec FFmpeg 8.x : HDR dégradé, garde `bwdif` inopérante | Moyenne | Exécuté (parseur) + lecture |
| CVT-04 | Aucune accélération matérielle sous macOS (VideoToolbox) ni pour AMD (AMF) | Moyenne | Exécuté |
| CVT-05 | Les vidéos sont bridées à la moitié des cœurs par défaut (plafond 6 threads) | Moyenne | Mesuré |
| CVT-06 | AVIF→AVIF, HEIC→HEIC et WebM→WebM sont copiés même si la qualité change | Moyenne | Exécuté (logique) |
| CVT-07 | Images animées : APNG échoue, WebP animé indécodable, seuls GIF/TIFF sont copiés | Faible | Exécuté |
| CVT-08 | Les images ne sont pas vérifiées après encodage (taille > 0 seulement) | Faible | Lecture |
| CVT-09 | Le manifeste n'est écrit qu'en fin de lot | Faible | Lecture |
| CVT-10 | `path_key` est sensible à la casse sous macOS : doublons possibles | Faible | Exécuté |
| CVT-11 | Borne Pillow de 250 Mpx, globale, avec 4 décodages simultanés possibles | Faible | Lecture + calcul |
| CVT-12 | L'annulation n'interrompt ni Pillow ni `shutil.copy2` | Faible | Lecture |
| CVT-13 | Aucune garde si le dossier de sortie est dans un dossier source | Faible | Lecture |
| CVT-14 | Les coordonnées GPS des vidéos sont perdues (la date est conservée) | Information | Exécuté |
| CVT-15 | Pas d'option « retirer les métadonnées » ; Takeout réinjecte le GPS par défaut | Information | Lecture |
| CVT-16 | Les profils audio ne gardent que la première piste ; les autres sont perdues | Moyenne | Lecture |

### CVT-01 — Perte silencieuse des métadonnées EXIF (JPEG et AVIF)

**Constat.** `build_command` ajoute `-map_metadata 0` (`engine.py:959`), mais l'écriveur d'images de
FFmpeg (`image2`) ne produit pas d'item EXIF pour AVIF ni pour JPEG : les métadonnées ne suivent
pas. (Le muxeur PNG, lui, écrit un chunk `eXIf`.) La recopie ExifTool n'existe que pour les images
développées par Pillow (`workers.py:794`, `_copy_metadata`).

**Mesure.** JPEG source avec `DateTimeOriginal = 2019:07:14 20:45:00`,
`GPSLatitude = 48.8584 N`, `GPSLongitude = 2.2945 E`, `Make = Apple` :
- sortie AVIF (25 Ko) : **aucune** de ces valeurs ;
- sortie JPEG (447 Ko) : **aucune** ;
- sortie PNG : date et GPS lisibles (groupe `ExifIFD` : FFmpeg écrit un chunk `eXIf`).
ExifTool sait pourtant écrire ces champs dans un AVIF : `exiftool -DateTimeOriginal=… -GPSLatitude=…
-GPSLongitude=… avif` → relus correctement (code 0).

**Impact.** Une conversion vers AVIF (profil par défaut) ou JPEG, hors Takeout, perd la date de
prise de vue, l'appareil, l'objectif, l'auteur et la position. C'est une perte définitive et
silencieuse : l'état affiche « Terminé » et le résumé ne mentionne rien. Le résumé de fin ne compte
« métadonnées d'origine recopiées » que pour les images Pillow ; rien n'annonce cette perte pour un
JPEG standard. Le PNG, lui, conserve l'EXIF.

**Correctif proposé.** Après chaque encodage d'image, appliquer `metadata_copy_args()` (déjà écrit,
`engine.py`) à la sortie, en excluant `Orientation`, dimensions et miniature ; sinon, avertir dans
l'interface. Le coût est un appel ExifTool par fichier (PERF-106 déjà documenté : un processus par
fichier), donc prévoir un mode groupé ou un traitement par lot ExifTool.

---

### CVT-02 — MP4 sous-titré (mov_text) : échec total en MKV

**Constat.** Le profil `video_mkv_h264` déclare `sub_codec="copy"` ; `build_command` émet
`-c:s copy` (`engine.py:953`) pour toute piste texte. Matroska ne sait pas héberger `mov_text`.

**Mesure.** MP4 H.264 + AAC + une piste `mov_text` → conversion MKV :
```
[matroska] Subtitle codec mov_text (94213) is not supported.
Could not write header (incorrect codec parameters ?): Function not implemented
Nothing was written into output file…
```
Code retour **178**, sortie vide, état `Erreur`. La même source en MP4 (`video_mp4_h264`) réussit
(code 0, sous-titre conservé). En remplaçant `-c:s copy` par `-c:s srt`, le MKV réussit (code 0,
piste `subrip`) : le correctif tient en une ligne.

**Impact.** Un fichier entier n'est pas converti à cause d'un sous-titre. Le cas est réaliste : un
MP4 peut porter une piste `mov_text` (export, muxage, sous-titres ajoutés par un lecteur). Aucune
donnée n'est perdue puisque rien n'est produit, et le profil MP4 reste disponible : l'échec est
récupérable, d'où la gravité « Moyenne ». À noter aussi : les sous-titres image (PGS, VobSub,
DVB) sont écartés dès la sonde (`BITMAP_SUBS`) et n'apparaissent pas dans la sortie, sans message.

**Correctif proposé.** Choisir le codec de sous-titre selon le conteneur cible (Matroska : `srt` ou
`ass` pour le texte ; WebM : `webvtt` ; MP4 : `mov_text`), ou ne copier que les codecs que le
conteneur accepte, ou renoncer aux sous-titres en dernier recours **avec un avertissement**. Un
essai de repli automatique (comme pour l'audio) éviterait l'échec complet.

---

### CVT-03 — `parse_filters` ne lit plus rien avec FFmpeg 8.x

**Constat.** `probe.parse_filters` n'accepte que les lignes dont le champ d'options fait exactement
**3 caractères** (`len(parts[0]) == 3`, `probe.py:123`). FFmpeg 8.1.1 imprime des options de
**2 caractères** (` TS bwdif …`, ` .. format …`).

**Mesure.** 481 lignes de filtres, **0 filtre détecté**. Conséquences :
- `_available_filters()` renvoie `None` (un ensemble vide est faux) ;
- `_has_bwdif()` renvoie **True** sans preuve : l'avertissement « ce FFmpeg n'expose pas bwdif »
  ne peut plus se déclencher ; sur un FFmpeg sans bwdif, chaque vidéo échouerait avec
  « No such filter: 'bwdif' » au lieu d'être désactivée d'emblée ;
- `hdr_to_sdr_filter(…, None)` prend le repli `colorspace` et n'utilise **jamais** la chaîne
  zscale + tonemap Hable, même quand ces filtres existent : HDR moins fidèle.
Le test `test_hlg_detected_and_filters` utilise une sortie au format 3 caractères (`T..`, `.S.`) :
il protège l'ancien format, pas celui de FFmpeg 8.

**Impact.** Qualité HDR dégradée sur les FFmpeg récents, filet de sécurité du désentrelacement
inopérant. Aucune perte de données.

**Correctif proposé.** Accepter 2 **ou** 3 caractères (ou tester `parts[2]` contenant `->` et
`len(parts[0]) in (2, 3)`), et ajouter un test avec une sortie FFmpeg 8 réelle.

---

### CVT-04 — Pas d'accélération matérielle sous macOS ni pour AMD

**Constat.** `HARDWARE_ENCODERS` ne connaît que `nvenc`, `qsv` et `vaapi` (`engine.py:407`) ;
`HARDWARE_NAMES` de la fenêtre n'en liste pas d'autres. FFmpeg expose pourtant
`h264_videotoolbox`, `hevc_videotoolbox` (macOS) et les encodeurs AMF (AMD, Windows).

**Mesure.** Sur ce Mac, `hardware_backends()` renvoie `[]` alors que FFmpeg 8.1.1 liste
`h264_videotoolbox` et `hevc_videotoolbox`. Aucun profil GPU n'est proposé : tout passe par le
processeur. Les profils AV1 NVENC/QSV/VA-API restent masqués sans le matériel correspondant.

**Impact.** Sur macOS (Intel comme Apple Silicon), l'utilisateur n'a aucun moyen d'utiliser le
moteur vidéo du système ; sur Windows AMD, pas d'AMF. Les conversions H.264 et H.265 restent sur le
processeur (38,5 s et 132,1 s pour 10 s de 1080p sur cette machine). VideoToolbox n'encode pas
l'AV1 : le profil AV1 resterait logiciel.

**Correctif proposé.** Ajouter VideoToolbox (H.264/H.265) et AMF, avec le même test de démarrage
que NVENC/QSV (`build_hardware_probe_command`), et les marquer indisponibles si le pilote ne répond
pas.

---

### CVT-05 — Threads vidéo bridés par défaut

**Constat.** En mode automatique, `_share_cores` remplace `threads = 0` par
`default_video_threads()` = `max(2, min(6, cœurs // 2))` (`advanced.py:250`, `workers.py:309`).
Sur cette machine (4 threads) : **2 threads** par vidéo, alors qu'aucune vidéo ne tourne en parallèle.

**Mesure.** x264 720p medium : **9,53 s** avec les threads par défaut de FFmpeg, **11,27 s** avec
`-threads 2`, soit **18 % plus lent**. Le plafond de 6 threads plafonne aussi les machines à
16 cœurs et plus, où l'écart serait bien plus grand.

**Impact.** 18 % plus lent ici, sur 4 threads ; l'effet croît avec le nombre de cœurs, le plafond
étant de 6 threads, mais il n'a pas été mesuré au-delà. L'utilisateur peut corriger à la main
(réglage Threads) ; le défaut reste sous-optimal.

**Correctif proposé.** Laisser `threads = 0` (FFmpeg choisit) quand un seul fichier vidéo tourne ;
ne partager les cœurs que lorsque `parallel_video > 1` ou qu'un encodage matériel tourne en parallèle.

---

### CVT-06 — Le « déjà au format » ignore la qualité demandée

**Constat.** `is_passthrough` (`engine.py:540`) copie un AVIF vers un profil AVIF, un HEIC vers
HEIC, et un WebM AV1 (audio Opus) vers WebM AV1 **sans regarder les réglages**. Une source AVIF
avec CRF 20 demandé est copiée telle quelle.

**Mesure (logique).** `is_passthrough(photo.avif, image_avif CRF 20)` → `True`. Le fichier produit
est identique à la source, alors que l'empreinte enregistrée dans le manifeste décrit CRF 20 : le
manifeste affirme un réglage que les octets ne portent pas.

**Impact.** L'utilisateur qui augmente la qualité sur des fichiers déjà AVIF/WebM n'obtient aucun
changement, sans message. Le manifeste devient trompeur pour un passage ultérieur.

**Correctif proposé.** Ne copier que si le manifeste indique que la sortie a été produite avec la
même empreinte ; sinon ré-encoder (ou proposer « Ne pas ré-encoder les formats déjà finaux »,
coché par défaut).

---

### CVT-07 — Images animées : APNG en échec, WebP animé non décodé

**Constat.** `is_multiframe` ne couvre que `.gif`, `.tif`, `.tiff` (`imaging.py:16`). Un APNG
(`.png` animé) et un WebP animé passent par l'encodage d'image, avec `-frames:v 1`
(`engine.py:934`).

**Mesure.**
- APNG 2 images (320 × 240) → **code 234**, sortie vide :
  `Svt[error]: The maximum allowed frame rate is 240 fps`. La source déclare un rythme élevé
  (images à 100 ms) et SVT-AV1 refuse. Avec `-r 1`, la conversion réussit (code 0).
- WebP animé → **code 69** : le décodeur WebP de ce FFmpeg ne lit pas l'animation
  (`image data not found`).
- GIF animé → copié tel quel (comportement correct).

**Impact.** Ces deux formats échouent proprement (aucune perte, l'original reste), mais l'échec est
incompréhensible pour l'utilisateur et incohérent avec le traitement des GIF. Un APNG converti avec
`-r 1` perdrait de toute façon son animation : la copie est la bonne réponse.

**Correctif proposé.** Étendre `MULTIFRAME_EXTS` à `.png` et `.webp` en interrogeant Pillow
(`n_frames > 1`) et copier ces fichiers, comme les GIF/TIFF. Ajouter `-r 1` aux commandes d'image
pour immuniser l'encodage contre un rythme déclaré hors limites.

---

### CVT-08 — Les images ne sont pas vérifiées après encodage

**Constat.** `_check_output` (ffprobe, durée, lisibilité) n'est appelé que pour les flux
(`workers.py:1092`) ; `VERIFY_PROBE_EXTS` exclut les images (`workers.py:170`) et `_finish` ne
contrôle que `size > 0` (`workers.py:1137`). « Vérifier la sortie » compare leur taille au
manifeste mais ne les décode pas.

**Impact.** Une image tronquée mais non vide serait comptée « Terminé ». Le risque est faible
(publication atomique après succès de FFmpeg), mais il n'existe aucun contrôle de décodage.

**Correctif proposé.** Pour les formats qu'il sait ouvrir, valider la sortie avec Pillow
(`Image.open(...).verify()`), ou le faire dans « Vérifier la sortie » quand Pillow est présent.

---

### CVT-09 — Le manifeste n'est écrit qu'en fin de lot

**Constat.** `_save_manifests` est appelé dans le `finally` du lot (`workers.py:700`). Un arrêt
brutal ne laisse donc aucune entrée pour les fichiers déjà produits.

**Impact.** Au passage suivant, une sortie existante sans entrée de manifeste est déclarée
« Déjà converti » (`_already_done`, `engine.py:640`) sans vérification de contenu. La fenêtre est
étroite (les fichiers finaux ne sont publiés qu'après un encodage réussi), mais une taille
anormale ne sera pas signalée.

**Correctif proposé.** Mettre à jour le manifeste après chaque fichier (écriture atomique déjà
disponible) ou, à défaut, consigner la taille de chaque sortie dans un journal d'étape.

---

### CVT-10 — Casse des chemins sous macOS

**Constat.** `path_key` utilise `os.path.normcase` (`engine.py:260`), qui est l'identité sous
POSIX. APFS est insensible à la casse par défaut.

**Mesure.** `path_key("A/B.JPG") != path_key("A/b.jpg")` sous macOS. Déjà signalé dans
`COMPATIBILITE.md` (M5).

**Impact.** Le même dossier ajouté sous deux orthographes (`Photos` et `photos`) est scanné deux
fois : les fichiers sont convertis deux fois, la seconde sortie recevant `__1`. Sur un volume
sensible à la casse, `Photo.jpg` et `photo.jpg` sont deux fichiers distincts et légitimes ; sur
APFS ils ne peuvent pas coexister. Aucune perte : `publish_no_replace` protège l'existant.

**Correctif proposé.** `casefold()` sur `darwin` et `win32` pour `path_key` (et pour le suivi de
file de la fenêtre).

---

### CVT-11 — Borne mémoire Pillow large et globale

**Constat.** `MAX_IMAGE_PIXELS = 250_000_000` est appliqué à `PIL.Image` pour tout le processus
(`imaging.py:20-27`). En mode automatique, plusieurs images sont décodées en même temps.

**Calcul.** Une image de 250 Mpx en RGB occupe ~750 Mo, plus le PNG temporaire ; quatre décodages
simultanés dépassent 3 Go sur une machine de 8 Go. Le garde mémoire vérifie la RAM **avant** chaque
fichier, pas pendant les décodages simultanés, et ne s'applique pas à la phase Pillow elle-même.

**Impact.** Un fichier piégé (PNG énorme et très compressé) peut provoquer un échange massif, un
ralentissement général ou un arrêt du processus. La limite protège d'un cas pire mais reste haute.

**Correctif proposé.** Descendre la borne (100 Mpx couvre les plus grands capteurs), libérer les
buffers explicitement (`del im`), limiter le parallélisme des images qui passent par Pillow, ou
décoder dans un sous-processus.

---

### CVT-12 — Annulation non interruptible pendant Pillow et les copies

**Constat.** `prepare_png`, `save_heic` et `shutil.copy2` sont appelés sans point d'annulation ; les
processus FFmpeg, eux, sont tués immédiatement.

**Impact.** Sur une image RAW de 60 Mpx ou une copie de plusieurs Go, « Annuler » peut attendre
plusieurs secondes à dizaines de secondes. Aucune perte : les fichiers en cours ne sont pas publiés.

**Correctif proposé.** Copie par blocs avec `check_cancelled()` entre les blocs ; vérification entre
le développement et l'écriture HEIC (déjà présente) et après l'ouverture Pillow.

---

### CVT-13 — Dossier de sortie dans un dossier source

**Constat.** Aucun contrôle ne compare le dossier de sortie aux racines ajoutées (seule la clé du
manifeste est confinée). Par défaut la sortie est un dossier voisin (`<source>_Converted`), donc le
cas demande un choix manuel.

**Impact.** Si l'utilisateur choisit « Photos » comme sortie en convertissant « Photos », les
sorties se placent à côté des sources ; au passage suivant, elles sont scannées comme des entrées et
dupliquées sous `photo__1.avif`, sans nichage. Si la sortie est un **sous-dossier** (`Photos/out`),
le second passage la rescanne et la sortie se niche (`Photos/out/out/…`). Dans les deux cas :
travail et espace disque inutiles.

**Correctif proposé.** Avertir (ou refuser) quand `out_dir` est égal à, ou contenu dans, une racine
analysée.

---

### CVT-14 — Les coordonnées GPS des vidéos sont perdues

**Constat.** `-map_metadata 0` reporte la date de création, mais l'atome QuickTime de position
n'est pas recopié par FFmpeg.

**Mesure.** MP4 source avec `CreateDate = 2019:07:14 20:45:00` et
`GPSCoordinates = 48.8584 N, 2.2945 E` → sortie H.264 MP4 : `CreateDate` conservée,
`GPSCoordinates` **absente**.

**Impact.** Information de lieu perdue pour les vidéos. La date, elle, est conservée (et la date
Takeout est réinjectée quand un JSON existe).

**Correctif proposé.** Le documenter, ou recopier les balises de position QuickTime via ExifTool
quand l'option Takeout est active (la même mécanique que pour les images).

---

### CVT-15 — Pas d'option « retirer les métadonnées »

**Constat.** Aucun réglage ne supprime les métadonnées. L'option Takeout (activée par défaut)
réinjecte date **et position GPS** dans les fichiers produits lorsqu'un JSON compagnon existe.

**Impact.** Utile pour reconstruire une photothèque, mais surprenant pour un partage : un fichier
converti peut porter la position exacte alors que la source n'avait que le JSON. Aucun message ne le
signale.

**Recommandation.** Une case « Retirer les métadonnées (GPS, appareil) » et une note dans le manuel
suffiraient ; ce n'est pas un défaut de sécurité, seulement un choix à rendre visible.

---

### CVT-16 — Les profils audio ne gardent qu'une piste

**Constat.** Pour un profil audio, `build_command` mappe `-map 0:a:0` (`engine.py:958`) : seule la
première piste est convertie. Les sorties vidéo, elles, mappent toutes les pistes audio décodables.

**Impact.** Un MKA, un MKV ou un MP4 de concert avec plusieurs pistes (VF, VO, commentaire) perd
silencieusement toutes les pistes sauf la première. La sortie est comptée « Terminé » et aucun
message ne le signale. C'est la même famille de défaut que CVT-01 : une donnée absente sans
avertissement.

**Correctif proposé.** Mapper toutes les pistes lorsque le conteneur de sortie le permet (MKA, M4A),
et avertir quand il ne le permet pas (MP3, FLAC) ; ou produire un fichier par piste. Un simple
compteur « n pistes ignorées » dans le résumé suffirait déjà à rendre la perte visible.

---

## 8. Dépendance à FFmpeg et au matériel

Convert hérite de toutes les limites du FFmpeg installé. Sur cette machine (FFmpeg 8.1.1 local,
192 encodeurs), **5 profils sur 40 sont indisponibles** faute d'encodeur :

| Profil | Encodeur manquant |
|---|---|
| WebP | `libwebp` |
| JPEG XL | `libjxl` |
| JPEG 2000 | `libopenjpeg` |
| Theora (OGV) | `libtheora`, `libvorbis` |
| Vorbis (OGG) | `libvorbis` |

Le comportement est correct : le profil est marqué « indisponible » avec la raison, et le départ est
bloqué avec un message explicite (`profile_unavailable_reason`, `missing_encoder_message`). C'est un
point fort de dégradation propre. En revanche, l'utilisateur découvre ces manques **au moment du
départ**, pas à la lecture de la liste.

Trois fonctions de premier plan dépendent aussi du build :
- **désentrelacement** : nécessite `bwdif` (présent ici) ; sans lui, le garde devrait désactiver
  proprement, mais CVT-03 le rend inopérant avec FFmpeg 8.x ;
- **tone-mapping HDR** : `zscale` + `tonemap` pour la chaîne de qualité, sinon repli `colorspace`
  (présent ici). Avec CVT-03, le repli est toujours choisi sur FFmpeg 8.x ;
- **AV1 de moins de 64 px** : le repli sur `libaom-av1` (`engine.py:370`) est inopérant sans
  `libaom`, absent ici ; ces fichiers restent confiés à SVT-AV1, qui peut les refuser.

Les paquets livrés embarquent FFmpeg (voir BUILD.md), ce qui réduit ces manques pour l'utilisateur
final sans les garantir ; l'audit porte donc surtout sur l'installation depuis les sources et le
mode « FFmpeg du système ».

---

## 9. Recommandations priorisées

| Priorité | Action | Constat |
|---|---|---|
| **P0** | Recopier les métadonnées EXIF de la source vers toute image produite (ExifTool), ou avertir explicitement — **Fait (§12)** | CVT-01 |
| **P0** | Choisir le codec de sous-titre selon le conteneur, avec repli automatique — **Fait (§12)** | CVT-02 |
| **P1** | Corriger `parse_filters` (options à 2 ou 3 caractères) et tester avec FFmpeg 8 — **Fait (§12)** | CVT-03 |
| **P1** | Ajouter `-r 1` aux images et traiter APNG/WebP animés comme les GIF — **Fait (§12)** | CVT-07 |
| **P1** | Ajouter VideoToolbox et AMF aux profils matériels — **Fait : VideoToolbox (§13) et AMF (§14)** | CVT-04 |
| **P1** | Ne pas ré-encoder silencieusement un AVIF/HEIC/WebM quand la qualité change — **Fait (§12)** | CVT-06 |
| **P1** | Mapper toutes les pistes audio, ou signaler celles qui sont ignorées — **Fait (§12, §13)** | CVT-16 |
| **P2** | Laisser les threads vidéo à « auto » quand un seul fichier tourne — **Fait (§13)** | CVT-05 |
| **P2** | Vérifier les images après encodage (Pillow) — **Fait (§12)** | CVT-08 |
| **P2** | Écrire le manifeste au fil de l'eau — **Fait (§13)** | CVT-09 |
| **P2** | `casefold()` des chemins sous macOS/Windows — **Fait (§13)** | CVT-10 |
| **P2** | Baisser la borne Pillow et limiter le parallélisme des décodes — **Fait (§14)** | CVT-11 |
| **P3** | Rendre l'annulation interruptible pendant Pillow et les copies — **Fait (§13)** | CVT-12 |
| **P3** | Avertir si la sortie est dans une source — **Fait (§13)** | CVT-13 |
| **P3** | Documenter la perte GPS vidéo et proposer « retirer les métadonnées » — **Fait (§13, §14)** | CVT-14, CVT-15 |

Les quatre premiers points couvrent l'essentiel du risque utilisateur : perte de métadonnées,
échec d'un fichier entier, qualité HDR et images animées. **Toutes les recommandations du §9
sont désormais traitées** ; la dernière passe est au §14.

---

## 10. Protocole de reproduction

Les contrôles ci-dessous décrivent l'état **avant** les correctifs du §12. Ils servent à reproduire
les défauts de l'audit, pas à vérifier le code actuel.

```bash
# 1. Tests du module (Qt hors écran, FFmpeg réel)
QT_QPA_PLATFORM=offscreen python -m pytest tests/convert -q

# 2. Analyse statique
python -m ruff check azimut/modules/convert azimut/core

# 3. Médias de mesure (dans un dossier temporaire, jamais dans le dépôt)
mkdir -p /tmp/azimut-bench/media && cd /tmp/azimut-bench/media
ffmpeg -y -f lavfi -i "testsrc2=s=800x600" \
  -filter_complex "[0:v]format=rgb24,noise=alls=12:allf=t+u,gblur=sigma=0.4,scale=3000:2000:flags=lanczos[v]" \
  -map "[v]" -frames:v 1 -q:v 2 photo.jpg
ffmpeg -y -f lavfi -i "testsrc2=s=1920x1080:r=30:d=10" -f lavfi -i "sine=frequency=440:duration=10" \
  -c:v libx264 -preset veryfast -crf 20 -c:a aac -shortest clip1080.mp4
ffmpeg -y -f lavfi -i "sine=frequency=220:duration=60:sample_rate=44100" -ac 2 -c:a pcm_s16le audio.wav

# 4. Mesure : construire les commandes avec azimut.modules.convert.engine.build_command
#    (le script de mesure utilisé pour ce rapport est resté hors du dépôt).
```

Contrôles ciblés utilisés dans ce rapport :

```bash
# CVT-01 : métadonnées perdues
exiftool -q -overwrite_original -DateTimeOriginal="2019:07:14 20:45:00" \
  -GPSLatitude=48.8584 -GPSLatitudeRef=N -GPSLongitude=2.2945 -GPSLongitudeRef=E photo.jpg
# convertir en AVIF avec le profil image_avif, puis :
exiftool -s -DateTimeOriginal -GPSLatitude -GPSLongitude sortie.avif   # → vide

# CVT-02 : MP4 + mov_text → MKV
ffmpeg -i base.mp4 -i subs.srt -map 0 -map 1 -c copy -c:s mov_text subsrc.mp4
# build_command(video_mkv_h264, probe=…) → code 178, « mov_text … is not supported »

# CVT-03 : filtres FFmpeg 8
ffmpeg -hide_banner -filters | grep bwdif
python -c "import subprocess; from azimut.modules.convert.probe import parse_filters; \
print(len(parse_filters(subprocess.run(['ffmpeg','-filters'],capture_output=True,text=True).stdout)))"   # → 0

# CVT-07 : APNG
python -c "from PIL import Image; a=Image.new('RGB',(320,240),'red'); b=Image.new('RGB',(320,240),'blue'); \
a.save('/tmp/a.png', save_all=True, append_images=[b], duration=100, loop=0)"
# conversion AVIF → code 234 ; avec -r 1 → code 0
```

---

## 11. Ce qui n'a pas été vérifié

- Aucun lancement de l'application empaquetée (DMG, AppImage, `.deb`, installeur Windows) ; l'audit
  porte sur le code et les commandes FFmpeg, pas sur l'installateur.
- Aucun encodeur matériel réel (NVENC/QSV/VA-API/VideoToolbox) : la machine n'en a pas. Les profils
  GPU sont donc jugés par lecture et par le test de démarrage, pas par une conversion GPU.
- Aucun contenu HDR réel : le chemin HDR est jugé par le code et la présence des filtres.
- Aucun lot de 100 000 fichiers, aucun lecteur réseau (SMB/NFS), aucun chemin Windows > 260
  caractères, aucun volume exFAT.
- Le remplacement d'un fichier tiers de même taille (risque résiduel 3) n'a pas été exécuté.
- Les mesures de temps sont uniques, sur une machine volontairement modeste ; elles ne constituent
  pas un banc de référence.

---

## 12. Correctifs appliqués (14 décembre 2026)

Défauts corrigés dans cette passe, avec leur preuve. Les autres constats restent ouverts.

| Constat | Correctif | Preuve |
|---|---|---|
| CVT-01 | Après l'encodage et **avant la publication**, ExifTool recopie les métadonnées de la source dans les sorties JPEG, AVIF, WebP, JXL, JP2 et TIFF (`engine.carries_exif`, `workers._convert_image`). L'orientation et les dimensions restent exclues ; la taille contrôlée et comptée inclut les métadonnées | Bout en bout : JPEG avec GPS, date et modèle → AVIF et → TIFF ; les trois valeurs sont relues dans chaque sortie |
| CVT-02 | En MKV, chaque sous-titre texte est copié s'il est compatible, sinon converti en SRT (`-c:s:n`). Le profil MP4 ne change pas | Test unitaire de la commande + conversion réelle MP4 `mov_text` → MKV avec sous-titre |
| CVT-03 | `parse_filters` accepte les drapeaux de 2 ou 3 caractères (FFmpeg 7 et 8) | Test unitaire au format « TS bwdif » ; la liste réelle n'est plus vide |
| CVT-06 | La copie « déjà au format » n'a lieu que si tous les réglages de sortie sont ceux du profil d'origine (`advanced.settings_are_default`, threads exclus). `initial_state` et `plan_jobs` utilisent le même prédicat, et une copie obsolète est remplacée au lieu de créer un doublon | Test unitaire : AVIF CRF 20 ré-encodé, AVIF par défaut copié, état « Encodeur manquant » sans encodeur |
| CVT-07 | PNG, WebP et AVIF animés sont détectés par Pillow et copiés tels quels, au lieu d'être encodés en une seule image | Test unitaire APNG/WebP animé, et image fixe non détectée |
| CVT-08 | Chaque image produite est vérifiée par Pillow (`imaging.verify_image`) avant publication. Un fichier tronqué est rejeté ; un format sans plugin n'est pas bloqué | Test unitaire : PNG valide accepté, PNG tronqué rejeté ; conversions AVIF et TIFF réelles toujours acceptées |
| CVT-16 | Un profil audio qui reçoit plusieurs pistes garde la première, mais journalise « n piste(s) audio ignorée(s) » et l'inscrit dans le résumé | Bout en bout : MKA à 2 pistes → MP3, résumé « pistes audio ignorées : 1 » |

`pytest tests/convert -q` après correctifs : **267 réussis, 11 ignorés** ; `ruff` : aucune erreur.

Restent ouverts après cette passe : CVT-11 (borne Pillow), CVT-14 (GPS vidéo), CVT-15
(documentation). CVT-04, CVT-05, CVT-09, CVT-10, CVT-12 et CVT-13 sont traités au §13.
Depuis, CVT-15 est traité au §13 (ci-dessous), et le reste de CVT-04 (AMF), CVT-11 et CVT-14
au §14.

---

## 13. Deuxième passe (14 décembre 2026)

Suite des recommandations du §9.

| Demande | État | Détail |
|---|---|---|
| Profils VideoToolbox | Fait | H.264 et H.265 Apple, proposés seulement si FFmpeg les expose et si le test matériel de 512×512 réussit. VideoToolbox n'accepte pas `-q:v` : la qualité 0–100 devient un débit calculé sur la taille et le rythme de la source. `-allow_sw 1` couvre les vidéos de moins de 512 px. Mesuré : un clip 640×480 sort en H.264 lisible. AMF reste absent : aucun matériel Windows pour le valider. |
| Threads vidéo | Fait | Une vidéo non-AV1 laisse FFmpeg choisir ses threads (mesure antérieure : 18 % plus rapide que `-threads 2`). L'AV1 garde la borne mémoire. |
| Manifeste | Fait | Enregistré après chaque famille, plus seulement à la fin du lot. |
| Casse macOS | Fait | `path_key` replie la casse sous macOS. Compromis : un volume APFS sensible à la casse confondrait deux noms. |
| Sortie dans la source | Fait | Un avertissement dans le journal signale que les sorties seront rescannées. Pas de blocage : le choix reste possible. |
| Annulation des copies | Fait | Copie par blocs de 1 Mio, avec vérification de l'annulation entre chaque bloc. |
| Retirer les métadonnées | Fait | Case « Retirer les métadonnées » : `-map_metadata -1`, pas de réinjection Takeout, pas de copie ExifTool, copies désactivées. `strip_metadata` entre dans l'empreinte : une sortie déjà convertie est refaite. |
| Pistes audio multiples | Fait | MKA, M4A et MP4 mappent toutes les pistes ; MP3, FLAC, OGG et les autres conteneurs à une piste gardent la première avec un avertissement. |
| Tests et CI | Partiel | Test des deux formats de `ffmpeg -filters` et test de `publish_replacing`. Pas de matrice CI FFmpeg 7/8 : les runners n'en disposent pas ; le test de format couvre la régression. |
| Banc de mesure | Fait | `tools/bench_convert.py`, jeu rapide par défaut, `--full` pour les tailles de l'audit. |
| Aperçu | Fait | Bouton « Aperçu… » : nombre de sorties, taille des sources, espace libre, 40 premiers noms. La durée n'est pas estimée. |

`pytest tests/convert -q` : **283 réussis, 11 ignorés** en 337 s ; `ruff` : aucune erreur.

Le banc rapide donne, sur cette machine : AVIF 3,90 s, JPEG 0,37 s, H.264 0,22×, H.265 0,10×,
AV1 preset 8 0,19×, Opus 10,94×, MP3 9,76×.

---

---

## 14. Troisième passe (19 décembre 2026)

Derniers points du §9 : limite Pillow, GPS vidéo et profils AMD AMF.

| Demande | État | Détail |
|---|---|---|
| Profils AMD AMF (CVT-04) | Fait, non vérifié sur GPU réel | `HARDWARE_ENCODERS["amf"]` expose `h264_amf` et `hevc_amf` ; profils `video_mp4_h264_amf` et `video_mp4_h265_amf`, proposés seulement si FFmpeg expose l'encodeur et si la sonde matérielle 512×512 réussit. La qualité utilise `-rc cqp -qp_i/-qp_p` et le preset AMF (`speed`, `balanced`, `quality`). Preuves : commandes et sondes testées avec de faux encodeurs (`tests/convert/test_engine.py`, `test_advanced.py`, `test_restoration.py`) ; **aucun encodage réel sur carte AMD n'a pu être exécuté dans cet environnement Linux x86_64**. |
| Parallélisme Pillow (CVT-11) | Fait | `azimut/modules/convert/imaging.py` limite à deux opérations Pillow simultanées (`PILLOW_MAX_PARALLEL = 2`, `BoundedSemaphore`) : `prepare_png`, `save_heic`, `verify_image` et `is_multiframe`. La borne Pillow reste `Pillow>=13.0.0`. Test : `tests/convert/test_pillow_parallel.py` vérifie que le plafond de 2 est atteint et respecté avec des appels concurrents à `prepare_png` et `verify_image`. |
| GPS vidéo (CVT-14) | Fait (MP4/QuickTime) | Avant la publication, ExifTool recopie les balises de lieu de la source vers la sortie vidéo (`QuickTime:GPSCoordinates`, `Keys:GPSCoordinates`, `UserData:LocationInformation`, XMP GPS), uniquement pour les conteneurs `.mp4 .m4v .mov .m4a .qt` et si `strip_metadata` est désactivé. Une source sans lieu ne déclenche rien (détection « 0 image files updated ») ; un échec ExifTool est un avertissement non bloquant ; compteurs `_metadata_copied` / `_metadata_skipped`. MKV/WebM ne sont pas modifiables par ExifTool et restent hors de ce mécanisme. Si la sortie frôle la taille de la source, le garde anti-grossissement peut conserver l'original après l'ajout du GPS : comportement sûr, la source reste intacte. Tests : `tests/convert/test_location.py` (unités avec et sans GPS, échec ExifTool non bloquant, conversions réelles avec GPS et avec « Retirer les métadonnées »). |

---

## Annexe A — Résultats bruts

| Test | Code | Temps (s) | Entrée (Mo) | Sortie (Mo) |
|---|---|---:|---:|---:|
| AVIF CRF39 preset4 | 0 | 9,04 | 0,58 | 0,03 |
| AVIF CRF25 preset4 | 0 | 8,86 | 0,58 | 0,06 |
| WebP q80 | ≠0 | 0,36 | 0,58 | — |
| JPEG q3 | 0 | 0,61 | 0,58 | 0,45 |
| PNG niveau 6 | 0 | 3,37 | 0,58 | 1,66 |
| 4 AVIF séquentiels | 0 | 12,56 | — | — |
| 4 AVIF parallèles | 0 | 7,68 (30,3 s CPU) | — | — |
| H.264 CRF23 medium | 0 | 38,52 | 9,20 | 6,73 |
| H.265 CRF26 medium | 0 | 132,12 | 9,20 | 6,73 |
| AV1 preset 8 | 0 | 47,17 | 9,20 | 4,02 |
| AV1 preset 4 | 0 | 225,15 | 9,20 | 3,00 |
| FLAC niveau 5 | 0 | 0,90 | 10,58 | 0,74 |
| Opus 128k | 0 | 3,41 | 10,58 | 0,90 |
| MP3 192k | 0 | 3,97 | 10,58 | 1,44 |
| x264 720p, threads défaut | 0 | 9,53 | — | — |
| x264 720p, `-threads 2` | 0 | 11,27 | — | — |

Qualité des sorties AVIF mesurée contre la source JPEG (filtres `ssim` et `psnr` de FFmpeg) :
CRF 39 → SSIM 0,9815, PSNR 44,84 dB ; CRF 25 → SSIM 0,9856, PSNR 47,21 dB.

## Annexe B — Couverture de tests Convert

`tests/convert/` : 13 fichiers, 258 tests réussis, 11 ignorés (encodeurs ou formats absents de la
machine, notamment `pillow-heif`). Les fichiers couvrent : moteur et commandes, profils et
curseurs, audio robuste, dispositions de canaux, diagnostics, espace disque, bout en bout par
profil, extensions, noms hostiles, omission des JSON Takeout, progression, reprise et vérification.
`ruff` ne signale rien sur le module ni sur le cœur.

Les constats CVT-01, CVT-02 et CVT-07 ne sont couverts par aucun test : c'est par cette absence
qu'ils ont échappé à la suite existante.
