"""Catalog claims in detached evidence, separate from measured file quality."""
import re


def labels(values):
    """Preserve bounded catalog enum values. None means absent or invalid."""
    if (not isinstance(values, list) or len(values) > 32
            or not all(isinstance(v, str) and re.fullmatch('[A-Z0-9_]{1,48}', v) for v in values)):
        return None
    return sorted(set(values))


def observation(record):
    """Keep only catalog evidence when attaching a search hit to album detail."""
    result = {key: record[key] for key in ('catalog_quality', 'available', 'stream_ready') if key in record}
    for key in ('quality_tags', 'audio_modes'):
        if key in record:
            result[key] = labels(record[key])
    return result


def _tier(record):
    raw = record.get('catalog_quality')
    if raw not in ('LOW', 'HIGH', 'LOSSLESS', 'HI_RES_LOSSLESS'):
        return None
    if 'quality_tags' not in record:
        return raw  # Archive created before the tag-aware collector.
    tags = labels(record['quality_tags'])
    if (tags is None or record.get('available') is not True or record.get('stream_ready') is False
            or labels(record.get('audio_modes')) != ['STEREO']):
        return None
    if raw in ('LOW', 'HIGH'):
        return None if any(t in tags for t in ('LOSSLESS', 'HIRES_LOSSLESS')) else raw
    if 'HIRES_LOSSLESS' in tags:
        return 'HI_RES_LOSSLESS'
    if raw == 'LOSSLESS' and 'LOSSLESS' in tags:
        return 'LOSSLESS'
    return None


def catalog_tier(album):
    """Never promote a mixed edition or infer the quality of a missing track."""
    tier = _tier(album)
    search = album.get('search_quality')
    if search is not None and _tier(search) != tier:
        return None
    for track in album.get('tracks') or []:
        if ('quality_tags' in track) != ('quality_tags' in album):
            return None
        if ('quality_tags' in track or track.get('catalog_quality')) and _tier(track) != tier:
            return None
    return tier
