"""Execute explicit, ordered API plans with JSON Pointer extraction."""
import re
from .http import APIClient, METHODS, validate_request_payload
from .authorization import SAFE_METHODS, origin
from .validation import json_pointer, check, prepare_schema

_TOKEN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

def substitute(value, variables):
    """Resolve explicit placeholders; preserve JSON types for whole tokens."""
    if isinstance(value, str):
        match = _TOKEN.fullmatch(value)
        if match:
            return variables[match.group(1)]
        def replace(match):
            item = variables[match.group(1)]
            if not isinstance(item, (str, int, float, bool)):
                raise ValueError("Embedded variables must be scalar")
            return str(item)
        return _TOKEN.sub(replace, value)
    if isinstance(value, list):
        return [substitute(item, variables) for item in value]
    if isinstance(value, dict):
        return {key: substitute(item, variables) for key, item in value.items()}
    return value

def _references(value):
    """Collect explicit placeholder names without resolving response values."""
    if isinstance(value, str):
        return set(_TOKEN.findall(value))
    if isinstance(value, list):
        return set().union(*(_references(item) for item in value))
    if isinstance(value, dict):
        return set().union(*(_references(item) for item in value.values()))
    return set()


def _preflight_step(step, state, available):
    """Check known inputs before any request; defer response-derived values."""
    dynamic_fields = ("url", "headers", "params", "body", "timeout", "assertions", "form_fields", "files")
    for field in dynamic_fields:
        if _references(step.get(field)) - available:
            raise ValueError("Plan references an undefined or forward variable")
    def known(field, default=None):
        value = step.get(field, default)
        return substitute(value, state) if _references(value) <= state.keys() else default

    url = known("url")
    if url is not None:
        origin(url)
    timeout = known("timeout", 30)
    if type(timeout) not in (int, float) or not 0 < timeout <= 120:
        raise ValueError("Timeout must be between 0 and 120 seconds")
    params = known("params")
    if params is not None and not isinstance(params, dict):
        raise ValueError("Query parameters must be a mapping")
    validate_request_payload(
        known("headers"), known("body"), step.get("auth_type", "none"),
        step.get("username_env"), step.get("secret_env"),
        step.get("auth_header", "Authorization"),
        step.get("body_type", "json"), known("form_fields"), known("files"),
    )


def run_plan(steps, variables=None, dry_run=True, allow_mutations=False,
             schema_cache=None):
    """Validate plan structure, then execute sequentially, stopping on failure."""
    if not isinstance(steps, list) or not 1 <= len(steps) <= 100:
        raise ValueError("Provide 1 to 100 steps")
    if variables is not None and not isinstance(variables, dict):
        raise ValueError("Variables must be a mapping")
    known_state = dict(variables or {})
    available = set(known_state)
    names = set()
    schemas = {}
    allowed = {"name", "method", "url", "headers", "params", "body",
               "expected_status", "assertions", "extract", "response_schema", "auth_type",
               "username_env", "secret_env", "auth_header", "timeout",
               "body_type", "form_fields", "files"}
    for step in steps:
        if not isinstance(step, dict) or set(step) - allowed:
            raise ValueError("Invalid step fields")
        name = step.get("name")
        if not isinstance(name, str) or not name.strip() or name in names:
            raise ValueError("Step names must be unique and nonempty")
        names.add(name)
        method = step.get("method")
        if method not in METHODS or not isinstance(step.get("url"), str):
            raise ValueError("Explicit HTTP method and URL required")
        status = step.get("expected_status")
        if type(status) is not int or not 100 <= status <= 599:
            raise ValueError("Explicit expected HTTP status required")
        for field in ("assertions", "extract"):
            if not isinstance(step.get(field, {}), dict):
                raise ValueError("Assertions and extraction must be mappings")
        if "response_schema" in step:
            # Batch generation validates many steps sharing schema
            # objects; preparing a validator per step dominates runtime.
            key = id(step["response_schema"])
            if schema_cache is not None and key in schema_cache:
                schemas[name] = schema_cache[key]
            else:
                schemas[name] = prepare_schema(step["response_schema"])
                if schema_cache is not None:
                    schema_cache[key] = schemas[name]
        for key, pointer in step.get("extract", {}).items():
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) or not isinstance(pointer, str) or (pointer and not pointer.startswith("/")):
                raise ValueError("Invalid extraction mapping")
        _preflight_step(step, known_state, available)
        for key in step.get("extract", {}):
            available.add(key)
            known_state.pop(key, None)
        if not dry_run and method not in SAFE_METHODS and not allow_mutations:
            raise ValueError("Mutating methods require explicit authorization")
    if dry_run:
        return {"dry_run": True, "passed": None, "results": [],
                "planned_steps": len(steps)}
    state = dict(variables or {})
    rows = []
    with APIClient() as client:
        for step in steps:
            name = step["name"]
            try:
                args = {key: substitute(value, state) for key, value in step.items()
                        if key not in {"name", "expected_status", "assertions", "extract", "response_schema",
                                       "auth_type", "username_env", "secret_env", "auth_header"}}
                for key in ("auth_type", "username_env", "secret_env", "auth_header"):
                    if key in step:
                        args[key] = step[key]
                response = client.request(**args)
                passed = response["status_code"] == step["expected_status"]
                needs_structured = bool(step.get("assertions") or step.get("extract") or name in schemas)
                if needs_structured and response.get("body_format", "json") not in {"json", "xml"}:
                    rows.append({"name": name, "status": "failed",
                                 "error_type": "ResponseBodyNotStructured",
                                 "body_format": response["body_format"]})
                    break
                if name in schemas and response.get("body_format", "json") != "json":
                    rows.append({"name": name, "status": "failed",
                                 "error_type": "ResponseBodyNotJSON",
                                 "body_format": response["body_format"]})
                    break
                for pointer, expected in step.get("assertions", {}).items():
                    passed = check(json_pointer(response["body"], pointer),
                                   substitute(expected, state))["passed"] and passed
                if name in schemas:
                    passed = schemas[name].is_valid(response["body"]) and passed
                if passed:
                    extracted = {key: json_pointer(response["body"], pointer)
                                 for key, pointer in step.get("extract", {}).items()}
                    state.update(extracted)
                rows.append({"name": name, "status": "passed" if passed else "failed"})
            except Exception as exc:
                # Do not return exception messages, URLs, credentials or response bodies.
                rows.append({"name": name, "status": "failed", "error_type": type(exc).__name__})
            if rows[-1]["status"] == "failed":
                break
    rows.extend({"name": step["name"], "status": "skipped"} for step in steps[len(rows):])
    return {"dry_run": False, "passed": all(row["status"] == "passed" for row in rows),
            "results": rows}

def run_dataset(steps, cases, dry_run=True, allow_mutations=False):
    """Execute independent named variable sets against the same explicit plan."""
    if not isinstance(cases, list) or not 1 <= len(cases) <= 100:
        raise ValueError("Provide 1 to 100 data cases")
    names = set()
    for case in cases:
        if not isinstance(case, dict) or set(case) != {"name", "variables"}:
            raise ValueError("Each case requires name and variables")
        name = case["name"]
        if not isinstance(name, str) or not name.strip() or name in names:
            raise ValueError("Case names must be unique and nonempty")
        names.add(name)
        if not isinstance(case["variables"], dict):
            raise ValueError("Case variables must be a mapping")
        if any(not isinstance(key, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)
               for key in case["variables"]):
            raise ValueError("Invalid variable name")
    for case in cases:
        run_plan(steps, case["variables"], dry_run=True)
    if len(steps) * len(cases) > 1000:
        raise ValueError("Dataset exceeds 1000 planned requests")
    if not dry_run and not allow_mutations and any(
        step["method"] not in SAFE_METHODS for step in steps
    ):
        raise ValueError("Mutating methods require explicit authorization")
    if dry_run:
        return {"dry_run": True, "passed": None, "results": [],
                "planned_cases": len(cases), "planned_steps": len(steps) * len(cases)}
    rows = []
    for case in cases:
        outcome = run_plan(steps, case["variables"], False, allow_mutations)
        rows.extend({**row, "name": case["name"] + " / " + row["name"]}
                    for row in outcome["results"])
    return {"dry_run": False, "passed": all(row["status"] == "passed" for row in rows),
            "results": rows}
