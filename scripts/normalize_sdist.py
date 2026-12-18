#!/usr/bin/env python3
"""AUD-158: normalize a Python sdist (.tar.gz) so rebuilds are byte-identical.

setuptools writes sdists whose tar member mtimes and gzip header carry the
build time, and whose member owner is the local build user. Wheels are already
byte-identical under SOURCE_DATE_EPOCH; this normalizer makes the sdist match
that guarantee without changing any file content.

Normalization (contents, names, modes and member order are preserved):
  * every tar member mtime := SOURCE_DATE_EPOCH
  * uid/gid := 0, uname/gname := "" (no local build user leaks)
  * PAX mtime records dropped (they carried fractional build times)
  * gzip header mtime := SOURCE_DATE_EPOCH, original-filename field removed
  * written as ustar (PAX only when a path is too long for ustar)

Usage:
  SOURCE_DATE_EPOCH=1700000000 python scripts/normalize_sdist.py dist/*.tar.gz
  python scripts/normalize_sdist.py --epoch 1700000000 path/to/pkg-1.0.tar.gz

Uses only the Python standard library. Author: Aziel Eliab. Apache-2.0.
"""

from __future__ import annotations

import argparse
import gzip
import io
import os
import sys
import tarfile
import tempfile
from pathlib import Path


class NormalizeError(Exception):
    pass


def resolve_epoch(value: int | str | None = None) -> int:
    raw = value if value is not None else os.environ.get("SOURCE_DATE_EPOCH")
    if raw is None or str(raw).strip() == "":
        raise NormalizeError("SOURCE_DATE_EPOCH is required (or pass --epoch)")
    text = str(raw).strip()
    if not (text.isascii() and text.isdigit()):
        raise NormalizeError(f"invalid SOURCE_DATE_EPOCH: {raw!r}")
    epoch = int(text)
    if epoch > 0xFFFFFFFF:
        raise NormalizeError(f"SOURCE_DATE_EPOCH out of gzip range: {epoch}")
    return epoch


def normalize_sdist_bytes(data: bytes, epoch: int) -> bytes:
    """Return normalized .tar.gz bytes for the given sdist bytes."""
    try:
        src = tarfile.open(fileobj=io.BytesIO(data), mode="r:gz")
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise NormalizeError(f"not a readable .tar.gz sdist: {exc}") from exc
    entries: list[tuple[tarfile.TarInfo, bytes | None]] = []
    with src:
        for member in src.getmembers():
            if not (member.isfile() or member.isdir()):
                raise NormalizeError(f"unsupported tar member type for {member.name!r}")
            payload = src.extractfile(member).read() if member.isfile() else None
            entries.append((member, payload))

    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w", format=tarfile.PAX_FORMAT) as dst:
        for member, payload in entries:
            info = tarfile.TarInfo(member.name)
            info.type = tarfile.DIRTYPE if member.isdir() else tarfile.REGTYPE
            info.mode = member.mode
            info.size = len(payload) if payload is not None else 0
            info.mtime = epoch
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            dst.addfile(info, io.BytesIO(payload) if payload is not None else None)

    out = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=out, compresslevel=9, mtime=epoch) as gz:
        gz.write(tar_buf.getvalue())
    return out.getvalue()


def normalize_sdist(path: str | os.PathLike[str], epoch: int) -> Path:
    """Normalize an sdist in place (atomic replace). Returns the path."""
    target = Path(path)
    normalized = normalize_sdist_bytes(target.read_bytes(), epoch)
    fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(normalized)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, target.stat().st_mode & 0o777)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Normalize sdist .tar.gz files for reproducible rebuilds (AUD-158).")
    parser.add_argument("sdists", nargs="+", help="sdist .tar.gz files to normalize in place")
    parser.add_argument("--epoch", default=None, help="timestamp (default: SOURCE_DATE_EPOCH)")
    args = parser.parse_args(argv)
    try:
        epoch = resolve_epoch(args.epoch)
        for sdist in args.sdists:
            normalize_sdist(sdist, epoch)
            print(f"normalized {sdist} (epoch {epoch})")
    except (NormalizeError, OSError) as exc:
        print(f"normalize_sdist: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
