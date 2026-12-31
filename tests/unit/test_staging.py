"""Errors for bulk requests that dCache refuses (#169)."""

import httpx
import pytest

from ada.exceptions import AdaAPIError, AdaForbiddenError
from ada.services.staging import StagingService

TOO_LARGE = '{"detail":"Request Entity Too Large","title":"Request Entity Too Large","status":"413"}'
EXPANSION = "bulk.allowed-directory-expansion"


class _API:
    """Refuses every bulk request."""

    def __init__(self, status, text):
        self.response = httpx.Response(status, text=text)

    def check_paths(self, paths):
        pass

    def post_raw(self, endpoint, json):
        self.body = json
        return self.response


class _Namespace:
    def is_dir(self, path):
        return path.startswith("/dir")


def _error(action, paths, status=413, text=TOO_LARGE, recursive=False):
    service = StagingService(_API(status, text), _Namespace())
    with pytest.raises(AdaAPIError) as exc_info:
        getattr(service, action)(paths, recursive=recursive)
    error = exc_info.value
    assert error.status_code == status
    assert error.response_body == text
    return error


def _files(count):
    return [f"/file{i}" for i in range(count)]


def _dirs(count):
    return [f"/dir{i}" for i in range(count)]


@pytest.mark.parametrize("action", ["stage", "unstage"])
@pytest.mark.parametrize("status", [403, 413, 422])  # 403: dCache 9.2
@pytest.mark.parametrize("paths, recursive, expected", [
    (_dirs(1), True, ["recursively", "without --recursive", f"{EXPANSION}=ALL"]),
    (_dirs(1), False, ["a directory", f"{EXPANSION}=TARGETS"]),
    (_dirs(1) + _files(9), False, ["a directory", f"{EXPANSION}=TARGETS"]),
    (_dirs(1) + _files(10), False,
     ["11 paths", "at most 10 paths if there is a directory", "targets-per-shallow-request"]),
    (_dirs(2), True,
     ["2 paths", "at most 1 path with", "targets-per-recursive-request", f"{EXPANSION}=ALL"]),
    (_files(501), False, ["501 paths", "at most 500 paths.", "targets-per-flat-request"]),
])
def test_likely_cause(action, status, paths, recursive, expected):
    error = _error(action, paths, status, recursive=recursive)
    assert isinstance(error, AdaForbiddenError)
    message = str(error)
    assert message.startswith(f"dCache refused to {action} ")
    for text in expected:
        assert text in message
    assert "Too Large" not in message


def test_lower_limit_than_default():
    assert "100 paths in one request" in str(_error("stage", _files(100)))


def test_other_refusal_shows_answer():
    error = _error("unstage", _files(1), 403, "no access")
    assert str(error) == "dCache refused to unstage: no access"


@pytest.mark.parametrize("action", ["stage", "unstage"])
def test_too_many_requests(action):
    message = str(_error(action, _files(1), 429, "Too Many Requests"))
    assert message.startswith(f"dCache refused to {action}: you have too many unfinished requests.")
    assert "bulk.limits.max-requests-per-user" in message


@pytest.mark.parametrize("action, start", [("stage", "Stage"), ("unstage", "Unstage")])
def test_other_error(action, start):
    error = _error(action, _files(1), 500, "oops")
    assert not isinstance(error, AdaForbiddenError)
    assert str(error) == f"{start} request failed: oops"
