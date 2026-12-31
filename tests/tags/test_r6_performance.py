"""Non-régressions R6 : lots d'annulation, transport ExifTool, lecture parallèle et cache."""
from __future__ import annotations

import copy
import io
import json
import os
import queue
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from azimut.core.storage import LocalJsonStorage, get_storage, set_storage
from azimut.core.workers import CancelledError, ProcessResult
from azimut.modules.tags import engine as eng
from azimut.modules.tags import workers as wk
from azimut.modules.tags.engine import TagChange, TagEntry

EXIFTOOL = shutil.which("exiftool")
FFMPEG = shutil.which("ffmpeg")
needs_tools = pytest.mark.skipif(not (EXIFTOOL and FFMPEG), reason="ExifTool et FFmpeg requis")


class FakeStorage:
    """Stockage en mémoire qui compte les lectures/écritures et isole les enregistrements."""

    def __init__(self) -> None:
        self.data: dict[tuple[str, str], dict] = {}
        self.loads: dict[str, int] = {}
        self.saves: dict[str, int] = {}
        self.deletes: dict[str, int] = {}

    def save(self, collection: str, key: str, record: dict) -> None:
        self.data[(collection, key)] = copy.deepcopy(record)
        self.saves[collection] = self.saves.get(collection, 0) + 1

    def load(self, collection: str, key: str):
        self.loads[collection] = self.loads.get(collection, 0) + 1
        record = self.data.get((collection, key))
        return copy.deepcopy(record) if record is not None else None

    def list_keys(self, collection: str) -> list[str]:
        return sorted(k for c, k in self.data if c == collection)

    def delete(self, collection: str, key: str) -> None:
        self.data.pop((collection, key), None)
        self.deletes[collection] = self.deletes.get(collection, 0) + 1

    def path_for(self, collection: str, key: str) -> Path:
        raise AssertionError("chemin disque non utilisé par ce faux stockage")


def _fingerprint(path: Path) -> dict:
    fp = eng.file_fingerprint(path)
    assert fp is not None
    return fp


def test_older_undo_batches_are_updated_in_batches_not_per_file(tmp_path, monkeypatch):
    """P1 : 500 fichiers restaurés ne relisent chaque ancien lot qu'une fois par vidage."""
    storage = FakeStorage()
    files = []
    for i in range(500):
        p = tmp_path / f"f{i:04d}.jpg"
        p.write_bytes(b"x")
        files.append(p)
    key = "20260105-000000-000001"
    older = ["20260101-000000-000001", "20260102-000000-000001", "20260103-000000-000001"]
    fps = {p: _fingerprint(p) for p in files}
    for old_key in older:
        storage.save(eng.UNDO_COLLECTION, old_key, {
            "files": [{"path": str(p), "post": fps[p], "before": {}} for p in files],
            "changes": [], "complete": True, "version": 1,
        })
    items = [{"path": str(p), "index": i + 1, "before": {}, "pre": fps[p], "post": fps[p]}
             for i, p in enumerate(files)]
    storage.save(eng.UNDO_COLLECTION, key, eng.undo_record(items, []))
    storage.loads.clear()
    storage.saves.clear()
    monkeypatch.setattr(wk, "get_storage", lambda: storage)
    worker = wk.UndoWorker(Path("/usr/bin/exiftool"), key, lock_folders=False)
    try:
        result = worker.do_work()
    finally:
        worker._cleanup()
    assert len(result["restored"]) == 500 and result["failed"] == 0
    # Vidages à 200, 400 puis 500 : 9 lectures et 9 écritures pour les 3 anciens lots.
    assert storage.loads.get(eng.UNDO_COLLECTION, 0) <= 1 + 9
    assert storage.saves.get(eng.UNDO_COLLECTION, 0) <= 9
    for old_key in older:
        rec = storage.load(eng.UNDO_COLLECTION, old_key)
        assert rec and all(entry["post"] for entry in rec["files"])


@needs_tools
def test_older_undo_flush_requeues_moves_after_storage_failure(tmp_path):
    class FailOnceStorage(FakeStorage):
        def __init__(self):
            super().__init__()
            self.fail = True

        def save(self, collection, key, record):
            if self.fail and collection == eng.UNDO_COLLECTION and key == "20260101-000000-000001":
                self.fail = False
                raise OSError("panne temporaire")
            super().save(collection, key, record)

    path = tmp_path / "a.jpg"
    path.write_bytes(b"x")
    pre = _fingerprint(path)
    current = dict(pre, size=pre["size"] + 1)
    storage = FailOnceStorage()
    old_key = "20260101-000000-000001"
    storage.fail = False
    storage.save(eng.UNDO_COLLECTION, old_key, {
        "files": [{"path": str(path), "post": pre, "before": {}}],
        "changes": [], "complete": True,
    })
    storage.fail = True
    worker = wk.UndoWorker(Path("/usr/bin/exiftool"), "20260105-000000-000001", lock_folders=False)
    try:
        worker._moved[eng.path_key(path)] = [(pre, current)]
        worker._flush_older_undo_batches(storage)
        assert worker._moved, "les déplacements non enregistrés doivent rester en attente"
        worker._flush_older_undo_batches(storage)
    finally:
        worker._cleanup()
    assert worker._moved == {}
    saved = storage.load(eng.UNDO_COLLECTION, old_key)
    assert saved and eng.fingerprint_matches(saved["files"][0]["post"], current)


@needs_tools
def test_undo_chain_a_b_c_remains_reversible(tmp_path, qapp):
    previous = get_storage()
    set_storage(LocalJsonStorage(tmp_path / "storage"))
    try:
        jpg = tmp_path / "a.jpg"
        subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                        "color=c=red:s=32x32:d=1", "-frames:v", "1", str(jpg)], check=True)
        exiftool = Path(EXIFTOOL)
        keys = []
        for value in ("A", "B", "C"):
            res = wk.WriteWorker(exiftool, [jpg], [TagChange("set", "XMP-dc:Title", value)]).do_work()
            keys.append(res["key"])
        for key, expected in ((keys[2], "B"), (keys[1], "A"), (keys[0], None)):
            undo = wk.UndoWorker(exiftool, key).do_work()
            assert undo["restored"] == [jpg] and undo["failed"] == 0
            out = subprocess.run([EXIFTOOL, "-json", "-G1", "-a", "-s", str(jpg)],
                                 capture_output=True, text=True, check=True)
            tags = json.loads(out.stdout)[0]
            assert tags.get("XMP-dc:Title") == expected
    finally:
        set_storage(previous)


# ── P2 : transport par blocs et synchronisation stderr ───────────────────────
def test_session_pump_block_puts_one_item_per_command():
    payload = (b"[" + b",".join(b'{"i":%d}' % i for i in range(200_000))
               + b"]\n{ready}\n")
    items: queue.Queue = queue.Queue()
    wk._ExifToolSession._pump(io.BytesIO(payload), items, marker="{ready}", max_output=64 * 1024 * 1024)
    got = []
    while True:
        try:
            item = items.get_nowait()
        except queue.Empty:
            break
        if item is not None:
            got.append(item)
    assert len(got) == 1
    parsed = json.loads(got[0])
    assert len(parsed) == 200_000 and parsed[199_999]["i"] == 199_999


def test_session_pump_block_handles_crlf_and_refuses_oversized_output():
    items: queue.Queue = queue.Queue()
    wk._ExifToolSession._pump(io.BytesIO(b'{"a":1}\r\n{ready}\r\n'), items, marker="{ready}")
    assert items.get_nowait() == '{"a":1}'
    while not items.empty():
        items.get_nowait()

    too_big: queue.Queue = queue.Queue()
    wk._ExifToolSession._pump(io.BytesIO(b"x" * 100 + b"\n{ready}\n"), too_big,
                              marker="{ready}", max_output=32)
    assert too_big.get_nowait() is wk._SESSION_LINE_OVERFLOW


def test_session_pump_block_does_not_deliver_eof_without_sentinel():
    items: queue.Queue = queue.Queue()
    wk._ExifToolSession._pump(io.BytesIO(b'{"a":1}\n'), items, marker="{ready}")
    while not items.empty():
        assert items.get_nowait() is None


def _fake_script(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "fake_exiftool.py"
    script.write_text(f"#!{sys.executable}\nimport sys, time\n" + body, encoding="utf-8")
    script.chmod(0o755)
    return script


@pytest.mark.skipif(os.name == "nt", reason="script exécutable POSIX")
def test_session_echo4_attaches_late_warning_and_does_not_leak_marker(tmp_path, qapp):
    script = _fake_script(tmp_path, """
marker = ''
echo = False
for line in sys.stdin:
    line = line.rstrip('\\r\\n')
    if line == '-echo4':
        echo = True
    elif echo:
        marker = line
        echo = False
    elif line == '-execute':
        sys.stdout.write('{"ok":1}\\n{ready}\\n')
        sys.stdout.flush()
        time.sleep(0.1)
        sys.stderr.write('Warning: fin proche\\n' + marker + '\\n')
        sys.stderr.flush()
""")
    worker = wk.ExifToolWorker(script)
    try:
        res = worker._session.execute(["-ver"], timeout=2.0)
        assert res.returncode == 0 and res.stdout == '{"ok":1}'
        assert "Warning: fin proche" in res.stderr
        assert "{err-ready}" not in res.stderr
    finally:
        worker._cleanup()


@pytest.mark.skipif(os.name == "nt", reason="script exécutable POSIX")
def test_session_stderr_marker_is_used_even_with_heavy_stderr(tmp_path, qapp, monkeypatch):
    script = _fake_script(tmp_path, """
marker = ''
echo = False
for line in sys.stdin:
    line = line.rstrip('\\r\\n')
    if line == '-echo4':
        echo = True
    elif echo:
        marker = line
        echo = False
    elif line == '-execute':
        sys.stderr.write(''.join(f'Warning: ligne {i}\\n' for i in range(10000)))
        sys.stderr.write(marker + '\\n')
        sys.stderr.flush()
        sys.stdout.write('{ready}\\n')
        sys.stdout.flush()
""")
    worker = wk.ExifToolWorker(script)
    try:
        res = worker._session.execute(["-ver"], timeout=4.0)
        assert res.returncode == 0 and not res.timed_out
        assert "Warning: ligne 9999" in res.stderr
    finally:
        worker._cleanup()


@pytest.mark.skipif(os.name == "nt", reason="script exécutable POSIX")
def test_session_idle_timeout_resets_on_activity_and_expires_when_mute(tmp_path, qapp):
    active = _fake_script(tmp_path, """
marker = ''
echo = False
for line in sys.stdin:
    line = line.rstrip('\\r\\n')
    if line == '-echo4':
        echo = True
    elif echo:
        marker = line
        echo = False
    elif line == '-execute':
        for i in range(5):
            time.sleep(0.08)
            sys.stdout.write(f'{{"i":{i}}}\\n')
            sys.stdout.flush()
        sys.stderr.write(marker + '\\n')
        sys.stderr.flush()
        sys.stdout.write('{ready}\\n')
        sys.stdout.flush()
""")
    worker = wk.ExifToolWorker(active)
    try:
        res = worker._session.execute(["-ver"], timeout=0.25)
        assert res.returncode == 0 and not res.timed_out
        assert '"i":4' in res.stdout
    finally:
        worker._cleanup()

    mute_dir = tmp_path / "mute"
    mute_dir.mkdir()
    mute = _fake_script(mute_dir, """
for line in sys.stdin:
    if line.strip() == '-execute':
        time.sleep(2.0)
""")
    worker = wk.ExifToolWorker(mute)
    try:
        res = worker._session.execute(["-ver"], timeout=0.2)
        assert res.timed_out
    finally:
        worker._cleanup()


def test_read_records_uses_constant_inactivity_timeout(monkeypatch):
    worker = wk.ExifToolWorker(Path("/usr/bin/exiftool"))
    timeouts: list[float] = []
    try:
        def fake_exec(lines, timeout):
            timeouts.append(timeout)
            return ProcessResult(0, "[]", "")
        monkeypatch.setattr(worker, "_exec", fake_exec)
        paths = [Path(f"/tmp/p{i}.jpg") for i in range(200)]
        worker.read_records(paths)
        assert timeouts == [120.0]
    finally:
        worker._cleanup()


@pytest.mark.skipif(os.name == "nt", reason="script exécutable POSIX")
def test_session_output_too_large_is_refused(tmp_path, qapp, monkeypatch):
    script = _fake_script(tmp_path, """
marker = ''
echo = False
for line in sys.stdin:
    line = line.rstrip('\\r\\n')
    if line == '-echo4':
        echo = True
    elif echo:
        marker = line
        echo = False
    elif line == '-execute':
        sys.stdout.write('x' * 500 + '\\n{ready}\\n')
        sys.stdout.flush()
""")
    monkeypatch.setattr(wk, "_MAX_SESSION_OUTPUT", 100)
    worker = wk.ExifToolWorker(script)
    try:
        res = worker._session.execute(["-ver"], timeout=2.0)
        assert res.returncode == -1 and "trop volumineuse" in res.stderr
    finally:
        worker._cleanup()


# ── P3 : lecture parallèle, ordre et repli ───────────────────────────────────
def test_read_worker_parallel_matches_sequential_order_and_closes_sessions(tmp_path, monkeypatch):
    files = []
    for i in range(120):
        p = tmp_path / f"f{i:03d}.jpg"
        p.write_bytes(b"\xff\xd8\xff\xe0" + b"\0" * 8)
        files.append(p)
    order = sorted(files, key=lambda p: str(p).lower())
    created: list[wk._ExifToolSession] = []
    original_init = wk._ExifToolSession.__init__

    def init(self, owner):
        original_init(self, owner)
        created.append(self)

    def fake_execute(self, lines, timeout=120.0):
        paths = [line for line in lines if line.startswith(str(tmp_path))]
        time.sleep(0.02)
        records = [{
            "SourceFile": p, "File:FileType": "JPEG", "File:FileTypeExtension": "jpg",
            "EXIF:Make": "Canon", "XMP-dc:Title": Path(p).name, "XMP-dc:Subject": ["a", "b"],
        } for p in paths]
        return ProcessResult(0, json.dumps(records), "")

    monkeypatch.setattr(wk._ExifToolSession, "__init__", init)
    monkeypatch.setattr(wk._ExifToolSession, "execute", fake_execute)

    class FourRead(wk.ReadWorker):
        READ_SESSION_COUNT = 4

    worker4 = FourRead(Path("/usr/bin/exiftool"), [tmp_path], recursive=False)
    progress: list[int] = []
    logs: list[tuple[str, str]] = []
    worker4.progress.connect(lambda done, _total, _label: progress.append(done))
    worker4.log.connect(lambda level, text: logs.append((level, text)))
    try:
        results4 = worker4.do_work()
    finally:
        worker4._cleanup()
    used4 = [s for s in created if s is not worker4._session]
    assert 1 <= len(used4) <= 4
    assert [r.path for r in results4] == order
    assert all(next(e for e in r.entries if e.name == "Title").value == r.path.name
               for r in results4)
    assert all(next(e for e in r.entries if e.name == "Subject").items == ("a", "b")
               for r in results4)
    assert progress == sorted(progress) and progress and progress[-1] == 120
    # Les entrées identiques d'un fichier à l'autre partagent le cache de l'exécution.
    makes = [next(e for e in r.entries if e.name == "Make") for r in results4]
    assert makes and all(entry is makes[0] for entry in makes)

    created.clear()

    class OneRead(wk.ReadWorker):
        READ_SESSION_COUNT = 1

    worker1 = OneRead(Path("/usr/bin/exiftool"), [tmp_path], recursive=False)
    try:
        results1 = worker1.do_work()
    finally:
        worker1._cleanup()
    used1 = [s for s in created if s is not worker1._session]
    assert len(used1) == 1
    def described(result_list):
        return [(r.path, [(e.full_name, e.value, e.items) for e in r.entries])
                for r in result_list]
    assert described(results1) == described(results4)


def test_read_worker_falls_back_per_file_and_reports_in_order(tmp_path, monkeypatch):
    files = [tmp_path / f"f{i}.jpg" for i in range(3)]
    for p in files:
        p.write_bytes(b"\xff\xd8\xff\xe0" + b"\0" * 8)

    def fake_execute(self, lines, timeout=120.0):
        paths = [line for line in lines if line.startswith(str(tmp_path))]
        if len(paths) > 1:
            return ProcessResult(0, "pas du JSON", "")
        return ProcessResult(0, json.dumps([{
            "SourceFile": paths[0], "File:FileType": "JPEG", "File:FileTypeExtension": "jpg",
            "XMP-dc:Title": Path(paths[0]).name,
        }]), "")

    monkeypatch.setattr(wk._ExifToolSession, "execute", fake_execute)
    worker = wk.ReadWorker(Path("/usr/bin/exiftool"), [tmp_path], recursive=False)
    logs: list[tuple[str, str]] = []
    worker.log.connect(lambda level, text: logs.append((level, text)))
    try:
        results = worker.do_work()
    finally:
        worker._cleanup()
    assert [r.path for r in results] == files
    assert all(not r.error and r.entries for r in results)
    messages = [text for _level, text in logs]
    assert messages.index("Lecture groupée impossible : lecture fichier par fichier.") >= 0
    assert sum("sortie inexploitable" in text for text in messages) == 1


def test_snapshot_skips_struct_read_without_xmp(tmp_path):
    class SnapWorker(wk.ExifToolWorker):
        def __init__(self):
            super().__init__(Path("/usr/bin/exiftool"))
            self.calls = 0

        def read_records(self, paths, *, numeric=False, struct=False):
            self.calls += 1
            assert struct and numeric
            return [{"SourceFile": str(paths[0]), "XMP-dc:Title": "ancien"}]

        def do_work(self):
            return None

    image = tmp_path / "a.jpg"
    image.write_bytes(b"x")
    worker = SnapWorker()
    try:
        flat = [TagEntry("IFD0", "Make", "Canon"), TagEntry("ExifIFD", "DateTimeOriginal", "2020")]
        changes = [TagChange("delete", "All")]
        assert worker.snapshot_entries_for(image, flat, changes) is flat
        assert worker.calls == 0
        xmp = [TagEntry("XMP-dc", "Title", "ancien")]
        changed = [TagChange("delete", "XMP-dc:Title")]
        assert worker.snapshot_entries_for(image, xmp, changed)[0].value == "ancien"
        assert worker.calls == 1
    finally:
        worker._cleanup()


# ── P5 : cache ciblé de parse_entries ────────────────────────────────────────
def test_parse_entries_cache_shares_frozen_entries_but_not_items_or_file_tags():
    cache: dict = {}
    rec = {"XMP-dc:Title": "Paris", "XMP-dc:Subject": ["a", "b"], "File:FileName": "a.jpg",
           "System:FileName": "a.jpg", "XMP-mwg-rs:RegionInfo": {"Name": "x"}}
    first = eng.parse_entries(rec, cache=cache)
    second = eng.parse_entries(rec, cache=cache)
    first_by_full = {e.full_name: e for e in first}
    second_by_full = {e.full_name: e for e in second}
    assert first_by_full["XMP-dc:Title"] is second_by_full["XMP-dc:Title"]
    assert first_by_full["XMP-dc:Subject"] is second_by_full["XMP-dc:Subject"]
    assert first_by_full["File:FileName"] is not second_by_full["File:FileName"]
    assert first_by_full["System:FileName"] is not second_by_full["System:FileName"]
    assert first_by_full["XMP-mwg-rs:RegionInfo"] is not second_by_full["XMP-mwg-rs:RegionInfo"]

    joined_list = eng.parse_entries({"XMP-dc:Subject": ["a", "b"]}, cache=cache)[0]
    joined_scalar = eng.parse_entries({"XMP-dc:Subject": "a, b"}, cache=cache)[0]
    assert joined_list is not joined_scalar
    assert joined_list.items == ("a", "b") and joined_scalar.items == ()

    long_value = "x" * 300
    long_a = eng.parse_entries({"XMP-dc:Description": long_value}, cache=cache)[0]
    long_b = eng.parse_entries({"XMP-dc:Description": long_value}, cache=cache)[0]
    assert long_a is not long_b


# ── P6 : annulation et parties illisibles conservées ─────────────────────────
def test_finalize_undo_keeps_parts_when_cancelled():
    storage = FakeStorage()
    key = "20260105-000000-000009"
    part_key = eng.undo_part_key(key, 1)
    storage.save(eng.UNDO_PARTS_COLLECTION, part_key, {"file": {"path": "/x/a.jpg"}})
    worker = wk.WriteWorker(Path("/usr/bin/exiftool"), [Path("/x/a.jpg")],
                            [TagChange("set", "XMP-dc:Title", "x")])
    worker.cancel()
    try:
        result_key = worker._finalize_undo(storage, key, [
            {"path": "/x/a.jpg", "before": {"XMP-dc:Title": "A"}, "index": 1},
        ])
    finally:
        worker._cleanup()
    assert result_key == key
    assert storage.load(eng.UNDO_COLLECTION, key)["complete"] is True
    assert storage.load(eng.UNDO_PARTS_COLLECTION, part_key) is not None


def test_undo_keeps_unreadable_part_and_does_not_delete_batch(tmp_path, monkeypatch):
    storage = LocalJsonStorage(tmp_path / "storage")
    key = "20260105-000000-000010"
    image = tmp_path / "a.jpg"
    image.write_bytes(b"contenu")
    item = {"path": str(image), "index": 1, "before": {}, "post": _fingerprint(image)}
    storage.save(eng.UNDO_COLLECTION, key, eng.undo_record([], [], complete=False))
    storage.save(eng.UNDO_PARTS_COLLECTION, eng.undo_part_key(key, 1), {"file": item})
    bad_key = eng.undo_part_key(key, 2)
    bad_part = storage.path_for(eng.UNDO_PARTS_COLLECTION, bad_key)
    bad_part.parent.mkdir(parents=True, exist_ok=True)
    bad_part.write_text("{ceci n'est pas du JSON", encoding="utf-8")
    monkeypatch.setattr(wk, "get_storage", lambda: storage)
    worker = wk.UndoWorker(Path("/usr/bin/exiftool"), key, lock_folders=False)
    try:
        result = worker.do_work()
    finally:
        worker._cleanup()
    assert result["restored"] == [image] and result["failed"] == 0
    assert bad_part.exists() and bad_part.read_text(encoding="utf-8") == "{ceci n'est pas du JSON"
    header = storage.load(eng.UNDO_COLLECTION, key)
    assert header and header["files"] == [] and header["complete"] is False
    assert bad_key in header["preserved_parts"]
    assert eng.next_undo_batch(storage, eng.UNDO_COLLECTION) is None
    assert storage.load(eng.UNDO_COLLECTION, key) is not None
    assert bad_part.exists()


def test_write_cancel_saves_uncertain_part_with_current_fingerprint(tmp_path):
    class CancelWrite(wk.WriteWorker):
        def read_records(self, paths, *, numeric=False, struct=False):
            return [{"SourceFile": str(paths[0]), "File:FileType": "JPEG",
                     "File:FileTypeExtension": "jpg", "XMP-dc:Title": "ancien"}]

        def write_tags(self, path, tag_args, *, numeric=False, backup=False):
            Path(path).write_bytes(Path(path).read_bytes() + b"mutation")
            raise CancelledError()

    path = tmp_path / "a.jpg"
    path.write_bytes(_jpeg_bytes(b"payload"))
    storage = FakeStorage()
    worker = CancelWrite(Path("/usr/bin/exiftool"), [path],
                         [TagChange("set", "XMP-dc:Title", "nouveau")])
    records: list[dict] = []
    key = "20260105-000000-000012"
    try:
        with pytest.raises(CancelledError):
            worker._one(path, None, 1, key, storage, records, [])
    finally:
        worker._cleanup()
    assert not Path(f"{path}_exiftool_tmp").exists()
    assert records and records[0]["uncertain"] is True
    assert eng.fingerprint_matches(records[0]["post"], eng.file_fingerprint(path))
    saved = storage.load(eng.UNDO_PARTS_COLLECTION, eng.undo_part_key(key, 1))
    assert saved and saved["file"]["uncertain"] is True
    assert eng.fingerprint_matches(saved["file"]["post"], eng.file_fingerprint(path))


# ── P7 : fichiers mal étiquetés, lien physique et copie annulable ────────────
def _jpeg_bytes(payload: bytes = b"\0" * 64) -> bytes:
    return b"\xff\xd8\xff\xe0" + payload


def test_mislabelled_backup_uses_hard_link_and_keeps_exact_original(tmp_path):
    class FakeWorker(wk.ExifToolWorker):
        def _write_once(self, path, tag_args, *, numeric, backup):
            Path(path).write_bytes(b"written")
            return True, ""

        def do_work(self):
            return None

    worker = FakeWorker(Path("/usr/bin/exiftool"))
    try:
        path = tmp_path / "photo.heic"
        content = _jpeg_bytes(b"original payload")
        path.write_bytes(content)
        ok, message = worker._write_mislabelled(path, [], "Error: format", numeric=False, backup=True)
        assert ok and "copie temporaire" in message
        original = Path(f"{path}_original")
        assert path.read_bytes() == b"written"
        assert original.read_bytes() == content
        assert not list(tmp_path.glob(".azimut-tmp-*"))
    finally:
        worker._cleanup()


def test_mislabelled_replace_failure_removes_created_link(tmp_path, monkeypatch):
    class FakeWorker(wk.ExifToolWorker):
        def _write_once(self, path, tag_args, *, numeric, backup):
            Path(path).write_bytes(b"written")
            return True, ""

        def do_work(self):
            return None

    worker = FakeWorker(Path("/usr/bin/exiftool"))
    try:
        path = tmp_path / "photo.heic"
        content = _jpeg_bytes(b"original payload")
        path.write_bytes(content)

        def fail_replace(_src, _dst):
            raise OSError("remplacement impossible")

        monkeypatch.setattr(wk.os, "replace", fail_replace)
        ok, message = worker._write_mislabelled(path, [], "Error: format", numeric=False, backup=True)
        assert not ok and "remplacement" in message
        assert path.read_bytes() == content
        assert not Path(f"{path}_original").exists()
        assert not list(tmp_path.glob(".azimut-tmp-*"))
    finally:
        worker._cleanup()


def test_mislabelled_backup_fallback_cancelled_copy_leaves_no_partial(tmp_path, monkeypatch):
    class CancelBackupWorker(wk.ExifToolWorker):
        def __init__(self):
            super().__init__(Path("/usr/bin/exiftool"))
            self.after_write = False
            self.checks = 0

        def check_cancelled(self):
            if self.after_write:
                self.checks += 1
                if self.checks >= 2:
                    raise CancelledError()

        def _write_once(self, path, tag_args, *, numeric, backup):
            Path(path).write_bytes(b"written")
            self.after_write = True
            return True, ""

        def do_work(self):
            return None

    def fail_link(_src, _dst):
        raise OSError("liens physiques indisponibles")

    monkeypatch.setattr(wk.eng.os, "link", fail_link)
    worker = CancelBackupWorker()
    try:
        path = tmp_path / "video.heic"
        content = _jpeg_bytes(b"\0" * (2 * 1024 * 1024 + 64))
        path.write_bytes(content)
        with pytest.raises(CancelledError):
            worker._write_mislabelled(path, [], "Error: format", numeric=False, backup=True)
        assert path.read_bytes() == content
        assert not Path(f"{path}_original").exists()
        assert not list(tmp_path.glob(".azimut-tmp-*"))
    finally:
        worker._cleanup()


def test_mislabelled_cancelled_copy_leaves_no_temp(tmp_path):
    class CancelWorker(wk.ExifToolWorker):
        def __init__(self):
            super().__init__(Path("/usr/bin/exiftool"))
            self.checks = 0

        def check_cancelled(self):
            self.checks += 1
            if self.checks >= 2:
                raise CancelledError()

        def do_work(self):
            return None

    worker = CancelWorker()
    try:
        path = tmp_path / "video.heic"
        content = _jpeg_bytes(b"\0" * (2 * 1024 * 1024 + 64))
        path.write_bytes(content)
        with pytest.raises(CancelledError):
            worker._write_mislabelled(path, [], "Error: format", numeric=False, backup=False)
        assert path.read_bytes() == content
        assert not list(tmp_path.glob(".azimut-tmp-*"))
    finally:
        worker._cleanup()


def test_mislabelled_existing_regular_backup_is_never_overwritten(tmp_path):
    class FakeWorker(wk.ExifToolWorker):
        def _write_once(self, path, tag_args, *, numeric, backup):
            Path(path).write_bytes(b"written")
            return True, ""

        def do_work(self):
            return None

    worker = FakeWorker(Path("/usr/bin/exiftool"))
    try:
        path = tmp_path / "photo.heic"
        content = _jpeg_bytes(b"original payload")
        path.write_bytes(content)
        original = Path(f"{path}_original")
        original.write_bytes(b"existing backup")
        ok, message = worker._write_mislabelled(path, [], "Error: format", numeric=False, backup=True)
        assert ok and "existante conservée" in message
        assert original.read_bytes() == b"existing backup"
        assert path.read_bytes() == b"written"
    finally:
        worker._cleanup()


# ── Autres constats : index d'instantanés et verrous ─────────────────────────
def test_snapshot_indexes_and_mismatches_match_linear_reference():
    entries = [
        TagEntry("ExifIFD", "CreateDate", "2020:01:01 10:00:00"),
        TagEntry("ExifIFD", "CreateDate", "2020:01:01 11:00:00"),
        TagEntry("XMP-dc", "Title", "T"),
        TagEntry("XMP-dc", "Title", "T2"),
        TagEntry("XMP-mwg-rs", "RegionInfo", "", structured={"Name": "x"}),
        TagEntry("IFD1", "ThumbnailImage", "(Binary data 12 bytes)"),
        TagEntry("ExifIFD", "CreateDate", ""),
    ]
    changes = [
        TagChange("delete", "ExifIFD:CreateDate"),
        TagChange("set", "XMP-dc:Title", "nouveau"),
        TagChange("delete", "XMP-mwg-rs:All"),
        TagChange("delete", "All"),
    ]
    before, unrestorable = eng.snapshot_before(entries, changes)
    assert unrestorable == ["IFD1:ThumbnailImage"]
    assert before["ExifIFD:CreateDate"] == "2020:01:01 10:00:00"
    assert before["XMP-dc:Title"] == "T"
    assert before["XMP-mwg-rs:RegionInfo"] == {"Name": "x"}
    assert eng.restoration_mismatches(before, entries) == []
    assert eng.restoration_mismatches(before, [TagEntry("XMP-dc", "Title", "T2")]) == [
        "ExifIFD:CreateDate", "XMP-dc:Title", "XMP-mwg-rs:RegionInfo"]
    # Un enregistrement identique ne doit pas être dupliqué dans les non restaurables.
    assert len(unrestorable) == len(set(unrestorable))


def test_lock_folders_reports_status_honours_cancel_and_releases_partial_locks(monkeypatch):
    from contextlib import ExitStack

    entered: list[Path] = []
    exited: list[Path] = []
    from contextlib import contextmanager

    @contextmanager
    def fake_lock(folder):
        entered.append(folder)
        try:
            yield
        finally:
            exited.append(folder)

    monkeypatch.setattr(wk, "folder_lock", fake_lock)

    class Dummy:
        def __init__(self):
            self.statuses: list[str] = []
            self.calls = 0

        def check_cancelled(self):
            self.calls += 1
            if self.calls == 2:
                raise CancelledError()

        def emit_status(self, text):
            self.statuses.append(text)

        def tr(self, text):
            return text

    paths = [Path(f"/tmp/d{i}/p.jpg") for i in range(3)]
    dummy = Dummy()
    with pytest.raises(CancelledError):
        with ExitStack() as stack:
            wk._lock_folders(stack, paths, worker=dummy)
    assert len(entered) == 1 and exited == entered
    assert dummy.statuses and "Traitement en cours" in dummy.statuses[0]


def test_write_worker_handles_folder_lock_oserror_and_releases_previous(tmp_path, monkeypatch):
    from contextlib import contextmanager

    locks = iter(["ok", "fail", "ok"])

    @contextmanager
    def flaky_lock(folder):
        state = next(locks)
        if state == "fail":
            raise OSError("verrou illisible")
        yield

    monkeypatch.setattr(wk, "folder_lock", flaky_lock)
    dirs = [tmp_path / "d1", tmp_path / "d2"]
    for d in dirs:
        d.mkdir()
    files = [dirs[0] / "a.jpg", dirs[1] / "b.jpg"]
    for p in files:
        p.write_bytes(b"x")
    worker = wk.WriteWorker(Path("/usr/bin/exiftool"), files,
                            [TagChange("set", "XMP-dc:Title", "x")])
    logs: list[tuple[str, str]] = []
    worker.log.connect(lambda level, text: logs.append((level, text)))
    try:
        res = worker.do_work()
    finally:
        worker._cleanup()
    assert res["written"] == [] and res["key"] is None and worker.error_count == 2
    assert any("verrou illisible" in text for _level, text in logs)


def test_undo_cancel_during_last_lock_keeps_incomplete_batch(tmp_path, monkeypatch):
    from contextlib import contextmanager

    previous = get_storage()
    storage = LocalJsonStorage(tmp_path / "storage")
    set_storage(storage)
    try:
        folder = tmp_path / "dir"
        folder.mkdir()
        image = folder / "a.jpg"
        image.write_bytes(b"x")
        key = "20260105-000000-000013"
        item = {"path": str(image), "index": 1, "before": {"XMP-dc:Title": "A"}}
        storage.save(eng.UNDO_COLLECTION, key, eng.undo_record([], [], complete=False))
        storage.save(eng.UNDO_PARTS_COLLECTION, eng.undo_part_key(key, 1), {"file": item})
        holder: dict = {}

        @contextmanager
        def cancel_lock(_folder):
            holder["worker"].cancel()
            yield

        monkeypatch.setattr(wk, "folder_lock", cancel_lock)
        worker = wk.UndoWorker(Path("/usr/bin/exiftool"), key)
        holder["worker"] = worker
        try:
            with pytest.raises(CancelledError):
                worker.do_work()
        finally:
            worker._cleanup()
        main = storage.load(eng.UNDO_COLLECTION, key)
        assert main and main["complete"] is False and main["files"] == []
        assert storage.load(eng.UNDO_PARTS_COLLECTION, eng.undo_part_key(key, 1)) is not None
        assert worker.result and worker.result["restored"] == [] and worker.result["remaining"] == 1
    finally:
        set_storage(previous)


def test_write_cancel_during_last_lock_creates_no_undo_header(tmp_path, monkeypatch):
    from contextlib import contextmanager

    previous = get_storage()
    storage = LocalJsonStorage(tmp_path / "storage")
    set_storage(storage)
    try:
        folder = tmp_path / "dir"
        folder.mkdir()
        image = folder / "a.jpg"
        image.write_bytes(b"x")
        holder: dict = {}

        @contextmanager
        def cancel_lock(_folder):
            holder["worker"].cancel()
            yield

        monkeypatch.setattr(wk, "folder_lock", cancel_lock)
        worker = wk.WriteWorker(Path("/usr/bin/exiftool"), [image],
                                [TagChange("set", "XMP-dc:Title", "x")])
        holder["worker"] = worker
        try:
            with pytest.raises(CancelledError):
                worker.do_work()
        finally:
            worker._cleanup()
        assert storage.list_keys(eng.UNDO_COLLECTION) == []
        assert worker.result and worker.result["cancelled"] and worker.result["written"] == []
    finally:
        set_storage(previous)


def test_undo_worker_handles_folder_lock_oserror_without_touching_batch(tmp_path, monkeypatch):
    previous = get_storage()
    store = LocalJsonStorage(tmp_path / "storage")
    set_storage(store)
    try:
        key = "20260105-000000-000011"
        item = {"path": str(tmp_path / "a.jpg"), "index": 1, "before": {"XMP-dc:Title": "A"}}
        store.save(eng.UNDO_COLLECTION, key, eng.undo_record([item], []))
        from contextlib import contextmanager

        @contextmanager
        def broken_lock(_folder):
            raise OSError("verrou impossible")
            yield  # pragma: no cover

        monkeypatch.setattr(wk, "folder_lock", broken_lock)
        worker = wk.UndoWorker(Path("/usr/bin/exiftool"), key)
        try:
            res = worker.do_work()
        finally:
            worker._cleanup()
        assert res["restored"] == [] and res["failed"] == 1 and res["remaining"] == 1
        assert store.load(eng.UNDO_COLLECTION, key) is not None
    finally:
        set_storage(previous)
