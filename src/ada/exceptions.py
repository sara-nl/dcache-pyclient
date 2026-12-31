"""Exception hierarchy for ADA.

All exceptions inherit from :class:`AdaError`, so you can catch all
ADA errors at once, or only specific ones::

    AdaError
    ├── AdaConfigError
    │   └── AdaAPIAddressError
    ├── AdaSecurityError
    ├── AdaAuthError
    │   ├── AdaNoAuthMethodError
    │   ├── AdaTokenExpiredError
    │   └── AdaTokenPermissionError
    ├── AdaAuthenticationError
    ├── AdaAPIError
    │   ├── AdaNotFoundError
    │   └── AdaForbiddenError
    ├── AdaPathError
    ├── AdaTransferError
    └── AdaValidationError

Note that :class:`AdaAuthError` is about your credentials before they
are sent (e.g. an expired token), while :class:`AdaAuthenticationError`
means dCache rejected them.

Example::

    from ada import AdaClient
    from ada.exceptions import AdaError, AdaNotFoundError

    try:
        with AdaClient(tokenfile="~/macaroon.conf") as client:
            client.list("/pnfs/example.org/data/run1")
    except AdaNotFoundError:
        print("Directory not found")
    except AdaError as exc:
        print(f"ADA error: {exc}")
"""

from __future__ import annotations


class AdaError(Exception):
    """Base class for all ADA errors."""


class AdaConfigError(AdaError):
    """The configuration is invalid, e.g. an API URL without ``https://``."""


class AdaAPIAddressError(AdaConfigError):
    """The API address doesn't seem to point to a dCache REST API, e.g.
    because the port is missing, so it points to a WebDAV door or a web
    server instead, or because it doesn't end with ``/api/v1``.

    Attributes:
        api: The API address that was used.
        status_code: The HTTP status code the server answered with; 0 if
            ADA refused the address without asking the server.
        server: The server's ``Server`` header; empty if it sent none.
        suggested_api: The REST API address that the dCache instance
            itself publishes, if it could be found; empty otherwise.
    """

    def __init__(
        self,
        message: str,
        api: str = "",
        status_code: int = 0,
        server: str = "",
        suggested_api: str = "",
    ) -> None:
        super().__init__(message)
        self.api = api
        self.status_code = status_code
        self.server = server
        self.suggested_api = suggested_api


class AdaSecurityError(AdaError):
    """A credentials or config file is readable or writable by others.

    Fix the file permissions, e.g. with ``chmod 600 <file>``.
    """


class AdaAuthError(AdaError):
    """The credentials can't be used: none were found, a file is missing,
    or a token can't be decoded."""


class AdaNoAuthMethodError(AdaAuthError):
    """No authentication method was specified anywhere."""


class AdaTokenExpiredError(AdaAuthError):
    """The token or proxy has expired, or expires within 60 seconds.

    Attributes:
        seconds_ago: How many seconds ago it expired; 0 if it has not
            expired yet but is about to.
    """

    def __init__(self, message: str, seconds_ago: int = 0) -> None:
        super().__init__(message)
        self.seconds_ago = seconds_ago


class AdaTokenPermissionError(AdaAuthError):
    """The token does not allow the operation, e.g. a macaroon without
    the ``DELETE`` activity when deleting, or an OIDC token without the
    ``storage.stage`` scope when staging."""


class AdaAuthenticationError(AdaError):
    """dCache rejected the credentials (HTTP 401).

    Attributes:
        reason: The reason dCache gave, e.g. ``"macaroon login denied:
            ... Client fails to match IP caveat ip:192.0.2.0/24"``, or
            just ``"login failed"``; empty if it gave none.
    """

    def __init__(self, message: str, reason: str = "") -> None:
        super().__init__(message)
        self.reason = reason


class AdaAPIError(AdaError):
    """The dCache API returned an error.

    Attributes:
        status_code: The HTTP status code, e.g. 400 or 500; 0 if the
            error didn't come with one.
        response_body: The body of the API response, which often
            explains the error.
    """

    def __init__(
        self, message: str, status_code: int = 0, response_body: str = ""
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.response_body = response_body


class AdaNotFoundError(AdaAPIError):
    """The file, directory or request does not exist (HTTP 404).

    Attributes:
        url: The full API URL that returned the 404; empty if unknown.
    """

    def __init__(self, message: str, url: str = "") -> None:
        super().__init__(message, status_code=404)
        self.url = url


class AdaForbiddenError(AdaAPIError):
    """dCache refused the operation, e.g. because your credentials don't
    give access to the path.

    Usually HTTP 403. When dCache refuses a bulk request (stage or
    unstage), ``status_code`` may also be 413 or 422.
    """

    def __init__(
        self, message: str, response_body: str = "", status_code: int = 403
    ) -> None:
        super().__init__(message, status_code=status_code, response_body=response_body)


class AdaPathError(AdaError):
    """A path can't be used for the operation, e.g. a directory where a
    file is expected, a target that already exists, or a missing parent
    directory."""


class AdaTransferError(AdaError):
    """An upload or download could not be done.

    For example: no WebDAV door could be found, a redirect was refused,
    the checksums don't match, or the file is only on tape and must be
    staged first.
    """


class AdaValidationError(AdaError):
    """An argument is invalid, e.g. a lifetime in the wrong format, or
    both or neither of two alternative arguments are given."""
