"""Controlled site served through MockTransport, including in a real Celery child.

Only DNS answers and the HTTP transport are replaced. Production destination,
robots, redirect and size validation still run. No local-network allow switch.
"""
import httpx

from backend.crawler import handler, network, urls

SITE = {
    "/robots.txt": (200, "text/plain", "User-agent: *\nDisallow: /private\nDisallow: /*secret*\n"),
    "/": (200, "text/html", '''<title> Test Home </title><meta name="description" content="Home description">
        <link rel="canonical" href="/"><a href="/about#team">About</a><a href="/about">Again</a>
        <a href="contact">Contact</a><a href="/private">Private</a>
        <a href="https://other.test/">Outside</a><a href="mailto:no@example.test">Email</a>'''),
    "/about": (200, "text/html", '<title>About</title><a href="/">Home</a><a href="/contact">Contact</a>'),
    "/contact": (200, "text/html", '<title>Contact</title><a href="/about">About</a>'),
    "/private": (200, "text/html", "This must never be fetched"),
}


def configure(monkeypatch=None):
    calls = []

    def resolve(hostname, port):
        if hostname == "crawl.test":
            return ["93.184.216.34"]
        # Literal addresses are still validated by the real public-IP policy.
        return [hostname]

    def respond(request):
        assert str(request.url.host) == "93.184.216.34"
        assert request.headers["host"] == "crawl.test"
        assert request.extensions["sni_hostname"] == "crawl.test"
        calls.append(request.url.path)
        status, content_type, body = SITE.get(request.url.path, (404, "text/html", "Missing"))
        return httpx.Response(status, headers={"content-type": content_type},
                              stream=httpx.ByteStream(body.encode()))

    factory = lambda: network.SafeHTTP(transport=httpx.MockTransport(respond))
    if monkeypatch is None:
        urls.resolve_addresses = resolve
        handler.SafeHTTP = factory
    else:
        monkeypatch.setattr(urls, "resolve_addresses", resolve)
        monkeypatch.setattr(handler, "SafeHTTP", factory)
    return calls
