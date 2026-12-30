"""Asset labels and dated evidence; never infer runtime readiness from a version."""
from datetime import date, datetime, timezone
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit
import copy
import json
import re


def numeric(value):
    if not isinstance(value,str) or not re.fullmatch(r"\d{1,4}(?:\.\d{1,4}){1,3}",value):return None
    return [int(x) for x in value.split('.')]


def dated(value, meaning, provenance):
    if not isinstance(value,str) or len(value)>40:return None
    try:
        if re.fullmatch(r"\d{4}",value):
            date.fromisoformat(value+'-01-01');precision='year'
        elif re.fullmatch(r"\d{4}-\d{2}",value):
            date.fromisoformat(value+'-01');precision='month'
        elif re.fullmatch(r"\d{4}-\d{2}-\d{2}",value):
            date.fromisoformat(value);precision='day'
        else:
            parsed=datetime.fromisoformat(value.replace('Z','+00:00'))
            if parsed.tzinfo is None:return None
            value=parsed.astimezone(timezone.utc).isoformat(timespec='seconds');precision='second'
    except ValueError:return None
    return {'value':value,'precision':precision,'meaning':meaning,'provenance':provenance,'payloadVerified':False}


@lru_cache(maxsize=1)
def _supplements():
    return json.loads(Path(__file__).with_name('system_asset_version_dates.json').read_text())


def _digest(item):
    return next((h['value'] for h in item.get('fileHashes',[]) if h.get('algorithm')=='sha256' and h.get('scope')=='archive'),None)


def catalog_declarations(entry):
    """Extract explicit DAT labels, never a filename heuristic or byte inspection."""
    result=[]
    if not isinstance(entry,dict):return result
    provenance=entry.get('provenance') or {}
    if not isinstance(provenance,dict):return result
    for catalog,record in list(provenance.items())[:8]:
        if not isinstance(record,dict):continue
        text=record.get('description') or record.get('name')
        if not isinstance(text,str):continue
        text=text[:1000]
        versions=set(re.findall(r'\bv(\d{1,4}(?:\.\d{1,4}){1,3}[a-z]?)\b',text,re.I))
        dates=set(re.findall(r'\((\d{4}(?:-\d{2}(?:-\d{2})?)?)\)',text))
        dates={d for d in dates if dated(d,'dat_catalogued_date_release_or_build_unspecified','dat_catalog')}
        if len(versions)>1 or len(dates)>1:continue
        if not versions and not dates:continue
        result.append({'sha256':entry.get('sha256'),'sizeBytes':entry.get('size'),
            'version':next(iter(versions),None),'catalogDate':next(iter(dates),None),
            'catalog':str(catalog)[:80],'description':text,'sourcePath':str(entry.get('path') or '')[:400]})
    return result


def catalog_evidence(item):
    values={h.get('value') for h in item.get('fileHashes',[]) if h.get('algorithm')=='sha256' and h.get('scope')=='file'}
    if len(values)!=1 or type(item.get('sizeBytes')) is not int:return []
    sha=next(iter(values));stored=_supplements().get('biosBySha256',{}).get(sha,[])
    incoming=item.get('assetCatalogDeclarations',[])
    if not isinstance(incoming,list):incoming=[]
    result=[]
    for row in (incoming+stored)[:16]:
        if not isinstance(row,dict) or row.get('sha256')!=sha or row.get('sizeBytes')!=item['sizeBytes']:continue
        if row.get('version') is not None and (not isinstance(row['version'],str) or not re.fullmatch(r'\d{1,4}(?:\.\d{1,4}){1,3}[a-z]?',row['version'],re.I)):continue
        if row.get('catalogDate') is not None and not dated(row['catalogDate'],'dat_catalogued_date_release_or_build_unspecified','dat_catalog'):continue
        if row not in result:result.append(copy.deepcopy(row))
    return result


def metadata(item):
    kind=item.get('contentType');platform=item.get('platform');label=item.get('version')
    label=label if isinstance(label,str) and 0<len(label)<=80 else None
    origin='source_version_field' if label else None;scheme='numeric_components' if numeric(label) else 'opaque' if label else None
    dates={};model=None;region=None;romver=None
    if not label and kind=='bios':
        declared=re.match(r'^(?:[A-Za-z0-9+_ -]{1,40} )?BIOS\s+v?(\d{1,3}\.\d{1,3}(?:\.\d{1,3})?[a-z]?)\b',str(item.get('note') or '')[:4000],re.I)
        if declared:
            label=declared[1];scheme='numeric_components' if numeric(label) else 'opaque';origin='explicit_source_bios_version_declaration'
    if platform=='ps2' and kind=='bios':
        matches=set(re.findall(r"\bROMVER\s+([0-9]{4}[A-Z]{2}[0-9]{8})\b",str(item.get('note') or '')[:4000]))
        if len(matches)==1:
            token=next(iter(matches));build=dated(token[6:10]+'-'+token[10:12]+'-'+token[12:14],'bios_build_date','source_romver_declaration')
            if build:
                romver=token;label=str(int(token[:2]))+'.'+token[2:4];scheme='ps2_romver';origin='source_romver_declaration'
                dates['buildDate']=build
                region={'J':'Japan','A':'USA','E':'Europe','H':'Asia','C':'China','T':'Development','X':'Test','P':'Free'}.get(token[4])
        m=re.search(r"\bSCPH[-_]?(\d{4,5})(?=[_.\s-]|$)",str(item.get('expectedPath') or ''),re.I)
        if m:model='SCPH-'+m[1]
    evidence=catalog_evidence(item) if kind in {'bios','firmware'} else []
    labels={row['version'] for row in evidence if row.get('version')}
    catalog_dates={row['catalogDate'] for row in evidence if row.get('catalogDate')}
    if not label and len(labels)==1:
        label=next(iter(labels));scheme='numeric_components' if numeric(label) else 'opaque';origin='hash_and_size_matched_dat_declaration'
    if len(catalog_dates)==1:
        value=dated(next(iter(catalog_dates)),'dat_catalogued_date_release_or_build_unspecified','hash_and_size_matched_dat_declaration')
        if value:dates['catalogDate']=value
    is_keys=kind=='decryption_keys'
    if is_keys and label:scheme='key_bundle_label'
    conflict=bool(item.get('versionConflict') or any(r.get('versionConflict') for r in item.get('referenceDownloads',[]) if isinstance(r,dict)))
    conflict=conflict or len(labels)>1 or bool(label and labels and label not in labels)
    for field,meaning in [('releasedAt','asset_release_date'),('buildDate','asset_build_date'),('sourcePublishedAt','source_publication_date'),('sourceUpdatedAt','source_metadata_update'),('fileUploadedAt','source_file_upload_date'),('sourceUploadMonth','source_upload_directory_month'),('profiledAt','emulator_profile_observation_date')]:
        value=dated(item.get(field),meaning,'source_metadata' if field not in {'metadataCheckedAt','profiledAt'} else field)
        if value:dates[field]=value
    # Pinned enrichment is joined by BOTH requirement identity and archive SHA.
    supplement=_supplements().get('items',{}).get(item.get('id'),{})
    if supplement.get('sha256') and supplement['sha256']==_digest(item):
        for key in ('sourcePublishedAt','sourceUpdatedAt','fileUploadedAt'):
            value=dated(supplement.get(key),key,'github_release_api')
            if value and key not in dates:dates[key]=value
    scope=(kind or 'unknown')+':'+str(platform)
    if platform=='ps2' and kind=='bios':scope+=':'+str(region or 'unknown_region')
    version={'label':label,'scheme':scheme,'components':numeric(label) if scheme in {'numeric_components','ps2_romver'} else None,
             'comparisonScope':scope,'provenance':origin,'payloadVerified':False,'conflict':conflict,
             'isEmulatorVersion':False,'romver':romver,'consoleModel':model,'region':region,
             'keyGeneration':None,'keyGenerationVerified':False,
             'keyBundleLabelDoesNotProveGeneration':is_keys,'clientInspectionRequired':True}
    return {'systemAssetVersionContractVersion':1,'assetVersion':version,'assetDates':dates,
            'versionCompatibilityVerified':False,'assetCatalogEvidence':evidence,'assetCatalogDatesAmbiguous':len(catalog_dates)>1}


_KEYS_RULE={'rule':'keys_cover_firmware_of_same_or_older_major','verified':False,
            'basis':'ROMDeck GSH-ROM-20261122-88: firmware 23.5.0 with keys from a 22.5.0 archive stops on LibHac MissingKeyException; firmware 22.5.0 starts'}


def _file_version(name):
    m=re.search(r'(?i)v?(\d{1,2}\.\d{1,2}\.\d{1,2})(?=\D*$)',str(name or '').rsplit('/',1)[-1])
    return m[1] if m and numeric(m[1]) else None


def switch_key_coverage(item):
    """0.1.366 (ROMDeck GSH-ROM-88): what a Switch key bundle really is, and which firmware
    a key bundle must come from. Labels of the source page are kept as sourceTitle /
    declaredVersion; the version read from the archive file names is the one given."""
    if item.get('platform')!='switch':return
    kind=item.get('contentType')
    if kind=='firmware':
        parts=numeric(item.get('version') or (item.get('assetVersion') or {}).get('label'))
        if parts:item['keysRequirement']={'minimumKeysVersion':f'{parts[0]}.0.0','minimumKeysMajor':parts[0],**_KEYS_RULE}
        return
    if kind!='decryption_keys':return
    names=[item.get('downloadUrl')]+[r.get('filename') or r.get('url') for r in item.get('referenceDownloads',[]) if isinstance(r,dict)]
    versions=sorted({v for v in map(_file_version,names) if v},key=numeric,reverse=True)
    if not versions:return
    served=_file_version(item.get('downloadUrl'))
    newest=served or versions[0]
    item['keysArchiveVersion']=newest;item['keysArchiveVersions']=versions[:32]
    item['keysArchiveVersionSource']='direct_download_file_name' if served else 'reference_file_names'
    major=numeric(newest)[0]
    item['firmwareCoverage']={'maximumFirmwareMajor':major,'maximumFirmwareVersion':f'{major}.x',**_KEYS_RULE}
    declared=str(item.get('declaredVersion') or item.get('version') or '')
    if declared and declared!=newest:
        title=str(item.get('title') or '')
        item.setdefault('sourceTitle',title)
        if declared in title:item['title']=title.replace(declared,newest)
        item['version']=newest
        item['versionLabelCorrection']={'declaredBySource':declared,'readFromArchive':newest,'reason':'source_label_differs_from_archive_file_name'}


def annotate(item):
    item.update(metadata(item))
    switch_key_coverage(item)
    refs=item.get('referenceDownloads',[])
    for ref in refs:
        if not isinstance(ref,dict):continue
        month=re.search(r'/wp-content/uploads/(\d{4})/(\d{2})/',str(ref.get('url','')))
        ref.update(metadata({'contentType':item.get('contentType'),'platform':item.get('platform'),
            'version':ref.get('filenameVersion'),'versionConflict':ref.get('versionConflict'),
            'sourceUploadMonth':month[1]+'-'+month[2] if month else None}))
    return item


def game_constraints(extra, platform, page_url=None):
    """Only explicit, bounded, source-attributed declarations. No title/date guessing."""
    rows=extra.get('system_requirements',[]) if isinstance(extra,dict) else []
    if not isinstance(rows,list):return []
    result=[]
    for row in rows[:16]:
        if not isinstance(row,dict) or row.get('contentType') not in {'bios','firmware','decryption_keys'}:continue
        provenance=row.get('provenance')
        if not isinstance(provenance,dict) or not isinstance(provenance.get('url'),str):continue
        try:
            url=urlsplit(provenance['url']);page=urlsplit(page_url or '')
            if url.scheme!='https' or not url.hostname or url.username or url.password or (page.hostname and url.hostname!=page.hostname):continue
        except ValueError:continue
        values={}
        for key in ('minimumVersion','maximumVersion','exactVersion'):
            if numeric(row.get(key)):values[key]=row[key]
        generation=row.get('minimumKeyGeneration')
        if row['contentType']=='decryption_keys' and type(generation) is int and 0<=generation<=255:values['minimumKeyGeneration']=generation
        if not values:continue
        result.append({'platform':platform,'contentType':row['contentType'],**values,
            'scope':'selected_release','provenance':{'url':provenance['url'][:1000],'field':str(provenance.get('field') or 'system_requirements')[:128]},
            'verification':'source_declared','payloadVerified':False})
    return result


def source_fields(fields, page):
    """Recognize explicit detail-table labels; a bare 'Firmware' is ambiguous."""
    rows=[]
    for field in ('minimum firmware','required firmware','minimum firmware version','required firmware version'):
        raw=fields.get(field,'');match=re.fullmatch(r'\s*(?:>=\s*|v)?(\d{1,4}(?:\.\d{1,4}){1,3})\s*\+?\s*',raw,re.I)
        if match:rows.append({'contentType':'firmware','minimumVersion':match[1],'provenance':{'url':page,'field':field}})
    return rows


def version_match(item, constraints):
    applicable=[r for r in constraints if r.get('platform')==item.get('platform') and r.get('contentType')==item.get('contentType')]
    if not applicable:return {'status':'unknown','reason':'game_version_requirement_not_documented','runtimeCompatibilityVerified':False}
    version=item.get('assetVersion') or {};parts=version.get('components');checks=[]
    for rule in applicable:
        if 'minimumKeyGeneration' in rule:
            checks.append(None)  # Bundle version is never an inspected key generation.
        for key in ('minimumVersion','maximumVersion','exactVersion'):
            wanted=numeric(rule.get(key))
            if not wanted:continue
            if not parts or version.get('conflict'):checks.append(None);continue
            count=max(len(parts),len(wanted));a=parts+[0]*(count-len(parts));b=wanted+[0]*(count-len(wanted))
            checks.append(a>=b if key=='minimumVersion' else a<=b if key=='maximumVersion' else a==b)
    return {'status':'metadata_mismatch' if False in checks else 'unknown' if not checks or None in checks else 'metadata_match',
            'reason':'explicit_source_requirement_comparison','runtimeCompatibilityVerified':False,'clientInspectionRequired':True}


def game_version_contract(constraints):
    return {'contractVersion':1,'requirements':copy.deepcopy(constraints),
            'status':'source_declarations_available' if constraints else 'unknown',
            'missingRequirementMeaning':'not_documented_not_no_requirement',
            'gameUpdateMayChangeRequirements':True,'gameReleaseDateIsNotFirmwareRequirement':True,
            'keyBundleLabelDoesNotProveGeneration':True,'selectionPolicy':'preserve_compatible_installed_then_explicit_choice',
            'neverReplaceInstalledWithoutConsent':True,'clientContentMetadataInspectionRequired':True,
            'clientInspection':{'source':'selected_game_and_selected_update_metadata','fields':['minimumFirmwareVersion','minimumKeyGeneration','contentVersion','titleId','region'],
                                'mustCompareEmulatorSupportedVersions':True,'keyValuesMayBeTransmitted':False,
                                'unknownRequirementDoesNotDenyProviderAuthorization':True},
            'runtimeCompatibilityVerified':False}
