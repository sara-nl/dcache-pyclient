"""Macaroon service: obtain and revoke macaroons at a dCache WebDAV door.

A macaroon is a bearer token that dCache issues on request, with
restrictions (caveats) chosen by the requester: a path, the allowed
activities, a validity period, client IP addresses and a maximum upload
size. Anyone who has the macaroon can use it within those restrictions,
so it can be used to share data, or to give a job only the access it
needs.

dCache issues macaroons through a WebDAV door, not through the REST
API: a ``POST`` with ``Content-Type: application/macaroon-request``.
A macaroon is revoked the same way, with ``Content-Type:
application/macaroon-revocation``. See the dCache User Guide, chapter
"Understanding macaroons".

This module also has helpers for the CLI: :func:`macaroon_warnings`,
:func:`write_tokenfile`, :func:`log_macaroon`,
:func:`read_macaroon_text`, :func:`rename_revoked_tokenfile` and
:func:`log_revocation`. The library itself never prints warnings or
writes files.
"""
from __future__ import annotations

import html
import ipaddress
import json
import logging
import os
import re
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Optional, Union
from urllib.parse import parse_qs, quote, urlsplit

import httpx

from ada.api import authentication_error, build_ssl_kwargs
from ada.auth import (
    AuthProvider,
    TokenAuth,
    decode_macaroon,
    decode_macaroon_raw,
    extract_macaroon_expiry,
    format_duration,
    get_jwt_expiry,
    get_public_ip,
    is_jwt,
    is_macaroon,
)
from ada.exceptions import (
    AdaAPIError,
    AdaAuthenticationError,
    AdaAuthError,
    AdaForbiddenError,
    AdaNotFoundError,
    AdaPathError,
    AdaValidationError,
)
from ada.models import MacaroonResult, MacaroonRevocation
from ada.utils import encode_path, normalize_path
from ada.webdav import discover_webdav_door

if TYPE_CHECKING:
    from ada.api import DcacheAPI

logger = logging.getLogger("ada.services.macaroon")

#: The activities a macaroon can allow, as named by dCache.
ACTIVITIES = (
    "DOWNLOAD",
    "UPLOAD",
    "DELETE",
    "MANAGE",
    "LIST",
    "READ_METADATA",
    "UPDATE_METADATA",
    "STAGE",
)

DEFAULT_PERMISSIONS = "DOWNLOAD,LIST"
DEFAULT_DURATION = "12h"

#: ADA warns about a validity longer than this. dCache instances may
#: refuse a long validity, but not all do.
ONE_WEEK = 7 * 24 * 3600

_MACAROON_CONTENT_TYPE = "application/macaroon-request"
_REVOCATION_CONTENT_TYPE = "application/macaroon-revocation"

_FRIENDLY_UNITS = {
    "s": 1,
    "sec": 1,
    "m": 60,
    "min": 60,
    "h": 3600,
    "d": 24 * 3600,
    "w": 7 * 24 * 3600,
}

_ISO_DURATION = re.compile(
    r"^P(?:(?P<years>\d+)Y)?(?:(?P<months>\d+)M)?(?:(?P<weeks>\d+)W)?(?:(?P<days>\d+)D)?"
    r"(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+)S)?)?$",
    re.IGNORECASE,
)

_SIZE = re.compile(r"^(\d+(?:\.\d+)?)\s*([KMGTP]?)(I?)(B?)$", re.IGNORECASE)
_SIZE_PREFIXES = "KMGTP"

_DURATION_HELP = (
    "Use a number with a unit: s (seconds), m or min (minutes), h (hours), "
    "d (days) or w (weeks), e.g. '30m', '12h', '7d' or '1d12h'; "
    "or an ISO 8601 duration, e.g. 'PT12H' or 'P7D'."
)


# ---- Parsing and validation of the request ----


def parse_permissions(permissions: Union[str, list[str], tuple[str, ...]]) -> list[str]:
    """Parse the activities a macaroon should allow.

    Args:
        permissions: Comma-separated activities, e.g.
            ``"DOWNLOAD,LIST"``, or a list of them. ``ALL`` means all
            activities. Not case-sensitive.

    Returns:
        The activities, in upper case, without duplicates.

    Raises:
        AdaValidationError: If no activity is given, or one is unknown.
    """
    if isinstance(permissions, str):
        items = permissions.split(",")
    else:
        items = list(permissions)
    result: list[str] = []
    for item in items:
        name = item.strip().upper()
        if not name:
            continue
        names = ACTIVITIES if name == "ALL" else (name,)
        for activity in names:
            if activity not in ACTIVITIES:
                raise AdaValidationError(
                    f"Unknown permission '{item.strip()}'. "
                    f"Valid permissions are: {', '.join(ACTIVITIES)}, or ALL."
                )
            if activity not in result:
                result.append(activity)
    if not result:
        raise AdaValidationError(
            f"No permissions given. Valid permissions are: {', '.join(ACTIVITIES)}, or ALL."
        )
    return result


def parse_duration(duration: str) -> int:
    """Parse the validity of a macaroon.

    Units are not case-sensitive; ``m`` means minutes, as for staging.
    Months and years are refused, since their length varies; use days
    or weeks instead.

    Args:
        duration: A number with a unit, ``s``/``sec`` (seconds),
            ``m``/``min`` (minutes), ``h`` (hours), ``d`` (days) or
            ``w`` (weeks), e.g. ``"12h"``, or several of them, e.g.
            ``"1d12h"``. Or an ISO 8601 duration, e.g. ``"PT12H"``.

    Returns:
        The duration in seconds.

    Raises:
        AdaValidationError: If the duration can't be parsed, uses
            months or years, or is zero.
    """
    text = duration.strip()
    if not text:
        raise AdaValidationError(f"The duration is empty. {_DURATION_HELP}")

    if text[0] in "pP":
        seconds = _parse_iso_duration(text)
    else:
        seconds = _parse_friendly_duration(text)

    if seconds <= 0:
        raise AdaValidationError(f"The duration must be longer than zero: '{duration}'.")
    return seconds


def _parse_iso_duration(text: str) -> int:
    match = _ISO_DURATION.match(text)
    if not match or text.upper() in ("P", "PT") or text.upper().endswith("T"):
        raise AdaValidationError(f"Invalid duration '{text}'. {_DURATION_HELP}")
    parts = {key: int(value) for key, value in match.groupdict().items() if value}
    if "years" in parts or "months" in parts:
        raise AdaValidationError(
            f"Duration '{text}' uses years or months, whose length varies. "
            "Use days or weeks instead, e.g. 'P30D' or '4w'."
        )
    return (
        parts.get("weeks", 0) * _FRIENDLY_UNITS["w"]
        + parts.get("days", 0) * _FRIENDLY_UNITS["d"]
        + parts.get("hours", 0) * _FRIENDLY_UNITS["h"]
        + parts.get("minutes", 0) * _FRIENDLY_UNITS["min"]
        + parts.get("seconds", 0)
    )


def _parse_friendly_duration(text: str) -> int:
    if not re.fullmatch(r"(?:\s*\d+\s*[A-Za-z]+)+\s*", text):
        raise AdaValidationError(f"Invalid duration '{text}'. {_DURATION_HELP}")
    seconds = 0
    for number, unit in re.findall(r"(\d+)\s*([A-Za-z]+)", text):
        unit_lower = unit.lower()
        if unit_lower not in _FRIENDLY_UNITS:
            raise AdaValidationError(
                f"Unknown unit '{unit}' in duration '{text}'. {_DURATION_HELP}"
            )
        seconds += int(number) * _FRIENDLY_UNITS[unit_lower]
    return seconds


def iso_duration(seconds: int) -> str:
    """Format a number of seconds as an ISO 8601 duration.

    Args:
        seconds: A positive number of seconds.

    Returns:
        E.g. ``"PT12H"`` for 43200, or ``"P1DT6H"`` for 108000.
    """
    minutes, secs = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    result = f"P{days}D" if days else "P"
    time_part = "".join(
        f"{value}{unit}" for value, unit in ((hours, "H"), (minutes, "M"), (secs, "S")) if value
    )
    if time_part:
        result += f"T{time_part}"
    return result


def parse_size(size: Union[str, int]) -> int:
    """Parse a file size.

    Args:
        size: A number of bytes, or a number with a unit: ``K``, ``M``,
            ``G``, ``T`` or ``P`` for powers of 1000 (with or without
            ``B``, e.g. ``"10G"`` or ``"10GB"``), or ``Ki``, ``Mi``,
            ``Gi``, ``Ti`` or ``Pi`` for powers of 1024 (e.g.
            ``"10Gi"`` or ``"10GiB"``). Not case-sensitive.

    Returns:
        The size in bytes.

    Raises:
        AdaValidationError: If the size can't be parsed or is zero.
    """
    if isinstance(size, int):
        value = size
    else:
        match = _SIZE.match(size.strip())
        if not match or (match.group(3) and not match.group(2)):
            raise AdaValidationError(
                f"Invalid size '{size}'. Use a number of bytes, or a number with "
                "a unit, e.g. '500M' or '10G' (powers of 1000), or '10Gi' "
                "(powers of 1024)."
            )
        number, prefix, binary = match.group(1), match.group(2).upper(), match.group(3)
        exponent = _SIZE_PREFIXES.index(prefix) + 1 if prefix else 0
        base = 1024 if binary else 1000
        value = int(round(float(number) * base ** exponent))
    if value <= 0:
        raise AdaValidationError(f"The size must be larger than zero: '{size}'.")
    return value


def parse_ip(ip: Union[str, list[str], tuple[str, ...]]) -> list[str]:
    """Parse the client addresses a macaroon should be restricted to.

    Args:
        ip: Comma-separated IP addresses and/or subnets (IPv4 or IPv6),
            e.g. ``"145.100.0.0/16,2001:610:108::/48"``, or a list of
            them. ``"auto"`` means the public address(es) of this
            system, looked up through an external service; it can be
            combined with other items, e.g. ``"auto,192.0.2.0/24"``.

    Returns:
        The addresses and subnets, without duplicates. An address found
        for ``"auto"`` is left out if a given subnet already contains it.

    Raises:
        AdaValidationError: If an address or subnet is invalid, or
            ``"auto"`` can't determine this system's public address.
    """
    items = ip.split(",") if isinstance(ip, str) else list(ip)
    items = [item.strip() for item in items if item.strip()]
    if not items:
        raise AdaValidationError("No IP addresses or subnets given.")

    # Check the given items first, before looking up the public address.
    networks = []
    for item in items:
        if item.lower() == "auto":
            continue
        try:
            networks.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            raise AdaValidationError(
                f"Invalid IP address or subnet '{item}'. Use e.g. '192.0.2.10', "
                "'192.0.2.0/24' or '2001:db8::/32', or 'auto' for the public "
                "address(es) of this system."
            ) from None

    result: list[str] = []
    public: Optional[list[str]] = None
    for item in items:
        if item.lower() != "auto":
            if item not in result:
                result.append(item)
            continue
        if public is None:
            public = _public_addresses()
        for address in public:
            parsed = ipaddress.ip_address(address)
            covered = any(
                parsed in network for network in networks if network.version == parsed.version
            )
            if not covered and address not in result:
                result.append(address)
    return result


def _public_addresses() -> list[str]:
    addresses = [addr for addr in (get_public_ip(4), get_public_ip(6)) if addr]
    if not addresses:
        raise AdaValidationError(
            "Could not determine the public IP address(es) of this system "
            "for 'auto'. Give the address(es) or subnet(s) yourself."
        )
    return addresses


# ---- Requesting a macaroon ----


class MacaroonService:
    """Obtain macaroons from a dCache WebDAV door.

    Args:
        api: Client for the dCache REST API, used to find a WebDAV door,
            and for its authentication and TLS settings.
        default_ip: IP caveat to use when none is given, e.g. from the
            ``macaroon_ip`` config setting.
        http_client: HTTP client to use for the request to the door.
            Created when needed if not given (mainly for tests).
    """

    def __init__(
        self,
        api: DcacheAPI,
        default_ip: Optional[str] = None,
        http_client: Optional[httpx.Client] = None,
    ) -> None:
        self._api = api
        self._default_ip = default_ip
        self._http_client = http_client

    def get_macaroon(
        self,
        path: str,
        permissions: Union[str, list[str]] = DEFAULT_PERMISSIONS,
        duration: str = DEFAULT_DURATION,
        ip: Optional[Union[str, list[str]]] = None,
        chroot: bool = False,
        max_upload: Optional[Union[str, int]] = None,
    ) -> MacaroonResult:
        """Obtain a macaroon for a dCache path.

        See :meth:`ada.client.AdaClient.get_macaroon`.
        """
        auth = self._api.auth
        _refuse_macaroon_auth(auth)

        # Validate everything before contacting dCache.
        door, path = _split_door_and_path(path)
        if not path.startswith("/"):
            raise AdaValidationError(
                f"The path must be an absolute dCache path, starting with '/': '{path}'."
            )
        path = normalize_path(path)
        activities = parse_permissions(permissions)
        seconds = parse_duration(duration)
        if ip is None:
            ip = self._default_ip
        ips = parse_ip(ip) if ip else []
        max_bytes = parse_size(max_upload) if max_upload is not None else None

        path_exists = self._check_path(path, activities)

        if not door:
            door = discover_webdav_door(self._api, auth)
        door = door.rstrip("/")

        caveats = [
            f"{'root' if chroot else 'path'}:{path}",
            f"activity:{','.join(activities)}",
        ]
        if ips:
            caveats.append(f"ip:{','.join(ips)}")
        if max_bytes is not None:
            caveats.append(f"max-upload:{max_bytes}")
        body = {"caveats": caveats, "validity": iso_duration(seconds)}

        logger.debug(
            "Requesting macaroon from %s (auth: %s): %s",
            door, auth.describe(), json.dumps(body),
        )
        response = self._post(f"{door}/", body, auth)
        logger.debug("Macaroon request: HTTP %s %s", response.status_code, response.reason_phrase)
        macaroon = self._macaroon_from_response(response, door, path, auth, seconds)

        result = _make_result(macaroon, door, path, chroot, seconds)
        if not path_exists:
            result = replace(result, path_exists=False)
        return result

    def _check_path(self, path: str, activities: list[str]) -> bool:
        """Check that a macaroon for ``path`` would be of use.

        A macaroon can't give more access than its owner has, so refuse
        a path that doesn't exist or that the owner can't access.

        Returns:
            True if the path exists; False if it doesn't, but the
            macaroon may create it (``UPLOAD`` or ``MANAGE``) in an
            existing directory.
        """
        useless = "so a macaroon for it would be of no use"
        try:
            info = self._api.get(f"namespace/{encode_path(path)}")
        except AdaNotFoundError:
            if not {"UPLOAD", "MANAGE"} & set(activities):
                raise AdaPathError(
                    f"'{path}' doesn't exist in dCache, {useless}. Check that the path is right."
                ) from None
            parent = path.rsplit("/", 1)[0] or "/"
            try:
                self._api.get(f"namespace/{encode_path(parent)}")
            except AdaNotFoundError:
                raise AdaPathError(
                    f"Neither '{path}' nor its directory '{parent}' exists in "
                    f"dCache, {useless}. Check that the path is right."
                ) from None
            except AdaForbiddenError:
                raise AdaForbiddenError(
                    f"You have no access to '{parent}' yourself, {useless}: "
                    "a macaroon can't give more access than you have. "
                    "Check that the path is right."
                ) from None
            return False
        except AdaForbiddenError:
            raise AdaForbiddenError(
                f"You have no access to '{path}' yourself, {useless}: "
                "a macaroon can't give more access than you have. "
                "Check that the path is right."
            ) from None

        if "LIST" in activities and isinstance(info, dict) and info.get("fileType") == "DIR":
            try:
                self._api.get(
                    f"namespace/{encode_path(path)}",
                    params={"children": "true", "limit": "1"},
                )
            except AdaForbiddenError:
                raise AdaForbiddenError(
                    f"You can't list '{path}' yourself, so a macaroon that allows "
                    "LIST would be of no use: a macaroon can't give more access "
                    "than you have. Check that the path is right."
                ) from None
        return True

    def revoke_macaroon(
        self, macaroon: Optional[str] = None, door: Optional[str] = None
    ) -> MacaroonRevocation:
        """Revoke a macaroon.

        See :meth:`ada.client.AdaClient.revoke_macaroon`.
        """
        auth = self._api.auth
        if macaroon is None:
            if not (isinstance(auth, TokenAuth) and is_macaroon(auth.token)):
                raise AdaValidationError(
                    f"You are authenticating with {auth.describe()}, not with a "
                    "macaroon. Give the macaroon to revoke."
                )
            macaroon = auth.token
        macaroon = macaroon.strip()

        # Validate before contacting dCache.
        properties, expires = check_revocable(macaroon)
        iid = properties["iid"]
        if expires and expires <= datetime.now(timezone.utc):
            logger.debug("Macaroon %s has already expired; not revoking it", iid)
            return MacaroonRevocation(
                MacaroonRevocation.EXPIRED, iid, properties=properties, expires=expires,
            )
        if self._is_revoked(macaroon):
            logger.debug("Macaroon %s was already revoked; not revoking it again", iid)
            return MacaroonRevocation(
                MacaroonRevocation.ALREADY_REVOKED, iid, properties=properties, expires=expires,
            )
        if door:
            door, _ = _split_door_and_path(door)
        else:
            door = discover_webdav_door(self._api, auth)
        door = door.rstrip("/")

        self_auth = isinstance(auth, TokenAuth) and auth.token == macaroon
        logger.debug(
            "Revoking macaroon %s at %s (auth: %s)",
            iid, door, "the macaroon itself" if self_auth else auth.describe(),
        )
        response = self._post(
            f"{door}/", {"macaroon": macaroon}, auth, _REVOCATION_CONTENT_TYPE
        )
        logger.debug("Macaroon revocation: HTTP %s %s", response.status_code, response.reason_phrase)
        already = _check_revocation_response(response, door, auth, iid, self_auth)
        status = MacaroonRevocation.ALREADY_REVOKED if already else MacaroonRevocation.REVOKED
        return MacaroonRevocation(status, iid, door=door, properties=properties, expires=expires)

    def _is_revoked(self, macaroon: str) -> bool:
        """Check whether dCache already refuses the macaroon as revoked.

        dCache answers a revocation request the same way whether the
        macaroon was revoked before or not, so ADA asks the REST API
        about the user, with the macaroon itself. Any other answer, e.g.
        a refusal because of the IP caveat, or a network error, counts
        as not revoked.
        """
        macaroon_auth = TokenAuth(macaroon, source="the macaroon to revoke")
        headers = dict(macaroon_auth.headers())
        headers["Accept"] = "application/json"
        client = self._http_client or httpx.Client(
            timeout=30.0,
            follow_redirects=False,
            **build_ssl_kwargs(macaroon_auth, self._api.verify),
        )
        try:
            response = client.get(f"{self._api.base_url.rstrip('/')}/user", headers=headers)
        except httpx.HTTPError as exc:
            logger.debug("Could not check whether the macaroon was revoked: %s", exc)
            return False
        finally:
            if client is not self._http_client:
                client.close()
        logger.debug("Revocation check: HTTP %s %s", response.status_code, response.reason_phrase)
        if response.status_code != 401:
            return False
        return "revoked" in authentication_error(response, macaroon_auth).reason.lower()

    def _post(
        self,
        url: str,
        body: dict,
        auth: AuthProvider,
        content_type: str = _MACAROON_CONTENT_TYPE,
    ) -> httpx.Response:
        headers = dict(auth.headers())
        headers["Content-Type"] = content_type
        headers["Accept"] = "application/json"
        client = self._http_client or httpx.Client(
            timeout=30.0,
            follow_redirects=False,
            **build_ssl_kwargs(auth, self._api.verify),
        )
        try:
            return client.post(
                url, headers=headers, content=json.dumps(body), auth=auth.get_httpx_auth(),
            )
        finally:
            if client is not self._http_client:
                client.close()

    @staticmethod
    def _macaroon_from_response(
        response: httpx.Response, door: str, path: str, auth: AuthProvider, seconds: int
    ) -> str:
        status = response.status_code
        if status == 401:
            raise authentication_error(response, auth)
        if status == 403:
            raise AdaForbiddenError(
                f"dCache refused to issue a macaroon for '{path}': "
                f"{_error_text(response)}. Check that you have access to this "
                "path yourself: a macaroon can't give more access than you have.",
                response_body=response.text,
            )
        if status in (405, 501):
            raise AdaAPIError(
                f"The WebDAV door {door} does not issue macaroons "
                f"(HTTP {status}). Ask your dCache administrators which door "
                "does, and put it before the path, e.g. "
                f"'https://webdav.example.org:2880{path}'.",
                status_code=status,
                response_body=response.text,
            )
        if status >= 400:
            message = _error_text(response)
            maximum = _maximum_duration(message)
            if maximum:
                message = (
                    f"the validity you asked for ({format_duration(seconds)}) is longer "
                    f"than this dCache instance allows ({format_duration(maximum)}). "
                    "Use a shorter --duration."
                )
            raise AdaAPIError(
                f"dCache refused the macaroon request (HTTP {status}): {message}",
                status_code=status,
                response_body=response.text,
            )
        try:
            data = response.json()
        except ValueError:
            data = None
        macaroon = data.get("macaroon") if isinstance(data, dict) else None
        if not macaroon:
            raise AdaAPIError(
                f"The WebDAV door {door} did not return a macaroon (HTTP {status}). "
                "It may not support macaroons; ask your dCache administrators.",
                status_code=status,
                response_body=response.text,
            )
        return macaroon


def _refuse_macaroon_auth(auth: AuthProvider) -> None:
    """Refuse to obtain a macaroon with a macaroon.

    dCache allows it (the new macaroon gets the caveats of both), but
    will refuse it in the future (dCache issue #5339), so ADA refuses it
    from the start, so users don't get used to it.
    """
    if isinstance(auth, TokenAuth) and is_macaroon(auth.token):
        raise AdaAuthError(
            f"You are authenticating with a macaroon ({auth.describe()}). "
            "A macaroon can't be used to obtain a new macaroon. "
            "Use another authentication method: an OIDC token (--tokenfile "
            "with an OIDC token, or --tokenclient), a username and password "
            "(--netrc or --netrcfile), or an X.509 proxy (--proxy or --proxyfile)."
        )


def check_revocable(macaroon: str) -> tuple[dict[str, str], Optional[datetime]]:
    """Check that a token is a macaroon that dCache can revoke.

    Args:
        macaroon: The macaroon.

    Returns:
        The macaroon's properties (with an ``iid``), and when it expires
        (None if it has no ``before`` caveat).

    Raises:
        AdaValidationError: If it is not a macaroon, or it has no Issue
            ID (``iid`` caveat).
    """
    macaroon = macaroon.strip()
    if not is_macaroon(macaroon):
        if is_jwt(macaroon):
            raise AdaValidationError(
                "This is an OIDC token, not a macaroon. ADA can only revoke macaroons."
            )
        raise AdaValidationError("This is not a macaroon, so ADA can't revoke it.")
    try:
        properties = decode_macaroon(macaroon)
        exp_unix = extract_macaroon_expiry(decode_macaroon_raw(macaroon))
    except AdaAuthError as exc:
        raise AdaValidationError(f"The macaroon can't be decoded: {exc}") from exc
    if not properties.get("iid"):
        raise AdaValidationError(
            "The macaroon has no Issue ID (iid caveat), so dCache can't revoke "
            "it. It was probably issued by an older dCache version. Ask your "
            "dCache administrators for help."
        )
    expires = datetime.fromtimestamp(exp_unix, tz=timezone.utc) if exp_unix else None
    return properties, expires


def _check_revocation_response(
    response: httpx.Response, door: str, auth: AuthProvider, iid: str, self_auth: bool
) -> bool:
    """Raise an error if dCache didn't revoke the macaroon.

    Returns:
        True if the macaroon had already been revoked.
    """
    status = response.status_code
    if 200 <= status < 300:
        return False
    ask_admins = (
        "If the macaroon must be revoked, ask your dCache administrators; give "
        f"them its Issue ID ({iid})."
    )
    if status == 401:
        error = authentication_error(response, auth)
        if self_auth and "revoked" in error.reason.lower():
            # dCache refuses the macaroon itself, because it was revoked before.
            logger.debug("Macaroon %s was already revoked", iid)
            return True
        if self_auth and "ip caveat" in error.reason.lower():
            raise AdaAuthenticationError(
                f"{error} The macaroon can't be used from this system to revoke "
                "itself. Authenticate in another way, as the user who obtained "
                "it: --netrc, --proxy or an OIDC token.",
                reason=error.reason,
            )
        raise error
    message = _error_text(response)
    if status == 403:
        raise AdaForbiddenError(
            f"dCache refused to revoke the macaroon: {message}. Only the user "
            "who obtained a macaroon can revoke it: authenticate as that user, "
            f"e.g. with the macaroon itself. {ask_admins}",
            response_body=response.text,
        )
    if status in (405, 501):
        text = (
            f"The WebDAV door {door} does not support revoking macaroons "
            f"(HTTP {status}): this needs a newer dCache version. {ask_admins}"
        )
    elif status == 429:
        text = (
            "You have revoked as many macaroons as this dCache instance allows "
            f"per user (HTTP 429: {message}). A revoked macaroon no longer "
            f"counts once it would have expired anyway. {ask_admins}"
        )
    elif status == 503:
        text = (
            "dCache doesn't accept new revocations right now (HTTP 503: "
            f"{message}), probably because too many macaroons are revoked on "
            f"this dCache instance. {ask_admins}"
        )
    elif status == 400 and "unknown secret" in message.lower():
        text = (
            f"dCache doesn't recognize the macaroon (HTTP 400: {message}). Was "
            f"it issued by another dCache instance? ADA sent the request to {door}."
        )
    else:
        text = f"dCache refused to revoke the macaroon (HTTP {status}): {message}"
    raise AdaAPIError(text, status_code=status, response_body=response.text)


def _split_door_and_path(target: str) -> tuple[Optional[str], str]:
    """Split an optional WebDAV door prefix off a dCache path."""
    if "://" not in target:
        return None, target
    parts = urlsplit(target)
    if parts.scheme != "https":
        raise AdaValidationError(
            f"The WebDAV door must start with 'https://': '{target}'."
        )
    return f"{parts.scheme}://{parts.netloc}", parts.path or "/"


def _error_text(response: httpx.Response) -> str:
    """Get a short, readable error message from an error response.

    dCache answers with JSON (with a ``message``), an HTML page (with
    the message in the title) or plain text.
    """
    reason = response.reason_phrase.strip()
    text = response.text.strip()
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if isinstance(data, dict) and data.get("message"):
        text = str(data["message"])
    elif "<" in text:
        title = re.search(r"<title>(.*?)</title>", text, re.IGNORECASE | re.DOTALL)
        text = title.group(1) if title else re.sub(r"<[^>]+>", " ", text)
        text = html.unescape(" ".join(text.split()))
    return text[:300] or reason or "no reason given"


def _maximum_duration(message: str) -> Optional[int]:
    """Get the maximum validity from dCache's error, in seconds.

    dCache says e.g. "Bad requested caveat: before: requested duration
    beyond maximum allowed (PT8784H)".
    """
    match = re.search(r"beyond maximum allowed \((P[0-9A-Z.]+)\)", message)
    if not match:
        return None
    try:
        return _parse_iso_duration(match.group(1))
    except AdaValidationError:
        return None


def _make_result(
    macaroon: str, door: str, path: str, chroot: bool, seconds: int
) -> MacaroonResult:
    try:
        properties = decode_macaroon(macaroon)
        exp_unix = extract_macaroon_expiry(decode_macaroon_raw(macaroon))
    except AdaAuthError as exc:
        logger.debug("Could not decode the new macaroon: %s", exc)
        properties, exp_unix = {}, None
    expires = datetime.fromtimestamp(exp_unix, tz=timezone.utc) if exp_unix else None

    link_path = "/" if chroot else quote(path, safe="/")
    link = f"{door}{link_path}?authz={quote(macaroon, safe='')}"

    return MacaroonResult(
        macaroon=macaroon,
        door=door,
        path=path,
        chroot=chroot,
        link=link,
        properties=properties,
        expires=expires,
        requested_seconds=seconds,
    )


# ---- Helpers for the CLI ----


def macaroon_warnings(
    result: MacaroonResult,
    auth: Optional[AuthProvider] = None,
    now: Optional[datetime] = None,
) -> list[str]:
    """Check a new macaroon for risky properties.

    A macaroon authorizes anyone who has it, so it should have as few
    permissions, as short a validity and as few client addresses as
    possible. This function only reports; it never refuses.

    Args:
        result: The new macaroon.
        auth: The authentication method it was obtained with, to warn
            when the macaroon outlives the OIDC token.
        now: The current time (for tests).

    Returns:
        Warnings for the user; empty if there are none.
    """
    now = now or datetime.now(timezone.utc)
    props = result.properties
    warnings = []

    if not result.path_exists:
        warnings.append(
            f"'{result.path}' doesn't exist yet. The macaroon is of use only "
            "once it is created, e.g. by uploading it. Check that the path "
            "is right."
        )

    activities = set(props.get("activity", ",".join(ACTIVITIES)).split(","))
    ip = props.get("ip", "")
    if not ip:
        message = (
            "The macaroon has no IP caveat: anyone who gets hold of it can use "
            "it from anywhere. Use --ip to limit it to the addresses where it "
            "will be used."
        )
        if "DELETE" in activities:
            message += " This is especially risky, because it allows DELETE."
        warnings.append(message)
    elif _allows_all_addresses(ip):
        warnings.append(
            f"The macaroon's IP caveat ({ip}) allows all addresses, so it doesn't "
            "protect the macaroon. Use --ip to limit it to the addresses where "
            "it will be used."
        )

    if set(ACTIVITIES) - {"READ_METADATA"} <= activities:
        warnings.append(
            "The macaroon allows all activities. Give only the permissions "
            "that are needed, e.g. --permissions DOWNLOAD,LIST."
        )

    if result.requested_seconds > ONE_WEEK:
        warnings.append(
            f"You asked for a validity of {format_duration(result.requested_seconds)}, "
            "longer than one week. The longer a macaroon is valid, the longer "
            "it can be abused when stolen."
        )

    if result.expires and result.requested_seconds:
        given = (result.expires - now).total_seconds()
        if given < result.requested_seconds - 60:
            warnings.append(
                f"dCache gave the macaroon a shorter validity than you asked "
                f"for: it expires at {_format_time(result.expires)} "
                f"(in {format_duration(max(0, given))})."
            )

    if isinstance(auth, TokenAuth) and is_jwt(auth.token) and result.expires:
        token_exp = get_jwt_expiry(auth.token)
        if token_exp and token_exp < result.expires.timestamp():
            token_expires = datetime.fromtimestamp(token_exp, tz=timezone.utc)
            warnings.append(
                f"The macaroon (valid until {_format_time(result.expires)}) stays "
                "valid after the OIDC token it was obtained with expires "
                f"({_format_time(token_expires)})."
            )

    return warnings


def _allows_all_addresses(ip_caveat: str) -> bool:
    for item in ip_caveat.split(","):
        try:
            if ipaddress.ip_network(item.strip(), strict=False).prefixlen == 0:
                return True
        except ValueError:
            continue
    return False


def _format_time(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def write_tokenfile(result: MacaroonResult, filename: str) -> Path:
    """Save a macaroon in a tokenfile, in rclone config format.

    The file can be used with ``ada-cli --tokenfile`` (its ``url`` line
    tells ADA which WebDAV door to use) and as an rclone config file,
    with the file name (without ``.conf``) as the remote name. The file
    gets permissions 600. An existing tokenfile is overwritten, but a
    file that doesn't look like a tokenfile is not.

    Args:
        result: The macaroon.
        filename: The file to write. ``.conf`` is added if it doesn't
            end with it, and ``~`` is expanded.

    Returns:
        The path of the file.

    Raises:
        AdaPathError: If the file is a directory, or exists and doesn't
            look like a tokenfile.
    """
    path = check_tokenfile_target(filename)
    remote = re.sub(r"[^\w.-]", "_", path.stem) or "dcache"
    content = (
        f"[{remote}]\n"
        "type = webdav\n"
        f"url = {result.door}\n"
        "vendor = other\n"
        "user =\n"
        "pass =\n"
        f"bearer_token = {result.macaroon}\n"
    )
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        os.chmod(path, 0o600)  # an existing file may have had other permissions
        handle.write(content)
    return path


def check_tokenfile_target(filename: str) -> Path:
    """Check that a macaroon may be saved in a file, before obtaining it.

    Args:
        filename: The file to write. ``.conf`` is added if it doesn't
            end with it, and ``~`` is expanded.

    Returns:
        The path of the file, ending with ``.conf``.

    Raises:
        AdaPathError: If the file is a directory, exists and doesn't
            look like a tokenfile, or its directory doesn't exist.
    """
    path = Path(filename).expanduser()
    if path.is_dir():
        # Probably meant as the directory to put the tokenfile in.
        directory = filename.rstrip("/")
        raise AdaPathError(
            f"'{directory or '/'}' is a directory. Give a name for the tokenfile, "
            f"e.g. '{directory}/share'."
        )
    if path.suffix.lower() != ".conf":
        # A recognisable name, e.g. for .gitignore; NAME.conf has remote NAME.
        path = path.with_name(path.name + ".conf")
    if path.is_dir():
        raise AdaPathError(
            f"'{path}' is a directory. Give another name for the tokenfile."
        )
    if path.exists() and not _looks_like_tokenfile(path):
        raise AdaPathError(
            f"'{path}' already exists and doesn't look like a tokenfile, so ADA "
            "doesn't overwrite it. Choose another file name, or remove the file first."
        )
    if not path.parent.is_dir():
        raise AdaPathError(f"Directory '{path.parent}' does not exist.")
    return path


def _looks_like_tokenfile(path: Path) -> bool:
    """Check whether an existing file looks like a tokenfile.

    That is: empty, an rclone config with a ``bearer_token`` line, or a
    single line without spaces (a bare token).
    """
    try:
        if path.stat().st_size > 1024 * 1024:
            return False
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    if not lines:
        return True
    if any(line.startswith("bearer_token") for line in lines):
        return True
    return len(lines) == 1 and not re.search(r"\s", lines[0])


def default_log_path() -> Path:
    """The file :func:`log_macaroon` writes to by default: ``~/.ada/macaroons.log``."""
    return Path.home() / ".ada" / "macaroons.log"


def _append_log(entry: dict, logfile: Optional[str]) -> Path:
    """Append a JSON line to the macaroon log, with permissions 600."""
    path = Path(logfile).expanduser() if logfile else default_log_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as handle:
        os.chmod(path, 0o600)
        handle.write(json.dumps(entry) + "\n")
    return path


def log_macaroon(result: MacaroonResult, logfile: Optional[str] = None) -> Path:
    """Record the properties of a new macaroon in a log file.

    Without the macaroon itself or its signature, so the log can't be
    used to steal it. The ``iid`` property identifies the macaroon, e.g.
    for a dCache administrator who revokes it. Each line is a JSON
    object. The file gets permissions 600.

    Args:
        result: The macaroon.
        logfile: The log file; defaults to :func:`default_log_path`.

    Returns:
        The path of the log file.
    """
    entry = {
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "door": result.door,
        "path": result.path,
        "chroot": result.chroot,
        "expires": result.expires.isoformat(timespec="seconds") if result.expires else None,
        "properties": result.properties,
    }
    return _append_log(entry, logfile)


def read_macaroon_text(text: str) -> tuple[str, Optional[str]]:
    """Find a macaroon in a tokenfile, a link or a bare macaroon.

    Args:
        text: The content of a tokenfile (rclone config format, with a
            ``bearer_token`` line and optionally a ``url`` line), a link
            with ``?authz=<macaroon>``, or the macaroon itself.

    Returns:
        The macaroon, and the WebDAV door from the ``url`` line or the
        link (None if there is none).

    Raises:
        AdaValidationError: If there is no token in the text.
    """
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    door = None
    for line in lines:
        key, _, value = line.partition("=")
        if key.strip() == "url" and value.strip():
            door = value.strip().rstrip("/")
    for line in lines:
        key, _, value = line.partition("=")
        if key.strip() == "bearer_token":
            if not value.strip():
                raise AdaValidationError("The bearer_token in the tokenfile is empty.")
            return value.strip(), door
    if not lines:
        raise AdaValidationError("No macaroon found: the input is empty.")
    first = lines[0]
    if "://" in first:
        parts = urlsplit(first)
        tokens = parse_qs(parts.query).get("authz")
        if not tokens:
            raise AdaValidationError("The link has no macaroon (no '?authz=...').")
        return tokens[0].strip(), f"{parts.scheme}://{parts.netloc}"
    return first, door


def revoked_tokenfile_name(path: Path) -> Path:
    """The name for a tokenfile with a revoked macaroon.

    ``<name>.revoked``, or ``<name>.revoked.1``, ``.revoked.2``, ... if
    that already exists.
    """
    target = path.with_name(path.name + ".revoked")
    number = 1
    while target.exists():
        target = path.with_name(f"{path.name}.revoked.{number}")
        number += 1
    return target


def rename_revoked_tokenfile(path: Path) -> Path:
    """Rename a tokenfile with a revoked macaroon, so it isn't used anymore.

    It is renamed, not removed, because it may contain other useful
    information, e.g. other rclone remotes.

    Args:
        path: The tokenfile.

    Returns:
        The new path, from :func:`revoked_tokenfile_name`.
    """
    target = revoked_tokenfile_name(path)
    path.rename(target)
    return target


def log_revocation(revocation: MacaroonRevocation, logfile: Optional[str] = None) -> Path:
    """Record a revocation in the log file of :func:`log_macaroon`.

    Args:
        revocation: The revocation.
        logfile: The log file; defaults to :func:`default_log_path`.

    Returns:
        The path of the log file.
    """
    entry = {
        "revoked": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "iid": revocation.iid,
        "door": revocation.door,
        "expires": revocation.expires.isoformat(timespec="seconds") if revocation.expires else None,
        "properties": revocation.properties,
    }
    return _append_log(entry, logfile)
