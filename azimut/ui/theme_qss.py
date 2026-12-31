"""Feuille de style QSS d'Azimut (gabarit de chaînes, séparé du gestionnaire de thème)."""
from __future__ import annotations

from string import Template

QSS = Template(r"""
QWidget { color: $text; selection-background-color: $action; selection-color: $selection_ink; }
QMainWindow { background: $bg_top; }
QDialog { background: $bg_top; }
QMainWindow[embedded="true"] { background: transparent; }
QLabel { background: transparent; }
QLabel:disabled { color: $muted; }
QLabel#AtlasTitle { color: $text; background: transparent; }
QLabel[role="muted"] { color: $muted; }
QLabel[role="title"] { font-weight: 600; }
QLabel#EmptyState { color: $muted; background: transparent; }

QToolTip { background-color: $bg; color: $text; border: 1px solid $glass_stroke; padding: $p4; border-radius: 8px; }

/* ── Composants Azimut ── */
QFrame#Card { background-color: transparent; border: none; border-radius: 8px; }
/* L'anneau est réservé au clavier : un clic souris ne doit pas laisser de contour qui persiste. */
QFrame#Card:focus[keyboardFocus="true"] { border-color: $focus; }
/* En Azimut, l'en-tête se fond dans la surface du panneau et rejoint la barre d'onglets. */
QFrame#Card[embedded="true"] { background: transparent; border: none; }
QFrame#Card QLabel#CardTitle { font-weight: 500; }
/* En-têtes de boîte (Conseils, Préférences) : une hiérarchie légère, icône neutre. */
QLabel#DialogTitle { font-size: $dialog_title_size; font-weight: 600; }
QLabel#WelcomeTitle { font-size: $welcome_title_size; font-weight: 600; }
QLabel#DialogSubtitle { color: $muted; }
QLabel#DialogIcon { background-color: $surface; border: 1px solid $glass_stroke_soft; border-radius: 12px; }
QLabel#TipsBadge { background-color: $accent_bg; color: $text; border: 1px solid $border;
                   border-radius: 12px; font-weight: 600; }
QLabel#TipsMarker { background-color: $accent_bg; border: 1px solid $border; border-radius: 13px; }
QLabel#TipsStepTitle, QLabel#TipsPrecautionTitle, QLabel#TipsToolTitle { font-weight: 600; }
QFrame#TipsDivider { background-color: $border; border: none; }
QFrame#ActionBar { background-color: $surface; border: 1px solid $border; border-radius: 8px; }
QFrame#OutputPrompt { background-color: $accent_bg; border: 1px solid $accent; border-radius: 8px; }
QToolButton#OutputPromptClose { background: transparent; border: 1px solid transparent; border-radius: 6px; padding: 0; min-width: 24px; min-height: 24px; }
QToolButton#OutputPromptClose:hover { background-color: $secondary; }
QToolButton#OutputPromptClose:focus[keyboardFocus="true"] { border-color: $focus; }
QGroupBox { background-color: $surface; border: 1px solid $border; border-radius: 8px;
            margin-top: $p12; padding: $p10; font-weight: 600; }
QGroupBox::title { subcontrol-origin: margin; left: $p10; padding: 0 $p4; color: $text; }
QGroupBox:disabled { color: $muted; border-color: $border; }
QFrame#OptionGroup { background-color: $surface; border: 1px solid $border; border-radius: 8px; }
QLabel#OptionGroupTitle { color: $muted; font-weight: 600; font-size: $caption_size; }
/* Cartes de contenu : surface opaque ; le verre reste au chrome (en-tête, onglets, menus). */
QFrame#ContentCard { background-color: $surface; border: 1px solid $border; border-radius: 8px; }
QFrame#ContentCard QLabel#CardTitle { font-weight: 500; }
/* Titres des sections dans les pages à onglets (Préférences, Conseils) : un cran plus affirmés. */
QStackedWidget#PreferencesStack QLabel#CardTitle,
QScrollArea#TipsScroll QLabel#CardTitle { font-weight: 600; }
QLabel#ModuleName { font-size: $module_title_size; font-weight: 500; }
QFrame#ContentCard[interactive="true"]:hover { background-color: $surface_sunken; border-color: $focus; }
QFrame#ContentCard:focus[keyboardFocus="true"] { border-color: $focus; }
/* Cartes d'outils en verre : la surface est peinte par GlassFrame, pas par le QSS. */
QFrame#ContentCard[glass="true"] { background: transparent; border: none; }
QFrame#ContentCard[glass="true"]:hover { background: transparent; border: none; }
QFrame#ContentCard[glass="true"]:focus[keyboardFocus="true"] { border: 1px solid $focus; }
QFrame#DropZone { background-color: transparent; border: 1px dashed $border; border-radius: 8px; }
QFrame#DropZone[dragOver="true"] { border-color: $focus; background-color: $surface; }
QFrame#DropZone:focus[keyboardFocus="true"] { border-color: $focus; }
QFrame#DropZone QLabel { color: $muted; }
/* Les pastilles sont des étiquettes discrètes : la couleur porte le sens, pas un fond plein. */
QLabel#StatusChip { background-color: transparent; color: $muted; border: 1px solid $border;
                    border-radius: 6px; padding: $p2 $p6; font-weight: 500; font-size: $caption_size; }
QLabel#StatusChip[level="ok"] { color: $ok_txt; }
QLabel#StatusChip[level="warn"] { color: $warn_txt; }
QLabel#StatusChip[level="err"] { color: $err_txt; }
QLabel#StatusChip[level="info"] { color: $info_txt; }
QLabel#StatusChip[level="neutre"] { color: $muted; }
QLabel#StatusChip[quiet="true"] { background: transparent; border-color: transparent; padding: 0; color: $muted; }
QLabel#StatusChip[quiet="true"][level="ok"] { color: $ok_txt; }
QLabel#StatusChip[quiet="true"][level="warn"] { color: $warn_txt; }
QLabel#StatusChip[quiet="true"][level="err"] { color: $err_txt; }
QLabel#StatusChip[quiet="true"][level="info"] { color: $info_txt; }

/* ── Boutons : surfaces opaques, liseré fin ; le verre reste aux grandes surfaces ── */
/* Graisse régulière : les libellés de boutons restent légers, le fond et le liseré suffisent. */
QPushButton { background-color: $surface; color: $text; border: 1px solid $border;
              border-radius: 6px; padding: $p6 $p12; }
QPushButton:hover { background-color: $secondary; border-color: $muted; }
QPushButton:pressed { background-color: $secondary_hover; }
QPushButton:focus[keyboardFocus="true"] { border-color: $focus; }
__KINDS__
/* Barre d'outils et en-tête d'Azimut : même gabarit, sans liseré ni fond de focus. */
QToolBar QPushButton:focus { border-color: transparent; }
QPushButton#AtlasHeaderButton:focus { border-color: transparent; }
/* Navigation Azimut : le fond de sélection est la capsule peinte qui glisse (glass.py). */
QPushButton#AtlasPageButton { background: transparent; border: 1px solid transparent; color: $muted; }
QPushButton#AtlasPageButton:hover { background-color: $page_hover; border-color: transparent; color: $text; }
QPushButton#AtlasPageButton:checked { background: transparent; border-color: transparent; color: $text;
                                     font-weight: 500; }
/* Pas de fond de survol sur l'onglet actif : il resterait figé à destination pendant
   que la capsule glisse, et dépasserait d'elle jusqu'à la fin de l'animation. */
QPushButton#AtlasPageButton:checked:hover { background: transparent; color: $text; }
/* L'onglet actif porte kind="primary" : la règle de focus des kinds réduit la marge
   interne pour un liseré de 2 px, mais ce bouton garde sa bordure de 1 px. On rétablit
   donc la marge de base pour que le focus ne change pas sa taille. */
QPushButton#AtlasPageButton:focus[keyboardFocus="true"] { border-color: $focus; padding: $p6 $p12; }
QPushButton#AtlasPageButton:disabled { background: transparent; border-color: transparent; color: $muted; }
QPushButton:disabled, QPushButton[kind]:disabled { background: $surface_alt; color: $muted;
                                                   border-color: $border; }
QPushButton[kind="ghost"]:disabled { background: transparent; color: $muted;
                                       border-color: transparent; }
/* CTA des cartes en verre (boutons « Ouvrir » de l'Atlas) : libellé accentué dans les
   deux thèmes, avec une teinte lisible sur la carte et au survol. */
QFrame#ContentCard[glass="true"] QPushButton:enabled { color: $card_cta; }
QFrame#ContentCard[glass="true"] QPushButton:enabled:hover { color: $card_cta; }
/* Bouton d'inversion : aucune marge interne, sinon l'icône est rognée dans sa case carrée. */
QPushButton#SwapButton { padding: 0; }
/* Bouton à menu (seuil des fichiers volumineux) : chevron du thème, place réservée au texte. */
QPushButton[hasMenu="true"] { padding-right: $p32; }
QPushButton[hasMenu="true"]::menu-indicator { image: $img_chevron_down; width: 10px; height: 10px;
                                               subcontrol-origin: padding; subcontrol-position: center right;
                                               margin-right: $p6; }

/* ── Champs : surface pleine, liseré fin, focus orange ── */
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox { background-color: $surface;
                                          color: $text; border: 1px solid $border;
                                          border-radius: 6px; padding: $p6 $p10; }
QLineEdit:hover, QSpinBox:hover, QDoubleSpinBox:hover, QComboBox:hover { border-color: $muted; }
QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus { border-color: $focus; }
QLineEdit:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled, QComboBox:disabled {
    color: $muted; background-color: $surface_alt; border-color: $border; }
QComboBox { padding-right: $p32; }
QComboBox::drop-down { border: none; width: $p24; }
QComboBox::down-arrow { image: $img_chevron_down; width: 12px; height: 12px; }
/* Sélecteur numérique : boutons haut/bas explicites, sans l'artefact du style natif sous QSS. */
QSpinBox, QDoubleSpinBox { padding-right: $p32; }
QSpinBox::up-button, QDoubleSpinBox::up-button {
    subcontrol-origin: border; subcontrol-position: top right; width: $p24;
    border: none; border-left: 1px solid $glass_stroke_soft;
    border-top-right-radius: 6px; background: $surface_sunken; }
QSpinBox::down-button, QDoubleSpinBox::down-button {
    subcontrol-origin: border; subcontrol-position: bottom right; width: $p24;
    border: none; border-left: 1px solid $glass_stroke_soft;
    border-bottom-right-radius: 6px; background: $surface_sunken; }
QSpinBox::up-button:hover, QSpinBox::down-button:hover,
QDoubleSpinBox::up-button:hover, QDoubleSpinBox::down-button:hover { background: $secondary; }
/* Désactivé : les boutons reprennent le fond du champ, comme en thème clair. */
QSpinBox::up-button:disabled, QSpinBox::down-button:disabled,
QDoubleSpinBox::up-button:disabled, QDoubleSpinBox::down-button:disabled { background: $surface_alt; }
QSpinBox::up-arrow, QDoubleSpinBox::up-arrow { image: $img_chevron_up; width: 12px; height: 12px; }
QSpinBox::down-arrow, QDoubleSpinBox::down-arrow { image: $img_chevron_down; width: 12px; height: 12px; }
QComboBox QAbstractItemView { background-color: $glass_menu; border: 1px solid $border; selection-background-color: $action; selection-color: $selection_ink; outline: 0; }
/* Liste personnalisée : la plaque arrondie est peinte par la fenêtre du menu (QFrame#AzimutComboPopup). */
QComboBox QAbstractItemView#ComboPopupView { background: transparent; border: none; }

QCheckBox, QRadioButton { spacing: $p8; background: transparent; }
QCheckBox:disabled, QRadioButton:disabled { color: $muted; }
/* Case décochée : cadre net sur fond sombre/clair. Cochée : aplat bleu + coche blanche. */
QCheckBox::indicator { width: $ind; height: $ind; border: 2px solid $muted; border-radius: $ind_r; background-color: $surface; }
QCheckBox::indicator:hover { border-color: $action; }
QCheckBox::indicator:checked { background-color: $action; border-color: $action; image: $img_check; }
QCheckBox::indicator:checked:hover { background-color: $action_hover; border-color: $action_hover; }
QCheckBox::indicator:disabled { border-color: $border; background-color: $surface; }
QCheckBox::indicator:checked:disabled { background-color: $border; border-color: $border; image: $img_check; }
QRadioButton::indicator { width: $ind; height: $ind; border: 2px solid $muted; border-radius: $ind_radio; background-color: $surface_alt; }
QRadioButton::indicator:hover { border-color: $action; }
QRadioButton::indicator:checked { border-color: $action; image: $img_radio; }
QRadioButton::indicator:disabled { border-color: $border; background-color: $surface; }

/* Curseur : piste fine et poignée ronde plus petite, entièrement contenue dans la hauteur du widget. */
QSlider { min-height: 20px; }
QSlider::groove:horizontal { height: 4px; background-color: $border; border-radius: 2px; }
QSlider::sub-page:horizontal { background-color: $action; border-radius: 2px; }
QSlider::handle:horizontal { background-color: $surface; border: 2px solid $action; width: 10px; height: 10px; margin: -5px 0; border-radius: 7px; }
QSlider::handle:horizontal:hover { background-color: $action; }
QSlider::groove:horizontal:disabled { background-color: $surface_alt; }
QSlider::sub-page:horizontal:disabled { background-color: $muted; }
QSlider::handle:horizontal:disabled { border-color: $muted; background-color: $surface_alt; }
/* Lecture droite-gauche : la poignée part de droite ; la portion remplie est celle de droite. */
QSlider[rtlFill="true"]::sub-page:horizontal, QSlider[rtlFill="true"]::sub-page:horizontal:disabled { background-color: transparent; }
QSlider[rtlFill="true"]::add-page:horizontal { background-color: $action; border-radius: 2px; }
QSlider[rtlFill="true"]::add-page:horizontal:disabled { background-color: $muted; }
QSlider::groove:vertical { width: 4px; background-color: $border; border-radius: 2px; }
/* En vertical, « add-page » est la portion sous la poignée : c'est elle qui doit se remplir. */
QSlider::add-page:vertical { background-color: $action; border-radius: 2px; }
QSlider::sub-page:vertical { background-color: transparent; }
QSlider::handle:vertical { background-color: $surface; border: 2px solid $action; width: 10px; height: 10px; margin: 0 -5px; border-radius: 7px; }
QSlider::handle:vertical:hover { background-color: $action; }
QSlider::groove:vertical:disabled { background-color: $surface_alt; }
QSlider::add-page:vertical:disabled { background-color: $muted; }
QSlider::handle:vertical:disabled { border-color: $muted; background-color: $surface_alt; }

/* LiquidProgressBar peint piste, remplissage et pourcentage elle-même : on ne style
   pas de ::chunk (il peindrait des coins carrés aux faibles pourcentages) et on ne
   fige pas la hauteur, pour que sa hauteur fixe tienne compte de la capsule. */
QProgressBar { background-color: $surface_sunken; border: 1px solid $border; border-radius: 8px;
               text-align: center; color: $text; }
QWidget#ProgressStrip { background-color: $surface; border: 1px solid $border; border-radius: 8px; }

/* ── Tableaux et arbres : surfaces opaques, lisibles au premier plan ── */
QTableView, QTreeView, QListView { background-color: $surface; alternate-background-color: $surface_alt;
                                   border: 1px solid $border; border-radius: 8px;
                                   gridline-color: $border; outline: 0;
                                   selection-background-color: transparent; selection-color: $text; }
QTableView::item, QTreeView::item { padding: $p2 $p4; }
/* Survol : voile translucide, qui laisse lire la couleur de ligne (erreur, succès…),
   au lieu d'un aplat opaque qui la recouvrait et blanchissait la case. */
QTableView::item:hover, QTreeView::item:hover, QListView::item:hover { background-color: $hover_veil; }
/* Le tableau de résultats peint sa pastille de survol sur toute la ligne : sa règle
   de cellule reste transparente pour ne pas superposer deux voiles. */
QTableView#DataTable::item:hover { background-color: transparent; }
QTableView:disabled, QTreeView:disabled, QListView:disabled { color: $muted; }
/* La ligne choisie n'a plus de fond orange : la vue peint une barre ou un cadre
   orange par-dessus (voir azimut.ui.selection). Le texte garde sa couleur lisible :
   les tableaux la reprennent du modèle dans leur délégué de ligne. */
QTableView::item:selected, QTreeView::item:selected, QListView::item:selected { background-color: transparent; }
/* Les listes déroulantes restent des contrôles : leur choix garde le fond orange
   (pastille peinte par le délégué du menu ; règle conservée pour les listes standard). */
QComboBox QAbstractItemView::item:selected { background-color: $action; color: $selection_ink; }
/* Arborescence « Format et qualité » (Azimut Convert) : fond transparent dans la carte, chevrons dessinés */
QTreeView#CodecTree { background-color: transparent; border: none; }
QTreeView#CodecTree::item { padding: 0; }
QTreeView#CodecTree::item:hover, QTreeView#CodecTree::item:selected { background-color: transparent; }
QTreeView#CodecTree::branch { background-color: transparent; }
QTreeView#CodecTree::branch:has-children:closed { image: $img_chevron_right; }
QTreeView#CodecTree::branch:has-children:open { image: $img_chevron_down; }
/* Dedup : le vert/rouge de l'action reste visible sous la sélection ; la vue peint
   une barre orange au début de la ligne ou un fin encadrement orange, jamais un
   fond orange. Le délégué de l'arbre écarte l'état sélectionné pour peindre les
   cellules ; ces règles suppriment le fond natif des branches et du survol. */
QTreeView#DedupTree { selection-background-color: transparent; selection-color: $text; }
QTreeView#DedupTree::item:selected, QTreeView#DedupTree::item:hover { background: transparent; }
QTreeView#DedupTree::branch, QTreeView#DedupTree::branch:selected { background: transparent; }
/* Comparaison de Scope : fonds de ligne peints par la vue selon l'état du dossier.
   Le face-à-face dessine son propre chevron devant chaque nom : on masque la
   décoration native pour ne pas afficher deux indicateurs. */
QTreeView#ScopeTree { background-color: $surface; border: 1px solid $border; border-radius: 8px;
                       selection-background-color: transparent; selection-color: $text; }
QTreeView#ScopeTree::item { padding: 0; background: transparent; }
QTreeView#ScopeTree::item:selected, QTreeView#ScopeTree::item:hover { background: transparent; }
QTreeView#ScopeTree::branch, QTreeView#ScopeTree::branch:selected { background: transparent; }
/* La vue par type peint aussi ses fonds : le survol générique ne doit pas
   recouvrir une ligne orange d'un fond bleu (sombre) ou clair (clair). */
QTreeView#ScopeKindTree::item { background: transparent; }
QTreeView#ScopeKindTree::item:selected, QTreeView#ScopeKindTree::item:hover { background: transparent; }
QTreeView#ScopeKindTree::branch, QTreeView#ScopeKindTree::branch:selected { background: transparent; }
/* Chevron de dépliage : dossiers et catégories sont tous deux repliables. */
QTreeView#ScopeKindTree::branch:has-children:closed, QTreeView#ScopeKindTree::branch:has-children:open { image: none; }
QTreeView#ScopeTree::branch:has-children:closed { image: none; }
QTreeView#ScopeTree::branch:has-children:open { image: none; }
QFrame#ScopeSources { background-color: $surface; border: 1px solid $border; border-radius: 8px; }
QFrame#ScopeSources QLabel { background: transparent; }
QLabel#SourceTitle { color: $muted; font-size: $caption_size; font-weight: 500; }
QLabel#SourceName { font-weight: 500; }
QFrame#ScopeEmpty { background-color: $surface; border: 1px solid $border; border-radius: 8px; }
QFrame#ScopeEmpty QLabel { background: transparent; }
QHeaderView::section { background-color: $secondary; color: $text; padding: $p6 $p8; border: none;
                       border-right: 1px solid $border; border-bottom: 1px solid $border;
                       font-weight: 500; }
/* Tableaux de résultats (outils, Journaux et historique) : l'en-tête se fond dans la
   plaque du tableau, sans séparateurs verticaux, comme la liste d'un menu déroulant. */
QTableView#DataTable QHeaderView::section,
QTreeView#DedupTree QHeaderView::section,
QTreeView#ScopeTree QHeaderView::section { background-color: transparent; color: $muted;
                                           padding: $p6 $p8; border: none;
                                           border-bottom: 1px solid $border; font-weight: 500; }
QTableCornerButton::section { background-color: $secondary; border: none; }

QPlainTextEdit, QTextEdit { background-color: $surface; color: $text; border: 1px solid $border;
                            border-radius: 8px; padding: $p4; }

QScrollArea { background: transparent; border: none; }
/* Barres de défilement : rail et poignée en capsules, bords arrondis comme les cartes Azimut. */
QScrollBar:vertical { background: transparent; width: 10px; margin: 0; }
QScrollBar::handle:vertical { background-color: $border; border-radius: 4px; min-height: 32px; margin: 2px; }
QScrollBar::handle:vertical:hover { background-color: $muted; }
QScrollBar:horizontal { background: transparent; height: 10px; margin: 0; }
QScrollBar::handle:horizontal { background-color: $border; border-radius: 4px; min-width: 32px; margin: 2px; }
QScrollBar::handle:horizontal:hover { background-color: $muted; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; border: none; background: none; }
QScrollBar::add-page, QScrollBar::sub-page { background: none; }

/* ── Barres, docks, onglets, menus ── */
QToolBar { background-color: $surface_alt; border: none; border-bottom: 1px solid $border;
           spacing: $p6; padding: $p4; }
QMenuBar { background-color: $surface_alt; color: $text; border-bottom: 1px solid $border; }
QMenuBar::item { background: transparent; padding: $p4 $p8; }
QMenuBar::item:selected { background-color: $secondary; }
QToolBar::separator { background-color: $glass_stroke; width: 1px; margin: $p4 $p6; }
QToolButton { background: transparent; color: $text; border: none; border-radius: 6px; padding: $p6; }
QToolButton:hover { background-color: $secondary; }
QToolButton#TabCloseButton { background: transparent; border: none; border-radius: 8px; padding: 0; }
QToolButton#TabCloseButton:hover { background-color: $surface_alt; }
QStatusBar { background-color: $surface_alt; border-top: 1px solid $border; }
QSplitter::handle { background-color: transparent; }

QDockWidget { color: $text; }
QDockWidget::title { background-color: $glass_rail; padding: $p6 $p10; border-bottom: 1px solid $border; }
QDockWidget#SideDock { background: transparent; border: none; }
QDockWidget#SideDock::title { background: transparent; border: none; padding: 0; margin: 0; }
QDockWidget#SideRailDock { background: transparent; border: none; }
QDockWidget#SideRailDock::title { background: transparent; border: none; padding: 0; margin: 0; }
QWidget#SideDockTitleBar { background: transparent; }
QLabel#SideDockTitle { background-color: $surface_alt; border: 1px solid $border; border-radius: 8px;
                       padding: $p6 $p10; font-size: $side_title_size; font-weight: 600; }

QTabWidget::pane { background: transparent; border: none; }
/* Azimut : la zone des outils est volontairement sans cadre (les cartes gardent leur contour). */
QTabWidget#ToolsTabs::pane { border: none; }
QTabWidget#ToolsTabs::tab-bar { left: 8px; }
QTabWidget#ToolsTabs QTabBar { background: transparent; }
QTabWidget#ToolsTabs QTabBar::tab {
    background: transparent;
    border: 1px solid transparent;
    border-radius: 6px;
    margin-top: $p8;
    padding: $p6 $p10;                 /* onglet de module : un cran sous la navigation de page */
}
/* La capsule de sélection est peinte par GlassTabBar, sous le texte de l'onglet. */
QTabWidget#ToolsTabs QTabBar::tab:selected {
    background: transparent;
    border: 1px solid transparent;
    border-radius: 6px;
}
/* Pas de fond au survol dans la marge haute : l'espace avec la barre de pages reste net. */
QTabWidget#ToolsTabs QTabBar::tab:hover:!selected {
    background: transparent;
    border-color: transparent;
}
/* Journaux et historique : mêmes onglets à capsule glissante que les modules. */
QTabWidget#ActivityTabs::pane { border: none; }
QTabWidget#ActivityTabs::tab-bar { left: 8px; }        /* léger retrait sous l'onglet mère, comme les modules */
QTabWidget#ActivityTabs QTabBar { background: transparent; }
QTabWidget#ActivityTabs QTabBar::tab {
    background: transparent;
    border: 1px solid transparent;
    border-radius: 6px;
    margin-top: $p8;                   /* place de la capsule, comme les onglets de modules */
    padding: $p6 $p10;
}
/* La capsule de sélection est peinte par GlassTabBar, sous le texte de l'onglet. */
QTabWidget#ActivityTabs QTabBar::tab:selected {
    background: transparent;
    border-color: transparent;
}
/* Conseils : mêmes onglets à capsule que les modules et l'historique. */
QTabBar#TipsTabs { background: transparent; }
QTabBar#TipsTabs::tab {
    background: transparent;
    border: 1px solid transparent;
    border-radius: 6px;
    margin-top: $p8;
    padding: $p6 $p10;
    color: $muted;
}
QTabBar#TipsTabs::tab:selected {
    background: transparent;
    border-color: transparent;
    color: $text;
}
QTabBar#TipsTabs::tab:hover:!selected {
    background: transparent;
    border-color: transparent;
    color: $text;
}
/* Préférences : mêmes onglets à capsule que les modules et l'historique. */
QTabBar#PreferencesTabs { background: transparent; }
QTabBar#PreferencesTabs::tab {
    background: transparent;
    border: 1px solid transparent;
    border-radius: 6px;
    margin-top: $p8;
    padding: $p6 $p10;
    color: $muted;
}
QTabBar#PreferencesTabs::tab:selected {
    background: transparent;
    border-color: transparent;
    color: $text;
}
QTabBar#PreferencesTabs::tab:hover:!selected {
    background: transparent;
    border-color: transparent;
    color: $text;
}
/* Onglets resserrés quand la page est trop étroite pour les afficher en entier. */
QTabBar#PreferencesTabs[compact="true"]::tab {
    padding: $p6 $p4;
}
QTabBar#PreferencesTabs[dense="true"]::tab {
    padding: $p6 $p2;
}
/* $p10 horizontal : la largeur des onglets est calculée avec la même valeur (voir _ToolsTabBar). */
QTabBar::tab { background: transparent; color: $muted; padding: $p6 $p10; border: 1px solid transparent;
               border-radius: 6px; margin-right: 3px; }
QTabBar::tab:selected { color: $text; background-color: $surface; border-color: $border; }
QTabBar::tab:hover:!selected { color: $text; background-color: $secondary; border-color: $border; }

QMenu { background-color: $glass_menu; border: 1px solid $glass_stroke_soft; border-radius: 8px; padding: $p4; }
QMenu::item { padding: $p6 $p16 $p6 $p10; border-radius: 7px; }
QMenu::item:selected { background-color: $action; color: $selection_ink; }
QMenu::item:disabled { color: $muted; }
QMenu::separator { height: 1px; background-color: $glass_stroke_soft; margin: $p4 $p6; }
""")


# ─────────────────────────────────────────────────────────────────────────────
# Style Neumorphism : surcharges ajoutées APRÈS la feuille Basic (jamais pour Basic).
# Les surfaces peintes par GlassFrame (cartes, notifications, contrôles animés) portent
# les vraies doubles ombres ; le QSS donne le relief aux contrôles natifs avec les
# mêmes jetons (dégradés doux et biseaux clair/foncé), sans changer tailles ni marges.
# ─────────────────────────────────────────────────────────────────────────────
NEU_QSS = Template(r"""
/* ══════════════════ Neumorphism ══════════════════ */
QMainWindow, QDialog { background-color: $neu_base; }
QMainWindow[embedded="true"] { background: transparent; }
QToolTip { background-color: $neu_top; border: 1px solid $neu_edge_dark; border-radius: 8px; }
QLabel#DialogIcon { background-color: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 $neu_top, stop:0.5 $neu_base, stop:1 $neu_bottom);
    border-top: 1px solid $neu_edge_light; border-left: 1px solid $neu_edge_light;
    border-right: 1px solid $neu_edge_dark; border-bottom: 1px solid $neu_edge_dark; }
QLabel#TipsBadge { background-color: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 $neu_top, stop:1 $neu_bottom);
    border: 1px solid $neu_border; }
QLabel#TipsMarker { background-color: $neu_inset; border: 1px solid $neu_edge_dark; }
QFrame#TipsDivider { background-color: $neu_edge_dark; }
QFrame#ActionBar, QFrame#ScopeSources, QFrame#ScopeEmpty, QWidget#ProgressStrip {
    background-color: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 $neu_top, stop:0.5 $neu_base, stop:1 $neu_bottom);
    border-top: 1px solid $neu_edge_light; border-left: 1px solid $neu_edge_light;
    border-right: 1px solid $neu_edge_dark; border-bottom: 1px solid $neu_edge_dark; }
QGroupBox, QFrame#OptionGroup {
    background-color: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 $neu_top, stop:0.5 $neu_base, stop:1 $neu_bottom);
    border-top: 1px solid $neu_edge_light; border-left: 1px solid $neu_edge_light;
    border-right: 1px solid $neu_edge_dark; border-bottom: 1px solid $neu_edge_dark; }
QGroupBox:disabled { border: 1px solid $neu_border; }
QFrame#OutputPrompt { background-color: $neu_base; border: 1px solid $action; }
QToolButton#OutputPromptClose:hover { background-color: $neu_top; }
/* Cartes : GlassFrame peint la face et ses ombres ; le QSS ne pose plus de plaque.
   Le liseré transparent garde exactement la taille et les marges du style Basic. */
QFrame#ContentCard, QFrame#ContentCard[interactive="true"]:hover,
QFrame#ContentCard:focus[keyboardFocus="true"] { background: transparent; border: 1px solid transparent; }
QFrame#ContentCard[glass="true"], QFrame#ContentCard[glass="true"]:hover,
QFrame#ContentCard[glass="true"]:focus[keyboardFocus="true"] { background: transparent; border: none; }
QFrame#DropZone { background: transparent; border: 1px dashed $neu_border; }
QFrame#DropZone[dragOver="true"] { background: transparent; border-color: $focus; }
QLabel#StatusChip { background-color: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 $neu_top, stop:1 $neu_base);
    border-top: 1px solid $neu_edge_light; border-left: 1px solid $neu_edge_light;
    border-right: 1px solid $neu_edge_dark; border-bottom: 1px solid $neu_edge_dark; }
QLabel#StatusChip[quiet="true"] { background: transparent; border-color: transparent; }

/* ── Boutons : relief doux, biseau clair en haut à gauche, ombre en bas à droite ── */
QPushButton { background-color: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 $neu_top, stop:0.5 $neu_base, stop:1 $neu_bottom);
              color: $text; border-top: 1px solid $neu_edge_light; border-left: 1px solid $neu_edge_light;
              border-right: 1px solid $neu_edge_dark; border-bottom: 1px solid $neu_edge_dark; }
QPushButton:hover { background-color: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 $neu_top_hover, stop:0.5 $neu_base, stop:1 $neu_bottom_hover);
                    border-top: 1px solid $neu_edge_light; border-left: 1px solid $neu_edge_light;
                    border-right: 1px solid $neu_edge_dark; border-bottom: 1px solid $neu_edge_dark; }
QPushButton:pressed { background-color: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 $neu_inset_top, stop:0.55 $neu_inset, stop:1 $neu_inset_bottom);
                      border-top: 1px solid $neu_edge_dark; border-left: 1px solid $neu_edge_dark;
                      border-right: 1px solid $neu_edge_light; border-bottom: 1px solid $neu_edge_light; }
QPushButton:focus[keyboardFocus="true"] { border-color: $focus; }
/* La navigation d'Atlas garde son fond transparent : la capsule peinte glisse derrière. */
QPushButton#AtlasPageButton:hover { background-color: $neu_hover; }
QPushButton#AtlasPageButton:checked:hover { background: transparent; }
QPushButton:disabled, QPushButton[kind]:disabled { background: $neu_inset; color: $muted;
                                                   border: 1px solid $neu_border; }
QPushButton[kind="ghost"]:disabled { background: transparent; border-color: transparent; }
QFrame#ContentCard[glass="true"] QPushButton:enabled { color: $card_cta; }
QFrame#ContentCard[glass="true"] QPushButton:enabled:hover { color: $card_cta; }

/* ── Champs : creusés dans la surface ──
   Le sélecteur numérique garde un aplat : un dégradé sur QSpinBox ferait perdre
   à Qt la largeur du bouton haut/bas dans sizeHint (forme et taille Basic à préserver). */
QLineEdit, QComboBox {
    background-color: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 $neu_inset_top, stop:0.55 $neu_inset, stop:1 $neu_inset_bottom);
    color: $text;
    border-top: 1px solid $neu_edge_dark; border-left: 1px solid $neu_edge_dark;
    border-right: 1px solid $neu_edge_light; border-bottom: 1px solid $neu_edge_light; }
QSpinBox, QDoubleSpinBox {
    background-color: $neu_inset;
    color: $text;
    border-top: 1px solid $neu_edge_dark; border-left: 1px solid $neu_edge_dark;
    border-right: 1px solid $neu_edge_light; border-bottom: 1px solid $neu_edge_light; }
QLineEdit:hover, QSpinBox:hover, QDoubleSpinBox:hover, QComboBox:hover {
    border-top: 1px solid $muted; border-left: 1px solid $muted;
    border-right: 1px solid $muted; border-bottom: 1px solid $muted; }
QLineEdit:focus {
    border: 2px solid $focus; padding: $field_pad_v $field_pad_h; }
QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus {
    border: 2px solid $focus; padding: $field_pad_v $p32 $field_pad_v $field_pad_h; }
QLineEdit:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled, QComboBox:disabled {
    color: $muted; background: $neu_inset; border: 1px solid $neu_border; }
QSpinBox::up-button, QDoubleSpinBox::up-button {
    subcontrol-origin: border; subcontrol-position: top right; width: $p24;
    border: none; border-left: 1px solid $neu_edge_dark;
    border-top-right-radius: 6px; background: $neu_base; }
QSpinBox::down-button, QDoubleSpinBox::down-button {
    subcontrol-origin: border; subcontrol-position: bottom right; width: $p24;
    border: none; border-left: 1px solid $neu_edge_dark;
    border-bottom-right-radius: 6px; background: $neu_base; }
QSpinBox::up-button:hover, QSpinBox::down-button:hover,
QDoubleSpinBox::up-button:hover, QDoubleSpinBox::down-button:hover { background: $neu_top; }
QSpinBox::up-button:disabled, QSpinBox::down-button:disabled,
QDoubleSpinBox::up-button:disabled, QDoubleSpinBox::down-button:disabled { background: $neu_inset; }
QComboBox QAbstractItemView { background-color: $neu_base; border: 1px solid $neu_edge_dark;
    selection-background-color: $action; selection-color: $selection_ink; }
QComboBox QAbstractItemView#ComboPopupView { background: transparent; border: none; }

QCheckBox::indicator { background: $neu_inset;
    border-top: 2px solid $neu_edge_dark; border-left: 2px solid $neu_edge_dark;
    border-right: 2px solid $neu_edge_light; border-bottom: 2px solid $neu_edge_light; }
QCheckBox::indicator:hover { border: 2px solid $action; }
QCheckBox::indicator:checked { background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 $action_hover, stop:1 $action);
    border: 2px solid $action; image: $img_check; }
QCheckBox::indicator:checked:hover { background: $action_hover; border-color: $action_hover; }
QCheckBox::indicator:disabled { border: 2px solid $neu_border; background: $neu_inset; }
QCheckBox::indicator:checked:disabled { background: $neu_border; border-color: $neu_border; image: $img_check; }
QRadioButton::indicator { background: $neu_inset;
    border-top: 2px solid $neu_edge_dark; border-left: 2px solid $neu_edge_dark;
    border-right: 2px solid $neu_edge_light; border-bottom: 2px solid $neu_edge_light; }
QRadioButton::indicator:hover { border: 2px solid $action; }
QRadioButton::indicator:checked { border: 2px solid $action; image: $img_radio; }
QRadioButton::indicator:disabled { border: 2px solid $neu_border; background: $neu_inset; }

/* Curseur : piste creusée, poignée en relief, tailles et marges inchangées. */
QSlider::groove:horizontal { background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 $neu_inset_top, stop:1 $neu_inset_bottom); }
QSlider::sub-page:horizontal { background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 $action_hover, stop:1 $action); }
QSlider::handle:horizontal { background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 $neu_top, stop:1 $neu_base);
    border-top: 2px solid $neu_edge_light; border-left: 2px solid $neu_edge_light;
    border-right: 2px solid $neu_edge_dark; border-bottom: 2px solid $neu_edge_dark; }
QSlider::handle:horizontal:hover { background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 $accent_hover, stop:1 $action);
    border: 2px solid $action; }
QSlider::groove:horizontal:disabled { background: $neu_inset; }
QSlider::sub-page:horizontal:disabled { background: $muted; }
QSlider::handle:horizontal:disabled { border: 2px solid $muted; background: $neu_inset; }
QSlider[rtlFill="true"]::sub-page:horizontal, QSlider[rtlFill="true"]::sub-page:horizontal:disabled { background: transparent; }
QSlider[rtlFill="true"]::add-page:horizontal { background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 $action_hover, stop:1 $action); }
QSlider[rtlFill="true"]::add-page:horizontal:disabled { background: $muted; }
QSlider::groove:vertical { background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 $neu_inset_top, stop:1 $neu_inset_bottom); }
QSlider::add-page:vertical { background: qlineargradient(x1:0, y1:1, x2:0, y2:0, stop:0 $action_hover, stop:1 $action); }
QSlider::handle:vertical { background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 $neu_top, stop:1 $neu_base);
    border-top: 2px solid $neu_edge_light; border-left: 2px solid $neu_edge_light;
    border-right: 2px solid $neu_edge_dark; border-bottom: 2px solid $neu_edge_dark; }
QSlider::handle:vertical:hover { background: qlineargradient(x1:1, y1:0, x2:0, y2:0, stop:0 $accent_hover, stop:1 $action);
    border: 2px solid $action; }
QSlider::groove:vertical:disabled { background: $neu_inset; }
QSlider::add-page:vertical:disabled { background: $muted; }
QSlider::handle:vertical:disabled { border: 2px solid $muted; background: $neu_inset; }

QProgressBar { background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 $neu_inset_top, stop:0.55 $neu_inset, stop:1 $neu_inset_bottom);
    border-top: 1px solid $neu_edge_dark; border-left: 1px solid $neu_edge_dark;
    border-right: 1px solid $neu_edge_light; border-bottom: 1px solid $neu_edge_light; }
QProgressBar::chunk { background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 $primary, stop:1 $primary_hover);
    border-radius: 6px; }

QTableView, QTreeView, QListView { background-color: $neu_inset; alternate-background-color: $neu_base;
    border-top: 1px solid $neu_edge_dark; border-left: 1px solid $neu_edge_dark;
    border-right: 1px solid $neu_edge_light; border-bottom: 1px solid $neu_edge_light;
    gridline-color: $neu_edge_light; }
QTreeView#ScopeTree { background-color: $neu_inset;
    border-top: 1px solid $neu_edge_dark; border-left: 1px solid $neu_edge_dark;
    border-right: 1px solid $neu_edge_light; border-bottom: 1px solid $neu_edge_light; }
QTreeView#CodecTree { background-color: transparent; border: none; }
QHeaderView::section { background-color: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 $neu_top, stop:0.5 $neu_base, stop:1 $neu_bottom);
    border: none; border-right: 1px solid $neu_edge_dark; border-bottom: 1px solid $neu_edge_dark; }
QTableCornerButton::section { background-color: $neu_top; border: none; }
QPlainTextEdit, QTextEdit { background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 $neu_inset_top, stop:0.55 $neu_inset, stop:1 $neu_inset_bottom);
    border-top: 1px solid $neu_edge_dark; border-left: 1px solid $neu_edge_dark;
    border-right: 1px solid $neu_edge_light; border-bottom: 1px solid $neu_edge_light; }

QScrollBar::handle:vertical { background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 $neu_top, stop:1 $neu_edge_dark); }
QScrollBar::handle:vertical:hover { background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 $neu_edge_light, stop:1 $muted); }
QScrollBar::handle:horizontal { background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 $neu_top, stop:1 $neu_edge_dark); }
QScrollBar::handle:horizontal:hover { background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 $neu_edge_light, stop:1 $muted); }

QToolBar { background-color: $neu_base; border: none; border-bottom: 1px solid $neu_edge_dark; }
QMenuBar { background-color: $neu_base; color: $text; border-bottom: 1px solid $neu_edge_dark; }
QMenuBar::item:selected { background-color: $neu_top; border-radius: 6px; }
QToolBar::separator { background-color: $neu_edge_dark; }
QToolButton:hover { background-color: $neu_top; }
QToolButton#TabCloseButton:hover { background-color: $neu_top; }
QStatusBar { background-color: $neu_base; border-top: 1px solid $neu_edge_dark; }
QDockWidget::title { background-color: $neu_top; border-bottom: 1px solid $neu_edge_dark; }
QLabel#SideDockTitle { background-color: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 $neu_top, stop:0.5 $neu_base, stop:1 $neu_bottom);
    border-top: 1px solid $neu_edge_light; border-left: 1px solid $neu_edge_light;
    border-right: 1px solid $neu_edge_dark; border-bottom: 1px solid $neu_edge_dark; }

QTabBar::tab:selected { background-color: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 $neu_top, stop:0.5 $neu_base, stop:1 $neu_bottom);
    color: $text;
    border-top: 1px solid $neu_edge_light; border-left: 1px solid $neu_edge_light;
    border-right: 1px solid $neu_edge_dark; border-bottom: 1px solid $neu_edge_dark; }
QTabBar::tab:hover:!selected { background-color: $neu_top; color: $text;
    border-top: 1px solid $neu_edge_light; border-left: 1px solid $neu_edge_light;
    border-right: 1px solid $neu_edge_dark; border-bottom: 1px solid $neu_edge_dark; }

QMenu { background-color: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 $neu_top, stop:0.45 $neu_base, stop:1 $neu_bottom);
    border-top: 1px solid $neu_edge_light; border-left: 1px solid $neu_edge_light;
    border-right: 1px solid $neu_edge_dark; border-bottom: 1px solid $neu_edge_dark; }
QMenu::separator { background-color: $neu_edge_dark; }
""")


__all__ = ["QSS", "NEU_QSS"]
