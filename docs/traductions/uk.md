# Traductions à faire — Українська (uk, Ukrainian)

173 entrées du catalogue `azimut/resources/translations/azimut_uk.ts` attendent une
traduction. Ouvrez ce fichier `.ts` dans Qt Linguist : les entrées y sont déjà,
marquées `unfinished`. Cette liste est un aide-mémoire (contexte, emplacement,
texte).

Les retours à la ligne sont écrits `\n`. Une traduction en italique est une
proposition reprise d'une autre occurrence : à valider ou à remplacer.

| # | Contexte | Emplacement | Texte français | Traduction |
|---|---|---|---|---|
| 1 | AppearancePreview | `azimut/ui/appearance_preview.py:41` | Aperçu en direct des réglages d'apparence |  |
| 2 | AtlasWindow | `azimut/launcher/atlas_window.py:1675` | Vérifier les mises à jour… |  |
| 3 | ConvertWindow | `azimut/modules/convert/window.py:64` | gris |  |
| 4 | ConvertWindow | `azimut/modules/convert/window.py:65` | bleu |  |
| 5 | ConvertWindow | `azimut/modules/convert/window.py:66` | violet |  |
| 6 | ConvertWindow | `azimut/modules/convert/window.py:67` | orange |  |
| 7 | ConvertWindow | `azimut/modules/convert/window.py:263` | Plein écran | *Повний екран* |
| 8 | ConvertWindow | `azimut/modules/convert/window.py:290` | Pause |  |
| 9 | ConvertWindow | `azimut/modules/convert/window.py:291` | Suspendre le lancement des prochains fichiers |  |
| 10 | ConvertWindow | `azimut/modules/convert/window.py:1304` | Légende des couleurs :\n{lines}\n\nChaque segment est proportionnel au nombre de fichiers à traiter. |  |
| 11 | ConvertWindow | `azimut/modules/convert/window.py:1449` | Reprise de la conversion. |  |
| 12 | ConvertWindow | `azimut/modules/convert/window.py:1452` | Reprendre |  |
| 13 | ConvertWindow | `azimut/modules/convert/window.py:1454` | Pause demandée : les fichiers en cours se terminent, puis le lot attend. |  |
| 14 | ConvertWindow | `azimut/modules/convert/window.py:47` | Taille avant |  |
| 15 | ConvertWindow | `azimut/modules/convert/window.py:48` | Taille après |  |
| 16 | ConvertWindow | `azimut/modules/convert/window.py:330` | Désentrelacer les vidéos entrelacées (VRO, DVD, DV) |  |
| 17 | ConvertWindow | `azimut/modules/convert/window.py:332` | Un camescope ou un DVD enregistre deux demi-images par image. AV1, VP9 et le WebM ne savent pas transporter l'entrelacement : sans désentrelacement, les mouvements rapides montrent des hachures horizontales. Azimut reconstruit une image par demi-image (bwdif) et double le rythme (25 → 50 images/s) pour garder un mouvement fluide ; les vidéos progressives ne sont pas modifiées. Décochez pour conserver l'entrelacement d'origine. |  |
| 18 | ConvertWindow | `azimut/modules/convert/window.py:583` | Quitter le plein écran | *Вийти з повноекранного режиму* |
| 19 | ConvertWindow | `azimut/modules/convert/window.py:1187` | Codec indisponible |  |
| 20 | ConvertWindow | `azimut/modules/convert/window.py:1188` | Impossible de démarrer : le codec choisi ne peut pas fonctionner ici.\n\n{details}\n\nChoisissez un autre codec, ou vérifiez FFmpeg dans les Préférences. |  |
| 21 | ConvertWindow | `azimut/modules/convert/window.py:1206` | {base} : {needed} requis, {free} libres |  |
| 22 | ConvertWindow | `azimut/modules/convert/window.py:1210` | Espace disque faible |  |
| 23 | ConvertWindow | `azimut/modules/convert/window.py:1211` | L'espace libre du dossier de sortie semble insuffisant :\n\n{details}\n\nLa conversion peut échouer ou laisser des fichiers incomplets. Continuer ? |  |
| 24 | Crash | `azimut/core/crash.py:27` | Erreur inattendue |  |
| 25 | Crash | `azimut/core/crash.py:28` | Azimut a rencontré une erreur inattendue. Le détail a été écrit dans le journal ; vous pouvez l'envoyer avec « Exporter un diagnostic ». |  |
| 26 | DedupStats | `azimut/modules/dedup/engine.py:212` | {count} ignoré(s) (taille) |  |
| 27 | DedupWindow | `azimut/modules/dedup/window.py:680` |  Ko |  |
| 28 | DedupWindow | `azimut/modules/dedup/window.py:683` | Ignorer les fichiers plus petits que cette taille ; 0 analyse tout. |  |
| 29 | DedupWindow | `azimut/modules/dedup/window.py:684` | Taille minimale : |  |
| 30 | DedupWindow | `azimut/modules/dedup/window.py:791` | Rechercher un nom ou un dossier… |  |
| 31 | DedupWindow | `azimut/modules/dedup/window.py:793` | Filtrer les groupes par nom de fichier ou par dossier (Ctrl+F). |  |
| 32 | DedupWindow | `azimut/modules/dedup/window.py:817` | Tout déplier | *Розгорнути все* |
| 33 | DedupWindow | `azimut/modules/dedup/window.py:822` | Tout replier | *згорнути все* |
| 34 | DedupWindow | `azimut/modules/dedup/window.py:827` | Plein écran | *Повний екран* |
| 35 | DedupWindow | `azimut/modules/dedup/window.py:831` | Afficher les résultats en plein écran, ou revenir à la fenêtre normale (F11) |  |
| 36 | DedupWindow | `azimut/modules/dedup/window.py:983` | Quitter le plein écran | *Вийти з повноекранного режиму* |
| 37 | DedupWindow | `azimut/modules/dedup/window.py:1703` |  · {count} fichier(s) ignoré(s) (taille) |  |
| 38 | DedupWindow | `azimut/modules/dedup/window.py:1708` |  · {visible} groupe(s) affiché(s) |  |
| 39 | LogTab | `azimut/launcher/dashboard.py:183` | Exporter un diagnostic… |  |
| 40 | LogTab | `azimut/launcher/dashboard.py:185` | Archive ZIP avec versions, binaires, journaux et préférences expurgées des chemins personnels. |  |
| 41 | LogTab | `azimut/launcher/dashboard.py:215` | Exporter un diagnostic |  |
| 42 | LogTab | `azimut/launcher/dashboard.py:216` | Archive ZIP (*.zip) |  |
| 43 | LogTab | `azimut/launcher/dashboard.py:222` | Erreur | *Помилка* |
| 44 | LogTab | `azimut/launcher/dashboard.py:224` | Diagnostic exporté : {name} |  |
| 45 | ModuleWindow | `azimut/ui/module_window.py:367` | Vérifier les mises à jour… |  |
| 46 | PreferencesPage | `azimut/launcher/welcome_dialog.py:1293` | Sélection de ligne |  |
| 47 | PreferencesPage | `azimut/launcher/welcome_dialog.py:1296` | Barre |  |
| 48 | PreferencesPage | `azimut/launcher/welcome_dialog.py:1298` | Encadré |  |
| 49 | PreferencesPage | `azimut/launcher/welcome_dialog.py:1299` | Marque la ligne choisie dans les tableaux et les arbres : barre orange à gauche, ou fin encadrement orange. |  |
| 50 | PreferencesPage | `azimut/ui/preferences_dialog.py:155` | Aperçu en direct | *Живий попередній перегляд* |
| 51 | PreferencesPage | `azimut/ui/preferences_dialog.py:192` | Notifications |  |
| 52 | PreferencesPage | `azimut/ui/preferences_dialog.py:193` | Son des notifications |  |
| 53 | PreferencesPage | `azimut/ui/preferences_dialog.py:195` | Joue un son court lorsqu'un traitement se termine. |  |
| 54 | PreferencesPage | `azimut/ui/preferences_dialog.py:202` | Mises à jour |  |
| 55 | PreferencesPage | `azimut/ui/preferences_dialog.py:203` | Rechercher les mises à jour au démarrage |  |
| 56 | PreferencesPage | `azimut/ui/preferences_dialog.py:206` | Azimut vérifie au plus une fois par jour, sans envoyer de données personnelles. |  |
| 57 | PreferencesPage | `azimut/ui/preferences_dialog.py:211` | La vérification contacte GitHub et ne télécharge rien sans votre accord. Aucune donnée d'utilisation n'est envoyée. |  |
| 58 | PreferencesPage | `azimut/ui/preferences_dialog.py:216` | Vérifier maintenant |  |
| 59 | PreferencesPage | `azimut/ui/preferences_dialog.py:425` | Enregistre les préférences et redémarre Azimut pour les appliquer. |  |
| 60 | RenameWindow | `azimut/modules/rename/window.py:151` | Personnalisé (ex. 2008.06.15) |  |
| 61 | RenameWindow | `azimut/modules/rename/window.py:153` | Format personnalisé : écrivez les jetons dans le champ ci-dessous. |  |
| 62 | RenameWindow | `azimut/modules/rename/window.py:166` | Format personnalisé (jetons : %Y, %m, %d, %H, %M, %S) |  |
| 63 | RenameWindow | `azimut/modules/rename/window.py:170` | %d.%m.%Y |  |
| 64 | RenameWindow | `azimut/modules/rename/window.py:173` | Jetons : %Y année, %m mois, %d jour, %H heure, %M minute, %S seconde. Exemple : %d.%m.%Y. Les caractères interdits dans un nom de fichier deviennent « _ ». |  |
| 65 | RenameWindow | `azimut/modules/rename/window.py:179` | Modèle personnalisé (facultatif) |  |
| 66 | RenameWindow | `azimut/modules/rename/window.py:181` | {type}_{prefix}_{date}_{index} |  |
| 67 | RenameWindow | `azimut/modules/rename/window.py:183` | Remplace le format de date. Jetons : {date}, {prefix}, {type}, {index}. L'index est numéroté par dossier, dans l'ordre des dates. |  |
| 68 | RenameWindow | `azimut/modules/rename/window.py:264` | Non valide — repli sur le format complet : {example} |  |
| 69 | RenameWindow | `azimut/modules/rename/window.py:292` | Facultatif : {type}_{prefix}_{date}_{index} ; sans modèle, le format choisi s'applique. |  |
| 70 | RenameWindow | `azimut/modules/rename/window.py:298` | Exemple : {name}.jpg |  |
| 71 | ScopeTree | `azimut/modules/scope/treeview.py:111` | Aucun écart d'effectif, de type ou de contenu détecté. |  |
| 72 | ScopeTree | `azimut/modules/scope/treeview.py:112` | Les effectifs, la répartition par type ou le contenu diffèrent. |  |
| 73 | ScopeTree | `azimut/modules/scope/treeview.py:680` | Dossier absent |  |
| 74 | ScopeTree | `azimut/modules/scope/treeview.py:713` | Absent |  |
| 75 | ScopeTree | `azimut/modules/scope/treeview.py:715` | MÈRE : {name}\nFILLE : {name2} |  |
| 76 | ScopeTree | `azimut/modules/scope/treeview.py:718` | Contenu non vérifié (fichier illisible). |  |
| 77 | ScopeTree | `azimut/modules/scope/treeview.py:725` | Empreinte perceptuelle identique (média réencodé). |  |
| 78 | ScopeTree | `azimut/modules/scope/treeview.py:728` | Contenu différent. |  |
| 79 | ScopeTree | `azimut/modules/scope/treeview.py:730` | Présent |  |
| 80 | ScopeTree | `azimut/modules/scope/treeview.py:734` | MÈRE : {state}\nFILLE : {state2} |  |
| 81 | ScopeTree | `azimut/modules/scope/treeview.py:1190` | MÈRE : {details}\nFILLE : {details2} |  |
| 82 | ScopeTree | `azimut/modules/scope/treeview.py:1248` | Absent de ce côté |  |
| 83 | ScopeTree | `azimut/modules/scope/treeview.py:1987` | Fichiers dont le contenu manque, diffère ou n'a pas pu être vérifié. Les fichiers identiques renommés ne sont pas comptés. |  |
| 84 | ScopeTree | `azimut/modules/scope/treeview.py:2344` | dossier | *папка* |
| 85 | ScopeTree | `azimut/modules/scope/treeview.py:2345` | dossiers | *папки* |
| 86 | ScopeTree | `azimut/modules/scope/treeview.py:2362` | fichier non vérifié |  |
| 87 | ScopeTree | `azimut/modules/scope/treeview.py:2364` | fichiers non vérifiés |  |
| 88 | ScopeTree | `azimut/modules/scope/treeview.py:2365` | Écart : {count} {noun} |  |
| 89 | ScopeTree | `azimut/modules/scope/treeview.py:2368` | fichier différent |  |
| 90 | ScopeTree | `azimut/modules/scope/treeview.py:2370` | fichiers différents |  |
| 91 | ScopeTree | `azimut/modules/scope/treeview.py:2375` | non vérifié |  |
| 92 | ScopeTree | `azimut/modules/scope/treeview.py:2376` | non vérifiés |  |
| 93 | ScopeTree | `azimut/modules/scope/treeview.py:2382` | Écart : {folders} {dossiers} · {files} {fichiers} | *Різниця: {folders} {dossiers} · {files} {fichiers}* |
| 94 | ScopeTree | `azimut/modules/scope/treeview.py:2403` | contenu identique |  |
| 95 | ScopeTree | `azimut/modules/scope/treeview.py:2404` | contenus identiques |  |
| 96 | ScopeTree | `azimut/modules/scope/treeview.py:2406` | effectif identique |  |
| 97 | ScopeTree | `azimut/modules/scope/treeview.py:2407` | effectifs identiques |  |
| 98 | ScopeTree | `azimut/modules/scope/treeview.py:2433` | Dossiers présents des deux côtés avec les mêmes effectifs par type. |  |
| 99 | ScopeTree | `azimut/modules/scope/treeview.py:2441` | Dossiers présents des deux côtés, mais avec une répartition par type différente. |  |
| 100 | ScopeTree | `azimut/modules/scope/treeview.py:1952` | Écart global calculé comme fille − mère.\nUn nombre négatif signale des éléments manquants dans la fille. | *Загальна різниця обчислюється як дочірня папка − батьківська папка.\nВід'ємне число означає елементи, відсутні в дочірній папці.* |
| 101 | ScopeTree | `azimut/modules/scope/treeview.py:1984` | Dossiers présents des deux côtés, sans écart détecté. |  |
| 102 | ScopeTree | `azimut/modules/scope/treeview.py:1985` | Dossiers présents des deux côtés, mais différents. |  |
| 103 | ScopeTree | `azimut/modules/scope/treeview.py:2476` | Aucun dossier ni fichier ne correspond à « {query} ».  |  |
| 104 | ScopeTree | `azimut/modules/scope/treeview.py:2479` | Aucun résultat | *Результатів немає* |
| 105 | ScopeTree | `azimut/modules/scope/treeview.py:2480` | Effacez la recherche (Échap) ou essayez un autre terme. |  |
| 106 | ScopeWindow | `azimut/modules/scope/window.py:146` | Filtres et affichage |  |
| 107 | ScopeWindow | `azimut/modules/scope/window.py:1126` | Rechercher un dossier ou un fichier… |  |
| 108 | ScopeWindow | `azimut/modules/scope/window.py:1127` | Rechercher un dossier ou un fichier |  |
| 109 | ScopeWindow | `azimut/modules/scope/window.py:1129` | Ne garde que les dossiers et fichiers concernés et ouvre le chemin jusqu'aux résultats, sans tenir compte des accents ni de la casse.\nLa recherche porte sur toute la comparaison, même avec « Seulement les différences ».\nCtrl+F pour y accéder, Échap pour effacer. |  |
| 110 | ScopeWindow | `azimut/modules/scope/window.py:1166` | Aucun dossier ni fichier ne correspond à la recherche. |  |
| 111 | ScopeWindow | `azimut/modules/scope/window.py:1214` | CSV (*.csv) | *CSV (*.csv)* |
| 112 | ScopeWindow | `azimut/modules/scope/window.py:1215` | HTML (*.html) |  |
| 113 | ScopeWindow | `azimut/modules/scope/window.py:176` | Dossiers dont le nom ou un fichier correspond à la recherche, même hors du filtre « Seulement les différences ». |  |
| 114 | ScopeWindow | `azimut/modules/scope/window.py:186` | Disposition |  |
| 115 | ScopeWindow | `azimut/modules/scope/window.py:190` | Mélangée |  |
| 116 | ScopeWindow | `azimut/modules/scope/window.py:191` | Parallèle |  |
| 117 | ScopeWindow | `azimut/modules/scope/window.py:192` | Disposition de la comparaison |  |
| 118 | ScopeWindow | `azimut/modules/scope/window.py:193` | Parallèle : mère à gauche, fille à droite. Mélangée : une seule série de dossiers. |  |
| 119 | ScopeWindow | `azimut/modules/scope/window.py:756` | Valider |  |
| 120 | ScopeWindow | `azimut/modules/scope/window.py:758` | Valider les types de fichiers |  |
| 121 | ScopeWindow | `azimut/modules/scope/window.py:760` | Applique les familles cochées et relance la comparaison si elle est déjà affichée. |  |
| 122 | ScopeWindow | `azimut/modules/scope/window.py:775` | Choisit les familles de fichiers comptées dans chaque dossier.\nToutes les cases sont cochées par défaut ; les fichiers cachés et système sont toujours ignorés. Les changements s'appliquent avec « Valider ». |  |
| 123 | ScopeWindow | `azimut/modules/scope/window.py:823` | Familles en attente : ouvrez le menu et cliquez sur « Valider » pour les appliquer. |  |
| 124 | SelectionPreview | `azimut/ui/controls.py:135` | Aperçu de la ligne sélectionnée |  |
| 125 | SleepGuardNotification | `azimut/ui/notification.py:912` | Veille automatique suspendue |  |
| 126 | SleepGuardNotification | `azimut/ui/notification.py:913` | Les traitements en cours empêchent la mise en veille. |  |
| 127 | TagsWindow | `azimut/modules/tags/window.py:103` | Plein écran | *Повний екран* |
| 128 | TagsWindow | `azimut/modules/tags/window.py:104` | Afficher les fichiers et les métadonnées en plein écran, ou revenir à la fenêtre normale (F11) |  |
| 129 | TagsWindow | `azimut/modules/tags/window.py:261` | Conserver une copie de l'original |  |
| 130 | TagsWindow | `azimut/modules/tags/window.py:263` | ExifTool laisse une copie « fichier.ext_original » à côté de chaque fichier modifié. Elle double temporairement l'espace occupé et n'est pas supprimée automatiquement. |  |
| 131 | TagsWindow | `azimut/modules/tags/window.py:419` | Quitter le plein écran | *Вийти з повноекранного режиму* |
| 132 | TipsPage | `azimut/launcher/tips_dialog.py:151` | Comparez les effectifs des dossiers. « Vérifier le contenu » compare les octets et peut reconnaître les images réencodées ; les vidéos se comparent à la main. |  |
| 133 | TipsPage | `azimut/launcher/tips_dialog.py:203` | Après une copie, comparez le contenu. Pour une conversion d'image, activez « Vérifier le contenu » : le dHash reconnaît le JPEG et son AVIF ou WebP. Pour les vidéos, comparez la structure et les effectifs. Gardez le rapport jusqu'à validation. |  |
| 134 | UpdateController | `azimut/ui/updates_ui.py:638` | Mises à jour |  |
| 135 | UpdateController | `azimut/ui/updates_ui.py:639` | Azimut est à jour. |  |
| 136 | UpdateController | `azimut/ui/updates_ui.py:671` | Erreur inconnue. |  |
| 137 | UpdateController | `azimut/ui/updates_ui.py:673` | Impossible de vérifier les mises à jour.\n{message} |  |
| 138 | UpdateDialog | `azimut/ui/updates_ui.py:58` | Ouvrir l'installeur |  |
| 139 | UpdateDialog | `azimut/ui/updates_ui.py:60` | Ouvrir le DMG |  |
| 140 | UpdateDialog | `azimut/ui/updates_ui.py:61` | Ouvrir le dossier |  |
| 141 | UpdateDialog | `azimut/ui/updates_ui.py:141` | Mise à jour d'Azimut |  |
| 142 | UpdateDialog | `azimut/ui/updates_ui.py:148` | La version {version} est disponible. |  |
| 143 | UpdateDialog | `azimut/ui/updates_ui.py:154` | Version installée : {version} |  |
| 144 | UpdateDialog | `azimut/ui/updates_ui.py:165` | Cette version doit être installée manuellement. |  |
| 145 | UpdateDialog | `azimut/ui/updates_ui.py:170` | Aucun paquet n'est proposé pour cette installation. Ouvrez la page de téléchargement. |  |
| 146 | UpdateDialog | `azimut/ui/updates_ui.py:174` | Voir les nouveautés |  |
| 147 | UpdateDialog | `azimut/ui/updates_ui.py:187` | Progression du téléchargement |  |
| 148 | UpdateDialog | `azimut/ui/updates_ui.py:204` | Ignorer cette version |  |
| 149 | UpdateDialog | `azimut/ui/updates_ui.py:207` | Plus tard |  |
| 150 | UpdateDialog | `azimut/ui/updates_ui.py:210` | Télécharger la mise à jour |  |
| 151 | UpdateDialog | `azimut/ui/updates_ui.py:213` | Annuler | *Скасувати* |
| 152 | UpdateDialog | `azimut/ui/updates_ui.py:220` | Fermer | *Закрити* |
| 153 | UpdateDialog | `azimut/ui/updates_ui.py:241` | Ouvrir la page de téléchargement |  |
| 154 | UpdateDialog | `azimut/ui/updates_ui.py:264` | {size} · publiée le {date} |  |
| 155 | UpdateDialog | `azimut/ui/updates_ui.py:268` | Publiée le {date} |  |
| 156 | UpdateDialog | `azimut/ui/updates_ui.py:284` | Terminez le traitement en cours avant d'installer la mise à jour. |  |
| 157 | UpdateDialog | `azimut/ui/updates_ui.py:302` | Téléchargement en cours… |  |
| 158 | UpdateDialog | `azimut/ui/updates_ui.py:350` | Téléchargement terminé et vérifié. |  |
| 159 | UpdateDialog | `azimut/ui/updates_ui.py:367` | Erreur inconnue. |  |
| 160 | UpdateDialog | `azimut/ui/updates_ui.py:368` | Téléchargement impossible : {message} |  |
| 161 | UpdateDialog | `azimut/ui/updates_ui.py:378` | Téléchargement annulé ; il reprendra à cet endroit. |  |
| 162 | UpdateDialog | `azimut/ui/updates_ui.py:394` | Le dossier de téléchargement n'a pas pu être ouvert. |  |
| 163 | UpdateDialog | `azimut/ui/updates_ui.py:403` | Un traitement est en cours. Terminez-le avant d'installer la mise à jour. |  |
| 164 | UpdateDialog | `azimut/ui/updates_ui.py:413` | Vérification du fichier… |  |
| 165 | UpdateDialog | `azimut/ui/updates_ui.py:442` | Le fichier téléchargé est incomplet ou a changé. Téléchargez à nouveau la mise à jour. |  |
| 166 | UpdateDialog | `azimut/ui/updates_ui.py:470` | L'installeur va s'ouvrir et fermer Azimut. Continuer ? |  |
| 167 | UpdateDialog | `azimut/ui/updates_ui.py:491` | L'installeur n'a pas pu être ouvert. Ouvrez le dossier et lancez-le manuellement. |  |
| 168 | UpdateDialog | `azimut/ui/updates_ui.py:500` | Le DMG n'a pas pu être ouvert. Ouvrez le dossier et lancez-le manuellement. |  |
| 169 | UpdateDialog | `azimut/ui/updates_ui.py:508` | Fermez Azimut avant de remplacer l'ancienne version. |  |
| 170 | UpdateDialog | `azimut/ui/updates_ui.py:512` | Le paquet a été téléchargé. Installez-le avec le centre de logiciels de votre système. |  |
| 171 | WelcomeDialog | `azimut/launcher/welcome_dialog.py:895` | Apparence | *Зовнішній вигляд* |
| 172 | WelcomeDialog | `azimut/launcher/welcome_dialog.py:946` | Icônes | *Піктограми* |
| 173 | WelcomeDialog | `azimut/launcher/welcome_dialog.py:1303` | Aperçu de la sélection de ligne |  |
