"""Bounded, payload-free correlation for provider API calls (no DB migration)."""
from __future__ import annotations

from contextvars import ContextVar
import hashlib
import asyncio
import itertools
import json
import re
import time
import uuid

from starlette.requests import Request
from starlette.concurrency import run_in_threadpool

from app import __version__
from app.services import client_activity

_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_REVISION = re.compile(r"[a-f0-9]{24}\Z")
_OPERATION = re.compile(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}\Z")
PREFIXES = ('/api/launchers/v1/', '/api/discovery/', '/api/rom-discovery/', '/api/store-downloads/',
            '/api/rom-store-downloads/', '/api/rom-system-assets/', '/api/download-resolver/',
            '/api/runtime-resolver', '/api/gamedeck/public-check')
CONTEXT_KEYS = ('canonical_game_id', 'game_id', 'catalog_revision', 'source_id',
                'client_domain', 'execution_revision', 'artifact_id', 'platform', 'source')
BODY_LIMIT = 8192
CHUNK_LIMIT = 64
current_trace = ContextVar('gsh_api_trace', default=None)


def diagnostic(row):
    """Additive structured view of the existing bounded detail column."""
    try:
        value = json.loads(row.get('detail') or '')
        if isinstance(value, dict) and value.get('v') == 1 and re.fullmatch('[a-f0-9]{32}', value.get('traceId', '')):
            return value
    except (TypeError, ValueError):
        pass
    return None


def encode_diagnostic(value):
    # Leave headroom for the sampler's suppressed counter in the existing500-char
    # detail column. Keep mandatory trace/error/operation fields even in rare cases.
    result=dict(value)
    for optional in ('exceptionType','validationType','clientDomain','selectionHash','catalogRevision'):
        wire=json.dumps(result,separators=(',', ':'))
        if len(wire)<=450:return wire
        result.pop(optional,None)
    return json.dumps(result,separators=(',', ':'))


class ApiDiagnostics:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = str(scope.get('path', ''))
        if scope.get('type') != 'http' or not path.startswith(PREFIXES + ('/api/media/discovery/',)):
            return await self.app(scope, receive, send)
        state = scope.setdefault('state', {})
        trace = uuid.uuid4().hex
        state['gsh_trace_id'] = trace
        trace_token = current_trace.set(trace)
        state['gsh_defer_activity'] = True
        request = Request(scope)
        started = time.perf_counter()
        diag = {'v': 1, 'traceId': trace, 'serverVersion': __version__}
        operation = request.headers.get('x-gsh-operation-id', '')
        if _OPERATION.fullmatch(operation):
            diag['operationId'] = operation.lower()
        # Only an opaque hash of allowlisted selection fields, never raw query values.
        # Sort duplicate values as well: invalid duplicate input remains diagnosable.
        selected = sorted((k, v[:512]) for k, v in itertools.islice(((k, v) for k, v in request.query_params.multi_items() if k in CONTEXT_KEYS), 32))
        if selected:
            diag['selectionHash'] = hashlib.sha256(json.dumps(selected, separators=(',', ':')).encode()).hexdigest()[:16]
        revision = request.query_params.get('catalog_revision', '')
        if _REVISION.fullmatch(revision):
            diag['catalogRevision'] = revision
        domain = request.query_params.get('client_domain', '')
        if domain in ('gamedeck', 'romdeck', 'all'):
            diag['clientDomain'] = domain
        start = None
        buffered = []
        buffered_size = 0
        sent = False
        status = 500
        inspect_body = False
        completed = False

        async def flush(payload=None):
            nonlocal sent, completed
            if sent or start is None:
                return
            headers = {k.lower(): v for k, v in start.get('headers', [])}
            if status >= 400:
                code = headers.get(b'x-gsh-error-code', b'').decode('ascii', errors='ignore')
                fallback = {400: 'invalid_request', 401: 'authentication_required', 403: 'access_denied',
                            404: 'not_found', 409: 'selection_conflict', 422: 'validation_error',
                            429: 'rate_limited', 500: 'internal_error', 503: 'service_unavailable'}
                if isinstance(payload, dict):
                    candidate = payload.get('code')
                    if isinstance(candidate, str) and _CODE.fullmatch(candidate):
                        code = candidate
                    if status==422 and isinstance(payload.get('detail'),list):
                        for error in payload['detail'][:8]:
                            if not isinstance(error,dict):continue
                            loc=error.get('loc');kind=error.get('type')
                            if not isinstance(loc,list) or not loc or loc[0] not in ('query','path','header','body'):continue
                            field=loc[0]
                            if len(loc)==2 and isinstance(loc[1],str) and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,31}',loc[1]):field+='.'+loc[1]
                            diag['validationField']=field
                            if isinstance(kind,str) and re.fullmatch('[a-z][a-z0-9_]{0,31}',kind):diag['validationType']=kind
                            break  # never input, message or arbitrary nested dictionary keys
                    for key in ('retryable', 'refreshRequired'):
                        if isinstance(payload.get(key), bool):
                            diag[key] = payload[key]
                diag['errorCode'] = code if _CODE.fullmatch(code) else fallback.get(status, 'http_error')
                headers[b'x-gsh-error-code'] = diag['errorCode'].encode()
                retry_after = headers.get(b'retry-after', b'').decode('ascii', errors='ignore')
                if re.fullmatch(r'[0-9]{1,5}', retry_after) and int(retry_after) <= 86400:
                    diag['retryAfterSeconds'] = int(retry_after)
                if 'retryable' in diag:
                    headers[b'x-gsh-retryable'] = str(diag['retryable']).lower().encode()
            for field,header in (('validationField',b'x-gsh-validation-field'),('validationType',b'x-gsh-validation-type')):
                if field in diag:headers[header]=diag[field].encode('ascii')
            headers[b'x-gsh-diagnostics'] = b'1'
            headers[b'x-gsh-trace-id'] = trace.encode()
            headers[b'x-gsh-server-version'] = __version__.encode()
            headers[b'x-gsh-response-ms'] = str(round((time.perf_counter() - started) * 1000)).encode()
            if 'operationId' in diag:
                headers[b'x-gsh-operation-id'] = diag['operationId'].encode()
            # Keep duplicate headers (notably Set-Cookie) intact.
            owned = {b'x-gsh-validation-field',b'x-gsh-validation-type',b'x-gsh-diagnostics', b'x-gsh-trace-id', b'x-gsh-server-version', b'x-gsh-response-ms', b'x-gsh-operation-id',
                     b'x-gsh-error-code', b'x-gsh-retryable'}
            start['headers'] = [(k, v) for k, v in start.get('headers', []) if k.lower() not in owned] + [(k, v) for k, v in headers.items() if k in owned]
            sent = True
            await send(start)
            for message in buffered:
                await send(message)
                if message['type']=='http.response.body' and not message.get('more_body',False):completed=True
            buffered.clear()

        async def capture(message):
            nonlocal start, status, inspect_body, buffered_size, completed
            if message['type'] == 'http.response.start':
                start = dict(message)
                status = message['status']
                headers = {k.lower():v for k,v in message.get('headers', [])}
                inspect_body = status >= 400 and b'application/json' in headers.get(b'content-type', b'').lower()
                if not inspect_body:
                    await flush()
            elif message['type'] == 'http.response.body' and not sent:
                buffered_size += len(message.get('body', b''))
                if buffered_size > BODY_LIMIT or len(buffered) >= CHUNK_LIMIT:
                    await flush()
                    await send(message)
                    if not message.get('more_body',False):completed=True
                else:
                    buffered.append(message)
                    if not message.get('more_body', False):
                        try:
                            payload = json.loads(b''.join(m.get('body', b'') for m in buffered))
                        except (ValueError, TypeError):
                            payload = None
                        await flush(payload)
            else:
                await send(message)
                if message['type']=='http.response.body' and not message.get('more_body',False):completed=True

        try:
            await self.app(scope, receive, capture)
        except asyncio.CancelledError:
            diag['errorCode']='client_disconnected'
            raise
        except Exception as exc:
            diag['exceptionType'] = type(exc).__name__[:64]
            if sent:
                diag['errorCode'] = 'response_interrupted'
                raise
            from starlette.responses import JSONResponse
            start = None
            buffered.clear()
            await JSONResponse({'detail': 'Erreur interne GameSourceHub', 'code': 'internal_error', 'retryable': False}, status_code=500)(scope, receive, capture)
        finally:
            # Route parameters are available only after dispatch. Include their
            # bounded opaque identity in the journal so two game/release paths
            # with the same query can be distinguished without retaining IDs.
            identity_keys = {'canonical_game_id', 'game_id', 'release_id', 'artifact_id', 'asset_id'}
            path_selection = sorted((('path.' + k), str(v)[:512])
                for k, v in scope.get('path_params', {}).items() if k in identity_keys)
            if path_selection:
                diag['selectionHash'] = hashlib.sha256(json.dumps(
                    selected + path_selection, separators=(',', ':')).encode()).hexdigest()[:16]
            state['gsh_defer_activity'] = False
            if not completed:
                diag.setdefault('errorCode','response_interrupted')
                diag['responseComplete']=False
            if not sent:
                diag['responseHeadersSent']=False
                status=0
            # One journal entry per API request, including routes that did not log before.
            # Reuse the route's business action; never count an extra middleware event.
            kwargs = state.pop('gsh_pending_activity', {})
            kwargs.update(action=kwargs.get('action') or 'api_call', status_code=status,
                          duration_ms=round((time.perf_counter() - started) * 1000),
                          outcome=diag.get('errorCode') or kwargs.get('outcome') or 'served',
                          detail=encode_diagnostic(diag))
            # Unknown/invalid paths can contain arbitrary private data. Store route templates.
            route = state.get('gsh_activity_route') or getattr(scope.get('route'), 'path', '/<unmatched>')
            safe_scope = dict(scope, path=route, raw_path=route.encode(), query_string=b'')
            try:
                await run_in_threadpool(client_activity.log_request, Request(safe_scope), **kwargs)
            except Exception:
                pass  # A broken telemetry sink must not change an API response.
            finally:
                current_trace.reset(trace_token)
