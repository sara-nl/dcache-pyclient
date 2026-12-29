"""Tests for AdaClient setup."""

import time

import pytest

from ada.client import AdaClient
from ada.exceptions import AdaConfigError


def test_no_api_gives_clear_error(tmp_path, monkeypatch):
    monkeypatch.delenv("ada_api", raising=False)
    empty_conf = tmp_path / "ada.conf"
    empty_conf.write_text("")
    with pytest.raises(AdaConfigError, match="No dCache API address specified"):
        AdaClient(token="x", config_paths=[str(empty_conf)])


def test_token_properties_has_every_caveat(tmp_path, make_macaroon_token):
    # view_token() returns a dict, which can hold only one of each kind (#118).
    before = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600))
    token = make_macaroon_token(before=before, activity="LIST,STAGE\nactivity:LIST")
    empty_conf = tmp_path / "ada.conf"
    empty_conf.write_text("")
    with AdaClient(api="https://dcache.example.org/api/v1", token=token,
                   config_paths=[str(empty_conf)]) as client:
        activities = [value for name, value in client.token_properties() if name == "activity"]
        assert activities == ["LIST,STAGE", "LIST"]
        assert client.view_token()["activity"] == "LIST,STAGE"
