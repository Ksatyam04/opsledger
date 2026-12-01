# OpsLedger planned architecture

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
