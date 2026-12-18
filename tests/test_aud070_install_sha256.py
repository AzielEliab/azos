"""AUD-070: install scripts verify the tarball SHA-256 before extracting or installing."""

from __future__ import annotations

import hashlib
import http.server
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "install.sh"
WORKER = ROOT / "workers" / "download-tracker"
PINNED = WORKER / "public" / "azos-0.3.0.tar.gz"

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("curl") is None,
    reason="bash and curl required",
)


def _members_digest(path: Path) -> str:
    import re

    h = hashlib.sha256()
    pin = re.compile(rb'PINNED_SHA256="[0-9a-fA-F]{64}"')
    with tarfile.open(path, "r:gz") as tf:
        for m in tf.getmembers():
            h.update(m.name.encode("utf-8", "surrogateescape") + b"\0" + m.type + b"\0")
            if m.isfile():
                data = tf.extractfile(m).read()
                if m.name == "install.sh" or m.name.endswith("/install.sh"):
                    data = pin.sub(b'PINNED_SHA256="' + b"0" * 64 + b'"', data, count=1)
                h.update(hashlib.sha256(data).digest())
            elif m.issym() or m.islnk():
                h.update(m.linkname.encode("utf-8", "surrogateescape"))
            h.update(b"\0")
    return h.hexdigest()


def _make_tarball(path: Path, marker: str = "orig") -> None:
    with tarfile.open(path, "w:gz") as tf:
        data = f"# {marker}\n".encode()
        info = tarfile.TarInfo("azos-0.3.0/pyproject.toml")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))


class _Host:
    def __init__(self, uri: str):
        self._uri = uri

    def as_uri(self) -> str:
        return self._uri


def _host_with(tmp: Path, served: Path) -> _Host:
    host = tmp / "host"
    host.mkdir(exist_ok=True)
    shutil.copyfile(served, host / "payload.tar.gz")

    class H(http.server.SimpleHTTPRequestHandler):
        def translate_path(self, path):
            return str(host / "payload.tar.gz")

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return _Host(f"http://127.0.0.1:{srv.server_address[1]}")


def _stub_bin(tmp: Path) -> tuple[Path, Path]:
    """Stub python/python3 venv+pip so the test never installs anything."""
    binv = tmp / "stubbin"
    binv.mkdir(exist_ok=True)
    log = tmp / "stub.log"
    real_python = shutil.which("python3")
    py = f"""#!/usr/bin/env bash
if [ "$1" = "-" ]; then exec "{real_python}" "$@"; fi
echo "python $*" >> "{log}"
if [ "$1" = "-m" ] && [ "$2" = "venv" ]; then mkdir -p "$3/bin"; printf '# stub activate\\n' > "$3/bin/activate"; fi
exit 0
"""
    for name in ("python3", "python"):
        p = binv / name
        p.write_text(py)
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return binv, log


def _run(tmp: Path, host: _Host, asset: str, script: Path = INSTALL, extra_env: dict | None = None, path: str | None = None):
    binv, log = _stub_bin(tmp)
    work = tmp / "work"
    env = dict(os.environ)
    env.update(
        {
            "PATH": f"{binv}:{path or env['PATH']}",
            "AZOS_HOME_HOST": host.as_uri(),
            "AZOS_HOME_ASSET": asset,
            "AZOS_HOME": str(work),
        }
    )
    env.pop("AZOS_TARBALL_SHA256", None)
    env.update(extra_env or {})
    proc = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True, timeout=120)
    return proc, work, log


def _not_installed(work: Path, log: Path) -> bool:
    extracted = (work / "azos-0.3.0").exists()
    venv_called = log.exists() and "venv" in log.read_text()
    return not extracted and not venv_called


def _worker_script(tmp: Path) -> Path:
    if shutil.which("node") is None:
        pytest.skip("node required to render the Worker install script")
    js = ("const fs=require('fs');const src=fs.readFileSync(process.argv[1],'utf8');"
           "const a=src.indexOf('function installScript()');const s=src.indexOf('return `',a)+8;"
           "const e=src.indexOf('`;',s);const t=src.slice(s,e);"
           "const HOST='https://azos-download-tracker.vibelock.workers.dev';const DEFAULT_ASSET='azos-0.3.0.tar.gz';"
           "process.stdout.write(eval('`'+t+'`'));")
    out = subprocess.run(["node", "-e", js, str(WORKER / "src" / "index.js")], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    p = tmp / "worker-install.sh"
    # The Worker bakes HOST in; point it at AZOS_HOME_HOST so tests stay on loopback.
    p.write_text(out.stdout.replace('HOST="https://azos-download-tracker.vibelock.workers.dev"', 'HOST="${AZOS_HOME_HOST}"', 1))
    return p


def test_repo_pin_matches_published_tarball():
    assert f'PINNED_SHA256="{_members_digest(PINNED)}"' in INSTALL.read_text()


def test_worker_pin_matches_published_tarball(tmp_path):
    script = _worker_script(tmp_path)
    digest = hashlib.sha256(PINNED.read_bytes()).hexdigest()
    assert f'PINNED_SHA256="{digest}"' in script.read_text()


def test_install_passes_with_matching_sha256(tmp_path):
    host = _host_with(tmp_path, PINNED)
    proc, work, log = _run(tmp_path, host, "azos-0.3.0.tar.gz")
    assert proc.returncode == 0, proc.stderr
    assert "SHA-256 verified" in proc.stdout
    assert (work / "azos-0.3.0" / "pyproject.toml").exists()
    assert "venv" in log.read_text()


def test_worker_install_passes_with_matching_sha256(tmp_path):
    script = _worker_script(tmp_path)
    host = _host_with(tmp_path, PINNED)
    proc, work, log = _run(tmp_path, host, "azos-0.3.0.tar.gz", script=script)
    assert proc.returncode == 0, proc.stderr
    assert "SHA-256 verified" in proc.stdout
    assert (work / "azos-0.3.0" / "pyproject.toml").exists()


def test_install_fails_closed_on_tampered_tarball(tmp_path):
    tampered = tmp_path / "tampered.tar.gz"
    _make_tarball(tampered, "tampered")
    host = _host_with(tmp_path, tampered)
    proc, work, log = _run(tmp_path, host, "azos-0.3.0.tar.gz")
    assert proc.returncode != 0
    assert "refusing to extract" in proc.stderr
    assert _not_installed(work, log)
    assert not (work / "azos-0.3.0.tar.gz").exists()
    assert not list(work.glob(".azos-0.3.0.tar.gz.*"))


def test_worker_install_fails_closed_on_tampered_tarball(tmp_path):
    script = _worker_script(tmp_path)
    tampered = tmp_path / "tampered.tar.gz"
    _make_tarball(tampered, "tampered")
    host = _host_with(tmp_path, tampered)
    proc, work, log = _run(tmp_path, host, "azos-0.3.0.tar.gz", script=script)
    assert proc.returncode != 0
    assert "SHA-256 mismatch" in proc.stderr
    assert _not_installed(work, log)
    assert not (work / "azos-0.3.0.tar.gz").exists()


def test_tampered_member_inside_real_archive_is_refused(tmp_path):
    src = tmp_path / "x"
    src.mkdir()
    with tarfile.open(PINNED) as tf:
        tf.extractall(src, filter="data")
    target = src / "azos-0.3.0" / "azos" / "cli.py"
    target.write_text(target.read_text() + "\n# injected\n")
    rebuilt = tmp_path / "rebuilt.tar.gz"
    with tarfile.open(rebuilt, "w:gz") as tf:
        tf.add(src / "azos-0.3.0", arcname="azos-0.3.0")
    host = _host_with(tmp_path, rebuilt)
    proc, work, log = _run(tmp_path, host, "azos-0.3.0.tar.gz")
    assert proc.returncode != 0
    assert "SHA-256 mismatch" in proc.stderr
    assert _not_installed(work, log)


def test_custom_asset_without_digest_is_refused(tmp_path):
    custom = tmp_path / "custom.tar.gz"
    _make_tarball(custom)
    host = _host_with(tmp_path, custom)
    proc, work, log = _run(tmp_path, host, "azos-custom.tar.gz")
    assert proc.returncode != 0
    assert "AZOS_TARBALL_SHA256" in proc.stderr
    assert _not_installed(work, log)


def test_custom_asset_with_override_digest(tmp_path):
    custom = tmp_path / "custom.tar.gz"
    _make_tarball(custom)
    digest = hashlib.sha256(custom.read_bytes()).hexdigest()
    host = _host_with(tmp_path, custom)
    ok, work, _ = _run(tmp_path, host, "azos-custom.tar.gz", extra_env={"AZOS_TARBALL_SHA256": digest.upper()})
    assert ok.returncode == 0, ok.stderr
    assert (work / "azos-0.3.0" / "pyproject.toml").exists()
    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    bad, work2, log2 = _run(bad_dir, host, "azos-custom.tar.gz", extra_env={"AZOS_TARBALL_SHA256": "0" * 64})
    assert bad.returncode != 0
    assert "SHA-256 mismatch" in bad.stderr
    assert _not_installed(work2, log2)


def test_malformed_override_digest_is_refused(tmp_path):
    host = _host_with(tmp_path, PINNED)
    proc, work, log = _run(tmp_path, host, "azos-0.3.0.tar.gz", extra_env={"AZOS_TARBALL_SHA256": "nothex"})
    assert proc.returncode != 0
    assert _not_installed(work, log)


def test_missing_verifier_fails_closed(tmp_path):
    host = _host_with(tmp_path, PINNED)
    minimal = tmp_path / "minimal"
    minimal.mkdir()
    for tool in ("bash", "curl", "mkdir", "mktemp", "rm", "mv", "tr", "grep", "awk", "find", "head", "cat"):
        src = shutil.which(tool)
        if src:
            (minimal / tool).symlink_to(src)
    proc, work, log = _run(
        tmp_path, host, "azos-0.3.0.tar.gz", extra_env={"AZOS_TARBALL_SHA256": hashlib.sha256(PINNED.read_bytes()).hexdigest()}, path=str(minimal)
    )
    assert proc.returncode != 0
    assert "no SHA-256 tool" in proc.stderr
    assert _not_installed(work, log)
