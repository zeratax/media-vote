"""R8/R9: torrent linking, cross-seed groups, nlink accounting, seeding guard."""

from media_vote import torrents
from media_vote.model import Stat, Torrent, TorrentFile

LIB = "/lib/Movies/A/a.mkv"


def st(ino, nlink, size=1000, dev=1):
    return Stat(dev, ino, nlink, size)


def tor(h, files, seeding_days=30, ratio=2.0, progress=1.0, state="stoppedUP", name=None, v1=None, v2=None):
    ids = {h}
    if v1:
        ids.add(v1)
    if v2:
        ids.add(v2[:40])
    return Torrent(h, ids, name or h[:6], "cat", state, progress, ratio, int(seeding_days * 86400),
                   [TorrentFile(p, s.size if s else 0, s) for p, s in files])


H1, H2, H3, H4 = "1" * 40, "2" * 40, "3" * 40, "4" * 40


def test_hardlinked_torrent_is_removed_and_frees_the_bytes():
    t = tor(H1, [("/lib/torrents/a.mkv", st(10, 2))])
    other = tor(H2, [("/lib/torrents/unrelated.mkv", st(99, 1))], name="a.mkv")  # same name, other data
    p = torrents.plan([(LIB, st(10, 2))], [t, other], set(), 14, 1.0)
    assert [g.hashes for g in p.groups] == [[H1]] and p.groups[0].action == "remove"
    assert p.groups[0].linked_by == {H1: "inode"}
    assert p.freed_now == 1000 and p.freed_eventually == 1000


def test_library_only_file_is_freed_without_torrents():
    p = torrents.plan([(LIB, st(10, 1))], [], set(), 14, 1.0)
    assert p.groups == [] and p.freed_now == 1000


def test_seeding_guard_queues_the_group():
    t = tor(H1, [("/lib/torrents/a.mkv", st(10, 2))], seeding_days=3, ratio=0.2)
    p = torrents.plan([(LIB, st(10, 2))], [t], set(), 14, 1.0)
    assert p.groups[0].action == "queue" and "seeding guard" in p.groups[0].why[0]
    assert p.freed_now == 0 and p.freed_eventually == 1000
    # ratio alone passes the guard
    t.ratio = 1.0
    assert torrents.plan([(LIB, st(10, 2))], [t], set(), 14, 1.0).groups[0].action == "remove"


def test_cross_seeds_are_grouped_by_inode_and_by_path_and_go_together():
    a = tor(H1, [("/lib/torrents/a.mkv", st(10, 3))])
    b = tor(H2, [("/lib/torrents/cross/a.mkv", st(10, 3))])  # same inode, other path
    c = tor(H3, [("/lib/torrents/cross/a.mkv", st(10, 3))])  # same path as b (unexpected but possible)
    p = torrents.plan([(LIB, st(10, 3))], [a, b, c], set(), 14, 1.0)
    assert len(p.groups) == 1 and sorted(p.groups[0].hashes) == [H1, H2, H3]
    assert p.groups[0].action == "remove" and p.freed_now == 1000
    # one member under the guard keeps the whole group queued
    b.seeding_time = 0
    b.ratio = 0
    p = torrents.plan([(LIB, st(10, 3))], [a, b, c], set(), 14, 1.0)
    assert p.groups[0].action == "queue" and p.freed_now == 0


def test_unexplained_link_keeps_the_group():
    # 3 links: library + torrent + something else (another title, a manual copy, the recycle bin)
    t = tor(H1, [("/lib/torrents/a.mkv", st(10, 3))])
    p = torrents.plan([(LIB, st(10, 3))], [t], set(), 14, 1.0)
    assert p.groups[0].action == "keep" and p.unexplained and p.freed_eventually == 0


def test_season_pack_shared_with_another_title_is_kept():
    pack = tor(H1, [("/lib/torrents/pack/e1.mkv", st(10, 2)), ("/lib/torrents/pack/e2.mkv", st(11, 2))])
    # only e1 is this title's; e2 is linked into another title's folder
    p = torrents.plan([("/lib/Shows/A/e1.mkv", st(10, 2))], [pack], set(), 14, 1.0)
    assert p.groups[0].action == "keep"


def test_history_linked_superseded_torrent_is_removed_and_its_bytes_count():
    old = tor(H2, [("/lib/torrents/old-version.mkv", st(20, 1, size=500))])
    cur = tor(H1, [("/lib/torrents/a.mkv", st(10, 2))])
    p = torrents.plan([(LIB, st(10, 2))], [cur, old], {H2.upper()}, 14, 1.0)
    by = {g.hashes[0]: g for g in p.groups}
    assert by[H2].linked_by == {H2: "history"} and by[H2].action == "remove"
    assert p.freed_now == 1500


def test_hybrid_torrent_matches_history_by_v1_or_truncated_v2():
    v2 = "e" * 64
    t = tor("e" * 40, [("/lib/torrents/x.mkv", st(30, 1))], v1="f" * 40, v2=v2)
    assert torrents.plan([], [t], {"F" * 40}, 14, 1.0).groups[0].hashes == ["e" * 40]
    assert torrents.plan([], [t], {"E" * 40}, 14, 1.0).groups


def test_incomplete_or_missing_files_queue():
    t = tor(H1, [("/lib/torrents/a.mkv", st(10, 2))], progress=0.5, state="stoppedDL")
    assert torrents.plan([(LIB, st(10, 2))], [t], set(), 14, 1.0).groups[0].action == "queue"
    t = tor(H1, [("/lib/torrents/a.mkv", st(10, 2)), ("/lib/torrents/gone.nfo", None)])
    assert torrents.plan([(LIB, st(10, 2))], [t], set(), 14, 1.0).groups[0].action == "queue"


def test_retry_after_the_recycle_purge_still_removes():
    # Before the arr delete: library link + torrent link. After the recycle purge: torrent only.
    t = tor(H1, [("/lib/torrents/a.mkv", st(10, 1))])
    own = {(1, 10): 1}
    p = torrents.plan([], [t], {H1}, 14, 1.0, own_links=own)
    assert p.groups[0].action == "remove"
    # without own_links the same data looks inconsistent? no: an inode only in the torrent is fine
    assert torrents.plan([], [t], {H1}, 14, 1.0).groups[0].action == "remove"
    # but an extra link that appeared since is still refused
    t2 = tor(H1, [("/lib/torrents/a.mkv", st(10, 3))])
    assert torrents.plan([], [t2], {H1}, 14, 1.0, own_links=own).groups[0].action == "keep"
