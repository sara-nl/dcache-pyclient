"""Tests for refusing to delete or move symlinks (#164)."""

from __future__ import annotations

import posixpath
from urllib.parse import unquote

import httpx
import pytest

from ada.client import AdaClient
from ada.exceptions import AdaNotFoundError, AdaPathError


class _DCache:
    """A dCache that follows symlinks for everything but listed children."""

    def __init__(self):
        self.links = {"/d/link": "/d/dir", "/d/filelink": "/d/file"}
        self.dirs = {"/", "/d", "/d/dir", "/d/dir/sub", "/d/other"}
        self.files = {"/d/file", "/d/dir/f1", "/d/dir/sub/f2", "/d/other/f3"}
        self.unlistable = set()
        self.listed = []

    def _type(self, path):
        return "LINK" if path in self.links else "DIR" if path in self.dirs else "REGULAR"

    def _resolve(self, path):
        resolved = "/"
        for part in posixpath.normpath("/" + path.strip("/")).split("/"):
            resolved = posixpath.join(resolved, part)
            resolved = self.links.get(resolved, resolved)
        return resolved

    def _children(self, path):
        everything = (self.dirs | self.files | set(self.links)) - {"/"}
        return sorted(p for p in everything if posixpath.dirname(p) == path)

    def __call__(self, request):
        path = unquote(request.url.raw_path.decode()).split("?")[0]
        path = self._resolve(path.replace("/api/v1/namespace/", ""))
        if path not in self.dirs | self.files:
            return httpx.Response(404, json={"title": "Not Found"})
        if request.method == "DELETE":
            if self._children(path):
                return httpx.Response(400, json={"detail": "Directory is not empty"})
            self.dirs.discard(path)
            self.files.discard(path)
            return httpx.Response(200, json={"status": "success"})
        if request.method == "POST":
            return httpx.Response(200, json={"status": "success"})
        answer = {"fileType": self._type(path)}
        if "children" in request.url.params:
            self.listed.append(path)
            if path in self.unlistable:
                return httpx.Response(403, json={"title": "Forbidden"})
            answer["children"] = [
                {"fileName": posixpath.basename(p), "fileType": self._type(p)}
                for p in self._children(path)
            ]
        return httpx.Response(200, json=answer)


@pytest.fixture
def dcache():
    return _DCache()


@pytest.fixture
def client(tmp_path, dcache, make_macaroon_token):
    conf = tmp_path / "empty.conf"
    conf.touch(0o600)
    with AdaClient(api="https://dcache.example.org:3880/api/v1",
                   token=make_macaroon_token(before="2099-01-01T00:00:00Z"),
                   config_paths=[str(conf)]) as client:
        client._api._client = httpx.Client(transport=httpx.MockTransport(dcache))
        yield client


def _changes(dcache, operation):
    """What an operation deleted; also when it fails."""
    before = dcache.dirs | dcache.files
    try:
        operation()
    finally:
        dcache.deleted = before - (dcache.dirs | dcache.files)


@pytest.mark.parametrize("path", [
    "/d/link", "/d/link/", "//d//link", "d/link", "/d/other/../link", "/d/filelink",
])
@pytest.mark.parametrize("action", ["delete", "move"])
def test_symlink_is_refused(client, dcache, path, action):
    def operation():
        if action == "delete":
            client.delete(path, recursive=True, force=True)
        else:
            client.mv(path, "/d/new")

    with pytest.raises(AdaPathError) as exc_info:
        _changes(dcache, operation)
    assert dcache.deleted == set()
    message = str(exc_info.value)
    assert message.startswith(f"'{path}' is a symlink. dCache would {action} the file")
    assert "NFS" in message


def test_directory_reached_through_symlink_is_deleted(client, dcache):
    # Like "rm -r link/sub" on Linux
    _changes(dcache, lambda: client.delete("/d/link/sub", recursive=True, force=True))
    assert dcache.deleted == {"/d/dir/sub", "/d/dir/sub/f2"}


def test_symlink_inside_directory(client, dcache):
    dcache.links = {"/d/dir/sub/inner": "/d/other", "/d/dir/dangling": "/nowhere"}
    with pytest.raises(AdaPathError) as exc_info:
        _changes(dcache, lambda: client.delete("/d/dir", recursive=True, force=True))
    assert dcache.deleted == set()  # not half of the directory
    message = str(exc_info.value)
    assert message.startswith("'/d/dir' contains symlinks.")
    assert message.endswith(":\n    /d/dir/dangling\n    /d/dir/sub/inner")


def test_many_symlinks_inside_directory(client, dcache):
    dcache.links = {f"/d/dir/link{i:02}": "/d/file" for i in range(12)}
    with pytest.raises(AdaPathError) as exc_info:
        client.delete("/d/dir", recursive=True, force=True)
    message = str(exc_info.value)
    assert "link09" in message and "link10" not in message
    assert message.endswith("\n    ... and 2 more")


def test_delete_directory(client, dcache):
    _changes(dcache, lambda: client.delete("/d/dir", recursive=True, force=True))
    assert dcache.deleted == {"/d/dir", "/d/dir/f1", "/d/dir/sub", "/d/dir/sub/f2"}
    # One listing for the parent, and only one for each directory
    assert dcache.listed == ["/d", "/d/dir", "/d/dir/sub"]


@pytest.mark.parametrize("answers, deleted", [
    (["y"], {"/d/dir", "/d/dir/f1", "/d/dir/sub", "/d/dir/sub/f2"}),
    (["n"], {"/d/dir/f1"}),
])
def test_confirmation(client, dcache, monkeypatch, answers, deleted):
    asked = []
    monkeypatch.setattr("builtins.input", lambda text: asked.append(text) or answers.pop(0))
    try:
        _changes(dcache, lambda: client.delete("/d/dir", recursive=True))
    except SystemExit as exc:
        assert "aborted" in str(exc)
    assert dcache.deleted == deleted
    assert asked == ["Delete all items in '/d/dir'? (y/n): "]


@pytest.mark.parametrize("path", ["/d/file", "/d/dir"])
def test_parent_cannot_be_listed(client, dcache, path):
    # Some projects don't allow listing, so don't refuse then
    dcache.unlistable = {"/d"}
    _changes(dcache, lambda: client.delete(path, recursive=True, force=True))
    assert path in dcache.deleted
    assert client.mv("/d/other", "/d/new") == "moved"


def test_check_can_be_skipped(client, dcache):
    _changes(dcache, lambda: client.delete("/d/file", check_symlink=False))
    assert dcache.deleted == {"/d/file"}
    client.mv("/d/other", "/d/new", check_symlink=False)
    assert dcache.listed == []


def test_symlinks_inside_are_always_checked(client, dcache):
    dcache.links = {"/d/dir/inner": "/d/other"}
    with pytest.raises(AdaPathError, match="contains symlinks"):
        _changes(dcache, lambda: client.delete(
            "/d/dir", recursive=True, force=True, check_symlink=False))
    assert dcache.deleted == set()


def test_missing_source(client):
    with pytest.raises(AdaNotFoundError, match="/d/missing"):
        client.mv("/d/missing", "/d/new")
