"""Load private evidence, replay local decisions or inspect a single snapshot."""
import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import sys
from zipfile import ZipFile

from music_upgrader.offline_archive import (archived_candidates, baseline, catalog_index,
                                            complete_list, no_network, read_inputs)
from music_upgrader.offline_store import EvidenceStore, VERSION


def ingest_archive(store, archive, territory):
    inventory, searches, direct, prior = read_inputs(archive)
    latest = {record['id']: record for record in inventory}
    by_album = {row['album_id']: row for row in searches}
    if len(latest) != len(inventory) or len(by_album) != len(searches):
        raise ValueError('Duplicate album in inventory or discovery input')
    if by_album.keys() - latest.keys():
        raise ValueError('Discovery record outside this inventory')
    fallback = {p['library']['id']: p['library'] for p in direct}
    catalog = catalog_index(direct, prior)
    if any(t.get('country') and t['country'] != territory for t in catalog.values()):
        raise ValueError('Use a single catalog territory per import')
    for aid, current in latest.items():
        # Inventory-only albums still need a status, never a synthetic negative search.
        row = by_album.get(aid, dict(candidates=[], quality_evidence=[]))
        lib = baseline(current, row.get('library'), fallback.get(aid))
        yield store.ingest(lib, archived_candidates(row, catalog), territory=territory,
                           observed_at=row.get('last_checked_at'),
                           search_complete=complete_list(row), source_complete=row.get('search_complete'),
                           search_total=row.get('search_total'), search_pages=row.get('search_pages'))


def summarize(records):
    statuses = Counter()
    hits = 0
    for record in records:
        statuses[record['status']] += 1
        hits += int(record['cached'])
    return dict(processed=sum(statuses.values()), cached=hits, statuses=statuses)


def run(args):
    if args.action != 'load' and not args.db.is_file():
        raise ValueError('Load a private archive into a new database first')
    with EvidenceStore(args.db) as store:
        if args.action == 'inspect':
            return store.inspect(args.snapshot, version=args.version)
        if args.action == 'index':
            return store.index(after=args.after, limit=args.limit, album_id=args.album_id)
        if args.action == 'load':
            with ZipFile(args.archive) as z, store.atomic():
                results = summarize(ingest_archive(store, z, args.territory))
            with args.archive.open('rb') as f:
                results['archive_sha256'] = hashlib.file_digest(f, 'sha256').hexdigest()
        else:
            with store.atomic():
                results = summarize(store.replay(key) for key in store.snapshot_ids())
        return dict(results, version=VERSION, stored=store.counts())


def main():
    sys.addaudithook(no_network)
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', required=True, type=Path)
    commands = parser.add_subparsers(dest='action', required=True)
    load = commands.add_parser('load', help='Import a sanitized single-territory ZIP')
    load.add_argument('archive', type=Path)
    load.add_argument('--territory', required=True, type=str.upper)
    commands.add_parser('replay', help='Evaluate stored snapshots with the current rules')
    index = commands.add_parser('index', help='List private snapshots by cursor')
    index.add_argument('--after', type=int, default=0)
    index.add_argument('--limit', type=int, default=50)
    index.add_argument('--album-id', type=int)
    inspect = commands.add_parser('inspect', help='Show private evidence for one snapshot')
    inspect.add_argument('snapshot')
    inspect.add_argument('--version', default=VERSION)
    print(json.dumps(run(parser.parse_args()), indent=2, sort_keys=True))


if __name__ == '__main__':
    main()
