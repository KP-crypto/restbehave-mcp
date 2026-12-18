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
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

import yaml

from .media import is_supported_media_type
from .validation import json_pointer

MAX_DOCUMENT_BYTES = 20_000_000
# Multi-file specs (e.g. DigitalOcean: 711 paths, each its own file,
# plus shared models) need far more than a token allowance. The file
# count and the total-bytes cap together bound the work; each file is
# still individually capped at MAX_DOCUMENT_BYTES while streaming.
MAX_EXTERNAL_FILES = 5000
MAX_EXTERNAL_TOTAL_BYTES = 64_000_000
# Measured against raw.githubusercontent.com through a proxy: 8
# workers fetched ~20 files/s, 32 workers ~12/s, and 64+ collapsed
# with failures. Latency-bound fetching saturates early.
MAX_EXTERNAL_WORKERS = 8
# External files fetched by URL are cached briefly across calls in
# this process, so inspect -> plan -> generate on a multi-file spec
# does not re-fetch thousands of files each time. The root document
# is always fetched fresh; only its external $ref files are cached.
EXTERNAL_CACHE_TTL_SECONDS = 300
EXTERNAL_CACHE_MAX_BYTES = 64_000_000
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


# Bound on constructed mapping/sequence entries while parsing one
# document. Anchors/aliases are supported (real multi-file specs such
# as DigitalOcean's use them), but merge-key expansion must not turn
# a small file into an unbounded graph: counting entries as they are
# constructed stops an expanding document during the parse, and a
# post-parse cycle check rejects recursive aliases.
MAX_PARSED_ENTRIES = 2_000_000


# The C loader parses the thousands of small YAML files in a
# multi-file spec several times faster; constructor overrides below
# still run in Python. Fall back to the pure-Python loader where
# libyaml is unavailable.
_SafeLoaderBase = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def _bounded_loader(base):
    class BoundedLoader(base):
        """SafeLoader that refuses to construct an unbounded graph."""

        def __init__(self, stream):
            super().__init__(stream)
            self._entries = 0

        def _count(self, amount):
            self._entries += amount
            if self._entries > MAX_PARSED_ENTRIES:
                raise ValueError(
                    "Document expands beyond the supported size "
                    f"({MAX_PARSED_ENTRIES} entries); simplify YAML "
                    "anchors/aliases or split the document")

        def construct_mapping(self, node, deep=False):
            result = super().construct_mapping(node, deep=deep)
            self._count(len(result))
            return result

        def construct_sequence(self, node, deep=False):
            result = super().construct_sequence(node, deep=deep)
            self._count(len(result))
            return result

    return BoundedLoader


_BoundedLoader = _bounded_loader(_SafeLoaderBase)
_BoundedLoaderPure = _bounded_loader(yaml.SafeLoader)


def _reject_cycles(document):
    """Reject recursive YAML aliases (a container containing itself)."""
    if not isinstance(document, (dict, list)):
        return
    # Iterative DFS with enter/exit markers; grey = on current path.
    grey, black = set(), set()
    stack = [(document, False)]
    while stack:
        node, exiting = stack.pop()
        if not isinstance(node, (dict, list)):
            continue
        if exiting:
            grey.discard(id(node))
            black.add(id(node))
            continue
        if id(node) in grey:
            raise ValueError(
                "Recursive YAML anchors/aliases are unsupported")
        if id(node) in black:
            continue
        grey.add(id(node))
        stack.append((node, True))
        children = node.values() if isinstance(node, dict) else node
        stack.extend((child, False) for child in children)


def _load_bounded(loader_class, content):
    loader = loader_class(content)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


def _parse_yaml(content):
    """Parse JSON/YAML text (any shape) with size/expansion guards."""
    if not isinstance(content, str):
        raise ValueError("Document must be text")
    if len(content.encode("utf-8", "surrogatepass")) > MAX_DOCUMENT_BYTES:
        raise ValueError("Document must be text up to 20 MB")
    content = sanitise(content)
    try:
        document = _load_bounded(_BoundedLoader, content)
    except yaml.YAMLError as exc:
        # The C loader rejects \uD800-style surrogate escapes that
        # real specs contain (Twilio); the pure-Python loader accepts
        # them and sanitise() below repairs the resulting strings.
        if "invalid Unicode character escape" not in str(exc) \
                or _BoundedLoader is _BoundedLoaderPure:
            raise ValueError(
                f"Document is not valid YAML/JSON: {exc}") from None
        try:
            document = _load_bounded(_BoundedLoaderPure, content)
        except yaml.YAMLError as pure_exc:
            raise ValueError(
                f"Document is not valid YAML/JSON: {pure_exc}") from None
    _reject_cycles(document)
    # Parsed strings can only contain surrogates if the raw text held
    # them literally or via a \uXXXX escape; skip the full scan of
    # every string in the common clean case (thousands of files).
    if _SURROGATE.search(content) or "\\u" in content:
        return sanitise(document)
    return document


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


def _fetch_text(url, max_bytes=MAX_DOCUMENT_BYTES, client=None):
    """Fetch a document over http/https, size-capped while streaming.

    Reuses APIClient so RESTBEHAVE_PROXY / RESTBEHAVE_TRUST_ENV /
    RESTBEHAVE_CA_BUNDLE are honoured exactly as for API requests.
    Returns (text, final_url) so relative refs use the redirect target.
    ``client`` lets a prefetch worker reuse its own APIClient (and
    its connection pool) across files; the caller owns closing it.
    """
    from .http import APIClient

    parsed = urlsplit(url)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None):
        raise ValueError("document_url must be an http or https URL "
                         "without embedded credentials")
    own_client = client is None
    if own_client:
        client = APIClient()
    try:
        # One retry on a transient transport failure (timeout,
        # connection reset): with thousands of external files, a
        # single flaky fetch should not drop its paths. HTTP status
        # failures are answers, not transients, and are not retried.
        for attempt in (1, 2):
            try:
                client._session.max_redirects = 5
                client._session.cookies.clear()
                with client._session.get(
                        url, stream=True, timeout=30,
                        headers={"Accept": "application/json, "
                                           "application/yaml, "
                                           "text/yaml, */*"},
                        proxies=client.proxies_for(url)) as response:
                    if response.status_code != 200:
                        raise ValueError(
                            f"Fetching document_url failed with HTTP "
                            f"{response.status_code}: {url}")
                    final = response.url or url
                    if urlsplit(final).scheme not in {"http", "https"}:
                        raise ValueError(
                            "document_url redirected to a non-http URL")
                    data = bytearray()
                    for chunk in response.iter_content(65536):
                        data.extend(chunk)
                        if len(data) > max_bytes:
                            raise ValueError(
                                "Document must be text up to 20 MB"
                                if max_bytes >= MAX_DOCUMENT_BYTES else
                                f"External $ref document exceeds the "
                                f"remaining external size budget "
                                f"({max_bytes} bytes): {url}")
                break
            except ValueError:
                raise
            except Exception as exc:
                if attempt == 2:
                    # Report type, not internals.
                    raise ValueError(
                        f"Fetching document_url failed "
                        f"({type(exc).__name__}): {url}") from None
    finally:
        if own_client:
            client._session.close()
    return bytes(data).decode("utf-8-sig", "replace"), final


def _read_text(path, max_bytes=MAX_DOCUMENT_BYTES):
    path = Path(path).expanduser()
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError):
        raise ValueError(f"document_path does not exist: {path}") from None
    if not resolved.is_file():
        raise ValueError(f"document_path is not a file: {path}")
    if resolved.stat().st_size > max_bytes:
        raise ValueError(
            "Document must be text up to 20 MB"
            if max_bytes >= MAX_DOCUMENT_BYTES else
            f"External $ref document exceeds the remaining external "
            f"size budget ({max_bytes} bytes): {path}")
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


# url -> (expires_at, document, size); guarded by _external_cache_lock.
_external_cache = OrderedDict()
_external_cache_bytes = 0
_external_cache_lock = threading.Lock()


def _external_cache_get(url):
    global _external_cache_bytes
    with _external_cache_lock:
        entry = _external_cache.get(url)
        if entry is None:
            return None
        expires, document, size = entry
        if time.monotonic() > expires:
            del _external_cache[url]
            _external_cache_bytes -= size
            return None
        _external_cache.move_to_end(url)
        return document, size


def _external_cache_put(url, document, size):
    if size > EXTERNAL_CACHE_MAX_BYTES:
        return
    global _external_cache_bytes
    with _external_cache_lock:
        previous = _external_cache.pop(url, None)
        if previous is not None:
            _external_cache_bytes -= previous[2]
        _external_cache[url] = (
            time.monotonic() + EXTERNAL_CACHE_TTL_SECONDS, document, size)
        _external_cache_bytes += size
        while _external_cache_bytes > EXTERNAL_CACHE_MAX_BYTES:
            _url, (_expires, _document, evicted) = \
                _external_cache.popitem(last=False)
            _external_cache_bytes -= evicted


class _Resolver:
    """Resolve local and external $refs with caching and hard limits."""

    def __init__(self, base=None):
        self.base = base
        self.cache = {}       # external file key -> parsed document
        self.errors = {}      # external file key -> failure message
        self.total_bytes = 0  # external bytes loaded so far
        self.resolved = {}    # (document key, fragment) -> resolved target
        self.truncated = {}   # ref (or None for plain nesting) -> count
        self.root_dir = (base[1].parent if base and base[0] == "path"
                         else None)

    def _note_truncated(self, ref):
        self.truncated[ref] = self.truncated.get(ref, 0) + 1

    def _load_one(self, key, ref, max_bytes, client=None):
        """Fetch/read + parse one external file; returns (doc, bytes)."""
        if key[0] == "url":
            cached = _external_cache_get(key[1])
            if cached is not None:
                return cached
        try:
            if key[0] == "url":
                text, _final = _fetch_text(key[1], max_bytes, client)
            else:
                text, _path = _read_text(key[1], max_bytes)
            document = _parse_yaml(text)
        except ValueError as exc:
            raise ValueError(
                f"Cannot resolve external $ref {ref!r}: {exc}") from None
        size = len(text.encode("utf-8", "surrogatepass"))
        if key[0] == "url":
            _external_cache_put(key[1], document, size)
        return document, size

    def _budget(self):
        return min(MAX_DOCUMENT_BYTES,
                   MAX_EXTERNAL_TOTAL_BYTES - self.total_bytes)

    def _load_external(self, key, ref):
        if key in self.cache:
            return self.cache[key]
        if key in self.errors:
            raise ValueError(self.errors[key])
        if len(self.cache) >= MAX_EXTERNAL_FILES:
            raise ValueError(
                f"External $ref limit exceeded ({MAX_EXTERNAL_FILES} "
                f"files) at {ref!r}")
        if self._budget() <= 0:
            raise ValueError(
                f"External $ref total size limit exceeded "
                f"({MAX_EXTERNAL_TOTAL_BYTES} bytes) at {ref!r}")
        document, size = self._load_one(key, ref, self._budget())
        if self.total_bytes + size > MAX_EXTERNAL_TOTAL_BYTES:
            raise ValueError(
                f"External $ref total size limit exceeded "
                f"({MAX_EXTERNAL_TOTAL_BYTES} bytes) at {ref!r}")
        self.cache[key] = document
        self.total_bytes += size
        return document

    def _discover(self, node, base, found):
        """Collect external-file keys referenced under ``node``.

        Iterative (deep documents cannot exhaust the recursion limit)
        and tolerant: a reference whose key cannot even be computed
        (outside the confined tree, unsupported scheme, ...) is left
        for resolution time, which reports it with the full reason.
        ``found`` maps key -> first-seen ref, in discovery order.
        """
        stack, seen = [node], set()
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                if id(item) in seen:
                    continue
                seen.add(id(item))
                ref = item.get("$ref")
                if isinstance(ref, str) and ref:
                    file_part = ref.partition("#")[0]
                    if file_part:
                        try:
                            key = self._external_key(file_part, base, ref)
                        except ValueError:
                            key = None
                        if key is not None and key not in found \
                                and key not in self.cache \
                                and key not in self.errors:
                            found[key] = ref
                stack.extend(item.values())
            elif isinstance(item, list) and id(item) not in seen:
                seen.add(id(item))
                stack.extend(item)

    def prefetch(self, document):
        """Load external files referenced from ``paths`` in parallel.

        A multi-file spec may reference hundreds of files (DigitalOcean
        has one per path); fetching them one at a time during
        resolution takes minutes, so discover them breadth-first —
        root ``paths`` first, then each loaded file in full, which
        covers transitive model references — and fetch each wave with
        a bounded thread pool. Failures are recorded, not raised:
        resolution re-raises them only for paths that actually need
        the file, so an unused broken reference cannot fail the
        document, and the per-path issue reporting is unchanged.
        References reachable only through local components are not
        discovered here; they still load lazily on demand.
        """
        if self.base is None:
            return
        found = {}
        self._discover(document.get("paths"), self.base, found)
        while found:
            batch = list(found.items())
            found = {}
            # Deterministic cap handling: files beyond the count cap
            # (in discovery order) record the limit error up front.
            room = MAX_EXTERNAL_FILES - len(self.cache)
            for key, ref in batch[max(room, 0):]:
                self.errors[key] = (
                    f"External $ref limit exceeded "
                    f"({MAX_EXTERNAL_FILES} files) at {ref!r}")
            batch = batch[:max(room, 0)]
            if not batch:
                break
            budget = self._budget()
            if budget <= 0:
                for key, ref in batch:
                    self.errors[key] = (
                        f"External $ref total size limit exceeded "
                        f"({MAX_EXTERNAL_TOTAL_BYTES} bytes) at {ref!r}")
                break
            workers = min(MAX_EXTERNAL_WORKERS, len(batch))
            # One APIClient per worker thread, reused across its
            # files so connections (and TLS) are pooled instead of
            # re-established per file; closed when the wave finishes.
            from .http import APIClient

            local = threading.local()
            clients = []

            def worker(item):
                if item[0][0] != "url":
                    return self._prefetch_one(item, budget)
                if not hasattr(local, "client"):
                    local.client = APIClient()
                    clients.append(local.client)
                return self._prefetch_one(item, budget, local.client)

            try:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    outcomes = list(pool.map(worker, batch))
            finally:
                for client in clients:
                    client._session.close()
            for (key, ref), (document, size, error) in zip(batch, outcomes):
                if error is not None:
                    self.errors[key] = error
                    continue
                if self.total_bytes + size > MAX_EXTERNAL_TOTAL_BYTES:
                    self.errors[key] = (
                        f"External $ref total size limit exceeded "
                        f"({MAX_EXTERNAL_TOTAL_BYTES} bytes) at {ref!r}")
                    continue
                self.cache[key] = document
                self.total_bytes += size
                self._discover(document, key, found)

    def _prefetch_one(self, item, budget, client=None):
        key, ref = item
        try:
            document, size = self._load_one(key, ref, budget, client)
            return document, size, None
        except ValueError as exc:
            return None, 0, str(exc)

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
    resolver.prefetch(doc)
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


def _media_types(content):
    return sorted(content) if isinstance(content, dict) else []


def _summarise_operation(operation):
    """One operation without expanded schemas.

    The full inventory embeds every resolved request/response schema;
    for a large spec (Stripe, GitHub) serialising that duplicates
    shared schemas per operation into tens of megabytes — enough to
    OOM the MCP server. The summary keeps what a caller needs to
    choose next steps: method/path, parameter names and types,
    status codes and media types, and whether auth is required.
    """
    parameters = []
    for param in operation["parameters"]:
        schema = param.get("schema") if isinstance(param, dict) else None
        entry = {"name": param.get("name"), "in": param.get("in"),
                 "required": bool(param.get("required"))}
        kind = (schema.get("type") if isinstance(schema, dict)
                else None) or param.get("type")
        if kind:
            entry["type"] = kind
        fmt = (schema.get("format") if isinstance(schema, dict)
               else None) or param.get("format")
        if fmt:
            entry["format"] = fmt
        parameters.append(entry)
    body = operation["request_body"]
    responses = operation["responses"] \
        if isinstance(operation["responses"], dict) else {}
    response_media = set()
    for response in responses.values():
        if isinstance(response, dict):
            response_media.update(_media_types(response.get("content")))
            if "schema" in response:  # Swagger 2.0
                response_media.update(operation["produces"] or
                                      ["application/json"])
    security = operation["security"]
    return {
        "method": operation["method"], "path": operation["path"],
        "operation_id": operation["operation_id"],
        "parameters": parameters,
        "form_data_parameters": operation["form_data_parameters"],
        "request_media_types": _media_types(
            body.get("content")) if isinstance(body, dict)
            else list(operation["consumes"] or []),
        "request_body_required": bool(body.get("required"))
            if isinstance(body, dict) else False,
        "response_statuses": sorted(str(status) for status in responses),
        "response_media_types": sorted(response_media),
        "requires_auth": bool(security) and {} not in security,
        "security_schemes": sorted({name for requirement in security
                                     if isinstance(requirement, dict)
                                     for name in requirement}),
        "servers": [server["url"] for server in operation["servers"]
                    if isinstance(server, dict)
                    and isinstance(server.get("url"), str)],
        "media_issues": operation["media_issues"],
    }


def summarise_inventory(inventory):
    """Bounded-size view of an inventory; see _summarise_operation."""
    schemes = {}
    raw_schemes = inventory["security_schemes"]
    if isinstance(raw_schemes, dict):
        for name, scheme in raw_schemes.items():
            if isinstance(scheme, dict):
                schemes[name] = {key: scheme[key] for key in
                                 ("type", "scheme", "in", "name")
                                 if key in scheme}
    return {"version": inventory["version"], "title": inventory["title"],
            "operation_count": inventory["operation_count"],
            "methods": inventory["methods"],
            "operations": [_summarise_operation(operation)
                           for operation in inventory["operations"]],
            "issues": inventory["issues"],
            "swagger_host": inventory["swagger_host"],
            "swagger_base_path": inventory["swagger_base_path"],
            "swagger_schemes": inventory["swagger_schemes"],
            "security_schemes": schemes,
            "detail": "summary"}


def check_detail(detail):
    if detail not in ("summary", "full"):
        raise ValueError("detail must be 'summary' or 'full'")
    return detail


def inspect_document(content=None, document_url=None, document_path=None,
                     detail="summary"):
    """Inventory operations and preserve documented constraints for planning.

    Accepts exactly one of content / document_url / document_path.
    ``detail="summary"`` (default) returns operations without expanded
    schemas, so large specs stay a bounded response; ``detail="full"``
    returns the complete inventory including resolved schemas, which
    can be tens of megabytes for a large specification.
    """
    check_detail(detail)
    text, base = load_document(content, document_url, document_path)
    inventory = _inspect(parse_document(text), base)
    return inventory if detail == "full" else summarise_inventory(inventory)
