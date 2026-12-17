"""Shared JSON representation policy for specification and HTTP layers."""


def is_json_media_type(value: object) -> bool:
    """Accept application/json and concrete application structured JSON types."""
    if not isinstance(value, str):
        return False
    media = value.split(";", 1)[0].strip().lower()
    return media == "application/json" or (
        media.startswith("application/") and media.endswith("+json")
        and len(media) > len("application/+json") and "*" not in media
    )
