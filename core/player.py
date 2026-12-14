"""
MPD Connection & Basic Controls — Slice 1.1

Reliable MPD communication with automatic reconnection.
All MPD calls are wrapped in try/except — no exception propagates to UI.
"""

import threading
import time
from typing import Any, Dict, Optional
from mpd import CommandError, MPDClient as LibMPDClient


class MusicPlayer:
    """MPD client wrapper with reconnection logic and safe command execution."""

    # Connection retry constants
    MAX_RETRIES = 10
    BASE_DELAY = 1.0  # seconds
    MAX_DELAY = 30.0  # seconds

    def __init__(self, host: str = "localhost", port: int = 6600, timeout: float = 5.0):
        """Initialize MusicPlayer with connection parameters.

        Args:
            host: MPD server hostname (default: localhost)
            port: MPD server port (default: 6600)
            timeout: Connection timeout in seconds (default: 5.0)
        """
        self.host = host
        self.port = port
        self.timeout = timeout
        self.client: Optional[LibMPDClient] = None
        self._connected = False
        self._last_known_state: Dict[str, Any] = {}
        # RLock serializes all MPD commands. The shared python-mpd2 client is
        # not thread-safe: one socket carries every command and reply, so two
        # concurrent commands can mix up their replies. The lock also protects
        # reconnect logic (connect() swaps self.client) against races with
        # another thread mid-command. RLock allows nested acquisition from
        # _execute_with_retry -> _ensure_connected -> connect().
        self._lock = threading.RLock()

    def connect(self) -> bool:
        """Connect to MPD with exponential backoff retry logic.

        Returns:
            bool: True if connection succeeded, False after max retries
        """
        delay = self.BASE_DELAY
        last_exception = None

        for attempt in range(self.MAX_RETRIES):
            try:
                self.client = LibMPDClient()
                self.client.timeout = self.timeout
                self.client.connect(self.host, self.port)
                self._connected = True
                print(f"[MusicPlayer] Connected to MPD at {self.host}:{self.port}")
                return True
            except Exception as e:
                last_exception = e
                self._connected = False
                if self.client:
                    try:
                        self.client.close()
                        self.client.disconnect()
                    except Exception:
                        pass
                    self.client = None

                if attempt < self.MAX_RETRIES - 1:
                    print(f"[MusicPlayer] Connection attempt {attempt + 1} failed: {e}. Retrying in {delay:.1f}s...")
                    time.sleep(delay)
                    delay = min(delay * 2, self.MAX_DELAY)  # Exponential backoff
                else:
                    print(f"[MusicPlayer] Failed to connect after {self.MAX_RETRIES} attempts: {last_exception}")

        return False

    def _ensure_connected(self) -> bool:
        """Ensure we have a valid MPD connection, reconnecting if needed.

        Returns:
            bool: True if connected or reconnected, False otherwise
        """
        if self._connected and self.client:
            try:
                # Quick ping to verify connection
                self.client.ping()
                return True
            except Exception:
                self._connected = False

        return self.connect()

    def _execute_with_retry(self, command, *args, replay=True, **kwargs) -> Any:
        """Execute an MPD command with one retry on failure.

        Attempts to run the provided MPD command once.
        If the command fails (raises an exception), reconnects to MPD
        and retries the command once before giving up.

        With replay=False the command is sent at most once: the
        connection is still ensured first (via _ensure_connected), but a
        failure after sending is not replayed. Use this for non-idempotent
        mutations such as `addid`, where the failure may occur after MPD
        executed the command but before the reply arrived (e.g. the
        connection drops) and replaying would duplicate the track in the
        queue.

        MPD commands return None on success and raise exceptions on failure.
        The result value is returned as-is (could be None for success).

        Args:
            command: Callable MPD command to execute
            *args: Positional arguments to pass to command
            **kwargs: Keyword arguments to pass to command

        Returns:
            Command execution result. MPD commands return None on success.
            Returns False if command could not be executed after reconnect.
            For playback control closures that return None on success,
            this method returns True to indicate success.
        """
        with self._lock:
            if not self._ensure_connected():
                return False

            try:
                result = command(*args, **kwargs)
                # MPD commands return None on success for control commands.
                # Return True for control success, otherwise return the actual result.
                if result is None:
                    # Control command success (play, pause, etc.)
                    return True
                # Query result — return as-is
                return result
            except CommandError as e:
                # MPD ACK rejection (e.g. bad path for addid, unknown id for
                # deleteid). The connection is still healthy — don't reconnect
                # or mark it disconnected. Return False so callers know the
                # mutation was rejected, but leave _connected untouched.
                print(f"[MusicPlayer] Command rejected: {e}")
                return False
            except Exception as e:
                print(f"[MusicPlayer] Command failed: {e}. Attempting reconnect...")
                if replay:
                    # Try reconnect once and replay the command
                    if self.connect():
                        try:
                            result = command(*args, **kwargs)
                            # Same logic: None means success for control commands
                            if result is None:
                                return True
                            return result
                        except CommandError as e2:
                            # Rejected on retry: keep the connection.
                            print(f"[MusicPlayer] Command rejected: {e2}")
                            return False
                        except Exception as e2:
                            print(f"[MusicPlayer] Retry also failed: {e2}")
                            self._connected = False
                else:
                    # Non-replaying path: reconnect for next call but don't replay
                    if not self.connect():
                        self._connected = False
                    # If connect() succeeded, it already set _connected = True;
                    # don't clobber it.
                return False

    def is_connected(self) -> bool:
        """Check if currently connected to MPD.

        Returns:
            bool: True if connected, False otherwise
        """
        with self._lock:
            if not self._connected or not self.client:
                return False
            try:
                self.client.ping()
                return True
            except Exception:
                self._connected = False
                return False

    def get_status(self) -> Dict[str, Any]:
        """Get current MPD playback status.

        Returns:
            dict with keys: state, volume, elapsed, duration
            Returns safe defaults on failure
        """
        def _get_status():
            """Fetch raw status from MPD client."""
            return self.client.status() if self.client else {}

        result = self._execute_with_retry(_get_status)

        if result is False or result is None:
            # Return safe defaults
            return {
                "state": "unknown",
                "volume": "0",
                "elapsed": "0",
                "duration": "0",
                "song": "",
                "songid": "",
                "playlist": "",
                "playlistlength": "0",
            }

        # Normalize and cache. The four queue fields are kept alongside the
        # playback fields: `song`/`songid` identify the current entry,
        # `playlist` is the playlist version (changes on any queue edit —
        # the Queue view refreshes only when it changes), and
        # `playlistlength` lets callers count tracks remaining after the
        # current one.
        self._last_known_state = {
            "state": result.get("state", "stop"),
            "volume": result.get("volume", "0"),
            "elapsed": result.get("elapsed", "0"),
            "duration": result.get("duration", "0"),
            "song": result.get("song", ""),
            "songid": result.get("songid", ""),
            "playlist": result.get("playlist", ""),
            "playlistlength": result.get("playlistlength", "0"),
        }
        return self._last_known_state

    @staticmethod
    def _as_text(value: Any) -> str:
        """Convert an MPD tag to plain text.

        MPD returns a list when a tag has several values; those are joined with
        ", ". A missing tag (None) becomes "".
        """
        if isinstance(value, list):
            return ", ".join(str(x) for x in value)
        if value is None:
            return ""
        return str(value)

    def get_current_song(self) -> Dict[str, Any]:
        """Get information about the currently playing song.

        Returns:
            dict with song metadata (artist, title, album, file, etc.)
            Returns empty dict on failure or if nothing is playing
        """
        def _get_song():
            """Fetch raw song metadata from MPD client."""
            return self.client.currentsong() if self.client else {}

        result = self._execute_with_retry(_get_song)

        if result is False or result is None:
            return {}

        if not isinstance(result, dict):
            return {}

        # Normalize keys - MPD returns various formats. Tags with several
        # values arrive as lists; callers expect text.
        return {
            "artist": self._as_text(result.get("artist")),
            "title": self._as_text(result.get("title")),
            "album": self._as_text(result.get("album")),
            "file": result.get("file", ""),
            "time": result.get("time", ""),
            "duration": result.get("duration", ""),
            "id": result.get("id", ""),
            "track": self._as_text(result.get("track")),
            "genre": self._as_text(result.get("genre")),
            "date": self._as_text(result.get("date")),
        }

    def play(self) -> bool:
        """Start playback.

        Returns:
            bool: True if playback started successfully

        Internal:
            _do_play: Execute playback start command via MPD client.
                      Attempts to connect and send play command.
                      Returns True if MPD accepts the command.
        """
        def _do_play():
            """Execute MPD play command.

            Attempts to send play command to MPD client.
            Returns control to _execute_with_retry for result handling.
            """
            if self.client:
                self.client.play()
        return self._execute_with_retry(_do_play)

    def pause(self) -> bool:
        """Pause playback.

        Returns:
            bool: True if playback paused successfully

        Internal:
            _do_pause: Execute MPD pause command.
                       Attempts to send pause(1) command to MPD client.
                       Returns control to _execute_with_retry for result handling.
        """
        def _do_pause():
            """Execute MPD pause command.

            Attempts to send pause(1) command to MPD client.
            Returns control to _execute_with_retry for result handling.
            """
            if self.client:
                self.client.pause(1)
        return self._execute_with_retry(_do_pause)

    def toggle_play(self) -> bool:
        """Toggle between play and pause.

        Returns:
            bool: True if toggle succeeded

        Internal:
            _do_pause: If currently playing, send pause command.
            _do_play: If paused/stopped, send play command.
            Logic delegates to get_status() to determine current state.
        """
        status = self.get_status()
        if status.get("state") == "play":
            return self.pause()
        else:
            return self.play()

    def stop(self) -> bool:
        """Stop playback.

        Returns:
            bool: True if playback stopped successfully

        Internal:
            _do_stop: Execute MPD stop command.
        """
        def _do_stop():
            """Execute MPD stop command.

            Attempts to send stop command to MPD client.
            Returns control to _execute_with_retry for result handling.
            """
            if self.client:
                self.client.stop()
        return self._execute_with_retry(_do_stop)

    def next(self) -> bool:
        """Play next track in queue.

        Returns:
            bool: True if next track command succeeded

        Internal:
            _do_next: Execute MPD next command to move to next track.
        """
        def _do_next():
            """Execute MPD next command.

            Attempts to send next command to MPD client.
            Returns control to _execute_with_retry for result handling.
            """
            if self.client:
                self.client.next()
        return self._execute_with_retry(_do_next)

    def previous(self) -> bool:
        """Play previous track in queue.

        Returns:
            bool: True if previous command succeeded

        Internal:
            _do_previous: Execute MPD previous command.
        """
        def _do_previous():
            """Execute MPD previous command.

            Attempts to send previous command to MPD client.
            Returns control to _execute_with_retry for result handling.
            """
            if self.client:
                self.client.previous()
        return self._execute_with_retry(_do_previous)

    def set_volume(self, level: int) -> bool:
        """Set playback volume.

        Args:
            level: Volume level 0-100

        Returns:
            bool: True if volume set successfully

        Internal:
            _do_setvol: Execute MPD setvol command.
        """
        level = max(0, min(100, level))  # Clamp to valid range
        def _do_setvol():
            """Execute MPD setvol command to set playback volume.

            Attempts to send volume level to MPD client.
            Returns control to _execute_with_retry for result handling.
            """
            if self.client:
                self.client.setvol(level)
        return self._execute_with_retry(_do_setvol)

    def seek(self, position: float) -> bool:
        """Seek to position in current track (seconds).

        Args:
            position: Time in seconds from start of track

        Returns:
            bool: True if seek command succeeded

        Internal:
            _do_seek: Execute MPD seekcur command to seek.
        """
        def _do_seek():
            """Execute MPD seekcur command to seek to position.

            Attempts to send seek command to MPD client.
            Returns control to _execute_with_retry for result handling.
            """
            if self.client:
                self.client.seekcur(int(position))
        return self._execute_with_retry(_do_seek)

    def get_playlist(self) -> list:
        """Get current playlist.

        Returns:
            List of song dicts, empty list on failure
        """
        def _get_playlist():
            """Fetch current playlist from MPD client."""
            if self.client:
                return self.client.playlistinfo()
            return []

        result = self._execute_with_retry(_get_playlist)
        if result is False:
            return []
        return result or []

    def add_to_playlist(self, path: str) -> bool:
        """Add a track or directory to playlist.

        Args:
            path: Path relative to MPD music directory

        Returns:
            bool: True if add command succeeded
        """
        def _do_add():
            """Execute MPD add command.

            Attempts to add track/directory to MPD playlist.
            Returns control to _execute_with_retry for result handling.
            """
            if self.client:
                self.client.add(path)
        return self._execute_with_retry(_do_add)

    def clear_playlist(self) -> bool:
        """Clear the current playlist.

        Returns:
            bool: True if clear command succeeded
        """
        def _do_clear():
            """Execute MPD clear command to clear playlist.

            Attempts to send clear command to MPD client.
            Returns control to _execute_with_retry for result handling.
            """
            if self.client:
                self.client.clear()
        return self._execute_with_retry(_do_clear)

    # --- Queue operations (Slice 3.2) -------------------------------------
    #
    # Shared by Play Next, the Queue view and Genre Radio. The Queue view
    # keys rows by song id and refreshes only when the playlist version
    # (status `playlist`) changes; Genre Radio counts tracks remaining after
    # the current one from status `song`/`playlistlength` and trims its own
    # played tracks by song id.

    def get_queue(self) -> list:
        """Read the current queue as normalized entries.

        Each entry is a dict with keys:
          - `position` (int): index in the queue
          - `id` (str): MPD song id — the Queue view keys rows by this
          - `file`, `artist`, `title`, `album`: display tags ("" if absent)

        Returns:
            List of entry dicts, empty on failure or when the queue is empty.
        """
        entries = self._read_queue_entries()
        return [] if entries is None else entries

    def _read_queue_entries(self):
        """Read normalized queue entries, or None if the read failed.

        Callers that reconcile queue state (remove_songs_by_id) need to tell
        a successful empty queue apart from an unavailable read; get_queue()
        deliberately collapses both to [] for its simpler public contract.
        """
        def _get_queue():
            """Fetch the raw queue from MPD."""
            if self.client:
                return self.client.playlistinfo()
            return []

        result = self._execute_with_retry(_get_queue)
        if result is False:
            return None
        return self._normalize_queue(result)

    @staticmethod
    def _normalize_queue(result) -> list:
        """Normalize playlistinfo entries to {position, id, file, artist,
        title, album}. MPD supplies `Id` (song id) and `Pos` (position) per
        entry; entries without an Id are skipped because the Queue view
        keys rows by song id and tap-to-play needs it. Multi-value tags
        (lists) are joined to strings, missing tags default to "".
        """
        def _as_text(value) -> str:
            if isinstance(value, list):
                return ", ".join(str(x) for x in value)
            if value is None:
                return ""
            return str(value)

        normalized = []
        for index, entry in enumerate(result or []):
            song_id = entry.get("id")
            if song_id is None:
                continue
            try:
                position = int(entry.get("pos", index))
            except (TypeError, ValueError):
                position = index
            normalized.append({
                "position": position,
                "id": str(song_id),
                "file": _as_text(entry.get("file")),
                "artist": _as_text(entry.get("artist")),
                "title": _as_text(entry.get("title")),
                "album": _as_text(entry.get("album")),
            })
        return normalized

    def insert_after_current(self, path: str) -> str:
        """Insert a track immediately after the current song.

        When the player is playing or paused and a song is selected, uses
        MPD `addid` at (current position + 1) so the track plays next. When
        stopped, or when no song is selected, appends to the end of the
        queue instead.

        Args:
            path: Path relative to MPD music directory

        Returns:
            The new song id (str), or "" on failure.
        """
        song_ids = self.insert_tracks_after_current([path])
        return song_ids[0] if song_ids else ""

    def insert_tracks_after_current(self, paths) -> list:
        """Insert several tracks immediately after the current song.

        The current position is read once, at the start. When the player is
        playing or paused and a song is selected, tracks are inserted at
        ``song + 1 + n`` where ``n`` is the number of tracks successfully
        added so far, preserving their order; a rejected path does not
        advance ``n``, so it leaves no gap. When stopped, or when no song
        is selected, tracks are appended to the end of the queue in order.

        Args:
            paths: Iterable of paths relative to MPD music directory

        Returns:
            One entry per path, in order: the new song id (str), or "" for a
            path that could not be added. If the status read fails, returns
            all "" without adding anything. If the connection is lost, the
            remaining entries are "" and no further tracks are attempted.
        """
        paths = list(paths or [])
        if not paths:
            return []

        def _read_status():
            """Fetch raw status from MPD client."""
            return self.client.status() if self.client else {}

        status = self._execute_with_retry(_read_status)
        if not isinstance(status, dict):
            return [""] * len(paths)
        base_position = None
        if isinstance(status, dict):
            state = status.get("state", "stop")
            current = status.get("song")
            if state in ("play", "pause") and current is not None:
                try:
                    base_position = int(current) + 1
                except (TypeError, ValueError):
                    base_position = None

        song_ids = []
        added = 0
        for index, path in enumerate(paths):
            position = None if base_position is None else base_position + added

            def _do_add(p=path, pos=position):
                """Insert (or append) one track, returning its new song id."""
                if not self.client:
                    return ""
                if pos is None:
                    return self.client.addid(p)
                return self.client.addid(p, pos)

            result = self._execute_with_retry(_do_add, replay=False)
            if result is False or result is None or isinstance(result, bool):
                # If the connection died, fill the rest with "" and stop so
                # we don't run connect()'s 150s backoff once per remaining
                # path while holding the lock.
                if not self._connected:
                    song_ids.extend([""] * (len(paths) - index))
                    return song_ids
                song_ids.append("")
            else:
                song_ids.append(str(result))
                # Only acknowledged adds advance the offset. If a reply was
                # lost after MPD added a track and reconnect works, later
                # tracks go in front of it.
                added += 1
        return song_ids

    def add_tracks(self, paths) -> list:
        """Append several tracks to the queue, returning their song ids.

        Used by Play Similar and Genre Radio to append a batch and learn the
        new song ids (Genre Radio tracks its own added ids so it can later
        trim its played tracks for the queue bound).

        Args:
            paths: Iterable of paths relative to MPD music directory

        Returns:
            One entry per path, in order: the new song id (str), or "" for a
            path that could not be added.
        """
        song_ids = []
        paths = list(paths or [])
        for index, path in enumerate(paths):
            def _do_add(p=path):
                """Append one track, returning its new song id."""
                if self.client:
                    return self.client.addid(p)
                return ""

            result = self._execute_with_retry(_do_add, replay=False)
            if result is False or result is None or isinstance(result, bool):
                # If the connection died, fill the rest with "" and stop so
                # we don't run connect()'s 150s backoff once per remaining
                # path while holding the lock.
                if not self._connected:
                    song_ids.extend([""] * (len(paths) - index))
                    return song_ids
                song_ids.append("")
            else:
                song_ids.append(str(result))
        return song_ids

    def play_song_id(self, song_id) -> bool:
        """Play the queue entry with the given song id (tap-to-play).

        Args:
            song_id: MPD song id (the `id` of a queue entry)

        Returns:
            bool: True if the play command succeeded
        """
        try:
            sid = int(song_id)
        except (TypeError, ValueError):
            return False

        def _do_play():
            """Execute MPD playid command for the tapped entry."""
            if self.client:
                self.client.playid(sid)
        return self._execute_with_retry(_do_play)

    def remove_song_id(self, song_id) -> bool:
        """Remove the queue entry with the given song id.

        Used by Genre Radio to trim its own already-played tracks.

        Args:
            song_id: MPD song id (the `id` of a queue entry)

        Returns:
            bool: True if the delete succeeded
        """
        try:
            sid = int(song_id)
        except (TypeError, ValueError):
            return False

        def _do_delete():
            """Execute MPD deleteid command for the entry."""
            if self.client:
                self.client.deleteid(sid)
        return self._execute_with_retry(_do_delete)

    def remove_songs_by_id(self, song_ids) -> int:
        """Remove several queue entries by song id.

        An id that was in the queue but is already gone by the time the
        delete is attempted (or whose delete landed before an ambiguous
        connection failure) counts as removed — the desired end state is
        reached. An id that was never in the queue counts as a failure.

        Returns:
            Number of entries successfully removed.
        """
        ids = list(dict.fromkeys(str(x) for x in (song_ids or [])))
        if not ids:
            return 0
        # Snapshot the ids currently in the queue. This lets us tell an id
        # that was present and is now gone (removed, possibly by an
        # ambiguous failure that dropped the connection after MPD applied
        # the delete) from an id that was never there (a genuine failure).
        # present_before is None when that snapshot could not be read, in
        # which case we fall back to attempting each delete.
        initial_entries = self._read_queue_entries()
        present_before = (
            None
            if initial_entries is None
            else {entry["id"] for entry in initial_entries}
        )
        removed = 0
        for song_id in ids:
            if present_before is not None and song_id not in present_before:
                # Never in the queue: not a removal.
                continue
            if self.remove_song_id(song_id):
                removed += 1
            else:
                # Ambiguous failure: the delete may have landed before the
                # connection dropped. Reconcile against the current queue and
                # treat an id that is now gone as removed — but only if both
                # reads succeeded in bracketing the delete: the initial
                # snapshot contained the id, and the reconciliation read
                # succeeded. An unavailable read proves nothing: get_queue()
                # collapses failure and empty to the same [], so a failed
                # read must not count as removed, and without prior presence
                # later absence may simply mean the id was never queued.
                if present_before is not None and song_id in present_before:
                    current_entries = self._read_queue_entries()
                    if current_entries is not None and song_id not in {
                        e["id"] for e in current_entries
                    }:
                        removed += 1
                # If the connection died, stop so we don't run connect()'s
                # 150s backoff once per remaining id while holding the lock.
                if not self._connected:
                    break
        return removed

    @staticmethod
    def _normalize_listallinfo(result) -> list:
        """Build the documented per-track dict shape (path, artist, album,
        title, genre, time). `path` comes from MPD's `file` key; missing tags
        default to "". MPD returns tags as lists for multi-value genres; convert
        to strings. Directory entries have no 'file' key — skip them.
        """
        normalized = []
        for entry in result or []:
            if "file" not in entry:
                continue
            normalized.append({
                "path": entry.get("file") or "",
                "artist": MusicPlayer._as_text(entry.get("artist")),
                "album": MusicPlayer._as_text(entry.get("album")),
                "title": MusicPlayer._as_text(entry.get("title")),
                "genre": MusicPlayer._as_text(entry.get("genre")),
                "time": MusicPlayer._as_text(entry.get("time")),
            })
        return normalized or []

    def list_all_info(self) -> list:
        """List every track in the MPD library with metadata.

        Wraps MPD's `listallinfo` command, which returns one entry per file
        with the fields needed by the recommendation plugin:
        path, artist, album, title, genre, time.

        Returns:
            List of per-track dicts with keys path, artist, album, title,
            genre, time. Empty list on failure or when MPD has no library.
        """
        def _do_listallinfo():
            """Fetch the full MPD library listing."""
            if self.client:
                return self.client.listallinfo()
            return []

        result = self._execute_with_retry(_do_listallinfo)
        if result is False:
            return []
        return self._normalize_listallinfo(result)

    def list_all_info_own_client(self) -> list:
        """Run MPD listallinfo on a short-lived dedicated client.

        Used by background library scans so they do not pin the shared
        MusicPlayer connection (and therefore the serialized lock) while
        issuing a potentially slow command. Returns the normalized listing
        with path and plain-string tags, so downstream code that reads
        ``track["path"]`` and ``track["artist"]`` works without further
        normalization.

        Empty list on failure.
        """
        client = LibMPDClient()
        client.timeout = self.timeout
        try:
            client.connect(self.host, self.port)
        except Exception:
            return []
        try:
            result = client.listallinfo()
            return self._normalize_listallinfo(result)
        except Exception:
            return []
        finally:
            try:
                client.close()
                client.disconnect()
            except Exception:
                pass


# Import-friendly alias for backward compatibility
# Note: MPDClient refers to the external library class (imported as LibMPDClient)
# MusicPlayer is the wrapper class
__all__ = ['MusicPlayer', 'LibMPDClient']