"""Private administration endpoints; deliberately outside public Discovery paths."""
from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse
from app.services import rom_identity as identity
router=APIRouter(prefix='/api/rom-identity',tags=['rom-identity'])
_HEADERS={'Cache-Control':'private, no-store','Vary':'Authorization'}

@router.get('/status')
def status():return JSONResponse(identity.status(),headers=_HEADERS)

@router.get('/games')
def review(q:str=Query('',max_length=150),platform:str=Query('',max_length=96),
           match_status:str=Query('unmatched',pattern='^(all|unmatched|matched|pending|ambiguous|unsupported)$'),
           limit:int=Query(24,ge=1,le=60),offset:int=Query(0,ge=0,le=200000)):
    return JSONResponse(identity.review(q=q,platform=platform,match_status=match_status,limit=limit,offset=offset),headers=_HEADERS)

@router.post('/refresh')
def refresh(platform:str=Query('',max_length=96),max_requests:int=Query(500,ge=1,le=500),force:bool=False):
    try:return JSONResponse(identity.request_refresh(platform=platform,max_requests=max_requests,force=force),status_code=202,headers=_HEADERS)
    except ValueError:return JSONResponse({'code':'unsupported_platform','detail':'Console non prise en charge.'},status_code=400,headers=_HEADERS)
    except RuntimeError as exc:
        code=str(exc) if str(exc) in {'rom_identity_busy','catalog_job_busy','igdb_not_configured','igdb_auth_unavailable'} else 'enrichment_unavailable'
        return JSONResponse({'code':code,'detail':'Enrichissement occupé ou IGDB non disponible.'},status_code=409 if code.endswith('busy') else 503,headers=_HEADERS)

@router.post('/cancel')
def cancel():return JSONResponse(identity.cancel(),headers=_HEADERS)


# 0.1.387 (ROMDeck GSH-ROM-20261128-100): Wikipedia introductions per language via Wikidata.
@router.get('/descriptions/status')
def descriptions_status():
    from app.services import rom_descriptions
    return JSONResponse(rom_descriptions.status(),headers=_HEADERS)

@router.post('/descriptions/refresh')
def descriptions_refresh(max_requests:int=Query(4000,ge=1,le=20000)):
    from app.services import rom_descriptions
    try:return JSONResponse(rom_descriptions.request_refresh(max_requests=max_requests),status_code=202,headers=_HEADERS)
    except RuntimeError:return JSONResponse({'code':'rom_descriptions_busy','detail':'Collecte des descriptions déjà en cours.'},status_code=409,headers=_HEADERS)

@router.post('/descriptions/cancel')
def descriptions_cancel():
    from app.services import rom_descriptions
    return JSONResponse(rom_descriptions.cancel(),headers=_HEADERS)


# 0.1.405 (ROMDeck GSH-ROM-20261129-101): public links of matched games, from IGDB.
@router.get('/links/status')
def links_status():
    from app.services import rom_links
    return JSONResponse(rom_links.status(),headers=_HEADERS)

@router.post('/links/refresh')
def links_refresh(max_requests:int=Query(400,ge=1,le=2000)):
    from app.services import rom_links
    try:return JSONResponse(rom_links.request_refresh(max_requests=max_requests),status_code=202,headers=_HEADERS)
    except RuntimeError:return JSONResponse({'code':'rom_links_busy','detail':'Collecte des liens déjà en cours.'},status_code=409,headers=_HEADERS)

@router.post('/links/cancel')
def links_cancel():
    from app.services import rom_links
    return JSONResponse(rom_links.cancel(),headers=_HEADERS)
