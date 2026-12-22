"""Tests for the error on HTTP 401: dCache's reason, or a hint (#63)."""

import httpx
import pytest

from ada.api import authentication_error
from ada.auth import NetrcAuth, TokenAuth
from ada.exceptions import AdaAuthenticationError
from ada.webdav import WebdavClient

IP_REASON = (
    "macaroon login denied: Invalid macaroon [-:mMMC/TU5]: "
    "Client fails to match IP caveat ip:192.0.2.0/24"
)


def _response_401(reason: str) -> httpx.Response:
    # dCache puts the reason in the status line, the body is empty
    return httpx.Response(
        401,
        request=httpx.Request("GET", "https://dcache.example.org/api/v1/user"),
        extensions={"reason_phrase": reason.encode()},
    )


class TestAuthenticationError:
    def test_specific_reason_is_shown(self):
        error = authentication_error(_response_401(IP_REASON), TokenAuth("tok", source="$BEARER_TOKEN"))
        assert str(error) == f"dCache rejected the credentials (token ($BEARER_TOKEN)): {IP_REASON}"
        assert error.reason == IP_REASON

    @pytest.mark.parametrize("reason", ["login failed", "Unauthorized", ""])
    def test_generic_reason_gives_hint(self, reason):
        error = authentication_error(_response_401(reason), TokenAuth("tok", source="$BEARER_TOKEN"))
        assert str(error).startswith("dCache rejected the credentials (token ($BEARER_TOKEN)). ")
        assert "token is valid" in str(error)
        assert error.reason == reason

    def test_reason_from_html_title(self):
        # A revoked macaroon: generic status line, the reason in the body
        response = httpx.Response(
            401,
            text=("<html>\n<head>\n<title>Error 401 macaroon has been revoked</title>\n"
                  "</head>\n<body><h2>HTTP ERROR 401 macaroon has been revoked</h2></body></html>"),
            extensions={"reason_phrase": b"Unauthorized"},
        )
        error = authentication_error(response, TokenAuth("tok", source="$BEARER_TOKEN"))
        assert error.reason == "macaroon has been revoked"
        assert str(error).startswith(
            "dCache rejected the credentials (token ($BEARER_TOKEN)): macaroon has been revoked. "
            "It can't be used anymore.")

    def test_reason_from_json_message(self):
        # The REST API answers with JSON
        response = httpx.Response(
            401,
            json={"message": "macaroon has been revoked", "status": "401",
                  "url": "https://dcache.example.org:3880/api/v1/user"},
            extensions={"reason_phrase": b"Unauthorized"},
        )
        error = authentication_error(response, TokenAuth("tok"))
        assert error.reason == "macaroon has been revoked"
        assert "can't be used anymore" in str(error)

    def test_html_title_is_unescaped(self):
        response = httpx.Response(
            401, text="<title>Error 401 can&apos;t log in</title>",
            extensions={"reason_phrase": b"Unauthorized"},
        )
        assert authentication_error(response, TokenAuth("tok")).reason == "can't log in"

    def test_generic_html_title_gives_hint(self):
        response = httpx.Response(
            401, text="<title>Error 401 Unauthorized</title>",
            extensions={"reason_phrase": b"Unauthorized"},
        )
        assert "token is valid" in str(authentication_error(response, TokenAuth("tok")))

    def test_streamed_response_body_is_read(self):
        def handler(request):
            return httpx.Response(
                401, text="<title>Error 401 macaroon has been revoked</title>",
                extensions={"reason_phrase": b"Unauthorized"},
            )

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            with client.stream("GET", "https://door.example.org/data/file") as response:
                error = authentication_error(response, TokenAuth("tok"))
        assert error.reason == "macaroon has been revoked"

    def test_netrc_hint_names_host(self, tmp_path):
        netrcfile = tmp_path / "netrc"
        netrcfile.write_text("machine dcache.example.org login me password secret\n")
        netrcfile.chmod(0o600)
        auth = NetrcAuth(str(netrcfile), hostname="dcache.example.org")
        error = authentication_error(_response_401("login failed"), auth)
        assert str(error) == (
            f"dCache rejected the credentials (netrc ({netrcfile})). "
            "Check the username and password for dcache.example.org in the netrc file."
        )


class TestWebdav401:
    def test_reason_is_shown(self):
        def handler(request):
            return httpx.Response(401, extensions={"reason_phrase": IP_REASON.encode()})

        client = WebdavClient(door="https://door.example.org", auth=TokenAuth("tok"))
        client._client = httpx.Client(transport=httpx.MockTransport(handler))
        with pytest.raises(AdaAuthenticationError, match="Client fails to match IP caveat"):
            client.download("/data/file", "/dev/null")
