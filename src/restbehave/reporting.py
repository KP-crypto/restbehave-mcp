"""Render aggregate test outcomes without exposing request or response data."""

import base64
import json
from io import BytesIO
from html import escape
from typing import Any

from openpyxl import Workbook


def summarize(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Validate explicit outcomes and produce a minimal report."""
    rows = []
    counts = {"passed": 0, "failed": 0, "skipped": 0}
    for item in results:
        name = item.get("name")
        status = item.get("status")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Each result requires a nonempty name")
        # Excel silently truncates long strings and rejects XML-invalid characters.
        # Apply the same contract to every format so reports retain identical names.
        if len(name) > 32767 or any(
            not (ord(ch) in (9, 10, 13) or 0x20 <= ord(ch) <= 0xD7FF
                 or 0xE000 <= ord(ch) <= 0xFFFD or 0x10000 <= ord(ch) <= 0x10FFFF)
            for ch in name
        ):
            raise ValueError("Result name exceeds Excel limits or contains invalid characters")
        if not isinstance(status, str) or status not in counts:
            raise ValueError("Each result requires a valid status")
        counts[status] += 1
        rows.append({"name": name, "status": status})
    return {"total": len(rows), **counts, "results": rows}


def render_report(results: list[dict[str, Any]], format: str = "json") -> str:
    """Return JSON, HTML, Prometheus text or base64 XLSX; no filesystem writes."""
    report = summarize(results)
    if format == "prometheus":
        from .metrics import build_snapshot, render_prometheus
        return render_prometheus(build_snapshot(results, [], 0.0))
    if format == "json":
        return json.dumps(report, ensure_ascii=False, indent=2)
    if format == "xlsx":
        return _render_xlsx(report)
    if format != "html":
        raise ValueError("Unsupported report format")
    rows = "".join(
        f"<tr><td>{escape(row['name'])}</td><td>{row['status']}</td></tr>"
        for row in report["results"]
    )
    return (
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        "<title>RESTBehave report</title><h1>RESTBehave report</h1>"
        f"<p>Total: {report['total']} | Passed: {report['passed']} | "
        f"Failed: {report['failed']} | Skipped: {report['skipped']}</p>"
        "<table><thead><tr><th>Test</th><th>Status</th></tr></thead>"
        f"<tbody>{rows}</tbody></table></html>"
    )


def _render_xlsx(report: dict[str, Any]) -> str:
    """Encode an Excel workbook with literal text cells, never formulas."""
    workbook = Workbook()
    summary = workbook.active
    summary.title = "Summary"
    summary.append(["Outcome", "Count"])
    for key in ("total", "passed", "failed", "skipped"):
        summary.append([key, report[key]])
    details = workbook.create_sheet("Results")
    details.append(["Test", "Status"])
    details.freeze_panes = "A2"
    details.column_dimensions["A"].width = 48
    details.column_dimensions["B"].width = 16
    for row in report["results"]:
        details.append([row["name"], row["status"]])
        details.cell(details.max_row, 1).data_type = "s"
    buffer = BytesIO()
    workbook.save(buffer)
    workbook.close()
    return base64.b64encode(buffer.getvalue()).decode("ascii")
