"""Integration test for comparing a path with the path of the macaroon (#99).

Checks that ADA and dCache agree on which paths a macaroon gives access to.

Obtaining a macaroon needs ``netrcfile`` or ``tokenclient`` in the target
environment file; without one, the tests are skipped.

> pytest tests/integration/test_paths.py --target-env tests/env_test.json -v -rs
"""

from __future__ import annotations

import os
import uuid

import pytest

from ada.auth import is_outside
from ada.client import AdaClient
from ada.exceptions import AdaForbiddenError, AdaNotFoundError

#: {d} is a directory with the subdirectories a, ab and other.
PATHS = (
    "{d}/a", "{d}/a/", "{d}/a/sub", "{d}/a/missing", "{d}", "/",
    "/{d}//a//sub", "{d}/./a", "{d}/other/../a", "{d}/missing/../a",
    "{d}/ab", "{d}/A", "{d}/other", "{d}/missing", "/missing", "{d}/a/../other",
)


@pytest.fixture
def owner(target_env):
    """A client that may obtain macaroons."""
    if target_env.get("netrcfile"):
        kwargs = {"netrc": os.path.expanduser(target_env["netrcfile"])}
    elif target_env.get("tokenclient"):
        kwargs = {"tokenclient": target_env["tokenclient"]}
    else:
        pytest.skip("Set 'netrcfile' or 'tokenclient' in the target environment file.")
    with AdaClient(api=target_env["api"], **kwargs) as client:
        yield client


@pytest.fixture
def workdir(target_env, owner):
    path = f"{target_env['homedir']}/{target_env['testdir']}-paths-{uuid.uuid4().hex[:8]}"
    owner.mkdir(path)
    try:
        for name in ("a", "a/sub", "ab", "other"):
            owner.mkdir(f"{path}/{name}")
        yield path
    finally:
        owner.delete(path, recursive=True, force=True)


@pytest.fixture
def client(target_env, owner, workdir):
    """A client with a macaroon for the subdirectory a."""
    macaroon = owner.get_macaroon(f"{workdir}/a", permissions="ALL", duration="10min", ip="auto")
    with AdaClient(api=target_env["api"], token=macaroon.macaroon) as client:
        yield client


def test_ada_agrees_with_dcache(client, workdir):
    allowed = f"{workdir}/a"
    disagree = []
    for template in PATHS:
        path = template.format(d=workdir)
        try:
            client.stat(path)
            refused = False
        except AdaNotFoundError:
            refused = False
        except AdaForbiddenError as exc:
            refused = True
            assert f"Your macaroon is for '{allowed}'." in str(exc)
        if is_outside(path, allowed) is not refused:
            disagree.append((template, f"dCache {'refuses' if refused else 'allows'} it"))
    assert disagree == []


def test_stage_checks_all_paths_first(client, workdir):
    # dCache itself would accept the request, and the path would fail later
    with pytest.raises(AdaForbiddenError, match="Your macaroon is for"):
        client.stage([f"{workdir}/a", f"{workdir}/other"], recursive=True)
