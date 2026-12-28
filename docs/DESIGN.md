# media-vote design

How media-vote decides and deletes, and why it is built this way. The README covers what it does
and how to run it.

## Components

```
           browser ──TLS── reverse proxy ── media-vote-web (user media-vote-web)
                                                 │  DB (SQLite, WAL)       │ Jellyfin as the signed-in user
                                                 ▼                          ▼
 timers ── media-vote-{candidates,daily,sync,backup} (user media-vote) ── Jellyfin (API key),
                                                 │                         Radarr, Sonarr, Seerr,
                                                 ▼                         qBittorrent
                                       <stateDir>/outbox ── media-vote-notify ── notifyCommand
```

- `rules.py`, `link.py`, `torrents.py`: pure logic, no I/O, no clock. Every safety rule lives here
  and is pinned by tests.
- `snapshot.py`: reads all sources. Any failure aborts the run (no decision on partial data).
- `engine.py`: plan and execute one deletion.
- `jobs.py`: the scheduled runs. `web.py`: the site. `auth.py`: sign-in behind a narrow
  interface (password, Quick Connect, logout → `Identity(user_id, name, is_admin, token)`), so a
  forward-auth/OIDC variant only replaces that module. Every per-user row is keyed by the
  Jellyfin user id.
- `cli.py`: every job (candidates, daily, sync, nudge, plan) holds an exclusive `flock` on
  `<stateDir>/jobs/lock`; candidates and daily wait for each other, sync/nudge skip a turn.

## Identity

The unit of decision and deletion is the arr entity: `movie:radarr:<id>` or
`series:sonarr:<id>`. Every piece of state (candidate, approval, snooze, exemption, claim,
request answer) is keyed by it and also stores tmdb/tvdb/imdb, title and year. Jellyfin item ids
are cached for display only and re-resolved on every run. A title that no longer resolves is
held, never treated as unprotected.

### Linking

- Jellyfin Movie/Episode → arr entity: the item's media source paths (all versions), mapped to
  host paths, must be arr file paths of exactly one entity. Episode → Sonarr episode file →
  series and Sonarr season number. Series/Season items link through their episodes.
- No provider ids, on purpose: two copies of a film in two libraries, an anime library numbered
  by AniDB, a title re-added under a new id all break id matching, and a wrong match deletes the
  wrong thing.
- Anything that links to two entities is ambiguous and never proposed. Entities without a linked
  item and items without an entity are listed as unmanaged.
- Items of every library are linked (a vote in a mixed or home-video library protects), except
  box sets and playlists, which only reference other items. Only titles with an item in a
  `movies` or `tvshows` library are proposed.
- Seerr requests: the candidates are the entity at `media.externalServiceId` (when the request's
  server is the configured one and not 4K) plus every entity with the request's tmdb id (movies)
  or tvdb/tmdb id (series). Exactly one candidate whose ids agree: resolved. More than one, or an
  `externalServiceId` target whose ids contradict the request: ambiguous, and the request
  protects all candidates (fail closed) until the owner releases that request on the review page.
- Every run that reads Seerr first checks `seerrServiceIds`: each must be one of Seerr's non-4K
  Radarr/Sonarr servers with the configured API key (without a key in Seerr's answer: the same
  port), or the run fails.
- A request is identified by (Seerr id, createdAt, type, tmdb, tvdb), not by its id alone: if
  Seerr reuses an id (a reset database), an old answer or release does not carry over.

### Aggregation

Votes, favorites and plays are aggregated over every Jellyfin item linked to the entity. For a
series, a 👍 or favorite on the series, a season or an episode protects; a 👎 counts only on the
series item. "Watched by user" for episodes is per Sonarr file path. Jellyfin's computed
series-level `Played` is never used (a series without episodes reports Played=true).

## Rules

Requester rule (approved=2 or completed=5 requests): protects while the requester hasn't
watched it. Movie: Played on any linked item. Series: every requested season (Sonarr numbering;
`seasons=[]` = every season >= 1 with files, season 0 only when requested by number) fully played
file by file; requested seasons without files are ignored, and if none of them has files the
request keeps protecting. Released by watching, by rating (Likes set either way on the title
item), or by answering "no, it can go". A pending request (status 1) protects until Seerr
decides it. The requester is matched by Seerr's `jellyfinUserId` (dashes and case ignored), else
by its `jellyfinUsername`. A requester whose id and name match no current Jellyfin user, or who
is disabled, is gone: the request does not protect (it protects again when the user is enabled
again). If more than 10, or more than 10 % of the active requests, look gone in one run, the run
fails instead. No id and no name match: unresolved, protects until the owner releases it. An ambiguous request (see Linking) protects
every title it could mean, whatever its requester watched or answered, until the owner releases
it.

Keep-claims ("I still want to watch it", made on a Leaving-soon title) protect until the claimant
plays the title after the claim (series: every file, specials included, played after it), rates it
after the claim (on the site, or a Jellyfin Likes value different from the one recorded when the
claim was made; compared as the set of values over all linked items, not per item id), or answers
"no" to the six-monthly question. Plays from before the claim never
count. Candidate cards list open claims.

Candidate rule: newest arr file `dateAdded` (fallback: Jellyfin DateCreated) older than `months`
calendar months, no protection, not snoozed/exempt/in Leaving soon, and a 👎 or no play by anyone
within `months`.

## State machine

```
candidate ─approve─▶ approved ─grace over─▶ deleting ─▶ deleted | held | cancelled
    │                   │                                  held ─▶ deleting | cancelled
    ├─▶ withdrawn (stopped qualifying; may come back)
    ├─▶ snoozed (until a date)        cancelled / withdrawn / snoozed ─▶ candidate
    └─▶ exempt
```

`db.transition()` refuses every other move. Approvals are single-use rows; at most one open
approval per title (partial unique index). Every engine step is written to the `deletions` row
before the next one starts. A title found in `deleting` at the start of a run (a crashed run) is
held, is not executed in that run, and stays held until the owner presses "resume" on the review
page (or it is cancelled after `heldCancelDays`).

An approval stores whether dry run was on. It executes for real only if it was made with dry run
off and dry run is still off; a dry-run approval stays a dry run.

Re-checks (daily, and right before deleting) cancel on any protection, any request created after
the approval, any change of the fingerprint recorded at approval (arr file ids, device+inode,
size, dateAdded: an upgrade or new episodes), any playback since approval (last played date,
position, play count of any linked item by anyone), or a title that no longer passes the age
rule. A session playing the title right now holds it until the next day. Holds push the owner
once, retry daily and cancel after `heldCancelDays`.

`deleting` is recorded before the final re-read of Jellyfin user data and the database's claims.
The web refuses claims and the owner's cancel for a `deleting` title (HTTP 409 "too late"), but
likes go straight to Jellyfin; the final re-read catches them. Immediately before each destructive
step (arr delete, torrent removal, Seerr cleanup) the engine re-asserts, inside one `BEGIN
IMMEDIATE` transaction, that the title is still `deleting` and its approval still open; otherwise
it stops that title there.

## Deletion engine

1. Fresh snapshot (scoped to the titles in question), re-check rules 2+3 and the fingerprint.
2. Resolve the entity; files must exist, be under an arr root folder inside `libraryRoot`, outside
   the forbidden directories (`.recycle`, `torrents`, `usenet` by default, plus the arr recycle
   bins), inside the entity's folder.
3. The folder must be unique among arr entities (Radarr and Sonarr silently keep the files when a
   folder is the parent of, or equal to, another entity's folder) and contain no video file the
   arr doesn't know (the arrs move the whole folder).
4. Both arrs must have a recycle bin with cleanup days, or everything is held: without one their
   delete is permanent.
5. Torrent accounting (below), before the delete: afterwards the library copy is in the recycle
   bin.
6. `deleting`, final re-read, then `DELETE /api/v3/movie/{id}?deleteFiles=true&addImportExclusion=…`
   or `DELETE /api/v3/series/{id}?deleteFiles=true&addImportListExclusion=…`. The arrs delete
   asynchronously; the engine waits for the entity to disappear and the folder to move.
7. `POST /api/v2/torrents/delete` (`hashes=a|b`, `deleteFiles=true`) for groups that are safe now;
   the rest is queued and retried daily (push after `queueAlertDays` or when a member is
   incomplete/errored). A retry recomputes the group from the full torrent list and removes it only
   if it is still exactly the stored group.
8. Seerr `DELETE /api/v1/media/{id}` for the media of requests linked to the title, only after
   the arr delete succeeded. (Never `/api/v1/media/{id}/file`, which would delete via the arr.)
9. Manifest line (append-only, fsync, 0600) with times, dry-run flag, ids, files (path, size,
   inode, link count), torrent groups and outcomes, votes, requests, approval, every non-GET call
   with its status (GETs are counted per URL), and restore instructions; a DB row; a push.

### Torrent accounting

There is no library walk. For every inode in a group: the link count must equal the title's own
library paths plus the group's distinct file paths. An extra link (another title, a copy in the
recycle bin, a cross-seed outside qBittorrent) keeps the group and is reported. Groups are closed
transitively over all torrents by shared path or inode; symlinked torrent files are grouped by
their target, and a group containing a symlink is queued and reported, never removed. Freed space is reported "after the
recycle purge": the arr delete is a rename into the recycle bin and frees nothing at first.

Hybrid (v1+v2) torrents are matched by `hash`, `infohash_v1` and the truncated `infohash_v2`.

## Security

- Two users in one group: the web user has no API key and may reach loopback only; the jobs user
  holds the keys and reads the library read-only.
- State layout: `<stateDir>` 0750 (the web may enter, not write); `db/` 3770 (group-writable,
  sticky) holds only the SQLite files, 0660, opened without following symlinks; `jobs/` (manifest,
  job lock, outbox staging) and `backup/` are 0700 for the jobs user; `outbox/` and
  `outbox-failed/` are 2770 with a group only the notify unit has. The setup unit (root) creates
  and fixes these directories only: each is opened relative to its parent with `O_NOFOLLOW` and
  changed through its own fd, so a symlink or a file in its place is refused, and no root process
  touches a file inside them.
- The notify unit runs as root without capabilities, opens the outbox directories with
  `O_NOFOLLOW` and accepts them only when they are directories owned by the jobs user; each file
  is opened relative to them with `O_NOFOLLOW`, must be a regular file of the jobs user, at most
  16 KiB, with a name the jobs write; title and message are cut to size and passed as argv.
- Users who could delete media in Jellyfin (administrators, `EnableContentDeletion`, or any
  `EnableContentDeletionFromFolders`): the web revokes their token right after the sign-in check
  and stores none. Their votes go into a queue that the jobs' sync applies with the admin key
  (`POST/DELETE /UserItems/{id}/Rating?userId=`), only if a fresh user list shows the user as
  privileged, the user signed in as such, and the item exists; anything else is refused and
  logged. Their watched list comes from the jobs. A session that holds a token of a user who has
  since become privileged is ended and its device revoked.
- The jobs' Jellyfin client sends only allowlisted writes (ratings, the collection, device
  revocation, session messages, the branding configuration for the badges); anything else,
  `DELETE /Items` included, raises before it is sent. The branding object is read and written
  back whole with only `CustomCss` changed, and only between media-vote's two marker comments;
  a block with a missing or doubled marker is left alone and logged. Paged reads without a total, or that end early, fail the run.
- Sessions: random 32-byte id in `__Host-mv` (Secure, HttpOnly, SameSite=Lax); the database
  stores its SHA-256. The user's Jellyfin token is Fernet-encrypted with a key derived (HKDF)
  from `MEDIA_VOTE_SECRET` and never leaves the server. One Jellyfin device per sign-in, so a
  logout or an expired session revokes exactly that token.
- Users: 30 days; admins: 24 h idle. Admin = listed in `adminUsers` and a Jellyfin administrator.
- POSTs need the session's CSRF token and a same-origin `Origin` (or `Referer`).
- Sign-in throttles: 10 attempts per 10 minutes per client IP (IPv6: per /64), 5 failures per
  15 minutes per user name (Quick Connect still works then), one error text, HTTP 401 (so a
  log-based IPS can act on it).
- CSP `default-src 'self'`, no inline script, posters through `/poster/<id>.jpg` (Jellyfin serves
  images without auth; the extension keeps crawl detection from counting them as pages). No-JS forms may only send the browser back to a fixed set of own pages.
- Expired sign-ins are revoked by device id, and only ids of the form `media-vote-<24 hex>`.

## Notes on the APIs

- Jellyfin: only the `Authorization: MediaBrowser …, Token="…"` header works for tokens;
  responses start with a UTF-8 BOM; `Filters=Dislikes` and `Filters=IsFavoriteOrLikes` are broken
  (UserData is always read and filtered client-side); a user token gets 403 for another user's id;
  `/System/Info/Public` answers before the API is up (GETs are retried on 502/503/504).
- Radarr/Sonarr: an import-list exclusion is only consulted by import-list sync; the add
  validators behind `POST /api/v3/movie` and `/series` (which Seerr uses) do not check it, so a
  manual add or a new request still works.
- Seerr: `DELETE /api/v1/media/{id}` (MANAGE_REQUESTS) removes the media row and its requests.
