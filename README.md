# export-youtube-subscriptions

Export the channels you're subscribed to on YouTube into two Markdown files:

- `musicians.md`: music-artist channels
- `youtubers.md`: every other channel

Each channel gets one line: its URL, then a comment with the channel name.

```
https://www.youtube.com/channel/UCxxxxxxxxxxxxxxxxxxxxxx # Channel Name
```

You can run it again at any time. New subscriptions are added to the end of the right file. Channels you no longer follow, or that were deleted, get a marker. Nothing else in the files changes.

## Google Cloud setup (one time)

1. Open <https://console.cloud.google.com/> and create a project, or pick an existing one.
2. Go to **APIs & Services → Library**, find **YouTube Data API v3**, and click **Enable**.
3. Go to **APIs & Services → OAuth consent screen** (called "Google Auth Platform" in newer consoles):
   - User type: **External**. Fill in the app name and your email.
   - Scope: `https://www.googleapis.com/auth/youtube.readonly`.
   - While the app is in **Testing**, add your own Google account under **Test users**.
     Testing-mode refresh tokens expire after about 7 days. When that happens the tool runs the browser sign-in again, or, with `--non-interactive`, exits 3 (see [Scheduled runs](#scheduled-runs---non-interactive)). Publish the app to stop this.
4. Go to **APIs & Services → Credentials → Create credentials → OAuth client ID**:
   - Application type: **Desktop app**.
   - Download the JSON. Leave it in the directory you run the tool from, or next to the executable (the repo checkout); the name Google gives it (`client_secret_<id>.apps.googleusercontent.com.json`) is fine. Or set `EYS_CLIENT_SECRETS` / pass `--client-secrets PATH`.

**How the client file is found.** An explicit path wins: `--client-secrets`, then `$EYS_CLIENT_SECRETS`, then `EYS_CLIENT_SECRETS` in the env file. An explicit path that does not exist is an error (exit 2); the tool never falls back to searching. Without one, the tool looks for a file whose name matches `*client_secret*.json`, first in the current directory, then in the directory of the executable (symlinks resolved). The first directory with a match wins. If that directory holds several matches, the run exits 2 and lists them; set `EYS_CLIENT_SECRETS` or pass `--client-secrets` to choose one. The tool never guesses. With no match in either directory, the error names both. The search is previewed on every run for the summary line, but a missing or ambiguous client file only causes an error when a sign-in actually needs it, so a run with a valid cached token works without it. Every run prints which file it used and where it came from (`found in <dir>`), or the file a sign-in would use.

Keep the client file and the token private. `.gitignore` already excludes `*client_secret*.json` and `token.json`.

## Usage

You need Python 3.9 or newer, and either [uv](#run-with-uv) or a [virtualenv](#run-without-uv).

```sh
# With uv: the executable declares its dependencies inline (PEP 723).
./export-youtube-subscriptions --output-dir ~/notes/youtube

# Without uv: a virtualenv in the checkout.
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python export-youtube-subscriptions --output-dir ~/notes/youtube
```

### Run with uv

The executable starts with the shebang `#!/usr/bin/env -S uv run --script` and a PEP 723 block that lists its dependencies (`google-api-python-client`, `google-auth-oauthlib`). So `./export-youtube-subscriptions` asks uv to run it: on the first run uv resolves those libraries into an environment in its own cache (`uv cache dir`) and reuses it on later runs. Nothing is installed into your system Python, the checkout or your user site-packages. To remove that environment, run `uv cache clean`; the next run builds it again. `uv cache clean` clears all of uv's cache, not only this tool's, so other uv projects and scripts download their packages again too.

uv is optional. It is needed only for the direct `./export-youtube-subscriptions` form and for the ruff step of `make ci` (ruff runs through `uvx`, and is skipped when `uvx` is not installed). Everything else works with plain Python (see [Run without uv](#run-without-uv)).

Install uv with one of these (see the [uv installation docs](https://docs.astral.sh/uv/getting-started/installation/) for others):

```sh
# macOS or Linux: the official installer (puts uv in ~/.local/bin)
curl -LsSf https://astral.sh/uv/install.sh | sh

# macOS: Homebrew (puts uv in /opt/homebrew/bin, or /usr/local/bin on Intel)
brew install uv

# any OS with pipx
pipx install uv
```

The installer adds `~/.local/bin` to your shell's `PATH` for new shells only, so open a new terminal first (with pipx, run `pipx ensurepath` once if `~/.local/bin` is not on your `PATH`). Check it: `uv --version` prints the version, and `command -v uv` prints the absolute path you need for [scheduled runs](#scheduling-on-the-host-cron-or-launchd).

### Run without uv

A virtualenv in the checkout (`.venv/` is gitignored). It needs `python3` and its `venv` module. On Debian and Ubuntu that module is a separate package, and `python3 -m venv` fails (exit 1, "ensurepip is not available") until you run `sudo apt install python3-venv`. After installing it, run the same commands again:

```sh
cd ~/repos/export-youtube-subscriptions
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python export-youtube-subscriptions --help
```

Always start the tool as `.venv/bin/python export-youtube-subscriptions`. `./export-youtube-subscriptions` still goes through the uv shebang and fails with `env: uv: No such file or directory` when uv is not installed. `requirements.txt` lists the same libraries as the inline block. To update them later: `.venv/bin/pip install -U -r requirements.txt`.

To run it in a container on a built-in schedule instead, see [Docker](#docker).

On the first run, a browser opens for Google sign-in. The token is cached at `~/.config/export-youtube-subscriptions/token.json` (or `$XDG_CONFIG_HOME/...`) with mode `600`. Use `--token PATH` to change the location.

`musicians.md` and `youtubers.md` are read before the fetch and sign-in, and written after. If you edit them by hand while an interactive sign-in is waiting, the run overwrites those edits. Finish the sign-in first, then edit.

| Option | Default | Meaning |
|---|---|---|
| `--output-dir DIR` | `$EYS_OUTPUT_DIR`, else `.` | Where `musicians.md`, `youtubers.md` and `overrides.txt` live. Created if missing |
| `--client-secrets PATH` | `$EYS_CLIENT_SECRETS`, else the one `*client_secret*.json` in the current directory, else next to the executable (see [Google Cloud setup](#google-cloud-setup-one-time)) | OAuth Desktop client JSON |
| `--token PATH` | `$EYS_TOKEN_PATH`, else `~/.config/export-youtube-subscriptions/token.json` | Cached OAuth token |
| `--env-file PATH` | see [Env file](#env-file) | Settings file to read |
| `--no-browser` | off | Print the auth URL instead of opening a browser |
| `--auth-port PORT` | `0` | Local port that receives Google's sign-in redirect. `0` picks a random free port. Set it on a headless host (see [Headless sign-in](#headless-sign-in)) |
| `--auth-bind ADDR` | `$EYS_AUTH_BIND`, else `localhost` | IPv4 address or hostname the sign-in server listens on. The redirect URL stays `http://localhost:<port>/`. The Docker `auth` mode sets `0.0.0.0` (see [First sign-in](#first-sign-in-auth)). On a host, keep `localhost`: `0.0.0.0` opens the port to your network while the sign-in waits. IPv6 addresses are refused (exit 2): the library's sign-in server is IPv4 only |
| `--non-interactive` | `$EYS_NON_INTERACTIVE`, else off | Never start a browser sign-in. If the cached token is missing or can't be refreshed, exit 3 with the command to run by hand (see [Scheduled runs](#scheduled-runs---non-interactive)) |
| `--dry-run` | off | Compute and print the summary without writing anything |
| `--allow-empty` | off | Accept an empty subscription list (see Safety). Implies `--allow-drop` |
| `--allow-drop` | off | Let one run newly mark more than max(5, 20%) of the listed channels missing (see the drop guard under Exit codes) |
| `--apply-overrides` | off | Move channels that are already listed in the wrong file to the file `overrides.txt` names for them (see [Overrides](#overrides)). Without it, the run only warns |
| `-v, --verbose` | off | List the channel IDs added, missing, restored, renamed or moved |
| `--from-json PATH` | none | Read subscriptions from a JSON fixture instead of the API (for testing) |
| `--date YYYY-MM-DD` | today | Date to use in new markers (for testing) |

### Headless sign-in

After sign-in, Google redirects the browser to `http://localhost:<port>/`, where the tool is waiting. `--no-browser` only prints the URL instead of opening it; the tool still waits on that port on the machine where it runs. On a headless host the browser is on another machine, so fix the port and forward it over SSH:

```sh
# on your laptop: open an SSH session that forwards the port
ssh -L 8765:localhost:8765 <host>

# in that session, on the host
./export-youtube-subscriptions --no-browser --auth-port 8765
```

Open the printed URL in the laptop's browser and sign in. The redirect to `localhost:8765` goes through the tunnel to the tool. Keep the SSH session open until the run prints its summary. This is needed only when there is no usable cached token. Later runs (including from cron) refresh the token without a browser; give those runs `--non-interactive` so they never wait for one (next section).

If the port is already in use on the host, the run exits with code 1 and an error ending in `Address already in use`. Pick another port and use it on both sides of the tunnel: in `ssh -L` and in `--auth-port`.

### Scheduled runs: `--non-interactive`

Use `--non-interactive` (or `EYS_NON_INTERACTIVE=1` in the env file) for every run nobody is watching: cron, launchd, a container. Without it, a run that has no usable token starts the browser sign-in and waits for Google's redirect forever, so a cron job hangs and the next run piles up behind it.

With it, a valid cached token is used and an expired one is refreshed, exactly as before. Only when a sign-in would be needed (no token file, an unusable one, a refresh Google rejects, or a token with no refresh token) the run stops at once instead: exit code `3`, one `error:` line, nothing written (no output files, no token, no output dir). A missing or ambiguous client file doesn't change this; it is never opened, and the search only decides which file the printed command names. A network error during the refresh is still exit 1, because the token may be fine on the next run.

While the OAuth app is in **Testing**, Google expires its refresh tokens after about 7 days, so a scheduled run fails like this about once a week. Publish the app (OAuth consent screen → **Publish app**) to stop it. A failed scheduled run looks like this in the cron log:

```
error: token refresh failed (('invalid_grant: Token has been expired or revoked.', {'error': 'invalid_grant', 'error_description': 'Token has been expired or revoked.'})); the token needs a fresh interactive sign-in and --non-interactive is set (from EYS_NON_INTERACTIVE in /Users/jay/.config/export-youtube-subscriptions/export-youtube-subscriptions.env); run once by hand: EYS_NON_INTERACTIVE=0 /Users/jay/repos/export-youtube-subscriptions/export-youtube-subscriptions --env-file /Users/jay/.config/export-youtube-subscriptions/export-youtube-subscriptions.env --output-dir /Users/jay/notes/pages --client-secrets /Users/jay/repos/export-youtube-subscriptions/client_secret_123-abc.apps.googleusercontent.com.json --token /Users/jay/.config/export-youtube-subscriptions/token.json
```

Run the command at the end of the line once in a terminal (add `--no-browser --auth-port PORT` on a headless host, see [Headless sign-in](#headless-sign-in)). It signs in, caches the token where the scheduled run looks for it, and does a normal run into the same output dir. `EYS_NON_INTERACTIVE=0` in front overrides a `1` in the env file. The command pins the env file the run read (`--env-file`), and then, as absolute paths, every setting the scheduled run took from its own flags, environment or working directory: the output dir (`--output-dir`), the client file (`--client-secrets`) and the token (`--token`). A setting that came from the env file is not pinned: the pinned env file supplies it again, exactly as written (a `'single-quoted'` `$HOME` stays literal), and an empty `KEY=` in front of the command (for example `EYS_TOKEN_PATH=`) unsets any value your terminal has for it, so the env file wins as it did for the scheduled run. So the command does the same run from any shell and any directory.

The client file is pinned also when the run found it by searching. When the search found none, or several in one directory, the command names the placeholder `--client-secrets /path/to/client_secret.json` and the same `error:` line says why (`OAuth client secrets not found: …` or `several OAuth client secrets files in …`). Replace the placeholder with your client file before you run it. If you don't, the rerun stops with exit 2 (`OAuth client secrets not found at '/path/to/client_secret.json'`): it never searches the directory you run it from, which may hold a client file for a different OAuth app.

The command starts the tool the way the scheduled run was started. Under uv (`./export-youtube-subscriptions`, the uv shebang) it is the executable alone, but only while uv is still installed: `$UV` names an executable file, or uv is on `PATH`. Otherwise (`python3 export-youtube-subscriptions`, a venv's Python, or a `$UV` inherited from a parent `uv run` or left over after uv was removed) it names the running interpreter first, because the uv shebang fails on a host without uv. Alert on exit code 3 to know when this is needed.

Every run prints which env file was loaded, the resolved output directory and where it came from, the OAuth client file, then a summary for each file, for example:

```
env file: /Users/jay/.config/export-youtube-subscriptions/export-youtube-subscriptions.env
output dir: /Users/jay/notes/pages (from EYS_OUTPUT_DIR in /Users/jay/.config/export-youtube-subscriptions/export-youtube-subscriptions.env)
client secrets: /Users/jay/repos/export-youtube-subscriptions/client_secret_123-abc.apps.googleusercontent.com.json (found in /Users/jay/repos/export-youtube-subscriptions)
fetched 7 subscriptions
musicians.md: 5 channels, +2 added, 0 newly missing, 0 still missing, 0 restored, 0 renamed
youtubers.md: 3 channels, +0 added, 1 newly missing, 0 still missing, 0 restored, 0 renamed
```

Exit codes:

- `0`: success.
- `1`: API, auth or network error (including a token refresh that fails on the network). No files are touched.
- `2`: the run refused or failed. Every case:
  - a bad option, or a `--date` that isn't a real date as `YYYY-MM-DD`;
  - an `EYS_NON_INTERACTIVE` value (environment or env file) that isn't one of `1`, `true`, `yes`, `on`, `0`, `false`, `no`, `off`;
  - an `--auth-bind` or `EYS_AUTH_BIND` value that isn't an IPv4 address or a hostname (an IPv6 address, a URL, spaces). A hostname that doesn't resolve fails only when a sign-in starts, with exit 1;
  - an env file that is malformed or can't be read (permissions, not UTF-8), whether named or found automatically; or one named with `--env-file` or `$EYS_ENV_FILE` that doesn't exist;
  - an output dir that exists but isn't a directory, or can't be created;
  - an `overrides.txt` that is malformed or can't be read;
  - an existing `musicians.md` or `youtubers.md` can't be read (permissions, a directory, not UTF-8). This is checked before the fetch, so it costs no API quota and opens no sign-in;
  - a `--from-json` fixture that is missing, isn't JSON or has the wrong shape;
  - the Google client libraries are not installed (the message says how to install them);
  - missing or invalid OAuth client secrets (no file, several `*client_secret*.json` files in the directory searched, or not a Desktop-app client JSON) when a sign-in is needed (with `--non-interactive` that run exits 3 instead);
  - a safety guard tripped: the empty-list guard (see [Safety](#safety)) or the drop guard (below);
  - a file can't be written, including an existing file that became unreadable or not UTF-8 during the sign-in (each file is read again just before the write).

  In every case except the last, no files are touched. A write has two phases. First every changed file is written to a temp file next to it; if that fails (disk full, permissions), the temp files are removed and no file is replaced. Then the temp files are renamed over the real files, one at a time. Each rename is atomic, the set is not, so a failure between them leaves the run **half applied**: some files replaced, others not. Either way the error names the file that failed; fix the cause and rerun. With `--apply-overrides` the renames are ordered so that every moved line is in at least one file at every point; after a failed rename a moved line can be in both. When lines move both ways there are three renames: the first file is put in place twice, the first time still holding the lines it gives away, so a failure on the last rename leaves both files replaced and those lines in both. On any write failure during a move, the error also prints each moved line in full. Rerun with `--apply-overrides` to finish the move: it drops a moved copy that is byte-identical to the line already in place (see [Overrides](#overrides) for the one case where both copies stay).

- `3`: `--non-interactive` is set and the token needs a fresh interactive sign-in (see [Scheduled runs](#scheduled-runs---non-interactive)). No files are touched.

**Drop guard.** A partial API result would mark every channel it left out as missing. So a run refuses, before it writes anything, when it would newly mark more than max(5, 20%) of the listed channels missing. It prints the count and the threshold and exits with code 2:

```
error: 7 of 30 listed channel(s) would be newly marked missing, more than the drop threshold of 6 (the larger of 5 and 20%); the API result may be partial; refusing to write (pass --allow-drop if this is real)
```

- The 20% is taken of the channels that are listed in either file and not already marked missing. Channels that already have a marker count on neither side.
- The floor of 5 means a short list never blocks ordinary pruning, and a first run (nothing listed yet) can't trip the guard.
- `--allow-drop` skips the guard for that run. `--allow-empty` implies it.
- `--dry-run` doesn't refuse. It prints the usual summary (add `-v` for the channel IDs) plus a `warning:` line saying a real run would refuse, and exits 0.
- The threshold is the `DROP_THRESHOLD` constant in `export_youtube_subscriptions.py`.

The `--from-json` fixture is a JSON list of `{"id", "title", "topicIds"?, "topicCategories"?}`.

### Scheduling on the host: cron or launchd

This is for running the tool on a Linux or macOS host directly, outside a container.

1. **Sign in once by hand**, as the user the job will run as, with the same token path (the default is fine). On a headless host use [Headless sign-in](#headless-sign-in).

   ```sh
   cd ~/repos/export-youtube-subscriptions
   ./export-youtube-subscriptions --output-dir ~/notes/pages   # or .venv/bin/python export-youtube-subscriptions ...
   ```

2. **Schedule it with `--non-interactive`**, so a run that would need a sign-in exits 3 instead of waiting for a browser (see [Scheduled runs](#scheduled-runs---non-interactive)).

cron and launchd start jobs with a minimal environment. cron's `PATH` is `/usr/bin:/bin`, which holds neither uv (`~/.local/bin`, `/opt/homebrew/bin`) nor your virtualenv, and launchd expands neither `~` nor `$HOME`. So every path in the job is absolute, and uv is called by its full path (`command -v uv` prints it). `<uv> run --script <executable>` is exactly what the shebang does. The examples use the user `you`, the checkout `~/repos/export-youtube-subscriptions` and the output dir `~/notes/pages`; replace them with yours.

#### Linux: cron

One line, daily at 07:17. It `cd`s into the checkout (a stable directory, where the client file is found), takes a lock with `flock -n` so a run never starts while the previous one is still going, and appends everything it prints, then its exit code, to a log file:

```
17 7 * * * cd /home/you/repos/export-youtube-subscriptions && /usr/bin/flock -n /tmp/export-youtube-subscriptions.lock /home/you/.local/bin/uv run --script /home/you/repos/export-youtube-subscriptions/export-youtube-subscriptions --non-interactive --output-dir /home/you/notes/pages >> /home/you/.local/state/export-youtube-subscriptions.log 2>&1; echo "exit $? $(date)" >> /home/you/.local/state/export-youtube-subscriptions.log
```

Without uv, replace `/home/you/.local/bin/uv run --script` with the virtualenv's Python: `... /usr/bin/flock -n /tmp/export-youtube-subscriptions.lock /home/you/repos/export-youtube-subscriptions/.venv/bin/python /home/you/repos/export-youtube-subscriptions/export-youtube-subscriptions --non-interactive ...`. Keep the line free of `%`: cron turns an unescaped `%` into a newline.

Install it with `crontab -e` (paste the line), or save the line to a file and append it to your current crontab:

```sh
mkdir -p ~/.local/state
(crontab -l 2>/dev/null; cat export-youtube-subscriptions.cron) | crontab -
crontab -l   # the line is there
```

Check that it ran: to test, set the minute and hour to two minutes from now first, then read the log. A good run ends with the per-file summary lines and `exit 0`:

```sh
tail -n 20 ~/.local/state/export-youtube-subscriptions.log
grep -i cron /var/log/syslog | tail   # or: journalctl -u cron --since today (the unit is crond on Fedora/RHEL)
```

A bare `exit 1` with no other output that day means `flock` skipped the run because the previous one still held the lock.

#### macOS: launchd (recommended)

On a Mac use a LaunchAgent instead of cron. A LaunchAgent runs only while you are logged in, so on a Mac where nobody is logged in it never runs. There, a LaunchDaemon (a plist in `/Library/LaunchDaemons` with a `UserName` key, loaded with `sudo`) is the option; it is not covered here. macOS has no `flock`, but launchd never starts a job while its previous run is still going, and it runs a job missed while the Mac was asleep when it wakes (cron skips it). cron also works, but it needs Full Disk Access (System Settings → Privacy & Security → Full Disk Access, add `/usr/sbin/cron`) when the output dir, checkout or token is in a protected folder such as `~/Documents`, `~/Desktop`, `~/Downloads` or iCloud Drive.

Save this as `~/Library/LaunchAgents/local.export-youtube-subscriptions.plist`. Without uv, replace the first three `ProgramArguments` strings with `/Users/you/repos/export-youtube-subscriptions/.venv/bin/python`.

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>local.export-youtube-subscriptions</string>
  <key>ProgramArguments</key>
  <array>
    <string>/opt/homebrew/bin/uv</string>
    <string>run</string>
    <string>--script</string>
    <string>/Users/you/repos/export-youtube-subscriptions/export-youtube-subscriptions</string>
    <string>--non-interactive</string>
    <string>--output-dir</string>
    <string>/Users/you/notes/pages</string>
  </array>
  <key>WorkingDirectory</key>
  <string>/Users/you/repos/export-youtube-subscriptions</string>
  <key>StartCalendarInterval</key>
  <dict>
    <key>Hour</key>
    <integer>7</integer>
    <key>Minute</key>
    <integer>17</integer>
  </dict>
  <key>StandardOutPath</key>
  <string>/Users/you/Library/Logs/export-youtube-subscriptions.log</string>
  <key>StandardErrorPath</key>
  <string>/Users/you/Library/Logs/export-youtube-subscriptions.log</string>
</dict>
</plist>
```

Load it, run it once now, and check the result:

```sh
plutil -lint ~/Library/LaunchAgents/local.export-youtube-subscriptions.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.export-youtube-subscriptions.plist
launchctl kickstart gui/$(id -u)/local.export-youtube-subscriptions
launchctl print gui/$(id -u)/local.export-youtube-subscriptions | grep 'last exit code'
tail -n 20 ~/Library/Logs/export-youtube-subscriptions.log
```

After editing the plist, unload it with `launchctl bootout gui/$(id -u)/local.export-youtube-subscriptions` and run `bootstrap` again. The same `bootout` removes the job.

#### When a scheduled run fails

Apart from a failed write (exit `2`), a failed run writes nothing, so the files stay as the last good run left them. A failed write can leave the run half applied: some files replaced, others not, and with `--apply-overrides` a moved line in both files. See the write-failure paragraph under `2` in the [Exit codes](#scheduled-runs---non-interactive) list for how to recover. Read the exit code (`exit N` in the cron log, `last exit code` in `launchctl print`) and the `error:` line in the log:

- `3`: the token needs a fresh sign-in. With the OAuth app in **Testing** this happens about every 7 days, when Google expires the refresh token; it also happens when the token file is missing or was revoked. The `error:` line ends with `run once by hand:` and a full command. Run that command once in a terminal (on a headless host add `--no-browser --auth-port PORT`, see [Headless sign-in](#headless-sign-in)); the next scheduled run works again. Publishing the app stops the weekly expiry. See [Scheduled runs](#scheduled-runs---non-interactive) for an example log line.
- `1`: a network or API error. It is usually temporary, and the next run retries.
- `2`: a setting, file or safety guard refused the run, or a file could not be written. The `error:` line says which; fix it, then run the job's command once by hand to check.
- `69` with `flock: failed to execute ...: No such file or directory`, or `127` without `flock`: a path in the job is wrong, often uv's. Compare it with `command -v uv`.

## Docker

The image runs the tool on a built-in schedule. It is built locally and is not published to any registry.

- Base `python:3.12-slim`, with the libraries from `requirements.txt` (no uv). Only the YouTube API's discovery document is kept, which keeps the image at about 60 MB compressed.
- Scheduler: [supercronic](https://github.com/aptible/supercronic), pinned in the `Dockerfile` (`SUPERCRONIC_VERSION`) and checked against a SHA-256 for amd64 and arm64 before it is installed. It runs without root, logs each job's output to stdout (`docker logs`), and stops cleanly on `docker stop`. A `run` also stops at once on `docker stop`: the entrypoint passes SIGTERM (and Ctrl-C) on to the tool, and so does the `EYS_RUN_ON_START` run, after which the container exits instead of starting the schedule. supercronic waits for a running job to finish, so a hung scheduled run delays `docker stop` until Docker sends SIGKILL at its timeout (10 s by default, `docker stop -t` or compose `stop_grace_period` to change it).
- Runs as the non-root user `eys`, UID:GID `1000:1000` (see [File ownership](#file-ownership-uid-and-gid)).
- Two volumes: `/config` holds the client file, `token.json` and an optional env file; `/data` holds the output files. The image sets `EYS_OUTPUT_DIR=/data` and `EYS_TOKEN_PATH=/config/token.json`.
- Client file: the entrypoint runs the tool from `/config`, so the default search finds the one `*client_secret*.json` there (the second place searched, `/app`, has none). `EYS_CLIENT_SECRETS` is not set by the image. Set it, for example `EYS_CLIENT_SECRETS=/config/client_secret_123-abc.apps.googleusercontent.com.json`, only when `/config` holds several client files.
- Every scheduled run and every `run` uses `--non-interactive` with `EYS_NON_INTERACTIVE=1`: a token that needs a sign-in makes the run exit `3` at once, and the error shows in the logs. Only `auth` is interactive.

| Mode | What it does |
|---|---|
| `cron [ARGS...]` (default) | Writes a crontab from `EYS_CRON_SCHEDULE`, checks it, and runs supercronic in the foreground. Each scheduled run is `run ARGS...` |
| `run [ARGS...]` | One non-interactive run now. `ARGS` go to the tool, for example `run --dry-run -v`. `run --help` prints the tool's options |
| `auth [ARGS...]` | Interactive sign-in: `--no-browser --auth-port $EYS_AUTH_PORT --auth-bind $EYS_AUTH_BIND`. Writes `/config/token.json`, then does a normal run |
| `--help`, `-h` | Prints the modes, settings and examples (`docker run --rm export-youtube-subscriptions:local --help`) |

| Setting (container environment) | Default | Meaning |
|---|---|---|
| `EYS_CRON_SCHEDULE` | `0 6 * * *` | Schedule in `TZ`: exactly 5 fields (minute, hour, day of month, month, day of week), or `@daily` etc. See [Change the schedule and timezone](#change-the-schedule-and-timezone) |
| `TZ` | `UTC` | Timezone for the schedule and for the dates in markers. tzdata is in the image; `cron` mode refuses a name not in `/usr/share/zoneinfo` |
| `EYS_RUN_ON_START` | off | `1`/`true`/`yes`/`on`: run once at container start, then follow the schedule. A failed start run is logged and the schedule still starts |
| `EYS_AUTH_PORT` | `8765` | Port that receives Google's sign-in redirect in `auth` mode |
| `EYS_AUTH_BIND` | `0.0.0.0` | Address the sign-in server listens on in `auth` mode: every address in the container, so the published port reaches it. Set `localhost` with `--network host` (see [First sign-in](#first-sign-in-auth)) |

Set these in the container's environment (`environment:` in compose, `docker run -e`), not in the tool's env file, which warns about keys it doesn't know. `EYS_AUTH_BIND` is a key the tool knows, but in `auth` mode the entrypoint passes it as `--auth-bind`, so an `EYS_AUTH_BIND` in the env file in `/config` is not used there; set it with `-e`. An `export-youtube-subscriptions.env` in `/config` is read when present (the entrypoint sets `EYS_ENV_FILE` to it). The image's own `EYS_OUTPUT_DIR` and `EYS_TOKEN_PATH` are real environment variables, so they beat the values in that file (see [Env file](#env-file)).

### Build

```sh
cd ~/repos/export-youtube-subscriptions
make docker-build    # docker build -t export-youtube-subscriptions:local .
```

The `Dockerfile` downloads supercronic for the build's architecture (`TARGETARCH`, amd64 or arm64; any other fails the build). To build both at once: `docker buildx build --platform linux/amd64,linux/arm64 -t export-youtube-subscriptions:local .`. `make docker-smoke` builds a throwaway image and checks it end to end (about 80 s, no calls to Google; see [Development](#development)).

### First sign-in: `auth`

Keep the container's files outside the checkout, in a directory of your own. `config/` gets the OAuth client file from [Google Cloud setup](#google-cloud-setup-one-time):

```sh
mkdir -p ~/export-youtube-subscriptions-docker/config ~/export-youtube-subscriptions-docker/data
cp ~/Downloads/client_secret_*.json ~/export-youtube-subscriptions-docker/config/
cd ~/export-youtube-subscriptions-docker
docker run -it --rm -p 127.0.0.1:8765:8765 -v "$PWD/config:/config" -v "$PWD/data:/data" export-youtube-subscriptions:local auth
```

The container prints `Please visit this URL to authorize this application: https://accounts.google.com/...`. Open that URL in a browser on the same machine, choose your Google account and allow read-only access to YouTube. Google then redirects the browser to `http://localhost:8765/`, which goes through the published port into the container, and the page says "The authentication flow has completed". The container writes `config/token.json` (mode `600`), does a normal run into `data/`, prints the summary and exits.

- Publish the port with the same number on both sides, because the redirect URL names the port the tool listens on. `127.0.0.1:` keeps it off your network. If 8765 is taken, use another one in both places: `-e EYS_AUTH_PORT=8766 -p 127.0.0.1:8766:8766`.
- Docker on a headless host: on your laptop run `ssh -L 8765:localhost:8765 <host>`, run the same `docker run -it ...` command in that session, and open the URL in the laptop's browser (as in [Headless sign-in](#headless-sign-in)).
- Why `auth` binds `0.0.0.0`: a published port arrives on the container's own network address, not on its `127.0.0.1`, so a sign-in server on `localhost` would leave the browser with an empty reply. `auth` mode passes `--auth-bind 0.0.0.0` (from `EYS_AUTH_BIND`), and `-p 127.0.0.1:` keeps the port on the host's loopback. The redirect URL is still `http://localhost:8765/`. The server stops listening once the redirect arrives.
- With `--network host` there is no container network in between, so `0.0.0.0` is every address of the host, including your LAN, for as long as the sign-in waits. Keep the server on loopback there: `docker run -it --rm --network host -e EYS_AUTH_BIND=localhost ... auth` (or `auth --auth-bind localhost`; arguments after `auth` come last and win). `-p` is ignored with `--network host`.

### Run on a schedule: `docker compose up -d`

```sh
cd ~/export-youtube-subscriptions-docker
cp ~/repos/export-youtube-subscriptions/compose.example.yaml compose.yaml
# edit compose.yaml: schedule, TZ, and point ./data at your notes if you like
docker compose up -d
docker compose logs -f    # Ctrl-C stops following, not the container
```

The first log line shows the schedule in use, for example `entrypoint: schedule '0 6 * * *' (TZ=UTC): /app/docker/entrypoint.sh run`. `restart: unless-stopped` brings it back after a reboot. To run once now, next to the schedule: `docker compose run --rm export-youtube-subscriptions run --dry-run -v` (drop `--dry-run` for a real run).

### Change the schedule and timezone

Edit `EYS_CRON_SCHEDULE` and `TZ` in `compose.yaml`, then run `docker compose up -d` again. It recreates the container with the new values. For example, `EYS_CRON_SCHEDULE: "30 7 * * 1-5"` with `TZ: "Europe/Berlin"` runs at 07:30 Berlin time on weekdays. The schedule is checked at start, and so is `TZ`. Allowed forms:

- exactly 5 fields: minute, hour, day of month, month, day of week. Each field uses only digits, `*`, `,`, `/`, `-` and the names `JAN`…`DEC` and `SUN`…`SAT`, for example `0,30 */2 1-15 * MON-FRI`;
- one of `@yearly`, `@annually`, `@monthly`, `@weekly`, `@daily`, `@midnight`, `@hourly`;

Anything else stops the container with exit `2` and an `entrypoint: error:` line (`docker compose logs`): a seconds or year field (supercronic's 6- and 7-field forms aren't accepted), a trailing comment, `?`, `L`, `W` or `#`, `@reboot`, `@every` (the pinned supercronic doesn't support it; write `0 */6 * * *` instead of `@every 6h`), a value supercronic rejects, a schedule for a date that never comes such as `0 0 31 2 *` (31 February) or `0 0 31 4,6,9,11 *` (the 31st of a 30-day month), and a `TZ` that isn't a zone name in the image. supercronic's own check accepts a never-firing schedule and then spins at 100% CPU, writing tens of MB of log lines a second, so the entrypoint asks supercronic for the first run time (`supercronic -debug`, stopped at once) and refuses a schedule that has none. When it is accepted, the log shows `entrypoint: first scheduled run at ...`. The schedule and the job share one crontab line, so without this check a stray word such as `* * * * * #daily` would become part of the command, and the export would never run while every run still logged `job succeeded`. A run never starts while the previous one is still going; supercronic waits and logs a warning.

### Logs

`docker compose logs` (or `docker logs <container>`) shows everything. supercronic writes one line per event, with the job's output as `msg="..."` and `channel=stdout` or `channel=stderr`. A good run ends with `msg="job succeeded"`. A failed one ends with `level=error msg="error running command: exit status N"`, where `N` is the tool's [exit code](#scheduled-runs---non-interactive). Alert on `exit status 3`. `compose.example.yaml` caps the log on disk at 3 files of 10 MB (`logging:`); with plain `docker run`, add `--log-opt max-size=10m --log-opt max-file=3`.

```
time="2026-11-27T06:00:00Z" level=info msg="fetched 412 subscriptions" channel=stdout ...
time="2026-11-27T06:00:01Z" level=info msg="job succeeded" ...
```

### Token expiry and re-auth

While the OAuth app is in **Testing**, Google expires the refresh token after about 7 days (see [Scheduled runs](#scheduled-runs---non-interactive)). From then on every scheduled run fails like this:

```
time="..." level=info msg="error: token refresh failed (...); the token needs a fresh interactive sign-in and --non-interactive is set (from --non-interactive); run once by hand: EYS_NON_INTERACTIVE=0 /usr/local/bin/python /app/export-youtube-subscriptions --output-dir /data ... --token /config/token.json" channel=stderr ...
time="..." level=info msg="entrypoint: exit 3: sign in again with the auth mode, e.g. docker run -it --rm -p 127.0.0.1:8765:8765 -v <config dir>:/config -v <data dir>:/data <image> auth (README: Docker)" channel=stderr ...
time="..." level=error msg="error running command: exit status 3" ...
```

The tool's `run once by hand:` command is meant for a shell inside the container. From the host, run the [first sign-in](#first-sign-in-auth) command again in the same directory, with the same `--user` if you set one. The scheduled container can keep running; it reads the new `token.json` on its next run. Publishing the OAuth app stops the weekly expiry.

### File ownership (UID and GID)

The container runs as UID:GID `1000:1000`, so it creates `musicians.md`, `youtubers.md` and `token.json` with that owner and needs write access to `/data` and `/config`.

- Linux with bind mounts (`./data:/data`): if your user is UID 1000 (`id -u`), the files are yours. Otherwise run the container as yourself: `user: "1001:1001"` in `compose.yaml` (your `id -u` and `id -g`), and `--user "$(id -u):$(id -g)"` on the `auth` command. Both runs must use the same user, because `token.json` is mode `600`. Or give the directories to UID 1000: `sudo chown -R 1000:1000 data config`.
- Named volumes (`data:/data`): Docker creates them owned by 1000, so they work as is.
- Docker Desktop (macOS, Windows): files in bind mounts show up as your own user whatever the container's UID.

Check with `ls -ln data config`: the owner columns are numeric.

## Env file

Settings can live in `export-youtube-subscriptions.env`, so cron/launchd runs don't need flags. Start from the committed example; the real file is gitignored:

```sh
cp export-youtube-subscriptions.env.example export-youtube-subscriptions.env
# then edit: EYS_OUTPUT_DIR=~/notes/pages
./export-youtube-subscriptions
```

| Key | Default for | Built-in default |
|---|---|---|
| `EYS_OUTPUT_DIR` | `--output-dir` | current directory |
| `EYS_CLIENT_SECRETS` | `--client-secrets` | the one `*client_secret*.json` in the current directory, else next to the executable; several in one directory is an error |
| `EYS_TOKEN_PATH` | `--token` | `~/.config/export-youtube-subscriptions/token.json` |
| `EYS_NON_INTERACTIVE` | `--non-interactive` | off. On: `1`, `true`, `yes`, `on`; off: `0`, `false`, `no`, `off` (case-insensitive). Anything else is exit 2. The flag can only turn it on; `EYS_NON_INTERACTIVE=0` in the environment turns off a `1` in the env file |
| `EYS_AUTH_BIND` | `--auth-bind` | `localhost`. An IPv4 address or a hostname; anything else is exit 2. Used only when a sign-in starts |

**Which file is read.** The first one found, and only that one:

1. `--env-file PATH`
2. `$EYS_ENV_FILE`
3. `export-youtube-subscriptions.env` in the directory of the executable, with symlinks resolved (a `~/bin` symlink finds the file next to the real script)
4. `~/.config/export-youtube-subscriptions/export-youtube-subscriptions.env` (`$XDG_CONFIG_HOME` is honoured)

If no file is found, that's fine and the built-in defaults apply. A file named with `--env-file` or `$EYS_ENV_FILE` must exist, so a typo fails with exit code 2 instead of silently writing to the wrong place.

**Precedence for each setting:** CLI flag > real environment variable (`EYS_OUTPUT_DIR=... ./export-youtube-subscriptions`) > env file > built-in default. An empty value counts as unset at every level.

**Syntax.** A small, stdlib-parsed subset of dotenv:

- `KEY=VALUE`, one per line. Blank lines and lines starting with `#` are ignored. A leading `export ` is allowed, so the file can also be `source`d.
- In an unquoted value, ` #` (whitespace, then `#`) starts a comment. `a#b` keeps its `#`.
- `"double quotes"` expand `~` and `$HOME`. `'single quotes'` are literal. Unquoted values expand `~` and `$HOME` too.
- Only `~`, `$HOME` and `${HOME}` are expanded. Other `$VARS` are not, so the meaning of the file doesn't depend on whatever environment cron happens to provide.
- Relative paths are resolved against the env file's directory, not the current directory.
- If a key appears twice, the last one wins. Unknown keys produce a warning, which catches typos like `EYS_OUTPUT_DIRS`. A malformed line stops the run with `file:line` and exit code 2.

The output directory is created with `mkdir -p` after the subscriptions are fetched successfully. It is never created in `--dry-run` (the summary says it would be) or when the fetch fails. `-v` also prints the resolved client-secrets and token paths and where each came from.

## File format and re-run semantics

- A **channel line** is `https://www.youtube.com/channel/<ID> # <name>`, optionally followed by ` [missing since YYYY-MM-DD]`. The parser also accepts hand-edited variants and rewrites them in the standard form:
  - `http://`, no `www.`, or `m.`
  - a trailing `/`
  - a `- ` list bullet
  - a name with no `#` before it
- Every other line is kept exactly as written: headers, blank lines, notes. New files start with a `# Musicians` or `# YouTubers` header.
- A channel already in **either** file stays in that file, on the same line. Lines are never reordered and never moved between files, unless you ask for it with `--apply-overrides` (see [Overrides](#overrides)). To reclassify a channel, cut its line and paste it into the other file. The tool keeps it wherever you put it.
- New channels are added to the end of the file their category points to. They come in the order the API returns them, which is alphabetical.
- **Channels you still follow:** the name is updated from the API, so renames show up. If the line had a missing marker, the marker is removed.
- **Channels you no longer follow:** the stored name is kept and ` [missing since <first-seen-missing date>]` is added. Later runs keep the original date and never add a second marker.
- **Idempotent:** running twice with the same data gives byte-identical files. A file whose content didn't change is not rewritten, so its mtime is unchanged.
- Writes are atomic: the tool writes a temp file in the same directory, fsyncs it, then calls `os.replace`. File permissions are kept.
- If the same ID appears on more than one line (hand edits), every line is kept and updated, and a warning is printed.

## Classification

A **new** channel goes into `musicians.md` when any of these is true:

1. Its title ends with ` - Topic`. These are YouTube's auto-generated artist channels.
2. Its title contains `VEVO` (case-insensitive).
3. It has at least one **music** topic, and every other topic it has is a **weak** topic. Topics come from both `topicDetails.topicIds` (Freebase IDs) and `topicCategories` (Wikipedia URLs).
   - Music topics: Music `/m/04rlf` and its genre children (pop `/m/064t9`, rock `/m/06by7`, hip hop `/m/0glt670`, electronic `/m/02lkt`, jazz `/m/03_d0`, classical `/m/0ggq0m`, country `/m/01lyv`, R&B `/m/06j6l`, soul `/m/0gywn`, reggae `/m/06cqb`, independent `/m/05rwpb`, Christian `/m/02mscn`, music of Asia `/m/028sqc`, music of Latin America `/m/0g293`).
   - Weak topics: Entertainment `/m/02jjt` and Performing arts `/m/05qjc`. Musicians are often tagged with these too.
   - Any other topic is strong. Gaming, technology, film, humor, lifestyle and the rest mean the channel is about something else and only features music, so it goes in `youtubers.md`.

Everything else goes into `youtubers.md`, including channels with no topics at all.

Known weak spots: music reaction, music teaching and gear channels that are tagged only with Music would be classed as musicians. Use overrides for those.

### Overrides

Create `overrides.txt` in the output directory:

```
# CHANNEL_ID category  # optional comment
UCxxxxxxxxxxxxxxxxxxxxxx musician   # band without topic tags
UCyyyyyyyyyyyyyyyyyyyyyy youtuber   # music-theory teacher
```

An override wins over the heuristics when the tool **places a new** channel. It never moves a channel that is already in a file, because positions are fixed. If an override disagrees with where a channel currently is, the run prints a warning telling you to move the line by hand or pass `--apply-overrides`. A malformed line makes the run stop with exit code 2, so typos don't go unnoticed.

#### Moving existing lines: `--apply-overrides`

Pass `--apply-overrides` to have the tool do that move for you. It is opt-in and applies to that run only:

```sh
./export-youtube-subscriptions --apply-overrides --dry-run   # preview
./export-youtube-subscriptions --apply-overrides
```

- A channel whose override names the other file is taken out of the file it is in and appended to the **end** of the other one, after any channels added in the same run. If the target file doesn't exist yet, it is created with its header.
- The line moves as the run would have written it in place. A channel you no longer follow keeps its stored name and its `[missing since …]` marker with the original date. A channel you still follow gets its name refreshed, as on any run.
- Every other line in both files is left as it is. The gap the line leaves is closed; blank lines and notes around it stay.
- **Idempotent:** after the move the override and the file agree, so a second run with the flag changes nothing.
- With the flag, each summary line ends with `N moved in`: the number of channels moved **into** that file. A moved channel is counted in the file it moves to, in `channels` and in every other figure. `--dry-run` reports the same numbers and writes nothing. `-v` lists the IDs.

  ```
  musicians.md: 4 channels, +0 added, 0 newly missing, 0 still missing, 0 restored, 0 renamed, 0 moved in
  youtubers.md: 4 channels, +0 added, 0 newly missing, 1 still missing, 0 restored, 0 renamed, 1 moved in
  ```
- A move is not a drop. The drop guard and the empty-list guard count a moved channel once, exactly as if it had stayed where it was.
- If the same ID is on several lines (hand edits), every line that sits in the wrong file moves. The duplicate warning still prints.
- **One exception to "nothing is deleted":** if a moved line is byte-identical to a line the other file already has (as this run writes it), the moved copy is dropped instead of appended, and the run prints a warning saying so. A line that differs in any byte (another name, another `[missing since …]` date) is never deleted; both stay and the duplicate warning prints.
- **A failed write never loses a moved line.** Every changed file is fully written to a temp file first, and only then put in place, so a disk-full or permission error while writing changes no file. The renames come last and are ordered so that every moved line is in at least one file at every point, even after a crash between them. When lines move both ways, this takes three renames instead of two: the first file is put in place twice, the first time still holding the lines it gives away. On a write failure the run exits with code 2, names the file that failed and prints every moved line in full, with the file it left and the file it joins, so a channel you no longer follow can be restored by hand if needed. Fix the cause and rerun with `--apply-overrides`: it finishes the move and drops the identical copies, leaving one copy of each line. If the rerun is on a later day, a channel that became unsubscribed in the failed run gets a different `[missing since …]` date, so both copies stay and the duplicate warning tells you to delete one.

## Safety

If the API returns **zero** subscriptions while the files list channels, the run aborts with exit code 2 and doesn't mark anything missing. This protects against the wrong account, an expired token or an API glitch. If you really did unsubscribe from everything, pass `--allow-empty`. If the API or auth fails, the run aborts before any file is touched.

## Quota

The tool uses the YouTube Data API v3 with the `youtube.readonly` scope. It calls `subscriptions.list` (1 unit per page of 50) and `channels.list` with `part=snippet,topicDetails` (1 unit per batch of 50 IDs). 1,000 subscriptions cost about 40 units, well under the default free quota of 10,000 units per day.

## Development

```sh
make ci     # lint (py_compile, sh -n of the entrypoint, plus ruff via uvx when available), offline unit tests, CLI smoke test
make test   # python3 -m unittest discover -s tests -v
make docker-smoke   # local only, needs Docker: builds a throwaway image and checks it (see below)
```

The tests use only the standard library and never touch the network. The Google client libraries are imported only when the tool actually authenticates or fetches. The YouTube API resource is injected, and a fake one is used in the tests. CI (`.forgejo/workflows/ci.yml`, image `node:22-bookworm`, which ships Python 3.11) runs `make ci` and needs no extra installs. Ruff is skipped there.

`make docker-smoke` is not part of `make ci` (CI has no Docker). It builds a throwaway image from a copy of the files git tracks or would track, with fake secrets planted in that copy, so your real client file and token are never copied, and checks: nothing secret, no `.git` and no caches in the image; a non-root user; `--help`; `run --dry-run` and a real run from a `--from-json` fixture into an empty `/data` volume (files owned by 1000:1000); exit `3` without a token; bad schedules (also ones that would swallow the job, such as `* * * * * #x` and `* * * * * echo x`) never-firing schedules (`0 0 31 2 *`, `0 0 30 2 *`, `0 0 31 4,6,9,11 *`; each probe container is boxed in to 20 s with a 1 MB log cap and removed if it is still running), an unknown `TZ` and a `TZ` file that is not a zone (`leapseconds`) refused with exit `2`; `docker stop` ending a hung `run` with SIGTERM (exit `143`) at once, and ending the container during a hung `EYS_RUN_ON_START` run; and cron mode with `EYS_RUN_ON_START=1`, a `TZ` and a one-minute schedule. It never calls Google. Everything it creates is named `eys-smoke-<pid>-*` and removed when it ends, also on failure.

Layout:

- `export_youtube_subscriptions.py`: all the logic (parse, classify, merge, atomic write, fetch, CLI).
- `export-youtube-subscriptions`: the executable entry point, a uv script with inline dependencies.
- `export-youtube-subscriptions.env.example`: documented settings template (copy to `export-youtube-subscriptions.env`).
- `tests/test_export.py`: the tests.
- `Dockerfile`, `.dockerignore`, `docker/entrypoint.sh`, `compose.example.yaml`: the container image (see [Docker](#docker)).

## License

MIT. See [LICENSE](LICENSE).
