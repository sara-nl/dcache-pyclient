"""Namespace service: file and directory operations on dCache.

Handles list, longlist, stat, mkdir, mv and delete, and has helper
methods, also used by other services, to check the type of a path and
to walk through directories.
"""

from __future__ import annotations

import logging
import posixpath
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Optional

from ada.exceptions import (
    AdaForbiddenError,
    AdaNotFoundError,
    AdaPathError,
    AdaValidationError,
)
from ada.models import Checksum, FileInfo, FileType, Locality
from ada.utils import encode_path, resolve_paths, confirm_deletion

if TYPE_CHECKING:
    from ada.api import DcacheAPI

logger = logging.getLogger("ada.services.namespace")

#: Maximum number of directory levels that a recursive mkdir creates at once.
MAX_RECURSIVE_MKDIR = 10


#: Maximum number of symlinks to name in an error message.
_MAX_LINKS_SHOWN = 10


def _symlinks_inside_message(path: str, links: list[str]) -> str:
    """The error for a directory that can't be deleted because of symlinks."""
    shown = "".join(f"\n    {link}" for link in links[:_MAX_LINKS_SHOWN])
    if len(links) > _MAX_LINKS_SHOWN:
        shown += f"\n    ... and {len(links) - _MAX_LINKS_SHOWN} more"
    return (
        f"'{path}' contains symlinks. ADA can't delete these, because dCache "
        "would delete the files and directories that they point to. Nothing "
        "has been deleted. First delete the symlinks through an NFS mount of "
        f"dCache:{shown}"
    )


class NamespaceService:
    """File and directory operations on the dCache namespace.

    Args:
        api: Client for the dCache REST API.
    """

    def __init__(self, api: DcacheAPI) -> None:
        self._api = api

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
        """
        file_type = self.get_file_type(path)
        if file_type == FileType.DIR:
            self._api.check_activity(f"list directory '{path}'", "LIST")
            data = self._api.get(
                f"namespace/{self._enc(path)}", params={"children": "true"}
            )
            result = []
            for child in data.get("children", []):
                name = child["fileName"]
                if child["fileType"] == "DIR":
                    name += "/"
                result.append(name)
            return sorted(result)
        return [path.rsplit("/", 1)[-1]]

    def longlist(
            self,
            paths: Optional[str | list[str]] = None,
            from_file: Optional[str] = None
            ) -> list[FileInfo]:
        """Get details (size, modification time, QoS, locality) of files.

        For a directory, its files and subdirectories are listed (not
        recursively). Give either ``paths`` or ``from_file``.

        Args:
            paths: dCache path, or list of paths, of files or directories.
            from_file: Local file with one dCache path per line.

        Returns:
            A :class:`~ada.models.FileInfo` for each file or subdirectory.

        Raises:
            AdaValidationError: If both or neither of ``paths`` and
                ``from_file`` are given, or ``from_file`` contains no
                paths.
            AdaNotFoundError: If a path does not exist.
        """

        # Get list of paths
        target_paths = resolve_paths(paths, from_file)
        self._api.check_paths(target_paths)

        results: list[FileInfo] = []
        for path in target_paths:
            file_type = self.get_file_type(path)
            if file_type == FileType.DIR:
                self._api.check_activity(f"list directory '{path}'", "LIST")
                data = self._api.get(
                    f"namespace/{self._enc(path)}",
                    params={"children": "true", "locality": "true", "qos": "true"},
                )
                for child in data.get("children", []):
                    results.append(self._parse_file_info(child, parent=path))
            else:
                data = self._api.get(
                    f"namespace/{self._enc(path)}",
                    params={"locality": "true", "qos": "true"},
                )
                results.append(self._parse_file_info(data, explicit_path=path))
        return results

    def stat(self, path: str) -> dict:
        """Get all metadata of a file or directory, as dCache returns it.

        Returns the full API response as-is (locality, locations, QoS,
        xattr, labels, checksums, storage class/HSM, access latency,
        retention policy, ownership/timestamps, etc.) rather than a
        curated subset, so fields a future dCache version adds show up
        automatically.

        Args:
            path: dCache path of a file or directory.

        Returns:
            The metadata, with dCache's field names.

        Raises:
            AdaNotFoundError: If the path does not exist.
        """
        return self._api.get(
            f"namespace/{self._enc(path)}",
            params={
                "locality": "true",
                "locations": "true",
                "qos": "true",
                "xattr": "true",
                "labels": "true",
                "checksum": "true",
                "optional": "true",
            },
        )

    def mkdir(self, path: str, recursive: bool = False, _depth: int = 0) -> str:
        """Create a directory.

        Args:
            path: dCache path of the directory to create.
            recursive: Also create missing parent directories, at most
                :data:`MAX_RECURSIVE_MKDIR` levels at once.

        Returns:
            ``"created"``, or ``"already exists"`` if the directory
            already existed.

        Raises:
            AdaValidationError: If more than :data:`MAX_RECURSIVE_MKDIR`
                directory levels would have to be created.
            AdaPathError: If the parent does not exist and ``recursive``
                is False.
        """
        if _depth > MAX_RECURSIVE_MKDIR:
            raise AdaValidationError(
                f"Maximum number of directories that can be created at once "
                f"is {MAX_RECURSIVE_MKDIR}."
            )

        # Check if already exists
        try:
            ft = self.get_file_type(path)
            if ft == FileType.DIR:
                return "already exists"
        except AdaNotFoundError:
            pass

        self._api.check_activity(f"create directory '{path}'", "UPLOAD", "MANAGE")
        parent = str(PurePosixPath(path).parent)
        name = PurePosixPath(path).name

        # Check parent exists
        try:
            self.get_file_type(parent)
        except AdaNotFoundError as exc:
            if recursive and len(parent) > 1:
                logger.info("Parent dir '%s' does not exist. Creating it.", parent)
                self.mkdir(parent, recursive=True, _depth=_depth + 1)
            else:
                raise AdaPathError(
                    f"Parent directory '{parent}' does not exist. "
                    f"Use --recursive to create it."
                ) from exc

        self._api.post(
            f"namespace/{self._enc(parent)}",
            json={"action": "mkdir", "name": name},
        )
        return "created"

    def mv(self, source: str, destination: str, check_symlink: bool = True) -> str:
        """Move or rename a file or directory.

        dCache follows symlinks, so moving one would move its target.
        That's why ADA refuses a symlink.

        Args:
            source: Current dCache path.
            destination: New dCache path. Must not exist yet.
            check_symlink: Check that ``source`` is not a symlink. This
                takes a listing of its parent directory.

        Returns:
            ``"moved"``.

        Raises:
            AdaPathError: If the destination already exists, or the source
                is a symlink.
            AdaNotFoundError: If the source does not exist.
            AdaTokenPermissionError: If the macaroon doesn't allow it.
        """
        self._api.check_activity(f"move '{source}'", "MANAGE")
        try:
            self.get_file_type(destination)
            raise AdaPathError(f"Target '{destination}' already exists.")
        except AdaNotFoundError:
            pass  # Expected — destination should not exist
        except AdaPathError:
            raise

        if check_symlink:
            self._refuse_symlink(source, "move")
        self._api.post(
            f"namespace/{self._enc(source)}",
            json={"action": "mv", "destination": destination},
        )
        return "moved"

    def delete(
        self,
        path: str,
        recursive: bool = False,
        force: bool = False,
        check_symlink: bool = True,
    ) -> None:
        """Delete a file or directory.

        dCache follows symlinks, so deleting one would delete its target.
        That's why ADA refuses a symlink, and a directory that contains
        one, before anything is deleted.

        Args:
            path: dCache path of a file or directory.
            recursive: Required to delete a directory: deletes the
                directory with all its contents.
            force: Don't ask on the terminal for confirmation before
                each subdirectory is deleted.
            check_symlink: Check that ``path`` itself is not a symlink.
                This takes a listing of its parent directory.

        Raises:
            AdaPathError: If the path is a directory and ``recursive``
                is False, or if it is or contains a symlink.
            AdaNotFoundError: If the path does not exist.
            SystemExit: If the user does not confirm the deletion.
        """
        is_dir = self.get_file_type(path) == FileType.DIR
        if is_dir and not recursive:
            raise AdaPathError(
                f"'{path}' is a directory, use --recursive to delete it."
            )
        self._api.check_activity(f"delete '{path}'", "DELETE")
        if is_dir:
            self._api.check_activity(f"list the contents of '{path}', to delete them", "LIST")
        if check_symlink:
            self._refuse_symlink(path, "delete")
        if not is_dir:
            self._delete_single(path)
            return

        # List everything first, so that nothing is deleted if there is a
        # symlink somewhere.
        contents: dict[str, list[tuple[str, str]]] = {}
        self._collect_contents(path, contents)
        links = [
            child for children in contents.values()
            for child, file_type in children if file_type == FileType.LINK
        ]
        if links:
            raise AdaPathError(_symlinks_inside_message(path, links))
        self._delete_contents(path, contents, force)

    def _collect_contents(
        self, path: str, contents: dict[str, list[tuple[str, str]]]
    ) -> None:
        """List a directory and its subdirectories.

        Args:
            path: dCache path of the directory.
            contents: Gets the path and type of each child, by directory.
        """
        base = path.rstrip("/")
        data = self._api.get(
            f"namespace/{self._enc(path)}", params={"children": "true"}
        )
        children = [
            (f"{base}/{child['fileName']}", child["fileType"])
            for child in data.get("children", [])
        ]
        contents[path] = children
        for child_path, file_type in children:
            if file_type == FileType.DIR:
                self._collect_contents(child_path, contents)

    def _delete_contents(
        self, path: str, contents: dict[str, list[tuple[str, str]]], force: bool
    ) -> None:
        """Delete a directory and what was found in it by :meth:`_collect_contents`."""
        for child_path, file_type in contents[path]:
            if file_type == FileType.REGULAR:
                self._delete_single(child_path)
            elif file_type == FileType.DIR:
                if not force and not confirm_deletion(path):
                    raise SystemExit(f"Deleting '{path}' aborted.")
                self._delete_contents(child_path, contents, force)
        self._delete_single(path)

    def _refuse_symlink(self, path: str, action: str) -> None:
        """Refuse to delete or move a symlink.

        dCache would delete or move its target instead, and leave the
        symlink (https://github.com/dCache/dcache/issues/8435). For the
        path itself, dCache gives the type of the target. Only a listing
        of the parent directory shows the type ``LINK``.

        If the parent directory can't be listed, ADA can't tell, and the
        path is not refused: some projects don't allow listing.

        Args:
            path: dCache path.
            action: ``"delete"`` or ``"move"``, for the error message.

        Raises:
            AdaPathError: If the path is a symlink.
        """
        clean = posixpath.normpath("/" + path.lstrip("/"))
        parent, name = posixpath.split(clean)
        if not name:
            return
        try:
            data = self._api.get(
                f"namespace/{self._enc(parent)}", params={"children": "true"}
            )
        except (AdaForbiddenError, AdaNotFoundError) as exc:
            logger.debug("Can't check whether '%s' is a symlink: %s", path, exc)
            return
        for child in data.get("children", []):
            if child["fileName"] == name and child["fileType"] == FileType.LINK:
                raise AdaPathError(
                    f"'{path}' is a symlink. dCache would {action} the file or "
                    "directory that it points to, and leave the symlink itself, "
                    f"so ADA refuses this. To {action} the target, give its own "
                    f"path. To {action} the symlink, use an NFS mount of dCache."
                )


    # ---- Helper Methods (also used by other services) ----

    def get_file_type(self, path: str) -> FileType:
        """Get the type of a path: file, directory or link.

        Args:
            path: dCache path.

        Returns:
            The type.

        Raises:
            AdaNotFoundError: If the path does not exist.
            AdaPathError: If dCache does not report a type.
        """
        data = self._api.get(f"namespace/{self._enc(path)}")
        if isinstance(data, dict) and "fileType" in data:
            return FileType(data["fileType"])
        raise AdaPathError(f"Cannot determine file type for '{path}'")

    def is_dir(self, path: str) -> bool:
        """Check whether a path is a directory.

        Args:
            path: dCache path.

        Returns:
            True for a directory. False for anything else, including a
            path that doesn't exist or can't be checked.
        """
        try:
            return self.get_file_type(path) == FileType.DIR
        except Exception:
            return False

    def is_online(self, path: str) -> bool:
        """Check whether a file is online, i.e. on disk and not only on tape.

        Args:
            path: dCache path of a file.

        Returns:
            True if the file's locality includes ``ONLINE``.

        Raises:
            AdaNotFoundError: If the path does not exist.
        """
        data = self._api.get(
            f"namespace/{self._enc(path)}",
            params={"locality": "true", "qos": "true"},
        )
        locality = data.get("fileLocality", "")
        return "ONLINE" in locality

    def get_pnfs_id(self, path: str) -> str:
        """Get dCache's internal ID (PNFS ID) of a file or directory.

        Args:
            path: dCache path.

        Returns:
            The PNFS ID, or an empty string if dCache doesn't report one.

        Raises:
            AdaNotFoundError: If the path does not exist.
        """
        data = self._api.get(f"namespace/{self._enc(path)}")
        return data.get("pnfsId", "")

    def get_subdirs(self, path: str) -> list[str]:
        """Get the names of the subdirectories in a directory.

        Args:
            path: dCache path of a directory.

        Returns:
            The names, without the directory path.

        Raises:
            AdaNotFoundError: If the path does not exist.
        """
        data = self._api.get(
            f"namespace/{self._enc(path)}", params={"children": "true"}
        )
        return [
            child["fileName"]
            for child in data.get("children", [])
            if child.get("fileType") == "DIR"
        ]

    def get_files_in_dir(self, path: str) -> list[str]:
        """Get the names of the files in a directory.

        Args:
            path: dCache path of a directory.

        Returns:
            The names of the regular files (not subdirectories or
            links), without the directory path.

        Raises:
            AdaNotFoundError: If the path does not exist.
        """
        data = self._api.get(
            f"namespace/{self._enc(path)}", params={"children": "true"}
        )
        return [
            child["fileName"]
            for child in data.get("children", [])
            if child.get("fileType") == "REGULAR"
        ]

    def with_files_in_dir(
        self, path: str, recursive: bool = False
    ) -> list[str]:
        """Get the full paths of the files in a directory.

        Args:
            path: dCache path of a directory.
            recursive: Also include the files in subdirectories.

        Returns:
            The paths of the regular files.

        Raises:
            AdaNotFoundError: If the path does not exist.
        """
        files: list[str] = []
        base = path.rstrip("/")
        for fname in self.get_files_in_dir(path):
            files.append(f"{base}/{fname}")
        if recursive:
            for subdir in self.get_subdirs(path):
                subpath = f"{base}/{subdir}"
                files.extend(self.with_files_in_dir(subpath, recursive=True))
        return files

    # ---- Internal ----

    def _delete_single(self, path: str) -> None:
        """Delete a single file or empty directory."""
        self._api.delete(f"namespace/{self._enc(path)}")

    @staticmethod
    def _enc(path: str) -> str:
        return encode_path(path)

    @staticmethod
    def _parse_file_info(
        data: dict,
        parent: str = "",
        explicit_path: str = "",
    ) -> FileInfo:
        """Parse API response into a FileInfo dataclass."""
        if explicit_path:
            path = explicit_path
        elif parent:
            path = f"{parent.rstrip('/')}/{data['fileName']}"
        else:
            path = data.get("fileName", data.get("path", ""))

        return FileInfo(
            path=path,
            file_type=FileType(data.get("fileType", "REGULAR")),
            size=data.get("size"),
            mtime=NamespaceService._parse_timestamp(data, "mtime"),
            pnfs_id=data.get("pnfsId"),
            current_qos=data.get("currentQos"),
            target_qos=data.get("targetQos"),
            locality=NamespaceService._parse_locality(data),
            labels=tuple(data.get("labels", [])),
            extended_attributes=data.get("extendedAttributes", {}),
            checksums=NamespaceService._parse_checksums(path, data),
        )

    @staticmethod
    def _parse_timestamp(data: dict, key: str) -> Optional[datetime]:
        if key not in data:
            return None
        try:
            return datetime.fromtimestamp(data[key] / 1000, tz=timezone.utc)
        except (OSError, ValueError):
            return None

    @staticmethod
    def _parse_locality(data: dict) -> Optional[Locality]:
        if "fileLocality" not in data:
            return None
        try:
            return Locality(data["fileLocality"])
        except ValueError:
            return None

    @staticmethod
    def _parse_checksums(path: str, data: dict) -> tuple[Checksum, ...]:
        return tuple(
            Checksum(path=path, checksum_type=c.get("type", ""), value=c.get("value", ""))
            for c in data.get("checksums", [])
        )
