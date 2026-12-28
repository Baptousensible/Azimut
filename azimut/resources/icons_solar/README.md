# Icônes Solar (style Bold)

Ce dossier contient le thème d'icônes **Solar** d'Azimut, proposé dans **Préférences →
Apparence → Icônes** et dans l'accueil. Les fichiers viennent de
**[icons-d2](https://github.com/godwin159/icons-d2)** (commit `8ba284d`), qui reprend et
convertit les icônes **Solar** de **480 Design** (https://www.figma.com/community/file/1166831539721848736)
sous licence **CC BY 4.0** (texte intégral dans `LICENSE-CC-BY-4.0.txt`).

## Pourquoi le style Bold

Solar propose plusieurs styles (Linear, Bold, Outline, Broken, Duotone…). Azimut retient
**Bold** : ses formes pleines restent nettes aux petites tailles (16–20 px) de l'interface,
comme Papicons, et gardent une graisse homogène avec les autres thèmes. L'option « Vadivam »
couvre le rendu au trait.

À l'affichage, Azimut réduit le dessin Solar à 91 % (`_PACK_DRAW_SCALE` dans
`azimut/ui/icons.py`) : le style Bold occupe presque toute la grille 24 × 24 et, sans ce
facteur, il paraissait plus gros que Papicons à côté du texte. Les fichiers SVG du dossier
ne sont pas retouchés.

## Attribution (obligation CC BY 4.0)

Icons: based on Solar by 480 Design (https://www.figma.com/community/file/1166831539721848736),
licensed under CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/); modified by icons-d2
(rescaled line styles, round joins, a derived dual-colour style). Azimut renomme les fichiers
sans modifier les dessins.

icons-d2 applique sa retouche « Precision » aux styles au trait (échelle 92,5 %, jointures
arrondies) ; le style Bold garde la géométrie Solar d'origine. Azimut ne change que le nom des
fichiers (noms d'icônes internes, identiques à ceux de Papicons), remplace `currentColor`
par la couleur du thème à l'exécution et réduit le dessin à 91 % à l'affichage.

Le dossier entier (SVG, ce README et la licence) est déclaré dans `pyproject.toml` et embarqué
par PyInstaller : il fait partie du wheel, de la sdist et des paquets de bureau.

Si une icône manque, `azimut/ui/icons.py` retombe sur `../icons/` (Papicons).

| Nom Azimut | Icône Solar (style Bold) |
|---|---|
| `accessibility` | `accessibility-bold` |
| `add` | `add-bold` |
| `alert` | `exclamation-mark-bold` |
| `alert-circle` | `danger-circle-bold` |
| `alert-triangle` | `danger-triangle-bold` |
| `archive` | `archive-bold` |
| `arrow-down` | `arrow-down-bold` |
| `arrow-down-box` | `square-arrow-down-bold` |
| `arrow-left` | `arrow-left-bold` |
| `arrow-left-box` | `square-arrow-left-bold` |
| `arrow-left-down` | `arrow-left-down-bold` |
| `arrow-left-down-box` | `square-arrow-left-down-bold` |
| `arrow-left-up` | `arrow-left-up-bold` |
| `arrow-left-up-box` | `square-arrow-left-up-bold` |
| `arrow-right` | `arrow-right-bold` |
| `arrow-right-box` | `square-arrow-right-bold` |
| `arrow-right-down` | `arrow-right-down-bold` |
| `arrow-right-down-box` | `square-arrow-right-down-bold` |
| `arrow-right-up` | `arrow-right-up-bold` |
| `arrow-right-up-box` | `square-arrow-right-up-bold` |
| `arrow-up` | `arrow-up-bold` |
| `arrow-up-box` | `square-arrow-up-bold` |
| `bell` | `bell-bold` |
| `bold` | `text-bold-bold` |
| `bookmark` | `bookmark-bold` |
| `bus` | `bus-bold` |
| `butterfly` | `bug-minimalistic-bold` |
| `calendar` | `calendar-bold` |
| `camera` | `camera-bold` |
| `car` | `car-bold` |
| `card` | `card-bold` |
| `chair` | `chair-bold` |
| `check` | `check-bold` |
| `chevron-down` | `alt-arrow-down-bold` |
| `chevron-left` | `alt-arrow-left-bold` |
| `chevron-right` | `alt-arrow-right-bold` |
| `chevron-up` | `alt-arrow-up-bold` |
| `clock` | `clock-circle-bold` |
| `code` | `code-bold` |
| `coefficient` | `close-circle-bold` |
| `color-theme` | `palette-round-bold` |
| `cross` | `close-bold` |
| `crown` | `crown-bold` |
| `cutlery` | `chef-hat-minimalistic-bold` |
| `download` | `download-bold` |
| `emoji` | `emoji-funny-circle-bold` |
| `external-link` | `square-top-up-bold` |
| `filter` | `filter-bold` |
| `folder` | `folder-bold` |
| `font` | `text-format-bold` |
| `gallery` | `gallery-bold` |
| `gears` | `settings-bold` |
| `ghost` | `ghost-bold` |
| `globe` | `globe-bold` |
| `globe-cross` | `earth-bold` |
| `grades` | `chart-2-bold` |
| `graduation-hat` | `square-academic-cap-bold` |
| `grid` | `widget-bold` |
| `heart` | `heart-bold` |
| `home` | `home-bold` |
| `info` | `info-circle-bold` |
| `info-box` | `info-square-bold` |
| `link` | `link-bold` |
| `list` | `list-bold` |
| `lock` | `lock-bold` |
| `login` | `login-bold` |
| `logout` | `logout-bold` |
| `mail` | `letter-bold` |
| `map-pin` | `map-point-bold` |
| `menu` | `hamburger-menu-bold` |
| `metro` | `tram-bold` |
| `minus` | `minus-bold` |
| `moon` | `moon-bold` |
| `newspaper` | `document-text-bold` |
| `palette` | `palette-bold` |
| `paper` | `file-bold` |
| `password` | `password-bold` |
| `pause` | `pause-bold` |
| `pen` | `pen-bold` |
| `pen-alt` | `pen-2-bold` |
| `phone` | `phone-bold` |
| `pie` | `pie-chart-2-bold` |
| `piggy-bank` | `money-bag-bold` |
| `pillar` | `buildings-bold` |
| `placeholder` | `gallery-minimalistic-bold` |
| `play` | `play-bold` |
| `plus` | `add-circle-bold` |
| `qr-code` | `qr-code-bold` |
| `search` | `minimalistic-magnifier-bold` |
| `sparkles` | `stars-bold` |
| `star` | `star-bold` |
| `sun` | `sun-bold` |
| `sunrise` | `sunrise-bold` |
| `swap-horizontal` | `transfer-horizontal-bold` |
| `tasks` | `checklist-bold` |
| `text-bubble` | `chat-round-dots-bold` |
| `trash` | `trash-bin-minimalistic-bold` |
| `underline` | `text-underline-bold` |
| `unlock` | `lock-unlocked-bold` |
| `user` | `user-bold` |
| `user-cross` | `user-cross-bold` |
| `volume` | `volume-loud-bold` |
| `volume-cross` | `volume-cross-bold` |
| `volume-half` | `volume-small-bold` |
| `volume-no` | `volume-bold` |
| `walk` | `walking-bold` |
