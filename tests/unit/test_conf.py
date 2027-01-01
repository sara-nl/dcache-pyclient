"""Tests for ada.config module."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from ada.client import AdaClient
from ada.config import AdaConfig, load_config, _default_config_paths, _load_config_file
from ada.exceptions import AdaAPIAddressError, AdaConfigError


class TestAdaConfig:
    def test_validate_valid_api(self):
        config = AdaConfig(api="https://host.example.com/api/v1")
        config.validate()
        assert config.api == "https://host.example.com/api/v1"

    def test_validate_strips_trailing_slash(self):
        config = AdaConfig(api="https://host.example.com/api/v1/")
        config.validate()
        assert config.api == "https://host.example.com/api/v1"

    @pytest.mark.parametrize("path", ["/api/v1", "/api/v2/", "/proxy/api/v1"])
    def test_validate_accepts_api_path(self, path):
        AdaConfig(api=f"https://dcache.example.org:3880{path}").validate()

    @pytest.mark.parametrize("path", [
        "", "/", "/api", "/api/v", "/api/v3", "/api/v1/namespace", "/proxy"])
    def test_validate_rejects_other_path(self, path):
        with pytest.raises(AdaAPIAddressError) as exc_info:
            AdaConfig(api=f"https://dcache.example.org:3880{path}").validate()
        assert "doesn't end with /api/v1 or /api/v2" in str(exc_info.value)

    def test_validate_rejects_http(self):
        config = AdaConfig(api="http://insecure.example.com/api/v1")
        with pytest.raises(AdaConfigError, match="https://"):
            config.validate()


class TestLoadConfigFile:
    def test_load_key_value(self, tmp_path):
        conf_file = tmp_path / "ada.conf"
        conf_file.write_text("api=https://test.example.com/api/v1\ndebug=true\n")
        os.chmod(conf_file, 0o600)

        config = AdaConfig()
        _load_config_file(config, conf_file)
        assert config.api == "https://test.example.com/api/v1"
        assert config.debug is True

    def test_skip_comments(self, tmp_path):
        conf_file = tmp_path / "ada.conf"
        conf_file.write_text("# comment\napi=https://host/api/v1\n")
        os.chmod(conf_file, 0o600)

        config = AdaConfig()
        _load_config_file(config, conf_file)
        assert config.api == "https://host/api/v1"

    def test_skip_bash_arrays(self, tmp_path):
        conf_file = tmp_path / "ada.conf"
        conf_file.write_text(
            "api=https://host/api/v1\n"
            "curl_options_common=(\n"
            "  -H \"accept: application/json\"\n"
            ")\n"
        )
        os.chmod(conf_file, 0o600)

        config = AdaConfig()
        _load_config_file(config, conf_file)
        assert config.api == "https://host/api/v1"

    def test_quoted_values(self, tmp_path):
        conf_file = tmp_path / "ada.conf"
        conf_file.write_text('api="https://host/api/v1"\n')
        os.chmod(conf_file, 0o600)

        config = AdaConfig()
        _load_config_file(config, conf_file)
        assert config.api == "https://host/api/v1"


class TestLoadConfig:
    def test_env_var_override(self, tmp_path, monkeypatch):
        conf_file = tmp_path / "ada.conf"
        conf_file.write_text("api=https://from-file/api/v1\n")
        os.chmod(conf_file, 0o600)

        monkeypatch.setenv("ada_api", "https://from-env/api/v1")

        config = load_config(paths=[str(conf_file)])
        assert config.api == "https://from-env/api/v1"

    def test_missing_files_ignored(self):
        config = load_config(paths=["/nonexistent/path/ada.conf"])
        assert config.api == ""


class TestConfigCascade:
    """Full file+env precedence chain:

        env vars <- ~/.ada/ada.conf <- /etc/ada.conf <- bundled default

    ``paths`` is always given highest-precedence first, matching
    ``_default_config_paths()``.
    """

    def test_files_cascade_lowest_precedence_first(self, tmp_path):
        """A higher-precedence file only overrides the keys it sets;
        anything it leaves unset falls through to a lower-precedence file."""
        bundled = tmp_path / "bundled.conf"
        bundled.write_text(
            "api=https://bundled.example.org/api/v1\n"
            "igtf=false\n"
            "channel_timeout=100\n"
        )
        system = tmp_path / "system.conf"
        system.write_text("api=https://system.example.org/api/v1\ndebug=true\n")
        user = tmp_path / "user.conf"
        user.write_text("tokenfile=/home/user/token\n")
        for f in (bundled, system, user):
            os.chmod(f, 0o600)

        config = load_config(paths=[str(user), str(system), str(bundled)])

        assert config.api == "https://system.example.org/api/v1"  # system > bundled; user doesn't set it
        assert config.igtf is False  # only bundled sets it
        assert config.channel_timeout == 100  # only bundled sets it
        assert config.debug is True  # only system sets it
        assert config.tokenfile == "/home/user/token"  # only user sets it

    def test_higher_precedence_file_wins_on_conflict(self, tmp_path):
        low = tmp_path / "low.conf"
        low.write_text("api=https://low.example.org/api/v1\n")
        high = tmp_path / "high.conf"
        high.write_text("api=https://high.example.org/api/v1\n")
        for f in (low, high):
            os.chmod(f, 0o600)

        config = load_config(paths=[str(high), str(low)])
        assert config.api == "https://high.example.org/api/v1"

    def test_missing_file_in_chain_is_skipped(self, tmp_path):
        existing = tmp_path / "existing.conf"
        existing.write_text("api=https://existing.example.org/api/v1\n")
        os.chmod(existing, 0o600)

        config = load_config(paths=[str(tmp_path / "missing.conf"), str(existing)])
        assert config.api == "https://existing.example.org/api/v1"

    def test_env_var_overrides_all_files(self, tmp_path, monkeypatch):
        bundled = tmp_path / "bundled.conf"
        bundled.write_text("api=https://bundled.example.org/api/v1\n")
        system = tmp_path / "system.conf"
        system.write_text("api=https://system.example.org/api/v1\n")
        user = tmp_path / "user.conf"
        user.write_text("api=https://user.example.org/api/v1\n")
        for f in (bundled, system, user):
            os.chmod(f, 0o600)
        monkeypatch.setenv("ada_api", "https://env.example.org/api/v1")

        config = load_config(paths=[str(user), str(system), str(bundled)])
        assert config.api == "https://env.example.org/api/v1"

    def test_env_var_only_overrides_the_key_it_sets(self, tmp_path, monkeypatch):
        conf = tmp_path / "ada.conf"
        conf.write_text("api=https://file.example.org/api/v1\ntokenfile=/from/file\n")
        os.chmod(conf, 0o600)
        monkeypatch.setenv("ada_tokenfile", "/from/env")

        config = load_config(paths=[str(conf)])
        assert config.api == "https://file.example.org/api/v1"  # untouched by env
        assert config.tokenfile == "/from/env"


class TestDefaultConfigPaths:
    def test_order_matches_documented_precedence(self):
        """~/.ada/ada.conf > /etc/ada.conf > bundled <package>/etc/ada.conf."""
        paths = _default_config_paths()
        assert paths[0] == "~/.ada/ada.conf"
        assert paths[1] == "/etc/ada.conf"
        assert paths[2].endswith("/etc/ada.conf")
        assert paths[2] not in ("~/.ada/ada.conf", "/etc/ada.conf")


class TestBundledConfig:
    def test_sets_no_api_or_auth(self):
        """The bundled ada.conf only has examples, no active values (#78).

        A placeholder like ``tokenfile=/path/to/token`` would be used when
        nothing else is configured, giving a confusing "file does not
        exist" error instead of "no authentication method specified".
        """
        # Parse the file directly: load_config() also checks the file's
        # permissions, which depend on where the package is installed.
        config = AdaConfig()
        _load_config_file(config, Path(_default_config_paths()[2]))
        assert config.api == ""
        assert config.tokenfile is None
        assert config.tokenclient is None
        assert config.netrcfile is None
        assert config.macaroon_ip is None
        assert config.trusted_doors == []


class TestMacaroonIp:
    def test_from_config_file(self, tmp_path, monkeypatch):
        monkeypatch.delenv("ada_macaroon_ip", raising=False)
        conf = tmp_path / "ada.conf"
        conf.write_text("macaroon_ip=192.0.2.0/24,2001:db8::/32\n")
        os.chmod(conf, 0o600)
        assert load_config(paths=[str(conf)]).macaroon_ip == "192.0.2.0/24,2001:db8::/32"

    def test_env_overrides_file(self, tmp_path, monkeypatch):
        conf = tmp_path / "ada.conf"
        conf.write_text("macaroon_ip=192.0.2.0/24\n")
        os.chmod(conf, 0o600)
        monkeypatch.setenv("ada_macaroon_ip", "198.51.100.0/24")
        assert load_config(paths=[str(conf)]).macaroon_ip == "198.51.100.0/24"


class TestTrustedDoors:
    @pytest.fixture
    def conf(self, tmp_path, monkeypatch):
        monkeypatch.delenv("ada_trusted_doors", raising=False)
        path = tmp_path / "ada.conf"
        path.touch(0o600)
        return path

    @pytest.mark.parametrize("value, expected", [
        ("webdav.example.org", ["webdav.example.org"]),
        ("WebDAV.example.org, door2.example.org,", ["webdav.example.org", "door2.example.org"]),
        ("", []),
    ])
    def test_from_config_file(self, conf, make_jwt_token, value, expected):
        conf.write_text(f"trusted_doors={value}\n")
        with AdaClient(api="https://dcache.example.org:3880/api/v1", token=make_jwt_token(),
                       config_paths=[str(conf)]) as client:
            assert client.config.trusted_doors == expected
            assert client._api.trusted_doors == tuple(expected)

    def test_env_overrides_file(self, conf, monkeypatch):
        conf.write_text("trusted_doors=webdav.example.org\n")
        monkeypatch.setenv("ada_trusted_doors", "other.example.org")
        assert load_config(paths=[str(conf)]).trusted_doors == ["other.example.org"]

    @pytest.mark.parametrize("value", [
        "https://webdav.example.org", "webdav.example.org:2880", "a.example.org b.example.org",
        "*.example.org",
    ])
    def test_only_host_names(self, conf, monkeypatch, value):
        conf.write_text(f"trusted_doors={value}\n")
        with pytest.raises(AdaConfigError, match="trusted_doors in ada.conf must be"):
            load_config(paths=[str(conf)])
        conf.write_text("")
        monkeypatch.setenv("ada_trusted_doors", value)
        with pytest.raises(AdaConfigError, match=r"\$ada_trusted_doors must be"):
            load_config(paths=[str(conf)])


class TestUploadStallTimeout:
    @pytest.fixture
    def conf(self, tmp_path, monkeypatch):
        monkeypatch.delenv("ada_upload_stall_timeout", raising=False)
        path = tmp_path / "ada.conf"
        path.touch(0o600)
        return path

    @pytest.mark.parametrize("in_file, in_env, expected", [
        (None, None, None), ("600", None, 600), ("600", "900", 900),
    ])
    def test_reaches_the_webdav_client(
            self, conf, monkeypatch, make_jwt_token, in_file, in_env, expected):
        if in_file:
            conf.write_text(f"upload_stall_timeout={in_file}\n")
        if in_env:
            monkeypatch.setenv("ada_upload_stall_timeout", in_env)
        with AdaClient(api="https://dcache.example.org:3880/api/v1", token=make_jwt_token(),
                       config_paths=[str(conf)]) as client:
            assert client.config.upload_stall_timeout == expected
            webdav_client = client.transfer._webdav_client("https://door.example.org", False)
            assert webdav_client.upload_stall_timeout == (expected or 240)

    @pytest.mark.parametrize("value", ["0", "-5", "4m", "1.5"])
    def test_refuses_invalid_value(self, conf, monkeypatch, value):
        conf.write_text(f"upload_stall_timeout={value}\n")
        with pytest.raises(AdaConfigError, match=f"in ada.conf must be .* Got: '{value}'"):
            load_config([str(conf)])
        conf.write_text("")
        monkeypatch.setenv("ada_upload_stall_timeout", value)
        with pytest.raises(AdaConfigError, match=r"\$ada_upload_stall_timeout must be"):
            load_config([str(conf)])
