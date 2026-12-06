<div align="center">

<img src="docs/logo.svg" width="72" height="72" alt="GOG Automatic Downloader logo">

# GOG Automatic Downloader

**Automatic, self-hosted backups of your GOG library as clean 7z files, on TrueNAS or Docker**

![Version](https://img.shields.io/badge/version-2026--12--05%20mk5-a96cf0)
![Python](https://img.shields.io/badge/python-3.13%20·%20stdlib%20only-3776AB)
![TrueNAS SCALE](https://img.shields.io/badge/TrueNAS%20SCALE-24.10%2B-0095D5)
![Docker](https://img.shields.io/badge/docker-ghcr.io%2Fseanwithanai%2Fgog--automatic--downloader-2496ED)
![Dependencies](https://img.shields.io/badge/dependencies-none-16a34a)

*by SeanwithanAI*

</div>

![The dashboard: sync status, GOG account, settings, the library with each game's year and archives, and the log](docs/screenshots/dashboard.png)

---

## Overview

GOG Automatic Downloader signs in to your GOG account, downloads the offline installers for every game you own, and packs each one into a 7z file named after the game and its release year:

```
The Witcher 3 - Wild Hunt (2015).7z          Windows
The Witcher 3 - Wild Hunt (2015) Linux.7z    Linux
The Witcher 3 - Wild Hunt (2015) macOS.7z    macOS
The Witcher 3 - Wild Hunt (2015) Extras.7z   soundtracks, manuals, wallpapers…
```

It runs every day on its own and only downloads again when GOG adds a game to your library or updates one. Everything is managed from a small web page, so after installing you never need a terminal.

It's a single Python file using only the Python standard library, plus 7-Zip. It ships as a ready-made image, `ghcr.io/seanwithanai/gog-automatic-downloader`, rebuilt automatically with every release, so there's nothing to build and updates are one click.

## Screenshots

| First visit: create your account | Sign in | On a phone |
|---|---|---|
| ![First-run setup: choose a username and password](docs/screenshots/setup.png) | ![Sign-in page](docs/screenshots/login.png) | ![The dashboard on a phone](docs/screenshots/phone.png) |

<sub>Screenshots use example data.</sub>

## Features

- **Clean names.** `Title (Year).7z` for Windows; other platforms add `Linux` or `macOS` after the year. Characters Windows and SMB shares don't allow (`:` `?` `"` …) are swapped or dropped, and ™ and ® are removed.
- **Every platform you want.** Windows, Linux and macOS each get their own 7z. Turn each one on or off.
- **DLC included.** Each DLC goes inside the game's 7z, in a `DLC/<name>` folder.
- **Install and save-file notes in every 7z.** Each archive contains `README - Install and saves.txt`: the files in it, step-by-step install instructions for that platform (including the Linux commands and what to try if an installer won't start), how to install DLC, and where the game keeps its save files. Save locations come from [PCGamingWiki](https://www.pcgamingwiki.com) when it has them; otherwise the notes list the usual places and link to the game's page. Linux installers are stored ready to run.
- **Add notes without downloading again.** **Add notes to existing 7z files** puts the notes into archives made before this feature, without re-downloading anything. **Re-download** (⤓ on a game) fetches a fresh copy of one game and rebuilds its 7z files.
- **Extras (optional).** Soundtracks, manuals and wallpapers go in a separate `Extras` 7z.
- **Only what changed.** Each archive remembers a fingerprint of GOG's file list (names, versions, sizes). When a game is patched, only the affected platform is downloaded and packed again; the old 7z is replaced only after the new one is complete and checked.
- **Never downloads what you already have.** If the app's records are lost (for example the config folder was wiped), 7z files already in the games folder are recognized by name and kept instead of being downloaded again. A 7z whose size changed on disk (damaged or cut short) is downloaded again automatically.
- **Tells you when something's wrong.** The GOG sign-in is checked every 30 minutes and before every sync. If it has expired or been revoked, a red **GOG sign-in expired** banner appears. The status card always shows how the last run went, for example ✓ *OK · 3 games updated* or ✕ *Didn't run: GOG sign-in expired*.
- **Fix the year.** GOG sometimes lists a re-release year. Type the right one in the Library table and the existing 7z files are renamed immediately.
- **Keep or replace old versions.** Replaced by default, or the last old copy of each 7z is kept in `_Previous/` (only one per game, so they can't pile up).
- **Daily schedule.** Pick the hour. You can also sync everything, or a single game, with one click.
- **Resumable downloads.** Interrupted downloads retry and pick up where they left off.
- **Low disk overhead.** Only one game and platform is staged at a time, so you need free space for the biggest game, not your whole library.
- **Safety checks that keep your space clean:**
  - **Folders must be real NAS folders.** If a volume line in the YAML is wrong, so a folder would end up hidden inside the app, a red **Syncing is paused** box explains what to fix and nothing is downloaded. It also checks the app can write to each folder.
  - **Room check before every download.** A game that won't fit is skipped (and retried next sync) instead of filling the disk.
  - **Free-space reserve.** It always leaves the amount you choose free on the games folder (20 GB by default).
  - **Disk full mid-download?** The sync stops and every partial file is deleted.
  - **No leftovers.** Half-downloaded files and half-made 7z files are removed after a failure, a stop, a crash or a restart. A 7z only appears under its real name once it's complete.
  - **Every 7z is checked** after packing. A damaged one is deleted and retried next sync (can be turned off for speed).
- **Its own sign-in.** The first visit asks you to create a username and password; after that the page needs a sign-in, which lasts 30 days per device. Change the username or password any time from **Account**.
- **Modern dashboard.** Live status and progress, library stats, search and filters (Archived / Pending / Errors), toggle switches, and automatic light and dark mode. Works on phones, tablets and desktops.

## Installation

Pick **TrueNAS** or **Docker**. Both use the same ready-made image and get updates the same easy way.

### TrueNAS SCALE (24.10+)

Create these datasets with the **Apps** dataset preset:

| Dataset | Holds |
|---|---|
| `Storage/Configs/GOG-Automatic-Downloader/config` | Settings, your GOG sign-in and the log. **Snapshot this one.** |
| `Storage/Configs/GOG-Automatic-Downloader/staging` | Temporary downloads, one game at a time |
| `Storage/Games/GOG` | The finished 7z files |

If you want to browse `Games/GOG` from other computers, give it the **SMB** preset instead and add the **apps** user with **Modify** permission in its ACL.

1. **Install the app.** Go to **Apps → Discover Apps → ⋮ → Install via YAML**, name it `gog-automatic-downloader`, and paste [`truenas-app.yaml`](truenas-app.yaml). Change the dataset paths if yours differ.
2. **Open it and create your account.** Go to `http://<truenas-ip>:8765`. The first visit asks for a username and password (at least 8 characters); you'll use them to sign in from then on. Do this right after installing, since until an account exists anyone on your network who opens the page could create it.
3. **Sign in to GOG.** Click **Open GOG sign-in** and sign in. You'll land on a mostly blank GOG page. Copy its full address (it contains `code=`), paste it into the box, and click **Finish sign-in**. Do this right away, because the code expires within minutes.
4. **Choose your settings** and click **Sync now**.

The first sync downloads your whole library, so it can take hours or days. After that, each daily run only fetches what's new or updated.

**If it won't start:** check **Apps → gog-automatic-downloader → Logs**. "Permission denied" means the `apps` user can't write to a dataset. Fix it with **Datasets → Edit Permissions**.

### Docker (any Linux PC, Raspberry Pi, NAS…)

1. Make a folder (for example `~/gog-downloader`) and save [`docker-compose.yml`](docker-compose.yml) in it.
2. Run:
   ```sh
   mkdir games && sudo chown 568:568 games
   docker compose up -d
   ```
3. Open `http://<this-computer's-ip>:8765`, create your account, and follow steps 3–4 above.

This works on regular PCs (amd64) and on Raspberry Pi / ARM (arm64).

### Without Docker

You need Python 3.9 or newer and `7z` on the PATH:

```sh
GOGA_CONFIG=./config GOGA_STAGING=./staging GOGA_ARCHIVE=/path/to/games python3 gog_archiver.py
```

## Updating

Every release is published as a new image. Your settings, sign-in and 7z files live outside the image, so updates never touch them.

**TrueNAS:** when a release is out, **Apps → Installed** shows **Update available** on `gog-automatic-downloader`. Click the app, then **Update**. The new version appears next to the name at the top of the page. If the badge doesn't appear, make sure **Apps → Configuration → Settings → Check for docker image updates** is on. TrueNAS only checks every so often, so to update right away go to **Apps → Configuration → Manage Container Images → Pull Image**, enter `ghcr.io/seanwithanai/gog-automatic-downloader` with tag `latest`, then **Stop** and **Start** the app.

**Docker, by hand:** in the folder with `docker-compose.yml`, run:

```sh
docker compose pull && docker compose up -d
```

**Docker, automatically:** remove the `#` in front of the `watchtower` section in `docker-compose.yml` and run `docker compose up -d` again.

**Pinning or rolling back:** each release is also tagged with its version, for example `ghcr.io/seanwithanai/gog-automatic-downloader:2026-12-05`. Use that tag instead of `latest` to stay on one version.

## Configuration

Set these in the `environment:` section of `truenas-app.yaml` or `docker-compose.yml`:

| Variable | Default | Purpose |
|---|---|---|
| `TZ` | UTC | Time zone; the daily sync runs at the chosen hour in this zone |
| `GOGA_RESET_LOGIN` | *(empty)* | Forgot the password? Set any new value (for example today's date) and restart: the web account is removed and the page asks you to create a new one. Each value works once, so leaving it in the YAML is harmless. Settings, GOG sign-in and 7z files are kept. |
| `GOGA_COOKIE_SECURE` | 0 | Set to `1` when the page is served over HTTPS |
| `GOGA_PORT` | 8765 | Port inside the container |

Everything else (platforms, DLC, extras, language, keeping old versions, schedule, the free-space reserve and the 7z check) is set on the web page.

## How it works

1. **Library:** reads the list of games you own from GOG.
2. **Files:** for each game, gets the list of installers for each platform in your language (falling back to the game's first language if yours isn't offered), plus DLC and extras.
3. **Fingerprint:** if the file list matches the fingerprint saved for that 7z, the game is skipped.
4. **Download:** files go into `staging`, retrying and resuming if a download breaks.
5. **Pack:** 7-Zip packs them in **store mode** (`-mx0`). GOG installers are already compressed, so recompressing would take hours and save almost nothing. The 7z is written under a temporary name and renamed only when it's complete, so a half-made archive never looks finished.
6. **Clean up:** staging is emptied, and the next game starts.

The year comes from the release date on GOG's store page, or from the game's own details if the store has none.

## Security and privacy

- **Your GOG password never passes through the app.** You sign in on GOG's own page, using the same sign-in flow as GOG Galaxy and the other open-source downloaders. The app keeps only a renewable token, in `config/token.json` (readable only by the app).
- **The token goes only to GOG's API servers.** Download redirects are followed by hand, so the token is never sent to the download CDN.
- **The web page** has its own account. Passwords are stored only as scrypt hashes, and sign-ins as hashed random tokens, so even a copy of `config/auth.json` can't be used to sign in. Sign-in cookies are `HttpOnly` and `SameSite=Strict`, five wrong passwords lock that device out for 15 minutes, and requests from other sites are refused.
- **No telemetry.** The app talks only to GOG, and to PCGamingWiki to look up save locations (it sends only the game's GOG ID). Turn off **Look up save locations** in **Settings** to keep it to GOG only.
- **Keep it on your LAN.** Don't forward port 8765 to the internet; use a VPN such as Tailscale to reach it from away.

## Backups

Snapshot the **`config`** dataset: it holds your settings, the web account, the GOG sign-in and the fingerprints that let the app skip unchanged games. If you lose it, sign in again; the next sync re-downloads every game once to rebuild the fingerprints. **`staging`** never needs a backup.

## Troubleshooting

| Problem | Fix |
|---|---|
| Red **Syncing is paused** box | Do what it says. Usually a volume line in the YAML is missing its second half (it must end in `:/archive`, `:/config` or `:/staging`), or the `apps` user can't write to a folder. **Edit** the app, fix it, **Save**. |
| A game says **Not enough space … Skipped** | Free up space, or lower **Always leave … GB free** in **Settings**. It's retried on the next sync. |
| Log says **STOPPED: disk full** | A disk filled up mid-download. Partial files were removed. Free up space and sync again. |
| A game says **failed its check** | The new 7z was damaged, so it was deleted. It's retried next sync; if it keeps happening, check the pool's health in **Storage**. |
| A Linux `.sh` installer says **Permission denied** | Run `chmod +x "<installer>.sh"` first, or start it with `bash "<installer>.sh"`. The game's `README - Install and saves.txt` has the exact commands, plus how to unpack the game without the installer. |
| Forgot the page's username or password | **Edit** the app, add `GOGA_RESET_LOGIN: "<today's date>"` under `environment:`, **Save**, then open the page and create a new account. Nothing else is lost. |
| Red **GOG sign-in expired** banner | GOG ended the saved sign-in (password change, signed out everywhere, or it simply expired). Sign in again under **GOG account**. Nothing else is lost. |
| **Too many wrong tries** | Wait 15 minutes, or restart the app. |
| Won't start: **Permission denied** in the log | The datasets need the **Apps** preset, or the `apps` user with Modify access. |
| **Sign-in problem** in the log | Click **Sign out**, then sign in again. Paste the GOG address right away, because the code expires within minutes. |
| A game shows a red error | Click **Sync** on that game's row to retry just that game. |
| The year is wrong | Type the right year in the Library table and click **Set**. |
| No **Update available** badge after a release | Turn on **Apps → Configuration → Settings → Check for docker image updates**, or pull the image by hand (see [Updating](#updating)). |
| Install or update says it **can't pull** the image | TrueNAS can't reach the internet (check network and DNS), or the image was made private: **GitHub → Packages → gog-automatic-downloader → Package settings → Change visibility → Public**. |

## Project structure

```
gog_archiver.py      the whole app: web page, GOG sign-in, downloads, 7z packing, scheduler
truenas-app.yaml     TrueNAS "Install via YAML" definition
docker-compose.yml   Docker setup (with optional automatic updates)
Dockerfile           how the image is built
.github/workflows/   builds and publishes the image on every release
docs/                logo and README screenshots
```

## Changelog

| Version | Notes |
|---|---|
| **2026-12-05 mk5** | **Knows when something's wrong.** The GOG sign-in is checked every 30 minutes and before each sync, with a red banner and a clear **GOG account** message when it has expired. The status card shows the result of the last run. 7z files already in the games folder are recognized and kept if the app's records are lost, so nothing is downloaded twice, and a 7z that changed size on disk is downloaded again. Fixed the oversized icon on the **Open GOG sign-in** button. |
| **2026-12-05 mk4** | **Install and save-file notes.** Every new 7z includes `README - Install and saves.txt` with the files, install steps for its platform (Linux commands and fallbacks included), DLC steps and the game's save-file locations from PCGamingWiki. **Add notes to existing 7z files** updates older archives without downloading anything again, and a **Re-download** button rebuilds one game from scratch. Linux `.sh` installers are now saved ready to run (previously they needed `chmod +x`). New setting: **Look up save locations**. |
| **2026-12-05 mk3** | **New look.** Redesigned dashboard: a top bar with live status, a status card with progress and stats (games, 7z files, archived size, free space), a searchable library with filters for Archived, Pending and Errors, settings with toggle switches, and a refreshed sign-in page. Follows your device's light or dark mode, and is laid out for phones. The page refreshes itself when a sync finishes. |
| **2026-12-05 mk2** | **Safety checks.** Syncing pauses with a clear red message if the games, config or staging folder isn't really connected to your NAS (for example a volume line missing `:/archive`) or can't be written to, so files never end up hidden inside the app. Room check before every download, a free-space reserve you choose (20 GB by default), a clean stop when a disk fills up, no partial files left behind after failures or restarts, a check of every new 7z, and only one old copy per game in `_Previous`. The status card shows free space out of total. |
| **2026-12-05 mk1** | **Proper sign-in for the web page.** The first visit asks you to create a username and password; after that you sign in (lasts 30 days per device), with **Sign out** and **Change username or password** under **Account**. Passwords are scrypt-hashed, wrong guesses are limited, and `GOGA_RESET_LOGIN` resets a forgotten password. `GOGA_PASSWORD` is no longer used; you can remove it from your YAML. |
| **2026-12-05** | First release. GOG sign-in from the web page; daily or one-click syncs; Windows, Linux and macOS each in their own `Title (Year) Platform.7z`; DLC inside each game's 7z; optional Extras 7z; update detection by fingerprint; per-game year correction with instant renaming; keep or replace old versions; resumable downloads; password-protected page; ready-made image with one-click TrueNAS updates. |

---

<div align="center"><sub>GOG Automatic Downloader · by SeanwithanAI</sub></div>
