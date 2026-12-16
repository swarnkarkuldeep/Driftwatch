"""URL normalization: map every spelling of a page to one canonical string.

The jobs table deduplicates on `normalized_url` (D4), so these rules decide what
counts as "the same page". Each rule is listed in DESIGN D9 with its reason.
Pure functions, standard library only.
"""

import string
from urllib.parse import urljoin, urlsplit

DEFAULT_PORTS = {"http": 80, "https": 443}
TRACKING_PARAMS = {"gclid", "fbclid"}  # plus every utm_* key

# RFC 3986 character classes.
UNRESERVED = frozenset(string.ascii_letters + string.digits + "-._~")
SUB_DELIMS = frozenset("!$&'()*+,;=")
PATH_SAFE = UNRESERVED | SUB_DELIMS | frozenset(":@/")
# Inside one query key or value: "&" separates pairs and "=" ends a key, so they
# must stay encoded there. A value may contain a literal "=".
QUERY_KEY_SAFE = (UNRESERVED | SUB_DELIMS | frozenset(":@/?")) - frozenset("&=")
QUERY_VALUE_SAFE = QUERY_KEY_SAFE | frozenset("=")
HEX = frozenset(string.hexdigits)


def normalize_url(url: str, *, base: str | None = None) -> str | None:
    """Return the canonical form of `url` (resolved against `base` if given).

    Returns None for anything Driftwatch will not fetch: non-http(s) schemes
    (mailto:, tel:, javascript:, data:, ftp:), URLs with credentials, and URLs
    that do not parse (bad IPv6 literal, out-of-range port, no host).
    """
    url = url.strip()
    if base is not None:
        url = urljoin(base, url)
    try:
        parts = urlsplit(url)
        port = parts.port  # raises ValueError when out of range
    except ValueError:
        return None

    scheme = parts.scheme.lower()
    if scheme not in DEFAULT_PORTS:
        return None
    if "@" in parts.netloc:
        return None
    host = parts.hostname  # already lower-cased, brackets removed
    if not host:
        return None
    if not host.isascii():
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            return None

    netloc = f"[{host}]" if ":" in host else host
    if port is not None and port != DEFAULT_PORTS[scheme]:
        netloc += f":{port}"

    path = _normalize_path(parts.path)
    query = _normalize_query(parts.query)
    # The fragment is dropped: browsers never send it to the server.
    return f"{scheme}://{netloc}{path}" + (f"?{query}" if query else "")


def path_key(normalized_url: str) -> str:
    """netloc + path, without the query: groups query variants of one page (D10)."""
    parts = urlsplit(normalized_url)
    return parts.netloc + parts.path


def _normalize_path(path: str) -> str:
    path = _remove_dot_segments(_normalize_escapes(path, PATH_SAFE))
    # "/about/" and "/about" are treated as one page (trade-off in D9); "/" stays.
    path = path.rstrip("/")
    return path or "/"


def _remove_dot_segments(path: str) -> str:
    out: list[str] = []
    for segment in path.split("/"):
        if segment == "..":
            if len(out) > 1:  # never pop the leading "" that makes the path absolute
                out.pop()
        elif segment != ".":
            out.append(segment)
    return "/".join(out)


def _normalize_query(query: str) -> str:
    pairs: list[tuple[str, str]] = []
    for item in query.split("&"):
        if not item:
            continue  # "&&" or a trailing "&"
        key, eq, value = item.partition("=")
        key = _normalize_escapes(key, QUERY_KEY_SAFE)
        if _is_tracking(key):
            continue
        pairs.append((key, eq + _normalize_escapes(value, QUERY_VALUE_SAFE)))
    # Stable sort by key only: values of a repeated key keep their order,
    # because an application may read them as an ordered list.
    pairs.sort(key=lambda pair: pair[0])
    return "&".join(k + v for k, v in pairs)


def _is_tracking(key: str) -> bool:
    key = key.lower()
    return key.startswith("utm_") or key in TRACKING_PARAMS


def _normalize_escapes(text: str, safe: frozenset[str]) -> str:
    """Make percent-encoding canonical.

    %XX of an unreserved character is decoded ("%7E" -> "~"); other escapes are
    kept with upper-case hex ("%2f" -> "%2F", because "/" and "%2F" mean different
    things in a path); characters outside `safe` are encoded as UTF-8 ("é" ->
    "%C3%A9"). A "%" that does not start a valid escape is encoded as "%25".
    """
    out: list[str] = []
    i = 0
    while i < len(text):
        char = text[i]
        if char == "%" and i + 2 < len(text) and text[i + 1] in HEX and text[i + 2] in HEX:
            decoded = chr(int(text[i + 1 : i + 3], 16))
            out.append(decoded if decoded in UNRESERVED else "%" + text[i + 1 : i + 3].upper())
            i += 3
        elif char in safe:
            out.append(char)
            i += 1
        else:
            out.append("".join(f"%{byte:02X}" for byte in char.encode("utf-8")))
            i += 1
    return "".join(out)
