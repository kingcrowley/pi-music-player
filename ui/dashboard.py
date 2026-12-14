"""Tkinter touch dashboard for low-RAM Pi Zero 2 W music player.

Main window with album art, track info, playback controls, volume, progress bar,
and status indicator. Polls MPD every 1s and updates UI via root.after().
"""

import logging
import os
import threading
import time
import tkinter as tk
from typing import List, Optional, Dict, Any

from core.config import Config
from core.player import MusicPlayer
from core.artwork import ArtworkCache
from core.stats import PlayStats
from ui.styles import COLORS, FONTS, SPACING, WINDOW, TOUCH_TARGET_SIZE
from ui.widget import (
    TouchButton,
    ProgressBar,
    AlbumArtLabel,
    VolumeSlider,
    StatusLabel,
    ScrollList,
)
from ui.gestures import GestureRecognizer, bind_gestures


def _get_mpd_music_dir(config: Config) -> str:
    """Get MPD music directory from config or default.

    Reads /etc/mpd.conf directly since `mpc config` is not a valid command.
    Falls back to default if config file is not found.
    """
    try:
        with open("/etc/mpd.conf", "r") as f:
            for line in f:
                line = line.strip()
                if line.startswith("music_directory"):
                    parts = line.split('"')
                    if len(parts) >= 2:
                        return parts[1]
    except FileNotFoundError:
        pass
    # Fallback to default
    return "/mnt/nas/music"


def _resolve_song_path(song_file: str, music_dir: str) -> str:
    """Resolve a song file path against the MPD music directory.

    MPD returns file paths relative to the configured music_directory.
    Stream URLs (http://, https://, etc.) are returned unchanged.
    This function resolves relative paths to absolute filesystem paths.

    Args:
        song_file: Relative path from MPD (e.g., "Artist/Album/Track.flac")
        music_dir: Absolute path to MPD music directory

    Returns:
        Absolute filesystem path to the audio file, or stream URL unchanged
    """
    if not song_file:
        return ""
    # Skip stream URLs - they should not be resolved as local paths
    if song_file.startswith(("http://", "https://", "ftp://", "rtsp://")):
        return song_file
    # If already absolute, return as-is
    if os.path.isabs(song_file):
        return song_file
    # Resolve relative to music directory
    return os.path.join(music_dir, song_file)


logger = logging.getLogger(__name__)

# Discover screen limits (Slice 3.2).
# The plan: show up to DISCOVER_SECTION_LIMIT rows per section (default 50),
# cap total actions at DISCOVER_ROW_LIMIT (default 200 = 4 × 50), and show a
# trailing "More" row when any section is truncated.
DISCOVER_SECTION_LIMIT = 50
DISCOVER_ROW_LIMIT = 200
DISCOVER_QUEUE_LIMIT = 50


class Dashboard(tk.Tk):
    """Main touch dashboard window for music playback control.

    Polls MPD every 1s via background thread, updates UI via root.after().
    """

    def __init__(
        self,
        music_player: MusicPlayer,
        artwork_cache: ArtworkCache,
        config: Config,
        fullscreen: bool = True,
        plugin_manager: Any = None,
    ):
        super().__init__()

        self.music_player = music_player
        self.artwork_cache = artwork_cache
        self.config = config
        self.plugin_manager = plugin_manager

        # Window setup
        self.title("Music Player")
        self.configure(bg=COLORS["bg"])
        if fullscreen:
            self.attributes("-fullscreen", True)
        else:
            self.geometry(f"{WINDOW['width']}x{WINDOW['height']}")

        self.protocol("WM_DELETE_WINDOW", self._on_close)

        # State
        self._current_song: Optional[Dict[str, Any]] = None
        self._current_art = None
        self._art_fetch_thread: Optional[threading.Thread] = None
        # Track the file path of the song currently being fetched to reject stale completions
        self._art_fetch_target: Optional[str] = None
        # Track whether a play row is currently active in the stats database
        self._play_row_active = False
        self._polling = False
        self._poll_thread: Optional[threading.Thread] = None

        # Statistics (Slice 2.2)
        self._showing_stats = False
        self._showing_discover = False
        self._stats: Optional[PlayStats] = None
        self._discover: Optional[Any] = None  # Recommendation engine plugin
        self._stats_reset_pending = False
        # Serializes Discover queue-appended batches so two quick taps do not
        # interleave their tracks in the MPD queue.
        self._queue_lock = threading.Lock()

        # Gesture recognizer for swipe navigation on Now Playing (Slice 3.1a
        # Phase C). width_fn is read at release time so a resized window is
        # handled; tests pass a constant, the adapter passes winfo_width.
        self._recognizer = GestureRecognizer(width_fn=lambda: self.winfo_width())

        # Resolve the recommendation engine plugin (Slice 3.2 Discover screen).
        # It exposes the "recommendations" capability; without it the Discover
        # button stays hidden and the screen never opens.
        if plugin_manager is not None:
            try:
                candidates = plugin_manager.get_plugins_with_capability("recommendations")
                if candidates:
                    self._discover = candidates[0]
            except Exception as e:
                logger.warning("Could not resolve recommendation plugin: %s", e)
        # Track last elapsed time for repeat-one detection
        self._last_elapsed: Optional[float] = None
        # Track last-seen duration for completed-vs-stopped classification
        self._last_duration: float = 0.0
        # Flag: playback restarted on same queue entry (repeat-one)
        self._playback_restarted = False
        # Flag: a seek is in progress; suppress restart detection on next poll
        self._seek_pending = False
        # Previous MPD playback state for transition detection
        self._prev_state: Optional[str] = None
        if config is not None:
            # Create PlayStats from config mapping via Config.get_all().
            # A corrupt database or unwritable directory must not prevent
            # the dashboard from opening.
            # Pass config_owner=self to persist the consumed stats.reset flag.
            try:
                self._stats = PlayStats.from_config(config.get_all(), config_owner=config)
            except Exception as e:
                logger.warning("PlayStats initialization failed: %s", e)
                self._stats = None

        # Build UI
        self._build_ui()

        # Update stats button visibility after UI is built
        self._update_stats_button_visibility()

        # Start polling
        self._start_poll_loop()

    def _build_ui(self) -> None:
        """Build the main UI layout."""
        # Configure grid weights
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(0, weight=1)  # now-playing content frame
        self.grid_rowconfigure(6, weight=0)  # stats/discover frame (hidden by default)

        # Now-playing content frame: holds album art, track info, progress bar,
        # time/volume, playback controls, and status. Swipe navigation binds here
        # (with ProgressBar and VolumeSlider excluded) so that a swipe starting on
        # those widgets keeps their own press handling. Binding to the root window
        # would let every widget's event bubble up to it, defeating the exclude list.
        self._now_playing_frame = tk.Frame(self, bg=COLORS["bg"])
        self._now_playing_frame.grid(row=0, column=0, sticky="nsew")
        self._now_playing_frame.grid_columnconfigure(0, weight=1)
        self._now_playing_frame.grid_rowconfigure(0, weight=3)  # album art area
        self._now_playing_frame.grid_rowconfigure(1, weight=0)  # track info
        self._now_playing_frame.grid_rowconfigure(2, weight=0)  # progress bar
        self._now_playing_frame.grid_rowconfigure(3, weight=0)  # time + volume
        self._now_playing_frame.grid_rowconfigure(4, weight=0)  # playback controls
        self._now_playing_frame.grid_rowconfigure(5, weight=0)  # status

        # Row 0: Album Art (center)
        self.album_art = AlbumArtLabel(self._now_playing_frame, size=300)
        self.album_art.grid(row=0, column=0, pady=(SPACING["xl"], SPACING["md"]))

        # Row 1: Track Info
        self.info_frame = tk.Frame(self._now_playing_frame, bg=COLORS["bg"])
        self.info_frame.grid(row=1, column=0, pady=SPACING["sm"])
        self.info_frame.grid_columnconfigure(0, weight=1)

        self.title_label = tk.Label(
            self.info_frame,
            text="No Track",
            font=FONTS["title"],
            fg=COLORS["fg"],
            bg=COLORS["bg"],
            wraplength=600,
        )
        self.title_label.pack(pady=SPACING["xs"])

        self.artist_label = tk.Label(
            self.info_frame,
            text="",
            font=FONTS["artist"],
            fg=COLORS["fg"],
            bg=COLORS["bg"],
            wraplength=600,
        )
        self.artist_label.pack(pady=SPACING["xs"])

        self.album_label = tk.Label(
            self.info_frame,
            text="",
            font=FONTS["album"],
            fg=COLORS["muted"],
            bg=COLORS["bg"],
            wraplength=600,
        )
        self.album_label.pack(pady=SPACING["xs"])

        # Row 2: Progress Bar
        self.progress_bar = ProgressBar(self._now_playing_frame, width=600, height=24)
        self.progress_bar.grid(row=2, column=0, pady=SPACING["md"])
        self.progress_bar.set_seek_callback(self._on_seek)

        # Row 3: Time + Volume
        self.time_volume_frame = tk.Frame(self._now_playing_frame, bg=COLORS["bg"])
        self.time_volume_frame.grid(row=3, column=0, pady=SPACING["sm"])
        self.time_volume_frame.grid_columnconfigure(1, weight=1)

        self.elapsed_label = tk.Label(
            self.time_volume_frame,
            text="00:00",
            font=FONTS["time"],
            fg=COLORS["fg"],
            bg=COLORS["bg"],
        )
        self.elapsed_label.grid(row=0, column=0, padx=SPACING["md"])

        self.volume_slider = VolumeSlider(
            self.time_volume_frame,
            orientation="horizontal",
            width=300,
            height=24,
        )
        self.volume_slider.set_volume_callback(self._on_volume_change)
        self.volume_slider.grid(row=0, column=1, padx=SPACING["md"])

        self.duration_label = tk.Label(
            self.time_volume_frame,
            text="00:00",
            font=FONTS["time"],
            fg=COLORS["fg"],
            bg=COLORS["bg"],
        )
        self.duration_label.grid(row=0, column=2, padx=SPACING["md"])

        # Row 4: Playback Controls
        self.controls_frame = tk.Frame(self._now_playing_frame, bg=COLORS["bg"])
        self.controls_frame.grid(row=4, column=0, pady=SPACING["lg"])

        self.prev_button = TouchButton(
            self.controls_frame,
            text="⏮",
            command=self._on_prev,
        )
        self.prev_button.pack(side=tk.LEFT, padx=SPACING["sm"], pady=SPACING["sm"])

        self.play_pause_button = TouchButton(
            self.controls_frame,
            text="▶",
            command=self._on_play_pause,
        )
        self.play_pause_button.pack(side=tk.LEFT, padx=SPACING["sm"], pady=SPACING["sm"])

        self.stop_button = TouchButton(
            self.controls_frame,
            text="⏹",
            command=self._on_stop,
        )
        self.stop_button.pack(side=tk.LEFT, padx=SPACING["sm"], pady=SPACING["sm"])

        self.next_button = TouchButton(
            self.controls_frame,
            text="⏭",
            command=self._on_next,
        )
        self.next_button.pack(side=tk.LEFT, padx=SPACING["sm"], pady=SPACING["sm"])

        self.stats_button = TouchButton(
            self.controls_frame,
            text="📊",
            command=self._toggle_stats,
        )
        # Only show stats button when statistics are enabled
        if self._stats is not None and self._stats.enabled:
            self.stats_button.pack(side=tk.LEFT, padx=SPACING["sm"], pady=SPACING["sm"])
        else:
            self.stats_button.pack_forget()

        self.discover_button = TouchButton(
            self.controls_frame,
            text="🔍",
            command=self._toggle_discover,
        )
        # Only show discover button when recommendation engine is available
        if self._discover is not None:
            self.discover_button.pack(side=tk.LEFT, padx=SPACING["sm"], pady=SPACING["sm"])
        else:
            self.discover_button.pack_forget()

        # Row 5: Status Label
        self.status_label = StatusLabel(self._now_playing_frame, text="Connecting…")
        self.status_label.grid(row=5, column=0, pady=SPACING["md"])

        # Row 6: Statistics frame (hidden by default)
        self._stats_frame = None
        self._stats_list = None
        # Row 6: Discover frame (hidden by default)
        self._discover_frame = None
        self._discover_content = None

        # Swipe navigation on the Now Playing content frame (Slice 3.1a Phase C).
        # bind_gestures binds the gesture recognizer on the content frame and all
        # its descendants (X11 implicit grab delivers motion/release to the pressed
        # widget, so binding only the root would miss presses on children). It is
        # deliberately NOT bound on the root window (self): events on any widget
        # bubble up to the root, so a root binding would see every press in the
        # app and the exclude list would not stop them.
        # Excluded: ProgressBar (seeks on <Button-1>) and VolumeSlider (changes
        # volume on <Button-1>) — a swipe starting on either must keep its own
        # press handling and must not navigate between screens.
        bind_gestures(
            self._now_playing_frame,
            self._recognizer,
            self._on_now_playing_gesture,
            exclude=(self.progress_bar, self.volume_slider),
        )

    # --- Event Handlers ---

    def _on_play_pause(self) -> None:
        """Toggle play/pause.

        Pausing does NOT end the play event: the same track may resume,
        and _update_ui() only calls record_play_start() when the file
        path changes. Closing the row here would leave the resumed
        listening unrecordable.
        """
        self.music_player.toggle_play()

    def _on_stop(self) -> None:
        """Stop playback."""
        success = self.music_player.stop()
        if success and self._stats is not None and self._stats.enabled:
            try:
                self._stats.record_play_end(completed=False)
                self._play_row_active = False
                # Trigger on_playback_complete hook for plugins
                if self._current_song:
                    self._trigger_hook(
                        "on_playback_complete",
                        {
                            "artist": self._current_song.get("artist", "").strip(),
                            "album": self._current_song.get("album", "").strip(),
                            "title": self._current_song.get("title", "").strip(),
                            "path": self._current_song.get("file", "").strip(),
                            "started_at": int(time.time()),
                        },
                        completed=False,
                        skipped=False,
                    )
            except Exception:
                pass

    def _on_prev(self) -> None:
        """Previous track."""
        success = self.music_player.previous()
        if success and self._stats is not None and self._stats.enabled:
            try:
                self._stats.record_play_end(skipped=True)
                self._play_row_active = False
                # Trigger on_playback_complete hook for plugins
                if self._current_song:
                    self._trigger_hook(
                        "on_playback_complete",
                        {
                            "artist": self._current_song.get("artist", "").strip(),
                            "album": self._current_song.get("album", "").strip(),
                            "title": self._current_song.get("title", "").strip(),
                            "path": self._current_song.get("file", "").strip(),
                            "started_at": int(time.time()),
                        },
                        completed=False,
                        skipped=True,
                    )
            except Exception:
                pass

    def _on_next(self) -> None:
        """Next track."""
        success = self.music_player.next()
        if success and self._stats is not None and self._stats.enabled:
            try:
                self._stats.record_play_end(skipped=True)
                self._play_row_active = False
                # Trigger on_playback_complete hook for plugins
                if self._current_song:
                    self._trigger_hook(
                        "on_playback_complete",
                        {
                            "artist": self._current_song.get("artist", "").strip(),
                            "album": self._current_song.get("album", "").strip(),
                            "title": self._current_song.get("title", "").strip(),
                            "path": self._current_song.get("file", "").strip(),
                            "started_at": int(time.time()),
                        },
                        completed=False,
                        skipped=True,
                    )
            except Exception:
                pass

    def _on_volume_change(self, volume: float) -> None:
        """Handle volume slider changes."""
        self.music_player.set_volume(int(volume * 100))

    def _on_seek(self, fraction: float) -> None:
        """Handle progress bar seek.

        Dispatch the seek to a background thread so MPD connection retries
        do not block the Tk event handler. The seek effect is immediate via
        MPD; UI is refreshed on the next poll iteration.
        """

        def _seek() -> None:
            try:
                status = self.music_player.get_status()
                duration = float(status.get("duration", 0))
                if duration > 0:
                    target_seconds = fraction * duration
                    self.music_player.seek(target_seconds)
            except Exception as e:
                logger.warning("Seek error: %s", e)
            # Schedule UI refresh on Tk thread
            self.after(0, self._refresh_ui)

        thread = threading.Thread(target=_seek, daemon=True)
        thread.start()
        # Mark a pending seek so that a dropped elapsed value on the next poll
        # is not misinterpreted as a play restart.
        self._seek_pending = True

    def _refresh_ui(self) -> None:
        """Refresh UI on Tk thread after a background seek."""
        # Force a poll to pick up the new position immediately.
        try:
            status = self.music_player.get_status()
            song = self.music_player.get_current_song()
            self._update_ui(status, song)
        except Exception as e:
            logger.warning("Refresh error: %s", e)

    # --- Statistics Screen (Slice 2.2) ---

    def _update_stats_button_visibility(self) -> None:
        """Show or hide stats and discover buttons based on availability."""
        if self._stats is not None and self._stats.enabled:
            self.stats_button.pack(side=tk.LEFT, padx=SPACING["sm"], pady=SPACING["sm"])
        else:
            self.stats_button.pack_forget()
        if self._discover is not None:
            self.discover_button.pack(side=tk.LEFT, padx=SPACING["sm"], pady=SPACING["sm"])
        else:
            self.discover_button.pack_forget()

    def _toggle_stats(self) -> None:
        """Toggle between now-playing view and statistics screen."""
        # Don't open an empty Stats screen when statistics are disabled
        if self._stats is None or not self._stats.enabled:
            return
        if self._showing_stats:
            self._show_screen("now_playing")
        else:
            self._show_screen("stats")

    def _toggle_discover(self) -> None:
        """Toggle between now-playing view and discover screen."""
        # Don't open Discover when recommendation engine is unavailable
        if self._discover is None:
            return
        if self._showing_discover:
            self._show_screen("now_playing")
        else:
            self._show_screen("discover")

    def _hide_all_screens_except(self, target: str) -> None:
        """Hide now-playing widgets, stats frame, and discover frame.

        Args:
            target: "stats", "discover", or "now_playing" — the one to keep showing.
        """
        # Hide now-playing content frame (always removed; caller re-grids it if needed)
        self._now_playing_frame.grid_remove()
        self.stats_button.set_text("📊")

        # Set discover button text based on target
        if target == "discover":
            self.discover_button.set_text("← Back")
        else:
            self.discover_button.set_text("🔍")

        # Hide stats and discover frames
        if self._stats_frame is not None:
            self._stats_frame.grid_remove()
        if self._discover_frame is not None:
            self._discover_frame.grid_remove()

    def _show_screen(self, target: str) -> None:
        """Switch to one screen: "now_playing", "stats", or "discover".

        The three screens share the root grid layout; only the target screen is
        gridded at a time. Now-playing widgets occupy rows 0-5, stats/discover
        frames occupy row 6.
        """
        if target == "stats":
            if self._stats is None or not self._stats.enabled:
                return
            self._hide_all_screens_except("stats")
            self._showing_stats = True
            self._showing_discover = False
            self.stats_button.set_text("← Back")
            if self._stats_frame is None:
                self._create_stats_frame()
            else:
                self._stats_frame.grid()
            self._refresh_stats_content()
        elif target == "discover":
            if self._discover is None:
                return
            self._hide_all_screens_except("discover")
            self._showing_discover = True
            self._showing_stats = False
            self.discover_button.set_text("← Back")
            if self._discover_frame is None:
                self._create_discover_frame()
            else:
                self._discover_frame.grid()
            self._refresh_discover_content()
        else:  # "now_playing"
            self._hide_all_screens_except("now_playing")
            self._showing_stats = False
            self._showing_discover = False
            self.stats_button.set_text("📊")
            self.discover_button.set_text("🔍")
            # Show now-playing content frame
            self._now_playing_frame.grid()

    def _on_swipe(self, direction: str, velocity: float, source=None) -> None:
        """Navigate between screens on a horizontal swipe.

        left  -> advance (Now Playing -> Stats -> Discover)
        right -> retreat (Discover -> Stats -> Now Playing)
        """
        if direction == "left":
            if self._showing_discover:
                return  # already on the last screen
            if self._showing_stats:
                self._show_screen("discover")
            else:
                self._show_screen("stats")
        elif direction == "right":
            if self._showing_discover:
                self._show_screen("stats")
            elif self._showing_stats:
                self._show_screen("now_playing")
            # else: already on now playing, nothing to retreat to

    def _on_now_playing_gesture(self, name: str, *args, source=None) -> None:
        """Gesture handler for the Now Playing content frame.

        Only swipes are meaningful here (advance/retreat between screens). Press,
        drag and tap on now-playing widgets are handled by the widgets themselves.
        """
        if name == "swipe":
            direction, velocity = args
            self._on_swipe(direction, velocity)

    # -- Backward-compatible wrappers (tests still reference these) --

    def _show_stats_view(self) -> None:
        """Show stats view, hide now-playing widgets (delegates to _show_screen)."""
        self._show_screen("stats")

    def _show_now_playing_view(self) -> None:
        """Show now-playing widgets, hide stats and discover (delegates to _show_screen)."""
        self._show_screen("now_playing")

    def _show_discover_view(self) -> None:
        """Show discover view, hide now-playing widgets (delegates to _show_screen)."""
        self._show_screen("discover")

    def _create_stats_frame(self) -> None:
        """Create the stats frame with all stats content."""
        if self._stats is None:
            return

        self._stats_frame = tk.Frame(self, bg=COLORS["bg"])
        self._stats_frame.grid(row=6, column=0, columnspan=1, pady=SPACING["lg"], padx=SPACING["md"], sticky="nsew")

        # Title
        tk.Label(
            self._stats_frame,
            text="📊 Play Statistics",
            font=FONTS["title"],
            fg=COLORS["fg"],
            bg=COLORS["bg"],
        ).pack(pady=SPACING["sm"])

        # Scrollable stats list (Slice 3.1a replaced the hand-rolled canvas +
        # per-label drag bindings with ScrollList, which binds the canvas and
        # rows itself and handles mouse wheel + touch drag).
        self._stats_list = ScrollList(self._stats_frame)
        # Wire horizontal swipe to screen navigation.
        self._stats_list.on_swipe(self._on_swipe)
        self._stats_list.pack(fill=tk.BOTH, expand=True, padx=SPACING["md"], pady=SPACING["sm"])

        # Bottom row: back button + export status label.
        bottom_frame = tk.Frame(self._stats_frame, bg=COLORS["bg"])
        bottom_frame.pack(side=tk.BOTTOM, pady=SPACING["sm"], padx=SPACING["md"])

        TouchButton(
            bottom_frame,
            text="← Back",
            width=120,
            command=self._toggle_stats,
        ).pack(side=tk.LEFT, padx=SPACING["sm"])

        self._stats_export_status = tk.Label(
            bottom_frame,
            text="",
            font=FONTS["status"],
            fg=COLORS["muted"],
            bg=COLORS["bg"],
            justify=tk.LEFT,
        )
        self._stats_export_status.pack(side=tk.RIGHT, fill=tk.X)

    def _render_stats_row(self, parent, item: Dict[str, Any]) -> tk.Widget:
        """Render a single stats row in the ScrollList."""
        if item["type"] == "header":
            return tk.Label(
                parent,
                text=item["text"],
                font=FONTS["artist"],
                fg=COLORS["accent"],
                bg=COLORS["bg"],
                anchor="w",
            )
        if item["type"] == "text":
            return tk.Label(
                parent,
                text=item["text"],
                font=FONTS["status"],
                fg=COLORS["fg"],
                bg=COLORS["bg"],
                anchor="w",
                wraplength=400,
            )
        if item["type"] == "action" and item.get("kind") == "export_csv":
            return TouchButton(
                parent,
                text="Export CSV",
                width=120,
                command=self._export_stats_csv,
            )
        return tk.Frame(parent)

    def _export_stats_csv(self) -> None:
        """Export play statistics to CSV and show the result in the status label."""
        if self._stats is None:
            return
        try:
            csv_path = self._stats.export_csv()
            if csv_path:
                self._stats_export_status.config(
                    text=f"Exported to: {csv_path}", fg=COLORS["warning"]
                )
            else:
                self._stats_export_status.config(
                    text="Export failed: check disk space/permissions",
                    fg=COLORS["danger"],
                )
        except Exception as e:
            logger.warning("CSV export failed: %s", e)
            self._stats_export_status.config(
                text="Export failed: check disk space/permissions",
                fg=COLORS["danger"],
            )

    def _format_history_row(self, h: Dict[str, Any]) -> str:
        """Format one recent-history entry as a single display line.

        Kept as a helper so the per-row history is easy to test and so the
        f-string never nests its own quote type (Python 3.8-3.11 rule).
        """
        ended_at = h.get("ended_at")
        if ended_at:
            stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(ended_at))
        else:
            stamp = "(in progress)"
        artist = h.get("artist") or h.get("file") or "(unknown)"
        album = h.get("album") or "(unknown)"
        title = h.get("title") or h.get("file") or "(unknown)"
        return f"{stamp}: {artist} - {album} ({title})"

    def _refresh_stats_content(self) -> None:
        """Refresh stats content with latest data."""
        if self._stats is None or not hasattr(self, "_stats_list"):
            return
        # Clear any stale export message from a previous view.
        self._stats_export_status.config(text="", fg=COLORS["muted"])

        items: List[Dict[str, Any]] = []

        # Top Artists
        artist_playcounts = self._stats.get_artist_playcounts()
        if artist_playcounts:
            items.append({"type": "header", "text": "Top Artists"})
            for a, c in list(artist_playcounts.items())[:5]:
                items.append({"type": "text", "text": f"{a}: {c} plays"})

        # Top Albums
        album_playcounts = self._stats.get_album_playcounts()
        if album_playcounts:
            items.append({"type": "header", "text": "Top Albums"})
            for (a, al), c in list(album_playcounts.items())[:5]:
                items.append({"type": "text", "text": f"{a} - {al}: {c} plays"})

        # Skip Rate
        skip_rates = self._stats.get_skip_rate()
        if skip_rates:
            items.append({"type": "header", "text": "Skip Rate"})
            for a, r in list(skip_rates.items())[:5]:
                items.append({"type": "text", "text": f"{a}: {r:.0f}%"})

        # Listening Time Heatmap
        heatmap = self._stats.get_listening_time_heatmap()
        if heatmap:
            items.append({"type": "header", "text": "Listening Time (by day/hour)"})
            day_names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
            for day_idx in range(7):
                if heatmap[day_idx]:
                    hours = ", ".join([f"{h}:00={m}min" for h, m in sorted(heatmap[day_idx].items())])
                    items.append({"type": "text", "text": f"{day_names[day_idx]}: {hours}"})

        # Most Played Tracks
        top_tracks = self._stats.get_top_tracks(20)
        if top_tracks:
            items.append({"type": "header", "text": "Most Played Tracks"})
            for t in top_tracks[:10]:
                items.append({
                    "type": "text",
                    "text": f"{t['artist'] or t['file'] or '(unknown)'} - {t['album'] or '(unknown)'}: {t['title'] or t['file'] or '(unknown)'} ({t['play_count']} plays)",
                })

        # Recent History - one row per play so the list can scroll through it.
        recent_history = self._stats.get_recent_history(20)
        if recent_history:
            items.append({"type": "header", "text": "Recent History"})
            for h in recent_history[:20]:
                items.append({"type": "text", "text": self._format_history_row(h)})

        # Export CSV action row (rendered as a TouchButton via _render_stats_row).
        items.append({"type": "action", "kind": "export_csv"})

        # Render the stats rows into the ScrollList.
        self._stats_list.set_items(items, self._render_stats_row)

    # --- Discover Screen (Slice 3.2) ---

    def _create_discover_frame(self) -> None:
        """Create the discover frame with a single ScrollList for all sections."""
        if self._discover is None:
            return

        self._discover_frame = tk.Frame(self, bg=COLORS["bg"])
        self._discover_frame.grid(row=6, column=0, columnspan=1, pady=SPACING["lg"], padx=SPACING["md"], sticky="nsew")

        # Title
        tk.Label(
            self._discover_frame,
            text="🔍 Discover",
            font=FONTS["title"],
            fg=COLORS["fg"],
            bg=COLORS["bg"],
        ).pack(pady=SPACING["sm"])

        # Single ScrollList holding all sections as rows
        self._discover_list = ScrollList(self._discover_frame)
        # Wire horizontal swipe to screen navigation.
        self._discover_list.on_swipe(self._on_swipe)
        self._discover_list.pack(fill=tk.BOTH, expand=True, padx=SPACING["md"], pady=SPACING["sm"])

        # Message label for Play Next / Add to Queue results
        self._discover_play_next_msg = tk.Label(
            self._discover_frame,
            text="",
            font=FONTS["status"],
            fg=COLORS["muted"],
            bg=COLORS["bg"],
        )
        self._discover_play_next_msg.pack(side=tk.BOTTOM, pady=SPACING["sm"], fill=tk.X)

        # Back button
        TouchButton(
            self._discover_frame,
            text="← Back",
            width=120,
            command=self._toggle_discover,
        ).pack(side=tk.BOTTOM, pady=SPACING["sm"])

    def _refresh_discover_content(self) -> None:
        """Refresh discover content with latest data from recommendation engine.

        Builds a flat list of items (headers + actions) across all four sections,
        rendered as a single ScrollList to avoid nested scrolling issues.

        Each section is capped at DISCOVER_SECTION_LIMIT (50) action rows, so
        the total across four sections never exceeds DISCOVER_ROW_LIMIT (200).
        If any section is truncated, a trailing "… More" action row is appended.
        """
        if self._discover is None or not hasattr(self, "_discover_list"):
            return

        items: List[Dict[str, Any]] = []

        def _cap_section(actions: List[Dict[str, Any]], section_label: str) -> None:
            """Append section actions (capped) and add a user-facing "More" label if truncated."""
            total = len(actions)
            if total > DISCOVER_SECTION_LIMIT:
                items.append({
                    "type": "action",
                    "kind": "more",
                    "label": f"Showing {DISCOVER_SECTION_LIMIT} of {total} {section_label}",
                })
                actions = actions[:DISCOVER_SECTION_LIMIT]
            for a in actions:
                if len(items) >= DISCOVER_ROW_LIMIT:
                    break
                items.append(a)

        # Section 1: Play Similar (similar artists to current track's artist)
        if self._current_song is not None:
            artist = self._current_song.get("artist", "").strip()
            if artist:
                similar = self._discover.get_similar_artists(artist, limit=10)
                if similar:
                    items.append({"type": "header", "text": f"Play Similar to {artist}"})
                    _cap_section([
                        {
                            "type": "action",
                            "kind": "similar_artist",
                            "label": f"🎵 {s['artist']} ({s['score']} plays)",
                            "artist": s['artist'],
                        }
                        for s in similar
                    ], "similar artists")

        # Section 2: Genre Radio (distinct genres from library)
        if len(items) < DISCOVER_ROW_LIMIT:
            genres = self._discover.get_genres()
            if genres:
                items.append({"type": "header", "text": "Genre Radio"})
                _cap_section([
                    {
                        "type": "action",
                        "kind": "genre_radio",
                        "label": f"📻 {g} Radio",
                        "genre": g,
                    }
                    for g in genres
                ], "genres")

        # Section 3: Revisit (albums not played in 30+ days)
        if len(items) < DISCOVER_ROW_LIMIT:
            candidates = self._discover.get_revisit_candidates(days=30)
            if candidates:
                items.append({"type": "header", "text": "Revisit (30+ days)"})
                _cap_section([
                    {
                        "type": "action",
                        "kind": "track",
                        "label": os.path.basename(path),
                        "path": path,
                    }
                    for path in candidates
                ], "albums")

        # Section 4: New to You (library artists never played)
        if len(items) < DISCOVER_ROW_LIMIT:
            new_artists = self._discover.get_new_to_you()
            if new_artists:
                items.append({"type": "header", "text": "New to You"})
                _cap_section([
                    {
                        "type": "action",
                        "kind": "artist",
                        "label": f"👤 {a}",
                        "artist": a,
                    }
                    for a in sorted(new_artists)
                ], "artists")

        self._discover_list.set_items(items, self._render_discover_row)

    def _render_discover_row(self, parent, item: Dict[str, Any]) -> tk.Widget:
        """Render a single row in the Discover ScrollList.

        Supports item types: "header" (label) and "action" (Play Next +
        Add to Queue buttons). Each action row shows two ≥48px controls:
        - "Play Next" inserts after the current track (appends when stopped)
        - "Add to Queue" appends to the end of the queue
        Tapping either does not interrupt current playback.
        """
        from ui.widget import TouchButton
        if item["type"] == "header":
            return tk.Label(
                parent,
                text=item["text"],
                font=FONTS["artist"],
                fg=COLORS["accent"],
                bg=COLORS["bg"],
                anchor="w",
            )
        elif item["type"] == "action" and item.get("kind") == "more":
            # Informational row: more items exist but browsing is not wired yet.
            return tk.Label(
                parent,
                text=item["label"],
                font=FONTS["status"],
                fg=COLORS["muted"],
                bg=COLORS["bg"],
                anchor="w",
            )
        elif item["type"] == "action":
            # Two buttons: Play Next (inserts after current track) and Add to
            # Queue (appends to end). Both run on background threads to avoid
            # freezing the UI, and neither interrupts current playback.
            # Each is at least the 48px minimum touch target (TOUCH_TARGET_SIZE).
            # Show the recommendation label between the two controls.
            # Play Next stays at ~120px; Add to Queue widened to ~140px so
            # its text fits in a 480px window.
            play_next_width = max(TOUCH_TARGET_SIZE, 120)
            add_queue_width = max(TOUCH_TARGET_SIZE, 140)
            # Horizontally pack the two buttons with small spacing inside a frame
            frame = tk.Frame(parent, bg=COLORS["bg"])
            play_next_btn = TouchButton(
                frame,
                text="Play Next",
                width=play_next_width,
                command=lambda i=item: self._play_next_discover_item(i),
            )
            # Show the recommendation name (artist/genre/track) beside the controls
            label_text = item.get("label", "")
            label = tk.Label(
                frame,
                text=label_text,
                font=FONTS["status"],
                fg=COLORS["muted"],
                bg=COLORS["bg"],
                anchor="w",
            )
            add_queue_btn = TouchButton(
                frame,
                text="Add to Queue",
                width=add_queue_width,
                command=lambda i=item: self._add_discover_item_to_queue(i),
            )
            play_next_btn.pack(side=tk.LEFT, padx=2)
            label.pack(side=tk.LEFT, padx=2, fill=tk.X, expand=True)
            add_queue_btn.pack(side=tk.LEFT, padx=2)
            return frame
        return tk.Frame(parent)

    # --- Callback handlers for Discover actions ---

    def _add_discover_item_to_queue(self, item: Dict[str, Any]) -> None:
        """Add a Discover item's tracks to the queue without clearing or playing.

        Runs the path resolution and MPD call on a background thread so the
        UI never freezes while looking up (e.g. Genre Radio with many tracks).
        """
        if self._discover is None or self.music_player is None:
            return

        # Defer path resolution to the worker thread so the dashboard stays
        # responsive while the recommendation engine looks up tracks.
        thread = threading.Thread(
            target=self._add_discover_paths_worker,
            args=(item,),
            daemon=True,
        )
        thread.start()

    def _add_discover_paths_worker(self, item: Dict[str, Any]) -> None:
        """Resolve paths for an item and append them in one batch."""
        if self._discover is None or self.music_player is None:
            return

        paths = self._paths_for_discover_item(item)
        if not paths:
            try:
                self.after(0, lambda: self._report_add_result([], paths))
            except RuntimeError:
                pass
            return

        self._append_paths_to_queue(paths)

    def _append_paths_to_queue(self, paths: List[str]) -> None:
        """Append paths to the MPD queue on a background thread (no clear, no play).

        Uses MusicPlayer.add_tracks to add the batch in order, and a lock so
        two quick taps (two background threads) append their batches
        sequentially rather than interleaving their tracks together in the
        queue.
        """
        if self.music_player is None:
            return
        with self._queue_lock:
            # add_tracks appends the batch in order and returns the ids.
            song_ids = self.music_player.add_tracks(paths)

        # Report outcome on the UI thread (tolerant if main loop isn't running)
        try:
            self.after(0, lambda: self._report_add_result(paths, song_ids))
        except RuntimeError:
            pass

    def _report_add_result(self, paths: List[str], song_ids: List[str]) -> None:
        """Update the Discover screen status label with Add to Queue outcome."""
        successes = sum(1 for sid in song_ids if sid)
        failures = len(paths) - successes

        if successes == len(paths):
            msg = f"Add to Queue: added {successes} track{'s' if successes != 1 else ''}"
        elif successes > 0:
            msg = f"Add to Queue: added {successes} of {len(paths)} tracks ({failures} failed)"
        else:
            msg = f"Add to Queue: failed to add any tracks"

        # Write to the Discover message label
        if hasattr(self, '_discover_play_next_msg') and self._discover_play_next_msg is not None:
            try:
                self._discover_play_next_msg.config(text=msg)
                # Cancel any pending clear and schedule a fresh one
                if hasattr(self, '_play_next_msg_after') and self._play_next_msg_after:
                    try:
                        self.after_cancel(self._play_next_msg_after)
                    except Exception:
                        pass
                self._play_next_msg_after = self.after(3000, lambda: self._discover_play_next_msg.config(text=""))
            except Exception:
                pass  # frame may have been destroyed

    def _play_next_discover_item(self, item: Dict[str, Any]) -> None:
        """Play a Discover item next (insert after current track).

        Uses MPD `addid` to insert the track immediately after the current
        song. When stopped, appends to the end of the queue instead. Runs on
        a background thread so the UI never freezes, and never interrupts
        current playback.
        """
        if self._discover is None or self.music_player is None:
            return

        # Defer path resolution to the worker thread so the dashboard stays
        # responsive while the recommendation engine looks up tracks.
        thread = threading.Thread(
            target=self._play_next_paths_worker,
            args=(item,),
            daemon=True,
        )
        thread.start()

    def _paths_for_discover_item(self, item: Dict[str, Any]) -> List[str]:
        """Return the queueable paths for a Discover item, capped to the limit.

        Looks up tracks through the recommendation engine. Called from worker
        threads so path resolution does not block the UI.
        """
        kind = item.get("kind")
        paths: List[str] = []

        if kind == "similar_artist":
            paths = self._discover.get_tracks_by_artist(item["artist"], limit=20)
        elif kind == "genre_radio":
            paths = self._discover.get_genre_radio(item["genre"])
        elif kind == "track":
            paths = [item["path"]]
        elif kind == "artist":
            paths = self._discover.get_tracks_by_artist(item["artist"], limit=20)
        elif kind == "more":
            return []

        return paths[:DISCOVER_QUEUE_LIMIT]

    def _play_next_paths_worker(self, item: Dict[str, Any]) -> None:
        """Resolve paths and insert them as one batch under the queue lock.

        Uses insert_tracks_after_current to preserve the recommendation order
        when playing/paused (inserts after current) and when stopped (appends).
        """
        if self._discover is None or self.music_player is None:
            return

        paths = self._paths_for_discover_item(item)
        if not paths:
            try:
                self.after(0, lambda: self._report_play_next_result([], []))
            except RuntimeError:
                pass
            return

        self._play_next_paths(paths)

    def _play_next_paths(self, paths: List[str]) -> None:
        """Insert multiple paths after the current track on a background thread.

        Uses MusicPlayer.insert_tracks_after_current so tracks are placed at
        position (current_position + 1 + n), preserving their order. When
        the player is stopped, tracks are appended to the end instead.
        Reports the result via a status label on the Discover frame.
        """
        if self.music_player is None:
            return
        with self._queue_lock:
            # Use batch insertion to preserve order and avoid per-path reconnects
            song_ids = self.music_player.insert_tracks_after_current(paths)

        # Report outcome on the UI thread (tolerant if main loop isn't running)
        try:
            self.after(0, lambda: self._report_play_next_result(paths, song_ids))
        except RuntimeError:
            pass

    def _report_play_next_result(self, paths: List[str], song_ids: List[str]) -> None:
        """Update the Discover screen status with Play Next outcome.

        Shows how many tracks were added successfully and how many failed.
        Writes to a dedicated message label in the Discover frame, not
        status_label (which is a canvas and cannot display text).
        """
        # Count successes and failures
        successes = sum(1 for sid in song_ids if sid)
        failures = len(paths) - successes

        if successes == len(paths):
            msg = f"Play Next: added {successes} track{'s' if successes != 1 else ''}"
        elif successes > 0:
            msg = f"Play Next: added {successes} of {len(paths)} tracks ({failures} failed)"
        else:
            msg = f"Play Next: failed to add any tracks"

        # Write to the Discover message label; guard against stale frame
        if hasattr(self, '_discover_frame') and self._discover_frame is not None:
            try:
                self._discover_play_next_msg.config(text=msg)
                # Cancel any pending clear and schedule a fresh one
                if hasattr(self, '_play_next_msg_after') and self._play_next_msg_after:
                    try:
                        self.after_cancel(self._play_next_msg_after)
                    except Exception:
                        pass
                self._play_next_msg_after = self.after(3000, lambda: self._discover_play_next_msg.config(text=""))
            except Exception:
                pass  # frame may have been destroyed

    def _clear_play_next_msg(self) -> None:
        """Clear the Play Next message from the Discover frame."""
        if hasattr(self, '_discover_play_next_msg') and self._discover_play_next_msg is not None:
            try:
                self._discover_play_next_msg.config(text="")
            except Exception:
                pass

    # --- Polling Loop ---

    def _start_poll_loop(self) -> None:
        """Start background polling thread."""
        self._polling = True
        self._poll_thread = threading.Thread(target=self._poll_loop, daemon=True)
        self._poll_thread.start()

    def _poll_loop(self) -> None:
        """Background thread that polls MPD every 1 second."""
        while self._polling:
            try:
                self._fetch_and_schedule_update()
            except Exception as e:
                logger.warning("Poll loop error: %s", e)
            time.sleep(1.0)

    def _fetch_and_schedule_update(self) -> None:
        """Fetch MPD status and schedule UI update on main thread."""
        try:
            status = self.music_player.get_status()
            song = self.music_player.get_current_song()
            self.after(0, lambda: self._update_ui(status, song))
        except Exception as e:
            logger.warning("Fetch error: %s", e)

    @staticmethod
    def _map_mpd_state(state: str) -> str:
        """Map MPD state strings to StatusLabel state names.

        MPD uses: play, pause, stopped (and others like play, pause, stop)
        StatusLabel accepts: playing, paused, stopped, connecting, unknown
        """
        mapping = {
            "play": "playing",
            "pause": "paused",
            "stop": "stopped",
            "stopped": "stopped",
            "pause": "paused",
            "play": "playing",
        }
        return mapping.get(state, "unknown")

    @staticmethod
    def _completion_threshold(duration: float) -> float:
        """Return the elapsed-seconds threshold at which a track counts as completed.

        Uses 90% of the track length, but never less than 2 seconds below the
        end and never below 1 second. The floor stops very short tracks
        (duration <= 2s) from being marked complete the instant they start.
        """
        if duration <= 0:
            return float("inf")  # unknown length: never auto-complete
        return max(1.0, min(duration * 0.9, duration - 2.0))

    def _maybe_cleanup(self) -> None:
        """Run PlayStats cleanup (close old open plays + enforce max size).

        Called after a play row is finalized, not on every poll, so the size
        prune runs only when a play actually ends.
        """
        if self._stats is None or not self._stats.enabled:
            return
        try:
            self._stats.cleanup()
        except Exception as e:
            logger.warning("stats cleanup failed: %s", e)

    def _update_ui(self, status: Dict[str, Any], song: Dict[str, Any]) -> None:
        """Update UI elements on main thread."""
        # Update status
        state = self._map_mpd_state(status.get("state", "unknown"))
        self.status_label.set_state(state)

        # Update play/pause button
        if state == "playing":
            self.play_pause_button.set_text("⏸")
            self.status_label.set_state("playing")
        elif state == "paused":
            self.play_pause_button.set_text("▶")
            self.status_label.set_state("paused")
        else:
            self.play_pause_button.set_text("▶")
            self.status_label.set_state("stopped")

        # Update volume
        volume = int(status.get("volume", 0))
        self.volume_slider.set_volume(volume / 100.0)

        # Update progress bar
        elapsed = float(status.get("elapsed", 0))
        duration = float(status.get("duration", 0))
        if duration > 0:
            self.progress_bar.set_progress(elapsed / duration)
        else:
            self.progress_bar.set_progress(0.0)

        # Update time labels
        self.elapsed_label.config(text=self._format_time(elapsed))
        self.duration_label.config(text=self._format_time(duration))

        # A failed get_status() returns state="unknown" with elapsed/duration 0.
        # Treat that poll as unusable rather than as a real stop: acting on it
        # would close the active row (and the next poll would reopen it),
        # splitting one play into two.
        if state == "unknown" and status.get("state") in (None, "unknown"):
            # Still refresh the status label, but leave all playback/stats
            # state untouched until a valid status reply arrives.
            self.status_label.set_state("unknown")
            return

        # Check for song change
        song_file = song.get("file", "")
        previous_song = self._current_song
        previous_file = None if previous_song is None else previous_song.get("file", "")
        # Use MPD's queue-entry id to detect repeated plays of the same file.
        # `id` is present in currentsong() and changes even when `file` stays
        # the same (repeat-one / same file in consecutive queue entries).
        song_id = song.get("id") or song.get("file")
        previous_id = None if previous_song is None else (previous_song.get("id") or previous_song.get("file"))

        song_changed = song_id != previous_id
        # Unknown poll: get_current_song() returns {} when MPD fails or nothing
        # is playing. Keep the active row and _current_song as they are — an
        # empty reply is not evidence that the track ended.
        song_unknown = not bool(song_file)

        # Detect transitions into active playback (stopped/paused -> playing).
        prev_state = self._prev_state
        transition_into_play = (state == "playing" and prev_state != "playing")
        # A transition out of playing (or paused) into stopped ends the play even
        # when the queue entry is unchanged. Handle it explicitly so a stop from
        # another client finalizes the row as "stopped" (instead of being
        # misread as a restart/skip) and a later replay opens a fresh row.
        stopped_transition = (
            state in ("stopped", "unknown")
            and prev_state in ("playing", "paused")
            and not song_changed
        )

        # Detect repeat-one: same queue-entry ID but elapsed dropped sharply.
        # Suppress when a user-initiated seek is pending (a backward seek also
        # drops elapsed sharply).
        prev_elapsed = self._last_elapsed
        prev_duration = self._last_duration
        seek_pending = self._seek_pending
        # Consume the seek guard only once the background seek has been applied
        # and its resulting position has been observed.
        self._seek_pending = False
        if song_changed:
            self._playback_restarted = False
        elif seek_pending:
            # A seek caused the elapsed change, not a restart.
            self._playback_restarted = False
        elif song_id == previous_id and prev_elapsed is not None and prev_elapsed > 5:
            self._playback_restarted = elapsed < prev_elapsed * 0.5
        else:
            self._playback_restarted = False

        # Always update the baselines for the next poll.
        self._last_elapsed = elapsed
        self._last_duration = duration
        self._prev_state = state

        # Empty reply handling.
        if song_unknown:
            if state in ("playing", "paused"):
                return
            if self._current_song is not None or self._play_row_active:
                if self._play_row_active and self._stats is not None and self._stats.enabled:
                    completed = (
                        prev_elapsed is not None
                        and prev_duration > 0
                        and prev_elapsed >= self._completion_threshold(prev_duration)
                    )
                    try:
                        self._stats.record_play_end(completed=completed, skipped=False)
                    except Exception as e:
                        logger.warning("record_play_end failed: %s", e)
                    # Trigger on_playback_complete hook for plugins
                    if self._current_song:
                        self._trigger_hook(
                            "on_playback_complete",
                            {
                                "artist": self._current_song.get("artist", "").strip(),
                                "album": self._current_song.get("album", "").strip(),
                                "title": self._current_song.get("title", "").strip(),
                                "path": self._current_song.get("file", "").strip(),
                                "started_at": int(time.time()),
                            },
                            completed=completed,
                            skipped=False,
                        )
                    self._play_row_active = False
                    self._maybe_cleanup()
                self._current_song = None
                self._update_track_info({})
                self._art_fetch_thread = None
                self._art_fetch_target = None
                self.album_art.clear_art()
            return

        # Finalize the previous row when the queue entry changed, playback
        # restarted (repeat-one), or playback stopped while this entry was
        # still loaded.
        should_finalize = (
            song_changed or self._playback_restarted or stopped_transition
        ) and self._play_row_active
        if should_finalize and self._stats is not None and self._stats.enabled:
            completed = (
                prev_elapsed is not None
                and prev_duration > 0
                and prev_elapsed >= self._completion_threshold(prev_duration)
            )
            try:
                if stopped_transition:
                    self._stats.record_play_end(completed=completed, skipped=False)
                else:
                    self._stats.record_play_end(completed=completed, skipped=not completed)
            except Exception as e:
                logger.warning("record_play_end failed: %s", e)
            self._play_row_active = False
            self._maybe_cleanup()
            # Trigger on_playback_complete hook for plugins
            if self._current_song:
                self._trigger_hook(
                    "on_playback_complete",
                    {
                        "artist": self._current_song.get("artist", "").strip(),
                        "album": self._current_song.get("album", "").strip(),
                        "title": self._current_song.get("title", "").strip(),
                        "path": self._current_song.get("file", "").strip(),
                        "started_at": int(time.time()),
                    },
                    completed=completed,
                    skipped=not completed,
                )

        # Open a new row only when playback is actually active (state ==
        # "playing"). Stopped/paused tracks never open a row.
        should_open = (
            not self._play_row_active
            and bool(song_file)
            and state == "playing"
            and self._stats is not None
            and self._stats.enabled
            and (song_changed or self._playback_restarted or transition_into_play)
        )
        if should_open:
            song_for_stats = dict(song)
            if duration > 0:
                song_for_stats["duration"] = duration
            try:
                result = self._stats.record_play_start(song_for_stats)
                if result:
                    self._play_row_active = True
                    # Fire on_song_change right after the play row is opened so
                    # the plugin tracks listening starts (started_at) even for
                    # stop→replay of the same queue entry, which does not produce
                    # a song-change transition on its own. Skip if the display
                    # block will fire it for a genuine song change.
                    if not song_changed:
                        self._trigger_hook(
                            "on_song_change",
                            {
                                "artist": song.get("artist", "").strip(),
                                "album": song.get("album", "").strip(),
                                "title": song.get("title", "").strip(),
                                "path": song.get("file", "").strip(),
                                "started_at": int(time.time()),
                            },
                        )
                self._playback_restarted = False
            except Exception as e:
                logger.warning("record_play_start failed: %s", e)

        # Track-display updates are tied to an actual song change only.
        if song_changed:
            self._current_song = song
            self._update_track_info(song)
            self._fetch_album_art(song)
            # Trigger on_song_change hook for plugins (e.g. recommendation engine)
            self._trigger_hook(
                "on_song_change",
                {
                    "artist": song.get("artist", "").strip(),
                    "album": song.get("album", "").strip(),
                    "title": song.get("title", "").strip(),
                    "path": song.get("file", "").strip(),
                    "started_at": int(time.time()),
                },
            )
            # Note: the hook is also fired in the should_open block above, but
            # only when the row opens without a song change (stop→replay,
            # repeat-one restart). song_changed here means the display block
            # handles it, so the guard `if not song_changed` in should_open
            # prevents a double fire for the same row.

    def _trigger_hook(self, event_name: str, *args, **kwargs) -> None:
        """Trigger an event hook on the plugin manager (if present).

        Plugins register hooks via MusicPlayerPlugin.register_hook(), and
        PluginManager.trigger_hook dispatches them. This is a thin wrapper
        so the dashboard doesn't need to know about the plugin manager's
        internal dispatch path.
        """
        if self.plugin_manager is None:
            return
        try:
            self.plugin_manager.trigger_hook(event_name, *args, **kwargs)
        except Exception as e:
            logger.warning("trigger_hook(%s) failed: %s", event_name, e)

    def _format_time(self, seconds: float) -> str:
        """Format seconds as MM:SS or HH:MM:SS."""
        seconds = int(seconds)
        hours = seconds // 3600
        minutes = (seconds % 3600) // 60
        secs = seconds % 60
        if hours > 0:
            return f"{hours}:{minutes:02d}:{secs:02d}"
        return f"{minutes}:{secs:02d}"

    def _update_track_info(self, song: Dict[str, Any]) -> None:
        """Update track info labels."""
        self.title_label.config(text=song.get("title", "Unknown"))
        self.artist_label.config(text=song.get("artist", "Unknown Artist"))
        self.album_label.config(text=song.get("album", "Unknown Album"))

    def _fetch_album_art(self, song: Dict[str, Any]) -> None:
        """Fetch album art in background thread.

        Retains the latest track's request while a fetch is active.
        When a fetch completes, rejects the result if the track no longer
        matches _current_song, then starts a new fetch for the current track.
        """
        file_path = song.get("file", "")
        if not file_path:
            self.after(0, self.album_art.clear_art)
            return

        # If a fetch is already in progress, update the target to the latest song
        # and let the current fetch complete (it will be rejected on completion)
        if self._art_fetch_thread and self._art_fetch_thread.is_alive():
            self._art_fetch_target = file_path
            return

        # No active fetch - start a new one for this song
        self._art_fetch_target = file_path

        def fetch_art():
            target_path = file_path
            if not target_path:
                self.after(0, self.album_art.clear_art)
                return

            # Resolve absolute path using core.player._resolve_song_path logic
            music_dir = _get_mpd_music_dir(self.config)
            abs_file_path = _resolve_song_path(target_path, music_dir)

            art_path = self.artwork_cache.get_art(abs_file_path)
            if art_path:
                try:
                    from PIL import Image, ImageTk
                    img = Image.open(art_path)
                    img = img.resize((300, 300), Image.Resampling.LANCZOS)
                    photo = ImageTk.PhotoImage(img)
                    # Only apply if this is still the current track
                    self.after(0, lambda: self._on_art_fetched(target_path, photo))
                except Exception as e:
                    logger.warning("Failed to load album art: %s", e)
                    self.after(0, lambda: self._on_art_fetched(target_path, None))
            else:
                self.after(0, lambda: self._on_art_fetched(target_path, None))

        self._art_fetch_thread = threading.Thread(target=fetch_art, daemon=True)
        self._art_fetch_thread.start()

    def _on_art_fetched(self, fetched_path: str, photo: Optional[object]) -> None:
        """Handle completion of an artwork fetch.

        Rejects the result if the fetched track no longer matches _current_song.
        If rejected and there's a newer pending target, starts a fetch for that.
        """
        current_path = self._current_song.get("file", "") if self._current_song else ""
        if fetched_path != current_path:
            # Stale fetch - discard and check if we should start a new one
            if self._art_fetch_target and self._art_fetch_target != fetched_path:
                # Clear the worker handle so the new fetch's is_alive() guard
                # in _fetch_album_art doesn't block because A's thread is
                # still alive while we're in its completion callback.
                self._art_fetch_thread = None
                # There's a newer target pending - start fetch for it
                self._fetch_album_art({"file": self._art_fetch_target})
            return

        # Fresh result for current track
        if photo:
            self.album_art.set_art(photo)
        else:
            self.album_art.clear_art()

    def _on_close(self) -> None:
        """Handle window close."""
        self._polling = False
        if self._poll_thread:
            self._poll_thread.join(timeout=2.0)
        # Close any play row still open so quitting mid-track does not leave
        # an unbounded open row behind.
        if (self._play_row_active
                and self._stats is not None and self._stats.enabled):
            try:
                self._stats.record_play_end(completed=False)
                self._play_row_active = False
            except Exception as e:
                logger.warning("record_play_end on close failed: %s", e)
        if self._stats is not None:
            try:
                self._stats.cleanup()
            except Exception as e:
                logger.warning("stats cleanup failed: %s", e)
            try:
                self._stats.close()
            except Exception as e:
                logger.warning("stats close failed: %s", e)
        self.destroy()


def run_dashboard(
    music_player: MusicPlayer,
    artwork_cache: ArtworkCache,
    config: Config,
    fullscreen: bool = True,
    plugin_manager: Any = None,
) -> None:
    """Create and run the dashboard."""
    app = Dashboard(music_player, artwork_cache, config, fullscreen, plugin_manager)
    app.mainloop()


__all__ = ["Dashboard", "run_dashboard"]