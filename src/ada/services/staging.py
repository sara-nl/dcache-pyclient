"""Staging service: bringing files from tape to disk, and releasing them.

Staging creates a bulk request in dCache that copies files from tape to
disk and pins them there for a while. Unstaging releases the pins, so
dCache may remove the disk copies. Both run in the background in dCache;
their bulk requests can be followed and deleted.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Optional

from ada.exceptions import (
    AdaAPIError,
    AdaForbiddenError
)
from ada.models import BulkRequest, BulkRequestStatus
from ada.utils import parse_lifetime, resolve_paths
from ada.services.namespace import NamespaceService

if TYPE_CHECKING:
    import httpx

    from ada.core.api import DcacheAPI

logger = logging.getLogger("ada.services.staging")

#: For each value of ``expandDirectories``: how many paths dCache accepts
#: in one bulk request by default, and the dCache setting for it.
_DEFAULT_LIMITS = {
    "NONE": (500, "bulk.limits.max.targets-per-flat-request"),
    "TARGETS": (10, "bulk.limits.max.targets-per-shallow-request"),
    "ALL": (1, "bulk.limits.max.targets-per-recursive-request"),
}


class StagingService:
    """Stage and unstage operations for dCache tape-backed storage.

    Args:
        api: Client for the dCache REST API.
        namespace: Namespace service to check path types with. Created
            when needed if not given.
    """

    def __init__(self, api: DcacheAPI, namespace: Optional[NamespaceService] = None) -> None:
        self._api = api
        self._namespace = namespace

    def _get_namespace(self) -> NamespaceService:
        if self._namespace is None:
            self._namespace = NamespaceService(self._api)
        return self._namespace

    def stage(
        self,
        paths: Optional[str | list[str]] = None,
        recursive: bool = False,
        lifetime: str = "7D",
        from_file: Optional[str] = None,
    ) -> BulkRequest:
        """Stage files from tape, so they are online (on disk) to be read.

        Staging also pins the files: dCache keeps the online copy at
        least until the pin lifetime has passed. Give either ``paths`` or
        ``from_file``.

        Args:
            paths: dCache path, or list of paths, of the files or
                directories to stage. For a directory, the files in it
                are staged.
            recursive: For directories, also stage the files in their
                subdirectories.
            lifetime: How long the files stay pinned, as a number with a
                unit: S, M, H or D, e.g. ``"12H"`` or ``"7D"``.
            from_file: Local file with one dCache path per line.

        Returns:
            The bulk request that dCache created.

        Raises:
            AdaValidationError: If the lifetime is not valid, both or
                neither of ``paths`` and ``from_file`` are given, or
                ``from_file`` contains no paths.
            FileNotFoundError: If ``from_file`` does not exist.
            AdaForbiddenError: If the macaroon gives no access to a path,
                or dCache refuses the request (HTTP 403, 413 or 422), e.g.
                because staging directories (recursively) is not allowed,
                or because there are too many paths.
            AdaAPIError: If the request fails otherwise.
        """
        lifetime_value, lifetime_unit = parse_lifetime(lifetime)
        target_paths = resolve_paths(paths, from_file)
        self._api.check_paths(target_paths)

        # Determine expand mode based on recursive flag
        if recursive:
            expand = "ALL"
        else:
            # Check if any path is a directory
            ns = self._get_namespace()
            has_dir = any(ns.is_dir(p) for p in target_paths)
            expand = "TARGETS" if has_dir else "NONE"

        lifetime_millis = self._lifetime_to_millis(lifetime_value, lifetime_unit)

        body = {
            "activity": "PIN",
            "target": target_paths,
            "arguments": {
                "lifetime": str(lifetime_millis),
                "lifetimeUnit": "MILLISECONDS",
            },
            "expandDirectories": expand,
        }

        response = self._api.post_raw("bulk-requests", json=body)

        if response.status_code >= 400:
            raise _bulk_error(response, "stage", expand, len(target_paths))

        # Extract request ID from Location header or response body
        request_url = response.headers.get("request-url", "")
        request_id = request_url.rsplit("/", 1)[-1] if request_url else ""

        if not request_id:
            try:
                data = response.json()
                request_id = str(data.get("id", data.get("uid", "")))
                request_url = data.get("url", request_url)
            except Exception:
                pass

        return BulkRequest(
            request_id=request_id,
            request_url=request_url,
            activity="PIN",
            targets=tuple(target_paths),
        )

    def unstage(
        self,
        paths: Optional[str | list[str]] = None,
        recursive: bool = False,
        request_id: Optional[str] = None,
        from_file: Optional[str] = None,
    ) -> BulkRequest:
        """Unstage files: release their pins, so dCache may remove the disk copy.

        Give either ``paths`` or ``from_file``.

        Args:
            paths: dCache path, or list of paths, of the files or
                directories to unstage. For a directory, the files in it
                are unstaged.
            recursive: For directories, also unstage the files in their
                subdirectories.
            request_id: Only release the pin created by this earlier
                stage request. By default, all pins of the files are
                released.
            from_file: Local file with one dCache path per line.

        Returns:
            The bulk request that dCache created.

        Raises:
            AdaValidationError: If both or neither of ``paths`` and
                ``from_file`` are given, or ``from_file`` contains no
                paths.
            FileNotFoundError: If ``from_file`` does not exist.
            AdaForbiddenError: If the macaroon gives no access to a path,
                or dCache refuses the request (HTTP 403, 413 or 422), e.g.
                because unstaging directories (recursively) is not allowed,
                or because there are too many paths.
            AdaAPIError: If the request fails otherwise.
        """
        target_paths = resolve_paths(paths, from_file)
        self._api.check_paths(target_paths)

        if recursive:
            expand = "ALL"
        else:
            ns = self._get_namespace()
            has_dir = any(ns.is_dir(p) for p in target_paths)
            expand = "TARGETS" if has_dir else "NONE"

        body: dict = {
            "activity": "UNPIN",
            "target": target_paths,
            "expandDirectories": expand,
        }

        if request_id:
            body["arguments"] = {"id": request_id}

        response = self._api.post_raw("bulk-requests", json=body)

        if response.status_code >= 400:
            raise _bulk_error(response, "unstage", expand, len(target_paths))

        request_url = response.headers.get("request-url", "")
        rid = request_url.rsplit("/", 1)[-1] if request_url else ""

        if not rid:
            try:
                data = response.json()
                rid = str(data.get("id", data.get("uid", "")))
            except Exception:
                pass

        return BulkRequest(
            request_id=rid,
            request_url=request_url,
            activity="UNPIN",
            targets=tuple(target_paths),
        )

    def stat_request(self, request_id: str) -> BulkRequestStatus:
        """Get the status of a bulk request.

        Args:
            request_id: ID of the request.

        Returns:
            The status of the request and of each file in it.

        Raises:
            AdaNotFoundError: If the request does not exist.
        """
        data = self._api.get(f"bulk-requests/{request_id}")
        return BulkRequestStatus(
            uid=data.get("uid", data.get("id", request_id)),
            status=data.get("status", "UNKNOWN"),
            targets=tuple(data.get("targets", [])),
            raw=data,
        )

    def delete_request(self, request_id: str) -> None:
        """Delete a bulk request.

        Args:
            request_id: ID of the request.

        Raises:
            AdaNotFoundError: If the request does not exist.
        """
        self._api.delete(f"bulk-requests/{request_id}")

    # ---- Internal ----

    @staticmethod
    def _lifetime_to_millis(value: int, unit: str) -> int:
        """Convert lifetime value and unit to milliseconds."""
        multipliers = {"S": 1000, "M": 60_000, "H": 3_600_000, "D": 86_400_000}
        return value * multipliers.get(unit, 86_400_000)


def _bulk_error(
    response: httpx.Response, action: str, expand: str, count: int
) -> AdaAPIError:
    """Build the error for a bulk request that dCache refused.

    dCache doesn't say why. It answers 413 (403 in dCache 9.2) if it
    doesn't allow the directory expansion, and also if there are too many
    paths. So name the most likely cause, given dCache's default settings.

    Args:
        response: The response, with an HTTP error status.
        action: ``"stage"`` or ``"unstage"``.
        expand: The ``expandDirectories`` of the request.
        count: The number of paths in the request.

    Returns:
        The error, to be raised by the caller.
    """
    status = response.status_code
    if status == 429:
        return AdaAPIError(
            f"dCache refused to {action}: you have too many unfinished requests. "
            "Wait until some have finished, and try again. dCache administrators "
            "can change the limit with 'bulk.limits.max-requests-per-user'.",
            status_code=status,
            response_body=response.text,
        )
    if status not in (403, 413, 422):
        return AdaAPIError(
            f"{action.capitalize()} request failed: {response.text[:200]}",
            status_code=status,
            response_body=response.text,
        )

    limit, limit_setting = _DEFAULT_LIMITS[expand]
    if count > limit or (expand == "NONE" and status == 413):
        kind = {
            "NONE": "",
            "TARGETS": " if there is a directory among them",
            "ALL": " with --recursive",
        }[expand]
        paths = "1 path" if limit == 1 else f"{limit} paths"
        message = (
            f"dCache refused to {action} {count} paths in one request. By default, it "
            f"accepts at most {paths}{kind}. Try fewer paths at a time. dCache "
            f"administrators can change the limit with '{limit_setting}'."
        )
        if expand == "ALL":
            message += (
                " If one directory is refused too, dCache doesn't allow --recursive: "
                "that needs 'bulk.allowed-directory-expansion=ALL'."
            )
    elif expand == "ALL":
        message = (
            f"dCache refused to {action} recursively. It probably doesn't allow this. "
            "Try without --recursive, for each subdirectory. If you need --recursive, "
            "ask your dCache administrators to set 'bulk.allowed-directory-expansion=ALL'."
        )
    elif expand == "TARGETS":
        message = (
            f"dCache refused to {action} a directory. It probably doesn't allow this. "
            f"Try to {action} the files themselves. If you need directories, ask your "
            "dCache administrators to set 'bulk.allowed-directory-expansion=TARGETS'."
        )
    else:
        message = f"dCache refused to {action}: {response.text[:200]}"
    return AdaForbiddenError(message, response_body=response.text, status_code=status)
