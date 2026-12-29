"""Offline reconciliation on separate closed v1 and v2 SQLite copies."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys

from music_upgrader.offline_archive import no_network
from music_upgrader.offline_migration import rehearse


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--detached-v1', type=Path, required=True)
    parser.add_argument('--detached-v2', type=Path, required=True)
    parser.add_argument('--territory', required=True, help='Fallback catalog country for blank request fields')
    parser.add_argument('--output', type=Path, help='Create a new reconciled copy if no blockers (default dry run)')
    args = parser.parse_args()
    sys.addaudithook(no_network)
    try:
        report = rehearse(args.detached_v1, args.detached_v2, territory=args.territory, output=args.output)
    except (OSError, ValueError, sqlite3.Error, KeyError, TypeError) as exc:
        parser.error(f'Detached reconciliation failed ({type(exc).__name__}). Check schema, paths and integrity.')
    print(json.dumps(report, indent=2))
    return 0 if report['ready'] else 1


if __name__ == '__main__':
    sys.exit(main())
