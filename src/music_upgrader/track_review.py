"""Project saved verification evidence into per-track choices without changing it."""


def importable_tracks(report):
    """Only independently eligible tracks may bypass an album coverage hold."""
    if (report.get('alignment') or {}).get('alternate'):
        return []
    if report.get('simulation') or set(report.get('reasons', [])) - {
            'coverage_incomplete', 'track_review_required', 'mixed_resolution'}:
        return []
    return [track for track in report.get('tracks', [])
            if track.get('outcome') == 'eligible' and track.get('relative_path')]


def track_choices(confirmation, report, imported_ids=()):
    measured = {(t.get('disc'), t.get('number')): t for t in report.get('tracks', [])}
    eligible = {t['relative_path'] for t in importable_tracks(report)}
    rows = []
    library = {(t['disc'], t['number']): t for t in confirmation['library']['tracks']}
    for track in confirmation['tidal']['tracks']:
        position = track['disc'], track['number']
        result = measured.get(position)
        state = 'missing' if result is None else ('verified' if result.get('relative_path') in eligible else 'failed verification')
        if (report.get('alignment') or {}).get('alternate') and result and result.get('outcome') == 'eligible':
            state = 'verified'
        if (result or {}).get('library_track_id', library.get(position, {}).get('id')) in imported_ids:
            state = 'imported'
        rows.append({'disc': track['disc'], 'number': track['number'], 'title': track['title'],
                     'tidal_track_id': track['id'], 'state': state})
    return rows
