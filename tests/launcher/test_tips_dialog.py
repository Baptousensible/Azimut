"""Tests : boîte « Conseils » (ordre des étapes, libellés) et bouton d'Azimut."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from types import SimpleNamespace

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QLabel, QScrollArea

from azimut.core.module_spec import ModuleSpec
from azimut.launcher import tips_dialog
from azimut.ui.glass import GlassTabBar
from azimut.ui.widgets import Card, IconLabel

ORDER = ["dedup", "takeout", "convert", "scope", "rename", "tags"]


def _spec(module_id: str, order: int = 10) -> ModuleSpec:
    return ModuleSpec(id=module_id, name=module_id.capitalize(), tagline="…",
                      icon="info", entry=f"x:{module_id}", order=order)


@pytest.fixture(scope="module")
def qt_app():
    return QApplication.instance() or QApplication([])


def test_steps_follow_the_recommended_order(qt_app):
    specs = [_spec(module_id, index) for index, module_id in enumerate(reversed(ORDER))]
    dlg = tips_dialog.TipsDialog(specs)
    assert list(tips_dialog.RECOMMENDED_ORDER) == ORDER
    assert [module_id for module_id, _name, _desc in dlg.steps] == ORDER
    descriptions = {module_id: description for module_id, _name, description in dlg.steps}
    assert "doublons" in descriptions["dedup"].lower()
    assert "dates" in descriptions["takeout"].lower()
    assert "demandez l'export" not in descriptions["takeout"].lower()
    assert "comparez" in descriptions["scope"].lower()
    assert "date" in descriptions["rename"].lower()
    assert all(description for _module_id, _name, description in dlg.steps)


def test_recommended_order_matches_the_real_module_specs():
    """L'ordre conseillé, MODULE_IDS, le registre et la description Takeout concordent."""
    from azimut.core.module_spec import MODULE_IDS
    from azimut.launcher.registry import discover_with_errors

    specs, errors = discover_with_errors()
    assert not errors
    assert tuple(spec.id for spec in specs) == tips_dialog.RECOMMENDED_ORDER == MODULE_IDS
    assert [spec.order for spec in specs] == sorted(spec.order for spec in specs)
    takeout = next(spec for spec in specs if spec.id == "takeout")
    assert tips_dialog._TAKEOUT_STEP_DESCRIPTION == takeout.tagline


def test_steps_use_the_module_names(qt_app):
    dlg = tips_dialog.TipsDialog([_spec(module_id) for module_id in ORDER])
    assert [name for _module_id, name, _desc in dlg.steps] == [m.capitalize() for m in ORDER]


def test_missing_modules_get_a_readable_name(qt_app):
    dlg = tips_dialog.TipsDialog([])
    assert dlg.steps[0][1] == "Dedup"
    assert dlg.steps[1][1] == "Takeout"
    assert dlg.steps[-1][1] == "Tags"


def test_odd_specs_never_break_the_recommended_path(qt_app):
    """Entrées nulles, propriétés en échec, noms ou icônes invalides : la page reste complète."""
    class BrokenId:
        @property
        def id(self):
            raise RuntimeError("propriété cassée")

    specs = [
        None,
        object(),
        BrokenId(),
        SimpleNamespace(id=None),
        SimpleNamespace(id=""),
        SimpleNamespace(id=42, name="Numéro"),
        SimpleNamespace(id="takeout", name="   ", icon=object()),
        SimpleNamespace(id="dedup", name=None, icon=None),
        SimpleNamespace(id="convert", name=123, icon=42),
    ]
    dlg = tips_dialog.TipsDialog(specs)
    assert [module_id for module_id, _name, _desc in dlg.steps] == ORDER
    names = {module_id: name for module_id, name, _desc in dlg.steps}
    assert names == {module_id: module_id.capitalize() for module_id in ORDER}


def test_non_iterable_or_interrupted_specs_still_show_the_path(qt_app):
    assert [module_id for module_id, _n, _d in tips_dialog.TipsPage(123).steps] == ORDER

    def broken_generator():
        yield _spec("takeout")
        raise RuntimeError("flux interrompu")

    dlg = tips_dialog.TipsDialog(broken_generator())
    assert [module_id for module_id, _n, _d in dlg.steps] == ORDER
    assert dict((module_id, name) for module_id, name, _d in dlg.steps)["takeout"] == "Takeout"


def test_extra_and_out_of_order_specs_do_not_change_the_path(qt_app):
    specs = [_spec("inconnu", 0), _spec("tags", 1), _spec("scope", 2)]
    dlg = tips_dialog.TipsDialog(specs)
    assert [module_id for module_id, _name, _desc in dlg.steps] == ORDER
    names = {module_id: name for module_id, name, _desc in dlg.steps}
    assert names["scope"] == "Scope" and names["tags"] == "Tags"
    assert names["rename"] == "Rename"


def test_duplicate_specs_keep_a_readable_name(qt_app):
    dlg = tips_dialog.TipsDialog([_spec("tags"), SimpleNamespace(id="tags", name="Dernier")])
    names = {module_id: name for module_id, name, _desc in dlg.steps}
    assert names["tags"] == "Dernier"

    dlg = tips_dialog.TipsDialog([_spec("tags"), SimpleNamespace(id="tags", name=None)])
    names = {module_id: name for module_id, name, _desc in dlg.steps}
    assert names["tags"] == "Tags"

    dlg = tips_dialog.TipsDialog({ "takeout": SimpleNamespace(id="takeout", name="Objet") })
    names = {module_id: name for module_id, name, _desc in dlg.steps}
    assert names["takeout"] == "Objet"
    assert [module_id for module_id, _name, _desc in dlg.steps] == ORDER


def test_step_titles_and_descriptions_are_plain_text(qt_app):
    """Un nom de module contenant du balisage reste affiché littéralement."""
    spec = ModuleSpec(id="takeout", name="<b>Takeout</b>", tagline="…",
                      icon="info", entry="x:takeout", order=10)
    dlg = tips_dialog.TipsDialog([spec])
    titles = [label for label in dlg.findChildren(QLabel)
              if label.objectName() == "TipsStepTitle"]
    assert len(titles) == len(ORDER)
    assert all(label.textFormat() == Qt.TextFormat.PlainText for label in titles)
    assert any(label.text() == "<b>Takeout</b>" for label in titles)
    descriptions = [label for label in dlg.findChildren(QLabel)
                    if label.objectName() != "TipsStepTitle"
                    and label.wordWrap() and label.property("role") == "muted"]
    assert descriptions
    assert all(label.textFormat() == Qt.TextFormat.PlainText for label in descriptions)


def test_long_unbreakable_module_name_never_overflows_the_page(qt_app):
    long_name = "A" * 500
    spec = ModuleSpec(id="takeout", name=long_name, tagline="…",
                      icon="info", entry="x:takeout", order=10)
    page = tips_dialog.TipsPage([spec])
    page.resize(680, 600)
    page.show()
    qt_app.processEvents()
    try:
        titles = [label for label in page.findChildren(QLabel)
                  if label.objectName() == "TipsStepTitle"]
        title = next(label for label in titles if len(label.text()) > 100)
        assert "\u200b" in title.text()
        assert title.width() <= page.scroll.viewport().width()
        assert page.scroll.horizontalScrollBar().maximum() == 0
        assert dict((module_id, name) for module_id, name, _d in page.steps)["takeout"] == long_name
        tool_titles = [label for label in page.findChildren(QLabel)
                       if label.objectName() == "TipsToolTitle"]
        tool_title = next(label for label in tool_titles if len(label.text()) > 100)
        assert "\u200b" in tool_title.text()
        assert dict((module_id, name) for module_id, name, _d in page.tools)["takeout"] == long_name
    finally:
        page.close()


def test_wrappable_breaks_long_tokens_without_changing_text():
    long_text = "D" * 50 + " un mot court " + "E" * 25
    wrapped = tips_dialog._wrappable(long_text)
    assert wrapped.replace("\u200b", "") == long_text
    assert wrapped.count("\u200b") == 3
    assert tips_dialog._wrappable("court texte") == "court texte"
    assert tips_dialog._wrappable("") == ""


def test_close_button_is_labelled(qt_app):
    dlg = tips_dialog.TipsDialog([])
    box = dlg.findChild(QDialogButtonBox)
    assert box is not None
    assert box.button(QDialogButtonBox.StandardButton.Close).text() == "Fermer"


def test_tabs_expose_takeout_precautions_tools_and_quality(qt_app):
    dlg = tips_dialog.TipsDialog([_spec(module_id) for module_id in ORDER])
    assert isinstance(dlg.tab_switch, GlassTabBar)
    assert dlg.tab_switch.objectName() == "TipsTabs"
    assert [dlg.tab_switch.tabText(index) for index in range(dlg.tab_switch.count())] == [
        "Google Photos Takeout", "Précautions", "Les outils", "Qualité et CRF"]
    assert dlg.content_stack.count() == 4
    assert dlg.content_stack.currentIndex() == dlg.TAKEOUT
    assert dlg.tab_switch.current_index() == dlg.TAKEOUT

    for index in (dlg.PRECAUTIONS, dlg.TOOLS, dlg.QUALITY, dlg.TAKEOUT):
        dlg.tab_switch.setCurrentIndex(index)
        assert dlg.content_stack.currentIndex() == index
        assert dlg.tab_switch.current_index() == index


def test_quality_guide_matches_convert_defaults():
    """Les valeurs citées dans le guide suivent les profils et plages réels de Convert."""
    from azimut.modules.convert.advanced import CRF_RANGE
    from azimut.modules.convert.profiles import get_profile

    page = tips_dialog.TipsPage([])
    descriptions = {title: description for title, description, _icon in page.quality}
    crf = descriptions["CRF : la qualité de compression"]
    for label, profile_id in (("AVIF", "image_avif"), ("AV1", "video_mp4_av1"),
                              ("H.264", "video_mp4_h264"), ("H.265", "video_mp4_h265"),
                              ("VP9", "video_webm_vp9")):
        assert f"{label} {get_profile(profile_id).crf}" in crf
    for family in ("h264", "av1"):
        low, high = CRF_RANGE[family]
        assert f"{low}–{high}" in crf
    assert f"partent de {get_profile('video_mp4_av1_nvenc').crf}" in crf

    quality = descriptions["Qualité ou Distance selon le format"]
    assert f"({get_profile('image_webp').quality} par défaut)" in quality
    assert f"avec {get_profile('image_jpeg').quality} par défaut" in quality
    assert f"({get_profile('image_jxl').quality} par défaut)" in quality
    assert f"({get_profile('video_mp4_h264_videotoolbox').quality} par défaut)" in quality
    defaults = [get_profile(pid).quality for pid in
                ("video_mp4_mpeg4", "video_mpg_mpeg2", "video_ogv_theora")]
    assert f"{defaults[0]}, {defaults[1]} et {defaults[2]} par défaut" in quality

    bitrate = descriptions["Débit audio"]
    defaults = [int(get_profile(pid).audio_bitrate[:-1]) for pid in
                ("audio_mp3", "audio_aac", "audio_opus", "audio_vorbis", "audio_ac3", "audio_mp2")]
    assert f"({min(defaults)} à {max(defaults)} kbit/s)" in bitrate

    preset = descriptions["Preset : vitesse ou compression"]
    assert "ProRes" in preset and "4444" in preset and "proxy" in preset
    lossless = descriptions["Sans perte et HDR"]
    assert "flux vidéo" in lossless and "l'audio se règle séparément" in lossless
    assert "AV1 logiciel" in lossless and "SVT-AV1" in lossless and "libaom" in lossless


def test_section_titles_come_from_one_translated_list(qt_app):
    """Les titres des onglets et le bouton d'aide partagent la même source traduite."""
    page = tips_dialog.TipsPage([])
    assert [page.section_title(i) for i in range(4)] == [
        "Google Photos Takeout", "Précautions", "Les outils", "Qualité et CRF"]
    assert [page.tab_switch.tabText(i) for i in range(4)] == [
        page.section_title(i) for i in range(4)]
    assert page.section_title(-1) == "Google Photos Takeout"
    assert page.section_title(99) == "Qualité et CRF"
    assert page.section_title(page.QUALITY) == "Qualité et CRF"


def test_show_section_selects_tab_and_scrolls_to_top(qt_app):
    """Le bouton d'aide de Convert ouvre Conseils directement sur la section demandée, en haut."""
    page = tips_dialog.TipsPage([])
    page.resize(900, 500)
    page.show()
    qt_app.processEvents()
    try:
        page.show_section(page.QUALITY)
        assert page.tab_switch.currentIndex() == page.QUALITY
        assert page.content_stack.currentIndex() == page.QUALITY
        assert page.scroll.verticalScrollBar().value() == 0
        page.show_section(page.TOOLS)
        # La mise en page de la nouvelle section est calculée au tour suivant de la boucle
        # d'événements : attendre avant de lire la plage de défilement.
        from PySide6.QtTest import QTest
        QTest.qWait(50)
        bar = page.scroll.verticalScrollBar()
        bar.setValue(bar.maximum())
        assert bar.maximum() > 0
        page.show_section(page.TOOLS)                 # même onglet : revient en haut de page
        assert bar.value() == 0
        page.show_section(99)                         # index hors limites : dernière section
        assert page.content_stack.currentIndex() == page.QUALITY
    finally:
        page.close()


def test_quality_guide_explains_crf_and_other_settings(qt_app):
    dlg = tips_dialog.TipsDialog([])
    assert [title for title, _description, _icon in dlg.quality] == [
        "CRF : la qualité de compression",
        "Preset : vitesse ou compression",
        "Qualité ou Distance selon le format",
        "Débit audio",
        "GPU ou processeur",
        "Sans perte et HDR",
    ]
    descriptions = {title: description for title, description, _icon in dlg.quality}
    assert all(descriptions.values())
    crf = descriptions["CRF : la qualité de compression"]
    assert "Constant Rate Factor" in crf
    assert "AVIF 39" in crf and "AV1 40" in crf and "H.264 23" in crf
    assert "H.265 26" in crf and "VP9 32" in crf
    assert "0–51" in crf and "0–63" in crf
    assert "plus le nombre est bas" in crf
    # Les conseils n'expliquent pas le sens du curseur (les infobulles du panneau s'en chargent).
    for description in descriptions.values():
        assert "vers la droite" not in description.lower() and "vers la gauche" not in description.lower()
    assert "plus lent" in descriptions["Preset : vitesse ou compression"]
    quality = descriptions["Qualité ou Distance selon le format"]
    assert "0 à 100" in quality and "sans perte" in quality
    # JPEG : échelle inversée (2 = meilleure qualité, 31 = fichier le plus léger), pas « plus haut = mieux ».
    assert "échelle inversée" in quality
    assert "2 donne la meilleure qualité" in quality and "31 le fichier le plus léger" in quality
    assert "kbit/s" in descriptions["Débit audio"]
    assert "GPU" in descriptions["GPU ou processeur"] and "CPU" in descriptions["GPU ou processeur"]
    assert "SDR" in descriptions["Sans perte et HDR"]
    assert {icon for _title, _description, icon in dlg.quality} == {
        "grades", "clock", "gallery", "volume", "gears", "archive"}

    titles = [label for label in dlg.findChildren(QLabel)
              if label.objectName() == "TipsQualityTitle"]
    assert len(titles) == len(dlg.quality)
    assert all(label.textFormat() == Qt.TextFormat.PlainText for label in titles)


def test_tools_guide_explains_every_tool_in_order(qt_app):
    dlg = tips_dialog.TipsDialog([_spec(module_id) for module_id in ORDER])
    assert [module_id for module_id, _name, _desc in dlg.tools] == ORDER
    assert [name for _module_id, name, _desc in dlg.tools] == [
        module_id.capitalize() for module_id in ORDER]
    descriptions = {module_id: description for module_id, _name, description in dlg.tools}
    assert all(description for description in descriptions.values())
    assert "BLAKE2b" in descriptions["dedup"]
    assert "quarantaine" in descriptions["dedup"].lower()
    assert "ExifTool" in descriptions["takeout"] and "GPS" in descriptions["takeout"]
    assert "FFmpeg" in descriptions["convert"] and "métadonnées" in descriptions["convert"].lower()
    assert "lecture seule" in descriptions["scope"].lower()
    assert "date" in descriptions["rename"].lower() and "annul" in descriptions["rename"].lower()
    assert "EXIF" in descriptions["tags"] and "ExifTool" in descriptions["tags"]
    assert "peut être conservée" in descriptions["tags"]


def test_tools_guide_handles_missing_or_odd_specs(qt_app):
    page = tips_dialog.TipsPage([])
    assert [module_id for module_id, _name, _desc in page.tools] == ORDER
    assert [name for _module_id, name, _desc in page.tools] == [
        module_id.capitalize() for module_id in ORDER]
    broken = tips_dialog.TipsPage([
        None,
        SimpleNamespace(id="takeout", name="   ", icon=object()),
        SimpleNamespace(id="dedup", name=None, icon=None),
    ])
    assert [name for _module_id, name, _desc in broken.tools] == [
        module_id.capitalize() for module_id in ORDER]


def test_tools_titles_are_plain_text_and_do_not_animate(qt_app):
    spec = ModuleSpec(id="takeout", name="<b>Takeout</b>", tagline="…",
                      icon="info", entry="x:takeout", order=10)
    dlg = tips_dialog.TipsDialog([spec])
    titles = [label for label in dlg.findChildren(QLabel)
              if label.objectName() == "TipsToolTitle"]
    assert len(titles) == len(ORDER)
    assert all(label.textFormat() == Qt.TextFormat.PlainText for label in titles)
    assert any(label.text() == "<b>Takeout</b>" for label in titles)
    icon_titles = [label for label in titles if isinstance(label, IconLabel)]
    assert icon_titles and all(not title._animate for title in icon_titles)


def test_tips_tool_icons_do_not_animate(qt_app):
    """Dans Conseils, les pictogrammes d'outils restent fixes au survol."""
    dlg = tips_dialog.TipsDialog([_spec(module_id) for module_id in ORDER])
    assert dlg.tab_switch._icon_hover is None

    titles = [label for label in dlg.findChildren(IconLabel)
              if label.objectName() == "TipsStepTitle"]
    assert len(titles) == len(ORDER)
    assert all(not title._animate for title in titles)


def test_page_leaves_the_window_background_visible(qt_app):
    """Comme « Journaux et historique » : aucun fond propre, l'aurore de la fenêtre passe."""
    page = tips_dialog.TipsPage([])
    assert not page.autoFillBackground()
    assert not page.scroll.autoFillBackground()
    assert not page.scroll.viewport().autoFillBackground()
    assert not page.content_stack.autoFillBackground()
    # La boîte de dialogue autonome garde son verre : sa page ne peint rien non plus.
    assert not tips_dialog.TipsDialog([]).page.autoFillBackground()


def test_tips_tabs_reuse_the_glass_capsule_animation(qt_app):
    """La barre de Conseils est celle des autres pages, capsule animée comprise."""
    dlg = tips_dialog.TipsDialog([])
    dlg.resize(1000, 820)
    dlg.show()
    qt_app.processEvents()
    bar = dlg.tab_switch
    assert bar.isVisible()
    bar.setCurrentIndex(dlg.PRECAUTIONS)
    assert bar._animating
    QTest.qWait(350)
    qt_app.processEvents()
    assert not bar._animating
    dlg.close()


def test_only_the_visible_tab_drives_the_scroll_area(qt_app):
    """Le guide plus long ne fait pas défiler les autres onglets."""
    dlg = tips_dialog.TipsDialog([])
    dlg.show()
    qt_app.processEvents()
    scroll = dlg.findChild(QScrollArea, "TipsScroll")
    assert scroll is not None
    assert scroll.verticalScrollBar().maximum() == 0

    dlg.tab_switch.setCurrentIndex(dlg.TOOLS)
    qt_app.processEvents()
    assert scroll.verticalScrollBar().maximum() > 0
    scroll.verticalScrollBar().setValue(20)
    dlg.tab_switch.setCurrentIndex(dlg.TAKEOUT)
    qt_app.processEvents()
    assert scroll.verticalScrollBar().maximum() == 0
    assert scroll.verticalScrollBar().value() == 0
    dlg.close()


def test_cards_follow_their_content_height(qt_app):
    """Sans les deux notes supprimées, la carte ne doit plus s'étirer dans le vide."""
    dlg = tips_dialog.TipsDialog([])
    dlg.show()
    qt_app.processEvents()
    scroll = dlg.findChild(QScrollArea, "TipsScroll")
    assert scroll is not None
    assert scroll.verticalScrollBar().maximum() == 0

    for index in (dlg.TAKEOUT, dlg.PRECAUTIONS, dlg.TOOLS, dlg.QUALITY):
        page = dlg.content_stack.widget(index)
        card = page.findChild(Card)
        assert card is not None
        assert card.height() <= page.height()
        assert not card.body_layout.itemAt(card.body_layout.count() - 1).spacerItem()
        assert page.layout().itemAt(page.layout().count() - 1).spacerItem() is not None
    dlg.close()


def test_cards_keep_a_readable_width_on_a_wide_window(qt_app):
    """La carte ne s'étire pas sur toute la largeur quand le texte reste court."""
    dlg = tips_dialog.TipsDialog([])
    dlg.resize(1400, 900)
    dlg.show()
    qt_app.processEvents()
    for index in (dlg.TAKEOUT, dlg.PRECAUTIONS, dlg.TOOLS, dlg.QUALITY):
        page = dlg.content_stack.widget(index)
        card = page.findChild(Card)
        assert card is not None
        assert card.width() <= tips_dialog.TipsPage.CONTENT_MAX_WIDTH
    dlg.close()


def test_page_content_uses_the_same_centered_column_as_preferences(qt_app):
    """En-tête, onglets et cartes partagent la colonne centrée de la page Préférences."""
    page = tips_dialog.TipsPage([])
    page.resize(1400, 800)
    page.show()
    qt_app.processEvents()
    try:
        side = (page.width() - page.CONTENT_MAX_WIDTH) // 2
        margins = page.layout().contentsMargins()
        assert margins.left() == margins.right() == side
        assert page.header.x() == page.tab_switch.x() == page.scroll.x() == side
        assert page.header.width() == page.CONTENT_MAX_WIDTH
        assert page.tab_switch.width() == page.CONTENT_MAX_WIDTH
        assert page.scroll.width() == page.CONTENT_MAX_WIDTH
        for index in (page.TAKEOUT, page.PRECAUTIONS, page.TOOLS, page.QUALITY):
            page.content_stack.setCurrentIndex(index)
            qt_app.processEvents()
            card = page.content_stack.currentWidget().findChild(Card)
            assert card is not None
            assert card.x() == 0 and card.width() == page.CONTENT_MAX_WIDTH
    finally:
        page.close()

    page = tips_dialog.TipsPage([])
    page.resize(600, 500)
    page.show()
    qt_app.processEvents()
    try:
        margins = page.layout().contentsMargins()
        assert margins.left() == margins.right() == 16
        assert page.scroll.width() == page.width() - 32
        for index in (page.TAKEOUT, page.PRECAUTIONS, page.TOOLS, page.QUALITY):
            page.content_stack.setCurrentIndex(index)
            qt_app.processEvents()
            card = page.content_stack.currentWidget().findChild(Card)
            assert card is not None
            assert card.x() == 0
            assert card.width() == page.scroll.viewport().width()
    finally:
        page.close()


def test_precautions_include_the_copy_advice(qt_app):
    dlg = tips_dialog.TipsDialog([])
    assert len(dlg.precautions) >= 5
    assert all(title and description for title, description in dlg.precautions)
    assert any("copie" in title.lower() for title, _description in dlg.precautions)
    assert any("copie" in description.lower() for _title, description in dlg.precautions)


def test_guide_follows_the_language(qt_app):
    from azimut.core import i18n
    assert i18n.install(qt_app, "en").active == "en"
    try:
        dlg = tips_dialog.TipsDialog([])
        assert dlg.windowTitle() == "Tips"
        descriptions = {module_id: desc for module_id, _name, desc in dlg.steps}
        assert ("Restore dates and GPS positions from a Google Photos export into your files"
                == descriptions["takeout"])
        assert dlg.tab_switch.tabText(dlg.TOOLS) == "Tools"
        assert dlg.tab_switch.tabText(dlg.QUALITY) == "Quality and CRF"
        tools = {module_id: desc for module_id, _name, desc in dlg.tools}
        assert "BLAKE2b" in tools["dedup"]
        assert "ExifTool" in tools["tags"] and "can be kept" in tools["tags"]
        quality = {title: desc for title, desc, _icon in dlg.quality}
        assert any("Constant Rate Factor" in desc for desc in quality.values())
        assert "Quality or Distance by format" in quality
    finally:
        i18n.uninstall(qt_app)
