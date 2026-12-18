import json
from unittest.mock import Mock
import pytest
from restbehave import openapi, planning, plan_features as pf, server

URL = "https://example.test/customer"
def step(**kw):
    return {"name":"read","method":"GET","url":URL,"expected_status":200,**kw}

def spec():
    schema = {"type":"object","required":["a/b"],"properties":{
        "a/b":{"type":"integer","minimum":1,"maximum":2,"enum":[1,2]},
        "array":{"type":"array","minItems":0,"items":{"type":"string","maxLength":4}},
        "readonly":{"readOnly":True},"bad":False,
        "composed":{"oneOf":[],"properties":[]},
        "baditems":{"items":False}}}
    return json.dumps({"openapi":"3.0.3","security":[{"key":[]}],
        "paths":{"/customer":{"parameters":[{"name":"q","in":"query","schema":{"type":"number","minimum":1.5}}],
        "get":{"responses":{"200":{"content":{"application/json":{"schema":{"$ref":"#/components/schemas/Customer"}}}},"400":{},"default":{}}},
        "post":{"requestBody":{"required":True,"content":{"application/json":{"schema":schema},"text/xml":{}}},"responses":{}},
        "trace":{"responses":{}}}, "bad":{}, "/broken":{"$ref":"https://other.test"}, "/invalid":{"get":False}},
        "components":{"schemas":{"Customer":{"type":"object"}},"securitySchemes":{"key":{"type":"apiKey"}}}})

@pytest.mark.parametrize("value",[None,"x"*20000001,"[]","openapi: 2.0","openapi: '3.0.0'","a: &x 1\nb: *x"])
def test_parse_invalid(value):
    with pytest.raises(ValueError):
        openapi.parse_document(value)

@pytest.mark.parametrize("value",[{"$ref":"https://x"},{"$ref":1}])
def test_reference_invalid(value):
    with pytest.raises(ValueError):
        openapi.resolve_local({"a":{"$ref":"#/a"}},value)

def test_reference_resolution():
    assert openapi.resolve_local({"a":{"type":"integer"}},[{"$ref":"#/a"},2]) == [{"type":"integer"},2]
    # Recursive occurrences truncate to a permissive placeholder
    # (siblings preserved) instead of failing the whole path.
    assert openapi.resolve_local({"a":{"$ref":"#/a"}},{"$ref":"#/a"}) == {}
    assert openapi.resolve_local(
        {"a":{"$ref":"#/a"}},{"$ref":"#/a","title":"T"}) == {"title":"T"}
    # Beyond the depth limit scalars survive, nested mappings drop.
    assert openapi.resolve_local({},1,depth=61) == 1
    assert openapi.resolve_local(
        {},{"type":"string","properties":{"x":{"type":"string"}}},
        depth=61) == {"type":"string"}

def test_inventory_catalog():
    result = openapi.inspect_document(spec(), detail="full")
    assert [o["method"] for o in result["operations"]] == ["GET","POST","TRACE"]
    assert result["operations"][0]["responses"]["200"]["content"]["application/json"]["schema"] == {"type":"object"}
    assert any("unresolved" in x for x in result["issues"])
    assert any("TRACE" in x for x in result["issues"])
    catalog = planning.plan_document(spec())
    assert not catalog["executable"]
    rows = catalog["scenarios"]
    assert {r["category"] for r in rows} >= {"positive","status","schema","auth","required","optional","type","enum","boundary"}
    assert all(r["expected_status"] is None for r in rows if r["category"]=="boundary")
    assert any(r["name"]=="$/a~1b" for r in rows)
    assert not any("readonly" in r["name"] for r in rows)
    assert any("composed" in x for x in catalog["issues"])

def test_swagger():
    doc = json.dumps({"swagger":"2.0","host":"example.test","basePath":"/v1","schemes":["https"],
        "consumes":["application/xml"],"produces":["application/json"],"paths":{"/x":{"post":{
        "parameters":[{"in":"formData","name":"file"},{"in":"body","name":"payload","schema":{"type":"object"}}],
        "responses":{"201":{"schema":{"type":"object"}}}}}}})
    inventory = openapi.inspect_document(doc)
    assert inventory["swagger_host"]=="example.test"
    assert inventory["operations"][0]["form_data_parameters"] == ["file"]
    assert any(r["category"]=="schema" and r["expected_status"]==201 for r in planning.plan_document(doc)["scenarios"])

@pytest.mark.parametrize("schema,key,expected",[
    ({"minLength":0},"minLength",[{"length":0},{"length":1}]),
    ({"minItems":-1},"minItems",[]),({"maxLength":"x"},"maxLength",[]),
    ({"minimum":True},"minimum",[]),({"minimum":"x"},"minimum",[]),
    ({"minimum":float("inf")},"minimum",[]),
    ({"type":"integer","minimum":1.5},"minimum",[1,2]),
    ({"type":"integer","minimum":2},"minimum",[1,2,3]),
    ({"minimum":1},"minimum",[])])
def test_boundaries(schema,key,expected):
    assert planning._boundary_candidates(schema,key)==expected

def test_number_boundary():
    values=planning._boundary_candidates({"type":"number","minimum":1.5},"minimum")
    assert values[0]<1.5==values[1]<values[2]

def test_walk_invalid():
    issues=[]
    assert list(planning._walk_schema(False,"body","$",False,issues,"GET"))==[]
    assert list(planning._walk_schema({},"body","$",False,issues,"GET",depth=41))==[]
    assert len(issues)==2

@pytest.mark.parametrize("name,steps,kwargs",[
    ("../bad",[step()],{}),("Valid",[step()],{"variables":[]}),
    ("Valid",[step()],{"cases":[]}),("Valid",[],{"cases":[{"name":"x","variables":{},"statuses":[]}]}),
    ("Valid",[step()],{"cases":[{}]}),
    ("Valid",[step()],{"cases":[{"name":"bad name","variables":{},"statuses":[200]}]}),
    ("Valid",[step()],{"cases":[{"name":"x","variables":[],"statuses":[200]}]}),
    ("Valid",[step()],{"allow_mutations":1}),("Valid",[step(method="POST")],{"allow_mutations":False}),
    ("Valid",[step(headers={"X":"x"})],{}),
    ("Valid",[step(body="<x>")],{"cases":[{"name":"x","variables":{},"statuses":[200]}]}),
    ("Valid",[step()],{"cases":[{"name":"x","variables":{"a":"<x>"},"statuses":[200]}]})])
def test_feature_invalid(tmp_path,name,steps,kwargs):
    with pytest.raises(ValueError):
        pf.generate_plan_feature(tmp_path,name,steps,**kwargs)
    assert not list(tmp_path.iterdir())

def test_feature_generation(tmp_path):
    steps=[step(method="POST",body={"x":1},params={"q":1},timeout=5,auth_type="bearer",secret_env="SECRET",assertions={"/id":1},extract={"id":"/id"},response_schema={"type":"object"})]
    result=pf.generate_plan_feature(tmp_path,"Create",steps,allow_mutations=True,trace={"id":"SC-1"})
    from restbehave.framework_layout import FILES
    assert set(result["created"]) == set(FILES) | {"features/Create.feature", "features/steps/detailed_api_steps.py", "requirements.txt"}
    text=(tmp_path/"features/Create.feature").read_text()
    for phrase in ["Specification trace","mutating API requests are approved","When I execute the API POST request","API response schema","capture API response value","SECRET"]:
        assert phrase in text
    assert not (tmp_path/"features/plans").exists()
    assert len(pf.generate_plan_feature(tmp_path,"Read",[step()])["created"])==1
    with pytest.raises(FileExistsError):
        pf.generate_plan_feature(tmp_path,"Read",[step()])
    pf.generate_plan_feature(tmp_path,"Outline",[step()],cases=[{"name":"ok","variables":{"x":"a|b"},"statuses":[200]}])
    assert "Scenario Outline" in (tmp_path/"features/Outline.feature").read_text()

def test_catalog_feature(tmp_path):
    rows=planning.plan_document(spec())["scenarios"]
    schema=next(r for r in rows if r["category"]=="schema")
    for sid,steps in [("missing",[step()]),(schema["id"],[]),(schema["id"],[step(method="POST")]),(schema["id"],[step(expected_status=400)]),(schema["id"],[step()])]:
        with pytest.raises(ValueError):
            pf.generate_catalog_feature(tmp_path,spec(),sid,"Catalog",steps)
    pf.generate_catalog_feature(tmp_path,spec(),schema["id"],"Catalog",[step(response_schema={"type":"object"})])
    assert "spec_sha256" in (tmp_path/"features/Catalog.feature").read_text()

def test_server_tools(tmp_path,monkeypatch):
    monkeypatch.setenv("RESTBEHAVE_WORKSPACE",str(tmp_path))
    monkeypatch.setenv("RESTBEHAVE_ALLOWED_ORIGINS","https://example.test")
    monkeypatch.setenv("RESTBEHAVE_ALLOW_MUTATIONS","1")
    for fn,method in [(server.get_request,"GET"),(server.post_request,"POST"),(server.put_request,"PUT"),(server.patch_request,"PATCH"),(server.delete_request,"DELETE")]:
        assert fn(URL)["method"]==method
    with pytest.raises(ValueError):
        server.post_request(URL,dry_run=False,allow_mutations=False)
    mock=Mock(return_value={"status_code":200,"headers":{},"body":{"token":"secret"},"elapsed_ms":1})
    monkeypatch.setattr(server,"request",mock)
    assert server.send_request("GET",URL,dry_run=False)["body"]["token"]=="[REDACTED]"
    mock.side_effect=RuntimeError("secret")
    assert server.get_request(URL,dry_run=False)=={"error_type":"RuntimeError","dry_run":False}
    assert server.validate_status_code(200,200)["passed"]
    assert server.validate_json_value({"id":1},"/id",1)["passed"]
    assert server.extract_response_value({"id":1},"/id")==1
    assert server.validate_json_schema(1,{"type":"integer"})["passed"]
    server.initialize_framework(str(tmp_path))
    server.create_scenario(str(tmp_path),"read.feature","Read","Read customer","get",URL,200,{"/id":1})
    execute=Mock(return_value={"passed":True})
    monkeypatch.setattr(server,"execute_behave",execute)
    assert server.run_behave(str(tmp_path))["passed"]
    execute.assert_called_once_with(str(tmp_path),None,True,120,True)
    assert json.loads(server.generate_report([{"name":"read","status":"passed"}]))["passed"]==1
    assert server.run_api_plan([step()])["planned_steps"]==1
    assert server.run_api_dataset([step()],[{"name":"x","variables":{}}])["planned_cases"]==1
    assert server.inspect_api_document(spec())["operations"]
    assert server.plan_api_document(spec())["scenarios"]
    server.create_plan_feature(str(tmp_path),"Reviewed",[step()])
    sid=next(r["id"] for r in planning.plan_document(spec())["scenarios"] if r["category"]=="positive")
    server.create_catalog_feature(str(tmp_path),spec(),sid,"Catalog",[step()])
    run=Mock()
    monkeypatch.setattr(server.mcp,"run",run)
    server.main()
    run.assert_called_once_with(transport="stdio")

def test_ref_siblings_merge_like_petstore():
    """Swagger Petstore puts an xml hint next to $ref; paths must resolve."""
    from restbehave.openapi import inspect_document
    document = {
        "swagger": "2.0",
        "info": {"title": "t", "version": "1"},
        "paths": {"/pet": {"get": {
            "operationId": "listPets",
            "produces": ["application/json"],
            "responses": {"200": {"description": "ok",
                                  "schema": {"$ref": "#/definitions/Pet"}}},
        }}},
        "definitions": {
            "Tag": {"type": "object", "properties": {"name": {"type": "string"}}},
            "Pet": {"type": "object", "properties": {
                "tags": {"type": "array", "items": {
                    "xml": {"name": "tag"}, "$ref": "#/definitions/Tag"}},
            }},
        },
    }
    import json as _json
    result = inspect_document(_json.dumps(document))
    assert [op["operation_id"] for op in result["operations"]] == ["listPets"]
    assert not any("unresolved" in issue for issue in result["issues"])
