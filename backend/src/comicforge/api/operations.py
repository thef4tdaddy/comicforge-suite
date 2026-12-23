"""Authenticated operational endpoints for dashboard, jobs, reports, and safe actions."""

from __future__ import annotations

from collections.abc import Callable
from typing import Literal

from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from comicforge.api.auth import authorize_admin
from comicforge.core.operations import OperationsService
from comicforge.integrations.delivery import DeliveryState
from comicforge.modules.audit.retention import RetentionService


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

    return router
