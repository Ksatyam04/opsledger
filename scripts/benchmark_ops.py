"""Measure OpsLedger's local request API and queue index on synthetic schemas."""
from argparse import ArgumentParser
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
import json
from pathlib import Path
import platform
from statistics import median, quantiles
from threading import Barrier
from time import monotonic, perf_counter_ns
import unittest
from uuid import uuid4
import os
import subprocess

from sqlalchemy import event

from backend.app.canonical import canonical_sha256
from backend.app.db import run, set_schema
from backend.app.native import HOST, ROOT
from backend.app.workflow_values import bind_tenant
from backend.integration.test_o07 import PublicationFixture

SEED = "opsledger-queue-v1"
QUEUE_INDEX = "ops_requests_queue"
SEED_SQL = """
    INSERT INTO ops_requests
        (id, tenant_id, workflow_version_id, payload, payload_sha256, status, submitted_by, created_at)
    SELECT md5(:seed || ':' || CAST(:tenant AS text) || ':' || i)::uuid,
           :tenant, :version, CAST(:payload AS jsonb), :digest,
           (ARRAY['queued','awaiting_approval','succeeded','rejected','failed'])[1 + i % 5],
           :actor, TIMESTAMPTZ '2026-01-01 00:00:00+00' + make_interval(secs => i / 4)
    FROM generate_series(CAST(:start AS integer), CAST(:stop AS integer)) AS rows(i)
"""


class QueueFixture(PublicationFixture, unittest.TestCase):
    schema_prefix = "opsledger_benchmark_"


@contextmanager
def fixture():
    scenario = QueueFixture()
    try:
        QueueFixture.setUpClass()
        scenario.setUp()
        yield scenario
    finally:
        try:
            scenario.doCleanups()
        finally:
            QueueFixture.doClassCleanups()


def seed(scenario, rows):
    version = scenario.publish()
    other, path = scenario.workspace(scenario.owner)
    _, _, workflow = scenario.setup_workflow(scenario.owner, path)
    other_version = scenario.mutate(scenario.owner, path + f"/workflows/{workflow['id']}/publish",
                                    {"expected_revision": 1})
    payload = {"sku": scenario.item["sku"], "delta": 1, "reason": "Synthetic benchmark record"}
    data = {"payload": json.dumps(payload), "digest": canonical_sha256(payload), "actor": scenario.owner_id,
            "seed": SEED}
    for tenant, version_id in ((scenario.tenant, version["id"]), (other, other_version["id"])):
        with scenario.migration_db.transaction() as connection:
            bind_tenant(connection, tenant)
            count = run(connection, SEED_SQL, **data, tenant=tenant, version=version_id,
                        start=1, stop=rows // 2).rowcount
            if count != rows // 2:
                raise RuntimeError("Seeded request count did not match the declared workload.")
            run(connection, """
                INSERT INTO tenant_events(tenant_id, topic, payload)
                SELECT tenant_id, 'request.submitted', jsonb_build_object('request_id', CAST(id AS text))
                FROM ops_requests WHERE tenant_id = :tenant ORDER BY created_at, id
            """, tenant=tenant)
            run(connection, "ANALYZE ops_requests")
            run(connection, "ANALYZE tenant_events")
    return {"workflow_version_id": version["id"], "payload": payload}, {
        **data, "tenant": scenario.tenant, "version": version["id"], "start": rows + 1, "stop": rows + 200,
    }


def cursor_query(scenario):
    captured = []
    def capture(connection, cursor, statement, parameters, context, executemany):
        if "WITH matching AS NOT MATERIALIZED" in statement:
            captured.append((statement, parameters))

    event.listen(scenario.db.engine, "before_cursor_execute", capture)
    try:
        browser = scenario.viewer
        url = scenario.path + "/requests?limit=25"
        first = scenario.expect(browser.call("GET", url), 200)
        second = scenario.expect(browser.call("GET", url + "&cursor=" + first["next_cursor"]), 200)
        if len(first["items"]) != 25 or len(second["items"]) != 25:
            raise RuntimeError("Two complete pages are required for the plan comparison.")
    finally:
        event.remove(scenario.db.engine, "before_cursor_execute", capture)
    if len(captured) != 2:
        raise RuntimeError("Expected the running HTTP endpoint to emit two production queue queries.")
    return captured, [[item["id"] for item in page["items"]] for page in (first, second)]


def plan_results(scenario, queries, seed_params):
    plans = []
    output = []
    for statement, params in queries:
        with scenario.db.transaction() as connection:
            bind_tenant(connection, scenario.tenant)
            plan = connection.exec_driver_sql("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + statement, params)
            plans.append(plan.scalar_one()[0])
            data = connection.exec_driver_sql(statement, params).mappings().all()
            output.append([str(item["id"]) for item in data][:25])
    # Roll back both write probes. They use the same rows and constraints.
    write = []
    with scenario.migration_db.engine.connect() as connection:
        for _ in range(3):
            with connection.begin() as transaction:
                set_schema(connection, scenario.migration_db.schema)
                bind_tenant(connection, scenario.tenant)
                plan = run(connection, "EXPLAIN (ANALYZE, BUFFERS, WAL, FORMAT JSON) " + SEED_SQL, **seed_params)
                write.append(plan.scalar_one()[0])
                transaction.rollback()
    return plans, output, write


def index_comparison(scenario, seed_params):
    queries, expected = cursor_query(scenario)
    with scenario.migration_db.transaction() as connection:
        size = run(connection, "SELECT pg_relation_size(CAST(:name AS regclass))", name=QUEUE_INDEX).scalar_one()
        ddl = run(connection, "SELECT pg_get_indexdef(CAST(:name AS regclass))", name=QUEUE_INDEX).scalar_one()
    indexed, indexed_ids, indexed_write = plan_results(scenario, queries, seed_params)
    try:
        with scenario.migration_db.transaction() as connection:
            connection.exec_driver_sql("DROP INDEX ops_requests_queue")
        absent, absent_ids, absent_write = plan_results(scenario, queries, seed_params)
    finally:
        with scenario.migration_db.transaction() as connection:
            if run(connection, "SELECT to_regclass(:name)", name=QUEUE_INDEX).scalar_one() is None:
                connection.exec_driver_sql(ddl)
    if indexed_ids != expected or absent_ids != expected:
        raise RuntimeError("Index comparison changed the authenticated API result or order.")
    return {"index": QUEUE_INDEX, "index_bytes": size, "same_page_ids": True,
            "indexed_read": indexed, "without_index_read": absent,
            "indexed_write": indexed_write, "without_index_write": absent_write}


def exercise(scenario, count, seconds, payload, request_id):
    start = Barrier(count + 1, timeout=15)
    deadline = [None]
    operations = ("list", "detail", "list", "detail", "submit")
    def client(worker):
        browser = scenario.editor.copy()
        connection = HTTPConnection(HOST, browser.port, timeout=10)
        common = {"Cookie": browser.cookie_header, "Origin": browser.origin, "X-CSRF-Token": browser.csrf}
        paths = {"list": "/api/v1" + scenario.path + "/requests?limit=25",
                 "detail": "/api/v1" + scenario.path + "/requests/" + request_id,
                 "submit": "/api/v1" + scenario.path + "/requests"}
        body = json.dumps(payload).encode("utf-8")
        samples = []
        index = worker
        try:
            start.wait()
            while monotonic() < deadline[0]:
                operation = operations[index % len(operations)]
                index += 1
                launched = perf_counter_ns()
                failure = None
                try:
                    if operation == "submit":
                        headers = {**common, "Idempotency-Key": uuid4().hex, "Content-Type": "application/json"}
                        connection.request("POST", paths[operation], body=body, headers=headers)
                    else:
                        connection.request("GET", paths[operation], headers=common)
                    with connection.getresponse() as response:
                        status = response.status
                        json.loads(response.read())
                    valid = status == (202 if operation == "submit" else 200)
                except (OSError, HTTPException, ValueError) as error:
                    failure = type(error).__name__
                    if getattr(error, "winerror", None) is not None:
                        failure += ":" + str(error.winerror)
                    status, valid = 0, False
                    connection.close()
                samples.append((operation, round((perf_counter_ns() - launched) / 1e6, 3), status, valid, failure))
        finally:
            connection.close()
        return samples
    with ThreadPoolExecutor(max_workers=count) as executor:
        futures = [executor.submit(client, index) for index in range(count)]
        launched = monotonic()
        deadline[0] = launched + seconds
        start.wait()
        raw = [sample for future in futures for sample in future.result()]
    return raw, round(monotonic() - launched, 3)


def distribution(rows):
    latencies = [row[1] for row in rows if row[3]]
    return {"samples": len(rows), "errors": len(rows) - len(latencies),
            "error_rate": round((len(rows) - len(latencies)) / len(rows), 6) if rows else None,
            "status_counts": dict(Counter(str(row[2]) for row in rows)),
            "transport_failures": dict(Counter(row[4] for row in rows if row[4])),
            "p50_ms": round(median(latencies), 3) if latencies else None,
            "p95_ms": round(quantiles(latencies, n=100, method="inclusive")[94], 3) if len(latencies) > 1 else None}


def evidence_root():
    parent = ROOT / ".cache" / "benchmarks"
    parent.mkdir(parents=True, exist_ok=True)
    target = parent / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    target.mkdir()
    return target


def save(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    temporary.replace(path)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--index-only", action="store_true")
    parser.add_argument("--rows", type=int, choices=(10000, 100000), default=10000)
    args = parser.parse_args()
    if args.rows != 10000 and not args.index_only:
        parser.error("the release HTTP protocol uses 10000 baseline rows")
    target = evidence_root()
    hardware = subprocess.run(
        ["powershell.exe", "-NoProfile", "-Command",
         "$c=Get-CimInstance Win32_Processor|Select-Object -First 1;"
         "$os=Get-CimInstance Win32_OperatingSystem;"
         '[pscustomobject]@{cpu=$c.Name.Trim();ram_mib=[math]::Round($os.TotalVisibleMemorySize/1024)}'
         "|ConvertTo-Json -Compress"],
        capture_output=True, check=True, text=True, timeout=12,
    )
    report = {
        "recorded_at": datetime.now(timezone.utc).isoformat(), "seed": SEED, "baseline_rows": args.rows,
        "hardware": json.loads(hardware.stdout), "logical_cpus": os.cpu_count(),
        "windows": platform.version(), "python": platform.python_version(), "runs": [],
        "http_connection": "one reusable authenticated HTTP/1.1 connection per client per phase",
        "phase_baseline": "new 10000-row disposable schema per concurrency",
    }
    with fixture() as scenario:
        with scenario.db.transaction() as connection:
            report["postgresql"] = run(connection, "SHOW server_version").scalar_one()
        payload, seed_params = seed(scenario, args.rows)
        report["queue_index"] = comparison = index_comparison(scenario, seed_params)
        save(target / "report.json", report)
        print(f"Measured {args.rows} baseline rows, identical two-page IDs, {comparison['index_bytes']} index bytes.",
              flush=True)
    if args.index_only:
        print(f"Evidence: {target.relative_to(ROOT)}", flush=True)
        return 0
    for clients in (1, 5, 20):
        # Each concurrency phase starts on the same-sized native synthetic workload.
        with fixture() as scenario:
            payload, _ = seed(scenario, args.rows)
            request_id = scenario.expect(scenario.viewer.call("GET", scenario.path + "/requests?limit=1"), 200)["items"][0]["id"]
            warm, _ = exercise(scenario, clients, 30, payload, request_id)
            raw, elapsed = exercise(scenario, clients, 60, payload, request_id)
            path = target / f"clients-{clients}.json"
            save(path, raw)
            metrics = {name: distribution([row for row in raw if row[0] == name])
                       for name in ("list", "detail", "submit")}
            result = {"clients": clients, "warmup_seconds": 30, "scheduled_seconds": 60,
                      "elapsed_seconds": elapsed, "warmup_samples": len(warm),
                      "throughput_rps": round(len(raw) / elapsed, 3), "by_operation": metrics,
                      "raw_file": path.name, "sha256": sha256(path.read_bytes()).hexdigest()}
            report["runs"].append(result)
            save(target / "report.json", report)
            print(json.dumps(result), flush=True)
    print(f"Evidence: {target.relative_to(ROOT)}", flush=True)
    results = [metrics for result in report["runs"] for metrics in result["by_operation"].values()]
    return int(any(row["errors"] or row["p95_ms"] is None or row["p95_ms"] >= 500 for row in results))


if __name__ == "__main__":
    raise SystemExit(main())

