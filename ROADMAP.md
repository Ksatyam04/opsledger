# OpsLedger autonomous roadmap

The machine-readable dependency graph is TASKS.json. This file explains why tasks are ordered; calendar time is not a completion criterion.

| Stage | Tasks | Concrete result | Main evidence |
|---|---|---|---|
| 0 Foundation | O00–O03 | Runtime/commands, schema/auth, pure transition and canonicalization logic, workflow UI state components | Native command checks, parser/state unit tests, migration/auth tests; fixture UI clearly labeled |
| 1 Vertical slice | O04 | Request → distinct owner approval → worker → receiver → inventory/timeline | Real DB integration and Playwright journey |
| 2 Product completion | O05–O09 | Import, recovery, durable SSE, searchable work queue, measured operational report | Fresh upload, replay, race and fault tests, responsive browser checks |
| 2 Release | O10–O11 | Security/restore gate and reproducible demo/release | Runtime-role tenant tests, backup restore, clean checkout, actual benchmark |
| 3 Advanced | O12 | Larger workload, worker fairness, import resume and key rotation | Controlled experiments and trade-off report |

O02 and O03 can proceed after O00 if PostgreSQL setup blocks O01. They do not count as an integrated application. O05 and O06 are separate features after the slice, but only one writer edits them; a read-only reviewer can examine the other contract concurrently. O10 owns final migrations/security checks. O11 owns release packaging and no longer changes business rules except to fix verified defects.

At each task: verify its dependencies; list the smallest observable change; implement; run focused checks; fix defects; record command results; mark complete only when acceptance is satisfied; update STATUS and one meaningful commit. If blocked after two bounded attempts, record the dependency, exact error, attempted fix and independent next task. Do not mark a blocked task done or repeatedly re-download a failing dependency. Quota/auth failures pause the whole launcher; a missing dataset only blocks tasks that need it.

December priority is O00–O04 first, then MVP defects and recovery. Finish basic correctness before polishing complex operational analytics. Advanced work may wait until January even if the UI looks complete. A working single workflow with proven recovery is stronger than five configurable workflows with an unreliable execution core.
