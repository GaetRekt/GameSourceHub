"""Administrative controls only; never accept an arbitrary network URL."""
from fastapi import APIRouter,Body
from fastapi.responses import JSONResponse
from app.services import link_health as health,link_health_automation as automation,link_reports as reports
router=APIRouter()

@router.get('/api/link-health/status')
def status():return {**health.status(),'running':automation.busy(),'lastError':automation._LAST_ERROR,'revision':health.revision(),'exportsCurrent':health.exports_current(),
    'linkReports':reports.summary(),'schedule':automation.schedule()}

@router.post('/api/link-health/automation')
def enable(payload:dict=Body(...)):
    if set(payload)!={'enabled'} or not isinstance(payload['enabled'],bool):
        return JSONResponse({'code':'invalid_automation_settings'},status_code=400)
    health.enabled(payload['enabled']);return status()

@router.post('/api/link-health/recheck')
def recheck(payload:dict=Body(default={})):
    limit=payload.get('limit',2)
    if set(payload)-{'limit'} or isinstance(limit,bool) or not isinstance(limit,int) or not 1<=limit<=10:
        return JSONResponse({'code':'invalid_recheck_limit'},status_code=400)
    try:return automation.recheck(limit)
    except RuntimeError:return JSONResponse({'code':'link_health_busy','retryable':True},status_code=409)


# 0.1.403: dead links reported by GameDeck and ROMDeck. Only a published link (release and
# link identities) can be reported; the address itself is never accepted from the client.
@router.post('/api/link-reports')
def report(payload:dict=Body(...)):
    status_code,body=reports.submit(payload)
    return JSONResponse(body,status_code=status_code,headers={'Cache-Control':'no-store'})

@router.get('/api/link-reports/{report_id}')
def report_status(report_id:str):
    body=reports.get(report_id)
    if body is None:return JSONResponse({'contractVersion':reports.CONTRACT_VERSION,'code':'link_report_not_found'},status_code=404,headers={'Cache-Control':'no-store'})
    return JSONResponse(body,headers={'Cache-Control':'no-store'})

@router.post('/api/link-reports/process')
def report_process(payload:dict=Body(default={})):
    limit=payload.get('limit',2)
    if set(payload)-{'limit'} or isinstance(limit,bool) or not isinstance(limit,int) or not 1<=limit<=10:
        return JSONResponse({'code':'invalid_process_limit'},status_code=400)
    try:return automation.process_reports(limit)
    except RuntimeError:return JSONResponse({'code':'link_health_busy','retryable':True},status_code=409)
