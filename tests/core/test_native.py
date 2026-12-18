"""Tests de l'accélérateur Rust optionnel (azimut._native) et de son repli Python."""
from __future__ import annotations

import hashlib
import random
from pathlib import Path

import pytest

from azimut.core import native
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
