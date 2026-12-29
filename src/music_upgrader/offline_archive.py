"""Read the offline discovery interchange format without loading any provider."""
import hashlib
import json
from itertools import chain
from pathlib import Path

from . import offline_discovery as v2
from . import track_matching as v1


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
    return chain(row['candidates'], row['quality_evidence'])


def baseline(current, saved, fallback):
    merged = {**(saved or {}), **current}
    if not merged.get('tracks') and fallback:
        # Reuse historical track links only when every latest file ID still agrees.
        candidate = {**fallback, **current}
        if v2.eligibility(candidate) in ('eligible', 'ceiling'):
            return candidate
    return merged


def catalog_index(direct, prior):
    return {x['tidal']['id']: dict(x['tidal'], evidence_source=source)
            for source, records in [('calibration', prior), ('direct', direct)] for x in records}


def complete_list(row):
    """A completed source search may have retained only a handful of summaries."""
    if row.get('search_complete') is not True:
        return False
    total = row.get('search_total')
    ids = {item['id'] for item in row['candidates']}
    return (type(total) is int and total == len(ids) == len(row['candidates'])
            and all(item['id'] in ids for item in row['quality_evidence']))


def archived_candidates(row, catalog):
    """Preserve retrieval order. A quality-only reference has no known search rank."""
    merged = {}
    for position, ref in enumerate(references(row), 1):
        tid = ref['id']
        if tid not in merged:
            merged[tid] = dict(catalog.get(tid, {'evidence_source': 'summary'}),
                               search_rank=position if position <= len(row['candidates']) else None)
        merged[tid].update(ref)
    yield from merged.values()
