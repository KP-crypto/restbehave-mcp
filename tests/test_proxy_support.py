import pytest

from restbehave.http import APIClient


@pytest.fixture(autouse=True)
def clean_proxy_env(monkeypatch):
    for name in ("RESTBEHAVE_PROXY", "RESTBEHAVE_TRUST_ENV", "RESTBEHAVE_NO_PROXY",
                 "HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
                 "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)


def test_no_proxy_by_default_even_with_ambient_env(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://ambient.example.com:8080")
    with APIClient() as client:
        assert client.proxies_for("https://api.example.com/items") == {}


def test_explicit_proxy_applies_to_http_and_https(monkeypatch):
    monkeypatch.setenv("RESTBEHAVE_PROXY", "http://proxy.example.com:8080")
    with APIClient() as client:
        assert client.proxies_for("https://api.example.com/items") == {
            "http": "http://proxy.example.com:8080",
            "https": "http://proxy.example.com:8080",
        }


def test_explicit_proxy_respects_no_proxy(monkeypatch):
    monkeypatch.setenv("RESTBEHAVE_PROXY", "http://proxy.example.com:8080")
    monkeypatch.setenv("RESTBEHAVE_NO_PROXY", "api.example.com")
    with APIClient() as client:
        assert client.proxies_for("https://api.example.com/items") == {}
        assert client.proxies_for("https://other.example.com/items") != {}


def test_trust_env_honours_standard_proxy_variables(monkeypatch):
    monkeypatch.setenv("RESTBEHAVE_TRUST_ENV", "1")
    monkeypatch.setenv("HTTPS_PROXY", "http://corp.example.com:3128")
    with APIClient() as client:
        proxies = client.proxies_for("https://api.example.com/items")
    assert proxies.get("https") == "http://corp.example.com:3128"


def test_explicit_proxy_wins_over_trust_env(monkeypatch):
    monkeypatch.setenv("RESTBEHAVE_TRUST_ENV", "1")
    monkeypatch.setenv("HTTPS_PROXY", "http://corp.example.com:3128")
    monkeypatch.setenv("RESTBEHAVE_PROXY", "http://explicit.example.com:8080")
    with APIClient() as client:
        assert client.proxies_for("https://api.example.com/items")["https"] == \
            "http://explicit.example.com:8080"


@pytest.mark.parametrize("value", ["not-a-url", "ftp://proxy.example.com",
                                   "http://proxy.example.com/path",
                                   "http://proxy.example.com:99999"])
def test_invalid_proxy_url_rejected(monkeypatch, value):
    monkeypatch.setenv("RESTBEHAVE_PROXY", value)
    with pytest.raises(ValueError, match="RESTBEHAVE_PROXY"):
        APIClient()


def test_invalid_trust_env_rejected(monkeypatch):
    monkeypatch.setenv("RESTBEHAVE_TRUST_ENV", "maybe")
    with pytest.raises(ValueError, match="RESTBEHAVE_TRUST_ENV"):
        APIClient()


def test_ca_bundle_must_exist(monkeypatch):
    monkeypatch.setenv("RESTBEHAVE_CA_BUNDLE", "/nonexistent/ca.pem")
    with pytest.raises(ValueError, match="CA bundle"):
        APIClient()


def test_ca_bundle_applied(monkeypatch, tmp_path):
    bundle = tmp_path / "ca.pem"
    bundle.write_text("placeholder")
    monkeypatch.setenv("RESTBEHAVE_CA_BUNDLE", str(bundle))
    with APIClient() as client:
        assert client._session.verify == str(bundle)
