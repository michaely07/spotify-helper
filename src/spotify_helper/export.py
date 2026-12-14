"""CSV export of playlists. Pure functions: no Spotify or web knowledge."""

from __future__ import annotations

import csv
import io
import re
import zipfile
from datetime import date

from .models import PlaylistItem, Track

CSV_COLUMNS = ("position", "title", "artists", "album", "release_date", "duration", "added_at", "isrc", "spotify_url")

_FORBIDDEN = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')


def _duration(ms: int) -> str:
    if not ms:
        return ""
    minutes, seconds = divmod(round(ms / 1000), 60)
    return f"{minutes}:{seconds:02d}"


def _url(track: Track) -> str:
    parts = track.uri.split(":")
    if track.is_local or len(parts) != 3 or parts[0] != "spotify":
        return ""
    return f"https://open.spotify.com/{parts[1]}/{parts[2]}"


def playlist_csv(items: list[PlaylistItem]) -> bytes:
    """UTF-8 with a BOM so Excel reads accents and emoji correctly."""
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(CSV_COLUMNS)
    for it in items:
        t = it.track
        writer.writerow([it.position + 1, t.name, t.artist_line, t.album_name, t.release_date,
                         _duration(t.duration_ms), it.added_at, t.isrc or "", _url(t)])
    return out.getvalue().encode("utf-8-sig")


def export_filename(name: str, today: date, ext: str = "csv") -> str:
    clean = " ".join(_FORBIDDEN.sub("", name).split()).strip(" .") or "playlist"
    return f"{clean} {today.isoformat()}.{ext}"


def zip_csvs(files: list[tuple[str, bytes]]) -> bytes:
    """Zip the files; a repeated name `X.csv` becomes `X (2).csv`, `X (3).csv`, ..."""
    buf = io.BytesIO()
    used: set[str] = set()  # casefolded, since Windows treats "Chill" and "chill" as the same file
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files:
            stem, dot, ext = name.rpartition(".")
            if not dot:
                stem, ext = name, ""
            candidate, n = name, 1
            while candidate.casefold() in used:
                n += 1
                candidate = f"{stem} ({n}).{ext}" if dot else f"{stem} ({n})"
            used.add(candidate.casefold())
            z.writestr(candidate, data)
    return buf.getvalue()
