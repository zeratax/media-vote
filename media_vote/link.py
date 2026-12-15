"""Linking, pure (no I/O).

Jellyfin <-> Radarr/Sonarr is linked by PATH ONLY, after each service's path map: a Jellyfin
Movie/Episode belongs to an arr entity iff its media source paths are file paths of that entity.
Provider ids (tmdb/tvdb/imdb) are never used for this, because they lie in exactly the cases that
matter (an anime library with AniDB numbering, a re-added title, two copies of one film).
Series and Season items are linked through their episodes. Anything that does not link exactly
once is "unmanaged" (listed, never proposed) or "ambiguous" (never proposed, never deleted).

Seerr requests link to entities by `media.externalServiceId` (= the arr id, only when the
request's service is the configured Radarr/Sonarr and not 4K) verified against tmdb (movies) or
tvdb (series), then by tmdb/tvdb alone. A request that resolves to nothing is reported, and an
unresolvable request can therefore never release anything.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from .model import Entity, JfItem, Request

ITEM_KIND = {"Movie": "movie", "Episode": "series"}


@dataclass
class EntityLink:
    items: set[str] = field(default_factory=set)  # Movie / Episode items
    series_items: set[str] = field(default_factory=set)
    season_items: set[str] = field(default_factory=set)
    file_items: dict[int, set[str]] = field(default_factory=lambda: defaultdict(set))
    item_files: dict[str, set[int]] = field(default_factory=lambda: defaultdict(set))
    libraries: set[str] = field(default_factory=set)

    @property
    def all_items(self) -> set[str]:
        return self.items | self.series_items | self.season_items

    @property
    def title_items(self) -> set[str]:
        """The items a title is shown/voted as: Movie items, or Series items."""
        return self.series_items or self.items


@dataclass
class Linkage:
    by_entity: dict[str, EntityLink] = field(default_factory=dict)
    unmanaged_entities: list[str] = field(default_factory=list)  # arr entities Jellyfin does not show
    unmanaged_items: list[str] = field(default_factory=list)  # Jellyfin Movie/Series items with no arr entity
    ambiguous: dict[str, str] = field(default_factory=dict)  # entity key -> why
    item_entity: dict[str, str] = field(default_factory=dict)  # linked item id -> entity key


def link(entities: list[Entity], items: list[JfItem]) -> Linkage:
    out = Linkage()
    by_key = {e.key: e for e in entities}
    path_index: dict[str, tuple[str, int]] = {}
    for e in entities:
        for f in e.files:
            if not f.path:
                continue
            prev = path_index.get(f.path)
            if prev and prev[0] != e.key:
                out.ambiguous[e.key] = f"file {f.path} also belongs to {prev[0]}"
                out.ambiguous[prev[0]] = f"file {f.path} also belongs to {e.key}"
            path_index[f.path] = (e.key, f.id)

    links: dict[str, EntityLink] = defaultdict(EntityLink)
    item_by_id = {i.id: i for i in items}
    series_keys: dict[str, set[str]] = defaultdict(set)  # Jellyfin series id -> entity keys
    season_keys: dict[str, set[str]] = defaultdict(set)
    series_has_episodes: set[str] = set()

    for it in items:
        if it.type not in ITEM_KIND:
            continue
        if it.type == "Episode" and it.series_id:
            series_has_episodes.add(it.series_id)
        hits = {path_index[p] for p in it.paths if p in path_index}
        keys = {k for k, _ in hits}
        if not keys:
            if it.type == "Movie":
                out.unmanaged_items.append(it.id)
            continue
        if len(keys) > 1:
            for k in keys:
                out.ambiguous[k] = f"Jellyfin item {it.id} ({it.name}) has files of {', '.join(sorted(keys))}"
            continue
        key = next(iter(keys))
        if by_key[key].kind != ITEM_KIND[it.type]:
            out.ambiguous[key] = f"Jellyfin {it.type} {it.id} ({it.name}) has files of a {by_key[key].kind}"
            continue
        el = links[key]
        el.items.add(it.id)
        if it.library:
            el.libraries.add(it.library)
        for _k, fid in hits:
            el.file_items[fid].add(it.id)
            el.item_files[it.id].add(fid)
        out.item_entity[it.id] = key
        if it.type == "Episode":
            if it.series_id:
                series_keys[it.series_id].add(key)
            if it.season_id:
                season_keys[it.season_id].add(key)

    for sid, keys in series_keys.items():
        if len(keys) > 1:
            name = item_by_id[sid].name if sid in item_by_id else sid
            for k in keys:
                out.ambiguous[k] = f"Jellyfin series {sid} ({name}) has episodes of {', '.join(sorted(keys))}"
            continue
        key = next(iter(keys))
        links[key].series_items.add(sid)
        out.item_entity[sid] = key
        if sid in item_by_id and item_by_id[sid].library:
            links[key].libraries.add(item_by_id[sid].library)
    for sid, keys in season_keys.items():
        if len(keys) == 1:
            key = next(iter(keys))
            links[key].season_items.add(sid)
            out.item_entity[sid] = key

    for it in items:
        if it.type == "Series" and it.id not in series_keys:
            out.unmanaged_items.append(it.id)

    for e in entities:
        if e.key in out.ambiguous:
            continue
        el = links.get(e.key)
        if not el or not el.items:
            out.unmanaged_entities.append(e.key)
            continue
        out.by_entity[e.key] = el
    return out


def request_targets(
    req: Request,
    entities: dict[str, Entity],
    radarr_service_id: int = 0,
    sonarr_service_id: int = 0,
) -> tuple[set[str], bool]:
    """Every title a Seerr request could mean, and whether that is in doubt.

    Candidates: the entity at `media.externalServiceId` (only for this Radarr/Sonarr, not 4K)
    plus every entity sharing the request's tmdb id (movies) or tvdb/tmdb id (series). Exactly
    one candidate whose ids agree = resolved. More than one, or an externalServiceId target whose
    ids contradict the request = ambiguous: the request then protects ALL candidates (fail
    closed) until the owner releases it. No candidate = unresolved (nothing to protect)."""
    if req.type == "movie":
        service, want_service, idents = "radarr", radarr_service_id, [("tmdb", req.tmdb)]
    elif req.type == "tv":
        service, want_service = "sonarr", sonarr_service_id
        idents = [("tvdb", req.tvdb), ("tmdb", req.tmdb)]
    else:
        return set(), False
    idents = [(name, v) for name, v in idents if v is not None]
    kind = "movie" if service == "radarr" else "series"
    out: set[str] = set()
    doubt = False
    if not req.is4k and req.service_id == want_service and req.external_id is not None:
        e = entities.get(f"{kind}:{service}:{int(req.external_id)}")
        if e is not None:
            out.add(e.key)
            both = [(name, v) for name, v in idents if getattr(e, name) is not None]
            if not both or any(getattr(e, name) != v for name, v in both):
                doubt = True
    for name, v in idents:
        out |= {e.key for e in entities.values() if e.service == service and getattr(e, name) == v}
    return out, doubt or len(out) > 1


def link_request(req: Request, entities: dict[str, Entity], radarr_service_id: int = 0,
                 sonarr_service_id: int = 0) -> str | None:
    """The one title a request resolves to, or None (unresolved or ambiguous)."""
    keys, ambiguous = request_targets(req, entities, radarr_service_id, sonarr_service_id)
    return next(iter(keys)) if len(keys) == 1 and not ambiguous else None
