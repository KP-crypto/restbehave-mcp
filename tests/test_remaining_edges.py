import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
import pytest
from restbehave import validation, execution, installer, bdd, authorization, workspace, plans, reporting

@pytest.mark.parametrize("document,pointer", [({},None),({},"id"),({},"/~2"),([1],"/01"),(1,"/id")])
def test_pointer_invalid(document,pointer):
    with pytest.raises(ValueError):
        validation.json_pointer(document,pointer)

def test_pointer_root():
    assert validation.json_pointer({"id":1},"")=={"id":1}

@pytest.mark.parametrize("schema",[[],{"$schema":"https://unknown.test/schema"}])
def test_schema_invalid(schema):
    with pytest.raises(ValueError):
        validation.prepare_schema(schema)

def test_schema_explicit_dialect():
    assert validation.prepare_schema({"$schema":"https://json-schema.org/draft/2020-12/schema","type":"integer"}).is_valid(1)

@pytest.mark.parametrize("status,name", [("unknown","x"),("passed","")])
def test_invalid_outcome(status,name):
    with pytest.raises(ValueError):
        execution.collect_results([{"elements":[{"type":"scenario","status":status,"name":name}]}])

def test_invalid_document():
    with pytest.raises(ValueError):
        execution.collect_results({})

def test_execution_errors(tmp_path,monkeypatch):
    with pytest.raises(ValueError):
        execution.run_behave(tmp_path)
    (tmp_path/"features").mkdir()
    with pytest.raises(ValueError):
        execution.run_behave(tmp_path,timeout=0)
    def timeout(*args,**kwargs):
        raise subprocess.TimeoutExpired(args[0],1)
    monkeypatch.setattr(execution.subprocess,"run",timeout)
    assert execution.run_behave(tmp_path,tags="@smoke")["timed_out"]
    def invalid(command,**kwargs):
        Path(command[-2]).write_text("invalid json")
        return SimpleNamespace(returncode=1,stdout="",stderr="")
    monkeypatch.setattr(execution.subprocess,"run",invalid)
    result=execution.run_behave(tmp_path)
    assert not result["results_complete"] and not result["passed"]

def test_installer_cli(tmp_path,monkeypatch,capsys):
    monkeypatch.setattr(sys,"argv",["restbehave-install","--workspace",str(tmp_path)])
    installer.main()
    assert "Preview" in capsys.readouterr().out
    monkeypatch.setattr(sys,"argv",["restbehave-install","--workspace",str(tmp_path),"--apply"])
    installer.main()
    assert "Installed" in capsys.readouterr().out
    installer.main()
    assert "no changes" in capsys.readouterr().out
    (tmp_path/".vscode/mcp.json").write_text("invalid")
    with pytest.raises(SystemExit) as exc:
        installer.main()
    assert exc.value.code==1

def test_installer_paths(tmp_path):
    file=tmp_path/"file"
    file.touch()
    with pytest.raises(ValueError):
        installer.install(file)
    (tmp_path/".vscode").symlink_to(tmp_path)
    with pytest.raises(ValueError):
        installer.install(tmp_path)

@pytest.mark.parametrize("filename,method,feature",[("../bad.feature","GET","x"),("bad.txt","GET","x"),("x.feature","TRACE","x"),("x.feature","GET","bad\nname")])
def test_bdd_invalid(tmp_path,filename,method,feature):
    with pytest.raises(ValueError):
        bdd.create_scenario(tmp_path,filename,feature,"read",method,"https://example.test",200,{})

def test_empty_origin(monkeypatch):
    monkeypatch.setenv("RESTBEHAVE_ALLOWED_ORIGINS","")
    with pytest.raises(PermissionError):
        authorization.authorize_target("GET","https://example.test")

def test_symlink_features(tmp_path):
    (tmp_path/"real").mkdir()
    (tmp_path/"features").symlink_to(tmp_path/"real")
    with pytest.raises(ValueError):
        workspace.check_feature_tree(tmp_path)

def test_dataset_limits():
    steps=[{"name":str(i),"method":"GET","url":"https://example.test","expected_status":200} for i in range(11)]
    cases=[{"name":str(i),"variables":{}} for i in range(100)]
    with pytest.raises(ValueError,match="1000"):
        plans.run_dataset(steps,cases)
    steps[0]["method"]="POST"
    with pytest.raises(ValueError,match="Mutations blocked"):
        plans.run_dataset(steps,cases[:1],dry_run=False,allow_mutations=False)

def test_report_invalid_status():
    with pytest.raises(ValueError):
        reporting.summarize([{"name":"test","status":"unknown"}])
