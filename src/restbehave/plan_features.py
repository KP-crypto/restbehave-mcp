"""Generate executable Behave scenarios from explicitly reviewed API plans.

Catalog features can be generated one at a time or as a batch against a
precomputed catalog; the batch path validates the layout/requirements
once instead of re-planning the whole document per scenario.
"""
import hashlib
import json
import re
from pathlib import Path

from .openapi import _inspect, load_document, parse_document, sanitise
from .planning import _plan

from .plans import run_plan
from .authorization import SAFE_METHODS
from .workspace import workspace_path
from .framework_dependencies import ensure_requirements
from .framework_layout import ensure_layout

STEP_SOURCE = "import json\nfrom behave import given, when, then\nfrom restbehave.http import APIClient\nfrom restbehave.plans import substitute\nfrom restbehave.authorization import SAFE_METHODS\nfrom restbehave.validation import json_pointer, check, prepare_schema\n\n@given('API variables are {value}')\ndef variables(context, value):\n    context.api_variables = json.loads(value)\n    context.api_mutations = False\n\n@given('mutating API requests are approved')\ndef approve(context):\n    context.api_mutations = True\n\n@given('the API request URL is {value}')\ndef url(context, value):\n    context.api_request = {\"url\": json.loads(value)}\n\n@given('the API option {field} is {value}')\ndef request_field(context, field, value):\n    if field not in {\"params\", \"body\", \"body_type\", \"form_fields\", \"files\", \"timeout\", \"auth_type\", \"username_env\", \"secret_env\", \"auth_header\"}:\n        raise ValueError(\"Unsupported request field\")\n    context.api_request[field] = json.loads(value)\n\n@when('I execute the API {method} request')\ndef execute(context, method):\n    if method not in SAFE_METHODS and not context.api_mutations:\n        raise ValueError(\"Mutation approval required\")\n    args = {key: substitute(value, context.api_variables) if key not in {\"auth_type\", \"username_env\", \"secret_env\", \"auth_header\"} else value\n            for key, value in context.api_request.items()}\n    if not hasattr(context, \"api_client\"):\n        context.api_client = APIClient()\n        context.add_cleanup(context.api_client.__exit__, None, None, None)\n    context.api_response = context.api_client.request(method=method, **args)\n\n@then('the API response status should be {status:d}')\ndef status(context, status):\n    assert context.api_response[\"status_code\"] == status, \"Unexpected HTTP status\"\n\n@then('the API JSON assertion is {value}')\ndef assertion(context, value):\n    pointer, expected = json.loads(value)\n    assert context.api_response.get(\"body_format\", \"json\") in {\"json\", \"xml\"}\n    assert check(json_pointer(context.api_response[\"body\"], pointer), substitute(expected, context.api_variables))[\"passed\"], \"JSON assertion failed\"\n\n@then('the API response schema is {value}')\ndef schema(context, value):\n    assert context.api_response.get(\"body_format\", \"json\") == \"json\"\n    assert prepare_schema(json.loads(value)).is_valid(context.api_response[\"body\"]), \"Schema validation failed\"\n\n@then('I capture API response value {value}')\ndef capture(context, value):\n    name, pointer = json.loads(value)\n    assert context.api_response.get(\"body_format\", \"json\") in {\"json\", \"xml\"}\n    context.api_variables[name] = json_pointer(context.api_response[\"body\"], pointer)\n"

def _feature_files(name, steps, variables=None, allow_mutations=False,
                   trace=None, cases=None, schema_cache=None):
    """Validate one plan and return {relative path: file text}."""
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", name):
        raise ValueError("Use a simple ASCII plan identifier")
    if variables is not None and not isinstance(variables, dict):
        raise ValueError("Variables must be a mapping")
    if cases is None:
        run_plan(steps, variables, dry_run=True, schema_cache=schema_cache)
    else:
        if variables is not None or not isinstance(cases, list) or not 1 <= len(cases) <= 100:
            raise ValueError("Provide 1 to 100 outline cases instead of variables")
        if not isinstance(steps, list) or not steps or len(steps) * len(cases) > 1000:
            raise ValueError("Invalid outline size")
        names = set()
        for case in cases:
            if not isinstance(case, dict) or set(case) != {"name", "variables", "statuses"}:
                raise ValueError("Outline cases require name, variables and statuses")
            if not isinstance(case["name"], str) or not re.fullmatch(r"[A-Za-z0-9_]{1,80}", case["name"]) or case["name"] in names:
                raise ValueError("Unique simple case names required")
            names.add(case["name"])
            if not isinstance(case["variables"], dict) or not isinstance(case["statuses"], list) or len(case["statuses"]) != len(steps):
                raise ValueError("Provide variables and one status per step")
            run_plan([{**step, "expected_status": status} for step, status in zip(steps, case["statuses"])], case["variables"], dry_run=True, schema_cache=schema_cache)
    if type(allow_mutations) is not bool:
        raise ValueError("Mutation approval must be boolean")
    if any(step["method"] not in SAFE_METHODS for step in steps) and not allow_mutations:
        raise ValueError("Generated mutating plans require explicit approval")
    if any(step.get("headers") for step in steps):
        raise ValueError("Use environment-backed authentication; literal headers are not persisted")
    def encode(value):
        text = json.dumps(value, ensure_ascii=True, allow_nan=False)
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:  # lone surrogates from a spec fixture
            text = json.dumps(sanitise(value), ensure_ascii=True,
                              allow_nan=False)
        return text
    lines = [f"Feature: Reviewed API scenario {name}", "", f"  Scenario: Execute {name}"]
    if trace:
        lines.insert(0, "# Specification trace: " + encode(trace))
    if cases is None:
        lines.append("    Given API variables are " + encode(variables or {}))
    else:
        lines[-1] = f"  Scenario Outline: Execute {name} <case>"
        lines.append("    Given API variables are <variables>")
    if allow_mutations:
        lines.append("    And mutating API requests are approved")
    for index, step in enumerate(steps):
        lines.append("    Given the API request URL is " + encode(step["url"]))
        for field in ("params", "body", "body_type", "form_fields", "files", "timeout", "auth_type", "username_env", "secret_env", "auth_header"):
            if field in step:
                lines.append(f"    And the API option {field} is " + encode(step[field]))
        lines.append(f'    When I execute the API {step["method"]} request')
        status = step["expected_status"] if cases is None else f"<status_{index}>"
        lines.append(f"    Then the API response status should be {status}")
        for pointer, expected in step.get("assertions", {}).items():
            lines.append("    And the API JSON assertion is " + encode([pointer, expected]))
        if "response_schema" in step:
            lines.append("    And the API response schema is " + encode(step["response_schema"]))
        for key, pointer in step.get("extract", {}).items():
            lines.append("    And I capture API response value " + encode([key, pointer]))
    if cases is not None:
        # Reject ambiguous outline substitution in static steps and example data.
        if any("<" in encode(step) or ">" in encode(step) for step in steps):
            raise ValueError("Angle brackets are not supported in outline templates")
        def cell(value):
            if "<" in value or ">" in value:
                raise ValueError("Angle brackets are not supported in outline cells")
            return value.replace(chr(92), chr(92) * 2).replace("|", chr(92) + "|")
        columns = ["case", "variables"] + [f"status_{i}" for i in range(len(steps))]
        lines.extend(["", "    Examples:", "      | " + " | ".join(columns) + " |"])
        for case in cases:
            values = [case["name"], encode(case["variables"])] + [str(x) for x in case["statuses"]]
            lines.append("      | " + " | ".join(cell(x) for x in values) + " |")
    return {
        "features/" + name + ".feature": "\n".join(lines) + "\n",
        "features/steps/detailed_api_steps.py": STEP_SOURCE,
    }


def _write_files(root, files):
    """Write generated files once, scaffolding layout/requirements once.

    Existence of every target is checked before anything is written, so
    a conflict leaves the workspace untouched.
    """
    pending = []
    for relative, content in files.items():
        path = workspace_path(root, relative)
        if path.exists():
            if relative.endswith("/detailed_api_steps.py") \
                    and path.read_text(encoding="utf-8") == content:
                continue
            raise FileExistsError("Existing generated file would be overwritten")
        pending.append((relative, path, content))
    created = ensure_layout(root)
    for relative, path, content in pending:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8") as stream:
            stream.write(content)
        created.append(relative)
    if ensure_requirements(root):
        created.append("requirements.txt")
    return created


def generate_plan_feature(workspace, name, steps, variables=None,
                          allow_mutations=False, trace=None, cases=None):
    """Generate standalone detailed Gherkin from explicitly reviewed inputs."""
    files = _feature_files(name, steps, variables, allow_mutations,
                           trace, cases)
    created = _write_files(Path(workspace).resolve(), files)
    return {"created": created, "plan": name, "planned_steps": len(steps),
            "requirements_preserved": "requirements.txt" not in created}


def _catalog_and_hash(content, document_url, document_path, catalog,
                      spec_hash):
    """Resolve a precomputed catalog/hash or build them from one source."""
    if catalog is not None:
        if spec_hash is None:
            if content is None:
                raise ValueError(
                    "spec_hash is required with a precomputed catalog")
            spec_hash = hashlib.sha256(
                content.encode("utf-8", "surrogatepass")).hexdigest()
        return catalog, spec_hash
    text, base = load_document(content, document_url, document_path)
    catalog = _plan(_inspect(parse_document(text), base))
    return catalog, hashlib.sha256(
        text.encode("utf-8", "surrogatepass")).hexdigest()


def _check_catalog_step(scenario, steps):
    if scenario is None:
        raise ValueError("Unknown scenario identifier")
    if not isinstance(steps, list) or not steps \
            or not isinstance(steps[-1], dict):
        raise ValueError("Provide a reviewed fixture with a final target step")
    target = steps[-1]
    if target.get("method") != scenario["source"]["method"]:
        raise ValueError("Final fixture method must match the catalog operation")
    expected = scenario["expected_status"]
    if expected is not None and target.get("expected_status") != expected:
        raise ValueError("Fixture status conflicts with the documented status")
    if scenario["category"] == "schema" and "response_schema" not in target:
        raise ValueError("Schema scenarios require an explicit response schema")


def _trace(scenario, scenario_id, spec_hash):
    return {"scenario_id": scenario_id, "source": scenario["source"],
            "category": scenario["category"], "spec_sha256": spec_hash}


def generate_catalog_feature(workspace, content=None, scenario_id=None,
                             name=None, steps=None, variables=None,
                             allow_mutations=False, document_url=None,
                             document_path=None, catalog=None,
                             spec_hash=None):
    """Bind a reviewed fixture to one deterministic specification scenario.

    The document comes from exactly one of content / document_url /
    document_path, unless a precomputed ``catalog`` (with ``spec_hash``)
    is supplied, in which case no document is parsed at all.
    """
    catalog, spec_hash = _catalog_and_hash(
        content, document_url, document_path, catalog, spec_hash)
    scenario = next((item for item in catalog["scenarios"]
                     if item["id"] == scenario_id), None)
    _check_catalog_step(scenario, steps)
    return generate_plan_feature(
        workspace, name, steps, variables, allow_mutations,
        trace=_trace(scenario, scenario_id, spec_hash))


def generate_catalog_features(workspace, items, catalog, spec_hash,
                              allow_mutations=False):
    """Generate many catalog features against a precomputed catalog.

    ``items`` is a list of {"scenario_id", "name", "steps"} mappings.
    The document is never re-parsed or re-planned per row, and the
    layout/requirements scaffold is validated and written once.
    Per-row failures are collected in ``invalid``; the rest still run.
    """
    root = Path(workspace).resolve()
    index = {item["id"]: item for item in catalog["scenarios"]}
    schema_cache = {}
    invalid, seen_names = [], set()
    steps_rel = "features/steps/detailed_api_steps.py"
    steps_path = workspace_path(root, steps_rel)
    if steps_path.exists() \
            and steps_path.read_text(encoding="utf-8") != STEP_SOURCE:
        return {"created": [], "generated": 0,
                "invalid": [{"id": item["scenario_id"],
                             "reason": "Existing generated file would be "
                                       "overwritten"} for item in items]}
    # Write each feature as it is rendered instead of holding every
    # feature text in one dict: a large spec generates thousands of
    # features, and their combined text is the memory bound that
    # matters. Layout/steps/requirements are scaffolded lazily on the
    # first feature actually written, as before.
    created, generated_count = [], 0
    scaffolded = False
    for item in items:
        scenario_id, name, steps = (item["scenario_id"], item["name"],
                                    item["steps"])
        try:
            scenario = index.get(scenario_id)
            _check_catalog_step(scenario, steps)
            if name in seen_names:
                raise FileExistsError(
                    "Existing generated file would be overwritten")
            relative = "features/" + name + ".feature"
            path = workspace_path(root, relative)
            if path.exists():
                raise FileExistsError(
                    "Existing generated file would be overwritten")
            generated = _feature_files(
                name, steps, allow_mutations=allow_mutations,
                trace=_trace(scenario, scenario_id, spec_hash),
                schema_cache=schema_cache)
            if not scaffolded:
                created.extend(ensure_layout(root))
                if not steps_path.exists():
                    steps_path.parent.mkdir(parents=True, exist_ok=True)
                    with steps_path.open("x", encoding="utf-8") as stream:
                        stream.write(STEP_SOURCE)
                    created.append(steps_rel)
                scaffolded = True
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("x", encoding="utf-8") as stream:
                stream.write(generated[relative])
            seen_names.add(name)
            created.append(relative)
            generated_count += 1
        except (ValueError, FileExistsError) as exc:
            invalid.append({"id": scenario_id, "reason": str(exc)})
    if scaffolded and ensure_requirements(root):
        created.append("requirements.txt")
    return {"created": created, "generated": generated_count,
            "invalid": invalid}
