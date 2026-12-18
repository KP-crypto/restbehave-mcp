"""Split catalog: straightforward scenarios run directly; review the rest.

Straightforward scenarios are the declared 2xx positive and 2xx schema
scenarios: the specification itself declares the expected outcome, so
the framework generates them directly with no review. Auth-required
operations are straightforward only when an auth fixture (``auth_env``)
is supplied; without one their known rows go to the review sheet marked
``requires_auth`` instead of generating guaranteed 401s.

Everything else goes in the review sheet: extra boundary/negative cases
(type, required, optional, enum, boundary, auth), documented non-2xx
statuses, and 4xx/5xx (or otherwise non-2xx) response-schema scenarios,
which describe error shapes a reviewer should confirm before asserting.
Markdown checkboxes are the source of truth for approval and proposed
statuses are labelled proposals, never facts.
"""
import copy
import hashlib
import json
import re
from collections import Counter, OrderedDict
from pathlib import Path
from urllib.parse import quote

from .media import classify_media_type, is_json_media_type
from .openapi import _inspect, load_document, parse_document, sanitise
from .planning import _plan
from .workspace import workspace_path

PROPOSED_STATUS = {"required": 400, "type": 400, "enum": 400, "boundary": 400}
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_HEADER_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")
_FORMAT_SAMPLES = {
    "date-time": "2026-01-01T00:00:00Z", "date": "2026-01-01",
    "time": "00:00:00", "email": "test@example.com",
    "uri": "https://example.com/", "url": "https://example.com/",
    "hostname": "example.com", "ipv4": "127.0.0.1", "ipv6": "::1",
    "uuid": "00000000-0000-4000-8000-000000000000",
    "byte": "dGVzdA==", "binary": "test",
}
_NAME_SAMPLES = {"username": "testuser", "user": "testuser",
                 "email": "test@example.com", "slug": "test-slug"}
# A response schema embedded in a generated feature (or the review
# sidecar) is capped at this serialised size. Expanded schemas from a
# large spec repeat shared sub-schemas at every occurrence — Stripe's
# known schema rows total gigabytes of JSON text — so anything larger
# is reduced to a shallow schema (top-level type, property names with
# their types, required) that still asserts the response's top-level
# shape without duplicating the whole expansion per feature.
MAX_EMBEDDED_SCHEMA_BYTES = 65_536


def _serialised_size(value, cap=MAX_EMBEDDED_SCHEMA_BYTES):
    """Approximate JSON size, stopping as soon as it exceeds ``cap``.

    Iterative and shared-subtree-aware in the same way serialisation
    is: a sub-object referenced ten times counts ten times, because
    that is what writing it out would cost. Never materialises the
    serialised text, so estimating a huge schema is itself bounded.
    """
    total, stack = 0, [value]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            total += 2
            for key, item in node.items():
                total += len(str(key)) + 4
                stack.append(item)
        elif isinstance(node, list):
            total += 2 + len(node)
            stack.extend(node)
        elif isinstance(node, str):
            total += len(node) + 2
        else:
            total += 8
        if total > cap:
            return total
    return total


def _shallow_schema(schema):
    """Top-level-only version of a schema too large to embed whole."""
    shallow = {}
    for key in ("type", "format", "title", "nullable"):
        if isinstance(schema.get(key), (str, bool)):
            shallow[key] = schema[key]
    if isinstance(schema.get("description"), str):
        shallow["description"] = schema["description"][:500]
    required = schema.get("required")
    if isinstance(required, list):
        shallow["required"] = [name for name in required
                               if isinstance(name, str)][:1000]
    properties = {}
    sources = [schema] + [entry for entry in schema.get("allOf", [])
                          if isinstance(entry, dict)] \
        if isinstance(schema.get("allOf"), list) else [schema]
    for source in sources:
        props = source.get("properties")
        if isinstance(props, dict):
            for name, prop in props.items():
                if name in properties or len(properties) >= 1000:
                    continue
                kind = prop.get("type") if isinstance(prop, dict) else None
                properties[name] = {"type": kind} \
                    if isinstance(kind, str) else {}
    if properties:
        shallow["properties"] = properties
        shallow.setdefault("type", "object")
    items = schema.get("items")
    if isinstance(items, dict):
        kind = items.get("type")
        shallow["items"] = {"type": kind} if isinstance(kind, str) else {}
        shallow.setdefault("type", "array")
    if isinstance(schema.get("enum"), list) and len(schema["enum"]) <= 50:
        shallow["enum"] = schema["enum"]
    shallow["x-restbehave-schema-trimmed"] = (
        f"original schema exceeded {MAX_EMBEDDED_SCHEMA_BYTES} bytes "
        "serialised; only the top-level type, properties and required "
        "fields are asserted")
    return shallow


def trim_response_schema(schema, cache=None):
    """Return ``schema`` unchanged if small, else its shallow form.

    ``cache`` (id -> result) lets a batch sharing schema objects pay
    the size estimate once per distinct schema.
    """
    if not isinstance(schema, dict):
        return schema
    if cache is not None and id(schema) in cache:
        return cache[id(schema)]
    result = schema if _serialised_size(schema) <= MAX_EMBEDDED_SCHEMA_BYTES \
        else _shallow_schema(schema)
    if cache is not None:
        cache[id(schema)] = result
    return result


def _example(schema, depth=0):
    """Deterministic valid example value from a JSON schema."""
    if not isinstance(schema, dict) or depth > 10:
        return None
    if "example" in schema:
        return copy.deepcopy(schema["example"])
    if "default" in schema:
        return copy.deepcopy(schema["default"])
    if schema.get("enum"):
        return copy.deepcopy(schema["enum"][0])
    kind = schema.get("type")
    if kind == "object" or "properties" in schema:
        return {name: _example(prop, depth + 1)
                for name, prop in schema.get("properties", {}).items()
                if not (isinstance(prop, dict) and prop.get("readOnly") is True)}
    if kind == "array":
        return [_example(schema.get("items", {}), depth + 1)]
    if kind == "integer":
        return 1
    if kind == "number":
        return 1.5
    if kind == "boolean":
        return True
    if kind == "string":
        return _FORMAT_SAMPLES.get(schema.get("format", ""), "test")
    for key in ("allOf", "anyOf", "oneOf"):
        if schema.get(key):
            return _example(schema[key][0], depth + 1)
    return None


def _param_schema(param):
    """Schema for a parameter, Swagger-style inline fields included."""
    if isinstance(param.get("schema"), dict):
        return param["schema"]
    return {key: param[key] for key in
            ("type", "format", "enum", "default", "example", "items")
            if key in param}


def _param_value(param):
    """Synthesise a parameter fixture.

    Precedence: parameter example/examples, then schema example/default,
    then first enum value, then a type/format/name sample.
    """
    if "example" in param:
        return copy.deepcopy(param["example"])
    examples = param.get("examples")
    if isinstance(examples, dict) and examples:
        first = next(iter(examples.values()))
        if isinstance(first, dict) and "value" in first:
            return copy.deepcopy(first["value"])
        return copy.deepcopy(first)
    if isinstance(examples, list) and examples:
        return copy.deepcopy(examples[0])
    schema = _param_schema(param)
    for key in ("example", "default"):
        if key in schema:
            return copy.deepcopy(schema[key])
    if schema.get("enum"):
        return copy.deepcopy(schema["enum"][0])
    if schema.get("format") in _FORMAT_SAMPLES:
        return _FORMAT_SAMPLES[schema["format"]]
    # Name hints beat the generic string sample (/user/{username}
    # should not become /user/test, let alone /user/1).
    name = str(param.get("name", "")).lower()
    if name in _NAME_SAMPLES:
        return _NAME_SAMPLES[name]
    if "username" in name:
        return "testuser"
    value = _example(schema)
    return value if value is not None else "test"


def _auth_config(auth_env=None, auth_type="bearer",
                 auth_header="Authorization", username_env=None):
    """Validate an optional auth fixture; None means no fixture supplied.

    The secret itself is never handled: steps reference the environment
    variable name (``secret_env``) only.
    """
    if not auth_env:
        return None
    if not isinstance(auth_env, str) or not _ENV_NAME.fullmatch(auth_env):
        raise ValueError("auth_env must be an environment variable name")
    if auth_type not in {"bearer", "api_key", "custom", "basic"}:
        raise ValueError("auth_type must be bearer, api_key, custom or basic")
    if auth_type == "basic" and not username_env:
        raise ValueError("username_env is required for basic auth")
    if username_env and not _ENV_NAME.fullmatch(username_env):
        raise ValueError("username_env must be an environment variable name")
    header = auth_header or "Authorization"
    if not isinstance(header, str) or not _HEADER_NAME.fullmatch(header):
        raise ValueError("auth_header must be a simple header name")
    config = {"auth_type": auth_type, "secret_env": auth_env,
              "auth_header": header}
    if username_env:
        config["username_env"] = username_env
    return config


def _requires_auth(op):
    security = op.get("security") or []
    return bool(security) and {} not in security


def _request_schema(op):
    """Return (body_type, schema) for an operation's request body."""
    body = op.get("request_body")
    if isinstance(body, dict):
        content = body.get("content", {})
        if isinstance(content, dict):
            for mime, entry in content.items():
                kind = classify_media_type(mime)
                if kind in {"json", "xml", "form", "multipart", "text", "raw"} \
                        and isinstance(entry, dict):
                    return kind, entry.get("schema", {})
    for param in op.get("parameters", []):
        if param.get("in") == "body" and isinstance(param.get("schema"), dict):
            consumes = op.get("consumes") or ["application/json"]
            kind = classify_media_type(consumes[0])
            return (kind if kind in {"json", "xml"} else "json"), param["schema"]
    if op.get("form_data_parameters"):
        # Swagger formData: honour the declared consumes type
        # (e.g. Petstore updatePetWithForm is urlencoded, not multipart).
        for mime in op.get("consumes") or []:
            kind = classify_media_type(mime)
            if kind in {"form", "multipart"}:
                return kind, {}
        return "multipart", {}
    return "json", {}


def _op_context(op, auth):
    """Per-operation fixtures, computed once and shared by its rows."""
    body_type, schema = _request_schema(op)
    params = op.get("parameters", [])
    query = {p["name"]: _param_value(p) for p in params
             if p.get("in") == "query" and p.get("required")}
    if op.get("method") in {"POST", "PUT", "PATCH"} \
            and not op.get("request_body") \
            and not op.get("form_data_parameters"):
        # Form-style updates declare their fields as optional query
        # parameters (Petstore updatePetWithForm name/status); the
        # server still expects them, so synthesise them too.
        for p in params:
            if p.get("in") == "query":
                query.setdefault(p["name"], _param_value(p))
    path_params = {}
    for placeholder in re.findall(r"\{([^}]+)\}", op.get("path", "")):
        param = next((p for p in params if p.get("in") == "path"
                      and p.get("name") == placeholder), None)
        path_params[placeholder] = _param_value(param) if param else \
            _NAME_SAMPLES.get(placeholder.lower(), "1")
    form_fields = {p["name"]: _param_value(p) for p in params
                   if p.get("in") == "formData" and p.get("required")
                   and _param_schema(p).get("type") != "file"}
    fixture = _example(schema) if schema else None
    if body_type in {"form", "multipart"} and isinstance(fixture, dict) \
            and len(fixture) > 200:
        # Form fields are capped at 200; keep required properties first
        # (some specs declare hundreds of optional form fields).
        required = [k for k in schema.get("required", []) if k in fixture]
        keep = required + [k for k in fixture if k not in required]
        fixture = {k: fixture[k] for k in keep[:200]}
    requires_auth = _requires_auth(op)
    return {"body_type": body_type, "fixture": fixture,
            "params": query, "path_params": path_params,
            "form_fields": form_fields or None,
            "requires_auth": requires_auth,
            "auth": auth if requires_auth and auth else None}


def _pointer_parts(name):
    if not isinstance(name, str) or not name.startswith("$/"):
        return []
    return [p.replace("~1", "/").replace("~0", "~") for p in name[2:].split("/")]


def _apply_mutation(fixture, scenario):
    """Apply the scenario's single mutation, copy-on-write.

    Only the containers on the path to the mutated field are copied;
    every other subtree is shared with the operation's fixture. A
    deepcopy per row duplicates a large fixture for each of its
    (potentially thousands of) review rows.
    """
    category, change = scenario["category"], scenario["change"]
    parts = _pointer_parts(scenario["name"])
    if not parts or not isinstance(fixture, dict):
        return fixture
    steps, target = [], fixture
    for part in parts[:-1]:
        if part == "*":
            if isinstance(target, list) and target:
                steps.append((target, 0))
                target = target[0]
            continue
        if not isinstance(target, dict) or part not in target:
            return fixture
        steps.append((target, part))
        target = target[part]
    last = parts[-1]
    if isinstance(target, list):
        if not target:
            return fixture
        steps.append((target, 0))
        target = target[0]
    if not isinstance(target, dict):
        return fixture
    mutated = dict(target)
    if category in {"required", "optional"}:
        mutated.pop(last, None)
    elif category == "type":
        documented = change.get("documented_type") if isinstance(change, dict) else None
        mutated[last] = "wrong-type" if documented != "string" else 12345
    elif category == "enum":
        mutated[last] = "__invalid_enum_value__"
    elif category == "boundary" and isinstance(change, dict):
        candidates = change.get("candidates") or []
        if candidates and isinstance(candidates[0], (int, float)):
            mutated[last] = candidates[0]
    for parent, key in reversed(steps):
        copied = list(parent) if isinstance(parent, list) else dict(parent)
        copied[key] = mutated
        mutated = copied
    return mutated


def _mutate_param(values, scenario):
    """Apply a parameter scenario's mutation to a copied fixture dict."""
    category, change, name = (scenario["category"], scenario["change"],
                              scenario["name"])
    if category in {"required", "optional"}:
        values.pop(name, None)
    elif category == "type":
        documented = change.get("documented_type") if isinstance(change, dict) else None
        values[name] = "wrong-type" if documented != "string" else 12345
    elif category == "enum":
        values[name] = "__invalid_enum_value__"
    elif category == "boundary" and isinstance(change, dict):
        candidates = change.get("candidates") or []
        if candidates and isinstance(candidates[0], (int, float)):
            values[name] = candidates[0]
    return values


def _field_label(scenario):
    parts = _pointer_parts(scenario["name"])
    if parts:
        return ".".join(p for p in parts if p != "*")
    return str(scenario["name"])


def _describe(scenario):
    category, change = scenario["category"], scenario["change"]
    field = _field_label(scenario)
    if category == "positive":
        return f"Valid request, expect {scenario['name']}"
    if category == "status":
        return f"Documented {scenario['name']} response"
    if category == "schema":
        mime = change.get("media_type", "json") if isinstance(change, dict) else "json"
        return f"Response matches schema for {scenario['name']} ({mime})"
    if category == "required":
        return f"Missing required field: {field}"
    if category == "optional":
        return f"Optional field omitted: {field}"
    if category == "type":
        documented = change.get("documented_type", "?") if isinstance(change, dict) else "?"
        return f"{field} sent with wrong type (documented: {documented})"
    if category == "enum":
        allowed = change.get("allowed", []) if isinstance(change, dict) else []
        if isinstance(allowed, list) and len(allowed) > 20:
            allowed = allowed[:20] + [f"… ({len(allowed)} values)"]
        return f"{field} outside allowed values {allowed}"
    if category == "boundary":
        constraint = change.get("constraint", "") if isinstance(change, dict) else ""
        return f"{field} at {constraint} boundary"
    if category == "auth":
        return "No or invalid credentials"
    return f"{category}: {field}"


def _proposed_status(scenario, op):
    if scenario.get("expected_status") is not None:
        return scenario["expected_status"], "from spec"
    if scenario["category"] in PROPOSED_STATUS:
        return PROPOSED_STATUS[scenario["category"]], "proposed"
    if scenario["category"] == "optional":
        positives = [int(s) for s in op.get("responses", {})
                     if str(s).isdigit() and str(s).startswith("2")]
        if positives:
            return min(positives), "proposed"
    if scenario["category"] == "auth" and "401" in {str(s) for s in op.get("responses", {})}:
        return 401, "from spec"
    return None, "decide"


def _base_url(inventory, doc):
    for op in inventory["operations"]:
        for server in op.get("servers") or []:
            url = server.get("url") if isinstance(server, dict) else None
            if isinstance(url, str) and url.startswith(("http://", "https://")):
                return url.rstrip("/")
    host = inventory.get("swagger_host")
    if host:
        schemes = inventory.get("swagger_schemes") or ["https"]
        return f"{schemes[0]}://{host}{inventory.get('swagger_base_path') or ''}".rstrip("/")
    return None


def _is_2xx(status):
    return isinstance(status, int) and 200 <= status < 300


def _known_outcome(scenario, requires_auth, auth_supplied):
    """Straightforward = declared 2xx positive/schema outcome.

    Non-2xx schema scenarios describe error shapes and always go to
    review. Auth-required operations are straightforward only with an
    auth fixture; otherwise generating them would assert a 2xx the API
    will answer with 401.
    """
    if scenario["category"] == "positive":
        known = _is_2xx(scenario.get("expected_status"))
    elif scenario["category"] == "schema":
        # Only JSON schemas can be asserted by generated steps; a
        # non-JSON-only schema (image/png, text/plain) goes to review
        # unless dedupe drops it in favour of a JSON declaration.
        known = _is_2xx(scenario.get("expected_status")) \
            and _is_json_schema(scenario)
    else:
        known = False
    return known and (not requires_auth or auth_supplied)


def _is_json_schema(scenario):
    if scenario["category"] != "schema" or not isinstance(scenario["change"], dict):
        return False
    mime = scenario["change"].get("media_type", "")
    # Swagger 2.0 response schemas carry no media type in the catalog.
    return mime == "swagger" or is_json_media_type(mime)

# --- Auto data chaining -------------------------------------------------
# When a straightforward operation needs a path/query/body identifier
# and the document declares a POST that creates that resource, the
# generated feature first creates the resource, extracts the returned
# identifier with the existing capture machinery, and feeds it into
# the target request instead of a fixed sample ID. Inference is
# conservative: exact collection-prefix creators, matching field
# names/types, documented 2xx creator responses, and auth fixtures
# where required. Anything else falls back to sample fixtures and is
# noted in the generation result.

def _norm_name(name):
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


def _singular(segment):
    text = _norm_name(segment)
    if text.endswith("ies") and len(text) > 3:
        return text[:-3] + "y"
    if text.endswith("ses"):
        return text[:-2]
    if text.endswith("s") and not text.endswith("ss"):
        return text[:-1]
    return text


def _schema_properties(schema, depth=0):
    """Top-level properties of a schema, merging allOf branches."""
    props = {}
    if not isinstance(schema, dict) or depth > 5:
        return props
    if isinstance(schema.get("properties"), dict):
        props.update(schema["properties"])
    for key in ("allOf",):
        for entry in schema.get(key, []) if isinstance(
                schema.get(key), list) else []:
            for name, prop in _schema_properties(entry, depth + 1).items():
                props.setdefault(name, prop)
    for key in ("anyOf", "oneOf"):
        entries = schema.get(key)
        if isinstance(entries, list) and entries:
            for name, prop in _schema_properties(entries[0], depth + 1).items():
                props.setdefault(name, prop)
    return props


def _creator_response(op):
    """(status, json schema) for the creator's smallest documented 2xx."""
    responses = op.get("responses") or {}
    statuses = sorted(int(s) for s in responses
                      if str(s).isdigit() and 200 <= int(s) < 300)
    if not statuses:
        return None, None
    status = statuses[0]
    response = responses.get(str(status), responses.get(status, {}))
    if not isinstance(response, dict):
        return status, {}
    content = response.get("content")
    if isinstance(content, dict):
        for mime, entry in content.items():
            if is_json_media_type(mime) and isinstance(entry, dict):
                return status, entry.get("schema") or {}
        return status, None  # 2xx but no JSON body to extract from
    if isinstance(response.get("schema"), dict):  # Swagger 2.0
        return status, response["schema"]
    return status, {}


def _find_response_field(schema, candidates):
    """Locate a candidate field; return (pointer, field_schema)."""
    if not isinstance(schema, dict):
        return None, None
    wanted = {_norm_name(c) for c in candidates if c}
    props = _schema_properties(schema)
    for name, prop in props.items():
        if _norm_name(name) in wanted:
            return "/" + name.replace("~", "~0").replace("/", "~1"), prop
    for wrapper in ("data", "result", "item", "resource"):
        inner = props.get(wrapper)
        if isinstance(inner, dict):
            pointer, prop = _find_response_field(inner, candidates)
            if pointer:
                return "/" + wrapper + pointer, prop
    return None, None


def _type_compatible(param, field_schema):
    param_type = _param_schema(param).get("type") if param else None
    field_type = field_schema.get("type") \
        if isinstance(field_schema, dict) else None
    if not param_type or not field_type:
        return True
    if param_type == field_type:
        return True
    return {param_type, field_type} <= {"integer", "number"}


def _param_has_declared_value(param):
    if not param:
        return False
    if "example" in param or param.get("examples"):
        return True
    schema = _param_schema(param)
    return any(key in schema for key in ("example", "default", "enum"))


def _context_for(key, ops, contexts, auth):
    if key not in contexts:
        contexts[key] = _op_context(ops.get(key, {}), auth)
    return contexts[key]


def _creator_binding(creator_key, creator_op, placeholder, param,
                     ops, contexts, auth, resource_hint=None):
    """Binding for one identifier from a creator operation, or None.

    Returns (binding, extract) where binding is {"var": name} for an
    extracted response field or {"literal_field": field} when the
    identifier is the value we send in the create fixture (e.g. a
    username the create response does not echo).
    """
    if _requires_auth(creator_op) and not auth:
        return None
    status, schema = _creator_response(creator_op)
    if status is None:
        return None
    base = re.sub(r"(?i)(id|uuid|guid)$", "", placeholder) or placeholder
    if _norm_name(placeholder) in {"username", "name", "slug", "email"}:
        # A username placeholder must not bind to a numeric id field
        # the create response happens to carry.
        candidates = [placeholder, "username", "name", "slug", "email"]
    else:
        candidates = [placeholder, "id", base + "Id", base + "_id"]
        if resource_hint:
            candidates += [resource_hint + "Id", resource_hint + "_id"]
    var = "chained_" + re.sub(r"[^A-Za-z0-9_]", "_", placeholder)
    if schema:
        pointer, field_schema = _find_response_field(schema, candidates)
        if pointer and _type_compatible(param, field_schema):
            return {"var": var}, {var: pointer}, status
    ctx = _context_for(creator_key, ops, contexts, auth)
    fixture = ctx["fixture"] if isinstance(ctx["fixture"], dict) else {}
    form = ctx["form_fields"] or {}
    wanted = {_norm_name(c) for c in candidates}
    for source in (fixture, form):
        for field in source:
            if _norm_name(field) in wanted:
                return {"literal_field": field}, {}, status
    return None


def _chain_template(op, ops, contexts, auth, post_by_resource,
                    visited=frozenset()):
    """Compact auto-chain template for one operation, or None.

    {"steps": [creator step templates in execution order],
     "bindings": {path placeholder: binding},
     "query_bindings": {query param: binding},
     "body_bindings": {body field: binding},
     "notes": [fallback explanations]}
    Creator step templates carry their own bindings for their
    placeholders, so nested resources chain recursively.
    """
    key = (op["method"], op["path"])
    if key in visited:
        return None
    visited = visited | {key}
    params = {(p.get("in"), p.get("name")): p
              for p in op.get("parameters", []) if isinstance(p, dict)}
    segments = [s for s in op["path"].split("/") if s]
    steps, step_index = [], {}
    bindings, query_bindings, body_bindings, notes = {}, {}, {}, []

    def add_creator(creator_key):
        """Append creator (and its own setup) once; return its index."""
        if creator_key in step_index:
            return step_index[creator_key]
        creator_op = ops[creator_key]
        sub = _chain_template(creator_op, ops, contexts, auth,
                              post_by_resource, visited)
        if sub:
            for sub_step in sub["steps"]:
                sub_key = (sub_step["method"], sub_step["path"])
                if sub_key not in step_index:
                    step_index[sub_key] = len(steps)
                    steps.append(sub_step)
        status, _schema = _creator_response(creator_op)
        step = {"method": creator_key[0], "path": creator_key[1],
                "expected_status": status, "extract": {},
                "bindings": sub["bindings"] if sub else {},
                "query_bindings": sub["query_bindings"] if sub else {},
                "body_bindings": sub["body_bindings"] if sub else {}}
        step_index[creator_key] = len(steps)
        steps.append(step)
        return step_index[creator_key]

    def bind(creator_key, placeholder, param, resource_hint=None):
        found = _creator_binding(creator_key, ops[creator_key],
                                 placeholder, param, ops, contexts,
                                 auth, resource_hint)
        if not found:
            return None
        binding, extract, _status = found
        index = add_creator(creator_key)
        steps[index]["extract"].update(extract)
        binding = {**binding, "step": index}
        if "literal_field" in binding:
            binding = {"literal_from": {"step": index,
                                        "field": binding["literal_field"]}}
        return binding

    # Path placeholders: POST to the collection prefix creates it.
    for idx, segment in enumerate(segments):
        match = re.fullmatch(r"\{([^}]+)\}", segment)
        if not match or idx == 0:
            continue
        placeholder = match.group(1)
        param = params.get(("path", placeholder))
        if _param_has_declared_value(param):
            notes.append(f"{placeholder}: declared example/enum kept, "
                         "no auto-chain")
            continue
        collection = "/" + "/".join(segments[:idx])
        creator_key = ("POST", collection)
        if creator_key not in ops or creator_key == key:
            # Plural/singular collection variants, e.g. POST /pets
            # for GET /pet/{id} is not assumed; only exact prefix or
            # a trailing-s variant of the same prefix.
            variants = [collection + "s",
                        collection[:-1] if collection.endswith("s")
                        else collection]
            creator_key = next((("POST", v) for v in variants
                                if ("POST", v) in ops
                                and ("POST", v) != key), None)
        binding = bind(creator_key, placeholder, param,
                       _singular(segments[idx - 1])) if creator_key else None
        if binding:
            bindings[placeholder] = binding
        else:
            notes.append(f"{placeholder}: no create operation or ID "
                         "field identified; sample fixture used")

    # Required query parameters that name a resource identifier, or
    # credentials created by a sibling POST (login-style).
    ctx = _context_for(key, ops, contexts, auth)
    query_names = list(ctx["params"])
    for (location, name) in params:
        # Optional identifier/credential query params are worth
        # chaining too (login-style username/password, ?petId=...):
        # sending the created value beats omitting it.
        if location == "query" and name not in query_names and (
                _norm_name(name) in {"username", "password", "email"}
                or _norm_name(name).endswith("id")):
            query_names.append(name)
    for name in query_names:
        param = params.get(("query", name))
        if _param_has_declared_value(param):
            continue
        norm = _norm_name(name)
        creator_key = None
        if norm.endswith("id") and len(norm) > 2:
            resource = _singular(name[:-2] if name.lower().endswith("id")
                                 else name)
            candidates = post_by_resource.get(resource, [])
            if len(candidates) == 1:
                creator_key = candidates[0]
        elif norm in {"username", "email", "slug"} and segments:
            candidate = ("POST", "/" + segments[0])
            if candidate in ops and candidate != key:
                creator_key = candidate
        if creator_key and creator_key != key:
            binding = bind(creator_key, name, param)
            if binding:
                query_bindings[name] = binding
        if name not in query_bindings and segments:
            # Query field that is a field of the created resource
            # (form-style name/status): send the created value so it
            # stays valid for the resource (e.g. status=available,
            # not a generic sample the response schema rejects).
            for end in range(len(segments), 0, -1):
                candidate = ("POST", "/" + "/".join(segments[:end]))
                if candidate not in ops or candidate == key:
                    continue
                creator_ctx = _context_for(candidate, ops, contexts,
                                           auth)
                fixture = creator_ctx["fixture"]
                if isinstance(fixture, dict) and name in fixture and \
                        isinstance(fixture[name],
                                   (str, int, float, bool)):
                    index = add_creator(candidate)
                    query_bindings[name] = {"literal_from": {
                        "step": index, "field": name}}
                    break
    # Login-style password: take it from the same create fixture that
    # supplied the username, so the pair actually matches.
    if "username" in query_bindings and "password" in query_names \
            and "password" not in query_bindings:
        binding = query_bindings["username"]
        step_index = (binding.get("literal_from") or {}).get(
            "step", binding.get("step"))
        if step_index is not None:
            query_bindings["password"] = {"literal_from": {
                "step": step_index, "field": "password"}}

    # PUT/PATCH on a collection whose body carries the identifier:
    # create first, then update the created resource.
    if op["method"] in {"PUT", "PATCH"} and not bindings:
        fixture = ctx["fixture"] if isinstance(ctx["fixture"], dict) else {}
        creator_key = ("POST", op["path"])
        if creator_key in ops and creator_key != key:
            for field in fixture:
                if _norm_name(field) in {"id", "username", "slug"}:
                    binding = bind(creator_key, field, None,
                                   _singular(segments[-1]) if segments
                                   else None)
                    if binding:
                        body_bindings[field] = binding
                    break

    if not steps:
        return {"steps": [], "bindings": {}, "query_bindings": {},
                "body_bindings": {}, "notes": notes} if notes else None
    return {"steps": steps, "bindings": bindings,
            "query_bindings": query_bindings,
            "body_bindings": body_bindings, "notes": notes}


def _build_rows(content=None, document_url=None, document_path=None,
                auth=None):
    """Parse/inspect/plan once; return rows split straightforward/review."""
    text, base = load_document(content, document_url, document_path)
    doc = parse_document(text)
    inventory = _inspect(doc, base)
    catalog = _plan(inventory)
    ops = {(op["method"], op["path"]): op for op in inventory["operations"]}
    contexts = {}
    post_by_resource = {}
    for (method, path) in ops:
        if method == "POST":
            segments = [s for s in path.split("/") if s]
            if segments and not segments[-1].startswith("{"):
                post_by_resource.setdefault(
                    _singular(segments[-1]), []).append((method, path))
    chain_cache = {}
    title = (doc.get("info") or {}).get("title", "API") \
        if isinstance(doc.get("info"), dict) else "API"
    spec_hash = hashlib.sha256(
        text.encode("utf-8", "surrogatepass")).hexdigest()
    rows = []
    schema_cache = {}
    for scenario in catalog["scenarios"]:
        key = (scenario["source"]["method"], scenario["source"]["path"])
        op = ops.get(key, {})
        if key not in contexts:
            contexts[key] = _op_context(op, auth)
        ctx = contexts[key]
        category, location = scenario["category"], scenario["location"]
        if category in {"required", "optional", "type", "enum", "boundary"} \
                and _pointer_parts(scenario["name"]):
            # Copy-on-write: shares every subtree off the mutated path.
            fixture = _apply_mutation(ctx["fixture"], scenario)
        else:
            fixture = ctx["fixture"]  # shared; never mutated after this
        params = dict(ctx["params"])
        path_params = dict(ctx["path_params"])
        form_fields = dict(ctx["form_fields"]) if ctx["form_fields"] else None
        if location == "query":
            params = _mutate_param(params, scenario)
        elif location == "formData" and form_fields is not None:
            form_fields = _mutate_param(form_fields, scenario)
        elif location == "path" and category not in {"required", "optional"}:
            # A path placeholder cannot be omitted from the URL, so
            # required/optional path rows keep the valid fixture.
            path_params = _mutate_param(path_params, scenario)
        status, basis = _proposed_status(scenario, op)
        description = _describe(scenario)
        known = _known_outcome(scenario, ctx["requires_auth"], bool(auth))
        if ctx["requires_auth"] and not auth and category in {
                "positive", "schema"} and _is_2xx(status):
            description += (" — requires authentication: supply auth_env "
                            "to generate directly, or approve here and "
                            "add credentials")
        if key not in chain_cache:
            chain_cache[key] = _chain_template(
                op, ops, contexts, auth, post_by_resource) if op else None
        chain = chain_cache[key]
        row = {
            "id": scenario["id"], "method": key[0], "path": key[1],
            "location": location, "scenario_name": scenario["name"],
            "operation_id": scenario["source"].get("operation_id"),
            "category": category, "description": description,
            "body_type": ctx["body_type"], "fixture": fixture,
            "params": params or None, "path_params": path_params,
            "form_fields": form_fields,
            "requires_auth": ctx["requires_auth"],
            "expected_status": status, "status_basis": basis,
            "approved": False,
            # Trimmed at row creation so generated features and the
            # review sidecar never embed an unbounded expanded schema.
            "response_schema": (trim_response_schema(
                                    scenario["change"].get("schema"),
                                    schema_cache)
                                if category == "schema"
                                and _is_json_schema(scenario) else None),
            "_known": known,
        }
        if category == "schema":
            row["media_type"] = scenario["change"].get("media_type") \
                if isinstance(scenario["change"], dict) else None
            if not _is_json_schema(scenario):
                row["duplicate_media"] = True
        if ctx["auth"]:
            row.update(ctx["auth"])
        if chain:
            row["chain"] = chain
        rows.append(row)
    # One schema scenario per operation+status, preferring
    # application/json, in whichever bucket the row lands.
    seen, deduped = {}, []
    for row in rows:
        if row["category"] != "schema":
            deduped.append(row)
            continue
        key = (row["method"], row["path"], row["expected_status"])
        existing = seen.get(key)
        if existing is None:
            seen[key] = row
            deduped.append(row)
        elif existing.get("duplicate_media") and not row.get("duplicate_media"):
            deduped[deduped.index(existing)] = row
            seen[key] = row
    known = [row for row in deduped if row["_known"]]
    review = [row for row in deduped if not row["_known"]]
    for row in deduped:
        del row["_known"]
    return {"title": title, "spec_hash": spec_hash,
            "base_url": _base_url(inventory, doc),
            "known": known, "review": review, "catalog": catalog,
            "ops": ops, "contexts": contexts, "auth": auth}


def _path_value(value):
    if isinstance(value, bool):
        text = "true" if value else "false"
    else:
        text = str(value)
    return quote(text, safe="")


def _step_for_row(row, base, status, raw_path_params=None):
    path_params = row.get("path_params") or {}
    raw_path_params = raw_path_params or {}
    url = base + re.sub(
        r"\{([^}]+)\}",
        lambda match: raw_path_params.get(
            match.group(1),
            _path_value(path_params.get(match.group(1), "1"))),
        row["path"])
    step = {"name": f"{row['method']} {row['path']}", "method": row["method"],
            "url": url, "expected_status": status, "assertions": {}}
    if row.get("params"):
        step["params"] = row["params"]
    if row.get("form_fields") is not None:
        step["body_type"] = row["body_type"] \
            if row["body_type"] in {"form", "multipart"} else "form"
        step["form_fields"] = {k: v for k, v in row["form_fields"].items()
                               if isinstance(v, (str, int, float, bool))}
    elif row["method"] in {"POST", "PUT", "PATCH"} \
            and row.get("fixture") is not None:
        if row["body_type"] in {"form", "multipart"}:
            step["body_type"] = row["body_type"]
            step["form_fields"] = {k: v for k, v in row["fixture"].items()
                                   if isinstance(v, (str, int, float, bool))} \
                if isinstance(row["fixture"], dict) else {}
        elif row["body_type"] in {"xml", "text", "raw"}:
            step["body_type"] = row["body_type"]
            step["body"] = row["fixture"] if isinstance(row["fixture"], str) \
                else json.dumps(row["fixture"])
        else:
            step["body"] = row["fixture"]
    for field in ("auth_type", "secret_env", "auth_header",
                  "username_env"):
        if row.get(field):
            step[field] = row[field]
    if row.get("response_schema") is not None:
        # Rows built by _build_rows are already trimmed; this also
        # bounds schemas from older review sidecars.
        step["response_schema"] = trim_response_schema(row["response_schema"])
    return step

def _uniqueify_fixture(fixture, token, offset=0):
    """Make create fixtures unique per scenario on shared servers."""
    if not isinstance(fixture, dict):
        return fixture
    fixture = copy.deepcopy(fixture)
    for field, value in list(fixture.items()):
        norm = _norm_name(field)
        # Integer IDs keep the fixture value: fake/demo APIs often
        # do not persist creates, so the extracted ID must be one
        # that already exists in their dataset (usually the sample).
        if norm == "username" and isinstance(value, str):
            fixture[field] = f"{value}_{token}"
        elif norm == "email" and isinstance(value, str) and "@" in value:
            local, _, domain = value.partition("@")
            fixture[field] = f"{local}+{token}@{domain}"
        elif norm == "slug" and isinstance(value, str):
            fixture[field] = f"{value}-{token}"
    return fixture


def _binding_value(binding, setup_rows):
    if "var" in binding:
        return "${" + binding["var"] + "}"
    literal = binding.get("literal_from") or {}
    row = setup_rows[literal["step"]]
    for source in (row.get("fixture"), row.get("form_fields")):
        if isinstance(source, dict) and literal["field"] in source:
            return copy.deepcopy(source[literal["field"]])
    return None


def _steps_for_row(row, base, status, ops=None, contexts=None,
                   auth=None, allow_mutations=True):
    """Target step, preceded by auto-chained create setup steps.

    Falls back to the single sample-fixture step when chaining is
    unavailable or mutations are explicitly blocked.
    """
    chain = row.get("chain") or {}
    if not allow_mutations or not chain.get("steps") or ops is None:
        return [_step_for_row(row, base, status)]
    contexts = contexts if contexts is not None else {}
    token = hashlib.sha256(
        f"{row['id']}:{row['method']}:{row['path']}".encode()
    ).hexdigest()[:6]
    # A mutation scenario targeting a bound parameter/field must keep
    # its mutated fixture, so that one binding is dropped.
    mutated = _field_label({"name": row.get("scenario_name", "")}) \
        if row.get("scenario_name") else None
    setup_rows, steps = [], []
    for index, template in enumerate(chain["steps"]):
        key = (template["method"], template["path"])
        ctx = _context_for(key, ops, contexts, auth)
        setup_row = {
            "method": key[0], "path": key[1],
            "body_type": ctx["body_type"],
            "fixture": _uniqueify_fixture(ctx["fixture"], token, index),
            "params": dict(ctx["params"]) or None,
            "path_params": dict(ctx["path_params"]),
            "form_fields": (_uniqueify_fixture(ctx["form_fields"],
                                               token, index)
                            if ctx["form_fields"] else None),
        }
        if ctx["auth"]:
            setup_row.update(ctx["auth"])
        setup_rows.append(setup_row)
    for index, template in enumerate(chain["steps"]):
        setup_row = setup_rows[index]
        raw = {}
        for placeholder, binding in (template.get("bindings")
                                     or {}).items():
            value = _binding_value(binding, setup_rows)
            if value is not None:
                raw[placeholder] = str(value)
        step = _step_for_row(setup_row, base,
                             template["expected_status"],
                             raw_path_params=raw)
        step["name"] = f"setup {template['method']} {template['path']}"
        if any(s["name"] == step["name"] for s in steps):
            step["name"] += f" #{index + 1}"
        # Query/body bindings on the setup step itself.
        for name, binding in (template.get("query_bindings")
                              or {}).items():
            value = _binding_value(binding, setup_rows)
            if value is not None:
                step.setdefault("params", {})[name] = value
        for field, binding in (template.get("body_bindings")
                               or {}).items():
            value = _binding_value(binding, setup_rows)
            if value is not None and isinstance(step.get("body"), dict):
                step["body"] = {**step["body"], field: value}
        if template.get("extract"):
            step["extract"] = dict(template["extract"])
        steps.append(step)
    raw, params_override, body_override = {}, {}, {}
    skip = set()
    if row.get("category") in {"type", "enum", "boundary",
                               "required", "optional"}:
        # The mutated field is named in the description only loosely;
        # scenario_name (when present) is authoritative.
        if mutated:
            skip.add(mutated)
    for placeholder, binding in (chain.get("bindings") or {}).items():
        if placeholder in skip:
            continue
        value = _binding_value(binding, setup_rows)
        if value is not None:
            raw[placeholder] = str(value)
    for name, binding in (chain.get("query_bindings") or {}).items():
        if name in skip:
            continue
        value = _binding_value(binding, setup_rows)
        if value is not None:
            params_override[name] = value
    for field, binding in (chain.get("body_bindings") or {}).items():
        if field in skip:
            continue
        value = _binding_value(binding, setup_rows)
        if value is not None:
            body_override[field] = value
    target = _step_for_row(row, base, status, raw_path_params=raw)
    if params_override:
        target["params"] = {**(target.get("params") or {}),
                            **params_override}
    if body_override and isinstance(target.get("body"), dict):
        target["body"] = {**target["body"], **body_override}
    if target["name"] in {s["name"] for s in steps}:
        target["name"] += " (target)"
    steps.append(target)
    return steps


def generate_straightforward_features(workspace, content=None, base_url=None,
                                      allow_mutations=True,
                                      document_url=None, document_path=None,
                                      auth_env=None, auth_type="bearer",
                                      auth_header="Authorization",
                                      username_env=None):
    """Generate features for straightforward scenarios; no review needed.

    Straightforward = declared 2xx positive/schema scenarios, plus
    auth-required operations when ``auth_env`` names the environment
    variable holding the credential (``auth_type`` bearer/api_key/custom/basic,
    ``auth_header`` for header-based schemes). Without ``auth_env``,
    auth-required rows are left for the review sheet.
    """
    from .plan_features import generate_catalog_features

    root = Path(workspace).resolve()
    auth = _auth_config(auth_env, auth_type, auth_header,
                        username_env)
    built = _build_rows(content, document_url, document_path, auth)
    known, review = built["known"], built["review"]
    base = (base_url or built["base_url"] or "").rstrip("/")
    if known and not base.startswith(("http://", "https://")):
        raise ValueError("base_url is required when the spec declares no server")
    items = [{"scenario_id": row["id"],
              "name": "auto_" + row["id"].lower().replace("-", "_"),
              "steps": _steps_for_row(row, base, row["expected_status"],
                                      built["ops"], built["contexts"],
                                      auth, allow_mutations)}
             for row in known]
    result = generate_catalog_features(str(root), items, built["catalog"],
                                       built["spec_hash"], allow_mutations)
    chained = sum(1 for item in items if len(item["steps"]) > 1)
    fallbacks = sorted({note for row in known
                        for note in (row.get("chain") or {}).get(
                            "notes", [])})
    if not allow_mutations and any(
            (row.get("chain") or {}).get("steps") for row in known):
        fallbacks.append("auto-chain setup creates skipped: "
                         "allow_mutations=false; sample fixtures used")
    return {**result, "base_url": base or None, "review": len(review),
            "chained": chained, "chain_fallbacks": fallbacks,
            "requires_auth": sum(1 for row in review
                                 if row.get("requires_auth")
                                 and row["category"] in {"positive", "schema"})}


def create_review_sheet(workspace, content=None, name="restbehave-review",
                        overwrite=False, document_url=None,
                        document_path=None, auth_env=None,
                        auth_type="bearer", auth_header="Authorization",
                        username_env=None):
    """Write review/<name>.md + .json for review scenarios only.

    Straightforward 2xx positive/schema scenarios are excluded (use
    generate_straightforward_features); the sheet holds extra
    boundary/negative cases, non-2xx schema scenarios, and — unless
    ``auth_env`` is supplied — auth-required known rows.
    """
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise ValueError("Use a simple sheet name")
    root = Path(workspace).resolve()
    md_rel, json_rel = f"review/{name}.md", f"review/{name}.json"
    md_path, json_path = workspace_path(root, md_rel), workspace_path(root, json_rel)
    if (md_path.exists() or json_path.exists()) and not overwrite:
        raise FileExistsError(
            "Review sheet already exists; it may contain approvals. "
            "Pass overwrite=true to replace it.")
    auth = _auth_config(auth_env, auth_type, auth_header,
                        username_env)
    built = _build_rows(content, document_url, document_path, auth)
    title, spec_hash = built["title"], built["spec_hash"]
    base_url, known, rows = built["base_url"], built["known"], built["review"]
    counts = Counter(row["category"] for row in rows)
    lines = [f"# RESTBehave review — {title}", "",
             f"Spec SHA-256: `{spec_hash[:16]}…` · Review scenarios: {len(rows)} · Straightforward (generated directly, not listed): {len(known)}", "",
             "## Summary", "", "| Category | Count |", "|---|---:|"]
    lines += [f"| {k} | {v} |" for k, v in counts.most_common()]
    lines += ["", "## How to review", "",
              "Declared 2xx positive and schema scenarios from the",
              "OpenAPI/Swagger document are straightforward: the framework",
              "writes them into feature files directly and they are not",
              "listed here. This sheet contains the extra cases — boundary",
              "and negative scenarios, documented error (4xx/5xx) response",
              "schemas, and auth-required scenarios when no auth fixture",
              "(auth_env) was supplied. If you want any of them covered,",
              "tick **Approve** and confirm or update the expected result;",
              "approved rows will also be included in the feature files.",
              "You can also approve whole groups:",
              "", "Add a line like this anywhere outside a code block:", "", "```", "approve: required=400, type=400", "```", "",
              "Statuses marked *(proposed)* are suggestions only — change any you "
              "disagree with in the JSON sidecar. Rows marked *— decide —* need a "
              "status in the sidecar before they can run.", ""]
    groups = OrderedDict()
    for row in rows:
        groups.setdefault((row["method"], row["path"]), []).append(row)
    sidecar = {"title": title, "spec_sha256": spec_hash,
               "base_url": base_url, "straightforward": len(known),
               "rows": rows}
    md_path.parent.mkdir(parents=True, exist_ok=True)
    # Stream both files: a large spec yields tens of thousands of
    # rows, and joining/dumping them into one string first duplicates
    # every shared fixture in memory at once.
    with md_path.open("w", encoding="utf-8") as stream:
        stream.write(sanitise("\n".join(lines)) + "\n")
        for (method, path), group in groups.items():
            stream.write(sanitise(
                f"## {method} {path} ({len(group)} scenarios)\n\n"
                "| Approve | ID | Category | Scenario | Fixture | "
                "Expected status |\n|---|---|---|---|---|---|\n"))
            for row in group:
                shown = row["fixture"] if row["fixture"] is not None else \
                    row.get("form_fields") or row.get("params")
                if shown is None:
                    fixture = "—"
                elif _serialised_size(shown, cap=2000) > 2000:
                    fixture = "`<large fixture; see JSON sidecar>`"
                else:
                    fixture = ("`" + json.dumps(
                        sanitise(shown), separators=(",", ":"))
                        .replace("|", "\\|") + "`")
                if row["expected_status"] is None:
                    status = "— decide —"
                else:
                    status = f"{row['expected_status']} ({row['status_basis']})"
                stream.write(sanitise(
                    f"| [ ] | {row['id']} | {row['category']} | "
                    f"{row['description']} | {fixture} | {status} |\n"))
            stream.write("\n")
    with json_path.open("w", encoding="utf-8") as stream:
        json.dump(sanitise(sidecar), stream, indent=2)
    return {"created": [md_rel, json_rel], "scenarios": len(rows),
            "counts": dict(counts), "straightforward": len(known),
            "requires_auth": sum(1 for row in rows
                                 if row.get("requires_auth")
                                 and row["category"] in {"positive", "schema"}),
            "base_url": sidecar["base_url"]}


def _approved_ids(markdown):
    approved, groups = set(), []
    in_fence = False
    for line in markdown.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if stripped.startswith("approve:"):
            groups.append(stripped[len("approve:"):].strip())
            continue
        match = re.match(r"\|\s*\[(x|X)\]\s*\|\s*(SC-\d+)\s*\|", stripped)
        if match:
            approved.add(match.group(2))
    return approved, groups


def _group_approvals(groups, rows):
    """Expand 'category' or 'category=status' group approvals."""
    approved, status_overrides = set(), {}
    for group in groups:
        for item in group.split(","):
            item = item.strip()
            if not item:
                continue
            if "=" in item:
                category, _, status = item.partition("=")
                category, status = category.strip(), status.strip()
                if not status.isdigit():
                    raise ValueError(f"Invalid group approval: {item}")
                for row in rows:
                    if row["category"] == category:
                        approved.add(row["id"])
                        status_overrides[row["id"]] = int(status)
            else:
                for row in rows:
                    if row["category"] == item:
                        approved.add(row["id"])
    return approved, status_overrides


def generate_from_review_sheet(workspace, content=None,
                               sheet="review/restbehave-review.json",
                               allow_mutations=True, base_url=None,
                               document_url=None, document_path=None,
                               auth_env=None, auth_type="bearer",
                               auth_header="Authorization",
                               username_env=None):
    """Generate catalog features only for rows approved in the Markdown.

    The document (exactly one of content / document_url / document_path)
    must hash-match the sheet. Auth fields recorded in sidecar rows are
    carried into the generated steps; ``auth_env`` here overrides them
    for auth-required rows.
    """
    from .plan_features import generate_catalog_features

    root = Path(workspace).resolve()
    json_path = workspace_path(root, sheet)
    if not json_path.is_file():
        raise FileNotFoundError("Review sheet sidecar not found")
    sidecar = json.loads(json_path.read_text(encoding="utf-8"))
    text, base_doc = load_document(content, document_url, document_path)
    spec_hash = hashlib.sha256(
        text.encode("utf-8", "surrogatepass")).hexdigest()
    if sidecar.get("spec_sha256") != spec_hash:
        raise ValueError("Specification does not match the review sheet hash")
    md_path = json_path.with_suffix(".md")
    if not md_path.is_file():
        raise FileNotFoundError("Review sheet Markdown not found")
    approved, groups = _approved_ids(md_path.read_text(encoding="utf-8"))
    group_ids, overrides = _group_approvals(groups, sidecar["rows"])
    approved |= group_ids
    base = (base_url or sidecar.get("base_url") or "").rstrip("/")
    if approved and not base.startswith(("http://", "https://")):
        raise ValueError("base_url is required when the spec declares no server")
    auth = _auth_config(auth_env, auth_type, auth_header,
                        username_env)
    inventory = _inspect(parse_document(text), base_doc)
    catalog = _plan(inventory)
    ops = {(op["method"], op["path"]): op
           for op in inventory["operations"]}
    contexts = {}
    items, skipped, invalid = [], 0, []
    for row in sidecar["rows"]:
        if row["id"] not in approved:
            skipped += 1
            continue
        status = overrides.get(row["id"], row.get("expected_status"))
        if status is None:
            invalid.append({"id": row["id"], "reason": "no expected status"})
            continue
        if auth and row.get("requires_auth", True):
            row = {**row, **auth}
        items.append({
            "scenario_id": row["id"],
            "name": "review_" + row["id"].lower().replace("-", "_"),
            "steps": _steps_for_row(row, base, status, ops, contexts,
                                    auth, allow_mutations)})
    result = generate_catalog_features(str(root), items, catalog,
                                       spec_hash, allow_mutations)
    return {"created": result["created"], "generated": result["generated"],
            "skipped": skipped, "invalid": invalid + result["invalid"],
            "approved": len(approved),
            "chained": sum(1 for item in items
                           if len(item["steps"]) > 1)}
