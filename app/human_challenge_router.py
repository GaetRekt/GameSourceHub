"""Private session material uses headers/bodies, never path or query parameters."""
from fastapi import APIRouter,Body,Request
from fastapi.responses import JSONResponse
from app.services import human_challenge as human
from app.services.discovery_errors import SelectionContextMismatch
router=APIRouter()


def _reply(request,action,payload=None):
    headers={'Cache-Control':'private, no-store','Vary':'Authorization, X-GSH-Client-Instance',
             'Pragma':'no-cache','X-Content-Type-Options':'nosniff'}
    try:
        if request.query_params:raise human.ChallengeError('human_query_parameters_forbidden',400)
        device=request.headers.get(human.DEVICE_HEADER,'')
        if action=='start':result=human.start(device,payload)
        else:result=human.access(device,request.headers.get(human.SESSION_HEADER,''),
                                request.headers.get(human.LEASE_HEADER,''),action,payload)
        return JSONResponse(result,headers=headers)
    except human.ChallengeError as exc:
        body={'code':exc.code,'retryable':exc.status in (429,503),'downloadReady':False}
        # Additive public facts named by the error (never addresses or private state).
        for key,value in (exc.detail or {}).items():
            if key not in body and value is not None:body[key]=value
        return JSONResponse(body,status_code=exc.status,headers=headers)
    except SelectionContextMismatch as exc:
        return JSONResponse({'code':exc.code,'refreshRequired':True,'downloadReady':False},status_code=409,headers=headers)
    except KeyError:
        return JSONResponse({'code':'release_not_found','downloadReady':False},status_code=404,headers=headers)
    except ValueError:
        return JSONResponse({'code':'invalid_human_context','retryable':False,'downloadReady':False},status_code=400,headers=headers)
    except (RuntimeError,OSError):
        return JSONResponse({'code':'human_service_unavailable','retryable':True,'downloadReady':False},status_code=503,headers=headers)

@router.post(human.ROOT+'/start')
def start(request:Request,payload:dict=Body(...)):return _reply(request,'start',payload)
@router.post(human.ROOT+'/frame')
def frame(request:Request):return _reply(request,'frame')
@router.post(human.ROOT+'/input')
def input_action(request:Request,payload:dict=Body(...)):return _reply(request,'input',payload)
@router.post(human.ROOT+'/resume')
def resume(request:Request):return _reply(request,'resume')
@router.post(human.ROOT+'/cancel')
def cancel(request:Request):return _reply(request,'cancel')
