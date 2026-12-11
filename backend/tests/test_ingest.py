"""POST /api/ingest rejects NaN and Infinity in value and ts, and survives bad trace labels.

A NaN metric would make that metric's Baseline mean NaN for good, so its z-score checks
are always false and anomaly detection stops for the service. Labels are a free-form dict,
so a trace with a non-numeric start_ms must not break the trace endpoints afterwards.
No TestClient (httpx is not installed in CI), so requests go through the ASGI app directly.
"""

import asyncio
import json

import pytest
from pydantic import ValidationError

import main
from engine import Engine


def _request(method, path, raw_body=""):
    """Send one request with a raw JSON body through the ASGI app and return (status, body)."""
    body = raw_body.encode()
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
             "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"",
             "headers": [(b"content-type", b"application/json"),
                         (b"content-length", str(len(body)).encode())],
             "client": ("test", 1), "server": ("test", 80), "root_path": ""}
    sent = []

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(msg):
        sent.append(msg)

    asyncio.run(main.app(scope, receive, send))
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    out = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return status, json.loads(out)


@pytest.mark.parametrize("field", ["value", "ts"])
@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_event_rejects_non_finite(field, bad):
    with pytest.raises(ValidationError):
        main.Event(service="api", kind="metric", name="latency_p99", **{field: bad})


def test_event_accepts_finite_and_missing():
    e = main.Event(service="api", kind="metric", name="latency_p99", value=120.5, ts=1700000000.0)
    assert e.value == 120.5
    assert main.Event(service="api", kind="log").value is None


def test_ingest_nan_literal_gets_422():
    # Python's json parser reads the bare NaN literal, so this reaches validation.
    status, body = _request("POST", "/api/ingest", '[{"service": "api", "kind": "metric", '
                                                   '"name": "latency_p99", "value": NaN}]')
    assert status == 422
    assert body["detail"][0]["type"] == "finite_number"
    assert body["detail"][0]["loc"] == ["body", 0, "value"]


def test_other_validation_errors_keep_input():
    status, body = _request("POST", "/api/ingest", '[{"service": "api", "kind": "bogus"}]')
    assert status == 422
    assert body["detail"][0]["input"] == "bogus"


@pytest.fixture
def fresh_engine(monkeypatch):
    """A clean engine per test, so traces ingested here do not leak into other tests."""
    monkeypatch.setattr(main, "engine", Engine())


def _span(trace_id, **labels):
    return {"service": "api", "kind": "trace", "name": "span", "value": 5.0,
            "labels": {"trace_id": trace_id, "span_id": "s1", **labels}}


@pytest.mark.parametrize("raw, stored", [("abc", 0.0), (None, 0.0), ("1e999", 0.0), (10 ** 400, 0.0),
                                         ("12.5", 12.5), (3, 3.0)])
def test_trace_start_ms_is_stored_as_finite_float(fresh_engine, raw, stored):
    status, _ = _request("POST", "/api/ingest", json.dumps([_span("t1", start_ms=raw)]))
    assert status == 200
    status, body = _request("GET", "/api/traces")
    assert status == 200
    assert body[0]["id"] == "t1"
    status, body = _request("GET", "/api/traces/t1")
    assert status == 200
    assert body["spans"][0]["start"] == stored


@pytest.mark.parametrize("labels", [{"trace_id": ["t1"]}, {"trace_id": "t1", "parent": ["gateway"]},
                                    {"trace_id": "t1", "span_id": ["s1"], "parent_span": {"id": "s0"}}])
def test_unhashable_trace_labels_do_not_break_ingest_or_traces(fresh_engine, labels):
    good = {"service": "api", "kind": "metric", "name": "cpu", "value": 50.0}
    status, _ = _request("POST", "/api/ingest", json.dumps([{**_span("t1"), "labels": labels}, good]))
    assert status == 200
    assert main.engine.total_events == 2          # the whole batch was applied
    status, body = _request("GET", "/api/traces")
    assert status == 200
    for t in body:
        assert _request("GET", f"/api/traces/{t['id']}")[0] == 200


def test_int_span_ids_still_build_the_waterfall(fresh_engine):
    spans = [_span("t1", span_id=1, start_ms=0), {**_span("t1", parent_span=1, start_ms=2), "service": "db"}]
    spans[1]["labels"]["span_id"] = 2
    assert _request("POST", "/api/ingest", json.dumps(spans))[0] == 200
    status, body = _request("GET", "/api/traces/t1")
    assert status == 200
    assert [sp["depth"] for sp in body["spans"]] == [0, 1]


def test_list_log_target_is_ignored(fresh_engine):
    log = {"service": "api", "kind": "log", "level": "ERROR", "message": "boom", "labels": {"target": ["db"]}}
    assert _request("POST", "/api/ingest", json.dumps([log]))[0] == 200
    assert main.engine.sig["api"].own_err == 1    # counted as the service's own error
