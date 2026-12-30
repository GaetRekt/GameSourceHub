"""Explicit per-artifact metadata inspection; no arbitrary URL/proxy endpoint."""
from fastapi import APIRouter,Query
from fastapi.responses import JSONResponse
from app.services import rom_discovery as rom,rom_payload_inspection as inspect
from app.services.discovery_errors import SelectionContextMismatch

router=APIRouter()
_HEADERS={'Cache-Control':'private, no-store','Vary':'Authorization'}


@router.get('/api/rom-store-downloads/releases/{release_id}/artifacts/{artifact_id}/inspection')
def inspection(release_id:str,artifact_id:str,canonical_game_id:str=Query(...,min_length=1,max_length=128),
               catalog_revision:str=Query(...,min_length=1,max_length=24),source:str=Query('',max_length=96)):
    try:
        unit=rom.download_release(release_id,canonical_game_id=canonical_game_id,catalog_revision=catalog_revision,source=source)
        selected=[a for a in unit['artifacts'] if a.get('artifact_id')==artifact_id]
        if len(selected)!=1:
            return JSONResponse({'code':'artifact_not_found_or_ambiguous','retryable':False},status_code=409,headers=_HEADERS)
        data=inspect.inspect_for_client(selected[0])
        result={'contractVersion':1,'releaseId':release_id,'artifactId':artifact_id,
                'canonicalGameId':unit['canonical_game_id'],'catalogRevision':unit['catalogRevision'],
                'inspection':data,'payloadVerified':False,'startsPayloadDownload':False}
        from app.services.rom_arcade_conformance import evaluate as romset_conformance
        conformance=romset_conformance(selected[0],unit.get('platform') or '',data.get('members') if data.get('kind')=='zip_directory' else None)
        if conformance and conformance.get('status')=='not_inspected':
            # 0.1.364 (ROMDeck GSH-ROM-85): a slow host times out; the kept directory read answers.
            kept=(selected[0].get('romsetConformance') or {})
            if kept.get('directorySource')=='stored_directory_read':conformance=kept
        if conformance:result['romsetConformance']=conformance
        if data.get('kind') in {'zip_directory','7z_directory'}:
            from app.services.rom_archive_members import preferred_member,media_consistency
            chosen=preferred_member(data.get('members'))
            if chosen:result['preferredMember']=chosen
            consistency=media_consistency(unit.get('platform') or '',data.get('members'))
            if consistency:result['mediaConsistency']=consistency
        from app.services.rom_archive_members import cartridge_header
        header=cartridge_header(unit.get('platform') or '',data.get('members') if data.get('kind') in {'zip_directory','7z_directory'} else None,
                                size=selected[0].get('size_bytes'))
        if data.get('kind')=='atari7800_rom':header={**(header or {}),'headered':True,'verification':'file_magic'}
        if header:result['cartridgeHeader']=header
        if data['kind']=='inspection_pending':
            return JSONResponse(result,status_code=202,headers={**_HEADERS,'Retry-After':str(data['retryAfterSeconds'])})
        return JSONResponse(result,status_code=429 if data['kind']=='inspection_busy' else 200,headers=_HEADERS)
    except SelectionContextMismatch as e:
        return JSONResponse({'code':e.code,'refreshRequired':True,'retryable':False},status_code=409,headers=_HEADERS)
    except KeyError:
        return JSONResponse({'code':'release_not_found','retryable':False},status_code=404,headers=_HEADERS)
    except ValueError:
        return JSONResponse({'code':'unsupported_download_address','retryable':False},status_code=409,headers=_HEADERS)
    except RuntimeError:
        return JSONResponse({'code':'index_preparing','retryable':True},status_code=503,headers=_HEADERS)


@router.get('/api/rom-discovery/arcade-directories')
def arcade_directories_status():
    from app.services.rom_arcade_directories import status
    return JSONResponse(status(),headers=_HEADERS)


@router.post('/api/rom-discovery/arcade-directories/refresh')
def arcade_directories_refresh(limit:int=Query(0,ge=0,le=100000),force:bool=False):
    from app.services.rom_arcade_directories import start
    return JSONResponse(start(limit=limit or None,force=force),status_code=202,headers=_HEADERS)
