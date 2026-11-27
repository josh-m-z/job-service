"""Bounded HTTP requests pinned to validated public IP addresses."""
from dataclasses import dataclass
import socket
import time
from urllib.parse import urlsplit

import httpx
from protego import Protego

from backend.config import settings
from backend.crawler.urls import UnsafeURL, normalize_url, origin, validate_destination


class TransientFetchError(RuntimeError):
    """The generic job retry budget should handle this request failure."""


class FetchPolicyError(ValueError):
    def __init__(self, kind: str, message: str):
        self.kind = kind
        super().__init__(message)


@dataclass(frozen=True)
class FetchResponse:
    url: str
    status: int
    headers: httpx.Headers
    body: bytes

    @property
    def text(self) -> str:
        encoding = httpx.Response(200, headers=self.headers).encoding or "utf-8"
        try:
            return self.body.decode(encoding, errors="replace")
        except LookupError:
            return self.body.decode("utf-8", errors="replace")


class SafeHTTP:
    def __init__(self, transport: httpx.BaseTransport | None = None):
        # Tests inject MockTransport; no environment switch disables validation.
        self.transport = transport

    def request(self, url: str, byte_limit: int) -> FetchResponse:
        url = normalize_url(url)
        try:
            addresses = validate_destination(url)
        except socket.gaierror as error:
            raise TransientFetchError("dns_failure: hostname resolution failed") from error
        parts = urlsplit(url)
        # Do not pass the hostname to the socket layer after validating its DNS:
        # a second lookup would allow DNS rebinding. Host + TLS SNI retain it.
        target = httpx.URL(url).copy_with(host=addresses[0])
        started = time.monotonic()
        try:
            # One client per hop avoids pooling TLS connections across hostnames.
            with httpx.Client(transport=self.transport, trust_env=False,
                              follow_redirects=False, timeout=settings.crawl_request_timeout) as client:
                with client.stream("GET", target,
                                   headers={"Host": parts.netloc, "User-Agent": settings.crawl_user_agent,
                                            "Accept": "text/html,application/xhtml+xml,text/plain;q=0.5",
                                            "Accept-Encoding": "identity"},
                                   extensions={"sni_hostname": parts.hostname}) as response:
                    if response.status_code in {408, 425, 429} or response.status_code >= 500:
                        raise TransientFetchError(f"http_{response.status_code}: temporary HTTP outcome")
                    if not 200 <= response.status_code < 300:
                        return FetchResponse(url, response.status_code, response.headers, b"")
                    if response.headers.get("content-encoding", "identity").lower() != "identity":
                        raise FetchPolicyError("unsupported_encoding", "Server ignored Accept-Encoding: identity")
                    chunks = []
                    size = 0
                    for chunk in response.iter_raw(chunk_size=16384):
                        size += len(chunk)
                        if size > byte_limit:
                            raise FetchPolicyError("response_too_large", "Response exceeds configured byte limit")
                        if time.monotonic() - started > settings.crawl_request_timeout:
                            raise TransientFetchError("fetch_timeout: total response deadline exceeded")
                        chunks.append(chunk)
                    return FetchResponse(url, response.status_code, response.headers, b"".join(chunks))
        except httpx.TimeoutException as error:
            raise TransientFetchError("fetch_timeout: request timed out") from error
        except httpx.TransportError as error:
            raise TransientFetchError(f"transport_failure: {type(error).__name__}") from error

    def fetch(self, url: str, seed_origin: str, *, robots: bool = False) -> FetchResponse:
        current = normalize_url(url)
        for hop in range(settings.crawl_redirect_limit + 1):
            if origin(current) != seed_origin:
                raise FetchPolicyError("off_origin_redirect", "Traversal is restricted to the seed origin")
            # Validate robots before every page request, including redirect targets.
            if not robots:
                self.check_robots(current, seed_origin)
            response = self.request(current, settings.crawl_robots_bytes if robots else settings.crawl_response_bytes)
            if response.status not in {301, 302, 303, 307, 308}:
                return response
            location = response.headers.get("location")
            if not location:
                raise FetchPolicyError("invalid_redirect", "Redirect is missing Location")
            if hop == settings.crawl_redirect_limit:
                raise FetchPolicyError("redirect_limit", "Redirect limit exceeded")
            current = normalize_url(location, current)
            # request() validates DNS and pins the destination on the next hop.
        raise AssertionError("Unreachable")

    def check_robots(self, url: str, seed_origin: str) -> None:
        response = self.fetch(seed_origin + "/robots.txt", seed_origin, robots=True)
        if response.status in {404, 410}:
            return
        if not 200 <= response.status < 300:
            raise FetchPolicyError("robots_unavailable", f"Refusing fetch after robots HTTP {response.status}")
        rules = Protego.parse(response.text)
        if not rules.can_fetch(url, settings.crawl_user_agent):
            raise FetchPolicyError("robots_denied", "robots.txt disallows this URL")
        if (rules.crawl_delay(settings.crawl_user_agent) or
                rules.request_rate(settings.crawl_user_agent) or
                rules.visit_time(settings.crawl_user_agent)):
            # Shared timing is Day 1.2. Refuse instead of silently violating it.
            raise FetchPolicyError("robots_pacing_required", "Robots pacing directives require shared scheduling (Day 1.2)")
