"""Shared HTTPS-only HTTP transport helpers for urllib and httpx (zero GTK/GLib)."""

from __future__ import annotations

import urllib.parse
import urllib.request
from typing import Any

try:
    import httpx
except ImportError:  # pragma: no cover - stdlib fallback when httpx is absent
    httpx = None  # type: ignore[assignment]


class HttpsTransportError(ValueError):
    """Raised when a request or redirect target violates HTTPS-only transport policy."""


def validate_https_url(
    url: str,
    *,
    error_cls: type[Exception] = HttpsTransportError,
) -> str:
    """Validate that `url` uses `https://` with a non-empty host."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise error_cls(f"Refusing non-HTTPS URL: {url}")
    return url


class HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject any HTTP redirect that downgrades from HTTPS to a non-HTTPS URL."""

    error_cls: type[Exception] = HttpsTransportError

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        validate_https_url(resolved, error_cls=self.error_cls)
        return super().redirect_request(req, fp, code, msg, headers, resolved)


_DEFAULT_URLOPEN = urllib.request.urlopen
_HTTPS_OPENER = urllib.request.build_opener(HttpsOnlyRedirectHandler)


def open_https_url(
    req: urllib.request.Request,
    *,
    timeout: float = 30.0,
    error_cls: type[Exception] = HttpsTransportError,
) -> Any:
    """Open an HTTPS request via urllib, rejecting non-HTTPS redirects or final URLs."""
    validate_https_url(req.full_url, error_cls=error_cls)
    try:
        if urllib.request.urlopen is not _DEFAULT_URLOPEN:
            resp = urllib.request.urlopen(req, timeout=timeout)
        else:
            resp = _HTTPS_OPENER.open(req, timeout=timeout)
    except HttpsTransportError as exc:
        if error_cls is HttpsTransportError:
            raise
        raise error_cls(str(exc)) from exc

    geturl = getattr(resp, "geturl", None)
    if callable(geturl):
        final_url = geturl()
        if final_url:
            try:
                validate_https_url(str(final_url), error_cls=error_cls)
            except Exception:
                resp.close()
                raise
    return resp


def create_https_async_client(
    *,
    timeout: float = 30.0,
    error_cls: type[Exception] = HttpsTransportError,
) -> Any:
    """Create an `httpx.AsyncClient` that rejects non-HTTPS requests and redirect downgrades."""
    if httpx is None:
        raise RuntimeError("httpx is not installed")

    async def _on_request(request: Any) -> None:
        validate_https_url(str(request.url), error_cls=error_cls)

    async def _on_response(response: Any) -> None:
        validate_https_url(str(response.url), error_cls=error_cls)
        if 300 <= int(response.status_code) < 400:
            location = response.headers.get("location")
            if location:
                resolved = urllib.parse.urljoin(str(response.url), str(location))
                validate_https_url(resolved, error_cls=error_cls)

    return httpx.AsyncClient(
        follow_redirects=True,
        timeout=timeout,
        event_hooks={"request": [_on_request], "response": [_on_response]},
    )
