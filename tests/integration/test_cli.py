"""Integration tests for ADA CLI:
Put configuration in tests/prod.json and pass to test:
> pytest tests/integration/test_cli.py --target-env tests/prod.json -v
"""

from __future__ import annotations

import os
import json
import subprocess

import pytest


class TestClassSystem:
    """Test system information commands"""

    def test_help(self):
        """Get help"""
        out = subprocess.check_output(["ada-cli", "--help"], text=True)
        assert "usage: ada-cli" in out

    def test_viewtoken(self, target_env):
        """View token

        Stops the whole run if the token is unusable, because all other
        tests would fail too. Anything else is a normal test failure.
        """
        hint = (
            "To create a new tokenfile:\n"
            " ada-cli --netrc --api " + target_env['api']
            + " getmacaroon " + target_env['homedir']
            + " --duration 24h --ip auto"
            " --permissions DOWNLOAD,UPLOAD,DELETE,MANAGE,LIST,READ_METADATA,UPDATE_METADATA,STAGE"
            " --output tokenfile " + target_env['tokenfile'] + "\n"
            "This needs an entry for the API host in ~/.netrc."
        )
        try:
            out = subprocess.check_output(
                ["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'], "viewtoken"],
                stderr=subprocess.PIPE,
                text=True,
            )
        except subprocess.CalledProcessError as exc:
            pytest.exit(f"viewtoken failed:\n{exc.stderr}\n{hint}")

        # Look for what is wrong with the token, not for the absence of
        # "not expired": a changed output text doesn't make a token invalid.
        token_problems = ("Status: expired", "refuses the token", "doesn't accept the token")
        if any(problem in out for problem in token_problems):
            pytest.exit(f"The token is not usable:\n{out}\n{hint}")

        assert "Status: not expired" in out
        assert "accepts the token" in out
        assert target_env["user"] in out
        assert target_env["homedir"] in out

    def test_viewtoken_file(self, target_env):
        """View the token in a file given as argument"""
        out = subprocess.check_output(
            ["ada-cli", "--api", target_env['api'], "viewtoken", target_env['tokenfile']],
            text=True,
        )
        assert "Token source: file:" in out
        assert "accepts the token" in out
        assert target_env["homedir"] in out

    def test_whoami(self, target_env):
        """Authenticate and get userinfo"""
        out = subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"whoami"], text=True)
        assert "AUTHENTICATED" in out
        assert target_env["user"] in out
        assert target_env["homedir"] in out

    def test_no_verify(self, target_env):
        """Authenticate and get userinfo without SSL verification"""
        out = subprocess.check_output(["ada-cli", "--no-verify", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"whoami"], stderr=subprocess.STDOUT, text=True)
        assert "WARNING: You have disabled SSL verification, connection may be insecure!" in out
        assert "AUTHENTICATED" in out
        assert target_env["user"] in out
        assert target_env["homedir"] in out


def _ada_cli(target_env, *args):
    return subprocess.check_output(
        ["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'], *args],
        text=True,
    )


def _number(value):
    """A number as ada-cli shows it: with spaces between thousands."""
    return f"{value:,}".replace(",", " ")


class TestSpace:
    """Test the space command (#67), checked against the raw API"""

    def test_list_poolgroups(self, target_env, raw_api_get):
        status, body = raw_api_get("poolgroups")
        assert status == 200
        out = _ada_cli(target_env, "space")
        assert out.splitlines() == [item["name"] for item in body]

    def test_space_of_path(self, target_env, ada_client, raw_api_get, testdir_path):
        out = _ada_cli(target_env, "space", testdir_path)
        for poolgroup in ada_client.poolgroups_for_path(testdir_path):
            assert f"[{poolgroup}]" in out
            status, body = raw_api_get(f"poolgroups/{poolgroup}/space")
            assert status == 200
            assert _number(body["groupSpaceData"]["total"]) in out
        for label in ("Total:", "Free:", "Precious:", "Removable:", "Available:"):
            assert label in out

    def test_space_of_poolgroup(self, target_env, ada_client, testdir_path):
        poolgroup = ada_client.poolgroups_for_path(testdir_path)[0]
        out = _ada_cli(target_env, "space", poolgroup)
        assert out.splitlines()[0].startswith("Total:")
        assert _number(ada_client.space(poolgroup).total) in out

    def test_space_errors(self, target_env, testdir_path):
        with pytest.raises(subprocess.CalledProcessError):
            _ada_cli(target_env, "space", "no-such-poolgroup-ada-test")
        with pytest.raises(subprocess.CalledProcessError):
            _ada_cli(target_env, "space", f"{testdir_path}/no-such-dir-ada-test")


class TestQuota:
    """Test the quota command (#67), checked against the raw API.

    Which tests run depends on the quotas set on the dCache instance;
    the others are skipped, so the report shows which cases were tested.
    """

    @pytest.mark.parametrize("quota_type", ["user", "group"])
    def test_quota_set(self, target_env, expected_quotas, quota_owners, quota_type):
        expected = [entry for qtype, entry in expected_quotas if qtype == quota_type]
        if not expected:
            pytest.skip(f"No quota set on {quota_owners[quota_type]}")

        lines = _ada_cli(target_env, "quota").splitlines()
        assert lines[0].split() == ["Quota", "custodial", "(tape)", "custodialLimit", "%",
                                    "replica", "(disk)", "replicaLimit", "%"]
        assert len(lines) == 1 + len(expected_quotas)
        for entry in expected:
            matching = [line for line in lines[1:] if line.startswith(f"{quota_type}:{entry['id']}")]
            assert len(matching) == 1
            for limit in (entry.get("custodialLimit"), entry.get("replicaLimit")):
                assert (_number(limit) if limit is not None else "-") in matching[0]

    def test_no_quota_set(self, target_env, expected_quotas, quota_owners):
        if expected_quotas:
            pytest.skip("Quota is set on " + " and on ".join(
                quota_owners[qtype] for qtype in dict.fromkeys(qtype for qtype, _ in expected_quotas)
            ))
        out = _ada_cli(target_env, "quota")
        assert "You do not have any quota set" in out


class TestClassNamespace:
    """Test namespace commands"""

    def test_stat(self, target_env, setup_data):
        """Move and delete file on dCache"""
        # create testfile on dCache
        dcache_file = setup_data

        # stat file
        out = subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"stat", dcache_file], text=True)
        assert dcache_file in out

        # stat directory
        out = subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"stat", os.path.dirname(dcache_file)], text=True)
        assert os.path.dirname(dcache_file) in out

    def test_mkdir_delete_dir(self, target_env, testnames):
        """Create and delete directory on dCache"""

        # Create directory recursively
        dcache_dir = target_env['homedir'] + '/' + target_env['testdir'] + '/' + testnames['tmpdir'] + '/' + testnames['subdir']
        out = subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"mkdir", dcache_dir, "--recursive"], text=True)

        assert "created" in out
        # list empty dir
        out = subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"list", dcache_dir], text=True)
        assert out == ""

        # Delete directory recursively
        dcache_dir = target_env['homedir'] + '/' + target_env['testdir'] + '/' + testnames['tmpdir']
        out = subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"delete", dcache_dir, "--recursive", "--force"], text=True)

        assert "Deleted" in out


    def test_mv_delete_file(self, target_env, setup_data):
        """Move and delete file on dCache"""
        # create testfile on dCache
        dcache_file = setup_data

        # move file on dCache
        tmp_file = dcache_file + '_tmp'
        #out = ada_client.mv(dcache_file, tmp_file )
        out = subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"mv", dcache_file, tmp_file], text=True)

        assert "moved" in out

        # check if file was moved
        out = subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"list", tmp_file], text=True)
        assert os.path.basename(tmp_file) in out

        # delete file
        out = subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"delete", tmp_file], text=True)
        assert "Deleted" in out


    def test_longlist(self, target_env, setup_data, tmp_path):
        """Longlist file(s) on dCache"""

        # create testfile on dCache
        dcache_file = setup_data

        # longlist
        out = subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"longlist", dcache_file], text=True)
        assert dcache_file in out

        # write file and folder to filelist
        filelist = tmp_path / "file_list"
        with open(filelist, "w", encoding="utf-8") as f:
            f.write(dcache_file + "\n")
            f.write(os.path.dirname(dcache_file))

        out = subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"longlist", "--from-file", filelist], text=True)
        assert dcache_file in out

        # catch errors when neither path nor from_file are given
        with pytest.raises(subprocess.CalledProcessError):
            subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"longlist"], text=True)

        # catch errors when both path and from_file are given
        with pytest.raises(subprocess.CalledProcessError):
            subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"longlist", dcache_file, "--from-file", filelist], text=True)


    def test_checksum(self, target_env, setup_data, tmp_path):
        """Get checksum of file(s) on dCache"""
        # create testfile on dCache
        dcache_file = setup_data

        # checksum
        out = subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"checksum", dcache_file], text=True)
        assert dcache_file in out

        # write file and folder to filelist
        filelist = tmp_path / "file_list"
        with open(filelist, "w", encoding="utf-8") as f:
            f.write(dcache_file + "\n")
            f.write(os.path.dirname(dcache_file))

        out = subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"checksum", "--from-file", filelist], text=True)
        assert dcache_file in out

        # catch errors when neither path nor from_file are given
        with pytest.raises(subprocess.CalledProcessError):
            subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"checksum"], text=True)

        # catch errors when both path and from_file are given
        with pytest.raises(subprocess.CalledProcessError):
            subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"checksum", dcache_file, "--from-file", filelist], text=True)


    def test_label(self, target_env, setup_data):
        """Get checksum of file(s) on dCache"""
        # create testfile on dCache
        dcache_file = setup_data

        # set label
        out = subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"setlabel", dcache_file, "testlabel"], text=True)
        assert dcache_file in out


        # find label
        out = subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"findlabel", os.path.dirname(dcache_file), "test.*"], text=True)
        assert dcache_file in out

        # list label
        out = subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"lslabel", dcache_file], text=True)        
        assert "testlabel" in out

        # remove label
        out = subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"rmlabel", dcache_file, "--all"], text=True)
        assert "All labels removed from" in out

        # remove non-existing label
        with pytest.raises(subprocess.CalledProcessError):
            subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"rmlabel", dcache_file, "testlabel"], text=True)

        # check if label is removed
        out = subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"lslabel", dcache_file], text=True)
        assert not out


    def test_xattr(self, target_env, setup_data, tmp_path):
        """Set extended attribute on a file on dCache"""

        # create testfile on dCache
        dcache_file = setup_data

        # set extended attribute

        # write attributes to file in key=value format
        attr_file = tmp_path / "attributes_file"
        with open(attr_file, "w", encoding="utf-8") as f:
            f.write("test1=attribute1\n")
            f.write("test2=attribute2")            
        out = subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"setxattr", dcache_file, attr_file], text=True)
        assert "Extended attributes set" in out

        # write attributes to file in json format
        attributes = {"test1": "attribute1", "test2": "attribute2"}
        attr_file = tmp_path / "attributes_file"
        with open(attr_file, "w", encoding="utf-8") as f:  
            json.dump(attributes, f, ensure_ascii=False)        
        out = subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"setxattr", dcache_file, attr_file], text=True)
        assert "Extended attributes set" in out

        # find extended attribute
        out = subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"findxattr", os.path.dirname(dcache_file), "--al", "attr.*"], text=True)
        assert "test1=attribute1" in out
        assert "test2=attribute2" in out

        # # list extended attribute
        out = subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"lsxattr", dcache_file], text=True)
        assert "test1=attribute1" in out
        assert "test2=attribute2" in out

        # remove extended attribute
        out = subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"rmxattr", dcache_file, "--all"], text=True)
        assert "All extended attributes removed from" in out

        # remove non-existing extended attribute
        with pytest.raises(subprocess.CalledProcessError):
            out = subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"rmxattr", dcache_file, "test1"], text=True)

        # check if extended attribute is removed
        out = subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"lsxattr", dcache_file], text=True)
        assert not out


class TestStaging:
    """Test (un)staging commands"""

    def test_stage_unstage(self, target_env, setup_data):
        """Stage and unstage file on dCache"""
        # create testfile on dCache
        dcache_file = setup_data

        # stage
        out = subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"stage", dcache_file], text=True)
        assert "Stage request submitted" in out
        assert "Request URL" in out
        assert "Targets: 1 file" in out

        # unstage
        out = subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"unstage", dcache_file], text=True)
        assert "Unstage request submitted" in out
        assert "Request URL" in out
        assert "Targets: 1 file" in out


    def test_stage_unstage_from_file(self, target_env, setup_data, tmp_path):
        """Stage and unstage file on dCache from filelist"""
        # create testfile on dCache
        dcache_file = setup_data
        filelist = tmp_path / "file_list"
        with open(filelist, "w", encoding="utf-8") as f:
            f.write(dcache_file + "\n")
            f.write(os.path.dirname(dcache_file))

        # stage
        out = subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"stage", "--from-file", filelist], text=True)
        assert "Stage request submitted" in out
        assert "Request URL" in out
        assert "Targets: 2 file(s)" in out

        # unstage
        out = subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"unstage", "--from-file", filelist], text=True)
        assert "Unstage request submitted" in out
        assert "Request URL" in out
        assert "Targets: 2 file(s)" in out


    def test_stage_unstage_errors(self, target_env, setup_data, tmp_path):
        """Stage and unstage file on dCache with errors"""
        # create testfile on dCache
        dcache_file = setup_data
        filelist = tmp_path / "file_list"
        with open(filelist, "w", encoding="utf-8") as f:
            f.write(dcache_file + "\n")
            f.write(os.path.dirname(dcache_file))

        # stage
        # Catch error when both path and from_file are given
        with pytest.raises(subprocess.CalledProcessError):
            subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"stage", dcache_file, "--from-file", filelist], text=True)
        # Catch error when neither path nor from_file are given
        with pytest.raises(subprocess.CalledProcessError):
            subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'], "stage"], text=True)

        # unstage
        # Catch error when both path and from_file are given
        with pytest.raises(subprocess.CalledProcessError):
            subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'], "unstage", dcache_file, "--from-file", filelist], text=True)
        # Catch error when neither path nor from_file are given
        with pytest.raises(subprocess.CalledProcessError):
            subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'],"unstage"], text=True)


class TestTransfer:
    def test_download_upload(self, target_env, setup_data, tmp_path):
        """Stage and unstage file on dCache"""
        # create testfile on dCache
        dcache_file = setup_data

        # write file and folder to filelist
        local_file = tmp_path / "local_file"

        # download
        out = subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"download", dcache_file, local_file], text=True)
        assert "Downloaded" in out

        # raise error when file already exists loally 
        with pytest.raises(subprocess.CalledProcessError):
            subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"download", dcache_file, local_file], text=True)            

        # verify checksum by downloading again with --verify-checksum
        out = subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"download", "--verify-checksum", dcache_file, local_file], text=True)
        assert "checksum matches" in out

        #upload
        tmp_file = dcache_file + '_tmp'
        out = subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"upload", local_file,  tmp_file], text=True)
        assert "Uploaded" in out

        # raise error when file already exists on dCache
        with pytest.raises(subprocess.CalledProcessError):
            subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"upload", local_file,  tmp_file], text=True)

        # verify checksum by downloading again with --verify-checksum
        out = subprocess.check_output(["ada-cli", "--tokenfile", target_env['tokenfile'], "--api", target_env['api'] ,"upload", "--verify-checksum", local_file,  tmp_file], text=True)
        assert "checksum matches" in out