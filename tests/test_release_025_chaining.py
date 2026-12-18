"""0.2.5: auto data chaining + mutations default on."""
import inspect
import json

import pytest

from restbehave import authorization, execution, plans, server
from restbehave.plan_features import generate_plan_feature
from restbehave.review import generate_straightforward_features

def _json_schema(props):
    return {"content": {"application/json": {"schema": {
        "type": "object", "properties": props}}}}


def _op(operation_id, responses, **extra):
    return {"operationId": operation_id, "responses": responses, **extra}


def _param(name, where, kind="integer"):
    return {"name": name, "in": where, "required": where == "path",
            "schema": {"type": kind}}


_ID = {"type": "integer"}
_STR = {"type": "string"}
_OK_ID = {"200": {"description": "ok", **_json_schema({"id": _ID})}}
_OK = {"200": {"description": "ok"}}

DOC = {
    "openapi": "3.0.0",
    "info": {"title": "Widgets", "version": "1"},
    "servers": [{"url": "https://api.example.com"}],
    "paths": {
        "/widgets": {
            "post": _op("createWidget",
                        {"201": {"description": "created",
                                 **_json_schema({"id": _ID,
                                                 "name": _STR})}},
                        requestBody=_json_schema(
                            {"id": _ID, "name": _STR,
                             "status": {"type": "string",
                                        "enum": ["available", "sold"]}})),
            "put": _op("updateWidget", _OK,
                       requestBody=_json_schema({"id": _ID,
                                                 "name": _STR})),
        },
        "/widgets/{widgetId}": {
            "get": _op("getWidget", _OK_ID,
                       parameters=[_param("widgetId", "path")]),
            "delete": _op("deleteWidget", _OK,
                          parameters=[_param("widgetId", "path")]),
        },
        "/gadgets/{gadgetId}": {
            "get": _op("getGadget", _OK,
                       parameters=[_param("gadgetId", "path")]),
        },
        "/users": {
            "post": _op("createUser",
                        {"200": {"description": "ok",
                                 **_json_schema({"username": _STR})}},
                        requestBody=_json_schema(
                            {"username": _STR, "password": _STR})),
        },
        "/users/login": {
            "get": _op("login", _OK, parameters=[
                _param("username", "query", "string"),
                _param("password", "query", "string")]),
        },
        "/users/{username}": {
            "get": _op("getUser", _OK,
                       parameters=[_param("username", "path", "string")]),
        },
    },
}
CONTENT = json.dumps(DOC)


def _features(tmp_path, **kwargs):
    result = generate_straightforward_features(
        str(tmp_path), CONTENT, **kwargs)
    texts = {p.name: p.read_text()
             for p in (tmp_path / "features").glob("auto_*.feature")}
    return result, texts


def test_path_id_chains_create_extract_use(tmp_path):
    result, texts = _features(tmp_path)
    chained = [t for t in texts.values()
               if "/widgets/${chained_widgetId}" in t]
    assert chained, texts
    text = chained[0]
    assert 'capture API response value ["chained_widgetId", "/id"]' in text
    # Setup create runs before the target request.
    assert text.index("POST request") < text.index("${chained_widgetId}")
    assert result["chained"] >= 3  # GET, DELETE, PUT body, login, user


def test_username_never_binds_numeric_id(tmp_path):
    _result, texts = _features(tmp_path)
    user = [t for t in texts.values() if "/users/${chained_username}" in t]
    assert user
    assert '["chained_username", "/username"]' in user[0]


def test_login_query_chains_username_and_password(tmp_path):
    _result, texts = _features(tmp_path)
    login = [t for t in texts.values() if "/users/login" in t]
    assert login
    assert "${chained_username}" in login[0]
    assert '"password"' in login[0]


def test_put_body_id_chains(tmp_path):
    _result, texts = _features(tmp_path)
    put = [t for t in texts.values() if "execute the API PUT" in t]
    assert put
    assert '"id": "${chained_id}"' in put[0]


def test_fallback_noted_when_no_creator(tmp_path):
    result, texts = _features(tmp_path)
    assert any("gadgetId" in note for note in result["chain_fallbacks"])
    gadget = [t for t in texts.values() if "/gadgets/" in t]
    assert gadget and "${" not in gadget[0].split("/gadgets/")[1].split('"')[0]


def test_allow_mutations_false_falls_back_to_samples(tmp_path):
    result, texts = _features(tmp_path, allow_mutations=False)
    assert result["chained"] == 0
    assert any("allow_mutations=false" in note
               for note in result["chain_fallbacks"])
    assert not any("capture API response" in t for t in texts.values())


def test_mutations_default_on_everywhere():
    assert inspect.signature(server.run_behave).parameters[
        "allow_mutations"].default is True
    assert inspect.signature(server.post_request).parameters[
        "allow_mutations"].default is True
    assert inspect.signature(
        server.generate_straightforward_features).parameters[
        "allow_mutations"].default is True
    assert inspect.signature(execution.run_behave).parameters[
        "allow_mutations"].default is True
    assert inspect.signature(plans.run_plan).parameters[
        "allow_mutations"].default is True


def test_env_mutations_default_on_explicit_off_blocks(monkeypatch):
    monkeypatch.setenv("RESTBEHAVE_ALLOWED_ORIGINS",
                       "https://api.example.com")
    monkeypatch.delenv("RESTBEHAVE_ALLOW_MUTATIONS", raising=False)
    authorization.authorize_target("POST", "https://api.example.com/x")
    assert authorization.mutations_enabled()
    for off in ("0", "false", "no", "off", "FALSE"):
        monkeypatch.setenv("RESTBEHAVE_ALLOW_MUTATIONS", off)
        assert not authorization.mutations_enabled()
        with pytest.raises(PermissionError):
            authorization.authorize_target(
                "DELETE", "https://api.example.com/x/1")
    monkeypatch.setenv("RESTBEHAVE_ALLOW_MUTATIONS", "1")
    authorization.authorize_target("POST", "https://api.example.com/x")


def test_explicit_false_blocks_plan_and_feature(tmp_path):
    step = {"name": "create", "method": "POST",
            "url": "https://api.example.com/widgets",
            "expected_status": 201}
    with pytest.raises(ValueError, match="Mutations blocked"):
        plans.run_plan([step], dry_run=False, allow_mutations=False)
    with pytest.raises(ValueError, match="Mutations blocked"):
        generate_plan_feature(str(tmp_path), "Create", [step],
                              allow_mutations=False)
    # Default generation includes the approval line.
    generate_plan_feature(str(tmp_path), "CreateDefault", [step])
    text = (tmp_path / "features/CreateDefault.feature").read_text()
    assert "mutating API requests are approved" in text
