import json
import struct

import pytest

from restbehave import metrics
from restbehave.metrics import (build_snapshot, encode_write_request,
                                push_remote_write, record_request,
                                render_prometheus, snappy_compress,
                                template_path, write_metrics_file)
from restbehave.reporting import render_report

RESULTS = [{"name": "a", "status": "passed"},
           {"name": "b", "status": "passed"},
           {"name": "c", "status": "failed"},
           {"name": "d", "status": "skipped"}]
OBS = [{"method": "GET", "path": "/api/v1/Books/{id}", "status_code": 200,
        "elapsed_ms": 100.0},
       {"method": "GET", "path": "/api/v1/Books/{id}", "status_code": 200,
        "elapsed_ms": 300.0},
       {"method": "POST", "path": "/api/v1/Users", "status_code": 500,
        "elapsed_ms": 50.0}]


def test_template_path():
    assert template_path("/api/v1/Books/42") == "/api/v1/Books/{id}"
    assert template_path(
        "/x/550e8400-e29b-41d4-a716-446655440000") == "/x/{id}"
    assert template_path("/x/0123456789abcdef0123") == "/x/{id}"
    assert template_path("/api/v1/Books") == "/api/v1/Books"
    assert template_path("") == "/"


def test_snapshot_math(monkeypatch):
    monkeypatch.setenv("RESTBEHAVE_METRICS_API", "fakerestapi")
    samples = build_snapshot(RESULTS, OBS, 12.5, timestamp=1000.0)
    by = {(name, tuple(sorted(labels.items()))): value
          for name, labels, value in samples}
    assert by[("restbehave_run_scenarios",
               (("api", "fakerestapi"), ("result", "passed")))] == 2
    assert by[("restbehave_run_pass_ratio", (("api", "fakerestapi"),))] == 0.5
    avg = [v for (n, l), v in by.items()
           if n == "restbehave_operation_duration_seconds_avg"
           and dict(l)["method"] == "GET"][0]
    assert avg == pytest.approx(0.2)
    mx = [v for (n, l), v in by.items()
          if n == "restbehave_operation_duration_seconds_max"
          and dict(l)["method"] == "GET"][0]
    assert mx == pytest.approx(0.3)
    req = [v for (n, l), v in by.items()
           if n == "restbehave_operation_requests"
           and dict(l)["status_code"] == "500"][0]
    assert req == 1


def test_prom_format_and_file(tmp_path, monkeypatch):
    monkeypatch.setenv("RESTBEHAVE_METRICS_API", "fakerestapi")
    samples = build_snapshot(RESULTS, OBS, 1.0, timestamp=1000.0)
    text = render_prometheus(samples)
    assert "# TYPE restbehave_run_scenarios gauge" in text
    assert 'restbehave_run_scenarios{api="fakerestapi",result="passed"} 2.0' \
        in text
    path = write_metrics_file(tmp_path, samples)
    assert path == tmp_path / "reports" / "metrics.prom"
    assert path.read_text() == text
    assert not (tmp_path / "reports" / ".metrics.prom.tmp").exists()


def _read_varint(data, pos):
    value = shift = 0
    while True:
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, pos
        shift += 7


def _decode_fields(data):
    fields, pos = [], 0
    while pos < len(data):
        tag, pos = _read_varint(data, pos)
        number, wire = tag >> 3, tag & 7
        if wire == 0:
            value, pos = _read_varint(data, pos)
        elif wire == 1:
            value = struct.unpack("<d", data[pos:pos + 8])[0]
            pos += 8
        elif wire == 2:
            length, pos = _read_varint(data, pos)
            value = data[pos:pos + length]
            pos += length
        else:
            raise AssertionError(wire)
        fields.append((number, value))
    return fields


def _snappy_literal_decode(data):
    length, pos = _read_varint(data, 0)
    out = bytearray()
    while pos < len(data):
        tag = data[pos]
        pos += 1
        assert tag & 3 == 0  # literal
        literal_len = tag >> 2
        if literal_len >= 60:
            extra = literal_len - 59
            literal_len = int.from_bytes(data[pos:pos + extra], "little")
            pos += extra
        literal_len += 1
        out += data[pos:pos + literal_len]
        pos += literal_len
    assert len(out) == length
    return bytes(out)


def test_remote_write_encoding_roundtrip():
    samples = [("restbehave_run_pass_ratio", {"api": "fakerestapi"}, 0.5)]
    payload = encode_write_request(samples, timestamp_ms=1700000000000)
    assert _snappy_literal_decode(snappy_compress(payload)) == payload
    # Large payload exercises multi-byte literal lengths / chunking.
    big = bytes(range(256)) * 1000
    assert _snappy_literal_decode(snappy_compress(big)) == big
    series = _decode_fields(payload)
    assert len(series) == 1 and series[0][0] == 1
    labels, sample = {}, None
    for number, value in _decode_fields(series[0][1]):
        if number == 1:
            pair = dict(_decode_fields(value))
            labels[pair[1].decode()] = pair[2].decode()
        else:
            sample = dict(_decode_fields(value))
    assert labels == {"__name__": "restbehave_run_pass_ratio",
                      "api": "fakerestapi"}
    assert sample[1] == 0.5
    assert sample[2] == 1700000000000


class _Response:
    def __init__(self, status):
        self.status_code = status


class _Session:
    def __init__(self, status=204, error=None):
        self.status, self.error, self.calls = status, error, []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.error:
            raise self.error
        return _Response(self.status)


def test_push_unconfigured(monkeypatch):
    monkeypatch.delenv("RESTBEHAVE_GRAFANA_REMOTE_WRITE_URL", raising=False)
    assert push_remote_write([]) == {"attempted": False, "ok": None}


def test_push_success_and_failure(monkeypatch):
    monkeypatch.setenv("GRAFANA_CLOUD_TOKEN", "secret-token")
    monkeypatch.setenv("RESTBEHAVE_GRAFANA_TOKEN_ENV", "GRAFANA_CLOUD_TOKEN")
    samples = build_snapshot(RESULTS, [], 1.0)
    session = _Session(204)
    result = push_remote_write(
        samples, url="https://prom.example.net/api/prom/push",
        instance_id="1234567", session=session)
    assert result == {"attempted": True, "ok": True, "status_code": 204}
    url, kwargs = session.calls[0]
    assert kwargs["auth"] == ("1234567", "secret-token")
    assert kwargs["headers"]["Content-Encoding"] == "snappy"
    assert kwargs["timeout"] == 10
    # Rejected and transport errors are warnings, never exceptions.
    rejected = push_remote_write(
        samples, url="https://prom.example.net/api/prom/push",
        instance_id="1", session=_Session(401))
    assert rejected["ok"] is False
    assert rejected["error_type"] == "RemoteWriteRejected"
    failed = push_remote_write(
        samples, url="https://prom.example.net/api/prom/push",
        instance_id="1", session=_Session(error=ConnectionError("down")))
    assert failed == {"attempted": True, "ok": False,
                      "error_type": "ConnectionError"}
    insecure = push_remote_write(
        samples, url="http://prom.example.net/api/prom/push",
        instance_id="1", session=_Session())
    assert insecure["error_type"] == "InsecureRemoteWriteURL"


def test_record_request(tmp_path, monkeypatch):
    target = tmp_path / "obs.jsonl"
    monkeypatch.setenv("RESTBEHAVE_METRICS_FILE", str(target))
    record_request("get", "https://api.example.com/books/42?x=1", 200, 12.5)
    row = json.loads(target.read_text())
    assert row == {"method": "GET", "path": "/books/{id}",
                   "status_code": 200, "elapsed_ms": 12.5}
    monkeypatch.delenv("RESTBEHAVE_METRICS_FILE")
    record_request("GET", "https://api.example.com/books/42", 200, 1.0)
    assert len(target.read_text().splitlines()) == 1


def test_generate_report_prometheus():
    text = render_report(RESULTS, "prometheus")
    assert "restbehave_run_scenarios" in text
    assert 'result="passed"} 2.0' in text


def test_run_behave_metrics_failure_does_not_fail_run(tmp_path, monkeypatch):
    from restbehave import execution
    (tmp_path / "features").mkdir()
    monkeypatch.setattr(
        metrics, "push_remote_write",
        lambda samples: {"attempted": True, "ok": False,
                         "error_type": "ConnectionError"})
    monkeypatch.setenv("RESTBEHAVE_GRAFANA_REMOTE_WRITE_URL",
                       "https://prometheus.example.com/api/prom/push")
    # _publish_metrics imports push_remote_write from metrics at call time.
    outcome = execution._publish_metrics(
        tmp_path, RESULTS, tmp_path / "missing.jsonl", 3.0)
    assert outcome["metrics_push"]["ok"] is False
    assert (tmp_path / "reports" / "metrics.prom").exists()


def test_metrics_off_by_default_writes_nothing(tmp_path, monkeypatch):
    from restbehave import execution
    monkeypatch.delenv("RESTBEHAVE_GRAFANA_REMOTE_WRITE_URL", raising=False)
    outcome = execution._publish_metrics(
        tmp_path, RESULTS, tmp_path / "missing.jsonl", 3.0)
    assert outcome == {"metrics_push": {"attempted": False, "ok": None}}
    assert not (tmp_path / "reports" / "metrics.prom").exists()
