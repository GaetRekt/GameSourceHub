from __future__ import annotations

from fastapi import APIRouter, Body, HTTPException, Query, Response

from app.services import catalog_admin

router = APIRouter(prefix="/api/catalog-admin", tags=["catalog-admin"])


@router.get("/summary")
def catalog_admin_summary():
    return catalog_admin.summary()


@router.get("/games")
def catalog_admin_games(
    q: str = "",
    status: str = "all",
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
):
    return catalog_admin.list_games(q=q, status=status, offset=offset, limit=limit)


@router.get("/games/{game_id}")
def catalog_admin_game(game_id: str):
    row = catalog_admin.get_game(game_id)
    if not row:
        raise HTTPException(404, "Jeu introuvable")
    return row


@router.put("/games/{game_id}/artwork")
def catalog_admin_artwork(game_id: str, payload: dict = Body(...)):
    try:
        return catalog_admin.set_artwork(game_id, payload)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.delete("/games/{game_id}/artwork")
def catalog_admin_restore_artwork(game_id: str, kind: str | None = None):
    if kind and kind not in {"cover", "background", "screenshots"}:
        raise HTTPException(400, "Type d'image inconnu")
    try:
        return catalog_admin.restore_artwork(game_id, kind=kind)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get("/export/{kind}")
def catalog_admin_identity_export(kind: str):
    try:
        filename, payload = catalog_admin.identity_export_zip(kind)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return Response(
        content=payload,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store, max-age=0",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/sync")
def catalog_admin_sync():
    try:
        return catalog_admin.force_sync()
    except Exception as exc:
        raise HTTPException(500, str(exc)) from exc
