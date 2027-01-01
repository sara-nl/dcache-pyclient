"""
ADA CLI commands
"""
from __future__ import annotations

import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, TextIO

import httpx

from ada.auth import (
    TokenAuth,
    TokenFileAuth,
    bearer_token_from_env,
    is_macaroon,
    read_token_text,
    resolve_auth,
)
from ada.client import AdaClient
from ada.config import load_config
from ada.exceptions import (
    AdaAPIError,
    AdaAuthenticationError,
    AdaError,
    AdaNoAuthMethodError,
    AdaNotFoundError,
    AdaPathError,
    AdaValidationError,
)
from ada.models import MacaroonRevocation
from ada.services.macaroon import (
    check_revocable,
    check_tokenfile_target,
    log_macaroon,
    log_revocation,
    macaroon_warnings,
    rename_revoked_tokenfile,
    write_tokenfile,
)
from ada.cli.errors import hide_credentials
from ada.cli.formatters import format_longlist, format_quota, format_space, format_space_groups, format_stat


def whoami(parsed_args) -> None:
    """Show the authenticated user's identity."""

    with __get_client__(parsed_args) as client:
        info = client.whoami()
        print(f"API:      {client.config.api}")
        try:
            versions = client.dcache_versions()
        except AdaAPIError as exc:
            print(f"Version:  unable to query (HTTP {exc.status_code or '?'})")
        else:
            if versions:
                print(f"Version:  {', '.join(versions)}")
        print(f"Auth:     {client.auth.describe()}")
        print(f"Status:   {info.status}")
        if info.username:
            print(f"Username: {info.username}")
        if info.uid is not None:
            print(f"UID:      {info.uid}")
        if info.gids:
            print(f"GIDs:     {', '.join(str(g) for g in info.gids)}")
        if info.home:
            print(f"Home:     {info.home}")
        if info.root:
            print(f"Root:     {info.root}")


def list_cmd(parsed_args) -> None:
    """List files in a directory."""

    with __get_client__(parsed_args) as client:
        for item in client.list(parsed_args.path):
            print(item)


def longlist(parsed_args) -> None:
    """List file(s) or directory with details (size, date, QoS, locality)."""

    with __get_client__(parsed_args) as client:
        results = client.longlist(parsed_args.path, from_file=parsed_args.from_file)
        for line in format_longlist(results):
            print(line)


def stat(parsed_args) -> None:
    """Show complete metadata for a file or directory."""

    with __get_client__(parsed_args) as client:
        info = client.stat(parsed_args.path)
        for line in format_stat(info):
            print(line)


def mkdir(parsed_args) -> None:
    """Create a directory."""

    with __get_client__(parsed_args) as client:
        result = client.mkdir(parsed_args.path, recursive=parsed_args.recursive)
        print(result)


def delete(parsed_args) -> None:
    """Delete a file or directory."""

    with __get_client__(parsed_args) as client:
        client.delete(parsed_args.path, recursive=parsed_args.recursive, force=parsed_args.force)
        print(f"Deleted: {parsed_args.path}")


def mv(parsed_args) -> None:
    """Move or rename a file or directory."""

    with __get_client__(parsed_args) as client:
        result = client.mv(parsed_args.source, parsed_args.destination)
        print(result)


def checksum(parsed_args) -> None:
    """Get MD5/Adler32 checksums for file(s)."""

    if not parsed_args.path and not parsed_args.from_file:
        raise AdaValidationError("Provide a PATH or --from-file.")

    with __get_client__(parsed_args) as client:
        checksums = client.checksum(
            paths=parsed_args.path,
            recursive=parsed_args.recursive,
            from_file=parsed_args.from_file,
        )
        for cs in checksums:
            print(f"{cs.value}  {cs.path}  ({cs.checksum_type})")


def stage(parsed_args) -> None:
    """Bring files from tape to disk (stage/pin)."""

    if not parsed_args.path and not parsed_args.from_file:
        raise AdaValidationError("Provide a PATH or --from-file.")

    with __get_client__(parsed_args) as client:
        result = client.stage(
            paths=parsed_args.path,
            recursive=parsed_args.recursive,
            lifetime=parsed_args.lifetime,
            from_file=parsed_args.from_file,
        )
        print(f"Stage request submitted: {result.request_id}")
        if result.request_url:
            print(f"Request URL: {result.request_url}")
        print(f"Targets: {len(result.targets)} file(s)")


def unstage(parsed_args) -> None:
    """Release file(s) from disk so dCache may purge their online replica (unstage/unpin)."""

    if not parsed_args.path and not parsed_args.from_file:
        raise AdaValidationError("Provide a PATH or --from-file.")

    with __get_client__(parsed_args) as client:
        result = client.unstage(
            paths=parsed_args.path,
            recursive=parsed_args.recursive,
            request_id=parsed_args.request_id,
            from_file=parsed_args.from_file,
        )
        print(f"Unstage request submitted: {result.request_id}")
        if result.request_url:
            print(f"Request URL: {result.request_url}")
        print(f"Targets: {len(result.targets)} file(s)")


def upload(parsed_args) -> None:
    """Upload a local file to dCache."""

    with __get_client__(parsed_args) as client:
        result = client.upload(
            parsed_args.local,
            parsed_args.remote,
            verify_checksum=parsed_args.verify_checksum,
            allow_insecure_redirects=parsed_args.allow_insecure_redirects,
        )
        if result.status == "already-verified":
            print(f"Target '{result.remote_path}' already exists and checksum matches. Nothing to do.")
        else:
            print(f"Uploaded '{result.local_path}' to '{result.remote_path}'.")
            if result.checksum_verified:
                print("Checksum verified.")


def download(parsed_args) -> None:
    """Download a file from dCache."""

    with __get_client__(parsed_args) as client:
        result = client.download(
            parsed_args.remote,
            parsed_args.local,
            verify_checksum=parsed_args.verify_checksum,
            allow_insecure_redirects=parsed_args.allow_insecure_redirects,
        )
        if result.status == "already-verified":
            print(f"Target '{result.local_path}' already exists and checksum matches. Nothing to do.")
        else:
            print(f"Downloaded '{result.remote_path}' to '{result.local_path}'.")
            if result.checksum_verified:
                print("Checksum verified.")


_GIVE_TOKENFILE = (
    "Give the name of the tokenfile, e.g.: ada-cli viewtoken tokenfile.conf\n"
    "Or use 'ada-cli viewtoken -' to paste the token."
)


def viewtoken(parsed_args) -> None:
    """Decode and display the properties of a token.

    The token comes from a file, from stdin, or is the one you
    authenticate with.

    Purely for inspection: an expired token is shown as such, but
    doesn't turn into an error, since viewing a token's properties
    doesn't require it to still be usable.

    Whether a token is usable isn't in the token itself, e.g. whether
    it was revoked, so unless ``--minimal`` is given, ADA also asks
    dCache whether it accepts the token.
    """

    # Don't create a client yet: it would refuse an expired token.
    config = load_config()
    token = None
    if parsed_args.file:
        if _has_auth_option(parsed_args):
            raise AdaValidationError(
                "Give either the file with the token to view, or an "
                "authentication option such as --tokenfile, not both."
            )
        token, _, path = _read_token_argument(
            parsed_args.file, "token", check_permissions=True)
        auth = TokenAuth(token, source=f"file: {path}" if path else "stdin")
    else:
        try:
            auth = resolve_auth(**_auth_args(parsed_args), config=config)
        except AdaNoAuthMethodError:
            raise AdaValidationError(f"No token to view. {_GIVE_TOKENFILE}") from None
        if not isinstance(auth, TokenAuth):
            raise AdaValidationError(
                f"You are authenticating with {auth.describe()}, not with a "
                f"token. {_GIVE_TOKENFILE}"
            )

    _print_token_properties(auth.token_properties(), macaroon=is_macaroon(auth.token))
    if parsed_args.minimal:
        return

    # Source of token
    source = getattr(auth, "source", None)
    if source:
        print(f"Token source: {source}")

    # Status of token
    expiry = auth.expiry_status()
    print(f"Status: {expiry}")

    # IP caveat (macaroons only)
    ip_status = auth.ip_caveat_status()
    if ip_status is not None:
        print(f"IP caveat: {ip_status}")

    # Whether dCache accepts it, e.g. not if it has been revoked.
    # Name the API: users may work with more than one dCache instance.
    if expiry.startswith("expired"):
        return
    api = parsed_args.api or config.api
    if api:
        print(f"dCache ({api}): {_dcache_token_status(parsed_args, token)}")
    else:
        print("dCache: not checked, because no API address is specified. "
              "Use --api URL to check whether dCache accepts the token.")


# viewtoken only shows this, so don't wait as long as for real work.
_TOKEN_CHECK_TIMEOUT = 10


def _dcache_token_status(parsed_args, token: Optional[str] = None) -> str:
    """Ask dCache whether it accepts the token.

    Args:
        parsed_args: The parsed command line.
        token: The token; by default, the one the user authenticates with.
    """
    try:
        with __get_client__(parsed_args, token=token) as client:
            info = client.whoami(timeout=_TOKEN_CHECK_TIMEOUT)
    except AdaAuthenticationError as exc:
        return f"refuses the token: {exc.reason or exc}"
    except httpx.TimeoutException:
        # Some dCache instances take minutes to refuse a token they don't know.
        return (
            f"could not check (no answer within {_TOKEN_CHECK_TIMEOUT} seconds; "
            "is this the dCache instance the token is meant for?)"
        )
    except (AdaError, httpx.HTTPError) as exc:
        return f"could not check ({exc})"
    if info.status == "AUTHENTICATED":
        return f"accepts the token (user {info.username})"
    return f"doesn't accept the token (status: {info.status or 'unknown'})"


def getmacaroon(parsed_args) -> None:
    """Obtain a macaroon and print it, print a link, or save it in a tokenfile.

    Only the requested output goes to stdout, so that e.g.
    ``export BEARER_TOKEN=$(ada-cli getmacaroon ...)`` works; the
    properties, warnings and notes go to stderr.
    """
    output, outfile = _parse_macaroon_output(parsed_args.output)
    if outfile:
        check_tokenfile_target(outfile)

    with __get_client__(parsed_args) as client:
        result = client.get_macaroon(
            parsed_args.path,
            permissions=parsed_args.permissions,
            duration=parsed_args.duration,
            ip=parsed_args.ip,
            chroot=parsed_args.chroot,
            max_upload=parsed_args.max_file_size,
        )
        warnings = macaroon_warnings(result, client.auth)

    print("Macaroon properties:", file=sys.stderr)
    _print_token_properties(
        list(result.properties.items()), macaroon=True, file=sys.stderr)
    for warning in warnings:
        print(f"Warning: {warning}", file=sys.stderr)
    try:
        logfile = log_macaroon(result)
        print(
            f"The properties (not the macaroon itself) are logged in {logfile}.",
            file=sys.stderr,
        )
    except OSError as exc:
        print(f"Warning: could not log the macaroon properties: {exc}", file=sys.stderr)

    if output == "link":
        print(
            "Open the link in a private browser window, so that you're "
            "authenticated by the macaroon only.",
            file=sys.stderr,
        )
        print(result.link)
    elif output == "tokenfile":
        path = write_tokenfile(result, outfile)
        print(f"Macaroon saved in tokenfile '{path}'.")
    else:
        print(result.macaroon)


def _parse_macaroon_output(output: Optional[list[str]]) -> tuple[str, Optional[str]]:
    """Check the --output arguments of getmacaroon.

    Returns:
        The output format, and the file name for ``tokenfile``.
    """
    if not output:
        return "macaroon", None
    kind, rest = output[0].lower(), output[1:]
    if kind in ("macaroon", "link"):
        if rest:
            raise AdaValidationError(
                f"--output {kind} takes no further arguments, got: {' '.join(rest)}"
            )
        return kind, None
    if kind == "tokenfile":
        if len(rest) != 1:
            raise AdaValidationError("Use --output tokenfile NAME, with one name.")
        return kind, rest[0]
    raise AdaValidationError(
        f"Unknown output '{output[0]}'. Use macaroon, link, or tokenfile NAME."
    )


def revokemacaroon(parsed_args) -> None:
    """Revoke a macaroon: from a file, from stdin, or the one you authenticate with.

    A tokenfile with the revoked macaroon is renamed to ``<name>.revoked``.
    """
    source = parsed_args.file
    explicit_auth = _has_auth_option(parsed_args)
    door = None
    tokenfile: Optional[Path] = None
    from_bearer_env = False

    if source:
        macaroon, door, tokenfile = _read_token_argument(source, "macaroon")
    else:
        if parsed_args.tokenclient or parsed_args.netrcfile or parsed_args.netrc \
                or parsed_args.proxyfile or parsed_args.proxy:
            raise AdaValidationError(
                "Give the file with the macaroon to revoke, or '-' to read it from stdin."
            )
        auth = resolve_auth(**_auth_args(parsed_args), config=load_config())
        if not (isinstance(auth, TokenAuth) and is_macaroon(auth.token)):
            raise AdaValidationError(
                f"You are authenticating with {auth.describe()}, not with a "
                "macaroon. Give the file with the macaroon to revoke, or '-' "
                "to read it from stdin."
            )
        macaroon = auth.token
        if isinstance(auth, TokenFileAuth):
            tokenfile = Path(auth.tokenfile)
        from_bearer_env = parsed_args.token or auth.source == "$BEARER_TOKEN"

    # Check the macaroon before creating the client, which would refuse
    # an expired macaroon as credentials.
    _, expires = check_revocable(macaroon)
    print("Macaroon properties:")
    _print_token_properties(TokenAuth(macaroon).token_properties(), macaroon=True)
    if expires and expires <= datetime.now(timezone.utc):
        _print_already_expired(expires)
        return

    # Without other credentials, authenticate with the macaroon itself.
    token = macaroon if source and not explicit_auth else None
    with __get_client__(parsed_args, token=token) as client:
        if token:
            client.auth.door = door  # it comes from the same file as the macaroon
        result = client.revoke_macaroon(macaroon, door=door)
    if result.status == MacaroonRevocation.EXPIRED:  # expired just now
        _print_already_expired(expires)
        return

    if result.status == MacaroonRevocation.ALREADY_REVOKED:
        print("The macaroon had already been revoked: dCache refuses it. "
              "Nothing more to do.")
    else:
        print(f"The macaroon has been revoked at {result.door}. Within a few "
              "seconds, dCache refuses it.")
    if tokenfile:
        _rename_revoked_tokenfile(tokenfile)
    if from_bearer_env:
        print("Warning: $BEARER_TOKEN still holds the revoked macaroon. "
              "Remove it with: unset BEARER_TOKEN", file=sys.stderr)
    if result.status == MacaroonRevocation.ALREADY_REVOKED:
        return
    try:
        logfile = log_revocation(result)
        print(f"The revocation is logged in {logfile}.")
    except OSError as exc:
        print(f"Warning: could not log the revocation: {exc}", file=sys.stderr)


def _print_already_expired(expires: datetime) -> None:
    print(f"The macaroon has already expired ({expires:%Y-%m-%d %H:%M:%S %Z}), "
          "so it can't be used anymore. There's no need to revoke it.")


def _rename_revoked_tokenfile(tokenfile: Path) -> None:
    if re.search(r"\.revoked(\.\d+)?$", tokenfile.name):
        return  # renamed before
    try:
        target = rename_revoked_tokenfile(tokenfile)
    except OSError as exc:
        print(f"Warning: could not rename tokenfile '{tokenfile}': {exc}. "
              "The macaroon in it is no longer valid.", file=sys.stderr)
        return
    print(f"Renamed tokenfile '{tokenfile}' to '{target}', because the "
          "macaroon in it is no longer valid.")
    try:
        configured = load_config().tokenfile
    except Exception:  # only for a warning; the config was read before
        configured = None
    if configured and Path(configured).expanduser().resolve() == tokenfile.resolve():
        print("Warning: your ADA configuration (tokenfile in ada.conf, or "
              "$ada_tokenfile) refers to this file. Change it to another "
              "tokenfile or authentication method.", file=sys.stderr)


def _print_token_properties(
    properties: list[tuple[str, Any]], macaroon: bool, file: Optional[TextIO] = None
) -> None:
    """Print the properties of a token.

    Args:
        properties: The (name, value) pairs.
        macaroon: Whether the token is a macaroon. Without an
            ``activity`` caveat, it allows all activities. Say so,
            because users may think that it allows none.
        file: Where to print; stdout by default.
    """
    for key, value in properties:
        print(f"  {key}: {value}", file=file)
    if macaroon and properties and not any(key == "activity" for key, _ in properties):
        print("  activity: all (no activity caveat)", file=file)


def setxattr(parsed_args) -> None:
    """Set extended attributes on a file, read from a file or stdin."""

    if parsed_args.attributes_file is None:
        print(
            "No file containing attributes specified. Will read attributes "
            "from stdin. Terminate with ctrl+d.",
            file=sys.stderr,
        )
        content = sys.stdin.read()
    else:
        attr_path = Path(parsed_args.attributes_file)
        if not attr_path.is_file():
            raise AdaValidationError(
                f"Can't read attributes from file '{parsed_args.attributes_file}'. "
                "Does it exist?"
            )
        content = attr_path.read_text(encoding="utf-8")

    with __get_client__(parsed_args) as client:
        result = client.set_xattr(parsed_args.path, content)
        print(result)


def rmxattr(parsed_args) -> None:
    """Remove one extended attribute, or all, from a file."""

    if not parsed_args.key and not parsed_args.all:
        raise AdaValidationError("Provide a KEY or --all.")

    with __get_client__(parsed_args) as client:
        result = client.remove_xattr(
            parsed_args.path,
            key=parsed_args.key or "",
            all_keys=parsed_args.all,
        )
        print(result)


def lsxattr(parsed_args) -> None:
    """List extended attributes of a file, or check whether it has a specific key."""

    with __get_client__(parsed_args) as client:
        if parsed_args.key:
            result = client.list_xattr(parsed_args.path, key=parsed_args.key)
            if not result:
                raise AdaNotFoundError(
                    f"File '{parsed_args.path}' does not have attribute '{parsed_args.key}'."
                )
            print(f"{parsed_args.key}={result[parsed_args.key]}")
        else:
            for key, value in sorted(client.list_xattr(parsed_args.path).items()):
                print(f"{key}={value}")


def findxattr(parsed_args) -> None:
    """Find files in a directory whose extended attributes match a regex."""

    if not parsed_args.key and not parsed_args.all:
        raise AdaValidationError("Provide a KEY or --all.")

    with __get_client__(parsed_args) as client:
        results = client.find_xattr(
            parsed_args.path,
            key=parsed_args.key or "",
            regex=parsed_args.regex,
            recursive=parsed_args.recursive,
            all_keys=parsed_args.all,
        )
        for path, attrs in results:
            attr_str = ", ".join(f"{k}={v}" for k, v in attrs.items())
            print(f"{path}\t{attr_str}")

            
def setlabel(parsed_args) -> None:
    """Attach a label to a file."""

    with __get_client__(parsed_args) as client:
        result = client.set_label(parsed_args.path, parsed_args.label)
        print(result)


def rmlabel(parsed_args) -> None:
    """Remove one label, or all labels, from a file."""

    if not parsed_args.label and not parsed_args.all:
        raise AdaValidationError("Provide a LABEL or --all.")

    with __get_client__(parsed_args) as client:
        result = client.remove_label(
            parsed_args.path,
            label=parsed_args.label or "",
            all_labels=parsed_args.all,
        )
        print(result)


def lslabel(parsed_args) -> None:
    """List labels of a file, or check whether it has a specific label."""

    with __get_client__(parsed_args) as client:
        if parsed_args.label:
            result = client.list_labels(parsed_args.path, label=parsed_args.label)
            if not result:
                raise AdaNotFoundError(
                    f"File '{parsed_args.path}' does not have label '{parsed_args.label}'."
                )
            print(result[0])
        else:
            for label in sorted(client.list_labels(parsed_args.path)):
                print(label)


def findlabel(parsed_args) -> None:
    """Find files in a directory whose labels match a regex pattern."""

    with __get_client__(parsed_args) as client:
        results = client.find_label(
            parsed_args.path, parsed_args.regex, recursive=parsed_args.recursive
        )
        for path, labels in results:
            print(f"{path}\t{','.join(labels)}")


def space(parsed_args) -> None:
    """Show pool group names, space usage for a pool group, or (given a
    path) space usage for the pool group(s) that serve that path."""

    target = parsed_args.poolgroup

    with __get_client__(parsed_args) as client:
        if target and target.startswith("/"):
            access = client.system.poolgroup_access(target)
            groups = [(name, client.space(name)) for name in access]
            read_only = {name for name, writable in access.items() if not writable}
            for line in format_space_groups(groups, read_only):
                print(line)
            return

        if target:
            for line in format_space(client.space(target)):
                print(line)
        else:
            for name in client.space():
                print(name)


def quota(parsed_args) -> None:
    """Show storage quotas (tape/custodial and disk/replica), for user and group."""

    with __get_client__(parsed_args) as client:
        quotas = client.quota()
        if not quotas:
            print("You do not have any quota set on your user ID or primary group ID.")
            print("Tip: use 'ada-cli space <path>' to check available space in the "
                  "pool group(s) serving your data.")
            return
        for line in format_quota(quotas):
            print(line)


def _read_token_argument(
    source: str, kind: str, check_permissions: bool = False
) -> tuple[str, Optional[str], Optional[Path]]:
    """Read a token from a FILE argument.

    The kind of token is not checked: it may be an OIDC token, even if
    ``kind`` is ``"macaroon"``.

    Args:
        source: The file name, or ``-`` for stdin.
        kind: What to call the token, e.g. ``"macaroon"``.
        check_permissions: Refuse a file with a token that other users
            can read or change, as ``--tokenfile`` does.

    Returns:
        The token, the WebDAV door if the text has one, and the path of
        the file (None for stdin).
    """
    text, path = _read_file_or_stdin(source, kind)
    found = read_token_text(
        text,
        f"file '{path}'" if path else "the input",
        kind,
        check_permissions=str(path) if path and check_permissions else None,
    )
    return found.token, found.door, path


def _read_file_or_stdin(source: str, kind: str) -> tuple[str, Optional[Path]]:
    """Read the text for :func:`_read_token_argument`."""
    if source == "-":
        if sys.stdin.isatty():
            print(f"Paste the {kind}, a link that contains it, or the content "
                  "of a tokenfile, then press Ctrl-D.", file=sys.stderr)
        return sys.stdin.read(), None

    path = Path(source).expanduser()
    # Not path.is_file(), which fails if the name is too long.
    if not os.path.isfile(path):
        if hide_credentials(source) != source:
            # Don't repeat it: error messages end up in tickets.
            raise AdaValidationError(
                f"Give a file with the {kind}, not the {kind} itself: on the "
                "command line, it ends up in your shell history, and other "
                "users of this system may see it. Use '-' to paste it."
            )
        if os.path.isdir(path):
            raise AdaPathError(f"'{path}' is a directory, not a file.")
        raise AdaPathError(f"File '{path}' does not exist.")
    try:
        return path.read_text(encoding="utf-8"), path
    except UnicodeDecodeError:
        raise AdaValidationError(
            f"File '{path}' is not a text file, so it can't contain a {kind}."
        ) from None


def _has_auth_option(parsed_args) -> bool:
    """Whether an authentication option was given on the command line."""
    return any((
        parsed_args.tokenfile, parsed_args.tokenclient, parsed_args.token,
        parsed_args.netrcfile, parsed_args.netrc, parsed_args.proxyfile, parsed_args.proxy,
    ))


def _auth_args(parsed_args) -> dict:
    """The authentication arguments for AdaClient or resolve_auth."""

    token = None
    if parsed_args.token:
        token = bearer_token_from_env(required=True)

    netrc = parsed_args.netrcfile
    if parsed_args.netrc:
        netrc = ""

    proxy = parsed_args.proxyfile
    if parsed_args.proxy:
        proxy = ""

    return dict(
        token=token,
        tokenfile=parsed_args.tokenfile,
        tokenclient=parsed_args.tokenclient,
        netrc=netrc,
        proxy=proxy,
    )


def __get_client__(parsed_args, token: Optional[str] = None):
    """Create an AdaClient from the CLI context.

    Args:
        parsed_args: The parsed command line.
        token: Authenticate with this token, instead of the
            authentication options.
    """

    auth = dict(token=token) if token else _auth_args(parsed_args)
    igtf = False if parsed_args.no_igtf else None

    return AdaClient(
        api=parsed_args.api,
        **auth,
        igtf=igtf,
        verify=(not parsed_args.no_verify),
        debug=parsed_args.debug,
    )
