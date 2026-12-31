"""Non-régressions R6 Takeout : préchargement ciblé, coupures de titres et plan."""
from __future__ import annotations

import json
from pathlib import Path

from azimut.modules.takeout import engine as eng


def _sidecar_json(title: str, *, taken: int = 1600000000) -> str:
    return json.dumps({
        "title": title,
        "photoTakenTime": {"timestamp": str(taken)},
        "geoData": {"latitude": 48.85, "longitude": 2.35, "altitude": 35.0},
    })


def test_analyze_preloads_sidecars_and_keeps_orphan_count(tmp_path, monkeypatch):
    (tmp_path / "a.jpg").write_bytes(b"x")
    (tmp_path / "a.jpg.json").write_text(_sidecar_json("a.jpg"), encoding="utf-8")
    (tmp_path / "orphan.jpg.json").write_text(_sidecar_json("orphan.jpg"), encoding="utf-8")
    loaded: list[Path] = []
    real_load = eng.load_sidecar

    def counting_load(path):
        loaded.append(Path(path))
        return real_load(path)

    monkeypatch.setattr(eng, "load_sidecar", counting_load)
    result = eng.analyze(tmp_path)
    assert len(result.items) == 1 and result.items[0].state == eng.STATE_READY
    assert result.orphan_json == 1
    assert {p.name for p in loaded} == {"a.jpg.json", "orphan.jpg.json"}


def test_analyze_selected_does_not_preload_other_jsons(tmp_path, monkeypatch):
    chosen = tmp_path / "chosen.jpg"
    chosen.write_bytes(b"x")
    (tmp_path / "chosen.jpg.json").write_text(_sidecar_json("chosen.jpg"), encoding="utf-8")
    (tmp_path / "unrelated.jpg").write_bytes(b"x")
    (tmp_path / "unrelated.jpg.json").write_text(_sidecar_json("unrelated.jpg"), encoding="utf-8")
    (tmp_path / "orphan.jpg.json").write_text(_sidecar_json("orphan.jpg"), encoding="utf-8")
    loaded: list[Path] = []
    real_load = eng.load_sidecar

    def counting_load(path):
        loaded.append(Path(path))
        return real_load(path)

    monkeypatch.setattr(eng, "load_sidecar", counting_load)
    result = eng.analyze_selected([chosen])
    assert len(result.items) == 1 and result.items[0].state == eng.STATE_READY
    assert {p.name for p in loaded} == {"chosen.jpg.json"}


def test_dir_index_only_uses_truncated_prefix_lengths_present(tmp_path):
    long_title = "IMG_" + "x" * 80 + "_gallery_export.jpg"
    (tmp_path / long_title).write_bytes(b"x")
    (tmp_path / (long_title[:46] + ".json")).write_text(_sidecar_json(long_title), encoding="utf-8")
    index = eng.DirIndex(tmp_path)
    assert index.find(tmp_path / long_title) is not None
    assert index._title_cuts == (len(long_title[:46]),)
    assert all(cut >= eng._MIN_TRUNCATED_TITLE for cut in index._title_cuts)


def test_build_plan_does_not_rescan_entries_for_each_field(monkeypatch):
    sidecar = eng.Sidecar(path=Path("a.jpg.json"), title="a.jpg",
                          taken=eng._timestamp({"timestamp": "1600000000"}), lat=48.85, lon=2.35, alt=35.0)
    entries = [
        eng.tags.TagEntry("ExifIFD", "CreateDate", "2020:01:01 00:00:00"),
        eng.tags.TagEntry("GPS", "GPSLatitude", "48.85"),
        eng.tags.TagEntry("XMP-dc", "Title", "a.jpg"),
    ]

    def forbidden(*_args, **_kwargs):
        raise AssertionError("_has ne doit plus être appelé en boucle par build_plan")

    monkeypatch.setattr(eng, "_has", forbidden)
    plan = eng.build_plan(Path("a.jpg"), sidecar, entries, eng.Options())
    by_tag = {c.tag: c.value for c in plan.changes}
    assert "DateTimeOriginal" in by_tag and "CreateDate" not in by_tag
    assert "GPSLatitude" not in by_tag and "GPSCoordinates" not in by_tag
    assert plan.mtime is not None
    assert eng.build_plan(Path("a.jpg"), sidecar, entries, eng.Options(overwrite=True)).changes
