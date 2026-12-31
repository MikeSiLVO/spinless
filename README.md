# Spinless

Prevent Kodi from spinning up your drives during library browsing.

If you find Spinless useful, [buy me a coffee](https://ko-fi.com/mikesilvo) ☕

## The Problem

Kodi checks local artwork files **daily** to detect if they've changed. This causes hard drives to spin up every time you browse your library - frustrating for users with media on external drives or NAS storage.

There's no built-in setting to disable this behavior.

## The Solution

Spinless sets the `lasthashcheck` date in Kodi's texture database to a far future date (2099), preventing these daily checks.

**By default, only updates artwork for items with NFO files** - the assumption being that if you've created an NFO, you've curated that item's artwork and don't need Kodi constantly re-checking it.

## Features

- **Cross-platform**: Windows, Linux, macOS
- **GUI and CLI modes**: Use whichever you prefer
- **Video library**: Movies, sets, TV shows (seasons, episodes), music videos, and actors
- **Music library**: Artists and albums
- **Safe**: Dry-run by default, preview changes before applying
- **Selective**: Only affects items with NFO files (or all local artwork with advanced option)
- **Auto-detection**: Finds Kodi databases automatically
- **Settings persistence**: Remembers your preferences

## Download

Get the file for your system from the [latest release](https://github.com/MikeSiLVO/spinless/releases/latest). Python is not needed for these.

| System | File | Command in a terminal |
|--------|------|-----------------------|
| Windows | `spinless-windows.exe`, or `spinless-windows-cli.exe` for CLI mode | `spinless-windows-cli.exe` |
| macOS (Intel and Apple Silicon) | `spinless-macos.zip`, unzip and open `Spinless.app` | `Spinless.app/Contents/MacOS/Spinless` |
| Linux (x86-64) | `spinless-linux`, run `chmod +x spinless-linux` first | `./spinless-linux` |

On Windows, `spinless-windows.exe` shows no output in a terminal.

macOS blocks the app the first time you open it. Allow it under **System Settings > Privacy & Security** with **Open Anyway**.

## Running with Python

On any other system, download `spinless.py` from the same page. It needs:

- Python 3.7+
- tkinter (for GUI mode - included on Windows/macOS, `python3-tk` package on Linux)

## Usage

The examples below use `python spinless.py`. With a download, replace that part with the command from the table above.

### GUI Mode (Default)

Open the app, or run:

```bash
python spinless.py
```

1. Databases are auto-detected (or browse to select manually)
2. Configure content types and options
3. Click **Scan (Dry Run)** to preview changes
4. Click **Apply Changes** to update the database

### CLI Mode

```bash
# Dry run with your saved settings (movies, movie sets and actors if you have none)
python spinless.py --cli

# Include TV shows
python spinless.py --cli --tvshows

# Apply changes
python spinless.py --cli --apply

# Update ALL local artwork (ignore NFO requirement)
python spinless.py --cli --all-local --apply

# Include music library
python spinless.py --cli --music-artists --music-albums

# Specify database paths manually
python spinless.py --cli --video-db /path/to/MyVideos131.db --texture-db /path/to/Textures13.db --apply

# Undo everything earlier runs updated
python spinless.py --cli --reset --apply
```

### CLI Options

An option you leave out keeps the choice last saved in the GUI. The defaults below apply when nothing is saved.

| Option | Description |
|--------|-------------|
| `--cli` | Run in command-line mode (no GUI) |
| `--apply` | Apply changes (default is dry-run) |
| `--reset` | Undo what earlier runs updated. Without `--apply` it only counts the textures |
| `--movies` / `--no-movies` | Include/exclude movies (default: include) |
| `--sets` / `--no-sets` | Include/exclude movie sets (default: include) |
| `--tvshows` / `--no-tvshows` | Include/exclude TV shows (default: exclude) |
| `--seasons` / `--no-seasons` | Include/exclude seasons when processing TV shows (default: include) |
| `--episodes` / `--no-episodes` | Include/exclude episodes when processing TV shows (default: include) |
| `--musicvideos` / `--no-musicvideos` | Include/exclude music videos (default: exclude) |
| `--actors` / `--no-actors` | Include/exclude actors (default: include) |
| `--music-artists` / `--no-music-artists` | Include/exclude music artists (default: exclude) |
| `--music-albums` / `--no-music-albums` | Include/exclude music albums (default: exclude) |
| `--nfo-logic` | Episode NFO logic: `per_item` (default) or `require_show_nfo` |
| `--all-local` / `--no-all-local` | Include/exclude movies and TV shows without NFO files (default: exclude) |
| `--path-sub FROM=TO` | Path substitution for remote DB access (repeatable). `FROM` matches whole folder names |
| `--video-db PATH` | Path to MyVideos*.db |
| `--music-db PATH` | Path to MyMusic*.db |
| `--texture-db PATH` | Path to Textures*.db |

## Movie NFO Logic

A movie counts as having an NFO when one of these exists:

- **Movie NFO** - Named to match the movie file (e.g., `Movie (2020).nfo` for `Movie (2020).mkv`). For a movie split over several files, the name of the first file or the name without its part number
- **movie.nfo** - In the movie's folder
- **Any other NFO** - When it is the only NFO in a folder that holds a single movie
- **Disc folders** - An NFO inside the `BDMV` or `VIDEO_TS` folder, or the only NFO in the folder above it

## TV Show NFO Logic

For TV shows, Spinless uses these NFO files:

- **tvshow.nfo** - For the show itself (and inherited by seasons)
- **Episode NFO** - Named to match the episode file (e.g., `S01E01.nfo` for `S01E01.mkv`)

**Per-item mode** (default): Each episode needs its own NFO file.

**Require show NFO mode**: Episodes only updated if their parent show has `tvshow.nfo` AND the episode has its own NFO.

Note: Kodi doesn't use `season.nfo` files - season artwork is managed through the show.

## Important Notes

1. **Close Kodi** before running with `--apply` to avoid database locking issues

2. **Re-run after curating new items** - When you add NFOs to more items, run the tool again to update those textures

3. **Manual artwork changes reset the date** - If you change artwork via Kodi's "Manage Artwork" dialog, the `lasthashcheck` will be reset. Just re-run this tool afterward.

4. **Remote artwork unaffected** - This only matters for local artwork files. HTTP/HTTPS artwork URLs (TMDB, Fanart.tv, etc.) are never hash-checked.

5. **Media folders must be reachable** - Items in folders that could not be opened are skipped, and the results show how many folders that was. Check that the drive is connected, or add a path substitution.

## What Spinless Can't Prevent

Some drive access while browsing has nothing to do with the daily artwork check:

- **Artwork Kodi has not cached yet** - Kodi reads the file the first time it shows it. Run Spinless again afterward to include it.
- **Skins that load artwork straight from the file** - Some skins do this for images on local and mapped drives. Images on `smb://` and `nfs://` paths are not affected.
- **Missing media flags** - With "Extract video information from files" on, Kodi opens the video file of an item that has no stream details yet.

## Actors

Actor artwork is stored in `.actors` folders alongside your media. The Actors option processes all actors in the video database. No NFO filtering is applied, since images in `.actors` folders are always deliberately placed. The `--all-local` flag has no effect on actors.

## Music

Music artwork is sourced from a separate database (`MyMusic*.db`) but cached in the same texture database as video artwork. Enable with `--music-artists` and/or `--music-albums` in CLI, or the checkboxes in GUI.

Music always processes all local artwork; there's no NFO filtering. The `--all-local` flag has no effect on music content types.

## How It Works

1. Scans your video and/or music databases for selected content types
2. Gets local artwork URLs for those items
3. Finds matching entries in the texture cache database
4. Updates `lasthashcheck` to `2099-01-01 00:00:00`

Kodi's hash check logic:
- If `lasthashcheck` is older than 1 day → re-check the file (spins up drive)
- If `lasthashcheck` is in the future → skip the check (no drive access)

## Settings

Settings are saved to:

| Platform | Path |
|----------|------|
| Windows | `%APPDATA%\spinless\settings.json` |
| Linux | `~/.config/spinless/settings.json` |
| macOS | `~/Library/Application Support/spinless/settings.json` |

## Logging

Spinless logs to multiple files in its config directory, split by category for easier debugging.

| File | Contents |
|------|----------|
| `spinless.log` | Run settings, item counts, texture summaries, apply results, errors |
| `spinless_movies.log` | Per-item: movie/set/music video NFO checks, uncached textures |
| `spinless_tvshows.log` | Per-item: TV show/episode NFO checks, uncached textures |
| `spinless_actors.log` | Per-item: uncached actor textures |
| `spinless_music.log` | Per-item: uncached music textures |

| Platform | Log directory |
|----------|---------------|
| Windows | `%APPDATA%\spinless\` |
| Linux | `~/.config/spinless/` |
| macOS | `~/Library/Application Support/spinless/` |

- **Rotation**: Logs rotate per run (not by size). Previous run becomes `.1`, the one before `.2`, etc. Up to 3 previous runs are kept.
- **Main log** (`spinless.log`): Start here for an overview of what happened: settings, counts, and results.
- **Detail logs**: Check these when you need to find out why a specific item was skipped (NFO not found, texture not cached, directory not found).
- **Log directory** is shown in the CLI output and in the GUI results pane on startup.

When results are unexpected (e.g., fewer items found than expected), check the relevant detail log for `"directory not found"` or `"not found in"` entries to see exactly which items were skipped and why.

## Database Locations

The tool auto-detects these Kodi database locations:

| Platform | Path |
|----------|------|
| Windows | `%APPDATA%\Kodi\userdata\Database\` |
| Linux | `~/.kodi/userdata/Database/` |
| macOS | `~/Library/Application Support/Kodi/userdata/Database/` |
| LibreELEC | `/storage/.kodi/userdata/Database/` |
| Flatpak | `~/.var/app/tv.kodi.Kodi/data/userdata/Database/` |

## FAQ

**Q: Is this safe?**
A: Yes. It only modifies the `lasthashcheck` timestamp - it doesn't delete anything or change your artwork. To undo it, close Kodi and run `python spinless.py --cli --reset --apply`. Kodi then goes back to its daily checks.

**Q: Will Kodi still detect if I change my artwork?**
A: Not automatically. If you replace a local artwork file under the same name, refresh the item in Kodi to show the new image, then run Spinless again. Running Spinless on its own does not pick up the new image.

**Q: Why only items with NFOs?**
A: NFO presence indicates you've manually curated that item. Items without NFOs might still have artwork from automatic scraping that you haven't reviewed yet. Use `--all-local` to update everything regardless.

## License

MIT License - See [LICENSE](LICENSE) file.
