"""Load OpenAPI/Swagger documents from text, a URL, or a local file.

Exactly one source is accepted: inline ``content``, ``document_url``
(http/https, fetched with the same proxy/CA policy as API requests), or
``document_path`` (a local file). External ``$ref`` values resolve
relative to the URL/path base; inline content has no base, so external
references in it are reported with a clear reason instead of failing
cryptically. Local file references are confined to the root document's
directory tree.
"""
import re
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

import yaml

from .media import is_supported_media_type
from .validation import json_pointer

MAX_DOCUMENT_BYTES = 20_000_000
MAX_EXTERNAL_FILES = 50
_SURROGATE = re.compile("[\ud800-\udfff]")
_SURROGATE_PAIR = re.compile(
    "[\ud800-\udbff][\udc00-\udfff]|[\ud800-\udfff]")


def _clean_text(text):
    def replace(match):
        value = match.group(0)
        if len(value) == 2:  # valid pair -> the intended character
            return chr(0x10000 + ((ord(value[0]) - 0xD800) << 10)
                       + ord(value[1]) - 0xDC00)
        return "\ufffd"  # lone surrogate
    return _SURROGATE_PAIR.sub(replace, text)


def sanitise(value):
    """Combine valid surrogate pairs, replace lone surrogates with U+FFFD.

    Real-world specs (e.g. Twilio) contain lone surrogates that crash
    UTF-8/JSON serialisation. Returns the value unchanged when clean.
    """
    if isinstance(value, str):
        return _clean_text(value) if _SURROGATE.search(value) else value
    if not isinstance(value, (dict, list)):
        return value
    # Iterative scan first: the common clean case costs no copy, and
    # deeply nested documents cannot exhaust the recursion limit.
    stack, seen = [value], set()
    dirty = False
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            dirty = dirty or bool(_SURROGATE.search(node))
        elif isinstance(node, (dict, list)) and id(node) not in seen:
            seen.add(id(node))
            if isinstance(node, dict):
                stack.extend(node.keys())
                stack.extend(node.values())
            else:
                stack.extend(node)
    if not dirty:
        return value
    copies, order, stack = {}, [], [value]
    while stack:
        node = stack.pop()
        if not isinstance(node, (dict, list)) or id(node) in copies:
            continue
        copies[id(node)] = {} if isinstance(node, dict) else [None] * len(node)
        order.append(node)
        stack.extend(node.values() if isinstance(node, dict) else node)
    for node in reversed(order):
        copy = copies[id(node)]
        if isinstance(node, dict):
            for key, item in node.items():
                copy[sanitise(key)] = copies.get(id(item)) \
                    if isinstance(item, (dict, list)) else sanitise(item)
        else:
            for index, item in enumerate(node):
                copy[index] = copies.get(id(item)) \
                    if isinstance(item, (dict, list)) else sanitise(item)
    return copies[id(value)]


def _parse_yaml(content):
    """Parse JSON/YAML text (any shape) with size and alias guards."""
    if not isinstance(content, str):
        raise ValueError("Document must be text")
    if len(content.encode("utf-8", "surrogatepass")) > MAX_DOCUMENT_BYTES:
        raise ValueError("Document must be text up to 20 MB")
    content = sanitise(content)
    # Reject aliases before construction to avoid recursive or expanding
    # YAML graphs. JSON text cannot contain anchors, so skip the scan.
    if not content.lstrip().startswith("{") and ("&" in content or "*" in content):
        if any(isinstance(token, (yaml.tokens.AliasToken, yaml.tokens.AnchorToken))
               for token in yaml.scan(content)):
            raise ValueError("YAML anchors and aliases are unsupported")
    return sanitise(yaml.safe_load(content))


def parse_document(content: str) -> dict:
    document = _parse_yaml(content)
    if not isinstance(document, dict):
        raise ValueError("API document must be a mapping")
    version = document.get("openapi")
    if not (isinstance(version, str) and version.startswith("3.")
            or document.get("swagger") == "2.0"):
        raise ValueError("Only OpenAPI 3.x and Swagger 2.0 are supported")
    if not isinstance(document.get("paths"), dict):
        raise ValueError("Document requires a paths mapping")
    return document


def _fetch_text(url):
    """Fetch a document over http/https, size-capped while streaming.

    Reuses APIClient so RESTBEHAVE_PROXY / RESTBEHAVE_TRUST_ENV /
    RESTBEHAVE_CA_BUNDLE are honoured exactly as for API requests.
    Returns (text, final_url) so relative refs use the redirect target.
    """
    from .http import APIClient

    parsed = urlsplit(url)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None):
        raise ValueError("document_url must be an http or https URL "
                         "without embedded credentials")
    client = APIClient()
    try:
        client._session.max_redirects = 5
        with client._session.get(
                url, stream=True, timeout=30,
                headers={"Accept": "application/json, application/yaml, "
                                   "text/yaml, */*"},
                proxies=client.proxies_for(url)) as response:
            if response.status_code != 200:
                raise ValueError(
                    f"Fetching document_url failed with HTTP "
                    f"{response.status_code}: {url}")
            final = response.url or url
            if urlsplit(final).scheme not in {"http", "https"}:
                raise ValueError("document_url redirected to a non-http URL")
            data = bytearray()
            for chunk in response.iter_content(65536):
                data.extend(chunk)
                if len(data) > MAX_DOCUMENT_BYTES:
                    raise ValueError("Document must be text up to 20 MB")
    except ValueError:
        raise
    except Exception as exc:  # requests errors: report type, not internals
        raise ValueError(
            f"Fetching document_url failed ({type(exc).__name__}): {url}"
        ) from None
    finally:
        client._session.close()
    return bytes(data).decode("utf-8-sig", "replace"), final


def _read_text(path):
    path = Path(path).expanduser()
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError):
        raise ValueError(f"document_path does not exist: {path}") from None
    if not resolved.is_file():
        raise ValueError(f"document_path is not a file: {path}")
    if resolved.stat().st_size > MAX_DOCUMENT_BYTES:
        raise ValueError("Document must be text up to 20 MB")
    return resolved.read_bytes().decode("utf-8-sig", "replace"), resolved


def load_document(content=None, document_url=None, document_path=None):
    """Return (text, base) for exactly one document source.

    ``base`` is None for inline content, ``("url", final_url)`` or
    ``("path", resolved_path)``; it anchors external ``$ref`` values.
    """
    sources = [name for name, value in (("content", content),
                                        ("document_url", document_url),
                                        ("document_path", document_path))
               if value is not None]
    if len(sources) != 1:
        raise ValueError("Provide exactly one of content, document_url "
                         "or document_path")
    if content is not None:
        if not isinstance(content, str):
            raise ValueError("Document must be text")
        return content, None
    if document_url is not None:
        if not isinstance(document_url, str):
            raise ValueError("document_url must be text")
        text, final = _fetch_text(document_url)
        return text, ("url", final)
    if not isinstance(document_path, str):
        raise ValueError("document_path must be text")
    text, resolved = _read_text(document_path)
    return text, ("path", resolved)


class _Resolver:
    """Resolve local and external $refs with caching and hard limits."""

    def __init__(self, base=None):
        self.base = base
        self.cache = {}       # external file key -> parsed document
        self.resolved = {}    # (document key, fragment) -> resolved target
        self.truncated = {}   # ref (or None for plain nesting) -> count
        self.root_dir = (base[1].parent if base and base[0] == "path"
                         else None)

    def _note_truncated(self, ref):
        self.truncated[ref] = self.truncated.get(ref, 0) + 1

    def _load_external(self, key, ref):
        if key in self.cache:
            return self.cache[key]
        if len(self.cache) >= MAX_EXTERNAL_FILES:
            raise ValueError(
                f"External $ref limit exceeded ({MAX_EXTERNAL_FILES} "
                f"files) at {ref!r}")
        try:
            if key[0] == "url":
                text, _final = _fetch_text(key[1])
            else:
                text, _path = _read_text(key[1])
            document = _parse_yaml(text)
        except ValueError as exc:
            raise ValueError(
                f"Cannot resolve external $ref {ref!r}: {exc}") from None
        self.cache[key] = document
        return document

    def _external_key(self, file_part, base, ref):
        """Map a $ref file part to a cache key + new base, or explain."""
        scheme = urlsplit(file_part).scheme.lower()
        if scheme in {"http", "https"}:
            if base is None:
                raise ValueError(
                    f"External $ref {ref!r} cannot be resolved from "
                    "inline content: pass document_url or document_path "
                    "so references have a base")
            return ("url", file_part)
        if scheme:
            raise ValueError(
                f"External $ref {ref!r} uses unsupported scheme "
                f"{scheme!r}; use a relative path or http(s) URL")
        if base is None:
            raise ValueError(
                f"External $ref {ref!r} cannot be resolved from inline "
                "content: pass document_url or document_path so "
                "references resolve relative to the document")
        if base[0] == "url":
            joined = urljoin(base[1], file_part)
            if urlsplit(joined).scheme not in {"http", "https"}:
                raise ValueError(f"External $ref {ref!r} is not http(s)")
            return ("url", joined)
        target = (base[1].parent / unquote(file_part)).resolve()
        if not target.is_relative_to(self.root_dir):
            raise ValueError(
                f"External $ref {ref!r} resolves outside the root "
                f"document directory ({self.root_dir}); local references "
                "are confined to that tree")
        return ("path", target)


def _shallow_placeholder(value):
    """Permissive stand-in for a node beyond the depth limit.

    Scalar entries (type, title, description, enum/required lists of
    scalars, ...) survive; nested mappings/sequences are dropped, so
    a truncated schema accepts anything below that point instead of
    failing the whole path. Never recurses.
    """
    if isinstance(value, dict):
        return {key: item for key, item in value.items()
                if key != "$ref" and (not isinstance(item, (dict, list))
                                      or (isinstance(item, list) and all(
                                          not isinstance(entry, (dict, list))
                                          for entry in item)))}
    if isinstance(value, list):
        return [item if not isinstance(item, (dict, list))
                else {} if isinstance(item, dict) else []
                for item in value]
    return value


def resolve_local(document: dict, value, stack=(), depth=0,
                  _resolver=None, _base=None):
    """Resolve $refs (local, and external when a base is known).

    A $ref that recurses (already on the resolution stack, as in
    self-referencing schemas such as a category tree) or that sits
    beyond the depth limit truncates that one occurrence to a
    permissive ``{}`` placeholder, with any sibling keys (title,
    description, ...) merged over it, instead of failing the whole
    path. The placeholder itself is never memoised; completed
    expansions are, so shared schemas in large documents (Stripe,
    GitHub) are still expanded only once even though they contain
    truncated occurrences inside them.
    """
    resolver = _resolver if _resolver is not None else _Resolver(_base)
    base = _base if _base is not None else resolver.base
    if depth > 60 and "$ref" not in (value if isinstance(value, dict)
                                     else {}):
        if isinstance(value, (dict, list)):
            resolver._note_truncated(None)
        return _shallow_placeholder(value)
    if isinstance(value, list):
        return [resolve_local(document, item, stack, depth + 1, resolver, base)
                for item in value]
    if not isinstance(value, dict):
        return value
    if "$ref" not in value:
        return {key: resolve_local(document, item, stack, depth + 1,
                                   resolver, base)
                for key, item in value.items()}
    ref = value["$ref"]
    if not isinstance(ref, str) or not ref:
        raise ValueError("$ref must be a non-empty string")
    file_part, _, fragment = ref.partition("#")
    fragment = unquote(fragment)
    if fragment and not fragment.startswith("/"):
        raise ValueError(
            f"Only JSON Pointer $ref fragments are supported: {ref!r}")
    siblings = {k: v for k, v in value.items() if k != "$ref"}
    if depth > 60:
        # Too deep to expand: truncate this occurrence without even
        # loading its target; siblings merge over the placeholder.
        resolver._note_truncated(ref)
        return {key: resolve_local(document, sibling, stack, depth + 1,
                                   resolver, base)
                for key, sibling in siblings.items()}
    if file_part:
        key = resolver._external_key(file_part, base, ref)
        target_document = resolver._load_external(key, ref)
        target_base = key
    else:
        target_document, target_base = document, base
        key = base if base is not None else ("inline", id(document))
    stack_key = (key, fragment)
    if stack_key in stack:
        # Recursive occurrence: permissive placeholder, siblings
        # merged over it below. Never memoised under stack_key, or a
        # later top-level use would inherit the empty placeholder.
        resolver._note_truncated(ref)
        resolved = {}
    elif stack_key in resolver.resolved and len(value) == 1:
        return resolver.resolved[stack_key]
    else:
        try:
            target = json_pointer(target_document, fragment) if fragment \
                else target_document
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise ValueError(
                f"Cannot resolve $ref {ref!r}: {type(exc).__name__}"
            ) from None
        resolved = resolve_local(target_document, target,
                                 stack + (stack_key,), depth + 1, resolver,
                                 target_base)
    if not siblings:
        if stack_key not in stack:
            resolver.resolved[stack_key] = resolved
        return resolved
    # Real-world specs (e.g. Swagger Petstore) put harmless hints such
    # as "xml" or "description" next to $ref. Merge them over the
    # resolved target (or the truncation placeholder), as OpenAPI 3.1
    # defines, instead of rejecting the whole path.
    if not isinstance(resolved, dict):
        raise ValueError("Reference siblings require manual review")
    merged = dict(resolved)
    for sibling_key, sibling in siblings.items():
        merged[sibling_key] = resolve_local(document, sibling, stack,
                                            depth + 1, resolver, base)
    return merged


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


def _inspect(doc, base=None):
    resolver = _Resolver(base)
    operations, issues, unresolved = [], [], []
    paths = doc["paths"]
    if "$ref" in paths:
        try:
            paths = resolve_local(doc, paths, _resolver=resolver, _base=base)
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            issues.append(f"paths: unresolved ({exc})")
            paths = {}
        if not isinstance(paths, dict):
            issues.append("paths: unresolved (not a mapping)")
            paths = {}
    for path, raw in paths.items():
        if not isinstance(path, str) or not path.startswith("/") \
                or not isinstance(raw, dict):
            issues.append("Unsupported path entry")
            continue
        try:
            item = resolve_local(doc, raw, _resolver=resolver, _base=base)
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            unresolved.append((path, str(exc)))
            continue
        if not isinstance(item, dict):
            unresolved.append((path, "path item is not a mapping"))
            continue
        for method in ("get", "put", "post", "delete", "patch", "head",
                       "options", "trace"):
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
            security = op["security"] if "security" in op \
                else doc.get("security", [])
            operations.append({"method": method.upper(), "path": path,
                "form_data_parameters": form_params,
                "operation_id": op.get("operationId"),
                "parameters": list(params.values()),
                "request_body": op.get("requestBody"),
                "responses": op.get("responses", {}),
                "security": security if isinstance(security, list) else [],
                "servers": op.get("servers", item.get("servers",
                                                     doc.get("servers", []))),
                "consumes": op.get("consumes", doc.get("consumes", [])),
                "produces": op.get("produces", doc.get("produces", []))})
    for operation in operations:
        operation["media_issues"] = media_issues(operation)
        issues.extend(f'{operation["method"]} {operation["path"]}: {issue}'
                      for issue in operation["media_issues"])
    # Collapse repeated unresolved-path reasons: one clear line with the
    # reason beats hundreds of near-identical cryptic issues.
    by_reason = {}
    for path, reason in unresolved:
        # Group by the reason with per-file details normalised away, so
        # a multi-file spec missing its tree yields one clear line.
        key = re.sub(r"'[^']*'", "'...'", reason)
        key = re.sub(r"/[^\s:]+", "/...", key)
        by_reason.setdefault(key, []).append((path, reason))
    for group in by_reason.values():
        if len(group) <= 5:
            issues.extend(f"{path}: unresolved path: {reason}"
                          for path, reason in group)
        else:
            issues.append(f"{len(group)} paths unresolved "
                          f"(e.g. {group[0][0]}): {group[0][1]}")
    if resolver.truncated:
        # One collapsed line: recursive/deep occurrences became
        # permissive placeholders, so operations survive but schema
        # validation below those points asserts nothing.
        refs = [ref for ref in resolver.truncated if ref]
        total = sum(resolver.truncated.values())
        example = f" (e.g. {refs[0]!r})" if refs else ""
        issues.append(
            f"Recursive or overly deep $refs truncated to permissive "
            f"placeholders: {total} occurrence(s){example}; operations "
            f"are kept, nested schema beyond those points is not "
            f"validated")
    if len(issues) > 200:
        issues = issues[:200] + [f"... and {len(issues) - 200} more issues"]
    info = doc.get("info") if isinstance(doc.get("info"), dict) else {}
    components = doc.get("components") \
        if isinstance(doc.get("components"), dict) else {}
    return {"version": doc.get("openapi", doc.get("swagger")),
            "title": info.get("title"),
            "operation_count": len(operations),
            "methods": sorted({op["method"] for op in operations}),
            "operations": operations, "issues": issues,
            "swagger_host": doc.get("host"),
            "swagger_base_path": doc.get("basePath"),
            "swagger_schemes": doc.get("schemes", []),
            "security_schemes": components.get(
                "securitySchemes", doc.get("securityDefinitions", {}))}


def inspect_document(content=None, document_url=None, document_path=None):
    """Inventory operations and preserve documented constraints for planning.

    Accepts exactly one of content / document_url / document_path.
    """
    text, base = load_document(content, document_url, document_path)
    return _inspect(parse_document(text), base)
