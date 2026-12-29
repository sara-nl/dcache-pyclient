"""Unit tests for the low-level dCache API client."""

import ssl

import httpx
import pytest

from ada.api import DcacheAPI, _Client
from ada.auth import TokenAuth
from ada.client import AdaClient
from ada.exceptions import (
    AdaAPIAddressError,
    AdaAuthenticationError,
    AdaForbiddenError,
    AdaNotFoundError,
)
from ada.utils import encode_path

BASE_URL = "https://dcache.example.org:22880/api/v1"


@pytest.fixture
def api(make_jwt_token):
    api = DcacheAPI(BASE_URL, TokenAuth(make_jwt_token()))
    yield api
    api.close()


def _response(status: int, url: str) -> httpx.Response:
    return httpx.Response(status, request=httpx.Request("GET", url))


class TestNotFound:
    def test_namespace_404_shows_dcache_path(self, api):
        # Issue #79: show the dCache path, not the encoded API URL.
        path = "/pnfs/example.org/data/users/me/missing dir"
        url = f"{BASE_URL}/namespace/{encode_path(path)}?optional=true"
        with pytest.raises(AdaNotFoundError) as exc_info:
            api._handle_response(_response(404, url))
        assert str(exc_info.value) == f"Not found: {path}"
        assert exc_info.value.url == url
        assert exc_info.value.status_code == 404

    def test_other_404_shows_url(self, api):
        url = f"{BASE_URL}/bulk-requests/abc123"
        with pytest.raises(AdaNotFoundError) as exc_info:
            api._handle_response(_response(404, url))
        assert str(exc_info.value) == f"Not found: {url}"
        assert exc_info.value.url == url


class TestGetTimeout:
    def _timeouts(self, api, **kwargs):
        seen = []

        def handler(request):
            seen.append(request.extensions["timeout"])
            return httpx.Response(200, json={})

        api._client._transport = httpx.MockTransport(handler)
        api.get("user", **kwargs)
        return seen[0]

    def test_default_timeouts(self, api):
        timeouts = self._timeouts(api)
        assert timeouts["connect"] == 30.0
        assert timeouts["read"] == 300.0

    def test_own_timeout(self, api):
        # Connecting gets half, as httpx tries IPv4 and IPv6 each with the full connect timeout.
        timeouts = self._timeouts(api, timeout=10)
        assert timeouts["connect"] == 5
        assert timeouts["read"] == 10


# ---- Is the API address really a dCache REST API? (#100) ----

DOOR = "https://dcache.example.com"  # e.g. --api without the API's port
WELL_KNOWN = f"{DOOR}/.well-known/wlcg-tape-rest-api"
REAL_API = "https://dcache.example.com:3880/api/v1"


def _wrong_api(make_jwt_token, well_known=None, base=f"{DOOR}/api/v1"):
    """A DcacheAPI whose address points to a WebDAV door.

    ``well_known`` is the response to ``/.well-known/wlcg-tape-rest-api``,
    or None for a 404. Returns the API and the requests that were sent.
    """
    sent = []

    def handler(request):
        sent.append(request)
        if str(request.url) == WELL_KNOWN and well_known is not None:
            return well_known
        return httpx.Response(404, text="Path not found", headers={"Server": "dCache/12.2.0"})

    api = DcacheAPI(base, TokenAuth(make_jwt_token()))
    api._client = httpx.Client(transport=httpx.MockTransport(handler))
    return api, sent


def _well_known(*uris):
    return httpx.Response(200, json={
        "sitename": "EXAMPLE-SITE",
        "endpoints": [{"uri": uri, "version": "v1", "metadata": {}} for uri in uris],
    })


def _api_response(status, body, url=f"{BASE_URL}/namespace/%2Fpnfs", server="dCache/12.2.0",
                  extra_headers=None):
    headers = {"Server": server} if server else {}
    headers.update(extra_headers or {})
    if isinstance(body, str):
        return httpx.Response(status, text=body, headers=headers,
                              request=httpx.Request("GET", url))
    return httpx.Response(status, json=body, headers=headers,
                          request=httpx.Request("GET", url))


class TestNotADcacheApi:
    @pytest.mark.parametrize("server, extra_headers, body, what", [
        ("Apache/2.4.62", {}, "<html><title>404 Not Found</title></html>",
         "a server that isn't dCache (Apache/2.4.62)"),
        ("", {}, "<html><title>404 Not Found</title></html>",
         "an unknown server"),
        # dCache's S3 door sends no Server header (seen on dCache 12.2).
        ("", {"x-amz-request-id": "E9CB72704182C343"},
         "<?xml version='1.0' encoding='UTF-8'?><Error><Code>AccessDenied</Code></Error>",
         "an S3 service, such as dCache's S3 door"),
    ])
    @pytest.mark.parametrize("status", [403, 404])
    def test_other_server(self, api, status, server, extra_headers, body, what):
        response = _api_response(status, body, server=server, extra_headers=extra_headers)
        with pytest.raises(AdaAPIAddressError) as exc_info:
            api._handle_response(response)
        message = str(exc_info.value)
        assert message.startswith(
            f"The API address {BASE_URL} doesn't seem to point to a dCache REST API: "
            f"it looks like {what}, which answered {status} "
        )
        assert "Check --api, $ada_api or api= in ada.conf" in message
        assert "includes a port" in message
        assert exc_info.value.status_code == status
        assert exc_info.value.suggested_api == ""

    def test_other_server_is_not_asked_for_the_api(self, make_jwt_token):
        api, sent = _wrong_api(make_jwt_token)
        api._client = httpx.Client(transport=httpx.MockTransport(
            lambda request: sent.append(request) or httpx.Response(
                404, text="<html></html>", headers={"Server": "nginx"})
        ))
        with pytest.raises(AdaAPIAddressError):
            api.get("namespace/%2Fpnfs")
        assert [str(r.url) for r in sent] == [f"{DOOR}/api/v1/namespace/%2Fpnfs"]

    def test_dcache_door_suggests_published_api(self, make_jwt_token):
        api, sent = _wrong_api(make_jwt_token, _well_known(f"{REAL_API}/tape"))
        with pytest.raises(AdaAPIAddressError) as exc_info:
            api.get("namespace/%2Fpnfs")
        message = str(exc_info.value)
        assert "another dCache service, such as a WebDAV door" in message
        assert f"says its REST API is at {REAL_API}. Try --api {REAL_API}" in message
        assert exc_info.value.suggested_api == REAL_API
        # The well-known file is public: don't send credentials for it.
        assert str(sent[-1].url) == WELL_KNOWN
        assert "authorization" not in sent[-1].headers

    @pytest.mark.parametrize("base", [
        "https://dcache.example.com:443/api/v1",  # httpx drops the default port
        "https://DCACHE.example.com/api/v1",
        "https://dcache.example.com/api/v1/",
    ])
    def test_address_written_differently(self, make_jwt_token, base):
        api, _ = _wrong_api(make_jwt_token, _well_known(f"{REAL_API}/tape"), base=base)
        with pytest.raises(AdaAPIAddressError) as exc_info:
            api.get("user")
        assert exc_info.value.suggested_api == REAL_API

    def test_published_api_is_the_address_used(self, make_jwt_token):
        api, _ = _wrong_api(make_jwt_token, _well_known(f"{DOOR}:443/api/v1/tape"),
                            base=f"{DOOR}:443/api/v1")
        with pytest.raises(AdaAPIAddressError) as exc_info:
            api.get("user")
        assert exc_info.value.suggested_api == ""

    @pytest.mark.parametrize("url, expected", [
        ("https://dcache.example.org:22880/api/v1/user", True),
        ("https://DCACHE.example.org:22880/api/v1/user", True),
        ("https://dcache.example.org/api/v1/user", False),          # other port
        ("https://dcache.example.org:22880/api/v10/user", False),   # other path
        ("http://dcache.example.org:22880/api/v1/user", False),     # other scheme
        ("https://dcache.example.org:22880/api/v1", False),
    ])
    def test_is_api_url(self, api, url, expected):
        assert api._is_api_url(httpx.URL(url)) is expected

    @pytest.mark.parametrize("well_known", [
        None,                                                     # not published
        httpx.Response(200, text="not json"),
        httpx.Response(200, json=["not", "a", "dict"]),
        _well_known(),                                            # no endpoints
        _well_known("https://example.org:3880/api/v1/tape"),      # dCache's example
        _well_known(f"{DOOR}/api/v1/tape"),                       # the address used
        _well_known("https://dcache.example.com:3880/other"),    # not a tape API
    ])
    def test_dcache_door_without_usable_well_known(self, make_jwt_token, well_known):
        api, _ = _wrong_api(make_jwt_token, well_known)
        with pytest.raises(AdaAPIAddressError) as exc_info:
            api.get("namespace/%2Fpnfs")
        assert "another dCache service" in str(exc_info.value)
        assert "includes a port" in str(exc_info.value)
        assert exc_info.value.suggested_api == ""

    @pytest.mark.parametrize("well_known, logged", [
        (_well_known(f"{REAL_API}/tape"), f"Found REST API address {REAL_API}"),
        (_well_known("https://example.org:3880/api/v1/tape"), "dCache's example"),
        (_well_known(f"{DOOR}/api/v1/tape"), "the API address already used"),
        (_well_known("https://dcache.example.com:3880/other"), "not a tape REST API"),
        (_well_known(), "lists no endpoints"),
        (None, f"Asked {WELL_KNOWN} for the REST API address: 404"),
    ])
    def test_well_known_is_logged(self, make_jwt_token, caplog, well_known, logged):
        # For the helpdesk: why was (no) REST API address suggested?
        api, _ = _wrong_api(make_jwt_token, well_known)
        with caplog.at_level("DEBUG", logger="ada.api"), \
                pytest.raises(AdaAPIAddressError):
            api.get("user")
        assert logged in caplog.text

    def test_dcache_door_unreachable_well_known(self, make_jwt_token):
        api, _ = _wrong_api(make_jwt_token)

        def handler(request):
            if str(request.url) == WELL_KNOWN:
                raise httpx.ConnectTimeout("timeout")
            return httpx.Response(404, text="Path not found", headers={"Server": "dCache/12.2.0"})

        api._client = httpx.Client(transport=httpx.MockTransport(handler))
        with pytest.raises(AdaAPIAddressError) as exc_info:
            api.get("namespace/%2Fpnfs")
        assert exc_info.value.suggested_api == ""

    @pytest.mark.parametrize("body", [
        {"detail": "No such file or directory /pnfs/x", "title": "Not Found", "status": "404"},
        {"errors": [{"message": "Not Found", "status": "404"}]},  # older dCache
        "",
    ])
    def test_api_404_is_not_found(self, api, body):
        with pytest.raises(AdaNotFoundError):
            api._handle_response(_api_response(404, body))

    def test_api_403_is_forbidden(self, api):
        body = {"detail": "Forbidden", "title": "Forbidden", "status": "403"}
        with pytest.raises(AdaForbiddenError):
            api._handle_response(_api_response(403, body))

    def test_only_requests_to_the_api_address_are_checked(self, api):
        # e.g. /scripts/config.js on the API server, for door discovery
        url = "https://dcache.example.org:22880/scripts/config.js"
        with pytest.raises(AdaNotFoundError):
            api._handle_response(_api_response(404, "<html></html>", url=url))


class TestWrongApiPath:
    """An API address that doesn't end with /api/v1 or /api/v2 (#154)."""

    BASE = "https://dcache.example.com"

    @pytest.fixture
    def refused(self, monkeypatch, tmp_path, make_jwt_token):
        """Create an AdaClient with a wrong path; returns the error and the requests."""
        conf = tmp_path / "ada.conf"
        conf.write_text("")
        conf.chmod(0o600)
        real_client = httpx.Client

        for name in ("BEARER_TOKEN", "ada_tokenfile", "ada_tokenclient", "ada_netrcfile"):
            monkeypatch.delenv(name, raising=False)

        def _refused(answer, **auth):
            """``answer`` is a response, an error, or a dict of them per host."""
            auth = auth or {"token": make_jwt_token()}
            sent = []

            def handler(request):
                sent.append(request)
                result = answer[request.url.host] if isinstance(answer, dict) else answer
                if isinstance(result, Exception):
                    raise result
                return result

            monkeypatch.setattr("ada.api.httpx.Client", lambda **kwargs: real_client(
                transport=httpx.MockTransport(handler)))
            with pytest.raises(AdaAPIAddressError) as exc_info:
                AdaClient(api=self.BASE, config_paths=[str(conf)], **auth)
            return exc_info.value, sent

        return _refused

    def test_suggests_published_api(self, refused):
        error, sent = refused(_well_known(f"{REAL_API}/tape"))
        assert str(error).startswith(
            f"The API address {self.BASE} doesn't end with /api/v1 or /api/v2. "
            f"This dCache instance says its REST API is at {REAL_API}. Try --api {REAL_API}, or")
        assert error.suggested_api == REAL_API
        # The user may have given any URL, so it must not get the token.
        assert [str(request.url) for request in sent] == [WELL_KNOWN]
        assert "authorization" not in sent[0].headers

    @pytest.mark.parametrize("answer", [
        httpx.Response(404),
        httpx.Response(200, text="<html>"),
        httpx.ConnectError("refused"),
    ])
    def test_not_published(self, refused, answer):
        error, sent = refused(answer)
        assert "It should look like https://dcache.example.org:3880/api/v1." in str(error)
        assert f"{self.BASE}/api/v1" not in str(error)  # it may not be dCache at all
        assert error.suggested_api == ""
        assert len(sent) == 1

    TOKEN_DOOR = "https://other-dcache.example.com:2880"
    TOKEN_API = "https://other-dcache.example.com:3880/api/v1"

    def _tokenfile(self, tmp_path, token, url=TOKEN_DOOR):
        path = tmp_path / "token.conf"
        path.write_text(f"[x]\nurl = {url}\nbearer_token = {token}\n")
        path.chmod(0o600)
        return str(path)

    def test_door_in_tokenfile_goes_first(self, refused, tmp_path, make_jwt_token):
        # The token only works at the instance that issued it.
        error, sent = refused(
            {"other-dcache.example.com": _well_known(f"{self.TOKEN_API}/tape"),
             "dcache.example.com": _well_known(f"{REAL_API}/tape")},
            tokenfile=self._tokenfile(tmp_path, make_jwt_token()))
        assert (f"Your tokenfile is for {self.TOKEN_DOOR}, which says its REST API is at "
                f"{self.TOKEN_API}. Try --api {self.TOKEN_API}, or") in str(error)
        assert error.suggested_api == self.TOKEN_API
        assert [request.url.host for request in sent] == ["other-dcache.example.com"]
        assert "authorization" not in sent[0].headers

    @pytest.mark.parametrize("url, asked", [
        (TOKEN_DOOR, ["other-dcache.example.com", "dcache.example.com"]),
        ("http://other-dcache.example.com", ["dcache.example.com"]),
        ("", ["dcache.example.com"]),
    ])
    def test_door_in_tokenfile_does_not_publish_api(
            self, refused, tmp_path, make_jwt_token, url, asked):
        error, sent = refused(
            {"other-dcache.example.com": httpx.Response(404),
             "dcache.example.com": _well_known(f"{REAL_API}/tape")},
            tokenfile=self._tokenfile(tmp_path, make_jwt_token(), url))
        assert f"This dCache instance says its REST API is at {REAL_API}." in str(error)
        assert [request.url.host for request in sent] == asked

    def test_tokenfile_that_is_not_used(self, refused, tmp_path, make_jwt_token, monkeypatch):
        monkeypatch.setenv("ada_tokenfile", self._tokenfile(tmp_path, make_jwt_token()))
        _, sent = refused(_well_known(f"{REAL_API}/tape"), token=make_jwt_token())
        assert [request.url.host for request in sent] == ["dcache.example.com"]

    def test_unusable_tokenfile(self, refused, tmp_path):
        error, _ = refused(_well_known(f"{REAL_API}/tape"), tokenfile=str(tmp_path / "nope"))
        assert error.suggested_api == REAL_API


# ---- The API address doesn't speak TLS at all (#100) ----

def _ssl_error(cls=ssl.SSLError, reason=None):
    error = cls(1, f"[SSL: {reason}] test")
    error.reason = reason
    return error


def _tls_failing_api(make_jwt_token, cause, base=BASE_URL):
    """A DcacheAPI whose connections fail with ``cause`` in the TLS handshake."""

    def handler(request):
        raise httpx.ConnectError(str(cause), request=request) from cause

    api = DcacheAPI(base, TokenAuth(make_jwt_token()))
    api._client = _Client(api._connect_error, transport=httpx.MockTransport(handler))
    return api


NOT_HTTPS = ("The server at https://dcache.example.org:22880 doesn't speak HTTPS: "
             "are you sure it's a dCache API? Check --api, $ada_api or api= in ada.conf.")


class TestNotTls:
    @pytest.mark.parametrize("cause", [
        _ssl_error(reason="WRONG_VERSION_NUMBER"),          # e.g. a GridFTP door
        _ssl_error(reason="RECORD_LAYER_FAILURE"),          # e.g. plain HTTP, newer OpenSSL
        _ssl_error(ssl.SSLEOFError, "UNEXPECTED_EOF_WHILE_READING"),  # e.g. an xrootd door
    ], ids=["wrong-version", "record-layer", "eof"])
    def test_not_tls(self, make_jwt_token, cause):
        api = _tls_failing_api(make_jwt_token, cause)
        with pytest.raises(AdaAPIAddressError) as exc_info:
            api.get("user")
        assert str(exc_info.value) == NOT_HTTPS
        assert exc_info.value.api == BASE_URL

    def test_stream_too(self, make_jwt_token):
        api = _tls_failing_api(make_jwt_token, _ssl_error(reason="WRONG_VERSION_NUMBER"))
        with pytest.raises(AdaAPIAddressError):
            next(api.stream_sse("events/channels/abc"))

    def test_default_port_is_shown_as_given(self, make_jwt_token):
        api = _tls_failing_api(make_jwt_token, _ssl_error(reason="WRONG_VERSION_NUMBER"),
                               base="https://dcache.example.org:443/api/v1")
        with pytest.raises(AdaAPIAddressError, match=r"^The server at https://dcache\.example\.org:443 "):
            api.get("user")

    @pytest.mark.parametrize("cause", [
        _ssl_error(ssl.SSLCertVerificationError, "CERTIFICATE_VERIFY_FAILED"),
        _ssl_error(reason="TLSV1_ALERT_HANDSHAKE_FAILURE"),
        OSError("[Errno -2] Name or service not known"),
        ConnectionRefusedError("[Errno 111] Connection refused"),
    ], ids=["untrusted-certificate", "handshake-alert", "unknown-host", "refused"])
    def test_other_connection_errors_are_left_alone(self, make_jwt_token, cause):
        api = _tls_failing_api(make_jwt_token, cause)
        with pytest.raises(httpx.ConnectError):
            api.get("user")

    def test_only_the_api_address_is_checked(self, make_jwt_token):
        # e.g. /scripts/config.js on the API server, for door discovery
        api = _tls_failing_api(make_jwt_token, _ssl_error(reason="WRONG_VERSION_NUMBER"))
        with pytest.raises(httpx.ConnectError):
            api.get_absolute("https://dcache.example.org:22880/scripts/config.js")


class TestDebugOutput:
    """What a helpdesk needs to know about a response (#11)."""

    @staticmethod
    def _get(make_jwt_token, response, caplog):
        caplog.set_level("DEBUG", logger="ada.api")
        api = DcacheAPI(BASE_URL, auth=TokenAuth(make_jwt_token()), debug=True)
        api._client = httpx.Client(transport=httpx.MockTransport(lambda request: response))
        try:
            api.get("user")
        except AdaAuthenticationError:
            pass
        return caplog.messages

    def test_reason_of_401(self, make_jwt_token, caplog):
        reason = b"macaroon login denied: IP caveat"
        messages = self._get(
            make_jwt_token, httpx.Response(401, extensions={"reason_phrase": reason}), caplog)
        assert messages == [
            f"GET {BASE_URL}/user",
            "Response: HTTP 401 macaroon login denied: IP caveat: (empty)",
        ]

    def test_long_response_is_cut_off(self, make_jwt_token, caplog):
        messages = self._get(make_jwt_token, httpx.Response(200, text="x" * 600), caplog)
        assert messages[-1] == f"Response: HTTP 200 OK: {'x' * 500}... (600 characters in total)"
