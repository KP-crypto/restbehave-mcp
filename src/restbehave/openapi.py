"""Load approved client-supplied OpenAPI or Swagger documents without network I/O."""
import yaml
from .media import classify_media_type, is_supported_media_type
from .validation import json_pointer

def parse_document(content: str) -> dict:
    if not isinstance(content, str) or len(content.encode("utf-8")) > 2_000_000:
        raise ValueError("Document must be text up to 2 MB")
    # Reject aliases before construction to avoid recursive or expanding YAML graphs.
    if any(isinstance(token, (yaml.tokens.AliasToken, yaml.tokens.AnchorToken))
           for token in yaml.scan(content)):
        raise ValueError("YAML anchors and aliases are unsupported")
    document = yaml.safe_load(content)
    if not isinstance(document, dict):
        raise ValueError("API document must be a mapping")
    version = document.get("openapi")
    if not (isinstance(version, str) and version.startswith("3.")
            or document.get("swagger") == "2.0"):
        raise ValueError("Only OpenAPI 3.x and Swagger 2.0 are supported")
    if not isinstance(document.get("paths"), dict):
        raise ValueError("Document requires a paths mapping")
    return document

def resolve_local(document: dict, value, stack=(), depth=0):
    """Resolve local JSON Pointer references; reject cycles and external references."""
    if depth > 60:
        raise ValueError("Reference or document nesting limit exceeded")
    if isinstance(value, list):
        return [resolve_local(document, item, stack, depth+1) for item in value]
    if not isinstance(value, dict):
        return value
    if "$ref" in value:
        ref = value["$ref"]
        if not isinstance(ref, str) or not ref.startswith("#/"):
            raise ValueError("Only local JSON Pointer references are supported")
        if ref in stack:
            raise ValueError("Recursive references require manual review")
        target = json_pointer(document, ref[1:])
        resolved = resolve_local(document, target, stack+(ref,), depth+1)
        siblings = {k: v for k, v in value.items() if k != "$ref"}
        if not siblings:
            return resolved
        # Real-world specs (e.g. Swagger Petstore) put harmless hints such
        # as "xml" or "description" next to $ref. Merge them over the
        # resolved target, as OpenAPI 3.1 defines, instead of rejecting
        # the whole path.
        if not isinstance(resolved, dict):
            raise ValueError("Reference siblings require manual review")
        merged = dict(resolved)
        for key, sibling in siblings.items():
            merged[key] = resolve_local(document, sibling, stack, depth+1)
        return merged
    return {key: resolve_local(document, item, stack, depth+1)
            for key, item in value.items()}

def media_issues(operation):
    """Report unsupported representations without silently discarding operations."""
    issues = []
    def inspect(label, values):
        for value in values:
            if not is_supported_media_type(value):
                issues.append(f"{label}: unsupported media type {value}")
    inspect("request", operation["consumes"])
    inspect("response", operation["produces"])
    body = operation["request_body"]
    if isinstance(body, dict):
        inspect("request", body.get("content", {}))
    for status, response in operation["responses"].items():
        if isinstance(response, dict):
            inspect(f"response {status}", response.get("content", {}))
    for parameter in operation["parameters"]:
        # Swagger formData is supported via form/multipart body types;
        # it is recorded on the operation, not flagged as an issue.
        inspect("parameter", parameter.get("content", {}))
    if operation["method"] == "TRACE":
        issues.append("TRACE is unsupported")
    return issues


def inspect_document(content: str) -> dict:
    """Inventory operations and preserve documented constraints for later planning."""
    doc = parse_document(content)
    operations, issues = [], []
    for path, raw in doc["paths"].items():
        if not isinstance(path, str) or not path.startswith("/") or not isinstance(raw, dict):
            issues.append("Unsupported path entry")
            continue
        try:
            item = resolve_local(doc, raw)
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            issues.append(f"{path}: unresolved path ({type(exc).__name__})")
            continue
        for method in ("get", "put", "post", "delete", "patch", "head", "options", "trace"):
            if method not in item:
                continue
            op = item[method]
            if not isinstance(op, dict):
                issues.append(f"{method.upper()} {path}: invalid operation")
                continue
            params = {}
            for param in item.get("parameters", []) + op.get("parameters", []):
                if isinstance(param, dict) and "name" in param and "in" in param:
                    params[(param["in"], param["name"])] = param
            form_params = [p["name"] for p in params.values()
                           if isinstance(p, dict) and p.get("in") == "formData"]
            operations.append({"method": method.upper(), "path": path,
                "form_data_parameters": form_params,
                "operation_id": op.get("operationId"), "parameters": list(params.values()),
                "request_body": op.get("requestBody"), "responses": op.get("responses", {}),
                "security": op.get("security", doc.get("security", [])),
                "servers": op.get("servers", item.get("servers", doc.get("servers", []))),
                "consumes": op.get("consumes", doc.get("consumes", [])),
                "produces": op.get("produces", doc.get("produces", []))})
    for operation in operations:
        operation["media_issues"] = media_issues(operation)
        issues.extend(f'{operation["method"]} {operation["path"]}: {issue}'
                      for issue in operation["media_issues"])
    return {"version": doc.get("openapi", doc.get("swagger")), "operations": operations,
            "issues": issues, "swagger_host": doc.get("host"),
            "swagger_base_path": doc.get("basePath"), "swagger_schemes": doc.get("schemes", []),
            "security_schemes": doc.get("components", {}).get("securitySchemes", doc.get("securityDefinitions", {}))}
