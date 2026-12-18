import json
import os
from unittest.mock import MagicMock, patch

import pytest

from restbehave import http, server
from restbehave.media import classify_media_type
from restbehave.openapi import inspect_document
from restbehave.review import (create_review_sheet, generate_from_review_sheet,
                             generate_straightforward_features)
from restbehave.xmlutil import parse_xml, xml_value

SMALL_DOC = json.dumps({
    "openapi": "3.0.1",
    "info": {"title": "Books API", "version": "1"},
    "servers": [{"url": "https://api.example.com"}],
    "paths": {
        "/books": {
            "get": {"operationId": "listBooks",
                    "responses": {"200": {"description": "ok"}}},
            "post": {"operationId": "addBook",
                     "requestBody": {"required": True, "content": {
                         "application/json": {"schema": {
                             "type": "object", "required": ["title"],
                             "properties": {
                                 "title": {"type": "string"},
                                 "pageCount": {"type": "integer"},
                                 "status": {"type": "string",
                                            "enum": ["draft", "live"]}}}}}},
                     "responses": {"200": {"description": "ok"}}},
        },
        "/books/{id}": {
            "get": {"operationId": "getBook",
                    "parameters": [{"name": "id", "in": "path", "required": True,
                                    "schema": {"type": "integer"}}],
                    "responses": {"200": {"description": "ok"},
                                  "404": {"description": "missing"}}},
        },
    },
})


def _mock_response(content_type, data, status=200):
    response = MagicMock()
    response.status_code = status
    response.headers = {"Content-Type": content_type}
    response.elapsed.total_seconds.return_value = 0.01
    response.iter_content.return_value = [data]
    response.__enter__ = MagicMock(return_value=response)
    response.__exit__ = MagicMock(return_value=False)
    return response


def _request(monkeypatch, response, **kwargs):
    monkeypatch.setenv("RESTBEHAVE_ALLOWED_ORIGINS", "https://api.example.com")
    monkeypatch.setenv("RESTBEHAVE_ALLOW_MUTATIONS", "1")
    client = http.APIClient()
    with patch.object(client._session, "request", return_value=response) as send:
        result = client.request("POST", "https://api.example.com/x", **kwargs)
    return result, send


def test_media_classification():
    assert classify_media_type("application/soap+xml") == "xml"
    assert classify_media_type("application/atom+xml") == "xml"
    assert classify_media_type("text/plain; v=1.0") == "text"
    assert classify_media_type("application/x-www-form-urlencoded") == "form"
    assert classify_media_type("multipart/form-data; boundary=x") == "multipart"
    assert classify_media_type("application/*+json") == "unsupported"
    assert classify_media_type("image/png") == "unsupported"


def test_xml_request_and_response(monkeypatch):
    soap = ('<soap:Envelope xmlns:soap="urn:x"><soap:Body>'
            '<Price cur="INR">42</Price></soap:Body></soap:Envelope>')
    result, send = _request(
        monkeypatch, _mock_response("application/soap+xml", soap.encode()),
        headers={"Content-Type": "application/soap+xml", "SOAPAction": "urn:Get"},
        body=soap, body_type="xml")
    assert send.call_args.kwargs["data"] == soap.encode()
    assert result["body_format"] == "xml"
    assert result["body_text"] == soap
    assert xml_value(result["body"], "/Envelope/Body/Price")["#text"] == "42"
    assert server.validate_xml_value(soap, "/Envelope/Body/Price", "42")["passed"]


def test_xml_xxe_rejected():
    payload = ('<!DOCTYPE x [<!ENTITY e SYSTEM "file:///etc/passwd">]>'
               '<x>&e;</x>')
    with pytest.raises(ValueError):
        parse_xml(payload)
    with pytest.raises(ValueError):
        http.validate_request_payload(None, payload, body_type="xml")


def test_text_request_and_response(monkeypatch):
    result, send = _request(
        monkeypatch, _mock_response("text/plain", b"hello world"),
        body="ping", body_type="text")
    assert send.call_args.kwargs["data"] == b"ping"
    assert result["body_format"] == "text"
    assert result["body"] == "hello world"
    assert server.validate_text_value("hello world", contains="world")["passed"]
    assert not server.validate_text_value("hello", equals="bye")["passed"]


def test_form_and_multipart(monkeypatch):
    result, send = _request(
        monkeypatch, _mock_response("application/json", b'{"ok": true}'),
        body_type="form", form_fields={"name": "ketan", "age": 40})
    assert send.call_args.kwargs["data"] == {"name": "ketan", "age": "40"}
    assert result["body"] == {"ok": True}

    result, send = _request(
        monkeypatch, _mock_response("application/json", b'{"ok": true}'),
        body_type="multipart", form_fields={"note": "hi"},
        files=[{"field": "file", "filename": "a.txt", "content": "hello",
                "content_type": "text/plain"}])
    files = send.call_args.kwargs["files"]
    assert files == [("file", ("a.txt", b"hello", "text/plain"))]
    assert "Content-Type" not in send.call_args.kwargs["headers"]


def test_payload_validation_rejects_unsafe():
    with pytest.raises(ValueError):
        http.validate_request_payload(None, None, body_type="multipart",
                                      files=[{"field": "../x", "filename": "a.txt",
                                              "content": "x"}])
    with pytest.raises(ValueError):
        http.validate_request_payload(None, None, body_type="multipart",
                                      files=[{"field": "f", "filename": "../a.txt",
                                              "content": "x"}])
    with pytest.raises(ValueError):
        http.validate_request_payload({"Content-Type": "application/json"},
                                      "<x/>", body_type="xml")
    with pytest.raises(ValueError):
        http.validate_request_payload(None, "x" * 2_000_001, body_type="text")
    with pytest.raises(ValueError):
        http.validate_request_payload(None, {"a": 1}, body_type="form")


def test_openapi_media_issues():
    doc = json.dumps({
        "swagger": "2.0", "info": {"title": "t", "version": "1"},
        "paths": {"/upload": {"post": {
            "consumes": ["multipart/form-data"], "produces": ["application/xml"],
            "parameters": [{"name": "file", "in": "formData", "type": "file"}],
            "responses": {"200": {"description": "ok"}}}}}})
    inventory = inspect_document(doc)
    assert inventory["issues"] == []
    assert inventory["operations"][0]["form_data_parameters"] == ["file"]


def test_review_sheet_creation_and_overwrite_refusal(tmp_path):
    result = create_review_sheet(str(tmp_path), SMALL_DOC)
    assert result["scenarios"] > 0
    assert "positive" not in result["counts"]  # straightforward excluded
    assert result["straightforward"] == 3
    assert result["base_url"] == "https://api.example.com"
    markdown = (tmp_path / "review/restbehave-review.md").read_text()
    assert "| [x] |" not in markdown  # nothing pre-ticked
    assert "| positive |" not in markdown
    assert "Missing required field: title" in markdown
    assert "400 (proposed)" in markdown
    sidecar = json.loads((tmp_path / "review/restbehave-review.json").read_text())
    required = [r for r in sidecar["rows"] if r["category"] == "required"
                and "title" in r["description"]]
    assert required and "title" not in required[0]["fixture"]
    with pytest.raises(FileExistsError):
        create_review_sheet(str(tmp_path), SMALL_DOC)
    create_review_sheet(str(tmp_path), SMALL_DOC, overwrite=True)


def test_generate_only_approved(tmp_path):
    create_review_sheet(str(tmp_path), SMALL_DOC)
    # Approve one negative row additionally via group line.
    md = tmp_path / "review/restbehave-review.md"
    md.write_text(md.read_text() + "\napprove: required=400\n")
    result = generate_from_review_sheet(str(tmp_path), SMALL_DOC,
                                        allow_mutations=True)
    assert result["generated"] >= 1
    assert result["skipped"] > 0
    features = list((tmp_path / "features").glob("review_*.feature"))
    assert len(features) == result["generated"]


def test_generate_hash_mismatch(tmp_path):
    create_review_sheet(str(tmp_path), SMALL_DOC)
    with pytest.raises(ValueError):
        generate_from_review_sheet(str(tmp_path), SMALL_DOC + " ",
                                   allow_mutations=True)


def test_review_example_line_is_not_an_approval(tmp_path):
    from restbehave.review import create_review_sheet, _approved_ids
    create_review_sheet(str(tmp_path), SMALL_DOC)
    md = (tmp_path / "review" / "restbehave-review.md").read_text()
    approved, groups = _approved_ids(md)
    assert groups == []
    assert approved == set()  # nothing pre-ticked


def test_straightforward_split(tmp_path):
    doc = json.loads(SMALL_DOC)
    doc["paths"]["/books"]["get"]["responses"]["200"]["content"] = {
        "application/json": {"schema": {"type": "array",
                                         "items": {"type": "object"}}},
        "text/plain": {"schema": {"type": "string"}}}
    content = json.dumps(doc)
    sheet = create_review_sheet(str(tmp_path), content)
    md = (tmp_path / "review" / "restbehave-review.md").read_text()
    # No 2xx schema in review: JSON schema straightforward, text/plain
    # duplicate dropped. 3 positive + 1 schema. (Non-2xx schemas do go
    # to review; see test_release_023_fixes.py.)
    assert sheet["straightforward"] == 4
    schema_rows = [line for line in md.splitlines() if "| schema |" in line and "SC-" in line]
    assert schema_rows == []
    result = generate_straightforward_features(
        str(tmp_path), content, allow_mutations=True)
    assert result["generated"] == 4
    assert result["invalid"] == []
    features = sorted(p.name for p in (tmp_path / "features").glob("auto_*.feature"))
    assert len(features) == 4


def test_mutation_flag_accepts_true(monkeypatch):
    from restbehave.authorization import authorize_target
    monkeypatch.setenv("RESTBEHAVE_ALLOWED_ORIGINS", "https://api.example.com")
    for value in ("1", "true", "yes", "TRUE"):
        monkeypatch.setenv("RESTBEHAVE_ALLOW_MUTATIONS", value)
        authorize_target("POST", "https://api.example.com/items")
    monkeypatch.setenv("RESTBEHAVE_ALLOW_MUTATIONS", "0")
    with pytest.raises(PermissionError):
        authorize_target("DELETE", "https://api.example.com/items/1")
