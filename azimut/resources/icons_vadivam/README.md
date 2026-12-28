# Icônes Vadivam

Ce dossier contient le thème d'icônes **Vadivam** d'Azimut, proposé dans **Préférences →
Apparence → Icônes** et dans l'accueil. Les fichiers viennent de
**[icons-d2](https://github.com/godwin159/icons-d2)** (commit `8ba284d`), qui reprend les
icônes **Vadivam** de **Praveen Juge** (https://github.com/praveenjuge/vadivam) sous licence
**MIT** (texte intégral dans `LICENSE-Vadivam.txt`).

Vadivam est un jeu au trait : contours arrondis de 2 px sur une grille de 24 × 24. Azimut
renomme les fichiers aux noms d'icônes internes (les mêmes que Papicons) sans modifier les
dessins ; `currentColor` est remplacé par la couleur du thème à l'exécution.

À l'affichage, Azimut réduit le dessin Vadivam à 86 % (`_PACK_DRAW_SCALE` dans
`azimut/ui/icons.py`) : les tracés occupent presque toute la grille 24 × 24 et, sans ce
facteur, ils paraissaient plus gros que Papicons à côté du texte.

Le dossier entier (SVG, ce README et la licence) est déclaré dans `pyproject.toml` et embarqué
par PyInstaller : il fait partie du wheel, de la sdist et des paquets de bureau.

Si une icône manque, `azimut/ui/icons.py` retombe sur `../icons/` (Papicons).

| Nom Azimut | Icône Vadivam |
|---|---|
| `accessibility` | `person-wheelchair-mobility` |
| `add` | `plus` |
| `alert` | `badge-exclamation-point` |
| `alert-circle` | `circle-exclamation-point` |
| `alert-triangle` | `triangle-exclamation-point` |
| `archive` | `archive` |
| `arrow-down` | `arrow-down` |
| `arrow-down-box` | `square-arrow-down` |
| `arrow-left` | `arrow-left` |
| `arrow-left-box` | `square-arrow-left` |
| `arrow-left-down` | `arrow-down-left` |
| `arrow-left-down-box` | `square-arrow-down-left` |
| `arrow-left-up` | `arrow-up-left` |
| `arrow-left-up-box` | `square-arrow-up-left` |
| `arrow-right` | `arrow-right` |
| `arrow-right-box` | `square-arrow-right` |
| `arrow-right-down` | `arrow-down-right` |
| `arrow-right-down-box` | `square-arrow-down-right` |
| `arrow-right-up` | `arrow-up-right` |
| `arrow-right-up-box` | `square-arrow-up-right` |
| `arrow-up` | `arrow-up` |
| `arrow-up-box` | `square-arrow-up` |
| `bell` | `bell` |
| `bold` | `letter-b` |
| `bookmark` | `bookmark` |
| `bus` | `bus` |
| `butterfly` | `bug` |
| `calendar` | `calendar` |
| `camera` | `camera` |
| `car` | `car` |
| `card` | `credit-card` |
| `chair` | `armchair` |
| `check` | `check` |
| `chevron-down` | `chevron-down` |
| `chevron-left` | `chevron-left` |
| `chevron-right` | `chevron-right` |
| `chevron-up` | `chevron-up` |
| `clock` | `clock` |
| `code` | `code` |
| `coefficient` | `circle-x` |
| `color-theme` | `contrast` |
| `cross` | `x` |
| `crown` | `crown` |
| `cutlery` | `utensils` |
| `download` | `download` |
| `emoji` | `face-grinning` |
| `external-link` | `external-link` |
| `filter` | `funnel` |
| `folder` | `folder` |
| `font` | `letter-a` |
| `gallery` | `images` |
| `gears` | `settings` |
| `ghost` | `ghost` |
| `globe` | `globe` |
| `globe-cross` | `globe-x` |
| `grades` | `chart-line` |
| `graduation-hat` | `graduation-cap` |
| `grid` | `layout-grid` |
| `heart` | `heart` |
| `home` | `house` |
| `info` | `info` |
| `info-box` | `info` |
| `link` | `link` |
| `list` | `list` |
| `lock` | `lock` |
| `login` | `log-in` |
| `logout` | `log-out` |
| `mail` | `mail` |
| `map-pin` | `map-pin` |
| `menu` | `menu` |
| `metro` | `tram-front` |
| `minus` | `minus` |
| `moon` | `moon` |
| `newspaper` | `newspaper` |
| `palette` | `palette` |
| `paper` | `file` |
| `password` | `asterisk` |
| `pause` | `pause` |
| `pen` | `pen` |
| `pen-alt` | `pencil-line` |
| `phone` | `phone` |
| `pie` | `chart-pie` |
| `piggy-bank` | `piggy-bank` |
| `pillar` | `building` |
| `placeholder` | `image` |
| `play` | `play` |
| `plus` | `circle-plus` |
| `qr-code` | `qr-code` |
| `search` | `search` |
| `sparkles` | `sparkles` |
| `star` | `star` |
| `sun` | `sun` |
| `sunrise` | `sunrise` |
| `swap-horizontal` | `arrow-left-right` |
| `tasks` | `list-checks` |
| `text-bubble` | `message-circle-more` |
| `trash` | `trash` |
| `underline` | `underline` |
| `unlock` | `lock-open` |
| `user` | `user` |
| `user-cross` | `user-x` |
| `volume` | `volume-2` |
| `volume-cross` | `volume-x` |
| `volume-half` | `volume-1` |
| `volume-no` | `volume` |
| `walk` | `footprints` |
