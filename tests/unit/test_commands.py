"""Tests for CLI command output."""

from __future__ import annotations

import io
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import quote

import httpx
import pytest

from ada.cli import commands
from ada.cli.app import parse_args
from ada.cli.errors import hide_credentials
from ada.client import AdaClient
from ada.config import AdaConfig
from ada.exceptions import (
    AdaAPIError,
    AdaAuthenticationError,
    AdaAuthError,
    AdaPathError,
    AdaSecurityError,
    AdaValidationError,
)
from ada.models import UserInfo


_API = "https://dcache.example.org:3880/api/v1"
_ACCEPTED = UserInfo(status="AUTHENTICATED", uid=1000, gids=(1000,), username="alice",
                     home="/home/alice", root="/", raw={})


@pytest.fixture(autouse=True)
def _no_user_config(monkeypatch):
    """Keep the user's own ADA settings out of the tests."""
    monkeypatch.setattr("ada.cli.commands.load_config", lambda: AdaConfig())
    monkeypatch.setattr("ada.client.load_config", lambda paths=None: AdaConfig())
    for name in ("ada_tokenfile", "ada_tokenclient", "ada_netrcfile"):
        monkeypatch.delenv(name, raising=False)


def _run_viewtoken(token: str, capsys, whoami=None, minimal=False, api=_API) -> str:
    """Run viewtoken as ada-cli does; only the requests are replaced."""
    argv = ["--token", *(["--api", api] if api else []),
            "viewtoken", *(["--minimal"] if minimal else [])]
    args = parse_args().parse_args(argv)
    whoami = whoami or Mock(return_value=_ACCEPTED)
    with patch.dict("os.environ", BEARER_TOKEN=token), \
         patch.object(AdaClient, "whoami", whoami), \
         patch("ada.auth.get_public_ip", return_value=None):
        args.func(args)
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
    assert "activity: all" not in out


@pytest.mark.parametrize("minimal", [False, True])
def test_viewtoken_macaroon_without_activity_caveat(make_macaroon_token, capsys, minimal):
    # It allows everything, not nothing (#159).
    out = _run_viewtoken(make_macaroon_token(before=_in(3600)), capsys, minimal=minimal)
    assert "  activity: all (no activity caveat)\n" in out


def test_viewtoken_oidc_token_has_no_activities(make_jwt_token, capsys):
    assert "activity" not in _run_viewtoken(make_jwt_token(), capsys)


class TestViewtokenExpired:
    """viewtoken shows a token that ADA refuses to use (#101)."""

    @pytest.mark.parametrize("minimal", [False, True])
    def test_macaroon(self, make_macaroon_token, capsys, minimal):
        out = _run_viewtoken(make_macaroon_token(before=_in(-3600)), capsys, minimal=minimal)
        assert "test-macaroon" in out
        assert ("Status: expired 1h" in out) is not minimal

    @pytest.mark.parametrize("minimal", [False, True])
    def test_jwt(self, make_jwt_token, capsys, minimal):
        out = _run_viewtoken(make_jwt_token(exp_offset=-3600), capsys, minimal=minimal)
        assert "testuser" in out
        assert ("Status: expired 1h" in out) is not minimal

    def test_expires_within_a_minute(self, make_jwt_token, capsys):
        # Not expired yet, but ADA already refuses to use it.
        whoami = Mock()
        out = _run_viewtoken(make_jwt_token(exp_offset=30), capsys, whoami=whoami)
        assert "Status: not expired, expires in" in out
        assert f"dCache ({_API}): could not check (Token will expire in" in out
        whoami.assert_not_called()


class TestViewtokenWithoutApi:
    @pytest.mark.parametrize("exp_offset, mentioned", [(3600, True), (-3600, False)])
    def test_shows_properties(self, make_jwt_token, capsys, exp_offset, mentioned):
        whoami = Mock()
        out = _run_viewtoken(make_jwt_token(exp_offset=exp_offset), capsys,
                             whoami=whoami, api=None)
        assert "testuser" in out
        assert ("dCache: not checked, because no API address" in out) is mentioned
        whoami.assert_not_called()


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


class TestViewtokenFile:
    """viewtoken FILE, or '-' for stdin (#103)."""

    @pytest.fixture(autouse=True)
    def _no_requests(self, monkeypatch):
        monkeypatch.setattr("ada.auth.get_public_ip", lambda version: None)
        # A file goes before the token the user normally authenticates with.
        monkeypatch.setenv("BEARER_TOKEN", "another-token")
        self.used_tokens = []

        def whoami(client, timeout=None):
            self.used_tokens.append(client.auth.token)
            return _ACCEPTED
        monkeypatch.setattr(AdaClient, "whoami", whoami)

    @staticmethod
    def _run(*argv):
        args = parse_args().parse_args([str(arg) for arg in argv])
        args.func(args)

    @staticmethod
    def _file(tmp_path, text, mode=0o600):
        path = tmp_path / "share.conf"
        path.write_text(text)
        path.chmod(mode)
        return path

    @pytest.mark.parametrize("text", [
        "[share]\ntype = webdav\nurl = https://door.example.org/\nbearer_token = {}\n",
        "{}\n",
        "https://door.example.org/data?authz={}\n",
    ])
    @pytest.mark.parametrize("kind", ["macaroon", "jwt"])
    def test_file(self, tmp_path, capsys, make_macaroon_token, make_jwt_token, kind, text):
        token = make_jwt_token() if kind == "jwt" else make_macaroon_token(before=_in(3600))
        path = self._file(tmp_path, text.format(quote(token, safe="") if "authz" in text else token))
        self._run("--api", _API, "viewtoken", path)
        out, err = capsys.readouterr()
        assert ("sub: testuser" if kind == "jwt" else "location: test-macaroon") in out
        assert f"Token source: file: {path}" in out
        assert "accepts the token (user alice)" in out
        assert self.used_tokens == [token]
        assert err == ""

    def test_stdin(self, monkeypatch, capsys, make_jwt_token):
        monkeypatch.setattr("sys.stdin", io.StringIO(make_jwt_token() + "\n"))
        self._run("viewtoken", "-")
        out = capsys.readouterr().out
        assert "sub: testuser" in out
        assert "Token source: stdin" in out
        assert "dCache: not checked" in out  # doesn't need an API address

    def test_expired(self, tmp_path, capsys, make_macaroon_token):
        self._run("--api", _API, "viewtoken",
                  self._file(tmp_path, make_macaroon_token(before=_in(-3600))))
        assert "Status: expired 1h" in capsys.readouterr().out
        assert self.used_tokens == []

    @pytest.mark.parametrize("option", [
        ["--tokenfile", "x"], ["--token"], ["--tokenclient", "x"], ["--netrc"],
        ["--netrcfile", "x"], ["--proxy"], ["--proxyfile", "x"],
    ])
    def test_file_and_auth_option(self, tmp_path, make_jwt_token, option):
        path = self._file(tmp_path, make_jwt_token())
        with pytest.raises(AdaValidationError, match="not both"):
            self._run(*option, "viewtoken", path)

    @pytest.mark.parametrize("mode, fix", [(0o604, "o-r"), (0o602, "o-w")])
    def test_refuses_insecure_permissions(self, tmp_path, capsys, make_jwt_token, mode, fix):
        path = self._file(tmp_path, make_jwt_token(), mode=mode)
        with pytest.raises(AdaSecurityError, match=f"chmod {fix} '{path}'"):
            self._run("viewtoken", path)
        assert capsys.readouterr().out == ""
        assert self.used_tokens == []

    @pytest.mark.parametrize("command", ["viewtoken", "revokemacaroon"])
    @pytest.mark.parametrize("template", ["{}", "https://door.example.org/data?authz={}"])
    def test_token_as_argument(self, make_macaroon_token, command, template):
        # Long enough to be an invalid file name.
        token = make_macaroon_token(before=_in(3600), activity="LIST," * 60)
        with pytest.raises(AdaValidationError, match="shell history") as excinfo:
            self._run(command, template.format(token))
        assert token[:20] not in str(excinfo.value)

    def test_nothing_to_view(self, monkeypatch):
        monkeypatch.delenv("BEARER_TOKEN")
        with pytest.raises(AdaValidationError, match="No token to view. Give the name of the tokenfile"):
            self._run("viewtoken")

    def test_empty_bearer_token(self, monkeypatch):
        monkeypatch.setenv("BEARER_TOKEN", "")
        with pytest.raises(AdaAuthError, match="is set, but empty"):
            self._run("viewtoken")

    def test_not_authenticating_with_a_token(self, tmp_path):
        netrc = self._file(tmp_path, "default login alice password x\n")
        with pytest.raises(AdaValidationError, match="not with a token. Give the name of the tokenfile"):
            self._run("--netrcfile", netrc, "viewtoken")

    def test_missing_file(self, tmp_path):
        with pytest.raises(AdaPathError, match="nope.conf' does not exist"):
            self._run("viewtoken", tmp_path / "nope.conf")

    def test_directory(self, tmp_path):
        with pytest.raises(AdaPathError, match="is a directory"):
            self._run("viewtoken", tmp_path)

    def test_binary_file(self, tmp_path):
        path = tmp_path / "data.bin"
        path.write_bytes(b"\xff\xfe\x00")
        path.chmod(0o644)
        with pytest.raises(AdaValidationError, match="not a text file"):
            self._run("viewtoken", path)

    @pytest.mark.parametrize("text", ["[share]\ntype = webdav\n", "# Title\n\nSome text.\n"])
    def test_file_without_token(self, tmp_path, text):
        # Such a file may be readable by others: don't advise a chmod.
        path = self._file(tmp_path, text, mode=0o644)
        with pytest.raises(AdaAuthError, match="No token found in file .*share.conf'") as excinfo:
            self._run("viewtoken", path)
        # ada-cli hides anything that looks like a token in error messages.
        assert hide_credentials(str(excinfo.value)) == str(excinfo.value)

    def test_stdin_without_token(self, monkeypatch):
        monkeypatch.setattr("sys.stdin", io.StringIO("hello\n"))
        with pytest.raises(AdaAuthError, match="No token found in the input"):
            self._run("viewtoken", "-")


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
