"""Separate, read-only selection of ROM updates and DLC."""
from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse

from app.services import rom_supplements as supplements
from app.services.discovery_errors import SelectionContextMismatch

router=APIRouter()


def _reply(function, **kwargs):
    from app.main import _STORE_DOWNLOAD_SLOTS
    headers={'Cache-Control':'private, no-store','Vary':'Authorization'}
    if not _STORE_DOWNLOAD_SLOTS.acquire(blocking=False):
        return JSONResponse({'code':'rate_limited','retryable':True,'retry_after':2},status_code=429,
            headers={**headers,'Retry-After':'2'})
    try:
        return JSONResponse(function(**kwargs),headers=headers)
    except SelectionContextMismatch as exc:
        return JSONResponse({'code':exc.code,'refreshRequired':True,'retryable':False},status_code=409,headers=headers)
    except KeyError:
        return JSONResponse({'code':'release_or_supplement_not_found','retryable':False},status_code=404,headers=headers)
    except RuntimeError as exc:
        if str(exc) not in {'rom_index_preparing','catalog_index_preparing','discovery_index_preparing'}:raise
        return JSONResponse({'code':'index_preparing','retryable':True,'retry_after':2},status_code=503,
            headers={**headers,'Retry-After':'2'})
    finally:
        _STORE_DOWNLOAD_SLOTS.release()


@router.get('/api/rom-discovery/releases/{release_id}/supplements')
def list_supplements(release_id: str, canonical_game_id: str=Query('',max_length=128),
                     catalog_revision: str=Query('',max_length=24,pattern='^(|[a-f0-9]{24})$'),
                     source: str=Query('',max_length=96),kind: str=Query('all',pattern='^(all|update|dlc)$'),
                     limit: int=Query(24,ge=1,le=60),offset: int=Query(0,ge=0,le=200000)):
    return _reply(supplements.list_release,release_id=release_id,canonical_game_id=canonical_game_id,
        catalog_revision=catalog_revision,source=source,kind=kind,limit=limit,offset=offset)


@router.get('/api/rom-discovery/games/{canonical_game_id}/supplements')
def list_game_supplements(canonical_game_id: str, catalog_revision: str=Query('',max_length=24,pattern='^(|[a-f0-9]{24})$'),
                          source: str=Query('',max_length=96),kind: str=Query('all',pattern='^(all|update|dlc)$'),
                          limit: int=Query(24,ge=1,le=60),offset: int=Query(0,ge=0,le=200000)):
    return _reply(supplements.list_game,canonical_game_id=canonical_game_id,catalog_revision=catalog_revision,
        source=source,kind=kind,limit=limit,offset=offset)


@router.get('/api/rom-store-downloads/releases/{release_id}/supplements/{supplement_id}')
def supplement_download(release_id: str,supplement_id: str,
                        canonical_game_id: str=Query(...,min_length=1,max_length=128),
                        catalog_revision: str=Query(...,min_length=24,max_length=24,pattern='^[a-f0-9]{24}$'),
                        source: str=Query('',max_length=96)):
    return _reply(supplements.download_unit,release_id=release_id,supplement_id=supplement_id,
        canonical_game_id=canonical_game_id,catalog_revision=catalog_revision,source=source)
