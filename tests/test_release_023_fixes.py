"""Regression tests for the 0.2.3 real-world spec fixes."""
import json
import time
from unittest.mock import MagicMock, patch

import pytest

from restbehave import openapi, plan_features, server
from restbehave.openapi import inspect_document, parse_document
from restbehave.planning import plan_document
from restbehave.review import (create_review_sheet,
                             generate_from_review_sheet,
                             generate_straightforward_features)

BASE = "https://api.example.com"


def doc(paths, **extra):
    return json.dumps({"openapi": "3.0.1",
                       "info": {"title": "Test API", "version": "1"},
                       "servers": [{"url": BASE}], "paths": paths, **extra})


def features(tmp_path, pattern="auto_*.feature"):
    return {p.name: p.read_text()
            for p in (tmp_path / "features").glob(pattern)}


def sidecar(tmp_path):
    return json.loads(
        (tmp_path / "review/restbehave-review.json").read_text())


# 1. Size limit, document sources, inspect summary -------------------------

def test_document_over_2mb_accepted_over_20mb_rejected():
    big = doc({"/x": {"get": {"responses": {"200": {"description": "ok"}}}}},
              info={"title": "Big", "version": "1",
                    "description": "x" * 2_500_000})
    assert inspect_document(big)["operation_count"] == 1
    with pytest.raises(ValueError, match="20 MB"):
        parse_document("x" * 20_000_001)


def test_exactly_one_document_source(tmp_path):
    spec = tmp_path / "spec.json"
    spec.write_text(doc({"/x": {"get": {"responses": {"200": {}}}}}))
    for kwargs in ({}, {"content": "{}", "document_path": str(spec)},
                   {"document_url": "https://x.test/a.json",
                    "document_path": str(spec)}):
        with pytest.raises(ValueError, match="exactly one"):
            inspect_document(**kwargs)
    result = inspect_document(document_path=str(spec))
    assert result["title"] == "Test API"
    assert result["operation_count"] == 1
    assert result["methods"] == ["GET"]
    assert plan_document(document_path=str(spec))["operation_count"] == 1
    with pytest.raises(ValueError, match="does not exist"):
        inspect_document(document_path=str(tmp_path / "missing.json"))



def _users_yaml(schema_ref):
    schema = {"$ref": schema_ref}
    media = {"application/json": {"schema": schema}}
    response = {"description": "ok", "content": media}
    operation = {"operationId": "listUsers", "responses": {"200": response}}
    return json.dumps({"get": operation})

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


def _fake_client(pages, calls):
    client = MagicMock()
    client.proxies_for.return_value = {"https": "http://proxy.test:8080"}

    def get(url, **kwargs):
        calls.append((url, kwargs))
        if url not in pages:
            return _FakeResponse("nope", url, status=404)
        return _FakeResponse(pages[url], url)

    client._session.get.side_effect = get
    return client


def test_document_url_fetch_and_relative_external_ref():
    root = doc({"/users": {"$ref": "./users.yaml"}})
    users = _users_yaml("./schemas.yaml#/User")
    schemas = json.dumps({"User": {"type": "object",
                                   "properties": {"id": {"type": "integer"}}}})
    pages = {"https://specs.example.com/api/root.json": root,
             "https://specs.example.com/api/users.yaml": users,
             "https://specs.example.com/api/schemas.yaml": schemas}
    calls = []
    with patch.object(openapi, "APIClient",
                      lambda: _fake_client(pages, calls), create=True), \
            patch("restbehave.http.APIClient",
                  lambda: _fake_client(pages, calls)):
        result = inspect_document(
            document_url="https://specs.example.com/api/root.json",
            detail="full")
    assert result["operation_count"] == 1
    assert result["issues"] == []
    schema = result["operations"][0]["responses"]["200"]["content"][
        "application/json"]["schema"]
    assert schema["properties"]["id"] == {"type": "integer"}
    # Proxy policy is consulted for the fetch, like API requests.
    assert calls[0][1]["proxies"] == {"https": "http://proxy.test:8080"}
    assert calls[0][1]["stream"] is True


def test_document_url_rejects_non_http_and_credentials():
    for url in ("ftp://example.com/spec.json",
                "https://user:pass@example.com/spec.json", "file:///etc/x"):
        with pytest.raises(ValueError, match="document_url"):
            inspect_document(document_url=url)


# 2. External / multi-file $refs -------------------------------------------

def _multi_file(tmp_path):
    (tmp_path / "paths").mkdir()
    (tmp_path / "paths" / "users.yaml").write_text(
        _users_yaml("../schemas.yaml#/User"))
    (tmp_path / "schemas.yaml").write_text(json.dumps(
        {"User": {"type": "object"}}))
    root = tmp_path / "root.json"
    root.write_text(doc({"/users": {"$ref": "./paths/users.yaml"}}))
    return root


def test_external_refs_via_document_path(tmp_path):
    root = _multi_file(tmp_path)
    result = inspect_document(document_path=str(root))
    assert result["operation_count"] == 1
    assert result["issues"] == []
    ws = tmp_path / "ws"
    ws.mkdir()
    sheet = create_review_sheet(str(ws), document_path=str(root))
    assert sheet["straightforward"] == 2  # positive + 200 schema
    generated = generate_straightforward_features(
        str(ws), document_path=str(root))
    assert generated["generated"] == 2
    assert generated["invalid"] == []


def test_external_ref_without_base_has_clear_issue():
    content = doc({f"/p{i}": {"$ref": "./paths/x.yaml"} for i in range(10)})
    result = inspect_document(content)
    assert result["operation_count"] == 0
    assert len(result["issues"]) == 1  # collapsed, not one per path
    assert "10 paths unresolved" in result["issues"][0]
    assert "document_url or document_path" in result["issues"][0]


def test_external_ref_confined_to_root_tree(tmp_path):
    (tmp_path / "outside.yaml").write_text(json.dumps(
        {"get": {"responses": {"200": {}}}}))
    inner = tmp_path / "spec"
    inner.mkdir()
    root = inner / "root.json"
    root.write_text(doc({"/x": {"$ref": "../outside.yaml"}}))
    result = inspect_document(document_path=str(root))
    assert result["operation_count"] == 0
    assert "outside the root document directory" in result["issues"][0]


def test_external_ref_missing_file_and_limit(tmp_path, monkeypatch):
    root = tmp_path / "root.json"
    root.write_text(doc({"/x": {"$ref": "./missing.yaml"}}))
    result = inspect_document(document_path=str(root))
    assert "Cannot resolve external $ref" in result["issues"][0]
    assert "does not exist" in result["issues"][0]

    for i in range(3):
        (tmp_path / f"p{i}.yaml").write_text(json.dumps(
            {"get": {"responses": {"200": {}}}}))
    root.write_text(doc({f"/p{i}": {"$ref": f"./p{i}.yaml"}
                         for i in range(3)}))
    monkeypatch.setattr(openapi, "MAX_EXTERNAL_FILES", 2)
    result = inspect_document(document_path=str(root))
    assert result["operation_count"] == 2
    assert any("limit exceeded" in issue for issue in result["issues"])


def test_external_ref_cycle_reported(tmp_path):
    (tmp_path / "a.yaml").write_text(json.dumps({"$ref": "./b.yaml"}))
    (tmp_path / "b.yaml").write_text(json.dumps({"$ref": "./a.yaml"}))
    root = tmp_path / "root.json"
    root.write_text(doc({"/x": {"$ref": "./a.yaml"}}))
    result = inspect_document(document_path=str(root))
    assert result["operation_count"] == 0
    assert "Recursive" in result["issues"][0]


# 3. Lone surrogates --------------------------------------------------------

def test_lone_surrogates_sanitised(tmp_path):
    content = ('{"openapi": "3.0.1", "info": {"title": "Twi\\ud800lio '
               '\\ud83d\\ude00", "version": "1"}, "servers": '
               '[{"url": "https://api.example.com"}], "paths": {"/x": '
               '{"get": {"responses": {"200": {"description": "ok"}}}}}}')
    result = inspect_document(content)
    assert result["title"] == "Twi\ufffdlio \U0001f600"
    json.dumps(result, ensure_ascii=False).encode("utf-8")  # no crash
    json.dumps(server.inspect_api_document(content),
               ensure_ascii=False).encode("utf-8")
    create_review_sheet(str(tmp_path), content)
    (tmp_path / "review/restbehave-review.md").read_text(encoding="utf-8")
    assert openapi.sanitise({"a": ["\ud800", "\ud83d\ude00"]}) == \
        {"a": ["\ufffd", "\U0001f600"]}


# 5/6. Query and path parameter fixtures ------------------------------------

PARAM_DOC = doc({
    "/pet/findByStatus": {"get": {
        "parameters": [{"name": "status", "in": "query", "required": True,
                        "schema": {"type": "string",
                                   "enum": ["available", "pending"]}}],
        "responses": {"200": {"description": "ok"}}}},
    "/search": {"get": {
        "parameters": [
            {"name": "q", "in": "query", "required": True,
             "example": "books", "schema": {"type": "string"}},
            {"name": "limit", "in": "query", "required": True,
             "schema": {"type": "integer", "default": 25}},
            {"name": "verbose", "in": "query", "required": False,
             "schema": {"type": "boolean"}}],
        "responses": {"200": {"description": "ok"}}}},
    "/user/{username}": {"get": {
        "parameters": [{"name": "username", "in": "path", "required": True,
                        "schema": {"type": "string"}}],
        "responses": {"200": {"description": "ok"}}}},
    "/pet/{petId}": {"get": {
        "parameters": [{"name": "petId", "in": "path", "required": True,
                        "schema": {"type": "integer"}}],
        "responses": {"200": {"description": "ok"}}}},
    "/things/{id}": {"get": {
        "parameters": [{"name": "id", "in": "path", "required": True,
                        "schema": {"type": "string", "format": "uuid"}}],
        "responses": {"200": {"description": "ok"}}}},
    "/mail/{email}": {"get": {
        "parameters": [{"name": "email", "in": "path", "required": True,
                        "schema": {"type": "string", "format": "email"}}],
        "responses": {"200": {"description": "ok"}}}},
})


def test_query_and_path_fixtures_in_features(tmp_path):
    result = generate_straightforward_features(str(tmp_path), PARAM_DOC)
    assert result["invalid"] == []
    text = "\n".join(features(tmp_path).values())
    assert 'option params is {"status": "available"}' in text
    assert 'option params is {"q": "books", "limit": 25}' in text
    assert "verbose" not in text  # optional query param omitted
    assert f"{BASE}/user/testuser" in text
    assert f"{BASE}/pet/1" in text
    assert f"{BASE}/things/00000000-0000-4000-8000-000000000000" in text
    assert f"{BASE}/mail/test%40example.com" in text  # URL-quoted


# 7. Auth split --------------------------------------------------------------

def _auth_doc():
    schema = {"type": "object"}
    media = {"application/json": {"schema": schema}}
    secure = {"get": {"operationId": "secure", "responses": {
        "200": {"description": "ok", "content": media}}}}
    open_op = {"get": {"operationId": "open", "security": [],
                       "responses": {"200": {"description": "ok"}}}}
    schemes = {"bearerAuth": {"type": "http", "scheme": "bearer"}}
    return doc({"/secure": secure, "/open": open_op},
               security=[{"bearerAuth": []}],
               components={"securitySchemes": schemes})


AUTH_DOC = _auth_doc()


def test_auth_required_not_straightforward_without_fixture(tmp_path):
    result = generate_straightforward_features(str(tmp_path), AUTH_DOC)
    assert result["generated"] == 1  # only the open operation
    assert result["requires_auth"] == 2  # positive + schema held back
    sheet = create_review_sheet(str(tmp_path), AUTH_DOC)
    assert sheet["straightforward"] == 1
    assert sheet["requires_auth"] == 2
    held = [r for r in sidecar(tmp_path)["rows"]
            if r["category"] in {"positive", "schema"}]
    assert len(held) == 2
    assert all(r["requires_auth"] for r in held)
    assert all("requires authentication" in r["description"] for r in held)
    markdown = (tmp_path / "review/restbehave-review.md").read_text()
    assert "requires authentication" in markdown


def test_auth_env_makes_auth_operations_straightforward(tmp_path):
    result = generate_straightforward_features(
        str(tmp_path), AUTH_DOC, auth_env="API_TOKEN")
    assert result["generated"] == 3
    text = "\n".join(features(tmp_path).values())
    assert 'option auth_type is "bearer"' in text
    assert 'option secret_env is "API_TOKEN"' in text
    assert 'option auth_header is "Authorization"' in text
    # The open operation must not receive credentials.
    open_feature = [t for t in features(tmp_path).values()
                    if "/open" in t][0]
    assert "secret_env" not in open_feature


def test_auth_api_key_and_validation(tmp_path):
    result = generate_straightforward_features(
        str(tmp_path), AUTH_DOC, auth_env="API_KEY", auth_type="api_key",
        auth_header="X-API-Key")
    assert result["generated"] == 3
    text = "\n".join(features(tmp_path).values())
    assert 'option auth_type is "api_key"' in text
    assert 'option auth_header is "X-API-Key"' in text
    with pytest.raises(ValueError, match="auth_env"):
        generate_straightforward_features(str(tmp_path), AUTH_DOC,
                                          auth_env="not a name!")
    with pytest.raises(ValueError, match="username_env"):
        generate_straightforward_features(str(tmp_path), AUTH_DOC,
                                          auth_env="X", auth_type="basic")
    basic = tmp_path / "basic"
    basic.mkdir()
    result = generate_straightforward_features(
        str(basic), AUTH_DOC, auth_env="API_SECRET", auth_type="basic",
        username_env="API_USER")
    assert result["generated"] == 3
    text = "\n".join(features(basic).values())
    assert 'option auth_type is "basic"' in text
    assert 'option username_env is "API_USER"' in text


def test_optional_security_is_straightforward(tmp_path):
    content = doc({"/maybe": {"get": {"responses": {"200": {}}}}},
                  security=[{}, {"bearerAuth": []}])
    result = generate_straightforward_features(str(tmp_path), content)
    assert result["generated"] == 1
    assert result["requires_auth"] == 0


def test_review_sheet_carries_auth_fields(tmp_path):
    schema = {"type": "object", "required": ["name"],
              "properties": {"name": {"type": "string"}}}
    body = {"required": True,
            "content": {"application/json": {"schema": schema}}}
    operation = {"post": {"requestBody": body,
                          "responses": {"200": {"description": "ok"}}}}
    content = doc({"/secure": operation}, security=[{"bearerAuth": []}])
    create_review_sheet(str(tmp_path), content, auth_env="API_TOKEN")
    rows = sidecar(tmp_path)["rows"]
    assert rows and all(r.get("secret_env") == "API_TOKEN" for r in rows)
    md = tmp_path / "review/restbehave-review.md"
    md.write_text(md.read_text() + "\napprove: required=400\n")
    result = generate_from_review_sheet(str(tmp_path), content,
                                        allow_mutations=True)
    assert result["generated"] >= 1
    text = "\n".join(features(tmp_path, "review_*.feature").values())
    assert 'option secret_env is "API_TOKEN"' in text


def test_approved_auth_row_with_override(tmp_path):
    create_review_sheet(str(tmp_path), AUTH_DOC)
    md = tmp_path / "review/restbehave-review.md"
    md.write_text(md.read_text() + "\napprove: positive=200\n")
    result = generate_from_review_sheet(str(tmp_path), AUTH_DOC,
                                        auth_env="API_TOKEN")
    assert result["generated"] == 1
    text = "\n".join(features(tmp_path, "review_*.feature").values())
    assert 'option secret_env is "API_TOKEN"' in text
    assert "/secure" in text


# 8. Error schemas go to review ----------------------------------------------

ERROR_DOC = doc({"/items": {"get": {"responses": {
    "200": {"description": "ok", "content": {
        "application/json": {"schema": {"type": "array"}}}},
    "404": {"description": "missing", "content": {
        "application/json": {"schema": {"type": "object",
                                        "properties": {
                                            "error": {"type": "string"}}}},
        "text/plain": {"schema": {"type": "string"}}}},
    "500": {"description": "boom", "content": {
        "text/plain": {"schema": {"type": "string"}},
        "application/json": {"schema": {"type": "object"}}}},
}}}})


def test_error_schemas_in_review_not_straightforward(tmp_path):
    result = generate_straightforward_features(str(tmp_path), ERROR_DOC)
    assert result["generated"] == 2  # 200 positive + 200 schema only
    text = "\n".join(features(tmp_path).values())
    assert "status should be 404" not in text
    assert "status should be 500" not in text

    sheet = create_review_sheet(str(tmp_path), ERROR_DOC)
    assert sheet["straightforward"] == 2
    schema_rows = [r for r in sidecar(tmp_path)["rows"]
                   if r["category"] == "schema"]
    # One per error status, application/json preferred over text/plain.
    assert sorted(r["expected_status"] for r in schema_rows) == [404, 500]
    assert all(r["media_type"] == "application/json" for r in schema_rows)
    assert all(r["response_schema"] for r in schema_rows)


def test_approved_error_schema_generates(tmp_path):
    create_review_sheet(str(tmp_path), ERROR_DOC)
    md = tmp_path / "review/restbehave-review.md"
    lines = [line.replace("[ ]", "[x]", 1) if "| schema |" in line
             and "404" in line else line
             for line in md.read_text().splitlines()]
    md.write_text("\n".join(lines))
    result = generate_from_review_sheet(str(tmp_path), ERROR_DOC)
    assert result["generated"] == 1
    text = "\n".join(features(tmp_path, "review_*.feature").values())
    assert "status should be 404" in text
    assert "response schema" in text


# formData -------------------------------------------------------------------

def test_form_data_required_params_become_form_fields(tmp_path):
    content = json.dumps({
        "swagger": "2.0", "info": {"title": "Petstore", "version": "1"},
        "host": "api.example.com", "schemes": ["https"],
        "paths": {"/pet/{petId}": {"post": {
            "operationId": "updatePetWithForm",
            "consumes": ["application/x-www-form-urlencoded"],
            "parameters": [
                {"name": "petId", "in": "path", "required": True,
                 "type": "integer"},
                {"name": "name", "in": "formData", "required": True,
                 "type": "string"},
                {"name": "status", "in": "formData", "required": True,
                 "type": "string", "enum": ["available", "sold"]}],
            "responses": {"200": {"description": "ok"}}}}}})
    result = generate_straightforward_features(
        str(tmp_path), content, allow_mutations=True)
    assert result["generated"] == 1
    text = "\n".join(features(tmp_path).values())
    assert f"{BASE}/pet/1" in text
    assert 'option body_type is "form"' in text
    assert 'option form_fields is {"name": "test", "status": "available"}' in text


# 4. Performance: batch generation, no per-row re-plan -----------------------

def test_batch_generation_timing(tmp_path, monkeypatch):
    schema = {"type": "object", "properties": {
        f"field{j}": {"type": "string"} for j in range(10)}}
    media = {"application/json": {"schema": schema}}
    response = {"description": "ok", "content": media}
    paths = {}
    for i in range(200):
        operation = {"operationId": f"list{i}",
                     "responses": {"200": response}}
        paths[f"/items{i}"] = {"get": operation}
    content = doc(paths)

    def forbidden(*args, **kwargs):
        raise AssertionError("per-row generate_catalog_feature called")

    monkeypatch.setattr(plan_features, "generate_catalog_feature", forbidden)
    start = time.perf_counter()
    result = generate_straightforward_features(str(tmp_path), content)
    elapsed = time.perf_counter() - start
    assert result["generated"] == 400
    assert result["invalid"] == []
    # Generous bound: the old per-row re-plan took minutes on documents
    # this size; batch generation should take a few seconds at most.
    assert elapsed < 20


def test_catalog_feature_with_document_path_and_precomputed(tmp_path):
    spec = tmp_path / "spec.json"
    spec.write_text(doc({"/x": {"get": {"responses": {"200": {}}}}}))
    catalog = plan_document(document_path=str(spec))
    sid = catalog["scenarios"][0]["id"]
    step = {"name": "read", "method": "GET", "url": f"{BASE}/x",
            "expected_status": 200}
    ws = tmp_path / "ws"
    ws.mkdir()
    plan_features.generate_catalog_feature(
        str(ws), None, sid, "FromPath", [step],
        document_path=str(spec))
    plan_features.generate_catalog_feature(
        str(ws), None, sid, "Precomputed", [step],
        catalog=catalog, spec_hash="0" * 64)
    assert (ws / "features/FromPath.feature").exists()
    assert (ws / "features/Precomputed.feature").exists()
    with pytest.raises(ValueError, match="spec_hash"):
        plan_features.generate_catalog_feature(
            str(ws), None, sid, "NoHash", [step], catalog=catalog)


def test_server_document_tools_accept_sources(tmp_path, monkeypatch):
    spec = tmp_path / "spec.json"
    spec.write_text(AUTH_DOC)
    monkeypatch.setenv("RESTBEHAVE_WORKSPACE", str(tmp_path))
    assert server.inspect_api_document(
        document_path=str(spec))["operation_count"] == 2
    assert server.plan_api_document(
        document_path=str(spec))["operation_count"] == 2
    result = server.generate_straightforward_features(
        str(tmp_path), document_path=str(spec), auth_env="API_TOKEN")
    assert result["generated"] == 3
    sheet = server.create_review_sheet(
        str(tmp_path), document_path=str(spec), auth_env="API_TOKEN")
    assert sheet["straightforward"] == 3
    with pytest.raises(ValueError, match="exactly one"):
        server.inspect_api_document(content="{}", document_path=str(spec))


def test_non_json_only_2xx_schema_goes_to_review(tmp_path):
    content = doc({"/image": {"get": {"responses": {
        "200": {"description": "ok", "content": {
            "image/png": {"schema": {"type": "string",
                                     "format": "binary"}}}}}}}})
    result = generate_straightforward_features(str(tmp_path), content)
    assert result["generated"] == 1  # positive only, no invalid schema row
    assert result["invalid"] == []
    create_review_sheet(str(tmp_path), content)
    schema_rows = [r for r in sidecar(tmp_path)["rows"]
                   if r["category"] == "schema"]
    assert len(schema_rows) == 1
    assert schema_rows[0]["media_type"] == "image/png"


def test_generate_from_review_sheet_via_document_path(tmp_path):
    spec = tmp_path / "spec.json"
    spec.write_text(AUTH_DOC)
    ws = tmp_path / "ws"
    ws.mkdir()
    create_review_sheet(str(ws), document_path=str(spec))
    md = ws / "review/restbehave-review.md"
    md.write_text(md.read_text() + "\napprove: positive=200\n")
    result = generate_from_review_sheet(
        str(ws), document_path=str(spec), auth_env="API_TOKEN")
    assert result["generated"] == 1
    text = "\n".join(features(ws, "review_*.feature").values())
    assert 'option secret_env is "API_TOKEN"' in text


def test_old_sidecar_rows_still_generate(tmp_path):
    # Sidecars written by 0.2.2 have no params/path_params/form_fields/
    # requires_auth keys; generation must fall back gracefully.
    content = doc({"/user/{username}": {"get": {
        "parameters": [{"name": "username", "in": "path", "required": True,
                        "schema": {"type": "string"}}],
        "responses": {"404": {"description": "missing"}}}}})
    create_review_sheet(str(tmp_path), content)
    sidecar_path = tmp_path / "review/restbehave-review.json"
    data = json.loads(sidecar_path.read_text())
    for row in data["rows"]:
        for key in ("params", "path_params", "form_fields", "requires_auth"):
            row.pop(key, None)
    sidecar_path.write_text(json.dumps(data))
    md = tmp_path / "review/restbehave-review.md"
    md.write_text(md.read_text() + "\napprove: status=404\n")
    result = generate_from_review_sheet(str(tmp_path), content)
    assert result["generated"] == 1
    text = "\n".join(features(tmp_path, "review_*.feature").values())
    assert f"{BASE}/user/1" in text  # legacy fallback placeholder


# 9. Recursive / overly deep schemas ---------------------------------------
# Stripe's spec yielded 0 operations: recursive component schemas hit
# "recursive references require manual review" (367 paths) and the
# depth-60 limit (64 paths). The recurring/too-deep occurrence now
# truncates to a permissive {} placeholder; the operation survives.

CATEGORY = {
    "type": "object", "required": ["name"],
    "properties": {
        "name": {"type": "string"},
        "parent": {"$ref": "#/components/schemas/Category",
                   "title": "Parent category",
                   "description": "The parent"},
        "children": {"type": "array",
                     "items": {"$ref": "#/components/schemas/Category"}},
    },
}
_category_media = {"application/json":
                   {"schema": {"$ref": "#/components/schemas/Category"}}}
RECURSIVE_DOC = doc(
    {"/categories": {
        "get": {"operationId": "listCategories",
                "responses": {"200": {"description": "ok",
                                      "content": _category_media}}},
        "post": {"operationId": "createCategory",
                 "requestBody": {"required": True,
                                 "content": _category_media},
                 "responses": {"201": {"description": "created",
                                       "content": _category_media}}},
    }},
    components={"schemas": {"Category": CATEGORY}})


def test_self_referencing_schema_inspect_and_plan():
    result = inspect_document(RECURSIVE_DOC, detail="full")
    assert result["operation_count"] == 2
    assert any("truncated to permissive placeholders" in issue
               for issue in result["issues"])
    assert not any("unresolved" in issue for issue in result["issues"])
    for operation in result["operations"]:
        status = "200" if operation["method"] == "GET" else "201"
        schema = operation["responses"][status]["content"][
            "application/json"]["schema"]
        # Top level expands fully on every operation (the placeholder
        # is never memoised over the real schema) ...
        assert schema["type"] == "object"
        assert schema["required"] == ["name"]
        assert schema["properties"]["name"] == {"type": "string"}
        # ... only the recursive occurrences truncate, siblings kept.
        assert schema["properties"]["parent"] == {
            "title": "Parent category", "description": "The parent"}
        assert schema["properties"]["children"] == {
            "type": "array", "items": {}}
    catalog = plan_document(RECURSIVE_DOC)
    assert catalog["operation_count"] == 2
    categories = {row["category"] for row in catalog["scenarios"]}
    assert {"positive", "schema"} <= categories
    assert any(row["name"] == "$/name" and row["category"] == "required"
               for row in catalog["scenarios"])
    assert not any("unresolved" in issue for issue in catalog["issues"])


def test_self_referencing_schema_straightforward_generation(tmp_path):
    result = generate_straightforward_features(
        str(tmp_path), RECURSIVE_DOC, allow_mutations=True)
    assert result["generated"] == 4  # positive + schema, GET and POST
    assert result["invalid"] == []
    text = "\n".join(features(tmp_path).values())
    assert '"name": "test"' in text  # request fixture from the schema
    assert "Parent category" in text  # placeholder sibling in schema


def test_mutually_recursive_and_deep_chain_schemas():
    schemas = {
        "A": {"type": "object", "properties": {
            "b": {"$ref": "#/components/schemas/B"}}},
        "B": {"type": "object", "properties": {
            "a": {"$ref": "#/components/schemas/A"},
            "label": {"type": "string"}}},
    }
    # A chain of 80 distinct schemas: no cycle, but expansion depth
    # alone used to fail the path.
    for i in range(80):
        schemas[f"S{i}"] = {"type": "object", "properties": {
            "next": {"$ref": f"#/components/schemas/S{i + 1}"},
            "label": {"type": "string"}}}
    schemas["S80"] = {"type": "string"}
    media = lambda ref: {"application/json": {"schema": {"$ref": ref}}}
    content = doc(
        {"/a": {"get": {"responses": {"200": {
            "description": "ok",
            "content": media("#/components/schemas/A")}}}},
         "/deep": {"get": {"responses": {"200": {
             "description": "ok",
             "content": media("#/components/schemas/S0")}}}}},
        components={"schemas": schemas})
    result = inspect_document(content, detail="full")
    assert result["operation_count"] == 2
    by_path = {op["path"]: op for op in result["operations"]}
    schema_a = by_path["/a"]["responses"]["200"]["content"][
        "application/json"]["schema"]
    assert schema_a["properties"]["b"]["properties"]["label"] == {
        "type": "string"}
    assert schema_a["properties"]["b"]["properties"]["a"] == {}
    node = by_path["/deep"]["responses"]["200"]["content"][
        "application/json"]["schema"]
    steps = 0
    while node.get("properties", {}).get("next"):
        assert node["properties"]["label"] == {"type": "string"}
        node = node["properties"]["next"]
        steps += 1
    # Truncated placeholder (scalar type kept), not the S80 schema.
    assert node == {"type": "object"}
    assert 5 < steps < 80
    assert plan_document(content)["operation_count"] == 2
