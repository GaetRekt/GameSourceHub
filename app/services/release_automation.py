"""How a release download is expected to start (0.1.311, GameDeck GD-GSH-WAW/BO2).

GameDeck recommended a release whose only method needed a human while another release
of the same game had a magnet that started at once. Each release (and link) now carries a
coarse, explained level so a client can order releases and warn before the click:

  automatic           magnet or direct file link
  server_resolution   host resolved by GameSourceHub without a person (GoFile, MultiUp…)
  interactive_likely  CAPTCHA/account/premium host, or a family recently ending that way
  unknown             nothing known

It is advice from metadata and recent observations, never a download guarantee.
"""
from __future__ import annotations

from urllib.parse import urlsplit

RANK = {'automatic': 0, 'server_resolution': 1, 'unknown': 2, 'interactive_likely': 3}


_HUMAN_POLICY_OWNERS = {'client_debrid', 'human'}
# 0.1.324: what the person (or the client) actually meets on the page.
_KINDS = {'challenge_protected': 'managed_challenge', 'private_unlock_api': 'private_api',
          'premium_or_debrid': 'account_or_wait', 'client_decrypt': 'client_decrypt',
          'shortener_unverified': 'shortener', 'container_human_or_dlc': 'container_captcha_or_password',
          'source_referrer_required': 'source_referrer', 'wait_gate_form': 'wait_gate',
          'human_checkbox': 'human_checkbox', 'browser_listing': 'browser_listing',
          'source_page_challenge': 'source_page_challenge', 'button_page': 'button_page',
          'captcha_form': 'captcha', 'source_referrer_challenge': 'managed_challenge'}
# A companion device helps where a person must act; a managed challenge or a wait
# gate is often passed by the client's own browser flow.
_COMPANION_KINDS = {'human_checkbox', 'private_api', 'account_or_wait', 'shortener', 'container_captcha_or_password', 'source_referrer',
                    'observed_interaction', 'browser_listing', 'source_page_challenge', 'captcha'}


def human_step(level: dict, *, policy_human: bool = False, strategy: str | None = None, dead: dict | None = None) -> dict:
    """0.1.318 (GameDeck GD-GSH-QR), 0.1.324 (GD-GSH-WAIT): is a person expected before
    the file is obtained, and what kind of step is it?

    ``expected`` is true when the hoster policy needs a person (challenge, CAPTCHA,
    password, account, source-site provenance) or when GameSourceHub observed an
    interactive stop on this hoster in the last 7 days. A wait gate run by the client
    and a link observed dead are not human steps. Not a guarantee either way.
    """
    out = {'expected': False, 'basis': None, 'kind': None, 'companionDeviceSuggested': False,
           'clientFlowAvailable': False, 'contractVersion': 2}
    if dead:
        out.update(kind='dead_link', basis='observed_link_' + str(dead.get('reason')))
        return out
    reason = level.get('reason')
    kind = _KINDS.get(strategy or '')
    if kind in ('wait_gate', 'source_referrer', 'button_page'):
        # Run by the client itself (countdown form, visit from the publishing site).
        out.update(kind=kind, basis='hoster_policy', clientFlowAvailable=True)
        return out
    if policy_human or (level.get('level') == 'interactive_likely' and reason in _POLICY_REASONS):
        out.update(expected=True, basis='hoster_policy', kind=kind or 'hoster_policy')
    elif level.get('level') == 'interactive_likely' and reason == 'recently_interactive':
        out.update(expected=True, basis='observed_7d', kind='observed_interaction')
    elif level.get('level') == 'interactive_likely' and reason == 'recently_failed':
        # GameSourceHub could not finish the flow (a Zovo destination it does not
        # follow, for example); a person on another device may still be able to.
        out.update(basis='observed_failure_7d', kind='observed_failure', companionDeviceSuggested=True)
        return out
    else:
        return out
    out['companionDeviceSuggested'] = out['kind'] in _COMPANION_KINDS
    out['clientFlowAvailable'] = out['kind'] == 'managed_challenge'
    return out


_POLICY_REASONS = {'challenge_protected', 'private_unlock_api', 'premium_or_debrid', 'client_decrypt',
                   'shortener_unverified', 'container_human_or_dlc', 'source_referrer_required', 'human_checkbox',
                   'browser_listing', 'source_page_challenge', 'captcha_form', 'source_referrer_challenge'}


def classify_uri(uri, dead: dict | None = None) -> dict:
    out = _classify_uri(uri)
    from app.services.hoster_registry import entry
    url = str((uri if isinstance(uri, dict) else {'url': uri}).get('url') or '')
    known = entry((urlsplit(url).hostname or '').casefold()) if not url.startswith('magnet:') else None
    if not dead and known and known['strategy'] == 'retired_domain':
        # The domain no longer serves the link family (expired shortener): a dead link, not a step.
        dead = {'reason': 'retired_shortener_domain'}
    if dead:
        out = {'level': 'interactive_likely', 'reason': 'observed_dead_link', 'outlook': out.get('outlook')}
    elif known and known['owner'] == 'client':
        out = {'level': 'unknown', 'reason': known['strategy'], 'outlook': out.get('outlook')}
    out['humanStep'] = human_step(out, policy_human=bool(known and known['owner'] in _HUMAN_POLICY_OWNERS),
                                  strategy=known['strategy'] if known else None, dead=dead)
    if known and known['strategy'] in {'source_referrer_required', 'source_referrer_challenge'}:
        out['referrerLocked'] = True
    if known and known['strategy'] == 'public_share_browser_fallback' and not dead:
        # Usually resolved without a person; an unreadable listing still ends in a browser.
        out['humanStep'].update(fallbackPossible=True, fallbackKind='browser_listing')
    from app.services.hoster_registry import human_route
    route = human_route(urlsplit(url).hostname or '') if not url.startswith('magnet:') and not dead else None
    if route:
        # 0.1.341 (GameDeck GD-GSH-WAW): the steps a person meets, as observed by a client.
        out['humanStep']['route'] = route
    from app.services.hoster_registry import person_route_unsafe
    unsafe = person_route_unsafe(urlsplit(url).hostname or '') if not url.startswith('magnet:') else None
    if unsafe and not dead:
        # 0.1.333 (GameDeck GD-GSH-FILECRYPT): order last, and do not suggest a person
        # (phone or console browser) as the way through.
        out['humanStep'].update(lastResort=True, personRouteSafe=False, personRouteRisk=unsafe,
                                companionDeviceSuggested=False)
        out['lastResort'] = True
    return out


def _classify_uri(uri) -> dict:
    data = uri if isinstance(uri, dict) else {'url': uri}
    url = str(data.get('url') or '')
    if url.startswith('magnet:'):
        return {'level': 'automatic', 'reason': 'magnet'}
    from app.services.hoster_registry import entry
    from app.services.resolution_outlook import outlook
    host = (urlsplit(url).hostname or '').casefold()
    known = entry(host)
    seen = outlook(url) if host else None
    if seen and seen['state'] in {'recently_interactive', 'recently_unusable', 'recently_failed', 'recently_client_resolution'}:
        return {'level': 'interactive_likely', 'reason': seen['state'], 'outlook': seen}
    if known and known['owner'] in {'client_debrid', 'human'}:
        return {'level': 'interactive_likely', 'reason': known['strategy'], 'outlook': seen}
    if known and known['serverResolves']:
        return {'level': 'server_resolution', 'reason': known['strategy'], 'outlook': seen}
    if data.get('direct') is True and not data.get('requires_resolution') and str(data.get('kind') or '') not in {'resolver', 'container'}:
        return {'level': 'automatic', 'reason': 'direct_link'}
    if data.get('download_readiness') == 'ready' and str(data.get('kind') or '') in {'direct', 'torrent'}:
        return {'level': 'automatic', 'reason': 'source_ready'}
    return {'level': 'unknown', 'reason': None, 'outlook': seen}


def _families(links) -> list[dict]:
    """0.1.316 (GameDeck GD-GSH-HK): resolver families of the release and their state."""
    seen: dict[str, dict] = {}
    for link in links:
        outlook = link.get('outlook') or {}
        family = outlook.get('family')
        if not family or family in seen:
            continue
        seen[family] = {'family': family, 'state': outlook.get('state', 'unknown'),
                        'observations': outlook.get('observations', 0), 'level': link['level'],
                        'destinations': outlook.get('destinations') or [], 'lastObservedAt': outlook.get('lastObservedAt')}
    return sorted(seen.values(), key=lambda x: (RANK[x['level']], x['family']))[:16]


def release(uris, dead: dict | None = None) -> dict:
    dead = dead or {}
    links = [classify_uri(u, dead.get(u.get('url') if isinstance(u, dict) else u)) for u in (uris or [])[:200]]
    if not links:
        return {'level': 'unknown', 'rank': RANK['unknown'], 'counts': {}, 'contractVersion': 1, 'guarantee': False}
    counts: dict[str, int] = {}
    for link in links:
        counts[link['level']] = counts.get(link['level'], 0) + 1
    best = min(links, key=lambda x: RANK[x['level']])
    out = {'level': best['level'], 'rank': RANK[best['level']], 'counts': counts, 'bestReason': best.get('reason'),
           'contractVersion': 1, 'orderHint': 'sort_releases_by_rank_then_catalog_order', 'guarantee': False,
           'resolverFamilies': _families(links), 'familiesContractVersion': 1}
    # Before the click: every method of this release is expected to stop on a person
    # or on a resolver that has recently failed.
    out['allMethodsInteractiveLikely'] = best['level'] == 'interactive_likely'
    out['humanStepLinks'] = sum(1 for link in links if link['humanStep']['expected'])
    out['allMethodsNeedHumanStep'] = all(link['humanStep']['expected'] for link in links)
    out['deadLinks'] = sum(1 for link in links if link['humanStep'].get('kind') == 'dead_link')
    # 0.1.333: only last-resort methods (FileCrypt): order this release after the others
    # of the same rank.
    out['allMethodsLastResort'] = all(link.get('lastResort') for link in links)
    out['orderHint'] = 'sort_releases_by_rank_then_allMethodsLastResort_then_catalog_order'
    if out['allMethodsInteractiveLikely']:
        out['warning'] = {'code': 'all_methods_interactive_likely', 'reason': best.get('reason'),
                          'message': 'Toutes les méthodes de cette release demandent une action humaine ou ont échoué récemment.'}
    return out


def decorate_options(result: dict) -> None:
    """Per-option automation and a preferred candidate order inside each group.

    The published ``position``/``candidates`` order is not changed (clients rely on it);
    ``preferredUriIds`` lists the same candidates, best automation level first.
    """
    by_id = {u.get('uri_id'): u.get('automation') for u in result.get('uris') or [] if isinstance(u, dict)}
    links = {u.get('uri_id'): u.get('link_access') for u in result.get('uris') or [] if isinstance(u, dict) and isinstance(u.get('link_access'), dict)}
    options = ((result.get('download_options') or {}).get('options')) or []
    for option in options:
        worst = 0
        last_resort = False
        dead_group = False
        for group in option.get('groups') or []:
            ranked = []
            for candidate in group.get('candidates') or []:
                level = (by_id.get(candidate.get('uri_id')) or {}).get('level', 'unknown')
                candidate['automationLevel'] = level
                candidate['humanStepExpected'] = bool(((by_id.get(candidate.get('uri_id')) or {}).get('humanStep') or {}).get('expected'))
                access = links.get(candidate.get('uri_id'))
                if access:
                    # 0.1.336 (GameDeck GD-GSH-FAMILIES): the public password the source
                    # publishes with this link, next to the candidate the client shows.
                    candidate['linkAccess'] = access
                last = bool((by_id.get(candidate.get('uri_id')) or {}).get('lastResort'))
                candidate['lastResort'] = last
                # 0.1.434 (GameDeck GD-GSH-WEST-HUNT-METHODS-20261202): a link GameSourceHub saw
                # gone at the host stays published (policy 2) but is tried after the others.
                dead = (((by_id.get(candidate.get('uri_id')) or {}).get('humanStep') or {}).get('kind') == 'dead_link')
                candidate['observedDeadLink'] = dead
                ranked.append((RANK.get(level, 2), dead, last, candidate.get('position') or 0, candidate.get('uri_id')))
            ranked.sort()
            group['preferredUriIds'] = [x[4] for x in ranked]
            best = ranked[0][0] if ranked else RANK['unknown']
            group['automationRank'] = best
            # Every candidate of this file stops on a person: the companion device path.
            group['humanStepExpected'] = bool(group.get('candidates')) and all(c.get('humanStepExpected') for c in group.get('candidates') or [])
            group['lastResort'] = bool(ranked) and all(x[2] for x in ranked)
            group['observedDeadLink'] = bool(ranked) and all(x[1] for x in ranked)
            if group.get('required', True):
                worst = max(worst, best)
                last_resort = last_resort or group['lastResort']
                dead_group = dead_group or group['observedDeadLink']
        level = next(k for k, v in RANK.items() if v == worst)
        option['automation'] = {'level': level, 'rank': worst, 'scope': 'worst_required_group_best_candidate',
                                'guarantee': False,
                                'humanStepExpected': any(g.get('humanStepExpected') for g in option.get('groups') or [] if g.get('required', True)),
                                'lastResort': last_resort,
                                # A required file whose every link was seen gone at its host.
                                'observedDeadLink': dead_group}
    if options:
        order = sorted(options, key=lambda o: (o['automation']['rank'], o['automation']['observedDeadLink'],
                                               o['automation']['lastResort'], o.get('position') or 0))
        result['download_options']['automationOrderedOptionIds'] = [o.get('id') for o in order]
        result['download_options']['automationBestOptionId'] = order[0].get('id')
