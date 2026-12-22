# media-vote

A small companion site for a Jellyfin server that keeps the library tidy without surprising
anyone:

1. **Users rate what they watched** (👍 / 👎) on a mobile-friendly page, signed in with their
   Jellyfin account (Quick Connect or password). Ratings are written to Jellyfin itself.
2. **A weekly job proposes deletion candidates**: old titles nobody watched for months, or that
   someone disliked, unless anything protects them.
3. **The owner approves each title by hand**, one click per title. Approved titles go to
   "Leaving soon" for a grace period, where anyone can still save them.
4. **After the grace period the title is deleted through Radarr/Sonarr** (into their recycle bin),
   the matching torrents are removed from qBittorrent when that is safe, and the Seerr request
   is cleaned up.

It is built for a household-sized server running Jellyfin, Radarr, Sonarr, Seerr (or
Jellyseerr/Overseerr) and qBittorrent, on NixOS.

## Safety rules

These are enforced in code and each one has tests:

1. **Every deletion is confirmed by an admin, one title at a time.** No bulk approve, no
   auto-approve. An approval is single-use, pushed to the owner ("X approved by Y, deleted on D"),
   and checked again at deletion time: the approver must still be a Jellyfin administrator.
2. **Requests protect.** A title requested in Seerr (approved or completed) is never proposed or
   deleted while its requester hasn't watched it. For series that means every requested season
   (Sonarr's numbering), episode by episode. Protection ends when the requester watched it, rated
   it, or answered "no, it can go" on the site. Specials (season 0) count only when the request
   names them. A request of a user who was deleted or disabled in Jellyfin stops protecting
   (enabling the user again brings it back); if many requesters vanish at once, the run stops
   instead. A request that cannot be matched to exactly one title, or to any Jellyfin user,
   protects **every** title it could mean until an admin releases that one request.
3. **Any 👍, favorite, "I still want to watch it" claim or new request** protects a title and
   cancels a pending deletion. A claim lasts until its user watches or rates the title *after*
   making it, or answers "no" when asked again six months later.
4. **Dry run is the default.** In dry-run mode the clients for Radarr, Sonarr, qBittorrent and
   Seerr refuse every non-GET request before it is sent, and the engine writes what it *would*
   do to the manifest. An approval given in dry-run mode stays a dry run, even after `dryRun` is
   switched off.
5. **Fresh re-check before deleting; any doubt holds.** Everything is re-read right before the
   delete. Missing data, an API error, an ambiguous match, a path outside the library, a video
   file the arr doesn't know, a missing recycle bin, a playback that started after the approval:
   the deletion is held or cancelled and the owner is notified. A deletion that was interrupted
   half-way is never resumed automatically: it waits for the owner's "resume" on the review page.
6. **Nothing is deleted from disk by media-vote.** Library files are removed only by Radarr/Sonarr
   (which move them to their recycle bin, the only undo), torrents only by qBittorrent.

## How titles are matched

The unit of decision is the Radarr movie or Sonarr series. Jellyfin items are linked to it **by
file path only** (after a configurable path map, e.g. `/data` → `/srv/media`), never by
tmdb/tvdb ids. Duplicates across libraries and alternate versions are aggregated. Every
Jellyfin library counts for votes, plays and favorites, but only titles shown in a Movies or
Shows library are ever proposed. Anything that doesn't link cleanly is listed as "unmanaged" and
never proposed.

## Candidate rule

A title is a candidate when all of these hold:

- it is managed by Radarr/Sonarr and shown in Jellyfin,
- its newest file is older than `months` (default 6),
- nothing protects it (rules 2 and 3), it isn't snoozed or exempt,
- and **someone disliked it** or **nobody played it within `months`**.

Candidates show size, an estimate of the space actually freed (hardlinked torrent data only
counts when its torrent would be removed too), votes, last play and requests.

## Torrents

Torrents are linked to a title by the infohashes in the arr history and by inode: a torrent file
that is the same inode as a library file. Torrents that share data (cross-seeds) form a group that
is removed together or not at all. A group is removed only if every link to its files is
explained by the title and the group itself (an extra hardlink elsewhere keeps it), every member
is complete, and every member has seeded `minSeedDays` or reached `minRatio`. Otherwise the
removal is queued and retried daily, and only if the group is still exactly the same. A group
that contains a symlink is never removed automatically. Unrelated torrents are never touched,
whatever their name.

## Installation (NixOS)

```nix
# flake.nix
inputs.media-vote.url = "github:zeratax/media-vote";

# configuration.nix
{ inputs, ... }:
{
  imports = [ inputs.media-vote.nixosModules.default ];

  services.media-vote = {
    enable = true;
    domain = "vote.example.org";          # served by your reverse proxy with TLS
    libraryRoot = "/srv/media";
    pathMap."/data" = "/srv/media";       # container path -> host path
    adminUsers = [ "your-jellyfin-admin" ];
    ignoredUsers = [ "some-service-account" ];
    stateDir = "/var/lib/media-vote";     # include it in your backups
    web.environmentFile = "/run/secrets/media-vote-web.env";
    jobs.environmentFile = "/run/secrets/media-vote-jobs.env";
    jobs.supplementaryGroups = [ "media" ]; # whatever can read the library
    notifyCommand = "/run/current-system/sw/bin/my-push-script"; # called as <cmd> <title> <message>
    # dryRun = true; publishCollection = false; badges.enable = false; nudge.enable = false;   (the defaults)
  };
}
```

Reverse proxy (Caddy): `vote.example.org { reverse_proxy 127.0.0.1:8240 }`. The app trusts
`X-Forwarded-For` only from a loopback peer.

Secrets:

- `web.environmentFile`: `MEDIA_VOTE_SECRET=<at least 32 random characters>` and nothing else.
- `jobs.environmentFile`: `MEDIA_VOTE_JELLYFIN_KEY` (a Jellyfin API key),
  `MEDIA_VOTE_RADARR_KEY`, `MEDIA_VOTE_SONARR_KEY`, `MEDIA_VOTE_SEERR_KEY`; optionally
  `MEDIA_VOTE_QBITTORRENT_USER` / `MEDIA_VOTE_QBITTORRENT_PASSWORD` if qBittorrent wants a login.

The web unit never sees an API key: it acts in Jellyfin only with the signed-in user's own token
(stored encrypted) and reads everything else from the database the jobs fill. For users who could
delete media in Jellyfin (administrators, or anyone allowed to delete content) it keeps no token
at all: the token is revoked right after sign-in, and their votes are applied by the jobs within
two minutes. The web can write the database and nothing else; the jobs, the notification outbox
and the backups live in directories it cannot touch.

Prerequisites:

- Radarr and Sonarr must have a **recycle bin** with cleanup days configured
  (Settings → Media Management). Without one, every deletion is held.
- Radarr/Sonarr, Jellyfin and qBittorrent must see the same files (one path map per service is
  possible: `pathMapOverrides.qbittorrent."/downloads" = "/srv/media/torrents";`).
- Quick Connect enabled in Jellyfin if you want the one-tap sign-in.

Tested against Jellyfin 12.0, Radarr 7.0, Sonarr 5.0 (API v3), Seerr 3.5 and qBittorrent 5.3.

## Showing Leaving soon in Jellyfin

The site always lists what is leaving. Two options show it inside Jellyfin too:

- `publishCollection = true` keeps a locked collection (`collectionName`, "Leaving soon") with
  exactly the titles in their grace period. Every Jellyfin app shows collections, and jellyfin-web
  lists an item's collections on its page. A home-screen row needs the client's help: Moonfin's
  home rows can show one collection (Moonbase can push it to every user as an admin default, with
  "collections rows" switched on). In jellyfin-web, the Collection Sections plugin (2.3.11, for
  Home Screen Sections) is not a good fit on Jellyfin 12.0: its row keeps showing the members the
  collection had when Jellyfin loaded it, until the next restart.
- `badges.enable = true` puts a label ("Leaving Jan 05") on the posters of those titles and a
  notice at the top of their page, in jellyfin-web and the apps that wrap it (Jellyfin for Android
  and iOS, webOS, Jellyfin Media Player). It is one block of rules between two marker comments in
  the server's Branding custom CSS (Dashboard → Branding); the rest of that CSS is never changed,
  and switching the option off removes the block. Users see changes when the page reloads. Native
  apps (Android TV, Swiftfin, Moonfin, …) don't load the server's CSS. `badges.label`,
  `badges.detail` and `badges.dateFormat` set the texts.

## Dry run first

With the defaults nothing is ever deleted. Let it run for a few weeks:

1. Look at the candidates on `/review`. Approve a few.
2. After the grace period the daily job runs the full engine in dry-run mode. Each approved
   title then appears in the "Deleted log" marked DRY RUN, and `<stateDir>/manifest.jsonl` gets
   a line with `"dry_run": true` listing the files, inodes and link counts, the torrent groups and
   what would happen to each, the exact API calls (method and URL, no keys) and restore
   instructions. `/plan/<title>` shows the same for titles still in their grace period.
3. When the manifests look right, set `dryRun = false`. Titles "deleted" during the dry run are
   not deleted later; use "Reset" on the review page to propose them again.

`media-vote-admin status` (as root) prints the state; `media-vote-admin plan movie:radarr:<id>`
shows what the engine would do for one title right now.

## Undo

Radarr/Sonarr move the title's folder into their recycle bin. Until the bin's cleanup removes it,
move the folder back and add the title again in Radarr/Sonarr (it picks up the existing files) or
use Manual Import. The import-list exclusion added on delete only stops import lists; manual and
Seerr adds still work. Torrents removed from qBittorrent are gone; the library copy in the recycle
bin is the only one. Each manifest line and the owner's notification say where the folder went.

## Development

```sh
nix develop
python -m pytest            # unit tests, fake HTTP servers, a temporary library on disk
nix flake check             # the same in the package build, plus a module evaluation
```

Design notes: [docs/DESIGN.md](docs/DESIGN.md).

Licensed under the MIT license, see [LICENSE](LICENSE).
