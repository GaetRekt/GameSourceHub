"""Read-only ROM prerequisites and explicit administrative metadata refresh."""
import hashlib
import json
import os
import uuid
import logging

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
import requests

from app.services import rom_system_assets as system

router = APIRouter()


def _response(request, payload):
    wire = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode()
    etag = '"' + hashlib.sha256(wire).hexdigest()[:32] + '"'
    scope = 'public' if os.getenv('GSH_PUBLIC_DISCOVERY', '').strip().lower() in {'1', 'true', 'yes', 'on'} else 'private'
    headers = {'ETag': etag, 'Cache-Control': scope + ', max-age=30', 'Vary': 'Authorization', 'X-GSH-Discovery-Schema': system.SCHEMA}
    validators = {v.strip().removeprefix('W/') for v in request.headers.get('if-none-match', '').split(',')}
    return Response(status_code=304, headers=headers) if etag in validators or '*' in validators else Response(wire, media_type='application/json', headers=headers)


def _unavailable():
    from app.services.api_diagnostics import current_trace
    trace=current_trace.get() or uuid.uuid4().hex
    logging.getLogger(__name__).warning('system_metadata_unavailable trace_id=%s',trace)
    return JSONResponse({'code':'system_metadata_unavailable','retryable':True,'retry_after':5,
                         'traceId':trace,'detail':'Métadonnées système temporairement indisponibles.'},
                        status_code=503,headers={'Cache-Control':'private, no-store','Retry-After':'5','X-GSH-Trace-Id':trace,'Vary':'Authorization'})


@router.get('/api/rom-discovery/system-sources')
def sources(request: Request):
    try:return _response(request, system.sources())
    except (OSError, ValueError, RuntimeError):return _unavailable()


@router.get('/api/rom-discovery/system-assets/{requirement_id}')
def requirement_detail(requirement_id: str, request: Request):
    # 0.1.307 (GSH-ROM-55): every requirement cited by a game preflight is readable by ID,
    # without paging through 2 400 Amiga references.
    if not requirement_id.startswith('sys:') or len(requirement_id) > 64:
        raise HTTPException(404, 'Exigence système inconnue', headers={'Cache-Control': 'no-store'})
    try:
        payload = system.requirement_detail(requirement_id)
    except KeyError:
        return JSONResponse({'detail': 'Exigence système absente de cette révision', 'code': 'system_requirement_not_found',
                             'retryable': False, 'requirementId': requirement_id}, status_code=404, headers={'Cache-Control': 'no-store'})
    except (OSError, ValueError, RuntimeError):return _unavailable()
    return _response(request, payload)


@router.get('/api/rom-discovery/system-assets')
def requirements(request: Request, platform: str = Query('', max_length=96),
                 emulator: str = Query('', max_length=96), source_id: str = Query('', max_length=96),
                 q: str = Query('', max_length=150), content_type: str = Query('', pattern='^(|bios|firmware|support_files|decryption_keys|utility)$'),
                 limit: int = Query(24, ge=1, le=60), offset: int = Query(0, ge=0, le=200000),
                 adapter_id: str = Query('', max_length=96), ids: str = Query('', max_length=2048)):
    try:
        # 0.1.306: adapter_id accepted as in preflights (ROMDeck GSH-ROM-54); emulator wins if both.
        # 0.1.307: ids= resolves requirement IDs cited by a game preflight (GSH-ROM-55).
        wanted = [x.strip() for x in ids.split(',') if x.strip()][:60]
        if wanted:
            payload = system.requirements_by_ids(wanted)
        else:
            payload = system.requirements(platform, emulator or adapter_id, source_id, q, content_type, limit, offset)
    except KeyError:
        raise HTTPException(404, 'Source système inconnue', headers={'Cache-Control': 'no-store'}) from None
    except (OSError, ValueError, RuntimeError):return _unavailable()
    return _response(request, payload)


@router.get('/api/rom-store-downloads/system-assets/{requirement_id}')
def download_unit(requirement_id: str, system_revision: str = Query('', max_length=128),
                  platform: str = Query('', max_length=96), emulator: str = Query('', max_length=96),
                  source_id: str = Query('', max_length=96), candidate_id: str = Query('', max_length=96),
                  emulator_version: str = Query('', max_length=80), adapter_id: str = Query('', max_length=96),
                  packaging: str = Query('', max_length=40)):
    from app.services import rom_system_acquisition as acquire
    headers = {'Cache-Control': 'private, no-store', 'Vary': 'Authorization'}
    try:
        return JSONResponse(acquire.download_unit(requirement_id, system_revision, platform, emulator, source_id, candidate_id,emulator_version=emulator_version,adapter_id=adapter_id,packaging=packaging), headers=headers)
    except acquire.ContextMismatch as exc:
        payload=acquire.refusal(exc.code,requirement_id,exc.revision)
        if exc.code=='system_acquisition_unavailable':
            # Reuse all context checks, including revision. A missing remote file
            # must not conceal an emulator mismatch or authorize another profile.
            checked=system_import_contract(requirement_id,platform,emulator,emulator_version,
                                           adapter_id,packaging,system_revision or exc.revision or '')
            if checked.status_code!=200:
                # The acquisition refusal is authoritative if a requirement was
                # removed between reads. Never attach recovery from another row.
                if checked.status_code==404:return JSONResponse(payload,status_code=409,headers=headers)
                return checked
            contract=json.loads(checked.body)
            from app.services.rom_emulator_contracts import local_import_preparation
            preparation=local_import_preparation(contract)
            payload.update(platform=contract['platform'],emulator=contract['emulator'],
                requestedEmulator=contract['emulator'],requirementSourceId=contract['provenance']['sourceId'],
                candidates=[],candidateCount=0,importContract=contract,preparation=preparation,
                clientImportAuthorized=preparation['clientImportAuthorized'],
                supportsSystemAssetInstall=preparation['clientImportAuthorized'],
                installSupportMeaning='client_local_import_requires_adapter_and_validation',
                automaticInstallSupported=False,installationAllowed=False,startsDownloads=False)
            if contract.get('acquisitionArchiveReferencesPath'):
                payload.update(acquisitionArchiveReferencesPath=contract['acquisitionArchiveReferencesPath'],
                    referenceArchiveInspectionAvailable=True,referenceArchivesAreVerifiedKeyFiles=False)
        return JSONResponse(payload,status_code=409,headers={**headers,'X-GSH-Error-Code':exc.code})
    except KeyError:
        return JSONResponse({'code': 'system_requirement_not_found', 'retryable': False}, status_code=404, headers=headers)


@router.post('/api/rom-system-assets/sources/{source_id}/refresh')
def refresh(source_id: str):
    headers = {'Cache-Control': 'private, no-store', 'Vary': 'Authorization'}
    try:
        return JSONResponse(system.refresh(source_id), headers=headers)
    except KeyError:
        raise HTTPException(404, 'Source système inconnue', headers=headers) from None
    except RuntimeError:
        return JSONResponse({'code': 'system_metadata_busy', 'retryable': True}, status_code=429, headers={**headers, 'Retry-After': '5'})
    except (requests.RequestException, OSError, ValueError):
        return JSONResponse({'code': 'system_metadata_unavailable', 'retryable': True,
                             'detail': 'Métadonnées indisponibles ; le dernier état valide est conservé.',
                             'snapshotPreserved': True}, status_code=502, headers=headers)


@router.get('/api/rom-discovery/system-emulators')
def emulator_coverage(request: Request, platform: str=Query('',max_length=96),emulator: str=Query('',max_length=96),
                      q: str=Query('',max_length=150),limit: int=Query(24,ge=1,le=60),offset: int=Query(0,ge=0,le=10000)):
    from app.services.rom_emulator_contracts import coverage
    try:return _response(request,coverage(platform,emulator,q,limit,offset))
    except (OSError,ValueError,RuntimeError):return _unavailable()


@router.get('/api/rom-discovery/platform-coverage')
def platform_coverage(request: Request, limit: int=Query(200,ge=1,le=200), offset: int=Query(0,ge=0,le=10000)):
    # 0.1.428 (ROMDeck GSH-ROM-20261202-102): coverage and limits of every catalogue platform.
    from app.services.emulator_system_platforms import platform_coverage as build
    try:return _response(request,build(limit=limit,offset=offset))
    except (OSError,ValueError,RuntimeError,KeyError):return _unavailable()


@router.get('/api/rom-discovery/system-assets/{requirement_id}/import-contract')
def system_import_contract(requirement_id: str, platform: str=Query('',max_length=96),emulator: str=Query('',max_length=96),
                           emulator_version: str=Query('',max_length=128),adapter_id: str=Query('',max_length=96),
                           packaging: str=Query('',max_length=40),system_revision: str=Query('',max_length=128)):
    from app.services.rom_context_vocabulary import emulator_id,packaging_id,PACKAGING,known_emulators
    from app.services.rom_emulator_contracts import import_contract
    from app.services.rom_system_acquisition import refusal
    headers={'Cache-Control':'private, no-store','Vary':'Authorization'}
    try:
        try:item,revision=system.requirement_by_id(requirement_id)
        except KeyError:return JSONResponse({'code':'system_requirement_not_found','retryable':False},status_code=404,headers=headers)
        page={'systemCatalogRevision':revision}
        if any(any(ord(c)<32 or ord(c)==127 for c in v) for v in (emulator_version,adapter_id,packaging,emulator)):
            return JSONResponse({'code':'invalid_system_context','retryable':False},status_code=400,headers=headers)
        code=None;emulator=emulator_id(emulator);packaging=packaging_id(packaging)
        if system_revision and system_revision!=page['systemCatalogRevision']:code='system_catalog_revision_mismatch'
        elif platform and platform!=item['platform']:code='system_platform_mismatch'
        elif emulator and emulator.removeprefix('libretro:') not in known_emulators():code='system_emulator_context_unknown'
        elif emulator and not system.emulator_matches(item,emulator,for_context=True):code='system_emulator_mismatch'
        elif packaging and packaging not in PACKAGING:code='system_packaging_context_unknown'
        if code:return JSONResponse(refusal(code,requirement_id,page['systemCatalogRevision']),status_code=409,headers=headers)
        result=import_contract(item,emulator=emulator,emulator_version=emulator_version,adapter_id=adapter_id,packaging=packaging)
        result['systemCatalogRevision']=page['systemCatalogRevision']
        if result.get('acquisitionArchiveReferencesPath'):
            from urllib.parse import urlencode
            result['acquisitionArchiveReferencesPath']+='?'+urlencode({k:v for k,v in {'platform':item['platform'],
                'emulator':emulator or item['emulator'],'emulator_version':emulator_version,'adapter_id':adapter_id,
                'packaging':packaging,'system_revision':revision}.items() if v})
        return JSONResponse(result,headers=headers)
    except (OSError,ValueError,RuntimeError):return _unavailable()


@router.get('/api/rom-discovery/system-assets/{requirement_id}/acquisition-references')
def system_acquisition_references(requirement_id: str, platform: str=Query('',max_length=96),emulator: str=Query('',max_length=96),
                                  emulator_version: str=Query('',max_length=128),adapter_id: str=Query('',max_length=96),
                                  packaging: str=Query('',max_length=40),system_revision: str=Query('',max_length=128)):
    # Reuse the import route's identity, revision, emulator and packaging checks.
    checked=system_import_contract(requirement_id,platform,emulator,emulator_version,adapter_id,packaging,system_revision)
    if checked.status_code!=200:return checked
    headers={'Cache-Control':'private, no-store','Vary':'Authorization'}
    from app.services.system_acquisition_references import describe
    from app.services.rom_system_acquisition import ContextMismatch,refusal
    try:
        contract=json.loads(checked.body);item,revision=system.requirement_by_id(requirement_id)
        if contract['systemCatalogRevision']!=revision:raise ContextMismatch('system_catalog_revision_mismatch',revision)
        return JSONResponse(describe(item,revision,contract),headers=headers)
    except ContextMismatch as exc:return JSONResponse(refusal(exc.code,requirement_id,exc.revision),status_code=409,headers=headers)
    except KeyError:return JSONResponse({'code':'system_requirement_not_found','retryable':False},status_code=404,headers=headers)
    except (OSError,ValueError,RuntimeError):return _unavailable()
