"""
Recommendation Engine Plugin — Local co-occurrence model for music recommendations.

Builds artist→artist affinity matrix from listening sessions.
Provides: similar artists, genre radio, revisit candidates, new-to-you artists.
"""

import logging
import os
import sqlite3
import threading
import time
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

from core.plugin_base import MusicPlayerPlugin

logger = logging.getLogger(__name__)


def _as_text(value: Any) -> str:
    """Convert MPD tag value to plain string (handles list-valued tags)."""
    if isinstance(value, list):
        return ", ".join(str(x) for x in value)
    if value is None:
        return ""
    return str(value)


class MusicPlayerPlugin(MusicPlayerPlugin):
    """Local-only recommendation engine using co-occurrence counting.

    Named MusicPlayerPlugin because the plugin loader looks for a class with
    that name by default (see plugins/__init__.py:_load_plugin_class_from_dir).
    """

    def __init__(self, config: Dict[str, Any]):
        """Initialize with manifest settings.

        Args:
            config: Manifest data from config.json including 'settings'.
        """
        super().__init__(config)
        # Settings come from manifest's 'settings' object
        settings = config.get("settings", {}).get("recommendations", {})
        self.session_gap_seconds: int = settings.get("session_gap_seconds", 300)
        self.scan_library_on_startup: bool = settings.get("scan_library_on_startup", True)

        # Runtime state (set in initialize)
        self.db_path: Optional[str] = None
        self._conn: Optional[sqlite3.Connection] = None
        self._bg_thread: Optional[threading.Thread] = None
        self._stop_event: Optional[threading.Event] = None
        self._rebuild_lock: threading.Lock = threading.Lock()

        # Live pairing state (two slots to avoid self-pairing)
        self._last_finished: Optional[Dict[str, Any]] = None
        self._current: Optional[Dict[str, Any]] = None

        # Track current artist for recommendations
        self._current_artist: Optional[str] = None

        # Rebuild state: _building pauses live pair writes while a rebuild is
        # computing the matrix; _pending_pairs holds pairs that arrived during
        # the compute and are flushed into the freshly swapped matrix after.
        self._building: bool = False
        self._pending_pairs: List[Tuple[str, str]] = []

    # ------------------------------------------------------------------
    # Plugin lifecycle
    # ------------------------------------------------------------------

    def initialize(self, core: Any) -> bool:
        """Initialize with core engine reference.

        Resolves database path, opens connection, registers hooks,
        starts background thread for library scan / rebuild.

        Args:
            core: Core engine (MusicPlayer with .config attached).

        Returns:
            True if initialization succeeded.
        """
        # Resolve database path from app config (fallback to PlayStats default)
        # core.config should be a Config instance (attached by main.py)
        if core and hasattr(core, "config") and hasattr(core.config, "get"):
            raw_db = core.config.get("stats.db_path", "")
            if not raw_db:
                from core.stats import PlayStats
                raw_db = PlayStats.DEFAULT_DB_PATH
        else:
            from core.stats import PlayStats
            raw_db = PlayStats.DEFAULT_DB_PATH

        self.db_path = os.path.expanduser(raw_db)

        # Make sure the database's parent directory exists (it may not yet on
        # a fresh install; PlayStats creates it lazily via __init__). See issue
        # #15 finding 1: the plugin would otherwise fail to load the first run.
        db_dir = os.path.dirname(self.db_path)
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)

        # Open our own SQLite connection (same pattern as PlayStats)
        self._conn = sqlite3.connect(
            self.db_path,
            check_same_thread=False,
            isolation_level=None,  # autocommit
        )
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")

        # Ensure tables exist
        self._create_schema()

        # Store core for hook registration
        self.core = core

        # Register hooks: we'll be called back via PluginManager.trigger_hook
        self.register_hook("on_song_change", self._on_song_change)
        self.register_hook("on_playback_complete", self._on_playback_complete)

        # Start background thread for library scan / rebuild
        self._stop_event = threading.Event()
        self._bg_thread = threading.Thread(target=self._background_worker, daemon=True)
        self._bg_thread.start()

        return True

    def shutdown(self) -> None:
        """Stop background thread, close connection."""
        if self._stop_event:
            self._stop_event.set()
        if self._bg_thread and self._bg_thread.is_alive():
            self._bg_thread.join(timeout=5.0)
            if self._bg_thread.is_alive():
                # Worker still running after the join timeout (e.g. a long
                # rebuild); leave the connection open so the worker never
                # uses a closed connection.
                return
        # Flush pairs queued during a rebuild before closing the connection so
        # shutdown does not drop them (Issue 17, follow-up 2). Pending pairs
        # are already canonical and same-artist-filtered by _record_pair.
        with self._rebuild_lock:
            pairs = list(self._pending_pairs)
            self._pending_pairs = []
            if pairs and self._conn is not None:
                cur = self._conn.cursor()
                for a, b in pairs:
                    self._write_pair(cur, a, b)
                self._conn.commit()
        if self._conn:
            self._conn.close()
            self._conn = None

    def _create_schema(self) -> None:
        """Create recommendation tables in play_stats.db.

        Also creates the plays table (mirrors PlayStats schema) so the
        background worker can safely read plays on first startup even if
        PlayStats hasn't created it yet.
        """
        cur = self._conn.cursor()
        # Plays table: mirrors PlayStats schema so rebuild can read it
        cur.execute("""
            CREATE TABLE IF NOT EXISTS plays (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                track_path TEXT NOT NULL,
                artist TEXT,
                album TEXT,
                title TEXT,
                started_at INTEGER NOT NULL,
                ended_at INTEGER,
                completed BOOLEAN DEFAULT 0,
                skipped BOOLEAN DEFAULT 0,
                duration_ms INTEGER
            )
        """)
        # Co-occurrence matrix: artist_a < artist_b (canonical order)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS cooccurrence (
                artist_a TEXT NOT NULL,
                artist_b TEXT NOT NULL,
                play_count INTEGER DEFAULT 1,
                PRIMARY KEY (artist_a, artist_b)
            )
        """)
        # Album+track data for genre radio / revisit / new-to-you
        cur.execute("""
            CREATE TABLE IF NOT EXISTS album_songs (
                path TEXT PRIMARY KEY,
                album TEXT,
                artist TEXT,
                genre TEXT
            )
        """)
        # Metadata: when was matrix last rebuilt (INTEGER Unix seconds)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS cooccurrence_meta (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                last_built_at INTEGER NOT NULL
            )
        """)
        self._conn.commit()

    # ------------------------------------------------------------------
    # Background worker: library scan + matrix rebuild
    # ------------------------------------------------------------------

    def _background_worker(self) -> None:
        """Daemon thread: library scan, then startup rebuild if stale."""
        if not self._stop_event:
            return

        # Check staleness once, before the scan, so plays recorded while the
        # (potentially slow) scan runs are not masked by stamps written during
        # the scan. Rebuild afterwards if the check at startup said we needed one.
        should_rebuild = self._should_rebuild()

        # 1. Library scan (populate album_songs)
        if self.scan_library_on_startup:
            self._scan_library_if_empty()

        # 2. Rebuild if matrix is stale (missing or older than latest play)
        if should_rebuild and not (self._stop_event and self._stop_event.is_set()):
            self.build_from_history()

        # Idle until shutdown
        while not self._stop_event.wait(timeout=60.0):
            pass

    def _scan_library_if_empty(self) -> None:
        """Scan MPD library into album_songs if table is empty.

        The insert runs under _rebuild_lock so a concurrent live pair write
        (which calls self._conn.commit() on the same connection) cannot close
        the scan's transaction early and leak partial rows.

        The MPD listing is fetched outside _rebuild_lock so a slow scan does
        not block Tk-thread hook callbacks that need that lock (finding 5).
        """
        if not self.core or not hasattr(self.core, "list_all_info"):
            return
        if self._stop_event and self._stop_event.is_set():
            return
        cur = self._conn.cursor()
        cur.execute("SELECT COUNT(*) FROM album_songs")
        if cur.fetchone()[0] > 0:
            return  # already populated
        try:
            # Use short-lived client for the scan so it does not pin the
            # shared MusicPlayer connection (and therefore the serialized
            # lock) during a potentially slow listallinfo.
            if hasattr(self.core, "list_all_info_own_client"):
                library = self.core.list_all_info_own_client()
            else:
                library = self.core.list_all_info()
            if not library:
                return
            rows = []
            for track in library:
                path = track.get("path") or track.get("file") or ""
                if not path:
                    continue
                artist = _as_text(track.get("artist")).strip()
                album = _as_text(track.get("album")).strip()
                genre = _as_text(track.get("genre")).strip()
                if not artist:
                    continue
                rows.append((path, album, artist, genre))
            if not rows:
                return
            # Write under _rebuild_lock, re-checking emptiness inside.
            with self._rebuild_lock:
                if self._stop_event and self._stop_event.is_set():
                    return
                cur = self._conn.cursor()
                cur.execute("SELECT COUNT(*) FROM album_songs")
                if cur.fetchone()[0] > 0:
                    return  # already populated while fetching
                try:
                    # One transaction: an interrupted scan must not leave a
                    # partial library behind (which would stick the next start-up
                    # on "table is not empty" and skip the rescan). See issue #15.
                    cur.execute("BEGIN IMMEDIATE")
                    try:
                        cur.executemany(
                            "INSERT OR REPLACE INTO album_songs (path, album, artist, genre) VALUES (?, ?, ?, ?)",
                            rows,
                        )
                        cur.execute("COMMIT")
                    except Exception:
                        try:
                            cur.execute("ROLLBACK")
                        except Exception:
                            pass
                        raise
                except Exception as e:
                    logger.warning("Library scan write failed: %s", e)
        except Exception as e:
            logger.warning("Library scan failed: %s", e)

    def _should_rebuild(self) -> bool:
        """Check if matrix needs rebuilding.

        Only stamp last_built_at after a successful rebuild.
        The first build happens on startup if the matrix is missing.
        Subsequent rebuilds are triggered by the plugin hook payload timing.
        """
        if self._conn is None:
            return True
        try:
            cur = self._conn.cursor()
            cur.execute("SELECT last_built_at FROM cooccurrence_meta WHERE id = 1")
            meta_row = cur.fetchone()
            if meta_row is None:
                # No row yet - first build needed
                return True
            last_built = meta_row[0]
            cur.execute("SELECT MAX(ended_at) FROM plays WHERE ended_at IS NOT NULL")
            latest_play_row = cur.fetchone()
            if latest_play_row is None or latest_play_row[0] is None:
                return False
            latest_play = latest_play_row[0]
            return latest_play > last_built
        except sqlite3.OperationalError:
            # No such table yet - first build needed
            return True

    def build_from_history(self) -> None:
        """Rebuild co-occurrence matrix from plays table.

        Writes into temp cooccurrence_new, atomically swaps into cooccurrence,
        stamps cooccurrence_meta.last_built_at = MAX(plays.ended_at).
        Live pair recording is paused while the swap runs; pairs recorded while
        a rebuild computes are queued and flushed into the freshly swapped matrix.

        DB reads are done under the lock (fast); the heavy session logic runs
        outside the lock so the Tk thread is not blocked.
        """
        if self._stop_event and self._stop_event.is_set():
            return
        if self._conn is None:
            return

        # Phase 1: read plays under the rebuild lock (fast DB access).
        with self._rebuild_lock:
            self._building = True
            cur = self._conn.cursor()
            cur.execute("SELECT MAX(ended_at) FROM plays WHERE ended_at IS NOT NULL")
            max_ended_at = cur.fetchone()[0] or 0
            cur.execute("""
                SELECT artist, started_at, ended_at, completed
                FROM plays
                WHERE ended_at IS NOT NULL AND artist IS NOT NULL AND artist != ''
                ORDER BY started_at
            """)
            all_plays = cur.fetchall()

        try:
            if not all_plays:
                # Nothing to rebuild: just stamp meta and return without touching
                # cooccurrence, so pairs recorded concurrently by live hooks are
                # never wiped by a no-op swap.
                with self._rebuild_lock:
                    cur = self._conn.cursor()
                    cur.execute(
                        "REPLACE INTO cooccurrence_meta (id, last_built_at) VALUES (1, ?)",
                        (max_ended_at,)
                    )
                    self._conn.commit()
                    self._building = False
                    return

            # Phase 2: compute pair counts outside the lock (in-memory session logic).
            pair_counts = self._compute_pair_counts_from_plays(all_plays)

            # Phase 3: atomic swap — hold lock only for the swap.
            with self._rebuild_lock:
                if self._stop_event and self._stop_event.is_set():
                    self._building = False
                    return
                cur = self._conn.cursor()
                cur.execute("DROP TABLE IF EXISTS cooccurrence_new")
                cur.execute("""
                    CREATE TABLE cooccurrence_new (
                        artist_a TEXT NOT NULL,
                        artist_b TEXT NOT NULL,
                        play_count INTEGER DEFAULT 1,
                        PRIMARY KEY (artist_a, artist_b)
                    )
                """)
                if pair_counts:
                    rows = [(a, b, count) for (a, b), count in pair_counts.items()]
                    cur.executemany(
                        "INSERT INTO cooccurrence_new (artist_a, artist_b, play_count) VALUES (?, ?, ?)",
                        rows,
                    )
                try:
                    cur.execute("BEGIN IMMEDIATE")
                    cur.execute("DROP TABLE IF EXISTS cooccurrence")
                    cur.execute("ALTER TABLE cooccurrence_new RENAME TO cooccurrence")
                    cur.execute(
                        "REPLACE INTO cooccurrence_meta (id, last_built_at) VALUES (1, ?)",
                        (max_ended_at,)
                    )
                    cur.execute("COMMIT")
                except Exception:
                    try:
                        cur.execute("ROLLBACK")
                    except Exception:
                        pass
                    raise
                # Flush pairs recorded while we were computing the matrix.
                for a, b in self._pending_pairs:
                    self._write_pair(cur, a, b)
                self._pending_pairs = []
        finally:
            with self._rebuild_lock:
                self._building = False

    def _compute_pair_counts_from_plays(
        self, all_plays: List[Tuple[str, int, int, int]]
    ) -> Dict[Tuple[str, str], int]:
        """Compute co-occurrence pairs from a list of plays.

        Args:
            all_plays: List of (artist, started_at, ended_at, completed) tuples.

        Returns:
            Dict mapping (artist_a, artist_b) canonical pairs to play_count.
        """
        if not all_plays:
            return defaultdict(int)

        pair_counts: Dict[Tuple[str, str], int] = defaultdict(int)

        prev_ended = None
        prev_artist = None

        for artist, started_at, ended_at, completed in all_plays:
            if completed:
                if prev_ended is not None and prev_artist is not None:
                    gap = started_at - prev_ended
                    if gap < self.session_gap_seconds:
                        # canonical order
                        a, b = (prev_artist, artist) if prev_artist < artist else (artist, prev_artist)
                        if a != b:  # no same-artist pairs
                            pair_counts[(a, b)] += 1
                    else:
                        # gap too large: new session
                        pass
                # advance only on completed plays
                prev_ended = ended_at
                prev_artist = artist
            else:
                # Any non-completed play (skip or stop) breaks the session
                prev_ended = None
                prev_artist = None

        return pair_counts

    # ------------------------------------------------------------------
    # Hook handlers (called by PluginManager.trigger_hook)
    # ------------------------------------------------------------------

    def _on_song_change(self, track_info: Dict[str, Any]) -> None:
        """Called when a new track starts playing.

        Only stores the current track; pairing is deferred to
        _on_playback_complete so that tracks that never play (stopped/paused)
        are never paired.
        """
        if not track_info or not track_info.get("artist"):
            return

        artist = track_info["artist"].strip()
        if not artist:
            return

        # Update current artist for get_recommendations_for_current
        self._current_artist = artist

        # Store current track info; pairing happens on completion (_on_playback_complete)
        # so tracks that never play (stopped/paused) are never paired.
        self._current = {
            "artist": artist,
            "album": track_info.get("album", "").strip(),
            "title": track_info.get("title", "").strip(),
            "path": track_info.get("path", "").strip(),
            "started_at": track_info.get("started_at", int(time.time())),
        }

    def _on_playback_complete(
        self,
        track_info: Dict[str, Any],
        completed: bool,
        skipped: bool
    ) -> None:
        """Called when a track ends (completed, skipped, or stopped)."""
        if not track_info or not track_info.get("artist"):
            return

        artist = track_info["artist"].strip()
        if not artist:
            return

        if completed:
            # Track played to completion: pair it with the last finished track,
            # then rotate slots so this track becomes the predecessor for the next one.
            # Gap uses the started_at from the current track (stored at on_song_change)
            # minus the ended_at of the previous finished track.
            if self._last_finished is not None and self._current is not None:
                last_artist = self._last_finished.get("artist", "").strip()
                last_ended = self._last_finished.get("ended_at")
                if last_artist and last_artist != artist and last_ended is not None:
                    gap = self._current["started_at"] - last_ended
                    if gap < self.session_gap_seconds:
                        self._record_pair(last_artist, artist)
            if self._current is not None:
                self._last_finished = self._current.copy()
                self._last_finished["ended_at"] = int(time.time())
            else:
                # Repeat-one: _current is None (no song change between completions).
                # Keep last_finished as-is; do not overwrite with None.
                if self._last_finished is not None:
                    self._last_finished["ended_at"] = int(time.time())
            self._current = None
            # Update last_built_at so steady live plays don't trigger rebuild
            self._update_last_built_at(int(time.time()))
        else:
            # Skip or stop (completed=False, skipped=True/False): break session
            self._last_finished = None
            self._current = None

    @staticmethod
    def _write_pair(cur: Any, a: str, b: str) -> None:
        """Insert/increment a co-occurrence pair (caller holds _rebuild_lock)."""
        cur.execute(
            "INSERT INTO cooccurrence (artist_a, artist_b, play_count) VALUES (?, ?, 1) "
            "ON CONFLICT(artist_a, artist_b) DO UPDATE SET play_count = play_count + 1",
            (a, b),
        )

    def _update_last_built_at(self, ended_at: int) -> None:
        """Update cooccurrence_meta.last_built_at to prevent false staleness.

        Only UPDATE an existing row - never create one. If the matrix has
        never been built, the row is absent and the next startup rebuild
        will run; creating a row here would (incorrectly) mark the matrix
        as built and skip that rebuild forever.
        """
        with self._rebuild_lock:
            if self._conn:
                cur = self._conn.cursor()
                cur.execute(
                    "UPDATE cooccurrence_meta SET last_built_at = ? WHERE id = 1",
                    (ended_at,)
                )
                self._conn.commit()

    def _record_pair(self, artist_a: str, artist_b: str) -> None:
        """Record a co-occurrence pair in canonical order."""
        a, b = (artist_a, artist_b) if artist_a < artist_b else (artist_b, artist_a)
        if a == b:
            return
        with self._rebuild_lock:
            if self._stop_event and self._stop_event.is_set():
                return
            if self._building:
                # A rebuild is computing the matrix; queue the pair and let
                # build_from_history flush it after the atomic swap.
                self._pending_pairs.append((a, b))
                return
            if self._conn:
                cur = self._conn.cursor()
                self._write_pair(cur, a, b)
                self._conn.commit()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def get_capabilities(self) -> List[str]:
        return self.config.get("capabilities", ["recommendations"])

    def get_similar_artists(self, artist: str, limit: int = 10) -> List[Dict[str, Any]]:
        """Return co-occurring artists ranked by play_count DESC.

        Bidirectional: queries both columns; same-artist pairs excluded.
        Takes the rebuild lock so reads never see a half-built matrix.
        """
        if not self._conn:
            return []
        with self._rebuild_lock:
            cur = self._conn.cursor()
            cur.execute("""
                SELECT artist_a, artist_b, play_count
                FROM cooccurrence
                WHERE artist_a != artist_b
                AND (artist_a = ? OR artist_b = ?)
            """, (artist, artist))
            results = []
            for a, b, count in cur.fetchall():
                other = b if a == artist else a
                results.append({"artist": other, "score": count})
            results.sort(key=lambda x: x["score"], reverse=True)
            return results[:limit]

    def get_recommendations_for_current(self, limit: int = 10) -> List[Dict[str, Any]]:
        """Recommendations based on currently playing track's artist."""
        if not self._current_artist:
            return []
        return self.get_similar_artists(self._current_artist, limit)

    def get_genre_radio(self, genre: str) -> List[str]:
        """Shuffled track paths from album_songs matching genre.

        Uses delimited match so "Rock" matches "Rock, Pop" but not
        "Progressive Rock", and is case-insensitive.
        """
        if not self._conn:
            return []
        with self._rebuild_lock:
            cur = self._conn.cursor()
            # Surround both sides with ", " so we match whole tags only
            cur.execute(
                "SELECT path, genre FROM album_songs WHERE genre IS NOT NULL AND genre != ''"
            )
            paths = []
            needle = ", " + genre.lower() + ", "
            for row in cur.fetchall():
                haystack = ", " + row[1].lower() + ", "
                if needle in haystack:
                    paths.append(row[0])
        import random
        random.shuffle(paths)
        return paths

    def get_revisit_candidates(self, days: int = 30) -> List[str]:
        """One track path per album not played in last N days."""
        if not self._conn:
            return []
        with self._rebuild_lock:
            cutoff = int(time.time()) - days * 86400
            cur = self._conn.cursor()
            # Find albums with recent plays
            cur.execute("""
                SELECT DISTINCT album FROM plays
                WHERE ended_at IS NOT NULL AND ended_at >= ? AND album IS NOT NULL AND album != ''
            """, (cutoff,))
            recent_albums = {row[0] for row in cur.fetchall()}
            # Find one track per album not in recent_albums
            cur.execute("""
                SELECT path, album FROM album_songs
                WHERE album IS NOT NULL AND album != ''
            """)
            candidates = []
            seen_albums = set()
            for path, album in cur.fetchall():
                if album in recent_albums or album in seen_albums:
                    continue
                candidates.append(path)
                seen_albums.add(album)
            return candidates

    def get_new_to_you(self) -> List[str]:
        """Artists in library (album_songs) absent from play_stats.plays."""
        if not self._conn:
            return []
        with self._rebuild_lock:
            cur = self._conn.cursor()
            cur.execute("SELECT DISTINCT artist FROM plays WHERE artist IS NOT NULL AND artist != ''")
            played_artists = {row[0] for row in cur.fetchall()}
            cur.execute("SELECT DISTINCT artist FROM album_songs WHERE artist IS NOT NULL AND artist != ''")
            library_artists = {row[0] for row in cur.fetchall()}
            new_artists = library_artists - played_artists
            return list(new_artists)

    def get_genres(self) -> List[str]:
        """Return the distinct list of genres in the library (for Genre Radio).

        Multi-value tags are split on commas so "Rock, Pop" contributes both
        "Rock" and "Pop" as individual genres.
        """
        if not self._conn:
            return []
        with self._rebuild_lock:
            cur = self._conn.cursor()
            cur.execute("SELECT DISTINCT genre FROM album_songs WHERE genre IS NOT NULL AND genre != ''")
            raw = [row[0] for row in cur.fetchall()]
        genres = set()
        for g in raw:
            for part in g.split(","):
                part = part.strip()
                if part:
                    genres.add(part)
        return sorted(genres)

    def get_tracks_by_artist(self, artist: str, limit: int = 20) -> List[str]:
        """Return up to *limit* track paths from album_songs for an artist.

        Used by the Discover screen's "Play Similar" / artist actions.
        """
        if not self._conn:
            return []
        with self._rebuild_lock:
            cur = self._conn.cursor()
            cur.execute(
                "SELECT path FROM album_songs WHERE artist = ? AND artist IS NOT NULL AND artist != '' LIMIT ?",
                (artist, limit),
            )
            return [row[0] for row in cur.fetchall()]

    def fill_album_songs(self) -> None:
        """Public wrapper to trigger library scan (if scan_library_on_startup)."""
        self._scan_library_if_empty()
