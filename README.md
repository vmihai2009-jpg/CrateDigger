# CrateDigger

Turn a Spotify playlist into a clean, checked, Rekordbox-ready music library, using Nicotine+ (Soulseek).
Runs on your own Mac. No paid services or accounts needed.

## Install on a Mac (one step)

1. Open **Terminal** (press `⌘ Space`, type *Terminal*, press Return).
2. Copy this line, paste it into Terminal and press Return:

   ```bash
   /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/vmihai2009-jpg/CrateDigger/main/install.sh)"
   ```

3. Type your Mac password if it asks (nothing shows while you type, that's normal), then wait 10 to 20 minutes.

It installs everything: **CrateDigger**, **Nicotine+**, and the tools they need. Both apps end up in your
Applications folder and open when it finishes. Then, one time only:

4. In **Nicotine+**, log in (or create a free Soulseek account when it asks).
5. In **Nicotine+**, open **Preferences → Plugins**, tick **CrateDigger Bridge**, and close the window.

The dot at the bottom left of CrateDigger turns green when everything is connected. To update later, CrateDigger offers
new versions by itself; running the line above again also works and keeps your library and settings.

> **Heads-up: VPN safety switch.** The CrateDigger Bridge plugin only lets Nicotine+ connect to Soulseek while
> **NordVPN** is on with a **Romania** exit server (and FortiClient VPN is off). Without that, Nicotine+ stays
> disconnected. See `REQUIRED_COUNTRY` in `nicotine_plugin/cratedigger_bridge/__init__.py`.

---

*Everything below is technical detail. You don't need it to install or use CrateDigger.*

## What the installer does

[`install.sh`](install.sh) runs these steps, skipping anything already installed:

1. Installs [Homebrew](https://brew.sh) if missing, and adds it to `~/.zprofile`.
2. `brew install python@3.13 ffmpeg clamav`, creates `freshclam.conf` from the sample and runs `freshclam`.
3. Installs Nicotine+ with `brew install --cask nicotine-plus` (falls back to the `.dmg` from Nicotine+'s GitHub
   releases) into `/Applications`, and clears its quarantine flag because the build isn't notarised by Apple.
4. Downloads the newest CrateDigger release (or `main` if there is none) to a temporary folder and runs
   `scripts/build_app.sh --install`, which builds a self-contained `/Applications/CrateDigger.app`.
5. Copies the bridge plugin into `~/.local/share/nicotine/plugins/cratedigger_bridge`.

It never touches `~/Library/Application Support/CrateDigger` or `~/Music/CrateDigger`.

## Install by hand (for development)

Requirements: Homebrew Python 3.11+, FFmpeg and ClamAV (`brew install python ffmpeg clamav`), Nicotine+ 3.3.x.
After installing ClamAV, create its updater config once and download the virus signatures:

```bash
cp "$(brew --prefix)/etc/clamav/freshclam.conf.sample" "$(brew --prefix)/etc/clamav/freshclam.conf" && sed -i '' 's/^Example/#Example/' "$(brew --prefix)/etc/clamav/freshclam.conf" && freshclam
```

Run `freshclam` regularly (CrateDigger warns when signatures are more than 7 days old).

```bash
./scripts/setup.sh
```

This creates `.venv`, installs four dependencies (PySide6-Essentials, mutagen, rapidfuzz, numpy) and builds
`dist/CrateDigger.app`. Launch it with `open dist/CrateDigger.app`, drag it to `/Applications`, or run
`./scripts/run.sh` to see logs in the terminal. Re-run `./scripts/build_app.sh` if you move the project folder.

## Connect Nicotine+ (one time)

1. CrateDigger → Settings → **Install plugin** (copies `nicotine_plugin/cratedigger_bridge` into
   `~/.local/share/nicotine/plugins/`).
2. Nicotine+ → Preferences → Plugins → enable **CrateDigger Bridge**.
3. Make sure Nicotine+ is logged in. The dot at the bottom left turns green.

When an update of CrateDigger brings a newer plugin, the bottom left says so: Settings → **Update plugin**, then untick
and tick the plugin in Nicotine+.

CrateDigger never sees your Soulseek password; searches run through your existing Nicotine+ session.

## Receive playlists from Minapp

In Minapp: menu → Export → CrateDigger → **Send everything to CrateDigger…** (or right-click a playlist → Port playlist →
Crate Digger). Minapp drops one CSV per playlist into `~/Library/Application Support/CrateDigger/inbox/`; CrateDigger
imports them within seconds (or at launch), moves them to `inbox/done/`, and a playlist sent again only adds new tracks.

## Workflow

Your playlists are on the left, with **Downloads**, **Review** and **Library** above them. A playlist shows its four steps
(find, download, review, send to rekordbox) and one green button that does the next one. Songs that are stuck are under
**Needs you**.

**Listening.** Every song has a play button, and the player at the bottom stays while you work. A song you have a file of
plays in full, with its waveform. Any other song plays the official 30-second preview from Deezer or Apple Music, and the
player says so. Only when you press Play is the artist and title sent to them; Settings can turn this off. Copies on
Soulseek can't be heard before they are downloaded. **Hear the official version** compares your file with the preview.
Space plays and pauses.

1. **Add playlist**: Spotify CSV files (Exportify-style; you can also drop them on the window) or the tracks heard in a DJ
   set. Adding a playlist with the same name again updates it.
2. **Find these songs** searches Soulseek for every song. Searches are paced (one every 6 s by default) and collected
   for 30 s each. If nothing good comes back, other search words are tried.
3. **Download N…** fetches the best copy of every song that was found. You first record why you may have these recordings
   (public domain, Creative Commons, explicit permission…). The plugin refuses downloads without it. The **Downloads**
   page shows every file, why it stopped if it did, and lets you cancel it or try another copy.
4. **Review**: finished files are virus-scanned and checked (real codec and bitrate, length, sound spectrum), and each gets
   one plain verdict. Listen, approve or reject; Space, A and R do the same from the keyboard, and **Undo** takes the last
   step back. While a song plays, ← and → jump 30 seconds, and the next song starts as soon as you decide. **Approve all**
   adds the whole list, even files with warnings, but never one the virus scan stops. **Approve only those that pass**
   leaves files with warnings for you. Songs without a clear match are under **Choose a copy**. **Find files I already
   have** looks in your downloads folders and existing music, without changing anything there.
5. Approved songs are copied to the one music folder,
   `~/Music/CrateDigger/<Playlist>/<download date>/<Artist - Title>.<ext>`, for example
   `Friday/2026-12-23/Mala - Changes.flac`, and tagged (artist, title, album, genre, BPM, key, ISRC,
   label, year). The original file is not changed.
6. **Send to rekordbox…** adds the playlists you tick straight to rekordbox 6 or 7, each to a new playlist or one you have.
   See below.
7. For a USB stick: More → **Copy playlist to a folder or USB stick…**

A song in several playlists is filed under the one you added last. Up to version 0.5.1 songs were put in genre folders.
They stay there until you press **Sort into playlist and date folders…** in the Library. The genre is still used for the
“By genre” lists in rekordbox. Playlists and the Library show the day each song was downloaded.

Up to version 0.4.8 a playlist could be exported to `~/Tracks/<playlist>/`. Those files stay, and songs exported that way
keep that location in the rekordbox file, so their cues and grids are kept.

## Sending to rekordbox

CrateDigger writes into rekordbox's own library (`~/Library/Pioneer/rekordbox/master.db`, through
[pyrekordbox](https://github.com/dylanljones/pyrekordbox)).

* Rekordbox must be closed. If it is open, the window waits and goes on when you quit it. Other apps that read its
  library, such as DJ Setbox, may stay open: what they change there is never overwritten.
* It only adds. Songs, cues, grids and playlists that are there already are not changed or removed.
* Songs rekordbox knows are recognised by their file, or by artist, title and length, and keep their cue points. A song you
  once deleted in rekordbox is not added again; the window says so before you send.
* The library is backed up first (the last five are in `~/Library/Application Support/CrateDigger/rekordbox-backups`). A send
  that fails is taken back completely. **Undo** works until rekordbox changes its library again.
* New songs have no waveform or beat grid until rekordbox analyses them.
* With another version of rekordbox, use **the rekordbox xml file instead**: it writes
  `~/Music/CrateDigger/_Rekordbox/CrateDigger.xml` (and M3U8 files), which is kept up to date from then on. In rekordbox:
  Preferences → Advanced → Database → *rekordbox xml* → choose the file, then import the playlists under “rekordbox xml”.

Once a song was sent, its file keeps its name, so rekordbox still finds it.

## Matching

Score 0–100 = 38 % artist + 38 % title + 24 % duration, minus version penalties, plus album/ISRC evidence:

* Artist names are matched word-for-word: “Mala” ≠ “Malaa”. If no credited artist is in the path, the score is
  capped at 45.
* Extra unexplained title words (“Alma” vs “Alma Mater Dolorosa”) are penalised and capped at 70.
* Version detection: remix, VIP, dub, bootleg/edit, radio edit, extended/club, live, acapella, instrumental,
  sped up. A remix when you want the original, the original when Spotify names a specific mix (e.g. “LDN Mix”),
  a radio edit instead of an extended mix, or a live recording are all penalised and flagged.
* Duration: within 2 s is perfect; beyond the tolerance (6 s) the score drops and the flag says whether the file
  is longer (extended?) or shorter (edit?).
* For local files the ISRC tag is checked against Spotify's: equal = near-certain, different = −25.

A score is a ranking aid. Nothing is accepted without you, unless you turn on automatic mode in Settings.

## Quality checks

The Review page shows what the sharer's client **reports** (bitrate, length, sample rate, bit depth), labelled as
unverified, and cross-checked against file size (e.g. “reported 320 kbps but size implies ~128”).
After download, the real file is verified:

* actual codec vs extension (a `.flac` that contains MP3 → **bad**)
* spectral cutoff via FFT: lossless or “320 kbps” files whose spectrum stops at ~16 kHz are flagged as probably
  upscaled from a low-bitrate source. This is a heuristic and is reported as such.
* duration vs Spotify, sample rate, mono, low bitrate, tags that don't match the track.

Priority order: FLAC → WAV/AIFF → MP3 320 → 256 → 192.

## Virus & malware scanning (mandatory)

Every file is scanned before it can enter the library, and approval is refused unless the scan is **clean**.
There is no override.

1. **Before download**, on Soulseek results: names with double extensions (`track.mp3.exe`), executable/archive
   extensions, or hidden right-to-left override characters are flagged `SECURITY:` and cannot be downloaded.
2. **After download / on scan**, built-in structural checks: the file's real signature must match its audio
   extension; executables (Mach-O, PE, ELF), scripts, archives (ZIP/RAR/7z/gzip), installers (pkg/xar),
   documents and HTML are rejected; an embedded Windows executable anywhere in the file is rejected; symlinks and
   bundles are rejected. A file that fails is never parsed further.
3. **ClamAV** signature scan (`clamdscan` if the daemon is running, otherwise `clamscan`).
4. **At approval** the file is scanned again, unless exactly the same content was scanned clean within the last day with
   the current virus definitions.

Without ClamAV installed, files show as “Not virus-scanned” and cannot be approved. Infected or suspicious files are
left where they are (CrateDigger never deletes your files); the Review page shows which ones.

## Data & logs

* Database, settings, logs, bridge channel: `~/Library/Application Support/CrateDigger/`
* Logs: `…/CrateDigger/logs/cratedigger.log` (also under Settings → Show activity log)
* Library: `~/Music/CrateDigger/` (configurable in Settings)

Source files (your collection, Nicotine+ downloads) are only ever read. Library writes never overwrite an
existing file.

## Architecture

```
cratedigger/core/   security (malware checks + ClamAV), csv_import, text (normalise/versions/queries), matching, quality (reported),
                    audio_analysis (ffprobe/ffmpeg/FFT), bridge (file IPC), service (workflow),
                    library (copy/tag/dupes), rekordbox (XML/M3U8), db (SQLite, WAL)
cratedigger/ui/     PySide6 pages: playlist, set_page, downloads, review, library_view, misc_pages (settings), connections
nicotine_plugin/    cratedigger_bridge — runs inside Nicotine+
tests/              pytest; nicotine_harness.py loads the plugin against the installed Nicotine+ code
```

**Why a Nicotine+ plugin?** Nicotine+ has no public API. Its plugin system runs inside the client and can call
the same search and download functions as the GUI, so CrateDigger reuses your logged-in session instead of
opening a second Soulseek connection with the same account (the server would disconnect one of them).
Alternatives considered: `aioslsk` (a maintained Python Soulseek client: would need a separate account) and
`slskd` (a .NET daemon with REST API: extra runtime). The `bridge`/`service` split keeps a second backend
possible later.

The plugin talks to CrateDigger through JSON files in `~/Library/Application Support/CrateDigger/bridge/`:
requests in `requests/`, events in `results/*.jsonl`, status in `heartbeat.json`.

## Tests

```bash
.venv/bin/python -m pytest -q tests
```

Covers matching edge cases, quality flags, audio analysis on generated genuine/transcoded/upscaled/disguised
files, CSV import, and an end-to-end run of the real plugin code with simulated network messages
(search → results → duplicate detection → authorisation gate → download progress → analysis → approval →
tagging → Rekordbox XML).

## Updates

CrateDigger checks this repository's [Releases](https://github.com/vmihai2009-jpg/CrateDigger/releases) a few
seconds after it starts. When a newer version is published it asks whether to **Install and restart**, wait until
**Later**, or **Skip this version**. Installing downloads the release's code, checks it is the version it claims to be,
and replaces the code inside `CrateDigger.app`. Your database, settings, library and downloads are not touched. If
anything goes wrong, the current version stays in place. You can turn the start-up check off, or check by hand, under
**Settings → Updates**.

To publish an update:
1. Raise `__version__` in `cratedigger/__init__.py` (for example `0.2.0` → `0.2.1`) and merge that to `main`.
2. On GitHub, open **Releases → Draft a new release**, create the tag `v0.2.1` (it must match, with a leading `v`),
   write a few lines about what changed, and press **Publish release**.

Apps built before 0.2.0 have no updater. Rebuild them once with `./scripts/build_app.sh --install`.
