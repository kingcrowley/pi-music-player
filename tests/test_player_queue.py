"""Unit tests for the Slice 3.2 queue-aware MusicPlayer methods.

These exercise the REAL ``MusicPlayer`` against an in-memory fake MPD
client (no daemon, no display needed):
  - get_status() preserves song/songid/playlist/playlistlength
  - get_queue() normalizes playlistinfo entries (position, id, tags)
  - insert_after_current() uses addid after the current song, appends stopped
  - add_tracks() appends a batch and returns the new song ids
  - play_song_id() plays by song id (tap-to-play)
  - remove_song_id()/remove_songs_by_id() delete by song id (radio bound)
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.player import MusicPlayer

try:
    from mpd import CommandError
except Exception:  # pragma: no cover
    class CommandError(Exception):
        pass


class FakeMPDClient:
    """In-memory stand-in for python-mpd2's MPDClient.

    Mirrors just the commands MusicPlayer's queue methods use. `addid`
    returns a fresh song id (like MPD), `status` reports the queue fields
    (song/songid only while something is current, playlistlength always).
    """

    def __init__(self):
        self.queue = []  # list of {"file", "id", artist/title/album...}
        self._next_id = 100
        self.current_pos = None  # index of the current song, None = stopped
        self.state_override = None  # optional forced state, e.g. "stop" with a selected song
        self.version = 1
        self.played_ids = []
        self.deleted_ids = []

    # -- connection shim ---------------------------------------------------

    def ping(self):
        return None

    # -- status / queue reads ----------------------------------------------

    def status(self):
        resp = {
            "state": self.state_override
            if self.state_override is not None
            else ("play" if self.current_pos is not None else "stop"),
            "volume": "50",
            "elapsed": "0",
            "duration": "0",
            "playlist": str(self.version),
            "playlistlength": str(len(self.queue)),
        }
        if self.current_pos is not None:
            resp["song"] = str(self.current_pos)
            resp["songid"] = self.queue[self.current_pos]["id"]
        return resp

    def playlistinfo(self):
        out = []
        for i, entry in enumerate(self.queue):
            d = dict(entry)
            d["pos"] = str(i)
            out.append(d)
        return out

    # -- queue writes --------------------------------------------------------

    def _new_id(self):
        self._next_id += 1
        return self._next_id

    def addid(self, uri, position=None):
        nid = self._new_id()
        entry = {"file": uri, "id": str(nid)}
        if position is None or int(position) < 0 or int(position) >= len(self.queue):
            self.queue.append(entry)
        else:
            self.queue.insert(int(position), entry)
        self.version += 1
        return nid

    def playid(self, songid):
        self.played_ids.append(int(songid))

    def deleteid(self, songid):
        self.deleted_ids.append(int(songid))
        sid = str(songid)
        self.queue = [e for e in self.queue if e["id"] != sid]
        self.version += 1

    # -- test helpers --------------------------------------------------------

    def seed(self, paths):
        """Fill the queue with paths; returns their song ids."""
        ids = []
        for p in paths:
            ids.append(self.addid(p))
        return ids

    def files(self):
        return [e["file"] for e in self.queue]


def _make_player():
    player = MusicPlayer(host="localhost", port=6600)
    fake = FakeMPDClient()
    player.client = fake
    player._connected = True
    # Never let a failure path attempt a real connection (slow backoff).
    player.connect = lambda: False
    return player, fake


def _install_status_connection_failure(player, fake):
    """Make status() raise ConnectionError and sequence connect().

    The first connect() call returns False and later calls return True,
    modelling a failed reconnect after the status read. Returns a dict
    whose "count" records how many times connect() was called.
    """
    calls = {"count": 0}

    def sequenced_connect():
        calls["count"] += 1
        if calls["count"] == 1:
            return False
        player._connected = True
        return True

    def failing_status():
        raise ConnectionError("status unavailable")

    player.connect = sequenced_connect
    fake.status = failing_status
    return calls


def _install_add_then_drop(fake):
    """Make fake.addid add the track, then raise ConnectionError.

    This models a reply lost after MPD applied the insertion. Callers using
    replay=False must not send the addid a second time.
    """
    original_addid = fake.addid

    def add_then_drop(uri, position=None):
        original_addid(uri, position)
        raise ConnectionError("connection lost after add")

    fake.addid = add_then_drop


class GetStatusQueueFieldsTest(unittest.TestCase):
    def test_status_preserves_queue_fields(self):
        player, fake = _make_player()
        fake.seed(["a.flac", "b.flac", "c.flac"])
        fake.current_pos = 1

        status = player.get_status()

        self.assertEqual(status["song"], "1")
        self.assertEqual(status["songid"], fake.queue[1]["id"])
        self.assertEqual(status["playlist"], "4")  # 1 base + 3 adds
        self.assertEqual(status["playlistlength"], "3")
        # Existing keys still present.
        self.assertEqual(status["state"], "play")
        self.assertIn("volume", status)

    def test_status_when_stopped_has_empty_song(self):
        player, fake = _make_player()
        fake.seed(["a.flac"])

        status = player.get_status()  # current_pos is None -> stopped

        self.assertEqual(status["song"], "")
        self.assertEqual(status["songid"], "")
        self.assertEqual(status["playlistlength"], "1")


class GetQueueTest(unittest.TestCase):
    def test_normalizes_entries(self):
        player, fake = _make_player()
        fake.queue = [
            {"file": "a.flac", "id": "11", "artist": "ArtistA",
             "title": "Song A", "album": "Album1"},
            {"file": "b.flac", "id": "12", "artist": "ArtistB"},
        ]

        queue = player.get_queue()

        self.assertEqual(len(queue), 2)
        self.assertEqual(queue[0]["position"], 0)
        self.assertEqual(queue[0]["id"], "11")
        self.assertEqual(queue[0]["file"], "a.flac")
        self.assertEqual(queue[0]["artist"], "ArtistA")
        self.assertEqual(queue[0]["title"], "Song A")
        self.assertEqual(queue[0]["album"], "Album1")
        self.assertEqual(queue[1]["position"], 1)
        self.assertEqual(queue[1]["id"], "12")
        # Missing tags default to "".
        self.assertEqual(queue[1]["title"], "")
        self.assertEqual(queue[1]["album"], "")

    def test_skips_entries_without_id(self):
        player, fake = _make_player()
        fake.queue = [
            {"file": "a.flac", "id": "11"},
            {"file": "broken.flac"},  # no Id -> cannot be keyed, skipped
            {"file": "b.flac", "id": "13"},
        ]

        queue = player.get_queue()

        self.assertEqual([e["id"] for e in queue], ["11", "13"])

    def test_empty_queue(self):
        player, fake = _make_player()
        self.assertEqual(player.get_queue(), [])


class InsertAfterCurrentTest(unittest.TestCase):
    def test_inserts_after_current_when_playing(self):
        player, fake = _make_player()
        fake.seed(["a.flac", "b.flac", "c.flac"])
        fake.current_pos = 0  # "a.flac" is playing

        new_id = player.insert_after_current("x.flac")

        self.assertEqual(fake.files(), ["a.flac", "x.flac", "b.flac", "c.flac"])
        self.assertEqual(new_id, fake.queue[1]["id"])

    def test_appends_when_stopped(self):
        player, fake = _make_player()
        fake.seed(["a.flac", "b.flac"])
        fake.current_pos = None  # stopped: nothing current

        new_id = player.insert_after_current("x.flac")

        self.assertEqual(fake.files(), ["a.flac", "b.flac", "x.flac"])
        self.assertEqual(new_id, fake.queue[2]["id"])

    def test_appends_when_stopped_but_song_selected(self):
        player, fake = _make_player()
        fake.seed(["a.flac", "b.flac"])
        # MPD can report a selected songid after stop; since nothing is
        # active, we must append rather than insert after it.
        fake.current_pos = 0
        fake.state_override = "stop"

        new_id = player.insert_after_current("x.flac")

        self.assertEqual(fake.files(), ["a.flac", "b.flac", "x.flac"])
        self.assertEqual(new_id, fake.queue[2]["id"])

    def test_inserts_after_current_when_paused(self):
        player, fake = _make_player()
        fake.seed(["a.flac", "b.flac", "c.flac"])
        fake.current_pos = 0  # "a.flac" is the selected song
        fake.state_override = "pause"

        new_id = player.insert_after_current("x.flac")

        self.assertEqual(fake.files(), ["a.flac", "x.flac", "b.flac", "c.flac"])
        self.assertEqual(new_id, fake.queue[1]["id"])


class InsertTracksAfterCurrentTest(unittest.TestCase):
    def test_inserts_batch_after_current_when_playing(self):
        player, fake = _make_player()
        fake.seed(["a.flac", "b.flac", "c.flac"])
        fake.current_pos = 0  # "a.flac" is playing

        ids = player.insert_tracks_after_current(["x1.flac", "x2.flac", "x3.flac"])

        self.assertEqual(
            fake.files(),
            ["a.flac", "x1.flac", "x2.flac", "x3.flac", "b.flac", "c.flac"],
        )
        self.assertEqual(ids, [fake.queue[i]["id"] for i in (1, 2, 3)])

    def test_batch_rejected_middle_path_leaves_no_gap(self):
        player, fake = _make_player()
        fake.seed(["a.flac", "b.flac", "c.flac"])
        fake.current_pos = 0  # "a.flac" is playing

        original_addid = fake.addid

        def rejecting_addid(uri, position=None):
            if uri == "x2.flac":
                raise CommandError("path not in database")
            return original_addid(uri, position)

        fake.addid = rejecting_addid

        ids = player.insert_tracks_after_current(["x1.flac", "x2.flac", "x3.flac"])

        self.assertEqual(
            fake.files(),
            ["a.flac", "x1.flac", "x3.flac", "b.flac", "c.flac"],
        )
        self.assertEqual(ids[0], fake.queue[1]["id"])
        self.assertEqual(ids[1], "")
        self.assertEqual(ids[2], fake.queue[2]["id"])

    def test_insert_after_current_status_failure_adds_nothing(self):
        player, fake = _make_player()
        fake.seed(["a.flac", "b.flac", "c.flac"])
        fake.current_pos = 0  # "a.flac" is playing
        calls = _install_status_connection_failure(player, fake)

        new_id = player.insert_after_current("x.flac")

        self.assertEqual(new_id, "")
        self.assertEqual(fake.files(), ["a.flac", "b.flac", "c.flac"])
        self.assertEqual(calls["count"], 1)

    def test_insert_tracks_status_failure_adds_nothing(self):
        player, fake = _make_player()
        fake.seed(["a.flac", "b.flac", "c.flac"])
        fake.current_pos = 0  # "a.flac" is playing
        calls = _install_status_connection_failure(player, fake)

        ids = player.insert_tracks_after_current(["x1.flac", "x2.flac"])

        self.assertEqual(ids, ["", ""])
        self.assertEqual(fake.files(), ["a.flac", "b.flac", "c.flac"])
        self.assertEqual(calls["count"], 1)

    def test_insert_tracks_stops_on_connection_loss(self):
        """Like add_tracks: stop after a lost connection instead of
        reconnecting (with backoff) for every remaining path."""
        player, fake = _make_player()
        fake.seed(["a.flac", "b.flac", "c.flac"])
        fake.current_pos = 0  # "a.flac" is playing

        connect_attempts = 0

        def failing_connect():
            nonlocal connect_attempts
            connect_attempts += 1
            return False

        player.connect = failing_connect
        original_addid = fake.addid
        call_count = 0

        def failing_addid(uri, position=None):
            nonlocal call_count
            call_count += 1
            if call_count <= 1:
                return original_addid(uri, position)
            player._connected = False
            raise ConnectionError("connection lost")

        fake.addid = failing_addid

        ids = player.insert_tracks_after_current(["x1.flac", "x2.flac", "x3.flac"])

        self.assertEqual(ids[0], fake.queue[1]["id"])
        self.assertEqual(connect_attempts, 1)
        self.assertEqual(ids[1], "")
        self.assertEqual(ids[2], "")
        self.assertEqual(len(ids), 3)
        self.assertEqual(fake.files(), ["a.flac", "x1.flac", "b.flac", "c.flac"])


class AddTracksTest(unittest.TestCase):
    def test_appends_batch_and_returns_ids(self):
        player, fake = _make_player()
        fake.seed(["a.flac"])

        ids = player.add_tracks(["b.flac", "c.flac"])

        self.assertEqual(fake.files(), ["a.flac", "b.flac", "c.flac"])
        self.assertEqual(ids, [fake.queue[1]["id"], fake.queue[2]["id"]])


class PlaySongIdTest(unittest.TestCase):
    def test_plays_by_id(self):
        player, fake = _make_player()
        ids = fake.seed(["a.flac", "b.flac"])

        self.assertTrue(player.play_song_id(ids[1]))
        self.assertEqual(fake.played_ids, [int(ids[1])])

    def test_rejects_bad_id(self):
        player, fake = _make_player()
        self.assertFalse(player.play_song_id("not-a-number"))
        self.assertEqual(fake.played_ids, [])


class RemoveSongTest(unittest.TestCase):
    def test_remove_single(self):
        player, fake = _make_player()
        ids = fake.seed(["a.flac", "b.flac", "c.flac"])

        self.assertTrue(player.remove_song_id(ids[1]))
        self.assertEqual(fake.files(), ["a.flac", "c.flac"])
        self.assertEqual(fake.deleted_ids, [int(ids[1])])

    def test_remove_batch_counts_successes(self):
        player, fake = _make_player()
        ids = fake.seed(["a.flac", "b.flac", "c.flac", "d.flac"])

        removed = player.remove_songs_by_id([ids[0], ids[2], "bogus"])

        self.assertEqual(removed, 2)  # "bogus" rejected, not counted
        self.assertEqual(fake.files(), ["b.flac", "d.flac"])

    def test_remove_batch_already_removed_counts_as_success(self):
        """An id that was in the queue but is gone after an ambiguous
        failure (the delete landed, the connection dropped, the replayed
        delete is rejected as unknown) counts as removed when the
        reconciliation read succeeds."""
        player, fake = _make_player()
        ids = fake.seed(["a.flac", "b.flac", "c.flac", "d.flac"])

        def reconnect():
            player._connected = True
            return True

        player.connect = reconnect
        original_deleteid = fake.deleteid
        call_count = 0
        def flaky_deleteid(sid):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                # Apply the removal, then drop the connection before reporting.
                original_deleteid(sid)
                player._connected = False
                raise ConnectionError("connection lost mid-delete")
            # The replay after reconnect: MPD rejects the now-unknown id.
            raise CommandError("unknown song id")

        fake.deleteid = flaky_deleteid

        removed = player.remove_songs_by_id([ids[0]])

        # The id is now gone from the queue, so it counts as removed.
        self.assertEqual(removed, 1)
        self.assertEqual(fake.files(), ["b.flac", "c.flac", "d.flac"])

    def test_remove_batch_failed_delete_not_counted_when_read_unavailable(self):
        """If the delete fails before changing the queue and reconnection
        also fails, reconciliation cannot prove removal, so the still-queued
        entry must not be reported as removed."""
        player, fake = _make_player()
        ids = fake.seed(["a.flac", "b.flac", "c.flac"])

        def failing_deleteid(sid):
            player._connected = False
            raise ConnectionError("connection lost before delete")

        fake.deleteid = failing_deleteid
        # _make_player's connect() already always fails (returns False).

        removed = player.remove_songs_by_id([ids[0]])

        self.assertEqual(removed, 0)
        self.assertEqual(fake.files(), ["a.flac", "b.flac", "c.flac"])

    def test_remove_batch_unknown_id_is_failure(self):
        """An id that was never in the queue is not counted as removed."""
        player, fake = _make_player()
        fake.seed(["a.flac", "b.flac"])

        removed = player.remove_songs_by_id(["999"])

        # 999 was never in the queue; nothing to remove.
        self.assertEqual(removed, 0)
        self.assertEqual(fake.files(), ["a.flac", "b.flac"])

    def test_remove_batch_unknown_id_not_reconciled_without_initial_snapshot(self):
        """If the initial snapshot was unavailable, a rejected delete for an
        unknown id must not be counted merely because a later read succeeds
        and the id is absent."""
        player, fake = _make_player()
        fake.seed(["a.flac", "b.flac"])

        connect_calls = 0

        def sequenced_connect():
            nonlocal connect_calls
            connect_calls += 1
            if connect_calls == 1:
                return False
            player._connected = True
            return True

        player.connect = sequenced_connect
        player._connected = False

        def rejecting_deleteid(sid):
            raise CommandError("unknown song id")

        fake.deleteid = rejecting_deleteid

        removed = player.remove_songs_by_id(["999"])

        self.assertEqual(removed, 0)
        self.assertEqual(fake.files(), ["a.flac", "b.flac"])

    def test_remove_batch_success_counts_without_initial_snapshot(self):
        """A successful delete still counts when the initial snapshot was
        unavailable."""
        player, fake = _make_player()
        ids = fake.seed(["a.flac", "b.flac", "c.flac"])

        connect_calls = 0

        def sequenced_connect():
            nonlocal connect_calls
            connect_calls += 1
            if connect_calls == 1:
                return False
            player._connected = True
            return True

        player.connect = sequenced_connect
        player._connected = False

        removed = player.remove_songs_by_id([ids[0]])

        self.assertEqual(removed, 1)
        self.assertEqual(fake.files(), ["b.flac", "c.flac"])

    def test_remove_rejects_bad_id(self):
        player, fake = _make_player()
        self.assertFalse(player.remove_song_id(None))
        self.assertEqual(fake.deleted_ids, [])


class ReviewFindingsTest(unittest.TestCase):
    """Tests for the review findings fixes."""

    def test_CommandError_does_not_reconnect(self):
        """With replay=True, a CommandError from addid should not reconnect
        or mark the connection dead; the connection stays healthy."""
        player, fake = _make_player()
        fake.seed(["a.flac"])

        # CommandError from addid when the path is not in the database.
        # In the fake, raise it when the path contains "bad".
        original_addid = fake.addid
        def failing_addid(uri, position=None):
            if "bad" in uri:
                raise CommandError("path not found")
            return original_addid(uri, position)
        fake.addid = failing_addid

        # add_tracks goes through _execute_with_retry(_do_add, replay=False),
        # so a CommandError returns False without reconnecting.
        ids = player.add_tracks(["bad.flac"])

        # Path was rejected; connection stays up.
        self.assertEqual(ids[0], "")
        self.assertTrue(player.is_connected())
        # The queue is unchanged since nothing was successfully added.
        self.assertEqual(fake.files(), ["a.flac"])

    def test_add_tracks_stops_on_connection_loss(self):
        """When _connected becomes false mid-batch, remaining entries
        should pad with "" and stop without reconnecting again.

        Uses a transport ConnectionError (not CommandError) so the retry
        path attempts connect() once, which is recorded to fail, then stops
        without running the 150s backoff again per remaining path.
        """
        player, fake = _make_player()
        fake.seed(["a.flac"])

        # Transport error raises ConnectionError on every attempt.
        # Record connect() attempts to assert no repeated reconnect.
        connect_attempts = 0
        def failing_connect():
            nonlocal connect_attempts
            connect_attempts += 1
            return False

        player.connect = failing_connect
        original_addid = fake.addid
        call_count = 0
        def failing_addid(uri, position=None):
            nonlocal call_count
            call_count += 1
            if call_count <= 1:
                return original_addid(uri, position)
            # On the second add, simulate a dead connection.
            player._connected = False
            raise ConnectionError("connection lost")

        fake.addid = failing_addid

        # Add 3 paths: index=0 succeeds, index=1 connection dies,
        # index=2 should not trigger another connect() attempt.
        ids = player.add_tracks(["b.flac", "c.flac", "d.flac"])

        self.assertEqual(ids[0], fake.queue[1]["id"])
        # The second entry attempted to reconnect exactly once.
        self.assertEqual(connect_attempts, 1)
        self.assertEqual(ids[1], "")
        self.assertEqual(ids[2], "")
        # Total 3 results for 3 input paths.
        self.assertEqual(len(ids), 3)
        # Queue should still only have the first added track.
        self.assertEqual(fake.files(), ["a.flac", "b.flac"])

    def test_insert_after_current_add_then_drop_is_not_replayed(self):
        """If addid adds the track but the reply is lost, the non-replaying
        path reconnects without sending the insertion again."""
        player, fake = _make_player()
        fake.seed(["a.flac", "b.flac"])
        fake.current_pos = 0
        player.connect = lambda: True
        _install_add_then_drop(fake)

        new_id = player.insert_after_current("x.flac")

        self.assertEqual(new_id, "")
        self.assertEqual(fake.files(), ["a.flac", "x.flac", "b.flac"])
        self.assertEqual(fake.files().count("x.flac"), 1)
        self.assertTrue(player._connected)

    def test_insert_tracks_after_current_add_then_drop_is_not_replayed(self):
        """The batch insert path likewise sends each addid only once."""
        player, fake = _make_player()
        fake.seed(["a.flac", "b.flac"])
        fake.current_pos = 0
        player.connect = lambda: True
        _install_add_then_drop(fake)

        ids = player.insert_tracks_after_current(["x.flac"])

        self.assertEqual(ids, [""])
        self.assertEqual(fake.files(), ["a.flac", "x.flac", "b.flac"])
        self.assertEqual(fake.files().count("x.flac"), 1)
        self.assertTrue(player._connected)

    def test_add_tracks_add_then_drop_is_not_replayed(self):
        """add_tracks likewise sends each addid only once after a lost reply."""
        player, fake = _make_player()
        fake.seed(["a.flac"])
        player.connect = lambda: True
        _install_add_then_drop(fake)

        ids = player.add_tracks(["x.flac"])

        self.assertEqual(ids, [""])
        self.assertEqual(fake.files(), ["a.flac", "x.flac"])
        self.assertEqual(fake.files().count("x.flac"), 1)
        self.assertTrue(player._connected)


if __name__ == "__main__":
    unittest.main()
