"""Checksum service: get the checksums that dCache stored for files.

dCache stores Adler32 and/or MD5 checksums. Checksums can be retrieved
for files, for the files in a directory (recursively if wanted), or for
the paths listed in a local file.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Optional

from ada.models import Checksum, FileType
from ada.utils import encode_path, resolve_paths

if TYPE_CHECKING:
    from ada.api import DcacheAPI

logger = logging.getLogger("ada.services.checksum")


class ChecksumService:
    """Checksum retrieval for dCache files.

    Args:
        api: Client for the dCache REST API.
    """

    def __init__(self, api: DcacheAPI) -> None:
        self._api = api

    def get(
        self,
        paths: Optional[str | list[str]] = None,
        recursive: bool = False,
        from_file: Optional[str] = None,
    ) -> list[Checksum]:
        """Get the checksums that dCache stored for files.

        For a directory, the checksums of its files are returned (and,
        with ``recursive``, those in its subdirectories). Give either
        ``paths`` or ``from_file``.

        This takes one API request per path, plus one per subdirectory
        with ``recursive``: a directory listing includes the checksums
        of the files in it.

        Args:
            paths: dCache path, or list of paths, of files or directories.
            recursive: Also include files in subdirectories.
            from_file: Local file with one dCache path per line.

        Returns:
            A :class:`~ada.models.Checksum` for each checksum found. A
            file can have more than one, e.g. both Adler32 and MD5.

        Raises:
            AdaValidationError: If both or neither of ``paths`` and
                ``from_file`` are given, or ``from_file`` contains no
                paths.
            AdaNotFoundError: If a path does not exist.
            FileNotFoundError: If ``from_file`` does not exist.
        """
        results: list[Checksum] = []
        for path in resolve_paths(paths, from_file):
            data = self._get_with_checksums(path)
            if data.get("fileType") == FileType.DIR.value:
                results.extend(self._checksums_in_dir(path, data, recursive))
            else:
                results.extend(_parse_checksums(path, data))
        return results

    def _get_with_checksums(self, path: str) -> dict:
        """Get a path's metadata with checksums; for a directory, also
        its children with their checksums."""
        return self._api.get(
            f"namespace/{encode_path(path)}",
            params={"children": "true", "checksum": "true"},
        )

    def _checksums_in_dir(
        self, path: str, data: dict, recursive: bool
    ) -> list[Checksum]:
        """Get the checksums of the files in a directory listing, and with
        ``recursive`` those in its subdirectories, which are listed after
        the files."""
        base = path.rstrip("/")
        results: list[Checksum] = []
        subdirs: list[str] = []
        for child in data.get("children", []):
            child_path = f"{base}/{child['fileName']}"
            if child.get("fileType") == FileType.REGULAR.value:
                results.extend(_parse_checksums(child_path, child))
            elif recursive and child.get("fileType") == FileType.DIR.value:
                subdirs.append(child_path)
        for subdir in subdirs:
            results.extend(
                self._checksums_in_dir(
                    subdir, self._get_with_checksums(subdir), recursive
                )
            )
        return results


def _parse_checksums(path: str, data: dict) -> list[Checksum]:
    """Get the checksums from the metadata of a file."""
    return [
        Checksum(
            path=path,
            checksum_type=cs.get("type", ""),
            value=cs.get("value", ""),
        )
        for cs in data.get("checksums", [])
    ]
