"""Slice 3.2 Discover Screen test suite.

Tests the Discover screen scaffold added in Task 1:
- View switching between Now Playing / Stats / Discover
- Row cap (per-section 50 + global 200) with a working trailing "More" row
- Queue actions append to queue without clearing playback, and never clear/play
- Button callbacks connect to the plugin engine
- Swipe navigation tests (Phase C of Issue 21)
"""

import unittest
from unittest.mock import MagicMock, patch
import os
import sys
import tempfile
import shutil
import sqlite3
import tkinter as tk

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.config import Config
from core.artwork import ArtworkCache
from core.stats import PlayStats
from plugins.recommendations.recommendations import MusicPlayerPlugin as RecEngine
from ui.dashboard import Dashboard, DISCOVER_ROW_LIMIT, DISCOVER_SECTION_LIMIT
from ui.widget import TouchButton
from ui.styles import TOUCH_TARGET_SIZE


def _make_rec_plugin(db_path: str) -> RecEngine:
    """Build a RecommendationEngine with a small test library."""
    rec = RecEngine({})
    rec.db_path = db_path
    rec._conn = sqlite3.connect(db_path, check_same_thread=False, isolation_level=None)
    rec._create_schema()
    rec._rebuild_lock = __import__("threading").Lock()
    # Insert album rows with distinct genres so Genre Radio can exceed limits.
    for i in range(60):
        rec._conn.execute(
            "INSERT INTO album_songs VALUES (?,?,?,?)",
            (f"/m/g{i}.flac", f"Al{i%2}", f"Artist{i%3}", f"G{i}"),
        )
    # A multi-value tag so get_genres splits "Rock, Pop" into both genres.
    rec._conn.execute(
        "INSERT INTO album_songs VALUES (?,?,?,?)",
        ("/m/multi.flac", "AlM", "ArtistM", "Rock, Pop"),
    )
    # One cooccurrence pair.
    rec._conn.execute("INSERT INTO cooccurrence VALUES (?,?,?)", ("Artist0", "Artist1", 5))
    rec._conn.commit()
    return rec


def _make_dashboard(rec_plugin: RecEngine, tmpdir: str, player: object) -> Dashboard:
    pm = MagicMock()
    pm.get_plugins_with_capability.return_value = [rec_plugin]
    cfg = Config(os.path.join(tmpdir, "config.json"))
    cfg.set("stats.db_path", os.path.join(tmpdir, "test_stats.db"))

    from core.artwork import ArtworkCache
    art_cache = ArtworkCache(
        max_size_mb=50,
        cache_dir=os.path.join(tmpdir, "artcache"),
    )
    with patch.object(Dashboard, "_start_poll_loop"):
        root = Dashboard(
            music_player=player,
            artwork_cache=art_cache,
            config=cfg,
            fullscreen=False,
            plugin_manager=pm,
        )
    root.withdraw()
    root.update()
    root._current_song = {"artist": "Artist0", "title": "T", "album": "Al", "file": "/m/g0.flac"}
    return root


class MockMusicPlayer:
    """Minimal MusicPlayer mock that records queue calls for assertions."""

    def __init__(self):
        self._connected = True
        self.client = MagicMock()
        self.client.ping.return_value = None
        self.status_resp = {"state": "stop", "volume": "50", "elapsed": "0", "duration": "0"}
        self.current_song_resp = {
            "artist": "Artist0",
            "title": "T",
            "album": "Al",
            "file": "/m/g0.flac",
        }
        self.added_paths = []
        self.inserted_after_paths = []
        self.clear_called = False
        self.play_called = False

    def get_status(self):
        return self.status_resp

    def get_current_song(self):
        return self.current_song_resp

    def add_to_playlist(self, path):
        self.added_paths.append(path)

    def insert_after_current(self, path):
        self.inserted_after_paths.append(path)

    def insert_tracks_after_current(self, paths):
        self.inserted_after_paths.extend(paths)
        # Return one entry per path: pretend each insertion succeeded
        # with a unique id.
        return [str(i) for i in range(len(paths))]

    def add_tracks(self, paths):
        self.added_paths.extend(paths)
        # Return one entry per path: pretend each insertion succeeded
        # with a unique id.
        return [str(i) for i in range(len(paths))]

    def clear_playlist(self):
        self.clear_called = True

    def play(self):
        self.play_called = True


class DiscoverScaffoldTestCase(unittest.TestCase):
    """Verify the Discover scaffold opens, has limited rows, and callbacks fire."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmpdir, "test.db")
        self.rec_plugin = _make_rec_plugin(self.db_path)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # -- Back navigation leaves Now Playing clean -----------------------------

    def test_back_from_discover_leaves_now_playing_clean(self):
        """Discover -> Back must leave Now Playing (stats frame not gridded)."""
        player = MockMusicPlayer()
        root = _make_dashboard(self.rec_plugin, self.tmpdir, player)
        root._toggle_discover()
        root.update()
        self.assertTrue(root._showing_discover is True)

        root._toggle_discover()  # back -> hide
        root.update()
        self.assertTrue(root._showing_discover is False)
        self.assertTrue(root._showing_stats is False)
        # The discover frame must be off the grid now.
        self.assertEqual(root._discover_frame.winfo_manager(), "")

        root._polling = False
        root.destroy()

    def test_back_from_stats_leaves_now_playing_clean(self):
        """Stats -> Back must leave Now Playing (stats frame not gridded)."""
        player = MockMusicPlayer()
        root = _make_dashboard(self.rec_plugin, self.tmpdir, player)
        # Simulate opening stats view directly to test the hide path.
        root._show_stats_view()
        root.update()
        self.assertTrue(root._showing_stats is True)

        root._show_now_playing_view()  # back -> now playing
        root.update()
        self.assertTrue(root._showing_stats is False)
        self.assertTrue(root._showing_discover is False)
        self.assertEqual(root._stats_frame.winfo_manager(), "")

        root._polling = False
        root.destroy()

    # -- Row cap + More row ----------------------------------------------------

    def test_discover_row_cap_and_more(self):
        """Discover caps rows per section and adds a per-section 'More' label when truncated."""
        player = MockMusicPlayer()
        root = _make_dashboard(self.rec_plugin, self.tmpdir, player)
        root._toggle_discover()
        root.update()
        items = root._discover_list._items

        # Our test data: genre section has 60 genres (> SECTION_LIMIT=50) → truncated.
        self.assertGreater(len(items), 0)
        # A per-section 'More' label should appear (e.g. "Showing 50 of 60 genres").
        more_labels = [
            i for i in items if i.get("type") == "action" and i.get("kind") == "more"
        ]
        self.assertGreater(len(more_labels), 0,
                           "Expected a per-section 'More' label when a section truncates")
        # Check user-friendly wording: "Showing {limit} of {total} ..."
        self.assertTrue(
            more_labels[0]["label"].startswith("Showing 50 of"),
            f"Expected 'Showing 50 of ...' wording, got: {more_labels[0]['label']}",
        )
        # Total actions (headers excluded) should not exceed global row limit.
        actions = [i for i in items if i.get("type") == "action"]
        self.assertLessEqual(len(actions), DISCOVER_ROW_LIMIT)
        # Each of the four section headers must still appear even with the genre
        # section truncated — the per-section cap must not starve later sections
        # (the "later sections disappear" regression).
        headers = {i["text"] for i in items if i.get("type") == "header"}
        for expected in ("Play Similar", "Genre Radio", "Revisit", "New to You"):
            self.assertTrue(
                any(expected in h for h in headers),
                f"Missing section header for '{expected}' — later sections must not vanish",
            )

        root._polling = False
        root.destroy()

    def test_discover_more_label_after_truncated_section(self):
        """Each truncated section has a per-section 'More' label right after its header."""
        player = MockMusicPlayer()
        root = _make_dashboard(self.rec_plugin, self.tmpdir, player)
        root._toggle_discover()
        root.update()
        items = root._discover_list._items

        # Genre Radio section has 60 genres (> SECTION_LIMIT=50) → truncated,
        # so a per-section More label should appear after its header.
        # Find the Genre Radio header and verify a More label follows it.
        genre_header_idx = None
        for i, item in enumerate(items):
            if (item.get("type") == "header"
                    and item.get("text") == "Genre Radio"):
                genre_header_idx = i
                break
        self.assertIsNotNone(genre_header_idx,
                             "Genre Radio header should exist in test data")

        # The More label should appear within the first few items after the header.
        # (It's appended inside _cap_section right after the capped actions.)
        found_more_after_header = False
        for i in range(genre_header_idx + 1, min(genre_header_idx + 5, len(items))):
            if (items[i].get("type") == "action"
                    and items[i].get("kind") == "more"):
                found_more_after_header = True
                self.assertTrue(
                    items[i]["label"].startswith("Showing 50 of"),
                    f"Expected 'Showing 50 of ...' wording, got: {items[i]['label']}",
                )
                break
        self.assertTrue(
            found_more_after_header,
            "Expected a per-section 'More' label to appear after the Genre Radio header",
        )

        root._polling = False
        root.destroy()

    # -- Queue behaviour -------------------------------------------------------

    def test_queue_action_does_not_clear_or_play(self):
        """Queue action calls add_to_playlist; must NOT clear playlist or play."""
        player = MockMusicPlayer()
        root = _make_dashboard(self.rec_plugin, self.tmpdir, player)
        root._toggle_discover()
        root.update()
        items = root._discover_list._items

        player.added_paths = []
        player.clear_called = False
        player.play_called = False

        tapped = None
        for item in items:
            if item.get("type") == "action" and item.get("kind") in ("similar_artist", "genre_radio"):
                tapped = item
                break
        self.assertIsNotNone(tapped, "Expected an action row to tap")
        root._add_discover_item_to_queue(tapped)
        root.update()

        # allow background thread
        import time
        time.sleep(0.5)
        self.assertFalse(player.clear_called, "Tap must not clear the queue")
        self.assertFalse(player.play_called, "Tap must not play")
        self.assertTrue(len(player.added_paths) > 0, "Tap should have added tracks")

        root._polling = False
        root.destroy()

    def test_discover_row_has_play_next_and_add_queue_buttons(self):
        """Each action row renders Play Next, label, and Add to Queue."""
        player = MockMusicPlayer()
        root = _make_dashboard(self.rec_plugin, self.tmpdir, player)
        root._toggle_discover()
        root.update()

        # Find an action row (not header or more)
        action_item = None
        for item in root._discover_list._items:
            if item.get("type") == "action" and item.get("kind") != "more":
                action_item = item
                break
        self.assertIsNotNone(action_item, "Expected an action row")

        # Render the row widget into the inner frame
        row_widget = root._render_discover_row(root._discover_list._inner, action_item)
        row_widget.pack(fill=tk.X)
        root.update()

        # The row should be a Frame containing Play Next, label, and Add to Queue
        self.assertIsInstance(row_widget, tk.Frame)
        children = row_widget.winfo_children()
        self.assertEqual(len(children), 3, "Each action row should have three children: Play Next, label, Add to Queue")

        # First: Play Next button
        play_next_btn = children[0]
        self.assertIsInstance(play_next_btn, TouchButton)
        self.assertEqual(play_next_btn._text, "Play Next")

        # Second: Label showing the recommendation name
        label = children[1]
        self.assertIsInstance(label, tk.Label)
        self.assertEqual(label.cget("text"), action_item.get("label", ""))

        # Third: Add to Queue button
        add_queue_btn = children[2]
        self.assertIsInstance(add_queue_btn, TouchButton)
        self.assertEqual(add_queue_btn._text, "Add to Queue")

        # Both buttons should meet minimum touch target size
        self.assertGreaterEqual(play_next_btn.winfo_reqwidth(), TOUCH_TARGET_SIZE)
        self.assertGreaterEqual(add_queue_btn.winfo_reqwidth(), TOUCH_TARGET_SIZE)

        root._polling = False
        root.destroy()

    def test_play_next_action_calls_insert_after_current(self):
        """Play Next action calls insert_tracks_after_current; must NOT clear playlist or play."""
        player = MockMusicPlayer()
        root = _make_dashboard(self.rec_plugin, self.tmpdir, player)
        root._toggle_discover()
        root.update()
        items = root._discover_list._items

        player.inserted_after_paths = []
        player.clear_called = False
        player.play_called = False

        tapped = None
        for item in items:
            if item.get("type") == "action" and item.get("kind") in ("similar_artist", "genre_radio"):
                tapped = item
                break
        self.assertIsNotNone(tapped, "Expected an action row to tap")

        # Capture the worker thread created by _play_next_discover_item
        import ui.dashboard as dashboard_module
        original_thread = dashboard_module.threading.Thread
        threads = []

        class CapturingThread(original_thread):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                threads.append(self)

        dashboard_module.threading.Thread = CapturingThread
        try:
            root._play_next_discover_item(tapped)
        finally:
            dashboard_module.threading.Thread = original_thread

        # Join the worker thread so the insertion has completed
        for t in threads:
            t.join(timeout=5.0)
            self.assertFalse(t.is_alive(), "Play Next worker thread should finish")

        self.assertFalse(player.clear_called, "Play Next must not clear the queue")
        self.assertFalse(player.play_called, "Play Next must not play")
        self.assertTrue(len(player.inserted_after_paths) > 0, "Play Next should have inserted tracks")

        root._polling = False
        root.destroy()

    # -- Plugin public methods -------------------------------------------------

    def test_get_genres_and_get_tracks_by_artist(self):
        """New public plugin methods return expected data."""
        root = self.rec_plugin
        genres = root.get_genres()
        self.assertIsInstance(genres, list)
        self.assertGreaterEqual(len(genres), 1)
        for g in genres:
            self.assertIsInstance(g, str)
        # Multi-value tags are split: both "Rock" and "Pop" must appear,
        # and neither must appear as the combined "Rock, Pop".
        self.assertIn("Rock", genres)
        self.assertIn("Pop", genres)
        self.assertNotIn("Rock, Pop", genres)

        tracks = root.get_tracks_by_artist("Artist0", limit=20)
        self.assertIsInstance(tracks, list)
        self.assertLessEqual(len(tracks), 20)

    def _make_stats_dashboard(self, n_plays=10):
        """Create a dashboard whose stats db is populated with n_plays."""
        tmpdir = tempfile.mkdtemp()
        db_path = os.path.join(tmpdir, "test_stats.db")
        stats = PlayStats(db_path, enabled=True)
        for i in range(n_plays):
            stats.record_play_start({
                'file': f"/m/track{i}.flac",
                'artist': f"Artist{i}",
                'album': f"Album{i}",
                'title': f"Track{i}",
                'duration': 180000,
            })
            stats.record_play_end(completed=True)
        stats.close()

        player = MockMusicPlayer()
        root = _make_dashboard(self.rec_plugin, tmpdir, player)
        root._toggle_stats()
        root.update()
        return root, tmpdir

    def test_stats_screen_rows_render(self):
        """Stats rows render from the stats data."""
        root, tmpdir = self._make_stats_dashboard(n_plays=10)

        items = root._stats_list._items
        headers = [i for i in items if i.get("type") == "header"]
        texts = [i for i in items if i.get("type") == "text"]
        self.assertGreater(len(headers), 0, "Stats rows should include section headers")
        self.assertGreater(len(texts), 0, "Stats rows should include text rows")
        header_texts = {h["text"] for h in headers}
        self.assertIn("Top Artists", header_texts, "Top Artists header should appear")
        self.assertIn("Listening Time (by day/hour)", header_texts,
                      "Listening Time header should appear")
        self.assertIn("Recent History", header_texts,
                      "Recent History header should appear")

        # Verify day names appear in the Listening Time heatmap rows
        day_rows = [t["text"] for t in texts if any(day + ":" in t["text"]
                             for day in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"))]
        self.assertGreater(len(day_rows), 0,
                           "Listening Time rows should have day names")

        # Verify Recent History rows exist (timestamped entries, one per play)
        history_rows = [t["text"] for t in texts if t["text"][:4].isdigit()
                        and "-" in t["text"][:10]]
        self.assertGreater(len(history_rows), 0,
                           "Recent History rows should have timestamped entries")

        root._polling = False
        root.destroy()
        shutil.rmtree(tmpdir, ignore_errors=True)

    def test_stats_export_csv_message(self):
        """Export CSV message appears in the label below the Stats list."""
        root, tmpdir = self._make_stats_dashboard(n_plays=5)

        # Trigger Export CSV
        root._export_stats_csv()

        self.assertTrue(
            root._stats_export_status.winfo_exists(),
            "Export status label should exist",
        )
        label_text = root._stats_export_status.cget("text")
        self.assertTrue(
            "Exported to:" in label_text,
            f"Export message should start with 'Exported to:', got: {label_text!r}",
        )

        # Verify CSV file actually exists from the label text
        path_part = label_text.replace("Exported to:", "").strip()
        self.assertTrue(path_part,
                        "Export message should contain a path after 'Exported to:'")
        self.assertTrue(os.path.exists(path_part), f"CSV file should exist at {path_part}")

        root._polling = False
        root.destroy()
        shutil.rmtree(tmpdir, ignore_errors=True)

    def test_queue_lock_concurrent(self):
        """Two concurrent _append_paths_to_queue calls don't interleave batches."""
        import time
        import threading
        player = MockMusicPlayer()
        root = _make_dashboard(self.rec_plugin, self.tmpdir, player)

        # Slow down add_tracks so the two threads overlap.
        original_add = player.add_tracks
        added_lock = threading.Lock()

        def slow_add_batch(paths):
            time.sleep(0.01)
            original_add(paths)

        player.add_tracks = slow_add_batch

        batch_a = [f"/m/a{i}.flac" for i in range(10)]
        batch_b = [f"/m/b{i}.flac" for i in range(10)]

        errors = []

        def run(batch):
            try:
                root._append_paths_to_queue(batch)
            except Exception as e:
                errors.append(e)

        t1 = threading.Thread(target=run, args=(batch_a,))
        t2 = threading.Thread(target=run, args=(batch_b,))
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        self.assertEqual(errors, [])
        # Each batch must be contiguous (no interleaving).
        self.assertIn(player.added_paths, [batch_a + batch_b, batch_b + batch_a])


# -- Swipe navigation tests (Slice 3.1a Phase C) ---------------------------

class SwipeNavigationTestCase(unittest.TestCase):
    """Swipe navigation tests (Slice 3.1a Phase C).

    Tests the swipe navigation fix: handler attached to _now_playing_frame
    (not root), with exclude=(progress_bar, volume_slider).
    """

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmpdir, "test.db")
        self.rec_plugin = _make_rec_plugin(self.db_path)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _make_dashboard(self):
        player = MockMusicPlayer()
        root = _make_dashboard(self.rec_plugin, self.tmpdir, player)
        return root

    def test_gesture_handler_bound_to_content_frame_not_root(self):
        """Gesture recogniser binds to _now_playing_frame, not root.

        Binding on the root window would let every widget press bubble up,
        defeating the exclude list (the regressions found in review).
        Binding to the content frame with exclude=(progress_bar, volume_slider)
        means swipes starting on those widgets keep their own press handling.
        """
        root = self._make_dashboard()
        npf_bindings = root.tk.call("bind", str(root._now_playing_frame))  # _now_playing_frame
        root_bindings = root.tk.call("bind", ".")                          # root window

        self.assertIn("<Button-1>", npf_bindings,
                      "_now_playing_frame must have gesture bindings")
        self.assertIn("<B1-Motion>", npf_bindings,
                      "_now_playing_frame must have gesture bindings")
        self.assertIn("<ButtonRelease-1>", npf_bindings,
                      "_now_playing_frame must have gesture bindings")
        self.assertTrue(root_bindings in ((), "", None),
                         "Root window must NOT have gesture bindings (events "
                         "from any widget would bubble up to it)")
        root._polling = False
        root.destroy()

    def test_show_screen_transitions(self):
        """_show_screen advances/retreats through Now Playing → Stats → Discover."""
        root = self._make_dashboard()
        self.assertFalse(root._showing_stats)
        self.assertFalse(root._showing_discover)

        # left: Now Playing → Stats
        root._show_screen("stats")
        self.assertTrue(root._showing_stats)
        self.assertFalse(root._showing_discover)

        # left: Stats → Discover
        root._show_screen("discover")
        self.assertTrue(root._showing_discover)
        self.assertFalse(root._showing_stats)

        # right: Discover → Stats
        root._show_screen("stats")
        self.assertTrue(root._showing_stats)
        self.assertFalse(root._showing_discover)

        # right: Stats → Now Playing
        root._show_screen("now_playing")
        self.assertFalse(root._showing_stats)
        self.assertFalse(root._showing_discover)

        root._polling = False
        root.destroy()

    def test_on_swipe_navigates_screens(self):
        """_on_swipe advances (left) or retreats (right) between screens."""
        root = self._make_dashboard()
        self.assertFalse(root._showing_stats)
        self.assertFalse(root._showing_discover)

        # Swipe left on Now Playing → Stats
        root._on_swipe("left", 1000.0)
        self.assertTrue(root._showing_stats)
        self.assertFalse(root._showing_discover)

        # Swipe left on Stats → Discover
        root._on_swipe("left", 1000.0)
        self.assertTrue(root._showing_discover)
        self.assertFalse(root._showing_stats)

        # Swipe left on Discover → no further screen (last screen)
        root._on_swipe("left", 1000.0)
        self.assertTrue(root._showing_discover)

        # Swipe right on Discover → Stats
        root._on_swipe("right", 1000.0)
        self.assertTrue(root._showing_stats)
        self.assertFalse(root._showing_discover)

        # Swipe right on Stats → Now Playing
        root._on_swipe("right", 1000.0)
        self.assertFalse(root._showing_stats)
        self.assertFalse(root._showing_discover)

        root._polling = False
        root.destroy()

    def test_swipe_left_on_now_playing_with_stats_disabled(self):
        """Swipe left on Now Playing with Stats disabled stays on Now Playing."""
        root = self._make_dashboard()
        # Disable Stats so swipe left can't navigate to it
        root._stats = None
        # Now Playing is initially shown
        self.assertFalse(root._showing_stats)
        self.assertFalse(root._showing_discover)
        # Swipe left on Now Playing - should stay on Now Playing since Stats is off
        root._on_swipe("left", 1000.0)
        root.update()
        # Should still be on Now Playing since Stats is disabled
        self.assertFalse(root._showing_stats, "Should not have entered Stats since it's disabled")
        # The now_playing_frame should still be showing
        self.assertTrue(root._now_playing_frame.winfo_manager() != "",
                        "Now Playing frame should still be visible")
        root._polling = False
        root.destroy()

    def test_swipe_left_on_stats_with_discover_disabled(self):
        """Swipe left on Stats with Discover disabled stays on Stats."""
        root = self._make_dashboard()
        # Disable Discover so swipe left can't navigate to it
        root._discover = None
        # Stats is shown
        root._show_screen("stats")
        self.assertTrue(root._showing_stats)
        self.assertFalse(root._showing_discover)
        # Swipe left on Stats - should stay on Stats since Discover is off
        root._on_swipe("left", 1000.0)
        root.update()
        self.assertTrue(root._showing_stats, "Should stay on Stats since Discover is disabled")
        self.assertFalse(root._showing_discover, "Should not enter Discover since it's disabled")
        # Also verify the Stats frame is still showing (defense against empty-window bug)
        self.assertTrue(root._stats_frame.winfo_manager(),
                        "Stats frame should still be visible")
        root._polling = False
        root.destroy()


def _swipe(w, x0, x1, y):
    """Press, 4 motions, release on widget w, with real root coordinates."""
    rx, ry = w.winfo_rootx(), w.winfo_rooty()
    w.event_generate("<ButtonPress-1>", x=x0, y=y, rootx=rx + x0, rooty=ry + y)
    for k in (1, 2, 3, 4):
        x = x0 + (x1 - x0) * k // 4
        w.event_generate("<B1-Motion>", x=x, y=y, rootx=rx + x, rooty=ry + y, state=0x100)
    w.event_generate("<ButtonRelease-1>", x=x1, y=y, rootx=rx + x1, rooty=ry + y, state=0x100)
    w.update()


class RealWidgetSwipeTests(unittest.TestCase):
    """Swipes sent to the widget a finger would touch, in an 800x480 window."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.player = MagicMock()
        self.d = _make_dashboard(_make_rec_plugin(os.path.join(self.tmp, "r.db")), self.tmp, self.player)
        self.d.deiconify()
        self.d.geometry("800x480+0+0")
        self.d.update()

    def tearDown(self):
        self.d._polling = False
        self.d.destroy()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _screen(self):
        return "discover" if self.d._showing_discover else "stats" if self.d._showing_stats else "now_playing"

    def test_swipe_left_on_info_opens_stats(self):
        w = self.d.info_frame
        _swipe(w, w.winfo_width() - 5, 5, w.winfo_height() // 2)
        self.assertEqual(self._screen(), "stats")

    def test_progress_bar_drag_seeks_and_stays(self):
        w = self.d.progress_bar
        _swipe(w, w.winfo_width() - 10, 10, w.winfo_height() // 2)
        self.assertEqual(self._screen(), "now_playing")

    def test_volume_slider_drag_stays(self):
        w = self.d.volume_slider
        _swipe(w, w.winfo_width() - 3, 2, w.winfo_height() // 2)
        self.assertEqual(self._screen(), "now_playing")
        self.player.set_volume.assert_called()

    def test_stats_list_swipe_left_opens_discover(self):
        self.d._show_screen("stats")
        self.d.update()
        _swipe(self.d._stats_list._canvas, 700, 100, 100)
        self.assertEqual(self._screen(), "discover")

    def test_discover_list_swipe_right_returns_to_stats(self):
        self.d._show_screen("discover")
        self.d.update()
        _swipe(self.d._discover_list._canvas, 100, 700, 100)
        self.assertEqual(self._screen(), "stats")


class StatsFormatTests(unittest.TestCase):
    """Test the _format_history_row helper directly."""

    def test_format_history_row_completed(self):
        """_format_history_row formats a completed play with a timestamp."""
        from ui.dashboard import Dashboard
        h = {
            "ended_at": 1733088000,  # 2024-12-01 00:00:00 UTC
            "artist": "The Beatles",
            "album": "Abbey Road",
            "title": "Here Comes the Sun",
        }
        result = Dashboard._format_history_row(None, h)
        self.assertIn("2024-", result, f"Should include date, got: {result!r}")
        self.assertIn("The Beatles", result, f"Should include artist, got: {result!r}")
        self.assertIn("Abbey Road", result, f"Should include album, got: {result!r}")
        self.assertIn("Here Comes the Sun", result, f"Should include title, got: {result!r}")

    def test_format_history_row_in_progress(self):
        """_format_history_row formats an in-progress play as '(in progress)'."""
        from ui.dashboard import Dashboard
        h = {
            "ended_at": None,
            "artist": "Radiohead",
            "album": "OK Computer",
            "title": "Paranoid Android",
        }
        result = Dashboard._format_history_row(None, h)
        self.assertIn("(in progress)", result, f"Should say in progress, got: {result!r}")
        self.assertIn("Radiohead", result, f"Should include artist, got: {result!r}")

    def test_format_history_row_missing_fields(self):
        """_format_history_row handles missing fields gracefully."""
        from ui.dashboard import Dashboard
        h = {"ended_at": 0, "artist": "", "album": "", "title": ""}
        result = Dashboard._format_history_row(None, h)
        self.assertIsInstance(result, str)
        self.assertGreater(len(result), 0)


if __name__ == "__main__":
    unittest.main()