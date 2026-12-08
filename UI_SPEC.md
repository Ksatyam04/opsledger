# OpsLedger interface specification

Apply shared/UI_SYSTEM.md. Default landing page is the work queue. Workspace navigation includes Requests, Approvals, Inventory, Workflows, Activity, and Reports. Owners also see Settings. Show the tenant switcher and notification count in the header. Every count comes from an authorized query and states its filter/window.

## Work queue

At desktop width, show a dense but readable table: request ID/SKU, delta, submitter, status, age, workflow version and last event. Filters sit above the table: status, date range, workflow, submitter and search. Keep filters in the URL, show clear-all, and preserve them when returning from a detail. Cursor controls say Previous/Next and do not invent total pages without a real count query. A selected row opens a full route, with an optional side preview at wide widths. The primary action is New adjustment; Import CSV is secondary.

At 390 px, use a labeled list row showing SKU/delta/status first, request ID/age second. Hide low-priority columns behind expandable detail, not all information behind horizontal scrolling. Bulk actions are never silently selected across pages. A viewer sees permission-appropriate read controls rather than a page full of unexplained disabled buttons.

## Request detail and approval

Show a restrained status header, factual summary and a chronological step timeline. The payload panel identifies submitter, SKU, delta, reason, definition version and abbreviated hash with a copy button. An approval panel appears only for a pending actionable approval; it explains self-approval restrictions. Confirm with the exact effect (`Reduce SKU A12 by 3 units`) and optional decision note. The button enters a submitting state and preserves its idempotency key across a retry. A conflict dialog displays the current state; it does not blindly resubmit.

Attempt detail shows actual timestamps, the lease deadline for a matching open dispatch, safe error category and transport result. Label timeout-after-send as Outcome unknown until a receiver response resolves it. A retry dialog explains that the same logical event is reused. After delivery, show the recorded inventory adjustment and link to inventory history. The Cancel action describes whether unsent work can be stopped; it cannot imply that a committed external effect is reversed.

## Workflow editor

Use a small structured form with three visible steps: Validate, Owner approval, Deliver. Edit quantity/reason limits and select an allowed destination. Show draft revision and published version separately. Preview the exact request form from the validated contract. Publish requires a summary of changes and an expected revision; history is read-only. No drag-and-drop canvas or fictional integration marketplace.

Published history lists newest versions first and identifies the current version. Each version expands to its published rules, definition hash, publication time and saved destination revision. Tenant viewers and editors can read history. Owners edit destination names and availability from Workflows. If a saved draft's destination becomes unavailable, show that state and require an explicit enabled choice before saving.

## Import and inventory

Import is a four-state process: Choose file, Validate, Review rows, Submit valid rows. Show source count, valid/rejected count, error reasons, downloadable errors and actual background progress. The final confirmation states how many requests will be created and whether a partial import already exists. Preserve a completed import after reload. A cancelled browser upload is different from a cancelled server job and must be named accurately.

Inventory uses a searchable table with current units and last adjustment, then an item detail with real adjustment history. Initial counts are owner actions with audit entries. Concurrent adjustments refresh counts from the server; do not optimistically alter inventory before receiver commit. No cash, margin or financial statistics are shown.

## Operational reports

Reports opens from workspace navigation. Show current backlog with its snapshot timestamp and measured activity with distinct start and end bounds. Provide a keyboard-accessible window selector and refresh button. Label rates at attempt grain, show numerators and denominators, and display unavailable metrics as text. Keep the outcome and retry breakdowns side by side when space permits and stack them on phones.

## Required state coverage

Empty tenant: explain how to create an item, add a second approver and publish a workflow. No pending approvals: state this plainly. API unavailable: show Retry and keep safe input. Lost SSE: display Reconnecting and use polling. Expired session: preserve a safe return path, discard sensitive cached data on logout. Invalid file: row-level actionable feedback. Worker paused: show queued status, queue age and recovery instructions for the owner. Dead letter: show root reason and available retry action. Read-only role: permissions described in context.

Browser acceptance: keyboard-only submission/approval, meaningful focus after dialogs, accessible status updates, no color-only state, no horizontal page overflow at 390/768/1440 px, usable form errors, and exact backend persistence after reload. Screenshot comparisons supplement interaction tests; they are not proof that the buttons work.
