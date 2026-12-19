"""Prometheus snapshot metrics and Grafana Cloud remote-write push.

One snapshot per test run (gauges, not counters: the MCP process is
short-lived, so counters would reset and rate() would lie). The same
numbers are written locally to reports/metrics.prom in Prometheus text
format and, only when RESTBEHAVE_GRAFANA_REMOTE_WRITE_URL is configured,
pushed to Grafana Cloud's hosted Prometheus via the remote-write
protocol (protobuf + snappy). A push failure is a warning, never a
test failure. No bodies, headers or credentials are ever included.
"""
import json
import os
import re
import struct
import time
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import urlsplit

import requests
from requests.utils import get_environ_proxies, should_bypass_proxies

_UUID = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_LONG_HEX = re.compile(r"^[0-9a-fA-F]{16,}$")

HELP = {
    "restbehave_run_scenarios": "Scenario counts for the run.",
    "restbehave_run_pass_ratio": "Scenario success ratio for the run, 0-1.",  # nosec B105 - metric help text, not a credential
    "restbehave_run_duration_seconds": "Whole-suite duration.",
    "restbehave_last_run_timestamp_seconds": "When the run finished (epoch).",
    "restbehave_operation_duration_seconds_avg":
        "Average latency per operation.",
    "restbehave_operation_duration_seconds_max":
        "Slowest single call per operation.",
    "restbehave_operation_requests":
        "Calls per operation and status code in the run.",
}


def template_path(path):
    """Replace concrete ID segments with {id} to bound label cardinality."""
    if not isinstance(path, str) or not path:
        return "/"
    parts = []
    for segment in path.split("/"):
        if segment.isdigit() or _UUID.match(segment) or _LONG_HEX.match(segment):
            parts.append("{id}")
        else:
            parts.append(segment)
    return "/".join(parts) or "/"


def record_request(method, url, status_code, elapsed_ms):
    """Append one request observation if RESTBEHAVE_METRICS_FILE is set.

    Called by the HTTP client during run_behave. Best-effort only:
    instrumentation must never break a test request.
    """
    target = os.environ.get("RESTBEHAVE_METRICS_FILE", "").strip()
    if not target:
        return
    try:
        row = {"method": str(method).upper(),
               "path": template_path(urlsplit(url).path),
               "status_code": int(status_code),
               "elapsed_ms": float(elapsed_ms)}
        with open(target, "a", encoding="utf-8") as stream:
            stream.write(json.dumps(row) + "\n")
    except (OSError, ValueError, TypeError):
        pass


def load_observations(path):
    rows = []
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return rows
    for line in lines:
        try:
            row = json.loads(line)
            rows.append({"method": str(row["method"]).upper(),
                         "path": template_path(str(row["path"])),
                         "status_code": int(row["status_code"]),
                         "elapsed_ms": float(row["elapsed_ms"])})
        except (ValueError, KeyError, TypeError):
            continue
    return rows


def build_snapshot(results, observations, duration_seconds, api=None,
                   timestamp=None):
    """Return a list of (metric, labels dict, value) gauge samples."""
    api = api or os.environ.get("RESTBEHAVE_METRICS_API", "").strip() \
        or "restbehave"
    counts = Counter(row.get("status") for row in results)
    total = sum(counts.get(k, 0) for k in ("passed", "failed", "skipped"))
    samples = []
    for result in ("passed", "failed", "skipped"):
        samples.append(("restbehave_run_scenarios",
                        {"api": api, "result": result},
                        float(counts.get(result, 0))))
    samples.append(("restbehave_run_pass_ratio", {"api": api},
                    (counts.get("passed", 0) / total) if total else 0.0))
    samples.append(("restbehave_run_duration_seconds", {"api": api},
                    float(duration_seconds)))
    samples.append(("restbehave_last_run_timestamp_seconds", {"api": api},
                    float(timestamp if timestamp is not None else time.time())))
    durations = defaultdict(list)
    requests_by = Counter()
    for obs in observations:
        key = (obs["method"], obs["path"])
        durations[key].append(obs["elapsed_ms"] / 1000.0)
        requests_by[(obs["method"], obs["path"], obs["status_code"])] += 1
    for (method, operation), values in sorted(durations.items()):
        labels = {"api": api, "method": method, "operation": operation}
        samples.append(("restbehave_operation_duration_seconds_avg",
                        labels, sum(values) / len(values)))
        samples.append(("restbehave_operation_duration_seconds_max",
                        labels, max(values)))
    for (method, operation, status), count in sorted(requests_by.items()):
        samples.append(("restbehave_operation_requests",
                        {"api": api, "method": method, "operation": operation,
                         "status_code": str(status)}, float(count)))
    return samples


def _escape_label(value):
    return str(value).replace("\\", "\\\\").replace('"', '\\"') \
        .replace("\n", "\\n")


def render_prometheus(samples):
    lines, seen = [], set()
    for name, labels, value in samples:
        if name not in seen:
            seen.add(name)
            lines.append(f"# HELP {name} {HELP.get(name, name)}")
            lines.append(f"# TYPE {name} gauge")
        label_text = ",".join(
            f'{k}="{_escape_label(v)}"' for k, v in labels.items())
        lines.append(f"{name}{{{label_text}}} {value!r}")
    return "\n".join(lines) + "\n"


def write_metrics_file(workspace, samples):
    """Atomically write reports/metrics.prom; return its path."""
    folder = Path(workspace) / "reports"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / "metrics.prom"
    temporary = folder / ".metrics.prom.tmp"
    temporary.write_text(render_prometheus(samples), encoding="utf-8")
    os.replace(temporary, target)
    return target


# --- Prometheus remote-write encoding (protobuf + snappy, no new deps) ---

def _varint(value):
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _field_bytes(number, payload):
    return _varint((number << 3) | 2) + _varint(len(payload)) + payload


def encode_write_request(samples, timestamp_ms=None):
    """Encode samples as a Prometheus remote-write WriteRequest.

    WriteRequest { repeated TimeSeries timeseries = 1 }
    TimeSeries   { repeated Label labels = 1; repeated Sample samples = 2 }
    Label        { string name = 1; string value = 2 }
    Sample       { double value = 1; int64 timestamp = 2 }
    """
    if timestamp_ms is None:
        timestamp_ms = int(time.time() * 1000)
    out = bytearray()
    for name, labels, value in samples:
        series = bytearray()
        all_labels = {"__name__": name, **labels}
        for key in sorted(all_labels):
            label = _field_bytes(1, key.encode()) + \
                _field_bytes(2, str(all_labels[key]).encode())
            series += _field_bytes(1, label)
        sample = _varint((1 << 3) | 1) + struct.pack("<d", float(value)) + \
            _varint((2 << 3) | 0) + _varint(timestamp_ms)
        series += _field_bytes(2, sample)
        out += _field_bytes(1, bytes(series))
    return bytes(out)


def snappy_compress(data):
    """Snappy block format using literal runs only (valid, if uncompressed).

    Each literal: tag byte(s) then raw bytes. Lengths 1-60 fit in the
    tag; longer literals use 1-4 extra length bytes. Chunks are capped
    at 65536 bytes as the format requires.
    """
    out = bytearray(_varint(len(data)))
    for start in range(0, len(data), 65536):
        chunk = data[start:start + 65536]
        length = len(chunk)
        if length <= 60:
            out.append(((length - 1) << 2) | 0)
        else:
            extra = (length - 1).to_bytes(
                ((length - 1).bit_length() + 7) // 8, "little")
            out.append(((59 + len(extra)) << 2) | 0)
            out += extra
        out += chunk
    return bytes(out)


def _proxies_for(url):
    """Mirror the HTTP client's opt-in proxy policy for the push."""
    explicit = os.environ.get("RESTBEHAVE_PROXY", "").strip()
    if explicit:
        no_proxy = os.environ.get("RESTBEHAVE_NO_PROXY", "")
        if no_proxy and should_bypass_proxies(url, no_proxy=no_proxy):
            return {}
        return {"http": explicit, "https": explicit}
    if os.environ.get("RESTBEHAVE_TRUST_ENV", "").strip().lower() in {
            "1", "true", "yes"}:
        return {scheme: value for scheme, value
                in get_environ_proxies(url).items()
                if value and scheme in {"http", "https"}}
    return {}


def push_remote_write(samples, url=None, instance_id=None, token=None,
                      session=None):
    """Push snapshot to Grafana Cloud; return status dict, never raise."""
    url = url or os.environ.get(
        "RESTBEHAVE_GRAFANA_REMOTE_WRITE_URL", "").strip()
    if not url:
        return {"attempted": False, "ok": None}
    instance_id = instance_id or os.environ.get(
        "RESTBEHAVE_GRAFANA_INSTANCE_ID", "").strip()
    if token is None:
        token_env = os.environ.get(
            "RESTBEHAVE_GRAFANA_TOKEN_ENV", "").strip()
        token = os.environ.get(token_env, "") if token_env else ""
    if not instance_id or not token:
        return {"attempted": True, "ok": False,
                "error_type": "MissingGrafanaCredentials"}
    if not url.startswith("https://"):
        return {"attempted": True, "ok": False,
                "error_type": "InsecureRemoteWriteURL"}
    try:
        body = snappy_compress(encode_write_request(samples))
        headers = {"Content-Type": "application/x-protobuf",
                   "Content-Encoding": "snappy",
                   "X-Prometheus-Remote-Write-Version": "0.1.0"}
        poster = session.post if session is not None else requests.post
        response = poster(url, data=body, headers=headers,
                          auth=(instance_id, token), timeout=10,
                          proxies=_proxies_for(url))
        if 200 <= response.status_code < 300:
            return {"attempted": True, "ok": True,
                    "status_code": response.status_code}
        return {"attempted": True, "ok": False,
                "status_code": response.status_code,
                "error_type": "RemoteWriteRejected"}
    except Exception as exc:  # warning only; never fail the test run
        return {"attempted": True, "ok": False,
                "error_type": type(exc).__name__}
