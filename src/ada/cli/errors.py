"""Error messages and debug output of ``ada-cli``.

Users see a readable message when something goes wrong, not a traceback.
Only a bug in ADA, or any error with ``--debug``, shows a traceback.
"""
from __future__ import annotations

import logging
import platform
import re
import sys
import traceback
from typing import Optional

import httpx

from ada.config import load_config
from ada.exceptions import AdaError
from ada.utils import get_version

ISSUES_URL = "https://github.com/sara-nl/dcache-pyclient/issues"

logger = logging.getLogger("ada.cli")


# ---- Credentials ----

# Debug output ends up in tickets and emails. ADA doesn't log credentials,
# but they may be part of e.g. a URL that the user or dCache gave.
_SECRETS = [
    # Links with a token, one-time transfer URLs, tokenfile lines
    (re.compile(r"((?:authz|dcache-http-uuid|dcache-http-ref|bearer_token)\s*=\s*)[^&\s\"']+"), r"\1<hidden>"),
    (re.compile(r"(Bearer\s+)[\w.~+/=-]{20,}", re.IGNORECASE), r"\1<hidden>"),
    # JWTs, and macaroons (V1, base64)
    (re.compile(r"\beyJ[\w-]+\.[\w-]+\.[\w-]+"), "<hidden token>"),
    (re.compile(r"\bMDA[\w+/-]{40,}={0,2}"), "<hidden token>"),
    # https://user:password@host
    (re.compile(r"(https?://)[^/\s@]+@"), r"\1<hidden>@"),
]


def hide_credentials(text: str) -> str:
    """Replace anything that looks like a token or password."""
    for pattern, replacement in _SECRETS:
        text = pattern.sub(replacement, text)
    return text


# ---- Debug output ----


class _DebugFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return hide_credentials(super().format(record))


def debug_in_config() -> bool:
    """Whether debug is on in a config file or ``$ada_debug``.

    Warnings and errors about config files are left to the command itself,
    which reads them again; otherwise the user would see them twice, or
    get a traceback.
    """
    config_logger = logging.getLogger("ada.config")
    was_disabled = config_logger.disabled
    config_logger.disabled = True
    try:
        return load_config().debug
    except (AdaError, OSError):
        return False
    finally:
        config_logger.disabled = was_disabled


def enable_debug_output() -> None:
    """Show ADA's debug log, with the API requests and responses, on stderr."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(_DebugFormatter("%(asctime)s %(levelname)s: %(message)s"))
    ada_logger = logging.getLogger("ada")
    ada_logger.addHandler(handler)
    ada_logger.setLevel(logging.DEBUG)
    logger.debug(
        "ADA %s, Python %s, httpx %s, %s",
        get_version(), platform.python_version(), httpx.__version__, platform.platform(),
    )


# ---- Errors ----


def _server(exc: httpx.HTTPError) -> str:
    """The server a failed request was sent to, without path or credentials."""
    try:
        url = exc.request.url
    except RuntimeError:  # httpx doesn't know the request
        return "the server"
    port = f":{url.port}" if url.port else ""
    return f"{url.scheme}://{url.host}{port}"


def describe_error(exc: BaseException) -> Optional[str]:
    """Describe an error for the user.

    Args:
        exc: The exception that ended the command.

    Returns:
        The message, or None if ADA should not have let this exception
        happen, i.e. it's a bug.
    """
    if isinstance(exc, AdaError):
        return str(exc)
    if isinstance(exc, httpx.TimeoutException):
        return (
            f"No answer from {_server(exc)} in time. It may be busy or down, or a "
            "firewall may block the connection. Try again later."
        )
    if isinstance(exc, httpx.ConnectError):
        if "CERTIFICATE_VERIFY_FAILED" in str(exc):
            return f"Can't verify the certificate of {_server(exc)}: {exc}"
        return (
            f"Can't connect to {_server(exc)}: {exc}. Check the address and "
            "your network connection."
        )
    if isinstance(exc, httpx.HTTPError):
        return f"The connection with {_server(exc)} failed: {exc or type(exc).__name__}"
    if isinstance(exc, httpx.InvalidURL):
        return f"Invalid URL: {exc}. Check the API address."
    if isinstance(exc, OSError):
        if exc.strerror and exc.filename is not None:
            return f"{exc.strerror}: {exc.filename}"
        return str(exc) or type(exc).__name__
    if isinstance(exc, re.error):
        return f"Invalid regular expression '{exc.pattern}': {exc}"
    if isinstance(exc, EOFError):
        return (
            "ADA needs an answer to a question, but can't read it from the "
            "terminal. In scripts, use --force with delete."
        )
    if type(exc).__module__.partition(".")[0] == "liboidcagent":
        return f"Can't get a token from oidc-agent: {exc}"
    return None


def report_error(exc: Exception, debug: bool = False) -> None:
    """Print an error on stderr, with a traceback for bugs or in debug mode."""
    message = describe_error(exc)
    if debug or message is None:
        text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        print(hide_credentials(text), file=sys.stderr)
    if message is None:
        message = (
            f"Unexpected error: {type(exc).__name__}: {exc}\n"
            f"This is probably a bug in ADA. Please report it at {ISSUES_URL}, "
            "with the output above. Check first that it doesn't contain "
            "anything confidential, such as file names."
        )
    print(f"ERROR: {hide_credentials(message)}", file=sys.stderr)
