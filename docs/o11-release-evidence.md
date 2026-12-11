# OpsLedger local release verification

Native PostgreSQL 17.12 on 11th Gen Intel(R) Core(TM) i5-11300H @ 3.10GHz with 7938 MiB RAM. A fresh checkout installed hash-locked Python and npm dependencies, built successfully and passed both health checks, a real approval and inventory receipt journey, and the bounded import.

The full release smoke validated 1,000 CSV rows in 0.282 seconds. The fresh restore drill and queue/history integration also passed after the new index migration.

## Measured HTTP workload

10,000 synthetic baseline rows across two tenants. Traffic used authenticated HTTP/1.1 connections, one per client. The measured mix uses list, detail and new submissions. Timed submissions stop at the HTTP acknowledgment. The test uses 30 seconds of warm-up followed by 60 seconds of measurements at each concurrency. Each phase starts with a fresh 10,000-row workload.

| Clients | Total requests | Errors | List p50/p95 ms | Detail p50/p95 ms | Submit p50/p95 ms |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 4579 | 0 | 11.37 / 29.37 | 8.58 / 26.89 | 13.74 / 34.00 |
| 5 | 11831 | 0 | 21.36 / 35.87 | 18.19 / 33.88 | 33.63 / 57.79 |
| 20 | 7387 | 0 | 123.03 / 306.31 | 117.81 / 300.88 | 209.89 / 406.44 |

The initial connection-per-request trial missed the 20-client list budget at 912.27 ms p95. The intermediate text projection still scanned tenant histories. The first UUID run reached the latency target but logged failed connections at five clients. The reusable-connection protocol above records a distinct run. These local synthetic results do not establish throughput on other infrastructure.

## PostgreSQL plan and index trade-off

The earlier text extraction was applied above the tenant protection boundary, so the runtime query scanned tenant events for each request row. Migration 0007 generates a canonical UUID from an event payload and indexes tenant, request and event order. The production SQL now uses an indexed UUID equality under unchanged forced RLS. Malformed and non-request payloads have no generated identifier. The alternative text projection was rejected after the runtime plan still scanned the event table.

| Baseline rows | First queue page with queue index ms | Same lookup without queue index ms | Queue index bytes | 200-row insert median with/without queue index ms |
| ---: | ---: | ---: | ---: | ---: |
| 10000 | 0.246 | 4.685 | 1040384 | 9.467 / 10.111 |
| 100000 | 0.264 | 57.142 | 10338304 | 14.919 / 9.982 |

The named queue index is the A/B variable. The UUID event index stays enabled in both variants. Both returned the exact same ordered IDs on the first two authenticated pages. The rolled-back insertion probes measure index maintenance on the same synthetic batch. Buffer and WAL counters are available in the raw plan.

Run the real checks with `python -m scripts.benchmark_ops`, `python -m scripts.benchmark_ops --index-only --rows 100000` and `python -m scripts.release_smoke` after the frontend build. The timing records and exact PostgreSQL plans stay in the ignored `.cache/benchmarks` directories.

[Local demo walkthrough](release-runbook.md) and [fresh database restore trace](o10-release-gates.md).
