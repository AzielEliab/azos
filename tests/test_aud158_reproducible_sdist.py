"""AUD-158: sdist normalization makes clean rebuilds byte-identical."""

from __future__ import annotations

import gzip
import hashlib
import importlib.util
import io
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


normalize_sdist = _load("normalize_sdist")


def _fake_sdist(mtime: float, owner: str, gz_mtime: int) -> bytes:
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        d = tarfile.TarInfo("pkg-1.0/")
        d.type = tarfile.DIRTYPE
        d.mode = 0o755
        d.mtime = mtime
        d.uname = owner
        tf.addfile(d)
        for name, data, mode in [
            ("pkg-1.0/PKG-INFO", b"Metadata-Version: 2.1\nName: pkg\n", 0o644),
            ("pkg-1.0/run.sh", b"#!/bin/sh\necho hi\n", 0o755),
        ]:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = mode
            info.mtime = mtime
            info.uid = 1234
            info.gid = 1234
            info.uname = owner
            info.gname = owner
            tf.addfile(info, io.BytesIO(data))
    out = io.BytesIO()
    with gzip.GzipFile(filename="pkg-1.0.tar", mode="wb", fileobj=out, mtime=gz_mtime) as gz:
        gz.write(tar_buf.getvalue())
    return out.getvalue()


def _members(data: bytes):
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
        return [
            (m.name, m.mode, m.mtime, m.uid, m.gid, m.uname, m.gname, tf.extractfile(m).read() if m.isfile() else None)
            for m in tf.getmembers()
        ]


def test_normalizer_makes_differing_builds_identical_and_preserves_contents():
    a = _fake_sdist(1_800_000_000.25, "alice", 1_800_000_000)
    b = _fake_sdist(1_900_000_000.75, "bob", 1_900_000_000)
    assert a != b
    na = normalize_sdist.normalize_sdist_bytes(a, 1700000000)
    nb = normalize_sdist.normalize_sdist_bytes(b, 1700000000)
    assert na == nb
    assert normalize_sdist.normalize_sdist_bytes(na, 1700000000) == na  # idempotent
    before = _members(a)
    after = _members(na)
    assert [x[0] for x in before] == [x[0] for x in after]
    for x, y in zip(before, after):
        assert x[1] == y[1]  # mode
        assert x[7] == y[7]  # content
        assert y[2] == 1700000000
        assert y[3:7] == (0, 0, "", "")
    header = na[:10]
    assert header[:3] == b"\x1f\x8b\x08"
    assert header[3] & 0x08 == 0  # no original filename field
    assert int.from_bytes(header[4:8], "little") == 1700000000


def test_epoch_is_required_and_validated(monkeypatch):
    monkeypatch.delenv("SOURCE_DATE_EPOCH", raising=False)
    with pytest.raises(normalize_sdist.NormalizeError):
        normalize_sdist.resolve_epoch(None)
    for bad in ["abc", "-1", "1.5", "\u00b2", str(2**32)]:
        with pytest.raises(normalize_sdist.NormalizeError):
            normalize_sdist.resolve_epoch(bad)
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1700000000")
    assert normalize_sdist.resolve_epoch(None) == 1700000000


def test_rejects_non_archive():
    with pytest.raises(normalize_sdist.NormalizeError):
        normalize_sdist.normalize_sdist_bytes(b"not a tarball", 1700000000)


def _clean_copy(dst: Path) -> None:
    shutil.copytree(
        ROOT,
        dst,
        ignore=shutil.ignore_patterns(
            ".git", "build", "dist", "*.egg-info", "__pycache__", "*.pyc", ".pytest_cache",
            ".venv", "node_modules", ".wrangler", "*.jsonl", "*.state.json",
        ),
        symlinks=True,
    )


def _raw_sdist(src: Path, out: Path) -> Path:
    env = dict(os.environ, SOURCE_DATE_EPOCH="1700000000")
    proc = subprocess.run(
        [sys.executable, "-c", "import sys, setuptools.build_meta as b; b.build_sdist(sys.argv[1])", str(out)],
        cwd=src,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    found = sorted(out.glob("*.tar.gz"))
    assert len(found) == 1
    return found[0]


def test_two_clean_builds_give_byte_identical_normalized_sdists(tmp_path):
    pytest.importorskip("setuptools")
    outputs = []
    raw = []
    for i in range(2):
        src = tmp_path / f"src{i}"
        _clean_copy(src)
        out = tmp_path / f"out{i}"
        out.mkdir()
        sdist = _raw_sdist(src, out)
        raw.append(sdist.read_bytes())
        normalize_sdist.normalize_sdist(sdist, 1700000000)
        outputs.append(hashlib.sha256(sdist.read_bytes()).hexdigest())
    assert outputs[0] == outputs[1]


def test_build_reproducible_helper_verify(tmp_path):
    pytest.importorskip("setuptools")
    env = dict(os.environ, SOURCE_DATE_EPOCH="1700000000")
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS / "build_reproducible.py"), "--outdir", str(tmp_path / "dist"), "--verify"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "two clean builds are byte-identical" in proc.stdout
    env.pop("SOURCE_DATE_EPOCH")
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS / "build_reproducible.py"), "--outdir", str(tmp_path / "dist2")],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0
    assert "SOURCE_DATE_EPOCH is required" in proc.stderr
