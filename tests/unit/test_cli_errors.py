"""Unit tests for the error messages and debug output of ada-cli."""

from __future__ import annotations

import logging
import re

import httpx
import pytest

from ada.api import DcacheAPI
from ada.auth import TokenAuth
from ada.cli import app, errors
from ada.config import AdaConfig, load_config
from ada.exceptions import AdaForbiddenError, AdaNotFoundError
from ada.utils import encode_path

URL = "https://dcache.example.org:3880/api/v1/user"


@pytest.fixture(autouse=True)
def _no_user_config(monkeypatch):
    """Don't let the user's own config files turn on debug."""
    monkeypatch.setattr(errors, "load_config", AdaConfig)


@pytest.fixture(autouse=True)
def _restore_logging():
    ada_logger = logging.getLogger("ada")
    handlers, level = list(ada_logger.handlers), ada_logger.level
    yield
    ada_logger.handlers[:] = handlers
    ada_logger.setLevel(level)


@pytest.fixture
def run(monkeypatch, capsys):
    """Run ``ada-cli [options] whoami`` with a fake whoami command.

    Returns (exit code, stdout, stderr).
    """

    def _run(command, *options):
        monkeypatch.setattr(app, "whoami", command)
        monkeypatch.setattr("sys.argv", ["ada-cli", *options, "whoami"])
        try:
            app.main()
            code = 0
        except SystemExit as exc:
            code = exc.code
        out, err = capsys.readouterr()
        return code, out, err

    return _run


def _raises(exc):
    def command(args):
        raise exc
    return command


def _request_error(cls, message):
    return cls(message, request=httpx.Request("GET", URL))


@pytest.mark.parametrize("exc, expected", [
    (AdaNotFoundError("Not found: /data/x"), "ERROR: Not found: /data/x\n"),
    (FileNotFoundError("File does not exist: t.conf"), "ERROR: File does not exist: t.conf\n"),
    (PermissionError(13, "Permission denied", "t.conf"), "ERROR: Permission denied: t.conf\n"),
    (_request_error(httpx.ConnectError, "[Errno 111] Connection refused"),
     "ERROR: Can't connect to https://dcache.example.org:3880: [Errno 111] Connection refused."),
    (_request_error(httpx.ConnectError, "[SSL: CERTIFICATE_VERIFY_FAILED] self-signed"),
     "ERROR: Can't verify the certificate of https://dcache.example.org:3880"),
    (_request_error(httpx.ReadTimeout, "timed out"),
     "ERROR: No answer from https://dcache.example.org:3880 in time."),
    (_request_error(httpx.RemoteProtocolError, "Server disconnected"),
     "ERROR: The connection with https://dcache.example.org:3880 failed: Server disconnected"),
    (httpx.ConnectError("no request known"), "ERROR: Can't connect to the server"),
    (httpx.InvalidURL("Invalid port: 'x'"), "ERROR: Invalid URL: Invalid port: 'x'"),
    (EOFError("EOF when reading a line"), "ERROR: ADA needs an answer"),
])
def test_expected_error_shows_only_message(run, exc, expected):
    code, out, err = run(_raises(exc))

    assert code == 1
    assert out == ""
    assert err.startswith(expected)
    assert "Traceback" not in err


def test_invalid_regex(run):
    code, _, err = run(lambda args: re.compile("test("))

    assert code == 1
    assert err.startswith("ERROR: Invalid regular expression 'test('")
    assert "Traceback" not in err


@pytest.mark.parametrize("endpoint, shown", [
    # The dCache path, not the encoded API URL
    (f"namespace/{encode_path('/groups/my dir')}?children=true&qos=true", "/groups/my dir"),
    ("bulk-requests/abc123", "https://dcache.example.org:3880/api/v1/bulk-requests/abc123"),
])
def test_permission_denied(make_jwt_token, endpoint, shown):
    base_url = "https://dcache.example.org:3880/api/v1"
    response = httpx.Response(403, request=httpx.Request("GET", f"{base_url}/{endpoint}"))
    api = DcacheAPI(base_url, TokenAuth(make_jwt_token()))

    with pytest.raises(AdaForbiddenError) as exc_info:
        api._handle_response(response)
    api.close()

    assert errors.describe_error(exc_info.value) == f"Permission denied: {shown}"


def test_error_in_debug_mode_shows_traceback(run):
    code, _, err = run(_raises(AdaNotFoundError("Not found: /data/x")), "--debug")

    assert code == 1
    assert "Traceback" in err
    assert err.endswith("ERROR: Not found: /data/x\n")


@pytest.mark.parametrize("options", [[], ["--debug"]])
def test_bug_shows_traceback(run, options):
    code, _, err = run(_raises(KeyError("fileType")), *options)

    assert code == 1
    assert "Traceback" in err
    assert "Unexpected error: KeyError: 'fileType'" in err
    assert errors.ISSUES_URL in err


def _successful(args):
    logging.getLogger("ada.api").debug("GET %s", URL)
    print("the result")


def test_debug_without_error_shows_requests_but_no_traceback(run):
    code, out, err = run(_successful, "--debug")

    assert code == 0
    assert out == "the result\n"
    assert f"DEBUG: GET {URL}" in err
    assert "Traceback" not in err


def test_no_debug_output_by_default(run):
    assert run(_successful) == (0, "the result\n", "")


def test_debug_in_config(run, monkeypatch):
    monkeypatch.setattr(errors, "load_config", lambda: AdaConfig(debug=True))

    assert f"DEBUG: GET {URL}" in run(_successful)[2]


def test_insecure_config_file(run, monkeypatch, tmp_path, caplog):
    # main() reads the config before it runs the command.
    conf = tmp_path / "ada.conf"
    conf.write_text("debug=true\n")
    conf.chmod(0o666)
    monkeypatch.setattr(errors, "load_config", lambda: load_config([str(conf)]))
    code, out, err = run(lambda args: load_config([str(conf)]))
    assert code == 1
    assert err == (
        f"ERROR: File '{conf}' is world writable. Fix with: chmod o-w '{conf}'\n"
    )
    assert caplog.messages == []  # the user would see warnings too


def test_ctrl_c(run):
    assert run(_raises(KeyboardInterrupt())) == (130, "", "Interrupted.\n")


def test_no_command(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["ada-cli"])

    with pytest.raises(SystemExit) as exc_info:
        app.main()

    assert exc_info.value.code == 2
    assert "Please specify a command" in capsys.readouterr().err


JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ZXN0In0.c2lnbmF0dXJlLXRlc3Q"
MACAROON = "MDAxY2xvY2F0aW9uIHRlc3QtbWFjYXJvb24KMDAxOGlkZW50aWZpZXIgdGVzdAo"


@pytest.mark.parametrize("text, secret", [
    (f"token {JWT}", JWT),
    (f"token {MACAROON}", MACAROON),
    (f"https://webdav.example.org/data?authz={MACAROON}&x=1", MACAROON),
    ("Authorization: Bearer abcdefghijklmnopqrstuvwxyz", "abcdefghijklmnopqrstuvwxyz"),
    ("bearer_token = s3cret", "s3cret"),
    ("https://homer:s3cret@dcache.example.org/api/v1", "s3cret"),
    ("https://pool.example.org/x?dcache-http-uuid=12-34&dcache-http-ref=y", "12-34"),
])
@pytest.mark.parametrize("options", [[], ["--debug"]])
def test_credentials_are_hidden(run, text, secret, options):
    def command(args):
        logging.getLogger("ada.api").debug("Response: %s", text)
        raise AdaNotFoundError(text)

    err = run(command, *options)[2]

    assert "<hidden" in err
    assert secret not in err


def test_ordinary_text_is_not_hidden():
    text = "GET https://dcache.example.org:3880/api/v1/namespace/%2Fdata%2Fa@b.txt bearer token"

    assert errors.hide_credentials(text) == text
