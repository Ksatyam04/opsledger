"""Clean-checkout smoke plus the bounded 1,000-row import validation."""
from hashlib import sha256
from time import monotonic
import json
import unittest

from backend.app.worker import Worker
from backend.integration.test_o04 import WorkflowGate
from backend.integration.test_o05 import ImportGate
from scripts.project import smoke


class ReleaseSmoke(WorkflowGate):
    def test_readiness(self):
        self.assertEqual(smoke(), 0)


class ImportBudget(ImportGate):
    def test_one_thousand_rows_validate_against_runtime(self):
        owner, tenant, version = self.workspace()
        route = f"/tenants/{tenant}/imports"
        sku = self.expect(owner.call("GET", f"/tenants/{tenant}/inventory"), 200)["items"][0]["sku"]
        lines = (f"{sku},1,Synthetic bounded release import row,{row}" for row in range(1000))
        content = ("sku,delta,reason,client_row_id\n" + "\n".join(lines) + "\n").encode()
        launch = monotonic()
        receipt = self.expect(self.upload(owner, route, version, content), 202)
        worker = Worker(self.db, self.key.encode("ascii"))
        self.assertTrue(worker.tick())
        detail = self.expect(owner.call("GET", route + "/" + receipt["resource_id"]), 200)
        elapsed = monotonic() - launch
        self.assertEqual((detail["status"], detail["job_status"], detail["source_rows"],
                          detail["valid_rows"], detail["rejected_rows"], detail["file_sha256"]),
                         ("review", "succeeded", 1000, 1000, 0, sha256(content).hexdigest()))
        print("IMPORT_BUDGET=" + json.dumps({"rows": 1000, "seconds": round(elapsed, 3)}), flush=True)
        self.assertLess(elapsed, 30)


def main():
    suite = unittest.TestSuite([
        ReleaseSmoke("test_readiness"),
        WorkflowGate("test_postgresql_worker_and_receiver_journey"),
        WorkflowGate("test_playwright_browser_reload_and_tenant_denial"),
        ImportBudget("test_one_thousand_rows_validate_against_runtime"),
    ])
    return int(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())


if __name__ == "__main__":
    raise SystemExit(main())
