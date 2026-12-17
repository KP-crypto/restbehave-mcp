import re

from jsonschema import validators
from referencing import Registry

def json_pointer(document, pointer):
    if not isinstance(pointer, str):
        raise ValueError("JSON Pointer must be a string")
    if pointer == "":
        return document
    if not pointer.startswith("/"):
        raise ValueError("Use JSON Pointer syntax, e.g. /users/0/id")
    for token in pointer[1:].split("/"):
        if re.search(r"~(?![01])", token):
            raise ValueError("Invalid JSON Pointer escape")
        token = token.replace("~1", "/").replace("~0", "~")
        if isinstance(document, list):
            if not re.fullmatch(r"0|[1-9][0-9]*", token):
                raise ValueError("Invalid array index")
            document = document[int(token)]
        elif isinstance(document, dict):
            document = document[token]
        else:
            raise ValueError("JSON Pointer cannot traverse a scalar")
    return document

def check(actual, expected):
    return {"passed": type(actual) is type(expected) and actual == expected,
            "actual": actual, "expected": expected}

def prepare_schema(schema):
    """Validate an explicit JSON Schema using an offline-only reference registry."""
    if not isinstance(schema, dict):
        raise ValueError("Response schema must be an object")
    validator = validators.validator_for(schema, default=None)
    if validator is None:
        if "$schema" in schema:
            raise ValueError("Unsupported JSON Schema dialect")
        validator = validators.Draft202012Validator
    validator.check_schema(schema)
    return validator(schema, registry=Registry())


def check_schema(body, schema):
    prepare_schema(schema).validate(body)
    return {"passed": True}
