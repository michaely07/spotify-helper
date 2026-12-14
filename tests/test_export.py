import csv
import io
import zipfile
from datetime import date

from helpers import items
from spotify_helper.export import export_filename, playlist_csv, zip_csvs
from spotify_helper.models import Track


def test_playlist_csv_rows():
    t = Track(uri="spotify:track:abc", name="Song", artists=("A", "B"), album_name="LP",
              release_date="1981-12", isrc="US1", duration_ms=185_000)
    local = Track(uri="spotify:local:x", name="Demo", artists=("Me",), is_local=True)
    gone = Track(uri="", name="(unavailable track)")
    data = playlist_csv(items(t, local, gone))
    assert data.startswith(b"\xef\xbb\xbf")
    rows = list(csv.reader(io.StringIO(data.decode("utf-8-sig"))))
    assert rows[0] == ["position", "title", "artists", "album", "release_date", "duration", "added_at", "isrc", "spotify_url"]
    assert rows[1] == ["1", "Song", "A, B", "LP", "1981-12", "3:05", "2024-01-01T00:00:00Z", "US1",
                       "https://open.spotify.com/track/abc"]
    assert rows[2][8] == "" and rows[3][1] == "(unavailable track)" and len(rows) == 4


def test_episode_url():
    ep = Track(uri="spotify:episode:e1", name="Ep")
    assert list(csv.reader(io.StringIO(playlist_csv(items(ep)).decode("utf-8-sig"))))[1][8] == \
        "https://open.spotify.com/episode/e1"


def test_export_filename_strips_forbidden_characters():
    assert export_filename('AC/DC: Live?', date(2026, 12, 14)) == "ACDC Live 2026-12-14.csv"


def test_export_filename_keeps_unicode_and_falls_back():
    assert export_filename("Café 🎧", date(2026, 12, 14)) == "Café 🎧 2026-12-14.csv"
    assert export_filename(' ?.. ', date(2026, 12, 14)) == "playlist 2026-12-14.csv"


def test_zip_csvs_dedupes_names():
    z = zipfile.ZipFile(io.BytesIO(zip_csvs([("Mix.csv", b"a"), ("Mix.csv", b"b")])))
    assert z.namelist() == ["Mix.csv", "Mix (2).csv"] and z.read("Mix (2).csv") == b"b"


def test_zip_csvs_avoids_generated_name_clash():
    z = zipfile.ZipFile(io.BytesIO(zip_csvs([("Mix.csv", b"a"), ("Mix (2).csv", b"b"), ("Mix.csv", b"c")])))
    assert z.namelist() == ["Mix.csv", "Mix (2).csv", "Mix (3).csv"]


def test_zip_csvs_case_insensitive():
    z = zipfile.ZipFile(io.BytesIO(zip_csvs([("Chill.csv", b"a"), ("chill.csv", b"b")])))
    assert z.namelist() == ["Chill.csv", "chill (2).csv"]
