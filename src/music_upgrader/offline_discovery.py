"""Deterministic discovery over detached evidence. No provider or workflow imports."""
import math
import re
from collections import Counter

from .offline_quality import catalog_tier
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
    artist = words(left.get('artist'))
    if artist and artist == words(right.get('artist')) and {a, b} == {artist, 'self titled'}:
        return 1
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


def _contributor(library, candidate):
    artist = words(library.get('artist'))
    credits = re.split(r'\s+&\s+', candidate.get('artist') or '')
    return bool(artist and len(credits) == 2 and all(map(words, credits))
                and artist in map(words, credits))


def candidate_score(library, candidate):
    """Rank for inspection only. Preserve the number in artist-prefixed titles."""
    if _references(library, candidate) == 'shared':
        return 2.0
    artist = credit_score(library.get('artist'), candidate.get('artist'))
    title = _title_score(library, candidate)
    if title == 1 and _contributor(library, candidate):
        artist = max(.7, artist)
    return artist + title if artist >= .7 or title == 1 else 0


def _song(track):
    title = TAG.sub('', track.get('title') or '')
    labels = {version_key(track.get('version'))} - {''}
    while match := _SUFFIX.search(title):
        label = words(next(g for g in match.groups() if g))
        if label == 'previously unreleased song' or (
                match[1] and match[1].strip().casefold() == 'bonus track' and title[:match.start()].strip()):
            title = title[:match.start()]
            continue
        if label in ('previously unreleased demo version', 'demo version'):
            label = 'demo'
        if not _VARIANT.search(label):
            break
        labels.add(label)
        title = title[:match.start()]
    return track_key(title), labels


def _disc_pairs(left, right, pairs):
    """Resolve repeated titles only where the whole multi-disc layout agrees."""
    if len(left) != len(right) or not any(a is None for a, _ in pairs):
        return {}

    def layout(side):
        return {(t.get('disc'), t.get('number')): track_key(t.get('title')) for t in side}

    titles = layout(left)
    if len(titles) != len(left) or titles != layout(right):
        return {}
    discs = {disc for disc, _ in titles}
    counts = Counter(titles.values())
    anchors = {disc for (disc, _), key in titles.items() if key and counts[key] == 1}
    if len(discs) < 2 or anchors != discs:
        return {}
    by_disc = Counter((disc, key) for (disc, _), key in titles.items())
    missing = {(a.get('disc'), a.get('number')): a for a, b in pairs if a and not b}
    result = {}
    for a, b in pairs:
        if a and b and (a.get('disc'), a.get('number')) != (b.get('disc'), b.get('number')):
            return {}
        if b and not a:
            pos = b.get('disc'), b.get('number')
            key = titles[pos]
            if pos in missing and key and by_disc[pos[0], key] == 1:
                original = missing[pos]
                if original.get('isrc') and b.get('isrc') and original['isrc'] != b['isrc']:
                    return {}
                result[id(b)] = original
    return result


def _anchored_pairs(left, right, pairs):
    """Resolve narrow spelling and reprise ambiguities, never by position alone."""
    def position(t):
        return t.get('disc'), t.get('number')

    anchors = [(a, b) for a, b in pairs if a and b]
    if (len(left) != len(right) or len(anchors) == len(left)
            or len(anchors) < max(4, len(left) * 2 / 3)
            or any(position(a) != position(b) or track_key(a.get('title')) != track_key(b.get('title'))
                   for a, b in anchors)):
        return {}
    layouts = [{position(t): t for t in side} for side in (left, right)]
    if len(layouts[0]) != len(left) or layouts[0].keys() != layouts[1].keys():
        return {}

    def signature(t):
        name = TAG.sub('', t.get('title') or '')
        base = re.sub(r'\s*[\[(]reprise[\])]\s*$', '', name, flags=re.I)
        key = track_key(base)
        return re.sub('ie$', 'y', key), key, base != name

    def supported(a, b):
        x, y = a.get('duration_ms'), b.get('duration_ms')
        return (all(type(n) in (int, float) and n > 0 and math.isfinite(n) for n in (x, y))
                and abs(x - y) <= 3000 and not _song(a)[1] and not _song(b)[1]
                and not (a.get('isrc') and b.get('isrc') and a['isrc'] != b['isrc']))

    groups = {}
    for side, layout in enumerate(layouts):
        for pos, track in layout.items():
            key, spelling, reprise = signature(track)
            groups.setdefault(key, ({}, {}))[side][pos] = (spelling, reprise)
    missing = {position(a) for a, b in pairs if a and not b}
    missing &= {position(b) for a, b in pairs if b and not a}
    result = {}
    for key, (originals, editions) in groups.items():
        if not key or originals.keys() != editions.keys() or not missing.issuperset(originals):
            continue
        if not all(supported(layouts[0][p], layouts[1][p]) for p in originals):
            continue
        if len(originals) == 1:
            p = next(iter(originals))
            if len(key) < 6 or originals[p][0] == editions[p][0] or originals[p][1] or editions[p][1]:
                continue
        elif len(originals) == 2:
            # Only one side labels a reprise. Both durations must distinguish it.
            labels = [*originals.values(), *editions.values()]
            if len({name for name, _ in labels}) != 1 or sum(flag for _, flag in labels) != 1:
                continue
            p, q = originals
            if any(abs(side[p]['duration_ms'] - side[q]['duration_ms']) < 10000 for side in layouts):
                continue
        else:
            continue
        for p in originals:
            result[id(layouts[1][p])] = layouts[0][p]
    return result


def _rows(left, right):
    # Keep v1's unique anchors and conservative fuzzy matching. Pair leftover
    # versions only for a unique song on both sides, never by position alone.
    songs = {id(t): _song(t) for t in left + right}
    counts = [Counter(songs[id(t)][0] for t in side) for side in (left, right)]
    pairs = list(aligned_rows({'tracks': left}, {'tracks': right}))
    inferred_pairs = _disc_pairs(left, right, pairs)
    inferred_pairs.update(_anchored_pairs(left, right, pairs))
    # A demo can occur alongside the studio track with the same base title.
    demos = [{id(t): songs[id(t)][0] for t in side if songs[id(t)][1] == {'demo'}}
             for side in (left, right)]
    demo_counts = [Counter(side.values()) for side in demos]
    missing_demos = {demos[0][id(a)]: a for a, b in pairs if a and not b and id(a) in demos[0]}
    unused = {songs[id(a)][0]: a for a, b in pairs if a and not b}
    # A bonus disc can repeat a studio title as a demo or live version.
    # Require a single original, a single studio take and corroborating time.
    studio = Counter(songs[id(t)][0] for t in right if not songs[id(t)][1])
    alternates = Counter(songs[id(t)][0] for t in right
                         if any(_VARIANT.search(label) for label in songs[id(t)][1]))
    used = set()
    for a, b in pairs:
        inferred = False
        if b and not a:
            key = songs[id(b)][0]
            if id(b) in inferred_pairs:
                a = inferred_pairs[id(b)]
                inferred = True
            elif (key and id(b) in demos[1] and demo_counts[0][key] == demo_counts[1][key] == 1
                  and key in missing_demos):
                a = missing_demos[key]
            elif key and counts[0][key] == counts[1][key] == 1 and key in unused:
                a = unused[key]
            elif (len(right) > len(left) and key and key in unused and counts[0][key] == studio[key] == 1
                  and not songs[id(b)][1] and not songs[id(unused[key])][1]
                  and alternates[key] == counts[1][key] - 1):
                x, y = unused[key].get('duration_ms'), b.get('duration_ms')
                if all(type(n) in (int, float) and n > 0 for n in (x, y)) and abs(x - y) <= 3000:
                    a = unused[key]
            if a and id(a) in used:
                a = None
            if a:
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
        yield dict(library=a, tidal=b, variant=variant, inferred=inferred)


def _quality(library, tidal, label):
    status = eligibility(library)
    if status == 'ceiling':
        return 'none'
    if (status != 'eligible' or tidal.get('available') is False
            or any(t.get('available') is False for t in tidal.get('tracks') or [])):
        return 'unknown'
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
    contributor = _contributor(library, tidal)
    strong_credit = (artist >= .7 and fraction >= .9) or (contributor and fraction == 1)
    plausible_credit = not credit_review or (title == 1 and matched >= 4 and strong_credit)
    if references == 'conflict':
        identity = 'conflict'
    elif not complete:
        identity = 'uncertain'
    elif plausible_credit and covered and (not collection or references == 'shared'):
        identity = 'matched'
    elif (references != 'shared' and matched == 1 and len(left) >= 4
          and ((artist < .7 and not contributor) or (len(right) == 1 and title < .7))):
        identity = 'not_found'
    elif matched or references == 'shared' or (title >= .9 and artist >= .85):
        identity = 'uncertain'
    else:
        identity = 'not_found'
    compatibility = ('unknown' if not complete else 'incomplete' if matched < len(left)
                     else 'review' if variants or album_variant or any(r['inferred'] for r in rows)
                     else 'complete')
    tier = catalog_tier(tidal)
    quality = _quality(library, tidal, tier)
    unverified = tier == 'LOSSLESS' and 'quality_tags' not in tidal and quality == 'none'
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
                compatibility=compatibility, quality=quality, decision=decision, credit_review=credit_review,
                catalog_tier=tier, hires_unverified=unverified)


def _non_upgrade_summary(library, candidate, result):
    """Only intact catalog summaries can rule out an actionable alternative."""
    total = candidate.get('track_count')
    return (not candidate.get('tracks') and candidate.get('complete') is None
            and not candidate.get('sync_error') and words(candidate['artist']) and words(candidate['title'])
            and type(total) is int and total > 0 and candidate.get('available') is True
            and result['catalog_tier'] is not None
            and _references(library, candidate) != 'conflict'
            and (total < len(library['tracks']) or result['quality'] == 'none'))


def discover(library, candidates, *, search_complete=None):
    """Return one album decision. A skipped album never consumes the candidate iterable."""
    gate = eligibility(library)
    if gate != 'eligible':
        return dict(status=gate, search_complete=search_complete, evidence_complete=False,
                    selected_id=None, results=[])
    results = []
    complete = True
    irrelevant_gap = False
    summary_gap = False
    for candidate in candidates:
        if not all(candidate.get(k) for k in ('id', 'title', 'artist')):
            # A title can add at most one point. Preserve evidence of the gap
            # even when this artist cannot possibly reach the screen.
            if (candidate.get('id') and candidate.get('artist') and not candidate.get('title')
                    and _references(library, candidate) != 'shared'
                    and not _contributor(library, candidate)
                    and 1 + credit_score(library.get('artist'), candidate['artist']) < SCREEN):
                irrelevant_gap = True
                continue
            complete = False
            continue
        if candidate_score(library, candidate) < SCREEN:
            continue
        result = compare(library, candidate)
        if result['compatibility'] == 'unknown':
            if _non_upgrade_summary(library, candidate, result):
                summary_gap = True
            else:
                complete = False
        results.append(result)
    order = ('recommend', 'review', 'no_upgrade', 'not_found')
    # A speculative review must not hide a known match with no quality gain.
    results.sort(key=lambda r: (r['identity'] != 'matched', order.index(r['decision']),
                                -r['matched'], -r['score'], r['tidal_id']))
    status = results[0]['decision'] if results else 'not_found'
    gap = irrelevant_gap or summary_gap
    if (search_complete is not True or not complete or (gap and status != 'no_upgrade')
            or (summary_gap and results[0]['missing'])):
        status = 'incomplete'
    return dict(status=status, search_complete=search_complete, evidence_complete=complete and not gap,
                selected_id=results[0]['tidal_id'] if status == 'recommend' else None, results=results)
