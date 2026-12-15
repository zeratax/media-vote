"""Which torrents belong to a title, and whether removing them is safe. Pure (no I/O).

A library file is usually a hardlink of a torrent's file: deleting only the library copy frees
nothing while the torrent keeps its link. So:

- Linked torrents: the infohashes in the arr history (downloadId, 40 hex digits) and every
  torrent with a file whose (st_dev, st_ino) equals one of the title's files. Never by name.
- Groups: torrents that share a file path or an inode (cross-seeds of the same data) are one
  group, closed transitively over ALL torrents, and are removed together or not at all.
- nlink accounting instead of a library walk: an inode's link count must be fully explained by
  the title's own library paths plus the group's distinct file paths. One link more (another
  title, a copy in the recycle bin, a cross-seed outside the client, a manual copy) means the
  group is kept and the link reported; removing it would free nothing and might break something.
- A group is removed only if every member is complete and passes the seeding guard (seeding
  time >= min days or ratio >= min ratio); otherwise it is queued and retried daily.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field

from .model import Stat, Torrent
from .rules import seed_guard

BAD_STATES = {"error", "missingFiles", "unknown", "checkingUP", "checkingDL", "checkingResumeData", "moving"}


@dataclass
class GroupPlan:
    hashes: list[str]
    names: list[str]
    action: str  # remove | queue | keep
    why: list[str] = field(default_factory=list)
    linked_by: dict[str, str] = field(default_factory=dict)  # hash -> history | inode | cross-seed
    bytes: int = 0  # bytes this group's removal frees (after the recycle purge), if removed

    def as_dict(self) -> dict:
        return {"hashes": self.hashes, "names": self.names, "action": self.action, "why": self.why,
                "linked_by": self.linked_by, "bytes": self.bytes}


@dataclass
class TorrentPlan:
    groups: list[GroupPlan] = field(default_factory=list)
    freed_now: int = 0  # by the arr delete + groups removed right away
    freed_eventually: int = 0  # + queued groups once they pass the guard
    unexplained: list[str] = field(default_factory=list)
    own_links: dict[tuple[int, int], int] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"groups": [g.as_dict() for g in self.groups], "freed_now": self.freed_now,
                "freed_eventually": self.freed_eventually, "unexplained": self.unexplained,
                "own_links": [[d, i, n] for (d, i), n in sorted(self.own_links.items())]}


def closure(torrents: list[Torrent], start: set[str]) -> set[str]:
    """Hashes of every torrent connected to `start` by a shared path or inode (transitively)."""
    by_path: dict[str, set[int]] = defaultdict(set)
    by_inode: dict[tuple[int, int], set[int]] = defaultdict(set)
    for i, t in enumerate(torrents):
        for f in t.files:
            if f.path:
                by_path[f.path].add(i)
            if f.stat:
                by_inode[f.stat.inode].add(i)
    stack = [i for i, t in enumerate(torrents) if t.hash in start]
    seen = set(stack)
    while stack:
        i = stack.pop()
        for f in torrents[i].files:
            nbrs = (by_path.get(f.path, set()) if f.path else set()) | (
                by_inode.get(f.stat.inode, set()) if f.stat else set())
            for j in nbrs - seen:
                seen.add(j)
                stack.append(j)
    return {torrents[i].hash for i in seen}


def plan(
    title_files: list[tuple[str, Stat]],
    torrents: list[Torrent],
    history_ids: set[str],
    min_seed_days: float,
    min_ratio: float,
    own_links: dict[tuple[int, int], int] | None = None,
) -> TorrentPlan:
    """`own_links` overrides the title's own link count per inode (a retry after the arr delete
    passes what the accounting saw before it: the recycle bin renames, it adds no link)."""
    inode_size: dict[tuple[int, int], int] = {}
    inode_nlink: dict[tuple[int, int], int] = {}
    own: Counter = Counter()
    for _path, st in title_files:
        own[st.inode] += 1
        inode_size[st.inode] = st.size
        inode_nlink[st.inode] = st.nlink
    if own_links is not None:
        own = Counter(own_links)
    title_inodes = set(own)

    by_path: dict[str, set[int]] = defaultdict(set)
    by_inode: dict[tuple[int, int], set[int]] = defaultdict(set)
    for i, t in enumerate(torrents):
        for f in t.files:
            if f.path:
                by_path[f.path].add(i)
            if f.stat:
                by_inode[f.stat.inode].add(i)
                inode_size.setdefault(f.stat.inode, f.stat.size)
                inode_nlink[f.stat.inode] = f.stat.nlink

    seeds: dict[int, str] = {}
    hist = {h.lower() for h in history_ids}
    for i, t in enumerate(torrents):
        if t.ids & hist:
            seeds[i] = "history"
        elif any(f.stat and f.stat.inode in title_inodes for f in t.files):
            seeds[i] = "inode"

    out = TorrentPlan(own_links=dict(own))
    seen: set[int] = set()
    for start in sorted(seeds):
        if start in seen:
            continue
        comp, stack = [], [start]
        seen.add(start)
        while stack:
            i = stack.pop()
            comp.append(i)
            for f in torrents[i].files:
                nbrs = (by_path.get(f.path, set()) if f.path else set()) | (
                    by_inode.get(f.stat.inode, set()) if f.stat else set())
                for j in nbrs:
                    if j not in seen:
                        seen.add(j)
                        stack.append(j)
        comp.sort(key=lambda i: torrents[i].hash)
        members = [torrents[i] for i in comp]
        g = GroupPlan(hashes=[t.hash for t in members], names=[t.name for t in members], action="remove")
        for i in comp:
            g.linked_by[torrents[i].hash] = seeds.get(i, "cross-seed")

        paths_by_inode: dict[tuple[int, int], set[str]] = defaultdict(set)
        missing = False
        symlinks = []
        for t in members:
            for f in t.files:
                if f.stat is None:
                    missing = True
                    g.why.append(f"{t.name}: file missing on disk: {f.path}")
                elif f.symlink:
                    # A symlink is no hardlink: removing it frees nothing, removing its target
                    # breaks it. Groups with symlinks are never removed (queued and reported).
                    symlinks.append(f.path)
                elif f.path:
                    paths_by_inode[f.stat.inode].add(f.path)
        unexplained = False
        for inode, paths in sorted(paths_by_inode.items()):
            expected = own.get(inode, 0) + len(paths)
            nlink = inode_nlink.get(inode, 0)
            if nlink > expected:
                unexplained = True
                msg = (f"{sorted(paths)[0]}: {nlink} links, only {expected} explained "
                       f"({own.get(inode, 0)} library + {len(paths)} torrent)")
                g.why.append("unexplained link: " + msg)
                out.unexplained.append(msg)
            elif nlink < expected and own_links is None:
                # (A retry after the arr delete passes own_links: fewer links then only means the
                # recycle bin was purged.)
                unexplained = True
                g.why.append(f"{sorted(paths)[0]}: link count {nlink} below {expected}, data inconsistent")
        incomplete = [t.name for t in members if t.progress < 1 or t.state in BAD_STATES]
        unguarded = [t.name for t in members if not seed_guard(t.seeding_time, t.ratio, min_seed_days, min_ratio)]
        if unexplained:
            g.action = "keep"
        elif incomplete or unguarded or missing or symlinks:
            g.action = "queue"
            g.why += [f"symlink, never removed automatically: {p}" for p in symlinks]
            g.why += [f"incomplete or errored: {n}" for n in incomplete]
            g.why += [f"seeding guard not met: {n}" for n in unguarded]
        # Bytes the group's removal frees: inodes whose every link is in the group or the title.
        g.bytes = sum(inode_size.get(inode, 0) for inode, paths in paths_by_inode.items()
                      if inode_nlink.get(inode, 0) == own.get(inode, 0) + len(paths))
        out.groups.append(g)

    # Title inodes: freed by the arr delete alone, or together with the groups holding them.
    group_of_inode: dict[tuple[int, int], list[GroupPlan]] = defaultdict(list)
    group_paths: dict[tuple[int, int], int] = Counter()
    for g, comp_hashes in ((g, set(g.hashes)) for g in out.groups):
        ps: dict[tuple[int, int], set[str]] = defaultdict(set)
        for t in torrents:
            if t.hash in comp_hashes:
                for f in t.files:
                    if f.stat and f.path and not f.symlink:
                        ps[f.stat.inode].add(f.path)
        for inode, paths in ps.items():
            group_of_inode[inode].append(g)
            group_paths[inode] += len(paths)
    for inode in title_inodes:
        size = inode_size.get(inode, 0)
        nlink = inode_nlink.get(inode, 0)
        gs = group_of_inode.get(inode, [])
        if nlink == own[inode] and not gs:
            out.freed_now += size
            out.freed_eventually += size
        elif gs and nlink == own[inode] + group_paths[inode]:
            if all(g.action == "remove" for g in gs):
                out.freed_now += size
            if all(g.action in ("remove", "queue") for g in gs):
                out.freed_eventually += size
    for g in out.groups:
        extra = 0
        # torrent-only files (samples, extras, superseded versions) freed by the removal
        ps2: dict[tuple[int, int], set[str]] = defaultdict(set)
        for t in torrents:
            if t.hash in g.hashes:
                for f in t.files:
                    if f.stat and f.path and not f.symlink and f.stat.inode not in title_inodes:
                        ps2[f.stat.inode].add(f.path)
        for inode, paths in ps2.items():
            if inode_nlink.get(inode, 0) == len(paths):
                extra += inode_size.get(inode, 0)
        if g.action == "remove":
            out.freed_now += extra
        if g.action in ("remove", "queue"):
            out.freed_eventually += extra
    return out
