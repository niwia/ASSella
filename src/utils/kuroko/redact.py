"""Shared proxy-credential redaction for logs, statuses, errors and argv.

Proxy URLs may carry userinfo (``user:password@host``) or sensitive query
parameters, and transport exceptions (``requests`` ProxyError, curl output,
DDM/Omega argv echoes) happily repeat the full URL. Anything that leaves the
private launch/client boundary — log lines, status dicts, dialog text, error
strings handed to tasks/UI — must go through these helpers first. The raw URL
is only ever passed to the HTTP client / subprocess that consumes it.

Stdlib-only and import-light on purpose: core provider code imports this
module lazily on error paths, so it must never pull in Qt, curl_cffi or the
rest of the kuroko package machinery at import time.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, List, Optional
from urllib.parse import parse_qsl, quote, urlsplit, urlunsplit

__all__ = [
    "normalize_proxy_route",
    "redact_proxy_url",
    "redact_proxy_text",
    "redact_proxy_argv",
]

_MASK = "***"

_SENSITIVE_QUERY_KEYS = frozenset({
    "password",
    "passwd",
    "pwd",
    "pass",
    "token",
    "access_token",
    "refresh_token",
    "api_key",
    "apikey",
    "api-key",
    "key",
    "secret",
    "auth",
    "authorization",
    "credential",
    "credentials",
    "session",
    "session_id",
    "sid",
})

# scheme://userinfo@host... — userinfo is everything up to the last '@' before
# the first path/query delimiter. Deliberately greedy over brackets/parens:
# malformed credentialed values like "http://user:abc]SECRET@host" must be
# captured whole, not stop at the ']'.
_USERINFO_RE = re.compile(
    r"(?P<scheme>[a-zA-Z][a-zA-Z0-9+.-]*://)(?P<userinfo>[^/@\s'\"<>]+)@"
)
# Bare userinfo at the very start of a string ("user:pass@host:port" with no
# scheme — pool._normalize_proxy_url accepts that shape before adding one).
_BARE_USERINFO_RE = re.compile(r"^(?P<userinfo>[^/@\s'\"<>]+)@")
# ?a=b&password=SECRET&... inside free text.
_QUERY_RE = re.compile(r"(?P<query>[?&][^ \t\r\n'\"<>\]\)]*)")
# Whole URLs in free text (scheme://... up to a delimiter) so query/fragment
# secrets are stripped even when there is no userinfo.
_URL_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://[^\s'\"<>]+")
# Bare scheme-less credentials in free text ("user:pass@host:port" after a
# flag or in a repr) — the password part may itself contain spaces (a
# whitespace-bearing malformed value still ends at the '@'), but a
# host-shaped tail is required so ordinary prose is left alone.
_BARE_CRED_RE = re.compile(
    r"(?<![\w./@:-])([A-Za-z0-9._~%+-]+):([^\n@'\"<>]*?)@"
    r"([A-Za-z0-9.-]+(?::\d+)?(?:[/?#][^\s'\"<>\]\)]*)?)"
)
# Proxy flags in free text: "-x <url>", "--proxy=<url>", "-proxy <url>".
_FLAG_SEP_RE = re.compile(
    r"(?P<flag>--proxy|-proxy|--proxies|-x)(?P<sep>=|\s+)(?P<value>[^\s'\"<>]+)"
)
# Same, inside a repr'd argv list: ['curl', '-x', 'socks5h://u:p@h', ...]
_FLAG_REPR_RE = re.compile(
    r"(?P<prefix>'(?:--proxy|-proxy|--proxies|-x)'\s*,\s*')(?P<value>[^']+)(?P<suffix>')"
)
# Attached short-flag value: -xsocks5h://u:p@h
_FLAG_ATTACHED_RE = re.compile(
    r"(?<![\w/-])(?P<flag>-x)(?P<value>[a-zA-Z][a-zA-Z0-9+.-]*://[^\s'\"<>]+)"
)


def _authority_of(text: str) -> str:
    """Authority segment (after ``://`` if present, else string start) up to
    the first ``/``, ``?`` or ``#`` — lenient even for malformed values."""
    rest = text.split("://", 1)[1] if "://" in text else text
    for sep in ("/", "?", "#"):
        cut = rest.find(sep)
        if cut >= 0:
            rest = rest[:cut]
    return rest


def _aggressive_strip_authority(text: str) -> str:
    """Drop everything up to the last ``@`` in the authority, malformed or
    not (unbalanced brackets, whitespace-bearing passwords)."""
    if "@" not in text:
        return text
    if "://" in text:
        prefix, rest = text.split("://", 1)
        slash = len(rest)
        for sep in ("/", "?", "#"):
            cut = rest.find(sep)
            if 0 <= cut < slash:
                slash = cut
        authority, tail = rest[:slash], rest[slash:]
        if "@" in authority:
            return f"{prefix}://{authority.rsplit('@', 1)[1]}{tail}"
        return text
    slash = len(text)
    for sep in ("/", "?", "#"):
        cut = text.find(sep)
        if 0 <= cut < slash:
            slash = cut
    head, tail = text[:slash], text[slash:]
    if "@" in head and ":" in head.split("@", 1)[0]:
        return f"{head.rsplit('@', 1)[1]}{tail}"
    return text


def _userinfo_secret_parts(url: str) -> List[str]:
    """Raw (and percent-encoded) user/password fragments of a proxy URL,
    extracted leniently so malformed values still yield their secrets."""
    parts: List[str] = []
    try:
        split = urlsplit(str(url))
        candidates = [split.username, split.password]
    except Exception:
        candidates = []
    for cand in candidates:
        if cand:
            parts.append(str(cand))
            encoded = quote(str(cand), safe="")
            if encoded != str(cand):
                parts.append(encoded)
    # Whole userinfo block as it appears before the last '@'.
    m = _USERINFO_RE.search(str(url))
    if m and m.group("userinfo") not in parts:
        parts.append(m.group("userinfo"))
    # Lenient authority parse (malformed brackets/whitespace defeat urlsplit):
    authority = _authority_of(str(url))
    if "@" in authority:
        userinfo = authority.rsplit("@", 1)[0]
        if userinfo and userinfo not in parts:
            parts.append(userinfo)
        if ":" in userinfo:
            for piece in userinfo.split(":", 1):
                if piece and piece not in parts:
                    parts.append(piece)
    return [p for p in parts if p]


def _credential_remnant(text: str) -> bool:
    """True when a credential-shaped authority remnant survives redaction."""
    authority = _authority_of(text)
    return "@" in authority and ":" in authority.rsplit("@", 1)[0]


def _erase_proxy_value(value: Any) -> str:
    """Best-effort erase of one proxy flag value, valid or malformed.

    Redacts normally; if any extracted secret fragment still appears in the
    result, or a credential-shaped remnant survives, the whole value is
    replaced with ``***`` — a flag value is a proxy argument by position,
    so erasing it wholesale is always safe.
    """
    raw = str(value)
    cleaned = redact_proxy_url(raw)
    for secret in _userinfo_secret_parts(raw):
        if len(secret) >= 2 and secret in cleaned:
            return _MASK
    if _credential_remnant(cleaned):
        return _MASK
    return cleaned


def _redact_query_string(query: str) -> str:
    if not query:
        return query
    pairs = parse_qsl(query, keep_blank_values=True)
    if not pairs:
        return query
    out = []
    for key, value in pairs:
        if key.lower() in _SENSITIVE_QUERY_KEYS:
            out.append(f"{key}={_MASK}")
        else:
            out.append(f"{key}={quote(value, safe='')}" if value else f"{key}")
    return "&".join(out)


def redact_proxy_url(url: Any) -> str:
    """Return a log-safe rendering of a proxy URL.

    Strips userinfo entirely and drops the query and fragment *entirely*
    (proxy query strings carry session/token material whose keys cannot be
    trusted to be benign); scheme, host, port and path survive so an
    operator can still tell *which* endpoint failed. Empty/None input
    becomes ``""``.
    """
    if url is None:
        return ""
    raw = str(url).strip()
    if not raw:
        return ""

    try:
        split = urlsplit(raw)
    except Exception:
        split = None

    if split is not None and split.netloc:
        host = split.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        try:
            port = split.port
        except ValueError:
            port = None
            # Unparseable port (e.g. a token swallowed trailing prose
            # punctuation): keep the leading digit run of the port segment.
            seg = split.netloc.rsplit("@", 1)[-1].rsplit(":", 1)[-1]
            digits = ""
            for ch in seg:
                if not ch.isdigit():
                    break
                digits += ch
            if digits and int(digits) <= 65535:
                port = int(digits)
        netloc = host
        if port is not None:
            netloc = f"{host}:{port}"
        return urlunsplit((split.scheme, netloc, split.path, "", ""))

    # No netloc (or urlsplit rejected the value): bare "user:pass@host:port",
    # a malformed scheme URL, or a bare host/token string. Query/fragment are
    # dropped wholesale, exactly like the netloc path, then the authority is
    # stripped aggressively — malformed values (unbalanced brackets,
    # whitespace-bearing passwords) defeat both urlsplit and the anchored
    # regexes, so last-@ authority stripping is the reliable erase.
    text = raw.split("?", 1)[0].split("#", 1)[0]
    text = _aggressive_strip_authority(text)
    text = _USERINFO_RE.sub(rf"\g<scheme>", text)
    text = _aggressive_strip_authority(text)
    if _credential_remnant(text):
        return _MASK
    if "://" not in text and "@" not in text:
        head = text.split("/", 1)[0]
        if ":" in head:
            _user, _pw = head.split(":", 1)
            if _pw and not _pw.isdigit():
                # Bare credential token ("user:pass" as a flag value).
                return _MASK
    return text


_PROXY_SCHEMES = frozenset({"http", "https", "socks5", "socks5h", "socks4", "socks4a"})


def normalize_proxy_route(
    proxy_url: Any = None,
    require_proxy: bool = False,
    what: str = "request",
) -> Optional[str]:
    """Normalize and validate one caller-supplied explicit proxy route.

    This is the single gate every request-scoped proxy API runs *first*,
    before any branching, cache use or network/subprocess access:

    * ``None`` with ``require_proxy`` → refuse (RuntimeError).
    * Blank/whitespace-only with ``require_proxy`` → refuse (RuntimeError);
      whitespace-only *without* the requirement is still a malformed
      intended route and is rejected (ValueError) rather than silently
      degrading to a direct connection. ``""`` alone means "no route".
    * Internal whitespace/control characters, an unsupported scheme, a
      missing host or an invalid port → rejected (ValueError).
    * Valid routes are returned cleaned: surrounding whitespace stripped,
      a bare ``host:port`` gains ``socks5h://`` and ``socks5``/``socks4``
      are upgraded to ``socks5h``/``socks4a`` so DNS resolves at the proxy
      (same rule as the warm-tunnel pool).

    Error messages never echo the input at all — fixed reasons only —
    because a malformed credentialed value can defeat safe rendering.
    """
    if proxy_url is None:
        if require_proxy:
            raise RuntimeError(
                f"Refusing unproxied {what}: require_proxy is set but no "
                "explicit proxy_url was supplied (no direct network access attempted)."
            )
        return None

    raw = str(proxy_url)
    stripped = raw.strip()
    if not stripped:
        if require_proxy:
            raise RuntimeError(
                f"Refusing unproxied {what}: require_proxy is set but the "
                "explicit proxy_url is blank (no direct network access attempted)."
            )
        if raw:
            raise ValueError(
                f"Malformed proxy_url for {what}: whitespace-only route; "
                "supply a valid proxy URL or omit proxy_url entirely."
            )
        return None

    # Error messages below are fixed reasons ONLY — the input is never
    # echoed, not even "safely" rendered: a malformed credentialed URL can
    # defeat the redactor (unbalanced brackets, embedded whitespace), and
    # a validation error must never become the leak.
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in stripped):
        raise ValueError(
            f"Malformed proxy_url for {what}: "
            "whitespace/control characters are not allowed in a proxy route."
        )

    normalized = stripped if "://" in stripped else f"socks5h://{stripped}"
    low = normalized.lower()
    if low.startswith("socks5://"):
        normalized = "socks5h://" + normalized[len("socks5://"):]
    elif low.startswith("socks4://"):
        normalized = "socks4a://" + normalized[len("socks4://"):]

    try:
        parts = urlsplit(normalized)
    except ValueError:
        raise ValueError(f"Malformed proxy_url for {what}: unparseable URL.") from None
    if parts.scheme.lower() not in _PROXY_SCHEMES:
        raise ValueError(
            f"Malformed proxy_url for {what}: unsupported scheme "
            "(expected http/https/socks5/socks5h/socks4/socks4a)."
        )
    if not parts.hostname:
        raise ValueError(f"Malformed proxy_url for {what}: missing host.")
    try:
        _port = parts.port
    except ValueError:
        raise ValueError(f"Malformed proxy_url for {what}: invalid port.") from None
    return normalized


def _redact_embedded_url(match: "re.Match[str]") -> str:
    return redact_proxy_url(match.group(0))


def redact_proxy_text(text: Any, proxy_url: Any = None) -> str:
    """Redact proxy credentials from free-form error/log text.

    Accepts strings, exceptions (their ``str()``/``repr()`` may echo a proxy
    URL) or arbitrary objects. When ``proxy_url`` is given, its exact string
    form plus its raw/percent-encoded user and password fragments are removed
    first — this catches credentials even where the URL was mangled by a
    transport library. URL-shaped substrings are then redacted generally, so
    callers that do not know the URL still cannot leak one.
    """
    if text is None:
        return ""
    if isinstance(text, BaseException):
        rendered = str(text) or repr(text)
    else:
        rendered = str(text)
    if not rendered:
        return rendered

    if proxy_url:
        raw_url = str(proxy_url).strip()
        if raw_url:
            rendered = rendered.replace(raw_url, redact_proxy_url(raw_url))
            for secret in _userinfo_secret_parts(raw_url):
                rendered = rendered.replace(secret, _MASK)

    def _flag_value(match: "re.Match[str]") -> str:
        return f"{match.group('flag')}{match.group('sep')}{_erase_proxy_value(match.group('value'))}"

    def _flag_repr(match: "re.Match[str]") -> str:
        return f"{match.group('prefix')}{_erase_proxy_value(match.group('value'))}{match.group('suffix')}"

    def _flag_attached(match: "re.Match[str]") -> str:
        return f"{match.group('flag')}{_erase_proxy_value(match.group('value'))}"

    rendered = _FLAG_SEP_RE.sub(_flag_value, rendered)
    rendered = _FLAG_REPR_RE.sub(_flag_repr, rendered)
    rendered = _FLAG_ATTACHED_RE.sub(_flag_attached, rendered)
    rendered = _USERINFO_RE.sub(rf"\g<scheme>", rendered)
    rendered = _BARE_CRED_RE.sub(lambda m: m.group(3), rendered)
    rendered = _URL_RE.sub(_redact_embedded_url, rendered)

    def _mask_query(match: "re.Match[str]") -> str:
        chunk = match.group("query")
        prefix, query = chunk[0], chunk[1:]
        if "#" in query:
            query, frag = query.split("#", 1)
            frag = f"#{frag}"
        else:
            frag = ""
        return f"{prefix}{_redact_query_string(query)}{frag}"

    rendered = _QUERY_RE.sub(_mask_query, rendered)
    return rendered


_PROXY_FLAGS = frozenset({"-x", "--proxy", "-proxy", "--proxies"})


def redact_proxy_argv(argv: Optional[Iterable[Any]], proxy_url: Any = None) -> List[str]:
    """Return a log-safe copy of a command argv (e.g. DDM/Omega ``-proxy``).

    Flag-aware: the value of ``-x``/``-proxy``/``--proxy`` is redacted as a
    whole whether it arrives as the following element, ``--proxy=<url>`` or
    attached (``-x<url>``) — including bare scheme-less credentialed values
    that generic text redaction cannot attribute. Every other element goes
    through :func:`redact_proxy_text`, so no credential a transport pasted
    into another argument can reach logs or status lines.
    """
    if not argv:
        return []
    items = [str(arg) for arg in argv]
    out: List[str] = []
    i = 0
    while i < len(items):
        tok = items[i]
        if tok in _PROXY_FLAGS and i + 1 < len(items):
            out.append(tok)
            out.append(_erase_proxy_value(items[i + 1]))
            i += 2
            continue
        attached = None
        for flag in ("--proxy=", "-proxy=", "--proxies="):
            if tok.startswith(flag):
                attached = (flag, tok[len(flag):])
                break
        if attached is None and tok.startswith("-x") and len(tok) > 2 and (
            "://" in tok[2:] or "@" in tok[2:]
        ):
            attached = ("-x", tok[2:])
        if attached is not None:
            out.append(f"{attached[0]}{_erase_proxy_value(attached[1])}")
            i += 1
            continue
        out.append(redact_proxy_text(tok, proxy_url=proxy_url))
        i += 1
    return out
