"""Which netrc entry is used for which host (#109)."""

import base64
import logging

import httpx
import pytest

from ada.api import DcacheAPI
from ada.auth import NetrcAuth
from ada.exceptions import AdaAuthenticationError, AdaAuthError
from ada.services.macaroon import MacaroonService
from ada.webdav import WebdavClient

API_HOST = "api.example.org"
API = f"https://{API_HOST}:3880/api/v1"
DOOR_HOST = "door.example.org"
DOOR = f"https://{DOOR_HOST}:2880"

API_ENTRY = f"machine {API_HOST} login api-user password api-secret\n"
DOOR_ENTRY = f"machine {DOOR_HOST} login door-user password door-secret\n"
OTHER_ENTRY = "machine other.example.org login other password other-secret\n"
DEFAULT_ENTRY = "default login default-user password default-secret\n"


@pytest.fixture
def make_auth(tmp_path):
    def make(text):
        path = tmp_path / "netrc"
        path.write_text(text)
        path.chmod(0o600)
        return NetrcAuth(str(path), hostname=API_HOST)
    return make


def _user(request):
    """The username in the request, or None without credentials."""
    header = request.headers.get("Authorization")
    if header is None:
        return None
    return base64.b64decode(header[len("Basic "):]).decode().split(":")[0]


def _sent_user(auth, url=None):
    flow = auth.get_httpx_auth(url).auth_flow(httpx.Request("GET", url or API))
    return _user(next(flow))


@pytest.mark.parametrize("text, api_user, door_user", [
    (API_ENTRY + DOOR_ENTRY + DEFAULT_ENTRY, "api-user", "door-user"),
    (DOOR_ENTRY + API_ENTRY, "api-user", "door-user"),
    (API_ENTRY, "api-user", "api-user"),
    (DEFAULT_ENTRY + API_ENTRY, "api-user", "api-user"),  # the API entry goes first
    (OTHER_ENTRY + DEFAULT_ENTRY, "default-user", "default-user"),
    (DOOR_ENTRY + DEFAULT_ENTRY, "default-user", "door-user"),
    (API_ENTRY + DOOR_ENTRY.replace("door.example", "Door.Example"), "api-user", "door-user"),
])
def test_entry_for_each_host(make_auth, text, api_user, door_user):
    auth = make_auth(text)
    assert _sent_user(auth) == api_user
    assert _sent_user(auth, f"{API}/user") == api_user
    assert _sent_user(auth, DOOR) == door_user


@pytest.mark.parametrize("text", ["", OTHER_ENTRY, DOOR_ENTRY])
def test_no_entry_for_api(make_auth, text):
    # The password for the door is not sent to the API.
    with pytest.raises(AdaAuthError) as exc_info:
        make_auth(text).get_httpx_auth()
    message = str(exc_info.value)
    assert message.startswith(f"No credentials found for host '{API_HOST}'")
    assert f"machine {API_HOST} login <username> password <password>" in message
    assert "secret" not in message


@pytest.mark.parametrize("entry, which", [
    (f"machine {DOOR_HOST} login door-user\n", f"entry for '{DOOR_HOST}'"),
    (f"machine {DOOR_HOST} password door-secret\n", f"entry for '{DOOR_HOST}'"),
])
def test_incomplete_entry_is_not_skipped(make_auth, entry, which):
    with pytest.raises(AdaAuthError, match=f"The {which} .* has no login or no password") as exc_info:
        make_auth(API_ENTRY + entry).get_httpx_auth(DOOR)
    assert "secret" not in str(exc_info.value)


def test_unknown_api_host(make_auth):
    auth = make_auth(DEFAULT_ENTRY)
    auth.hostname = ""
    with pytest.raises(AdaAuthError, match="without knowing the API hostname"):
        auth.get_httpx_auth()


@pytest.mark.parametrize("text, used", [
    (API_ENTRY + DOOR_ENTRY, None),
    (API_ENTRY, f"the entry for {API_HOST}"),
    (DEFAULT_ENTRY, "the default entry"),
])
def test_rejection_hint(make_auth, text, used):
    hint = make_auth(text).rejection_hint(DOOR)
    if used is None:
        assert hint == f"Check the username and password for {DOOR_HOST} in the netrc file."
    else:
        assert hint.startswith(f"The netrc file has no entry for {DOOR_HOST}, so ADA used {used}.")


def test_debug_output(make_auth, caplog):
    auth = make_auth(API_ENTRY)
    with caplog.at_level(logging.DEBUG, logger="ada"):
        for url in (None, API, DOOR, DOOR):
            auth.get_httpx_auth(url)
    assert caplog.messages == [  # once for each host
        f"Credentials for {API_HOST}: using the netrc entry for {API_HOST}",
        f"Credentials for {DOOR_HOST}: using the netrc entry for {API_HOST}",
    ]


# ---- The requests themselves ----


class _Server:
    """Answers each request, and keeps which user it was sent as."""

    def __init__(self, status=200):
        self.status = status
        self.users = []

    def __call__(self, request):
        self.users.append((request.url.host, _user(request)))
        if request.url.host == "pool.example.org":
            return httpx.Response(401, extensions={"reason_phrase": b"Unauthorized"})
        if self.status == 307:
            return httpx.Response(307, headers={"Location": "https://pool.example.org/file"})
        return httpx.Response(self.status, json={}, extensions={"reason_phrase": b"Unauthorized"})

    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self))


def _request(kind, auth, server, tmp_path):
    api = DcacheAPI(API, auth)
    api._client = server.client()
    if kind == "api":
        api.get("user")
    elif kind == "macaroon":
        service = MacaroonService(api, http_client=server.client())
        service._macaroon_from_response(
            service._post(f"{DOOR}/", {}, auth), DOOR, "/data", auth, 60)
    else:
        client = WebdavClient(DOOR, auth)
        client._client = server.client()
        local = tmp_path / "file"
        if kind == "upload":
            local.write_bytes(b"data")
            client.upload(str(local), "/data/file")
        else:
            client.download("/data/file", str(local))


@pytest.mark.parametrize("kind, host, user", [
    ("api", API_HOST, "api-user"),
    ("upload", DOOR_HOST, "door-user"),
    ("download", DOOR_HOST, "door-user"),
    ("macaroon", DOOR_HOST, "door-user"),
])
def test_rejected_request_names_host(make_auth, tmp_path, kind, host, user):
    server = _Server(401)
    with pytest.raises(AdaAuthenticationError, match=f"username and password for {host} in"):
        _request(kind, make_auth(API_ENTRY + DOOR_ENTRY), server, tmp_path)
    assert server.users == [(host, user)]


@pytest.mark.parametrize("kind", ["upload", "download"])
def test_pool_gets_no_credentials(make_auth, tmp_path, kind):
    # The hint is about the door: that is where the credentials went.
    server = _Server(307)
    pool = OTHER_ENTRY.replace("other.", "pool.")
    with pytest.raises(AdaAuthenticationError, match=f"password for {DOOR_HOST} in"):
        _request(kind, make_auth(API_ENTRY + DOOR_ENTRY + pool), server, tmp_path)
    assert server.users == [(DOOR_HOST, "door-user"), ("pool.example.org", None)]
