"""Credentials don't go to an unknown WebDAV door, or unencrypted (#168, #173)."""

import httpx
import pytest

from ada.api import DcacheAPI
from ada.auth import NetrcAuth, ProxyAuth, TokenAuth, TokenFileAuth
from ada.exceptions import AdaAuthError, AdaValidationError
from ada.services.macaroon import MacaroonService
from ada.services.transfer import TransferService
from ada.webdav import check_door, split_door_and_path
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


@pytest.mark.parametrize("config_js, doors, problem", [
    (False, [], "dCache doesn't name 'unknown.example.org'"),
    (False, None, "could not get the list of WebDAV doors"),
    (True, "no list", "could not get the list of WebDAV doors"),
])
def test_refused_if_dcache_names_no_doors(make_api, config_js, doors, problem):
    with pytest.raises(AdaAuthError, match=problem):
        check_door(make_api(API_ENTRY, _DCache(config_js, doors)), UNKNOWN_DOOR)


def _trusted_hosts(api):
    """The lines of the list in the error message."""
    with pytest.raises(AdaAuthError) as exc_info:
        check_door(api, UNKNOWN_DOOR)
    text = str(exc_info.value).split("\nTrusted hosts:\n")[1].split("\nCheck the address")[0]
    lines = text.split("\n")
    assert all(line.startswith("    ") for line in lines)
    return [line.strip() for line in lines]


def test_message_names_trusted_hosts(make_api):
    dcache = _DCache()
    found = ["webdav.example.org (port 443)", "listed.example.org (port 2881)",
             "other.example.org (port 2881)"]
    auth = TokenAuth("secret-token")
    auth.door = "https://token.example.org:2880"
    api = _token_api(dcache, auth, trusted_doors=["mine.example.org", "webdav.example.org"])
    assert _trusted_hosts(api) == [
        API_HOST, "token.example.org (port 2880)", "mine.example.org", *found]
    # Other hosts in the netrc file are nobody else's business
    private = "machine private.example.org login homer password other-secret\n"
    assert _trusted_hosts(make_api(API_ENTRY + private, dcache)) == [API_HOST, *found]


def test_message_groups_ports_by_host():
    # The API host has a door too; the port of the API itself is not shown.
    doors = [{"protocol": "https", "addresses": [host], "port": port} for host, port in [
        ("a.example.org", 2883), ("a.example.org", 443), ("A.example.org", 2880),
        (API_HOST, 2880),
    ]]
    assert _trusted_hosts(_token_api(_DCache(config_js=False, doors=doors))) == [
        f"{API_HOST} (port 2880)", "a.example.org (ports 443, 2880, 2883)"]


@pytest.mark.parametrize("count, end", [
    (9, ["door7.example.org", "door8.example.org"]),
    (10, ["door8.example.org", "and 1 more (--debug shows all)"]),
])
def test_message_limits_trusted_hosts(caplog, count, end):
    doors = [{"protocol": "https", "addresses": [f"door{i}.example.org"]} for i in range(count)]
    with caplog.at_level("DEBUG", logger="ada"):
        lines = _trusted_hosts(_token_api(_DCache(config_js=False, doors=doors)))
    assert lines[-2:] == end
    assert f"door{count - 1}.example.org" in caplog.text


def test_no_credentials_for_api(make_api):
    with pytest.raises(AdaAuthError, match=f"No credentials found for host '{API_HOST}'"):
        check_door(make_api("", _DCache()), UNKNOWN_DOOR)


# ---- Tokens (#173) ----


def _token_api(dcache, auth=None, **kwargs):
    api = DcacheAPI(API, auth or TokenAuth("secret-token"), **kwargs)
    api._client = httpx.Client(transport=httpx.MockTransport(dcache))
    return api


@pytest.mark.parametrize("door, requests", [
    (f"https://{API_HOST.upper()}:2880", 0), (CONFIG_JS_DOOR, 1), (LISTED_DOOR, 2),
])
def test_token_to_known_door(door, requests):
    dcache = _DCache()
    check_door(_token_api(dcache), door)
    assert len(dcache.paths) == requests


def test_token_to_unknown_door():
    with pytest.raises(AdaAuthError) as exc_info:
        check_door(_token_api(_DCache()), UNKNOWN_DOOR)
    message = str(exc_info.value)
    assert "doesn't send it your token" in message
    assert message.endswith("ada.conf:\n    trusted_doors=unknown.example.org")
    assert "secret" not in message


def test_message_keeps_other_trusted_doors():
    with pytest.raises(AdaAuthError, match=r"trusted_doors=a.example.org,unknown.example.org$"):
        check_door(_token_api(_DCache(), trusted_doors=["a.example.org"]), UNKNOWN_DOOR)


def test_door_of_tokenfile(tmp_path, make_jwt_token):
    path = tmp_path / "rclone.conf"
    path.write_text(f"url = {UNKNOWN_DOOR}\nbearer_token = {make_jwt_token()}\n")
    path.chmod(0o600)
    dcache = _DCache()
    api = _token_api(dcache, TokenFileAuth(str(path)))
    check_door(api, UNKNOWN_DOOR)
    assert dcache.paths == []
    with pytest.raises(AdaAuthError, match="doesn't name 'unknown2"):
        check_door(api, "https://unknown2.example.org")


def test_trusted_door(make_api):
    dcache = _DCache()
    netrc_api = make_api(API_ENTRY, dcache)
    netrc_api.trusted_doors = ("unknown.example.org",)
    check_door(netrc_api, UNKNOWN_DOOR)
    check_door(_token_api(dcache, trusted_doors=["unknown.example.org"]), UNKNOWN_DOOR)
    assert dcache.paths == []


class _ProxyAuth(ProxyAuth):
    def __init__(self):
        pass  # no proxy file

    def get_ssl_context(self):
        return None


def test_proxy_is_not_checked():
    dcache = _DCache()
    check_door(_token_api(dcache, _ProxyAuth()), UNKNOWN_DOOR)
    assert dcache.paths == []


# ---- Every operation with a door checks it ----


def _run(operation, api, door, tmp_path):
    url = f"{door}/data/file"
    local = tmp_path / "file"
    macaroons = MacaroonService(api, http_client=api._client)
    if operation == "upload":
        local.write_bytes(b"data")
        TransferService(api).upload(str(local), url)
    elif operation == "download":
        TransferService(api).download(url, str(local))
    elif operation == "getmacaroon":
        macaroons.get_macaroon(url, permissions="DOWNLOAD", duration="1h")
    else:
        macaroons.revoke_macaroon(make_macaroon(), door=door)


OPERATIONS = ["upload", "download", "getmacaroon", "revokemacaroon"]


@pytest.mark.parametrize("token", [False, True])
@pytest.mark.parametrize("operation", OPERATIONS)
def test_operation_is_refused_first(make_api, tmp_path, operation, token):
    dcache = _DCache()
    api = _token_api(dcache) if token else make_api(API_ENTRY, dcache)
    with pytest.raises(AdaAuthError, match="doesn't name 'unknown.example.org'"):
        _run(operation, api, UNKNOWN_DOOR, tmp_path)
    # Only the door lookup, after the check whether the macaroon was revoked.
    extra = ["/api/v1/user"] if operation == "revokemacaroon" else []
    assert dcache.paths == extra + ["/scripts/config.js", "/api/v1/doors"]


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("door", [f"http://{API_HOST}", "http://webdav.example.org"])
def test_door_without_https(tmp_path, operation, door):
    # Also refused if ADA knows the host
    api = _token_api(_DCache(), trusted_doors=[API_HOST, "webdav.example.org"])
    with pytest.raises(AdaValidationError, match="must start with 'https://'"):
        _run(operation, api, door, tmp_path)


@pytest.mark.parametrize("target, expected", [
    ("https://door.example.org:2880/data/file", ("https://door.example.org:2880", "/data/file")),
    ("https://door.example.org", ("https://door.example.org", "/")),
    ("HTTPS://door.example.org/data", ("https://door.example.org", "/data")),
    # The path is not URL-encoded: these characters are part of the name.
    ("https://door.example.org/data/a;b.txt", ("https://door.example.org", "/data/a;b.txt")),
    ("https://door.example.org/data/a#b", ("https://door.example.org", "/data/a#b")),
    ("https://door.example.org/data/a?b", ("https://door.example.org", "/data/a?b")),
    ("https://door.example.org/data/a%23b", ("https://door.example.org", "/data/a%23b")),
    ("/data/file", (None, "/data/file")),
])
def test_split_door_and_path(target, expected):
    assert split_door_and_path(target) == expected


@pytest.mark.parametrize("target", [
    "https://", "https:///data/file", "https://door.example.org?x/data", "https://door.example.org#x/data",
])
def test_split_door_without_valid_host(target):
    with pytest.raises(AdaValidationError, match="no valid host name"):
        split_door_and_path(target)
