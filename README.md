<p align="center">
  <img src="static/icon.png" alt="WSWO-LP 97.3 Play History" width="128" height="128" />
</p>

# WSWO-LP 97.3 Play History

A private web app that keeps a permanent archive of every song played on
WSWO-LP 97.3, matches each track to Apple Music, Spotify and YouTube, and lets
signed-in listeners browse, search and build playlists from it.

It replaces the original app kept in `_old/`, rebuilt on the python-webserver
template (Starlette + uvicorn, SQLite, link-based login).

## What it does

- **Archives the station feed.** A background job reads the station's play
  history feed every `history.refresh_seconds` and adds new plays to each
  instance's own archive, `instances/<iid>/storage/history/history.db` in the
  app directory, a plain SQLite file.
- **Links tracks to streaming services.** A second job resolves each track to
  its id on each configured service. Apple Music needs no keys; Spotify and
  YouTube use the keys entered on the Streaming services card (each instance
  has its own), and fall back to search links without them.
- **Builds playlists.** With a listener's one-time OAuth grant
  (`scripts/run.sh manage authorize spotify|youtube`, with
  `--instance <iid>` when the server has more than one instance), playlists can
  be written into their account.
- **Moves between servers.** The Import / export screen
  (`/admin/import-export`, for the owner and instance admins, inside an
  instance) downloads that instance's archive as one `history.db`, and
  merges a `history.db` (this app's or the original's) or an "Every play" CSV
  into the archive. The merge only adds plays that are missing, so it never
  duplicates or replaces what a server has already logged.
- **Login required for everything.** There is no public signup: the owner hands
  out login links or invite links.
- **Instances.** One server can host several isolated instances, each with its
  own accounts, archive, streaming keys and log, managed by the owner on the
  Instances screen (`/owner/instances`). A server from before instances moves
  its data into one, called "Default", on its first start: see
  `scripts/run.sh manage migrate-instances --dry-run`.

## Running it

Locally, from this checkout:

```bash
scripts/run.sh
```

Then get a login link for the owner:

```bash
scripts/login.sh
```

In Docker (no compose; every flag is in the script):

```bash
docker/run.sh
```

All settings live in `config/config.yaml` (defaults and comments in
`config/defaults.yaml`). Nothing is read from environment variables. The
station feed and listen URLs are under `history:`.

Useful admin commands:

```bash
scripts/run.sh manage list-users
scripts/run.sh manage create-login --name "Name" --role user
scripts/run.sh manage paths
scripts/run.sh config check
```

## Layout

| Path | What it is |
| --- | --- |
| `app/history/` | Feed reader, archive, streaming-service adapters, OAuth grant |
| `app/routes/history.py` | The history API |
| `app/core/`, `app/models/`, `app/routes/` | The template: auth, settings, jobs, keys, webhooks |
| `static/` | The single-page frontend (`index.html`, `js/history.js`) |
| `static/icon.png` | The app icon (see below) |
| `config/` | `config.yaml`, defaults, UI text (`language.yaml`), API docs |
| `docker/` | Image build and run scripts |
| `misc/icon/icon.svg` | Source for the app icon |
| `_old/` | The original app, kept for reference |

## App icon

The icon is an art-deco jukebox with the Wayne "W" on its front, redrawn from
the original `_old/favicon.png`. Its source is `misc/icon/icon.svg`.

The server builds the favicon, home-screen icons and web manifest from
`static/icon.png`, so after editing the SVG, re-export that one file:

```bash
rsvg-convert -w 512 -h 512 misc/icon/icon.svg -o static/icon.png
```

The change shows on the next page load; no restart is needed.
