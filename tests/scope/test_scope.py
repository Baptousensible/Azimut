"""Azimut Scope : comparaison d'arborescences en lecture seule."""
from __future__ import annotations

import os
import time
import zlib

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path

import pytest

from azimut.modules.scope import engine as eng


def tree(root: Path, spec: dict[str, int]) -> Path:
    """spec : dossier relatif → nombre de fichiers .jpg à créer."""
    root.mkdir(parents=True, exist_ok=True)
    for rel, n in spec.items():
        d = root / rel if rel != "." else root
        d.mkdir(parents=True, exist_ok=True)
        for i in range(n):
            (d / f"f{i}.jpg").write_bytes(b"x")
    return root


def hashed(root: Path, *, file_kinds: list[str] | None = None) -> eng.Structure:
    """Scanne puis calcule les empreintes, comme CompareWorker en audit du contenu."""
    structure = eng.scan_structure(root, file_kinds=file_kinds)
    structure.digests = {}
    for folder, kind, name in eng.iter_files(structure):
        if not eng.content_audited(kind):
            continue                        # les vidéos ne sont plus lues par l'audit
        digest = eng.full_digest(eng.file_path(structure, folder, name))
        assert digest is not None
        eng.record_digest(structure, folder, kind, name, digest)
    return structure


def compare_content(a: Path, b: Path) -> eng.Comparison:
    return eng.compare(hashed(a), hashed(b), compare_content=True)


def visual_hashed(root: Path, *, file_kinds: list[str] | None = None) -> eng.Structure:
    """Scan, empreintes exactes et dHash des images, comme CompareWorker."""
    structure = hashed(root, file_kinds=file_kinds)
    structure.visuals = {}
    for folder, kind, name in eng.iter_files(structure):
        if kind != eng.FILE_KIND_IMAGES:
            continue
        try:
            signature = eng.image_signature(eng.file_path(structure, folder, name))
        except OSError:
            continue
        eng.record_visual(structure, folder, kind, name, signature)
    return structure


def compare_visual(a: Path, b: Path, *, file_kinds: list[str] | None = None) -> eng.Comparison:
    return eng.compare(visual_hashed(a, file_kinds=file_kinds),
                       visual_hashed(b, file_kinds=file_kinds), compare_content=True)


def expand_all_families(panel) -> None:
    """Déplie aussi les familles pour les tests qui lisent tous les fichiers."""
    if panel.tree_mode() == "kinds":
        panel.kind_view.expandAll()
    else:
        panel.view.left_view.expandAll()
        panel.view.right_view.expandAll()


def test_valid_files_rules():
    assert eng.is_valid_file("a.jpg") and eng.is_valid_file("movie.MP4") and eng.is_valid_file("noext")
    for bad in (".hidden.jpg", "notes.txt", "data.JSON", "Thumbs.db", "desktop.ini", ".DS_Store", "sub.srt", "x.py"):
        assert not eng.is_valid_file(bad)


def test_clean_path_variants():
    assert eng.clean_path("  {/a/b c}  ") == "/a/b c"
    assert eng.clean_path('"/a/b"') == "/a/b"
    assert eng.clean_path("file:///home/u/Mes%20Photos") == "/home/u/Mes Photos"
    assert eng.clean_path("/a/b%20c") == "/a/b%20c"          # chemin ordinaire : pas de décodage (AZ-013)
    assert eng.clean_path("file:///a/b%2520c") == "/a/b%20c"


def test_scan_counts_file_families_per_folder(tmp_path):
    root = tree(tmp_path / "m", {".": 1, "a": 1})
    (root / "a" / "clip.mp4").write_bytes(b"x")
    (root / "a" / "sound.mp3").write_bytes(b"x")
    (root / "a" / "notes.txt").write_text("x")
    s = eng.scan_structure(root, file_kinds=[eng.FILE_KIND_ALL])
    assert s.kinds["."] == {eng.FILE_KIND_IMAGES: 1}
    assert s.kinds["a"] == {eng.FILE_KIND_IMAGES: 1, eng.FILE_KIND_VIDEOS: 1,
                            eng.FILE_KIND_AUDIO: 1, eng.FILE_KIND_DOCUMENTS: 1}
    assert sum(s.kinds["a"].values()) == s.counts["a"]


def test_kind_rows_expose_the_types_concerned_by_a_difference():
    a = eng.Structure(Path("/mere"), counts={".": 3, "x": 2},
                      kinds={".": {eng.FILE_KIND_IMAGES: 1, eng.FILE_KIND_VIDEOS: 2},
                             "x": {eng.FILE_KIND_IMAGES: 2}})
    b = eng.Structure(Path("/fille"), counts={".": 4, "x": 1},
                      kinds={".": {eng.FILE_KIND_IMAGES: 3, eng.FILE_KIND_VIDEOS: 1},
                             "x": {eng.FILE_KIND_IMAGES: 1}})
    cmp = eng.compare(a, b)
    assert [(r.kind, r.count_a, r.count_b, r.state) for r in eng.kind_rows(cmp, ".")] == [
        (eng.FILE_KIND_IMAGES, 1, 3, eng.STATE_DIFF),
        (eng.FILE_KIND_VIDEOS, 2, 1, eng.STATE_DIFF)]
    assert [r.kind for r in eng.kind_rows(cmp, ".", only_differences=True)] == [
        eng.FILE_KIND_IMAGES, eng.FILE_KIND_VIDEOS]

    # Même effectif total, mais répartition différente : le filtre « différences »
    # doit conserver le dossier, sinon la vue par type masquerait l'écart.
    same_total = eng.compare(
        eng.Structure(Path("/a"), counts={".": 0, "x": 1},
                      kinds={"x": {eng.FILE_KIND_IMAGES: 1}}),
        eng.Structure(Path("/b"), counts={".": 0, "x": 1},
                      kinds={"x": {eng.FILE_KIND_VIDEOS: 1}}))
    assert eng.row_has_differences(same_total, same_total.rows[1])
    assert not same_total.identical and same_total.differences() == [same_total.rows[1]]
    assert [r.folder for r in eng.tree_rows(same_total, only_differences=True)] == [".", "x"]


def test_scan_counts_and_ignores(tmp_path):
    root = tree(tmp_path / "m", {".": 1, "a": 2, "a/deep": 3})
    (root / "a" / "notes.txt").write_text("x")
    (root / ".cache").mkdir()
    (root / ".cache" / "z.jpg").write_bytes(b"x")                   # dossier caché : ignoré
    s = eng.scan_structure(root)
    assert s.counts == {".": 1, "a": 2, "a/deep": 3} and s.folders == 2 and s.files == 6
    assert s.file_names["."][eng.FILE_KIND_IMAGES] == ("f0.jpg",)
    with pytest.raises(ValueError, match="introuvable"):
        eng.scan_structure(tmp_path / "nope")
    f = tmp_path / "file.jpg"
    f.write_bytes(b"x")
    with pytest.raises(ValueError, match="pas un dossier"):
        eng.scan_structure(f)


def test_scan_keeps_file_names_and_same_count_is_still_a_difference(tmp_path):
    """À effectif égal, l'audit du contenu voit les contenus absents ; le mode par défaut non."""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "same.jpg").write_bytes(b"same")
    (b / "same.jpg").write_bytes(b"same")
    (a / "only_a.jpg").write_bytes(b"seulement mere")
    (b / "only_b.jpg").write_bytes(b"seulement fille")

    s_a, s_b = eng.scan_structure(a), eng.scan_structure(b)
    assert s_a.file_names["."][eng.FILE_KIND_IMAGES] == ("only_a.jpg", "same.jpg")
    assert s_b.file_names["."][eng.FILE_KIND_IMAGES] == ("only_b.jpg", "same.jpg")
    count_cmp = eng.compare(s_a, s_b)
    assert count_cmp.identical                      # même effectif : le contenu n'est pas lu

    cmp = compare_content(a, b)
    assert cmp.compare_content
    assert cmp.rows[0].count_a == cmp.rows[0].count_b == 2
    assert eng.row_state(cmp, cmp.rows[0]) == eng.STATE_DIFF
    assert eng.row_has_differences(cmp, cmp.rows[0])

    kinds = eng.kind_rows(cmp, ".")
    assert [(row.kind, row.state) for row in kinds] == [(eng.FILE_KIND_IMAGES, eng.STATE_DIFF)]
    assert [(row.name, row.state) for row in eng.file_rows(cmp, ".", eng.FILE_KIND_IMAGES)] == [
        ("only_a.jpg", eng.STATE_ONLY_A),
        ("only_b.jpg", eng.STATE_ONLY_B),
        ("same.jpg", eng.STATE_EQUAL),
    ]
    assert eng.file_differences(cmp) == 2
    assert [row.folder for row in eng.tree_rows(cmp, only_differences=True)] == ["."]


def test_content_audit_matches_renamed_files(tmp_path):
    """Deux fichiers identiques aux noms différents forment une ligne neutre, pas un écart."""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "ancien.jpg").write_bytes(b"la meme photo")
    (b / "nouveau.jpg").write_bytes(b"la meme photo")

    cmp = compare_content(a, b)
    assert cmp.identical and cmp.compare_content
    assert eng.file_differences(cmp) == 0
    rows = eng.file_rows(cmp, ".", eng.FILE_KIND_IMAGES)
    assert len(rows) == 1
    row = rows[0]
    assert row.name == "ancien.jpg → nouveau.jpg"
    assert row.name_a == "ancien.jpg" and row.name_b == "nouveau.jpg"
    assert row.state == eng.STATE_EQUAL and row.renamed
    assert (row.count_a, row.count_b) == (1, 1)
    assert eng.kind_rows(cmp, ".")[0].state == eng.STATE_EQUAL


def test_content_audit_flags_modified_same_name(tmp_path):
    """Un même nom dont le contenu change est une différence, comptée une fois."""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "photo.jpg").write_bytes(b"version mere")
    (b / "photo.jpg").write_bytes(b"version fille")

    cmp = compare_content(a, b)
    assert not cmp.identical and eng.row_state(cmp, cmp.rows[0]) == eng.STATE_DIFF
    assert eng.file_differences(cmp) == 1
    row = eng.file_rows(cmp, ".", eng.FILE_KIND_IMAGES)[0]
    assert row.name == "photo.jpg" and row.state == eng.STATE_DIFF
    assert not row.renamed and not row.same_content


def test_content_audit_flags_a_misnamed_non_image_as_different(tmp_path):
    """Sans image décodable, le dHash ne s'applique pas : l'empreinte exacte tranche."""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    raw = b"contenu source" * 32
    (a / "photo.jpg").write_bytes(raw)
    (b / "photo.jpg").write_bytes(zlib.compress(raw))

    cmp = compare_visual(a, b)
    assert not cmp.identical and eng.file_differences(cmp) == 1
    row = eng.file_rows(cmp, ".", eng.FILE_KIND_IMAGES)[0]
    assert row.state == eng.STATE_DIFF
    assert not row.same_content and not row.renamed and not row.visual


def _avif_image():
    """Pillow avec le plugin AVIF initialisé, ou test ignoré.

    ``Image.SAVE`` n'est rempli qu'après ``Image.init()`` : sans cet appel,
    les tests AVIF étaient ignorés selon l'ordre d'exécution des tests.
    """
    Image = pytest.importorskip("PIL.Image")
    Image.init()
    if "AVIF" not in Image.SAVE:
        pytest.skip("écriture AVIF indisponible")
    return Image


def _test_photo(path: Path, *, horizontal: bool = True) -> None:
    """Petite image structurée, encodée dans le format déduit du suffixe."""
    from PIL import Image, ImageDraw

    Image.init()
    im = Image.new("RGB", (320, 180), (245, 242, 235))
    draw = ImageDraw.Draw(im)
    for y in range(180):
        draw.line([(0, y), (320, y)], fill=(30 + y // 3, 90 + y // 4, 170 - y // 4))
    for x in range(0, 320, 40):
        top = 30 + (x // 8) % 70
        draw.rectangle([x, top, x + 26, top + (90 if horizontal else 120)],
                       fill=(240, 120, (x * 3) % 255), outline=(20, 20, 20), width=2)
    draw.ellipse([220, 35, 300, 115], fill=(250, 220, 30), outline=(0, 0, 0), width=3)
    if path.suffix.lower() == ".avif":
        im.save(path, format="AVIF", quality=75)
    elif path.suffix.lower() == ".webp":
        im.save(path, format="WEBP", quality=90)
    else:
        im.save(path, format="JPEG", quality=92)


def test_image_conversion_is_matched_by_visual_hash(tmp_path):
    """Un JPEG et son AVIF, noms différents, ne sont pas un écart de contenu."""
    _avif_image()
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    _test_photo(a / "20150102_053554.jpg")
    _test_photo(b / "IMG_2015-01-02_12-35-54.avif")
    (a / "20150102_053554.jpg.supplemental-metadata.json").write_text("{}", encoding="utf-8")

    cmp = compare_visual(a, b)
    assert cmp.identical and eng.file_differences(cmp) == 0
    rows = eng.file_rows(cmp, ".", eng.FILE_KIND_IMAGES)
    assert len(rows) == 1
    row = rows[0]
    assert row.visual and row.renamed and row.state == eng.STATE_EQUAL
    assert (row.name_a, row.name_b) == ("20150102_053554.jpg", "IMG_2015-01-02_12-35-54.avif")


def _visual_structure(root: str, names: tuple[str, ...], signatures: dict[str, eng.ImageSignature]) -> eng.Structure:
    """Structure minimale avec des signatures visuelles choisies, sans décoder d'image."""
    return eng.Structure(
        Path(root), files=len(names),
        counts={".": len(names)},
        kinds={".": {eng.FILE_KIND_IMAGES: len(names)}},
        file_names={".": {eng.FILE_KIND_IMAGES: names}},
        digests={".": {eng.FILE_KIND_IMAGES: {name: f"digest:{name}" for name in names}}},
        visuals={".": {eng.FILE_KIND_IMAGES: {name: signatures[name] for name in names}}},
    )


def test_visual_pairing_uses_a_global_assignment():
    """A1 ne prend pas B1 dont A2 a besoin : la permutation A1–B2 / A2–B1 gagne.

    C'est le cas qui distingue un appariement global d'un glouton par image A.
    """
    base = 0x123456789ABCDEF0
    a1 = eng.ImageSignature(base, 1000, 1000)
    a2 = eng.ImageSignature(base ^ 0b1 ^ 0b110, 1000, 1000)
    b1 = eng.ImageSignature(base ^ 0b1, 1000, 1000)
    b2 = eng.ImageSignature(base ^ 0b1000, 1000, 1000)
    assert eng.visual_similar(a1, b1) and eng.visual_similar(a1, b2)
    assert eng.visual_similar(a2, b1) and not eng.visual_similar(a2, b2)

    cmp = eng.compare(
        _visual_structure("/mere", ("A1.jpg", "A2.jpg"), {"A1.jpg": a1, "A2.jpg": a2}),
        _visual_structure("/fille", ("B1.jpg", "B2.jpg"), {"B1.jpg": b1, "B2.jpg": b2}),
        compare_content=True)
    rows = eng.file_rows(cmp, ".", eng.FILE_KIND_IMAGES)
    assert cmp.identical and eng.file_differences(cmp) == 0
    assert {(row.name_a, row.name_b) for row in rows} == {("A1.jpg", "B2.jpg"), ("A2.jpg", "B1.jpg")}
    assert all(row.visual and row.state == eng.STATE_EQUAL for row in rows)


def test_visual_similarity_has_a_strict_boundary():
    """La tolérance est bien de 3 bits : 3 passe, 4 non ; le rapport d'aspect compte."""
    base = eng.ImageSignature(0x123456789ABCDEF0, 1000, 1000)
    assert eng.visual_similar(base, eng.ImageSignature(base.dhash ^ 0b111, 1000, 1000))
    assert not eng.visual_similar(base, eng.ImageSignature(base.dhash ^ 0b1111, 1000, 1000))
    assert not eng.visual_similar(base, eng.ImageSignature(base.dhash, 1120, 1000))
    assert not eng.visual_similar(eng.ImageSignature(0, 1000, 1000),
                                  eng.ImageSignature(0, 1000, 1000))
    assert not eng.visual_similar(eng.ImageSignature((1 << 64) - 1, 1000, 1000),
                                  eng.ImageSignature((1 << 64) - 1, 1000, 1000))


def test_json_sidecar_remains_a_document_difference(tmp_path):
    """Avec « Tous les types », le JSON Takeout reste un document, pas une différence d'image.

    C'est le comportement réel de l'interface quand toutes les familles sont cochées :
    l'image est reconnue, le sidecar absent est signalé séparément. Décocher « Documents
    et code » ne compare que les médias.
    """
    _avif_image()
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    _test_photo(a / "20150102_053554.jpg")
    _test_photo(b / "IMG_2015-01-02_12-35-54.avif")
    (a / "20150102_053554.jpg.supplemental-metadata.json").write_text("{}", encoding="utf-8")

    cmp = compare_visual(a, b, file_kinds=[eng.FILE_KIND_ALL])
    images = eng.file_rows(cmp, ".", eng.FILE_KIND_IMAGES)
    assert len(images) == 1 and images[0].visual and images[0].state == eng.STATE_EQUAL
    documents = eng.file_rows(cmp, ".", eng.FILE_KIND_DOCUMENTS)
    assert [row.state for row in documents] == [eng.STATE_ONLY_A]
    assert not cmp.identical and eng.file_differences(cmp) == 1


def test_visually_different_images_are_not_matched(tmp_path):
    """Deux photos différentes, même dimensions, restent deux écarts distincts."""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    _test_photo(a / "gauche.jpg", horizontal=True)
    _test_photo(b / "droite.jpg", horizontal=False)

    cmp = compare_visual(a, b)
    assert not cmp.identical and eng.file_differences(cmp) == 2
    rows = eng.file_rows(cmp, ".", eng.FILE_KIND_IMAGES)
    assert not any(row.visual for row in rows)
    assert {row.state for row in rows} == {eng.STATE_ONLY_A, eng.STATE_ONLY_B}


def test_content_audit_prefers_content_over_paths(tmp_path):
    """Un ancien contenu retrouvé sous un autre nom n'est pas un écart supplémentaire."""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "photo.jpg").write_bytes(b"X")
    (b / "photo.jpg").write_bytes(b"Y")
    (b / "ancien.jpg").write_bytes(b"X")

    cmp = compare_content(a, b)
    assert not cmp.identical
    assert eng.file_differences(cmp) == 1                 # seul Y est nouveau
    rows = eng.file_rows(cmp, ".", eng.FILE_KIND_IMAGES)
    renamed = next(row for row in rows if row.renamed)
    assert (renamed.name_a, renamed.name_b) == ("photo.jpg", "ancien.jpg")
    assert renamed.state == eng.STATE_EQUAL
    assert [row.state for row in rows if not row.renamed] == [eng.STATE_ONLY_B]


def test_content_audit_treats_a_swap_as_no_difference(tmp_path):
    """Deux contenus échangés restent présents des deux côtés : aucun écart."""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "a.jpg").write_bytes(b"X")
    (a / "b.jpg").write_bytes(b"Y")
    (b / "a.jpg").write_bytes(b"Y")
    (b / "b.jpg").write_bytes(b"X")

    cmp = compare_content(a, b)
    assert cmp.identical and eng.file_differences(cmp) == 0
    rows = eng.file_rows(cmp, ".", eng.FILE_KIND_IMAGES)
    assert len(rows) == 2 and all(row.renamed for row in rows)


def test_content_audit_pairs_duplicate_contents(tmp_path):
    """Des doublons identiques sous des noms différents ne créent aucun écart."""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    for name in ("one.jpg", "two.jpg"):
        (a / name).write_bytes(b"X")
    for name in ("three.jpg", "four.jpg"):
        (b / name).write_bytes(b"X")

    cmp = compare_content(a, b)
    assert cmp.identical and eng.file_differences(cmp) == 0
    rows = eng.file_rows(cmp, ".", eng.FILE_KIND_IMAGES)
    assert len(rows) == 2 and all(row.renamed for row in rows)


def test_content_audit_counts_an_extra_duplicate_once(tmp_path):
    """Une copie supplémentaire du même contenu reste un fichier à traiter."""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    for name in ("one.jpg", "two.jpg"):
        (a / name).write_bytes(b"X")
    (b / "three.jpg").write_bytes(b"X")

    cmp = compare_content(a, b)
    assert not cmp.identical and eng.file_differences(cmp) == 1
    rows = eng.file_rows(cmp, ".", eng.FILE_KIND_IMAGES)
    assert sorted(row.state for row in rows) == sorted([eng.STATE_EQUAL, eng.STATE_ONLY_A])


def test_content_audit_requires_digests(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    with pytest.raises(ValueError, match="Empreintes absentes"):
        eng.compare(eng.scan_structure(a), eng.scan_structure(b), compare_content=True)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="tube nommé POSIX")
def test_full_digest_refuses_a_named_pipe(tmp_path):
    """Un tube nommé ne doit pas figer l'audit : il est refusé avant toute lecture."""
    fifo = tmp_path / "photo.jpg"
    os.mkfifo(fifo)
    with pytest.raises(OSError):
        eng.full_digest(fifo)


def test_file_rows_filter_only_missing_files(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "same.jpg").write_bytes(b"same")
    (b / "same.jpg").write_bytes(b"same")
    (a / "missing.jpg").write_bytes(b"uniquement mere")
    cmp = compare_content(a, b)
    assert [row.name for row in eng.file_rows(cmp, ".", eng.FILE_KIND_IMAGES, only_differences=True)] == [
        "missing.jpg"]


def test_file_rows_list_names_without_content_audit(tmp_path):
    """Sans audit, les noms restent listés mais aucun écart de contenu n'est compté."""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    for name in ("same.jpg", "only_a.jpg"):
        (a / name).write_bytes(b"x")
    for name in ("same.jpg", "only_b.jpg"):
        (b / name).write_bytes(b"x")
    cmp = eng.compare(eng.scan_structure(a), eng.scan_structure(b))
    assert not cmp.compare_content
    assert [(row.name, row.state) for row in eng.file_rows(cmp, ".", eng.FILE_KIND_IMAGES)] == [
        ("only_a.jpg", eng.STATE_ONLY_A),
        ("only_b.jpg", eng.STATE_ONLY_B),
        ("same.jpg", eng.STATE_EQUAL),
    ]
    assert eng.file_differences(cmp) == 0
    assert cmp.identical                       # même effectif : le contenu n'est pas lu
    # Le filtre « différences » ne masque rien : sans audit, aucun contenu n'est un écart.
    assert [row.name for row in eng.file_rows(cmp, ".", eng.FILE_KIND_IMAGES,
                                              only_differences=True)] == [
        "only_a.jpg", "only_b.jpg", "same.jpg"]


def test_same_file_name_is_equal_without_reading_content(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "photo.jpg").write_bytes(b"version mere")
    (b / "photo.jpg").write_bytes(b"version fille, toute autre")
    cmp = eng.compare(eng.scan_structure(a), eng.scan_structure(b))
    assert cmp.identical
    assert cmp.rows[0].state == eng.STATE_EQUAL
    assert eng.file_differences(cmp) == 0


def test_files_of_an_absent_folder_are_reported(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    (a / "sub").mkdir(parents=True)
    b.mkdir()
    (a / "sub" / "photo.jpg").write_bytes(b"x")
    cmp = compare_content(a, b)
    sub = next(row for row in cmp.rows if row.folder == "sub")
    assert sub.state == eng.STATE_ONLY_A
    assert [(row.name, row.state) for row in eng.file_rows(cmp, "sub", eng.FILE_KIND_IMAGES)] == [
        ("photo.jpg", eng.STATE_ONLY_A)]
    assert eng.file_differences(cmp) == 1


def test_video_content_is_never_audited(tmp_path):
    """Les vidéos restent comparées par nom : aucun octet n'est lu, aucun écart de contenu."""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "clip.mp4").write_bytes(b"version mere")
    (b / "clip.mp4").write_bytes(b"version fille")
    (a / "renamed.mp4").write_bytes(b"x")
    (b / "converti.webm").write_bytes(b"x")

    cmp = compare_content(a, b)
    assert cmp.compare_content and cmp.identical
    assert cmp.a.digests == {} and cmp.b.digests == {}
    assert eng.file_differences(cmp) == 0
    assert eng.content_summary(cmp) == eng.ContentSummary(0, 0)
    rows = eng.file_rows(cmp, ".", eng.FILE_KIND_VIDEOS)
    assert [(row.name, row.content, row.state) for row in rows] == [
        ("clip.mp4", False, eng.STATE_EQUAL),
        ("converti.webm", False, eng.STATE_ONLY_B),
        ("renamed.mp4", False, eng.STATE_ONLY_A),
    ]
    kinds = eng.kind_rows(cmp, ".")
    assert [(row.kind, row.content, row.state) for row in kinds] == [
        (eng.FILE_KIND_VIDEOS, False, eng.STATE_EQUAL)]


def test_worker_does_not_read_videos_for_the_content_audit(tmp_path, qapp):
    """L'audit ignore les vidéos : elles ne sont ni empreintées ni analysées."""
    from azimut.modules.scope.workers import CompareWorker

    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "clip.mp4").write_bytes(b"mere")
    (b / "clip.mp4").write_bytes(b"fille")
    (a / "same.jpg").write_bytes(b"image")
    (b / "same.jpg").write_bytes(b"image")
    worker = CompareWorker(a, b, compare_content=True)
    steps: list[list[tuple[str, str, int]]] = []
    worker.steps_planned.connect(steps.append)
    result = run_worker(worker)
    assert "err" not in result, result.get("err")
    cmp = result["r"]

    assert cmp.identical and eng.file_differences(cmp) == 0
    assert set(cmp.a.digests["."]) == {eng.FILE_KIND_IMAGES}
    assert set(cmp.b.digests["."]) == {eng.FILE_KIND_IMAGES}
    video = eng.file_rows(cmp, ".", eng.FILE_KIND_VIDEOS)[0]
    assert not video.content and video.state == eng.STATE_EQUAL
    assert steps[0] == [("hash", "Empreintes (fichiers, rapide)", 2),
                        ("visual", "Analyse visuelle (images, plus lente)", 2)]
    assert steps[-1] == [("hash", "Empreintes (fichiers, rapide)", 2)]
    assert "hors vidéos" in worker.summary


def test_video_rows_stay_neutral_in_content_audit(qapp, tmp_path):
    """Même avec « Vérifier le contenu », une vidéo ne porte aucun écart de contenu."""
    from azimut.modules.scope.treeview import AUDITED_ROLE, KIND_ROLE, ComparisonTree

    root_a, root_b = tmp_path / "a", tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    (root_a / "clip.mp4").write_bytes(b"mere")
    (root_b / "clip.mp4").write_bytes(b"fille")
    cmp = compare_content(root_a, root_b)
    tree = ComparisonTree()
    try:
        tree.set_comparison(cmp)
        expand_all_families(tree)
        model = tree.kind_view.model()
        root = tree.kind_view.folder_index(".")
        videos = next(model.index(row, 0, root) for row in range(model.rowCount(root))
                      if model.index(row, 0, root).data(KIND_ROLE) == eng.FILE_KIND_VIDEOS)
        files = [model.index(row, 0, videos) for row in range(model.rowCount(videos))]
        assert [index.data() for index in files] == ["clip.mp4"]
        assert all(index.data(AUDITED_ROLE) is False for index in files)
        tip = model.itemFromIndex(files[0]).toolTip()
        assert "Double-cliquez" in tip and "non vérifié" in tip
        # L'interface ne prétend plus que les contenus sont identiques : seuls les
        # fichiers vérifiés le sont, et les vidéos sont explicitement exclues.
        assert tree.gap.text() == "Écart : 0 — aucun écart vérifié (vidéos non comparées)"
        assert tree.chip_equal.text() == "1 contenu vérifié identique"
        assert "Les vidéos ne sont pas comparées" in tree.chip_equal.toolTip()
        assert "Les vidéos ne sont pas comparées" in tree.chip_diff.toolTip()
        report = eng.report_text(cmp, only_differences=True)
        assert "non comparées" in report
    finally:
        tree.close()


def test_reports_say_videos_are_not_compared():
    """Aucun export ne doit laisser croire que le contenu vidéo a été vérifié."""
    a = eng.Structure(Path("/mere"), files=1, kinds={".": {eng.FILE_KIND_VIDEOS: 1}})
    b = eng.Structure(Path("/fille"), files=1, kinds={".": {eng.FILE_KIND_VIDEOS: 1}})
    cmp = eng.Comparison(a, b, [eng.Row(".", 1, 1)], compare_content=True)
    assert "non comparées" in eng.report_text(cmp)
    assert "non comparées" in eng.report_text(cmp, only_differences=True)
    html = eng.report_html(cmp)
    csv_data = eng.report_csv(cmp)
    assert "Vidéos non comparées" in html
    assert "Vidéos non comparées" in csv_data
    assert "Identique (vidéos non comparées)" in html
    assert "Identique (vidéos non comparées)" in csv_data


def test_report_csv_neutralizes_a_formula_in_a_folder_name():
    """Un dossier nommé « =… » ne doit pas devenir une formule dans le CSV exporté (CWE-1236)."""
    import csv
    import io

    bad = '=HYPERLINK("http://example.invalid","x")'
    cmp = eng.Comparison(eng.Structure(Path("/mere")), eng.Structure(Path("/fille")),
                         [eng.Row(bad, 1, 2)])
    rows = list(csv.reader(io.StringIO(eng.report_csv(cmp)), delimiter=";"))
    assert rows[1][0] == "'" + bad


def test_video_notes_require_the_content_audit(qapp, tmp_path):
    """Sans audit, aucune infobulle ne doit parler de vidéos non comparées."""
    from azimut.modules.scope.treeview import ComparisonTree

    root_a, root_b = tmp_path / "a", tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    (root_a / "clip.mp4").write_bytes(b"mere")
    (root_b / "clip.mp4").write_bytes(b"fille")
    tree = ComparisonTree()
    try:
        tree.set_comparison(eng.compare(eng.scan_structure(root_a), eng.scan_structure(root_b)))
        assert "vidéos" not in tree.chip_equal.toolTip().lower()
        assert "vidéos" not in tree.chip_diff.toolTip().lower()
    finally:
        tree.close()


def test_double_click_opens_the_file_of_the_clicked_side(qapp, tmp_path, monkeypatch):
    """Double-clic : la mère ouvre sa copie, la fille la sienne ; jamais un exécutable."""
    from PySide6.QtCore import QModelIndex

    from azimut.modules.scope.treeview import FILE_PATH_ROLE, FILE_ROLE, KIND_ROLE, ComparisonTree

    root_a, root_b = tmp_path / "a", tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    (root_a / "clip.mp4").write_bytes(b"mere")
    (root_b / "clip.mp4").write_bytes(b"fille")
    (root_a / "tool.exe").write_bytes(b"binaire")
    opened: list[str] = []

    class Desktop:
        @staticmethod
        def openUrl(url) -> bool:
            opened.append(url.toLocalFile())
            return True

    monkeypatch.setattr("azimut.modules.scope.treeview.QDesktopServices", Desktop)
    tree = ComparisonTree()
    try:
        tree.set_comparison(eng.compare(eng.scan_structure(root_a), eng.scan_structure(root_b)))
        tree.set_tree_mode("folders")
        expand_all_families(tree)

        def first_file(view, name):
            model = view.model()

            def walk(parent):
                for row in range(model.rowCount(parent)):
                    index = model.index(row, 0, parent)
                    if (index.data(FILE_ROLE) and index.data() == name
                            and index.data(FILE_PATH_ROLE)):
                        return index
                    if view.isExpanded(index):
                        found = walk(index)
                        if found is not None:
                            return found
                return None

            return walk(QModelIndex())

        assert tree.view.left_view._activate_file(first_file(tree.view.left_view, "clip.mp4"))
        assert tree.view.right_view._activate_file(first_file(tree.view.right_view, "clip.mp4"))
        assert [Path(path) for path in opened] == [root_a / "clip.mp4", root_b / "clip.mp4"]

        # Un exécutable n'est jamais lancé : son dossier s'ouvre à la place (AZ-006).
        assert tree.view.left_view._activate_file(first_file(tree.view.left_view, "tool.exe"))
        assert Path(opened[-1]) == root_a
        # Un dossier n'est pas un fichier : le double-clic garde son rôle de dépliage.
        assert not tree.view.left_view._activate_file(tree.view.left_view.folder_index("."))
        assert len(opened) == 3

        # Vue mélangée : la copie de la mère est celle qui s'ouvre pour une ligne appariée.
        tree.set_tree_mode("kinds")
        expand_all_families(tree)
        model = tree.kind_view.model()
        root = tree.kind_view.folder_index(".")
        videos = next(model.index(row, 0, root) for row in range(model.rowCount(root))
                      if model.index(row, 0, root).data(KIND_ROLE) == eng.FILE_KIND_VIDEOS)
        assert tree.kind_view._activate_file(model.index(0, 0, videos))
        assert Path(opened[-1]) == root_a / "clip.mp4"
    finally:
        tree.close()


def test_real_double_click_opens_and_reports_failure(qapp, tmp_path, monkeypatch):
    """Le vrai gestionnaire de double-clic ouvre le fichier et signale un échec."""
    from PySide6.QtCore import QModelIndex, Qt
    from PySide6.QtTest import QTest

    from azimut.modules.scope.treeview import FILE_PATH_ROLE, FILE_ROLE, KIND_ROLE, ComparisonTree

    root_a, root_b = tmp_path / "a", tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    (root_a / "clip.mp4").write_bytes(b"mere")
    (root_b / "clip.mp4").write_bytes(b"fille")
    attempts: list[str] = []

    class Desktop:
        @staticmethod
        def openUrl(url) -> bool:
            attempts.append(url.toLocalFile())
            return False                    # simule l'absence d'application associée

    monkeypatch.setattr("azimut.modules.scope.treeview.QDesktopServices", Desktop)
    tree = ComparisonTree()
    failed: list[str] = []
    tree.file_open_failed.connect(failed.append)
    try:
        tree.resize(1000, 700)
        tree.show()
        qapp.processEvents()
        tree.set_comparison(eng.compare(eng.scan_structure(root_a), eng.scan_structure(root_b)))
        tree.set_tree_mode("folders")
        expand_all_families(tree)
        qapp.processEvents()
        view = tree.view.left_view
        model = view.model()

        def walk(parent):
            for row in range(model.rowCount(parent)):
                index = model.index(row, 0, parent)
                if (index.data(FILE_ROLE) and index.data() == "clip.mp4"
                        and index.data(FILE_PATH_ROLE)):
                    return index
                if view.isExpanded(index):
                    found = walk(index)
                    if found is not None:
                        return found
            return None

        index = walk(QModelIndex())
        assert index is not None
        rect = view.visualRect(index)
        assert rect.isValid() and not rect.isEmpty()
        view.setFocus()
        qapp.processEvents()
        QTest.mouseDClick(view.viewport(), Qt.MouseButton.LeftButton, pos=rect.center())
        qapp.processEvents()
        assert [Path(path) for path in attempts] == [root_a / "clip.mp4"]
        assert [Path(path) for path in failed] == [root_a / "clip.mp4"]

        # Vue mélangée : le même gestionnaire doit ouvrir la copie de la mère.
        tree.set_tree_mode("kinds")
        expand_all_families(tree)
        qapp.processEvents()
        view = tree.kind_view
        model = view.model()
        root = view.folder_index(".")
        videos = next(model.index(row, 0, root) for row in range(model.rowCount(root))
                      if model.index(row, 0, root).data(KIND_ROLE) == eng.FILE_KIND_VIDEOS)
        rect = view.visualRect(model.index(0, 0, videos))
        assert rect.isValid() and not rect.isEmpty()
        view.setFocus()
        qapp.processEvents()
        QTest.mouseDClick(view.viewport(), Qt.MouseButton.LeftButton, pos=rect.center())
        qapp.processEvents()
        assert Path(attempts[-1]) == root_a / "clip.mp4"
    finally:
        tree.close()


def test_compare_states_and_deltas(tmp_path):
    a = eng.scan_structure(tree(tmp_path / "m", {".": 1, "same": 2, "diff": 3, "only_a": 1}))
    b = eng.scan_structure(tree(tmp_path / "f", {".": 1, "same": 2, "diff": 1, "only_b": 4}))
    cmp = eng.compare(a, b)
    states = {r.folder: r.state for r in cmp.rows}
    assert states == {".": eng.STATE_EQUAL, "same": eng.STATE_EQUAL, "diff": eng.STATE_DIFF,
                      "only_a": eng.STATE_ONLY_A, "only_b": eng.STATE_ONLY_B}
    rows = {r.folder: r for r in cmp.rows}
    assert rows["diff"].delta == -2 and rows["only_b"].delta == 4 and rows["only_a"].delta == -1
    assert not cmp.identical and len(cmp.differences()) == 3


def test_identical_trees_and_report(tmp_path):
    spec = {".": 1, "x": 2, "x/y": 1}
    cmp = eng.compare(eng.scan_structure(tree(tmp_path / "m", spec)), eng.scan_structure(tree(tmp_path / "f", spec)))
    assert cmp.identical and cmp.differences() == []
    assert "ÉCART  →  +0 sous-dossiers  |  +0 fichiers" in eng.report_text(cmp)
    assert "Aucune différence" in eng.report_text(cmp, only_differences=True)
    text = eng.report_text(cmp)
    assert "└── x (2 fich.)" in text and "  └── y (1 fich.)" in text


def test_report_flags_absent_folders(tmp_path):
    a = eng.scan_structure(tree(tmp_path / "m", {"only_a": 1}))
    b = eng.scan_structure(tree(tmp_path / "f", {"only_b": 1}))
    text = eng.report_text(eng.compare(a, b), only_differences=True)
    assert "⚠  ABSENT  └── only_a" in text and "⚠  ABSENT  └── only_b" in text


def test_scan_never_modifies_anything(tmp_path):
    root = tree(tmp_path / "m", {"a": 2})
    before = sorted((p.name, p.stat().st_mtime_ns) for p in root.rglob("*"))
    eng.scan_structure(root)
    assert before == sorted((p.name, p.stat().st_mtime_ns) for p in root.rglob("*"))


def run_worker(worker):
    """Exécute un worker sans quitter la QApplication partagée par les tests."""
    from PySide6.QtCore import QEventLoop

    loop = QEventLoop()
    out = {}
    worker.completed.connect(lambda r: (out.setdefault("r", r), loop.quit()))
    worker.failed.connect(lambda m: (out.setdefault("err", m), loop.quit()))
    worker.start()
    loop.exec()
    worker.wait()
    return out


def test_worker_and_window(tmp_path, qapp, monkeypatch):
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from azimut.modules.scope import MODULE
    from azimut.modules.scope.window import ScopeWindow
    from azimut.modules.scope.workers import CompareWorker
    from azimut.ui.widgets import PathDropZone
    m = tree(tmp_path / "m", {"a": 2, "b": 1})
    f = tree(tmp_path / "f", {"a": 2, "b": 3})
    out = run_worker(CompareWorker(m, f))
    assert isinstance(out["r"], eng.Comparison) and len(out["r"].differences()) == 1
    assert "err" in run_worker(CompareWorker(tmp_path / "nope", f))

    renamed_a, renamed_b = tmp_path / "renamed_a", tmp_path / "renamed_b"
    renamed_a.mkdir()
    renamed_b.mkdir()
    (renamed_a / "ancien.jpg").write_bytes(b"photo")
    (renamed_b / "nouveau.jpg").write_bytes(b"photo")
    content = run_worker(CompareWorker(renamed_a, renamed_b, compare_content=True))["r"]
    assert content.compare_content and content.identical
    assert eng.file_differences(content) == 0
    assert eng.file_rows(content, ".", eng.FILE_KIND_IMAGES)[0].renamed

    w = ScopeWindow(MODULE)
    # Le conteneur défilant laisse voir la page Azimut ; la carte garde la surface commune.
    assert w.scroll.widget().objectName() == "ScopeContent"
    assert not w.scroll.widget().autoFillBackground()
    assert w._folders_card.property("surface") is None
    w.layout_control.setCurrentIndex(w.layout_control.findData("mixed"), animate=False)
    assert isinstance(w.field_a, PathDropZone) and isinstance(w.field_b, PathDropZone)
    assert w.field_a.import_progress.parent() is w.field_a
    assert not hasattr(w, "lbl_summary")
    assert not w.search.isEnabled()
    w._cmp = out["r"]
    w._render()
    assert w.tree.tree_mode() == "kinds"
    assert w.tree.stack.currentWidget() is w.tree.kind_view
    assert w.chk_content.text() == "Vérifier le contenu"
    assert w.search.isEnabled() and w.search.placeholderText() == "Rechercher un dossier ou un fichier…"
    assert w.tree.chip_files.isHidden()             # aucun audit de contenu en cours
    assert w.tree.folders() == [".", "a", "b"]
    w.chk_diff.setChecked(True)
    assert w.prefs.get("only_differences") is True
    assert "+2 fichiers" in w.lbl_gap.text() and w.lbl_gap.property("level") == "warn"
    assert w.tree.folders() == [".", "b"]                  # filtre : le dossier différent et son ancêtre
    w.search.setText("b")
    deadline = time.monotonic() + 2.0
    while (w.lbl_search.text() != "1 dossier" or w.lbl_search.isHidden()) and time.monotonic() < deadline:
        QTest.qWait(20)                                     # frappe temporisée
    assert w.tree.folders() == [".", "b"] and w.lbl_search.text() == "1 dossier"
    assert not w.lbl_search.isHidden()
    w.search.setText("a")                                  # la recherche couvre toute la comparaison
    deadline = time.monotonic() + 2.0
    while (w.tree.folders() != [".", "a"] or w.lbl_search.text() != "1 dossier") and time.monotonic() < deadline:
        QTest.qWait(20)
    assert w.tree.folders() == [".", "a"] and not w.tree.search_no_match()
    assert w.lbl_search.text() == "1 dossier"
    w.search.clear()
    assert w.lbl_search.isHidden() and w.tree.folders() == [".", "b"]
    w.layout_control.setCurrentIndex(w.layout_control.findData("parallel"), animate=False)
    assert w.tree.tree_mode() == "folders" and w.tree.stack.currentWidget() is w.tree.view
    w.layout_control.setCurrentIndex(w.layout_control.findData("mixed"), animate=False)
    assert w.tree.tree_mode() == "kinds" and w.tree.stack.currentWidget() is w.tree.kind_view
    w._copy()
    deadline = time.monotonic() + 5
    while "STRUCTURE MÈRE" not in QApplication.clipboard().text() and time.monotonic() < deadline:
        QTest.qWait(10)
    assert "STRUCTURE MÈRE" in QApplication.clipboard().text()
    # La copie tourne hors du fil de l'interface : attendre sa fin avant d'exporter.
    deadline = time.monotonic() + 5
    while (w._report_worker is not None or not w.export_button.isEnabled()) and time.monotonic() < deadline:
        QTest.qWait(10)
    assert w._report_worker is None and w.export_button.isEnabled()
    target = tmp_path / "rapport.txt"
    monkeypatch.setattr("azimut.modules.scope.window.choose_save_file", lambda *a, **k: str(target))
    w._export()
    deadline = time.monotonic() + 5
    while not target.is_file() and time.monotonic() < deadline:
        QTest.qWait(10)
    assert "RÉSUMÉ GLOBAL" in target.read_text(encoding="utf-8")
    w.open_paths([f"file://{m}", str(f)])
    deadline = time.monotonic() + 5
    while (w.field_a.path() != str(m) or w.field_b.path() != str(f)) and time.monotonic() < deadline:
        QTest.qWait(10)
    assert w.field_a.path() == str(m) and w.field_b.path() == str(f)
    assert w.btn_swap.text() == "" and not w.btn_swap.icon().isNull()
    assert w.btn_swap.accessibleName()
    assert w.btn_swap.isEnabled() and w.btn_swap.property("kind") == "secondary"
    w.btn_swap.click()
    assert w.field_a.path() == str(f)
    w.close()


def test_worker_progress_is_continuous_across_hash_phases(tmp_path, qapp):
    """Empreintes exactes puis dHash : une seule échelle, pas un second départ à zéro."""
    _avif_image()
    from azimut.modules.scope.workers import CompareWorker

    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    _test_photo(a / "original.jpg")
    _test_photo(b / "converted.avif")
    (a / "original.jpg.supplemental-metadata.json").write_text("{}", encoding="utf-8")

    worker = CompareWorker(a, b, file_kinds=[eng.FILE_KIND_ALL], compare_content=True)
    events: list[tuple[int, int, str]] = []
    worker.progress.connect(lambda done, total, label: events.append((done, total, label)))
    result = run_worker(worker)
    assert "err" not in result, result.get("err")

    assert events
    total = events[0][1]
    assert events[0][0] == 0
    assert all(event_total == total for _done, event_total, _label in events)
    assert [done for done, _event_total, _label in events] == sorted(
        done for done, _event_total, _label in events)
    assert sum(done == 0 for done, _event_total, _label in events) == 1
    assert events[-1][0] == events[-1][1] == total


def test_worker_rebases_an_empty_visual_phase_without_restart(tmp_path, qapp):
    """Images identiques : la phase visuelle vide est retirée, la barre ne recule pas."""
    from azimut.modules.scope.workers import CompareWorker

    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "same.jpg").write_bytes(b"same bytes")
    (b / "same.jpg").write_bytes(b"same bytes")
    worker = CompareWorker(a, b, compare_content=True)
    steps: list[list[tuple[str, str, int]]] = []
    events: list[tuple[int, int, str]] = []
    worker.steps_planned.connect(steps.append)
    worker.progress.connect(lambda done, total, label: events.append((done, total, label)))
    result = run_worker(worker)
    assert "err" not in result, result.get("err")

    assert steps[0] == [("hash", "Empreintes (fichiers, rapide)", 2),
                        ("visual", "Analyse visuelle (images, plus lente)", 2)]
    assert steps[-1] == [("hash", "Empreintes (fichiers, rapide)", 2)]
    assert events[0][0] == 0 and events[0][1] == 4         # 2 empreintes + 2 images possibles
    percents = [round(100 * done / total) for done, total, _label in events]
    assert percents == sorted(percents)
    assert sum(percent == 0 for percent in percents) == 1
    assert events[-1][0] == events[-1][1] == 2


def test_worker_announces_the_two_progress_phases(tmp_path, qapp):
    """La barre est découpée selon les phases réellement enchaînées par le worker."""
    from azimut.modules.scope.workers import CompareWorker

    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    _test_photo(a / "gauche.jpg", horizontal=True)
    _test_photo(b / "droite.jpg", horizontal=False)

    worker = CompareWorker(a, b, compare_content=True)
    steps: list[list[tuple[str, str, int]]] = []
    events: list[tuple[int, int, str]] = []
    worker.steps_planned.connect(steps.append)
    worker.progress.connect(lambda done, total, label: events.append((done, total, label)))
    result = run_worker(worker)
    assert "err" not in result, result.get("err")

    assert steps and steps[0] == [("hash", "Empreintes (fichiers, rapide)", 2),
                                  ("visual", "Analyse visuelle (images, plus lente)", 2)]
    assert steps[-1] == steps[0]                    # les deux candidats réels
    total = sum(count for _key, _label, count in steps[0])
    assert total == events[0][1] == 4
    assert all(event_total == total for _done, event_total, _label in events)
    assert [done for done, _total, _label in events] == sorted(
        done for done, _total, _label in events)
    assert sum(done == 0 for done, _total, _label in events) == 1
    assert events[-1][0] == total
    assert (2, 4, "Empreintes") in events          # frontière des phases, forcée
    assert (2, 4, "Analyse visuelle") in events


def test_worker_proceeds_when_memory_pressure_persists(tmp_path, qapp, monkeypatch):
    """RAM durablement saturée : la phase visuelle commence après une attente bornée, sans blocage."""
    from azimut.core import sysinfo
    from azimut.core import workers as core_workers
    from azimut.modules.scope import workers as scope_workers
    from azimut.modules.scope.workers import CompareWorker

    class FakeClock:
        def __init__(self):
            self.ticks = 0
        def monotonic(self):
            return self.ticks / 10.0
        def sleep(self, seconds):
            self.ticks += max(1, round(seconds * 10))

    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    _test_photo(a / "gauche.jpg", horizontal=True)
    _test_photo(b / "droite.jpg", horizontal=False)
    clock = FakeClock()
    monkeypatch.setattr(core_workers, "time", clock)
    monkeypatch.setattr(sysinfo, "memory_status", lambda: sysinfo.MemoryStatus(82.0, 17.0))
    worker = CompareWorker(a, b, compare_content=True)
    logs: list[tuple[str, str]] = []
    worker.log.connect(lambda level, text: logs.append((level, text)))
    result = run_worker(worker)
    assert "err" not in result, result.get("err")
    assert result["r"].compare_content
    assert clock.ticks >= round(scope_workers.VISUAL_MEMORY_MAX_WAIT * 10) - 1
    # La garde expirée est mémorisée : la deuxième image ne réattend pas 20 s.
    assert clock.ticks < scope_workers.VISUAL_MEMORY_MAX_WAIT * 20 - 1
    assert any(level == "WARN" and "persistante" in text for level, text in logs)


def test_worker_rebases_on_the_media_that_really_need_visual_analysis(tmp_path, qapp):
    """Un média identique ne gonfle pas la phase visuelle : les segments se resserrent."""
    from azimut.modules.scope.workers import CompareWorker

    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "same.jpg").write_bytes(b"same bytes")
    (b / "same.jpg").write_bytes(b"same bytes")
    _test_photo(a / "gauche.jpg", horizontal=True)
    _test_photo(b / "droite.jpg", horizontal=False)
    worker = CompareWorker(a, b, compare_content=True)
    steps: list[list[tuple[str, str, int]]] = []
    events: list[tuple[int, int, str]] = []
    worker.steps_planned.connect(steps.append)
    worker.progress.connect(lambda done, total, label: events.append((done, total, label)))
    result = run_worker(worker)
    assert "err" not in result, result.get("err")

    assert steps[0] == [("hash", "Empreintes (fichiers, rapide)", 4),
                        ("visual", "Analyse visuelle (images, plus lente)", 4)]
    assert steps[-1] == [("hash", "Empreintes (fichiers, rapide)", 4),
                         ("visual", "Analyse visuelle (images, plus lente)", 2)]
    assert events[0][1] == 8
    assert (4, 8, "Empreintes") in events
    assert (4, 6, "Analyse visuelle") in events
    percents = [round(100 * done / total) for done, total, _label in events]
    assert percents == sorted(percents)
    assert sum(percent == 0 for percent in percents) == 1
    assert events[-1][0] == events[-1][1] == 6


def test_scope_window_legend_explains_the_two_phases(qapp):
    """La légende nomme les phases et suit le front de la barre."""
    from azimut.modules.scope import MODULE
    from azimut.modules.scope.window import ScopeWindow

    win = ScopeWindow(MODULE)
    try:
        win.progress_bar.setRange(0, 8)
        win.progress_bar.setValue(4)
        win._on_segments([("hash", "Empreintes (fichiers, rapide)", 4),
                          ("visual", "Analyse visuelle (images, plus lente)", 4)])
        assert [round(part, 3) for part, _color in win.progress_bar._segments] == [0.5, 0.5]
        assert [color for _part, color in win.progress_bar._segments] == ["seg_copy", "seg_image"]
        assert win.progress_legend._entries == [("Empreintes (fichiers, rapide)", "seg_copy", 4),
                                                ("Analyse visuelle (images, plus lente)", "seg_image", 4)]
        assert not win.progress_legend.isHidden()
        tooltip = win.progress_bar.toolTip()
        assert "Empreintes" in tooltip and "Analyse visuelle" in tooltip
        assert "rapide" in tooltip and "plus lente" in tooltip
        assert "deux dossiers" in tooltip and "seconde fois" in tooltip
        assert win.progress_legend._active == 1       # 4/8 : frontière, phase visuelle

        # Rebasage : les segments se resserrent, la valeur reste 4 mais l'échelle
        # passe de 8 à 6 ; la phase active doit suivre sans redémarrer la barre.
        win._on_segments([("hash", "Empreintes (fichiers, rapide)", 4),
                          ("visual", "Analyse visuelle (images, plus lente)", 2)])
        assert [round(part, 3) for part, _color in win.progress_bar._segments] == [0.667, 0.333]
        win._on_worker_progress(4, 6, "Analyse visuelle")  # rebasage → recale la phase
        assert win.progress_legend._active == 1
        win.progress_bar.setValue(6)
        assert win.progress_legend._active == 1
        win._on_worker_finished()                       # nettoyage réel de fin de worker
        assert win.progress_bar._segments == []
        assert win.progress_legend._entries == [] and win.progress_legend.isHidden()
    finally:
        win.close()
        win.deleteLater()
        qapp.processEvents()


def test_scope_window_wires_real_segments_and_cleans_up(tmp_path, qapp, monkeypatch):
    """Le vrai on_run branche les segments, les rebase puis nettoie la légende."""
    from PySide6.QtTest import QTest
    from azimut.modules.scope import MODULE
    from azimut.modules.scope.window import ScopeWindow
    from azimut.modules.scope.workers import CompareWorker

    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "same.jpg").write_bytes(b"same bytes")
    (b / "same.jpg").write_bytes(b"same bytes")
    _test_photo(a / "gauche.jpg", horizontal=True)
    _test_photo(b / "droite.jpg", horizontal=False)

    steps: list[list[tuple[str, str, int]]] = []
    events: list[tuple[int, int, str]] = []
    active: list[int] = []

    class RecordingWorker(CompareWorker):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.steps_planned.connect(steps.append)
            self.progress.connect(lambda done, total, label: events.append((done, total, label)))

    monkeypatch.setattr("azimut.modules.scope.window.CompareWorker", RecordingWorker)
    win = ScopeWindow(MODULE)
    try:
        original_set_active = win.progress_legend.set_active

        def record_active(index: int) -> None:
            active.append(index)
            original_set_active(index)

        win.progress_legend.set_active = record_active
        win.open_paths([str(a), str(b)])
        path_deadline = time.monotonic() + 5
        while (win.field_a.path() != str(a) or win.field_b.path() != str(b)) and time.monotonic() < path_deadline:
            QTest.qWait(10)
        assert win.field_a.path() == str(a) and win.field_b.path() == str(b)
        for check in win.type_checks.values():
            check.setChecked(True)                 # cinq familles, indépendamment des préférences
        win.chk_content.setChecked(True)
        win.on_run()
        deadline = time.monotonic() + 20
        while win.is_busy() and time.monotonic() < deadline:
            QTest.qWait(20)
        assert not win.is_busy()

        assert steps[0] == [("hash", "Empreintes (fichiers, rapide)", 4),
                            ("visual", "Analyse visuelle (images, plus lente)", 4)]
        assert steps[-1] == [("hash", "Empreintes (fichiers, rapide)", 4),
                             ("visual", "Analyse visuelle (images, plus lente)", 2)]
        percents = [round(100 * done / total) for done, total, _label in events]
        assert percents == sorted(percents)
        assert percents[0] == 0 and percents[-1] == 100
        assert 1 in active                     # phase visuelle après le rebasage
        assert win.progress_bar.maximum() == 6 # le total réel a bien remplacé la capacité 8
        assert win.progress_bar._segments == []
        assert win.progress_legend._entries == [] and win.progress_legend.isHidden()
    finally:
        win.close()
        win.deleteLater()
        qapp.processEvents()


def test_worker_pairs_a_converted_image_visually(tmp_path, qapp):
    """Le worker branche bien les dHash sur le parcours réel « Tous les types ».

    L'image et son AVIF sont identiques. Le JSON Takeout, lui, est un document
    présent d'un seul côté : il reste signalé, mais séparément de la photo.
    """
    _avif_image()
    from azimut.modules.scope.workers import CompareWorker

    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    _test_photo(a / "original.jpg")
    _test_photo(b / "converted.avif")
    (a / "original.jpg.supplemental-metadata.json").write_text("{}", encoding="utf-8")
    result = run_worker(CompareWorker(a, b, file_kinds=[eng.FILE_KIND_ALL], compare_content=True))
    assert "err" not in result, result.get("err")
    cmp = result["r"]
    assert not cmp.identical and eng.file_differences(cmp) == 1
    row = eng.file_rows(cmp, ".", eng.FILE_KIND_IMAGES)[0]
    assert row.visual and row.state == eng.STATE_EQUAL
    assert [doc.state for doc in eng.file_rows(cmp, ".", eng.FILE_KIND_DOCUMENTS)] == [eng.STATE_ONLY_A]
    assert len(cmp.a.visuals["."][eng.FILE_KIND_IMAGES]) == 1
    assert len(cmp.b.visuals["."][eng.FILE_KIND_IMAGES]) == 1


def test_run_button_waits_for_two_distinct_folders(tmp_path, qapp):
    """« Démarrer l'analyse » reste inactif sans deux dossiers distincts."""
    from azimut.modules.scope import MODULE
    from azimut.modules.scope.window import ScopeWindow

    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    w = ScopeWindow(MODULE)
    try:
        assert not w.run_button.isEnabled()
        w.field_a.set_path(str(a))
        assert not w.run_button.isEnabled()
        w.field_b.set_path(str(b))
        assert w.run_button.isEnabled()
        w.field_b.set_path(str(a))
        assert not w.run_button.isEnabled()
    finally:
        w.close()


def test_scope_tab_scrolls_and_reveals_the_filter_after_analysis(qapp):
    """L'onglet entier défile et, avec assez de résultats, le filtre passe en tête."""
    from PySide6.QtCore import QPoint
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QScrollArea
    from azimut.modules.scope import MODULE
    from azimut.modules.scope.window import ScopeWindow

    counts_a = {".": 1, **{f"d{i}": 1 for i in range(20)}}
    counts_b = {".": 1, **{f"d{i}": 2 for i in range(20)}}
    cmp = eng.compare(eng.Structure(Path("/mere"), counts=counts_a),
                      eng.Structure(Path("/fille"), counts=counts_b))
    w = ScopeWindow(MODULE)
    try:
        w.resize(1100, 760)
        w.show()
        qapp.processEvents()
        w.layout_control.setCurrentIndex(w.layout_control.findData("mixed"), animate=False)
        assert isinstance(w._content_widget, QScrollArea) and w._content_widget is w.scroll
        w.chk_diff.setChecked(False)
        w._on_done(cmp)
        QTest.qWait(50)
        assert w.tree.minimumHeight() > 300       # la zone Dossier s'étire avec le contenu
        assert w.scroll.verticalScrollBar().maximum() > 0
        assert w.scroll.verticalScrollBar().value() > 0
        filter_y = w.chk_diff.mapTo(w.scroll.viewport(), QPoint(0, 0)).y()
        assert 0 <= filter_y <= 30                 # le filtre est calé en haut du viewport
    finally:
        w.close()


def test_window_progress_does_not_restart_between_hash_phases(tmp_path, qapp):
    """La fenêtre réelle ne voit qu'un départ et une échelle pour les deux pools.

    Les cinq familles sont forcées : le JSON ajoute une empreinte exacte et rend
    le total attendu indépendant des préférences laissées par un autre test.
    """
    from PySide6.QtTest import QTest
    from azimut.modules.scope import MODULE
    from azimut.modules.scope.window import ScopeWindow

    _avif_image()
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    _test_photo(a / "original.jpg")
    _test_photo(b / "converted.avif")
    (a / "original.jpg.supplemental-metadata.json").write_text("{}", encoding="utf-8")

    w = ScopeWindow(MODULE)
    try:
        w.field_a.set_path(str(a))
        w.field_b.set_path(str(b))
        for kind in w._all_type_kinds():
            w.type_checks[kind].setChecked(True)
        assert set(w._selected_type_kinds()) == set(w._all_type_kinds())
        w.chk_content.setChecked(True)
        raw: list[tuple[int, int, str]] = []
        samples: list[dict[str, int]] = []
        original_run_worker = w.run_worker
        original_on_progress = w._on_worker_progress

        def run_worker(worker, **kwargs):
            worker.progress.connect(lambda done, total, label: raw.append((done, total, label)))
            original_run_worker(worker, **kwargs)

        def on_progress(done: int, total: int, label: str = "") -> None:
            original_on_progress(done, total, label)
            samples.append({
                "done": done,
                "total": total,
                "main_min": w.progress_bar.minimum(),
                "main_max": w.progress_bar.maximum(),
                "main_value": w.progress_bar.value(),
                "a_max": w.field_a.import_progress.bar.maximum(),
                "a_value": w.field_a.import_progress.bar.value(),
                "b_max": w.field_b.import_progress.bar.maximum(),
                "b_value": w.field_b.import_progress.bar.value(),
            })

        w.run_worker = run_worker
        w._on_worker_progress = on_progress
        w.on_run()
        deadline = time.monotonic() + 10
        while w.is_busy() and time.monotonic() < deadline:
            qapp.processEvents()
            QTest.qWait(10)
        assert not w.is_busy()

        assert raw
        total = 5                                   # 3 empreintes + 2 images possibles
        assert raw[0][1] == total
        assert raw[0][0] == 0
        assert all(event_total == total for _done, event_total, _label in raw)
        assert [done for done, _event_total, _label in raw] == sorted(
            done for done, _event_total, _label in raw)
        assert sum(done == 0 for done, _event_total, _label in raw) == 1
        assert raw[-1][0] == total
        labels = {label for _done, _event_total, label in raw}
        assert {"Empreintes", "Analyse visuelle"} <= labels
        assert samples
        for sample in samples:
            assert sample["main_min"] == 0
            assert sample["main_max"] in (0, total)
            assert 0 <= sample["main_value"] <= sample["main_max"]
            assert sample["a_max"] in (0, total) and sample["b_max"] in (0, total)
        for key in ("main_value", "a_value", "b_value"):
            assert [sample[key] for sample in samples] == sorted(sample[key] for sample in samples)
        last = samples[-1]
        assert last["main_max"] == last["main_value"] == total
        assert last["a_max"] == last["a_value"] == total
        assert last["b_max"] == last["b_value"] == total
    finally:
        w.close()


def test_window_animates_both_folder_zones(tmp_path, qapp, monkeypatch):
    from azimut.modules.scope import MODULE
    from azimut.modules.scope.window import ScopeWindow
    a = tree(tmp_path / "a", {".": 1})
    b = tree(tmp_path / "b", {".": 1})
    w = ScopeWindow(MODULE)
    w.field_a.set_path(str(a))
    w.field_b.set_path(str(b))
    seen: dict = {}
    monkeypatch.setattr(w, "run_worker", lambda worker, **kwargs: seen.update(kwargs))
    w.on_run()
    assert seen["import_progress"] == [w.field_a.import_progress, w.field_b.import_progress]
    w.close()


def test_content_mode_note_explains_what_is_compared(qapp):
    """La note rend visible la portée du mode, sans dépendre du seul survol."""
    from azimut.modules.scope import MODULE
    from azimut.modules.scope.window import ScopeWindow

    w = ScopeWindow(MODULE)
    try:
        assert "structure et les effectifs" in w.lbl_content_note.text()
        assert "dHash" in w.chk_content.toolTip()
        w.chk_content.setChecked(True)
        assert "empreinte visuelle (dHash)" in w.lbl_content_note.text()
        assert "vidéos ne sont pas vérifiées" in w.lbl_content_note.text()
        assert "double-clic" in w.lbl_content_note.text()
        assert "audio, documents" in w.lbl_content_note.text()
        assert "JSON Takeout" in w.lbl_content_note.text()
        w.show()
        qapp.processEvents()
        assert w.lbl_content_note.isVisible()
    finally:
        w.close()


def test_type_selection_waits_for_validate_before_reanalysing(tmp_path, qapp):
    """Cocher un type ne relance plus l'analyse : « Valider » applique le choix une fois."""
    from azimut.modules.scope import MODULE
    from azimut.modules.scope.window import ScopeWindow

    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "x.jpg").write_bytes(b"x")
    (b / "x.jpg").write_bytes(b"x")
    cmp = eng.compare(eng.Structure(Path("/mere"), counts={".": 1, "a": 2}),
                      eng.Structure(Path("/fille"), counts={".": 1, "a": 1}))
    w = ScopeWindow(MODULE)
    runs: list[str] = []
    try:
        w.field_a.set_path(str(a))
        w.field_b.set_path(str(b))
        w._cmp = cmp
        w.on_run = lambda *_args, **_kwargs: runs.append("run")

        assert w.type_apply.text() == "Valider"
        w.type_checks[eng.FILE_KIND_IMAGES].setChecked(False)
        assert runs == []                          # aucune relance pendant la coche
        assert w.type_button.text().startswith("● ")   # choix en attente de validation

        w.type_apply.click()
        assert runs == ["run"]                     # une seule relance, à la validation
        assert eng.FILE_KIND_IMAGES not in w.prefs.get("file_kinds")
        assert not w.type_button.text().startswith("● ")

        # Décocher sans valider laisse le choix en attente, sans relancer.
        w.type_checks[eng.FILE_KIND_VIDEOS].setChecked(False)
        assert runs == ["run"]
        assert w.type_button.text().startswith("● ")
    finally:
        w.close()


def test_filters_keep_each_checkbox_with_its_label_and_one_chevron(qapp):
    """Deux cases voisines restent séparées, et le bouton des types n'a qu'un chevron.

    Sur un MacBook, la case suivante touchait presque le libellé précédent, et
    l'indicateur natif du menu s'ajoutait au chevron écrit dans le libellé.
    """
    from azimut.modules.scope import MODULE
    from azimut.modules.scope.window import ScopeWindow
    from azimut.ui.controls import OPTION_GAP
    from azimut.ui.theme import scaled

    w = ScopeWindow(MODULE)
    try:
        w.resize(1100, 760)
        w.show()
        qapp.processEvents()
        gap = w.chk_content.geometry().left() - w.chk_diff.geometry().right() - 1
        assert gap >= scaled(OPTION_GAP) - 2
        # Le champ de recherche, plus haut qu'une case, partage le même axe vertical.
        assert abs(w.search.mapTo(w._options_card, w.search.rect().center()).y()
                   - w.chk_diff.mapTo(w._options_card, w.chk_diff.rect().center()).y()) <= 2
        assert "▾" not in w.type_button.text()
        assert w.type_button.property("hasMenu") is True
    finally:
        w.close()


def test_window_reports_content_equality_and_differences(qapp, tmp_path):
    """Un contenu identique renommé n'est pas un écart ; un contenu modifié l'est."""
    from azimut.modules.scope import MODULE
    from azimut.modules.scope.treeview import AUDITED_ROLE, KIND_ROLE, STATE_ROLE
    from azimut.modules.scope.window import ScopeWindow

    root_a, root_b = tmp_path / "a", tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    (root_a / "a.jpg").write_bytes(b"photo")
    (root_b / "b.jpg").write_bytes(b"photo")
    (root_a / "photo.jpg").write_bytes(b"version mere")
    (root_b / "photo.jpg").write_bytes(b"version fille")

    w = ScopeWindow(MODULE)
    try:
        w._cmp = eng.compare(eng.scan_structure(root_a), eng.scan_structure(root_b))
        w._render()
        assert w.lbl_gap.text() == "Écart : 0 — mêmes effectifs"

        w._cmp = compare_content(root_a, root_b)
        w._render()
        assert w.lbl_gap.text() == "Écart : 1 fichier différent"
        assert w.lbl_gap.property("level") == "warn"
        assert not w.tree.chip_files.isHidden()
        assert w.tree.chip_files.text() == "1 fichier différent"
        assert w.lbl_gap is w.tree.gap and w.lbl_gap.parent() is w.tree.sources

        model = w.tree.kind_view.model()
        root = w.tree.kind_view.folder_index(".")
        images = next(model.index(row, 0, root) for row in range(model.rowCount(root))
                      if model.index(row, 0, root).data(KIND_ROLE) == eng.FILE_KIND_IMAGES)
        w.tree.kind_view.expand(images)          # les noms se chargent au dépliage
        rows = [model.index(row, 0, images) for row in range(model.rowCount(images))]
        labels = [index.data() for index in rows]
        assert "a.jpg → b.jpg" in labels and "photo.jpg" in labels
        assert all(index.data(AUDITED_ROLE) is True for index in rows)
        assert next(index for index in rows if index.data() == "a.jpg → b.jpg").data(
            STATE_ROLE) == eng.STATE_EQUAL
        assert next(index for index in rows if index.data() == "photo.jpg").data(
            STATE_ROLE) == eng.STATE_DIFF

        # Retirer le fichier modifié : il ne reste que le renommage, désormais égal.
        (root_b / "photo.jpg").unlink()
        (root_a / "photo.jpg").unlink()
        w._cmp = compare_content(root_a, root_b)
        w._render()
        assert w.lbl_gap.text() == "Écart : 0 — contenus identiques"
        assert w.tree.chip_files.text() == "0 fichiers différents"
        assert w.tree.chip_diff.text() == "0 différents"
        assert w.tree.chip_absent.text() == "0 absents"
    finally:
        w.close()


def test_unreadable_content_is_flagged_as_unverified(qapp, tmp_path, monkeypatch):
    """Un fichier illisible n'est ni identique ni étiqueté « contenu différent »."""
    from azimut.modules.scope import workers as wk
    from azimut.modules.scope.treeview import KIND_ROLE, ComparisonTree
    from azimut.modules.scope.workers import CompareWorker

    root_a, root_b = tmp_path / "a", tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    (root_a / "broken.jpg").write_bytes(b"illisible")
    (root_b / "broken.jpg").write_bytes(b"illisible")
    monkeypatch.setattr(wk.native, "load", lambda: None)
    def refuse(path, cancel=None):
        raise OSError("lecture refusée")
    monkeypatch.setattr(eng, "full_digest", refuse)

    worker = CompareWorker(root_a, root_b, compare_content=True)
    result = run_worker(worker)
    assert "err" not in result, result.get("err")
    cmp = result["r"]
    assert not cmp.identical and eng.file_differences(cmp) == 1
    row = eng.file_rows(cmp, ".", eng.FILE_KIND_IMAGES)[0]
    assert row.unverified and row.state == eng.STATE_DIFF
    assert "contenu vérifié" not in worker.summary
    assert "contenu non vérifié" in worker.summary
    assert "mère 1 fichier(s) / 0 dossier(s)" in worker.summary
    assert "1 dossier(s) différent(s)" in worker.summary
    assert "pour 1 fichier(s)" in worker.summary

    text = eng.report_text(cmp)
    assert "NON VÉRIFIÉ" in text and "contenu non vérifié" in text
    assert "contenus différents" not in text
    assert "Non vérifiés" in eng.report_csv(cmp)
    html = eng.report_html(cmp)
    assert "Non vérifiés" in html and "Contenu non vérifié" in html

    tree = ComparisonTree()
    try:
        tree.set_comparison(cmp)
        assert tree.gap.text() == "Écart : 1 fichier non vérifié"
        assert tree.gap.property("level") == "warn"
        assert tree.chip_files.text() == "1 fichier non vérifié"
        assert tree.chip_files.property("level") == "warn"
        model = tree.kind_view.model()
        root = tree.kind_view.folder_index(".")
        images = next(model.index(i, 0, root) for i in range(model.rowCount(root))
                      if model.index(i, 0, root).data(KIND_ROLE) == eng.FILE_KIND_IMAGES)
        tree.kind_view.expand(images)
        files = [model.index(i, 0, images) for i in range(model.rowCount(images))]
        assert len(files) == 1
        assert "non vérifié" in model.itemFromIndex(files[0]).toolTip()
    finally:
        tree.close()


def test_content_toggle_keeps_search(qapp, tmp_path):
    """Cocher ou décocher l'audit du contenu conserve la recherche en cours."""
    from PySide6.QtTest import QTest

    from azimut.modules.scope import MODULE
    from azimut.modules.scope.window import ScopeWindow

    root_a, root_b = tmp_path / "a", tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    (root_a / "Voyage").mkdir()
    (root_b / "Voyage").mkdir()
    (root_a / "ancien.jpg").write_bytes(b"photo")
    (root_b / "nouveau.jpg").write_bytes(b"photo")
    w = ScopeWindow(MODULE)
    try:
        s_a, s_b = hashed(root_a), hashed(root_b)
        w._cmp = eng.compare(s_a, s_b)                 # empreintes déjà disponibles
        w._render()
        w.search.setText("voyage")
        deadline = time.monotonic() + 2.0              # la frappe est temporisée (180 ms)
        while w.tree.search_result_count() != 1 and time.monotonic() < deadline:
            QTest.qWait(25)
        assert w.tree.search_result_count() == 1

        # Une relance pour obtenir les empreintes passe par _on_done : la recherche survit.
        w._preserve_search_once = True
        w._on_done(eng.compare(s_a, s_b))
        assert w.search.text() == "voyage"

        w.chk_content.setChecked(True)
        deadline = time.monotonic() + 5
        while (w._cmp is None or not w._cmp.compare_content or not w.chk_content.isEnabled()) \
                and time.monotonic() < deadline:
            QTest.qWait(10)
        assert w._cmp is not None and w._cmp.compare_content
        assert w.search.text() == "voyage"
        assert w.tree.search_result_count() == 1

        w.chk_content.setChecked(False)
        deadline = time.monotonic() + 5
        while (w._cmp is None or w._cmp.compare_content or not w.chk_content.isEnabled()) \
                and time.monotonic() < deadline:
            QTest.qWait(10)
        assert w._cmp is not None and not w._cmp.compare_content
        assert w.search.text() == "voyage"
        assert w.tree.search_result_count() == 1
    finally:
        w.close()


def test_module_registered():
    from azimut.launcher.registry import discover_with_errors
    specs, errors = discover_with_errors()
    assert "scope" in [s.id for s in specs] and not errors


def test_tree_rows_follow_terminal_layout():
    a = eng.Structure(Path("/a"), counts={".": 1, "x": 2, "x/y": 1, "z": 0})
    b = eng.Structure(Path("/b"), counts={".": 1, "x": 2, "x/y": 3, "w": 1})
    cmp = eng.compare(a, b)
    rows = eng.tree_rows(cmp)
    assert [r.folder for r in rows] == [".", "w", "x", "x/y", "z"]      # profondeur d'abord, trié
    by = {r.folder: r for r in rows}
    assert rows[0].prefix == "" and rows[0].depth == 0
    assert by["x/y"].depth == 2 and by["x/y"].name == "y"
    assert by["w"].prefix == "├─ " and by["z"].prefix == "└─ "           # dernier frère sans barre
    assert by["x/y"].prefix.startswith("│  ")                      # x n'est pas le dernier de la racine
    only = eng.tree_rows(cmp, only_differences=True)
    assert {r.folder for r in only} == {".", "w", "x", "z", "x/y"}      # x gardé comme ancêtre de x/y
    same = eng.compare(a, a)
    assert eng.tree_rows(same, only_differences=True) == []


def test_comparison_tree_states_colors_and_navigation(qapp):
    from azimut.modules.scope.treeview import ComparisonTree
    a = eng.Structure(Path("/mere"), counts={".": 1, "same": 4, "diff": 3, "only_a": 2})
    b = eng.Structure(Path("/fille"), counts={".": 1, "same": 4, "diff": 1, "only_b": 5})
    cmp = eng.compare(a, b)
    w = ComparisonTree()
    w.set_comparison(cmp)
    assert w.row_count() == 5
    assert w.folders() == [".", "diff", "only_a", "only_b", "same"]   # profondeur d'abord, trié
    assert w.counts() == {eng.STATE_EQUAL: 2, eng.STATE_DIFF: 1,
                          eng.STATE_ONLY_A: 1, eng.STATE_ONLY_B: 1}
    assert w.chip_equal.text() == "2 effectifs identiques"
    assert w.chip_diff.text() == "1 différent"
    assert w.chip_absent.text() == "2 absents"
    w.resize(900, 420)
    assert not w.grab().toImage().isNull()
    assert w.tree_mode() == "kinds"
    assert w.stack.currentWidget() is w.kind_view
    w.select_next_difference()
    assert w.active_view().currentIndex().data() == "diff"
    w.select_next_difference()
    assert w.active_view().currentIndex().data() == "only_a"
    w.select_previous_difference()
    assert w.active_view().currentIndex().data() == "diff"

    w._toggle_tree_mode()
    assert w.tree_mode() == "folders" and w.stack.currentWidget() is w.view
    w.select_next_difference()
    assert w.view.currentIndex().data() == "diff"
    w._toggle_tree_mode()
    assert w.tree_mode() == "kinds"

    w.set_comparison(cmp, only_differences=True)
    assert w.folders() == [".", "diff", "only_a", "only_b"]            # ancêtre conservé pour le contexte
    w.set_comparison(eng.compare(a, a), only_differences=True)
    assert w.row_count() == 0 and w.stack.currentWidget() is w.empty
    w.set_comparison(None)
    assert w.row_count() == 0 and not w.stats.isVisible()

    accented = eng.Structure(Path("/a"), counts={".": 0, "Hiver": 1, "Été": 2,
                                                  "Jour 10": 1, "Jour 2": 1})
    ordered = ComparisonTree()
    ordered.set_comparison(eng.compare(accented, accented))
    assert ordered.folders() == [".", "Été", "Hiver", "Jour 2", "Jour 10"]   # tri naturel


def test_difference_arrows_select_files_then_absent_folder(qapp, tmp_path):
    """Les flèches vont au fichier en écart, et au dossier absent plutôt qu'à ses fichiers."""
    from azimut.modules.scope.treeview import NAV_KEY_ROLE, ComparisonTree

    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "photo.jpg").write_bytes(b"version mere")
    (b / "photo.jpg").write_bytes(b"version fille")
    (a / "plus_mere.jpg").write_bytes(b"seulement mere")
    (b / "plus_fille.jpg").write_bytes(b"seulement fille")
    (a / "Manquant").mkdir()
    (a / "Manquant" / "dedans.jpg").write_bytes(b"absent")
    (a / "Manquant" / "profond").mkdir()
    (a / "Manquant" / "profond" / "encore.jpg").write_bytes(b"absent aussi")

    w = ComparisonTree()
    try:
        w.set_comparison(compare_content(a, b))
        w.collapse_all()                       # les flèches doivent ouvrir le chemin et la famille
        w.select_next_difference()
        assert w.kind_view.currentIndex().data() == "photo.jpg"
        w.select_next_difference()
        assert w.kind_view.currentIndex().data() == "plus_fille.jpg"
        w.select_next_difference()
        assert w.kind_view.currentIndex().data() == "plus_mere.jpg"
        w.select_next_difference()
        assert w.kind_view.currentIndex().data() == "Manquant"
        # Le fichier du dossier absent n'est pas une cible distincte : on reste dessus.
        w.select_next_difference()
        assert w.kind_view.currentIndex().data() == "Manquant"
        w.select_previous_difference()
        assert w.kind_view.currentIndex().data() == "plus_mere.jpg"

        # Le face-à-face sélectionne le même fichier des deux côtés, même absent d'un côté.
        w._toggle_tree_mode()
        w.collapse_all()
        w.select_next_difference()
        assert w.view.currentIndex().data(NAV_KEY_ROLE) == "file\x1f.\x1fimages\x1fphoto.jpg"
        assert w.view.left_view.currentIndex().data() == "photo.jpg"
        assert w.view.right_view.currentIndex().data() == "photo.jpg"
        w.select_next_difference()
        assert w.view.left_view.currentIndex().data() == "—"
        assert w.view.right_view.currentIndex().data() == "plus_fille.jpg"
        w.select_next_difference()
        assert w.view.left_view.currentIndex().data() == "plus_mere.jpg"
        assert w.view.right_view.currentIndex().data() == "—"
        w.select_next_difference()
        assert w.view.currentIndex().data(NAV_KEY_ROLE) == "folder\x1fManquant"
        assert w.view.left_view.currentIndex().data() == "Manquant"
        assert w.view.right_view.currentIndex().data() == "—"
        w.select_next_difference()
        assert w.view.left_view.currentIndex().data() == "Manquant"
    finally:
        w.close()


def test_default_kind_tree_lists_file_families_with_icons(qapp, tmp_path):
    """La vue par défaut montre les types concernés avant les sous-dossiers, avec leur icône."""
    from azimut.modules.scope.treeview import (
        COUNTS_ROLE, IS_FOLDER_ROLE, KIND_ROLE, ComparisonTree,
    )
    from azimut.ui import icons

    root_a = tree(tmp_path / "a", {".": 1, "Arbres": 1})
    (root_a / "clip.mp4").write_bytes(b"x")
    (root_a / "Arbres" / "clip.mp4").write_bytes(b"x")
    root_b = tree(tmp_path / "b", {".": 2, "Arbres": 1})
    (root_b / "clip.mp4").write_bytes(b"x")
    cmp = eng.compare(eng.scan_structure(root_a), eng.scan_structure(root_b))
    w = ComparisonTree()
    w.set_comparison(cmp)

    assert w.tree_mode() == "kinds" and w.stack.currentWidget() is w.kind_view
    model = w.kind_view.model()
    root = w.kind_view.folder_index(".")
    assert root.isValid() and root.data(IS_FOLDER_ROLE) is True
    children = {model.index(row, 0, root).data(KIND_ROLE): model.index(row, 0, root)
                for row in range(model.rowCount(root))
                if model.index(row, 0, root).data(KIND_ROLE) is not None}
    assert set(children) == {eng.FILE_KIND_IMAGES, eng.FILE_KIND_VIDEOS}
    assert children[eng.FILE_KIND_IMAGES].data(COUNTS_ROLE) == (1, 2)
    assert children[eng.FILE_KIND_VIDEOS].data(COUNTS_ROLE) == (1, 1)
    # Les familles de fichiers passent avant le sous-dossier : priorité aux fichiers.
    root_rows = [model.index(row, 0, root) for row in range(model.rowCount(root))]
    assert [bool(index.data(IS_FOLDER_ROLE)) for index in root_rows] == [False, False, True]
    assert not w.grab().isNull()
    for icon_name in ("gallery", "play", "volume", "paper", "archive"):
        assert not icons.pixmap(icon_name, 16, "muted").isNull()

    w.set_comparison(cmp, only_differences=True)
    model = w.kind_view.model()
    root = w.kind_view.folder_index(".")
    assert [model.index(row, 0, root).data(KIND_ROLE) for row in range(model.rowCount(root))
            if model.index(row, 0, root).data(KIND_ROLE) is not None] == [eng.FILE_KIND_IMAGES]
    arbres = w.kind_view.folder_index("Arbres")
    assert [model.index(row, 0, arbres).data(KIND_ROLE) for row in range(model.rowCount(arbres))] == [
        eng.FILE_KIND_VIDEOS]

    w._toggle_tree_mode()
    assert w.tree_mode() == "folders" and w.stack.currentWidget() is w.view


def test_kind_tree_and_parallel_view_expose_files(qapp, tmp_path):
    """Les familles sont dépliables jusqu'aux fichiers, des deux côtés."""
    from PySide6.QtCore import QModelIndex

    from azimut.modules.scope.treeview import (
        COUNTS_ROLE, FILE_ROLE, IS_CATEGORY_ROLE, KIND_ROLE, STATE_ROLE, ComparisonTree,
    )

    root_a, root_b = tmp_path / "a", tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    for name in ("same.jpg", "only_a.jpg"):
        (root_a / name).write_bytes(b"x")
    for name in ("same.jpg",):
        (root_b / name).write_bytes(b"x")
    cmp = eng.compare(eng.scan_structure(root_a), eng.scan_structure(root_b))
    w = ComparisonTree()
    w.set_comparison(cmp)

    model = w.kind_view.model()
    root = w.kind_view.folder_index(".")
    categories = [model.index(row, 0, root) for row in range(model.rowCount(root))]
    images = next(index for index in categories
                  if index.data(KIND_ROLE) == eng.FILE_KIND_IMAGES)
    assert images.data(IS_CATEGORY_ROLE) is True
    w.kind_view.expand(images)                    # les noms se chargent au dépliage
    assert model.rowCount(images) == 2
    files = [model.index(row, 0, images) for row in range(model.rowCount(images))]
    assert [index.data() for index in files] == ["only_a.jpg", "same.jpg"]
    assert all(index.data(FILE_ROLE) is True for index in files)
    assert [index.data(COUNTS_ROLE) for index in files] == [(1, None), (1, 1)]
    assert files[0].data(STATE_ROLE) == eng.STATE_ONLY_A
    assert w.kind_view.isExpanded(images)
    w.kind_view.setExpanded(images, False)
    assert not w.kind_view.isExpanded(images)

    w.set_tree_mode("folders")
    left, right = w.view.left_view, w.view.right_view
    expand_all_families(w)

    def visible(view):
        model, result = view.model(), []

        def walk(parent):
            for row in range(model.rowCount(parent)):
                index = model.index(row, 0, parent)
                result.append((index.data(), bool(index.data(FILE_ROLE))))
                if view.isExpanded(index):
                    walk(index)

        walk(QModelIndex())
        return result

    assert ("Images", False) in visible(left)
    assert ("only_a.jpg", True) in visible(left)
    assert ("—", True) in visible(right)


def test_files_are_listed_without_content_audit(qapp, tmp_path):
    """Déplié sans « Vérifier le contenu » : les noms restent visibles, en neutre."""
    from azimut.modules.scope.treeview import (
        AUDITED_ROLE, COUNTS_ROLE, FILE_ROLE, KIND_ROLE, STATE_ROLE, ComparisonTree,
    )

    root_a, root_b = tmp_path / "a", tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    (root_a / "ancien.jpg").write_bytes(b"photo")
    (root_b / "nouveau.jpg").write_bytes(b"photo")

    def images_and_files(tree):
        model = tree.kind_view.model()
        root = tree.kind_view.folder_index(".")
        images = next(model.index(row, 0, root) for row in range(model.rowCount(root))
                      if model.index(row, 0, root).data(KIND_ROLE) == eng.FILE_KIND_IMAGES)
        return images, [model.index(row, 0, images) for row in range(model.rowCount(images))]

    w = ComparisonTree()
    w.set_comparison(eng.compare(eng.scan_structure(root_a), eng.scan_structure(root_b)))
    images, _files = images_and_files(w)
    assert not w.kind_view.isExpanded(images)       # familles repliées par défaut
    w.kind_view.expand(images)                      # l'utilisateur ouvre la famille
    images, files = images_and_files(w)
    assert w.kind_view.isExpanded(images)
    assert [index.data() for index in files] == ["ancien.jpg", "nouveau.jpg"]
    assert [index.data(STATE_ROLE) for index in files] == [
        eng.STATE_ONLY_A, eng.STATE_ONLY_B]
    assert [index.data(COUNTS_ROLE) for index in files] == [(1, None), (None, 1)]
    assert all(index.data(FILE_ROLE) is True for index in files)
    assert all(index.data(AUDITED_ROLE) is False for index in files)
    assert images.data(STATE_ROLE) == eng.STATE_EQUAL      # les effectifs sont identiques

    # L'audit du contenu apparie les deux noms : une seule ligne neutre, aucun écart.
    w.set_comparison(compare_content(root_a, root_b))
    images, files = images_and_files(w)
    assert [index.data() for index in files] == ["ancien.jpg → nouveau.jpg"]
    assert all(index.data(AUDITED_ROLE) is True for index in files)
    assert all(index.data(STATE_ROLE) == eng.STATE_EQUAL for index in files)
    assert [index.data(COUNTS_ROLE) for index in files] == [(1, 1)]
    assert images.data(STATE_ROLE) == eng.STATE_EQUAL


def test_default_tree_opens_the_path_to_differing_files(qapp, tmp_path):
    """Une comparaison déplie d'emblée le chemin des écarts, pas les dossiers identiques."""
    from azimut.modules.scope.treeview import ComparisonTree

    root_a, root_b = tmp_path / "a", tmp_path / "b"
    for root in (root_a, root_b):
        (root / "Identique").mkdir(parents=True)
        (root / "Dossier" / "Sous").mkdir(parents=True)
        (root / "Identique" / "meme.jpg").write_bytes(b"identique")
    (root_a / "Dossier" / "Sous" / "seulement_mere.jpg").write_bytes(b"mere")

    w = ComparisonTree()
    try:
        w.set_comparison(eng.compare(eng.scan_structure(root_a), eng.scan_structure(root_b)))
        model = w.kind_view.model()
        for folder in (".", "Dossier", "Dossier/Sous"):
            assert w.kind_view.isExpanded(w.kind_view.folder_index(folder))
        images = model.category_items()[("Dossier/Sous", eng.FILE_KIND_IMAGES)]
        assert w.kind_view.isExpanded(images.index())
        assert [model.index(row, 0, images.index()).data()
                for row in range(model.rowCount(images.index()))] == ["seulement_mere.jpg"]
        # Les dossiers et familles sans écart restent repliés.
        assert not w.kind_view.isExpanded(w.kind_view.folder_index("Identique"))
        assert not w.kind_view.isExpanded(
            model.category_items()[("Identique", eng.FILE_KIND_IMAGES)].index())
        # La disposition parallèle, construite à la demande, ouvre le même chemin des deux côtés.
        w.set_tree_mode("folders")
        left = w.view.left_view
        assert left.isExpanded(left.folder_index("Dossier/Sous"))
        face = next(item for key, item in left.model().category_items().items()
                    if key.startswith("kind\x1fDossier/Sous\x1f"))
        assert left.isExpanded(face.index())
        w.set_tree_mode("kinds")

        # Mêmes effectifs mais contenu modifié : l'audit ouvre aussi la famille.
        root_c, root_d = tmp_path / "c", tmp_path / "d"
        for root in (root_c, root_d):
            (root / "Identique").mkdir(parents=True)
            (root / "Change").mkdir()
            (root / "Identique" / "meme.jpg").write_bytes(b"identique")
        (root_c / "Change" / "photo.jpg").write_bytes(b"mere")
        (root_d / "Change" / "photo.jpg").write_bytes(b"fille")
        w.set_comparison(compare_content(root_c, root_d))
        model = w.kind_view.model()
        assert w.kind_view.isExpanded(w.kind_view.folder_index("Change"))
        images = model.category_items()[("Change", eng.FILE_KIND_IMAGES)]
        assert w.kind_view.isExpanded(images.index())
        assert model.rowCount(images.index()) == 1
        assert not w.kind_view.isExpanded(w.kind_view.folder_index("Identique"))
        assert not w.kind_view.isExpanded(
            model.category_items()[("Identique", eng.FILE_KIND_IMAGES)].index())
    finally:
        w.close()


def test_content_toggle_keeps_the_family_open(qapp, tmp_path):
    """Cocher « Vérifier le contenu » ne referme pas la famille qu'on vient d'ouvrir."""
    from PySide6.QtTest import QTest

    from azimut.modules.scope import MODULE
    from azimut.modules.scope.treeview import AUDITED_ROLE, KIND_ROLE, STATE_ROLE
    from azimut.modules.scope.window import ScopeWindow

    root_a, root_b = tmp_path / "a", tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    (root_a / "ancien.jpg").write_bytes(b"photo")
    (root_b / "nouveau.jpg").write_bytes(b"photo")
    w = ScopeWindow(MODULE)
    try:
        s_a, s_b = hashed(root_a), hashed(root_b)
        w._cmp = eng.compare(s_a, s_b)                 # empreintes déjà disponibles
        w._render()

        def images():
            model = w.tree.kind_view.model()
            root = w.tree.kind_view.folder_index(".")
            return next(model.index(row, 0, root) for row in range(model.rowCount(root))
                        if model.index(row, 0, root).data(KIND_ROLE) == eng.FILE_KIND_IMAGES)

        family = images()
        assert not w.tree.kind_view.isExpanded(family)   # familles repliées par défaut
        w.tree.kind_view.expand(family)
        assert w.tree.kind_view.isExpanded(family)
        w.chk_content.setChecked(True)
        deadline = time.monotonic() + 5
        while (w._cmp is None or not w._cmp.compare_content or not w.chk_content.isEnabled()) \
                and time.monotonic() < deadline:
            QTest.qWait(10)
        family = images()
        assert w.tree.kind_view.isExpanded(family)
        files = [w.tree.kind_view.model().index(row, 0, family)
                 for row in range(w.tree.kind_view.model().rowCount(family))]
        assert [index.data() for index in files] == ["ancien.jpg → nouveau.jpg"]
        assert all(index.data(AUDITED_ROLE) is True for index in files)
        assert all(index.data(STATE_ROLE) == eng.STATE_EQUAL for index in files)

        # Retour au mode neutre : la famille reste ouverte, les noms redeviennent neutres.
        w.chk_content.setChecked(False)
        deadline = time.monotonic() + 5
        while (w._cmp is None or w._cmp.compare_content or not w.chk_content.isEnabled()) \
                and time.monotonic() < deadline:
            QTest.qWait(10)
        family = images()
        assert w.tree.kind_view.isExpanded(family)
        files = [w.tree.kind_view.model().index(row, 0, family)
                 for row in range(w.tree.kind_view.model().rowCount(family))]
        assert [index.data() for index in files] == ["ancien.jpg", "nouveau.jpg"]
        assert all(index.data(AUDITED_ROLE) is False for index in files)
    finally:
        w.close()


def test_parallel_view_lists_files_without_content_audit(qapp, tmp_path):
    """Face-à-face déplié sans audit : les deux côtés montrent les noms, en neutre."""
    from PySide6.QtCore import QModelIndex
    from azimut.modules.scope.treeview import (
        AUDITED_ROLE, FILE_ROLE, PRESENT_ROLE, ComparisonTree,
    )

    root_a, root_b = tmp_path / "a", tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    for name in ("same.jpg", "only_a.jpg"):
        (root_a / name).write_bytes(b"x")
    (root_b / "same.jpg").write_bytes(b"x")
    w = ComparisonTree()
    w.set_comparison(eng.compare(eng.scan_structure(root_a), eng.scan_structure(root_b)))
    w.set_tree_mode("folders")
    expand_all_families(w)

    def file_indexes(view):
        model, result = view.model(), []

        def walk(parent):
            for row in range(model.rowCount(parent)):
                index = model.index(row, 0, parent)
                if index.data(FILE_ROLE):
                    result.append(index)
                if view.isExpanded(index):
                    walk(index)

        walk(QModelIndex())
        return result

    left, right = file_indexes(w.view.left_view), file_indexes(w.view.right_view)
    assert [index.data() for index in left] == ["only_a.jpg", "same.jpg"]
    assert [index.data() for index in right] == ["—", "same.jpg"]
    assert [index.data(PRESENT_ROLE) for index in right] == [False, True]
    assert all(index.data(AUDITED_ROLE) is False for index in left + right)


def test_content_toggle_keeps_parallel_families_open(qapp, tmp_path):
    """En face-à-face aussi, cocher le contenu conserve les familles dépliées."""
    from PySide6.QtCore import QModelIndex
    from azimut.modules.scope.treeview import IS_CATEGORY_ROLE, KIND_ROLE, ComparisonTree

    root_a, root_b = tmp_path / "a", tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    (root_a / "ancien.jpg").write_bytes(b"photo")
    (root_b / "nouveau.jpg").write_bytes(b"photo")
    s_a, s_b = hashed(root_a), hashed(root_b)
    w = ComparisonTree()
    w.set_comparison(eng.compare(s_a, s_b))
    w.set_tree_mode("folders")
    expand_all_families(w)

    def images(view):
        model = view.model()
        for row in range(model.rowCount(QModelIndex())):
            folder = model.index(row, 0, QModelIndex())
            for child_row in range(model.rowCount(folder)):
                child = model.index(child_row, 0, folder)
                if child.data(IS_CATEGORY_ROLE) and child.data(KIND_ROLE) == eng.FILE_KIND_IMAGES:
                    return child
        raise AssertionError("famille Images absente")

    assert w.view.left_view.isExpanded(images(w.view.left_view))
    w.set_comparison(eng.compare(s_a, s_b, compare_content=True))
    assert w.view.left_view.isExpanded(images(w.view.left_view))
    assert w.view.right_view.isExpanded(images(w.view.right_view))


def test_parallel_view_honours_only_differences(qapp, tmp_path):
    """Le filtre « différences » retire aussi les familles et fichiers égaux en parallèle."""
    from PySide6.QtCore import QModelIndex
    from azimut.modules.scope.treeview import FILE_ROLE, ComparisonTree

    root_a, root_b = tmp_path / "a", tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    (root_a / "same.jpg").write_bytes(b"same")
    (root_b / "same.jpg").write_bytes(b"same")
    (root_a / "only_a.jpg").write_bytes(b"seulement mere")
    cmp = compare_content(root_a, root_b)
    w = ComparisonTree()
    w.set_comparison(cmp, only_differences=True)
    w.set_tree_mode("folders")
    expand_all_families(w)

    def files(view):
        model, result = view.model(), []

        def walk(parent):
            for row in range(model.rowCount(parent)):
                index = model.index(row, 0, parent)
                if index.data(FILE_ROLE):
                    result.append(index.data())
                if view.isExpanded(index):
                    walk(index)

        walk(QModelIndex())
        return result

    assert files(w.view.left_view) == ["only_a.jpg"]
    assert files(w.view.right_view) == ["—"]


def test_search_keeps_only_the_concerned_branches(qapp):
    """La recherche ne garde que les dossiers concernés, jamais leur sous-arbre entier."""
    from azimut.modules.scope.treeview import ComparisonTree
    a = eng.Structure(Path("/mere"), counts={
        ".": 0, "Divers": 1, "Voyage Japon": 0, "Voyage Japon/Jour 2": 1,
        "Voyage Japon/Jour 10": 1, "2023": 0, "2023/Été": 4, "2023/Hiver": 2})
    cmp = eng.compare(a, a)
    w = ComparisonTree()
    w.set_comparison(cmp)
    assert w.row_count() == 8

    w.set_search("ete")                                      # casse et accents ignorés
    assert w.folders() == [".", "2023", "2023/Été"]
    assert w.search_result_count() == 1

    w.set_search("JOUR")
    assert w.folders() == [".", "Voyage Japon", "Voyage Japon/Jour 2", "Voyage Japon/Jour 10"]
    assert w.search_result_count() == 2

    w.set_search("voya")                                     # « Jour 2 » et « Jour 10 » ne concernent pas le terme
    assert w.search_result_count() == 1
    assert w.folders() == [".", "Voyage Japon"]

    w.kind_view.setCurrentIndex(w.kind_view.folder_index("Voyage Japon"))
    w.set_search("o")                                       # chaque dossier concerné reste
    assert w.search_result_count() == 3
    assert w.folders() == [".", "Voyage Japon", "Voyage Japon/Jour 2", "Voyage Japon/Jour 10"]
    assert w._current_folder() == "Voyage Japon"           # la sélection survit à la frappe

    w.set_search("zzz")
    assert w.row_count() == 0 and w.search_no_match()
    assert w.stack.currentWidget() is w.empty
    assert "zzz" in w.empty.detail.text()
    assert "résultats affichés" not in w.empty.detail.text()   # la recherche couvre tout

    w.set_search("")
    assert w.stack.currentWidget() is w.active_view() and w.row_count() == 8
    # Les dossiers masqués par la recherche retrouvent leur dépliage d'origine.
    assert w.kind_view.isExpanded(w.kind_view.folder_index("Voyage Japon"))

    a2 = eng.Structure(Path("/m"), counts={".": 1, "same": 4, "diff": 3})
    b2 = eng.Structure(Path("/f"), counts={".": 1, "same": 4, "diff": 1})
    w.set_comparison(eng.compare(a2, b2), only_differences=True)
    w.set_search("same")                                     # un dossier identique reste trouvable
    assert w.folders() == [".", "same"] and w.row_count() == 2
    assert not w.search_no_match()


def test_search_finds_a_file_name(qapp, tmp_path):
    """La recherche ouvre la famille du fichier demandé, n'affiche que lui et rend l'état d'avant."""
    from azimut.modules.scope.treeview import FOLDER_ROLE, KIND_ROLE, ComparisonTree

    root_a, root_b = tmp_path / "a", tmp_path / "b"
    (root_a / "Divers").mkdir(parents=True)
    (root_b / "Divers").mkdir(parents=True)
    for root in (root_a, root_b):
        (root / "plage.jpg").write_bytes(b"x")
        (root / "montagne.jpg").write_bytes(b"x")
        (root / "Divers" / "montagne.jpg").write_bytes(b"x")
    count_cmp = eng.compare(eng.scan_structure(root_a), eng.scan_structure(root_b))
    w = ComparisonTree()
    w.set_comparison(count_cmp)

    def images():
        model = w.kind_view.model()
        root = model.index(0, 0)
        return next(model.index(row, 0, root) for row in range(model.rowCount(root))
                    if model.index(row, 0, root).data(KIND_ROLE) == eng.FILE_KIND_IMAGES)

    w.kind_view.expand(images())                            # famille ouverte avant la recherche
    w.set_search("PLAGE")
    assert w.folders() == ["."]                            # « Divers » ne contient aucun résultat
    assert w.search_result_count() == 1
    model = w.kind_view.model()
    family = images()
    assert w.kind_view.isExpanded(family)                   # le résultat est visible d'emblée
    assert [model.index(row, 0, family).data() for row in range(model.rowCount(family))] == [
        "plage.jpg"]

    w.set_search("divers")                                  # dossier trouvé : ses fichiers non concernés restent masqués
    assert w.folders() == [".", "Divers"]
    model = w.kind_view.model()
    root = model.index(0, 0)
    folder = next(model.index(row, 0, root) for row in range(model.rowCount(root))
                  if model.index(row, 0, root).data(FOLDER_ROLE) == "Divers")
    assert model.rowCount(folder) == 0

    w.set_search("")                                        # l'arbre entier revient, famille rouverte
    assert w.folders() == [".", "Divers"]
    assert w.kind_view.isExpanded(images())
    assert w.kind_view.model().rowCount(images()) == 2


def test_search_reaches_an_identical_folder_with_the_differences_filter(qapp, tmp_path):
    """La recherche couvre toute la comparaison, même avec « Seulement les différences »."""
    from azimut.modules.scope.treeview import FOLDER_ROLE, KIND_ROLE, ComparisonTree

    root_a, root_b = tmp_path / "a", tmp_path / "b"
    for root, extra in ((root_a, ("un.txt", "deux.txt")), (root_b, ("un.txt",))):
        (root / "Vacances").mkdir(parents=True)
        (root / "Vacances" / "plage.jpg").write_bytes(b"x")
        (root / "Travail").mkdir()
        for name in extra:
            (root / "Travail" / name).write_bytes(b"x")
    w = ComparisonTree()
    w.set_comparison(eng.compare(eng.scan_structure(root_a), eng.scan_structure(root_b)),
                     only_differences=True)
    assert "Vacances" not in w.folders()                    # le filtre seul écarte ce dossier identique

    w.set_search("plage")                                   # le fichier est pourtant bien présent
    assert w.folders() == [".", "Vacances"]
    assert w.search_result_count() == 1 and not w.search_no_match()
    model = w.kind_view.model()
    root = model.index(0, 0)
    vacances = next(model.index(row, 0, root) for row in range(model.rowCount(root))
                    if model.index(row, 0, root).data(FOLDER_ROLE) == "Vacances")
    images = next(model.index(row, 0, vacances) for row in range(model.rowCount(vacances))
                  if model.index(row, 0, vacances).data(KIND_ROLE) == eng.FILE_KIND_IMAGES)
    assert w.kind_view.isExpanded(images)
    assert [model.index(row, 0, images).data() for row in range(model.rowCount(images))] == [
        "plage.jpg"]


def test_search_opens_the_face_to_face_to_the_matching_file(qapp, tmp_path):
    """Face-à-face : la recherche ouvre les deux côtés jusqu'au fichier et masque le reste."""
    from PySide6.QtCore import QModelIndex

    from azimut.modules.scope.treeview import FILE_ROLE, ComparisonTree

    root_a, root_b = tmp_path / "a", tmp_path / "b"
    for root in (root_a, root_b):
        for folder in ("Voyage", "Divers"):
            (root / folder).mkdir(parents=True)
        for name in ("plage.jpg", "montagne.jpg"):
            (root / "Voyage" / name).write_bytes(b"x")
        (root / "Divers" / "plage.jpg").write_bytes(b"x")
    w = ComparisonTree()
    w.set_comparison(eng.compare(eng.scan_structure(root_a), eng.scan_structure(root_b)))
    w.set_search("plage")                                   # la vue par familles est active
    w.set_tree_mode("folders")                              # l'autre vue s'ouvre à la demande

    def visible_files(view):
        model, names = view.model(), []

        def walk(parent):
            for row in range(model.rowCount(parent)):
                index = model.index(row, 0, parent)
                if index.data(FILE_ROLE):
                    names.append(index.data())
                if view.isExpanded(index):
                    walk(index)

        walk(QModelIndex())
        return names

    assert w.folders() == [".", "Divers", "Voyage"]
    assert visible_files(w.view.left_view) == ["plage.jpg", "plage.jpg"]
    assert visible_files(w.view.right_view) == ["plage.jpg", "plage.jpg"]


def test_folder_view_puts_mother_left_and_daughter_right_in_parallel(qapp):
    """Vue détaillée : deux arbres face à face, même ligne pour les dossiers présents ou absents."""
    from PySide6.QtCore import QModelIndex, Qt

    from azimut.modules.scope.treeview import (
        COUNT_ROLE, FOLDER_ROLE, ComparisonTree,
    )

    a = eng.Structure(Path("/mere"), counts={
        ".": 1, "alpha": 2, "alpha/deep": 3, "only_a": 2, "only_a/child": 1})
    b = eng.Structure(Path("/fille"), counts={
        ".": 1, "alpha": 2, "alpha/deep": 1, "only_b": 3, "only_b/child": 2})
    w = ComparisonTree()
    w.set_comparison(eng.compare(a, b))
    w._toggle_tree_mode()
    left, right = w.view.left_view, w.view.right_view

    assert left.model().headerData(0, Qt.Orientation.Horizontal,
                                   Qt.ItemDataRole.DisplayRole) == "Mère"
    assert right.model().headerData(0, Qt.Orientation.Horizontal,
                                    Qt.ItemDataRole.DisplayRole) == "Fille"

    def visible(view):
        model, result = view.model(), []

        def walk(parent):
            for row in range(model.rowCount(parent)):
                index = model.index(row, 0, parent)
                result.append((index.data(FOLDER_ROLE), index.data(), index.data(COUNT_ROLE)))
                if view.isExpanded(index):
                    walk(index)

        walk(QModelIndex())
        return result

    assert w.active_view() is w.view
    left_rows, right_rows = visible(left), visible(right)
    expected = [".", "alpha", "alpha/deep", "only_a", "only_a/child", "only_b", "only_b/child"]
    assert [row[0] for row in left_rows] == expected
    assert [row[0] for row in right_rows] == expected         # mêmes lignes, y compris les absents
    assert [row[1] for row in left_rows if row[0] == "only_b"] == ["—"]
    assert [row[1] for row in right_rows if row[0] == "only_a"] == ["—"]
    assert [row[1] for row in left_rows if row[0] == "only_b/child"] == ["—"]
    assert [row[1] for row in right_rows if row[0] == "only_a/child"] == ["—"]
    assert [row[2] for row in left_rows if row[0] == "only_b"] == [None]
    assert [row[2] for row in right_rows if row[0] == "only_a"] == [None]
    assert [row[2] for row in left_rows if row[0] == "only_a"] == [2]
    assert [row[2] for row in right_rows if row[0] == "only_b"] == [3]

    # Déplier/replier d'un côté reproduit exactement l'état de l'autre.
    left_alpha, right_alpha = left.folder_index("alpha"), right.folder_index("alpha")
    left.setExpanded(left_alpha, False)
    assert not right.isExpanded(right_alpha)
    right.setExpanded(right_alpha, True)
    assert left.isExpanded(left_alpha)

    # La ligne courante est la même des deux côtés, même quand une des deux cases est vide.
    w.view.select_folder("only_a")
    assert left.currentIndex().data(FOLDER_ROLE) == "only_a"
    assert right.currentIndex().data(FOLDER_ROLE) == "only_a"
    assert right.currentIndex().data() == "—"

    w.collapse_all()
    assert w.row_count() == 1                                  # seule la racine reste visible
    w.expand_all()
    assert w.row_count() == len(expected)


def test_scope_display_control_chooses_the_only_layout(qapp):
    """L'affichage ne garde qu'un choix : arbre mélangé ou arbre parallèle."""
    from azimut.modules.scope import MODULE
    from azimut.modules.scope.window import DISPLAY_MIXED, DISPLAY_PARALLEL, ScopeWindow

    a = eng.Structure(Path("/mere"), counts={".": 1, "same": 2, "diff": 3})
    b = eng.Structure(Path("/fille"), counts={".": 1, "same": 2, "diff": 1})
    w = ScopeWindow(MODULE)
    try:
        w._cmp = eng.compare(a, b)
        w._render()
        qapp.processEvents()

        assert [w.layout_control.itemText(i) for i in range(w.layout_control.count())] == [
            "Mélangée", "Parallèle"]
        assert not hasattr(w, "style_control") and not hasattr(w, "table")

        w.layout_control.setCurrentIndex(w.layout_control.findData(DISPLAY_MIXED), animate=False)
        qapp.processEvents()
        assert w.tree.tree_mode() == "kinds"
        assert w.tree.stack.currentWidget() is w.tree.kind_view

        w.layout_control.setCurrentIndex(w.layout_control.findData(DISPLAY_PARALLEL), animate=False)
        qapp.processEvents()
        assert w.tree.tree_mode() == "folders"
        assert w.tree.stack.currentWidget() is w.tree.view
    finally:
        w.close()


def test_focus_mode_gives_the_tree_and_options_the_whole_screen(qapp):
    """« Plein écran » (F11) replie la préparation : l'arbre et les options remplissent l'écran."""
    from PySide6.QtTest import QTest
    from azimut.modules.scope import MODULE
    from azimut.modules.scope.window import ScopeWindow

    counts_a = {".": 1, **{f"d{i}": 1 for i in range(20)}}
    counts_b = {".": 1, **{f"d{i}": 2 for i in range(20)}}
    cmp = eng.compare(eng.Structure(Path("/mere"), counts=counts_a),
                      eng.Structure(Path("/fille"), counts=counts_b))
    w = ScopeWindow(MODULE)
    try:
        w.resize(1100, 760)
        w.show()
        qapp.processEvents()
        w._set_focus_mode(True)                   # sans comparaison : rien à agrandir
        assert not w._focus_mode
        w._on_done(cmp)
        QTest.qWait(30)
        w.log_dock.show()
        qapp.processEvents()

        w.btn_focus.click()
        qapp.processEvents()
        QTest.qWait(30)
        assert w._focus_mode and w.isFullScreen()
        assert w._folders_card.isHidden() and w.header.isHidden()
        # La barre d'actions reste : progression, copie et export ; Annuler n'apparaît qu'en traitement.
        assert (w.action_bar.isVisible() and w.copy_button.isVisible()
                and w.export_button.isVisible() and w.cancel_button.isHidden())
        assert w._options_card.isVisible() and w.tree.isVisible()
        assert w.log_dock.isHidden()              # le journal ne mange pas le plein écran
        assert w.lbl_content_note.isHidden()      # la note longue reste dans l'infobulle
        assert w.btn_focus.text() == "Quitter le plein écran"
        # L'arbre prend la hauteur restante et l'onglet n'ajoute pas de défilement extérieur.
        assert w.tree.minimumHeight() > 300
        assert w.scroll.verticalScrollBar().maximum() == 0

        w._set_focus_mode(False)
        qapp.processEvents()
        assert not w.isFullScreen() and not w._focus_mode
        assert w._folders_card.isVisible() and w.action_bar.isVisible() and w.header.isVisible()
        assert not w.log_dock.isHidden()          # le journal retrouve son état
        assert w.lbl_content_note.isVisible()     # la note détaillée revient hors plein écran
        assert w.btn_focus.text() == "Plein écran"
    finally:
        w.close()


def test_focus_mode_in_azimut_expands_the_tree_inside_the_app(qapp):
    """Dans un onglet Azimut, l'arbre prend tout l'onglet sans mettre la fenêtre en plein écran."""
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QMainWindow, QTabWidget
    from azimut.modules.scope import MODULE
    from azimut.modules.scope.window import ScopeWindow

    cmp = eng.compare(eng.Structure(Path("/mere"), counts={".": 1, "a": 2}),
                      eng.Structure(Path("/fille"), counts={".": 1, "a": 1}))
    host = QMainWindow()
    tabs = QTabWidget()
    host.setCentralWidget(tabs)
    w = ScopeWindow(MODULE)
    w.set_embedded(True)
    tabs.addTab(w, "Scope")
    host.resize(1200, 800)
    host.show()
    qapp.processEvents()
    try:
        w._on_done(cmp)
        QTest.qWait(30)
        size = host.size()
        w.btn_focus.click()
        qapp.processEvents()
        QTest.qWait(30)
        assert w._focus_mode
        # La fenêtre Azimut reste dans son état : ni plein écran ni redimensionnée.
        assert not host.isFullScreen() and not host.isMaximized()
        assert host.size() == size
        # Seul le chrome du module est replié : l'arbre remplit l'onglet.
        assert w.header.isHidden() and w.toolbar.isHidden() and w.menuBar().isHidden()
        assert w._options_card.isVisible() and w.action_bar.isVisible()
        assert w.scroll.verticalScrollBar().maximum() == 0

        w.btn_focus.click()
        qapp.processEvents()
        assert not w._focus_mode and not host.isFullScreen()
        assert w.header.isVisible()
        assert w.toolbar.isHidden()                # l'onglet Azimut garde sa barre masquée

        # Fermer l'onglet pendant le mode ne touche pas à la fenêtre hôte.
        w.btn_focus.click()
        qapp.processEvents()
        QTest.qWait(30)
        assert w._focus_mode and not host.isFullScreen()
        w.close()
        qapp.processEvents()
        assert not w._focus_mode and not host.isFullScreen()
    finally:
        host.close()
        w.close()


def test_leaving_full_screen_with_the_window_manager_does_not_reenter_it(qapp):
    """Une sortie de plein écran venue de l'extérieur replie le mode sans le rouvrir."""
    from PySide6.QtTest import QTest
    from azimut.modules.scope import MODULE
    from azimut.modules.scope.window import ScopeWindow

    cmp = eng.compare(eng.Structure(Path("/mere"), counts={".": 1, "a": 2}),
                      eng.Structure(Path("/fille"), counts={".": 1, "a": 1}))
    w = ScopeWindow(MODULE)
    try:
        w.showFullScreen()
        qapp.processEvents()
        assert w.isFullScreen()                    # plein écran choisi avant le mode
        w._on_done(cmp)
        QTest.qWait(30)
        w.btn_focus.click()
        qapp.processEvents()
        QTest.qWait(30)
        assert w._focus_mode and w.isFullScreen()

        w.showNormal()                             # comme un raccourci du gestionnaire de fenêtres
        qapp.processEvents()
        QTest.qWait(30)
        assert not w._focus_mode and not w.isFullScreen()
        assert w.header.isVisible() and w.action_bar.isVisible()
    finally:
        w.close()


def test_explicit_exit_always_returns_to_a_normal_window(qapp):
    """Même entré depuis un plein écran, « Quitter le plein écran » rend une vraie fenêtre."""
    from PySide6.QtTest import QTest
    from azimut.modules.scope import MODULE
    from azimut.modules.scope.window import ScopeWindow

    cmp = eng.compare(eng.Structure(Path("/mere"), counts={".": 1, "a": 2}),
                      eng.Structure(Path("/fille"), counts={".": 1, "a": 1}))
    w = ScopeWindow(MODULE)
    try:
        w.showFullScreen()
        qapp.processEvents()
        assert w.isFullScreen()
        w._on_done(cmp)
        QTest.qWait(30)
        w.btn_focus.click()
        qapp.processEvents()
        assert w._focus_mode and w.isFullScreen()

        w.btn_focus.click()
        qapp.processEvents()
        QTest.qWait(30)
        assert not w._focus_mode and not w.isFullScreen()
        assert w.header.isVisible() and w.action_bar.isVisible()
    finally:
        w.close()


def test_f11_and_escape_drive_the_focus_mode(qapp):
    """Les raccourcis annoncés fonctionnent : F11 entre, Échap sort (hors analyse)."""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from azimut.modules.scope import MODULE
    from azimut.modules.scope.window import ScopeWindow

    cmp = eng.compare(eng.Structure(Path("/mere"), counts={".": 1, "a": 2}),
                      eng.Structure(Path("/fille"), counts={".": 1, "a": 1}))
    w = ScopeWindow(MODULE)
    try:
        w.show()
        qapp.processEvents()
        w._on_done(cmp)
        QTest.qWait(30)
        assert not w._focus_mode

        w.tree.kind_view.setFocus()
        QTest.keyClick(w, Qt.Key.Key_F11)
        qapp.processEvents()
        QTest.qWait(30)
        assert w._focus_mode and w.isFullScreen()
        assert w._options_card.isVisible() and w.tree.isVisible()

        QTest.keyClick(w, Qt.Key.Key_Escape)
        qapp.processEvents()
        QTest.qWait(30)
        assert not w._focus_mode and not w.isFullScreen()
        assert w.header.isVisible()
    finally:
        w.close()


def test_focus_groups_actions_and_filters_left_of_the_summary(qapp):
    """Plein écran : actions en haut à gauche, filtres dessous, résumé à droite sur toute la hauteur."""
    from PySide6.QtCore import QPoint
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QMainWindow, QTabWidget
    from azimut.modules.scope import MODULE
    from azimut.modules.scope.window import ScopeWindow

    class Host(QMainWindow):
        def __init__(self, width: int) -> None:
            super().__init__()
            self._width = width

        def showFullScreen(self) -> None:      # écran hors bureau : taille d'essai fixe
            self.resize(self._width, 800)

    cmp = eng.compare(eng.Structure(Path("/mere"), counts={".": 1, "a": 2}),
                      eng.Structure(Path("/fille"), counts={".": 1, "a": 1}))
    for width, mode in ((2560, "single"), (1440, "compact2")):
        host = Host(width)
        tabs = QTabWidget()
        host.setCentralWidget(tabs)
        w = ScopeWindow(MODULE)
        w.set_embedded(True)
        tabs.addTab(w, "Scope")
        host.resize(width, 800)
        host.show()
        qapp.processEvents()
        try:
            w._on_done(cmp)
            QTest.qWait(30)
            w.btn_focus.click()
            qapp.processEvents()
            QTest.qWait(60)

            assert w._focus_mode and w._focus_two_columns
            assert w._filter_mode == mode
            top = w._focus_top
            assert w._options_card.parent() is top and w.tree.sources.parent() is top
            assert w.tree.header_area.isHidden()
            action = w.action_bar.mapTo(top, QPoint(0, 0))
            options = w._options_card.mapTo(top, QPoint(0, 0))
            sources = w.tree.sources.mapTo(top, QPoint(0, 0))
            # Colonne de gauche : les actions au-dessus des filtres.
            assert action.y() < options.y()
            assert action.x() == options.x()
            assert w.action_bar.width() == w._options_card.width()
            # Colonne de droite : le résumé occupe toute la hauteur des deux blocs.
            assert action.x() + w.action_bar.width() <= sources.x()
            assert sources.y() == action.y()
            assert sources.y() + w.tree.sources.height() >= options.y() + w._options_card.height()
            assert w.tree.sources.width() >= w.tree.sources.minimumSizeHint().width()
            # La grille et le bouton de sortie restent dans le viewport.
            assert top.width() <= w.scroll.viewport().width()
            focus_right = w.btn_focus.mapTo(
                w.scroll.viewport(), QPoint(w.btn_focus.width(), 0)).x()
            assert focus_right <= w.scroll.viewport().width()

            if mode == "compact2":
                title = w._options_card.title_label
                assert title is not None and title.isVisible()
                # Les métriques de police peuvent faire préférer le titre au-dessus
                # des filtres ; quand il tient en ligne, il précède les cases.
                if w._filter_title_inline:
                    assert title.parent() is w._filters_compact2
                    assert title.x() < w.chk_diff.x()

            w.btn_focus.click()
            qapp.processEvents()
            QTest.qWait(30)
            assert not w._focus_mode and w._filter_mode == "wide"
            assert not w._filter_title_inline
            assert w._focus_two_columns is None
            assert w.tree.sources.parent() is w.tree.header_area
            assert w.tree.header_area.isVisible()
            assert w._options_card.parent() is w.scroll.widget()
            assert w._options_card.title_label is not None
            assert w._options_card.title_label.parent() is w._options_card
            assert w._options_card.title_label.isVisible()
        finally:
            host.close()
            w.close()


def test_focus_puts_all_filters_on_one_row_when_wide_enough(qapp):
    """Assez large : titre, cases, types, recherche et disposition tiennent sur une ligne."""
    from PySide6.QtCore import QPoint
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QMainWindow, QTabWidget
    from azimut.modules.scope import MODULE
    from azimut.modules.scope.window import ScopeWindow

    class Host(QMainWindow):
        def showFullScreen(self) -> None:
            self.resize(2560, 800)

    cmp = eng.compare(eng.Structure(Path("/mere"), counts={".": 1, "a": 2}),
                      eng.Structure(Path("/fille"), counts={".": 1, "a": 1}))
    host = Host()
    tabs = QTabWidget()
    host.setCentralWidget(tabs)
    w = ScopeWindow(MODULE)
    w.set_embedded(True)
    tabs.addTab(w, "Scope")
    host.setFixedSize(2560, 800)
    host.show()
    qapp.processEvents()
    try:
        w._on_done(cmp)
        QTest.qWait(30)
        w.btn_focus.click()
        qapp.processEvents()
        QTest.qWait(60)

        assert w._focus_mode and w._focus_two_columns
        assert w._filter_mode == "single" and w._filter_title_inline
        title = w._options_card.title_label
        assert title is not None and title.parent() is w._filters_single
        top = w._focus_top
        assert w._options_card.parent() is top and w.tree.sources.parent() is top
        action = w.action_bar.mapTo(top, QPoint(0, 0))
        options = w._options_card.mapTo(top, QPoint(0, 0))
        sources = w.tree.sources.mapTo(top, QPoint(0, 0))
        assert action.y() < options.y()
        assert action.x() + w.action_bar.width() <= sources.x()
        assert sources.y() == action.y()
        assert sources.y() + w.tree.sources.height() >= options.y() + w._options_card.height()
        assert w.tree.sources.width() >= w.tree.sources.minimumSizeHint().width()
        assert top.width() <= w.scroll.viewport().width()
        # Tous les contrôles partagent la même ligne et restent dans l'ordre.
        controls = (title, w.chk_diff, w.chk_content, w.type_button, w.search, w._display_row)
        centers = {widget.mapTo(w._filters_single, widget.rect().center()).y()
                   for widget in controls}
        assert max(centers) - min(centers) <= 2
        xs = [widget.mapTo(w._filters_single, QPoint(0, 0)).x() for widget in controls]
        assert xs == sorted(xs)
    finally:
        w.close()
        host.close()
        qapp.processEvents()


def test_focus_falls_back_to_stacked_filters_when_zoom_leaves_no_room(qapp):
    """À 960 px et 150 %, les filtres repassent au-dessus pour garder la sortie visible."""
    import sys

    from PySide6.QtCore import QPoint
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QMainWindow, QTabWidget
    from azimut.modules.scope import MODULE
    from azimut.modules.scope.window import ScopeWindow
    from azimut.ui.theme import ThemeManager

    class Host(QMainWindow):
        def showFullScreen(self) -> None:
            self.resize(1600, 900)

    manager = ThemeManager.instance()
    previous_zoom = manager.zoom()
    manager.set_zoom(1.5)
    cmp = eng.compare(eng.Structure(Path("/mere"), counts={".": 1, "a": 2}),
                      eng.Structure(Path("/fille"), counts={".": 1, "a": 1}))
    host = Host()
    tabs = QTabWidget()
    host.setCentralWidget(tabs)
    w = ScopeWindow(MODULE)
    w.set_embedded(True)
    tabs.addTab(w, "Scope")
    errors: list[BaseException] = []
    previous_hook = sys.excepthook
    sys.excepthook = lambda _etype, exc, _tb: errors.append(exc)
    try:
        # Un vrai écran de 960 px : le mode doit se replier dès l'entrée, sans
        # passer par une fenêtre large redimensionnée après coup.
        host.setFixedSize(960, 800)
        host.show()
        qapp.processEvents()
        w._on_done(cmp)
        QTest.qWait(30)
        w.btn_focus.click()
        qapp.processEvents()
        QTest.qWait(60)
        assert w._focus_mode
        assert not w._focus_two_columns
        assert w.width() <= 960
        top = w._focus_top
        assert w._options_card.parent() is top and w.tree.sources.parent() is top
        assert w._filter_mode in ("compact2", "compact3")
        action = w.action_bar.mapTo(top, QPoint(0, 0))
        options = w._options_card.mapTo(top, QPoint(0, 0))
        sources = w.tree.sources.mapTo(top, QPoint(0, 0))
        assert action.y() < options.y() < sources.y()
        assert top.width() <= w.scroll.viewport().width()
        focus_right = w.btn_focus.mapTo(
            w.scroll.viewport(), QPoint(w.btn_focus.width(), 0)).x()
        assert focus_right <= w.scroll.viewport().width()
        assert w.scroll.verticalScrollBar().maximum() == 0
        # Le minimum est volontairement relâché pendant le plein écran.
        assert w.minimumWidth() < 1440

        w.btn_focus.click()
        qapp.processEvents()
        assert not w._focus_mode and w._focus_two_columns is None
        assert w.tree.sources.parent() is w.tree.header_area
        assert w._options_card.parent() is w.scroll.widget()
        assert w.minimumWidth() >= 520
    finally:
        host.close()
        host.deleteLater()
        qapp.processEvents()
        QTest.qWait(40)
        sys.excepthook = previous_hook
        manager.set_zoom(previous_zoom)
    assert not errors


def test_focus_picks_the_shortest_layout_that_fits_beside_the_summary(qapp):
    """À 1900 px, le résumé reste à droite des filtres à 100 % et à 150 %, jamais empilé."""
    from PySide6.QtCore import QPoint
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QMainWindow, QTabWidget
    from azimut.modules.scope import MODULE
    from azimut.modules.scope.window import ScopeWindow
    from azimut.ui.theme import ThemeManager

    class Host(QMainWindow):
        def showFullScreen(self) -> None:
            self.resize(1200, 800)

    manager = ThemeManager.instance()
    previous_zoom = manager.zoom()
    cmp = eng.compare(eng.Structure(Path("/mere"), counts={".": 1, "a": 2}),
                      eng.Structure(Path("/fille"), counts={".": 1, "a": 1}))
    try:
        for zoom in (1.0, 1.5):
            manager.set_zoom(zoom)
            host = Host()
            tabs = QTabWidget()
            host.setCentralWidget(tabs)
            w = ScopeWindow(MODULE)
            w.set_embedded(True)
            tabs.addTab(w, "Scope")
            try:
                host.setFixedSize(1900, 800)
                host.show()
                qapp.processEvents()
                w._on_done(cmp)
                QTest.qWait(30)
                w.btn_focus.click()
                qapp.processEvents()
                QTest.qWait(60)

                assert w._focus_mode and w._focus_two_columns
                assert w._filter_mode in ("single", "compact2", "compact3")
                top = w._focus_top
                assert w._options_card.parent() is top and w.tree.sources.parent() is top
                action = w.action_bar.mapTo(top, QPoint(0, 0))
                options = w._options_card.mapTo(top, QPoint(0, 0))
                sources = w.tree.sources.mapTo(top, QPoint(0, 0))
                assert action.y() < options.y()
                assert action.x() + w.action_bar.width() <= sources.x()
                assert sources.y() == action.y()
                assert sources.y() + w.tree.sources.height() >= options.y() + w._options_card.height()
                assert top.width() <= w.scroll.viewport().width()
                focus_right = w.btn_focus.mapTo(
                    w.scroll.viewport(), QPoint(w.btn_focus.width(), 0)).x()
                assert focus_right <= w.scroll.viewport().width()
            finally:
                w.close()
                host.close()
                qapp.processEvents()
    finally:
        manager.set_zoom(previous_zoom)


def test_scope_search_expands_and_collapses_empty(qapp):
    from PySide6.QtTest import QTest
    from azimut.modules.scope import MODULE
    from azimut.modules.scope.window import ScopeWindow
    from azimut.ui.controls import SearchField

    cmp = eng.compare(eng.Structure(Path("/mere"), counts={".": 1, "a": 2}),
                      eng.Structure(Path("/fille"), counts={".": 1, "a": 1}))
    w = ScopeWindow(MODULE)
    try:
        w._cmp = cmp
        w._render()
        w.resize(1100, 760)
        w.show()
        qapp.processEvents()
        search = w.search
        assert isinstance(search, SearchField)
        w.chk_diff.setFocus()
        search.collapse(animate=False)
        qapp.processEvents()
        assert not search.is_expanded()
        assert search.width() == search.collapsed_width()
        w._focus_search()
        qapp.processEvents()
        assert search.hasFocus() and search.is_expanded()
        QTest.qWait(SearchField.EXPAND_MS + 60)
        qapp.processEvents()
        assert search.width() == search.expanded_width()
        QTest.keyClicks(search, "a")
        assert search.text() == "a"
        w._clear_search()
        qapp.processEvents()
        QTest.qWait(SearchField.EXPAND_MS + 60)
        qapp.processEvents()
        assert search.text() == "" and not search.is_expanded()
        assert search.width() == search.collapsed_width()
    finally:
        w.close()


def test_scope_search_expanded_fits_a_narrow_window(qapp):
    from PySide6.QtTest import QTest
    from azimut.modules.scope import MODULE
    from azimut.modules.scope.window import ScopeWindow
    from azimut.ui.controls import SearchField

    cmp = eng.compare(eng.Structure(Path("/mere"), counts={".": 1, "a": 2}),
                      eng.Structure(Path("/fille"), counts={".": 1, "a": 1}))
    w = ScopeWindow(MODULE)
    try:
        w._cmp = cmp
        w._render()
        w.resize(880, 760)
        w.show()
        qapp.processEvents()
        search = w.search
        assert isinstance(search, SearchField)
        w.chk_diff.setFocus()
        search.collapse(animate=False)
        qapp.processEvents()
        search.expand(focus=True, animate=False)
        qapp.processEvents()
        assert search.is_expanded()
        assert search.collapsed_width() < search.width() < search.expanded_width()
        right = search.mapTo(w, search.rect().topRight()).x()
        assert right <= w.width()
        card_right = w._options_card.mapTo(w, w._options_card.rect().topRight()).x()
        assert right <= card_right
        # Agrandir la fenêtre rend la largeur complète au champ.
        w.resize(1100, 760)
        QTest.qWait(40)
        qapp.processEvents()
        assert search.width() == search.expanded_width()
    finally:
        w.close()


def test_scope_swap_button_is_ghost_until_both_folders_are_set(qapp, tmp_path):
    """Le symbole d'échange reste grisé tant que les deux zones n'ont pas de dossier."""
    from PySide6.QtGui import QIcon
    from azimut.modules.scope import MODULE
    from azimut.modules.scope.window import ScopeWindow
    from azimut.ui.theme import token

    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    win = ScopeWindow(MODULE)
    try:
        assert not win.btn_swap.isEnabled() and win.btn_swap.property("kind") == "ghost"
        win.field_a.set_path(str(a))
        assert not win.btn_swap.isEnabled() and win.btn_swap.property("kind") == "ghost"
        win.field_b.set_path(str(b))
        assert win.btn_swap.isEnabled() and win.btn_swap.property("kind") == "secondary"
        disabled = win.btn_swap.icon().pixmap(18, 18, QIcon.Mode.Disabled).toImage()
        colours = {disabled.pixelColor(x, y).name()
                   for y in range(disabled.height()) for x in range(disabled.width())
                   if disabled.pixelColor(x, y).alpha()}
        assert token("muted") in colours
        win.field_b.set_path(str(a))                  # même dossier : rien à échanger
        assert not win.btn_swap.isEnabled() and win.btn_swap.property("kind") == "ghost"
        win.field_b.set_path(str(b))
        assert win.btn_swap.isEnabled() and win.btn_swap.property("kind") == "secondary"
        win._worker = object()                       # traitement en cours
        try:
            win.busyChanged.emit(True)
            assert not win.btn_swap.isEnabled() and win.btn_swap.property("kind") == "ghost"
        finally:
            win._worker = None
            win.busyChanged.emit(False)
        assert win.btn_swap.isEnabled() and win.btn_swap.property("kind") == "secondary"
        win.field_b.clear()
        assert not win.btn_swap.isEnabled() and win.btn_swap.property("kind") == "ghost"
    finally:
        win.close()
        win.deleteLater()
        qapp.processEvents()


def test_scope_swap_icon_follows_the_theme(qapp):
    """L'icône d'échange est régénérée avec l'encre du thème après une bascule."""
    from azimut.modules.scope import MODULE
    from azimut.modules.scope.window import ScopeWindow
    from azimut.ui.theme import ThemeManager, palette

    def icon_colours(button):
        image = button.icon().pixmap(18, 18).toImage()
        return {image.pixelColor(x, y).name()
                for y in range(image.height()) for x in range(image.width())
                if image.pixelColor(x, y).alpha()}

    manager = ThemeManager.instance()
    previous = manager.appearance()
    manager.set_theme("dark")                  # applique déjà palette et feuille de style
    win = ScopeWindow(MODULE)
    try:
        assert palette("dark")["text"] in icon_colours(win.btn_swap)
        manager.set_theme("light")
        qapp.processEvents()
        assert palette("light")["text"] in icon_colours(win.btn_swap)
        assert palette("dark")["text"] not in icon_colours(win.btn_swap)
    finally:
        win.close()
        win.deleteLater()
        qapp.processEvents()
        manager.set_theme(previous)


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_scope_embedded_leaves_the_host_background_visible(qapp, theme):
    """Les vides laissent voir l'hôte et la carte garde la surface commune, dans les deux thèmes."""
    from PySide6.QtCore import QPoint
    from PySide6.QtGui import QColor, QFont, QPainter, QPalette
    from PySide6.QtWidgets import QWidget
    from azimut.modules.scope import MODULE
    from azimut.modules.scope.window import ScopeWindow
    from azimut.ui import neumorphism as neu
    from azimut.ui.theme import ThemeManager, palette

    class ColorHost(QWidget):
        def paintEvent(self, _event):  # noqa: N802 - API Qt
            painter = QPainter(self)
            painter.fillRect(self.rect(), QColor("#ff00ff"))
            painter.end()

    manager = ThemeManager.instance()
    previous = manager.appearance()
    # Ce test applique le thème à toute l'application : on mémorise police, palette et
    # feuille de style pour les rendre ensuite, sinon les tests suivants héritent de la
    # police embarquée et de la feuille de style Azimut.
    previous_font = QFont(qapp.font())
    previous_palette = QPalette(qapp.palette())
    previous_stylesheet = qapp.styleSheet()
    previous_app, previous_base_font = manager._app, manager._base_font
    manager.set_theme(theme)
    manager.apply(qapp)
    host = ColorHost()
    host.resize(1000, 800)
    host.show()
    win = ScopeWindow(MODULE)
    win.set_embedded(True)
    win.setParent(host)
    win.resize(host.size())
    win.show()
    qapp.processEvents()
    try:
        card = win._folders_card
        action = win.action_bar
        points = (
            card.mapTo(host, QPoint(-6, 8)),                 # marge gauche de la carte
            card.mapTo(host, QPoint(8, card.height() + 4)),  # entre la carte et les actions
            action.mapTo(host, QPoint(8, action.height() + 4)),  # entre actions et filtres
        )
        image = host.grab().toImage()
        assert all(image.pixelColor(point).name() == "#ff00ff" for point in points)
        card_point = card.mapTo(host, QPoint(card.width() - 12, card.height() - 12))
        if neu.is_active():
            # En Neumorphism la face est en retrait de la bande d'ombre : on la sonde
            # au cœur pour vérifier qu'elle reste opaque et garde les tons Neu.
            tok = neu.tokens()
            card_point = card.mapTo(host, QPoint(card.width() - 40, card.height() - 40))
            colour = image.pixelColor(card_point)
            assert colour.alpha() == 255
            assert any(
                max(abs(colour.red() - QColor(tok[name]).red()),
                    abs(colour.green() - QColor(tok[name]).green()),
                    abs(colour.blue() - QColor(tok[name]).blue())) <= 16
                for name in ("neu_top", "neu_base", "neu_bottom"))
        else:
            assert image.pixelColor(card_point).name() == palette(theme)["surface"]
    finally:
        win.close()
        win.deleteLater()
        host.close()
        host.deleteLater()
        qapp.processEvents()
        manager.set_theme(previous)
        # set_theme réapplique via apply() : on rend aussi les références internes du
        # gestionnaire pour qu'un set_zoom() ultérieur n'applique pas le thème au qapp.
        manager._app, manager._base_font = previous_app, previous_base_font
        qapp.setStyleSheet(previous_stylesheet)
        qapp.setPalette(previous_palette)
        qapp.setFont(previous_font)
        qapp.processEvents()


def test_scope_tree_arrows_follow_reading_direction(qapp, tmp_path):
    """Les flèches Scope se retournent à chaud en RTL, y compris la flèche mère → fille."""
    from PySide6.QtCore import Qt
    from azimut.modules.scope.treeview import ComparisonTree
    from azimut.ui import icons

    a, b = tree(tmp_path / "a", {".": 1}), tree(tmp_path / "b", {".": 2})
    cmp = eng.compare(eng.scan_structure(a), eng.scan_structure(b))
    panel = ComparisonTree()
    try:
        panel.set_comparison(cmp)
        assert icons.icon_name(panel.btn_previous.icon()) == "arrow-left"
        assert icons.icon_name(panel.btn_next.icon()) == "arrow-right"

        def arrow_mass() -> float:
            image = panel._arrow.pixmap().toImage()
            points = [(x, y) for x in range(image.width()) for y in range(image.height())
                      if image.pixelColor(x, y).alpha() > 40]
            return sum(x for x, _y in points) / len(points)

        right_arrow = arrow_mass()
        panel.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        qapp.processEvents()
        assert icons.icon_name(panel.btn_previous.icon()) == "arrow-right"
        assert icons.icon_name(panel.btn_next.icon()) == "arrow-left"
        left_arrow = arrow_mass()
        assert left_arrow < right_arrow
    finally:
        panel.close()


def test_parallel_tree_chevron_click_mirrors_in_rtl(qapp, tmp_path):
    """En RTL, un clic sur le chevron peint à droite de la ligne la replie."""
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtTest import QTest
    from azimut.modules.scope.treeview import ComparisonTree

    a = tree(tmp_path / "a", {".": 1, "sub": 1})
    b = tree(tmp_path / "b", {".": 1, "sub": 2})
    cmp = eng.compare(eng.scan_structure(a), eng.scan_structure(b))
    panel = ComparisonTree()
    try:
        panel.set_comparison(cmp)
        panel.set_tree_mode("folders")
        panel.resize(700, 500)
        panel.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        panel.show()
        qapp.processEvents()
        panel.expand_all()
        qapp.processEvents()
        view = panel.view.left_view
        index = view.model().folder_index("sub")
        assert index.isValid() and view.model().rowCount(index) > 0
        view.scrollTo(index)
        qapp.processEvents()
        rect = view.visualRect(index)
        assert view.isExpanded(index)
        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton,
                         pos=QPoint(rect.right() - 8, rect.center().y()))
        qapp.processEvents()
        assert not view.isExpanded(index)
    finally:
        panel.close()


def test_source_panel_text_aligns_to_the_reading_side(qapp):
    """Le nom et les totaux restent collés au côté de lecture, même en texte arabe."""
    from PySide6.QtCore import Qt
    from azimut.modules.scope.treeview import _SourcePanel

    panel = _SourcePanel("Titre", "muted")
    try:
        panel.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        panel.name.set_full_text("mere")
        panel.totals.setText("2 sous-dossiers · 4 fichiers")
        qapp.processEvents()
        for label in (panel.name, panel.totals):
            flags = label.alignment()
            assert flags & Qt.AlignmentFlag.AlignRight and flags & Qt.AlignmentFlag.AlignAbsolute
        panel.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
        qapp.processEvents()
        for label in (panel.name, panel.totals):
            flags = label.alignment()
            assert flags & Qt.AlignmentFlag.AlignLeft and flags & Qt.AlignmentFlag.AlignAbsolute
    finally:
        panel.close()


def test_empty_state_mirrors_its_content_in_rtl(qapp):
    """L'état vide vide place son icône, son titre et son détail du côté de lecture."""
    from PySide6.QtCore import Qt
    from azimut.modules.scope.treeview import _EmptyState

    state = _EmptyState()
    try:
        state.set_message("Aucune comparaison", "Choisissez deux dossiers à comparer.")
        state.resize(700, 320)
        state.show()
        state.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        qapp.processEvents()
        assert state.icon.geometry().center().x() > state.width() * 0.75
        assert state.title.geometry().right() > state.width() - 30
        assert state.detail.geometry().right() > state.width() - 30
        state.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
        qapp.processEvents()
        assert state.icon.geometry().center().x() < state.width() * 0.25
        assert state.title.geometry().left() < 30
        assert state.detail.geometry().left() < 30
    finally:
        state.close()


def test_focus_timer_does_not_fire_after_the_tab_is_destroyed(qapp):
    """Fermer juste après l'entrée en plein écran ne doit pas toucher un arbre détruit."""
    import sys

    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QMainWindow, QTabWidget
    from azimut.modules.scope import MODULE
    from azimut.modules.scope.window import ScopeWindow

    errors: list[BaseException] = []
    previous_hook = sys.excepthook
    sys.excepthook = lambda _etype, exc, _tb: errors.append(exc)
    host = QMainWindow()
    tabs = QTabWidget()
    host.setCentralWidget(tabs)
    w = ScopeWindow(MODULE)
    w.set_embedded(True)
    tabs.addTab(w, "Scope")
    try:
        host.resize(1200, 820)
        host.show()
        qapp.processEvents()
        w._on_done(eng.compare(eng.Structure(Path("/mere"), counts={".": 1, "a": 2}),
                              eng.Structure(Path("/fille"), counts={".": 1, "a": 1})))
        QTest.qWait(30)
        w.btn_focus.click()
        # Aucune boucle d'événements entre le clic et la destruction : le minuteur
        # 0 ms est encore en attente quand l'arbre et son onglet disparaissent.
        host.close()
        host.deleteLater()
        qapp.processEvents()
        QTest.qWait(80)
    finally:
        sys.excepthook = previous_hook
    assert not errors


def test_scan_treats_windows_junction_as_link(tmp_path, monkeypatch):
    from azimut.modules.scope import engine as scope_engine

    base = tmp_path / "base"
    (base / "real").mkdir(parents=True)
    (base / "real" / "a.jpg").write_bytes(b"x")
    (base / "junction").mkdir()
    (base / "junction" / "hidden.jpg").write_bytes(b"y")
    (base / "cloud").mkdir()
    (base / "cloud" / "c.jpg").write_bytes(b"z")
    monkeypatch.setattr(scope_engine, "is_junction", lambda p: Path(p).name == "junction")
    result = scope_engine.scan_structure(base)
    assert result.files == 2
    assert "junction" in result.links.get(".", ())
    assert "junction" not in result.paths and "cloud" in result.paths


def test_scope_open_revalidates_symlink_targets(qapp, tmp_path, monkeypatch):
    from azimut.modules.scope.treeview import ComparisonTree

    opened: list[Path] = []

    class Desktop:
        @staticmethod
        def openUrl(url) -> bool:
            opened.append(Path(url.toLocalFile()))
            return True

    monkeypatch.setattr("azimut.modules.scope.treeview.QDesktopServices", Desktop)
    evil = tmp_path / "evil.desktop"
    evil.write_text("[Desktop Entry]\nExec=x\n", encoding="utf-8")
    link = tmp_path / "photo.jpg"
    try:
        link.symlink_to(evil)
    except OSError:
        pytest.skip("liens symboliques indisponibles")
    tree = ComparisonTree()
    try:
        tree._open_file(str(link))
        assert opened[-1].resolve() == tmp_path.resolve()
        real = tmp_path / "real.jpg"
        real.write_bytes(b"image")
        link.unlink()
        link.symlink_to(real)
        tree._open_file(str(link))
        assert opened[-1].resolve() == real.resolve()
    finally:
        tree.close()
