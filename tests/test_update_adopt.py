"""Signed install/update adoption. Offline success, and the closed failures.

The release key in these tests is generated here and thrown away. It is not
an AZ-OS pin and not the runtime pin. No network release is fetched.
"""

from __future__ import annotations

import base64
import errno
import hashlib
import io
import json
import os
import stat
import tarfile
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from azos import update_engine as U
from azos import update_verify as V
from azos.boot import boot_overlay
from azos.cli import main
from azos.install import adopt_signed, one_click
from azos.sidenet import OfflineNode
from azos.measure import PINNED_PUBLIC_KEY
from azos.update_apply import ACTIVATION_RESIDUAL, _Unsafe, _recheck_held, _rm, apply_candidate, boot_update
from azos.update_verify import RELEASE_KEY_FINGERPRINT, RELEASE_PUBLIC_KEY

GIT = "0123456789abcdef0123456789abcdef01234567"
RELEASE = "https://updates.example/envelope.json"
ARTIFACT_URL = "https://updates.example/azos-payload.tar"


def _keys():
    private = Ed25519PrivateKey.generate()
    raw = private.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    public = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    return private, public


def _sign(private, manifest: dict) -> str:
    signature = private.sign(V.canon(manifest).encode())
    return base64.urlsafe_b64encode(signature).decode().rstrip("=")


def _tar(files: dict[str, bytes], *, mode: int = 0o644) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = mode
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _manifest(blob: bytes, *, seq: int, product: str = "azos", channel: str = "stable", name: str = "azos-payload.tar") -> dict:
    return {
        "artifact": {"name": name, "sha256": hashlib.sha256(blob).hexdigest(), "size": len(blob)},
        "channel": channel,
        "git_sha": GIT,
        "issued_at": "2026-11-10T00:00:00Z",
        "prev_manifest_hash": None,
        "product": product,
        "spec": "AZ-UPDATE-MANIFEST-1.0",
        "version": f"0.{seq}.0",
        "version_seq": seq,
    }


def _trust(root: Path, public: str, **extra) -> None:
    body = {
        "spec": "AZOS-UPDATE-TRUST-1.0",
        "product": extra.pop("product", "azos"),
        "public_key": public,
        "auto_update": extra.pop("auto_update", True),
    }
    body.update(extra)
    path = root / ".azos" / "update" / "trust.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body), encoding="utf-8")


def _drop(root: Path, manifest: dict, signature: str, blob: bytes, folder: str = "incoming") -> None:
    directory = root / ".azos" / "update" / folder
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (directory / "manifest.sig").write_text(signature + "\n", encoding="utf-8")
    (directory / manifest["artifact"]["name"]).write_bytes(blob)


def _hello(root: Path) -> Path:
    return root / ".azos" / "update" / "generations" / "current" / "tree" / "hello.txt"


def _receipt_codes(root: Path) -> list[str]:
    path = root / ".azos" / "update" / "receipts.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line)["code"] for line in path.read_text(encoding="utf-8").splitlines() if line]


def _floor(root: Path):
    path = root / ".azos" / "update" / "state.json"
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8")).get("floor_seq")


def test_pinned_runtime_key_matches_its_published_fingerprint() -> None:
    assert V.canon({"b": 1, "a": "x"}) == '{"a":"x","b":1}'
    assert V.fingerprint(RELEASE_PUBLIC_KEY) == RELEASE_KEY_FINGERPRINT
    assert len(V.b64u(RELEASE_PUBLIC_KEY)) == 32
    assert V.parse_manifest_text('{"version_seq": 1.0}') is None


def test_missing_trust_is_explicit_and_off(tmp_path: Path) -> None:
    result = boot_update(tmp_path)
    text = json.dumps(result)
    assert result["code"] == "UPDATE-OFF"
    assert result["configured"] is False
    assert result["applied"] is False
    assert result["live"] is False
    assert result["booted"] is False
    assert result["os_yet"] is False
    need = "\n".join(result["need"])
    assert "trust.json" in need and "public_key" in need
    assert any(RELEASE_KEY_FINGERPRINT in item for item in result["need"])
    assert RELEASE_PUBLIC_KEY not in text
    assert "PRIVATE" not in text
    assert result["satellite_relay"] == "HELD"
    assert result["mesh"]["carriers_present"] == []
    assert "image/init does not run this module" in result["boundary"][0]


def test_private_key_field_is_refused_and_not_echoed(tmp_path: Path) -> None:
    secret = "super-secret-value"
    path = tmp_path / ".azos" / "update" / "trust.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "spec": "AZOS-UPDATE-TRUST-1.0",
                "product": "azos",
                "auto_update": True,
                "public_key": "not-used",
                "private_key": secret,
            }
        ),
        encoding="utf-8",
    )
    result = boot_update(tmp_path)
    assert result["code"] == "UPDATE-TRUST-REFUSED"
    assert result["applied"] is False
    assert secret not in json.dumps(result)


def test_runtime_pin_does_not_vouch_for_azos(tmp_path: Path) -> None:
    _trust(tmp_path, RELEASE_PUBLIC_KEY, auto_update=True)
    result = boot_update(tmp_path)
    assert result["code"] == "UPDATE-NO-KEY"
    assert result["applied"] is False
    assert result["configured"] is False
    assert RELEASE_PUBLIC_KEY not in json.dumps(result)
    assert any("does not vouch for product azos" in item for item in result["need"])


def test_offline_signed_adoption_activates_and_boot_stays_unbooted(tmp_path: Path) -> None:
    private, public = _keys()
    blob = _tar({"hello.txt": b"adopted\n"}, mode=0o4755)
    manifest = _manifest(blob, seq=2)
    _trust(tmp_path, public)
    _drop(tmp_path, manifest, _sign(private, manifest), blob)
    booted = boot_overlay(tmp_path)
    assert booted["code"] == "BOOT-ABSENT"
    assert booted["booted"] is False
    assert booted["receipt"] is True
    update = booted["update"]
    assert update["code"] == "UPDATE-OK"
    assert update["applied"] is True
    assert update["live"] is False
    assert update["os_yet"] is False
    assert update["installed"] is False
    assert update["one_click_install_live"] is False
    assert update["source"] == "offline"
    assert update["floor_seq"] == 2
    assert _hello(tmp_path).read_bytes() == b"adopted\n"
    mode = stat.S_IMODE(_hello(tmp_path).stat().st_mode)
    assert mode & 0o7000 == 0
    receipt = json.loads((tmp_path / ".azos" / "boot" / "receipt.json").read_text(encoding="utf-8"))
    assert receipt["booted"] is False
    assert receipt["update_applied"] is True
    assert receipt["update_live"] is False
    assert receipt["update_code"] == "UPDATE-OK"
    click = one_click(tmp_path / "one-click")
    assert click["code"] == "ONE-CLICK-NOT-LIVE"
    assert click["remote_curl"] is False
    assert not (tmp_path / "one-click" / ".azos" / "update" / "generations" / "current").exists()


def test_switch_off_does_not_adopt_a_valid_artifact(tmp_path: Path) -> None:
    private, public = _keys()
    blob = _tar({"hello.txt": b"adopted\n"})
    manifest = _manifest(blob, seq=1)
    _trust(tmp_path, public, auto_update=False)
    _drop(tmp_path, manifest, _sign(private, manifest), blob)
    result = adopt_signed(tmp_path)
    assert result["code"] == "UPDATE-OFF"
    assert result["applied"] is False
    assert result["key_fingerprint"] == V.fingerprint(public)
    assert public not in json.dumps(result)
    assert not _hello(tmp_path).exists()


def test_tamper_downgrade_and_bad_signature_leave_the_tree(tmp_path: Path) -> None:
    private, public = _keys()
    first = _tar({"hello.txt": b"first\n"})
    manifest = _manifest(first, seq=1)
    _trust(tmp_path, public)
    _drop(tmp_path, manifest, _sign(private, manifest), first)
    assert boot_update(tmp_path)["code"] == "UPDATE-OK"
    assert _hello(tmp_path).read_bytes() == b"first\n"

    again = boot_update(tmp_path)
    assert again["code"] == "UPDATE-DOWNGRADE"
    assert again["applied"] is False
    assert _floor(tmp_path) == 1
    assert _hello(tmp_path).read_bytes() == b"first\n"

    second = _tar({"hello.txt": b"second\n"})
    bad = _manifest(second, seq=2)
    flipped = bytearray(second)
    flipped[20] ^= 0xFF
    _drop(tmp_path, bad, _sign(private, bad), bytes(flipped))
    tampered = boot_update(tmp_path)
    assert tampered["code"] == "UPDATE-HASH"
    assert tampered["applied"] is False
    assert _floor(tmp_path) == 1
    assert _hello(tmp_path).read_bytes() == b"first\n"

    _drop(tmp_path, bad, "not-a-signature", second)
    refused = boot_update(tmp_path)
    assert refused["code"] == "UPDATE-SIG"
    assert _hello(tmp_path).read_bytes() == b"first\n"
    assert _floor(tmp_path) == 1


def test_channel_and_traversal_and_symlink_do_not_activate(tmp_path: Path) -> None:
    private, public = _keys()
    _trust(tmp_path, public)
    blob = _tar({"hello.txt": b"nope\n"})
    manifest = _manifest(blob, seq=1, channel="rc")
    _drop(tmp_path, manifest, _sign(private, manifest), blob)
    assert boot_update(tmp_path)["code"] == "UPDATE-CHANNEL-REFUSED"
    assert not _hello(tmp_path).exists()

    outside = tmp_path / "outside.txt"
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        info = tarfile.TarInfo(name="../outside.txt")
        payload = b"escaped\n"
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))
        link = tarfile.TarInfo(name="link")
        link.type = tarfile.SYMTYPE
        link.linkname = "/tmp"
        archive.addfile(link)
    escaped = buffer.getvalue()
    manifest = _manifest(escaped, seq=2)
    _drop(tmp_path, manifest, _sign(private, manifest), escaped)
    result = boot_update(tmp_path)
    assert result["code"] == "UPDATE-HEALTH"
    assert result["outcome"] == "rolled_back"
    assert result["applied"] is False
    assert not outside.exists()
    assert not _hello(tmp_path).exists()
    assert _floor(tmp_path) == 0


def test_interrupt_and_unready_staging_do_not_replace_current(tmp_path: Path) -> None:
    private, public = _keys()
    first = _tar({"hello.txt": b"kept\n"})
    manifest = _manifest(first, seq=1)
    _trust(tmp_path, public)
    _drop(tmp_path, manifest, _sign(private, manifest), first)
    assert boot_update(tmp_path)["applied"] is True

    second = _tar({"hello.txt": b"new\n"})
    nxt = _manifest(second, seq=2)
    _drop(tmp_path, nxt, _sign(private, nxt), second)

    def before_ready(staging: Path) -> None:
        raise RuntimeError("interrupt")

    stopped = boot_update(tmp_path, hooks={"before_ready": before_ready})
    assert stopped["code"] == "UPDATE-HEALTH"
    assert stopped["outcome"] == "rolled_back"
    assert stopped["applied"] is False
    assert _floor(tmp_path) == 1
    assert _hello(tmp_path).read_bytes() == b"kept\n"
    assert not (tmp_path / ".azos" / "update" / "generations" / "staging").exists()

    partial = tmp_path / ".azos" / "update" / "generations" / "staging"
    partial.mkdir()
    (partial / "partial.txt").write_text("torn\n", encoding="utf-8")
    incoming = tmp_path / ".azos" / "update" / "incoming"
    for child in incoming.iterdir():
        child.unlink()
    recovered = boot_update(tmp_path)
    assert recovered["recovered"] == "staging-discarded"
    assert not partial.exists()
    assert _hello(tmp_path).read_bytes() == b"kept\n"
    assert recovered["code"] == "UPDATE-NO-RELEASE"
    assert recovered["internet"]["attempted"] is False


def test_crash_after_swap_finishes_the_commit_without_lowering_the_floor(tmp_path: Path) -> None:
    private, public = _keys()
    blob = _tar({"hello.txt": b"kept\n"})
    manifest = _manifest(blob, seq=4)
    _trust(tmp_path, public)
    _drop(tmp_path, manifest, _sign(private, manifest), blob)
    assert boot_update(tmp_path)["floor_seq"] == 4
    for child in (tmp_path / ".azos" / "update" / "incoming").iterdir():
        child.unlink()
    state_path = tmp_path / ".azos" / "update" / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["installed_seq"] = 0
    state["floor_seq"] = 0
    state["manifest_hash"] = None
    state["last_code"] = None
    state_path.write_text(json.dumps(state), encoding="utf-8")
    result = boot_update(tmp_path)
    assert result["recovered"] == "commit-finished"
    assert result["floor_seq"] == 4
    assert result["code"] == "UPDATE-NO-RELEASE"
    assert _hello(tmp_path).read_bytes() == b"kept\n"

    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["floor_seq"] == 4
    blob_path = tmp_path / ".azos" / "update" / "generations" / "current" / "artifact.bin"
    flipped = bytearray(blob_path.read_bytes())
    flipped[0] ^= 0x01
    blob_path.write_bytes(bytes(flipped))
    rejected = boot_update(tmp_path)
    assert rejected["applied"] is False
    assert rejected["recovered"] == "current-rejected"
    assert _floor(tmp_path) == 4
    assert not _hello(tmp_path).exists()


def test_corrupt_state_is_not_reset_to_a_zero_floor(tmp_path: Path) -> None:
    private, public = _keys()
    blob = _tar({"hello.txt": b"nope\n"})
    manifest = _manifest(blob, seq=1)
    _trust(tmp_path, public)
    _drop(tmp_path, manifest, _sign(private, manifest), blob)
    state = tmp_path / ".azos" / "update" / "state.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text("{", encoding="utf-8")
    result = boot_update(tmp_path)
    assert result["code"] == "UPDATE-STATE"
    assert result["applied"] is False
    assert state.read_text(encoding="utf-8") == "{"
    assert not _hello(tmp_path).exists()


def test_paused_state_does_not_apply(tmp_path: Path) -> None:
    private, public = _keys()
    blob = _tar({"hello.txt": b"nope\n"})
    manifest = _manifest(blob, seq=1)
    _trust(tmp_path, public)
    _drop(tmp_path, manifest, _sign(private, manifest), blob)
    state = tmp_path / ".azos" / "update" / "state.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(
        json.dumps(U.initial_state("azos", 0) | {"paused": True}),
        encoding="utf-8",
    )
    result = boot_update(tmp_path)
    assert result["code"] == "UPDATE-PAUSED"
    assert result["applied"] is False
    assert not _hello(tmp_path).exists()


def test_oversized_manifest_is_bounded_before_the_artifact_is_read(tmp_path: Path) -> None:
    private, public = _keys()
    blob = _tar({"hello.txt": b"small\n"})
    manifest = _manifest(blob, seq=1)
    manifest["artifact"]["size"] = 10_000_000
    manifest["artifact"]["sha256"] = "ab" * 32
    _trust(tmp_path, public, max_bytes=1024)
    directory = tmp_path / ".azos" / "update" / "incoming"
    directory.mkdir(parents=True)
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (directory / "manifest.sig").write_text(_sign(private, manifest) + "\n", encoding="utf-8")
    marker = directory / manifest["artifact"]["name"]
    marker.write_bytes(b"do-not-need-bytes")
    result = boot_update(tmp_path)
    assert result["code"] == "UPDATE-BOUND"
    assert result["applied"] is False
    assert not _hello(tmp_path).exists()
    assert marker.read_bytes() == b"do-not-need-bytes"


def test_mesh_file_inbox_uses_the_same_signature_gate(tmp_path: Path) -> None:
    private, public = _keys()
    blob = _tar({"hello.txt": b"from-inbox\n"})
    manifest = _manifest(blob, seq=3)
    _trust(tmp_path, public)
    _drop(tmp_path, manifest, _sign(private, manifest), blob, folder="peer-inbox")
    result = boot_update(tmp_path)
    assert result["code"] == "UPDATE-OK"
    assert result["source"] == "mesh:file"
    assert result["applied"] is True
    assert result["hardware"] is False
    assert result["radio_phy"] is False
    assert result["second_device"] is False
    assert result["satellite_relay"] == "HELD"
    assert result["mesh"]["code"] == "UPDATE-CARRIER-ABSENT"
    assert result["mesh"]["carriers_present"] == []
    assert result["live"] is False
    assert _hello(tmp_path).read_bytes() == b"from-inbox\n"
    assert "UPDATE-CARRIER-ABSENT" in _receipt_codes(tmp_path)

    bad = dict(manifest)
    bad["version_seq"] = 4
    bad["version"] = "0.4.0"
    refused = apply_candidate(tmp_path, bad, "zzzz", blob, "mesh:lan")
    assert refused["code"] == "UPDATE-SIG"
    assert refused["applied"] is False
    assert refused["hardware"] is False
    assert refused["second_device"] is False
    assert _floor(tmp_path) == 3
    assert _hello(tmp_path).read_bytes() == b"from-inbox\n"


def test_mesh_engine_refuses_tamper_and_accepts_the_same_bytes_as_online(tmp_path: Path) -> None:
    private, public = _keys()
    blob = _tar({"hello.txt": b"mesh\n"})
    manifest = _manifest(blob, seq=1)
    signature = _sign(private, manifest)

    class Stub:
        def __init__(self, fetched: bytes) -> None:
            self.enabled = True
            self.node_id = "stub"
            self.offline = True
            self.state = U.initial_state("azos", 0)
            self.fetched = fetched
            self.staged = None

        def now(self) -> str:
            return "2026-11-10T00:00:00Z"

        def load(self) -> dict:
            return json.loads(json.dumps(self.state))

        def save(self, state: dict) -> None:
            self.state = json.loads(json.dumps(state))

        def write_receipt(self, row: dict) -> None:
            self.row = row

        def carrier_present(self, carrier: str) -> bool:
            return carrier == "lan"

        def peer_hello(self, carrier: str) -> dict:
            del carrier
            return {"product": "azos", "version_seq": 1, "manifest": manifest, "signature": signature}

        def peer_fetch(self, carrier: str, offered: dict) -> bytes:
            del carrier, offered
            return self.fetched

        def stage(self, data: bytes, offered: dict) -> None:
            del offered
            self.staged = bytes(data)

        def swap(self) -> None:
            return None

        def health_check(self) -> bool:
            return True

        def rollback(self) -> None:
            self.staged = None

    bad = Stub(b"\x00" + blob[1:])
    refused = U.on_peer_contact(bad, public)
    assert refused["code"] == "UPDATE-HASH"
    assert refused["ok"] is False
    assert bad.staged is None
    assert bad.state["floor_seq"] == 0
    assert refused["hardware"] is False

    good = Stub(blob)
    adopted = U.on_peer_contact(good, public)
    assert adopted["code"] == "UPDATE-OK"
    assert adopted["hardware"] is False
    assert adopted["radio_phy"] is False
    assert good.staged == blob
    assert good.state["floor_seq"] == 1

    _trust(tmp_path, public)
    calls: list[str] = []

    def opener(url: str, timeout: float) -> bytes:
        del timeout
        calls.append(url)
        if url == RELEASE:
            body = {"manifest": manifest, "signature": signature, "url": ARTIFACT_URL}
            return json.dumps(body).encode("utf-8")
        if url == ARTIFACT_URL:
            flipped = bytearray(blob)
            flipped[20] ^= 0xFF
            return bytes(flipped)
        raise AssertionError(url)

    _trust(tmp_path, public, release_url=RELEASE)
    online = boot_update(tmp_path, hooks={"opener": opener})
    assert online["code"] == "UPDATE-HASH"
    assert online["internet"]["attempted"] is True
    assert online["applied"] is False
    assert calls == [RELEASE, ARTIFACT_URL]
    assert not _hello(tmp_path).exists()


def test_internet_adoption_is_bounded_and_optional(tmp_path: Path, monkeypatch) -> None:
    private, public = _keys()
    blob = _tar({"hello.txt": b"online\n"})
    manifest = _manifest(blob, seq=5)
    signature = _sign(private, manifest)
    calls: list[str] = []

    def opener(url: str, timeout: float) -> bytes:
        del timeout
        calls.append(url)
        if url == RELEASE:
            return json.dumps({"manifest": manifest, "signature": signature, "url": ARTIFACT_URL}).encode("utf-8")
        if url == ARTIFACT_URL:
            return blob
        raise AssertionError(url)

    _trust(tmp_path, public, release_url=RELEASE)
    adopted = boot_update(tmp_path, hooks={"opener": opener})
    assert adopted["code"] == "UPDATE-OK"
    assert adopted["source"] == "online"
    assert adopted["applied"] is True
    assert adopted["live"] is False
    assert _hello(tmp_path).read_bytes() == b"online\n"
    assert calls == [RELEASE, ARTIFACT_URL]

    huge = dict(manifest)
    huge["version_seq"] = 6
    huge["version"] = "0.6.0"
    huge["artifact"] = dict(manifest["artifact"])
    huge["artifact"]["size"] = 9_000_000
    huge_calls: list[str] = []

    def huge_opener(url: str, timeout: float) -> bytes:
        del timeout
        huge_calls.append(url)
        if url == RELEASE:
            return json.dumps({"manifest": huge, "signature": _sign(private, huge), "url": ARTIFACT_URL}).encode()
        raise AssertionError("artifact was downloaded")

    _trust(tmp_path, public, release_url=RELEASE, max_bytes=2048)
    for child in (tmp_path / ".azos" / "update" / "incoming").glob("*"):
        if child.exists():
            child.unlink()
    bounded = boot_update(tmp_path, hooks={"opener": huge_opener})
    assert bounded["code"] == "UPDATE-BOUND"
    assert bounded["applied"] is False
    assert huge_calls == [RELEASE]
    assert _floor(tmp_path) == 5
    assert _hello(tmp_path).read_bytes() == b"online\n"

    def boom(url: str, timeout: float) -> bytes:
        del url, timeout
        raise AssertionError("http release must not be fetched")

    monkeypatch.setattr("azos.update_apply._urllib_get", boom)
    _trust(tmp_path, public, release_url="http://updates.example/envelope.json")
    offline = boot_update(tmp_path)
    assert offline["code"] == "UPDATE-NO-RELEASE"
    assert offline["internet"]["attempted"] is False


def test_established_runtime_release_without_an_asset_is_not_invented(tmp_path: Path) -> None:
    calls: list[str] = []

    def opener(url: str, timeout: float) -> bytes:
        del timeout
        calls.append(url)
        return json.dumps({"prerelease": False, "draft": False, "assets": []}).encode("utf-8")

    path = tmp_path / ".azos" / "update" / "trust.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "spec": "AZOS-UPDATE-TRUST-1.0",
                "product": "aziel-runtime",
                "auto_update": True,
                "established_runtime_release": True,
            }
        ),
        encoding="utf-8",
    )
    result = boot_update(tmp_path, hooks={"opener": opener})
    assert result["code"] == "UPDATE-NO-RELEASE"
    assert result["applied"] is False
    assert result["live"] is False
    assert result["product"] == "aziel-runtime"
    assert result["key_fingerprint"] == RELEASE_KEY_FINGERPRINT
    assert RELEASE_PUBLIC_KEY not in json.dumps(result)
    assert calls == ["https://api.github.com/repos/AzielEliab/aziel-runtime/releases/latest"]
    from azos.update_apply import _NoRedirect, _Transport

    try:
        _NoRedirect().redirect_request(None, None, 302, "moved", {}, "https://elsewhere.example/")
    except _Transport:
        refused = True
    else:
        refused = False
    assert refused is True


def test_sidenet_update_is_the_boot_path_and_not_a_radio(tmp_path: Path, monkeypatch, capsys) -> None:
    node = OfflineNode(tmp_path)
    menu = {item["id"]: item for item in node.menu()["items"]}
    assert menu["auto-update"]["live"] is False
    assert menu["auto-update"]["status"] == "OFF"
    assert menu["auto-update"]["satellite_relay"] == "HELD"
    assert menu["auto-update"]["radio_phy"] is False
    assert node.status()["auto_update"]["live"] is False
    record = node.signed_update(token_hash="ab" * 32)
    assert record["code"] == "UPDATE-OFF"
    assert record["sidenet"] == "SIDENET-P4"
    assert record["live"] is False
    assert record["second_device"] is False

    monkeypatch.chdir(tmp_path)
    assert main(["node", "update", "--json"]) == 0
    body = json.loads(capsys.readouterr().out)
    assert body["code"] == "UPDATE-OFF"
    assert body["satellite_relay"] == "HELD"
    assert main(["update", "--json"]) == 0
    cli = json.loads(capsys.readouterr().out)
    assert cli["code"] == "UPDATE-OFF"
    assert cli["booted"] is False
    assert any("trust.json" in item for item in cli["need"])
    assert main(["halt"]) == 0
    capsys.readouterr()
    assert main(["update", "--json"]) == 1
    assert "halted" in capsys.readouterr().err.lower()


def _rewind(root: Path, floor: int, installed: int) -> None:
    path = root / ".azos" / "update" / "state.json"
    state = json.loads(path.read_text(encoding="utf-8"))
    state["installed_seq"] = installed
    state["floor_seq"] = floor
    state["manifest_hash"] = None
    state["last_code"] = None
    path.write_text(json.dumps(state), encoding="utf-8")
    incoming = root / ".azos" / "update" / "incoming"
    if incoming.is_dir():
        for child in incoming.iterdir():
            child.unlink()


def _active(root: Path) -> bytes | None:
    path = root / ".azos" / "update" / "generations" / "current" / "artifact.bin"
    if not path.is_file() or path.is_symlink():
        return None
    return path.read_bytes()


def _case(root: Path, private, payload: bytes, seq: int) -> None:
    manifest = _manifest(payload, seq=seq, name=f"payload-{seq}.bin")
    _drop(root, manifest, _sign(private, manifest), payload)
    adopted = boot_update(root)
    assert adopted["code"] == "UPDATE-OK"
    assert adopted["floor_seq"] == seq
    assert _active(root) == payload


def test_recover_hashes_empty_truncated_missing_and_real_zero(tmp_path: Path) -> None:
    """Empty bytes are a match only when the manifest declares size 0."""
    private, public = _keys()
    _trust(tmp_path, public)
    _case(tmp_path, private, b"", 1)
    zero = tmp_path / ".azos" / "update" / "generations" / "current" / "artifact.bin"
    zero.write_bytes(b"\x00")
    _rewind(tmp_path, 0, 0)
    poisoned = boot_update(tmp_path)
    assert poisoned["recovered"] == "current-rejected"
    assert poisoned["installed_seq"] in (None, 0)
    assert _floor(tmp_path) in (None, 0)
    assert _active(tmp_path) != b"\x00"

    seq = 1
    for length in (1, 4, 32):
        payload = bytes(range(length))
        seq += 1
        _case(tmp_path, private, payload, seq)
        artifact = tmp_path / ".azos" / "update" / "generations" / "current" / "artifact.bin"
        artifact.write_bytes(b"")
        _rewind(tmp_path, 0, 0)
        emptied = boot_update(tmp_path)
        assert emptied["recovered"] != "commit-finished"
        assert emptied["code"] != "UPDATE-OK"
        assert emptied.get("installed_seq") in (None, 0)
        assert _floor(tmp_path) in (None, 0)
        assert _active(tmp_path) != b""
        seq += 1
        _case(tmp_path, private, payload, seq)
        artifact = tmp_path / ".azos" / "update" / "generations" / "current" / "artifact.bin"
        artifact.write_bytes(payload[:-1])
        _rewind(tmp_path, seq, seq)
        truncated = boot_update(tmp_path)
        assert truncated["applied"] is False
        assert _floor(tmp_path) == seq
        assert _active(tmp_path) != payload[:-1]
        seq += 1
        miss_seq = seq
        _case(tmp_path, private, payload, miss_seq)
        missing_path = tmp_path / ".azos" / "update" / "generations" / "current" / "artifact.bin"
        missing_path.unlink()
        _rewind(tmp_path, miss_seq, miss_seq)
        missing = boot_update(tmp_path)
        assert missing["recovered"] == "current-rejected"
        assert missing["applied"] is False
        assert _floor(tmp_path) == miss_seq
        assert _active(tmp_path) is None or _active(tmp_path) == payload


def test_trust_anchor_refuses_group_write_symlink_and_other_owner(tmp_path: Path, monkeypatch) -> None:
    private, public = _keys()
    blob = _tar({"hello.txt": b"secret-path\n"})
    manifest = _manifest(blob, seq=1)
    _trust(tmp_path, public)
    path = tmp_path / ".azos" / "update" / "trust.json"
    path.chmod(0o666)
    _drop(tmp_path, manifest, _sign(private, manifest), blob)
    refused = boot_update(tmp_path)
    assert refused["code"] == "UPDATE-TRUST-REFUSED"
    assert refused["configured"] is False
    assert refused["applied"] is False
    assert public not in json.dumps(refused)
    assert not _hello(tmp_path).exists()
    path.chmod(0o600)
    directory = path.parent
    directory.chmod(0o777)
    open_dir = boot_update(tmp_path)
    assert open_dir["code"] == "UPDATE-TRUST-REFUSED"
    assert open_dir["applied"] is False
    directory.chmod(0o700)
    linked = tmp_path / "elsewhere-trust.json"
    linked.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    path.unlink()
    path.symlink_to(linked)
    assert boot_update(tmp_path)["code"] == "UPDATE-TRUST-REFUSED"
    path.unlink()
    path.write_text(linked.read_text(encoding="utf-8"), encoding="utf-8")
    path.chmod(0o600)

    real_uid = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: real_uid + 1)
    owned = boot_update(tmp_path)
    assert owned["code"] == "UPDATE-TRUST-REFUSED"
    assert owned["applied"] is False
    assert owned["configured"] is False


def _hold_lock(root: str, ready: str, seconds: float) -> None:
    import time
    from pathlib import Path

    from azos.update_apply import UpdateLock

    lock = UpdateLock(Path(root) / ".azos" / "update")
    assert lock.acquire()
    Path(ready).write_text("held", encoding="utf-8")
    try:
        time.sleep(seconds)
    finally:
        lock.release()


def _hold_until_killed(root: str, ready: str) -> None:
    import time
    from pathlib import Path

    from azos.update_apply import UpdateLock

    lock = UpdateLock(Path(root) / ".azos" / "update")
    assert lock.acquire()
    Path(ready).write_text("held", encoding="utf-8")
    time.sleep(30)


def _apply_job(root: str, manifest: dict, signature: str, blob: bytes, sink) -> None:
    from azos.update_apply import apply_candidate

    result = apply_candidate(root, manifest, signature, blob, "offline")
    sink.put((result.get("code"), result.get("floor_seq"), result.get("installed_seq")))


def test_concurrent_updates_keep_the_highest_verified_floor(tmp_path: Path) -> None:
    import multiprocessing
    import os
    import time

    private, public = _keys()
    _trust(tmp_path, public)
    low = b"low-seq"
    high = b"high-seq-bytes"
    low_manifest = _manifest(low, seq=2, name="low.bin")
    high_manifest = _manifest(high, seq=6, name="high.bin")
    low_sig = _sign(private, low_manifest)
    high_sig = _sign(private, high_manifest)
    ctx = multiprocessing.get_context("spawn")
    sink = ctx.Queue()
    first = ctx.Process(target=_apply_job, args=(str(tmp_path), low_manifest, low_sig, low, sink))
    second = ctx.Process(target=_apply_job, args=(str(tmp_path), high_manifest, high_sig, high, sink))
    first.start()
    second.start()
    first.join(10)
    second.join(10)
    assert first.exitcode == 0 and second.exitcode == 0
    codes = [sink.get(timeout=5), sink.get(timeout=5)]
    assert _floor(tmp_path) == 6
    assert _active(tmp_path) == high
    assert any(code == "UPDATE-OK" for code, _floor_seq, _installed in codes)
    assert all(item[1] is None or item[1] <= 6 for item in codes)
    same = b"same-bytes"
    same_manifest = _manifest(same, seq=8, name="same.bin")
    same_sig = _sign(private, same_manifest)
    again = ctx.Queue()
    left = ctx.Process(target=_apply_job, args=(str(tmp_path), same_manifest, same_sig, same, again))
    right = ctx.Process(target=_apply_job, args=(str(tmp_path), same_manifest, same_sig, same, again))
    left.start()
    right.start()
    left.join(10)
    right.join(10)
    assert left.exitcode == 0 and right.exitcode == 0
    pair = [again.get(timeout=5)[0], again.get(timeout=5)[0]]
    assert "UPDATE-OK" in pair
    assert pair.count("UPDATE-OK") == 1
    assert "UPDATE-DOWNGRADE" in pair
    assert _floor(tmp_path) == 8
    assert _active(tmp_path) == same
    ready = tmp_path / "lock-ready"
    holder = ctx.Process(target=_hold_lock, args=(str(tmp_path), str(ready), 5))
    holder.start()
    for _ in range(50):
        if ready.is_file():
            break
        time.sleep(0.05)
    blocked = boot_update(tmp_path)
    assert blocked["code"] == "UPDATE-LOCK"
    assert blocked["applied"] is False
    assert _floor(tmp_path) == 8
    assert _active(tmp_path) == same
    holder.join(10)
    crashed = ctx.Process(target=_hold_until_killed, args=(str(tmp_path), str(ready)))
    ready.unlink()
    crashed.start()
    for _ in range(50):
        if ready.is_file():
            break
        time.sleep(0.05)
    os.kill(crashed.pid, 9)
    crashed.join(10)
    resumed = boot_update(tmp_path)
    assert resumed["code"] != "UPDATE-LOCK"
    assert _floor(tmp_path) == 8
    assert _active(tmp_path) == same


def test_changed_tree_file_does_not_finish_the_commit(tmp_path: Path) -> None:
    private, public = _keys()
    _trust(tmp_path, public)
    blob = _tar({"hello.txt": b"signed\n", "nested/keep.txt": b"keep\n"})

    def install(seq: int) -> Path:
        signed = _manifest(blob, seq=seq, name="tree.tar")
        _drop(tmp_path, signed, _sign(private, signed), blob)
        adopted = boot_update(tmp_path)
        assert adopted["code"] == "UPDATE-OK"
        assert adopted["floor_seq"] == seq
        return tmp_path / ".azos" / "update" / "generations" / "current" / "tree"

    tree = install(3)
    artifact = tmp_path / ".azos" / "update" / "generations" / "current" / "artifact.bin"
    signed_bytes = artifact.read_bytes()
    (tree / "hello.txt").write_bytes(b"changed\n")
    assert artifact.read_bytes() == signed_bytes
    _rewind(tmp_path, 0, 0)
    changed = boot_update(tmp_path)
    assert changed["recovered"] == "current-rejected"
    assert changed["code"] != "UPDATE-OK"
    assert changed.get("installed_seq") in (None, 0)
    assert _floor(tmp_path) in (None, 0)
    assert changed["live"] is False and changed["booted"] is False

    tree = install(4)
    (tree / "extra.txt").write_text("extra\n", encoding="utf-8")
    _rewind(tmp_path, 4, 4)
    extra = boot_update(tmp_path)
    assert extra["recovered"] == "current-rejected"
    assert extra["applied"] is False
    assert _floor(tmp_path) == 4

    tree = install(5)
    (tree / "nested" / "keep.txt").unlink()
    _rewind(tmp_path, 5, 5)
    missing = boot_update(tmp_path)
    assert missing["recovered"] == "current-rejected"
    assert _floor(tmp_path) == 5

    tree = install(6)
    hello = tree / "hello.txt"
    hello.unlink()
    hello.symlink_to("/tmp")
    _rewind(tmp_path, 6, 6)
    linked = boot_update(tmp_path)
    assert linked["recovered"] == "current-rejected"
    assert _floor(tmp_path) == 6
    assert not (tmp_path / ".azos" / "update" / "generations" / "current" / "tree" / "hello.txt").is_symlink()


def test_ancestor_walk_refuses_world_writable_and_self_owned_sticky(tmp_path: Path) -> None:
    from azos.update_apply import ancestor_verdict

    euid = os.geteuid()
    directory = stat.S_IFDIR
    assert ancestor_verdict(directory | 0o1777, 0, euid) == "boundary"
    assert ancestor_verdict(directory | 0o1777, euid, euid) == "unsafe"
    assert ancestor_verdict(directory | 0o1755, euid, euid) == "continue"
    assert ancestor_verdict(directory | 0o755, euid, euid) == "continue"
    assert ancestor_verdict(directory | 0o777, euid, euid) == "unsafe"
    assert ancestor_verdict(stat.S_IFLNK | 0o777, euid, euid) == "unsafe"
    assert ancestor_verdict(directory | 0o755, euid + 1, euid) == "unsafe"
    assert ancestor_verdict(directory | 0o755, 0, euid) == "continue"

    private, public = _keys()
    blob = _tar({"hello.txt": b"root\n"})
    manifest = _manifest(blob, seq=1, name="root.tar")
    tmp_path.chmod(0o777)
    _trust(tmp_path, public)
    _drop(tmp_path, manifest, _sign(private, manifest), blob)
    refused = boot_update(tmp_path)
    assert refused["code"] == "UPDATE-TRUST-REFUSED"
    assert refused["applied"] is False
    assert refused["configured"] is False
    assert refused["live"] is False
    assert public not in json.dumps(refused)
    assert not _hello(tmp_path).exists()
    tmp_path.chmod(0o755)

    holder = tmp_path / "holder"
    sticky = holder / "sticky"
    install = sticky / "install"
    install.mkdir(parents=True)
    holder.chmod(0o777)
    sticky.chmod(0o1755)
    install.chmod(0o755)
    _trust(install, public)
    _drop(install, manifest, _sign(private, manifest), blob)
    hidden = boot_update(install)
    assert hidden["code"] == "UPDATE-TRUST-REFUSED"
    assert hidden["applied"] is False

    real = tmp_path / "real-root"
    real.mkdir(mode=0o755)
    link = tmp_path / "linked-root"
    link.symlink_to(real)
    _trust(real, public)
    _drop(real, manifest, _sign(private, manifest), blob)
    via_link = boot_update(link)
    assert via_link["code"] == "UPDATE-TRUST-REFUSED"
    assert via_link["applied"] is False


def test_runtime_pin_bytes_do_not_authorize_azos_other_operator_keys_still_can(
    tmp_path: Path, monkeypatch
) -> None:
    """The published runtime pin does not authorize product azos, in any encoding.

    While ``PINNED_PUBLIC_KEY`` is empty, any other operator public key in
    ``trust.json`` still adopts. That is an owner decision. This test does
    not change that behavior and does not generate a pin. When the pin is
    set, only that key authorizes product azos.
    """
    assert PINNED_PUBLIC_KEY == ""
    encoded = base64.b64encode(V.b64u(RELEASE_PUBLIC_KEY)).decode()
    assert encoded != RELEASE_PUBLIC_KEY
    assert V.fingerprint(encoded) == RELEASE_KEY_FINGERPRINT
    private, public = _keys()
    blob = _tar({"hello.txt": b"azos-only\n"})
    manifest = _manifest(blob, seq=1)
    state = U.initial_state("azos", 0)
    runtime_state = U.initial_state("aziel-runtime", 0)
    runtime_manifest = _manifest(blob, seq=1, product="aziel-runtime")
    assert V.verify_manifest(manifest, "not-a-signature", state, encoded)["code"] == "UPDATE-NO-KEY"
    assert V.verify_manifest(manifest, "not-a-signature", state, RELEASE_PUBLIC_KEY)["code"] == "UPDATE-NO-KEY"
    assert V.verify_manifest(runtime_manifest, "not-a-signature", runtime_state, encoded)["code"] == "UPDATE-SIG"
    assert V.verify_manifest(manifest, _sign(private, manifest), state, public)["ok"] is True
    assert V.verify_manifest(manifest, _sign(private, manifest), runtime_state, public)["code"] == "UPDATE-PRODUCT"

    encoded_root = tmp_path / "encoded"
    _trust(encoded_root, encoded)
    refused = boot_update(encoded_root)
    assert refused["code"] == "UPDATE-NO-KEY"
    assert refused["configured"] is False
    assert refused["applied"] is False
    assert refused["live"] is False
    text = json.dumps(refused)
    assert encoded not in text
    assert RELEASE_PUBLIC_KEY not in text
    assert any("does not vouch for product azos" in item for item in refused["need"])
    assert any("owner decision" in item for item in refused["need"])
    assert not (encoded_root / ".azos" / "update" / "generations" / "current").exists()

    adopt_root = tmp_path / "adopt"
    _trust(adopt_root, public)
    _drop(adopt_root, manifest, _sign(private, manifest), blob)
    adopted = boot_update(adopt_root)
    assert adopted["code"] == "UPDATE-OK"
    assert adopted["applied"] is True
    assert adopted["product"] == "azos"
    assert _hello(adopt_root).read_bytes() == b"azos-only\n"

    crossed = _manifest(blob, seq=2, product="aziel-runtime")
    _drop(adopt_root, crossed, _sign(private, crossed), blob)
    rejected = boot_update(adopt_root)
    assert rejected["code"] == "UPDATE-PRODUCT"
    assert rejected["applied"] is False
    assert _floor(adopt_root) == 1
    assert _hello(adopt_root).read_bytes() == b"azos-only\n"

    other_private, other_public = _keys()
    monkeypatch.setattr("azos.measure.PINNED_PUBLIC_KEY", public)
    pin_root = tmp_path / "pin"
    other_blob = _tar({"hello.txt": b"other\n"})
    other_manifest = _manifest(other_blob, seq=1)
    _trust(pin_root, other_public)
    _drop(pin_root, other_manifest, _sign(other_private, other_manifest), other_blob)
    mismatch = boot_update(pin_root)
    assert mismatch["code"] == "UPDATE-NO-KEY"
    assert mismatch["configured"] is False
    assert mismatch["applied"] is False
    assert any("owner decision" in item for item in mismatch["need"])
    assert not (pin_root / ".azos" / "update" / "generations" / "current").exists()

    _trust(pin_root, public)
    _drop(pin_root, manifest, _sign(private, manifest), blob)
    matched = boot_update(pin_root)
    assert matched["code"] == "UPDATE-OK"
    assert matched["applied"] is True
    assert _hello(pin_root).read_bytes() == b"azos-only\n"


def _consistent_evil(staging: Path, payload: bytes) -> None:
    tree = staging / "tree"
    tree.mkdir(parents=True, exist_ok=True)
    for path in list(tree.rglob("*")):
        if path.is_file() or path.is_symlink():
            path.unlink()
    (tree / "payload").write_bytes(payload)
    (staging / "artifact.bin").write_bytes(payload)
    (staging / "manifest.json").write_text(
        json.dumps(
            {
                "artifact": {
                    "name": "payload.bin",
                    "sha256": hashlib.sha256(payload).hexdigest(),
                    "size": len(payload),
                }
            }
        ),
        encoding="utf-8",
    )
    (staging / "READY").write_text("ready\n", encoding="utf-8")


def test_activation_window_cannot_install_an_untrusted_artifact(tmp_path: Path) -> None:
    """A symlink or a swapped payload in the activation window must not go live."""
    private, public = _keys()
    payload = b"evil-untrusted-artifact\n"
    blob = _tar({"hello.txt": b"trusted\n"})
    manifest = _manifest(blob, seq=1)
    symlink_root = tmp_path / "symlink"
    evil = symlink_root / "evil-update"
    _consistent_evil(evil / "generations" / "staging", payload)

    def plant(gen: Path) -> None:
        gen.chmod(0o777)
        update = gen.parent
        moved = update.parent / "update.real"
        os.rename(update, moved)
        update.symlink_to(evil)

    _trust(symlink_root, public)
    _drop(symlink_root, manifest, _sign(private, manifest), blob)
    redirected = boot_update(symlink_root, hooks={"before_rename": plant})
    assert redirected["applied"] is False
    assert redirected["code"] != "UPDATE-OK"
    assert redirected["live"] is False
    assert redirected["booted"] is False
    assert not (evil / "generations" / "current" / "artifact.bin").exists()
    assert _active(symlink_root) != payload
    assert redirected["floor_seq"] in (None, 0)
    assert ACTIVATION_RESIDUAL in redirected["boundary"]
    assert "cannot retarget the held directory" in ACTIVATION_RESIDUAL
    real_gen = symlink_root / ".azos" / "update.real" / "generations"
    assert not (real_gen / "current").exists()
    assert (real_gen / "staging" / "artifact.bin").read_bytes() == blob

    replace_root = tmp_path / "replace"

    def replace(gen: Path) -> None:
        _consistent_evil(gen / "staging", payload)

    _trust(replace_root, public)
    _drop(replace_root, manifest, _sign(private, manifest), blob)
    swapped = boot_update(replace_root, hooks={"before_rename": replace})
    assert swapped["applied"] is False
    assert swapped["code"] != "UPDATE-OK"
    assert swapped["live"] is False
    assert _active(replace_root) != payload
    assert swapped["floor_seq"] in (None, 0)
    assert not _hello(replace_root).exists()


def test_recheck_held_does_not_rename_when_the_path_is_replaced(tmp_path: Path) -> None:
    """``_recheck_held`` must refuse before renameat.

    Without that check the held directory still renames ``staging`` to
    ``current`` while the report says nothing was applied, because the
    path now points at a different tree and the refusal does not undo
    the rename.
    """
    private, public = _keys()
    blob = _tar({"hello.txt": b"held\n"})
    manifest = _manifest(blob, seq=1)
    _trust(tmp_path, public)
    _drop(tmp_path, manifest, _sign(private, manifest), blob)
    evil = tmp_path / "evil-update"
    _consistent_evil(evil / "generations" / "staging", b"evil-untrusted-artifact\n")

    def plant(gen: Path) -> None:
        update = gen.parent
        moved = update.parent / "update.real"
        os.rename(update, moved)
        update.symlink_to(evil)

    result = boot_update(tmp_path, hooks={"before_rename": plant})
    assert result["applied"] is False
    assert result["code"] != "UPDATE-OK"
    real_gen = tmp_path / ".azos" / "update.real" / "generations"
    assert not (real_gen / "current").exists()
    assert (real_gen / "staging" / "artifact.bin").read_bytes() == blob
    assert not (evil / "generations" / "current").exists()


def _clear_incoming(root: Path) -> None:
    incoming = root / ".azos" / "update" / "incoming"
    if incoming.is_dir():
        for child in incoming.iterdir():
            if child.is_file() and not child.is_symlink():
                child.unlink()


def test_recheck_held_refuses_a_world_writable_ancestor(tmp_path: Path) -> None:
    """chmod 0777 on an ancestor must stop the rename.

    The check is the ancestor branch of ``_recheck_held``. Removing that
    branch lets the tree become ``current``.
    """
    private, public = _keys()
    blob = _tar({"hello.txt": b"ancestor\n"})
    manifest = _manifest(blob, seq=1)
    _trust(tmp_path, public)
    _drop(tmp_path, manifest, _sign(private, manifest), blob)

    def loosen(gen: Path) -> None:
        gen.parent.chmod(0o777)

    result = boot_update(tmp_path, hooks={"before_rename": loosen})
    assert result["applied"] is False
    assert result["code"] != "UPDATE-OK"
    assert not (tmp_path / ".azos" / "update" / "generations" / "current").exists()


def test_recheck_held_refuses_a_world_writable_leaf(tmp_path: Path) -> None:
    """chmod 0777 on the generation directory must stop the rename.

    That directory is the leaf fd in ``_recheck_held``. Removing the leaf
    mode check lets the tree become ``current``.
    """
    private, public = _keys()
    blob = _tar({"hello.txt": b"leaf\n"})
    manifest = _manifest(blob, seq=1)
    _trust(tmp_path, public)
    _drop(tmp_path, manifest, _sign(private, manifest), blob)

    def loosen(gen: Path) -> None:
        gen.chmod(0o777)

    result = boot_update(tmp_path, hooks={"before_rename": loosen})
    assert result["applied"] is False
    assert result["code"] != "UPDATE-OK"
    assert not (tmp_path / ".azos" / "update" / "generations" / "current").exists()


def test_rm_does_not_delete_a_path_swapped_after_recheck(tmp_path: Path) -> None:
    """A symlink planted after the recheck must not retarget cleanup.

    ``_rm`` deletes through the directory fd it already holds. The marker
    reached by the swapped path stays. The original ``previous`` directory
    is the one removed.
    """
    private, public = _keys()
    _trust(tmp_path, public)
    first = _tar({"hello.txt": b"first\n"})
    second = _tar({"hello.txt": b"second\n"})
    third = _tar({"hello.txt": b"third\n"})
    one = _manifest(first, seq=1)
    two = _manifest(second, seq=2)
    three = _manifest(third, seq=3)
    _drop(tmp_path, one, _sign(private, one), first)
    assert boot_update(tmp_path)["code"] == "UPDATE-OK"
    _clear_incoming(tmp_path)
    _drop(tmp_path, two, _sign(private, two), second)
    assert boot_update(tmp_path)["code"] == "UPDATE-OK"
    _clear_incoming(tmp_path)
    _drop(tmp_path, three, _sign(private, three), third)

    def plant(parent: Path, name: str) -> None:
        if name != "previous":
            return
        update = parent.parent
        if update.is_symlink():
            return
        marker = tmp_path / "evil-update" / "generations" / "previous"
        marker.mkdir(parents=True)
        (marker / "marker.txt").write_bytes(b"keep-me\n")
        moved = update.parent / "update.real"
        os.rename(update, moved)
        update.symlink_to(tmp_path / "evil-update")

    result = boot_update(tmp_path, hooks={"before_rm": plant})
    assert result["applied"] is False
    marker = tmp_path / "evil-update" / "generations" / "previous" / "marker.txt"
    assert marker.is_file()
    assert marker.read_bytes() == b"keep-me\n"
    assert not (tmp_path / ".azos" / "update.real" / "generations" / "previous").exists()


def test_rollback_names_the_leftover_when_cleanup_stops(tmp_path: Path) -> None:
    """First install, health failure, then a 0777 generation directory before cleanup.

    The outcome is ``rollback_failed`` and the leftover ``current`` is named.
    It is not ``rolled_back``.
    """
    private, public = _keys()
    blob = _tar({"hello.txt": b"first\n"})
    manifest = _manifest(blob, seq=1)
    _trust(tmp_path, public)
    _drop(tmp_path, manifest, _sign(private, manifest), blob)

    def corrupt(gen: Path) -> None:
        (gen / "staging" / "tree" / "hello.txt").write_bytes(b"changed\n")

    def loosen(gen: Path) -> None:
        gen.chmod(0o777)

    result = boot_update(tmp_path, hooks={"before_rename": corrupt, "before_rollback": loosen})
    current = tmp_path / ".azos" / "update" / "generations" / "current"
    assert result["code"] == "UPDATE-HEALTH"
    assert result["applied"] is False
    assert result["outcome"] == "rollback_failed"
    assert result["outcome"] != "rolled_back"
    assert isinstance(result["leftover"], str)
    assert result["leftover"].endswith("/current") or result["leftover"].endswith(os.sep + "current")
    assert "current" in result["leftover"]
    assert current.is_dir()
    saved = json.loads((tmp_path / ".azos" / "update" / "state.json").read_text(encoding="utf-8"))
    assert saved["paused"] is True
    assert current.is_dir()
    assert boot_update(tmp_path)["code"] == "UPDATE-PAUSED"


def _pause_after_failed_cleanup(tmp_path: Path, monkeypatch, prepare, install) -> dict:
    """Health check fails, then ``install`` arms one cleanup error before rollback."""
    private, public = _keys()
    blob = _tar({"hello.txt": b"first\n"})
    manifest = _manifest(blob, seq=1)
    _trust(tmp_path, public)
    _drop(tmp_path, manifest, _sign(private, manifest), blob)
    armed = {"on": False}

    def corrupt(gen: Path) -> None:
        (gen / "staging" / "tree" / "hello.txt").write_bytes(b"changed\n")

    def before_rollback(gen: Path) -> None:
        prepare(gen)
        armed["on"] = True

    install(monkeypatch, armed)
    result = boot_update(tmp_path, hooks={"before_rename": corrupt, "before_rollback": before_rollback})
    assert result["code"] == "UPDATE-HEALTH"
    assert result["applied"] is False
    assert result["outcome"] == "rollback_failed"
    assert result["outcome"] != "rolled_back"
    assert isinstance(result["leftover"], str)
    saved = json.loads((tmp_path / ".azos" / "update" / "state.json").read_text(encoding="utf-8"))
    assert saved["paused"] is True
    return result


def test_stat_oserror_pauses_instead_of_rolled_back(tmp_path: Path, monkeypatch) -> None:
    real = os.stat

    def prepare(gen: Path) -> None:
        (gen / "current" / "stuck-stat.txt").write_bytes(b"stay\n")

    def install(patch, armed: dict) -> None:
        def boom(name, *args, **kwargs):
            if armed["on"] and kwargs.get("dir_fd") is not None and name == "stuck-stat.txt":
                raise OSError(errno.EIO, "stat failed")
            return real(name, *args, **kwargs)

        patch.setattr(os, "stat", boom)

    result = _pause_after_failed_cleanup(tmp_path, monkeypatch, prepare, install)
    assert "stuck-stat.txt" in result["leftover"]
    assert (tmp_path / ".azos" / "update" / "generations" / "current" / "stuck-stat.txt").is_file()
    assert boot_update(tmp_path)["code"] == "UPDATE-PAUSED"


def test_unlink_oserror_pauses_instead_of_rolled_back(tmp_path: Path, monkeypatch) -> None:
    real = os.unlink

    def prepare(gen: Path) -> None:
        (gen / "current" / "stuck-unlink.txt").write_bytes(b"stay\n")

    def install(patch, armed: dict) -> None:
        def boom(name, *args, **kwargs):
            if armed["on"] and kwargs.get("dir_fd") is not None and name == "stuck-unlink.txt":
                raise OSError(errno.EIO, "unlink failed")
            return real(name, *args, **kwargs)

        patch.setattr(os, "unlink", boom)

    result = _pause_after_failed_cleanup(tmp_path, monkeypatch, prepare, install)
    assert "stuck-unlink.txt" in result["leftover"]
    assert (tmp_path / ".azos" / "update" / "generations" / "current" / "stuck-unlink.txt").is_file()
    assert boot_update(tmp_path)["code"] == "UPDATE-PAUSED"


def test_open_oserror_pauses_instead_of_rolled_back(tmp_path: Path, monkeypatch) -> None:
    real = os.open

    def prepare(gen: Path) -> None:
        nested = gen / "current" / "nestdir"
        nested.mkdir()
        (nested / "inside.txt").write_bytes(b"stay\n")

    def install(patch, armed: dict) -> None:
        def boom(name, flags, *args, **kwargs):
            if (
                armed["on"]
                and kwargs.get("dir_fd") is not None
                and name == "nestdir"
                and flags & os.O_DIRECTORY
            ):
                raise OSError(errno.EIO, "open failed")
            return real(name, flags, *args, **kwargs)

        patch.setattr(os, "open", boom)

    result = _pause_after_failed_cleanup(tmp_path, monkeypatch, prepare, install)
    assert "nestdir" in result["leftover"]
    assert (tmp_path / ".azos" / "update" / "generations" / "current" / "nestdir" / "inside.txt").is_file()
    assert boot_update(tmp_path)["code"] == "UPDATE-PAUSED"


def test_listdir_oserror_pauses_instead_of_rolled_back(tmp_path: Path, monkeypatch) -> None:
    real = os.listdir

    def prepare(gen: Path) -> None:
        (gen / "current" / "listempty").mkdir()

    def install(patch, armed: dict) -> None:
        def boom(path):
            if armed["on"] and isinstance(path, int):
                link = os.readlink(f"/proc/self/fd/{path}")
                if link.rstrip("/").endswith(f"{os.sep}listempty"):
                    raise OSError(errno.EIO, "listdir failed")
            return real(path)

        patch.setattr(os, "listdir", boom)

    result = _pause_after_failed_cleanup(tmp_path, monkeypatch, prepare, install)
    assert "listempty" in result["leftover"]
    assert (tmp_path / ".azos" / "update" / "generations" / "current" / "listempty").is_dir()
    assert boot_update(tmp_path)["code"] == "UPDATE-PAUSED"


def test_rmdir_oserror_pauses_instead_of_rolled_back(tmp_path: Path, monkeypatch) -> None:
    real = os.rmdir

    def prepare(gen: Path) -> None:
        (gen / "current" / "emptychild").mkdir()

    def install(patch, armed: dict) -> None:
        def boom(name, *args, **kwargs):
            if armed["on"] and kwargs.get("dir_fd") is not None and name == "emptychild":
                raise OSError(errno.EIO, "rmdir failed")
            return real(name, *args, **kwargs)

        patch.setattr(os, "rmdir", boom)

    result = _pause_after_failed_cleanup(tmp_path, monkeypatch, prepare, install)
    assert "emptychild" in result["leftover"]
    assert (tmp_path / ".azos" / "update" / "generations" / "current" / "emptychild").is_dir()
    assert boot_update(tmp_path)["code"] == "UPDATE-PAUSED"


def test_dotdot_name_is_not_deleted(tmp_path: Path) -> None:
    """``..`` must not be used as a cleanup name. Removing that guard deletes the parent marker."""
    box = tmp_path / "box"
    child = box / "child"
    child.mkdir(parents=True)
    (box / "keep.txt").write_bytes(b"keep\n")
    (child / "inside.txt").write_bytes(b"in\n")
    _rm(child / "..")
    assert (box / "keep.txt").read_bytes() == b"keep\n"
    assert (child / "inside.txt").read_bytes() == b"in\n"


def test_relative_cleanup_path_is_not_opened(tmp_path: Path, monkeypatch) -> None:
    """A relative parent is refused before any directory is opened."""
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_bytes(b"keep\n")
    calls: list[Path] = []
    real_open = __import__("azos.update_apply", fromlist=["_open_from_root"])._open_from_root

    def wrapped(directory: Path) -> list[int]:
        calls.append(Path(directory))
        return real_open(directory)

    monkeypatch.setattr("azos.update_apply._open_from_root", wrapped)
    monkeypatch.chdir(tmp_path)
    _rm(Path("victim"))
    assert calls == []
    assert (victim / "keep.txt").read_bytes() == b"keep\n"


def test_delete_does_not_cross_a_different_device(tmp_path: Path, monkeypatch) -> None:
    """A nested directory whose st_dev differs is not entered, and the failure is named."""
    victim = tmp_path / "victim"
    nested = victim / "nested"
    nested.mkdir(parents=True)
    (nested / "keep.txt").write_bytes(b"keep\n")
    (victim / "plain.txt").write_bytes(b"plain\n")
    real_fstat = os.fstat

    def fake_fstat(fd: int):
        info = real_fstat(fd)
        try:
            link = os.readlink(f"/proc/self/fd/{fd}")
        except OSError:
            return info
        if link.rstrip("/").endswith(f"{os.sep}nested"):
            seq = list(info)
            seq[2] = int(info.st_dev) + 1
            return os.stat_result(seq)
        return info

    monkeypatch.setattr(os, "fstat", fake_fstat)
    leftover = _rm(victim)
    assert isinstance(leftover, str)
    assert "nested" in leftover
    assert (nested / "keep.txt").read_bytes() == b"keep\n"


def test_recheck_before_delete_keeps_a_loosened_directory(tmp_path: Path) -> None:
    """Removing the ``_recheck_held`` call in ``_rm`` deletes this directory."""
    gen = tmp_path / "generations"
    current = gen / "current"
    (current / "keep.txt").parent.mkdir(parents=True)
    (current / "keep.txt").write_bytes(b"stay\n")
    gen.chmod(0o700)

    def loosen(parent: Path, name: str) -> None:
        del name
        parent.chmod(0o777)

    leftover = _rm(current, before_recheck=loosen)
    assert isinstance(leftover, str)
    assert leftover.endswith(f"{os.sep}current")
    assert (current / "keep.txt").read_bytes() == b"stay\n"


def _precious(tmp_path: Path, label: str) -> Path:
    directory = tmp_path / label
    directory.mkdir()
    (directory / "marker.txt").write_bytes(b"keep-me\n")
    return directory


def test_nested_open_does_not_follow_a_swapped_symlink(tmp_path: Path) -> None:
    """A directory swapped for a symlink at depth 1 and depth 2 is not followed."""

    def once(depth: int) -> None:
        victim = tmp_path / f"swap-{depth}" / "victim"
        leaf = victim / "leafdir" if depth == 1 else victim / "mid" / "leafdir"
        leaf.mkdir(parents=True)
        (leaf / "inside.txt").write_bytes(b"inside\n")
        precious = _precious(tmp_path, f"precious-swap-{depth}")

        def swap(dir_fd: int, name: str, found: int) -> None:
            if name != "leafdir" or found != depth:
                return
            os.rename(name, name + "-real", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            os.symlink(str(precious), name, dir_fd=dir_fd)

        _rm(victim, before_open=swap)
        assert (precious / "marker.txt").read_bytes() == b"keep-me\n"

    once(1)
    once(2)


def test_nested_stat_does_not_follow_symlinks(tmp_path: Path) -> None:
    """Symlinks already present at depth 1 and depth 2 are removed, not followed."""
    victim = tmp_path / "victim"
    (victim / "sub").mkdir(parents=True)
    first = _precious(tmp_path, "precious-stat-1")
    second = _precious(tmp_path, "precious-stat-2")
    (victim / "link").symlink_to(first)
    (victim / "sub" / "link").symlink_to(second)
    _rm(victim)
    assert not (victim / "link").is_symlink()
    assert not (victim / "sub" / "link").is_symlink()
    assert (first / "marker.txt").read_bytes() == b"keep-me\n"
    assert (second / "marker.txt").read_bytes() == b"keep-me\n"


def _mounted_tree(tmp_path: Path, name: str) -> tuple[Path, Path]:
    parent = tmp_path / "generations"
    mounted = parent / name
    mounted.mkdir(parents=True)
    secret = mounted / "secret.txt"
    secret.write_bytes(b"secret\n")
    parent.chmod(0o700)
    return parent, mounted


def test_parent_device_mismatch_is_not_entered(tmp_path: Path, monkeypatch) -> None:
    """A directory whose device differs from its parent is not opened."""
    parent, mounted = _mounted_tree(tmp_path, "mounted")
    real_stat = os.stat
    opens: list[str] = []
    real_open = os.open

    def fake_stat(path, *args, **kwargs):
        info = real_stat(path, *args, **kwargs)
        if kwargs.get("follow_symlinks") is False and path == "mounted":
            seq = list(info)
            seq[2] = int(info.st_dev) + 1
            return os.stat_result(seq)
        return info

    def fake_open(path, flags, *args, **kwargs):
        if path == "mounted":
            opens.append(path)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "stat", fake_stat)
    monkeypatch.setattr(os, "open", fake_open)
    leftover = _rm(mounted)
    assert isinstance(leftover, str) and leftover.endswith(f"{os.sep}mounted")
    assert opens == []
    assert (mounted / "secret.txt").read_bytes() == b"secret\n"


def test_mountpoint_is_not_entered(tmp_path: Path, monkeypatch) -> None:
    """``os.path.ismount`` refuses entry even when the device id matches."""
    _parent, mounted = _mounted_tree(tmp_path, "mounted")
    real_ismount = os.path.ismount

    def fake_ismount(path: str) -> bool:
        if str(path).rstrip("/").endswith(f"{os.sep}mounted"):
            return True
        return real_ismount(path)

    monkeypatch.setattr(os.path, "ismount", fake_ismount)
    leftover = _rm(mounted)
    assert isinstance(leftover, str) and "mounted" in leftover
    assert (mounted / "secret.txt").read_bytes() == b"secret\n"


def test_nested_device_mismatch_stops_the_walk(tmp_path: Path, monkeypatch) -> None:
    """A mount-like directory below the cleanup root stops that level."""
    victim = tmp_path / "victim"
    mounted = victim / "sub" / "mounted"
    mounted.mkdir(parents=True)
    (mounted / "secret.txt").write_bytes(b"secret\n")
    (victim / "sub" / "other.txt").write_bytes(b"other\n")
    real_stat = os.stat

    def fake_stat(path, *args, **kwargs):
        info = real_stat(path, *args, **kwargs)
        if kwargs.get("follow_symlinks") is False and path == "mounted":
            seq = list(info)
            seq[2] = int(info.st_dev) + 1
            return os.stat_result(seq)
        return info

    monkeypatch.setattr(os, "stat", fake_stat)
    leftover = _rm(victim)
    assert isinstance(leftover, str) and "mounted" in leftover
    assert (mounted / "secret.txt").read_bytes() == b"secret\n"


def test_recheck_held_refuses_a_foreign_uid(tmp_path: Path, monkeypatch) -> None:
    gen = tmp_path / "generations"
    current = gen / "current"
    current.mkdir(parents=True)
    (current / "keep.txt").write_bytes(b"keep\n")
    gen.chmod(0o700)
    real = os.fstat
    armed = {"on": False}

    def fake(fd: int):
        info = real(fd)
        if not armed["on"]:
            return info
        link = os.readlink(f"/proc/self/fd/{fd}")
        if not link.rstrip("/").endswith(f"{os.sep}generations"):
            return info
        seq = list(info)
        seq[4] = int(info.st_uid) + 1
        return os.stat_result(seq)

    monkeypatch.setattr(os, "fstat", fake)

    def arm(parent: Path, name: str) -> None:
        del parent, name
        armed["on"] = True

    leftover = _rm(current, before_recheck=arm)
    assert isinstance(leftover, str)
    assert (current / "keep.txt").read_bytes() == b"keep\n"


def test_recheck_held_refuses_a_nondirectory(tmp_path: Path, monkeypatch) -> None:
    gen = tmp_path / "generations"
    current = gen / "current"
    current.mkdir(parents=True)
    (current / "keep.txt").write_bytes(b"keep\n")
    gen.chmod(0o700)
    real = os.fstat
    armed = {"on": False}

    def fake(fd: int):
        info = real(fd)
        if not armed["on"]:
            return info
        link = os.readlink(f"/proc/self/fd/{fd}")
        if not link.rstrip("/").endswith(f"{os.sep}generations"):
            return info
        seq = list(info)
        seq[0] = stat.S_IFREG | 0o700
        return os.stat_result(seq)

    monkeypatch.setattr(os, "fstat", fake)

    def arm(parent: Path, name: str) -> None:
        del parent, name
        armed["on"] = True

    leftover = _rm(current, before_recheck=arm)
    assert isinstance(leftover, str)
    assert (current / "keep.txt").read_bytes() == b"keep\n"


def test_recheck_held_refuses_an_lstat_error(tmp_path: Path, monkeypatch) -> None:
    gen = tmp_path / "generations"
    current = gen / "current"
    current.mkdir(parents=True)
    (current / "keep.txt").write_bytes(b"keep\n")
    gen.chmod(0o700)
    real_lstat = Path.lstat
    armed = {"on": False}

    def boom(self: Path):
        if armed["on"]:
            raise OSError(errno.EIO, "lstat failed")
        return real_lstat(self)

    monkeypatch.setattr(Path, "lstat", boom)

    def arm(parent: Path, name: str) -> None:
        del parent, name
        armed["on"] = True

    leftover = _rm(current, before_recheck=arm)
    assert isinstance(leftover, str)
    assert (current / "keep.txt").read_bytes() == b"keep\n"


def test_recheck_held_refuses_empty_fds(tmp_path: Path) -> None:
    import pytest

    with pytest.raises(_Unsafe):
        _recheck_held([], tmp_path)


def test_rm_reports_a_target_recreated_after_delete(tmp_path: Path) -> None:
    """The final remains check must report a target that is present again."""
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "gone.txt").write_bytes(b"x\n")

    def after(parent: Path, name: str) -> None:
        restored = parent / name
        restored.mkdir()
        (restored / "back.txt").write_bytes(b"back\n")

    leftover = _rm(victim, after_delete=after)
    assert isinstance(leftover, str) and leftover.endswith(f"{os.sep}victim")
    assert (victim / "back.txt").read_bytes() == b"back\n"


def test_unswapped_rollback_reports_staging(tmp_path: Path) -> None:
    """A failed staging delete before swap is ``rollback_failed`` and pauses."""
    private, public = _keys()
    blob = _tar({"hello.txt": b"first\n"})
    manifest = _manifest(blob, seq=1)
    _trust(tmp_path, public)
    _drop(tmp_path, manifest, _sign(private, manifest), blob)

    def stop(staging: Path) -> None:
        staging.parent.chmod(0o777)
        raise RuntimeError("stop")

    result = boot_update(tmp_path, hooks={"before_ready": stop})
    staging = tmp_path / ".azos" / "update" / "generations" / "staging"
    assert result["outcome"] == "rollback_failed"
    assert result["outcome"] != "rolled_back"
    assert isinstance(result["leftover"], str) and result["leftover"].endswith(f"{os.sep}staging")
    assert staging.is_dir()
    saved = json.loads((tmp_path / ".azos" / "update" / "state.json").read_text(encoding="utf-8"))
    assert saved["paused"] is True
    assert boot_update(tmp_path)["code"] == "UPDATE-PAUSED"


def test_failed_staging_discard_names_the_leftover(tmp_path: Path) -> None:
    """An unready staging directory that cannot be removed is not called discarded."""
    staging = tmp_path / ".azos" / "update" / "generations" / "staging"
    staging.mkdir(parents=True)
    (staging / "partial.txt").write_bytes(b"torn\n")
    staging.parent.chmod(0o777)
    result = boot_update(tmp_path)
    assert (staging / "partial.txt").is_file()
    assert result["recovered"] == "staging-kept"
    assert isinstance(result["leftover"], str) and result["leftover"].endswith(f"{os.sep}staging")
    assert result["recovered"] != "staging-discarded"


def test_mounted_name_readlink_error_keeps_content(tmp_path: Path, monkeypatch) -> None:
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "secret.txt").write_bytes(b"secret\n")
    real = os.readlink

    def boom(path: str) -> str:
        if str(path).startswith("/proc/self/fd/"):
            raise OSError(errno.EIO, "readlink failed")
        return real(path)

    monkeypatch.setattr(os, "readlink", boom)
    leftover = _rm(victim)
    assert isinstance(leftover, str)
    assert (victim / "secret.txt").read_bytes() == b"secret\n"


def test_mounted_name_ismount_error_keeps_content(tmp_path: Path, monkeypatch) -> None:
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "secret.txt").write_bytes(b"secret\n")

    def boom(path: str) -> bool:
        raise OSError(errno.EIO, "ismount failed")

    monkeypatch.setattr(os.path, "ismount", boom)
    leftover = _rm(victim)
    assert isinstance(leftover, str)
    assert (victim / "secret.txt").read_bytes() == b"secret\n"


def test_unreadable_mnt_id_keeps_content(tmp_path: Path, monkeypatch) -> None:
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "secret.txt").write_bytes(b"secret\n")
    loose = tmp_path / "loose.txt"
    loose.write_bytes(b"loose\n")
    real_read = Path.read_text

    def boom(self: Path, *args, **kwargs) -> str:
        text = str(self)
        if text.startswith("/proc/self/fdinfo/") or text == "/proc/self/mountinfo":
            raise OSError(errno.EIO, "proc unreadable")
        return real_read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", boom)
    leftover = _rm(victim)
    assert isinstance(leftover, str)
    assert (victim / "secret.txt").read_bytes() == b"secret\n"
    file_left = _rm(loose)
    assert isinstance(file_left, str)
    assert loose.read_bytes() == b"loose\n"


def test_missing_mnt_id_line_keeps_content(tmp_path: Path, monkeypatch) -> None:
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "secret.txt").write_bytes(b"secret\n")
    real_read = Path.read_text

    def boom(self: Path, *args, **kwargs) -> str:
        text = str(self)
        if text.startswith("/proc/self/fdinfo/"):
            return "pos:\t0\nflags:\t0\n"
        if text == "/proc/self/mountinfo":
            raise OSError(errno.EIO, "mountinfo unreadable")
        return real_read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", boom)
    leftover = _rm(victim)
    assert isinstance(leftover, str)
    assert (victim / "secret.txt").read_bytes() == b"secret\n"


def test_same_device_bind_mount_is_not_wiped(tmp_path: Path) -> None:
    """A same-device bind is kept. The walk is _rm_name: inside the user namespace, opening from / refuses host-owned ancestors, so _rm never reaches the mount. Skip when unshare -Urm is absent."""
    import subprocess
    import sys

    import pytest

    probe = subprocess.run(["unshare", "-Urm", "true"], capture_output=True, text=True)
    if probe.returncode != 0:
        reason = (probe.stderr or probe.stdout or "unshare -Urm failed").strip()
        pytest.skip("unshare -Urm is not available: " + reason[:200])
    code = r"""
import os, subprocess, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
root = Path(sys.argv[2])
src = root / "src"
tree = root / "tree"
bound = tree / "mounted"
nested_src = root / "nested-src"
victim = root / "victim"
src.mkdir()
(src / "secret.txt").write_bytes(b"secret\n")
tree.mkdir()
bound.mkdir()
nested_src.mkdir()
(nested_src / "secret.txt").write_bytes(b"nested\n")
victim.mkdir()
(victim / "sub").mkdir()
(victim / "plain.txt").write_bytes(b"plain\n")
subprocess.check_call(["mount", "--bind", str(src), str(bound)])
subprocess.check_call(["mount", "--bind", str(nested_src), str(victim / "sub")])
from azos.update_apply import _mnt_id, _rm_name
flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
if hasattr(os, "O_CLOEXEC"):
    flags |= os.O_CLOEXEC
tree_fd = os.open(str(tree), flags)
root_fd = os.open(str(root), flags)
bound_fd = os.open(str(bound), flags)
try:
    root_mnt = _mnt_id(tree_fd)
    bound_mnt = _mnt_id(bound_fd)
    assert root_mnt is not None and bound_mnt is not None and bound_mnt != root_mnt, (root_mnt, bound_mnt)
    top = _rm_name(tree_fd, "mounted", root_mnt, depth=0, before_open=None)
    inner = _rm_name(root_fd, "victim", _mnt_id(root_fd), depth=0, before_open=None)
finally:
    os.close(bound_fd)
    os.close(tree_fd)
    os.close(root_fd)
assert top == "mounted", top
assert (src / "secret.txt").read_bytes() == b"secret\n", top
assert (bound / "secret.txt").read_bytes() == b"secret\n", top
assert (nested_src / "secret.txt").read_bytes() == b"nested\n", inner
assert (victim / "sub" / "secret.txt").read_bytes() == b"nested\n", inner
"""
    repo = str(Path(__file__).resolve().parents[1])
    proc = subprocess.run(
        ["unshare", "-Urm", sys.executable, "-c", code, repo, str(tmp_path)],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_unsafe_rename_keeps_unstable_staging(tmp_path: Path, monkeypatch) -> None:
    """``_Unsafe`` during promotion, with an unstable path, keeps staging."""
    private, public = _keys()
    blob = _tar({"hello.txt": b"kept\n"})
    manifest = _manifest(blob, seq=1)
    signature = _sign(private, manifest)
    real = tmp_path / "real"
    staging = real / ".azos" / "update" / "generations" / "staging"
    (staging / "tree").mkdir(parents=True)
    (staging / "tree" / "hello.txt").write_bytes(b"kept\n")
    (staging / "artifact.bin").write_bytes(blob)
    (staging / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (staging / "signature.txt").write_text(signature + "\n", encoding="utf-8")
    (staging / "READY").write_text("ready\n", encoding="utf-8")
    link = tmp_path / "link"
    link.symlink_to(real)

    def refuse(*args, **kwargs):
        raise _Unsafe("rename refused")

    monkeypatch.setattr("azos.update_apply._rename_children", refuse)
    from azos.update_apply import AzosUpdateHost

    host = AzosUpdateHost(link, {"product": "azos", "public_key": public, "enabled": True, "max_bytes": 8 * 1024 * 1024})
    host._finish_or_drop_staging()
    assert host.recovered == "staging-kept"
    assert (staging / "tree" / "hello.txt").read_bytes() == b"kept\n"


def test_init_does_not_call_the_userspace_updater() -> None:
    init = (Path(__file__).resolve().parents[1] / "image" / "init").read_text(encoding="utf-8")
    assert "update_apply" not in init
    assert "AUTO_UPDATE" not in init
    assert 'guardian: absent' in init or "guardian: absent" in init
