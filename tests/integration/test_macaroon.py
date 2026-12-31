"""Integration tests for getmacaroon and revokemacaroon (library and CLI).

A macaroon can't be obtained with a macaroon, so these tests need another
authentication method in the target environment file: ``netrcfile`` (a
netrc file with an entry for the API host, and one for the WebDAV door if
that needs other credentials) or ``tokenclient`` (an oidc-agent account).
Without one, the tests are skipped.

The revocation tests revoke a few short-lived macaroons per run. dCache
limits how many macaroons a user can revoke (by default 100), but a
revoked macaroon no longer counts once it would have expired anyway.
The tests skip if the dCache instance doesn't support revocation.

> pytest tests/integration/test_macaroon.py --target-env tests/env_test.json -v -rs
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import time
import uuid

import pytest

from ada.auth import TokenAuth, decode_macaroon, is_macaroon
from ada.client import AdaClient
from ada.exceptions import AdaAPIError, AdaAuthenticationError, AdaAuthError, AdaPathError
from ada.models import MacaroonRevocation


@pytest.fixture
def non_macaroon_auth(target_env):
    """Authentication that may obtain a macaroon, as AdaClient kwargs and CLI args."""
    if target_env.get("netrcfile"):
        netrc = os.path.expanduser(target_env["netrcfile"])
        return {"netrc": netrc}, ["--netrcfile", netrc]
    if target_env.get("tokenclient"):
        client = target_env["tokenclient"]
        return {"tokenclient": client}, ["--tokenclient", client]
    pytest.skip(
        "Set 'netrcfile' or 'tokenclient' in the target environment file: "
        "a macaroon can't be used to obtain a macaroon."
    )


@pytest.fixture
def testdir_path(target_env):
    return f"{target_env['homedir']}/{target_env['testdir']}"


class TestGetMacaroonLibrary:
    def test_get_and_use_macaroon(self, target_env, non_macaroon_auth, testdir_path):
        kwargs, _ = non_macaroon_auth
        with AdaClient(api=target_env["api"], **kwargs) as client:
            expected = client.list(testdir_path)
            result = client.get_macaroon(
                testdir_path, permissions="LIST", duration="10min", ip="auto",
            )

        assert is_macaroon(result.macaroon)
        assert result.properties["path"] == testdir_path
        assert result.properties["activity"] == "LIST"
        assert result.properties.get("iid")
        assert result.properties.get("ip")
        assert result.expires is not None
        assert result.link.startswith(f"{result.door}{testdir_path}?authz=")

        # The new macaroon gives access to the path it was made for
        with AdaClient(api=target_env["api"], token=result.macaroon) as macaroon_client:
            assert macaroon_client.list(testdir_path) == expected

    def test_missing_path_refused(self, target_env, non_macaroon_auth, testdir_path):
        kwargs, _ = non_macaroon_auth
        missing = f"{testdir_path}/does-not-exist-{uuid.uuid4().hex[:8]}"
        with AdaClient(api=target_env["api"], **kwargs) as client:
            with pytest.raises(AdaPathError, match="doesn't exist in dCache"):
                client.get_macaroon(missing, permissions="LIST", duration="10min")
            # With UPLOAD, the macaroon may create it
            result = client.get_macaroon(
                missing, permissions="UPLOAD", duration="10min", ip="auto",
            )
            assert result.path_exists is False

    def test_macaroon_authentication_refused(self, target_env, testdir_path):
        with AdaClient(api=target_env["api"], tokenfile=target_env["tokenfile"]) as client:
            if not (isinstance(client.auth, TokenAuth) and is_macaroon(client.auth.token)):
                pytest.skip("The tokenfile in the target environment is not a macaroon.")
            with pytest.raises(AdaAuthError, match="can't be used to obtain a new macaroon"):
                client.get_macaroon(testdir_path, permissions="LIST", duration="10min")


class TestGetMacaroonCli:
    def _run(self, target_env, auth_args, args, home):
        env = {**os.environ, "HOME": str(home)}
        return subprocess.run(
            ["ada-cli", *auth_args, "--api", target_env["api"], "getmacaroon", *args],
            capture_output=True, text=True, env=env, check=True,
        )

    def test_print_macaroon(self, target_env, non_macaroon_auth, testdir_path, tmp_path):
        _, auth_args = non_macaroon_auth
        proc = self._run(
            target_env, auth_args,
            [testdir_path, "--permissions", "LIST", "--duration", "10min", "--ip", "auto"],
            tmp_path,
        )
        token = proc.stdout.strip()
        assert "\n" not in token
        assert is_macaroon(token)
        assert token not in proc.stderr
        assert "Warning" not in proc.stderr

        # Properties are logged, without the macaroon
        logfile = tmp_path / ".ada" / "macaroons.log"
        entry = json.loads(logfile.read_text().splitlines()[-1])
        assert entry["properties"]["iid"] == decode_macaroon(token)["iid"]
        assert token not in logfile.read_text()

    def test_tokenfile(self, target_env, non_macaroon_auth, testdir_path, tmp_path):
        _, auth_args = non_macaroon_auth
        tokenfile = tmp_path / "share.conf"
        self._run(
            target_env, auth_args,
            [testdir_path, "--permissions", "LIST", "--duration", "10min", "--ip", "auto",
             "--output", "tokenfile", str(tokenfile)],
            tmp_path,
        )
        assert stat.S_IMODE(tokenfile.stat().st_mode) == 0o600

        # The tokenfile can be used by ADA
        out = subprocess.check_output(
            ["ada-cli", "--tokenfile", str(tokenfile), "--api", target_env["api"],
             "list", testdir_path],
            text=True,
        )
        with AdaClient(api=target_env["api"], tokenfile=str(tokenfile)) as client:
            assert out.split() == client.list(testdir_path)

    def test_warns_without_ip_caveat(self, target_env, non_macaroon_auth, testdir_path, tmp_path):
        _, auth_args = non_macaroon_auth
        proc = self._run(
            target_env, auth_args,
            [testdir_path, "--permissions", "LIST", "--duration", "10min"],
            tmp_path,
        )
        assert "Warning: The macaroon has no IP caveat" in proc.stderr


def _revoke(client, macaroon=None):
    try:
        return client.revoke_macaroon(macaroon)
    except AdaAPIError as exc:
        if exc.status_code in (405, 501):
            pytest.skip(f"This dCache instance doesn't support revoking macaroons: {exc}")
        raise


class _Hidden(str):
    """A macaroon that pytest doesn't show in tracebacks."""

    def __repr__(self):
        return "<macaroon>"


def _assert_refused_as_revoked(target_env, testdir_path, macaroon):
    """dCache refuses a revoked macaroon within a few seconds."""
    macaroon = _Hidden(macaroon)
    for _ in range(10):
        try:
            with AdaClient(api=target_env["api"], token=macaroon) as client:
                client.list(testdir_path)
        except AdaAuthenticationError as exc:
            assert "has been revoked" in str(exc)
            return
        time.sleep(1)
    pytest.fail("dCache still accepts the revoked macaroon after 10 seconds")


class TestRevokeMacaroonLibrary:
    def _get_macaroon(self, target_env, kwargs, testdir_path):
        with AdaClient(api=target_env["api"], **kwargs) as client:
            return _Hidden(client.get_macaroon(
                testdir_path, permissions="LIST", duration="10min", ip="auto",
            ).macaroon)

    def test_revoke_with_other_credentials(self, target_env, non_macaroon_auth, testdir_path):
        kwargs, _ = non_macaroon_auth
        macaroon = self._get_macaroon(target_env, kwargs, testdir_path)
        with AdaClient(api=target_env["api"], **kwargs) as client:
            result = _revoke(client, macaroon)
            assert result.status == MacaroonRevocation.REVOKED
            assert result.iid == decode_macaroon(macaroon)["iid"]
        _assert_refused_as_revoked(target_env, testdir_path, macaroon)
        # ADA notices that it was revoked before
        with AdaClient(api=target_env["api"], **kwargs) as client:
            assert _revoke(client, macaroon).status == MacaroonRevocation.ALREADY_REVOKED

    def test_revoke_with_itself(self, target_env, non_macaroon_auth, testdir_path):
        kwargs, _ = non_macaroon_auth
        macaroon = self._get_macaroon(target_env, kwargs, testdir_path)
        with AdaClient(api=target_env["api"], token=macaroon) as client:
            assert _revoke(client).status == MacaroonRevocation.REVOKED
        _assert_refused_as_revoked(target_env, testdir_path, macaroon)


class TestRevokeMacaroonCli:
    def test_revoke_tokenfile(self, target_env, non_macaroon_auth, testdir_path, tmp_path):
        _, auth_args = non_macaroon_auth
        env = {**os.environ, "HOME": str(tmp_path)}
        env.pop("BEARER_TOKEN", None)
        tokenfile = tmp_path / "share.conf"
        subprocess.run(
            ["ada-cli", *auth_args, "--api", target_env["api"], "getmacaroon", testdir_path,
             "--permissions", "LIST", "--duration", "10min", "--ip", "auto",
             "--output", "tokenfile", str(tokenfile)],
            capture_output=True, text=True, env=env, check=True,
        )
        with AdaClient(api=target_env["api"], tokenfile=str(tokenfile)) as client:
            macaroon = _Hidden(client.auth.token)

        proc = subprocess.run(
            ["ada-cli", "--api", target_env["api"], "revokemacaroon", str(tokenfile)],
            capture_output=True, text=True, env=env,
        )
        if "does not support revoking macaroons" in proc.stderr:
            pytest.skip("This dCache instance doesn't support revoking macaroons.")
        assert proc.returncode == 0, proc.stderr
        assert "has been revoked" in proc.stdout
        assert macaroon not in proc.stdout + proc.stderr
        assert not tokenfile.exists()
        revoked = tmp_path / "share.conf.revoked"
        assert revoked.exists()

        logfile = tmp_path / ".ada" / "macaroons.log"
        entry = json.loads(logfile.read_text().splitlines()[-1])
        assert entry["iid"] == decode_macaroon(macaroon)["iid"]
        assert "revoked" in entry

        _assert_refused_as_revoked(target_env, testdir_path, macaroon)

        # Revoking it again: ADA says it was already revoked
        proc = subprocess.run(
            ["ada-cli", "--api", target_env["api"], "revokemacaroon", str(revoked)],
            capture_output=True, text=True, env=env,
        )
        assert proc.returncode == 0, proc.stderr
        assert "had already been revoked" in proc.stdout
        assert revoked.exists()  # not renamed again
