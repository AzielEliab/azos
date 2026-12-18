"""Regression tests for AUD-056: HTTP endpoints require an explicit ARC token."""
from __future__ import annotations

import http.client
import json
import threading

import pytest

from azos.errors import AuthorizationError
from azos.gate import Proposal
from azos.interface import make_server
from azos.runtime import Runtime


def _valid_proposal() -> Proposal:
    return Proposal(
        action="echo",
        definition="Return a diagnostic message without host side effects.",
        evidence="Tested in unit suite with deterministic output.",
        impact="Zero host mutation; read-only response.",
        actor="operator",
        comprehension=True,
        intent="Verify explicit token enforcement on HTTP endpoints.",
    )


def test_executor_require_explicit_token_blocks_active_session_fallback(tmp_path):
    rt = Runtime(tmp_path)
    try:
        issued = rt.request(_valid_proposal())
        assert issued.passed and issued.token

        with pytest.raises(AuthorizationError):
            rt.run("echo", token=None, args={"message": "no-tok"}, require_explicit_token=True)

        with pytest.raises(AuthorizationError):
            rt.run("echo", token="   ", args={"message": "blank-tok"}, require_explicit_token=True)

        out = rt.run("echo", token=issued.token, args={"message": "ok"}, require_explicit_token=True)
        assert out["echo"] == "ok"
    finally:
        rt.lumen.stop()


def test_http_api_rejects_omitted_or_empty_token_even_with_active_arc(tmp_path):
    rt = Runtime(tmp_path)
    httpd = make_server(host="127.0.0.1", port=0, runtime=rt)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        issued = rt.request(_valid_proposal())
        assert issued.passed and issued.token

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            for endpoint, body in [
                ("/api/exec", {"name": "echo", "message": "omitted"}),
                ("/api/exec", {"name": "echo", "token": "", "message": "empty"}),
                ("/api/exec", {"name": "echo", "token": "   ", "message": "spaces"}),
                ("/api/session", {"actor": "operator"}),
                ("/api/session", {"token": "", "actor": "operator"}),
                ("/api/shell", {"session": "s1", "command": "pwd"}),
                ("/api/close", {"session": "s1"}),
            ]:
                conn.request(
                    "POST",
                    endpoint,
                    body=json.dumps(body),
                    headers={"Content-Type": "application/json"},
                )
                resp = conn.getresponse()
                data = json.loads(resp.read().decode("utf-8"))
                assert resp.status == 403, f"{endpoint} {body} -> {resp.status} {data}"
                assert data["ok"] is False

            # Valid explicit token still succeeds
            conn.request(
                "POST",
                "/api/exec",
                body=json.dumps({"name": "echo", "token": issued.token, "message": "with-token"}),
                headers={"Content-Type": "application/json"},
            )
            ok = conn.getresponse()
            ok_data = json.loads(ok.read().decode("utf-8"))
            assert ok.status == 200
            assert ok_data["ok"] is True
            assert ok_data["result"]["echo"] == "with-token"
        finally:
            conn.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        rt.lumen.stop()
