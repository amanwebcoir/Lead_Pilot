import socket

import pytest
from requests.structures import CaseInsensitiveDict

from backend.services import services


class FakeHTTPResponse:
    def __init__(self, status=200, headers=None, body=b"<html>ok</html>"):
        self.status = status
        self.headers = CaseInsensitiveDict(headers or {})
        self.reason = "OK"
        self.body = body
        self.closed = False

    def read(self, amount, decode_content=False):
        return self.body[:amount]

    def close(self):
        self.closed = True


class FakeConnectionPool:
    instances = []
    responses = []

    def __init__(self, host, port, **kwargs):
        self.host = host
        self.port = port
        self.options = kwargs
        self.requests = []
        self.closed = False
        self.__class__.instances.append(self)

    def request(self, method, target, **kwargs):
        self.requests.append((method, target, kwargs))
        return self.__class__.responses.pop(0)

    def close(self):
        self.closed = True


def public_dns(host, port, type):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port))]


def reset_pool(monkeypatch, responses):
    FakeConnectionPool.instances = []
    FakeConnectionPool.responses = list(responses)
    monkeypatch.setattr(services.urllib3, "HTTPConnectionPool", FakeConnectionPool)
    monkeypatch.setattr(services.urllib3, "HTTPSConnectionPool", FakeConnectionPool)


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost/",
        "http://127.0.0.1/",
        "http://10.0.0.8/",
        "http://169.254.169.254/",
        "http://[::1]/",
        "http://[fe80::1]/",
        "http://[::ffff:127.0.0.1]/",
    ],
)
def test_rejects_non_public_ip_destinations(url, monkeypatch):
    reset_pool(monkeypatch, [])

    with pytest.raises(ValueError):
        services._safe_get(url)

    assert FakeConnectionPool.instances == []


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://example.com/file",
        "http://user:password@example.com/",
        "http://service.internal/",
        "http://intranet.local/",
    ],
)
def test_rejects_unsupported_or_internal_urls(url, monkeypatch):
    reset_pool(monkeypatch, [])

    with pytest.raises(ValueError):
        services._safe_get(url)

    assert FakeConnectionPool.instances == []


def test_public_dns_is_validated_then_pinned_to_the_resolved_ip(monkeypatch):
    reset_pool(monkeypatch, [FakeHTTPResponse()])
    resolutions = []

    def changing_dns(host, port, type):
        resolutions.append(host)
        return public_dns(host, port, type)

    monkeypatch.setattr(services.socket, "getaddrinfo", changing_dns)

    response = services._safe_get("http://public.example/path?q=1")

    pool = FakeConnectionPool.instances[0]
    method, target, options = pool.requests[0]
    timeout = options["timeout"]
    assert response.status_code == 200
    assert response.url == "http://public.example/path?q=1"
    assert pool.host == "8.8.8.8"
    assert resolutions == ["public.example"]
    assert (method, target) == ("GET", "/path?q=1")
    assert options["headers"]["Host"] == "public.example"
    assert timeout.connect_timeout == 3.0
    assert timeout.read_timeout == 8.0


def test_rejects_dns_answers_containing_any_non_public_address(monkeypatch):
    reset_pool(monkeypatch, [])
    monkeypatch.setattr(
        services.socket,
        "getaddrinfo",
        lambda host, port, type: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.1", port)),
        ],
    )

    with pytest.raises(ValueError, match="non-public"):
        services._safe_get("https://mixed.example/")

    assert FakeConnectionPool.instances == []


def test_validates_redirect_target_before_connecting(monkeypatch):
    reset_pool(
        monkeypatch,
        [FakeHTTPResponse(status=302, headers={"Location": "http://127.0.0.1/admin"})],
    )
    monkeypatch.setattr(services.socket, "getaddrinfo", public_dns)

    with pytest.raises(ValueError, match="non-public"):
        services._safe_get("http://public.example/")

    assert len(FakeConnectionPool.instances) == 1
    assert FakeConnectionPool.instances[0].closed


def test_https_connection_uses_validated_host_for_sni_and_certificate_checks(monkeypatch):
    reset_pool(monkeypatch, [FakeHTTPResponse()])
    monkeypatch.setattr(services.socket, "getaddrinfo", public_dns)

    services._safe_get("https://secure.example/")

    pool = FakeConnectionPool.instances[0]
    assert pool.host == "8.8.8.8"
    assert pool.options["server_hostname"] == "secure.example"
    assert pool.options["assert_hostname"] == "secure.example"
    assert pool.options["cert_reqs"] == "CERT_REQUIRED"


def test_rejects_oversized_responses(monkeypatch):
    reset_pool(
        monkeypatch,
        [FakeHTTPResponse(body=b"x" * (services._MAX_WEBSITE_RESPONSE_BYTES + 1))],
    )
    monkeypatch.setattr(services.socket, "getaddrinfo", public_dns)

    with pytest.raises(services.requests.RequestException, match="size limit"):
        services._safe_get("http://public.example/")
