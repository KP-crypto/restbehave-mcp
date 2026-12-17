"""Regression tests for safe aggregate reporting."""

import base64
import json
from io import BytesIO

from openpyxl import load_workbook

import pytest

from restbehave.reporting import render_report, summarize


def test_counts_and_minimal_fields():
    rows = [
        {"name": "read", "status": "passed", "body": "secret"},
        {"name": "write", "status": "failed"},
        {"name": "other", "status": "skipped"},
    ]
    report = json.loads(render_report(rows))
    assert report["total"] == 3
    assert [report[key] for key in ("passed", "failed", "skipped")] == [1, 1, 1]
    assert "secret" not in json.dumps(report)
    assert report["results"][0] == {"name": "read", "status": "passed"}


def test_empty_report():
    assert summarize([]) == {
        "total": 0, "passed": 0, "failed": 0, "skipped": 0, "results": []
    }


def test_html_escapes_names():
    report = render_report([{"name": "<script>", "status": "failed"}], "html")
    assert "&lt;script&gt;" in report
    assert "<script>" not in report
    assert "Failed: 1" in report


@pytest.mark.parametrize("row", [
    {"name": "", "status": "passed"},
    {"name": 1, "status": "passed"},
    {"name": "x", "status": "unknown"},
    {"name": "x", "status": []},
])
def test_invalid_result(row):
    with pytest.raises(ValueError):
        summarize([row])


def test_invalid_format():
    with pytest.raises(ValueError):
        render_report([], "csv")


def test_xlsx_counts_and_literal_names():
    rows = [
        {"name": "=1+1", "status": "passed", "body": "secret"},
        {"name": "failed test", "status": "failed"},
        {"name": "skipped test", "status": "skipped"},
    ]
    data = base64.b64decode(render_report(rows, "xlsx"), validate=True)
    workbook = load_workbook(BytesIO(data))
    assert list(workbook["Summary"].values) == [
        ("Outcome", "Count"), ("total", 3), ("passed", 1),
        ("failed", 1), ("skipped", 1),
    ]
    assert list(workbook["Results"].values) == [
        ("Test", "Status"), ("=1+1", "passed"),
        ("failed test", "failed"), ("skipped test", "skipped"),
    ]
    assert workbook["Results"]["A2"].data_type == "s"
    workbook.close()


def test_xlsx_empty():
    workbook = load_workbook(BytesIO(base64.b64decode(render_report([], "xlsx"))))
    assert workbook["Results"].max_row == 1
    assert workbook["Summary"]["B2"].value == 0
    workbook.close()


def test_xlsx_invalid_outcome():
    with pytest.raises(ValueError):
        render_report([{"name": "test", "status": "invalid"}], "xlsx")
