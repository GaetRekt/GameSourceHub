"""Additive, conservative per-file metadata for GameDeck download contracts."""
import math
import re
from urllib.parse import unquote

_ROLES={'full_game':'base','hotfix':'patch','update':'patch','language_pack':'language',
        'dependency':'prerequisite','bonus_content':'bonus','dlc':'optional'}


def retry_delay(result):
    """Expose only an observed finite cooldown; never invent a provider delay."""
    for key in ('retry_after','retry_after_seconds'):
        try:
            raw=result.get(key)
            if isinstance(raw,bool):continue
            value=float(raw)
            if math.isfinite(value) and 0<=value<=86400:return math.ceil(value)
        except (TypeError,ValueError,OverflowError):pass
    return None


def normalize_package(value):
    from app.catalog import normalize_package_type
    return normalize_package_type(value)


def is_repair(filename, label=None, title=None):
    text=unquote(str(filename or label or '')).rsplit('/',1)[-1]
    # A game whose title contains "Repair" is not automatically a repair archive.
    if re.search(r'(?i)\brepair\b', str(title or '').replace('.',' ').replace('_',' ')):return False
    return bool(re.search(r'(?i)(?:^|[._\s-])repair(?:[._\s-]+(?:files?|fix|only))?(?:\.(?:zip|rar|7z|exe))?$',text))


def file_role(uri, *, title=None):
    if is_repair(uri.get('filename'),uri.get('label'),title):return 'repair'
    return _ROLES.get(uri.get('package_type'),'unknown')


_FG_COMPONENT=re.compile(r'(?i)^fg-(selective|optional)-([a-z0-9][a-z0-9_-]*?)(?:\.bin)?(?:\.part\d{1,4})?(?:\.(?:rar|7z|zip|bin))?$')
_FG_LANGUAGE=re.compile(r'(?i)(?:^|[-_])(?:vo|voice|voices|audio|speech|dub|lang|language|text|subs?|subtitles?|english|french|german|spanish|latam|italian|russian|japanese|korean|polish|portuguese|brazilian|chinese|czech|turkish|arabic|thai|hungarian|dutch|ukrainian|mexican)(?:$|[-_])')


def fitgirl_component(filename):
    """Package type of a FitGirl ``fg-selective-*``/``fg-optional-*`` file, else None.

    These files are optional components installed next to the game (voice-over
    languages, bonus content), never the game itself, whatever a label says.
    """
    name=unquote(str(filename or '')).rsplit('/',1)[-1].strip()
    match=_FG_COMPONENT.match(name)
    if not match:return None
    kind,body=match.group(1).casefold(),match.group(2)
    if kind=='selective' and _FG_LANGUAGE.search(body):return 'language_pack'
    if re.search(r'(?i)(?:^|[-_])dlcs?(?:$|[-_])',body):return 'dlc'
    return 'bonus_content'


def apply_file_evidence(uri, *, title=None):
    from app.catalog import classify_download_package
    component=fitgirl_component(uri.filename)
    if component and normalize_package(uri.package_type) in {'full_game','unknown'}:
        # A selective/optional FitGirl file labelled as the game would otherwise be
        # offered as a separate, partial « base » method.
        uri.classify_package(explicit_type=component)
        uri.requires_existing_game=component in {'language_pack','dlc'}
        uri.install_mode='existing_game_dir'
        uri.package_confidence='high'
        uri.classification_reason='fitgirl_component_file_marker'
    repair=is_repair(uri.filename,uri.label,title)
    # Restrict auxiliary evidence to file/label data, with the game's own title
    # removed. "Bonus Content Simulator" is not itself an optional bonus pack.
    filename=str(uri.filename or '')
    label=str(uri.label or '')
    if title:
        tokens=r'[._\s-]+'.join(re.escape(t) for t in re.split(r'[._\s-]+',str(title)) if t)
        if tokens:
            filename=re.sub(tokens,' ',filename,flags=re.I);label=re.sub(tokens,' ',label,flags=re.I)
    evidence=classify_download_package(filename=re.sub(r'[._-]+',' ',filename),label=re.sub(r'[._-]+',' ',label))
    package='hotfix' if repair else evidence.get('package_type')
    if repair or (package in {'update','hotfix','language_pack','dependency','bonus_content','dlc'} and evidence.get('package_confidence')=='high'):
        uri.classify_package(explicit_type=package)
        uri.requires_existing_game=package in {'update','hotfix','language_pack','dlc'}
        uri.install_mode='existing_game_dir' if uri.requires_existing_game else None
        uri.classification_reason='direct_repair_file_marker' if repair else evidence.get('classification_reason')
    uri._contract_role='repair' if repair else _ROLES.get(uri.package_type,'unknown')


def correct_borrowed_part_totals(contract, uris):
    """Drop a part total a file family only got from another family's labels.

    Some sources number every link of a release « Part NN/TOTAL » with the main
    archive's total, including optional files split in fewer volumes
    (``fg-selective-english-vo.bin.part1.rar`` … ``part3.rar`` labelled « 01/23 »).
    Such a family was published as partial, missing parts that never existed. The
    total is dropped only when another complete family of the same release has
    exactly that many parts, this family is a gap-free run 1..k shorter than it, and
    no file name of this family states the total itself. Completeness becomes
    « unknown », not « complete »: nothing proves volume k is the last one.
    """
    by_id={u.get('uri_id'):u for u in uris if u.get('uri_id')}
    options=contract.get('options') or []
    complete={o.get('declared_part_total') for o in options
              if o.get('multipart') and o.get('completeness')=='complete' and o.get('declared_part_total')}
    for option in options:
        total=option.get('declared_part_total')
        if not option.get('multipart') or option.get('completeness')!='partial' or total not in complete:continue
        groups=option.get('groups') or []
        parts=sorted(g['part_index'] for g in groups if g.get('part_index') is not None)
        if not parts or parts!=list(range(1,len(parts)+1)) or len(parts)>=total:continue
        names=[str(by_id[uid].get('filename') or '') for g in groups for uid in g.get('uri_ids') or [] if uid in by_id]
        stated=re.compile(r'(?i)(?:of|/)[._\s-]*0*'+str(total)+r'(?!\d)')
        if any(stated.search(n) for n in names):continue
        option.pop('declared_part_total',None);option.pop('missing_parts',None)
        option['completeness']='unknown'
        option['partTotalCorrection']={'from':total,'to':None,'reason':'total_declared_for_another_file_family','scope':'source_label'}
    if 'partial_multipart_option_count' in contract:
        contract['partial_multipart_option_count']=sum(1 for o in options if o.get('multipart') and o.get('completeness')=='partial')
    return contract


def annotate_options(contract, uris, *, title=None):
    by_id={u.get('uri_id'):u for u in uris if u.get('uri_id')}
    correct_borrowed_part_totals(contract, uris)
    for option in contract.get('options') or []:
        members=[by_id[uid] for g in option.get('groups') or [] for uid in g.get('uri_ids') or [] if uid in by_id]
        role=_ROLES.get(option.get('package_type'),'unknown')
        if members and all(file_role(u,title=title)=='repair' for u in members):role='repair'
        option.update(role=role,requiresExistingGame=role in {'patch','repair','language'},dependencies=None)
        # Position is safe display metadata, never a substitute for the opaque ID.
        option['displayLabel']=('Repair' if role=='repair' else str(option.get('package_type') or 'unknown'))+' · '+str(option.get('method') or 'resolver')
        option['sizes']={'downloadBytes':None,'installedBytes':None,'temporaryBytes':None,'unit':'bytes','provenance':None,'confidence':'unknown'}
        sizes=[]
        for group in option.get('groups') or []:
            values=[by_id[uid].get('size_bytes',by_id[uid].get('content_length')) for uid in group.get('uri_ids') or [] if uid in by_id]
            # A mirror group counts once. Conflicting/unknown mirror lengths are
            # not a verified total, and partial multipart packages stay unknown.
            if not values or any(isinstance(v,bool) or not isinstance(v,int) or v<=0 for v in values) or len(set(values))!=1:
                sizes=[];break
            sizes.append(values[0])
        if sizes and option.get('completeness')!='partial' and not option.get('selection_blocked'):
            all_members=[by_id[uid] for group in option.get('groups') or [] for uid in group.get('uri_ids') or [] if uid in by_id]
            provenance='magnet_xl' if all_members and all(m.get('size_provenance')=='magnet_xl' for m in all_members) else 'file_metadata'
            option['sizes'].update(downloadBytes=sum(sizes),provenance=provenance,confidence='declared')
    base=next((o for o in contract.get('options') or [] if o['role']=='base' and o.get('readiness')!='unavailable' and o.get('completeness')!='partial'),None)
    best=base or next((o for o in contract.get('options') or [] if o['role']=='unknown' and o.get('readiness')!='unavailable' and o.get('completeness')!='partial'),None)
    contract['best_option_id']=best['id'] if best else None
    for index,option in enumerate(contract.get('options') or []):
        option['defaultSelected']=option is base;option['position']=index+1
    from app.services.download_topology import describe_topology
    return describe_topology(contract, uris)


def magnet_length(url):
    """A magnet's declared byte length, never a measurement of downloaded data."""
    from urllib.parse import urlsplit, parse_qs
    try:
        parts=urlsplit(str(url or ''))
        if parts.scheme!='magnet':return None
        values=parse_qs(parts.query,keep_blank_values=True).get('xl') or []
        if not values or any(not re.fullmatch(r'[0-9]{1,19}',v) for v in values):return None
        lengths={int(v) for v in values}
        if len(lengths)!=1:return None
        value=lengths.pop()
        return value if 0<value<=2**63-1 else None
    except (TypeError,ValueError,OverflowError):return None
