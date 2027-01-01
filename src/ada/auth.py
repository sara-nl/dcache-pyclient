"""Authentication for ADA, and inspection of tokens.

Each authentication method is an :class:`AuthProvider`: a bearer token
(:class:`TokenAuth`, :class:`TokenFileAuth`, :class:`TokenOidcAgentAuth`),
a netrc file (:class:`NetrcAuth`) or an X.509 proxy certificate
(:class:`ProxyAuth`). :func:`resolve_auth` picks the method from, in
order of precedence (matching the Bash version):

1. Explicit arguments (highest)
2. Environment variables
3. Config file values (lowest)

The module also decodes JWT/OIDC tokens and macaroons, checks their
expiry and permissions, and checks a macaroon's IP caveat against this
system's public IP address.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import base64
import json
import posixpath
import re
import shlex
import time
from datetime import datetime, timezone
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator, Optional
from urllib.parse import parse_qs, urlparse
import ssl

import httpx
from ada.exceptions import AdaAuthError, AdaNoAuthMethodError, AdaTokenExpiredError, AdaTokenPermissionError
from ada.utils import check_file_permissions
from ada.x509utils import (
    VOMS_EXTENSION_OID,
    find_extension,
    pem_certs,
    voms_ac_validity,
    x509_validity,
)


if TYPE_CHECKING:
    from ada.config import AdaConfig

logger = logging.getLogger("ada.auth")


class AuthProvider(ABC):
    """Base class for all authentication methods.

    Subclasses provide the request headers and, where needed, httpx
    credentials or an SSL context with a client certificate.
    """

    @abstractmethod
    def headers(self) -> dict[str, str]:
        """Get the HTTP headers that authenticate a request.

        Returns:
            The headers, e.g. an Authorization header with a bearer
            token. Empty for methods that authenticate otherwise.
        """

    @abstractmethod
    def method_name(self) -> str:
        """Get the short name of the method.

        Returns:
            ``"token"``, ``"netrc"`` or ``"proxy"``.
        """

    def describe(self) -> str:
        """Describe the method and where it came from.

        Auth methods can come from explicit CLI arguments, environment
        variables, or ada.conf, so this is shown in ``whoami`` to make an
        otherwise invisible choice visible.

        Returns:
            A description, e.g.
            ``"token (tokenfile: /home/user/macaroon.conf)"``.
        """
        return self.method_name()

    def rejection_hint(self, url: Optional[str] = None) -> str:
        """Suggest what to check when dCache rejects the credentials.

        Used when dCache doesn't say why it rejected them.

        Args:
            url: The URL of the rejected request. Defaults to the API.

        Returns:
            A hint for the user.
        """
        return "Check your credentials."

    def view_token(self) -> dict[str, Any]:
        """Decode the token, to show its properties.

        Returns:
            The token's claims (OIDC) or caveats (macaroon).

        Raises:
            AdaAuthError: If the method does not use a token.
        """
        raise AdaAuthError(
            "Token viewing is not supported for this authentication method."
        )

    def token_properties(self) -> list[tuple[str, Any]]:
        """Decode the token, to show all its properties in order.

        Unlike :meth:`view_token`, this includes every caveat of a
        macaroon that has more than one of the same kind.

        Returns:
            The (name, value) pairs of the claims (OIDC) or caveats
            (macaroon).

        Raises:
            AdaAuthError: If the method does not use a token.
        """
        return list(self.view_token().items())

    def expiry_status(self) -> str:
        """Describe when the token expires, without failing if it has.

        Unlike :meth:`validate`, this doesn't decide whether the token
        may be used: it's for commands like ``viewtoken`` that only show
        the status, even of an expired token.

        Returns:
            E.g. ``"not expired, expires in 2h 5m 0s"`` or
            ``"expired 3m 10s ago"``.

        Raises:
            AdaAuthError: If the method does not use a token.
        """
        raise AdaAuthError(
            "Token expiry is not applicable for this authentication method."
        )

    def ip_caveat_status(self) -> Optional[str]:
        """Describe the token's IP caveat, informationally.

        Returns None when IP caveats don't apply, e.g. for OIDC tokens,
        which never have them.
        """
        return None

    def validate(self, command: Optional[str] = None) -> None:
        """Check the credentials before they are used.

        For tokens and proxies, checks that they don't expire within 60
        seconds, and, for ``command="stage"``, that a token allows
        staging. Methods without such checks do nothing.

        Args:
            command: The operation the credentials will be used for, to
                check operation-specific permissions. Only ``"stage"``
                is checked.

        Raises:
            AdaTokenExpiredError: If the token or proxy has expired or
                expires within 60 seconds.
            AdaTokenPermissionError: If the token does not allow the
                operation.
            AdaAuthError: If the credentials can't be decoded.
        """

    def check_activity(self, purpose: str, *activities: str) -> None:
        """Check that a macaroon allows an operation, before it is requested.

        Only macaroons are checked: other methods do nothing.

        Args:
            purpose: What the activity is needed for, e.g.
                ``"delete '/data/file1'"``, for the error message.
            *activities: The activities that allow the operation, e.g.
                ``"DELETE"``. One of them is enough.

        Raises:
            AdaTokenPermissionError: If the macaroon allows none of the
                activities.
        """

    def macaroon_path(self) -> Optional[str]:
        """Get the path that a macaroon is restricted to.

        Returns:
            The path, or None if there is none to compare with a dCache
            path: other credentials, a macaroon without a ``path``
            caveat, or one with a ``root`` caveat, which changes what
            paths mean.
        """
        return None

    def path_hint(self, path: str) -> str:
        """Explain why dCache may have refused a path.

        Args:
            path: The dCache path that was refused.

        Returns:
            An explanation if the path is outside the path of the
            macaroon; otherwise an empty string.
        """
        return ""

    def get_httpx_auth(self, url: Optional[str] = None) -> Any:
        """Get httpx credentials, for methods that need them.

        Args:
            url: The URL of the request. Defaults to the API.

        Returns:
            E.g. ``httpx.BasicAuth`` for netrc authentication, or None.
        """
        return None

    def get_ssl_context(self) -> Any:
        """Get an SSL context with a client certificate, for methods that need it.

        Returns:
            An SSL context for proxy authentication, or None.
        """
        return None


class TokenAuth(AuthProvider):
    """Bearer token authentication, with an OIDC token or a macaroon.

    Args:
        token: The token. Surrounding whitespace is removed.
        source: Where the token came from, shown by :meth:`describe`.
    """

    #: The WebDAV door that belongs to the token, e.g. from the same file;
    #: None if unknown.
    door: Optional[str] = None

    def __init__(self, token: str, source: str = "direct") -> None:
        self.token = token.strip()
        self.source = source

    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}

    def method_name(self) -> str:
        return "token"

    def describe(self) -> str:
        return f"token ({self.source})"

    def rejection_hint(self, url: Optional[str] = None) -> str:
        return (
            "Check that the token is valid and was issued for this "
            "dCache instance."
        )

    def validate(self, command: Optional[str] = None) -> None:
        with self._view_hint():
            validate_token(self.token, source=self.source, command=command)

    def check_activity(self, purpose: str, *activities: str) -> None:
        if is_macaroon(self.token):
            with self._view_hint():
                _check_macaroon_activity(decode_macaroon_raw(self.token), purpose, *activities)

    def macaroon_path(self) -> Optional[str]:
        token = self.token
        return _macaroon_path(decode_macaroon_raw(token)) if is_macaroon(token) else None

    def path_hint(self, path: str) -> str:
        allowed = self.macaroon_path()
        if allowed is None or not is_outside(path, allowed):
            return ""
        hint = (
            f"Your macaroon is for '{allowed}'. Check the path, or use a "
            "macaroon that includes it."
        )
        command = self._view_command()
        if command:
            hint += f" To see all properties of your token:\n    {command}"
        return hint

    def _view_command(self) -> Optional[str]:
        """The command that shows this token; None if we can't tell."""
        return "ada-cli viewtoken" if self.source == "$BEARER_TOKEN" else None

    @contextmanager
    def _view_hint(self) -> Iterator[None]:
        """Add to a permission error how to see what the token allows."""
        try:
            yield
        except AdaTokenPermissionError as exc:
            command = self._view_command()
            if command is None:
                raise
            raise AdaTokenPermissionError(
                f"{exc} To see all properties of your token:\n    {command}"
            ) from None

    def view_token(self) -> dict[str, Any]:
        if is_jwt(self.token):
            return decode_jwt(self.token)
        if is_macaroon(self.token):
            return decode_macaroon(self.token)
        raise _unknown_token_format_error(self.source)

    def token_properties(self) -> list[tuple[str, Any]]:
        if is_macaroon(self.token):
            return macaroon_properties(decode_macaroon_raw(self.token))
        return super().token_properties()

    def expiry_status(self) -> str:
        if is_jwt(self.token):
            exp_unix = get_jwt_expiry(self.token)
        elif is_macaroon(self.token):
            exp_unix = extract_macaroon_expiry(decode_macaroon_raw(self.token))
        else:
            raise _unknown_token_format_error(self.source)
        return describe_expiry(exp_unix)

    def ip_caveat_status(self) -> Optional[str]:
        # Only macaroons can have IP caveats; OIDC tokens never do
        if is_jwt(self.token):
            return None
        if is_macaroon(self.token):
            return check_ip_caveat(*_caveat_values(decode_macaroon_raw(self.token), "ip"))
        raise _unknown_token_format_error(self.source)


class TokenFileAuth(TokenAuth):
    """Bearer token authentication, with the token read from a file.

    The file is either an rclone config file with a
    ``bearer_token = <token>`` line, or a file with only the token. A
    file with more than one token is refused.

    Args:
        tokenfile: Path of the file. ``~`` is expanded.

    Raises:
        FileNotFoundError: If the file does not exist.
        AdaSecurityError: If the file is readable or writable by others.
        AdaAuthError: If there is no token in the file, or more than one.
    """

    def __init__(self, tokenfile: str) -> None:
        tokenfile = str(Path(tokenfile).expanduser())
        if not Path(tokenfile).exists():
            raise FileNotFoundError(f"File does not exist: {tokenfile}")
        try:
            text = Path(tokenfile).read_text(encoding="utf-8")
        except UnicodeDecodeError:
            text = ""  # not a text file
        found = read_token_text(
            text, f"file '{tokenfile}'", links=False, check_permissions=tokenfile)
        super().__init__(found.token, source=f"tokenfile: {tokenfile}")
        self.tokenfile = tokenfile
        self.door = found.door  # from ``url``

    def _view_command(self) -> str:
        return f"ada-cli viewtoken {shlex.quote(self.tokenfile)}"


class TokenOidcAgentAuth(TokenAuth):
    '''Bearer token authentication, with OIDC tokens from oidc-agent.

    A fresh token is requested from oidc-agent for each request, so a
    token never expires during a long operation. Requires oidc-agent to be
    installed, configured and running, and the ``liboidcagent`` library
    (``pip install 'dcache-pyclient[oidc-agent]'``).

    Args:
        client: Name of the oidc-agent account.
        **kwargs: Passed on to ``liboidcagent.get_access_token``, e.g.
            ``min_valid_period`` or ``scope``.

    Raises:
        AdaAuthError: If ``liboidcagent`` is not installed.
    '''

    def __init__(self, client: str,**kwargs):
        
        try:
            import liboidcagent as agent
            self.agent = agent
        except ImportError:
            raise AdaAuthError(
                "This auth method requires 'liboidcagent'. "
                "Install it using: pip install 'dcache-pyclient[oidc-agent]'"
            ) from None

        self.client = client
        self.token_options = kwargs

        token = self._get_token()
        
        source = f"oidc-agent : {client}"
        super().__init__(token, source)

    def _view_command(self) -> str:
        return f"ada-cli --tokenclient {shlex.quote(self.client)} viewtoken"

    def _get_token(self) -> str:
        return self.agent.get_access_token(self.client, **self.token_options)

    def headers(self) -> dict[str, str]:
        self.token = self._get_token() 
        return super().headers()


#: The key of the ``default`` entry in the result of :func:`_parse_netrc`.
#: Not a possible host name, because a netrc file can't contain an empty one.
_NETRC_DEFAULT = ""


def _parse_netrc(path: str) -> dict[str, dict[str, str]]:
    """Parse a netrc file.

    Reimplemented instead of using the stdlib ``netrc`` module, which
    silently strips backslashes from values — a long-standing, deliberately
    unfixed bug (https://github.com/python/cpython/issues/99080) that
    corrupts any password containing one. ``curl --netrc`` does not have
    this bug, so this parser matches curl's plain whitespace-tokenized
    behavior instead.

    Returns:
        For each host name, in lowercase, a dict with ``login``,
        ``password`` and ``account``, as far as the entry has them. The
        ``default`` entry has the key :data:`_NETRC_DEFAULT`.
    """
    text = Path(path).read_text(encoding="utf-8")
    entries: dict[str, dict[str, str]] = {}
    current: Optional[dict[str, str]] = None
    in_macdef = False
    for line in text.splitlines():
        if in_macdef:
            if not line.strip():
                in_macdef = False
            continue
        tokens = line.split()
        i = 0
        while i < len(tokens):
            keyword = tokens[i]
            if keyword == "machine" and i + 1 < len(tokens):
                current = entries.setdefault(tokens[i + 1].lower(), {})
                i += 2
            elif keyword == "default":
                current = entries.setdefault(_NETRC_DEFAULT, {})
                i += 1
            elif keyword in ("login", "password", "account") and current is not None and i + 1 < len(tokens):
                current[keyword] = tokens[i + 1]
                i += 2
            elif keyword == "macdef":
                # Macro bodies run until a blank line; not used by ADA, so skip them.
                in_macdef = True
                break
            else:
                i += 1

    return entries


class NetrcAuth(AuthProvider):
    """Username and password (HTTP Basic) authentication, from a netrc file.

    The REST API and the WebDAV doors of a dCache instance often run on
    different hosts, so the entry is chosen for each request: the
    ``machine`` entry for the host that the request goes to; if there is
    none, the one for the API host; and otherwise the ``default`` entry.
    Before using a door that the user gave, call
    :func:`ada.webdav.check_door`: that may be any host.

    Args:
        netrcfile: Path of the netrc file. ``~`` is expanded. Defaults
            to ``~/.netrc``.
        hostname: Host name of the API.

    Raises:
        FileNotFoundError: If the file does not exist.
        AdaSecurityError: If the file is readable or writable by others.
    """

    def __init__(self, netrcfile: Optional[str] = None, hostname: Optional[str] = None) -> None:
        self.netrcfile = str(Path(netrcfile).expanduser()) if netrcfile else str(Path.home() / ".netrc")
        self.hostname = hostname
        self._logged_hosts: set[str] = set()
        check_file_permissions(self.netrcfile)

    def headers(self) -> dict[str, str]:
        # Basic auth is handled via httpx auth parameter, not headers
        return {}

    def method_name(self) -> str:
        return "netrc"

    def describe(self) -> str:
        return f"netrc ({self.netrcfile})"

    def rejection_hint(self, url: Optional[str] = None) -> str:
        host = self._request_host(url)
        try:
            name, _ = self._find_entry(host)
        except AdaAuthError:  # e.g. the file has just been changed
            name = host
        if name == host:
            return f"Check the username and password for {host} in the netrc file."
        entry = f"the entry for {name}" if name else "the default entry"
        return (
            f"The netrc file has no entry for {host}, so ADA used {entry}. Check "
            f"its username and password, or add an entry for {host}."
        )

    def get_httpx_auth(self, url: Optional[str] = None) -> Any:
        """Get the username and password for a request, from the netrc file.

        Args:
            url: The URL of the request. Defaults to the API.

        Returns:
            The ``httpx.BasicAuth``.

        Raises:
            AdaAuthError: If the file can't be read, or has no username
                and password for the request.
        """
        host = self._request_host(url)
        name, entry = self._find_entry(host)
        if host not in self._logged_hosts:
            self._logged_hosts.add(host)
            logger.debug(
                "Credentials for %s: using the netrc entry %s",
                host, f"for {name}" if name else "'default'",
            )
        return httpx.BasicAuth(username=entry["login"], password=entry["password"])

    def has_entry_for(self, url: str) -> bool:
        """Whether the user meant their password to go to the host of a URL.

        That is so for the API host, and for a host with an entry of its
        own. The ``default`` entry doesn't count.

        Args:
            url: The URL.

        Raises:
            AdaAuthError: If there are no credentials for the API.
        """
        self._find_entry(self._request_host(None))
        host = self._request_host(url)
        return host == self._request_host(None) or self._find_entry(host)[0] == host

    def _request_host(self, url: Optional[str]) -> str:
        """The host of a URL, or the API host without a URL."""
        host = _extract_hostname(url) if url else self.hostname
        if not host:
            raise AdaAuthError(
                "Cannot use netrc authentication without knowing the API hostname."
            )
        return host.lower()

    def _find_entry(self, host: str) -> tuple[str, dict[str, str]]:
        """Find the netrc entry for a request to a host.

        Returns:
            The host name of the entry, or an empty string for the
            ``default`` entry, and the entry.
        """
        try:
            entries = _parse_netrc(self.netrcfile)
        except OSError as exc:
            raise AdaAuthError(f"Cannot read netrc file '{self.netrcfile}': {exc}") from exc

        for name in (host, (self.hostname or "").lower(), _NETRC_DEFAULT):
            if name not in entries:
                continue
            entry = entries[name]
            if not entry.get("login") or not entry.get("password"):
                which = f"entry for '{name}'" if name else "default entry"
                raise AdaAuthError(
                    f"The {which} in '{self.netrcfile}' has no login or no password."
                )
            return name, entry

        raise AdaAuthError(
            f"No credentials found for host '{host}' in '{self.netrcfile}'. Add a line:\n"
            f"    machine {host} login <username> password <password>"
        )


class ProxyAuth(AuthProvider):
    """Authentication with an X.509 proxy certificate (TLS client certificate).

    Args:
        proxyfile: Path of the proxy file. Defaults to
            ``$X509_USER_PROXY``, or ``/tmp/x509up_u<uid>`` if not set.
        certdir: Directory with CA certificates to verify the server
            with. Defaults to ``$X509_CERT_DIR``, or
            ``/etc/grid-security/certificates`` if not set.
        igtf: Also trust the CA certificates in ``certdir`` (e.g. IGTF
            Grid CAs) when verifying the server, besides the system's
            default CAs.

    Raises:
        AdaAuthError: If the proxy file or (with ``igtf``) the CA
            certificate directory does not exist.
    """

    def __init__(
        self,
        proxyfile: Optional[str] = None,
        certdir: Optional[str] = None,
        igtf: bool = True,
    ) -> None:
        proxyfile = proxyfile or os.environ.get(
            "X509_USER_PROXY", f"/tmp/x509up_u{os.getuid()}"
        )
        certdir = certdir or os.environ.get(
            "X509_CERT_DIR", "/etc/grid-security/certificates"
        )
        self.proxyfile = str(Path(proxyfile).expanduser())
        self.certdir = str(Path(certdir).expanduser())
        self.igtf = igtf

        if not Path(self.proxyfile).exists():
            raise AdaAuthError(f"Proxy file not found: {self.proxyfile}")
        if igtf and not Path(self.certdir).is_dir():
            raise AdaAuthError(
                f"Certificate directory not found: {self.certdir}"
            )

    def headers(self) -> dict[str, str]:
        # Proxy auth uses TLS client certificate, not HTTP headers
        return {}

    def method_name(self) -> str:
        return "proxy"

    def rejection_hint(self, url: Optional[str] = None) -> str:
        return (
            "Check that the proxy certificate is valid and that dCache "
            "knows your identity (DN or VO)."
        )

    def validate(self, command: Optional[str] = None) -> None:
        """Check that the proxy does not expire within 60 seconds.

        A VOMS proxy has two, potentially different, validity windows:
        the X.509 certificate's own ``notAfter``, and (if present) the
        embedded VOMS attribute certificate's ``attrCertValidityPeriod``,
        which the VOMS server controls independently of the certificate
        lifetime requested at ``voms-proxy-init`` time. Both are checked;
        whichever expires first determines the effective expiry. With
        several certificates in the file, the earliest expiry counts.

        Args:
            command: Not used; a proxy has no operation-specific
                permissions to check.

        Raises:
            AdaTokenExpiredError: If the proxy or its VOMS attributes
                have expired or expire within 60 seconds.
            AdaAuthError: If the file contains no certificates.
        """
        pem_text = Path(self.proxyfile).read_text(encoding="utf-8")
        der_certs = pem_certs(pem_text)
        if not der_certs:
            raise AdaAuthError(f"No certificates found in proxy file: {self.proxyfile}")

        x509_expiry: Optional[int] = None
        voms_expiry: Optional[int] = None
        for der_cert in der_certs:
            _, not_after = x509_validity(der_cert)
            exp = int(not_after.timestamp())
            if x509_expiry is None or exp < x509_expiry:
                x509_expiry = exp

            extension = find_extension(der_cert, VOMS_EXTENSION_OID)
            if extension is None:
                continue
            validity = voms_ac_validity(extension)
            if validity is None:
                logger.debug(
                    "Could not parse VOMS attribute validity in proxy: %s",
                    self.proxyfile,
                )
                continue
            _, voms_not_after = validity
            exp = int(voms_not_after.timestamp())
            if voms_expiry is None or exp < voms_expiry:
                voms_expiry = exp

        if voms_expiry is not None and voms_expiry < x509_expiry:
            _check_expiry(voms_expiry, f"VOMS attributes in proxy: {self.proxyfile}")
        else:
            _check_expiry(x509_expiry, f"certificate in proxy: {self.proxyfile}")
    def describe(self) -> str:
        return f"proxy ({self.proxyfile})"

    def get_ssl_context(self) -> Any:
        """Return an SSL context configured with the proxy certificate."""

        ctx = ssl.create_default_context()
        if self.igtf:
            ctx.load_verify_locations(capath=self.certdir)
        ctx.load_cert_chain(certfile=self.proxyfile)
        return ctx


def _extract_hostname(api_url: str) -> str:
    """Extract hostname from an API URL."""
    parsed = urlparse(api_url)
    return parsed.hostname or ""


# Shown when no authentication method is given anywhere.
_NO_AUTH_METHOD_MESSAGE = """\
No authentication method specified. Use one of:
  Token file (macaroon or OIDC token):
      --tokenfile FILE, $ada_tokenfile, or tokenfile=FILE in ada.conf
  Token in an environment variable:
      $BEARER_TOKEN (--token to require it)
  OIDC token from oidc-agent:
      --tokenclient ACCOUNT, $ada_tokenclient, or tokenclient=ACCOUNT in ada.conf
  Username and password in a netrc file:
      --netrc (~/.netrc), --netrcfile FILE, $ada_netrcfile, or netrcfile=FILE in ada.conf
  X.509 proxy certificate:
      --proxy ($X509_USER_PROXY or /tmp/x509up_u<uid>), or --proxyfile FILE
See https://sara-nl.github.io/dcache-pyclient/configuration.html"""


def bearer_token_from_env(required: bool = False) -> Optional[str]:
    """Read the token from ``$BEARER_TOKEN``.

    A variable that is set but empty is refused instead of ignored: it
    usually means that the command that should have set it failed, e.g.
    ``export BEARER_TOKEN=$(ada-cli getmacaroon ...)``. Falling back to
    another authentication method could then silently use a token with
    other permissions.

    Args:
        required: Whether a missing variable is an error (``--token``).

    Returns:
        The token, or None if the variable is not set and not required.

    Raises:
        AdaAuthError: If the variable is set but empty (or only
            whitespace), or not set while required.
    """
    token = os.environ.get("BEARER_TOKEN")
    if token is None:
        if required:
            raise AdaAuthError(
                "--token was specified, but the $BEARER_TOKEN environment "
                "variable is not set."
            )
        return None
    if not token.strip():
        raise AdaAuthError(
            "$BEARER_TOKEN is set, but empty. Did the command that should "
            "have set it fail? Set it to a token, or unset it (unset "
            "BEARER_TOKEN) to use another authentication method."
        )
    return token


def resolve_auth(
    token: Optional[str] = None,
    tokenfile: Optional[str] = None,
    tokenclient: Optional[str] = None,
    netrc: Optional[str] = None,
    proxy: Optional[str] = None,
    config: Optional[AdaConfig] = None,
) -> AuthProvider:
    """Pick the authentication method from arguments, environment and config.

    The first method found is used, in this order:

    1. Arguments: ``token``, ``tokenfile``, ``tokenclient``, ``netrc``,
       ``proxy``.
    2. Environment variables: ``$BEARER_TOKEN``, ``$ada_tokenfile``,
       ``$ada_tokenclient``, ``$ada_netrcfile``.
    3. Config file values: ``tokenfile``, ``tokenclient``, ``netrcfile``.

    Args:
        token: Bearer token.
        tokenfile: File with a bearer token.
        tokenclient: oidc-agent account name.
        netrc: Netrc file; an empty string means ``~/.netrc``.
        proxy: Proxy certificate file; an empty string means the default
            location (see :class:`ProxyAuth`).
        config: The configuration, for the config file values, the API
            host name (for netrc) and the ``igtf`` setting (for proxies).

    Returns:
        The authentication method.

    Raises:
        AdaNoAuthMethodError: If no authentication method is found.
        AdaAuthError: If ``$BEARER_TOKEN`` is set but empty.
    """
    igtf = config.igtf if config else True
    hostname = _extract_hostname(config.api) if config and config.api else ""

    # 1. Explicit arguments
    if token:
        return TokenAuth(token, source="direct")
    if tokenfile:
        return TokenFileAuth(tokenfile)
    if tokenclient:
        return TokenOidcAgentAuth(tokenclient)
    if netrc is not None:
        return NetrcAuth(netrc if netrc else None, hostname=hostname)
    if proxy is not None:
        return ProxyAuth(
            proxyfile=proxy if proxy else None,
            igtf=igtf,
        )

    # 2. Environment variables
    if bearer := bearer_token_from_env():
        return TokenAuth(bearer, source="$BEARER_TOKEN")
    if tf := os.environ.get("ada_tokenfile"):
        return TokenFileAuth(tf)
    if tc := os.environ.get("ada_tokenclient"):
        return TokenOidcAgentAuth(tc)
    if nf := os.environ.get("ada_netrcfile"):
        return NetrcAuth(nf, hostname=hostname)

    # 3. Config file values
    if config:
        if config.tokenfile:
            return TokenFileAuth(config.tokenfile)
        if config.tokenclient:
           return TokenOidcAgentAuth(config.tokenclient)
        if config.netrcfile:
            return NetrcAuth(config.netrcfile, hostname=hostname)

    raise AdaNoAuthMethodError(_NO_AUTH_METHOD_MESSAGE)


# The claims of an OIDC token that matter for access to dCache. Others may
# be personal, e.g. the user's name and email address.
_LOGGED_CLAIMS = ("iss", "aud", "scope", "nbf", "exp")


def log_auth(auth: AuthProvider) -> None:
    """Log which credentials are used and what they allow, at debug level.

    The credentials themselves are not logged.

    Args:
        auth: The authentication method.
    """
    if not logger.isEnabledFor(logging.DEBUG):
        return
    logger.debug("Authentication: %s", auth.describe())
    if not isinstance(auth, TokenAuth):
        return
    try:
        properties = auth.token_properties()
        status = auth.expiry_status()
    except AdaAuthError:
        return  # validate() reports this
    kind = "a macaroon"
    if is_jwt(auth.token):
        kind = "an OIDC token"
        properties = [(key, value) for key, value in properties if key in _LOGGED_CLAIMS]
    logger.debug(
        "The token is %s (%s): %s", kind, status,
        ", ".join(f"{key}: {value}" for key, value in properties),
    )


# JWT/OIDC token handling.

# Decodes and inspects JWT tokens without requiring external libraries
# by using base64 decoding of the payload section.


# JWT pattern: three base64url-encoded parts separated by dots
JWT_PATTERN = re.compile(r"^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$")


def is_jwt(token: str) -> bool:
    """Check whether a token looks like a JWT (OIDC token).

    Args:
        token: The token.

    Returns:
        True if the token consists of three base64url parts separated
        by dots.
    """
    return bool(JWT_PATTERN.match(token.strip()))


def decode_jwt_payload(token: str) -> dict[str, Any]:
    """Decode the payload section of a JWT token.

    Does NOT verify the signature: this is for inspection only,
    matching the Bash version's behavior.

    Args:
        token: The JWT.

    Returns:
        The claims in the payload.

    Raises:
        AdaAuthError: If the token cannot be decoded.
    """
    parts = token.strip().split(".")
    if len(parts) != 3:
        raise AdaAuthError("Invalid JWT: expected 3 dot-separated parts")

    payload_b64 = parts[1]
    # Add padding if needed (base64url omits trailing =)
    padding = 4 - len(payload_b64) % 4
    if padding != 4:
        payload_b64 += "=" * padding

    try:
        payload_bytes = base64.urlsafe_b64decode(payload_b64)
        return json.loads(payload_bytes)
    except Exception as exc:
        raise AdaAuthError(f"Invalid JWT: cannot decode payload: {exc}") from exc


def decode_jwt(token: str) -> dict[str, Any]:
    """Decode a JWT, with its times in a readable format.

    Converts ``exp``, ``nbf``, and ``iat`` fields from Unix timestamps
    to ISO 8601 strings (matching the Bash ``jq .exp |= todate`` behavior).
    The signature is not verified.

    Args:
        token: The JWT.

    Returns:
        The claims in the payload.

    Raises:
        AdaAuthError: If the token cannot be decoded.
    """
    payload = decode_jwt_payload(token)
    result = dict(payload)
    for field in ("exp", "nbf", "iat"):
        if field in result and isinstance(result[field], (int, float)):
            try:
                result[field] = datetime.fromtimestamp(
                    result[field], tz=timezone.utc
                ).isoformat()
            except (OSError, ValueError):
                pass  # Keep original value if conversion fails
    return result


def get_jwt_expiry(token: str) -> Optional[int]:
    """Get the expiry time (``exp`` claim) of a JWT.

    Args:
        token: The JWT.

    Returns:
        The expiry time as a Unix timestamp, or None if the token has
        no ``exp`` claim.

    Raises:
        AdaAuthError: If the token can't be decoded.
    """
    payload = decode_jwt_payload(token)
    exp = payload.get("exp")
    if isinstance(exp, (int, float)):
        return int(exp)
    return None


def get_jwt_scope(token: str) -> str:
    """Get the ``scope`` claim of a JWT.

    Args:
        token: The JWT.

    Returns:
        The scopes, separated by spaces, e.g. ``"openid storage.read:/"``.
        Empty if the token has no ``scope`` claim.

    Raises:
        AdaAuthError: If the token can't be decoded.
    """
    payload = decode_jwt_payload(token)
    return str(payload.get("scope", ""))


# Macaroon token handling.

# Decodes Macaroon tokens using base64 decoding and text parsing,
# matching the Bash version's approach.


# A serialized (V1) macaroon starts with its location packet: a 4-hex-digit
# packet length followed by "location ", e.g. "001clocation ...".
_MACAROON_V1_START = re.compile(rb"^[0-9a-fA-F]{4}location ")


def is_macaroon(token: str) -> bool:
    """Check if a token is a (V1-serialized) Macaroon, as issued by dCache.

    Decodes the token and checks for the location packet it always
    starts with. Other formats, such as V2 binary macaroons, are not
    recognized.
    """
    stripped = token.strip()
    padded = stripped + "=" * (-len(stripped) % 4)
    try:
        decoded_bytes = base64.urlsafe_b64decode(padded)
    except ValueError:
        return False
    return bool(_MACAROON_V1_START.match(decoded_bytes))


def no_token_message(where: str, kind: str = "token", links: bool = True) -> str:
    """Tell the user that there is no token, and where ADA can read one from.

    Args:
        where: Where ADA looked, e.g. ``"file 'README.md'"``.
        kind: ``"token"`` or ``"macaroon"``.
        links: Whether ADA also accepts a link with a token here.

    Returns:
        The message.
    """
    what = "a token (a macaroon or an OIDC token)" if kind == "token" else f"a {kind}"
    message = (
        f"No {kind} found in {where}. ADA can read {what} from:\n"
        "  - an rclone config file with a 'bearer_token' line, such as the\n"
        "    tokenfiles that 'ada-cli getmacaroon' makes\n"
        f"  - a text file with nothing but the {kind} in it"
    )
    if links:
        message += f"\n  - a text file with a link that contains the {kind} (after 'authz=')"
    return message


@dataclass(frozen=True)
class FoundToken:
    """A token found in a text, see :func:`read_token_text`."""

    #: The token.
    token: str = field(repr=False)
    #: The WebDAV door that belongs to it, if the text has one.
    door: Optional[str] = None
    #: The rclone remote it belongs to, if any.
    remote: Optional[str] = None


def read_token_text(
    text: str,
    where: str,
    kind: str = "token",
    links: bool = True,
    check_permissions: Optional[str] = None,
) -> FoundToken:
    """Read the token from the content of a tokenfile, a link or a bare token.

    Args:
        text: The content of an rclone config file (with a
            ``bearer_token`` line and optionally a ``url`` line), a link
            with ``?authz=<token>``, or the token itself.
        where: Where the text is from, for error messages, e.g.
            ``"file 'share.conf'"``.
        kind: What to call the token: ``"token"`` or ``"macaroon"``. The
            kind of token is not checked.
        links: Whether to accept a link with a token.
        check_permissions: The file the text is from, to refuse it if it
            has a token that other users can read or change. A file
            without a token may be readable by others.

    Returns:
        The token.

    Raises:
        AdaAuthError: If there is no token in the text, or more than one.
        AdaSecurityError: If the file has insecure permissions.
    """
    candidates = _rclone_tokens(text)
    if candidates:
        found = [candidate for candidate in candidates if candidate.token]
        if not found:
            raise AdaAuthError(f"The bearer_token in {where} is empty.")
    else:
        found = _plain_tokens(text, links)
    if not any(is_jwt(item.token) or is_macaroon(item.token) for item in found):
        raise AdaAuthError(no_token_message(where, kind, links))
    if check_permissions:
        check_file_permissions(check_permissions)
    if len(found) > 1:
        # ADA can't know which one the user means.
        remotes = [item.remote for item in found if item.remote]
        if len(remotes) > 1 and len(set(remotes)) == 1:
            names = f", all for remote '{remotes[0]}'"
        else:
            names = f" (remotes: {', '.join(remotes)})" if remotes else ""
        raise AdaAuthError(
            f"{where[0].upper()}{where[1:]} contains {len(found)} {kind}s{names}. "
            f"ADA doesn't know which one to use. Give a file with only one {kind}."
        )
    return found[0]


def _rclone_tokens(text: str) -> list[FoundToken]:
    """Get the ``bearer_token`` values in an rclone config file.

    Each comes with the ``url`` of the same remote. Values may be empty.
    """
    remote = None
    tokens: list[tuple[Optional[str], str]] = []
    doors: dict[Optional[str], str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            remote = stripped[1:-1].strip()
            continue
        key, separator, value = (part.strip() for part in stripped.partition("="))
        if key == "bearer_token" and separator:
            tokens.append((remote, value))
        elif key == "url" and value:
            doors[remote] = value.rstrip("/")
    return [FoundToken(token, doors.get(name), name) for name, token in tokens]


def _plain_tokens(text: str, links: bool) -> list[FoundToken]:
    """Get the tokens in a text that is not an rclone config file.

    The first line should be the token, or a link with it. The other
    lines only count if they have a token too.
    """
    found = []
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for number, line in enumerate(lines):
        token, door = line, None
        if links and "://" in line:
            parts = urlparse(line)
            token = parse_qs(parts.query).get("authz", [""])[0].strip()
            door = f"{parts.scheme}://{parts.netloc}"
        # is_jwt() is also true for e.g. a host name; a JWT starts with
        # '{"' in base64.
        if number == 0 or is_macaroon(token) or (is_jwt(token) and token.startswith("eyJ")):
            found.append(FoundToken(token, door))
    return found


def _unknown_token_format_error(source: str = "") -> AdaAuthError:
    where = f" ({source})" if source else ""
    return AdaAuthError(
        f"Unrecognized token format{where}: the token is neither a "
        "JWT/OIDC token nor a macaroon."
    )


# The signature is the last packet of a macaroon: "002fsignature ", followed
# by 32 arbitrary bytes, which may include newlines. The greedy first group
# finds the last such packet, so a caveat can't be mistaken for it.
_MACAROON_SIGNATURE_PATTERN = re.compile(
    rb"\A(.*\n)(?:[0-9a-fA-F]{4})?signature .*\Z", re.DOTALL
)


def decode_macaroon_raw(token: str) -> str:
    """Decode a Macaroon token to its raw text representation.

    Only the signature itself is left out; a caveat that happens to
    contain the word "signature", e.g. in a path, is kept.

    Args:
        token: The macaroon.

    Returns:
        The decoded text, with the location, identifier and caveats,
        without the signature.

    Raises:
        AdaAuthError: If the token cannot be decoded.
    """
    # Macaroons are often base64url-encoded (- and _ instead of + and /)
    # and unpadded. urlsafe_b64decode() also accepts standard base64
    # unchanged, so this handles both; add padding since it's commonly
    # omitted.
    stripped = token.strip()
    padded = stripped + "=" * (-len(stripped) % 4)
    try:
        decoded_bytes = base64.urlsafe_b64decode(padded)
    except Exception as exc:
        raise AdaAuthError(f"Invalid macaroon: cannot base64 decode: {exc}") from exc

    # Cut off the signature, strip the first 4 bytes (the length of the
    # first packet), and remove null bytes
    decoded_bytes = _MACAROON_SIGNATURE_PATTERN.sub(rb"\1", decoded_bytes)
    try:
        text = decoded_bytes[4:].decode("utf-8", errors="replace")
        text = text.replace("\0", "")
        result = "\n".join(text.splitlines()).strip()
    except Exception as exc:
        raise AdaAuthError(f"Invalid macaroon: cannot decode content: {exc}") from exc

    if not result:
        raise AdaAuthError("Invalid macaroon: empty after decoding")

    return result


_MACAROON_CAVEAT_PATTERN = re.compile(
    r"\b(before|activity|path|iid|id|ip|home|root|max-upload):(.*)"
)

# The location and identifier are macaroon header fields, not caveats:
# space-separated rather than colon-separated, and optionally preceded
# by a 4-hex-digit length (e.g. "0018identifier jy4B2HLA").
_MACAROON_HEADER_PATTERN = re.compile(r"^(?:[0-9a-f]{4})?(location|identifier)\s+(.*)$")


def macaroon_properties(decoded_text: str) -> list[tuple[str, str]]:
    """Get all properties of a macaroon, in order.

    Parses the decoded text for the ``location``/``identifier`` header
    fields and known caveats like ``before:``, ``activity:``,
    ``path:``, ``id:``, etc. Real macaroons (V1 format) prefix
    each caveat line with a hex length and a ``cid `` tag (e.g.
    ``002ecid before:2026-...Z``), so caveats are searched for
    anywhere in the line rather than requiring them at the start.

    A macaroon can have more than one caveat of the same kind, when it
    was restricted further after it was issued. dCache applies them all:

    - ``before``: the earliest counts.
    - ``ip``: the client must match every one.
    - ``activity``: each may only narrow the one before; dCache refuses
      a macaroon in which a later one adds an activity.
    - ``path`` and ``root``: each is relative to the ones of the same kind
      before it, so ``path:/a`` followed by ``path:/b`` gives access to
      ``/a/b``. A ``path`` is also relative to the ``root`` before it. A
      ``root`` after a ``path`` must be above, equal to or below that
      path; otherwise dCache refuses the macaroon.

    Args:
        decoded_text: The decoded macaroon, from
            :func:`decode_macaroon_raw`.

    Returns:
        The (name, value) pairs.
    """
    properties = []
    for line in decoded_text.splitlines():
        match = _MACAROON_HEADER_PATTERN.match(line) or _MACAROON_CAVEAT_PATTERN.search(line)
        if match:
            properties.append((match.group(1), match.group(2).strip()))
    return properties


def _caveat_values(decoded_text: str, name: str) -> list[str]:
    """Get the values of all caveats of one kind, in order."""
    return [value for key, value in macaroon_properties(decoded_text) if key == name]


def _macaroon_path(decoded_text: str) -> Optional[str]:
    """Get the path that a macaroon is restricted to.

    Each ``path`` caveat is relative to the one before it; see
    :func:`macaroon_properties`.
    """
    paths = _caveat_values(decoded_text, "path")
    if not paths or _caveat_values(decoded_text, "root"):
        return None
    return _clean_path("/".join(paths))


def _clean_path(path: str) -> str:
    """Resolve ``..``, ``.`` and extra slashes in a path, like dCache does."""
    return posixpath.normpath("/" + path.lstrip("/"))


def is_outside(path: str, allowed: str) -> bool:
    """Whether a path is neither in, equal to nor above another path.

    A macaroon for ``/data/a`` gives access to what is in it, and to the
    directories above it (``/data`` and ``/``), but not to ``/data/ab``.

    This compares only the text. dCache may still allow a path that is
    outside, because it resolves symlinks before it compares them.

    Args:
        path: The dCache path to check.
        allowed: The path that the macaroon is restricted to.
    """
    parts = _clean_path(path).strip("/").split("/")
    allowed_parts = _clean_path(allowed).strip("/").split("/")
    if parts == [""] or allowed_parts == [""]:
        return False
    return any(a != b for a, b in zip(parts, allowed_parts))


def decode_macaroon(token: str) -> dict[str, str]:
    """Decode a Macaroon and return its properties as a dict.

    If the macaroon has more than one caveat of the same kind, only the
    first is included, although later ones restrict it further. Use
    :func:`macaroon_properties` to get them all.
    """
    properties: dict[str, str] = {}
    for key, value in macaroon_properties(decode_macaroon_raw(token)):
        properties.setdefault(key, value)
    return properties


def extract_macaroon_expiry(decoded_text: str) -> Optional[int]:
    """Get the expiry time of a macaroon, from its ``before:`` caveats.

    If there is more than one, the earliest counts.

    Args:
        decoded_text: The decoded macaroon, from
            :func:`decode_macaroon_raw`.

    Returns:
        The expiry time as a Unix timestamp, or None if there is no
        ``before:`` caveat.

    Raises:
        AdaAuthError: If a ``before:`` time can't be parsed.
    """
    times = [
        _parse_before(value) for value in _caveat_values(decoded_text, "before")
        if re.fullmatch(r"[0-9T:.\-]+Z", value)
    ]
    return min(times, default=None)


def _parse_before(exp_str: str) -> int:
    """Parse the time in a ``before:`` caveat to a Unix timestamp."""
    try:
        # Parse ISO 8601 timestamp (e.g., "2024-12-31T23:59:59.000Z")
        # Try with microseconds first, then without
        for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S"):
            try:
                dt = datetime.strptime(exp_str[:26], fmt)
                dt = dt.replace(tzinfo=timezone.utc)
                return int(dt.timestamp())
            except ValueError:
                continue
        # Fallback: try parsing just the first 19 chars
        dt = datetime.strptime(exp_str[:19], "%Y-%m-%dT%H:%M:%S")
        dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except (ValueError, OSError) as exc:
        raise AdaAuthError(
            f"Invalid macaroon: unable to parse 'before' timestamp: {exp_str}"
        ) from exc


# IP caveat checking.

# Looks up this system's public IP address(es) and compares them
# against a macaroon's IP caveat, using the standard library's
# ipaddress module for subnet matching (no external ipcalc dependency).


# Hostnames that resolve/respond IPv4-only or IPv6-only, so we don't
# need to force a specific address family at the socket level.
_IP_LOOKUP_URLS = {
    4: ("https://api.ipify.org", "https://ipv4.icanhazip.com", "https://checkip.amazonaws.com"),
    6: ("https://api6.ipify.org", "https://ipv6.icanhazip.com"),
}


def get_public_ip(version: int) -> Optional[str]:
    """Look up this system's public IPv4 or IPv6 address.

    Tries a few well-known lookup services in order, falling through
    to the next if one is unreachable.

    Args:
        version: 4 for IPv4, 6 for IPv6.

    Returns:
        The address as a string, or None if it could not be
        determined (e.g. this system has no address of that family).
    """
    for url in _IP_LOOKUP_URLS[version]:
        try:
            response = httpx.get(url, timeout=5.0)
            response.raise_for_status()
            candidate = response.text.strip()
            if ipaddress.ip_address(candidate).version == version:
                return candidate
        except (httpx.HTTPError, ValueError):
            continue
    return None


def check_ip_caveat(*ip_caveats: str) -> str:
    """Check this system's public IP address(es) against a macaroon's IP caveats.

    Args:
        *ip_caveats: The value of each ``ip:`` caveat of the macaroon: a
            comma-separated list of IPs/subnets. An address must match
            all caveats.

    Returns:
        A human-readable status message. Never raises — this is purely
        informational.
    """
    ip_caveats = tuple(caveat for caveat in ip_caveats if caveat.strip())
    if not ip_caveats:
        return "empty. Warning: use IP caveats in a macaroon to reduce security risks."

    networks_per_caveat = {}
    for ip_caveat in ip_caveats:
        try:
            networks = [
                ipaddress.ip_network(item.strip(), strict=False)
                for item in ip_caveat.split(",")
                if item.strip()
            ]
        except ValueError as exc:
            return f"could not parse IP caveat '{ip_caveat}': {exc}"
        if not networks:
            return f"could not parse IP caveat '{ip_caveat}'."
        networks_per_caveat[ip_caveat] = networks

    results = []
    for version, label in ((4, "IPv4"), (6, "IPv6")):
        my_ip = get_public_ip(version)
        if my_ip is None:
            continue
        addr = ipaddress.ip_address(my_ip)
        failed = [
            caveat for caveat, networks in networks_per_caveat.items()
            if not any(addr in net for net in networks if net.version == version)
        ]
        result = f"{label} ({my_ip}) {'does not match' if failed else 'matches'}"
        if failed and len(networks_per_caveat) > 1:
            result += f" {' and '.join(failed)}"  # say which of them
        results.append(result)

    if not results:
        return "could not determine this system's public IP address(es); unable to check."

    return "; ".join(results) + "."


# Token validation logic.

# Validates JWT and Macaroon tokens for expiry and required permissions,
# replicating the Bash ``check_token`` function.


MIN_VALID_TIME = 60  # seconds — token must be valid for at least this long


def format_duration(seconds: int) -> str:
    """Format a duration in seconds in a readable way.

    Args:
        seconds: The duration in seconds.

    Returns:
        E.g. ``"2d 3h 15m 0s"`` or ``"45s"``. Zero days, hours or
        minutes are left out; seconds are always shown.
    """
    seconds = int(seconds)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    parts = [f"{n}{unit}" for n, unit in ((days, "d"), (hours, "h"), (minutes, "m")) if n]
    parts.append(f"{seconds}s")
    return " ".join(parts)


def describe_expiry(exp_unix: Optional[int]) -> str:
    """Describe when a token expires, without failing if it has.

    Unlike ``_check_expiry()``, this doesn't decide whether the token
    may be used; it's for 'viewtoken'-style commands where the goal is
    to inspect the token, not to use it, so an expired token is not an
    error, just a fact worth showing.

    Args:
        exp_unix: The expiry time as a Unix timestamp, or None if
            unknown.

    Returns:
        ``"not expired, expires in <duration>"``, ``"expired <duration> ago"``,
        or ``"unknown (no expiration field found)"``.
    """
    if exp_unix is None or not isinstance(exp_unix, (int, float)):
        return "unknown (no expiration field found)"

    now = int(time.time())
    if now >= exp_unix:
        return f"expired {format_duration(now - exp_unix)} ago"
    return f"not expired, expires in {format_duration(exp_unix - now)}"


def validate_token(
    token: str, source: str = "", command: Optional[str] = None
) -> None:
    """Validate a token (JWT or Macaroon) for expiry and permissions.

    Args:
        token: The raw token string.
        source: Description of where the token came from (for error messages).
        command: The command being executed (e.g., "stage"), used to check
            command-specific permissions.

    Raises:
        AdaTokenExpiredError: If the token has expired or is about to expire.
        AdaTokenPermissionError: If the token lacks required permissions.
        AdaAuthError: If the token format is not recognized or the token
            cannot be decoded.
    """
    if is_jwt(token):
        _validate_jwt(token, source, command)
    elif is_macaroon(token):
        _validate_macaroon(token, source, command)
    else:
        raise _unknown_token_format_error(source)


def _validate_jwt(token: str, source: str, command: Optional[str]) -> None:
    """Validate a JWT/OIDC token."""
    exp_unix = get_jwt_expiry(token)
    _check_expiry(exp_unix, source)

    if command == "stage":
        scope = get_jwt_scope(token)
        # Only check if there are storage.* claims at all.
        # If no storage.* claims, dCache assumes everything is allowed.
        if "storage." in scope and "storage.stage" not in scope:
            raise AdaTokenPermissionError(
                "You want to stage data from tape, but your OIDC token "
                "does not have the storage.stage permission in its scope. "
                "Please use an OIDC token with 'storage.stage' in its scope."
            )


def _validate_macaroon(token: str, source: str, command: Optional[str]) -> None:
    """Validate a Macaroon token."""
    decoded = decode_macaroon_raw(token)
    exp_unix = extract_macaroon_expiry(decoded)
    _check_expiry(exp_unix, source)

    if command == "stage":
        _check_macaroon_activity(decoded, "stage data from tape", "STAGE")


def _check_macaroon_activity(decoded: str, purpose: str, *activities: str) -> None:
    """Raise an error if a macaroon allows none of ``activities``.

    See :meth:`AuthProvider.check_activity`. Without an activity caveat,
    a macaroon allows everything. With more than one, it allows only the
    activities that are in all of them.
    """
    caveats = [
        [activity.strip() for activity in value.split(",")]
        for value in _caveat_values(decoded, "activity")
    ]
    if not caveats:
        return
    allowed = [a for a in caveats[0] if all(a in caveat for caveat in caveats)]
    if any(activity in allowed for activity in activities):
        return
    needed = " or ".join(activities)
    raise AdaTokenPermissionError(
        f"Your macaroon doesn't allow {needed}, which is needed to {purpose}. "
        f"It allows: {','.join(allowed) or 'nothing'}. "
        f"Use a macaroon with the {needed} activity."
    )


def _check_expiry(exp_unix: Optional[int], source: str) -> None:
    """Check token expiration timestamp.

    Raises:
        AdaAuthError: If expiration field is missing or invalid.
        AdaTokenExpiredError: If the token has expired or will expire soon.
    """
    if exp_unix is None or not isinstance(exp_unix, (int, float)):
        raise AdaAuthError(
            f"Invalid token: missing or invalid expiration field. {source}"
        )

    now = int(time.time())

    if now >= exp_unix:
        raise AdaTokenExpiredError(
            f"Token has expired {now - exp_unix} seconds ago. {source}",
            seconds_ago=now - exp_unix,
        )

    if now >= exp_unix - MIN_VALID_TIME:
        raise AdaTokenExpiredError(
            f"Token will expire in {exp_unix - now} seconds. "
            f"Please use a token that is valid for more than {MIN_VALID_TIME} seconds, "
            f"to ensure Ada can finish the task. {source}",
            seconds_ago=0,
        )
