import pytest
from unittest.mock import MagicMock
from datetime import timedelta
from restbehave import authorization, http, media, plans, redaction, workspace, installer

URL = "https://example.test/customer"

@pytest.fixture(autouse=True)
def policy(monkeypatch):
    monkeypatch.setenv("RESTBEHAVE_ALLOWED_ORIGINS", " https://example.test, http://localhost:8080 ")
    monkeypatch.delenv("RESTBEHAVE_ALLOW_MUTATIONS", raising=False)

@pytest.mark.parametrize("url", [None, "https://bad host", "https://x\\a", "ftp://x", "https://", "https://u:p@x", "https://x/#f", "https://%78", "https://x:0", "https://x:99999"])
def test_bad_origin(url):
    with pytest.raises(ValueError):
        authorization.origin(url)

def test_policy(monkeypatch):
    assert authorization.origin(URL) == ("https", "example.test", 443)
    assert authorization.origin("http://EXAMPLE.test") == ("http", "example.test", 80)
    authorization.authorize_target("get", URL)
    with pytest.raises(PermissionError):
        authorization.authorize_target("GET", "https://other.test")
    authorization.authorize_target("POST", URL)  # default on
    for off in ("0", "false", "no", "off"):
        monkeypatch.setenv("RESTBEHAVE_ALLOW_MUTATIONS", off)
        with pytest.raises(PermissionError):
            authorization.authorize_target("POST", URL)
    monkeypatch.setenv("RESTBEHAVE_ALLOW_MUTATIONS", "1")
    authorization.authorize_target("POST", URL)
    monkeypatch.setenv("RESTBEHAVE_ALLOWED_ORIGINS", URL)
    with pytest.raises(ValueError):
        authorization.authorize_target("GET", URL)

@pytest.mark.parametrize("value,expected", [(None,False),("application/json; charset=utf-8",True),("Application/problem+JSON",True),("application/*+json",False),("application/+json",False),("text/json",False)])
def test_media(value, expected):
    assert media.is_json_media_type(value) is expected

@pytest.mark.parametrize("kwargs", [
    {"headers":[]}, {"headers":{"X":1}}, {"headers":{"X":"a","x":"b"}},
    {"headers":{"Content-Type":"text/xml"},"body":{}}, {"body":float("nan")},
    {"auth_type":"unknown"}, {"auth_type":"bearer"}, {"auth_type":"basic","secret_env":"S"},
    {"auth_type":"custom","secret_env":"S","auth_header":""},
    {"auth_type":"api_key","secret_env":"S","auth_header":"Host"},
    {"auth_type":"bearer","secret_env":"S","headers":{"authorization":"x"}}
])
def test_payload_rejection(kwargs):
    with pytest.raises(ValueError):
        http.validate_request_payload(**kwargs)

@pytest.mark.parametrize("method,timeout", [("TRACE",30),("GET",0),("GET",121)])
def test_target_rejection(method, timeout):
    with pytest.raises(ValueError):
        http.validate_request_target(method, URL, timeout)

@pytest.mark.parametrize("auth", ["none","basic","bearer","api_key","custom"])
@pytest.mark.parametrize("data,ctype,fmt,body", [(b'{"id":1}',"application/json","json",{"id":1}),(b"","application/json","empty",None),(b"<x/>","text/xml","xml",{"x":""}),(b"{","application/json","invalid_json",None),(b"NaN","application/json","invalid_json",None)])
def test_http_response(monkeypatch, auth, data, ctype, fmt, body):
    session = MagicMock()
    response = session.request.return_value.__enter__.return_value
    response.iter_content.return_value = [data]
    response.elapsed = timedelta(milliseconds=12)
    response.headers = {"Content-Type":ctype,"Set-Cookie":"secret","X-Test":"yes"}
    response.status_code = 200
    monkeypatch.setattr(http.requests, "Session", lambda:session)
    monkeypatch.setenv("S","secret")
    monkeypatch.setenv("U","user")
    result = http.request("get", URL, auth_type=auth, secret_env="S", username_env="U", auth_header="X-Key")
    expected = {"status_code":200,"headers":{"Content-Type":ctype,"X-Test":"yes"},"body":body,"body_format":fmt,"elapsed_ms":12}
    if fmt == "xml":
        expected["body_text"] = data.decode()
    assert result == expected
    args = session.request.call_args.kwargs
    assert args["allow_redirects"] is False and args["stream"] is True
    assert session.trust_env is False
    if auth == "basic":
        assert args["auth"] == ("user","secret")
    elif auth == "bearer":
        assert args["headers"]["Authorization"] == "Bearer secret"
    elif auth in ("api_key","custom"):
        assert args["headers"]["X-Key"] == "secret"
    session.cookies.clear.assert_called_once()
    session.close.assert_called_once()

def test_response_limit(monkeypatch):
    session = MagicMock()
    session.request.return_value.__enter__.return_value.iter_content.return_value = [b"x"*2000001]
    monkeypatch.setattr(http.requests,"Session",lambda:session)
    with pytest.raises(ValueError,match="2 MB"):
        http.request("GET",URL)
    session.close.assert_called_once()

def test_redaction():
    response = {"status_code":200,"elapsed_ms":1,"headers":{"Cookie":"x"},"body":[{"password":"x","id":1}]}
    result = redaction.redact_response(response)
    assert result["headers"] == {"Cookie":"[REDACTED]"}
    assert result["body"] == [{"password":"[REDACTED]","id":1}]
    response["body"] = "secret"
    assert redaction.redact_response(response)["body"] == "[UNSTRUCTURED BODY OMITTED]"

def test_workspace(tmp_path,monkeypatch):
    monkeypatch.delenv("RESTBEHAVE_WORKSPACE",raising=False)
    with pytest.raises(ValueError):
        workspace.approved_workspace(str(tmp_path))
    monkeypatch.setenv("RESTBEHAVE_WORKSPACE",str(tmp_path))
    assert workspace.approved_workspace(str(tmp_path)) == tmp_path
    child = tmp_path/"features"
    child.mkdir()
    with pytest.raises(ValueError):
        workspace.approved_workspace(str(child))
    with pytest.raises(ValueError):
        workspace.workspace_path(tmp_path,"../outside")
    workspace.check_feature_tree(tmp_path)
    (child/"link").symlink_to(child)
    with pytest.raises(ValueError):
        workspace.check_feature_tree(tmp_path)

def test_installer(tmp_path):
    assert len(installer.install(tmp_path)) == 3
    assert not list(tmp_path.iterdir())
    assert len(installer.install(tmp_path,apply=True)) == 3
    assert installer.install(tmp_path,apply=True) == []
    config = tmp_path/".vscode/mcp.json"
    config.write_text('{"servers":{"other":{}}}')
    assert len(installer.install(tmp_path,apply=True)) == 1
    assert config.with_name("mcp.json.restbehave.bak").exists()
    config.write_text("[]")
    with pytest.raises(ValueError):
        installer.install(tmp_path)
    config.write_text('{"servers":[]}')
    with pytest.raises(ValueError):
        installer.install(tmp_path)

def step(**kwargs):
    return {"name":"read","method":"GET","url":URL,"expected_status":200,**kwargs}

@pytest.mark.parametrize("steps,variables", [([],None),([{}],None),([step()],[]),([step(),step()],None),([step(method="TRACE")],None),([step(expected_status=True)],None),([step(assertions=[])],None),([step(extract={"bad-name":"/id"})],None),([step(url="https://example.test/${missing}")],None),([step(timeout=0)],None),([step(params=[])],None),([step(extra=True)],None)])
def test_plan_invalid(steps,variables):
    with pytest.raises(ValueError):
        plans.run_plan(steps,variables)

def test_substitution():
    assert plans.substitute({"a":["${x}","id-${x}",True]}, {"x":7}) == {"a":[7,"id-7",True]}
    with pytest.raises(ValueError):
        plans.substitute("id-${x}",{"x":[]})

def test_plan_execution(monkeypatch):
    client = MagicMock()
    monkeypatch.setattr(plans,"APIClient",lambda:client)
    request = client.__enter__.return_value.request
    steps = [step(extract={"id":"/id"},response_schema={"type":"object"}),
             step(name="next",url="https://example.test/${id}",assertions={"/id":"${id}"})]
    assert plans.run_plan(steps)["planned_steps"] == 2
    request.return_value = {"status_code":200,"body":{"id":7}}
    assert plans.run_plan(steps,dry_run=False)["passed"]
    assert request.call_args.kwargs["url"].endswith("/7")
    request.return_value = {"status_code":500,"body":{}}
    assert [r["status"] for r in plans.run_plan(steps,dry_run=False)["results"]] == ["failed","skipped"]
    request.return_value = {"status_code":200,"body_format":"empty","body":None}
    assert plans.run_plan(steps,dry_run=False)["results"][0]["error_type"] == "ResponseBodyNotStructured"
    request.side_effect = RuntimeError("secret")
    assert plans.run_plan(steps,dry_run=False)["results"][0]["error_type"] == "RuntimeError"
    with pytest.raises(ValueError):
        plans.run_plan([step(method="POST")],dry_run=False,allow_mutations=False)

@pytest.mark.parametrize("cases", [[],[{}],[{"name":"","variables":{}}],[{"name":"a","variables":[]}],[{"name":"a","variables":{"bad-key":1}}],[{"name":"a","variables":{}},{"name":"a","variables":{}}]])
def test_dataset_invalid(cases):
    with pytest.raises(ValueError):
        plans.run_dataset([step()],cases)

def test_dataset(monkeypatch):
    client = MagicMock()
    monkeypatch.setattr(plans,"APIClient",lambda:client)
    client.__enter__.return_value.request.return_value = {"status_code":200,"body":{"id":7}}
    cases = [{"name":"good","variables":{"id":7}},{"name":"bad","variables":{"id":8}}]
    steps = [step(assertions={"/id":"${id}"})]
    assert plans.run_dataset(steps,cases)["planned_steps"] == 2
    result = plans.run_dataset(steps,cases,dry_run=False)
    assert not result["passed"]
    assert result["results"] == [{"name":"good / read","status":"passed"},{"name":"bad / read","status":"failed"}]
