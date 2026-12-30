"""Provider core catalog, target preflight and content-addressed payloads."""
from fastapi import APIRouter,Query,HTTPException
from fastapi.responses import JSONResponse,FileResponse
from app.services import libretro_components as cores
from app.services import standalone_emulators

router=APIRouter()


@router.get('/api/rom-discovery/core-components')
def catalog(system:str=Query('',max_length=96),architecture:str=Query('',max_length=32),
            limit:int=Query(24,ge=1,le=60),offset:int=Query(0,ge=0,le=1000)):
    return JSONResponse(cores.catalog(system,architecture,limit,offset),headers={'Cache-Control':'private, max-age=30','Vary':'Authorization'})


@router.get('/api/rom-store-downloads/core-components/{component_id}/payload')
def payload(component_id:str):
    try:
        row=cores.item(component_id);path=cores.verified_payload(row)
    except KeyError:raise HTTPException(404,'core_component_not_found') from None
    except FileNotFoundError:raise HTTPException(503,'core_payload_unavailable',headers={'Retry-After':'30','Cache-Control':'no-store'}) from None
    return FileResponse(path,filename=row['archiveFilename'],media_type='application/zip',
        headers={'ETag':'"'+row['archiveSha256']+'"','Cache-Control':'private, max-age=86400, immutable',
                 'X-Content-Type-Options':'nosniff','Vary':'Authorization'})


@router.get('/api/rom-store-downloads/core-components/{component_id}')
def preflight(component_id:str,architecture:str=Query(...,max_length=32),abi:str=Query(...,max_length=32),
              packaging:str=Query(...,max_length=32),system:str=Query('',max_length=96),
              component_revision:str=Query('',max_length=64),glibc_version:str=Query('',max_length=32)):
    headers={'Cache-Control':'private, no-store','Vary':'Authorization'}
    try:return JSONResponse(cores.preflight(component_id,architecture=architecture,abi=abi,packaging=packaging,
        system=system,component_revision=component_revision,glibc_version=glibc_version),headers=headers)
    except KeyError:return JSONResponse({'code':'core_component_not_found','allowed':False},status_code=404,headers=headers)
    except cores.ContextMismatch as e:return JSONResponse({'code':str(e),'allowed':False,'retryable':False},status_code=409,headers=headers)


@router.get('/api/rom-discovery/standalone-emulators')
def standalone(system:str=Query('',max_length=96),architecture:str=Query('',max_length=32)):
    # 0.1.332 (ROMDeck GSH-ROM-75): pinned upstream builds, not hosted by GameSourceHub.
    return JSONResponse(standalone_emulators.catalog(system,architecture),headers={'Cache-Control':'private, max-age=60','Vary':'Authorization'})
