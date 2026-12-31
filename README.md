# media-control

Framework for storing and displaying a local collection of movies and TV series, and assisting playback.

Management functionality is similar to the ones of Plex or Kodi, but specifically tailored to the author's needs and with full control over the local (sqlite) database. Incorporates IMDb scraping for detailed information about individual movies and series.

## Features

- Scans a local media library and syncs it into a SQLite database. Movies live in one subdirectory each, named `Title_Year_ttIMDbID`; series use the same convention for the series folder, with episodes inside per-season subfolders (`S01`, `S02`, ...). Kaleidescape-owned titles (no local media file) are supported via empty `.kscape` placeholder files, usable interchangeably with real `.mkv` files. A movie that comes in a file per part (an intermission) names them `NAME_contPt1.mkv`, `NAME_contPt2.mkv`, ... (all parts carry the suffix, numbered from 1 without a gap): they need no `versions.txt` and become the versions "Part 1", "Part 2", ..., or "<name>, Part 1", ... when the version has a name, which goes in `versions.txt` on the first part's file (or as its one line, for every part); a later part takes its first part's `sources.txt` entry unless it has its own.
- Enriches entries with IMDb data: cover art and thumbnails, ratings, vote counts, genres/subgenres (read from the title page's complete interest list, since IMDb's chip row is capped at 10 and cuts off the last subgenres and the genres), languages and countries of origin (in IMDb's order, the first language being the primary one), plot summaries, connections to related titles (sequels, remakes, spin-offs, alternate-language versions, ...), and director/writer/actor credits (including uncredited appearances) with each person's name, birth year and death year.
- Uses IMDb's downloadable offline datasets for bulk metadata (including each series' full episode catalog and per-person details), and SeleniumBase-based online scraping for covers, subgenres, languages/countries, title connections, and full cast/crew credits (scraped per-episode as well as per-movie/series, since a series' director/writer/cast can vary by episode). Movie covers are only auto-downloaded for titles whose primary (first-listed) language is English; series, movies with any other primary language, and movies with no language listed must have their covers added manually.
- Runs [MediaInfo](https://mediaarea.net/en/MediaInfo) against each newly-added local file to record detailed video/audio/subtitle track information (codec, resolution, HDR metadata, bitrate, languages, ...).
- Auto-detects each file's actual black-bar cropping/aspect ratio via `ffmpeg`'s `cropdetect`, sampled across the runtime and reduced to one confident answer -- or left for manual review (a `cropping.txt` override file alongside the media, also usable for content with genuinely variable aspect ratio, e.g. IMAX-expansion scenes) when the detected data doesn't actually support a single confident result.
- Optional, opt-in auto-update: detects a locally-owned file that's been replaced (e.g. with a new remux/remaster, via a newer file mtime) and re-scrapes it from scratch.
- Automatic, rotating DB backups before a sync/refresh, plus an on-demand backup command.
- Flask web UI for browsing/searching/filtering the collection (by title, year, rating, votes, genre/subgenre, primary language, movies vs. series, and for series whether they are mini series, whether they have ended and whether every episode is in the library, plus 3D video and 3D audio -- Dolby Atmos or DTS:X -- in any version, a series through its episodes; a genre/subgenre -- or any of the series and 3D options -- can also be excluded -- right-click, or long-press on touch, turns it into a red "NOT" filter, and a left click flips it straight to "YES") and sorting (title, year, rating, votes, last-modified, random), including per-series episode ownership. The list can also be filtered by a person, chosen in the "Search people" field (title and name searches ignore case and accents: "meduses" finds "L'année des méduses") or by clicking a name in a title's cast & crew (which also resets all other filters; Ctrl/Cmd/middle-click opens the IMDb page instead): the titles they are credited on, narrowed with checkboxes for the kind of credit (created, directed, written, based on, cast -- a union, like the Type boxes), a series counting through its episodes' credits. While it is set, every title says what that person did on it (all their kinds of credit, ticked or not): a band at the bottom of the cover, or in the list view one chip per kind, for a series with the number of episodes. A genre or subgenre chip in a title's overview likewise shows the titles with it (all other filters reset first). A title opened while a person filter is set highlights that person's credits in its cast & crew, opening a collapsed list if they are in it. Languages and countries come with small flags -- in the language filter, in the detail view's languages and production countries and before the language of every audio and subtitle track: a country's own, for a language that of the country it is from (for English the UK's if it is among the title's production countries and the USA is not, else the USA's), none where no flag would fit (sign or historic languages, ...), and drawings of their own for silent titles and for multiple languages; a country goes by the name people use (South Korea, Russia, Soviet Union) rather than ISO 3166's official one. The title detail view shows the languages and production countries and, for a movie, its versions (the files): name, runtime, source (discs link to blu-ray.com), resolution, 3D, codec, HDR, the picture's aspect ratio (all of them for a variable one), bitrate, audio and subtitle tracks -- an audio track says where it comes from when the file has several, discs linked; a film that comes in a file per part (an intermission) is shown as one version when its files carry the `_contPtX` suffix, its versions are named "Part 1", "Part 2", ... or "<name>, Part 1", ... (see the local library layout above; only "Part" ignores case in the name, the comma is optional) and the parts agree in video, audio tracks, sources and subtitles (forced tracks aside): it shows the total runtime followed by "(with intermission)" (each part's runtime on hover) and the combined bitrate, and parts that differ or have a gap stay separate versions; the one of a series lists its seasons with the number of owned and total episodes of each and the year(s) it came out (a partly owned season opens a list of the episodes that are owned, each linking to its IMDb page), and shows the cast & crew; a series has no credits of its own, so its lists are compiled from the credits of its episodes and ranked by how often and how prominently each person appears (a "Created by" line comes from the series-wide creator credits). Writer credits for source material ("based on the novel by", "characters created by", an earlier film's screenplay, ...) are listed separately as "Based on" for movies and series alike, instead of under "Written by". The connections of a title are drawn as a timeline of every title they lead to, in either direction: every release year is one step, with the years on an axis (titles of one year stand side by side, connected ones follow each other under one shared year mark), and it runs from left to right when its steps fit the width, downward otherwise; the line of sequels has spin-offs, remakes and versions beside it (each run of sequels is one straight line where the other connections leave room for it, also through the shadow of a series it leaves), titles in the library are filled and open in place (the others open on IMDb). A series is a stack of cards, a miniseries one with a single layer behind it (the legend says so), and the years it ran are drawn as a faint shadow of its box that runs along the timeline to the year it ended in, which is a slim step of its own on the axis; a series without an end year has a shadow that fades out, and pointing at a series shows the years it ran ("2011–" when there is no end year). Pointing at a title highlights its direct connections, including those the drawing leaves out because a chain of other connections already implies them. The page of a series shows the connections of the series and of its owned episodes: an episode is a box of its own (named with its series, season and episode, and opening that series on the episode), episodes of one series with exactly the same connections share a box, and the boxes of the series and its episodes are outlined like the title itself (the series is a box only if it has connections of its own). Titles that are not in the library and all follow the same titles of the library -- or are all followed by the same ones -- are chained by release year (same-year titles side by side), and many similar titles are folded into one counted box that lists them on a click. A series on the "won't add" list (`wontadd_ids_path`) is as complete as it will get: its cover shows a green badge with a check and the number of episodes owned instead of "x / y", its detail page says "No more episodes planned to be added" and lists only the seasons that have an episode, and in a connection map the titles that are not in the library and are on that list (an episode of such a series counts too) are crossed out with thin parallel diagonals, with a legend entry.
- Basic statistics (yearly counts/ratings charts, franchise/connection clustering) via matplotlib.
- Languages and countries of origin are stored against canonical ISO 639-3/ISO 3166 reference tables rather than raw, differently-shaped codes from each source, so IMDb-parsed and MediaInfo-parsed language data are directly comparable.
- Custom connections: a `custom_connections.txt` file lets you declare relationships between titles that IMDb itself doesn't list (e.g. `tt_id follows tt_id`, `tt_id spin_off_from tt_id`, chains and groups for ordered/undirected relationships) -- reconciled against the database at the end of every sync, without ever overriding or conflicting with IMDb-sourced connections.
- Three-tier console verbosity, configurable per run.

## Project layout

```
main.py                 command-line entry point (sync, refresh, update, stats, backup)
config.py, serverconfig.py, config.example.ini    configuration (serverconfig.py: just the part the web UI needs)
model/                  the data types (media, versions, tracks, people, ...), exceptions, output verbosity
db/                     the SQLite database layer (dbcontrol, backups) and the statistics
scraping/               everything that reads data in: the local library, MediaInfo, ffmpeg cropping detection, IMDb (online and offline datasets), ISO code tables
web/                    the web UI: Flask app (server.py), its templates/ and static/ files, gunicorn settings
deploy/                 deploy.py, which updates the hosted web UI, and the docker image's own config
Dockerfile, compose.yaml, .env.example    the docker setup of the web UI (these have to sit at the project root)
data/                   YOUR data, not in git: the database, covers, backups, the id lists
cache/                  rebuildable files, not in git: the ISO code tables, the IMDb helper DB, the cropping cache, the Chrome profile
```

`data/` and `cache/` are only the defaults of `config.example.ini`: every path is set in `config.ini`.

## Requirements

- Python 3
- `pip install -r requirements.txt`
- The [MediaInfo CLI](https://mediaarea.net/en/MediaInfo/Download) executable, for analyzing locally-owned media files
- An [ffmpeg](https://ffmpeg.org/download.html) executable, for black-bar/aspect-ratio detection
- No separate browser driver to install -- SeleniumBase manages its own chromedriver automatically
- No separate download needed for IMDb's [offline datasets](https://datasets.imdbws.com/) — `python main.py --update` fetches and indexes them into a local helper DB itself

## Configuration

All local paths and settings live in `config.ini`, which is not tracked in git (it's specific to your machine). To set up:

```bash
cp config.example.ini config.ini
```

Then edit `config.ini` with your own paths and settings -- see `config.example.ini` itself for the full, authoritative set of comments; summarized by section below:

**`[paths]`**
- `media_dir` — root directory of your local media library
- `db_path`, `covers_dir`, `covers_small_dir` — where the database and cover images are stored (relative paths resolve against the project directory; by default in `data/`)
- `cache_dir` — optional, defaults to `cache`: where the downloaded ISO code tables are kept (the Chrome profile, the IMDb helper DB and the cropping cache are in `cache/` by default too, set by their own options)
- `mediainfo_path` — path to the MediaInfo CLI executable
- `ffmpeg_path` — path to the ffmpeg executable
- `chrome_profile_dir` — persistent Chrome profile (cookies/session state), reused across runs
- `imdb_helper_db_path` — where the indexed IMDb offline-dataset helper DB is stored (built by `--update`)
- `ignored_ids_path` / `wontadd_ids_path` — text files of IMDb ids (one per line, `#` comments supported): ignored ids must never appear in the DB at all; wontadd ids are fine to have (and, for a series, to partially own) but aren't worth actively adding locally
- `hidden_interest_ids_path` — text file of subgenre interest ids to keep out of the web UI's filter list
- `custom_connections_path` — text file declaring connections between titles that IMDb doesn't list itself (one relationship per line, `#` comments supported); optional, defaults to `custom_connections.txt` if not set -- see the Features list above and the file's own format comments in `config.example.ini`

**`[local_scan]`**
- `ignored_file_patterns` — comma-separated glob patterns (`*`, `?`) for filenames that may sit alongside real media files but should be silently ignored during the local scan (e.g. `*.nfo`)

**`[scraping]`**
- `delay` / `max_count` — throttling for online IMDb scraping (`max_count` counts a series and all its episodes as a single title). `max_count` is just the default; `--max-count N` on the command line overrides it for that one run (e.g. a lower number for a quick daily sync)
- `recover_missing_covers` — whether `--sync` also backfills missing covers (e.g. a deleted file) for every already-owned movie with an English primary language at the end of each run, not just titles newly added that run (its own `max_count`-sized allowance, on top of whatever the rest of the run already spent). Only titles already written to the database are considered, so it finds little to do on a first sync
- `headless` / `page_load_wait` — Chrome headless mode and per-page render wait for online scraping
- `page_load_timeout` — how long a single page-navigation attempt may take before it's treated as failed and retried (see `network_retry_max_wait`/`network_retry_delay`)
- `network_retry_max_wait` / `network_retry_delay` — how a connectivity failure (dropped/refused/reset connection, DNS briefly failing, a stalled request) during online scraping or a file download is retried: keep retrying for up to `network_retry_max_wait` seconds in total, waiting `network_retry_delay` seconds between attempts. Only genuine connectivity failures are retried this way — an IMDb block, a human-verification page, or an unexpected page structure are not, since retrying those wouldn't help

**`[backup]`** — automatic DB backups before `-s`/`-r` (see `-b`/`--backup` below for an on-demand one)
- `auto_backup` — whether they happen automatically at all
- `backup_dir`, `backup_frequency_days`, `backup_max_count` — where backups go, how old the newest one must be before another is made automatically, and how many to keep

**`[helper_db]`** — automatic upkeep of the IMDb offline-dataset helper DB
- `auto_update`, `update_frequency_days` — whether `-s`/`-r` rebuild it automatically once missing/stale, and how old counts as stale
- `auto_refresh` — whether an update (automatic or manual `-u`) is immediately followed by a full `-r`-equivalent refresh of all known media

**`[media_update]`**
- `auto_update_media` — `-s` always detects and re-scrapes a locally-owned medium whose set of version files changed (a rename, an added version, or one version removed while another survives); this setting additionally opts into detecting an unchanged filename whose content was replaced in place (via a newer mtime than what's stored), which is a heuristic rather than a guarantee

**`[cropping]`** — tuning for the black-bar/aspect-ratio auto-detection
- `burst_frame_count`, `runtime_percentages` — how the video is sampled
- `cluster_tolerance`, `symmetry_tolerance`, `minimum_cluster_size`, `windowboxing_tolerance`, `minimum_deviation` — thresholds controlling when a detected result is trusted versus left for manual review via a `cropping.txt` override
- `cropping_cache_enabled`, `cropping_cache_path` — a JSON cache (outside the main database) of auto-detected results keyed on imdb_id/filename/mtime/these detection parameters, so an unchanged file's expensive ffmpeg analysis isn't repeated just because a sibling version of the same title changed

**`[output]`**
- `verbosity` — 0 (warnings/status only), 1 (+ everything else), or 2 (+ individual "new person added" lines)

**`[server]`**
- `host` / `port` — for the Flask web server
- `title` — optional: the browser tab's title (default `Movie Database`)
- `curtain_animation` — whether a theater-curtain-opening animation plays on page load (real loads only, never on an in-place filter/search/sort update)
- `curtain_style` — `classic` (red velvet, gold scalloped valance) or `reserved` (warm greige, echoing the page's own light-gray palette)
- `auth_file` — optional: a one-line `username:password-hash` file; when set, the whole web UI sits behind a login form (see "Hosting the web UI with Docker")
- `log_path` / `log_timezone` — optional: the site log (see "Hosting the web UI with Docker") and the time zone of its times (default: the machine's own; on Windows a zone name needs the `tzdata` package). Nothing is logged without `log_path`

**`[web_providers]`**
- abbreviation-to-full-name mappings for streaming/purchase sources you track

## Usage

```bash
python main.py --createdb # create a new, empty database at the configured db_path (run once, before first sync)
python main.py --sync     # sync local media folder into the database
python main.py --update   # refresh IMDb offline datasets
python main.py --refresh  # refresh ratings, basic title data, each owned series' episode list, and known people
python main.py --stats    # show statistics about the collection
python main.py --backup   # immediately create a DB backup, regardless of how recent the last one is
python main.py --help     # list all options

python main.py --sync --max-count 5  # override config.ini's [scraping] max_count for this run only
python main.py --sync --deploy       # after the sync succeeded, also send the new covers and the database to the hosted web UI
```

`--deploy` (`-d`) can go with any of the options above and runs `python deploy/deploy.py content -y` once they have all finished without an error (see "Hosting the web UI with Docker"; it never prunes covers). If the deploy fails, the sync itself stays done and the run ends with a warning and the deploy's exit code.

To browse the collection in a browser:

```bash
python -m web.server
```

## Hosting the web UI with Docker

Only the web UI (`web/server.py`) is meant to be hosted; scanning, scraping, MediaInfo and ffmpeg stay on the machine that owns the media library. The `Dockerfile` builds an image holding the code only (served by gunicorn, which takes host and port from the `[server]` section of `deploy/config.docker.ini`, the image's `config.ini` -- only a dozen lines, since the web UI reads just the data paths and `[server]`, see `serverconfig.py`); the database, covers and `hidden_interests.txt` live in a `data/` directory next to `compose.yaml` that is mounted read-only at `/data`, so updating them never needs a rebuild. `compose.yaml` publishes the app on the host port set as `HOST_PORT` in a `.env` file next to it (required, there is no default -- see `.env.example`) for a reverse proxy to forward to (it does the HTTPS), and is written for rootless Docker. If you ever change the `[server]` port in `deploy/config.docker.ini`, change the container side of the port mapping in `compose.yaml` to match.

**Login.** The whole site (pages, API and covers) is behind a login form (`/login`, which password managers can fill in and save) whenever `config.ini`'s `[server]` `auth_file` names a credentials file -- the image's config always sets it. A successful login sets a signed cookie (`HttpOnly`, `SameSite=Lax`, `Secure` behind HTTPS) that keeps the browser logged in for 30 days, and a "Log out" button at the bottom of the sidebar ends it. Each user's cookie is signed with a key derived from that user's own password hash, so nothing else is stored or configured, and changing a password or removing a user ends exactly that user's logins (restarting the server doesn't). Failed logins are throttled per client address (5 in 10 minutes). For that and for the cookie's `Secure` flag the server relies on the reverse proxy's `X-Forwarded-For` and `X-Forwarded-Proto` headers, which most proxies send by default (nginx needs `proxy_set_header X-Forwarded-For $remote_addr;` and `proxy_set_header X-Forwarded-Proto $scheme;`). Without them every client looks like the proxy, so a few failed logins block everybody for a while. The server refuses to start if the credentials file is missing or malformed, so it can't be exposed unprotected by accident. Your local `config.ini` has no such key, so `python -m web.server` needs no login. The file has one `username:password-hash` line per user (blank lines and `#` comments are ignored), so several people can have their own login. Don't write it by hand or with a shell redirect (`> auth.txt` produces a UTF-16 file in Windows PowerShell): the tool below asks for the password, stores only its hash, and adds a user or changes the password of an existing one while leaving the other lines alone:

```bash
python -m web.authfile add yourname        # asks for the password; also adds a further user, or sets a new password
python -m web.authfile remove yourname     # refuses to remove the last user
python -m web.authfile list
```

These change only the file on your machine. Once the web UI is hosted, add and remove users with `deploy.py` instead, which puts the file on the server too:

```bash
python deploy/deploy.py user add yourname      # a further user, or a new password
python deploy/deploy.py user remove yourname
```

**Site log.** With `[server]` `log_path` set (the image's config does), the web UI appends one line per event to that file: logins, logouts and failed logins (a name that is no account is written as `?`, since it may be a mistyped password, and attempts the throttle refuses aren't logged), every load of the page (reloads included), the filter and sort settings used (only what differs from the defaults, once they have stayed unchanged for 3 seconds or a title is opened) and the titles opened, each with the logged-in user (`-` without a login) and the client address. On the server it lies in a Docker volume of its own, so it survives updates; it is never rotated or trimmed. If others have a login, tell them it is kept.

**First deployment** (on the server, then from the machine that owns the library; `user@server` is your login):

```bash
git clone https://github.com/karussellbremser/media-control.git && cd media-control && mkdir data   # on the server
cp .env.example .env                                                                                  # on the server, then set HOST_PORT in it

scp auth.txt user@server:media-control/auth.txt
scp data/myMovieDB.db data/hidden_interests.txt user@server:media-control/data/
scp -r data/covers data/covers_small user@server:media-control/data/

docker compose up -d --build                                                                         # on the server
```

Files must stay world-readable (the default for `scp`), since rootless Docker maps the container's user to a different host user than yours.

**Updating: `deploy.py`.** After the first deployment, updates are done from the machine that owns the library with `deploy/deploy.py`, which needs a `deploy/deploy.ini` (copy `deploy/deploy.example.ini`: server, user, project directory; not tracked by git) and the `paramiko` library (`pip install paramiko`). The whole run -- every command and transfer -- goes through **one** ssh connection, so a server that limits new logins sees a single one. It logs in with your ssh key and only trusts hosts already in your `~/.ssh/known_hosts`, so connect to the server once with the `ssh` command first.

```bash
python deploy/deploy.py status                 # what runs on the server vs. what you have locally
python deploy/deploy.py content                # new/changed covers and the current database
python deploy/deploy.py code                   # the server code, as pushed to GitHub
python deploy/deploy.py full                   # both, switched over together (code that needs a changed database format, e.g. a new column)
python deploy/deploy.py rollback [--db]        # back to the previous version (and, with --db, the previous database)
python deploy/deploy.py log                    # the last 50 lines of the site log (-n 500, --all, or --save to data/server-site.log)
python deploy/deploy.py user add|remove NAME   # a user of the login, in your auth.txt and on the server
```

Every command takes `--dry-run` (prints what it would change on the server, changes nothing) and `-y` (no confirmation prompt); `content` and `full` take `--prune` (also delete covers that exist on the server only, which are otherwise just reported) and `--skip-covers`, `content` also `--skip-db`. What it does and checks:

- The database is never copied live: a consistent snapshot is taken with SQLite's backup function, checked with `integrity_check`, and that snapshot is uploaded -- as `myMovieDB.db.new`, verified by SHA-256, then renamed over the live file (atomic). The previous database stays as `myMovieDB.db.prev`.
- Before anything reaches the server, the server code of your working tree is run against that snapshot (pages, search with filters and every sort order, detail views), so code and database that don't fit together are caught on your machine.
- `code` and `full` deploy what is on GitHub (the server pulls it): uncommitted changes to tracked files, or commits that aren't pushed, are refused (`--skip-git-check` overrides that).
- Covers: the server's own file list is compared with yours; only new or changed files are sent, in one tar stream (made on the fly, no tar program needed).
- `full` builds the new image while the old container keeps serving, and only then switches database and container over, so the downtime is just the restart (a few seconds). `code` does the same without the database.
- After a restart or a database swap, the result is verified from inside the container: it answers on its port, its own user can read the database (the row count must match what was uploaded) and the covers. If not, the previous code and database are restored automatically.
- The port the app answers on is asked of docker compose, so `.env` on the server stays the only place `HOST_PORT` is set. A `code` or `full` deploy to a server whose `.env` doesn't have it yet (from before `compose.yaml` required it) shows that in its plan and writes the port the running container publishes.
- Permissions on `data/` are fixed after every upload (rootless Docker needs the files and folders world-readable), and `hidden_interests.txt` is uploaded and the container restarted when it changed. An `auth.txt` from before several users were supported (a single line) keeps working as it is.
- `auth.txt` only goes to the server with the `user` command, never with `content`, `code` or `full`. The command refuses if uploading your file would drop or change a user other than the one named, restarts the app (the file is only read at start), puts the old file back if the app doesn't come up with the new one, and changes your own file only after that.

`deploy/config.docker.ini` is the image's own config and is separate from your local `config.ini`; it only has to carry what `serverconfig.py` reads, so options for scanning, scraping and the like never need adding there.

## Third-party files

The flags in `web/static/flags/` are from [flag-icons](https://github.com/lipis/flag-icons) 7.2.3 (MIT license, see `LICENSE.flag-icons.txt` there), except `su.svg` (the Soviet Union, from Wikimedia Commons, public domain) and `an.svg` (the Netherlands Antilles of 1959-1986), `silent.svg` and `multiple.svg`, which were drawn for this project.
