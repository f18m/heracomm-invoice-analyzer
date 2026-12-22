# Configuration

Every setting of `hera`, with examples. Settings come from, in order of precedence:

1. **command-line options**, e.g. `hera --data-dir ~/bills serve --port 9000`;
2. **environment variables** (below);
3. **files** in the data folder: `portal.toml` for the Hera portal accounts.

Secrets (passwords, notification URLs with tokens) can come from a file instead of the
environment: the `*_FILE` variables name such a file, e.g. a Docker secret mounted under
`/run/secrets/`. A password file holds just the password; a final newline is ignored.

## Environment variables

### Everywhere

| Variable | Default | What it sets |
|---|---|---|
| `HERA_DATA_DIR` | `./data` | the data folder: database, PDF archive, reports, `portal.toml` (option `--data-dir`) |

### Hera portal (`hera portal ...` and the sync of `hera serve`)

Used only when there is no `portal.toml` in the data folder: one account, named `default`.

| Variable | Default | What it sets |
|---|---|---|
| `HERA_EMAIL` | (asked in a terminal) | the account's e-mail |
| `HERA_PASSWORD` | (asked in a terminal) | the account's password |
| `HERA_PASSWORD_FILE` | | a file holding the account's password, if `HERA_PASSWORD` is not set |

### Web application (`hera serve`)

| Variable | Default | What it sets |
|---|---|---|
| `HERA_HOST` | `127.0.0.1` | the listen address (option `--host`); the Docker image sets `0.0.0.0` |
| `HERA_PORT` | `8080` | the listen port (option `--port`) |
| `HERA_SYNC_AT` | none: no daily sync | the local time of the daily sync, `HH:MM` (option `--sync-at`) |
| `HERA_INBOX` | none | a folder whose new PDFs and ZIP files each sync imports (option `--inbox`) |
| `HERA_UI_AUTH` | `password` | `password`: the browser asks for the UI password; `off`: no password, for a reverse proxy that does TLS and authentication itself |
| `HERA_UI_PASSWORD_FILE` | | a file holding the UI password |
| `HERA_UI_PASSWORD` | | the UI password, if `HERA_UI_PASSWORD_FILE` is not set |
| `HERA_NOTIFY_FILE` | | a file of notification targets, [Apprise URLs](https://github.com/caronc/apprise/wiki), one per line (or space-separated); lines starting with `#` are comments |
| `HERA_NOTIFY` | | the targets, space-separated, if `HERA_NOTIFY_FILE` is not set; neither: no notifications |
| `HERA_NOTIFY_ON` | `failure,errors,bills` | what to notify after a sync: some of `failure` (the sync failed), `errors` (new check errors), `bills` (new bills) |
| `TZ` | the system's | the time zone of the daily sync and of the times shown, e.g. `Europe/Rome` |

Without a UI password, and with `HERA_UI_AUTH` not `off`, `hera serve` refuses to listen on
anything but this machine (`127.0.0.1`, `localhost`, `::1`). The UI is plain HTTP: reach it
over your LAN or a VPN, or put it behind a reverse proxy for HTTPS.

`hera notify-test` reads the same `HERA_NOTIFY_FILE`, `HERA_NOTIFY` and `HERA_NOTIFY_ON`.

### Docker Compose (`.env` next to `compose.yaml`)

These only exist in `compose.yaml`, which passes them on; copy `example.env` to `.env` and
edit it. Passwords and notification targets go in `secrets/`, not here.

| Variable | Default | What it sets |
|---|---|---|
| `HERA_EMAIL`, `TZ`, `HERA_SYNC_AT`, `HERA_NOTIFY_ON`, `HERA_UI_AUTH` | as in `example.env` | as above |
| `HERA_UI_PORT` | `8080` | the host port of the web UI |
| `GRAFANA_PORT` | `3000` | the host port of Grafana |
| `HERA_UID`, `HERA_GID` | `1000` | the user and group the containers run as: the owner of `data/`, `inbox/` and `grafana/` |

| File | What it holds |
|---|---|
| `secrets/ui_password` | the UI password |
| `secrets/hera_password` | the password of the `HERA_EMAIL` account (may be empty with `portal.toml`) |
| `secrets/notify` | notification targets, one Apprise URL per line (may be empty: no notifications) |

## `portal.toml`: several Hera accounts

To sync more than one Hera login (e.g. two homes), list them in `portal.toml` in the data
folder. When the file exists, `HERA_EMAIL` and `HERA_PASSWORD` are not used.

Each account is a `[[account]]` table:

| Key | Required | What it sets |
|---|---|---|
| `name` | yes | how hera refers to the account (`--account NAME`, the sync log); unique |
| `email` | yes | the account's e-mail |
| `password_file` | one of the two | a file holding the password; `~` is expanded |
| `password_env` | one of the two | an environment variable holding the password |

The password itself is never written in `portal.toml`: a `password` key is refused.

### Examples

One account, the password in a file:

```toml
[[account]]
name = "casa"
email = "you@example.com"
password_file = "~/.config/hera/casa-password"
```

Two accounts in Docker Compose, the passwords as Docker secrets: add the secrets to
`compose.yaml` (`secrets:` of the `hera` service, and the top-level `secrets:`), then

```toml
[[account]]
name = "casa"
email = "you@example.com"
password_file = "/run/secrets/hera_casa"

[[account]]
name = "mare"
email = "someone@example.com"
password_file = "/run/secrets/hera_mare"
```

An account whose password comes from the environment, e.g. from a password manager:

```toml
[[account]]
name = "mare"
email = "someone@example.com"
password_env = "HERA_PASSWORD_MARE"
```

```
HERA_PASSWORD_MARE="$(pass show hera/mare)" hera portal sync --account mare
```

## Examples

**Command line only**, e.g. to keep a folder of bills organised by hand or by an AI agent:

```
export HERA_DATA_DIR=~/bills/hera
hera import ~/Downloads/*.pdf && hera check && hera report
```

**The web application on your own computer**, no password (it only listens on 127.0.0.1):

```
hera serve --inbox ~/Downloads/bills --sync-at 07:00
```

**Behind a reverse proxy** that does HTTPS and the login (e.g. Caddy with `basic_auth`, or
an authenticating proxy such as Authelia): set `HERA_UI_AUTH=off` in `.env`, and let only the
proxy reach hera's port, e.g. by publishing it on `127.0.0.1` or on the proxy's Docker network.

**Notifications** to the ntfy app and by e-mail, in `secrets/notify`:

```
# one Apprise URL per line
ntfy://my-hera-topic-3f9a1c
mailtos://user:app-password@gmail.com
```
