import pytest
from restbehave.validation import check, json_pointer, check_schema

def test_nested_pointer():
    assert json_pointer({"users": [{"id": 1}]}, "/users/0/id") == 1

def test_escaped_pointer():
    assert json_pointer({"a/b": {"~": 2}}, "/a~1b/~0") == 2

def test_strict_types():
    assert check(1, True)["passed"] is False
    assert check(200, 200)["passed"] is True

def test_schema():
    assert check_schema({"id": 1}, {"type": "object"})["passed"]

def test_invalid_pointer():
    with pytest.raises(ValueError):
        json_pointer({}, "bad")
