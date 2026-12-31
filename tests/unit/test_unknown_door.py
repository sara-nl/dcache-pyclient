"""The password for the API doesn't go to an unknown WebDAV door (#168)."""

import httpx
import pytest

from ada.api import DcacheAPI
from ada.auth import NetrcAuth, TokenAuth
from ada.exceptions import AdaAuthError
from ada.services.macaroon import MacaroonService
from ada.services.transfer import TransferService
from ada.webdav import check_door
from tests.unit.test_macaroon import make_macaroon

API_HOST = "api.example.org"
API = f"https://{API_HOST}:3880/api/v1"
API_ENTRY = f"machine {API_HOST} login homer password api-secret\n"
DEFAULT_ENTRY = "default login homer password default-secret\n"

CONFIG_JS_DOOR = "https://webdav.example.org"
#: Not a door that ADA would choose: it only gives access to some paths.
LISTED_DOOR = "https://listed.example.org:2881"
UNKNOWN_DOOR = "https://unknown.example.org:2880"
DOORS = [
    {"protocol": "https", "addresses": ["other.example.org", "Listed.example.org"],
     "port": 2881, "root": "/", "readPaths": ["/data"], "writePaths": []},
    {"protocol": "gsiftp", "addresses": ["gridftp.example.org"], "port": 2811, "root": "/"},
]


class _DCache:
    """The REST API. Fails on a request to another host."""

    def __init__(self, config_js=True, doors=DOORS):
        self.config_js = config_js
        self.doors = doors
        self.paths = []

    def __call__(self, request):
        assert request.url.host == API_HOST, "sent a request to a door"
        path = request.url.path
        self.paths.append(path)
        if path == "/scripts/config.js" and self.config_js:
            return httpx.Response(200, json={"dcache-view.endpoints.webdav": CONFIG_JS_DOOR})
        if path == "/api/v1/doors" and self.doors is not None:
            return httpx.Response(200, json=self.doors)
        return httpx.Response(500)


@pytest.fixture
def make_api(tmp_path):
    def make(text, dcache):
        path = tmp_path / "netrc"
        path.write_text(text)
        path.chmod(0o600)
        api = DcacheAPI(API, NetrcAuth(str(path), hostname=API_HOST))
        api._client = httpx.Client(transport=httpx.MockTransport(dcache))
        return api
    return make


@pytest.mark.parametrize("door, requests", [
    (f"https://{API_HOST}:2880", 0),
    (f"https://{API_HOST.upper()}", 0),
    (CONFIG_JS_DOOR, 1),
    (CONFIG_JS_DOOR + ":2880", 1),  # netrc is about hosts, not ports
    (LISTED_DOOR, 2),
])
@pytest.mark.parametrize("text", [API_ENTRY, DEFAULT_ENTRY])
def test_known_door(make_api, text, door, requests):
    dcache = _DCache()
    check_door(make_api(text, dcache), door)
    assert len(dcache.paths) == requests


@pytest.mark.parametrize("door", [
    UNKNOWN_DOOR,
    "https://gridftp.example.org",  # not a WebDAV door
    "https://webdav.example.org.evil.example",
    "https://webdav.example.org@evil.example",
])
@pytest.mark.parametrize("text", [API_ENTRY, DEFAULT_ENTRY, API_ENTRY + DEFAULT_ENTRY])
def test_unknown_door(make_api, text, door):
    with pytest.raises(AdaAuthError) as exc_info:
        check_door(make_api(text, _DCache()), door)
    message = str(exc_info.value)
    assert message.startswith("dCache doesn't name '")
    assert f"password for '{API_HOST}'" in message
    assert "secret" not in message


def test_message_shows_line_to_add(make_api):
    with pytest.raises(AdaAuthError) as exc_info:
        check_door(make_api(API_ENTRY, _DCache()), UNKNOWN_DOOR)
    assert str(exc_info.value).endswith(
        "\n    machine unknown.example.org login <username> password <password>")


def test_own_entry_allows_door(make_api):
    dcache = _DCache()
    entry = "machine unknown.example.org login homer password door-secret\n"
    check_door(make_api(API_ENTRY + entry, dcache), UNKNOWN_DOOR)
    assert dcache.paths == []


@pytest.mark.parametrize("config_js, doors", [(False, None), (False, []), (True, "no list")])
def test_refused_if_dcache_names_no_doors(make_api, config_js, doors):
    with pytest.raises(AdaAuthError, match="doesn't name"):
        check_door(make_api(API_ENTRY, _DCache(config_js, doors)), UNKNOWN_DOOR)


def test_no_credentials_for_api(make_api):
    with pytest.raises(AdaAuthError, match=f"No credentials found for host '{API_HOST}'"):
        check_door(make_api("", _DCache()), UNKNOWN_DOOR)


def test_other_authentication_is_not_checked():
    dcache = _DCache()
    api = DcacheAPI(API, TokenAuth("token"))
    api._client = httpx.Client(transport=httpx.MockTransport(dcache))
    check_door(api, UNKNOWN_DOOR)
    assert dcache.paths == []


# ---- Every operation with a door checks it ----


@pytest.mark.parametrize("operation", ["upload", "download", "getmacaroon", "revokemacaroon"])
def test_operation_is_refused_first(make_api, tmp_path, operation):
    dcache = _DCache()
    api = make_api(API_ENTRY, dcache)
    url = f"{UNKNOWN_DOOR}/data/file"
    local = tmp_path / "file"
    macaroons = MacaroonService(api, http_client=api._client)
    with pytest.raises(AdaAuthError, match="doesn't name 'unknown.example.org'"):
        if operation == "upload":
            local.write_bytes(b"data")
            TransferService(api).upload(str(local), url)
        elif operation == "download":
            TransferService(api).download(url, str(local))
        elif operation == "getmacaroon":
            macaroons.get_macaroon(url, permissions="DOWNLOAD", duration="1h")
        else:
            macaroons.revoke_macaroon(make_macaroon(), door=UNKNOWN_DOOR)
    # Only the door lookup, after the check whether the macaroon was revoked.
    extra = ["/api/v1/user"] if operation == "revokemacaroon" else []
    assert dcache.paths == extra + ["/scripts/config.js", "/api/v1/doors"]
