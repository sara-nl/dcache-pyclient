# Usage

## Using ADA as a library

The main entry point for using ADA as a library is `AdaClient`. An example of usage is:
```
from ada import AdaClient

with AdaClient(api="https://dcache.example.org:3880/api/v1",
               tokenfile="~/macaroon.conf") as client:
    print(client.list("/pnfs/example.org/data/mydir"))
    client.stage("/pnfs/example.org/data/mydir/file.dat", lifetime="7D")
```

Find a complete description of the `AdaClient` interface in the [API Reference](https://sara-nl.github.io/dcache-pyclient/ada.html#module-ada.client).


## Using ADA as a CLI tool
ADA is also available as as command line interface (CLI) tool called `ada-cli`, which is built on top of the library. 
For more information on how to use `ada-cli`:
```
ada-cli --help
```
This will show the currently supported ADA commands:
```
    whoami              Show how dCache identifies you.
    list                List files in a directory.
    longlist            List a file or directory with details.
    stat                Show complete metadata for a file or directory.
    mkdir               Create a directory.
    delete              Delete a file or directory.
    mv                  Rename or move a file or directory. Note that moving a file will not change its properties. A tape file will remain on tape,
                        even when you move it to a disk directory.
    checksum            Show MD5/Adler32 checksums for a file, files in directory, or files listed in a file.
    stage               Stage/pin a file from tape (bring to disk/online).
    unstage             Unstage/unpin file so dCache may purge its online replica.
    upload              Upload a local file to dCache.
    download            Download a file from dCache.
    viewtoken           Decode and show the properties of a token.
    getmacaroon         Obtain a macaroon: a token to share data or delegate access.
    revokemacaroon      Revoke a macaroon, so that dCache refuses it from now on.
    setxattr            Set extended attributes on a file.
    rmxattr             Remove one extended attribute, or all, from a file.
    lsxattr             List extended attributes of a file, or check a specific key.
    findxattr           Find files in a directory whose extended attributes match a regex.
    setlabel            Attach a label to a file.
    rmlabel             Remove one label, or all labels, from a file.
    lslabel             List labels of a file, or check whether it has a specific label.
    findlabel           Find files in a directory whose labels match a regex pattern.
    space               Show pool group names, or space usage for a pool group.
    quota               Show storage quotas (tape/custodial and disk/replica), for user and group.
```
and options:
```
  -h, --help            show this help message and exit
  --tokenfile TOKENFILE
                        Path to tokenfile.
  --tokenclient TOKENCLIENT
                        OIDC client configuration to use with oidc-agent.
  --token               Use token authentication, reading the token from $BEARER_TOKEN.
  --netrcfile NETRCFILE
                        Path to netrc file.
  --netrc               Use netrc-based password authentication, reading from ~/.netrc.
  --proxyfile PROXYFILE
                        Path to X.509 proxy file.
  --proxy               Use X.509 proxy authentication, reading from $X509_USER_PROXY or /tmp/x509up_u<uid>.
  --no-igtf             Disable IGTF Grid CA certificate verification (only relevant for --proxy/--proxyfile authentication).
  --api API             The dCache API URL to talk to.
  --no-verify           Disable SSL verification. Do not use in production, connection may be insecure!
  --debug               Show the requests to the dCache API and the responses, and a traceback if something goes wrong.
  --version             show program's version number and exit
```

To get details for a specific ADA command:
```
ada-cli <command> --help
```

### When something goes wrong
`ada-cli` shows a message that starts with `ERROR:`. To find out more, add `--debug` before the command:
```
ada-cli --debug --tokenfile </path/to/token> --api <URL> whoami
```
This shows:

- which credentials ADA uses, and what a token allows (not the token itself);
- the requests to the dCache API and the responses;
- for `upload` and `download`: which servers are used, and every minute how many bytes have been transferred. If a
  transfer hangs or fails, you can see after how many bytes;
- a traceback if there is an error.

You can also use it when nothing is wrong, to see what ADA does. The debug output goes to stderr, so it doesn't mix with
the normal output when you redirect that to a file.

ADA hides tokens and passwords in the debug output, but it does contain things like file names and your username. Check
it before you share it, e.g. with your helpdesk.

The exit code of `ada-cli` is 0 if all went well, 1 for an error, 2 for a mistake in the command line, and 130 if you
stopped it with Ctrl-C.

## Basic examples
In the examples below we assume you have a valid tokenfile. You can check if that is the case with:
```
ada-cli viewtoken </path/to/token>
```
This also works for an expired token. Add `--api <URL>` (before
`viewtoken`) to check whether dCache accepts the token too, if `api` is
not in your configuration.

The file can be:

- an rclone config file with a `bearer_token` line, such as the
  tokenfiles that `ada-cli getmacaroon` makes;
- a text file with nothing but the token in it;
- a text file with a link that contains the token
  (`https://...?authz=...`).

ADA refuses a file with more than one token, e.g. an rclone config file
with several remotes, because it can't know which one you mean. Copy the
remote that you want to use to its own file.

Other users of the system must not be able to read or change the file:
ADA refuses such a file, and tells you how to fix it with `chmod`. Use
`ada-cli viewtoken -` to paste the token, or to read it from a
pipe. ADA doesn't accept the token itself as an argument, to keep it out
of your shell history. Without a file, `viewtoken` shows the token you
authenticate with (`--tokenfile`, `--token`, or your configuration).

Now let's try to authenticate to the dCache API with this tokenfile:
```
ada-cli --tokenfile </path/to/token> --api <URL> whoami
```

If successful, you should see something like:
```
API:      <URL>
Version:  11.2.11(11.2.11)
Auth:     token (tokenfile: tokenfile.conf)
Status:   AUTHENTICATED
Username: username
UID:      XXXXX
GIDs:     XXXXX, XXXXX
Home:     </path/to/dCache/homedir>
Root:     /
```

For convenience, we can put the tokenfile path and the API URL in ADA's configuration file so we don't need to add them on the commandline every time:
```
echo "api=<URL>"> ~/.ada/ada.conf
echo "tokenfile=</path/to/token>" >> ~/.ada/ada.conf
```

To investigate your home directory on dCache: 
```
ada-cli list </path/to/dCache/homedir>
```

Create a directory:
```
ada-cli mkdir </path/to/dCache/homedir/testdir>
```

Next, we will create a testfile and upload it to the directory we just created:
```
fallocate -x -l 1G testfile (or "mkfile 1g $testfile" on Darwin/macOS)
ada-cli upload testfile </path/to/dCache/homedir/testdir>
```

Check if the file was uploaded:
```
ada-cli list </path/to/dCache/homedir/testdir>
```

Let's move/rename the file (or go to advanced examples first):
```
ada-cli mv </path/to/dCache/homedir/testdir/testfile> </path/to/dCache/homedir/testdir/testfile2>
```

To delete the file:
```
ada-cli delete </path/to/dCache/homedir/testdir/testfile2>
```

Then delete the directory:
```
ada-cli delete --recursive </path/to/dCache/homedir/testdir/>
```
ADA refuses to delete or move a symlink, or to delete a directory that contains one: dCache would delete or move the
file or directory that the symlink points to. You can delete or move a symlink through an NFS mount of dCache.

These are the most-used commands of `ada-cli`, below are more advanced examples.

## Advanced examples

### Set labels and extended attributes
This functionality allows you to set labels to a file, to make it easier to find and group files together. Note that a file can have multiple labels. With `setlabel` you can attach a label to a file:
```
ada-cli setlabel </path/to/dCache/homedir/testdir/testfile> testlabel
```
Check if the label was correctly set:
```
ada-cli lslabel </path/to/dCache/homedir/testdir/testfile> 
```
You can also search a folder to find files with a certain label. 
```
ada-cli findlabel </path/to/dCache/homedir/testdir> testlabel
```
This finds only files with exactly the label `testlabel`. With `findlabel` you can also use regular expressions. The
expression must match the whole label, so use `.*` for "anything". For example, to find labels that start with `test`:
```
ada-cli findlabel </path/to/dCache/homedir/testdir> "test.*"
```
or labels that contain `test` anywhere:
```
ada-cli findlabel </path/to/dCache/homedir/testdir> ".*test.*"
```
Put the expression in quotes, so the shell doesn't change it.

[!WARNING]  
Be aware that **labels are not private**:
every user of the same dCache instance can see a label, together with
the names of the files that have it. This can leak information when file
names are confidential, e.g. when they contain a person's name or a
project name. So don't label files whose names are confidential, and don't put
confidential information in a label.

If you want to tag files without others seeing it, consider extended
attributes instead (`setxattr`, `lsxattr`, `findxattr`). Unlike labels,
they are not shown to every user of the dCache instance.

To set a key=value pair attribute to a file:
```
ada-cli setxattr </path/to/dCache/homedir/testdir/testfile>
```
You will be prompted to give attributes as a key value pair. Enter:
```
test_key=test_value
```
To check if the attribute is correctly set:
```
ada-cli lsxattr </path/to/dCache/homedir/testdir/testfile>
```
To find files with a certain key=value attribute:
```
ada-cli findxattr </path/to/dCache/homedir/testdir/ test_key test_value
```
or to search all attribute keys for a matching value:
```
ada-cli findxattr --all </path/to/dCache/homedir/testdir/ test_value
```
Also with `findxattr` regular expressions can be used. They must match the whole value:
```
ada-cli findxattr --all </path/to/dCache/homedir/testdir/ "test.*"
```

### Obtaining macaroons

A macaroon is a bearer token that dCache issues on request. It
authorizes **anyone who has it**, within the restrictions (caveats) you
give it. You can use it to share data with others, or to give a job or
script only the access it needs.

```
ada-cli --netrc --api <URL> getmacaroon /pnfs/example.org/data/project \
        --permissions DOWNLOAD,LIST --duration 7d --ip 192.0.2.0/24
```

Restrict a macaroon as much as possible, to limit the damage when it
gets into the wrong hands:

- `--permissions`: only the activities that are needed (default:
  `DOWNLOAD,LIST`). Possible: `DOWNLOAD`, `UPLOAD`, `DELETE`, `MANAGE`
  (rename/move), `LIST`, `READ_METADATA`, `UPDATE_METADATA`, `STAGE`, or
  `ALL`. With `ALL`, the macaroon gets no `activity` caveat: a macaroon
  without one allows all activities. ADA shows this as
  `activity: all (no activity caveat)`.
- `--duration`: as short as possible (default: `12h`). Use a number with
  a unit `s`, `m` (minutes), `h`, `d` or `w` (e.g. `30m`, `7d`,
  `1d12h`), or an ISO 8601 duration (e.g. `PT12H`). Months and years are
  not supported. dCache may refuse a validity that is longer than it
  allows.
- `--ip`: the addresses or subnets where the macaroon will be used, e.g.
  `192.0.2.0/24,2001:db8::/32`. A system may have both an IPv4 and an
  IPv6 address; add both. `--ip auto` uses the public address(es) of the
  system you run ADA on. You can combine it with other addresses, e.g.
  `--ip auto,192.0.2.0/24` for a macaroon that works both on your own
  system and on someone else's. A default can be set with `macaroon_ip` in
  `ada.conf`, e.g. by a sysadmin in `/etc/ada.conf` for the subnets of the
  local services; `--ip` overrides it.
- `--chroot`: make the path the root directory of the macaroon, hiding
  the directories above it.
- `--max-file-size`: the maximum size of an uploaded file, e.g. `10G`
  (10^9 bytes) or `10Gi` (2^30 bytes).

A macaroon can't give more access than you have yourself. So ADA first
checks the path, and refuses when it doesn't exist, when you have no
access to it, or when you can't list it and the macaroon allows `LIST`.
With `UPLOAD` or `MANAGE`, the path may be one that doesn't exist yet,
as long as its directory does; ADA then warns, in case of a typo.

ADA warns when a macaroon has no IP caveat, allows all activities, is
valid for longer than one week, or stays valid after the OIDC token it
was obtained with. Send macaroons only through private channels, not by
email.

You can't use a macaroon to obtain a new macaroon. Authenticate with an
OIDC token (`--tokenfile` with an OIDC token, or `--tokenclient`), a
username and password (`--netrc`, `--netrcfile`), or an X.509 proxy
(`--proxy`, `--proxyfile`).

With `--output` you choose what ADA gives you:

- `macaroon` (default): only the macaroon is printed on stdout; the
  properties and warnings go to stderr. So you can do
  `export BEARER_TOKEN=$(ada-cli ... getmacaroon ...)`.
- `link`: a link that opens the path with the macaroon, e.g. in a
  browser. Open it in a private window, so that you're authenticated by
  the macaroon only.
- `tokenfile NAME`: the macaroon is saved in `NAME.conf`, in rclone
  config format, with permissions 600. ADA adds `.conf` if `NAME`
  doesn't end with it, so `share` and `share.conf` both give
  `share.conf`. You can use it with `ada-cli --tokenfile share.conf`,
  and with rclone, with the name as the remote name:
  `rclone --config share.conf ls share:/pnfs/example.org/data/project`.

  **Warning:** an existing file with that name is always overwritten,
  without asking and whatever it contains. Check the name before you
  run the command.

ADA logs the properties of each macaroon you obtain, including its
unique ID (`iid`), in `~/.ada/macaroons.log` (one JSON object per line;
`jq . ~/.ada/macaroons.log` shows it more readably). The macaroon itself
is not logged, so the log can't be used to steal it.

For more examples of how to use a macaroon (curl, rclone, browser), see
the dCache User Guide, chapter
[Understanding macaroons](https://www.dcache.org/manuals/UserGuide-11.2/macaroons.shtml).

### Revoking macaroons

If a macaroon has leaked, or should stop working before it expires, you
can revoke it. Within a few seconds, dCache refuses the macaroon:

```
ada-cli --api <URL> revokemacaroon share.conf
```

Revocation is a last resort. The best protection is to restrict a
macaroon as much as possible when you obtain it (see above). Revocation
needs a recent dCache version; if dCache doesn't support it, ADA tells
you so.

Which macaroon is revoked:

- `revokemacaroon FILE`: the macaroon in `FILE`, which can be:
  - an rclone config file with a `bearer_token` line, such as the
    tokenfiles that `ada-cli getmacaroon` makes;
  - a text file with nothing but the macaroon in it;
  - a text file with a link that contains the macaroon
    (`https://...?authz=...`).
- `revokemacaroon -`: the macaroon read from stdin. You can paste the
  macaroon, a link that contains it, or the content of a tokenfile, then
  press Ctrl-D. ADA doesn't accept the macaroon itself as an argument, to
  keep it out of your shell history.
- `revokemacaroon` without a file: the macaroon you authenticate with
  (`--tokenfile`, `--token`, or your configuration).

You can only revoke macaroons that you obtained yourself. When you give
a file or `-` without authentication options, ADA authenticates with the
macaroon itself. If its IP caveat doesn't allow the system you run ADA
on, authenticate as the same user in another way, e.g.
`ada-cli --netrc --api <URL> revokemacaroon share.conf`.

After revoking:

- A tokenfile with the macaroon is renamed to `<name>.revoked` (or
  `<name>.revoked.1`, etc.), so it isn't used by accident. It is not
  removed, because it may contain other information.
- If the macaroon was in `$BEARER_TOKEN`, ADA reminds you to remove it
  with `unset BEARER_TOKEN`.
- The revocation is logged in `~/.ada/macaroons.log`.

ADA doesn't revoke an expired macaroon: it can't be used anymore anyway.
Before revoking, ADA checks with the macaroon itself whether dCache
already refuses it as revoked; if so, ADA tells you that it had already
been revoked.
dCache limits how many macaroons a user can revoke (by default 100). A
revoked macaroon no longer counts once it would have expired anyway.

If you don't have the macaroon anymore, ask your dCache administrators
to revoke it by its Issue ID (`iid`). The Issue IDs of the macaroons you
obtained with ADA are in `~/.ada/macaroons.log`.

When you use a revoked macaroon, ADA shows dCache's reason, e.g.
`macaroon has been revoked`.


### Using different authentication methods

`--token`, `--tokenfile`, `--tokenclient`, `--netrc`, `--netrcfile`,  `--proxy`, and `--proxyfile`
are mutually exclusive. Use `--token` to explicitly request token
authentication from the `$BEARER_TOKEN` environment variable (the token value
itself is never passed on the command line):
```
export BEARER_TOKEN=<your-bearer-token>
ada-cli --token --api <URL> whoami
```

Use `--tokenclient` to instruct ADA to use oidc-agent with the specified client configuration.
This requires that the requested client configuration is known to oidc-agent:
```
ada-cli --tokenclient <clientConfigName> --api <URL> whoami
```

Use `--netrc` to explicitly request netrc-based password authentication from
`~/.netrc`, or `--netrcfile` to use a different file. The file must not be
world-readable or world-writable:
```
ada-cli --netrc --api <URL> whoami
ada-cli --netrcfile /path/to/netrc --api <URL> whoami
```
The API and the WebDAV door, which ADA uses for uploads, downloads and macaroons, often run on different hosts. For each
request, ADA uses the first of these entries that the netrc file has:

1. the entry for the host that the request goes to;
2. the entry for the API host;
3. the `default` entry.

So if you have the same username and password everywhere, an entry for the API host is enough:
```
machine dcache-api.example.org login <username> password <password>
```
Add an entry for the host of the WebDAV door if it needs other credentials. With `--debug`, ADA shows which entry it uses.

If you give a WebDAV door yourself (`https://webdav.example.org:2880/pnfs/...`) and dCache doesn't name it as one of its
doors, ADA refuses to send your password or token there: after a typing error, for example, it could be any server. If you
trust the door, add its host name to `trusted_doors` in `ada.conf`, or, for a password, add an entry to the netrc file.

**Warning:** don't put a real password in a `default` entry. It is used for every host without an entry of its own, so
after a typing error in the API address, for example, your password goes to the wrong server. Use an entry with a host
name instead.

Use `--proxy` to explicitly request X.509 proxy authentication, reading the
proxy certificate from `$X509_USER_PROXY` (or `/tmp/x509up_u<uid>` if unset),
or `--proxyfile` to use a different file. By default the proxy is verified
against IGTF Grid CA certificates (`$X509_CERT_DIR`, or
`/etc/grid-security/certificates` if unset); add `--no-igtf` to disable this,
e.g. for a dCache instance with a regular (non-Grid) certificate:
```
ada-cli --proxy --api <URL> whoami
ada-cli --proxyfile /tmp/x509up_u1000 --api <URL> whoami
ada-cli --proxy --no-igtf --api <URL> whoami
```