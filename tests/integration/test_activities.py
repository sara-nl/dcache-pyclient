"""Integration test for the activities that ADA requires in a macaroon (#121).

Measures which activity dCache needs for each operation, and compares
that with what ADA checks. ADA must not refuse anything that dCache
allows: the user would be stuck. So the requests are also sent when ADA
would refuse them.

Obtaining a macaroon needs ``netrcfile`` or ``tokenclient`` in the target
environment file; without one, the tests are skipped.

> pytest tests/integration/test_activities.py --target-env tests/env_test.json -v -rs
"""

from __future__ import annotations

import os
import uuid

import pytest

from ada.client import AdaClient
from ada.exceptions import AdaAPIError, AdaForbiddenError, AdaTokenPermissionError
from ada.services.macaroon import ACTIVITIES

FILES = ("read", "mv", "delete", "xattr", "label")

#: Each operation
#: gets the client, the WebDAV door, the test directory and a local directory.
OPERATIONS = {
    "stat": lambda c, door, d, tmp: c.stat(f"{d}/read"),
    "checksum": lambda c, door, d, tmp: c.checksum(f"{d}/read"),
    "list_xattr": lambda c, door, d, tmp: c.list_xattr(f"{d}/read"),
    "list_labels": lambda c, door, d, tmp: c.list_labels(f"{d}/read"),
    "list": lambda c, door, d, tmp: c.list(d),
    "longlist": lambda c, door, d, tmp: c.longlist(d),
    "download": lambda c, door, d, tmp: c.download(f"{door}{d}/read", str(tmp / "out")),
    "upload": lambda c, door, d, tmp: c.upload(str(tmp / "local"), f"{door}{d}/uploaded"),
    "mkdir": lambda c, door, d, tmp: c.mkdir(f"{d}/newdir"),
    "mv": lambda c, door, d, tmp: c.mv(f"{d}/mv", f"{d}/mv2"),
    "delete": lambda c, door, d, tmp: c.delete(f"{d}/delete"),
    "set_xattr": lambda c, door, d, tmp: c.set_xattr(f"{d}/xattr", {"new": "1"}),
    "remove_xattr": lambda c, door, d, tmp: c.remove_xattr(f"{d}/xattr", key="old"),
    "set_label": lambda c, door, d, tmp: c.set_label(f"{d}/label", "ada-test-new"),
    "remove_label": lambda c, door, d, tmp: c.remove_label(f"{d}/label", label="ada-test-old"),
}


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
def workdir(target_env, owner, tmp_path):
    """A directory of its own, with a file for each operation that changes one."""
    path = f"{target_env['homedir']}/{target_env['testdir']}-activities-{uuid.uuid4().hex[:8]}"
    (tmp_path / "local").write_bytes(b"data")
    owner.mkdir(path)
    try:
        for name in FILES:
            owner.upload(str(tmp_path / "local"), f"{path}/{name}")
        owner.set_xattr(f"{path}/xattr", {"old": "1"})
        owner.set_label(f"{path}/label", "ada-test-old")
        yield path
    finally:
        owner.delete(path, recursive=True, force=True)


@pytest.mark.parametrize("activity", [*ACTIVITIES, "ALL"])
def test_ada_refuses_what_dcache_refuses(target_env, owner, workdir, tmp_path, activity):
    macaroon = owner.get_macaroon(workdir, permissions=activity, duration="10min", ip="auto")
    ada_refuses, dcache_refuses = set(), set()
    with AdaClient(api=target_env["api"], token=macaroon.macaroon) as client:
        real_check = client.auth.check_activity
        for name, operation in OPERATIONS.items():
            def check(purpose, *activities, name=name):
                try:
                    real_check(purpose, *activities)
                except AdaTokenPermissionError:
                    ada_refuses.add(name)  # but send the request anyway

            client.auth.check_activity = check
            try:
                operation(client, macaroon.door, workdir, tmp_path)
            except AdaForbiddenError:
                dcache_refuses.add(name)
            except AdaAPIError as exc:
                if exc.status_code != 403:
                    raise
                dcache_refuses.add(name)
    print(f"{activity} is enough for: {', '.join(n for n in OPERATIONS if n not in dcache_refuses)}")
    if activity == "ALL":  # a macaroon without an activity caveat (#159)
        assert "activity" not in macaroon.properties
        assert dcache_refuses == set()
    assert ada_refuses - dcache_refuses == set(), "ADA refuses what dCache allows"
    assert dcache_refuses - ada_refuses == set(), "ADA doesn't notice what dCache refuses"
