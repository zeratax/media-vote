"""R2: path-only linking, path maps, ambiguity, unmanaged titles, request linking."""

from helpers import BOB, iid, movie, req, series, series_items
from media_vote.config import map_path, under
from media_vote.link import link, link_request, request_targets
from media_vote.model import JfItem


def test_link_is_by_path_only_never_by_provider_id():
    e = movie(tmdb=100)
    # Right path, no/odd provider ids: linked.
    items = [JfItem(iid(1), "Movie", "Totally Different Name", 1990, "Movies", [e.files[0].path])]
    assert link([e], items).by_entity[e.key].items == {iid(1)}
    # Same title and year but another path: not linked; both sides unmanaged.
    items = [JfItem(iid(2), "Movie", e.title, e.year, "Movies", ["/lib/Movies/Film (2000)/other-copy.mkv"])]
    lk = link([e], items)
    assert e.key not in lk.by_entity and lk.unmanaged_entities == [e.key] and lk.unmanaged_items == [iid(2)]


def test_alternate_versions_link_through_any_media_source():
    e = movie()
    items = [JfItem(iid(1), "Movie", "x", 2000, "Movies", ["/lib/Movies/Film (2000)/film - extended.mkv", e.files[0].path])]
    assert link([e], items).by_entity[e.key].items == {iid(1)}


def test_episodes_link_series_and_season_items():
    e = series()
    items, by_file = series_items(e, iid(500), 1000)
    el = link([e], items).by_entity[e.key]
    assert el.series_items == {iid(500)}
    assert len(el.season_items) == 2
    assert el.items == set(by_file.values())
    assert el.item_files[by_file[e.files[0].id]] == {e.files[0].id}


def test_one_jellyfin_series_over_two_sonarr_series_is_ambiguous():
    a = series(2, folder="/lib/Shows/A")
    b = series(3, folder="/lib/Shows/B", tvdb=300)
    ia, _ = series_items(a, iid(500), 1000)
    ib, _ = series_items(b, iid(500), 2000)  # same Jellyfin series id
    lk = link([a, b], ia + [i for i in ib if i.type != "Series"])
    assert set(lk.ambiguous) == {a.key, b.key}
    assert a.key not in lk.by_entity and b.key not in lk.by_entity


def test_movie_item_on_a_series_file_is_ambiguous():
    e = series()
    items = [JfItem(iid(1), "Movie", "x", 2000, "Movies", [e.files[0].path])]
    assert e.key in link([e], items).ambiguous


def test_path_map_longest_prefix_and_components():
    m = {"/data": "/srv/media", "/data/torrents": "/srv/dl"}
    assert map_path(m, "/data/Movies/A/a.mkv") == "/srv/media/Movies/A/a.mkv"
    assert map_path(m, "/data/torrents/x.mkv") == "/srv/dl/x.mkv"
    assert map_path(m, "/database/x") is None  # prefix by component, not by string
    assert map_path(m, "/other/x") is None
    assert map_path({}, "/data/Shows/A/") == "/data/Shows/A"  # identity, trailing slash dropped
    assert map_path(m, "relative/x") is None
    assert under("/srv/media/Movies/A", "/srv/media/Movies")
    assert not under("/srv/media/Movies2/A", "/srv/media/Movies")
    assert not under("/srv/media/Movies/../torrents/x", "/srv/media/Movies")


def test_request_resolves_only_when_exactly_one_title_agrees():
    a, b = movie(1, tmdb=100), movie(2, tmdb=200, path="/lib/Movies/B/b.mkv")
    ents = {a.key: a, b.key: b}
    assert link_request(req(1, "movie", BOB.id, 1, tmdb=100), ents) == a.key
    assert request_targets(req(1, "movie", BOB.id, 1, tmdb=100), ents) == ({a.key}, False)
    # another Radarr instance (serviceId) or a 4K request: by tmdb only
    r = req(1, "movie", BOB.id, 2, tmdb=100)
    r.service_id = 5
    assert link_request(r, ents) == a.key
    assert link_request(req(1, "movie", BOB.id, 2, tmdb=100, is4k=True), ents) == a.key
    # nothing matches: there is nothing in the library it could protect
    assert request_targets(req(1, "movie", BOB.id, 99, tmdb=999), ents) == (set(), False)


def test_request_that_does_not_resolve_cleanly_means_every_title_it_could_mean():
    """Fail closed (finding 1): never pick one; the request protects all of them."""
    a, b = movie(1, tmdb=100), movie(2, tmdb=200, path="/lib/Movies/B/b.mkv")
    ents = {a.key: a, b.key: b}
    # externalServiceId points at another movie than the tmdb id (re-added, or Seerr is stale)
    r = req(1, "movie", BOB.id, 1, tmdb=200)
    assert request_targets(r, ents) == ({a.key, b.key}, True) and link_request(r, ents) is None
    # the target's ids contradict the request and nothing else matches: still that target, in doubt
    r = req(1, "movie", BOB.id, 1, tmdb=999)
    assert request_targets(r, ents) == ({a.key}, True) and link_request(r, ents) is None
    # the same tmdb id twice in Radarr (two editions, two folders)
    c = movie(3, tmdb=100, path="/lib/Movies/C/c.mkv")
    ents[c.key] = c
    r = req(1, "movie", BOB.id, None, tmdb=100)
    assert request_targets(r, ents) == ({a.key, c.key}, True) and link_request(r, ents) is None
    # a series request whose tvdb and tmdb ids name two different series
    s1, s2 = series(2, tvdb=200), series(3, tvdb=300, folder="/lib/Shows/B")
    r = req(1, "tv", BOB.id, 2, tvdb=200, tmdb=s2.tmdb)
    assert request_targets(r, {s1.key: s1, s2.key: s2}) == ({s1.key, s2.key}, True)


def test_tv_request_links_by_tvdb_or_tmdb():
    s = series(2, tvdb=200)
    ents = {s.key: s}
    assert link_request(req(1, "tv", BOB.id, 2, tvdb=200), ents) == s.key
    assert link_request(req(1, "tv", BOB.id, None, tmdb=201), ents) == s.key
    assert link_request(req(1, "tv", BOB.id, 2, tvdb=999), ents) is None
