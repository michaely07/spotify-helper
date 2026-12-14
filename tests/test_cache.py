import sqlite3

from helpers import track
from spotify_helper.cache import Cache
from spotify_helper.models import Track


def test_track_from_old_dict_has_empty_release_date():
    d = track("Song").to_dict(); d.pop("release_date")
    assert Track.from_dict(d).release_date == ""


def test_cache_drops_entries_from_older_version(tmp_path):
    db = tmp_path / "c.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE playlist_items (playlist_id TEXT PRIMARY KEY, snapshot_id TEXT NOT NULL, items_json TEXT NOT NULL)")
    conn.execute("INSERT INTO playlist_items VALUES ('p', 's', '[]')"); conn.commit(); conn.close()
    assert Cache(db).get_items("p", "s") is None          # pre-version cache discarded
    c = Cache(db); c.put_items("p", "s", []); assert Cache(db).get_items("p", "s") == []  # current version kept
