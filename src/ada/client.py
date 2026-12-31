"""AdaClient: main entry point for using ADA as a library.

:class:`AdaClient` gives access to dCache through its REST API (and,
for uploads and downloads, a WebDAV door). It is fully independent of
the ``ada-cli`` command line tool.

Example::

    from ada import AdaClient

    with AdaClient(api="https://dcache.example.org:3880/api/v1",
                   tokenfile="~/macaroon.conf") as client:
        print(client.list("/pnfs/example.org/data/mydir"))
        client.stage("/pnfs/example.org/data/mydir/file.dat", lifetime="7D")
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from ada.config import load_config
from ada.exceptions import AdaAPIAddressError, AdaConfigError, AdaError
from ada.api import DcacheAPI, api_path_error
from ada.auth import AuthProvider, TokenFileAuth, log_auth, resolve_auth
from ada.models import (
    BulkRequest,
    BulkRequestStatus,
    Checksum,
    FileInfo,
    MacaroonResult,
    MacaroonRevocation,
    QuotaInfo,
    SpaceInfo,
    TransferResult,
    UserInfo,
)
from ada.services.checksum import ChecksumService
from ada.services.labels import LabelService
from ada.services.macaroon import (
    DEFAULT_DURATION,
    DEFAULT_PERMISSIONS,
    MacaroonService,
)
from ada.services.namespace import NamespaceService
from ada.services.staging import StagingService
from ada.services.system import SystemService
from ada.services.transfer import TransferService
from ada.services.xattr import XattrService

logger = logging.getLogger("ada")


def _tokenfile_door(auth_args: dict[str, Any]) -> Optional[str]:
    """The WebDAV door in the tokenfile, if ADA would authenticate with one."""
    try:
        auth = resolve_auth(**auth_args)
    except (AdaError, OSError):
        return None  # only for a hint; the API address is the first problem
    return auth.door if isinstance(auth, TokenFileAuth) else None


class AdaClient:
    """High-level client for the dCache REST API.

    Creating a client loads the configuration, picks an authentication
    method and checks the credentials (e.g. that a token has not
    expired), so problems show up right away rather than at the first
    request.

    **Configuration** is read from, in order of increasing precedence:
    the bundled defaults, ``/etc/ada.conf``, ``~/.ada/ada.conf``,
    environment variables (such as ``ada_api``) and finally the
    arguments given here.

    **Authentication** uses the first method found, in this order:

    1. Arguments: ``token``, ``tokenfile``, ``tokenclient``, ``netrc``,
       ``proxy``.
    2. Environment variables: ``$BEARER_TOKEN``, ``$ada_tokenfile``,
       ``$ada_tokenclient``, ``$ada_netrcfile``.
    3. Config file settings: ``tokenfile``, ``tokenclient``,
       ``netrcfile``.

    Use the client as a context manager, or call :meth:`close` when done,
    to close the network connections.

    Args:
        api: URL of the dCache REST API, e.g.
            ``"https://dcache.example.org:3880/api/v1"``. Must start
            with ``https://``. Overrides the ``api`` config setting.
        token: Bearer token (macaroon or OIDC token) as a string.
        tokenfile: File with a bearer token (macaroon or OIDC token):
            either an rclone config file with a ``bearer_token`` line,
            or a file with only the token. Must not be readable or
            writable by others.
        tokenclient: Name of an oidc-agent account to get OIDC tokens
            from. Needs oidc-agent to be installed and running, and
            ``pip install 'dcache-pyclient[oidc-agent]'``.
        netrc: Netrc file with a username and password for the API host,
            and optionally others for the hosts of WebDAV doors.
            An empty string means ``~/.netrc``. Must not be readable or
            writable by others.
        proxy: X.509 proxy certificate file. An empty string means
            ``$X509_USER_PROXY``, or ``/tmp/x509up_u<uid>`` if that is
            not set.
        igtf: For proxy authentication, also trust the IGTF Grid CA
            certificates (in ``$X509_CERT_DIR``, by default
            ``/etc/grid-security/certificates``) when verifying the
            server. Set to False when the server has a regular
            certificate, e.g. from Let's Encrypt.
            Overrides the ``igtf`` config setting.
        config_paths: Config files to read instead of the default ones,
            highest precedence first.
        verify: Verify the server's TLS certificate. Only set to False
            for testing: it makes the connection insecure.
        debug: Log the HTTP requests and responses (at debug level, on
            the ``ada`` logger).

    Raises:
        AdaConfigError: If no API URL is given, it does not start with
            ``https://``, or ``upload_stall_timeout`` is not valid.
        AdaAuthError: If no authentication method is found, the
            credentials can't be read (e.g. a missing proxy file),
            ``$BEARER_TOKEN`` is set but empty, or ``tokenclient`` is
            used but the oidc-agent library is not installed.
        AdaTokenExpiredError: If the token or proxy has expired, or
            expires within 60 seconds.
        AdaSecurityError: If a token, netrc or config file is readable
            or writable by others.
        FileNotFoundError: If the token or netrc file does not exist.

    A macaroon may allow only certain activities. If it doesn't allow what
    a method needs, the method raises
    :class:`~ada.exceptions.AdaTokenPermissionError` before it sends the
    request. If dCache refuses a path that is outside the macaroon's path,
    the message of the :class:`~ada.exceptions.AdaForbiddenError` says so.

    Example::

        from ada import AdaClient

        with AdaClient(api="https://dcache.example.org:3880/api/v1",
                       tokenfile="~/macaroon.conf") as client:
            info = client.whoami()
            print(info.username, info.home)
    """

    def __init__(
        self,
        api: Optional[str] = None,
        token: Optional[str] = None,
        tokenfile: Optional[str] = None,
        tokenclient: Optional[str] = None,
        netrc: Optional[str] = None,
        proxy: Optional[str] = None,
        igtf: Optional[bool] = None,
        config_paths: Optional[list[str]] = None,
        verify: bool = True,
        debug: bool = False,
    ) -> None:
        # Load config from files and env vars
        self.config = load_config(config_paths)
        if api:
            self.config.api = api
        if debug:
            self.config.debug = debug
        if igtf is not None:
            self.config.igtf = igtf
        auth_args: dict[str, Any] = dict(
            token=token,
            tokenfile=tokenfile,
            tokenclient=tokenclient,
            netrc=netrc,
            proxy=proxy,
            config=self.config,
        )
        try:
            self.config.validate()
        except AdaAPIAddressError as exc:
            raise api_path_error(
                exc, verify=verify, tokenfile_door=_tokenfile_door(auth_args)
            ) from None
        if not self.config.api:
            raise AdaConfigError(
                "No dCache API address specified. Use --api URL, $ada_api, "
                "or api=URL in ada.conf, e.g. "
                "api=https://dcache.example.org:3880/api/v1\n"
                "See https://sara-nl.github.io/dcache-pyclient/configuration.html"
            )

        # Resolve authentication
        self.auth: AuthProvider = resolve_auth(**auth_args)
        log_auth(self.auth)
        self.auth.validate()

        # Create HTTP client
        self._api = DcacheAPI(
            base_url=self.config.api,
            auth=self.auth,
            verify=verify,
            debug=self.config.debug,
        )

        # Initialize services (with shared namespace reference)
        self.namespace = NamespaceService(self._api)
        self.labels = LabelService(self._api, namespace=self.namespace)
        self.xattr = XattrService(self._api, namespace=self.namespace)
        self.staging = StagingService(self._api, namespace=self.namespace)
        self.checksums = ChecksumService(self._api)
        self.system = SystemService(self._api)
        self.transfer = TransferService(
            self._api, namespace=self.namespace, checksums=self.checksums,
            upload_stall_timeout=self.config.upload_stall_timeout,
        )
        self.macaroons = MacaroonService(self._api, default_ip=self.config.macaroon_ip)

    # ---- Namespace Operations ----

    def list(self, path: str) -> list[str]:
        """List the contents of a directory.

        Args:
            path: dCache path of a directory or file.

        Returns:
            The names of the files and subdirectories in the directory,
            sorted, with ``/`` appended to subdirectory names. For a
            file, a list with only the file name.

        Raises:
            AdaNotFoundError: If the path does not exist.

        Example::

            client.list("/pnfs/example.org/data/run1")
            # ['calibration/', 'file1.dat', 'file2.dat']
        """
        return self.namespace.list(path)

    def longlist(
            self, paths: Optional[str | list[str]] = None,
            from_file: Optional[str] = None
            ) -> list[FileInfo]:
        """List files with details: size, modification time, QoS, locality.

        For a directory, its files and subdirectories are listed (not
        recursively). Give either ``paths`` or ``from_file``.

        Args:
            paths: dCache path, or list of paths, of files or directories.
            from_file: Local file with one dCache path per line. Empty
                lines and lines starting with ``#`` are skipped.

        Returns:
            A :class:`~ada.models.FileInfo` for each file or subdirectory.

        Raises:
            AdaValidationError: If both or neither of ``paths`` and
                ``from_file`` are given, or ``from_file`` contains no
                paths.
            FileNotFoundError: If ``from_file`` does not exist.
            AdaNotFoundError: If a path does not exist.

        Example::

            for info in client.longlist("/pnfs/example.org/data/run1"):
                print(info.path, info.size, info.locality)
        """
        return self.namespace.longlist(paths, from_file=from_file)

    def stat(self, path: str) -> dict:
        """Get all metadata of a file or directory, as dCache returns it.

        Unlike :meth:`longlist`, this returns the complete, unprocessed
        API response, including locality, locations, QoS, extended
        attributes, labels, checksums, storage class, access latency,
        retention policy, ownership and timestamps.

        Args:
            path: dCache path of a file or directory.

        Returns:
            The metadata as a dict, with the field names that dCache
            uses (e.g. ``fileLocality``, ``storageInfo``).

        Raises:
            AdaNotFoundError: If the path does not exist.
        """
        return self.namespace.stat(path)

    def mkdir(self, path: str, recursive: bool = False) -> str:
        """Create a directory.

        Args:
            path: dCache path of the directory to create.
            recursive: Also create missing parent directories, at most
                10 levels at once.

        Returns:
            ``"created"``, or ``"already exists"`` if the directory
            already existed.

        Raises:
            AdaPathError: If the parent directory does not exist and
                ``recursive`` is False.
            AdaValidationError: If more than 10 directory levels would
                have to be created.

        Example::

            client.mkdir("/pnfs/example.org/data/run2/raw", recursive=True)
        """
        return self.namespace.mkdir(path, recursive=recursive)

    def mv(self, source: str, destination: str, check_symlink: bool = True) -> str:
        """Move or rename a file or directory.

        Moving a file does not change where its data is stored: a file
        on tape stays on tape, even when it is moved to a directory for
        disk-only data.

        A symlink is refused, because dCache would move its target and
        leave the symlink itself.

        Args:
            source: Current dCache path.
            destination: New dCache path. Must not exist yet.
            check_symlink: Check that ``source`` is not a symlink. This
                takes a listing of its parent directory, which can be
                slow if that is large. Use False only if you already
                know that it is not a symlink, e.g. from
                :meth:`longlist` of the parent directory.

        Returns:
            ``"moved"``.

        Raises:
            AdaPathError: If the destination already exists, or the source
                is a symlink.
            AdaNotFoundError: If the source does not exist.
        """
        return self.namespace.mv(source, destination, check_symlink=check_symlink)

    def delete(
        self,
        path: str,
        recursive: bool = False,
        force: bool = False,
        check_symlink: bool = True,
    ) -> None:
        """Delete a file or directory.

        A symlink is refused, because dCache would delete its target and
        leave the symlink itself. A directory that contains symlinks is
        also refused, before anything is deleted.

        Args:
            path: dCache path of a file or directory.
            recursive: Required to delete a directory: deletes the
                directory with all its contents.
            force: When deleting recursively, don't ask for
                confirmation. Without it, the user is asked on the
                terminal to confirm before each subdirectory is deleted.
                Use ``force=True`` in scripts.
            check_symlink: Check that ``path`` itself is not a symlink.
                This takes a listing of its parent directory, which can
                be slow if that is large. Use False only if you already
                know that it is not a symlink, e.g. from
                :meth:`longlist` of the parent directory.

        Raises:
            AdaPathError: If the path is a directory and ``recursive``
                is False, or if it is or contains a symlink.
            AdaNotFoundError: If the path does not exist.
            SystemExit: If the user does not confirm the deletion.

        Example::

            client.delete("/pnfs/example.org/data/tmp", recursive=True, force=True)
        """
        self.namespace.delete(
            path, recursive=recursive, force=force, check_symlink=check_symlink
        )

    # ---- Label Operations ----

    def set_label(self, path: str, label: str) -> str:
        """Attach a label to a file.

        Labels are tags that can be used to group and find files, see
        :meth:`find_label`. Directories cannot have labels.

        Warning:
            Labels are not private: every user of the same dCache
            instance can see a label, together with the names of the
            files that have it. Don't label files whose names are
            confidential, and don't put confidential information in a
            label.

        Args:
            path: dCache path of a file.
            label: The label to attach.

        Returns:
            A message saying that the label was set.

        Raises:
            AdaPathError: If the path is a directory.
        """
        return self.labels.set(path, label)

    def list_labels(self, path: str, label: Optional[str] = None) -> list[str]:
        """List the labels of a file, or check for one label.

        Args:
            path: dCache path of a file.
            label: If given, only check whether the file has this label.

        Returns:
            The file's labels. If ``label`` is given, ``[label]`` if the
            file has it, otherwise an empty list.

        Raises:
            AdaPathError: If the path is a directory.
        """
        return self.labels.list(path, label=label)

    def remove_label(
        self, path: str, label: str = "", all_labels: bool = False
    ) -> str:
        """Remove one label, or all labels, from a file.

        Args:
            path: dCache path of a file.
            label: The label to remove.
            all_labels: Remove all labels instead.

        Returns:
            A message saying which labels were removed.

        Raises:
            AdaPathError: If the path is a directory.
            AdaValidationError: If neither ``label`` nor ``all_labels``
                is given.
        """
        return self.labels.remove(path, label=label, all_labels=all_labels)

    def find_label(
        self, path: str, regex: str, recursive: bool = False
    ) -> list[tuple[str, list[str]]]:
        """Find files in a directory with labels that match a pattern.

        Args:
            path: dCache path of the directory to search.
            regex: Regular expression (Python syntax). The pattern
                must match the whole label: ``"test"`` doesn't find
                ``testlabel``, but ``"test.*"`` does.
            recursive: Also search subdirectories.

        Returns:
            A tuple for each file with matching labels, with the file
            path and the list of matching labels.

        Raises:
            AdaPathError: If the path is a file.
            re.error: If the regular expression is invalid.

        Example::

            for path, labels in client.find_label("/pnfs/example.org/data",
                                                  "run-2026.*", recursive=True):
                print(path, labels)
        """
        return self.labels.find(path, regex, recursive=recursive)

    # ---- Extended Attribute Operations ----

    def set_xattr(self, path: str, attributes: dict[str, str] | str) -> str:
        """Set extended attributes on a file.

        Extended attributes are key-value pairs for your own metadata.
        Existing attributes with the same keys are overwritten.
        Directories cannot have extended attributes.

        Args:
            path: dCache path of a file.
            attributes: The attributes, as a dict, or as a string with
                JSON (``'{"key": "value"}'``) or ``key=value`` pairs
                separated by commas or newlines.

        Returns:
            A message saying that the attributes were set.

        Raises:
            AdaPathError: If the path is a directory.

        Example::

            client.set_xattr("/pnfs/example.org/data/run1/file1.dat",
                             {"experiment": "lofar", "quality": "good"})
        """
        return self.xattr.set(path, attributes)

    def list_xattr(
        self, path: str, key: Optional[str] = None
    ) -> dict[str, str]:
        """List the extended attributes of a file, or get one of them.

        Args:
            path: dCache path of a file.
            key: If given, only get this attribute.

        Returns:
            The attributes as a dict. If ``key`` is given, a dict with
            only that attribute, or an empty dict if the file doesn't
            have it.

        Raises:
            AdaPathError: If the path is a directory.
        """
        return self.xattr.list(path, key=key)

    def remove_xattr(
        self, path: str, key: str = "", all_keys: bool = False
    ) -> str:
        """Remove one extended attribute, or all of them, from a file.

        Args:
            path: dCache path of a file.
            key: Key of the attribute to remove.
            all_keys: Remove all extended attributes instead.

        Returns:
            A message saying which attributes were removed.

        Raises:
            AdaPathError: If the path is a directory.
            AdaValidationError: If neither ``key`` nor ``all_keys`` is
                given.
        """
        return self.xattr.remove(path, key=key, all_keys=all_keys)

    def find_xattr(
        self,
        path: str,
        key: str,
        regex: str,
        recursive: bool = False,
        all_keys: bool = False,
    ) -> list[tuple[str, dict[str, str]]]:
        """Find files in a directory with attribute values that match a pattern.

        Args:
            path: dCache path of the directory to search.
            key: Key of the attribute whose value is matched. Ignored if
                ``all_keys`` is True.
            regex: Regular expression (Python syntax). The pattern
                must match the whole value: ``"test"`` doesn't find
                ``test_value``, but ``"test.*"`` does.
            recursive: Also search subdirectories.
            all_keys: Match the values of all attributes, not only
                ``key``.

        Returns:
            A tuple for each file with matching attributes, with the
            file path and a dict of the matching attributes.

        Raises:
            AdaPathError: If the path is a file.
            re.error: If the regular expression is invalid.

        Example::

            matches = client.find_xattr("/pnfs/example.org/data", "quality",
                                        "good", recursive=True)
        """
        return self.xattr.find(
            path, key=key, regex=regex, recursive=recursive, all_keys=all_keys
        )

    # ---- Checksum Operations ----

    def checksum(
        self,
        paths: Optional[str | list[str]] = None,
        recursive: bool = False,
        from_file: Optional[str] = None,
    ) -> list[Checksum]:
        """Get the checksums that dCache stored for files.

        For a directory, the checksums of its files are returned (and,
        with ``recursive``, those in its subdirectories). Give either
        ``paths`` or ``from_file``.

        Args:
            paths: dCache path, or list of paths, of files or directories.
            recursive: Also include files in subdirectories.
            from_file: Local file with one dCache path per line. Empty
                lines and lines starting with ``#`` are skipped.

        Returns:
            A :class:`~ada.models.Checksum` for each checksum found. A
            file can have more than one, e.g. both Adler32 and MD5.

        Raises:
            AdaValidationError: If both or neither of ``paths`` and
                ``from_file`` are given, or ``from_file`` contains no
                paths.
            FileNotFoundError: If ``from_file`` does not exist.

        Example::

            for cs in client.checksum("/pnfs/example.org/data/run1"):
                print(cs.path, cs.checksum_type, cs.value)
        """
        return self.checksums.get(paths, recursive=recursive, from_file=from_file)

    # ---- Transfer Operations ----

    def upload(
        self,
        local_path: str,
        remote_path: str,
        verify_checksum: bool = False,
        allow_insecure_redirects: bool = False,
    ) -> TransferResult:
        """Upload a local file to dCache.

        The file content goes through a WebDAV door, which is found
        automatically through the REST API. Existing files are never
        overwritten.

        Args:
            local_path: Local file to upload.
            remote_path: dCache path for the new file, or an existing
                dCache directory to upload into (keeping the local file
                name). Can start with a WebDAV door URL, e.g.
                ``"https://webdav.example.org:2880/pnfs/..."``, to use
                that door.
            verify_checksum: Let dCache check the MD5 checksum of the
                uploaded data. If the file already exists in dCache,
                compare checksums instead of failing: when they match,
                nothing is uploaded.
            allow_insecure_redirects: Follow redirects from the WebDAV
                door to plain ``http://`` addresses.

        Returns:
            The result, with ``status`` ``"uploaded"``, or
            ``"already-verified"`` when an existing file had the same
            checksum.

        Raises:
            AdaPathError: If the local file doesn't exist, the dCache
                file already exists (without ``verify_checksum``) or is
                a symlink, or the dCache parent directory doesn't exist.
            AdaTransferError: If the checksums don't match, or no WebDAV
                door is found, or a redirect is refused.
            AdaAuthError: If, with netrc
                authentication, dCache doesn't name the given door and
                the netrc file has no entry for it.
            AdaAPIError: If the WebDAV door returns an HTTP error.

        Example::

            client.upload("results.csv", "/pnfs/example.org/data/run1/",
                          verify_checksum=True)
        """
        return self.transfer.upload(
            local_path,
            remote_path,
            verify_checksum=verify_checksum,
            allow_insecure_redirects=allow_insecure_redirects,
        )

    def download(
        self,
        remote_path: str,
        local_path: str,
        verify_checksum: bool = False,
        allow_insecure_redirects: bool = False,
    ) -> TransferResult:
        """Download a file from dCache.

        The file content goes through a WebDAV door, which is found
        automatically through the REST API. Existing local files are
        never overwritten. Files that are only on tape must be staged
        first (see :meth:`stage`).

        Args:
            remote_path: dCache path of the file. Can start with a
                WebDAV door URL, e.g.
                ``"https://webdav.example.org:2880/pnfs/..."``, to use
                that door.
            local_path: Local path for the new file, or an existing
                local directory to download into (keeping the dCache
                file name).
            verify_checksum: Check the downloaded file against the
                checksum in dCache. If the local file already exists,
                compare checksums instead of failing: when they match,
                nothing is downloaded.
            allow_insecure_redirects: Follow redirects from the WebDAV
                door to plain ``http://`` addresses.

        Returns:
            The result, with ``status`` ``"downloaded"``, or
            ``"already-verified"`` when an existing local file had the
            same checksum.

        Raises:
            AdaPathError: If the local file already exists (without
                ``verify_checksum``), the local directory doesn't exist,
                or the dCache path is a directory or symlink.
            AdaNotFoundError: If the dCache file doesn't exist.
            AdaTransferError: If the file is only on tape (not online),
                the checksums don't match, no WebDAV door is found, or a
                redirect is refused.
            AdaAuthError: If, with netrc
                authentication, dCache doesn't name the given door and
                the netrc file has no entry for it.
            AdaAPIError: If the WebDAV door returns an HTTP error.

        Example::

            client.download("/pnfs/example.org/data/run1/file1.dat", ".")
        """
        return self.transfer.download(
            remote_path,
            local_path,
            verify_checksum=verify_checksum,
            allow_insecure_redirects=allow_insecure_redirects,
        )

    # ---- Staging Operations ----

    def stage(
        self,
        paths: Optional[str | list[str]] = None,
        recursive: bool = False,
        lifetime: str = "7D",
        from_file: Optional[str] = None,
    ) -> BulkRequest:
        """Stage files from tape, so they are online (on disk) to be read.

        Staging also pins the files: dCache keeps the online copy at
        least until the pin lifetime has passed. Staging happens in the
        background; the returned request can be followed with
        :meth:`stat_request`. Give either ``paths`` or ``from_file``.

        Args:
            paths: dCache path, or list of paths, of the files or
                directories to stage. For a directory, the files in it
                are staged.
            recursive: For directories, also stage the files in their
                subdirectories.
            lifetime: How long the files stay pinned, as a number with a
                unit: S (seconds), M (minutes), H (hours) or D (days),
                e.g. ``"12H"`` or ``"7D"``.
            from_file: Local file with one dCache path per line. Empty
                lines and lines starting with ``#`` are skipped.

        Returns:
            The bulk request that dCache created for the staging.

        Raises:
            AdaTokenPermissionError: If the token does not allow staging.
            AdaValidationError: If the lifetime is not valid, both or
                neither of ``paths`` and ``from_file`` are given, or
                ``from_file`` contains no paths.
            FileNotFoundError: If ``from_file`` does not exist.
            AdaForbiddenError: If the server refuses the request, e.g.
                because staging directories (recursively) is not
                allowed.
            AdaAPIError: If the request fails otherwise.

        Example::

            request = client.stage("/pnfs/example.org/data/run1/file1.dat",
                                   lifetime="2D")
            print(client.stat_request(request.request_id).status)
        """
        self.auth.validate(command="stage")
        return self.staging.stage(
            paths=paths, recursive=recursive, lifetime=lifetime, from_file=from_file
        )

    def unstage(
        self,
        paths: Optional[str | list[str]] = None,
        recursive: bool = False,
        request_id: Optional[str] = None,
        from_file: Optional[str] = None,
    ) -> BulkRequest:
        """Unstage files: release their pins, so dCache may remove the online copy.

        The data stays safe on tape. Give either ``paths`` or
        ``from_file``.

        Args:
            paths: dCache path, or list of paths, of the files or
                directories to unstage. For a directory, the files in it
                are unstaged.
            recursive: For directories, also unstage the files in their
                subdirectories.
            request_id: Only release the pin created by this earlier
                stage request (its
                :attr:`~ada.models.BulkRequest.request_id`). By default,
                all pins of the files are released.
            from_file: Local file with one dCache path per line. Empty
                lines and lines starting with ``#`` are skipped.

        Returns:
            The bulk request that dCache created for the unstaging.

        Raises:
            AdaValidationError: If both or neither of ``paths`` and
                ``from_file`` are given, or ``from_file`` contains no
                paths.
            FileNotFoundError: If ``from_file`` does not exist.
            AdaForbiddenError: If the server refuses the request, e.g.
                because unstaging directories (recursively) is not
                allowed.
            AdaAPIError: If the request fails otherwise.
        """
        return self.staging.unstage(
            paths=paths,
            recursive=recursive,
            request_id=request_id,
            from_file=from_file,
        )

    def stat_request(self, request_id: str) -> BulkRequestStatus:
        """Get the status of a bulk (stage or unstage) request.

        Args:
            request_id: ID of the request, from
                :attr:`~ada.models.BulkRequest.request_id`.

        Returns:
            The status of the request and of each file in it.

        Raises:
            AdaNotFoundError: If the request does not exist.
        """
        return self.staging.stat_request(request_id)

    def delete_request(self, request_id: str) -> None:
        """Delete a bulk (stage or unstage) request from dCache.

        Args:
            request_id: ID of the request, from
                :attr:`~ada.models.BulkRequest.request_id`.

        Raises:
            AdaNotFoundError: If the request does not exist.
        """
        self.staging.delete_request(request_id)

    # ---- System Information ----

    def whoami(self, timeout: Optional[float] = None) -> UserInfo:
        """Show how dCache identifies you with the current credentials.

        Args:
            timeout: Seconds to wait for dCache, instead of the default
                timeouts (30 seconds to connect, 300 for the answer).

        Returns:
            Your identity, with the status (``"AUTHENTICATED"`` when the
            credentials were accepted), user and group IDs, user name,
            and home and root directory.

        Example::

            info = client.whoami()
            print(info.status, info.username, info.home)
        """
        return self.system.whoami(timeout=timeout)

    def dcache_versions(self) -> list[str]:
        """Get the dCache version(s) running on the server.

        The services of a dCache instance can run different versions,
        e.g. during an upgrade.

        Returns:
            The versions found, sorted, without duplicates.
        """
        return self.system.dcache_versions()

    def space(self, poolgroup: Optional[str] = None) -> SpaceInfo | list[str]:
        """List the pool groups, or get the space of one pool group.

        A pool group is a set of storage nodes (pools) in dCache. To find
        the pool group(s) where a directory's data is stored, use
        :meth:`poolgroups_for_path`.

        Args:
            poolgroup: Name of a pool group. If not given, the names of
                all pool groups are returned.

        Returns:
            The names of all pool groups, or, with ``poolgroup``, its
            total, free, precious and removable space in bytes.

        Raises:
            AdaAPIError: If the pool group does not exist.

        Example::

            for name in client.poolgroups_for_path("/pnfs/example.org/data"):
                print(name, client.space(name).free)
        """
        return self.system.space(poolgroup)

    def poolgroups_for_path(self, path: str, writable: bool = False) -> list[str]:
        """Find the pool group(s) that dCache uses for the files in a directory.

        dCache may only read from some of them, e.g. pool groups for
        files that were staged from tape. Use ``writable=True`` to find
        out where new files are stored, and how much space there is.

        Only directories are accepted: a file that was moved keeps its
        data in its original pool group, so the result would not be
        reliable for files.

        Args:
            path: dCache path of a directory.
            writable: Return only the pool groups where dCache can store
                new files.

        Returns:
            Names of the pool groups, to use with :meth:`space`.

        Raises:
            AdaValidationError: If the path is a file.
            AdaNotFoundError: If the path does not exist, or no pool
                group (or, with ``writable``, no writable one) could be
                found for it.
        """
        return self.system.poolgroups_for_path(path, writable=writable)

    def quota(self) -> list[QuotaInfo]:
        """Get the storage quotas of your user and your primary group.

        Returns:
            One :class:`~ada.models.QuotaInfo` per quota that is set,
            with usage and limits in bytes for tape (custodial) and disk
            (replica) storage. Empty if no quota is set.
        """
        return self.system.quota()

    # ---- Token ----

    def view_token(self) -> dict:
        """Decode the current token, to see its properties.

        The token is decoded locally; its signature is not checked.

        Returns:
            The claims of an OIDC token (e.g. ``sub``, ``iss``,
            ``scope``, with ``exp``/``iat``/``nbf`` as ISO 8601 dates),
            or the caveats of a macaroon (e.g. ``before``, ``path``,
            ``activity``, ``ip``). If a macaroon has more than one
            caveat of the same kind, only the first is included; use
            :meth:`token_properties` to get them all. A macaroon without
            ``activity`` allows all activities.

        Raises:
            AdaAuthError: If the client does not use token
                authentication, or the token can't be decoded.

        Example::

            print(client.view_token().get("activity"))
        """
        return self.auth.view_token()

    def token_properties(self) -> list[tuple[str, Any]]:
        """Decode the current token, to see all its properties in order.

        Unlike :meth:`view_token`, this includes every caveat of a
        macaroon that has more than one of the same kind, because it was
        restricted further after it was issued. dCache applies them all.
        A repeated ``path`` is relative to the one before it:
        ``path:/a`` followed by ``path:/b`` gives access to ``/a/b``.

        The token is decoded locally; its signature is not checked.

        Returns:
            The (name, value) pairs of the claims (OIDC token) or
            caveats (macaroon). A macaroon without ``activity`` allows
            all activities.

        Raises:
            AdaAuthError: If the client does not use token
                authentication, or the token can't be decoded.

        Example::

            for name, value in client.token_properties():
                print(f"{name}: {value}")
        """
        return self.auth.token_properties()

    def get_macaroon(
        self,
        path: str,
        permissions: str | list[str] = DEFAULT_PERMISSIONS,
        duration: str = DEFAULT_DURATION,
        ip: Optional[str | list[str]] = None,
        chroot: bool = False,
        max_upload: Optional[str | int] = None,
    ) -> MacaroonResult:
        """Obtain a macaroon from dCache, to share data or delegate access.

        A macaroon is a bearer token that authorizes anyone who has it,
        within its restrictions (caveats). Give it as few permissions,
        as short a validity and as few client addresses as possible.
        For risky properties, see
        :func:`ada.services.macaroon.macaroon_warnings`.

        ADA first checks that the path exists and that you have access
        to it yourself, because a macaroon can't give more access than
        its owner has.

        The macaroon is issued by a WebDAV door, which is found
        automatically. You can't use a macaroon to obtain a new one:
        authenticate with an OIDC token, a netrc file or an X.509 proxy.

        Args:
            path: dCache path to restrict the macaroon to. Can start with
                a WebDAV door URL, e.g.
                ``"https://webdav.example.org:2880/pnfs/..."``, to use
                that door.
            permissions: Activities to allow, comma-separated or as a
                list: ``DOWNLOAD``, ``UPLOAD``, ``DELETE``, ``MANAGE``,
                ``LIST``, ``READ_METADATA``, ``UPDATE_METADATA``,
                ``STAGE``, or ``ALL``. With ``ALL``, the macaroon gets no
                ``activity`` caveat, which means that it allows all
                activities.
            duration: Validity, e.g. ``"30m"``, ``"12h"``, ``"7d"``,
                ``"1d12h"`` or ISO 8601 ``"PT12H"``. ``m`` means minutes;
                months and years are not supported. dCache may refuse a
                validity that is longer than it allows.
            ip: Client addresses and/or subnets that may use the
                macaroon, comma-separated or as a list, e.g.
                ``"192.0.2.0/24,2001:db8::/32"``; ``"auto"`` for this
                system's public address(es), also combined with others,
                e.g. ``"auto,192.0.2.0/24"``. Defaults to the
                ``macaroon_ip`` config setting, if set.
            chroot: Make ``path`` the root directory of the macaroon (a
                ``root:`` caveat), so paths are relative to it and the
                directories above it are hidden. Otherwise, the macaroon
                only gives access to ``path`` (a ``path:`` caveat).
            max_upload: Maximum size of an uploaded file, in bytes or
                with a unit, e.g. ``"10G"`` (10^9 bytes) or ``"10Gi"``
                (2^30 bytes).

        Returns:
            The macaroon, a link to use it with, and its properties.

        Raises:
            AdaAuthError: If the client authenticates with a macaroon; or
                if, with netrc
                authentication, dCache doesn't name the given door and
                the netrc file has no entry for it.
            AdaValidationError: If an argument is invalid, e.g. an
                unknown permission or an invalid duration.
            AdaTransferError: If no WebDAV door is found.
            AdaAuthenticationError: If dCache rejected the credentials.
            AdaPathError: If the path doesn't exist. With ``UPLOAD`` or
                ``MANAGE``, which can create it, only its directory must
                exist; the result's ``path_exists`` is then False.
            AdaForbiddenError: If you have no access to the path yourself
                (or can't list it, when asking for ``LIST``), or dCache
                refused to issue the macaroon for the path.
            AdaAPIError: If the door doesn't issue macaroons, or returns
                another error.

        Example::

            result = client.get_macaroon(
                "/pnfs/example.org/data/run1", permissions="DOWNLOAD,LIST",
                duration="7d", ip="192.0.2.0/24")
            print(result.link)
        """
        return self.macaroons.get_macaroon(
            path,
            permissions=permissions,
            duration=duration,
            ip=ip,
            chroot=chroot,
            max_upload=max_upload,
        )

    def revoke_macaroon(
        self, macaroon: Optional[str] = None, door: Optional[str] = None
    ) -> MacaroonRevocation:
        """Revoke a macaroon, so that dCache refuses it from now on.

        Revocation is a last resort, e.g. when a macaroon has leaked. The
        best protection is to restrict a macaroon as much as possible
        when you obtain it (path, permissions, duration, IP addresses).

        You can only revoke macaroons that you obtained yourself.
        Authenticate as the same user: with the macaroon itself (if its
        IP caveat allows this system), or with an OIDC token, a netrc
        file or an X.509 proxy. dCache limits how many macaroons a user
        can revoke (by default 100); a revoked macaroon no longer counts
        once it would have expired anyway.

        An expired macaroon is not revoked: it can't be used anymore
        anyway. Neither is a macaroon that dCache already refuses as
        revoked: ADA checks this first, with the macaroon itself.

        Args:
            macaroon: The macaroon to revoke. Defaults to the macaroon
                the client authenticates with.
            door: The WebDAV door to send the request to, e.g.
                ``"https://webdav.example.org:2880"``. Found
                automatically if not given. The macaroon must have been
                issued by the same dCache instance.

        Returns:
            The outcome, with ``status`` ``MacaroonRevocation.REVOKED``;
            ``MacaroonRevocation.ALREADY_REVOKED`` if it was revoked
            before; or ``MacaroonRevocation.EXPIRED`` if it has expired.

        Raises:
            AdaValidationError: If no macaroon is given and the client
                doesn't authenticate with one, or it is not a macaroon,
                or it has no Issue ID (``iid`` caveat).
            AdaAuthError: If, with netrc
                authentication, dCache doesn't name the given door and
                the netrc file has no entry for it.
            AdaTransferError: If no WebDAV door is found.
            AdaAuthenticationError: If dCache rejected the credentials.
            AdaForbiddenError: If the macaroon belongs to another user.
            AdaAPIError: If dCache doesn't support revocation (HTTP 501),
                the limit of revocations has been reached (HTTP 429 or
                503), or dCache returned another error.

        Example::

            with AdaClient(tokenfile="~/macaroon.conf") as client:
                result = client.revoke_macaroon()
                print(f"Revoked macaroon {result.iid}")
        """
        return self.macaroons.revoke_macaroon(macaroon, door=door)

    # ---- Lifecycle ----

    def close(self) -> None:
        """Close the network connections.

        Not needed when the client is used as a context manager
        (``with AdaClient(...) as client:``).
        """
        self._api.close()

    def __enter__(self) -> AdaClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
