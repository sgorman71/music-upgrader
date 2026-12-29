"""Bounded catalog matching with retained rejection evidence."""
import re


def track_title(value):
    from .discovery import label
    value=re.sub(r'\s*[\(\[]\s*(?:feat\.?|ft\.?|featuring)\s+[^)\]]+[\)\]]\s*$', '', value or '', flags=re.I)
    value=re.sub(r"[’'ʼ]", '', value)
    value=re.sub(r'(?<=\w)\.(?=\w|$)', '', value)
    return label(value)


def match_editions(automation, source, library, suggested_id=None, *, fresh=False):
    query=library['artist']+' '+library['title']
    options = {'refresh': True} if fresh else {}
    page={'items':[source.tidal_snapshot(suggested_id, **({'refresh': True} if fresh or getattr(automation, '_refresh_match', False) else {}))],'total':1} if suggested_id else source.search_editions(query, **options)
    items=list(page['items']);total=page.get('total',len(items));pages=1;offset=len(items)
    complete=offset>=total
    while not suggested_id and not complete and pages<10:
        extra=source.search_editions(query,offset=offset, **options);pages+=1
        previous_ids={item['id'] for item in items}
        if extra.get('total',total)!=total or not extra['items'] or any(item['id'] in previous_ids for item in extra['items']):break
        items.extend(extra['items']);offset+=len(extra['items']);complete=offset>=total
    from .track_matching import candidate_score
    from .upgrade_potential import edition_potential
    # A search rank is a retrieval hint, never evidence of album identity.
    ranked = sorted({i['id']: i for i in items}.values(),
                    key=lambda i: candidate_score(library, i), reverse=True)
    plausible = [i for i in ranked if candidate_score(library, i) >= 1.4
                 or (suggested_id and library.get('tracks'))]
    limit = 6
    complete = complete and len(plausible) <= limit
    diagnostics = dict(search_total=total, search_pages=pages, search_complete=complete,
                       candidates=[], quality_evidence=[], identity='not_found')
    matches, identified = [], []
    for item in plausible[:limit]:
        candidate = {key: item[key] for key in ('id', 'artist', 'title')}
        diagnostics['candidates'].append(candidate)
        reasons = candidate['reasons'] = []
        quality = edition_potential(library.get('files', []), item)
        # A summary-only caller cannot establish identity. Preserve its quality
        # evidence, but never authorize it as a match without comparing tracks.
        if not library.get('tracks') and quality != 'potential':
            diagnostics['identity'] = 'uncertain'
            diagnostics['quality_evidence'].append(dict(candidate, catalog_quality=item.get('catalog_quality'),
                                                       upgrade_potential=quality))
            continue
        automation._lookup_stage = 'edition'
        refresh = fresh or getattr(automation, '_refresh_match', False)
        tidal = item if suggested_id else source.tidal_snapshot(item['id'], **({'refresh': True} if refresh else {}))
        automation._lookup_stage = 'matching'
        comparison = automation.planning.compare(library, tidal)
        reasons.extend(comparison.get('blockers', comparison.get('issues', [])))
        candidate['warnings'] = comparison.get('warnings', [])
        evidence = comparison.get('alignment')
        if evidence is None:
            # Support comparison providers returning only the legacy row shape.
            rows = comparison['rows']
            consistent = rows and all(row['library'] and row['tidal'] and
                track_title(row['library']['title']) == track_title(row['tidal']['title']) for row in rows)
            if not consistent:
                reasons.append('Track title differs')
            evidence = {'identity': 'matched' if consistent else 'uncertain'}
        candidate.update(evidence)
        if evidence['identity'] != 'matched':
            if evidence['identity'] != 'not_found':
                diagnostics['identity'] = 'uncertain'
            continue
        if item.get('catalog_quality') and item['catalog_quality'] != tidal.get('catalog_quality'):
            reasons.append('Search and edition quality disagree. Refresh the catalog evidence.')
        quality = edition_potential(library.get('files', []), tidal)
        diagnostics['quality_evidence'].append(dict(id=item['id'], artist=item['artist'], title=item['title'],
                                                   catalog_quality=tidal.get('catalog_quality'), upgrade_potential=quality))
        identified.append(tidal)
        if not reasons and not comparison['requires_review'] and quality == 'potential':
            matches.append(tidal)

    qualities = {q['upgrade_potential'] for q in diagnostics['quality_evidence']}
    potential = 'potential' if 'potential' in qualities else 'none' if qualities == {'none'} else 'unknown'
    diagnostics['upgrade_potential'] = potential
    if identified:
        diagnostics['identity'] = 'matched'
    elif not complete:
        diagnostics['identity'] = 'uncertain'
    result = dict(library=library, matching_diagnostics=diagnostics, upgrade_potential=potential,
                  state='needs_review')
    if len(identified) == 1:
        result['tidal'] = identified[0]
    if not complete:
        reason = 'Search incomplete; review remaining Tidal results.'
    elif len(matches) > 1:
        reason = 'Multiple editions pass matching; choose a Tidal edition.'
    elif matches:
        result.update(state='matched', tidal=matches[0])
        reason = 'Album identified by track coverage. Potential quality upgrade.'
    elif potential == 'none':
        result['state'] = 'no_upgrade'
        reason = 'Album identified. No lossless upgrade available.' if identified else 'No potential upgrade among plausible Tidal editions.'
    elif identified and potential == 'unknown':
        reason = 'Album identified. Catalog quality does not establish an improvement.'
    elif diagnostics['identity'] == 'not_found':
        reason = 'No matching album found in the completed catalog search.'
    else:
        issues = list(dict.fromkeys(r for c in diagnostics['candidates'] for r in c['reasons']))
        reason = ('Album identified. ' if identified else '') + ('; '.join(issues[:3]) or 'Review track and release evidence.')
    result['reason'] = reason
    return result
