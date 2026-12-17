from restbehave.bdd import initialize_framework, create_scenario
import pytest

def test_scaffold(tmp_path):
    from restbehave.framework_layout import FILES
    assert set(initialize_framework(str(tmp_path))["created"]) == set(FILES) | {"features/steps/api_steps.py", "behave.ini", "requirements.txt"}
    assert not (tmp_path / ".env").exists()
    assert initialize_framework(str(tmp_path))["created"] == []

def test_scenario(tmp_path):
    initialize_framework(str(tmp_path))
    args = (str(tmp_path), "user.feature", "Users", "Read user", "GET",
            "https://example.com/users/1", 200, {"/id": 1})
    create_scenario(*args)
    assert 'should equal 1' in (tmp_path / "features/user.feature").read_text()
    with pytest.raises(FileExistsError):
        create_scenario(*args)


def test_requirements_manifest(tmp_path):
    from importlib.metadata import version
    from restbehave.plan_features import generate_plan_feature

    result = generate_plan_feature(str(tmp_path), "Read", [
        {"name": "read", "method": "GET", "url": "https://example.com", "expected_status": 200}
    ])
    manifest = tmp_path / "requirements.txt"
    assert "requirements.txt" in result["created"]
    assert f"restbehave-mcp=={version('restbehave-mcp')}" in manifest.read_text()
    assert "behave>=1.2.6,<2" in manifest.read_text()
    manifest.write_text("# customer dependencies\npytest\n")
    result = initialize_framework(str(tmp_path))
    assert result["requirements_preserved"]
    assert manifest.read_text() == "# customer dependencies\npytest\n"


def test_requirements_directory_rejected(tmp_path):
    from restbehave.framework_dependencies import ensure_requirements

    (tmp_path / "requirements.txt").mkdir()
    with pytest.raises(ValueError, match="must be a file"):
        ensure_requirements(tmp_path)


def test_dotenv_hook(tmp_path, monkeypatch):
    import runpy
    import os
    initialize_framework(str(tmp_path))
    (tmp_path / ".env").write_text("RESTBEHAVE_ALLOWED_ORIGINS=https://example.com\nAPI_TOKEN=fixture\n")
    monkeypatch.setenv("RESTBEHAVE_ALLOWED_ORIGINS", "https://approved.example")
    monkeypatch.setenv("API_TOKEN", "existing")
    monkeypatch.delenv("API_TOKEN")
    runpy.run_path(str(tmp_path / "features/environment.py"))["before_all"](None)
    assert os.environ["API_TOKEN"] == "fixture"
    assert os.environ["RESTBEHAVE_ALLOWED_ORIGINS"] == "https://approved.example"
