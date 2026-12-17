from unittest.mock import patch
import subprocess
import pytest
from restbehave.execution import run_behave
from restbehave.bdd import initialize_framework, create_scenario

def test_missing_features(tmp_path):
    with pytest.raises(ValueError):
        run_behave(str(tmp_path))

def test_dry_run(tmp_path):
    initialize_framework(str(tmp_path))
    create_scenario(str(tmp_path), "demo.feature", "Demo", "Read", "GET",
                    "https://example.com", 200, {"/id": 1})
    result = run_behave(str(tmp_path), dry_run=True)
    assert result["passed"], result
    assert "undefined" not in result["stdout"].lower() or "0 undefined" in result["stdout"].lower()

def test_timeout(tmp_path):
    (tmp_path / "features").mkdir()
    with patch("restbehave.execution.subprocess.run", side_effect=subprocess.TimeoutExpired("behave", 1)):
        assert run_behave(str(tmp_path), timeout=1)["timed_out"]


def test_collect_results():
    from restbehave.execution import collect_results
    from restbehave.reporting import summarize

    rows = collect_results([{"elements": [
        {"type": "background", "name": "Setup"},
        {"type": "scenario", "name": "Read", "status": "passed",
         "steps": [{"output": "sensitive"}]},
        {"type": "scenario", "name": "Write", "status": "hook_error"},
        {"type": "scenario", "name": "Skip", "status": "skipped"},
    ]}])
    assert summarize(rows) == {
        "total": 3, "passed": 1, "failed": 1, "skipped": 1,
        "results": [{"name": "Read", "status": "passed"},
                    {"name": "Write", "status": "failed"},
                    {"name": "Skip", "status": "skipped"}],
    }


def test_unknown_status():
    from restbehave.execution import collect_results

    with pytest.raises(ValueError):
        collect_results([{"elements": [
            {"type": "scenario", "name": "Read", "status": "unknown"},
        ]}])


def test_real_execution_results(tmp_path):
    features = tmp_path / "features"
    steps = features / "steps"
    steps.mkdir(parents=True)
    (features / "demo.feature").write_text(
        "Feature: Demo\n  Scenario: Local\n    Given a local step\n",
        encoding="utf-8",
    )
    (steps / "local.py").write_text(
        'from behave import given\n@given("a local step")\ndef step(context):\n    pass\n',
        encoding="utf-8",
    )
    result = run_behave(str(tmp_path))
    assert result["passed"], result
    assert result["results_complete"], result
    assert result["results"] == [{"name": "Local", "status": "passed"}]
    dry = run_behave(str(tmp_path), dry_run=True)
    assert dry["results"] == []
    assert not dry["results_complete"]
