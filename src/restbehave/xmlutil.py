"""XXE-safe XML parsing to nested dicts, plus simple path lookup.

DOCTYPE and entity declarations are rejected outright, so external
entities (XXE) and entity-expansion ("billion laughs") payloads never
reach the parser. Namespaces are stripped to local names so assertions
can use plain paths like /Envelope/Body/Price.
"""
import re
from defusedxml import ElementTree as ET
from defusedxml.common import DefusedXmlException

_FORBIDDEN = re.compile(r"<!DOCTYPE|<!ENTITY", re.IGNORECASE)
_MAX_DEPTH = 100


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _convert(element, depth=0):
    if depth > _MAX_DEPTH:
        raise ValueError("XML nesting too deep")
    children = list(element)
    text = (element.text or "").strip()
    attrs = {_local(k): v for k, v in element.attrib.items()}
    if not children and not attrs:
        return text
    node = {}
    if attrs:
        node["@attrs"] = attrs
    for child in children:
        key = _local(child.tag)
        value = _convert(child, depth + 1)
        if key in node:
            if not isinstance(node[key], list):
                node[key] = [node[key]]
            node[key].append(value)
        else:
            node[key] = value
    if text:
        node["#text"] = text
    return node


def parse_xml(text):
    """Parse XML text/bytes to {root_tag: nested} or raise ValueError."""
    if isinstance(text, bytes):
        raw = text
        text = text.decode("utf-8", "replace")
    else:
        raw = text.encode("utf-8")
    if len(raw) > 2_000_000:
        raise ValueError("XML exceeds 2 MB limit")
    if _FORBIDDEN.search(text):
        raise ValueError("DOCTYPE and ENTITY declarations are not allowed")
    try:
        root = ET.fromstring(raw)
    except (ET.ParseError, DefusedXmlException) as exc:
        raise ValueError("Invalid XML") from exc
    return {_local(root.tag): _convert(root)}


def xml_value(document, path):
    """Look up /A/B/C (with optional [n] indexes) in a parsed XML dict.

    Accepts either the parsed dict from parse_xml or raw XML text.
    """
    if isinstance(document, str):
        document = parse_xml(document)
    if not isinstance(path, str) or not path.startswith("/"):
        raise ValueError("Use an XML path like /Envelope/Body/Price")
    current = document
    for token in path[1:].split("/"):
        match = re.fullmatch(r"([^/\[\]]+)(?:\[(\d+)\])?", token)
        if not match:
            raise ValueError("Invalid XML path segment")
        name, index = match.group(1), match.group(2)
        if not isinstance(current, dict) or name not in current:
            raise KeyError(name)
        current = current[name]
        if index is not None:
            if not isinstance(current, list):
                raise KeyError(token)
            current = current[int(index)]
        elif isinstance(current, list):
            current = current[0]
    return current
