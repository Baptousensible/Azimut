# Composants tiers et licences

Azimut est distribué sous licence **GNU General Public License v3.0 ou ultérieure** (GPL-3.0-or-later).
Le texte intégral est dans `LICENSE`, à la racine du dépôt. Chaque paquet le joint (racine du produit
PyInstaller, `/usr/share/doc/azimut/LICENSE` pour Debian et RPM, page de licence de l'installeur
Windows, `Contents/Resources/LICENSE` du bundle macOS).

Le tableau ci-dessous récapitule les composants tiers embarqués ou utilisés par Azimut, d'après les
licences annoncées publiquement par leurs projets amont. Les sources exactes et les empreintes des
binaires tiers (FFmpeg, FFprobe, ExifTool, Perl) figurent dans `BINARIES-SOURCES.txt`, généré par
`packaging/fetch_binaries.py` et joint aux paquets. Ce document n'est pas un avis juridique : pour une
diffusion particulière, vérifiez les textes de licence amont.

| Composant | Rôle | Licence annoncée | Remarque |
|---|---|---|---|
| Qt / PySide6 (Qt for Python) | Interface | LGPL v3 (ou GPL v3 / commerciale) | Respecter les obligations LGPL (relink, texte de licence) pour le paquet distribué. |
| Pillow | Lecture/écriture d'images | MIT-CMU (HPND) | |
| cryptography | Vérification Ed25519 des mises à jour | Apache-2.0 ou BSD-3-Clause | embarqué par PyInstaller ; aucun service payant |
| packaging | Comparaison des versions PEP 440 | Apache-2.0 ou BSD-2-Clause | |
| pillow-heif | HEIC/HEIF | BSD-3-Clause | inclus par défaut ; embarque libheif (LGPL v3) |
| rawpy | RAW | MIT | inclus par défaut ; embarque LibRaw (LGPL v2.1 ou CDDL v1.0) |
| send2trash | Corbeille système | BSD-3-Clause | inclus par défaut |
| psutil | Garde-fou mémoire | BSD-3-Clause | inclus par défaut |
| Extension native `azimut._native` (Rust) | Accélérateur optionnel (hachage, sondes, inventaire) | GPL-3.0-or-later (code Azimut, `native/azimut_core/Cargo.toml`) | Dépendances Rust : `pyo3`, `pyo3-build-config`, `pyo3-ffi`, `pyo3-macros`, `pyo3-macros-backend` (MIT ou Apache-2.0), `blake2b_simd` (MIT), `libc` (MIT ou Apache-2.0) et crates transitives listées dans `native/azimut_core/Cargo.lock` (MIT/Apache-2.0, `target-lexicon` sous Apache-2.0 WITH LLVM-exception). |
| PyInstaller (construction) | Paquets | GPL v2+ avec exception de distribution | L'exception autorise la redistribution du paquet sous une autre licence. |
| FFmpeg (binaire embarqué) | Conversion audio/vidéo/image | **GPL** (builds BtbN pour Windows x64 et Linux, System233 pour Windows ARM64, Martin Riedl pour macOS) | Les builds embarqués sont GPL (x264, x265, etc.) ; leurs sources sont indiquées dans `BINARIES-SOURCES.txt`. |
| ExifTool | Métadonnées | Licence Perl (Artistic ou GPL) | |
| Perl portable (relocatable-perl) | Exécute ExifTool sous Linux/macOS | Licence Perl (Artistic ou GPL) | |
| Papicons | Icônes de l'interface (thème historique) | MIT (Association Papillon) | Voir `azimut/resources/icons/`. |
| Solar (480 Design, via icons-d2) | Icônes de l'interface (thème « Solar », style Bold) | **CC BY 4.0** (attribution obligatoire) | Voir `azimut/resources/icons_solar/` : `README.md` (attribution) et `LICENSE-CC-BY-4.0.txt` livrés avec l'application. |
| Vadivam (Praveen Juge, via icons-d2) | Icônes de l'interface (thème « Vadivam ») | MIT | Voir `azimut/resources/icons_vadivam/`, notamment `LICENSE-Vadivam.txt` livré avec l'application. |
| lucide-animated (pqoqubbw/icons) | Icônes de l'interface (thème « Lucide Animées ») | MIT | Voir `azimut/resources/icons_animated/`, notamment `LICENSE-lucide-animated.txt` livré avec l'application. |
| Azimut Brand (dérivé renommé de Montserrat ExtraBold 9.000) | Police du lettrage de l'en-tête | SIL Open Font License 1.1 | Fichier `AzimutBrand-ExtraBold.ttf` dans `azimut/resources/fonts/` : seule la table `name` est modifiée (famille « Azimut Brand »), glyphes et version 9.000 de l'amont inchangés ; licence `OFL.txt` jointe. Le copyright amont ne déclare pas de *Reserved Font Name*. |
| Azimut Sans (dérivé renommé de Noto Sans 2.008 : Regular, Medium, SemiBold, Bold) | Police d'interface par défaut | SIL Open Font License 1.1 | Fichiers `AzimutSans-*.ttf` dans `azimut/resources/fonts/` : table `name` modifiée (famille « Azimut Sans ») et table `STAT` retirée pour éviter une mauvaise interprétation de DirectWrite ; glyphes et version 2.008 de `notofonts/noto-fonts` (`unhinted/ttf/NotoSans/`) inchangés ; licence `OFL-NotoSans.txt` jointe. Aucun *Reserved Font Name*. |
| Azimut Mono (dérivé renommé de Noto Sans Mono 2.007, Regular) | Police à chasse fixe (journaux, diagnostics, aperçus texte) | SIL Open Font License 1.1 | Fichier `AzimutMono-Regular.ttf` dans `azimut/resources/fonts/` : seule la table `name` est modifiée (famille « Azimut Mono »), glyphes et version 2.007 inchangés ; licence `OFL-NotoSansMono.txt` jointe. Aucun *Reserved Font Name*. |
| Azimut Sans Arabic (Noto Sans Arabic 2.009), Azimut Sans Hebrew (Noto Sans Hebrew 3.000), Azimut Sans Devanagari (Noto Sans Devanagari 2.002), dérivés renommés Regular | Repli des écritures arabes, hébraïques et devanagari | SIL Open Font License 1.1 | Fichiers `AzimutSansArabic-Regular.ttf`, `AzimutSansHebrew-Regular.ttf` et `AzimutSansDevanagari-Regular.ttf` dans `azimut/resources/fonts/` : seule la table `name` est modifiée, glyphes et versions de `notofonts/noto-fonts` (`unhinted/ttf/`) inchangés ; licences `OFL-NotoSansArabic.txt`, `OFL-NotoSansHebrew.txt` et `OFL-NotoSansDevanagari.txt` jointes. Aucun *Reserved Font Name*. |

Les sources et empreintes des binaires embarqués sont listées dans `BINARIES-SOURCES.txt`, généré par
`packaging/fetch_binaries.py` à la construction du paquet.

Les textes intégraux des licences des icônes sont livrés dans
`azimut/resources/icons_animated/LICENSE-lucide-animated.txt`,
`azimut/resources/icons_solar/LICENSE-CC-BY-4.0.txt` et
`azimut/resources/icons_vadivam/LICENSE-Vadivam.txt` ; ces fichiers sont embarqués par
PyInstaller et repris dans les données du paquet Python. Le thème Solar (CC BY 4.0) impose aussi
l'attribution à 480 Design et la mention de modification par icons-d2, reproduite dans
`azimut/resources/icons_solar/README.md` et dans le README du projet. Les builds PyInstaller
copient également `LICENSE` et le présent fichier à la racine du produit (ou dans
`Contents/Resources` pour le bundle macOS), et les paquets Debian/RPM les installent dans
`/usr/share/doc/azimut`.
