# OpsLedger measurable gates

All items below are targets. No application gate has been run by this execution package.

## Vertical slice

1. Two registered users in one tenant and a user in another tenant; roles enforced on server routes and downloads.
2. Owner creates a SKU and publishes the bounded workflow; editor submits an adjustment; another owner approves; worker sends to the local receiver; inventory changes and a live persisted timeline shows success after reload.
3. All ordinary failure/loading/empty states on this journey are implemented. API outage and expired session produce usable recovery.
4. The slice runs from a clean checkout using the real documented command interface. Backend/unit/integration and one Playwright journey run with recorded exit codes.

## MVP acceptance

- Fresh CSV import with 10 valid and 3 intentionally invalid rows gives exact row reconciliation and creates precisely the chosen valid requests after confirmation. Reconfirmation by two different editors with different actor-scoped keys creates no extra requests; the global import confirmation hash and row mapping are the serialization boundary. A changed selection after finalization returns 409.
- Twenty concurrent POSTs with one idempotency key and identical payload produce one request and one logical event. Same key with different payload produces 409. Tests use PostgreSQL, not an in-memory mock of uniqueness.
- Twenty concurrent delivery attempts for one event produce one receiver receipt, one adjustment and one inventory effect. Concurrent distinct adjustments cannot lose an increment or permit negative inventory.
- Fault injection covers crash before send, receiver commit followed by timeout, crash after send but before acknowledgment, worker lease expiry and stale worker completion. Accepted work is recoverable; no duplicate effect occurs with the cooperating receiver.
- Concurrent approve/reject/cancel produces one allowed terminal decision. Self-approval and stale payload hash are rejected. Updating a workflow does not alter a pending request's definition or destination.
- Cross-tenant tests cover guessed IDs, list filters, jobs, SSE replay, exports, inventory and direct composite foreign-key attempts. Use a runtime DB role without table ownership/BYPASSRLS.
- List filters, pagination, request detail, approval, import and export work at 390/768/1440 px. There are zero nonfunctional visible controls and zero known critical accessibility violations from automated checks; also complete manual keyboard review.
- The receiver secret, session cookie, password and uploaded reason text do not appear in default application logs or committed evidence. CSV export defuses spreadsheet formulas in string cells.
- The defined performance protocol records actual p50/p95/error rate with hardware, row count, concurrency and command. A missed budget is documented and prevents the performance target being marked achieved.
- API and worker survive restart; replay events or resync restores current state. Backup/restore on a fresh local database preserves one chosen workflow/request/receipt trace.

## Advanced release

Complete the MVP first. Then demonstrate a 100,000-request queue/index experiment, two worker processes with fair tenant scheduling, bounded import resume after crash, destination key rotation with replay resistance, and a documented recovery drill. Add one new bounded workflow only if it reuses the reliable execution contract and has an actual user journey. No generic DAG engine is required.

Release evidence: commit SHA; runtime/dependency lock hashes; migration log; test report; browser video/screenshots; failure-injection results; benchmark CSV/JSON; known limitations; 3–5 minute demo; setup performed from a fresh clone. A successful Codex process is not an acceptance result.

## SQL/database role evidence

Apply shared/SQL_ENGINEERING_EVIDENCE.md to the existing gates: O10 links actual concurrent/tenant/recovery outcomes to database invariants. O11 records the actual PostgreSQL plan and bounded query/index comparison, including correctness, measured behavior and trade-offs. No evidence is passed until recorded from the running product; no new flagship or task ID is introduced.
