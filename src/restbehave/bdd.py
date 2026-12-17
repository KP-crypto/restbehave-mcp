import json
from pathlib import Path
from .http import METHODS
from .workspace import workspace_path
from .framework_dependencies import ensure_requirements
from .framework_layout import ensure_layout

def initialize_framework(workspace: str):
    root = Path(workspace).resolve()
    files = {
        "features/steps/api_steps.py": """import json
from behave import given, when, then
from restbehave.http import request
from restbehave.validation import json_pointer, check

@given('the request URL is "{url}"')
def url_step(context, url):
    context.url = url

@when('I send a {method} request')
def request_step(context, method):
    context.response = request(method, context.url)

@then('the response status code should be {code:d}')
def status_step(context, code):
    assert context.response["status_code"] == code, context.response["status_code"]

@then('the JSON field "{pointer}" should equal {expected}')
def value_step(context, pointer, expected):
    assert context.response.get("body_format", "json") == "json", "Response body is not JSON"
    result = check(json_pointer(context.response["body"], pointer), json.loads(expected))
    assert result["passed"], "JSON field assertion failed"
""",
        "behave.ini": "[behave]\npaths = features\n"
    }
    created = ensure_layout(root)
    for name, content in files.items():
        path = workspace_path(root, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            with path.open("x", encoding="utf-8") as stream:
                stream.write(content)
            created.append(name)
    if ensure_requirements(root):
        created.append("requirements.txt")
    return {"workspace": str(root), "created": created, "requirements_preserved": "requirements.txt" not in created}

def create_scenario(workspace, filename, feature, scenario, method, url, status, assertions):
    if Path(filename).name != filename or not filename.endswith(".feature"):
        raise ValueError("Use a simple .feature filename")
    if method not in METHODS:
        raise ValueError("Unsupported method")
    for value in [feature, scenario, url, *assertions]:
        if any(c in value for c in ("\r", "\n", '"')):
            raise ValueError("Names, URLs and pointers must not contain quotes or line breaks")
    root = Path(workspace).resolve()
    folder = workspace_path(root, "features")
    folder.mkdir(parents=True, exist_ok=True)
    path = workspace_path(root, "features/" + filename)
    lines = [f"Feature: {feature}", "", f"  Scenario: {scenario}",
             f'    Given the request URL is "{url}"',
             f"    When I send a {method} request",
             f"    Then the response status code should be {status}"]
    for pointer, expected in assertions.items():
        lines.append(f'    And the JSON field "{pointer}" should equal {json.dumps(expected, ensure_ascii=True)}')
    with path.open("x", encoding="utf-8") as stream:
        stream.write("\n".join(lines) + "\n")
    return {"feature_file": str(path)}
