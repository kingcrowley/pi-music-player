# Slice 5.5: Artist Facts Plugin - Plan

**Status:** planned, not started. What this plan says about the code was checked against main `fa31e45`.

## 1. Summary

An optional plugin that shows one fact about the current artist on Now Playing, such as "Member of The Beatles". The facts come from MusicBrainz and are cached on the device.

- **Off by default.** It makes no network request unless the user turns it on.
- **It works with the existing recommender and does not replace it.** Section 2 is the contract.
- **Phase 1 is one source, one relationship type and one line of text.**
- **Start after Slice 3.2**, which is changing the same dashboard and player files.

## 2. Working with the recommender

The player has no recommender in its core. Recommendations come from the `recommendations` plugin, and the dashboard uses **the first loaded plugin that claims the `recommendations` capability**. Plugins load in alphabetical order of folder name.

A second plugin claiming that capability can therefore take over Discover. In a test, a plugin in a folder named `artist-facts` was picked ahead of the real recommender, and it had none of the methods Discover calls.

### Rules

1. This plugin declares the capability `artist-facts`, and never `recommendations`.
2. It never writes to the recommender's tables or database.
3. With the plugin off, failing or without data, Discover returns exactly what it does today.
4. Facts and listening-based suggestions are always labelled differently.

### How they combine (Phase 2)

| Job | Owner |
|---|---|
| Similar artists from listening history, genre radio, revisit, new to you | `recommendations`, unchanged |
| Facts about an artist, and linked artists | `artist-facts` |
| Merging the two in Discover | Dashboard |

When the recommender returns fewer than 10 similar artists, the dashboard may fill the remaining places with linked artists:

- The recommender's results always come first, in their own order.
- Each linked artist is checked with the recommender's existing `get_tracks_by_artist(name)`. No tracks means it isn't shown.
- Duplicates are removed by artist name.
- Filled rows carry their reason, for example "Also in The Beatles".

This helps most on a new install, where there is no listening history to learn from. It also needs no MBID-to-track table. The limit is that names must match the library's artist tag exactly.

### If a plugin ever replaces the recommender

It would have to provide every method the dashboard calls: `get_similar_artists`, `get_genres`, `get_genre_radio`, `get_revisit_candidates`, `get_new_to_you` and `get_tracks_by_artist`. The dashboard would also need a setting that names the active recommender, instead of taking the first one. Neither is part of this plan.

## 3. What main provides today

| Need | Today | Consequence |
|---|---|---|
| Plugin text on screen | No widget hook and no settings screen | PR A adds one label to the dashboard |
| Artist MBIDs | MPD has a `musicbrainz_artistid` tag, but `get_current_song()` drops it | PR A keeps it |
| Several artists on one track | `get_current_song()` passes on a list, and the dashboard's `.strip()` on it raises `AttributeError` | Existing bug, [issue 29](https://github.com/kingcrowley/pi-music-player/issues/29) |
| Song-change event | `on_song_change` fires, without MBIDs | PR A adds them |
| Other documented events | Only `on_song_change` and `on_playback_complete` are fired | The plugin uses only `on_song_change` |
| Registering a hook | The documented `core.register_hook()` does not exist on the player | Use `self.register_hook()` |
| Turning a plugin off | `disable_plugin()` only stops its hooks; threads keep running | "Off" means not loaded |

**No library scan is needed.** The plugin only looks up the artist that is playing, and MPD supplies that track's tags directly.

## 4. Phase 1

### PR A: core changes, no plugin

Needs [issue 29](https://github.com/kingcrowley/pi-music-player/issues/29) fixed first, so that tracks with several artists reach plugins at all.

1. `get_current_song()` adds `artist_mbids`: a list of strings, empty when the tag is missing.
2. Both places that fire `on_song_change` include `artist_mbids`.
3. The dashboard finds a plugin with the `artist-facts` capability and shows its text in one small label under the album name:
   - on each UI update it calls `get_fact_for_track(path)`;
   - an empty result or an error hides the label;
   - without the plugin, the label is never created.

### PR B: the plugin

Folder `plugins/artist-facts/`, with `"auto_load": false` and `"capabilities": ["artist-facts"]`.

- **On song change:** hand the path and MBIDs to the worker and return at once. Only the newest track is kept, so skipping quickly does not build a queue.
- **Worker:** one thread. It reads the cache, makes a request only if the cache is missing or out of date, then stores the finished text in memory.
- **`get_fact_for_track(path)`:** returns the text in memory if it belongs to that path, otherwise "". It does no database or network work, so it is safe to call from the UI thread.
- **Shutdown:** tell the worker to stop, then wait up to 6 seconds for it. The worker checks for this between chunks of a reply, so it normally stops within one 4-second socket wait. It is a daemon thread and closes its own database connection, so a request that is still stuck (for example in a DNS lookup) cannot keep the player open.

To turn it on in Phase 1, set `auto_load` to true in the plugin's `config.json` and restart. A proper on/off control belongs with the settings screen, which does not exist yet.

### What the label says

| Current artist | Text |
|---|---|
| Person, current member | Member of *Band* |
| Person, all memberships ended | Formerly of *Band* |
| Group | Members: *A*, *B*, *C* (at most three names) |
| No links, no MBID, or lookup failed | Nothing |

With several artists on a track, the first one that has a fact is used. A person in several bands gets a current band before a former one, then alphabetical order.

## 5. Data

A separate file, `~/.local/share/pi-music-player/artist_facts.db`, which is safe to delete at any time. Play statistics stay in their own database.

```sql
CREATE TABLE artists (
    mbid TEXT PRIMARY KEY,
    name TEXT NOT NULL
);

CREATE TABLE lookups (
    mbid TEXT NOT NULL,
    provider TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('complete', 'not_found', 'error')),
    attempts INTEGER NOT NULL DEFAULT 0,
    fetched_at INTEGER,
    next_try_at INTEGER NOT NULL,
    last_error TEXT,
    PRIMARY KEY (mbid, provider)
);

CREATE TABLE memberships (
    person_mbid TEXT NOT NULL,
    group_mbid TEXT NOT NULL,
    provider TEXT NOT NULL,
    ended INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (person_mbid, group_mbid, provider)
);

CREATE INDEX memberships_by_group ON memberships (group_mbid);
```

Design notes:

- **One row per fact.** A second, derived row for the reverse direction could outlive the fact it came from. Here the same row answers "which bands?" and "which members?".
- **Names are stored**, because the label cannot be written from MBIDs alone.
- **`provider` stays**, so another source can be added without a migration.

### Refresh rule

A MusicBrainz reply for an artist lists its memberships in both directions: `forward` from a person to a band, `backward` from a band to its members. A valid reply is therefore the full set for that artist.

1. Fetch and check the whole reply before touching the cache.
2. In one transaction, delete that provider's rows where the artist is **either** the person or the group, insert the new rows, save the names, and mark the lookup `complete`.
3. A valid reply with no memberships does the same and leaves no rows.
4. A timeout, a 503 or a malformed reply changes only the `lookups` row. Existing facts stay and are still shown.

The same person and band can appear more than once, for separate periods or instruments. These collapse into one row, and `ended` is 1 only if every period has ended.

### When to look up again

| Result | Next try |
|---|---|
| `complete` | 90 days |
| `not_found` (404) | 90 days |
| `error` | 1 hour, then 6 hours, then 24 hours, then every 7 days |

`next_try_at` is saved, so a restart does not reset the waiting time.

**Merged artists:** MusicBrainz may answer with a different ID from the one requested. Facts are saved under the ID in the music file, so the next lookup finds them. This case still needs a test against a real merged ID.

## 6. Network and privacy

- Request: `GET https://musicbrainz.org/ws/2/artist/<mbid>?inc=artist-rels&fmt=json`.
- At most one request per second. In practice it is one per new artist. MusicBrainz refuses all requests from an address that goes over its limit.
- Treat 503 as normal. At least two of about eight spaced-out test requests got one.
- `User-Agent`: the app name, version and the project's GitHub URL. Never a personal email address.
- Check that an MBID is a valid UUID before putting it in a URL. Accept HTTPS replies from `musicbrainz.org` only.
- Set a 4-second socket timeout, a 5-second overall limit and a 1 MB reply limit. The socket timeout alone is not enough: it restarts each time data arrives, so a slow server can hold a request open much longer. Read the reply in chunks with `read1()`, check the time between chunks, and give up once 5 seconds have passed since the request started. Treat that as a timeout. A request can overrun by one socket wait, and a DNS lookup is not covered, so shutdown must not depend on this limit (see Shutdown in section 4). The reply for The Beatles was 68 KB, and for a former member 6 KB.
- Use `urllib`, as the cover art code does, to avoid loading another library.

**What is sent:** the artist's MBID, plus what any web request reveals (IP address and `User-Agent`). File names, paths and play history are never sent. MusicBrainz can still see which artists are played and roughly when, and the plugin's documentation must say so.

## 7. Tests

All tests use a fake fetch function. None uses the network.

**PR A**
- A track with two artists gives both MBIDs, in `get_current_song()` and in the `on_song_change` payload.
- A track without MBIDs gives an empty list.
- With no `artist-facts` plugin, the label does not exist.
- A plugin that raises an exception hides the label and the dashboard keeps updating.

**PR B**
- Discover gives identical results with the plugin loaded and not loaded, and still uses the `recommendations` plugin.
- Refreshing an artist with no memberships removes that artist's rows and no others.
- Refreshing a band removes a member who is no longer listed.
- A timeout, a 503 and a malformed reply each leave existing facts in place and set the next try.
- Two periods, one ended, give "Member of". Both ended gives "Formerly of".
- Three quick skips lead to a lookup for the last track only.
- A late reply for the previous track never shows on the current one.
- Shutdown during a request finishes in time and leaves no thread running.
- A reply that arrives a few bytes at a time is abandoned at the 5-second limit and recorded as an error. Use a fake response and clock, so the test does not really wait.
- Shutdown returns within its 6-second wait even if the request never finishes.
- With `auto_load` false there is no thread, no database file and no request.

## 8. Limits to meet on a Pi Zero 2 W

| Measure | Limit |
|---|---|
| Extra memory, plugin on | 3 MB (provisional; measure first) |
| Whole player | Within the plan's current phase budget |
| `get_fact_for_track()` | Under 1 ms |
| Plugin off | No threads, files or requests |

The plan's 50 MB total is the Phase 5 figure and already covers other features, so this plugin needs its own line in the Memory Budget table once it has been measured.

## 9. Before building

1. **Count the tagged tracks.** If few tracks have artist MBIDs, the label will rarely appear. MusicBrainz Picard can add them. Run this on the Pi from the project folder, with the player's Python packages installed. It uses the MPD host and port from the player's config:

   ```bash
   python3 -c "
   from mpd import MPDClient
   from core.config import Config
   m = Config().get('mpd', {})
   c = MPDClient(); c.connect(m.get('host', 'localhost'), int(m.get('port', 6600)))
   t = [x for x in c.listallinfo() if 'file' in x]
   print(sum('musicbrainz_artistid' in x for x in t), 'of', len(t))"
   ```

   If it prints 0 for a library you know is tagged, check `metadata_to_use` in `mpd.conf`. MPD's manual says every tag except comments is on by default.

2. **Agree a go-ahead figure.** Suggested: at least 30% of tracks tagged.

## 10. Later, each with its own plan

1. **Phase 2:** linked artists in Discover, as described in section 2.
2. Other relationship types from the same MusicBrainz reply.
3. Wikidata or ListenBrainz as further sources.
4. Two-step links between artists.

## References

- [MPD protocol: tags](https://mpd.readthedocs.io/en/stable/protocol.html)
- [MPD user manual](https://mpd.readthedocs.io/en/stable/user.html)
- [MusicBrainz API](https://musicbrainz.org/doc/MusicBrainz_API)
- [MusicBrainz rate limiting](https://musicbrainz.org/doc/MusicBrainz_API/Rate_Limiting)
