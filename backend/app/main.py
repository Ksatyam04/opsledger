"""OpsLedger's browser API and built local frontend."""

import logging
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import SQLAlchemyError

from backend.app.access import Problem
from backend.app import activity, exports, identity, import_routes, inventory, reports, requests, workflows
from backend.app.native import ROOT, FoundationError, database_login, local_settings, probe_database


app = FastAPI(title="OpsLedger", docs_url=None, redoc_url=None)
logger = logging.getLogger(__name__)
app.include_router(identity.router)
app.include_router(inventory.router)
app.include_router(workflows.router)
app.include_router(requests.router)
app.include_router(import_routes.intake)
app.include_router(import_routes.router)
app.include_router(activity.router)
app.include_router(exports.router)
app.include_router(reports.router)

dist = ROOT / "frontend" / "dist"
app.mount("/assets", StaticFiles(directory=dist / "assets", check_dir=False), name="assets")


@app.get("/", include_in_schema=False)
@app.get("/workspaces/{path:path}", include_in_schema=False)
def browser_app():
    index = dist / "index.html"
    if not index.is_file():
        raise Problem(503, "FRONTEND_BUILD_REQUIRED", "Build the frontend before opening the workspace.")
    return FileResponse(index, headers={"Cache-Control": "no-cache"})


@app.exception_handler(Problem)
def api_problem(_request: Request, error: Problem):
    return error.response()


@app.exception_handler(RequestValidationError)
def invalid_request(_request: Request, _error: RequestValidationError):
    return Problem(422, "VALIDATION_FAILED", "Check the request fields and try again.").response()


@app.exception_handler(FoundationError)
@app.exception_handler(SQLAlchemyError)
def database_problem(_request: Request, error: Exception):
    state = getattr(getattr(error, "orig", None), "sqlstate", None)
    logger.warning("database_operation_failed type=%s sqlstate=%s", type(error).__name__, state)
    return Problem(503, "DATABASE_UNAVAILABLE", "The database operation could not be completed.").response()


@app.get("/health/live")
def live():
    return {"status": "ok"}


@app.get("/health/ready")
def ready():
    key = "DATABASE_URL"
    try:
        probe_database(database_login(local_settings(), key), key)
    except FoundationError as error:
        trace_id = str(uuid4())
        logger.warning("readiness_failed trace_id=%s code=%s", trace_id, str(error).partition(":")[0])
        return JSONResponse(
            status_code=503,
            media_type="application/problem+json",
            content={
                "type": "about:blank",
                "title": "Service unavailable",
                "status": 503,
                "detail": "PostgreSQL readiness check failed.",
                "code": "DATABASE_UNAVAILABLE",
                "trace_id": trace_id,
            },
        )
    return {"status": "ok"}
