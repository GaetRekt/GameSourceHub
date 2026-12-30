"""Explicit public link notices; never credentials or archive passwords."""
import re
from urllib.parse import urlsplit


def normalize(value, url):
    if not isinstance(value, dict) or value.get('contractVersion') != 1:
        return None
    state = value.get('status')
    if state not in {'provided', 'absent', 'unknown', 'rejected'}:
        return None
    if value.get('targetUrl') != url or value.get('purpose') != 'container_access':
        return None
    page = value.get('publicSourceUrl', '')
    try:
        p = urlsplit(page)
        if p.scheme != 'https' or not p.hostname or p.username or p.password or p.query or p.fragment:
            return None
    except ValueError:
        return None
    password = value.get('value')
    if state == 'provided' and (not isinstance(password, str) or not 1 <= len(password) <= 256 or any(ord(c) < 32 or ord(c) == 127 for c in password)):
        return None
    return {'contractVersion': 1, 'purpose': 'container_access', 'status': state,
            'value': password if state == 'provided' else None, 'targetUrl': url,
            'publicSourceUrl': page, 'scope': 'exact_uri',
            'declarationScope': value.get('declarationScope') if value.get('declarationScope') in {'index_all_links', 'link_notice'} else 'link_notice',
            'observedAt': str(value.get('observedAt', ''))[:40],
            'provenance': 'explicit_public_source_notice', 'transfersPrivateSession': False}


def gnarly_notice(soup, anchor, *, page, url, observed_at):
    # Local paragraphs take precedence, but only with a single exact link.
    parent = anchor.find_parent(['p', 'li'])
    local = parent.get_text(' ', strip=True) if parent and len(parent.select('a[href]')) == 1 else ''
    matches = re.findall(r'(?i)\b(?:link|container)\s+password\s*(?:is|:)\s*["“]([^"”\r\n]{1,256})["”]', local)
    scope = 'link_notice'
    if not matches:
        # Global scope must explicitly say "all links", not just "password".
        notices = [n.get_text(' ', strip=True) for n in soup.select('p')]
        matches = [m for text in notices for m in re.findall(r'(?i)\bpassword\s+for\s+all\s+links\s+(?:is|:)\s*["“]([^"”\r\n]{1,256})["”]', text)]
        scope = 'index_all_links'
    values = set(matches)
    state = 'provided' if len(values) == 1 else 'rejected' if values else 'unknown'
    return normalize({'contractVersion': 1, 'purpose': 'container_access', 'status': state,
                      'value': next(iter(values)) if state == 'provided' else None,
                      'targetUrl': url, 'publicSourceUrl': page, 'observedAt': observed_at,
                      'declarationScope': scope}, url)
