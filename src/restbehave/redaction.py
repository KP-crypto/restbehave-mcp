"""Best-effort redaction at the MCP response boundary, not inside test execution."""
import re

_SENSITIVE = re.compile(
    r"password|passwd|secret|token|authorization|cookie|api[_-]?key|"
    r"credential|session[_-]?id|private[_-]?key", re.IGNORECASE
)

def redact_response(response):
    """Preserve structured non-sensitive fields; omit unstructured response text."""
    def clean(value):
        if isinstance(value, dict):
            return {key: "[REDACTED]" if _SENSITIVE.search(str(key)) else clean(item)
                    for key, item in value.items()}
        if isinstance(value, list):
            return [clean(item) for item in value]
        return value

    return {
        "status_code": response["status_code"],
        "elapsed_ms": response["elapsed_ms"],
        "headers": clean(response["headers"]),
        "body_format": response.get("body_format", "json"),
        "body": "[UNSTRUCTURED BODY OMITTED]" if isinstance(response["body"], str)
                else clean(response["body"]),
        # Raw XML/text is unstructured: never echo it across the boundary.
        **({"body_text": "[UNSTRUCTURED BODY OMITTED]"}
           if "body_text" in response else {}),
    }
