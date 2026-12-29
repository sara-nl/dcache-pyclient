"""
ADA Command Line Interface application
"""
import argparse
import os
import sys
import textwrap

from ada.utils import get_version
from ada.cli.commands import (
    whoami,
    list_cmd,
    longlist,
    stat,
    mkdir,
    delete,
    mv,
    checksum,
    stage,
    unstage,
    upload,
    download,
    viewtoken,
    getmacaroon,
    revokemacaroon,
    setxattr,
    rmxattr,
    lsxattr,
    findxattr,
    setlabel,
    rmlabel,
    lslabel,
    findlabel,
    space,
    quota,
)
from ada.cli.errors import debug_in_config, enable_debug_output, report_error


def parse_args() -> argparse.ArgumentParser:
    """
    Define argument parser for the ADA Command Line Interface
    """

    parser = argparse.ArgumentParser(
        description=(
            "ADA (Advanced dCache API) command line interface\n"
            "to manage your data in dCache."
        )
    )

    auth_group = parser.add_mutually_exclusive_group()
    auth_group.add_argument(
        "--tokenfile",
        type=str,
        help="Path to tokenfile."
    )
    auth_group.add_argument(
        "--tokenclient",
        type=str,
        help="OIDC client configuration to use with oidc-agent."
    )
    auth_group.add_argument(
        "--token",
        action="store_true",
        help="Use token authentication, reading the token from $BEARER_TOKEN."
    )
    auth_group.add_argument(
        "--netrcfile",
        type=str,
        help="Path to netrc file."
    )
    auth_group.add_argument(
        "--netrc",
        action="store_true",
        help="Use netrc-based password authentication, reading from ~/.netrc."
    )
    auth_group.add_argument(
        "--proxyfile",
        type=str,
        help="Path to X.509 proxy file."
    )
    auth_group.add_argument(
        "--proxy",
        action="store_true",
        help="Use X.509 proxy authentication, reading from $X509_USER_PROXY "
             "or /tmp/x509up_u<uid>."
    )

    parser.add_argument(
        "--no-igtf",
        help="Disable IGTF Grid CA certificate verification "
             "(only relevant for --proxy/--proxyfile authentication).",
        action="store_true")

    parser.add_argument(
        "--api",
        type=str,
        help="The dCache API URL to talk to."
    )

    parser.add_argument(
        "--no-verify",
        help="Disable SSL verification. Do not use in production, connection may be insecure!",
        action="store_true")

    parser.add_argument(
        "--debug",
        help="Show the requests to the dCache API and the responses, and a "
             "traceback if something goes wrong.",
        action="store_true")

    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {get_version()}")

    subparsers = parser.add_subparsers(
        help='ADA supports these commands (put commands and their arguments at the end, after the options):')

    # whoami
    parser_whoami = subparsers.add_parser(
        'whoami',
        help='Show how dCache identifies you.',
    )
    parser_whoami.set_defaults(func=whoami)

    # list
    parser_list = subparsers.add_parser(
        'list',
        help='List files in a directory.',
    )
    parser_list.set_defaults(func=list_cmd)
    parser_list.add_argument(
        'path',
        type=str,
        help='Path of file or directory to list.'
    )

    # longlist
    parser_longlist = subparsers.add_parser(
        'longlist',
        help='List a file or directory with details.',
    )
    parser_longlist.set_defaults(func=longlist)
    # group mutual exclusive
    group = parser_longlist.add_mutually_exclusive_group()
    group.add_argument(
        'path',
        nargs="?",
        type=str,
        help='Path of file or directory to longlist.'
    )
    group.add_argument(
        '--from-file',
        type=str,
        help='File containing list of files or directories to longlist.'
    )

    # stat
    parser_stat = subparsers.add_parser(
        'stat',
        help='Show complete metadata for a file or directory.',
    )
    parser_stat.set_defaults(func=stat)
    parser_stat.add_argument(
        'path',
        type=str,
        help='Path of file or directory to stat.'
    )

    # mkdir
    parser_mkdir = subparsers.add_parser(
        'mkdir',
        help="Create a directory."
    )
    parser_mkdir.set_defaults(func=mkdir)
    parser_mkdir.add_argument(
        'path',
        type=str
    )
    parser_mkdir.add_argument(
        "--recursive",
        help="Recursively create a directory.\n"
             "For safety, the maximum number\n"
             "of directories that can be created is 10.",
        action="store_true")

    # delete
    parser_delete = subparsers.add_parser(
        'delete',
        help="Delete a file or directory."
    )
    parser_delete.set_defaults(func=delete)
    parser_delete.add_argument(
        'path',
        help="Path to file or directory to delete.",
        type=str
    )
    parser_delete.add_argument(
        "--recursive",
        help="Recursively delete directories. You will need to confirm\n"
             "deletion of each subdir, unless you add --force.",
        action="store_true")
    parser_delete.add_argument(
        "--force",
        help="Force recursive deletion of directories.",
        action="store_true")

    # mv
    parser_mv = subparsers.add_parser(
        'mv',
        help="Rename or move a file or directory.\n"
             "Note that moving a file will not change its\n"
             "properties. A tape file will remain on tape,\n"
             "even when you move it to a disk directory."
    )
    parser_mv.set_defaults(func=mv)
    parser_mv.add_argument(
        'source',
        type=str,
        help="Original path/filename.",
    )
    parser_mv.add_argument(
        'destination',
        type=str,
        help="New path/filename.",
    )

    # checksum
    parser_checksum = subparsers.add_parser(
        'checksum',
        help='Show MD5/Adler32 checksums for a file, files in directory, or files listed in a file.',
    )
    parser_checksum.set_defaults(func=checksum)
    parser_checksum.add_argument(
        "--recursive",
        help="Recursively get checksums (not yet implemented).",
        action="store_true")
    # group mutual exclusive
    group = parser_checksum.add_mutually_exclusive_group()
    group.add_argument(
        'path',
        nargs="?",
        type=str,
        help="Path to file or directory to show checksums for.",
    )
    group.add_argument(
        '--from-file',
        type=str,
        help='File containing list of files or directories to show checksums for.'
    )

    # stage
    parser_stage = subparsers.add_parser(
        'stage',
        help="Stage/pin a file from tape (bring to disk/online)."
    )
    parser_stage.set_defaults(func=stage)
    parser_stage.add_argument(
        "--recursive",
        help="Recursively stage files.",
        action="store_true")
    parser_stage.add_argument(
        "--lifetime",
        help="Pin lifetime duration in units of\n"
             "S, M, H, or D; standing for seconds,\n"
             "minutes, hours, and days. Default is 7D.",
        type=str,
        default="7D"
    )
    # group mutual exclusive
    group = parser_stage.add_mutually_exclusive_group()
    group.add_argument(
        'path',
        nargs="?",
        type=str,
        help="Path to file or directory for stage. Either path or --from-file must be given.",
    )
    group.add_argument(
        '--from-file',
        type=str,
        help='File containing list of files or directories to stage.'
    )

    # unstage
    parser_unstage = subparsers.add_parser(
        'unstage',
        help="Unstage/unpin file so dCache may purge its online replica."
    )
    parser_unstage.set_defaults(func=unstage)
    parser_unstage.add_argument(
        "--recursive",
        help="Recursively unstage files.",
        action="store_true")
    parser_unstage.add_argument(
        "--request-id",
        type=str,
        help="If --request-id is given, release only the associated pin; by default all pins are released.",
    )
    # group mutual exclusive
    group = parser_unstage.add_mutually_exclusive_group()
    group.add_argument(
        'path',
        nargs="?",
        type=str,
        help="Path to file or directory for unstage. Either path or --from-file must be given.",
    )
    group.add_argument(
        '--from-file',
        type=str,
        help='File containing list of files or directories to unstage.'
    )

    # upload
    parser_upload = subparsers.add_parser(
        'upload',
        help="Upload a local file to dCache."
    )
    parser_upload.set_defaults(func=upload)
    parser_upload.add_argument(
        'local',
        type=str,
        help="Path of the local file to upload.",
    )
    parser_upload.add_argument(
        'remote',
        type=str,
        help="Destination path in dCache, or a directory to upload into "
             "(keeping the local filename). May be prefixed with a WebDAV "
             "door, e.g. 'https://webdav.example.org/pnfs/...', to skip "
             "door discovery.",
    )
    parser_upload.add_argument(
        "--verify-checksum",
        help="Verify the upload's checksum. Adds an MD5 checksum to the "
             "upload so dCache can verify it server-side, and removes the "
             "file automatically if it doesn't match. If the target "
             "already exists, compares checksums instead of failing.",
        action="store_true")
    parser_upload.add_argument(
        "--allow-insecure-redirects",
        help="Allow following WebDAV redirects that downgrade from HTTPS "
             "to plain HTTP. By default such redirects are refused.",
        action="store_true")

    # download
    parser_download = subparsers.add_parser(
        'download',
        help="Download a file from dCache."
    )
    parser_download.set_defaults(func=download)
    parser_download.add_argument(
        'remote',
        type=str,
        help="Path of the remote file in dCache to download. May be "
             "prefixed with a WebDAV door, e.g. "
             "'https://webdav.example.org/pnfs/...', to skip door discovery.",
    )
    parser_download.add_argument(
        'local',
        type=str,
        help="Destination local path, or a directory to download into "
             "(keeping the remote filename).",
    )
    parser_download.add_argument(
        "--verify-checksum",
        help="Verify the downloaded file's checksum against dCache's. If "
             "the target already exists locally, compares checksums "
             "instead of failing.",
        action="store_true")
    parser_download.add_argument(
        "--allow-insecure-redirects",
        help="Allow following WebDAV redirects that downgrade from HTTPS "
             "to plain HTTP. By default such redirects are refused.",
        action="store_true")

    # viewtoken
    parser_viewtoken = subparsers.add_parser(
        'viewtoken',
        help="Decode and show the properties of a token."
    )
    parser_viewtoken.set_defaults(func=viewtoken)
    parser_viewtoken.add_argument(
        "file",
        nargs="?",
        help="File with the token to view: an rclone config file with a "
             "'bearer_token' line (such as the tokenfiles that 'ada-cli "
             "getmacaroon' makes), a text file with nothing but the token in "
             "it, or a text file with a link that contains the token. '-' "
             "reads it from stdin. Default: "
             "the token you authenticate with (--tokenfile, --token, or "
             "your configuration).")
    parser_viewtoken.add_argument(
        "--minimal",
        help="Show only minimal information: skip the token source, "
             "the macaroon IP caveat check, and asking dCache whether it "
             "accepts the token.",
        action="store_true")

    # getmacaroon
    parser_getmacaroon = subparsers.add_parser(
        'getmacaroon',
        help="Obtain a macaroon: a token to share data or delegate access.",
        description="\n\n".join(textwrap.fill(paragraph, 79) for paragraph in (
            "Obtain a macaroon from dCache: a bearer token that authorizes "
            "anyone who has it, within its restrictions (caveats). Send it "
            "only through private channels (not email), and restrict it as "
            "much as possible with --permissions, --duration and --ip.",
            "You can't use a macaroon to obtain a new one: authenticate with "
            "an OIDC token, --netrc/--netrcfile or --proxy/--proxyfile.",
            "The properties of the macaroon (not the macaroon itself) are "
            "logged in ~/.ada/macaroons.log. If a macaroon leaks, revoke it "
            "with 'ada-cli revokemacaroon'.",
            "For examples of how to use a macaroon (curl, rclone, browser), "
            "see the dCache User Guide, chapter 'Understanding macaroons': "
            "https://www.dcache.org/manuals/UserGuide-11.2/macaroons.shtml",
        )),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser_getmacaroon.set_defaults(func=getmacaroon)
    parser_getmacaroon.add_argument(
        "path",
        help="dCache path to restrict the macaroon to. Can start with a "
             "WebDAV door, e.g. https://webdav.example.org:2880/pnfs/..., "
             "to use that door.")
    parser_getmacaroon.add_argument(
        "--permissions",
        default="DOWNLOAD,LIST",
        help="Comma-separated activities to allow (default: DOWNLOAD,LIST): "
             "DOWNLOAD, UPLOAD, DELETE, MANAGE (rename/move), LIST, "
             "READ_METADATA, UPDATE_METADATA (e.g. change QoS), STAGE, or ALL.")
    parser_getmacaroon.add_argument(
        "--duration",
        default="12h",
        help="Validity of the macaroon (default: 12h): a number with a unit "
             "s, m (minutes), h, d or w, e.g. 30m, 7d or 1d12h; or an ISO "
             "8601 duration, e.g. PT12H. dCache may refuse a validity that "
             "is longer than it allows.")
    parser_getmacaroon.add_argument(
        "--ip",
        help="Comma-separated IP addresses and/or subnets that may use the "
             "macaroon, e.g. 192.0.2.0/24,2001:db8::/32. A system may have "
             "both an IPv4 and an IPv6 address; add both. 'auto' uses the "
             "public address(es) of this system, and can be combined with "
             "others, e.g. auto,192.0.2.0/24. Strongly recommended, to "
             "protect the macaroon against abuse. Default: macaroon_ip in "
             "ada.conf, or $ada_macaroon_ip, if set.")
    parser_getmacaroon.add_argument(
        "--chroot",
        action="store_true",
        help="Make the path the root directory of the macaroon, hiding the "
             "directories above it.")
    parser_getmacaroon.add_argument(
        "--max-file-size",
        help="Maximum size of an uploaded file: bytes, or a number with a "
             "unit, e.g. 500M or 10G (powers of 1000), or 10Gi (powers of 1024).")
    parser_getmacaroon.add_argument(
        "--output",
        nargs="+",
        metavar=("FORMAT", "NAME"),
        help="'macaroon' (default): print the macaroon. 'link': print a link "
             "to open in a browser. 'tokenfile NAME': save the macaroon in "
             "NAME.conf (.conf is added if NAME doesn't end with it), in "
             "rclone config format, with remote NAME; usable with "
             "--tokenfile and with rclone. Warning: an existing file "
             "with that name is always overwritten, without asking.")

    # revokemacaroon
    parser_revokemacaroon = subparsers.add_parser(
        'revokemacaroon',
        help="Revoke a macaroon, so that dCache refuses it from now on.",
        description="\n\n".join(textwrap.fill(paragraph, 79) for paragraph in (
            "Revoke a macaroon, e.g. because it has leaked. Within a few "
            "seconds, dCache refuses the macaroon. A tokenfile with the "
            "macaroon is renamed to "
            "<name>.revoked.",
            "Revocation is a last resort. The best protection is to restrict "
            "a macaroon as much as possible when you obtain it, with "
            "--permissions, --duration and --ip of 'ada-cli getmacaroon'.",
            "You can only revoke macaroons that you obtained yourself. "
            "Without authentication options, ADA authenticates with the "
            "macaroon itself. If its IP caveat doesn't allow this system, "
            "authenticate as the same user with --netrc, --proxy or an OIDC "
            "token. dCache limits how many macaroons you can revoke (by "
            "default 100); a revoked macaroon no longer counts once it would "
            "have expired anyway. An expired macaroon is not revoked: it "
            "can't be used anymore anyway.",
            "If you don't have the macaroon anymore, ask your dCache "
            "administrators to revoke it by its Issue ID (iid). The Issue "
            "IDs of the macaroons you obtained with ADA are in "
            "~/.ada/macaroons.log. See the dCache User Guide, chapter "
            "'Understanding macaroons': "
            "https://www.dcache.org/manuals/UserGuide-11.2/macaroons.shtml",
        )),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser_revokemacaroon.set_defaults(func=revokemacaroon)
    parser_revokemacaroon.add_argument(
        "file",
        nargs="?",
        help="File with the macaroon to revoke: an rclone config file with a "
             "'bearer_token' line (such as the tokenfiles that 'ada-cli "
             "getmacaroon' makes), a text file with nothing but the macaroon "
             "in it, or a text file with a link that contains the macaroon. "
             "'-' reads it from stdin. Default: "
             "the macaroon you authenticate with (--tokenfile, --token, or "
             "your configuration).")

    # setxattr
    parser_setxattr = subparsers.add_parser(
        'setxattr',
        help="Set extended attributes on a file."
    )
    parser_setxattr.set_defaults(func=setxattr)
    parser_setxattr.add_argument(
        'path',
        type=str,
        help="Path to the file.",
    )
    parser_setxattr.add_argument(
        'attributes_file',
        nargs="?",
        type=str,
        help="File containing the attributes (or omit to read "
             "from stdin). Attributes are key=value pairs (one per line), "
             "or a JSON object.",
    )

    # rmxattr
    parser_rmxattr = subparsers.add_parser(
        'rmxattr',
        help="Remove one extended attribute, or all, from a file."
    )
    parser_rmxattr.set_defaults(func=rmxattr)
    parser_rmxattr.add_argument(
        'path',
        type=str,
        help="Path to the file.",
    )
    # group mutual exclusive
    group = parser_rmxattr.add_mutually_exclusive_group()
    group.add_argument(
        'key',
        nargs="?",
        type=str,
        help="Attribute key to remove. Either key or --all must be given.",
    )
    group.add_argument(
        '--all',
        help="Remove all extended attributes from the file.",
        action="store_true")

    # lsxattr
    parser_lsxattr = subparsers.add_parser(
        'lsxattr',
        help="List extended attributes of a file, or check a specific key."
    )
    parser_lsxattr.set_defaults(func=lsxattr)
    parser_lsxattr.add_argument(
        'path',
        type=str,
        help="Path to the file.",
    )
    parser_lsxattr.add_argument(
        'key',
        nargs="?",
        type=str,
        help="If given, only check for this specific attribute key.",
    )

    # findxattr
    parser_findxattr = subparsers.add_parser(
        'findxattr',
        help="Find files in a directory whose extended attributes match a regex."
    )
    parser_findxattr.set_defaults(func=findxattr)
    parser_findxattr.add_argument(
        'path',
        type=str,
        help="Directory to search.",
    )
    # group mutual exclusive
    group = parser_findxattr.add_mutually_exclusive_group()
    group.add_argument(
        'key',
        nargs="?",
        type=str,
        help="Attribute key to match. Either key or --all must be given.",
    )
    group.add_argument(
        '--all',
        help="Search all attribute keys.",
        action="store_true")
    parser_findxattr.add_argument(
        'regex',
        type=str,
        help="Regular expression that must match the whole attribute value, "
             "e.g. \"test\" for exactly test, or \"test.*\" for values that "
             "start with test.",
    )
    parser_findxattr.add_argument(
        "--recursive",
        help="Also search subdirectories.",
        action="store_true")

    # setlabel
    parser_setlabel = subparsers.add_parser(
        'setlabel',
        help="Attach a label to a file.",
        description=(
            "Attach a label to a file. Warning: labels are not private. "
            "Every user of the same dCache instance can see a label, "
            "together with the names of the files that have it. Don't "
            "label files whose names are confidential, and don't put "
            "confidential information in a label."
        ),
    )
    parser_setlabel.set_defaults(func=setlabel)
    parser_setlabel.add_argument(
        'path',
        type=str,
        help="Path to the file.",
    )
    parser_setlabel.add_argument(
        'label',
        type=str,
        help="Label to attach.",
    )

    # rmlabel
    parser_rmlabel = subparsers.add_parser(
        'rmlabel',
        help="Remove one label, or all labels, from a file."
    )
    parser_rmlabel.set_defaults(func=rmlabel)
    parser_rmlabel.add_argument(
        'path',
        type=str,
        help="Path to the file.",
    )
    # group mutual exclusive
    group = parser_rmlabel.add_mutually_exclusive_group()
    group.add_argument(
        'label',
        nargs="?",
        type=str,
        help="Label to remove. Either label or --all must be given.",
    )
    group.add_argument(
        '--all',
        help="Remove all labels from the file.",
        action="store_true")

    # lslabel
    parser_lslabel = subparsers.add_parser(
        'lslabel',
        help="List labels of a file, or check whether it has a specific label."
    )
    parser_lslabel.set_defaults(func=lslabel)
    parser_lslabel.add_argument(
        'path',
        type=str,
        help="Path to the file.",
    )
    parser_lslabel.add_argument(
        'label',
        nargs="?",
        type=str,
        help="If given, only check for this specific label.",
    )

    # findlabel
    parser_findlabel = subparsers.add_parser(
        'findlabel',
        help="Find files in a directory whose labels match a regex pattern."
    )
    parser_findlabel.set_defaults(func=findlabel)
    parser_findlabel.add_argument(
        'path',
        type=str,
        help="Directory to search.",
    )
    parser_findlabel.add_argument(
        'regex',
        type=str,
        help="Regular expression that must match the whole label, e.g. "
             "\"test\" for exactly test, or \"test.*\" for labels that start "
             "with test.",
    )
    parser_findlabel.add_argument(
        "--recursive",
        help="Also search subdirectories.",
        action="store_true")

    # space
    parser_space = subparsers.add_parser(
        'space',
        help="Show pool group names, or space usage for a pool group."
    )
    parser_space.set_defaults(func=space)
    parser_space.add_argument(
        'poolgroup',
        nargs="?",
        type=str,
        help="Pool group to show space usage for, or a dCache path "
             "(starting with '/') to look up the pool group(s) serving "
             "that path. If omitted, lists all pool group names.",
    )

    # quota
    parser_quota = subparsers.add_parser(
        'quota',
        help="Show storage quotas (tape/custodial and disk/replica), for user and group."
    )
    parser_quota.set_defaults(func=quota)

    return parser


def main():
    """Run the command given on the command line.

    Errors end the program with a readable message on stderr. The exit
    code is 1 for an error, 2 for a wrong command line and 130 for
    Ctrl-C.
    """

    arg_parser = parse_args()
    args = arg_parser.parse_args()

    if not hasattr(args, 'func'):
        arg_parser.error("Please specify a command. See --help for more information.")

    debug = args.debug or debug_in_config()
    if debug:
        enable_debug_output()

    try:
        args.func(args)
        sys.stdout.flush()
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        sys.exit(130)
    except BrokenPipeError:
        # The reader of the output stopped, e.g. `ada-cli list ... | head`.
        # Prevent another error when Python flushes stdout at exit.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        sys.exit(1)
    except Exception as exc:
        report_error(exc, debug=debug)
        sys.exit(1)


if __name__ == "__main__":
    main()
