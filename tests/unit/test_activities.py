"""Tests for checking whether a macaroon allows an operation (#121)."""

from __future__ import annotations

import sys
from types import SimpleNamespace

import httpx
import pytest

from ada.auth import NetrcAuth, TokenAuth, TokenFileAuth, TokenOidcAgentAuth
from ada.client import AdaClient
from ada.exceptions import AdaTokenPermissionError
from ada.services.macaroon import ACTIVITIES

DIR = "/data/dir"
FILE = "/data/file"
OTHER = "/data/file2"
NEW = "/data/new"


def _dcache(request):
    """A dCache that allows everything, with DIR (containing one file), FILE and OTHER."""
    if request.method == "PUT":
        return httpx.Response(201)
    path = request.url.path.replace("/api/v1/namespace/", "")
    if request.method != "GET":
        return httpx.Response(200, json={"status": "success"})
    if request.url.host == "door.example.org":
        return httpx.Response(200, content=b"data")
    if path == NEW or path == "/data/new-file":
        return httpx.Response(404)
    if path in ("/data", DIR):
        children = [{"fileName": "child", "fileType": "REGULAR"}]
        return httpx.Response(200, json={"fileType": "DIR", "children": children})
    return httpx.Response(200, json={
        "fileType": "REGULAR", "fileLocality": "ONLINE", "labels": ["l"],
        "extendedAttributes": {"k": "v"}, "checksums": [{"type": "ADLER32", "value": "1"}],
    })


@pytest.fixture
def run(tmp_path, monkeypatch, make_macaroon_token):
    """Run an operation with a macaroon; returns the requests that were sent."""
    conf = tmp_path / "ada.conf"
    conf.write_text("trusted_doors=door.example.org\n")
    conf.chmod(0o600)
    local = tmp_path / "local"
    local.write_bytes(b"data")

    def _run(operation, activity=None, token=None):
        requests = []

        def handler(request):
            requests.append(request)
            return _dcache(request)

        transport = httpx.MockTransport(handler)
        monkeypatch.setattr("ada.webdav._transport_kwargs", lambda ssl: {"transport": transport})
        token = token or make_macaroon_token(before="2099-01-01T00:00:00Z", activity=activity or "")
        with AdaClient(api="https://dcache.example.org:3880/api/v1", token=token,
                       config_paths=[str(conf)]) as client:
            client._api._client = httpx.Client(transport=transport)
            try:
                operation(client, tmp_path)
            finally:
                _run.requests = requests
    return _run


DOOR = "https://door.example.org"
NEEDS = {
    "list": (lambda c, tmp: c.list(DIR), {"LIST"}),
    "longlist": (lambda c, tmp: c.longlist(DIR), {"LIST"}),
    "download": (lambda c, tmp: c.download(DOOR + FILE, str(tmp / "out")), {"DOWNLOAD"}),
    "upload": (lambda c, tmp: c.upload(str(tmp / "local"), f"{DOOR}{NEW}"), {"UPLOAD"}),
    "mkdir": (lambda c, tmp: c.mkdir(NEW), {"UPLOAD", "MANAGE"}),
    "mv": (lambda c, tmp: c.mv(FILE, NEW), {"MANAGE"}),
    "delete": (lambda c, tmp: c.delete(FILE), {"DELETE"}),
    "set_xattr": (lambda c, tmp: c.set_xattr(FILE, {"k": "v"}), {"UPDATE_METADATA"}),
    "remove_xattr": (lambda c, tmp: c.remove_xattr(FILE, key="k"), {"UPDATE_METADATA"}),
    "remove_xattr all": (lambda c, tmp: c.remove_xattr(FILE, all_keys=True), {"UPDATE_METADATA"}),
    "set_label": (lambda c, tmp: c.set_label(FILE, "l"), {"UPDATE_METADATA"}),
    "remove_label": (lambda c, tmp: c.remove_label(FILE, label="l"), {"UPDATE_METADATA"}),
    "remove_label all": (lambda c, tmp: c.remove_label(FILE, all_labels=True), {"UPDATE_METADATA"}),
    # Any activity is enough for these
    "stat": (lambda c, tmp: c.stat(FILE), set(ACTIVITIES)),
    "list file": (lambda c, tmp: c.list(FILE), set(ACTIVITIES)),
    "checksum": (lambda c, tmp: c.checksum(FILE), set(ACTIVITIES)),
    "list_xattr": (lambda c, tmp: c.list_xattr(FILE), set(ACTIVITIES)),
    "list_labels": (lambda c, tmp: c.list_labels(FILE), set(ACTIVITIES)),
    # Nothing to change, so don't ask for more than what's needed to see that
    "mkdir existing": (lambda c, tmp: c.mkdir(DIR), set(ACTIVITIES)),
}


@pytest.mark.parametrize("activity", ACTIVITIES)
@pytest.mark.parametrize("name", NEEDS)
def test_one_activity(run, name, activity):
    operation, needs = NEEDS[name]
    if activity in needs:
        run(operation, activity)
        return
    with pytest.raises(AdaTokenPermissionError) as exc_info:
        run(operation, activity)
    assert f"doesn't allow {' or '.join(sorted(needs, reverse=True))}, which" in str(exc_info.value)
    assert f"It allows: {activity}." in str(exc_info.value)
    # Only metadata of single paths was requested
    assert all(r.method == "GET" and "children" not in r.url.params for r in run.requests)


@pytest.mark.parametrize("name", NEEDS)
def test_other_credentials_are_not_checked(run, name, make_jwt_token):
    run(NEEDS[name][0], activity=None)  # a macaroon without an activity caveat
    if "download" in name:
        return  # the local file exists now
    run(NEEDS[name][0], token=make_jwt_token(scope="storage.read:/"))


@pytest.mark.parametrize("activity, missing", [
    ("DELETE,LIST", None), ("DELETE", "LIST"), ("LIST", "DELETE"),
])
def test_recursive_delete(run, activity, missing):
    def delete(client, tmp):
        client.delete(DIR, recursive=True, force=True)

    if not missing:
        run(delete, activity)
        assert [r.method for r in run.requests].count("DELETE") == 2
        return
    with pytest.raises(AdaTokenPermissionError, match=f"doesn't allow {missing}, "):
        run(delete, activity)
    assert "DELETE" not in [r.method for r in run.requests]


@pytest.mark.parametrize("activity, allowed", [
    ("DOWNLOAD, LIST", None),
    # Repeated caveats: only what's in all of them (#118)
    ("DOWNLOAD,LIST\nactivity:DOWNLOAD", "DOWNLOAD"),
    ("LIST\nactivity:DOWNLOAD", "nothing"),
])
def test_message(make_macaroon_token, activity, allowed):
    auth = TokenAuth(make_macaroon_token(activity=activity))
    if allowed is None:
        auth.check_activity("list directory '/d'", "LIST")
        return
    with pytest.raises(AdaTokenPermissionError) as exc_info:
        auth.check_activity("list directory '/d'", "LIST")
    assert str(exc_info.value) == (
        "Your macaroon doesn't allow LIST, which is needed to list directory '/d'. "
        f"It allows: {allowed}. Use a macaroon with the LIST activity."
    )


@pytest.mark.parametrize("source, command", [
    ("$BEARER_TOKEN", "ada-cli viewtoken"),
    ("token.conf", "ada-cli viewtoken {dir}/token.conf"),
    ("my token.conf", "ada-cli viewtoken '{dir}/my token.conf'"),
    ("oidc-agent", "ada-cli --tokenclient my-account viewtoken"),
    ("direct", None),  # a library user gave the token
])
def test_how_to_view_the_token(
        tmp_path, monkeypatch, make_macaroon_token, make_jwt_token, source, command):
    token = make_macaroon_token(before="2099-01-01T00:00:00Z", activity="LIST")
    if source.endswith(".conf"):
        path = tmp_path / source
        path.write_text(token)
        path.chmod(0o600)
        auth = TokenFileAuth(str(path))
    elif source == "oidc-agent":
        agent = SimpleNamespace(
            get_access_token=lambda client, **kwargs: make_jwt_token(scope="storage.read:/"))
        monkeypatch.setitem(sys.modules, "liboidcagent", agent)
        auth = TokenOidcAgentAuth("my-account")
    else:
        auth = TokenAuth(token, source=source)

    checks = [lambda: auth.validate(command="stage")]
    if source != "oidc-agent":
        checks.append(lambda: auth.check_activity("delete '/f'", "DELETE"))
    for check in checks:
        with pytest.raises(AdaTokenPermissionError) as exc_info:
            check()
        _, _, hint = str(exc_info.value).partition(" To see all properties of your token:\n    ")
        assert hint == (command or "").format(dir=tmp_path)


def test_netrc_is_not_checked(tmp_path):
    netrc = tmp_path / "netrc"
    netrc.write_text("machine dcache.example.org login homer password x\n")
    netrc.chmod(0o600)
    NetrcAuth(str(netrc), "dcache.example.org").check_activity("delete '/f'", "DELETE")
