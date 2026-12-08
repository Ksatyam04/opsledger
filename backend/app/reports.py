"""Tenant-scoped operational measurements from the persisted workflow."""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Request

from backend.app.access import Db, private_response, tenant_access
from backend.app.db import run
from backend.app.worker import UNCERTAIN_ATTEMPT_CODES


router = APIRouter(prefix="/api/v1/tenants/{tenant_id}")
Window = Literal["24h", "7d", "30d"]
WINDOW_HOURS = {"24h": 24, "7d": 168, "30d": 720}


@router.get("/metrics")
def metrics(request: Request, tenant_id: UUID, db: Db, window: Window = "7d"):
    with db.transaction() as connection:
        tenant_access(connection, request, tenant_id)
        result = run(connection, """
            WITH bounds AS (
                SELECT statement_timestamp() AS window_end,
                    statement_timestamp() - make_interval(hours => :hours) AS window_start
            ), request_counts AS (
                SELECT count(*) FILTER (WHERE r.created_at >= b.window_start AND r.created_at < b.window_end)
                           AS request_count,
                       count(*) FILTER (WHERE r.status = 'queued') AS queued_requests,
                       floor(extract(epoch FROM b.window_end - min(r.created_at)
                           FILTER (WHERE r.status = 'queued')))::bigint AS oldest_queued_age_seconds
                FROM bounds b LEFT JOIN ops_requests r ON r.tenant_id = :tenant AND r.created_at <= b.window_end
                GROUP BY b.window_end
            ), attempt_outcomes AS (
                SELECT CASE WHEN a.error_code IS NULL THEN 'acknowledged'
                            WHEN a.error_code = ANY(:uncertain) THEN 'unknown'
                            ELSE 'failed' END AS outcome,
                       extract(epoch FROM a.finished_at - a.started_at) * 1000 AS duration_ms
                FROM ops_delivery_attempts a CROSS JOIN bounds b
                WHERE a.tenant_id = :tenant AND a.finished_at >= b.window_start AND a.finished_at < b.window_end
            ), delivery_counts AS (
                SELECT count(*) AS completed_attempts,
                       count(*) FILTER (WHERE outcome = 'acknowledged') AS acknowledged_attempts,
                       count(*) FILTER (WHERE outcome = 'failed') AS failed_attempts,
                       count(*) FILTER (WHERE outcome = 'unknown') AS unknown_attempts,
                       percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms)
                           FILTER (WHERE outcome = 'acknowledged' AND duration_ms >= 0) AS delivery_p95_ms
                FROM attempt_outcomes
            ), retries_per_delivery AS (
                SELECT count(*) FILTER (WHERE a.attempt_no > 1) AS retries
                FROM ops_delivery_attempts a CROSS JOIN bounds b
                WHERE a.tenant_id = :tenant AND a.started_at >= b.window_start AND a.started_at < b.window_end
                GROUP BY a.delivery_id
            ), retry_counts AS (
                SELECT coalesce(sum(retries), 0)::bigint AS retry_count,
                       count(*) FILTER (WHERE retries = 0) AS zero,
                       count(*) FILTER (WHERE retries = 1) AS one,
                       count(*) FILTER (WHERE retries >= 2) AS multiple
                FROM retries_per_delivery
            )
            SELECT b.*, r.*, d.*,
                   (SELECT count(*) FROM ops_approvals WHERE tenant_id = :tenant AND status = 'pending')
                       AS pending_approvals,
                   (SELECT count(*) FROM job_runs WHERE tenant_id = :tenant AND status = 'dead_letter')
                       AS dead_letters,
                   c.retry_count, jsonb_build_object('zero', c.zero, 'one', c.one, 'multiple', c.multiple)
                       AS retry_distribution,
                   d.acknowledged_attempts::double precision / nullif(d.completed_attempts, 0) AS delivery_success_rate,
                   d.failed_attempts::double precision / nullif(d.completed_attempts, 0) AS delivery_failure_rate
            FROM bounds b CROSS JOIN request_counts r CROSS JOIN delivery_counts d CROSS JOIN retry_counts c
        """, tenant=tenant_id, hours=WINDOW_HOURS[window], uncertain=list(UNCERTAIN_ATTEMPT_CODES)).mappings().one()
        return private_response(result)
