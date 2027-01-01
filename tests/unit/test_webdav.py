"""Tests for ada.webdav (WebDAV door discovery and streaming client)."""

from __future__ import annotations

import io
import re
import socket
import threading
import time

import httpx
import pytest

from ada import webdav
from ada.auth import NetrcAuth, TokenAuth, TokenFileAuth
from ada.exceptions import AdaAPIError, AdaTransferError
from ada.webdav import (
    WebdavClient,
    _door_from_config_js,
    _door_from_doors_api,
    _origin,
    discover_webdav_door,
)


class FakeApi:
    """Minimal stand-in for DcacheAPI, only implementing what door discovery uses."""

    def __init__(self, base_url="https://dcache.example.org/api/v1", doors=None, config_js=None):
        self.base_url = base_url
        self._doors = doors
        self._config_js = config_js

    def get(self, endpoint):
        if endpoint == "doors":
            if self._doors is None:
                raise AdaAPIError("no doors endpoint")
            return self._doors
        raise AdaAPIError(f"unexpected endpoint: {endpoint}")

    def get_absolute(self, url, accept="application/json"):
        if self._config_js is None:
            raise AdaAPIError("config.js not available")
        return self._config_js


# ---- Door discovery ----


class TestDoorFromConfigJs:
    def test_present(self):
        api = FakeApi(config_js={"dcache-view.endpoints.webdav": "https://webdav.example.org"})
        assert _door_from_config_js(api) == "https://webdav.example.org"

    def test_key_missing(self):
        api = FakeApi(config_js={"some-other-key": "value"})
        assert _door_from_config_js(api) is None

    def test_not_a_dict(self):
        api = FakeApi(config_js="not json")
        assert _door_from_config_js(api) is None

    def test_request_fails(self):
        api = FakeApi(config_js=None)
        assert _door_from_config_js(api) is None


class TestDoorFromDoorsApi:
    def test_picks_best_door(self):
        doors = [
            {
                "protocol": "https", "root": "/", "readPaths": ["/"], "writePaths": ["/"],
                "addresses": ["door-a"], "port": 2880, "tags": ["a"], "load": 0.1,
            },
            {
                # More tags -> preferred over door-a despite non-443 port
                "protocol": "https", "root": "/", "readPaths": ["/"], "writePaths": ["/"],
                "addresses": ["door-b"], "port": 2880, "tags": ["a", "b", "c"], "load": 0.9,
            },
        ]
        api = FakeApi(doors=doors)
        assert _door_from_doors_api(api) == "https://door-b:2880"

    def test_prefers_port_443_when_tags_equal(self):
        doors = [
            {
                "protocol": "https", "root": "/", "readPaths": ["/"], "writePaths": ["/"],
                "addresses": ["door-a"], "port": 2880, "tags": ["a"], "load": 0.5,
            },
            {
                "protocol": "https", "root": "/", "readPaths": ["/"], "writePaths": ["/"],
                "addresses": ["door-b"], "port": 443, "tags": ["a"], "load": 0.5,
            },
        ]
        api = FakeApi(doors=doors)
        assert _door_from_doors_api(api) == "https://door-b:443"

    def test_filters_non_https(self):
        doors = [
            {
                "protocol": "gridftp", "root": "/", "readPaths": ["/"], "writePaths": ["/"],
                "addresses": ["door-a"], "port": 2811, "tags": [], "load": 0,
            },
        ]
        api = FakeApi(doors=doors)
        assert _door_from_doors_api(api) is None

    def test_filters_restricted_paths(self):
        doors = [
            {
                "protocol": "https", "root": "/", "readPaths": ["/restricted"], "writePaths": ["/"],
                "addresses": ["door-a"], "port": 2880, "tags": [], "load": 0,
            },
        ]
        api = FakeApi(doors=doors)
        assert _door_from_doors_api(api) is None

    def test_no_doors(self):
        api = FakeApi(doors=[])
        assert _door_from_doors_api(api) is None

    def test_request_fails(self):
        api = FakeApi(doors=None)
        assert _door_from_doors_api(api) is None


class TestDiscoverWebdavDoor:
    def test_tokenfile_takes_priority(self, tmp_path, make_jwt_token):
        tokenfile = tmp_path / "rclone.conf"
        tokenfile.write_text(
            f"bearer_token = {make_jwt_token()}\nurl = https://from-tokenfile.example.org\n")
        tokenfile.chmod(0o600)
        auth = TokenFileAuth(str(tokenfile))
        api = FakeApi(
            config_js={"dcache-view.endpoints.webdav": "https://from-config-js.example.org"},
        )
        assert discover_webdav_door(api, auth) == "https://from-tokenfile.example.org"

    def test_tokenfile_door_without_https(self, tmp_path, make_jwt_token):
        tokenfile = tmp_path / "rclone.conf"
        tokenfile.write_text(f"bearer_token = {make_jwt_token()}\nurl = http://door.example.org\n")
        tokenfile.chmod(0o600)
        with pytest.raises(AdaTransferError, match="unencrypted"):
            discover_webdav_door(FakeApi(), TokenFileAuth(str(tokenfile)))

    def test_config_js_door_without_https_is_ignored(self):
        api = FakeApi(config_js={"dcache-view.endpoints.webdav": "http://door.example.org"})
        with pytest.raises(AdaTransferError, match="Unable to determine"):
            discover_webdav_door(api, TokenAuth("sometoken"))

    def test_falls_back_to_config_js(self):
        auth = TokenAuth("sometoken")
        api = FakeApi(config_js={"dcache-view.endpoints.webdav": "https://from-config-js.example.org"})
        assert discover_webdav_door(api, auth) == "https://from-config-js.example.org"

    def test_falls_back_to_doors_api(self):
        auth = TokenAuth("sometoken")
        doors = [
            {
                "protocol": "https", "root": "/", "readPaths": ["/"], "writePaths": ["/"],
                "addresses": ["door-a"], "port": 443, "tags": [], "load": 0,
            },
        ]
        api = FakeApi(config_js=None, doors=doors)
        assert discover_webdav_door(api, auth) == "https://door-a:443"

    def test_raises_when_nothing_found(self):
        auth = TokenAuth("sometoken")
        api = FakeApi(config_js=None, doors=None)
        with pytest.raises(AdaTransferError, match="Unable to determine"):
            discover_webdav_door(api, auth)


# ---- WebdavClient ----


def _client_with_transport(handler, auth=None, door="https://door.example.org", **kwargs) -> WebdavClient:
    client = WebdavClient(door=door, auth=auth or TokenAuth("tok"), **kwargs)
    client._client = httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=False
    )
    return client


class TestWebdavClientUpload:
    def test_successful_upload(self, tmp_path):
        local = tmp_path / "file.txt"
        local.write_bytes(b"hello world")
        requests = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            assert request.method == "PUT"
            assert request.url == "https://door.example.org/pnfs/data/file.txt"
            assert request.read() == b"hello world"
            return httpx.Response(201)

        client = _client_with_transport(handler)
        client.upload(str(local), "/pnfs/data/file.txt")
        assert len(requests) == 1

    def test_http_error_raises(self, tmp_path):
        local = tmp_path / "file.txt"
        local.write_bytes(b"hello")

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(403, text="forbidden")

        client = _client_with_transport(handler)
        with pytest.raises(AdaAPIError, match="403"):
            client.upload(str(local), "/pnfs/data/file.txt")

    def test_follows_https_redirect(self, tmp_path):
        local = tmp_path / "file.txt"
        local.write_bytes(b"data")
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            if str(request.url) == "https://door.example.org/pnfs/data/file.txt":
                return httpx.Response(
                    307, headers={"Location": "https://pool.example.org/write/file.txt"}
                )
            return httpx.Response(201)

        client = _client_with_transport(handler)
        client.upload(str(local), "/pnfs/data/file.txt")
        assert calls == [
            "https://door.example.org/pnfs/data/file.txt",
            "https://pool.example.org/write/file.txt",
        ]

    def test_refuses_insecure_redirect_by_default(self, tmp_path):
        local = tmp_path / "file.txt"
        local.write_bytes(b"data")

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                307, headers={"Location": "http://pool.example.org/write/file.txt"}
            )

        client = _client_with_transport(handler)
        with pytest.raises(AdaTransferError, match="insecure redirect"):
            client.upload(str(local), "/pnfs/data/file.txt")

    def test_allows_insecure_redirect_when_opted_in(self, tmp_path):
        local = tmp_path / "file.txt"
        local.write_bytes(b"data")
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            if str(request.url).startswith("https://"):
                return httpx.Response(
                    307, headers={"Location": "http://pool.example.org/write/file.txt"}
                )
            return httpx.Response(201)

        client = _client_with_transport(handler, allow_insecure_redirects=True)
        client.upload(str(local), "/pnfs/data/file.txt")
        assert calls[-1] == "http://pool.example.org/write/file.txt"

    def test_too_many_redirects(self, tmp_path):
        local = tmp_path / "file.txt"
        local.write_bytes(b"data")

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                307, headers={"Location": "https://door.example.org/pnfs/data/file.txt"}
            )

        client = _client_with_transport(handler)
        with pytest.raises(AdaTransferError, match="Too many redirects"):
            client.upload(str(local), "/pnfs/data/file.txt")


class TestWebdavClientDownload:
    def test_successful_download(self, tmp_path):
        local = tmp_path / "out.txt"

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.method == "GET"
            return httpx.Response(200, content=b"remote content")

        client = _client_with_transport(handler)
        client.download("/pnfs/data/file.txt", str(local))
        assert local.read_bytes() == b"remote content"

    def test_http_error_raises(self, tmp_path):
        local = tmp_path / "out.txt"

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404, text="not found")

        client = _client_with_transport(handler)
        with pytest.raises(AdaAPIError, match="404"):
            client.download("/pnfs/data/file.txt", str(local))

    def test_follows_https_redirect(self, tmp_path):
        local = tmp_path / "out.txt"

        def handler(request: httpx.Request) -> httpx.Response:
            if str(request.url) == "https://door.example.org/pnfs/data/file.txt":
                return httpx.Response(
                    302, headers={"Location": "https://pool.example.org/read/file.txt"}
                )
            return httpx.Response(200, content=b"data from pool")

        client = _client_with_transport(handler)
        client.download("/pnfs/data/file.txt", str(local))
        assert local.read_bytes() == b"data from pool"

    def test_refuses_insecure_redirect_by_default(self, tmp_path):
        local = tmp_path / "out.txt"

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                302, headers={"Location": "http://pool.example.org/read/file.txt"}
            )

        client = _client_with_transport(handler)
        with pytest.raises(AdaTransferError, match="insecure redirect"):
            client.download("/pnfs/data/file.txt", str(local))


# ---- Busy pools ----


NO_MOVER = ("Internal problem: No redirect from mover on pool PoolName=pool1 "
            "PoolAddress=pool1@pool1Domain after 3 min")


@pytest.mark.parametrize("method, transfer", [
    ("upload", "The upload of '.*file.txt'"), ("download", "The download of '/pnfs/data/file.txt'")])
def test_no_free_mover(tmp_path, method, transfer):
    client = _client_with_transport(lambda request: httpx.Response(500, text=NO_MOVER))
    with pytest.raises(AdaAPIError, match=(
            f"^{transfer} did not start: dCache had no free transfer slot within 3 min. .*later.\n"
            "dCache's answer: HTTP 500, No redirect from mover on pool pool1 after 3 min$")) as exc_info:
        _transfer(client, method, tmp_path)
    assert exc_info.value.status_code == 500
    assert exc_info.value.response_body == NO_MOVER


@pytest.mark.parametrize("text", ["Internal problem: disk full", "No redirect from mover"])
def test_other_server_error_is_shown_as_is(tmp_path, text):
    client = _client_with_transport(lambda request: httpx.Response(500, text=text))
    with pytest.raises(AdaAPIError, match=f"^WebDAV error 500: {text}$"):
        _transfer(client, "upload", tmp_path)


# ---- Timeouts and dead connections ----


class TestTimeouts:
    @pytest.mark.parametrize("size, minutes", [(0, 10), (5e9, 11), (100e9, 30)])
    def test_large_uploads_get_more_time_for_the_answer(self, size, minutes):
        timeout = webdav._upload_timeout(size, 240)
        assert timeout.read == pytest.approx(minutes * 60)
        assert timeout.write == 240
        assert timeout.connect == 30

    @pytest.mark.parametrize("method, kwargs, read, write", [
        ("upload", {}, 600, 240),
        ("upload", {"upload_stall_timeout": 900}, 600, 900),
        ("download", {}, 300, 30),
    ])
    def test_requests_have_timeouts(self, tmp_path, method, kwargs, read, write):
        client = WebdavClient(door="https://door.example.org", auth=TokenAuth("tok"), **kwargs)
        timeouts = []

        def handler(request):
            timeouts.append(request.extensions["timeout"])
            return _done(request)

        client._client._transport = httpx.MockTransport(handler)
        _transfer(client, method, tmp_path)
        assert timeouts[0]["read"] == pytest.approx(read, abs=1)
        assert timeouts[0]["write"] == write
        assert timeouts[0]["connect"] == 30

    @pytest.mark.parametrize("error, message", [
        (httpx.WriteTimeout("timed out"), "no data could be sent for 4 minutes.*upload_stall_timeout"),
        (httpx.ReadTimeout("timed out"), "no answer from dCache within 10 minutes.*may have arrived"),
        (httpx.ReadError("[Errno 110] Connection timed out"), "connection was lost.*may have arrived"),
    ])
    def test_upload_error(self, tmp_path, error, message):
        def handler(request):
            raise error

        with pytest.raises(AdaTransferError, match=message) as exc_info:
            _transfer(_client_with_transport(handler), "upload", tmp_path)
        advised = "ada-cli upload --verify-checksum" in str(exc_info.value)
        assert advised is not isinstance(error, httpx.WriteTimeout)

    @pytest.mark.parametrize("error, message", [
        (httpx.ReadTimeout("timed out"), "no data arrived for 5 minutes"),
        (httpx.ReadError("[Errno 110] Connection timed out"), "connection was lost"),
    ])
    @pytest.mark.parametrize("data_received", [False, True])
    def test_download_error(self, tmp_path, error, message, data_received):
        def content():
            yield b"first part"
            raise error

        def handler(request):
            if data_received:
                return httpx.Response(200, content=content())
            raise error

        with pytest.raises(AdaTransferError, match=message) as exc_info:
            _transfer(_client_with_transport(handler), "download", tmp_path)
        assert ("is incomplete" in str(exc_info.value)) is data_received

    @pytest.mark.parametrize("wait, stall_timeout, succeeds", [(0.6, 5, True), (3, 0.3, False)])
    def test_upload_waits_for_a_mover(
            self, tmp_path, monkeypatch, caplog, wait, stall_timeout, succeeds):
        """With a real connection: the door doesn't read the data for a while."""
        monkeypatch.setattr(webdav, "getproxies", dict)
        monkeypatch.setattr(webdav, "STALL_NOTICE_DELAY", 0.1)
        size = 20_000_000  # more than fits in the network buffers
        (tmp_path / "big").write_bytes(bytes(size))
        done = threading.Event()
        with socket.create_server(("127.0.0.1", 0)) as server:
            def door():
                connection, _ = server.accept()
                with connection:
                    if done.wait(wait):
                        return
                    received = b""
                    while b"\r\n\r\n" not in received:
                        received += connection.recv(65536)
                    left = size - len(received.split(b"\r\n\r\n", 1)[1])
                    while left > 0:
                        left -= len(connection.recv(1 << 20))
                    connection.sendall(b"HTTP/1.1 201 Created\r\nContent-Length: 0\r\n\r\n")

            thread = threading.Thread(target=door, daemon=True)
            thread.start()
            client = WebdavClient(
                door=f"http://127.0.0.1:{server.getsockname()[1]}", auth=TokenAuth("tok"),
                upload_stall_timeout=stall_timeout,
            )
            try:
                if succeeds:
                    client.upload(str(tmp_path / "big"), "/big")
                else:
                    with pytest.raises(AdaTransferError, match="no data could be sent for 0.3 sec"):
                        client.upload(str(tmp_path / "big"), "/big")
            finally:
                done.set()
                client.close()
                thread.join(5)
        assert [record.getMessage() for record in caplog.records if record.name == "ada.webdav"] == [
            "dCache doesn't accept data at the moment. It may be busy with other transfers. "
            f"Waiting for at most {stall_timeout} seconds..."
        ]

    @pytest.mark.parametrize("sent", [None, 4])
    def test_no_warning_when_connecting_or_waiting_for_the_answer(
            self, tmp_path, monkeypatch, caplog, sent):
        monkeypatch.setattr(webdav, "STALL_NOTICE_DELAY", 0.05)

        class Transport(httpx.BaseTransport):  # MockTransport reads everything first
            def handle_request(self, request):
                if sent:
                    request.read()
                time.sleep(0.2)
                return httpx.Response(201)

        client = _client_with_transport(_done)
        client._client = httpx.Client(transport=Transport())
        _transfer(client, "upload", tmp_path)
        assert caplog.messages == []

    def test_no_warning_while_data_is_sent(self, monkeypatch, caplog):
        monkeypatch.setattr(webdav, "STALL_NOTICE_DELAY", 0.2)
        with webdav._Progress(True, 60, 1000) as progress:
            for progress.done in range(10):  # slow, but never silent for 0.2 seconds
                progress.waiting_since = time.monotonic()
                time.sleep(0.04)
        assert caplog.messages == []

    def test_no_warning_when_the_local_disk_is_slow(self, monkeypatch, caplog):
        monkeypatch.setattr(webdav, "STALL_NOTICE_DELAY", 0.05)

        class SlowFile(io.BytesIO):
            def fileno(self):
                return -1

            def read(self, size=-1):
                time.sleep(0.2)
                return super().read(size)

        with webdav._Progress(True, 60, 1000) as progress:
            webdav._CountingReader(SlowFile(b"data"), progress).read()
        assert caplog.messages == []

    @pytest.mark.parametrize("sent_first, problem", [
        (b"", "hasn't sent any data yet"),
        (b"HTTP/1.1 200 OK\r\nContent-Length: 8\r\n\r\ndata", "hasn't sent any data for 0.1 seconds"),
    ])
    def test_download_that_waits(self, tmp_path, monkeypatch, caplog, sent_first, problem):
        """With a real connection: the door sends nothing for a while."""
        monkeypatch.setattr(webdav, "getproxies", dict)
        monkeypatch.setattr(webdav, "STALL_NOTICE_DELAY", 0.1)
        answer = b"HTTP/1.1 200 OK\r\nContent-Length: 8\r\n\r\ndatadata"
        with socket.create_server(("127.0.0.1", 0)) as server:
            def door():
                connection, _ = server.accept()
                with connection:
                    connection.recv(65536)
                    connection.sendall(sent_first)
                    time.sleep(0.5)
                    connection.sendall(answer[len(sent_first):])

            thread = threading.Thread(target=door, daemon=True)
            thread.start()
            client = WebdavClient(
                door=f"http://127.0.0.1:{server.getsockname()[1]}", auth=TokenAuth("tok"))
            client.download("/file", str(tmp_path / "out"))
            client.close()
            thread.join(5)
        assert (tmp_path / "out").read_bytes() == b"datadata"
        assert [record.getMessage() for record in caplog.records if record.name == "ada.webdav"] == [
            f"dCache {problem}. It may be busy with other transfers. "
            "Waiting for at most 5 minutes..."
        ]

    def test_connect_error_is_passed_on(self, tmp_path):
        def handler(request):
            raise httpx.ConnectError("refused")

        with pytest.raises(httpx.ConnectError):
            _transfer(_client_with_transport(handler), "upload", tmp_path)

    def test_silent_server(self, tmp_path, monkeypatch):
        """With a real connection: the server takes the file but never answers."""
        monkeypatch.setattr(webdav, "getproxies", dict)
        monkeypatch.setattr(webdav, "UPLOAD_ANSWER_TIMEOUT", 0.3)
        done = threading.Event()
        with socket.create_server(("127.0.0.1", 0)) as server:
            def accept():
                connection, _ = server.accept()
                with connection:
                    connection.recv(65536)
                    done.wait(10)

            thread = threading.Thread(target=accept)
            thread.start()
            client = WebdavClient(
                door=f"http://127.0.0.1:{server.getsockname()[1]}", auth=TokenAuth("tok"))
            try:
                with pytest.raises(AdaTransferError, match="no answer from dCache"):
                    _transfer(client, "upload", tmp_path)
            finally:
                done.set()
                thread.join()
                client.close()


class TestKeepalive:
    def test_options_are_accepted_by_the_system(self):
        with socket.socket() as sock:
            for option in webdav._keepalive_options():
                sock.setsockopt(*option)
            assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) != 0

    def test_used_with_tls_settings(self, monkeypatch):
        monkeypatch.setattr(webdav, "getproxies", dict)
        seen = {}
        monkeypatch.setattr(httpx, "HTTPTransport", lambda **kwargs: seen.update(kwargs))
        webdav._transport_kwargs({"verify": False})
        assert seen == {"verify": False, "socket_options": webdav._keepalive_options()}

    def test_proxy_from_environment_still_works(self, monkeypatch):
        # httpx ignores the proxy settings when it gets its own transport
        monkeypatch.setattr(webdav, "getproxies", lambda: {"https": "http://proxy.example.org"})
        assert webdav._transport_kwargs({"verify": False}) == {"verify": False}


# ---- Credentials only to the door ----


def _token_auth(tmp_path):
    return TokenAuth("secret-token")


def _netrc_auth(tmp_path):
    netrc = tmp_path / "netrc"
    netrc.write_text("machine api.example.org login alice password secret-password\n")
    netrc.chmod(0o600)
    return NetrcAuth(str(netrc), hostname="api.example.org")


def _transfer(client, method, tmp_path, extra_headers=None):
    if method == "upload":
        local = tmp_path / "file.txt"
        local.write_bytes(b"data")
        client.upload(str(local), "/pnfs/data/file.txt", extra_headers=extra_headers)
    else:
        client.download("/pnfs/data/file.txt", str(tmp_path / "out.txt"))


def _done(request):
    return httpx.Response(201 if request.method == "PUT" else 200, content=b"data")


@pytest.mark.parametrize("method", ["upload", "download"])
@pytest.mark.parametrize("make_auth", [_token_auth, _netrc_auth], ids=["token", "netrc"])
class TestCredentialsOnlyToDoor:
    @pytest.mark.parametrize("target", [
        "https://pool.example.org:23512/file.txt?dcache-http-uuid=abc",
        "https://door.example.org:23512/file.txt",  # same host, other port
        "https://pool.example.org/file.txt",
    ])
    def test_not_sent_to_redirect_target(self, method, make_auth, tmp_path, target):
        seen = []

        def handler(request):
            seen.append((str(request.url), request.headers.get("Authorization")))
            if request.url.host == "door.example.org" and request.url.port is None:
                return httpx.Response(307, headers={"Location": target})
            return _done(request)

        _transfer(_client_with_transport(handler, auth=make_auth(tmp_path)), method, tmp_path)
        assert [url for url, _ in seen] == ["https://door.example.org/pnfs/data/file.txt", target]
        assert seen[0][1] is not None
        assert seen[1][1] is None

    def test_sent_again_when_redirected_back_to_door(self, method, make_auth, tmp_path):
        seen = []

        def handler(request):
            seen.append((request.url.path, request.headers.get("Authorization")))
            if request.url.host == "pool.example.org":
                return httpx.Response(307, headers={"Location": "https://door.example.org/again"})
            if request.url.path == "/pnfs/data/file.txt":
                return httpx.Response(307, headers={"Location": "https://pool.example.org/file.txt"})
            return _done(request)

        _transfer(_client_with_transport(handler, auth=make_auth(tmp_path)), method, tmp_path)
        assert [path for path, _ in seen] == ["/pnfs/data/file.txt", "/file.txt", "/again"]
        assert [auth is not None for _, auth in seen] == [True, False, True]


def test_extra_headers_still_sent_to_redirect_target(tmp_path):
    seen = []

    def handler(request):
        seen.append(request.headers)
        if request.url.host == "door.example.org":
            return httpx.Response(307, headers={"Location": "https://pool.example.org/file.txt"})
        return _done(request)

    client = _client_with_transport(handler)
    _transfer(client, "upload", tmp_path, extra_headers={"Content-MD5": "abc"})
    assert seen[1]["Content-MD5"] == "abc"
    assert "Authorization" not in seen[1]


@pytest.mark.parametrize("door, target, same", [
    ("https://door.example.org", "https://door.example.org:443/x", True),
    ("https://door.example.org:443", "https://DOOR.example.org/x", True),
    ("https://door.example.org:2880", "https://door.example.org:2880/x?y=1", True),
    ("https://door.example.org", "https://door.example.org:2880/x", False),
    ("https://door.example.org", "https://pool.example.org/x", False),
    ("https://door.example.org", "http://door.example.org/x", False),
])
def test_origin(door, target, same):
    assert (_origin(door) == _origin(target)) is same


# ---- Debug output (#11) ----


class TestDebugOutput:
    POOL = "https://pool.example.org:23512/data?dcache-http-uuid=s3cret"

    @pytest.fixture(autouse=True)
    def _debug(self, caplog):
        caplog.set_level("DEBUG", logger="ada.webdav")

    def _redirecting(self, answer):
        def handler(request):
            request.read()
            if request.url.host == "door.example.org":
                return httpx.Response(307, headers={"Location": self.POOL})
            return answer(request)
        return _client_with_transport(handler)

    def test_upload(self, tmp_path, caplog):
        _transfer(self._redirecting(_done), "upload", tmp_path)
        messages = [re.sub(r"[\d.]+ (seconds|MB/s)", r"N \1", text) for text in caplog.messages]
        assert messages == [
            "PUT https://door.example.org/pnfs/data/file.txt (4 bytes)",
            "Sent 4 of 4 bytes (100.0%) in N seconds (N MB/s)",
            "Response: HTTP 307 Temporary Redirect",
            "PUT https://pool.example.org:23512/data?<hidden> (4 bytes)",
            "Sent 4 of 4 bytes (100.0%) in N seconds (N MB/s)",
            "Response: HTTP 201 Created",
        ]

    def test_download(self, tmp_path, caplog):
        _transfer(self._redirecting(_done), "download", tmp_path)
        messages = [re.sub(r"[\d.]+ (seconds|MB/s)", r"N \1", text) for text in caplog.messages]
        assert messages == [
            "GET https://door.example.org/pnfs/data/file.txt",
            "Response: HTTP 307 Temporary Redirect",
            "GET https://pool.example.org:23512/data?<hidden>",
            "Response: HTTP 200 OK",
            "Received 4 of 4 bytes (100.0%) in N seconds (N MB/s)",
        ]

    def test_password_in_door_is_hidden(self, tmp_path, caplog):
        client = _client_with_transport(_done, door="https://homer:s3cret@door.example.org")
        _transfer(client, "download", tmp_path)
        assert "s3cret" not in caplog.text

    def test_upload_keeps_content_length(self, tmp_path):
        # Without it, httpx would use chunked transfer encoding.
        seen = []

        def handler(request):
            seen.append((request.headers, request.read()))
            return httpx.Response(201)

        _transfer(_client_with_transport(handler), "upload", tmp_path)
        headers, body = seen[0]
        assert headers["content-length"] == "4"
        assert "transfer-encoding" not in headers
        assert body == b"data"

    def test_hanging_download_shows_the_byte(self, tmp_path, caplog, monkeypatch):
        monkeypatch.setattr(webdav, "PROGRESS_INTERVAL", 0.05)

        def content():
            yield b"x" * 1000
            time.sleep(0.2)
            raise httpx.ReadTimeout("timed out")

        def handler(request):
            return httpx.Response(200, headers={"Content-Length": "4000"}, content=content())

        with pytest.raises(AdaTransferError):
            _transfer(_client_with_transport(handler), "download", tmp_path)
        assert re.search(r"Received 1000 of 4000 bytes \(25.0%\), [\d.]+ MB/s", caplog.text)
        assert "Received 1000 of 4000 bytes (25.0%), no progress in the last" in caplog.text
        assert "Transfer stopped: Received 1000 of 4000 bytes (25.0%) in" in caplog.messages[-1]

    def test_upload_waiting_for_the_answer(self, tmp_path, caplog, monkeypatch):
        monkeypatch.setattr(webdav, "PROGRESS_INTERVAL", 0.05)

        def handler(request):
            request.read()
            time.sleep(0.2)
            return httpx.Response(201)

        _transfer(_client_with_transport(handler), "upload", tmp_path)
        assert "Sent 4 of 4 bytes (100.0%), waiting for dCache's answer" in caplog.text

    def test_upload_counts_only_what_was_sent(self, tmp_path, caplog):
        class Transport(httpx.BaseTransport):  # MockTransport reads everything first
            def handle_request(self, request):
                stream = iter(request.stream)
                next(stream)
                next(stream)  # the first part has been sent now, but not the second
                raise httpx.WriteTimeout("timed out")

        local = tmp_path / "big"
        local.write_bytes(b"x" * 200_000)
        client = _client_with_transport(_done)
        client._client = httpx.Client(transport=Transport())
        with pytest.raises(AdaTransferError):
            client.upload(str(local), "/data/big")
        assert "Transfer stopped: Sent 65536 of 200000 bytes (32.8%)" in caplog.messages[-1]
