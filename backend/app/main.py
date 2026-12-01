"""OpsLedger's stage 0 HTTP service."""

import logging
from uuid import uuid4

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from backend.app.native import FoundationError, database_login, local_settings, probe_database


app = FastAPI(title="OpsLedger", docs_url=None, redoc_url=None)
logger = logging.getLogger(__name__)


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
