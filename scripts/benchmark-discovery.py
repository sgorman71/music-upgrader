"""Replay a private sanitized archive locally without any service clients."""
import argparse
from collections import Counter
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import sys
from zipfile import ZipFile

from music_upgrader import offline_discovery as v2
from music_upgrader import track_matching as v1


def no_network(event, _args):
    if event.startswith('socket.'):
        raise RuntimeError('Offline replay forbids network access')


def read_inputs(archive):
    manifest = json.loads(archive.read('manifest.json'))
    if hashlib.sha256(Path(v1.__file__).read_bytes()).hexdigest() != manifest['source_checksum']:
        raise ValueError('Wrong v1 matcher revision')

    def read(name):
        data = archive.read(name + '.jsonl')
        if name != 'prior-calibration':
            entry = manifest['files'][name + '.jsonl']
            if hashlib.sha256(data).hexdigest() != entry['sha256']:
                raise ValueError(f'Checksum mismatch for {name}')
        return [json.loads(line) for line in data.splitlines() if line.strip()]

    return (read('library'), read('discovery'), read('pairs'), read('prior-calibration'))


def references(row):
    return row['candidates'] + row['quality_evidence']


def assemble(discovery, direct, prior):
    # Keep v1 benchmark precedence, including cross-date ID joins.
    catalog = {x['tidal']['id']: x['tidal'] for x in prior + direct}
    pairs = {}
    for group, records in [('direct', direct), ('calibration', prior)]:
        for record in records:
            left, right = record['library'], record['tidal']
            pairs.setdefault((left['id'], right['id']), (group, left, right))
    for row in discovery:
        left = row.get('library') or {}
        if not left.get('tracks'):
            continue
        for ref in references(row):
            tid = ref['id']
            if tid in catalog:
                pairs.setdefault((row['album_id'], tid), ('joined', left, catalog[tid]))
    return pairs, catalog


def measure_pairs(pairs, prior):
    calibrated = {(x['library']['id'], x['tidal']['id']) for x in prior}
    for (aid, tid), (group, left, right) in sorted(pairs.items()):
        old, _ = v1.alignment(left, right)
        new = v2.compare(left, right)
        if new['matched'] + new['missing'] != len(left['tracks']) or new['matched'] + new['extra'] != len(right['tracks']):
            raise ValueError('Inconsistent alignment counts')
        yield dict(library_id=aid, tidal_id=tid, artist=left['artist'], album=left['title'],
                   catalog_artist=right['artist'], catalog_quality=right.get('catalog_quality'),
                   edition=right['title'], source=group, prior_pair=(aid, tid) in calibrated,
                   v1_screen=v1.candidate_score(left, right) >= 1.4,
                   v2_screen=v2.candidate_score(left, right) >= v2.SCREEN,
                   v1_identity=old['identity'], v2_identity=new['identity'],
                   originals=len(left['tracks']), v1_aligned=old['matched'], v2_aligned=new['matched'],
                   extras=new['extra'], variants=new['variants'], compatibility=new['compatibility'],
                   credit_review=new['credit_review'],
                   quality=new['quality'], forced_decision=new['decision'])


def baseline(current, saved, fallback):
    merged = {**(saved or {}), **current}
    if not merged.get('tracks') and fallback:
        # Reuse historical track links only when every latest file ID still agrees.
        candidate = {**fallback, **current}
        if v2.eligibility(candidate) in ('eligible', 'ceiling'):
            return candidate
    return merged


def measure_searches(inventory, discovery, catalog, direct=()):
    latest = {x['id']: x for x in inventory}
    fallback = {p['library']['id']: p['library'] for p in direct}
    for row in discovery:
        aid = row['album_id']
        lib = baseline(latest[aid], row.get('library'), fallback.get(aid))
        # A completed provider search may have left only a handful of saved summaries.
        candidates = {}
        for ref in references(row):
            tid = ref['id']
            candidates[tid] = {**catalog.get(tid, {}), **candidates.get(tid, {}), **ref}
        total = row.get('search_total')
        complete = (row.get('search_complete') is True and total == len(candidates)
                    and len({c['id'] for c in row['candidates']}) == total)
        decision = v2.discover(lib, list(candidates.values()), search_complete=complete)
        eligibility = v2.eligibility(lib)
        if eligibility != 'eligible' and (decision['results'] or decision.get('selected_id')):
            raise ValueError('Screened album reached comparison')
        if not complete and decision['status'] in ('not_found', 'recommend'):
            raise ValueError('Incomplete evidence led to a definitive decision')
        comparisons = decision['results']
        yield dict(library_id=aid, artist=lib['artist'], album=lib['title'], eligibility=eligibility,
                   saved_candidates=len(candidates), expected=total, complete_list=complete,
                   archived_track_lists=sum(bool(c.get('tracks')) for c in candidates.values()),
                   plausible=len(comparisons),
                   matched=sum(r['identity'] == 'matched' for r in comparisons),
                   missing_track_evidence=sum(r['compatibility'] == 'unknown' for r in comparisons),
                   decision=decision['status'], selected_id=decision.get('selected_id'))


def write_csv(path, records):
    with path.open('w', newline='', encoding='utf-8-sig') as f:
        w = csv.DictWriter(f, fieldnames=list(records[0]))
        w.writeheader()
        for row in records:
            w.writerow({k: "'" + s if isinstance(s, str) and s.lstrip().startswith(('=', '+', '-', '@'))
                        else s for k, s in row.items()})


def replay(source, output):
    with ZipFile(source) as z:
        inventory, discovery, direct, prior = read_inputs(z)
        pairs, catalog = assemble(discovery, direct, prior)
        measured = list(measure_pairs(pairs, prior))
        old = list(csv.DictReader(io.StringIO(z.read('album-pair-scorecard.csv').decode('utf-8-sig'))))
        expected = {(int(r['Library ID']), int(r['Tidal ID'])): (r['V1 identity'], int(r['Aligned'])) for r in old}
        if expected != {(r['library_id'], r['tidal_id']): (r['v1_identity'], r['v1_aligned']) for r in measured}:
            raise ValueError('Could not reproduce previous pair benchmark')
    searches = list(measure_searches(inventory, discovery, catalog, direct))
    by_id = {s['library_id']: s for s in searches}
    files = {x['id']: x.get('files', []) for x in inventory}
    for pair in measured:
        aid = pair['library_id']
        pair['inventory_eligibility'] = by_id[aid]['eligibility']
        pair['inventory_all_24_flac'] = bool(files[aid]) and all(
            f.get('bits') == 24 and str(f.get('codec')).lower() == 'flac' for f in files[aid])
        pair['search_status'] = by_id[aid]['decision']
        pair['latest_pair_check'] = 'not_checked'
        if pair['source'] == 'direct':
            _, left, right = pairs[aid, pair['tidal_id']]
            current = next(x for x in inventory if x['id'] == aid)
            snapshot = next(x for x in discovery if x['album_id'] == aid)
            merged = baseline(current, snapshot['library'], left)
            gate = v2.eligibility(merged)
            pair['latest_pair_check'] = (v2.compare(merged, right)['decision']
                                         if gate == 'eligible' else gate)
    output.mkdir(parents=True, exist_ok=True)
    write_csv(output / 'matching.csv', measured)
    write_csv(output / 'discovery.csv', searches)
    report = {'input_sha256': hashlib.sha256(source.read_bytes()).hexdigest(),
              'pair_count': len(measured), 'album_count': len({r['library_id'] for r in measured}),
              'search_count': len(searches), 'complete_lists': sum(r['complete_list'] for r in searches)}
    for version in ('v1', 'v2'):
        report[version] = dict(Counter(r[version + '_identity'] for r in measured))
        report[version]['matched_full'] = sum(r[version + '_identity']=='matched' and
                                             r[version + '_aligned']==r['originals'] for r in measured)
    report['noncalibration_pairs'] = sum(not r['prior_pair'] for r in measured)
    report['direct_decisions'] = dict(Counter(r['forced_decision'] for r in measured if r['source'] == 'direct'))
    for key in ('eligibility', 'decision'):
        report[key] = dict(Counter(r[key] for r in searches))
    (output / 'summary.json').write_text(json.dumps(report, indent=2) + '\n')
    return report


if __name__ == '__main__':
    sys.addaudithook(no_network)
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    print(json.dumps(replay(args.archive, args.output), indent=2))
