"""Deterministic review catalog; never infer error status from a constraint."""
from collections import Counter

from .openapi import _inspect, check_detail, load_document, parse_document

def _boundary_candidates(schema, key):
    """Return bounded review candidates, not assertions or complete fixtures."""
    value = schema[key]
    if key in {"minLength", "maxLength", "minItems", "maxItems"}:
        if type(value) is not int or value < 0:
            return []
        # Represent lengths rather than allocating potentially enormous fixtures.
        return [{"length": n} for n in (value - 1, value, value + 1) if n >= 0]
    if type(value) is bool:
        # OpenAPI 3.0 / Swagger use boolean exclusivity with minimum/maximum.
        return []
    if type(value) not in (int, float):
        return []
    import math
    if isinstance(value, float) and not math.isfinite(value):
        return []
    if schema.get("type") == "integer":
        lower, upper = math.ceil(value) - 1, math.floor(value) + 1
        return sorted({lower, upper, *([int(value)] if value == int(value) else [])})
    if schema.get("type") == "number":
        try:
            center = float(value)
            candidates = [math.nextafter(center, -math.inf), center,
                          math.nextafter(center, math.inf)]
            return sorted({n for n in candidates if math.isfinite(n)})
        except OverflowError:
            return []
    return []


def _cases(schema, location, name, required):
    if not isinstance(schema, dict):
        return
    if required:
        yield ("required", location, name, "omit")
    else:
        yield ("optional", location, name, "omit")
    if schema.get("type"):
        yield ("type", location, name, {"documented_type": schema["type"]})
    if "enum" in schema:
        yield ("enum", location, name, {"allowed": schema["enum"]})
    for key in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum",
                "minLength", "maxLength", "minItems", "maxItems"):
        if key in schema:
            yield ("boundary", location, name, {"constraint": key, "value": schema[key],
                    "candidates": _boundary_candidates(schema, key)})

def _walk_schema(schema, location, pointer, required, issues, context, depth=0):
    """Inventory nested constraints using escaped JSON Pointer paths.

    Array item paths use a wildcard and require a concrete fixture before execution.
    """
    if not isinstance(schema, dict):
        issues.append(f"{context}: unsupported schema at {pointer}")
        return
    if depth > 40:
        issues.append(f"{context}: schema depth limit at {pointer}")
        return
    yield from _cases(schema, location, pointer, required)
    if any(key in schema for key in ("oneOf", "anyOf", "allOf", "not", "if", "dependentSchemas")):
        issues.append(f"{context}: composed or conditional schema at {pointer} requires review")
    properties = schema.get("properties", {})
    required_names = schema.get("required", [])
    if not isinstance(properties, dict) or not isinstance(required_names, list):
        issues.append(f"{context}: invalid properties or required at {pointer}")
        return
    for name, prop in properties.items():
        if not isinstance(name, str):
            issues.append(f"{context}: non-string property at {pointer}")
            continue
        if isinstance(prop, dict) and prop.get("readOnly") is True:
            continue
        escaped = name.replace("~", "~0").replace("/", "~1")
        yield from _walk_schema(prop, location, pointer + "/" + escaped,
                                name in required_names, issues, context, depth+1)
    if "items" in schema:
        items = schema["items"]
        if isinstance(items, dict):
            yield from _walk_schema(items, location, pointer + "/*", False,
                                    issues, context, depth+1)
        else:
            issues.append(f"{context}: unsupported array items at {pointer}")

def plan_document(content=None, document_url=None, document_path=None,
                  detail="summary") -> dict:
    """Produce review-only scenarios with explicit traceability and
    unresolved expectations. Exactly one document source is accepted.

    ``detail="summary"`` (default) replaces each schema scenario's
    embedded expanded schema with a shallow schema summary, so a
    large spec's catalog stays a bounded response instead of
    duplicating shared schemas per scenario; ``detail="full"``
    returns the complete catalog including full schemas.
    """
    check_detail(detail)
    text, base = load_document(content, document_url, document_path)
    catalog = _plan(_inspect(parse_document(text), base))
    return catalog if detail == "full" else summarise_catalog(catalog)


def _schema_summary(schema):
    """Shallow description of a schema; never embeds nested schemas."""
    if not isinstance(schema, dict):
        return {}
    summary = {}
    if schema.get("type"):
        summary["type"] = schema["type"]
    properties = schema.get("properties")
    if isinstance(properties, dict):
        summary["property_count"] = len(properties)
        summary["properties"] = sorted(properties)[:100]
    if isinstance(schema.get("required"), list):
        summary["required"] = schema["required"][:100]
    for key in ("allOf", "anyOf", "oneOf"):
        if isinstance(schema.get(key), list):
            summary[key] = len(schema[key])
    if isinstance(schema.get("items"), dict) \
            and schema["items"].get("type"):
        summary["items_type"] = schema["items"]["type"]
    return summary


def summarise_catalog(catalog):
    """Bounded-size view of a catalog; see plan_document."""
    scenarios = []
    for scenario in catalog["scenarios"]:
        change = scenario["change"]
        if isinstance(change, dict) and "schema" in change:
            change = {"media_type": change.get("media_type"),
                      "schema_summary": _schema_summary(change["schema"])}
        elif isinstance(change, dict) \
                and isinstance(change.get("allowed"), list) \
                and len(change["allowed"]) > 50:
            change = {"allowed": change["allowed"][:50],
                      "allowed_count": len(change["allowed"])}
        scenarios.append({**scenario, "change": change})
    return {**catalog, "scenarios": scenarios,
            "category_counts": dict(Counter(
                scenario["category"] for scenario in scenarios)),
            "detail": "summary"}


def _plan(inventory) -> dict:
    """Build the catalog from an existing inventory (no re-parse)."""
    catalog = []
    issues = list(inventory["issues"])
    for op in inventory["operations"]:
        method, path = op["method"], op["path"]
        source = {"method": method, "path": path, "operation_id": op["operation_id"]}
        responses = op["responses"]
        if not isinstance(responses, dict):
            issues.append(f"{method} {path}: invalid responses")
            responses = {}
        def add(category, location, name, change, status=None):
            catalog.append({"id": f"SC-{len(catalog)+1:05d}", "source": source,
                            "category": category, "location": location, "name": name,
                            "change": change, "expected_status": status,
                            "review_required": True})
        for status, response in sorted(responses.items(), key=lambda pair: str(pair[0])):
            status = str(status)
            if len(status) == 3 and status.isascii() and status.isdigit() and 100 <= int(status) <= 599:
                add("positive" if status.startswith("2") else "status",
                    "response", status, "provide matching request fixture", int(status))
            else:
                add("status", "response", status, "resolve response range or default")
            if isinstance(response, dict):
                schemas = []
                if isinstance(response.get("schema"), dict):
                    schemas.append(("swagger", response["schema"]))
                media = response.get("content", {})
                if isinstance(media, dict):
                    for mime, entry in media.items():
                        if isinstance(entry, dict) and isinstance(entry.get("schema"), dict):
                            schemas.append((mime, entry["schema"]))
                for mime, schema in schemas:
                    add("schema", "response", status, {"media_type": mime, "schema": schema},
                        int(status) if status.isascii() and status.isdigit() and len(status)==3 and 100<=int(status)<=599 else None)
        for param in op["parameters"]:
            schema = param.get("schema", param)
            for case in _cases(schema, param["in"], param["name"], param.get("required", False)):
                add(*case)
        body = op.get("request_body")
        if isinstance(body, dict):
            add("required" if body.get("required") else "optional", "body", "$", "omit")
            media = body.get("content", {})
            if isinstance(media, dict):
                for mime, entry in media.items():
                    schema = entry.get("schema", {}) if isinstance(entry, dict) else {}
                    if not isinstance(schema, dict):
                        continue
                    for case in _walk_schema(schema, f"body:{mime}", "$",
                                             bool(body.get("required")), issues, f"{method} {path}"):
                        # Whole-body omission is already catalogued above.
                        if case[2] == "$" and case[0] in {"required", "optional"}:
                            continue
                        add(*case)
        for param in op["parameters"]:
            if param.get("in") == "body" and isinstance(param.get("schema"), dict):
                for case in _walk_schema(param["schema"], "body:swagger", "$",
                                         bool(param.get("required")), issues, f"{method} {path}"):
                    add(*case)
        if op["security"] and {} not in op["security"]:
            add("auth", "security", "credentials", "omit or invalidate authorized test credentials")
    # A large spec can produce an issue per composed schema node;
    # dedupe and cap like the inventory does, with the count kept.
    deduped = list(dict.fromkeys(issues))
    if len(deduped) > 200:
        deduped = deduped[:200] + [f"... and {len(deduped) - 200} more issues"]
    return {"scenarios": catalog, "issues": deduped, "executable": False,
            "operation_count": len(inventory["operations"]),
            "scenario_count": len(catalog),
            "note": "Review fixtures and expected outcomes before execution; constraint violations have no inferred status."}
