"""Tests : storage (LocalJsonStorage, singleton) et history (HistoryStore)."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import json
from datetime import datetime

import pytest

from azimut.core import i18n
from azimut.core import storage as storage_mod
from azimut.core.history import (
    HistoryEntry,
    HistoryStore,
    history_texts,
    render_summary_spec,
    translate_legacy_summary,
)
from azimut.core.paths import user_data_dir
from azimut.core.storage import LocalJsonStorage, StorageBackend, get_storage, set_storage


class MemoryStorage(StorageBackend):
    """Backend en mémoire pour tester l'abstraction."""

    def __init__(self) -> None:
        self.data: dict[tuple[str, str], dict] = {}

    def load(self, collection, key):
        return self.data.get((collection, key))

    def save(self, collection, key, data):
        self.data[(collection, key)] = json.loads(json.dumps(data))

    def delete(self, collection, key):
        self.data.pop((collection, key), None)

    def list_keys(self, collection):
        return sorted(k for c, k in self.data if c == collection)


# ── LocalJsonStorage ─────────────────────────────────────────────────────
def test_abstract_interface():
    with pytest.raises(TypeError):
        StorageBackend()                                              # type: ignore[abstract]


def test_roundtrip_and_layout(tmp_path):
    st = LocalJsonStorage(tmp_path)
    assert st.load("col", "a") is None
    st.save("col", "a", {"nom": "é", "n": [1, 2]})
    assert st.load("col", "a") == {"nom": "é", "n": [1, 2]}
    f = tmp_path / "col" / "a.json"
    assert f.is_file() and "é" in f.read_text(encoding="utf-8")       # UTF-8, non échappé
    st.save("col", "a", {"v": 2})                                     # écrasement
    assert st.load("col", "a") == {"v": 2}
    assert [p.name for p in (tmp_path / "col").iterdir()] == ["a.json"]   # aucun temporaire résiduel


def test_list_keys_and_delete(tmp_path):
    st = LocalJsonStorage(tmp_path)
    assert st.list_keys("vide") == []
    for k in ("b", "a", "c.d"):
        st.save("col", k, {"k": k})
    (tmp_path / "col" / "intrus.txt").write_text("x")
    assert st.list_keys("col") == ["a", "b", "c.d"]
    st.delete("col", "b")
    st.delete("col", "inexistant")                                    # sans erreur
    assert st.list_keys("col") == ["a", "c.d"]
    assert st.load("col", "b") is None


def test_corrupt_or_non_object_returns_none(tmp_path):
    st = LocalJsonStorage(tmp_path)
    (tmp_path / "col").mkdir()
    (tmp_path / "col" / "x.json").write_text("{cassé", encoding="utf-8")
    (tmp_path / "col" / "y.json").write_text("[1, 2]", encoding="utf-8")
    assert st.load("col", "x") is None
    assert st.load("col", "y") is None


def test_save_requires_dict(tmp_path):
    with pytest.raises(TypeError):
        LocalJsonStorage(tmp_path).save("c", "k", [1])                # type: ignore[arg-type]


def test_malicious_names_neutralized(tmp_path):
    root = tmp_path / "root"
    st = LocalJsonStorage(root)
    st.save("col", "../x", {"v": 1})
    assert not (tmp_path / "x.json").exists() and not (root / "x.json").exists()
    assert st.load("col", "../x") == {"v": 1}
    assert st.list_keys("col") == [".._x"]
    st.save("..", "evil", {"v": 2})                                   # collection « .. »
    st.save("a/b\\c", "k", {"v": 3})
    st.save(".", "", {"v": 4})
    written = [p for p in tmp_path.rglob("*.json")]
    assert written and all(root in p.parents for p in written)
    assert st.load("..", "evil") == {"v": 2}


def test_non_serializable_values_do_not_crash(tmp_path):
    st = LocalJsonStorage(tmp_path)
    st.save("c", "k", {"chemin": tmp_path})                           # converti en chaîne
    assert st.load("c", "k") == {"chemin": str(tmp_path)}


# ── singleton ────────────────────────────────────────────────────────────
def test_get_set_storage(monkeypatch):
    monkeypatch.setattr(storage_mod, "_storage", None)                # restauré à la fin du test
    default = get_storage()
    assert isinstance(default, LocalJsonStorage) and get_storage() is default
    assert default.root == user_data_dir() / "storage"
    mem = MemoryStorage()
    set_storage(mem)
    assert get_storage() is mem


# ── HistoryStore ─────────────────────────────────────────────────────────
def _e(module: str = "convert", n: int = 0, **kw) -> HistoryEntry:
    return HistoryEntry(module=module, action="Action", summary=f"résumé {n}", **kw)


def test_history_add_fills_timestamp_and_order():
    hs = HistoryStore(MemoryStorage())
    assert hs.recent() == []
    first = _e(n=1)
    hs.add(first)
    assert first.timestamp                                            # rempli sur l'entrée
    datetime.fromisoformat(first.timestamp)
    fixed = _e(n=2)
    fixed.timestamp = "2020-01-02T03:04:05"
    hs.add(fixed)
    hs.add(_e(n=3, ok=4, errors=1, details={"fichiers": ["a", "b"]}))
    rec = hs.recent()
    assert [r.summary for r in rec] == ["résumé 3", "résumé 2", "résumé 1"]   # plus récent d'abord
    assert rec[1].timestamp == "2020-01-02T03:04:05"
    assert (rec[0].ok, rec[0].errors, rec[0].details) == (4, 1, {"fichiers": ["a", "b"]})
    assert len(hs.recent(limit=2)) == 2 and hs.recent(limit=0) == []


def test_history_document_layout():
    mem = MemoryStorage()
    HistoryStore(mem).add(_e(n=1))
    assert list(mem.data) == [("history", "entries")]
    doc = mem.data[("history", "entries")]
    assert list(doc) == ["entries"] and doc["entries"][0]["module"] == "convert"


def test_history_filter_by_module():
    hs = HistoryStore(MemoryStorage())
    for i, m in enumerate(["convert", "tags", "convert", "dedup"]):
        hs.add(_e(m, i))
    assert [r.summary for r in hs.recent(module="convert")] == ["résumé 2", "résumé 0"]
    assert hs.recent(module="json") == []
    assert len(hs.recent()) == 4


def test_history_truncation():
    hs = HistoryStore(MemoryStorage(), max_entries=3)
    for i in range(5):
        hs.add(_e(n=i))
    assert [r.summary for r in hs.recent()] == ["résumé 4", "résumé 3", "résumé 2"]


def test_history_clear():
    hs = HistoryStore(MemoryStorage())
    for i, m in enumerate(["convert", "tags", "convert"]):
        hs.add(_e(m, i))
    hs.clear("convert")
    assert [r.module for r in hs.recent()] == ["tags"]
    hs.clear()
    assert hs.recent() == []
    hs.clear()                                                        # sur vide : sans erreur


def test_history_tolerates_bad_documents():
    mem = MemoryStorage()
    mem.data[("history", "entries")] = {"entries": [
        "pas un dict", {"action": "sans module"}, {"module": "tags", "ok": "x"},
        {"module": "tags", "action": "Ok", "summary": "bon", "details": "ignoré"}]}
    hs = HistoryStore(mem)
    rec = hs.recent()
    assert len(rec) == 1 and rec[0].summary == "bon" and rec[0].details == {}
    mem.data[("history", "entries")] = {"entries": "cassé"}
    assert hs.recent() == []
    hs.add(_e(n=1))                                                   # repart d'une liste saine
    assert len(hs.recent()) == 1


def test_history_follows_global_storage(monkeypatch, tmp_path):
    monkeypatch.setattr(storage_mod, "_storage", None)
    mem = MemoryStorage()
    set_storage(mem)
    hs = HistoryStore()                                               # sans backend explicite
    hs.add(_e(n=1))
    assert ("history", "entries") in mem.data
    other = LocalJsonStorage(tmp_path)
    set_storage(other)
    assert hs.recent() == []                                          # suit le nouveau singleton
    hs.add(_e(n=2))
    assert (tmp_path / "history" / "entries.json").is_file()


def test_history_with_local_storage(tmp_path):
    hs = HistoryStore(LocalJsonStorage(tmp_path), max_entries=2)
    for i in range(3):
        hs.add(_e(n=i, details={"d": i}))
    assert [r.details["d"] for r in HistoryStore(LocalJsonStorage(tmp_path)).recent()] == [2, 1]


# ── Traduction des résumés d'historique ──────────────────────────────────
_CONVERT_LEGACY = (
    "12 converti(s), 1 copié(s), 0 source(s) conservée(s), 0 déjà converti(s), "
    "0 non pris en charge, 0 erreur(s) ; gain : 10 Mo ; métadonnées Takeout : 2, "
    "sans JSON : 1 ; pistes audio ignorées : 2")
_DEDUP_LEGACY = (
    "10 fichier(s) analysé(s), 2 groupe(s) (2 identique(s), 1 similaire(s)), "
    "gain libérable : 1,2 Go")
_SCOPE_LEGACY = "mère 10 / 2 · fille 9 / 2 · 1 · contenu vérifié"
_AUDIT_LEGACY = "mère 10 / 2 · fille 9 / 2 · 1 · contenu non vérifié pour 3 fichier(s)"


@pytest.mark.parametrize("lang,expected", [
    ("de", ("konvertiert", "Takeout-Metadaten", "übersprungene Audiotitel",
            "2 identisch, 1 ähnlich", "Eltern 10 / 2", "Kind 9 / 2", "Inhalt geprüft",
            "nicht verifizierter Inhalt für 3-Datei(en)")),
    ("ja", ("変換", "Takeout メタデータ", "スキップされたオーディオ トラック",
            "同一 2 件, 類似 1 件", "親 10 / 2", "子 9 / 2", "内容確認済み",
            "3 ファイルの未検証のコンテンツ")),
    ("he", ("הומרו", "מטא-נתוני Takeout", "רצועות אודיו שדילג עליהן",
            "2 זהים, 1 דומים", "אב 10 / 2", "בן 9 / 2", "התוכן אומת",
            "תוכן לא מאומת עבור קבצי 3")),
])
def test_legacy_composite_summaries_follow_active_language(qapp, lang, expected):
    """Un ancien résumé (clauses, répartition imbriquée, audit) reste traduit dans la langue active."""
    i18n.install(qapp, lang)
    try:
        convert = translate_legacy_summary(_CONVERT_LEGACY)
        dedup = translate_legacy_summary(_DEDUP_LEGACY)
        scope = translate_legacy_summary(_SCOPE_LEGACY)
        audit = translate_legacy_summary(_AUDIT_LEGACY)
    finally:
        i18n.uninstall(qapp)
    for text in (convert, dedup, scope, audit):
        assert "fichier(s)" not in text and "métadonnées" not in text.lower()
        assert "converti(s)" not in text and "mère" not in text and "fille" not in text
    assert "contenu vérifié" not in scope and "contenu non vérifié" not in audit
    assert all(token in (" ".join((convert, dedup, scope, audit))) for token in expected)


def test_legacy_summary_handles_unknown_text_order_and_whitespace(qapp):
    """Clauses multiples, ordre inversé, texte inconnu et espaces de bord ne cassent rien."""
    i18n.install(qapp, "en")
    try:
        assert translate_legacy_summary(None) == ""
        assert translate_legacy_summary("") == ""
        assert translate_legacy_summary("   ") == "   "
        assert translate_legacy_summary(123) == "123"
        unknown = "Texte inconnu, avec virgules ; et point-virgule"
        assert translate_legacy_summary(unknown) == unknown
        assert translate_legacy_summary(" ; pistes audio ignorées : 2") == " ; audio tracks skipped: 2"
        assert translate_legacy_summary(" · contenu vérifié") == " · content checked"
        assert translate_legacy_summary("  Échec : boom ; pistes audio ignorées : 2  ") == (
            "  Failed: boom ; audio tracks skipped: 2  ")
        assert translate_legacy_summary("Échec : ") == "Failed: "
        out = translate_legacy_summary(
            "12 converti(s), 1 copié(s), 0 source(s) conservée(s), 0 déjà converti(s), "
            "0 non pris en charge, 0 erreur(s) ; gain : 10 Mo ; sous-titres ignorés : 2 ; "
            "pistes audio ignorées : 2")
        assert out.startswith(
            "12 converted, 1 copied, 0 source(s) kept, 0 already converted, 0 unsupported, "
            "0 error(s); gain: 10 Mo ; subtitles skipped: 2 ; audio tracks skipped: 2")
    finally:
        i18n.uninstall(qapp)


def test_history_texts_prefers_structure_and_falls_back_safely(qapp):
    """Le résumé structuré suit la langue ; un plan vide ou des détails cassés retombent sur le texte."""
    i18n.install(qapp, "de")
    try:
        structured = HistoryEntry(
            module="convert", action="Conversion", summary="ignoré",
            details={"summary": {"context": "ModuleWindow",
                                 "parts": [["Traitement annulé.", {}]]}})
        assert history_texts(structured) == ("Konvertierung", "Verarbeitung abgebrochen.")
        fallback = HistoryEntry(
            module="convert", action="Conversion", summary="Traitement annulé.",
            details={"summary": {"context": "ModuleWindow", "parts": []}})
        assert history_texts(fallback) == ("Konvertierung", "Verarbeitung abgebrochen.")
        assert history_texts(HistoryEntry(
            module="convert", action="Conversion", summary="Traitement annulé.",
            details="cassé")) == ("Konvertierung", "Verarbeitung abgebrochen.")
        assert render_summary_spec(None) == ""
        assert render_summary_spec({"context": "Inconnu", "parts": [["Bonjour {name}", {}]]}) == ""
        cycle = {"context": "ModuleWindow", "parts": []}
        cycle["parts"].append(["Échec : {reason}", {"reason": cycle}])
        assert render_summary_spec(cycle) == ""
        assert history_texts(HistoryEntry(module="m", action="Action", summary="",
                                          details={"summary": {"context": "X", "parts": "cassé"}})) == (
            "Action", "")
    finally:
        i18n.uninstall(qapp)


@pytest.mark.parametrize("lang,expected", [
    ("de", ("10 Datei(en)", "2 Ordner", "9 Datei(en)", "nicht verifizierter Inhalt für 3-Datei(en)")),
    ("en", ("10 file(s)", "2 folder(s)", "9 file(s)", "content not checked for 3 file(s)")),
    ("ja", ("10 ファイル", "2 フォルダー", "9 ファイル", "3 ファイルの未検証のコンテンツ")),
    ("he", ("10 קבצים", "2 תיקיות", "9 קבצים", "תוכן לא מאומת עבור קבצי 3")),
])
def test_legacy_scope_head_summaries_translate_counts_and_empty_audit(qapp, lang, expected):
    """Ancien résumé Scope réel de HEAD : comptes fr_count traduits, audit vide accepté."""
    i18n.install(qapp, lang)
    try:
        full = translate_legacy_summary(
            "mère 10 fichiers / 2 dossiers · fille 9 fichiers / 2 dossiers · "
            "1 dossier différent · contenu non vérifié pour 3 fichiers")
        empty_audit = translate_legacy_summary(
            "mère 10 fichiers / 2 dossiers · fille 9 fichiers / 2 dossiers · 1 dossier différent")
        old_audit = translate_legacy_summary(
            "mère 10 / 2 · fille 9 / 2 · 1 · contenu non vérifié pour 3 fichiers")
    finally:
        i18n.uninstall(qapp)
    for text in (full, empty_audit, old_audit):
        assert not any(word in text for word in ("fichier", "dossier", "mère", "fille", "contenu", "différent"))
    assert all(token in full for token in expected)
    assert "1 dossier différent" not in full
    assert not empty_audit.endswith((" · ", " ·", " " ))
    assert "content not checked" not in empty_audit and "nicht verifizierter" not in empty_audit
    assert expected[-1] in old_audit


@pytest.mark.parametrize("stored_lang,active_lang,forbidden,expected", [
    ("de", "en", ("Dateien", "Ordner", "Eltern", "Inhalt nicht"), "parent 12 file(s)"),
    ("ja", "he", ("変換", "コピー", "エラー", "削減量"), "תיקיית אב: 12 קבצים"),
    ("he", "ja", ("הומרו", "הועתקו", "שגיאות", "רווח"), "親フォルダー: 12 ファイル"),
    ("en", "de", ("file(s)", "folder(s)", "parent", "content checked"), "Datei(en)"),
])
def test_legacy_scope_saved_in_any_language_follows_active_language(qapp, stored_lang, active_lang,
                                                              forbidden, expected):
    """Une entrée Scope ancienne enregistrée dans une autre langue est retraduite."""
    stored_text = {
        "de": ("Eltern 12 fichiers / 2 dossiers · Kind 9 fichiers / 2 dossiers · "
               "1 dossier différent · Inhalt nicht geprüft für 3 fichiers"),
        "ja": ("親フォルダー: 12 ファイル / 2 フォルダー · 子フォルダー: 9 ファイル / 2 フォルダー · "
               "1 個の異なるフォルダー · 3 ファイルの未検証のコンテンツ"),
        "he": ("תיקיית אב: 12 קבצים / 2 תיקיות · תיקיית בן: 9 קבצים / 2 תיקיות · "
               "1 תיקיות שונות · תוכן לא מאומת עבור קבצי 3"),
        "en": ("parent 12 file(s) / 2 folder(s) · child 9 file(s) / 2 folder(s) · "
               "1 differing folder(s) · content not checked for 3 file(s)"),
    }[stored_lang]
    i18n.install(qapp, active_lang)
    try:
        translated = translate_legacy_summary(stored_text)
    finally:
        i18n.uninstall(qapp)
    assert not any(word in translated for word in forbidden)
    assert expected in translated
    assert "12" in translated and "3" in translated


@pytest.mark.parametrize("stored_lang,active_lang,forbidden,expected", [
    ("de", "en", ("konvertiert", "übersprungen", "Gewinn", "Quelle"), "12 converted"),
    ("de", "ja", ("konvertiert", "übersprungen", "Gewinn", "Quelle"), "変換 12 件"),
    ("ja", "he", ("変換", "スキップされた", "削減量", "コピー"), "הומרו 12"),
    ("he", "en", ("הומרו", "הועתקו", "רצועות אודיו", "רווח"), "12 converted"),
])
def test_legacy_convert_saved_in_other_language_is_retranslated(qapp, stored_lang, active_lang,
                                                              forbidden, expected):
    """Clauses et paramètres d'un ancien résumé Convert enregistré dans une autre langue suivent la langue active."""
    stored_text = {
        "de": ("12 konvertiert, 1 kopiert, 0 Quelle(n) behalten, 0 bereits konvertiert, "
               "0 nicht unterstützt, 0 Fehler; Gewinn: 10 Mo ; übersprungene Audiotitel: 2"),
        "ja": ("変換 12 件、コピー 1 件、元ファイル保持 0 件、変換済み 0 件、非対応 0 件、エラー 0 件、"
               "削減量 10 Mo ; スキップされたオーディオ トラック: 2"),
        "he": ("הומרו 12, הועתקו 1, מקורות נשמרו 0, כבר הומרו 0, לא נתמכים 0, 0 שגיאות; "
               "רווח: 10 Mo ; רצועות אודיו שדילג עליהן: 2"),
    }[stored_lang]
    i18n.install(qapp, active_lang)
    try:
        translated = translate_legacy_summary(stored_text)
    finally:
        i18n.uninstall(qapp)
    assert not any(word in translated for word in forbidden)
    assert expected in translated
    assert "10 Mo" in translated and "2" in translated


def test_legacy_dedup_saved_localized_keeps_nested_kinds_translated(qapp):
    """La répartition imbriquée d'un ancien résumé Dedup traduit reste retraduite d'une langue à l'autre."""
    i18n.install(qapp, "de")
    try:
        saved = translate_legacy_summary(_DEDUP_LEGACY)
    finally:
        i18n.uninstall(qapp)
    assert "identisch" in saved and "ähnlich" in saved
    i18n.install(qapp, "ja")
    try:
        translated = translate_legacy_summary(saved)
    finally:
        i18n.uninstall(qapp)
    assert "Datei(en)" not in translated and "Gruppe(n)" not in translated
    assert "解析" in translated and "同一" in translated and "類似" in translated


def test_storage_rejects_oversized_and_deep_documents(tmp_path, monkeypatch):
    st = LocalJsonStorage(tmp_path)
    st.save("col", "big", {"data": "x" * 100})
    monkeypatch.setattr(storage_mod, "MAX_DOCUMENT_BYTES", 50)
    assert st.load("col", "big") is None
    (tmp_path / "col" / "deep.json").write_text(
        '{"a":' * 5000 + "1" + "}" * 5000, encoding="utf-8")
    assert st.load("col", "deep") is None


@pytest.mark.skipif(os.name == "nt", reason="liens symboliques POSIX")
def test_storage_refuses_symlink_document(tmp_path):
    st = LocalJsonStorage(tmp_path)
    (tmp_path / "col").mkdir()
    real = tmp_path / "real.json"
    real.write_text('{"v": 1}', encoding="utf-8")
    (tmp_path / "col" / "link.json").symlink_to(real)
    assert st.load("col", "link") is None


def test_render_summary_spec_tolerates_bad_format_references():
    class Bad:
        @property
        def real(self):
            raise AttributeError("boom")

        def __getitem__(self, item):
            raise TypeError("boom")

    spec = {"context": "ModuleWindow", "parts": [
        ["Essai {v.real}", {"v": Bad()}],
        ["Essai {v[0]}", {"v": Bad()}],
    ]}
    assert render_summary_spec(spec) == ""
    without_params = {"context": "ModuleWindow", "parts": [
        ["Essai {v.real}", {}],
        ["Essai {v[0]}", {}],
    ]}
    assert render_summary_spec(without_params) == ""


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO POSIX")
def test_storage_refuses_fifo_document(tmp_path):
    import time

    st = LocalJsonStorage(tmp_path)
    path = st.path_for("col", "fifo")
    path.parent.mkdir(parents=True, exist_ok=True)
    os.mkfifo(path)
    started = time.monotonic()
    assert st.load("col", "fifo") is None
    assert time.monotonic() - started < 1.0


def test_translation_generation_changes_on_install_and_uninstall(qapp):
    from azimut.core import i18n as i18n_mod

    before = i18n_mod.translation_generation()
    i18n.install(qapp, "en")
    installed = i18n_mod.translation_generation()
    assert installed != before
    i18n.uninstall(qapp)
    assert i18n_mod.translation_generation() != installed
