# Rotate the local receiver signing key

The worker signs each approved request with the key version saved in its immutable workflow version. The receiver validates the version, tenant-derived HMAC, body, event ID and five-minute time window before looking up the existing receipt. Old v1 requests keep the original signature format.

1. Generate a second private random key of at least 32 UTF-8 bytes. Update the process configuration of both the worker and receiver with `OPSLEDGER_RECEIVER_KEY_V2`. Retain `OPSLEDGER_RECEIVER_KEY` during overlap. Restart the receiver and worker through their normal local commands.
2. As a workspace owner, create a new local receiver destination under **Workflows**, set **Signing key version** to `v2` and keep the existing destination assigned to the old published workflow. In the draft, switch to the new destination, save, then publish. New submissions now bind to v2. Pending v1 requests still use the v1 key.
3. Finish pending approvals, deliveries and unknown-outcome replays for the previous key version before retirement. Check saved receipts and stock in OpsLedger. Keep the retired key with access-controlled backups that require it for a later recovery drill.
4. To retire v1 from active service, remove `OPSLEDGER_RECEIVER_KEY` from the loopback worker and receiver process environments and restart both. Old v1 signatures then receive 401. Allowed v2 replays still return the original receipt, and mismatched versions or expired signatures are denied.

