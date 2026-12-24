"""Tests : registre des langues, détection système, repli et catalogues Qt."""
from __future__ import annotations

import os
import xml.etree.ElementTree as ET
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QLibraryInfo, QLocale, Qt, QTranslator

from azimut.core import i18n
from azimut.core.prefs import DEFAULTS, Preferences


ATLAS_HINT = "Ouvrez un module, ou déposez-y des fichiers ou des dossiers."
CATALOG_CODES = tuple(entry.code for entry in i18n.LANGUAGES if entry.code != i18n.SOURCE_LANGUAGE)


def _atlas_entries(path: Path) -> dict[tuple[str, str], str]:
    """Traductions d'un catalogue, indexées par (contexte, source).

    Les entrées « vanished » (texte retiré du code) et les entrées sans texte sont
    ignorées. Une entrée « unfinished » qui porte une proposition est incluse : lrelease
    la compile et l'application l'affiche déjà.
    """
    entries: dict[tuple[str, str], str] = {}
    for context in ET.parse(path).getroot().findall("context"):
        for message in context.findall("message"):
            translation = message.find("translation")
            if translation is not None and translation.get("type") == "vanished":
                continue
            text = (message.findtext("translation") or "").strip()
            if text:
                entries[(context.findtext("name") or "", message.findtext("source") or "")] = text
    return entries


def _messages(path: Path) -> set[tuple[str, str]]:
    """(contexte, source) des entrées actives d'un catalogue.

    Les entrées « vanished » (texte retiré du code) sont ignorées par précaution :
    ``tools/update_translations.py`` les purge (``lupdate -no-obsolete``), donc elles ne
    devraient plus exister, mais un catalogue édité à la main pourrait en réintroduire.
    """
    root = ET.parse(path).getroot()
    entries = set()
    for context in root.findall("context"):
        for message in context.findall("message"):
            translation = message.find("translation")
            if translation is not None and translation.get("type") == "vanished":
                continue
            entries.add((context.findtext("name") or "", message.findtext("source") or ""))
    return entries


def _atlas_hint_translation(path: Path) -> str:
    """Traduction de la consigne Azimut dans un catalogue .ts."""
    root = ET.parse(path).getroot()
    translations = [
        msg.findtext("translation") or ""
        for context in root.findall("context") if context.findtext("name") == "AtlasWindow"
        for msg in context.findall("message") if msg.findtext("source") == ATLAS_HINT
    ]
    assert translations and translations[0].strip(), path.name
    return translations[0].strip()


# ── Registre ─────────────────────────────────────────────────────────────
def test_registry_offers_more_than_twenty_languages():
    codes = [entry.code for entry in i18n.LANGUAGES]
    assert len(codes) >= 20
    assert len(set(codes)) == len(codes)
    assert {"fr", "en", "de", "es", "it", "pt", "pt-BR", "zh-Hans"} <= set(codes)
    assert all(entry.native_name and entry.english_name for entry in i18n.LANGUAGES)


def test_language_lookup_accepts_variants():
    assert i18n.language("pt_br").code == "pt-BR"
    assert i18n.language_name("de-AT") == "Deutsch"
    assert i18n.language("xx") is None
    assert i18n.language_name("xx") == "xx"


@pytest.mark.parametrize("tag,expected", [
    ("pt_BR", "pt-BR"),
    ("pt-br", "pt-BR"),
    ("pt-PT", "pt"),
    ("en-US", "en"),
    ("fr_FR.UTF-8", "fr"),
    ("de", "de"),
    ("zh_TW", "zh-Hant"),
    ("zh-Hans-CN", "zh-Hans"),
    ("iw", "he"),
    ("no", "nb"),
    ("  es-ES  ", "es"),
])
def test_normalize_language(tag, expected):
    assert i18n.normalize_language(tag) == expected


def test_normalize_rejects_unknown_and_non_strings():
    assert i18n.normalize_language("xx-YY") == ""
    assert i18n.normalize_language("") == ""
    assert i18n.normalize_language(None) == ""
    assert i18n.normalize_language(42) == ""


@pytest.mark.parametrize("tag", ["in", "ji"])
def test_normalize_never_returns_a_code_outside_the_registry(tag):
    """I18N-002 : « in » (indonésien) et « ji » (yiddish) n'ont pas de catalogue : résultat vide, pas « id » / « yi »."""
    assert i18n.normalize_language(tag) == ""


def test_every_alias_targets_a_language_of_the_registry():
    assert all(target in i18n._BY_CODE for target in i18n._ALIASES.values())


# ── Détection et repli ───────────────────────────────────────────────────
def test_detect_language_takes_first_known_tag():
    assert i18n.detect_language(["xx-YY", "pt_BR", "en-US"]) == "pt-BR"
    assert i18n.detect_language([]) == ""


def test_resolve_language_fallback_chain():
    available = ("en", "de")
    assert i18n.resolve_language("de", ui_languages=["es-ES"], available=available) == "de"
    assert i18n.resolve_language(i18n.AUTO, ui_languages=["de-DE"], available=available) == "de"
    # choix sans catalogue → langue détectée, puis anglais, puis français source
    assert i18n.resolve_language("ja", ui_languages=["es-ES"], available=available) == "en"
    assert i18n.resolve_language(i18n.AUTO, ui_languages=["es-ES"], available=()) == "fr"
    assert i18n.resolve_language("en", ui_languages=[], available=()) == "fr"


def test_catalog_path_follows_qt_naming():
    assert i18n.catalog_path("pt-BR").name == "azimut_pt_BR.qm"
    assert i18n.catalog_path("auto").name == "azimut.qm"


def test_qt_catalog_code_follows_qt_naming():
    """Qt nomme ses catalogues chinois par région : zh_CN / zh_TW, pas zh_Hans / zh_Hant."""
    assert i18n.qt_catalog_code("zh-Hans") == "zh_CN"
    assert i18n.qt_catalog_code("zh-Hant") == "zh_TW"
    assert i18n.qt_catalog_code("pt-BR") == "pt_BR"
    assert i18n.qt_catalog_code("de") == "de"


def test_available_languages_reads_compiled_catalogs(monkeypatch, tmp_path):
    for name in ("azimut_en.qm", "azimut_pt_BR.qm", "azimut_zz.qm", "autre_en.qm"):
        (tmp_path / name).write_bytes(b"")
    monkeypatch.setattr(i18n, "translations_dir", lambda: tmp_path)
    assert i18n.available_languages() == ("en", "pt-BR")
    assert i18n.has_catalog("pt_br")
    assert not i18n.has_catalog("zz")
    assert i18n.is_available("fr")                 # langue source : toujours affichable
    assert not i18n.is_available("zz")


def test_available_languages_without_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(i18n, "translations_dir", lambda: tmp_path / "absente")
    assert i18n.available_languages() == ()


def test_shipped_catalogs_are_present():
    """Chaque langue offerte doit avoir son catalogue compilé, sinon elle resterait sans effet."""
    available = set(i18n.available_languages())
    expected = {entry.code for entry in i18n.LANGUAGES} - {i18n.SOURCE_LANGUAGE}
    assert expected <= available


def test_import_completion_message_is_translated_in_every_catalog():
    """Le message affiché après un import doit être traduit dans les 27 catalogues."""
    for path in sorted(i18n.translations_dir().glob("azimut_*.ts")):
        root = ET.parse(path).getroot()
        translations = [
            msg.findtext("translation") or ""
            for context in root.findall("context") if context.findtext("name") == "ImportProgress"
            for msg in context.findall("message") if msg.findtext("source") == "Importation terminée !"
        ]
        assert translations and translations[0].strip(), path.name


def test_import_completion_translation_is_loaded(qapp):
    i18n.install(qapp, "en")
    try:
        assert QCoreApplication.translate("ImportProgress", "Importation terminée !") == "Import complete!"
    finally:
        i18n.uninstall(qapp)


def test_every_catalog_lists_the_same_messages():
    """Un catalogue périmé (ou régénéré seul) ferait réapparaître le français : tous doivent être en phase."""
    reference = _messages(i18n.catalog_path("en").with_suffix(".ts"))
    for path in sorted(i18n.translations_dir().glob("azimut_*.ts")):
        assert _messages(path) == reference, f"{path.name} n'est pas synchronisé avec le code"


def test_missing_reports_a_string_absent_from_a_catalog(tmp_path):
    """Le contrôle de couverture signale une chaîne du code qu'un catalogue ne contient pas."""
    from tools.update_translations import _missing_in_catalogs
    catalog = tmp_path / "azimut_test.ts"
    catalog.write_text(
        '<?xml version="1.0" encoding="utf-8"?>'
        '<!DOCTYPE TS><TS version="2.1" language="en_US">'
        '<context><name>Demo</name>'
        '<message><source>Présente</source><translation>Present</translation></message>'
        '</context></TS>', encoding="utf-8")
    gaps = _missing_in_catalogs({("Demo", "Présente"), ("Demo", "Absente")}, [catalog])
    assert gaps == {"azimut_test.ts": {("Demo", "Absente")}}


def test_unfinished_reports_entries_without_translation(tmp_path):
    """Le contrôle strict signale une entrée sans traduction ; la release seule l'exige.

    Les catalogues peuvent contenir des entrées « unfinished » en attente de traduction :
    le tag de release lance ``--missing --strict`` pour refuser un paquet incomplet.
    """
    from tools.update_translations import _unfinished_messages
    catalog = tmp_path / "azimut_test.ts"
    catalog.write_text(
        '<?xml version="1.0" encoding="utf-8"?>'
        '<!DOCTYPE TS><TS version="2.1" language="en_US">'
        '<context><name>Demo</name>'
        '<message><source>Traduite</source><translation>Traduite</translation></message>'
        '<message><source>En attente</source>'
        '<translation type="unfinished"></translation></message>'
        '<message><source>Obsolète</source>'
        '<translation type="vanished">Old</translation></message>'
        '</context></TS>', encoding="utf-8")
    assert _unfinished_messages(catalog) == [("Demo", "En attente", "", "")]


def test_english_fallback_catalog_is_complete():
    """L'anglais sert de repli : une entrée vide ferait réapparaître le français."""
    from tools.update_translations import _unfinished_messages
    pending = _unfinished_messages(i18n.catalog_path("en").with_suffix(".ts"))
    assert not pending, "Entrées anglaises sans traduction :\n" + "\n".join(
        f"{context} · {source}" for context, source, _text, _where in pending[:20])


def test_kit_display_names_exist_in_every_catalog():
    """Les cinq noms affichés des kits restent traduits dans les 27 catalogues."""
    for path in sorted(i18n.translations_dir().glob("azimut_*.ts")):
        entries = _atlas_entries(path)
        for name in ("Azimut", "Lagon", "Aurore", "Signal", "Absinthe"):
            assert entries.get(("PreferencesPage", name)), (path.name, name)


def test_list_cell_keeps_line_breaks_visible():
    """La liste par langue montre les retours à la ligne et échappe les barres du tableau."""
    from tools.update_translations import _list_cell
    assert _list_cell("a\nb|c") == "a\\nb\\|c"


def test_lists_readme_describes_complete_catalogs(tmp_path, monkeypatch, capsys):
    """À zéro entrée en attente, le README ne doit pas afficher « langues à traduire »."""
    import tools.update_translations as translations
    # Catalogues complets dédiés : les vrais catalogues peuvent porter des traductions en attente.
    fixtures = []
    for real in sorted(i18n.translations_dir().glob("azimut_*.ts")):
        fixture = tmp_path / real.name
        fixture.write_text(
            '<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE TS><TS version="2.1" language="en">'
            '<context><name>Demo</name><message><source>Présente</source>'
            '<translation>Present</translation></message></context></TS>',
            encoding="utf-8")
        fixtures.append(fixture)
    monkeypatch.setattr(translations, "_catalogs", lambda: fixtures)
    monkeypatch.setattr(translations, "DOCS", tmp_path)
    assert translations.lists() == 0
    readme = (tmp_path / "README.md").read_text(encoding="utf-8")
    assert "Aucune traduction en attente" in readme
    assert "langues à traduire" not in readme
    assert "0 entrées" not in readme
    assert "27 catalogues sont complets" in readme
    assert "0 entrées" in capsys.readouterr().out


def test_ja_he_buttons_use_clear_ui_forms():
    """Boutons et libellés ja/he : formes d'interface correctes, sans niqqud ni faux ami."""
    ja = _atlas_entries(i18n.catalog_path("ja").with_suffix(".ts"))
    assert ja[("PersistentNotification", "Fermer")] == "閉じる"
    assert ja[("UpdateDialog", "Fermer")] == "閉じる"
    assert ja[("ModuleCard", "Ouvrir")] == "開く"
    assert ja[("AtlasWindow", "Quitter")] == "終了"
    assert ja[("ModuleWindow", "Démarrer")] == "開始"
    assert ja[("DedupWindow", "Supprimer")] == "削除"
    assert ja[("PathField", "Parcourir…")] == "参照…"
    assert ja[("PreferencesPage", "Enregistrer")] == "保存"
    assert ja[("ModuleWindow", "Rétablir")] == "やり直し"
    assert ja[("CodecPanel", "Rétablir")] == "リセット"
    convert_entries = [(source, text) for (context, source), text in ja.items()
                       if context == "ConvertWindow" and "non contrôlée" in source]
    assert convert_entries
    assert all("制御されていない" not in text and "未検証の画像" in text
               for source, text in convert_entries)
    he = _atlas_entries(i18n.catalog_path("he").with_suffix(".ts"))
    assert he[("ModuleCard", "Ouvrir")] == "פתח"
    assert he[("PreferencesPage", "Enregistrer")] == "שמור"
    assert he[("PersistentNotification", "Fermer")] == "סגור"
    assert he[("UpdateDialog", "Fermer")] == "סגור"
    assert he[("ModuleWindow", "Rétablir")] == "בצע שוב"
    assert he[("CodecPanel", "Rétablir")] == "אפס"
    assert he[("AtlasWindow", "Quitter")] == "יציאה"
    assert he[("PreferencesPage", "Thème")] == "ערכת נושא"
    assert he[("PreferencesPage", "Clair")] == "בהיר"
    assert he[("Dashboard", "Personnalisé")] == "מותאם אישית"
    assert he[("VideoPreview", "Lire")] == "נגן"
    assert he[("VideoPreview", "Volume")] == "עוצמת קול"
    assert he[("_GpsDialog", "Latitude :")] == "קו רוחב:"
    assert he[("ScopeTree", "identiques")] == "זהים"
    assert all(not any("\u0591" <= ch <= "\u05c7" for ch in text)
               for text in he.values()), "Niqqud résiduel dans le catalogue hébreu"


# ── Sens de lecture ──────────────────────────────────────────────────────
def test_is_rtl_follows_the_registry():
    assert i18n.is_rtl("ar") and i18n.is_rtl("he") and i18n.is_rtl("ar-SA")
    assert not i18n.is_rtl("fr") and not i18n.is_rtl("ja") and not i18n.is_rtl("")


@pytest.mark.parametrize("code", sorted(i18n.RTL_LANGUAGES))
def test_rtl_languages_switch_the_layout_direction(qapp, code):
    """Arabe et hébreu retournent toute l'interface ; une langue LTR la remet dans le sens courant."""
    i18n.install(qapp, code)
    try:
        assert i18n.active_language() == code
        assert qapp.layoutDirection() == Qt.LayoutDirection.RightToLeft
    finally:
        i18n.uninstall(qapp)
    i18n.install(qapp, "de")
    try:
        assert qapp.layoutDirection() != Qt.LayoutDirection.RightToLeft
    finally:
        i18n.uninstall(qapp)


def test_scope_tree_parent_child_templates_match_every_catalog():
    """Les en-têtes MÈRE/FILLE et le message d'écart ne doivent jamais rester littéraux (mère/fille)."""
    for path in sorted(i18n.translations_dir().glob("azimut_*.ts")):
        entries = _atlas_entries(path)
        parent = entries.get(("ScopeTree", "MÈRE : {details}"))
        child = entries.get(("ScopeTree", "FILLE : {details}"))
        assert parent and child, path.name
        expected = (parent.replace("{details}", "{name}") + "\n"
                    + child.replace("{details}", "{name2}"))
        assert entries.get(("ScopeTree", "MÈRE : {name}\nFILLE : {name2}")) == expected, path.name
        gap = entries.get(("ScopeTree", "Écart global calculé comme fille − mère.\n"
                                          "Un nombre négatif signale des éléments manquants dans la fille."))
        assert gap, path.name
        if path.stem.removeprefix("azimut_") in {"de", "ja", "he"}:
            forbidden = {"de": ("Mutter", "Tochter", "Mädchen"),
                         "ja": ("母", "娘", "女の子"),
                         "he": ("אמא", "נערה", "כבת")}[path.stem.removeprefix("azimut_")]
            for word in forbidden:
                assert word not in gap, (path.name, word)


def test_atlas_hint_is_translated_in_every_catalog():
    """La consigne d'accueil d'Azimut doit être traduite dans les 27 catalogues."""
    for path in sorted(i18n.translations_dir().glob("azimut_*.ts")):
        _atlas_hint_translation(path)


def test_atlas_hint_translation_is_loaded(qapp):
    i18n.install(qapp, "en")
    try:
        assert QCoreApplication.translate("AtlasWindow", ATLAS_HINT) == (
            "Open a module, or drop files or folders onto it.")
    finally:
        i18n.uninstall(qapp)


@pytest.mark.parametrize("code", CATALOG_CODES)
def test_welcome_translations_load_without_xml_entities(qapp, code):
    """L'accueil doit afficher du texte, jamais des entités XML comme ``&apos;``."""
    ts_path = i18n.catalog_path(code).with_suffix(".ts")
    expected = {key: value for key, value in _atlas_entries(ts_path).items()
                if key[0] == "WelcomeDialog"}
    assert expected
    translator = QTranslator()
    assert translator.load(str(i18n.catalog_path(code)))
    qapp.installTranslator(translator)
    try:
        for (context, source), translation in expected.items():
            assert "&apos;" not in translation and "&amp;" not in translation, source
            assert QCoreApplication.translate(context, source) == translation, source
    finally:
        qapp.removeTranslator(translator)


@pytest.mark.parametrize("code", CATALOG_CODES)
def test_atlas_hint_translation_is_loaded_from_every_compiled_catalog(qapp, code):
    """Chaque .qm compilé doit restituer la traduction écrite dans son .ts."""
    ts_path = i18n.catalog_path(code).with_suffix(".ts")
    expected = _atlas_hint_translation(ts_path)
    assert expected != ATLAS_HINT

    catalog = i18n.catalog_path(code)
    translator = QTranslator()
    assert translator.load(str(catalog)), catalog.name
    qapp.installTranslator(translator)
    try:
        assert QCoreApplication.translate("AtlasWindow", ATLAS_HINT) == expected
    finally:
        qapp.removeTranslator(translator)


# ── Préférence ───────────────────────────────────────────────────────────
def test_language_default_is_auto(tmp_prefs):
    assert DEFAULTS["language"] == i18n.AUTO
    assert tmp_prefs.get("language") == i18n.AUTO


def test_language_preference_is_normalized_and_persisted(tmp_prefs):
    tmp_prefs.set("language", "pt_br")
    assert tmp_prefs.get("language") == "pt-BR"
    assert Preferences(tmp_prefs.path).get("language") == "pt-BR"


def test_unknown_language_preference_falls_back_to_auto(tmp_prefs):
    tmp_prefs.set("language", "klingon")
    assert tmp_prefs.get("language") == i18n.AUTO


# ── Installation ─────────────────────────────────────────────────────────
@pytest.mark.parametrize("code,catalog", [("zh-Hans", "qtbase_zh_CN.qm"),
                                           ("zh-Hant", "qtbase_zh_TW.qm")])
def test_chinese_qt_catalog_is_loaded(qapp, code, catalog):
    """Les libellés standard de Qt (boutons, dialogues) doivent suivre la langue choisie."""
    qt_dir = Path(QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath))
    if not (qt_dir / catalog).is_file():
        pytest.skip(f"{catalog} absent de cette installation de Qt")
    i18n.install(qapp, code)
    try:
        assert i18n._QT_TRANSLATOR is not None
        assert QCoreApplication.translate("QPlatformTheme", "Cancel") != "Cancel"
    finally:
        i18n.uninstall(qapp)


def test_install_applies_catalog_and_uninstall_restores_source(qapp):
    state = i18n.install(qapp, "en")
    try:
        assert state.active == "en"
        assert state.fallback == "en"
        assert i18n.active_language() == "en"
        assert QCoreApplication.translate("ModuleWindow", "Démarrer") == "Start"
        assert QCoreApplication.translate("ModuleWindow", "Journal") == "Log"
    finally:
        i18n.uninstall(qapp)
    assert i18n.active_language() == i18n.SOURCE_LANGUAGE
    assert QCoreApplication.translate("ModuleWindow", "Démarrer") == "Démarrer"


def test_install_follows_system_language(qapp, monkeypatch):
    monkeypatch.setattr(i18n, "system_languages", lambda: ["de-DE", "en-US"])
    state = i18n.install(qapp, i18n.AUTO)
    try:
        assert state.detected == "de"
        assert state.active == "de"
    finally:
        i18n.uninstall(qapp)


def test_install_without_catalog_uses_detected_then_english(qapp, monkeypatch):
    catalogued = tuple(code for code in i18n.available_languages() if code != "ja")
    monkeypatch.setattr(i18n, "available_languages", lambda: catalogued)
    monkeypatch.setattr(i18n, "system_languages", lambda: ["es-ES"])
    state = i18n.install(qapp, "ja")                       # catalogue japonais simulé absent
    try:
        assert state.active == "es"                        # langue détectée
    finally:
        i18n.uninstall(qapp)

    monkeypatch.setattr(i18n, "system_languages", lambda: [])
    state = i18n.install(qapp, "ja")                       # aucune détection
    try:
        assert state.active == i18n.FALLBACK_LANGUAGE      # anglais par défaut
    finally:
        i18n.uninstall(qapp)


def test_install_loads_english_below_the_selected_language(qapp, monkeypatch):
    """Repli documenté : la langue choisie d'abord, l'anglais ensuite, la source en dernier."""
    calls = []
    real_load = i18n._load

    def spy(app, prefix, code, directory):
        calls.append((prefix, code))
        return real_load(app, prefix, code, directory)

    monkeypatch.setattr(i18n, "_load", spy)
    state = i18n.install(qapp, "de")
    try:
        assert state.active == "de"
        assert (i18n.CATALOG_PREFIX, "en") in calls
        assert calls.index((i18n.CATALOG_PREFIX, "en")) < calls.index((i18n.CATALOG_PREFIX, "de"))
    finally:
        i18n.uninstall(qapp)


def test_missing_translation_falls_back_to_english(qapp, monkeypatch):
    """Une entrée absente du catalogue actif doit s'afficher en anglais, jamais en français.

    On simule un catalogue japonais vide : l'anglais reste installé en dessous, comme dans
    :func:`i18n.install`, et Qt doit y remonter pour la chaîne manquante.
    """
    english = _atlas_entries(i18n.catalog_path("en").with_suffix(".ts"))
    source = "Embarqué"
    expected = english[("Dashboard", source)]
    real_load = i18n._load

    def load(app, prefix, code, directory):
        if (prefix, code) == (i18n.CATALOG_PREFIX, "ja"):
            translator = QTranslator(app)              # catalogue vide : aucune entrée
            app.installTranslator(translator)
            return translator
        return real_load(app, prefix, code, directory)

    monkeypatch.setattr(i18n, "_load", load)
    i18n.install(qapp, "ja")
    try:
        shown = QCoreApplication.translate("Dashboard", source)
    finally:
        i18n.uninstall(qapp)
    assert shown != source
    assert shown == expected


def test_install_source_language_keeps_source_strings(qapp):
    """Le français n'a pas de catalogue Azimut : les chaînes du code restent la référence."""
    state = i18n.install(qapp, "fr")
    try:
        assert state.active == "fr"
        assert i18n.active_language() == "fr"
        assert i18n._APP_TRANSLATOR is None
        assert QCoreApplication.translate("ModuleWindow", "Démarrer") == "Démarrer"
    finally:
        i18n.uninstall(qapp)


def test_source_language_loads_the_french_qt_catalog(qapp):
    """En français, les libellés standard de Qt (Oui/Non/OK/Annuler) doivent être traduits."""
    qt_dir = Path(QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath))
    if not (qt_dir / "qtbase_fr.qm").is_file():
        pytest.skip("qtbase_fr.qm absent de cette installation de Qt")
    i18n.install(qapp, "fr")
    try:
        assert i18n._QT_TRANSLATOR is not None
        assert QCoreApplication.translate("QPlatformTheme", "Cancel") == "Annuler"
        assert QCoreApplication.translate("QPlatformTheme", "Save") == "Enregistrer"
    finally:
        i18n.uninstall(qapp)


def test_source_language_applies_the_french_locale(qapp, monkeypatch):
    """Le français doit imposer les formats de date français, pas ceux de la locale système."""
    calls: list[str] = []
    real = i18n._apply_locale
    monkeypatch.setattr(i18n, "_apply_locale", lambda code: (calls.append(code), real(code)))
    QLocale.setDefault(QLocale("en_US"))
    i18n.install(qapp, "fr")
    try:
        assert calls == ["fr"]
        assert QLocale().language() == QLocale.Language.French
        assert QLocale().dateFormat(QLocale.FormatType.ShortFormat) == "dd/MM/yyyy"
    finally:
        i18n.uninstall(qapp)
