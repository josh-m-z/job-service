"""Conservative URL identity and public-destination validation."""
import ipaddress
import re
import socket
from urllib.parse import urljoin, urlsplit, urlunsplit

MAX_URL_LENGTH = 2048


class UnsafeURL(ValueError):
    """A URL or resolved destination is outside the crawler's safety policy."""


def normalize_url(value: str, base: str | None = None) -> str:
    if not value or len(value) > MAX_URL_LENGTH or re.search(r"[\x00-\x20\x7f\\]", value):
        raise UnsafeURL("URL is empty, too long, or contains whitespace/control characters")
    try:
        resolved = urljoin(base, value) if base else value
        reference = value.split("#", 1)[0]
        empty_query = ("?" in reference and reference.endswith("?")) or (
            base is not None and not reference and base.split("#", 1)[0].endswith("?"))
        parts = urlsplit(resolved)
        if empty_query:
            parts = parts._replace(query="")
        if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
            raise UnsafeURL("Only absolute HTTP and HTTPS URLs are allowed")
        if parts.username is not None or parts.password is not None:
            raise UnsafeURL("URL credentials are not allowed")
        hostname = parts.hostname.encode("idna").decode("ascii").lower()
        if len(hostname) > 253:
            raise UnsafeURL("Hostname is too long")
        if "%" in hostname:
            raise UnsafeURL("IPv6 zone IDs are not allowed")
        # Reject ambiguous numeric hosts and invalid DNS labels.
        try:
            address = ipaddress.ip_address(hostname)
            hostname = address.compressed
        except ValueError:
            if (re.fullmatch(r"[0-9.]+", hostname) or
                    any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                        for label in hostname.rstrip(".").split("."))):
                raise UnsafeURL("Invalid hostname")
        port = parts.port
        if port is not None and not 1 <= port <= 65535:
            raise UnsafeURL("Invalid port")
        authority = f"[{hostname}]" if ":" in hostname else hostname
        if port is not None and port != (443 if parts.scheme.lower() == "https" else 80):
            authority += f":{port}"
        # Preserve case-sensitive paths, percent encodings, query ordering and
        # trailing slashes. Only scheme/host/default port/fragments are normalized.
        normalized = urlunsplit((parts.scheme.lower(), authority, parts.path or "/", parts.query, ""))
        # urlunsplit drops an empty '?' delimiter; keep it as a distinct resource.
        if empty_query:
            normalized += "?"
        if len(normalized.encode("utf-8")) > MAX_URL_LENGTH:
            raise UnsafeURL("Resolved URL is too long")
        return normalized
    except (UnicodeError, ValueError) as error:
        if isinstance(error, UnsafeURL):
            raise
        raise UnsafeURL("Malformed URL") from error


def origin(url: str) -> str:
    parts = urlsplit(normalize_url(url))
    return f"{parts.scheme}://{parts.netloc}"


def resolve_addresses(hostname: str, port: int) -> list[str]:
    answers = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(answer[4][0] for answer in answers))


def public_addresses(hostname: str, port: int) -> list[str]:
    """Validate every answer, then return IP literals for connection pinning.

    No connection is made here. DNS failures are transient (socket.gaierror).
    Reject mixed public/private answers instead of choosing the public subset.
    """
    addresses = resolve_addresses(hostname, port)
    if not addresses:
        raise socket.gaierror("Hostname has no addresses")
    for value in addresses:
        address = ipaddress.ip_address(value)
        if (not address.is_global or address.is_multicast or address.is_reserved or
                address.is_unspecified or address.is_loopback or address.is_link_local or
                getattr(address, "is_site_local", False) or
                getattr(address, "ipv4_mapped", None) is not None or
                (address.version == 6 and (address in ipaddress.ip_network("64:ff9b::/96") or address.sixtofour is not None or address.teredo is not None))):
            raise UnsafeURL("Destination must resolve exclusively to public unicast addresses")
    return addresses


def validate_destination(url: str) -> list[str]:
    parts = urlsplit(normalize_url(url))
    return public_addresses(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
