"""Tests for ada.services.macaroon and the getmacaroon CLI command."""

from __future__ import annotations

import base64
import json
import stat
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import quote, unquote

import httpx
import pytest

from ada.auth import TokenAuth, TokenFileAuth, decode_macaroon
from ada.cli import commands
from ada.exceptions import (
    AdaAPIError,
    AdaAuthenticationError,
    AdaAuthError,
    AdaForbiddenError,
    AdaNotFoundError,
    AdaPathError,
    AdaValidationError,
)
from ada.models import MacaroonResult
from ada.services import macaroon as mod
from ada.services.macaroon import (
    ACTIVITIES,
    MacaroonService,
    iso_duration,
    log_macaroon,
    macaroon_warnings,
    parse_duration,
    parse_ip,
    parse_permissions,
    parse_size,
    write_tokenfile,
)
from ada.webdav import _door_from_tokenfile

DOOR = "https://webdav.example.org:2880"
PATH = "/pnfs/example.org/data/project"


def make_macaroon(before="2030-01-01T00:00:00.000Z", path=PATH, activity="DOWNLOAD,LIST",
                  ip="", iid="xK3dqTbe", max_upload=""):
    """A fake macaroon, close enough to dCache's V1 format for ADA's decoder."""
    lines = [
        "0029identifier abcdefgh",
        f"cid iid:{iid}",
        "cid id:1000;1000;alice",
        f"cid before:{before}",
        f"cid path:{path}",
        f"cid activity:{activity}",
    ]
    if ip:
        lines.append(f"cid ip:{ip}")
    if max_upload:
        lines.append(f"cid max-upload:{max_upload}")
    lines.append("002fsignature 0123456789abcdef")
    text = "\n".join(lines)
    return base64.urlsafe_b64encode(b"001clocation test-macaroon\n" + text.encode()).decode()


def make_result(seconds=12 * 3600, expires_in=12 * 3600, now=None, **caveats):
    now = now or datetime.now(timezone.utc)
    token = make_macaroon(**caveats)
    return MacaroonResult(
        macaroon=token,
        door=DOOR,
        path=PATH,
        chroot=False,
        link=f"{DOOR}{PATH}?authz={token}",
        properties=decode_macaroon(token),
        expires=now + timedelta(seconds=expires_in),
        requested_seconds=seconds,
    )


# ---- Parsing ----


class TestParsePermissions:
    @pytest.mark.parametrize("spec, expected", [
        ("DOWNLOAD,LIST", ["DOWNLOAD", "LIST"]),
        ("download, list", ["DOWNLOAD", "LIST"]),
        ("LIST,LIST,", ["LIST"]),
        (["UPLOAD", "stage"], ["UPLOAD", "STAGE"]),
        ("ALL", list(ACTIVITIES)),
        ("LIST,all", ["LIST"] + [a for a in ACTIVITIES if a != "LIST"]),
    ])
    def test_valid(self, spec, expected):
        assert parse_permissions(spec) == expected

    def test_all_expands_to_eight_activities(self):
        assert len(parse_permissions("ALL")) == 8

    @pytest.mark.parametrize("spec", ["READ", "DOWNLOAD,WRITE", "", " , "])
    def test_invalid(self, spec):
        with pytest.raises(AdaValidationError, match="Valid permissions are"):
            parse_permissions(spec)


class TestParseDuration:
    @pytest.mark.parametrize("text, seconds", [
        ("12h", 12 * 3600),
        ("30min", 1800),
        ("90s", 90),
        ("5sec", 5),
        ("7d", 7 * 86400),
        ("2w", 14 * 86400),
        ("1d12h", 36 * 3600),
        ("1D 12H", 36 * 3600),
        ("PT12H", 12 * 3600),
        ("pt30m", 1800),
        ("P7D", 7 * 86400),
        ("P1W", 7 * 86400),
        ("P1DT6H30M15S", 86400 + 6 * 3600 + 30 * 60 + 15),
    ])
    def test_valid(self, text, seconds):
        assert parse_duration(text) == seconds

    @pytest.mark.parametrize("text, seconds", [
        ("2m", 120),
        ("2M", 120),
        ("1h30m", 5400),
    ])
    def test_m_means_minutes(self, text, seconds):
        # As for 'stage --lifetime', M means minutes.
        assert parse_duration(text) == seconds

    @pytest.mark.parametrize("text", ["P2M", "P1Y", "P1Y2M"])
    def test_months_and_years_refused(self, text):
        with pytest.raises(AdaValidationError, match="years or months"):
            parse_duration(text)

    @pytest.mark.parametrize("text", ["", "12", "h", "P", "PT", "P1DT", "12x", "12 hours", "-1h"])
    def test_invalid(self, text):
        with pytest.raises(AdaValidationError):
            parse_duration(text)

    @pytest.mark.parametrize("text", ["0h", "PT0S"])
    def test_zero(self, text):
        with pytest.raises(AdaValidationError, match="longer than zero"):
            parse_duration(text)


@pytest.mark.parametrize("seconds, iso", [
    (43200, "PT12H"),
    (1800, "PT30M"),
    (5, "PT5S"),
    (7 * 86400, "P7D"),
    (86400 + 6 * 3600 + 61, "P1DT6H1M1S"),
])
def test_iso_duration(seconds, iso):
    assert iso_duration(seconds) == iso
    assert parse_duration(iso) == seconds


class TestParseSize:
    @pytest.mark.parametrize("text, size", [
        ("1000", 1000),
        (5000, 5000),
        ("500M", 500 * 10**6),
        ("10G", 10 * 10**9),
        ("10GB", 10 * 10**9),
        ("10g", 10 * 10**9),
        ("10Gi", 10 * 2**30),
        ("10GiB", 10 * 2**30),
        ("1.5K", 1500),
        ("2T", 2 * 10**12),
        ("1Pi", 2**50),
    ])
    def test_valid(self, text, size):
        assert parse_size(text) == size

    @pytest.mark.parametrize("text", ["", "10X", "G", "5i", "ten", "-1", "10 G B"])
    def test_invalid(self, text):
        with pytest.raises(AdaValidationError, match="Invalid size"):
            parse_size(text)

    @pytest.mark.parametrize("text", ["0", 0, "0G"])
    def test_zero(self, text):
        with pytest.raises(AdaValidationError, match="larger than zero"):
            parse_size(text)


class TestParseIp:
    @pytest.mark.parametrize("spec, expected", [
        ("192.0.2.10", ["192.0.2.10"]),
        ("192.0.2.0/24, 2001:db8::/32", ["192.0.2.0/24", "2001:db8::/32"]),
        (["198.51.100.0/24"], ["198.51.100.0/24"]),
    ])
    def test_valid(self, spec, expected):
        assert parse_ip(spec) == expected

    @pytest.mark.parametrize("spec", ["192.0.2.300", "example.org", "192.0.2.0/24,nope", ","])
    def test_invalid(self, spec):
        with pytest.raises(AdaValidationError):
            parse_ip(spec)

    def test_auto(self):
        addresses = {4: "203.0.113.5", 6: "2001:db8::5"}
        with patch("ada.services.macaroon.get_public_ip", side_effect=addresses.get):
            assert parse_ip("auto") == ["203.0.113.5", "2001:db8::5"]

    def test_auto_ipv4_only(self):
        with patch("ada.services.macaroon.get_public_ip",
                   side_effect=lambda v: "203.0.113.5" if v == 4 else None):
            assert parse_ip("AUTO") == ["203.0.113.5"]

    @pytest.mark.parametrize("spec", ["auto", "auto,192.0.2.0/24"])
    def test_auto_fails(self, spec):
        # Without this system's address, the macaroon wouldn't work here: refuse.
        with patch("ada.services.macaroon.get_public_ip", return_value=None):
            with pytest.raises(AdaValidationError, match="Could not determine"):
                parse_ip(spec)

    @pytest.mark.parametrize("spec, expected", [
        ("auto,192.0.2.0/24", ["203.0.113.5", "2001:db8::5", "192.0.2.0/24"]),
        ("192.0.2.0/24, Auto", ["192.0.2.0/24", "203.0.113.5", "2001:db8::5"]),
        (["2001:db8:1::/48", "auto"], ["2001:db8:1::/48", "203.0.113.5", "2001:db8::5"]),
        # Duplicates are left out
        ("auto,auto", ["203.0.113.5", "2001:db8::5"]),
        ("192.0.2.1,192.0.2.1,auto", ["192.0.2.1", "203.0.113.5", "2001:db8::5"]),
        ("203.0.113.5,auto", ["203.0.113.5", "2001:db8::5"]),
        # So are addresses within a given subnet, wherever "auto" is
        ("auto,203.0.113.0/24", ["2001:db8::5", "203.0.113.0/24"]),
        ("2001:db8::/32,auto", ["2001:db8::/32", "203.0.113.5"]),
    ])
    def test_auto_in_list(self, spec, expected):
        addresses = {4: "203.0.113.5", 6: "2001:db8::5"}
        with patch("ada.services.macaroon.get_public_ip", side_effect=addresses.get) as lookup:
            assert parse_ip(spec) == expected
        assert lookup.call_count == 2  # looked up once, even with "auto" twice

    def test_invalid_item_checked_before_lookup(self):
        with patch("ada.services.macaroon.get_public_ip") as lookup:
            with pytest.raises(AdaValidationError, match="'nope'"):
                parse_ip("auto,nope")
        lookup.assert_not_called()


def test_decode_macaroon_includes_iid_and_max_upload():
    properties = decode_macaroon(make_macaroon(iid="xK3dqTbe", max_upload="1000"))
    assert properties["iid"] == "xK3dqTbe"
    assert properties["id"] == "1000;1000;alice"
    assert properties["max-upload"] == "1000"


# ---- Requesting a macaroon ----


class Recorder:
    """A MockTransport handler that records requests and returns a fixed response."""

    def __init__(self, response):
        self.response = response
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        return self.response


class FakeAPI:
    """The REST API for MacaroonService: namespace lookups and settings.

    ``namespace`` maps a path to what ``GET namespace/<path>`` returns,
    or to an exception to raise; a path that isn't in it is a directory.
    Listings (``children=true``) raise ``list_error`` if set.
    """

    def __init__(self, auth=None, namespace=None, list_error=None):
        self.auth = auth or TokenAuth("oidc-token-placeholder")
        self.verify = True
        self.base_url = "https://dcache.example.org:3880/api/v1"
        self.namespace = namespace or {}
        self.list_error = list_error
        self.gets = []

    def get(self, endpoint, params=None):
        self.gets.append((endpoint, params))
        path = unquote(endpoint[len("namespace/"):])
        info = self.namespace.get(path, {"fileType": "DIR"})
        if isinstance(info, Exception):
            raise info
        if params and params.get("children") == "true" and self.list_error:
            raise self.list_error
        return info


def make_service(response, auth=None, default_ip=None, api=None):
    recorder = Recorder(response)
    api = api or FakeAPI(auth=auth)
    service = MacaroonService(
        api, default_ip=default_ip,
        http_client=httpx.Client(transport=httpx.MockTransport(recorder)),
    )
    return service, recorder


def ok_response(token=None):
    token = token or make_macaroon()
    return httpx.Response(200, json={
        "macaroon": token,
        "uri": {"targetWithMacaroon": f"{DOOR}/?authz={token}"},
    })


@pytest.fixture
def no_discovery():
    with patch("ada.services.macaroon.discover_webdav_door", return_value=DOOR) as discover:
        yield discover


class TestGetMacaroon:
    def test_request(self, no_discovery):
        token = make_macaroon()
        service, recorder = make_service(ok_response(token))
        result = service.get_macaroon(
            PATH + "/", permissions="download,list", duration="1d", ip="192.0.2.0/24",
            max_upload="10G",
        )

        [request] = recorder.requests
        assert request.method == "POST"
        assert str(request.url) == f"{DOOR}/"
        assert request.headers["Content-Type"] == "application/macaroon-request"
        assert request.headers["Authorization"] == "Bearer oidc-token-placeholder"
        assert json.loads(request.content) == {
            "caveats": [
                f"path:{PATH}",
                "activity:DOWNLOAD,LIST",
                "ip:192.0.2.0/24",
                "max-upload:10000000000",
            ],
            "validity": "P1D",
        }

        assert result.macaroon == token
        assert result.door == DOOR
        assert result.path == PATH
        assert result.link == f"{DOOR}{PATH}?authz={quote(token, safe='')}"
        assert result.properties["iid"] == "xK3dqTbe"
        assert result.expires == datetime(2030, 1, 1, tzinfo=timezone.utc)
        assert result.requested_seconds == 86400

    def test_defaults(self, no_discovery):
        service, recorder = make_service(ok_response())
        service.get_macaroon(PATH)
        body = json.loads(recorder.requests[0].content)
        assert body == {"caveats": [f"path:{PATH}", "activity:DOWNLOAD,LIST"], "validity": "PT12H"}

    @pytest.mark.parametrize("ip, expected", [
        (None, "ip:192.0.2.0/24,2001:db8::/32"),  # the configured default
        ("198.51.100.7", "ip:198.51.100.7"),      # --ip overrides it
    ])
    def test_default_ip_from_config(self, no_discovery, ip, expected):
        service, recorder = make_service(ok_response(), default_ip="192.0.2.0/24,2001:db8::/32")
        service.get_macaroon(PATH, ip=ip)
        caveats = json.loads(recorder.requests[0].content)["caveats"]
        assert [c for c in caveats if c.startswith("ip:")] == [expected]

    def test_invalid_default_ip(self, no_discovery):
        service, recorder = make_service(ok_response(), default_ip="not-an-ip")
        with pytest.raises(AdaValidationError, match="not-an-ip"):
            service.get_macaroon(PATH)
        assert not recorder.requests

    def test_chroot(self, no_discovery):
        token = make_macaroon()
        service, recorder = make_service(ok_response(token))
        result = service.get_macaroon(PATH, chroot=True)
        assert json.loads(recorder.requests[0].content)["caveats"][0] == f"root:{PATH}"
        assert result.chroot
        assert result.link == f"{DOOR}/?authz={quote(token, safe='')}"

    def test_link_encodes_path(self, no_discovery):
        service, _ = make_service(ok_response())
        result = service.get_macaroon("/data/my dir")
        assert result.link.startswith(f"{DOOR}/data/my%20dir?authz=")

    def test_door_in_path_skips_discovery(self):
        service, recorder = make_service(ok_response())
        with patch("ada.services.macaroon.discover_webdav_door") as discover:
            result = service.get_macaroon(f"https://other.example.org:2881{PATH}")
        discover.assert_not_called()
        assert str(recorder.requests[0].url) == "https://other.example.org:2881/"
        assert result.path == PATH

    def test_plain_http_door_refused(self, no_discovery):
        service, recorder = make_service(ok_response())
        with pytest.raises(AdaValidationError, match="https://"):
            service.get_macaroon(f"http://other.example.org{PATH}")
        assert not recorder.requests

    def test_relative_path_refused(self, no_discovery):
        service, recorder = make_service(ok_response())
        with pytest.raises(AdaValidationError, match="absolute"):
            service.get_macaroon("data/project")
        assert not recorder.requests

    @pytest.mark.parametrize("kwargs", [
        {"permissions": "WRITE"},
        {"duration": "2x"},
        {"ip": "not-an-ip"},
        {"max_upload": "10X"},
    ])
    def test_invalid_arguments_fail_before_any_request(self, no_discovery, kwargs):
        service, recorder = make_service(ok_response())
        with pytest.raises(AdaValidationError):
            service.get_macaroon(PATH, **kwargs)
        assert not recorder.requests
        no_discovery.assert_not_called()

    def test_macaroon_authentication_refused(self, no_discovery):
        service, recorder = make_service(ok_response(), auth=TokenAuth(make_macaroon()))
        with pytest.raises(AdaAuthError, match="can't be used to obtain a new macaroon"):
            service.get_macaroon(PATH)
        assert not recorder.requests

    def test_401_with_reason(self, no_discovery):
        response = httpx.Response(401, extensions={"reason_phrase": b"login failed: token expired"})
        service, _ = make_service(response)
        with pytest.raises(AdaAuthenticationError, match="token expired"):
            service.get_macaroon(PATH)

    def test_403(self, no_discovery):
        service, _ = make_service(httpx.Response(403, text="Permission denied"))
        with pytest.raises(AdaForbiddenError, match=f"for '{PATH}': Permission denied"):
            service.get_macaroon(PATH)

    @pytest.mark.parametrize("status", [405, 501])
    def test_door_without_macaroon_support(self, no_discovery, status):
        service, _ = make_service(httpx.Response(status, text="Method POST is not implemented."))
        with pytest.raises(AdaAPIError, match="does not issue macaroons"):
            service.get_macaroon(PATH)

    def test_400_shows_html_title(self, no_discovery):
        page = "<html><head><title>Error 400 Bad caveat &amp; more</title></head><body>x</body></html>"
        service, _ = make_service(httpx.Response(400, text=page))
        with pytest.raises(AdaAPIError, match="HTTP 400\\): Error 400 Bad caveat & more$"):
            service.get_macaroon(PATH)

    def test_400_shows_json_message(self, no_discovery):
        body = {"message": "Bad requested caveat: path: no such directory", "status": "400"}
        service, _ = make_service(httpx.Response(400, json=body))
        with pytest.raises(AdaAPIError, match="HTTP 400\\): Bad requested caveat: path: no such directory$"):
            service.get_macaroon(PATH)

    def test_duration_beyond_maximum(self, no_discovery):
        # As returned by dCache 11 for a duration longer than allowed
        body = {
            "message": "Bad requested caveat: before: requested duration "
                       "beyond maximum allowed (PT8784H)",
            "url": f"{DOOR}/",
            "status": "400",
        }
        service, _ = make_service(httpx.Response(400, json=body))
        with pytest.raises(AdaAPIError) as excinfo:
            service.get_macaroon(PATH, duration="370d")
        message = str(excinfo.value)
        assert "(370d 0s) is longer than this dCache instance allows (366d 0s)" in message
        assert "shorter --duration" in message

    @pytest.mark.parametrize("response", [
        httpx.Response(200, text="<html>Welcome</html>"),
        httpx.Response(200, json={"uri": {}}),
    ])
    def test_no_macaroon_in_response(self, no_discovery, response):
        service, _ = make_service(response)
        with pytest.raises(AdaAPIError, match="did not return a macaroon"):
            service.get_macaroon(PATH)

    def test_repr_hides_macaroon(self, no_discovery):
        token = make_macaroon()
        service, _ = make_service(ok_response(token))
        result = service.get_macaroon(PATH)
        assert token not in repr(result)


PARENT = PATH.rsplit("/", 1)[0]


class TestCheckPath:
    """A macaroon for a path that doesn't exist, or that the owner can't access, is of no use."""

    def _get(self, permissions, **api_kwargs):
        api = FakeAPI(**api_kwargs)
        service, recorder = make_service(ok_response(), api=api)
        return service, recorder, api, permissions

    @pytest.mark.parametrize("permissions", ["LIST", "DOWNLOAD", "READ_METADATA,DELETE"])
    def test_missing_path_refused(self, no_discovery, permissions):
        service, recorder, _, _ = self._get(
            permissions, namespace={PATH: AdaNotFoundError("Not found")})
        with pytest.raises(AdaPathError, match=f"'{PATH}' doesn't exist in dCache"):
            service.get_macaroon(PATH, permissions=permissions)
        assert recorder.requests == []
        no_discovery.assert_not_called()

    @pytest.mark.parametrize("permissions", ["UPLOAD", "MANAGE", "DOWNLOAD,UPLOAD"])
    def test_missing_path_that_may_be_created(self, no_discovery, permissions):
        service, recorder, api, _ = self._get(
            permissions, namespace={PATH: AdaNotFoundError("Not found")})
        result = service.get_macaroon(PATH, permissions=permissions)
        assert len(recorder.requests) == 1
        assert result.path_exists is False
        assert (f"namespace/{quote(PARENT, safe='')}", None) in api.gets

    def test_missing_parent_refused(self, no_discovery):
        service, recorder, _, _ = self._get("UPLOAD", namespace={
            PATH: AdaNotFoundError("Not found"), PARENT: AdaNotFoundError("Not found"),
        })
        with pytest.raises(AdaPathError, match=f"nor its directory '{PARENT}' exists"):
            service.get_macaroon(PATH, permissions="UPLOAD")
        assert recorder.requests == []

    def test_inaccessible_parent_refused(self, no_discovery):
        service, recorder, _, _ = self._get("UPLOAD", namespace={
            PATH: AdaNotFoundError("Not found"), PARENT: AdaForbiddenError("Forbidden"),
        })
        with pytest.raises(AdaForbiddenError, match=f"no access to '{PARENT}' yourself"):
            service.get_macaroon(PATH, permissions="UPLOAD")
        assert recorder.requests == []

    def test_inaccessible_path_refused(self, no_discovery):
        service, recorder, _, _ = self._get(
            "DOWNLOAD", namespace={PATH: AdaForbiddenError("Forbidden")})
        with pytest.raises(AdaForbiddenError, match=f"no access to '{PATH}' yourself"):
            service.get_macaroon(PATH, permissions="DOWNLOAD")
        assert recorder.requests == []

    def test_unlistable_directory_refused_for_list(self, no_discovery):
        service, recorder, api, _ = self._get("LIST", list_error=AdaForbiddenError("Forbidden"))
        with pytest.raises(AdaForbiddenError, match=f"can't list '{PATH}' yourself"):
            service.get_macaroon(PATH, permissions="DOWNLOAD,LIST")
        assert recorder.requests == []
        assert (f"namespace/{quote(PATH, safe='')}",
                {"children": "true", "limit": "1"}) in api.gets

    @pytest.mark.parametrize("permissions, api_kwargs", [
        ("LIST", {"namespace": {PATH: AdaNotFoundError("Not found")}}),
        ("UPLOAD", {"namespace": {PATH: AdaNotFoundError("Not found"),
                                  PARENT: AdaNotFoundError("Not found")}}),
        ("UPLOAD", {"namespace": {PATH: AdaNotFoundError("Not found"),
                                  PARENT: AdaForbiddenError("Forbidden")}}),
        ("DOWNLOAD", {"namespace": {PATH: AdaForbiddenError("Forbidden")}}),
        ("LIST", {"list_error": AdaForbiddenError("Forbidden")}),
    ])
    def test_refusal_suggests_checking_path(self, no_discovery, permissions, api_kwargs):
        service, _, _, _ = self._get(permissions, **api_kwargs)
        with pytest.raises((AdaPathError, AdaForbiddenError),
                           match="Check that the path is right"):
            service.get_macaroon(PATH, permissions=permissions)

    def test_unlistable_directory_fine_without_list(self, no_discovery):
        # A directory may allow lookup but not listing; downloading files from it still works.
        service, recorder, api, _ = self._get(
            "DOWNLOAD", list_error=AdaForbiddenError("Forbidden"))
        result = service.get_macaroon(PATH, permissions="DOWNLOAD")
        assert result.path_exists is True
        assert len(recorder.requests) == 1
        assert all(params is None for _, params in api.gets)

    def test_file_not_listed(self, no_discovery):
        service, recorder, api, _ = self._get(
            "LIST", namespace={PATH: {"fileType": "REGULAR"}},
            list_error=AdaForbiddenError("Forbidden"))
        service.get_macaroon(PATH, permissions="LIST")
        assert len(recorder.requests) == 1
        assert all(params is None for _, params in api.gets)


# ---- Warnings ----


def _warnings(now=None, auth=None, **kwargs):
    now = now or datetime.now(timezone.utc)
    return macaroon_warnings(make_result(now=now, **kwargs), auth=auth, now=now)


class TestMacaroonWarnings:
    def test_safe_macaroon_has_no_warnings(self):
        assert _warnings(ip="192.0.2.0/24") == []

    def test_no_ip(self):
        [warning] = _warnings()
        assert "no IP caveat" in warning
        assert "DELETE" not in warning

    def test_no_ip_with_delete(self):
        [warning] = _warnings(activity="DOWNLOAD,DELETE")
        assert "no IP caveat" in warning
        assert "allows DELETE" in warning

    @pytest.mark.parametrize("ip", ["0.0.0.0/0", "192.0.2.0/24,::/0"])
    def test_ip_allows_everything(self, ip):
        [warning] = _warnings(ip=ip)
        assert "allows all addresses" in warning

    @pytest.mark.parametrize("activity", [
        ",".join(ACTIVITIES),
        ",".join(a for a in ACTIVITIES if a != "READ_METADATA"),
    ])
    def test_all_activities(self, activity):
        [warning] = _warnings(ip="192.0.2.0/24", activity=activity)
        assert "all activities" in warning

    def test_longer_than_one_week(self):
        eight_days = 8 * 86400
        [warning] = _warnings(ip="192.0.2.0/24", seconds=eight_days, expires_in=eight_days)
        assert "longer than one week" in warning

    def test_exactly_one_week_is_fine(self):
        week = 7 * 86400
        assert _warnings(ip="192.0.2.0/24", seconds=week, expires_in=week) == []

    def test_shortened_by_dcache(self):
        [warning] = _warnings(ip="192.0.2.0/24", seconds=86400, expires_in=3600)
        assert "shorter validity" in warning

    def test_outlives_oidc_token(self, make_jwt_token):
        auth = TokenAuth(make_jwt_token(exp_offset=3600))
        [warning] = _warnings(ip="192.0.2.0/24", auth=auth)
        assert "OIDC token" in warning

    def test_within_oidc_token_lifetime(self, make_jwt_token):
        auth = TokenAuth(make_jwt_token(exp_offset=24 * 3600))
        assert _warnings(ip="192.0.2.0/24", auth=auth) == []

    def test_path_does_not_exist_yet(self):
        now = datetime.now(timezone.utc)
        result = replace(make_result(now=now, ip="192.0.2.0/24"), path_exists=False)
        [warning] = macaroon_warnings(result, now=now)
        assert f"'{PATH}' doesn't exist yet" in warning


# ---- Tokenfile and log ----


class TestWriteTokenfile:
    def test_new_file(self, tmp_path):
        result = make_result()
        path = write_tokenfile(result, str(tmp_path / "share.conf"))
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        content = path.read_text()
        assert content.startswith("[share]\ntype = webdav\n")
        assert f"url = {DOOR}\n" in content
        # Usable as an ADA tokenfile, including the door
        assert TokenFileAuth(str(path)).token == result.macaroon
        assert _door_from_tokenfile(str(path)) == DOOR

    @pytest.mark.parametrize("old_content", [
        "",
        "[old]\ntype = webdav\nbearer_token = oldtoken\n",
        "oldtokenwithoutspaces\n",
    ])
    def test_overwrites_tokenfile(self, tmp_path, old_content):
        target = tmp_path / "token.conf"
        target.write_text(old_content)
        target.chmod(0o644)
        result = make_result()
        write_tokenfile(result, str(target))
        assert result.macaroon in target.read_text()
        assert stat.S_IMODE(target.stat().st_mode) == 0o600

    @pytest.mark.parametrize("old_content", ["important notes\nsecond line\n", "two words\n"])
    def test_refuses_other_file(self, tmp_path, old_content):
        target = tmp_path / "notes.conf"
        target.write_text(old_content)
        with pytest.raises(AdaPathError, match="doesn't look like a tokenfile"):
            write_tokenfile(make_result(), str(target))
        assert target.read_text() == old_content

    @pytest.mark.parametrize("name, filename, remote", [
        ("share", "share.conf", "share"),
        ("share.conf", "share.conf", "share"),
        ("share.CONF", "share.CONF", "share"),
        ("share.txt", "share.txt.conf", "share.txt"),
        ("my share", "my share.conf", "my_share"),
    ])
    def test_adds_conf(self, tmp_path, name, filename, remote):
        path = write_tokenfile(make_result(), str(tmp_path / name))
        assert path == tmp_path / filename
        assert path.read_text().startswith(f"[{remote}]\n")
        assert sorted(p.name for p in tmp_path.iterdir()) == [filename]

    def test_other_file_without_conf_untouched(self, tmp_path):
        notes = tmp_path / "notes"
        notes.write_text("important notes\nsecond line\n")
        path = write_tokenfile(make_result(), str(notes))
        assert path == tmp_path / "notes.conf"
        assert notes.read_text() == "important notes\nsecond line\n"

    @pytest.mark.parametrize("suffix", ["", "/"])
    def test_refuses_directory(self, tmp_path, suffix):
        # Probably meant as the directory to put it in: suggest a name there.
        with pytest.raises(AdaPathError) as exc:
            write_tokenfile(make_result(), f"{tmp_path}{suffix}")
        assert str(exc.value) == (
            f"'{tmp_path}' is a directory. Give a name for the tokenfile, "
            f"e.g. '{tmp_path}/share'."
        )
        assert list(tmp_path.iterdir()) == []

    def test_refuses_directory_with_conf(self, tmp_path):
        (tmp_path / "share.conf").mkdir()
        with pytest.raises(AdaPathError, match="share.conf' is a directory. Give another name"):
            write_tokenfile(make_result(), str(tmp_path / "share"))

    def test_refuses_missing_directory(self, tmp_path):
        with pytest.raises(AdaPathError, match="does not exist"):
            write_tokenfile(make_result(), str(tmp_path / "nope" / "token.conf"))


class TestLogMacaroon:
    def test_log_without_macaroon(self, tmp_path):
        result = make_result(ip="192.0.2.0/24")
        logfile = tmp_path / "sub" / "macaroons.log"
        log_macaroon(result, str(logfile))
        log_macaroon(result, str(logfile))

        text = logfile.read_text()
        assert result.macaroon not in text
        assert "0123456789abcdef" not in text  # the signature
        lines = text.splitlines()
        assert len(lines) == 2
        entry = json.loads(lines[0])
        assert entry["door"] == DOOR
        assert entry["path"] == PATH
        assert entry["properties"]["iid"] == "xK3dqTbe"
        assert entry["properties"]["ip"] == "192.0.2.0/24"
        assert entry["expires"] == result.expires.isoformat(timespec="seconds")
        assert stat.S_IMODE(logfile.stat().st_mode) == 0o600
        assert stat.S_IMODE(logfile.parent.stat().st_mode) == 0o700

    def test_default_location(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        path = log_macaroon(make_result())
        assert path == tmp_path / ".ada" / "macaroons.log"
        assert path.is_file()


# ---- CLI ----


class TestParseMacaroonOutput:
    @pytest.mark.parametrize("output, expected", [
        (None, ("macaroon", None)),
        (["macaroon"], ("macaroon", None)),
        (["LINK"], ("link", None)),
        (["tokenfile", "my.conf"], ("tokenfile", "my.conf")),
    ])
    def test_valid(self, output, expected):
        assert commands._parse_macaroon_output(output) == expected

    @pytest.mark.parametrize("output", [
        ["tokenfile"], ["tokenfile", "a", "b"], ["link", "x"], ["qr"], ["file", "x"],
    ])
    def test_invalid(self, output):
        with pytest.raises(AdaValidationError):
            commands._parse_macaroon_output(output)


def _cli_args(**overrides):
    args = dict(path=PATH, permissions="DOWNLOAD,LIST", duration="12h", ip=None,
                chroot=False, max_file_size=None, output=None)
    args.update(overrides)
    return SimpleNamespace(**args)


def _run_getmacaroon(args, result, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    client = SimpleNamespace(auth=TokenAuth("oidc-token-placeholder"),
                             get_macaroon=lambda *a, **kw: result)
    with patch("ada.cli.commands.__get_client__") as get_client:
        get_client.return_value.__enter__.return_value = client
        commands.getmacaroon(args)
    return capsys.readouterr()


class TestGetmacaroonCommand:
    def test_default_prints_only_macaroon_on_stdout(self, tmp_path, monkeypatch, capsys):
        result = make_result()
        out = _run_getmacaroon(_cli_args(), result, tmp_path, monkeypatch, capsys)
        assert out.out == result.macaroon + "\n"
        assert "iid: xK3dqTbe" in out.err
        assert "Warning: The macaroon has no IP caveat" in out.err
        assert "macaroons.log" in out.err
        assert result.macaroon not in out.err
        assert (tmp_path / ".ada" / "macaroons.log").is_file()

    def test_link(self, tmp_path, monkeypatch, capsys):
        result = make_result(ip="192.0.2.0/24")
        out = _run_getmacaroon(_cli_args(output=["link"]), result, tmp_path, monkeypatch, capsys)
        assert out.out == result.link + "\n"
        assert "Warning" not in out.err

    def test_tokenfile(self, tmp_path, monkeypatch, capsys):
        result = make_result()
        target = tmp_path / "share.conf"
        out = _run_getmacaroon(_cli_args(output=["tokenfile", str(tmp_path / "share")]),
                               result, tmp_path, monkeypatch, capsys)
        assert result.macaroon not in out.out
        assert f"'{target}'" in out.out  # the name with .conf
        assert result.macaroon in target.read_text()

    def test_tokenfile_target_checked_before_request(self, tmp_path):
        target = tmp_path / "notes.conf"
        target.write_text("important notes\nsecond line\n")
        with patch("ada.cli.commands.__get_client__") as get_client:
            with pytest.raises(AdaPathError):
                commands.getmacaroon(_cli_args(output=["tokenfile", str(target)]))
        get_client.assert_not_called()

    def test_log_failure_is_a_warning(self, tmp_path, monkeypatch, capsys):
        result = make_result()
        with patch("ada.cli.commands.log_macaroon", side_effect=OSError("disk full")):
            out = _run_getmacaroon(_cli_args(), result, tmp_path, monkeypatch, capsys)
        assert out.out == result.macaroon + "\n"
        assert "could not log the macaroon properties: disk full" in out.err


def test_cli_parser_accepts_getmacaroon():
    from ada.cli.app import parse_args
    args = parse_args().parse_args([
        "--netrc", "getmacaroon", PATH, "--permissions", "LIST", "--duration", "1h",
        "--ip", "auto", "--chroot", "--max-file-size", "1G", "--output", "tokenfile", "x.conf",
    ])
    assert args.func is commands.getmacaroon
    assert (args.path, args.permissions, args.duration, args.ip, args.chroot,
            args.max_file_size, args.output) == (
        PATH, "LIST", "1h", "auto", True, "1G", ["tokenfile", "x.conf"])
    assert mod.DEFAULT_PERMISSIONS == "DOWNLOAD,LIST"
