"""Authenticated operational endpoints for dashboard, jobs, reports, and safe actions."""

from __future__ import annotations

from collections.abc import Callable
from typing import Literal

from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from comicforge.api.auth import authorize_admin
from comicforge.core.operations import OperationsService
from comicforge.integrations.cbl_export import ConfirmedSelectionItem, LibraryQueryExportService
from comicforge.integrations.delivery import DeliveryState
from comicforge.integrations.kapowarr.client import KapowarrAPIError
from comicforge.integrations.kavita import KavitaError
from comicforge.modules.audit.retention import RetentionService


class _SelectionItemModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    series: str = Field(min_length=1, max_length=256)
    number: str = Field(min_length=1, max_length=64)
    volume: str | None = Field(default=None, max_length=64)
    year: int | None = Field(default=None, ge=1900, le=3000)
    comicvine_volume_id: int | None = Field(default=None, gt=0)
    comicvine_issue_id: int | None = Field(default=None, gt=0)
    kapowarr_volume_id: int | None = Field(default=None, gt=0)
    kapowarr_issue_id: int | None = Field(default=None, gt=0)


class _CustomCblExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(min_length=1, max_length=256)
    items: list[_SelectionItemModel] = Field(min_length=1, max_length=500)


def operations_router(get_ops: Callable[[], OperationsService]) -> APIRouter:
    router = APIRouter(prefix="/api/ops", tags=["operations"])

    def authorize(request: Request) -> OperationsService:
        try:
            ops = get_ops()
            authorize_admin(request)
            return ops
        except HTTPException:
            raise
        except (OSError, ValueError):
            raise HTTPException(503, "Operational storage unavailable") from None

    def response(value: object) -> JSONResponse:
        return JSONResponse(value, headers={"Cache-Control": "no-store"})

    @router.get("/dashboard")
    def dashboard(request: Request, details: bool = True, include_records: bool = True):
        return response(
            authorize(request).dashboard(details=details, include_records=include_records)
        )

    @router.get("/runtime")
    def runtime(request: Request):
        return response(authorize(request).lifecycle.status())

    @router.get("/jobs")
    def list_jobs(
        request: Request,
        library_id: str | None = None,
        status: Literal["queued", "running", "completed", "failed", "review", "cancelled"]
        | None = None,
        search: str | None = None,
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0, le=10_000_000),
    ):
        ops = authorize(request)
        return response(
            {
                "jobs": ops.list_jobs(
                    library_id=library_id, status=status, search=search, limit=limit, offset=offset
                )
            }
        )

    @router.get("/deliveries")
    def list_deliveries(
        request: Request,
        state: DeliveryState | None = None,
        limit: int = Query(default=100, ge=1, le=500),
    ):
        ops = authorize(request)
        return response({"deliveries": ops.list_deliveries(state=state, limit=limit)})

    @router.get("/report")
    def export_report(
        request: Request,
        limit: int = Query(default=200, ge=1, le=500),
    ):
        ops = authorize(request)
        return response(ops.export_report(limit=limit))

    @router.post("/reconcile")
    def manual_reconcile(request: Request):
        ops = authorize(request)
        return response(ops.trigger_reconcile())

    @router.post("/jobs/{job_id}/cancel")
    def cancel_job(job_id: str, request: Request):
        ops = authorize(request)
        try:
            return response(ops.cancel_job(job_id))
        except KeyError:
            raise HTTPException(404, "Job not found") from None

    @router.post("/jobs/{job_id}/acknowledge")
    def acknowledge_job(job_id: str, request: Request):
        ops = authorize(request)
        try:
            return response(ops.acknowledge_review(job_id))
        except KeyError:
            raise HTTPException(404, "Job not found") from None
        except ValueError:
            raise HTTPException(409, "Only review jobs can be acknowledged") from None

    @router.post("/jobs/{job_id}/retry")
    def retry_job(job_id: str, request: Request):
        ops = authorize(request)
        try:
            return response(ops.retry_job(job_id))
        except KeyError:
            raise HTTPException(404, "Job not found") from None
        except PermissionError:
            raise HTTPException(
                409, "Uncertain publication cannot be blindly replayed; inspect archive first"
            ) from None
        except ValueError:
            raise HTTPException(409, "Job is not eligible for retry") from None

    @router.post("/jobs/{job_id}/rollback")
    def rollback_job(job_id: str, request: Request, confirm: bool = False):
        ops = authorize(request)
        if confirm is not True:
            raise HTTPException(
                422, "Explicit confirmation (confirm=true) is required for metadata rollback"
            )
        try:
            return response(ops.enqueue_metadata_rollback(job_id))
        except KeyError:
            raise HTTPException(404, "Job not found") from None
        except PermissionError:
            raise HTTPException(403, "Saved write mode is required for metadata rollback") from None
        except ValueError:
            raise HTTPException(
                409,
                "Metadata rollback requires an eligible completed CBZ write and settled source",
            ) from None

    @router.post("/deliveries/dismiss")
    def dismiss_deliveries(
        request: Request, delivery_ids: list[str] = Body(min_length=1, max_length=100)
    ):
        ops = authorize(request)
        return response({"dismissed": ops.deliveries.dismiss(delivery_ids)})

    @router.post("/deliveries/{delivery_id}/retry")
    def retry_delivery(delivery_id: str, request: Request, rebind: bool = False):
        ops = authorize(request)
        try:
            return response(ops.retry_delivery(delivery_id, rebind=rebind))
        except KeyError:
            raise HTTPException(404, "Delivery not found") from None
        except ValueError:
            raise HTTPException(409, "Only failed or review deliveries can be retried") from None

    @router.get("/retention")
    def retention_report(request: Request):
        ops = authorize(request)
        service = RetentionService(ops.jobs, ops.settings)
        return response(service.report())

    @router.get("/retention/history")
    def retention_history(
        request: Request,
        limit: int = Query(default=200, ge=1, le=2000),
    ):
        ops = authorize(request)
        service = RetentionService(ops.jobs, ops.settings)
        return response({"history": service.export_reading_history(limit=limit)})

    @router.get("/query/inventory")
    def query_inventory(
        request: Request,
        library_id: str | None = None,
        status: str | None = None,
        search: str | None = None,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=100, ge=1, le=500),
    ):
        ops = authorize(request)
        exporter = LibraryQueryExportService(ops.jobs, ops.settings)
        return response(
            exporter.query_local_inventory(
                library_id=library_id,
                status=status,
                search=search,
                offset=offset,
                limit=limit,
            )
        )

    @router.post("/export/cbl")
    async def export_custom_cbl(request: Request):
        ops = authorize(request)
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 256 * 1024:
                raise HTTPException(413, "Export request too large")
        try:
            body = _CustomCblExportRequest.model_validate_json(raw)
            if not body.name.strip():
                raise HTTPException(422, "Export list name is required")
        except ValidationError:
            raise HTTPException(422, "Invalid CBL export request") from None
        exporter = LibraryQueryExportService(ops.jobs, ops.settings)
        try:
            result = exporter.export_custom_selection(
                body.name,
                [ConfirmedSelectionItem(**item.model_dump()) for item in body.items],
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        return response({"json": result.json_payload, "cbl_xml": result.cbl_xml})

    @router.get("/export/kavita-reading-list/{list_id}")
    def export_kavita_reading_list(
        list_id: int,
        request: Request,
        format: Literal["json", "cbl"] = Query(default="json"),
    ):
        ops = authorize(request)
        if list_id < 1:
            raise HTTPException(422, "Kavita reading list ID must be a positive integer")
        snap = ops.settings.snapshot()["settings"]
        kavita_cfg = snap.get("kavita") or {}
        kavita_key = ops.settings.credential("kavita_api_key")
        if not kavita_cfg.get("enabled") or not kavita_cfg.get("url") or not kavita_key:
            raise HTTPException(422, "Save an enabled Kavita connection first")

        kavita_client = ops.lifecycle._kavita_factory(str(kavita_cfg["url"]), kavita_key)
        kapowarr_client = None
        kap_cfg = snap.get("kapowarr") or {}
        kap_key = ops.settings.credential("kapowarr_api_key")
        if kap_cfg.get("enabled") and kap_cfg.get("url") and kap_key:
            kapowarr_client = ops.lifecycle._client_factory(str(kap_cfg["url"]), kap_key)

        exporter = LibraryQueryExportService(ops.jobs, ops.settings)
        try:
            result = exporter.export_kavita_reading_list(
                int(list_id),
                kavita_client=kavita_client,
                kapowarr_client=kapowarr_client,
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        except (KavitaError, KapowarrAPIError, OSError):
            raise HTTPException(502, "Could not export Kavita reading list") from None

        if format == "cbl":
            filename = f"reading-list-{int(list_id)}.cbl"
            return Response(
                content=result.cbl_xml,
                media_type="application/xml; charset=utf-8",
                headers={
                    "Cache-Control": "no-store",
                    "Content-Disposition": f'attachment; filename="{filename}"',
                },
            )
        return response(result.json_payload)

    return router
