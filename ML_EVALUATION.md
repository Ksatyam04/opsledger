# OpsLedger algorithms, experiments and evidence

## What this project demonstrates

This product deliberately has no machine-learning acceptance requirement. It supplies the portfolio's deepest transaction/concurrency/recovery example. Adding an untrained risk badge or an LLM explanation would weaken the evidence. Study and implement deterministic algorithms that have visible operational effects.

State machines: draw permitted transitions for request, approval, job and delivery separately. A request awaiting approval is not a running worker. Define a transition function f(state, command, preconditions) -> next state or error. Write tests for all invalid transitions, especially two concurrent commands against the same revision.

Idempotency: for a fixed tenant/principal/operation/key and canonical input hash, repeated submission returns the same logical result. A uniqueness constraint is the serialization point; an application-level `if not exists` is insufficient under concurrency. Hashes detect changed payloads but do not authorize them. Define JSON canonicalization and decimal/integer representations once, then use golden vectors in browser/backend/receiver tests.

Receiver effect: unique(tenant,event_id) plus body hash plus atomic inventory mutation/receipt provides one committed effect for that event in the cooperating receiver. The transport still has at-least-once attempts. A sender cannot infer from timeout whether an external receiver committed; the `unknown` state is part of the product contract.

Lease fencing: worker A obtains token a, lease expires, worker B obtains b. The final update from A must match a and running state and therefore affect zero rows after replacement. Heartbeat extends only the matching current token. Do not use `worker_name` as a fencing token. Do not perform the HTTP call while holding the database claim transaction open.

Retries: use bounded exponential delay d_k = min(d_max, d_0 * 2^k) multiplied by a bounded random jitter. Retry transient transport/5xx errors; do not retry invalid payloads or authorization errors indefinitely. Record the chosen delays and seed a deterministic RNG only in tests. Tests should use a controllable clock, not minutes of actual sleep.

Queueing: Little's law L = lambda * W is a useful descriptive check under stable conditions. It does not promise capacity from one short benchmark. Separate queue wait, worker processing, approval wait and transport latency. Report p50/p95 and tails, throughput, concurrent workers, workload size, failures and hardware. Do not average percentiles from separate runs.

## Fault and concurrency experiments

Create a deterministic local fault receiver. For each scenario store command, seed, request/event IDs, expected invariant, actual receiver receipt count, actual adjustment count, terminal state and elapsed recovery time. Scenarios: worker killed before send; receiver commits then drops response; worker killed after send; stale lease holder wakes; duplicate UI POST; concurrent approval/rejection; destination disabled during retry; cancellation races with dispatch; database temporarily unavailable. The receiver must expose fault controls only in explicit local test mode.

Use real PostgreSQL connections and synchronization barriers to make races repeatable. Twenty threads sending a POST is useful, but at least one integration test should coordinate the exact vulnerable window. Repeat fault scenarios at least ten times in a release check and report all failures; this is an engineering test count, not a statistical guarantee of production reliability.

## Benchmark protocol

Seed 10,000 synthetic requests across two tenants and multiple statuses, with a published fixture generator and seed. Record CPU/RAM/OS/DB/runtime and whether the UI/model processes were running. Warm up for 30 seconds; run a 60-second bounded read/submit workload at 1, 5 and 20 concurrent clients. Save raw timing records and status codes. Compare indexed and intentionally unindexed copies in isolated disposable databases with EXPLAIN ANALYZE; restore indexes before release. Report actual p50/p95, throughput, error rate and confidence limitations. The target is p95 below 500 ms for simple API acknowledgment/reads under the declared setup; meeting it once does not make a scalability claim.

## Evidence integrity

Write `evidence/experiments/<run-id>/manifest.json` with commit, environment, parameters, actual outputs and limitations. Record results via the coordinator `check` command, then mark the task done with that actual record only when all acceptance criteria are met. A passing linter is not sufficient evidence for transaction correctness. Missing PostgreSQL or unavailable browser binaries means blocked/skipped, not passed. Public reports use synthetic data and redact secrets.

Primary references: PostgreSQL SELECT locking/SKIP LOCKED documentation, AWS transactional outbox guidance, OWASP CSRF/file upload guidance and WHATWG SSE semantics. See shared/SOURCES.md for links. These sources motivate techniques; performance targets and the inventory product are portfolio design choices.
