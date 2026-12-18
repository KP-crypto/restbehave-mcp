"""Shared media-type policy for specification and HTTP layers.

Classifies a Content-Type into one of the body kinds RESTBehave can
send and parse: json, xml (including SOAP), text, form, multipart.
Anything else is "unsupported" and is reported, never silently dropped.
"""

BODY_TYPES = ("json", "xml", "text", "form", "multipart", "raw")

# Default Content-Type sent for each body_type when the caller did not
# supply one. SOAP callers pass application/soap+xml (and SOAPAction)
# explicitly with body_type="xml".
DEFAULT_CONTENT_TYPES = {
    "json": "application/json",
    "xml": "application/xml",
    "text": "text/plain; charset=utf-8",
    "form": "application/x-www-form-urlencoded",
    "multipart": "multipart/form-data",
    "raw": "application/octet-stream",
}


def _media(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return value.split(";", 1)[0].strip().lower()


def is_json_media_type(value: object) -> bool:
    """Accept application/json and concrete application structured JSON types."""
    media = _media(value)
    return media == "application/json" or (
        media.startswith("application/") and media.endswith("+json")
        and len(media) > len("application/+json") and "*" not in media
    )


def is_xml_media_type(value: object) -> bool:
    """Accept application/xml, text/xml, application/soap+xml and +xml types."""
    media = _media(value)
    if media in {"application/xml", "text/xml", "application/soap+xml"}:
        return True
    return (
        media.startswith("application/") and media.endswith("+xml")
        and len(media) > len("application/+xml") and "*" not in media
    )


def classify_media_type(value: object) -> str:
    """Return json|xml|text|form|multipart|raw|unsupported."""
    media = _media(value)
    if not media or "*" in media:
        return "unsupported"
    if is_json_media_type(media):
        return "json"
    if is_xml_media_type(media):
        return "xml"
    if media == "application/x-www-form-urlencoded":
        return "form"
    if media == "multipart/form-data":
        return "multipart"
    if media.startswith("text/"):
        return "text"
    if media == "application/octet-stream":
        return "raw"
    return "unsupported"


def is_supported_media_type(value: object) -> bool:
    return classify_media_type(value) != "unsupported"
