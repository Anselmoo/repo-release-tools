"""One JSON GET shared by the registry, GitHub and GitLab clients (stdlib only).

Every failure becomes a :class:`FetchError`, so callers can tell "the server says
this does not exist" (HTTP 404) from "no usable answer". Error texts never contain
the request, so a credential in a header cannot leak through them.
"""

from __future__ import annotations

import http.client
import json
import re
import urllib.error
import urllib.parse
import urllib.request

TOKEN_RE = re.compile(r"[!-~]+")
"""What an API token may consist of."""

_SCP_URL_RE = re.compile(r"^(?:[^@/:]+@)?(?P<host>[^@/:]+):(?P<path>[^:]+)$")


class FetchError(Exception):
    """A GET request without a usable answer.

    Attributes:
        missing: ``True`` only when the server answered HTTP 404.
    """

    def __init__(self, detail: str, *, missing: bool = False) -> None:
        """Store the human-readable *detail* and whether the resource is *missing*."""
        super().__init__(detail)
        self.missing = missing


def fetch_json(request: str | urllib.request.Request, *, timeout: int = 10) -> object:
    """GET *request* and return the decoded JSON document.

    Args:
        request: URL or prepared request.
        timeout: Socket timeout in seconds.

    Returns:
        The decoded JSON value.

    Raises:
        FetchError: On any HTTP error status, network failure or undecodable body.
    """
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise FetchError(f"HTTP {exc.code}", missing=exc.code == 404) from None
    except urllib.error.URLError as exc:
        raise FetchError(str(exc.reason)) from None
    except http.client.HTTPException as exc:
        raise FetchError(f"broken HTTP answer ({type(exc).__name__})") from None
    except OSError as exc:
        raise FetchError(str(exc) or type(exc).__name__) from None
    except ValueError:
        raise FetchError("the answer is not valid JSON") from None


def quote_path_segment(segment: str) -> str:
    """Percent-encode one URL path segment, closing the dot-segment gap.

    ``.`` is an RFC 3986 unreserved character, so ``quote()`` never encodes it. A
    segment that is *exactly* ``.`` or ``..`` would survive as a literal dot-segment
    that a proxy could remove (RFC 3986 section 5.2.4), escaping the intended path
    prefix (CWE-22).
    """
    quoted = urllib.parse.quote(segment, safe="")
    if quoted in (".", ".."):
        quoted = quoted.replace(".", "%2E")
    return quoted


def split_remote_url(url: str) -> tuple[str, str] | None:
    """Return host and path of a git remote URL, or ``None`` for a local path or plain HTTP.

    Accepts the https, ssh and scp-like forms, with or without credentials, port and
    ``.git`` suffix.
    """
    text = url.strip()
    if "://" in text:
        try:
            parts = urllib.parse.urlsplit(text)
        except ValueError:
            return None
        if parts.scheme not in ("https", "ssh"):
            return None
        host, path = parts.hostname or "", parts.path
    elif match := _SCP_URL_RE.match(text):
        host, path = match["host"].lower(), match["path"]
    else:
        return None
    return host, path.strip("/").removesuffix(".git")
