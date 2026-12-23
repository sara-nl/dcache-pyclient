"""Tests for CLI command output."""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import pytest

from ada.auth import TokenAuth
from ada.cli import commands
from ada.exceptions import AdaAPIError, AdaAuthenticationError, AdaAuthError
from ada.models import UserInfo


_API = "https://dcache.example.org:3880/api/v1"
_ACCEPTED = UserInfo(status="AUTHENTICATED", uid=1000, gids=(1000,), username="alice",
                     home="/home/alice", root="/", raw={})


def _run_viewtoken(token: str, capsys, whoami=None, minimal=False) -> str:
    auth = TokenAuth(token)
    whoami = whoami or Mock(return_value=_ACCEPTED)
    client = SimpleNamespace(auth=auth, view_token=auth.view_token, whoami=whoami,
                             config=SimpleNamespace(api=_API))
    with patch("ada.cli.commands.__get_client__") as get_client, \
         patch("ada.auth.get_public_ip", return_value=None):
        get_client.return_value.__enter__.return_value = client
        commands.viewtoken(SimpleNamespace(minimal=minimal))
    return capsys.readouterr().out


def _in(seconds):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + seconds))


class TestViewtokenDcacheCheck:
    """The token itself doesn't tell whether dCache accepts it, e.g. after revocation."""

    def test_accepted(self, make_macaroon_token, capsys):
        out = _run_viewtoken(make_macaroon_token(before=_in(3600)), capsys)
        assert "Status: not expired, expires in" in out
        assert f"dCache ({_API}): accepts the token (user alice)" in out

    def test_revoked(self, make_macaroon_token, capsys):
        whoami = Mock(side_effect=AdaAuthenticationError(
            "dCache rejected the credentials", reason="macaroon has been revoked"))
        out = _run_viewtoken(make_macaroon_token(before=_in(3600)), capsys, whoami=whoami)
        assert "Status: not expired" in out
        assert f"dCache ({_API}): refuses the token: macaroon has been revoked" in out

    def test_not_authenticated(self, make_jwt_token, capsys):
        whoami = Mock(return_value=UserInfo(status="ANONYMOUS", uid=None, gids=(),
                                            username=None, home=None, root=None, raw={}))
        out = _run_viewtoken(make_jwt_token(), capsys, whoami=whoami)
        assert f"dCache ({_API}): doesn't accept the token (status: ANONYMOUS)" in out

    @pytest.mark.parametrize("error", [
        httpx.ConnectError("connection refused"),
        AdaAPIError("API error 500: oops", status_code=500),
    ])
    def test_could_not_check(self, make_macaroon_token, capsys, error):
        out = _run_viewtoken(make_macaroon_token(before=_in(3600)), capsys,
                             whoami=Mock(side_effect=error))
        assert f"dCache ({_API}): could not check ({error})" in out
        assert "location" in out  # the properties are still shown

    def test_short_timeout(self, make_macaroon_token, capsys):
        whoami = Mock(return_value=_ACCEPTED)
        _run_viewtoken(make_macaroon_token(before=_in(3600)), capsys, whoami=whoami)
        whoami.assert_called_once_with(timeout=10)

    def test_no_answer(self, make_macaroon_token, capsys):
        whoami = Mock(side_effect=httpx.ReadTimeout("timed out"))
        out = _run_viewtoken(make_macaroon_token(before=_in(3600)), capsys, whoami=whoami)
        assert (f"dCache ({_API}): could not check (no answer within 10 seconds; "
                "is this the dCache instance the token is meant for?)") in out

    def test_expired_not_checked(self, make_macaroon_token, capsys):
        whoami = Mock()
        out = _run_viewtoken(make_macaroon_token(before=_in(-3600)), capsys, whoami=whoami)
        assert "Status: expired" in out
        assert "dCache (" not in out
        whoami.assert_not_called()

    def test_minimal_not_checked(self, make_macaroon_token, capsys):
        whoami = Mock()
        out = _run_viewtoken(make_macaroon_token(before=_in(3600)), capsys,
                             whoami=whoami, minimal=True)
        assert "dCache (" not in out
        whoami.assert_not_called()


def test_viewtoken_shows_repeated_caveats(make_macaroon_token, capsys):
    # The second one restricts the macaroon further (#118).
    token = make_macaroon_token(before=_in(3600), activity="LIST,STAGE\nactivity:LIST")
    out = _run_viewtoken(token, capsys)
    assert "  activity: LIST,STAGE\n  activity: LIST\n" in out


class TestViewtokenIpCaveat:
    def test_jwt_has_no_ip_caveat_line(self, make_jwt_token, capsys):
        # OIDC tokens never have IP caveats, so don't warn about it (#69).
        out = _run_viewtoken(make_jwt_token(), capsys)
        assert "IP caveat" not in out

    def test_macaroon_without_ip_caveat_warns(self, make_macaroon_token, capsys):
        before = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600))
        out = _run_viewtoken(make_macaroon_token(before=before), capsys)
        assert "IP caveat: empty. Warning: use IP caveats" in out

    def test_macaroon_with_ip_caveat_is_checked(self, make_macaroon_token, capsys):
        before = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600))
        out = _run_viewtoken(make_macaroon_token(before=before, ip="203.0.113.0/24"), capsys)
        assert "IP caveat: could not determine" in out
        assert "Warning" not in out


class TestTokenOption:
    """--token with an empty or unset $BEARER_TOKEN (#102)."""

    @staticmethod
    def _args():
        return SimpleNamespace(
            token=True, tokenfile=None, tokenclient=None, netrcfile=None,
            netrc=False, proxyfile=None, proxy=False, no_igtf=False,
            api="https://dcache.example.org/api/v1", no_verify=False, debug=False,
        )

    def test_empty(self, monkeypatch):
        monkeypatch.setenv("BEARER_TOKEN", "")
        with pytest.raises(AdaAuthError, match=r"\$BEARER_TOKEN is set, but empty"):
            commands.__get_client__(self._args())

    def test_unset(self, monkeypatch):
        monkeypatch.delenv("BEARER_TOKEN", raising=False)
        with pytest.raises(AdaAuthError, match=r"\$BEARER_TOKEN environment variable is not set"):
            commands.__get_client__(self._args())
