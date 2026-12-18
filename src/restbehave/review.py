"""Split catalog: straightforward scenarios run directly; review the rest.

Known-outcome scenarios (positive, and application/json schema) have
their expected result declared in the specification, so the framework
generates them directly. Only unknown-outcome scenarios go in the
review sheet, where Markdown checkboxes are the source of truth for
approval and proposed statuses are labelled proposals, never facts.
"""
import copy
import hashlib
import json
import re
from collections import Counter, OrderedDict
from pathlib import Path

from .media import classify_media_type
from .openapi import inspect_document, parse_document, resolve_local
from .planning import plan_document
from .workspace import workspace_path

PROPOSED_STATUS = {"required": 400, "type": 400, "enum": 400, "boundary": 400}
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")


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
        fmt = schema.get("format", "")
        return {"date-time": "2026-01-01T00:00:00Z", "date": "2026-01-01",
                "email": "test@example.com", "uri": "https://example.com/",
                "uuid": "00000000-0000-4000-8000-000000000000"}.get(fmt, "test")
    for key in ("allOf", "anyOf", "oneOf"):
        if schema.get(key):
            return _example(schema[key][0], depth + 1)
    return None


def _request_schema(op):
    """Return (body_type, schema) for an operation's request body."""
    body = op.get("request_body")
    if isinstance(body, dict):
        content = body.get("content", {})
        if isinstance(content, dict):
            for mime, entry in content.items():
                kind = classify_media_type(mime)
                if kind in {"json", "xml", "form", "multipart"} and isinstance(entry, dict):
                    return kind, entry.get("schema", {})
    for param in op.get("parameters", []):
        if param.get("in") == "body" and isinstance(param.get("schema"), dict):
            consumes = op.get("consumes") or ["application/json"]
            kind = classify_media_type(consumes[0])
            return (kind if kind in {"json", "xml"} else "json"), param["schema"]
    if op.get("form_data_parameters"):
        return "multipart", {}
    return "json", {}


def _pointer_parts(name):
    if not isinstance(name, str) or not name.startswith("$/"):
        return []
    return [p.replace("~1", "/").replace("~0", "~") for p in name[2:].split("/")]


def _apply_mutation(fixture, scenario):
    """Apply the scenario's single mutation to a copy of the fixture."""
    category, change = scenario["category"], scenario["change"]
    parts = _pointer_parts(scenario["name"])
    if not parts or not isinstance(fixture, dict):
        return fixture
    target = fixture
    for part in parts[:-1]:
        if part == "*":
            if isinstance(target, list) and target:
                target = target[0]
            continue
        if not isinstance(target, dict) or part not in target:
            return fixture
        target = target[part]
    last = parts[-1]
    if isinstance(target, list):
        if not target:
            return fixture
        target = target[0]
    if not isinstance(target, dict):
        return fixture
    if category in {"required", "optional"}:
        target.pop(last, None)
    elif category == "type":
        documented = change.get("documented_type") if isinstance(change, dict) else None
        target[last] = "wrong-type" if documented != "string" else 12345
    elif category == "enum":
        target[last] = "__invalid_enum_value__"
    elif category == "boundary" and isinstance(change, dict):
        candidates = change.get("candidates") or []
        if candidates and isinstance(candidates[0], (int, float)):
            target[last] = candidates[0]
    return fixture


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
        return f"Response matches schema ({mime})"
    if category == "required":
        return f"Missing required field: {field}"
    if category == "optional":
        return f"Optional field omitted: {field}"
    if category == "type":
        documented = change.get("documented_type", "?") if isinstance(change, dict) else "?"
        return f"{field} sent with wrong type (documented: {documented})"
    if category == "enum":
        allowed = change.get("allowed", []) if isinstance(change, dict) else []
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


def _known_outcome(scenario):
    """Outcome declared in the spec: positive and schema scenarios.

    Schema scenarios never go in the review sheet: the spec declares
    both the status and the response shape, so there is nothing for a
    reviewer to decide.
    """
    return scenario["category"] in ("positive", "schema")


def _is_json_schema(scenario):
    if scenario["category"] != "schema" or not isinstance(scenario["change"], dict):
        return False
    mime = scenario["change"].get("media_type", "")
    return mime.split(";")[0].strip().lower() == "application/json"


def _build_rows(content):
    """Return (title, spec_hash, base_url, known_rows, review_rows)."""
    doc = parse_document(content)
    inventory = inspect_document(content)
    catalog = plan_document(content)
    ops = {(op["method"], op["path"]): op for op in inventory["operations"]}
    title = doc.get("info", {}).get("title", "API")
    spec_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
    known, review = [], []
    for scenario in catalog["scenarios"]:
        op = ops.get((scenario["source"]["method"], scenario["source"]["path"]), {})
        body_type, schema = _request_schema(op)
        fixture = _apply_mutation(copy.deepcopy(_example(schema)), scenario) \
            if schema else None
        status, basis = _proposed_status(scenario, op)
        row = {
            "id": scenario["id"], "method": scenario["source"]["method"],
            "path": scenario["source"]["path"],
            "operation_id": scenario["source"].get("operation_id"),
            "category": scenario["category"],
            "description": _describe(scenario),
            "body_type": body_type, "fixture": fixture,
            "expected_status": status, "status_basis": basis,
            "approved": False,
            "response_schema": (scenario["change"].get("schema")
                                if scenario["category"] == "schema"
                                and isinstance(scenario["change"], dict) else None),
        }
        if scenario["category"] == "schema" and not _is_json_schema(scenario):
            # Duplicate declaration of the same response in another media
            # type (text/plain, text/json, ...). The JSON schema scenario
            # for this operation covers it; never send schema to review.
            row["response_schema"] = None
            row["duplicate_media"] = True
        (known if _known_outcome(scenario) else review).append(row)
    # Keep one schema scenario per operation+status, preferring JSON.
    seen, deduped = {}, []
    for row in known:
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
    return title, spec_hash, _base_url(inventory, doc), deduped, review


def _step_for_row(row, base, status):
    url = base + re.sub(r"\{[^}]+\}", "1", row["path"])
    step = {"name": f"{row['method']} {row['path']}", "method": row["method"],
            "url": url, "expected_status": status, "assertions": {}}
    if row["method"] in {"POST", "PUT", "PATCH"} and row.get("fixture") is not None:
        if row["body_type"] in {"form", "multipart"}:
            step["body_type"] = row["body_type"]
            step["form_fields"] = {k: v for k, v in row["fixture"].items()
                                   if isinstance(v, (str, int, float, bool))}
        elif row["body_type"] == "xml":
            step["body_type"] = "xml"
            step["body"] = row["fixture"] if isinstance(row["fixture"], str) \
                else json.dumps(row["fixture"])
        else:
            step["body"] = row["fixture"]
    if row.get("response_schema"):
        step["response_schema"] = row["response_schema"]
    return step


def generate_straightforward_features(workspace, content, base_url=None,
                                      allow_mutations=False):
    """Generate features for known-outcome scenarios; no review needed."""
    from .plan_features import generate_catalog_feature

    root = Path(workspace).resolve()
    _title, _hash, spec_base, known, _review = _build_rows(content)
    base = (base_url or spec_base or "").rstrip("/")
    if known and not base.startswith(("http://", "https://")):
        raise ValueError("base_url is required when the spec declares no server")
    created, invalid = [], []
    for row in known:
        name = "auto_" + row["id"].lower().replace("-", "_")
        try:
            result = generate_catalog_feature(
                str(root), content, row["id"], name,
                [_step_for_row(row, base, row["expected_status"])],
                allow_mutations=allow_mutations)
            created.extend(result["created"])
        except (ValueError, FileExistsError) as exc:
            invalid.append({"id": row["id"], "reason": str(exc)})
    return {"created": created,
            "generated": len([c for c in created if c.endswith(".feature")]),
            "invalid": invalid, "base_url": base or None}


def create_review_sheet(workspace, content, name="restbehave-review", overwrite=False):
    """Write review/<name>.md + .json for unknown-outcome scenarios only."""
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise ValueError("Use a simple sheet name")
    root = Path(workspace).resolve()
    md_rel, json_rel = f"review/{name}.md", f"review/{name}.json"
    md_path, json_path = workspace_path(root, md_rel), workspace_path(root, json_rel)
    if (md_path.exists() or json_path.exists()) and not overwrite:
        raise FileExistsError(
            "Review sheet already exists; it may contain approvals. "
            "Pass overwrite=true to replace it.")
    title, spec_hash, base_url, known, rows = _build_rows(content)
    counts = Counter(row["category"] for row in rows)
    lines = [f"# RESTBehave review — {title}", "",
             f"Spec SHA-256: `{spec_hash[:16]}…` · Review scenarios: {len(rows)} · Straightforward (generated directly, not listed): {len(known)}", "",
             "## Summary", "", "| Category | Count |", "|---|---:|"]
    lines += [f"| {k} | {v} |" for k, v in counts.most_common()]
    lines += ["", "## How to review", "",
              "All test cases declared in the OpenAPI/Swagger document (positive",
              "and schema scenarios) have already been written into the feature",
              "files by the framework — they are not listed here. This sheet",
              "contains only extra boundary and negative test cases. If you want",
              "any of them covered, tick **Approve** and confirm or update the",
              "expected result; approved rows will also be included in the",
              "feature files. You can also approve whole groups:",
              "", "Add a line like this anywhere outside a code block:", "", "```", "approve: required=400, type=400", "```", "",
              "Statuses marked *(proposed)* are suggestions only — change any you "
              "disagree with in the JSON sidecar. Rows marked *— decide —* need a "
              "status in the sidecar before they can run.", ""]
    groups = OrderedDict()
    for row in rows:
        groups.setdefault((row["method"], row["path"]), []).append(row)
    for (method, path), group in groups.items():
        lines += [f"## {method} {path} ({len(group)} scenarios)", "",
                  "| Approve | ID | Category | Scenario | Fixture | Expected status |",
                  "|---|---|---|---|---|---|"]
        for row in group:
            tick = "[ ]"
            fixture = ("`" + json.dumps(row["fixture"], separators=(",", ":"))
                       .replace("|", "\\|") + "`") if row["fixture"] is not None else "—"
            if row["expected_status"] is None:
                status = "— decide —"
            else:
                status = f"{row['expected_status']} ({row['status_basis']})"
            lines.append(f"| {tick} | {row['id']} | {row['category']} | "
                         f"{row['description']} | {fixture} | {status} |")
        lines.append("")
    sidecar = {"title": title, "spec_sha256": spec_hash,
               "base_url": base_url, "rows": rows}
    md_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.write_text("\n".join(lines), encoding="utf-8")
    json_path.write_text(json.dumps(sidecar, indent=2), encoding="utf-8")
    return {"created": [md_rel, json_rel], "scenarios": len(rows),
            "counts": dict(counts), "straightforward": len(known),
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


def generate_from_review_sheet(workspace, content,
                               sheet="review/restbehave-review.json",
                               allow_mutations=False, base_url=None):
    """Generate catalog features only for rows approved in the Markdown."""
    from .plan_features import generate_catalog_feature

    root = Path(workspace).resolve()
    json_path = workspace_path(root, sheet)
    if not json_path.is_file():
        raise FileNotFoundError("Review sheet sidecar not found")
    sidecar = json.loads(json_path.read_text(encoding="utf-8"))
    if sidecar.get("spec_sha256") != hashlib.sha256(content.encode("utf-8")).hexdigest():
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
    created, skipped, invalid = [], 0, []
    for row in sidecar["rows"]:
        if row["id"] not in approved:
            skipped += 1
            continue
        status = overrides.get(row["id"], row.get("expected_status"))
        if status is None:
            invalid.append({"id": row["id"], "reason": "no expected status"})
            continue
        step = _step_for_row(row, base, status)
        name = "review_" + row["id"].lower().replace("-", "_")
        try:
            result = generate_catalog_feature(
                str(root), content, row["id"], name, [step],
                allow_mutations=allow_mutations)
            created.extend(result["created"])
        except (ValueError, FileExistsError) as exc:
            invalid.append({"id": row["id"], "reason": str(exc)})
    return {"created": created, "generated": len(created) and
            len([c for c in created if c.endswith(".feature")]),
            "skipped": skipped, "invalid": invalid,
            "approved": len(approved)}
