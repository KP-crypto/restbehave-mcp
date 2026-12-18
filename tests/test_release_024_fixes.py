"""Regression tests for the 0.2.4 large/multi-file spec fixes.

Stripe (612 operations) OOM-killed the MCP server on inspect/plan/
generate because expanded schemas were serialised per operation/
scenario/feature, and DigitalOcean resolved only 15/711 paths at the
50-external-file cap. Summary responses, trimmed embedded schemas,
copy-on-write fixtures, parallel prefetch with raised caps, a brief
external-file cache, and YAML anchor support bound both.
"""
import json
from unittest.mock import MagicMock, patch

import pytest

from restbehave import openapi, plan_features, review, server
from restbehave.openapi import inspect_document
from restbehave.planning import plan_document
from restbehave.review import (generate_straightforward_features,
                             trim_response_schema)

BASE = "https://api.example.com"


def doc(paths, **extra):
    return json.dumps({"openapi": "3.0.1",
                       "info": {"title": "Test API", "version": "1"},
                       "servers": [{"url": BASE}], "paths": paths, **extra})


def big_schema(properties=800):
    return {"type": "object", "required": ["id"],
            "properties": {"id": {"type": "string"}, **{
                f"field{i}": {"type": "object",
                              "properties": {"nested": {"type": "string"},
                                             "value": {"type": "integer"}}}
                for i in range(properties)}}}


SCHEMA = big_schema()
MEDIA = {"application/json": {"schema": {"$ref": "#/components/schemas/Big"}}}
BIG_DOC = doc(
    {f"/items{i}": {"get": {"operationId": f"list{i}",
                            "parameters": [{
                                "name": "limit", "in": "query",
                                "required": True,
                                "schema": {"type": "integer"}}],
                            "responses": {
                                "200": {"description": "ok",
                                        "content": MEDIA},
                                "404": {"description": "missing",
                                        "content": MEDIA}}}}
     for i in range(30)},
    components={"schemas": {"Big": SCHEMA}},
    security=[{"bearerAuth": []}])


# 1. Summary inspect/plan by default, full opt-in ---------------------------

def test_inspect_summary_by_default():
    result = inspect_document(BIG_DOC)
    assert result["detail"] == "summary"
    assert result["operation_count"] == 30
    operation = result["operations"][0]
    assert operation["method"] == "GET"
    assert operation["path"] == "/items0"
    assert operation["operation_id"] == "list0"
    assert operation["parameters"] == [
        {"name": "limit", "in": "query", "required": True,
         "type": "integer"}]
    assert operation["response_statuses"] == ["200", "404"]
    assert operation["response_media_types"] == ["application/json"]
    assert operation["requires_auth"] is True
    assert operation["security_schemes"] == ["bearerAuth"]
    # No expanded schemas anywhere in the summary.
    assert "responses" not in operation
    assert "request_body" not in operation
    assert "field799" not in json.dumps(result)
    assert len(json.dumps(result)) < 20_000


def test_inspect_full_opt_in_preserves_old_shape():
    result = inspect_document(BIG_DOC, detail="full")
    schema = result["operations"][0]["responses"]["200"]["content"][
        "application/json"]["schema"]
    assert schema["properties"]["field799"]["type"] == "object"
    assert "detail" not in result


def test_plan_summary_by_default_and_full_opt_in():
    result = plan_document(BIG_DOC)
    assert result["detail"] == "summary"
    assert result["category_counts"]["schema"] == 60
    schema_rows = [row for row in result["scenarios"]
                   if row["category"] == "schema"]
    assert schema_rows
    for row in schema_rows:
        assert "schema" not in row["change"]
        summary = row["change"]["schema_summary"]
        assert summary["type"] == "object"
        assert summary["property_count"] == 801
        assert summary["required"] == ["id"]
        assert len(summary["properties"]) <= 100
    assert "field799" not in json.dumps(result)

    full = plan_document(BIG_DOC, detail="full")
    full_schema = next(row for row in full["scenarios"]
                       if row["category"] == "schema")
    assert full_schema["change"]["schema"]["properties"][
        "field799"]["type"] == "object"


def test_detail_validation_and_server_tools():
    for call in (lambda: inspect_document(BIG_DOC, detail="everything"),
                 lambda: plan_document(BIG_DOC, detail=""),
                 lambda: server.inspect_api_document(BIG_DOC, detail="x"),
                 lambda: server.plan_api_document(BIG_DOC, detail="x")):
        with pytest.raises(ValueError, match="detail"):
            call()
    assert server.inspect_api_document(BIG_DOC)["detail"] == "summary"
    assert server.plan_api_document(BIG_DOC)["detail"] == "summary"
    assert "responses" in server.inspect_api_document(
        BIG_DOC, detail="full")["operations"][0]


def test_plan_summary_caps_large_enum():
    content = doc({"/x": {"get": {
        "parameters": [{"name": "kind", "in": "query", "required": True,
                        "schema": {"type": "string",
                                   "enum": [f"v{i}" for i in range(200)]}}],
        "responses": {"200": {"description": "ok"}}}}})
    row = next(row for row in plan_document(content)["scenarios"]
               if row["category"] == "enum")
    assert len(row["change"]["allowed"]) == 50
    assert row["change"]["allowed_count"] == 200


# 2. Trimmed embedded response schemas -------------------------------------

def test_trim_response_schema():
    small = {"type": "object", "properties": {"id": {"type": "string"}}}
    assert trim_response_schema(small) is small
    trimmed = trim_response_schema(SCHEMA)
    assert trimmed["type"] == "object"
    assert trimmed["required"] == ["id"]
    assert trimmed["properties"]["id"] == {"type": "string"}
    assert trimmed["properties"]["field10"] == {"type": "object"}
    assert "x-restbehave-schema-trimmed" in trimmed
    assert len(json.dumps(trimmed)) <= review.MAX_EMBEDDED_SCHEMA_BYTES
    # Cached by identity for batches sharing schema objects.
    cache = {}
    assert trim_response_schema(SCHEMA, cache) is \
        trim_response_schema(SCHEMA, cache)


def test_serialised_size_counts_shared_subtrees_and_stops():
    shared = {"type": "object",
              "properties": {f"f{i}": {"type": "string"}
                             for i in range(100)}}
    repeated = {"allOf": [shared] * 50}
    # Serialising repeats the shared subtree 50 times; the estimate
    # must too, and must stop at the cap instead of walking it all.
    assert review._serialised_size(repeated) > \
        review.MAX_EMBEDDED_SCHEMA_BYTES
    assert review._serialised_size({"type": "string"}) < 100


def test_generated_feature_schema_trimmed(tmp_path):
    result = generate_straightforward_features(
        str(tmp_path), BIG_DOC, auth_env="API_TOKEN")
    assert result["generated"] == 60  # positive + schema per operation
    assert result["invalid"] == []
    features = list((tmp_path / "features").glob("auto_*.feature"))
    assert len(features) == 60
    for feature in features:
        assert feature.stat().st_size <= \
            review.MAX_EMBEDDED_SCHEMA_BYTES + 4096
    schema_features = [f.read_text() for f in features
                       if "response schema" in f.read_text()]
    assert schema_features
    assert all("x-restbehave-schema-trimmed" in text
               for text in schema_features)
    assert all('"field10": {"type": "object"}' in text
               for text in schema_features)


def test_small_schema_embedded_unchanged(tmp_path):
    content = doc({"/x": {"get": {"responses": {"200": {
        "description": "ok", "content": {"application/json": {
            "schema": {"type": "object", "required": ["id"],
                       "properties": {"id": {"type": "integer"}}}}}}}}}})
    generate_straightforward_features(str(tmp_path), content)
    text = "\n".join(p.read_text()
                     for p in (tmp_path / "features").glob("auto_*.feature"))
    assert '"required": ["id"]' in text
    assert "x-restbehave-schema-trimmed" not in text


# 3. Copy-on-write fixture mutation -----------------------------------------

def test_apply_mutation_copy_on_write():
    fixture = {"name": "test",
               "address": {"city": "test", "zip": "1"},
               "tags": [{"label": "a"}, {"label": "b"}]}
    scenario = {"category": "type", "name": "$/address/city",
                "change": {"documented_type": "string"}}
    mutated = review._apply_mutation(fixture, scenario)
    assert mutated["address"]["city"] == 12345
    assert fixture["address"]["city"] == "test"  # original untouched
    # Untouched subtrees are shared, not deep-copied.
    assert mutated["tags"] is fixture["tags"]
    assert mutated is not fixture
    assert mutated["address"] is not fixture["address"]

    wildcard = {"category": "required", "name": "$/tags/*/label",
                "change": "omit"}
    mutated = review._apply_mutation(fixture, wildcard)
    assert mutated["tags"] == [{}, {"label": "b"}]
    assert fixture["tags"][0] == {"label": "a"}
    assert mutated["address"] is fixture["address"]


# 4. External $refs: raised caps, parallel prefetch, cache ------------------

def test_external_caps_raised():
    assert openapi.MAX_EXTERNAL_FILES >= 1000
    assert openapi.MAX_EXTERNAL_TOTAL_BYTES >= 64_000_000


def test_many_external_files_via_document_path(tmp_path):
    # 120 path files: beyond the old 50-file cap, all must resolve.
    paths = {}
    for i in range(120):
        (tmp_path / f"p{i}.yaml").write_text(json.dumps(
            {"get": {"operationId": f"op{i}",
                     "responses": {"200": {"description": "ok"}}}}))
        paths[f"/p{i}"] = {"$ref": f"./p{i}.yaml"}
    root = tmp_path / "root.json"
    root.write_text(doc(paths))
    result = inspect_document(document_path=str(root))
    assert result["operation_count"] == 120
    assert result["issues"] == []


def test_external_total_bytes_cap(tmp_path, monkeypatch):
    paths = {}
    for i in range(10):
        (tmp_path / f"p{i}.yaml").write_text(json.dumps(
            {"get": {"responses": {"200": {"description": "x" * 500}}}}))
        paths[f"/p{i}"] = {"$ref": f"./p{i}.yaml"}
    root = tmp_path / "root.json"
    root.write_text(doc(paths))
    monkeypatch.setattr(openapi, "MAX_EXTERNAL_TOTAL_BYTES", 2000)
    result = inspect_document(document_path=str(root))
    assert 0 < result["operation_count"] < 10
    assert any("total size limit" in issue for issue in result["issues"])


def test_prefetch_failure_isolated_and_unused_ref_ignored(tmp_path):
    (tmp_path / "ok.yaml").write_text(json.dumps(
        {"get": {"responses": {"200": {"description": "ok"}}}}))
    root = tmp_path / "root.json"
    root.write_text(doc(
        {"/ok": {"$ref": "./ok.yaml"},
         "/broken": {"$ref": "./missing.yaml"}},
        # Referenced only from components, never used by a path:
        # prefetch must not fetch it and it must not fail the document.
        components={"schemas": {"Unused": {"$ref": "./also-missing.yaml"}}}))
    result = inspect_document(document_path=str(root))
    assert result["operation_count"] == 1
    assert any("missing.yaml" in issue for issue in result["issues"])
    assert not any("also-missing" in issue for issue in result["issues"])


class _FakeResponse:
    def __init__(self, text, url, status=200):
        self._data = text.encode()
        self.url = url
        self.status_code = status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def iter_content(self, size):
        yield self._data


def test_external_url_files_cached_across_calls():
    root = doc({"/users": {"$ref": "./users.yaml"}})
    users = json.dumps({"get": {"responses": {"200": {"description": "ok"}}}})
    pages = {"https://cache-test.example.com/api/root.json": root,
             "https://cache-test.example.com/api/users.yaml": users}
    calls = []

    def fake_client():
        client = MagicMock()
        client.proxies_for.return_value = {}

        def get(url, **kwargs):
            calls.append(url)
            return _FakeResponse(pages[url], url)

        client._session.get.side_effect = get
        return client

    openapi._external_cache.clear()
    openapi._external_cache_bytes = 0
    try:
        with patch("restbehave.http.APIClient", fake_client):
            first = inspect_document(
                document_url="https://cache-test.example.com/api/root.json")
            second = inspect_document(
                document_url="https://cache-test.example.com/api/root.json")
    finally:
        openapi._external_cache.clear()
        openapi._external_cache_bytes = 0
    assert first["operation_count"] == second["operation_count"] == 1
    # Root fetched fresh each time; the external file only once.
    assert calls.count(
        "https://cache-test.example.com/api/root.json") == 2
    assert calls.count(
        "https://cache-test.example.com/api/users.yaml") == 1


def test_fetch_retries_transient_failure_once():
    root = doc({"/users": {"$ref": "./users.yaml"}})
    users = json.dumps({"get": {"responses": {"200": {"description": "ok"}}}})
    pages = {"https://retry-test.example.com/root.json": root,
             "https://retry-test.example.com/users.yaml": users}
    attempts = {"users": 0}

    def fake_client():
        client = MagicMock()
        client.proxies_for.return_value = {}

        def get(url, **kwargs):
            if url.endswith("users.yaml"):
                attempts["users"] += 1
                if attempts["users"] == 1:
                    raise TimeoutError("flaky")
            return _FakeResponse(pages[url], url)

        client._session.get.side_effect = get
        return client

    openapi._external_cache.clear()
    openapi._external_cache_bytes = 0
    try:
        with patch("restbehave.http.APIClient", fake_client):
            result = inspect_document(
                document_url="https://retry-test.example.com/root.json")
    finally:
        openapi._external_cache.clear()
        openapi._external_cache_bytes = 0
    assert result["operation_count"] == 1
    assert attempts["users"] == 2


# 5. YAML anchors/aliases ----------------------------------------------------

def test_yaml_anchors_aliases_and_merge_keys():
    content = """
openapi: 3.0.1
info: {title: Anchored, version: '1'}
servers: [{url: https://api.example.com}]
paths:
  /x:
    get:
      responses:
        '200': &ok
          description: ok
          content:
            application/json:
              schema: &schema
                type: object
                properties: {id: {type: string}}
        '201':
          <<: *ok
          description: created
  /y:
    get:
      responses:
        '200':
          description: ok
          content:
            application/json:
              schema: *schema
"""
    result = inspect_document(content)
    assert result["operation_count"] == 2
    assert result["issues"] == []
    full = inspect_document(content, detail="full")
    schema = full["operations"][1]["responses"]["200"]["content"][
        "application/json"]["schema"]
    assert schema["properties"]["id"] == {"type": "string"}


def test_yaml_recursive_alias_rejected():
    with pytest.raises(ValueError, match="Recursive YAML"):
        openapi._parse_yaml("a: &x\n  self: *x\n")


def test_yaml_expansion_bounded(monkeypatch):
    monkeypatch.setattr(openapi, "MAX_PARSED_ENTRIES", 50)
    content = "base: &base {a: 1, b: 2, c: 3, d: 4, e: 5}\n" + "".join(
        f"k{i}: {{<<: *base, extra: {i}}}\n" for i in range(30))
    with pytest.raises(ValueError, match="expands beyond"):
        openapi._parse_yaml(content)


# 6. Batch generation streams and isolates invalid rows ---------------------

def test_batch_generation_invalid_row_isolated(tmp_path):
    content = doc({"/x": {"get": {"responses": {"200": {}}}}})
    catalog = plan_document(content, detail="full")
    sid = catalog["scenarios"][0]["id"]
    step = {"name": "read", "method": "GET", "url": f"{BASE}/x",
            "expected_status": 200}
    result = plan_features.generate_catalog_features(
        str(tmp_path),
        [{"scenario_id": "SC-99999", "name": "Nope", "steps": [step]},
         {"scenario_id": sid, "name": "Read", "steps": [step]}],
        catalog, "0" * 64)
    assert result["generated"] == 1
    assert [row["id"] for row in result["invalid"]] == ["SC-99999"]
    assert (tmp_path / "features/Read.feature").exists()
    assert (tmp_path / "features/steps/detailed_api_steps.py").exists()
    assert "requirements.txt" in result["created"]
