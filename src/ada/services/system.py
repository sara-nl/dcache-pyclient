"""System service: your identity, the dCache version, space and quotas."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Optional

from ada.exceptions import AdaNotFoundError, AdaValidationError
from ada.models import QuotaInfo, SpaceInfo, UserInfo
from ada.utils import encode_path

if TYPE_CHECKING:
    from ada.api import DcacheAPI

logger = logging.getLogger("ada.services.system")


class SystemService:
    """System information from the dCache API.

    Args:
        api: Client for the dCache REST API.
    """

    def __init__(self, api: DcacheAPI) -> None:
        self._api = api

    def whoami(self, timeout: Optional[float] = None) -> UserInfo:
        """Get how dCache identifies you with the current credentials.

        Args:
            timeout: Seconds to wait for dCache, instead of the default
                timeouts.

        Returns:
            Your identity, with the status (``"AUTHENTICATED"`` when the
            credentials were accepted), user and group IDs, user name,
            and home and root directory.
        """
        data = self._api.get("user", timeout=timeout)
        return UserInfo(
            status=data.get("status", ""),
            uid=data.get("uid"),
            gids=tuple(data.get("gids", [])),
            username=data.get("username"),
            home=data.get("homeDirectory") or data.get("home"),
            root=data.get("rootDirectory") or data.get("root"),
            raw=data,
        )

    def dcache_versions(self) -> list[str]:
        """Get the dCache version(s) running on this instance.

        Each dCache cell (service) can report its own version, so this
        returns the sorted set of unique versions found across all cells.

        Returns:
            The versions, sorted, without duplicates.
        """
        data = self._api.get("cells")
        versions = {
            item.get("version") for item in data if item.get("version")
        } if isinstance(data, list) else set()
        return sorted(versions)

    def check_authenticated(self) -> bool:
        """Check whether dCache accepts the credentials.

        Returns:
            False if dCache treats you as anonymous, True otherwise.

        Raises:
            AdaAuthenticationError: If dCache rejected the credentials.
        """
        data = self._api.get("user")
        status = data.get("status", "")
        if status == "ANONYMOUS":
            return False
        return True

    def space(self, poolgroup: Optional[str] = None) -> SpaceInfo | list[str]:
        """List the pool groups, or get the space of one pool group.

        Args:
            poolgroup: Name of a pool group. If not given, the names of
                all pool groups are returned.

        Returns:
            The names of all pool groups, or, with ``poolgroup``, its
            space in bytes.

        Raises:
            AdaAPIError: If the pool group does not exist.
        """
        if poolgroup:
            data = self._api.get(f"poolgroups/{poolgroup}/space")
            group_space = data.get("groupSpaceData", {})
            return SpaceInfo(
                total=group_space.get("total", 0),
                free=group_space.get("free", 0),
                precious=group_space.get("precious", 0),
                removable=group_space.get("removable", 0),
            )
        # List all pool groups
        data = self._api.get("poolgroups")
        return [item.get("name", str(item)) for item in data]

    def poolgroups_for_path(self, path: str, writable: bool = False) -> list[str]:
        """Resolve which pool group(s) serve a namespace directory.

        See :meth:`poolgroup_access` for how they are found.

        Args:
            path: dCache path of a directory.
            writable: Return only the pool groups where dCache can store
                new files, not those that it only reads from.

        Returns:
            Names of the pool groups, to use with :meth:`space`.

        Raises:
            AdaValidationError: If path is a file, not a directory.
            AdaNotFoundError: If no (writable) pool group could be found.
        """
        access = self.poolgroup_access(path)
        if not writable:
            return list(access)
        poolgroups = [name for name, can_write in access.items() if can_write]
        if not poolgroups:
            raise AdaNotFoundError(
                f"No writable pool group found for path '{path}'. dCache only "
                f"reads from: {', '.join(access)}."
            )
        return poolgroups

    def poolgroup_access(self, path: str) -> dict[str, bool]:
        """Find the pool groups of a directory, and whether they are writable.

        Follows the same chain dCache itself uses to pick a pool group
        for a path: storage class + HSM identify a storage unit, which
        belongs to a unit group, which is attached to link(s), which
        are attached to pool group(s). If no unit group has the exact
        storage unit, the wildcard units ``*@<hsm>`` and ``*@*`` are
        tried, in that order, like dCache does.

        Only directories are accepted. When a file is moved, its storage
        class/HSM is updated to match the new directory, but its data
        stays put in the pool group it was originally written to. So a
        moved file's storage class/HSM may point to a different pool
        group than the one its data actually lives in, making pool
        group resolution for a file unreliable.

        dCache never writes through a link with write preference 0. A
        pool group that has only such links holds e.g. files that were
        staged from tape.

        Args:
            path: dCache path of a directory.

        Returns:
            For each pool group, by name, whether dCache can store new
            files there.

        Raises:
            AdaValidationError: If path is a file, not a directory.
            AdaNotFoundError: If the path has no storage class/HSM, or
                no unit group/link/pool group could be found for it.
        """
        info = self._api.get(f"namespace/{encode_path(path)}", params={"optional": "true"})
        if info.get("fileType") != "DIR":
            raise AdaValidationError(
                f"'{path}' is a file. Pool group info for a file may not "
                "be reliable: when a file is moved, its storage class/HSM "
                "updates to match the new directory, but its data stays "
                "in the pool group it was originally written to. Please "
                "specify a directory instead."
            )

        storage_class = info.get("storageClass")
        hsm = info.get("hsm")
        if not storage_class or not hsm:
            raise AdaNotFoundError(f"No storage class/HSM found for '{path}'.")
        unit = f"{storage_class}@{hsm}"

        # dCache uses only the most specific unit that exists, so don't
        # add the links of a wildcard to those of a better match.
        link_names: list[str] = []
        unit_groups = self._api.get("units/groups")
        for candidate in (unit, f"*@{hsm}", "*@*"):
            matching = [g for g in unit_groups if candidate in g.get("units", [])]
            if matching:
                for group in matching:
                    for link in group.get("links", []):
                        if link not in link_names:
                            link_names.append(link)
                break
        if not link_names:
            raise AdaNotFoundError(
                f"No link found for storage unit '{unit}' (path '{path}')."
            )

        poolgroups: dict[str, bool] = {}
        for link in self._api.get("links"):
            if link.get("name") in link_names:
                # Without a preference, we can't tell that it's not writable.
                writable = (link.get("preferences") or {}).get("write", 1) > 0
                for poolgroup in link.get("poolGroups", []):
                    poolgroups[poolgroup] = poolgroups.get(poolgroup, False) or writable
        if not poolgroups:
            raise AdaNotFoundError(
                f"No pool group found for path '{path}' (unit '{unit}')."
            )

        return poolgroups

    def quota(self) -> list[QuotaInfo]:
        """Get storage quota information for the current user and their
        primary group.

        Queries user and group quota separately, since dCache returns
        a 404 for a quota type that simply isn't set (not an error) --
        matching the Bash version.

        Returns:
            One :class:`~ada.models.QuotaInfo` per quota that is set
            (user and/or group), with usage and limits in bytes for both
            custodial/tape and replica/disk storage. Empty if neither
            the user nor the group has any quota set.
        """
        quotas: list[QuotaInfo] = []
        for quota_type in ("user", "group"):
            try:
                data = self._api.get(f"quota/{quota_type}", params={"user": "true"})
            except AdaNotFoundError:
                continue
            for item in data:
                quotas.append(
                    QuotaInfo(
                        quota_type=quota_type,
                        id=item.get("id", 0),
                        custodial=item.get("custodial", 0),
                        custodial_limit=item.get("custodialLimit"),
                        replica=item.get("replica", 0),
                        replica_limit=item.get("replicaLimit"),
                    )
                )
        return quotas
