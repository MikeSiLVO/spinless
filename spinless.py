#!/usr/bin/env python3
"""
Spinless - Kodi Texture Hash Check Updater

Prevents Kodi from spinning up drives during library browsing by setting
lasthashcheck to a future date for local artwork textures.

Kodi checks local artwork files daily to detect changes. This causes drive
spinup for users with media on external/NAS drives. This tool sets the
lasthashcheck date far into the future, preventing these checks.

By default, only updates textures for items that have NFO files, indicating
the user has curated that item's metadata and artwork.

Usage:
    GUI mode:   python spinless.py
    CLI mode:   python spinless.py --cli [--apply]

Supports Windows, Linux, and macOS.
"""

import argparse
import io
import json
import os
import platform
import re
import sqlite3
import sys
import unicodedata
import urllib.parse
from collections import Counter
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple
import logging

__version__ = "1.8.1"

FUTURE_DATE = "2099-01-01 00:00:00"

logger = logging.getLogger("spinless")
logger_movies = logging.getLogger("spinless.movies")
logger_tvshows = logging.getLogger("spinless.tvshows")
logger_music = logging.getLogger("spinless.music")
logger_actors = logging.getLogger("spinless.actors")


@dataclass
class Settings:
    """Application settings with persistence."""
    include_movies: bool = True
    include_sets: bool = True
    include_tvshows: bool = False
    include_seasons: bool = True
    include_episodes: bool = True
    include_actors: bool = True
    include_musicvideos: bool = False
    include_music_artists: bool = False
    include_music_albums: bool = False
    tvshow_nfo_logic: str = "per_item"
    update_all_local: bool = False

    path_substitutions: list = field(default_factory=list)  # List of [from, to] pairs

    # Database paths (not saved)
    video_db: str = ""
    texture_db: str = ""
    music_db: str = ""

    @classmethod
    def load(cls) -> "Settings":
        """Load settings from config file."""
        config_path = cls._config_path()
        if config_path.exists():
            try:
                with open(config_path) as f:
                    data = json.load(f)
                return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})
            except Exception:
                logger.exception("Failed to load settings from %s", config_path)
        return cls()

    def save(self):
        """Save settings to config file."""
        config_path = self._config_path()
        config_path.parent.mkdir(parents=True, exist_ok=True)
        data = {k: v for k, v in asdict(self).items() if k not in ("video_db", "texture_db", "music_db")}
        with open(config_path, "w") as f:
            json.dump(data, f, indent=2)

    @staticmethod
    def _config_path() -> Path:
        """Get platform-specific config file path."""
        system = platform.system()
        if system == "Windows":
            base = Path(os.environ.get("APPDATA", Path.home()))
        elif system == "Darwin":
            base = Path.home() / "Library" / "Application Support"
        else:
            base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
        return base / "spinless" / "settings.json"


def _rotate_log_file(log_path: Path, max_backups: int = 3):
    """Rotate log file per run: current -> .1, .1 -> .2, etc."""
    log_str = str(log_path)
    oldest = Path(f"{log_str}.{max_backups}")
    if oldest.exists():
        oldest.unlink()
    for i in range(max_backups - 1, 0, -1):
        src = Path(f"{log_str}.{i}")
        dst = Path(f"{log_str}.{i + 1}")
        if src.exists():
            src.rename(dst)
    if log_path.exists():
        log_path.rename(Path(f"{log_str}.1"))


def setup_logging() -> Path:
    """Configure per-run log files. Returns log directory path."""
    log_dir = Settings._config_path().parent
    log_dir.mkdir(parents=True, exist_ok=True)

    log_files = {
        "spinless": log_dir / "spinless.log",
        "spinless.movies": log_dir / "spinless_movies.log",
        "spinless.tvshows": log_dir / "spinless_tvshows.log",
        "spinless.music": log_dir / "spinless_music.log",
        "spinless.actors": log_dir / "spinless_actors.log",
    }

    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"
    )

    for logger_name, log_file in log_files.items():
        _rotate_log_file(log_file)
        lgr = logging.getLogger(logger_name)
        lgr.setLevel(logging.DEBUG)
        lgr.propagate = False
        if not lgr.handlers:
            handler = logging.FileHandler(log_file, encoding="utf-8")
            handler.setFormatter(formatter)
            lgr.addHandler(handler)

    return log_dir


def get_kodi_database_paths() -> List[Path]:
    """Return possible Kodi database folder paths for the current platform."""
    system = platform.system()
    paths = []

    if system == "Windows":
        appdata = os.environ.get("APPDATA")
        localappdata = os.environ.get("LOCALAPPDATA")
        if appdata:
            paths.append(Path(appdata) / "Kodi" / "userdata" / "Database")
        if localappdata:
            paths.append(Path(localappdata) / "Kodi" / "userdata" / "Database")
        paths.append(Path.home() / "AppData" / "Roaming" / "Kodi" / "userdata" / "Database")

    elif system == "Darwin":
        paths.append(Path.home() / "Library" / "Application Support" / "Kodi" / "userdata" / "Database")

    elif system == "Linux":
        paths.append(Path.home() / ".kodi" / "userdata" / "Database")
        paths.append(Path.home() / ".var" / "app" / "tv.kodi.Kodi" / "data" / "userdata" / "Database")
        paths.append(Path("/storage") / ".kodi" / "userdata" / "Database")

    return paths


def _database_rank(db_file: Path) -> Tuple[bool, int]:
    """Rank of a database by version, with names that look like a backup copy below the rest."""
    name = db_file.stem.rstrip("0123456789")
    version = db_file.stem[len(name):]
    is_copy = not version or any(char.isdigit() for char in name)
    return not is_copy, int(version or 0)


def find_database(pattern: str) -> Optional[Path]:
    """Find the best ranked database in the first Kodi database folder with a match."""
    for db_path in get_kodi_database_paths():
        if db_path.exists():
            newest = max(db_path.glob(pattern), key=_database_rank, default=None)
            if newest:
                logger.debug("Auto-detected database: %s (from %s)", newest, db_path)
                return newest
            logger.debug("No match for %s in %s", pattern, db_path)
        else:
            logger.debug("DB search path does not exist: %s", db_path)
    logger.debug("No database found matching %s", pattern)
    return None


def _substitute_path(path: str, path_subs: list) -> str:
    """Substitute the first listed folder that contains the path, ignoring case and slash style."""
    path_norm = path.replace('\\', '/').lower()
    for sub_from, sub_to in path_subs:
        if not sub_from:
            continue
        folder = sub_from.rstrip('/\\')
        folder_norm = folder.replace('\\', '/').lower()
        if path_norm == folder_norm or path_norm.startswith(folder_norm + '/'):
            return sub_to.rstrip('/\\') + path[len(folder):]
    return path


def convert_path_for_access(path: str, path_subs: Optional[list] = None,
                            _log=None) -> str:
    """Convert a Kodi path to a filesystem path, after any user substitution."""
    _log = _log or logger
    if not path:
        return path

    original = path
    path = _substitute_path(path, path_subs or [])
    if path != original:
        _log.debug("Path sub applied: %s -> %s", original, path)

    if path.lower().startswith('smb://'):
        converted = '\\\\' + path[len('smb://'):].replace('/', '\\')
        _log.debug("SMB to UNC converted: %s -> %s", path, converted)
        return converted

    if platform.system() == "Windows":
        return path

    is_wsl = "microsoft" in platform.uname().release.lower()

    if path.startswith('\\\\'):
        converted = path.replace('\\', '/')
        _log.debug("UNC path converted: %s -> %s", path, converted)
        return converted

    if is_wsl and len(path) >= 2 and path[1] == ':':
        drive = path[0].lower()
        if 'a' <= drive <= 'z':
            converted = f"/mnt/{drive}" + path[2:].replace('\\', '/')
            _log.debug("WSL drive path converted: %s -> %s", path, converted)
            return converted

    return path.replace('\\', '/')


def _split_path(path: str) -> Tuple[str, str]:
    """Split a Kodi path into its parent folder, with trailing slash, and its last name."""
    path = path.rstrip('/\\')
    cut = max(path.rfind('/'), path.rfind('\\')) + 1
    return path[:cut], path[cut:]


def _resolve_bluray(folder: str, filename: str) -> Tuple[str, str]:
    """Resolve a bluray:// folder to the disc's index file or ISO, other folders stay as is."""
    if not folder.lower().startswith('bluray://'):
        return folder, filename
    disc = urllib.parse.unquote(folder[len('bluray://'):].split('/', 1)[0])
    if disc.lower().startswith('udf://'):
        return _split_path(urllib.parse.unquote(disc[len('udf://'):].split('/', 1)[0]))
    return f"{disc}BDMV/", "index.bdmv"


_STACK_PARTS = (
    re.compile(r"[ _.-]*(?:cd|dvd|p(?:ar)?t|dis[ck]|file)[ _.-]*\d+"),
    re.compile(r"[ _.-]*(?:cd|dvd|p(?:ar)?t|dis[ck])[ _.-]*[a-h]"),
    re.compile(r"[ _.-]*[a-h]"),
)


def _stack_title(first: str, second: str) -> str:
    """Title two stack parts share once the mark that differs is cut, or the first part's name."""
    for pattern in _STACK_PARTS:
        for mark in pattern.finditer(first):
            other = pattern.match(second, mark.start())
            if other and other.group() != mark.group():
                title = first[:mark.start()] + first[mark.end():]
                if title == second[:other.start()] + second[other.end():]:
                    return title
    return first


def _fold_name(name: str) -> str:
    """Fold a file name's case and accent encoding, which can differ between systems."""
    return unicodedata.normalize('NFC', name).lower()


def _nfo_names(filename: str) -> Set[str]:
    """Folded NFO names that fit a video file, or a stack's first part and its title."""
    names = [filename]
    if filename.lower().startswith('stack://'):
        names = [_split_path(part.replace(',,', ','))[1] for part in filename.split(' , ')[:2]]
    stems = [os.path.splitext(_fold_name(name))[0] for name in names]
    return {f"{stems[0]}.nfo", f"{_stack_title(stems[0], stems[-1])}.nfo"}


class NfoFinder:
    """NFO lookup by Kodi's naming rules, listing each media folder once."""

    def __init__(self, path_subs: Optional[list], log: logging.Logger):
        self._path_subs = path_subs
        self._log = log
        self._folders: Dict[str, Set[str]] = {}
        self.unopened = 0

    def _nfos_in(self, folder: str) -> Set[str]:
        """Folded names of the NFO files in a folder, counting folders that can't be opened."""
        if folder not in self._folders:
            converted = convert_path_for_access(folder, self._path_subs, _log=self._log)
            try:
                names = {_fold_name(name) for name in os.listdir(converted)}
            except OSError:
                self._log.debug("NFO check: directory not found: %s", converted)
                self.unopened += 1
                names = set()
            self._folders[folder] = {name for name in names if name.endswith('.nfo')}
        return self._folders[folder]

    def movie_has_nfo(self, folder: str, filename: str, only_movie: bool) -> bool:
        """True when a movie has its own NFO, or the only NFO of its disc or unshared folder."""
        nfos = self._nfos_in(folder)
        found = bool(nfos & (_nfo_names(filename) | {'movie.nfo'}))
        found = found or (only_movie and len(nfos) == 1)
        parent, name = _split_path(folder)
        if not found and name.lower() in ('video_ts', 'bdmv'):
            found = len(self._nfos_in(parent)) == 1
        if not found:
            self._log.debug("NFO check: NFO for %s not found in %s", filename, folder)
        return found

    def show_has_nfo(self, folder: str) -> bool:
        """True when a TV show folder holds tvshow.nfo."""
        found = 'tvshow.nfo' in self._nfos_in(folder)
        if not found:
            self._log.debug("NFO check: tvshow.nfo not found in %s", folder)
        return found

    def episode_has_nfo(self, folder: str, filename: str) -> bool:
        """True when an episode has an NFO named after its file."""
        folder, filename = _resolve_bluray(folder, filename)
        found = bool(self._nfos_in(folder) & _nfo_names(filename))
        if not found:
            self._log.debug("NFO check: NFO for %s not found in %s", filename, folder)
        return found


def normalize_url_for_texture(url: str) -> str:
    """Convert artwork URL to texture database storage format."""
    if url.startswith('image://'):
        return url
    encoded = urllib.parse.quote(url, safe='')
    return f'image://{encoded}/'


_SQLITE_VAR_LIMIT = 900  # Conservative limit below SQLite's default 999


def _chunked(items: list, size: int):
    """Yield successive chunks of items."""
    for i in range(0, len(items), size):
        yield items[i:i + size]


_VALID_TABLE_COLUMNS = {
    ("movie", "idMovie"),
    ("sets", "idSet"),
    ("tvshow", "idShow"),
    ("seasons", "idSeason"),
    ("episode", "idEpisode"),
    ("musicvideo", "idMVideo"),
    ("actor", "actor_id"),
    ("artist", "idArtist"),
    ("album", "idAlbum"),
}


def query_all_ids(video_db: Path, table: str, id_column: str) -> List[int]:
    """Get all IDs from a table."""
    if (table, id_column) not in _VALID_TABLE_COLUMNS:
        raise ValueError(f"Invalid table/column: {table}.{id_column}")
    conn = sqlite3.connect(str(video_db))
    try:
        cursor = conn.cursor()
        cursor.execute(f"SELECT {id_column} FROM {table}")
        ids = [row[0] for row in cursor.fetchall()]
        logger.debug("query_all_ids: %s.%s returned %d rows", table, id_column, len(ids))
        return ids
    finally:
        conn.close()


def query_local_artwork(video_db: Path, media_type: str, media_ids: List[int]) -> List[Tuple[int, str, str]]:
    """Get local artwork URLs for specified media items."""
    if not media_ids:
        return []

    conn = sqlite3.connect(str(video_db))
    try:
        cursor = conn.cursor()
        rows: List[Tuple[int, str, str]] = []
        for chunk in _chunked(list(media_ids), _SQLITE_VAR_LIMIT):
            placeholders = ','.join('?' * len(chunk))
            cursor.execute(f"""
                SELECT media_id, type, url
                FROM art
                WHERE media_type = ?
                  AND media_id IN ({placeholders})
                  AND url NOT LIKE 'http%'
                  AND url NOT LIKE 'image://%'
            """, [media_type] + chunk)
            rows.extend(cursor.fetchall())
        logger.debug("query_local_artwork: %s with %d IDs returned %d entries",
                     media_type, len(media_ids), len(rows))
        return rows
    finally:
        conn.close()


def _has_table(video_db: Path, table_name: str) -> bool:
    """Check if a table exists in the database."""
    conn = sqlite3.connect(str(video_db))
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,)
        )
        return cursor.fetchone() is not None
    finally:
        conn.close()


def query_videoversion_artwork(video_db: Path, movie_ids: List[int]) -> Tuple[List[Tuple[int, str, str]], int]:
    """Get local artwork for non-default movie versions.

    Returns (artwork_rows, version_count) where artwork_rows are
    (media_id, art_type, url) tuples using videoversion's idFile as media_id,
    and version_count is the number of non-default versions found.
    """
    if not movie_ids or not _has_table(video_db, "videoversion"):
        return [], 0

    conn = sqlite3.connect(str(video_db))
    try:
        cursor = conn.cursor()
        version_file_ids: List[int] = []
        for chunk in _chunked(list(movie_ids), _SQLITE_VAR_LIMIT):
            placeholders = ','.join('?' * len(chunk))
            # Non-default versions: idFile != movie.idFile
            cursor.execute(f"""
                SELECT vv.idFile
                FROM videoversion vv
                JOIN movie m ON vv.idMedia = m.idMovie
                WHERE vv.media_type = 'movie'
                  AND vv.idFile != m.idFile
                  AND vv.idMedia IN ({placeholders})
            """, chunk)
            version_file_ids.extend(row[0] for row in cursor.fetchall())

        if not version_file_ids:
            return [], 0

        rows: List[Tuple[int, str, str]] = []
        for chunk in _chunked(version_file_ids, _SQLITE_VAR_LIMIT):
            placeholders = ','.join('?' * len(chunk))
            cursor.execute(f"""
                SELECT media_id, type, url
                FROM art
                WHERE media_type = 'videoversion'
                  AND media_id IN ({placeholders})
                  AND url NOT LIKE 'http%'
                  AND url NOT LIKE 'image://%'
            """, chunk)
            rows.extend(cursor.fetchall())

        logger.debug("query_videoversion_artwork: %d versions, %d local art entries",
                     len(version_file_ids), len(rows))
        return rows, len(version_file_ids)
    finally:
        conn.close()


def get_movies_with_nfo(video_db: Path, finder: NfoFinder, progress_callback=None) -> List[int]:
    """Get IDs of movies Kodi would find an NFO for."""
    conn = sqlite3.connect(str(video_db))
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT m.idMovie, p.strPath, f.strFilename
            FROM movie m
            JOIN files f ON m.idFile = f.idFile
            JOIN path p ON f.idPath = p.idPath
        """)

        result = []
        rows = [(movie_id, _resolve_bluray(folder, name)) for movie_id, folder, name in cursor]
        total = len(rows)
        movies_in_folder = Counter(folder for _, (folder, _) in rows)

        for i, (movie_id, (folder, filename)) in enumerate(rows):
            if finder.movie_has_nfo(folder, filename, movies_in_folder[folder] == 1):
                result.append(movie_id)
            if progress_callback and i % 100 == 0:
                progress_callback(i, total, f"Scanning movies for NFOs... ({i}/{total})")

        logger.debug("get_movies_with_nfo: %d/%d movies have NFO files", len(result), total)
        return result
    finally:
        conn.close()


def get_tvshows_with_nfo(video_db: Path, finder: NfoFinder, progress_callback=None) -> List[int]:
    """Get IDs of TV shows with a tvshow.nfo in any of their folders."""
    conn = sqlite3.connect(str(video_db))
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT ts.idShow, ts.c00, p.strPath
            FROM tvshow ts
            JOIN tvshowlinkpath tsl ON ts.idShow = tsl.idShow
            JOIN path p ON tsl.idPath = p.idPath
        """)

        result = []
        skipped = []
        rows = cursor.fetchall()
        total = len(rows)

        for i, (show_id, show_name, folder_path) in enumerate(rows):
            if finder.show_has_nfo(folder_path):
                result.append(show_id)
            else:
                skipped.append(show_name or f"id={show_id}")
            if progress_callback and i % 50 == 0:
                progress_callback(i, total, f"Scanning TV shows for NFOs... ({i}/{total})")

        logger.debug("get_tvshows_with_nfo: %d/%d show folders have tvshow.nfo",
                     len(result), total)
        if skipped:
            logger_tvshows.debug("TV show folders without tvshow.nfo: %s", ", ".join(skipped))
        return list(dict.fromkeys(result))
    finally:
        conn.close()


def get_seasons_for_shows(video_db: Path, show_ids: List[int]) -> List[int]:
    """Get season IDs for specified TV shows."""
    if not show_ids:
        return []

    conn = sqlite3.connect(str(video_db))
    try:
        cursor = conn.cursor()
        result = []
        for chunk in _chunked(list(show_ids), _SQLITE_VAR_LIMIT):
            placeholders = ','.join('?' * len(chunk))
            cursor.execute(f"SELECT idSeason FROM seasons WHERE idShow IN ({placeholders})", chunk)
            result.extend(row[0] for row in cursor.fetchall())
        return result
    finally:
        conn.close()


def get_episodes_with_nfo(video_db: Path, finder: NfoFinder, show_ids: Optional[List[int]] = None,
                          progress_callback=None) -> List[int]:
    """Get IDs of episodes that have their own NFO file, in every show or only those listed."""
    conn = sqlite3.connect(str(video_db))
    try:
        cursor = conn.cursor()

        if show_ids is not None:
            rows = []
            for chunk in _chunked(list(show_ids), _SQLITE_VAR_LIMIT):
                placeholders = ','.join('?' * len(chunk))
                cursor.execute(f"""
                    SELECT e.idEpisode, p.strPath, f.strFilename
                    FROM episode e
                    JOIN files f ON e.idFile = f.idFile
                    JOIN path p ON f.idPath = p.idPath
                    WHERE e.idShow IN ({placeholders})
                """, chunk)
                rows.extend(cursor.fetchall())
        else:
            cursor.execute("""
                SELECT e.idEpisode, p.strPath, f.strFilename
                FROM episode e
                JOIN files f ON e.idFile = f.idFile
                JOIN path p ON f.idPath = p.idPath
            """)
            rows = cursor.fetchall()

        result = []
        total = len(rows)

        for i, (episode_id, folder_path, filename) in enumerate(rows):
            if finder.episode_has_nfo(folder_path, filename):
                result.append(episode_id)
            if progress_callback and i % 200 == 0:
                progress_callback(i, total, f"Scanning episodes for NFOs... ({i}/{total})")

        logger.debug("get_episodes_with_nfo: %d/%d episodes have NFO files", len(result), total)
        return result
    finally:
        conn.close()


def load_texture_cache(texture_db: Path) -> dict:
    """Load all textures from texture database."""
    conn = sqlite3.connect(str(texture_db))
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id, url, lasthashcheck FROM texture")
        cache = {row[1]: (row[0], row[2]) for row in cursor.fetchall()}
        logger.debug("Loaded %d textures from cache", len(cache))
        return cache
    finally:
        conn.close()


def find_textures_to_update(
    texture_cache: dict,
    artwork_urls: List[Tuple[int, str, str]],
    seen_urls: Set[str],
    detail_logger=None
) -> Tuple[List[Tuple[int, str, str]], int, int]:
    """Find textures that need lasthashcheck updated, recording each URL so later calls skip it."""
    _log = detail_logger or logger

    textures_to_update = []
    already_future = 0
    not_cached_urls = []

    for _, _, url in artwork_urls:
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        texture_url = normalize_url_for_texture(url)

        match = texture_cache.get(texture_url) or texture_cache.get(url)
        if match:
            texture_id, current_hashcheck = match
            if current_hashcheck and current_hashcheck >= FUTURE_DATE:
                already_future += 1
            else:
                textures_to_update.append((texture_id, url, current_hashcheck))
        else:
            not_cached_urls.append(url)

    logger.debug("Texture matching: %d to update, %d already future, %d not cached "
                 "(from %d artwork)",
                 len(textures_to_update), already_future, len(not_cached_urls),
                 len(artwork_urls))
    for url in not_cached_urls:
        _log.debug("Skipped (texture not cached in Kodi): %s", url)
    return textures_to_update, len(not_cached_urls), already_future


def find_actor_folder_textures(
    texture_cache: dict,
    seen_urls: Set[str],
    detail_logger=None
) -> Tuple[List[Tuple[int, str, str]], int]:
    """Find .actors textures that need lasthashcheck updated, minus artwork already scanned."""
    _log = detail_logger or logger
    to_update = []
    already_future = 0

    for url, (texture_id, hashcheck) in texture_cache.items():
        if url in seen_urls:
            continue
        if '\\.actors\\' not in url and '/.actors/' not in url:
            continue
        if hashcheck and hashcheck >= FUTURE_DATE:
            already_future += 1
        else:
            to_update.append((texture_id, url, hashcheck))

    logger.debug("Actor folder scan: %d to update, %d already future",
                 len(to_update), already_future)
    for tid, url, hashcheck in to_update:
        _log.debug("Actor folder texture: [%d] %s (current: %s)",
                   tid, url, hashcheck or "NULL")

    return to_update, already_future


def check_database_writable(texture_db: Path):
    """Check that a write to the texture database can start, raising an error if not."""
    conn = sqlite3.connect(str(texture_db), timeout=1.0)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.rollback()
    except sqlite3.OperationalError as e:
        raise RuntimeError(
            f"Can't write to the texture database, {e}: {texture_db}\n"
            "Close Kodi and try again."
        ) from e
    finally:
        conn.close()


def apply_updates(texture_db: Path, textures: List[Tuple[int, str, str]]) -> int:
    """Apply lasthashcheck updates to texture database."""
    logger.info("Applying updates to %d textures in %s", len(textures), texture_db)
    check_database_writable(texture_db)

    conn = sqlite3.connect(str(texture_db))
    try:
        cursor = conn.cursor()
        for texture_id, _, _ in textures:
            cursor.execute(
                "UPDATE texture SET lasthashcheck = ? WHERE id = ?",
                (FUTURE_DATE, texture_id)
            )
        conn.commit()
        logger.info("Successfully updated %d textures", len(textures))
        return len(textures)
    finally:
        conn.close()


def reset_textures(texture_db: Path) -> int:
    """Reset all textures this tool updated, making Kodi check each one when next shown."""
    check_database_writable(texture_db)
    # the age Kodi's own InvalidateCachedTexture sets
    recheck_date = (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")

    conn = sqlite3.connect(str(texture_db))
    try:
        count = conn.execute("UPDATE texture SET lasthashcheck = ? WHERE lasthashcheck = ?",
                             (recheck_date, FUTURE_DATE)).rowcount
        conn.commit()
        logger.info("Reset %d textures in %s", count, texture_db)
        return count
    finally:
        conn.close()


@dataclass
class ScanResult:
    """Results from scanning for artwork to update."""
    movie_count: int = 0
    videoversion_count: int = 0
    set_count: int = 0
    tvshow_count: int = 0
    season_count: int = 0
    episode_count: int = 0
    musicvideo_count: int = 0
    actor_count: int = 0
    artist_count: int = 0
    album_count: int = 0
    artwork_count: int = 0
    textures_to_update: List[Tuple[int, str, str]] = field(default_factory=list)
    not_cached: int = 0
    already_future: int = 0
    unopened_folders: int = 0


def _log_totals(result: ScanResult, log):
    """Log what a scan found to update, and any media folders it could not open."""
    if result.textures_to_update:
        log(f"\nTotal textures to update: {len(result.textures_to_update)}")
        log(f"Total already up to date: {result.already_future}")
        log(f"Total not cached: {result.not_cached}")
    if result.unopened_folders:
        log(f"\nWARNING: Could not open {result.unopened_folders} media folders, "
            "artwork that needs their NFO files was skipped.")
        log("Check that the drive or share is connected, or add a path substitution for it.")


def nothing_to_update_message(result: ScanResult) -> str:
    """Message for a scan with nothing to update, saying why."""
    if result.unopened_folders:
        return "Nothing to update in the folders that could be opened."
    if result.already_future:
        return "All textures already up to date. Nothing to do."
    return "No cached local artwork found for these settings."


def scan_for_updates(video_db: Optional[Path], texture_db: Path, settings: Settings,
                     log_callback=None, progress_callback=None,
                     music_db: Optional[Path] = None) -> ScanResult:
    """Scan databases for textures of enabled media types that need lasthashcheck updated."""
    result = ScanResult()
    movie_nfos = NfoFinder(settings.path_substitutions, logger_movies)
    tvshow_nfos = NfoFinder(settings.path_substitutions, logger_tvshows)

    def log(msg):
        if log_callback:
            log_callback(msg)

    texture_cache = load_texture_cache(texture_db)
    all_textures: List[Tuple[int, str, str]] = []
    seen_urls: Set[str] = set()
    total_not_cached = 0
    total_already_future = 0

    movies_artwork: List[Tuple[int, str, str]] = []

    if settings.include_movies and video_db:
        log("Scanning movies...")
        if settings.update_all_local:
            movie_ids = query_all_ids(video_db, "movie", "idMovie")
            log(f"  Found {len(movie_ids)} movies (all)")
        else:
            movie_ids = get_movies_with_nfo(video_db, movie_nfos, progress_callback)
            log(f"  Found {len(movie_ids)} movies with NFO files")

        result.movie_count = len(movie_ids)
        if movie_ids:
            artwork = query_local_artwork(video_db, "movie", movie_ids)
            log(f"  Found {len(artwork)} local movie artwork entries")
            movies_artwork.extend(artwork)

            vv_artwork, vv_count = query_videoversion_artwork(video_db, movie_ids)
            if vv_count:
                result.videoversion_count = vv_count
                log(f"  Found {vv_count} video versions with {len(vv_artwork)} local artwork entries")
                movies_artwork.extend(vv_artwork)

    if settings.include_sets and video_db:
        log("\nScanning movie sets...")
        set_ids = query_all_ids(video_db, "sets", "idSet")
        log(f"  Found {len(set_ids)} sets")

        result.set_count = len(set_ids)
        if set_ids:
            artwork = query_local_artwork(video_db, "set", set_ids)
            log(f"  Found {len(artwork)} local set artwork entries")
            movies_artwork.extend(artwork)

    if settings.include_musicvideos and video_db:
        log("\nScanning music videos...")
        musicvideo_ids = query_all_ids(video_db, "musicvideo", "idMVideo")
        log(f"  Found {len(musicvideo_ids)} music videos")

        result.musicvideo_count = len(musicvideo_ids)
        if musicvideo_ids:
            artwork = query_local_artwork(video_db, "musicvideo", musicvideo_ids)
            log(f"  Found {len(artwork)} local music video artwork entries")
            movies_artwork.extend(artwork)

    if movies_artwork:
        log("\nMatching movie/set/musicvideo textures...")
        textures, nc, af = find_textures_to_update(texture_cache, movies_artwork, seen_urls,
                                                   logger_movies)
        all_textures.extend(textures)
        total_not_cached += nc
        total_already_future += af
        log(f"  Textures to update: {len(textures)}")
        log(f"  Already up to date: {af}")
        log(f"  Not cached: {nc}")

    tvshows_artwork: List[Tuple[int, str, str]] = []
    show_ids: List[int] = []

    if settings.include_tvshows and video_db:
        log("\nScanning TV shows...")

        if settings.update_all_local:
            show_ids = query_all_ids(video_db, "tvshow", "idShow")
            log(f"  Found {len(show_ids)} TV shows (all)")
        else:
            show_ids = get_tvshows_with_nfo(video_db, tvshow_nfos, progress_callback)
            log(f"  Found {len(show_ids)} TV shows with tvshow.nfo")

        result.tvshow_count = len(show_ids)
        if show_ids:
            artwork = query_local_artwork(video_db, "tvshow", show_ids)
            log(f"  Found {len(artwork)} local TV show artwork entries")
            tvshows_artwork.extend(artwork)

        if settings.include_seasons:
            log("\nScanning seasons...")
            if settings.update_all_local:
                season_ids = query_all_ids(video_db, "seasons", "idSeason")
                log(f"  Found {len(season_ids)} seasons (all)")
            else:
                season_ids = get_seasons_for_shows(video_db, show_ids)
                log(f"  Found {len(season_ids)} seasons for shows with tvshow.nfo")

            result.season_count = len(season_ids)
            if season_ids:
                artwork = query_local_artwork(video_db, "season", season_ids)
                log(f"  Found {len(artwork)} local season artwork entries")
                tvshows_artwork.extend(artwork)

        if settings.include_episodes:
            log("\nScanning episodes...")
            if settings.update_all_local:
                episode_ids = query_all_ids(video_db, "episode", "idEpisode")
                log(f"  Found {len(episode_ids)} episodes (all)")
            elif settings.tvshow_nfo_logic == "require_show_nfo":
                episode_ids = get_episodes_with_nfo(video_db, tvshow_nfos, show_ids,
                                                    progress_callback)
                log(f"  Found {len(episode_ids)} episodes with NFO (in shows with tvshow.nfo)")
            else:
                episode_ids = get_episodes_with_nfo(video_db, tvshow_nfos, None,
                                                    progress_callback)
                log(f"  Found {len(episode_ids)} episodes with NFO files")

            result.episode_count = len(episode_ids)
            if episode_ids:
                artwork = query_local_artwork(video_db, "episode", episode_ids)
                log(f"  Found {len(artwork)} local episode artwork entries")
                tvshows_artwork.extend(artwork)

    if tvshows_artwork:
        log("\nMatching TV show textures...")
        textures, nc, af = find_textures_to_update(texture_cache, tvshows_artwork, seen_urls,
                                                   logger_tvshows)
        all_textures.extend(textures)
        total_not_cached += nc
        total_already_future += af
        log(f"  Textures to update: {len(textures)}")
        log(f"  Already up to date: {af}")
        log(f"  Not cached: {nc}")

    actors_artwork: List[Tuple[int, str, str]] = []

    if settings.include_actors and video_db:
        log("\nScanning actors...")
        actor_ids = query_all_ids(video_db, "actor", "actor_id")
        log(f"  Found {len(actor_ids)} actors")

        result.actor_count = len(actor_ids)
        if actor_ids:
            artwork = query_local_artwork(video_db, "actor", actor_ids)
            log(f"  Found {len(artwork)} local actor artwork entries")
            actors_artwork.extend(artwork)

    if actors_artwork:
        log("\nMatching actor textures...")
        textures, nc, af = find_textures_to_update(texture_cache, actors_artwork, seen_urls,
                                                   logger_actors)
        all_textures.extend(textures)
        total_not_cached += nc
        total_already_future += af
        log(f"  Textures to update: {len(textures)}")
        log(f"  Already up to date: {af}")
        log(f"  Not cached: {nc}")

    if settings.include_actors:
        folder_textures, folder_future = find_actor_folder_textures(
            texture_cache, seen_urls, logger_actors)
        if folder_textures or folder_future:
            all_textures.extend(folder_textures)
            total_already_future += folder_future
            log(f"\nActor folder thumbnails to update: {len(folder_textures)}")
            log(f"Actor folder thumbnails up to date: {folder_future}")

    music_artwork: List[Tuple[int, str, str]] = []

    if settings.include_music_artists and music_db:
        log("\nScanning music artists...")
        artist_ids = query_all_ids(music_db, "artist", "idArtist")
        log(f"  Found {len(artist_ids)} artists")

        result.artist_count = len(artist_ids)
        if artist_ids:
            artwork = query_local_artwork(music_db, "artist", artist_ids)
            log(f"  Found {len(artwork)} local artist artwork entries")
            music_artwork.extend(artwork)

    if settings.include_music_albums and music_db:
        log("\nScanning music albums...")
        album_ids = query_all_ids(music_db, "album", "idAlbum")
        log(f"  Found {len(album_ids)} albums")

        result.album_count = len(album_ids)
        if album_ids:
            artwork = query_local_artwork(music_db, "album", album_ids)
            log(f"  Found {len(artwork)} local album artwork entries")
            music_artwork.extend(artwork)

    if music_artwork:
        log("\nMatching music textures...")
        textures, nc, af = find_textures_to_update(texture_cache, music_artwork, seen_urls,
                                                   logger_music)
        all_textures.extend(textures)
        total_not_cached += nc
        total_already_future += af
        log(f"  Textures to update: {len(textures)}")
        log(f"  Already up to date: {af}")
        log(f"  Not cached: {nc}")

    # Aggregate
    total_artwork = len(movies_artwork) + len(tvshows_artwork) + len(actors_artwork) + len(music_artwork)
    result.artwork_count = total_artwork
    result.textures_to_update = all_textures
    result.not_cached = total_not_cached
    result.already_future = total_already_future
    result.unopened_folders = movie_nfos.unopened + tvshow_nfos.unopened
    _log_totals(result, log)

    return result


def run_cli(video_db: Optional[Path], texture_db: Path, settings: Settings,
            apply: bool = False, music_db: Optional[Path] = None) -> int:
    """Run in command-line mode, a dry run by default that only previews the updates."""
    logger.info("CLI mode started (apply=%s)", apply)
    logger.info("Video DB: %s | Texture DB: %s | Music DB: %s", video_db, texture_db, music_db)
    logger.info("Settings: movies=%s sets=%s tvshows=%s seasons=%s episodes=%s "
                "musicvideos=%s actors=%s music_artists=%s music_albums=%s nfo_logic=%s all_local=%s",
                settings.include_movies, settings.include_sets,
                settings.include_tvshows, settings.include_seasons,
                settings.include_episodes, settings.include_musicvideos,
                settings.include_actors,
                settings.include_music_artists, settings.include_music_albums,
                settings.tvshow_nfo_logic, settings.update_all_local)
    if settings.path_substitutions:
        for sub_from, sub_to in settings.path_substitutions:
            logger.info("Path sub: %s -> %s", sub_from, sub_to)
    print(f"Spinless v{__version__}")
    print("=" * 50)
    print()

    if not apply:
        print("DRY RUN - No changes will be made")
        print("Use --apply to actually update the database")
        print()

    if video_db:
        print(f"Video DB:   {video_db}")
    if music_db:
        print(f"Music DB:   {music_db}")
    print(f"Texture DB: {texture_db}")
    print()

    print("Settings:")
    print(f"  Movies: {'Yes' if settings.include_movies else 'No'}")
    print(f"  Movie Sets: {'Yes' if settings.include_sets else 'No'}")
    print(f"  TV Shows: {'Yes' if settings.include_tvshows else 'No'}")
    if settings.include_tvshows:
        print(f"    Seasons: {'Yes' if settings.include_seasons else 'No'}")
        print(f"    Episodes: {'Yes' if settings.include_episodes else 'No'}")
        print(f"    NFO Logic: {settings.tvshow_nfo_logic}")
    print(f"  Music Videos: {'Yes' if settings.include_musicvideos else 'No'}")
    print(f"  Actors: {'Yes' if settings.include_actors else 'No'}")
    print(f"  Music Artists: {'Yes' if settings.include_music_artists else 'No'}")
    print(f"  Music Albums: {'Yes' if settings.include_music_albums else 'No'}")
    print(f"  Update All Local: {'Yes' if settings.update_all_local else 'No (NFO only)'}")
    if settings.path_substitutions:
        print("  Path Substitutions:")
        for sub_from, sub_to in settings.path_substitutions:
            print(f"    {sub_from} -> {sub_to}")
    print()

    def cli_log(msg):
        print(msg)
        if msg.strip():
            logger.info(msg.strip())

    result = scan_for_updates(video_db, texture_db, settings, log_callback=cli_log,
                              music_db=music_db)
    print()

    if not result.textures_to_update:
        print(nothing_to_update_message(result))
        return 0

    print("Preview (first 10):")
    for texture_id, url, current in result.textures_to_update[:10]:
        short_url = url if len(url) < 50 else "..." + url[-47:]
        print(f"  [{texture_id}] {short_url}")
        print(f"       {current or 'NULL'} -> {FUTURE_DATE}")

    if len(result.textures_to_update) > 10:
        print(f"  ... and {len(result.textures_to_update) - 10} more")
    print()

    if apply:
        print("Applying updates...")
        count = apply_updates(texture_db, result.textures_to_update)
        logger.info("CLI apply complete: %d textures updated", count)
        print(f"  Updated {count} textures")
        print()
        print("Done!")
    else:
        print("=" * 50)
        print("DRY RUN COMPLETE - No changes made")
        print("Run with --apply to update the database")
        print("=" * 50)

    return len(result.textures_to_update)


def run_reset(texture_db: Path, apply: bool):
    """Run a reset in command-line mode, only counting the textures in a dry run."""
    frozen = sum(date == FUTURE_DATE for _, date in load_texture_cache(texture_db).values())
    print(f"Spinless v{__version__}")
    print(f"Texture DB: {texture_db}")
    print(f"Textures updated by Spinless: {frozen}")
    print()
    if apply:
        print(f"Reset {reset_textures(texture_db)} textures. Kodi checks each one when next shown.")
    else:
        print("DRY RUN - No changes made")
        print("Run with --reset --apply to reset them")


class SpinlessApp:
    """Tkinter GUI application."""

    def __init__(self, root, video_db: Optional[Path], texture_db: Optional[Path],
                 settings: Settings, music_db: Optional[Path] = None):
        import tkinter as tk
        from tkinter import ttk, scrolledtext

        self.tk = tk
        self.ttk = ttk
        self.filedialog = None
        self.messagebox = None

        self.root = root
        self.root.title(f"Spinless v{__version__}")
        self.root.geometry("800x830")
        self.root.resizable(True, True)

        self.settings = settings
        self.video_db_path = tk.StringVar(value=str(video_db) if video_db else "")
        self.texture_db_path = tk.StringVar(value=str(texture_db) if texture_db else "")
        self.music_db_path = tk.StringVar(value=str(music_db) if music_db else "")
        self.textures_to_update: List[Tuple[int, str, str]] = []
        self.scanned_texture_db = Path()

        self.include_movies = tk.BooleanVar(value=settings.include_movies)
        self.include_sets = tk.BooleanVar(value=settings.include_sets)
        self.include_tvshows = tk.BooleanVar(value=settings.include_tvshows)
        self.include_seasons = tk.BooleanVar(value=settings.include_seasons)
        self.include_episodes = tk.BooleanVar(value=settings.include_episodes)
        self.include_musicvideos = tk.BooleanVar(value=settings.include_musicvideos)
        self.include_actors = tk.BooleanVar(value=settings.include_actors)
        self.include_music_artists = tk.BooleanVar(value=settings.include_music_artists)
        self.include_music_albums = tk.BooleanVar(value=settings.include_music_albums)
        self.tvshow_nfo_logic = tk.StringVar(value=settings.tvshow_nfo_logic)
        self.update_all_local = tk.BooleanVar(value=settings.update_all_local)

        self._create_widgets(scrolledtext)
        self._update_tvshow_state()

    def _get_filedialog(self):
        if self.filedialog is None:
            from tkinter import filedialog
            self.filedialog = filedialog
        return self.filedialog

    def _get_messagebox(self):
        if self.messagebox is None:
            from tkinter import messagebox
            self.messagebox = messagebox
        return self.messagebox

    def _create_widgets(self, scrolledtext):
        tk, ttk = self.tk, self.ttk

        main = ttk.Frame(self.root, padding="10")
        main.grid(row=0, column=0, sticky="nsew")
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(0, weight=1)
        main.columnconfigure(1, weight=1)

        row = 0

        # Info
        info = ttk.Label(main, text=(
            "Prevents Kodi from spinning up drives during library browsing by updating\n"
            "lasthashcheck for local artwork textures."
        ), wraplength=750, justify="left")
        info.grid(row=row, column=0, columnspan=2, sticky="w", pady=(0, 10))
        row += 1

        # Database paths
        ttk.Label(main, text="Video Database:").grid(row=row, column=0, sticky="w", pady=3)
        vf = ttk.Frame(main)
        vf.grid(row=row, column=1, sticky="ew", pady=3)
        vf.columnconfigure(0, weight=1)
        ttk.Entry(vf, textvariable=self.video_db_path, width=70).grid(row=0, column=0, sticky="ew")
        ttk.Button(vf, text="Browse", command=self._browse_video).grid(row=0, column=1, padx=(5, 0))
        row += 1

        ttk.Label(main, text="Music Database:").grid(row=row, column=0, sticky="w", pady=3)
        mf = ttk.Frame(main)
        mf.grid(row=row, column=1, sticky="ew", pady=3)
        mf.columnconfigure(0, weight=1)
        ttk.Entry(mf, textvariable=self.music_db_path, width=70).grid(row=0, column=0, sticky="ew")
        ttk.Button(mf, text="Browse", command=self._browse_music).grid(row=0, column=1, padx=(5, 0))
        row += 1

        ttk.Label(main, text="Texture Database:").grid(row=row, column=0, sticky="w", pady=3)
        tf = ttk.Frame(main)
        tf.grid(row=row, column=1, sticky="ew", pady=3)
        tf.columnconfigure(0, weight=1)
        ttk.Entry(tf, textvariable=self.texture_db_path, width=70).grid(row=0, column=0, sticky="ew")
        ttk.Button(tf, text="Browse", command=self._browse_texture).grid(row=0, column=1, padx=(5, 0))
        row += 1

        # Separator
        ttk.Separator(main, orient="horizontal").grid(row=row, column=0, columnspan=2, sticky="ew", pady=10)
        row += 1

        # Settings Frame
        settings_frame = ttk.LabelFrame(main, text="Settings", padding="10")
        settings_frame.grid(row=row, column=0, columnspan=2, sticky="ew", pady=5)
        settings_frame.columnconfigure(1, weight=1)
        row += 1

        # Content Types
        ttk.Label(settings_frame, text="Content Types:").grid(row=0, column=0, sticky="w", pady=2)
        content_frame = ttk.Frame(settings_frame)
        content_frame.grid(row=0, column=1, sticky="w", pady=2)

        ttk.Checkbutton(content_frame, text="Movies", variable=self.include_movies).pack(side="left", padx=(0, 15))
        ttk.Checkbutton(content_frame, text="Sets", variable=self.include_sets).pack(side="left", padx=(0, 15))
        ttk.Checkbutton(content_frame, text="TV Shows", variable=self.include_tvshows,
                       command=self._update_tvshow_state).pack(side="left", padx=(0, 15))
        ttk.Checkbutton(content_frame, text="Music Videos", variable=self.include_musicvideos).pack(side="left", padx=(0, 15))
        ttk.Checkbutton(content_frame, text="Actors", variable=self.include_actors).pack(side="left")

        # Music Types
        ttk.Label(settings_frame, text="Music:").grid(row=1, column=0, sticky="w", pady=2)
        music_frame = ttk.Frame(settings_frame)
        music_frame.grid(row=1, column=1, sticky="w", pady=2)

        ttk.Checkbutton(music_frame, text="Artists", variable=self.include_music_artists).pack(side="left", padx=(0, 15))
        ttk.Checkbutton(music_frame, text="Albums", variable=self.include_music_albums).pack(side="left")

        # TV Show Options
        ttk.Label(settings_frame, text="TV Show Options:").grid(row=2, column=0, sticky="nw", pady=2)
        tv_frame = ttk.Frame(settings_frame)
        tv_frame.grid(row=2, column=1, sticky="w", pady=2)

        self.seasons_cb = ttk.Checkbutton(tv_frame, text="Include Seasons", variable=self.include_seasons)
        self.seasons_cb.pack(anchor="w")
        self.episodes_cb = ttk.Checkbutton(tv_frame, text="Include Episodes", variable=self.include_episodes)
        self.episodes_cb.pack(anchor="w")

        # NFO Logic
        ttk.Label(settings_frame, text="Episode NFO Logic:").grid(row=3, column=0, sticky="nw", pady=2)
        nfo_frame = ttk.Frame(settings_frame)
        nfo_frame.grid(row=3, column=1, sticky="w", pady=2)

        self.per_item_rb = ttk.Radiobutton(nfo_frame, text="Per-item (episode has own NFO)",
                                            variable=self.tvshow_nfo_logic, value="per_item")
        self.per_item_rb.pack(anchor="w")
        self.require_show_rb = ttk.Radiobutton(nfo_frame, text="Require show NFO (episode NFO + tvshow.nfo)",
                                                variable=self.tvshow_nfo_logic, value="require_show_nfo")
        self.require_show_rb.pack(anchor="w")

        # Advanced
        ttk.Separator(settings_frame, orient="horizontal").grid(row=4, column=0, columnspan=2, sticky="ew", pady=8)
        ttk.Label(settings_frame, text="Advanced:").grid(row=5, column=0, sticky="w", pady=2)
        ttk.Checkbutton(settings_frame, text="Update ALL local artwork (ignore NFO requirement)",
                       variable=self.update_all_local).grid(row=5, column=1, sticky="w", pady=2)

        # Path Substitutions
        path_frame = ttk.LabelFrame(main, text="Path Substitutions (optional)", padding="10")
        path_frame.grid(row=row, column=0, columnspan=2, sticky="ew", pady=5)
        path_frame.columnconfigure(0, weight=1)
        row += 1

        ttk.Label(path_frame, text="Map database paths to local paths when DB is on a remote machine",
                  foreground="gray").grid(row=0, column=0, sticky="w")

        self.path_sub_container = ttk.Frame(path_frame)
        self.path_sub_container.grid(row=1, column=0, sticky="ew")
        self.path_sub_container.columnconfigure(0, weight=1)

        self.path_sub_rows: list = []

        ttk.Button(path_frame, text="+ Add", width=8,
                   command=self._add_path_sub).grid(row=2, column=0, sticky="w", pady=(5, 0))

        for sub_from, sub_to in (self.settings.path_substitutions or []):
            self._add_path_sub(sub_from, sub_to)

        # Buttons
        bf = ttk.Frame(main)
        bf.grid(row=row, column=0, columnspan=2, pady=10)
        self.scan_btn = ttk.Button(bf, text="Scan (Dry Run)", command=self._scan)
        self.scan_btn.grid(row=0, column=0, padx=5)
        self.apply_btn = ttk.Button(bf, text="Apply Changes", command=self._apply, state="disabled")
        self.apply_btn.grid(row=0, column=1, padx=5)
        row += 1

        # Progress
        self.progress = ttk.Progressbar(main, mode="indeterminate")
        self.progress.grid(row=row, column=0, columnspan=2, sticky="ew", pady=5)
        row += 1

        self.status = tk.StringVar(value="Ready - Configure settings and click Scan")
        ttk.Label(main, textvariable=self.status).grid(row=row, column=0, columnspan=2, sticky="w")
        row += 1

        # Results
        ttk.Label(main, text="Results:").grid(row=row, column=0, columnspan=2, sticky="w", pady=(10, 5))
        row += 1
        self.results = scrolledtext.ScrolledText(main, height=14, font=("Consolas", 9))
        self.results.grid(row=row, column=0, columnspan=2, sticky="nsew", pady=5)
        main.rowconfigure(row, weight=1)

    def _add_path_sub(self, from_val="", to_val=""):
        """Add a path substitution row to the GUI."""
        tk, ttk = self.tk, self.ttk

        from_var = tk.StringVar(value=from_val)
        to_var = tk.StringVar(value=to_val)

        row_frame = ttk.Frame(self.path_sub_container)
        row_frame.pack(fill="x", pady=1)
        row_frame.columnconfigure(1, weight=1)
        row_frame.columnconfigure(4, weight=1)

        ttk.Label(row_frame, text="From:").grid(row=0, column=0, padx=(0, 3))
        ttk.Entry(row_frame, textvariable=from_var).grid(row=0, column=1, sticky="ew", padx=2)
        ttk.Label(row_frame, text="\u2192 To:").grid(row=0, column=3, padx=3)
        ttk.Entry(row_frame, textvariable=to_var).grid(row=0, column=4, sticky="ew", padx=2)

        entry = (from_var, to_var, row_frame)
        ttk.Button(row_frame, text="\u2715", width=3,
                   command=lambda e=entry: self._remove_path_sub(e)).grid(row=0, column=5, padx=(3, 0))

        self.path_sub_rows.append(entry)

    def _remove_path_sub(self, entry):
        """Remove a path substitution row from the GUI."""
        self.path_sub_rows.remove(entry)
        entry[2].destroy()

    def _update_tvshow_state(self):
        """Enable/disable TV show options based on checkbox."""
        state = "normal" if self.include_tvshows.get() else "disabled"
        self.seasons_cb.config(state=state)
        self.episodes_cb.config(state=state)
        self.per_item_rb.config(state=state)
        self.require_show_rb.config(state=state)

    def _browse_video(self):
        p = self._get_filedialog().askopenfilename(
            title="Select Video Database",
            filetypes=[("SQLite Database", "MyVideos*.db"), ("All", "*.*")]
        )
        if p:
            self.video_db_path.set(p)

    def _browse_music(self):
        p = self._get_filedialog().askopenfilename(
            title="Select Music Database",
            filetypes=[("SQLite Database", "MyMusic*.db"), ("All", "*.*")]
        )
        if p:
            self.music_db_path.set(p)

    def _browse_texture(self):
        p = self._get_filedialog().askopenfilename(
            title="Select Texture Database",
            filetypes=[("SQLite Database", "Textures*.db"), ("All", "*.*")]
        )
        if p:
            self.texture_db_path.set(p)

    def _log(self, msg):
        self.results.insert(self.tk.END, msg + "\n")
        self.results.see(self.tk.END)
        self.root.update_idletasks()
        if msg.strip():
            logger.info(msg.strip())

    def _clear_log(self):
        self.results.delete(1.0, self.tk.END)

    def _set_status(self, msg):
        self.status.set(msg)
        self.root.update_idletasks()

    def _set_buttons(self, scanning=False, can_apply=False):
        self.scan_btn.config(state="disabled" if scanning else "normal")
        self.apply_btn.config(state="normal" if can_apply and not scanning else "disabled")

    def _get_current_settings(self) -> Settings:
        """Get current settings from GUI."""
        return Settings(
            include_movies=self.include_movies.get(),
            include_sets=self.include_sets.get(),
            include_tvshows=self.include_tvshows.get(),
            include_seasons=self.include_seasons.get(),
            include_episodes=self.include_episodes.get(),
            include_musicvideos=self.include_musicvideos.get(),
            include_actors=self.include_actors.get(),
            include_music_artists=self.include_music_artists.get(),
            include_music_albums=self.include_music_albums.get(),
            tvshow_nfo_logic=self.tvshow_nfo_logic.get(),
            update_all_local=self.update_all_local.get(),
            path_substitutions=[[f.get(), t.get()] for f, t, _ in self.path_sub_rows
                                if f.get().strip()],
            video_db=self.video_db_path.get(),
            texture_db=self.texture_db_path.get(),
            music_db=self.music_db_path.get()
        )

    def _save_settings(self):
        """Save current settings."""
        self._get_current_settings().save()

    def _scan(self):
        """Scan in the background after checking the databases and saving the options."""
        video_db = self.video_db_path.get()
        texture_db = self.texture_db_path.get()
        music_db = self.music_db_path.get()
        messagebox = self._get_messagebox()

        wants_video = (self.include_movies.get() or self.include_sets.get()
                       or self.include_tvshows.get() or self.include_musicvideos.get()
                       or self.include_actors.get())
        wants_music = self.include_music_artists.get() or self.include_music_albums.get()

        if wants_video and (not video_db or not os.path.exists(video_db)):
            logger.error("GUI validation: Video database not found: %s", video_db)
            messagebox.showerror("Error", "Video database not found")
            return
        if wants_music and (not music_db or not os.path.exists(music_db)):
            logger.error("GUI validation: Music database not found: %s", music_db)
            messagebox.showerror("Error", "Music database not found")
            return
        if not texture_db or not os.path.exists(texture_db):
            logger.error("GUI validation: Texture database not found: %s", texture_db)
            messagebox.showerror("Error", "Texture database not found")
            return

        if not wants_video and not wants_music:
            logger.error("GUI validation: No content type selected")
            messagebox.showerror("Error", "Select at least one content type")
            return

        try:
            self._save_settings()
        except Exception as e:
            logger.exception("Failed to save settings")
            messagebox.showwarning("Warning", f"Could not save settings: {e}")

        self._set_buttons(scanning=True)
        self._clear_log()
        self.textures_to_update = []
        self.scanned_texture_db = Path(texture_db)
        self.progress.start()

        self._run_in_background(
            lambda: self._do_scan(
                Path(video_db) if video_db else None,
                self.scanned_texture_db,
                music_db=Path(music_db) if music_db else None
            ),
            self._scan_done
        )

    def _run_in_background(self, work, done):
        """Run a task in a thread, then hand its exception or None to a GUI thread callback."""
        import threading

        def worker():
            error = None
            try:
                work()
            except Exception as e:
                logger.exception("Background work failed")
                error = e
            self.root.after(0, lambda: done(error))

        threading.Thread(target=worker, daemon=True).start()

    def _scan_done(self, error: Optional[Exception]):
        """Show how a scan ended, and enable Apply when it found something to update."""
        self.progress.stop()
        can_apply = len(self.textures_to_update) > 0
        self._set_buttons(scanning=False, can_apply=can_apply)
        if error:
            self._log(f"\nERROR: {error}")
            self._set_status("Scan failed")
        else:
            self._set_status("Scan complete" if can_apply else "Nothing to update")

    def _do_scan(self, video_db: Optional[Path], texture_db: Path,
                 music_db: Optional[Path] = None):
        """Scan with the options on screen, log a preview and keep the found textures for Apply."""
        logger.info("GUI scan started: video_db=%s texture_db=%s music_db=%s",
                    video_db, texture_db, music_db)
        settings = self._get_current_settings()
        logger.info("Settings: movies=%s sets=%s tvshows=%s seasons=%s episodes=%s "
                    "musicvideos=%s actors=%s music_artists=%s music_albums=%s nfo_logic=%s all_local=%s",
                    settings.include_movies, settings.include_sets,
                    settings.include_tvshows, settings.include_seasons,
                    settings.include_episodes, settings.include_musicvideos,
                    settings.include_actors,
                    settings.include_music_artists, settings.include_music_albums,
                    settings.tvshow_nfo_logic, settings.update_all_local)
        if settings.path_substitutions:
            for sub_from, sub_to in settings.path_substitutions:
                logger.info("Path sub: %s -> %s", sub_from, sub_to)

        def log(msg):
            self.root.after(0, lambda m=msg: self._log(m))

        result = scan_for_updates(video_db, texture_db, settings, log_callback=log,
                                  music_db=music_db)

        if not result.textures_to_update:
            log(f"\n{nothing_to_update_message(result)}")
            return

        log("\nPreview (first 15):")
        for tid, url, cur in result.textures_to_update[:15]:
            short = url if len(url) < 55 else "..." + url[-52:]
            log(f"  [{tid}] {short}")
            log(f"       {cur or 'NULL'} -> {FUTURE_DATE}")

        if len(result.textures_to_update) > 15:
            log(f"  ... and {len(result.textures_to_update) - 15} more")

        log("\n" + "=" * 50)
        log("Summary:")
        if result.movie_count:
            log(f"  Movies: {result.movie_count}")
        if result.videoversion_count:
            log(f"  Video Versions: {result.videoversion_count}")
        if result.tvshow_count:
            log(f"  TV Shows: {result.tvshow_count}")
        if result.season_count:
            log(f"  Seasons: {result.season_count}")
        if result.episode_count:
            log(f"  Episodes: {result.episode_count}")
        if result.set_count:
            log(f"  Movie Sets: {result.set_count}")
        if result.musicvideo_count:
            log(f"  Music Videos: {result.musicvideo_count}")
        if result.actor_count:
            log(f"  Actors: {result.actor_count}")
        if result.artist_count:
            log(f"  Music Artists: {result.artist_count}")
        if result.album_count:
            log(f"  Music Albums: {result.album_count}")
        log(f"  Total artwork: {result.artwork_count}")
        log(f"  Textures to update: {len(result.textures_to_update)}")
        log("\nClick 'Apply Changes' to proceed")
        log("=" * 50)

        self.textures_to_update = result.textures_to_update

    def _apply(self):
        """Apply the last scan to the database it read, after the user confirms."""
        messagebox = self._get_messagebox()

        if not self.textures_to_update:
            return

        if not messagebox.askyesno(
            "Confirm",
            f"Update {len(self.textures_to_update)} textures in the scanned database?\n"
            f"{self.scanned_texture_db}\n\n"
            "Make sure Kodi is closed."
        ):
            return

        self._set_buttons(scanning=True)
        self.progress.start()

        self._run_in_background(
            lambda: apply_updates(self.scanned_texture_db, self.textures_to_update),
            self._apply_done
        )

    def _apply_done(self, error: Optional[Exception]):
        """Show how an apply ended, and clear the found textures unless it failed."""
        self.progress.stop()
        self._set_buttons(scanning=False, can_apply=error is not None)
        if error:
            self._log(f"\nERROR: {error}")
            self._set_status("Apply failed")
            self._get_messagebox().showerror("Error", str(error))
            return
        count = len(self.textures_to_update)
        self.textures_to_update = []
        self._log(f"\nUpdated {count} textures!")
        self._set_status("Done")
        self._get_messagebox().showinfo("Done", f"Updated {count} textures")


def run_gui(video_db: Optional[Path], texture_db: Optional[Path], settings: Settings,
            log_dir: Optional[Path] = None, music_db: Optional[Path] = None):
    """Run in GUI mode."""
    try:
        import tkinter as tk
    except ImportError:
        print("ERROR: tkinter not available.")
        print("On Linux, install with: sudo apt install python3-tk")
        print("Or run in CLI mode: python spinless.py --cli")
        sys.exit(1)

    root = tk.Tk()
    app = SpinlessApp(root, video_db, texture_db, settings, music_db=music_db)
    if log_dir:
        app._log(f"Log directory: {log_dir}")
    root.mainloop()


_TOGGLES = (
    ("movies", "include_movies", "movies"),
    ("sets", "include_sets", "movie sets"),
    ("tvshows", "include_tvshows", "TV shows"),
    ("seasons", "include_seasons", "seasons with TV shows"),
    ("episodes", "include_episodes", "episodes with TV shows"),
    ("actors", "include_actors", "actors"),
    ("musicvideos", "include_musicvideos", "music videos"),
    ("music-artists", "include_music_artists", "music artists"),
    ("music-albums", "include_music_albums", "music albums"),
    ("all-local", "update_all_local", "movies and TV shows without NFO files"),
)


def _add_toggles(parser: argparse.ArgumentParser):
    """Add an on and an off flag for each yes/no setting, unset when neither is given."""
    for flag, setting, label in _TOGGLES:
        parser.add_argument(f"--{flag}", dest=setting, action="store_true", default=None,
                            help=f"Include {label}")
        parser.add_argument(f"--no-{flag}", dest=setting, action="store_false", default=None,
                            help=f"Exclude {label}")


def _replace_unprintable():
    """Replace characters stdout can't encode with a placeholder in later output."""
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(errors="replace")


def _require_database(db_file: Optional[Path], kind: str, flag: str) -> Path:
    """Require a database file, exiting with an error when it is missing."""
    if not db_file or not db_file.exists():
        logger.error("%s database not found: %s", kind, db_file)
        print(f"ERROR: {kind} database not found. Use {flag} to specify path.")
        sys.exit(1)
    return db_file


def _require_media_databases(settings: Settings, video_db: Optional[Path],
                             music_db: Optional[Path]):
    """Require the databases enabled media types need, exiting with an error if one is missing."""
    if (settings.include_movies or settings.include_sets or settings.include_tvshows
            or settings.include_musicvideos or settings.include_actors):
        _require_database(video_db, "Video", "--video-db")
    if settings.include_music_artists or settings.include_music_albums:
        _require_database(music_db, "Music", "--music-db")


def main():
    """Run the GUI or CLI with the saved settings, overridden by any command-line options."""
    _replace_unprintable()
    parser = argparse.ArgumentParser(
        description="Prevent Kodi drive spinup by updating texture lasthashcheck dates.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s                     Launch GUI
  %(prog)s --cli               Dry run in terminal
  %(prog)s --cli --apply       Apply changes via terminal
  %(prog)s --cli --tvshows     Include TV shows
  %(prog)s --cli --all-local   Update all local artwork (ignore NFO)
  %(prog)s --cli --reset --apply  Undo all earlier updates
  %(prog)s --cli --music-artists --music-albums  Include music library
  %(prog)s --cli --path-sub "\\\\server\\share=D:\\Media"  Map remote paths to local

Options you leave out keep the choice last saved in the GUI. Without one, movies,
movie sets and actors are on and the rest is off; seasons and episodes come with
TV shows.
        """
    )
    parser.add_argument("--cli", action="store_true", help="Run in command-line mode (no GUI)")
    parser.add_argument("--apply", action="store_true", help="Apply changes (CLI mode only)")
    parser.add_argument("--reset", action="store_true",
                       help="Undo all earlier updates, with --apply (CLI mode only)")
    parser.add_argument("--video-db", type=Path, help="Path to MyVideos*.db")
    parser.add_argument("--music-db", type=Path, help="Path to MyMusic*.db")
    parser.add_argument("--texture-db", type=Path, help="Path to Textures*.db")

    _add_toggles(parser)
    parser.add_argument("--nfo-logic", choices=["per_item", "require_show_nfo"],
                       help="Episode NFO logic (default: per_item, or the saved choice)")
    parser.add_argument("--path-sub", action="append", default=[], metavar="FROM=TO",
                       help="Path substitution (repeatable). Example: --path-sub \"\\\\server\\share=D:\\Media\"")

    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    args = parser.parse_args()
    if args.reset and not args.cli:
        parser.error("--reset needs --cli")

    try:
        log_dir = setup_logging()
        logger.info("Spinless v%s started (platform=%s)", __version__, platform.system())
    except Exception as e:
        print(f"Warning: Could not set up log files: {e}", file=sys.stderr)
        log_dir = None

    settings = Settings.load()

    for _, setting, _ in _TOGGLES:
        if getattr(args, setting) is not None:
            setattr(settings, setting, getattr(args, setting))
    if args.nfo_logic:
        settings.tvshow_nfo_logic = args.nfo_logic

    if args.path_sub:
        subs = []
        for sub in args.path_sub:
            if '=' not in sub:
                print(f"ERROR: Invalid --path-sub format: {sub}")
                print("Expected: FROM=TO (e.g., \"\\\\server\\share=D:\\Media\")")
                sys.exit(1)
            from_path, to_path = sub.split('=', 1)
            subs.append([from_path, to_path])
        settings.path_substitutions = subs

    video_db = args.video_db or find_database("MyVideos*.db")
    music_db = args.music_db or find_database("MyMusic*.db")
    texture_db = args.texture_db or find_database("Textures*.db")

    if not args.cli:
        run_gui(video_db, texture_db, settings, log_dir=log_dir, music_db=music_db)
        return

    if log_dir:
        print(f"Log directory: {log_dir}\n")
    texture_db = _require_database(texture_db, "Texture", "--texture-db")
    try:
        if args.reset:
            run_reset(texture_db, args.apply)
        else:
            _require_media_databases(settings, video_db, music_db)
            run_cli(video_db, texture_db, settings, args.apply, music_db=music_db)
    except (RuntimeError, sqlite3.Error) as e:
        logger.exception("CLI run failed")
        print(f"ERROR: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
