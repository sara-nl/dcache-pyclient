"""Tests for ada.tokens module."""

from __future__ import annotations

import base64
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from urllib.parse import quote

import httpx
import pytest

from ada.config import AdaConfig
from ada.exceptions import (
    AdaAuthError,
    AdaSecurityError,
    AdaTokenExpiredError,
    AdaTokenPermissionError,
)
from ada.auth import (
    AuthProvider,
    FoundToken,
    NetrcAuth,
    TokenAuth,
    TokenFileAuth,
    bearer_token_from_env,
    check_ip_caveat,
    decode_jwt,
    decode_jwt_payload,
    decode_macaroon,
    decode_macaroon_raw,
    describe_expiry,
    format_duration,
    get_public_ip,
    is_jwt,
    is_macaroon,
    log_auth,
    read_token_text,
    resolve_auth,
    validate_token,
    ProxyAuth,
)
from tests.unit.test_x509utils import _build_cert, _pem, _seq, _time, TAG_GENERALIZEDTIME


class TestIsJwt:
    def test_valid_jwt_pattern(self, make_jwt_token):
        token = make_jwt_token()
        assert is_jwt(token) is True

    def test_not_jwt(self):
        assert is_jwt("notajwttoken") is False

    def test_macaroon_like(self):
        assert is_jwt("MDAxY2xvY2F0aW9uIG1hY2Fyb29u") is False


class TestIsMacaroon:
    def test_real_macaroon_start(self):
        # base64 of "001clocation macaroon", how dCache macaroons start
        assert is_macaroon("MDAxY2xvY2F0aW9uIG1hY2Fyb29u") is True

    def test_fake_macaroon_fixture(self, make_macaroon_token):
        assert is_macaroon(make_macaroon_token(before="2030-01-01T00:00:00Z")) is True

    def test_jwt_is_not_a_macaroon(self, make_jwt_token):
        assert is_macaroon(make_jwt_token()) is False

    def test_garbage_is_not_a_macaroon(self):
        assert is_macaroon("notatoken") is False

    def test_empty_is_not_a_macaroon(self):
        assert is_macaroon("") is False

    def test_v2_binary_macaroon_is_not_recognized(self):
        # V2 macaroons start with a 0x02 version byte; dCache issues V1.
        token = base64.urlsafe_b64encode(b"\x02\x01\x0fdcache-macaroon").decode()
        assert is_macaroon(token) is False


class TestUnknownTokenFormat:
    """A token that is neither a JWT nor a macaroon gets a clear error,
    instead of being decoded as if it were a macaroon."""

    def test_view_token(self):
        with pytest.raises(AdaAuthError, match="Unrecognized token format"):
            TokenAuth("notatoken").view_token()

    def test_expiry_status(self):
        with pytest.raises(AdaAuthError, match="Unrecognized token format"):
            TokenAuth("notatoken").expiry_status()

    def test_validate_token(self):
        with pytest.raises(AdaAuthError, match="Unrecognized token format"):
            validate_token("notatoken", source="$BEARER_TOKEN")


class TestDecodeJwtPayload:
    def test_valid_token(self, make_jwt_token):
        token = make_jwt_token()
        payload = decode_jwt_payload(token)
        assert "exp" in payload
        assert "sub" in payload
        assert payload["sub"] == "testuser"

    def test_invalid_token(self):
        with pytest.raises(AdaAuthError, match="Invalid JWT"):
            decode_jwt_payload("not.a.validtoken!!!")

    def test_two_parts_only(self):
        with pytest.raises(AdaAuthError, match="3 dot-separated"):
            decode_jwt_payload("only.twoparts")


class TestDecodeJwt:
    def test_timestamps_converted(self, make_jwt_token):
        token = make_jwt_token()
        result = decode_jwt(token)
        # exp should be an ISO string now
        assert isinstance(result["exp"], str)
        assert "T" in result["exp"]


class TestValidateToken:
    def test_valid_token(self, make_jwt_token):
        token = make_jwt_token(exp_offset=3600)
        # Should not raise
        validate_token(token)

    def test_expired_token(self, make_jwt_token):
        token = make_jwt_token(exp_offset=-100)
        with pytest.raises(AdaTokenExpiredError, match="expired"):
            validate_token(token)

    def test_about_to_expire(self, make_jwt_token):
        token = make_jwt_token(exp_offset=30)  # Less than MIN_VALID_TIME (60)
        with pytest.raises(AdaTokenExpiredError, match="will expire"):
            validate_token(token)

    def test_stage_without_permission(self, make_jwt_token):
        token = make_jwt_token(scope="storage.read storage.write")
        with pytest.raises(AdaTokenPermissionError, match="storage.stage"):
            validate_token(token, command="stage")

    def test_stage_with_permission(self, make_jwt_token):
        token = make_jwt_token(scope="storage.read storage.write storage.stage")
        # Should not raise
        validate_token(token, command="stage")

    def test_stage_no_storage_claims(self, make_jwt_token):
        token = make_jwt_token(scope="openid profile email")
        # No storage.* claims = everything allowed
        validate_token(token, command="stage")


class TestDecodeMacaroonRealWorldFormat:
    """Real macaroons (V1 format) are base64url-encoded, often
    unpadded, and each caveat line is prefixed with a hex length and a
    'cid ' tag rather than starting with the caveat name directly —
    e.g. '002ecid before:2026-...Z' instead of 'before:2026-...Z'.
    Found by testing against a real macaroon from dCache."""

    @staticmethod
    def _make_real_style_macaroon(before: str, home: str, activity: str, ip: str) -> str:
        lines = [
            "location dcache-macaroon",
            "0018identifier abcdefgh",
            "0015cid iid:xxxxx",
            f"002ecid before:{before}",
            f"0019cid home:{home}",
            f"0058cid activity:{activity}",
            f"002fcid ip:{ip}",
            "signature deadbeefdeadbeef",
        ]
        text = "\n".join(lines)
        encoded = base64.urlsafe_b64encode(b"001c" + text.encode()).decode()
        return encoded.rstrip("=")  # unpadded, like real macaroons often are

    def test_decodes_unpadded_base64url_with_cid_prefixed_lines(self):
        token = self._make_real_style_macaroon(
            before="2030-01-01T00:00:00.000000000Z",
            home="/users/onno",
            activity="LIST,DOWNLOAD",
            ip="203.0.113.5/32",
        )
        decoded = decode_macaroon(token)
        assert decoded["before"] == "2030-01-01T00:00:00.000000000Z"
        assert decoded["home"] == "/users/onno"
        assert decoded["activity"] == "LIST,DOWNLOAD"
        assert decoded["ip"] == "203.0.113.5/32"

    def test_extracts_location_and_identifier_headers(self):
        token = self._make_real_style_macaroon(
            before="2030-01-01T00:00:00.000000000Z",
            home="/x",
            activity="LIST",
            ip="203.0.113.5",
        )
        decoded = decode_macaroon(token)
        assert decoded["location"] == "dcache-macaroon"
        assert decoded["identifier"] == "abcdefgh"

    def test_does_not_include_a_raw_dump(self):
        token = self._make_real_style_macaroon(
            before="2030-01-01T00:00:00.000000000Z",
            home="/x",
            activity="LIST",
            ip="203.0.113.5",
        )
        assert "raw" not in decode_macaroon(token)

    def test_expiry_status_from_cid_prefixed_line(self):
        before = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600))
        token = self._make_real_style_macaroon(
            before=before, home="/x", activity="LIST", ip="203.0.113.5"
        )
        assert TokenAuth(token).expiry_status().startswith("not expired")


class TestFormatDuration:
    def test_seconds_only(self):
        assert format_duration(45) == "45s"

    def test_minutes_and_seconds(self):
        assert format_duration(125) == "2m 5s"

    def test_hours_minutes_seconds(self):
        assert format_duration(3661) == "1h 1m 1s"

    def test_days(self):
        assert format_duration(90000) == "1d 1h 0s"


class TestDescribeExpiry:
    """describe_expiry() is informational only — it must never raise,
    even for an already-expired token (unlike validate_token())."""

    def test_valid_token(self):
        result = describe_expiry(int(time.time()) + 3600)
        assert result.startswith("not expired, expires in")

    def test_expired_token(self):
        result = describe_expiry(int(time.time()) - 100)
        assert result.startswith("expired")
        assert "ago" in result

    def test_missing_expiry(self):
        assert describe_expiry(None) == "unknown (no expiration field found)"

    def test_long_expired_does_not_raise(self):
        describe_expiry(0)


class TestTokenAuthExpiryStatus:
    def test_valid_jwt(self, make_jwt_token):
        token = make_jwt_token(exp_offset=3600)
        assert TokenAuth(token).expiry_status().startswith("not expired")

    def test_expired_jwt_does_not_raise(self, make_jwt_token):
        token = make_jwt_token(exp_offset=-100)
        assert TokenAuth(token).expiry_status().startswith("expired")

    def test_valid_macaroon(self, make_macaroon_token):
        before = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600))
        token = make_macaroon_token(before=before)
        assert TokenAuth(token).expiry_status().startswith("not expired")

    def test_expired_macaroon_does_not_raise(self, make_macaroon_token):
        before = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 100))
        token = make_macaroon_token(before=before)
        assert TokenAuth(token).expiry_status().startswith("expired")


def _fake_response(text: str, url: str = "https://example.org") -> httpx.Response:
    """Build an httpx.Response with a request attached, so
    raise_for_status() works, the way it does on a real response."""
    return httpx.Response(200, text=text, request=httpx.Request("GET", url))


class TestGetPublicIp:
    def test_returns_first_successful_result(self):
        with patch("ada.auth.httpx.get", return_value=_fake_response("203.0.113.5")) as mock_get:
            assert get_public_ip(4) == "203.0.113.5"
            mock_get.assert_called_once()

    def test_falls_through_to_next_service_on_error(self):
        def side_effect(url, timeout=None):
            if "ipify" in url:
                raise httpx.ConnectError("boom")
            return _fake_response("203.0.113.9", url)

        with patch("ada.auth.httpx.get", side_effect=side_effect):
            assert get_public_ip(4) == "203.0.113.9"

    def test_returns_none_when_all_services_fail(self):
        with patch("ada.auth.httpx.get", side_effect=httpx.ConnectError("boom")):
            assert get_public_ip(4) is None

    def test_ignores_wrong_address_family(self):
        # If a service unexpectedly returns an IPv6 address for an
        # IPv4 lookup, it must not be accepted as a match.
        with patch("ada.auth.httpx.get", return_value=_fake_response("2001:db8::1")):
            assert get_public_ip(4) is None


class TestIpCaveatStatus:
    def test_jwt_has_no_ip_caveat_status(self, make_jwt_token):
        assert TokenAuth(make_jwt_token()).ip_caveat_status() is None

    def test_macaroon_without_ip(self, make_macaroon_token):
        status = TokenAuth(make_macaroon_token(before="2099-01-01T00:00:00.000Z")).ip_caveat_status()
        assert "empty. Warning" in status

    def test_macaroon_with_ip(self, make_macaroon_token):
        token = make_macaroon_token(before="2099-01-01T00:00:00.000Z", ip="203.0.113.0/24")
        with patch("ada.auth.check_ip_caveat", return_value="ok") as check:
            assert TokenAuth(token).ip_caveat_status() == "ok"
        check.assert_called_once_with("203.0.113.0/24")

    def test_unknown_token_format(self):
        with pytest.raises(AdaAuthError, match="Unrecognized token format"):
            TokenAuth("notatoken").ip_caveat_status()

    def test_non_token_auth_has_no_ip_caveat_status(self):
        class _NoTokenAuth(AuthProvider):
            def headers(self):
                return {}

            def method_name(self):
                return "none"

        assert _NoTokenAuth().ip_caveat_status() is None


def _macaroon(*caveats: str) -> str:
    """A macaroon with these caveats, in this order, in dCache's V1 format."""
    packets = ["location test-macaroon", "identifier abcdefgh",
               *(f"cid {caveat}" for caveat in caveats), "signature 0123456789abcdef"]
    text = "".join(f"{len(packet) + 5:04x}{packet}\n" for packet in packets)
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def _before(seconds: int) -> str:
    return time.strftime("before:%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + seconds))


class TestMacaroonSignature:
    """The signature is hidden, but not caveats with that word in them (#126)."""

    @pytest.mark.parametrize("path", [
        "/data/signature",
        "/data/Signatures/file",
        "/data/signature file",
        "/signature 1/file",
    ])
    def test_caveat_containing_signature_is_shown(self, path):
        token = _macaroon(f"path:{path}", "activity:LIST")
        assert decode_macaroon(token)["path"] == path
        assert "0123456789abcdef" not in decode_macaroon_raw(token)

    @pytest.mark.parametrize("signature", [
        b"A" * 32,
        b"A" * 10 + b"\n" + b"A" * 21,
        b"A" * 10 + b"\r\x0b\x00\xff" + b"A" * 18,
        b"\n" + b"A" * 30 + b"\n",
    ])
    def test_binary_signature_is_hidden_completely(self, signature):
        """A real signature is binary, and may contain newlines."""
        packets = b"0016location example\n0014cid path:/data\n002fsignature "
        token = base64.urlsafe_b64encode(packets + signature + b"\n").decode()
        assert decode_macaroon_raw(token) == "location example\n0014cid path:/data"


class TestRepeatedCaveats:
    """A macaroon can have several caveats of a kind; dCache applies them all (#118)."""

    @pytest.mark.parametrize("name, values", [
        ("before", ["2030-12-31T23:59:59Z", "2030-12-10T12:00:00Z"]),
        ("ip", ["203.0.113.0/24", "203.0.113.5"]),
        ("activity", ["DOWNLOAD,LIST,STAGE", "DOWNLOAD,LIST"]),
        ("path", ["/users/onno", "/project"]),
    ])
    def test_all_shown_in_order(self, name, values):
        token = _macaroon("iid:xxxxx", *(f"{name}:{value}" for value in values))
        assert TokenAuth(token).token_properties() == [
            ("location", "test-macaroon"), ("identifier", "abcdefgh"), ("iid", "xxxxx"),
            *((name, value) for value in values),
        ]
        # The dict of the public API can hold only one.
        assert TokenAuth(token).view_token()[name] == values[0]

    @pytest.mark.parametrize("offsets", [(7200, -3600), (-3600, 7200), (7200, -3600, 9000)])
    def test_earliest_expiry_counts(self, offsets):
        auth = TokenAuth(_macaroon(*map(_before, offsets)))
        assert auth.expiry_status().startswith("expired 1h")
        with pytest.raises(AdaTokenExpiredError):
            auth.validate()

    def test_time_in_a_path_is_not_an_expiry(self):
        token = _macaroon(_before(7200), "path:/data/before:2020-01-01T00:00:00Z")
        TokenAuth(token).validate()

    @pytest.mark.parametrize("caveats, allowed", [
        ([], True),
        (["activity:LIST,STAGE"], True),
        (["activity:DOWNLOAD,LIST,STAGE", "activity:LIST,STAGE"], True),
        (["activity:DOWNLOAD,LIST,STAGE", "activity:DOWNLOAD,LIST"], False),
        (["activity:DOWNLOAD,LIST", "path:/data/STAGE"], False),
        (["path:/data/activity:LIST"], True),
    ])
    def test_stage_needs_every_activity_caveat(self, caveats, allowed):
        auth = TokenAuth(_macaroon(_before(7200), *caveats))
        if allowed:
            auth.validate(command="stage")
        else:
            with pytest.raises(AdaTokenPermissionError, match="STAGE activity"):
                auth.validate(command="stage")

    @pytest.mark.parametrize("ips, expected", [
        (["203.0.113.0/24", "203.0.113.5"], "IPv4 (203.0.113.5) matches."),
        (["203.0.113.0/24", "10.0.0.0/8"], "IPv4 (203.0.113.5) does not match 10.0.0.0/8."),
        (["10.0.0.0/8", "203.0.113.0/24"], "IPv4 (203.0.113.5) does not match 10.0.0.0/8."),
        (["10.0.0.0/8", "192.0.2.1"],
         "IPv4 (203.0.113.5) does not match 10.0.0.0/8 and 192.0.2.1."),
    ])
    def test_ip_must_match_every_caveat(self, ips, expected):
        token = _macaroon(*(f"ip:{ip}" for ip in ips))
        with patch("ada.auth.get_public_ip", side_effect=lambda v: "203.0.113.5" if v == 4 else None):
            assert TokenAuth(token).ip_caveat_status() == expected


class TestCheckIpCaveat:
    def test_empty_caveat(self):
        assert "empty. Warning" in check_ip_caveat("")

    def test_unparseable_caveat(self):
        assert "could not parse" in check_ip_caveat("not-an-ip")

    def test_matching_ipv4(self):
        with patch("ada.auth.get_public_ip", side_effect=lambda v: "203.0.113.5" if v == 4 else None):
            result = check_ip_caveat("203.0.113.0/24")
        assert "IPv4 (203.0.113.5) matches" in result

    def test_non_matching_ipv4(self):
        with patch("ada.auth.get_public_ip", side_effect=lambda v: "198.51.100.5" if v == 4 else None):
            result = check_ip_caveat("203.0.113.0/24")
        assert "IPv4 (198.51.100.5) does not match" in result

    def test_ip_undeterminable(self):
        with patch("ada.auth.get_public_ip", return_value=None):
            assert "could not determine" in check_ip_caveat("203.0.113.0/24")

    def test_comma_separated_networks(self):
        with patch("ada.auth.get_public_ip", side_effect=lambda v: "203.0.113.5" if v == 4 else None):
            result = check_ip_caveat("10.0.0.0/8,203.0.113.0/24")
        assert "matches" in result
class TestProxyAuthValidate:
    """ProxyAuth.validate() must check both the X.509 certificate's own
    expiry and (if present) the VOMS attribute certificate's separate
    validity period, since a VOMS server can expire attributes/roles
    independently of the certificate lifetime.
    """

    def _write_proxy(self, tmp_path, *der_certs: bytes) -> str:
        proxyfile = tmp_path / "proxy.pem"
        proxyfile.write_text(_pem(list(der_certs)))
        return str(proxyfile)

    def test_valid_proxy_no_voms(self, tmp_path):
        now = datetime.now(timezone.utc)
        cert = _build_cert(now - timedelta(hours=1), now + timedelta(hours=5))
        proxyfile = self._write_proxy(tmp_path, cert)
        # Should not raise
        ProxyAuth(proxyfile=proxyfile, igtf=False).validate()

    def test_expired_certificate(self, tmp_path):
        now = datetime.now(timezone.utc)
        cert = _build_cert(now - timedelta(hours=2), now - timedelta(hours=1))
        proxyfile = self._write_proxy(tmp_path, cert)
        with pytest.raises(AdaTokenExpiredError, match="certificate in proxy"):
            ProxyAuth(proxyfile=proxyfile, igtf=False).validate()

    def test_valid_proxy_with_voms_both_ok(self, tmp_path):
        now = datetime.now(timezone.utc)
        voms_ac = _seq(
            _time(TAG_GENERALIZEDTIME, now - timedelta(hours=1)),
            _time(TAG_GENERALIZEDTIME, now + timedelta(hours=5)),
        )
        cert = _build_cert(
            now - timedelta(hours=1), now + timedelta(hours=5), voms_ext_content=voms_ac
        )
        proxyfile = self._write_proxy(tmp_path, cert)
        # Should not raise
        ProxyAuth(proxyfile=proxyfile, igtf=False).validate()

    def test_voms_attributes_expired_before_certificate(self, tmp_path):
        """The certificate is still valid, but the VOMS attributes (FQAN/
        role) have already expired -- this is the case a plain X.509
        expiry check would miss.
        """
        now = datetime.now(timezone.utc)
        voms_ac = _seq(
            _time(TAG_GENERALIZEDTIME, now - timedelta(hours=2)),
            _time(TAG_GENERALIZEDTIME, now - timedelta(minutes=5)),
        )
        cert = _build_cert(
            now - timedelta(hours=1), now + timedelta(hours=5), voms_ext_content=voms_ac
        )
        proxyfile = self._write_proxy(tmp_path, cert)
        with pytest.raises(AdaTokenExpiredError, match="VOMS attributes in proxy"):
            ProxyAuth(proxyfile=proxyfile, igtf=False).validate()

    def test_voms_attributes_about_to_expire(self, tmp_path):
        now = datetime.now(timezone.utc)
        voms_ac = _seq(
            _time(TAG_GENERALIZEDTIME, now - timedelta(hours=1)),
            _time(TAG_GENERALIZEDTIME, now + timedelta(seconds=30)),  # < MIN_VALID_TIME
        )
        cert = _build_cert(
            now - timedelta(hours=1), now + timedelta(hours=5), voms_ext_content=voms_ac
        )
        proxyfile = self._write_proxy(tmp_path, cert)
        with pytest.raises(AdaTokenExpiredError, match="VOMS attributes in proxy"):
            ProxyAuth(proxyfile=proxyfile, igtf=False).validate()

    def test_chain_uses_earliest_certificate_expiry(self, tmp_path):
        """The proxy file's chain may contain multiple certificates
        (e.g. the leaf proxy cert plus the signing user cert); the
        effective certificate expiry is the earliest of the chain.
        """
        now = datetime.now(timezone.utc)
        leaf = _build_cert(now - timedelta(hours=1), now + timedelta(minutes=30))
        signer = _build_cert(now - timedelta(days=30), now + timedelta(days=300))
        proxyfile = self._write_proxy(tmp_path, leaf, signer)
        # Should not raise (30 min > MIN_VALID_TIME margin)
        ProxyAuth(proxyfile=proxyfile, igtf=False).validate()

        leaf_expiring_soon = _build_cert(now - timedelta(hours=1), now + timedelta(seconds=30))
        proxyfile2 = self._write_proxy(tmp_path, leaf_expiring_soon, signer)
        with pytest.raises(AdaTokenExpiredError, match="certificate in proxy"):
            ProxyAuth(proxyfile=proxyfile2, igtf=False).validate()

    def test_no_certificates_in_file(self, tmp_path):
        proxyfile = tmp_path / "empty.pem"
        proxyfile.write_text("not a certificate")
        with pytest.raises(AdaAuthError, match="No certificates found"):
            ProxyAuth(proxyfile=str(proxyfile), igtf=False).validate()


class TestResolveAuthNothingSpecified:
    def test_lists_the_authentication_methods(self, monkeypatch):
        for var in ("BEARER_TOKEN", "ada_tokenfile", "ada_tokenclient", "ada_netrcfile"):
            monkeypatch.delenv(var, raising=False)
        with pytest.raises(AdaAuthError) as exc_info:
            resolve_auth()
        message = str(exc_info.value)
        assert message.startswith("No authentication method specified")
        for option in ("--tokenfile", "$BEARER_TOKEN", "--tokenclient", "--netrc", "--proxy"):
            assert option in message


EMPTY_BEARER_TOKENS = ["", "   ", "\n", "\t \n"]


class TestEmptyBearerToken:
    """An empty $BEARER_TOKEN is refused, not ignored (#102)."""

    @pytest.fixture
    def netrcfile(self, tmp_path):
        path = tmp_path / "netrc"
        path.write_text("machine dcache.example.org login user password secret\n")
        path.chmod(0o600)
        return str(path)

    @pytest.mark.parametrize("value", EMPTY_BEARER_TOKENS)
    def test_refused_without_other_method(self, monkeypatch, value):
        monkeypatch.setenv("BEARER_TOKEN", value)
        with pytest.raises(AdaAuthError, match=r"\$BEARER_TOKEN is set, but empty"):
            resolve_auth()

    @pytest.mark.parametrize("value", EMPTY_BEARER_TOKENS)
    def test_no_fallback_to_environment_or_config(self, monkeypatch, netrcfile, value):
        # Silently using another method could mean a token with other permissions.
        monkeypatch.setenv("BEARER_TOKEN", value)
        monkeypatch.setenv("ada_netrcfile", netrcfile)
        config = AdaConfig(netrcfile=netrcfile)
        with pytest.raises(AdaAuthError, match=r"\$BEARER_TOKEN is set, but empty"):
            resolve_auth(config=config)

    def test_explicit_arguments_still_win(self, monkeypatch, netrcfile):
        monkeypatch.setenv("BEARER_TOKEN", "")
        assert isinstance(resolve_auth(token="tok"), TokenAuth)
        assert isinstance(resolve_auth(netrc=netrcfile), NetrcAuth)

    def test_unset_is_not_an_error(self, monkeypatch, netrcfile):
        monkeypatch.delenv("BEARER_TOKEN", raising=False)
        monkeypatch.delenv("ada_tokenfile", raising=False)
        monkeypatch.delenv("ada_tokenclient", raising=False)
        monkeypatch.setenv("ada_netrcfile", netrcfile)
        assert isinstance(resolve_auth(), NetrcAuth)

    def test_token_is_used(self, monkeypatch):
        monkeypatch.setenv("BEARER_TOKEN", "tok")
        auth = resolve_auth()
        assert isinstance(auth, TokenAuth)
        assert auth.token == "tok"
        assert auth.source == "$BEARER_TOKEN"

    @pytest.mark.parametrize("value", EMPTY_BEARER_TOKENS)
    def test_required_and_empty(self, monkeypatch, value):
        monkeypatch.setenv("BEARER_TOKEN", value)
        with pytest.raises(AdaAuthError, match=r"\$BEARER_TOKEN is set, but empty"):
            bearer_token_from_env(required=True)

    def test_required_and_unset(self, monkeypatch):
        monkeypatch.delenv("BEARER_TOKEN", raising=False)
        with pytest.raises(AdaAuthError, match=r"--token was specified, but .* is not set"):
            bearer_token_from_env(required=True)


class TestTokenFileAuthChecks:
    """What ADA checks before it uses a tokenfile (#103)."""

    @pytest.mark.parametrize("mode", [0o600, 0o644])
    @pytest.mark.parametrize("content", [b"# Title\n\nSome text.\n", b"\xff\xfe\x00"])
    def test_file_without_token(self, tmp_path, content, mode):
        # Such a file may be readable by others: don't advise a chmod.
        path = tmp_path / "README.md"
        path.write_bytes(content)
        path.chmod(mode)
        with pytest.raises(AdaAuthError, match="No token found in file '.*README.md'"):
            TokenFileAuth(str(path))

    @pytest.mark.parametrize("mode", [0o604, 0o602])
    @pytest.mark.parametrize("template", ["{}\n", "[x]\nbearer_token = {}\n"])
    def test_token_that_others_can_read_or_change(self, tmp_path, make_jwt_token, template, mode):
        path = tmp_path / "token.conf"
        path.write_text(template.format(make_jwt_token()))
        path.chmod(mode)
        with pytest.raises(AdaSecurityError, match="Fix with: chmod"):
            TokenFileAuth(str(path))

    def test_missing_file(self, tmp_path):
        with pytest.raises(FileNotFoundError, match="does not exist"):
            TokenFileAuth(str(tmp_path / "nope.conf"))


class TestReadTokenText:
    """One parser for tokenfiles, links and bare tokens (#149)."""

    DOOR = "https://door.example.org:2880"

    @staticmethod
    def _remote(name, token, door=None):
        url = f"url = {door}/\n" if door else ""
        return f"[{name}]\ntype = webdav\n{url}vendor = other\nbearer_token = {token}\n\n"

    def test_rclone_config(self):
        token = _macaroon("path:/data")
        found = read_token_text(self._remote("one", token, self.DOOR), "the input")
        assert found == FoundToken(token, self.DOOR, "one")
        assert token not in repr(found)

    def test_bare_token(self):
        token = _macaroon("path:/data")
        assert read_token_text(f"\n  {token}  \n", "the input") == FoundToken(token)

    def test_link(self):
        token = _macaroon("path:/data")
        link = f"{self.DOOR}/data?authz={quote(token, safe='')}\n"
        assert read_token_text(link, "the input") == FoundToken(token, self.DOOR)
        with pytest.raises(AdaAuthError, match="No token found"):
            read_token_text(link, "the input", links=False)

    @pytest.mark.parametrize("text, message", [
        ("", "No token found in the input"),
        ("  \n\n", "No token found in the input"),
        ("[share]\nbearer_token =\n", "bearer_token in the input is empty"),
        ("https://door.example.org/data?other=1", "No token found in the input"),
        ("[share]\nbearer_token_command = cat token\n", "No token found in the input"),
    ])
    def test_no_token(self, text, message):
        with pytest.raises(AdaAuthError, match=message):
            read_token_text(text, "the input")

    @pytest.mark.parametrize("other_first", [True, False])
    @pytest.mark.parametrize("other", [
        "[other]\nurl = https://other.example.org\n\n",
        "[other]\nurl = https://other.example.org\nbearer_token =\n\n",
    ])
    def test_door_of_the_same_remote(self, other, other_first):
        token = _macaroon("path:/data")
        for door in (self.DOOR, None):
            remotes = [self._remote("one", token, door), other]
            text = "".join(reversed(remotes) if other_first else remotes)
            assert read_token_text(text, "the input") == FoundToken(token, door, "one")

    def test_two_remotes(self, make_jwt_token):
        text = self._remote("one", _macaroon("path:/data")) + self._remote("two", make_jwt_token())
        with pytest.raises(AdaAuthError) as excinfo:
            read_token_text(text, "file 'rclone.conf'")
        assert str(excinfo.value) == (
            "File 'rclone.conf' contains 2 tokens (remotes: one, two). ADA doesn't "
            "know which one to use. Give a file with only one token."
        )

    @pytest.mark.parametrize("names, expected", [
        (["one", "one"], "contains 2 tokens, all for remote 'one'. ADA"),
        (["one", "one", "two"], r"contains 3 tokens \(remotes: one, one, two\). ADA"),
    ])
    def test_same_remote_twice(self, names, expected):
        text = "".join(self._remote(name, _macaroon("path:/data")) for name in names)
        with pytest.raises(AdaAuthError, match=expected):
            read_token_text(text, "the input")

    @pytest.mark.parametrize("template", ["{0}\n{1}\n", "bearer_token = {0}\nbearer_token = {1}\n"])
    def test_two_tokens_without_remotes(self, make_jwt_token, template):
        text = template.format(_macaroon("path:/data"), make_jwt_token())
        with pytest.raises(AdaAuthError, match="The input contains 2 tokens. ADA"):
            read_token_text(text, "the input")

    def test_other_text_after_the_token(self):
        token = _macaroon("path:/data")
        text = f"{token}\ndcache.example.org\nhttps://door.example.org/\n"
        assert read_token_text(text, "the input") == FoundToken(token)

    @pytest.mark.parametrize("mode, error", [
        (0o600, AdaAuthError), (0o644, AdaSecurityError)])
    def test_tokenfile_with_two_tokens(self, tmp_path, mode, error):
        path = tmp_path / "rclone.conf"
        path.write_text(self._remote("one", _macaroon("path:/a")) + self._remote("two", _macaroon("path:/b")))
        path.chmod(mode)
        with pytest.raises(error):
            TokenFileAuth(str(path))


class TestLogAuth:
    """Which credentials are used, without the credentials themselves (#11)."""

    def _log(self, auth, caplog):
        caplog.set_level("DEBUG", logger="ada.auth")
        log_auth(auth)
        return caplog.messages

    def test_macaroon(self, caplog):
        token = _macaroon(_before(-7200), "activity:DOWNLOAD,LIST")
        messages = self._log(TokenAuth(token, source="$BEARER_TOKEN"), caplog)
        assert messages[0] == "Authentication: token ($BEARER_TOKEN)"
        assert messages[1].startswith("The token is a macaroon (expired 2h")
        assert messages[1].endswith("activity: DOWNLOAD,LIST")
        assert token not in caplog.text

    def test_oidc_token_without_personal_claims(self, make_jwt_token, caplog):
        token = make_jwt_token(scope="storage.read:/")
        messages = self._log(TokenAuth(token), caplog)
        assert "The token is an OIDC token (not expired" in messages[1]
        assert "scope: storage.read:/" in messages[1]
        assert "testuser" not in caplog.text
        assert token not in caplog.text

    def test_netrc(self, tmp_path, caplog):
        netrc = tmp_path / "netrc"
        netrc.write_text("default login alice password s3cret\n")
        netrc.chmod(0o600)
        assert self._log(NetrcAuth(str(netrc)), caplog) == [f"Authentication: netrc ({netrc})"]

    def test_unknown_token(self, caplog):
        assert self._log(TokenAuth("not-a-token"), caplog) == ["Authentication: token (direct)"]
