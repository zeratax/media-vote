"""Hard rules 2 and 3, the candidate rule, aggregation (R3), Sonarr season numbering (R4),
fingerprints and re-checks (R6). Pure functions, no I/O."""

from datetime import timedelta

import pytest

from helpers import (ALICE, BOB, CAROL, KNOWN, NOW, OLD, RECENT, USERS, iid, linked, movie, movie_items, played, req,
                     series, series_items)
from media_vote import rules
from media_vote.model import Claim, Stat, User, UserData


def evaluate(e, items, ud, requests=(), claims=(), answered_no=(), released=(), users=USERS, known=KNOWN):
    lk = linked([e], items)
    el = lk.by_entity[e.key]
    agg = rules.aggregate(e, el, list(users), ud)
    prots = rules.protections(e, agg, list(requests), list(claims), known, set(answered_no), set(released))
    v = rules.candidate(e, agg, prots, known, NOW, 6)
    return agg, prots, v


# ── candidate rule ───────────────────────────────────────────────────────────────────────


def test_never_played_old_movie_is_candidate():
    e = movie()
    _, prots, v = evaluate(e, movie_items(e, [iid(1)]), {})
    assert v.qualifies and prots == [] and v.reasons == ["never_played"]


def test_recent_file_is_not_candidate():
    e = movie(added=RECENT)
    _, _, v = evaluate(e, movie_items(e, [iid(1)]), {})
    assert not v.qualifies and any("newest file" in b for b in v.blockers)


def test_played_within_months_is_not_candidate_but_dislike_makes_it_one():
    e = movie()
    items = movie_items(e, [iid(1)])
    _, _, v = evaluate(e, items, {(BOB.id, iid(1)): played()})
    assert not v.qualifies and v.reasons == []
    _, _, v = evaluate(e, items, {(BOB.id, iid(1)): played(likes=False)})
    assert v.qualifies and v.reasons == ["disliked:bob"]


def test_played_long_ago_is_candidate():
    e = movie()
    _, _, v = evaluate(e, movie_items(e, [iid(1)]), {(BOB.id, iid(1)): played(at=OLD)})
    assert v.qualifies and v.reasons[0].startswith("not_played_since:")


def test_age_falls_back_to_jellyfin_date_created_and_unknown_age_never_qualifies():
    e = movie()
    e.files[0].date_added = None
    items = movie_items(e, [iid(1)])
    _, _, v = evaluate(e, items, {})
    assert not v.qualifies and "age unknown" in v.blockers
    items[0].date_created = OLD
    lk = linked([e], items)
    agg = rules.aggregate(e, lk.by_entity[e.key], USERS, {}, {iid(1): OLD})
    assert rules.candidate(e, agg, [], KNOWN, NOW, 6).qualifies


def test_months_are_calendar_months():
    from datetime import datetime, timezone

    t = datetime(2026, 8, 31, tzinfo=timezone.utc)
    assert rules.months_before(t, 6) == datetime(2026, 2, 28, tzinfo=timezone.utc)
    assert rules.months_after(datetime(2026, 1, 31, tzinfo=timezone.utc), 1).day == 28


# ── rule 3: likes, favorites, claims, new requests protect ──────────────────────────────────


def test_any_like_or_favorite_protects():
    e = movie()
    items = movie_items(e, [iid(1)])
    for ud in (UserData(likes=True), UserData(favorite=True)):
        _, prots, v = evaluate(e, items, {(CAROL.id, iid(1)): ud, (BOB.id, iid(1)): played(at=OLD, likes=False)})
        assert not v.qualifies and prots[0].kind in ("like", "favorite")


def test_series_like_on_episode_or_season_protects_but_dislike_counts_only_on_series():
    e = series()
    items, by_file = series_items(e, iid(500), 1000)
    season_item = next(i.id for i in items if i.type == "Season")
    ep = by_file[e.files[0].id]
    _, prots, _ = evaluate(e, items, {(BOB.id, ep): UserData(likes=True)})
    assert [p.kind for p in prots] == ["like"]
    _, prots, _ = evaluate(e, items, {(BOB.id, season_item): UserData(favorite=True)})
    assert [p.kind for p in prots] == ["favorite"]
    # A dislike on an episode is not a dislike of the series.
    agg, _, v = evaluate(e, items, {(BOB.id, ep): played(at=RECENT, likes=False)})
    assert not agg.user(BOB.id).disliked and not v.qualifies
    agg, _, v = evaluate(e, items, {(BOB.id, iid(500)): UserData(likes=False), (BOB.id, ep): played()})
    assert agg.user(BOB.id).disliked and v.qualifies


def test_keep_claim_is_released_only_by_what_happens_after_it():
    """Finding 2: old plays never void a claim; a play after it, a rating after it, or the
    claimant's own "no" (which deletes the row) do."""
    e = movie()
    items = movie_items(e, [iid(1)])
    claim = Claim(1, e.key, CAROL.id, "carol", RECENT, likes_before={})
    _, prots, v = evaluate(e, items, {}, claims=[claim])
    assert not v.qualifies and prots[0].kind == "claim"
    # watched long before the claim (or a day before): still claimed
    for at in (OLD, RECENT - timedelta(days=1)):
        _, prots, _ = evaluate(e, items, {(CAROL.id, iid(1)): played(at=at)}, claims=[claim])
        assert [p.kind for p in prots] == ["claim"], at
    # watched after the claim: released
    _, prots, _ = evaluate(e, items, {(CAROL.id, iid(1)): played(at=RECENT + timedelta(days=1))}, claims=[claim])
    assert prots == []
    # rated on the site after the claim: released
    rated = Claim(1, e.key, CAROL.id, "carol", RECENT, likes_before={}, rated_at=RECENT + timedelta(days=1))
    _, prots, _ = evaluate(e, items, {(CAROL.id, iid(1)): played(at=OLD)}, claims=[rated])
    assert prots == []
    # a Jellyfin rating that was already there when the claim was made does not release it ...
    before = Claim(1, e.key, CAROL.id, "carol", RECENT, likes_before={iid(1): False})
    _, prots, _ = evaluate(e, items, {(CAROL.id, iid(1)): UserData(likes=False)}, claims=[before])
    assert [p.kind for p in prots] == ["claim"]
    # ... a changed one does (here: a dislike set after the claim)
    _, prots, _ = evaluate(e, items, {(CAROL.id, iid(1)): UserData(likes=False)}, claims=[claim])
    assert prots == []
    # compared as values over all linked items, not per item id: the same rating on a duplicate
    # (or on an item Jellyfin re-created under a new id) is not a new rating (finding 5)
    dup_items = movie_items(e, [iid(1), iid(2)], ["Movies", "Films"])
    same = Claim(1, e.key, CAROL.id, "carol", RECENT, likes_before={iid(9): False})
    _, prots, _ = evaluate(e, dup_items, {(CAROL.id, iid(1)): UserData(likes=False),
                                          (CAROL.id, iid(2)): UserData(likes=False)}, claims=[same])
    assert [p.kind for p in prots] == ["claim"]
    _, prots, _ = evaluate(e, dup_items, {(CAROL.id, iid(2)): UserData(likes=True)}, claims=[same])
    assert not [p for p in prots if p.kind == "claim"]
    # not recorded yet (the jobs fill likes_before within minutes): no Jellyfin rating releases it
    unknown = Claim(1, e.key, CAROL.id, "carol", RECENT)
    _, prots, _ = evaluate(e, items, {(CAROL.id, iid(1)): UserData(likes=False)}, claims=[unknown])
    assert [p.kind for p in prots] == ["claim"]


def test_keep_claim_on_a_series_needs_every_file_played_after_it():
    e = series(seasons={0: 1, 1: 2})
    items, by_file = series_items(e, iid(500), 1000)
    claim = Claim(1, e.key, CAROL.id, "carol", RECENT, likes_before={})
    after = RECENT + timedelta(days=1)
    regular = {(CAROL.id, by_file[f.id]): played(at=after) for f in e.files if f.season == 1}
    _, prots, _ = evaluate(e, items, regular, claims=[claim])
    assert prots[0].kind == "claim" and prots[0].seasons == [0]
    mixed = {**regular, (CAROL.id, by_file[e.files[0].id]): played(at=OLD)}  # the special, played long ago
    _, prots, _ = evaluate(e, items, mixed, claims=[claim])
    assert prots[0].kind == "claim"
    every = {(CAROL.id, by_file[f.id]): played(at=after) for f in e.files}
    _, prots, _ = evaluate(e, items, every, claims=[claim])
    assert prots == []


def test_pending_request_protects():
    e = movie()
    _, prots, v = evaluate(e, movie_items(e, [iid(1)]), {}, requests=[req(1, "movie", BOB.id, 1, tmdb=100, status=1)])
    assert not v.qualifies and prots[0].kind == "pending_request"


def test_declined_request_does_not_protect():
    e = movie()
    _, prots, v = evaluate(e, movie_items(e, [iid(1)]), {}, requests=[req(1, "movie", BOB.id, 1, tmdb=100, status=3)])
    assert v.qualifies and prots == []


# ── rule 2: the requester rule ────────────────────────────────────────────────────────────


def test_requester_rule_movie():
    e = movie()
    items = movie_items(e, [iid(1)])
    r = req(1, "movie", BOB.id, 1, tmdb=100)
    _, prots, v = evaluate(e, items, {}, requests=[r])
    assert not v.qualifies and prots[0].kind == "request" and prots[0].user_id == BOB.id
    # someone else watching it does not release it
    _, prots, _ = evaluate(e, items, {(CAROL.id, iid(1)): played(at=OLD)}, requests=[r])
    assert prots and prots[0].kind == "request"
    # released: requester played it / rated it / answered "no" / approved (2) works like completed (5)
    _, prots, v = evaluate(e, items, {(BOB.id, iid(1)): played(at=OLD)}, requests=[r])
    assert prots == [] and v.qualifies
    _, prots, _ = evaluate(e, items, {(BOB.id, iid(1)): UserData(likes=False)}, requests=[r])
    assert prots == []
    _, prots, _ = evaluate(e, items, {}, requests=[r], answered_no=[(r.ident, BOB.id)])
    assert prots == []
    _, prots, _ = evaluate(e, items, {}, requests=[req(1, "movie", BOB.id, 1, tmdb=100, status=2)])
    assert prots[0].kind == "request"
    # an answer by someone else is not the requester's answer
    _, prots, _ = evaluate(e, items, {}, requests=[r], answered_no=[(r.ident, CAROL.id)])
    assert prots[0].kind == "request"
    # an answer to an older request that had the same Seerr id is not an answer to this one
    reused = req(1, "movie", BOB.id, 1, tmdb=100, created=RECENT)
    assert reused.ident != r.ident
    _, prots, _ = evaluate(e, items, {}, requests=[reused], answered_no=[(r.ident, BOB.id)])
    assert prots[0].kind == "request"


def test_requester_identity_gone_unresolved_or_matched():
    """Owner decision A, with ids normalised on both sides: gone = Seerr's user id matches no
    Jellyfin user and its jellyfinUsername none either, or the user is disabled. No id and no
    name match = unresolved: protects until the owner releases that request."""
    e = movie()
    items = movie_items(e, [iid(1)])
    for status in (5, 1):
        gone = req(7, "movie", "f" * 32, 1, tmdb=100, status=status)
        _, prots, v = evaluate(e, items, {}, requests=[gone])
        assert prots == [] and v.qualifies
        unresolved = req(7, "movie", None, 1, tmdb=100, status=status)
        _, prots, v = evaluate(e, items, {(BOB.id, iid(1)): played(at=OLD)}, requests=[unresolved],
                               answered_no=[(unresolved.ident, "")])
        assert not v.qualifies and [p.kind for p in prots] == ["request_unresolved"]
        _, prots, v = evaluate(e, items, {}, requests=[unresolved], released=[unresolved.ident])
        assert prots == [] and v.qualifies
    # Seerr's id with dashes and capitals is the same user
    dashed = req(7, "movie", None, 1, tmdb=100)
    dashed.requester_id = "BBBBBBBB-BBBB-BBBB-BBBB-BBBBBBBBBBBB"
    assert rules.resolve_requester(dashed, KNOWN) == (BOB.id, "user")
    # an unknown id, but Seerr's jellyfinUsername names a current user: that user
    renamed = req(7, "movie", "f" * 32, 1, tmdb=100)
    renamed.requester_jf_name = "Bob"
    assert rules.resolve_requester(renamed, KNOWN) == (BOB.id, "user")
    nameonly = req(7, "movie", None, 1, tmdb=100)
    nameonly.requester_jf_name = "carol"
    _, prots, _ = evaluate(e, items, {}, requests=[nameonly])
    assert prots[0].kind == "request" and prots[0].user_id == CAROL.id
    # disabled = gone, enabled again = protects again
    disabled = {**KNOWN, BOB.id: User(BOB.id, "bob", disabled=True)}
    for status in (5, 1):
        r = req(7, "movie", BOB.id, 1, tmdb=100, status=status)
        _, prots, v = evaluate(e, items, {}, requests=[r], known=disabled)
        assert prots == [] and v.qualifies
        _, prots, _ = evaluate(e, items, {}, requests=[r])
        assert prots[0].kind in ("request", "pending_request")
    # a user who exists but is not voting (ignored account) is still a known requester
    _, prots, _ = evaluate(e, items, {}, requests=[req(8, "movie", ALICE.id, 1, tmdb=100)], users=[BOB])
    assert prots[0].kind == "request"


def test_too_many_gone_requesters_fail_the_run():
    """Safety valve: more than 10, or more than 10 % of the active requests, gone at once."""
    from media_vote.http import DataError
    from media_vote.snapshot import check_requesters

    ok = [req(i, "movie", BOB.id, 1, tmdb=100) for i in range(20)]
    check_requesters(ok + [req(99, "movie", "f" * 32, 1, tmdb=100)], KNOWN)  # 1 of 21
    with pytest.raises(DataError):
        check_requesters(ok[:5] + [req(99, "movie", "f" * 32, 1, tmdb=100)], KNOWN)  # 1 of 6
    many = [req(100 + i, "movie", "e" * 32, 1, tmdb=100) for i in range(11)]
    with pytest.raises(DataError):
        check_requesters([req(i, "movie", BOB.id, 1, tmdb=100) for i in range(200)] + many, KNOWN)  # 11 of 211
    # declined requests do not count; unresolved ones are not "gone"
    check_requesters(ok + [req(99, "movie", "f" * 32, 1, tmdb=100, status=3)] + [req(98, "movie", None, 1)], KNOWN)


def test_ambiguous_request_protects_until_the_owner_releases_that_request():
    """Finding 1: fail closed. Neither a play nor the requester's "no" lifts it; only the owner's
    explicit release of exactly this request (or the requester being gone, decision A)."""
    e = movie()
    items = movie_items(e, [iid(1)])
    for status in (5, 1):
        r = req(7, "movie", BOB.id, 1, tmdb=100, status=status)
        r.ambiguous = True
        ud = {(BOB.id, iid(1)): played(at=OLD, likes=False)}
        _, prots, v = evaluate(e, items, ud, requests=[r], answered_no=[(r.ident, BOB.id)])
        assert not v.qualifies and prots[0].kind == "request_ambiguous"
        assert prots[0].request_ident == r.ident
        other = req(7, "movie", BOB.id, 1, tmdb=100, status=status, created=RECENT)
        _, prots, _ = evaluate(e, items, ud, requests=[r], released=[other.ident])
        assert prots, "a release of another request with the same id does not count"
        _, prots, v = evaluate(e, items, ud, requests=[r], released=[r.ident])
        assert prots == [] and v.qualifies


def test_requester_rule_series_uses_sonarr_season_numbers_per_file():
    # Sonarr seasons 1 and 2; the library numbers them as Jellyfin season 1 for everything (as an
    # absolute-numbered anime library would). The request is for Sonarr season 2.
    e = series(seasons={1: 2, 2: 2})
    items, by_file = series_items(e, iid(500), 1000, jf_season=lambda s: 1)
    s2 = [f for f in e.files if f.season == 2]
    s1 = [f for f in e.files if f.season == 1]
    r = req(3, "tv", BOB.id, 2, tvdb=200, seasons=[2])
    # Watched everything in "Jellyfin season 1" except one file of Sonarr season 2: still protected.
    ud = {(BOB.id, by_file[f.id]): played() for f in s1 + s2[:1]}
    _, prots, _ = evaluate(e, items, ud, requests=[r])
    assert prots[0].kind == "request" and prots[0].seasons == [2]
    ud[(BOB.id, by_file[s2[1].id])] = played()
    _, prots, _ = evaluate(e, items, ud, requests=[r])
    assert prots == []
    # Season 2 alone is enough; season 1 unwatched does not matter.
    ud = {(BOB.id, by_file[f.id]): played() for f in s2}
    _, prots, _ = evaluate(e, items, ud, requests=[r])
    assert prots == []


def test_requester_rule_series_empty_seasons_and_seasons_without_files():
    e = series(seasons={1: 2, 2: 1})
    items, by_file = series_items(e, iid(500), 1000)
    all_but_last = {(BOB.id, by_file[f.id]): played() for f in e.files[:-1]}
    # seasons=[] means every season that has files
    _, prots, _ = evaluate(e, items, all_but_last, requests=[req(4, "tv", BOB.id, 2, tvdb=200, seasons=[])])
    assert prots and prots[0].seasons == [2]
    # requested season 3 has no files: ignored, season 1 decides
    ud = {(BOB.id, by_file[f.id]): played() for f in e.files if f.season == 1}
    _, prots, _ = evaluate(e, items, ud, requests=[req(4, "tv", BOB.id, 2, tvdb=200, seasons=[1, 3])])
    assert prots == []
    # season 0 (specials) only counts when the request names it (owner decision B)
    e0 = series(seasons={0: 1, 1: 2})
    items0, files0 = series_items(e0, iid(600), 3000)
    regular = {(BOB.id, files0[f.id]): played() for f in e0.files if f.season == 1}
    _, prots, _ = evaluate(e0, items0, regular, requests=[req(4, "tv", BOB.id, 2, tvdb=200, seasons=[])])
    assert prots == []
    _, prots, _ = evaluate(e0, items0, regular, requests=[req(4, "tv", BOB.id, 2, tvdb=200, seasons=[0, 1])])
    assert prots and prots[0].seasons == [0]
    # every requested season without files: the request still protects
    _, prots, _ = evaluate(e, items, {(BOB.id, by_file[f.id]): played() for f in e.files},
                           requests=[req(4, "tv", BOB.id, 2, tvdb=200, seasons=[5, 6])])
    assert prots and prots[0].kind == "request"


def test_series_rated_by_requester_releases():
    e = series()
    items, _ = series_items(e, iid(500), 1000)
    _, prots, _ = evaluate(e, items, {(BOB.id, iid(500)): UserData(likes=False)},
                           requests=[req(4, "tv", BOB.id, 2, tvdb=200, seasons=[1])])
    assert not [p for p in prots if p.kind == "request"]


# ── R3: aggregation over duplicates ─────────────────────────────────────────────────────


def test_aggregation_over_duplicate_items_in_two_libraries():
    e = movie()
    items = movie_items(e, [iid(1), iid(2)], ["Movies", "Films"])
    lk = linked([e], items)
    assert lk.by_entity[e.key].items == {iid(1), iid(2)} and lk.by_entity[e.key].libraries == {"Movies", "Films"}
    # played on the duplicate releases the request on the other
    _, prots, _ = evaluate(e, items, {(BOB.id, iid(2)): played(at=OLD)}, requests=[req(1, "movie", BOB.id, 1, tmdb=100)])
    assert prots == []
    # a recent play on either item keeps it
    _, _, v = evaluate(e, items, {(CAROL.id, iid(2)): played()})
    assert not v.qualifies
    # a like on one item protects even with a dislike on the other
    _, prots, v = evaluate(e, items, {(BOB.id, iid(1)): UserData(likes=False), (CAROL.id, iid(2)): UserData(likes=True)})
    assert not v.qualifies and prots[0].kind == "like"


# ── R6: fingerprints and re-checks ──────────────────────────────────────────────────────


def _fp(e, ud):
    lk = linked([e], movie_items(e, [iid(1)]))
    agg = rules.aggregate(e, lk.by_entity[e.key], USERS, ud)
    return agg, rules.fingerprint(e, {e.files[0].path: Stat(1, 42, 2, 1000)}, agg)


def test_fingerprint_detects_plays_position_and_file_changes():
    e = movie()
    _, base = _fp(e, {(BOB.id, iid(1)): played(at=OLD)})
    _, same = _fp(e, {(BOB.id, iid(1)): played(at=OLD)})
    assert rules.fingerprint_changes(base, same) == []
    _, later = _fp(e, {(BOB.id, iid(1)): played(at=NOW - timedelta(hours=1))})
    assert "played after approval" in rules.fingerprint_changes(base, later)[0]
    _, pos = _fp(e, {(BOB.id, iid(1)): played(at=OLD, position=5)})
    assert rules.fingerprint_changes(base, pos) == ["playback state changed after approval"]
    e2 = movie()
    e2.files[0].size = 2000
    _, upgraded = _fp(e2, {(BOB.id, iid(1)): played(at=OLD)})
    assert "files changed" in rules.fingerprint_changes(base, upgraded)[0]


def test_recheck_cancels_on_new_request_protection_age_and_holds_while_playing():
    e = movie()
    agg, fp = _fp(e, {})
    approved = NOW - timedelta(days=15)
    rc = rules.recheck(e, agg, [], [], approved, fp, fp, [], NOW, 6)
    assert rc.ok
    newer = req(9, "movie", CAROL.id, 1, tmdb=100, status=1, created=NOW - timedelta(days=1))
    assert "new request" in rules.recheck(e, agg, [], [newer], approved, fp, fp, [], NOW, 6).cancel[0]
    older = req(9, "movie", CAROL.id, 1, tmdb=100, status=5, created=OLD)
    assert rules.recheck(e, agg, [], [older], approved, fp, fp, [], NOW, 6).ok
    rc = rules.recheck(e, agg, [], [], approved, fp, fp, ["bob"], NOW, 6)
    assert rc.cancel == [] and rc.hold == ["playing right now: bob"]
    e.files[0].date_added = NOW - timedelta(days=3)
    assert "age rule" in rules.recheck(e, agg, [], [], approved, fp, fp, [], NOW, 6).cancel[-1]


def test_prompt_due():
    d = lambda n: NOW - timedelta(days=n)  # noqa: E731
    assert not rules.prompt_due(d(100), None, None, NOW, 6)
    assert rules.prompt_due(d(200), None, None, NOW, 6)
    assert not rules.prompt_due(d(400), None, d(10), NOW, 6)
    assert not rules.prompt_due(None, None, None, NOW, 6)
    # requested 3 days ago, media in the library since years: not yet (seen on the NAS 2026-12-22)
    assert not rules.prompt_due(d(3), d(1500), None, NOW, 6)
    # requested long ago, available only recently: counted from availability
    assert not rules.prompt_due(d(400), d(30), None, NOW, 6)
    assert rules.prompt_due(d(400), d(190), None, NOW, 6)
    assert rules.prompt_due(None, d(190), None, NOW, 6)


def test_seed_guard_and_days_left():
    assert rules.seed_guard(14 * 86400, 0.1, 14, 1.0)
    assert rules.seed_guard(0, 1.0, 14, 1.0)
    assert not rules.seed_guard(13 * 86400, 0.99, 14, 1.0)
    assert rules.days_left(NOW - timedelta(days=13, hours=1), 14, NOW) == 1
    assert rules.days_left(NOW - timedelta(days=20), 14, NOW) == 0
