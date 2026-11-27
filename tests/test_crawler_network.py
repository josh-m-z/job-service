import socket

import httpx
import pytest

from backend.crawler import urls
from backend.crawler.html import extract_html
from backend.crawler.network import FetchPolicyError, SafeHTTP, TransientFetchError
from backend.crawler.urls import UnsafeURL, normalize_url, origin


@pytest.mark.parametrize("value,expected", [
    ("HTTPS://Example.COM:443/a?b=2&a=1#part", "https://example.com/a?b=2&a=1"),
    ("https://example.com", "https://example.com/"),
    ("https://example.com/A%2Fb/", "https://example.com/A%2Fb/"),
    ("https://example.com/a?", "https://example.com/a?"),
    ("https://example.com/a//b", "https://example.com/a//b"),
])
def test_conservative_normalization(value, expected):
    assert normalize_url(value) == expected


def test_distinct_resources_and_relative_resolution():
    assert normalize_url("../about#team", "https://example.com/docs/index") == "https://example.com/about"
    assert normalize_url("https://example.com/a") != normalize_url("https://example.com/a/")
    assert normalize_url("https://example.com/a%2Fb") != normalize_url("https://example.com/a/b")
    assert normalize_url("https://example.com/?a=1&b=2") != normalize_url("https://example.com/?b=2&a=1")
    assert normalize_url("https://example.com/a?") != normalize_url("https://example.com/a")
    assert normalize_url("?", "https://example.com/a?old=1") == "https://example.com/a?"
    assert normalize_url("#fragment", "https://example.com/a?") == "https://example.com/a?"
    assert origin("http://example.com:8080/a") != origin("http://example.com/a")


@pytest.mark.parametrize("url", ["ftp://example.com", "file:///etc/passwd", "javascript:alert(1)",
    "https://user:pass@example.com/", "https://example.com\\@localhost/", "https://example.com/a\n",
    "https://127.1/", "https://[fe80::1%25eth0]/", "https://example.com:99999/"])
def test_invalid_urls(url):
    with pytest.raises(UnsafeURL):
        normalize_url(url)


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.1", "192.168.1.1", "169.254.169.254", "100.64.0.1",
    "0.0.0.0", "224.0.0.1", "192.0.2.1", "::1", "fc00::1", "fe80::1", "fec0::1", "ff02::1",
    "::ffff:127.0.0.1", "64:ff9b::7f00:1"])
def test_prohibited_addresses(monkeypatch, ip):
    monkeypatch.setattr(urls, "resolve_addresses", lambda host, port: [ip])
    with pytest.raises(UnsafeURL):
        urls.validate_destination("https://crawl.test/")


def test_mixed_answers_and_rebinding_are_rejected(monkeypatch):
    monkeypatch.setattr(urls, "resolve_addresses", lambda host, port: ["93.184.216.34", "127.0.0.1"])
    with pytest.raises(UnsafeURL):
        urls.validate_destination("https://crawl.test/")
    answers = iter([["93.184.216.34"], ["127.0.0.1"]])
    monkeypatch.setattr(urls, "resolve_addresses", lambda host, port: next(answers))
    urls.validate_destination("https://crawl.test/")  # API validation is not trusted later.
    with pytest.raises(UnsafeURL):
        SafeHTTP(httpx.MockTransport(lambda r: pytest.fail("Must not connect"))).request("https://crawl.test/", 100)


def response(status=200, body=b"ok", headers=None):
    return httpx.Response(status, headers=headers or {"content-type": "text/html"}, stream=httpx.ByteStream(body))


@pytest.fixture
def public_dns(monkeypatch):
    monkeypatch.setattr(urls, "resolve_addresses", lambda host, port: ["93.184.216.34"])


def test_ip_is_pinned_host_and_sni_preserved(public_dns, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    calls = []
    def serve(request):
        calls.append(request)
        assert request.url.host == "93.184.216.34"
        assert request.headers["host"] == "crawl.test"
        assert request.extensions["sni_hostname"] == "crawl.test"
        return response()
    assert SafeHTTP(httpx.MockTransport(serve)).request("https://crawl.test/", 100).status == 200
    assert len(calls) == 1


@pytest.mark.parametrize("location", ["http://127.0.0.1/admin", "http://169.254.169.254/", "https://other.test/", "file:///etc/passwd"])
def test_unsafe_redirect_not_followed(public_dns, location):
    calls = []
    def serve(request):
        calls.append(request.url.path)
        if request.url.path == "/robots.txt":
            return response(body=b"User-agent: *\nAllow: /", headers={"content-type": "text/plain"})
        return response(302, headers={"location": location})
    with pytest.raises((UnsafeURL, FetchPolicyError)):
        SafeHTTP(httpx.MockTransport(serve)).fetch("https://crawl.test/", "https://crawl.test")
    assert calls == ["/robots.txt", "/"]


def test_same_origin_redirect_resolves_dns_again(public_dns, monkeypatch):
    resolves = []
    def resolve(host, port):
        resolves.append(host)
        return ["127.0.0.1"] if len(resolves) == 4 else ["93.184.216.34"]
    monkeypatch.setattr(urls, "resolve_addresses", resolve)
    def serve(request):
        if request.url.path == "/robots.txt":
            return response(404)
        return response(302, headers={"location": "/next"})
    with pytest.raises(UnsafeURL):
        SafeHTTP(httpx.MockTransport(serve)).fetch("https://crawl.test/", "https://crawl.test")
    assert len(resolves) == 4


@pytest.mark.parametrize("rule,kind", [("Disallow: /", "robots_denied"),
    ("Disallow: /*secret*", "robots_denied"), ("Crawl-delay: 2", "robots_pacing_required")])
def test_robots_rules_and_pacing(public_dns, rule, kind):
    def serve(request):
        assert request.url.path == "/robots.txt"
        return response(body=f"User-agent: *\n{rule}".encode())
    with pytest.raises(FetchPolicyError) as exc:
        SafeHTTP(httpx.MockTransport(serve)).fetch("https://crawl.test/secret", "https://crawl.test")
    assert exc.value.kind == kind


@pytest.mark.parametrize("status", [408, 425, 429, 500, 503])
def test_transient_http_outcomes(public_dns, status):
    with pytest.raises(TransientFetchError, match=f"http_{status}"):
        SafeHTTP(httpx.MockTransport(lambda r: response(status))).request("https://crawl.test/", 100)


def test_permanent_http_and_timeouts(public_dns):
    assert SafeHTTP(httpx.MockTransport(lambda r: response(404))).request("https://crawl.test/", 100).status == 404
    def timeout(request):
        raise httpx.ReadTimeout("test timeout")
    with pytest.raises(TransientFetchError, match="fetch_timeout"):
        SafeHTTP(httpx.MockTransport(timeout)).request("https://crawl.test/", 100)


def test_size_encoding_and_redirect_limits(public_dns):
    with pytest.raises(FetchPolicyError, match="byte limit"):
        SafeHTTP(httpx.MockTransport(lambda r: response(body=b"x" * 101))).request("https://crawl.test/", 100)
    with pytest.raises(FetchPolicyError, match="identity"):
        SafeHTTP(httpx.MockTransport(lambda r: response(headers={"content-encoding": "gzip"}))).request("https://crawl.test/", 100)
    with pytest.raises(FetchPolicyError) as exc:
        SafeHTTP(httpx.MockTransport(lambda r: response(302, headers={"location": "/loop"}))).fetch(
            "https://crawl.test/", "https://crawl.test", robots=True)
    assert exc.value.kind == "redirect_limit"


def test_dns_failure_is_transient(monkeypatch):
    def fail(host, port):
        raise socket.gaierror("unavailable")
    monkeypatch.setattr(urls, "resolve_addresses", fail)
    with pytest.raises(TransientFetchError, match="dns_failure"):
        SafeHTTP().request("https://crawl.test/", 100)


def test_html_metadata_links_and_base():
    result = extract_html('''<TITLE>Hello &amp; world</TITLE><meta NAME="Description" CONTENT="Test">
        <link rel="canonical" href="../canonical"><base href="/docs/">
        <a href="one#x">One</a><a href="one#y">Again</a><a href="https://elsewhere.test/">Outside</a>''',
        "https://crawl.test/start", "https://crawl.test")
    assert result == {"title": "Hello & world", "meta_description": "Test",
                      "canonical_url": "https://crawl.test/canonical", "links": ["https://crawl.test/docs/one"]}


def test_long_unicode_url_is_rejected_before_database_indexing():
    with pytest.raises(UnsafeURL, match="too long"):
        normalize_url("https://crawl.test/" + "界" * 1000)


def test_custom_page_ceiling_and_configuration():
    from backend.config import Settings
    assert Settings(crawl_max_pages=1).crawl_max_pages == 1
    with pytest.raises(ValueError):
        Settings(crawl_max_pages=101)


def test_redirect_target_robots_checked_before_fetch(public_dns):
    calls = []
    def serve(request):
        calls.append(request.url.path)
        if request.url.path == "/robots.txt":
            return response(body=b"User-agent: *\nDisallow: /blocked")
        assert request.url.path == "/"
        return response(302, headers={"location": "/blocked"})
    with pytest.raises(FetchPolicyError) as exc:
        SafeHTTP(httpx.MockTransport(serve)).fetch("https://crawl.test/", "https://crawl.test")
    assert exc.value.kind == "robots_denied"
    assert "/blocked" not in calls


@pytest.mark.parametrize("status,allowed", [(404, True), (410, True), (401, False), (403, False)])
def test_robots_http_policy(public_dns, status, allowed):
    def serve(request):
        return response(status if request.url.path == "/robots.txt" else 200)
    client = SafeHTTP(httpx.MockTransport(serve))
    if allowed:
        assert client.fetch("https://crawl.test/", "https://crawl.test").status == 200
    else:
        with pytest.raises(FetchPolicyError, match="robots HTTP"):
            client.fetch("https://crawl.test/", "https://crawl.test")


def test_total_stream_deadline(public_dns, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from backend.crawler import network
    monkeypatch.setattr(network, "time", SimpleNamespace(monotonic=Mock(side_effect=[0, 11])))
    with pytest.raises(TransientFetchError, match="deadline"):
        SafeHTTP(httpx.MockTransport(lambda r: response())).request("https://crawl.test/", 100)


@pytest.mark.parametrize("address", ["93.184.216.34", "2606:4700:4700::1111"])
def test_public_unicast_addresses_are_allowed(monkeypatch, address):
    monkeypatch.setattr(urls, "resolve_addresses", lambda host, port: [address])
    assert urls.validate_destination("https://crawl.test/") == [address]
