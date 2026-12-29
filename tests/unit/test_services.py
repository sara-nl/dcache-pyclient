"""Tests for ada.services.namespace module."""

from __future__ import annotations

from urllib.parse import unquote

import httpx
import pytest

from ada.exceptions import (
    AdaAuthenticationError,
    AdaForbiddenError,
    AdaNotFoundError,
    AdaPathError,
    AdaValidationError,
)
from ada.models import FileType
from ada.services.namespace import NamespaceService


class TestList:
    def test_list_directory(self, mock_api, sample_dir_response):
        mock_api.get.return_value = sample_dir_response
        svc = NamespaceService(mock_api)
        result = svc.list("/test/dir")
        assert "file1.txt" in result
        assert "file2.dat" in result
        assert "subdir/" in result  # Dirs get trailing /

    def test_list_file(self, mock_api):
        mock_api.get.return_value = {"fileType": "REGULAR", "fileName": "test.txt"}
        svc = NamespaceService(mock_api)
        result = svc.list("/data/test.txt")
        assert result == ["test.txt"]


class TestStat:
    def test_stat_returns_raw_api_response(self, mock_api, sample_file_response):
        mock_api.get.return_value = sample_file_response
        svc = NamespaceService(mock_api)
        result = svc.stat("/data/testfile.dat")
        assert result == sample_file_response

    def test_stat_requests_expected_query_params(self, mock_api, sample_file_response):
        mock_api.get.return_value = sample_file_response
        svc = NamespaceService(mock_api)
        svc.stat("/data/testfile.dat")
        mock_api.get.assert_called_once_with(
            "namespace/%2Fdata%2Ftestfile.dat",
            params={
                "locality": "true",
                "locations": "true",
                "qos": "true",
                "xattr": "true",
                "labels": "true",
                "checksum": "true",
                "optional": "true",
            },
        )


class TestMkdir:
    def test_mkdir_simple(self, mock_api):
        # Parent exists, target doesn't
        mock_api.get.side_effect = [
            AdaNotFoundError("not found"),  # target doesn't exist
            {"fileType": "DIR"},  # parent exists
        ]
        mock_api.post.return_value = {"status": "success"}
        svc = NamespaceService(mock_api)
        result = svc.mkdir("/data/newdir")
        assert result == "created"

    def test_mkdir_already_exists(self, mock_api):
        mock_api.get.return_value = {"fileType": "DIR"}
        svc = NamespaceService(mock_api)
        result = svc.mkdir("/data/existing")
        assert result == "already exists"

    def test_mkdir_recursive_limit(self, mock_api):
        svc = NamespaceService(mock_api)
        with pytest.raises(AdaValidationError, match="Maximum number"):
            svc.mkdir("/a/b/c", recursive=True, _depth=11)

    def test_mkdir_missing_parent(self, mock_api):
        mock_api.get.side_effect = AdaNotFoundError("not found")
        svc = NamespaceService(mock_api)
        with pytest.raises(AdaPathError, match="'/data/missing' does not exist"):
            svc.mkdir("/data/missing/newdir")
        mock_api.post.assert_not_called()

    def test_mkdir_recursive_creates_missing_parents(self, mock_api):
        existing = {"/", "/data"}

        def get(endpoint):
            if unquote(endpoint[len("namespace/"):]) not in existing:
                raise AdaNotFoundError("not found")
            return {"fileType": "DIR"}

        mock_api.get.side_effect = get
        mock_api.post.side_effect = lambda endpoint, json: existing.add(
            f"{unquote(endpoint[len('namespace/'):])}/{json['name']}")
        svc = NamespaceService(mock_api)
        assert svc.mkdir("/data/a/b", recursive=True) == "created"
        assert existing == {"/", "/data", "/data/a", "/data/a/b"}

    @pytest.mark.parametrize("recursive", [False, True])
    @pytest.mark.parametrize("before", [
        [],  # the check of the directory itself fails
        [AdaNotFoundError("not found")],  # the check of its parent fails
    ])
    @pytest.mark.parametrize("error", [
        AdaAuthenticationError("dCache rejected the credentials"),
        AdaForbiddenError("no access"),
        httpx.ConnectError("Connection refused"),
    ])
    def test_mkdir_passes_on_other_errors(self, mock_api, error, before, recursive):
        # Issue #136: don't report these as a missing parent directory.
        mock_api.get.side_effect = [*before, error]
        svc = NamespaceService(mock_api)
        with pytest.raises(type(error)) as exc_info:
            svc.mkdir("/data/dir/newdir", recursive=recursive)
        assert exc_info.value is error
        mock_api.post.assert_not_called()


class TestMv:
    def test_mv_success(self, mock_api):
        mock_api.get.side_effect = AdaNotFoundError("not found")  # dest doesn't exist
        mock_api.post.return_value = {"status": "success"}
        svc = NamespaceService(mock_api)
        result = svc.mv("/data/old", "/data/new")
        assert result == "moved"

    def test_mv_dest_exists(self, mock_api):
        mock_api.get.return_value = {"fileType": "REGULAR"}  # dest exists
        svc = NamespaceService(mock_api)
        with pytest.raises(AdaPathError, match="already exists"):
            svc.mv("/data/old", "/data/new")


class TestDelete:
    def test_delete_file(self, mock_api):
        mock_api.get.return_value = {"fileType": "REGULAR"}
        svc = NamespaceService(mock_api)
        svc.delete("/data/file.txt")
        mock_api.delete.assert_called_once()

    def test_delete_dir_without_recursive(self, mock_api):
        mock_api.get.side_effect = [
            {"fileType": "DIR"},  # get_file_type
            {"fileType": "DIR", "children": [{"fileName": "child"}]},  # _get_children
        ]
        svc = NamespaceService(mock_api)
        with pytest.raises(AdaPathError, match="'/data/mydir' is a directory, use --recursive to delete it."):
            svc.delete("/data/mydir")


class TestGetFileType:
    def test_regular_file(self, mock_api):
        mock_api.get.return_value = {"fileType": "REGULAR"}
        svc = NamespaceService(mock_api)
        assert svc.get_file_type("/data/file.txt") == FileType.REGULAR

    def test_directory(self, mock_api):
        mock_api.get.return_value = {"fileType": "DIR"}
        svc = NamespaceService(mock_api)
        assert svc.get_file_type("/data/mydir") == FileType.DIR
