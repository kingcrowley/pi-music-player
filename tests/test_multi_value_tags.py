"""Tracks whose tags have several values (issue 29).

python-mpd2 returns a list when a tag has more than one value. The current
song must reach the dashboard as plain text, or its play is not recorded and
plugins are never told about it.
"""

import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.config import Config
from core.player import MusicPlayer
from ui.dashboard import Dashboard


def _make_player(song=None):
    """Real MusicPlayer on a fake, already connected MPD client."""
    player = MusicPlayer()
    player.client = MagicMock()
    player.client.currentsong.return_value = song or {}
    player._connected = True
    player.connect = lambda: False
    return player


class GetCurrentSongTagsTest(unittest.TestCase):
    def test_list_values_are_joined(self):
        for tag in ("artist", "title", "album", "genre", "track", "date"):
            with self.subTest(tag=tag):
                player = _make_player({"file": "a.flac", tag: ["A", "B"]})
                self.assertEqual(player.get_current_song()[tag], "A, B")

    def test_single_and_missing_tags_are_unchanged(self):
        player = _make_player(
            {"file": "a.flac", "id": "7", "artist": "Solo", "duration": "12.5"}
        )
        self.assertEqual(player.get_current_song(), {
            "artist": "Solo", "title": "", "album": "", "file": "a.flac",
            "time": "", "duration": "12.5", "id": "7", "track": "",
            "genre": "", "date": "",
        })

    def test_artist_matches_library_scan(self):
        """History and the scanned library must agree on the artist's name."""
        entry = {"file": "a.flac", "artist": ["A", "B"]}
        scanned = MusicPlayer._normalize_listallinfo([entry])[0]
        current = _make_player(entry).get_current_song()
        self.assertEqual(current["artist"], scanned["artist"])


class DashboardMultiArtistTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmpdir, ignore_errors=True)
        self.db_path = os.path.join(self.tmpdir, "stats.db")
        config = Config(os.path.join(self.tmpdir, "config.json"))
        config.set("stats.db_path", self.db_path)

        self.hooks = []
        plugins = MagicMock()
        plugins.get_plugins_with_capability.return_value = []
        plugins.trigger_hook.side_effect = (
            lambda name, *args, **kwargs: self.hooks.append((name, args[0]["artist"]))
        )
        artwork = MagicMock()
        artwork.get_album_art.return_value = None
        self.player = _make_player()

        poll_patch = patch.object(Dashboard, "_poll_loop", lambda self: None)
        poll_patch.start()
        self.addCleanup(poll_patch.stop)
        self.dashboard = Dashboard(
            self.player, artwork, config, fullscreen=False, plugin_manager=plugins
        )
        self.dashboard._fetch_album_art = lambda song: None
        self.addCleanup(self._close)

    def _close(self):
        self.dashboard._polling = False
        if self.dashboard._stats is not None:
            self.dashboard._stats.close()
        self.dashboard.destroy()

    def _play(self, number, artist):
        """Poll the dashboard once with this track playing."""
        self.player.client.currentsong.return_value = {
            "file": f"{number}.flac", "id": str(number), "artist": artist,
            "title": f"T{number}", "album": "Al",
        }
        self.player.client.status.return_value = {
            "state": "play", "volume": "50", "elapsed": "1", "duration": "100",
        }
        self.dashboard._update_ui(
            self.player.get_status(), self.player.get_current_song()
        )

    def test_play_is_recorded_and_plugins_are_told(self):
        self._play(1, ["A", "B"])
        self._play(2, "Solo")

        conn = sqlite3.connect(self.db_path)
        self.addCleanup(conn.close)
        rows = conn.execute("SELECT track_path, artist FROM plays ORDER BY id").fetchall()
        self.assertEqual(rows, [("1.flac", "A, B"), ("2.flac", "Solo")])
        self.assertEqual(self.hooks, [
            ("on_song_change", "A, B"),
            ("on_playback_complete", "A, B"),
            ("on_song_change", "Solo"),
        ])


if __name__ == "__main__":
    unittest.main()
