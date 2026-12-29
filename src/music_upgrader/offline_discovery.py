"""Deterministic discovery over detached evidence. No provider or workflow imports."""
import re
from collections import Counter

from .policy import LOSSLESS, LOSSY
from .track_matching import (ROMAN, TAG, album_key, aligned_rows, credit_score,
                             mbid, release_group, similarity, track_key, version_key, words)

SCREEN = 1.4
_VARIANT = re.compile(r'\b(?:live|remix(?:ed)?|acoustic|demo|instrumental|karaoke|'
                      r'outtake|mix|edit|alternate take|alternative take|re recorded)\b')
_SUFFIX = re.compile(r'\s*(?:\(([^()]+)\)|\[([^\[\]]+)\]|[-–] +(.+))$')


def eligibility(library):
    """Only stop searching at the ceiling with proven per-track coverage."""
    if library.get('available') is False:
        return 'unavailable'
    files = library.get('files') or []
    tracks = library.get('tracks') or []
    if (not files or library.get('sync_error') or library.get('complete') is False
            or library.get('file_count', len(files)) != len(files)
            or library.get('track_count', len(tracks)) != len(files)
            or len(tracks) != len(files)):
        return 'unknown'
    ids = {f.get('id') for f in files}
    if (len(ids) != len(files) or not all(ids)
            or ids != {t.get('file_id') for t in tracks if t.get('has_file') is not False}):
        return 'unknown'
    ceiling = True
    for f in files:
        codec = (f.get('codec') or '').lower()
        bits = f.get('bits')
        if codec == 'flac' and bits == 24:
            continue
        if codec not in LOSSY and (codec not in LOSSLESS or type(bits) is not int or bits <= 0
                                  or type(f.get('sample_rate_hz')) is not int or f['sample_rate_hz'] <= 0):
            return 'unknown'
        ceiling = False
    return 'ceiling' if ceiling else 'eligible'


def _title(album):
    title = words(TAG.sub('', album.get('title') or ''))
    artist = words(album.get('artist'))
    if artist and title.startswith(artist + ' '):
        title = title[len(artist) + 1:]
    return ROMAN.get(title, title)


def _title_score(left, right):
    a, b = _title(left), _title(right)
    if (a.isdecimal() or b.isdecimal()) and a != b:
        return 0
    return max(similarity(album_key(left.get('title')), album_key(right.get('title'))),
               similarity(album_key(a), album_key(b)))


def _references(left, right):
    groups = release_group(left), release_group(right)
    releases = [mbid(a.get('musicbrainz_release_id') or
                     (a.get('tracked_release') or {}).get('foreignReleaseId')) for a in (left, right)]
    if all(groups) and groups[0] != groups[1]:
        return 'conflict'
    if any(all(pair) and pair[0] == pair[1] for pair in (groups, releases)):
        return 'shared'
    return 'unknown'


def candidate_score(library, candidate):
    """Rank for inspection only. Preserve the number in artist-prefixed titles."""
    if _references(library, candidate) == 'shared':
        return 2.0
    artist = credit_score(library.get('artist'), candidate.get('artist'))
    title = _title_score(library, candidate)
    return artist + title if artist >= .7 or title == 1 else 0


def _song(track):
    title = TAG.sub('', track.get('title') or '')
    labels = {version_key(track.get('version'))} - {''}
    while match := _SUFFIX.search(title):
        label = words(next(g for g in match.groups() if g))
        if not _VARIANT.search(label):
            break
        labels.add(label)
        title = title[:match.start()]
    return track_key(title), labels


def _rows(left, right):
    # Keep v1's unique anchors and conservative fuzzy matching. Pair leftover
    # versions only for a unique song on both sides, never by position alone.
    songs = {id(t): _song(t) for t in left + right}
    counts = [Counter(songs[id(t)][0] for t in side) for side in (left, right)]
    pairs = list(aligned_rows({'tracks': left}, {'tracks': right}))
    unused = {songs[id(a)][0]: a for a, b in pairs if a and not b}
    used = set()
    for a, b in pairs:
        if b and not a:
            key = songs[id(b)][0]
            if key and counts[0][key] == counts[1][key] == 1 and key in unused:
                a = unused[key]
                used.add(id(a))
        elif not b and id(a) in used:
            continue
        variant = False
        if a and b:
            variant = songs[id(a)][1] != songs[id(b)][1]
            if a.get('explicit') is not None and b.get('explicit') is not None:
                variant |= a['explicit'] != b['explicit']
            if a.get('isrc') and b.get('isrc'):
                variant |= a['isrc'] != b['isrc']
        yield dict(library=a, tidal=b, variant=variant)


def _quality(library, tidal):
    status = eligibility(library)
    if status == 'ceiling':
        return 'none'
    if (status != 'eligible' or tidal.get('available') is False
            or any(t.get('available') is False for t in tidal.get('tracks') or [])):
        return 'unknown'
    label = tidal.get('catalog_quality')
    if label in ('LOW', 'HIGH'):
        return 'none'
    if label not in ('LOSSLESS', 'HI_RES_LOSSLESS'):
        return 'unknown'
    # Catalog-level labels cannot rule out a downgrade for mixed baselines.
    levels = {('lossy' if f['codec'].lower() in LOSSY else (f['bits'], f['sample_rate_hz']))
              for f in library['files']}
    if levels == {'lossy'}:
        return 'potential'
    if all(level != 'lossy' and level[0] <= 16 and level[1] <= 48000 for level in levels):
        return 'potential' if label == 'HI_RES_LOSSLESS' else 'none'
    return 'unknown'


def _usable(album, tracks):
    if not tracks or album.get('complete') is False or album.get('track_count', len(tracks)) != len(tracks):
        return False
    positions = {(t.get('disc'), t.get('number')) for t in tracks}
    return (len(positions) == len(tracks)
            and all(disc and number for disc, number in positions)
            and all(words(t.get('title')) for t in tracks))


def compare(library, tidal):
    """Compare even ceiling albums when explicitly replaying a saved pair."""
    left, right = library.get('tracks') or [], tidal.get('tracks') or []
    rows = list(_rows(left, right))
    matched = sum(bool(row['library'] and row['tidal']) for row in rows)
    variants = sum(row['variant'] for row in rows)
    complete = _usable(library, left) and _usable(tidal, right)
    album_variant = _song(library)[1] != _song(tidal)[1]
    references = _references(library, tidal)
    artist = credit_score(library.get('artist'), tidal.get('artist'))
    title = _title_score(library, tidal)
    # A single or an EP can be wholly contained in an unrelated collection.
    fraction = matched / len(left) if left else 0
    covered = fraction >= (.75 if title >= .9 else .8)
    collection = title < .8 and (len(left) <= 3 or len(right) > 1.5 * len(left))
    # Strong track and title evidence may identify a collaboration or a stylized
    # credit. Keep that credit difference visible for review before recommending.
    credit_review = artist < .85
    plausible_credit = not credit_review or (artist >= .7 and title == 1 and matched >= 4 and fraction >= .9)
    if references == 'conflict':
        identity = 'conflict'
    elif not complete:
        identity = 'uncertain'
    elif plausible_credit and covered and (not collection or references == 'shared'):
        identity = 'matched'
    elif matched or references == 'shared' or (title >= .9 and artist >= .85):
        identity = 'uncertain'
    else:
        identity = 'not_found'
    compatibility = ('unknown' if not complete else 'incomplete' if matched < len(left)
                     else 'review' if variants or album_variant else 'complete')
    quality = _quality(library, tidal)
    decision = 'review'
    if identity == 'not_found':
        decision = 'not_found'
    elif identity == 'matched':
        if quality == 'none':
            decision = 'no_upgrade'
        elif quality == 'potential' and compatibility == 'complete' and not credit_review and title >= .7:
            decision = 'recommend'
    return dict(tidal_id=tidal.get('id'), score=candidate_score(library, tidal),
                identity=identity, matched=matched, missing=len(left) - matched,
                extra=len(right) - matched, rows=rows, variants=variants, album_variant=album_variant,
                compatibility=compatibility, quality=quality, decision=decision, credit_review=credit_review)


def discover(library, candidates, *, search_complete=None):
    """Return one album decision. A skipped album never consumes the candidate iterable."""
    gate = eligibility(library)
    if gate != 'eligible':
        return dict(status=gate, search_complete=search_complete, evidence_complete=False,
                    selected_id=None, results=[])
    results = []
    complete = True
    for candidate in candidates:
        if not all(candidate.get(k) for k in ('id', 'title', 'artist')):
            complete = False
            continue
        if candidate_score(library, candidate) < SCREEN:
            continue
        result = compare(library, candidate)
        complete &= result['compatibility'] != 'unknown'
        results.append(result)
    order = ('recommend', 'review', 'no_upgrade', 'not_found')
    # A speculative review must not hide a known match with no quality gain.
    results.sort(key=lambda r: (r['identity'] != 'matched', order.index(r['decision']),
                                -r['matched'], -r['score'], r['tidal_id']))
    status = results[0]['decision'] if results else 'not_found'
    if search_complete is not True or not complete:
        status = 'incomplete'
    return dict(status=status, search_complete=search_complete, evidence_complete=complete,
                selected_id=results[0]['tidal_id'] if status == 'recommend' else None, results=results)
