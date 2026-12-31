"""Low-level HTTP client for the dCache REST API.

Wraps ``httpx`` and takes care of authentication, parsing JSON
responses, turning HTTP errors into ADA exceptions, debug logging of
requests, and streaming Server-Sent Events. Library users normally use
:class:`~ada.client.AdaClient` instead.
"""

from __future__ import annotations

import html
import json
import logging
import re
import ssl
from typing import Any, Callable, Iterator, Optional, Sequence
from urllib.parse import urlsplit

import httpx

from ada.auth import AuthProvider, is_outside
from ada.exceptions import (
    AdaAPIAddressError,
    AdaAPIError,
    AdaAuthenticationError,
    AdaForbiddenError,
    AdaNotFoundError,
)
from ada.utils import encode_path

logger = logging.getLogger("ada.api")

# Characters of a response body to show in the debug output.
_MAX_LOGGED_BODY = 500

# Reasons dCache gives for a 401 that don't say what is wrong. Other
# reasons do, e.g. "macaroon login denied: Invalid macaroon [...]:
# Client fails to match IP caveat ip:192.0.2.0/24".
_GENERIC_401_REASONS = {"", "login failed", "unauthorized"}


def authentication_error(
    response: httpx.Response, auth: AuthProvider, url: Optional[str] = None
) -> AdaAuthenticationError:
    """Build the error for a 401 response, with dCache's reason if it gave one.

    dCache usually puts the reason in the HTTP status line (the body is
    empty), so it is only available over HTTP/1.1. Sometimes the status
    line is generic and the reason is in the body: JSON with a
    ``message``, or the title of an HTML page, e.g. "Error 401 macaroon
    has been revoked". When there is no
    specific reason, a hint for the authentication method is given
    instead.

    Shared between DcacheAPI (REST) and the WebDAV client.

    Args:
        response: The 401 response.
        auth: The authentication method that was used.
        url: The URL that the credentials were sent to. Defaults to the
            API.

    Returns:
        The error, to be raised by the caller.
    """
    reason = response.reason_phrase.strip()
    if reason.lower() in _GENERIC_401_REASONS:
        reason = _reason_from_body(response) or reason
    if reason.lower() in _GENERIC_401_REASONS:
        message = (
            f"dCache rejected the credentials ({auth.describe()}). "
            f"{auth.rejection_hint(url)}"
        )
    else:
        message = f"dCache rejected the credentials ({auth.describe()}): {reason}"
        if "revoked" in reason.lower():
            message += (
                ". It can't be used anymore. Ask whoever gave it to you for a new one."
            )
    return AdaAuthenticationError(message, reason=reason)


def _reason_from_body(response: httpx.Response) -> str:
    """Get the reason for an error from the body.

    The REST API answers with JSON, e.g. ``{"message": "macaroon has
    been revoked", ...}``; other doors with an HTML page with a title
    like "Error 401 macaroon has been revoked". Returns an empty string
    if there is no such message or title.
    """
    try:
        text = response.text
    except httpx.ResponseNotRead:
        try:
            response.read()
            text = response.text
        except httpx.HTTPError:
            return ""
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if isinstance(data, dict) and isinstance(data.get("message"), str):
        return " ".join(data["message"].split())[:300]
    match = re.search(r"<title>(.*?)</title>", text, re.IGNORECASE | re.DOTALL)
    if not match:
        return ""
    title = html.unescape(" ".join(match.group(1).split()))
    return re.sub(r"^Error \d{3}\s*", "", title)[:300]


def build_ssl_kwargs(auth: AuthProvider, verify: bool) -> dict[str, Any]:
    """Build the TLS settings for an ``httpx.Client``.

    Shared between :class:`DcacheAPI` (REST) and the WebDAV client,
    since both need the same client certificate handling for proxy
    authentication.

    Args:
        auth: The authentication method. For proxy authentication, its
            SSL context holds the client certificate.
        verify: Verify the server's TLS certificate.

    Returns:
        Keyword arguments for ``httpx.Client``, with ``verify=False``,
        with an SSL context as ``verify``, or empty (the httpx defaults).
    """
    kwargs: dict[str, Any] = {}
    if verify is False:
        kwargs["verify"] = False
        return kwargs
    ssl_ctx = auth.get_ssl_context()
    if ssl_ctx:
        kwargs["verify"] = ssl_ctx
    return kwargs


# Reasons OpenSSL gives when the server doesn't answer with TLS, e.g.
# because it's a GridFTP door (which sends "220 ..." first), an xrootd
# door (which closes the connection), or a plain HTTP server. Which one
# depends on the OpenSSL version. Other TLS errors, e.g. an untrusted
# certificate, come from a real TLS server and are left alone.
_NOT_TLS_REASONS = {
    "WRONG_VERSION_NUMBER",
    "RECORD_LAYER_FAILURE",
    "UNEXPECTED_EOF_WHILE_READING",
}


def _not_tls_error(exc: BaseException) -> Optional[ssl.SSLError]:
    """Return the TLS error behind ``exc`` if the server didn't speak TLS."""
    seen = set()
    error: Optional[BaseException] = exc
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, ssl.SSLCertVerificationError):
            return None
        if isinstance(error, ssl.SSLEOFError) or (
            isinstance(error, ssl.SSLError) and error.reason in _NOT_TLS_REASONS
        ):
            return error
        error = error.__cause__ or error.__context__
    return None


class _Client(httpx.Client):
    """An ``httpx.Client`` that lets DcacheAPI explain connection errors.

    Every request, including streams and redirects, goes through
    :meth:`send`, so this is the one place to catch them.
    """

    def __init__(
        self,
        on_connect_error: Callable[[httpx.ConnectError], Optional[Exception]],
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._on_connect_error = on_connect_error

    def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        try:
            return super().send(request, **kwargs)
        except httpx.ConnectError as exc:
            error = self._on_connect_error(exc)
            if error is None:
                raise
            raise error from exc


def _api_from_well_known(client: httpx.Client, url: httpx.URL, used: str) -> str:
    """Ask a dCache service where the instance's REST API is.

    Sites in WLCG publish their tape REST API on their WebDAV doors
    in ``/.well-known/wlcg-tape-rest-api``, e.g. ``{"endpoints":
    [{"uri": "https://dcache.example.org:3880/api/v1/tape", ...}]}``;
    without ``/tape``, that's the REST API. Other doors (e.g. S3)
    and most other sites don't publish it; then the user gets the
    general hint. The request is sent without a token or password.

    Args:
        client: The HTTP client to use.
        url: A URL on the server to ask.
        used: The API address that is already used.

    Returns:
        The REST API address, or an empty string if it can't be
        found, is the address already used, or is dCache's example
        (``example.org``).
    """
    well_known = f"{url.scheme}://{url.netloc.decode()}/.well-known/wlcg-tape-rest-api"
    try:
        response = client.get(well_known, timeout=10.0)
        logger.debug("Asked %s for the REST API address: %d %s",
                     well_known, response.status_code, response.reason_phrase)
        data = response.json() if response.status_code == 200 else None
    except (httpx.HTTPError, ValueError) as exc:
        logger.debug("Could not read %s: %s", well_known, exc)
        return ""
    endpoints = data.get("endpoints") if isinstance(data, dict) else None
    if not endpoints:
        logger.debug("%s lists no endpoints", well_known)
    for endpoint in endpoints if isinstance(endpoints, list) else []:
        uri = endpoint.get("uri") if isinstance(endpoint, dict) else None
        if not isinstance(uri, str) or not uri.rstrip("/").endswith("/tape"):
            logger.debug("Skipping endpoint %r: not a tape REST API", uri)
            continue
        api = uri.rstrip("/")[: -len("/tape")]
        host = httpx.URL(api).host
        if host == "example.org" or host.endswith(".example.org"):
            logger.debug("Skipping endpoint %s: dCache's example, not "
                         "configured by the admin", uri)
            continue
        if httpx.URL(api) == httpx.URL(used):
            logger.debug("Skipping endpoint %s: that's the API address "
                         "already used", uri)
            continue
        logger.debug("Found REST API address %s in %s", api, well_known)
        return api
    return ""


def api_path_error(
    error: AdaAPIAddressError, verify: bool = True, tokenfile_door: Optional[str] = None
) -> AdaAPIAddressError:
    """Add the published REST API address to the error for a wrong API path.

    A token only works at the dCache instance that issued it, so the
    WebDAV door in the tokenfile is asked first, and then the server
    that the user gave. Both are asked without credentials: the user may
    have given any URL, so don't send a token there.

    Args:
        error: The error from :meth:`ada.config.AdaConfig.validate`.
        verify: Verify the server's TLS certificate.
        tokenfile_door: The WebDAV door in the tokenfile that is used,
            if any.

    Returns:
        An error with the address to use, or the same error if no
        server publishes one.
    """
    with httpx.Client(verify=verify, follow_redirects=True) as client:
        for server in (tokenfile_door, error.api):
            try:
                url = httpx.URL(server or "")
            except httpx.InvalidURL:
                continue
            if url.scheme != "https":
                continue
            suggested = _api_from_well_known(client, url, error.api)
            if suggested:
                break
        else:
            return error
    if server == tokenfile_door:
        source = f"Your tokenfile is for {url.scheme}://{url.netloc.decode()}, which"
    else:
        source = "This dCache instance"
    return AdaAPIAddressError(
        f"The API address {error.api} doesn't end with /api/v1 or /api/v2. "
        f"{source} says its REST API is at {suggested}. "
        f"Try --api {suggested}, or set api={suggested} in ada.conf.",
        api=error.api,
        suggested_api=suggested,
    )


class DcacheAPI:
    """Low-level HTTP client for the dCache REST API.

    All service modules use this client to make API calls. Redirects are
    followed. Requests time out after 30 seconds, or 300 seconds while
    reading the response.

    Args:
        base_url: URL of the REST API, e.g.
            ``"https://dcache.example.org:3880/api/v1"``.
        auth: The authentication method, which provides the headers,
            credentials or client certificate for each request.
        verify: Verify the server's TLS certificate. Disabling it logs a
            warning.
        debug: Log each request and response at debug level.
        trusted_doors: Hosts of WebDAV doors that credentials may be sent
            to, although dCache doesn't name them. In lowercase.
    """

    def __init__(
        self,
        base_url: str,
        auth: AuthProvider,
        verify: bool = True,
        debug: bool = False,
        trusted_doors: Sequence[str] = (),
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.auth = auth
        self.verify = verify
        self.debug = debug
        self.trusted_doors = tuple(trusted_doors)

        # Build httpx client with appropriate auth and SSL settings
        client_kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(30.0, read=300.0),
            "follow_redirects": True,
        }

        # verify: False to disable verification
        if verify is False:
            logger.warning("WARNING: You have disabled SSL verification, connection may be insecure!")
        client_kwargs.update(build_ssl_kwargs(auth, verify))

        self._client = _Client(self._connect_error, **client_kwargs)

    def _headers(
        self,
        accept: str = "application/json",
        content_type: Optional[str] = None,
    ) -> dict[str, str]:
        """Build request headers including auth."""
        headers: dict[str, str] = {"Accept": accept}
        headers.update(self.auth.headers())
        if content_type:
            headers["Content-Type"] = content_type
        return headers

    def _httpx_auth(self) -> Any:
        """Return httpx auth parameter if the provider needs it (e.g., netrc)."""
        return self.auth.get_httpx_auth()

    # ---- HTTP Methods ----

    def check_activity(self, purpose: str, *activities: str) -> None:
        """Check that a macaroon allows an operation, before requesting it.

        See :meth:`ada.auth.AuthProvider.check_activity`.
        """
        self.auth.check_activity(purpose, *activities)

    def check_paths(self, paths: list[str]) -> None:
        """Check that a macaroon gives access to all paths, before using them.

        For operations on several paths, and for bulk requests: dCache
        accepts those with a path that the macaroon doesn't allow, and
        that path only fails later.

        Only a path that seems to be outside the macaroon's path costs a
        request: dCache decides, because it may be a symlink to a path
        that is allowed.

        Args:
            paths: The dCache paths.

        Raises:
            AdaForbiddenError: If dCache refuses a path.
        """
        allowed = self.auth.macaroon_path()
        if allowed is None:
            return
        for path in paths:
            if is_outside(path, allowed):
                try:
                    self.get(f"namespace/{encode_path(path)}")
                except AdaNotFoundError:
                    pass  # it is allowed; let the operation handle this

    def get(
        self,
        endpoint: str,
        params: Optional[dict[str, str]] = None,
        accept: str = "application/json",
        timeout: Optional[float] = None,
    ) -> Any:
        """Send a GET request.

        Args:
            endpoint: API endpoint, relative to the base URL, e.g.
                ``"namespace/%2Fpnfs%2Fdata"``.
            params: Query parameters.
            accept: Value of the Accept header.
            timeout: Seconds to wait for the answer, instead of the
                client's default timeouts. Connecting gets half of it
                per address, so that a host with an IPv4 and an IPv6
                address that both don't answer also takes no longer.

        Returns:
            The parsed JSON response, the response text if it isn't
            JSON, or None if the response is empty.

        Raises:
            AdaAuthenticationError: If dCache rejected the credentials
                (HTTP 401).
            AdaForbiddenError: If access is forbidden (HTTP 403).
            AdaNotFoundError: If the resource does not exist (HTTP 404).
            AdaAPIError: For other HTTP errors (status 400 and higher).
        """
        url = f"{self.base_url}/{endpoint.lstrip('/')}"
        if self.debug:
            logger.debug("GET %s%s", url, f" params={params}" if params else "")
        extra = {} if timeout is None else {
            # httpx tries each address of the host with the full connect timeout.
            "timeout": httpx.Timeout(timeout, connect=timeout / 2),
        }
        response = self._client.get(
            url, headers=self._headers(accept=accept), params=params,
            auth=self._httpx_auth(), **extra,
        )
        return self._handle_response(response)

    def get_absolute(
        self,
        url: str,
        accept: str = "application/json",
    ) -> Any:
        """Send a GET request to a URL outside the REST API base path.

        Used for endpoints that live alongside the REST API rather than
        under it (e.g. ``/scripts/config.js``, used for WebDAV door
        discovery), while reusing the same authentication, TLS and
        timeout settings.

        Args:
            url: The complete URL.
            accept: Value of the Accept header.

        Returns:
            The parsed JSON response, the response text if it isn't
            JSON, or None if the response is empty.

        Raises:
            AdaAuthenticationError: If dCache rejected the credentials
                (HTTP 401).
            AdaForbiddenError: If access is forbidden (HTTP 403).
            AdaNotFoundError: If the resource does not exist (HTTP 404).
            AdaAPIError: For other HTTP errors (status 400 and higher).
        """
        if self.debug:
            logger.debug("GET (absolute) %s", url)
        response = self._client.get(
            url, headers=self._headers(accept=accept), auth=self.auth.get_httpx_auth(url),
        )
        return self._handle_response(response)

    def post(
        self,
        endpoint: str,
        json: Optional[dict[str, Any]] = None,
        data: Optional[str] = None,
        content_type: str = "application/json",
        accept: str = "application/json",
    ) -> Any:
        """Send a POST request, with a JSON body or other data.

        Args:
            endpoint: API endpoint, relative to the base URL.
            json: Body to send as JSON. Takes precedence over ``data``.
            data: Body to send as text, if ``json`` is not given.
            content_type: Value of the Content-Type header.
            accept: Value of the Accept header.

        Returns:
            The parsed JSON response, the response text if it isn't
            JSON, or None if the response is empty.

        Raises:
            AdaAuthenticationError: If dCache rejected the credentials
                (HTTP 401).
            AdaForbiddenError: If access is forbidden (HTTP 403).
            AdaNotFoundError: If the resource does not exist (HTTP 404).
            AdaAPIError: For other HTTP errors (status 400 and higher).
        """
        url = f"{self.base_url}/{endpoint.lstrip('/')}"
        if self.debug:
            logger.debug("POST %s body=%s", url, json or data)
        kwargs: dict[str, Any] = {
            "headers": self._headers(accept=accept, content_type=content_type),
            "auth": self._httpx_auth(),
        }
        if json is not None:
            kwargs["json"] = json
        elif data is not None:
            kwargs["content"] = data
        response = self._client.post(url, **kwargs)
        return self._handle_response(response)

    def post_raw(
        self,
        endpoint: str,
        json: Optional[dict[str, Any]] = None,
    ) -> httpx.Response:
        """Send a POST request with a JSON body, and return the raw response.

        For callers that need the response headers, like bulk requests.
        HTTP errors are not turned into exceptions: check the status code
        of the response.

        Args:
            endpoint: API endpoint, relative to the base URL.
            json: Body to send as JSON.

        Returns:
            The response.
        """
        url = f"{self.base_url}/{endpoint.lstrip('/')}"
        if self.debug:
            logger.debug("POST (raw) %s body=%s", url, json)
        response = self._client.post(
            url,
            headers=self._headers(content_type="application/json"),
            json=json,
            auth=self._httpx_auth(),
        )
        self._log_response(response)
        return response

    def delete(self, endpoint: str) -> Any:
        """Send a DELETE request.

        Args:
            endpoint: API endpoint, relative to the base URL.

        Returns:
            The parsed JSON response, the response text if it isn't
            JSON, or None if the response is empty.

        Raises:
            AdaAuthenticationError: If dCache rejected the credentials
                (HTTP 401).
            AdaForbiddenError: If access is forbidden (HTTP 403).
            AdaNotFoundError: If the resource does not exist (HTTP 404).
            AdaAPIError: For other HTTP errors (status 400 and higher).
        """
        url = f"{self.base_url}/{endpoint.lstrip('/')}"
        if self.debug:
            logger.debug("DELETE %s", url)
        response = self._client.delete(url, headers=self._headers(), auth=self._httpx_auth())
        return self._handle_response(response)

    def patch(
        self,
        endpoint: str,
        json: Optional[dict[str, Any]] = None,
    ) -> Any:
        """Send a PATCH request with a JSON body.

        Args:
            endpoint: API endpoint, relative to the base URL.
            json: Body to send as JSON.

        Returns:
            The parsed JSON response, the response text if it isn't
            JSON, or None if the response is empty.

        Raises:
            AdaAuthenticationError: If dCache rejected the credentials
                (HTTP 401).
            AdaForbiddenError: If access is forbidden (HTTP 403).
            AdaNotFoundError: If the resource does not exist (HTTP 404).
            AdaAPIError: For other HTTP errors (status 400 and higher).
        """
        url = f"{self.base_url}/{endpoint.lstrip('/')}"
        if self.debug:
            logger.debug("PATCH %s body=%s", url, json)
        response = self._client.patch(
            url,
            headers=self._headers(content_type="application/json"),
            json=json,
            auth=self._httpx_auth(),
        )
        return self._handle_response(response)

    def stream_sse(
        self,
        endpoint: str,
        last_event_id: Optional[str] = None,
        timeout: int = 3600,
    ) -> Iterator[dict[str, str]]:
        """Open a Server-Sent Events (SSE) connection and yield the events.

        Args:
            endpoint: API endpoint of the event channel, relative to the
                base URL.
            last_event_id: Resume after this event, by sending it as the
                Last-Event-ID header.
            timeout: Close the connection when no data arrives for this
                many seconds.

        Yields:
            Each event as a dict with the keys ``event``, ``data`` and
            ``id``, each only present if the event has it. Data of
            multiple ``data:`` lines is joined with newlines.

        Raises:
            AdaAuthenticationError: If dCache rejected the credentials
                (HTTP 401).
            AdaForbiddenError: If access is forbidden (HTTP 403).
            AdaNotFoundError: If the resource does not exist (HTTP 404).
            AdaAPIError: For other HTTP errors (status 400 and higher).
        """
        url = f"{self.base_url}/{endpoint.lstrip('/')}"
        headers = self._headers(accept="text/event-stream")
        if last_event_id:
            headers["Last-Event-ID"] = last_event_id

        with self._client.stream(
            "GET",
            url,
            headers=headers,
            timeout=httpx.Timeout(30.0, read=float(timeout)),
            auth=self._httpx_auth(),
        ) as response:
            if response.status_code >= 400:
                # Read full body for error handling
                response.read()
                self._handle_response(response)

            current_event: dict[str, str] = {}
            for line in response.iter_lines():
                if not line:
                    # Empty line = event boundary
                    if current_event:
                        yield current_event
                        current_event = {}
                    continue

                if line.startswith(":"):
                    # Comment line, skip
                    continue

                if ":" in line:
                    field, _, value = line.partition(":")
                    value = value.lstrip(" ")
                else:
                    field = line
                    value = ""

                if field == "event":
                    current_event["event"] = value
                elif field == "data":
                    # Data can span multiple lines
                    if "data" in current_event:
                        current_event["data"] += "\n" + value
                    else:
                        current_event["data"] = value
                elif field == "id":
                    current_event["id"] = value

            # Yield any remaining event
            if current_event:
                yield current_event

    # ---- Response Handling ----

    def _namespace_path(self, url: httpx.URL) -> Optional[str]:
        """Return the dCache path of a ``namespace/`` API URL, or None.

        Namespace paths are encoded as a single URL segment (see
        ``encode_path``), so the decoded URL path after the namespace
        endpoint is the dCache path, e.g.
        ``.../api/v1/namespace/%2Fpnfs%2Fdata?optional=true`` → ``/pnfs/data``.
        """
        prefix = httpx.URL(self.base_url).path.rstrip("/") + "/namespace/"
        if url.path.startswith(prefix):
            return url.path[len(prefix):]
        return None

    def _connect_error(self, exc: httpx.ConnectError) -> Optional[AdaAPIAddressError]:
        """Explain a connection to the API address that didn't speak TLS.

        Returns:
            The error to raise instead, or None to raise ``exc`` itself,
            e.g. for a host that doesn't exist or an untrusted certificate.
        """
        try:
            url = exc.request.url
        except RuntimeError:  # no request attached
            return None
        tls_error = _not_tls_error(exc)
        if tls_error is None or not self._is_api_url(url):
            return None
        logger.debug("TLS handshake with %s failed: %s", url, tls_error)
        parts = urlsplit(self.base_url)
        server = f"{parts.scheme}://{parts.netloc}"
        return AdaAPIAddressError(
            f"The server at {server} doesn't speak HTTPS: are you sure it's "
            "a dCache API? Check --api, $ada_api or api= in ada.conf.",
            api=self.base_url,
        )

    def _is_api_url(self, url: httpx.URL) -> bool:
        """Whether a URL is under the API address.

        Compares the parsed parts, not the text: httpx drops a default
        port, so ``https://host:443/api/v1`` gives requests to
        ``https://host/api/v1/...``.
        """
        base = httpx.URL(self.base_url)
        return (
            (url.scheme, url.host, url.port) == (base.scheme, base.host, base.port)
            and url.path.startswith(base.path.rstrip("/") + "/")
        )

    @staticmethod
    def _first_url(response: httpx.Response) -> httpx.URL:
        """The URL that was requested, before any redirects."""
        first = response.history[0] if response.history else response
        return first.request.url

    def _is_api_response(self, response: httpx.Response) -> bool:
        """Whether an error response seems to come from the dCache REST API.

        The REST API answers errors with a JSON object, e.g.
        ``{"detail": "No such file or directory ...", "title": "Not
        Found", "status": "404"}``. A WebDAV door answers with plain
        text (``Path not found: ...``), a web server with HTML. Only
        requests to the API address are checked, and an empty body
        counts as the API's, so as not to blame the address without
        evidence.
        """
        if not self._is_api_url(self._first_url(response)):
            return True
        text = response.text
        if not text.strip():
            return True
        try:
            return isinstance(json.loads(text), dict)
        except ValueError:
            return False

    def _api_address_error(self, response: httpx.Response) -> AdaAPIAddressError:
        """Build the error for a response that didn't come from the REST API.

        If the server is another dCache service, e.g. a WebDAV door,
        the instance may publish its REST API address (see
        :func:`_api_from_well_known`), which is then suggested. An S3
        service, such as dCache's S3 door, sends no ``Server`` header,
        but can be recognized by its ``x-amz-request-id`` header; it
        doesn't publish the REST API address.
        """
        server = response.headers.get("server", "")
        answer = f"{response.status_code} {response.reason_phrase}".strip()
        suggested = ""
        if server.lower().startswith("dcache"):
            what = "another dCache service, such as a WebDAV door"
            suggested = _api_from_well_known(self._client, response.url, self.base_url)
        elif "x-amz-request-id" in response.headers:
            what = "an S3 service, such as dCache's S3 door"
        elif server:
            what = f"a server that isn't dCache ({server})"
        else:
            what = "an unknown server"
        message = (
            f"The API address {self.base_url} doesn't seem to point to a "
            f"dCache REST API: it looks like {what}, which answered {answer}."
        )
        if suggested:
            message += (
                f" This dCache instance says its REST API is at {suggested}. "
                f"Try --api {suggested}, or set api={suggested} in ada.conf."
            )
        else:
            message += (
                " Check --api, $ada_api or api= in ada.conf. The address "
                "usually includes a port, e.g. "
                "https://dcache.example.org:3880/api/v1."
            )
        return AdaAPIAddressError(
            message,
            api=self.base_url,
            status_code=response.status_code,
            server=server,
            suggested_api=suggested,
        )

    def _log_response(self, response: httpx.Response) -> None:
        """Log a response, if debug is on.

        The reason phrase matters: for a 401, dCache gives the reason
        only there, and the body is empty.
        """
        if not self.debug:
            return
        body = response.text or "(empty)"
        if len(body) > _MAX_LOGGED_BODY:
            body = f"{body[:_MAX_LOGGED_BODY]}... ({len(body)} characters in total)"
        logger.debug("Response: HTTP %d %s: %s", response.status_code, response.reason_phrase, body)

    def _handle_response(self, response: httpx.Response) -> Any:
        """Map HTTP status codes to exceptions and parse JSON responses."""
        self._log_response(response)

        status = response.status_code

        if status == 401:
            raise authentication_error(response, self.auth)
        if status in (403, 404) and not self._is_api_response(response):
            raise self._api_address_error(response)
        if status == 404:
            path = self._namespace_path(response.url)
            raise AdaNotFoundError(
                f"Not found: {path if path is not None else response.url}",
                url=str(response.url),
            )
        if status == 403:
            path = self._namespace_path(response.url)
            message = f"Permission denied: {path if path is not None else response.url}"
            hint = self.auth.path_hint(path) if path is not None else ""
            raise AdaForbiddenError(
                f"{message}. {hint}" if hint else message,
                response_body=response.text,
            )
        if status == 422:
            raise AdaAPIError(
                "Unprocessable entity",
                status_code=422,
                response_body=response.text,
            )
        if status >= 400:
            raise AdaAPIError(
                f"API error {status}: {response.text[:200]}",
                status_code=status,
                response_body=response.text,
            )

        # Success responses
        if not response.text:
            return None

        content_type = response.headers.get("content-type", "")
        if "application/json" in content_type:
            try:
                return response.json()
            except Exception:
                return response.text
        return response.text

    # ---- Path Encoding ----

    @staticmethod
    def encode_path(path: str) -> str:
        """URL-encode a dCache path, see :func:`ada.utils.encode_path`.

        Args:
            path: dCache path.

        Returns:
            The encoded path.
        """
        return encode_path(path)

    # ---- Lifecycle ----

    def close(self) -> None:
        """Close the network connections."""
        self._client.close()
