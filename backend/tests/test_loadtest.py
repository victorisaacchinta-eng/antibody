"""Load-test helpers: templating, header parsing, percentiles, auth rules."""

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import loadtest as lt


def test_template_fills_user_variables_and_escapes_json():
    vars = {"name": 'Ana "A" Rao', "email": "ana@example.com", "device_token": "dev_12345678"}
    body = lt.render('{"name":"{{name}}","email":"{{ email }}","x":"{{missing}}"}', vars, json_safe=True)
    assert body == '{"name":"Ana \\"A\\" Rao","email":"ana@example.com","x":"{{missing}}"}'


def test_headers_parse_and_percentiles():
    h = lt.parse_headers("Authorization: Bearer abc\nX-Device-Token: dev_1\nbad line")
    assert h == {"Authorization": "Bearer abc", "X-Device-Token": "dev_1"}
    assert lt.pct([10, 20, 30, 40, 50], 50) == 30
    assert lt.pct([], 95) is None


def test_token_is_bound_to_device():
    lt.SESSIONS["tok"] = {"name": "A", "email": "a@b.co", "device_token": "dev_12345678", "exp": 9e12}
    assert lt._session("Bearer tok", "dev_12345678")["email"] == "a@b.co"
    with pytest.raises(HTTPException) as e:
        lt._session("Bearer tok", "other_device")
    assert e.value.status_code == 403
    with pytest.raises(HTTPException) as e:
        lt._session(None, "dev_12345678")
    assert e.value.status_code == 401


def test_sample_masks_every_credential_header():
    tok = "tok_abcdefghijklmnopqrstuvwxyz"
    shown = lt._mask_headers({
        "Authorization": f"Bearer {tok}",
        "X-Device-Token": "dev_12345678",
        "X-Api-Key": "key_live_0123456789",
        "Cookie": "session=s3cr3t-cookie-value",
        "X-Auth": "auth_0123456789",
        "X-Client-Secret": "shh_0123456789",
        "X-Password": "hunter2-hunter2",
        "X-Trace": f"run {tok}",
        "Content-Type": "application/json",
    }, tok)
    assert shown["Authorization"] == "Bearer tok_ab…uvwxyz"
    assert shown["X-Device-Token"] == "dev_…5678"
    assert shown["X-Api-Key"] == "key_…6789"
    assert shown["Cookie"] == "sess…alue"
    assert shown["X-Trace"] == "run tok_ab…uvwxyz"
    assert shown["Content-Type"] == "application/json"
    raw = ("key_live_0123456789", "s3cr3t-cookie-value", "auth_0123456789",
           "shh_0123456789", "hunter2-hunter2", tok)
    assert not any(secret in v for v in shown.values() for secret in raw)


def test_sample_header_names_match_case_insensitively():
    shown = lt._mask_headers({"x-API-KEY": "key_0123456789", "AUTHORIZATION": "Basic dXNlcjpwYXNzd29yZA=="})
    assert shown["x-API-KEY"] == "key_…6789"
    assert shown["AUTHORIZATION"] == "Basic dXNlcj…9yZA=="


def test_sample_hides_short_secrets_completely():
    shown = lt._mask_headers({"X-Api-Key": "abc123", "Authorization": "Bearer short", "X-Auth": ""})
    assert shown == {"X-Api-Key": "…", "Authorization": "Bearer …", "X-Auth": ""}


def test_two_starts_at_once_begin_only_one_run(monkeypatch):
    runs, both_in = {}, threading.Barrier(2, timeout=5)
    monkeypatch.setattr(lt, "RUNS", runs)
    monkeypatch.setattr(lt, "_run", lambda *args: None)    # never finishes, so it stays "running"

    def run_id():
        both_in.wait()          # hold both requests inside start() before either run is stored
        return real_uuid4()

    real_uuid4 = uuid.uuid4
    monkeypatch.setattr(lt.uuid, "uuid4", run_id)
    cfg = lt.RunCfg(users=[{"name": "A", "email": "a@b.co", "device_token": "dev_12345678"}])
    request = SimpleNamespace(url=SimpleNamespace(port=8000))

    def click(_):
        try:
            lt.start(cfg, request)
            return 200
        except HTTPException as e:
            return e.status_code

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(click, range(2))) == [200, 409]
    assert len(runs) == 1


@pytest.fixture
def serve():
    """Start local servers that record the headers of each request they get."""
    servers = []

    def _serve(status, location=None):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(dict(self.headers))
                self.send_response(status)
                if location:
                    self.send_header("Location", location)
                self.end_headers()

            def log_message(self, *args):
                pass

        srv = HTTPServer(("127.0.0.1", 0), Handler)
        servers.append(srv)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{srv.server_port}", seen

    yield _serve
    for srv in servers:
        srv.shutdown()
        srv.server_close()


@pytest.mark.parametrize("flag, code, hits", [(None, 307, 0), ("1", 200, 1)])
def test_redirect_is_followed_only_when_external_targets_are_allowed(monkeypatch, serve, flag, code, hits):
    monkeypatch.delenv("ANTIBODY_ALLOW_EXTERNAL_LOADTEST", raising=False)
    if flag:
        monkeypatch.setenv("ANTIBODY_ALLOW_EXTERNAL_LOADTEST", flag)
    other, seen = serve(200)
    here, _ = serve(307, location=other + "/")
    assert lt._call("GET", here + "/", {}, None)[0] == code
    assert len(seen) == hits


@pytest.mark.parametrize("flag, spoofed", [(None, False), ("1", True)])
def test_custom_host_header_is_sent_only_when_external_targets_are_allowed(monkeypatch, serve, flag, spoofed):
    monkeypatch.delenv("ANTIBODY_ALLOW_EXTERNAL_LOADTEST", raising=False)
    if flag:
        monkeypatch.setenv("ANTIBODY_ALLOW_EXTERNAL_LOADTEST", flag)
    here, seen = serve(200)
    lt._call("GET", here + "/", {"hOsT": "other.example", "X-Trace": "t1"}, None)
    assert seen[0]["Host"] == ("other.example" if spoofed else here.removeprefix("http://"))
    assert seen[0]["X-Trace"] == "t1"
