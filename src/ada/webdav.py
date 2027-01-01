"""WebDAV client for uploading and downloading file content.

The dCache REST API (``api.py``) can manage metadata (list, stat, mkdir,
checksums, ...) but cannot transfer file *content*. That requires a
WebDAV door: a separate endpoint dCache exposes for PUT/GET, often on
a different host and/or port than the REST API.

This module:
- finds a suitable WebDAV door (``discover_webdav_door``), and
- performs the actual streaming PUT/GET (``WebdavClient``),

reusing the same :class:`~ada.auth.AuthProvider` as the REST API client,
since the same credentials (bearer token, X.509 proxy) are valid for
both. A netrc file may have a separate entry for the door's host.
"""
from __future__ import annotations

import logging
import os
import re
import socket
import threading
import time
from typing import TYPE_CHECKING, Any, BinaryIO, Callable, Iterator, Optional
from urllib.parse import quote, urljoin, urlparse
from urllib.request import getproxies

import httpx

from ada.api import authentication_error, build_ssl_kwargs
from ada.auth import AuthProvider, NetrcAuth, TokenAuth, TokenFileAuth
from ada.exceptions import (
    AdaAPIError,
    AdaAuthError,
    AdaError,
    AdaTransferError,
    AdaValidationError,
)

if TYPE_CHECKING:
    from ada.api import DcacheAPI

logger = logging.getLogger("ada.webdav")

MAX_REDIRECTS = 5
REDIRECT_STATUS_CODES = (301, 302, 303, 307, 308)

#: The door's answer (with status 500) when a transfer waited too long
#: for a mover, e.g. "Internal problem: No redirect from mover on pool
#: PoolName=pool1 PoolAddress=pool1@pool1Domain after 3 min".
_NO_MOVER = re.compile(r"No redirect from mover on pool (?:PoolName=)?(\S+).*? after (\d+ \w+)")

#: Seconds to wait for a connection.
CONNECT_TIMEOUT = 30.0
#: Seconds to wait until more data of an upload can be sent. While all
#: movers of a pool are busy, a transfer waits in a queue and the door
#: doesn't read the data. By default, the door gives up after 3 minutes
#: (``webdav.mover.timeout``), so wait longer, to get its answer.
SEND_TIMEOUT = 240.0
#: Seconds to wait for (more) data of a download.
DOWNLOAD_TIMEOUT = 300.0
#: Seconds to wait for dCache's answer when all data of an upload has
#: been sent. Some pools read the whole file again to compute the
#: checksum before dCache answers, so large files get more time.
UPLOAD_ANSWER_TIMEOUT = 600.0
UPLOAD_ANSWER_BYTES_PER_SECOND = 5e9 / 60

#: Seconds between two progress messages in the debug output.
PROGRESS_INTERVAL = 60.0
#: Seconds that a transfer waits before the user is told about it.
STALL_NOTICE_DELAY = 10.0


# ---- Door discovery ----


def discover_webdav_door(api: DcacheAPI, auth: AuthProvider) -> str:
    """Find a WebDAV door to use for uploads/downloads.

    Tries, in order:

    1. The ``url =`` entry that belongs to the token in an rclone-format
       tokenfile, if that's the active authentication method.
    2. The dCache-view configuration endpoint (``/scripts/config.js``).
    3. The ``/doors`` API, picking the best public HTTPS door.

    A user can always bypass discovery entirely by prepending a door to
    the remote path (e.g. ``https://dcache.example.org:2880/pnfs/...``).

    Args:
        api: Client for the REST API, used for steps 2 and 3.
        auth: The authentication method, used for step 1.

    Returns:
        URL of the door, e.g. ``"https://webdav.example.org:2880"``.

    Raises:
        AdaTransferError: If no WebDAV door could be found by any method,
            or the one in the tokenfile doesn't start with ``https://``.
    """
    if isinstance(auth, TokenFileAuth):
        if auth.door:
            if not auth.door.startswith("https://"):
                raise AdaTransferError(
                    f"The WebDAV door '{auth.door}' in '{auth.tokenfile}' doesn't start "
                    "with 'https://', so your token would go over the network "
                    "unencrypted. Correct the line that starts with 'url'."
                )
            logger.debug("WebDAV door from tokenfile: %s", auth.door)
            return auth.door

    door = _door_from_config_js(api)
    if door:
        logger.debug("WebDAV door from config.js: %s", door)
        return door

    door = _door_from_doors_api(api)
    if door:
        logger.debug("WebDAV door from /doors: %s", door)
        return door

    raise AdaTransferError(
        "Unable to determine a WebDAV door. Run with --debug for details, "
        "or work around this by prepending the door to the remote path, "
        "e.g. 'https://webdav.example.org/pnfs/...'."
    )


def split_door_and_path(target: str) -> tuple[Optional[str], str]:
    """Split an optional WebDAV door off a dCache path.

    ``https://door.example.org/pnfs/data/file`` gives the door
    ``https://door.example.org`` and the path ``/pnfs/data/file``.

    The path is a plain dCache path, not a URL-encoded one. So this
    doesn't use :mod:`urllib.parse`, which would cut off a file name at a
    ``;``, ``?`` or ``#``.

    Args:
        target: A dCache path, or a door followed by a dCache path.

    Returns:
        The door, or None for a path without one, and the path.

    Raises:
        AdaValidationError: If the door doesn't start with ``https://``:
            credentials would go over the network unencrypted. Or if it
            has no valid host.
    """
    if "://" not in target:
        return None, target
    scheme, _, rest = target.partition("://")
    if scheme.lower() != "https":
        raise AdaValidationError(f"The WebDAV door must start with 'https://': '{target}'.")
    host, slash, path = rest.partition("/")
    if not host or "?" in host or "#" in host:
        raise AdaValidationError(
            f"'{target}' has no valid host name. Give a WebDAV door and a path like this: "
            "'https://webdav.example.org:2880/pnfs/...'."
        )
    return f"https://{host}", slash + path or "/"


# Trusted hosts to name in an error message.
_MAX_SHOWN_HOSTS = 10


def check_door(api: DcacheAPI, door: str) -> None:
    """Refuse to send credentials to an unknown door.

    For a door that the user gave, instead of one from
    :func:`discover_webdav_door`: after a typing error, or with a URL from
    someone else, it can be any host. Nothing is sent to the door itself.

    The door is fine if its host is the API host, that of the door that
    belongs to the token, one with its own netrc entry, a trusted one in
    the configuration, or that of a door that dCache names. Only the last
    one costs requests. X.509 proxies are not checked, because the server
    doesn't get to see the private key.

    Args:
        api: Client for the REST API.
        door: URL of the door.

    Raises:
        AdaAuthError: If the door is unknown. The message names the hosts
            that are trusted, with the ports of their WebDAV doors, as far
            as known.
    """
    auth = api.auth
    host = _host(door)
    # Ports of the WebDAV doors on each trusted host, for the error message.
    # Trust is about hosts only. The port of the API is not one of a door.
    trusted: dict[str, set[int]] = {_host(api.base_url): set()}
    if isinstance(auth, NetrcAuth):
        if auth.has_entry_for(door):
            return
        credentials = f"the password for '{auth.hostname}'"
        fix = (
            f"add a line to '{auth.netrcfile}':\n"
            f"    machine {host} login <username> password <password>"
        )
    elif isinstance(auth, TokenAuth):
        if auth.door:
            _add_door(trusted, auth.door)
        if host in trusted:
            return
        credentials = "your token"
        fix = (
            "add its host name to 'trusted_doors' in ~/.ada/ada.conf:\n"
            f"    trusted_doors={','.join([*api.trusted_doors, host])}"
        )
    else:
        return

    if host in api.trusted_doors:
        logger.debug("%s is in trusted_doors", host)
        return
    config_js_door = _door_from_config_js(api) or ""
    config_js_host = _host(config_js_door)
    listed = None if host == config_js_host else _hosts_from_doors_api(api)
    if host == config_js_host or host in (listed or ()):
        logger.debug("dCache names %s as a WebDAV door", host)
        return

    if listed is None:
        problem = (
            f"ADA could not get the list of WebDAV doors from dCache (--debug shows why), so it "
            f"can't check '{host}', and doesn't send it {credentials}."
        )
    else:
        problem = (
            f"dCache doesn't name '{host}' as one of its WebDAV doors, so ADA doesn't send "
            f"it {credentials}."
        )
    # The most likely ones first, in case there are too many to show. Hosts
    # with a netrc entry are left out: most have nothing to do with dCache,
    # and users send error messages to others.
    for name in api.trusted_doors:
        trusted.setdefault(name, set())
    if config_js_host:
        _add_door(trusted, config_js_door)
    for name, ports in sorted((listed or {}).items()):
        trusted.setdefault(name, set()).update(ports)
    names = [_with_ports(name, ports) for name, ports in trusted.items()]
    logger.debug("Trusted hosts: %s", ", ".join(names))
    shown = names[:_MAX_SHOWN_HOSTS]
    if len(names) > _MAX_SHOWN_HOSTS:
        shown.append(f"and {len(names) - _MAX_SHOWN_HOSTS} more (--debug shows all)")
    host_list = "\n".join(f"    {line}" for line in shown)
    raise AdaAuthError(
        f"{problem}\nTrusted hosts:\n{host_list}\n"
        "Check the address, or leave the door out, so ADA finds one itself. "
        f"If the address is right, {fix}"
    )


def _host(url: str) -> str:
    """The host name in a URL, in lowercase; empty if there is none."""
    return urlparse(url).hostname or ""


def _add_door(hosts: dict[str, set[int]], door: str) -> None:
    """Add the host and port of a door's URL to a dict of ports per host."""
    hosts.setdefault(_host(door), set()).add(urlparse(door).port or 443)


def _with_ports(host: str, ports: set[int]) -> str:
    """Describe a host and the ports of its doors, if known."""
    if not ports:
        return host
    return f"{host} (port{'s' if len(ports) > 1 else ''} {', '.join(map(str, sorted(ports)))})"


def _hosts_from_doors_api(api: DcacheAPI) -> Optional[dict[str, set[int]]]:
    """The hosts of all WebDAV doors in the ``/doors`` API, with their ports.

    Including those that ADA wouldn't choose itself, e.g. because they
    only give access to some paths. None if dCache doesn't give a list.
    """
    try:
        doors = api.get("doors")
    except Exception as exc:
        logger.debug("Could not get the WebDAV doors from /doors: %s", exc)
        return None
    if not isinstance(doors, list):
        logger.debug("Could not get the WebDAV doors from /doors: the answer is not a list")
        return None
    hosts: dict[str, set[int]] = {}
    for door in doors:
        if door.get("protocol") != "https":
            continue
        for address in door.get("addresses") or []:
            ports = hosts.setdefault(address.lower(), set())
            if door.get("port"):
                ports.add(door["port"])
    return hosts


def _door_from_config_js(api: DcacheAPI) -> Optional[str]:
    """Read the WebDAV door from the dCache-view ``/scripts/config.js`` endpoint."""
    api_server = re.sub(r"/api/v\d+$", "", api.base_url)
    try:
        data = api.get_absolute(f"{api_server}/scripts/config.js")
    except Exception as exc:
        logger.debug("Could not get WebDAV door from config.js: %s", exc)
        return None
    if not isinstance(data, dict):
        return None
    door = data.get("dcache-view.endpoints.webdav") or None
    if door and not door.startswith("https://"):
        logger.debug("Ignoring the WebDAV door from config.js, which has no https: %s", door)
        return None
    return door


def _door_from_doors_api(api: DcacheAPI) -> Optional[str]:
    """Pick the best public HTTPS door from the ``/doors`` API.

    Preference: door must serve https, root '/', with read+write access
    to '/'; among those, prefer more tags (more "publicly advertised"),
    then port 443, then lowest reported load.
    """
    try:
        doors = api.get("doors")
    except Exception as exc:
        logger.debug("Could not get WebDAV door from /doors: %s", exc)
        return None
    if not isinstance(doors, list):
        return None

    candidates = [
        door
        for door in doors
        if door.get("protocol") == "https"
        and door.get("root") == "/"
        and "/" in (door.get("readPaths") or [])
        and "/" in (door.get("writePaths") or [])
        and door.get("addresses")
    ]
    if not candidates:
        return None

    candidates.sort(
        key=lambda door: (
            -len(door.get("tags") or []),
            door.get("port") != 443,
            door.get("load", 0),
        )
    )
    best = candidates[0]
    return f"{best['protocol']}://{best['addresses'][0]}:{best['port']}"


# ---- Timeouts and dead connections ----


def _upload_timeout(size: int, stall_timeout: float) -> httpx.Timeout:
    """Timeouts for uploading a file of ``size`` bytes.

    The write timeout applies while data is being sent, the read timeout
    when all data has been sent and dCache may compute the checksum.
    """
    return httpx.Timeout(
        CONNECT_TIMEOUT,
        write=stall_timeout,
        read=UPLOAD_ANSWER_TIMEOUT + size / UPLOAD_ANSWER_BYTES_PER_SECOND,
    )


def _duration(seconds: float) -> str:
    """E.g. ``"4 minutes"`` or ``"90 seconds"``."""
    if seconds >= 120 and seconds % 60 == 0:
        return f"{seconds / 60:.0f} minutes"
    return f"{seconds:g} seconds"


def _keepalive_options() -> list[tuple[int, int, int]]:
    """Socket options to notice within a few minutes that a connection is dead.

    The operating system then checks a silent connection after 60
    seconds, and gives up after 8 checks, 15 seconds apart, without an
    answer. This also keeps firewalls from dropping a connection that is
    silent while dCache computes a checksum.
    """
    options = [(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)]
    # Linux calls the first one TCP_KEEPIDLE, macOS TCP_KEEPALIVE
    # (which Python only knows since 3.10).
    for name, value in (
        ("TCP_KEEPIDLE", 60), ("TCP_KEEPALIVE", 60), ("TCP_KEEPINTVL", 15), ("TCP_KEEPCNT", 8),
    ):
        if hasattr(socket, name):
            options.append((socket.IPPROTO_TCP, getattr(socket, name), value))
    return options


def _transport_kwargs(ssl_kwargs: dict[str, Any]) -> dict[str, Any]:
    """The TLS settings and keepalive, as arguments for ``httpx.Client``.

    httpx ignores ``$HTTPS_PROXY`` and the like when it gets its own
    transport, so don't use keepalive when such a proxy is set.
    """
    if any(scheme in getproxies() for scheme in ("http", "https", "all")):
        return ssl_kwargs
    return {"transport": httpx.HTTPTransport(socket_options=_keepalive_options(), **ssl_kwargs)}


# ---- Progress ----


class _Progress:
    """Log the progress of one transfer request.

    At debug level, logs how far the transfer is every
    :data:`PROGRESS_INTERVAL` seconds, also when nothing happens, to show
    at which byte a transfer hangs, and once more when it ends or fails.

    Logs one warning if dCache doesn't accept or send data for
    :data:`STALL_NOTICE_DELAY` seconds. That excludes connecting, waiting
    for the local disk, and waiting for the answer when all data of an
    upload has been sent.

    Args:
        upload: Whether this is an upload, not a download.
        total: Size of the file in bytes, None if not known (yet).
        stall_timeout: Seconds after which a waiting transfer fails, for
            the warning.
    """

    def __init__(self, upload: bool, stall_timeout: float, total: Optional[int] = None) -> None:
        self.upload = upload
        self.total = total
        self.done = 0
        #: Since when dCache has to accept or send data; None while it
        #: doesn't have to, e.g. when connecting.
        self.waiting_since: Optional[float] = None
        self._stall_timeout = stall_timeout
        self._start = time.monotonic()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    def __enter__(self) -> "_Progress":
        # Threads, because the transfer itself may be waiting.
        if logger.isEnabledFor(logging.DEBUG):
            self._start_thread(self._report)
        if self._stall_timeout > STALL_NOTICE_DELAY:
            self._start_thread(self._warn_if_stalled)
        return self

    def _start_thread(self, target: Callable[[], None]) -> None:
        thread = threading.Thread(target=target, daemon=True)
        self._threads.append(thread)
        thread.start()

    def __exit__(self, exc_type: Optional[type], *args: object) -> None:
        self._stop.set()
        for thread in self._threads:
            thread.join()
        failed = exc_type is not None and not issubclass(exc_type, AdaError)
        if not (self.done or failed):
            return  # only a redirect or an error status
        seconds = time.monotonic() - self._start
        logger.debug(
            "%s%s in %.1f seconds (%s)", "Transfer stopped: " if failed else "",
            self._amount(), seconds, self._speed(self.done, seconds),
        )

    def _report(self) -> None:
        before, then = 0, self._start
        while not self._stop.wait(PROGRESS_INTERVAL):
            done, now = self.done, time.monotonic()
            if self.upload and done == self.total:
                status = "waiting for dCache's answer"
            elif done == before:
                status = f"no progress in the last {now - then:.0f} seconds"
            else:
                status = self._speed(done - before, now - then)
            logger.debug("%s, %s", self._amount(), status)
            before, then = done, now

    def _warn_if_stalled(self) -> None:
        wait = STALL_NOTICE_DELAY
        while not self._stop.wait(wait):
            if self.done == self.total:
                return
            since = self.waiting_since
            waited = time.monotonic() - since if since is not None else 0
            if waited >= STALL_NOTICE_DELAY:
                if self.upload:
                    problem = "doesn't accept data at the moment"
                elif self.done:
                    problem = f"hasn't sent any data for {_duration(STALL_NOTICE_DELAY)}"
                else:
                    problem = "hasn't sent any data yet"
                logger.warning(
                    "dCache %s. It may be busy with other transfers. Waiting for at most %s...",
                    problem, _duration(self._stall_timeout),
                )
                return
            wait = STALL_NOTICE_DELAY - waited

    def trace(self, event: str, info: dict[str, Any]) -> None:
        """For httpx's ``trace`` extension: notice that a request has been sent."""
        if event == "http11.send_request_headers.complete":
            self.waiting_since = time.monotonic()

    def _amount(self) -> str:
        text = f"{'Sent' if self.upload else 'Received'} {self.done}"
        if self.total is None:
            return f"{text} bytes"
        percentage = 100 * self.done / self.total if self.total else 100
        return f"{text} of {self.total} bytes ({percentage:.1f}%)"

    @staticmethod
    def _speed(size: int, seconds: float) -> str:
        return f"{size / 1e6 / max(seconds, 1e-6):.1f} MB/s"


class _CountingReader:
    """A file to upload, that keeps track of how much of it has been sent.

    httpx asks for the next part when the previous one has been sent.
    ``fileno`` lets httpx find the size, for the Content-Length header.
    """

    def __init__(self, handle: BinaryIO, progress: _Progress) -> None:
        self._handle = handle
        self._progress = progress
        self.fileno = handle.fileno

    def read(self, size: int = -1) -> bytes:
        self._progress.done = self._handle.tell()
        self._progress.waiting_since = None  # now we wait for the local disk
        data = self._handle.read(size)
        self._progress.waiting_since = time.monotonic()
        return data

    def __iter__(self) -> Iterator[bytes]:
        return iter(lambda: self.read(65536), b"")


def _loggable(url: str) -> str:
    """A URL without credentials: a transfer URL's query may authorize it."""
    parsed = urlparse(url)
    host = parsed.netloc.rpartition("@")[2]
    return f"{parsed.scheme}://{host}{parsed.path}{'?<hidden>' if parsed.query else ''}"


def _log_response(response: httpx.Response) -> None:
    logger.debug("Response: HTTP %d %s", response.status_code, response.reason_phrase)


# ---- Streaming PUT/GET ----


def _origin(url: str) -> tuple[str, str, int]:
    """Scheme, host and port of a URL, with the default port filled in."""
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    port = parsed.port or (443 if scheme == "https" else 80)
    return scheme, (parsed.hostname or "").lower(), port


class WebdavClient:
    """Streaming upload/download over WebDAV, reusing an AuthProvider.

    By default, redirects are only followed if they stay on https: a
    dCache WebDAV door redirecting to a plain http pool would otherwise
    silently downgrade the connection. Pass ``allow_insecure_redirects``
    to override this (matching the Bash version's behavior). At most 5
    redirects are followed. A token or password is sent only to the
    door, not to the target of a redirect: a door may redirect a
    transfer to a pool, with a URL that authorizes the transfer by
    itself.

    A transfer may take as long as it needs, but not without progress:
    it fails if no data can be sent for 4 minutes (see
    ``upload_stall_timeout``) or no data arrives for 5 minutes. After 10
    seconds without progress, it logs a warning on the ``ada.webdav``
    logger. When all data of an upload has been sent, dCache gets 10
    minutes to answer, plus 1 minute for every 5 GB, since it may have to
    compute the checksum.

    Args:
        door: URL of the WebDAV door, e.g.
            ``"https://webdav.example.org:2880"``.
        auth: The authentication method, the same one as for the REST
            API.
        verify: Verify the server's TLS certificate.
        allow_insecure_redirects: Also follow redirects to plain
            ``http://`` addresses.
        upload_stall_timeout: Seconds that an upload may wait until more
            data can be sent, e.g. because the pool is busy. Defaults
            to :data:`SEND_TIMEOUT`.
    """

    def __init__(
        self,
        door: str,
        auth: AuthProvider,
        verify: bool = True,
        allow_insecure_redirects: bool = False,
        upload_stall_timeout: Optional[float] = None,
    ) -> None:
        self.upload_stall_timeout = (
            SEND_TIMEOUT if upload_stall_timeout is None else upload_stall_timeout
        )
        self.door = door.rstrip("/")
        self._door_origin = _origin(self.door)
        self.auth = auth
        self.allow_insecure_redirects = allow_insecure_redirects

        client_kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(CONNECT_TIMEOUT, read=DOWNLOAD_TIMEOUT),
            "follow_redirects": False,  # we follow redirects manually, see _next_url
        }
        client_kwargs.update(_transport_kwargs(build_ssl_kwargs(auth, verify)))
        self._client = httpx.Client(**client_kwargs)

    def url_for(self, path: str) -> str:
        """Build the WebDAV URL for a dCache path.

        Args:
            path: dCache path.

        Returns:
            The door URL followed by the URL-encoded path, with ``/``
            left as it is.
        """
        return f"{self.door}{quote(path, safe='/')}"

    def upload(
        self,
        local_path: str,
        remote_path: str,
        extra_headers: Optional[dict[str, str]] = None,
    ) -> None:
        """Upload a local file to a dCache path with an HTTP PUT.

        The file is streamed from disk, so it is never fully in memory.

        Args:
            local_path: Local file to upload.
            remote_path: dCache path to write to.
            extra_headers: Additional HTTP headers, e.g. ``Content-MD5``.

        Raises:
            AdaTransferError: On too many redirects or an insecure
                redirect, or if the connection is lost or gives no
                progress. The file may have arrived in dCache then.
            AdaAuthenticationError: If dCache rejected the credentials.
            AdaAPIError: If the server returns another HTTP error status.
        """
        url = self.url_for(remote_path)
        credentials = self._credentials()
        size = os.path.getsize(local_path)
        timeout = _upload_timeout(size, self.upload_stall_timeout)

        for _ in range(MAX_REDIRECTS + 1):
            headers, httpx_auth = self._request_auth(url, credentials, extra_headers)
            logger.debug("PUT %s (%d bytes)", _loggable(url), size)
            try:
                with open(local_path, "rb") as handle, _Progress(
                    True, self.upload_stall_timeout, size
                ) as progress:
                    response = self._client.put(
                        url, headers=headers, content=_CountingReader(handle, progress),
                        auth=httpx_auth, timeout=timeout,
                    )
            except httpx.WriteTimeout as exc:
                raise AdaTransferError(
                    f"The upload of '{local_path}' stopped: no data could be sent "
                    f"for {_duration(self.upload_stall_timeout)}. dCache may be "
                    "busy with other transfers. Try again later, or wait longer: set "
                    "upload_stall_timeout=<seconds> in ada.conf."
                ) from exc
            except (httpx.ReadTimeout, httpx.ReadError, httpx.WriteError,
                    httpx.RemoteProtocolError) as exc:
                if isinstance(exc, httpx.ReadTimeout):
                    problem = f"no answer from dCache within {timeout.read / 60:.0f} minutes"
                else:
                    problem = f"the connection was lost ({exc})"
                raise AdaTransferError(
                    f"The upload of '{local_path}' failed: {problem}. The file may "
                    "have arrived in dCache. This command checks that, and uploads "
                    "the file if it's not there:\n"
                    f"    ada-cli upload --verify-checksum '{local_path}' '{remote_path}'"
                ) from exc
            _log_response(response)
            if response.status_code in REDIRECT_STATUS_CODES:
                url = self._next_url(response)
                continue
            self._raise_for_status(response, f"The upload of '{local_path}'")
            return

        raise AdaTransferError(f"Too many redirects while uploading to '{remote_path}'.")

    def download(self, remote_path: str, local_path: str) -> None:
        """Download a dCache file to a local path with an HTTP GET.

        The data is streamed to disk, so it is never fully in memory. An
        existing local file is overwritten.

        Args:
            remote_path: dCache path to read.
            local_path: Local file to write.

        Raises:
            AdaTransferError: On too many redirects or an insecure
                redirect, or if the connection is lost or no data
                arrives for 5 minutes. The local file is incomplete then.
            AdaAuthenticationError: If dCache rejected the credentials.
            AdaAPIError: If the server returns another HTTP error status.
        """
        try:
            self._download(remote_path, local_path)
        except (httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError) as exc:
            if isinstance(exc, httpx.ReadTimeout):
                problem = f"no data arrived for {DOWNLOAD_TIMEOUT / 60:.0f} minutes"
            else:
                problem = f"the connection was lost ({exc})"
            message = f"The download of '{remote_path}' failed: {problem}."
            if os.path.exists(local_path):
                message += (
                    f" The local file '{local_path}' is incomplete. Remove it "
                    "before you try again."
                )
            raise AdaTransferError(message) from exc

    def _download(self, remote_path: str, local_path: str) -> None:
        url = self.url_for(remote_path)
        credentials = self._credentials()

        for _ in range(MAX_REDIRECTS + 1):
            headers, httpx_auth = self._request_auth(url, credentials)
            logger.debug("GET %s", _loggable(url))
            with _Progress(False, DOWNLOAD_TIMEOUT) as progress, self._client.stream(
                "GET", url, headers=headers, auth=httpx_auth,
                extensions={"trace": progress.trace},
            ) as response:
                _log_response(response)
                if response.status_code in REDIRECT_STATUS_CODES:
                    url = self._next_url(response)
                    continue
                if response.status_code >= 400:
                    response.read()
                    self._raise_for_status(response, f"The download of '{remote_path}'")
                length = response.headers.get("content-length", "")
                if length.isdigit() and "content-encoding" not in response.headers:
                    progress.total = int(length)
                with open(local_path, "wb") as out:
                    for chunk in response.iter_bytes():
                        progress.waiting_since = None  # now we wait for the local disk
                        out.write(chunk)
                        progress.done += len(chunk)
                        progress.waiting_since = time.monotonic()
                return

        raise AdaTransferError(f"Too many redirects while downloading '{remote_path}'.")

    # ---- Internal ----

    def _credentials(self) -> tuple[dict[str, str], Any]:
        """The auth headers and httpx auth to send to the door."""
        return dict(self.auth.headers()), self.auth.get_httpx_auth(self.door)

    def _request_auth(
        self,
        url: str,
        credentials: tuple[dict[str, str], Any],
        extra_headers: Optional[dict[str, str]] = None,
    ) -> tuple[dict[str, str], Any]:
        """Headers and httpx auth for a request to ``url``.

        Credentials go only to the door. A door may redirect a transfer
        to a pool, with a URL that authorizes the transfer by itself, so
        a token or password is not sent there. (An X.509 proxy is still
        offered in the TLS handshake, which doesn't reveal its key.)
        """
        auth_headers, httpx_auth = credentials
        headers: dict[str, str] = {}
        if _origin(url) == self._door_origin:
            headers.update(auth_headers)
        else:
            httpx_auth = None
        if extra_headers:
            headers.update(extra_headers)
        return headers, httpx_auth

    def _next_url(self, response: httpx.Response) -> str:
        """Validate a redirect response and return the target URL."""
        location = response.headers.get("location")
        if not location:
            raise AdaTransferError(
                f"Redirect response ({response.status_code}) without a Location header."
            )
        target = urljoin(str(response.url), location)
        if urlparse(target).scheme != "https" and not self.allow_insecure_redirects:
            raise AdaTransferError(
                f"Refusing to follow insecure redirect to '{target}'. "
                "Use --allow-insecure-redirects to override."
            )
        return target

    def _raise_for_status(self, response: httpx.Response, transfer: str) -> None:
        """Raise an error for an HTTP error status.

        ``transfer`` starts the message, e.g. ``"The upload of 'file1'"``.
        """
        if response.status_code == 401:
            raise authentication_error(response, self.auth, self.door)
        no_mover = _NO_MOVER.search(response.text) if response.status_code >= 500 else None
        if no_mover:
            pool, waited = no_mover.groups()
            raise AdaAPIError(
                f"{transfer} did not start: dCache had no free transfer slot within "
                f"{waited}. It is probably busy with other transfers. Try again later.\n"
                f"dCache's answer: HTTP {response.status_code}, No redirect from mover "
                f"on pool {pool} after {waited}",
                status_code=response.status_code,
                response_body=response.text,
            )
        if response.status_code >= 400:
            raise AdaAPIError(
                f"WebDAV error {response.status_code}: {response.text[:200]}",
                status_code=response.status_code,
                response_body=response.text,
            )

    def close(self) -> None:
        """Close the network connections."""
        self._client.close()

    def __enter__(self) -> "WebdavClient":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
