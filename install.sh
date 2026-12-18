#!/usr/bin/env bash
# AZ-OS one-click install. Counted download via this project's Worker.
# Usage: curl -fsSL https://azos-download-tracker.vibelock.workers.dev/install.sh | bash
set -euo pipefail

HOST="${AZOS_HOME_HOST:-https://azos-download-tracker.vibelock.workers.dev}"
ASSET="${AZOS_HOME_ASSET:-azos-0.3.0.tar.gz}"
WORKDIR="${AZOS_HOME:-$HOME/azos}"

# AUD-070: pinned digest of the published release tarball
# (workers/download-tracker/public/azos-0.3.0.tar.gz).
#
# This file is itself packaged inside that tarball, and tests/test_worker.py
# requires the packaged copy to be byte-identical to this file. A plain
# SHA-256 of the tarball therefore cannot be written here (it would change the
# tarball it describes). Instead PINNED_SHA256 is the SHA-256 of the tarball's
# members (name + content, in archive order) with this one pin value replaced
# by 64 zeros before hashing. Any change to any packaged file changes it.
# The Worker-served /install.sh is not packaged and pins the plain file SHA-256.
PINNED_ASSET="azos-0.3.0.tar.gz"
PINNED_SHA256="ecbe711e7a570f5c029425007cb9f6fbeed65d62bd087d44682f2b7a86c14b63"

fail() {
  echo "azos install: $*" >&2
  exit 1
}

# Resolve how to verify BEFORE downloading anything.
MODE=""
EXPECTED=""
if [ -n "${AZOS_TARBALL_SHA256:-}" ]; then
  MODE="file"
  EXPECTED="$(printf '%s' "${AZOS_TARBALL_SHA256}" | tr 'A-F' 'a-f')"
elif [ "${ASSET}" = "${PINNED_ASSET}" ]; then
  MODE="members"
  EXPECTED="${PINNED_SHA256}"
else
  fail "custom asset '${ASSET}' has no pinned digest; set AZOS_TARBALL_SHA256=<sha256> to install it (refusing unverified download)"
fi
if ! printf '%s' "${EXPECTED}" | grep -Eq '^[0-9a-f]{64}$'; then
  fail "expected SHA-256 is not a 64-character hex digest; refusing to install"
fi

sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum -- "$1" | awk '{print $1}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 -- "$1" | awk '{print $1}'
  else
    return 127
  fi
}

if [ "${MODE}" = "file" ]; then
  if ! command -v sha256sum >/dev/null 2>&1 && ! command -v shasum >/dev/null 2>&1; then
    fail "no SHA-256 tool found (need sha256sum or shasum); refusing to install unverified archive"
  fi
elif ! command -v python3 >/dev/null 2>&1; then
  fail "python3 is required to verify the release archive; refusing to install unverified archive"
fi

members_sha256() {
  python3 - "$1" <<'PY'
import hashlib, re, sys, tarfile
h = hashlib.sha256()
pin = re.compile(rb'PINNED_SHA256="[0-9a-fA-F]{64}"')
try:
    with tarfile.open(sys.argv[1], "r:gz") as tf:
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
except Exception:
    sys.exit(1)
print(h.hexdigest())
PY
}

mkdir -p "$WORKDIR"
cd "$WORKDIR"

TMP_ARCHIVE="$(mktemp "./.${ASSET##*/}.XXXXXX")"
cleanup() { if [ -n "${TMP_ARCHIVE:-}" ]; then rm -f -- "${TMP_ARCHIVE}"; fi; return 0; }
trap cleanup EXIT

echo "Downloading counted tarball from ${HOST}/download (User-Agent Mozilla/5.0)…"
curl -fsSL -A 'Mozilla/5.0' "${HOST}/download?asset=${ASSET}" -o "${TMP_ARCHIVE}"

if [ "${MODE}" = "file" ]; then
  ACTUAL="$(sha256_of "${TMP_ARCHIVE}" | tr 'A-F' 'a-f')" || fail "SHA-256 computation failed; refusing to install"
else
  ACTUAL="$(members_sha256 "${TMP_ARCHIVE}")" || fail "downloaded archive is not a readable .tar.gz; refusing to extract"
fi
if [ "${ACTUAL}" != "${EXPECTED}" ]; then
  fail "SHA-256 mismatch for ${ASSET}: expected ${EXPECTED}, got ${ACTUAL:-<none>}; refusing to extract"
fi
echo "SHA-256 verified: ${ACTUAL}"

mv -f -- "${TMP_ARCHIVE}" "${ASSET}"
TMP_ARCHIVE=""

tar -xzf "${ASSET}"
DIR="$(find . -maxdepth 1 -type d -name 'azos-*' | head -n 1)"
if [ -n "${DIR}" ]; then
  cd "${DIR}"
fi

python3 -m venv .venv
# shellcheck disable=SC1091
. .venv/bin/activate
python -m pip install -U pip
python -m pip install -e .

echo
echo "Installed AZ-OS."
echo "1. Run: azos ui"
echo "2. Open http://127.0.0.1:8800/"
echo "3. Choose Open shell"
echo "Author: Aziel Eliab."
