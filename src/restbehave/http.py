import json
import os
from .authorization import authorize_target
from .media import is_json_media_type
import requests
from requests.utils import check_header_validity, get_environ_proxies, should_bypass_proxies
from urllib.parse import urlsplit

def _reject_json_constant(value: str):
    raise ValueError("Non-standard JSON numeric constant")


METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}

def validate_request_target(method: str, url: str, timeout: float) -> str:
    """Share target and timeout policy between previews and live execution."""
    method = method.upper()
    if method not in METHODS:
        raise ValueError("Unsupported HTTP method")
    authorize_target(method, url)
    if not 0 < timeout <= 120:
        raise ValueError("Timeout must be between 0 and 120 seconds")
    return method


def validate_request_payload(headers=None, body=None, auth_type="none",
                             username_env=None, secret_env=None,
                             auth_header="Authorization") -> dict[str, str]:
    """Validate request structure without reading credentials or sending traffic."""
    if headers is not None and not isinstance(headers, dict):
        raise ValueError("Headers must be a mapping")
    headers = dict(headers or {})
    if any(not isinstance(k, str) or not isinstance(v, str) for k, v in headers.items()):
        raise ValueError("Headers must contain strings")
    seen = set()
    for name, value in headers.items():
        if name.lower() in seen:
            raise ValueError("Duplicate HTTP header name")
        seen.add(name.lower())
        check_header_validity((name, value))
    if body is not None:
        content_types = [v for k, v in headers.items() if k.lower() == "content-type"]
        if any(not is_json_media_type(v) for v in content_types):
            raise ValueError("Only JSON request media types are supported")
        json.dumps(body, allow_nan=False)
    if auth_type not in ("none", "basic", "bearer", "api_key", "custom"):
        raise ValueError("Unsupported authentication type")
    if auth_type != "none" and (not isinstance(secret_env, str) or not secret_env):
        raise ValueError("secret_env is required")
    if auth_type == "basic" and (not isinstance(username_env, str) or not username_env):
        raise ValueError("username_env is required")
    if auth_type in ("api_key", "custom") and (not isinstance(auth_header, str) or not auth_header):
        raise ValueError("auth_header is required")
    if auth_type in ("api_key", "custom"):
        check_header_validity((auth_header, ""))
        if auth_header.lower() in {"content-type", "content-length", "transfer-encoding", "host"}:
            raise ValueError("Authentication header conflicts with transport metadata")
    if auth_type != "none":
        effective_header = auth_header if auth_type in ("api_key", "custom") else "Authorization"
        if effective_header.lower() in seen:
            raise ValueError("Authentication header already supplied")
    return headers



def _validate_proxy_url(value: str) -> str:
    """Validate an operator-configured proxy URL without logging its value."""
    if not isinstance(value, str) or not value or any(c.isspace() or ord(c) < 32 for c in value):
        raise ValueError("RESTBEHAVE_PROXY must be a valid http or https proxy URL")
    parsed = urlsplit(value)
    try:
        port = parsed.port
    except ValueError:
        raise ValueError("RESTBEHAVE_PROXY must be a valid http or https proxy URL") from None
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment
            or (port is not None and not 1 <= port <= 65535)):
        raise ValueError("RESTBEHAVE_PROXY must be a valid http or https proxy URL")
    return value


def _trust_env_enabled() -> bool:
    value = os.environ.get("RESTBEHAVE_TRUST_ENV", "0").strip().lower()
    if value in {"1", "true", "yes"}:
        return True
    if value in {"0", "false", "no", ""}:
        return False
    raise ValueError("RESTBEHAVE_TRUST_ENV must be 1 or 0")


class APIClient:
    """Own a connection pool for one execution; never carry cookies between calls."""

    def __init__(self):
        self._session = requests.Session()
        # Never implicitly load netrc credentials. Proxy settings are opt-in:
        # RESTBEHAVE_PROXY for an explicit proxy, or RESTBEHAVE_TRUST_ENV=1 to
        # honour HTTP_PROXY/HTTPS_PROXY/NO_PROXY from the environment.
        self._session.trust_env = False
        explicit = os.environ.get("RESTBEHAVE_PROXY", "").strip()
        self._explicit_proxy = _validate_proxy_url(explicit) if explicit else None
        self._trust_env = _trust_env_enabled()
        # Corporate proxies often re-sign TLS with an internal CA. Allow the
        # operator to point at that bundle explicitly, or honour the standard
        # REQUESTS_CA_BUNDLE when trust-env is enabled. Verification stays on.
        ca_bundle = os.environ.get("RESTBEHAVE_CA_BUNDLE", "").strip()
        if not ca_bundle and self._trust_env:
            ca_bundle = os.environ.get("REQUESTS_CA_BUNDLE", "").strip()
        if ca_bundle:
            if not os.path.isfile(ca_bundle):
                raise ValueError("CA bundle file does not exist")
            self._session.verify = ca_bundle

    def proxies_for(self, url: str) -> dict:
        """Return the proxy mapping for one target URL (possibly empty)."""
        if self._explicit_proxy:
            no_proxy = os.environ.get("RESTBEHAVE_NO_PROXY", "")
            if no_proxy and should_bypass_proxies(url, no_proxy=no_proxy):
                return {}
            return {"http": self._explicit_proxy, "https": self._explicit_proxy}
        if self._trust_env:
            proxies = get_environ_proxies(url)
            return {scheme: _validate_proxy_url(value)
                    for scheme, value in proxies.items() if value and scheme in {"http", "https"}}
        return {}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self._session.close()

    def request(self, method, url, headers=None, params=None, body=None,
                auth_type="none", username_env=None, secret_env=None,
                auth_header="Authorization", timeout=30):
        method = validate_request_target(method, url, timeout)
        headers = validate_request_payload(headers, body, auth_type, username_env, secret_env, auth_header)
        auth = None
        if auth_type != "none":
            secret = os.environ[secret_env]
            if auth_type == "basic":
                auth = (os.environ[username_env], secret)
            elif auth_type == "bearer":
                headers["Authorization"] = "Bearer " + secret
            elif auth_type in {"api_key", "custom"}:
                headers[auth_header] = secret
        self._session.cookies.clear()
        with self._session.request(method, url, headers=headers, params=params,
                             json=body, auth=auth, timeout=timeout,
                             proxies=self.proxies_for(url),
                             allow_redirects=False, stream=True) as response:
            data = bytearray()
            for chunk in response.iter_content(65536):
                data.extend(chunk)
                if len(data) > 2_000_000:
                    raise ValueError("Response exceeds 2 MB limit")
            elapsed = response.elapsed.total_seconds() * 1000
            if not data:
                payload = None
                body_format = "empty"
            elif not is_json_media_type(response.headers.get("Content-Type", "")):
                payload = None
                body_format = "unsupported"
            else:
                try:
                    payload = json.loads(bytes(data), parse_constant=_reject_json_constant)
                    body_format = "json"
                except (ValueError, UnicodeError):
                    payload = None
                    body_format = "invalid_json"
            safe_headers = {k: v for k, v in response.headers.items()
                            if k.lower() not in {"set-cookie", "authorization", "proxy-authenticate"}}
            return {"status_code": response.status_code, "headers": safe_headers,
                    "body": payload, "body_format": body_format, "elapsed_ms": round(elapsed, 2)}


def request(method, url, headers=None, params=None, body=None,
            auth_type="none", username_env=None, secret_env=None,
            auth_header="Authorization", timeout=30):
    with APIClient() as client:
        return client.request(method, url, headers, params, body, auth_type,
                              username_env, secret_env, auth_header, timeout)
