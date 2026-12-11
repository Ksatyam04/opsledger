# Worker recovery, key rotation and the audit timeline

The 100,000-row PostgreSQL index comparison kept the same ordered IDs with and without the queue index. Two native worker processes drained independent tenant queues of 24 and 8 validation jobs. Each job had one completed attempt and the smaller queue finished before the larger one. An import worker exited after its claim. After lease expiration another process used the same stored bytes and completed the same job, preserving its SHA-256 and valid-row count.

During key overlap the worker signed old and new approved requests with their separately pinned destination versions. Both committed one receiver effect. Replaying either live envelope returned its existing receipt. Expired signatures, a substituted key version and retired v1 envelopes were denied. [Rotation instructions](receiver-key-rotation.md)

The full native and browser suite passed all 71 tests. Chromium completed the live submission, distinct-owner approval, unknown outcome, retry and acknowledgment flow at 390, 768, 1440 and 1920 pixels. The Activity page showed the matching persisted actions newest-first and linked to the same request after refresh. Keyboard navigation, reflow and automated axe checks passed. Local screenshots were inspected at all four widths. [Recorded media hashes](../evidence/experiments/20261211-o13-audit/manifest.json)
