"""Track-led release identity and one-to-one alignment, independent of audio quality."""
from collections import defaultdict
from difflib import SequenceMatcher
import re
import unicodedata
from uuid import UUID


def mbid(value):
    try:
        identifier = UUID(str(value))
        return str(identifier) if identifier.int else None
    except ValueError:
        return None


def words(value):
    value = unicodedata.normalize('NFKD', (value or '').casefold())
    value = ''.join(c for c in value if not unicodedata.combining(c))
    return ' '.join(re.findall(r'[^\W_]+', value.replace('æ', 'ae').replace('&', ' and ')))


MASTER = r'(?:\d{4}\s*[-–]?\s*)?(?:digitally\s+)?remaster(?:ed)?(?:\s+(?:in\s+)?\d{4})?(?:\s+version)?'
TAG = re.compile(r'\s*(?:[\[(]\s*' + MASTER + r'\s*[\])]|\s[-–]\s*' + MASTER + r')\s*$', re.I)
VARIANT = re.compile(r'\b(live|remix(?:ed)?|acoustic|demo|instrumental|karaoke|outtake|radio edit|alternate mix)\b')
ROMAN = dict(zip('i ii iii iv v vi vii viii ix x'.split(), map(str, range(1, 11))))


def version_key(value):
    value = (value or '').strip()
    if re.fullmatch(MASTER, value, re.I) or words(value) in ('album version', 'deluxe edition', 'expanded edition', 'bonus track'):
        return ''
    return words(TAG.sub('', value))


def track_key(title):
    title = TAG.sub('', title or '')
    # Keep the full title for variant checks, only omit provenance for identity.
    title = re.sub(r'\s*[\[(](?:remixed\s*(?:/|&|and)\s*remastered(?:\s+\d{4})?|[^()\[\]]*b[- ]side)[\])]\s*$',
                   '', title, flags=re.I)
    title = re.sub(r'\s*[\[(](?:feat\.?|ft\.?|featuring)\s+[^)\]]+[\])]\s*$', '', title, flags=re.I)
    tokens = words(title).split()
    if len(tokens) > 1 and (tokens[-1] in ROMAN or tokens[-1].isdecimal()):
        tokens = [ROMAN.get(t, t) for t in tokens if t not in ('pt', 'part')]
    return ''.join(tokens)


def credit_score(left, right):
    a = words(left).replace(' ', '')
    return max((similarity(a, words(b).replace(' ', '')) for b in [right, *(right or '').split(',')]), default=0)


def similarity(a, b):
    if not a or not b:
        return 0
    if a == b:
        return 1
    if max(len(a), len(b)) > 300:
        return 0
    return SequenceMatcher(None, a, b, autojunk=False).ratio()


def album_key(title):
    value = words(re.sub(r'[\[(][^()\[\]]*(?:remaster|deluxe|expanded|anniversary|bonus track)[^()\[\]]*[\])]', '', title or '', flags=re.I))
    return re.sub(r' (?:ep|single|deluxe edition|expanded edition)$', '', value).replace(' ', '')


def release_group(album):
    return mbid(album.get('musicbrainz_release_group_id'))


def candidate_score(library, item):
    group = release_group(library)
    if group and group == release_group(item):
        return 3
    artist = credit_score(library.get('artist'), item.get('artist'))
    album = similarity(album_key(library.get('title')), album_key(item.get('title')))
    return artist + album if artist >= .7 or album == 1 else 0


def variants(track):
    return set(VARIANT.findall(words((track.get('title') or '') + ' ' + (track.get('version') or ''))))


def aligned_rows(library, tidal):
    """Use exact unique anchors before fuzzy comparisons. Never reuse a track."""
    left, right = library['tracks'], tidal['tracks']
    keys = [[track_key(t.get('title')) for t in side] for side in (left, right)]
    index = [defaultdict(list), defaultdict(list)]
    for side, titles in enumerate(keys):
        for i, key in enumerate(titles):
            if key:
                index[side][key].append(i)
    pairs = {}
    for key, originals in index[0].items():
        candidates = index[1].get(key, [])
        if len(originals) == len(candidates) == 1:
            pairs[originals[0]] = candidates[0]
        elif candidates:
            # Repeated titles require a distinct recording reference.
            for i in originals:
                isrc = left[i].get('isrc')
                hits = [j for j in candidates if isrc and isrc == right[j].get('isrc')]
                if len(hits) == 1 and sum(left[k].get('isrc') == isrc for k in originals) == 1:
                    pairs[i] = hits[0]
    remaining = set(range(len(right))) - set(pairs.values())
    unmatched = set(range(len(left))) - set(pairs)
    # Bound work on compilations. Ambiguous fuzzy pairs remain unassigned.
    if len(unmatched) * len(remaining) <= 4096:
        choices, reverse = defaultdict(list), defaultdict(list)
        for i in unmatched:
            a = keys[0][i]
            if not a or index[1].get(a):
                continue
            for j in remaining:
                b = keys[1][j]
                if not b or index[0].get(b) or variants(left[i]) != variants(right[j]):
                    continue
                score = similarity(a, b)
                if score < .85 or re.findall(r'\d+', a) != re.findall(r'\d+', b):
                    continue
                x, y = left[i].get('duration_ms'), right[j].get('duration_ms')
                close = x and y and abs(x-y) <= 3000
                if score >= .94 or close or (pairs and len(left) >= 4):
                    choices[i].append(j)
                    reverse[j].append(i)
        for i, hits in choices.items():
            if len(hits) == 1 and len(reverse[hits[0]]) == 1:
                pairs[i] = hits[0]
    inverse = {j: i for i, j in pairs.items()}
    for j, track in enumerate(right):
        yield (left[inverse[j]] if j in inverse else None, track)
    for i, track in enumerate(left):
        if i not in pairs:
            yield track, None


def alignment(library, tidal):
    pairs = list(aligned_rows(library, tidal))
    matched = sum(bool(l and r) for l, r in pairs)
    count = len(library['tracks'])
    missing = count - matched
    extra = len(tidal['tracks']) - matched
    lg, tg = release_group(library), release_group(tidal)
    same_group = bool(lg and lg == tg)
    conflict = bool(lg and tg and lg != tg)
    artist = credit_score(library.get('artist'), tidal.get('artist'))
    sufficient = bool(count and matched and matched / count >= .8)
    identity = 'matched' if same_group or (sufficient and artist >= .7) else 'uncertain' if matched else 'not_found'
    if not same_group and count <= 3 and extra and candidate_score(library, tidal) < 1.85:
        identity = 'uncertain'
    if conflict:
        identity = 'conflict'
    alternate = bool(extra or any(l and r and (l['disc'], l['number']) != (r['disc'], r['number']) for l, r in pairs))
    remaster = any('remaster' in words(tidal.get(key)) for key in ('title', 'version'))
    evidence = dict(identity=identity, matched=matched, missing=missing, extra=extra, alternate=alternate,
                    remaster=remaster, different_release=alternate or remaster,
                    same_release_group=same_group)
    return evidence, pairs
