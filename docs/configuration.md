# Configuration

ADA configuration options can be given as in a config file, environmental variables, or (CLI/constructor) arguments. In order of precedence from high to low:

```
CLI/constructor arguments ← Environment variables ← ~/.ada/ada.conf ←  /etc/ada.conf  ← <package>/etc/ada.conf 
```

The configuration options are:

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `api` | string | - | dCache REST API URL (must start with `https://` and end with `/api/v1` or `/api/v2`) |
| `channel_timeout` | integer | `3600` | Default SSE channel timeout in seconds |
| `upload_stall_timeout` | integer | `240` | How long an upload may wait when dCache doesn't accept more data, in seconds, e.g. because a pool is busy with other transfers. After 10 seconds, ADA tells that it is waiting. It doesn't limit the total time of an upload. Should be longer than `webdav.mover.timeout` in dCache (default 3 minutes) |
| `debug` | boolean | `false` | Log API requests and responses; `ada-cli` shows them, like `--debug` |
| `tokenfile` | string | — | Default token file path (precedence over tokenclient and netrcfile) |
| `tokenclient` | string | — | Default OIDC client config to use (needs oidc-agent, precedence over netrcfile) |
| `netrcfile` | string | — | Default netrc file path (precedence over proxy authentification)|
| `igtf` | boolean | `true` | Use IGTF Grid certificates for proxy authentication |
| `macaroon_ip` | string | — | Default IP caveat for `getmacaroon`: comma-separated IP addresses and/or subnets (overridden by `--ip`) |
| `trusted_doors` | string | — | WebDAV doors that you trust with your token or password: comma-separated host names. Only needed if you give a door yourself, in front of a path, and dCache doesn't name it as one of its doors |

Note that the order of precedence for authentication is (high-to-low):
```
token ← tokenfile ← tokenclient ← netrcfile ← Grid proxy
```

The CLI `--token` flag does not take a value; it explicitly selects token
authentication and reads the token from the `$BEARER_TOKEN` environment
variable, raising an error if it is not set. It is mutually exclusive with
`--tokenfile`, `--tokenclient`, `--netrcfile`, `--netrc`, `--proxyfile`, and `--proxy`. If none
of these is given, `$BEARER_TOKEN` is still used automatically when set (see
[Environment Variables](#environment-variables)).

If `$BEARER_TOKEN` is set but empty, ADA refuses it with an error, instead
of silently using another authentication method (which may have other
permissions). An empty variable usually means that the command that should
have set it failed, e.g. `export BEARER_TOKEN=$(ada-cli getmacaroon ...)`.
Unset it (`unset BEARER_TOKEN`) to use another method.

The CLI `--netrc` flag does not take a value; it explicitly selects netrc-based
password authentication from `~/.netrc`. Use `--netrcfile PATH` instead to use a
different file. Either way, the file must exist and must not be world-readable
or world-writable, or an error is raised.

The CLI `--proxy` flag does not take a value; it explicitly selects X.509
proxy authentication, reading the proxy certificate from `$X509_USER_PROXY`
(or `/tmp/x509up_u<uid>` if unset). Use `--proxyfile PATH` instead to use a
different file. By default the proxy is verified against IGTF Grid CA
certificates; pass `--no-igtf` to disable this (overriding the `igtf` config
value for this run).

All of `--token`, `--tokenfile`, `--tokenclient`, `--netrc`, `--netrcfile`, `--proxy`, and
`--proxyfile` are mutually exclusive with each other.

## Config File

ADA uses a simple `key=value` format, with lines starting with `#` as comments. This is compatible with the original Bash version. An example can be found in [ada.conf](https://github.com/sara-nl/dcache-pyclient/blob/main/src/ada/etc/ada.conf).

```ini
# ADA configuration
api=https://dcacheview.grid.surfsara.nl:22880/api/v1
tokenfile=tokenfile.conf
igtf=true
channel_timeout=3600
debug=false
netrcfile=~/.netrc
```

Config file location, in order of precedence from high to low, is expected to be:

| Priority | Path | Description |
|----------|------|-------------|
| 1 (highest) | `~/.ada/ada.conf` | User-level config |
| 2 | `/etc/ada.conf` | System-wide config |
| 3 (lowest) | `<package>/etc/ada.conf` | Bundled defaults |

Note that all config files found are loaded and cascaded (lowest precedence first), so a higher-precedence file only needs to set the values it wants to override; anything it leaves unset falls through to the next file.

## Environment Variables

Environment variables override config file values. They are checked after loading config files but before applying explicit CLI arguments.

| Variable | Overrides | Description |
|----------|-----------|-------------|
| `ada_api` | `api` | dCache API URL |
| `ada_debug` | `debug` | Enable debug output (`true`/`false`) |
| `ada_channel_timeout` | `channel_timeout` | SSE channel timeout |
| `ada_upload_stall_timeout` | `upload_stall_timeout` | How long an upload may wait when dCache doesn't accept more data, in seconds |
| `ada_igtf` | `igtf` | Use IGTF certificates |
| `ada_tokenfile` | `tokenfile` | Token file path (precedence over tokenclient and ada_netrcfile)|
| `ada_tokenclient` | `tokenclient` | OIDC client config (needs oidc-agent, precedence over ada_netrcfile)|
| `ada_netrcfile` | `netrcfile` | Netrc file path (precedence over X509_USER_PROXY) |
| `ada_macaroon_ip` | `macaroon_ip` | Default IP caveat for `getmacaroon` |
| `ada_trusted_doors` | `trusted_doors` | WebDAV doors that you trust with your token or password, although dCache doesn't name them: comma-separated host names |
| `BEARER_TOKEN` | — | Direct bearer token string (precedence over ada_tokenfile) |
| `X509_USER_PROXY` | — | X.509 proxy file path |
| `X509_CERT_DIR` | — | Grid certificate directory |

Environment variables must be **exported** to be visible to `ada-cli`, since
it runs as a separate process. Setting `ada_netrcfile=~/.netrc` on its own
line only creates a shell-local variable that the next command never sees;
use `export ada_netrcfile=~/.netrc`, or set it inline for a single command:
```bash
ada_netrcfile=~/.netrc ada-cli whoami
```
This applies to any shell-based tool, not just ADA.

File-path values (`tokenfile`, `netrcfile`, proxy file/cert dir) may use a
leading `~` for your home directory. In CLI arguments and exported
environment variables, the shell expands `~` before ADA ever sees it. In
`ada.conf`, `~` is read as plain text and expanded by ADA itself.

## Example Setup

Minimal setup to avoid passing arguments every time:

```bash
# Create config directory
mkdir -p ~/.ada
chmod 700 ~/.ada

# Create config file
cat > ~/.ada/ada.conf << 'EOF'
api=https://dcacheview.grid.surfsara.nl:22880/api/v1
EOF

# Store your token
echo "your-bearer-token-here" > ~/.ada/token
chmod 600 ~/.ada/token

# Point to it in config
echo "tokenfile=$HOME/.ada/token" >> ~/.ada/ada.conf
```

Now you can use ADA without any arguments:

```bash
ada-cli whoami
ada-cli list /pnfs/grid.sara.nl/data/myproject
```

## Library Configuration

When using ADA as a library, you can also pass custom config paths (in order of high-to-low precedence):

```python
from ada.client import AdaClient

# Use default config file search
client = AdaClient()

# Use custom config paths
client = AdaClient(config_paths=["/custom/path/ada.conf"])

# Override everything explicitly (ignores config files for these values)
client = AdaClient(
    api="https://dcacheview.grid.surfsara.nl:22880/api/v1",
    tokenfile="/path/to/token",
    debug=True,
)
```

Explicit constructor arguments always have the highest priority.