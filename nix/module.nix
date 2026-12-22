# NixOS module: media-vote (flake output `nixosModules.default`), option tree `services.media-vote`.
#
#   media-vote-web.service          the site (waitress on listenAddress:port; put a TLS proxy in front)
#   media-vote-candidates.timer     weekly: snapshot -> candidates -> push "N new candidates"
#   media-vote-daily.timer          Leaving-soon re-checks, deletions past the grace period, torrent
#                                   retries, expired sessions
#   media-vote-sync.timer           every few minutes: plans for new approvals, the collection,
#                                   queued notifications, nudges
#   media-vote-backup.timer         consistent copy of the database into <stateDir>/backup/
#   media-vote-notify.path/.service hands queued notifications to `notifyCommand`
#   media-vote-setup.service        creates the state directory (once its mounts are there)
#
# Two privilege domains, two users in one group:
#  - media-vote-web (user `webUser`) has the database and Jellyfin as the signed-in user only. It
#    gets `web.environmentFile` (MEDIA_VOTE_SECRET), no API key, and may reach loopback only (plus
#    `web.extraAllowedAddresses`): an unauthenticated qBittorrent on the LAN stays out of reach.
#    It may write <stateDir>/db and nothing else.
#  - the jobs (user `user`) get `jobs.environmentFile` (MEDIA_VOTE_JELLYFIN_KEY, _RADARR_KEY,
#    _SONARR_KEY, _SEERR_KEY, optionally _QBITTORRENT_USER/_PASSWORD), read the library
#    (ReadOnlyPaths, plus `jobs.supplementaryGroups` for its permissions) and write only the
#    state directory. Nothing in here can delete a file itself: deletions are Radarr/Sonarr and
#    qBittorrent API calls, and with `dryRun` (the default) those clients refuse every write.
#
# State layout (created by media-vote-setup: directories only, each opened with O_NOFOLLOW
# relative to its parent and changed through its fd; no root process touches a file inside):
#   <stateDir>                 0750 user:group               the web may enter, not write
#   <stateDir>/db              3770 user:group               SQLite + -wal/-shm, sticky: neither
#                                                            user can replace the other's files
#   <stateDir>/jobs            0700 user:group               manifest, job lock, outbox staging
#   <stateDir>/backup          0700 user:group               database backups
#   <stateDir>/outbox          2770 user:notifyGroup         queued notifications ...
#   <stateDir>/outbox-failed   2770 user:notifyGroup         ... and the ones that failed
# `notifyGroup` has no members; only media-vote-notify gets it (see below), so the web can
# neither read nor write the outbox.
#
# Notifications: the jobs never run `notifyCommand`. They drop JSON files into <stateDir>/outbox,
# and media-vote-notify (root, so a command like systemd-run works, but with no capabilities at
# all: it is subject to file permissions like any user) passes each one on as
# `<notifyCommand> <title> <message>` (plain argv, no shell). It opens both directories with
# O_NOFOLLOW and accepts them only if they are real directories owned by `user`; every file is
# opened relative to them with O_NOFOLLOW and must be a regular file owned by `user`, at most
# 16 KiB, with a name the jobs write. Its only writable path is <stateDir> itself, whose parent
# the app cannot write, so the app cannot point it anywhere else with a symlink.
self:
{
  config,
  lib,
  pkgs,
  utils,
  ...
}:
let
  inherit (lib)
    mkEnableOption
    mkIf
    mkOption
    types
    ;
  cfg = config.services.media-vote;
  pkg = cfg.package;
  exe = "${pkg}/bin/media-vote";

  mountUnits = map (m: "${utils.escapeSystemdPath m}.mount") cfg.requiredMounts;

  settings = {
    state_dir = cfg.stateDir;
    public_url = "https://${cfg.domain}";
    listen = cfg.listenAddress;
    inherit (cfg) port;
    dry_run = cfg.dryRun;
    publish_collection = cfg.publishCollection;
    collection_name = cfg.collectionName;
    publish_badges = cfg.badges.enable;
    badge_label = cfg.badges.label;
    badge_label_undated = cfg.badges.labelUndated;
    badge_detail = cfg.badges.detail;
    badge_detail_undated = cfg.badges.detailUndated;
    badge_date_format = cfg.badges.dateFormat;
    inherit (cfg) months;
    grace_days = cfg.graceDays;
    held_cancel_days = cfg.heldCancelDays;
    min_seed_days = cfg.minSeedDays;
    min_ratio = cfg.minRatio;
    queue_alert_days = cfg.queueAlertDays;
    import_exclusion = cfg.importExclusion;
    admin_users = cfg.adminUsers;
    ignored_users = cfg.ignoredUsers;
    nudge_enable = cfg.nudge.enable;
    nudge_text = cfg.nudge.text;
    nudge_min_unrated = cfg.nudge.minUnrated;
    nudge_hours = cfg.nudge.hours;
    urls = cfg.urls;
    path_maps = {
      default = cfg.pathMap;
    }
    // cfg.pathMapOverrides;
    library_root = cfg.libraryRoot;
    forbidden_subdirs = cfg.forbiddenSubdirs;
    seerr_radarr_service_id = cfg.seerrServiceIds.radarr;
    seerr_sonarr_service_id = cfg.seerrServiceIds.sonarr;
    notify_outbox = cfg.notifyCommand != null;
    session_days = cfg.sessionDays;
    admin_idle_hours = cfg.adminIdleHours;
  };
  configFile = pkgs.writeText "media-vote.json" (builtins.toJSON settings);

  loopback = [
    "localhost"
  ];

  # Shared by every unit that runs app code.
  hardening = {
    NoNewPrivileges = true;
    PrivateTmp = true;
    PrivateDevices = true;
    ProtectSystem = "strict";
    ProtectHome = "read-only";
    ProtectKernelTunables = true;
    ProtectKernelModules = true;
    ProtectKernelLogs = true;
    ProtectControlGroups = true;
    ProtectClock = true;
    ProtectHostname = true;
    ProtectProc = "invisible";
    ProcSubset = "pid";
    RestrictNamespaces = true;
    RestrictRealtime = true;
    RestrictSUIDSGID = true;
    LockPersonality = true;
    CapabilityBoundingSet = "";
    AmbientCapabilities = "";
    SystemCallArchitectures = "native";
    SystemCallFilter = [
      "@system-service"
      "~@privileged"
    ];
    RestrictAddressFamilies = [
      "AF_INET"
      "AF_INET6"
      "AF_UNIX"
    ];
    IPAddressDeny = "any";
    UMask = "0007";
    ReadWritePaths = [ cfg.stateDir ];
  };

  # Every unit needs the state directory, i.e. its mounts: Requisite+After (a start fails fast
  # while one is missing, and a timer never mounts a pool that was unmounted on purpose), plus
  # AssertPathIsMountPoint as the second guard against a "mount" that is just an empty directory.
  mounts = {
    requisite = mountUnits;
    after = mountUnits ++ [ "media-vote-setup.service" ];
    requires = [ "media-vote-setup.service" ];
    unitConfig.AssertPathIsMountPoint = cfg.requiredMounts;
    onFailure = cfg.onFailure;
  };

  job =
    name: extra:
    mounts
    // {
      description = "media-vote ${name}";
      wants = [ "network-online.target" ];
      after = mounts.after ++ [ "network-online.target" ];
      environment.MEDIA_VOTE_CONFIG = configFile;
      serviceConfig =
        hardening
        // {
          Type = "oneshot";
          User = cfg.user;
          Group = cfg.group;
          SupplementaryGroups = cfg.jobs.supplementaryGroups;
          EnvironmentFile = lib.optional (cfg.jobs.environmentFile != null) cfg.jobs.environmentFile;
          ExecStart = "${exe} ${name}";
          ReadOnlyPaths = [ cfg.libraryRoot ];
          IPAddressAllow = loopback ++ cfg.jobs.extraAllowedAddresses;
          Nice = 10;
          IOSchedulingClass = "idle";
        }
        // extra;
    };

  timer = calendar: {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = calendar;
      Persistent = true;
      RandomizedDelaySec = "2m";
    };
  };
in
{
  options.services.media-vote = {
    enable = mkEnableOption "media-vote (rating site, candidate and deletion jobs)";

    package = mkOption {
      type = types.package;
      default = self.packages.${pkgs.stdenv.hostPlatform.system}.default;
      defaultText = lib.literalExpression "media-vote.packages.<system>.default";
      description = "The media-vote package.";
    };

    domain = mkOption {
      type = types.str;
      example = "vote.example.org";
      description = "Public host name of the site (https://<domain>; used for the Origin check and links).";
    };
    listenAddress = mkOption {
      type = types.str;
      default = "127.0.0.1";
      description = "Where the web unit listens. Keep it on loopback behind a TLS reverse proxy.";
    };
    port = mkOption {
      type = types.port;
      default = 8240;
      description = "Port of the web unit.";
    };
    stateDir = mkOption {
      type = types.str;
      default = "/var/lib/media-vote";
      description = "Database, manifest, outbox and backups. Put it inside your backup set.";
    };

    user = mkOption {
      type = types.str;
      default = "media-vote";
      description = "User of the jobs (holds the API keys).";
    };
    webUser = mkOption {
      type = types.str;
      default = "media-vote-web";
      description = "User of the web unit (no API keys).";
    };
    group = mkOption {
      type = types.str;
      default = "media-vote";
      description = "Group shared by both users (owns the database).";
    };
    uid = mkOption {
      type = types.nullOr types.int;
      default = null;
      description = "Fixed uid for `user` (null: allocated).";
    };
    webUid = mkOption {
      type = types.nullOr types.int;
      default = null;
      description = "Fixed uid for `webUser` (null: allocated).";
    };
    gid = mkOption {
      type = types.nullOr types.int;
      default = null;
      description = "Fixed gid for `group` (null: allocated).";
    };
    notifyGroup = mkOption {
      type = types.str;
      default = "media-vote-notify";
      description = "Group of the outbox directories; no members, only the notify unit gets it.";
    };
    notifyGid = mkOption {
      type = types.nullOr types.int;
      default = null;
      description = "Fixed gid for `notifyGroup` (null: allocated).";
    };

    dryRun = mkOption {
      type = types.bool;
      default = true;
      description = ''
        Run everything, delete nothing: the destructive clients (Radarr/Sonarr/qBittorrent/Seerr)
        refuse every write, and the engine records the exact calls it would make in the manifest
        (`"dry_run": true`). Turn off only after reviewing dry-run manifests.
      '';
    };
    publishCollection = mkOption {
      type = types.bool;
      default = false;
      description = "Maintain the Leaving-soon collection in Jellyfin (off: Leaving soon is only shown on the site).";
    };
    collectionName = mkOption {
      type = types.str;
      default = "Leaving soon";
      description = "Name of the Jellyfin collection.";
    };
    months = mkOption {
      type = types.ints.positive;
      default = 6;
      description = "Age and inactivity threshold, and the interval of the requester prompts.";
    };
    graceDays = mkOption {
      type = types.ints.positive;
      default = 14;
      description = "Days an approved title stays in Leaving soon before it is deleted.";
    };
    heldCancelDays = mkOption {
      type = types.ints.positive;
      default = 14;
      description = "A held deletion is cancelled after this many days.";
    };
    minSeedDays = mkOption {
      type = types.number;
      default = 14;
      description = "Seeding guard: a torrent is removed once it seeded this long ...";
    };
    minRatio = mkOption {
      type = types.number;
      default = 1.0;
      description = "... or reached this ratio; until then its removal is queued and retried daily.";
    };
    queueAlertDays = mkOption {
      type = types.ints.positive;
      default = 30;
      description = "Push the owner when a torrent removal stays queued this long.";
    };
    importExclusion = mkOption {
      type = types.bool;
      default = true;
      description = ''
        Add an import-list exclusion on delete. In Radarr and Sonarr this only stops import lists
        from adding the title again; a manual add or a Seerr request still works.
      '';
    };
    adminUsers = mkOption {
      type = types.listOf types.str;
      default = [ ];
      description = "Jellyfin user names allowed to review (they must also be Jellyfin administrators).";
    };
    ignoredUsers = mkOption {
      type = types.listOf types.str;
      default = [ ];
      description = "Jellyfin user names whose plays and votes are ignored (service accounts).";
    };
    sessionDays = mkOption {
      type = types.ints.positive;
      default = 30;
      description = "Session lifetime.";
    };
    adminIdleHours = mkOption {
      type = types.ints.positive;
      default = 24;
      description = "Admin sessions end after this long without a request.";
    };

    badges = {
      enable = mkOption {
        type = types.bool;
        default = false;
        description = ''
          Mark the titles in Leaving soon in jellyfin-web and the apps that wrap it (Jellyfin for
          Android and iOS, webOS, Jellyfin Media Player): a label on their posters and a line under
          the title on their page. media-vote keeps these rules as one block between two marker
          comments in the server's Branding custom CSS and never changes the rest of it. Native apps
          don't load that CSS.
        '';
      };
      label = mkOption {
        type = types.str;
        default = "Leaving {date}";
        description = "Poster label; placeholders {date} (the day the grace period ends) and {site}.";
      };
      labelUndated = mkOption {
        type = types.str;
        default = "Leaving soon";
        description = "Poster label once that day has passed (the deletion is held).";
      };
      detail = mkOption {
        type = types.str;
        default = "Leaving on {date}. Play it or mark it as a favourite to keep it, or vote on {site}.";
        description = "Line under the title on the item's page; placeholders {date} and {site}.";
      };
      detailUndated = mkOption {
        type = types.str;
        default = "Leaving soon. Play it or mark it as a favourite to keep it, or vote on {site}.";
        description = "That line once the day has passed.";
      };
      dateFormat = mkOption {
        type = types.str;
        default = "%b %d";
        example = "%d.%m.";
        description = "strftime format of {date}. Month names (%b, %B) are always English (no locale is set): for other languages use digits.";
      };
    };

    nudge = {
      enable = mkOption {
        type = types.bool;
        default = false;
        description = "Show a pop-up in Jellyfin (at most weekly per user) when someone has votes pending.";
      };
      text = mkOption {
        type = types.str;
        default = "{pending} title(s) on {site} are waiting for your vote. Thanks for helping keep the server tidy!";
        description = "Pop-up text; placeholders {pending} {prompts} {leaving} {unrated} {site}.";
      };
      minUnrated = mkOption {
        type = types.ints.positive;
        default = 5;
        description = "Unrated watched titles that alone justify a nudge.";
      };
      hours = mkOption {
        type = types.listOf types.int;
        default = [
          8
          23
        ];
        description = "Local hours [from, to) in which nudges are sent.";
      };
    };

    urls = {
      jellyfin = mkOption {
        type = types.str;
        default = "http://127.0.0.1:8096";
        description = "Jellyfin base URL (the web unit uses it too).";
      };
      radarr = mkOption {
        type = types.str;
        default = "http://127.0.0.1:7878";
        description = "Radarr base URL.";
      };
      sonarr = mkOption {
        type = types.str;
        default = "http://127.0.0.1:8989";
        description = "Sonarr base URL.";
      };
      seerr = mkOption {
        type = types.str;
        default = "http://127.0.0.1:5055";
        description = "Seerr / Jellyseerr / Overseerr base URL.";
      };
      qbittorrent = mkOption {
        type = types.str;
        default = "http://127.0.0.1:8080";
        description = "qBittorrent Web UI base URL.";
      };
    };
    seerrServiceIds = {
      radarr = mkOption {
        type = types.int;
        default = 0;
        description = "Seerr's id of this Radarr server (Settings > Services).";
      };
      sonarr = mkOption {
        type = types.int;
        default = 0;
        description = "Seerr's id of this Sonarr server.";
      };
    };

    libraryRoot = mkOption {
      type = types.str;
      example = "/srv/media";
      description = ''
        Host directory holding the library (and usually the download folders). The jobs read it;
        only paths below Radarr's/Sonarr's root folders inside it are ever deleted (by the arrs).
      '';
    };
    pathMap = mkOption {
      type = types.attrsOf types.str;
      default = { };
      example = {
        "/data" = "/srv/media";
      };
      description = "Container path prefix -> host path prefix, for every service's paths.";
    };
    pathMapOverrides = mkOption {
      type = types.attrsOf (types.attrsOf types.str);
      default = { };
      example = {
        qbittorrent."/downloads" = "/srv/media/torrents";
      };
      description = "Per-service path maps (jellyfin, radarr, sonarr, qbittorrent) replacing `pathMap`.";
    };
    forbiddenSubdirs = mkOption {
      type = types.listOf types.str;
      default = [
        ".recycle"
        "torrents"
        "usenet"
      ];
      description = "Directories below libraryRoot that are never deleted from and never count as library.";
    };

    requiredMounts = mkOption {
      type = types.listOf types.str;
      default = [ ];
      description = "Mount points every unit needs (Requisite+After+AssertPathIsMountPoint).";
    };
    notifyCommand = mkOption {
      type = types.nullOr types.str;
      default = null;
      description = "Owner notifications: run as `<command> <title> <message>` by media-vote-notify. null: journal only.";
    };
    onFailure = mkOption {
      type = types.listOf types.str;
      default = [ ];
      description = "OnFailure= units for every media-vote unit.";
    };

    web = {
      environmentFile = mkOption {
        type = types.nullOr types.path;
        default = null;
        description = "EnvironmentFile with MEDIA_VOTE_SECRET (32+ random characters) and nothing else.";
      };
      extraAllowedAddresses = mkOption {
        type = types.listOf types.str;
        default = [ ];
        description = "IPAddressAllow= beyond loopback for the web unit (only if Jellyfin is elsewhere).";
      };
    };
    jobs = {
      environmentFile = mkOption {
        type = types.nullOr types.path;
        default = null;
        description = "EnvironmentFile with MEDIA_VOTE_{JELLYFIN,RADARR,SONARR,SEERR}_KEY.";
      };
      extraAllowedAddresses = mkOption {
        type = types.listOf types.str;
        default = [ ];
        description = "IPAddressAllow= beyond loopback for the jobs (e.g. qBittorrent's address).";
      };
      supplementaryGroups = mkOption {
        type = types.listOf types.str;
        default = [ ];
        description = "Groups the jobs need to read the library.";
      };
    };

    timers = {
      candidates = mkOption {
        type = types.str;
        default = "Mon 07:00";
        description = "OnCalendar of the weekly candidates run.";
      };
      daily = mkOption {
        type = types.str;
        default = "*-*-* 09:00";
        description = "OnCalendar of the daily run.";
      };
      sync = mkOption {
        type = types.str;
        default = "*:0/2";
        description = "OnCalendar of the sync run.";
      };
      backup = mkOption {
        type = types.str;
        default = "*-*-* 02:30";
        description = "OnCalendar of the database backup (schedule it before your backup tool runs).";
      };
    };
  };

  config = mkIf cfg.enable {
    assertions = [
      {
        assertion = lib.hasPrefix "/" cfg.libraryRoot && lib.hasPrefix "/" cfg.stateDir;
        message = "services.media-vote: libraryRoot and stateDir must be absolute paths.";
      }
      {
        assertion = !(lib.hasPrefix "${cfg.libraryRoot}/" "${cfg.stateDir}/");
        message = "services.media-vote: stateDir must not be inside libraryRoot (the jobs mount the library read-only).";
      }
      {
        assertion = lib.length cfg.nudge.hours == 2;
        message = "services.media-vote.nudge.hours is [from to].";
      }
    ];

    users.groups.${cfg.group} = lib.optionalAttrs (cfg.gid != null) { inherit (cfg) gid; };
    users.groups.${cfg.notifyGroup} = lib.optionalAttrs (cfg.notifyGid != null) {
      gid = cfg.notifyGid;
    };
    users.users.${cfg.user} = {
      isSystemUser = true;
      inherit (cfg) group;
      description = "media-vote jobs";
    }
    // lib.optionalAttrs (cfg.uid != null) { inherit (cfg) uid; };
    users.users.${cfg.webUser} = {
      isSystemUser = true;
      inherit (cfg) group;
      description = "media-vote web";
    }
    // lib.optionalAttrs (cfg.webUid != null) { uid = cfg.webUid; };

    environment.systemPackages = [
      (pkgs.writeShellScriptBin "media-vote-admin" ''
        # Run a media-vote command as the jobs user with its environment: media-vote-admin status
        exec ${config.systemd.package}/bin/systemd-run --pipe --wait --quiet --collect \
          --uid=${cfg.user} --gid=${cfg.group} \
          ${
            lib.optionalString (
              cfg.jobs.environmentFile != null
            ) "--property=EnvironmentFile=${cfg.jobs.environmentFile}"
          } \
          --setenv=MEDIA_VOTE_CONFIG=${configFile} ${exe} "$@"
      '')
    ];

    systemd.services = {
      media-vote-setup = {
        description = "media-vote state directory";
        requisite = mountUnits;
        after = mountUnits;
        unitConfig.AssertPathIsMountPoint = cfg.requiredMounts;
        inherit (cfg) onFailure;
        serviceConfig = {
          Type = "oneshot";
          RemainAfterExit = true;
          # Directories only, never a file inside them (no chmod/chgrp over anything the app can
          # create): each one is opened relative to its parent with O_NOFOLLOW and changed
          # through its fd (media_vote/statedir.py). (Not systemd-tmpfiles: it refuses any
          # stateDir whose parent belongs to an ordinary user, as /srv/<user>/... often does.)
          ExecStart = "${exe} --state-dir ${lib.escapeShellArg cfg.stateDir} setup-state --user ${cfg.user} --group ${cfg.group} --notify-group ${cfg.notifyGroup}";
          CapabilityBoundingSet = [
            "CAP_CHOWN"
            "CAP_FOWNER"
            "CAP_DAC_OVERRIDE"
          ];
          NoNewPrivileges = true;
          PrivateNetwork = true;
          PrivateTmp = true;
          ProtectKernelTunables = true;
          ProtectKernelModules = true;
          ProtectControlGroups = true;
          RestrictAddressFamilies = "none";
        };
      };

      media-vote-web = mounts // {
        description = "media-vote web";
        wantedBy = [ "multi-user.target" ];
        environment.MEDIA_VOTE_CONFIG = configFile;
        serviceConfig = hardening // {
          User = cfg.webUser;
          Group = cfg.group;
          EnvironmentFile = lib.optional (cfg.web.environmentFile != null) cfg.web.environmentFile;
          ExecStart = "${exe} serve";
          Restart = "on-failure";
          RestartSec = "5s";
          ProtectHome = true;
          IPAddressAllow = loopback ++ cfg.web.extraAllowedAddresses;
          # The database and nothing else: never the outbox, the manifest or the job lock.
          ReadWritePaths = [ "${cfg.stateDir}/db" ];
          # The library is none of its business.
          InaccessiblePaths = [ "-${cfg.libraryRoot}" ];
        };
      };

      media-vote-candidates = job "candidates" { };
      media-vote-daily = (job "daily" { TimeoutStartSec = "6h"; }) // {
        # Never kill a deletion run on a switch; the next run picks up the new code.
        restartIfChanged = false;
      };
      media-vote-sync = job "sync" { };
      media-vote-backup = mounts // {
        description = "media-vote database backup";
        environment.MEDIA_VOTE_CONFIG = configFile;
        serviceConfig = hardening // {
          Type = "oneshot";
          User = cfg.user;
          Group = cfg.group;
          ExecStart = "${exe} backup-db";
          PrivateNetwork = true;
        };
      };
    }
    // lib.optionalAttrs (cfg.notifyCommand != null) {
      media-vote-notify = {
        description = "media-vote notifications";
        requisite = mountUnits;
        after = mountUnits ++ [ "media-vote-setup.service" ];
        unitConfig.ConditionPathIsDirectory = [
          "${cfg.stateDir}/outbox"
          "${cfg.stateDir}/outbox-failed"
        ];
        inherit (cfg) onFailure;
        serviceConfig = {
          Type = "oneshot";
          # root for commands that need it (systemd-run, root-only secrets), but without any
          # capability. `group` only to enter <stateDir> (0750); `notifyGroup` for the outbox.
          User = "root";
          SupplementaryGroups = [
            cfg.group
            cfg.notifyGroup
          ];
          ExecStart = "${exe} --state-dir ${lib.escapeShellArg cfg.stateDir} notify-drain --command ${lib.escapeShellArg cfg.notifyCommand} --owner ${cfg.user}";
          CapabilityBoundingSet = "";
          AmbientCapabilities = "";
          NoNewPrivileges = true;
          PrivateTmp = true;
          ProtectSystem = "strict";
          ProtectHome = true;
          # stateDir itself, not outbox/outbox-failed: systemd resolves symlinks in these paths,
          # and the jobs user could swap the subdirectories for symlinks, but not stateDir (its
          # parent is not theirs). Inside, file permissions apply (no capabilities), and the
          # drain writes only through the two directory fds it opened with O_NOFOLLOW.
          ReadWritePaths = [ cfg.stateDir ];
        };
      };
    };

    systemd.paths = lib.optionalAttrs (cfg.notifyCommand != null) {
      media-vote-notify = {
        wantedBy = [ "paths.target" ];
        pathConfig.DirectoryNotEmpty = "${cfg.stateDir}/outbox";
      };
    };

    systemd.timers = {
      media-vote-candidates = timer cfg.timers.candidates;
      media-vote-daily = timer cfg.timers.daily;
      media-vote-sync = {
        wantedBy = [ "timers.target" ];
        timerConfig = {
          OnCalendar = cfg.timers.sync;
          AccuracySec = "10s";
        };
      };
      media-vote-backup = timer cfg.timers.backup;
    };
  };
}
