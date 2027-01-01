"""Authenticated endpoints for ForgeOptimize selection, preview, batches, and Observer status."""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from comicforge.api.auth import authorize_admin
from comicforge.core.lifecycle import RuntimeLifecycle
from comicforge.core.settings import OptimizeProfileSettings
from comicforge.integrations.kavita import KavitaError
from comicforge.modules.optimize.batches import BatchMode, SelectionScopeType


class _StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ArchiveTarget(_StrictBody):
    library_id: Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")] | None = None
    relative_path: Annotated[str, Field(min_length=1, max_length=4096)]


class OptimizePreviewRequest(_StrictBody):
    scope_type: SelectionScopeType
    library_id: Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")] | None = None
    archives: Annotated[list[ArchiveTarget], Field(max_length=1000)] | None = None
    series: (
        Annotated[list[Annotated[str, Field(min_length=1, max_length=512)]], Field(max_length=200)]
        | None
    ) = None
    reading_list_id: Annotated[int, Field(gt=0)] | None = None
    mode: BatchMode = "preview"
    profile: OptimizeProfileSettings | None = None
    max_archives: Annotated[int, Field(ge=1, le=100000)] | None = None


class OptimizeBatchCreateRequest(OptimizePreviewRequest):
    keep_originals: bool = False
    confirm_write: bool = False
    selection_revision: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None
    expected_count: Annotated[int, Field(ge=0)] | None = None


def optimize_router(get_lifecycle: Callable[[], RuntimeLifecycle]) -> APIRouter:
    router = APIRouter(prefix="/api/optimize", tags=["optimize"])

    def authorize(request: Request) -> RuntimeLifecycle:
        try:
            lifecycle = get_lifecycle()
            authorize_admin(request)
            return lifecycle
        except HTTPException:
            raise
        except (OSError, ValueError):
            raise HTTPException(503, "Operational storage unavailable") from None

    def response(value: object, *, status_code: int = 200) -> JSONResponse:
        return JSONResponse(value, status_code=status_code, headers={"Cache-Control": "no-store"})

    @router.get("/status")
    def optimize_status(request: Request):
        lifecycle = authorize(request)
        return response(lifecycle.optimize.status_summary())

    @router.get("/reading-lists")
    def reading_lists(request: Request):
        lifecycle = authorize(request)
        if not lifecycle.optimize.is_enabled():
            raise HTTPException(403, "ForgeOptimize module is disabled")
        try:
            return response({"reading_lists": lifecycle.optimize.list_reading_lists()})
        except KavitaError as exc:
            raise HTTPException(502, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @router.get("/series-folders")
    def series_folders(
        request: Request,
        library_id: Annotated[str, Query(min_length=1, max_length=128)],
        search: Annotated[str, Query(max_length=200)] = "",
    ):
        lifecycle = authorize(request)
        try:
            return response({"folders": lifecycle.optimize.series_folders(library_id, search)})
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @router.post("/preview")
    def preview_selection(body: OptimizePreviewRequest, request: Request):
        lifecycle = authorize(request)
        try:
            result = lifecycle.optimize.preview_selection(
                scope_type=body.scope_type,
                library_id=body.library_id,
                archives=(
                    [item.model_dump() for item in body.archives]
                    if body.archives is not None
                    else None
                ),
                series=body.series,
                reading_list_id=body.reading_list_id,
                mode=body.mode,
                profile=body.profile,
                max_archives=body.max_archives,
                inventory_max_age=60,
            )
            return response(result)
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from None
        except KavitaError as exc:
            raise HTTPException(502, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @router.post("/batches")
    def create_batch(body: OptimizeBatchCreateRequest, request: Request):
        lifecycle = authorize(request)
        if body.mode == "write" and body.selection_revision is None:
            raise HTTPException(422, "Preview the write selection before starting")
        try:
            batch = lifecycle.optimize.create_batch(
                scope_type=body.scope_type,
                library_id=body.library_id,
                archives=(
                    [item.model_dump() for item in body.archives]
                    if body.archives is not None
                    else None
                ),
                series=body.series,
                reading_list_id=body.reading_list_id,
                mode=body.mode,
                profile=body.profile,
                max_archives=body.max_archives,
                inventory_max_age=60,
                keep_originals=body.keep_originals,
                confirm_write=body.confirm_write,
                expected_count=body.expected_count,
                selection_revision=body.selection_revision,
            )
            lifecycle.wake_optimize("batch_created")
            return response(batch, status_code=201)
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from None
        except KavitaError as exc:
            raise HTTPException(502, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @router.get("/batches")
    def list_batches(
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
    ):
        lifecycle = authorize(request)
        return response({"batches": lifecycle.optimize.list_batches(limit=limit)})

    @router.get("/batches/{batch_id}")
    def get_batch(batch_id: str, request: Request):
        lifecycle = authorize(request)
        try:
            return response(lifecycle.optimize.get_batch(batch_id))
        except KeyError:
            raise HTTPException(404, "Optimization batch not found") from None

    @router.post("/batches/{batch_id}/pause")
    def pause_batch(batch_id: str, request: Request):
        lifecycle = authorize(request)
        try:
            return response(lifecycle.optimize.pause_batch(batch_id))
        except KeyError:
            raise HTTPException(404, "Optimization batch not found") from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    @router.post("/batches/{batch_id}/resume")
    def resume_batch(batch_id: str, request: Request):
        lifecycle = authorize(request)
        try:
            batch = lifecycle.optimize.resume_batch(batch_id)
            lifecycle.wake_optimize("batch_resumed")
            return response(batch)
        except KeyError:
            raise HTTPException(404, "Optimization batch not found") from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    @router.post("/batches/{batch_id}/cancel")
    def cancel_batch(batch_id: str, request: Request):
        lifecycle = authorize(request)
        try:
            return response(lifecycle.optimize.cancel_batch(batch_id))
        except KeyError:
            raise HTTPException(404, "Optimization batch not found") from None

    return router
