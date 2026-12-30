"""Bounded display evidence. Neither labels nor dates certify an installed payload."""
from datetime import datetime
from decimal import Decimal, InvalidOperation
import re
from urllib.parse import urlsplit

DATE_FIELDS={'release_date':'game_release','published_at':'source_publication','upload_date':'source_upload','updated_at':'source_update','source_added_at':'catalog_first_seen','package_published_at':'package_publication'}


def date_evidence(row):
    values={}
    for key,kind in DATE_FIELDS.items():
        raw=row.get(key);value=None
        if isinstance(raw,str) and len(raw)<=64 and re.fullmatch(r'\d{4}-\d\d-\d\d(?:[T ]\d\d:\d\d(?::\d\d(?:\.\d{1,6})?)?(?:Z|[+-]\d\d:\d\d)?)?',raw):
            try:
                date=datetime.fromisoformat(raw.replace('Z','+00:00'))
                if 1800<=date.year<=2100:value=raw
            except ValueError:pass
        values[key]={'value':value,'kind':kind,'provenance':'catalogue.'+key if value else None,
                     'verified':False,'reason':None if value else 'not_provided_or_invalid'}
    return {'contractVersion':1,'dates':values,'packagePublicationKnown':bool(values['package_published_at']['value']),
            'versionLabelUsedAsDate':False,'sourcePublicationIsPackageDate':False}


def declared_size(value):
    """Only an entire, typed source-size field, never an arbitrary title/context."""
    if not isinstance(value,str) or len(value)>48:return None
    m=re.fullmatch(r'\s*([0-9]{1,6}(?:[.,][0-9]{1,3})?)\s*(B|KB|MB|GB|TB|KiB|MiB|GiB|TiB|Ko|Mo|Go|To|б|кб|мб|гб|тб)\s*',value,re.I)
    if not m:return None
    units={'b':1,'kb':1000,'mb':1000**2,'gb':1000**3,'tb':1000**4,'kib':1024,'mib':1024**2,'gib':1024**3,'tib':1024**4,'ko':1000,'mo':1000**2,'go':1000**3,'to':1000**4,'б':1,'кб':1000,'мб':1000**2,'гб':1000**3,'тб':1000**4}
    try:n=int(Decimal(m[1].replace(',','.'))*units[m[2].casefold()])
    except (InvalidOperation,ValueError):return None
    return n if 0<n<10**15 else None


def appnetica_size(raw,source):
    if str(source or '').casefold()!='appnetica' or not isinstance(raw,dict):return None
    try:p=urlsplit(str(raw.get('url') or ''))
    except ValueError:return None
    if p.scheme!='https' or p.hostname not in {'appnetica.com','www.appnetica.com'} or not re.fullmatch('/file/[A-Za-z0-9_-]+',p.path):return None
    label=raw.get('label')
    if not isinstance(label,str) or len(label)>512 or ' — ' not in label:return None
    field=label.rsplit(' — ',1)[1].split(' · ',1)[0]
    value=declared_size(field)
    return {'downloadBytes':value,'sourceText':field,'provenance':'appnetica_file_size_field','precision':'approximate','verified':False,'usableAsVerifiedDiskBudget':False} if value else None


_LEADING_NUMBER=re.compile(r'(?i)^v?\s*\.?\s*(\d+(?:\.\d+){1,4})(?=\s|/|$)')
_EXPLICIT_V=re.compile(r'(?i)(?<![A-Za-z0-9])v\.?\s*(\d+(?:\.\d+){1,4})(?![\w.])')
_BUILD_ONLY=re.compile(r'(?i)^(?:build\s*[:#-]?\s*|b\s+)(\d{3,12})$')
_BUILD_IN=re.compile(r'(?i)\bbuild\s*[:#]?\s*(\d{3,12})\b')


def _label_parts(text):
    """Version number and build a label states explicitly; the label itself is not rewritten.

    Every source except Appnetica (whose own field layout is read below). Only clear forms:
    a number at the start (« 1.15 Build 24176213 », « V 1.17.2 », « 1.0.12 / v1.0.475.7534 »),
    one explicit « vN.N » inside the label (« Release - v4.1.1.7209685 - Patch »), and
    « Build N » / « B N » (the « B » of some stores' « Current Version » field) for the build.
    Letter-suffixed values (« 1.08c », « 1.14.1k ») and date-like builds stay unparsed."""
    number=None;rest=text
    m=_LEADING_NUMBER.match(text)
    if m:number=m[1];rest=text[m.end():]
    else:
        found={x for x in _EXPLICIT_V.findall(text)}
        if len(found)==1:number=found.pop();rest=''
    build=_BUILD_ONLY.match(text)
    if build:return None,build[1],None
    build=_BUILD_IN.search(rest if m else text)
    if not number and not build:return None,None,None
    annotations=rest.strip() or None if m else None
    return number,build[1] if build else None,annotations


def version_display(raw,source):
    text=raw.strip() if isinstance(raw,str) and len(raw)<=512 and not any(ord(c)<32 for c in raw) else ''
    result={'displayLabel':text or None,'versionNumber':None,'sourceBuild':None,'annotations':None,'displayProvenance':'source_label' if text else None}
    if str(source or '').casefold()!='appnetica':
        if text:
            number,build,annotations=_label_parts(text)
            result.update(versionNumber=number,sourceBuild=build,annotations=annotations)
        return result
    m=re.match(r'(?i)^v?\s*(\d+(?:\.\d+){1,4})(?=\s|$)',text)
    if not m:return result
    build=re.search(r'(?i)\bbuild\s*[:#]?\s*(\d{1,12})\b',text[m.end():])
    if not build:build=re.match(r'\s*\((\d{4,12})\)',text[m.end():])
    result.update(displayLabel=m[1]+(' · Build '+build[1] if build else ''),versionNumber=m[1],sourceBuild=build[1] if build else None,annotations=text[m.end():].strip() or None,displayProvenance='parsed_source_label')
    return result
