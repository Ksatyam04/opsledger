# OpsLedger architecture

## Implemented in O00

`scripts.project` owns the local command interface. FastAPI runs the HTTP service on loopback. The liveness route tests the API process. The readiness route runs a bounded, read-only query through the installed PostgreSQL client under the configured application role. The migration login is used only by `db-check` and the corresponding step in `verify`. Probes report safe categories and keep credentials out of subprocess arguments and HTTP responses.

The frontend currently builds a typed readiness client shared by future browser work. Its tests use synthetic responses. Python wheels and the TypeScript compiler are locked in `backend/requirements.txt` and `frontend/package-lock.json`. FastAPI uses MIT, Uvicorn uses BSD-3-Clause, and TypeScript uses Apache-2.0. Installed distributions carry their dependency notices.

## Planned product workflow

```mermaid
flowchart LR
    node0["Submit"]
    node1["Authorize"]
    node2["Transaction + audit"]
    node3["Outbox"]
    node4["Delivery"]
    node0 --> node1 --> node2 --> node3 --> node4
```

See the product specification for implementation milestones and verification criteria.
