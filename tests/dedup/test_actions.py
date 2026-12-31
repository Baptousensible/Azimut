from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import csv
import errno
import json
import shutil
import sys
import types
from pathlib import Path

import pytest

from azimut.core import fsutil
from azimut.modules.dedup import actions
from azimut.modules.dedup.actions import (
    MODE_DELETE,
    MODE_QUARANTINE,
    MODE_TRASH,
    ApplyOptions,
    apply_groups,
    export_report,
    plan_deletions,
    undo_journal,
)
from azimut.modules.dedup.engine import Hooks, ScanOptions, full_digest, quick_digest, scan
from azimut.modules.dedup.model import (
    ACTION_DELETE,
    ACTION_KEEP,
    KIND_EXACT,
    KIND_LIVE,
    KIND_MODIFIED,
    KIND_SIMILAR,
    FileItem,
    Group,
)


def write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def make_scene(tmp_path: Path, protect_a: bool = False):
    """A contient 2 fichiers, B leurs copies (+ un fichier unique) ; B est proposé à la suppression."""
    a, b = tmp_path / "a", tmp_path / "b"
    write(a / "one.bin", b"1" * 500)
    write(a / "sub" / "two.bin", b"2" * 800)
    write(b / "copie_one.bin", b"1" * 500)
    write(b / "deep" / "dir" / "copie_two.bin", b"2" * 800)
    write(b / "unique.bin", b"U" * 300)
    res = scan(ScanOptions(folder_a=a, folder_b=b, protect_a=protect_a))
    assert len(res.groups) == 2
    return a, b, res.groups


def journal_of(tmp_path: Path) -> Path:
    found = list(tmp_path.glob("Quarantaine_*/journal.csv"))
    assert len(found) == 1
    return found[0]


def read_journal(path: Path) -> list[dict]:
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


# ── Quarantaine ───────────────────────────────────────────────────────

def test_quarantine_moves_right_files_and_writes_journal_before_move(tmp_path, monkeypatch):
    a, b, groups = make_scene(tmp_path)
    real_move = actions.move_no_replace
    checks: list[bool] = []

    def spy(src, dst, *args, **kwargs):
        if Path(src).is_relative_to(tmp_path):
            rows = read_journal(journal_of(tmp_path))
            checks.append(str(src) in {r["chemin_original"] for r in rows})   # déjà journalisé ?
        return real_move(src, dst, *args, **kwargs)

    monkeypatch.setattr(actions, "move_no_replace", spy)
    report = apply_groups(groups, ApplyOptions(MODE_QUARANTINE, quarantine_parent=tmp_path))
    assert report.moved == 2 and report.errors == 0 and not report.skipped
    assert checks == [True, True]
    assert (a / "one.bin").exists() and (a / "sub" / "two.bin").exists()
    assert (b / "unique.bin").exists()
    assert not (b / "copie_one.bin").exists()
    qdir = report.quarantine_dir
    assert qdir is not None and qdir.name.startswith("Quarantaine_")
    assert (qdir / "B" / "copie_one.bin").read_bytes() == b"1" * 500
    assert (qdir / "B" / "deep" / "dir" / "copie_two.bin").exists()
    rows = read_journal(report.journal)
    assert list(rows[0].keys()) == ["chemin_original", "chemin_quarantaine", "cote", "taille",
                                    "empreinte", "chemin_relatif", "signature"]
    assert all(len(row["signature"]) == 64 for row in rows)
    assert {(r["cote"], r["taille"]) for r in rows} == {("B", "500"), ("B", "800")}
    assert {r["chemin_relatif"] for r in rows} == {"B/copie_one.bin", "B/deep/dir/copie_two.bin"}
    assert all(len(r["empreinte"]) == 64 for r in rows)
    assert report.freed == 0 and report.quarantined == 1300   # déplacé, pas libéré


@pytest.mark.skipif(os.name == "nt", reason="modes POSIX")
def test_quarantine_dir_is_private(tmp_path):
    """La quarantaine contient des fichiers personnels : elle n'est ouverte qu'au propriétaire."""
    _a, _b, groups = make_scene(tmp_path)
    report = apply_groups(groups, ApplyOptions(MODE_QUARANTINE, quarantine_parent=tmp_path))
    assert report.quarantine_dir is not None
    assert (report.quarantine_dir.stat().st_mode & 0o777) == 0o700


def test_undo_restores_and_never_overwrites(tmp_path):
    a, b, groups = make_scene(tmp_path)
    report = apply_groups(groups, ApplyOptions(MODE_QUARANTINE, quarantine_parent=tmp_path))
    # un fichier a été recréé entre-temps à l'emplacement d'origine
    write(b / "copie_one.bin", b"NOUVEAU")
    logs: list[tuple[str, str]] = []
    undo = undo_journal(report.journal, Hooks(log=lambda lv, tx: logs.append((lv, tx))))
    assert undo.restored == 1 and undo.errors == 1
    assert (b / "copie_one.bin").read_bytes() == b"NOUVEAU"           # jamais écrasé
    assert (report.quarantine_dir / "B" / "copie_one.bin").exists()    # reste en quarantaine
    assert (b / "deep" / "dir" / "copie_two.bin").read_bytes() == b"2" * 800
    assert any(lv == "ERR" for lv, _ in logs)
    # second passage : tout ce qui était restauré est « déjà en place »
    again = undo_journal(report.journal)
    assert again.restored == 0


def test_undo_rejects_invalid_journal(tmp_path):
    bad = tmp_path / "journal.csv"
    bad.write_text("a,b\n1,2\n", encoding="utf-8")
    with pytest.raises(ValueError):
        undo_journal(bad)


def test_undo_finds_moved_quarantine_folder(tmp_path):
    a, b, groups = make_scene(tmp_path)
    report = apply_groups(groups, ApplyOptions(MODE_QUARANTINE, quarantine_parent=tmp_path))
    moved = tmp_path / "ailleurs" / report.quarantine_dir.name
    moved.parent.mkdir()
    shutil.move(str(report.quarantine_dir), str(moved))
    undo = undo_journal(moved / "journal.csv")
    assert undo.restored == 2 and undo.errors == 0
    assert (b / "copie_one.bin").exists()


def _fake_journal(qdir: Path, rows: list[list[str]], roots: list[Path] | None) -> Path:
    """Journal fabriqué à la main (comme celui d'une archive décompressée)."""
    qdir.mkdir(parents=True, exist_ok=True)
    journal = qdir / "journal.csv"
    with open(journal, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(actions.JOURNAL_COLUMNS)
        writer.writerows(rows)
    if roots is not None:
        (qdir / actions.JOURNAL_META_NAME).write_text(
            json.dumps({"version": 1, "roots": [str(r) for r in roots]}), encoding="utf-8")
    return journal


def _signed_meta(journal: Path, roots: list[Path], journal_id: str) -> None:
    key = actions._journal_key()
    assert key is not None
    values = [str(root) for root in roots]
    meta = {"version": actions.JOURNAL_META_VERSION, "roots": values, "journal_id": journal_id,
            "signature": actions._meta_signature(key, values, journal_id)}
    (journal.parent / actions.JOURNAL_META_NAME).write_text(json.dumps(meta), encoding="utf-8")


def _signed_row(journal_id: str, values: list[str]) -> list[str]:
    key = actions._journal_key()
    assert key is not None
    return [*values, actions._row_signature(key, journal_id, values)]


def test_undo_refuses_stored_path_outside_quarantine(tmp_path):
    """Une source hors du dossier de quarantaine n'est jamais déplacée (AZ-005)."""
    secret = write(tmp_path / "secret.bin", b"secret")
    qdir = tmp_path / "Quarantaine_20260101_000000"
    journal = _fake_journal(qdir, [[str(tmp_path / "b" / "restored.bin"), str(secret), "B", "6"]],
                            [tmp_path / "b"])
    undo = undo_journal(journal)
    assert undo.restored == 0 and undo.skipped == 1
    assert secret.exists() and not (tmp_path / "b" / "restored.bin").exists()


def test_undo_refuses_destination_outside_scanned_roots(tmp_path):
    """La destination doit rester dans un dossier réellement analysé (AZ-005)."""
    qdir = tmp_path / "Quarantaine_20260101_000000"
    payload = write(qdir / "B" / "payload.bin", b"payload")
    target = tmp_path / "ailleurs" / "x.bin"
    journal = _fake_journal(qdir, [[str(target), str(payload), "B", "7"]], [tmp_path / "b"])
    undo = undo_journal(journal)
    assert undo.restored == 0 and undo.skipped == 1
    assert payload.exists() and not target.exists()


def test_undo_foreign_journal_requires_explicit_confirmation(tmp_path):
    """Un journal sans racines connues est refusé sauf confirmation explicite (AZ-005)."""
    qdir = tmp_path / "Quarantaine_20260101_000000"
    payload = write(qdir / "B" / "payload.bin", b"payload")
    target = tmp_path / "b" / "payload.bin"
    journal = _fake_journal(qdir, [[str(target), str(payload), "B", "7"]], None)
    refused = undo_journal(journal)
    assert refused.restored == 0 and refused.skipped == 1 and not target.exists()
    # La confirmation seule ne lève plus le confinement : un dossier de destination est exigé.
    assert undo_journal(journal, allow_foreign=True).restored == 0 and not target.exists()
    accepted = undo_journal(journal, roots=[tmp_path / "b"], allow_foreign=True)
    assert accepted.restored == 1 and target.read_bytes() == b"payload"


# ── Sûreté ────────────────────────────────────────────────────────────

def test_similar_check_rejects_keeper_outside_tolerance(tmp_path):
    a = write(tmp_path / "a.jpg", b"a" * 10)
    b = write(tmp_path / "b.jpg", b"b" * 10)
    keeper = FileItem(a, "A", tmp_path, 10, a.stat().st_mtime, similar_hash=0)
    item = FileItem(b, "B", tmp_path, 10, b.stat().st_mtime, similar_hash=(1 << 64) - 1)
    keeper.action, item.action = ACTION_KEEP, ACTION_DELETE
    g = Group(1, KIND_SIMILAR, [keeper, item])
    assert actions.check_item(g, item, tolerance=1) == "aucun exemplaire conservé valide"
    assert actions.check_item(g, item, tolerance=64) is None


def test_apply_similar_uses_the_selected_tolerance(tmp_path):
    a = write(tmp_path / "a.jpg", b"a" * 10)
    b = write(tmp_path / "b.jpg", b"b" * 10)
    keeper = FileItem(a, "A", tmp_path, 10, a.stat().st_mtime,
                      digest=full_digest(a), digest_full=True, similar_hash=0)
    item = FileItem(b, "B", tmp_path, 10, b.stat().st_mtime,
                    digest=full_digest(b), digest_full=True, similar_hash=(1 << 64) - 1)
    keeper.action, item.action = ACTION_KEEP, ACTION_DELETE
    g = Group(1, KIND_SIMILAR, [keeper, item])
    assert apply_groups([g], ApplyOptions(MODE_DELETE, tolerance=1)).moved == 0
    assert b.exists()
    assert apply_groups([g], ApplyOptions(MODE_DELETE, tolerance=64)).moved == 1
    assert not b.exists()


def test_file_modified_since_scan_is_ignored(tmp_path):
    a, b, groups = make_scene(tmp_path)
    (b / "copie_one.bin").write_bytes(b"1" * 501)                           # taille changée
    two = b / "deep" / "dir" / "copie_two.bin"
    st = two.stat()
    os.utime(two, (st.st_atime, st.st_mtime + 30))                          # date changée de 30 s
    report = apply_groups(groups, ApplyOptions(MODE_QUARANTINE, quarantine_parent=tmp_path))
    assert report.moved == 0 and len(report.skipped) == 2
    assert (b / "copie_one.bin").exists() and two.exists()


def test_small_mtime_drift_is_tolerated(tmp_path):
    a, b, groups = make_scene(tmp_path)
    f = b / "copie_one.bin"
    st = f.stat()
    os.utime(f, (st.st_atime, st.st_mtime + 1))
    report = apply_groups(groups, ApplyOptions(MODE_DELETE))
    assert report.moved == 2 and not f.exists()


def test_missing_or_changed_keeper_blocks_deletion(tmp_path):
    a, b, groups = make_scene(tmp_path)
    (a / "one.bin").unlink()                                                # exemplaire gardé disparu
    (a / "sub" / "two.bin").write_bytes(b"2" * 10)                          # exemplaire gardé modifié
    report = apply_groups(groups, ApplyOptions(MODE_DELETE))
    assert report.moved == 0 and len(report.skipped) == 2
    assert (b / "copie_one.bin").exists() and (b / "deep" / "dir" / "copie_two.bin").exists()


def test_keeper_rewritten_in_place_with_same_size_blocks_deletion(tmp_path):
    """LOG-001 : un exemplaire gardé réécrit sur place (même taille, date changée) n'est plus une copie fiable :
    supprimer l'autre exemplaire détruirait le seul contenu d'origine."""
    a, b, groups = make_scene(tmp_path)
    keeper = a / "one.bin"
    keeper.write_bytes(b"X" * 500)                                          # même taille, contenu différent
    st = keeper.stat()
    os.utime(keeper, (st.st_atime, st.st_mtime + 30))                       # date de modification changée
    report = apply_groups(groups, ApplyOptions(MODE_DELETE))
    assert (b / "copie_one.bin").exists(), "la copie ne doit pas être supprimée"
    assert any(i.path == b / "copie_one.bin" for i in report.skipped)
    assert report.moved == 1                                                # l'autre groupe, intact, est traité


def test_keeper_rewritten_in_place_with_same_size_and_mtime_blocks_delete(tmp_path):
    """D4 : taille ET date identiques ne prouvent rien en suppression définitive ; le contenu du gardien
    doit être revérifié avant de détruire la copie."""
    a, b, groups = make_scene(tmp_path)
    keeper = a / "one.bin"
    st = keeper.stat()
    keeper.write_bytes(b"X" * 500)                                          # même taille, contenu différent
    os.utime(keeper, ns=(st.st_atime_ns, st.st_mtime_ns))                   # date restaurée à l'identique
    report = apply_groups(groups, ApplyOptions(MODE_DELETE))
    assert (b / "copie_one.bin").exists(), "la copie ne doit pas être supprimée"
    assert any(i.path == b / "copie_one.bin" for i in report.skipped)
    assert report.moved == 1                                                # l'autre groupe, intact, est traité


def test_item_rewritten_in_place_with_same_size_and_mtime_blocks_delete(tmp_path):
    """DEDUP-002 : l'exemplaire à supprimer est revérifié lui aussi ; une réécriture à taille et date
    identiques ne doit pas faire disparaître une modification que l'utilisateur n'a pas vue."""
    a, b, groups = make_scene(tmp_path)
    doomed = b / "copie_one.bin"
    st = doomed.stat()
    doomed.write_bytes(b"Y" * 500)                                          # même taille, contenu différent
    os.utime(doomed, ns=(st.st_atime_ns, st.st_mtime_ns))                   # date restaurée à l'identique
    report = apply_groups(groups, ApplyOptions(MODE_DELETE))
    assert doomed.exists(), "l'exemplaire réécrit ne doit pas être supprimé"
    assert any(i.path == doomed for i in report.skipped)
    assert report.moved == 1                                                # l'autre groupe, intact, est traité


def test_keeper_reverified_before_each_deletion_in_same_group(tmp_path):
    """DEDUP-002 : le gardien est revérifié avant chaque suppression d'un même groupe.

    Une réécriture sur place entre le premier et le second retrait ne doit pas permettre de détruire
    la dernière copie du contenu d'origine.
    """
    a, b = tmp_path / "a", tmp_path / "b"
    write(a / "origin.bin", b"K" * 500)
    write(b / "copie1.bin", b"K" * 500)
    write(b / "copie2.bin", b"K" * 500)
    res = scan(ScanOptions(folder_a=a, folder_b=b))
    assert len(res.groups) == 1
    group = res.groups[0]
    assert len([i for i in group.items if i.action == ACTION_DELETE]) == 2
    keeper = a / "origin.bin"

    def rewrite_keeper_after_first(n: int, total: int, name: str) -> None:
        if n != 1:
            return
        st = keeper.stat()
        keeper.write_bytes(b"Z" * 500)                                       # même taille, contenu différent
        os.utime(keeper, ns=(st.st_atime_ns, st.st_mtime_ns))                # date restaurée à l'identique

    report = apply_groups([group], ApplyOptions(MODE_DELETE), Hooks(progress=rewrite_keeper_after_first))
    remaining = [p for p in (b / "copie1.bin", b / "copie2.bin") if p.exists()]
    assert len(remaining) == 1, "la seconde copie ne doit pas être supprimée"
    assert report.moved == 1 and len(report.skipped) == 1
    assert report.skipped[0].path == remaining[0]


def test_keeper_small_mtime_drift_is_tolerated(tmp_path):
    a, b, groups = make_scene(tmp_path)
    keeper = a / "one.bin"
    st = keeper.stat()
    os.utime(keeper, (st.st_atime, st.st_mtime + 1))
    report = apply_groups(groups, ApplyOptions(MODE_DELETE))
    assert report.moved == 2 and not (b / "copie_one.bin").exists()


def test_protected_and_keeperless_groups_require_explicit_permission(tmp_path):
    _, _, groups = make_scene(tmp_path, protect_a=True)
    protected = [i for g in groups for i in g.items if i.protected]
    for it in protected:
        it.action = ACTION_DELETE                                           # état incohérent forcé
    report = apply_groups(groups, ApplyOptions(MODE_DELETE))
    assert all(i.path.exists() for i in protected)
    assert all(i not in report.done for i in protected)
    # Sans option explicite, un groupe sans aucun exemplaire gardé reste ignoré.
    for g in groups:
        for it in g.items:
            it.action = ACTION_DELETE
            it.protected = False
    report = apply_groups(groups, ApplyOptions(MODE_DELETE))
    assert report.moved == 0
    assert all(i.path.exists() for g in groups for i in g.items)
    # L'interface l'autorise après avoir affiché l'avertissement.
    report = apply_groups(groups, ApplyOptions(MODE_DELETE, allow_keeperless=True))
    assert report.moved == 4
    assert not any(i.path.exists() for g in groups for i in g.items)


def test_keeperless_permission_does_not_cover_another_group(tmp_path):
    """Autoriser un groupe vide ne lève pas la garde des autres groupes (DEDUP-006).

    Le gardien d'un second groupe a disparu depuis l'analyse : sa dernière copie ne doit pas
    être supprimée, même si l'utilisateur a accepté un autre groupe entièrement vide.
    """
    _a, _b, groups = make_scene(tmp_path)
    for item in groups[0].items:
        item.action = ACTION_DELETE
    keeper = next(item for item in groups[1].items if item.action == ACTION_KEEP)
    copy = next(item for item in groups[1].items if item.action == ACTION_DELETE)
    keeper.path.unlink()
    report = apply_groups(groups, ApplyOptions(MODE_DELETE, allow_keeperless=True))
    assert copy.path.exists(), "la dernière copie d'un groupe sans gardien valide est conservée"
    assert any(skipped is copy for skipped in report.skipped)


def test_journal_meta_resolves_each_root_once(tmp_path, monkeypatch):
    """Le journal résout chaque racine une fois, pas une fois par fichier."""
    qdir = tmp_path / "quarantaine"
    qdir.mkdir()
    root = tmp_path / "photos"
    root.mkdir()
    items = [FileItem(root / f"photo_{index}.jpg", "A", root, 10, 0.0) for index in range(200)]
    calls: list[Path] = []
    original = Path.resolve

    def counting(path: Path, *args, **kwargs):
        calls.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", counting)
    actions._write_journal_meta(qdir, items)
    assert sum(1 for path in calls if path == root) == 1


def test_journal_key_keeps_binary_bytes(monkeypatch):
    """La clé HMAC est lue en binaire : un octet 0x1A la tronquerait en mode texte (Windows)."""
    key = bytes([0x1A]) * 32
    monkeypatch.setattr(actions.os, "urandom", lambda size: key[:size])
    assert actions._journal_key() == key


def test_journal_metadata_is_signed_and_cannot_be_widened(tmp_path):
    """Les racines d'un journal ne sont crues que si leur signature locale correspond."""
    _a, _b, groups = make_scene(tmp_path)
    report = apply_groups(groups, ApplyOptions(MODE_QUARANTINE, quarantine_parent=tmp_path))
    journal = report.journal
    assert journal is not None and actions.journal_is_trusted(journal)
    meta_path = journal.parent / actions.JOURNAL_META_NAME
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["roots"] = [str(tmp_path)]                    # élargit les destinations
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    assert not actions.journal_is_trusted(journal)


def test_undo_refuses_unauthenticated_metadata_even_with_plausible_roots(tmp_path):
    """Un journal fabriqué avec des racines plausibles reste refusé sans confirmation."""
    qdir = tmp_path / "Quarantaine_20260101_000000"
    payload = write(qdir / "B" / "payload.bin", b"payload")
    target = tmp_path / "ailleurs" / "x.bin"
    journal = _fake_journal(qdir, [[str(target), str(payload), "B", "7"]], [tmp_path])
    undo = undo_journal(journal)
    assert undo.restored == 0 and undo.skipped == 1 and not target.exists()
    # La confirmation seule ne lève plus le confinement : un dossier de destination est exigé.
    assert undo_journal(journal, allow_foreign=True).restored == 0 and not target.exists()
    assert undo_journal(journal, roots=[tmp_path], allow_foreign=True).restored == 1


def test_plan_includes_keeperless_but_excludes_protected(tmp_path):
    _, _, groups = make_scene(tmp_path, protect_a=True)
    plan = plan_deletions(groups)
    assert len(plan) == 2 and all(not it.protected for _, it in plan)
    for it in groups[0].items:
        it.action = ACTION_DELETE
    plan = plan_deletions(groups)
    assert any(g is groups[0] for g, _ in plan)
    assert len(plan) == 2 and all(not it.protected for _, it in plan)


def test_cancel_stops_without_touching_remaining_files(tmp_path):
    a = tmp_path / "a"
    for i in range(5):
        write(a / f"k{i}.bin", bytes([i]) * 100)
        write(a / "dup" / f"c{i}.bin", bytes([i]) * 100)
    groups = scan(ScanOptions(folder_a=a)).groups
    assert len(groups) == 5
    stop = {"v": False}

    def progress(done, total, label):
        if done >= 1:
            stop["v"] = True

    report = apply_groups(groups, ApplyOptions(MODE_DELETE), Hooks(cancel=lambda: stop["v"], progress=progress))
    assert report.cancelled and report.moved == 1
    assert sum(1 for g in groups for i in g.items if i.path.exists()) == 9


def test_remove_empty_dirs_option(tmp_path):
    a, b, groups = make_scene(tmp_path)
    (b / "deep" / "empty" / "leaf").mkdir(parents=True)   # vide avant l'opération, hors parents des fichiers supprimés
    report = apply_groups(groups, ApplyOptions(MODE_DELETE, remove_empty_dirs=True))
    assert not (b / "deep" / "dir").exists()               # vidé par la suppression
    assert (b / "deep" / "empty" / "leaf").exists()        # vide préexistant : conservé
    assert (b / "deep").exists() and report.removed_dirs == 1
    a, b, groups = make_scene(tmp_path / "x")
    apply_groups(groups, ApplyOptions(MODE_DELETE, remove_empty_dirs=False))
    assert (b / "deep" / "dir").exists()


# ── Corbeille et suppression définitive ───────────────────────────────

def test_trash_mode_uses_send2trash_and_is_hidden_when_absent(tmp_path, monkeypatch):
    a, b, groups = make_scene(tmp_path)
    sent: list[str] = []
    fake = types.ModuleType("send2trash")
    fake.send2trash = lambda p: (sent.append(p), os.remove(p))
    monkeypatch.setitem(sys.modules, "send2trash", fake)
    assert actions.trash_available()
    report = apply_groups(groups, ApplyOptions(MODE_TRASH))
    assert report.moved == 2 and len(sent) == 2
    monkeypatch.setitem(sys.modules, "send2trash", None)
    assert not actions.trash_available()
    with pytest.raises(RuntimeError):
        apply_groups(groups, ApplyOptions(MODE_TRASH))


def test_quarantine_requires_parent(tmp_path):
    _, _, groups = make_scene(tmp_path)
    with pytest.raises(ValueError):
        apply_groups(groups, ApplyOptions(MODE_QUARANTINE))


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="tube nommé POSIX")
def test_journal_named_pipe_is_refused_without_freezing(tmp_path):
    """Un journal ou ses métadonnées en tube nommé ne doit pas figer le fil appelant."""
    fifo = tmp_path / "journal.csv"
    os.mkfifo(fifo)
    with pytest.raises(ValueError):
        undo_journal(fifo)
    os.mkfifo(tmp_path / "journal.meta.json")
    assert not actions.journal_is_trusted(tmp_path / "journal.csv")


def test_undo_leaves_unrelated_empty_folders_alone(tmp_path):
    """La restauration ne supprime que les dossiers qu'elle a vidés, pas les autres."""
    root = tmp_path / "photos"
    root.mkdir()
    qdir = tmp_path / "Quarantaine_20260101_000000"
    qdir.mkdir()
    unrelated = tmp_path / "vide_sans_rapport"
    unrelated.mkdir()
    stored = qdir / "photo.jpg"
    stored.write_bytes(b"x")
    journal = tmp_path / "journal.csv"
    journal.write_text("chemin_original,chemin_quarantaine,taille\n"
                       f"{root / 'photo.jpg'},{stored},1\n", encoding="utf-8")
    report = undo_journal(journal, roots=[root])
    assert report.restored == 1 and (root / "photo.jpg").exists()
    assert unrelated.is_dir(), "un dossier vide sans rapport est conservé"
    assert not qdir.exists()


# ── Rapport ───────────────────────────────────────────────────────────

def test_export_report(tmp_path):
    a, b, groups = make_scene(tmp_path)
    out = tmp_path / "rapport.csv"
    assert export_report(groups, out) == 4
    if os.name != "nt":                    # M2 : le rapport reste privé (aucun droit de groupe/autre)
        assert (out.stat().st_mode & 0o077) == 0

    with open(out, newline="", encoding="utf-8-sig") as fh:
        rows = list(csv.DictReader(fh))
    assert list(rows[0].keys()) == ["groupe", "type", "cote", "chemin", "taille", "date",
                                    "dimensions", "empreinte", "action"]
    assert {r["action"] for r in rows} == {ACTION_KEEP, ACTION_DELETE}
    assert all(r["type"] == "identique" and r["empreinte"] for r in rows)


# ── Workers ───────────────────────────────────────────────────────────

def test_workers_run_logic(tmp_path):
    pytest.importorskip("PySide6")
    from azimut.core.workers import CancelledError
    from azimut.modules.dedup.workers import ApplyWorker, ScanWorker, UndoWorker

    a, b = tmp_path / "a", tmp_path / "b"
    write(a / "x.bin", b"X" * 400)
    write(b / "y.bin", b"X" * 400)
    sw = ScanWorker(ScanOptions(folder_a=a, folder_b=b))
    result = sw.do_work()
    assert len(result.groups) == 1 and sw.ok_count == 1 and "groupe" in sw.summary

    aw = ApplyWorker(result.groups, ApplyOptions(MODE_QUARANTINE, quarantine_parent=tmp_path))
    report = aw.do_work()
    assert report.moved == 1 and aw.ok_count == 1 and not (b / "y.bin").exists()

    uw = UndoWorker(report.journal)
    undo = uw.do_work()
    assert undo.restored == 1 and (b / "y.bin").exists() and uw.ok_count == 1

    cancelled = ScanWorker(ScanOptions(folder_a=a, folder_b=b))
    cancelled.cancel()
    with pytest.raises(CancelledError):
        cancelled.do_work()
    assert (a / "x.bin").exists() and (b / "y.bin").exists()


# ── Robustesse quarantaine, journal, annulation ───────────────────────

def test_quarantine_journal_relocates_after_rename_or_copy(tmp_path):
    a, b, groups = make_scene(tmp_path / "one")
    report = apply_groups(groups, ApplyOptions(MODE_QUARANTINE, quarantine_parent=tmp_path / "one"))
    archive = tmp_path / "one" / "archive_renommee"
    shutil.move(str(report.quarantine_dir), str(archive))
    undo = undo_journal(archive / "journal.csv")
    assert undo.restored == 2 and undo.errors == 0 and not undo.skipped
    assert (b / "copie_one.bin").exists() and (b / "deep" / "dir" / "copie_two.bin").exists()

    a2, b2, groups2 = make_scene(tmp_path / "two")
    report2 = apply_groups(groups2, ApplyOptions(MODE_QUARANTINE, quarantine_parent=tmp_path / "two"))
    copy_dir = tmp_path / "two" / "copie_integrale"
    shutil.copytree(report2.quarantine_dir, copy_dir)
    undo2 = undo_journal(copy_dir / "journal.csv")
    assert undo2.restored == 2 and undo2.errors == 0
    assert (b2 / "copie_one.bin").exists()


def test_undo_refuses_tampered_quarantine_content(tmp_path):
    a, b, groups = make_scene(tmp_path)
    report = apply_groups(groups, ApplyOptions(MODE_QUARANTINE, quarantine_parent=tmp_path))
    stored = report.quarantine_dir / "B" / "copie_one.bin"
    payload = stored.read_bytes()
    stored.write_bytes(b"Z" * len(payload))                  # même taille, contenu altéré
    logs: list[tuple[str, str]] = []
    undo = undo_journal(report.journal, Hooks(log=lambda lv, tx: logs.append((lv, tx))))
    assert undo.restored == 1 and undo.skipped == 1
    assert not (b / "copie_one.bin").exists()
    assert any("contenu modifié en quarantaine" in tx for _, tx in logs)


def test_undo_ignores_malformed_rows_and_invalid_encoding(tmp_path):
    root = tmp_path / "photos"
    root.mkdir()
    qdir = tmp_path / "Quarantaine_20260101_000000"
    good = write(qdir / "A" / "good.bin", b"good")
    journal = tmp_path / "journal.csv"
    journal_id = "b" * 32
    _signed_meta(journal, [root], journal_id)
    good_row = [str(root / "good.bin"), str(good), "A", "4", "", "A/good.bin"]
    with open(journal, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(actions.JOURNAL_COLUMNS)
        writer.writerows([
            ["\x00invalide", str(good), "A", "4"],
            [str(root / "bad.bin"), "", "A", "1"],
            [str(root / "missing.bin"), str(qdir / "absent.bin"), "A", "1"],
            _signed_row(journal_id, good_row),
        ])
    undo = undo_journal(journal)
    assert undo.restored == 1 and undo.skipped == 3 and undo.errors == 0
    assert (root / "good.bin").read_bytes() == b"good"
    bad_encoding = tmp_path / "bad_encoding.csv"
    bad_encoding.write_bytes(b"chemin_original,chemin_quarantaine\n\xff\xfe,b\n")
    with pytest.raises(ValueError):
        undo_journal(bad_encoding)
    huge = tmp_path / "huge_field.csv"
    huge.write_text("chemin_original,chemin_quarantaine\n" + "a" * 200_000 + ",b\n", encoding="utf-8")
    with pytest.raises(ValueError):
        undo_journal(huge)
    commas = tmp_path / "commas.csv"
    commas.write_text("chemin_original,chemin_quarantaine\n" + "," * 5000 + "\n", encoding="utf-8")
    with pytest.raises(ValueError):
        undo_journal(commas)


def test_safe_relative_rejects_escapes():
    assert actions._safe_relative("../secret") is None
    assert actions._safe_relative("/etc/passwd") is None
    assert actions._safe_relative("A/../../x") is None
    assert actions._safe_relative("..\\..\\secret") is None
    assert actions._safe_relative("A/C:/secret") is None
    assert actions._safe_relative("A/ok.bin") == Path("A/ok.bin")


@pytest.mark.skipif(os.name == "nt", reason="noms de fichiers POSIX bruts")
def test_quarantine_journal_roundtrip_with_non_utf8_names(tmp_path):
    import errno

    raw_a = os.path.join(os.fsencode(tmp_path), b"A_\xff")
    raw_b = os.path.join(os.fsencode(tmp_path), b"B_\xfe")
    try:
        os.mkdir(raw_a)
        os.mkdir(raw_b)
    except OSError as exc:
        if exc.errno in (errno.EILSEQ, errno.EINVAL):
            pytest.skip("système de fichiers refusant les noms non UTF-8")
        raise
    for base in (raw_a, raw_b):
        with open(os.path.join(base, b"x.bin"), "wb") as fh:
            fh.write(b"Z" * 500)
    a, b = Path(os.fsdecode(raw_a)), Path(os.fsdecode(raw_b))
    res = scan(ScanOptions(folder_a=a, folder_b=b))
    assert len(res.groups) == 1
    report = apply_groups(res.groups, ApplyOptions(MODE_QUARANTINE, quarantine_parent=tmp_path))
    assert report.moved == 1 and report.errors == 0 and report.journal is not None
    assert not os.path.exists(os.path.join(raw_b, b"x.bin"))
    undo = undo_journal(report.journal)
    assert undo.restored == 1 and undo.errors == 0 and not undo.skipped
    with open(os.path.join(raw_b, b"x.bin"), "rb") as fh:
        assert fh.read() == b"Z" * 500


@pytest.mark.parametrize("kind", [KIND_SIMILAR, KIND_LIVE, KIND_MODIFIED])
def test_delete_verifies_content_for_every_group_kind(tmp_path, kind):
    keeper_path = write(tmp_path / "a.bin", b"K" * 40)
    item_path = write(tmp_path / "b.bin", b"I" * 40)
    keeper = FileItem(keeper_path, "A", tmp_path, 40, keeper_path.stat().st_mtime,
                      digest=full_digest(keeper_path), digest_full=True, similar_hash=0)
    doomed = FileItem(item_path, "B", tmp_path, 40, item_path.stat().st_mtime,
                      digest=full_digest(item_path), digest_full=True, similar_hash=1)
    keeper.action, doomed.action = ACTION_KEEP, ACTION_DELETE
    group = Group(1, kind, [keeper, doomed])
    assert actions.check_item(group, doomed, tolerance=64, verify_content=True) is None
    st = item_path.stat()
    item_path.write_bytes(b"X" * 40)
    os.utime(item_path, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert actions.check_item(group, doomed, tolerance=64, verify_content=True) == \
        "contenu modifié depuis l'analyse"
    item_path.write_bytes(b"I" * 40)
    os.utime(item_path, ns=(st.st_atime_ns, st.st_mtime_ns))
    kst = keeper_path.stat()
    keeper_path.write_bytes(b"Y" * 40)
    os.utime(keeper_path, ns=(kst.st_atime_ns, kst.st_mtime_ns))
    assert actions.check_item(group, doomed, tolerance=64, verify_content=True) == \
        "aucun exemplaire conservé valide"


def test_delete_refuses_quick_digest_without_full_digest(tmp_path):
    path = write(tmp_path / "big.bin", b"A" * (200 * 1024))
    digest, full = quick_digest(path, path.stat().st_size)
    assert not full
    item = FileItem(path, "B", tmp_path, path.stat().st_size, path.stat().st_mtime,
                    digest=digest, digest_full=False)
    keeper_path = write(tmp_path / "keep.bin", b"K" * 10)
    keeper = FileItem(keeper_path, "A", tmp_path, 10, keeper_path.stat().st_mtime,
                      digest=full_digest(keeper_path), digest_full=True)
    keeper.action, item.action = ACTION_KEEP, ACTION_DELETE
    group = Group(1, KIND_SIMILAR, [keeper, item])
    assert actions.check_item(group, item, verify_content=True) == "empreinte complète absente"


def test_delete_ignores_keeper_without_full_digest(tmp_path):
    keeper_path = write(tmp_path / "a.bin", b"K" * 20)
    item_path = write(tmp_path / "b.bin", b"I" * 20)
    item = FileItem(item_path, "B", tmp_path, 20, item_path.stat().st_mtime,
                    digest=full_digest(item_path), digest_full=True)
    for keeper_digest, keeper_full in (("", False),
                                       (quick_digest(keeper_path, 20)[0], False)):
        keeper = FileItem(keeper_path, "A", tmp_path, 20, keeper_path.stat().st_mtime,
                          digest=keeper_digest, digest_full=keeper_full)
        keeper.action, item.action = ACTION_KEEP, ACTION_DELETE
        group = Group(1, KIND_EXACT, [keeper, item])
        assert actions.check_item(group, item, verify_content=True) == \
            "aucun exemplaire conservé valide"


def test_delete_reports_cancelled_keeper_verification(tmp_path, monkeypatch):
    keeper_path = write(tmp_path / "a.bin", b"K" * 20)
    item_path = write(tmp_path / "b.bin", b"I" * 20)
    keeper = FileItem(keeper_path, "A", tmp_path, 20, keeper_path.stat().st_mtime,
                      digest=full_digest(keeper_path), digest_full=True)
    item = FileItem(item_path, "B", tmp_path, 20, item_path.stat().st_mtime,
                    digest=full_digest(item_path), digest_full=True)
    keeper.action, item.action = ACTION_KEEP, ACTION_DELETE
    group = Group(1, KIND_EXACT, [keeper, item])
    real = actions.full_digest
    calls = 0

    def fake(path, cancel=None):
        nonlocal calls
        calls += 1
        return real(path) if calls == 1 else None

    monkeypatch.setattr(actions, "full_digest", fake)
    assert actions.check_item(group, item, verify_content=True) == "vérification annulée"


def test_apply_delete_similar_rewritten_same_size_is_skipped(tmp_path):
    keeper_path = write(tmp_path / "a.jpg", b"K" * 50)
    doomed_path = write(tmp_path / "b.jpg", b"I" * 50)
    keeper = FileItem(keeper_path, "A", tmp_path, 50, keeper_path.stat().st_mtime,
                      digest=full_digest(keeper_path), digest_full=True, similar_hash=0)
    doomed = FileItem(doomed_path, "B", tmp_path, 50, doomed_path.stat().st_mtime,
                      digest=full_digest(doomed_path), digest_full=True, similar_hash=1)
    keeper.action, doomed.action = ACTION_KEEP, ACTION_DELETE
    group = Group(1, KIND_SIMILAR, [keeper, doomed])
    st = doomed_path.stat()
    doomed_path.write_bytes(b"X" * 50)
    os.utime(doomed_path, ns=(st.st_atime_ns, st.st_mtime_ns))
    report = apply_groups([group], ApplyOptions(MODE_DELETE, tolerance=64))
    assert report.moved == 0 and doomed_path.exists() and report.skipped


@pytest.mark.skipif(os.name == "nt", reason="noms de fichiers POSIX bruts")
def test_export_report_handles_undecodable_name_and_absurd_date(tmp_path):
    import errno

    raw_path = os.path.join(os.fsencode(tmp_path), b"photo_\xff.bin")
    try:
        with open(raw_path, "wb") as fh:
            fh.write(b"data")
    except OSError as exc:
        if exc.errno in (errno.EILSEQ, errno.EINVAL):
            pytest.skip("système de fichiers refusant les noms non UTF-8")
        raise
    item = FileItem(Path(os.fsdecode(raw_path)), "B", tmp_path, 4, float("inf"))
    group = Group(1, KIND_SIMILAR, [item])
    out = tmp_path / "rapport.csv"
    assert export_report([group], out) == 1
    text = out.read_text(encoding="utf-8-sig")
    assert "photo_" in text and "\ufffd" in text
    with open(out, newline="", encoding="utf-8-sig") as fh:
        rows = list(csv.DictReader(fh))
    assert rows[0]["date"] == ""


@pytest.mark.parametrize("path", [
    "/home/u/.config/fish/config.fish",
    "/home/u/.config/systemd/user/a.service",
    "/etc/cron.daily/job",
    "/home/u/.ssh/config",
    "/home/u/.bash_logout",
    "/home/u/.zlogin",
])
def test_sensitive_restore_targets_are_refused(path):
    assert actions._is_sensitive_target(Path(path))


def test_normal_photo_restore_target_is_not_sensitive():
    assert not actions._is_sensitive_target(Path("/home/u/Photos/config.jpg"))
    assert not actions._is_sensitive_target(Path("/home/u/Photos/fish/photo.jpg"))


def test_scan_and_apply_workers_lock_the_folder(tmp_path):
    pytest.importorskip("PySide6")
    from azimut.core.fsutil import FolderLockError, folder_lock
    from azimut.modules.dedup.workers import ApplyWorker, ScanWorker
    a, b = tmp_path / "a", tmp_path / "b"
    write(a / "x.bin", b"X" * 40)
    write(b / "y.bin", b"X" * 40)
    with folder_lock(a):
        with pytest.raises(FolderLockError):
            ScanWorker(ScanOptions(folder_a=a)).do_work()
    result = ScanWorker(ScanOptions(folder_a=a, folder_b=b)).do_work()
    assert result.groups
    with folder_lock(b):
        with pytest.raises(FolderLockError):
            ApplyWorker(result.groups, ApplyOptions(MODE_QUARANTINE,
                                                    quarantine_parent=tmp_path)).do_work()
    # La racine du gardien conservé est verrouillée elle aussi.
    with folder_lock(a):
        with pytest.raises(FolderLockError):
            ApplyWorker(result.groups, ApplyOptions(MODE_QUARANTINE,
                                                    quarantine_parent=tmp_path)).do_work()


def test_quarantine_restores_formula_like_filename(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    write(a / "orig.bin", b"D" * 100)
    write(b / "=copie.bin", b"D" * 100)
    res = scan(ScanOptions(folder_a=a, folder_b=b))
    assert len(res.groups) == 1
    report = apply_groups(res.groups, ApplyOptions(MODE_QUARANTINE, quarantine_parent=tmp_path))
    assert report.moved == 1 and report.errors == 0
    undo = undo_journal(report.journal)
    assert undo.restored == 1 and undo.errors == 0
    assert (b / "=copie.bin").read_bytes() == b"D" * 100


def test_undo_journal_unescapes_formula_like_cells(tmp_path, monkeypatch):
    from azimut.core.csvutil import csv_safe

    monkeypatch.chdir(tmp_path)
    qdir = tmp_path / "Quarantaine_20260101_000000"
    payload = write(qdir / "B" / "=payload.bin", b"data")
    journal = _fake_journal(
        qdir,
        [[csv_safe(str(tmp_path / "=restored.bin")), csv_safe("=fake"), "B", "4", "", "B/=payload.bin"]],
        None)
    report = undo_journal(journal, roots=[tmp_path])
    assert report.restored == 1 and report.errors == 0
    assert (tmp_path / "=restored.bin").read_bytes() == b"data"
    assert not payload.exists()


def test_parse_duration_rejects_non_finite_values():
    from azimut.modules.dedup.livephoto import parse_duration

    for text in ("inf", "-inf", "nan", "1e999"):
        assert parse_duration(text) is None
    assert parse_duration(" 2.5 ") == 2.5


# ── Lot S3 : fichiers destructifs ─────────────────────────────────────

def test_protected_subfolder_inside_other_folder_keeps_protection(tmp_path):
    """F1 : B protégé inclus dans A garde ses fichiers protégés (inventaire Python et natif)."""
    photos = tmp_path / "Photos"
    originals = photos / "Originaux"
    write(originals / "shot.bin", b"S" * 500)
    write(photos / "copie.bin", b"S" * 500)
    result = scan(ScanOptions(folder_a=photos, folder_b=originals, protect_b=True))
    protected = [item for group in result.groups for item in group.items
                 if item.path.is_relative_to(originals)]
    assert protected and all(item.protected for item in protected)
    plan = plan_deletions(result.groups)
    assert all(not item.path.is_relative_to(originals) for _group, item in plan)


def test_quarantine_skips_sensitive_restore_targets(tmp_path):
    """F2 : un fichier dont la restauration serait refusée n'est pas mis en quarantaine."""
    a, startup = tmp_path / "a", tmp_path / "Startup"
    write(a / "keep.bin", b"K" * 100)
    write(startup / "dex.bin", b"K" * 100)
    result = scan(ScanOptions(folder_a=a, folder_b=startup))
    assert result.groups
    logs: list[tuple[str, str]] = []
    report = apply_groups(result.groups, ApplyOptions(MODE_QUARANTINE, quarantine_parent=tmp_path),
                          Hooks(log=lambda lv, tx: logs.append((lv, tx))))
    assert report.moved == 0 and len(report.skipped) == 1
    assert (startup / "dex.bin").exists()
    assert any("d'exécution automatique" in tx for _lv, tx in logs)


def test_quarantine_skips_symlinked_sensitive_restore_target(tmp_path):
    """F2 : le contrôle porte aussi sur le chemin résolu (lien vers Startup)."""
    a = write(tmp_path / "a" / "keep.bin", b"K" * 50)
    startup = tmp_path / "Startup"
    target = write(startup / "dex.bin", b"K" * 50)
    link = tmp_path / "b"
    try:
        link.symlink_to(startup, target_is_directory=True)
    except OSError:
        pytest.skip("liens symboliques indisponibles")
    keeper = FileItem(a, "A", a.parent, 50, a.stat().st_mtime)
    doomed = FileItem(link / "dex.bin", "B", link, 50, target.stat().st_mtime)
    keeper.action, doomed.action = ACTION_KEEP, ACTION_DELETE
    group = Group(1, KIND_EXACT, [keeper, doomed])
    report = apply_groups([group], ApplyOptions(MODE_QUARANTINE, quarantine_parent=tmp_path))
    assert report.moved == 0 and report.skipped == [doomed]
    assert target.exists()


def test_quarantine_stops_before_journal_limits_and_marks_rest_skipped(tmp_path, monkeypatch):
    """F2 : le lot s'arrête avant les bornes ; le reste est ignoré et reste en place."""
    a, b = tmp_path / "a", tmp_path / "b"
    for index in range(5):
        write(a / f"k{index}.bin", bytes([index]) * 100)
        write(b / f"d{index}.bin", bytes([index]) * 100)
    groups = scan(ScanOptions(folder_a=a, folder_b=b)).groups
    assert len(groups) == 5
    monkeypatch.setattr(actions, "MAX_JOURNAL_ROWS", 3)
    report = apply_groups(groups, ApplyOptions(MODE_QUARANTINE, quarantine_parent=tmp_path))
    assert report.moved == 3 and report.errors == 0
    assert len(report.skipped) == 2
    assert len(read_journal(report.journal)) <= 3
    assert all(any(item is skipped for skipped in report.skipped)
               for group in groups[3:] for item in group.items if item.action == ACTION_DELETE)
    assert all((b / f"d{index}.bin").exists() for index in (3, 4))
    assert actions.journal_is_trusted(report.journal)
    undo = undo_journal(report.journal)
    assert undo.restored == 3 and undo.errors == 0
    assert all((b / f"d{index}.bin").exists() for index in range(5))


def test_undo_refuses_relative_path_and_confines_foreign_journal(tmp_path):
    """F3 : un chemin relatif est refusé ; un journal étranger reste sous le dossier choisi."""
    chosen = tmp_path / "chosen"
    chosen.mkdir()
    qdir = tmp_path / "Quarantaine_20260101_000000"
    inside = write(qdir / "A" / "inside.bin", b"in")
    outside = write(qdir / "A" / "outside.bin", b"out")
    journal = _fake_journal(qdir, [["relatif.bin", str(inside), "A", "2"]], None)
    undo = undo_journal(journal, roots=[chosen], allow_foreign=True)
    assert undo.restored == 0 and undo.skipped == 1
    assert not (Path.cwd() / "relatif.bin").exists()
    _fake_journal(qdir, [[str(chosen / "ok.bin"), str(inside), "A", "2"],
                         [str(tmp_path / "dehors.bin"), str(outside), "A", "3"]], None)
    undo = undo_journal(qdir / "journal.csv", roots=[chosen], allow_foreign=True)
    assert undo.restored == 1 and undo.skipped == 1
    assert (chosen / "ok.bin").read_bytes() == b"in"
    assert not (tmp_path / "dehors.bin").exists()


def test_journal_original_paths_are_absolute_when_scan_is_relative(tmp_path, monkeypatch):
    """F3 : un scan en chemins relatifs écrit des originaux absolus, restaurables."""
    monkeypatch.chdir(tmp_path)
    write(tmp_path / "a" / "origin.bin", b"Z" * 200)
    write(tmp_path / "b" / "copie.bin", b"Z" * 200)
    result = scan(ScanOptions(folder_a=Path("a"), folder_b=Path("b")))
    assert len(result.groups) == 1
    report = apply_groups(result.groups,
                          ApplyOptions(MODE_QUARANTINE, quarantine_parent=Path("q")))
    rows = read_journal(report.journal)
    assert rows and all(Path(row["chemin_original"]).is_absolute() for row in rows)
    assert all(Path(row["chemin_quarantaine"]).is_absolute() for row in rows)
    undo = undo_journal(report.journal)
    assert undo.restored == 1 and undo.errors == 0
    assert (tmp_path / "b" / "copie.bin").read_bytes() == b"Z" * 200


def test_undo_foreign_journal_never_probes_unc_paths(tmp_path, monkeypatch):
    """F4 : un chemin UNC du journal n'est jamais sondé avant le refus de confinement."""
    chosen = tmp_path / "chosen"
    chosen.mkdir()
    qdir = tmp_path / "Quarantaine_20260101_000000"
    qdir.mkdir()
    unc = r"\\serveur\partage\payload.bin"
    journal = _fake_journal(qdir, [[str(chosen / "x.bin"), unc, "A", "1", "", ""]], None)
    calls: list[str] = []
    real_lexists = os.path.lexists

    def spy(path):
        calls.append(os.fspath(path))
        return real_lexists(path)

    monkeypatch.setattr(actions.os.path, "lexists", spy)
    report = undo_journal(journal, roots=[chosen], allow_foreign=True)
    assert report.restored == 0 and report.skipped == 1
    assert not any(str(path).startswith(("\\\\", "//")) or "serveur" in str(path)
                   for path in calls)


def test_undo_rejects_modified_signed_row_even_with_explicit_roots(tmp_path):
    """F5 : un journal signé reste vérifié ligne par ligne même avec des racines explicites."""
    a, b, groups = make_scene(tmp_path)
    report = apply_groups(groups, ApplyOptions(MODE_QUARANTINE, quarantine_parent=tmp_path))
    rows = read_journal(report.journal)
    rows[0]["taille"] = str(int(rows[0]["taille"]) + 1)
    with open(report.journal, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(actions.JOURNAL_COLUMNS))
        writer.writeheader()
        writer.writerows(rows)
    undo = undo_journal(report.journal, roots=[a, b])
    assert undo.restored == 1 and undo.skipped == 1 and undo.errors == 0


def test_undo_rejects_modified_or_added_signed_rows(tmp_path):
    """F5 : une ligne modifiée ou ajoutée sans signature valide est refusée."""
    _a, b, groups = make_scene(tmp_path)
    report = apply_groups(groups, ApplyOptions(MODE_QUARANTINE, quarantine_parent=tmp_path))
    rows = read_journal(report.journal)
    rows[0]["taille"] = str(int(rows[0]["taille"]) + 1)
    extra = dict(rows[1])
    extra["chemin_original"] = str(b / "forge.bin")
    with open(report.journal, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(actions.JOURNAL_COLUMNS))
        writer.writeheader()
        writer.writerows([*rows, extra])
    undo = undo_journal(report.journal)
    assert undo.restored == 1 and undo.skipped == 2 and undo.errors == 0
    assert not (b / "forge.bin").exists()


def test_undo_rejects_meta_replayed_in_another_journal(tmp_path):
    """F5 : un journal.meta.json authentique recopié ne valide pas les lignes d'un autre journal."""
    _a, _b, groups = make_scene(tmp_path)
    report = apply_groups(groups, ApplyOptions(MODE_QUARANTINE, quarantine_parent=tmp_path))
    rows = read_journal(report.journal)
    other = tmp_path / "Quarantaine_20270101_000000"
    payload = write(other / "A" / "x.bin", b"payload")
    shutil.copyfile(report.quarantine_dir / actions.JOURNAL_META_NAME,
                    other / actions.JOURNAL_META_NAME)
    target = tmp_path / "a" / "evil.bin"
    row = [str(target), str(payload), "A", "7", "", "A/x.bin", rows[0]["signature"]]
    with open(other / "journal.csv", "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(actions.JOURNAL_COLUMNS)
        writer.writerow(row)
    assert not actions.journal_is_trusted(other / "journal.csv")
    undo = undo_journal(other / "journal.csv")
    assert undo.restored == 0 and undo.skipped == 1 and not target.exists()


def test_hardlinked_keeper_is_not_a_valid_copy(tmp_path):
    """F6 : deux chemins du même fichier ne sont pas deux exemplaires distincts."""
    a = write(tmp_path / "a.bin", b"A" * 50)
    b = tmp_path / "b.bin"
    try:
        os.link(a, b)
    except OSError:
        pytest.skip("liens physiques indisponibles")
    keeper = FileItem(a, "A", tmp_path, 50, a.stat().st_mtime,
                      digest=full_digest(a), digest_full=True)
    item = FileItem(b, "B", tmp_path, 50, b.stat().st_mtime,
                    digest=full_digest(b), digest_full=True)
    keeper.action, item.action = ACTION_KEEP, ACTION_DELETE
    group = Group(1, KIND_EXACT, [keeper, item])
    assert actions.check_item(group, item, verify_content=True) == "aucun exemplaire conservé valide"
    report = apply_groups([group], ApplyOptions(MODE_DELETE))
    assert report.moved == 0 and a.exists() and b.exists()


def test_truncated_journal_key_is_repaired(tmp_path):
    """F7 : une clé vide ou tronquée est recréée et reste stable."""
    key_path = actions.user_data_dir() / actions.JOURNAL_KEY_NAME
    key_path.write_bytes(b"")
    first = actions._journal_key()
    assert first is not None and len(first) == 32
    assert actions._journal_key() == first
    assert key_path.read_bytes() == first


def test_delete_rehashes_keeper_before_each_deletion(tmp_path, monkeypatch):
    """P2 : le gardien est relu à chaque copie, sans cache qui masquerait une réécriture."""
    keeper_path = write(tmp_path / "a.bin", b"K" * 40)
    keeper = FileItem(keeper_path, "A", tmp_path, 40, keeper_path.stat().st_mtime,
                      digest=full_digest(keeper_path), digest_full=True)
    keeper.action = ACTION_KEEP
    items = []
    for index in range(3):
        path = write(tmp_path / f"copy{index}.bin", b"K" * 40)
        item = FileItem(path, "B", tmp_path, 40, path.stat().st_mtime,
                        digest=full_digest(path), digest_full=True)
        item.action = ACTION_DELETE
        items.append(item)
    group = Group(1, KIND_EXACT, [keeper, *items])
    calls: list[Path] = []
    real = actions._digest_matches

    def counting(path, digest, cancel):
        calls.append(path)
        return real(path, digest, cancel)

    monkeypatch.setattr(actions, "_digest_matches", counting)
    report = apply_groups([group], ApplyOptions(MODE_DELETE))
    assert report.moved == 3 and report.errors == 0
    assert sum(1 for path in calls if path == keeper_path) == 3


def test_keeper_rewritten_between_deletions_with_same_size_and_date_blocks_second(tmp_path):
    """P2 : gardien réécrit entre deux suppressions (taille et date conservées) : 2e fichier ignoré."""
    a, b = tmp_path / "a", tmp_path / "b"
    write(a / "origin.bin", b"K" * 500)
    write(b / "copie1.bin", b"K" * 500)
    write(b / "copie2.bin", b"K" * 500)
    result = scan(ScanOptions(folder_a=a, folder_b=b))
    assert len(result.groups) == 1
    group = result.groups[0]
    keeper = a / "origin.bin"

    def rewrite_keeper_after_first(n: int, total: int, label: str) -> None:
        if n != 1:
            return
        st = keeper.stat()
        keeper.write_bytes(b"Z" * 500)
        os.utime(keeper, ns=(st.st_atime_ns, st.st_mtime_ns))

    report = apply_groups([group], ApplyOptions(MODE_DELETE),
                          Hooks(progress=rewrite_keeper_after_first))
    remaining = [path for path in (b / "copie1.bin", b / "copie2.bin") if path.exists()]
    assert len(remaining) == 1 and report.moved == 1
    assert report.skipped and report.skipped[0].path == remaining[0]


def test_apply_groups_refuses_when_global_apply_lock_is_held(tmp_path):
    """F10 : un verrou unique par utilisateur empêche deux instances de supprimer les deux copies."""
    from azimut.core.fsutil import FolderLockError, folder_lock

    _a, b, groups = make_scene(tmp_path)
    with folder_lock(actions.user_data_dir() / "dedup-apply"):
        with pytest.raises(FolderLockError):
            apply_groups(groups, ApplyOptions(MODE_DELETE))
    assert all(item.path.exists() for group in groups for item in group.items)
    assert (b / "copie_one.bin").exists()


def test_undo_refuses_when_global_apply_lock_is_held(tmp_path):
    """F10 : l'annulation partage le même verrou unique que l'application."""
    from azimut.core.fsutil import FolderLockError, folder_lock

    _a, _b, groups = make_scene(tmp_path)
    report = apply_groups(groups, ApplyOptions(MODE_QUARANTINE, quarantine_parent=tmp_path))
    with folder_lock(actions.user_data_dir() / "dedup-apply"):
        with pytest.raises(FolderLockError):
            undo_journal(report.journal)


def test_undo_never_probes_external_stored_path(tmp_path, monkeypatch):
    """F4 : un chemin de quarantaine extérieur n'est ni sondé ni renvoyé."""
    chosen = tmp_path / "chosen"
    chosen.mkdir()
    qdir = tmp_path / "Quarantaine_20260101_000000"
    qdir.mkdir()
    outside = write(tmp_path / "hors" / "secret.bin", b"secret")
    journal = _fake_journal(qdir, [[str(chosen / "x.bin"), str(outside), "A", "6", "", ""]], None)
    calls: list[str] = []
    real_lstat = os.lstat
    real_lexists = os.path.lexists

    def lstat_spy(path, *args, **kwargs):
        calls.append(os.fspath(path))
        return real_lstat(path, *args, **kwargs)

    def lexists_spy(path):
        calls.append(os.fspath(path))
        return real_lexists(path)

    monkeypatch.setattr(actions.os, "lstat", lstat_spy)
    monkeypatch.setattr(actions.os.path, "lexists", lexists_spy)
    report = undo_journal(journal, roots=[chosen], allow_foreign=True)
    assert report.restored == 0 and report.skipped == 1
    assert outside.exists()
    assert not any(str(outside) == path or str(outside) in path for path in calls)


def test_journal_bounds_a_logical_line_before_csv(tmp_path):
    """M3 : une ligne logique géante lève ValueError avant la construction csv."""
    medium = tmp_path / "medium.csv"
    medium.write_text("chemin_original,chemin_quarantaine\n" + "a" * 70_000 + ",b\n",
                      encoding="utf-8")
    with pytest.raises(ValueError, match="trop longue"):
        undo_journal(medium)


def test_quarantine_fsync_error_keeps_file_in_place(tmp_path, monkeypatch):
    """M5 : une vraie erreur d'E/S du journal empêche le déplacement."""
    _a, b, groups = make_scene(tmp_path)
    real_fsync = actions._fsync
    calls = 0

    def fail_on_row(fh):
        nonlocal calls
        calls += 1
        if calls >= 2:                              # en-tête écrit, échec sur la ligne
            raise OSError(errno.EIO, "erreur d'entrée/sortie")
        return real_fsync(fh)

    monkeypatch.setattr(actions, "_fsync", fail_on_row)
    report = apply_groups(groups, ApplyOptions(MODE_QUARANTINE, quarantine_parent=tmp_path))
    assert report.moved == 0 and report.errors > 0
    assert all(item.path.exists() for group in groups for item in group.items)
    assert (b / "copie_one.bin").exists()


def test_quarantine_header_fsync_error_returns_report_without_moving(tmp_path, monkeypatch):
    """M5 : un échec EIO dès l'en-tête renvoie un rapport en erreur, fichiers intacts."""
    _a, b, groups = make_scene(tmp_path)

    def fail_fsync(_fh):
        raise OSError(errno.EIO, "erreur d'entrée/sortie")

    monkeypatch.setattr(actions, "_fsync", fail_fsync)
    report = apply_groups(groups, ApplyOptions(MODE_QUARANTINE, quarantine_parent=tmp_path))
    assert report.errors == 1 and report.moved == 0
    assert all(item.path.exists() for group in groups for item in group.items)
    assert (b / "copie_one.bin").exists()


def test_same_inode_different_dev_guard_keeps_both_when_keeper_disappears_on_rename(
        tmp_path, monkeypatch):
    """F6 : deux montages du même fichier sont détectés par renommage puis contrôle du gardien."""
    a_dir, b_dir = tmp_path / "a", tmp_path / "b"
    keeper_path = write(a_dir / "origin.bin", b"K" * 100)
    item_path = write(b_dir / "copie.bin", b"K" * 100)
    result = scan(ScanOptions(folder_a=a_dir, folder_b=b_dir))
    assert len(result.groups) == 1
    real_regular = actions._regular_stat
    real_rename = os.rename
    state = {"renamed": False}

    def fake_regular(path):
        if (Path(path) == keeper_path and state["renamed"]
                and not os.path.lexists(item_path)):
            return None                                  # même entrée vue par deux montages
        stat_value = real_regular(path)
        if stat_value is None:
            return None
        if Path(path) == keeper_path:
            return types.SimpleNamespace(st_mode=stat_value.st_mode, st_dev=1, st_ino=4242,
                                         st_size=stat_value.st_size, st_mtime=stat_value.st_mtime)
        if Path(path) == item_path:
            return types.SimpleNamespace(st_mode=stat_value.st_mode, st_dev=2, st_ino=4242,
                                         st_size=stat_value.st_size, st_mtime=stat_value.st_mtime)
        return stat_value

    def fake_rename(src, dst):
        outcome = real_rename(src, dst)
        if Path(src) == item_path:
            state["renamed"] = True
        elif Path(dst) == item_path:
            state["renamed"] = False
        return outcome

    monkeypatch.setattr(actions, "_regular_stat", fake_regular)
    monkeypatch.setattr(actions.os, "rename", fake_rename)
    report = apply_groups(result.groups, ApplyOptions(MODE_DELETE))
    assert report.moved == 0 and len(report.skipped) == 1
    assert keeper_path.exists() and item_path.exists()
    assert not any(path.name.startswith(".azimut-ident-") for path in tmp_path.rglob("*"))


def test_apply_groups_cancelled_during_cross_volume_copy(tmp_path, monkeypatch):
    """P5 : l'annulation pendant une copie laisse la source et ne publie pas la destination."""
    a, b = tmp_path / "a", tmp_path / "b"
    write(a / "origin.bin", b"1" * 500)
    source = write(b / "copie.bin", b"1" * 500)
    groups = scan(ScanOptions(folder_a=a, folder_b=b)).groups
    assert len(groups) == 1
    real_link, real_replace = os.link, os.replace
    real_copy = shutil.copyfileobj
    state = {"cancel": False}

    def no_link(path, target, *args, **kwargs):
        raise OSError(errno.EXDEV, "volumes différents")

    def exdev_source(path, target, *args, **kwargs):
        if Path(path) == source:
            raise OSError(errno.EXDEV, "volumes différents")
        return real_replace(path, target, *args, **kwargs)

    def cancel_after_first_block(src_handle, dst_handle, length=0):
        real_copy(src_handle, dst_handle, length)
        state["cancel"] = True

    monkeypatch.setattr(fsutil.os, "link", no_link)
    monkeypatch.setattr(fsutil.os, "replace", exdev_source)
    monkeypatch.setattr(fsutil.shutil, "copyfileobj", cancel_after_first_block)
    report = apply_groups(groups, ApplyOptions(MODE_QUARANTINE, quarantine_parent=tmp_path),
                          Hooks(cancel=lambda: state["cancel"]))
    monkeypatch.setattr(fsutil.os, "link", real_link)
    monkeypatch.setattr(fsutil.os, "replace", real_replace)
    monkeypatch.setattr(fsutil.shutil, "copyfileobj", real_copy)
    assert report.cancelled is True and report.moved == 0
    assert source.read_bytes() == b"1" * 500
    assert read_journal(report.journal) == []
    assert not any(path.name.startswith(".azimut-part-") for path in tmp_path.rglob("*"))


def test_apply_quarantine_refuses_modified_source_before_move(tmp_path, monkeypatch):
    """F8 : une source modifiée après l'empreinte n'est pas déplacée."""
    _a, b, groups = make_scene(tmp_path)
    doomed = b / "copie_one.bin"
    real_digest = actions.full_digest

    def digest_then_modify(path, cancel=None):
        digest = real_digest(path, cancel)
        if Path(path) == doomed:
            doomed.write_bytes(b"nouvelle version")
        return digest

    monkeypatch.setattr(actions, "full_digest", digest_then_modify)
    report = apply_groups(groups, ApplyOptions(MODE_QUARANTINE, quarantine_parent=tmp_path))
    assert report.errors > 0 and report.moved == 1       # l'autre groupe reste traité
    assert doomed.read_bytes() == b"nouvelle version"
    assert not (report.quarantine_dir / "B" / "copie_one.bin").exists()


def test_apply_groups_calls_kept_once_per_group(tmp_path, monkeypatch):
    """P4 : le calcul des exemplaires gardés n'est plus refait pour chaque fichier."""
    _a, _b, groups = make_scene(tmp_path)
    calls = 0
    original = Group.kept

    def counting(self):
        nonlocal calls
        calls += 1
        return original(self)

    monkeypatch.setattr(Group, "kept", counting)
    report = apply_groups(groups, ApplyOptions(MODE_DELETE))
    assert report.moved == 2
    assert calls == len(groups)


def test_bounded_journal_lines_ignores_commas_inside_quotes():
    import io
    line = 'a,"' + ("," * 4096) + '",b\n'
    assert list(actions._bounded_journal_lines(io.StringIO(line))) == [line]
    with pytest.raises(ValueError):
        list(actions._bounded_journal_lines(io.StringIO(",".join(["x"] * 5000) + "\n")))


def test_journal_is_trusted_loads_hmac_key_once(tmp_path, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b"
    write(a / "keep.bin", b"X" * 40)
    for index in range(3):
        write(b / f"copy{index}.bin", b"X" * 40)
    result = scan(ScanOptions(folder_a=a, folder_b=b))
    report = apply_groups(result.groups, ApplyOptions(MODE_QUARANTINE, quarantine_parent=tmp_path))
    assert report.moved == 3 and report.errors == 0
    original = actions._journal_key
    calls: list[bytes] = []

    def counting():
        key = original()
        calls.append(key)
        return key

    monkeypatch.setattr(actions, "_journal_key", counting)
    assert actions.journal_is_trusted(report.journal) is True
    assert len(calls) == 1                 # métadonnées et lignes partagent la même clé
    calls.clear()
    undo = undo_journal(report.journal)
    assert undo.restored == 3 and undo.errors == 0
    assert len(calls) == 1


def test_quarantine_journal_records_actual_source_size(tmp_path, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b"
    write(a / "keep.bin", b"Y" * 40)
    write(b / "delete.bin", b"Y" * 40)
    result = scan(ScanOptions(folder_a=a, folder_b=b))
    original_check = actions.check_item

    def check(group, item, *args, **kwargs):
        reason = original_check(group, item, *args, **kwargs)
        if reason is None:
            item.size = 1                  # simule un écart entre l'élément et l'état relevé
        return reason

    monkeypatch.setattr(actions, "check_item", check)
    report = apply_groups(result.groups, ApplyOptions(MODE_QUARANTINE, quarantine_parent=tmp_path))
    assert report.moved == 1 and report.errors == 0
    rows = actions._read_journal_rows(report.journal)
    assert len(rows) == 1 and rows[0]["taille"] == "40"
    undo = undo_journal(report.journal)
    assert undo.restored == 1 and undo.errors == 0
    assert (b / "delete.bin").read_bytes() == b"Y" * 40


def test_dedup_double_click_revalidates_symlink_target(tmp_path, monkeypatch):
    from azimut.modules.dedup import window as dedup_window
    from azimut.modules.dedup.dedup_widgets import ROLE
    from azimut.modules.dedup.model import FileItem

    opened: list[Path] = []

    class Desktop:
        @staticmethod
        def openUrl(url) -> bool:
            opened.append(Path(url.toLocalFile()))
            return True

    class Index:
        def __init__(self, item):
            self.item = item

        def siblingAtColumn(self, _column):
            return self

        def data(self, role=0):
            return self.item if role == ROLE else None

    class FakeSelf:
        preview_a = preview_b = None

        def __init__(self):
            self.said: list[tuple] = []

        def _say(self, *args):
            self.said.append(args)

    monkeypatch.setattr(dedup_window, "QDesktopServices", Desktop)
    evil = tmp_path / "evil.desktop"
    evil.write_text("[Desktop Entry]\nExec=x\n", encoding="utf-8")
    link = tmp_path / "photo.jpg"
    try:
        link.symlink_to(evil)
    except OSError:
        pytest.skip("liens symboliques indisponibles")
    item = FileItem(link, "A", tmp_path, 10, 0.0)
    fake = FakeSelf()
    dedup_window.DedupWindow._on_double_click(fake, Index(item))
    assert opened[-1].resolve() == tmp_path.resolve()
    real = tmp_path / "real.jpg"
    real.write_bytes(b"image")
    link.unlink()
    link.symlink_to(real)
    dedup_window.DedupWindow._on_double_click(fake, Index(item))
    assert opened[-1].resolve() == real.resolve()


def test_quarantine_prehash_par_lot_natif_et_journal_identique(tmp_path, monkeypatch):
    from azimut.core import native

    if os.name != "posix" or native.load() is None:
        pytest.skip("préhachage POSIX avec extension native")
    _a, b, groups = make_scene(tmp_path)
    expected = {full_digest(b / "copie_one.bin"), full_digest(b / "deep" / "dir" / "copie_two.bin")}
    calls: list[tuple[str, int]] = []
    real_batch = native.digest_batch

    def spy(paths, mode, sizes=None, **kwargs):
        calls.append((mode, len(paths)))
        return real_batch(paths, mode, sizes, **kwargs)

    monkeypatch.setattr(native, "digest_batch", spy)
    report = apply_groups(groups, ApplyOptions(MODE_QUARANTINE, quarantine_parent=tmp_path))
    assert report.moved == 2 and report.errors == 0
    assert calls == [("full", 2)]
    rows = read_journal(report.journal)
    assert len(rows) == 2 and {row["empreinte"] for row in rows} == expected


def test_quarantine_prehash_decoupe_par_lots(tmp_path, monkeypatch):
    from azimut.core import native

    if os.name != "posix" or native.load() is None:
        pytest.skip("préhachage POSIX avec extension native")
    _a, _b, groups = make_scene(tmp_path)
    calls: list[tuple[str, int]] = []
    real_batch = native.digest_batch

    def spy(paths, mode, sizes=None, **kwargs):
        calls.append((mode, len(paths)))
        return real_batch(paths, mode, sizes, **kwargs)

    monkeypatch.setattr(native, "digest_batch", spy)
    monkeypatch.setattr(actions, "QUARANTINE_PREHASH_FILES", 1)
    report = apply_groups(groups, ApplyOptions(MODE_QUARANTINE, quarantine_parent=tmp_path))
    assert report.moved == 2
    assert calls == [("full", 1), ("full", 1)]


def test_quarantine_prehash_respecte_la_borne_octets(tmp_path, monkeypatch):
    from azimut.core import native

    if os.name != "posix" or native.load() is None:
        pytest.skip("préhachage POSIX avec extension native")
    _a, _b, groups = make_scene(tmp_path)
    calls: list[tuple[str, int]] = []
    real_batch = native.digest_batch

    def spy(paths, mode, sizes=None, **kwargs):
        calls.append((mode, len(paths)))
        return real_batch(paths, mode, sizes, **kwargs)

    monkeypatch.setattr(native, "digest_batch", spy)
    monkeypatch.setattr(actions, "QUARANTINE_PREHASH_BYTES", 400)
    report = apply_groups(groups, ApplyOptions(MODE_QUARANTINE, quarantine_parent=tmp_path))
    assert report.moved == 2 and report.errors == 0
    assert calls == []


def test_quarantine_prehash_natif_en_echec_log_warn_et_repli(tmp_path, monkeypatch):
    from azimut.core import native

    if os.name != "posix" or native.load() is None:
        pytest.skip("préhachage POSIX avec extension native")
    _a, b, groups = make_scene(tmp_path)
    expected = {full_digest(b / "copie_one.bin"), full_digest(b / "deep" / "dir" / "copie_two.bin")}

    def broken(*_args, **_kwargs):
        raise RuntimeError("extension en panne")

    monkeypatch.setattr(native, "digest_batch", broken)
    logs: list[tuple[str, str]] = []
    report = apply_groups(groups, ApplyOptions(MODE_QUARANTINE, quarantine_parent=tmp_path),
                          Hooks(log=lambda level, text: logs.append((level, text))))
    assert report.moved == 2 and report.errors == 0
    assert len([text for level, text in logs if level == "WARN" and "Préhachage" in text]) == 1
    assert {row["empreinte"] for row in read_journal(report.journal)} == expected


def test_quarantine_rehache_si_source_modifiee_apres_prehachage(tmp_path, monkeypatch):
    import hashlib

    from azimut.core import native

    if os.name != "posix" or native.load() is None:
        pytest.skip("préhachage POSIX avec extension native")
    _a, b, groups = make_scene(tmp_path)
    doomed = b / "copie_one.bin"
    st = doomed.stat()
    new_data = b"2" * 500
    real_batch = native.digest_batch

    def spy(paths, mode, sizes=None, **kwargs):
        result = real_batch(paths, mode, sizes, **kwargs)
        if mode == "full" and any(Path(p) == doomed for p in paths):
            doomed.write_bytes(new_data)
            os.utime(doomed, ns=(st.st_atime_ns, st.st_mtime_ns))
        return result

    monkeypatch.setattr(native, "digest_batch", spy)
    report = apply_groups(groups, ApplyOptions(MODE_QUARANTINE, quarantine_parent=tmp_path))
    assert report.moved == 2 and report.errors == 0
    row = next(r for r in read_journal(report.journal)
               if Path(r["chemin_original"]).name == "copie_one.bin")
    assert int(row["taille"]) == len(new_data)
    assert row["empreinte"] == hashlib.blake2b(new_data, digest_size=32).hexdigest()


def test_apply_announce_le_fichier_courant_avant_le_travail(tmp_path, monkeypatch):
    _a, _b, groups = make_scene(tmp_path)
    seen: list[tuple[int, int, str]] = []
    observed: list[tuple[str, list[tuple[int, int, str]]]] = []
    real_check = actions.check_item

    def check_spy(*args, **kwargs):
        item = args[1] if len(args) > 1 else kwargs["item"]
        observed.append((item.path.name, list(seen)))
        return real_check(*args, **kwargs)

    monkeypatch.setattr(actions, "check_item", check_spy)
    report = apply_groups(groups, ApplyOptions(MODE_DELETE),
                          Hooks(progress=lambda d, t, label: seen.append((d, t, label))))
    assert report.moved == 2 and len(observed) == 2
    for index, (name, events) in enumerate(observed):
        assert (index, 2, name) in events


def test_undo_announce_le_fichier_courant_avant_le_travail(tmp_path, monkeypatch):
    _a, _b, groups = make_scene(tmp_path)
    report = apply_groups(groups, ApplyOptions(MODE_QUARANTINE, quarantine_parent=tmp_path))
    seen: list[tuple[int, int, str]] = []
    during: list[tuple[str, list[tuple[int, int, str]]]] = []
    real_digest = actions.full_digest

    def spy(path, *args, **kwargs):
        during.append((Path(path).name, list(seen)))
        return real_digest(path, *args, **kwargs)

    monkeypatch.setattr(actions, "full_digest", spy)
    result = undo_journal(report.journal, Hooks(progress=lambda d, t, label: seen.append((d, t, label))))
    assert result.restored == 2
    assert {name for name, _events in during} == {"copie_one.bin", "copie_two.bin"}
    for name, events in during:
        assert any(done < 2 and total == 2 and label == name for done, total, label in events)


def test_bounded_journal_lines_equivaut_a_l_ancien_parcours():
    import random

    def reference(lines):
        chars = 0
        commas = 0
        in_quotes = False
        for line in lines:
            chars += len(line)
            index = 0
            while index < len(line):
                char = line[index]
                if char == '"':
                    if in_quotes and index + 1 < len(line) and line[index + 1] == '"':
                        index += 2
                        continue
                    in_quotes = not in_quotes
                elif char == "," and not in_quotes:
                    commas += 1
                index += 1
            if chars > actions.MAX_JOURNAL_LINE_CHARS:
                raise ValueError("Journal invalide : ligne trop longue.")
            if commas >= actions.MAX_JOURNAL_FIELDS:
                raise ValueError("Journal invalide : trop de champs sur une ligne.")
            if not in_quotes:
                chars = 0
                commas = 0
            yield line

    rng = random.Random(1234)
    alphabet = ['"', ",", "a", "\n"]
    for _trial in range(250):
        chunks = ["".join(rng.choice(alphabet) for _ in range(rng.randrange(0, 25)))
                  for _ in range(rng.randrange(1, 7))]
        results = []
        for fn in (reference, actions._bounded_journal_lines):
            try:
                results.append(("ok", list(fn(chunks))))
            except Exception as exc:      # noqa: BLE001 - comparaison d'erreurs volontaire
                results.append((type(exc), str(exc)))
        assert results[0] == results[1], chunks


def test_clean_text_encode_d_abord_garde_les_surrogates():
    assert actions._clean_text("nom-é.txt") == "nom-é.txt"
    assert actions._clean_text("a\ud800b") == "a\ufffdb"
    assert actions._clean_text("\udcff") == "\ufffd"
