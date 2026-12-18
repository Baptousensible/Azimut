"""Tests de l'accélérateur Rust optionnel (azimut._native) et de son repli Python."""
from __future__ import annotations

import errno
import hashlib
import os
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
    assert calls == []                              # gros fichiers routés vers les wrappers annulables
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
