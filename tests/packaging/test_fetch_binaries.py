"""Tests de packaging/fetch_binaries.py : extraction des archives téléchargées."""
from __future__ import annotations

import importlib.util
import io
import os
import sys
import tarfile
import types
import unicodedata
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def load_fetch_binaries():
    """Charge packaging/fetch_binaries.py (le paquet PyPI « packaging » occupe déjà ce nom)."""
    name = "azimut_fetch_binaries"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, ROOT / "packaging" / "fetch_binaries.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def add_file(tf: tarfile.TarFile, name: str, data: bytes = b"x") -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    tf.addfile(info, io.BytesIO(data))


def test_extract_tar_without_data_filter_rejects_unsafe_members(tmp_path, monkeypatch):
    """PKG-002 : sans tarfile.data_filter, seuls les membres sûrs doivent être extraits."""
    module = load_fetch_binaries()
    archive = tmp_path / "a.tar"
    with tarfile.open(archive, "w") as tf:
        add_file(tf, "ok.txt", b"ok")
        add_file(tf, "../evil.txt")
        add_file(tf, str(tmp_path / "abs.txt"))
        link = tarfile.TarInfo("escape")
        link.type = tarfile.SYMTYPE
        link.linkname = "../evil.txt"
        tf.addfile(link)

    calls: list[tuple[Path, list[str] | None]] = []

    def fake_extractall(self, path=None, members=None, *, filter=None):
        calls.append((Path(path), None if members is None else [m.name for m in members]))

    monkeypatch.delattr(tarfile, "data_filter", raising=False)    # simule Python 3.11.0–3.11.3
    monkeypatch.setattr(tarfile.TarFile, "extractall", fake_extractall)
    target = tmp_path / "out"
    target.mkdir()
    module.extract_tar(archive, target)

    assert calls == [(target, ["ok.txt"])]


def test_extract_zip_extracts_files_and_keeps_permissions(tmp_path):
    module = load_fetch_binaries()
    archive = tmp_path / "ok.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        tool = zipfile.ZipInfo("bin/outil")
        tool.external_attr = 0o100755 << 16
        zf.writestr(tool, b"contenu")
        zf.writestr("doc/lisez-moi.txt", b"texte")
    target = tmp_path / "out"
    module.extract_zip(archive, target)
    assert (target / "bin" / "outil").read_bytes() == b"contenu"
    assert (target / "doc" / "lisez-moi.txt").read_bytes() == b"texte"
    if os.name != "nt":
        assert (target / "bin" / "outil").stat().st_mode & 0o777 == 0o755


@pytest.mark.parametrize("name", ["../evade.txt", "/abs.txt", "C:/abs.txt",
                                  "a/../../evade.txt", "..\\evade.txt", "a\\b.txt",
                                  "a//b.txt", "a/./b.txt", "dir//", "a/\x01.txt",
                                  "CON.txt", "dossier/NUL", "a/com1", "a/b.",
                                  "a/espace "])
def test_extract_zip_rejects_unsafe_paths(tmp_path, name):
    if "\\" in name and os.name == "nt":
        # zipfile remplace « \ » par « / » à l'écriture et à la lecture sous Windows :
        # l'entrée devient un chemin sûr (a/b.txt) ou un chemin déjà couvert (../evade.txt).
        pytest.skip("zipfile normalise les antislashs sous Windows")
    module = load_fetch_binaries()
    archive = tmp_path / "bad.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(name, b"x")
    with pytest.raises(module.IntegrityError):
        module.extract_zip(archive, tmp_path / "out")
    assert not (tmp_path / "evade.txt").exists()
    assert not (tmp_path / "abs.txt").exists()
    assert not (tmp_path / "out").exists()


def test_zip_entry_target_rejects_backslash_on_every_platform(tmp_path):
    """Le garde sur « \ » reste vérifié partout, même si zipfile l'efface sous Windows."""
    module = load_fetch_binaries()
    with pytest.raises(module.IntegrityError):
        module._zip_entry_target("a\\b.txt", tmp_path.resolve())


def test_extract_zip_rejects_symlink(tmp_path):
    module = load_fetch_binaries()
    link = tmp_path / "link.zip"
    with zipfile.ZipFile(link, "w") as zf:
        info = zipfile.ZipInfo("lien")
        info.external_attr = 0o120777 << 16
        zf.writestr(info, "/etc/passwd")
    with pytest.raises(module.IntegrityError):
        module.extract_zip(link, tmp_path / "out")


def test_extract_zip_rejects_case_insensitive_duplicate(tmp_path):
    module = load_fetch_binaries()
    duplicate = tmp_path / "dup.zip"
    with zipfile.ZipFile(duplicate, "w") as zf:
        zf.writestr("A.txt", b"1")
        zf.writestr("a.txt", b"2")
    with pytest.raises(module.IntegrityError):
        module.extract_zip(duplicate, tmp_path / "out")


def test_extract_zip_rejects_unicode_normalization_duplicate(tmp_path):
    module = load_fetch_binaries()
    unicode_dup = tmp_path / "unicode.zip"
    with zipfile.ZipFile(unicode_dup, "w") as zf:
        zf.writestr(unicodedata.normalize("NFC", "été.txt"), b"1")
        zf.writestr(unicodedata.normalize("NFD", "été.txt"), b"2")
    with pytest.raises(module.IntegrityError):
        module.extract_zip(unicode_dup, tmp_path / "out")


def test_safe_zip_members_rejects_encrypted_entry(tmp_path):
    module = load_fetch_binaries()
    info = zipfile.ZipInfo("secret.txt")
    info.flag_bits = 0x1
    fake = types.SimpleNamespace(infolist=lambda: [info])
    with pytest.raises(module.IntegrityError):
        module.safe_zip_members(fake, tmp_path)


def test_extract_zip_rejects_too_many_members(tmp_path, monkeypatch):
    module = load_fetch_binaries()
    archive = tmp_path / "many.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("a.txt", b"1")
        zf.writestr("b.txt", b"2")
    monkeypatch.setattr(module, "MAX_ZIP_MEMBERS", 1)
    with pytest.raises(module.IntegrityError):
        module.extract_zip(archive, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_extract_zip_rejects_too_large_total(tmp_path, monkeypatch):
    module = load_fetch_binaries()
    archive = tmp_path / "big.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("a.txt", b"12")
    monkeypatch.setattr(module, "MAX_ZIP_BYTES", 1)
    with pytest.raises(module.IntegrityError):
        module.extract_zip(archive, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_extract_zip_rejects_invalid_target_and_parent(tmp_path):
    module = load_fetch_binaries()
    archive = tmp_path / "ok.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("a.txt", b"ok")
    target = tmp_path / "cible"
    target.write_text("déjà là", encoding="utf-8")
    with pytest.raises(module.IntegrityError):
        module.extract_zip(archive, target)
    assert target.read_text(encoding="utf-8") == "déjà là"

    parent_file = tmp_path / "bloc"
    parent_file.write_text("x", encoding="utf-8")
    with pytest.raises(module.IntegrityError):
        module.extract_zip(archive, parent_file / "out")
    assert parent_file.read_text(encoding="utf-8") == "x"


def test_extract_zip_publishes_over_empty_target_only(tmp_path):
    module = load_fetch_binaries()
    archive = tmp_path / "ok.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("dossier/a.txt", b"ok")
    empty = tmp_path / "vide"
    empty.mkdir()
    module.extract_zip(archive, empty)
    assert (empty / "dossier" / "a.txt").read_bytes() == b"ok"

    non_empty = tmp_path / "plein"
    non_empty.mkdir()
    (non_empty / "garde.txt").write_text("x", encoding="utf-8")
    before = sorted(p.relative_to(non_empty).as_posix() for p in non_empty.rglob("*"))
    with pytest.raises(module.IntegrityError):
        module.extract_zip(archive, non_empty)
    assert sorted(p.relative_to(non_empty).as_posix() for p in non_empty.rglob("*")) == before
    assert not any(p.name.startswith(".azimut-unzip-") for p in tmp_path.iterdir())


def test_extract_zip_cleans_partial_output_on_corrupt_entry(tmp_path):
    module = load_fetch_binaries()
    archive = tmp_path / "corrupt.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("a.txt", b"premier")
        zf.writestr("b.txt", b"SECOND-UNIQUE-PAYLOAD")
    data = archive.read_bytes()
    assert b"SECOND-UNIQUE-PAYLOAD" in data
    archive.write_bytes(data.replace(b"SECOND-UNIQUE-PAYLOAD", b"SECOND-UNIQUE-XAYLOAD"))
    target = tmp_path / "sortie"
    with pytest.raises(module.IntegrityError):
        module.extract_zip(archive, target)
    assert not target.exists()
    assert not any(p.name.startswith(".azimut-unzip-") for p in tmp_path.iterdir())


def test_extract_tar_rejects_invalid_target_and_cleans_created_output(tmp_path):
    module = load_fetch_binaries()
    good = tmp_path / "ok.tar"
    with tarfile.open(good, "w") as tf:
        add_file(tf, "ok.txt", b"ok")
    bad_target = tmp_path / "fichier"
    bad_target.write_text("garde", encoding="utf-8")
    with pytest.raises(module.IntegrityError):
        module.extract_tar(good, bad_target)
    assert bad_target.read_text(encoding="utf-8") == "garde"

    bad = tmp_path / "bad.tar"
    with tarfile.open(bad, "w") as tf:
        add_file(tf, "../evade.txt")
    target = tmp_path / "jamais"
    with pytest.raises(module.IntegrityError):
        module.extract_tar(bad, target)
    assert not target.exists()


def test_extract_zip_reports_corrupt_archive(tmp_path):
    module = load_fetch_binaries()
    archive = tmp_path / "bad.zip"
    archive.write_bytes(b"PK\x03\x04ceci-n-est-pas-un-zip")
    with pytest.raises(module.IntegrityError):
        module.extract_zip(archive, tmp_path / "out")


@pytest.mark.skipif(not hasattr(tarfile, "data_filter"), reason="filtre tar intégré absent")
def test_extract_tar_with_data_filter_rejects_unsafe_member(tmp_path):
    module = load_fetch_binaries()
    archive = tmp_path / "bad.tar"
    with tarfile.open(archive, "w") as tf:
        add_file(tf, "../evil.txt")
    with pytest.raises(module.IntegrityError):
        module.extract_tar(archive, tmp_path / "out")
