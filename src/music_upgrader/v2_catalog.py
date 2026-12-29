"""V2 read-only Tidarr projection. Only projected music data reaches the cache."""
from .adapters import positive_id
from .metadata import contiguous, rows, tidal_summary, track, unique_tracks
from .offline_archive import with_detail
from .offline_discovery import SCREEN, candidate_score
from .offline_store import _album


def _album_record(raw, country):
    if raw.get('countryCode', country) != country:
        raise ValueError('Unexpected catalog territory')
    return _album(tidal_summary(raw, country, include_quality_tags=True))


def _page(page, offset, size):
    total = page.get('totalNumberOfItems')
    items = rows(page['items'])
    if (type(total) is not int or total < offset or page.get('offset', offset) != offset
            or len(items) != min(size, total - offset)):
        raise ValueError('Inconsistent catalog page')
    return total, items


def _search_page(raw, country, offset):
    total, items = _page(raw['albums'], offset, 20)
    projected = []
    for item in items:
        try:
            projected.append(_album_record(item, country))
        except (ValueError, AttributeError, TypeError):
            # Keep the gap visible without retaining malformed provider fields.
            projected.append(dict(id=positive_id(item.get('id')), country=country))
    return total, projected


def _track_page(raw, aid, offset, total):
    declared, items = _page(raw, offset, 100)
    if (declared != total or raw.get('offset') != offset or raw.get('limit', 100) != 100
            or any((item.get('album') or {}).get('id') != aid for item in items)):
        raise ValueError('Inconsistent track page')
    tracks = [track(item, 'tidal', include_quality_tags=True) for item in items]
    return _album(dict(tracks=tracks))['tracks']


def _edition(client, read, hit):
    aid = hit['id']
    raw = read(('album', aid), lambda: client.album(aid),
               lambda value: _album_record(value, client.region))
    total = raw.get('track_count')
    if (raw['id'] != aid or not raw['artist'] or not raw['title']
            or any(hit.get(k) not in (None, '', raw[k]) for k in ('artist', 'title', 'track_count'))
            or type(total) is not int or not 1 <= total <= 2000):
        raise ValueError('Inconsistent catalog edition')
    tracks = []
    for offset in range(0, total, 100):
        tracks.extend(read(('tracks', aid, offset, total), lambda: client.tracks(aid, offset),
                           lambda value: _track_page(value, aid, offset, total)))
    tracks = unique_tracks(tracks)
    if not contiguous(tracks, raw['disc_count']):
        raise ValueError('Incomplete track evidence')
    return with_detail(hit, dict(raw, tracks=tracks, complete=True, evidence_source='direct'))


def collect(library, client, read):
    """Fetch a bounded search. Never turn drift, truncation or missing evidence into absence."""
    query = (library['artist'] + ' ' + library['title']).strip()
    candidates = {}
    total = None
    complete = True
    for page in range(50):
        offset = page * 20
        count, hits = read(('search', query, offset), lambda: client.search(query, offset),
                           lambda value: _search_page(value, client.region, offset))
        if total is None:
            total = count
        if total != count:
            complete = False
            break
        for rank, hit in enumerate(hits, offset + 1):
            if hit['id'] in candidates:
                complete = False
                continue
            candidates[hit['id']] = dict(hit, search_rank=rank, evidence_source='summary')
        if offset + len(hits) == total:
            break
    complete = complete and len(candidates) == total
    # Limit pathological broad queries even if the service budget is large.
    details = 0
    for aid, hit in candidates.items():
        if not hit.get('title') or not hit.get('artist') or candidate_score(library, hit) < SCREEN:
            continue
        if details >= 20:
            complete = False
            break
        details += 1
        try:
            candidates[aid] = _edition(client, read, hit)
        except (KeyError, TypeError, AttributeError, ValueError):
            complete = False
    return list(candidates.values()), dict(search_complete=complete, search_total=total, search_pages=page + 1)
