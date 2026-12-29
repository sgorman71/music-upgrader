"""Serve a private working copy on loopback only."""
import argparse
from pathlib import Path
import sys

from waitress import serve

from music_upgrader.offline_portal import create_portal


def offline(event, args):
    if event in ('socket.connect', 'socket.sendto'):
        raise RuntimeError('Outbound access disabled')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, required=True)
    parser.add_argument('--port', type=int, default=8794)
    parser.add_argument('--tidarr-search', help='Optional URL template with {query}')
    parser.add_argument('--tidarr-edition', help='Optional URL template with {id}')
    args = parser.parse_args()
    sys.addaudithook(offline)
    app = create_portal(args.db, args.tidarr_search, args.tidarr_edition)
    serve(app, host='127.0.0.1', port=args.port)
