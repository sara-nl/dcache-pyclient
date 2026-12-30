"""Tests for explaining that a path is outside the path of the macaroon (#99)."""

from __future__ import annotations

from urllib.parse import unquote

import httpx
import pytest

from ada.auth import NetrcAuth, TokenAuth, TokenFileAuth, is_outside
from ada.client import AdaClient
from ada.exceptions import AdaForbiddenError

ALLOWED = "/data/a"


@pytest.mark.parametrize("path, outside", [
    # Each was checked with dCache: see tests/integration/test_paths.py
    ("/data/a", False),
    ("/data/a/", False),
    ("/data/a/sub/file", False),
    ("/data", False),
    ("/", False),
    ("//data//a//file", False),
    ("data/a/file", False),
    ("/data/./a", False),
    ("/data/b/../a/file", False),
    ("/../data/a", False),
    ("/data/ab", True),
    ("/data/A", True),
    ("/data/b", True),
    ("/dat", True),
    ("/data/a/../b", True),
])
def test_is_outside(path, outside):
    assert is_outside(path, ALLOWED) is outside


@pytest.mark.parametrize("path", ["/", "/data", "/data/b"])
def test_nothing_is_outside_the_root(path):
    assert not is_outside(path, "/")


@pytest.mark.parametrize("caveats, expected", [
    (["path:/data/a"], "/data/a"),
    (["path:/data/a/"], "/data/a"),
    (["path:/data/é ü"], "/data/é ü"),
    # Each path is relative to the one before it (#118)
    (["path:/data", "path:/a"], "/data/a"),
    (["path:/data/a", "path:/data/a"], "/data/a/data/a"),
    # With a root caveat, paths mean something else
    (["root:/data/a"], None),
    (["root:/data", "path:/a"], None),
    (["path:/data/a", "root:/data"], None),
    ([], None),
])
def test_macaroon_path(make_macaroon_token, caveats, expected):
    token = make_macaroon_token(activity="\n".join(["LIST", *caveats]))
    assert TokenAuth(token).macaroon_path() == expected


def test_other_credentials_have_no_path(tmp_path, make_jwt_token):
    netrc = tmp_path / "netrc"
    netrc.write_text("machine dcache.example.org login homer password x\n")
    netrc.chmod(0o600)
    for auth in (TokenAuth(make_jwt_token(scope="storage.read:/data/a")),
                 NetrcAuth(str(netrc), "dcache.example.org")):
        assert auth.macaroon_path() is None
        assert auth.path_hint("/other") == ""


def test_hint_tells_how_to_view_the_token(tmp_path, make_macaroon_token):
    path = tmp_path / "token.conf"
    path.write_text(make_macaroon_token(before="2099-01-01T00:00:00Z",
                                        activity="LIST\npath:/data/a"))
    path.chmod(0o600)
    auth = TokenFileAuth(str(path))
    assert auth.path_hint("/data/b") == (
        "Your macaroon is for '/data/a'. Check the path, or use a macaroon that "
        f"includes it. To see all properties of your token:\n    ada-cli viewtoken {path}"
    )
    assert auth.path_hint("/data/a/file") == ""


class _DCache:
    """A dCache where the macaroon gives access to ALLOWED, also through a symlink."""

    def __init__(self):
        self.requests = []

    def __call__(self, request):
        path = unquote(request.url.raw_path.decode()).split("?")[0]
        path = path.replace("/api/v1/", "").replace("namespace/", "")
        self.requests.append((request.method, path))
        if path == "bulk-requests":
            return httpx.Response(201, headers={"request-url": "https://x/bulk-requests/1"})
        if path.startswith("/link") or not is_outside(path, ALLOWED):
            if path.endswith("missing"):
                return httpx.Response(404, json={"title": "Not Found"})
            return httpx.Response(200, json={"fileType": "REGULAR"})
        return httpx.Response(403, json={"title": "Forbidden"})


@pytest.fixture
def dcache():
    return _DCache()


@pytest.fixture
def client(tmp_path, dcache, make_macaroon_token):
    conf = tmp_path / "empty.conf"
    conf.touch(0o600)
    token = make_macaroon_token(before="2099-01-01T00:00:00Z",
                                activity=f"LIST,STAGE,MANAGE,UPDATE_METADATA\npath:{ALLOWED}")
    with AdaClient(api="https://dcache.example.org:3880/api/v1", token=token,
                   config_paths=[str(conf)]) as client:
        client._api._client = httpx.Client(transport=httpx.MockTransport(dcache))
        yield client


HINT = "Permission denied: /data/b. Your macaroon is for '/data/a'."


@pytest.mark.parametrize("operation", [
    lambda c: c.stat("/data/b"),
    lambda c: c.list("/data/b"),
    lambda c: c.mv("/data/a/file", "/data/b"),
    lambda c: c.set_label("/data/a/../b", "label"),
])
def test_refused_path_is_explained(client, operation):
    with pytest.raises(AdaForbiddenError) as exc_info:
        operation(client)
    assert "Your macaroon is for '/data/a'." in str(exc_info.value)


def test_refused_for_another_reason(client):
    # E.g. a file that the user has no permission for
    client._api._client = httpx.Client(transport=httpx.MockTransport(
        lambda request: httpx.Response(403, json={"title": "Forbidden"})))
    with pytest.raises(AdaForbiddenError) as exc_info:
        client.stat("/data/a/secret")
    assert str(exc_info.value) == "Permission denied: /data/a/secret"


OPERATIONS = {
    "stage": lambda c, paths: c.stage(paths),
    "stage recursive": lambda c, paths: c.stage(paths, recursive=True),
    "unstage": lambda c, paths: c.unstage(paths),
    "unstage recursive": lambda c, paths: c.unstage(paths, recursive=True),
    "longlist": lambda c, paths: c.longlist(paths),
    "checksum": lambda c, paths: c.checksum(paths),
}


@pytest.mark.parametrize("name", OPERATIONS)
def test_all_paths_are_checked_first(client, dcache, name):
    # dCache accepts a bulk request with a path that is not allowed
    with pytest.raises(AdaForbiddenError) as exc_info:
        OPERATIONS[name](client, ["/data/a/file", "/data/b"])
    assert str(exc_info.value).startswith(HINT)
    assert dcache.requests == [("GET", "/data/b")]


@pytest.mark.parametrize("name", ["stage recursive", "unstage recursive"])
def test_allowed_paths_need_no_extra_requests(client, dcache, name):
    OPERATIONS[name](client, ["/data/a/file", "/data/a"])
    assert dcache.requests == [("POST", "bulk-requests")]


@pytest.mark.parametrize("path", ["/link/file", "/link/missing"])
def test_symlink_is_not_refused(client, dcache, path):
    # dCache resolves symlinks, so a path that looks different may be allowed
    OPERATIONS["stage recursive"](client, [path])
    assert dcache.requests == [("GET", path), ("POST", "bulk-requests")]
