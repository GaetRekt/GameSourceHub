"""Bounded declarative metadata, without inferred player counts or rights."""
from app.services import media_cache as media


def _count(value):
    return value if type(value) is int and 1 <= value <= 64 else None


def project_metadata(row):
    nested=row.get('metadata') if isinstance(row.get('metadata'),dict) else {}
    extra=row.get('extra') if isinstance(row.get('extra'),dict) else {}
    def value(key):
        return row.get(key) if row.get(key) is not None else nested.get(key) if nested.get(key) is not None else extra.get(key)
    raw=value('multiplayer_details');raw=raw if isinstance(raw,dict) else {}
    details={k:n for k in ('offlinemax','offlinecoopmax','onlinemax','onlinecoopmax') if (n:=_count(raw.get(k))) is not None}
    local=[n for n in [_count(value('max_local_players')),details.get('offlinemax'),details.get('offlinecoopmax')] if n is not None]
    ids=value('external_ids');ids=ids if isinstance(ids,dict) else {}
    igdb=ids.get('igdb_id')
    if igdb is None and extra.get('source')=='Axekin':igdb=extra.get('source_igdb_id')
    screenshots=value('screenshots');screenshots=screenshots if isinstance(screenshots,list) else []
    urls=[]
    for item in screenshots[:24]:
        url=item.get('url') if isinstance(item,dict) else item
        if isinstance(url,str) and media._media_url_ok(url) and url not in urls:urls.append(url)
    modes=value('game_modes');modes=modes if isinstance(modes,list) else []
    source=value('metadata_source')
    return {**name_metadata(row),'max_local_players':max(local) if local else None,'multiplayer_details':details,
            'game_modes':[m[:96] for m in modes[:32] if isinstance(m,str)],
            'external_ids':{'igdb_id':igdb} if type(igdb) is int and 0<igdb<2**31 else {},
            'metadata_source':source[:256] if isinstance(source,str) else 'axekin_source_claim' if extra.get('source')=='Axekin' else None,
            'release_year':value('release_year') if type(value('release_year')) is int and 1800<=value('release_year')<=2100 else None,
            'regionEvidence':region_evidence(extra.get('regionEvidence')),
            '_screenshots':urls}


def artifact_evidence(artifact):
    """A catalogue hash is an expectation, never a verification of local bytes."""
    import re
    h=artifact.get('source_checksum');h=h if isinstance(h,dict) else {}
    sha=h.get('value')
    sha=sha.lower() if isinstance(sha,str) and re.fullmatch(r'[a-fA-F0-9]{64}',sha) and h.get('algorithm')=='sha256' and h.get('scope')=='file' else None
    declared=artifact.get('size_bytes');declared=declared if type(declared) is int and declared>0 else None
    approximate=(artifact.get('size_verified') is False or artifact.get('size_precision') in ('approximate','source_rounded_estimate'))
    size=None if approximate else declared
    return {'artifactIdentity':'sha256:'+sha if sha else None,'sha256':sha,'sizeBytes':size,
            'identityScope':'file' if sha else None,'verification':'source_declared' if sha else 'unknown',
            'payloadVerified':False,'declaredSizeBytes':declared,'sizePrecision':artifact.get('size_precision'),
            'exactSizeExpected':bool(size),'reuseRequiresLocalVerification':True,'overwriteAllowed':False}


def _text(value):
    if not isinstance(value,str):return None
    return ' '.join(value.split())[:512] or None


def name_metadata(row):
    import re
    nested=row.get('metadata') if isinstance(row.get('metadata'),dict) else {}
    extra=row.get('extra') if isinstance(row.get('extra'),dict) else {}
    def value(key):return row.get(key) if row.get(key) is not None else nested.get(key) if nested.get(key) is not None else extra.get(key)
    official=_text(value('officialTitle'));display=_text(value('displayTitle'))
    localized=value('localizedTitles');localized=localized if isinstance(localized,dict) else {}
    names={k:t for k,v in list(localized.items())[:32] if isinstance(k,str) and re.fullmatch(r'[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})?',k) and (t:=_text(v))}
    aliases=value('aliases');aliases=aliases if isinstance(aliases,list) else []
    return {'officialTitle':official,'displayTitle':display,'sortTitle':_text(value('sortTitle')),
            'localizedTitles':names,'aliases':list(dict.fromkeys(t for a in aliases[:32] if (t:=_text(a)))),
            'titleProvenance':{'official':'source_declared' if official else None,'display':'source_declared' if official or display else 'conservative_dat_projection','verified':False}}


_SERIAL=r'(?:SCUS|SLUS|SCES|SLES|SLPS|SLPM|SIPS|SCPS)-?\d{5}'
_TAG_KINDS={'regions':'region','languages':'language','revision':'revision','disc':'disc','flags':'flag','dump_date':'dump_date'}


def _unwrap_underscores(value):
    """Some sources store ``Title _(Disc_1)_``: spaces encoded as underscores around tags."""
    import re
    return value.replace('_',' ') if re.search(r'_[\[(]|[\])]_',value) else value


def title_tags(fallback,display):
    """Trailing DAT groups absent from the public title, typed but never re-identified."""
    import re
    from app.rom_metadata import _group
    value=' '.join(_unwrap_underscores(str(fallback or '')).split());groups=[]
    while m:=re.search(r'\s*(\([^()]*\)|\[[^\[\]]*\])\s*$',value):
        groups.insert(0,(m[1][1:-1].strip(),m[1]));value=value[:m.start()].rstrip()
    shown=str(display or '').casefold();tags=[]
    for label,wire in groups[:16]:
        if not label or wire.casefold() in shown:continue
        kind='serial' if re.fullmatch(_SERIAL,label,re.I) else 'flag' if label.casefold()=='aftermarket' else _TAG_KINDS.get(_group(label)[0],'annotation')
        tags.append({'label':label[:96],'kind':kind})
    return value.strip(' .-_') or None,tags


def public_names(metadata,fallback):
    # Display only: the canonical title used for IDs is deliberately untouched.
    import re
    from app.rom_metadata import parse_title
    clean=parse_title(_unwrap_underscores(str(fallback or '')))['canonical_title']
    while True:
        old=clean
        clean=re.sub(r'(?i)\s*(?:\(Aftermarket\)|\['+_SERIAL+r'\])\s*$','',clean).strip()
        if old==clean:break
    display=metadata.get('officialTitle') or metadata.get('displayTitle') or clean or fallback
    base,tags=title_tags(fallback,display)
    # 0.1.303: a provider title can replace the DAT name (Final Fantasy IV → II);
    # keep the source name visible instead of silently losing it.
    provided=metadata.get('officialTitle') or metadata.get('displayTitle')
    differs=bool(base and provided) and re.sub(r'\W+','',base.casefold())!=re.sub(r'\W+','',str(display).casefold())
    return {**{k:metadata.get(k) for k in ('officialTitle','localizedTitles','aliases','titleProvenance')},
            'displayTitle':display,'sortTitle':metadata.get('sortTitle') or display.casefold(),
            'titleTags':tags,'sourceTitle':base if differs else None,
            'sourceTitleProvenance':'source_dat_title' if differs else None}


def release_tags(payload):
    import re
    return {k:payload.get(k) for k in ('regions','languages','revision','disc','flags','dump_tags')} | {
        'serials':list(dict.fromkeys(re.findall(r'\[(?:SCUS|SLUS|SCES|SLES|SLPS|SLPM|SIPS|SCPS)-?\d{5}\]',payload.get('title') or '',flags=re.I))),
        'aftermarket':bool(re.search(r'(?i)\(Aftermarket\)',payload.get('title') or ''))}


def region_evidence(value):
    if not isinstance(value,dict):return None
    def regions(key):
        raw=value.get(key)
        return [x[:64] for x in raw[:8] if isinstance(x,str)] if isinstance(raw,list) else []
    return {'filename':regions('filename'),'page':regions('page'),'pageLabel':_text(value.get('pageLabel')),
            'conflict':value.get('conflict') is True,'verified':False}
