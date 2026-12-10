"""Tests for ada.services.checksum: checksums from one request per path."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from ada.exceptions import AdaNotFoundError
from ada.services.checksum import ChecksumService
from ada.utils import encode_path

PARAMS = {"children": "true", "checksum": "true"}


def _file(name, *checksums):
    """A file entry, as in a listing, with (type, value) checksums."""
    return {
        "fileName": name,
        "fileType": "REGULAR",
        "checksums": [{"type": t, "value": v} for t, v in checksums],
    }


def _dir(name, *children):
    return {"fileName": name, "fileType": "DIR", "children": list(children)}


def _api(tree):
    """A mock API that answers ``GET namespace/<path>`` from ``tree``, a
    dict of path to response, and 404 for other paths."""
    responses = {f"namespace/{encode_path(p)}": r for p, r in tree.items()}

    def get(endpoint, params=None):
        assert params == PARAMS
        if endpoint not in responses:
            raise AdaNotFoundError(f"Not found: {endpoint}")
        return responses[endpoint]

    api = MagicMock()
    api.get.side_effect = get
    return api


def _requested(api):
    return [c.args[0] for c in api.get.call_args_list]


def _result(checksums):
    return [(c.path, c.checksum_type, c.value) for c in checksums]


TREE = {
    "/data/run1": _dir(
        "run1",
        _file("a.dat", ("ADLER32", "aaaa0001")),
        _dir("sub"),
        _file("b.dat", ("ADLER32", "bbbb0002"), ("MD5_TYPE", "b-md5")),
        {"fileName": "link", "fileType": "LINK",
         "checksums": [{"type": "ADLER32", "value": "11111111"}]},
        _file("no-checksum.dat"),
    ),
    "/data/run1/sub": _dir(
        "sub",
        _dir("deeper"),
        _file("c.dat", ("ADLER32", "cccc0003")),
    ),
    "/data/run1/sub/deeper": _dir(
        "deeper", _file("d.dat", ("ADLER32", "dddd0004"))
    ),
    "/data/run1/a.dat": _file("a.dat", ("ADLER32", "aaaa0001")),
}

TOP_FILES = [
    ("/data/run1/a.dat", "ADLER32", "aaaa0001"),
    ("/data/run1/b.dat", "ADLER32", "bbbb0002"),
    ("/data/run1/b.dat", "MD5_TYPE", "b-md5"),
]


class TestChecksumService:
    def test_file_takes_one_request(self):
        api = _api(TREE)
        result = ChecksumService(api).get("/data/run1/a.dat")
        assert _result(result) == [("/data/run1/a.dat", "ADLER32", "aaaa0001")]
        assert _requested(api) == ["namespace/%2Fdata%2Frun1%2Fa.dat"]

    @pytest.mark.parametrize("path", ["/data/run1", "/data/run1/"])
    def test_directory_takes_one_request(self, path):
        """The checksums come from the listing, not from a request per
        file. Subdirectories, links and files without a checksum give
        nothing."""
        api = _api({path: TREE["/data/run1"]})
        result = ChecksumService(api).get(path)
        assert _result(result) == TOP_FILES
        assert api.get.call_count == 1

    def test_recursive_takes_one_request_per_directory(self):
        """Files come before the files in subdirectories, as before."""
        api = _api(TREE)
        result = ChecksumService(api).get("/data/run1", recursive=True)
        assert _result(result) == TOP_FILES + [
            ("/data/run1/sub/c.dat", "ADLER32", "cccc0003"),
            ("/data/run1/sub/deeper/d.dat", "ADLER32", "dddd0004"),
        ]
        assert _requested(api) == [
            "namespace/%2Fdata%2Frun1",
            "namespace/%2Fdata%2Frun1%2Fsub",
            "namespace/%2Fdata%2Frun1%2Fsub%2Fdeeper",
        ]

    def test_root_directory(self):
        api = _api({"/": _dir("", _file("top.dat", ("ADLER32", "0000beef")))})
        result = ChecksumService(api).get("/")
        assert _result(result) == [("/top.dat", "ADLER32", "0000beef")]

    def test_several_paths(self, tmp_path):
        listing = tmp_path / "paths.txt"
        listing.write_text("/data/run1/a.dat\n/data/run1/sub/deeper\n")
        api = _api(TREE)
        result = ChecksumService(api).get(from_file=str(listing))
        assert _result(result) == [
            ("/data/run1/a.dat", "ADLER32", "aaaa0001"),
            ("/data/run1/sub/deeper/d.dat", "ADLER32", "dddd0004"),
        ]
        assert api.get.call_count == 2

    def test_missing_path(self):
        with pytest.raises(AdaNotFoundError):
            ChecksumService(_api(TREE)).get("/data/missing")
