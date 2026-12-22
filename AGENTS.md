# AGENTS.md

Guidance for coding agents (and humans) working on this repository.
For docstring style, see [CONTRIBUTING.md](CONTRIBUTING.md); it applies
here too.

## Project

`dcache-pyclient` (ADA) is a Python client for [dCache](https://dcache.org/):
a library (`ada.AdaClient`) and a CLI (`ada-cli`). It talks to the dCache
REST API (`.../api/v1`) for metadata and data management, and to a WebDAV door for file
content and obtaining macaroon bearer tokens. It is a Python port of the ADA bash script in
[SpiderScripts](https://github.com/sara-nl/SpiderScripts).

## Philosophy

ADA makes the power of the dCache API available to dCache users, most
of whom are not dCache experts. User-friendliness is a goal in itself,
so keep these principles in mind with every change:

- **Clear error messages.** Say what went wrong in terms the user
  understands (the dCache path, not an encoded API URL), and preferably
  what they can do themselves to fix it, e.g. which command to run or
  which setting to change.
- **Useful debug output.** The debug option should eventually give
  enough information for a helpdesk or dCache admin to help the user
  quickly: which server, path, authentication method and request were
  used, and what dCache answered. Never include credentials.
- **Fail early.** Validate as much as possible before doing the real
  work, so a problem is reported right away instead of halfway through
  or after a long wait. For example, ADA checks a token (expiry,
  permissions, IP caveats) before using it. Commands that inspect
  credentials, such as `viewtoken`, are the exception: they should
  show what's wrong with a token (e.g. that it has expired) instead of
  refusing it.
- **Prevent problems.** Don't let the user walk into trouble that ADA
  can foresee. For example, ADA refuses to download a file that is only
  on tape: dCache would stage it while the connection waits, which can
  take hours, leads to timeouts, and staging files one by one is very
  inefficient for the tape system. Instead, ADA tells the user to stage
  the files first, in bulk.

## Layout

| Path | Contents |
|---|---|
| `src/ada/client.py` | `AdaClient`, the public library API |
| `src/ada/api.py` | `DcacheAPI`: HTTP to the REST API, error mapping |
| `src/ada/webdav.py` | WebDAV client for upload/download |
| `src/ada/auth.py` | Authentication: token, tokenfile, oidc-agent, netrc, X.509 proxy; token checks |
| `src/ada/config.py` | Config files, environment variables, precedence |
| `src/ada/services/` | One service per area (namespace, checksum, staging, labels, xattr, ...) |
| `src/ada/cli/` | `ada-cli`: argument parsing, commands, output formatting |
| `src/ada/exceptions.py` | `AdaError` and its subclasses |
| `src/ada/etc/ada.conf` | Bundled default config (everything commented out) |
| `tests/unit/` | Unit tests, no network |
| `tests/integration/` | Tests against a live dCache instance |
| `docs/` | Sphinx documentation, published to GitHub Pages |

## Setup

```
python3 -m venv .venv
.venv/bin/pip install -e . pytest flake8
```

## Checks

Run what CI runs (`.github/workflows/unittest.yml`) before proposing a
change:

```
.venv/bin/flake8 src tests --count --select=E9,F63,F7,F82 --show-source --statistics
.venv/bin/pytest tests/unit
```

**Platforms:** ADA is meant for Linux, in particular cluster login
nodes (e.g. EL 9), and should also work on macOS.
ADA should support EL 10 systems because they will be mainstream soon.
Windows is not supported: the config security checks rely on Unix file
permissions. CI only tests on Linux. Don't add platform-specific code
without keeping Linux and macOS working.

CI tests Python 3.9 to 3.15. **Keep Python 3.9 working**: it is the system
Python of EL 9, which many cluster users have. Use
`from __future__ import annotations` for `X | Y` and `list[str]` in
annotations, and avoid 3.10+ features at runtime (`match`,
`X | Y` outside annotations, `zip(strict=...)`, etc.).

### Integration tests

These need a dCache instance and credentials, which only the maintainers
have. Don't expect to run them unless the maintainer has set them up.

```
PATH=$PWD/.venv/bin:$PATH .venv/bin/pytest tests/integration --target-env tests/env_test.json -v -rs
```

- `tests/env.json` is the template for the target environment file;
  the real ones (`tests/env_*.json`) are gitignored.
- The tokenfile named there (`tokenfile_*.conf`) is gitignored. Never
  commit it, print it, or paste its contents anywhere.
- `ada-cli` must be on `PATH`, because the CLI tests run it as a
  subprocess.
- If the token has expired, the tests fail with `AdaTokenExpiredError`.
  Ask the maintainer for a new one; don't work around it.
- `-k` matches substrings: `-k Space` also selects `TestClassNamespace`.
- Use `-rs` to see skip reasons. Tests that depend on server state (e.g.
  whether quota is set) skip with a reason that says what was found.

### Documentation

```
scripts/build_docs.sh -n                  # needs sphinx, sphinx_rtd_theme, myst_parser
python scripts/check_docs_only.py main    # for docs-only changes: proves no code changed
```

## Conventions

- **Line endings:** some files use CRLF (several modules in
  `src/ada/services/`). Keep each file's existing line endings; don't
  convert them as a side effect of an edit.
- **Errors:** raise a subclass of `AdaError` from `exceptions.py`, not a
  bare exception. Write the message for the user (see
  [Philosophy](#philosophy)).
- **Dependencies:** keep the number of external dependencies small.
  ADA runs on clusters where users can't always install packages
  freely, and every dependency must keep working with Python 3.9.
  Prefer the standard library; the only required dependency is
  `httpx`, and `liboidcagent` is optional. Discuss a new dependency
  with the maintainer before adding it.
- **Synchronous HTTP:** ADA uses a sync `httpx.Client`. Keep the public
  API synchronous (see #92 for plans on concurrency).
- **HTTP/1.1:** dCache gives the reason for a 401 only in the HTTP/1.1
  status line (`response.reason_phrase`, e.g. `macaroon login denied:
  ... IP caveat ...`); the body is empty. Don't switch to HTTP/2, which
  has no reason phrase.
- **Config security:** config files decide where credentials are sent
  (`api=`), so ADA refuses world-writable config files and credential
  files readable by others. Don't weaken these checks. In tests, parse a
  config file directly instead of relaxing the check.
- **Config precedence**, lowest to highest: bundled `src/ada/etc/ada.conf`,
  `/etc/ada.conf`, `~/.ada/ada.conf`, environment variables (`ada_*`),
  command line arguments. The bundled file must not set real defaults
  for `api` or credentials.
- **Tests:** add unit tests for new behaviour. Ask the maintainer whether tests should be added for bug fixes. Prefer
  `pytest.mark.parametrize` over copies of a test. A test should fail if
  the feature breaks; check that it does (e.g. by temporarily breaking
  the code) when it isn't obvious.
- **Scope:** keep a change to what the issue asks. Mention other problems
  you notice instead of fixing them in the same branch.

## Git and GitHub workflow

- Upstream is `sara-nl/dcache-pyclient`. Maintainers work from their own
  fork and open pull requests to upstream `main`.
- Never commit directly to upstream.
- One branch per issue, created from the latest upstream `main`, named
  `<issue number>-<short-description>` (e.g. `79-not-found-path`).
- Commit messages: a short imperative summary, a blank line, then why
  the change was made. Add `Fixes #<issue>` when it closes an issue.
- If you are a coding agent, add yourself as co-author of your commits
  with a `Co-Authored-By:` trailer that names you (e.g. the model),
  so it is transparent which changes were made with an agent.
- Don't commit, push, force-push, delete branches or open pull requests
  without the maintainer's go-ahead. Never touch other people's branches.
- Never push changes to `.github/workflows/` yourself. Propose the
  change and hand it to the maintainer, who applies it. (The agent's
  GitHub token deliberately lacks the `workflow` scope, so such a push
  is refused anyway.)
- Before starting on a branch, check with `git merge-tree` whether it is
  likely to conflict with open pull requests.

## dCache notes

- REST API reference: `https://<host>:<port>/api/v1/openapi.json`
  (OpenAPI 3) on newer dCache versions, and
  `https://<host>:<port>/api/v1/swagger.json` (Swagger 2.0) on older
  ones. An instance serves one of the two and answers 404 for the
  other, so try both. They may need authentication: without it, both
  answer 401.
- dCache documentation: <https://dcache.org/documentation/>. The User
  Guide is the manual for users; The Book is the manual for dCache
  admins. Both are numbered like the dCache release they belong to.
  ADA must support the Golden Releases (dCache's long-term supported
  releases) and keep supporting them as long as they are supported.
- `GET namespace/<dir>?children=true&checksum=true` returns the
  checksums of all children in one request.
- Labels are visible to all users of a dCache instance, together with
  the file names. Extended attributes are not. Keep the warning about
  this in the docs.
- `GET usersession` only works with a dCache View browser session
  cookie, not with tokens or passwords; use `GET user` instead.
- A dCache instance usually consists of many servers: the REST API,
  the WebDAV doors and the pools often run on different hosts (test
  instances may have them all on one host, which can be misleading).
  Don't assume that they share a host, e.g. when looking up
  credentials (#109).
- ADA can find a WebDAV door from the API address
  (`discover_webdav_door()` in `src/ada/webdav.py`): from the `url =`
  in an rclone tokenfile, from `dcache-view.endpoints.webdav` in the
  frontend's `/scripts/config.js`, or from `GET doors`. What these
  return depends on how the dCache admin configured them: the
  `config.js` entry may be empty, and `GET doors` may list no door
  that fits (https, root `/`, read and write access).
- The other way round, a WebDAV door may serve
  `/.well-known/wlcg-tape-rest-api`, a JSON file for WLCG whose
  `endpoints[].uri` is the API's tape endpoint, e.g.
  `https://dcache.example.org:3880/api/v1/tape`; strip `/tape` to get
  the API address. WLCG Tier-1 sites configure this; other dCache
  instances most likely don't. dCache ships an example file pointing
  to `example.org`, so don't trust the URI blindly. ADA doesn't use
  this yet.
- A WebDAV door may redirect a transfer to a pool, on another host and
  port, e.g. `https://pool.example.org:23512/<path>?dcache-http-uuid=...&dcache-http-ref=...`.
  That URL itself authorizes the transfer, once: the pool needs no
  credentials. Don't send credentials to the redirect target (#110). Doors
  can also be configured to proxy the data instead of redirecting.
- Files that are only on tape (nearline) must be staged before
  download; ADA refuses to download them, because dCache would otherwise
  stage silently while the connection waits.
- Some projects don't allow their users to list directories: a lookup
  or download of a known path works, but a listing gives 403. Never
  make a listing a precondition for an operation that doesn't need
  one (download, upload, stat, ...); check a path with a stat
  (`GET namespace/<path>`) instead.
- dCache instances are shared. Don't run load tests or unbounded
  parallel requests against them.

## Security and privacy

- Never print, log or commit tokens, macaroons, passwords or proxy
  certificates. When showing request results, leave out credentials.
- Don't send maintainers' personal details (names, email addresses) to
  outside services.
