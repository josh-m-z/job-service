"""Extract bounded HTML observations without executing scripts or loading assets."""
from html.parser import HTMLParser

from backend.config import settings
from backend.crawler.urls import UnsafeURL, normalize_url, origin


class PageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.in_title = False
        self.title_parts: list[str] = []
        self.description: str | None = None
        self.canonical: str | None = None
        self.base_href: str | None = None
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "title":
            self.in_title = True
        if tag == "meta" and (values.get("name") or "").lower() == "description" and self.description is None:
            self.description = (values.get("content") or "")[:8192]
        if tag == "link" and "canonical" in (values.get("rel") or "").lower().split() and self.canonical is None:
            self.canonical = values.get("href")
        if tag == "base" and self.base_href is None:
            self.base_href = values.get("href")
        if tag in {"a", "area"} and values.get("href") and len(self.hrefs) < settings.crawl_links_per_page:
            self.hrefs.append(values["href"])

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self.in_title = False

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title_parts.append(data)


def extract_html(text: str, final_url: str, seed_origin: str) -> dict:
    parser = PageParser()
    parser.feed(text)
    base = final_url
    if parser.base_href:
        try:
            base = normalize_url(parser.base_href, final_url)
        except UnsafeURL:
            pass
    links: list[str] = []
    for href in parser.hrefs:
        try:
            url = normalize_url(href, base)
        except UnsafeURL:
            continue
        if origin(url) == seed_origin and url not in links:
            links.append(url)
    canonical = None
    if parser.canonical:
        try:
            canonical = normalize_url(parser.canonical, base)
        except UnsafeURL:
            pass
    return {"title": " ".join("".join(parser.title_parts).split())[:4096] or None,
            "meta_description": parser.description, "canonical_url": canonical, "links": links}
