# Traductions à faire — Українська (uk, Ukrainian)

186 entrées du catalogue `azimut/resources/translations/azimut_uk.ts` attendent une
traduction. Ouvrez ce fichier `.ts` dans Qt Linguist : les entrées y sont déjà,
marquées `unfinished`. Cette liste est un aide-mémoire (contexte, emplacement,
texte).

Les retours à la ligne sont écrits `\n`. Une traduction en italique est une
proposition reprise d'une autre occurrence : à valider ou à remplacer.

| # | Contexte | Emplacement | Texte français | Traduction |
|---|---|---|---|---|
| 1 | AppearancePreview | `azimut/ui/appearance_preview.py:41` | Aperçu en direct des réglages d'apparence |  |
| 2 | AtlasWindow | `azimut/launcher/atlas_window.py:1675` | Vérifier les mises à jour… |  |
| 3 | ConvertWindow | `azimut/modules/convert/window.py:65` | gris |  |
| 4 | ConvertWindow | `azimut/modules/convert/window.py:66` | bleu |  |
| 5 | ConvertWindow | `azimut/modules/convert/window.py:67` | violet |  |
| 6 | ConvertWindow | `azimut/modules/convert/window.py:68` | orange |  |
| 7 | ConvertWindow | `azimut/modules/convert/window.py:265` | Plein écran | *Повний екран* |
| 8 | ConvertWindow | `azimut/modules/convert/window.py:292` | Pause |  |
| 9 | ConvertWindow | `azimut/modules/convert/window.py:293` | Suspendre le lancement des prochains fichiers |  |
| 10 | ConvertWindow | `azimut/modules/convert/window.py:332` | Aperçu… |  |
| 11 | ConvertWindow | `azimut/modules/convert/window.py:333` | Voir les sorties prévues, la taille des sources et l'espace libre, sans rien écrire. |  |
| 12 | ConvertWindow | `azimut/modules/convert/window.py:350` | Retirer les métadonnées (date, GPS, appareil) |  |
| 13 | ConvertWindow | `azimut/modules/convert/window.py:352` | Les fichiers produits ne gardent ni date de prise de vue, ni position GPS, ni modèle d'appareil. Utile avant de partager des photos. Une sortie déjà convertie est refaite pour les retirer. |  |
| 14 | ConvertWindow | `azimut/modules/convert/window.py:1197` | {count} fichier(s) à convertir, {size} de sources. |  |
| 15 | ConvertWindow | `azimut/modules/convert/window.py:1201` | {count} fichier(s) ignoré(s) : déjà convertis, sans encodeur ou non pris en charge. |  |
| 16 | ConvertWindow | `azimut/modules/convert/window.py:1208` | Espace libre : {size}. |  |
| 17 | ConvertWindow | `azimut/modules/convert/window.py:1211` | Espace libre : inconnu. |  |
| 18 | ConvertWindow | `azimut/modules/convert/window.py:1216` | … et {count} autre(s). |  |
| 19 | ConvertWindow | `azimut/modules/convert/window.py:1217` | Aperçu |  |
| 20 | ConvertWindow | `azimut/modules/convert/window.py:1365` | Légende des couleurs :\n{lines}\n\nChaque segment est proportionnel au nombre de fichiers à traiter. |  |
| 21 | ConvertWindow | `azimut/modules/convert/window.py:1510` | Reprise de la conversion. |  |
| 22 | ConvertWindow | `azimut/modules/convert/window.py:1513` | Reprendre |  |
| 23 | ConvertWindow | `azimut/modules/convert/window.py:1515` | Pause demandée : les fichiers en cours se terminent, puis le lot attend. |  |
| 24 | ConvertWindow | `azimut/modules/convert/window.py:48` | Taille avant |  |
| 25 | ConvertWindow | `azimut/modules/convert/window.py:49` | Taille après |  |
| 26 | ConvertWindow | `azimut/modules/convert/window.py:336` | Désentrelacer les vidéos entrelacées (VRO, DVD, DV) |  |
| 27 | ConvertWindow | `azimut/modules/convert/window.py:338` | Un camescope ou un DVD enregistre deux demi-images par image. AV1, VP9 et le WebM ne savent pas transporter l'entrelacement : sans désentrelacement, les mouvements rapides montrent des hachures horizontales. Azimut reconstruit une image par demi-image (bwdif) et double le rythme (25 → 50 images/s) pour garder un mouvement fluide ; les vidéos progressives ne sont pas modifiées. Décochez pour conserver l'entrelacement d'origine. |  |
| 28 | ConvertWindow | `azimut/modules/convert/window.py:597` | Quitter le plein écran | *Вийти з повноекранного режиму* |
| 29 | ConvertWindow | `azimut/modules/convert/window.py:1243` | Codec indisponible |  |
| 30 | ConvertWindow | `azimut/modules/convert/window.py:1244` | Impossible de démarrer : le codec choisi ne peut pas fonctionner ici.\n\n{details}\n\nChoisissez un autre codec, ou vérifiez FFmpeg dans les Préférences. |  |
| 31 | ConvertWindow | `azimut/modules/convert/window.py:1267` | {base} : {needed} requis, {free} libres |  |
| 32 | ConvertWindow | `azimut/modules/convert/window.py:1271` | Espace disque faible |  |
| 33 | ConvertWindow | `azimut/modules/convert/window.py:1272` | L'espace libre du dossier de sortie semble insuffisant :\n\n{details}\n\nLa conversion peut échouer ou laisser des fichiers incomplets. Continuer ? |  |
| 34 | ConvertWorker | `azimut/modules/convert/workers.py:623` |  ; pistes audio ignorées : {count} |  |
| 35 | Crash | `azimut/core/crash.py:27` | Erreur inattendue |  |
| 36 | Crash | `azimut/core/crash.py:28` | Azimut a rencontré une erreur inattendue. Le détail a été écrit dans le journal ; vous pouvez l'envoyer avec « Exporter un diagnostic ». |  |
| 37 | DedupStats | `azimut/modules/dedup/engine.py:212` | {count} ignoré(s) (taille) |  |
| 38 | DedupWindow | `azimut/modules/dedup/window.py:680` |  Ko |  |
| 39 | DedupWindow | `azimut/modules/dedup/window.py:683` | Ignorer les fichiers plus petits que cette taille ; 0 analyse tout. |  |
| 40 | DedupWindow | `azimut/modules/dedup/window.py:684` | Taille minimale : |  |
| 41 | DedupWindow | `azimut/modules/dedup/window.py:791` | Rechercher un nom ou un dossier… |  |
| 42 | DedupWindow | `azimut/modules/dedup/window.py:793` | Filtrer les groupes par nom de fichier ou par dossier (Ctrl+F). |  |
| 43 | DedupWindow | `azimut/modules/dedup/window.py:817` | Tout déplier | *Розгорнути все* |
| 44 | DedupWindow | `azimut/modules/dedup/window.py:822` | Tout replier | *згорнути все* |
| 45 | DedupWindow | `azimut/modules/dedup/window.py:827` | Plein écran | *Повний екран* |
| 46 | DedupWindow | `azimut/modules/dedup/window.py:831` | Afficher les résultats en plein écran, ou revenir à la fenêtre normale (F11) |  |
| 47 | DedupWindow | `azimut/modules/dedup/window.py:983` | Quitter le plein écran | *Вийти з повноекранного режиму* |
| 48 | DedupWindow | `azimut/modules/dedup/window.py:1703` |  · {count} fichier(s) ignoré(s) (taille) |  |
| 49 | DedupWindow | `azimut/modules/dedup/window.py:1708` |  · {visible} groupe(s) affiché(s) |  |
| 50 | LogTab | `azimut/launcher/dashboard.py:183` | Exporter un diagnostic… |  |
| 51 | LogTab | `azimut/launcher/dashboard.py:185` | Archive ZIP avec versions, binaires, journaux et préférences expurgées des chemins personnels. |  |
| 52 | LogTab | `azimut/launcher/dashboard.py:215` | Exporter un diagnostic |  |
| 53 | LogTab | `azimut/launcher/dashboard.py:216` | Archive ZIP (*.zip) |  |
| 54 | LogTab | `azimut/launcher/dashboard.py:222` | Erreur | *Помилка* |
| 55 | LogTab | `azimut/launcher/dashboard.py:224` | Diagnostic exporté : {name} |  |
| 56 | ModuleWindow | `azimut/ui/module_window.py:367` | Vérifier les mises à jour… |  |
| 57 | PreferencesPage | `azimut/launcher/welcome_dialog.py:1293` | Sélection de ligne |  |
| 58 | PreferencesPage | `azimut/launcher/welcome_dialog.py:1296` | Barre |  |
| 59 | PreferencesPage | `azimut/launcher/welcome_dialog.py:1298` | Encadré |  |
| 60 | PreferencesPage | `azimut/launcher/welcome_dialog.py:1299` | Marque la ligne choisie dans les tableaux et les arbres : barre orange à gauche, ou fin encadrement orange. |  |
| 61 | PreferencesPage | `azimut/ui/preferences_dialog.py:155` | Aperçu en direct | *Живий попередній перегляд* |
| 62 | PreferencesPage | `azimut/ui/preferences_dialog.py:192` | Notifications |  |
| 63 | PreferencesPage | `azimut/ui/preferences_dialog.py:193` | Son des notifications |  |
| 64 | PreferencesPage | `azimut/ui/preferences_dialog.py:195` | Joue un son court lorsqu'un traitement se termine. |  |
| 65 | PreferencesPage | `azimut/ui/preferences_dialog.py:202` | Mises à jour |  |
| 66 | PreferencesPage | `azimut/ui/preferences_dialog.py:203` | Rechercher les mises à jour au démarrage |  |
| 67 | PreferencesPage | `azimut/ui/preferences_dialog.py:206` | Azimut vérifie au plus une fois par jour, sans envoyer de données personnelles. |  |
| 68 | PreferencesPage | `azimut/ui/preferences_dialog.py:211` | La vérification contacte GitHub et ne télécharge rien sans votre accord. Aucune donnée d'utilisation n'est envoyée. |  |
| 69 | PreferencesPage | `azimut/ui/preferences_dialog.py:216` | Vérifier maintenant |  |
| 70 | PreferencesPage | `azimut/ui/preferences_dialog.py:425` | Enregistre les préférences et redémarre Azimut pour les appliquer. |  |
| 71 | Profiles | `azimut/modules/convert/profiles.py:155` | H.264 accéléré par Apple VideoToolbox (Mac). La qualité se règle de 0 à 100 ; elle devient un débit adapté à la taille de la vidéo. Si le matériel refuse la vidéo, l'encodage bascule en logiciel. |  |
| 72 | Profiles | `azimut/modules/convert/profiles.py:162` | H.265 accéléré par Apple VideoToolbox (Mac). La qualité se règle de 0 à 100 ; elle devient un débit adapté à la taille de la vidéo. Si le matériel refuse la vidéo, l'encodage bascule en logiciel. |  |
| 73 | RenameWindow | `azimut/modules/rename/window.py:151` | Personnalisé (ex. 2008.06.15) |  |
| 74 | RenameWindow | `azimut/modules/rename/window.py:153` | Format personnalisé : écrivez les jetons dans le champ ci-dessous. |  |
| 75 | RenameWindow | `azimut/modules/rename/window.py:166` | Format personnalisé (jetons : %Y, %m, %d, %H, %M, %S) |  |
| 76 | RenameWindow | `azimut/modules/rename/window.py:170` | %d.%m.%Y |  |
| 77 | RenameWindow | `azimut/modules/rename/window.py:173` | Jetons : %Y année, %m mois, %d jour, %H heure, %M minute, %S seconde. Exemple : %d.%m.%Y. Les caractères interdits dans un nom de fichier deviennent « _ ». |  |
| 78 | RenameWindow | `azimut/modules/rename/window.py:179` | Modèle personnalisé (facultatif) |  |
| 79 | RenameWindow | `azimut/modules/rename/window.py:181` | {type}_{prefix}_{date}_{index} |  |
| 80 | RenameWindow | `azimut/modules/rename/window.py:183` | Remplace le format de date. Jetons : {date}, {prefix}, {type}, {index}. L'index est numéroté par dossier, dans l'ordre des dates. |  |
| 81 | RenameWindow | `azimut/modules/rename/window.py:264` | Non valide — repli sur le format complet : {example} |  |
| 82 | RenameWindow | `azimut/modules/rename/window.py:292` | Facultatif : {type}_{prefix}_{date}_{index} ; sans modèle, le format choisi s'applique. |  |
| 83 | RenameWindow | `azimut/modules/rename/window.py:298` | Exemple : {name}.jpg |  |
| 84 | ScopeTree | `azimut/modules/scope/treeview.py:111` | Aucun écart d'effectif, de type ou de contenu détecté. |  |
| 85 | ScopeTree | `azimut/modules/scope/treeview.py:112` | Les effectifs, la répartition par type ou le contenu diffèrent. |  |
| 86 | ScopeTree | `azimut/modules/scope/treeview.py:680` | Dossier absent |  |
| 87 | ScopeTree | `azimut/modules/scope/treeview.py:713` | Absent |  |
| 88 | ScopeTree | `azimut/modules/scope/treeview.py:715` | MÈRE : {name}\nFILLE : {name2} |  |
| 89 | ScopeTree | `azimut/modules/scope/treeview.py:718` | Contenu non vérifié (fichier illisible). |  |
| 90 | ScopeTree | `azimut/modules/scope/treeview.py:725` | Empreinte perceptuelle identique (média réencodé). |  |
| 91 | ScopeTree | `azimut/modules/scope/treeview.py:728` | Contenu différent. |  |
| 92 | ScopeTree | `azimut/modules/scope/treeview.py:730` | Présent |  |
| 93 | ScopeTree | `azimut/modules/scope/treeview.py:734` | MÈRE : {state}\nFILLE : {state2} |  |
| 94 | ScopeTree | `azimut/modules/scope/treeview.py:1190` | MÈRE : {details}\nFILLE : {details2} |  |
| 95 | ScopeTree | `azimut/modules/scope/treeview.py:1248` | Absent de ce côté |  |
| 96 | ScopeTree | `azimut/modules/scope/treeview.py:1987` | Fichiers dont le contenu manque, diffère ou n'a pas pu être vérifié. Les fichiers identiques renommés ne sont pas comptés. |  |
| 97 | ScopeTree | `azimut/modules/scope/treeview.py:2344` | dossier | *папка* |
| 98 | ScopeTree | `azimut/modules/scope/treeview.py:2345` | dossiers | *папки* |
| 99 | ScopeTree | `azimut/modules/scope/treeview.py:2362` | fichier non vérifié |  |
| 100 | ScopeTree | `azimut/modules/scope/treeview.py:2364` | fichiers non vérifiés |  |
| 101 | ScopeTree | `azimut/modules/scope/treeview.py:2365` | Écart : {count} {noun} |  |
| 102 | ScopeTree | `azimut/modules/scope/treeview.py:2368` | fichier différent |  |
| 103 | ScopeTree | `azimut/modules/scope/treeview.py:2370` | fichiers différents |  |
| 104 | ScopeTree | `azimut/modules/scope/treeview.py:2375` | non vérifié |  |
| 105 | ScopeTree | `azimut/modules/scope/treeview.py:2376` | non vérifiés |  |
| 106 | ScopeTree | `azimut/modules/scope/treeview.py:2382` | Écart : {folders} {dossiers} · {files} {fichiers} | *Різниця: {folders} {dossiers} · {files} {fichiers}* |
| 107 | ScopeTree | `azimut/modules/scope/treeview.py:2403` | contenu identique |  |
| 108 | ScopeTree | `azimut/modules/scope/treeview.py:2404` | contenus identiques |  |
| 109 | ScopeTree | `azimut/modules/scope/treeview.py:2406` | effectif identique |  |
| 110 | ScopeTree | `azimut/modules/scope/treeview.py:2407` | effectifs identiques |  |
| 111 | ScopeTree | `azimut/modules/scope/treeview.py:2433` | Dossiers présents des deux côtés avec les mêmes effectifs par type. |  |
| 112 | ScopeTree | `azimut/modules/scope/treeview.py:2441` | Dossiers présents des deux côtés, mais avec une répartition par type différente. |  |
| 113 | ScopeTree | `azimut/modules/scope/treeview.py:1952` | Écart global calculé comme fille − mère.\nUn nombre négatif signale des éléments manquants dans la fille. | *Загальна різниця обчислюється як дочірня папка − батьківська папка.\nВід'ємне число означає елементи, відсутні в дочірній папці.* |
| 114 | ScopeTree | `azimut/modules/scope/treeview.py:1984` | Dossiers présents des deux côtés, sans écart détecté. |  |
| 115 | ScopeTree | `azimut/modules/scope/treeview.py:1985` | Dossiers présents des deux côtés, mais différents. |  |
| 116 | ScopeTree | `azimut/modules/scope/treeview.py:2476` | Aucun dossier ni fichier ne correspond à « {query} ».  |  |
| 117 | ScopeTree | `azimut/modules/scope/treeview.py:2479` | Aucun résultat | *Результатів немає* |
| 118 | ScopeTree | `azimut/modules/scope/treeview.py:2480` | Effacez la recherche (Échap) ou essayez un autre terme. |  |
| 119 | ScopeWindow | `azimut/modules/scope/window.py:146` | Filtres et affichage |  |
| 120 | ScopeWindow | `azimut/modules/scope/window.py:1126` | Rechercher un dossier ou un fichier… |  |
| 121 | ScopeWindow | `azimut/modules/scope/window.py:1127` | Rechercher un dossier ou un fichier |  |
| 122 | ScopeWindow | `azimut/modules/scope/window.py:1129` | Ne garde que les dossiers et fichiers concernés et ouvre le chemin jusqu'aux résultats, sans tenir compte des accents ni de la casse.\nLa recherche porte sur toute la comparaison, même avec « Seulement les différences ».\nCtrl+F pour y accéder, Échap pour effacer. |  |
| 123 | ScopeWindow | `azimut/modules/scope/window.py:1166` | Aucun dossier ni fichier ne correspond à la recherche. |  |
| 124 | ScopeWindow | `azimut/modules/scope/window.py:1214` | CSV (*.csv) | *CSV (*.csv)* |
| 125 | ScopeWindow | `azimut/modules/scope/window.py:1215` | HTML (*.html) |  |
| 126 | ScopeWindow | `azimut/modules/scope/window.py:176` | Dossiers dont le nom ou un fichier correspond à la recherche, même hors du filtre « Seulement les différences ». |  |
| 127 | ScopeWindow | `azimut/modules/scope/window.py:186` | Disposition |  |
| 128 | ScopeWindow | `azimut/modules/scope/window.py:190` | Mélangée |  |
| 129 | ScopeWindow | `azimut/modules/scope/window.py:191` | Parallèle |  |
| 130 | ScopeWindow | `azimut/modules/scope/window.py:192` | Disposition de la comparaison |  |
| 131 | ScopeWindow | `azimut/modules/scope/window.py:193` | Parallèle : mère à gauche, fille à droite. Mélangée : une seule série de dossiers. |  |
| 132 | ScopeWindow | `azimut/modules/scope/window.py:756` | Valider |  |
| 133 | ScopeWindow | `azimut/modules/scope/window.py:758` | Valider les types de fichiers |  |
| 134 | ScopeWindow | `azimut/modules/scope/window.py:760` | Applique les familles cochées et relance la comparaison si elle est déjà affichée. |  |
| 135 | ScopeWindow | `azimut/modules/scope/window.py:775` | Choisit les familles de fichiers comptées dans chaque dossier.\nToutes les cases sont cochées par défaut ; les fichiers cachés et système sont toujours ignorés. Les changements s'appliquent avec « Valider ». |  |
| 136 | ScopeWindow | `azimut/modules/scope/window.py:823` | Familles en attente : ouvrez le menu et cliquez sur « Valider » pour les appliquer. |  |
| 137 | SelectionPreview | `azimut/ui/controls.py:135` | Aperçu de la ligne sélectionnée |  |
| 138 | SleepGuardNotification | `azimut/ui/notification.py:912` | Veille automatique suspendue |  |
| 139 | SleepGuardNotification | `azimut/ui/notification.py:913` | Les traitements en cours empêchent la mise en veille. |  |
| 140 | TagsWindow | `azimut/modules/tags/window.py:103` | Plein écran | *Повний екран* |
| 141 | TagsWindow | `azimut/modules/tags/window.py:104` | Afficher les fichiers et les métadonnées en plein écran, ou revenir à la fenêtre normale (F11) |  |
| 142 | TagsWindow | `azimut/modules/tags/window.py:261` | Conserver une copie de l'original |  |
| 143 | TagsWindow | `azimut/modules/tags/window.py:263` | ExifTool laisse une copie « fichier.ext_original » à côté de chaque fichier modifié. Elle double temporairement l'espace occupé et n'est pas supprimée automatiquement. |  |
| 144 | TagsWindow | `azimut/modules/tags/window.py:419` | Quitter le plein écran | *Вийти з повноекранного режиму* |
| 145 | TipsPage | `azimut/launcher/tips_dialog.py:151` | Comparez les effectifs des dossiers. « Vérifier le contenu » compare les octets et peut reconnaître les images réencodées ; les vidéos se comparent à la main. |  |
| 146 | TipsPage | `azimut/launcher/tips_dialog.py:203` | Après une copie, comparez le contenu. Pour une conversion d'image, activez « Vérifier le contenu » : le dHash reconnaît le JPEG et son AVIF ou WebP. Pour les vidéos, comparez la structure et les effectifs. Gardez le rapport jusqu'à validation. |  |
| 147 | UpdateController | `azimut/ui/updates_ui.py:74` | Mises à jour |  |
| 148 | UpdateController | `azimut/ui/updates_ui.py:664` | Azimut est à jour. |  |
| 149 | UpdateController | `azimut/ui/updates_ui.py:696` | Erreur inconnue. |  |
| 150 | UpdateController | `azimut/ui/updates_ui.py:76` | Impossible de vérifier les mises à jour.\n{message} |  |
| 151 | UpdateDialog | `azimut/ui/updates_ui.py:59` | Ouvrir l'installeur |  |
| 152 | UpdateDialog | `azimut/ui/updates_ui.py:61` | Ouvrir le DMG |  |
| 153 | UpdateDialog | `azimut/ui/updates_ui.py:62` | Ouvrir le dossier |  |
| 154 | UpdateDialog | `azimut/ui/updates_ui.py:166` | Mise à jour d'Azimut |  |
| 155 | UpdateDialog | `azimut/ui/updates_ui.py:173` | La version {version} est disponible. |  |
| 156 | UpdateDialog | `azimut/ui/updates_ui.py:179` | Version installée : {version} |  |
| 157 | UpdateDialog | `azimut/ui/updates_ui.py:190` | Cette version doit être installée manuellement. |  |
| 158 | UpdateDialog | `azimut/ui/updates_ui.py:195` | Aucun paquet n'est proposé pour cette installation. Ouvrez la page de téléchargement. |  |
| 159 | UpdateDialog | `azimut/ui/updates_ui.py:199` | Voir les nouveautés |  |
| 160 | UpdateDialog | `azimut/ui/updates_ui.py:212` | Progression du téléchargement |  |
| 161 | UpdateDialog | `azimut/ui/updates_ui.py:229` | Ignorer cette version |  |
| 162 | UpdateDialog | `azimut/ui/updates_ui.py:232` | Plus tard |  |
| 163 | UpdateDialog | `azimut/ui/updates_ui.py:235` | Télécharger la mise à jour |  |
| 164 | UpdateDialog | `azimut/ui/updates_ui.py:238` | Annuler | *Скасувати* |
| 165 | UpdateDialog | `azimut/ui/updates_ui.py:245` | Fermer | *Закрити* |
| 166 | UpdateDialog | `azimut/ui/updates_ui.py:83` | Ouvrir la page de téléchargement |  |
| 167 | UpdateDialog | `azimut/ui/updates_ui.py:289` | {size} · publiée le {date} |  |
| 168 | UpdateDialog | `azimut/ui/updates_ui.py:293` | Publiée le {date} |  |
| 169 | UpdateDialog | `azimut/ui/updates_ui.py:309` | Terminez le traitement en cours avant d'installer la mise à jour. |  |
| 170 | UpdateDialog | `azimut/ui/updates_ui.py:327` | Téléchargement en cours… |  |
| 171 | UpdateDialog | `azimut/ui/updates_ui.py:375` | Téléchargement terminé et vérifié. |  |
| 172 | UpdateDialog | `azimut/ui/updates_ui.py:392` | Erreur inconnue. |  |
| 173 | UpdateDialog | `azimut/ui/updates_ui.py:393` | Téléchargement impossible : {message} |  |
| 174 | UpdateDialog | `azimut/ui/updates_ui.py:403` | Téléchargement annulé ; il reprendra à cet endroit. |  |
| 175 | UpdateDialog | `azimut/ui/updates_ui.py:419` | Le dossier de téléchargement n'a pas pu être ouvert. |  |
| 176 | UpdateDialog | `azimut/ui/updates_ui.py:428` | Un traitement est en cours. Terminez-le avant d'installer la mise à jour. |  |
| 177 | UpdateDialog | `azimut/ui/updates_ui.py:438` | Vérification du fichier… |  |
| 178 | UpdateDialog | `azimut/ui/updates_ui.py:467` | Le fichier téléchargé est incomplet ou a changé. Téléchargez à nouveau la mise à jour. |  |
| 179 | UpdateDialog | `azimut/ui/updates_ui.py:495` | L'installeur va s'ouvrir et fermer Azimut. Continuer ? |  |
| 180 | UpdateDialog | `azimut/ui/updates_ui.py:516` | L'installeur n'a pas pu être ouvert. Ouvrez le dossier et lancez-le manuellement. |  |
| 181 | UpdateDialog | `azimut/ui/updates_ui.py:525` | Le DMG n'a pas pu être ouvert. Ouvrez le dossier et lancez-le manuellement. |  |
| 182 | UpdateDialog | `azimut/ui/updates_ui.py:533` | Fermez Azimut avant de remplacer l'ancienne version. |  |
| 183 | UpdateDialog | `azimut/ui/updates_ui.py:537` | Le paquet a été téléchargé. Installez-le avec le centre de logiciels de votre système. |  |
| 184 | WelcomeDialog | `azimut/launcher/welcome_dialog.py:895` | Apparence | *Зовнішній вигляд* |
| 185 | WelcomeDialog | `azimut/launcher/welcome_dialog.py:946` | Icônes | *Піктограми* |
| 186 | WelcomeDialog | `azimut/launcher/welcome_dialog.py:1303` | Aperçu de la sélection de ligne |  |
