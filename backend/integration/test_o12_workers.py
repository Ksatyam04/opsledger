"""Native worker process experiments for queue fairness and import recovery."""
from datetime import datetime, timezone
from hashlib import sha256
import json
import multiprocessing
import os
import re
from time import monotonic, sleep
import unittest

from backend.app.db import Database, make_engine, run
from backend.app.native import ROOT, local_settings
from backend.app.worker import Worker
from backend.app.workflow_values import SECRET_REF, bind_tenant
from backend.integration.test_o05 import ImportGate
from backend.integration.test_o07 import PublicationFixture
from scripts.project import configured_logins


def process_worker(schema, operation, stream, tenant=None, gate=None):
    if not re.fullmatch(r"opsledger_o(?:05|12)_[0-9a-f]{32}", schema):
        raise RuntimeError("Worker experiment requires a generated test schema.")
    login = configured_logins(local_settings())["DATABASE_URL"]
    engine = make_engine(login)
    key = os.environ[SECRET_REF].encode("utf-8")
    worker = Worker(Database(engine, schema), key)
    try:
        if operation == "abandon-import":
            job = worker.claim(tenant)
            stream.send((str(job["id"]), worker.worker_id))
            stream.close()
            os._exit(19)
        if operation != "drain":
            raise ValueError("Unknown worker experiment.")
        stream.send(worker.worker_id)
        if gate:
            gate.wait(timeout=12)
        until = monotonic() + 40
        while worker.tick():
            if monotonic() >= until:
                raise TimeoutError("Worker did not drain the bounded test queue.")
    finally:
        stream.close()
        engine.dispose()


class ProcessFixture:
    def start_worker(self, operation, tenant=None, gate=None):
        context = multiprocessing.get_context("spawn")
        receive, send = context.Pipe(duplex=False)
        process = context.Process(target=process_worker,
                                  args=(self.db.schema, operation, send, tenant, gate))
        process.start()
        send.close()
        self.addCleanup(receive.close)
        self.addCleanup(self.reap_process, process)
        return process, receive

    @staticmethod
    def reap_process(process):
        if process.is_alive():
            process.terminate()
        process.join(8)
        if process.is_alive():
            process.kill()
            process.join(8)
        process.close()

    def process_message(self, stream):
        self.assertTrue(stream.poll(12), "Worker did not start within 12 seconds.")
        return stream.recv()

    def evidence(self, name, body):
        directory = ROOT / ".cache" / "o12-workers"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + "-" + name + ".json")
        with path.open("x", encoding="utf-8") as result:
            json.dump(body, result, indent=2, default=str)
            result.write("\n")
        print(f"Worker evidence: {path.relative_to(ROOT)}", flush=True)


class TwoWorkerGate(ProcessFixture, PublicationFixture, unittest.TestCase):
    schema_prefix = "opsledger_o12_"

    def test_two_processes_drain_both_tenants_without_duplicate_attempts(self):
        context = multiprocessing.get_context("spawn")
        version = self.publish()
        second, path = self.workspace(self.owner)
        item, _, workflow = self.setup_workflow(self.owner, path)
        other_version = self.mutate(self.owner, path + f"/workflows/{workflow['id']}/publish", {"expected_revision": 1})
        workload = ((self.tenant, self.path, version, self.item, 24), (second, path, other_version, item, 8))
        for tenant, route, current, stock, count in workload:
            for _ in range(count):
                self.submit(current, "Synthetic two-worker queue workload", path=route, sku=stock["sku"],
                            browser=self.owner)
        gate = context.Barrier(3)
        processes = [self.start_worker("drain", gate=gate) for _ in range(2)]
        runtime_ids = {self.process_message(stream) for _, stream in processes}
        self.assertEqual(len(runtime_ids), 2)
        gate.wait(timeout=12)
        for process, _ in processes:
            process.join(46)
            self.assertFalse(process.is_alive(), "Worker did not stop within the bounded experiment.")
            self.assertEqual(process.exitcode, 0)
        attempts = {}
        for tenant, _, _, _, expected_count in workload:
            with self.db.transaction() as conn:
                bind_tenant(conn, tenant)
                results = run(conn, """
                    SELECT j.id AS job_id, a.worker_id, a.started_at, a.finished_at, a.outcome
                    FROM job_runs j JOIN job_attempts a ON a.tenant_id = j.tenant_id AND a.job_id = j.id
                    WHERE j.tenant_id = :tenant AND j.kind = 'ops.validate' AND j.status = 'succeeded'
                    ORDER BY a.finished_at, j.id
                """, tenant=tenant).mappings().all()
                self.assertEqual(len(results), expected_count)
                self.assertEqual(len({row["job_id"] for row in results}), expected_count)
                self.assertEqual({row["outcome"] for row in results}, {"succeeded"})
                visible = run(conn, "SELECT COUNT(*) FROM ops_requests WHERE status = 'awaiting_approval'").scalar_one()
                self.assertEqual(visible, expected_count)
                attempts[str(tenant)] = [dict(row) for row in results]
        all_rows = [row for rows in attempts.values() for row in rows]
        self.assertEqual({row["worker_id"] for row in all_rows}, runtime_ids)
        self.assertLess(attempts[str(second)][-1]["finished_at"], attempts[str(self.tenant)][-1]["finished_at"])
        self.evidence("two-workers", {"scope": "two separate worker processes, bounded synthetic validation queues",
                                      "tenant_job_counts": [24, 8], "attempts": attempts})


class ImportCrashGate(ProcessFixture, ImportGate):
    # Keep inherited integration methods on ImportGate only.
    def test_process_crash_after_claim_recovers_the_same_valid_import(self):
        owner, tenant, version = self.workspace()
        path = f"/tenants/{tenant}/imports"
        sku = self.expect(owner.call("GET", f"/tenants/{tenant}/inventory"), 200)["items"][0]["sku"]
        source = f"sku,delta,reason,client_row_id\n{sku},1,Synthetic crash recovery row,recovery-1\n".encode()
        receipt = self.expect(self.upload(owner, path, version, source), 202)
        failed, pipe = self.start_worker("abandon-import", tenant=tenant)
        job, crashed_worker = self.process_message(pipe)
        self.assertEqual(job, receipt["job_id"])
        failed.join(10)
        self.assertEqual(failed.exitcode, 19, "The original worker must actually exit after claiming the import.")
        detail = path + "/" + receipt["resource_id"]
        self.assertEqual(self.expect(owner.call("GET", detail), 200)["job_status"], "running")
        until = monotonic() + 20
        while True:
            with self.db.transaction() as conn:
                bind_tenant(conn, tenant)
                expired = run(conn, "SELECT lease_expires_at <= clock_timestamp() FROM job_runs WHERE id = :id",
                              id=job).scalar_one()
            if expired:
                break
            self.assertLess(monotonic(), until, "The original lease did not expire.")
            sleep(0.2)
        replacement, pipe = self.start_worker("drain")
        replacement_id = self.process_message(pipe)
        replacement.join(36)
        self.assertEqual(replacement.exitcode, 0)
        final = self.expect(owner.call("GET", detail), 200)
        self.assertEqual((final["status"], final["job_status"], final["valid_rows"], final["file_sha256"]),
                         ("review", "succeeded", 1, sha256(source).hexdigest()))
        with self.db.transaction() as conn:
            bind_tenant(conn, tenant)
            attempts = run(conn, """
                SELECT attempt_no, worker_id, outcome, started_at, finished_at
                FROM job_attempts WHERE job_id = :id ORDER BY attempt_no
            """, id=job).mappings().all()
        self.assertEqual([(row["worker_id"], row["outcome"]) for row in attempts],
                         [(crashed_worker, "lease_expired"), (replacement_id, "succeeded")])
        self.evidence("import-crash", {"source_sha256": sha256(source).hexdigest(),
                                      "job": job, "attempts": [dict(row) for row in attempts]})


def load_tests(loader, _suite, _pattern):
    suite = loader.loadTestsFromTestCase(TwoWorkerGate)
    suite.addTest(ImportCrashGate("test_process_crash_after_claim_recovers_the_same_valid_import"))
    return suite

