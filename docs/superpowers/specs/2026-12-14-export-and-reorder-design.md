# Export & Reorder — Design

## Why
- **Export:** backups live only in the tool's SQLite file. A CSV gives the user a copy they own outside the tool, readable in Excel / Google Sheets.
- **Reorder:** Spotify's in-app sort is a per-listener view setting; it never changes the playlist's real ("Custom order") order, which is what people visiting the user's profile see. This feature changes the real order.

## Goals / non-goals
- Goals: download any editable playlist (or all of them) as CSV; sort a playlist's real order by a chosen key, previewed and backed up like every other change, **without resetting anyone's "date added"**.
- Non-goals: importing CSVs back into Spotify; sorting by audio qualities (energy, mood, tempo) — Spotify no longer exposes that data to apps; scheduled/automatic re-sorting.
- Anti-goal: a reorder that wipes "date added" (that's why approach B below was rejected).

## Approaches (reorder)
- **A. Move songs into place (chosen by the user).** Use Spotify's reorder call (`PUT /playlists/{id}/items` with `range_start`, `insert_before`, `range_length`, `snapshot_id`). Compute the fewest moves; run them in a background job with a progress bar. Keeps every "date added". Slow for a full reshuffle of a big playlist (minutes), instant for small fixes.
- **B. Rewrite the whole list** with the replace call. Seconds, but every "date added" resets to today. Rejected: loses data that can't be recovered.

## Export
- Each playlist card on the home page gets an **Export CSV** link; the page header gets **Export all** (zip, one CSV per editable playlist). Followed playlists can't be read, so they aren't exported.
- Columns: `position, title, artists, album, release_date, duration, added_at, isrc, spotify_url`. Unavailable tracks and local files are included (no URL) so the row count matches the playlist.
- UTF-8 with BOM so Excel shows accented characters. Filename = playlist name with characters Windows forbids removed, plus the date.
- Read-only: no preview, no backup. Uses the existing playlist cache (keyed by snapshot), so data is current.

## Reorder
- Each card gets a **Reorder** link (opens in the popup like the other tools). The user picks a sort; the preview lists the playlist in its new order with each song's old position; **Apply** confirms.
- Sorts (all stable, so ties keep their current relative order; text compared case-insensitively):
  - Artist A–Z (then album, then current order)
  - Album A–Z (then current order)
  - Title A–Z
  - Release date, newest first / oldest first
  - Date added, newest first / oldest first
  - Shuffle, spread out: random order arranged so the same primary artist doesn't play twice in a row wherever possible. The preview has a **Reshuffle** button; the order shown is exactly the order applied.
- Unavailable tracks go to the end; local files are sorted like any track (moves work on positions, so they can be moved).
- Applying follows the existing safety path: confirm the playlist's `snapshot_id` is unchanged since the preview → back it up → make the moves. Moves run as a background job (existing `jobs.py`) with a progress page, then show the usual result page.
- Fewest moves: songs already in the right relative order (the longest increasing run of target positions) stay put; only the rest are moved, and neighbours that move together go in one call using `range_length`. Each call passes the latest `snapshot_id` returned.
- If a move fails partway (e.g. network), the job stops and reports how far it got. The playlist is partly sorted but nothing is lost; running Reorder again finishes the job without resetting dates (the backup is there too, but restoring it resets dates).
- If "already in this order", the preview says so and Apply is disabled.

## Data changes
- `Track` gains `release_date` (from `album.release_date`; may be just a year or year-month — sort by the string, which is chronological; missing dates sort last).
- Existing cached playlist entries lack it. Bump a cache version so cached playlists are re-fetched once.

## Builder's calls / to verify
- Verify the reorder request body and response against the current (post-Feb-2026) Spotify docs before relying on it; keep the call in `spotify_client.py`.
- The fake client in `tests/fake_spotify.py` must model reorder (including `range_length`) and keep `added_at` unchanged, so tests can assert dates survive.
- Where reorder lives in `ChangePlan` / `apply.py` (e.g. a `new_order` field on `PlaylistChange`) is the builder's call, as long as it goes through the same snapshot check and backup.
