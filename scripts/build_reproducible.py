#!/usr/bin/env python3
"""AUD-158: build a reproducible sdist (and wheel) for release.

Copies the source tree to a fresh temporary directory (so stale build/,
*.egg-info and __pycache__ in the checkout cannot leak in), builds the sdist
and wheel with the setuptools build backend under SOURCE_DATE_EPOCH, then
normalizes the sdist with scripts/normalize_sdist.py (member mtimes, owners,
PAX mtime records and gzip header).

Usage:
  SOURCE_DATE_EPOCH=1700000000 python scripts/build_reproducible.py [--outdir dist] [--verify]

--verify builds twice from two fresh copies and exits non-zero unless the
sdist (and wheel) SHA-256 digests are identical.

The published Worker download tarballs (workers/download-tracker/public/*.tar.gz)
are NOT produced or modified by this helper.

Standard library only (setuptools is the project's build backend).
Author: Aziel Eliab. Apache-2.0.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))

from normalize_sdist import NormalizeError, normalize_sdist, resolve_epoch  # noqa: E402

_IGNORE = shutil.ignore_patterns(
    ".git",
    "build",
    "dist",
    "*.egg-info",
    "__pycache__",
    "*.pyc",
    "*.pyo",
    ".pytest_cache",
    ".venv",
    "node_modules",
    ".wrangler",
)

_BUILD_SNIPPET = (
    "import sys, setuptools.build_meta as b\n"
    "out = sys.argv[1]\n"
    "b.build_sdist(out)\n"
    "b.build_wheel(out)\n"
)


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build_once(epoch: int, outdir: Path) -> dict[str, str]:
    outdir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="repro-build-") as tmp:
        src = Path(tmp) / "src"
        shutil.copytree(ROOT, src, ignore=_IGNORE, symlinks=True)
        env = dict(os.environ)
        env["SOURCE_DATE_EPOCH"] = str(epoch)
        proc = subprocess.run(
            [sys.executable, "-c", _BUILD_SNIPPET, str(outdir.resolve())],
            cwd=src,
            env=env,
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"build failed:\n{proc.stdout}\n{proc.stderr}")
    sdists = sorted(outdir.glob("*.tar.gz"))
    if len(sdists) != 1:
        raise RuntimeError(f"expected exactly one sdist in {outdir}, found {len(sdists)}")
    normalize_sdist(sdists[0], epoch)
    result = {sdists[0].name: sha256_file(sdists[0])}
    for wheel in sorted(outdir.glob("*.whl")):
        result[wheel.name] = sha256_file(wheel)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build a reproducible sdist and wheel (AUD-158).")
    parser.add_argument("--outdir", default=str(ROOT / "dist"))
    parser.add_argument("--epoch", default=None, help="timestamp (default: SOURCE_DATE_EPOCH)")
    parser.add_argument("--verify", action="store_true", help="build twice and compare SHA-256 digests")
    args = parser.parse_args(argv)
    try:
        epoch = resolve_epoch(args.epoch)
        outdir = Path(args.outdir)
        first = build_once(epoch, outdir)
        for name, digest in sorted(first.items()):
            print(f"{digest}  {name}")
        if args.verify:
            with tempfile.TemporaryDirectory(prefix="repro-verify-") as tmp:
                second = build_once(epoch, Path(tmp))
            if first != second:
                print("verify: MISMATCH between two clean builds", file=sys.stderr)
                for name in sorted(set(first) | set(second)):
                    print(f"  {name}: {first.get(name)} vs {second.get(name)}", file=sys.stderr)
                return 1
            print("verify: two clean builds are byte-identical")
    except (NormalizeError, RuntimeError, OSError) as exc:
        print(f"build_reproducible: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
