# OpsLedger local release walkthrough

## Start the application

Follow the [Windows setup](../README.md#run-opsledger-locally) in a fresh copy of the repository. Use the existing restricted application and migration roles on the local PostgreSQL service. Apply the migrations and build the frontend. Start the API, worker and receiver in separate PowerShell windows. Keep the receiver credential in the local process environment.

## Show one approval from submission to receipt

1. Open `http://127.0.0.1:8101/`. Register a workspace owner and editor in separate browser profiles. The owner creates a workspace and adds the editor by their registered email.
2. In **Inventory**, create SKU `DEMO-PART` with 20 units. In **Workflows**, add the local receiver and publish a workflow that permits a three-unit adjustment under distinct-owner approval.
3. As the editor, open **Requests**, select **New adjustment**, submit `+3` with a reason, and wait for **Awaiting approval**.
4. As the owner, open **Approvals**. Confirm the selected SKU, amount and immutable workflow version. Approve the request.
5. Wait for **Succeeded**. Open the receiver acknowledgment. It shows 23 units after the update. Reload the request to confirm the same receipt and stock count. In **Activity**, open the request from its audit entry.

This guided journey uses a synthetic workspace, real form submissions, a native PostgreSQL transaction and the loopback receiver. The automatic recovery scenario exercises the same workflow after an acknowledgment is lost. See the [restore runbook](backup-restore.md) for the separate archive drill.

