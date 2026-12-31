"""Tests de l'accélérateur Rust optionnel (azimut._native) et de son repli Python."""
from __future__ import annotations

import errno
import hashlib
import os
import random
import struct
import sys
import threading
from pathlib import Path

import pytest

from azimut.core import native
from azimut.core.imagehash import read_dimensions
from azimut.launcher import selftest
from azimut.modules.dedup import engine as dedup_engine
from azimut.modules.dedup.model import FileItem
from azimut.modules.scope import engine as scope_engine


def _native_or_skip():
    module = native.load()
    if module is None:
        pytest.skip("extension Rust absente (python native/build.py)")
    return module


def _data(size: int, seed: int = 7) -> bytes:
    return random.Random(seed).randbytes(size)


def _normalize(result):
    clusters, singles, largest = result
    return ({frozenset(cluster) for cluster in clusters}, set(singles), largest)


def test_azimut_sans_native_desactive_extension(monkeypatch):
    monkeypatch.setenv("AZIMUT_SANS_NATIVE", "1")
    assert native.load() is None


def test_extension_expose_les_fonctions_attendues():
    module = _native_or_skip()
    for name in native.REQUIRED_FUNCTIONS:
        assert callable(getattr(module, name))
    assert module.API_VERSION == native.REQUIRED_API_VERSION


@pytest.mark.parametrize("size", [0, 1, 65_537, 2_500_000])
def test_blake2b_et_full_digest_egal_hashlib(tmp_path, monkeypatch, size):
    data = _data(size, seed=size)
    path = tmp_path / "fichier.bin"
    path.write_bytes(data)
    expected = hashlib.blake2b(data, digest_size=32).hexdigest()
    if native.load() is not None:
        assert dedup_engine.full_digest(path) == expected
        assert scope_engine.full_digest(path) == expected
    with monkeypatch.context() as patch:
        patch.setattr(native, "load", lambda: None)
        assert dedup_engine.full_digest(path) == expected
        assert scope_engine.full_digest(path) == expected


@pytest.mark.parametrize("use_native", [True, False])
def test_full_digest_annulation_retourne_none(tmp_path, monkeypatch, use_native):
    if use_native:
        _native_or_skip()
    else:
        monkeypatch.setattr(native, "load", lambda: None)
    path = tmp_path / "gros.bin"
    path.write_bytes(_data(3 * 1024 * 1024 + 17))
    calls = {"count": 0}

    def cancel() -> bool:
        calls["count"] += 1
        return calls["count"] >= 2

    assert dedup_engine.full_digest(path, cancel) is None
    calls["count"] = 0
    assert scope_engine.full_digest(path, cancel) is None
    assert dedup_engine.full_digest(path, lambda: True) is None
    assert scope_engine.full_digest(path, lambda: True) is None


def _reference_quick(data: bytes) -> tuple[str, bool]:
    size = len(data)
    limit = dedup_engine.QUICK_LIMIT
    sample = dedup_engine.SAMPLE
    if size <= limit:
        return hashlib.blake2b(data, digest_size=32).hexdigest(), True
    digest = hashlib.blake2b(size.to_bytes(8, "little"), digest_size=16)
    digest.update(data[:sample])
    middle = max(0, size // 2 - sample // 2)
    digest.update(data[middle:middle + sample])
    end = max(0, size - sample)
    digest.update(data[end:end + sample])
    return digest.hexdigest(), False


@pytest.mark.parametrize("size", [0, 1, 1000, dedup_engine.QUICK_LIMIT,
                                  dedup_engine.QUICK_LIMIT + 1, 300_000, 2_500_000])
def test_quick_digest_natif_et_repli_identiques(tmp_path, monkeypatch, size):
    data = _data(size, seed=size)
    path = tmp_path / "photo.bin"
    path.write_bytes(data)
    expected = _reference_quick(data)
    if native.load() is not None:
        module = native.load()
        with open(path, "rb") as handle:
            digest, full = module.quick_digest(
                handle, size, dedup_engine.QUICK_LIMIT, dedup_engine.SAMPLE)
        assert (digest, full) == expected
        assert dedup_engine.quick_digest(path, size) == expected
    with monkeypatch.context() as patch:
        patch.setattr(native, "load", lambda: None)
        assert dedup_engine.quick_digest(path, size) == expected


def _random_hashes(count: int, seed: int) -> list[int]:
    rng = random.Random(seed)
    hashes: list[int] = []
    base = rng.getrandbits(64)
    for index in range(count):
        if index % 5 == 0:
            base = rng.getrandbits(64)
        draw = rng.random()
        if draw < 0.35:
            value = base ^ rng.getrandbits(rng.choice([1, 2, 3]))
        elif draw < 0.45:
            value = base
        else:
            value = rng.getrandbits(64)
        if value in (0, (1 << 64) - 1):
            value ^= 0x1234
        hashes.append(value)
    return hashes


@pytest.mark.parametrize("tolerance", [0, 1, 3, 7])
@pytest.mark.parametrize("case", ["empty", "single", "duplicates", "random", "clustered"])
def test_similar_groups_natif_egale_repli(tolerance, case):
    module = _native_or_skip()
    if case == "empty":
        hashes: list[int] = []
    elif case == "single":
        hashes = [0x123456789ABCDEF0]
    elif case == "duplicates":
        hashes = [0xABCDEF0123456789, 0xABCDEF0123456789, 1, 1, 2]
    elif case == "random":
        hashes = _random_hashes(120, seed=tolerance * 100 + 1)
    else:
        base = 0xAAAAAAAAAAAAAAAA
        hashes = [base, base ^ 1, base ^ 3, base ^ 7, base ^ 0xFFFF, base ^ (1 << 40),
                  base ^ (1 << 40) ^ 3, 0x1111, 0x1111]
    order = list(range(len(hashes)))
    random.Random(42 + tolerance).shuffle(order)
    hooks = dedup_engine.Hooks()
    reference = _normalize(dedup_engine._similar_clusters_python(hashes, tolerance, order, hooks))
    result = _normalize(module.similar_groups(hashes, tolerance, order, None))
    assert result == reference


def test_similar_groups_gros_paquet_bk_tree_egale_repli():
    module = _native_or_skip()
    hashes = [((index + 1) << 16) | 0xBEEF for index in range(300)]
    hashes += [0x10000 * 1000 + 1, 0x10000 * 1000 + 3]
    order = list(range(len(hashes)))
    hooks = dedup_engine.Hooks()
    reference = _normalize(dedup_engine._similar_clusters_python(hashes, 3, order, hooks))
    assert reference[2] >= 300
    assert _normalize(module.similar_groups(hashes, 3, order, None)) == reference


def _pairwise_oracle(hashes: list[int], tolerance: int, order: list[int]):
    """Référence indépendante : toutes les paires à distance <= tolérance, puis grappes en étoile."""
    count = len(hashes)
    parent = list(range(count))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    for left in range(count):
        for right in range(left + 1, count):
            if (hashes[left] ^ hashes[right]).bit_count() <= tolerance:
                root_left, root_right = find(left), find(right)
                if root_left != root_right:
                    parent[root_right] = root_left
    components: dict[int, list[int]] = {}
    for index in range(count):
        components.setdefault(find(index), []).append(index)
    rank = {index: position for position, index in enumerate(order)}
    clusters: set[frozenset[int]] = set()
    singles: set[int] = set()
    for component in components.values():
        pending = set(component)
        for anchor in sorted(component, key=rank.__getitem__):
            if anchor not in pending:
                continue
            cluster = [index for index in pending
                       if (hashes[index] ^ hashes[anchor]).bit_count() <= tolerance]
            if len(cluster) >= 2:
                clusters.add(frozenset(cluster))
            elif cluster:
                singles.add(cluster[0])
            pending.difference_update(cluster)
    return clusters, singles


def _grouping_result(result):
    clusters, singles, _largest = result
    return {frozenset(cluster) for cluster in clusters}, set(singles)


@pytest.mark.parametrize("tolerance", [1, 2, 3])
def test_similar_groups_oracle_grands_ensembles_et_doublons(tolerance):
    """Paquet > 256 et composante > 256 avec empreintes dupliquées : oracle par paires."""
    module = _native_or_skip()
    shared = [((index + 1) << 16) | 0xBEEF for index in range(300)]
    hashes = shared + shared[:60] + [0x10000 * 1000 + 1, 0x10000 * 1000 + 3]
    order = list(range(len(hashes)))
    random.Random(tolerance).shuffle(order)
    hooks = dedup_engine.Hooks()
    oracle = _pairwise_oracle(hashes, tolerance, order)
    python_full = _normalize(dedup_engine._similar_clusters_python(hashes, tolerance, order, hooks))
    native_full = _normalize(module.similar_groups(hashes, tolerance, order, None))
    assert _grouping_result(python_full) == oracle
    assert _grouping_result(native_full) == oracle
    assert native_full == python_full


def test_similar_groups_fuzz_natif_repli_oracle():
    module = _native_or_skip()
    hooks = dedup_engine.Hooks()
    for seed in range(12):
        rng = random.Random(1000 + seed)
        count = rng.choice([0, 1, 2, 5, 30, 80])
        tolerance = seed % 8
        hashes = _random_hashes(count, seed=seed)
        order = list(range(count))
        rng.shuffle(order)
        oracle = _pairwise_oracle(hashes, tolerance, order)
        assert _grouping_result(
            dedup_engine._similar_clusters_python(hashes, tolerance, order, hooks)) == oracle, seed
        assert _grouping_result(
            module.similar_groups(hashes, tolerance, order, None)) == oracle, seed


def test_similar_groups_valide_arguments_et_annulation():
    module = _native_or_skip()
    with pytest.raises(ValueError):
        module.similar_groups([1, 2], 8)
    with pytest.raises(ValueError):
        module.similar_groups([1, 2], 3, [0, 0])

    def stop() -> None:
        raise dedup_engine.ScanCancelled()

    with pytest.raises(dedup_engine.ScanCancelled):
        module.similar_groups([1, 2, 3], 1, None, check=stop)


def test_similar_groups_annulation_pendant_un_grand_paquet():
    module = _native_or_skip()
    hashes = [((index + 1) << 16) | 0xBEEF for index in range(400)]
    calls = {"count": 0}

    def stop_after_first() -> None:
        calls["count"] += 1
        if calls["count"] >= 2:
            raise dedup_engine.ScanCancelled()

    with pytest.raises(dedup_engine.ScanCancelled):
        module.similar_groups(hashes, 3, None, stop_after_first)
    assert calls["count"] == 2


def test_similar_groups_limite_les_rappels_temporels():
    import time

    module = _native_or_skip()
    rng = random.Random(42)
    hashes = [rng.getrandbits(64) for _ in range(4000)]
    calls = {"count": 0}

    def check() -> None:
        calls["count"] += 1

    start = time.monotonic()
    module.similar_groups(hashes, 3, None, check)
    elapsed_ms = (time.monotonic() - start) * 1000.0
    assert calls["count"] >= 1
    assert calls["count"] <= 2 + elapsed_ms / 20 + 3


def test_find_similar_groups_meme_resultat_natif_et_repli(tmp_path, monkeypatch):
    _native_or_skip()
    names = ["a.jpg", "b.jpg", "c.jpg", "d.jpg", "e.jpg"]
    hashes = {"a.jpg": 0x10, "b.jpg": 0x11, "c.jpg": 0x13,
              "d.jpg": 0x20, "e.jpg": 0x20}
    sizes = {"a.jpg": 200, "b.jpg": 300, "c.jpg": 100, "d.jpg": 50, "e.jpg": 60}
    items = [FileItem(tmp_path / name, "A", tmp_path, sizes[name], 1.0) for name in names]

    def mapped(_fn, batch, _label):
        return [(hashes[Path(it.path).name], 10, 10) for it in batch]

    def run() -> tuple[set[frozenset[str]], set[str]]:
        hooks = dedup_engine.Hooks(map_parallel=mapped)
        remaining, similar = dedup_engine.find_similar_groups(
            [], items, dedup_engine.ScanOptions(folder_a=tmp_path, similar=True, tolerance=1),
            hooks, dedup_engine.ScanStats())
        return ({frozenset(item.name for item in group) for group in similar},
                {item.name for item in remaining})

    with_native = run()
    assert with_native == ({frozenset({"a.jpg", "b.jpg", "c.jpg"}),
                            frozenset({"d.jpg", "e.jpg"})}, set())
    with monkeypatch.context() as patch:
        patch.setattr(native, "load", lambda: None)
        assert run() == with_native


def test_selftest_signale_l_accelerateur(monkeypatch):
    monkeypatch.delenv("AZIMUT_SANS_NATIVE", raising=False)
    info = selftest._check_native()
    assert isinstance(info["available"], bool)
    if native.load() is not None:
        assert info["available"] is True and str(info["file"]).endswith((".so", ".pyd"))
    else:
        assert info["available"] is False and info["file"] is None
    monkeypatch.setenv("AZIMUT_SANS_NATIVE", "1")
    assert selftest._check_native() == {"available": False, "file": None}


def _quick_reference_for(data: bytes, limit: int, sample: int) -> tuple[str, bool]:
    size = len(data)
    if size <= limit:
        return hashlib.blake2b(data, digest_size=32).hexdigest(), True
    digest = hashlib.blake2b(size.to_bytes(8, "little"), digest_size=16)
    digest.update(data[:sample])
    middle = max(0, size // 2 - sample // 2)
    digest.update(data[middle:middle + sample])
    end = max(0, size - sample)
    digest.update(data[end:end + sample])
    return digest.hexdigest(), False


@pytest.mark.parametrize("size", [0, 1, 50, dedup_engine.QUICK_LIMIT - 1,
                                  dedup_engine.QUICK_LIMIT, dedup_engine.QUICK_LIMIT + 1, 300_000])
@pytest.mark.parametrize("workers", [0, 1, 4])
def test_digest_files_full_et_quick_identiques_aux_replis(tmp_path, size, workers):
    _native_or_skip()
    data = _data(size, seed=size + 11)
    path = tmp_path / f"fichier_{size}.bin"
    path.write_bytes(data)
    expected_full = hashlib.blake2b(data, digest_size=32).hexdigest()
    assert native.digest_batch([path], "full", workers=workers) == [(expected_full, True, None)]
    digest, full = _quick_reference_for(data, dedup_engine.QUICK_LIMIT, dedup_engine.SAMPLE)
    assert native.digest_batch([path], "quick", [size], limit=dedup_engine.QUICK_LIMIT,
                               sample=dedup_engine.SAMPLE, workers=workers) == [(digest, full, None)]
    if size:
        tiny, tiny_full = _quick_reference_for(data, 16, 4)
        assert native.digest_batch([path], "quick", (size,), limit=16, sample=4,
                                   workers=workers) == [(tiny, tiny_full, None)]


def test_digest_files_ordre_doublons_et_vides(tmp_path):
    module = _native_or_skip()
    first = tmp_path / "a.bin"
    second = tmp_path / "b.bin"
    first.write_bytes(b"alpha")
    second.write_bytes(b"beta")
    assert native.digest_batch([], "full") == []
    assert native.digest_batch([], "quick") == []
    with pytest.raises(ValueError):
        native.digest_batch([], "inconnu")
    results = native.digest_batch([second, first, second], "full", workers=8)
    assert [item[0] for item in results] == [
        hashlib.blake2b(b"beta", digest_size=32).hexdigest(),
        hashlib.blake2b(b"alpha", digest_size=32).hexdigest(),
        hashlib.blake2b(b"beta", digest_size=32).hexdigest(),
    ]
    assert native.digest_batch([os.fsencode(first)], "full") == [
        (hashlib.blake2b(b"alpha", digest_size=32).hexdigest(), True, None)]
    with pytest.raises(ValueError):
        native.digest_batch([first], "inconnu")
    with pytest.raises(ValueError):
        native.digest_batch([first], "quick")
    with pytest.raises(ValueError):
        native.digest_batch([first, second], "quick", [1])
    with pytest.raises(ValueError):
        module.digest_files([str(first), str(second)], "full", [1])
    assert native.digest_batch(["nom\x00impossible"], "full") is None


def test_digest_files_erreurs_par_fichier(tmp_path):
    module = _native_or_skip()
    good = tmp_path / "bon.bin"
    good.write_bytes(b"contenu")
    missing = tmp_path / "absent.bin"
    folder = tmp_path / "dossier"
    folder.mkdir()
    paths: list[Path] = [missing, folder, good]
    link = tmp_path / "lien.bin"
    try:
        link.symlink_to(good)
        paths.append(link)
    except (OSError, NotImplementedError):
        link = None
    fifo = None
    if hasattr(os, "mkfifo"):
        fifo = tmp_path / "tube.bin"
        os.mkfifo(fifo)
        paths.append(fifo)
    results = native.digest_batch(paths, "full", workers=4)
    by_path = dict(zip(paths, results, strict=True))
    digest, full, error = by_path[missing]
    assert digest is None and full is False
    assert isinstance(error, OSError) and error.errno == errno.ENOENT
    assert missing.name in str(error)
    digest, full, error = by_path[folder]
    assert digest is None and full is False and isinstance(error, OSError)
    assert str(error) == f"n'est pas un fichier régulier : {folder}"
    if link is not None:
        digest, full, error = by_path[link]
        assert digest is None and full is False and isinstance(error, OSError)
        assert str(error) == f"lien symbolique refusé : {link}"
        for call in (lambda: dedup_engine.quick_digest(link, 7),
                     lambda: dedup_engine.full_digest(link),
                     lambda: scope_engine.full_digest(link)):
            with pytest.raises(OSError) as info:
                call()
            assert str(info.value) == f"lien symbolique refusé : {link}"
    if fifo is not None:
        digest, full, error = by_path[fifo]
        assert digest is None and full is False and isinstance(error, OSError)
        assert str(error) == f"n'est pas un fichier régulier : {fifo}"
        for call in (lambda: dedup_engine.quick_digest(fifo, 1),
                     lambda: dedup_engine.full_digest(fifo),
                     lambda: scope_engine.full_digest(fifo)):
            with pytest.raises(OSError) as info:
                call()
            assert "n'est pas un fichier régulier" in str(info.value)
    assert by_path[good] == (
        hashlib.blake2b(b"contenu", digest_size=32).hexdigest(), True, None)
    # Appel direct de l'extension : mêmes engagements, y compris tailles incohérentes.
    with pytest.raises(ValueError):
        module.digest_files([str(missing), str(good)], "quick", [1])


@pytest.mark.skipif(os.name != "posix" or getattr(os, "geteuid", lambda: 1)() == 0,
                    reason="permissions POSIX non vérifiables (root ou Windows)")
def test_digest_files_fichier_sans_droit_de_lecture(tmp_path):
    _native_or_skip()
    path = tmp_path / "prive.bin"
    path.write_bytes(b"secret")
    path.chmod(0)
    try:
        digest, full, error = native.digest_batch([path], "full")[0]
    finally:
        path.chmod(0o600)
    assert digest is None and full is False
    assert isinstance(error, PermissionError)


def test_digest_files_travaille_meme_si_l_extension_est_absente(monkeypatch):
    monkeypatch.setattr(native, "load", lambda: None)
    assert native.digest_batch(["peu importe"], "full") is None


@pytest.mark.skipif(sys.platform != "win32", reason="codes Win32 traduits vers errno")
def test_digest_files_windows_traduit_les_codes_win32(tmp_path):
    _native_or_skip()
    missing = tmp_path / "dossier_absent" / "absent.bin"
    digest, full, error = native.digest_batch([missing], "full")[0]
    assert digest is None and full is False
    assert isinstance(error, FileNotFoundError)
    assert error.errno == errno.ENOENT
    assert missing.name in str(error)


def test_pair_visual_images_parite_et_cas_limites(monkeypatch):
    module = _native_or_skip()
    rng = random.Random(20261218)

    def signature() -> scope_engine.ImageSignature:
        return scope_engine.ImageSignature(
            rng.getrandbits(64), rng.choice([0, 1, 10, 100, 1000, 7]),
            rng.choice([0, 1, 10, 100, 1000, 13]))

    for trial in range(150):
        names_a = [f"img{rng.randrange(20)}_{i}.jpg" for i in range(rng.randrange(0, 12))]
        names_b = [f"img{rng.randrange(20)}_{i}.jpg" for i in range(rng.randrange(0, 12))]
        sigs_a = {name: signature() for name in names_a}
        sigs_b = {name: signature() for name in names_b}
        if trial % 3 == 0 and sigs_a and sigs_b:
            base = next(iter(sigs_a.values()))
            for offset, name in enumerate(names_b[:3]):
                sigs_b[name] = scope_engine.ImageSignature(
                    base.dhash ^ (offset % 4), base.width + offset, base.height)
        expected = scope_engine._visual_pairs_python(sigs_a, sigs_b)
        got = scope_engine._visual_pairs(sigs_a, sigs_b)
        assert got == expected and list(got) == list(expected)

    uniform = (1 << 64) - 1
    sigs_a = {"uniform0.jpg": scope_engine.ImageSignature(0, 100, 100),
              "uniform1.jpg": scope_engine.ImageSignature(uniform, 100, 100),
              "flat.jpg": scope_engine.ImageSignature(0x123456789ABCDEF0, 100, 0),
              "ok.jpg": scope_engine.ImageSignature(0x5555555555555555, 0, 10)}
    sigs_b = {name: scope_engine.ImageSignature(sig.dhash, sig.width, sig.height)
              for name, sig in sigs_a.items()}
    expected = scope_engine._visual_pairs_python(sigs_a, sigs_b)
    assert scope_engine._visual_pairs(sigs_a, sigs_b) == expected
    assert list(scope_engine._visual_pairs(sigs_a, sigs_b)) == ["ok.jpg"]
    with monkeypatch.context() as patch:
        patch.setattr(native, "load", lambda: None)
        assert scope_engine._visual_pairs(sigs_a, sigs_b) == expected
    weird_a = {"neg.jpg": scope_engine.ImageSignature(-1, 10, 10)}
    weird_b = {"neg.jpg": scope_engine.ImageSignature(-1, 10, 10)}
    assert scope_engine._visual_pairs(weird_a, weird_b) == scope_engine._visual_pairs_python(
        weird_a, weird_b)

    base = 0x123456789ABCDEF0
    assert module.pair_visual_images([base], [100], [100], [base ^ 0b1111], [100], [100],
                                     tolerance=3) == []
    assert module.pair_visual_images([base], [100], [100], [base ^ 0b1111], [100], [100],
                                     tolerance=4) == [(0, 0)]
    assert module.pair_visual_images([base], [100], [100], [base], [100], [102],
                                     tolerance=3, aspect_tolerance=0.01) == []
    assert module.pair_visual_images([base], [100], [100], [base], [100], [101],
                                     tolerance=3, aspect_tolerance=0.01) == [(0, 0)]
    assert module.pair_visual_images([base], [100], [100], [base ^ 1, base], [100, 100],
                                     [100, 100], order_b=[1, 0], tolerance=3) == [(0, 1)]
    with pytest.raises(ValueError):
        module.pair_visual_images([1], [1], [], [1], [1], [1])
    with pytest.raises(ValueError):
        module.pair_visual_images([1], [1], [1], [1], [1], [1], tolerance=65)
    with pytest.raises(ValueError):
        module.pair_visual_images([1], [1], [1], [1], [1], [1], aspect_tolerance=-0.1)
    with pytest.raises(ValueError):
        module.pair_visual_images([1], [1], [1], [1], [1], [1], aspect_tolerance=float("nan"))
    with pytest.raises(ValueError):
        module.pair_visual_images([1], [1], [1], [1], [1], [1], order_a=[0, 0])
    with pytest.raises(ValueError):
        module.pair_visual_images([1], [1], [1], [1], [1], [1], order_b=[1])
    calls = {"count": 0}

    def stop() -> None:
        calls["count"] += 1
        if calls["count"] >= 2:
            raise RuntimeError("stop")

    with pytest.raises(RuntimeError):
        module.pair_visual_images([base], [100], [100], [base], [100], [100], check=stop)
    assert calls["count"] == 2


def test_pair_visual_images_index_16bits_et_noeuds_morts(monkeypatch):
    module = _native_or_skip()
    rng = random.Random(20261229)
    base = 0x0123456789ABCDEF
    sigs_a: dict[str, scope_engine.ImageSignature] = {}
    sigs_b: dict[str, scope_engine.ImageSignature] = {}
    for index in range(25):
        sigs_b[f"b_{index:03}.jpg"] = scope_engine.ImageSignature(base ^ (index % 4), 100, 100)
    for index in range(25, 256):
        sigs_b[f"b_{index:03}.jpg"] = scope_engine.ImageSignature(
            rng.getrandbits(64), 100, 100)
    for index in range(35):
        sigs_a[f"a_{index:03}.jpg"] = scope_engine.ImageSignature(base ^ (index % 4), 100, 100)
    for index in range(35, 270):
        sigs_a[f"a_{index:03}.jpg"] = scope_engine.ImageSignature(
            rng.getrandbits(64), 100, 100)
    names_a = list(sigs_a)
    names_b = list(sigs_b)
    values_a = [sigs_a[name] for name in names_a]
    values_b = [sigs_b[name] for name in names_b]
    order_a = sorted(range(len(names_a)), key=lambda idx: (scope_engine._natural_key(names_a[idx]), names_a[idx]))
    order_b = sorted(range(len(names_b)), key=lambda idx: (scope_engine._natural_key(names_b[idx]), names_b[idx]))
    for tolerance in range(8):
        with monkeypatch.context() as patch:
            patch.setattr(scope_engine, "VISUAL_HASH_TOLERANCE", tolerance)
            expected = scope_engine._visual_pairs_python(sigs_a, sigs_b)
        pairs = module.pair_visual_images(
            [sig.dhash for sig in values_a], [sig.width for sig in values_a],
            [sig.height for sig in values_a],
            [sig.dhash for sig in values_b], [sig.width for sig in values_b],
            [sig.height for sig in values_b], order_a, order_b,
            tolerance=tolerance)
        got = {names_a[idx_a]: names_b[idx_b] for idx_a, idx_b in pairs}
        assert got == expected, tolerance


@pytest.mark.skipif(os.name != "posix", reason="noms de fichiers binaires POSIX")
def test_chemins_non_utf8_passent_par_le_repli(tmp_path):
    _native_or_skip()
    a = tmp_path / "A"
    a.mkdir()
    raw_root = os.fsencode(str(a))
    try:
        for raw_name in (b"x\xff.bin", b"y\xff.bin"):
            fd = os.open(os.path.join(raw_root, raw_name), os.O_WRONLY | os.O_CREAT, 0o600)
            os.write(fd, b"same-bytes")
            os.close(fd)
    except OSError:
        pytest.skip("système de fichiers sans noms binaires")
    bad = Path(os.fsdecode(os.path.join(raw_root, b"x\xff.bin")))
    assert native.digest_batch([bad], "full") is None
    assert dedup_engine.quick_digest(bad, 10) == (
        hashlib.blake2b(b"same-bytes", digest_size=32).hexdigest(), True)
    assert dedup_engine.full_digest(bad) == hashlib.blake2b(b"same-bytes", digest_size=32).hexdigest()
    res = dedup_engine.scan(dedup_engine.ScanOptions(folder_a=a, exact=True, similar=False, live=False,
                                        find_modified=False), dedup_engine.Hooks())
    assert res.stats.unreadable == 0
    assert any(len(group.items) == 2 for group in res.groups)


def test_dedup_fichier_disparu_avant_hachage_natif_et_repli(tmp_path, monkeypatch):
    _native_or_skip()
    real_build = dedup_engine.build_inventory

    def run(use_native: bool) -> tuple[str, list[tuple[str, str]], int]:
        a = tmp_path / ("A_natif" if use_native else "A_repli")
        a.mkdir()
        (a / "bon.bin").write_bytes(b"same-bytes")
        victim = a / "disparu.bin"
        victim.write_bytes(b"same-bytes")
        logs: list[tuple[str, str]] = []

        def build(options, hooks, stats):
            items = real_build(options, hooks, stats)
            victim.unlink()
            return items

        with monkeypatch.context() as patch:
            patch.setattr(dedup_engine, "build_inventory", build)
            if not use_native:
                patch.setattr(native, "load", lambda: None)
            res = dedup_engine.scan(dedup_engine.ScanOptions(folder_a=a, exact=True, similar=False, live=False,
                                                find_modified=False),
                                    dedup_engine.Hooks(log=lambda lv, tx: logs.append((lv, tx))))
        summary = tuple(sorted(sorted(item.name for item in group.items) for group in res.groups))
        return str(summary), logs, res.stats.unreadable

    native_result = run(True)
    fallback_result = run(False)
    assert native_result[0] == fallback_result[0] == "()"
    assert native_result[2] == fallback_result[2] == 1
    assert any("Fichier illisible, ignoré :" in tx and "disparu.bin" in tx
               for lv, tx in native_result[1] if lv == "WARN")
    assert any("Fichier illisible, ignoré :" in tx and "disparu.bin" in tx
               for lv, tx in fallback_result[1] if lv == "WARN")


def test_dedup_lots_natifs_progression_parite_et_gros_fichiers(tmp_path, monkeypatch):
    _native_or_skip()
    a = tmp_path / "A"
    a.mkdir()
    duplicate = _data(200 * 1024, seed=5)
    (a / "dup1.bin").write_bytes(duplicate)
    (a / "dup2.bin").write_bytes(duplicate)
    for index in range(66):
        (a / f"u{index:02d}.bin").write_bytes(_data(100, seed=index))
    real_batch = native.digest_batch
    calls: list[tuple[str, int]] = []
    events: list[tuple[int, int, str]] = []

    def spy(paths, mode, sizes=None, **kwargs):
        calls.append((mode, len(paths)))
        return real_batch(paths, mode, sizes, **kwargs)

    options = dedup_engine.ScanOptions(folder_a=a, exact=True, similar=False, live=False, find_modified=False)
    with monkeypatch.context() as patch:
        patch.setattr(native, "digest_batch", spy)
        res = dedup_engine.scan(options, dedup_engine.Hooks(
            progress=lambda done, total, label: events.append((done, total, label))))
    assert any(len(group.items) == 2 for group in res.groups)
    assert calls and all(count <= dedup_engine.DIGEST_BATCH_FILES for _mode, count in calls)
    assert sum(count for mode, count in calls if mode == "quick") == 68
    assert any(mode == "full" and count == 2 for mode, count in calls)
    quick_events = [ev for ev in events if ev[2] == dedup_engine.PHASE_QUICK]
    full_events = [ev for ev in events if ev[2] == dedup_engine.PHASE_FULL]
    assert [done for done, _total, _label in quick_events] == sorted(
        done for done, _total, _label in quick_events)
    assert quick_events[-1] == (68, 68, dedup_engine.PHASE_QUICK)
    assert full_events[-1] == (2, 2, dedup_engine.PHASE_FULL)
    with monkeypatch.context() as patch:
        patch.setattr(native, "load", lambda: None)
        fallback = dedup_engine.scan(options, dedup_engine.Hooks())
    assert sorted(sorted(item.name for item in group.items) for group in res.groups) == \
        sorted(sorted(item.name for item in group.items) for group in fallback.groups)
    assert res.stats.scanned == fallback.stats.scanned
    assert res.stats.unreadable == fallback.stats.unreadable

    big = tmp_path / "grands"
    big.mkdir()
    size = dedup_engine.DIGEST_BATCH_BYTES + 1024
    for name in ("a.bin", "b.bin"):
        with open(big / name, "wb") as handle:
            handle.truncate(size)
    calls.clear()
    with monkeypatch.context() as patch:
        patch.setattr(native, "digest_batch", spy)
        big_res = dedup_engine.scan(dedup_engine.ScanOptions(
            folder_a=big, exact=True, similar=False, live=False, find_modified=False),
            dedup_engine.Hooks())
    # Lot rapide : même les gros fichiers lisent seulement leurs échantillons en natif.
    # Le hachage complet reste routé vers le wrapper Python annulable.
    assert calls == [("quick", 2)]
    assert any(len(group.items) == 2 for group in big_res.groups)


def test_fichier_agrandi_apres_inventaire_repris_par_le_wrapper(tmp_path, monkeypatch):
    _native_or_skip()
    a = tmp_path / "A"
    a.mkdir()
    initial = b"x" * 200_000
    paths = [a / "a.bin", a / "b.bin"]
    for path in paths:
        path.write_bytes(initial)
    grown = dedup_engine.DIGEST_BATCH_BYTES + 64 * 1024
    real_build = dedup_engine.build_inventory
    real_batch = native.digest_batch
    markers: list[list[str | None]] = []

    def build(options, hooks, stats):
        items = real_build(options, hooks, stats)
        for path in paths:
            os.truncate(path, grown)
        return items

    def spy(batch_paths, mode, sizes=None, **kwargs):
        outcomes = real_batch(batch_paths, mode, sizes, **kwargs)
        if mode == "full" and kwargs.get("max_full_bytes"):
            markers.append([type(outcome[2]).__name__ if outcome[2] else None
                            for outcome in outcomes])
        return outcomes

    with monkeypatch.context() as patch:
        patch.setattr(dedup_engine, "build_inventory", build)
        patch.setattr(native, "digest_batch", spy)
        res = dedup_engine.scan(dedup_engine.ScanOptions(
            folder_a=a, exact=True, similar=False, live=False, find_modified=False))
    assert markers and all(name == "BatchRetry" for name in markers[0])
    assert res.stats.unreadable == 0
    assert any(len(group.items) == 2 for group in res.groups)
    expected = hashlib.blake2b(digest_size=32)
    expected.update(initial)
    expected.update(b"\0" * (grown - len(initial)))
    assert all(item.digest == expected.hexdigest() for group in res.groups for item in group.items)
    direct = native.digest_batch(paths, "full", max_full_bytes=dedup_engine.DIGEST_BATCH_BYTES)
    assert all(isinstance(outcome[2], native.BatchRetry) for outcome in direct)
    unrestricted = native.digest_batch(paths, "full")
    assert all(outcome[0] == expected.hexdigest() for outcome in unrestricted)


def test_dedup_annulation_entre_lots_natifs(tmp_path):
    _native_or_skip()
    a = tmp_path / "A"
    a.mkdir()
    for name in ("a.bin", "b.bin"):
        (a / name).write_bytes(b"x" * 1024)
    items = [FileItem(a / name, "A", a, 1024, 1.0) for name in ("a.bin", "b.bin")]
    state = {"cancel": False}
    events: list[tuple[int, int, str]] = []

    def progress(done: int, total: int, label: str) -> None:
        events.append((done, total, label))
        state["cancel"] = True

    hooks = dedup_engine.Hooks(cancel=lambda: state["cancel"], progress=progress,
                               log=lambda _lv, _tx: None, status=lambda _tx: None)
    with pytest.raises(dedup_engine.ScanCancelled):
        dedup_engine.find_exact_groups(items, hooks, dedup_engine.ScanStats())
    assert events == [(2, 2, dedup_engine.PHASE_QUICK)]


# ── Sondes d'en-têtes (images et médias) ─────────────────────────────────────

def _mp4_box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


def _mp4_bytes(seconds: float, *, version: int = 0, timescale: int = 1000,
               moov_first: bool = True, duration_override: int | None = None,
               with_track: bool = True, with_mvex: bool = False) -> bytes:
    duration = int(round(seconds * timescale)) if duration_override is None else duration_override
    if version == 0:
        mvhd = b"\0\0\0\0" + b"\0" * 8 + struct.pack(">II", timescale, duration) + b"\0" * 80
    else:
        mvhd = b"\x01\0\0\0" + b"\0" * 16 + struct.pack(">IQ", timescale, duration) + b"\0" * 80
    payload = _mp4_box(b"mvhd", mvhd)
    if with_track:
        payload += _mp4_box(b"trak", b"")
    if with_mvex:
        payload += _mp4_box(b"mvex", b"")
    moov = _mp4_box(b"moov", payload)
    ftyp = _mp4_box(b"ftyp", b"isom\0\0\0\0isom")
    mdat = _mp4_box(b"mdat", b"\0" * 1024)
    return ftyp + moov + mdat if moov_first else ftyp + mdat + moov


def _ebml_size(value: int) -> bytes:
    if value < 0x7F:
        return bytes([0x80 | value])
    if value < 0x3FFF:
        return bytes([0x40 | (value >> 8), value & 0xFF])
    if value < 0x1FFFFF:
        return bytes([0x20 | (value >> 16), (value >> 8) & 0xFF, value & 0xFF])
    raise ValueError(value)


def _ebml_element(identifier: bytes, payload: bytes) -> bytes:
    return identifier + _ebml_size(len(payload)) + payload


def _webm_bytes(seconds: float, *, scale: int = 1_000_000, double: bool = False,
                with_tracks: bool = True) -> bytes:
    duration = seconds * 1_000_000_000 / scale
    packed = struct.pack(">d" if double else ">f", duration)
    info = (_ebml_element(b"\x2a\xd7\xb1", scale.to_bytes(3, "big"))
            + _ebml_element(b"\x44\x89", packed))
    tracks = _ebml_element(b"\x16\x54\xae\x6b", b"") if with_tracks else b""
    segment = _ebml_element(b"\x18\x53\x80\x67",
                            _ebml_element(b"\x15\x49\xa9\x66", info) + tracks)
    return _ebml_element(b"\x1a\x45\xdf\xa3", b"") + segment


def _avi_bytes(seconds: float, *, with_stream: bool = True) -> bytes:
    frames = 50
    micro = int(round(seconds * 1_000_000 / frames))
    avih = struct.pack("<IIIIIIIIII", micro, 0, 0, 0, frames, 0, 0, 0, 0, 0) + b"\0" * 40
    avih_chunk = b"avih" + struct.pack("<I", len(avih)) + avih
    strl = b"LIST" + struct.pack("<I", 4) + b"strl" if with_stream else b""
    inner = avih_chunk + strl
    hdrl = b"LIST" + struct.pack("<I", 4 + len(inner)) + b"hdrl" + inner
    body = b"AVI " + hdrl
    return b"RIFF" + struct.pack("<I", len(body)) + body


def _wav_bytes(tmp_path: Path, seconds: float = 1.0) -> bytes:
    import wave

    path = tmp_path / "son.wav"
    with wave.open(str(path), "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(8000)
        stream.writeframes(b"\0\0" * int(8000 * seconds))
    return path.read_bytes()


def test_image_probe_et_read_dimensions_parite_pillow(tmp_path, monkeypatch):
    from PIL import Image

    _native_or_skip()
    cases: list[tuple[Path, tuple[int, int]]] = []
    base = Image.new("RGB", (40, 20), "red")
    jpeg = tmp_path / "normal.jpg"
    base.save(jpeg)
    cases.append((jpeg, (40, 20)))
    exif = Image.Exif()
    exif[0x0112] = 6
    rotated = tmp_path / "rotate.jpg"
    base.save(rotated, exif=exif)
    cases.append((rotated, (20, 40)))
    for name, fmt in (("image.png", "PNG"), ("image.bmp", "BMP"), ("image.webp", "WEBP"), ("image.tiff", "TIFF")):
        path = tmp_path / name
        try:
            base.save(path, format=fmt)
        except Exception:  # noqa: BLE001 - format Pillow facultatif
            continue
        cases.append((path, (40, 20)))
    palette = Image.new("RGB", (40, 20), "red").convert(
        "P", palette=Image.Palette.ADAPTIVE, colors=4)
    gif = tmp_path / "palette.gif"
    palette.save(gif, format="GIF")
    assert native.image_probe(gif) == (40, 20, 1, False)
    assert read_dimensions(gif) == (40, 20)
    for path, expected in cases:
        probe = native.image_probe(path)
        assert probe is not None and probe[:2] == (40, 20)
        if path.name == "rotate.jpg":
            assert probe[2] == 6
        assert read_dimensions(path) == expected
        with monkeypatch.context() as patch:
            patch.setattr(native, "load", lambda: None)
            assert read_dimensions(path) == expected
    for name, fmt in (("rotate.png", "PNG"), ("rotate.webp", "WEBP"), ("rotate.tiff", "TIFF")):
        path = tmp_path / name
        try:
            base.save(path, format=fmt, exif=exif)
        except Exception:  # noqa: BLE001 - format ou EXIF facultatifs
            continue
        probe = native.image_probe(path)
        assert probe is not None and probe[:2] == (40, 20) and probe[2] == 6
        assert read_dimensions(path) == (20, 40)
        with monkeypatch.context() as patch:
            patch.setattr(native, "load", lambda: None)
            assert read_dimensions(path) == (20, 40)


def test_image_probe_multiframe_parite_pillow(tmp_path, monkeypatch):
    from PIL import Image

    from azimut.modules.convert import imaging

    _native_or_skip()
    frames = [Image.new("RGB", (10, 12), color) for color in ("red", "green", "blue")]
    animated: list[Path] = []
    for name, fmt, kwargs in (
        ("anim.gif", "GIF", {"save_all": True, "append_images": frames[1:], "duration": 100, "loop": 0}),
        ("anim.png", "PNG", {"save_all": True, "append_images": frames[1:], "duration": 100, "loop": 0}),
        ("anim.webp", "WEBP", {"save_all": True, "append_images": frames[1:], "duration": 100, "loop": 0}),
        ("anim.tiff", "TIFF", {"save_all": True, "append_images": frames[1:]}),
    ):
        path = tmp_path / name
        try:
            frames[0].save(path, format=fmt, **kwargs)
        except Exception:  # noqa: BLE001 - format Pillow facultatif
            continue
        animated.append(path)
    static = tmp_path / "static.png"
    frames[0].save(static)
    for path in animated:
        assert imaging.is_multiframe(path) is True
        with monkeypatch.context() as patch:
            patch.setattr(native, "load", lambda: None)
            assert imaging.is_multiframe(path) is True
    assert imaging.is_multiframe(static) is False
    corrupt = tmp_path / "corrupt.gif"
    corrupt.write_bytes(b"GIF89a\x00")
    assert native.image_probe(corrupt) is None
    assert imaging.is_multiframe(corrupt) is False


def test_image_probe_refuse_multiframe_incomplet(tmp_path, monkeypatch):
    import zlib

    from azimut.modules.convert import imaging

    _native_or_skip()

    def png_chunk(kind: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(kind + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", crc)

    signature = b"\x89PNG\r\n\x1a\n"
    ihdr = png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
    actl = png_chunk(b"acTL", struct.pack(">II", 2, 0))
    png_truncated = tmp_path / "tronque.png"
    png_truncated.write_bytes(signature + ihdr + actl)
    png_no_frame = tmp_path / "sans_image.png"
    png_no_frame.write_bytes(signature + ihdr + actl + png_chunk(b"IEND", b""))

    gif_head = (b"GIF89a" + (1).to_bytes(2, "little") + (1).to_bytes(2, "little")
                + b"\x80\x00\x00" + b"\x00\x00\x00\xff\xff\xff")
    gif_first = b"\x2c" + b"\x00" * 9 + b"\x02\x02\x44\x01\x00"
    gif_truncated = tmp_path / "tronque.gif"
    gif_truncated.write_bytes(gif_head + gif_first + b"\x2c\x00\x00")

    vp8x = (b"VP8X" + struct.pack("<I", 10) + bytes([0x02, 0, 0, 0])
            + (23).to_bytes(3, "little") + (17).to_bytes(3, "little"))
    webp_body = b"WEBP" + vp8x
    webp_truncated = tmp_path / "tronque.webp"
    webp_truncated.write_bytes(b"RIFF" + struct.pack("<I", len(webp_body)) + webp_body)

    for path in (png_truncated, png_no_frame, gif_truncated, webp_truncated):
        assert native.image_probe(path) is None, path.name
        with monkeypatch.context() as patch:
            patch.setattr(native, "load", lambda: None)
            fallback = imaging.is_multiframe(path)
        assert imaging.is_multiframe(path) == fallback, path.name
    for path in (png_truncated, gif_truncated, webp_truncated):
        assert imaging.is_multiframe(path) is False, path.name

    # TIFF dont le pointeur vers l'IFD suivante dépasse le fichier : en-tête douteux.
    ifd = struct.pack("<H", 2)
    ifd += struct.pack("<HHII", 0x0100, 4, 1, 1)
    ifd += struct.pack("<HHII", 0x0101, 4, 1, 1)
    ifd += struct.pack("<I", 9999)
    tiff_bad = tmp_path / "suivante_invalide.tiff"
    tiff_bad.write_bytes(b"II*\x00" + struct.pack("<I", 8) + ifd)
    assert native.image_probe(tiff_bad) is None


@pytest.mark.skipif(os.name != "posix", reason="liens et tubes POSIX")
def test_image_probe_refuse_liens_tubes_et_noms_non_utf8(tmp_path, monkeypatch):
    from PIL import Image

    _native_or_skip()
    source = tmp_path / "source.png"
    Image.new("RGB", (12, 7), "blue").save(source)
    link = tmp_path / "link.png"
    os.symlink(source, link)
    assert native.image_probe(link) is None
    assert read_dimensions(link) == (12, 7)          # le repli Pillow garde son comportement
    fifo = tmp_path / "tube.png"
    os.mkfifo(fifo)
    assert native.image_probe(fifo) is None
    raw_root = os.fsencode(str(tmp_path))
    raw_name = b"image_\xff.png"
    try:
        fd = os.open(os.path.join(raw_root, raw_name), os.O_WRONLY | os.O_CREAT, 0o600)
        os.write(fd, source.read_bytes())
        os.close(fd)
    except OSError:
        pytest.skip("système de fichiers sans noms binaires")
    bad = Path(os.fsdecode(os.path.join(raw_root, raw_name)))
    assert native.image_probe(bad) is None
    assert read_dimensions(bad) == (12, 7)


def test_sondes_refusent_dossiers_portable(tmp_path):
    """Un dossier n'est jamais un fichier régulier, sur tous les systèmes."""
    _native_or_skip()
    assert native.image_probe(tmp_path) is None
    assert native.media_duration(tmp_path) is None


def test_sondes_refusent_liens_portable(tmp_path):
    """Lien symbolique refusé sans le suivre, sur macOS, Linux et Windows."""
    from PIL import Image

    _native_or_skip()
    source = tmp_path / "source.png"
    Image.new("RGB", (12, 7), "blue").save(source)
    link = tmp_path / "link.png"
    try:
        os.symlink(source, link)
    except (OSError, NotImplementedError):  # privilège Windows absent
        pytest.skip("création de lien symbolique impossible")
    assert native.image_probe(link) is None
    assert native.media_duration(link) is None


def test_media_duration_mp4_mov_webm_avi_wav(tmp_path):
    _native_or_skip()
    cases = [
        ("v0.mov", _mp4_bytes(2.5), 2.5),
        ("v1.mov", _mp4_bytes(3.25, version=1), 3.25),
        ("fin.mov", _mp4_bytes(1.75, moov_first=False), 1.75),
        ("a.webm", _webm_bytes(2.5), 2.5),
        ("b.webm", _webm_bytes(4.0, double=True), 4.0),
        ("a.avi", _avi_bytes(2.0), 2.0),
        ("a.wav", _wav_bytes(tmp_path), 1.0),
    ]
    for name, data, expected in cases:
        path = tmp_path / name
        path.write_bytes(data)
        value = native.media_duration(path)
        assert value == pytest.approx(expected, abs=1e-3), name
    assert native.media_duration(tmp_path / "absent.mov") is None
    for name, data in (("sans_piste.mov", _mp4_bytes(2.5, with_track=False)),
                       ("sans_piste.webm", _webm_bytes(2.5, with_tracks=False)),
                       ("sans_piste.avi", _avi_bytes(2.0, with_stream=False))):
        path = tmp_path / name
        path.write_bytes(data)
        assert native.media_duration(path) is None
    zero = tmp_path / "zero.mov"
    zero.write_bytes(_mp4_bytes(2.0, duration_override=0))
    assert native.media_duration(zero) is None
    truncated = tmp_path / "tronque.mov"
    truncated.write_bytes(_mp4_bytes(2.0)[:20])
    assert native.media_duration(truncated) is None
    garbage = tmp_path / "garbage.webm"
    garbage.write_bytes(b"\x1a\x45\xdf\xa3" + b"\xff" * 40)
    assert native.media_duration(garbage) is None


def test_livephoto_duration_native_sans_lancer_ffprobe(tmp_path, monkeypatch):
    from azimut.modules.dedup import livephoto

    _native_or_skip()
    path = tmp_path / "IMG_1.MOV"
    path.write_bytes(_mp4_bytes(2.5))

    def boom(*_args, **_kwargs):
        raise AssertionError("ffprobe ne doit pas être lancé pour un MP4/MOV lisible")

    monkeypatch.setattr(livephoto.subprocess, "Popen", boom)
    assert livephoto.video_duration(tmp_path / "ffprobe-absent", path) == pytest.approx(2.5)
    assert livephoto.video_duration(tmp_path / "ffprobe-absent", path, cancel=lambda: True) is None


def test_livephoto_duration_garde_le_repli_ffprobe(tmp_path):
    from azimut.modules.dedup import livephoto

    if sys.platform == "win32":
        source = tmp_path / "ffprobe.py"
        source.write_text("print('2.5')\n", encoding="utf-8")
        script = tmp_path / "ffprobe.cmd"
        script.write_text(f'@"{sys.executable}" "{source}" %*\r\n', encoding="utf-8")
    else:
        script = tmp_path / "ffprobe"
        script.write_text(f"#!{sys.executable}\nprint('2.5')\n", encoding="utf-8")
        script.chmod(0o755)
    path = tmp_path / "a.mov"
    path.write_bytes(b"pas un conteneur lisible")
    assert livephoto.video_duration(script, path) == 2.5


# ── Inventaire Dedup natif ───────────────────────────────────────────────────

def _inventory_snapshot(options):
    stats = dedup_engine.ScanStats()
    items = dedup_engine.build_inventory(options, dedup_engine.Hooks(), stats)
    snapshot = sorted((item.side, str(item.path.relative_to(item.root)), item.size,
                       round(item.mtime, 3), item.protected) for item in items)
    counts = (stats.scanned, stats.empty, stats.small_skipped, stats.repeated,
              stats.symlinks, stats.unreadable, stats.unreadable_dirs)
    return snapshot, counts


def _inventory_tree(tmp_path):
    a, b = tmp_path / "A", tmp_path / "B"
    (a / "sub").mkdir(parents=True)
    b.mkdir()
    (a / "photo.jpg").write_bytes(b"x" * 100)
    (a / "photo_copy.jpg").write_bytes(b"x" * 100)
    (a / "empty.bin").write_bytes(b"")
    (a / "small.bin").write_bytes(b"x" * 10)
    (a / ".hidden.jpg").write_bytes(b"x" * 100)
    (a / "sub" / "nested.png").write_bytes(b"y" * 200)
    (b / "other.txt").write_bytes(b"z" * 50)
    try:
        os.link(a / "photo.jpg", a / "hard.jpg")
        os.symlink(a / "photo.jpg", a / "link.jpg")
        os.symlink(a / "sub", a / "dirlink")
    except (OSError, NotImplementedError):  # noqa: S110 - liens facultatifs selon le système
        pass
    return a, b


@pytest.mark.skipif(os.name != "posix", reason="inventaire natif Unix")
def test_dedup_inventory_parite_repli(tmp_path, monkeypatch):
    _native_or_skip()
    a, b = _inventory_tree(tmp_path)
    variants = [
        dedup_engine.ScanOptions(folder_a=a, folder_b=b, protect_b=True, min_size=20),
        dedup_engine.ScanOptions(folder_a=a, folder_b=b, recursive=False),
        dedup_engine.ScanOptions(folder_a=a, media_only=True),
        dedup_engine.ScanOptions(folder_a=a, skip_hidden=False),
    ]
    for options in variants:
        native_snapshot = _inventory_snapshot(options)
        with monkeypatch.context() as patch:
            patch.setattr(native, "load", lambda: None)
            fallback_snapshot = _inventory_snapshot(options)
        assert native_snapshot == fallback_snapshot


@pytest.mark.skipif(os.name != "posix", reason="inventaire natif Unix")
def test_dedup_inventory_annulation_et_repli_non_utf8(tmp_path, monkeypatch):
    _native_or_skip()
    a = tmp_path / "A"
    a.mkdir()
    (a / "a.bin").write_bytes(b"x" * 10)
    with pytest.raises(dedup_engine.ScanCancelled):
        dedup_engine.build_inventory(dedup_engine.ScanOptions(folder_a=a),
                                     dedup_engine.Hooks(cancel=lambda: True), dedup_engine.ScanStats())
    raw_root = os.fsencode(str(a))
    try:
        fd = os.open(os.path.join(raw_root, b"b\xff.bin"), os.O_WRONLY | os.O_CREAT, 0o600)
        os.write(fd, b"y" * 10)
        os.close(fd)
    except OSError:
        pytest.skip("système de fichiers sans noms binaires")
    assert native.dedup_inventory([str(a)], True, None, True, 0) is None
    stats = dedup_engine.ScanStats()
    items = dedup_engine.build_inventory(dedup_engine.ScanOptions(folder_a=a), dedup_engine.Hooks(), stats)
    assert stats.scanned == 2 and len(items) == 2


@pytest.mark.skipif(os.name != "posix", reason="inventaire natif Unix")
def test_dedup_inventory_ignore_noms_non_utf8_filtres(tmp_path):
    _native_or_skip()
    a = tmp_path / "A"
    a.mkdir()
    (a / "ok.bin").write_bytes(b"x" * 10)
    raw_root = os.fsencode(str(a))
    try:
        for raw_name in (b".cache\xff.bin", b"notes\xff.txt"):
            fd = os.open(os.path.join(raw_root, raw_name), os.O_WRONLY | os.O_CREAT, 0o600)
            os.write(fd, b"y" * 10)
            os.close(fd)
    except OSError:
        pytest.skip("système de fichiers sans noms binaires")
    result = native.dedup_inventory([str(a)], True, [".bin"], True, 0)
    assert result is not None
    items, counts, errors, cancelled = result
    assert cancelled is False and errors == []
    assert counts[0] == 1 and len(items) == 1
    assert items[0][1] == "ok.bin"


@pytest.mark.skipif(os.name != "posix", reason="inventaire natif Unix")
def test_dedup_inventory_annule_entre_les_lots(tmp_path):
    _native_or_skip()
    a = tmp_path / "A"
    a.mkdir()
    for index in range(300):
        (a / f"f{index:03}.bin").write_bytes(b"x")
    calls: list[int] = []

    def cancel() -> bool:
        calls.append(len(calls) + 1)
        return len(calls) >= 4

    result = native.dedup_inventory([str(a)], True, None, True, 0, cancel)
    assert result is not None
    _items, counts, _errors, cancelled = result
    assert cancelled is True
    assert 0 < counts[0] < 300


@pytest.mark.skipif(os.name != "posix" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="permissions POSIX non root")
def test_dedup_inventory_dossier_illisible_natif(tmp_path):
    _native_or_skip()
    a = tmp_path / "A"
    secret = a / "secret"
    secret.mkdir(parents=True)
    (secret / "cache.bin").write_bytes(b"x")
    secret.chmod(0)
    logs: list[tuple[str, str]] = []
    stats = dedup_engine.ScanStats()
    try:
        items = dedup_engine.build_inventory(dedup_engine.ScanOptions(folder_a=a),
                                             dedup_engine.Hooks(log=lambda lv, tx: logs.append((lv, tx))), stats)
    finally:
        secret.chmod(0o700)
    assert items == []
    assert stats.unreadable_dirs == 1
    assert any("Dossier illisible" in text for _, text in logs)


def test_build_native_noms_par_plateforme(monkeypatch):
    """La dérivation réelle os.name/sys.platform et les noms de sortie couvrent Windows, macOS et Linux."""
    import importlib.util
    from types import SimpleNamespace

    root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location("azimut_native_build_test", root / "native" / "build.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module._platform() == ("win32" if os.name == "nt" else sys.platform)
    cases = (
        ("nt", "linux", "win32", ".pyd", "_native.dll"),
        ("posix", "darwin", "darwin", ".abi3.so", "lib_native.dylib"),
        ("posix", "linux", "linux", ".abi3.so", "lib_native.so"),
    )
    for os_name, sys_platform, expected, suffix, library in cases:
        monkeypatch.setattr(module, "os", SimpleNamespace(name=os_name))
        monkeypatch.setattr(module, "sys", SimpleNamespace(platform=sys_platform))
        assert module._platform() == expected
        assert module.extension_suffix() == suffix
        assert module.library_name() == library


def test_repli_windows_simule_inventaire_et_sondes(tmp_path, monkeypatch):
    """Simule Windows : l'inventaire natif laisse le repli Python, les sondes restent natives."""
    from PIL import Image

    from azimut.modules.dedup import livephoto

    _native_or_skip()
    assert native._IS_POSIX == (os.name == "posix")
    a = tmp_path / "A"
    a.mkdir()
    (a / "photo.jpg").write_bytes(b"x" * 100)
    (a / "empty.bin").write_bytes(b"")
    (a / ".cache.bin").write_bytes(b"y" * 100)
    options = dedup_engine.ScanOptions(folder_a=a, min_size=20)
    native_snapshot = _inventory_snapshot(options) if os.name == "posix" else None

    image = tmp_path / "image.png"
    Image.new("RGB", (12, 7), "blue").save(image)
    clip = tmp_path / "clip.mov"
    clip.write_bytes(_mp4_bytes(2.5))
    monkeypatch.setattr(native, "_IS_POSIX", False)
    assert native.dedup_inventory([str(a)], True, None, True, 0) is None
    assert native.image_probe(image) == (12, 7, 1, False)
    assert native.media_duration(clip) == pytest.approx(2.5)

    def boom(*_args, **_kwargs):
        raise AssertionError("ffprobe ne doit pas être lancé pour un MOV lisible")

    monkeypatch.setattr(livephoto.subprocess, "Popen", boom)
    assert livephoto.video_duration(tmp_path / "ffprobe-absent", clip) == pytest.approx(2.5)
    fallback_snapshot = _inventory_snapshot(options)
    assert fallback_snapshot[1][0] == 1        # un fichier retenu malgré le repli
    if native_snapshot is not None:
        assert fallback_snapshot == native_snapshot


def test_sondes_images_par_lot_parite_et_limites(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from PIL import Image

    module = _native_or_skip()
    base = Image.new("RGB", (40, 20), "red")
    paths: list[Path] = []
    for index in range(3):
        path = tmp_path / f"img{index}.png"
        base.save(path)
        paths.append(path)
    exif = Image.Exif()
    exif[0x0112] = 6
    rotated = tmp_path / "rotate.jpg"
    base.save(rotated, exif=exif)
    paths.append(rotated)
    expected = [native.image_probe(path) for path in paths]
    assert native.image_probe_many(paths, workers=2) == expected
    mixed = native.image_probe_many([paths[0], tmp_path, tmp_path / "absent.png", paths[-1]], workers=1)
    assert mixed == [expected[0], None, None, expected[-1]]
    assert native.image_probe_many([]) == []
    assert native.image_probe_many(["absent\0.png"]) == [None]
    with monkeypatch.context() as patch:
        patch.setattr(native, "load", lambda: None)
        assert native.image_probe_many(paths) is None
    old_module = SimpleNamespace(image_probe=module.image_probe)
    with monkeypatch.context() as patch:
        patch.setattr(native, "load", lambda: old_module)
        assert native.image_probe_many(paths) is None


def test_sondes_par_lot_chemins_invalides_a_leur_position(tmp_path):
    from PIL import Image

    _native_or_skip()
    first = tmp_path / "first.png"
    second = tmp_path / "second.png"
    Image.new("RGB", (8, 8), "red").save(first)
    Image.new("RGB", (12, 6), "blue").save(second)
    assert native.image_probe_many([first, "absent\0.png", second], workers=1) == [
        native.image_probe(first), None, native.image_probe(second)]
    media1 = tmp_path / "a.mov"
    media2 = tmp_path / "b.mov"
    media1.write_bytes(_mp4_bytes(1.25))
    media2.write_bytes(_mp4_bytes(2.5))
    durations = native.media_duration_many([media1, "absent\0.mov", media2], workers=1)
    assert durations is not None and len(durations) == 3
    assert durations[1] is None
    assert durations[0] == pytest.approx(1.25)
    assert durations[2] == pytest.approx(2.5)


def test_sondes_par_lot_propage_exception_annulation(tmp_path):
    from PIL import Image

    _native_or_skip()
    image = tmp_path / "image.png"
    Image.new("RGB", (8, 8), "green").save(image)
    calls = 0

    def cancel() -> bool:
        nonlocal calls
        calls += 1
        if calls >= 2:
            raise LookupError("boum")
        return False

    with pytest.raises(LookupError, match="boum"):
        native.image_probe_many([image], workers=1, cancel=cancel)
    assert calls >= 2


def test_sondes_images_par_lot_annulation_entre_paquets(tmp_path):
    from PIL import Image

    _native_or_skip()
    image = tmp_path / "image.png"
    Image.new("RGB", (8, 8), "blue").save(image)
    paths = [image] * 40
    calls = 0

    def cancel() -> bool:
        nonlocal calls
        calls += 1
        return calls > 1

    with pytest.raises(native.BatchCancelled):
        native.image_probe_many(paths, workers=1, cancel=cancel)
    assert calls >= 2


def test_medias_duree_par_lot_parite_et_limites(tmp_path, monkeypatch):
    from types import SimpleNamespace

    module = _native_or_skip()
    cases = [
        ("a.mov", _mp4_bytes(2.5)),
        ("b.webm", _webm_bytes(1.25)),
        ("c.wav", _wav_bytes(tmp_path)),
        ("bad.mov", b"pas un media"),
    ]
    paths: list[Path] = []
    for name, data in cases:
        path = tmp_path / name
        path.write_bytes(data)
        paths.append(path)
    expected = [native.media_duration(path) for path in paths]
    batch = native.media_duration_many(paths, workers=2)
    assert batch is not None and len(batch) == len(expected)
    for got, want in zip(batch, expected, strict=True):
        if want is None:
            assert got is None
        else:
            assert got == pytest.approx(want)
    missing = native.media_duration_many([paths[0], tmp_path, tmp_path / "absent.mov"])
    assert missing is not None and missing[1:] == [None, None]
    assert native.media_duration_many([]) == []
    assert native.media_duration_many(["absent\0.mov"]) == [None]
    with monkeypatch.context() as patch:
        patch.setattr(native, "load", lambda: None)
        assert native.media_duration_many(paths) is None
    old_module = SimpleNamespace(media_duration=module.media_duration)
    with monkeypatch.context() as patch:
        patch.setattr(native, "load", lambda: old_module)
        assert native.media_duration_many(paths) is None


def test_dimensions_par_lot_et_repli(tmp_path, monkeypatch):
    from PIL import Image

    from azimut.core.imagehash import native_dimensions_many

    _native_or_skip()
    base = Image.new("RGB", (40, 20), "red")
    normal = tmp_path / "normal.png"
    base.save(normal)
    exif = Image.Exif()
    exif[0x0112] = 6
    rotated = tmp_path / "rotate.jpg"
    base.save(rotated, exif=exif)
    broken = tmp_path / "broken.png"
    broken.write_bytes(b"pas une image")
    assert native_dimensions_many([normal, rotated, broken], workers=2) == [
        (40, 20), (20, 40), None]
    with monkeypatch.context() as patch:
        patch.setattr(native, "load", lambda: None)
        assert native_dimensions_many([normal]) is None


def test_dedup_dimensions_utilise_le_lot_natif(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from PIL import Image

    _native_or_skip()
    calls: list[list[Path]] = []
    original = native.image_probe_many

    def spy(paths, workers=0, cancel=None):
        calls.append(list(paths))
        return original(paths, workers=workers)

    monkeypatch.setattr(native, "image_probe_many", spy)
    image = tmp_path / "photo.jpg"
    Image.new("RGB", (30, 10), "red").save(image)
    item = SimpleNamespace(path=image, width=None, height=None)
    dedup_engine._fill_dimensions([SimpleNamespace(items=[item])], dedup_engine.Hooks())
    assert calls == [[image]]
    assert (item.width, item.height) == (30, 10)

    monkeypatch.setattr(native, "image_probe_many", lambda paths, workers=0, cancel=None: None)
    fallback = SimpleNamespace(path=image, width=None, height=None)
    dedup_engine._fill_dimensions([SimpleNamespace(items=[fallback])], dedup_engine.Hooks())
    assert (fallback.width, fallback.height) == (30, 10)

    logs: list[tuple[str, str]] = []

    def broken_batch(paths, workers=0, cancel=None):
        raise RuntimeError("lot cassé")

    monkeypatch.setattr(native, "image_probe_many", broken_batch)
    hooks = dedup_engine.Hooks(log=lambda level, message: logs.append((level, message)))
    after_error = SimpleNamespace(path=image, width=None, height=None)
    dedup_engine._fill_dimensions([SimpleNamespace(items=[after_error])], hooks)
    assert (after_error.width, after_error.height) == (30, 10)
    assert any("Sonde par lot ignorée" in message for _level, message in logs)


def test_dedup_live_utilise_le_lot_natif_sans_ffprobe(tmp_path, monkeypatch):
    from azimut.modules.dedup import livephoto
    from azimut.modules.dedup.model import KIND_LIVE

    _native_or_skip()
    a = tmp_path / "A"
    a.mkdir()
    (a / "IMG_1.jpg").write_bytes(b"photo")
    (a / "IMG_1.mov").write_bytes(b"video")
    calls: list[list[Path]] = []

    def spy(paths, workers=0):
        calls.append(list(paths))
        return [2.5 for _ in paths]

    monkeypatch.setattr(native, "media_duration_many", spy)

    def boom(*_args, **_kwargs):
        raise AssertionError("ffprobe ne doit pas être lancé pour une durée native")

    monkeypatch.setattr(livephoto.subprocess, "Popen", boom)
    result = dedup_engine.scan(dedup_engine.ScanOptions(
        folder_a=a, live=True, exact=False, similar=False, find_modified=False,
        ffprobe=tmp_path / "ffprobe"))
    assert calls == [[a / "IMG_1.mov"]]
    live = [g for g in result.groups if g.kind == KIND_LIVE]
    assert len(live) == 1
    video = [item for item in live[0].items if item.name == "IMG_1.mov"][0]
    assert video.duration == pytest.approx(2.5)
    assert result.stats.live_unknown_duration == 0


def test_sonde_png_fenetre_blocs_idat_et_exif_tardif(tmp_path):
    module = _native_or_skip()

    def chunk(kind: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + kind + payload + b"\0\0\0\0"

    signature = b"\x89PNG\r\n\x1a\n"
    ihdr = struct.pack(">IIBBBBB", 10, 10, 8, 2, 0, 0, 0)
    tiff = (b"II*\x00" + struct.pack("<I", 8) + struct.pack("<H", 1)
            + struct.pack("<HHI", 0x0112, 3, 1) + struct.pack("<HH", 6, 0)
            + struct.pack("<I", 0))
    idat = b"".join(chunk(b"IDAT", b"\0" * 8192) for _ in range(300))
    data = signature + chunk(b"IHDR", ihdr) + idat + chunk(b"eXIf", tiff) + chunk(b"IEND", b"")
    path = tmp_path / "grand.png"
    path.write_bytes(data)
    assert module.image_probe(str(path)) == (10, 10, 6, False)


def test_sondes_robustesse_octets_et_troncatures(tmp_path):
    from PIL import Image

    module = _native_or_skip()
    rng = random.Random(1234)
    blob = tmp_path / "blob.bin"
    for _index in range(120):
        blob.write_bytes(rng.randbytes(rng.randrange(0, 600)))
        image = module.image_probe(str(blob))
        if image is not None:
            width, height, _orientation, _multi = image
            assert width > 0 and height > 0
        duration = module.media_duration(str(blob))
        if duration is not None:
            assert duration > 0 and duration == duration and duration != float("inf")
    jpeg = tmp_path / "photo.jpg"
    Image.new("RGB", (32, 16), "green").save(jpeg)
    mp4 = tmp_path / "clip.mov"
    mp4.write_bytes(_mp4_bytes(2.5))
    for path in (jpeg, mp4):
        data = path.read_bytes()
        for length in range(len(data) + 1):
            path.write_bytes(data[:length])
            image = module.image_probe(str(path))
            if image is not None:
                assert image[0] > 0 and image[1] > 0
            duration = module.media_duration(str(path))
            if duration is not None:
                assert duration > 0
        path.write_bytes(data)


def test_pair_visual_images_pixel_tolerance_and_positional_check():
    module = _native_or_skip()
    base = 0x123456789ABCDEF0
    # Résolution très différente : pas d'appariement malgré un dHash identique.
    assert module.pair_visual_images([base], [4000], [3000], [base], [160], [120]) == []
    # L'ancien appel positionnel avec check en 11e argument reste valide.
    called = []
    pairs = module.pair_visual_images(
        [base], [100], [100], [base], [100], [100],
        None, None, 3, 0.01, lambda: called.append(True))
    assert pairs == [(0, 0)] and called


# ── Régressions de l'audit S7 (F1–F10, P1–P5) ────────────────────────────────

def _jpeg_avec_segment(segment: bytes) -> bytes:
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (8, 6), "red").save(buffer, format="JPEG")
    data = buffer.getvalue()
    return data[:2] + segment + data[2:]


def test_image_probe_borne_la_suite_de_ff_jpeg(tmp_path):
    module = _native_or_skip()
    jpeg = _jpeg_avec_segment(b"")
    path = tmp_path / "remplissage.jpg"
    path.write_bytes(b"\xff\xd8" + b"\xff" * 100_000 + jpeg[2:])
    assert module.image_probe(str(path)) is None


def test_image_probe_signale_mpf_multiframe(tmp_path):
    from PIL import Image

    module = _native_or_skip()
    payload = b"MPF\0" + b"\0" * 8
    segment = b"\xff\xe2" + struct.pack(">H", len(payload) + 2) + payload
    path = tmp_path / "mpf.jpg"
    path.write_bytes(_jpeg_avec_segment(segment))
    probe = module.image_probe(str(path))
    assert probe is not None and probe[0] > 0 and probe[1] > 0
    assert probe[3] is not False

    mpo = tmp_path / "mpo.mpo"
    first = Image.new("RGB", (8, 6), "red")
    second = Image.new("RGB", (8, 6), "blue")
    first.save(mpo, format="MPO", save_all=True, append_images=[second])
    with Image.open(mpo) as opened:
        assert opened.n_frames == 2
    probe = module.image_probe(str(mpo))
    assert probe is not None and probe[:2] == (8, 6)
    assert probe[3] is not False


def test_media_duration_refuse_avi_a_plusieurs_riff(tmp_path):
    module = _native_or_skip()
    path = tmp_path / "opendml.avi"
    path.write_bytes(_avi_bytes(2.0) + b"RIFF" + struct.pack("<I", 0) + b"AVIX")
    assert module.media_duration(str(path)) is None


def test_media_duration_refuse_mp4_fragmente_avec_mvex(tmp_path):
    module = _native_or_skip()
    path = tmp_path / "fragmente.mp4"
    path.write_bytes(_mp4_bytes(2.5, with_mvex=True))
    assert module.media_duration(str(path)) is None


def test_empreinte_rapide_refuse_une_taille_modifiee(tmp_path, monkeypatch):
    module = _native_or_skip()
    path = tmp_path / "court.bin"
    path.write_bytes(b"abcdef")
    digest, full, error = native.digest_batch(
        [path], "quick", [3], limit=128, sample=64)[0]
    assert digest is None and full is False and error is not None
    assert isinstance(error, native.SizeChanged)
    digest, full, error = native.digest_batch([path], "full", [3])[0]
    assert digest is None and full is False and isinstance(error, native.SizeChanged)
    with open(path, "rb") as handle:
        with pytest.raises(OSError):
            module.quick_digest(handle, 3, 128, 64)
    with pytest.raises(OSError):
        dedup_engine.quick_digest(path, 3)
    with monkeypatch.context() as patch:
        patch.setattr(native, "load", lambda: None)
        with pytest.raises(OSError):
            dedup_engine.quick_digest(path, 3)


@pytest.mark.skipif(os.name != "posix", reason="liens et identités POSIX")
def test_inventaire_refuse_sous_dossier_remplace_par_lien(tmp_path):
    _native_or_skip()
    root = tmp_path / "A"
    sub = root / "sub"
    sub.mkdir(parents=True)
    (sub / "interne.bin").write_bytes(b"x" * 10)
    outside = tmp_path / "prive"
    outside.mkdir()
    (outside / "secret.bin").write_bytes(b"y" * 10)
    calls = {"count": 0}

    def cancel() -> bool:
        calls["count"] += 1
        if calls["count"] == 4:
            os.unlink(sub / "interne.bin")
            sub.rmdir()
            os.symlink(str(outside), str(sub), target_is_directory=True)
        return False

    result = native.dedup_inventory([str(root)], True, None, True, 0, cancel)
    assert result is not None
    items, _counts, _errors, cancelled = result
    assert cancelled is False and calls["count"] >= 4
    rels = [rel for _side, rel, _size, _mtime in items]
    assert rels == []
    assert not any("secret" in rel or rel.startswith("sub/") for rel in rels)


def test_load_refuse_une_extension_sans_bonne_version(monkeypatch):
    monkeypatch.delenv("AZIMUT_SANS_NATIVE", raising=False)
    from types import SimpleNamespace

    def fake_module(version_marker: object, present: bool) -> SimpleNamespace:
        fake = SimpleNamespace(**{
            name: (lambda *_args, **_kwargs: None) for name in native.REQUIRED_FUNCTIONS
        })
        if present:
            fake.API_VERSION = version_marker
        return fake

    for fake in (fake_module(None, False), fake_module(99, True), fake_module(True, True)):
        with monkeypatch.context() as patch:
            patch.setattr(native, "_MODULE", None)
            patch.setattr(native, "_TRIED", False)
            patch.setitem(sys.modules, "azimut._native", fake)
            assert native.load() is None

    good = fake_module(native.REQUIRED_API_VERSION, True)
    with monkeypatch.context() as patch:
        patch.setattr(native, "_MODULE", None)
        patch.setattr(native, "_TRIED", False)
        patch.setitem(sys.modules, "azimut._native", good)
        assert native.load() is good


def test_load_charge_sous_verrou_sans_repli_premature(monkeypatch):
    monkeypatch.delenv("AZIMUT_SANS_NATIVE", raising=False)
    from types import SimpleNamespace

    fake = SimpleNamespace(**{
        name: (lambda *_args, **_kwargs: None) for name in native.REQUIRED_FUNCTIONS
    })
    fake.API_VERSION = native.REQUIRED_API_VERSION
    entered = threading.Event()
    release = threading.Event()
    real_import = native.importlib.import_module

    def fake_import(name: str):
        if name == "azimut._native":
            entered.set()
            assert release.wait(2)
            return fake
        return real_import(name)

    with monkeypatch.context() as patch:
        patch.setattr(native, "_MODULE", None)
        patch.setattr(native, "_TRIED", False)
        patch.setattr(native.importlib, "import_module", fake_import)
        first: list[object] = []
        second: list[object] = []
        thread1 = threading.Thread(target=lambda: first.append(native.load()))
        thread1.start()
        assert entered.wait(2)
        thread2 = threading.Thread(target=lambda: second.append(native.load()))
        thread2.start()
        thread2.join(0.05)
        assert thread2.is_alive() and second == []
        release.set()
        thread1.join(2)
        thread2.join(2)
        assert first == [fake] and second == [fake]


def test_pair_visual_images_plafonne_les_aretes(monkeypatch):
    module = _native_or_skip()
    base = 0x123456789ABCDEF0
    count = 2300
    hashes = [base] * count
    with pytest.raises(ValueError, match="plafond"):
        module.pair_visual_images(
            hashes, [100] * count, [100] * count,
            hashes, [100] * count, [100] * count,
            tolerance=3, aspect_tolerance=0.01)


def test_pair_visual_images_verifie_annulation_sur_recherches_lancees():
    module = _native_or_skip()
    base = 0x123456789ABCDEF0
    hashes = [0 if index % 128 == 0 else base for index in range(1024)]
    calls = {"count": 0}

    def check() -> None:
        calls["count"] += 1

    pairs = module.pair_visual_images(
        hashes, [100] * 1024, [100] * 1024,
        [base], [100], [100], check=check)
    assert pairs == [(1, 0)]
    assert calls["count"] > 11


def test_pair_visual_images_libere_le_gil_sans_annulation():
    module = _native_or_skip()
    base = 0x123456789ABCDEF0
    count_a, count_b = 1800, 1200
    progress = {"count": 0}
    started = threading.Event()
    stop = threading.Event()

    def counter() -> None:
        started.set()
        while not stop.is_set():
            progress["count"] += 1

    thread = threading.Thread(target=counter, daemon=True)
    thread.start()
    assert started.wait(1)
    progress["count"] = 0
    pairs = module.pair_visual_images(
        [base] * count_a, [100] * count_a, [100] * count_a,
        [base] * count_b, [100] * count_b, [100] * count_b)
    during = progress["count"]
    stop.set()
    thread.join(1)
    assert len(pairs) == count_b
    assert during > 0


def test_media_duration_many_annulable_entre_paquets(monkeypatch):
    from types import SimpleNamespace

    calls: list[int] = []
    cancel_calls = {"count": 0}

    def fake_many(paths, workers, cancel=None):
        calls.append(len(paths))
        if cancel is not None and cancel():
            return None
        return [1.0] * len(paths)

    def cancel() -> bool:
        cancel_calls["count"] += 1
        return cancel_calls["count"] > 1

    monkeypatch.setattr(native, "load",
                        lambda: SimpleNamespace(media_duration_many=fake_many))
    paths = [f"media{index}.mov" for index in range(40)]
    with pytest.raises(native.BatchCancelled):
        native.media_duration_many(paths, workers=1, cancel=cancel)
    assert calls == [40]


def test_digest_batch_annulable_entre_paquets(monkeypatch):
    from types import SimpleNamespace

    calls: list[int] = []
    cancel_calls = {"count": 0}

    def fake_digest_files(paths, mode, sizes, limit, sample, workers, max_full_bytes,
                          cancel=None):
        calls.append(len(paths))
        if cancel is not None and cancel():
            return None
        return [("0" * 64, True, 0, None) for _ in paths]

    def cancel() -> bool:
        cancel_calls["count"] += 1
        return cancel_calls["count"] > 0

    monkeypatch.setattr(native, "load",
                        lambda: SimpleNamespace(digest_files=fake_digest_files))
    paths = [f"fichier{index}.bin" for index in range(40)]
    assert native.digest_batch(paths, "full", cancel=cancel) is None
    assert calls == [40]


def test_digest_batch_annulation_native_en_cours_de_lecture(tmp_path):
    import time

    _native_or_skip()
    path = tmp_path / "gros.bin"
    with open(path, "wb") as handle:
        handle.truncate(64 * 1024 * 1024)
    calls = {"count": 0}

    def cancel() -> bool:
        calls["count"] += 1
        return calls["count"] >= 2

    start = time.monotonic()
    assert native.digest_batch([path], "full", workers=1, cancel=cancel) is None
    elapsed = time.monotonic() - start
    assert calls["count"] >= 2
    assert elapsed < 2.0


def test_digest_batch_propage_exception_annulation(tmp_path):
    _native_or_skip()
    path = tmp_path / "petit.bin"
    path.write_bytes(b"abc")

    class Boom(Exception):
        pass

    def cancel() -> bool:
        raise Boom("stop")

    with pytest.raises(Boom, match="stop"):
        native.digest_batch([path], "full", cancel=cancel)


def test_normalise_borne_les_durees():
    assert native._normalize_duration(native.MAX_MEDIA_SECONDS + 1) is None
    assert native._normalize_duration(float("inf")) is None
    assert native._normalize_duration(2.5) == 2.5


def test_sonde_par_lot_leve_batch_cancelled_sans_repli(monkeypatch):
    from types import SimpleNamespace

    called: list[int] = []

    def fake_many(paths, workers, cancel=None):
        called.append(len(paths))
        return [None] * len(paths)

    monkeypatch.setattr(native, "load", lambda: SimpleNamespace(
        image_probe_many=fake_many, media_duration_many=fake_many))
    with pytest.raises(native.BatchCancelled):
        native.image_probe_many(["a.jpg", "b.jpg"], cancel=lambda: True)
    with pytest.raises(native.BatchCancelled):
        native.media_duration_many(["a.mov", "b.mov"], cancel=lambda: True)
    assert called == []

    calls = {"count": 0}

    def cancel_after_first_packet() -> bool:
        calls["count"] += 1
        return calls["count"] > 1

    with pytest.raises(native.BatchCancelled):
        native.image_probe_many([f"{index}.jpg" for index in range(40)],
                                cancel=cancel_after_first_packet)
    assert called == [40]


def test_dedup_cache_intercepte_batch_cancelled_sans_repli(tmp_path):
    item = FileItem(tmp_path / "x.mov", "A", tmp_path, 1, 0.0)
    calls: list[int] = []
    cancelled = {"value": False}

    def batch(paths, cancel=None):
        calls.append(len(paths))
        cancelled["value"] = True
        raise native.BatchCancelled("annulé")

    hooks = dedup_engine.Hooks(cancel=lambda: cancelled["value"])
    with pytest.raises(dedup_engine.ScanCancelled):
        dedup_engine._native_batch_cache(
            [item], batch, hooks, chunk_size=64, with_cancel=True)
    assert calls == [1]


def test_image_probe_refuse_un_jpeg_sans_sos(tmp_path):
    module = _native_or_skip()
    data = _jpeg_avec_segment(b"")
    marker = data.rfind(b"\xff\xda")
    assert marker > 0
    path = tmp_path / "sans-sos.jpg"
    path.write_bytes(data[:marker])
    assert module.image_probe(str(path)) is None
    path.write_bytes(data)
    probe = module.image_probe(str(path))
    assert probe is not None and probe[:2] == (8, 6)


def test_quick_digest_refuse_un_octet_de_trop_pendant_la_lecture():
    module = _native_or_skip()

    class TransientGrowthHandle:
        """Taille logique 6 avant et après, mais 7 octets lisibles pendant la lecture."""

        def __init__(self) -> None:
            self._position = 0

        def __enter__(self) -> "TransientGrowthHandle":
            return self

        def __exit__(self, *_args) -> None:
            return None

        def read(self, amount: int = -1) -> bytes:
            if amount < 0:
                amount = 7
            chunk = b"abcdefg"[self._position:self._position + amount]
            self._position += len(chunk)
            return chunk

        def tell(self) -> int:
            return self._position

        def seek(self, offset: int, whence: int = 0) -> int:
            self._position = 6 if whence == 2 else offset
            return self._position

    with TransientGrowthHandle() as handle:
        with pytest.raises(OSError, match="taille"):
            module.quick_digest(handle, 6, 128, 64)


def test_quick_digest_verifie_la_taille_apres_lecture(tmp_path):
    module = _native_or_skip()
    path = tmp_path / "grandit.bin"
    path.write_bytes(b"abcdef")

    class GrowingHandle:
        def __init__(self) -> None:
            self._handle = open(path, "rb")
            self._grown = False

        def __enter__(self):
            return self

        def __exit__(self, *_args) -> None:
            self._handle.close()

        def read(self, amount: int = -1) -> bytes:
            data = self._handle.read(amount)
            if not self._grown:
                self._grown = True
                with open(path, "ab") as output:
                    output.write(b"x")
            return data

        def tell(self) -> int:
            return self._handle.tell()

        def seek(self, offset: int, whence: int = 0) -> int:
            return self._handle.seek(offset, whence)

    with GrowingHandle() as handle:
        with pytest.raises(OSError):
            module.quick_digest(handle, 6, 128, 64)


def test_retry_taille_modifiee_fichier_disparu_reste_une_erreur(tmp_path, monkeypatch):
    a = tmp_path / "A"
    a.mkdir()
    path = a / "disparu.bin"
    path.write_bytes(b"abcdef")
    item = FileItem(path, "A", a, 6, 0.0)

    def fake_batch(paths, mode, sizes=None, **kwargs):
        return [(None, False, native.SizeChanged("taille modifiée")) for _ in paths]

    monkeypatch.setattr(native, "load", lambda: object())
    monkeypatch.setattr(native, "digest_batch", fake_batch)
    path.unlink()
    outcomes = dedup_engine._native_digest_batch([(item, "quick")],
                                                  dedup_engine.Hooks(), "Test")
    assert outcomes is not None
    digest, full, error = outcomes[0]
    assert digest is None and full is False and isinstance(error, OSError)


def test_cache_lot_durees_transmet_annulation(tmp_path):
    item = FileItem(tmp_path / "x.mov", "A", tmp_path, 1, 0.0)
    hooks = dedup_engine.Hooks()
    seen = {}

    def batch(paths, cancel=None):
        seen["cancel"] = cancel
        return [1.0 for _ in paths]

    known = dedup_engine._native_batch_cache(
        [item], batch, hooks, chunk_size=64, with_cancel=True)
    assert known == {id(item): 1.0}
    assert seen["cancel"] is hooks.cancel
