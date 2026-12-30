"""Source extensions API (0.1.407): list, export, import, remove, reload.

Export is open like the rest of the console and never contains secret settings. Import and
removal install or delete code that runs with the server's rights: they need the install
token (``GSH_SOURCE_INSTALL_TOKEN``, sent as ``X-GSH-Install-Token``) or a console protected
by ``GSH_AUTH_TOKEN``. Without either, use ``python -m app.source_packages`` on the server.
"""
from __future__ import annotations

import secrets
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

from app import source_packages as sp
from app.security import auth_enabled

router = APIRouter()

_INSTALL_HELP = ('Installer une extension, c’est installer du code qui s’exécute sur le serveur. '
                 'Définir GSH_SOURCE_INSTALL_TOKEN dans le .env du serveur puis le saisir ici, '
                 'ou installer en ligne de commande : python -m app.source_packages import FICHIER.')


def _fail(exc: sp.PackageError):
    raise HTTPException(exc.status, {'code': exc.code, 'message': str(exc)})


def _install_allowed(request: Request) -> bool:
    token = sp.install_token()
    given = str(request.headers.get('X-GSH-Install-Token') or '')
    if token and given and secrets.compare_digest(given.encode(), token.encode()):
        return True
    # A console protected by GSH_AUTH_TOKEN only lets authenticated requests reach this point.
    return auth_enabled()


def _require_install(request: Request) -> None:
    if not _install_allowed(request):
        raise HTTPException(403, {'code': 'install_token_required', 'message': _INSTALL_HELP})


def _attachment(name: str, data: bytes) -> Response:
    return Response(data, media_type='application/zip', headers={
        'Content-Disposition': f"attachment; filename=\"{name}\"; filename*=UTF-8''{quote(name)}",
        'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})


@router.get('/api/source-packages')
def list_packages():
    return {**sp.summary(), 'consoleImport': 'token' if sp.install_token() else ('authenticated' if auth_enabled() else 'disabled'),
            'docs': 'docs/SOURCES.md'}


@router.get('/api/source-packages/translations')
def package_translations(lang: str = 'en'):
    """The text of the installed extensions in another language, for the console (0.1.409)."""
    return sp.translations(lang)


@router.get('/api/source-packages/export')
def export_everything(settings: bool = True, ids: str = ''):
    """Every extension, or the ones listed in ``ids`` (comma separated), with what they require."""
    try:
        chosen = [x for x in ids.split(',') if x.strip()]
        name, data = sp.export_selection([x.strip() for x in chosen], settings=settings) if chosen else sp.export_all(settings=settings)
    except sp.PackageError as exc:
        _fail(exc)
    return _attachment(name, data)


@router.get('/api/source-packages/{package_id}/export')
def export_one(package_id: str, settings: bool = True):
    try:
        name, data = sp.export_package(package_id, settings=settings)
    except sp.PackageError as exc:
        _fail(exc)
    return _attachment(name, data)


@router.post('/api/source-packages/import')
async def import_packages(request: Request, replace: bool = False, settings: str = 'missing'):
    _require_install(request)
    length = request.headers.get('content-length')
    if length and length.isdigit() and int(length) > sp.MAX_ARCHIVE_BYTES:
        raise HTTPException(413, {'code': 'archive_too_large', 'message': 'Archive trop grande'})
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > sp.MAX_ARCHIVE_BYTES:
            raise HTTPException(413, {'code': 'archive_too_large', 'message': 'Archive trop grande'})
    if not body:
        raise HTTPException(422, {'code': 'empty', 'message': 'Fichier vide'})
    try:
        return sp.install(bytes(body), replace=replace, settings=settings)
    except sp.PackageError as exc:
        _fail(exc)


@router.delete('/api/source-packages/{package_id}')
def remove_package(package_id: str, request: Request):
    _require_install(request)
    try:
        return sp.uninstall(package_id)
    except sp.PackageError as exc:
        _fail(exc)


@router.post('/api/source-packages/reload')
def reload_packages():
    """Load extensions already written to data/sources (command line installs). Adds no code."""
    return sp.reload_installed()
