# Stellar Sorter

A video file sorting application with a dark intergalactic theme — a browser UI
plus a matching command line, both driving the same engine.

Point it at a directory, see every video file with its real size, length,
resolution and codec, sort and filter on any of those, then file everything into
folders by a rule you pick. Nothing moves until you review the plan and confirm.

![The control deck](docs/screenshot.png)

## Running it

No dependencies — standard library only, Python 3.10+.

```bash
python3 -m video_sorter serve ~/Videos          # opens http://127.0.0.1:8770
```

`ffmpeg` is optional but recommended: the sorter calls `ffprobe` for duration,
resolution, codec and bitrate. Without it everything still works, sorting by
name, size and date, and the probe-derived columns read `Unknown`.

```bash
brew install ffmpeg          # macOS
sudo apt install ffmpeg      # Debian/Ubuntu
```

## The command line

```bash
# Look before you leap
python3 -m video_sorter list ~/Videos --sort size --desc
python3 -m video_sorter list ~/Videos --resolution 4K --min-duration 20

# Sort — a dry run unless you pass --apply
python3 -m video_sorter sort ~/Videos --into ~/Videos/Sorted --by resolution
python3 -m video_sorter sort ~/Videos --into ~/Videos/Sorted --by year --apply

# Change your mind
python3 -m video_sorter undo --latest          # dry run
python3 -m video_sorter undo --latest --apply

# Set the web UI login (prompts; never echoes the password)
python3 -m video_sorter passwd
python3 -m video_sorter passwd --print-hash    # for a container's environment
```

### Grouping rules (`--by`)

| Rule | Folders you get |
|------|-----------------|
| `resolution` | `8K/` `4K/` `1440p/` `1080p/` `720p/` `480p/` `SD/` |
| `duration` | `Clips/` (<1m) `Shorts/` (<10m) `Episodes/` (<45m) `Features/` |
| `size` | `Tiny/` (<100MB) `Small/` (<1GB) `Medium/` (<5GB) `Large/` (<20GB) `Huge/` |
| `extension` | `MP4/` `MKV/` `MOV/` … |
| `year` | `2024/` `2025/` … |
| `month` | `2024/2024-03/` … |
| `codec` | `h264/` `hevc/` `av1/` … |
| `alpha` | `A/` `B/` … `#/` for names not starting with a letter |
| `folder` | keeps each file's current folder name |
| `flat` | no subfolders |

### Sort keys (`--sort`)

`name` (natural order, so *Ep 2* precedes *Ep 10*), `size`, `duration`,
`resolution`, `bitrate`, `codec`, `extension`, `modified`, `created`, `folder`,
`path`.

Files whose probe data is unknown sort to the end in **both** directions — a
file with no measured duration is not the shortest, it is unmeasured.

## What it will not do

The sorter moves files, so it is deliberately conservative:

- **Nothing is ever overwritten.** A name that already exists at the
  destination, or a second file heading for the same name, gets a ` (2)`
  suffix. On macOS and Windows that check is case-insensitive, matching how
  those filesystems actually behave. The final placement is atomic, so a file
  that appears at the destination mid-sort — from an SMB client, say — makes
  that one move fail rather than being replaced.
- **Dry run is the default.** Both `sort` and `undo` show you the plan and
  change nothing until `--apply`. The UI always shows the full plan first.
- **Every run is journalled** to `~/.local/share/video_sorter/journals/`,
  written as it goes, so even an interrupted run can be undone. If the journal
  cannot be written, the sort is refused before anything moves.
- **Undo never deletes files.** It reverses moves. Files placed by `--copy`
  are reported and left alone — removing them is your call. It removes only
  the folders that sort created, once they are empty again; an empty folder
  of your own is never touched.
- **One failure does not strand the rest.** An unwritable file is recorded and
  the run continues.

## Running it on a NAS

The app needs only the standard library, so it runs directly on most NAS
firmware. Docker is the least fiddly route and the one these files assume.
Everything you need to change lives in `.env`; the compose file itself never
needs editing.

```bash
cd video_sorter
cp .env.example .env          # then set MEDIA_PATH, PUID and PGID in it
mkdir -p config               # so it belongs to you rather than to root

# Prints two lines — paste them into .env
docker compose run --rm sorter passwd --print-hash

docker compose up -d          # then open http://<nas-address>:8770
```

What to put in `.env`:

- **`MEDIA_PATH`** — the folder that holds your videos. Find it with `df -h`.
  On TerraMaster TOS volumes usually sit under `/mnt` or `/Volume1`, but the
  name depends on your setup — check rather than assume.
- **`PUID` / `PGID`** — the user and group that own that folder
  (`ls -ln <folder>`). Files moved by the wrong user become files your other
  apps and SMB clients can no longer write. The container never runs as root.

If the container exits straight away, `docker compose logs sorter` says why —
most often no login has been set, which the server refuses to start without.

To undo a sort made through the web UI:

```bash
docker compose exec sorter python3 -m video_sorter undo --latest          # preview
docker compose exec sorter python3 -m video_sorter undo --latest --apply
```

Run it again to step back through earlier sorts one at a time.

For HTTPS, mount a certificate into the container and append
`--tls-cert /config/cert.pem --tls-key /config/key.pem` to the command. A
self-signed one is enough to keep the password off the wire:

```bash
openssl req -x509 -newkey rsa:2048 -nodes -days 825 -subj "/CN=nas.local" \
  -keyout config/key.pem -out config/cert.pem
```

Without Docker, copy the `video_sorter/` directory onto the NAS and run it
with the system Python (3.10 or newer):

```bash
python3 -m video_sorter passwd
python3 -m video_sorter serve /path/to/videos --host 0.0.0.0
```

### Vendor metadata folders

NAS firmware scatters metadata directories through media shares, and some of
them contain real video files — Synology's `@eaDir` holds generated previews,
and recycle bins hold videos you already deleted. Sorting those into your
library would be worse than useless, so they are skipped: `@eaDir`, `#recycle`,
`@Recycle`, `.@__thumb`, `@Transcode`, `_@TRASH`, `lost+found` and others.

If your firmware uses a name that is not on that list, add it:

```bash
# See what your NAS actually creates:
find /path/to/videos -maxdepth 3 -type d \( -name '@*' -o -name '#*' -o -name '.@*' \)

python3 -m video_sorter list /path/to/videos --skip-dir '@whatever'
```

In the container, set `VIDEO_SORTER_SKIP_DIRS=@whatever,@another` in `.env`.

Always run a scan and check the file list before sorting anything.

### Moving between volumes

A move within one volume is a rename: instant, no data copied. A move to a
**different** volume copies every byte, which for a media library can take
hours. The plan marks those with ⇄ and totals how much would actually be
transferred, so you can decide before committing. The copy is staged under a
temporary name and put in place only once complete, so an interrupted
transfer never leaves a half-written file that looks finished.

## Security

The server can move files, so:

- **Binding beyond loopback requires a login.** The server refuses to start
  on `0.0.0.0` with no password configured, because forgetting is the
  expensive mistake. `--no-auth` overrides it deliberately, with a loud banner.
- **Passwords are scrypt hashes.** Nothing stores a plaintext password.
  Wrong-username and wrong-password give the same message, so the login
  cannot be used to discover which usernames exist, and five failures lock
  that client out for fifteen minutes. (Behind Docker's default networking
  every client appears as the same address, so the lockout applies to all of
  them together.)
- **Two separate secrets.** An HttpOnly, SameSite=Strict session cookie proves
  who you are; a CSRF token embedded in the page and echoed in a header proves
  the request came from the sorter's own page. A stolen cookie alone is not
  enough, and page scripts cannot read the cookie at all.
- **Plain HTTP is not encrypted.** On a LAN that is usually fine, but your
  password does cross the network in the clear. Pass `--tls-cert` and
  `--tls-key` for HTTPS; the session cookie then gains `Secure` automatically.
- All file access is **confined to `--root`** (defaults to the directory you
  opened). Traversal and symlinks pointing outside it are refused.
- `apply` **re-plans server-side** from the same inputs rather than trusting a
  plan sent by the client.
- The pages load **no inline script or style and nothing from a CDN**, under a
  Content-Security-Policy of `script-src 'self'`.

### Where things are kept

Honours the XDG base directory variables, which is what lets the container
put all three on a mounted volume rather than in a disposable layer:

| What | Default | Container |
|------|---------|-----------|
| Credentials | `~/.config/video_sorter/auth.json` (mode 600) | `/config/video_sorter/` |
| ffprobe cache | `~/.cache/video_sorter/` | `/config/cache/` |
| Undo journals | `~/.local/share/video_sorter/journals/` | `/config/data/` |

Losing the journals means losing the ability to undo, so keep that volume.

## Layout

| File | What it does |
|------|--------------|
| `metadata.py` | `VideoFile`, the ffprobe call, and the bucket labels |
| `scanner.py` | directory walking, parallel probing, the probe cache |
| `sorter.py` | sort keys, filters, summary stats |
| `organizer.py` | move planning, collision handling, apply, journal, undo |
| `server.py` | the local HTTP API, its confinement rules and TLS |
| `auth.py` | password hashing, sessions, CSRF, login throttling |
| `paths.py` | XDG config/cache/data locations |
| `cli.py` | `serve` / `list` / `sort` / `undo` / `passwd` |
| `static/` | the interface, and the `login.html` airlock |
| `Dockerfile`, `docker-compose.yml`, `.env.example` | NAS deployment |

## Tests

```bash
python3 -m unittest discover -s tests -v
```

No ffprobe or video data needed: probe results are injected through the same
function that parses real ffprobe output. `tests/test_server.py` starts a real
server on a local port and talks HTTP to it.
